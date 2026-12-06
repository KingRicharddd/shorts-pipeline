"""The real Footage stage: find video of what each shot is about and give every shot a piece of it.

A Short may be about several games, or about a console, a company or a person, so footage is found per subject
(see shots.settle) and a shot is only ever placed on footage of its own subject. A subject nothing was found for
borrows another subject's footage rather than stopping the job.

Where footage comes from, in order:
  1. The footage library: a folder of clean clips sorted into one sub-folder per game (setting `library_dir`).
     Nothing is used from anywhere else on the PC, because other folders hold finished videos with voice and captions.
  2. Official trailers and gameplay on YouTube, found with yt-dlp. A cheap model picks which results are official
     (publisher's own channel first, then the big outlets); fan edits and reactions are never picked. Downloads are
     kept in a cache so a game is only fetched once. Third-party footage carries an on-screen credit.
     For a subject that is not a game the search uses the planner's phrase, and the model may pick the maker's own
     product trailer, official company footage or a major outlet's news footage, never commentary or reactions.

Each shot then gets its own stretch of a source, placed so that no hard cut falls inside it. Which stretch is
decided with match.py (the scene that fits the words); a shot it has no answer for takes the next free stretch.
"""
from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from . import openrouter, procs, trace
from .errors import Failure
from .shots import same_subject

DEFAULT_MODEL = "google/gemini-3.1-flash-lite"
VIDEO_TYPES = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
MAX_DOWNLOADS = 2                   # YouTube sources for one subject
ONE_SOURCE_UNDER = 10.0             # a subject on screen for less than this many seconds needs one source, not two
MAX_DOWNLOADS_PER_SHORT = 8         # YouTube sources for one Short, however many subjects; the least-needed go without
SUBJECTS_AT_ONCE = 4                # subjects searched, fetched and read side by side
MIN_SOURCE_SECONDS, MAX_SOURCE_SECONDS = 20, 900
REPEAT_AFTER = 30.0                 # the same stretch of footage is not shown twice within this many seconds of the Short, while the footage allows
HEAD_SKIP, TAIL_SKIP = 3.0, 5.0     # trailers open on ratings and logos and end on a title card
SCENE_THRESHOLD = 0.20              # 0.30 missed real cuts between dark or similar pictures
MIN_PART_MATCH = 4                  # letters and digits a library folder and a game must share to match without being equal
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

CHOOSE_PROMPT = """You pick source footage for a short video about a game. You get the game's name and a list of YouTube search results.
Pick up to {n} results that are OFFICIAL footage of that game: official trailers, gameplay trailers, launch trailers or gameplay reveals.
Prefer the publisher's or developer's own channel, then major outlets (IGN, GameSpot, PlayStation, Xbox, Nintendo).
Never pick fan edits, concepts, reactions, reviews, podcasts, breakdowns, commentary, music, or videos about a different game.
Prefer different trailers over re-uploads of the same one.
For each pick say whether it is a trailer. "trailer": true for any trailer, teaser or reveal made by the game's publisher or developer, whoever uploaded it. "trailer": false only when the video is gameplay that the uploading channel recorded itself.
Reply with JSON only: {{"picks": [{{"id": "id1", "trailer": true}}]}}. An empty list if nothing qualifies."""

SUBJECT_PROMPT = """You pick source footage for a short gaming-news video. The words being spoken are about a subject that is not one game: a console or other hardware, a company or studio, a person, or industry news. You get the subject, what kind of thing it is, and a list of YouTube search results.
Pick up to {n} results whose PICTURE is clean footage of that subject and can run under a voice-over.
Acceptable, best first: the maker's own product trailer, reveal or launch film for hardware; a company's own footage (studio tours, event stage footage, official showcases); news footage or b-roll of the subject from a major outlet (IGN, GameSpot, The Verge, Bloomberg, Reuters, CNBC, BBC and the like) in which nobody is speaking to the camera.
Never pick a video that is mainly a person talking: an interview (a CEO or developer answering questions, on a news set or anywhere else), a news-desk or studio segment, a panel, a press conference at a lectern, an earnings or analyst discussion. Under a voice-over it shows someone's lips moving to other words, which looks like bad dubbing. A title with "interview", "CEO on", "speaks", "discusses", "talks", "explains", "reacts" or a presenter's name is such a video.
Never pick either: commentary, opinion, reaction, podcast or face-cam videos, another creator's edit, countdown or explainer, a review with a presenter on screen, a talk or interview that is one person at a desk, fan-made concepts, a logo animation, ident or channel intro, a still image with a voice over it, or anything about a different subject.
If you are not sure a result is clean footage of the subject, leave it out. Nothing is better than the wrong thing.
For each pick say whether it is the maker's own. "trailer": true only for a trailer, reveal or film made by the company that makes the subject (or the subject's own company). "trailer": false for footage an outlet or any other channel shot or put together.
Reply with JSON only: {{"picks": [{{"id": "id1", "trailer": true}}]}}. An empty list if nothing qualifies."""


class FootageError(Failure):
    """Footage could not be found or fetched. The message is plain words, shown to the user as is.
    `cost` is what the search for it spent on model calls all the same. `retry` (errors.Failure) is False when
    looking again cannot help: a program is not installed, or a real search found nothing to use."""

    cost = 0.0


def _tool(name: str, env: str) -> str:
    override = os.environ.get(env, "").strip()
    exe = override if override and Path(override).is_file() else shutil.which(name)
    if not exe:
        raise FootageError(f"{name} is not installed on this PC, so footage cannot be fetched.", retry=False)
    return exe


def _run(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    try:
        return procs.run(args, capture_output=True, timeout=timeout, text=True, encoding="utf-8", errors="replace",
                              stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise FootageError(f"{Path(args[0]).stem} took too long.") from None
    except OSError:
        raise FootageError(f"{Path(args[0]).stem} could not be started.", retry=False) from None


# -- library ---------------------------------------------------------------------------------------
def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def library_clips(library: Optional[Path], game: str) -> list[Path]:
    """Clips in the library folder whose name matches the game (ignoring case, spaces and punctuation).

    The folder named exactly like the game wins. Failing that, a folder whose name is part of the game's (or the
    other way round) counts only when the shorter of the two is at least MIN_PART_MATCH characters, and the longest
    such folder name is taken: "Destiny 2" must not land in "Destiny", nor "God of War" in a folder called "Go".
    Last, a folder that names the same game another way (shots.same_subject): the plan uses official titles, so
    "Grand Theft Auto VI" still finds a folder called "GTA 6".
    """
    if not library or not library.is_dir() or not _key(game):
        return []
    want = _key(game)
    folders = [(p, _key(p.name)) for p in sorted(p for p in library.iterdir() if p.is_dir())]
    pick = next((p for p, have in folders if have == want), None)
    if pick is None:
        near = [(p, have) for p, have in folders if min(len(have), len(want)) >= MIN_PART_MATCH and (have in want or want in have)]
        pick = max(near, key=lambda f: len(f[1]))[0] if near else next((p for p, _have in folders if same_subject(p.name, game)), None)
    if pick is None:
        return []
    return sorted(p for p in pick.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_TYPES)


# -- YouTube ---------------------------------------------------------------------------------------
def credit(handle: Any, channel: Any = "") -> Optional[str]:
    """The on-screen credit of another creator's footage: "SOURCE: @handle" (Richard, 2026-12-05), drawn with the
    YouTube mark in front of it (assemble.ass_file). The channel's name stands in when its handle is not known."""
    handle, channel = str(handle or "").strip(), " ".join(str(channel or "").split())
    who = handle if re.fullmatch(r"@[^\s@]{2,40}", handle) else channel
    return f"SOURCE: {who}" if who else None


def search(query: str, count: int = 8) -> list[dict[str, Any]]:
    p = _run([_tool("yt-dlp", "SHORTS_PIPELINE_YTDLP"), "--flat-playlist", "--dump-single-json", "--no-warnings", f"ytsearch{count}:{query}"], 90)
    try:
        entries = json.loads(p.stdout).get("entries") or []
    except ValueError:
        raise FootageError("YouTube search did not answer.") from None
    out = []
    for e in entries:
        vid, dur = e.get("id"), e.get("duration")
        if isinstance(vid, str) and re.fullmatch(r"[\w-]{6,20}", vid) and isinstance(dur, (int, float)) and MIN_SOURCE_SECONDS <= dur <= MAX_SOURCE_SECONDS:
            out.append({"id": vid, "title": str(e.get("title") or "")[:120], "channel": str(e.get("channel") or e.get("uploader") or "")[:60], "handle": str(e.get("uploader_id") or "")[:60],
                        "seconds": int(dur), "views": int(e.get("view_count") or 0)})
    trace.note("fact", what=f"YouTube search \"{query}\": {len(entries)} results, {len(out)} of a usable length",
               value="\n".join(f"{r['id']}  {r['seconds']} s  {r['channel']}  {r['title']}" for r in out) or "(none)")
    return out


TOPIC_PROMPT = """You pick source footage for a passage of a short video that explains one specific thing in a game. You get the game, the thing ("topic"), the broader kind of thing it is ("group"), how it looks on screen when that is known ("looks"), and a list of YouTube search results.
Pick up to {n} results whose PICTURE shows that thing on screen for a good part of the video, best first:
1. the developer's or publisher's own video about that very thing: a feature spotlight, a reveal of it, a developer walkthrough of it;
2. official gameplay or an official trailer in which that thing is clearly shown;
3. only when nothing shows the thing itself: official footage of this game that shows the same kind of thing (its "group": another menu for a menu, another skill in use for a skill).
Never pick fan edits, reactions, reviews, podcasts, commentary or opinion videos, build guides with a face cam, a video that is mainly a person talking to the camera, or videos about a different game.
If no result clearly shows the thing or its kind, pick nothing: the passage then uses the game's general footage.
For each pick say whether it was made by the game's publisher or developer ("trailer": true), whoever uploaded it, or is gameplay the uploading channel recorded itself ("trailer": false).
Reply with JSON only: {{"picks": [{{"id": "id1", "trailer": true}}]}}. An empty list if nothing qualifies."""

BLOCK_DOWNLOADS = 1                 # extra sources fetched for one block of shots that explains one thing
MAX_BLOCKS = 2                      # blocks of one Short that get a search of their own, the longest first


def find_topic_sources(game: str, topic: str, group: str, looks: str, log: Callable[[str], None], *, cache: Path, model: str,
                       have: Optional[set[str]] = None, limit: int = BLOCK_DOWNLOADS) -> dict[str, Any]:
    """Footage that shows one thing of a game (a block of the shot plan, shots.set_blocks): {"sources", "cost"}.
    `have` names the files the game already has, which are not fetched again. Finding nothing is not a failure:
    the block is then matched against the game's other footage, its own kind of thing first (match.py)."""
    results: list[dict[str, Any]] = []
    for q in dict.fromkeys([f"{game} {topic}", f"{game} {topic} official"]):
        for r in search(q):
            if r["id"] not in {x["id"] for x in results}:
                results.append(r)
    if not results:
        return {"sources": [], "cost": 0.0}
    reply = openrouter.chat({"model": model, "temperature": 0, "messages": [
        {"role": "system", "content": TOPIC_PROMPT.format(n=limit + 1)},
        {"role": "user", "content": json.dumps({"game": game, "topic": topic, "group": group, "looks": looks, "results": results}, ensure_ascii=False)}]})
    try:
        said = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", reply["text"].strip())).get("picks") or []
    except (ValueError, AttributeError):
        said = []
    by_id = {r["id"]: r for r in results}
    sources: list[dict[str, Any]] = []
    for p in said:
        r = by_id.get(p.get("id")) if isinstance(p, dict) and isinstance(p.get("id"), str) else None
        if r is None or len(sources) >= limit:
            continue
        try:
            file = download(r["id"], cache)
            if str(file) in (have or set()):
                continue
            secs = seconds_of(file)
        except FootageError as e:
            log(f"Skipped: {r['title'][:60]} ({e})")
            continue
        own_work = p.get("trailer") if isinstance(p.get("trailer"), bool) else True
        sources.append({"file": str(file), "label": f"{r['title'][:50]} · {r['channel']}", "credit": None if own_work else credit(r.get("handle"), r["channel"]),
                        "seconds": secs, "cuts": scene_cuts(file), "trailer": True, "crop": black_bars(file, secs), "dark": dark_spans(file),
                        "url": f"https://www.youtube.com/watch?v={r['id']}", "topic": topic})
        log(f"Fetched for \"{topic}\": {r['title'][:60]} ({r['channel']}, {r['seconds']} s)")
    return {"sources": sources, "cost": float(reply.get("cost") or 0.0)}


def choose(game: str, results: list[dict[str, Any]], model: str, count: int = MAX_DOWNLOADS, kind: str = "game") -> dict[str, Any]:
    """Ask the model which results are official footage. Returns {"picks": [result...], "cost"}; each pick gains
    "trailer" (True for the publisher's own trailer, False for gameplay the uploader recorded). Only the second kind
    is someone else's work that needs an on-screen credit. When the model does not say, the title decides.
    A subject that is not a game (`kind`) is judged by SUBJECT_PROMPT: the maker's own film counts as the trailer,
    an outlet's footage does not."""
    task = {"game": game, "results": results} if kind == "game" else {"subject": game, "kind": kind, "results": results}
    reply = openrouter.chat({"model": model, "temperature": 0, "messages": [
        {"role": "system", "content": (CHOOSE_PROMPT if kind == "game" else SUBJECT_PROMPT).format(n=count)},
        {"role": "user", "content": json.dumps(task, ensure_ascii=False)}]})
    try:
        data = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", reply["text"].strip()))
        said = data.get("picks") or [{"id": i} for i in data.get("ids") or []]
    except (ValueError, AttributeError):
        said = []
    by_id = {r["id"]: r for r in results}
    picks = []
    for p in said:
        r = by_id.get(p.get("id")) if isinstance(p, dict) and isinstance(p.get("id"), str) else None
        if r is None or r in picks:
            continue
        flag = p.get("trailer")
        r["trailer"] = flag if isinstance(flag, bool) else bool(re.search(r"trailer|teaser|reveal", r.get("title") or "", re.I))
        picks.append(r)
    picks = picks[:count]
    return {"picks": picks, "cost": reply["cost"]}


def download(video_id: str, cache: Path) -> Path:
    """Fetch a video (picture only, up to 1080p) into the cache. Already there = no download."""
    dest = cache / f"{video_id}.mp4"
    if dest.is_file() and dest.stat().st_size > 100_000:
        return dest
    cache.mkdir(parents=True, exist_ok=True)
    p = _run([_tool("yt-dlp", "SHORTS_PIPELINE_YTDLP"), "--no-warnings", "--no-playlist", "-f", "bv*[height<=1080][ext=mp4]/bv*[height<=1080]/b[height<=1080]",
              "--remux-video", "mp4", "--max-filesize", "600M", "-o", str(cache / f"{video_id}.%(ext)s"),
              f"https://www.youtube.com/watch?v={video_id}"], 900)
    if p.returncode != 0 or not dest.is_file():
        last = next((l for l in reversed((p.stderr or p.stdout or "").splitlines()) if l.strip()), "")
        raise FootageError(f"A trailer could not be downloaded. {last[:160]}".strip())
    return dest


# -- reading a source ------------------------------------------------------------------------------
def seconds_of(path: Path) -> float:
    p = _run([_tool("ffprobe", "SHORTS_PIPELINE_FFPROBE"), "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)], 60)
    try:
        return float(p.stdout.strip())
    except ValueError:
        raise FootageError(f"A clip could not be read ({path.name}).") from None


@functools.lru_cache(maxsize=32)
def _picture(path: Path, size: int, changed: int) -> tuple[str, str]:
    """One run through a video for both things read off its picture: the lines ffmpeg prints at each hard cut and
    for each mostly-black frame. Decoding is what takes the time (10 s for a 1080p trailer), so it is done once,
    not once per question, and remembered while the file stays the same."""
    p = _run([_tool("ffmpeg", "SHORTS_PIPELINE_FFMPEG"), "-hide_banner", "-nostdin", "-i", str(path), "-an", "-filter_complex",
              f"[0:v]split[a][b];[a]scale=320:-2,select='gt(scene,{SCENE_THRESHOLD})',showinfo[cuts];[b]scale=160:-2,blackframe=amount=72:threshold=36[dark]",
              "-map", "[cuts]", "-f", "null", "-", "-map", "[dark]", "-f", "null", "-"], 600)
    lines = p.stderr.splitlines()
    return "\n".join(l for l in lines if "pts_time:" in l), "\n".join(l for l in lines if "pblack:" in l)


def _read(path: Path) -> tuple[str, str]:
    try:
        st = path.stat()
    except OSError:
        return "", ""
    return _picture(path, st.st_size, st.st_mtime_ns)


def scene_cuts(path: Path) -> list[float]:
    """Times of the hard cuts in a video, found on a small copy of the picture."""
    return sorted({round(float(m), 2) for m in re.findall(r"pts_time:([\d.]+)", _read(path)[0])})


def dark_spans(path: Path) -> list[tuple[float, float]]:
    """Stretches where the picture is mostly black: logo cards, title cards, fades. Shots are never placed on them."""
    times = sorted(float(t) for t in re.findall(r"pblack:\d+ .*?\bt:([\d.]+)", _read(path)[1]))
    return merge_dark(times)


def merge_dark(times: list[float], gap: float = 0.25, shortest: float = 0.4) -> list[tuple[float, float]]:
    """Frame times -> (start, end) stretches. Frames closer than `gap` join up; stretches under `shortest` are dropped."""
    spans: list[list[float]] = []
    for t in times:
        if spans and t - spans[-1][1] <= gap:
            spans[-1][1] = t
        else:
            spans.append([t, t])
    return [(round(a, 2), round(b, 2)) for a, b in spans if b - a >= shortest]


def black_bars(path: Path, seconds: float) -> Optional[str]:
    """The picture area of a video that has black bars baked in (many trailers are wide-screen inside a 16:9 frame),
    as ffmpeg's crop numbers "w:h:x:y". None when the picture fills the frame or it cannot be told."""
    found: dict[str, int] = {}
    for share in (0.3, 0.5, 0.7):  # three looks, so one dark scene cannot fool it
        p = _run([_tool("ffmpeg", "SHORTS_PIPELINE_FFMPEG"), "-hide_banner", "-nostdin", "-ss", f"{seconds * share:.2f}", "-t", "3", "-i", str(path), "-an",
                  "-vf", "cropdetect=limit=24:round=2:reset=0", "-f", "null", "-"], 120)
        hits = re.findall(r"crop=(\d+:\d+:\d+:\d+)", p.stderr)
        if hits:
            found[hits[-1]] = found.get(hits[-1], 0) + 1
    size = _run([_tool("ffprobe", "SHORTS_PIPELINE_FFPROBE"), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path)], 60).stdout.strip()
    try:
        full_w, full_h = (int(x) for x in size.split("x")[:2])
    except ValueError:
        return None
    best = None
    for crop in found:  # the largest picture area seen is the real one; a dark scene only ever reads smaller
        w, h, _x, _y = (int(n) for n in crop.split(":"))
        if best is None or w * h > best[0]:
            best = (w * h, crop, w, h)
    if best is None or best[2] < full_w * 0.5 or best[3] < full_h * 0.5:
        return None
    return best[1] if (full_h - best[3] >= 16 or full_w - best[2] >= 16) else None


@functools.lru_cache(maxsize=256)
def _frame_size(path: Path, size: int, changed: int) -> Optional[tuple[int, int]]:
    out = _run([_tool("ffprobe", "SHORTS_PIPELINE_FFPROBE"), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path)], 60).stdout.strip()
    try:
        w, h = (int(x) for x in out.split("x")[:2])
    except ValueError:
        return None
    return (w, h) if w > 0 and h > 0 else None


def picture_size(file: Any, crop: Any = None) -> Optional[tuple[int, int]]:
    """Width and height of a source's picture: what is left once its black bars are cut off (`crop`, ffmpeg's
    "w:h:x:y"), else the whole frame, asked of ffprobe once per file. None when it cannot be told. Framing needs
    it: how far a shot's picture can slide depends on how wide the footage is."""
    if isinstance(crop, str) and re.fullmatch(r"\d+:\d+:\d+:\d+", crop):
        w, h = (int(n) for n in crop.split(":")[:2])
        if w > 0 and h > 0:
            return w, h
    try:
        path = Path(str(file))
        st = path.stat()
        return _frame_size(path, st.st_size, st.st_mtime_ns)
    except (OSError, FootageError):
        return None


def _usable(src: dict[str, Any]) -> tuple[float, float]:
    """The part of a source shots may use: all of a clip, a trailer without its opening and closing seconds."""
    trim = bool(src.get("trailer")) and src["seconds"] > 30
    return (HEAD_SKIP if trim else 0.0), src["seconds"] - (TAIL_SKIP if trim else 0.2)


def runs(src: dict[str, Any]) -> list[tuple[float, float]]:
    """The clear stretches of a source: (start, end) with no hard cut and no black inside, so a shot placed anywhere
    in one obeys every placing rule."""
    lo, hi = _usable(src)
    out, start = [], lo
    for c in [c for c in src["cuts"] if lo < c < hi] + [hi]:
        out.append((start, c))
        start = c + 0.08
    for a, b in src.get("dark") or []:
        out = [piece for s, e in out for piece in (((s, e),) if b <= s or a >= e else ((s, a), (b + 0.15, e)))]
    return [(round(s, 2), round(e, 2)) for s, e in out if e - s > 0.2]


def seats(src: dict[str, Any], need: float) -> list[float]:
    """Every start time at which a shot of `need` seconds sits inside a clear run of the source, one after the other
    without overlap."""
    out = []
    for a, b in runs(src):
        at = a
        while at + need <= b:
            out.append(round(at, 2))
            at += need + 0.4
    return out


def fresh_seconds(sources: list[dict[str, Any]], shot: float = 2.0) -> float:
    """How many seconds of a Short these sources can fill with shots of `shot` seconds before any footage repeats."""
    return shot * sum(len(seats(s, shot)) for s in sources)


def repeats(shots: list[dict[str, Any]], within: float = REPEAT_AFTER) -> int:
    """How many placed shots show footage that another shot showed less than `within` seconds earlier in the Short."""
    n = 0
    for i, s in enumerate(shots):
        if s.get("file") and s.get("at") is not None and any(
                o.get("file") == s["file"] and o.get("at") is not None and s["start"] - o["start"] < within
                and o["at"] < s["at"] + s["end"] - s["start"] and o["at"] + o["end"] - o["start"] > s["at"] for o in shots[:i]):
            n += 1
    return n


def place(shot_seconds: list[float], sources: list[dict[str, Any]], taken: Optional[list[list[tuple[float, ...]]]] = None,
          when: Optional[list[float]] = None) -> list[Optional[tuple[int, float]]]:
    """Give each shot (by its length) a stretch of a source: (source number, start time), or None if nothing fits.

    Sources take turns. Inside a source the shots walk forward in order, each starting just after the previous one,
    and a shot that would contain a hard cut is moved to start right after that cut, and one that would touch a
    mostly-black stretch ("dark": logo and title cards) is moved past it. `sources` items need "seconds" and
    "cuts"; a source marked "trailer" has its opening and closing seconds skipped. `taken` lists, per source, the
    stretches other shots already use: they are stepped over like black, unless that leaves a shot with nowhere to go.

    Footage is shown again only when none is left unshown, and then the stretch shown longest ago is the one reused,
    so repeats sit as far apart in the Short as the footage allows (REPEAT_AFTER is what `find_sources` aims for).
    `when` is each shot's start time in the Short (else they are taken to follow one another); a `taken` stretch
    may carry the time it is shown as a third number.
    """
    spans = [[*_usable(s), _usable(s)[0]] for s in sources]  # low, high, next free time
    out: list[Optional[tuple[int, float]]] = []
    shown: list[list[tuple[float, ...]]] = [list(t) for t in taken] if taken else [[] for _ in sources]  # per source: (from, to[, time in the Short])
    turn, clock = 0, 0.0
    for k, need in enumerate(shot_seconds):
        now = when[k] if when else clock
        clock += need
        placed = None
        # each source once from where it stands, then once from its start, both around everything already shown
        for step in range(len(sources) * 2):
            i = (turn + step) % len(sources)
            lo, hi, at = spans[i]
            if step >= len(sources):
                at = lo
            avoid = list(sources[i].get("dark") or []) + [(x[0], x[1]) for x in shown[i]]
            for _ in range(60 + len(avoid)):
                black = next((b for a, b in avoid if a < at + need and b > at), None)
                if black is not None:
                    at = black + 0.15
                    continue
                cut = next((c for c in sources[i]["cuts"] if at + 0.15 < c < at + need - 0.05), None)
                if cut is None:
                    break
                at = cut + 0.08
            if at + need <= hi:
                placed = (i, round(at, 2))
                spans[i][2] = at + need + 0.4
                turn = i + 1
                break
        if placed is None:  # nothing unshown fits: reuse the stretch whose other showings are furthest away in time
            best = None
            for step in range(len(sources)):
                i = (turn + step) % len(sources)
                for at in seats(sources[i], need):
                    near = min((abs(now - x[2]) if len(x) > 2 else 0.0 for x in shown[i] if x[0] < at + need - 0.001 and x[1] > at + 0.001), default=float("inf"))
                    if best is None or near > best[0]:
                        best = (near, i, at)
            if best is not None:
                placed = (best[1], best[2])
                turn = best[1] + 1
        if placed is not None:
            shown[placed[0]].append((placed[1] - 0.4, placed[1] + need + 0.4, now))
        out.append(placed)
    return out


def _seat(src: dict[str, Any], mid: float, need: float, taken: list[tuple[float, ...]]) -> Optional[float]:
    """Where a shot of `need` seconds starts so that it shows the moment `mid` from inside one clear run: centred
    on it, else slid just clear of footage another shot has. None when the run is too short or the moment is taken."""
    run = next(((a, b) for a, b in runs(src) if a <= mid <= b), None)
    if run is None or run[1] - run[0] < need:
        return None
    centred = min(max(mid - need / 2, run[0]), run[1] - need)
    for at in [centred] + [x for a, b, *_ in taken for x in (a - need, b)]:
        if run[0] <= at <= mid <= at + need <= run[1] and not any(a < at + need - 0.001 and b > at + 0.001 for a, b, *_ in taken):
            return round(at, 2)
    return None


def place_matched(shot_seconds: list[float], sources: list[dict[str, Any]], wants: list[list[dict[str, Any]]],
                  when: Optional[list[float]] = None) -> list[Optional[tuple[int, float, Optional[dict[str, Any]]]]]:
    """Place shots on the footage the matcher asked for: (source number, start time, the wish it got or None).

    `wants[i]` is shot i's wishes, best first: {"source", "at" (a time inside the scene), "fit" (3 best), "what"}.
    The best-fitting shots choose first. A wish is granted only if the shot fits around it without a hard cut or a
    black stretch and no other shot has that footage; between wishes that fit equally well the source used least so
    far wins. A shot with no wish left is placed by `place`, walking forward around what has been taken.
    """
    n = len(shot_seconds)
    if when is None:
        when = [sum(shot_seconds[:i]) for i in range(n)]
    out: list[Optional[tuple[int, float, Optional[dict[str, Any]]]]] = [None] * n
    taken: list[list[tuple[float, ...]]] = [[] for _ in sources]
    wishes = [[w for w in (wants[i] if i < len(wants) else []) if isinstance(w.get("source"), int) and 0 <= w["source"] < len(sources)] for i in range(n)]
    for i in sorted(range(n), key=lambda i: -max((w["fit"] for w in wishes[i]), default=0)):
        for w in sorted(wishes[i], key=lambda w: (-w["fit"], len(taken[w["source"]]))):
            at = _seat(sources[w["source"]], w["at"], shot_seconds[i], taken[w["source"]])
            if at is not None:
                out[i] = (w["source"], at, w)
                taken[w["source"]].append((at - 0.4, at + shot_seconds[i] + 0.4, when[i]))
                break
    rest = [i for i in range(n) if out[i] is None]
    for i, spot in zip(rest, place([shot_seconds[i] for i in rest], sources, taken, [when[i] for i in rest])):
        out[i] = None if spot is None else (spot[0], spot[1], None)
    return out


Finder = Callable[[str, float, Callable[[str], None]], dict[str, Any]]
FindOne = Callable[[dict[str, Any], int, Callable[[str], None]], dict[str, Any]]  # (subject, YouTube sources allowed, log)


def queries(name: str, kind: str = "game", phrase: str = "") -> list[str]:
    """What to search YouTube for. A game has official trailers; anything else is looked for with the planner's phrase."""
    if kind == "game":
        return [f"{name} official trailer", f"{name} official gameplay trailer"]
    phrase = phrase.strip() or name
    return list(dict.fromkeys([f"{phrase} official trailer" if kind == "hardware" else f"{phrase} official", phrase]))


def find_sources(game: str, need_seconds: float, log: Callable[[str], None], *, library: Optional[Path], cache: Path, model: str,
                 kind: str = "game", phrase: str = "", limit: int = MAX_DOWNLOADS) -> dict[str, Any]:
    """Sources for one subject: {"sources": [{"file", "label", "credit", "seconds", "cuts", "trailer"}], "cost", "downloads"}.
    `need_seconds` is how long the subject is on screen; `limit` how many YouTube sources it may use (0 = library only).
    Raises FootageError when there is nothing, in words that say what to do."""
    sources: list[dict[str, Any]] = []
    cost = 0.0
    have = 0.0
    trouble: Optional[FootageError] = None
    for clip in library_clips(library, game):
        secs = seconds_of(clip)
        if secs < 2:
            continue
        sources.append({"file": str(clip), "label": f"Your library · {clip.parent.name}", "credit": None, "seconds": secs, "cuts": scene_cuts(clip), "trailer": False, "crop": black_bars(clip, secs), "dark": dark_spans(clip)})
        have += secs
    if sources:
        log(f"Library: {len(sources)} clips for {game}")
    library_count = len(sources)
    if have < need_seconds * 1.5 and limit > 0:
        results: list[dict[str, Any]] = []
        for q in queries(game, kind, phrase):
            for r in search(q):
                if r["id"] not in {x["id"] for x in results}:
                    results.append(r)
        if results:
            picked = choose(game, results, model, MAX_DOWNLOADS + 1, kind)  # more picks than allowed: the spares, and the one fetched when the footage is cut too fast
            cost += picked["cost"]
            picks = picked["picks"]
            if limit < len(picks):  # fewer allowed than picked: one that is already on disk saves a download
                picks = sorted(picks, key=lambda r: not (cache / f"{r['id']}.mp4").is_file())
            for r in picks:
                if len(sources) - library_count >= limit:
                    # Footage cut faster than our shots has few stretches a shot fits in, and the same ones would come
                    # round again and again: one more source is fetched while it cannot fill REPEAT_AFTER seconds.
                    if len(sources) - library_count > limit or fresh_seconds(sources) >= min(need_seconds, REPEAT_AFTER):
                        break
                    log(f"The footage so far is cut too fast to fill {min(need_seconds, REPEAT_AFTER):.0f} s without repeating, so one more source is fetched")
                try:
                    file = download(r["id"], cache)
                    secs = seconds_of(file)
                except FootageError as e:  # one pick that will not download does not lose the subject its other sources
                    trouble = e
                    log(f"Skipped: {r['title'][:60]} ({e})")
                    continue
                sources.append({"file": str(file), "label": f"{r['title'][:50]} · {r['channel']}", "credit": None if r.get("trailer", True) else credit(r.get("handle"), r["channel"]),
                                "seconds": secs, "cuts": scene_cuts(file), "trailer": True, "crop": black_bars(file, secs), "dark": dark_spans(file), "url": f"https://www.youtube.com/watch?v={r['id']}"})
                log(f"Fetched: {r['title'][:60]} ({r['channel']}, {r['seconds']} s)")
    if not sources:
        # A pick that would not download may do so next time. A search that found nothing to pick will not: only the
        # user can cure that, with clips of their own.
        e = trouble or FootageError(f"No official footage was found for \"{game}\". Add clips to a \"{game}\" folder in the footage library, then press Retry.", retry=False)
        e.cost = cost
        raise e
    return {"sources": sources, "cost": cost, "downloads": len(sources) - library_count}


# -- several subjects in one Short ------------------------------------------------------------------
def subjects_of(shots: list[dict[str, Any]], default: str = "") -> list[dict[str, Any]]:
    """What a plan's shots are about, most screen time first: [{"name", "kind", "search", "seconds", "shots": [numbers
    from 0]}]. A shot planned before subjects existed is about the Short's one game."""
    found: dict[str, dict[str, Any]] = {}
    for i, s in enumerate(shots):
        name = str(s.get("subject") or s.get("game") or default)
        sub = found.setdefault(name, {"name": name, "kind": s.get("subject_kind") or "game", "search": s.get("search") or "", "seconds": 0.0, "shots": []})
        sub["seconds"] = round(sub["seconds"] + s["end"] - s["start"], 3)
        sub["shots"].append(i)
    return sorted(found.values(), key=lambda sub: (-sub["seconds"], sub["shots"][0]))


def allowance(need_seconds: float, left: int, waiting: int) -> int:
    """How many YouTube sources a subject may fetch: one when it is on screen for under ONE_SOURCE_UNDER seconds,
    else MAX_DOWNLOADS, but a second one only while `left` (what remains of MAX_DOWNLOADS_PER_SHORT) still covers
    one each for the `waiting` subjects that come after it. Nothing once the Short's allowance is spent."""
    want = 1 if need_seconds < ONE_SOURCE_UNDER else MAX_DOWNLOADS
    return max(0, min(want, max(1, left - waiting), left))


def find_for_subjects(subjects: list[dict[str, Any]], log: Callable[[str], None], find_one: FindOne, step: Optional[Callable[[int], None]] = None,
                      side_by_side: Optional[Callable[[list[Callable[[], Any]]], list[Any]]] = None, at_once: int = 1) -> dict[str, Any]:
    """Sources for every subject of a Short, the most-needed first: {"sources": {name: [source...]}, "cost",
    "errors": {name: why nothing was found}, "retry": {name: whether looking again may help}}. `find_one(subject, allowed, log)` finds one subject's (find_sources).
    No subject's trouble stops the others, and a file never serves two subjects (the first to find it keeps it).

    Subjects are taken `at_once` at a time and `side_by_side` runs each such group (procs.together; one after the
    other when not given). Within a group each subject is counted as using all it was allowed; what it did not use
    goes back to the Short's allowance before the next group."""
    sources: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}
    again: dict[str, bool] = {}
    cost, left, used = 0.0, MAX_DOWNLOADS_PER_SHORT, set()

    def one(sub: dict[str, Any], allowed: int) -> dict[str, Any]:
        try:
            return find_one(sub, allowed, log)
        except (FootageError, openrouter.ModelError) as e:
            return {"sources": [], "cost": getattr(e, "cost", 0.0), "error": str(e), "retry": e.retry}

    for lo in range(0, len(subjects), max(1, at_once)):
        group = subjects[lo:lo + max(1, at_once)]
        grants, spare = [], left
        for k, sub in enumerate(group):
            grants.append(allowance(sub["seconds"], spare, len(subjects) - lo - k - 1))
            spare -= grants[-1]
        calls = [lambda sub=sub, n=n: one(sub, n) for sub, n in zip(group, grants)]
        for sub, got in zip(group, side_by_side(calls) if side_by_side else [c() for c in calls]):
            cost += got.get("cost") or 0.0
            mine = [s for s in got.get("sources") or [] if s.get("file") not in used]
            used |= {s.get("file") for s in mine}
            left -= min(left, int(got.get("downloads", sum(1 for s in mine if s.get("url")))))
            if mine:
                sources[sub["name"]] = mine
            else:
                errors[sub["name"]] = got.get("error") or f"No footage was found for \"{sub['name']}\"."
                again[sub["name"]] = bool(got.get("retry"))  # a finder that found nothing and did not say why: no
        if step:
            step(lo + len(group))
    return {"sources": sources, "cost": cost, "errors": errors, "retry": again}


def _put(shot: dict[str, Any], src: Optional[dict[str, Any]], at: Optional[float] = None, wish: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """A shot with its footage written in, or marked missing when `src` is None."""
    s = dict(shot)
    if src is None:
        s.update(file=None, at=None, missing=True, source="Not found", credit=None, crop=None, scene=None)
    else:
        s.update(file=src["file"], at=at, missing=False, source=src["label"] + (f" · shows: {wish['what']}" if wish else ""),
                 credit=src["credit"], crop=src.get("crop"), scene=wish["what"] if wish else None)
    return s


def _keep_blocks(shots: list[dict[str, Any]], sources: list[dict[str, Any]], spots: list[Any], lengths: list[float], when: list[float]) -> list[Any]:
    """A shot of a block (it has a `topic`) that landed on other footage while a source of that very topic is at hand
    is moved onto it: the thing being explained stays on screen for the whole passage, shown again when the footage of
    it is shorter than the passage (`place` repeats the stretch shown longest ago)."""
    def key(v: Any) -> str:
        return "".join(c for c in str(v or "").casefold() if c.isalnum())
    for topic in dict.fromkeys(key(s.get("topic")) for s in shots if s.get("topic")):
        mine = [k for k, src in enumerate(sources) if key(src.get("topic")) == topic]
        stray = [i for i, s in enumerate(shots) if key(s.get("topic")) == topic and (spots[i] is None or spots[i][0] not in mine)]
        if not mine or not stray:
            continue
        taken = [[(sp[1] - 0.4, sp[1] + lengths[i] + 0.4, when[i]) for i, sp in enumerate(spots) if sp is not None and sp[0] == k] for k in mine]
        for i, got in zip(stray, place([lengths[i] for i in stray], [sources[k] for k in mine], taken, [when[i] for i in stray])):
            if got is not None:
                spots[i] = (mine[got[0]], got[1], None)
    return spots


def fill(shots: list[dict[str, Any]], sources: list[dict[str, Any]], wants: Optional[list[list[dict[str, Any]]]] = None) -> list[dict[str, Any]]:
    """Write each shot's file, start time, source label and credit. A shot nothing fits is marked missing.
    With `wants` (see `place_matched`) a shot that got a scene it asked for says so: `scene` holds what the scene
    shows and the source label ends with it. Without, or for a shot whose wishes were all refused, shots go in order."""
    lengths = [s["end"] - s["start"] for s in shots]
    when = [float(s["start"]) for s in shots]
    places = place_matched(lengths, sources, wants, when) if wants else [p and (*p, None) for p in place(lengths, sources, None, when)]
    places = _keep_blocks(shots, sources, list(places), lengths, when)
    return [_put(shot, None) if spot is None else _put(shot, sources[spot[0]], spot[1], spot[2]) for shot, spot in zip(shots, places)]


def fill_by_subject(shots: list[dict[str, Any]], subjects: list[dict[str, Any]], sources_of: dict[str, list[dict[str, Any]]],
                    wants_of: Optional[dict[str, Any]] = None, main: Optional[str] = None) -> list[dict[str, Any]]:
    """`fill`, one subject at a time, so a shot only ever sits on footage of what it is about. `subjects` is
    `subjects_of(shots)`; `sources_of` and `wants_of` are keyed by subject name.

    A shot whose subject has no footage (or none long enough) still gets a picture: footage of the Short's main
    subject first, else of the subject talked about nearest to it in time, placed around what that subject's own
    shots use. Such a shot says so in `fallback` (the subject whose footage it shows); the others have None there.
    A shot is missing only when no subject at all has a stretch long enough for it."""
    out: list[Optional[dict[str, Any]]] = [None] * len(shots)
    for sub in subjects:
        srcs = sources_of.get(sub["name"])
        if srcs:
            for i, s in zip(sub["shots"], fill([shots[i] for i in sub["shots"]], srcs, (wants_of or {}).get(sub["name"]))):
                out[i] = None if s["missing"] else dict(s, fallback=None)
    about = {i: sub["name"] for sub in subjects for i in sub["shots"]}
    for i, shot in enumerate(shots):
        if out[i] is not None:
            continue
        need = shot["end"] - shot["start"]
        away = {sub["name"]: min(abs(j - i) for j in sub["shots"]) for sub in subjects if sub["name"] != about.get(i) and sources_of.get(sub["name"])}
        for name in sorted(away, key=lambda n: (n != main, away[n])):
            srcs = sources_of[name]
            taken = [[(o["at"] - 0.4, o["at"] + o["end"] - o["start"] + 0.4, float(o["start"])) for o in out if o and o["file"] == src["file"]] for src in srcs]
            spot = place([need], srcs, taken, [float(shot["start"])])[0]
            if spot is not None:
                out[i] = dict(_put(shot, srcs[spot[0]], spot[1]), fallback=name)
                break
        else:
            out[i] = dict(_put(shot, None), fallback=None)
    return out  # type: ignore[return-value]
