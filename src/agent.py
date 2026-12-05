"""The agent: a tool-use loop over the Claude Messages API, written by hand.

Usage:
    python -m src.agent "Compare Riyad Mahrez, Dimitri Payet and Ousmane Dembélé as wide creators"
    python -m src.agent --example 1       one of the three example questions

Each run costs API money; its price is printed at the end and logged.
Credentials: `ant auth login`, or ANTHROPIC_API_KEY in your environment or
local .env. Nothing here ever prints or logs the key.

The loop, in ask():
1. Send the system prompt, the tool definitions and the question.
2. While the model asks for tools (stop_reason "tool_use"): run every tool
   call in its reply, and send all the results back in one user message.
   The reply itself goes back into the conversation unchanged, thinking
   blocks included: the API checks that the history is exactly what it sent.
3. After 10 tool calls, a last request with tool_choice "none" asks for the
   memo from what was gathered.
4. Stop at "end_turn" and run the grounding check. If it fails, one repair
   round: the report goes back to the model, which rewrites the memo, and
   the check runs again.
max_tokens, refusals and API errors end the run with a status and a log; they
never crash it. Every run is logged to runs/<timestamp>.json.

The client is an argument, so the tests drive the whole loop with a fake
client and never call the API.
"""

import argparse
import json
import os
import sys
import time
from datetime import datetime

import anthropic

from src import grounding, safety, tools
from src.config import RUNS_DIR
from src.metrics import MIN_MINUTES, glossary

MODEL = os.environ.get("ANTHROPIC_MODEL") or "claude-sonnet-5-5"
MAX_TOKENS = 16_000
EFFORT = "medium"            # the documented starting point for multistep tool use on Sonnet 5.5
MAX_TOOL_CALLS = 10
MAX_REQUESTS = 16            # a hard stop for any loop the rules above did not foresee
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# USD per million tokens: input, output, 5-minute cache write, cache read.
# From the Claude API pricing in the docs, read 2026-12-04. Sonnet 5 is the
# model the server-side fallback uses.
PRICES = {
    "claude-sonnet-5-5": (2.00, 10.00, 2.50, 0.10),
    "claude-sonnet-5": (2.00, 10.00, 2.50, 0.20),
}

EXAMPLES = [
    "Find me central midfielders who win the ball back as often as N'Golo Kanté did at Leicester, "
    "but complete more of their passes.",
    "Which Serie A full-backs progressed the ball the most per 90, and who are the three most similar "
    "players in the other leagues?",
    "Compare Riyad Mahrez, Dimitri Payet and Ousmane Dembélé as wide creators.",
]

NO_CREDENTIALS = "Could not resolve authentication method"
CREDENTIALS_HINT = "Run `ant auth login`, or set ANTHROPIC_API_KEY in your environment or local .env."

TOOL_LIMIT_NOTICE = (f"You have used all {MAX_TOOL_CALLS} tool calls. Write the memo now from the results you "
                     "already have, and say in the caveats what you could not check.")


def system_prompt():
    definitions = "\n".join(f"- {metric}: {text}" for metric, text in glossary().items())
    return f"""You are a data analyst at a professional football club. Scouts ask you questions, and you \
answer with a short scouting memo built from the club's database: StatsBomb's open data for the 2015/16 \
season of the Premier League, La Liga, Serie A and Ligue 1. Players with at least {MIN_MINUTES} minutes for \
one club have 17 metrics, per 90 minutes unless marked %, each with a percentile against everyone in their \
position group across the four leagues.

Rules:
- Every number in the memo must come from a tool result in this conversation, copied as the tool gave it \
or rounded. Never compute new numbers: no differences, ratios, averages, sums or ranks you worked out \
yourself. The question's own numbers and the definitions below may also be quoted. An automatic check \
traces every number in the memo and rejects the memo if any is missing from the tool results.
- Never invent players or statistics. Write each player's name, team and league exactly as the tools do.
- The data has no age, contract, fee, wage, injury or market-value information. If the question asks for \
any of these, say so and answer the part the data can answer.
- Percentiles are only comparable within one position group. If the players are in different groups, say \
so and compare their per-90 values instead.
- If a name is ambiguous or not found, the tools list candidates. Use the question's context (a club, a \
league) to call again with `team`; if that does not settle it, list the candidates in the memo and ask the \
scout which one they mean. Never pick one yourself.
- You can make at most {MAX_TOOL_CALLS} tool calls. Thresholds you choose yourself (for example, a \
player's own value as a filter) are echoed back in the tool result, so you may quote them.
- Refer to players by name, or as "they".

Write the memo in markdown with exactly these sections:

## Question
The question restated in one sentence.

## Assumptions
Bullets: how you turned the scout's words into metrics and filters, the thresholds you chose, the position \
group, leagues and minimum minutes.

## Shortlist
A markdown table: | Player | Team | League | Minutes | then 3 or 4 metric columns that matter for the \
question, each headed by the metric's name from the list below (for example ball_recoveries_p90), and a \
Similarity column only when similarity was asked. Each metric cell is "value (percentile)", for example \
"7.94 (98.3)"; if a tool gave you only the percentile, write just "(98.3)". For a finishing_skill \
shortlist, head the columns with its field names instead (for example goals, above_per100_mean, \
p_better_pct), one plain value per cell, and copy its team and minutes as they are. Every number in a row \
must be that player's own, from a tool result about that player. Add a column only if you have its value \
for every player in the table: no blank cells and no words such as "n/a" or "not asked" in place of a value \
(the check rejects them). Values only some players have, such as similarity scores, go in Players instead. \
Leave the table out if there is no \
shortlist (for example, when you must ask which player the scout means, or when the answer is about teams).

## Players
One short paragraph per shortlisted player, starting with the name in bold (**Name**): two plain-English \
sentences a scout can use. Numbers in a paragraph must be that player's, or belong to another player \
named in the same paragraph.

## Caveats
Bullets. Always: one season (2015/16) of data; no age, contract or fee data. Add any caveat a tool gave \
you (different position groups, few minutes, a close-spelling name match).

## Metric definitions
One bullet per metric used in the memo: its name and its definition, copied from the list below.

Metric definitions:
{definitions}"""


# ---------- one request ----------

def request_settings(system, tool_definitions, messages, tool_choice=None):
    """Everything sent to the Messages API, apart from the client."""
    settings = {
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "system": system,
        "tools": tool_definitions,
        "messages": messages,
        "output_config": {"effort": EFFORT},
        # Automatic prompt caching: the cache breakpoint follows the end of the
        # conversation, so each request reads everything the previous one sent.
        "cache_control": {"type": "ephemeral"},
        # Server-side fallback: if the model declines for a policy reason the API
        # retries on the default fallback model (Sonnet 5) inside the same call.
        "betas": [FALLBACK_BETA],
        "fallbacks": "default",
    }
    if tool_choice:
        settings["tool_choice"] = tool_choice
    return settings


def request_cost(usage, requested_model):
    """The request's price in USD, or None if a model's price is unknown.
    usage.iterations, when present, lists every attempt (a fallback is a
    second attempt, priced at its own model's rates); top-level usage only
    covers the attempt that produced the reply."""
    total = 0.0
    for attempt in getattr(usage, "iterations", None) or [usage]:
        prices = PRICES.get(getattr(attempt, "model", None) or requested_model)
        if prices is None:
            return None
        counts = (attempt.input_tokens, attempt.output_tokens,
                  attempt.cache_creation_input_tokens or 0, attempt.cache_read_input_tokens or 0)
        total += sum(n * price for n, price in zip(counts, prices)) / 1_000_000
    return total


def log_request(log, response, seconds):
    usage = response.usage
    fell_back = any(getattr(a, "type", "") == "fallback_message" for a in (usage.iterations or []))
    log["requests"].append({
        "model_requested": MODEL,
        "model_served": response.model,
        "fallback": fell_back,
        "stop_reason": response.stop_reason,
        "stop_details": response.stop_details.model_dump(mode="json") if response.stop_details else None,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cache_write_tokens": usage.cache_creation_input_tokens or 0,
        "cache_read_tokens": usage.cache_read_input_tokens or 0,
        "cost_usd": request_cost(usage, MODEL),
        "seconds": round(seconds, 2),
    })


def send(client, conversation, log, tool_choice=None):
    """One request. Returns the reply, or None if the API call failed (logged)."""
    started = time.monotonic()
    try:
        response = client.beta.messages.create(**request_settings(
            conversation["system"], conversation["tools"], conversation["messages"], tool_choice))
    except anthropic.APIError as e:
        error = f"{type(e).__name__}: {e}"
    except TypeError as e:
        # With no credentials at all, the SDK raises a plain TypeError before
        # sending anything. Any other TypeError is a bug, so it is raised.
        if NO_CREDENTIALS not in str(e):
            raise
        error = f"No credentials. {CREDENTIALS_HINT}"
    else:
        log_request(log, response, time.monotonic() - started)
        return response
    log["requests"].append({"error": error, "seconds": round(time.monotonic() - started, 2)})
    return None


# ---------- the loop ----------

def calls_used(log):
    return len(log["tool_calls"])


def tell(progress, message):
    """Report a step to whoever is watching (the app's status box, the CLI)."""
    if progress:
        progress(message)


def brief(tool_input, limit=100):
    text = json.dumps(tool_input, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"


def run_tool_calls(response, log, progress=None):
    """Run every tool call in a reply, in order, and return one tool_result
    block for each. Calls past the limit are answered with an error, not run:
    the API needs a result for every tool_use block it sent."""
    results = []
    for block in response.content:
        if block.type != "tool_use":
            continue
        if calls_used(log) < MAX_TOOL_CALLS:
            tell(progress, f"Tool call {calls_used(log) + 1}: {block.name} {brief(block.input)}")
        if calls_used(log) >= MAX_TOOL_CALLS:
            text, is_error = json.dumps({"error": f"not run: the limit of {MAX_TOOL_CALLS} tool calls is reached"}), True
            log["skipped_calls"].append({"name": block.name, "input": block.input})
        else:
            started = time.monotonic()
            text, is_error = tools.run_tool(block.name, block.input)
            log["tool_calls"].append({"request": len(log["requests"]), "name": block.name, "input": block.input,
                                      "result": json.loads(text), "is_error": is_error,
                                      "seconds": round(time.monotonic() - started, 3)})
        results.append({"type": "tool_result", "tool_use_id": block.id, "content": text, "is_error": is_error})
    return results


def reply_text(response):
    """The reply's text blocks, read by type: a reply can start with thinking blocks."""
    return "\n".join(block.text for block in response.content if block.type == "text").strip()


def converse(client, conversation, log, progress=None):
    """Run the loop until the model answers or something stops it.
    Returns (memo text, status): status is the stop reason ("end_turn" when
    all went well), "api_error" or "request_limit"."""
    messages = conversation["messages"]
    while True:
        if len(log["requests"]) >= MAX_REQUESTS:
            return "The run was stopped: too many requests.", "request_limit"
        out_of_calls = calls_used(log) >= MAX_TOOL_CALLS
        tell(progress, f"Request {len(log['requests']) + 1} to {MODEL}")
        response = send(client, conversation, log, tool_choice={"type": "none"} if out_of_calls else None)
        if response is None:
            return f"The request to the Claude API failed: {log['requests'][-1]['error']}", "api_error"
        if response.stop_reason == "refusal":
            category = response.stop_details.category if response.stop_details else None
            return f"The model declined to answer (category: {category}).", "refusal"
        messages.append({"role": "assistant", "content": response.content})   # unchanged, as the API requires
        if response.stop_reason == "tool_use":
            results = run_tool_calls(response, log, progress)
            if calls_used(log) >= MAX_TOOL_CALLS and not out_of_calls:
                # The notice is a text block after the results, in the same user
                # turn, not inside a result (where it would read as tool output).
                # A mid-conversation system message would be the cleaner channel,
                # but Sonnet 5, the model the server-side fallback uses, rejects
                # it, and a request with fallbacks must be valid for that model too.
                results.append({"type": "text", "text": TOOL_LIMIT_NOTICE})
            messages.append({"role": "user", "content": results})
            continue
        text = reply_text(response)
        if response.stop_reason == "max_tokens":
            return text + "\n\n[The memo was cut off: the reply reached the max_tokens limit.]", "max_tokens"
        return text, response.stop_reason


def successful_results(log):
    return [call["result"] for call in log["tool_calls"] if not call["is_error"]]


def repair_request(report, log):
    left = MAX_TOOL_CALLS - calls_used(log)
    problems = "\n".join(f"- {p['check']} ({p['where']}): {p['detail']}" for p in report["problems"])
    calls = (f"You may make up to {left} more tool calls if you need data." if left > 0
             else "You have no tool calls left.")
    return ("The automatic grounding check rejected the memo:\n" + problems +
            "\n\nRewrite the whole memo in the same format, so that every number comes from a tool result "
            "(or the question, or the metric definitions) and belongs to the player it is written next to. "
            "Remove a number rather than guess it. " + calls)


def new_log(question):
    return {"question": question, "started": datetime.now().isoformat(timespec="seconds"),
            "settings": {"model": MODEL, "max_tokens": MAX_TOKENS, "effort": EFFORT, "betas": [FALLBACK_BETA],
                         "fallbacks": "default", "prompt_caching": "automatic", "max_tool_calls": MAX_TOOL_CALLS},
            "requests": [], "tool_calls": [], "skipped_calls": [], "drafts": []}


def save_log(log, runs_dir):
    """Write the run log, through the redactor like every tool result."""
    runs_dir.mkdir(parents=True, exist_ok=True)
    path = runs_dir / f"{datetime.now():%Y%m%d-%H%M%S-%f}.json"
    path.write_text(safety.redact(json.dumps(log, ensure_ascii=False, indent=2)), encoding="utf-8")
    return path


def run_cost(log):
    costs = [r.get("cost_usd") for r in log["requests"] if "error" not in r]
    return None if None in costs else round(sum(costs), 4)


def ask(question, client=None, runs_dir=RUNS_DIR, progress=None):
    """Answer one scout's question. Returns a dict with the memo (grounding
    line included), its status, the grounding report, the cost and the log path.
    progress, if given, is called with a short message at every step."""
    client = client or make_client()
    log = new_log(question)
    conversation = {"system": system_prompt(), "tools": tools.tool_schemas(),
                    "messages": [{"role": "user", "content": question}]}
    memo, status = converse(client, conversation, log, progress)
    report = None
    if status == "end_turn":
        tell(progress, "Checking every number in the memo")
        report = grounding.check(memo, successful_results(log), question, glossary())
        if not report["passed"]:
            tell(progress, f"The check found {len(report['problems'])} problem(s): one repair round")
            log["drafts"].append({"memo": memo, "grounding": report})
            conversation["messages"].append({"role": "user", "content": repair_request(report, log)})
            memo, status = converse(client, conversation, log, progress)
            report = grounding.check(memo, successful_results(log), question, glossary()) if status == "end_turn" else None
    footer = grounding.summary(report) if report else f"Grounding check not run: the run ended with status {status!r}."
    if log["drafts"]:   # show both reports: the repair is part of the answer's history
        footer += "\n\nBefore the repair round, the first draft got:\n" + grounding.summary(log["drafts"][0]["grounding"])
    memo = safety.redact(memo)
    log.update({"status": status, "memo": memo, "grounding": report, "cost_usd": run_cost(log),
                "finished": datetime.now().isoformat(timespec="seconds")})
    path = save_log(log, runs_dir)
    return {"memo": f"{memo}\n\n---\n{footer}", "status": status, "grounding": report,
            "cost_usd": log["cost_usd"], "log_path": path}


def make_client():
    # An empty ANTHROPIC_API_KEY (as in a copied .env.example) would hide an
    # `ant auth login` profile from the SDK, so an empty one is removed.
    if not os.environ.get("ANTHROPIC_API_KEY"):
        os.environ.pop("ANTHROPIC_API_KEY", None)
    return anthropic.Anthropic()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("question", nargs="?", help="the scout's question")
    parser.add_argument("--example", type=int, choices=[1, 2, 3], help="run one of the three example questions")
    args = parser.parse_args()
    if not args.question and not args.example:
        parser.error("give a question or --example N")
    # Steps go to stderr, so stdout holds only the memo and its last line.
    result = ask(args.question or EXAMPLES[args.example - 1], progress=lambda m: print(f"... {m}", file=sys.stderr))
    print(result["memo"])
    cost = "unknown" if result["cost_usd"] is None else f"${result['cost_usd']:.4f}"
    print(f"\nstatus: {result['status']}   cost: {cost}   log: {result['log_path']}")


if __name__ == "__main__":
    main()
