"""The safety layers between the agent and the data.

The agent can write its own SQL through the run_sql tool, so model text
reaches the database. These layers make sure that text can only read the
project's own tables. Each layer would stop most attacks on its own; they
are stacked so that one mistake does not leak anything.

1. A hardened, read-only connection (open_read_only). DuckDB itself refuses
   file and network access, extension loading and changes to these settings.
2. Exactly one SELECT statement, checked by DuckDB's own parser.
3. The parsed query tree is checked: only the project's tables, no table
   functions, no SUMMARIZE / DESCRIBE / SHOW, no functions that reveal the
   environment or settings.
4. The query runs wrapped in a LIMIT, with a timeout.
5. Every tool result and every run log passes through redact(),
   which removes anything shaped like an API key and the values of secret
   environment variables. A last line of defence, not the main protection.

Layers 2-4 are in check_query and run_query; tools.run_sql puts them together.
"""

import json
import os
import re
import threading

import duckdb

from src.config import DB_PATH

# Layer 1. DuckDB applies these to the whole database instance, so every
# connection and cursor opened from it inherits them.
HARDENED_CONFIG = {
    # No file or network access: read_text, read_csv, glob, ATTACH, COPY ... TO,
    # httpfs. Only the database file itself stays readable.
    "enable_external_access": False,
    # No extension can be installed or loaded behind our back.
    "autoinstall_known_extensions": False,
    "autoload_known_extensions": False,
    # In Python, DuckDB would otherwise read `FROM df` from any variable named
    # df in the calling code. Off: a table name must be a real table.
    "python_enable_replacements": False,
    # Last: nothing can SET any of the above back, not even our own code.
    "lock_configuration": True,
}

# Layer 3. Scalar functions that would expose settings, environment variables,
# variables or secrets. Table functions are refused as a class (see check_tree).
BLOCKED_FUNCTIONS = {"getenv", "current_setting", "getvariable", "which_secret"}
BLOCKED_PREFIXES = ("duckdb_", "pragma_", "read_", "glob")

MAX_ROWS = 200        # the LIMIT every query is wrapped in (layer 4)
TIMEOUT_SECONDS = 10  # then the query is interrupted (layer 4)


class UnsafeQuery(ValueError):
    """A query run_sql refuses to run. The message says why, for the model."""


def open_read_only(path=DB_PATH):
    """The hardened, read-only connection every tool uses (layer 1).

    DuckDB refuses two connections to one file with different settings in
    the same process, so tests open the database through here too.
    """
    return duckdb.connect(str(path), read_only=True, config=HARDENED_CONFIG)


# ---------- layers 2 and 3: what the query is allowed to be ----------

def single_select(con, query):
    """The query's text if it is exactly one SELECT statement (layer 2).

    DuckDB's own parser splits the statements, so a second statement hidden
    after a semicolon or inside a comment trick is counted like any other.
    """
    try:
        statements = con.extract_statements(query)
    except duckdb.Error as e:
        raise UnsafeQuery(f"the query does not parse: {e}") from None
    if len(statements) != 1:
        raise UnsafeQuery(f"exactly one statement is allowed, found {len(statements)}")
    if statements[0].type != duckdb.StatementType.SELECT:
        raise UnsafeQuery(f"only SELECT is allowed, this is {statements[0].type.name}")
    return statements[0].query.strip().rstrip(";")


def tree_nodes(tree):
    """Every dict inside a parsed query tree, depth first."""
    if isinstance(tree, dict):
        yield tree
        for value in tree.values():
            yield from tree_nodes(value)
    elif isinstance(tree, list):
        for value in tree:
            yield from tree_nodes(value)


def parse_tree(con, query):
    """DuckDB's parse of a SELECT as JSON. The query goes in as a parameter,
    a value, so it is parsed but never run."""
    tree = json.loads(con.execute("SELECT json_serialize_sql(?)", [query]).fetchone()[0])
    if tree.get("error"):
        # Also for valid SQL DuckDB cannot serialise, such as a PIVOT statement:
        # what cannot be checked does not run.
        raise UnsafeQuery(f"the query could not be checked: {tree.get('error_message', 'unknown error')}")
    return tree


def check_tree(tree, allowed_tables, catalog):
    """Refuse the query unless every table it reads is one of ours and every
    function it calls is harmless (layer 3)."""
    nodes = list(tree_nodes(tree))
    # Names defined by WITH ... AS (...) are read like tables, so they are allowed too.
    cte_names = {entry["key"].lower() for node in nodes
                 for entry in (node.get("cte_map") or {}).get("map", [])}
    for node in nodes:
        kind = node.get("type")
        if kind == "TABLE_FUNCTION":
            name = node.get("function", {}).get("function_name", "?")
            raise UnsafeQuery(f"table functions such as {name}() are not allowed; read the project's tables")
        if kind == "SHOW_REF":   # SUMMARIZE, DESCRIBE, SHOW ...: inspecting the database itself
            raise UnsafeQuery("SUMMARIZE, DESCRIBE and SHOW are not allowed; the tables and columns are in "
                              "the tool description")
        if kind == "BASE_TABLE":
            name = node["table_name"].lower()
            if node.get("schema_name", "") not in ("", "main") or node.get("catalog_name", "") not in ("", catalog):
                raise UnsafeQuery(f"only the project's own tables can be read, not {name} in another schema")
            if name not in allowed_tables | cte_names:
                raise UnsafeQuery(f"unknown table {name}; the tables are: {', '.join(sorted(allowed_tables))}")
        if node.get("class") == "FUNCTION":
            name = node["function_name"].lower()
            if name in BLOCKED_FUNCTIONS or name.startswith(BLOCKED_PREFIXES):
                raise UnsafeQuery(f"the function {name}() is not allowed")


def project_tables(con):
    """The tables in this database's main schema: the only ones run_sql may read."""
    rows = con.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'").fetchall()
    return {name.lower() for (name,) in rows}


def check_query(con, query):
    """Layers 2 and 3 for one query. Returns the SQL that will actually run:
    the query wrapped in a LIMIT (layer 4), checked again as a whole, so the
    check covers exactly what is executed."""
    allowed = project_tables(con)
    catalog = con.execute("SELECT current_database()").fetchone()[0]
    inner = single_select(con, query)
    check_tree(parse_tree(con, inner), allowed, catalog)
    # The newlines end any `--` comment at the end of the query, which would
    # otherwise swallow the closing bracket.
    wrapped = f"SELECT * FROM (\n{inner}\n) LIMIT {MAX_ROWS}"
    check_tree(parse_tree(con, single_select(con, wrapped)), allowed, catalog)
    return wrapped


# ---------- layer 4: running it ----------

def run_query(con, sql, timeout=TIMEOUT_SECONDS):
    """Run checked SQL on its own cursor and return (column names, rows).

    A timer interrupts the cursor after `timeout` seconds, so a runaway join
    cannot hang the agent. The cursor is a separate connection to the same
    hardened database: interrupting it stops only this query.
    """
    cursor = con.cursor()
    timer = threading.Timer(timeout, cursor.interrupt)
    timer.start()
    try:
        cursor.execute(sql)
        columns = [c[0] for c in cursor.description]
        return columns, cursor.fetchall()
    except duckdb.InterruptException:
        raise UnsafeQuery(f"the query took longer than {timeout} seconds and was stopped") from None
    finally:
        timer.cancel()
        cursor.close()


# ---------- layer 5: scrubbing what goes out ----------

API_KEY_SHAPE = re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}")
SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)
REDACTED = "[REDACTED]"


def secret_values():
    """Values of environment variables whose names suggest a secret. Read at
    call time, so a key set after import is still covered. Values under 8
    characters are skipped: blanking every "1" in a result would wreck it."""
    return [value for name, value in os.environ.items() if SECRET_NAME.search(name) and len(value) >= 8]


def redact(text):
    """The text with API-key-shaped strings and secret values blanked out."""
    text = API_KEY_SHAPE.sub(REDACTED, text)
    for value in secret_values():
        text = text.replace(value, REDACTED)
    return text
