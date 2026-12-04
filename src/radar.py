"""A percentile radar chart for one player-season, saved as a PNG.

Usage:
    python -m src.radar "N'Golo Kanté"       writes data/charts/<player_id>_<team_id>.png

One wedge per metric. Its length is the player's percentile (0-100) within
the position group, and its colour is the metric's category. Goalkeepers get
no chart: the 17 metrics describe outfield play.

Design (the dataviz skill's rules): the four category colours are the first
four slots of its reference palette, in order, checked with its colour-blind
validator; text is always ink, never a category colour; 2 px white gaps
separate the wedges; gridlines are solid hairlines; every spoke is labelled
with its value, because a PNG has no hover to look it up.
"""

import argparse
import textwrap

import duckdb
import matplotlib

matplotlib.use("Agg")  # draw straight to files; never open a window
import matplotlib.pyplot as plt  # noqa: E402  (must come after use("Agg"))
import numpy as np  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402

from src.config import CHARTS_DIR, DB_PATH  # noqa: E402
from src.ingest import GROUP_NAMES  # noqa: E402
from src.metrics import METRIC_LABELS, METRICS, MIN_MINUTES  # noqa: E402
from src.similarity import find_player  # noqa: E402

CATEGORY_COLOURS = {
    "attacking": "#257de0",    # blue
    "progression": "#f47230",  # orange
    "defending": "#00b894",    # aqua
    "passing": "#f2a600",      # yellow
}
SURFACE = "#ffffff"
INK = "#191919"            # titles and values
INK_SECONDARY = "#666666"  # metric names, legend, subtitle, scale
GRID = "#e7e7e7"


def player_row(con, player_id, team_id):
    """The player's row of player_stats, plus the size of the peer group."""
    cursor = con.execute("""
        SELECT *, (SELECT count(*) FROM player_stats p WHERE p.position_group = s.position_group) AS peers
        FROM player_stats s WHERE player_id = ? AND team_id = ?
    """, [int(player_id), int(team_id)])  # int(): DuckDB rejects numpy integers
    row = cursor.fetchone()
    if row is None:
        raise ValueError(f"player {player_id} at team {team_id} is not in player_stats (under 900 minutes?)")
    return dict(zip([c[0] for c in cursor.description], row))


def label_alignment(angle):
    """Horizontal alignment for a label outside the circle: labels on the right
    half start at their point, labels on the left end at it."""
    x = np.sin(angle)  # angles run clockwise from the top
    return "left" if x > 0.15 else "right" if x < -0.15 else "center"


def radar_chart(con, player_id, team_id, out_dir=CHARTS_DIR):
    """Draw the player's percentile radar and return the PNG's path."""
    p = player_row(con, player_id, team_id)
    if p["position_group"] == "GK":
        raise ValueError("no radar for goalkeepers: the 17 metrics describe outfield play")

    metrics = list(METRICS)
    percentiles = [p[f"{m}_percentile"] for m in metrics]
    colours = [CATEGORY_COLOURS[METRICS[m]] for m in metrics]
    width = 2 * np.pi / len(metrics)
    angles = np.arange(len(metrics)) * width

    plt.rcParams["font.family"] = ["Segoe UI", "DejaVu Sans"]
    # A 9 x 8.8 inch page with a 5 inch circle whose bottom sits 1.3 inches up,
    # leaving room on every side for the metric names and below for the legend.
    width_in, height_in = 9, 8.8
    fig = plt.figure(figsize=(width_in, height_in), facecolor=SURFACE)
    ax = fig.add_axes([2 / width_in, 1.3 / height_in, 5 / width_in, 5 / height_in],
                      projection="polar", facecolor=SURFACE)
    ax.set_theta_offset(np.pi / 2)  # the first metric at the top...
    ax.set_theta_direction(-1)      # ...and the rest clockwise

    # The wedges. The white edge is the 2 px gap between neighbours, not a border.
    ax.bar(angles, percentiles, width=width, color=colours, edgecolor=SURFACE, linewidth=2, zorder=2)

    # Scale: hairline circles at 25 / 50 / 75 / 100. They carry no numbers,
    # because every wedge is labelled with its own value.
    ax.set_ylim(0, 100)
    ax.set_yticks([25, 50, 75, 100])
    ax.set_yticklabels([])
    ax.yaxis.grid(True, color=GRID, linewidth=0.8, linestyle="-")
    ax.xaxis.grid(False)
    ax.set_xticks([])
    ax.spines["polar"].set_visible(False)

    for angle, metric, pct in zip(angles, metrics, percentiles):
        # The value, on a ring just outside the circle. At the tip of a short
        # wedge, values would pile up in the middle where the spokes converge.
        ax.text(angle, 110, f"{pct:.1f}", ha="center", va="center", fontsize=8.5,
                color=INK, zorder=3, clip_on=False)
        # The metric's name outside the circle. The no-break space keeps "%" on
        # the same line as the word before it.
        name = textwrap.fill(METRIC_LABELS[metric].replace(" %", " %"), 15)
        ax.text(angle, 124, name, ha=label_alignment(angle),
                va="center", fontsize=8.5, color=INK_SECONDARY, linespacing=1.1, clip_on=False)

    group = p["position_group"]
    def from_top(inches):  # a height on the page, measured down from its top edge
        return 1 - inches / height_in

    fig.text(0.06, from_top(0.45), p["player_name"], fontsize=17, fontweight="bold", color=INK)
    fig.text(0.06, from_top(0.78), f"{p['team']}  ·  {p['league']}  ·  2015/16  ·  {p['minutes']:,.0f} minutes",
             fontsize=10.5, color=INK_SECONDARY)
    fig.text(0.06, from_top(1.08), f"Percentile against the {p['peers']} {GROUP_NAMES[group]} ({group}) with at least "
             f"{MIN_MINUTES} minutes in the four leagues; per 90 minutes unless marked %",
             fontsize=8.5, color=INK_SECONDARY)
    fig.legend(handles=[Patch(facecolor=c, label=cat.capitalize()) for cat, c in CATEGORY_COLOURS.items()],
               loc="lower center", ncol=4, frameon=False, fontsize=9, labelcolor=INK_SECONDARY,
               bbox_to_anchor=(0.5, 0.015), handlelength=1.2, columnspacing=1.8)

    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{player_id}_{team_id}.png"
    fig.savefig(path, dpi=150, facecolor=SURFACE)
    plt.close(fig)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("name", help="the player's name, exactly as in player_stats")
    args = parser.parse_args()
    con = duckdb.connect(str(DB_PATH), read_only=True)
    print(radar_chart(con, *find_player(con, args.name)))
    con.close()


if __name__ == "__main__":
    main()
