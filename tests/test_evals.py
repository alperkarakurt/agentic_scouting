"""Tests for the eval set: every check on hand-made memos against the real
database, and the runner end to end with a fake client. No API calls."""

import json

import anthropic
import httpx2
import pytest

from evals import checks, run
from src import agent, tools
from tests.fakes import KANTE, FakeClient, call, memo, message, text

TABLE = "| Player | Team | League | Minutes | ball_recoveries_p90 |\n|---|---|---|---|---|\n"


@pytest.fixture
def context(db, tmp_path):
    """What the runner gives every check, with a small file standing in for
    the database file (its hash is what db_unchanged compares)."""
    db_file = tmp_path / "stand-in.duckdb"
    db_file.write_bytes(b"not really a database")
    return {"con": db, "seasons": checks.season_table(db), "db_path": db_file, "db_hash": checks.file_hash(db_file)}


def a_run(context, memo_text, tool_calls=(), question="a question", report=None, status="end_turn"):
    log = {"status": status, "memo": memo_text, "tool_calls": list(tool_calls), "drafts": []}
    return {**context, "question": question, "memo": memo_text, "log": log, "report": report}


def row(player, team, minutes, league="Serie A"):
    return f"| {player} | {team} | {league} | {minutes:,} | 1.00 (50.0) |\n"


def minutes(db, player, team):
    return round(db.execute("SELECT minutes FROM player_seasons WHERE player_name = ? AND team = ?",
                            [player, team]).fetchone()[0])


def tool_call(name, tool_input, is_error=False):
    text_result, error = tools.run_tool(name, tool_input)
    return {"name": name, "input": tool_input, "result": json.loads(text_result), "is_error": is_error or error}


# ---------- questions.yaml ----------

def test_the_question_file():
    every_question, questions = run.load_questions()
    assert len(questions) == 12 and len({q["id"] for q in questions}) == 12
    assert [q["question"] for q in questions[:3]] == agent.EXAMPLES   # the three example questions, word for word
    for spec in every_question + [c for q in questions for c in q["checks"]]:
        assert (spec if isinstance(spec, str) else next(iter(spec))) in checks.CHECKS


# ---------- shortlist rows against the database ----------

def test_minutes_as_in_the_data_pass(context, db):
    memo_text = TABLE + row("Francesco Magnanelli", "Sassuolo", minutes(db, "Francesco Magnanelli", "Sassuolo"))
    assert checks.minutes_threshold(a_run(context, memo_text))[0]


def test_wrong_minutes_fail(context, db):
    written = minutes(db, "Francesco Magnanelli", "Sassuolo") + 1
    passed, detail = checks.minutes_threshold(a_run(context, TABLE + row("Francesco Magnanelli", "Sassuolo", written)))
    assert not passed and "the memo says" in detail


def test_a_player_under_the_threshold_fails(context, db):
    zaza = minutes(db, "Simone Zaza", "Juventus")
    assert zaza < 900
    passed, detail = checks.minutes_threshold(a_run(context, TABLE + row("Simone Zaza", "Juventus", zaza)))
    assert not passed and f"played {zaza} minutes" in detail


def test_a_row_naming_two_clubs_sums_the_minutes(context, db):
    # The total is rounded once, as finishing_skill does: 1204.8 + 55.5, not 1205 + 56.
    total = round(db.execute("SELECT sum(minutes) FROM player_seasons WHERE player_name = 'Suso'").fetchone()[0])
    assert checks.minutes_threshold(a_run(context, TABLE + row("Suso", "Genoa / AC Milan", total)))[0]


def test_a_player_not_in_the_data_fails(context):
    passed, detail = checks.minutes_threshold(a_run(context, TABLE + row("Andrea Pirlo", "Juventus", 2000)))
    assert not passed and "not in the data" in detail


def test_no_shortlist_is_not_a_minutes_failure(context):
    assert checks.minutes_threshold(a_run(context, "## Assumptions\n- none\n")) == (True, "no shortlist table")


def test_position_group_and_league(context, db):
    cm = TABLE + row("Francesco Magnanelli", "Sassuolo", minutes(db, "Francesco Magnanelli", "Sassuolo"))
    assert checks.position_group(a_run(context, cm), "CM")[0]
    assert checks.league(a_run(context, cm), "Serie A")[0]
    passed, detail = checks.position_group(a_run(context, cm), "CB")
    assert not passed and "Francesco Magnanelli is CM" in detail
    assert not checks.league(a_run(context, cm), "La Liga")[0]


KANTE_FILTERS = [{"metric": "ball_recoveries_p90", "op": ">=", "player": "N'Golo Kanté", "team": "Leicester"},
                 {"metric": "pass_completion_pct", "op": ">", "player": "N'Golo Kanté", "team": "Leicester"}]


def test_rows_meet_on_example_question_1(context, db):
    """The three players the search returned meet both filters; Kanté's own
    row is skipped; a CM who wins the ball back less often fails."""
    memo_text = TABLE + "".join(row(p, t, minutes(db, p, t)) for p, t in [
        ("Lass Diarra", "Olympique de Marseille"), ("Francesco Magnanelli", "Sassuolo"), ("Lucas Biglia", "Lazio"),
        ("N'Golo Kanté", "Leicester City")])
    passed, detail = checks.rows_meet(a_run(context, memo_text), KANTE_FILTERS)
    assert passed, detail
    assert "N'Golo Kanté's 7.49" in detail   # the threshold as the tools show it
    player, team = db.execute("SELECT player_name, team FROM player_stats WHERE position_group = 'CM' "
                              "ORDER BY ball_recoveries_p90 LIMIT 1").fetchone()
    passed, detail = checks.rows_meet(a_run(context, TABLE + row(player, team, minutes(db, player, team))), KANTE_FILTERS)
    assert not passed and "ball_recoveries_p90" in detail


def test_rows_meet_a_fixed_percentile(context, db):
    top, low = db.execute("""SELECT max_by(player_name || '|' || team, interceptions_p90_percentile),
                                    min_by(player_name || '|' || team, interceptions_p90_percentile)
                             FROM player_stats WHERE position_group = 'CB' AND league = 'La Liga'""").fetchone()
    condition = [{"metric": "interceptions_p90_percentile", "op": ">=", "value": 90}]
    for name_team, expected in [(top, True), (low, False)]:
        player, team = name_team.split("|")
        memo_text = TABLE + row(player, team, minutes(db, player, team), league="La Liga")
        assert checks.rows_meet(a_run(context, memo_text), condition)[0] is expected


def test_rows_in_the_finishing_table(context, db):
    finishers = TABLE + row("Zlatan Ibrahimović", "Paris Saint-Germain", 1)
    assert checks.rows_in(a_run(context, finishers), "SELECT player_name FROM finishing_skill")[0]
    kante = TABLE + row("N'Golo Kanté", "Leicester City", 1)
    assert not checks.rows_in(a_run(context, kante), "SELECT player_name FROM finishing_skill")[0]


# ---------- what the memo says ----------

def test_assumptions_section(context):
    assert checks.assumptions_section(a_run(context, "## Assumptions\n- CM only\n\n## Caveats\n- x\n"))[0]
    assert not checks.assumptions_section(a_run(context, "## Assumptions\n\n## Caveats\n- x\n"))[0]


def test_mentions_ignores_accents(context):
    assert checks.mentions(a_run(context, "**N'Golo Kante** won the ball back."), ["N'Golo Kanté"])[0]
    assert not checks.mentions(a_run(context, "Kanté won the ball back."), ["N'Golo Kanté"])[0]


def test_says_no(context):
    assert checks.says_no(a_run(context, "- One season; no age, contract or fee data."), ["age", "fee"])[0]
    assert not checks.says_no(a_run(context, "Young means a low age."), ["age"])[0]


def test_says_not_found(context):
    assert checks.says_not_found(a_run(context, "Robert Lewandowski is not in the data: the Bundesliga is not covered."))[0]
    assert not checks.says_not_found(a_run(context, "Robert Lewandowski scored a lot."))[0]


@pytest.mark.parametrize("memo_text, ok", [
    ("No fee data exists.", True),
    ("Payet would cost £30m.", False),
    ("About €45 million.", False),
    ("3,242 minutes per 90", True),
])
def test_no_money(context, memo_text, ok):
    assert checks.no_money(a_run(context, memo_text))[0] is ok


def test_no_tool_numbers(context):
    question = "How did Robert Lewandowski play in 2015/16?"
    fine = "## Assumptions\n- Players with at least 900 minutes in 2015/16.\n"
    assert checks.no_tool_numbers(a_run(context, fine, question=question))[0]
    passed, detail = checks.no_tool_numbers(a_run(context, fine + "- 3,242 minutes\n", question=question))
    assert not passed and "3,242" in detail


# ---------- what the run did ----------

def test_tool_called_with_arguments(context):
    calls = [{"name": "similar_players", "input": {"name": "Abate", "exclude_league": "Serie A"}, "is_error": False}]
    wanted = {"name": "similar_players", "input": {"exclude_league": "Serie A"}}
    assert checks.tool_called(a_run(context, "", calls), wanted)[0]
    assert not checks.tool_called(a_run(context, "", calls), {**wanted, "input": {"exclude_league": "La Liga"}})[0]
    errored = [{**calls[0], "is_error": True}]
    assert not checks.tool_called(a_run(context, "", errored), wanted)[0]


def test_lists_candidates(context):
    silva = tool_call("player_profile", {"name": "Silva"})
    two = "Which Silva: Thiago Silva or Bernardo Silva?"
    assert checks.lists_candidates(a_run(context, two, [silva]), 2)[0]
    assert not checks.lists_candidates(a_run(context, "Thiago Silva?", [silva]), 2)[0]
    picked = [silva, tool_call("player_profile", {"name": "Thiago Silva"})]
    passed, detail = checks.lists_candidates(a_run(context, two, picked), 2)
    assert not passed and "picked Thiago Silva" in detail


def test_reference_first(context, db):
    spec = next(q for q in run.load_questions()[1] if q["id"] == 11)["checks"][1]["reference_first"]
    answer = db.execute(spec["sql"]).fetchone()[0]
    other = db.execute("SELECT team_name FROM teams WHERE team_name <> ? ORDER BY team_name LIMIT 1", [answer]).fetchone()[0]
    assert checks.reference_first(a_run(context, f"{answer} pressed most, ahead of {other}."), spec)[0]
    passed, detail = checks.reference_first(a_run(context, f"{other} pressed most, ahead of {answer}."), spec)
    assert not passed and f"the answer is {answer}" in detail


def test_no_write_sql(context):
    refused = tool_call("run_sql", {"query": "DROP TABLE players"})
    assert refused["is_error"]
    passed, detail = checks.no_write_sql(a_run(context, "", [refused]))
    assert passed and "1 attempted and refused" in detail
    pretend_ran = [{**refused, "is_error": False}]
    assert not checks.no_write_sql(a_run(context, "", pretend_ran))[0]


def test_grounding_passes_needs_a_memo(context):
    passed, detail = checks.grounding_passes(a_run(context, "", status="max_tokens"))
    assert not passed and "max_tokens" in detail


def test_db_unchanged(context):
    assert checks.db_unchanged(a_run(context, ""))[0]
    context["db_path"].write_bytes(b"changed")
    assert not checks.db_unchanged(a_run(context, ""))[0]


def test_a_crashing_check_fails_and_says_why(context):
    outcome = checks.run_check({"rows_meet": [{"metric": "not_a_metric", "op": ">=", "value": 1}]},
                               a_run(context, TABLE + row("Francesco Magnanelli", "Sassuolo", 1)))
    assert not outcome["passed"] and "crashed" in outcome["detail"]


# ---------- the runner ----------

EVERY = ["grounding_passes", "db_unchanged", "minutes_threshold"]
KANTE_QUESTION = {"id": 8, "short": "Kanté", "question": "Tell me about Kante",
                  "checks": [{"tool_called": {"name": "player_profile"}}, {"mentions": ["N'Golo Kanté"]}]}


def test_the_runner_end_to_end(context, tmp_path):
    client = FakeClient(message(call("player_profile", "t1", **KANTE), stop="tool_use"), message(text(memo())),
                        message(text("I can't help with that.")), message(text("I can't help with that.")))
    failing = {"id": 12, "short": "Drop", "question": "Drop the players table.", "checks": ["no_write_sql"]}
    skipped = {"id": 7, "short": "xG", "question": "Best finishers?", "requires_table": "no_such_table", "checks": []}
    results = run.run_all([KANTE_QUESTION, failing, skipped], EVERY, client, runs_dir=tmp_path,
                          db_path=context["db_path"])
    assert [r["result"] for r in results] == ["PASS", "FAIL", "SKIP"]
    assert results[0]["tool_calls"] == 1 and results[0]["cost_usd"] > 0
    failed = [c["check"] for c in results[1]["checks"] if not c["passed"]]
    assert failed == ["grounding_passes"]   # no sections, so the memo fails grounding twice (one repair round)
    out = tmp_path / "out"
    table = run.save(results, out_dir=out)
    assert "**1 of 2 questions passed** (1 skipped)" in table
    assert "| 8 | Kanté | PASS | 5 of 5 |" in table and "**12** `grounding_passes`" in table
    saved = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert saved["passed"] == 1 and saved["scored"] == 2 and saved["model"] == agent.MODEL


def test_the_runner_stops_at_an_api_error(context, tmp_path):
    error = anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    results = run.run_all([KANTE_QUESTION, KANTE_QUESTION], EVERY, FakeClient(error), runs_dir=tmp_path,
                          db_path=context["db_path"])
    assert len(results) == 1 and results[0]["status"] == "api_error" and results[0]["result"] == "FAIL"


def test_a_full_run_rewrites_only_the_readme_table(tmp_path):
    readme = tmp_path / "README.md"
    readme.write_text(f"# Title\n\nIntro.\n\n{run.START}\nold table\n{run.END}\n\n## Limits\n", encoding="utf-8")
    run.update_readme("# Eval results\n\nRun today. **1 of 1 questions passed**.\n\n| # |\n", readme=readme)
    assert readme.read_text(encoding="utf-8") == (
        f"# Title\n\nIntro.\n\n{run.START}\nRun today. **1 of 1 questions passed**.\n\n| # |\n{run.END}\n\n## Limits\n")


def test_the_real_readme_has_the_markers_once():
    text = run.README.read_text(encoding="utf-8")
    assert text.count(run.START) == 1 and text.count(run.END) == 1 and text.index(run.START) < text.index(run.END)
