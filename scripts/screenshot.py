"""Take the README screenshot of the app, from a saved run (no API call).

    python -m scripts.screenshot                          the newest run in runs/
    python -m scripts.screenshot 20261205-101500-123456.json

Starts the app headless on a free port, opens the run by link (?run=...),
waits for the page and its radar charts, saves docs/screenshot.png, and
stops the app. Needs Playwright's Chromium: `python -m playwright install
chromium`, once.
"""

import argparse
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

from src.config import ROOT, RUNS_DIR

OUT = ROOT / "docs" / "screenshot.png"
WIDTH = 1400


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_until_up(port, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/_stcore/health", timeout=2) as reply:
                if reply.read() == b"ok":
                    return
        except OSError:
            time.sleep(0.5)   # the server is still starting
    raise RuntimeError(f"the app did not start within {seconds} s")


def screenshot(run_name, out=OUT):
    port = free_port()
    server = subprocess.Popen([sys.executable, "-m", "streamlit", "run", str(ROOT / "app.py"),
                               "--server.headless", "true", "--server.port", str(port),
                               "--browser.gatherUsageStats", "false", "--client.toolbarMode", "viewer"],
                              cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_until_up(port)
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": WIDTH, "height": 1000})
            page.goto(f"http://127.0.0.1:{port}/?run={run_name}")
            # The caption naming the log file is the last thing the page draws.
            page.get_by_text(f"log: runs/{run_name}").wait_for(timeout=120_000)
            page.wait_for_function("Array.from(document.images).every(image => image.complete)", timeout=60_000)
            # Make the window as tall as the content, so the picture has all of it and no blank tail.
            content = page.locator('[data-testid="stMainBlockContainer"]').bounding_box()
            page.set_viewport_size({"width": WIDTH, "height": int(content["y"] + content["height"]) + 40})
            out.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(out))
            browser.close()
    finally:
        server.terminate()
        server.wait(timeout=30)
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run", nargs="?", help="a run log's file name in runs/ (default: the newest)")
    parser.add_argument("--out", default=str(OUT), help="where to save the PNG")
    args = parser.parse_args()
    runs = sorted(p.name for p in RUNS_DIR.glob("*.json"))
    if not runs:
        sys.exit(f"No run logs in {RUNS_DIR}: ask the agent a question first.")
    name = args.run or runs[-1]
    if name not in runs:
        sys.exit(f"{name} is not a run log in {RUNS_DIR}")
    print(f"Saved {screenshot(name, out=Path(args.out))}")


if __name__ == "__main__":
    main()
