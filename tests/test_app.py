"""Tests for the Streamlit page, run headless with Streamlit's AppTest and
the fake client. No API calls."""

import json

import pytest
from streamlit.testing.v1 import AppTest

from src import agent, config
from tests.fakes import KANTE, FakeClient, call, memo, message, text

APP = str(config.ROOT / "app.py")


@pytest.fixture
def runs(tmp_path, monkeypatch, db):
    """An empty runs folder for the page, and a fake client for any question."""
    monkeypatch.setattr(config, "RUNS_DIR", tmp_path)
    client = FakeClient(message(call("player_profile", "t1", **KANTE), stop="tool_use"), message(text(memo())))
    monkeypatch.setattr(agent, "make_client", lambda: client)
    return tmp_path


def page():
    return AppTest.from_file(APP, default_timeout=60)


def button(at, label):
    return next(b for b in at.button if b.label == label)


def test_the_empty_page(runs):
    at = page().run()
    assert not at.exception
    assert at.title[0].value == "Scouting assistant"
    assert [b.label for b in at.button] == ["Example 1", "Example 2", "Example 3", "Ask"]
    assert button(at, "Ask").disabled   # nothing to ask yet


def test_an_example_button_fills_the_question(runs):
    at = page().run()
    button(at, "Example 2").click().run()
    assert at.text_area(key="question").value == agent.EXAMPLES[1]


def test_asking_shows_the_memo_the_check_and_the_tool_calls(runs):
    at = page().run()
    at.text_area(key="question").input("Tell me about Kante").run()
    button(at, "Ask").click().run()
    assert not at.exception
    assert any("N'Golo Kanté** recovered the ball 7.49 times" in m.value for m in at.markdown)
    assert at.success[0].value.startswith("Grounding check: all")
    assert at.expander[-1].label == "How I got this: 1 tool call(s) in 2 request(s)"
    saved = list(runs.glob("*.json"))
    assert len(saved) == 1 and json.loads(saved[0].read_text(encoding="utf-8"))["status"] == "end_turn"


def test_a_past_run_opens_from_the_sidebar_and_by_link(runs):
    agent.ask("Tell me about Kante", client=agent.make_client(), runs_dir=runs)
    name = next(runs.glob("*.json")).name
    at = page().run()
    at.sidebar.selectbox(key="past_run").select(name).run()
    assert at.success[0].value.startswith("Grounding check: all")

    linked = page()
    linked.query_params["run"] = name
    linked.run()
    assert linked.success[0].value.startswith("Grounding check: all")

    outside = page()
    outside.query_params["run"] = "../.env"   # only names of existing logs open
    outside.run()
    assert not outside.success and not outside.exception
