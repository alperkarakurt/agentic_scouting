"""A fake Claude API client and message builders, shared by the tests of
the agent (tests/test_agent.py) and of the evals (tests/test_evals.py).
Nothing here calls the API."""

from anthropic.types.beta import BetaMessage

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
