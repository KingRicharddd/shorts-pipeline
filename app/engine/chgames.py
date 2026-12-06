"""Which games a creator covers, and which of them Shorts are taken from.

A creator who covers several games gets a list of them, kept on the channel row as JSON (`channels.games`):

    {"all": true, "other": true, "scanned": "2026-12-04 17:30", "cost": 0.0004,
     "list": [{"title": "Path of Exile 2", "on": true, "new": false}],
     "videos": {"<video id>": "Path of Exile 2", "<video id>": ""}}

- "all": every Short is taken, whatever its game, including games that turn up later. This is how a channel starts,
  so a channel nobody has opened behaves exactly as before.
- With "all" off, only Shorts about a game that is "on" are offered. "other" covers the Shorts that are about no one
  game (general news, a list of several). A game first seen after "all" was turned off is added off and marked "new",
  for the user to decide; it never switches itself on.
- "videos" remembers what each Short was found to be about ("" = no one game), so no Short is asked about twice.

The list comes from one small text-only request about the titles and descriptions in the channel's Shorts feed (its
latest fifteen): `ask`. A Short whose game could not be worked out is let through: a wrong offer costs a click, a
missed over-performer costs a video.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

from . import openrouter

DEFAULT_MODEL = "google/gemini-3.1-flash-lite"
KEPT_VIDEOS = 120     # Shorts remembered per channel; the feed holds fifteen
MOST_GAMES = 40

PROMPT = """You get a list of short gaming videos from one YouTube channel, each with an id, a title and the start of its description. For each, name the one video game it is about.

Reply with JSON only, no code fence: {"<id>": "exact official title of the game", ...} with one entry for every id.

Rules:
- Use each game's exact official title ("Path of Exile 2", not "PoE 2"; "Grand Theft Auto VI", not "GTA 6"), and the same spelling every time the same game comes up.
- Hashtags and the description count as much as the title.
- An abbreviation or a number still names its game: "PoE 1" is "Path of Exile", "D4" is "Diablo IV".
- Use "" when the video is not about one game: general news, several games at once, hardware, or you cannot tell.
- Only real video games count: not consoles, companies, studios, people, shows or films."""


def blank() -> dict[str, Any]:
    return {"all": True, "other": True, "scanned": None, "cost": 0.0, "list": [], "videos": {}}


def _same(a: str, b: str) -> bool:
    from . import shots  # one name per game, however it was spelt
    return a.casefold() == b.casefold() or shots.same_subject(a, b)


def read(text: Any) -> dict[str, Any]:
    """The record kept on a channel row, whatever state it is in. Never raises."""
    rec = blank()
    try:
        raw = json.loads(text) if isinstance(text, str) and text else {}
    except ValueError:
        raw = {}
    if not isinstance(raw, dict):
        return rec
    rec["all"] = raw.get("all") is not False
    rec["other"] = raw.get("other") is not False
    rec["scanned"] = raw.get("scanned") if isinstance(raw.get("scanned"), str) else None
    try:
        rec["cost"] = round(float(raw.get("cost") or 0.0), 6)
    except (TypeError, ValueError):
        pass
    for g in raw.get("list") or []:
        if isinstance(g, dict) and isinstance(g.get("title"), str) and g["title"].strip():
            rec["list"].append({"title": g["title"].strip()[:120], "on": g.get("on") is not False, "new": g.get("new") is True})
    vids = raw.get("videos")
    if isinstance(vids, dict):
        rec["videos"] = {str(k): str(v) for k, v in vids.items() if isinstance(v, str)}
    return rec


def write(rec: dict[str, Any]) -> str:
    return json.dumps(rec, ensure_ascii=False)


def public(rec: dict[str, Any]) -> dict[str, Any]:
    """What the interface is told: everything but the per-video memory."""
    return {"all": rec["all"], "other": rec["other"], "scanned": rec["scanned"], "list": [dict(g) for g in rec["list"]]}


def filtering(rec: dict[str, Any]) -> bool:
    return not rec["all"]


def name_of(rec: dict[str, Any], game: str) -> str:
    """The list's own spelling of a game, or the game as given when it is not on the list."""
    return next((g["title"] for g in rec["list"] if _same(g["title"], game)), game)


def allowed(rec: dict[str, Any], game: Optional[str]) -> bool:
    """May a Short about this game be offered? None = nobody could say what it is about: let through."""
    if rec["all"] or game is None:
        return True
    if not game:
        return rec["other"]
    return any(g["on"] for g in rec["list"] if _same(g["title"], game))


def merge(rec: dict[str, Any], found: dict[str, str], when: Optional[str] = None, cost: float = 0.0) -> list[str]:
    """Add what a scan found (video id -> game, "" = no one game) to the record. Returns the games that are new to
    the list. `when` is set by a scan of the channel's games asked for by the user, not by the routine check."""
    added: list[str] = []
    for vid, game in found.items():
        game = " ".join(str(game or "").split())[:120]
        if game:
            had = next((g for g in rec["list"] if _same(g["title"], game)), None)
            if had is None and len(rec["list"]) < MOST_GAMES:
                rec["list"].append({"title": game, "on": bool(rec["all"]), "new": not rec["all"]})
                added.append(game)
            game = name_of(rec, game)
        rec["videos"][str(vid)] = game
    if len(rec["videos"]) > KEPT_VIDEOS:
        rec["videos"] = dict(list(rec["videos"].items())[-KEPT_VIDEOS:])
    if when:
        rec["scanned"] = when
    rec["cost"] = round(rec["cost"] + cost, 6)
    return added


def choose(rec: dict[str, Any], body: Any) -> None:
    """Apply what the user set in the pop-up: {"all"?: bool, "other"?: bool, "games"?: {"<title>": bool}}.
    Raises ValueError in plain words when the body is not that."""
    if not isinstance(body, dict):
        raise ValueError("Expected the games to turn on or off.")
    for k in ("all", "other"):
        if k in body:
            if not isinstance(body[k], bool):
                raise ValueError(f"{k} must be true or false.")
            rec[k] = body[k]
    games = body.get("games")
    if games is not None:
        if not isinstance(games, dict) or not all(isinstance(v, bool) for v in games.values()):
            raise ValueError("games must say true or false for each title.")
        for title, on in games.items():
            hit = next((g for g in rec["list"] if g["title"] == title), None)
            if hit is None:
                raise ValueError(f"{title} is not on this channel's list.")
            hit["on"] = on
            hit["new"] = False
    if "all" in body or games is not None:
        for g in rec["list"]:   # the user has seen the list: nothing on it is news any more
            g["new"] = False
        if rec["all"]:
            for g in rec["list"]:
                g["on"] = True


def parse(text: str, ids: Iterable[str]) -> dict[str, str]:
    """The model's reply -> {video id: game or ""} for the ids asked about. Raises ModelError when it is not JSON."""
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        raw = json.loads(t)
    except ValueError:
        raise openrouter.ModelError("The model did not answer in the form asked for, so the games could not be read.") from None
    if not isinstance(raw, dict):
        raise openrouter.ModelError("The model did not answer in the form asked for, so the games could not be read.")
    out: dict[str, str] = {}
    for i in ids:
        v = raw.get(i)
        if isinstance(v, str):
            out[i] = " ".join(v.split())[:120]
    return out


def ask(shorts: list[Any], model: str = DEFAULT_MODEL) -> dict[str, Any]:
    """One paid request (a fraction of a cent) about `scan.Short`s. Returns {"games": {video id: game or ""}, "cost"}.
    A Short the model left out is not in the answer. Raises ModelError in plain words."""
    if not shorts:
        return {"games": {}, "cost": 0.0}
    rows = [{"id": s.video_id, "title": s.title, "description": getattr(s, "about", "")[:300]} for s in shorts]
    reply = openrouter.chat({"model": model, "temperature": 0, "messages": [
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": json.dumps(rows, ensure_ascii=False)}]})
    return {"games": parse(reply["text"], [r["id"] for r in rows]), "cost": float(reply.get("cost") or 0.0)}
