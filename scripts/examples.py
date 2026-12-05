"""Write the three example memos into docs/examples/, from saved run logs.

    python -m scripts.examples

For each example question it takes the newest run log in runs/ that asked
it, and writes the memo as the agent wrote it, with the grounding result,
the tool calls and the cost from the same log. No API call: the memos in
the README are copies of real runs, never typed.
"""
import json
import sys

from src.agent import EXAMPLES
from src.config import ROOT, RUNS_DIR
from src.grounding import summary

OUT_DIR = ROOT / "docs" / "examples"


def newest_run(question, runs_dir=RUNS_DIR):
    """The newest log (file names are timestamps) that asked this question and got a memo."""
    for path in sorted(runs_dir.glob("*.json"), reverse=True):
        log = json.loads(path.read_text(encoding="utf-8"))
        if log["question"] == question and log["status"] == "end_turn":
            return path.name, log
    return None, None


def page(number, name, log):
    calls = ", ".join(f"`{call['name']}`" for call in log["tool_calls"]) or "none"
    return (f"# Example {number}\n\n"
            f"> {log['question']}\n\n"
            f"Run `{name}` with `{log['settings']['model']}`: {len(log['requests'])} requests, "
            f"{len(log['tool_calls'])} tool calls ({calls}), "
            f"{'one repair round' if log['drafts'] else 'no repair round'}, cost ${log['cost_usd']:.4f}.\n\n"
            f"{summary(log['grounding'])}\n\n"
            f"The memo, exactly as the agent wrote it:\n\n---\n\n{log['memo'].strip()}\n")


def write_examples(runs_dir=RUNS_DIR, out_dir=OUT_DIR):
    out_dir.mkdir(parents=True, exist_ok=True)
    missing = []
    for number, question in enumerate(EXAMPLES, start=1):
        name, log = newest_run(question, runs_dir)
        if log is None:
            missing.append(number)
            continue
        (out_dir / f"example-{number}.md").write_text(page(number, name, log), encoding="utf-8")
        print(f"example {number}: {name}")
    return missing


def main():
    missing = write_examples()
    if missing:
        sys.exit(f"No finished run for example(s) {missing}: run python -m src.agent --example N first.")


if __name__ == "__main__":
    main()
