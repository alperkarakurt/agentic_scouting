"""Ingest tests: minutes from lineups, starters, team minutes and the position map.

The first group uses hand-made inputs, so each expected value can be checked
on paper. The second group runs against the built database.
"""

import pytest

from src.config import EXPECTED_MATCHES
from src.ingest import POSITION_GROUPS, clock_to_seconds, lineup_rows, spell_seconds

# A made-up match: the first half ran to 47:30, the second to 94:10.
ENDS = {1: 47 * 60 + 30, 2: 94 * 60 + 10}
FIRST_HALF = 47 * 60 + 30            # 2,850 s: 0:00 to 47:30
SECOND_HALF = 94 * 60 + 10 - 45 * 60  # 2,950 s: 45:00 to 94:10


# ---------- hand-checked minutes ----------

def test_clock_to_seconds():
    assert clock_to_seconds("00:00") == 0
    assert clock_to_seconds("47:12") == 2832


def test_full_match_counts_stoppage_time_in_both_halves():
    # Naive 'end - start' would give 94:10 = 5,650 s and lose 2:30 of first-half stoppage time.
    assert spell_seconds((1, 0), (2, ENDS[2]), ENDS) == FIRST_HALF + SECOND_HALF == 5800


def test_half_time_substitution():
    # StatsBomb records a half-time change at 45:00 in period 2, for both players.
    assert spell_seconds((1, 0), (2, 45 * 60), ENDS) == FIRST_HALF
    assert spell_seconds((2, 45 * 60), (2, ENDS[2]), ENDS) == SECOND_HALF


def test_substitution_in_first_half_stoppage_time():
    # On at 46:10 of the first half: 80 s before the break, then the whole second half.
    assert spell_seconds((1, 46 * 60 + 10), (2, ENDS[2]), ENDS) == 80 + SECOND_HALF


def test_second_half_substitution():
    assert spell_seconds((1, 0), (2, 60 * 60), ENDS) == FIRST_HALF + 15 * 60


def fake_lineup(cards, positions):
    """A one-player lineup in StatsBomb's format."""
    return {"1": {"team_id": 1, "team_name": "Test FC", "lineup": [{
        "player_id": 7, "player_name": "Test Player", "player_nickname": None,
        "country": None, "cards": cards, "positions": positions,
    }]}}


def spell(position, start, end, start_reason, end_reason):
    """One entry of a `positions` list. start/end are ('MM:SS', period); end may be None."""
    return {"position": position, "from": start[0], "from_period": start[1],
            "to": end[0] if end else None, "to_period": end[1] if end else None,
            "start_reason": start_reason, "end_reason": end_reason}


def test_red_card_ends_the_spell_even_though_lineups_say_final_whistle():
    # StatsBomb leaves `to: null` (until the final whistle) for sent-off players.
    positions = [{"position": "Right Back", "from": "00:00", "from_period": 1, "to": None,
                  "to_period": None, "start_reason": "Starting XI", "end_reason": "Final Whistle"}]
    cards = [{"time": "63:12", "card_type": "Red Card", "reason": "Foul Committed", "period": 2}]
    spells, _, sending_offs, fixes = lineup_rows(fake_lineup(cards, positions), match_id=1, ends=ENDS)
    assert spells[0]["seconds"] == FIRST_HALF + (63 * 60 + 12 - 45 * 60)
    assert sending_offs == [{"match_id": 1, "team_id": 1, "player_id": 7, "period": 2, "clock_seconds": 3792}]
    assert [f["fix"] for f in fixes] == ["spell cut at a red card"]


def test_yellow_card_changes_nothing():
    positions = [{"position": "Right Back", "from": "00:00", "from_period": 1, "to": None,
                  "to_period": None, "start_reason": "Starting XI", "end_reason": "Final Whistle"}]
    cards = [{"time": "20:00", "card_type": "Yellow Card", "reason": "Foul Committed", "period": 1}]
    spells, _, sending_offs, fixes = lineup_rows(fake_lineup(cards, positions), match_id=1, ends=ENDS)
    assert spells[0]["seconds"] == FIRST_HALF + SECOND_HALF
    assert sending_offs == [] and fixes == []


def test_no_coming_back_after_being_substituted():
    # The shape of Xherdan Shaqiri's lineup in Stoke's match 3754339: substituted
    # at half-time, then listed as 'Player On' until the final whistle.
    positions = [spell("Right Wing", ("00:00", 1), ("45:00", 2), "Starting XI", "Substitution - Off (Injury)"),
                 spell("Right Wing", ("54:02", 1), None, "Player On", "Final Whistle")]
    spells, _, _, fixes = lineup_rows(fake_lineup([], positions), match_id=1, ends=ENDS)
    assert [s["seconds"] for s in spells] == [FIRST_HALF]
    assert [f["fix"] for f in fixes] == ["spell after a substitution dropped"]


def test_substitute_replaces_the_player_off_for_treatment():
    # The shape of Ryan Mason's case in Tottenham's match 3754148: off for
    # treatment at 82:46, then at 84:47 a substitute comes on and Mason is also
    # listed 'Player On', which would put 12 on the pitch.
    lineup = {"1": {"team_id": 1, "team_name": "Test FC", "lineup": []}}
    for player_id in range(1, 11):  # ten players who play the whole match
        lineup["1"]["lineup"].append({"player_id": player_id, "player_name": f"P{player_id}", "cards": [],
            "positions": [spell("Center Back", ("00:00", 1), None, "Starting XI", "Final Whistle")]})
    lineup["1"]["lineup"].append({"player_id": 11, "player_name": "Injured", "cards": [], "positions": [
        spell("Left Defensive Midfield", ("00:00", 1), ("82:46", 2), "Starting XI", "Player Off"),
        spell("Left Defensive Midfield", ("84:47", 2), None, "Player On", "Final Whistle")]})
    lineup["1"]["lineup"].append({"player_id": 12, "player_name": "Substitute", "cards": [], "positions": [
        spell("Left Defensive Midfield", ("84:47", 2), None, "Substitution - On (Tactical)", "Final Whistle")]})
    spells, _, _, fixes = lineup_rows(lineup, match_id=1, ends=ENDS)
    seconds = {}
    for s in spells:
        seconds[s["player_id"]] = seconds.get(s["player_id"], 0) + s["seconds"]
    assert seconds[11] == FIRST_HALF + (82 * 60 + 46 - 45 * 60)  # nothing after 82:46
    assert seconds[12] == ENDS[2] - (84 * 60 + 47)
    assert [(f["fix"], f["player_id"]) for f in fixes] == [("replaced while off for treatment", 11)]


def test_position_map_has_the_seven_groups():
    assert set(POSITION_GROUPS.values()) == {"GK", "CB", "FB", "CM", "AM", "W", "ST"}


# ---------- the built database ----------

def test_every_position_in_the_data_is_mapped(db):
    unmapped = db.execute("""
        SELECT DISTINCT position FROM lineup_spells
        WHERE position NOT IN (SELECT position FROM position_groups)
    """).fetchall()
    assert unmapped == []


def test_match_counts_per_league(db):
    for league, n in db.execute("SELECT league, count(*) FROM matches GROUP BY 1").fetchall():
        assert n == EXPECTED_MATCHES[league], league


def test_every_match_has_events_and_two_lineups(db):
    missing = db.execute("""
        SELECT m.match_id FROM matches m
        WHERE m.match_id NOT IN (SELECT match_id FROM events)
           OR (SELECT count(DISTINCT team_id) FROM lineup_spells s WHERE s.match_id = m.match_id) <> 2
    """).fetchall()
    assert missing == []


def test_eleven_starters_per_team_per_match(db):
    # A starter is on the pitch at kick-off. (The 'Starting XI' label is not
    # used: a few team-matches label their starters 'Tactical Shift'.)
    starters = db.execute("""
        SELECT match_id, team_id, count(DISTINCT player_id) AS starters
        FROM lineup_spells
        WHERE from_period = 1 AND from_clock = '00:00'
        GROUP BY ALL
    """).fetchall()
    n_team_matches = db.execute("SELECT 2 * count(*) FROM matches").fetchone()[0]
    assert len(starters) == n_team_matches
    assert [r for r in starters if r[2] != 11] == []


TEAM_MINUTES = """
    WITH match_length AS (
        SELECT match_id, sum(end_seconds - start_seconds) / 60.0 AS minutes
        FROM match_periods GROUP BY 1
    ),
    team_minutes AS (
        SELECT match_id, team_id, sum(seconds) / 60.0 AS minutes
        FROM lineup_spells GROUP BY ALL
    ),
    -- Team-matches where a player left for good or for a while with nobody
    -- replacing them: a red card, or a 'Player Off' (treatment or a late injury).
    explained AS (
        SELECT DISTINCT match_id, team_id FROM sending_offs
        UNION
        SELECT DISTINCT match_id, team_id FROM lineup_spells WHERE end_reason LIKE 'Player Off%'
    )
    SELECT t.match_id, t.team_id, 11 * l.minutes - t.minutes AS shortfall,
           e.match_id IS NOT NULL AS explained
    FROM team_minutes t
    JOIN match_length l USING (match_id)
    LEFT JOIN explained e USING (match_id, team_id)
"""


def test_team_minutes_close_to_eleven_times_match_length(db):
    rows = db.execute(TEAM_MINUTES).fetchall()
    # Never more than 11 players on the pitch (1 minute of slack for clock rounding).
    too_many = [r for r in rows if r[2] < -1]
    # With no red card and nobody leaving unreplaced, the team fields 11 all match.
    unexplained = [r for r in rows if not r[3] and abs(r[2]) > 1]
    assert too_many == []
    assert unexplained == []


def test_red_cards_cost_their_team_minutes(db):
    # After the fix in lineup_rows, a team with a man sent off plays short.
    rows = db.execute(f"""
        SELECT r.* FROM ({TEAM_MINUTES}) r
        JOIN (SELECT s.match_id, s.team_id FROM sending_offs s
              -- only cards shown while the player was still on the pitch
              JOIN lineup_spells l USING (match_id, team_id, player_id)
              GROUP BY ALL) USING (match_id, team_id)
    """).fetchall()
    assert rows, "expected some sendings-off in the data"
    assert all(r[2] > 0 for r in rows), [r for r in rows if r[2] <= 0][:5]


def test_full_season_goalkeeper_plays_about_38_times_90_minutes(db):
    keepers = db.execute("""
        SELECT player_name, team, minutes FROM player_seasons
        WHERE league = 'Premier League' AND position_group = 'GK' AND starts = 38
    """).fetchall()
    assert keepers, "expected at least one ever-present Premier League goalkeeper"
    for player, team, minutes in keepers:
        # 38 x 90 = 3,420 without stoppage time. With it, about 4-8 more minutes
        # a match, so allow up to 38 x 98 = 3,724.
        assert 38 * 90 <= minutes <= 38 * 98, (player, team, minutes)
