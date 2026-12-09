"""The real Shot plan: cut the finished voice track into shots and say what each one is about and should show.

The timing is worked out here in code, from where each chunk sits in the track, so it always tiles the track exactly.
A cheap model through OpenRouter then says, shot by shot, which game (or console, company, person) the words are
about and describes the picture. A Short may cover several games, or none, so the subject belongs to the shot, not to
the Short. The model's spelling is not trusted: `settle` gives each subject one name and fills the shots it left open.
Nothing personal goes in the request.
"""
from __future__ import annotations

import difflib
import json
import re
import unicodedata
from collections import Counter
from typing import Any, Callable, Optional

from . import games as game_roles
from . import openrouter

DEFAULT_MODEL = "google/gemini-3.1-flash-lite"
TARGET_SHOT_SECONDS = 2.0   # a chunk is split into shots of about this length (2 s chosen over 3.5 s by eye, 2026-12-01)
MIN_SHOT_SECONDS = 1.6
ASIDE_SHARE = 0.25         # a subject that is not a game needs this share of the Short to get footage of its own
KINDS = ("game", "hardware", "company", "person", "general")  # what a shot's subject is; only a game has official trailers
SAME_NAME = 0.9             # two subject names this alike (letters and digits only) are one subject misspelt
ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9", "x": "10"}
VAGUE = {"it", "this", "that", "same", "thesame", "sameasabove", "above", "game", "thegame", "thisgame", "sequel", "thesequel",
         "none", "na", "unknown", "general", "various", "multiple"}  # not a name: the shot takes its neighbour's subject

PROMPT = """You plan the visuals for a faceless short-form gaming video. The voice track is already recorded and cut into numbered shots. You get the whole script, then the words spoken during each shot.

Reply with JSON only, no code fence:
{"game": "what the video is mainly about: the one game, or when it covers several games or none, the subject it spends the most time on",
 "shots": [{"n": 1, "subject": "what the words of this shot are about", "type": "game | hardware | company | person | general", "search": "", "what": "what to show, 4 to 10 words", "kind": "trailer | gameplay | cinematic | menu", "topic": "", "group": ""}]}

Rules:
- One entry per shot, same numbering, same count.
- "subject" belongs to the shot, not to the video. When the words are about a specific video game, it is that game's exact official title (for example "Metroid Prime 4: Beyond") and "type" is "game". Read the whole script to work out which game "it", "the sequel" or "this one" means, and keep a sentence that runs over several shots on the game it is about.
- When the words are not about one specific game, "subject" is the console or hardware ("hardware"), the studio, publisher or company ("company") or the person ("person") they are about, by its proper name. Use "general" with a short topic name only when it is none of those.
- A subject must be something that can be SHOWN. A news site or writer, a store, a subscription service, a platform a game is coming to, a date or a year is never a subject, and neither is a studio that is only named as a game's maker: keep those shots on the game being talked about (the next game when it is the introduction). A company, console or person is a subject only when the passage is about that company, console or person.
- Write the same subject with exactly the same spelling every time it comes up.
- "search" is used only when "type" is not "game": a short YouTube search phrase for real footage that would fit, such as "PlayStation 5 Pro console" or "Valve headquarters". Never ask for a logo, an ident, an intro or an animation (those are never used): ask for the product, the app on a screen, the building or an event stage. Leave it empty for a game.
- "what" describes real footage of that subject that fits the words: a place, a character, an action, a screen. No text overlays, no talking heads, no stock footage, nothing that needs to be filmed.
- "topic" and "group" mark a passage that stops to EXPLAIN one specific thing of a game that has a look of its own on screen: a named menu or screen, a skill, an item, a character class, a boss, a mode, a place. Every shot of that passage carries the same "topic" (the thing's proper name, spelt the same each time, such as "Passive Skill Tree") and the same "group" (the broader kind it belongs to, one word: menu, skill, item, character, boss, mode, area). In those shots "what" describes that thing on screen. Leave both "" for every other shot: a thing only named in passing, news, dates, opinions and general talk about the game have no topic.
- The first shot is the hook: pick the most striking image available."""

# Added to the prompt when the game has a file of its things (things.py).
THINGS_RULE = """
- "things" in the request lists things of the game that are known by name. When a passage explains one of them (by its "name" or any of its "also" names), "topic" is exactly its "name" and "group" exactly its "group", and "what" follows its "looks".
- A name on that list is a part of the game, never a game or a subject of its own: a shot that names one keeps the game as its "subject"."""

# Added to the prompt when the user wrote notes for this Short (links.py).
NOTES_RULE = """
- "notes" in the request are the editor's own instructions for this video's picture. Follow them over your own judgement, wherever they apply."""

BLOCK_MIN_SHOTS = 2   # a topic held for fewer shots in a row than this is a passing mention, not a block
BLOCK_SHOT_SECONDS = 5.0   # inside a block the picture is held about this long: a menu cut every 2 s cannot be read (Richard, 2026-12-05)

# Added to the prompt when the Breakdown worked out what each game is there for (games.py).
GAMES_RULE = """
- "games" in the request says which game the video is mainly about and what every other game is named for. Spell each game exactly as it is written there.
- A game with role "comparison": the shots whose words are about that game take it as their subject, and "what" describes footage of THAT game showing the thing being compared (its "point"). Go back to the main game when the words do.
- A game with role "list": each one is the subject of the shots that talk about it.
- A game with role "mention" is never a subject: those shots stay on the main game."""


def grid(chunks: list[dict[str, float]], texts: list[str], total: float) -> list[dict[str, Any]]:
    """Shots that tile 0..total. Each chunk owns the time from the middle of the pause before it to the middle of
    the pause after it, and is split evenly into shots of about TARGET_SHOT_SECONDS, with its words shared out in order."""
    if not chunks or len(chunks) != len(texts) or total <= 0:
        return []
    edges = [0.0]
    for a, b in zip(chunks, chunks[1:]):
        edges.append(round((a["end"] + b["start"]) / 2, 3))
    edges.append(round(total, 3))
    out: list[dict[str, Any]] = []
    for i, text in enumerate(texts):
        start, end = edges[i], edges[i + 1]
        length = end - start
        n = max(1, round(length / TARGET_SHOT_SECONDS))
        while n > 1 and length / n < MIN_SHOT_SECONDS:
            n -= 1
        words = text.split()
        for k in range(n):
            a = round(start + length * k / n, 3)
            b = round(start + length * (k + 1) / n, 3) if k < n - 1 else end
            said = words[len(words) * k // n: len(words) * (k + 1) // n]
            out.append({"start": a, "end": b, "chunk": i, "words": " ".join(said)})
    return out


def _clean(v: Any, limit: int) -> str:
    return " ".join(str(v or "").split())[:limit]


def parse(text: str, count: int) -> dict[str, Any]:
    """The model's reply -> {"game", "shots": [{"what", "kind", "subject", "type", "search"}]}, as written: `settle`
    is what makes the subjects usable. Raises ModelError when a shot is missing or nothing says what the video is about."""
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        raw = json.loads(t)
    except ValueError:
        raise openrouter.ModelError("The model's shot plan was not in the expected format.") from None
    shots = raw.get("shots") if isinstance(raw, dict) else None
    game = _clean(raw.get("game"), 80) if isinstance(raw, dict) else ""
    if not isinstance(shots, list) or len(shots) != count:
        raise openrouter.ModelError(f"The model's shot plan did not cover all {count} shots.")
    out = []
    for s in shots:
        what = _clean(s.get("what"), 120) if isinstance(s, dict) else ""
        if not what:
            raise openrouter.ModelError("The model's shot plan left a shot without a description.")
        kind = str(s.get("kind") or "gameplay").strip().lower()
        topic = _clean(s.get("topic"), 80)
        out.append({"what": what, "kind": kind if kind in ("trailer", "gameplay", "cinematic", "menu") else "gameplay",
                    "subject": _clean(s.get("subject"), 80), "type": str(s.get("type") or "").strip().lower(), "search": _clean(s.get("search"), 80),
                    "topic": "" if _key(topic) in VAGUE else topic, "group": _clean(s.get("group"), 30).lower()})
    if not game and not any(_named(s["subject"]) for s in out):
        raise openrouter.ModelError("The model's shot plan did not say what the video is about.")
    return {"game": game, "shots": out}


# -- one name per subject ---------------------------------------------------------------------------
def _tokens(name: str) -> list[str]:
    """A name as plain lower-case words, accents dropped and roman numerals as digits ("Pokémon VI" -> pokemon, 6)."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii").lower()
    return [ROMAN.get(t, t) for t in re.findall(r"[a-z0-9]+", plain)]


def _key(name: str) -> str:
    return "".join(_tokens(name))


def _named(name: str) -> bool:
    return bool(_tokens(name)) and "".join(_tokens(name)) not in VAGUE


def same_subject(a: str, b: str) -> bool:
    """True when two names mean one subject: the same letters and digits, one with a subtitle or a series name the
    other leaves off ("Metroid Prime 4" / "Metroid Prime 4: Beyond"), initials ("GTA 6" / "Grand Theft Auto VI"), or
    a slip of spelling. Names whose numbers differ never match: "Destiny" is not "Destiny 2"."""
    ta, tb = _tokens(a), _tokens(b)
    ka, kb = "".join(ta), "".join(tb)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    if re.findall(r"\d+", ka) != re.findall(r"\d+", kb):
        return False
    short, long = sorted((ta, tb), key=len)
    if len(short) < len(long) and len("".join(short)) >= 4 and (long[:len(short)] == short or (len(short) > 1 and long[-len(short):] == short)):
        return True
    letters = "".join(t for t in short if not t.isdigit())
    if len(letters) >= 3 and letters == "".join(t[0] for t in long if not t.isdigit()):
        return True
    return difflib.SequenceMatcher(None, ka, kb).ratio() >= SAME_NAME


def settle(rows: list[dict[str, Any]], cells: list[dict[str, Any]], main: str = "") -> tuple[list[dict[str, str]], str]:
    """Each shot's subject as the footage search can use it: ([{"subject", "kind", "search"}] per shot, the main subject).

    `rows` is what the model wrote per shot ("subject", "type", "search"); `cells` gives each shot's chunk and times.
    - Names that mean the same subject (`same_subject`) become one name, the longest spelling.
    - A shot with no name ("it", "the sequel", nothing) takes the subject of the shot before it; an opening one, the next.
    - Inside one chunk (one beat of the script) a shot about nothing in particular takes the subject the beat is about,
      and a lone shot about a company or person in the middle of a sentence about a game stays on the game: the model
      wavering for two seconds would otherwise cut away to footage that is hard to find and back again.
    The main subject is the one the model named when a shot is about it, else the one with the most screen time.
    """
    said = [_clean(r.get("subject"), 80) if _named(_clean(r.get("subject"), 80)) else "" for r in rows]
    canon: list[str] = []
    for name in sorted(set(said) - {""}, key=lambda n: (-len(n), -said.count(n), n)):
        if not any(same_subject(name, c) for c in canon):
            canon.append(name)
    names = [next(c for c in canon if same_subject(n, c)) if n else "" for n in said]
    main = _clean(main, 80)
    main = next((c for c in canon if _named(main) and same_subject(main, c)), main)
    kinds: dict[str, str] = {}
    searches: dict[str, str] = {}
    for c in canon:
        mine = [r for r, n in zip(rows, names) if n == c]
        typed = Counter(str(r.get("type") or "").strip().lower() for r in mine if str(r.get("type") or "").strip().lower() in KINDS)
        kinds[c] = typed.most_common(1)[0][0] if typed else "game"
        searches[c] = "" if kinds[c] == "game" else next((_clean(r.get("search"), 80) for r in mine if _clean(r.get("search"), 80)), c)
    if not canon:  # the model named no subject for any shot (or is an older planner): the whole Short is about one thing
        if not _named(main):
            raise openrouter.ModelError("The model's shot plan did not say what the video is about.")
        return [{"subject": main, "kind": "game", "search": ""} for _ in rows], main
    for i in range(len(names)):  # open shots: the one before, and at the start the first one that is named
        if not names[i]:
            names[i] = names[i - 1] if i and names[i - 1] else next(n for n in names[i:] if n)
    chunk = [c.get("chunk") for c in cells]
    for i in range(len(names)):
        beat = [j for j in range(len(names)) if chunk[j] == chunk[i]]
        if kinds[names[i]] == "general":  # the nearest shot of the same beat that is about something, earlier ones first
            near = [j for j in sorted(beat, key=lambda j: (abs(j - i), j)) if kinds[names[j]] != "general"]
            if near:
                names[i] = names[near[0]]
    for i in range(1, len(names) - 1):
        a, b = names[i - 1], names[i + 1]
        if a == b != names[i] and kinds[a] == "game" and kinds[names[i]] != "game" and chunk[i - 1] == chunk[i] == chunk[i + 1]:
            names[i] = a
    names = _stay_on_games(names, kinds, cells)
    seconds: Counter[str] = Counter()
    for n, c in zip(names, cells):
        seconds[n] += float(c["end"]) - float(c["start"])
    if main not in seconds:
        main = max(seconds, key=lambda n: (seconds[n], -names.index(n)))
    return [{"subject": n, "kind": kinds[n], "search": searches[n]} for n in names], main


def _stay_on_games(names: list[str], kinds: dict[str, str], cells: list[dict[str, Any]]) -> list[str]:
    """In a Short about games, a passing mention of something else stays on the game. A subject that is not a game
    and holds under ASIDE_SHARE of the Short (an outlet being quoted, the store a game is coming to, a studio named
    as a game's maker) has no footage worth cutting to: its shots took whatever was near, the same odd clip again and
    again. Each such shot takes the nearest game instead, the one before it first. Only where games hold at least half
    the Short: one about a console or a company keeps its subjects, and so does a subject that holds the screen long enough."""
    length = [float(c["end"]) - float(c["start"]) for c in cells]
    total = sum(length) or 1.0
    held: Counter[str] = Counter()
    for n, s in zip(names, length):
        held[n] += s
    games = [i for i, n in enumerate(names) if kinds.get(n) == "game"]
    if sum(length[i] for i in games) / total < 0.5:  # the Short is not mainly about games: its other subjects are the story
        return names
    out = list(names)
    for i, n in enumerate(names):
        if kinds.get(n) != "game" and held[n] / total < ASIDE_SHARE:
            out[i] = names[min(games, key=lambda j: (abs(j - i), j > i))]
    return out


def main_subject(shots: list[dict[str, Any]]) -> Optional[str]:
    """What a stored plan says the Short is mainly about (every shot carries it as "game"). None for an empty plan."""
    return next((str(s["game"]) for s in shots if s.get("game")), None)


Planner = Callable[[str, list[dict[str, Any]], str], dict[str, Any]]


def set_blocks(shots: list[dict[str, Any]], things: Optional[list[dict[str, Any]]] = None) -> list[dict[str, Any]]:
    """Settle each shot's `topic`, `group` and `looks` (changed in place, and returned as the blocks:
    [{"topic", "group", "looks", "subject", "shots": [numbers from 0]}]). A topic is kept only where it holds for
    BLOCK_MIN_SHOTS shots in a row on one game; a thing on file (things.py) gives the block its name, group and look."""
    from . import things as known
    for s in shots:
        hit = known.find(things or [], s.get("topic") or "") if s.get("topic") else None
        if hit:
            s["topic"], s["group"], s["looks"] = hit["name"], hit["group"], hit["what"]
        else:
            s["topic"], s["group"], s["looks"] = s.get("topic") or "", (s.get("group") or "") if s.get("topic") else "", ""
        if s["topic"] and (s.get("subject_kind") != "game" or s.get("clip")):
            s["topic"] = s["group"] = s["looks"] = ""
    i = 0
    while i < len(shots):
        j = i
        while j + 1 < len(shots) and shots[j + 1]["topic"] and _key(shots[j + 1]["topic"]) == _key(shots[i]["topic"]) and shots[j + 1].get("subject") == shots[i].get("subject"):
            j += 1
        on_file = known.find(things or [], shots[i]["topic"]) if shots[i]["topic"] else None
        if shots[i]["topic"] and j - i + 1 < BLOCK_MIN_SHOTS and not (on_file and on_file.get("seen")):  # footage on file is worth even one shot
            for s in shots[i:j + 1]:
                s["topic"] = s["group"] = s["looks"] = ""
        elif shots[i]["topic"]:
            for s in shots[i:j + 1]:   # one spelling, one group, through the whole run
                s["topic"], s["group"], s["looks"] = shots[i]["topic"], shots[i]["group"], shots[i]["looks"]
        i = j + 1
    return blocks(shots)


def hold(shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The plan with each block's shots joined into longer ones of about BLOCK_SHOT_SECONDS, so the thing being
    explained stays on screen while it is talked about. Cuts stay where shots already ended; other shots are untouched."""
    out: list[dict[str, Any]] = []
    i = 0
    while i < len(shots):
        j = i
        while shots[i].get("topic") and j + 1 < len(shots) and shots[j + 1].get("topic") and _key(shots[j + 1]["topic"]) == _key(shots[i]["topic"])                 and shots[j + 1].get("subject") == shots[i].get("subject"):
            j += 1
        run = shots[i:j + 1]
        n = min(len(run), max(1, round((run[-1]["end"] - run[0]["start"]) / BLOCK_SHOT_SECONDS)))
        if len(run) > 1 and n < len(run):
            ends, last = [], -1   # for each joined shot, the shot of the run that ends nearest its even share
            for m in range(1, n + 1):
                want = run[0]["start"] + (run[-1]["end"] - run[0]["start"]) * m / n
                k = min(range(last + 1, len(run) - (n - m)), key=lambda q: abs(run[q]["end"] - want))
                ends.append(k)
                last = k
            first = 0
            for k in ends:
                out.append(dict(run[first], end=run[k]["end"], words=" ".join(x["words"] for x in run[first:k + 1] if x.get("words"))))
                first = k + 1
        else:
            out += run
        i = j + 1
    return out


def own_things(rows: list[dict[str, Any]], things: Optional[list[dict[str, Any]]], main: str) -> None:
    """A "game" the planner named that is really a thing of the main game (a class called Shadow, searched for as a
    game, brings back Assassin's Creed Shadows) goes back to the main game, with the thing as its topic. In place."""
    from . import things as known
    if not things or not _named(_clean(main, 80)):
        return
    for r in rows:
        name = _clean(r.get("subject"), 80)
        hit = known.find(things, name) if name and not same_subject(name, main) else None
        if hit:
            r["subject"], r["type"], r["search"] = main, "game", ""
            if not _clean(r.get("topic"), 80):
                r["topic"], r["group"] = hit["name"], hit["group"]


def mentions(shots: list[dict[str, Any]], things: Optional[list[dict[str, Any]]], main: str) -> None:
    """A shot of the main game whose words name a thing that has footage on file takes that thing as its topic, even
    when the planner let it pass: "the new Death Summary screen" is one shot, and the screen is on file. Only names
    of two words or more, or one long word, count: "shop" and "trade" are said about anything. In place."""
    def words(text: str) -> list[str]:
        return "".join(c if c.isalnum() else " " for c in text.casefold()).split()
    names = []
    for t in things or []:
        if t.get("seen"):
            for n in [t["name"]] + t["also"]:
                w = words(n)
                if len(w) >= 2 or (w and len(w[0]) >= 9):
                    names.append((w, t))
    for s in shots:
        if s.get("topic") or s.get("clip") or s.get("subject") != main:
            continue
        said = words(s.get("words") or "")
        hit = next((t for w, t in names if any(said[k:k + len(w)] == w for k in range(len(said) - len(w) + 1))), None)
        if hit:
            s["topic"], s["group"] = hit["name"], hit["group"]


def blocks(shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The blocks of a settled plan, each topic of each game once, in order of appearance."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for n, s in enumerate(shots):
        if s.get("topic"):
            out.setdefault((s.get("subject") or "", _key(s["topic"])), {"topic": s["topic"], "group": s.get("group") or "", "looks": s.get("looks") or "",
                                                                     "subject": s.get("subject") or "", "shots": []})["shots"].append(n)
    return list(out.values())


def plan(title: str, shots: list[dict[str, Any]], model: str, games: Optional[dict[str, Any]] = None, things: Optional[list[dict[str, Any]]] = None,
         notes: str = "") -> dict[str, Any]:
    """Ask the model what each shot is about and should show. It gets the whole script, so that "it" and "the sequel"
    can be resolved. Returns {"game", "shots": [{"what", "kind", "subject", "type", "search"}], "cost", ...}."""
    beats: dict[int, list[str]] = {}
    for s in shots:
        beats.setdefault(s.get("chunk", 0), []).append(s["words"])
    task = {"source_title": title, "script": "\n\n".join(" ".join(w for w in words if w) for _c, words in sorted(beats.items())),
            "shots": [{"n": i + 1, "seconds": round(s["end"] - s["start"], 1), "words": s["words"]} for i, s in enumerate(shots)]}
    told = game_roles.brief(games)
    if told:
        task["games"] = told
    if things:
        task["things"] = [{"name": t["name"], "group": t["group"], "also": t["also"], "looks": t["what"]} for t in things]
    if notes:
        task["notes"] = notes
    reply = openrouter.chat({"model": model, "temperature": 0.3, "messages": [
        {"role": "system", "content": PROMPT + (GAMES_RULE if told else "") + (THINGS_RULE if things else "") + (NOTES_RULE if notes else "")}, {"role": "user", "content": json.dumps(task, ensure_ascii=False)}]})
    return dict(parse(reply["text"], len(shots)), cost=reply["cost"], tokens_in=reply["tokens_in"], tokens_out=reply["tokens_out"])


def with_roles(about: list[dict[str, str]], cells: list[dict[str, Any]], main: str, games: Optional[dict[str, Any]]) -> tuple[list[dict[str, str]], str]:
    """Put each shot's role on it ("role": main, list, comparison, mention or "") from the games on record, and make
    the record count: its main game is the Short's main subject when a shot is about it, and a game it calls a
    passing mention that holds under MENTION_SECONDS goes back to the main game. No record: nothing changes."""
    if not games:
        return [dict(a, role="") for a in about], main
    named = next((a["subject"] for a in about if game_roles.role_of(a["subject"], games) == "main"), "")
    main = named or main
    held: Counter[str] = Counter()
    for a, c in zip(about, cells):
        held[a["subject"]] += float(c["end"]) - float(c["start"])
    home = next((a for a in about if a["subject"] == main), None)
    out = []
    for a in about:
        role = game_roles.role_of(a["subject"], games)
        if role == "mention" and home is not None and held[a["subject"]] < game_roles.MENTION_SECONDS:
            a, role = dict(home), "main"
        out.append(dict(a, role=role))
    return out, main


def build(title: str, chunks: list[dict[str, float]], texts: list[str], total: float, model: str,
          planner: Optional[Planner] = None, games: Optional[dict[str, Any]] = None, things: Optional[list[dict[str, Any]]] = None,
          notes: str = "") -> dict[str, Any]:
    """The whole shot plan: {"game", "subjects", "cost", "shots": [...]}. Each shot has start, end, what, kind, words,
    chunk, its own subject (`subject`, `subject_kind`, `search`), the Short's main subject (`game`) and the fields
    later stages fill in (source, credit, missing, file, at). `subjects` lists the subject names in order of appearance."""
    cells = grid(chunks, texts, total)
    if not cells:
        raise openrouter.ModelError("The voice track has no chunk timings, so shots cannot be planned.")
    got = planner(title, cells, model) if planner else plan(title, cells, model, games, things, notes)
    own_things(got["shots"], things, (games or {}).get("main") or got.get("game") or "")
    about, main = settle(got["shots"], cells, (games or {}).get("main") or got.get("game") or "")
    about, main = with_roles(about, cells, main, games)
    shots = []
    for cell, s, sub in zip(cells, got["shots"], about):
        shots.append({"start": cell["start"], "end": cell["end"], "what": s["what"], "kind": s["kind"], "words": cell["words"],
                      "chunk": cell["chunk"], "game": main, "subject": sub["subject"], "subject_kind": sub["kind"], "search": sub["search"], "role": sub["role"],
                      "topic": s.get("topic") or "", "group": s.get("group") or "",
                      "source": "Not found yet", "credit": None, "missing": False, "file": None, "at": None})
    mentions(shots, things, main)
    set_blocks(shots, things)
    shots = hold(shots)
    found = blocks(shots)
    return {"game": main, "subjects": list(dict.fromkeys(s["subject"] for s in shots)), "cost": float(got.get("cost") or 0.0), "shots": shots, "blocks": found}
