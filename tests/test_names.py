"""Tests for name matching: accents, nicknames, surnames, typos, and never guessing."""

import pytest

from src import names
from src.metrics import MIN_MINUTES


@pytest.mark.parametrize("typed, expected", [
    ("N'Golo Kanté", "ngolo kante"),
    ("N''Golo Kanté", "ngolo kante"),         # how the StatsBomb data spells the full name
    ("Zlatan Ibrahimović", "zlatan ibrahimovic"),
    ("Martin Ødegaard", "martin odegaard"),   # ø is not an o with an accent mark in Unicode
    ("Jean-Michaël Seri", "jean michael seri"),
    ("  RIYAD   mahrez ", "riyad mahrez"),
    ("", ""),
])
def test_normalise(typed, expected):
    assert names.normalise(typed) == expected


@pytest.mark.parametrize("typed, rule", [
    ("N'Golo Kanté", "exact name"),
    ("ngolo kante", "exact name"),
    ("Kante", "display name"),
    ("KANTÉ", "display name"),
    ("Kanté Ngolo", "display name"),   # word order does not matter
])
def test_kante_is_found_however_he_is_typed(db, typed, rule):
    match = names.resolve(db, typed)
    assert match["status"] == "found"
    assert (match["player_name"], match["team"], match["matched_by"]) == ("N'Golo Kanté", "Leicester City", rule)


def test_full_name_is_used_when_the_display_name_does_not_match(db):
    match = names.resolve(db, "Neymar Santos")   # full name: Neymar da Silva Santos Júnior
    assert (match["status"], match["player_name"], match["matched_by"]) == ("found", "Neymar", "full name")


def test_close_spelling_is_found_and_flagged(db):
    match = names.resolve(db, "Ibrahimovich")
    assert (match["status"], match["player_name"], match["matched_by"]) == ("found", "Zlatan Ibrahimović",
                                                                           "close spelling")
    assert "close spelling" in match["note"]


def test_a_close_spelling_that_fits_several_players_is_ambiguous(db):
    match = names.resolve(db, "Kantey")
    assert match["status"] == "ambiguous"
    assert {"N'Golo Kanté", "Harry Kane"} <= {c["player_name"] for c in match["candidates"]}


def test_silva_lists_the_players_called_silva_and_picks_none(db):
    match = names.resolve(db, "Silva")
    assert match["status"] == "ambiguous"
    listed = {c["player_name"] for c in match["candidates"]}
    assert {"David Silva", "Thiago Silva"} <= listed
    assert "Neymar" not in listed   # Silva is only in Neymar's full name
    assert match["total_candidates"] >= len(match["candidates"])


def test_two_players_with_the_same_name_are_ambiguous(db):
    match = names.resolve(db, "Danilo")
    assert match["status"] == "ambiguous"
    assert {c["team"] for c in match["candidates"]} == {"Udinese", "Real Madrid"}


def test_team_picks_between_them(db):
    match = names.resolve(db, "Danilo", team="real madrid")
    assert (match["status"], match["team"]) == ("found", "Real Madrid")


def test_one_player_at_two_clubs_needs_the_team(db):
    match = names.resolve(db, "Jonjo Shelvey")
    assert match["status"] == "ambiguous"
    assert "one per club" in match["message"]
    assert names.resolve(db, "Jonjo Shelvey", team="Newcastle")["team"] == "Newcastle United"


def test_a_team_that_matches_none_of_the_seasons(db):
    match = names.resolve(db, "Kante", team="Chelsea")
    assert match["status"] == "not_found"
    assert match["candidates"][0]["team"] == "Leicester City"


def test_unknown_name(db):
    match = names.resolve(db, "Zzyzx Nobody")
    assert match["status"] == "not_found"
    assert "candidates" not in match


def test_a_player_under_the_minutes_threshold(db):
    # The player with the most minutes below 900 among those with a unique name.
    name, minutes = db.execute(f"""
        SELECT player_name, max(minutes) FROM player_seasons
        WHERE player_name IN (SELECT player_name FROM players GROUP BY 1 HAVING count(*) = 1)
        GROUP BY player_id, player_name HAVING max(minutes) < {MIN_MINUTES}
        ORDER BY 2 DESC LIMIT 1
    """).fetchone()
    match = names.resolve(db, name)
    assert match["status"] == "below_minutes_threshold"
    assert match["candidates"][0]["minutes"] == round(minutes)
