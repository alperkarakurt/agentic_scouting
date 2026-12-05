"""Tests for the grounding check, on hand-made memos and tool results."""

import pytest

from src import grounding

QUESTION = "Find central midfielders in the top 10% for ball recoveries."
GLOSSARY = {
    "ball_recoveries_p90": "Ball recoveries per 90: recoveries that were not failures.",
    "prog_passes_p90": "Progressive passes per 90: completed passes that end at least 25% closer to goal.",
    "pass_completion_pct": "Pass completion %: completed passes over attempted passes.",
}
SEARCH = {
    "applied": {"position_group": "CM", "min_minutes": 900,
                "filters": [{"metric": "ball_recoveries_p90", "op": ">=", "percentile": 90}]},
    "percentiles_against": "the 296 central midfielders (CM) with at least 900 minutes in the four leagues",
    "matching_players": 30,
    "players": [
        {"player_name": "Lass Diarra", "team": "Olympique de Marseille", "league": "Ligue 1", "minutes": 2186,
         "ball_recoveries_p90": 9.22, "ball_recoveries_p90_percentile": 100.0},
        {"player_name": "Lucas Biglia", "team": "Lazio", "league": "Serie A", "minutes": 2438,
         "ball_recoveries_p90": 7.94, "ball_recoveries_p90_percentile": 98.3},
    ],
}
PROFILE = {
    "player": {"player_name": "N'Golo Kanté", "team": "Leicester City", "league": "Premier League", "minutes": 3242},
    "metrics": [
        {"metric": "ball_recoveries_p90", "value": 7.49, "percentile": 97.6},
        {"metric": "pass_completion_pct", "value": 81.8, "percentile": 54.2, "raw_value": 81.8, "attempts": 1468},
    ],
}
RESULTS = [SEARCH, PROFILE]

GOOD = """## Question
Which central midfielders are in the top 10% for ball recoveries?

## Assumptions
1. "Top 10%" means ball_recoveries_p90 at the 90th percentile or above.
- Central midfielders (CM) with at least 900 minutes: 296 players, 30 of them pass.

## Shortlist
| Player | Team | League | Minutes | ball_recoveries_p90 |
|---|---|---|---|---|
| Lass Diarra | Olympique de Marseille | Ligue 1 | 2,186 | 9.22 (100.0) |
| **Lucas Biglia** | Lazio | Serie A | 2,438 | 7.94 (98.3) |

## Players
**Lass Diarra** recovered the ball 9.22 times per 90 in 2015/16, the top percentile (100.0).

**Lucas Biglia** recovered 7.9 per 90 over 2,438 minutes, fewer than Diarra's 9.22.

## Caveats
- One season of data; no age, contract or fee information.

## Metric definitions
- ball_recoveries_p90: Ball recoveries per 90: recoveries that were not failures.
- prog_passes_p90 ends at least 25% closer to goal.
"""


def run(memo, results=RESULTS):
    return grounding.check(memo, results, QUESTION, GLOSSARY)


def checks(report):
    return [p["check"] for p in report["problems"]]


# ---------- reading numbers ----------

@pytest.mark.parametrize("text, expected", [
    ("3,242 minutes", [(3242, 0)]),
    ("85.3% of passes", [(85.3, 1)]),
    ("-0.4 above average", [(-0.4, 1)]),
    ("−0.4 with a Unicode minus", [(-0.4, 1)]),
    ("the 90th percentile", [(90, 0)]),
    ("scored 3.", [(3, 0)]),
    ("7-8 per match", [(7, 0), (8, 0)]),
    ("p90 xG x2 3.5x", []),          # parts of words are not numbers
    ("the 2015/16 season", []),      # a season label, not two numbers
    ("7.49 per 90, per-90", [(7.49, 2)]),   # a unit, not a number
    ("Bastia, Ligue 1, ST", []),      # a league's name (questions 9 and 10 of the first eval run)
    ("1.81 goals per 100 shots", [(1.81, 2)]),   # the finishing model's unit (question 7)
    ("(98.3)", [(98.3, 1)]),
])
def test_read_numbers(text, expected):
    assert [(n["value"], n["decimals"]) for n in grounding.read_numbers(text)] == expected


def test_list_markers_are_not_claims():
    assert [n["value"] for n in grounding.memo_numbers("2. Ball recoveries of 7.49")] == [7.49]


@pytest.mark.parametrize("written, value, ok", [
    ("7.5", 7.49, True),      # rounded to 1 decimal
    ("7.6", 7.49, False),
    ("98", 98.3, True),       # rounded to a whole number
    ("0.12", 0.125, True),    # round half to even...
    ("0.13", 0.125, True),    # ...and half up both accepted
    ("0.14", 0.125, False),
    ("3,242", 3242, True),
    ("3,243", 3242, False),
    ("81.8%", 81.8, True),
])
def test_rounding_tolerance(written, value, ok):
    number = grounding.read_numbers(written)[0]
    assert grounding.traces(number, [value]) is ok


# ---------- whole memos ----------

def test_a_grounded_memo_passes():
    report = run(GOOD)
    assert report["passed"], report["problems"]
    assert report["untraced"] == 0
    assert report["traced"]["tool results (that player's row)"] == 6   # 2 rows x (minutes, value, percentile)
    assert report["traced"]["the question"] == 2                         # "top 10%", twice
    assert report["traced"]["metric definitions"] == 1                   # 25%
    assert grounding.summary(report).startswith(f"Grounding check: all {report['numbers']} numbers traced")


def test_an_invented_number_fails():
    report = run(GOOD.replace("30 of them pass", "31 of them pass"))
    assert checks(report) == ["untraced number"]
    assert "31" in report["problems"][0]["detail"]
    assert grounding.summary(report).startswith("Grounding check FAILED: 1 of")


def test_a_computed_difference_fails():
    report = run(GOOD.replace("fewer than Diarra's 9.22", "1.28 fewer than Diarra"))
    assert checks(report) == ["untraced number"]


# ---------- the shortlist table ----------

def test_swapped_percentiles_are_caught():
    memo = GOOD.replace("| 9.22 (100.0) |", "| 9.22 (98.3) |")
    report = run(memo)
    assert checks(report) == ["table cell is not this player's value"]
    assert "98.3 as the percentile" in report["problems"][0]["detail"]


def test_another_players_value_in_a_row_is_caught():
    report = run(GOOD.replace("| 2,438 | 7.94 (98.3) |", "| 2,438 | 9.22 (98.3) |"))
    assert checks(report) == ["table cell is not this player's value"]


def test_an_invented_player_is_caught():
    memo = GOOD.replace("| **Lucas Biglia** | Lazio |", "| Andrea Pirlo | Lazio |")
    assert "player not in any tool result" in checks(run(memo))


def test_wrong_team_and_minutes_are_caught():
    memo = GOOD.replace("| **Lucas Biglia** | Lazio | Serie A | 2,438 |", "| **Lucas Biglia** | Roma | Serie A | 2,348 |")
    assert sorted(checks(run(memo))) == ["table cell is not this player's value", "team does not match the tool results"]


def test_a_shortened_team_name_is_fine():
    assert run(GOOD.replace("| Olympique de Marseille |", "| Marseille |"))["passed"]


def test_unknown_column_header_is_caught():
    memo = GOOD.replace("| Minutes | ball_recoveries_p90 |", "| Minutes | Work rate |")
    assert "column is not a known metric" in checks(run(memo))


def test_metric_labels_and_percentile_only_cells_are_accepted():
    memo = GOOD.replace("| ball_recoveries_p90 |", "| Ball recoveries per 90 |").replace("| 7.94 (98.3) |", "| (98.3) |")
    report = run(memo)
    assert report["passed"], report["problems"]


def test_a_metric_the_tools_never_gave_for_that_player():
    memo = GOOD.replace("| ball_recoveries_p90 |\n|---|---|---|---|---|", "| pass_completion_pct |\n|---|---|---|---|---|")
    memo = memo.replace("| 9.22 (100.0) |", "| 81.8 (54.2) |")   # Kanté's numbers, in Diarra's row
    assert "table cell is not this player's value" in checks(run(memo))


# ---------- paragraphs about one player ----------

def test_another_players_number_in_a_paragraph_is_caught():
    memo = GOOD.replace("the top percentile (100.0)", "with 81.8% pass completion")   # Kanté's
    report = run(memo)
    assert checks(report) == ["number belongs to someone else"]


def test_a_number_of_another_player_named_in_the_paragraph_is_fine():
    memo = GOOD.replace("the top percentile (100.0)", "against N'Golo Kanté's 7.49")
    assert run(memo)["passed"]


# ---------- structure ----------

def test_missing_sections_and_caveats_are_caught():
    memo = GOOD.replace("## Assumptions", "## Notes").replace("no age, contract or fee information", "no age data")
    report = run(memo)
    assert "missing section" in checks(report)
    assert any(p["check"] == "missing caveat" and "contract, fee" in p["detail"] for p in report["problems"])


def test_the_system_prompt_facts_trace():
    memo = GOOD.replace("- One season of data;", "- One season of data, 17 metrics, 900 minutes minimum;")
    report = run(memo)
    assert report["passed"] and report["traced"]["the system prompt"] == 1   # 17 (900 is in the search result)


def test_a_secret_in_the_memo_is_caught():
    memo = GOOD + "\nsk-ant-api03-FAKEFAKEFAKEFAKE\n"
    assert "secret in the memo" in checks(run(memo))


# ---------- finishing tables ----------

FINISHING = {
    "about": "From the separate Bayesian xG project ...",
    "players": [{"player_id": 3672, "player_name": "Zlatan Ibrahimović", "team": "Paris Saint-Germain",
                 "league": "Ligue 1", "minutes": 2834, "shots": 142, "goals": 31, "above_per100_mean": 1.57,
                 "above_per100_5": -0.39, "above_per100_95": 4.61, "p_better_pct": 85.5}],
}
FINISHING_MEMO = """## Assumptions
- "Best finishers" means the xG model's ranking.

## Shortlist
| Player | Team | League | Minutes | goals | above_per100_mean | p_better_pct |
|---|---|---|---|---|---|---|
| Zlatan Ibrahimović (top) | Paris Saint-Germain | Ligue 1 | 2,834 | 31 | 1.57 | 85.5 |

## Caveats
- No age, contract or fee data.
"""


def test_a_finishing_table_is_checked_field_by_field():
    report = grounding.check(FINISHING_MEMO, [FINISHING], QUESTION, GLOSSARY)
    assert report["passed"], report["problems"]
    assert report["traced"]["tool results (that player's row)"] == 4   # minutes, goals, mean, p_better_pct
    swapped = FINISHING_MEMO.replace("| 31 | 1.57 |", "| 31 | 4.61 |")   # the top of the interval, not the mean
    assert checks(grounding.check(swapped, [FINISHING], QUESTION, GLOSSARY)) == ["table cell is not this player's value"]


# ---------- empty cells ----------

def test_an_empty_column_is_one_problem():
    """A column with no value for any player is reported once, naming the column."""
    memo = GOOD.replace("| ball_recoveries_p90 |\n|---|---|---|---|---|", "| ball_recoveries_p90 | interceptions_p90 |\n|---|---|---|---|---|---|")
    memo = memo.replace("| 9.22 (100.0) |", "| 9.22 (100.0) | |").replace("| 7.94 (98.3) |", "| 7.94 (98.3) | – |")
    report = run(memo)
    assert checks(report) == ["empty table cells"]
    assert "'interceptions_p90'" in report["problems"][0]["where"]
    assert "no value for 2 of 2 players" in report["problems"][0]["detail"]


def test_a_missing_last_cell_counts_as_empty():
    memo = GOOD.replace("| 2,438 | 7.94 (98.3) |", "| 2,438 |")
    assert "empty table cells" in checks(run(memo))


def test_words_in_place_of_a_value_count_as_empty():
    """The second real run wrote "not asked" and "(not given)" in metric and similarity columns."""
    memo = GOOD.replace("| 9.22 (100.0) |", "| (not given) |").replace("| 7.94 (98.3) |", "| not asked |")
    report = run(memo)
    assert checks(report) == ["empty table cells"]
    assert "no value for 2 of 2 players" in report["problems"][0]["detail"]


def test_a_percentile_alone_is_a_value():
    memo = GOOD.replace("| 9.22 (100.0) |", "| (100.0) |")
    assert "empty table cells" not in checks(run(memo))
