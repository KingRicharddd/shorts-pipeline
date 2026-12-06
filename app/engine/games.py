"""Which game a Short is about, and what every other game named in it is there for.

Asked once, at the Shot plan, as a small text-only request of its own, about OUR script (the words that are voiced),
not the source's transcript: the rewrite adds researched context, and a comparison it brought in needs footage as
much as one the source made. The answer is kept on the breakdown as `games`:

    {"main": "Grand Theft Auto VI", "format": "single" | "list" | "comparison",
     "others": [{"title": "Grand Theft Auto V", "role": "list" | "comparison" | "mention", "point": "what it is named for"}]}

- "list": the Short goes through several games, one after another (the games of a month, a top five). Each is a
  subject of its own and there may be no main game.
- "comparison": the game is brought in to set something beside the main game (its frame rate, its launch, a feature).
  That passage must show footage of the compared game that fits the point, not more of the main game.
- "mention": named in passing (the maker's last game, a series name). The picture stays on the main game.

The Shot plan is given this (shots.plan), and `roles` puts each shot's role on it afterwards, so the footage search
and the card can tell a comparison that got its own footage from one that did not. A Short for which the question
cannot be answered is planned exactly as before: this never fails a stage.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from . import openrouter

DEFAULT_MODEL = "google/gemini-3.1-flash-lite"
ROLES = ("list", "comparison", "mention")
FORMATS = ("single", "list", "comparison")
MOST_OTHERS = 12
MENTION_SECONDS = 4.0   # a game only mentioned in passing that holds less than this of a Short stays on the main game

PROMPT = """You get the source title and the full script of a short gaming video. Work out which video games it names and what each one is there for.

Reply with JSON only, no code fence:
{"main": "the exact official title of the one game the video is mainly about, or \\"\\" when it is not mainly about one game",
 "format": "single | list | comparison",
 "others": [{"title": "exact official title", "role": "list | comparison | mention", "point": "what this game is named for, 3 to 12 words"}]}

Rules:
- Only real video games count: not consoles, companies, studios, people, shows or films.
- Use each game's exact official title ("Grand Theft Auto VI", not "GTA 6").
- "format" is "list" when the video goes through several games one after another (the releases of a month, a top five): then "main" is "" unless one game clearly gets most of the time, and every game on the list is in "others" with role "list".
- "format" is "comparison" when the video is about one game and sets another game beside it to make its point; otherwise "single".
- role "comparison": the video stops to talk about this other game, to compare it with the main one. "point" says what is compared ("ran at 60 frames per second on the same consoles").
- role "mention": the game is only named in passing and nothing is said about it.
- "others" is [] when no other game is named. Never list the main game in "others"."""


def _clean(v: Any, limit: int) -> str:
    return " ".join(str(v or "").split())[:limit]


def parse(text: str) -> dict[str, Any]:
    """The model's reply -> a clean `games` record. Raises ModelError when it is not the shape asked for."""
    from . import shots  # same_subject: one name per game, however it was spelt
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        raw = json.loads(t)
    except ValueError:
        raise openrouter.ModelError("The model's answer about the games in this Short was not in the expected format.") from None
    if not isinstance(raw, dict) or not isinstance(raw.get("others", []), list):
        raise openrouter.ModelError("The model's answer about the games in this Short was not in the expected format.")
    main = _clean(raw.get("main"), 80)
    main = main if shots._named(main) else ""
    others: list[dict[str, str]] = []
    for row in raw.get("others") or []:
        if not isinstance(row, dict):
            continue
        title = _clean(row.get("title"), 80)
        role = str(row.get("role") or "").strip().lower()
        if not shots._named(title) or role not in ROLES:
            continue
        if (main and shots.same_subject(title, main)) or any(shots.same_subject(title, o["title"]) for o in others):
            continue
        others.append({"title": title, "role": role, "point": _clean(row.get("point"), 120)})
    others = others[:MOST_OTHERS]
    said = str(raw.get("format") or "").strip().lower()
    listed = sum(1 for o in others if o["role"] == "list")
    compared = any(o["role"] == "comparison" for o in others)
    # The format follows what was actually listed: a "list" with one game on it is not one.
    fmt = "list" if (said == "list" and listed >= 2) or (not main and listed >= 2) else "comparison" if compared and main else "single"
    if not main and not others:
        raise openrouter.ModelError("The model named no game for this Short.")
    return {"main": main, "format": fmt, "others": others}


def ask(title: str, transcript: list[dict[str, Any]], model: str = DEFAULT_MODEL) -> dict[str, Any]:
    """One paid request. Returns {"games", "cost", "tokens_in", "tokens_out"}. Raises ModelError in plain words."""
    said = " ".join(r["text"] for r in transcript)
    reply = openrouter.chat({"model": model, "temperature": 0, "messages": [
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": json.dumps({"title": title, "transcript": said}, ensure_ascii=False)}]})
    return {"games": parse(reply["text"]), "cost": reply["cost"], "tokens_in": reply["tokens_in"], "tokens_out": reply["tokens_out"]}


def find(b: dict[str, Any], title: str, model: str, base: dict[str, Any]) -> list[str]:
    """Ask what the games in a breakdown are there for and keep the answer on it as `games` (two goes). The cost is
    added to `base`. Never fails a breakdown: when the answer cannot be had the breakdown has no `games` and the
    Short is planned as it always was. Returns notes in plain words."""
    why = ""
    for _attempt in (1, 2):
        try:
            got = ask(title, b["transcript"], model)
        except openrouter.ModelError as e:
            why = str(e)
            if not e.retry:
                break
            continue
        base["cost"] += got["cost"]
        base["tokens_in"] += got["tokens_in"]
        base["tokens_out"] += got["tokens_out"]
        b["games"] = got["games"]
        return [line(got["games"])]
    return [f"Could not work out which game is the main one and what the others are named for, so the shot plan decides by itself. {why}"]


def line(g: Optional[dict[str, Any]]) -> str:
    """A `games` record as one sentence, for the log and the job panel. "" when there is none."""
    if not g:
        return ""
    by = {r: [o for o in g.get("others") or [] if o["role"] == r] for r in ROLES}
    parts = [f"Main game: {g['main']}." if g.get("main") else "No single main game."]
    if by["list"]:
        parts.append("On the list: " + ", ".join(o["title"] for o in by["list"]) + ".")
    if by["comparison"]:
        parts.append("Compared with: " + "; ".join(o["title"] + (f" ({o['point']})" if o["point"] else "") for o in by["comparison"]) + ".")
    if by["mention"]:
        parts.append("Only mentioned: " + ", ".join(o["title"] for o in by["mention"]) + ".")
    return " ".join(parts)


def role_of(subject: str, g: Optional[dict[str, Any]]) -> str:
    """What a shot's subject is in this Short: "main", "list", "comparison", "mention", or "" when it is not one of
    the games on record (or there is no record)."""
    from . import shots
    if not g or not subject:
        return ""
    if g.get("main") and shots.same_subject(subject, g["main"]):
        return "main"
    return next((o["role"] for o in g.get("others") or [] if shots.same_subject(subject, o["title"])), "")


def brief(g: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """What the shot planner is told. None when there is nothing to tell."""
    if not g:
        return None
    return {"main_game": g.get("main") or "", "format": g.get("format") or "single",
            "other_games": [{"title": o["title"], "role": o["role"], "point": o["point"]} for o in g.get("others") or []]}
