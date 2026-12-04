"""Players whose statistical profile is most like a given player's season.

Usage:
    python -m src.similarity "N'Golo Kanté"          the 10 most similar players
    python -m src.similarity "N'Golo Kanté" -n 5

How it works, for one player:
1. Take everyone in the same position group with at least 900 minutes
   (player_stats), across all four leagues.
2. Turn each of the 17 metrics into a z-score within that group:
   (value - group mean) / group standard deviation. Shots per 90 and pass
   completion % are on very different scales; z-scores put every metric in
   "standard deviations from a typical player in this role", so each counts
   equally.
3. Compare the player's 17 z-scores with everyone else's using cosine
   similarity: 1 means the same direction (the same shape of profile), 0
   unrelated, -1 opposite.

Goalkeepers are left out: the 17 metrics describe outfield play.
"""

import argparse

import duckdb
from sklearn.metrics.pairwise import cosine_similarity
from sklearn.preprocessing import StandardScaler

from src.config import DB_PATH
from src.metrics import METRICS

PLAYER_COLUMNS = ["player_id", "player_name", "team_id", "team", "league", "position_group", "minutes"]


def find_player(con, name):
    """The one player-season in player_stats whose name is exactly `name`
    (ignoring case), as (player_id, team_id).

    Exact names only: typo- and accent-tolerant matching is left to the
    agent's tools. A player who changed clubs between two of these
    leagues has one row per club, and then the club must be chosen.
    """
    rows = con.execute(
        "SELECT player_id, team_id, player_name, team FROM player_stats WHERE lower(player_name) = lower(?)",
        [name]).fetchall()
    if not rows:
        raise ValueError(f"no player named {name!r} with at least 900 minutes")
    if len(rows) > 1:
        raise ValueError(f"{name!r} has {len(rows)} seasons: " + "; ".join(f"{r[2]} ({r[3]})" for r in rows))
    return rows[0][0], rows[0][1]


def position_group(con, player_id, team_id):
    # int(): ids read back from a DataFrame are numpy integers, which DuckDB
    # does not accept as query parameters.
    row = con.execute("SELECT position_group FROM player_stats WHERE player_id = ? AND team_id = ?",
                      [int(player_id), int(team_id)]).fetchone()
    if row is None:
        raise ValueError(f"player {player_id} at team {team_id} is not in player_stats (under 900 minutes?)")
    return row[0]


def group_profiles(con, group):
    """Everyone in a position group, and their metrics as z-scores within it.

    Returns (players, z): a DataFrame with one row per player-team, and an
    array with one row of 17 z-scores per player, in the same order.
    """
    if group == "GK":
        raise ValueError("goalkeepers are not compared: the 17 metrics describe outfield play")
    players = con.execute(f"""
        SELECT {", ".join(PLAYER_COLUMNS + list(METRICS))}
        FROM player_stats WHERE position_group = ?
        ORDER BY player_id, team_id
    """, [group]).df()
    # StandardScaler: (value - mean) / standard deviation, column by column,
    # with the mean and SD of this group only.
    z = StandardScaler().fit_transform(players[list(METRICS)])
    return players, z


def similar_players(con, player_id, team_id, n=10):
    """The n players in the same position group whose profiles are most
    similar to this player's, best first, with a `similarity` column (-1 to 1).
    The player's own rows (one per club) are left out."""
    players, z = group_profiles(con, position_group(con, player_id, team_id))
    me = players.index[(players.player_id == player_id) & (players.team_id == team_id)][0]
    players["similarity"] = cosine_similarity(z[[me]], z)[0]
    others = players[players.player_id != player_id]
    return others.nlargest(n, "similarity")[PLAYER_COLUMNS + ["similarity"]].reset_index(drop=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("name", help="the player's name, exactly as in player_stats")
    parser.add_argument("-n", type=int, default=10, help="how many players to list (default 10)")
    args = parser.parse_args()
    con = duckdb.connect(str(DB_PATH), read_only=True)
    player_id, team_id = find_player(con, args.name)
    name, team, group, peers = con.execute("""
        SELECT player_name, team, position_group,
               (SELECT count(*) FROM player_stats p WHERE p.position_group = s.position_group)
        FROM player_stats s WHERE player_id = ? AND team_id = ?
    """, [player_id, team_id]).fetchone()
    print(f"The {args.n} {group} players most similar to {name} ({team}), out of {peers - 1}:\n")
    result = similar_players(con, player_id, team_id, args.n)
    for i, r in result.iterrows():
        print(f"  {i + 1:2d}. {r.player_name:28s} {r.team:26s} {r.league:15s} "
              f"{r.minutes:6,.0f} min   similarity {r.similarity:.3f}")
    con.close()


if __name__ == "__main__":
    main()
