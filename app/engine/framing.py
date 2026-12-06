"""Framing: where across its footage each shot's picture should sit.

The Short shows an upright strip of a wide picture: about 37% of a 16:9 frame's width. Gameplay is composed around
the middle, so the middle is right for it. Trailers and cinematics are composed on the thirds: the face or the action
is often off to one side, and a strip cut from the middle shows half a face or the empty side of the frame. So every
shot that is not gameplay gets a `focus_x`: where across the footage (0 = left edge, 1 = right) its strip is centred.

Two looks, both by the vision model that describes the footage (the model is the detector; nothing is installed):
  1. Per scene, when a source is described (match.py): the kind of picture (`framing`) and where its main subjects
     are, from the whole wide frame. Kept with the scene list, so it is paid for once per trailer.
  2. Per placed shot (`apply`, at the end of the Footage stage): a subject moves inside two seconds, and a shot is
     seldom the scene's middle. Three frames of the shot's own stretch (near its start, its middle, near its end)
     are looked at, and the strip is put where it holds the subject across all three (`hold`). Shots on gameplay
     are not looked at: they stay centred.

The position is asked for as the subject's left and right edges, not as one number: measured on 50 scenes of five
trailers and 40 of five more (2026-12-02), "a number from 0 to 1", "which fifth" and a numbered ruler drawn on the
frame all drift to the middle for a subject that is off to one side; edges do not (see the README).

Nothing here can fail a job: any trouble is logged and the shots keep the framing they had (the middle, at worst).
"""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from typing import Any, Callable, Optional

from . import assemble, footage, openrouter
from .openrouter import ModelError

KINDS = ("gameplay", "subject", "unknown")
MAX_BOXES = 3             # subjects kept per frame, the most important first
FRAMES_PER_SHOT = 3       # near the start, the middle, near the end of the shot's own stretch
EDGE = 0.12               # how far inside the shot's ends the first and last look are, as a share of its length
BATCH = 48                # frames per request: 16 shots
ROOM = 0.9                # of the strip's width that a subject may fill before it counts as too wide to hold whole

LOOK_PROMPT = """You are helping crop wide footage of {logged} to an upright strip. You get numbered frames; each is the whole wide picture.

For every frame say what kind of picture it is and where its subjects are.

Reply with JSON only, no code fence:
{{"frames": [{{"n": 1, "framing": "subject", "subjects": [[310, 540]]}}]}}

Rules:
- One entry per frame, same numbering, same count.
{rules}"""

# Shared with the scene log in match.py, so a scene and a shot are judged by the same words.
RULES = """- "framing": "gameplay" when the frame is play in progress: a HUD, menus, health bars, a note highway, a map, or a play view from behind or above the character. "subject" when it is a composed shot of a face, a character, an object or a clear action the viewer is meant to look at, as in a cinematic or a live-action shot. "unknown" when there is nothing in particular to look at (an empty landscape, smoke, a blur).
- "subjects": for a "subject" frame, up to 3 things the viewer is meant to look at, the most important first, each as its [left edge, right edge] across the frame, from 0 (the frame's left edge) to 1000 (its right edge). One entry is ONE face, ONE character or ONE object, never a box around several. For a person or character seen close, give the edges of the head. Put the largest or nearest face first. An empty list for "gameplay" and "unknown"."""

Ask = Callable[[dict[str, Any]], dict[str, Any]]      # openrouter.chat, or a fake in tests
Snap = Callable[[Path, float, Optional[str]], bytes]  # one JPEG of the whole picture at a time (match.snap)
Look = Callable[[str, list[bytes]], dict[str, Any]]   # (what the footage is of, frames) -> {"frames": [{"framing", "boxes"}], "cost"}


# -- reading what the model said ---------------------------------------------------------------------
def kind_of(v: Any) -> str:
    return v if v in KINDS else "unknown"


def boxes_of(v: Any, scale: float = 1000.0) -> list[tuple[float, float]]:
    """The subjects of a frame as (left, right) pairs from 0 to 1, as many as can be read. The model writes them from
    0 to 1000 (`scale`; a saved scene list holds them from 0 to 1). Anything that is not a pair of numbers is
    dropped, never an error: a subject not known is a picture left in the middle, which is where it was before."""
    out: list[tuple[float, float]] = []
    for b in v if isinstance(v, list) else []:
        if not isinstance(b, (list, tuple)) or len(b) != 2 or any(isinstance(x, bool) or not isinstance(x, (int, float)) or x != x for x in b):
            continue
        lo, hi = sorted(min(1.0, max(0.0, float(x) / scale)) for x in b)
        if hi - lo >= 0.005:
            out.append((round(lo, 3), round(hi, 3)))
    return out[:MAX_BOXES]


def parse_frames(text: str, count: int) -> list[dict[str, Any]]:
    """The model's answer -> per frame {"framing", "boxes"} in frame order. Raises ModelError unless every frame is
    there once."""
    try:
        raw = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))
    except ValueError:
        raise ModelError("The model's answer was not in the expected format.") from None
    rows = raw.get("frames") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise ModelError("The model's frame list was not in the expected format.")
    got: dict[int, dict[str, Any]] = {}
    for r in rows:
        n = r.get("n") if isinstance(r, dict) else None
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= count or n in got:
            raise ModelError("The model's frame list had a frame missing, repeated or out of range.")
        kind = kind_of(r.get("framing"))
        got[n] = {"framing": kind, "boxes": boxes_of(r.get("subjects")) if kind == "subject" else []}
    if len(got) != count:
        raise ModelError(f"The model's frame list did not cover all {count} frames.")
    return [got[n] for n in range(1, count + 1)]


# -- where the strip goes ----------------------------------------------------------------------------
def aim(boxes: list[tuple[float, float]], share: float) -> Optional[float]:
    """Where to centre a strip `share` of the picture wide so that it shows the subjects: `boxes` are their (left,
    right) edges from 0 to 1, the most important first. The first is always kept whole (centred, when it is wider
    than the strip); each further one is taken in only if the strip can still hold everything taken so far. The
    strip is then centred on what it holds, as far as holding it allows, and kept inside the picture.
    None when there is no subject, or the whole picture shows anyway."""
    if not boxes or share >= 0.999:
        return None
    if in_a_row(boxes):
        boxes = [row_pick(boxes, share)]
    lo, hi = boxes[0]
    if hi - lo >= share * ROOM:
        return assemble.settle_focus((lo + hi) / 2, share)
    left_min, left_max = hi - share, lo          # where the strip's left edge may be for the first to fit
    for a, b in boxes[1:]:
        low, high = max(left_min, b - share), min(left_max, a)
        if low <= high and max(hi, b) - min(lo, a) <= share * ROOM:
            left_min, left_max, lo, hi = low, high, min(lo, a), max(hi, b)
    left = min(left_max, max(left_min, (lo + hi) / 2 - share / 2))
    return assemble.settle_focus(left + share / 2, share)


def in_a_row(boxes: list[tuple[float, float]]) -> bool:
    """True when three subjects were listed simply from left to right (or right to left): a row of people, where
    the model reads along the row and its "most important first" says nothing (measured 2026-12-02: three of three
    such frames; a strip locked on the first showed the end of the row, not its middle)."""
    lefts = [a for a, _ in boxes]
    return len(boxes) >= 3 and (lefts == sorted(lefts) or lefts == sorted(lefts, reverse=True))


def row_pick(boxes: list[tuple[float, float]], share: float) -> tuple[float, float]:
    """Of a row of subjects, the run of neighbours to show, as one box: as many as the strip holds whole, and of
    the runs that long the one nearest the middle of the picture."""
    row = sorted(boxes)
    runs = [row[i:j] for i in range(len(row)) for j in range(i + 1, len(row) + 1)]
    fits = [r for r in runs if r[-1][1] - r[0][0] <= share * ROOM] or [[b] for b in row]
    most = max(len(r) for r in fits)
    best = min((r for r in fits if len(r) == most), key=lambda r: abs((r[0][0] + r[-1][1]) / 2 - 0.5))
    return best[0][0], best[-1][1]


def hold(frames: list[list[tuple[float, float]]], share: float) -> Optional[float]:
    """`aim` for a shot looked at several times (start, middle, end): the place that keeps its main subject in the
    strip the whole time. `frames` holds each look's boxes; a look that found no subject says nothing.

    When the subject stays within one strip's width, the strip covers everywhere it was. When it does not (it
    crosses the frame), the two looks next to each other that sit closest together win, because that is where it
    spends the longest; if even those are too far apart the middle look decides. The picture is never panned: a
    crop that moves needs the subject found on every frame, and three looks cannot say where it is in between."""
    seen = [f for f in frames if f]
    if not seen or share >= 0.999:
        return None
    mains = [f[0] for f in seen]
    span = lambda group: (min(a for a, _ in group), max(b for _, b in group))
    width = lambda group: span(group)[1] - span(group)[0]
    others = [b for f in seen for b in f[1:]]
    if len(mains) == 1 or width(mains) <= share * ROOM:
        return aim([span(mains)] + others, share)
    pairs = [mains[k:k + 2] for k in range(len(mains) - 1)]
    best = min(pairs, key=width)
    if width(best) <= share * ROOM:
        return aim([span(best)], share)
    return aim([mains[len(mains) // 2]], share)


def kind_over(kinds: list[str]) -> str:
    """What kind of picture a shot is, from its looks: gameplay when most of them are, a subject when any shows one."""
    if sum(k == "gameplay" for k in kinds) * 2 > len(kinds):
        return "gameplay"
    return "subject" if "subject" in kinds else "unknown"


# -- looking ------------------------------------------------------------------------------------------
def look(logged: str, frames: list[bytes], model: str, ask: Optional[Ask] = None) -> dict[str, Any]:
    """Ask the model about a list of whole-picture frames: {"frames": [{"framing", "boxes"}], "cost"}. `logged` is
    what the footage is of, as the scene log says it ("the video game ..."). A batch answered badly gets one more go;
    a second bad answer raises ModelError (carrying what the attempts cost)."""
    ask = ask or openrouter.chat
    out: list[dict[str, Any]] = []
    cost = 0.0
    for lo in range(0, len(frames), BATCH):
        part = frames[lo:lo + BATCH]
        content: list[dict[str, Any]] = [{"type": "text", "text": LOOK_PROMPT.format(logged=logged, rules=RULES)}]
        for n, jpeg in enumerate(part, 1):
            content += [{"type": "text", "text": f"Frame {n}:"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")}}]
        why = ""
        for _attempt in (1, 2):
            reply = ask({"model": model, "temperature": 0, "messages": [{"role": "user", "content": content}]})
            cost += reply["cost"]
            try:
                out += parse_frames(reply["text"], len(part))
                break
            except ModelError as e:
                why = str(e)
        else:
            e = ModelError(why)
            e.cost = cost  # type: ignore[attr-defined]
            raise e
    return {"frames": out, "cost": cost}


# What a played clip (clips.py) is called in the prompt: it is someone's recording, not the game the Short is about.
CLIP_ABOUT = "a recording played inside a gaming news video (a person speaking, a stage, a broadcast or a game)"


def look_times(at: float, seconds: float) -> list[float]:
    """When in the footage a shot starting at `at` and lasting `seconds` is looked at: near its start, its middle,
    near its end. Not the very first and last frames, which sit against the cuts on either side."""
    return [round(at + seconds * share, 2) for share in (EDGE, 0.5, 1 - EDGE)][:FRAMES_PER_SHOT]


def share_of(shot: dict[str, Any]) -> float:
    """How much of a shot's footage the Short shows across (assemble.visible_share); 1.0 when it cannot be told,
    which reads as nothing to slide."""
    size = footage.picture_size(shot.get("file"), shot.get("crop")) if shot.get("file") else None
    return assemble.visible_share(*size) if size else 1.0


def from_scene(shot: dict[str, Any], scenes: Optional[list[dict[str, Any]]]) -> Optional[dict[str, Any]]:
    """The described scene a placed shot sits in (by the middle of its stretch), or None."""
    if not scenes or not isinstance(shot.get("at"), (int, float)):
        return None
    mid = shot["at"] + (shot["end"] - shot["start"]) / 2
    return next((s for s in scenes if s["start"] <= mid <= s["end"]), None)


def apply(shots: list[dict[str, Any]], scenes_of: Callable[[dict[str, Any]], Optional[list[dict[str, Any]]]], log: Callable[[str], None], *,
          looker: Optional[Look] = None, snapper: Optional[Snap] = None, about: Optional[Callable[[dict[str, Any]], str]] = None,
          only: Optional[set[int]] = None) -> dict[str, Any]:
    """Frame the placed shots: {"shots": the shots, each with `framing` and `focus_x` where they could be told,
    "cost", "looked": how many shots the model looked at, "frames": how many frames that took}.

    `scenes_of(shot)` gives the saved scene list of the shot's footage (match.load) or None. A shot first takes its
    scene's kind and place. Then, with a `looker`, every shot that is not known to be gameplay and has room to
    slide is looked at over its own stretch (`look_times`), all shots in as few requests as fit (one for a Short
    of up to 16 such shots), and `hold` decides. Shots whose looks fail keep what the scene said.
    `about(shot)` is what its footage is of, for the prompt. `only` limits the looking to those shot numbers
    (from 0); the others are returned as they came. A shot with no footage, or on footage that shows whole across
    (an upright clip), is left alone: there is nothing to slide."""
    out = [dict(s) for s in shots]
    todo: list[tuple[int, float]] = []
    for i, s in enumerate(out):
        if (only is not None and i not in only) or s.get("missing") or not s.get("file") or not isinstance(s.get("at"), (int, float)):
            continue
        share = share_of(s)
        scene = from_scene(s, scenes_of(s))
        if scene and scene.get("framing") in ("gameplay", "subject"):
            s["framing"] = scene["framing"]
            s["focus_x"] = assemble.settle_focus(assemble.focus_of(scene), share) if scene["framing"] == "subject" else None
        if share < 0.999 and s.get("framing") != "gameplay":
            todo.append((i, share))
    cost, frames_sent, looked = 0.0, 0, 0
    if looker and snapper and todo:
        groups: dict[str, list[tuple[int, float]]] = {}
        for i, share in todo:   # one request per kind of footage ("the video game X"), so the prompt can name it
            groups.setdefault(about(out[i]) if about else "a video game", []).append((i, share))
        for logged, members in groups.items():
            try:
                jpegs = [snapper(Path(out[i]["file"]), t, out[i].get("crop")) for i, _ in members for t in look_times(out[i]["at"], out[i]["end"] - out[i]["start"])]
                got = looker(logged, jpegs)
            except (ModelError, footage.FootageError, OSError) as e:
                cost += getattr(e, "cost", 0.0)
                log(f"The framing of {len(members)} shots was not checked over their length, so they keep where their scene put them: {e}")
                continue
            cost += got.get("cost") or 0.0
            frames_sent += len(jpegs)
            seen = got.get("frames") or []
            for k, (i, share) in enumerate(members):
                mine = seen[k * FRAMES_PER_SHOT:(k + 1) * FRAMES_PER_SHOT]
                if len(mine) < FRAMES_PER_SHOT:
                    continue
                looked += 1
                kind = kind_over([kind_of(f.get("framing")) for f in mine])
                out[i]["framing"] = kind
                out[i]["focus_x"] = hold([list(f.get("boxes") or []) for f in mine], share) if kind == "subject" else None
    return {"shots": out, "cost": cost, "looked": looked, "frames": frames_sent}
