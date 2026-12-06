"""The real scan: read a channel's Shorts-only feed from YouTube and score each Short against the channel's usual views.

No key, no login. YouTube publishes a feed of a channel's latest 15 Shorts, with exact view counts, at
    https://www.youtube.com/feeds/videos.xml?playlist_id=UUSH<channel id without its leading "UC">

Everything here is plain functions with no engine state, so the scheduler can call it without holding
its lock and tests can swap the whole thing for a fake.
"""
from __future__ import annotations

import html
import http.client
import re
import statistics
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

FEED_URL = "https://www.youtube.com/feeds/videos.xml?playlist_id="
TIMEOUT = 15.0
MAX_BYTES = 3_000_000
MIN_SAMPLE = 5          # fewer Shorts than this and "usual views" means nothing
FLAG_MULTIPLE = 2.0     # at least this many times the channel's usual views
STRONG_MULTIPLE = 5.0
MAX_AGE_DAYS = 7.0      # "recent" means published within this many days

NS = {
    "a": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.8",
    "Cookie": "SOCS=CAI",  # skips the cookie-consent interstitial some regions get instead of the page
}


class ScanError(Exception):
    """A channel could not be checked. The message is plain words, shown to the user as is."""


@dataclass(frozen=True)
class Short:
    video_id: str
    title: str
    views: int
    published: str  # ISO 8601 with offset, as YouTube gives it
    about: str = ""  # the start of its description: the hashtags there often name the game when the title does not

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/shorts/{self.video_id}"


@dataclass
class ChannelCheck:
    """What one check of one channel found. `channel_id` and `name` are None when not learned."""
    channel_id: Optional[str] = None
    name: Optional[str] = None
    shorts: list[Short] = field(default_factory=list)
    lengths: dict[str, float] = field(default_factory=dict)  # seconds, for the Shorts whose length was looked up (see `lengths`)
    games: dict[str, str] = field(default_factory=dict)  # video id -> its game ("" = no one game), where that was asked (chgames)
    games_cost: float = 0.0


def feed_url(channel_id: str) -> str:
    if not re.fullmatch(r"UC[\w-]{22}", channel_id or ""):
        raise ScanError("That channel's YouTube id looks wrong.")
    return FEED_URL + "UUSH" + channel_id[2:]


def _get(url: str) -> bytes:
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.read(MAX_BYTES)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise ScanError("YouTube has nothing at that address (404).") from None
        raise ScanError(f"YouTube answered with an error ({e.code}).") from None
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError):
        # HTTPException: a reply cut off part way. ValueError: an address urllib will not send (it covers UnicodeError).
        raise ScanError("Could not reach YouTube.") from None


def resolve_handle(handle: str) -> tuple[str, Optional[str]]:
    """`@handle` -> (channel id, channel name) by reading the channel page.

    A handle may be in any alphabet; an address may not, so the handle is percent-encoded.
    """
    try:
        page = _get("https://www.youtube.com/" + urllib.parse.quote(handle, safe="@")).decode("utf-8", "replace")
    except ScanError as e:
        if "404" in str(e):
            raise ScanError(f"YouTube has no channel called {handle}.") from None
        raise
    m = re.search(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]{22})"', page)
    if not m:
        raise ScanError(f"Could not find the YouTube id for {handle}.")
    t = re.search(r'<meta property="og:title" content="([^"]*)"', page)
    name = html.unescape(t.group(1)).strip() if t else None
    return m.group(1), (name or None)


def parse_feed(raw: bytes) -> tuple[Optional[str], list[Short]]:
    """Feed XML -> (channel name, Shorts newest first). Entries missing an id or a view count are dropped."""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        raise ScanError("YouTube sent a feed that could not be read.") from None
    name_el = root.find("a:author/a:name", NS)
    name = (name_el.text or "").strip() if name_el is not None else ""
    shorts: list[Short] = []
    for e in root.findall("a:entry", NS):
        vid = (e.findtext("yt:videoId", "", NS) or "").strip()
        stats = e.find("media:group/media:community/media:statistics", NS)
        try:
            views = int(stats.get("views", "")) if stats is not None else -1
        except ValueError:
            views = -1
        published = (e.findtext("a:published", "", NS) or "").strip()
        if not re.fullmatch(r"[\w-]{6,20}", vid) or views < 0 or not published:
            continue
        title = " ".join((e.findtext("a:title", "", NS) or "").split()) or "(untitled Short)"
        about = " ".join((e.findtext("media:group/media:description", "", NS) or "").split())
        shorts.append(Short(vid, title[:200], views, published, about[:400]))
    return (name or None), shorts


def check_channel(handle: str, channel_id: Optional[str]) -> ChannelCheck:
    """One full check: learn the channel id if it is not known yet, then read its Shorts feed."""
    name: Optional[str] = None
    if not channel_id:
        channel_id, name = resolve_handle(handle)
    try:
        raw = _get(feed_url(channel_id))
    except ScanError as e:
        if "404" in str(e):
            raise ScanError("YouTube has no Shorts feed for this channel.") from None
        raise
    feed_name, shorts = parse_feed(raw)
    return ChannelCheck(channel_id, name or feed_name, shorts)


_LENGTHS: dict[str, float] = {}  # video id -> seconds: a Short's length never changes, so it is read once


def lengths(video_ids: list[str]) -> dict[str, float]:
    """How long each of these Shorts is, read from its YouTube page (the feed does not say). Only the Shorts worth
    offering are asked about, each once. One that cannot be read is simply left out."""
    out: dict[str, float] = {}
    for vid in video_ids:
        if vid not in _LENGTHS:
            try:
                m = re.search(r'"lengthSeconds":"(\d+)"', _get("https://www.youtube.com/watch?v=" + vid).decode("utf-8", "replace"))
            except ScanError:
                continue
            if not m or int(m.group(1)) <= 0:
                continue
            if len(_LENGTHS) > 2000:
                _LENGTHS.clear()
            _LENGTHS[vid] = float(m.group(1))
        out[vid] = _LENGTHS[vid]
    return out


def age_days(published: str, now: datetime) -> Optional[float]:
    try:
        t = datetime.fromisoformat(published.replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (now - t).total_seconds() / 86400.0


def usual_views(shorts: list[Short]) -> Optional[float]:
    """The channel's usual views: the median across the feed. None when there is too little to go on."""
    if len(shorts) < MIN_SAMPLE:
        return None
    med = float(statistics.median(s.views for s in shorts))
    return med if med > 0 else None


def score(shorts: list[Short], now: datetime) -> list[tuple[Short, float, bool]]:
    """(Short, multiple of usual views, flagged) for every Short. Flagged = recent and at least FLAG_MULTIPLE."""
    base = usual_views(shorts)
    if base is None:
        return []
    out = []
    for s in shorts:
        multiple = round(s.views / base, 1)
        age = age_days(s.published, now)
        out.append((s, multiple, age is not None and age <= MAX_AGE_DAYS and multiple >= FLAG_MULTIPLE))
    return out
