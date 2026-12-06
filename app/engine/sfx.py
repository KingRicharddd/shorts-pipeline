"""The sound library: the sounds the editor can place, and the music it can lay under the voice.

Sounds come from two places. "Built in" is the set shipped with the app (`sfx\\` beside this package: Earshot
renders and CC0 recordings, see sfx\\LICENSES.txt). The rest is every audio file under the user's own sounds
folder (setting `sounds_dir`), where the top folder a file sits in is its pack. Music is every audio file under
`music_dir`. Nothing is ever written into either of the user's folders.

Each sound is measured once with ffmpeg and plain Python (after ClipBait's sfx_kit.measure, which used numpy):
where its hit starts (onset), where it is loudest (peak), where it is over, and how loud it is in the band a phone
speaker plays. The measurements are kept in `<data>\\sounds.json`, keyed by what the file is listed as (a sound or
a music track), its path, size and time, so a pack of thousands is measured once, in the background, and listing it
never waits for that. Only what ffmpeg really found is remembered: a file that could not be read just now (its
drive dropped out, ffmpeg was missing or ran out of time) is left unmeasured and tried again.
"""
from __future__ import annotations

import array
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import wave
from itertools import accumulate
from pathlib import Path
from typing import Any, Callable, Optional

from . import procs

VERSION = 2                     # of the saved measurements; raise it when the measuring method changes (1 had sounds and tracks in one table)
RETRY_AFTER = 30.0              # seconds before a file that could not be read is tried again by itself; four times longer each time, an hour at most
RATE = 24000                    # sounds are measured at this rate: fine to a tenth of a millisecond, and quick in plain Python
MEASURE_SECONDS = 30.0          # only this much of a file is listened to (a long ambience is not a placed sound)
HOP = 0.02                      # seconds per step of the phone-band level
ENV_SECONDS = 3.0               # how much of that level is kept per sound (enough for any levelling window)
PHONE_BAND = (150, 6000)        # what a phone speaker plays; sounds are levelled on this band only
ONSET_DB, LIVE_DB = -14.0, -30.0  # the hit starts within 14 dB of the loudest 2 ms; the sound is over 30 dB under its loudest 10 ms
BUILT_IN = "Built in"
CATEGORIES = ("Impacts", "Whooshes", "Risers", "Pops", "Glitch", "Shutter", "Other")
AUDIO_TYPES = {".wav", ".mp3", ".aif", ".aiff", ".ogg", ".flac", ".m4a"}
MEDIA_TYPES = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".aif": "audio/aiff", ".aiff": "audio/aiff", ".ogg": "audio/ogg",
               ".flac": "audio/flac", ".m4a": "audio/mp4"}
MEASURE_AT_ONCE = 4
SAVE_EVERY = 200                # measurements between two saves of the cache while a pack is being worked through
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Built-in sounds are named <family>__<member>.wav. ClipBait's roles for those families (sfx_kit.ROLES), as the
# editor's categories. A family not listed is Other.
FAMILIES = {
    "Impacts": ("slam", "boom", "hit", "title", "logo", "drop", "impact", "pro_impact", "cut_hit", "sub_drop", "pro_sub_drop", "knock", "thump"),
    "Whooshes": ("whoosh", "flick", "swoosh", "slide", "pass", "whoosh_fast", "whoosh_big", "pro_whoosh_big", "swish", "swipe"),
    "Risers": ("rise", "riser", "pro_riser", "reverse_swell"),
    "Pops": ("tick", "click", "pro_pop_in", "ui_pop", "pop"),
    "Glitch": ("glitch", "pro_glitch"),
    "Shutter": ("camera", "shutter"),
}
FAMILY_CATEGORY = {family: cat for cat, families in FAMILIES.items() for family in families}
# A file of the user's has no family, so the words in its path decide (ClipBait's PACK_ROLE_WORDS, in its order,
# plus click and tick which its pop role takes). A word counts when a word of the path starts with it, so
# "Whooshes" and "hits" match but "white" and "surprise" do not.
WORDS = (("riser", "Risers"), ("rise", "Risers"), ("whoosh", "Whooshes"), ("woosh", "Whooshes"), ("swoosh", "Whooshes"),
         ("swish", "Whooshes"), ("impact", "Impacts"), ("hit", "Impacts"), ("boom", "Impacts"), ("blast", "Impacts"),
         ("punch", "Impacts"), ("crash", "Impacts"), ("glitch", "Glitch"), ("pop", "Pops"), ("click", "Pops"), ("tick", "Pops"),
         ("shutter", "Shutter"), ("camera", "Shutter"))
# The whoosh the render puts on shot changes when asked to: two light, short ones, taking turns.
CUT_WHOOSHES = ("earshot/whoosh_fast__tight.wav", "earshot/swish__flick.wav")


class Unreadable(Exception):
    """A file could not be read just now: its drive is not there, ffmpeg is missing or ran out of time. That says
    nothing about the file, so nothing is remembered about it and it is tried again later."""


def _there(path: Path) -> None:
    """Raise Unreadable unless the file can be opened right now. Asked after ffmpeg failed on it: only a file that
    is really there and still fails is not audio."""
    try:
        with open(path, "rb") as f:
            f.read(16)
    except OSError:
        raise Unreadable(f"{path.name} cannot be opened") from None


def assets(name: str) -> Path:
    """A folder shipped with the app (`sfx`, `fonts`). It sits beside this package both in a working copy
    (`app\\sfx` beside `app\\engine`) and installed (`resources\\sfx` beside `resources\\engine`)."""
    return Path(__file__).resolve().parent.parent / name


def sound_id(kind: str, rel: str) -> str:
    """The id the interface knows a sound or track by: made from where the file sits inside its folder, so it
    stays the same from run to run and says nothing about the PC's folders."""
    return kind + hashlib.sha1(rel.replace("\\", "/").lower().encode("utf-8")).hexdigest()[:16]


def category_of(rel: str, built_in: bool) -> str:
    """Which of CATEGORIES a file belongs to, from its name."""
    if built_in:
        return FAMILY_CATEGORY.get(Path(rel).stem.partition("__")[0], "Other")
    words = [w.lower() for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", rel)]
    return next((cat for start, cat in WORDS if any(w.startswith(start) for w in words)), "Other")


# -- measuring --------------------------------------------------------------------------------------
def _ffmpeg() -> Optional[str]:
    return shutil.which("ffmpeg")


def band_filter() -> str:
    """ffmpeg's filter for the phone band. Two filters each way make the edges steep enough that a sub-bass drop,
    which a phone cannot play, does not read as loud."""
    lo, hi = PHONE_BAND
    return f"highpass=f={lo}:p=2,highpass=f={lo}:p=2,lowpass=f={hi}:p=2,lowpass=f={hi}:p=2"


def _decode(path: Path, limit: float) -> Optional[tuple[array.array, array.array, Optional[float]]]:
    """`decode`, telling "not audio" (None) from "could not be read just now" (raises Unreadable)."""
    exe = _ffmpeg()
    if not exe:
        raise Unreadable("ffmpeg is not installed")
    graph = (f"[0:a:0]aresample={RATE},aformat=sample_fmts=s16:channel_layouts=mono,asplit=2[a][b];"
             f"[b]{band_filter()}[c];[a][c]amerge=inputs=2[o]")
    try:
        p = procs.run([exe, "-hide_banner", "-nostdin", "-t", f"{limit:g}", "-i", str(path), "-filter_complex", graph, "-map", "[o]",
                       "-f", "s16le", "-"], capture_output=True, timeout=120, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Unreadable(f"ffmpeg did not finish with {path.name}: {type(e).__name__}") from None
    if p.returncode != 0 or len(p.stdout) < 4:
        _there(path)
        return None
    both = array.array("h")
    both.frombytes(p.stdout[: len(p.stdout) // 4 * 4])
    if sys.byteorder == "big":
        both.byteswap()
    m = re.search(rb"Duration: (\d+):(\d\d):(\d\d(?:\.\d+)?)", p.stderr or b"")
    total = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None
    return both[0::2], both[1::2], total


def decode(path: Path, limit: float = MEASURE_SECONDS) -> Optional[tuple[array.array, array.array, Optional[float]]]:
    """The first `limit` seconds of an audio file as two lists of samples at RATE, mono: as it is, and its phone
    band only. Also the whole file's length when ffmpeg says it. None when it cannot be read."""
    try:
        return _decode(path, limit)
    except Unreadable:
        return None


def _window_sums(squares: list[int], k: int) -> list[int]:
    """The sum of `squares` over a window of k samples centred on each sample."""
    n, upto = len(squares), [0] + list(accumulate(squares))
    before, after = k // 2, k - k // 2
    return [upto[min(n, i + after)] - upto[max(0, i - before)] for i in range(n)]


def band_power(band: array.array, rate: int = RATE, seconds: Optional[float] = None) -> list[float]:
    """Power of the phone-band samples per HOP step, against full scale."""
    hop = int(rate * HOP)
    n = len(band) if seconds is None else min(len(band), int(seconds * rate))
    return [sum(x * x for x in band[i:i + hop]) / hop / 32768.0 ** 2 for i in range(0, max(n - hop + 1, 1), hop)]


def measure(raw: array.array, band: array.array, rate: int = RATE) -> dict[str, Any]:
    """Where one sound's cue points are and how loud it is.

    onset = the first transient: where the 2 ms level first comes within 14 dB of its highest
    peak  = the middle of the loudest 10 ms
    end   = where it is over: the last 10 ms within 30 dB of the loudest
    env   = its phone-band power per 20 ms step, for levelling (the first ENV_SECONDS)
    """
    squares = [x * x for x in raw]
    fine, broad = _window_sums(squares, max(1, rate * 2 // 1000)), _window_sums(squares, max(1, rate // 100))
    top = max(max(fine), 1)
    start = top * 10 ** (ONSET_DB / 10)
    onset = next(i for i, v in enumerate(fine) if v >= start)
    loudest = max(max(broad), 1)
    peak = broad.index(max(broad))
    live = loudest * 10 ** (LIVE_DB / 10)
    end = max((i for i, v in enumerate(broad) if v >= live), default=len(raw) - 1)
    return {"seconds": round(len(raw) / rate, 3), "onset": round(onset / rate, 4), "peak": round(peak / rate, 4),
            "end": round(end / rate, 4), "env": band_power(band, rate, ENV_SECONDS)}


def measure_file(path: Path) -> Optional[dict[str, Any]]:
    """`measure` for a file. None when it is not audio ffmpeg can read, or is silent: ffmpeg ran on a file that is
    there and found nothing to play. Raises Unreadable when that could not be found out (no ffmpeg, out of time,
    the file or its drive gone), which must never be remembered as "not audio"."""
    got = _decode(path, MEASURE_SECONDS)
    if got is None or not got[0] or max(got[0]) == 0 == min(got[0]):
        return None
    raw, band, total = got
    m = measure(raw, band)
    if total and len(raw) / RATE >= MEASURE_SECONDS - 0.1:
        m["seconds"] = round(total, 3)  # longer than was listened to
    return m


def speech_level(path: Path) -> Optional[float]:
    """How loud a voice track is while it is speaking, in the phone band (dB against full scale): the level the
    placed sounds are set against. The mean of the steps within 20 dB of its loud ones, after ClipBait's voice_db."""
    got = decode(path, 1800.0)
    if got is None:
        return None
    db = sorted(10 * math.log10(max(p, 1e-12)) for p in band_power(got[1]))
    if not db or db[-1] < -70:
        return None
    floor = max(db[min(len(db) - 1, int(len(db) * 0.95))] - 20.0, -55.0)
    active = [v for v in db if v > floor]
    return 10 * math.log10(sum(10 ** (v / 10) for v in active) / len(active)) if active else None


def _length(path: Path) -> Optional[float]:
    """Length of an audio file: read off a WAV's header when that works, else asked of ffprobe. None when ffprobe
    ran on a file that is there and found no length (not audio). Raises Unreadable when it could not be found out."""
    if path.suffix.lower() == ".wav":
        try:
            with wave.open(str(path), "rb") as w:
                return round(w.getnframes() / float(w.getframerate()), 2)
        except (wave.Error, EOFError, ZeroDivisionError):
            pass
        except OSError:
            raise Unreadable(f"{path.name} cannot be opened") from None
    exe = shutil.which("ffprobe")
    if not exe:
        raise Unreadable("ffprobe is not installed")
    try:
        p = procs.run([exe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)], capture_output=True,
                      timeout=30, text=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Unreadable(f"ffprobe did not finish with {path.name}: {type(e).__name__}") from None
    try:
        secs = round(float(p.stdout.strip()), 2) if p.returncode == 0 else 0.0
    except ValueError:
        secs = 0.0
    if secs <= 0:
        _there(path)
        return None
    return secs


def audio_seconds(path: Path) -> Optional[float]:
    """Length of an audio file, or None when it cannot be read."""
    try:
        return _length(path)
    except Unreadable:
        return None


# -- the library ------------------------------------------------------------------------------------
def _pack_env(env: list[float]) -> list[int]:
    """The level steps as whole numbers (half decibels), which keeps the saved file small."""
    return [max(-240, int(round(20 * math.log10(max(p, 1e-12))))) for p in env]


def _unpack_env(steps: list[int]) -> list[float]:
    return [10 ** (s / 20) for s in steps]


LINK_TAGS = (0xA0000003, 0xA000000C)   # Windows: a junction, a symbolic link


def _is_link(e: os.DirEntry) -> bool:
    """Whether a folder entry is a link to somewhere else (a symbolic link, or on Windows a junction, which Python
    3.11 does not count as one). A cloud folder's placeholder is not a link."""
    try:
        if e.is_symlink():
            return True
        st = e.stat(follow_symlinks=False)
        return bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT) and getattr(st, "st_reparse_tag", 0) in LINK_TAGS
    except OSError:
        return True   # cannot tell: not followed


def _walk(root: Path) -> list[tuple[str, Path, int, int]]:
    """Every audio file under a folder: (path inside it with forward slashes, full path, size, time changed).
    Read straight off the folder listings, so thousands of files take a fraction of a second.

    Links are never followed, neither folders nor files: one that points outside the folder would list files that
    are not in it, and one that points back inside (a junction to the top listed one file 32 times, 2026-12-01)
    only repeats what the walk meets anyway. With no link followed every file has one path here, its real one, and
    is listed once."""
    out: list[tuple[str, Path, int, int]] = []
    seen: set[str] = set()
    todo = [("", str(root))]
    while todo:
        rel, folder = todo.pop()
        try:
            with os.scandir(folder) as entries:
                for e in entries:
                    name = f"{rel}/{e.name}" if rel else e.name
                    try:
                        if _is_link(e):
                            continue
                        if e.is_dir(follow_symlinks=False):
                            todo.append((name, e.path))
                        elif os.path.splitext(e.name)[1].lower() in AUDIO_TYPES and e.is_file(follow_symlinks=False) and os.path.normcase(e.path) not in seen:
                            seen.add(os.path.normcase(e.path))
                            st = e.stat()
                            out.append((name, Path(e.path), st.st_size, int(st.st_mtime)))
                    except OSError:
                        continue
        except OSError:
            continue
    return sorted(out, key=lambda f: f[0].lower())


SOUND, TRACK = "s", "t"   # the two kinds of record: the same file may be listed as both, and is measured for each
NEEDS = {SOUND: ("seconds", "onset", "peak", "end"), TRACK: ("seconds",)}


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _whole(kind: str, rec: Any) -> bool:
    """Whether a saved record says everything its kind needs. One that does not (a damaged file, an older shape, a
    track's record read as a sound's) counts as never measured."""
    if not isinstance(rec, dict) or not _number(rec.get("size")) or not _number(rec.get("mtime")):
        return False
    if rec.get("bad") is True:
        return True
    env = rec.get("env", [])
    return all(_number(rec.get(k)) for k in NEEDS[kind]) and rec["seconds"] > 0 and isinstance(env, list) and all(_number(x) for x in env)


class Library:
    """The sounds and tracks on this PC, and what has been measured of them. Safe to use from several threads:
    its own lock guards the lists and the saved measurements, and is never held while a file is being read."""

    def __init__(self, data_dir: Path, built_in: Optional[Path] = None) -> None:
        self.cache_file = Path(data_dir) / "sounds.json"
        self.built_in = built_in if built_in is not None else assets("sfx")
        self._lock = threading.Lock()
        self._measured: Optional[dict[str, dict[str, Any]]] = None  # kind|path -> {"size", "mtime", then the measurements or "bad"}
        self._unsaved = 0
        self._retry: dict[str, tuple[float, int]] = {}  # kind|path of a file that could not be read -> (when to try again, tries so far); never saved
        self._names: dict[str, str] = {}                # id -> name of every sound listed this run, so one that has gone can still be named
        self._sounds: dict[str, dict[str, Any]] = {}   # id -> {"id", "name", "category", "pack", "path", "size", "mtime"}
        self._tracks: dict[str, dict[str, Any]] = {}
        self._sounds_root: Any = False                  # the user folder `_sounds` was last read from (False = never read)
        self._measuring = False                         # a pass over the user's folder is under way (`measure_pending`)
        self._tracks_root: Any = False

    # -- the saved measurements --
    def _load(self) -> dict[str, dict[str, Any]]:
        """The saved records, by kind and path ("s|C:\\...\\boom.wav"). A file that is damaged, or in a shape this
        version does not know, never breaks anything: what can be understood is kept, the rest is measured again.
        Version 1 kept sounds and tracks in one table by path; its records are sorted by what they hold (a file it
        marked as not audio is dropped, since version 1 also said that of a file whose drive had gone)."""
        if self._measured is None:
            keep: dict[str, dict[str, Any]] = {}
            try:
                raw = json.loads(self.cache_file.read_text(encoding="utf-8"))
                files = raw["files"] if isinstance(raw, dict) and isinstance(raw.get("files"), dict) else {}
                for key, rec in files.items() if raw.get("version") in (1, VERSION) else []:
                    if raw["version"] == 1:
                        if not isinstance(rec, dict) or rec.get("bad"):
                            continue
                        key = f"{SOUND if 'onset' in rec else TRACK}|{key}"
                    if isinstance(key, str) and key[:2] in (SOUND + "|", TRACK + "|") and _whole(key[0], rec):
                        keep[key] = rec
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                keep = {}
            self._measured = keep
        return self._measured

    def save(self) -> None:
        """Write the measurements to the data folder, if any are new."""
        with self._lock:
            if not self._unsaved or self._measured is None:
                return
            body = json.dumps({"version": VERSION, "files": self._measured}, separators=(",", ":"))
            self._unsaved = 0
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_file.with_suffix(".tmp")
            tmp.write_text(body, encoding="utf-8")
            tmp.replace(self.cache_file)
        except OSError:
            pass  # measured again next time: slower, never wrong

    def _known(self, f: dict[str, Any], kind: str = SOUND) -> Optional[dict[str, Any]]:
        """What is saved about a file as a sound or as a track, if the file is still the one that was measured and
        the record is whole. Call with the lock held."""
        m = self._load().get(f"{kind}|{f['path']}")
        return m if m and m.get("size") == f["size"] and m.get("mtime") == f["mtime"] and _whole(kind, m) else None

    def _keep(self, f: dict[str, Any], got: Optional[dict[str, Any]], kind: str = SOUND) -> dict[str, Any]:
        """Remember what was found out about a file: its measurements, or (`got` None) that it is not audio."""
        rec = {"size": f["size"], "mtime": f["mtime"]}
        if got is None:
            rec["bad"] = True
        else:
            rec.update({k: got[k] for k in got if k != "env"})
            if "env" in got:
                rec["env"] = _pack_env(got["env"])
        with self._lock:
            self._load()[f"{kind}|{f['path']}"] = rec
            self._retry.pop(f"{kind}|{f['path']}", None)
            self._unsaved += 1
        return rec

    def _try(self, f: dict[str, Any], kind: str = SOUND) -> Optional[dict[str, Any]]:
        """Measure one file and remember the answer. None, and nothing remembered, when it could not be read just
        now: it stays unmeasured and is left alone for a while (`_resting`) before the next try."""
        key = f"{kind}|{f['path']}"
        try:
            got = measure_file(f["path"]) if kind == SOUND else (lambda secs: {"seconds": secs} if secs else None)(_length(f["path"]))
        except Unreadable:
            with self._lock:
                tries = self._retry.get(key, (0.0, 0))[1]
                self._retry[key] = (time.monotonic() + min(3600.0, RETRY_AFTER * 4 ** tries), tries + 1)
            return None
        return self._keep(f, got, kind)

    def _resting(self, f: dict[str, Any], kind: str = SOUND) -> bool:
        """Whether a file that could not be read is still being left alone. Call with the lock held."""
        return self._retry.get(f"{kind}|{f['path']}", (0.0, 0))[0] > time.monotonic()

    def _measure_some(self, files: list[dict[str, Any]], at_once: int) -> None:
        procs.together([lambda f=f: self._try(f) for f in files], at_once)

    # -- sounds --
    def _titles(self) -> dict[str, str]:
        """Proper names for the built-in recordings that have one in their folder's manifest."""
        out: dict[str, str] = {}
        try:
            folders = [p for p in self.built_in.iterdir() if p.is_dir()]
        except OSError:
            return out
        for folder in folders:
            try:
                for row in json.loads((folder / "manifest.json").read_text(encoding="utf-8")):
                    if isinstance(row, dict) and isinstance(row.get("title"), str) and isinstance(row.get("file"), str):
                        out[f"{folder.name}/{row['file']}".lower()] = " ".join(row["title"].split())[:80]
            except (OSError, ValueError, TypeError):
                continue
        return out

    def _read_sounds(self, sounds_dir: Optional[Path]) -> None:
        """Look at the folders again and rebuild the list of sounds."""
        titles = self._titles()
        found: dict[str, dict[str, Any]] = {}
        for rel, path, size, mtime in _walk(self.built_in) if self.built_in.is_dir() else []:
            name = titles.get(rel.lower()) or Path(rel).stem.replace("__", " ").replace("_", " ").strip().capitalize()
            sid = sound_id("b", rel)
            found[sid] = {"id": sid, "name": name, "category": category_of(rel, True), "pack": BUILT_IN, "path": path, "size": size, "mtime": mtime}
        if sounds_dir and sounds_dir.is_dir():
            for rel, path, size, mtime in _walk(sounds_dir):
                sid = sound_id("u", rel)
                found[sid] = {"id": sid, "name": Path(rel).stem, "category": category_of(rel, False),
                              "pack": rel.split("/")[0] if "/" in rel else sounds_dir.name, "path": path, "size": size, "mtime": mtime}
        with self._lock:
            self._sounds, self._sounds_root = found, sounds_dir
            self._names.update({sid: f["name"] for sid, f in found.items()})

    def name(self, sid: str) -> Optional[str]:
        """What a sound is called, if it has been listed since the app started (it may have gone from its folder since)."""
        with self._lock:
            return self._names.get(sid)

    def sounds(self, sounds_dir: Optional[Path]) -> dict[str, Any]:
        """The list the interface shows (`GET /api/sfx`). The built-in sounds are measured before it answers (once,
        about a second); a sound of the user's that has not been measured yet is listed with `measured` false and
        zeros, and `pending` says how many of those there are (see `measure_pending`). One that could not be read
        yet (its drive dropped out) stays listed the same way and is tried again; only a file ffmpeg really could
        not play drops out.

        While that folder is being measured the interface asks again every couple of seconds to show how far it has
        got. The folder is not walked again for those calls (thousands of files on a slow drive: up to a second
        each time, which halved the pace of the measuring it was reporting on); the list read when the pass began
        is answered from, with what has been measured since."""
        with self._lock:
            fresh = self._measuring and self._sounds_root == sounds_dir
        if not fresh:
            self._read_sounds(sounds_dir)
        with self._lock:
            files = list(self._sounds.values())
            todo = [f for f in files if f["pack"] == BUILT_IN and self._known(f) is None]
        if todo:
            self._measure_some(todo, 8)
            self.save()
        rows, pending = [], 0
        with self._lock:
            for f in files:
                m = self._known(f)
                if m and m.get("bad"):
                    continue  # not audio after all
                pending += m is None
                rows.append({"id": f["id"], "name": f["name"], "category": f["category"], "pack": f["pack"], "measured": m is not None,
                             "seconds": m["seconds"] if m else 0.0, "onset": m["onset"] if m else 0.0, "peak": m["peak"] if m else 0.0})
        packs = [BUILT_IN] + sorted({r["pack"] for r in rows} - {BUILT_IN}, key=str.lower)
        return {"sounds": rows, "categories": list(CATEGORIES), "packs": packs, "pending": pending}

    def measure_pending(self, stopping: Callable[[], bool]) -> int:
        """Measure every listed sound that has not been yet, a few at a time. Returns how many were. Slow the first
        time a big folder is listed (thousands of files), so the engine runs it on a side thread."""
        with self._lock:
            todo = [f for f in self._sounds.values() if self._known(f) is None and not self._resting(f)]
            self._measuring = True
        done = 0
        try:
            for lo in range(0, len(todo), MEASURE_AT_ONCE * 2):
                if stopping():
                    break
                part = todo[lo:lo + MEASURE_AT_ONCE * 2]
                self._measure_some(part, MEASURE_AT_ONCE)
                done += len(part)
                if self._unsaved >= SAVE_EVERY:
                    self.save()
        finally:
            with self._lock:
                self._measuring = False
        self.save()
        return done

    def _find(self, table: str, key: str, root: Optional[Path], read: Callable[[Optional[Path]], None]) -> Optional[dict[str, Any]]:
        with self._lock:
            fresh = getattr(self, table + "_root") == root
            f = getattr(self, table).get(key) if fresh else None
        if f is None:  # not listed yet, the folder setting changed, or a file added since: look once more
            read(root)
            with self._lock:
                f = getattr(self, table).get(key)
        return f

    def has_sound(self, sid: str, sounds_dir: Optional[Path]) -> bool:
        return self._find("_sounds", sid, sounds_dir, self._read_sounds) is not None

    def sound(self, sid: str, sounds_dir: Optional[Path]) -> Optional[dict[str, Any]]:
        """Everything about one sound, measured now if it has not been: {"id", "name", "category", "pack", "path",
        "seconds", "onset", "peak", "end", "env"}. None when there is no such sound or it cannot be read."""
        f = self._find("_sounds", sid, sounds_dir, self._read_sounds)
        if f is None or not f["path"].is_file():
            return None
        with self._lock:
            m = self._known(f)
        if m is None:
            m = self._try(f)   # asked for by name: tried now, however lately it failed
            self.save()
        if m is None or m.get("bad"):
            return None
        return {**{k: f[k] for k in ("id", "name", "category", "pack", "path")}, **{k: m[k] for k in ("seconds", "onset", "peak", "end")},
                "env": _unpack_env(m.get("env") or [])}

    def cut_whooshes(self) -> list[dict[str, Any]]:
        """The built-in whooshes the render puts on shot changes, measured. [] when the app's sounds are missing."""
        got = [self.sound(sound_id("b", rel), self._sounds_root or None) for rel in CUT_WHOOSHES]
        return [s for s in got if s]

    # -- music --
    def _read_tracks(self, music_dir: Optional[Path]) -> None:
        found: dict[str, dict[str, Any]] = {}
        if music_dir and music_dir.is_dir():
            for rel, path, size, mtime in _walk(music_dir):
                tid = sound_id("m", rel)
                found[tid] = {"id": tid, "name": Path(rel).stem, "path": path, "size": size, "mtime": mtime}
        with self._lock:
            self._tracks, self._tracks_root = found, music_dir

    def _track_seconds(self, files: list[dict[str, Any]]) -> None:
        with self._lock:
            todo = [f for f in files if self._known(f, TRACK) is None and (len(files) == 1 or not self._resting(f, TRACK))]
        if todo:
            procs.together([lambda f=f: self._try(f, TRACK) for f in todo], 8)
            self.save()

    def music(self, music_dir: Optional[Path]) -> dict[str, Any]:
        """The list of tracks the interface shows (`GET /api/music`), each with its length."""
        self._read_tracks(music_dir)
        with self._lock:
            files = list(self._tracks.values())
        self._track_seconds(files)
        with self._lock:
            known = [(f, self._known(f, TRACK)) for f in files]
        return {"tracks": [{"id": f["id"], "name": f["name"], "seconds": m["seconds"]} for f, m in known if m and not m.get("bad")]}

    def track(self, tid: str, music_dir: Optional[Path]) -> Optional[dict[str, Any]]:
        """One track: {"id", "name", "path", "seconds"}. None when there is no such track or it cannot be read."""
        f = self._find("_tracks", tid, music_dir, self._read_tracks)
        if f is None or not f["path"].is_file():
            return None
        self._track_seconds([f])
        with self._lock:
            m = self._known(f, TRACK)
        return None if not m or m.get("bad") else {"id": f["id"], "name": f["name"], "path": f["path"], "seconds": m["seconds"]}
