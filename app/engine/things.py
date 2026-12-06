"""The things of a game that a Short may stop to explain: a menu, a skill, an item, a character, a boss, a place.

Written by hand, one file per game, beside that game's index of the user's recordings (`<index folder>/<game>/things.json`),
so the names are the real ones and the pictures are known to be right:

    {"version": 1, "game": "Path of Exile 2",
     "things": [{"name": "Passive Skill Tree", "group": "menu", "also": ["passive tree", "skill tree"],
                 "what": "a huge web of small round nodes joined by lines on a dark background",
                 "shots": ["things/passive-tree.jpg"], "from": "https://wiki.example/Passive_Skill_Tree",
                 "seen": [{"file": "J:\Recordings\POE 2\2025-12-14 07-36-12.mp4", "start": 812.0, "end": 840.0},
                          {"video": "dQw4w9WgXcQ", "start": 95.0, "end": 130.0}]}]}

- "name" is what a block of shots about the thing is called (shots.py), "group" the broader kind that footage falls
  back to when the thing itself cannot be found, "also" the other ways a script may say it, "what" how it looks on
  screen (given to the planner and to the matcher). "shots" are reference pictures and "from" the page the entry was
  checked against, both kept for the people who keep the file.
- "seen" is where the thing is KNOWN to be on screen: a stretch of one of the user's recordings ("file") or of a
  YouTube video ("video", its id), in seconds. A block about the thing is given that footage first (`sources`),
  before anything is searched for: it is the only footage known to show the right thing. Other keys of an entry
  (a "patch" the footage is from, a "note") are for the people who keep the file and are not read.

A game without a file, or a thing that is not in it, is no trouble: the planner then names the thing itself.
Reading never raises.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

MOST = 80   # things of one game given to a model
MOST_SEEN = 3            # stretches of one thing made into sources for one Short
LONGEST_SEEN = 90.0      # seconds of one stretch that are used


def _clean(v: Any, limit: int) -> str:
    return " ".join(str(v or "").split())[:limit]


def read(path: Path) -> list[dict[str, Any]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for t in (raw.get("things") if isinstance(raw, dict) else None) or []:
        if not isinstance(t, dict):
            continue
        name, group = _clean(t.get("name"), 80), _clean(t.get("group"), 30).lower()
        if name and group:
            also = [_clean(a, 80) for a in t.get("also") or [] if isinstance(a, str) and a.strip()] if isinstance(t.get("also"), list) else []
            seen = []
            for s in t.get("seen") or [] if isinstance(t.get("seen"), list) else []:
                try:
                    a, b = float(s["start"]), float(s["end"])
                except (KeyError, TypeError, ValueError):
                    continue
                where = {"file": s["file"]} if isinstance(s.get("file"), str) and s["file"] else {"video": s["video"]} if isinstance(s.get("video"), str) and s["video"] else None
                if where and b - a >= 2.0 and a >= 0:
                    seen.append(dict(where, start=a, end=min(b, a + LONGEST_SEEN)))
            out.append({"name": name, "group": group, "also": also, "what": _clean(t.get("what"), 200), "seen": seen, "dir": path.parent})
    return out[:MOST]


def _whole(video: str, cache: Path) -> Path:
    """A whole video for cutting stretches out of, however long it is (a two-hour keynote is over the size the
    Footage stage accepts for a trailer). Kept in the cache, so several stretches of one video cost one download."""
    from . import footage
    dest = cache / f"{video}.whole.mp4"
    if dest.is_file() and dest.stat().st_size > 100_000:
        return dest
    cache.mkdir(parents=True, exist_ok=True)
    p = footage._run([footage._tool("yt-dlp", "SHORTS_PIPELINE_YTDLP"), "--no-warnings", "--no-playlist", "-f", "bv*[height<=1080][ext=mp4]/bv*[height<=1080]/b[height<=1080]",
                      "--remux-video", "mp4", "--max-filesize", "6G", "-o", str(cache / f"{video}.whole.%(ext)s"), f"https://www.youtube.com/watch?v={video}"], 1800)
    if p.returncode != 0 or not dest.is_file():
        last = next((l for l in reversed((p.stderr or p.stdout or "").splitlines()) if l.strip()), "")
        raise footage.FootageError(f"the video could not be downloaded. {last[:160]}".strip())
    return dest


def sources(thing: dict[str, Any], cache: Path, log: Any) -> list[dict[str, Any]]:
    """The footage a thing is known to be in, as sources for the Footage stage, each marked with the thing's name
    (`topic`). Each stretch, of a recording or of a YouTube video, is cut out once and kept in `<game>/things/clips/`,
    so the Footage stage only ever reads a short clip. One that cannot be had is skipped and said."""
    import hashlib
    from . import footage, own
    out: list[dict[str, Any]] = []
    for s in thing.get("seen", [])[:MOST_SEEN]:
        try:
            mine = "file" in s
            if mine and not Path(s["file"]).is_file():
                log(f"\"{thing['name']}\": the recording the game file points at is not there ({Path(s['file']).name}).")
                continue
            where = s["file"].lower() if mine else f"video:{s['video']}"
            clip = thing["dir"] / "things" / "clips" / (hashlib.sha1(f"{where}|{s['start']:.2f}|{s['end']:.2f}".encode()).hexdigest()[:12] + ".mp4")
            if not clip.is_file():
                own._cut(s if mine else {"file": str(_whole(s["video"], cache)), "start": s["start"], "end": s["end"]}, clip)
            secs = footage.seconds_of(clip)
            src = {"file": str(clip), "label": f"{'Your recording' if mine else 'On file'} · {thing['name']}", "credit": None, "seconds": secs, "cuts": footage.scene_cuts(clip),
                   "trailer": False, "crop": footage.black_bars(clip, secs), "dark": [], "topic": thing["name"]}   # a menu is often a dark screen: a stretch checked by eye is not second-guessed
            if not mine:
                src["url"] = f"https://www.youtube.com/watch?v={s['video']}"
            out.append(src)
        except (footage.FootageError, OSError) as e:
            log(f"\"{thing['name']}\": one stretch from the game file could not be used ({e}).")
    return out


def of(folder: Optional[Path], game: str) -> list[dict[str, Any]]:
    """The things on file for a game, found by the game's name, its folder's name or another spelling of either."""
    from . import footage, shots
    if not folder or not game or not folder.is_dir():
        return []
    want = footage._key(game)
    try:
        files = sorted(p / "things.json" for p in folder.iterdir() if p.is_dir() and (p / "things.json").is_file())
    except OSError:
        return []
    for exact in (True, False):
        for f in files:
            try:
                named = _clean((json.loads(f.read_text(encoding="utf-8")) or {}).get("game"), 80)
            except (OSError, ValueError, AttributeError):
                named = ""
            names = [n for n in (named, f.parent.name) if n]
            if (exact and want in {footage._key(n) for n in names}) or (not exact and any(shots.same_subject(n, game) for n in names)):
                return read(f)
    return []


def find(things: list[dict[str, Any]], said: str) -> Optional[dict[str, Any]]:
    """The thing a name means: its own name or one of its other names, whatever the capitals and punctuation."""
    key = "".join(c for c in said.casefold() if c.isalnum())
    if not key:
        return None
    for t in things:
        if key in {"".join(c for c in n.casefold() if c.isalnum()) for n in [t["name"]] + t["also"]}:
            return t
    return None
