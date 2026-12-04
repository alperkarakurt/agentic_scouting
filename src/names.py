"""Find the player a scout means from the name they typed.

Scouts type "Kante", not "N'Golo Kanté", and sometimes misspell. Matching
uses only the standard library: unicodedata to strip accents, difflib for
typos. Four rules, tried in order; the first that finds anyone wins:

1. exact name:     the whole name equals a display name or a full name
                   ("Danilo" finds the two players called exactly Danilo)
2. display name:   every typed word is a word of the display name, the name
                   football knows them by ("Kante" finds N'Golo Kanté;
                   "Silva" finds David Silva, Thiago Silva and the other
                   Silvas by display name)
3. full name:      every typed word is a word of the full legal name
                   ("Neymar Santos" finds Neymar, whose full name is Neymar
                   da Silva Santos Júnior)
4. close spelling: every typed word is a close spelling of a word of either
                   name ("Ibrahimovich" finds Zlatan Ibrahimović)

Rule 2 comes before rule 3 so that "Silva" lists the players called Silva,
not the 40-odd whose legal name contains it.

The result is never a guess. If more than one player matches, or one player
qualifies at two clubs, the answer is "ambiguous" with the candidates, and
the agent has to ask or narrow it down with `team`.
"""

import difflib
import re
import unicodedata

from src.metrics import MIN_MINUTES

# Letters that Unicode does not split into a base letter plus an accent.
SPECIAL_LETTERS = str.maketrans({"ø": "o", "æ": "ae", "œ": "oe", "ß": "ss", "ł": "l",
                                 "đ": "d", "ð": "d", "þ": "th", "ı": "i"})
CLOSE_SPELLING = 0.8   # difflib similarity ratio; "lewandoski" vs "lewandowski" is 0.95
MAX_CANDIDATES = 15


def normalise(name):
    """Lower case, no accents, no punctuation: "N'Golo Kanté" -> "ngolo kante"."""
    text = name.lower().translate(SPECIAL_LETTERS)
    text = unicodedata.normalize("NFKD", text)               # é -> e + a separate accent mark
    text = "".join(c for c in text if not unicodedata.combining(c))  # drop the accent marks
    text = re.sub(r"['’`´.]", "", text)                       # N'Golo -> ngolo
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def people(con):
    """Everyone who played in these leagues: (player_id, display name, full name)."""
    return con.execute("""
        SELECT p.player_id, p.player_name, p.full_name FROM players p
        WHERE p.player_id IN (SELECT player_id FROM player_seasons)
    """).fetchall()


def is_close(word, words):
    return bool(difflib.get_close_matches(word, words, n=1, cutoff=CLOSE_SPELLING))


def matching_players(con, name):
    """The ids of the players whose name matches, and the rule that matched."""
    typed = normalise(name)
    typed_words = typed.split()
    if not typed_words:
        return [], None
    index = [(player_id, normalise(display), normalise(full or display))
             for player_id, display, full in people(con)]
    typed_set = set(typed_words)
    rules = [
        ("exact name", lambda display, full: typed in (display, full)),
        ("display name", lambda display, full: typed_set <= set(display.split())),
        ("full name", lambda display, full: typed_set <= set(full.split())),
        ("close spelling", lambda display, full: all(
            is_close(w, display.split() + full.split()) for w in typed_words)),
    ]
    for rule, matches in rules:
        ids = [player_id for player_id, display, full in index if matches(display, full)]
        if ids:
            return ids, rule
    return [], None


def seasons(con, player_ids):
    """Every season (one per club) of these players, the ones that qualify for
    player_stats first, then by minutes."""
    if not player_ids:
        return []
    cursor = con.execute(f"""
        SELECT s.player_id, s.player_name, p.full_name, s.team_id, s.team, s.league, s.position_group,
               s.main_position, round(s.minutes) AS minutes, s.minutes >= {MIN_MINUTES} AS qualifies
        FROM player_seasons s JOIN players p USING (player_id)
        WHERE list_contains(?, s.player_id)
        ORDER BY qualifies DESC, minutes DESC
    """, [[int(i) for i in player_ids]])
    columns = [c[0] for c in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def candidate(season):
    """A season as shown to the model in a list of candidates."""
    keys = ["player_name", "team", "league", "position_group", "minutes", "qualifies"]
    shown = {k: (int(season[k]) if k == "minutes" else season[k]) for k in keys}
    if season["full_name"] and season["full_name"] != season["player_name"]:
        shown["full_name"] = season["full_name"]   # why "Silva" can find a player called Neymar
    return shown


def not_resolved(status, name, team, message, found=()):
    result = {"status": status, "name": name, "team": team, "message": message}
    if found:
        result["candidates"] = [candidate(s) for s in found[:MAX_CANDIDATES]]
        result["total_candidates"] = len(found)
    return result


def resolve(con, name, team=None):
    """The one player-season the name (and team, if given) points to.

    Returns a dict whose "status" is:
      found                    with player_id, team_id and who it is
      ambiguous                with candidates: ask, or call again with team
      below_minutes_threshold  the player exists but has under 900 minutes
      not_found                nobody matches
    """
    player_ids, rule = matching_players(con, name)
    found = seasons(con, player_ids)
    if not found:
        return not_resolved("not_found", name, team, f"no player in the 2015/16 data matches {name!r}")
    if team:
        at_team = [s for s in found if normalise(team) in normalise(s["team"])]
        if not at_team:
            return not_resolved("not_found", name, team,
                                f"{name!r} matches players, but none at a team matching {team!r}", found)
        found = at_team
    qualifying = [s for s in found if s["qualifies"]]
    if len({s["player_id"] for s in found}) > 1:
        return not_resolved("ambiguous", name, team,
                            f"{len({s['player_id'] for s in found})} players match {name!r}; "
                            "ask which one, or call again with the full name or team", found)
    if not qualifying:
        return not_resolved("below_minutes_threshold", name, team,
                            f"{found[0]['player_name']} played under {MIN_MINUTES} minutes for any one club, "
                            "so has no per-90 statistics or percentiles", found)
    if len(qualifying) > 1:
        return not_resolved("ambiguous", name, team,
                            f"{found[0]['player_name']} has {len(qualifying)} qualifying seasons, one per club; "
                            "call again with team", qualifying)
    season = qualifying[0]
    result = {"status": "found", "matched_by": rule, **{k: season[k] for k in
              ["player_id", "team_id", "player_name", "team", "league", "position_group"]}}
    if rule == "close spelling":
        result["note"] = f"{name!r} was matched to {season['player_name']} by close spelling; say so to the scout"
    return result
