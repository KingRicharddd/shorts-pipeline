"""Pictures that pop up over a Short while the voice talks about them (owner, 2026-12-08).

"Some of these videos talk about specific articles or people, and it would be great to have that pop up on screen
too with a smooth animation in and out for the duration that it's talked about." Automatic first, by his choice
(2026-12-08); switching one off per Short comes with the editor version.

Two kinds:

  person   a real person the script names. Their photo comes from their own English Wikipedia page and from nowhere
           else: a wrong face is worse than no face. The page must carry the person's name as its title, its lead
           picture must be on Wikimedia Commons (freely licensed, so never a press photo), and a model must agree
           that the page is about the person the script means. Anyone who fails one of those gets no picture.
           The background is cut away when a cutout can be bought (Higgsfield, 1 credit); otherwise the photo sits
           in a rounded card.
  article  an article one of the script's researched facts came from, drawn as a card by this app: the site's name,
           the headline and the article's own lead picture, rounded corners. Never a screenshot, so never a cookie
           banner or an advert. The script itself never names an outlet (rewrite.py, rule 5); the card is the
           receipt on screen.

One model request says which people and articles, and the words of the script each belongs to; the times come from
the caption words, which are timed to the voice. A second small request confirms the Wikipedia pages. Everything
else is code. Nothing here can stop a Short: any trouble means fewer pictures, or none, and a line saying why.

Every outside call is in `Tools`, so tests replace them all.
"""
from __future__ import annotations

import html
import json
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import footage, openrouter, procs

FADE = 0.5             # seconds of the move in and of the move out (he wrote ".05s": under two frames at 30 a second, a hard cut)
RISE = 70              # px a picture travels while it fades
MIN_SHOW, MAX_SHOW = 2.5, 6.0
AFTER_WORDS = 2.2      # seconds a picture stays after the words it belongs to
GAP = 0.5              # seconds between two pictures
LATE = 2.0             # seconds a picture may come in after its words, waiting for the one before it
MOST_PEOPLE, MOST_ARTICLES, MOST = 3, 2, 4
TOP = 270              # px from the top of the 1080x1920 picture: under the credit line, over the captions (y 1210)
CARD_W = 880
RADIUS = 40
PHOTO_MIN = 160        # px wide: a smaller photo is mush at this size
PAGE_BYTES = 700_000
PICTURE_BYTES = 12_000_000
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36", "Accept-Language": "en"}
# Wikipedia and Wikimedia Commons refuse a program that calls itself a browser (429, "we suspect this request is
# automated") and serve one that says what it is, as their robot policy asks. Found 2026-12-09.
WIKI_UA = {"User-Agent": "ShortsPipeline/1.0 (desktop video app; python-urllib)", "Accept-Language": "en"}

PROMPT = """You plan the pictures that pop up over a short gaming video while its voiceover plays. You get the script and the numbered articles its facts came from.

Reply with JSON only, no code fence:
{"people": [{"name": "the person's full name as it is usually written", "who": "what they are, in a few words, with their company or game", "said": "the words of the script where this person is first named"}],
 "articles": [{"source": the article's number, "said": "the words of the script that begin the sentence reporting what that article says"}]}

Rules:
- "people": real, living or dead human beings the script names by name. Never a company, a game, a character or a group. At most 3, the ones the Short is about first.
- "articles": at most 2, only where the script states a specific fact that came from that article. Pick the facts a viewer would want proof of.
- "said" is copied from the script letter for letter: 2 to 8 words in a row, exactly as written there. It is how the picture is timed, so a paraphrase is useless.
- Empty lists are right when the script names nobody and leans on no article."""

CONFIRM = """A short gaming video names some people. For each one you get what the script says about them and one or more Wikipedia pages found by searching their name. Say which page, if any, is about that same person.

Reply with JSON only, no code fence: {"pages": [n, ...]} with one entry per person, in order: the number of the page that is about the same person, or 0 when none is or you cannot be sure. A page about somebody else with the same name is 0."""


class PopupError(Exception):
    """One picture could not be had. Plain words."""


def _get(url: str, limit: int = PAGE_BYTES) -> bytes:
    if not re.match(r"https://[\w.-]+/", url):
        raise PopupError("Not an https address.")
    for again in (False, True):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=WIKI_UA if re.match(r"https://[\w.-]*\.(wikimedia|wikipedia)\.org/", url) else UA), timeout=20) as r:
                return r.read(limit)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            code = getattr(e, "code", None)
            if again or code in (400, 401, 403, 404, 410):   # a site that is busy (429, 5xx) or dropped the line is asked once more
                raise PopupError(f"Could not read {urllib.parse.urlsplit(url).hostname}" + (f" (it answered {code})." if code else f": {type(e).__name__}.")) from None
            time.sleep(2.0)
    raise PopupError("Could not read the page.")


@dataclass
class Tools:
    off: bool = False    # tests: nothing is planned and nothing outside is asked
    get: Callable[..., bytes] = _get
    chat: Callable[[dict[str, Any]], dict[str, Any]] = lambda body: openrouter.chat(body)
    cutout: Optional[Callable[[Path, Path], float]] = None   # (photo, dest) -> credits spent; dest exists only when it worked


# -- which pictures --------------------------------------------------------------------------------
def _json(text: str) -> Any:
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    m = re.search(r"\{.*\}", t, re.S)
    return json.loads(m.group(0) if m else t)


def _tokens(text: str) -> list[str]:
    return [t for t in (re.sub(r"[^a-z0-9]", "", w.lower()) for w in text.split()) if t]


def _line(v: Any, most: int) -> str:
    return " ".join(v.split())[:most] if isinstance(v, str) else ""


def sources_of(research: Any) -> list[dict[str, str]]:
    """The articles a job's researched facts came from, once each, in the order they were found."""
    out: list[dict[str, str]] = []
    rows = (research or {}).get("found") or (research or {}).get("facts") or [] if isinstance(research, dict) else []
    for r in rows:
        url = r.get("source_url") if isinstance(r, dict) else None
        if isinstance(url, str) and url.startswith("https://") and not any(o["url"] == url for o in out):
            out.append({"url": url, "title": _line(r.get("source_title"), 200)})
    return out


def read(text: str, script: str, sources: int) -> dict[str, list[dict[str, Any]]]:
    """The model's plan, checked: every "said" must be words of the script, every article one of the sources.
    Raises ValueError when the reply is not the shape asked for."""
    raw = _json(text)
    if not isinstance(raw, dict):
        raise ValueError("not an object")
    spoken = " ".join(_tokens(script))
    people, articles = [], []
    for r in raw.get("people") if isinstance(raw.get("people"), list) else []:
        name, who, said = (_line(r.get(k), n) for k, n in (("name", 60), ("who", 80), ("said", 120))) if isinstance(r, dict) else ("", "", "")
        if len(name.split()) >= 2 and said and " ".join(_tokens(said)) in spoken and not any(p["name"].lower() == name.lower() for p in people):
            people.append({"kind": "person", "name": name, "who": who, "said": said})
    for r in raw.get("articles") if isinstance(raw.get("articles"), list) else []:
        n, said = (r.get("source"), _line(r.get("said"), 120)) if isinstance(r, dict) else (None, "")
        if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= sources and said and " ".join(_tokens(said)) in spoken and not any(a["source"] == n for a in articles):
            articles.append({"kind": "article", "source": n, "said": said})
    return {"people": people[:MOST_PEOPLE], "articles": articles[:MOST_ARTICLES]}


def ask(script: str, sources: list[dict[str, str]], model: str, chat: Callable[[dict[str, Any]], dict[str, Any]]) -> tuple[dict[str, list[dict[str, Any]]], float]:
    """(the plan, its cost). Two goes at a reply that cannot be read. Raises openrouter.ModelError or ValueError."""
    listed = "\n".join(f"{i}. {s['title'] or s['url']} ({urllib.parse.urlsplit(s['url']).hostname})" for i, s in enumerate(sources, 1)) or "(none)"
    body = {"model": model, "temperature": 0, "messages": [{"role": "system", "content": PROMPT},
                                                            {"role": "user", "content": f"The script:\n{script}\n\nThe articles:\n{listed}"}]}
    cost, why = 0.0, ""
    for _go in (1, 2):
        reply = chat(body)
        cost += float(reply.get("cost") or 0.0)
        try:
            return read(str(reply.get("text") or ""), script, len(sources)), cost
        except ValueError as e:
            why = str(e)
    raise ValueError(f"The plan for the pop-up pictures could not be read ({why}).")


# -- when ------------------------------------------------------------------------------------------
def find_words(said: str, words: list[dict[str, Any]]) -> Optional[tuple[int, int]]:
    """Where `said` is spoken: (index of its first caption word, index of its last). The caption words are the
    script's own words, but a number may be written out differently, so a run of at least two words that match at
    the start of `said` is enough."""
    want = _tokens(said)
    have = [re.sub(r"[^a-z0-9]", "", str(w.get("text") or "").lower()) for w in words]
    best: Optional[tuple[int, int]] = None
    for i in range(len(have)):
        k = 0
        while k < len(want) and i + k < len(have) and have[i + k] == want[k]:
            k += 1
        if k == len(want):
            return i, i + k - 1
        if k >= 2 and (best is None or k > best[1] - best[0] + 1):
            best = (i, i + k - 1)
    return best


def place(items: list[dict[str, Any]], words: list[dict[str, Any]], seconds: float, blocked: Optional[list[tuple[float, float]]] = None) -> list[dict[str, Any]]:
    """Give each picture its time on screen, from the caption words: it comes in just before its words and stays
    AFTER_WORDS past them, between MIN_SHOW and MAX_SHOW. Pictures never overlap (a person comes before an article, then the earlier one is kept whole and
    the later one starts after it, or is dropped when it would come in more than LATE after its words), none runs over the end, and none
    sits on a stretch in `blocked` (a played clip that fills the screen). Returned in the order they appear."""
    have = [re.sub(r"[^a-z0-9]", "", str(w.get("text") or "").lower()) for w in words]

    def slot(first: int, last: int) -> tuple[float, float]:
        start = max(0.0, float(words[first]["start"]) - 0.15)
        return start, start + min(MAX_SHOW, max(MIN_SHOW, float(words[last]["end"]) - start + AFTER_WORDS))

    timed = []
    for it in items:
        at = find_words(it["said"], words)
        if at is None:
            continue
        slots = [slot(*at)]
        last_name = (_tokens(str(it.get("name") or "")) or [""])[-1] if it.get("kind") == "person" else ""
        if last_name:   # a person is named more than once: a later mention will do when the first has no room
            slots += [slot(i, i) for i, w in enumerate(have) if w in (last_name, last_name + "s") and i > at[1]]
        timed.append(dict(it, slots=slots))
    out: list[dict[str, Any]] = []
    for it in sorted(timed, key=lambda x: (x.get("kind") != "person", x["slots"][0][0])):   # people first: where two want the same moment, the person has it
        if len(out) >= MOST:
            break
        for start, end in it["slots"]:
            end = min(end, seconds - 0.3)
            before = [o for o in out if o["start"] <= start < o["end"] + GAP]
            if before:   # one is still up: this one waits for it, up to LATE, and keeps its time
                late = max(o["end"] for o in before) + GAP - start
                if late > LATE:
                    continue
                start, end = start + late, min(max(end, start + late + MIN_SHOW), seconds - 0.3)
            if end - start < MIN_SHOW or any(start < b and a < end for a, b in blocked or []) or any(start < o["end"] + GAP and o["start"] < end + GAP for o in out):
                continue
            out.append({k: v for k, v in it.items() if k != "slots"} | {"start": round(start, 2), "end": round(end, 2)})
            break
    return sorted(out, key=lambda x: x["start"])


# -- a person's photo ------------------------------------------------------------------------------
def wiki_pages(name: str, get: Callable[..., bytes], wait: float = 1.5) -> Optional[list[dict[str, Any]]]:
    """English Wikipedia pages whose title is this name (a bracketed note after it allowed: "Phil Spencer (business
    executive)") and whose lead picture is on Wikimedia Commons: [{"title", "about", "text", "photo", "file"}]."""
    q = urllib.parse.urlencode({"action": "query", "format": "json", "generator": "search", "gsrsearch": name, "gsrlimit": 5,
                                "prop": "pageimages|description|extracts", "piprop": "thumbnail|name", "pithumbsize": 900,
                                "exintro": 1, "explaintext": 1, "exchars": 500})
    data = None
    for again in (False, True):   # Wikipedia now and then refuses one request: asked once more before giving up
        try:
            data = json.loads(get("https://en.wikipedia.org/w/api.php?" + q))
            break
        except (PopupError, ValueError):
            if again:
                return None       # not read at all, which is not the same as "no such page"
            time.sleep(wait)
    pages = sorted(((data.get("query") or {}).get("pages") or {}).values(), key=lambda p: p.get("index", 99)) if isinstance(data, dict) else []
    out = []
    for p in pages:
        title = str(p.get("title") or "")
        thumb = p.get("thumbnail") or {}
        src = str(thumb.get("source") or "")
        if _tokens(re.sub(r"\s*\([^)]*\)$", "", title)) != _tokens(name):
            continue
        if not re.match(r"https://(upload|thumb).wikimedia.org/wikipedia/commons/", src) or int(thumb.get("width") or 0) < PHOTO_MIN:
            continue   # no picture, a small one, or one kept on Wikipedia itself as "fair use": not free to reuse
        out.append({"title": title, "about": _line(p.get("description"), 120), "text": _line(p.get("extract"), 500), "photo": src, "file": str(p.get("pageimage") or "")})
    return out[:3]


def confirm(people: list[dict[str, Any]], model: str, chat: Callable[[dict[str, Any]], dict[str, Any]]) -> tuple[list[Optional[dict[str, Any]]], float]:
    """For each person (with "pages" from wiki_pages) the page a model agrees is about them, or None. One request
    for all of them; a reply that cannot be read means nobody is confirmed."""
    asked = [p for p in people if p.get("pages")]
    if not asked:
        return [None] * len(people), 0.0
    blocks = []
    for i, p in enumerate(asked, 1):
        pages = "\n".join(f"   page {k}: {g['title']}. {g['about']}. {g['text']}" for k, g in enumerate(p["pages"], 1))
        blocks.append(f"Person {i}: {p['name']}. In the script: {p['who'] or 'no more is said'}.\n{pages}")
    try:
        reply = chat({"model": model, "temperature": 0, "messages": [{"role": "system", "content": CONFIRM}, {"role": "user", "content": "\n\n".join(blocks)}]})
        picks = _json(str(reply.get("text") or "")).get("pages")
    except (openrouter.ModelError, ValueError, AttributeError):
        return [None] * len(people), 0.0
    cost = float(reply.get("cost") or 0.0)
    if not isinstance(picks, list) or len(picks) != len(asked):
        return [None] * len(people), cost
    chosen = {id(p): (p["pages"][n - 1] if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= len(p["pages"]) else None) for p, n in zip(asked, picks)}
    return [chosen.get(id(p)) for p in people], cost


def photo_credit(file: str, get: Callable[..., bytes]) -> str:
    """Who took a Commons photo and under which licence, for the credits ("" when it cannot be read)."""
    if not file:
        return ""
    q = urllib.parse.urlencode({"action": "query", "format": "json", "titles": "File:" + file, "prop": "imageinfo", "iiprop": "extmetadata"})
    try:
        pages = ((json.loads(get("https://commons.wikimedia.org/w/api.php?" + q)).get("query") or {}).get("pages") or {}).values()
        meta = (next(iter(pages)).get("imageinfo") or [{}])[0].get("extmetadata") or {}
    except (PopupError, ValueError, StopIteration, AttributeError):
        return ""
    plain = lambda k: _line(html.unescape(re.sub(r"<[^>]+>", "", str((meta.get(k) or {}).get("value") or ""))), 80)  # noqa: E731
    who, licence = plain("Artist"), plain("LicenseShortName")
    return ", ".join(x for x in (who, licence, "Wikimedia Commons") if x)


# -- an article's card -----------------------------------------------------------------------------
def _meta(page: str, key: str) -> str:
    m = (re.search(r'<meta[^>]+(?:property|name)=["\']%s["\'][^>]+content=["\']([^"\']+)' % re.escape(key), page, re.I)
         or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']%s["\']' % re.escape(key), page, re.I))
    return html.unescape(m.group(1)).strip() if m else ""


def site_name(url: str) -> str:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return re.sub(r"^(www|blog|news|m)\.", "", host)


def article(source: dict[str, str], get: Callable[..., bytes]) -> dict[str, str]:
    """What the card shows: {"site", "headline", "picture" (an https address, or "")}. The headline is the one
    research kept, without the site's name tacked on; the page is read only for its picture and the site's name."""
    try:
        page = get(source["url"]).decode("utf-8", "replace")
    except PopupError:
        page = ""
    site = _line(_meta(page, "og:site_name"), 40) or site_name(source["url"])
    headline = source["title"] or _line(_meta(page, "og:title"), 200)
    headline = re.sub(r"\s+[-|–—]\s+[^-|–—]{2,40}$", "", headline) if re.search(r"\s[-|–—]\s", headline) else headline
    picture = _meta(page, "og:image")
    return {"site": site, "headline": headline, "picture": picture if picture.startswith("https://") else ""}


# -- drawing ---------------------------------------------------------------------------------------
def wrap(text: str, per_line: int, most: int) -> list[str]:
    """Words into lines of at most `per_line` characters; past `most` lines the last one ends in an ellipsis."""
    lines: list[str] = []
    for word in text.split():
        if lines and len(lines[-1]) + 1 + len(word) <= per_line:
            lines[-1] += " " + word
        else:
            lines.append(word[:per_line])
    if len(lines) > most:
        lines = lines[:most]
        lines[-1] = lines[-1][:per_line - 1].rstrip(" ,.;:") + "…"
    return lines


def _ffmpeg(args: list[str], work: Path) -> None:
    try:
        p = procs.run([footage._tool("ffmpeg", "SHORTS_PIPELINE_FFMPEG"), "-hide_banner", "-nostdin", "-v", "error", "-y", *args], capture_output=True, timeout=120,
                      text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=footage.NO_WINDOW, cwd=str(work))
    except (subprocess.TimeoutExpired, OSError, footage.FootageError) as e:
        raise PopupError(f"The picture could not be drawn ({type(e).__name__}).") from None
    if p.returncode != 0:
        last = next((l for l in reversed((p.stderr or "").splitlines()) if l.strip()), "")
        raise PopupError(f"The picture could not be drawn. {last[:160]}".strip())


def _rounded(radius: int) -> str:
    """Round the corners of an RGBA picture, with a soft edge."""
    edge = f"clip({radius}+0.5-hypot(abs(X-W/2)-(W/2-{radius}),abs(Y-H/2)-(H/2-{radius})),0,1)"
    return ("format=rgba,geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':"
            f"a='255*if(gt(abs(X-W/2),W/2-{radius})*gt(abs(Y-H/2),H/2-{radius}),{edge},1)'")


def _text(work: Path, name: str, text: str) -> str:
    (work / name).write_text(text, encoding="utf-8")
    return name


def card(dest: Path, work: Path, fonts: Path, small: str, big: str, picture: Optional[Path] = None, width: int = CARD_W, picture_h: int = 440) -> Path:
    """A rounded dark card: the picture across the top (when there is one), a small line in capitals, then the big
    line in up to three rows. Used for an article (site, headline) and for a person with no cutout (who, name)."""
    work.mkdir(parents=True, exist_ok=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    for f in ("Montserrat-Bold.otf", "Montserrat-ExtraBold.otf"):
        if not (work / f).is_file() and (fonts / f).is_file():
            (work / f).write_bytes((fonts / f).read_bytes())
    pad, big_size, row = 44, 50, 64
    lines = wrap(big, max(12, int((width - 2 * pad) / (big_size * 0.62))), 3)
    top = picture_h if picture else 0
    height = top + pad + 30 + 22 + row * len(lines) + pad - 10
    height += height % 2
    draw = [f"drawtext=expansion=none:fontfile=Montserrat-Bold.otf:textfile={_text(work, 'small.txt', wrap(small.upper(), max(10, int((width - 2 * pad) / (28 * 0.66))), 1)[0] if small.strip() else ' ')}:fontsize=28:fontcolor=0xFFD24A:x={pad}:y={top + pad}"]
    for i, line in enumerate(lines):
        draw.append(f"drawtext=expansion=none:fontfile=Montserrat-ExtraBold.otf:textfile={_text(work, f'big{i}.txt', line)}:fontsize={big_size}:fontcolor=white:x={pad}:y={top + pad + 30 + 22 + row * i}")
    base = ["-f", "lavfi", "-i", f"color=c=0x141414:s={width}x{height}:d=1"]
    if picture:
        graph = (f"[1:v]scale={width}:{picture_h}:force_original_aspect_ratio=increase,crop={width}:{picture_h}:(iw-ow)/2:(ih-oh)*0.25[p];"
                 f"[0:v][p]overlay=0:0," + ",".join(draw) + "," + _rounded(RADIUS))
        args = base + ["-i", str(picture), "-filter_complex", graph]
    else:
        args = base + ["-vf", ",".join(draw) + "," + _rounded(RADIUS)]
    _ffmpeg(args + ["-frames:v", "1", str(dest)], work)
    return dest


def cut_card(dest: Path, work: Path, fonts: Path, cutout: Path, name: str, who: str, height: int = 620) -> Path:
    """A person with the background cut away, their name on a plate under them."""
    work.mkdir(parents=True, exist_ok=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    for f in ("Montserrat-Bold.otf", "Montserrat-ExtraBold.otf"):
        if not (work / f).is_file() and (fonts / f).is_file():
            (work / f).write_bytes((fonts / f).read_bytes())
    total = height + 150
    graph = (f"[1:v]format=rgba,scale=-2:{height}:force_original_aspect_ratio=decrease[c];[0:v]format=rgba,colorchannelmixer=aa=0[bg];"
             f"[bg][c]overlay=(W-w)/2:0:format=auto,"
             f"drawtext=expansion=none:fontfile=Montserrat-ExtraBold.otf:textfile={_text(work, 'name.txt', name[:40])}:fontsize=50:fontcolor=white:x=(w-text_w)/2:y={height + 22}:box=1:boxcolor=0x141414@0.92:boxborderw=18,"
             f"drawtext=expansion=none:fontfile=Montserrat-Bold.otf:textfile={_text(work, 'who.txt', who.upper()[:44])}:fontsize=26:fontcolor=0xFFD24A:x=(w-text_w)/2:y={height + 104}:box=1:boxcolor=0x141414@0.92:boxborderw=12")
    _ffmpeg(["-f", "lavfi", "-i", f"color=c=black:s={CARD_W}x{total}:d=1", "-i", str(cutout), "-filter_complex", graph, "-frames:v", "1", str(dest)], work)
    return dest


def _download(url: str, dest: Path, get: Callable[..., bytes]) -> Path:
    data = get(url, PICTURE_BYTES)
    if len(data) < 2000:
        raise PopupError("The picture was empty.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return dest


# -- the whole job ---------------------------------------------------------------------------------
def build(script: str, research: Any, words: list[dict[str, Any]], seconds: float, folder: Path, fonts: Path, model: str, tools: Tools,
          blocked: Optional[list[tuple[float, float]]] = None, log: Callable[[str], None] = lambda _t: None) -> dict[str, Any]:
    """Plan and draw a Short's pop-up pictures into `folder`: {"items": [{"kind", "name", "start", "end", "file",
    "url", "credit", "on": True}], "cost" (dollars), "credits" (Higgsfield), "notes": [plain lines]}. `file` is the
    picture's name inside `folder`. Never raises for one picture; raises ValueError / ModelError only when the plan
    itself cannot be had."""
    sources = sources_of(research)
    plan, cost = ask(script, sources, model, tools.chat)
    notes: list[str] = []
    people = plan["people"]
    for p in people:
        found = wiki_pages(p["name"], tools.get)
        p["pages"] = found or []
        if found is None:
            notes.append(f"{p['name']}: Wikipedia could not be read just now, so no picture. \"Look for pictures again\" tries once more.")
            continue
        if not p["pages"]:
            notes.append(f"{p['name']}: no Wikipedia page with a free photo, so no picture")
    picked, more = confirm(people, model, tools.chat)
    cost += more
    for p, page in zip(people, picked):
        if p["pages"] and page is None:
            notes.append(f"{p['name']}: the Wikipedia page found could not be confirmed as the same person, so no picture")
        p["page"] = page
    wanted = place([p for p in people if p.get("page")] + plan["articles"], words, seconds, blocked)
    for it in people + plan["articles"]:
        if (it["kind"] == "article" or it.get("page")) and not any(w is not None and w["said"] == it["said"] and w["kind"] == it["kind"] for w in wanted):
            notes.append(f"{it.get('name') or 'An article'}: no room on screen at that moment, so no picture")
    items, credits = [], 0.0
    work = folder / "work"
    for n, it in enumerate(wanted, 1):
        name = f"popup{n}.png"
        try:
            if it["kind"] == "person":
                page = it["page"]
                photo = _download(page["photo"], work / f"photo{n}.jpg", tools.get)
                cut = work / f"cut{n}.png"
                if tools.cutout is not None:
                    credits += tools.cutout(photo, cut)
                if cut.is_file():
                    cut_card(folder / name, work, fonts, cut, it["name"], it["who"])
                else:
                    card(folder / name, work, fonts, it["who"] or "", it["name"], photo, width=600, picture_h=640)
                items.append({"kind": "person", "name": it["name"], "start": it["start"], "end": it["end"], "file": name, "on": True, "cutout": cut.is_file(),
                              "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(page["title"].replace(" ", "_")), "credit": photo_credit(page["file"], tools.get)})
            else:
                src = sources[it["source"] - 1]
                a = article(src, tools.get)
                picture = None
                if a["picture"]:
                    try:
                        picture = _download(a["picture"], work / f"lead{n}.img", tools.get)
                    except PopupError:
                        picture = None
                try:
                    card(folder / name, work, fonts, a["site"], a["headline"], picture)
                except PopupError:
                    if picture is None:
                        raise
                    card(folder / name, work, fonts, a["site"], a["headline"], None)   # a lead picture ffmpeg cannot read: the card without it
                items.append({"kind": "article", "name": a["headline"], "start": it["start"], "end": it["end"], "file": name, "on": True, "url": src["url"], "credit": a["site"]})
        except PopupError as e:
            notes.append(f"{it.get('name') or 'An article'}: {e}")
    return {"items": items, "cost": round(cost, 6), "credits": credits, "notes": notes}


# -- on the video ----------------------------------------------------------------------------------
def inputs(items: list[dict[str, Any]], fps: int) -> list[str]:
    """ffmpeg's input arguments for the pictures, in order: each a still held for its time on screen."""
    args: list[str] = []
    for it in items:
        args += ["-loop", "1", "-framerate", str(fps), "-t", f"{it['end'] - it['start'] + 0.1:.3f}", "-i", str(it["file"])]
    return args


def graph(items: list[dict[str, Any]], first_input: int, video_in: str, video_out: str, fade: float = FADE) -> list[str]:
    """The filter chains that lay the pictures over `[video_in]`, giving `[video_out]`: each fades in while it
    settles down into place and fades out while it lifts away, centred, its top at TOP."""
    chains, label = [], video_in
    for k, it in enumerate(items):
        a, b = float(it["start"]), float(it["end"])
        f = min(fade, (b - a) / 3)
        chains.append(f"[{first_input + k}:v]format=rgba,fade=t=in:st=0:d={f:.3f}:alpha=1,fade=t=out:st={b - a - f:.3f}:d={f:.3f}:alpha=1,setpts=PTS+{a:.3f}/TB[pop{k}]")
        nxt = video_out if k == len(items) - 1 else f"vpop{k}"
        y = f"{TOP}+{RISE}*pow(1-clip((t-{a:.3f})/{f:.3f},0,1),2)-{RISE}*pow(clip((t-{b - f:.3f})/{f:.3f},0,1),2)"
        chains.append(f"[{label}][pop{k}]overlay=x=(W-w)/2:y='{y}':eof_action=pass:enable='between(t,{a:.3f},{b:.3f})'[{nxt}]")
        label = nxt
    return chains


def credit_lines(stored: Any) -> list[str]:
    """What the description must say about the photos shown: one sentence for each shown picture whose licence
    asks for its maker to be named."""
    items = (stored or {}).get("items") or [] if isinstance(stored, dict) else []
    return [f"Photo of {i['name']}: {i['credit']}." for i in items if i.get("kind") == "person" and i.get("on", True) and i.get("credit") not in (None, "", "Wikimedia Commons")]
