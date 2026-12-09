"""Ideas for Shorts, taken from one longer video the user pasted the link of (owner, 2026-12-08).

A Short is remade from its own breakdown. A video of several minutes is not: it has no Short's pacing to keep and
usually holds more than one story. So a model watches it once and lists the separate stories in it, each as an idea
the user can pick: a title, what the Short would be about, the stretch of the video it comes from, the facts the
video states in that stretch, and whether that stretch shows the game itself or somebody talking. Each idea picked
becomes a job made from an idea (`jobs.idea`, see Engine.add_idea), which is researched and written fresh.

One paid request, the same way the Breakdown watches a Short: the YouTube address is handed to the model itself, so
nothing is downloaded. What comes back is checked in code (`read`): times inside the video, a stretch long enough to
be a story, no idea without a fact under it.

Plain functions, no engine state.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable

from . import openrouter

# Measured 2026-12-08 on one 14.6 minute news roundup (80,161 tokens in): gemini-3.1-flash-lite, the Breakdown's model,
# gave 3 thin ideas for $0.021, one of them a 41 s aside, with no names in them; gemini-3.8-flash gave 4 distinct stories
# with the people, figures and sources named for $0.072. The two disagreed on where a story sits (6:09 against 10:09),
# so the times are a pointer for the user, not something to cut by without looking.
MODEL = "google/gemini-3.8-flash"
LONGEST_SECONDS = 15 * 60 + 30   # the longest video that is watched for ideas (15 minutes, and a little grace)
MOST_IDEAS = 6
MOST_SAID = 8                    # facts kept under one idea
MIN_STRETCH = 20.0               # seconds of the video an idea must rest on: less is a remark, not a story
PICTURES = ("gameplay", "talking", "mixed")

PROMPT = """Watch and listen to all of this video. It is longer than a Short and may cover several separate things. Find the stories in it that would each make a good 75 second gaming Short on their own.

Reply with JSON only, no code fence, in exactly this shape:
{{"ideas": [{{
  "title": "a plain title for the Short, under 80 characters, naming the game, company or person",
  "pitch": "one or two sentences: what this Short is about and the angle it takes",
  "start": seconds, "end": seconds,
  "said": ["a fact the video states in that stretch, as one plain sentence with its names, numbers and dates"],
  "picture": "gameplay" or "talking" or "mixed"
}}]}}

Rules:
- At most {most} ideas, the strongest first. One idea when the whole video is one story. None ([]) when nothing in it would stand alone.
- Each idea is a different story: its own subject, not a second angle on the same one.
- "start" and "end" are where the video covers it, in seconds from the start of the video. They must come from the video, not guesses.
- "said" holds up to {said} facts the video really states there. Only what is said or shown, in neutral words: never the creator's opinions, jokes or insults, and nothing from your own memory.
- "picture" is what the screen mostly shows in that stretch: "gameplay" for the game itself or a trailer, "talking" for a person on camera, "mixed" for both."""


class IdeasError(Exception):
    """The video could not be watched for ideas. The message is in plain words."""


Chat = Callable[[dict[str, Any]], dict[str, Any]]


FOCUS = """

The editor gave a direction for this video. It decides what counts as an idea worth offering: offer only ideas that fit it, shaped the way it asks, and none ([]) when nothing in the video fits. It never adds facts: "said" still holds only what the video states.
The direction: """


def ask(model: str, video_id: str, chat: Chat, focus: str = "") -> dict[str, Any]:
    """One request: {"text", "cost", "tokens_in", "tokens_out"}. Raises ModelError. `focus` is the user's own
    direction for this video, when they gave one."""
    return chat({
        "model": model,
        "provider": {"only": ["google-ai-studio"]},  # the only route that accepts a YouTube link (see breakdown.ask_model)
        "temperature": 0.2,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": PROMPT.format(most=MOST_IDEAS, said=MOST_SAID) + (FOCUS + focus if focus else "")},
            {"type": "video_url", "video_url": {"url": "https://www.youtube.com/watch?v=" + video_id}},
        ]}],
    })


def _seconds(v: Any) -> Any:
    """A time as the model wrote it: a number of seconds, or "m:ss" / "h:mm:ss" (seen from the Breakdown model too)."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if v == v and abs(v) != float("inf") else None
    m = re.fullmatch(r"\s*(?:(\d+):)?(\d{1,2}):(\d{2}(?:\.\d+)?)\s*", v) if isinstance(v, str) else None
    return int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None


def _line(v: Any, most: int) -> str:
    return " ".join(v.split())[:most] if isinstance(v, str) else ""


def read(text: str, seconds: float) -> list[dict[str, Any]]:
    """The model's reply -> the ideas that stand: [{"title", "pitch", "start", "end", "said": [...], "picture"}], in
    the model's order, at most MOST_IDEAS. `seconds` is the video's real length. An idea is dropped when it has no
    title or pitch, no fact under it, times that are not inside the video, a stretch under MIN_STRETCH, or the same
    title as one before it. Raises IdeasError when the reply is not the shape asked for."""
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    m = re.search(r"\{.*\}", t, re.S)
    try:
        raw = json.loads(m.group(0) if m else t)
    except ValueError:
        raise IdeasError("The model's list of ideas was not in the expected format.") from None
    rows = raw.get("ideas") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise IdeasError("The model's list of ideas was not in the expected format.")
    out: list[dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        title, pitch = _line(r.get("title"), 100), _line(r.get("pitch"), 400)
        start, end = _seconds(r.get("start")), _seconds(r.get("end"))
        said = [s for s in (_line(x, 300) for x in (r.get("said") if isinstance(r.get("said"), list) else [])) if s]
        said = list(dict.fromkeys(said))[:MOST_SAID]
        if not title or not pitch or not said or start is None or end is None:
            continue
        start, end = max(0.0, start), min(end, seconds)
        if start >= seconds or end - start < MIN_STRETCH or any(title.lower() == o["title"].lower() for o in out):
            continue
        out.append({"title": title, "pitch": pitch, "start": round(start, 1), "end": round(end, 1), "said": said,
                    "picture": r.get("picture") if r.get("picture") in PICTURES else "mixed"})
    return out[:MOST_IDEAS]


def find(video_id: str, seconds: float, model: str, chat: Chat, focus: str = "") -> dict[str, Any]:
    """Watch one video for ideas: {"ideas": [...], "cost", "tokens_in", "tokens_out"}. A reply that cannot be read
    is asked for once more. Raises IdeasError in plain words (both costs on it as `cost`)."""
    cost = tokens_in = tokens_out = 0
    why = ""
    for _attempt in (1, 2):
        try:
            reply = ask(model, video_id, chat, focus)
        except openrouter.ModelError as e:
            err = IdeasError(f"The video could not be watched. {e}")
            err.cost = cost  # type: ignore[attr-defined]
            raise err from None
        cost, tokens_in, tokens_out = cost + float(reply.get("cost") or 0.0), tokens_in + int(reply.get("tokens_in") or 0), tokens_out + int(reply.get("tokens_out") or 0)
        try:
            return {"ideas": read(str(reply.get("text") or ""), seconds), "cost": cost, "tokens_in": tokens_in, "tokens_out": tokens_out}
        except IdeasError as e:
            why = str(e)
    err = IdeasError(why)
    err.cost = cost  # type: ignore[attr-defined]
    raise err


def text_of(idea: dict[str, Any]) -> str:
    """An idea as the words a job is made from: its title, then what it is about."""
    return f"{idea['title']}\n{idea['pitch']}"


def clock(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"
