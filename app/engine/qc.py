"""The check after the render: does every shot of the finished Short show something worth looking at?

It is the second half of the Assemble stage, not a stage of its own. Owner's words, 2026-12-02: "we need to have a QC
checker after assembly that makes sure on screen is showing a face or action if not gameplay".

  look     A few frames of every shot are taken from the FINISHED video (from its caption-free copy, the plate, so
           the captions cannot confuse the check), cut to the game picture. One ffmpeg run for all of them.
  judge    A vision model looks at each shot's frames beside what the shot is meant to show and names what is wrong,
           from a fixed list (`KINDS`). Gameplay is not asked to show a face. Darkness is measured, not guessed.
  repair   Once, and only straight after the first render: a subject that is cut off or missing gets its picture
           slid onto it; a title card, a dark or an empty shot is moved to other footage of the same subject, under
           the rules the editor's own choices obey. Every candidate is looked at BEFORE anything is rendered (its
           frames are cut from the footage exactly as the render would), so the one extra render is spent on changes
           already seen to be clean. Then the changed shots are checked again in the new video.
  report   What is still wrong is listed on the job, never hidden; nothing here stops a job reaching Review.

A check that cannot run (the model does not answer, a frame cannot be read) never fails the job: the result says
"The check could not be run: ..." and the job goes on. A re-render from the editor is checked the same way, without
the repair: the user is editing, so it only reports.

The sound is looked at too, as far as this side can: a shot that should play a clip with its own sound (`clip`, set
by the Script side) is listened to in the finished file, and one taken from the source Short is listed as needing a
replacement by hand.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import assemble, footage, framing, match, openrouter, places, procs, sfx
from .openrouter import ModelError

DEFAULT_MODEL = "google/gemini-3.1-flash-lite"
SHOTS_PER_ASK = 12        # shots judged in one request; more, and the model starts answering about the shot before (see `join`)
LABEL_FONT = "Montserrat-Bold.otf"   # shipped in fonts\ beside the engine; writes each shot's number onto its picture
MAX_FRAMES = 120          # frames looked at per check: 3 a shot up to 40 shots, 2 up to 60, then 1
FRAME_SIZE = (256, 384)   # a looked-at frame: the game picture's own 2:3 shape, small enough to cost one image tile
SPOTS = {3: (0.25, 0.5, 0.75), 2: (0.33, 0.67), 1: (0.5,)}
# What the model may say is wrong with a shot. Only these; anything else in a reply is dropped.
KINDS = ("empty", "cut_off", "text_card", "dark", "watermark", "wrong_subject", "talking_head")
NOTED = ("watermark",)                                   # listed, never counted as a problem and never repaired
FOR_GAMEPLAY = ("text_card", "dark", "empty", "watermark", "talking_head")   # gameplay is not asked to show a face or a subject
REAIMED = ("cut_off", "empty")                           # cured by sliding the picture, when the shot has a subject
SWAPPED = ("text_card", "dark", "empty", "cut_off", "talking_head")   # cured by other footage (cut_off only when sliding did not)
PLAIN = {"empty": "There is nothing to look at in this shot.", "cut_off": "The main subject is cut off by the edge of the picture.",
         "text_card": "A title or text card fills the picture.", "dark": "The picture is too dark to make out.",
         "watermark": "There is a watermark over the picture.", "wrong_subject": "The picture shows something other than what the shot is about.",
         "talking_head": "Someone is talking on screen while the voice-over speaks."}
# Darkness is measured on a tiny grey copy of every frame (0 = black, 255 = white). Set from the real job 10 on
# 2026-12-02: the one shot a person calls too dark measured 22, 10 and 10 on its three frames; a dim but readable
# armoured figure 23 to 25, and its other shots 26 and up.
DARK_MEAN = 20.0          # a frame this dim on average, with almost nothing bright in it, is dark
DARK_BRIGHT = 70          # ... "bright" being a grey level over this
DARK_BRIGHT_SHARE = 0.03
NOT_DARK_MEAN = 45.0      # a shot brighter than this is never called dark, whatever the model says
SILENT_DB = -50.0         # a clip's stretch quieter than this on average has no sound
MAX_REPAIRS = 12          # shots repaired in one go; more than that wrong is a Short to look at by hand
REAIMS, SWAPS = 2, 3      # candidates tried per shot: places to slide to, other footage
MIN_SLIDE = 0.05          # a slide smaller than this changes nothing a viewer would see
DIM_SWAP = 30.0           # other footage dimmer than this (its middle frame of three, by level) is never swapped in: on job 10 a
                          # readable shot was once swapped for a murkier one that merely had no small print on it

CHECK_PROMPT = """You are the last check on a short upright video about games before it is published. It is cut into numbered shots. For each shot you get what it is meant to show and ONE picture, with the shot's number written above it: {k}. The frames are what the viewer sees: an upright crop of wide footage{captions}.

Name only real problems, from this list:
- "empty": there is nothing to look at: a bare wall, sky, floor, smoke, a blur, or only the edge of something.
- "cut_off": the face of the person or character the shot is about is sliced by the LEFT or RIGHT edge of the frame, so that part of the face is missing; or the people or things the shot is about stand at the very edges, half out of the picture, with nothing between them. Not this: a subject cut by the top or bottom, a body that carries on past the edge while its face is whole, a second person at the edge while the main one is whole, a wide scene that simply continues.
- "text_card": a title, a logo, an age rating, a store or "pre-order" card fills the picture, or large promotional lettering laid over it by the trailer's makers (a slogan or a feature name in big letters) covers a good part of it. Not this: a HUD, a menu, a score, subtitles, a name tag, a line of small print along the bottom or top (a legal note, "game footage"), text that is part of the game's world.
- "dark": so dark that nothing can be made out.
- "watermark": a clearly readable "work in progress", "not final", "alpha footage" or channel watermark lies over the picture.
- "talking_head": a real person is talking to the camera or being interviewed (a presenter, a news desk, an interview, a panel, a podcast), so the viewer would watch lips moving under another voice. Not this: a game character, or people who are playing, performing or simply in the picture.
- "wrong_subject": only when the shot is about a named game and the frames plainly show something else you can name (another game's logo, a famous character from another series). If you are not sure, it is not this.

Rules:
- Judge each shot as a whole. A problem counts when most of its frames show it. One odd frame in a shot that is otherwise fine is not a problem.
- A shot marked "gameplay" is the game being played: it needs no face and no single subject. For it, only "text_card", "dark", "empty", "watermark" and "talking_head" can apply.
- Most shots are fine. For a shot with no problem give an empty list. Do not invent problems to be helpful.
- "sees": first, for every shot, look at its frames and say in a few words what they show, then where each person or main thing sits: "in the middle", "at the left edge, cut by it", "at the right edge, mostly out of the picture" ("a woman's face in the middle"; "a man at the right edge, half out of the picture, and a woman at the left edge; nothing between them"; "gameplay, note track in the middle"). Then decide.
- "text": one short plain sentence saying what is wrong, for someone who has not seen the frame ("The man's face is cut in half by the left edge.").
- One entry per shot, same numbering, same count.

Reply with JSON only, no code fence:
{{"shots": [{{"n": 1, "sees": "...", "problems": []}}, {{"n": 2, "sees": "...", "problems": [{{"kind": "cut_off", "text": "..."}}]}}]}}"""


class QcError(Exception):
    """The check could not be run. The message is plain words and ends up in "The check could not be run: ..."."""


Ask = Callable[[dict[str, Any]], dict[str, Any]]


@dataclass
class Tools:
    """What the check uses to see, hear and ask. Each is replaced in tests, so no test reaches the network or needs
    a video: `ask` is the model call (openrouter.chat), `grab(video, spots, fps, work)` the frames of the finished
    video (`grab`), `preview(shot, spots, work)` the frames a shot WOULD show from its footage (`preview`),
    `loud(video, start, end)` how loud a stretch of it is in dB (`loud`), and `looker` / `snapper` the framing's own
    eyes for finding a subject again (framing.look, match.snap). `join(frames per shot, work)` lays each shot's
    frames side by side as one picture (`join`). `off` switches the whole check off."""
    ask: Optional[Ask] = None
    join: Optional[Callable[..., list[bytes]]] = None
    grab: Optional[Callable[..., list[dict[str, Any]]]] = None
    preview: Optional[Callable[..., list[dict[str, Any]]]] = None
    loud: Optional[Callable[[Path, float, float], Optional[float]]] = None
    looker: Optional[framing.Look] = None
    snapper: Optional[framing.Snap] = None
    off: bool = False


# -- which frames -------------------------------------------------------------------------------------
def per_shot(count: int, most: int = MAX_FRAMES) -> int:
    """How many frames of each shot are looked at: 3 while that stays inside `most` in all, then 2, then 1."""
    return next((k for k in (3, 2) if count * k <= most), 1)


def spots(cuts: list[float], seconds: float, most: int = MAX_FRAMES) -> list[tuple[int, float]]:
    """(shot number from 0, time in the video) of every frame to look at: the same number for every shot, spread
    through it (a quarter, half and three quarters of the way; never the first or last frames, which sit on the cuts).
    `cuts` is when each shot starts in the video and `seconds` its length."""
    ends = list(cuts[1:]) + [seconds]
    k = per_shot(len(cuts), most)
    return [(i, round(a + (b - a) * share, 3)) for i, (a, b) in enumerate(zip(cuts, ends)) for share in SPOTS[k]]


def _ffmpeg() -> str:
    return footage._tool("ffmpeg", "SHORTS_PIPELINE_FFMPEG")


def _is_dark(grey: bytes) -> tuple[bool, float]:
    """Whether a frame's tiny grey copy is dark, and its average level (0 to 255)."""
    if not grey:
        return False, 255.0
    mean = sum(grey) / len(grey)
    bright = sum(1 for v in grey if v > DARK_BRIGHT) / len(grey)
    return mean < DARK_MEAN and bright < DARK_BRIGHT_SHARE, round(mean, 1)


def _read_frames(work: Path, count: int) -> list[dict[str, Any]]:
    """The frames an ffmpeg run left in `work` (f_001.jpg ..., grey.raw), as [{"jpeg", "dark", "level"}]."""
    w, h = 16, 24
    raw = (work / "grey.raw").read_bytes() if (work / "grey.raw").is_file() else b""
    out = []
    for n in range(count):
        file = work / f"f_{n + 1:03d}.jpg"
        if not file.is_file() or file.stat().st_size < 200:
            raise QcError("a frame of the video could not be read")
        dark, level = _is_dark(raw[n * w * h:(n + 1) * w * h])
        out.append({"jpeg": file.read_bytes(), "dark": dark, "level": level})
    return out


def _any_of(frames: list[int], group: int = 16) -> str:
    """The ffmpeg expression that is true on exactly these frame numbers. Summed in bracketed groups: ffmpeg's
    expression reader gives up ("Cannot allocate memory") on a sum of more than about a hundred terms in a row,
    which a Short of 34 to 40 shots reaches at three frames a shot (seen 2026-12-02 on a real 39-shot Short: 117
    terms, and the check could not be run)."""
    return "+".join("(" + "+".join(f"eq(n,{n})" for n in frames[i:i + group]) + ")" for i in range(0, len(frames), group))


def grab(video: Path, at: list[float], fps: int, work: Path) -> list[dict[str, Any]]:
    """One frame of the finished video at each time in `at` (which must rise), cut to the game picture (the band
    left off): [{"jpeg", "dark", "level"}]. One ffmpeg run for all of them; `fps` is the video's own frame rate, so
    a time is turned into a frame number and a frame is neither missed nor taken twice."""
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    frames = sorted({int(round(t * fps)) for t in at})
    if len(frames) != len(at):
        raise QcError("two of the frames to look at fell on the same moment")
    game = f"crop=iw:trunc(ih*{assemble.HEIGHT - assemble.BAND_HEIGHT}/{assemble.HEIGHT}/2)*2:0:0"
    graph = (f"[0:v]select='{_any_of(frames)}',{game},split=2[p][g];"
             f"[p]scale={FRAME_SIZE[0]}:{FRAME_SIZE[1]}[pic];[g]scale=16:24,format=gray[grey]")
    (work / "pick.graph").write_text(graph, encoding="utf-8")
    try:
        p = procs.run([_ffmpeg(), "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", os.path.abspath(video), assemble.GRAPH_FROM_FILE, "pick.graph",
                       "-map", "[pic]", "-fps_mode", "passthrough", "-q:v", "4", "f_%03d.jpg",
                       "-map", "[grey]", "-fps_mode", "passthrough", "-f", "rawvideo", "grey.raw"],
                      capture_output=True, timeout=600, stdin=subprocess.DEVNULL, creationflags=footage.NO_WINDOW, cwd=str(work))
    except subprocess.TimeoutExpired:
        raise QcError("reading frames from the video took too long") from None
    except OSError:
        raise QcError("ffmpeg could not be started") from None
    if p.returncode != 0:
        raise QcError("frames could not be read from the video")
    return _read_frames(work, len(frames))


def preview(shot: dict[str, Any], shares: tuple[float, ...], work: Path) -> list[dict[str, Any]]:
    """The frames a shot WOULD show if it were rendered as it stands, cut from its footage the way the render cuts
    them (black bars off, scaled to cover, slid to its `focus_x`): [{"jpeg", "dark", "level"}], one per share of
    its length. This is how a repair is looked at before a render is spent on it."""
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    crop = shot.get("crop")
    bars = f"crop={crop}," if isinstance(crop, str) and re.fullmatch(r"\d+:\d+:\d+:\d+", crop) else ""
    w, h = FRAME_SIZE
    lay = f"{bars}scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}{assemble._slide(w, assemble.focus_of(shot))}"
    need = shot["end"] - shot["start"]
    for n, share in enumerate(shares, 1):
        try:
            p = procs.run([_ffmpeg(), "-hide_banner", "-nostdin", "-v", "error", "-y", "-ss", f"{float(shot['at']) + need * share:.2f}", "-i", os.path.abspath(shot["file"]),
                           "-filter_complex", f"[0:v]{lay},split=2[p][g];[g]scale=16:24,format=gray[grey]",
                           "-map", "[p]", "-frames:v", "1", "-q:v", "4", f"f_{n:03d}.jpg", "-map", "[grey]", "-frames:v", "1", "-f", "rawvideo", f"g_{n:03d}.raw"],
                          capture_output=True, timeout=60, stdin=subprocess.DEVNULL, creationflags=footage.NO_WINDOW, cwd=str(work))
        except (OSError, subprocess.TimeoutExpired):
            raise QcError("a frame of the footage could not be read") from None
        if p.returncode != 0:
            raise QcError("a frame of the footage could not be read")
    (work / "grey.raw").write_bytes(b"".join((work / f"g_{n:03d}.raw").read_bytes() for n in range(1, len(shares) + 1) if (work / f"g_{n:03d}.raw").is_file()))
    return _read_frames(work, len(shares))


def join(frames: list[list[dict[str, Any]]], work: Path) -> list[bytes]:
    """Each shot's frames side by side as ONE picture with the shot's place in the request written above it
    ("SHOT 7"), in one ffmpeg run. Why: given three loose pictures a shot, the model lost count. On the real job 10
    (99 pictures in one request) its notes on shot 18 onwards described the shot before, so every verdict after
    that was about the wrong shot; with one picture a shot it still slipped by one from shot 17 (2026-12-02).
    With the number in the picture and SHOTS_PER_ASK shots a request it kept its place."""
    k = max((len(f) for f in frames), default=1)
    if not frames or any(len(f) != k for f in frames):
        return [f[0]["jpeg"] if f else b"" for f in frames]
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    for n, f in enumerate(x for mine in frames for x in mine):
        (work / f"c_{n + 1:04d}.jpg").write_bytes(f["jpeg"])
    label = ""
    font = sfx.assets("fonts") / LABEL_FONT
    if font.is_file():   # copied beside the pictures, so the filter needs no drive path (a colon in one ends the option)
        shutil.copyfile(font, work / LABEL_FONT)
        label = (f",pad=iw:ih+40:0:40:black,drawtext=fontfile={LABEL_FONT}:text='SHOT %{{eif\:mod(n\,{SHOTS_PER_ASK})+1\:d}}'"
                 ":x=10:y=6:fontsize=28:fontcolor=white")
    try:
        p = procs.run([_ffmpeg(), "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", "c_%04d.jpg", "-vf", f"tile={k}x1:padding=6{label}", "-q:v", "4", "s_%04d.jpg"],
                      capture_output=True, timeout=300, stdin=subprocess.DEVNULL, creationflags=footage.NO_WINDOW, cwd=str(work))
    except (OSError, subprocess.TimeoutExpired):
        raise QcError("the frames could not be put side by side") from None
    out = [work / f"s_{n + 1:04d}.jpg" for n in range(len(frames))]
    if p.returncode != 0 or not all(o.is_file() for o in out):
        raise QcError("the frames could not be put side by side")
    return [o.read_bytes() for o in out]


def loud(video: Path, start: float, end: float) -> Optional[float]:
    """How loud a stretch of the video's sound is on average, in dB (0 = full scale); None when it cannot be told."""
    try:
        p = procs.run([_ffmpeg(), "-hide_banner", "-nostdin", "-ss", f"{max(0.0, start):.3f}", "-t", f"{max(0.05, end - start):.3f}", "-i", str(video),
                       "-vn", "-af", "volumedetect", "-f", "null", "-"], capture_output=True, timeout=120, text=True, encoding="utf-8", errors="replace",
                      stdin=subprocess.DEVNULL, creationflags=footage.NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"mean_volume:\s*(-?[\d.]+|-inf) dB", p.stderr or "")
    return None if not m else (-99.0 if m.group(1) == "-inf" else float(m.group(1)))


# -- judging -------------------------------------------------------------------------------------------
def brief(shot: dict[str, Any]) -> dict[str, Any]:
    """What the model is told a shot is meant to show: its subject and the kind of picture. Only names; never a file
    or a folder. Not what the footage was described as: given that sentence the model repeated it back as what it
    "saw" and found nothing wrong with a face cut in half (job 10, 2026-12-02); without it, it looks."""
    name = str(shot.get("fallback") or shot.get("subject") or shot.get("game") or "")
    kind = shot.get("subject_kind") or "game"
    return {"about": (f'the game "{name}"' if kind == "game" else name) if name else "gaming news",
            "picture": "gameplay" if shot.get("framing") == "gameplay" else "a subject (a face, a character, an object or an action)" if shot.get("framing") == "subject" else "not known"}


def parse(text: str, count: int) -> list[list[dict[str, str]]]:
    """The model's answer -> per shot, its problems [{"kind", "text"}]. Raises ModelError unless every shot is
    answered once. A problem of a kind that is not on the list is dropped (and "ok" or "none" simply means none);
    a missing sentence is filled in with the kind's own plain words."""
    try:
        raw = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))
    except ValueError:
        raise ModelError("The model's answer was not in the expected format.") from None
    rows = raw.get("shots") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise ModelError("The model's check was not in the expected format.")
    out: list[Optional[list[dict[str, str]]]] = [None] * count
    for r in rows:
        n = r.get("n") if isinstance(r, dict) else None
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= count or out[n - 1] is not None:
            raise ModelError("The model's check had a shot missing, repeated or out of range.")
        found: list[dict[str, str]] = []
        said = r.get("problems")
        for p in said if isinstance(said, list) else []:
            kind = p.get("kind") if isinstance(p, dict) else p if isinstance(p, str) else None
            if kind in KINDS and kind not in {f["kind"] for f in found}:
                words = " ".join(str(p.get("text") or "").split())[:200] if isinstance(p, dict) else ""
                found.append({"kind": kind, "text": words or PLAIN[kind]})
        out[n - 1] = found
    if any(p is None for p in out):
        raise ModelError(f"The model's check did not cover all {count} shots.")
    return out  # type: ignore[return-value]


def settle(shot: dict[str, Any], said: list[dict[str, str]], frames: list[dict[str, Any]]) -> list[dict[str, str]]:
    """What is wrong with a shot once the rules are applied to what the model said. Darkness is decided by
    measuring: a shot whose frames are mostly dark IS dark, whatever was said, and one that is plainly bright is
    not. Gameplay is only ever a card, dark, empty or watermarked. "wrong_subject" needs a named game."""
    gameplay = shot.get("framing") == "gameplay"
    levels = sorted(f["level"] for f in frames) or [255.0]
    measured_dark = sum(1 for f in frames if f["dark"]) * 2 > len(frames)
    out = []
    for p in said:
        if gameplay and p["kind"] not in FOR_GAMEPLAY:
            continue
        if p["kind"] == "talking_head" and shot.get("clip"):
            continue   # a clip plays with its own sound: there the person on screen IS the voice
        if p["kind"] == "wrong_subject" and ((shot.get("subject_kind") or "game") != "game" or not (shot.get("subject") or shot.get("game"))):
            continue
        if p["kind"] == "dark" and (measured_dark or levels[len(levels) // 2] > NOT_DARK_MEAN):
            continue   # either added below in the measurement's own words, or not dark at all
        out.append(p)
    if measured_dark:
        out = [p for p in out if p["kind"] in NOTED] + [{"kind": "dark", "text": PLAIN["dark"]}]   # nothing else can be judged in the dark
    return out


def judge(shots: list[dict[str, Any]], frames: list[list[dict[str, Any]]], model: str, ask: Ask, captions: bool = False,
          pictures: Optional[list[bytes]] = None) -> dict[str, Any]:
    """Ask the model about shots, each with its frames: {"problems": per shot [{"kind", "text"}], "cost"}.
    SHOTS_PER_ASK shots a request, one picture a shot: `pictures` (`join`, which numbers them to match), or each
    shot's first frame when not given. A reply that cannot be used gets one more go, told why; a second one
    raises ModelError carrying what every request so far cost."""
    if len(shots) > SHOTS_PER_ASK:
        problems: list[list[dict[str, str]]] = []
        spent = 0.0
        for lo in range(0, len(shots), SHOTS_PER_ASK):
            part = slice(lo, lo + SHOTS_PER_ASK)
            try:
                got = judge(shots[part], frames[part], model, ask, captions, pictures[part] if pictures else None)
            except ModelError as e:
                e.cost = spent + getattr(e, "cost", 0.0)  # type: ignore[attr-defined]
                raise
            problems, spent = problems + got["problems"], spent + got["cost"]
        return {"problems": problems, "cost": spent}
    k = max((len(f) for f in frames), default=1) if pictures else 1
    when = {3: "3 frames from it side by side, from left to right early, in the middle and late", 2: "2 frames from it side by side, a third and two thirds of the way through",
            1: "a frame from its middle"}.get(k, f"{k} frames from it side by side, in order")
    pictures = pictures or [f[0]["jpeg"] if f else b"" for f in frames]
    prompt = CHECK_PROMPT.format(k=when,
                                 captions=". They carry the video's captions (large words in the middle of the picture): ignore those" if captions else ", without the captions")
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for n, (shot, mine) in enumerate(zip(shots, frames), 1):
        content.append({"type": "text", "text": f"Shot {n}: " + json.dumps(brief(shot), ensure_ascii=False)})
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(pictures[n - 1]).decode("ascii")}})
    cost, why = 0.0, ""
    for _attempt in (1, 2):
        again = [{"role": "user", "content": f"Your last answer was rejected: {why} Answer again, following the rules exactly."}] if why else []
        reply = ask({"model": model, "temperature": 0, "messages": [{"role": "user", "content": content}] + again})
        cost += reply["cost"]
        try:
            said = parse(reply["text"], len(shots))
        except ModelError as e:
            why = str(e)
            continue
        return {"problems": [settle(s, p, f) for s, p, f in zip(shots, said, frames)], "cost": cost}
    e = ModelError(why)
    e.cost = cost  # type: ignore[attr-defined]
    raise e


def sound_issues(shots: list[dict[str, Any]], video: Path, listen: Callable[[Path, float, float], Optional[float]]) -> list[dict[str, Any]]:
    """What the shot plan says about clips, checked against the finished file: a shot that plays a clip with its
    own sound (`clip`) must have sound across its stretch, and a clip taken from the source Short (`clip_from`)
    needs replacing by hand. That is said once per clip, on its first shot, however many shots the clip runs over
    (a clip is one chunk of the voice track), so the count of shots that need a look matches the count of clips to
    find. Nothing when the plan has no clips."""
    out: list[dict[str, Any]] = []
    said: set[Any] = set()
    for i, s in enumerate(shots):
        if s.get("clip") is not True:
            continue
        level = listen(video, s["start"] + 0.1, s["end"] - 0.1)
        if level is None or level < SILENT_DB:
            out.append({"shot": i, "kind": "clip_silent", "fixed": False,
                        "text": "This shot should play a clip with its own sound, but the video is silent here." if level is not None
                        else "This shot should play a clip with its own sound, but the video's sound could not be listened to here."})
        which = s.get("chunk", ("shot", i))
        if s.get("clip_from") == "source_short" and which not in said:
            said.add(which)
            out.append({"shot": i, "kind": "manual_clip", "fixed": False,
                        "text": "This clip was taken from the source Short. Find the original and put it in by hand before publishing."})
    return out


# -- one check of a video --------------------------------------------------------------------------------
def check(shots: list[dict[str, Any]], cuts: list[float], seconds: float, video: Path, *, model: str, tools: Tools, work: Path,
          plate: bool = True, fps: int = assemble.PLATE_FPS, only: Optional[set[int]] = None) -> dict[str, Any]:
    """Look at a rendered video and say what is wrong with its shots: {"issues": [{"shot", "kind", "text", "fixed":
    False}], "frames": how many were looked at, "cost"}. `video` is the plate when there is one (`plate`), else the
    finished video itself, whose captions the model is then told to ignore. `only` limits the check to those shots
    (from 0). Raises QcError or ModelError when it cannot be done."""
    todo = [(i, t) for i, t in spots(cuts, seconds) if only is None or i in only]
    if not todo:
        return {"issues": [], "frames": 0, "cost": 0.0}
    got = (tools.grab or grab)(video, [t for _, t in todo], fps, work)
    if len(got) != len(todo):
        raise QcError("not every frame of the video could be read")
    numbers = sorted({i for i, _ in todo})
    mine = {i: [f for (j, _), f in zip(todo, got) if j == i] for i in numbers}
    said = judge([shots[i] for i in numbers], [mine[i] for i in numbers], model, tools.ask or openrouter.chat, captions=not plate,
                 pictures=(tools.join or join)([mine[i] for i in numbers], work / "side"))
    issues = [{"shot": i, "kind": p["kind"], "text": p["text"], "fixed": False} for i, found in zip(numbers, said["problems"]) for p in found]
    return {"issues": issues, "frames": len(got), "cost": said["cost"]}


# -- repair ------------------------------------------------------------------------------------------------
def _effective(focus: Optional[float]) -> float:
    return 0.5 if focus is None else focus


def _clear(shots: list[dict[str, Any]], i: int) -> bool:
    """True when shot `i`'s stretch of footage is used by no other shot (with the margin the Footage stage keeps)."""
    s = shots[i]
    return not any(a < s["at"] + (s["end"] - s["start"]) - 0.001 and b > s["at"] + 0.001 for a, b in places._taken(shots, i, s["file"]))


def candidates(shots: list[dict[str, Any]], i: int, kinds: set[str], table: dict[str, Any], cache: Path, measured: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
    """What could be tried to cure shot `i`, best first: [{"shot": the shot as it would be, "how": "slid" or
    "swapped"}]. A subject shot whose subject is cut off or missing is slid first: to where the subject was just
    measured (`measured`, the shot as framing.apply sees it now), then to where its scene's description put it,
    then back to the middle; only places that differ visibly from where it is count. A card, a dark or an empty
    shot (and a cut-off one, after the slides) is then offered the first other places for its subject, exactly the
    ones the editor would offer: never a stretch another shot shows. A shot that plays a clip keeps its footage."""
    shot = shots[i]
    out: list[dict[str, Any]] = []
    src = shot.get("src")
    rows = table.get("sources") or []
    has_row = isinstance(src, int) and not isinstance(src, bool) and 0 <= src < len(rows)
    if kinds & set(REAIMED) and shot.get("framing") != "gameplay" and has_row:
        low, high = places.slide_room(rows[src])
        row_scenes = places._scenes(rows[src], cache)
        scene = framing.from_scene(shot, [s for s in row_scenes if "framing" in s])
        tries = [assemble.focus_of(measured or {}), places.scene_focus(rows[src], scene), None]
        now = _effective(assemble.focus_of(shot))
        for focus in tries:
            if low >= high or len([c for c in out if c["how"] == "slid"]) >= REAIMS:
                break
            if abs(_effective(focus) - now) >= MIN_SLIDE and all(abs(_effective(focus) - _effective(c["shot"].get("focus_x"))) >= MIN_SLIDE for c in out):
                out.append({"shot": dict(shot, focus_x=focus), "how": "slid"})
    if kinds & set(SWAPPED) and has_row and not shot.get("clip"):
        offered = 0
        for o in places.options(shots, i, table, cache)["options"]:
            if offered >= SWAPS:
                break
            if o["src"] == src and abs(o["at"] - float(shot.get("at") or -1)) < 0.01:
                continue
            try:
                moved = places.move(shots, i, table, o["src"], o["at"], cache)
            except places.MoveError:
                continue
            out.append({"shot": dict(moved, focus_x=o.get("focus_x")), "how": "swapped"})
            offered += 1
    return out


def repairs(shots: list[dict[str, Any]], table: Optional[dict[str, Any]], issues: list[dict[str, Any]], *, model: str, cache: Path, tools: Tools,
            work: Path, log: Callable[[str], None]) -> dict[str, Any]:
    """Decide what to change, without rendering anything: {"shots": the plan with the cures written in, "changed":
    {shot number: "slid" | "swapped"}, "tried": the shot numbers something was tried for, "cost"}.

    Every candidate (see `candidates`) is cut from its footage as the render would show it and all of them are
    judged in one request; a shot takes its first candidate that comes back clean (a watermark does not count
    against it) and whose footage no other shot shows, the ones chosen just before it included."""
    out = [dict(s) for s in shots]
    wrong: dict[int, set[str]] = {}
    for it in issues:
        if not it.get("fixed") and it["kind"] in set(REAIMED) | set(SWAPPED):
            wrong.setdefault(it["shot"], set()).add(it["kind"])
    wrong = dict(list(sorted(wrong.items()))[:MAX_REPAIRS])
    if not wrong or not table:
        return {"shots": out, "changed": {}, "tried": [], "cost": 0.0}
    cost = 0.0
    measured: dict[int, dict[str, Any]] = {}
    aim_again = {i for i, kinds in wrong.items() if kinds & set(REAIMED) and out[i].get("framing") != "gameplay"}
    if aim_again:
        looker = tools.looker or (lambda logged, frames: framing.look(logged, frames, model))
        scenes_of = lambda s: None   # the shot's own stretch is what is measured, not its scene's middle
        got = framing.apply(out, scenes_of, log, looker=looker, snapper=tools.snapper or match.snap, only=aim_again,
                            about=lambda s: framing.CLIP_ABOUT if s.get("clip") else match._about(str(s.get("fallback") or s.get("subject") or s.get("game") or ""), s.get("subject_kind") or "game")["logged"])
        cost += got["cost"]
        measured = {i: got["shots"][i] for i in aim_again}
    pool: list[tuple[int, dict[str, Any]]] = []
    for i, kinds in wrong.items():
        pool += [(i, c) for c in candidates(out, i, kinds, table, cache, measured.get(i))]
    if not pool:
        return {"shots": out, "changed": {}, "tried": sorted(wrong), "cost": cost}
    look = tools.preview or preview
    frames = [look(c["shot"], SPOTS[3], work / f"cand{n:03d}") for n, (_, c) in enumerate(pool)]
    said = judge([c["shot"] for _, c in pool], frames, model, tools.ask or openrouter.chat, pictures=(tools.join or join)(frames, work / "side"))
    cost += said["cost"]
    changed: dict[int, str] = {}
    for (i, c), found, seen in zip(pool, said["problems"], frames):
        if i in changed or any(p["kind"] not in NOTED for p in found):
            continue
        if c["how"] == "swapped" and sorted(f["level"] for f in seen)[len(seen) // 2] < DIM_SWAP:
            continue
        trial = out[:i] + [c["shot"]] + out[i + 1:]
        if c["how"] == "swapped" and not _clear(trial, i):
            continue
        out, changed[i] = trial, c["how"]
    return {"shots": out, "changed": changed, "tried": sorted(wrong), "cost": cost}


# -- the whole check, as the Assemble stage runs it -----------------------------------------------------------
def result(issues: list[dict[str, Any]], passes: int, **more: Any) -> dict[str, Any]:
    """The check's result as it is kept on the job: {"checked_at", "passes", "ok", "issues", ...}. `ok` is true
    when nothing is left that needs a look: every issue is fixed, or is only a note (a watermark)."""
    issues = sorted(issues, key=lambda it: (it["shot"], it["fixed"], it["kind"]))
    return {"checked_at": time.strftime("%Y-%m-%d %H:%M:%S"), "passes": passes, "ok": not open_issues(issues), "issues": issues, **more}


def open_issues(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The issues that still need a look: not fixed, and not a mere note."""
    return [it for it in issues if not it.get("fixed") and it.get("kind") not in NOTED]


def failed(why: str, **more: Any) -> dict[str, Any]:
    """The result when the check itself could not be done. Never a reason to stop the job."""
    return {"checked_at": time.strftime("%Y-%m-%d %H:%M:%S"), "passes": 0, "ok": False, "issues": [], "error": f"The check could not be run: {why}", **more}


def brief_of(qc: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The check as the board shows it per job: {"ok", "issues": how many shots still need a look, "error": whether
    the check could not be run}."""
    if not isinstance(qc, dict):
        return None
    return {"ok": bool(qc.get("ok")), "issues": len({it.get("shot") for it in open_issues(qc.get("issues") or [])}), "error": bool(qc.get("error"))}


def line(qc: dict[str, Any]) -> str:
    """One history line about a finished check."""
    if qc.get("error"):
        return qc["error"]
    left = len({it["shot"] for it in open_issues(qc["issues"])})
    cured = len({it["shot"] for it in qc["issues"] if it.get("fixed")})
    said = "no problems" if not left else f"{left} shot{'s' if left != 1 else ''} need{'' if left != 1 else 's'} a look"
    return (f"Checked the video: {said}" + (f", {cured} fixed by itself" if cured else "")
            + f" ({qc.get('frames', 0)} frames looked at, ${qc.get('cost', 0.0):.4f}, {qc.get('seconds', 0):.0f} s)")


def run(shots: list[dict[str, Any]], table: Optional[dict[str, Any]], seen: dict[str, Any], *, model: str, cache: Path, work: Path, tools: Tools,
        log: Callable[[str], None], render: Optional[Callable[[list[dict[str, Any]]], Optional[dict[str, Any]]]] = None) -> dict[str, Any]:
    """Check a rendered Short and, when `render` is given, repair it once: {"qc": the result kept on the job,
    "shots": the plan as it now stands, "seen": the render the result is about, "cost"}.

    `seen` is the render: {"video": the finished file, "plate": its caption-free copy or None, "cuts", "seconds"}.
    `render(new_shots)` renders the plan again and returns the new `seen`, or None when that could not be done (the
    caller has then put the old plan and video back). It is called at most once, and only when a candidate has
    already been seen to cure something. Never raises for trouble of its own: the result then says the check
    could not be run."""
    began, cost, frames = time.monotonic(), 0.0, 0
    done = lambda qc: {"qc": dict(qc, cost=round(cost, 6), frames=frames, seconds=round(time.monotonic() - began, 1), repaired=render is not None),
                       "shots": shots, "seen": seen, "cost": cost}
    look = lambda sh, sn, only=None, tag="a": check(sh, sn["cuts"], sn["seconds"], sn["plate"] or sn["video"], model=model, tools=tools,
                                                    work=work / tag, plate=bool(sn["plate"]), fps=assemble.PLATE_FPS if sn["plate"] else assemble.FPS, only=only)
    try:
        try:
            first = look(shots, seen)
        except (QcError, ModelError, footage.FootageError, OSError) as e:
            cost += getattr(e, "cost", 0.0)
            return done(failed(str(e).rstrip(".") + "."))
        cost, frames = cost + first["cost"], frames + first["frames"]
        sound = sound_issues(shots, seen["video"], tools.loud or loud)
        issues = first["issues"]
        if render is None or not open_issues(issues):
            return done(result(issues + sound, 1))
        try:
            plan = repairs(shots, table, issues, model=model, cache=cache, tools=tools, work=work, log=log)
        except (QcError, ModelError, footage.FootageError, OSError) as e:
            cost += getattr(e, "cost", 0.0)
            log(f"The check found problems but could not try to fix them: {e}")
            return done(result(issues + sound, 1))
        cost += plan["cost"]
        if not plan["changed"]:
            for it in issues:
                if it["shot"] in plan["tried"]:
                    it["tried"] = "Nothing better was found for this shot automatically."
            return done(result(issues + sound, 1))
        again = render(plan["shots"])
        if again is None:   # the second render failed: the first video and its plan stand, and so does what was found
            return done(result(issues + sound, 1))
        shots, seen = plan["shots"], again
        changed = set(plan["changed"])
        try:
            second = look(shots, seen, changed, "b")
        except (QcError, ModelError, footage.FootageError, OSError) as e:
            cost += getattr(e, "cost", 0.0)
            log(f"The repaired shots could not be checked again: {e}")
            second = None
        final = [it for it in issues if it["shot"] not in changed]
        how = {"slid": "The picture was slid onto the subject.", "swapped": "The shot was moved to other footage."}
        for i in sorted(changed):
            now = None if second is None else [it for it in second["issues"] if it["shot"] == i]
            if now is None:
                final += [dict(it, tried=how[plan["changed"][i]] + " It could not be checked again.") for it in issues if it["shot"] == i]
            elif open_issues(now):
                final += [dict(it, tried=how[plan["changed"][i]] + " That did not cure it.") for it in now]
            else:
                final += [dict(it, fixed=True, how=how[plan["changed"][i]]) for it in issues if it["shot"] == i and it["kind"] not in NOTED] + now
        if second is not None:
            cost, frames = cost + second["cost"], frames + second["frames"]
        for it in final:
            if not it.get("fixed") and it["shot"] in plan["tried"] and it["shot"] not in changed:
                it["tried"] = "Nothing better was found for this shot automatically."
        return done(result(final + sound_issues(shots, seen["video"], tools.loud or loud), 2))
    finally:
        shutil.rmtree(work, ignore_errors=True)
