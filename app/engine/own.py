"""The user's own recordings as footage.

The recordings are far too large to clip in advance (thousands of GB), so they are indexed instead, outside this app:
one folder per game holding `index.json`, which lists the stretches of each recording worth showing (what kind of
moment, how good, a few words on what happens). This module reads those indexes and nothing else of the recordings
until a Short needs a stretch. Then that stretch alone is cut out to a small file, kept beside the index
(`<game folder>/clips/`), and listed in `clips.json` there with the jobs that used it, so:
  - the same stretch is never cut twice (a later Short, or the editor, finds the file already made);
  - the stretches used least are taken first, so Shorts do not keep showing the same moments;
  - the editor can offer every clip already made for a game as a place for a shot.
A clip is silent (the Short has its own sound) and has no cuts in it: it is one unbroken piece of play.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from . import assemble, footage, match
from .shots import same_subject

SEEN = ("driving", "crash", "death", "npc")   # moments of an open-world game picked out by eye, as the moments of action are: good wherever they are cut
KINDS = ("combat", "traversal", "drop", "cinematic") + SEEN   # the kinds of moment worth showing; menus, hubs and the desktop are not
MIN_QUALITY = 2          # of 0 to 3, as the index marks each stretch
MIN_SECONDS = 4.0        # a shorter stretch cannot hold a shot with room to seat it
AUTO_SHARE = 0.4         # "Automatic": this much of a game's shots show the user's own footage, where it is indexed
MAX_CLIPS = 12           # per game per Short
SHOWN_SAVED = 12         # saved clips offered to one shot in the editor
ASKED = {              # a kind of moment other than a fight, and the words of a shot that ask for it
    "drop": ("drop pod", "drop pods", "hellpod", "drops in", "drop in", "dropping in", "dropping into", "landing", "lands on", "deploy"),
    "traversal": ("running", "sprinting", "exploring", "walking", "traversal", "on foot"),
    "cinematic": ("cutscene", "cinematic", "intro"),
    "driving": ("driving", "drive", "drives", "car", "cars", "chase", "chases", "speeding", "racing", "race", "vehicle", "vehicles", "highway", "traffic"),
    "crash": ("crash", "crashes", "crashing", "crashed", "wreck", "wrecks", "collision", "explosion", "explodes"),
    "death": ("die", "dies", "died", "dying", "death", "deaths", "killed", "wasted", "busted"),
    "npc": ("npc", "npcs", "pedestrian", "pedestrians", "crowd", "crowds", "strangers", "bystander", "bystanders", "living world"),
}
TAG = "\x00own"          # ends the name of the half of a subject that is filled from own footage (stages.real_footage)
_LOCK = threading.Lock()
_READ: dict[str, tuple[float, Optional[dict[str, Any]]]] = {}   # index files already read, by path, with their time stamp


def _raw(path: Path) -> Optional[dict[str, Any]]:
    """An index file, read once per change of the file. None when it is not one."""
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return None
    with _LOCK:
        had = _READ.get(str(path))
        if had and had[0] == stamp:
            return had[1]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("recordings"), list):
            raw = None
    except (OSError, ValueError):
        raw = None
    with _LOCK:
        _READ[str(path)] = (stamp, raw)
    return raw


def clip_name(file: str, start: float) -> str:
    return hashlib.sha1(file.lower().encode("utf-8")).hexdigest()[:8] + f"_{int(round(start * 1000)):09d}.mp4"


def _stretches(raw: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for rec in raw["recordings"]:
        file = str((rec or {}).get("file") or "")
        for s in (rec or {}).get("stretches") or []:
            try:
                a, b, q = float(s["start"]), float(s["end"]), int(s.get("quality") or 0)
            except (KeyError, TypeError, ValueError):
                continue
            if file and s.get("kind") in KINDS and q >= MIN_QUALITY and b - a >= MIN_SECONDS:
                out.append({"file": file, "start": a, "end": b, "kind": s["kind"], "quality": q,
                            "note": " ".join(str(s.get("note") or "").split())[:120], "name": clip_name(file, a),
                            "action": s.get("action") is True})
    return out


def _all(folder: Optional[Path]) -> list[dict[str, Any]]:
    """Every index in the folder: [{"game", "names", "dir", "stretches"}]."""
    if not folder or not folder.is_dir():
        return []
    out = []
    try:
        dirs = sorted(p for p in folder.iterdir() if p.is_dir())
    except OSError:
        return []
    for p in dirs:
        raw = _raw(p / "index.json")
        if raw:
            game = str(raw.get("game") or p.name)
            out.append({"game": game, "names": [game, p.name, str(raw.get("folder") or "")], "dir": p, "stretches": _stretches(raw)})
    return out


def find(folder: Optional[Path], game: str) -> Optional[dict[str, Any]]:
    """The index for a game, by its name, its folder's name, or another way of naming the same game. None when the
    game is not indexed or has no stretch worth showing."""
    want = footage._key(game)
    if not want:
        return None
    found = [x for x in _all(folder) if x["stretches"]]
    return (next((x for x in found if want in {footage._key(n) for n in x["names"]}), None)
            or next((x for x in found if any(n and same_subject(n, game) for n in x["names"])), None))


_GAMES: dict[str, tuple[float, list[dict[str, Any]]]] = {}   # what `games` last said of a folder, and when


def games(folder: Optional[Path], fresh: bool = False) -> list[dict[str, Any]]:
    """What is indexed, for the interface: [{"game", "stretches", "minutes", "saved"}]. Asked for with every change
    on the board, so an answer is good for two seconds (`fresh` looks again now)."""
    had = _GAMES.get(str(folder))
    if had and not fresh and time.monotonic() - had[0] < 2.0:
        return had[1]
    out = _games(folder)
    _GAMES[str(folder)] = (time.monotonic(), out)
    return out


def _games(folder: Optional[Path]) -> list[dict[str, Any]]:
    return [{"game": x["game"], "stretches": len(x["stretches"]), "minutes": round(sum(s["end"] - s["start"] for s in x["stretches"]) / 60),
             "saved": sum(1 for name in ledger(x["dir"]) if (x["dir"] / "clips" / name).is_file())} for x in _all(folder)]


# -- the clips already made -------------------------------------------------------------------------
def ledger(folder: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = json.loads((folder / "clips" / "clips.json").read_text(encoding="utf-8"))
        return {str(k): v for k, v in raw["clips"].items() if isinstance(v, dict)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _keep(folder: Path, change: Callable[[dict[str, dict[str, Any]]], None]) -> None:
    with _LOCK:
        clips = ledger(folder)
        change(clips)
        path = folder / "clips" / "clips.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "clips": clips}, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)


def mark(idx: dict[str, Any], files: list[str], job_id: int) -> None:
    """Note that a job shows these clips, so later Shorts reach for others first."""
    names = {Path(f).name for f in files}

    def change(clips: dict[str, dict[str, Any]]) -> None:
        for name in names:
            if name in clips:
                clips[name]["jobs"] = sorted(set(clips[name].get("jobs") or []) | {job_id})
    if names:
        _keep(idx["dir"], change)


def _source(idx: dict[str, Any], name: str, rec: dict[str, Any]) -> dict[str, Any]:
    return {"file": str(idx["dir"] / "clips" / name), "label": f"Your footage · {idx['game']}", "credit": None, "seconds": float(rec["seconds"]),
            "cuts": [], "trailer": False, "crop": None, "dark": [tuple(d) for d in rec.get("dark") or []], "own": True,
            "action": rec.get("action") is True, "what": str(rec.get("note") or rec.get("kind") or "gameplay")}


def _describe(src: dict[str, Any], cache: Path) -> None:
    """Write the clip's scene list from what the index says of it, so the matcher and the editor know what it shows
    without a model being asked."""
    path = match.cache_file(src, cache)
    if match.load(path, src) is None:
        match.save(path, src, [{"start": a, "end": b, "what": src["what"], "mood": "", "card": False, "talking": False, "framing": "gameplay",
                                "boxes": [], "focus_x": None} for a, b in match.windows(src)], "index")


def _cut(st: dict[str, Any], out: Path) -> None:
    """Cut one stretch out of its recording, encoded afresh and capped at 12 Mbit/s (more than a YouTube trailer has): a recording of fast play runs at
    six times that, and a plain copy of 12 s would be 60 to 140 MB. On the graphics card when it can encode (about
    2 s a stretch), else on the processor (about as long as the stretch lasts)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.stem + ".part.mp4")
    want = st["end"] - st["start"]
    head = [footage._tool("ffmpeg", "SHORTS_PIPELINE_FFMPEG"), "-hide_banner", "-nostdin", "-v", "error", "-y", "-ss", f"{st['start']:.3f}", "-i", st["file"],
            "-t", f"{want:.3f}", "-map", "0:v:0", "-an", "-pix_fmt", "yuv420p"]
    ways = [["-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-maxrate", "12M", "-bufsize", "24M"]]
    if assemble.has_nvenc():
        ways.insert(0, ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "24", "-b:v", "0", "-maxrate", "12M", "-bufsize", "24M"])
    for how in ways:
        p = footage._run(head + how + ["-movflags", "+faststart", str(tmp)], 300)
        try:
            if p.returncode == 0 and tmp.is_file() and tmp.stat().st_size >= 2000 and abs(footage.seconds_of(tmp) - want) <= 1.0:
                tmp.replace(out)
                return
        except footage.FootageError:
            pass
        tmp.unlink(missing_ok=True)
    raise footage.FootageError(f"A stretch of your own footage could not be cut out ({Path(st['file']).name}).")


def take(idx: dict[str, Any], count: int, log: Callable[[str], None], *, cache: Path, avoid: frozenset[str] | set[str] = frozenset(),
         need: float = 0.0, asked: Iterable[str] = ()) -> list[dict[str, Any]]:
    """`count` clips of the game as sources, each cut out now unless its file is already there. A shot is about two
    seconds, so the picture has to hold wherever it is cut: the moments picked out by eye come first (the player
    firing start to end, and in an open-world game the drives, crashes, deaths and people: SEEN), a clip of each sort
    in turn so a Short is not all one firefight; then other fights, then the rest; the least used first within each
    (best first among equals, spread over the recordings). `asked` is what the shots say and are meant to show: a kind of moment
    they name (a drop, a run: ASKED) gets one clip of that kind ahead of the fights. `avoid` names clip files not to
    give; `need` is the shortest a clip may be. Fewer than asked, or none, when the index has no more."""
    used = ledger(idx["dir"])
    pool = sorted((s for s in idx["stretches"] if s["name"] not in avoid and s["end"] - s["start"] >= need + 0.5),
                  key=lambda s: (len((used.get(s["name"]) or {}).get("jobs") or []), -s["quality"], hashlib.sha1(s["name"].encode()).hexdigest()))
    sorts: dict[str, list[dict[str, Any]]] = {}
    for s in pool:
        if s["action"] or s["kind"] in SEEN:
            sorts.setdefault("action" if s["action"] else s["kind"], []).append(s)
    turns = [g[k] for k in range(max((len(g) for g in sorts.values()), default=0)) for g in sorts.values() if k < len(g)]
    order = (turns + [s for s in pool if not s["action"] and s["kind"] == "combat"]
             + [s for s in pool if not s["action"] and s["kind"] not in SEEN and s["kind"] != "combat"])
    said = " ".join(asked).lower()
    first = [st for st in (next((s for s in order if s["kind"] == kind), None) for kind, words in ASKED.items()
                           if any(re.search(r"\b" + re.escape(w) + r"\b", said) for w in words)) if st]
    order = first[:max(1, count // 2)] + [s for s in order if s not in first]
    out: list[dict[str, Any]] = []
    failed = 0
    for st in order:
        if len(out) >= count or failed >= 3:
            break
        file = idx["dir"] / "clips" / st["name"]
        rec = used.get(st["name"])
        try:
            if not (rec and rec.get("seconds") and file.is_file()):
                if not Path(st["file"]).is_file():
                    failed += 1
                    log(f"Your recording is not where the index says: {st['file']}")
                    continue
                _cut(st, file)
                rec = {"file": st["file"], "start": st["start"], "end": st["end"], "kind": st["kind"], "quality": st["quality"], "note": st["note"],
                       "action": st["action"], "seconds": footage.seconds_of(file), "dark": [list(d) for d in footage.dark_spans(file)], "jobs": []}
                _keep(idx["dir"], lambda clips, name=st["name"], rec=rec: clips.__setitem__(name, dict(rec, jobs=(clips.get(name) or {}).get("jobs") or [])))
            src = _source(idx, st["name"], rec)
            if not any(b - a >= max(need, match.MIN_SCENE_SECONDS) for a, b in footage.runs(src)):
                continue   # mostly black after all: a death, a loading screen
            _describe(src, cache)
            out.append(src)
        except (footage.FootageError, OSError) as e:
            failed += 1
            log(f"One stretch of your own footage was skipped: {e}")
    return out


def saved(idx: dict[str, Any], cache: Path, skip: set[str]) -> list[dict[str, Any]]:
    """The clips already made for a game, as sources, least used first; at most SHOWN_SAVED, none whose file is in
    `skip`. Where the index marks moments of action, only clips of those (and of the other moments picked out by
    eye: SEEN) are offered: an older clip of a whole stretch may show two seconds of running."""
    out = []
    only = any(s["action"] for s in idx["stretches"])
    for name, rec in sorted(ledger(idx["dir"]).items(), key=lambda kv: (len(kv[1].get("jobs") or []), kv[0])):
        file = idx["dir"] / "clips" / name
        if len(out) >= SHOWN_SAVED or str(file) in skip or not rec.get("seconds") or not file.is_file() or (only and rec.get("action") is not True and rec.get("kind") not in SEEN):
            continue
        try:
            src = _source(idx, name, rec)
            _describe(src, cache)
        except (OSError, ValueError, TypeError):
            continue
        out.append(src)
    return out


def row(src: dict[str, Any], subject: str) -> dict[str, Any]:
    """A clip as a row of a job's table of sources (places.table)."""
    return {"file": src["file"], "label": src["label"], "credit": None, "seconds": float(src["seconds"]), "cuts": [],
            "dark": [[float(a), float(b)] for a, b in src.get("dark") or []], "trailer": False, "crop": None, "subject": subject, "own": True}


# -- how much of a Short ----------------------------------------------------------------------------
def percent_of(value: Any) -> Optional[int]:
    """A share as the settings and a job keep it: None (automatic) or a whole number 0 to 100. Raises ValueError."""
    if value is None or value == "auto":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or not 0 <= value <= 100:
        raise ValueError("The share of your own footage is \"auto\" or a number from 0 to 100.")
    return int(round(value))


def pick_shots(numbers: list[int], percent: Optional[int], hook: Optional[int]) -> list[int]:
    """Which of a game's shots (`numbers`, in order) show own footage: the share asked for (AUTO_SHARE when None),
    spread evenly through them. The Short's opening shot (`hook`) keeps its trailer picture unless every shot is asked for."""
    n = len(numbers)
    k = min(n, int((AUTO_SHARE if percent is None else percent / 100) * n + 0.5))
    if k <= 0:
        return []
    picks = [numbers[int((j + 0.5) * n / k)] for j in range(k)]
    if k < n and hook in picks:
        picks[picks.index(hook)] = next(i for i in numbers if i not in picks)
    return sorted(picks)
