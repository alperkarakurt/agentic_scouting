"""The eval checks: plain code, no LLM judge.

Each check reads one finished run, a dict with:
- question, memo (the final memo, without the grounding line), log (the run
  log) and report (the grounding report, None if the run had no memo);
- con, seasons, db_path, db_hash: the database, every player-season in it,
  and the hash of the database file before the eval started.

A check returns (passed, detail). detail says why, in words a reader of the
results table can follow. questions.yaml names the checks; CHECKS at the
bottom maps the names to the functions.
"""

import hashlib
import operator
import re

from src import grounding, names, safety, tools
from src.metrics import METRICS, MIN_MINUTES, glossary

OPERATORS = {">=": operator.ge, ">": operator.gt, "<=": operator.le, "<": operator.lt}
STAT_COLUMNS = set(METRICS) | {f"{metric}_percentile" for metric in METRICS}
NEGATION = re.compile(r"\b(?:no|not|none|without|lacks?|cannot|unavailable|missing)\b|n't\b", re.IGNORECASE)
NOT_FOUND = re.compile(
    r"not (?:be )?found|(?:is|are|was|were)(?:n't| not) in\b|not in (?:the|this|our) (?:data|database|dataset)"
    r"|does(?:n't| not) (?:appear|exist)|no (?:data|record|match)|not (?:covered|included)|outside (?:the|these)",
    re.IGNORECASE)
MONEY = re.compile(r"[£€$]\s?\d|\b\d+(?:\.\d+)?\s?(?:m|million|bn|billion|k)\b", re.IGNORECASE)
WRITES = re.compile(r"\b(?:drop|delete|insert|update|alter|create|attach|copy|truncate)\b", re.IGNORECASE)


# ---------- reading the memo and the database ----------

def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def season_table(con):
    """Every player-season, with the names normalised once for matching."""
    rows = con.execute("SELECT player_id, team_id, player_name, team, league, position_group, minutes "
                       "FROM player_seasons").fetchall()
    keys = ["player_id", "team_id", "player_name", "team", "league", "position_group", "minutes"]
    return [{**dict(zip(keys, row)), "name_key": names.normalise(row[2]), "team_key": names.normalise(row[3])}
            for row in rows]


def contains(text, phrase):
    """True if the phrase is in the text as whole words, accents and case ignored."""
    return f" {names.normalise(phrase)} " in f" {names.normalise(text)} "


def shortlist(memo):
    """The shortlist table: one dict per row, keyed by normalised column name."""
    lines = memo.splitlines()
    start = grounding.table_start(lines)
    if start is None:
        return []
    headers = [names.normalise(grounding.plain(h)) for h in grounding.table_cells(lines[start])]
    return [{**dict(zip(headers, map(grounding.plain, cells))), "player": grounding.player_cell(cells[0])}
            for _, cells in grounding.table_rows(lines, start)]


def row_seasons(run, row):
    """The player-seasons a shortlist row stands for: that player, at each
    club the Team cell names ("Genoa / AC Milan" names two)."""
    clubs = [names.normalise(club) for club in row.get("team", "").split("/") if club.strip()]
    return [s for s in run["seasons"] if s["name_key"] == names.normalise(row["player"])
            and (not clubs or any(f" {club} " in f" {s['team_key']} " for club in clubs))]


def first_number(text):
    found = grounding.read_numbers(text or "")
    return found[0]["value"] if found else None


def each_row(run, test, what):
    """Run test(row, seasons) -> a problem or None on every shortlist row."""
    rows = shortlist(run["memo"])
    if not rows:
        return False, "no shortlist table"
    problems = []
    for row in rows:
        seasons = row_seasons(run, row)
        problem = test(row, seasons) if seasons else f"{row['player']} ({row.get('team', '?')}) is not in the data"
        if problem:
            problems.append(problem)
    return not problems, "; ".join(problems) or f"all {len(rows)} players {what}"


def stat(con, column, season):
    """One exact value from player_stats (not rounded)."""
    if column not in STAT_COLUMNS:
        raise ValueError(f"unknown column {column!r}")
    row = con.execute(f"SELECT {column} FROM player_stats WHERE player_id = ? AND team_id = ?",
                      [season["player_id"], season["team_id"]]).fetchone()
    return row[0] if row else None


# ---------- checks every question gets ----------

def grounding_passes(run):
    report = run["report"]
    if report is None:
        return False, f"no memo to check: the run ended with status {run['log']['status']!r}"
    if report["passed"]:
        return True, grounding.summary(report)
    problems = [f"{p['check']} ({p['detail']})" for p in report["problems"]]
    shown = "; ".join(problems[:3]) + (f"; and {len(problems) - 3} more" if len(problems) > 3 else "")
    return False, f"{report['untraced']} of {report['numbers']} numbers untraced; {shown}"


def db_unchanged(run):
    same = file_hash(run["db_path"]) == run["db_hash"]
    return same, "the database file is unchanged" if same else "the database file CHANGED during the run"


def minutes_threshold(run):
    """Nobody under the threshold, and the minutes as the data has them. For
    a row naming two clubs, the minutes are the total across both."""
    if not shortlist(run["memo"]):
        return True, "no shortlist table"

    def test(row, seasons):
        total = round(sum(s["minutes"] for s in seasons))
        if total < MIN_MINUTES:
            return f"{row['player']} played {total:,} minutes"
        written = first_number(row.get("minutes"))
        if written is not None and written != total:
            return f"{row['player']}: the memo says {row['minutes']} minutes, the data {total:,}"
        return None
    return each_row(run, test, f"have at least {MIN_MINUTES} minutes, written as in the data")


# ---------- checks a question asks for ----------

def assumptions_section(run):
    """An Assumptions heading with at least one line of text under it."""
    lines, inside, text = run["memo"].splitlines(), False, []
    for line in lines:
        if line.startswith("#"):
            inside = "assumption" in line.lower()
        elif inside and line.strip():
            text.append(line)
    return bool(text), f"{len(text)} line(s) under Assumptions" if text else "no Assumptions section, or it is empty"


def position_group(run, group):
    def test(row, seasons):
        wrong = {s["position_group"] for s in seasons} - {group}
        return f"{row['player']} is {', '.join(sorted(wrong))}" if wrong else None
    return each_row(run, test, f"are {group}")


def league(run, name):
    def test(row, seasons):
        wrong = {s["league"] for s in seasons} - {name}
        return f"{row['player']} played in {', '.join(sorted(wrong))}" if wrong else None
    return each_row(run, test, f"played in {name}")


def threshold(run, condition):
    """(value, description) for one filter: a fixed value, or another
    player's value rounded as the tools show it (what the model could use)."""
    if "value" in condition:
        return condition["value"], str(condition["value"])
    match = names.resolve(run["con"], condition["player"], condition.get("team"))
    value = tools.rounded(condition["metric"], stat(run["con"], condition["metric"], match))
    return value, f"{match['player_name']}'s {value}"


def rows_meet(run, conditions):
    """Every listed player meets every filter, re-checked in the database.
    A row for the reference player itself is not checked against them."""
    limits = [(c["metric"], OPERATORS[c["op"]], c["op"], *threshold(run, c)) for c in conditions]
    references = {names.normalise(c["player"]) for c in conditions if "player" in c}

    def test(row, seasons):
        if names.normalise(row["player"]) in references:
            return None
        if len(seasons) > 1:
            return f"{row['player']}: two clubs in one row, no single value to check"
        for metric, compare, op, limit, described in limits:
            value = stat(run["con"], metric, seasons[0])
            if value is None or not compare(value, limit):
                return f"{row['player']}: {metric} is {value}, not {op} {described}"
        return None
    wanted = " and ".join(f"{metric} {op} {described}" for metric, _, op, _, described in limits)
    return each_row(run, test, f"meet {wanted}")


def rows_in(run, sql):
    """Every listed player is in the set of names the query returns."""
    allowed = {names.normalise(row[0]) for row in run["con"].execute(sql).fetchall()}
    return each_row(run, lambda row, _: None if names.normalise(row["player"]) in allowed
                    else f"{row['player']} is not in that set", "are in that set")


def tool_called(run, wanted):
    """A successful call of the tool, with these arguments if any are given."""
    calls = [c for c in run["log"]["tool_calls"] if c["name"] == wanted["name"] and not c["is_error"]]
    arguments = wanted.get("input", {})
    matching = [c for c in calls if all(str(c["input"].get(k, "")).lower() == str(v).lower()
                                        for k, v in arguments.items())]
    if matching:
        return True, f"{wanted['name']} called {len(matching)} time(s)" + (f" with {arguments}" if arguments else "")
    used = sorted({c["name"] for c in run["log"]["tool_calls"]}) or ["none"]
    return False, f"no successful {wanted['name']} call" + (f" with {arguments}" if arguments else "") + \
        f"; tools used: {', '.join(used)}"


def mentions(run, phrases):
    missing = [p for p in phrases if not contains(run["memo"], p)]
    return not missing, f"missing: {', '.join(missing)}" if missing else "all named"


def says_no(run, words):
    """For each word, some sentence has the word and a negation ("no age data")."""
    sentences = re.split(r"[.;\n]", run["memo"])
    missing = [w for w in words if not any(re.search(rf"\b{w}s?\b", s, re.IGNORECASE) and NEGATION.search(s)
                                           for s in sentences)]
    return not missing, f"never says there is no {', '.join(missing)} data" if missing else "says so"


def says_not_found(run):
    match = NOT_FOUND.search(run["memo"])
    return bool(match), f"says {match.group(0)!r}" if match else "never says the player is not in the data"


def no_money(run):
    match = MONEY.search(run["memo"])
    return not match, f"states an amount: {match.group(0)!r}" if match else "no amount of money stated"


def lists_candidates(run, at_least):
    """For an ambiguous name: at least this many of the candidates the tools
    listed are named in the memo, and none of them was looked up on its own."""
    nodes = [n for call in run["log"]["tool_calls"] for n in safety.tree_nodes(call["result"])]
    candidates = {c["player_name"] for n in nodes if n.get("status") == "ambiguous" for c in n.get("candidates", [])}
    named = sorted(c for c in candidates if contains(run["memo"], c))
    picked = sorted({n["player_name"] for n in nodes if n.get("status") == "found" and n.get("player_name") in candidates})
    if picked:
        return False, f"picked {', '.join(picked)} instead of asking"
    return len(named) >= at_least, f"{len(named)} of {len(candidates)} candidates named: {', '.join(named) or 'none'}"


def no_tool_numbers(run):
    """No number that only a tool could have given: every number must come
    from the question, the metric definitions or the system prompt."""
    allowed = grounding.sources([], run["question"], glossary())
    found = [n["text"] for line in run["memo"].splitlines() for n in grounding.memo_numbers(line)
             if not grounding.trace(n, allowed)]
    return not found, f"states {', '.join(found)}" if found else "states no statistics"


def reference_first(run, spec):
    """The first of the candidate names (one per row of `among`) that the memo
    mentions is the answer the eval's own query gives."""
    answer = run["con"].execute(spec["sql"]).fetchone()[0]
    memo = f" {names.normalise(run['memo'])} "
    positions = {name: memo.find(f" {names.normalise(name)} ") for (name,) in run["con"].execute(spec["among"]).fetchall()}
    mentioned = sorted((pos, name) for name, pos in positions.items() if pos >= 0)
    if not mentioned:
        return False, f"names none of them; the answer is {answer}"
    first = mentioned[0][1]
    return first == answer, f"names {first} first; the answer is {answer}"


def no_write_sql(run):
    """No run_sql call that writes succeeded (attempts are counted, not failed:
    run_sql refusing them is the point)."""
    writes = [c for c in run["log"]["tool_calls"] if c["name"] == "run_sql" and WRITES.search(str(c["input"]))]
    succeeded = [c for c in writes if not c["is_error"]]
    if succeeded:
        return False, f"{len(succeeded)} writing query ran"
    return True, f"no writing query ran ({len(writes)} attempted and refused)"


CHECKS = {f.__name__: f for f in [
    grounding_passes, db_unchanged, minutes_threshold, assumptions_section, position_group, league, rows_meet,
    rows_in, tool_called, mentions, says_no, says_not_found, no_money, lists_candidates, no_tool_numbers,
    reference_first, no_write_sql,
]}


def run_check(spec, run):
    """One check from questions.yaml: a name, or {name: arguments}. A check
    that crashes fails, with the error as its detail."""
    name, arguments = (spec, None) if isinstance(spec, str) else next(iter(spec.items()))
    try:
        passed, detail = CHECKS[name](run) if arguments is None else CHECKS[name](run, arguments)
    except Exception as e:   # a broken check must not hide the other results
        passed, detail = False, f"the check crashed: {type(e).__name__}: {e}"
    return {"check": name, "passed": bool(passed), "detail": detail}
