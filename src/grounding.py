"""The grounding check: is every number in the memo backed by data?

The agent may only state numbers it got from a tool. This module checks
that, after the fact, without trusting the model:

1. Every number in the memo is read out ("3,242", "85.3%", "-0.4", "90th").
   Labels and units are not claims, so they are skipped: list markers
   ("1."), the table header row, "2015/16", and the 90 of "per 90" or "p90".
2. A number written with d decimals is traced if some source value v
   satisfies |memo - v| <= 0.5 x 10^-d. "7.5" traces to 7.49, "98" to
   98.3. This accepts any honest rounding (half up or half even) and
   nothing else.
3. Sources, in order: this run's tool results, the metric glossary, the
   question text, and the two facts the system prompt states (the minimum
   of 900 minutes, 17 metrics). The report says which one matched.
4. Stricter checks where a number belongs to someone:
   - shortlist table: every number in a row must be that player's. A cell
     "7.94 (98.3)" in the ball_recoveries_p90 column must be that player's
     ball recoveries per 90 and its percentile, not any 7.94 in any result.
     The player must appear in a tool result; team, league and minutes must
     match; every column header must be a known metric.
   - player paragraphs (starting with the name in bold): numbers must belong
     to that player, or to another player named in the same paragraph.
5. Structure: Assumptions and Caveats sections, the caveat that there is no
   age, contract or fee data, and nothing that looks like a secret.

check() returns a report; summary() turns it into the line printed under
the memo.
"""

import re

from src import names, safety
from src.metrics import METRIC_LABELS, METRICS, MIN_MINUTES
from src.tools import FINISHING_FIELDS

SYSTEM_PROMPT_FACTS = [MIN_MINUTES, len(METRICS)]
# Labels and units that contain digits but state nothing: a season, a league's
# name, "per 90", and "per 100 shots" (the finishing model's unit). The first
# real eval run showed the last two: "Ligue 1" and "per 100" were flagged as
# untraced claims and sent the model into repair rounds it could not win.
NOT_CLAIMS = re.compile(r"\b20\d\d\s*[/–-]\s*\d\d\b|\bLigue 1\b|\bper[ -](?:90|100)\b", re.IGNORECASE)
# A number: optional minus, thousands separators, decimals, an optional % or
# ordinal suffix. Not part of a word ("p90", "x2") or of a longer number.
NUMBER = re.compile(r"(?<![\w.,])(-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d+(?:\.\d+)?)(%)?(?:st|nd|rd|th)?(?!\w|[.,]\d)")
LIST_MARKER = re.compile(r"^\s*\d+[.)]\s")
CAVEAT_WORDS = {"age": r"\bages?\b", "contract": r"\bcontracts?\b", "fee": r"\bfees?\b"}
IDENTITY_HEADERS = {"player", "team", "league"}
# Columns checked against the player's field of the same name, every number
# in the cell: minutes, similarity, and the finishing model's fields.
FIELD_HEADERS = {names.normalise(field): field for field in ["minutes", "similarity", *FINISHING_FIELDS]}
TOLERANCE_SLACK = 1e-9   # floating point: 0.125 is not exactly 0.125


# ---------- reading numbers ----------

def read_numbers(text):
    """Every number in a piece of text: dicts with value, decimals and the text as written."""
    text = NOT_CLAIMS.sub(" ", text.replace("−", "-"))
    found = []
    for match in NUMBER.finditer(text):
        digits = match.group(1)
        decimals = len(digits.split(".")[1]) if "." in digits else 0
        found.append({"value": float(digits.replace(",", "")), "decimals": decimals,
                      "text": match.group(0), "start": match.start()})
    return found


def memo_numbers(line):
    """The numbers on one memo line that count as claims (not a list marker)."""
    numbers = read_numbers(line)
    marker = LIST_MARKER.match(line)
    if marker:
        numbers = [n for n in numbers if n["start"] >= marker.end()]
    return numbers


def traces(number, values):
    """True if some value rounds to the number as written."""
    tolerance = 0.5 * 10 ** -number["decimals"] + TOLERANCE_SLACK
    return any(abs(number["value"] - v) <= tolerance for v in values)


# ---------- the sources ----------

def numeric_leaves(tree):
    """Every number inside a tool result, including numbers written inside its
    strings ("the 296 central midfielders ...")."""
    if isinstance(tree, bool):
        return []
    if isinstance(tree, (int, float)):
        return [float(tree)]
    if isinstance(tree, str):
        return [n["value"] for n in read_numbers(tree)]
    if isinstance(tree, dict):
        tree = list(tree.values())
    if isinstance(tree, list):
        return [v for item in tree for v in numeric_leaves(item)]
    return []


def sources(tool_results, question, glossary):
    """(name, values) for each source, in the order they are tried."""
    return [
        ("tool results", numeric_leaves(tool_results)),
        ("metric definitions", [n["value"] for text in glossary.values() for n in read_numbers(text)]),
        ("the question", [n["value"] for n in read_numbers(question)]),
        ("the system prompt", [float(v) for v in SYSTEM_PROMPT_FACTS]),
    ]


def trace(number, all_sources):
    """The name of the first source that has the number, or None."""
    return next((name for name, values in all_sources if traces(number, values)), None)


# ---------- who each number belongs to ----------

def flat_record(node):
    """One player-season described by a tool result node, as a flat dict, or
    None. Handles both shapes the tools use: a row with player_name, and a
    profile {"player": {...}, "metrics": [{"metric", "value", "percentile"}]}."""
    if isinstance(node.get("player_name"), str):
        base = node
    elif isinstance(node.get("player"), dict) and isinstance(node["player"].get("player_name"), str):
        base = {**node, **node["player"]}
    else:
        return None
    record = {k: v for k, v in base.items() if isinstance(v, (str, int, float)) and not isinstance(v, bool)}
    for item in base.get("metrics") or []:
        if isinstance(item, dict) and "metric" in item:
            record[item["metric"]] = item.get("value")
            record[f"{item['metric']}_percentile"] = item.get("percentile")
            for extra in ("raw_value", "attempts"):
                if extra in item:
                    record[f"{item['metric']}_{extra}"] = item[extra]
    return record


def player_records(tool_results):
    """Every player-season the tool results mention: normalised name -> list of records."""
    records = {}
    for result in tool_results:
        for node in safety.tree_nodes(result):
            record = flat_record(node)
            if record:
                records.setdefault(names.normalise(record["player_name"]), []).append(record)
    return records


def find_player(records, name):
    """The records key for a name as written in the memo, or None. Exact
    (accents ignored) first, then a unique player whose name has all its words."""
    key = names.normalise(name)
    if key in records:
        return key
    words = set(key.split())
    matches = [k for k in records if words and words <= set(k.split())]
    return matches[0] if len(matches) == 1 else None


def player_values(records, key):
    """Every number in every record of one player."""
    return [float(v) for record in records[key] for v in record.values()
            if isinstance(v, (int, float)) and not isinstance(v, bool)]


def mentioned_players(records, text):
    """The players a paragraph names, by full name or by surname (4+ letters)."""
    text = re.sub(r"['’]s\b", "", text)   # "Diarra's" names Diarra (normalise would make it "diarras")
    normalised_text = names.normalise(text)
    words = set(normalised_text.split())
    return [key for key in records
            if f" {key} " in f" {normalised_text} " or (len(key.split()[-1]) >= 4 and key.split()[-1] in words)]


# ---------- the shortlist table ----------

METRIC_HEADERS = {names.normalise(text): metric for metric in METRICS
                  for text in (metric, METRIC_LABELS[metric], METRIC_LABELS[metric] + " p90")}


def metric_for_header(header):
    """The metric a column header names, or None. Accepts the metric's name
    (ball_recoveries_p90) or its label (Ball recoveries), "per 90" or not."""
    text = re.sub(r"\(.*?\)", " ", header)   # "Interceptions p90 (percentile)"
    text = names.normalise(text).replace("per 90", "p90")
    return METRIC_HEADERS.get(text)


def table_cells(line):
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def plain(cell):
    """A cell's text without markdown emphasis or links."""
    return re.sub(r"\[(.*?)\]\(.*?\)", r"\1", cell).replace("**", "").replace("*", "").strip()


def player_cell(cell):
    """The player's name from a Player cell, without a note in brackets: "Kanté (reference)"."""
    return re.sub(r"\(.*?\)", " ", plain(cell)).strip()


def table_start(lines):
    """The index of the shortlist table's header row (first cell "Player"), or None."""
    return next((i for i, line in enumerate(lines)
                 if line.strip().startswith("|") and names.normalise(table_cells(line)[0]) == "player"), None)


def table_rows(lines, start):
    """(line index, cells) for each row under the header, separator skipped."""
    rows = []
    for i in range(start + 1, len(lines)):
        if not lines[i].strip().startswith("|"):
            break
        cells = table_cells(lines[i])
        if not set("".join(cells)) <= set("-: "):   # not the |---|---| separator
            rows.append((i, cells))
    return rows


def split_cell(cell):
    """A metric cell "7.94 (98.3)": (numbers outside brackets, numbers inside)."""
    inside = " ".join(re.findall(r"\((.*?)\)", cell))
    outside = re.sub(r"\(.*?\)", " ", cell)
    return read_numbers(outside), read_numbers(inside)


def close_enough(number, value):
    return isinstance(value, (int, float)) and traces(number, [float(value)])


ROW = "tool results (that player's row)"
PARAGRAPH = "tool results (that player)"


def untraced(problems, where, number, check="untraced number",
             detail="is in no tool result, metric definition or the question"):
    problems.append({"check": check, "where": where, "detail": f"{number['text']} {detail}"})
    return None


def check_row(cells, headers, record, all_sources, problems, line_no):
    """Every cell of one shortlist row against that player's own data.
    Returns one verdict per number: the source it traced to, or None."""
    verdicts = []
    for header, cell in zip(headers, cells):
        column, text = names.normalise(header), plain(cell)
        where = f"line {line_no}, {record['player_name']}, column {header!r}"
        if column in ("team", "league"):
            if not names.normalise(text) or names.normalise(text) not in names.normalise(str(record.get(column, ""))):
                problems.append({"check": f"{column} does not match the tool results", "where": where,
                                 "detail": f"memo says {text!r}, tools say {record.get(column)!r}"})
            continue
        if column == "player":
            continue
        metric = metric_for_header(header)
        outside, inside = split_cell(text)
        if metric:   # "value (percentile)": each half against its own field
            pairs = [(n, metric, "value") for n in outside] + [(n, f"{metric}_percentile", "percentile") for n in inside]
        elif column in FIELD_HEADERS:
            field = FIELD_HEADERS[column]
            pairs = [(n, field, field) for n in outside + inside]
        else:        # unknown column (reported by check_table): its numbers must at least trace somewhere
            for n in outside + inside:
                verdicts.append(trace(n, all_sources) or untraced(problems, where, n))
            continue
        for number, field, kind in pairs:
            if close_enough(number, record.get(field)):
                verdicts.append(ROW)
            else:
                verdicts.append(untraced(problems, where, number, "table cell is not this player's value",
                                         f"as the {kind}; the tools say {record.get(field, 'nothing for this player')}"))
    return verdicts


BLANK = {"", "-", "–", "—", "n/a", "na", "?"}


def has_no_value(header, cell):
    """True for a cell that gives the scout nothing: blank or a dash, or, in a
    column that holds numbers (every column but player, team and league), words
    with no number, such as "not asked" or "(not given)"."""
    text = plain(cell)
    if names.normalise(header) in IDENTITY_HEADERS:
        return text.lower() in BLANK
    return not read_numbers(text)


def check_empty_cells(headers, rows, start, problems):
    """One problem per column with cells that hold no value. Such a cell states
    no number, so nothing else would notice it, but a scout reads it as missing
    data. The repair round then fills the column or drops it."""
    for column, header in enumerate(headers):
        empty = [cells for _, cells in rows if column >= len(cells) or has_no_value(header, cells[column])]
        if empty:
            problems.append({"check": "empty table cells", "where": f"line {start + 1}, column {header!r}",
                             "detail": f"no value for {len(empty)} of {len(rows)} players (blank, a dash or words); "
                                       f"fill it from a tool result for every player, or remove the column"})


def check_table(lines, records, all_sources, problems):
    """The shortlist table (header starting with Player). Returns the line
    numbers it covers and one verdict per number in its rows."""
    start = table_start(lines)
    if start is None:
        return set(), []
    headers = [plain(h) for h in table_cells(lines[start])]
    for header in headers:
        column = names.normalise(header)
        if column not in IDENTITY_HEADERS and column not in FIELD_HEADERS and not metric_for_header(header):
            problems.append({"check": "column is not a known metric", "where": f"line {start + 1}",
                             "detail": f"{header!r}; use the metric names from the glossary"})
    covered, verdicts = {start}, []
    for i in range(start + 1, len(lines)):
        if not lines[i].strip().startswith("|"):
            break
        covered.add(i)   # the separator row too, so it is not read as a paragraph
    check_empty_cells(headers, table_rows(lines, start), start, problems)
    for i, cells in table_rows(lines, start):
        name = player_cell(cells[0])
        key = find_player(records, name)
        if key is None:
            problems.append({"check": "player not in any tool result", "where": f"line {i + 1}",
                             "detail": f"{name!r} was never returned by a tool"})
            verdicts += [None] * sum(len(read_numbers(c)) for c in cells[1:])
            continue
        record_list = records[key]
        team = next((plain(c) for h, c in zip(headers, cells) if names.normalise(h) == "team"), "")
        at_team = [r for r in record_list if team and names.normalise(team) in names.normalise(str(r.get("team", "")))]
        record = {}
        for r in at_team or record_list:   # a player at two clubs: the records for the club named
            record.update(r)
        verdicts += check_row(cells, headers, record, all_sources, problems, i + 1)
    return covered, verdicts


def shortlist_rows(memo):
    """The memo's shortlist table, one dict per row keyed by the normalised
    column name ("team", "ball recoveries p90"), with "player" the bare name.
    Used by the evals and the app, which read the table but do not check it."""
    lines = memo.splitlines()
    start = table_start(lines)
    if start is None:
        return []
    headers = [names.normalise(plain(h)) for h in table_cells(lines[start])]
    return [{**dict(zip(headers, map(plain, cells))), "player": player_cell(cells[0])}
            for _, cells in table_rows(lines, start)]


# ---------- paragraphs about one player ----------

PLAYER_PARAGRAPH = re.compile(r"^\s*(?:[-*]\s+)?\*\*(.+?)\*\*")


def paragraphs(lines, skip):
    """Blocks of text: separated by blank lines, and every bullet and every
    heading starts a new one. Returns (first line number, text) pairs."""
    blocks, current, first = [], [], None
    for i, line in enumerate(lines):
        new_block = i in skip or not line.strip() or line.startswith("#") or re.match(r"^\s*[-*]\s", line)
        if new_block and current:
            blocks.append((first, "\n".join(current)))
            current, first = [], None
        if i in skip or not line.strip():
            continue
        if first is None:
            first = i
        current.append(line)
        if line.startswith("#"):   # a heading is a block of its own
            blocks.append((first, line))
            current, first = [], None
    if current:
        blocks.append((first, "\n".join(current)))
    return blocks


def check_paragraph(first, block, records, all_sources, problems):
    """Numbers in one block of text. In a paragraph that starts with a
    player's name in bold, they must be that player's, or belong to another
    player it names. Returns one verdict per number."""
    bold = PLAYER_PARAGRAPH.match(block)
    owner = find_player(records, plain(bold.group(1))) if bold else None
    allowed = all_sources
    if owner:
        people = {owner, *mentioned_players(records, block)}
        allowed = [(PARAGRAPH, [v for key in people for v in player_values(records, key)])] + \
                  [(name, values) for name, values in all_sources if name != "tool results"]
    verdicts = []
    for offset, line in enumerate(block.splitlines()):
        where = f"line {first + offset + 1}: {line.strip()[:80]}"
        for number in memo_numbers(line):
            source = trace(number, allowed)
            if source is None and owner and trace(number, all_sources):
                source = untraced(problems, where, number, "number belongs to someone else",
                                  f"is in the tool results, but not as {records[owner][0]['player_name']}'s")
            elif source is None:
                source = untraced(problems, where, number)
            verdicts.append(source)
    return verdicts


# ---------- the check ----------

def check_structure(memo, problems):
    headings = [line.lstrip("#").strip().lower() for line in memo.splitlines() if line.startswith("#")]
    for section in ("assumption", "caveat"):
        if not any(section in h for h in headings):
            problems.append({"check": "missing section", "where": "memo",
                             "detail": f"no {section.capitalize()}s section"})
    parts = re.split(r"^#+\s*caveats?.*$", memo, flags=re.IGNORECASE | re.MULTILINE)
    caveat_text = parts[1].split("\n#")[0].lower() if len(parts) > 1 else ""
    missing = [word for word, pattern in CAVEAT_WORDS.items() if not re.search(pattern, caveat_text)]
    if missing:
        problems.append({"check": "missing caveat", "where": "Caveats",
                         "detail": "the caveats must say there is no " + ", ".join(missing) + " data"})
    if safety.redact(memo) != memo:
        problems.append({"check": "secret in the memo", "where": "memo", "detail": "text shaped like an API key, or the value of a secret environment variable"})


def check(memo, tool_results, question, glossary):
    """The grounding report for one memo. tool_results are this run's
    successful tool results (parsed JSON); glossary maps metric -> definition."""
    problems = []
    all_sources = sources(tool_results, question, glossary)
    records = player_records(tool_results)
    lines = memo.splitlines()
    table_lines, verdicts = check_table(lines, records, all_sources, problems)
    for first, block in paragraphs(lines, skip=table_lines):
        verdicts += check_paragraph(first, block, records, all_sources, problems)
    check_structure(memo, problems)
    traced = {}
    for source in verdicts:
        if source:
            traced[source] = traced.get(source, 0) + 1
    return {"passed": not problems, "numbers": len(verdicts), "traced": traced,
            "untraced": verdicts.count(None), "problems": problems}


def summary(report):
    """The line printed under the memo."""
    sources_text = ", ".join(f"{n} to {s}" for s, n in report["traced"].items() if n)
    if report["passed"]:
        return f"Grounding check: all {report['numbers']} numbers traced ({sources_text or 'none in the memo'})."
    lines = [f"Grounding check FAILED: {report['untraced']} of {report['numbers']} numbers untraced, "
             f"{len(report['problems'])} problem(s):"]
    lines += [f"- {p['check']} ({p['where']}): {p['detail']}" for p in report["problems"]]
    return "\n".join(lines)
