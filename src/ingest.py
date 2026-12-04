"""Load StatsBomb 2015/16 matches, events and lineups into DuckDB, and work out
how many minutes every player played in each position.

Usage:
    python -m src.ingest                       Premier League only
    python -m src.ingest --leagues all         all four leagues
    python -m src.ingest --leagues pl seriea   any subset

Raw files are read from RAW_DIR: the DATA_DIR environment variable if it is set
(a sibling project's cache), else data/raw/. A match missing from it is
downloaded first. Every run builds a fresh database for the leagues named, so
old and new rows never mix. The last step builds the metric tables (src/metrics.py).
"""

import argparse
import gzip
import json
import os
import time
import warnings

import duckdb
import pandas as pd

from src import metrics
from src.config import DB_PATH, EXPECTED_MATCHES, LEAGUES, MATCHES_DIR, RAW_DIR, XG_FINISHING_CSV

# ---------- position groups ----------

# Every StatsBomb position name, mapped to one of 7 groups.
POSITION_GROUPS = {
    "Goalkeeper": "GK",
    "Right Center Back": "CB", "Center Back": "CB", "Left Center Back": "CB",
    # Full-backs and wing-backs.
    "Right Back": "FB", "Left Back": "FB", "Right Wing Back": "FB", "Left Wing Back": "FB",
    # Defensive and central midfield.
    "Right Defensive Midfield": "CM", "Center Defensive Midfield": "CM", "Left Defensive Midfield": "CM",
    "Right Center Midfield": "CM", "Center Midfield": "CM", "Left Center Midfield": "CM",
    "Right Attacking Midfield": "AM", "Center Attacking Midfield": "AM", "Left Attacking Midfield": "AM",
    # Wingers and wide midfielders.
    "Right Midfield": "W", "Left Midfield": "W", "Right Wing": "W", "Left Wing": "W",
    "Right Center Forward": "ST", "Center Forward": "ST", "Left Center Forward": "ST",
    "Secondary Striker": "ST",  # a StatsBomb position, though unused in these four seasons
}

# The groups in plain words, for chart titles and the agent's answers.
GROUP_NAMES = {
    "GK": "goalkeepers", "CB": "centre-backs", "FB": "full-backs", "CM": "central midfielders",
    "AM": "attacking midfielders", "W": "wingers", "ST": "strikers",
}

# ---------- match clock ----------

# StatsBomb's clock restarts at 45:00 when the second half kicks off, even if the
# first half ran to 47:30. Extra-time periods restart at 90:00 and 105:00.
PERIOD_START = {1: 0, 2: 45 * 60, 3: 90 * 60, 4: 105 * 60}


def clock_to_seconds(clock):
    """'MM:SS' on the match clock -> seconds. '47:12' -> 2832."""
    minutes, seconds = clock.split(":")
    return int(minutes) * 60 + int(seconds)


def period_ends(event_rows):
    """The clock time (seconds) of the last event in each period: {1: 2850, 2: 5650}.

    Using each period's last event, not only the match's, also gives the
    length of first-half stoppage time.
    """
    ends = {}
    for e in event_rows:
        if e["period"] in PERIOD_START:  # skips period 5, a penalty shoot-out
            ends[e["period"]] = max(ends.get(e["period"], 0), e["minute"] * 60 + e["second"])
    return ends


def spell_seconds(start, end, ends):
    """Seconds on the pitch between start and end, each a (period, clock seconds) pair.

    'end minus start' is wrong for anyone who played through half-time, because
    the clock jumps back to 45:00. So add up the overlap with each period.
    """
    total = 0
    for period in range(start[0], end[0] + 1):
        if period not in ends:
            continue
        period_from = start[1] if period == start[0] else PERIOD_START[period]
        period_to = end[1] if period == end[0] else ends[period]
        total += max(0, period_to - period_from)
    return total


def sending_off_time(cards):
    """(period, clock seconds) of a player's red card or second yellow, else None."""
    for card in cards:
        if card["card_type"] in ("Red Card", "Second Yellow"):
            return (card["period"], clock_to_seconds(card["time"]))
    return None


# ---------- raw files: read, and download if missing ----------

def events_path(match_id):
    return RAW_DIR / f"{match_id}.json.gz"


def lineups_path(match_id):
    return RAW_DIR / "lineups" / f"{match_id}.json.gz"


def read_json_gz(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def write_json_gz(path, data):
    """Write to a temp name, then rename. A crash mid-write leaves only the .tmp
    file behind, so a half-written file can never pass as cached."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def statsbomb():
    """statsbombpy, imported only when something has to be downloaded."""
    from statsbombpy import sb
    from statsbombpy.api_client import NoAuthWarning
    # It warns on every call that no API key is set; open data needs none.
    warnings.filterwarnings("ignore", category=NoAuthWarning)
    return sb


def match_list(league_key):
    """The StatsBomb match list for one league season, cached in data/matches/."""
    _, competition_id, season_id = LEAGUES[league_key]
    path = MATCHES_DIR / f"{competition_id}_{season_id}.json"
    if not path.exists():
        matches = statsbomb().matches(competition_id=competition_id, season_id=season_id, fmt="dict")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(list(matches.values())), encoding="utf-8")
    return json.loads(path.read_text(encoding="utf-8"))


def ensure_cached(match_id):
    """Download a match's events and lineups if the cache does not have them."""
    if not events_path(match_id).exists():
        write_json_gz(events_path(match_id), statsbomb().events(match_id=match_id, fmt="dict"))
    if not lineups_path(match_id).exists():
        write_json_gz(lineups_path(match_id), statsbomb().lineups(match_id=match_id, fmt="dict"))


# ---------- flatten raw JSON into rows ----------

def name(field):
    """StatsBomb stores categories as {"id": .., "name": ..}; keep the name."""
    return field["name"] if field else None


def flatten_event(e, match_id):
    """One raw event as a flat row, keeping only the fields the metrics need."""
    pass_ = e.get("pass", {})
    shot = e.get("shot", {})
    carry = e.get("carry", {})
    duel = e.get("duel", {})
    location = e.get("location") or [None, None]
    # Passes, carries and shots each have an end location; shots add a height (z).
    end = pass_.get("end_location") or carry.get("end_location") or shot.get("end_location") or [None, None]
    card = (e.get("foul_committed") or e.get("bad_behaviour") or {}).get("card")
    return {
        "event_id": e["id"],
        "match_id": match_id,
        "idx": e["index"],
        "period": e["period"],
        "minute": e["minute"],
        "second": e["second"],
        "type": e["type"]["name"],
        "possession": e["possession"],
        "possession_team_id": e["possession_team"]["id"],
        "play_pattern": name(e.get("play_pattern")),
        "team_id": e["team"]["id"],
        "player_id": e.get("player", {}).get("id"),
        "position": name(e.get("position")),
        "x": location[0],
        "y": location[1],
        "end_x": end[0],
        "end_y": end[1],
        "under_pressure": bool(e.get("under_pressure")),
        "pass_length": pass_.get("length"),
        "pass_type": name(pass_.get("type")),
        "pass_outcome": name(pass_.get("outcome")),  # NULL means the pass was completed
        "pass_height": name(pass_.get("height")),
        "pass_technique": name(pass_.get("technique")),
        "pass_cross": bool(pass_.get("cross")),
        "pass_recipient_id": pass_.get("recipient", {}).get("id"),
        "pass_shot_assist": bool(pass_.get("shot_assist")),
        "pass_goal_assist": bool(pass_.get("goal_assist")),
        "shot_xg": shot.get("statsbomb_xg"),
        "shot_type": name(shot.get("type")),
        "shot_outcome": name(shot.get("outcome")),
        "shot_body_part": name(shot.get("body_part")),
        "shot_key_pass_id": shot.get("key_pass_id"),
        "duel_type": name(duel.get("type")),
        "duel_outcome": name(duel.get("outcome")),
        "dribble_outcome": name(e.get("dribble", {}).get("outcome")),
        "interception_outcome": name(e.get("interception", {}).get("outcome")),
        "recovery_failure": bool(e.get("ball_recovery", {}).get("recovery_failure")),
        # NULL means the ball was received; 'Incomplete' means it never arrived.
        "ball_receipt_outcome": name(e.get("ball_receipt", {}).get("outcome")),
        "card": name(card),
    }


def player_spells(player, match_end, fixes):
    """One player's spells, each with `start` and `end` as (period, clock seconds).

    A spell is one entry in the player's `positions` list. `to: null` means
    "until the final whistle". Times are compared as (period, clock) tuples,
    because the clock alone restarts at 45:00.

    Two of the lineups' own errors are corrected here, each by a Law of the Game:
    - A sent-off player leaves at the card. The lineups keep `to: null` for
      almost every sent-off player, which would credit them with the rest of
      the match.
    - A substituted player cannot come back on. A few players are listed with
      a spell after their 'Substitution - Off'; those spells are dropped.
    Each correction is appended to `fixes` so it can be audited.
    """
    sent_off = sending_off_time(player.get("cards", []))
    spells = []
    for s in player["positions"]:
        start = (s["from_period"], clock_to_seconds(s["from"]))
        end = match_end if s["to"] is None else (s["to_period"], clock_to_seconds(s["to"]))
        if sent_off and sent_off <= start:
            fixes.append(("spell after a red card dropped", player["player_id"], start))
            continue
        if sent_off and end > sent_off:
            fixes.append(("spell cut at a red card", player["player_id"], sent_off))
            end = sent_off
        spells.append({**s, "player_id": player["player_id"], "start": start, "end": end})
        if s["end_reason"].startswith("Substitution - Off") and s is not player["positions"][-1]:
            fixes.append(("spell after a substitution dropped", player["player_id"], end))
            break
    return spells


def on_pitch(spells, t):
    """The players who are on the pitch just after time t."""
    return {s["player_id"] for s in spells if s["start"] <= t < s["end"]}


def remove_twelfth_player(spells, fixes):
    """Make sure a team never has more than 11 players on the pitch.

    Pattern found in the lineups: a player goes off for treatment
    ('Player Off'), a substitute comes on, and the lineups also show the
    injured player coming back ('Player On') instead of being substituted.
    That puts 12 on the pitch. The substitute replaced that player, so whenever a
    substitution leaves 12 on, the player who most recently went off for
    treatment leaves at that moment.
    """
    sub_times = sorted({s["start"] for s in spells if s["start_reason"].startswith("Substitution - On")})
    for t in sub_times:
        players_on = on_pitch(spells, t)
        excess = len(players_on) - 11
        if excess <= 0:
            continue
        # When did each player now on the pitch last go off for treatment?
        last_treatment = {}
        for s in spells:
            if s["player_id"] in players_on and s["end_reason"].startswith("Player Off") and s["end"] <= t:
                last_treatment[s["player_id"]] = max(s["end"], last_treatment.get(s["player_id"], s["end"]))
        replaced = sorted(last_treatment, key=last_treatment.get, reverse=True)[:excess]
        for player_id in replaced:
            fixes.append(("replaced while off for treatment", player_id, t))
            spells = [s for s in spells if not (s["player_id"] == player_id and s["start"] >= t)]
            for s in spells:
                if s["player_id"] == player_id and s["end"] > t:
                    s["end"] = t
    return spells


def lineup_rows(lineups, match_id, ends):
    """Rows for lineup_spells, players, sending_offs and lineup_fixes from one
    match's lineups. Each spell gets the seconds it really lasted."""
    spells, players, sending_offs, fix_rows = [], [], [], []
    last_period = max(ends)
    match_end = (last_period, ends[last_period])
    for team in lineups.values():
        fixes = []
        team_spells = []
        for p in team["lineup"]:
            players.append({
                "player_id": p["player_id"],
                "player_name": p["player_name"],
                "player_nickname": p.get("player_nickname"),
                "country": name(p.get("country")),
            })
            sent_off = sending_off_time(p.get("cards", []))
            if sent_off:
                sending_offs.append({"match_id": match_id, "team_id": team["team_id"],
                                     "player_id": p["player_id"], "period": sent_off[0],
                                     "clock_seconds": sent_off[1]})
            team_spells += player_spells(p, match_end, fixes)
        team_spells = remove_twelfth_player(team_spells, fixes)
        for s in team_spells:
            spells.append({
                "match_id": match_id,
                "team_id": team["team_id"],
                "player_id": s["player_id"],
                "position": s["position"],
                "from_clock": s["from"],
                "from_period": s["from_period"],
                "to_clock": s["to"],
                "to_period": s["to_period"],
                "start_reason": s["start_reason"],
                "end_reason": s["end_reason"],
                "seconds": spell_seconds(s["start"], s["end"], ends),
            })
        for fix, player_id, (period, clock) in fixes:
            fix_rows.append({"match_id": match_id, "team_id": team["team_id"], "player_id": player_id,
                             "fix": fix, "period": period, "clock_seconds": clock})
    return spells, players, sending_offs, fix_rows


# ---------- database ----------

SCHEMA = """
CREATE TABLE matches (
    match_id INTEGER PRIMARY KEY, league VARCHAR, competition_id INTEGER, season_id INTEGER,
    match_date DATE, match_week INTEGER,
    home_team_id INTEGER, home_team VARCHAR, away_team_id INTEGER, away_team VARCHAR,
    home_score INTEGER, away_score INTEGER
);
CREATE TABLE match_periods (
    match_id INTEGER, period INTEGER, start_seconds INTEGER, end_seconds INTEGER
);
CREATE TABLE events (
    event_id VARCHAR, match_id INTEGER, idx INTEGER, period INTEGER, minute INTEGER, second INTEGER,
    type VARCHAR, possession INTEGER, possession_team_id INTEGER, play_pattern VARCHAR,
    team_id INTEGER, player_id INTEGER, position VARCHAR,
    x DOUBLE, y DOUBLE, end_x DOUBLE, end_y DOUBLE, under_pressure BOOLEAN,
    pass_length DOUBLE, pass_type VARCHAR, pass_outcome VARCHAR, pass_height VARCHAR,
    pass_technique VARCHAR, pass_cross BOOLEAN, pass_recipient_id INTEGER,
    pass_shot_assist BOOLEAN, pass_goal_assist BOOLEAN,
    shot_xg DOUBLE, shot_type VARCHAR, shot_outcome VARCHAR, shot_body_part VARCHAR, shot_key_pass_id VARCHAR,
    duel_type VARCHAR, duel_outcome VARCHAR, dribble_outcome VARCHAR, interception_outcome VARCHAR,
    recovery_failure BOOLEAN, ball_receipt_outcome VARCHAR, card VARCHAR
);
CREATE TABLE lineup_spells (
    match_id INTEGER, team_id INTEGER, player_id INTEGER, position VARCHAR,
    from_clock VARCHAR, from_period INTEGER, to_clock VARCHAR, to_period INTEGER,
    start_reason VARCHAR, end_reason VARCHAR, seconds INTEGER
);
CREATE TABLE sending_offs (
    match_id INTEGER, team_id INTEGER, player_id INTEGER, period INTEGER, clock_seconds INTEGER
);
-- Every correction made to StatsBomb's lineups, and when (see player_spells).
CREATE TABLE lineup_fixes (
    match_id INTEGER, team_id INTEGER, player_id INTEGER, fix VARCHAR, period INTEGER, clock_seconds INTEGER
);
CREATE TABLE position_groups (position VARCHAR PRIMARY KEY, position_group VARCHAR);
"""

# Built from the loaded tables once every match is in.
DERIVED_TABLES = """
CREATE TABLE teams AS
SELECT DISTINCT home_team_id AS team_id, home_team AS team_name, league FROM matches
UNION
SELECT DISTINCT away_team_id, away_team, league FROM matches;

-- Minutes per player, match and position. A player who changed position
-- mid-match has one row per position.
CREATE TABLE player_match_minutes AS
SELECT s.match_id, s.team_id, s.player_id, s.position, g.position_group,
       sum(s.seconds) / 60.0 AS minutes
FROM lineup_spells s
JOIN position_groups g USING (position)
GROUP BY ALL;

-- One row per player and team in 2015/16. The main position is the one with
-- the most minutes (ties broken alphabetically, so every rebuild agrees), and
-- its group is the player's position group.
CREATE TABLE player_seasons AS
WITH position_minutes AS (
    SELECT player_id, team_id, position, position_group, sum(minutes) AS minutes
    FROM player_match_minutes
    GROUP BY ALL
),
main_position AS (
    SELECT player_id, team_id, position AS main_position, position_group
    FROM position_minutes
    QUALIFY row_number() OVER (PARTITION BY player_id, team_id ORDER BY minutes DESC, position) = 1
),
totals AS (
    SELECT player_id, team_id, sum(minutes) AS minutes,
           count(DISTINCT match_id) FILTER (WHERE minutes > 0) AS appearances
    FROM player_match_minutes
    GROUP BY ALL
),
-- A start means being on the pitch at kick-off. The 'Starting XI' label is
-- not used: in a few team-matches StatsBomb labels starters 'Tactical Shift'.
starts AS (
    SELECT player_id, team_id, count(DISTINCT match_id) AS starts
    FROM lineup_spells
    WHERE from_period = 1 AND from_clock = '00:00'
    GROUP BY ALL
)
SELECT t.player_id, p.player_name, t.team_id, tm.team_name AS team, tm.league,
       t.minutes, t.appearances, coalesce(s.starts, 0) AS starts,
       m.main_position, m.position_group
FROM totals t
JOIN main_position m USING (player_id, team_id)
JOIN players p USING (player_id)
JOIN teams tm USING (team_id)
LEFT JOIN starts s USING (player_id, team_id);
"""


def insert_rows(con, table, rows):
    """Append a list of dicts to a table, matching columns by name."""
    if rows:
        con.register("rows_df", pd.DataFrame(rows))
        con.execute(f"INSERT INTO {table} BY NAME SELECT * FROM rows_df")
        con.unregister("rows_df")


def match_row(m, league):
    return {
        "match_id": m["match_id"], "league": league,
        "competition_id": m["competition"]["competition_id"], "season_id": m["season"]["season_id"],
        "match_date": m["match_date"], "match_week": m.get("match_week"),
        "home_team_id": m["home_team"]["home_team_id"], "home_team": m["home_team"]["home_team_name"],
        "away_team_id": m["away_team"]["away_team_id"], "away_team": m["away_team"]["away_team_name"],
        "home_score": m["home_score"], "away_score": m["away_score"],
    }


def load_match(con, match_id):
    """Flatten one match's events and lineups and append them to the tables.
    Returns the players seen in its lineups."""
    ensure_cached(match_id)
    event_rows = [flatten_event(e, match_id) for e in read_json_gz(events_path(match_id)).values()]
    ends = period_ends(event_rows)
    spells, players, sending_offs, fixes = lineup_rows(read_json_gz(lineups_path(match_id)), match_id, ends)
    insert_rows(con, "events", event_rows)
    insert_rows(con, "lineup_spells", spells)
    insert_rows(con, "sending_offs", sending_offs)
    insert_rows(con, "lineup_fixes", fixes)
    insert_rows(con, "match_periods", [
        {"match_id": match_id, "period": p, "start_seconds": PERIOD_START[p], "end_seconds": end}
        for p, end in sorted(ends.items())
    ])
    return players


def load_finishing_skill(con):
    """Copy the xG project's per-player finishing estimates in, if the CSV exists."""
    if XG_FINISHING_CSV.exists():
        con.execute("CREATE TABLE finishing_skill AS SELECT * FROM read_csv(?)", [str(XG_FINISHING_CSV)])
        return con.execute("SELECT count(*) FROM finishing_skill").fetchone()[0]
    return None


def build(league_keys):
    """Build a fresh database for the given leagues, then swap it into place."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = DB_PATH.with_suffix(".building.duckdb")
    tmp_path.unlink(missing_ok=True)
    con = duckdb.connect(str(tmp_path))
    con.execute(SCHEMA)
    insert_rows(con, "position_groups",
                [{"position": p, "position_group": g} for p, g in POSITION_GROUPS.items()])

    players = {}
    for key in league_keys:
        league = LEAGUES[key][0]
        matches = match_list(key)
        started = time.time()
        insert_rows(con, "matches", [match_row(m, league) for m in matches])
        for i, m in enumerate(matches, 1):
            for p in load_match(con, m["match_id"]):
                players[p["player_id"]] = p  # the same player appears in many lineups
            if i % 50 == 0 or i == len(matches):
                print(f"  {league}: {i}/{len(matches)} matches ({time.time() - started:.0f} s)")

    con.register("players_df", pd.DataFrame(list(players.values())))
    # The display name is the common name ("N'Golo Kanté") when StatsBomb has
    # one, else the full legal name.
    con.execute("""
        CREATE TABLE players AS
        SELECT player_id, player_name AS full_name, player_nickname AS nickname,
               coalesce(player_nickname, player_name) AS player_name, country
        FROM players_df
    """)
    con.unregister("players_df")
    con.execute(DERIVED_TABLES)
    finishing = load_finishing_skill(con)
    # The per-90 table is built here too, so a fresh database is always complete.
    # `python -m src.metrics` rebuilds just the metric tables after a definition changes.
    metrics.build(con)
    con.close()
    os.replace(tmp_path, DB_PATH)
    return finishing


def summary():
    """Print what was loaded: counts per league and minutes per StatsBomb position."""
    con = duckdb.connect(str(DB_PATH), read_only=True)
    print("\nMatches per league (expected in brackets):")
    for league, n in con.execute("SELECT league, count(*) FROM matches GROUP BY 1 ORDER BY 1").fetchall():
        print(f"  {league:15s} {n:4d} ({EXPECTED_MATCHES[league]})")
    for table in ["events", "lineup_spells", "players", "player_seasons", "sending_offs", "lineup_fixes"]:
        print(f"  {table:15s} {con.execute(f'SELECT count(*) FROM {table}').fetchone()[0]:,} rows")
    print("\nCorrections to StatsBomb's lineups:")
    for fix, n, matches in con.execute("""
        SELECT fix, count(*), count(DISTINCT (match_id, team_id)) FROM lineup_fixes GROUP BY 1 ORDER BY 2 DESC
    """).fetchall():
        print(f"  {fix:36s} {n:4d} spells in {matches} team-matches")
    print("\nMinutes per StatsBomb position (for checking the position-group map):")
    rows = con.execute("""
        SELECT position, position_group, round(sum(minutes)) AS minutes
        FROM player_match_minutes GROUP BY ALL ORDER BY position_group, minutes DESC
    """).fetchall()
    for position, group, minutes in rows:
        print(f"  {group:3s} {position:28s} {minutes:>9,.0f}")
    con.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--leagues", nargs="+", default=["pl"], choices=[*LEAGUES, "all"])
    args = parser.parse_args()
    keys = list(LEAGUES) if "all" in args.leagues else args.leagues
    print(f"Raw cache: {RAW_DIR}")
    started = time.time()
    finishing = build(keys)
    print(f"Built {DB_PATH.name} in {time.time() - started:.0f} s")
    print(f"finishing_skill: {finishing} players from {XG_FINISHING_CSV}" if finishing is not None
          else f"finishing_skill: skipped, {XG_FINISHING_CSV} not found")
    summary()


if __name__ == "__main__":
    main()
