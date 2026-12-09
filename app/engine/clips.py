"""Played clips: when the source Short cuts to a recording with its own sound (a news anchor, an interview, a
trailer line), the finished Short plays that recording too, with its own picture and sound, instead of dubbing
someone else's words in the cloned voice.

Owner, 2026-12-02: "recognize when to use the videos audio and not just dub it over with my voice", and on where
the clip comes from: "it might require finding that same clip to drop into the video. If a video has this and the
clip can't be found, it should still add it as the source (no credit added) and then add a tag on the card that
let's me know I need to manually find the clip and edit it in."

So, per clip the breakdown found (breakdown.py), in this order (`resolve`):
  original      the same segment, searched for on YouTube and then VERIFIED by what is in it, never by its title:
                the clip's sound in the source Short is slid along the whole sound of each candidate (`align`: the
                two loudness curves, syllable by syllable), and only a place where they are the same recording
                counts. That also says exactly where to cut. No model is asked where the words are: one that was
                (2026-12-02) put a real clip at 302 s of a video it is not in, and at 440 s of a 394 s video.
                At most MAX_CANDIDATES are checked, and picture is only downloaded for one that verified.
  source_short  not found or not verified: that stretch of the source Short itself, picture and sound. No credit is
                added (his instruction) and the job is marked as needing the clip found and edited in by hand.
  narrated      nothing could be fetched at all: the last resort. The Script stage then has the cloned voice say who
                said it ("As <who> put it, ..."), and the job is marked the same way.

Standard library only; yt-dlp and ffmpeg run through procs. Every outside call is in `Tools`, so tests swap them all.
Only public things are sent to a model: the clip's words, who speaks, the Short's title and date, search results.
"""
from __future__ import annotations

import array
import json
import math
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import footage, openrouter, procs, trace, tiktok
from .errors import Failure

MAX_CANDIDATES = 3            # originals looked at per clip
MAX_CANDIDATE_SECONDS = 1800  # a longer video is not fetched for one line
STEP = 0.02                   # the loudness curves are compared in steps of this
# How alike the two curves must be (1 = the same recording, 0 = unrelated) to call it the same. Measured 2026-12-02
# with three stretches (5 to 7 s) of a CNBC Short slid along two whole interviews of the same man: the interview it was
# cut from scored 1.00 for all three, each at one exact place; the other interview's best anywhere was 0.42 to 0.60.
MIN_ALIGN = 0.8
MIN_REF_SECONDS = 2.0         # a shorter stretch has too few syllables for its curve to be told from chance
SNAP_REACH = 0.6              # a clip's edges are whole seconds from the breakdown: each is moved to the quietest moment this near
MIN_CLIP = 1.0
FLOOR_DB = -60.0
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PICK_PROMPT = """A short gaming news video plays a clip of someone else's recording. You get who speaks in the clip, what is said, what the picture shows, the news video's title and date, and a list of YouTube search results.
Pick the {n} results most likely to hold the ORIGINAL recording that the clip was cut from: the interview, broadcast, trailer or showcase itself, uploaded by whoever made it or by a major outlet. Every pick is checked by its sound afterwards, so when several could be it, pick them all.
Never pick another creator's commentary, reaction, compilation or Short about it.
For each pick say whose recording it is. "maker": true only when it is a trailer or film published by the company it is about. "maker": false for a broadcast, interview or anything an outlet or another channel recorded.
Reply with JSON only: {{"picks": [{{"id": "id1", "maker": false}}]}}. An empty list if none looks like the original."""

class ClipError(Failure):
    """A clip could not be fetched. Plain words. `retry` as in errors.Failure."""


def _yt() -> str:
    try:
        return footage._tool("yt-dlp", "SHORTS_PIPELINE_YTDLP")
    except footage.FootageError as e:
        raise ClipError(str(e), retry=False) from None


def _run(args: list[str], timeout: float) -> subprocess.CompletedProcess:
    try:
        return procs.run(args, capture_output=True, timeout=timeout, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise ClipError("A download took too long.") from None
    except OSError:
        raise ClipError("A program needed for the clip could not be started.", retry=False) from None


def download_short(video_id: str, cache: Path) -> Path:
    """The source Short itself, picture and sound, into the cache (once)."""
    dest = cache / f"short_{video_id}.mp4"
    if dest.is_file() and dest.stat().st_size > 50_000:
        return dest
    if tiktok.is_id(video_id):  # the source is a TikTok, not a YouTube Short
        try:
            return tiktok.download(video_id, cache, name=f"short_{video_id}")
        except tiktok.TikTokError as e:
            raise ClipError(str(e), retry=e.retry) from None
    cache.mkdir(parents=True, exist_ok=True)
    p = _run([_yt(), "--no-warnings", "--no-playlist", "--ignore-config", "-f", "bv*[height<=1920][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b",
              "--merge-output-format", "mp4", "--max-filesize", "300M", "-o", str(cache / f"short_{video_id}.%(ext)s"), "--",
              f"https://www.youtube.com/shorts/{video_id}"], 600)
    if p.returncode != 0 or not dest.is_file():
        last = next((l for l in reversed((p.stderr or p.stdout or "").splitlines()) if l.strip()), "")
        raise ClipError(f"The source Short could not be downloaded. {last[:160]}".strip())
    return dest


def fetch_section(video_id: str, start: float, end: float, dest: Path, sound_only: bool) -> Path:
    """One stretch of a YouTube video into `dest`: its sound only (to check it), or picture and sound cut on the
    frame (to use it)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.unlink(missing_ok=True)
    kind = ["-f", "ba[ext=m4a]/ba/b"] if sound_only else ["-f", "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b", "--merge-output-format", "mp4", "--force-keyframes-at-cuts"]
    p = _run([_yt(), "--no-warnings", "--no-playlist", "--ignore-config", *kind, "--download-sections", f"*{max(0.0, start):.2f}-{end:.2f}",
              "-o", str(dest.with_suffix("")) + ".%(ext)s", "--", f"https://www.youtube.com/watch?v={video_id}"], 600)
    made = dest if dest.is_file() else next((f for f in dest.parent.glob(dest.stem + ".*") if f.suffix.lower() in (".m4a", ".webm", ".mp4", ".opus", ".mkv")), None)
    if p.returncode != 0 or made is None:
        last = next((l for l in reversed((p.stderr or p.stdout or "").splitlines()) if l.strip()), "")
        raise ClipError(f"A stretch of a video could not be downloaded. {last[:160]}".strip())
    if made != dest:
        made.replace(dest)
    return dest


def channel_of(video_id: str) -> str:
    """The channel a YouTube video is on, read from its own page ("" when it cannot be read). YouTube's search
    results sometimes leave it out, and a credit needs it."""
    try:
        p = _run([_yt(), "--no-warnings", "--no-playlist", "--ignore-config", "--skip-download", "--print", "%(channel,uploader)s", "--",
                  f"https://www.youtube.com/watch?v={video_id}"], 90)
    except ClipError:
        return ""
    name = (p.stdout or "").strip().splitlines()[0].strip() if p.returncode == 0 and (p.stdout or "").strip() else ""
    return "" if name in ("NA", "None") else name[:60]


def levels(path: Path, start: float = 0.0, seconds: Optional[float] = None) -> list[float]:
    """Loudness (dB, never under FLOOR_DB) of a file's sound in STEP steps. [] when it cannot be read."""
    rate = 8000
    args = [footage._tool("ffmpeg", "SHORTS_PIPELINE_FFMPEG"), "-v", "error", "-ss", f"{max(0.0, start):.3f}"] + (["-t", f"{seconds:.3f}"] if seconds else []) + \
           ["-i", str(path), "-vn", "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"]
    try:
        p = procs.run(args, capture_output=True, timeout=120, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired, footage.FootageError):
        return []
    if p.returncode != 0 or len(p.stdout) < 2:
        return []
    samples = array.array("h")
    samples.frombytes(p.stdout[: len(p.stdout) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    win = int(rate * STEP)
    out = []
    for i in range(0, len(samples) - win + 1, win):
        rms = math.sqrt(sum(x * x for x in samples[i:i + win]) / win)
        out.append(max(FLOOR_DB, 20 * math.log10(max(rms, 1.0) / 32768.0)))
    return out


def snap(env: list[float], t: float, reach: float = SNAP_REACH) -> float:
    """The quietest moment within `reach` of `t`: where one voice has stopped and the next has not begun."""
    if not env:
        return t
    lo, hi = max(0, int((t - reach) / STEP)), min(len(env), int((t + reach) / STEP) + 1)
    if lo >= hi:
        return t
    smooth = lambda i: sum(env[max(0, i - 2):i + 3]) / len(env[max(0, i - 2):i + 3])  # noqa: E731
    best = min(range(lo, hi), key=lambda i: (round(smooth(i), 1), abs(i * STEP - t)))
    return round(best * STEP, 2)


def align(ref: list[float], cand: list[float]) -> tuple[float, int]:
    """Slide the clip's loudness curve along a candidate's: (how alike at the best place, -1 to 1; that place in
    steps from the candidate's start). The same recording gives the same rises and falls syllable by syllable,
    whatever its level and even with music under it; different speech does not."""
    n = len(ref)
    if n < 25 or len(cand) < n:
        return 0.0, 0
    mean = sum(ref) / n
    a = [x - mean for x in ref]
    na = math.sqrt(sum(x * x for x in a))
    if na < 1e-6:
        return 0.0, 0
    best, where = -1.0, 0
    total, squares = sum(cand[:n]), sum(x * x for x in cand[:n])
    for lag in range(len(cand) - n + 1):
        if lag:
            out, new = cand[lag - 1], cand[lag + n - 1]
            total, squares = total - out + new, squares - out * out + new * new
        var = squares - total * total / n
        if var > 1e-6:
            r = sum(x * y for x, y in zip(a, cand[lag:lag + n])) / (na * math.sqrt(var))  # the mean of `a` is 0, so the candidate's mean drops out
            if r > best:
                best, where = r, lag
    return round(best, 3), where


def queries(clip: dict[str, Any], title: str) -> list[str]:
    """Two YouTube searches for the original: the speaker with the words, and the speaker with the story."""
    who = clip.get("who") or ""
    said = " ".join(clip["said"].split()[:10])
    story = " ".join(re.sub(r"#\w+|[^\w\s']", " ", title).split()[:8])
    return list(dict.fromkeys(q for q in (f"{who} {said}".strip(), f"{who} {story}".strip()) if q))


def _json(text: str) -> Any:
    try:
        return json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip()))
    except ValueError:
        return None


def parse_picks(text: str, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The model's picks, kept only when they are results it was given."""
    raw = _json(text)
    by_id = {r["id"]: r for r in results}
    out = []
    for p in (raw.get("picks") if isinstance(raw, dict) else None) or []:
        if isinstance(p, dict) and p.get("id") in by_id and not any(o["id"] == p["id"] for o in out):
            out.append(dict(by_id[p["id"]], maker=p.get("maker") is True))
    return out[:MAX_CANDIDATES]


def credit_for(origin: str, channel: str, maker: bool, handle: str = "") -> Optional[str]:
    """The on-screen credit of a clip, by the app's standing rule: only another party's own recording carries
    "SOURCE: @handle" (footage.credit; a news outlet's broadcast is that outlet's recording); a publisher's own trailer
    carries none; and a stretch of the source Short carries none (his instruction, 2026-12-02)."""
    return footage.credit(handle, channel) if origin == "original" and channel and not maker else None


@dataclass
class Tools:
    """Every outside call. Tests replace them."""
    search: Callable[[str, int], list[dict[str, Any]]] = lambda q, n=8: footage.search(q, n)
    chat: Callable[[dict[str, Any]], dict[str, Any]] = lambda body: openrouter.chat(body)
    short: Callable[[str, Path], Path] = download_short
    section: Callable[[str, float, float, Path, bool], Path] = fetch_section
    levels: Callable[..., list[float]] = levels
    channel: Callable[[str], str] = channel_of


def find_original(clip: dict[str, Any], ref: list[float], story: dict[str, Any], cache: Path, models: dict[str, str], tools: Tools,
                  log: Callable[[str], None], known: Optional[dict[str, Any]] = None) -> tuple[Optional[dict[str, Any]], float]:
    """Look for the recording a clip was cut from: (what to use, or None; model cost). `ref` is the clip's loudness
    curve in the source Short, which a candidate's sound has to line up with. Nothing is used on a title alone.

    `known` remembers, per speaker, how the search went for an earlier clip of the same Short: several clips of one
    speaker are nearly always cut from one recording, so a later clip is looked for only in the video the first
    was verified in, and not searched for at all when the first search found nothing. That keeps a Short with five
    clips of one interview to one search and a handful of looks, not fifteen."""
    cost = 0.0
    seconds = clip["end"] - clip["start"]
    results: list[dict[str, Any]] = []
    who = (clip.get("who") or "").lower()
    before = (known or {}).get(who, "new")
    if before is None:
        log(f"Clip {clip['n']}: not searched for again, the original of this speaker's earlier clip was not found")
        return None, cost
    for q in queries(clip, story["title"]) if before == "new" else []:
        try:
            found = tools.search(q, 8)
        except Failure as e:
            log(f"Clip {clip['n']}: a search for the original did not work ({e})")
            continue
        results += [r for r in found if r["id"] != story["video_id"] and r["channel"].lower() != (story.get("channel") or "").lower()
                    and seconds <= r["seconds"] <= MAX_CANDIDATE_SECONDS and not any(x["id"] == r["id"] for x in results)]
    def remember(pick: Optional[dict[str, Any]]) -> None:
        if known is not None:
            known[who] = pick

    if before != "new":
        picks = [before]
    elif not results:
        log(f"Clip {clip['n']}: YouTube listed nothing that could be the original")
        remember(None)
        return None, cost
    task = {"clip": {"who": clip["who"], "said": clip["said"], "shown": clip.get("shown") or ""}, "news_video": {"title": story["title"], "date": (story.get("published") or "")[:10]},
            "results": [{"id": r["id"], "title": r["title"], "channel": r["channel"], "seconds": r["seconds"]} for r in results]}
    if before == "new":
        try:
            reply = tools.chat({"model": models["pick"], "temperature": 0, "messages": [
                {"role": "system", "content": PICK_PROMPT.format(n=MAX_CANDIDATES)}, {"role": "user", "content": json.dumps(task, ensure_ascii=False)}]})
        except openrouter.ModelError as e:
            log(f"Clip {clip['n']}: the originals could not be chosen ({e})")
            return None, cost
        cost += float(reply.get("cost") or 0.0)
        picks = parse_picks(str(reply.get("text") or ""), results)
        if not picks:
            log(f"Clip {clip['n']}: none of {len(results)} search results looked like the original")
    for pick in picks:
        curve = pick.get("curve")
        if curve is None:  # the candidate's whole sound, once: it is small, and no model has to guess where to look
            sound = cache / f"clipcheck_{pick['id']}.m4a"
            try:
                tools.section(pick["id"], 0.0, float(pick["seconds"]), sound, True)
                curve = tools.levels(sound)
            except Failure as e:
                log(f"Clip {clip['n']}: \"{pick['title'][:50]}\" could not be checked ({e})")
                continue
            finally:
                sound.unlink(missing_ok=True)
        how, lag = align(ref, curve)
        base = 0.0
        trace.note("fact", what=f"Clip {clip['n']}: the clip's sound slid along all of {pick['id']} ({pick['seconds']} s)", value=f"alike {how} (needs {MIN_ALIGN}), best place {lag * STEP:.2f} s")
        if how < MIN_ALIGN:
            log(f"Clip {clip['n']}: \"{pick['title'][:50]}\" ({pick['channel']}) is not the original: nowhere in it does the sound line up with the clip (best {how:.2f}, needs {MIN_ALIGN})")
            continue
        pick = dict(pick, curve=curve)
        start = base + lag * STEP
        file = cache / f"clip_{pick['id']}_{int(start * 100)}.mp4"
        try:
            tools.section(pick["id"], start, start + seconds, file, False)
        except Failure as e:
            log(f"Clip {clip['n']}: the original was found but could not be downloaded ({e})")
            continue
        if not pick["channel"]:
            pick = dict(pick, channel=tools.channel(pick["id"]))
        remember(pick)
        log(f"Clip {clip['n']}: the original was found and verified: \"{pick['title'][:60]}\" ({pick['channel']}) at {start:.1f} s, sound alike {how:.2f}")
        return {"from": "original", "file": str(file), "at": 0.0, "seconds": round(seconds, 2), "found_url": f"https://www.youtube.com/watch?v={pick['id']}&t={int(start)}s",
                "credit": credit_for("original", pick["channel"], pick["maker"], pick.get("handle") or ""), "channel": pick["channel"], "alike": how}, cost
    if before == "new":
        remember(None)
    return None, cost


def resolve(found: list[dict[str, Any]], story: dict[str, Any], cache: Path, models: dict[str, str], tools: Optional[Tools] = None,
            log: Callable[[str], None] = lambda _t: None, burned_captions: bool = False) -> dict[str, Any]:
    """Settle where each clip of a Short comes from: {"clips": [records], "cost"}.

    `found` is the breakdown's clips ({"n", "start", "end", "who", "said", "shown"}); `story` is {"video_id",
    "title", "channel", "published"}; `models` is {"pick": a cheap text model}.
    A record is the clip plus "from" ("original", "source_short" or "narrated"), "file", "at" and "seconds" (the
    stretch of the file to play), "found_url", "credit", and "captions": false when the picture already carries the
    words as captions, so none of ours are drawn over them. This never raises for a clip it cannot get: that clip
    comes back "narrated"."""
    tools = tools or Tools()
    out: list[dict[str, Any]] = []
    cost = 0.0
    short: Optional[Path] = None
    env: list[float] = []
    known: dict[str, Any] = {}
    try:
        short = tools.short(story["video_id"], cache)
        env = tools.levels(short)
    except Failure as e:
        log(f"The source Short could not be downloaded, so its clips cannot be played ({e})")
    for clip in found:
        rec = {k: clip.get(k) for k in ("n", "start", "end", "who", "said", "shown")}
        if short is None:
            out.append(dict(rec, **{"from": "narrated"}, file=None, at=None, seconds=0.0, found_url=None, credit=None, captions=True))
            continue
        start, end = snap(env, clip["start"]), snap(env, clip["end"])
        if end - start < MIN_CLIP:
            start, end = clip["start"], clip["end"]
        rec.update(start=start, end=end)
        ref = env[int(start / STEP):int(end / STEP)]
        original, spent = (None, 0.0)
        if len(ref) * STEP >= MIN_REF_SECONDS:
            original, spent = find_original(rec, ref, story, cache, models, tools, log, known)
        cost += spent
        if original:
            out.append(dict(rec, **original, captions=True))
        else:
            log(f"Clip {clip['n']} ({clip['who'] or 'speaker not named'}, {end - start:.1f} s) is taken from the source Short itself. Find the original and edit it in by hand.")
            out.append(dict(rec, **{"from": "source_short"}, file=str(short), at=start, seconds=round(end - start, 2), found_url=None,
                            credit=credit_for("source_short", "", False), captions=not burned_captions))
    return {"clips": out, "cost": cost}


def manual_count(records: Optional[list[dict[str, Any]]]) -> int:
    """How many clips still need finding and editing in by hand: every one that is not a verified original."""
    return sum(1 for r in records or [] if r.get("from") != "original")


def narrated_line(rec: dict[str, Any]) -> str:
    """The last resort for a clip that cannot be played: the cloned voice says who said it."""
    said = rec["said"].strip().rstrip(".")
    return f"As {rec['who'] or 'they'} put it, {said[:1].lower() + said[1:] if rec.get('who') else said}."


def cut_sound(file: Path, at: float, seconds: float, dest: Path) -> Path:
    """A clip's own sound as a 48 kHz mono WAV, for the voice track (master.py levels and fades it)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    p = _run([footage._tool("ffmpeg", "SHORTS_PIPELINE_FFMPEG"), "-hide_banner", "-nostdin", "-v", "error", "-y", "-ss", f"{at:.3f}", "-t", f"{seconds:.3f}", "-i", str(file),
              "-vn", "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(dest)], 120)
    if p.returncode != 0 or not dest.is_file() or dest.stat().st_size < 2000:
        raise ClipError("A clip's sound could not be read from its file.")
    return dest


def mark_shots(shots: list[dict[str, Any]], spans: dict[int, dict[str, float]], records: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    """Put each clip's own picture on the shots that cover it. `spans` is where each clip chunk sits in the voice
    track (by chunk index), `records` the clip behind that chunk. Such a shot gets `clip: true`, `clip_from`, the
    clip's file and the moment in it that keeps picture and sound together, its label and its credit; the footage
    search leaves it alone. Safe to run again on shots already marked."""
    out = []
    for s in shots:
        rec, span = records.get(s.get("chunk")), spans.get(s.get("chunk"))  # type: ignore[arg-type]
        if not rec or not span or not rec.get("file"):
            out.append(s)
            continue
        where = "the source Short" if rec["from"] == "source_short" else (rec.get("channel") or "the original")
        out.append(dict(s, clip=True, clip_from=rec["from"], file=rec["file"], at=round(max(0.0, rec["at"] + (s["start"] - span["start"])), 3),
                        source=f"Clip · {rec['who'] or 'speaker'} · from {where}", credit=rec.get("credit"), missing=False, crop=None, scene=None,
                        what=f"Clip: {rec['who'] or 'played recording'}"))
    return out
