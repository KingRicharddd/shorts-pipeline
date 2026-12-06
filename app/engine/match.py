"""Matching footage to the words: so the picture shows what is being said, not just the right game.

Two steps, both through a cheap model on OpenRouter:
  1. Describe each source once. The source is cut into scenes at its hard cuts, one frame is taken from the middle of
     each (the whole wide picture, so that a subject off to one side is seen) and the model says what each frame
     shows, what kind of picture it is and where its subjects are across it (framing.py turns that into where the
     Short's upright strip should sit). The list is kept as JSON beside the downloaded file, so a trailer is
     described once, ever.
  2. Match, once per subject of a job (a Short about one game has one). The model sees that subject's shots (the
     words spoken, the planned picture) and the scenes of that subject's footage, and names up to three scenes per
     shot with how well each fits. A subject with one shot, or one usable scene, has nothing to choose and is not asked about.

The model only suggests. `footage.place_matched` does the placing and keeps every rule (no hard cut inside a shot,
no logo or title card, nothing used twice). Nothing here can fail a job: any trouble is logged and the shots are
placed in trailer order as before. Only the game's name, the script's words and the descriptions are sent.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from . import assemble, footage, framing, openrouter, procs
from .openrouter import ModelError

DEFAULT_MODEL = "google/gemini-3.1-flash-lite"
VERSION = 2                # of the saved scene list; raise it when the describing method changes (2: the whole frame is seen, with framing)
FRAME_WIDTH = 640          # the long side of a described frame, in pixels: small enough to be cheap, large enough to place a face
SCENE_SECONDS = 3.5        # a long stretch without a cut is described in pieces of about this length
MIN_SCENE_SECONDS = 1.6    # the shortest shot there is; a shorter stretch can never hold one
MAX_SCENES = 144           # per source; a longer source is sampled evenly
BATCH = 48                 # frames per request
PICKS = 3

DESCRIBE_PROMPT = """You are logging footage of {logged} for a video editor. You get numbered frames, each taken from the middle of one scene of {made}.

Reply with JSON only, no code fence:
{{"scenes": [{{"n": 1, "what": "who or what is on screen, doing what, where; 6 to 14 words", "mood": "one or two words", "card": false, "talking": false, "framing": "subject", "subjects": [[310, 540]]}}]}}

Rules:
- One entry per frame, same numbering, same count. Each frame is the whole wide picture.
- Describe only what is visible in that frame. Do not guess from what you know about {it}.
- Name a character only when you are sure who it is; otherwise describe them (a man in a white vest).
- "card": true when the frame is a logo, a title, an age rating, a text card, or mostly black.
- "talking": true when the frame is mainly a real person speaking to the camera or being interviewed: a presenter, a news desk, an interview, a panel, a podcast, a developer talking in a studio. False for a game character, and for people who are playing, performing or just in the picture.
""" + framing.RULES   # the kind of picture and where its subjects are, in the words framing.py itself asks with

MATCH_PROMPT = """You are editing a short upright video about {about}. The voice track is cut into numbered shots. For each shot you get the words spoken during it, its length in seconds and the planner's idea of what to show. You also get the scenes of footage that are available: an id, what the scene shows, its mood, and "shots" (the numbers of the shots it is long enough for).

For every shot pick up to {picks} scenes that fit the WORDS spoken in that shot, best first. The planner wrote its idea without seeing the footage, so treat it as a hint only. Judge the fit like this:
- fit 3: the scene shows the thing the words name, or an obvious picture of it (money for "billions of dollars", a crowd for "thousands of employees").
- fit 2: the scene carries the idea or the mood of the words.
- fit 1: nothing fits; this is just good general footage of {it}.

Rules:
- Only pick a scene for a shot whose number is in that scene's "shots".
- Give every shot {picks} picks when that many scenes are long enough for it. Do not give two shots the same first pick.
- When scenes fit equally well, prefer a bright, clear, eventful picture to a dark or empty one, and a source used less so far.
- A shot with a "topic" belongs to a passage that explains that one thing; "group" is the broader kind of thing it is and "looks" how it looks on screen, when known. Its picks go in this order, and fit is judged the same way: scenes that show that very thing (fit 3); then scenes that show the same kind of thing, its "group": another menu for a menu, another skill being used for a skill (fit 2); general footage only when no scene long enough for the shot shows either (fit 1). In such a passage never put a fight or a landscape ahead of a scene that shows the thing or its kind. A scene from a source marked "about" that topic is the likeliest to show it.
- A scene marked "added" comes from footage the editor put in by hand for this video, and "added" says what it is for. Wherever that fits a shot's words or idea it is that shot's first pick (fit 3), ahead of every other scene.
- "notes", when the request has them, are the editor's own instructions for this video's picture: follow them.
{hook}- Use only ids from the list.

Reply with JSON only, no code fence:
{{"shots": [{{"n": 1, "picks": [{{"id": 12, "fit": 3}}, {{"id": 4, "fit": 2}}, {{"id": 9, "fit": 1}}]}}]}}"""

HOOK_RULE = "- Shot 1 is the hook: its first pick must be a striking picture (a main character, the city, action).\n"


def _about(subject: str, kind: str) -> dict[str, str]:
    """How the prompts speak of a subject. A game reads exactly as it always did; a console, company or person is
    not called a game, and its footage is not called a trailer."""
    if kind == "game":
        return {"logged": f'the video game "{subject}"', "about": f'the game "{subject}"', "it": "the game", "made": "an official trailer or gameplay video"}
    name = f'"{subject}" (gaming news: a console, a company, a person or a topic, not one game)'
    return {"logged": name, "about": name, "it": "the subject", "made": "a product film, an event or a news report"}


Ask = Callable[[dict[str, Any]], dict[str, Any]]      # openrouter.chat, or a fake in tests
Snap = Callable[[Path, float, Optional[str]], bytes]  # one JPEG frame of a file at a time


# -- scenes of a source -----------------------------------------------------------------------------
def windows(src: dict[str, Any]) -> list[tuple[float, float]]:
    """The stretches of a source worth describing: every clear run a shot could sit in, long ones in pieces."""
    out: list[tuple[float, float]] = []
    for a, b in footage.runs(src):
        if b - a < MIN_SCENE_SECONDS:
            continue
        n = max(1, round((b - a) / SCENE_SECONDS))
        out += [(round(a + (b - a) * k / n, 2), round(a + (b - a) * (k + 1) / n, 2)) for k in range(n)]
    if len(out) > MAX_SCENES:
        out = [out[len(out) * k // MAX_SCENES] for k in range(MAX_SCENES)]
    return out


def snap(path: Path, at: float, crop: Optional[str]) -> bytes:
    """One small JPEG of the picture at a time: the WHOLE picture, less its own black bars. (Until version 2 it was
    cut to the upright middle strip the Short showed, so the model never saw what was off to the sides and could
    not say where the subject was.)"""
    bars = f"crop={crop}," if isinstance(crop, str) and re.fullmatch(r"\d+:\d+:\d+:\d+", crop) else ""
    size = f"scale=w='if(gte(iw,ih),{FRAME_WIDTH},-2)':h='if(gte(iw,ih),-2,{FRAME_WIDTH})'"
    try:
        p = procs.run([footage._tool("ffmpeg", "SHORTS_PIPELINE_FFMPEG"), "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{at:.2f}", "-i", str(path),
                            "-frames:v", "1", "-vf", f"{bars}{size}", "-q:v", "5", "-f", "image2pipe", "-c:v", "mjpeg", "-"],
                           capture_output=True, timeout=60, stdin=subprocess.DEVNULL, creationflags=footage.NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        raise footage.FootageError(f"A frame could not be read from {path.name}.") from None
    if p.returncode != 0 or len(p.stdout) < 200:
        raise footage.FootageError(f"A frame could not be read from {path.name}.")
    return p.stdout


def _json(text: str) -> Any:
    try:
        return json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))
    except ValueError:
        raise ModelError("The model's answer was not in the expected format.") from None


def _words(v: Any, limit: int) -> str:
    return " ".join(str(v or "").split())[:limit]


def parse_scenes(text: str, count: int) -> list[dict[str, Any]]:
    """The model's frame log -> [{"what", "mood", "card", "framing", "boxes"}] in frame order. Raises ModelError
    unless every frame is there once with words. The framing is read as far as it can be and never rejects a
    reply: a scene whose kind or subjects cannot be read is "unknown" with none, which leaves it in the middle."""
    raw = _json(text)
    rows = raw.get("scenes") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise ModelError("The model's scene list was not in the expected format.")
    got: dict[int, dict[str, Any]] = {}
    for r in rows:
        n = r.get("n") if isinstance(r, dict) else None
        what = _words(r.get("what"), 140) if isinstance(r, dict) else ""
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= count or n in got or not what:
            raise ModelError("The model's scene list had a frame missing, repeated or out of range.")
        kind = framing.kind_of(r.get("framing"))
        # A talking head counts as a card from here on: every rule that keeps shots off cards (placing, the editor's
        # choices, the check's swaps) then keeps them off it too. Laid silently under the voice-over it reads as bad
        # dubbing (the owner's 20 s Short, 2026-12-02: a CNBC interview under his own voice).
        talking = r.get("talking") is True
        got[n] = {"what": what, "mood": _words(r.get("mood"), 30), "card": r.get("card") is True or talking, "talking": talking,
                  "framing": kind, "boxes": framing.boxes_of(r.get("subjects")) if kind == "subject" else []}
    if len(got) != count:
        raise ModelError(f"The model's scene list did not cover all {count} frames.")
    return [got[n] for n in range(1, count + 1)]


def describe(src: dict[str, Any], game: str, model: str, ask: Ask, snapper: Snap, kind: str = "game") -> dict[str, Any]:
    """Look at a source and say what each scene shows: {"scenes": [{"start", "end", "what", "mood", "card", "framing",
    "boxes", "focus_x"}], "cost"}. `framing` is the kind of picture ("gameplay", "subject", "unknown"), `boxes` the
    left and right edges of its subjects across the picture (0 to 1) and `focus_x` where the Short's strip should
    be centred to show them (framing.aim; None = the middle, always so for gameplay).
    A batch of frames the model answers badly gets one more go; a second bad answer raises ModelError."""
    spans = windows(src)
    size = footage.picture_size(src.get("file"), src.get("crop"))
    share = assemble.visible_share(*size) if size else 1.0
    scenes: list[dict[str, Any]] = []
    cost = 0.0
    for lo in range(0, len(spans), BATCH):
        part = spans[lo:lo + BATCH]
        content: list[dict[str, Any]] = [{"type": "text", "text": DESCRIBE_PROMPT.format(**_about(game, kind))}]
        for n, (a, b) in enumerate(part, 1):
            frame = base64.b64encode(snapper(Path(src["file"]), (a + b) / 2, src.get("crop"))).decode("ascii")
            content += [{"type": "text", "text": f"Frame {n}:"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + frame}}]
        why = ""
        for _attempt in (1, 2):
            reply = ask({"model": model, "temperature": 0, "messages": [{"role": "user", "content": content}]})
            cost += reply["cost"]
            try:
                rows = parse_scenes(reply["text"], len(part))
            except ModelError as e:
                why = str(e)
                continue
            scenes += [dict(r, start=a, end=b, boxes=[list(x) for x in r["boxes"]], focus_x=framing.aim(r["boxes"], share)) for r, (a, b) in zip(rows, part)]
            break
        else:
            e = ModelError(why)
            e.cost = cost  # type: ignore[attr-defined]  # what the failed attempts cost is still charged
            raise e
    return {"scenes": scenes, "cost": cost}


# -- the saved scene list ---------------------------------------------------------------------------
def cache_file(src: dict[str, Any], cache: Path) -> Path:
    """Where a source's scene list is kept: beside a downloaded file; for a library clip, in the cache folder
    under a name made from its path (nothing is ever written into the library)."""
    f = Path(src["file"])
    if f.parent == cache:
        return f.with_suffix(".scenes.json")
    return cache / "scenes" / (hashlib.sha1(str(f).lower().encode("utf-8")).hexdigest()[:16] + ".scenes.json")


def load(path: Path, src: dict[str, Any]) -> Optional[list[dict[str, Any]]]:
    """A saved scene list, or None when there is none, it is from an older method, or the file it describes changed."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if raw["version"] != VERSION or raw["bytes"] != Path(src["file"]).stat().st_size:
            return None
        return [{"start": float(s["start"]), "end": float(s["end"]), "what": _words(s["what"], 140), "mood": _words(s.get("mood"), 30), "card": s.get("card") is True, "talking": s.get("talking") is True,
                 "framing": framing.kind_of(s.get("framing")), "focus_x": assemble.focus_of(s),
                 "boxes": [list(b) for b in framing.boxes_of(s.get("boxes"), 1.0)]}
                for s in raw["scenes"] if s["end"] > s["start"] >= 0 and _words(s["what"], 140)]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save(path: Path, src: dict[str, Any], scenes: list[dict[str, Any]], model: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"version": VERSION, "bytes": Path(src["file"]).stat().st_size, "model": model, "scenes": scenes}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


# -- matching ---------------------------------------------------------------------------------------
def parse_picks(text: str, count: int) -> list[list[dict[str, int]]]:
    """The model's answer -> per shot, its picks [{"id", "fit"}] best first. Raises ModelError when it is not that shape."""
    raw = _json(text)
    rows = raw.get("shots") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise ModelError("The model's matches were not in the expected format.")
    out: list[Optional[list[dict[str, int]]]] = [None] * count
    for r in rows:
        n = r.get("n") if isinstance(r, dict) else None
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= count or out[n - 1] is not None or not isinstance(r.get("picks"), list):
            raise ModelError("The model's matches had a shot missing, repeated or out of range.")
        picks = []
        for p in r["picks"][:PICKS]:
            sid, fit = (p.get("id"), p.get("fit")) if isinstance(p, dict) else (None, None)
            if isinstance(sid, bool) or not isinstance(sid, int):
                raise ModelError("The model's matches named a scene that is not a number.")
            picks.append({"id": sid, "fit": fit if isinstance(fit, int) and not isinstance(fit, bool) and 1 <= fit <= 3 else 1})
        out[n - 1] = picks
    if any(p is None for p in out):
        raise ModelError(f"The model's matches did not cover all {count} shots.")
    return out  # type: ignore[return-value]


def problems(picks: list[list[dict[str, int]]], ids: set[int]) -> list[str]:
    """Plain-word reasons the matches should not be trusted. Empty list = they pass."""
    out: list[str] = []
    bad = sorted({p["id"] for shot in picks for p in shot if p["id"] not in ids})
    if bad:
        out.append(f"The matches name scenes that do not exist ({', '.join(str(b) for b in bad[:5])}).")
    if not any(picks):
        out.append("The matches picked nothing for any shot.")
    firsts = [shot[0]["id"] for shot in picks if shot]
    if len(firsts) >= 4 and len(set(firsts)) <= len(firsts) // 2:
        out.append("The matches put the same few scenes on most shots.")
    return out


def choose(game: str, shots: list[dict[str, Any]], offered: list[dict[str, Any]], model: str, ask: Ask, kind: str = "game", hook: bool = True,
           notes: str = "") -> dict[str, Any]:
    """Ask which scenes suit each shot. `offered` items are {"id", "source", "what", "mood", "shots"}.
    `hook` says the first of these shots opens the Short (false for a subject that comes up later in it).
    Returns {"picks": per shot [{"id", "fit"}], or None when two answers in a row were unusable, "why", "cost"}."""
    task = {"shots": [dict({"n": i + 1, "seconds": round(s["end"] - s["start"], 1), "words": s.get("words") or "", "idea": s.get("what") or ""},
                           **({"topic": s["topic"], "group": s.get("group") or "", **({"looks": s["looks"]} if s.get("looks") else {})} if s.get("topic") else {}))
                      for i, s in enumerate(shots)],
            "scenes": offered}
    if notes:
        task["notes"] = notes
    ids = {o["id"] for o in offered}
    cost, why = 0.0, ""
    for _attempt in (1, 2):
        feedback = [{"role": "user", "content": f"Your last answer was rejected: {why} Answer again, following the rules exactly."}] if why else []
        reply = ask({"model": model, "temperature": 0, "messages": [
            {"role": "system", "content": MATCH_PROMPT.format(picks=PICKS, hook=HOOK_RULE if hook else "", **_about(game, kind))},
            {"role": "user", "content": json.dumps(task, ensure_ascii=False)}] + feedback})
        cost += reply["cost"]
        try:
            picks = parse_picks(reply["text"], len(shots))
        except ModelError as e:
            why = str(e)
            continue
        found = problems(picks, ids)
        if not found:
            return {"picks": picks, "why": "", "cost": cost}
        why = found[0]
    return {"picks": None, "why": why, "cost": cost}


Matcher = Callable[[str, list[dict[str, Any]], list[dict[str, Any]], Callable[[str], None]], dict[str, Any]]


def run(game: str, shots: list[dict[str, Any]], sources: list[dict[str, Any]], log: Callable[[str], None], *, model: str, cache: Path,
        ask: Optional[Ask] = None, snapper: Optional[Snap] = None, kind: str = "game", notes: str = "") -> dict[str, Any]:
    """Everything above for one subject of a job (`shots` and `sources` are that subject's; `kind` is what it is):
    {"wants": per shot [{"source", "at", "fit", "what"}] best first, or None, "cost"}.
    `wants` is what `footage.fill` takes. None means no matching was done: either it could not be (the reason has
    been logged) or there was nothing to choose, one shot or one usable scene, and the model was not asked.
    A scene the model saw as a logo, title or text card is added to its source's "dark" stretches (the list in
    `sources` is changed), so no shot is placed on it by either way of placing."""
    ask, snapper = ask or openrouter.chat, snapper or snap
    cost = 0.0
    offered: list[dict[str, Any]] = []
    where: dict[int, dict[str, Any]] = {}
    needs = [s["end"] - s["start"] for s in shots]
    try:
        for i, src in enumerate(sources):
            path = cache_file(src, cache)
            scenes = load(path, src)
            if scenes is None:
                try:
                    got = describe(src, game, model, ask, snapper, kind)
                except (ModelError, footage.FootageError) as e:
                    cost += getattr(e, "cost", 0.0)
                    log(f"A source could not be described, so its shots go in order ({Path(src['file']).name}): {e}")
                    continue
                cost += got["cost"]
                scenes = got["scenes"]
                save(path, src, scenes, model)
                log(f"Described {len(scenes)} scenes of {Path(src['file']).name}: ${got['cost']:.4f}")
            src["dark"] = sorted(list(src.get("dark") or []) + [(s["start"], s["end"]) for s in scenes if s["card"]])
            rooms = footage.runs(src)
            for s in scenes:
                mid = (s["start"] + s["end"]) / 2
                room = next((b - a for a, b in rooms if a <= mid <= b), 0.0)
                fits = [n + 1 for n, need in enumerate(needs) if need <= room]
                if s["card"] or not fits:
                    continue
                sid = len(where) + 1
                where[sid] = {"source": i, "at": round(mid, 2), "what": s["what"]}
                offered.append(dict({"id": sid, "source": i + 1, "what": s["what"], "mood": s["mood"], "shots": fits}, **({"about": src["topic"]} if src.get("topic") else {}), **({"added": src["added"]} if src.get("added") else {})))
        if not offered:
            log("Footage was placed in trailer order: no described scene is long enough for a shot.")
            return {"wants": None, "cost": cost}
        if len(shots) < 2 or len(offered) < 2:  # nothing to choose between: the placing rules do the rest, unpaid
            return {"wants": None, "cost": cost}
        got = choose(game, shots, offered, model, ask, kind, hook=float(shots[0].get("start") or 0.0) < 0.05, notes=notes)
        cost += got["cost"]
        if got["picks"] is None:
            log(f"Footage was placed in trailer order: the matching answer was unusable twice. {got['why']}")
            return {"wants": None, "cost": cost}
        return {"wants": [[dict(where[p["id"]], fit=p["fit"]) for p in shot] for shot in got["picks"]], "cost": cost}
    except (ModelError, footage.FootageError, OSError) as e:
        log(f"Footage was placed in trailer order: matching did not work. {e}")
        return {"wants": None, "cost": cost}
