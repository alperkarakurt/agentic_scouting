"""Tests for the agent loop, run offline: a fake client returns scripted
replies (real SDK message objects) and records every request. No test
calls the Claude API."""

import json

import anthropic
import httpx2
import pytest
from anthropic.types.beta import BetaMessage

from src import agent
from src.metrics import glossary

KANTE = {"name": "N'Golo Kanté"}


class FakeClient:
    """Stands in for anthropic.Anthropic(): client.beta.messages.create()
    returns the next scripted reply (or raises it) and records the request."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []
        self.beta = self
        self.messages = self

    def create(self, **request):
        # Copy the message list: the agent keeps appending to the same list.
        self.requests.append({**request, "messages": list(request["messages"])})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def message(*content, stop="end_turn", usage=None, stop_details=None, model="claude-sonnet-5-5"):
    return BetaMessage.model_validate({
        "id": "msg_test", "type": "message", "role": "assistant", "model": model,
        "content": list(content), "stop_reason": stop, "stop_sequence": None, "stop_details": stop_details,
        "usage": usage or {"input_tokens": 1000, "output_tokens": 100,
                           "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
    })


def text(t):
    return {"type": "text", "text": t}


def thinking():
    return {"type": "thinking", "thinking": "", "signature": "signature-from-the-api"}


def call(tool, tool_id, /, **tool_input):
    """A tool_use block. Positional-only, so a tool argument may be called name."""
    return {"type": "tool_use", "id": tool_id, "name": tool, "input": tool_input}


def memo(recoveries="7.49"):
    """A memo built only from player_profile("N'Golo Kanté")'s real numbers."""
    return f"""## Question
How often did N'Golo Kanté win the ball back?

## Assumptions
- Winning the ball back means ball_recoveries_p90.

## Shortlist
| Player | Team | League | Minutes | ball_recoveries_p90 |
|---|---|---|---|---|
| N'Golo Kanté | Leicester City | Premier League | 3,242 | {recoveries} (97.6) |

## Players
**N'Golo Kanté** recovered the ball {recoveries} times per 90, at the 97.6th percentile of central midfielders.

## Caveats
- One season (2015/16); no age, contract or fee data.

## Metric definitions
- ball_recoveries_p90: {glossary()["ball_recoveries_p90"]}
"""


def ask(client, tmp_path):
    return agent.ask("How often did Kanté win the ball back?", client=client, runs_dir=tmp_path)


def logged(result):
    return json.loads(result["log_path"].read_text(encoding="utf-8"))


# ---------- the happy path ----------

def test_a_run_with_one_tool_call(db, tmp_path):
    client = FakeClient(message(thinking(), call("player_profile", "t1", **KANTE), stop="tool_use"),
                        message(text(memo())))
    result = ask(client, tmp_path)
    assert result["status"] == "end_turn"
    assert result["grounding"]["passed"], result["grounding"]["problems"]
    assert result["memo"].endswith(agent.grounding.summary(result["grounding"]))
    log = logged(result)
    assert [c["name"] for c in log["tool_calls"]] == ["player_profile"]
    assert log["tool_calls"][0]["result"]["player"]["minutes"] == 3242
    assert len(log["requests"]) == 2 and log["memo"] in result["memo"]
    assert result["cost_usd"] == pytest.approx(2 * (1000 * 2.00 + 100 * 10.00) / 1e6)


def test_every_request_has_the_planned_settings(db, tmp_path):
    client = FakeClient(message(call("player_profile", "t1", **KANTE), stop="tool_use"), message(text(memo())))
    ask(client, tmp_path)
    first = client.requests[0]
    assert first["model"] == "claude-sonnet-5-5" and first["max_tokens"] == 16_000
    assert first["output_config"] == {"effort": "medium"}
    assert first["cache_control"] == {"type": "ephemeral"}
    assert first["betas"] == ["server-side-fallback-2026-07-01"] and first["fallbacks"] == "default"
    assert "tool_choice" not in first and "thinking" not in first   # adaptive thinking, the model's default
    assert {t["name"] for t in first["tools"]} >= {"search_players", "player_profile", "run_sql"}
    assert "## Shortlist" in first["system"] and "ball_recoveries_p90:" in first["system"]
    # The system prompt and tools are byte-identical on every request (prompt cache, thinking blocks).
    assert all(r["system"] == first["system"] and r["tools"] == first["tools"] for r in client.requests)


def test_the_reply_goes_back_unchanged_thinking_included(db, tmp_path):
    first_reply = message(thinking(), text("Looking up Kanté."), call("player_profile", "t1", **KANTE), stop="tool_use")
    client = FakeClient(first_reply, message(text(memo())))
    ask(client, tmp_path)
    assistant_turn = client.requests[1]["messages"][1]
    assert assistant_turn["role"] == "assistant"
    assert assistant_turn["content"] is first_reply.content   # the very same blocks, not a copy


def test_parallel_calls_are_answered_in_one_message(db, tmp_path):
    client = FakeClient(message(call("player_profile", "t1", **KANTE), call("player_profile", "t2", name="Biglia"),
                                stop="tool_use"),
                        message(text(memo())))
    ask(client, tmp_path)
    results = client.requests[1]["messages"][-1]
    assert results["role"] == "user"
    assert [(b["type"], b["tool_use_id"]) for b in results["content"]] == [("tool_result", "t1"), ("tool_result", "t2")]


def test_a_failing_tool_call_comes_back_as_an_error_result(db, tmp_path):
    bad_call = call("search_players", "t1", position_group="CM",
                    filters=[{"metric": "tackles_p90", "op": ">", "value": 1}])
    client = FakeClient(message(bad_call, stop="tool_use"),
                        message(call("player_profile", "t2", **KANTE), stop="tool_use"),
                        message(text(memo())))
    result = ask(client, tmp_path)
    error = client.requests[1]["messages"][-1]["content"][0]
    assert error["is_error"] is True and "unknown metric" in error["content"]
    assert result["status"] == "end_turn" and result["grounding"]["passed"]


# ---------- limits ----------

def test_the_tool_call_limit(db, tmp_path):
    def three_calls(r):   # the first reply looks Kanté up, so the memo's numbers can be traced
        first = call("player_profile", "r0", **KANTE) if r == 0 else call("run_sql", f"r{r}a", query="SELECT 1")
        return [first] + [call("run_sql", f"r{r}{x}", query="SELECT 1") for x in "bc"]
    replies = [message(*three_calls(r), stop="tool_use") for r in range(4)]
    client = FakeClient(*replies, message(call("player_profile", "late", **KANTE), stop="tool_use"),
                        message(text(memo())))
    # 4 replies x 3 calls = 12 asked for: 10 run, the last 2 answered "not run".
    # The 5th reply asks for one more call although tool_choice was "none";
    # it gets an error too, and the loop carries on to the memo.
    result = ask(client, tmp_path)
    log = logged(result)
    assert len(log["tool_calls"]) == 10 and len(log["skipped_calls"]) == 3
    assert all("tool_choice" not in r for r in client.requests[:4])
    assert client.requests[4]["tool_choice"] == {"type": "none"}
    last_turn = client.requests[4]["messages"][-1]["content"]
    assert last_turn[-1] == {"type": "text", "text": agent.TOOL_LIMIT_NOTICE}   # after the results
    skipped = last_turn[-2]
    assert skipped["is_error"] and "not run" in skipped["content"]
    assert result["status"] == "end_turn" and result["grounding"]["passed"]


def test_a_loop_that_never_ends_is_stopped(db, tmp_path):
    replies = [message(call("run_sql", f"t{i}", query="SELECT 1"), stop="tool_use") for i in range(agent.MAX_REQUESTS)]
    result = ask(FakeClient(*replies), tmp_path)
    assert result["status"] == "request_limit"
    assert len(logged(result)["requests"]) == agent.MAX_REQUESTS


# ---------- stops that are not a memo ----------

def test_max_tokens_ends_the_run_without_crashing(db, tmp_path):
    result = ask(FakeClient(message(text("## Question\nHow often"), stop="max_tokens")), tmp_path)
    assert result["status"] == "max_tokens" and result["grounding"] is None
    assert "cut off" in result["memo"] and "Grounding check not run" in result["memo"]
    assert logged(result)["requests"][0]["stop_reason"] == "max_tokens"


def test_a_refusal_is_logged_with_its_category(db, tmp_path):
    refusal = message(stop="refusal", stop_details={"type": "refusal", "category": "cyber", "explanation": None})
    result = ask(FakeClient(refusal), tmp_path)
    assert result["status"] == "refusal" and "category: cyber" in result["memo"]
    assert logged(result)["requests"][0]["stop_details"]["category"] == "cyber"


def test_an_api_error_is_logged_not_raised(db, tmp_path):
    error = anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    result = ask(FakeClient(error), tmp_path)
    assert result["status"] == "api_error"
    assert "APIConnectionError" in logged(result)["requests"][0]["error"]


# ---------- grounding and the repair round ----------

def test_a_failed_check_gets_one_repair_round(db, tmp_path):
    client = FakeClient(message(call("player_profile", "t1", **KANTE), stop="tool_use"),
                        message(text(memo(recoveries="7.94"))),   # Biglia's number, not Kanté's
                        message(text(memo())))
    result = ask(client, tmp_path)
    repair = client.requests[2]["messages"][-1]
    assert repair["role"] == "user" and "grounding check rejected the memo" in repair["content"]
    assert "7.94" in repair["content"] and "9 more tool calls" in repair["content"]
    assert result["grounding"]["passed"] and "repair round" in result["memo"]
    log = logged(result)
    assert len(log["drafts"]) == 1 and not log["drafts"][0]["grounding"]["passed"]


def test_a_memo_that_fails_twice_is_shown_with_the_failure(db, tmp_path):
    bad = message(text(memo(recoveries="7.94")))
    client = FakeClient(message(call("player_profile", "t1", **KANTE), stop="tool_use"), bad, bad)
    result = ask(client, tmp_path)
    assert result["status"] == "end_turn" and not result["grounding"]["passed"]
    assert "Grounding check FAILED" in result["memo"]
    assert len(client.requests) == 3   # one repair round, not more


# ---------- logging and cost ----------

def test_the_log_and_the_memo_are_redacted(db, tmp_path, monkeypatch):
    """Pretend Kanté's main position is a secret value: it is in the
    player_profile result, so it would reach the log if nothing scrubbed it.
    The memo repeats it twice, so the grounding check rejects both drafts."""
    monkeypatch.setenv("PRETEND_SECRET_TOKEN", "Left Defensive Midfield")
    leaky = message(text(memo() + "\nKanté played as a Left Defensive Midfield.\n"))
    client = FakeClient(message(call("player_profile", "t1", **KANTE), stop="tool_use"), leaky, leaky)
    result = ask(client, tmp_path)
    assert "Left Defensive Midfield" not in result["log_path"].read_text(encoding="utf-8")
    assert "Left Defensive Midfield" not in result["memo"] and "[REDACTED]" in result["memo"]
    assert [p["check"] for p in result["grounding"]["problems"]] == ["secret in the memo"]


def usage(input_tokens, output_tokens, write=0, read=0, **extra):
    return BetaMessage.model_validate({
        "id": "m", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5", "content": [],
        "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                  "cache_creation_input_tokens": write, "cache_read_input_tokens": read, **extra}}).usage


def test_cost_of_a_request():
    # 1M of each kind of token at Sonnet 5.5's prices: 2 + 10 + 2.50 + 0.10.
    assert agent.request_cost(usage(10**6, 10**6, 10**6, 10**6), "claude-sonnet-5-5") == pytest.approx(14.60)
    assert agent.request_cost(usage(1, 1), "claude-unknown") is None


def test_cost_of_a_fallback_counts_both_attempts():
    attempts = [{"type": "message", "input_tokens": 10**6, "output_tokens": 0,
                 "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
                {"type": "fallback_message", "model": "claude-sonnet-5", "input_tokens": 0, "output_tokens": 0,
                 "cache_creation_input_tokens": 0, "cache_read_input_tokens": 10**6}]
    # 1M input at Sonnet 5.5 ($2) + 1M cache reads at Sonnet 5 ($0.20).
    assert agent.request_cost(usage(0, 0, iterations=attempts), "claude-sonnet-5-5") == pytest.approx(2.20)
