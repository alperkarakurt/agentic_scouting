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
    completion_priors   per completion metric and position group: the group
                        average and how many attempts it weighs (see below)
    player_stats        one row per player-team with at least 900 minutes: each
                        metric, then its percentile (0-100) in the position group.
                        Completion % are adjusted for small samples, with the
                        raw % and the attempts kept beside them.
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

# How each metric is named on charts and in the app.
METRIC_LABELS = {
    "np_goals_p90": "Non-penalty goals",
    "np_xg_p90": "Non-penalty xG",
    "shots_p90": "Shots",
    "xa_p90": "xA",
    "key_passes_p90": "Key passes",
    "touches_in_box_p90": "Touches in box",
    "prog_passes_p90": "Progressive passes",
    "prog_carries_p90": "Progressive carries",
    "final_third_passes_p90": "Passes into final third",
    "dribbles_won_p90": "Successful dribbles",
    "pressures_p90": "Pressures",
    "att_third_pressures_p90": "Pressures in attacking third",
    "ball_recoveries_p90": "Ball recoveries",
    "interceptions_p90": "Interceptions",
    "tackles_won_p90": "Tackles won",
    "pass_completion_pct": "Pass completion %",
    "long_pass_completion_pct": "Long pass completion %",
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


def value_columns(metric):
    """One metric's columns in the per90 step, read from metric_totals.

    A player with no events of a kind has 0 per 90, not a missing value. For a
    completion metric this step keeps the completed and attempted counts; the
    adjusted step turns them into percentages.
    """
    total = f"sum(t.total) FILTER (WHERE t.metric = '{metric}')"
    if is_per90(metric):
        return [f"coalesce({total}, 0) * 90 / s.minutes AS {metric}"]
    attempted = f"sum(t.attempted) FILTER (WHERE t.metric = '{metric}')"
    return [f"{total} AS {metric}_completed", f"{attempted} AS {metric}_attempts"]


# ---------- small samples: completion percentages ----------
#
# A completion % from 10 attempts is mostly luck: 8 of 10 long passes (Benik
# Afobe's season) ranked 97th percentile among strikers. So each rate is
# pulled toward the position group's average, by an amount that depends on
# the number of attempts (empirical Bayes):
#
#     adjusted = (completed + k x group average) / (attempted + k)
#
# k works like k extra attempts at the group average, added to every player's
# record: 1,000 attempts of the player's own barely move, 10 move a lot. k
# comes from the data. The spread of rates we observe in a group is the real
# spread between players plus binomial luck; the smaller the real spread, the
# bigger k. In Beta-binomial terms the prior is Beta(k x mean, k x (1 - mean))
# and `adjusted` is the posterior mean.

COMPLETION_PRIORS_SQL = f"""
CREATE TABLE completion_priors AS
WITH rates AS (
    -- Each eligible player's raw completion rate (0 to 1) and number of attempts.
    SELECT t.metric, s.position_group, t.total / t.attempted AS rate, t.attempted
    FROM metric_totals t
    JOIN player_seasons s USING (player_id, team_id)
    WHERE t.attempted > 0 AND s.minutes >= {MIN_MINUTES}
),
moments AS (
    SELECT metric, position_group, count(*) AS players,
           avg(rate) AS mean,
           var_samp(rate) AS observed_variance,
           avg(1.0 / attempted) AS mean_inverse_attempts
    FROM rates
    GROUP BY metric, position_group
),
spread AS (
    -- A player whose true rate is p shows, over n attempts, a rate with luck
    -- variance p (1 - p) / n. Averaged over the group, p (1 - p) is
    -- mean (1 - mean) - true_variance, so
    --     observed = true + (mean (1 - mean) - true) x avg(1 / n),
    -- which solves to:
    SELECT *,
           (observed_variance - mean * (1 - mean) * mean_inverse_attempts)
           / nullif(1 - mean_inverse_attempts, 0) AS true_variance
    FROM moments
)
SELECT metric, position_group, players,
       100 * mean AS prior_mean_pct,
       100 * sqrt(observed_variance) AS observed_sd_pct,
       CASE WHEN true_variance > 0 THEN 100 * sqrt(true_variance) END AS true_sd_pct,
       -- A Beta prior with this mean and variance weighs as much as this many attempts.
       CASE WHEN true_variance > 0 THEN mean * (1 - mean) / true_variance - 1 END AS prior_attempts
FROM spread
ORDER BY metric, position_group
"""


def check_priors(con):
    """Stop, naming the group, if a prior could not be estimated: fewer than two
    players, or no more spread between them than luck alone would produce."""
    bad = con.execute("""
        SELECT metric, position_group FROM completion_priors
        WHERE prior_attempts IS NULL OR prior_attempts < 0
    """).fetchall()
    if bad:
        raise ValueError(f"cannot estimate how much completion rates really differ in {bad}: "
                         "too few players, or no more spread than luck alone gives")


def completion_columns(metric):
    """The raw and adjusted completion % for one metric. A player with no
    attempts gets NULL for both, never 0 or 100."""
    prior = f"prior_{metric}"
    return [
        f"100.0 * {metric}_completed / {metric}_attempts AS {metric}_raw",
        f"100.0 * ({metric}_completed + {prior}.prior_mean_pct / 100 * {prior}.prior_attempts)"
        f" / ({metric}_attempts + {prior}.prior_attempts) AS {metric}",
    ]


def prior_join(metric):
    """Join one completion metric's prior for the player's position group."""
    prior = f"prior_{metric}"
    return (f"LEFT JOIN completion_priors {prior} ON {prior}.metric = '{metric}' "
            f"AND {prior}.position_group = per90.position_group")


# ---------- percentiles ----------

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


def output_columns(metric):
    """A metric's columns in player_stats: value and percentile, plus the raw %
    and the attempts for a completion metric."""
    columns = [metric, f"{metric}_percentile"]
    if not is_per90(metric):
        columns += [f"{metric}_raw", f"{metric}_attempts"]
    return columns


def player_stats_sql():
    """CREATE TABLE player_stats for players with at least MIN_MINUTES minutes,
    in three steps: per-90 values and completion counts (per90), completion
    percentages pulled toward the group average (adjusted), percentiles (ranked)."""
    completion = [m for m in METRICS if not is_per90(m)]
    player = ", ".join("s." + c for c in PLAYER_COLUMNS)
    values = ",\n           ".join(col for m in METRICS for col in value_columns(m))
    adjusted = ",\n           ".join(col for m in completion for col in completion_columns(m))
    joins = "\n        ".join(prior_join(m) for m in completion)
    percentiles = ",\n           ".join(percentile_column(m) for m in METRICS)
    output = ", ".join(PLAYER_COLUMNS + [col for m in METRICS for col in output_columns(m)])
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
    adjusted AS (
        SELECT per90.*,
           {adjusted}
        FROM per90
        {joins}
    ),
    ranked AS (
        SELECT *,
           {percentiles}
        FROM adjusted
    )
    SELECT {output}
    FROM ranked
    ORDER BY position_group, player_name, team"""


# ---------- build ----------

def build(con):
    """(Re)build the four metric tables on an open read-write connection that
    already has `events` and `player_seasons`.

    It runs as one transaction: if any metric fails, the old tables stay as they were.
    """
    con.begin()
    try:
        con.execute((SQL_DIR / "pitch.sql").read_text(encoding="utf-8"))
        for table in ["metric_definitions", "metric_totals", "completion_priors", "player_stats"]:
            con.execute(f"DROP TABLE IF EXISTS {table}")
        con.execute("CREATE TABLE metric_definitions (metric VARCHAR PRIMARY KEY, category VARCHAR, definition VARCHAR)")
        con.executemany("INSERT INTO metric_definitions VALUES (?, ?, ?)",
                        [(m, METRICS[m], d) for m, d in glossary().items()])
        con.execute("""CREATE TABLE metric_totals (
            metric VARCHAR, player_id INTEGER, team_id INTEGER, total DOUBLE, attempted INTEGER)""")
        for metric in METRICS:
            con.execute(totals_insert(metric))
        con.execute(COMPLETION_PRIORS_SQL)
        check_priors(con)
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
    print("\nCompletion priors: group average, and the number of attempts it weighs (k)")
    for metric, group, players, mean, observed, true, k in con.execute(
            "SELECT metric, position_group, players, prior_mean_pct, observed_sd_pct, true_sd_pct, prior_attempts "
            "FROM completion_priors").fetchall():
        print(f"  {metric:26s} {group:3s} {players:4d} players  average {mean:5.1f}%  "
              f"spread observed {observed:4.1f} / real {true:4.1f} points  k = {k:6.1f}")


def main():
    started = time.time()
    con = duckdb.connect(str(DB_PATH))
    build(con)
    print(f"Built the metric tables in {time.time() - started:.1f} s")
    summary(con)
    con.close()


if __name__ == "__main__":
    main()
