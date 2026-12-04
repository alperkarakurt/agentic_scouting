"""The scouting assistant's one page.

    streamlit run app.py        (from the repo root, with the venv active)

Type a question, or pick an example, and press Ask. While the agent works, a
status box lists each request and tool call as it happens. Then the page
shows the memo, the grounding check, a radar chart for each shortlisted
player, and "How I got this": every tool call with its input and result.

Asking costs API money. Past runs (the logs in runs/) open from the sidebar
for free, or by link: http://localhost:8501/?run=<log file name>.
"""

import json
import re
from pathlib import Path

import streamlit as st

from src import agent, config, grounding, tools

MAX_RADARS = 6


# ---------- run logs ----------

def past_runs():
    """Run log file names, newest first (the names start with the time)."""
    return sorted((p.name for p in config.RUNS_DIR.glob("*.json")), reverse=True)


def read_log(name):
    return json.loads((config.RUNS_DIR / name).read_text(encoding="utf-8"))


def describe(name):
    """A run's label in the sidebar: when, and the start of the question."""
    log = read_log(name)
    return f"{log['started'][:16].replace('T', ' ')}  {log['question'][:50]}"


def money(value):
    return "unknown" if value is None else f"${value:.4f}"


# ---------- asking ----------

def use_example(question):
    st.session_state.question = question


def open_past_run():
    st.session_state.shown = st.session_state.past_run


def ask(question):
    """Run the agent, listing each step as it happens. Returns the log's file name."""
    with st.status("Working on it…", expanded=True) as status:
        result = agent.ask(question, runs_dir=config.RUNS_DIR, progress=status.write)
        done = result["status"] == "end_turn"
        status.update(label="Done" if done else f"Stopped: {result['status']}",
                      state="complete" if done else "error", expanded=False)
    return Path(result["log_path"]).name


# ---------- showing one run ----------

def show_grounding(log):
    report = log["grounding"]
    if report is None:
        st.warning(f"Grounding check not run: the run ended with status {log['status']!r}.")
    elif report["passed"]:
        st.success(grounding.summary(report))
    else:
        st.error(grounding.summary(report))
    for draft in log["drafts"]:
        st.info("Before the repair round, the first draft got:\n\n" + grounding.summary(draft["grounding"]))


def show_radars(memo):
    """A radar chart for each shortlisted player (the first few), drawn by the
    same tool the agent has. A row naming two clubs uses the first."""
    rows = grounding.shortlist_rows(memo)[:MAX_RADARS]
    if not rows:
        return
    st.subheader("Radar charts")
    columns = st.columns(3)
    for i, row in enumerate(rows):
        arguments = {"name": row["player"]}
        team = row.get("team", "").split("/")[0].strip()
        if team:
            arguments["team"] = team
        text, is_error = tools.run_tool("radar_chart", arguments)
        result = json.loads(text)
        with columns[i % 3]:
            if is_error or "path" not in result:
                st.caption(f"No chart for {row['player']}: {result.get('message') or result.get('error')}")
            else:
                st.image(str(config.ROOT / result["path"]), caption=f"{row['player']}, {team}")


def show_tool_calls(log):
    calls = log["tool_calls"]
    with st.expander(f"How I got this: {len(calls)} tool call(s) in {len(log['requests'])} request(s)"):
        for i, call in enumerate(calls, start=1):
            error = " (error result)" if call["is_error"] else ""
            st.markdown(f"**{i}. `{call['name']}`**{error}, {call['seconds']} s")
            st.code(json.dumps(call["input"], ensure_ascii=False, indent=2), language="json")
            st.json(call["result"], expanded=False)
        for skipped in log["skipped_calls"]:
            st.markdown(f"Not run, the tool-call limit was reached: `{skipped['name']}`")


def smaller_headings(memo):
    """The memo's "## Shortlist" headings, two levels smaller, so they sit
    under the page's own title instead of competing with it."""
    return re.sub(r"^(#{1,4}) ", lambda m: "#" * min(len(m.group(1)) + 2, 6) + " ", memo, flags=re.MULTILINE)


def show_run(name):
    log = read_log(name)
    st.markdown(f"**Question:** {log['question']}")
    if log["status"] in ("end_turn", "max_tokens"):
        st.markdown(smaller_headings(log["memo"]))
    else:
        st.warning(log["memo"])
    show_grounding(log)
    show_radars(log["memo"])
    show_tool_calls(log)
    served = sorted({r["model_served"] for r in log["requests"] if "model_served" in r}) or ["none"]
    st.caption(f"Model: {', '.join(served)} · status: {log['status']} · cost: {money(log['cost_usd'])} · "
               f"log: runs/{name}")


# ---------- the page ----------

def sidebar():
    runs = past_runs()
    st.sidebar.header("Past runs")
    if not runs:
        st.sidebar.caption("None yet. Each question you ask is saved here.")
        return
    st.sidebar.selectbox("Open a past run (free)", runs, index=None, key="past_run", format_func=describe,
                         on_change=open_past_run, placeholder="Choose a run")


def main():
    st.set_page_config(page_title="Scouting assistant", layout="wide")
    st.title("Scouting assistant")
    st.write("Ask about players in the 2015/16 Premier League, La Liga, Serie A and Ligue 1 (StatsBomb open data). "
             "The answer is a short scouting memo, and every number in it is checked against the database "
             "results the agent actually got.")
    linked = st.query_params.get("run")
    if "shown" not in st.session_state and linked in past_runs():
        st.session_state.shown = linked   # only names of existing logs, never a path
    sidebar()

    columns = st.columns(len(agent.EXAMPLES))
    for i, (column, example) in enumerate(zip(columns, agent.EXAMPLES), start=1):
        column.button(f"Example {i}", help=example, on_click=use_example, args=(example,), width="stretch")
    question = st.text_area("Your question", key="question", height=90,
                            placeholder="Find me central midfielders who win the ball back often…")
    if st.button("Ask", type="primary", disabled=not question.strip()):
        st.session_state.shown = ask(question.strip())
    st.caption("Each question costs API money; the cost is shown under the answer and saved in its run log.")

    if st.session_state.get("shown"):
        st.divider()
        show_run(st.session_state.shown)


main()
