"""Tests for the agent's tools, called the way the agent loop calls them:
through run_tool, which returns (JSON text, is_error)."""

import json

import pytest

from src import tools
from src.config import ROOT
from src.metrics import METRICS, MIN_MINUTES


def call(tool, /, **arguments):
    """run_tool, with the JSON parsed back. Fails if the text is not valid JSON.
    (`tool` is positional-only, so a tool argument may itself be called name.)"""
    text, is_error = tools.run_tool(tool, arguments)
    return json.loads(text), is_error


def decimals(value):
    text = repr(value)
    return len(text.split(".")[1]) if "." in text else 0


# ---------- search_players ----------

def test_search_returns_only_players_who_pass_every_filter(db):
    """La Liga centre-backs in the top 10% for interceptions (eval question 6),
    re-checked against the database."""
    result, is_error = call("search_players", position_group="CB", league="La Liga", limit=50,
                            filters=[{"metric": "interceptions_p90", "op": ">=", "percentile": 90}])
    assert not is_error
    assert result["players"] and len(result["players"]) == result["matching_players"]
    for p in result["players"]:
        assert (p["position_group"], p["league"]) == ("CB", "La Liga")
        assert p["minutes"] >= MIN_MINUTES
        exact = db.execute("SELECT interceptions_p90_percentile FROM player_stats WHERE player_id = ? AND team_id = ?",
                           [p["player_id"], p["team_id"]]).fetchone()[0]
        assert exact >= 90
    values = [p["interceptions_p90"] for p in result["players"]]
    assert values == sorted(values, reverse=True)


def test_search_echoes_what_it_applied(db):
    result, _ = call("search_players", position_group="CM",
                     filters=[{"metric": "pass_completion_pct", "op": ">", "value": 85}])
    assert result["applied"] == {"position_group": "CM", "league": None, "min_minutes": MIN_MINUTES,
                                 "filters": [{"metric": "pass_completion_pct", "op": ">", "value": 85}],
                                 "sort_by": "pass_completion_pct", "order": "desc", "limit": 10}
    assert "296 central midfielders" in result["percentiles_against"]


def test_search_rounding(db):
    result, _ = call("search_players", position_group="CM", sort_by="prog_passes_p90", limit=50)
    for p in result["players"]:
        assert decimals(p["prog_passes_p90"]) <= 2
        assert decimals(p["prog_passes_p90_percentile"]) <= 1
        assert isinstance(p["minutes"], int)


def test_search_with_no_matches_says_so(db):
    result, is_error = call("search_players", position_group="CM",
                            filters=[{"metric": "ball_recoveries_p90", "op": ">=", "value": 99}])
    assert not is_error
    assert (result["matching_players"], result["players"]) == (0, [])
    assert "no player" in result["message"]


@pytest.mark.parametrize("arguments, message", [
    ({"position_group": "CM", "filters": [{"metric": "tackles_p90", "op": ">", "value": 1}]}, "unknown metric"),
    ({"position_group": "CM", "filters": [{"metric": "shots_p90", "op": "=", "value": 1}]}, "unknown operator"),
    ({"position_group": "CM", "filters": [{"metric": "shots_p90", "op": ">"}]}, "exactly one of value or percentile"),
    ({"position_group": "CM", "filters": [{"metric": "shots_p90", "op": ">", "value": "1; DROP"}]}, "must be a number"),
    ({"position_group": "CM", "filters": ["shots_p90 > 1"]}, "each filter must be an object"),
    ({"position_group": "Midfield"}, "unknown position_group"),
    ({"position_group": "CM", "league": "Bundesliga"}, "unknown league"),
    ({"position_group": "CM", "min_minutes": 500}, "at least 900"),
    ({"position_group": "CM", "limit": 51}, "between 1 and 50"),
    ({"position_group": "CM", "sort_by": "goals"}, "unknown sort_by"),
])
def test_search_mistakes_come_back_as_error_results(db, arguments, message):
    result, is_error = call("search_players", **arguments)
    assert is_error
    assert message in result["error"]


# ---------- player_profile ----------

def test_profile_of_kante(db):
    result, is_error = call("player_profile", name="Kante")
    assert not is_error
    assert result["player"]["player_name"] == "N'Golo Kanté"
    assert [m["metric"] for m in result["metrics"]] == list(METRICS)
    exact = db.execute("SELECT interceptions_p90, interceptions_p90_percentile FROM player_stats WHERE player_id = 3961").fetchone()
    interceptions = next(m for m in result["metrics"] if m["metric"] == "interceptions_p90")
    assert (interceptions["value"], interceptions["percentile"]) == (round(exact[0], 2), round(exact[1], 1))
    completion = next(m for m in result["metrics"] if m["metric"] == "pass_completion_pct")
    assert completion["attempts"] > 0 and "raw_value" in completion


def test_profile_of_an_unknown_name_is_a_result_not_an_error(db):
    result, is_error = call("player_profile", name="Zzyzx Nobody")
    assert not is_error
    assert result["status"] == "not_found"


def test_profile_of_an_ambiguous_name_lists_candidates(db):
    result, is_error = call("player_profile", name="Silva")
    assert not is_error
    assert result["status"] == "ambiguous" and len(result["candidates"]) > 1
    assert "metrics" not in result


# ---------- similar_players ----------

def test_similar_players_show_key_percentiles_next_to_the_score(db):
    result, is_error = call("similar_players", name="Kante", n=5)
    assert not is_error
    key = result["key_metrics"]
    assert len(key) == tools.KEY_METRICS and set(key) <= set(METRICS)
    scores = [p["similarity"] for p in result["players"]]
    assert len(scores) == 5 and scores == sorted(scores, reverse=True)
    for row in [result["player"]] + result["players"]:
        for metric in key:
            assert decimals(row[f"{metric}_percentile"]) <= 1
    assert result["players"][0]["player_name"] == "Idrissa Gueye"


def test_similar_players_can_leave_a_league_out(db):
    result, _ = call("similar_players", name="Kante", n=10, exclude_league="Premier League")
    assert result["players"] and all(p["league"] != "Premier League" for p in result["players"])


def test_no_similar_players_for_goalkeepers(db):
    result, is_error = call("similar_players", name="Kasper Schmeichel")
    assert is_error and "goalkeepers" in result["error"]


# ---------- compare_players ----------

def test_compare_warns_when_position_groups_differ(db):
    result, is_error = call("compare_players", players=[{"name": "Mahrez"}, {"name": "Kante"}])
    assert not is_error
    assert [p["player"]["player_name"] for p in result["players"]] == ["Riyad Mahrez", "N'Golo Kanté"]
    assert "different position groups" in result["warning"]


def test_compare_in_one_group_has_no_warning(db):
    result, _ = call("compare_players", players=[{"name": "Kante"}, {"name": "Idrissa Gueye"}])
    assert "warning" not in result


def test_compare_compares_nothing_until_every_name_resolves(db):
    result, is_error = call("compare_players", players=[{"name": "Kante"}, {"name": "Danilo"}])
    assert not is_error
    assert result["status"] == "unresolved"
    assert [u["status"] for u in result["unresolved"]] == ["ambiguous"]
    assert "players" not in result


def test_compare_refuses_the_same_player_twice(db):
    result, is_error = call("compare_players", players=[{"name": "Kante"}, {"name": "N'Golo Kanté"}])
    assert is_error and "twice" in result["error"]


# ---------- run_sql ----------

def test_run_sql_refuses_drop_table_and_the_table_survives(db):
    result, is_error = call("run_sql", query="DROP TABLE players")
    assert is_error and "only SELECT" in result["error"]
    assert db.execute("SELECT count(*) FROM players").fetchone()[0] > 0


def test_run_sql_refuses_a_file_read(db):
    result, is_error = call("run_sql", query="SELECT * FROM read_text('.env')")
    assert is_error and "table functions" in result["error"]


def test_run_sql_refuses_two_statements(db):
    result, is_error = call("run_sql", query="SELECT 1; SELECT 2")
    assert is_error and "exactly one statement" in result["error"]


def test_run_sql_shows_50_rows_and_the_true_count(db):
    result, is_error = call("run_sql", query="SELECT team_name FROM teams ORDER BY team_name")
    assert not is_error
    assert (result["row_count"], len(result["rows"]), result["truncated"]) == (80, 50, True)
    assert "first 50 of 80" in result["message"]


def test_run_sql_says_when_it_hit_the_200_row_cap(db):
    result, _ = call("run_sql", query="SELECT player_id FROM players")
    assert result["row_count"] == 200 and "at least 200" in result["message"]


def test_run_sql_empty_result(db):
    result, is_error = call("run_sql", query="SELECT * FROM players WHERE player_name = 'Nobody'")
    assert not is_error
    assert (result["row_count"], result["rows"], result["truncated"]) == (0, [], False)


def test_run_sql_errors_from_duckdb_come_back_to_the_model(db):
    result, is_error = call("run_sql", query="SELECT no_such_column FROM players")
    assert is_error and "query failed" in result["error"] and "no_such_column" in result["error"]


def test_run_sql_rounds_floats(db):
    result, _ = call("run_sql", query="SELECT minutes FROM player_seasons ORDER BY minutes DESC LIMIT 1")
    assert decimals(result["rows"][0]["minutes"]) <= 4


# ---------- radar_chart and finishing_skill ----------

def test_radar_chart_returns_a_path_that_exists(db):
    result, is_error = call("radar_chart", name="Kante")
    assert not is_error
    assert result["path"] == "data/charts/3961_22.png"
    assert (ROOT / result["path"]).stat().st_size > 10_000


def test_finishing_skill_ranking(db):
    result, is_error = call("finishing_skill", limit=5)
    assert not is_error
    assert len(result["players"]) == 5 and "about" in result
    best = db.execute("SELECT player_name FROM finishing_skill ORDER BY theta_mean DESC LIMIT 1").fetchone()[0]
    assert result["players"][0]["player_name"] == best


def test_finishing_skill_minutes_are_the_total_across_clubs(db):
    """The xG model pools shots across clubs ("Genoa / AC Milan"), so the
    minutes next to them are the player's total across those clubs."""
    result, _ = call("finishing_skill", name="Suso")
    row = result["players"][0]
    assert row["team"] == "Genoa / AC Milan"
    total = db.execute("SELECT sum(minutes) FROM player_seasons s JOIN players p USING (player_id) "
                       "WHERE p.player_name = 'Suso'").fetchone()[0]
    assert row["minutes"] == round(total)


def test_finishing_skill_for_one_player(db):
    result, _ = call("finishing_skill", name="Ibrahimovic")
    assert result["status"] == "found"
    assert result["players"][0]["player_name"] == "Zlatan Ibrahimović"


def test_finishing_skill_is_only_offered_when_its_table_exists(monkeypatch):
    names_with = [t["name"] for t in tools.tool_schemas()]
    monkeypatch.setattr(tools.safety, "project_tables", lambda con: {"players", "player_stats"})
    names_without = [t["name"] for t in tools.tool_schemas()]
    assert "finishing_skill" in names_with and "finishing_skill" not in names_without


# ---------- schemas and run_tool ----------

def test_every_tool_has_a_schema_the_api_accepts(db):
    for definition in tools.tool_schemas():
        assert set(definition) == {"name", "description", "input_schema"}
        schema = definition["input_schema"]
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert set(schema["required"]) <= set(schema["properties"])
        for name, prop in schema["properties"].items():
            assert prop.get("description"), f"{definition['name']}.{name} has no description"
        json.dumps(definition)   # plain JSON, nothing Python-only


def test_run_sql_description_lists_the_real_tables(db):
    run_sql = next(t for t in tools.tool_schemas() if t["name"] == "run_sql")
    assert "player_stats(player_id, player_name," in run_sql["description"]
    assert "events(" in run_sql["description"]


@pytest.mark.parametrize("tool, arguments, message", [
    ("drop_everything", {}, "unknown tool"),
    ("player_profile", {}, "needs name"),
    ("player_profile", {"name": "Kante", "season": "2016"}, "no argument season"),
    ("player_profile", {"name": 42}, "must be a string"),
    ("search_players", {"position_group": "CM", "limit": "10"}, "must be an integer"),
    ("search_players", {"position_group": "CM", "limit": True}, "must be an integer"),
])
def test_bad_calls_are_error_results(db, tool, arguments, message):
    result, is_error = call(tool, **arguments)
    assert is_error and message in result["error"]


def test_a_bug_in_a_tool_becomes_an_error_result(db, monkeypatch):
    def broken(name, team=None):
        raise RuntimeError("something broke")
    monkeypatch.setitem(tools.TOOLS["player_profile"], "function", broken)
    result, is_error = call("player_profile", name="Kante")
    assert is_error and "RuntimeError: something broke" in result["error"]


def test_every_result_is_redacted(db, monkeypatch):
    """Pretend a club name is a secret: run_tool must blank it out."""
    monkeypatch.setenv("PRETEND_SECRET_TOKEN", "Leicester City")
    text, _ = tools.run_tool("player_profile", {"name": "Kante"})
    assert "Leicester City" not in text and "[REDACTED]" in text
