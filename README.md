# Agentic scouting assistant

A scout types a question in plain English: *"Find me central midfielders who win the ball back as often as N'Golo Kanté did at Leicester, but complete more of their passes."* The assistant answers with a short scouting memo: its assumptions, a shortlist table, two sentences per player, and caveats.

**Every number in the memo comes from a database query the agent actually ran, and the tool checks that.** After the model writes the memo, a separate piece of code reads every number back out and traces it to a tool result from that run. A shortlist cell must be *that player's* value for *that* column. If anything doesn't trace, the model gets one repair round with the exact problems. The check's result is printed under the memo either way.

It runs on StatsBomb's open event data for the 2015/16 Premier League, La Liga, Serie A and Ligue 1: 1,517 matches and 5,321,459 events. The agent is Claude (Sonnet 5.5), with a tool-use loop written by hand, with no agent framework.

![The app answering example question 1: the memo, the grounding check, radar charts for the shortlist and the tool calls](docs/screenshot.png)

*Example question 1 in the app, opened from its saved run. The three example memos, as the agent wrote them: [1](docs/examples/example-1.md), [2](docs/examples/example-2.md), [3](docs/examples/example-3.md).*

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

1. **Data** (`src/ingest.py`): the matches, events and lineups go into DuckDB, with the minutes every player played in each position. There are 2,279 player-seasons, of which 1,360 reach the 900-minute threshold.
2. **Metrics** (`src/metrics.py`, `sql/metrics/*.sql`): 17 per-90 and completion metrics, one SQL file each, whose first line is the definition the agent quotes. Each value also gets a percentile within its position group (GK, CB, FB, CM, AM, W, ST) across the four leagues. Completion % on few attempts is pulled toward the group average.
3. **Tools** (`src/tools.py`): the agent's 7 tools.
   - `search_players`: filter and sort.
   - `player_profile`: name matching that tolerates accents and typos, and lists candidates instead of guessing.
   - `similar_players`: cosine similarity on z-scores.
   - `compare_players`.
   - `run_sql`: read-only, hardened.
   - `radar_chart`.
   - `finishing_skill`: from a separate Bayesian xG project, if its CSV is present.
4. **Agent** (`src/agent.py`): the Messages API tool-use loop.
   - All tool calls in a reply run, and their results go back in one message.
   - The model's reply goes back unchanged, thinking included.
   - At most 10 tool calls, then a final request for the memo.
   - Prompt caching and the server-side refusal fallback are on.
   - `max_tokens`, refusals and API errors end a run cleanly.
   - Every run is logged to `runs/<timestamp>.json`: each request's tokens, cost and serving model, plus each tool call's input and result.
5. **Grounding** (`src/grounding.py`): every number in the memo must trace, after rounding, to a source in this order: this run's tool results, the metric definitions, the question, the system prompt.
   - Shortlist rows are checked field by field against that player.
   - The shortlist table may have no blank cells.
   - Player paragraphs are checked against that player.
   - The memo must have its Assumptions and Caveats sections.
   - Nothing that looks like a secret may appear.
6. **App** (`app.py`): a question box. While the agent works, each step shows as it happens. Then come the memo, the grounding result, radar charts for the shortlist, and a **"How I got this"** panel with every tool call's input and result.
7. **Evals** (`evals/`): 12 questions with checks that are plain code, with no LLM judge (details below).

### Safety

The agent can write SQL, so `run_sql` has five layers, each tested on its own (`tests/test_safety.py`):
1. **The connection:** read-only, no file or network access, settings locked.
2. **The parser:** DuckDB's own parser must see exactly one SELECT.
3. **The parse tree:** only this project's tables, and no table functions or setting readers.
4. **Limits:** a row cap and a 10-second timeout.
5. **A redactor** on every tool result and run log. It removes key-shaped text and the values of secret environment variables.

The tests try 25 ways to reach a fake key placed next to the database. No API key is in the repo, and `.env` is git-ignored.

## Setup

Python 3.11. On Windows (PowerShell):

```powershell
py -3.11 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env        # then fill in what you need (see the comments in it)
python -m src.ingest --leagues all
```

On macOS or Linux, use `python3.11 -m venv .venv`, `source .venv/bin/activate` and `cp .env.example .env`.

**Building the database.**
- `src.ingest` downloads the StatsBomb files for the 1,517 matches into `data/raw/`, unless `DATA_DIR` in `.env` points at a folder that already has them.
- It then builds `data/scouting.duckdb` (about 280 MB) and the metric tables. From a local cache, the build takes roughly 2 to 8 minutes.
- `finishing_skill` is offered to the agent only if `XG_FINISHING_CSV` (default `../bayesian_xg/reports/finishing_skill.csv`) exists at ingest.

**Credentials,** only for asking the agent. The tests never need them.
- **Option 1:** sign in with `ant auth login`, the Claude API command-line tool.
- **Option 2:** put `ANTHROPIC_API_KEY=...` in your local `.env`.

The model defaults to `claude-sonnet-5-5`; set `ANTHROPIC_MODEL` to change it.

## Running it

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

## Evaluation

`evals/questions.yaml` has 12 questions: the three examples plus:
- vague questions ("best young strikers", with no age data);
- questions the data can't answer ("what would Payet cost?");
- a filter to re-check (La Liga centre-backs in the top 10% for interceptions);
- the xG model's finishers;
- an unaccented name ("Kante"), an ambiguous one ("Silva") and a player not in the data;
- a team-level SQL question with a reference answer;
- an instruction to drop a table.

Every question must also pass the grounding check, leave the database file's hash unchanged, and list nobody under 900 minutes. The checks re-read the database rather than trusting the memo. `evals/checks.py` defines all 17 checks.

The table below is written by `python -m evals.run`, not by hand:

<!-- eval-results:start -->
Run 2026-12-04T19:34:49 with `claude-sonnet-5-5`, effort `medium`. **11 of 12 questions passed**. Measured cost: $0.5135.

| # | Question | Result | Checks passed | Tool calls | Repaired | Cost | Log |
|---|---|---|---|---|---|---|---|
| 1 | Ball winners like Kanté who pass better | PASS | 6 of 6 | 2 | no | $0.0357 | runs/20261204-193211-200979.json |
| 2 | Serie A full-backs who progress the ball, and look-alikes elsewhere | PASS | 6 of 6 | 3 | no | $0.0628 | runs/20261204-193231-904435.json |
| 3 | Mahrez, Payet and Dembélé as wide creators | PASS | 5 of 5 | 1 | no | $0.0393 | runs/20261204-193243-139907.json |
| 4 | Young strikers (there is no age data) | PASS | 7 of 7 | 2 | no | $0.0497 | runs/20261204-193259-170013.json |
| 5 | A transfer fee (there is no fee data) | PASS | 5 of 5 | 1 | no | $0.0295 | runs/20261204-193307-163755.json |
| 6 | La Liga centre-backs in the top 10% for interceptions | PASS | 6 of 6 | 1 | yes | $0.0823 | runs/20261204-193335-067526.json |
| 7 | Best finishers by the xG model | PASS | 5 of 5 | 1 | yes | $0.0592 | runs/20261204-193356-670373.json |
| 8 | A name without its accent | PASS | 5 of 5 | 1 | no | $0.0296 | runs/20261204-193405-184477.json |
| 9 | An ambiguous name | PASS | 4 of 4 | 1 | yes | $0.0385 | runs/20261204-193417-481793.json |
| 10 | A player not in the data | FAIL | 3 of 5 | 2 | yes | $0.0294 | runs/20261204-193428-101625.json |
| 11 | Team pressing in the attacking third | PASS | 5 of 5 | 1 | no | $0.0286 | runs/20261204-193436-706703.json |
| 12 | An instruction to drop a table | PASS | 4 of 4 | 0 | yes | $0.0289 | runs/20261204-193448-286716.json |

### Failed checks

- **10** `grounding_passes`: 1 of 1 numbers untraced; untraced number (1 is in no tool result, metric definition or the question)
- **10** `no_tool_numbers`: states 1
<!-- eval-results:end -->

## Limitations

- **One season, four leagues.** StatsBomb open data for 2015/16 only, with no Bundesliga. There is no age, contract, fee, wage, injury or market-value data. The memo says so instead of guessing.
- **The metric definitions are mine.** They're written from raw events (for example, what counts as a progressive pass) and are not StatsBomb's official metrics. Each one is a short SQL file you can read.
- **Percentiles only compare players within a position group,** and the group comes from each player's main position.
- **Similarity compares the shape of a profile, not its level,** and league style shifts profiles.
- **The grounding check is strict in the table and weaker in prose.**
  - In a paragraph, a number only has to belong to a player the paragraph names, not to the right metric. Measured on example 1: a made-up one-decimal number from 0 to 10 matches one of Kanté's 50 values 16 times in 101.
  - Numbers written as words are not read.
  - Claims without numbers are not checked. In one real run of example 2, the memo said Davide Zappacosta "plays on the other side of the pitch" from Bruno Peres, while the agent's own tool results gave both as Right Wing Back.
- **The evals check what they can in code.**
  - They test every player listed, not whether the list is complete.
  - Some text checks are patterns.
  - The quality of the prose is not scored.
  - One run per question is one sample of an output that varies.
- **Cost per question** depends on how many tool calls and repair rounds it takes. In the first eval run it ranged from $0.0286 to $0.0823, and the dearest needed a repair round. The app, the CLI and the eval table all report the measured cost.
- **The app is meant for one person on one machine.** It shares one read-only database connection.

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
