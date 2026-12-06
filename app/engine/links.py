"""What the user asks of a Short when it is started again: notes in their own words, and YouTube links to take footage from.

Kept on the job as JSON (`jobs.brief`):

    {"notes": "Shadow and Duelist are classes of this game. Show the death recap when it comes up.",
     "links": [{"video": "<id>", "note": "the mod's third person camera", "start": 80.0, "end": 140.0}]}

- "notes" go to the shot planner and to the footage matcher as the editor's own instructions for the picture. They do
  not change the script.
- Each link becomes a source of the Short's main subject (`sources`), marked "added" with what it is for, so the
  matcher puts it wherever that fits. With "start" and "end" (seconds) only that stretch is cut out and used, however
  long the video is; without them the whole video is used, which works up to WHOLE_SECONDS.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Callable, Optional

MOST_LINKS = 5
MOST_NOTES = 1200
WHOLE_SECONDS = 900.0     # a link with no times is used whole up to this length
LONGEST_STRETCH = 180.0   # seconds of one link's stretch that are cut out
ID = re.compile(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|live/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})")


def video_id(url: Any) -> Optional[str]:
    """The video a YouTube address (or a bare id) points at."""
    text = str(url or "").strip()
    m = ID.search(text)
    return m.group(1) if m else text if re.fullmatch(r"[A-Za-z0-9_-]{11}", text) else None


def blank() -> dict[str, Any]:
    return {"notes": "", "links": []}


def read(body: Any) -> dict[str, Any]:
    """What the Start again window sent, checked: {"notes"?: str, "links"?: [{"url", "note"?, "start"?, "end"?}]}.
    Raises ValueError in plain words."""
    if body is None:
        return blank()
    if not isinstance(body, dict):
        raise ValueError("Expected notes and links.")
    notes = body.get("notes") or ""
    if not isinstance(notes, str):
        raise ValueError("notes must be text.")
    rows = body.get("links") or []
    if not isinstance(rows, list) or len(rows) > MOST_LINKS:
        raise ValueError(f"links must be a list of at most {MOST_LINKS}.")
    out = []
    for r in rows:
        vid = video_id(r.get("url") or r.get("video")) if isinstance(r, dict) else None
        if not vid:
            raise ValueError("One of the links is not a YouTube video address.")
        row: dict[str, Any] = {"video": vid, "note": " ".join(str(r.get("note") or "").split())[:200]}
        a, b = r.get("start"), r.get("end")
        if a is not None or b is not None:
            if isinstance(a, bool) or isinstance(b, bool) or not isinstance(a, (int, float)) or not isinstance(b, (int, float)) or a < 0 or b - a < 2:
                raise ValueError("A link's times must be a start and an end in seconds, at least 2 seconds apart.")
            row["start"], row["end"] = float(a), min(float(b), float(a) + LONGEST_STRETCH)
        out.append(row)
    return {"notes": " ".join(notes.split())[:MOST_NOTES] if notes.strip() else "", "links": out}


def stored(value: Any) -> dict[str, Any]:
    """The record on a job row, whatever state it is in. Never raises."""
    if not isinstance(value, dict):
        return blank()
    return {"notes": value.get("notes") if isinstance(value.get("notes"), str) else "",
            "links": [dict(r) for r in value.get("links") or [] if isinstance(r, dict) and isinstance(r.get("video"), str)]}


def _info(video: str) -> dict[str, Any]:
    """Title, channel and length of a video, without downloading it. Empty when it cannot be asked."""
    from . import footage
    try:
        p = footage._run([footage._tool("yt-dlp", "SHORTS_PIPELINE_YTDLP"), "--no-warnings", "--no-playlist", "--skip-download",
                          "--print", "%(channel)s\t%(uploader_id)s\t%(duration)s\t%(title)s", f"https://www.youtube.com/watch?v={video}"], 120)
        channel, handle, seconds, title = (p.stdout.strip().splitlines() or [""])[-1].split("\t", 3)
        return {"channel": "" if channel == "NA" else channel, "handle": "" if handle == "NA" else handle, "seconds": float(seconds), "title": title}
    except (footage.FootageError, ValueError):
        return {"channel": "", "handle": "", "seconds": 0.0, "title": ""}


def sources(links: list[dict[str, Any]], cache: Path, log: Callable[[str], None]) -> list[dict[str, Any]]:
    """The user's links as sources for the Footage stage. One that cannot be had is skipped and said."""
    from . import footage, own, things
    out: list[dict[str, Any]] = []
    for n, link in enumerate(links, 1):
        vid, timed = link["video"], "start" in link and "end" in link
        try:
            info = _info(vid)
            if timed:
                file = cache / "links" / (hashlib.sha1(f"{vid}|{link['start']:.2f}|{link['end']:.2f}".encode()).hexdigest()[:12] + ".mp4")
                if not file.is_file():
                    own._cut({"file": str(things._whole(vid, cache)), "start": link["start"], "end": link["end"]}, file)
            elif info["seconds"] > WHOLE_SECONDS:
                log(f"Link {n} was left out: the video is {info['seconds'] / 60:.0f} minutes long. Give it a from and a to time and it can be used.")
                continue
            else:
                file = footage.download(vid, cache)
            secs = footage.seconds_of(file)
            out.append({"file": str(file), "label": f"Your link · {(info['title'] or vid)[:44]}", "credit": footage.credit(info["handle"], info["channel"]),
                        "seconds": secs, "cuts": footage.scene_cuts(file), "trailer": False, "crop": footage.black_bars(file, secs),
                        "dark": [] if timed else footage.dark_spans(file), "url": f"https://www.youtube.com/watch?v={vid}",
                        "added": link.get("note") or "footage the editor added for this video"})
            log(f"Link {n}: {secs:.0f} s of \"{(info['title'] or vid)[:60]}\"" + (f" ({info['channel']})" if info["channel"] else ""))
        except (footage.FootageError, OSError) as e:
            log(f"Link {n} was left out: {e}")
    return out
