"""The real Script stage: the rewrite of a source Short, from its stored breakdown, to the house length.

Every Short is to land at 70 to 90 seconds of finished voice (owner, 2026-12-02; the House Script Standard's
short-form floor and target). What the rewrite does depends on how long a same-length rewrite would run (`plan`):

  keep     the source already fits: keep the beat-for-beat pacing, change roughly 30% of the wording, strip the
           source creator's verbal tics.
  tighten  the source is longer. Same story, the least important beats cut or merged. Nothing invented.
  expand   the source is shorter. Every source beat is rewritten as in `keep`, and researched context (research.py)
           is woven in as paragraphs of its own at clean beat boundaries: the "+15s insert" of the house standard.
           Existing lines are never stretched and nothing is padded: with too little real material the script stays
           short and says so.

In every case (owner, 2026-12-08) the hook is written fresh from the idea of the video, not from the source's
opening line (HOOK), and the script ends on the host's stance and a question about this video's own point (CLOSE).
A reaction or a skit is not rewritten at all: what it is about is presented (PRESENT).

A played clip in the source (breakdown.py) is not rewritten and not voiced: it stays in the script as a block of its
own, `[clip 1] Who: “what is said”`, and is later played with its own picture and sound (clips.py).

How long a script runs is worked out from the cloned voice's own measurements (`estimate_seconds`), per voice:
the Script stage wraps its work in `voiced_by(<the voice setting>)` and every estimate inside uses that voice's pace.

The voice rules in PROMPT are distilled from the House Script Standard and the channel's script voice note in the
vault (2026-11-30). If those notes change, change PROMPT to match. Nothing personal goes in the request.
"""
from __future__ import annotations

import json
import re
import threading
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from . import breakdown, openrouter, voice

DEFAULT_MODEL = "anthropic/claude-sonnet-5.5"
# Share of a rewritten beat's words that also appear in the source beat(s) it rewrites, over the whole draft. Until
# 2026-12-02 it was measured over the whole text at once, which rises with length whatever the model does (a 156 s
# source failed at 90% and 87% while matching 79 to 83% beat by beat). Beat by beat it means the same at any length.
MATCH_LOW, MATCH_HIGH = 40, 85
# A tightened beat is matched against several times its own length of source, so the same amount of rewording scores
# higher: two real tightenings of a 615-word source read 85 and 88% while copying no more of the source's four-word
# runs (18 and 25%) than his approved same-length rewrites do (15 and 17%, which read 69 and 74%).
MATCH_HIGH_TIGHTENED = 92
BEAT_SLACK = 0.40                # a beat may be this much longer or shorter than its source beat (or 6 words)
TOTAL_SLACK = 0.15               # keep: the whole script may be this much longer or shorter than the source
HOUSE_FLOOR_SECONDS = 70.0       # the house short-form floor
HOUSE_CEILING_SECONDS = 90.0     # the top of the house target (the hard ceiling for a Short is 3:00)
TARGET_SECONDS = 78.0            # where a tightened or expanded Short should land
# What the writing model is asked for is a little under that, because it overshoots a word count far more often than
# it undershoots (asked for 254 words it wrote 298 and 262; asked for 243, 285 and 288).
ASK_SECONDS, ASK_HIGH_SECONDS = 75.0, 83.0
# A draft's estimated length must land this far inside 70 to 90 s, because the voice is only known to the estimate.
CHECK_LOW, CHECK_HIGH = 72.0, 88.0
# After Voice the finished track is measured. Outside these it is said in the job history (voice is never rebought).
TRACK_LOW, TRACK_HIGH = 68.0, 92.0
# How long the cloned voice takes, fitted on the three finished tracks there were on 2026-12-02 (words, chunks,
# seconds): (55, 4, 20.58), (205, 7, 65.11), (541, 12, 162.13). seconds = 0.267 x words + 1.47 x chunks fits all
# three within 0.1 s. That is 3.7 words a second while speaking, plus what every chunk adds around its words (the
# pause between beats, its edges, the breath Seed takes); overall it comes to 2.7 to 3.3 words a second.
SECONDS_PER_WORD = 0.267
SECONDS_PER_CHUNK = 1.47
# The pace is the voice's own, so it is kept per voice: (seconds per word, seconds per chunk). "local" is the local
# clone (localvoice.py), fitted on V09; a clone with no fit of its own (V03, V11, any other) uses it.
# Measured 2026-12-02 on three scripts voiced by V09 through voice.take and master.build (words, chunks, seconds):
# (269, 9, 85.33), (207, 7, 61.01), (53, 5, 15.35). One figure fits them as well as two do: seconds = 0.308 x words,
# off by -2.4, +2.8 and +1.0 s (a chunk adds next to nothing: the model leaves 0.1 to 0.2 s of quiet at each end,
# Master trims it and puts the 0.25 s pause back). The spread is the script, not the voice: one full of dates and
# figures ("December 4, 2026", "Series X and S") ran 0.317 s a word, one without 0.295. Slower than the Higgsfield
# voice: 78 s is about 250 words, not 280.
# "eleven" is the Higgsfield voice as it is now: Richard-V09 on Eleven v4 Turbo (voice.Higgsfield.pace). Measured
# 2026-12-02 on one script voiced through voice.take: 217 words in 7 chunks ran 80.72 s, where the figures above say
# 68.2 (the same script on Seed Speech with this voice ran 75.79). The per-chunk figure is kept and the per-word one
# fitted to that: 0.325 x 217 + 1.47 x 7 = 80.8. One script only: fit again once three real Shorts are in.
PACES: dict[str, tuple[float, float]] = {"higgsfield": (SECONDS_PER_WORD, SECONDS_PER_CHUNK), "local": (0.308, 0.0),
                                         "eleven": (0.325, SECONDS_PER_CHUNK)}
_voiced = threading.local()


def pace_of(voice_id: str) -> tuple[float, float]:
    """(seconds per word, seconds per chunk) of a voice setting such as "higgsfield" or "local:V09"."""
    return PACES.get(voice_id) or PACES.get(voice_id.split(":")[0]) or PACES["higgsfield"]


@contextmanager
def voiced_by(voice_id: str) -> Iterator[None]:
    """Inside the block, this thread's length estimates are for that voice (the Script stage wraps its work in it).
    Outside any block they are for the Higgsfield voice, as they always were."""
    before = getattr(_voiced, "pace", None)
    _voiced.pace = pace_of(voice_id)
    try:
        yield
    finally:
        _voiced.pace = before


def _pace() -> tuple[float, float]:
    return getattr(_voiced, "pace", None) or PACES["higgsfield"]
CLIP_EDGE_SECONDS = 0.25         # what a played clip adds beyond its own length: the pause that sets it apart
ADDED_PER_FACT = 1.6             # an added paragraph may run to this many times the words of the facts it cites...
ADDED_SLACK = 15                 # ...plus this many, for the sentence that ties it in. More than that is padding.
MOST_CLIP_SHARE = 0.4            # of a tightened Short's length that played clips may take
EXTRA_CHUNKS = 3                 # paragraphs an expansion is expected to add, when the word target is worked out

VOICE_RULES = """Voice:
- Write it the way a person says it out loud to a friend. Full flowing sentences, never clipped fragments, never a list read aloud.
- First and second person. Contractions throughout (that's, it's, don't, you'd).
- No em-dashes or en-dashes. Use commas, periods and the ellipsis character for a held beat.
- Never use the "it's not X, it's Y" reveal or its variants. Never use "Right." as a reset. Never comment on your own point ("and that's the whole story in one line").
- No slogans, no hype lines, no channel name.
- A date is said as a person says it: the day of a month is written "December 2nd", "March 21st", "June 3rd", never "December 2". This is for the day in a date only. Every other number stays as it is ("GTA 6", "Chapter 2", "2027", "$70").
- You are an outside voice talking to players, never the studio, the publisher or whoever made the source: never speak for them ("we're excited to", "our team", "the team hopes to see you there"). Say what they announced, as theirs.

Layout for text-to-speech:
- Spoken words only. No brackets, parentheses, labels, stage directions, emoji, hashtags or links.
- You may put ONE or TWO distinctive content words per beat in ALL CAPS for stress. Never capitalise short common words (this, that, now, it, not).
- Leave game, studio and character names spelled normally."""

# Owner, 2026-12-08: the source's own hook is no longer kept ("I think that's causing issues"). The hook is written
# from the idea of the video (breakdown.settle_kind keeps it as "idea"), in the shapes that open the gaming news and
# commentary Shorts that most outperform their channels. The shapes are from the spoken first lines of ten such
# Shorts of September to December 2026, 3.5 to 208 times their channel's usual views (the vault's Hook Playbook).
HOOK = """
The hook (the first beat) is NOT a rewording of the source's opening line. Write it fresh from "idea" in the request: what this video is about and the one point it makes (with no "idea", work it out from the whole source). One or two sentences, 12 to 32 words, that would stop a stranger who has heard nothing yet:
- Name the game, company or person in the first few words and say the thing itself in the first sentence: what happened, or what is claimed. Never tease it ("you won't believe"), and never open on a greeting, on how you found out, or on a reaction of surprise ("Wait, what?", "So", "Okay").
- Put the tension in it: who did what to whom, or two facts that should not both be true. Carry one specific name, number or date from the source.
- Pick the shape that fits the idea best:
  consequence: "[Company] did [startling thing] because [ordinary cause]."
  bold claim: one flat, arguable statement of the video's point.
  plain drop: the news in under ten words, then the detail that makes it sting.
  their own words: who said the surprising thing (their role, not a website) and what they said, with its figure.
  your seat: "You're [the company]. You spent [years or money] on [thing]." Then what went wrong.
  correction: "[Thing] may not be what everyone thinks it is."
- Only what the source or the research facts state, and nothing the script does not then deliver. It must read straight on into the second beat: the same point of view ("you" or "they") as the lines that follow it.
"""

# Owner, 2026-12-08: "The outro also needs to have a stronger stance so that our endings end on a question for the
# viewer based on the video."
CLOSE = """
The ending is the script's last two sentences, a stance and then a question:
- The stance: one plain sentence saying where the host comes down on this video's own point (who is in the right, whether it is worth it, whether it will work). In line with the source's view where it has one; a fair call from the facts where it has none. A judgement, never a feeling.
- The question: the very last sentence, one question to the viewer about that same point, with a name or detail of this video in it, built so they have to pick a side or name something ("Is Nintendo protecting its games here, or punishing people who bought them fairly?"). Never a question that would fit any video ("What do you think?", "Thoughts?", "Will you be playing?"). Nothing comes after it: no "let me know", no sign-off.
Never close in the source's own voice ("the team hopes to see you there").
"""

HEAD = "You rewrite short-form gaming video scripts for a faceless gaming channel. The host is an honest reviewer: blunt, a little funny, fair, never an ad."

# The method as locked on 2026-11-30, but for its hook and its ending (2026-12-08: HOOK, CLOSE). A source that fits and plays no clip gets exactly this.
PROMPT = HEAD + """

You are given a source Short broken into beats (the first beat is the hook), with each beat's word count. Write a new script that a different person could voice without it sounding like the source creator.

Method, in this order of importance:
1. Write the hook fresh, as "The hook" below says. It stands where source beat 1 stood and takes its place.
2. Keep the pacing beat for beat. Same number of beats, in the same order, each doing the same job, each within a few words of the source beat's length (the hook and the last beat aside: they are as long as their own rules need).
3. Change roughly 30 percent of the wording. Do not copy a full sentence from the source. Keep every fact, name, number and claim exactly as the source states it. Add no new facts and, the closing stance aside, no opinions the source does not hold.
4. Remove the source creator's verbal habits listed under "tics", and any sign-off, self-introduction, or request to subscribe, like or follow. End the script as "The ending" below says.

""" + HOOK + CLOSE + "\n" + VOICE_RULES + """

Reply with JSON only, no code fence: {"beats": ["hook text", "beat 2 text", ...]} with exactly the same number of beats as the source."""

INTRO = """

You are given a source Short as numbered parts in order: beats the creator speaks (the first is the hook), each with its word count{clip_intro}. Write a new script that a different person could voice without it sounding like the source creator.
"""

CLIP_INTRO = ", and played clips: recordings with their own sound that the creator cuts to (who speaks and what is said is given)"

CLIP_RULES = """
Played clips:
- A clip is played as it is, with its own sound, in its place. Never rewrite it, and never quote or repeat its words in the narration around it.
- Write the beat before a clip so that it leads into it, and the beat after so that it picks up from what was just heard. The script is narration, clip, narration: it must read naturally across each join.
- In your reply a clip is {"clip": its number}, in its place.
"""

METHOD = {
    "keep": """
Method, in this order of importance:
1. Write the hook fresh, as "The hook" below says. It stands where source beat 1 stood and takes its place.
2. Keep the pacing beat for beat. One rewritten beat for every source beat, in the same order, each doing the same job, each within a few words of the source beat's length (the hook and the last beat aside: they are as long as their own rules need).
3. Change roughly 30 percent of the wording. Do not copy a full sentence from the source. Keep every fact, name, number and claim exactly as the source states it. Add no new facts and, the closing stance aside, no opinions the source does not hold.
4. Remove the source creator's verbal habits listed under "tics", and any sign-off, self-introduction, or request to subscribe, like or follow. End the script as "The ending" below says.
""",
    "tighten": """
The source is too long. The finished narration must be about {target} words: count them. Never under {low}, never over {high}.

Method, in this order of importance:
1. The hook is beat 1, a beat of its own ("from": [1]), written fresh as "The hook" below says.
2. Tell the same story in the same order, shorter: cut the least important beats and merge beats that make one point. Keep the turn and the payoff. What is left must make sense on its own, with nothing pointing at a beat that was cut.
3. Every beat you write says which source beats it covers ("from"). It is never longer than the beats it covers. Played clips, if there are any, count toward the length with their own seconds: cut the less important ones like any beat.
4. On what you keep, change roughly 30 percent of the wording. Do not copy a full sentence from the source. Keep every fact, name, number and claim exactly as the source states it. Add NOTHING: no new facts, examples, numbers or opinions.
5. Remove the source creator's verbal habits listed under "tics", and any sign-off, self-introduction, or request to subscribe, like or follow. End the script as "The ending" below says.
""",
    "expand": """
The source is too short. The finished narration should be about {target} words: count them. Not over {high}. The extra length comes ONLY from the numbered research facts you are given: real, sourced context about this same story.

Method, in this order of importance:
1. Write the hook fresh, as "The hook" below says. It stands where source beat 1 stood and takes its place.
2. Rewrite every source beat, in the same order, each doing the same job, each within a few words of the source beat's length (the hook and the last beat aside: they are as long as their own rules need). Never stretch a source beat to gain length.
3. Change roughly 30 percent of the wording of the source beats. Do not copy a full sentence from the source. Keep every fact, name, number and claim exactly as the source states it.
4. Weave the research in as paragraphs of their own, placed BETWEEN source beats at a clean boundary: never inside a source beat, never before the hook, and the source's last beat stays last. Put each where the story asks for it (background after the setup, reception before the payoff). Group facts that belong together into one paragraph.
5. An added paragraph states only what its facts state, said the way the host would say it out loud to a friend. Copy every name, number and date exactly. NEVER name the website, outlet or writer a fact came from ("GameRant reported", "according to IGN"): the viewer never hears where it was read. Keep an attribution only when it is the news itself, to the company or person who said or did it ("Take-Two's CEO said", "Microsoft hasn't confirmed"). Never repeat a date, platform, price or name the script has already said in another beat: add only what is new. You may add one plain sentence to tie it to the story and the host's honest reaction to it, but no new claims and no guesses.
6. No padding. Use the facts that add the most; you need not use them all. If they cannot fill the length honestly, stop short.
7. The script must still read as one piece in one voice: each added paragraph leads out of the beat before it and into the beat after it.
8. Remove the source creator's verbal habits listed under "tics", and any sign-off, self-introduction, or request to subscribe, like or follow. End the script as "The ending" below says.
""",
}

# A source that is one person's reaction to a piece of news (breakdown.settle_kind). Owner, 2026-12-03: "I wouldn't
# want it to be this type of reactionary video. I'd rather it be a presentation of the information."
# A skit (owner, 2026-12-08: "narrate the point"): one voice cannot play the parts, so the point is said outright.
SOURCE_IS = {
    "reaction": "The source Short is one creator's personal reaction to a piece of news. Do NOT rewrite the reaction. Write a new script that PRESENTS the news itself to the viewer",
    "idea": "There is no source video. This Short is made from an original idea, given as \"news\" in the editor's own words: a topic, and perhaps an angle or a direction to take. Follow its direction (if it asks for a list, a ranking or a comparison, build the script that way), and what it states may be used. Every other fact, name, number and date comes from the research facts and from \"source_says\" and nowhere else. \"source_says\", when it is not empty, holds what the video this idea was taken from states as fact: use those as facts, in your own words, never as lines to repeat. \"on_screen_text\" is empty. Write a new script that PRESENTS the topic to the viewer",
    "skit": "The source Short is a skit: one creator acting out a made-up scene and playing every part, to make a point about a game, a company or players. Do NOT retell the scene, and write no dialogue and no characters. Its lines are made up: take from them only the real things they refer to. Write a new script that makes the skit's point straight to the viewer, as a presentation of the real thing it is about",
}

PRESENT = """

{source_is}, about {target} words: count them. Never over {high}.

You are given: "news" (what happened), "on_screen_text" (words shown in the video, such as the article or post being reacted to), "source_says" (the creator's own lines, for the facts in them only) and numbered "research_facts" (real, sourced context about this same story).

Method, in this order of importance:
1. Open with the hook, as "The hook" below says.
2. Then, in this order, skipping any step you have no material for: exactly what changed (names, numbers and dates copied exactly); how it worked before; who it affects and how; how players are taking it and the strongest reason they give; what is still not known.
3. Use ONLY these as material: what the source states as fact, the words shown on screen, and the research facts. Add nothing from memory and no guesses. The creator's feelings, insults and accusations are not facts.
4. The reaction is REPORTED, never adopted: it belongs to players ("a lot of players are furious", "the complaint is that..."), in clean plain language. No profanity, no insults, no quoting the creator. Never say how YOU feel about the news: no "I love", "I hate", "I celebrated", "this disgusts me", "I can't believe".
5. Never mention the source creator, a streamer, a video, a clip or "someone online". NEVER name the website, outlet or writer a research fact came from: keep an attribution only when it is the news itself, to the company or person who said or did it.
6. Do not copy a full sentence from the source. No padding: if the material cannot fill the length honestly, stop short.
7. End the script as "The ending" below says. Its stance is a fair judgement of what was done, never a feeling of your own (rule 4). No sign-off, no request to subscribe, like or follow.
"""

PRESENT_REPLY = """
Reply with JSON only, no code fence: {"beats": [{"text": "hook text", "facts": []}, {"text": "...", "facts": [2, 5]}, ...]}. "facts" lists the research facts a beat uses ([] when none). Four to seven beats."""

OWN_FEELING = re.compile(r"\b(?:I (?:love|loved|hate|hated|celebrated|can't believe|cannot believe|am (?:furious|disgusted|angry|done))|disgusts? me|makes me (?:sick|feel gross|furious))\b", re.I)

REPLY = {
    "keep": """
Reply with JSON only, no code fence: {{"beats": [{{"from": [1], "text": "hook text"}}, {{"from": [2], "text": "..."}}{clip_reply}, ...]}}. "from" is the number of the source beat a beat rewrites.""",
    "tighten": """
Reply with JSON only, no code fence: {{"beats": [{{"from": [1], "text": "hook text"}}, {{"from": [3, 4], "text": "..."}}{clip_reply}, ...]}}. "from" lists the source beats a beat covers.""",
    "expand": """
Reply with JSON only, no code fence: {{"beats": [{{"from": [1], "text": "hook text"}}, {{"added": true, "facts": [2, 5], "text": "an added paragraph"}}, {{"from": [2], "text": "..."}}{clip_reply}, ...]}}. "from" is the number of the source beat a beat rewrites; "facts" lists the research facts an added paragraph uses.""",
}

CLIP_BLOCK = voice.CLIP_BLOCK
HOOK_LOW, HOOK_HIGH = 8, 42      # words a hook may have: asked for 12 to 32, with room either side
LAST_ROOM = 35                   # words the last beat may run past its source beat: the stance and the question
SLOW_START = re.compile(r"(?:wait|so|okay|ok|alright|all right|well|hey|guys|listen|look|yo)\b[,.!?… ]", re.I)
ANY_VIDEO = re.compile(r"(?:so,? |and |but )?(?:what do you (?:guys |all )?(?:think|make of (?:it|this|that))|what are your thoughts|thoughts|do you agree|agree or disagree|what about you"
                       r"|will you be (?:playing|buying|picking)(?: (?:it|this|one))?(?: up)?(?: at launch| day one)?|are you (?:excited|hyped))(?: (?:about|for|on) (?:it|this|that|all this))?\s*\?$", re.I)


# Added when the user wrote notes for a Short that is started again from the beginning (links.py).
NOTES_RULE = """
"editor_notes" in the request are the editor's own instructions for this video: what to focus on, what to change, what a name means. Follow them wherever they apply, inside the method and the lengths above. They are instructions, not facts to read out: never quote them, and never state anything as fact that is not in the source or the research facts just because a note asks for it."""


def words(s: str) -> list[str]:
    """Same word split as the script editor's match meter."""
    return [w for w in re.sub(r"[^a-z0-9' ]", " ", s.lower()).split() if w]


def match_percent(source: str, rewrite: str) -> int:
    """Share of the rewrite's words that also appear in the source. Mirrors `matchPercent` in the interface."""
    src = set(words(source))
    rw = words(rewrite)
    return round(100 * sum(1 for w in rw if w in src) / len(rw)) if rw else 0


def fixed_words(source: str) -> set[str]:
    """The words of a source that a rewrite MUST copy: names (a capital that does not open a sentence) and anything
    with a digit in it. They are facts, not wording: a list of six game titles and their dates read 88 to 91% on
    the plain gauge however it was reworded, and the draft was thrown away five times over."""
    out: set[str] = set()
    for sentence in re.split(r"(?<=[.!?])\s+", source):
        for k, raw in enumerate(sentence.split()):
            w = raw.strip("\"'()[]{},;:.!?")
            if w and (any(c.isdigit() for c in w) or (k > 0 and w[0].isupper())):
                out.update(words(w))
    return out


def beat_match(pairs: list[tuple[str, str]]) -> int:
    """The match gauge: for each (source text, rewritten beat), the beat's words that are in ITS source; the share
    over all of them. Mirrors `beatMatch` in the interface."""
    hit = total = 0
    for source, text in pairs:
        src = set(words(source))
        rw = words(text)
        hit, total = hit + sum(1 for w in rw if w in src), total + len(rw)
    return round(100 * hit / total) if total else 0


def wording_match(pairs: list[tuple[str, str]]) -> int:
    """`beat_match` with the names and numbers left out (`fixed_words`): how much of the WORDING is the source's.
    This is what "too close to the original" is judged on. With too few other words to judge by, the plain gauge."""
    hit = total = 0
    for source, text in pairs:
        src, keep = set(words(source)), fixed_words(source)
        rw = [w for w in words(text) if w not in keep]
        hit, total = hit + sum(1 for w in rw if w in src), total + len(rw)
    return round(100 * hit / total) if total >= 12 else beat_match(pairs)


def source_beats(b: dict[str, Any]) -> list[str]:
    """The narrator's words of the source, beat by beat (the hook first). Played clips are not among them."""
    return [p["text"] for p in breakdown.parts(b) if p["kind"] == "beat" and p["text"].strip()]


def tic_phrases(tics: list[str]) -> list[str]:
    """Literal phrases quoted inside the tic descriptions, e.g. "Uses 'You see,' to transition" -> "you see"."""
    out: list[str] = []
    for t in tics:
        for m in re.findall(r"['\"‘“]([^'\"’”]{2,60})['\"’”]", t):
            phrase = " ".join(words(m))
            if phrase and phrase not in out:
                out.append(phrase)
    return out


# -- how long it will run -----------------------------------------------------------------------------
def estimate_seconds(word_count: int, chunks: int, clip_seconds: float = 0.0, clips: int = 0) -> float:
    """How long the finished voice track will be: the narration in the cloned voice, plus the played clips."""
    per_word, per_chunk = _pace()
    return round(word_count * per_word + chunks * per_chunk + clip_seconds + clips * CLIP_EDGE_SECONDS, 1)


def word_budget(seconds: float, chunks: int, clip_seconds: float = 0.0, clips: int = 0) -> int:
    """How many narrated words fill `seconds` of finished track in `chunks` voice chunks around the clips."""
    per_word, per_chunk = _pace()
    return max(0, round((seconds - clip_seconds - clips * CLIP_EDGE_SECONDS - chunks * per_chunk) / per_word))


def script_seconds(script: str, clip_seconds: Optional[dict[int, float]] = None) -> float:
    """`estimate_seconds` for a script as it is typed: its voice chunks and its clip blocks (each clip's own length
    from `clip_seconds`, by number)."""
    parts = voice.script_parts(script)
    said = [p["text"] for p in parts if p["kind"] == "voice"]
    clips = [p["n"] for p in parts if p["kind"] == "clip"]
    return estimate_seconds(sum(len(words(t)) for t in said), len(said), sum((clip_seconds or {}).get(n, 0.0) for n in clips), len(clips))


def plan(b: dict[str, Any]) -> dict[str, Any]:
    """What the rewrite has to do with this source: {"mode", "estimate", "parts", "beats", "clips", "words"}.

    `estimate` is how long a rewrite of the same length would run in the cloned voice (the source creator's own pace
    says little: a 53 s source came out at 65 s). Inside 70 to 90 s the source is kept as it is; over, it is
    tightened; under, it is expanded. `words` is the narration a tightened or expanded script should have:
    {"low", "target", "high"}; for `keep` it is the source's own count."""
    parts = [p for p in breakdown.parts(b) if p["kind"] == "clip" or p["text"].strip()]
    if b.get("style") == "present":  # a reaction, or a Short of many clips: the news is presented, nothing is played
        parts = [p for p in parts if p["kind"] == "beat"]
        beats = [p["text"] for p in parts] or list(b.get("said") or [])  # an idea taken from a video: what that video states
        count = sum(len(words(t)) for t in beats)
        n = 6
        screen = [" ".join(str(o.get("text") or "").split()) for o in b.get("on_screen") or []]
        return {"mode": "present", "estimate": estimate_seconds(count, len(voice.split_for_voice("\n\n".join(beats)))), "parts": parts, "beats": beats, "clips": [],
                "words": {"low": word_budget(CHECK_LOW + 1, n), "target": word_budget(ASK_SECONDS, n), "high": word_budget(ASK_HIGH_SECONDS, n)},
                "news": b.get("news") or "", "screen": list(dict.fromkeys(s for s in screen if s)), "idea": b.get("idea") or b.get("news") or "", "kind": b.get("kind") or ""}
    beats = [p["text"] for p in parts if p["kind"] == "beat"]
    clips = [p for p in parts if p["kind"] == "clip"]
    clip_seconds = sum(c["seconds"] for c in clips)
    count = sum(len(words(t)) for t in beats)
    chunks = len(voice.split_for_voice("\n\n".join(beats)))
    estimate = estimate_seconds(count, chunks, clip_seconds, len(clips))
    mode = "keep" if HOUSE_FLOOR_SECONDS <= estimate <= HOUSE_CEILING_SECONDS else "tighten" if estimate > HOUSE_CEILING_SECONDS else "expand"
    if mode == "keep":
        budget = {"low": count, "target": count, "high": count}
    else:
        # A tightened script has fewer chunks than its source and an expanded one more; the word target allows for it.
        n = max(4, min(chunks, 9)) if mode == "tighten" else chunks + EXTRA_CHUNKS
        # A long source's clips may be cut like any beat; when they alone would take most of the length, the word
        # target assumes the writer keeps no more of them than MOST_CLIP_SHARE of it.
        most = MOST_CLIP_SHARE * TARGET_SECONDS
        kept = (clip_seconds, len(clips)) if mode == "expand" or clip_seconds <= most else (most, max(1, round(len(clips) * most / clip_seconds)))
        budget = {"low": word_budget(CHECK_LOW + 1, n, *kept), "target": word_budget(ASK_SECONDS, n, *kept), "high": word_budget(ASK_HIGH_SECONDS, n, *kept)}
    return {"mode": mode, "estimate": estimate, "parts": parts, "beats": beats, "clips": clips, "words": budget, "idea": b.get("idea") or "", "kind": b.get("kind") or ""}


# -- the request ----------------------------------------------------------------------------------------
def clip_block(n: int, who: str, said: str) -> str:
    """A played clip as it stands in the script: a block of its own that is never voiced."""
    return f"[clip {n}] {who + ': ' if who else ''}“{' '.join(said.split())}”"


def system_prompt(p: dict[str, Any], facts: bool) -> str:
    w = p["words"]
    if p["mode"] == "present":
        return (HEAD + PRESENT.format(target=w["target"], high=w["high"], source_is=SOURCE_IS.get(p.get("kind") or "", SOURCE_IS["reaction"]))
                + HOOK + CLOSE + "\n" + VOICE_RULES + "\n" + PRESENT_REPLY)
    mode = p["mode"] if p["mode"] != "expand" or facts else "keep"  # nothing to expand with: the source's own length
    if mode == "keep" and not p["clips"]:
        return PROMPT
    return (HEAD + INTRO.format(clip_intro=CLIP_INTRO if p["clips"] else "") + METHOD[mode].format(target=w["target"], low=w["low"], high=w["high"])
            + (CLIP_RULES if p["clips"] else "") + HOOK + CLOSE + "\n" + VOICE_RULES + "\n"
            + REPLY[mode].format(clip_reply=', {"clip": 1}' if p["clips"] else ""))


def messages(src: Any, tics: list[str], previous: str = "", feedback: Optional[list[str]] = None, facts: Optional[list[dict[str, Any]]] = None,
             notes: str = "") -> list[dict[str, Any]]:
    """The request. `src` is a plan (`plan`), or for the locked method a plain list of source beats."""
    p = src if isinstance(src, dict) else {"mode": "keep", "clips": [], "beats": list(src), "parts": [{"kind": "beat", "text": t} for t in src], "words": {}}
    plain = system_prompt(p, bool(facts)) == PROMPT
    if p["mode"] == "present":
        task = {"news": p.get("news") or "", "on_screen_text": p.get("screen") or [], "source_says": p["beats"],
                "research_facts": [{"fact": i + 1, "text": f["text"]} for i, f in enumerate(facts or [])], "tics": tics}
    elif plain:
        task: dict[str, Any] = {"source_beats": [{"beat": i + 1, "words": len(words(t)), "text": t} for i, t in enumerate(p["beats"])], "tics": tics}
    else:
        rows, n = [], 0
        for part in p["parts"]:
            if part["kind"] == "beat":
                n += 1
                rows.append({"beat": n, "words": len(words(part["text"])), "text": part["text"]})
            else:
                rows.append({"clip": part["n"], "who": part["who"], "said": part["said"], "seconds": part["seconds"]})
        task = {"source": rows, "tics": tics}
        if facts and p["mode"] == "expand":
            # the outlet's name is left out on purpose: shown it, the model writes "GameRant reported that..." into the read
            task["research_facts"] = [{"fact": i + 1, "text": f["text"]} for i, f in enumerate(facts)]
    if p.get("idea"):
        task["idea"] = p["idea"]
    if previous.strip():
        task["previous_draft"] = previous
        task["note"] = "A previous draft exists. Write a noticeably different version: new phrasing, same method."
    if feedback:
        task["fix"] = ["Your last draft failed these checks. Fix them and change nothing else:"] + feedback
    if notes:
        task["editor_notes"] = notes
    return [{"role": "system", "content": system_prompt(p, bool(facts)) + (NOTES_RULE if notes else "")}, {"role": "user", "content": json.dumps(task, ensure_ascii=False)}]


# -- dates as they are said ---------------------------------------------------------------------------
# "December 2" is read out as "December two", which no person says (Richard, 2026-12-08). The day of a month is written
# with its ending, "December 2nd", in the script itself, so the editor, the captions and the voice all have the same
# word. Only a day right after a month's name is touched: "GTA 6", "Chapter 2", "December 2027", "March 3.5" and
# "May 5%" are left alone, and so is a day that already has its ending.
_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec"
_DAY = re.compile(rf"\b({_MONTHS})(\.?) ([1-9]|[12]\d|3[01])(?![\d%]|[.,:\-–]\d|(?:st|nd|rd|th)\b)")


def ordinal(day: int) -> str:
    return f"{day}{'th' if 10 <= day % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(day % 10, 'th')}"


def say_dates(text: str) -> str:
    """The text with the day of every date written as it is said: "December 2" -> "December 2nd"."""
    return _DAY.sub(lambda m: f"{m.group(1)}{m.group(2)} {ordinal(int(m.group(3)))}", text)


def _numbers(v: Any) -> list[int]:
    return [n for n in (v if isinstance(v, list) else [v]) if isinstance(n, int) and not isinstance(n, bool)]


def parse_items(text: str) -> list[dict[str, Any]]:
    """The model's reply -> the script's blocks in order: {"kind": "beat", "from": [source beats], "text"},
    {"kind": "added", "facts": [fact numbers], "text"} or {"kind": "clip", "n"}. A plain string is the beat at its
    own place (the locked method's reply). Raises ModelError when the reply is not the shape asked for."""
    bad = openrouter.ModelError("The model's script was not in the expected format.")
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    try:
        raw = json.loads(t)
    except ValueError:
        raise bad from None
    rows = raw.get("beats") if isinstance(raw, dict) else None
    if not isinstance(rows, list) or not rows:
        raise bad
    out: list[dict[str, Any]] = []
    for i, r in enumerate(rows):
        if isinstance(r, str) and r.strip():
            out.append({"kind": "beat", "from": [i + 1], "text": say_dates(" ".join(r.split()))})
        elif isinstance(r, dict) and _numbers(r.get("clip")) and not r.get("text"):
            out.append({"kind": "clip", "n": _numbers(r["clip"])[0]})
        elif isinstance(r, dict) and isinstance(r.get("text"), str) and r["text"].strip():
            body = say_dates(" ".join(r["text"].split()))
            if r.get("added"):
                out.append({"kind": "added", "facts": _numbers(r.get("facts")), "text": body})
            else:
                out.append({"kind": "beat", "from": _numbers(r.get("from")), "text": body})
        else:
            raise bad
    return out


def parse(text: str) -> list[str]:
    """The spoken blocks of a reply, in order."""
    return [i["text"] for i in parse_items(text) if i["kind"] != "clip"]


def script_text(items: list[dict[str, Any]], clips: list[dict[str, Any]]) -> str:
    """The blocks as the script is stored and edited: one blank line between them, a clip as its marked block."""
    by_n = {c["n"]: c for c in clips}
    return "\n\n".join(clip_block(i["n"], by_n[i["n"]]["who"], by_n[i["n"]]["said"]) if i["kind"] == "clip" else i["text"]
                       for i in items if i["kind"] != "clip" or i["n"] in by_n)


# -- the checks ---------------------------------------------------------------------------------------
def voice_problems(spoken: list[str], tics: list[str]) -> list[str]:
    """The house voice rules, on the narration (never on a clip's own words)."""
    out: list[str] = []
    script = " ".join(spoken)
    if re.search(r"[—–]", script):
        out.append("The draft contains a dash. The house voice uses commas, periods and ellipses.")
    if re.search(r"[\[\]\(\)\{\}#]|https?:", script):
        out.append("The draft contains brackets, a hashtag or a link, which the voice would read aloud.")
    if re.search(r"\b(subscribe|like and|follow (me|for))\b", script, re.I):
        out.append("The draft asks for a subscribe, like or follow. The house standard has no spoken sign-off.")
    last = re.split(r"(?<=[.?!…])\s+", spoken[-1].strip())[-1] if spoken else "?"
    if not last.rstrip("\"”' ").endswith("?"):
        out.append("The draft does not end on a question to the viewer. The very last sentence is one question about this video's own point, with nothing after it (no \"let me know\").")
    elif spoken and (ANY_VIDEO.match(last.strip()) or len(words(last)) < 6):
        out.append(f'The closing question ("{last.strip()}") would fit any video. Ask about this video\'s own point, with a name or detail of it in the question, so the viewer has to pick a side.')
    if re.search(r"\b(?:the|our) team (?:hopes?|can(?:'|’)?t wait|looks? forward)\b|\bsee you (?:there|in[- ]game)\b", script, re.I):
        out.append("The draft speaks for the studio (\"the team hopes\", \"see you there\"). The voice is an outside one talking to players.")
    if re.search(r"\b(?:it|that|this)(?:'s| is| was|’s) not\b[^.?!…]{1,80}[,.;]\s*(?:it|that|this)(?:'s| is| was|’s)\b", script, re.I):
        out.append('The draft uses the "it\'s not X, it\'s Y" reveal.')
    if re.search(r"(?:^|[.?!…]\s+)Right\.", script):
        out.append('The draft uses "Right." as a reset.')
    flat = " " + " ".join(words(script)) + " "
    openers = [(words(bt) or [""])[0] for bt in spoken]
    for phrase in tic_phrases(tics):
        if " " in phrase:
            if f" {phrase} " in flat:
                out.append(f'The draft keeps the source creator\'s phrase "{phrase}".')
        elif phrase in openers:
            out.append(f'A beat opens with "{phrase}", one of the source creator\'s habits.')
    return out


def hook_problems(text: str) -> list[str]:
    """The opening beat on its own terms (HOOK): it is written from the video's idea, so it is not held to the
    source's opening line, only to being a hook."""
    n = len(words(text))
    out = []
    if not HOOK_LOW <= n <= HOOK_HIGH:
        out.append(f"The hook is {n} words. It is one or two sentences, 12 to 32 words.")
    m = SLOW_START.match(text.strip())
    if m:
        out.append(f'The hook opens on "{m.group(0).strip()}". Open on the game, company or person and the thing itself.')
    return out


def _digits(text: str) -> set[str]:
    return {n.replace(",", "").rstrip(".") for n in re.findall(r"\d[\d,.]*", text)}


def check(items: list[dict[str, Any]], p: dict[str, Any], tics: list[str], facts: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    """Judge a draft against its plan: {"problems": plain-word reasons it should not go on (empty = it passes),
    "match", "seconds": its estimated length, "used": the fact numbers it cites, "short": why it is under the
    floor although it passes, or ""}.

    Each case is judged on what it has to do. Every case: the house voice, and the match of each rewritten beat to
    the source beat(s) it rewrites (40 to 85% over the draft). keep: a beat for every source beat, each near its
    length, the whole within 15%. tighten: the hook kept, source order, no beat longer than what it covers, the
    estimate inside the target. expand: every source beat as in keep, each added paragraph tied to research facts
    with no figure of its own and no padding, the estimate inside the target, or under it only when every fact
    has been used. Added paragraphs are not part of the match. Clips: only ones the source has, in its order."""
    facts = facts or []
    src, src_clips = p["beats"], {c["n"]: c for c in p["clips"]}
    mode = p["mode"] if p["mode"] != "expand" or facts else "keep"
    out: list[str] = []
    spoken = [i for i in items if i["kind"] != "clip"]
    beats = [i for i in items if i["kind"] == "beat"]
    added = [i for i in items if i["kind"] == "added"]
    clips = [i["n"] for i in items if i["kind"] == "clip"]

    def result(short: str = "") -> dict[str, Any]:
        pairs = [(" ".join(src[n - 1] for n in i["from"] if 1 <= n <= len(src)), i["text"]) for i in (beats[1:] if len(beats) > 1 else beats)]
        said = "\n\n".join(i["text"] for i in spoken)
        chunks = len(voice.split_for_voice(said))
        seconds = estimate_seconds(len(words(said)), chunks, sum(src_clips[n]["seconds"] for n in clips if n in src_clips), len(clips))
        return {"problems": out, "match": beat_match(pairs), "wording": wording_match(pairs), "seconds": seconds, "used": sorted({n for i in added for n in i["facts"]}), "short": short}

    if not beats:
        out.append("The draft has no beats.")
        return result()
    # shape
    if mode != "expand" and added:
        out.append("The draft adds paragraphs that are not in the source. Nothing may be added here.")
    if any(n not in src_clips for n in clips) or clips != sorted(set(clips)):
        out.append("The draft's clips are not the source's clips, each once and in the source's order.")
    if mode != "tighten":
        if [i["from"] for i in beats] != [[n] for n in range(1, len(src) + 1)]:
            if len(beats) != len(src):
                out.append(f"The draft has {len(beats)} beats; the source has {len(src)}.")
            else:
                out.append("The draft's beats do not follow the source's beats one for one, in order.")
            return result()
        if sorted(src_clips) != clips:
            out.append(f"The draft plays {len(clips)} of the source's {len(src_clips)} clips. Every clip stays, in its place.")
        elif [("clip", i["n"]) if i["kind"] == "clip" else ("beat", i["from"][0]) for i in items if i["kind"] != "added"] != \
                [("clip", x["n"]) if x["kind"] == "clip" else ("beat", k) for k, x in _numbered(p["parts"])]:
            out.append("A clip is not in its place between the same beats as in the source.")
    else:
        flat = [n for i in beats for n in i["from"]]
        if any(not i["from"] for i in beats) or any(not 1 <= n <= len(src) for n in flat):
            out.append("Every beat must say which source beats it covers.")
            return result()
        if flat != sorted(set(flat)):
            out.append("The draft's beats are out of the source's order, or use a source beat twice.")
        if beats[0]["from"] != [1] or items[0] is not beats[0]:
            out.append("The hook must stay: the first beat rewrites source beat 1 and nothing else.")
    if added and (items[0]["kind"] == "added" or items[-1]["kind"] == "added"):
        out.append("An added paragraph may not open or close the script: the hook stays first and the source's last beat last.")
    # length, beat by beat
    total_src = total_new = 0
    for k, i in enumerate(beats, 1):
        n, o = len(words(i["text"])), sum(len(words(src[m - 1])) for m in i["from"])
        if k == 1:  # written from the idea, not from source beat 1
            out += hook_problems(i["text"])
            continue
        if k == len(beats):  # it ends on the stance and the question, which the source's last beat need not have had
            if n > o + LAST_ROOM:
                out.append(f"The last beat is {n} words; the source's is {o}. Rewrite it, then the stance and the question, and no more.")
            continue
        total_new, total_src = total_new + n, total_src + o
        if mode != "tighten":
            if abs(n - o) > max(6, o * BEAT_SLACK):
                out.append(f"Beat {k} is {n} words; the source beat is {o}.")
        elif n > o + max(6, o * BEAT_SLACK * 0.5):
            out.append(f"Beat {k} is {n} words but the source beats it covers have {o}. A tightened beat is never longer than what it covers.")
    if mode == "keep" and total_src and abs(total_new - total_src) > max(8, total_src * TOTAL_SLACK):
        out.append(f"The draft is {total_new} words; the source is {total_src}.")
    # added paragraphs: sourced, no figure of their own, no padding
    known = _digits(" ".join(src))
    for k, i in enumerate(added, 1):
        cited = [facts[n - 1] for n in i["facts"] if 1 <= n <= len(facts)]
        if not cited or len(cited) != len(i["facts"]):
            out.append(f"Added paragraph {k} does not name the research facts it uses.")
            continue
        own = sorted(_digits(i["text"]) - _digits(" ".join(f["text"] for f in cited)) - known)
        if own:
            out.append(f"Added paragraph {k} has a figure ({own[0]}) that is not in the facts it cites. Use the facts' own figures only.")
        n, most = len(words(i["text"])), round(ADDED_PER_FACT * sum(len(words(f["text"])) for f in cited) + ADDED_SLACK)
        if n > most:
            out.append(f"Added paragraph {k} is {n} words for facts that carry about {most}. That is padding: say what the facts say and move on.")
    # match, voice
    r = result()
    m = r["match"]
    close = r["wording"]  # names and numbers must be copied, so they do not count as copying
    if close > (MATCH_HIGH_TIGHTENED if mode == "tighten" else MATCH_HIGH):
        out.append(f"{close}% of the draft's wording is the source's own. It is too close to the original.")
    elif m < MATCH_LOW:
        out.append(f"Only {m}% of the draft's words come from the source. It has drifted too far from it.")
    out += voice_problems([i["text"] for i in spoken], tics)
    # the length of the whole
    short = ""
    if mode != "keep":
        now = sum(len(words(i["text"])) for i in spoken)
        if r["seconds"] > CHECK_HIGH:
            out.append(f"The draft has {now} words of narration and would run about {r['seconds']:.0f} s. It must come in under {CHECK_HIGH:.0f} s: "
                       f"cut it to about {p['words']['target']} words.")
        elif r["seconds"] < CHECK_LOW:
            if mode == "tighten":
                out.append(f"The draft has {now} words of narration and would run about {r['seconds']:.0f} s. It was cut too far: aim for about {p['words']['target']} words.")
            elif len(r["used"]) < len(facts):
                out.append(f"The draft has {now} words of narration and would run about {r['seconds']:.0f} s; the target is {HOUSE_FLOOR_SECONDS:.0f} to {HOUSE_CEILING_SECONDS:.0f}. "
                           f"Use more of the research facts ({len(r['used'])} of {len(facts)} used) to reach about {p['words']['target']} words.")
            else:
                short = f"about {r['seconds']:.0f} s, under the {HOUSE_FLOOR_SECONDS:.0f} s floor: all {len(facts)} researched facts are used and nothing was padded"
    return dict(r, problems=out, short=short)


def parse_present(text: str, beats: int) -> list[dict[str, Any]]:
    """A presentation's reply -> its blocks: {"kind": "beat", "from": every source beat, "facts": [fact numbers],
    "text"}. Each block is matched against the whole source (it rewrites no one beat). Raises ModelError."""
    bad = openrouter.ModelError("The model's script was not in the expected format.")
    try:
        raw = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))
    except ValueError:
        raise bad from None
    rows = raw.get("beats") if isinstance(raw, dict) else None
    if not isinstance(rows, list) or not rows:
        raise bad
    out = []
    for r in rows:
        body = r if isinstance(r, str) else r.get("text") if isinstance(r, dict) else None
        if not isinstance(body, str) or not body.strip():
            raise bad
        out.append({"kind": "beat", "from": list(range(1, beats + 1)), "facts": _numbers(r.get("facts")) if isinstance(r, dict) else [], "text": say_dates(" ".join(body.split()))})
    return out


def check_present(items: list[dict[str, Any]], p: dict[str, Any], tics: list[str], facts: list[dict[str, Any]]) -> dict[str, Any]:
    """Judge a presentation (same result as `check`): the house voice; no feeling of the host's own about the news;
    every figure from the source, the screen or a research fact; not the source's own wording; and the length, which
    may fall short only when the research has been used up (the material is what it is: nothing is padded)."""
    out: list[str] = []
    said = [i["text"] for i in items]
    script, source = " ".join(said), " ".join(p["beats"])
    used = sorted({n for i in items for n in i["facts"] if 1 <= n <= len(facts)})
    seconds = estimate_seconds(len(words(script)), len(voice.split_for_voice("\n\n".join(said))))
    close = wording_match([(source, script)])
    if close > MATCH_HIGH:
        out.append(f"{close}% of the draft's wording is the source's own. Present the news in new words: do not rewrite the creator's lines.")
    m = OWN_FEELING.search(script)
    if m:
        out.append(f'The draft takes the reaction as its own ("{m.group(0)}"). Report how players feel; never say how the host feels about the news.')
    own = sorted(_digits(script) - _digits(" ".join([source, p.get("news") or ""] + list(p.get("screen") or []) + [f["text"] for f in facts])))
    if own:
        out.append(f"The draft has a figure ({own[0]}) that is not in the source, on screen or in the research facts. Use their figures only.")
    out += hook_problems(said[0]) + voice_problems(said, tics)
    short = ""
    now = len(words(script))
    if seconds > CHECK_HIGH:
        out.append(f"The draft has {now} words of narration and would run about {seconds:.0f} s. It must come in under {CHECK_HIGH:.0f} s: cut it to about {p['words']['target']} words.")
    elif seconds < CHECK_LOW:
        if len(used) < len(facts):
            out.append(f"The draft has {now} words of narration and would run about {seconds:.0f} s; the target is {HOUSE_FLOOR_SECONDS:.0f} to {HOUSE_CEILING_SECONDS:.0f}. "
                       f"Use more of the research facts ({len(used)} of {len(facts)} used) to reach about {p['words']['target']} words.")
        else:
            short = f"about {seconds:.0f} s, under the {HOUSE_FLOOR_SECONDS:.0f} s floor: " + (f"all {len(facts)} researched facts are used and nothing was padded" if facts else "no usable research was found and nothing was padded")
    return {"problems": out, "match": match_percent(source, script), "wording": close, "seconds": seconds, "used": used, "short": short}


def _numbered(parts: list[dict[str, Any]]) -> list[tuple[int, dict[str, Any]]]:
    out, n = [], 0
    for x in parts:
        n += x["kind"] == "beat"
        out.append((n, x))
    return out


def problems(beats: list[str], src: list[str], tics: list[str]) -> list[str]:
    """The locked method's checks on a plain draft: one beat per source beat, no clips, nothing added."""
    p = {"mode": "keep", "beats": list(src), "clips": [], "parts": [{"kind": "beat", "text": t} for t in src], "words": {}}
    return check([{"kind": "beat", "from": [i + 1], "text": t} for i, t in enumerate(beats)], p, tics)["problems"]


def gauge(b: Optional[dict[str, Any]], script: str, blocks: Optional[list[dict[str, Any]]] = None) -> Optional[int]:
    """The match shown beside the script editor, for whatever text is in it now. `blocks` is what the last model
    draft said each of its blocks was ({"kind", "from"}); while the text still has those blocks, each rewritten beat
    is matched to its own source beat(s). Otherwise (typed by hand, blocks added or removed) each spoken block is
    matched to the source beat it shares most words with. None when there is no source."""
    src = source_beats(b) if b else []
    if not src:
        return None
    said = [p["text"] for p in voice.script_blocks(script) if p["kind"] == "voice"]
    mine = [x for x in (blocks or []) if x.get("kind") != "clip"]
    if len(mine) == len(said) and mine:
        return beat_match([(" ".join(src[n - 1] for n in x.get("from") or [] if 1 <= n <= len(src)), t) for x, t in zip(mine, said) if x.get("kind") == "beat"])
    return beat_match([(max(src, key=lambda s: match_percent(s, t)), t) for t in said])


Runner = Callable[[dict[str, Any], str, str, Optional[list[str]]], dict[str, Any]]


def run(b: dict[str, Any], model: str, previous: str = "", feedback: Optional[list[str]] = None) -> dict[str, Any]:
    """One attempt: {"script", "problems", "match", "cost", "tokens_in", "tokens_out", "mode", "seconds", "blocks",
    "used", "short"}. `script` is "" if unreadable. `b["research"]` holds the researched facts when the Script stage
    found any ([{"text", "source_title", "source_url"}]); they are only used when the source needs expanding.
    `b["editor_notes"]` holds what the user asked of this Short when starting it again, if anything."""
    p = plan(b)
    if not p["beats"] and not (p["mode"] == "present" and p.get("kind") == "idea" and p.get("news")):  # an idea has no transcript: it is its facts
        raise openrouter.ModelError("This job's breakdown has no transcript to rewrite.")
    tics = list(b.get("creator_tics") or [])
    facts = list(b.get("research") or []) if p["mode"] in ("expand", "present") else []
    reply = openrouter.chat({"model": model, "temperature": 0.7, "messages": messages(p, tics, previous, feedback, facts, str(b.get("editor_notes") or ""))})
    base = {"cost": reply["cost"], "tokens_in": reply["tokens_in"], "tokens_out": reply["tokens_out"],
            "mode": p["mode"] if p["mode"] != "expand" or facts else "keep", "seconds": 0.0, "blocks": [], "used": [], "short": ""}
    try:
        items = parse_present(reply["text"], len(p["beats"])) if p["mode"] == "present" else parse_items(reply["text"])
    except openrouter.ModelError as e:
        return {"script": "", "problems": [str(e)], "match": 0, **base}
    got = check_present(items, p, tics, facts) if p["mode"] == "present" else check(items, p, tics, facts)
    blocks = [{k: v for k, v in i.items() if k != "text"} for i in items if i["kind"] != "clip" or i["n"] in {c["n"] for c in p["clips"]}]
    return {"script": script_text(items, p["clips"]), "problems": got["problems"], "match": got["match"], **base,
            "seconds": got["seconds"], "blocks": blocks, "used": got["used"], "short": got["short"]}
