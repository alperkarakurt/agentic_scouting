"""Metric tests: definitions, per-90 values and percentiles.

The first group runs the real SQL files on hand-made events in an in-memory
database, so every expected value can be checked on paper. The second group
runs against the built database, and one test recomputes Kanté's progressive
passes and carries in plain Python from the raw StatsBomb JSON, without any SQL.
"""

import itertools
import math

import duckdb
import pytest

from src import metrics
from src.config import RAW_DIR
from src.ingest import SCHEMA, read_json_gz

# ---------- hand-made events ----------

EVENT_COLUMNS = ["event_id", "match_id", "period", "type", "team_id", "player_id", "x", "y", "end_x", "end_y",
                 "pass_type", "pass_outcome", "pass_length", "shot_xg", "shot_type", "shot_outcome",
                 "shot_key_pass_id", "duel_type", "duel_outcome", "dribble_outcome", "recovery_failure",
                 "ball_receipt_outcome"]
_event_ids = itertools.count(1)


def event(type, player_id, x=60.0, y=40.0, end_x=None, end_y=None, **fields):
    """One row of the events table. Unset fields are NULL, as in the real data."""
    row = dict.fromkeys(EVENT_COLUMNS)
    row.update(event_id=f"e{next(_event_ids)}", match_id=1, period=1, type=type, team_id=1,
               player_id=player_id, x=x, y=y, end_x=end_x, end_y=end_y, recovery_failure=False)
    row.update(fields)
    return row


def fake_database(events, players):
    """An in-memory database with the real schema, the given events and a
    player_seasons table. players: (player_id, position_group, minutes)."""
    con = duckdb.connect()
    con.execute(SCHEMA)
    con.executemany(f"INSERT INTO events ({', '.join(EVENT_COLUMNS)}) VALUES ({', '.join('?' * len(EVENT_COLUMNS))})",
                    [[e[c] for c in EVENT_COLUMNS] for e in events])
    con.execute("""CREATE TABLE player_seasons (player_id INTEGER, player_name VARCHAR, team_id INTEGER,
        team VARCHAR, league VARCHAR, minutes DOUBLE, appearances BIGINT, starts BIGINT,
        main_position VARCHAR, position_group VARCHAR)""")
    for pid, group, minutes in players:
        con.execute("INSERT INTO player_seasons VALUES (?, ?, 1, 'Test FC', 'Test League', ?, 10, 10, 'Test', ?)",
                    [pid, f"Player {pid}", minutes, group])
    return con


def counts(con, metric):
    """{player_id: total} from running one metric's SQL file."""
    con.execute((metrics.SQL_DIR / "pitch.sql").read_text(encoding="utf-8"))
    return {pid: total for pid, _, total in con.execute(metrics.metric_sql(metric)).fetchall()}


def test_every_metric_has_one_sql_file_with_a_one_line_definition():
    files = {p.stem for p in (metrics.SQL_DIR / "metrics").glob("*.sql")}
    assert files == set(metrics.METRICS)
    for metric, text in metrics.glossary().items():
        assert len(text) > 20, metric
        assert not metrics.metric_sql(metric).splitlines()[1].startswith("--"), f"{metric}: one line only"


def test_progressive_pass_rule():
    # Goal centre (120, 40). From (60, 40) the goal is 60 yards away, so a pass
    # must end within 0.75 x 60 = 45 yards of it.
    events = [
        event("Pass", 1, 60, 40, 90, 40),    # 60 -> 30 yards: counts
        event("Pass", 1, 60, 40, 75, 40),    # 60 -> 45 yards, exactly 25% closer: counts
        event("Pass", 1, 60, 40, 74, 40),    # 60 -> 46 yards: does not count
        event("Pass", 1, 101, 40, 103, 60),  # 19 -> 26.2 yards, further away, but into the box: counts
        event("Pass", 1, 105, 30, 110, 35),  # inside the box, 18.0 -> 11.2 yards: counts on distance
        event("Pass", 1, 60, 40, 90, 40, pass_type="Recovery"),           # open play: counts
        event("Pass", 1, 60, 40, 90, 40, pass_outcome="Incomplete"),      # not completed
        event("Pass", 1, 60, 40, 90, 40, pass_type="Free Kick"),          # set piece
        event("Pass", 1, 119, 1, 110, 40, pass_type="Corner"),            # set piece
        event("Carry", 1, 60, 40, 90, 40),   # a carry is not a pass
    ]
    assert counts(fake_database(events, []), "prog_passes_p90") == {1: 5}


def test_progressive_carry_rule():
    events = [
        event("Carry", 1, 30, 40, 60, 40),   # 90 -> 60 yards, 33% closer: counts
        event("Carry", 1, 30, 40, 50, 40),   # 90 -> 70 yards, 22% closer: does not count
        event("Carry", 1, 100, 40, 102, 40), # 20 -> 18 yards, but into the box: counts
        event("Carry", 1, 60, 40, 60, 40),   # did not move
    ]
    assert counts(fake_database(events, []), "prog_carries_p90") == {1: 2}


def test_shooting_metrics_leave_out_penalties():
    events = [
        event("Pass", 2, event_id="kp1"),
        event("Shot", 1, shot_xg=0.30, shot_type="Open Play", shot_outcome="Goal", shot_key_pass_id="kp1"),
        event("Shot", 1, shot_xg=0.05, shot_type="Free Kick", shot_outcome="Saved"),
        event("Shot", 1, shot_xg=0.76, shot_type="Penalty", shot_outcome="Goal"),
    ]
    con = fake_database(events, [])
    assert counts(con, "np_goals_p90") == {1: 1}
    assert counts(con, "shots_p90") == {1: 2}
    assert counts(con, "np_xg_p90") == {1: pytest.approx(0.35)}
    # The passer gets the shot's xG as xA, and one key pass.
    assert counts(con, "xa_p90") == {2: pytest.approx(0.30)}
    assert counts(con, "key_passes_p90") == {2: 1}


def test_defensive_metrics():
    events = [
        event("Duel", 1, duel_type="Tackle", duel_outcome="Won"),
        event("Duel", 1, duel_type="Tackle", duel_outcome="Success In Play"),
        event("Duel", 1, duel_type="Tackle", duel_outcome="Lost In Play"),
        event("Duel", 1, duel_type="Aerial Lost"),
        event("Ball Recovery", 1),
        event("Ball Recovery", 1, recovery_failure=True),
        event("Pressure", 1, x=80),   # attacking third starts at x = 80
        event("Pressure", 1, x=79.9),
    ]
    con = fake_database(events, [])
    assert counts(con, "tackles_won_p90") == {1: 2}
    assert counts(con, "ball_recoveries_p90") == {1: 1}
    assert counts(con, "pressures_p90") == {1: 2}
    assert counts(con, "att_third_pressures_p90") == {1: 1}


def test_touches_in_box_are_received_balls_inside_the_box():
    events = [
        event("Ball Receipt*", 1, x=110, y=40),
        event("Ball Receipt*", 1, x=110, y=40, ball_receipt_outcome="Incomplete"),
        event("Ball Receipt*", 1, x=101.9, y=40),  # just outside
        event("Ball Receipt*", 1, x=110, y=17),    # wide of the box
    ]
    assert counts(fake_database(events, []), "touches_in_box_p90") == {1: 1}


def test_per90_values_and_percentiles_on_a_tiny_league():
    # Three CMs with enough minutes, one without, and a lone CB.
    players = [(1, "CM", 900), (2, "CM", 1800), (3, "CM", 900), (4, "CM", 899), (5, "CB", 1000)]
    events = (
        [event("Pressure", 1) for _ in range(10)]      # 10 in 900 min  -> 1.0 per 90
        + [event("Pressure", 2) for _ in range(10)]    # 10 in 1800 min -> 0.5 per 90
        + [event("Pressure", 4) for _ in range(50)]    # under 900 minutes: left out
        # Player 1: 3 of 4 passes completed. A throw-in and an Unknown outcome are not counted.
        + [event("Pass", 1, pass_length=10.0) for _ in range(3)]
        + [event("Pass", 1, pass_length=35.0, pass_outcome="Incomplete"),
           event("Pass", 1, pass_length=10.0, pass_type="Throw-in", pass_outcome="Incomplete"),
           event("Pass", 1, pass_length=10.0, pass_outcome="Unknown")]
        + [event("Pass", 3, pass_length=40.0)]          # player 3: 1 of 1, and it was long
    )
    con = fake_database(events, players)
    metrics.build(con)
    rows = {r[0]: r[1:] for r in con.execute("""
        SELECT player_id, pressures_p90, pressures_p90_percentile,
               pass_completion_pct, pass_completion_pct_percentile,
               long_pass_completion_pct, long_pass_completion_pct_percentile
        FROM player_stats""").fetchall()}
    assert set(rows) == {1, 2, 3, 5}  # player 4 is under 900 minutes
    # Pressures per 90, and percentile in the CM group: 0, 50 and 100.
    assert rows[1][:2] == (1.0, 100.0)
    assert rows[2][:2] == (0.5, 50.0)
    assert rows[3][:2] == (0.0, 0.0)
    # Pass completion: player 1 75%, player 3 100%. Player 2 attempted none, so
    # has no value and no percentile, and is not ranked with the others.
    assert rows[1][2:4] == (75.0, 0.0)
    assert rows[3][2:4] == (100.0, 100.0)
    assert rows[2][2:4] == (None, None)
    # Long passes (over 30 yards): player 1 0 of 1, player 3 1 of 1.
    assert rows[1][4] == 0.0 and rows[3][4] == 100.0
    # A group of one: the lone CB gets percentile 0.
    assert rows[5][1] == 0.0


# ---------- the built database ----------

@pytest.fixture(scope="module")
def stats(db):
    """player_stats as a list of dicts."""
    cursor = db.execute("SELECT * FROM player_stats")
    columns = [c[0] for c in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def test_the_glossary_is_in_the_database(db):
    rows = db.execute("SELECT metric, definition FROM metric_definitions").fetchall()
    assert dict(rows) == metrics.glossary()


def test_nobody_under_900_minutes_and_everyone_over_it_is_in(db, stats):
    assert min(r["minutes"] for r in stats) >= metrics.MIN_MINUTES
    eligible = db.execute("SELECT count(*) FROM player_seasons WHERE minutes >= 900").fetchone()[0]
    assert len(stats) == eligible


def test_one_row_per_player_team(stats):
    keys = [(r["player_id"], r["team_id"]) for r in stats]
    assert len(keys) == len(set(keys))


def test_every_player_has_every_metric(stats):
    # Even the striker with the fewest long passes attempted some, so no value
    # is missing. If this fails, a metric needs a minimum number of attempts.
    missing = [(r["player_name"], m) for r in stats for m in metrics.METRICS if r[m] is None]
    assert missing == []


def test_per90_values_are_not_negative_and_percentages_are_0_to_100(stats):
    for metric in metrics.METRICS:
        values = [r[metric] for r in stats]
        assert min(values) >= 0, metric
        if not metrics.is_per90(metric):
            assert max(values) <= 100, metric


def test_percentiles_run_from_0_to_100_in_every_group(stats):
    groups = {r["position_group"] for r in stats}
    for metric in metrics.METRICS:
        for group in groups:
            rows = [r for r in stats if r["position_group"] == group]
            pct = [r[f"{metric}_percentile"] for r in rows]
            assert all(0 <= p <= 100 for p in pct), (metric, group)
            assert min(pct) == 0, (metric, group)  # the lowest value always gets 0
            # The highest value gets 100, unless others tie with it (every
            # goalkeeper has 0 non-penalty goals, so they all get 0).
            values = sorted(r[metric] for r in rows)
            if values[-1] != values[-2]:
                assert max(pct) == 100, (metric, group)


def test_every_event_counted_is_in_a_match_where_the_player_has_minutes(db):
    # A per-90 value divides events by minutes. Both must come from the same
    # matches: an action by a player whom the lineups give no minutes in that
    # match would be counted with nothing to divide it by.
    orphans = db.execute("""
        WITH played AS (
            SELECT match_id, team_id, player_id FROM player_match_minutes
            GROUP BY ALL HAVING sum(minutes) > 0
        )
        SELECT e.type, count(*) FROM events e
        LEFT JOIN played p USING (match_id, team_id, player_id)
        WHERE p.player_id IS NULL
          AND e.type IN ('Pass', 'Carry', 'Shot', 'Pressure', 'Ball Recovery', 'Interception',
                         'Duel', 'Dribble', 'Ball Receipt*')
        GROUP BY 1
    """).fetchall()
    assert orphans == []


def test_all_tackle_outcomes_are_classified(db):
    # tackles_won_p90 counts Won / Success In Play / Success Out. Any outcome
    # name not listed here would be silently treated as lost, so fail instead.
    outcomes = {r[0] for r in db.execute("SELECT DISTINCT duel_outcome FROM events WHERE duel_type = 'Tackle'").fetchall()}
    assert outcomes == {"Won", "Success In Play", "Success Out", "Lost In Play", "Lost Out"}


# ---------- an independent check from the raw JSON ----------

SET_PIECES = {"Corner", "Free Kick", "Throw-in", "Goal Kick", "Kick Off"}


def goal_distance(x, y):
    return math.sqrt((120 - x) ** 2 + (40 - y) ** 2)


def in_box(x, y):
    return x >= 102 and 18 <= y <= 62


def progressive(start, end):
    return goal_distance(*end) <= 0.75 * goal_distance(*start) or (in_box(*end) and not in_box(*start))


def test_kante_progressive_passes_and_carries_match_the_raw_json(db):
    """Count N'Golo Kanté's progressive passes and carries straight from the
    raw StatsBomb files, with no SQL, and compare with player_stats."""
    if not RAW_DIR.exists():
        pytest.skip(f"raw StatsBomb cache not found at {RAW_DIR}")
    player_id, team_id, minutes, passes_p90, carries_p90 = db.execute("""
        SELECT player_id, team_id, minutes, prog_passes_p90, prog_carries_p90
        FROM player_stats WHERE player_name = 'N''Golo Kanté'
    """).fetchone()
    match_ids = [m for (m,) in db.execute(
        "SELECT match_id FROM matches WHERE ? IN (home_team_id, away_team_id)", [team_id]).fetchall()]
    assert len(match_ids) == 38

    passes = carries = 0
    for match_id in match_ids:
        for e in read_json_gz(RAW_DIR / f"{match_id}.json.gz").values():
            if e.get("player", {}).get("id") != player_id or e["team"]["id"] != team_id:
                continue
            if e["type"]["name"] == "Pass":
                p = e["pass"]
                completed = "outcome" not in p
                open_play = p.get("type", {}).get("name") not in SET_PIECES
                if completed and open_play and progressive(e["location"], p["end_location"]):
                    passes += 1
            elif e["type"]["name"] == "Carry":
                if progressive(e["location"], e["carry"]["end_location"]):
                    carries += 1

    assert passes * 90 / minutes == pytest.approx(passes_p90)
    assert carries * 90 / minutes == pytest.approx(carries_p90)
    print(f"\nKanté: {passes} progressive passes and {carries} progressive carries "
          f"in {minutes:.2f} minutes = {passes_p90:.2f} and {carries_p90:.2f} per 90")
