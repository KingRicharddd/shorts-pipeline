"""The real Breakdown: hand a YouTube Short's link to a video-capable model through OpenRouter and get back
its transcript, beats, on-screen notes and the creator's verbal tics, then sanity-check the answer.

Tested 2026-11-30: Gemini through Google AI Studio accepts the YouTube link directly (no download). Gemini through
Vertex does not, so the request pins the AI Studio route. `google/gemini-3.1-flash-lite` gave good timings for about
one cent a Short; `google/gemini-2.5-flash-lite` squeezed a 3 minute Short into 60 seconds, which the checks below catch.

Times: the model is asked for seconds and writes its lines and beats that way, but not always the total. Seen
2026-12-02 on a 75 s Short, in eleven replies out of eleven (four in a stuck job's history, seven captured): every line in plain seconds, ending at 76, with
"duration_seconds": 116 (once 117), which is 1:16 without its colon. No Short tested before was over a minute, so it had never
shown, and the length check failed that job every time. `read` therefore takes a time in any of the ways a model
writes one ("1:16", "1:16.4", 76.4) and, knowing the Short's real length, notices minutes-and-seconds digits and
reads them as such: the total on its own, the timeline as a whole (one reading for every line, beat and on-screen
note of a reply, never a mix).

The prompt is NOT the cure and is left as it was. Three clearer wordings were tried the same day (seconds spelt out
with examples over a minute; the same without naming the wrong forms; the total tied to the last line's end). Each
left the 75 s Short at 116 and made a 156 s Short answer 237 in six replies out of six, one of them with its whole
timeline in such digits, where the plain wording below got 157 in four out of four. Talk of minutes seems to pull
the model towards them, so say less, and read what comes back.

Whose voice: since 2026-12-02 a second, small request (CLIP_PROMPT) asks which transcript lines are not the creator
speaking but a recording the creator plays (a news anchor, a trailer line, an interview), and who that is. Such a
clip is later played with its own picture and sound instead of being dubbed in the cloned voice (clips.py). The
answer is checked in code (`mark_clips`, `clip_stretches`): only real line numbers count, a stretch too short to be
worth cutting to stays the narrator's, and a reply that calls most of the Short a clip is not believed. A Short
with no clip is stored exactly as it was before, and a clip request that fails never fails the breakdown.

Plain functions, no engine state. The paid call itself lives in openrouter.py.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

import tempfile
from pathlib import Path

from . import openrouter, scan, tiktok

DEFAULT_MODEL = "google/gemini-3.1-flash-lite"
# Who is speaking needs better ears than the breakdown does. Tested 2026-12-02 on a 179 s Short with one narrator:
# gemini-3.1-flash-lite called 10 of his 32 lines "a game character" (it went by the picture) in 4 replies of 4;
# gemini-3.8-flash answered "no clips" 2 of 2, and named the interviewer and the guest line by line on two Shorts
# that do play an interview. It costs $0.004 to $0.018 a Short.
CLIP_MODEL = "google/gemini-3.8-flash"
MIN_CLIP_SECONDS = 1.5   # a played clip shorter than this is not worth cutting away to: it stays the narrator's line
MIN_CLIP_WORDS = 3
CLIP_JOIN_GAP = 1.0      # clip lines by one speaker this close together are one clip
MOST_CLIP = 0.6          # a reply that marks more than this share of the speech as clips has mixed the two up
MOST_CLIPS = 2           # played clips a Short may keep. More, and it is not rewritten around them: it is presented (see `settle_kind`)
KINDS = ("report", "commentary", "reaction", "interview", "skit")
MIN_COVERAGE = 0.75      # the transcript must reach at least this far into the Short
LENGTH_TOLERANCE = 0.10  # the model's idea of the length may be off by this share (or 5 s, whichever is more)
MOST_DRIFT = 0.25        # times that run this far past the real end are the model's clock running slow: they are squeezed to fit, not refused

PROMPT = """You are breaking down a YouTube Short so a writer can study how it is built. Watch and listen to all of it.
Reply with JSON only, no code fence, in exactly this shape:
{
  "duration_seconds": number,
  "hook": "the opening line, word for word",
  "transcript": [{"start": seconds, "end": seconds, "text": "what is said, word for word"}],
  "beats": [{"start": seconds, "end": seconds, "purpose": "hook | setup | detail | turn | payoff | call to action", "summary": "one line"}],
  "on_screen": [{"start": seconds, "end": seconds, "what": "what the picture shows (gameplay, trailer, article, face cam, text card)", "text": "any words on screen, else empty"}],
  "creator_tics": ["catchphrases, sign-offs or verbal habits specific to this creator"]
}
Cover the whole video from 0 to the end. The first beat is the hook. Timings must come from the video, not guesses.
Keep on_screen to changes of picture, not one entry per caption word."""

# Whose voice each line is. Asked in a second, small request of its own: adding it to PROMPT made a 179 s Short's
# transcript stop early or run past the end in 3 replies of 5 (2026-12-02), where the plain prompt passed 3 of 3.
CLIP_PROMPT = """Listen to this YouTube Short. Below are its spoken lines, numbered, with their times.
One voice, the creator's, speaks most of a Short like this: the voice that narrates, explains and gives opinions. It is the creator's line whatever the picture shows meanwhile: gameplay, a trailer or a character on screen do not change whose voice it is. The creator reading something aloud, quoting someone or putting on a voice is still the creator. A creator who is SEEN talking (a face cam, a stream, a webcam in the corner) is still the creator: their own lines, shouted or calm, are never a played recording. A creator ACTING a scene and playing every part in it (a gamer and a developer, a player and an NPC, a boss and an employee), with a changed voice, costume, camera angle or caption for each part, is still the creator in every line: none of it is a played recording.
Sometimes the creator stops talking and plays a recording in which a DIFFERENT voice is heard: a news anchor, an interviewer or the person interviewed, a trailer's own voice-over, a line spoken by a game character.
List only the lines where the voice heard is not the creator's. When unsure, leave the line out.
Reply with JSON only, no code fence:
{"creator_voice": "the creator's voice in a few words",
 "clips": [{"lines": [numbers of the lines heard in one played recording], "who": "who is speaking in it, as exactly as the video lets you tell", "voice": "how this voice differs from the creator's", "shown": "what the picture shows meanwhile"}],
 "captions": true or false,
 "kind": "report" or "commentary" or "reaction" or "interview" or "skit",
 "idea": "the subject of this video and the one point it makes about it, stated as a plain claim in one or two sentences a stranger would understand, with its names and numbers. Never what happens in the video, and never 'the creator' or 'the video'",
 "news": "the news or fact this video is about, in one to three plain neutral sentences, with its names, numbers and dates; empty when there is none"}
"clips" is [] when the creator speaks every line. "captions" is true when the video shows its spoken words as captions on the picture.
"kind" is what the video mostly IS. Pick one:
- "report": the creator presents information: what happened, what is coming, facts, numbers, a list, a comparison.
- "commentary": the creator argues a point of view in a composed way: a take, a criticism, a prediction or a recommendation, backed by reasons or examples ("the one flaw this game has", "why this will fail"). Scripted or calm, addressed to the viewer.
- "reaction": the creator is venting, live and emotional, at something in front of them: an outburst at an article, post or announcement they are reading, with shouting, swearing, insults or lines aimed at the company itself ("you disgust me", "what are you doing?"). The feeling is the content; there is little argument or information beyond it. Having a strong opinion is NOT enough: a composed opinion is "commentary".
- "interview": mostly other people's recordings, with the creator saying little.
- "skit": the creator ACTS a made-up scene instead of talking to the viewer, usually as a joke about a game, a company or players. One person plays every part: two or more characters who speak TO EACH OTHER (a kid and a parent, a player and a developer, a boss and an employee), or a single character living through a pretend situation (pretending to play a game that does absurd things, pretending to be the developer). The lines are spoken in character, inside the scene, not as statements to the viewer. One put-on voice for a single quoted line inside a normal explanation is NOT a skit.
When unsure between "commentary" and "reaction", answer "commentary". When unsure whether it is a skit, it is one only if most of the lines are spoken in character inside a scene.
"idea" for a skit is the real thing the skit jokes about, never the plot of the scene. Not "a student fails to talk his mom into a day off and finds his whole class skipped too", but "GTA 6's launch is so big that students and teachers alike are staying home for it".
"news" states only what happened, never how the creator feels about it. Take it from what is said and from any article or post shown on screen.

Lines:
"""


BreakdownError = openrouter.ModelError  # plain words, shown to the user as is


def video_seconds(video_id: str) -> Optional[float]:
    """The Short's real length, read from its YouTube page. None when the page does not say."""
    try:
        page = scan._get("https://www.youtube.com/watch?v=" + video_id).decode("utf-8", "replace")
    except scan.ScanError:
        return None
    m = re.search(r'"lengthSeconds":"(\d+)"', page)
    return float(m.group(1)) if m and int(m.group(1)) > 0 else None


def unavailable(video_id: str) -> str:
    """Why YouTube will not play a Short ("This video is unavailable", "This video is private"), or "" when it plays
    or the page could not be read. Only what YouTube itself calls gone counts: a request to sign in does not."""
    try:
        page = scan._get("https://www.youtube.com/watch?v=" + video_id).decode("utf-8", "replace")
    except scan.ScanError:
        return ""
    m = re.search(r'"playabilityStatus":\{"status":"([A-Z_]+)"(?:,"reason":"([^"]*)")?', page)
    if not m or m.group(1) == "OK":
        return ""
    reason = m.group(2) or ""
    return reason if m.group(1) == "ERROR" or re.search(r"private|unavailable|removed|terminated|deleted", reason, re.I) else ""


def ask_model(model: str, video_id: str, url: Optional[str] = None) -> dict[str, Any]:
    """One request. Returns {"text", "cost", "tokens_in", "tokens_out"}. Raises BreakdownError in plain words.
    `url` is the video when it is not on YouTube: the file itself, as a data address (tiktok.for_model)."""
    return openrouter.chat({
        "model": model,
        "provider": {"only": ["google-ai-studio"]},  # the only route that accepts a YouTube link
        "temperature": 0.2,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": PROMPT},
            {"type": "video_url", "video_url": {"url": url or "https://www.youtube.com/watch?v=" + video_id}},
        ]}],
    })


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if v == v and abs(v) != float("inf") else None


CLOCK = re.compile(r"(?:(\d{1,2}):)?(\d{1,3}):(\d{1,2}(?:\.\d+)?)")  # h:mm:ss, m:ss, m:ss.s


def _seconds(v: Any) -> tuple[Optional[float], bool]:
    """A time as a model may write it -> (seconds, whether it was written with a colon). A number, a number in
    quotes ("76.4", "76.4s"), "1:16", "1:16.4" or "0:01:16". (None, False) when it is none of those."""
    if isinstance(v, str):
        t = v.strip().lower().rstrip("s").strip()
        m = CLOCK.fullmatch(t)
        if m and float(m.group(3)) < 60 and (m.group(1) is None or int(m.group(2)) < 60):
            return int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + float(m.group(3)), True
        try:
            return _num(float(t)), False
        except ValueError:
            return None, False
    return _num(v), False


def as_clock(v: float) -> Optional[float]:
    """Digits that are minutes and seconds run together, in seconds: 116 (1:16) -> 76, 205.5 (2:05.5) -> 125.5.
    None when they cannot be that (the last two digits are 60 or more, or the number is negative)."""
    if v < 0 or v % 100 >= 60:
        return None
    return (v // 100) * 60 + v % 100


def _slack(real_seconds: float) -> float:
    return max(5.0, real_seconds * LENGTH_TOLERANCE)


def _rows(rows: Any) -> list[tuple[dict[str, Any], float, float, bool]]:
    """The rows that carry a readable start and end: (the row, start, end, either was written with a colon)."""
    out = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        (start, c1), (end, c2) = _seconds(r.get("start")), _seconds(r.get("end"))
        if start is not None and end is not None:
            out.append((r, start, end, c1 or c2))
    return out


def digits_are_clock(lists: list[list[tuple[dict[str, Any], float, float, bool]]], real_seconds: Optional[float]) -> bool:
    """True when a reply's plain-number times are minutes and seconds run together (104 meaning 1:04).

    They are read that way only when all of this holds, so a reply that is simply wrong is still rejected:
    some time is over 59 (below that the two readings are the same); every time has last two digits under 60;
    read as minutes and seconds each list still runs forward (no start before the one before it, no end before
    its start); and the plain reading runs past the Short's real end while the other ends inside it. When the
    real length is not known nothing is converted: there is then nothing to tell the two readings apart with (a
    gap between 59 and 100 looked like a sign, but a reply of three long lines has one too)."""
    plain = [v for rows in lists for _r, a, b, clock in rows if not clock for v in (a, b)]
    if not plain or max(plain) <= 59:
        return False
    if any(as_clock(v) is None for v in plain):
        return False
    for rows in lists:
        before = 0.0
        for _r, a, b, clock in rows:
            a, b = (a, b) if clock else (as_clock(a), as_clock(b))
            if a < before or b < a:  # type: ignore[operator]
                return False
            before = a  # type: ignore[assignment]
    if not real_seconds:
        return False
    top, limit = max(plain), real_seconds + _slack(real_seconds)
    return top > limit >= as_clock(top)  # type: ignore[operator]


def _timed(rows: list[tuple[dict[str, Any], float, float, bool]], text_keys: tuple[str, ...], clock: bool = False) -> list[dict[str, Any]]:
    """Keep rows that have a sane start and end; copy the named text fields as trimmed strings. With `clock`, a
    time written as a plain number is minutes and seconds run together (see digits_are_clock)."""
    out = []
    for r, start, end, colon in rows:
        if clock and not colon:
            start, end = as_clock(start), as_clock(end)  # type: ignore[assignment]
        if start is None or end is None or start < 0 or end < start:
            continue
        row: dict[str, Any] = {"start": round(start, 2), "end": round(end, 2)}
        for k in text_keys:
            row[k] = " ".join(str(r.get(k) or "").split())
        out.append(row)
    out.sort(key=lambda r: (r["start"], r["end"]))
    return out


def clip_stretches(transcript: list[dict[str, Any]], on_screen: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """The played clips of a Short, from the lines the model marked "clip": ([{"n", "start", "end", "who", "said",
    "shown"}], notes in plain words). Marks that do not hold up are taken off the lines (they become the narrator's):
    a stretch under MIN_CLIP_SECONDS or MIN_CLIP_WORDS, and every mark when over MOST_CLIP of the speech is called a
    clip (then the model has taken the creator for the clip). `shown` is what the on-screen notes say is on the
    picture during the clip. Lines that are clips keep "speaker": "clip", "who" and gain "clip": its number."""
    runs: list[list[dict[str, Any]]] = []
    for i, row in enumerate(transcript):
        if row.get("speaker") != "clip":
            continue
        last = runs[-1][-1] if runs else None
        if last is not None and transcript[i - 1] is last and row["start"] - last["end"] <= CLIP_JOIN_GAP \
                and (row.get("who") or "").lower() == (last.get("who") or "").lower():
            runs[-1].append(row)
        else:
            runs.append([row])
    notes: list[str] = []
    spoken = sum(r["end"] - r["start"] for r in transcript)
    marked = sum(r["end"] - r["start"] for run in runs for r in run)
    if runs and spoken > 0 and marked / spoken > MOST_CLIP:
        notes.append(f"{round(100 * marked / spoken)}% of the speech in this Short was heard as played recordings, not the creator. That is too much to keep as clips "
                     "(the Short would be mostly someone else's recording), so every line is treated as the creator's. This Short may not suit a rewrite.")
        runs = []
    kept = []
    for run in runs:
        words = sum(len(r["text"].split()) for r in run)
        if run[-1]["end"] - run[0]["start"] >= MIN_CLIP_SECONDS and words >= MIN_CLIP_WORDS:
            kept.append(run)
    clips = []
    inside = {id(r) for run in kept for r in run}
    for row in transcript:
        if id(row) not in inside:
            row.pop("speaker", None)
            row.pop("who", None)
    for n, run in enumerate(kept, 1):
        start, end = run[0]["start"], run[-1]["end"]
        for r in run:
            r["clip"] = n
        shown = [" ".join(x for x in (o.get("what", ""), ("(text: " + o["text"] + ")") if o.get("text") else "") if x)
                 for o in on_screen if o["start"] < end and o["end"] > start]
        clips.append({"n": n, "start": start, "end": end, "who": run[0].get("who") or "", "said": " ".join(r["text"] for r in run),
                      "shown": "; ".join(s for s in shown if s)[:300]})
    return clips, notes


def ask_clips(model: str, video_id: str, transcript: list[dict[str, Any]], url: Optional[str] = None) -> dict[str, Any]:
    """One request: which of these lines are a played recording. Returns what openrouter.chat returns."""
    lines = "\n".join(f"{i}. [{r['start']:g}-{r['end']:g} s] {r['text']}" for i, r in enumerate(transcript, 1))
    return openrouter.chat({
        "model": model,
        "provider": {"only": ["google-ai-studio"]},
        "temperature": 0,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": CLIP_PROMPT + lines},
            {"type": "video_url", "video_url": {"url": url or "https://www.youtube.com/watch?v=" + video_id}},
        ]}],
    })


def mark_clips(b: dict[str, Any], text: str) -> list[str]:
    """Put the clip request's answer on a breakdown: the lines it names get "speaker": "clip" and "who", and the
    breakdown gains "clips" and "captions" when a clip holds up (`clip_stretches`). Returns notes in plain words.
    Raises BreakdownError when the reply cannot be read; the breakdown is then untouched."""
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        raw = json.loads(t)
    except ValueError:
        raise BreakdownError("The model's answer about played clips was not in the expected format.") from None
    rows = raw.get("clips") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise BreakdownError("The model's answer about played clips was not in the expected format.")
    lines = b["transcript"]
    shown: dict[int, str] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("lines"), list):
            continue
        who = " ".join(str(row.get("who") or "").split())[:80]
        for n in row["lines"]:
            if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= len(lines):
                lines[n - 1]["speaker"], lines[n - 1]["who"] = "clip", who
                shown[n - 1] = " ".join(str(row.get("shown") or "").split())[:200]
    said = {id(r): shown.get(i, "") for i, r in enumerate(lines)}
    clips, notes = clip_stretches(lines, b.get("on_screen") or [])
    for c in clips:  # the clip request's own word on the picture comes first; the on-screen notes add to it
        own = next((said[id(r)] for r in lines if r.get("clip") == c["n"] and said[id(r)]), "")
        c["shown"] = "; ".join(x for x in (own, c["shown"]) if x)[:300]
    if clips:  # only a Short with a clip carries these: one without is stored exactly as before
        b["clips"] = clips
        b["captions"] = raw.get("captions") is True
    return notes + settle_kind(b, raw.get("kind"), raw.get("news"), raw.get("idea"))


def settle_kind(b: dict[str, Any], kind: Any, news: Any, idea: Any = None) -> list[str]:
    """What kind of video the source is, and what that means for the Short made from it. Returns notes in plain words.

    A report (and a Short with up to MOST_CLIPS played clips) is stored as before and rewritten by the usual method.
    A reaction, one person's feelings about a piece of news, is not rewritten: the Short made from it PRESENTS the
    news instead, in the house voice, with none of the creator's own picture or sound (`style` "present",
    rewrite.py). So is a Short that plays more than MOST_CLIPS clips: cutting back and forth between the cloned
    voice and other people's recordings that often is disorienting (owner, 2026-12-03). Either way its clip marks
    are taken off, and `news` is kept: what happened, with no opinion in it.

    A skit, one creator acting every part of a made-up scene, is presented too (owner, 2026-12-08): one cloned voice
    cannot play the parts, and a beat-for-beat rewrite of dialogue reads as nonsense. The Short made from it says
    the point the skit makes, straight to the viewer.

    `idea`, what the video is about and the one point it makes, is kept for every kind: the hook is written from it
    (rewrite.py), not from the source's own opening line."""
    kind = kind if kind in KINDS else ""
    news = " ".join(str(news or "").split())[:600]
    idea = " ".join(str(idea or "").split())[:400]
    clips = b.get("clips") or []
    if kind:
        b["kind"] = kind
    if idea:
        b["idea"] = idea
    if kind not in ("reaction", "skit") and len(clips) <= MOST_CLIPS:
        return []
    for row in b["transcript"]:
        for k in ("speaker", "who", "clip"):
            row.pop(k, None)
    b.pop("clips", None)
    b.pop("captions", None)
    b["style"] = "present"
    b["news"] = news or (idea if kind == "skit" else "")
    if kind == "skit":
        return ["This Short is a skit: the creator acts out a scene and plays every part. One voice cannot play the parts, so the Short made from it says the point the skit makes, straight to the viewer, with none of the creator's own picture or sound."
                + ("" if b["news"] else " No clear point could be made out underneath it.")]
    if kind == "reaction":
        return ["This Short is one person's reaction to a piece of news, so the Short made from it presents the news itself: no opinion taken over, and none of the creator's own picture or sound."
                + ("" if news else " No clear news could be made out underneath it.")]
    return [f"This Short plays {len(clips)} clips of other people. More than {MOST_CLIPS} makes a Short that cuts back and forth too often, so it is written as a presentation of the information, with no clips."]


def _clock_text(seconds: float) -> str:
    return f"{int(seconds // 60)}:{int(seconds % 60):02d}"


def read(text: str, real_seconds: Optional[float] = None) -> tuple[dict[str, Any], list[str]]:
    """The model's reply -> (a clean breakdown, notes in plain words about how its times were read; usually none).
    `real_seconds` is the Short's real length when known: it is what tells seconds from minutes-and-seconds digits.
    Raises BreakdownError when the reply is not the shape that was asked for."""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        raw = json.loads(t)
    except ValueError:
        raise BreakdownError("The model's breakdown was not in the expected format.") from None
    if not isinstance(raw, dict):
        raise BreakdownError("The model's breakdown was not in the expected format.")
    notes: list[str] = []
    lists = [_rows(raw.get(k)) for k in ("transcript", "beats", "on_screen")]
    clock = digits_are_clock(lists, real_seconds)
    if clock:
        top = max(v for rows in lists for _r, a, b, colon in rows if not colon for v in (a, b))
        notes.append(f"The model wrote its times as minutes and seconds run together ({top:g} for {_clock_text(as_clock(top) or 0)}), so every time was read that way.")
    transcript = [r for r in _timed(lists[0], ("text",), clock) if r["text"]]
    if not transcript:
        raise BreakdownError("The model returned no transcript. The Short may have no speech.")
    said, colon = _seconds(raw.get("duration_seconds"))
    if said is not None and not colon and said > 59 and as_clock(said) is not None:
        # The total is one number on its own, so it is judged on its own: against the real length when that is
        # known, else against where the transcript ends.
        mark = real_seconds or max(r["end"] for r in transcript)
        if abs(said - mark) > _slack(mark) and abs(as_clock(said) - mark) <= _slack(mark):  # type: ignore[operator]
            if not clock:
                notes.append(f"The model wrote the Short's length as {said:g}, meaning {_clock_text(as_clock(said) or 0)}, so it was read as {as_clock(said):g} s.")
            said = as_clock(said)
    beats, on_screen = _timed(lists[1], ("purpose", "summary"), clock), _timed(lists[2], ("what", "text"), clock)
    last = max(r["end"] for r in transcript)
    if real_seconds and real_seconds + _slack(real_seconds) < last <= real_seconds * (1 + MOST_DRIFT):
        # The words are right and in order but the model's clock ran slow, the same way every time it is asked (job 54,
        # 2026-12-08: 88 s of times on a 77 s Short, three replies of three). Asking again cures nothing; the times do
        # fit when squeezed evenly onto the real length.
        by = real_seconds / last
        for r in transcript + beats + on_screen:
            r["start"], r["end"] = round(min(r["start"] * by, real_seconds), 2), round(min(r["end"] * by, real_seconds), 2)
        notes.append(f"The model's times ran to {last:g} s on a Short of {real_seconds:g} s, so every time was squeezed evenly to fit.")
    return {
        "duration_seconds": said,
        "hook": " ".join(str(raw.get("hook") or "").split()),
        "transcript": transcript,
        "beats": beats,
        "on_screen": on_screen,
        "creator_tics": [" ".join(str(x).split()) for x in (raw.get("creator_tics") or []) if isinstance(x, str) and x.strip()][:20],
    }, notes


def parse(text: str, real_seconds: Optional[float] = None) -> dict[str, Any]:
    """`read` without the notes."""
    return read(text, real_seconds)[0]


def problems(b: dict[str, Any], real_seconds: Optional[float]) -> list[str]:
    """Plain-word reasons this breakdown should not be trusted. Empty list = it passes."""
    out: list[str] = []
    last = max(r["end"] for r in b["transcript"])
    if not b["beats"]:
        out.append("The breakdown has no beats.")
    if real_seconds:
        slack = _slack(real_seconds)
        said = b["duration_seconds"]
        if said is not None and abs(said - real_seconds) > slack:
            out.append(f"The model thought the Short is {said:.0f} s long; it is {real_seconds:.0f} s.")
        if last > real_seconds + slack:
            out.append(f"The transcript runs to {last:.0f} s but the Short is only {real_seconds:.0f} s long.")
        if last < real_seconds * MIN_COVERAGE:
            out.append(f"The transcript stops at {last:.0f} s of {real_seconds:.0f} s.")
    return out


def parts(b: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
    """The source in order, as the script is built from it: the narrator's words beat by beat ({"kind": "beat",
    "text"}) and each played clip where it falls ({"kind": "clip", "n", "who", "said", "seconds"}). A beat with a clip
    in its middle is two beats around it. A Short with no clip is just its beats."""
    if not b or not b.get("transcript"):
        return []
    lines = b["transcript"]
    beats = b.get("beats") or []
    clips = {c["n"]: c for c in b.get("clips") or []}
    out: list[dict[str, Any]] = []
    used = 0

    def take(end: float) -> None:
        nonlocal used
        words: list[str] = []
        while used < len(lines) and lines[used]["start"] < end:
            n = lines[used].get("clip")
            if n in clips:
                if words:
                    out.append({"kind": "beat", "text": " ".join(words)})
                    words = []
                if not (out and out[-1].get("n") == n):
                    c = clips[n]
                    out.append({"kind": "clip", "n": n, "who": c["who"], "said": c["said"], "seconds": round(c["end"] - c["start"], 2)})
            else:
                words.append(lines[used]["text"])
            used += 1
        if words:
            out.append({"kind": "beat", "text": " ".join(words)})

    for i, beat in enumerate(beats):
        take(beat["end"] if i < len(beats) - 1 else float("inf"))
    take(float("inf"))  # no beats, or speech after the last one
    return out


def clip_line(part: dict[str, Any]) -> str:
    """A played clip as one line of text, for the source view."""
    return f"▶ Clip{' (' + part['who'] + ')' if part.get('who') else ''}: “{part['said']}”"


def source_view(b: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """What the script editor shows as the source: the hook, then the spoken words of each later beat. A played
    clip is a line of its own, marked as one."""
    if not b or not b.get("transcript"):
        return None
    groups = [p["text"] if p["kind"] == "beat" else clip_line(p) for p in parts(b)]
    hook = groups[0] if groups else b.get("hook", "")
    return {"hook": hook, "beats": groups[1:]}


def of_idea(text: str, said: Optional[list[str]] = None) -> dict[str, Any]:
    """The breakdown of a job made from an idea instead of a source Short (owner, 2026-12-08): nothing was said and
    nothing was shown, so there is no transcript, and the idea stands where a reaction's news stands. The Script
    stage then presents it from researched facts (`style` "present", see rewrite.plan). `said` is what the video an
    idea was taken from states as fact (ideas.py): given to the writer beside the research, as facts, never as lines."""
    return {"duration_seconds": 0.0, "hook": "", "transcript": [], "beats": [], "on_screen": [], "creator_tics": [], "clips": [],
            "style": "present", "kind": "idea", "news": text, "idea": text, "said": [s for s in said or [] if isinstance(s, str) and s.strip()],
            "real_seconds": None, "model": ""}


Runner = Callable[[str, str], dict[str, Any]]


def run(video_id: str, model: str) -> dict[str, Any]:
    """One attempt: {"breakdown", "problems", "notes", "real_seconds", "cost", "tokens_in", "tokens_out", "model"}.
    `notes` says, in plain words, when the reply's times had to be read as minutes and seconds."""
    openrouter.key()  # fail before any lookups when there is no key
    if tiktok.is_id(video_id):  # not on YouTube: the model is handed the file itself, fetched and made small here
        with tempfile.TemporaryDirectory(prefix="shorts-tiktok-") as tmp:
            try:
                url, real = tiktok.for_model(video_id, Path(tmp))
            except tiktok.TikTokError as e:
                raise BreakdownError(str(e), retry=e.retry) from None
        return _watch(video_id, model, real, url)
    real = video_seconds(video_id)
    if real is None:  # the page did not give a length: has the Short gone?
        gone = unavailable(video_id)
        if gone:
            raise BreakdownError(f"This Short can no longer be watched on YouTube ({gone.rstrip('.')}), so it cannot be broken down. Remove the job.", retry=False)
    return _watch(video_id, model, real, None)


def _watch(video_id: str, model: str, real: Optional[float], url: Optional[str]) -> dict[str, Any]:
    """The paid part of `run`. `url` None = the model watches the Short on YouTube."""
    reply = ask_model(model, video_id, url) if url else ask_model(model, video_id)
    base = {"real_seconds": real, "model": model, "cost": reply["cost"], "tokens_in": reply["tokens_in"], "tokens_out": reply["tokens_out"]}
    try:
        b, notes = read(reply["text"], real)
    except BreakdownError as e:
        return {"breakdown": None, "problems": [str(e)], "notes": [], **base}
    bad = problems(b, real)
    if not bad:  # whose voice each line is: asked only of a breakdown that will be kept
        notes = notes + find_clips(b, CLIP_MODEL, video_id, base, url)
    return {"breakdown": b, "problems": bad, "notes": notes, **base}


def find_clips(b: dict[str, Any], model: str, video_id: str, base: dict[str, Any], url: Optional[str] = None) -> list[str]:
    """Ask which lines are a played clip and mark them on `b` (two goes). The cost is added to `base`. This never
    fails a breakdown: when the answer cannot be had, every line stays the narrator's and the note says so."""
    why = ""
    for _attempt in (1, 2):
        try:
            reply = ask_clips(model, video_id, b["transcript"], url) if url else ask_clips(model, video_id, b["transcript"])
        except BreakdownError as e:
            why = str(e)
            if not e.retry:
                break
            continue
        base["cost"] += reply["cost"]
        base["tokens_in"] += reply["tokens_in"]
        base["tokens_out"] += reply["tokens_out"]
        try:
            notes = mark_clips(b, reply["text"])
        except BreakdownError as e:
            why = str(e)
            continue
        if b.get("style") == "present":
            return notes
        for c in b.get("clips") or []:
            notes.append(f"A played clip was found at {c['start']:g} to {c['end']:g} s ({c['who'] or 'speaker not named'}): it keeps its own sound and is not rewritten.")
        return notes
    return [f"Could not check this Short for played clips, so every line is treated as the creator's. {why}"]
