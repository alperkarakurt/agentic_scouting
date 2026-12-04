"""Paths, settings and the league list, shared by every module.

Settings come from environment variables. A local .env file (git-ignored) can
set them; see .env.example for the list. A variable already set in the shell
wins over the .env file.
"""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env", override=False)

# Windows consoles default to a legacy code page, and print("Kanté") would
# crash there. UTF-8 output avoids that.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

DATA = ROOT / "data"
DB_PATH = DATA / "scouting.duckdb"
CHARTS_DIR = DATA / "charts"
MATCHES_DIR = DATA / "matches"   # the four small match lists, always cached here
RUNS_DIR = Path(os.environ.get("RUNS_DIR") or ROOT / "runs")   # agent run logs; tests point it elsewhere

# The raw StatsBomb cache: events in <match_id>.json.gz, lineups in
# lineups/<match_id>.json.gz. DATA_DIR lets this project reuse a sibling
# project's cache instead of downloading 1,517 matches again.
RAW_DIR = Path(os.environ.get("DATA_DIR") or DATA / "raw")

# Optional per-player finishing estimates from the Bayesian xG project.
XG_FINISHING_CSV = Path(
    os.environ.get("XG_FINISHING_CSV")
    or ROOT.parent / "bayesian_xg" / "reports" / "finishing_skill.csv"
)

# The four complete 2015/16 league seasons in StatsBomb Open Data.
# key -> (league name, competition_id, season_id)
LEAGUES = {
    "pl": ("Premier League", 2, 27),
    "laliga": ("La Liga", 11, 27),
    "seriea": ("Serie A", 12, 27),
    "ligue1": ("Ligue 1", 7, 27),
}

# Match counts in the StatsBomb match lists (read 2026-12-03 by the sibling
# project and again by this project's ingest). Ligue 1 has 377, not 380.
EXPECTED_MATCHES = {
    "Premier League": 380,
    "La Liga": 380,
    "Serie A": 380,
    "Ligue 1": 377,
}
