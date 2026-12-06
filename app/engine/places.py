"""Where a shot's footage can be moved to by hand, once the Short is rendered.

The Footage stage knows, for every source it used, where the hard cuts and the title cards are. That used to be
thrown away once the shots were placed. It is now kept on the job (`table`), so the editor can offer other places
for a shot (`options`) and check a place the user picked (`move`) under the same rules the stage itself placed by:
footage of the shot's own subject, no cut inside the shot, no card or black, not a trailer's first or last seconds.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from . import assemble, footage, match, procs

MAX_OPTIONS = 40
FRAME_SIZE = (270, 405)   # a thumbnail of the game picture: 270 wide, in the picture's own 2:3 shape
# The thumbnails folder is a cache and is kept small (`trim_frames`): at most this many files and bytes (a frame is
# 15 to 25 KB, so the count is what bites: about 80 MB). The longest unused go first, down to four fifths.
FRAMES_MAX, FRAMES_MAX_BYTES = 4000, 150 * 1024 * 1024
FRAMES_YOUNG = 600.0      # seconds a frame is safe from tidying after it was made or last shown: it may be on its way to the screen
_MAKING = [threading.Lock() for _ in range(32)]   # one frame is made by one request at a time; which lock, by the frame's name


class MoveError(Exception):
    """A shot cannot be put where it was asked to go. The message is plain words, shown to the user as is."""


def table(subjects: list[dict[str, Any]], sources_of: dict[str, list[dict[str, Any]]], wants_of: Optional[dict[str, Any]], count: int) -> dict[str, Any]:
    """What the Footage stage found, in the shape kept on the job: {"sources": [one row per source file, in the
    order of the subjects], "wants": per shot, the places the matcher asked for, best first}. A shot's `src` is its
    source's number in that list, and so is `src` in a wish."""
    rows: list[dict[str, Any]] = []
    first: dict[str, int] = {}
    for sub in subjects:
        first[sub["name"]] = len(rows)
        for src in sources_of.get(sub["name"]) or []:
            rows.append({"file": str(src.get("file") or ""), "label": str(src.get("label") or ""), "credit": src.get("credit"),
                         "seconds": float(src.get("seconds") or 0.0), "cuts": [float(c) for c in src.get("cuts") or []],
                         "dark": [[float(a), float(b)] for a, b in src.get("dark") or []], "trailer": bool(src.get("trailer")),
                         "crop": src.get("crop"), "subject": sub["name"], **({"own": True} if src.get("own") else {})})
    wants: list[list[dict[str, Any]]] = [[] for _ in range(count)]
    for sub in subjects:
        try:
            for i, wishes in zip(sub["shots"], (wants_of or {}).get(sub["name"]) or []):
                wants[i] = [{"src": first[sub["name"]] + int(w["source"]), "at": float(w["at"]), "fit": int(w.get("fit") or 1), "what": str(w.get("what") or "")}
                            for w in wishes if 0 <= int(w["source"]) < len(sources_of.get(sub["name"]) or [])]
        except (KeyError, TypeError, ValueError):  # a matcher's answer in the wrong shape: the places are still offered, in time order
            continue
    return {"sources": rows, "wants": wants}


def with_src(shots: list[dict[str, Any]], tab: dict[str, Any]) -> list[dict[str, Any]]:
    """The shots, each saying which source its footage is from (`src`; None for a shot with no footage)."""
    number = {row["file"]: k for k, row in reversed(list(enumerate(tab["sources"])))}
    return [dict(s, src=number.get(str(s.get("file") or ""))) for s in shots]


CLIP_STAYS = "This shot plays a clip with its own picture and sound, so it stays on the clip. Its picture can still be slid."


def with_clip_rows(tab: dict[str, Any], shots: list[dict[str, Any]]) -> dict[str, Any]:
    """The table with a row more for the file of each played clip (a shot with `clip`, clips.mark_shots), so such a
    shot has a `src` like any other: its picture can be slid and looked at. The row is marked `clip` and is never
    offered to any shot as footage (`_mine`); the clip shot itself cannot be moved off it (`move`)."""
    rows = list(tab["sources"])
    have = {r["file"] for r in rows}
    for s in shots:
        file = s.get("file")
        if not s.get("clip") or not file or file in have:
            continue
        have.add(file)
        try:
            secs = footage.seconds_of(Path(file))
        except (footage.FootageError, OSError):
            secs = 0.0
        rows.append({"file": file, "label": str(s.get("source") or Path(file).name), "credit": s.get("credit"), "seconds": secs, "cuts": [], "dark": [],
                     "trailer": False, "crop": None, "subject": "", "clip": True})
    return dict(tab, sources=rows)


def table_from_shots(shots: list[dict[str, Any]], cache: Path) -> dict[str, Any]:
    """The same table for a Short made before it was kept: every file its shots use is read again for its cuts and
    black stretches (about 10 s for a trailer, several at once), and the cards come from its saved scene list.
    Raises footage.FootageError when a file cannot be read."""
    files: dict[str, dict[str, Any]] = {}
    for s in shots:
        if s.get("file") and not s.get("missing") and s["file"] not in files:
            files[s["file"]] = s

    def read(file: str) -> dict[str, Any]:
        s, path = files[file], Path(file)
        secs = footage.seconds_of(path)
        row = {"file": file, "label": re.split(r" · shows: ", str(s.get("source") or path.name))[0], "credit": s.get("credit"), "seconds": secs,
               "cuts": footage.scene_cuts(path), "dark": [list(d) for d in footage.dark_spans(path)], "trailer": path.parent == cache,
               "crop": s.get("crop"), "subject": str(s.get("fallback") or s.get("subject") or s.get("game") or "")}
        if s.get("clip"):   # a played clip's file is that shot's alone, never footage for another
            row["clip"] = True
        cards = [[sc["start"], sc["end"]] for sc in match.load(match.cache_file(row, cache), row) or [] if sc["card"]]
        row["dark"] = sorted(row["dark"] + cards)
        return row

    return {"sources": procs.together([lambda f=f: read(f) for f in files], footage.SUBJECTS_AT_ONCE), "wants": [[] for _ in shots]}


def signature(shots: list[dict[str, Any]]) -> list[list[Any]]:
    """What of the shots a render depends on. Two plans with the same signature give the same picture.
    Where a shot's picture was slid to (`focus_x`) is added only when it has been, so a Short rendered before
    framing still matches its own record."""
    return [[s.get("file"), s.get("at"), s.get("crop"), s.get("start"), s.get("end")] + ([f] if (f := assemble.focus_of(s)) is not None else []) for s in shots]


def moved(was: list[list[Any]], now: list[list[Any]]) -> list[int]:
    """Which shots of `now` do not show what the video rendered from `was` shows at their time (both are signatures).
    A shot shows the same when it lies inside one rendered shot, on the same footage framed the same way, and its
    place in the footage is the rendered shot's, moved on by as much as it starts later. So the halves of a split
    shot have not moved, and neither has a shot whose end was pulled in."""
    def same(n: list[Any]) -> bool:
        for r in was:
            try:
                if (r[0] == n[0] and r[2] == n[2] and list(r[5:]) == list(n[5:]) and r[3] - 0.011 <= n[3] and n[4] <= r[4] + 0.011
                        and abs((n[1] - r[1]) - (n[3] - r[3])) < 0.011):
                    return True
            except (TypeError, IndexError):
                continue
        return False
    return [i for i, n in enumerate(now) if not (i < len(was) and len(was) == len(now) and list(was[i]) == n) and not same(n)]


def slide_room(row: dict[str, Any]) -> tuple[float, float]:
    """How far a shot on this source can be slid: the lowest and highest `focus_x` that keep the strip the Short
    shows inside the picture (0.19 to 0.81 for a 16:9 source). Both 0.5 when there is nothing to slide: an upright
    source shows whole across, and so does one whose size cannot be read."""
    size = footage.picture_size(row.get("file"), row.get("crop"))
    share = assemble.visible_share(*size) if size else 1.0
    return (0.5, 0.5) if share >= 0.999 else (round(share / 2, 4), round(1 - share / 2, 4))


def scene_focus(row: dict[str, Any], scene: Optional[dict[str, Any]]) -> Optional[float]:
    """Where a shot placed in a described scene starts out: on the scene's own subject when it has one (as it was
    seen when the source was described), inside what the footage allows; None, the middle, otherwise."""
    focus = assemble.focus_of(scene or {}) if (scene or {}).get("framing") == "subject" else None
    low, high = slide_room(row)
    return None if focus is None or low >= high else round(min(high, max(low, focus)), 4)


def slide(shots: list[dict[str, Any]], i: int, tab: dict[str, Any], focus: Any) -> dict[str, Any]:
    """Shot `i` with its picture slid to `focus` (0 = the left edge of the footage, 1 = the right; None = back to
    the middle), kept inside what the footage allows. Raises MoveError, in plain words, when that is not a place."""
    shot, rows = shots[i], tab["sources"]
    src = shot.get("src")
    if isinstance(src, bool) or not isinstance(src, int) or not 0 <= src < len(rows):
        raise MoveError("This shot has no footage to slide.")
    if focus is not None and (isinstance(focus, bool) or not isinstance(focus, (int, float)) or focus != focus or not 0 <= focus <= 1):
        raise MoveError("Say where to slide the picture as a number from 0 (far left) to 1 (far right).")
    low, high = slide_room(rows[src])
    if focus is None or low >= high:
        return dict(shot, focus_x=None)
    return dict(shot, focus_x=round(min(high, max(low, float(focus))), 4))


def _mine(shot: dict[str, Any], tab: dict[str, Any]) -> list[int]:
    """The sources a shot may use: those of its own subject, or, when its subject has none (the shot borrows
    another subject's footage), those of the subject it shows now."""
    rows = tab["sources"]
    own = str(shot.get("subject") or shot.get("game") or "")
    mine = [k for k, row in enumerate(rows) if row["subject"] == own and not row.get("clip")]
    src = shot.get("src")
    if not mine and isinstance(src, int) and 0 <= src < len(rows):
        mine = [k for k, row in enumerate(rows) if row["subject"] == rows[src]["subject"] and not row.get("clip")]
    return mine


def _taken(shots: list[dict[str, Any]], i: int, file: str) -> list[tuple[float, float]]:
    """The stretches of one file that the other shots show, with the same margin the Footage stage keeps."""
    return [(o["at"] - 0.4, o["at"] + o["end"] - o["start"] + 0.4) for j, o in enumerate(shots)
            if j != i and o.get("file") == file and isinstance(o.get("at"), (int, float))]


def _scenes(row: dict[str, Any], cache: Path) -> list[dict[str, Any]]:
    """A source's scenes as the match stage described them, or, when it never did, its clear stretches undescribed."""
    saved = match.load(match.cache_file(row, cache), row)
    if saved is not None:
        return [s for s in saved if not s["card"]]
    return [{"start": a, "end": b, "what": ""} for a, b in match.windows(row)]


def options(shots: list[dict[str, Any]], i: int, tab: dict[str, Any], cache: Path) -> dict[str, Any]:
    """Every place shot `i` could be moved to: {"sources": [{"src", "label", "seconds"}], "options": [{"src", "at",
    "what", "seconds", "focus_x"}], "slide": [lowest, highest `focus_x` the shot's own footage allows; equal when
    there is nothing to slide]}. `at` is where the shot would start, seated around the scene's middle inside one
    clear stretch and clear of what the other shots show; `seconds` is how long that clear stretch is; `what` is
    what the scene shows (empty when it was never described); `focus_x` is where the picture would sit across
    that footage (None = the middle). The matcher's own picks for this shot come first, best first; the rest
    follow source by source in time order. At most MAX_OPTIONS.
    A shot that plays a clip is offered nowhere else (its footage is the clip) and says so with "clip": true; how
    far its picture can slide is still given."""
    shot, rows = shots[i], tab["sources"]
    if shot.get("clip"):
        src = shot.get("src")
        own = isinstance(src, int) and not isinstance(src, bool) and 0 <= src < len(rows)
        return {"sources": [{"src": src, "label": rows[src]["label"], "seconds": round(rows[src]["seconds"], 2)}] if own else [],
                "options": [], "slide": list(slide_room(rows[src]) if own else (0.5, 0.5)), "clip": True}
    need = shot["end"] - shot["start"]
    mine = _mine(shot, tab)
    out: list[dict[str, Any]] = []
    seen: set[tuple[int, float]] = set()

    scenes = {k: _scenes(rows[k], cache) for k in mine}

    def offer(k: int, mid: float, what: str) -> None:
        row = rows[k]
        at = footage._seat(row, mid, need, _taken(shots, i, row["file"]))
        if at is None or (k, at) in seen or len(out) >= MAX_OPTIONS:
            return
        seen.add((k, at))
        run = next(((a, b) for a, b in footage.runs(row) if a <= mid <= b), (at, at + need))
        scene = next((s for s in scenes[k] if s["start"] <= at + need / 2 <= s["end"]), None)
        out.append({"src": k, "at": at, "what": what, "seconds": round(run[1] - run[0], 2), "focus_x": scene_focus(row, scene), **({"own": True} if row.get("own") else {})})

    wishes = tab.get("wants") or []
    for w in sorted(wishes[i] if i < len(wishes) else [], key=lambda w: -w["fit"]):
        if w["src"] in mine:
            offer(w["src"], w["at"], w["what"])
    for k in mine:  # the user's own clips next, one place each (the middle), so a long trailer cannot crowd them out
        if rows[k].get("own") and scenes[k]:
            offer(k, rows[k]["seconds"] / 2, scenes[k][0]["what"])
    for k in mine:
        for s in scenes[k] if not rows[k].get("own") else []:
            offer(k, (s["start"] + s["end"]) / 2, s["what"])
    src = shot.get("src")
    room = slide_room(rows[src]) if isinstance(src, int) and not isinstance(src, bool) and 0 <= src < len(rows) else (0.5, 0.5)
    return {"sources": [{"src": k, "label": rows[k]["label"], "seconds": round(rows[k]["seconds"], 2)} for k in mine], "options": out, "slide": list(room)}


def move(shots: list[dict[str, Any]], i: int, tab: dict[str, Any], src: Any, at: Any, cache: Path) -> dict[str, Any]:
    """Shot `i` as it would be on source `src` starting at `at` seconds. Raises MoveError, in plain words, when the
    shot does not fit there, or plays a clip (its footage is the clip)."""
    shot, rows = shots[i], tab["sources"]
    if shot.get("clip"):
        raise MoveError(CLIP_STAYS)
    if isinstance(src, bool) or not isinstance(src, int) or src not in _mine(shot, tab):
        raise MoveError("That footage is not for this shot. Pick one of the places offered for it.")
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not 0 <= at < 86400:
        raise MoveError("Say where the shot should start, in seconds into the footage.")
    row, need, at = rows[src], shot["end"] - shot["start"], round(float(at), 2)
    if not Path(row["file"]).is_file():
        raise MoveError("That footage file is no longer on this PC.")
    low, high = footage._usable(row)
    if not any(a - 0.011 <= at and at + need <= b + 0.011 for a, b in footage.runs(row)):
        if at + need > high + 0.011:
            raise MoveError(f"That is too close to the end. The shot lasts {need:.1f} s and this footage can be used up to {high:.1f} s"
                            + (" (a trailer's last 5 s are not used)." if high < row["seconds"] - 1 else "."))
        if at < low - 0.011:
            raise MoveError(f"A trailer's first {low:g} s are not used: they are ratings and logos. Start at {low:g} s or later.")
        if any(a < at + need and b > at for a, b in row["dark"]):
            raise MoveError("That stretch runs onto a title card or black frames. Pick a place clear of them.")
        cut = next((c for c in row["cuts"] if at < c < at + need), None)
        raise MoveError(f"There is a cut at {cut:.1f} s, inside that stretch. Start after it, or early enough to end before it." if cut is not None
                        else "The shot does not fit there. Pick one of the places offered for it.")
    mid = at + need / 2
    scene = next((s for s in _scenes(row, cache) if s["start"] <= mid <= s["end"] and s["what"]), None) or {}
    what = scene.get("what")
    own = str(shot.get("subject") or shot.get("game") or "")
    moved = dict(shot, file=row["file"], at=at, src=src, missing=False, credit=row["credit"], crop=row["crop"], scene=what,
                 source=row["label"] + (f" · shows: {what}" if what else ""), fallback=None if row["subject"] == own else row["subject"])
    was = shot.get("at") if shot.get("file") == row["file"] and isinstance(shot.get("at"), (int, float)) else None
    if was is None or not (scene and scene["start"] <= was + need / 2 <= scene["end"]):
        # Another scene: where the old picture was slid to says nothing about this one. It starts where this scene's
        # own subject was seen when it was described, or in the middle. (A nudge inside one scene keeps its place.)
        # A Short whose footage was never framed (made before framing) gains nothing here: it stays as it was.
        if "focus_x" in shot or "framing" in shot or scene.get("framing") in ("gameplay", "subject"):
            moved.update(focus_x=scene_focus(row, scene), framing=scene.get("framing") or "unknown")
    return moved


def frame(row: dict[str, Any], at: float, folder: Path, focus: Optional[float] = None) -> Path:
    """One small JPEG of a source at a time, cut to the game picture as the Short shows it: from the middle of the
    footage, or slid to `focus` (a shot's `focus_x`). Made with one ffmpeg run and kept in `folder` under a name made
    from the file, its size and time, the moment and the focus, so it is made once.
    Raises footage.FootageError when the frame cannot be read."""
    path = Path(row["file"])
    try:
        st = path.stat()
    except OSError:
        raise footage.FootageError("That footage file is no longer on this PC.") from None
    crop = row.get("crop")
    bars = f"crop={crop}," if isinstance(crop, str) and re.fullmatch(r"\d+:\d+:\d+:\d+", crop) else ""
    focus = assemble.focus_of({"focus_x": focus})
    slid = "" if focus is None else f"|{focus:.3f}"   # nothing for the middle, so the frames made before framing are still found
    name = hashlib.sha1(f"{str(path).lower()}|{st.st_size}|{st.st_mtime_ns}|{bars}|{at:.2f}{slid}".encode("utf-8")).hexdigest()[:24]
    out = folder / f"{name}.jpg"

    def made() -> bool:
        try:
            return out.is_file() and out.stat().st_size > 200
        except OSError:   # Windows, for the instant another request swaps the file in
            return False

    # Several requests for the same frame arrive together (a timeline and a card showing one shot). They take turns:
    # the first makes it, the rest find it made. Each run also writes a temp file of its own name and swaps the
    # finished picture in whole, so nothing ever reads or removes a half-made file, another program's included.
    # (One shared temp name failed 9 rounds in 12 when a frame was asked for 4 times at once, 2026-12-01.)
    with _MAKING[int(name[:8], 16) % len(_MAKING)]:
        return _make_frame(path, at, bars, out, made, focus)


def _make_frame(path: Path, at: float, bars: str, out: Path, made: Any, focus: Optional[float] = None) -> Path:
    if made():
        try:
            os.utime(out)   # shown again: the tidying (`trim_frames`) drops the longest unused first
        except OSError:
            pass
        return out
    folder = out.parent
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{out.stem}.{uuid.uuid4().hex[:12]}.part.jpg"
    w, h = FRAME_SIZE
    try:
        p = procs.run([footage._tool("ffmpeg", "SHORTS_PIPELINE_FFMPEG"), "-hide_banner", "-nostdin", "-v", "error", "-y", "-ss", f"{at:.2f}", "-i", str(path),
                       "-frames:v", "1", "-vf", f"{bars}scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}{assemble._slide(w, focus)},format=yuvj444p", "-q:v", "4", "-f", "image2", str(tmp)],
                      capture_output=True, timeout=60, stdin=subprocess.DEVNULL, creationflags=footage.NO_WINDOW)
        if p.returncode == 0 and tmp.is_file() and tmp.stat().st_size >= 200:
            tmp.replace(out)
    except (OSError, subprocess.TimeoutExpired):
        pass   # ffmpeg did not run, or the swap lost to another request's (Windows refuses it while the file is being sent)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    if made():   # this request's frame, or the same one finished meanwhile by another program
        return out
    raise footage.FootageError(f"A frame could not be read from {path.name}.")


def trim_frames(folder: Path, most: Optional[int] = None, most_bytes: Optional[int] = None, young: Optional[float] = None) -> int:
    """Keep the thumbnails folder inside its bounds: when it holds more than `most` files or `most_bytes`, the ones
    unused for longest are deleted until it is at four fifths of both. A frame made or shown in the last `young`
    seconds is never touched, and a half-made file is removed only once it is that old (its request is long over).
    Returns how many files were deleted. Never raises: a frame that is gone is simply made again when asked for."""
    most, most_bytes = FRAMES_MAX if most is None else most, FRAMES_MAX_BYTES if most_bytes is None else most_bytes
    young = FRAMES_YOUNG if young is None else young
    now, files, gone = time.time(), [], 0
    try:
        with os.scandir(folder) as entries:
            for e in entries:
                try:
                    if not e.name.endswith(".jpg") or not e.is_file(follow_symlinks=False):
                        continue
                    st = e.stat()
                    if e.name.endswith(".part.jpg"):
                        if now - st.st_mtime > young:
                            os.unlink(e.path)
                            gone += 1
                    else:
                        files.append((st.st_mtime, st.st_size, e.path))
                except OSError:
                    continue
    except OSError:
        return gone
    count, size = len(files), sum(f[1] for f in files)
    if count <= most and size <= most_bytes:
        return gone
    for mtime, length, path in sorted(files):
        if (count <= most * 4 // 5 and size <= most_bytes * 4 // 5) or now - mtime <= young:
            break   # sorted oldest first: everything after this one is younger still
        try:
            os.unlink(path)
        except OSError:
            continue
        count, size, gone = count - 1, size - length, gone + 1
    return gone
