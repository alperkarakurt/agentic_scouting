"""The README's example memos are copied from run logs, never typed."""
import json

from scripts import examples
from src.agent import EXAMPLES


def save_log(runs_dir, name, question, memo, status="end_turn"):
    log = {"question": question, "status": status, "memo": memo, "settings": {"model": "claude-sonnet-5-5"},
           "requests": [{}, {}], "tool_calls": [{"name": "player_profile"}], "drafts": [], "cost_usd": 0.0381,
           "grounding": {"passed": True, "numbers": 0, "traced": {}, "untraced": [], "problems": []}}
    (runs_dir / name).write_text(json.dumps(log), encoding="utf-8")


def test_each_example_comes_from_its_newest_finished_run(tmp_path):
    runs, out = tmp_path / "runs", tmp_path / "out"
    runs.mkdir()
    save_log(runs, "20261204-100000-000000.json", EXAMPLES[0], "older memo")
    save_log(runs, "20261204-110000-000000.json", EXAMPLES[0], "newer memo")
    save_log(runs, "20261204-120000-000000.json", EXAMPLES[0], "", status="api_error")   # newest, but no memo
    save_log(runs, "20261204-100000-000001.json", "another question", "not an example")
    assert examples.write_examples(runs, out) == [2, 3]   # no run yet for examples 2 and 3
    page = (out / "example-1.md").read_text(encoding="utf-8")
    assert "newer memo" in page and "older memo" not in page
    assert "20261204-110000-000000.json" in page and "$0.0381" in page and "`player_profile`" in page
    assert sorted(p.name for p in out.iterdir()) == ["example-1.md"]
