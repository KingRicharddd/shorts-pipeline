"""The real Assemble stage: render the finished 9:16 Short with ffmpeg.

One ffmpeg run: every shot's stretch of footage is scaled and centre-cropped to 1080x1920 at 60 fps, the shots are
joined, word-pop captions and footage credits are burned in from an ASS subtitle file, and the mastered voice track
is the audio. Encoded on the graphics card (NVENC) when it is there, on the processor otherwise. (Benchmarked
2026-11-30: 19 s for a 60 s Short on NVENC, against 152 s for Remotion.)

The filter graphs are written to files in the render's work folder and handed to ffmpeg by file (`GRAPH_FROM_FILE`),
never on the command line: Windows refuses a command line over 32,767 characters, and the graph grows by about
570 characters a shot and 940 more a zoomed shot (a 56-shot Short did not fit, 2026-12-01).

A Short the user has edited (edit.py) is rendered from the same graph with three additions, each left out when
the plan does not ask for it, so an empty plan gives exactly the render above:
  zooms   on the game picture only, inside the shots they fall in (after ClipBait's fx.video_chain)
  sound   the voice with placed sounds, a whoosh on cuts and a ducked music bed, mixed and limited in a short
          run of its own first, measured, and then copied into the video (after ClipBait's fx.audio_graph)
  plate   a small copy of the picture with the voice and nothing else, for the editor to draw on

Captions are timed from the voice track itself: its loudness shows where speech starts and stops in each chunk and
where the voice really pauses. The pauses are tied to the punctuation in the text, and only between those fixed
points do words share the time by length.
"""
from __future__ import annotations

import math
import re
import shutil
import subprocess
import threading
import wave
from pathlib import Path
from typing import Any, Callable, Optional

from . import edit, procs, sfx, trace
from .errors import Failure
from .voice import ENV_STEP_MS, audio_seconds, envelope
from . import popups as popups_mod

WIDTH, HEIGHT, FPS = 1080, 1920, 60
# The layout, after ClipBait's: the game picture fills the frame down to a blurred, dimmed band at the bottom, where
# the platforms put their own buttons and text. A shorter picture is a wider one, so more of the game shows
# (37% of a 16:9 frame's width with a 300 px band, 31% with none). Richard chose 300 on 2026-12-01. 0 = no band.
BAND_HEIGHT = 300
BAND_BLUR = "boxblur=10:2,eq=brightness=-0.12:saturation=0.8"   # ClipBait's recipe, on a quarter-size copy
SEAM = 6                  # black line between picture and band
# Captions: one word at a time, as it is spoken, in the middle of the game picture, popping in (Richard, 2026-12-01).
WORDS_PER_CAPTION = 1
CAPTION_CHARS = 11        # letters that fit across the frame at full size, a stress word's extra size and the pop's overshoot included
CAPTION_FONT = 128        # the largest at which an 11-letter word fits with margin: "DEVELOPMENT" is 760 px of 1080, 920 at the top of a stress word's pop
CAPTION_GAP = 0.6         # a word stays up through a pause this long; before a longer silence it is cleared
CAPTION_LINGER = 0.25     # how long it stays after it was said, when it is cleared
STRESS_SCALE = 112        # a stress word (capitals in the script) is this much larger, in percent, and warm yellow
POP_FROM, POP_OVER = 70, 108     # the pop: from 70% of its size, past it to 108%, back to 100%
POP_UP_MS, POP_MS, POP_FADE_MS = 80, 120, 50   # up in 80 ms, settled by 120 ms, fading in from clear over the first 50 (5, 7 and 3 frames at 60 fps)
CAPTION_FACE = "Montserrat Black"   # shipped in fonts\ beside the engine; ClipBait's caption face
CREDIT_FACE = "Montserrat"          # with the style's bold flag this is Montserrat Bold ("Montserrat Bold" as a name falls back to Arial)
CAPTION_BELOW = 400       # px under the middle of the game picture (Richard, 2026-12-03: not dead centre, where the action is; 500 put long words under YouTube's buttons)
CAPTION_Y = (HEIGHT - BAND_HEIGHT) // 2 + CAPTION_BELOW   # 1210 with the 300 px band: under the middle, clear of the band
CREDIT_POS = (48, 150)    # top left, under the platform's own top bar
# The credit is the YouTube mark, then "SOURCE: @handle" (Richard, 2026-12-05). The mark is drawn, not a picture: a
# rounded red plate 50 x 36 with a dark edge like the text's, and the white play triangle on it. The shape says what it
# is without the colour.
CREDIT_MARK = "m 9 0 l 41 0 b 46 0 50 4 50 9 l 50 27 b 50 32 46 36 41 36 l 9 36 b 4 36 0 32 0 27 l 0 9 b 0 4 4 0 9 0"
CREDIT_PLAY = "m 20 9 l 34 18 l 20 27"
CREDIT_MARK_DOWN, CREDIT_TEXT_RIGHT = 3, 64   # the mark sits level with the capitals; the words start this far right of it
PLATE_SIZE, PLATE_FPS = (540, 960), 30   # the editor's preview copy: a quarter of the picture, half the frames
LENGTH_TOLERANCE = 0.1    # seconds the voice track and the shot plan may differ by (the plan is made to the track's exact length)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# How ffmpeg is told to read a filter graph from a file. Tried on the installed ffmpeg 8.1.2 (2026-12-01): both
# `-/filter_complex <file>` and the older `-filter_complex_script <file>` work; the older one prints that it is
# deprecated, so the newer is used (it needs ffmpeg 7.0 or later).
GRAPH_FROM_FILE = "-/filter_complex"
# Windows starts no program whose command line is longer than 32,767 characters (CreateProcess). With the graphs in
# files what is left is the list of inputs: about 30 characters and its path per shot. Worked out 2026-12-01 for a
# render with a plate: 90 shots with 150-character paths 16,500, with 200-character paths 21,000; 112 shots (3
# minutes at the shortest shot) with 150-character paths 20,300; and with every path at Windows' own limit of 259
# characters, 26,400 at 90 shots and 32,666 at 112. The mix, with 20 sounds, is under 7,000 at any path length.
# `_run` refuses, in words, a command that still would not fit.
COMMAND_LIMIT = 32700

# Word timing. The weights were fitted on five real takes of the cloned voice (2026-12-01): a word lasts about as long
# as its letters plus a little, the word before a pause is drawn out, and so is a stress word written in capitals.
STEP = ENV_STEP_MS / 1000.0
PAUSE_SECONDS = 0.15      # silence this long inside a chunk is a real pause (measured: 0.2 to 0.45 s); a consonant closing reaches 0.12
QUIET_DROP = 20.0         # dB under the track's usual speech level that counts as silence
SHORTEST_SOUND = 0.05     # a sound shorter than this, alone in a silence, is a click, not a word
BREATH = 2                # every word: the join to the next one, in letters
PHRASE_END = 6            # the last word before a pause is drawn out by about this many letters
STRESSED = 4              # so is a stress word in capitals
STRAY_PAUSE = 4.0         # misfit (s) charged per second of a pause that lands where the text has no punctuation
BREAK = re.compile(r"""[,.;:?!…—–]["'”’)\]]*$""")
ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()

ASS_HEAD = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {WIDTH}
PlayResY: {HEIGHT}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Cap,{CAPTION_FACE},{CAPTION_FONT},&H00FFFFFF,&H00FFFFFF,&H00101010,&H80000000,-1,0,0,0,100,100,0,0,1,8,2,5,40,40,0,1
Style: Credit,{CREDIT_FACE},34,&H00FFFFFF,&H00FFFFFF,&H00101010,&H80000000,-1,0,0,0,100,100,0,0,1,4,1,7,40,40,0,1

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""
STRESS_COLOUR = r"\c&H00D7FF&"  # warm yellow


class AssembleError(Failure):
    """The Short could not be rendered. The message is plain words, shown to the user as is. `retry` (errors.Failure)
    is False when rendering again cannot help: a program is not installed, a file the render needs has gone, the voice
    track and the shots no longer fit, or the edit itself asks for something that cannot be made."""


class MissingFootage(AssembleError):
    """Some shots have no footage file to render from. `shots` holds which (counted from 0). Only the Footage stage
    can cure this, and Retry sends the job there."""

    def __init__(self, shots: list[int]) -> None:
        super().__init__(f"Shot {shots[0] + 1} has no footage. Press Retry: the job goes back through Footage to find it again.")
        self.shots = shots


def track_seconds(path: Path) -> Optional[float]:
    """Length of the voice track. None when it cannot be read."""
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except (wave.Error, EOFError, OSError):
        return audio_seconds(path)


def caption_word(raw: str) -> str:
    """A spoken word as it appears on screen: capitals, no punctuation except apostrophes, inner hyphens, and the
    point or comma inside a number, so "3.5", "$9.99", "1,000", "50%" and "1.0" read as written (they used to come
    out as 35, $999 and 1000). A full stop or comma after the number is still dropped."""
    w = re.sub(r"[^\w'’%$.,-]", "", raw.replace("…", ""), flags=re.UNICODE)
    w = re.sub(r"(?<!\d)[.,]|[.,](?!\d)", "", w).strip("-").upper()   # a point or comma stays only between two digits
    return w.replace("’", "'")


def _number(n: int) -> str:
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10 - 2] + (ONES[n % 10] if n % 10 else "")
    if n < 1000:
        return ONES[n // 100] + "hundred" + (_number(n % 100) if n % 100 else "")
    if n < 1000000:
        return _number(n // 1000) + "thousand" + (_number(n % 1000) if n % 1000 else "")
    return "".join(ONES[int(d)] for d in str(n))


def spoken_letters(word: str) -> int:
    """How many letters a caption word has when said aloud: "13" is "thirteen", "$" is "dollars"."""
    said = re.sub(r"(?<=\d),(?=\d)", "", word.lower()).replace(".", "point")   # "1,000" is one number; "3.5" is "three point five"
    said = re.sub(r"\d+", lambda m: _number(int(m.group())), said).replace("$", "dollars").replace("%", "percent")
    return max(1, sum(c.isalpha() for c in said))


def is_stress(raw: str, word: str) -> bool:
    """Whether a word of the script is a stress word: written in capitals, and more than a couple of letters."""
    return raw.isupper() and len(word) > 2


def chunk_stress(text: str) -> list[bool]:
    """For each caption word of a chunk (as `chunk_words` gives them), whether it is a stress word."""
    return [is_stress(raw, w) for raw, w in ((raw, caption_word(raw)) for raw in text.split()) if w]


def chunk_words(text: str) -> tuple[list[str], list[float], list[bool]]:
    """One chunk's caption words, how long each should take (its weight), and whether punctuation follows it."""
    words: list[str] = []
    weights: list[float] = []
    breaks: list[bool] = []
    for raw in text.split():
        w = caption_word(raw)
        if not w:  # a dash standing alone: a break after the word before it
            if breaks:
                breaks[-1] = True
            continue
        words.append(w)
        weights.append(float(spoken_letters(w) + BREATH + (STRESSED if is_stress(raw, w) else 0)))
        breaks.append(bool(BREAK.search(raw)))
    return words, weights, breaks


def quiet_level(env: list[float]) -> float:
    """The loudness (dB) at or under which a step of the track is silence: well below its usual speech level."""
    sound = sorted(db for db in env if db > -50.0)
    return sound[len(sound) // 2] - QUIET_DROP if sound else -50.0


def speech_runs(env: list[float], start: float, end: float, quiet: float) -> list[tuple[float, float]]:
    """The stretches of speech inside one chunk, split wherever the voice really pauses. [] when nothing is heard."""
    first, last = max(0, int(round(start / STEP))), min(len(env), int(round(end / STEP)))
    runs: list[list[int]] = []
    for i in range(first, last):
        if env[i] <= quiet:
            continue
        if runs and (i - runs[-1][1]) * STEP < PAUSE_SECONDS - 1e-9:
            runs[-1][1] = i + 1
        else:
            runs.append([i, i + 1])
    return [(max(start, a * STEP), min(end, b * STEP)) for a, b in runs if (b - a) * STEP >= SHORTEST_SOUND - 1e-9]


def split_at_pauses(runs: list[tuple[float, float]], weights: list[float], breaks: list[bool]) -> list[int]:
    """Which words fall in which stretch of speech: `cuts[i]:cuts[i + 1]` are the words of `runs[i]`.

    Every stretch should last about as long as its words need at the chunk's own pace. A pause is expected where the
    text has punctuation and is charged for landing anywhere else (more, the longer it is). The cheapest split wins,
    so a comma the voice ran straight through gets no pause, and a pause with no comma still lands between two words.
    """
    n, p = len(weights), len(runs)
    upto = [0.0]
    for w in weights:
        upto.append(upto[-1] + w)
    pace = sum(b - a for a, b in runs) / (upto[-1] + p * PHRASE_END)
    best = [[float("inf")] * (n + 1) for _ in range(p + 1)]
    back = [[0] * (n + 1) for _ in range(p + 1)]
    best[0][0] = 0.0
    for i in range(1, p + 1):
        a, b = runs[i - 1]
        for j in range(i, n - (p - i) + 1):  # every stretch holds at least one word
            stray = 0.0 if i == p or breaks[j - 1] else STRAY_PAUSE * (runs[i][0] - b)
            for k in range(i - 1, j):
                cost = best[i - 1][k] + abs((b - a) - pace * (upto[j] - upto[k] + PHRASE_END)) + stray
                if cost < best[i][j]:
                    best[i][j], back[i][j] = cost, k
    cuts = [n]
    for i in range(p, 0, -1):
        cuts.append(back[i][cuts[-1]])
    return cuts[::-1]


def word_times(chunks: list[dict[str, float]], texts: list[str], env: Optional[list[float]] = None) -> list[dict[str, Any]]:
    """Every caption word with a start and end. `env` is the voice track's loudness in 10 ms steps (voice.envelope).

    In each chunk the first word starts where speech starts and each real pause is tied to a break in the text; the
    words between two such points share that time by weight. A word stays up until the next one starts, through a
    short pause; before a silence longer than CAPTION_GAP it is cleared CAPTION_LINGER after it was said, so no word
    hangs over a long gap. `stress` marks a word written in capitals in the script.
    Without `env`, or for a chunk nothing is heard in, the words share the chunk's whole time by weight.
    """
    out: list[dict[str, Any]] = []
    quiet = quiet_level(env) if env else 0.0
    for span, text in zip(chunks, texts):
        words, weights, breaks = chunk_words(text)
        if not words:
            continue
        runs = speech_runs(env, span["start"], span["end"], quiet) if env else []
        runs = runs or [(span["start"], span["end"])]
        while len(runs) > len(words):  # more pauses than gaps between words: the shortest pause was not one
            k = min(range(len(runs) - 1), key=lambda i: runs[i + 1][0] - runs[i][1])
            runs[k:k + 2] = [(runs[k][0], runs[k + 1][1])]
        cuts = split_at_pauses(runs, weights, breaks)
        stress = chunk_stress(text)
        for (a, b), i, j in zip(runs, cuts, cuts[1:]):
            share = weights[i:j]
            share[-1] += PHRASE_END
            total, done = sum(share), 0.0
            for n, (w, weight) in enumerate(zip(words[i:j], share)):
                out.append({"text": w, "start": round(a + (b - a) * done / total, 3), "stress": stress[i + n], "said": None})
                done += weight
            out[-1]["said"] = round(b, 3)  # the last word before a pause: where the voice stops
    for k, w in enumerate(out):
        nxt = out[k + 1]["start"] if k + 1 < len(out) else None
        said = w.pop("said")
        if nxt is not None and (said is None or nxt - said <= CAPTION_GAP):
            w["end"] = nxt
        else:  # a long silence follows (or the end of the Short): cleared shortly after it was said
            w["end"] = round(min(said + CAPTION_LINGER, nxt) if nxt is not None else said, 3)
    return out


def word_places(chunks: list[dict[str, float]], texts: list[str]) -> list[tuple[int, int]]:
    """For each word `word_times` gives, in the same order: which voice clip it is in and its place in that clip.
    That pair is how a caption fix names its word (edit.captioned)."""
    return [(c, k) for c, (_span, text) in enumerate(zip(chunks, texts)) for k in range(len(chunk_words(text)[0]))]


def caption_groups(words: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Words shown together: WORDS_PER_CAPTION at most (one, since 2026-12-01), and never more letters than fit
    across the frame."""
    groups: list[list[dict[str, Any]]] = []
    for w in words:
        cur = groups[-1] if groups else None
        if cur and len(cur) < WORDS_PER_CAPTION and sum(len(x["text"]) + 1 for x in cur) + len(w["text"]) <= CAPTION_CHARS:
            cur.append(w)
        else:
            groups.append([w])
    return groups


def _stamp(t: float) -> str:
    cs = max(0, int(round(t * 100)))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _safe(text: str) -> str:
    return text.replace("{", "(").replace("}", ")").replace("\\", "/").replace("\n", " ").replace("\r", " ")  # libass breaks a line at either


def pop_tags(shown: float, scale: int = 100) -> str:
    """The pop-in of one caption, as ASS tags: it starts small and clear, grows a little past its size and settles,
    all inside POP_MS. A caption on screen for less than that pops faster, so it still ends at its full size.
    `scale` is the size it settles at, in percent."""
    ms = max(1, int(round(shown * 1000)))
    up, settle, fade = min(POP_UP_MS, ms * 2 // 3), min(POP_MS, ms), min(POP_FADE_MS, ms // 2)
    at = lambda pct: f"\\fscx{scale * pct // 100}\\fscy{scale * pct // 100}"
    return f"\\fad({fade},0){at(POP_FROM)}\\t(0,{up},{at(POP_OVER)})\\t({up},{settle},{at(100)})"


def ass_file(words: list[dict[str, Any]], shots: list[dict[str, Any]]) -> str:
    """The subtitle file: each caption word on its own as it is spoken, centred, popping in, a stress word larger
    and warm yellow, plus a credit line over third-party shots. (With WORDS_PER_CAPTION above 1 the words of a group
    are shown together and the pop and the stress look go to the one being spoken.)"""
    lines = [ASS_HEAD]
    for group in caption_groups(words):
        letters = sum(len(x["text"]) + 1 for x in group) - 1
        size = "" if letters <= CAPTION_CHARS else f"\\fs{max(40, CAPTION_FONT * CAPTION_CHARS // letters)}"  # one very long word: shrink to fit
        for k, w in enumerate(group):
            end = group[k + 1]["start"] if k + 1 < len(group) else w["end"]
            if end <= w["start"]:
                continue
            stress = bool(w.get("stress"))
            if len(group) == 1:
                tags = pop_tags(end - w["start"], STRESS_SCALE if stress else 100) + (STRESS_COLOUR if stress else "")
                text = _safe(w["text"])
            else:
                tags = pop_tags(end - w["start"]) if k == 0 else ""
                text = " ".join(("{" + STRESS_COLOUR + "}" + _safe(x["text"]) + r"{\r}") if i == k and stress else _safe(x["text"]) for i, x in enumerate(group))
            lines.append(f"Dialogue: 0,{_stamp(w['start'])},{_stamp(end)},Cap,,0,0,0,,{{\\pos({WIDTH // 2},{CAPTION_Y}){size}{tags}}}{text}\n")
    run_start, run_credit = 0.0, None
    for s in shots + [{"start": shots[-1]["end"] if shots else 0.0, "credit": None, "end": 0.0}]:
        if s.get("credit") != run_credit:  # one event per unbroken run of shots with the same credit
            if run_credit:
                lines += credit_lines(run_credit, run_start, s["start"])
            run_start, run_credit = s["start"], s.get("credit")
    return "".join(lines)


def credit_text(credit: str) -> str:
    """What is written beside the mark. A job made before 0.26.1 still says "Footage from <channel>"."""
    return "SOURCE: " + credit[len("Footage from "):] if credit.startswith("Footage from ") else credit


def credit_lines(credit: str, start: float, end: float) -> list[str]:
    """The credit as subtitle events: the plate, the triangle on it, the words."""
    x, y, when = CREDIT_POS[0], CREDIT_POS[1], f"{_stamp(start)},{_stamp(end)}"
    at = rf"\an7\pos({x},{y + CREDIT_MARK_DOWN})\shad0\p1"
    return [f"Dialogue: 1,{when},Credit,,0,0,0,,{{{at}" + r"\bord3\1c&H0000FF&\3c&H101010&}" + CREDIT_MARK + "\n",
            f"Dialogue: 2,{when},Credit,,0,0,0,,{{{at}" + r"\bord0\1c&HFFFFFF&}" + CREDIT_PLAY + "\n",
            f"Dialogue: 1,{when},Credit,,0,0,0,,{{" + rf"\pos({x + CREDIT_TEXT_RIGHT},{y})" + "}" + _safe(credit_text(credit)) + "\n"]


def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise AssembleError("ffmpeg is not installed on this PC, so the Short cannot be rendered.", retry=False)
    return exe


def _run(args: list[str], what: str, timeout: float, late: str, **kw: Any) -> subprocess.CompletedProcess:
    """Start one of the render's own programs and wait for it, with whatever stops it said in plain words: a command
    Windows would refuse for its length, a program that cannot be started at all, one that never finishes. `what` is
    the job in hand ("The render"), `late` the whole sentence for running out of time."""
    size = len(subprocess.list2cmdline(args))
    if size > COMMAND_LIMIT:
        raise AssembleError(f"{what} could not be started: this Short's footage and sound files have such long folder paths that the command "
                            f"for ffmpeg ({size:,} characters) is more than Windows allows. Move the footage or sound folders somewhere with a shorter path.", retry=False)
    try:
        return procs.run(args, capture_output=True, timeout=timeout, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                         creationflags=NO_WINDOW, **kw)
    except subprocess.TimeoutExpired:
        raise AssembleError(late) from None
    except OSError as e:
        raise AssembleError(f"{what} could not be started on this PC. Windows said: {e.strerror or e}", retry=False) from None


def has_nvenc() -> bool:
    try:
        p = procs.run([_ffmpeg(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=black:s=256x256:r=30:d=0.2",
                            "-c:v", "h264_nvenc", "-f", "null", "-"], capture_output=True, timeout=30, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        return p.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def probe(path: Path) -> dict[str, float]:
    exe = shutil.which("ffprobe")
    if not exe:
        raise AssembleError("ffprobe is not installed on this PC, so the render cannot be checked.", retry=False)
    p = _run([exe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:format=duration", "-of", "csv=p=0:s=,", str(path)],
             "The check of the render", 60, "The rendered file could not be read back in a minute.")
    nums = [x for x in re.split(r"[,\s]+", p.stdout.strip()) if x]
    try:
        return {"width": int(nums[0]), "height": int(nums[1]), "seconds": round(float(nums[2]), 2)}
    except (IndexError, ValueError):
        raise AssembleError("The rendered file could not be read back.") from None


def focus_of(shot: dict[str, Any]) -> Optional[float]:
    """Where across its footage a shot's picture is centred (`focus_x`, 0 = the left edge, 1 = the right), or None
    for the middle, which is also what anything that is not a number from 0 to 1 means. A shot made before framing
    has none and renders exactly as it always did."""
    v = shot.get("focus_x")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return round(min(1.0, max(0.0, float(v))), 4)


def visible_share(width: float, height: float, band: Optional[int] = None) -> float:
    """How much of a picture's width the Short shows, 0 to 1: the picture is scaled to cover the space above the
    band and the sides fall off. 0.375 of a 16:9 picture with the 300 px band, less of a wider one, and 1.0 of an
    upright one (which loses top and bottom instead, so there is nothing to slide)."""
    game = HEIGHT - (BAND_HEIGHT if band is None else band)
    return 1.0 if width <= 0 or height <= 0 else min(1.0, (WIDTH / game) * (height / width))


def settle_focus(focus: Optional[float], share: float) -> Optional[float]:
    """A focus pulled in so the strip the Short shows stays inside the picture: its centre can sit no nearer an edge
    than half the strip. None stays None (centre), and a picture that shows whole across has nothing to slide."""
    if focus is None or share >= 0.999:
        return None
    return round(min(1.0 - share / 2, max(share / 2, focus)), 4)


def _slide(width: int, focus: Optional[float]) -> str:
    """The crop's place across the scaled picture, as the end of a crop filter. Nothing for the centre, which is
    ffmpeg's own default, so a shot without a focus gets the filter it always had. With one, the strip is centred
    on it and kept inside the picture; the picture's own width is only known to ffmpeg, hence the expression."""
    return "" if focus is None else f":x='max(0,min(iw-{width},iw*{focus:.4f}-{width // 2}))'"


def _pieces(i: int, band: int, focus: Optional[float] = None) -> tuple[str, str]:
    """The layout of one shot in two parts: the filters that make the game picture `[gg<i>]` and the band `[bb<i>]`
    from one input, and the filters that join them. Kept apart so a zoom can be put on the picture alone.
    `focus` slides the picture's crop across the footage (`focus_of`); the band is the whole frame either way."""
    game = HEIGHT - band
    small = (WIDTH // 4, max(2, band // 4 // 2 * 2))
    return (f"split=2[g{i}][b{i}];"
            f"[g{i}]scale={WIDTH}:{game}:force_original_aspect_ratio=increase:flags=lanczos,crop={WIDTH}:{game}{_slide(WIDTH, focus)}[gg{i}];"
            f"[b{i}]scale={small[0]}:{small[1]}:force_original_aspect_ratio=increase,crop={small[0]}:{small[1]},{BAND_BLUR},scale={WIDTH}:{band}[bb{i}];",
            f"vstack=inputs=2,drawbox=x=0:y={game - SEAM // 2}:w={WIDTH}:h={SEAM}:color=black:t=fill")


def frame_filter(i: int, band: Optional[int] = None, focus: Optional[float] = None) -> str:
    """The filter that lays one shot out on the 9:16 frame. With a band: the picture is scaled to cover the space above
    it and cropped (in the middle, or centred on `focus` when the shot has one: see `focus_of`), and the band is the
    WHOLE source frame, shrunk, blurred, dimmed and stretched back up, so it reads as a soft echo of the picture and
    never as a second image. `i` only keeps the pad names apart."""
    band = BAND_HEIGHT if band is None else band
    if band <= 0:
        return f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT}{_slide(WIDTH, focus)}"
    make, join = _pieces(i, band, focus)
    return f"{make}[gg{i}][bb{i}]{join}"


# -- an edited Short: when the shots really change, zooms, the plate --------------------------------
def shot_frames(shots: list[dict[str, Any]]) -> list[int]:
    """How many frames each shot gets in the render: from the frame nearest its planned start to the frame nearest
    its planned end. Each shot is cut to exactly that many (`shot_graph`), so every shot change lands within half a
    frame of the plan and nothing adds up over a long Short. (Rounding each shot's own length instead let the cuts
    wander: 0.086 s early by the end of a 33-shot Short, the video 0.09 s shorter than the voice, 2026-12-01.)"""
    return [int(round(s["end"] * FPS)) - int(round(s["start"] * FPS)) for s in shots]


def cut_times(shots: list[dict[str, Any]]) -> list[float]:
    """When each shot starts in the rendered video: its planned start on the nearest frame. Zooms, the whoosh on
    cuts and the job detail's `cuts` all use these."""
    return [round(int(round(s["start"] * FPS)) / FPS, 4) for s in shots]


def _t(seconds: float) -> str:
    return f"(t-({seconds:.4f}))"


# -- an edited Short: transitions on shot changes ----------------------------------------------------
XFADE = {"push_left": "slideleft", "push_right": "slideright", "push_up": "slideup", "push_down": "slidedown", "fade": "fade", "zoom": "zoomin"}
BLUR_SHARE = 0.25   # a push's motion blur: this share of how far the picture moves in one frame, as the blur's sigma


def transition_spans(plan: Optional[dict[str, Any]], shots: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The transitions a render makes, in order: {"cut": the shot it leads into, "kind", "half": frames it takes on
    each side of the shot change, "blur"}. A transition takes at most half of each of its two shots, so two never
    meet; one left with under 2 frames a side is not made (the cut stays a cut)."""
    frames = shot_frames(shots)
    out = []
    for t in sorted((plan or {}).get("transitions") or [], key=lambda t: t["cut"]):
        i = t["cut"]
        if not 0 < i < len(shots):
            continue
        half = min(int(round(t["seconds"] * FPS / 2)), frames[i - 1] // 2, frames[i] // 2)
        if half >= 2:
            out.append({"cut": i, "kind": t["kind"], "half": half, "blur": bool(t.get("blur"))})
    return out


EASE = "if(lt(P,0.5),4*P*P*P,1-pow(2-2*P,3)/2)"   # a push starts slow, is fastest on the shot change and settles (ease in and out, cubic)
BLUR_FROM, BLUR_TO = 0.29, 0.71   # the part of a push in which it moves faster than its average speed: only there is it blurred
BLUR_FAST = 1.5     # ... and there it is this much faster than average, give or take


def ease(p: float) -> float:
    """How far a push has moved (0 to 1) when `p` of its time has passed: EASE, in Python."""
    p = min(1.0, max(0.0, p))
    return 4 * p * p * p if p < 0.5 else 1 - (2 - 2 * p) ** 3 / 2


def join_graph(n: int, frames: list[int], spans: list[dict[str, Any]]) -> str:
    """The end of the filter graph that makes one picture of the shots `[v0]` to `[v<n-1>]`; the caller adds the
    captions and the output's name. Without transitions it is one concat, as it always was.

    A transition takes `half` frames from the end of one shot and `half` from the start of the next and makes one
    piece of `2 * half` frames from them, so the Short stays frame for frame as long as with a plain cut and the
    shot change sits in the middle of the move. In that piece the outgoing shot plays its last frames and then holds
    its last one; the incoming shot holds its first and then plays.
    A push lays the two side by side (or one over the other) and slides a window across them with EASE: slow, fast
    over the shot change, slow. It is blurred along its way only while it is fast (unblurred it strobes; blurred
    while slow it smears a still picture). A dissolve and a zoom are ffmpeg's xfade over the piece.
    The captions are drawn afterwards, so they stay still and sharp."""
    if not spans:
        return "".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0"
    by = {s["cut"]: s for s in spans}
    even = f"settb=1/{FPS},setpts=N"
    parts, order = [], []
    for i in range(n):
        a, b = (by[i]["half"] if i in by else 0), (by[i + 1]["half"] if i + 1 in by else 0)
        body = frames[i] - a - b
        outs = (["h"] if a else []) + (["b"] if body > 0 else []) + (["t"] if b else [])
        if outs == ["b"]:     # a shot no transition touches goes in whole
            order.append(f"[v{i}]")
            continue
        parts.append(f"[v{i}]split={len(outs)}" + "".join(f"[{o}{i}_]" for o in outs))
        if a:   # its first frames, for the transition into it: held, then played
            parts.append(f"[h{i}_]trim=end_frame={a},tpad=start={a}:start_mode=clone,{even}[h{i}]")
        if body > 0:
            parts.append(f"[b{i}_]trim=start_frame={a}:end_frame={frames[i] - b},{even}[b{i}]")
        if b:   # its last frames, for the transition out of it: played, then held
            parts.append(f"[t{i}_]trim=start_frame={frames[i] - b},{even},tpad=stop={b}:stop_mode=clone,{even}[t{i}]")
        if a:
            s, h = by[i], a
            out_, in_, kind = f"[t{i - 1}]", f"[h{i}]", s["kind"]
            if kind.startswith("push"):
                across, forward = kind in ("push_left", "push_right"), kind in ("push_left", "push_up")
                moved = EASE.replace("P", f"(n/{2 * h})")
                where = f"{WIDTH if across else HEIGHT}*" + (f"({moved})" if forward else f"(1-({moved}))")
                piece = ((out_ + in_) if forward else (in_ + out_)) + ("hstack" if across else "vstack") + "=inputs=2,"
                piece += f"crop={WIDTH}:{HEIGHT}:" + (f"x='{where}':y=0" if across else f"x=0:y='{where}'") + ":exact=1"
                if s["blur"]:
                    sigma = round(BLUR_SHARE * BLUR_FAST * (WIDTH if across else HEIGHT) / (2 * h), 1)
                    lo, hi = math.ceil(BLUR_FROM * 2 * h), math.floor(BLUR_TO * 2 * h)
                    piece += f",gblur=sigma={sigma if across else 0}:sigmaV={0 if across else sigma}:steps=1:enable='between(n,{lo},{hi})'"
            else:
                piece = f"{out_}{in_}xfade=transition={XFADE[kind]}:duration={2 * h / FPS:.6f}:offset=0"
            parts.append(f"{piece},{even}[x{i}]")
            order.append(f"[x{i}]")
        if body > 0:
            order.append(f"[b{i}]")
    return ";\n".join(parts) + ";\n" + "".join(order) + f"concat=n={len(order)}:v=1:a=0"


def zoom_exprs(zooms: list[dict[str, Any]], start: float, end: float) -> Optional[tuple[str, str, str]]:
    """The zooms that touch a shot shown from `start` to `end`, as three ffmpeg expressions of `t` counted from the
    shot's first frame: how far the picture is zoomed, and where it is aimed across and down (0 to 1). None when no
    zoom touches the shot. The growth of each move is edit.zoom_at, written out for ffmpeg.

    A zoom begins and ends on a frame, like a shot: its times are taken to the nearest frame and a frame is in or
    out by its number (the comparison sits half a frame early), so a zoom that ends on a shot change never shows
    on the first frame of the next shot, however its time was rounded on the way here."""
    first, last = int(round(start * FPS)), int(round(end * FPS))
    half = 0.5 / FPS
    grow, across, down = [], [], []
    for z in zooms:
        f0, f1 = int(round(z["t0"] * FPS)), int(round(z["t1"] * FPS))
        if f1 <= first or f0 >= last:
            continue
        a, b = (f0 - first) / FPS, (f1 - first) / FPS
        on = f"gte(t,{a - half:.4f})*lt(t,{b - half:.4f})"
        if z["move"] == "push":
            shape = f"{_t(a)}/{b - a:.4f}"
        elif z["move"] == "punch":
            shape = f"min(1,{_t(a)}/{min(edit.PUNCH_IN, b - a):.4f})"
        else:
            ease = min(edit.EASE, (b - a) / 2)
            up, back = f"({_t(a)}/{ease:.4f})", f"(({b:.4f}-t)/{ease:.4f})"
            shape = (f"if(lt(t,{a + ease:.4f}),{up}*{up}*(3-2*{up}),if(gt(t,{b - ease:.4f}),{back}*{back}*(3-2*{back}),1))")
        grow.append(f"{on}*{z['amount'] - 1:.4f}*max(0,{shape})")
        across.append(f"{on}*({z['x'] - 0.5:.4f})")
        down.append(f"{on}*({z['y'] - 0.5:.4f})")
    if not grow:
        return None
    return "1+" + "+".join(grow), "0.5+" + "+".join(across), "0.5+" + "+".join(down)


def shot_graph(i: int, cut: str, frames: int, zoom: Optional[tuple[str, str, str]] = None, plate: bool = False, band: Optional[int] = None,
               focus: Optional[float] = None) -> str:
    """One shot's part of the filter graph, from input `i` to `[v<i>]` (and `[q<i>]`, the same shot for the plate:
    never zoomed). `cut` crops the source's own black bars. The shot is cut to exactly `frames` frames of the 60 fps
    clock (`shot_frames`), counted, not timed: a length in seconds gets rounded by ffmpeg, shot by shot.

    With a zoom (after ClipBait's fx.video_chain) the game picture is scaled up by the zoom's expression frame by
    frame and laid back over itself, moved so the point it is aimed at sits in the middle (or as near as the picture's
    edges allow: it is never moved so far that an edge comes into view); whatever falls outside
    the picture's 1080x1620 is cut off there, so the band, drawn afterwards, and the captions never move, and the
    picture always covers its area. The frames are put on the 60 fps clock first, so `t` in the expressions is exact.
    `focus` (see `focus_of`) is where the picture's crop sits across the footage. The zoom works on the picture
    after that crop, and the plate is split off after it too, so both show the same framing.
    """
    band = BAND_HEIGHT if band is None else band
    tail = f"setsar=1,format=yuv420p,tpad=stop_mode=clone:stop_duration=2,trim=end_frame={frames},setpts=PTS-STARTPTS"
    if zoom is None or band <= 0:
        return f"[{i}:v]{cut}{frame_filter(i, band, focus)},fps={FPS}," + tail + (f",split=2[v{i}][q{i}]" if plate else f"[v{i}]")
    make, join = _pieces(i, band, focus)
    z, ax, ay = zoom
    game = HEIGHT - band
    graph = (f"[{i}:v]{cut}fps={FPS},setpts=PTS-STARTPTS,{make}"
             f"[gg{i}]split={3 if plate else 2}[zb{i}][zs{i}]{f'[gp{i}]' if plate else ''};"
             f"[zs{i}]scale=w='2*trunc({WIDTH // 2}*({z}))':h='2*trunc({game // 2}*({z}))':eval=frame:flags=bicubic[zz{i}];"
             f"[zb{i}][zz{i}]overlay=x='-max(0,min(w-W,w*({ax})-W/2))':y='-max(0,min(h-H,h*({ay})-H/2))':eval=frame[gz{i}];")
    if not plate:
        return graph + f"[gz{i}][bb{i}]{join},{tail}[v{i}]"
    return graph + f"[bb{i}]split=2[ba{i}][bp{i}];[gz{i}][ba{i}]{join},{tail}[v{i}];[gp{i}][bp{i}]{join},{tail}[q{i}]"


# -- an edited Short: the sound ---------------------------------------------------------------------
# Levels. The voice is mastered to -14 LUFS and is the reference: its path through the mix is never turned down.
# Every other sound is set against the voice's own speaking level, both measured in the band a phone speaker plays
# (150 to 6000 Hz), which is how ClipBait levels (fx._level). The numbers are ClipBait's approved ones (its -9 dB
# bus plus its trim per role): an impact lands 3.5 dB over the voice across its first 0.6 s, a pop 4 dB under it.
SOUND_LEVELS = {"Impacts": 3.5, "Risers": 2.5, "Glitch": 0.0, "Whooshes": -2.0, "Pops": -4.0, "Shutter": -4.0, "Other": -6.0}
LEVEL_WINDOWS = {"Impacts": (0.0, 0.6), "Risers": (-1.6, -0.1), "Glitch": (0.0, 0.4)}  # the stretch around the cue a sound is levelled on
MAX_BOOST = 6.0             # a quiet file is never turned up by more than this before the user's own gain (ClipBait's ceiling)
CUT_WHOOSH_LEVEL = -12.0    # the whoosh on shot changes: 10 dB under a whoosh placed by hand
CUT_WHOOSH_AFTER = 0.037    # its loudest point lands this long after the cut (Earshot's median for a short whoosh)
CUT_WHOOSH_MAX = 0.9
TRANSITION_LEVEL = -6.0     # a transition's own sound: between a whoosh placed by hand (-2) and the one on plain cuts (-12)
TRANSITION_SOUND_MAX = 1.5  # seconds of it that are played
MUSIC_LUFS = -23.0          # the bed where nobody speaks: 9 LU under the voice
MUSIC_DUCK = "threshold=0.02:ratio=4:attack=15:release=350"  # under speech it drops about 12 dB more (ClipBait's sidechain, ratio 4 for 6)
MIX_TARGET, MIX_TOLERANCE = -14.0, 1.0   # the finished mix must measure this loud, give or take
PEAK_CEILING = -1.0         # dBTP the encoded mix may reach
LIMIT_START = -1.5          # where the limiter starts (dBFS at four times the sample rate); lowered if the encoded file reads over
MIX_CEILING = MIX_TARGET + MIX_TOLERANCE - 0.2   # the loudest a kept mix may measure: -13.2 LUFS
MIX_OVER_VOICE = 0.5        # ... or this far over the voice track's own loudness, should that be the higher (a voice mastered loud)
MIX_MARGIN = 0.25           # a mix that came out too loud is turned down to this far inside the limit, not onto it
MIX_TRIES = 6               # builds at most; one is enough for nearly every plan
BUS_FLOOR = -24.0           # turned down further than this the sounds and music no longer sound like the plan: it is refused instead
FALLBACK_VOICE_DB = -19.0   # a -14 LUFS voice in the phone band, when it cannot be measured (job 10's read -18.9)


def sound_events(plan: dict[str, Any], shots: list[dict[str, Any]], kit: dict[str, Any]) -> list[dict[str, Any]]:
    """Every sound the plan puts on the video, in time order: the placed ones, then a whoosh on each shot change
    when asked for (never on the first shot). A placed sound the kit does not hold is left out here; a render never
    gets that far, because `missing_sound` stops it first."""
    out = []
    for s in plan["sounds"]:
        snd = (kit.get("sounds") or {}).get(s["sound"])
        if snd:
            out.append({"sound": snd, "t": s["t"], "align": s["align"], "gain_db": s["gain_db"], "max_s": s["max_s"],
                        "level": SOUND_LEVELS.get(snd["category"], SOUND_LEVELS["Other"]), "window": LEVEL_WINDOWS.get(snd["category"])})
    own = set()   # shot changes whose transition brings its own sound: they get no second whoosh
    cuts = cut_times(shots)
    for t in plan.get("transitions") or []:
        snd = (kit.get("sounds") or {}).get(t.get("sound")) if t.get("sound") else None
        if snd and 0 < t["cut"] < len(shots):
            own.add(t["cut"])
            out.append({"sound": snd, "t": cuts[t["cut"]] + CUT_WHOOSH_AFTER, "align": "peak", "gain_db": t["gain_db"], "max_s": TRANSITION_SOUND_MAX,
                        "level": TRANSITION_LEVEL, "window": None})
    whooshes = kit.get("whooshes") or []
    if plan["whoosh_on_cuts"] and whooshes:
        for k, cut in enumerate(cuts[1:]):
            if k + 1 in own:
                continue
            out.append({"sound": whooshes[k % min(2, len(whooshes))], "t": cut + CUT_WHOOSH_AFTER, "align": "peak", "gain_db": 0.0,
                        "max_s": CUT_WHOOSH_MAX, "level": CUT_WHOOSH_LEVEL, "window": None})
    return sorted(out, key=lambda e: e["t"])


def missing_sound(plan: dict[str, Any], shots: list[dict[str, Any]], kit: dict[str, Any]) -> Optional[str]:
    """Why the plan's sound cannot be made in full, in plain words naming the sound, or None when everything it asks
    for is in the kit. A render stops on this: a Short must never come out with a sound quietly left off.
    `kit["names"]` (id -> name) says what a sound that could not be read is called, when that is known."""
    cure = "Bring the file back, or delete or swap that sound in the editor, then render again."
    for s in plan["sounds"]:
        if not (kit.get("sounds") or {}).get(s["sound"]):
            name = (kit.get("names") or {}).get(s["sound"])
            return (f"The sound {chr(8220) + name + chr(8221) if name else 'placed'} at {s['t']:.1f} s could not be read: its file is missing, "
                    f"is not audio, or its drive is not connected. {cure}")
    for t in plan.get("transitions") or []:
        if t.get("sound") and 0 < t["cut"] < len(shots) and not (kit.get("sounds") or {}).get(t["sound"]):
            name = (kit.get("names") or {}).get(t["sound"])
            return (f"The sound {chr(8220) + name + chr(8221) + ' ' if name else ''}of the transition into shot {t['cut'] + 1} could not be read: its file is missing, "
                    "is not audio, or its drive is not connected. Bring the file back, or pick another sound or none for that transition, then render again.")
    if plan["music"]["track"] and not kit.get("track"):
        return ("The music track could not be read: its file is missing, is not audio, or its drive is not connected. "
                "Bring the file back, or pick another track or none in the editor, then render again.")
    if plan["whoosh_on_cuts"] and len(shots) > 1 and not kit.get("whooshes"):
        return "The whoosh on shot changes could not be added: the app's own sounds are missing. Install the app again, or switch the whoosh off in the editor."
    return None


def place_sound(ev: dict[str, Any], seconds: float, voice_db: float) -> Optional[dict[str, Any]]:
    """Where one sound sits: which stretch of its file is played (`head` to `stop`), when that stretch begins in
    the video (`begin`), and its gain. Its cue point (onset or peak) lands on `t`; a sound that would begin before
    the video does loses its head, `max_s` or the end of the video cuts its tail. None when nothing of it is left.

    The gain makes the sound's phone-band level, over its levelling stretch, sit `level` dB from the voice's
    (fx._level), then adds the user's own gain."""
    snd = ev["sound"]
    point = float(snd[ev["align"]])
    start = ev["t"] - point
    head = max(0.0, -start)
    stop = min(snd["seconds"], head + (ev["max_s"] or snd["seconds"]), head + seconds - (start + head))
    if stop - head < 0.04:
        return None
    env = snd.get("env") or []
    lo, hi = int(round(head / sfx.HOP)), int(round(stop / sfx.HOP))
    if ev["window"]:
        w0, w1 = max(point + ev["window"][0], -start), point + ev["window"][1]
    else:
        w0, w1 = head, max(stop, head + 0.15)
    steps = max(1, int(round((w1 - w0) / sfx.HOP)))
    first = int(round(w0 / sfx.HOP))
    part = env[max(first, lo):max(min(first + steps, hi), lo)]
    power = sum(part) / steps
    if power <= 1e-12:  # nothing of it inside the stretch: level on what is played
        power = sum(env[lo:hi]) / max(1, len(env[lo:hi])) if env[lo:hi] else 1e-6
    gain = min(voice_db + ev["level"] - 10 * math.log10(max(power, 1e-12)), MAX_BOOST) + ev["gain_db"]
    return {"path": snd["path"], "head": round(head, 4), "stop": round(stop, 4), "begin": round(start + head, 4), "gain": round(gain, 2),
            "cut_tail": stop < snd["seconds"] - 0.001, "soft_head": head > 0 and ev["align"] != "onset"}


def tp_limiter(limit_db: float) -> str:
    """The last filter of the mix: a limiter run at four times the sample rate, so peaks between samples are caught
    too (ClipBait's tp_limiter). Fast enough (5 ms in, 50 ms out) that it only shaves the peak it is there for."""
    return f"aresample=192000,alimiter=limit={10 ** (limit_db / 20):.4f}:attack=5:release=50:level=0:latency=1,aresample=48000"


def audio_graph(placed: list[dict[str, Any]], seconds: float, music: Optional[dict[str, Any]] = None, bus_db: float = 0.0,
                limit_db: float = LIMIT_START) -> tuple[list[str], str]:
    """The mix as ffmpeg inputs (after the voice, which is input 0) and a filter graph ending in `[aout]`.

    The voice goes through at its own level. Each sound is cut to its stretch, faded where it was cut so it cannot
    click, set to its gain and delayed to its place, to the sample. The music starts `start` seconds into the
    track, runs the length of the video (the track is looped by its input options), fades in and out, and is
    pushed down by the voice through a sidechain compressor. `bus_db` turns everything but the voice down
    together. All of it is summed as it is (no levelling of the sum) and limited. Mono, like the voice.

    A file played several times (the whoosh on every cut: 89 times in a 3-minute Short) is opened once and split in
    the graph, so the command stays short and ffmpeg opens 2 files for them, not 89."""
    mono = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=mono"
    inputs: list[str] = []
    parts = [f"[0:a]{mono}" + (",asplit=2[vo][vk]" if music else "[vo]")]
    labels = []
    plays: dict[str, int] = {}
    for p in placed:
        plays[str(p["path"])] = plays.get(str(p["path"]), 0) + 1
    opened: dict[str, int] = {}   # file -> its input number
    taken: dict[str, int] = {}
    for p in placed:
        chain = [f"atrim=start={p['head']:.4f}:end={p['stop']:.4f},asetpts=PTS-STARTPTS", mono]
        length = p["stop"] - p["head"]
        if p["soft_head"]:
            chain.append("afade=t=in:d=0.04")
        elif p["head"] > 0:
            chain.append("afade=t=in:d=0.003")
        if p["cut_tail"]:
            fade = min(0.35, max(length * 0.4, 0.02))
            chain.append(f"afade=t=out:st={length - fade:.4f}:d={fade:.4f}")
        chain.append(f"volume={p['gain'] + bus_db:.2f}dB")
        if p["begin"] > 0:
            chain.append(f"adelay={int(round(p['begin'] * 48000))}S:all=1")
        file = str(p["path"])
        if file not in opened:
            inputs += ["-i", file]
            opened[file] = len(opened) + 1
            if plays[file] > 1:
                parts.append(f"[{opened[file]}:a]asplit={plays[file]}" + "".join(f"[f{opened[file]}n{k}]" for k in range(plays[file])))
        source = f"[f{opened[file]}n{taken.get(file, 0)}]" if plays[file] > 1 else f"[{opened[file]}:a]"
        taken[file] = taken.get(file, 0) + 1
        labels.append(f"[s{len(labels) + 1}]")
        parts.append(f"{source}{','.join(chain)}{labels[-1]}")
    if music:
        fade_in, fade_out = min(music["fade_in"], seconds / 2), min(music["fade_out"], seconds / 2)
        chain = [mono]
        if music["start"] > 0.01:
            chain.append(f"atrim=start={music['start']:.3f},asetpts=PTS-STARTPTS")
        chain.append(f"atrim=0:{seconds:.3f},asetpts=PTS-STARTPTS,volume={music['gain'] + bus_db:.2f}dB")
        if fade_in > 0.01:
            chain.append(f"afade=t=in:d={fade_in:.2f}")
        if fade_out > 0.01:
            chain.append(f"afade=t=out:st={seconds - fade_out:.2f}:d={fade_out:.2f}")
        inputs += ["-stream_loop", "-1", "-i", str(music["path"])]
        parts.append(f"[{len(opened) + 1}:a]{','.join(chain)}[mu]")
        parts.append(f"[mu][vk]sidechaincompress={MUSIC_DUCK}[md]")
        labels.append("[md]")
    parts.append(f"[vo]{''.join(labels)}amix=inputs={len(labels) + 1}:normalize=0:duration=first:dropout_transition=0,{tp_limiter(limit_db)}[aout]")
    return inputs, ";".join(parts)


def loudness(path: Path, start: Optional[float] = None, seconds: Optional[float] = None) -> Optional[dict[str, float]]:
    """Integrated loudness (LUFS) and true peak (dBTP) of a file, or of a stretch of it, by ffmpeg's EBU R128 meter."""
    args = [_ffmpeg(), "-hide_banner", "-nostdin", "-v", "info"]
    if start:
        args += ["-ss", f"{start:.3f}"]
    if seconds:
        args += ["-t", f"{seconds:.3f}"]
    try:
        p = procs.run(args + ["-i", str(path), "-vn", "-af", "ebur128=peak=true", "-f", "null", "-"], capture_output=True, timeout=600, text=True,
                      encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return None
    summary = p.stderr[p.stderr.rfind("Summary:"):] if "Summary:" in p.stderr else ""
    loud = re.search(r"I:\s*(-?[\d.]+)\s*LUFS", summary)
    peak = re.search(r"Peak:\s*(-?[\d.]+|-inf)\s*dBFS", summary)
    if p.returncode != 0 or not loud or not peak:
        return None
    return {"lufs": float(loud.group(1)), "peak": float(peak.group(1)) if peak.group(1) != "-inf" else -99.0}


def bus_for(lufs: float, voice_lufs: float, bus_db: float, aim: float) -> Optional[float]:
    """Where the bus (everything but the voice) must sit for a mix that measured `lufs` with it at `bus_db` to come
    out at `aim`, worked out from the measurement: the mix's power is the voice's plus the rest's, and only the
    rest gives way. Always at least half a decibel under where it was, so a mix that is too loud never stands still
    (the limiter hides some of a very loud bed, so one step can fall short). None when the answer is under
    BUS_FLOOR: turned down that far the sounds and music would be as good as gone."""
    power = lambda db: 10 ** (db / 10)
    rest, room = power(lufs) - power(voice_lufs), power(aim) - power(voice_lufs)
    step = 10 * math.log10(room / rest) - 0.3 if rest > 0 and room > 0 else -1.5
    want = bus_db + min(-0.5, step)
    return want if want >= BUS_FLOOR else None


def mix_audio(plan: dict[str, Any], shots: list[dict[str, Any]], voice: Path, kit: dict[str, Any], dest: Path) -> dict[str, Any]:
    """Build the edited Short's sound at `dest` (AAC, ready to be copied into the video) and say how it measures:
    {"lufs", "peak", "bus_db", "limit_db", "voice_db", "sounds", "music"}. Those are the numbers of the file that
    is kept: every build is measured, and only a build that passes is returned.

    Too loud (over -13.2 LUFS, which is 0.8 LU above the voice's -14) and everything except the voice is turned
    down by what the measurement says is needed (`bus_for`) and it is built again; a true peak over -1 dB and the
    limiter is lowered by the excess and it is built again. The voice itself is never turned down to make room.
    If MIX_TRIES builds do not get there, or the sounds would have to be turned down by more than 24 dB, the render
    stops with the reason rather than ship a mix that is too loud. (Before 2026-12-01 the fourth build was kept
    whatever it measured: 20 sounds at +12 dB shipped at -12.5 LUFS.)"""
    why = missing_sound(plan, shots, kit)
    if why:
        raise AssembleError(why, retry=False)
    seconds = float(shots[-1]["end"])
    voice_db = sfx.speech_level(voice)
    if voice_db is None:
        voice_db = FALLBACK_VOICE_DB
    placed = [p for p in (place_sound(ev, seconds, voice_db) for ev in sound_events(plan, shots, kit)) if p]
    music = None
    track = kit.get("track") if plan["music"]["track"] else None
    if track:
        m = plan["music"]
        heard = loudness(track["path"], m["start"], min(seconds, 180.0))
        gain = MUSIC_LUFS - heard["lufs"] if heard and heard["lufs"] > -60 else -14.0
        music = {"path": track["path"], "start": m["start"], "fade_in": m["fade_in"], "fade_out": m["fade_out"], "gain": round(gain + m["gain_db"], 2)}
    alone = loudness(voice)
    voice_lufs = alone["lufs"] if alone and alone["lufs"] > -60 else MIX_TARGET
    ceiling = max(MIX_CEILING, voice_lufs + MIX_OVER_VOICE)
    too_loud = AssembleError("The sounds and music are too loud together: with them the Short would play louder than its voice track allows. "
                             "Turn some of them down in the editor, or take a few out, then render again.", retry=False)
    bus, limit = 0.0, LIMIT_START
    script = dest.with_suffix(".graph")
    for _build in range(MIX_TRIES):
        inputs, graph = audio_graph(placed, seconds, music, bus, limit)
        script.write_text(graph.replace(";", ";\n"), encoding="utf-8")
        dest.unlink(missing_ok=True)   # never a build from before standing in for this one
        p = _run([_ffmpeg(), "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", str(voice), *inputs, GRAPH_FROM_FILE, str(script), "-map", "[aout]",
                  "-c:a", "aac", "-b:a", "192k", "-aac_pns", "0", "-cutoff", "18000", "-ar", "48000", str(dest)],
                 "The sound mix", 600, "Mixing the sound took too long and was stopped.")
        if p.returncode != 0 or not dest.is_file():
            last = next((l for l in reversed(p.stderr.splitlines()) if l.strip()), "")
            trace.note("fact", what=f"The sound mix's filter graph ({script})", value=trace.head(graph, 8000))
            raise AssembleError(f"ffmpeg could not mix the sound. {last[:200]}".strip())
        got = loudness(dest)
        if got is None:
            raise AssembleError("The mixed sound could not be measured.")
        loud, peaky = got["lufs"] > ceiling, got["peak"] > PEAK_CEILING
        if not loud and not peaky:   # this build, the one on disk, is inside both limits
            script.unlink(missing_ok=True)
            return {"lufs": round(got["lufs"], 1), "peak": round(got["peak"], 1), "bus_db": round(bus, 1), "limit_db": round(limit, 2),
                    "voice_db": round(voice_db, 1), "sounds": len(placed), "music": bool(music)}
        if loud:   # the sounds and music have made it louder: they give way, not the voice
            want = bus_for(got["lufs"], voice_lufs, bus, ceiling - MIX_MARGIN) if placed or music else None
            if want is None:
                break
            bus = round(want, 2)
        if peaky:
            limit = round(limit - (got["peak"] - PEAK_CEILING + 0.2), 2)
    dest.unlink(missing_ok=True)
    script.unlink(missing_ok=True)
    raise too_loud


def _watch(file: Path, seconds: float, tell: Callable[[float], None], done: threading.Event) -> None:
    """While ffmpeg renders, read how far it has got from the file it keeps (`-progress`) and pass it on as 0 to 100."""
    while not done.wait(0.5):
        try:
            got = re.findall(r"out_time_us=(\d+)", file.read_text(encoding="utf-8", errors="replace"))
            if got:
                tell(min(100.0, 100.0 * int(got[-1]) / 1e6 / max(seconds, 0.1)))
        except Exception:  # progress is a nicety: nothing about it may stop a render
            pass


def render(shots: list[dict[str, Any]], voice: Path, chunks: list[dict[str, float]], texts: list[str], dest: Path,
           nvenc: Optional[bool] = None, plan: Optional[dict[str, Any]] = None, kit: Optional[dict[str, Any]] = None,
           plate: Optional[Path] = None, progress: Optional[Callable[[float], None]] = None,
           no_captions: Optional[list[tuple[float, float]]] = None, popups: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    """Render the Short to `dest`. Returns {"seconds", "width", "height", "encoder", "words", "captions", "cuts",
    "audio", "plate"}.

    `plan` is the user's edit (edit.py; None or empty = none), `kit` the files it names: {"sounds": {id: a
    sfx.Library sound}, "whooshes": [the cut whooshes], "track": a sfx.Library track or None}. With `plate` a
    540x960 copy without captions, zooms, sounds or music, but with the voice, is written there in the same run.
    `no_captions` lists stretches (start, end) in which no caption word is drawn: a played clip whose picture
    already has its words burned in (clips.py). The voice track already holds every clip's own sound.
    `popups` are pictures laid over the Short, under the captions (popups.py): [{"file", "start", "end"}]. One whose
    file has gone, or that would run past the end, is left out.
    """
    if not shots:
        raise AssembleError("There is no shot plan to render.", retry=False)
    gone = [i for i, s in enumerate(shots) if s.get("missing") or not s.get("file") or not Path(s["file"]).is_file()]
    if gone:
        raise MissingFootage(gone)
    if not voice.is_file():
        raise AssembleError("The finished voice track is missing. Rebuild it, then press Retry.", retry=False)
    # The shots were timed to one voice track. Rendered against another they would be cut to the shorter of the two
    # without a word, so a mismatch stops the render instead.
    track, planned = track_seconds(voice), float(shots[-1]["end"])
    if track is None:
        raise AssembleError("The finished voice track could not be read. Rebuild it, then press Retry.", retry=False)
    if abs(track - planned) > LENGTH_TOLERANCE:
        raise AssembleError(f"The voice track is {track:.1f} s but the shot plan covers {planned:.1f} s, so they no longer fit. "
                            "Rebuild the voice track: the shots and the video are then remade to match.", retry=False)
    plan = edit.fit(plan, planned, len(shots)) if plan else None
    kit = kit or {}
    why = missing_sound(plan, shots, kit) if plan else None
    if why:   # before anything is rendered: a sound the plan asks for must never be quietly left off
        raise AssembleError(why, retry=False)
    work = dest.parent / (dest.stem + "_work")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    try:
        words = word_times(chunks, texts, envelope(voice, seconds=shots[-1]["end"] + 1.0))
        where = word_places(chunks, texts)
        if len(where) == len(words):   # each word says which clip it is in and where: a caption fix names it that way
            words = [dict(w, c=c, w=k) for w, (c, k) in zip(words, where)]
        # -- SCRIPT side: played clips (begin) --
        if no_captions:
            words = [w for w in words if not any(a - 0.01 <= w["start"] < b for a, b in no_captions)]
        # -- SCRIPT side: played clips (end) --
        (work / "captions.ass").write_text(ass_file(edit.captioned(words, (plan or {}).get("captions")), shots), encoding="utf-8")
        captions = "subtitles=captions.ass"
        fonts = sfx.assets("fonts")
        if fonts.is_dir() and any(fonts.glob("*.otf")):  # beside the subtitle file, so the filter needs no drive path
            shutil.copytree(fonts, work / "fonts", ignore=lambda _dir, names: [n for n in names if not n.lower().endswith(".otf")])
            captions += ":fontsdir=fonts"
        mixed = mix_audio(plan, shots, voice, kit, work / "mix.m4a") if edit.has_audio(plan) else None
        args = [_ffmpeg(), "-hide_banner", "-nostdin", "-v", "error", "-y"] + (["-progress", "progress.txt"] if progress else [])
        chains = []
        starts, frames = cut_times(shots), shot_frames(shots)
        for i, s in enumerate(shots):
            need = frames[i] / FPS
            args += ["-ss", f"{float(s.get('at') or 0):.3f}", "-t", f"{need + 0.5:.3f}", "-i", s["file"]]
            crop = s.get("crop")  # the source's own black bars, found by the Footage stage
            cut = f"crop={crop}," if isinstance(crop, str) and re.fullmatch(r"\d+:\d+:\d+:\d+", crop) else ""
            zoom = zoom_exprs(plan["zooms"], starts[i], starts[i] + need) if plan and plan["zooms"] else None
            chains.append(shot_graph(i, cut, frames[i], zoom, plate is not None, focus=focus_of(s)))
        n = len(shots)
        joins = transition_spans(plan, shots)
        pops = [p for p in popups or [] if Path(str(p.get("file") or "")).is_file() and 0 <= float(p["start"]) < float(p["end"]) <= planned + 0.05]
        if pops:
            chains.append(join_graph(n, frames, joins) + "[vjoin]")
            chains += popups_mod.graph(pops, n + (2 if mixed else 1), "vjoin", "vpop")
            chains.append(f"[vpop]{captions}[vout]")
        else:
            chains.append(join_graph(n, frames, joins) + f",{captions}[vout]")
        if plate is not None:
            chains.append("".join(f"[q{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0,fps={PLATE_FPS},scale={PLATE_SIZE[0]}:{PLATE_SIZE[1]}:flags=bicubic[plate]")
        args += ["-i", str(voice)]
        if mixed:
            args += ["-i", "mix.m4a"]
        args += popups_mod.inputs(pops, FPS)
        (work / "video.graph").write_text(";\n".join(chains), encoding="utf-8")   # in a file: see GRAPH_FROM_FILE
        args += [GRAPH_FROM_FILE, "video.graph", "-map", "[vout]", "-map", f"{n + 1 if mixed else n}:a"]
        use_nvenc = has_nvenc() if nvenc is None else nvenc
        if use_nvenc:
            args += ["-c:v", "h264_nvenc", "-preset", "p5", "-rc", "vbr", "-cq", "21", "-b:v", "0", "-maxrate", "16M", "-bufsize", "32M"]
        else:
            args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "19"]
        args += ["-pix_fmt", "yuv420p", "-r", str(FPS)]
        args += ["-c:a", "copy"] if mixed else ["-c:a", "aac", "-b:a", "192k", "-ar", "48000"]
        # The picture is exactly the frames counted out above, and the sound is cut off where they end. (`-shortest`
        # used to do this, and dropped the last 1 to 4 frames with it: the video ended up to 0.06 s before the voice.)
        whole = ["-t", f"{(sum(frames) + 0.5) / FPS:.4f}"]
        args += whole + ["-movflags", "+faststart", "out.mp4"]
        if plate is not None:  # small and quick to seek in: a key frame every second
            args += ["-map", "[plate]", "-map", f"{n}:a"]
            args += ["-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "30", "-b:v", "0"] if use_nvenc else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "27"]
            args += ["-g", str(PLATE_FPS), "-pix_fmt", "yuv420p", "-r", str(PLATE_FPS), "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
                     *whole, "-movflags", "+faststart", "plate.mp4"]
        done = threading.Event()
        if progress:
            threading.Thread(target=_watch, args=(work / "progress.txt", planned, progress, done), name="render-progress", daemon=True).start()
        try:
            p = _run(args, "The render", 1800, "The render took longer than 30 minutes and was stopped.", cwd=str(work))
        finally:
            done.set()
        if p.returncode != 0 or not (work / "out.mp4").is_file():
            last = next((l for l in reversed(p.stderr.splitlines()) if l.strip()), "")
            # The work folder is deleted on the way out, so the graph is kept for the problem report here.
            trace.note("fact", what=f"The render's filter graph ({work / 'video.graph'}, deleted with its work folder)", value=trace.head(";\n".join(chains), 8000))
            raise AssembleError(f"ffmpeg could not render the Short. {last[:200]}".strip())
        got = probe(work / "out.mp4")
        want = shots[-1]["end"]
        if (got["width"], got["height"]) != (WIDTH, HEIGHT) or abs(got["seconds"] - want) > 0.6:
            raise AssembleError(f"The render came out wrong: {got['width']}x{got['height']}, {got['seconds']} s (expected {WIDTH}x{HEIGHT}, {want:.1f} s).")
        dest.parent.mkdir(parents=True, exist_ok=True)
        made_plate = plate is not None and (work / "plate.mp4").is_file()
        if made_plate:
            (work / "plate.mp4").replace(plate)  # type: ignore[arg-type]
        (work / "out.mp4").replace(dest)
        return dict(got, encoder="NVENC" if use_nvenc else "x264", words=len(words), cuts=starts, audio=mixed, plate=made_plate, transitions=len(joins), popups=len(pops),
                    captions=[dict({"text": w["text"], "start": w["start"], "end": w["end"], "stress": bool(w.get("stress"))},
                                   **({"c": w["c"], "w": w["w"]} if "c" in w else {})) for w in words])
    finally:
        shutil.rmtree(work, ignore_errors=True)
