"""The agent's tools.

Each tool is a plain function with simple arguments that returns a small
dict, ready to send to the model as JSON (never more than 50 rows). TOOLS
pairs each one with the description and JSON schema the Claude API needs.
run_tool() is the only way the agent loop calls a tool: it checks the
arguments, runs the tool, turns a mistake into an error result the model
can recover from, and scrubs secrets from the output.

Shared rules:
- Rounding: per-90 values to 2 decimals, percentages and percentiles to 1,
  similarity to 3. Enough to tell players apart, short enough for a memo.
- Every result echoes the parameters it actually applied (under "applied"),
  so a threshold the agent chose itself appears in a tool result, where the
  grounding check can trace it.
- Names go through names.resolve, which never guesses between players.
- Model text never becomes SQL, except in run_sql, which is what the safety
  module is for. Elsewhere metric names are checked against the known list,
  and values are passed as query parameters.

Try them from a Python shell:
    from src.tools import *
    player_profile("Kante")
    run_tool("search_players", {"position_group": "CM", "limit": 3})
"""

import datetime
import decimal
import json
import math

import duckdb

from src import names, radar, safety, similarity
from src.config import LEAGUES, ROOT
from src.ingest import GROUP_NAMES
from src.metrics import METRICS, MIN_MINUTES, is_per90

LEAGUE_NAMES = [name for name, _, _ in LEAGUES.values()]
POSITION_GROUPS = list(GROUP_NAMES)
OPERATORS = [">=", "<=", ">", "<"]
MAX_ROWS = 50
MAX_SIMILAR = 25
KEY_METRICS = 4   # distinctive metrics shown next to each similarity score
IDENTITY = ["player_id", "player_name", "team_id", "team", "league", "position_group", "main_position", "minutes"]

_connection = None


def connection():
    """The tools' shared hardened, read-only connection, opened on first use."""
    global _connection
    if _connection is None:
        _connection = safety.open_read_only()
    return _connection


class ToolError(ValueError):
    """A mistake in a tool call that the model can fix, such as an unknown
    metric. run_tool sends the message back as an error result."""


# ---------- small helpers ----------

def check_choice(what, value, choices):
    if value not in choices:
        raise ToolError(f"unknown {what} {value!r}; choose one of: {', '.join(map(str, choices))}")


def check_metric(metric):
    check_choice("metric", metric, list(METRICS))


def rounded(column, value):
    """A player_stats value rounded by the shared rules."""
    if value is None:
        return None
    if column == "minutes" or column.endswith("_attempts"):
        return int(round(value))
    if column.endswith("_p90"):
        return round(value, 2)
    if column.endswith(("_percentile", "_pct", "_raw")):
        return round(value, 1)
    return value


def stats_row(con, player_id, team_id, columns):
    """One player-season from player_stats: these columns, rounded."""
    row = con.execute(f"SELECT {', '.join(columns)} FROM player_stats WHERE player_id = ? AND team_id = ?",
                      [int(player_id), int(team_id)]).fetchone()
    return {column: rounded(column, value) for column, value in zip(columns, row)}


def peer_group(con, group):
    """Who a percentile in this position group is measured against, in words."""
    size = con.execute("SELECT count(*) FROM player_stats WHERE position_group = ?", [group]).fetchone()[0]
    return f"the {size} {GROUP_NAMES[group]} ({group}) with at least {MIN_MINUTES} minutes in the four leagues"


def metric_list(row):
    """The 17 metrics of one player-season, in glossary order, each with its
    percentile. Completion percentages also carry the unadjusted value and
    the attempts behind them."""
    items = []
    for metric, category in METRICS.items():
        item = {"metric": metric, "category": category,
                "value": row[metric], "percentile": row[f"{metric}_percentile"]}
        if not is_per90(metric):
            item["raw_value"] = row[f"{metric}_raw"]
            item["attempts"] = row[f"{metric}_attempts"]
        items.append(item)
    return items


def profile(con, match):
    """Who the player is and their whole season, for a resolved name."""
    metric_columns = [c for m in METRICS for c in
                      ([m, f"{m}_percentile"] + ([] if is_per90(m) else [f"{m}_raw", f"{m}_attempts"]))]
    row = stats_row(con, match["player_id"], match["team_id"], IDENTITY + ["appearances", "starts"] + metric_columns)
    return {"player": {c: row[c] for c in IDENTITY + ["appearances", "starts"]},
            "percentiles_against": peer_group(con, row["position_group"]),
            "metrics": metric_list(row)}


def json_value(value):
    """A database value as something JSON can carry. Floats get 4 decimals:
    plenty for any statistic, and far fewer tokens than 3671.166666666667."""
    if isinstance(value, float):
        return None if math.isnan(value) else round(value, 4)
    if isinstance(value, decimal.Decimal):
        return round(float(value), 4)
    if isinstance(value, (datetime.date, datetime.datetime, datetime.time)):
        return value.isoformat()
    if value is None or isinstance(value, (bool, int, str)):
        return value
    return str(value)


# ---------- the tools ----------

def check_filter(f):
    """A search filter checked and turned into (column, operator, threshold)."""
    if not isinstance(f, dict):
        raise ToolError('each filter must be an object like {"metric": "interceptions_p90", "op": ">=", "percentile": 90}')
    check_metric(f.get("metric"))
    check_choice("operator", f.get("op"), OPERATORS)
    if ("value" in f) == ("percentile" in f):
        raise ToolError(f"filter on {f['metric']}: give exactly one of value or percentile")
    threshold = f.get("value", f.get("percentile"))
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        raise ToolError(f"filter on {f['metric']}: the threshold must be a number, got {threshold!r}")
    column = f"{f['metric']}_percentile" if "percentile" in f else f["metric"]
    return column, f["op"], threshold


def search_players(position_group, filters=(), league=None, min_minutes=MIN_MINUTES,
                   sort_by=None, order="desc", limit=10):
    """Players in one position group who pass every filter, best first."""
    con = connection()
    check_choice("position_group", position_group, POSITION_GROUPS)
    if league is not None:
        check_choice("league", league, LEAGUE_NAMES)
    if min_minutes < MIN_MINUTES:
        raise ToolError(f"min_minutes must be at least {MIN_MINUTES}: players under that have no per-90 statistics")
    if not 1 <= limit <= MAX_ROWS:
        raise ToolError(f"limit must be between 1 and {MAX_ROWS}")
    checked = [check_filter(f) for f in filters]
    sort_by = sort_by or (filters[0]["metric"] if filters else "minutes")
    check_choice("sort_by", sort_by, list(METRICS) + ["minutes"])
    check_choice("order", order, ["desc", "asc"])

    where, params = ["position_group = ?", "minutes >= ?"], [position_group, min_minutes]
    if league:
        where.append("league = ?")
        params.append(league)
    for column, op, threshold in checked:   # column and op were checked against fixed lists above
        where.append(f"{column} {op} ?")
        params.append(threshold)
    shown = dict.fromkeys([sort_by] + [f["metric"] for f in filters])   # in order, no repeats
    columns = IDENTITY + [c for m in shown if m != "minutes" for c in (m, f"{m}_percentile")]
    where_sql = " AND ".join(where)
    total = con.execute(f"SELECT count(*) FROM player_stats WHERE {where_sql}", params).fetchone()[0]
    rows = con.execute(f"""
        SELECT {', '.join(columns)} FROM player_stats WHERE {where_sql}
        ORDER BY {sort_by} {order.upper()}, player_id LIMIT {int(limit)}
    """, params).fetchall()
    result = {
        "applied": {"position_group": position_group, "league": league, "min_minutes": min_minutes,
                    "filters": list(filters), "sort_by": sort_by, "order": order, "limit": limit},
        "percentiles_against": peer_group(con, position_group),
        "matching_players": total,
        "players": [{c: rounded(c, v) for c, v in zip(columns, row)} for row in rows],
    }
    if total == 0:
        result["message"] = "no player passes every filter; say so, or loosen a filter and say which"
    return result


def player_profile(name, team=None):
    """One player's season: who, where, minutes, and all 17 metrics with percentiles."""
    con = connection()
    match = names.resolve(con, name, team)
    if match["status"] != "found":
        return match
    return {"applied": {"name": name, "team": team}, "matched": match, **profile(con, match)}


def similar_players(name, team=None, n=10, exclude_league=None):
    """The n players whose statistical profile is most like this player's."""
    con = connection()
    if not 1 <= n <= MAX_SIMILAR:
        raise ToolError(f"n must be between 1 and {MAX_SIMILAR}")
    if exclude_league is not None:
        check_choice("exclude_league", exclude_league, LEAGUE_NAMES)
    match = names.resolve(con, name, team)
    if match["status"] != "found":
        return match
    if match["position_group"] == "GK":
        raise ToolError("goalkeepers are not compared: the 17 metrics describe outfield play")
    player_id, team_id = match["player_id"], match["team_id"]
    key = similarity.distinctive_metrics(con, player_id, team_id, KEY_METRICS)
    key_columns = IDENTITY + [f"{m}_percentile" for m in key]
    matches = []
    for r in similarity.similar_players(con, player_id, team_id, n, exclude_league).itertuples():
        matches.append({**stats_row(con, r.player_id, r.team_id, key_columns), "similarity": round(r.similarity, 3)})
    return {
        "applied": {"name": name, "team": team, "n": n, "exclude_league": exclude_league},
        "player": stats_row(con, player_id, team_id, key_columns),
        "method": "cosine similarity of the 17 metrics as z-scores within the position group, from -1 to 1: "
                  "it compares the shape of two profiles, not their level",
        "key_metrics": key,
        "key_metrics_are": "this player's most distinctive metrics (furthest from the group average), "
                           "shown as percentiles for every player",
        "percentiles_against": peer_group(con, match["position_group"]),
        "players": matches,
    }


def compare_players(players):
    """Two to five named players' seasons side by side."""
    con = connection()
    if not 2 <= len(players) <= 5:
        raise ToolError("give between 2 and 5 players")
    for p in players:
        if not isinstance(p, dict) or not isinstance(p.get("name"), str):
            raise ToolError('each player must be an object like {"name": "Payet"} or {"name": "Danilo", "team": "Porto"}')
    matches = [names.resolve(con, p["name"], p.get("team")) for p in players]
    unresolved = [m for m in matches if m["status"] != "found"]
    if unresolved:
        return {"status": "unresolved", "applied": {"players": players},
                "message": "some names did not resolve to exactly one player; nothing was compared",
                "unresolved": unresolved}
    seasons = [(m["player_id"], m["team_id"]) for m in matches]
    if len(set(seasons)) < len(seasons):
        raise ToolError("the same player-season was named twice")
    result = {"applied": {"players": players}, "players": [profile(con, m) for m in matches]}
    groups = {m["player_name"]: m["position_group"] for m in matches}
    if len(set(groups.values())) > 1:
        result["warning"] = ("these players are in different position groups ("
                             + ", ".join(f"{n}: {g}" for n, g in groups.items())
                             + "). Each percentile is against the player's own group, so percentiles are not "
                               "comparable across them; compare the per-90 values instead, and say so.")
    return result


def run_sql(query):
    """One read-only SELECT against the database, through the safety layers."""
    con = connection()
    try:
        columns, rows = safety.run_query(con, safety.check_query(con, query))
    except safety.UnsafeQuery as e:
        raise ToolError(f"query refused: {e}") from None
    except duckdb.Error as e:
        raise ToolError(f"query failed: {e}") from None
    result = {"applied": {"query": query}, "columns": columns, "row_count": len(rows),
              "rows": [dict(zip(columns, map(json_value, row))) for row in rows[:MAX_ROWS]],
              "truncated": len(rows) > MAX_ROWS}
    if len(rows) == safety.MAX_ROWS:
        result["message"] = (f"the query returned at least {safety.MAX_ROWS} rows (the cap); only the first "
                             f"{MAX_ROWS} are shown. Aggregate, filter or ORDER BY ... LIMIT to see what matters.")
    elif result["truncated"]:
        result["message"] = f"only the first {MAX_ROWS} of {len(rows)} rows are shown"
    return result


def radar_chart(name, team=None):
    """Draw the player's percentile radar and return where the PNG is."""
    con = connection()
    match = names.resolve(con, name, team)
    if match["status"] != "found":
        return match
    if match["position_group"] == "GK":
        raise ToolError("no radar for goalkeepers: the 17 metrics describe outfield play")
    path = radar.radar_chart(con, match["player_id"], match["team_id"])
    return {"applied": {"name": name, "team": team}, "matched": match,
            "path": path.relative_to(ROOT).as_posix()}


FINISHING_COLUMNS = ["player_id", "player_name", "team", "league", "minutes", "shots", "goals",
                     "expected_goals_avg_finisher", "above_per100_mean", "above_per100_5", "above_per100_95"]
# The fields a memo may use as shortlist columns for finishing (grounding accepts them).
FINISHING_FIELDS = FINISHING_COLUMNS[4:] + ["p_better_pct"]


def finishing_rows(con, where, params, limit):
    rows = con.execute(f"""
        WITH season_minutes AS (   -- all clubs: the xG model pools a player's shots across clubs
            SELECT player_id, round(sum(minutes))::INTEGER AS minutes FROM player_seasons GROUP BY player_id
        )
        SELECT {', '.join(FINISHING_COLUMNS)}, p_better
        FROM finishing_skill LEFT JOIN season_minutes USING (player_id)
        WHERE {where} ORDER BY theta_mean DESC LIMIT {int(limit)}
    """, params).fetchall()
    out = []
    for row in rows:
        item = {c: (round(v, 2) if isinstance(v, float) else v) for c, v in zip(FINISHING_COLUMNS, row)}
        item["p_better_pct"] = round(100 * row[-1], 1)
        out.append(item)
    return out


def finishing_skill(name=None, league=None, limit=10):
    """Finishing skill from the Bayesian xG project: one player, or a ranking."""
    con = connection()
    if not 1 <= limit <= MAX_ROWS:
        raise ToolError(f"limit must be between 1 and {MAX_ROWS}")
    if league is not None:
        check_choice("league", league, LEAGUE_NAMES)
    about = ("From the separate Bayesian xG project, fitted on 2015/16 non-penalty shots in these four leagues, "
             "players with at least 30 shots. above_per100: goals above an average finisher per 100 of the "
             "player's own shots (mean, then a 90% interval from _5 to _95). p_better_pct: the probability that "
             "the player is a better finisher than average. Ranked by the estimated skill. A team like 'Genoa / AC Milan' "
             "means the player's shots at both clubs were pooled; minutes are the total across those clubs.")
    applied = {"name": name, "league": league, "limit": limit}
    if name is None:
        where, params = ("contains(league, ?)", [league]) if league else ("true", [])
        return {"applied": applied, "about": about, "players": finishing_rows(con, where, params, limit)}
    player_ids, _ = names.matching_players(con, name)
    rows = finishing_rows(con, "list_contains(?, player_id)", [[int(i) for i in player_ids]], MAX_ROWS)
    if not rows:
        return {"status": "not_found", "applied": applied,
                "message": f"no player matching {name!r} is in the finishing model (it needs at least 30 shots)"}
    if len(rows) > 1:
        return {"status": "ambiguous", "applied": applied, "candidates": rows,
                "message": f"{len(rows)} players matching {name!r} are in the finishing model; ask which one"}
    return {"status": "found", "applied": applied, "about": about, "players": rows}


# ---------- descriptions and JSON schemas for the Claude API ----------

def string(description, choices=None):
    schema = {"type": "string", "description": description}
    if choices:
        schema["enum"] = choices
    return schema


def integer(description):
    return {"type": "integer", "description": description}


def schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


NAME = string("The player's name as the scout wrote it. Accents and small typos are fine.")
TEAM = string("Optional: part of the club's name, to pick between players or a player's two clubs.")
LEAGUE = string("Optional: one league.", LEAGUE_NAMES)
NOT_FOUND_RULE = ("If the result's status is not 'found', it lists candidates instead: ask the scout which "
                  "player they mean, or call again with `team`. Never pick a candidate yourself.")

TOOLS = {
    "search_players": {
        "function": search_players,
        "description": (
            "Find players in one position group whose 2015/16 numbers pass filters, sorted by a metric. "
            "Use it for every 'find me ...', 'who are the best at ...' or 'which ... in league X' question. "
            "Each filter is {metric, op, value} for a raw value (per 90, or a completion %) or "
            "{metric, op, percentile} for a percentile (0-100). Percentiles are against the whole position "
            "group across all four leagues, also when `league` is set. To compare with a named player, get "
            "their numbers from player_profile first and use those as filter values. Only players with at "
            f"least {MIN_MINUTES} minutes have statistics. Returns at most {MAX_ROWS} players and the total "
            "number that matched."),
        "input_schema": schema({
            "position_group": string("GK goalkeepers, CB centre-backs, FB full-backs, CM central midfielders, "
                                     "AM attacking midfielders, W wingers, ST strikers.", POSITION_GROUPS),
            "filters": {"type": "array", "description": "Conditions every player must meet. May be empty.",
                        "items": schema({
                            "metric": string("The metric.", list(METRICS)),
                            "op": string("Comparison.", OPERATORS),
                            "value": {"type": "number", "description": "Threshold on the metric's value."},
                            "percentile": {"type": "number", "description": "Threshold on its percentile, 0-100."},
                        }, ["metric", "op"])},
            "league": LEAGUE,
            "min_minutes": integer(f"Minimum minutes played, at least {MIN_MINUTES} (the default)."),
            "sort_by": string("Metric to sort by. Default: the first filter's metric, else minutes.",
                              list(METRICS) + ["minutes"]),
            "order": string("desc (default, highest first) or asc.", ["desc", "asc"]),
            "limit": integer(f"How many players to return, 1-{MAX_ROWS}. Default 10."),
        }, ["position_group"]),
    },
    "player_profile": {
        "function": player_profile,
        "description": (
            "Get one player's 2015/16 season: team, league, position group, minutes, and all 17 metrics "
            "with their percentiles in the position group. Call it whenever the question names a player, "
            "before using their numbers. Pass completion metrics are pulled toward the group average when "
            "attempts are few; raw_value is the plain completion %. " + NOT_FOUND_RULE),
        "input_schema": schema({"name": NAME, "team": TEAM}, ["name"]),
    },
    "similar_players": {
        "function": similar_players,
        "description": (
            "Find the players whose statistical profile is most similar to a named player's, within the "
            "same position group, from all four leagues. Use it for 'players like X', 'a replacement for X' "
            "or 'similar players in other leagues' (set exclude_league). Each result has a similarity score "
            "(-1 to 1) and the percentiles of the named player's most distinctive metrics, so you can say "
            "what the two have in common. Not available for goalkeepers. " + NOT_FOUND_RULE),
        "input_schema": schema({
            "name": NAME, "team": TEAM,
            "n": integer(f"How many similar players, 1-{MAX_SIMILAR}. Default 10."),
            "exclude_league": string("Optional: leave out players from this league.", LEAGUE_NAMES),
        }, ["name"]),
    },
    "compare_players": {
        "function": compare_players,
        "description": (
            "Put 2-5 named players' 2015/16 seasons side by side: minutes and all 17 metrics with "
            "percentiles. Use it when the question names several players to compare. If they are in "
            "different position groups the result has a warning, because their percentiles are then "
            "against different peer groups. If any name does not resolve, nothing is compared and the "
            "candidates are listed: ask the scout, or call again with `team`."),
        "input_schema": schema({
            "players": {"type": "array", "description": "The players to compare, 2 to 5.",
                        "items": schema({"name": NAME, "team": TEAM}, ["name"])},
        }, ["players"]),
    },
    "run_sql": {
        "function": run_sql,
        "description": (
            "Run one read-only SELECT on the DuckDB database, for questions the other tools cannot answer: "
            "team-level numbers, event counts, custom aggregations. Prefer the other tools for player "
            "metrics and percentiles. Exactly one SELECT; only the tables below; no table functions "
            "(read_csv and the like) and no settings. The query runs inside a LIMIT of "
            f"{safety.MAX_ROWS} with a {safety.TIMEOUT_SECONDS}-second timeout; the first {MAX_ROWS} rows "
            "come back with the true row count. Coordinates are StatsBomb's: x 0-120 toward the opponent's "
            "goal, y 0-80. Minutes include stoppage time."),
        "input_schema": schema({"query": string("One DuckDB SELECT statement.")}, ["query"]),
    },
    "radar_chart": {
        "function": radar_chart,
        "description": (
            "Draw one player's percentile radar (all 17 metrics, coloured by category) as a PNG and return "
            "its path. Use it when the scout asks for a chart, or for each player of a final shortlist. "
            "Not available for goalkeepers. " + NOT_FOUND_RULE),
        "input_schema": schema({"name": NAME, "team": TEAM}, ["name"]),
    },
    "finishing_skill": {
        "function": finishing_skill,
        "description": (
            "Finishing skill from a separate Bayesian xG model: goals above an average finisher per 100 "
            "shots, with a 90% interval and the probability of being better than average. Covers players "
            "with at least 30 non-penalty shots. Give `name` for one player, or leave it out for a ranking "
            "of the best finishers (optionally in one league). Use it for questions about finishing or "
            "converting chances."),
        "input_schema": schema({
            "name": string("Optional: one player's name. Leave out for a ranking."),
            "league": LEAGUE,
            "limit": integer(f"Ranking length, 1-{MAX_ROWS}. Default 10."),
        }),
    },
}


def available_tools():
    """TOOLS, without finishing_skill when the xG project's table was not imported."""
    has_finishing = "finishing_skill" in safety.project_tables(connection())
    return {name: t for name, t in TOOLS.items() if name != "finishing_skill" or has_finishing}


def table_summary(con):
    """Every table run_sql may read, with its columns, one line per table."""
    rows = con.execute("""
        SELECT table_name, string_agg(column_name, ', ' ORDER BY ordinal_position)
        FROM information_schema.columns WHERE table_schema = 'main'
        GROUP BY table_name ORDER BY table_name
    """).fetchall()
    return "\n".join(f"{table}({columns})" for table, columns in rows)


def tool_schemas():
    """The tool definitions to send to the Claude API. run_sql's description
    gets the database's tables and columns, read from the database itself so
    it can never drift from the real schema."""
    definitions = []
    for name, tool in available_tools().items():
        description = tool["description"]
        if name == "run_sql":
            description += "\n\nTables:\n" + table_summary(connection())
        definitions.append({"name": name, "description": description, "input_schema": tool["input_schema"]})
    return definitions


# ---------- the one door the agent loop uses ----------

JSON_TYPES = {"string": str, "integer": int, "number": (int, float), "array": list, "object": dict}


def check_arguments(name, tool_input, input_schema):
    """Top-level argument names and types against the tool's schema. Nested
    values (filters, players) are checked inside the tools themselves."""
    if not isinstance(tool_input, dict):
        raise ToolError(f"{name} takes an object of named arguments")
    properties = input_schema["properties"]
    unknown = set(tool_input) - set(properties)
    if unknown:
        raise ToolError(f"{name} has no argument {', '.join(sorted(unknown))}; it takes: {', '.join(properties)}")
    missing = [p for p in input_schema["required"] if p not in tool_input]
    if missing:
        raise ToolError(f"{name} needs {', '.join(missing)}")
    for arg, value in tool_input.items():
        expected = properties[arg]["type"]
        is_bool = isinstance(value, bool)   # in Python, True is also an int
        if value is not None and (is_bool or not isinstance(value, JSON_TYPES[expected])):
            article = "an" if expected[0] in "aeiou" else "a"
            raise ToolError(f"{name}: {arg} must be {article} {expected}, got {value!r}")


def run_tool(name, tool_input):
    """Run one tool call from the model. Returns (JSON text, is_error).

    It never raises: a bad call becomes an error result whose message tells
    the model what to fix, which is how the API expects tool errors to come
    back (a tool_result with is_error true). Every result, error or not, goes
    through safety.redact before it leaves.
    """
    tools = available_tools()
    try:
        if name not in tools:
            raise ToolError(f"unknown tool {name!r}; the tools are: {', '.join(tools)}")
        check_arguments(name, tool_input, tools[name]["input_schema"])
        result, is_error = tools[name]["function"](**tool_input), False
    except ToolError as e:
        result, is_error = {"error": str(e)}, True
    except Exception as e:   # a bug in a tool: report it, so the model can carry on without it
        result, is_error = {"error": f"the tool failed: {type(e).__name__}: {e}"}, True
    return safety.redact(json.dumps(result, ensure_ascii=False)), is_error
