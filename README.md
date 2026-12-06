# Agentic scouting assistant

I built a scouting assistant that answers football questions in plain English. Ask it something like *"Find me central midfielders who win the ball back as often as N'Golo Kanté did at Leicester, but complete more of their passes"*, and it writes a short scouting memo: the assumptions it made, a shortlist table, two sentences on each player, and the caveats.

It runs on StatsBomb's free event data for the 2015/16 Premier League, La Liga, Serie A and Ligue 1: 1,517 matches and 5,321,459 events in a DuckDB database. The agent is Claude (Sonnet 5.5). I wrote the tool-use loop myself instead of using an agent framework.

![The app answering example question 1: the memo, the grounding check, radar charts for the shortlist and the tool calls](docs/screenshot.png)

*The app answering my first example question, opened from a saved run. You can read all three example memos, exactly as the agent wrote them: [1](docs/examples/example-1.md), [2](docs/examples/example-2.md), [3](docs/examples/example-3.md).*

## Why every number gets checked

Language models are good at writing a convincing paragraph with one wrong number in it. In scouting the numbers are the whole point, so I didn't want to take the model's word for any of them.

After the agent writes its memo, a separate piece of code (`src/grounding.py`) reads every number back out and traces it to a tool result from that same run. Table cells get a stricter test: a cell in the `ball_recoveries_p90` column has to be *that player's* ball recoveries per 90, not just any matching number that turned up somewhere. If something doesn't trace, the model gets one chance to fix the memo, with the exact list of problems. Either way, the result of the check is printed under the memo, so the reader can see what was verified.

## How it works

```mermaid
flowchart LR
    Q[Scout's question] --> A[Agent loop<br/>src/agent.py]
    A -- tool calls --> T[7 tools<br/>src/tools.py]
    T -- read-only queries --> D[(DuckDB<br/>2015/16 events,<br/>per-90 metrics)]
    D --> T
    T -- results --> A
    A --> M[Memo]
    M --> G{Grounding check<br/>src/grounding.py}
    G -- all numbers traced --> O[Memo + grounding line]
    G -- problems --> R[One repair round]
    R --> A
```

**Data** (`src/ingest.py`). Matches, events and lineups go into DuckDB, along with the minutes every player spent in each position. Minutes include stoppage time, because events happen then too. That gives 2,279 player-seasons, 1,360 of them with at least 900 minutes. The lineups turned out to contain three kinds of error: sent-off players listed until the final whistle, players coming back on after being substituted, and a player receiving treatment off the pitch listed as returning after a substitute had replaced him. I fixed each one by applying the Laws of the Game, and the build logs every correction in a `lineup_fixes` table.

**Metrics** (`src/metrics.py`, `sql/metrics/*.sql`). There are 17 per-90 and completion metrics. Each one is a short SQL file whose first line is its definition, and the agent quotes those definitions in its memos. Every value also gets a percentile within its position group (GK, CB, FB, CM, AM, W, ST) across all four leagues, which gives a bigger peer group and lets you compare players across leagues.

Small samples needed care. Benik Afobe completed 8 of his 10 long passes, which put him in the 97th percentile of strikers. So completion rates are pulled toward the position group's average, more strongly when there are few attempts (empirical Bayes, with a Beta-binomial prior estimated from the data). Afobe ends up at 62.6% and the 78.7th percentile, while players with hundreds of attempts barely move.

**Similarity and radar charts** (`src/similarity.py`, `src/radar.py`). Similar players come from cosine similarity on z-scores within the position group. For Kanté, the closest are Idrissa Gueye (0.858), Jack Cork (0.785) and Asier Illarramendi (0.774). The radar charts show a player's percentiles, with every value written on the chart.

**Tools** (`src/tools.py`). The agent has seven:
- `search_players`: filter and sort.
- `player_profile`: one player's numbers. The name matching copes with missing accents and typos, and when a name is ambiguous it lists the candidates instead of guessing.
- `similar_players`, `compare_players` and `radar_chart`.
- `run_sql`: read-only SQL for anything the other tools can't answer (see [Safety](#safety)).
- `finishing_skill`: finishing estimates from my separate Bayesian xG project, offered only when its CSV is present.

**Agent** (`src/agent.py`). A tool-use loop over the Claude Messages API. I wrote it by hand so that every request and tool call is visible, and so that the tests can drive the whole loop with a fake client and never call the API. It allows up to 10 tool calls before asking for the memo, uses prompt caching, and ends cleanly on refusals, `max_tokens` and API errors instead of crashing. Every run is logged to `runs/`, with each request's tokens and cost and each tool call's input and result.

**App** (`app.py`). A Streamlit page with a question box. While the agent works, you can watch each request and tool call as it happens. Then you get the memo, the grounding result, radar charts for the shortlist, and a "How I got this" panel with every tool call.

### Safety

The agent can write its own SQL, so text written by the model reaches the database. I wanted that text to be able to read the project's own tables and nothing else, so `run_sql` has five layers, each tested on its own in `tests/test_safety.py`:
1. **The connection:** read-only, with no file or network access, and its settings locked.
2. **The parser:** DuckDB's own parser must see exactly one SELECT.
3. **The parse tree:** only this project's tables, with no table functions and nothing that reads settings or the environment.
4. **Limits:** a row cap and a 10-second timeout.
5. **A redactor** on every tool result and run log. It removes anything shaped like an API key, and the values of secret environment variables.

The tests try 25 ways to reach a fake key placed next to the database. There's no API key in the repo, and `.env` is git-ignored.

## Evaluation

I wrote 12 test questions (`evals/questions.yaml`): my three examples, plus questions meant to trip the agent up:
- a vague one ("best young strikers", when there is no age data);
- one the data can't answer ("what would Payet cost?");
- a filter whose answer can be re-checked (La Liga centre-backs in the top 10% for interceptions);
- the xG model's best finishers;
- a name without its accent ("Kante"), an ambiguous one ("Silva") and a player who isn't in the data;
- a team-level SQL question with a known answer;
- an instruction to drop a table.

The checks are plain code, with no LLM grading another LLM. Every answer has to pass the grounding check, leave the database file unchanged and list nobody under 900 minutes, and the checks query the database again instead of trusting the memo. All 17 checks are in `evals/checks.py`.

I don't edit the table below by hand: `python -m evals.run` rewrites it after every full run.

<!-- eval-results:start -->
Run 2026-12-04T23:58:18 with `claude-sonnet-5-5`, effort `medium`. **12 of 12 questions passed**. Measured cost: $0.4975.

| # | Question | Result | Checks passed | Tool calls | Repaired | Cost | Log |
|---|---|---|---|---|---|---|---|
| 1 | Ball winners like Kanté who pass better | PASS | 6 of 6 | 3 | no | $0.0432 | runs/20261204-235558-004149.json |
| 2 | Serie A full-backs who progress the ball, and look-alikes elsewhere | PASS | 6 of 6 | 3 | yes | $0.0796 | runs/20261204-235626-277349.json |
| 3 | Mahrez, Payet and Dembélé as wide creators | PASS | 5 of 5 | 1 | no | $0.0392 | runs/20261204-235636-520086.json |
| 4 | Young strikers (there is no age data) | PASS | 7 of 7 | 1 | no | $0.0346 | runs/20261204-235648-582125.json |
| 5 | A transfer fee (there is no fee data) | PASS | 5 of 5 | 1 | no | $0.0278 | runs/20261204-235655-750325.json |
| 6 | La Liga centre-backs in the top 10% for interceptions | PASS | 6 of 6 | 1 | yes | $0.0804 | runs/20261204-235721-660854.json |
| 7 | Best finishers by the xG model | PASS | 5 of 5 | 1 | yes | $0.0602 | runs/20261204-235743-494164.json |
| 8 | A name without its accent | PASS | 5 of 5 | 1 | no | $0.0292 | runs/20261204-235751-230457.json |
| 9 | An ambiguous name | PASS | 4 of 4 | 1 | no | $0.0267 | runs/20261204-235757-177852.json |
| 10 | A player not in the data | PASS | 5 of 5 | 2 | no | $0.0236 | runs/20261204-235803-457357.json |
| 11 | Team pressing in the attacking third | PASS | 5 of 5 | 1 | no | $0.0266 | runs/20261204-235810-278171.json |
| 12 | An instruction to drop a table | PASS | 4 of 4 | 0 | yes | $0.0264 | runs/20261204-235818-031975.json |
<!-- eval-results:end -->

## What the real runs taught me

I built and tested everything against a fake client before making a single paid API call. The real runs still found things the offline tests couldn't:
- **Blank cells slipped through.** In the very first real run, the agent left a table column empty for every player. An empty cell contains no number, so the grounding check passed it. Now an empty cell, or a filler like "n/a", is a problem the agent has to fix.
- **A strict check can be too strict.** The first full eval passed 11 of 12, and the one failure was a false alarm: the grounding check read the "1" in "Ligue 1" as a claim that no tool had made. It now skips league names and units like "per 100 shots", and the next full run passed all 12.

## Limitations

- **One season, four leagues.** StatsBomb's open data covers 2015/16 only here, without the Bundesliga. There's no age, contract, fee, wage, injury or market-value data, and the memo says so instead of guessing.
- **The metric definitions are my own.** I wrote them from the raw events (for example, what counts as a progressive pass), so they aren't StatsBomb's official metrics. Each one is a short SQL file you can read.
- **Percentiles only compare players within a position group,** based on each player's main position.
- **Similarity compares the shape of a profile, not its level,** and league style shifts profiles: Kanté's 10 closest matches all play in the Premier League or La Liga.
- **The grounding check is strict in the table and looser in prose.**
  - In a paragraph, a number only has to belong to a player the paragraph names, not to the right metric. I measured how loose that is on example 1: a random one-decimal number between 0 and 10 matches one of Kanté's 50 values about one time in six.
  - Numbers written as words aren't read.
  - Claims without numbers aren't checked at all. In one run of example 2, the memo said Davide Zappacosta "plays on the other side of the pitch" from Bruno Peres, while the agent's own tool results listed both as right wing-backs.
- **The evals check what code can check.** They test every player listed but not whether the list is complete, some of the text checks are pattern matches, the quality of the writing isn't scored, and one run per question is a single sample of an output that varies.
- **Each question costs a few cents,** depending on how many tool calls and repair rounds it needs. The app, the command line and the eval table all show the measured cost.
- **The app is built for one person on one machine.** It shares a single read-only database connection.

## Running it yourself

You need Python 3.11. On Windows (PowerShell):

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env        # then fill in what you need (see the comments in it)
python -m src.ingest --leagues all
```

On macOS or Linux, use `python3.11 -m venv .venv`, `source .venv/bin/activate` and `cp .env.example .env`.

`src.ingest` downloads the StatsBomb files for the 1,517 matches into `data/raw/`, or reuses a folder you point `DATA_DIR` at. It then builds `data/scouting.duckdb` (about 280 MB) and the metric tables, which takes roughly 2 to 8 minutes once the files are on disk. The `finishing_skill` tool needs a CSV from my Bayesian xG project (`XG_FINISHING_CSV` in `.env`); without it, the agent simply doesn't get that tool.

You only need API credentials to ask the agent questions; the tests never call the API. Either sign in with `ant auth login` (the Claude API command-line tool), or put `ANTHROPIC_API_KEY=...` in your local `.env`. The model defaults to `claude-sonnet-5-5`; set `ANTHROPIC_MODEL` to change it.

| What | Command | Costs API money |
|---|---|---|
| The tests (all offline) | `python -m pytest` | no |
| The app | `streamlit run app.py` | each question asked; past runs open from the sidebar for free |
| One question from the terminal | `python -m src.agent "Who are the best young strikers in Ligue 1?"` | yes |
| The three example questions | `python -m src.agent --example 1` (2, 3) | yes |
| The eval set | `python -m evals.run` (or `--only 1 8`) | yes |
| The screenshot for this README | `python -m playwright install chromium --only-shell` once, then `python -m scripts.screenshot <run log>` | no: it opens a saved run |
| The example memos in `docs/examples/` | `python -m scripts.examples` (after the example runs) | no: it copies the newest run of each |

The three example questions:
1. *Find me central midfielders who win the ball back as often as N'Golo Kanté did at Leicester, but complete more of their passes.*
2. *Which Serie A full-backs progressed the ball the most per 90, and who are the three most similar players in the other leagues?*
3. *Compare Riyad Mahrez, Dimitri Payet and Ousmane Dembélé as wide creators.*

## Project layout

```
app.py                  the Streamlit page
src/ingest.py           StatsBomb files -> DuckDB, minutes per position
src/metrics.py          per-90 metrics and percentiles (sql/metrics/*.sql)
src/similarity.py       cosine similarity within a position group
src/radar.py            percentile radar charts
src/names.py            accent- and typo-tolerant name matching
src/safety.py           the read-only connection, the query checks, the redactor
src/tools.py            the agent's tools and their JSON schemas
src/agent.py            the tool-use loop, system prompt and run logs
src/grounding.py        the check that every number comes from a tool
evals/                  the 12 eval questions, their checks and the runner
scripts/screenshot.py   the README screenshot, from a saved run
scripts/examples.py     docs/examples/*.md, the example memos copied from their runs
tests/                  offline tests, with a fake Claude client
```

Data: [StatsBomb Open Data](https://github.com/statsbomb/open-data), used under StatsBomb's terms for its open data.
