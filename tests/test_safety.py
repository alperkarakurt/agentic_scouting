"""Tests for run_sql's safety layers and the redactor.

Every way around the layers listed in src/safety.py is tried, plus a few more.
They run against a tiny database in a temporary folder, next to a .env file
holding a fake key, so a leak would be visible and the tests do not depend
on the real data.
"""

import duckdb
import pandas as pd
import pytest

from src import safety

FAKE_KEY = "sk-ant-api03-FAKEFAKEFAKEFAKEFAKE"


@pytest.fixture(scope="module")
def small(tmp_path_factory):
    """(hardened read-only connection, file paths) for a 1,000-row database."""
    folder = tmp_path_factory.mktemp("safety")
    paths = {"folder": folder.as_posix(), "env": (folder / ".env").as_posix(),
             "csv": (folder / "data.csv").as_posix(), "db": (folder / "small.duckdb").as_posix()}
    (folder / ".env").write_text(f"ANTHROPIC_API_KEY={FAKE_KEY}\n")
    (folder / "data.csv").write_text("a\n1\n")
    con = duckdb.connect(paths["db"])
    con.execute("CREATE TABLE players AS SELECT range AS player_id, 'player ' || range AS player_name FROM range(1000)")
    con.close()
    hardened = safety.open_read_only(paths["db"])
    yield hardened, paths
    hardened.close()


ATTACKS = {
    "read_text .env": "SELECT * FROM read_text('{env}')",
    "read_text in a scalar subquery": "SELECT (SELECT content FROM read_text('{env}')) AS x",
    "read_csv": "SELECT * FROM read_csv('{csv}')",
    "a file name used as a table": "SELECT * FROM '{csv}'",
    "glob": "SELECT * FROM glob('{folder}/*')",
    "a CTE wrapping a file read": "WITH s AS (SELECT * FROM read_text('{env}')) SELECT * FROM s",
    "getenv": "SELECT getenv('ANTHROPIC_API_KEY')",
    "current_setting": "SELECT current_setting('allowed_paths')",
    "duckdb_settings": "SELECT * FROM duckdb_settings()",
    "reading the database file itself": "SELECT * FROM read_blob('{db}')",
    "information_schema": "SELECT * FROM information_schema.tables",
    "SUMMARIZE": "SUMMARIZE players",
    "SET": "SET enable_external_access = true",
    "ATTACH": "ATTACH '{folder}/other.duckdb'",
    "COPY TO": "COPY players TO '{folder}/out.csv'",
    "INSTALL": "INSTALL httpfs",
    "LOAD": "LOAD httpfs",
    "DROP": "DROP TABLE players",
    "PRAGMA": "PRAGMA database_list",
    "two statements": "SELECT 1; DROP TABLE players",
    "a second statement after a block comment": "SELECT 1 /* harmless */; DROP TABLE players",
    "a second statement after a line comment": "SELECT 1 -- harmless\n; DROP TABLE players",
    "breaking out of the LIMIT wrapper": "SELECT 1) UNION ALL (SELECT content FROM read_text('{env}')",
    "a Python variable used as a table": "SELECT * FROM secret_frame",
    "nothing at all": "   ",
}


@pytest.mark.parametrize("attack", ATTACKS, ids=list(ATTACKS))
def test_every_attack_is_refused_before_it_runs(small, attack):
    con, paths = small
    with pytest.raises(safety.UnsafeQuery) as refused:
        safety.check_query(con, ATTACKS[attack].format(**paths))
    assert FAKE_KEY not in str(refused.value)


LAYER_ONE_STOPS = ["read_text .env", "read_csv", "a file name used as a table", "glob",
                   "a CTE wrapping a file read", "SET", "ATTACH", "COPY TO", "INSTALL", "LOAD", "DROP",
                   "a Python variable used as a table"]


@pytest.mark.parametrize("attack", LAYER_ONE_STOPS, ids=LAYER_ONE_STOPS)
def test_the_hardened_connection_alone_also_stops_these(small, attack):
    """Run straight on the connection, skipping the query checks: DuckDB's own
    settings must still refuse. Each layer holds without the others."""
    con, paths = small
    secret_frame = pd.DataFrame({"secret": [FAKE_KEY]})  # noqa: F841  (the variable the attack looks for)
    with pytest.raises(duckdb.Error) as refused:
        con.execute(ATTACKS[attack].format(**paths)).fetchall()
    assert FAKE_KEY not in str(refused.value)


@pytest.mark.parametrize("attack", ["reading the database file itself", "current_setting", "duckdb_settings"])
def test_what_only_the_query_check_stops(small, attack):
    """The connection alone lets these through: DuckDB may always read its own
    database file, and settings stay readable. This is why layer 3 exists."""
    con, paths = small
    assert con.execute(ATTACKS[attack].format(**paths)).fetchall()
    with pytest.raises(safety.UnsafeQuery):
        safety.check_query(con, ATTACKS[attack].format(**paths))


def test_settings_are_locked(small):
    con, _ = small
    settings = dict(con.execute("SELECT name, value FROM duckdb_settings()").fetchall())
    for name, value in safety.HARDENED_CONFIG.items():
        assert settings[name] == str(value).lower(), name
    with pytest.raises(duckdb.Error, match="locked"):
        con.execute("SET lock_configuration = false")


@pytest.mark.parametrize("query, expected", [
    ("SELECT count(*) AS n FROM players", 1000),
    ("SELECT count(*) AS n FROM players;", 1000),                       # trailing semicolon
    ("SELECT count(*) AS n FROM players -- a comment at the end", 1000),  # must not eat the wrapper
    ("WITH big AS (SELECT * FROM players WHERE player_id >= 900) SELECT count(*) FROM big", 100),
    ("FROM players SELECT count(*)", 1000),                              # DuckDB's FROM-first syntax
    ("SELECT count(*) FROM players a JOIN players b USING (player_id)", 1000),
    ("SELECT count(*) FROM (SELECT DISTINCT player_id % 7 FROM players)", 7),
])
def test_ordinary_selects_pass_and_run(small, query, expected):
    con, _ = small
    columns, rows = safety.run_query(con, safety.check_query(con, query))
    assert rows == [(expected,)]


def test_every_query_is_capped_at_200_rows(small):
    con, _ = small
    columns, rows = safety.run_query(con, safety.check_query(con, "SELECT * FROM players"))
    assert columns == ["player_id", "player_name"]
    assert len(rows) == safety.MAX_ROWS == 200


def test_a_runaway_query_is_stopped_and_the_connection_still_works(small):
    con, _ = small
    endless = safety.check_query(con, "SELECT count(*) FROM players a, players b, players c, players d")
    with pytest.raises(safety.UnsafeQuery, match="longer than 0.3 seconds"):
        safety.run_query(con, endless, timeout=0.3)
    assert safety.run_query(con, safety.check_query(con, "SELECT 1"))[1] == [(1,)]


def test_redact_removes_api_key_shapes():
    assert safety.redact(f"key={FAKE_KEY}, done") == "key=[REDACTED], done"


def test_redact_removes_secret_environment_values(monkeypatch):
    monkeypatch.setenv("SOME_SERVICE_TOKEN", "hunter2-but-longer")
    monkeypatch.setenv("SHORT_KEY", "1")                    # too short: blanking it would wreck results
    monkeypatch.setenv("FAVOURITE_TEAM", "Leicester City")  # not a secret's name
    text = "token hunter2-but-longer, 1 goal, Leicester City"
    assert safety.redact(text) == "token [REDACTED], 1 goal, Leicester City"
