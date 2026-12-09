"""Topic research: find Shorts about a topic the user typed, from any channel, and judge how well each one did.

Where the numbers come from (tried on real searches, 2026-12-01; the README has the evidence):
  1. YouTube's own results page with its "Shorts" filter is read directly. It is the only search that returns Shorts:
     yt-dlp's searches (`ytsearchN:<topic> #shorts`, the "under 3 minutes" filter) return ordinary short videos
     and trailers, and yt-dlp reads nothing at all from the Shorts-filtered page. Two pages are read (any time, and
     this month) because the first favours old hits and the second favours today's uploads.
  2. That page gives an id, a title and a rounded view count, nothing else. yt-dlp then reads each chosen Short's
     own page for the channel, exact views, length, upload time and picture size.
  3. The channel's Shorts feed (scan.py) gives its usual views, so a Short is scored the way the scan scores one.

Plain functions and one bundle of replaceable tools (`Tools`), so the engine can run a search off its lock and tests
can swap every outside call for a fake.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from . import footage, openrouter, procs, scan, tiktok
from .errors import ApiError

log = logging.getLogger("engine.topics")

DEFAULT_MODEL = "google/gemini-3.1-flash-lite"
MAX_TOPIC_CHARS = 120
MAX_RECENT = 8            # topics remembered for the "search again" buttons
# A topic search looks further back than the 7-day channel scan: it is asked for by hand, about one subject, and
# YouTube's results for a subject are mostly one to four weeks old (see the README). Older than this and the moment
# the Short rode has usually passed.
MAX_AGE_DAYS = 30.0
MAX_SHORT_SECONDS = 180   # YouTube's own limit for a Short
MAX_EXAMINED = 18         # results looked at closely per search: each costs one yt-dlp page read
RECENT_FIRST = 12         # of those, how many places go first to results YouTube itself says are from this month
MAX_OFFERED = 8           # candidates one search may add to the Scan column
MIN_VIEWS = 1_000         # under this nothing is proven, whatever the multiple: 30 views on a channel that usually gets 3 is noise
MIN_MULTIPLE = 1.0        # with a usual-views figure: offered only when it did at least as well as its channel usually does
PROVEN_VIEWS = 5_000      # without one: offered only with at least this many views. Also what a multiple needs behind it to lead the ranking
DETAIL_POOL = 6           # yt-dlp processes at once
FEED_POOL = 4             # channel feeds read at once
DETAIL_TIMEOUT = 120.0

RESULTS_URL = "https://www.youtube.com/results?"
# YouTube's own filter codes, read off its results page: type = Shorts, and type = Shorts + uploaded this month.
FILTERS = ("EgIQCQ==", "EgQIBBAJ")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")  # exactly what a YouTube video id is; anything else is not passed on
DETAIL_FIELDS = "%(.{id,title,channel,uploader,channel_id,view_count,duration,timestamp,width,height})j"

JUDGE_PROMPT = """You check YouTube search results for someone researching a gaming topic. You get the topic and a numbered list of Shorts (title and channel name).
For each one decide "keep": true only when the Short is genuinely about the topic AND is video game content (games, consoles, PC hardware, the games industry).
"keep": false when the title makes clear it is about something else, or is a reaction, a compilation, music, not in English, or a low-effort AI-made or re-uploaded copy.
When the title alone does not settle it, keep it.
Reply with JSON only, one entry for every number, no others: {"results": [{"n": 1, "keep": true, "why": "a few plain words"}]}"""


class TopicError(Exception):
    """A topic could not be researched. The message is plain words, shown to the user as is."""


@dataclass(frozen=True)
class Found:
    """One Short as the results page lists it. `views` is rounded there ("1.4K views")."""
    video_id: str
    title: str
    views: int
    recent: bool = False  # listed on the this-month page


@dataclass
class Row:
    """One result looked at closely, and what became of it. `fate` is "offered" or the plain reason it was not."""
    video_id: str
    title: str
    channel: str = ""
    channel_id: Optional[str] = None
    views: int = 0
    seconds: Optional[float] = None
    published: Optional[str] = None
    age: Optional[float] = None
    upright: Optional[bool] = None
    multiple: Optional[float] = None   # None = the channel has no usual-views figure: judged on views alone
    usual: Optional[float] = None
    kept: Optional[bool] = None        # the relevance check's answer; None = not asked about this one
    why: str = ""
    fate: str = ""

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/shorts/{self.video_id}"


@dataclass
class Result:
    topic: str
    rows: list[Row] = field(default_factory=list)       # everything examined, best first
    offers: list[Row] = field(default_factory=list)     # the ones to put in the Scan column, best first
    listed: int = 0                                     # Shorts YouTube returned
    known: int = 0                                      # of those, already offered before
    cost: float = 0.0
    unchecked: str = ""                                 # why the relevance check did not happen, when it did not
    reason: str = ""                                    # why nothing is offered, when nothing is


# -- the topic itself --------------------------------------------------------------------------------
def clean_topic(raw: Any) -> str:
    """What the user typed -> the topic to search for. Raises ApiError(400) in plain words.

    The topic is only ever sent to YouTube as the percent-encoded search text of one fixed address. It is never
    part of a command line, so a leading dash or a "ytsearch:" prefix is just words to search for. Links are
    refused because a link is not a topic.
    """
    if not isinstance(raw, str):
        raise ApiError(400, "Type a topic to research.")
    if re.search(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029]", raw.strip()):  # a tab is just a space; nothing else of the kind is
        raise ApiError(400, "That topic has characters in it that cannot be searched for.")
    topic = " ".join(raw.split())
    if not topic:
        raise ApiError(400, "Type a topic to research.")
    if len(topic) > MAX_TOPIC_CHARS:
        raise ApiError(400, f"Keep the topic under {MAX_TOPIC_CHARS} characters.")
    if re.search(r"://|\bwww\.|\byoutu\.be\b|\byoutube\.com\b", topic, re.I):
        raise ApiError(400, "Type a topic in words, not a link.")
    if not re.search(r"\w", topic):
        raise ApiError(400, "Type a topic in words.")
    return topic


def remember(recent: list[str], topic: str) -> list[str]:
    """The recent-topics list with `topic` moved to the front, newest first, at most MAX_RECENT."""
    return ([topic] + [t for t in recent if t.casefold() != topic.casefold()])[:MAX_RECENT]


# -- search ------------------------------------------------------------------------------------------
def search_url(topic: str, code: str) -> str:
    return RESULTS_URL + urllib.parse.urlencode({"search_query": topic, "sp": code})


def _walk(node: Any, key: str, out: list[Any]) -> list[Any]:
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                out.append(v)
            _walk(v, key, out)
    elif isinstance(node, list):
        for v in node:
            _walk(v, key, out)
    return out


def rough_views(text: str) -> int:
    """"1.4K views" -> 1400 (an age after the count is ignored). 0 when there is no count ("No views")."""
    m = re.search(r"([\d][\d.,]*)\s*([KMB]?)\s*views?", text or "", re.I)
    if not m:
        return 0
    try:
        n = float(m.group(1).replace(",", ""))
    except ValueError:
        return 0
    return int(n * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2).upper()])


def parse_results(page: str) -> list[Found]:
    """A results page -> the Shorts on it, in YouTube's order. Raises TopicError when the page is not one."""
    m = re.search(r"ytInitialData\s*=\s*(\{.*?\})\s*;\s*</script>", page, re.S)
    try:
        data = json.loads(m.group(1)) if m else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise TopicError("YouTube's search page could not be read.")
    out: list[Found] = []
    for item in _walk(data, "shortsLockupViewModel", []):
        if not isinstance(item, dict):
            continue
        tap = _walk(item.get("onTap"), "videoId", [])
        vid = tap[0] if tap and isinstance(tap[0], str) else str(item.get("entityId") or "").rsplit("-item-", 1)[-1]
        meta = item.get("overlayMetadata") if isinstance(item.get("overlayMetadata"), dict) else {}
        title = " ".join(str((meta.get("primaryText") or {}).get("content") or "").split())
        if not VIDEO_ID.fullmatch(vid) or not title or any(f.video_id == vid for f in out):
            continue
        out.append(Found(vid, title[:200], rough_views(str((meta.get("secondaryText") or {}).get("content") or ""))))
    return out


def search(topic: str) -> list[Found]:
    """Shorts YouTube lists for the topic: the any-time page, then whatever only the this-month page has. Those on
    the this-month page are marked `recent`. One page failing is survived as long as the other answers."""
    pages: list[list[Found]] = []
    problem: Optional[Exception] = None
    for code in FILTERS:
        try:
            pages.append(parse_results(scan._get(search_url(topic, code)).decode("utf-8", "replace")))
        except (scan.ScanError, TopicError) as e:
            pages.append([])
            problem = e
    if not any(pages) and problem is not None:
        raise TopicError(str(problem))
    month = {f.video_id for f in pages[1]}
    out: dict[str, Found] = {}
    for f in pages[0] + pages[1]:
        out.setdefault(f.video_id, Found(f.video_id, f.title, f.views, f.video_id in month))
    return list(out.values())


def choose(found: list[Found]) -> list[Found]:
    """Which results to look at closely, at most MAX_EXAMINED: the most viewed, with the first RECENT_FIRST places
    kept for this month's. Without that, a subject with old hits (tried: "PC RAM prices") spends 11 of 18 looks on
    Shorts months too old to offer."""
    by_views = sorted(found, key=lambda f: -f.views)
    first = [f for f in by_views if f.recent][:RECENT_FIRST]
    return (first + [f for f in by_views if f not in first])[:MAX_EXAMINED]


# -- one Short's own page ----------------------------------------------------------------------------
def _details_batch(ids: list[str]) -> list[dict[str, Any]]:
    args = [footage._tool("yt-dlp", "SHORTS_PIPELINE_YTDLP"), "--no-warnings", "--skip-download", "--no-playlist", "--ignore-config",
            "--print", DETAIL_FIELDS, "--"] + [f"https://www.youtube.com/shorts/{i}" for i in ids]
    p = procs.run(args, capture_output=True, timeout=DETAIL_TIMEOUT, text=True, encoding="utf-8", errors="replace",
                  stdin=subprocess.DEVNULL, creationflags=footage.NO_WINDOW)
    out = []
    for line in (p.stdout or "").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def details(ids: list[str]) -> dict[str, dict[str, Any]]:
    """yt-dlp's reading of each Short's page, by id. A Short it cannot read (removed, private) is simply absent.

    Only ids are passed on, each checked and built into a fixed address after `--`, so nothing typed by the user
    reaches the command line.
    """
    ids = [i for i in ids if isinstance(i, str) and VIDEO_ID.fullmatch(i)]
    if not ids:
        return {}
    try:
        footage._tool("yt-dlp", "SHORTS_PIPELINE_YTDLP")
    except footage.FootageError:
        raise TopicError("yt-dlp is not installed on this PC, so the Shorts could not be looked up.") from None
    size = -(-len(ids) // DETAIL_POOL)
    batches = [ids[i:i + size] for i in range(0, len(ids), size)]
    try:
        with ThreadPoolExecutor(max_workers=DETAIL_POOL, thread_name_prefix="topic-details") as pool:
            done = list(pool.map(procs.carry(_details_batch), batches))
    except subprocess.TimeoutExpired:
        raise TopicError("Looking up the Shorts took too long.") from None
    except OSError:
        raise TopicError("yt-dlp could not be started.") from None
    return {d["id"]: d for batch in done for d in batch if isinstance(d.get("id"), str)}


def channel_shorts(channel_id: str) -> list[scan.Short]:
    """A channel's latest Shorts with exact views, from the same feed the scan reads."""
    return scan.check_channel("", channel_id).shorts


@dataclass
class Tools:
    """Every outside call a search makes. Tests replace them; nothing else in this module reaches outside."""
    search: Callable[[str], list[Found]] = search
    details: Callable[[list[str]], dict[str, dict[str, Any]]] = details
    feed: Callable[[str], list[scan.Short]] = channel_shorts
    chat: Callable[[dict[str, Any]], dict[str, Any]] = lambda body: openrouter.chat(body)
    tiktok: Callable[[str], Optional[dict[str, Any]]] = tiktok.details   # one pasted TikTok, looked up (Engine.add_link)


# -- relevance ---------------------------------------------------------------------------------------
def parse_verdicts(text: str, count: int) -> tuple[dict[int, tuple[bool, str]], list[str]]:
    """The model's reply -> ({number: (keep, why)}, problems). Problems empty = every Short answered once, properly."""
    try:
        data = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip()))
    except ValueError:
        return {}, ["The reply was not JSON."]
    rows = data.get("results") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return {}, ['The reply had no "results" list.']
    out: dict[int, tuple[bool, str]] = {}
    problems: list[str] = []
    for r in rows:
        n = r.get("n") if isinstance(r, dict) else None
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= count:
            problems.append("An entry had a number that is not in the list.")
        elif n in out:
            problems.append(f"Number {n} was answered twice.")
        elif not isinstance(r.get("keep"), bool):
            problems.append(f'Number {n} had no true/false "keep".')
        else:
            out[n] = (r["keep"], " ".join(str(r.get("why") or "").split())[:120])
    missing = [n for n in range(1, count + 1) if n not in out]
    if missing:
        problems.append("No answer for number " + ", ".join(str(n) for n in missing[:8]) + ".")
    return out, problems[:6]


def judge(topic: str, rows: list[Row], model: str, chat: Callable[[dict[str, Any]], dict[str, Any]]) -> tuple[float, str]:
    """Ask the model which rows are about the topic; sets `kept` and `why` on each. Returns (cost, why it was not
    done). A failed call or two unusable replies keeps every row: a search is never lost to a model hiccup.

    Only the topic and the public titles and channel names are sent.
    """
    if not rows:
        return 0.0, ""
    listing = {"topic": topic, "shorts": [{"n": i, "title": r.title, "channel": r.channel} for i, r in enumerate(rows, 1)]}
    messages = [{"role": "system", "content": JUDGE_PROMPT}, {"role": "user", "content": json.dumps(listing, ensure_ascii=False)}]
    cost, problems = 0.0, [""]
    for _attempt in range(2):
        try:
            reply = chat({"model": model, "temperature": 0, "messages": messages})
        except openrouter.ModelError as e:
            problems = [str(e)]
            break
        cost += float(reply.get("cost") or 0.0)
        verdicts, problems = parse_verdicts(str(reply.get("text") or ""), len(rows))
        if not problems:
            for i, r in enumerate(rows, 1):
                r.kept, r.why = verdicts[i]
            return cost, ""
        messages = messages[:2] + [{"role": "assistant", "content": str(reply.get("text") or "")[:4000]},
                                   {"role": "user", "content": "That reply cannot be used: " + " ".join(problems) + " Answer again, JSON only, one entry for every number."}]
    log.warning("topic research: the relevance check failed, so every result was kept: %s", " ".join(problems))
    return cost, " ".join(problems)


# -- scoring -----------------------------------------------------------------------------------------
def _published(d: dict[str, Any]) -> Optional[str]:
    ts = d.get("timestamp")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or ts <= 0:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def read_row(found: Found, d: Optional[dict[str, Any]], now: datetime) -> Row:
    """One result plus yt-dlp's reading of its page -> a Row, with `fate` set when it is not a recent true Short.

    A true Short: YouTube's Shorts filter listed it, it is at most MAX_SHORT_SECONDS long, and its picture is
    taller than it is wide (a short landscape video is not a Short).
    """
    row = Row(found.video_id, found.title, views=found.views)
    if not d:
        row.fate = "could not be read on YouTube"
        return row
    num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None  # noqa: E731
    row.title = " ".join(str(d.get("title") or "").split())[:200] or found.title
    row.channel = " ".join(str(d.get("channel") or d.get("uploader") or "").split())[:100]
    cid = d.get("channel_id")
    row.channel_id = cid if isinstance(cid, str) and re.fullmatch(r"UC[\w-]{22}", cid) else None
    row.views = int(num(d.get("view_count")) or found.views)
    row.seconds = num(d.get("duration"))
    row.published = _published(d)
    row.age = scan.age_days(row.published, now) if row.published else None
    w, h = num(d.get("width")), num(d.get("height"))
    row.upright = h > w if w and h else None
    if row.seconds is None or row.seconds > MAX_SHORT_SECONDS:
        row.fate = "too long to be a Short"
    elif row.upright is not True:
        row.fate = "not an upright video, so not a Short"
    elif row.age is None or row.age > MAX_AGE_DAYS:
        row.fate = f"older than {MAX_AGE_DAYS:g} days"
    return row


def score(row: Row, shorts: Optional[list[scan.Short]]) -> None:
    """Set the row's multiple of its channel's usual Shorts views, or leave it None when there is no such figure
    (feed unreadable, or fewer than scan.MIN_SAMPLE Shorts). The feed's exact count is used when the Short is in it."""
    for s in shorts or []:
        if s.video_id == row.video_id:
            row.views = max(row.views, s.views)
    row.usual = scan.usual_views(shorts or [])
    row.multiple = round(row.views / row.usual, 1) if row.usual else None


def rank_key(row: Row) -> tuple[int, float, int]:
    """Best first. A Short that beat its channel's usual by the scan's bar, with real views behind it, leads: biggest
    multiple first. Every other Short follows by views. Search finds channels of every size, and a big multiple on
    a channel that usually gets 50 views says little, so there views are the better guide."""
    over = row.multiple is not None and row.multiple >= scan.FLAG_MULTIPLE and row.views >= PROVEN_VIEWS
    return (0 if over else 1, -(row.multiple or 0.0) if over else 0.0, -row.views)


def shortfall(row: Row) -> str:
    """Why a Short on the topic is not worth offering, in plain words. Empty = it did well."""
    if row.views < MIN_VIEWS:
        return f"under {MIN_VIEWS:,} views, too few to tell"
    if row.multiple is None:
        return "" if row.views >= PROVEN_VIEWS else f"under {PROVEN_VIEWS:,} views and no usual figure for its channel"
    return "" if row.multiple >= MIN_MULTIPLE else f"did worse than its channel's usual ({row.multiple}x)"


def research(topic: str, model: str, tools: Tools, now: datetime, seen: Callable[[list[str]], set[str]]) -> Result:
    """The whole search. Raises TopicError (plain words) when YouTube or yt-dlp cannot be used at all."""
    res = Result(topic)
    try:
        found = tools.search(topic)
    except scan.ScanError as e:
        raise TopicError(str(e)) from None
    res.listed = len(found)
    if not found:
        res.reason = "YouTube listed no Shorts on that topic."
        return res
    known = seen([f.video_id for f in found])
    res.known = len(known)
    fresh = choose([f for f in found if f.video_id not in known])
    if not fresh:
        res.reason = "every Short YouTube listed has been offered before."
        return res
    info = tools.details([f.video_id for f in fresh])
    rows = [read_row(f, info.get(f.video_id), now) for f in fresh]
    live = [r for r in rows if not r.fate]
    res.cost, res.unchecked = judge(topic, live, model, tools.chat)
    for r in live:
        if r.kept is False:
            r.fate = "not about the topic" + (f": {r.why}" if r.why else "")
    live = [r for r in live if not r.fate]

    def feed(r: Row) -> Optional[list[scan.Short]]:
        try:
            return tools.feed(r.channel_id) if r.channel_id else None
        except scan.ScanError:
            return None

    if live:
        with ThreadPoolExecutor(max_workers=FEED_POOL, thread_name_prefix="topic-feed") as pool:
            for r, shorts in zip(live, pool.map(feed, live)):
                score(r, shorts)
    live.sort(key=rank_key)
    for r in live:
        r.fate = shortfall(r)
    good = [r for r in live if not r.fate]
    for r in good[MAX_OFFERED:]:
        r.fate = f"good, but only the best {MAX_OFFERED} are offered"
    res.offers = good[:MAX_OFFERED]
    for r in res.offers:
        r.fate = "offered"
    res.rows = live + [r for r in rows if r not in live]
    if not res.offers:
        shorts = [r for r in rows if r.upright and r.seconds is not None and r.seconds <= MAX_SHORT_SECONDS]
        recent = [r for r in shorts if r.age is not None and r.age <= MAX_AGE_DAYS]
        if not shorts:
            res.reason = "none of the results could be confirmed as a Short."
        elif not recent:
            res.reason = f"none are from the last {MAX_AGE_DAYS:g} days."
        elif not live:
            res.reason = "none of the recent ones are really about it."
        else:
            res.reason = "none did well enough to be worth copying."
    return res
