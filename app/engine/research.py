"""Researched context for a source Short that is too short: real, checkable facts about the same story, each tied
to a web page the search really returned. Runs inside the Script stage, before the draft (see rewrite.py).

Owner, 2026-12-02, on stretching short sources: "Yes, add researched context." The house standard says a thin story
is expanded with real context, reception and the take, never padding.

How (checked against OpenRouter's own documentation and real calls on 2026-12-02; the README has the numbers): one
chat request with OpenRouter's web plugin (`plugins: [{"id": "web", "engine": "exa"}]`). OpenRouter runs the search,
puts the results in front of the model, and returns them beside the answer as `annotations` (url, title, and the
page's own words as `content`). The model only picks and words the facts; it is never the source of an address.

What makes a fact usable is decided here, in code, not by the model (`tie`):
  - its address must be one the search returned (compared as addresses, not as text), and the title shown is the
    search's, not the model's;
  - the page's returned words must back it: every number in the fact is on the page, and most of its telling words;
  - forums, video sites, social networks and fan wikis are never a source;
  - a page dated after the Short was uploaded is never a source (`page_date`: the date the search gives for the
    page, else a date in its address). The prompt asks for this too, but a prompt is only a request. A page with no
    date that can be read is kept and its fact says so (`source_date` None; the job panel shows "date unknown").
    That is most pages: see `page_date`.
A fact that fails is dropped and the reason is kept for the problem report. Nothing is invented to fill a gap: when
no fact survives, the Short is written as long as the real material allows and says so.

Only public things are sent: the Short's title, its upload date and what is said in it.
"""
from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any, Callable, Optional

from . import openrouter, trace

DEFAULT_MODEL = "anthropic/claude-haiku-5.5"
ENGINE = "exa"            # OpenRouter's search engine for this: $0.007 a request, and it returns each page's own words
MAX_RESULTS = 8
MAX_FACTS = 8
MIN_WORD_SHARE = 0.6      # of a fact's telling words (5 letters or more) that must be in the page's returned words
# Never a source for something stated as fact in a Short: anyone can write anything there.
BLOCKED = ("reddit.com", "fandom.com", "quora.com", "youtube.com", "youtu.be", "x.com", "twitter.com", "facebook.com", "tiktok.com",
           "instagram.com", "pinterest.com", "threads.net", "discord.com", "steamcommunity.com", "medium.com", "tumblr.com")

PROMPT = """You find background for a short gaming news video that is too thin on its own. You get the story (title, upload date, what the video says). Web search results come with this request.

Pick up to {most} facts from the search results that would add REAL context to this story: how it came about, the wider pattern it belongs to, how players or the press received it, or a closely related development.

Rules:
- Only what a search result states outright. Copy every name, number and date exactly as the result gives it. Add nothing from memory.
- About THIS story: the same game, company or event. Not general trivia about the series.
- The video was uploaded on {date}. Use only what was already known by then, and skip anything a later result contradicts.
- Nothing speculative as fact. A rumour, leak, estimate or opinion is only usable when worded as one, with who said it ("Bloomberg reported that...", "the studio's CEO said...").
- Prefer the publisher's, developer's or platform holder's own pages and well known gaming, tech or business outlets. Never forums, social posts, fan wikis or video pages.
- Nothing the video already says.
- Each fact is one or two plain sentences that make sense on their own.

Reply with JSON only, no code fence:
{{"facts": [{{"text": "the fact", "source_url": "the exact address of the search result it comes from", "source_title": "that result's title"}}]}}
If the results hold nothing usable, reply {{"facts": []}}."""


def subject(title: str, published: str = "") -> str:
    """The search question: the Short's public title, tidied (no hashtags, no emoji), and the month it is from."""
    t = re.sub(r"#\w+", " ", title)
    t = " ".join(re.sub(r"[^\w\s'’\"“”.,:;!?&$%/+-]", " ", t).split())
    when = ""
    m = re.match(r"(\d{4})-(\d{2})", published or "")
    if m and 1 <= int(m.group(2)) <= 12:
        when = " (" + "January February March April May June July August September October November December".split()[int(m.group(2)) - 1] + " " + m.group(1) + ")"
    return f"{t}{when}: background, context and reaction to this gaming news story"


def messages(title: str, published: str, said: str) -> list[dict[str, Any]]:
    day = (published or "")[:10] or "an unknown date"
    story = {"title": title, "uploaded": day, "what_the_video_says": said}
    return [{"role": "system", "content": PROMPT.format(most=MAX_FACTS, date=day) + "\n\nThe story:\n" + json.dumps(story, ensure_ascii=False)},
            {"role": "user", "content": subject(title, published)}]


def read(text: str) -> list[dict[str, str]]:
    """The model's reply -> [{"text", "source_url", "source_title"}], as written. Raises ModelError when it is not
    the shape asked for."""
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    m = re.search(r"\{.*\}", t, re.S)  # a search-backed model sometimes adds a sentence around its JSON
    try:
        raw = json.loads(m.group(0) if m else t)
    except ValueError:
        raise openrouter.ModelError("The research answer was not in the expected format.") from None
    rows = raw.get("facts") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise openrouter.ModelError("The research answer was not in the expected format.")
    out = []
    for r in rows:
        if isinstance(r, dict) and isinstance(r.get("text"), str) and r["text"].strip() and isinstance(r.get("source_url"), str):
            out.append({"text": " ".join(r["text"].split())[:500], "source_url": r["source_url"].strip(), "source_title": " ".join(str(r.get("source_title") or "").split())[:200]})
    return out


def address(url: str) -> str:
    """An address reduced to what makes it one page: host without "www.", path without a closing slash, its query
    without tracking tags; no fragment, no scheme. "" when it is not a web address."""
    try:
        u = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return ""
    if u.scheme not in ("http", "https") or not u.hostname:
        return ""
    host = u.hostname.lower().removeprefix("www.")
    query = "&".join(q for q in u.query.split("&") if q and not q.lower().startswith(("utm_", "ref=", "fbclid", "gclid")))
    return host + u.path.rstrip("/") + ("?" + query if query else "")


def blocked(url: str) -> bool:
    host = address(url).split("/", 1)[0].split("?", 1)[0]
    return any(host == d or host.endswith("." + d) for d in BLOCKED)


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,.]*", text)}


def _telling(text: str) -> set[str]:
    return {w for w in re.sub(r"[^a-z0-9' ]", " ", text.lower().replace("’", "'")).split() if len(w) >= 5}


def backed(fact: str, content: str) -> str:
    """Why the page's returned words do not back a fact, in plain words; "" when they do. Every number in the fact
    must be on the page, and at least MIN_WORD_SHARE of its telling words."""
    missing = sorted(_numbers(fact) - _numbers(content))
    if missing:
        return f"its figure {missing[0]} is not in what the page says"
    words = _telling(fact)
    if words:
        share = len(words & _telling(content)) / len(words)
        if share < MIN_WORD_SHARE:
            return f"only {round(100 * share)}% of its wording is in what the page says"
    return ""


def _day(text: Any) -> str:
    """The YYYY-MM-DD a text starts with, when that is a real day of this century; else ""."""
    m = re.match(r"(20\d\d)-(\d\d)-(\d\d)", text.strip()) if isinstance(text, str) else None
    return m.group(0) if m and 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31 else ""


def page_date(page: dict[str, Any]) -> str:
    """The day a returned page was published, as YYYY-MM-DD: the date the search gave for it, else a date written
    in its address (".../2026/11/30/...", ".../2026-11-30-..." or "...-2026-11-30/"). "" when neither can be read.
    Seen 2026-12-02: OpenRouter's search results carry no date of their own (only url, title, content), so in
    practice it is the address that tells, and most pages (bbc.com, for one) have none in theirs."""
    given = _day(page.get("published"))
    if given:
        return given
    m = re.search(r"(?:/(20\d\d)([/-])(\d\d)\2(\d\d)|-(20\d\d)-(\d\d)-(\d\d))(?=[/-])", urllib.parse.urlsplit(str(page.get("url") or "")).path + "/")
    if not m:
        return ""
    return _day("-".join((m.group(1), m.group(3), m.group(4)) if m.group(1) else m.group(5, 6, 7)))


def tie(facts: list[dict[str, str]], citations: list[dict[str, str]], published: str = "", most: int = MAX_FACTS) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Keep only facts tied to a page the search really returned: (kept, dropped with "why"). A kept fact carries
    the search's own address and title, and the page's date (`source_date`, None when it has none that can be
    read). The model's word that a page says something is never enough. `published` is when the Short was
    uploaded: a fact from a page dated after that day is dropped."""
    pages = {address(c["url"]): c for c in citations if address(c["url"])}
    uploaded = _day(published)
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, str]] = []
    for f in facts:
        page = pages.get(address(f["source_url"]))
        if page is None:
            why = "its source address was not among the search results"
        elif blocked(page["url"]):
            why = "its source is a forum, social or video site"
        elif not page.get("content"):
            why = "the search returned none of the page's words to check it against"
        else:
            why = backed(f["text"], page["content"])
        when = page_date(page) if page else ""
        if not why and uploaded and when > uploaded:
            why = f"its page is dated {when}, after the Short was uploaded ({uploaded})"
        if not why and any(f["text"].lower() == k["text"].lower() for k in kept):
            why = "it repeats another fact"
        if why:
            dropped.append(dict(f, why=why))
        else:
            kept.append({"text": f["text"], "source_title": page["title"] or f["source_title"] or address(page["url"]), "source_url": page["url"],  # type: ignore[index]
                         "source_date": when or None})
    return kept[:most], dropped


Chat = Callable[[dict[str, Any]], dict[str, Any]]

# -- an original idea ---------------------------------------------------------------------------------
# A job made from an idea has no source Short (owner, 2026-12-08): every fact of its script comes from here, so more
# is asked for than for a thin source, and a second search is made when the first leaves too little to fill a Short.
IDEA_FACTS = 12
IDEA_ENOUGH = 6
IDEA_PROMPT = """You gather the facts for a short gaming video made from an idea. You get the idea in the editor's own words: a topic, and perhaps an angle or a direction to take. Web search results come with this request.

Pick up to {most} facts from the search results that a 75 second video on this idea needs: what the thing is and what happened, the names, numbers and dates that matter, how it came about, who it affects, how players or the press received it, and what is still not known.

Rules:
- Only what a search result states outright. Copy every name, number and date exactly as the result gives it. Add nothing from memory.
- About THIS idea: the game, company, person or event it names, and the angle it asks for. Not general trivia.
- Today is {date}. Prefer what is current; when results disagree, use the newest and skip what it contradicts.
- Nothing speculative as fact. A rumour, leak, estimate or opinion is only usable when worded as one, with who said it ("Bloomberg reported that...", "the studio's CEO said...").
- Prefer the publisher's, developer's or platform holder's own pages and well known gaming, tech or business outlets. Never forums, social posts, fan wikis or video pages.
- No two facts that say the same thing, and no more than 4 facts from any one page: a video built on one article is that article read aloud.
- When the idea asks a question or takes an angle, pick the facts that answer it before the ones that merely concern the same game.
- Each fact is one or two plain sentences that make sense on their own.

Reply with JSON only, no code fence:
{{"facts": [{{"text": "the fact", "source_url": "the exact address of the search result it comes from", "source_title": "that result's title"}}]}}
If the results hold nothing usable, reply {{"facts": []}}."""


def idea_messages(idea: str, today: str, angle: str = "") -> list[dict[str, Any]]:
    asked = " ".join(re.sub(r"[^\w\s'’\"“”.,:;!?&$%/+-]", " ", idea).split())[:300]
    return [{"role": "system", "content": IDEA_PROMPT.format(most=IDEA_FACTS, date=today or "an unknown date") + "\n\nThe idea:\n" + idea},
            {"role": "user", "content": f"{asked}: {angle or 'the facts, names, numbers and dates'}"}]


def idea(text: str, today: str, model: str, chat: Optional[Chat] = None) -> dict[str, Any]:
    """The facts for a Short made from an idea: the same result as `search`. One search for the facts, and a second
    for how it was received when the first leaves fewer than IDEA_ENOUGH; what both found is put together. Raises
    ModelError when a request fails; finding nothing is not an error."""
    got = search("", "", "", model, chat, asked=idea_messages(text, today), most=IDEA_FACTS)
    if len(got["facts"]) < IDEA_ENOUGH:
        again = search("", "", "", model, chat, asked=idea_messages(text, today, "background, how it came about and how players and the press reacted"), most=IDEA_FACTS)
        have = {f["text"].lower() for f in got["facts"]}
        got = {"facts": (got["facts"] + [f for f in again["facts"] if f["text"].lower() not in have])[:IDEA_FACTS], "dropped": got["dropped"] + again["dropped"],
               "pages": got["pages"] + again["pages"], **{k: got[k] + again[k] for k in ("cost", "tokens_in", "tokens_out")}}
    return got


def run(title: str, published: str, said: str, model: str, chat: Optional[Chat] = None) -> dict[str, Any]:
    """`search` once, and once more when nothing usable came back: the same Short got 0 facts from 8 pages on one
    request and 6 on the next, and a Short left at 40 s for want of a second look costs more than a cent."""
    got = search(title, published, said, model, chat)
    if not got["facts"]:
        again = search(title, published, said, model, chat)
        for k in ("cost", "tokens_in", "tokens_out"):
            again[k] += got[k]
        again["dropped"] = got["dropped"] + again["dropped"]
        got = again
    return got


def search(title: str, published: str, said: str, model: str, chat: Optional[Chat] = None, asked: Optional[list[dict[str, Any]]] = None,
           most: int = MAX_FACTS) -> dict[str, Any]:
    """One search-backed request: {"facts": [{"text", "source_title", "source_url", "source_date"}], "dropped": [...], "pages": how
    many pages the search returned, "cost", "tokens_in", "tokens_out"}. Raises ModelError in plain words when the
    request fails or the answer cannot be read; finding nothing is not an error. `asked` is the request's own messages
    when it is not about a source Short (`idea`), and `most` how many facts it may keep."""
    reply = (chat or openrouter.chat)({
        "model": model, "temperature": 0.2, "messages": asked or messages(title, published, said),
        "plugins": [{"id": "web", "engine": ENGINE, "max_results": MAX_RESULTS, "exclude_domains": list(BLOCKED)}],
    })
    base = {"cost": float(reply.get("cost") or 0.0), "tokens_in": int(reply.get("tokens_in") or 0), "tokens_out": int(reply.get("tokens_out") or 0)}
    citations = list(reply.get("citations") or [])
    try:
        facts = read(str(reply.get("text") or ""))
    except openrouter.ModelError as e:
        e.cost = base["cost"]  # type: ignore[attr-defined]  # paid for all the same: the caller counts it
        raise
    kept, dropped = tie(facts, citations, published, most)
    trace.note("fact", what="Research: what the search returned and what was kept",
               value=f"{len(citations)} pages: {[c['url'] for c in citations]}. Kept {len(kept)} of {len(facts)} facts. Dropped: {[(d['text'][:80], d['why']) for d in dropped] or 'none'}.")
    return {"facts": kept, "dropped": dropped, "pages": len(citations), **base}
