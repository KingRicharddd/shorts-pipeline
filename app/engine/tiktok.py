"""A TikTok as the source of a Short (owner, 2026-12-08).

A YouTube Short is watched by the Breakdown model at its own address. No model route takes a TikTok address, so a
TikTok is downloaded to this PC (yt-dlp), made small (ffmpeg) and handed to the model as a file inside the request.
Measured 2026-12-08 on one 65 s TikTok: 8.5 MB as downloaded, 3.1 MB at SMALL_HEIGHT, breakdown $0.0033, transcript
right.

A TikTok job's `video_id` is "tt" and the TikTok's own number, so it can never be taken for a YouTube id (11
characters) and is safe in a file name. Its address is rebuilt from that number, and from the creator's handle when
the job's channel holds one ("@name"); TikTok answers at "@_" when it does not.

Only fixed addresses built here are passed to yt-dlp, after `--`: nothing typed by the user reaches a command line.
"""
from __future__ import annotations

import base64
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Optional

from . import footage, procs

MAX_SECONDS = 180.0
SMALL_HEIGHT = 640          # the picture the model is sent: enough to read on-screen words, a third of the size
MAX_FILE = 14_000_000       # bytes of the small file: the request carries it as text, a third bigger again
ID = re.compile(r"tt(\d{15,22})")
FULL = re.compile(r"tiktok\.com/(?:@([\w.-]{1,40})/(?:video|photo)|embed(?:/v2)?|player/v1)/(\d{15,22})", re.I)
SHARE = re.compile(r"(?:(vm|vt)\.tiktok\.com/|tiktok\.com/(t)/)([A-Za-z0-9]{6,16})", re.I)
FIELDS = "%(.{id,title,description,channel,uploader,view_count,duration,timestamp,width,height})j"


class TikTokError(Exception):
    """A TikTok could not be looked up or fetched. Plain words. `retry` as in errors.Failure."""

    def __init__(self, message: str, retry: bool = True) -> None:
        super().__init__(message)
        self.retry = retry


def is_id(video_id: Any) -> bool:
    return isinstance(video_id, str) and ID.fullmatch(video_id) is not None


def parse(url: Any) -> Optional[str]:
    """A TikTok address as typed -> the fixed address to look up, or None when it is not a TikTok video address.
    The share links (vm.tiktok.com/..., tiktok.com/t/...) are kept as they are: only TikTok knows what they point at."""
    text = str(url or "").strip()
    m = FULL.search(text)
    if m:
        return address("tt" + m.group(2), "@" + m.group(1) if m.group(1) else "")
    m = SHARE.search(text)
    if m:
        return f"https://{m.group(1).lower()}.tiktok.com/{m.group(3)}/" if m.group(1) else f"https://www.tiktok.com/t/{m.group(3)}/"
    return None


def address(video_id: str, channel: str = "") -> str:
    """Where a TikTok job's source is. `channel` is the job's channel: used when it is the creator's handle."""
    m = ID.fullmatch(video_id or "")
    if not m:
        raise TikTokError("That is not a TikTok.", retry=False)
    handle = channel[1:] if re.fullmatch(r"@[\w.-]{1,40}", channel or "") else "_"
    return f"https://www.tiktok.com/@{handle}/video/{m.group(1)}"


def player(video_id: str) -> str:
    """TikTok's own player for a page inside the app."""
    return "https://www.tiktok.com/player/v1/" + ID.fullmatch(video_id).group(1)  # type: ignore[union-attr]


def _yt() -> str:
    try:
        return footage._tool("yt-dlp", "SHORTS_PIPELINE_YTDLP")
    except footage.FootageError:
        raise TikTokError("yt-dlp is not installed on this PC, so a TikTok cannot be fetched.", retry=False) from None


def _run(args: list[str], timeout: float, what: str) -> subprocess.CompletedProcess:
    try:
        return procs.run(args, capture_output=True, timeout=timeout, text=True, encoding="utf-8", errors="replace",
                         stdin=subprocess.DEVNULL, creationflags=footage.NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise TikTokError(f"{what} took too long.") from None
    except OSError:
        raise TikTokError(f"{Path(args[0]).stem} could not be started.", retry=False) from None


def details(where: str) -> Optional[dict[str, Any]]:
    """yt-dlp's reading of one TikTok (`where` comes from `parse`), in the app's own words:
    {"video_id", "title", "channel", "views", "seconds", "published", "picture"}. None when TikTok will not show it."""
    if not (FULL.search(where) or SHARE.search(where)) or not where.startswith("https://"):
        return None
    p = _run([_yt(), "--no-warnings", "--skip-download", "--no-playlist", "--ignore-config", "--print", FIELDS, "--", where], 90, "Looking up the TikTok")
    d: Any = None
    for line in (p.stdout or "").splitlines():
        try:
            d = json.loads(line)
            break
        except ValueError:
            continue
    if not isinstance(d, dict) or not isinstance(d.get("id"), str) or not re.fullmatch(r"\d{15,22}", d["id"]):
        return None
    num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None  # noqa: E731
    handle = d.get("uploader") if isinstance(d.get("uploader"), str) and re.fullmatch(r"[\w.-]{1,40}", d["uploader"]) else ""
    words = " ".join(re.sub(r"#\S+", " ", str(d.get("title") or d.get("description") or "")).split())[:120]
    ts = num(d.get("timestamp"))
    from datetime import datetime, timezone
    return {"video_id": "tt" + d["id"], "title": words or f"A TikTok by {handle or 'an unnamed creator'}",
            "channel": "@" + handle if handle else " ".join(str(d.get("channel") or "").split())[:100],
            "views": int(num(d.get("view_count")) or 0), "seconds": num(d.get("duration")),
            "published": datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts and ts > 0 else None,
            "picture": bool(num(d.get("width")) and num(d.get("height")))}


def download(video_id: str, folder: Path, channel: str = "", name: str = "") -> Path:
    """The TikTok itself, picture and sound, into `folder` (once). H.264 when TikTok offers it."""
    dest = folder / f"{name or video_id}.mp4"
    if dest.is_file() and dest.stat().st_size > 50_000:
        return dest
    folder.mkdir(parents=True, exist_ok=True)
    p = _run([_yt(), "--no-warnings", "--no-playlist", "--ignore-config", "-S", "vcodec:h264,res:1080", "-f", "bv*+ba/b", "--merge-output-format", "mp4",
              "--max-filesize", "300M", "-o", str(dest.with_suffix("")) + ".%(ext)s", "--", address(video_id, channel)], 600, "Downloading the TikTok")
    if p.returncode != 0 or not dest.is_file():
        last = next((l for l in reversed((p.stderr or p.stdout or "").splitlines()) if l.strip()), "")
        gone = re.search(r"private|unavailable|removed|not available|deleted|does not exist", last, re.I) is not None
        raise TikTokError(f"The TikTok could not be downloaded. {last[:160]}".strip(), retry=not gone)
    return dest


def small(source: Path, dest: Path) -> Path:
    """A copy small enough to send inside a request: SMALL_HEIGHT tall, 24 frames a second, mono sound."""
    p = _run([footage._tool("ffmpeg", "SHORTS_PIPELINE_FFMPEG"), "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", str(source),
              "-vf", f"scale=-2:{SMALL_HEIGHT}", "-r", "24", "-c:v", "libx264", "-crf", "30", "-preset", "veryfast", "-pix_fmt", "yuv420p",
              "-c:a", "aac", "-b:a", "64k", "-ac", "1", "-movflags", "+faststart", str(dest)], 300, "Preparing the TikTok")
    if p.returncode != 0 or not dest.is_file() or dest.stat().st_size < 10_000:
        last = next((l for l in reversed((p.stderr or "").splitlines()) if l.strip()), "")
        raise TikTokError(f"The TikTok could not be prepared for the model. {last[:160]}".strip())
    if dest.stat().st_size > MAX_FILE:
        raise TikTokError(f"The TikTok is too big to hand to the model ({dest.stat().st_size / 1e6:.0f} MB once made small).", retry=False)
    return dest


def for_model(video_id: str, folder: Path, channel: str = "") -> tuple[str, Optional[float]]:
    """Fetch a TikTok and return (the file as the address a model request carries, its real length in seconds)."""
    source = download(video_id, folder, channel)
    try:
        seconds: Optional[float] = footage.seconds_of(source)
    except footage.FootageError:
        seconds = None
    data = small(source, folder / f"{video_id}_small.mp4").read_bytes()
    return "data:video/mp4;base64," + base64.b64encode(data).decode("ascii"), seconds
