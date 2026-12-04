"""Per-90 metrics for every player-season, and their percentiles within each
position group.

Usage:
    python -m src.metrics    rebuild the metric tables in data/scouting.duckdb
                             (src/ingest.py also calls build() at the end)

Each metric is one SQL file in sql/metrics/. Its first line is a one-line
definition comment, and those lines are the glossary the agent quotes. A
per-90 file (`*_p90.sql`) returns `player_id, team_id, total`. A completion
file (`*_pct.sql`) returns `player_id, team_id, completed, attempted`.
sql/pitch.sql holds the pitch geometry the files share.

Tables built:
    metric_definitions  metric, category, definition: the glossary
    metric_totals       the raw count behind every metric, for every player-team,
                        so any per-90 value can be traced back to a count
    player_stats        one row per player-team with at least 900 minutes: each
                        metric, then its percentile (0-100) in the position group
"""

import time

import duckdb

from src.config import DB_PATH, ROOT

SQL_DIR = ROOT / "sql"
MIN_MINUTES = 900

# Every metric, in display order, with its category (which sets its colour on the radar chart).
METRICS = {
    "np_goals_p90": "attacking",
    "np_xg_p90": "attacking",
    "shots_p90": "attacking",
    "xa_p90": "attacking",
    "key_passes_p90": "attacking",
    "touches_in_box_p90": "attacking",
    "prog_passes_p90": "progression",
    "prog_carries_p90": "progression",
    "final_third_passes_p90": "progression",
    "dribbles_won_p90": "progression",
    "pressures_p90": "defending",
    "att_third_pressures_p90": "defending",
    "ball_recoveries_p90": "defending",
    "interceptions_p90": "defending",
    "tackles_won_p90": "defending",
    "pass_completion_pct": "passing",
    "long_pass_completion_pct": "passing",
}


def metric_sql(metric):
    """The SELECT in sql/metrics/<metric>.sql, without a trailing semicolon."""
    return (SQL_DIR / "metrics" / f"{metric}.sql").read_text(encoding="utf-8").strip().rstrip(";")


def definition(metric):
    """The one-line definition comment at the top of a metric's SQL file."""
    first_line = metric_sql(metric).splitlines()[0]
    if not first_line.startswith("-- "):
        raise ValueError(f"sql/metrics/{metric}.sql must start with a '-- ' definition line")
    return first_line[3:].strip()


def glossary():
    """{metric: definition} for every metric, in display order."""
    return {metric: definition(metric) for metric in METRICS}


def is_per90(metric):
    """True for a count per 90 minutes, False for a completion percentage."""
    return metric.endswith("_p90")


# ---------- the generated SQL ----------

def totals_insert(metric):
    """Run one metric's SQL file and append its rows to metric_totals.

    A per-90 metric has a `total` and no `attempted`. For a completion metric,
    `total` holds the completed passes and `attempted` the attempts.
    """
    columns = "total, NULL" if is_per90(metric) else "completed, attempted"
    return f"""
        INSERT INTO metric_totals
        SELECT '{metric}', player_id, team_id, {columns}
        FROM ({metric_sql(metric)}
        )"""


def value_column(metric):
    """The SQL for one metric's value, read from metric_totals.

    A player with no events of a kind has 0 per 90, not a missing value.
    A player with no attempts has no completion %: NULL, never 0 or 100.
    """
    total = f"sum(t.total) FILTER (WHERE t.metric = '{metric}')"
    if is_per90(metric):
        return f"coalesce({total}, 0) * 90 / s.minutes AS {metric}"
    attempted = f"sum(t.attempted) FILTER (WHERE t.metric = '{metric}')"
    return f"100.0 * {total} / {attempted} AS {metric}"


def percentile_column(metric):
    """The SQL for one metric's percentile within the position group.

    percent_rank() is (rank - 1) / (players in the group - 1), so the lowest
    value in the group gets 0 and the highest gets 100. Tied players share the
    lower rank. A NULL value gets no percentile, and partitioning on
    `IS NULL` keeps it out of the others' ranking (by default it would sort last
    and take 100).
    """
    return (f"CASE WHEN {metric} IS NOT NULL THEN 100 * percent_rank() OVER "
            f"(PARTITION BY position_group, {metric} IS NULL ORDER BY {metric}) END "
            f"AS {metric}_percentile")


PLAYER_COLUMNS = ["player_id", "player_name", "team_id", "team", "league",
                  "position_group", "main_position", "minutes", "appearances", "starts"]


def player_stats_sql():
    """CREATE TABLE player_stats: per-90 values, then percentiles, for players
    with at least MIN_MINUTES minutes. Columns: player details, then each
    metric followed by its percentile."""
    values = ",\n           ".join(value_column(m) for m in METRICS)
    percentiles = ",\n           ".join(percentile_column(m) for m in METRICS)
    player = ", ".join("s." + c for c in PLAYER_COLUMNS)
    output = ", ".join(PLAYER_COLUMNS + [col for m in METRICS for col in (m, f"{m}_percentile")])
    # GROUP BY lists the player columns by name: DuckDB's GROUP BY ALL rejects
    # s.minutes inside an expression that also holds an aggregate.
    return f"""
    CREATE TABLE player_stats AS
    WITH per90 AS (
        SELECT {player},
           {values}
        FROM player_seasons s
        LEFT JOIN metric_totals t USING (player_id, team_id)
        WHERE s.minutes >= {MIN_MINUTES}
        GROUP BY {player}
    ),
    ranked AS (
        SELECT *,
           {percentiles}
        FROM per90
    )
    SELECT {output}
    FROM ranked
    ORDER BY position_group, player_name, team"""


# ---------- build ----------

def build(con):
    """(Re)build metric_definitions, metric_totals and player_stats on an open
    read-write connection that already has `events` and `player_seasons`.

    It runs as one transaction: if any metric fails, the old tables stay as they were.
    """
    con.begin()
    try:
        con.execute((SQL_DIR / "pitch.sql").read_text(encoding="utf-8"))
        for table in ["metric_definitions", "metric_totals", "player_stats"]:
            con.execute(f"DROP TABLE IF EXISTS {table}")
        con.execute("CREATE TABLE metric_definitions (metric VARCHAR PRIMARY KEY, category VARCHAR, definition VARCHAR)")
        con.executemany("INSERT INTO metric_definitions VALUES (?, ?, ?)",
                        [(m, METRICS[m], d) for m, d in glossary().items()])
        con.execute("""CREATE TABLE metric_totals (
            metric VARCHAR, player_id INTEGER, team_id INTEGER, total DOUBLE, attempted INTEGER)""")
        for metric in METRICS:
            con.execute(totals_insert(metric))
        con.execute(player_stats_sql())
        con.commit()
    except Exception:
        con.rollback()
        raise


def summary(con):
    """Print the size of each peer group and the top three players for each metric."""
    print(f"\nplayer_stats: players with at least {MIN_MINUTES} minutes, per position group")
    for group, n in con.execute("SELECT position_group, count(*) FROM player_stats GROUP BY 1 ORDER BY 1").fetchall():
        print(f"  {group:3s} {n:4d}")
    print("\nTop three per metric, outfield players (a sanity check that the leaders make football sense):")
    for metric in METRICS:
        top = con.execute(f"""
            SELECT player_name, team, position_group, {metric} FROM player_stats
            WHERE position_group <> 'GK' AND {metric} IS NOT NULL
            ORDER BY {metric} DESC LIMIT 3
        """).fetchall()
        leaders = "; ".join(f"{p} ({t}, {g}) {v:.2f}" for p, t, g, v in top)
        print(f"  {metric:26s} {leaders}")


def main():
    started = time.time()
    con = duckdb.connect(str(DB_PATH))
    build(con)
    print(f"Built the metric tables in {time.time() - started:.1f} s")
    summary(con)
    con.close()


if __name__ == "__main__":
    main()
