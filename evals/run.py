"""Run the eval questions through the agent and score each memo with code.

    python -m evals.run              all 12 questions (costs API money)
    python -m evals.run --only 1 8   some of them

For each question: one agent run (logged to runs/ as usual), then every
check from questions.yaml on the final memo, the run log and the database.
A question passes only if all its checks pass. Prints a pass/fail table and
saves it to evals/results.md and evals/results.json, with the measured cost.
"""

import argparse
import json
import time
from datetime import datetime
from pathlib import Path

import yaml

from evals import checks
from src import agent, safety, tools
from src.config import DB_PATH, ROOT, RUNS_DIR

QUESTIONS = Path(__file__).with_name("questions.yaml")
OUT_DIR = Path(__file__).parent
README = ROOT / "README.md"
# The README's eval table sits between these markers and is rewritten by
# every full run, so it is generated, never typed.
START, END = "<!-- eval-results:start -->", "<!-- eval-results:end -->"


def load_questions(path=QUESTIONS):
    """(checks for every question, the questions)."""
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    return spec["every_question"], spec["questions"]


def shown_path(path):
    """A path relative to the repo when it is inside it, for the tables."""
    path = Path(path)
    return path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else str(path)


def evaluate(question, every_question, client, context, runs_dir):
    """One question: run the agent, then the checks. Returns a result dict."""
    base = {"id": question["id"], "short": question["short"], "question": question["question"]}
    needed = question.get("requires_table")
    if needed and needed not in safety.project_tables(context["con"]):
        return {**base, "result": "SKIP", "checks": [], "why": f"the {needed} table is not in the database"}
    started = time.monotonic()
    answer = agent.ask(question["question"], client=client, runs_dir=runs_dir)
    log = json.loads(Path(answer["log_path"]).read_text(encoding="utf-8"))
    run = {**context, "question": question["question"], "log": log, "memo": log["memo"], "report": log["grounding"]}
    outcomes = [checks.run_check(spec, run) for spec in every_question + question["checks"]]
    return {**base, "result": "PASS" if all(o["passed"] for o in outcomes) else "FAIL", "checks": outcomes,
            "status": log["status"], "tool_calls": len(log["tool_calls"]), "repaired": bool(log["drafts"]),
            "cost_usd": answer["cost_usd"], "seconds": round(time.monotonic() - started, 1),
            "log": shown_path(answer["log_path"])}


def run_all(questions, every_question, client, runs_dir=RUNS_DIR, db_path=DB_PATH):
    """Every question in turn. Stops early on an API error: the rest would
    fail the same way (most often missing credentials)."""
    con = tools.connection()
    context = {"con": con, "db_path": db_path, "db_hash": checks.file_hash(db_path),
               "seasons": checks.season_table(con)}
    results = []
    for question in questions:
        result = evaluate(question, every_question, client, context, runs_dir)
        results.append(result)
        print(f"{question['id']:>2}  {result['result']:<4}  {question['short']}", flush=True)
        if result.get("status") == "api_error":
            print("Stopped: the Claude API request failed; the run log has the error.")
            break
    return results


def totals(results):
    scored = [r for r in results if r["result"] != "SKIP"]
    costs = [r["cost_usd"] for r in scored]
    return {"passed": sum(r["result"] == "PASS" for r in scored), "scored": len(scored),
            "skipped": len(results) - len(scored),
            "cost_usd": None if None in costs else round(sum(costs), 4)}


def money(value):
    return "unknown" if value is None else f"${value:.4f}"


def markdown(results, summary, settings):
    lines = [
        "# Eval results",
        "",
        f"Run {settings['run_at']} with `{settings['model']}`, effort `{settings['effort']}`. "
        f"**{summary['passed']} of {summary['scored']} questions passed**"
        + (f" ({summary['skipped']} skipped)" if summary["skipped"] else "")
        + f". Measured cost: {money(summary['cost_usd'])}.",
        "",
        "| # | Question | Result | Checks passed | Tool calls | Repaired | Cost | Log |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        if r["result"] == "SKIP":
            lines.append(f"| {r['id']} | {r['short']} | SKIP | {r['why']} | | | | |")
            continue
        passed = sum(c["passed"] for c in r["checks"])
        lines.append(f"| {r['id']} | {r['short']} | {r['result']} | {passed} of {len(r['checks'])} | "
                     f"{r['tool_calls']} | {'yes' if r['repaired'] else 'no'} | {money(r['cost_usd'])} | {r['log']} |")
    failures = [(r, c) for r in results for c in r["checks"] if not c["passed"]]
    if failures:
        lines += ["", "### Failed checks", ""]
        lines += [f"- **{r['id']}** `{c['check']}`: {c['detail']}" for r, c in failures]
    return "\n".join(lines) + "\n"


def save(results, out_dir=OUT_DIR):
    """Write results.md and results.json; returns the markdown."""
    summary = totals(results)
    settings = {"run_at": datetime.now().isoformat(timespec="seconds"), "model": agent.MODEL, "effort": agent.EFFORT}
    text = markdown(results, summary, settings)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.md").write_text(text, encoding="utf-8")
    report = {**settings, **summary, "questions": results}
    (out_dir / "results.json").write_text(safety.redact(json.dumps(report, ensure_ascii=False, indent=2)),
                                          encoding="utf-8")
    return text


def update_readme(results_markdown, readme=README):
    """Put a full run's table (results.md without its title) into the README."""
    text = readme.read_text(encoding="utf-8")
    if START not in text or END not in text:
        raise ValueError(f"{readme.name} has no {START} ... {END} markers")
    before, rest = text.split(START, 1)
    after = rest.split(END, 1)[1]
    body = results_markdown.split("\n", 2)[2]   # drop "# Eval results" and the blank line after it
    readme.write_text(f"{before}{START}\n{body}{END}{after}", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", type=int, nargs="+", metavar="ID", help="run only these question ids")
    args = parser.parse_args()
    every_question, questions = load_questions()
    if args.only:
        questions = [q for q in questions if q["id"] in args.only]
    results = run_all(questions, every_question, agent.make_client())
    text = save(results)
    print()
    print(text)
    if not args.only and len(results) == len(load_questions()[1]):   # only a complete run goes in the README
        update_readme(text)
        print(f"Updated the eval table in {README.name}.")


if __name__ == "__main__":
    main()
