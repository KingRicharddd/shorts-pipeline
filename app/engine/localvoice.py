"""The local cloned voice: Qwen3-TTS on this PC's graphics card, speaking from a saved voice prompt (V09 and friends).

Nothing is paid for and nothing leaves the PC. The model lives in a separate Python environment (torch is far too
big to ship), so the engine never imports it: it keeps one WORKER process of that environment for the session
(`qwen_worker.py`), which loads the model once (about 13 s) and then makes a take per request. A second, smaller
worker (`whisper_worker.py`, any environment with faster-whisper) listens to each take for the word check.

`LocalVoice` has the same face as `voice.Higgsfield` (label, balance, quote, generate), so `voice.take` and
everything after it is unchanged.
"""
from __future__ import annotations

import array
import collections
import difflib
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import Any, Optional

from . import house, procs, trace
from .voice import VoiceError, clipped

START_TIMEOUT = 240.0   # seconds a worker gets to say it is ready (the model loads in about 13 s once the disk is warm)
IDLE_SECONDS = 600.0    # a worker nobody has asked for this long is ended, so the graphics card is free again


class WorkerError(Exception):
    """A worker could not answer. `kind`: "start" (it never got ready), "died", "timeout", or the worker's own word
    for what went wrong ("model", "gpu", "oom", "prompt", "error"). `detail` is its own text, for the problem report."""

    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind
        self.detail = detail


class _Died(Exception):
    pass


class Worker:
    """One helper program kept running and asked one thing at a time, in JSON lines over its pipes.

    Started on the first `ask`, kept for the session, started again once if it has died, ended by `stop`, by the
    engine stopping (it is a `procs.spawn` child) or after `idle_seconds` without work."""

    def __init__(self, name: str, command: list[str], *, start_timeout: float = START_TIMEOUT, idle_seconds: float = IDLE_SECONDS) -> None:
        self.name = name
        self.command = list(command)
        self.start_timeout = start_timeout
        self.idle_seconds = idle_seconds
        self.starts = 0                       # how many times the program has been started
        self.ready: dict[str, Any] = {}       # what it said when it last got ready (load time, model folder)
        self._lock = threading.Lock()         # one question at a time
        self._p: Optional[subprocess.Popen] = None
        self._lines: "queue.Queue[Optional[str]]" = queue.Queue()
        self._said: collections.deque[str] = collections.deque(maxlen=40)  # the end of what it printed, for errors
        self._ids = 0
        self._last = 0.0
        self._timer: Optional[threading.Timer] = None

    # -- the process ------------------------------------------------------------------------------
    @property
    def alive(self) -> bool:
        return self._p is not None and self._p.poll() is None

    def printed(self) -> str:
        return "\n".join(self._said)

    def _start(self) -> None:
        env = dict(os.environ, HF_HUB_OFFLINE="1", PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        try:
            p = procs.spawn(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace", bufsize=1, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as e:
            raise WorkerError("start", f"{self.command[0]}: {e}") from None
        self.starts += 1
        self._p, self._lines = p, queue.Queue()
        self._said.clear()
        lines = self._lines

        def read_answers() -> None:
            for line in p.stdout:  # type: ignore[union-attr]
                lines.put(line)
            lines.put(None)  # it has gone

        def read_chatter() -> None:
            for line in p.stderr:  # type: ignore[union-attr]
                self._said.append(line.rstrip())

        for target in (read_answers, read_chatter):
            threading.Thread(target=target, name=f"{self.name}-pipe", daemon=True).start()
        try:
            hello = self._next(time.monotonic() + self.start_timeout)
        except _Died:
            self._end()
            raise WorkerError("start", self.printed()[-600:]) from None
        except WorkerError:
            raise WorkerError("start", f"not ready after {self.start_timeout:g} s") from None
        if not hello.get("ready"):
            self._end()
            raise WorkerError(str(hello.get("kind") or "start"), str(hello.get("error") or ""))
        self.ready = hello

    def _next(self, deadline: float) -> dict[str, Any]:
        """The worker's next line, as a dict. Raises _Died when it has gone, WorkerError("timeout") past the deadline
        (the worker is ended first: whatever it was doing, it is not coming back from it)."""
        while True:
            try:
                line = self._lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                self._end()
                raise WorkerError("timeout") from None
            if line is None:
                raise _Died()
            try:
                msg = json.loads(line)
            except ValueError:
                continue  # a library printed on the answer pipe
            if isinstance(msg, dict):
                return msg

    def _end(self) -> None:
        p, self._p = self._p, None
        if p is None:
            return
        try:
            if p.poll() is None:
                try:
                    p.stdin.write('{"op": "quit"}\n')  # type: ignore[union-attr]
                    p.stdin.flush()                    # type: ignore[union-attr]
                except (OSError, ValueError):
                    pass
                p.terminate()
                try:
                    p.wait(2.0)
                except subprocess.TimeoutExpired:
                    p.kill()
        except OSError:
            pass
        finally:
            procs.release(p)

    # -- asking -----------------------------------------------------------------------------------
    def ask(self, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        """Send one request and give its answer. Raises WorkerError (see its `kind`); procs' EngineStopping when the
        engine is stopping. A worker that has died, before or during the request, is started again once."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            try:
                for attempt in (1, 2):
                    if not self.alive:
                        self._end()
                        self._start()
                    try:
                        return self._exchange(request, timeout)
                    except _Died:
                        said = self.printed()[-600:]
                        self._end()
                        if attempt == 2:
                            raise WorkerError("died", said) from None
                raise AssertionError("unreachable")
            finally:
                self._last = time.monotonic()
                if self.alive and self.idle_seconds > 0:
                    self._timer = threading.Timer(self.idle_seconds, self._idle)
                    self._timer.daemon = True
                    self._timer.start()

    def _exchange(self, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        self._ids += 1
        n = self._ids
        try:
            self._p.stdin.write(json.dumps(dict(request, id=n)) + "\n")  # type: ignore[union-attr]
            self._p.stdin.flush()                                        # type: ignore[union-attr]
        except (OSError, ValueError):
            raise _Died() from None
        deadline = time.monotonic() + timeout
        while True:
            msg = self._next(deadline)
            if msg.get("id") == n:
                return msg

    def _idle(self) -> None:
        """Nobody has asked for a while: end the program, so it stops holding the graphics card's memory."""
        if self._lock.acquire(blocking=False):
            try:
                if time.monotonic() - self._last >= self.idle_seconds * 0.9:  # a timer may fire a clock tick early
                    self._end()
            finally:
                self._lock.release()

    def stop(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._end()


# -- the service -----------------------------------------------------------------------------------
# Where the owner's files are. Used as defaults only when they are there (scheduler.Engine): another PC starts with
# neither and stays on the Higgsfield voice until both are chosen in Settings.
_MINE = house.get()["local_voice"]   # where this copy's owner keeps them (house.json); "" = nowhere yet
DEFAULT_CLONES_DIR = _MINE["clones_dir"]
DEFAULT_QWEN_PYTHON = _MINE["qwen_python"]
DEFAULT_WHISPER_PYTHON = _MINE["whisper_python"]
DEFAULT_VOICE = "local:V09"                      # the owner's pick (2026-12-02); V03 and V11 are his alternates
VOICE_ID = re.compile(r"local:[A-Za-z0-9_\-]{1,40}")
MODEL_FOLDER = "models--Qwen--Qwen3-TTS-12Hz-1.7B-Base"
WHISPER_MODEL = "base.en"

SLOWEST_SECONDS_PER_WORD = 0.6   # a take is given this long per word, plus SLACK_SECONDS, before the model is cut off
SLACK_SECONDS = 6.0
COMPUTE_PER_SECOND = 6.0         # seconds of work allowed per second of audio (measured: 3.3 to 3.5) before a take counts as hung
TAKE_TIMEOUT_BASE = 60.0
HEAR_TIMEOUT = 120.0
TRIES_PER_TAKE = 3               # a take that fails its checks is made again, free: the first plus 2 more
# The word check: each take is heard by faster-whisper (base.en, on the processor, under a second a take) and its
# words compared with the words asked for. Measured 2026-12-02: 52 V09 takes scored 0.78 to 1.0 (a game's name
# heard another way is most of what is lost), the two takes of the earlier session in which the model stuttered into
# gibberish 0.03 and 0.06. base.en differed from medium.en (6 to 7 s a take) on one word in 15 takes.
WORD_MATCH_LOW = 0.7
END_FADE_MS = 25                 # about one take in ten ends with the file while there is still sound (-34 to -40 dB): faded, not flagged
END_QUIET_DB = -50.0
END_SOUND_DB = -60.0             # at or above this a 10 ms step still has the voice in it
ABRUPT_DB = -26.0                # speech level 30 ms before the last sound: 2 of the first 27 takes (-22 dB); the others had sunk under -30
SILENT_DB = -35.0                # a take whose loudest 10 ms is under this has no voice in it (real takes peak at -10 to -14)
FREE_DIFFERENCES = 2             # one word heard as another (one unmatched on each side) never fails a take: a short chunk has few to spare


def clones_in(folder: Optional[Path]) -> list[str]:
    """The names of the voice files (`V*.pt`) in a folder, in order: ["V01", "V02", ...]."""
    try:
        return sorted(p.stem for p in folder.glob("V*.pt") if p.is_file()) if folder else []
    except OSError:
        return []


def prompt_file(folder: Path, voice_id: str) -> Path:
    return folder / (voice_id.split(":", 1)[-1] + ".pt")


def model_cache() -> Path:
    """Where the Hugging Face cache keeps models on this PC (the worker looks in the same place)."""
    hub = os.environ.get("HF_HUB_CACHE")
    return Path(hub) if hub else Path(os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface") / "hub"


# -- what is sent to the model ----------------------------------------------------------------------
# The script is written for the eye and for the Higgsfield voice. Qwen was tried on what such scripts hold
# (2026-12-02, V09, each take heard by faster-whisper): ALL-CAPS stress words, "$9.99", "$59.99", "40,000", "50%",
# "GTA 6", "PS5", "4K", "60 FPS", "DLC", "RPG", "RTS", "2027", "December 3rd", "&" and titles with a colon were all
# read right, so they are sent as written. One thing was not: "Series X|S" came out as "XOS" and the words after it
# were lost; written "X and S" it was read right. Only what was measured to go wrong is changed here.
SPOKEN = ((re.compile(r"\bX\s*\|\s*S\b"), "X and S"),)


def speakable(text: str) -> str:
    """The text as it is sent to the local model (the captions keep the original)."""
    for pattern, said in SPOKEN:
        text = pattern.sub(said, text)
    return text


# -- the word check ---------------------------------------------------------------------------------
# A listener writes figures its own way ("$9.99", "40,000", "3rd") whatever was said, so anything that is a number
# in either text is left out of the comparison: it is the words that show a take that lost its way.
NUMBER_WORDS = frozenset("""zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen
eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred thousand million billion first second third fourth
fifth sixth seventh eighth ninth tenth dollar dollars cent cents percent point and oh""".split())


def plain_words(text: str) -> list[str]:
    """A text as the bare words to compare: lower case, no punctuation, nothing that is a number."""
    text = text.lower().replace("’", "'").replace("'", "")
    return [w for w in re.findall(r"[a-z0-9]+", text) if not any(ch.isdigit() for ch in w) and w not in NUMBER_WORDS]


def word_match(asked: str, heard: str) -> dict[str, Any]:
    """How alike the words asked for and the words heard are: {"score": 0 to 1, "differ": how many words of either
    text have no partner in the other}. Same words in the same order is 1. Also "last": the last word asked for and the last word heard (a take that stops early
    loses its last word, which the score of a long chunk hardly shows), None when there are no words to compare."""
    a, b = plain_words(asked), plain_words(heard)
    if not a:
        return {"score": 1.0, "differ": 0, "last": None}
    same = sum(m.size for m in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks())
    differ = (len(a) - same) + (len(b) - same)
    return {"score": 1.0 if differ <= FREE_DIFFERENCES else round(2.0 * same / (len(a) + len(b)), 3), "differ": differ,
            "last": (a[-1], b[-1] if b else "")}


# -- the end of a take ------------------------------------------------------------------------------
def tidy_end(path: Path) -> Optional[dict[str, Any]]:
    """Read a take (16-bit WAV, as the worker writes it) and look at how it ends: {"peak_db": the loudest 10 ms,
    "abrupt": the voice is still at speech level 30 ms before its last sound, "faded": a fade-out was added}.
    A take whose file ends while there is still sound gets END_FADE_MS of fade-out, in place, so that the cut cannot
    click. None when the file cannot be read."""
    try:
        with wave.open(str(path), "rb") as w:
            if w.getsampwidth() != 2:
                return None
            rate, channels, raw = w.getframerate(), w.getnchannels(), w.readframes(w.getnframes())
    except (OSError, EOFError, wave.Error):
        return None
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    win = max(1, rate * channels // 100)
    steps = [20 * math.log10(max(math.sqrt(sum(x * x for x in samples[i:i + win]) / win), 1.0) / 32768.0) for i in range(0, len(samples) - win + 1, win)]
    if not steps:
        return None
    last = max((i for i, db in enumerate(steps) if db >= END_SOUND_DB), default=None)
    abrupt = last is not None and last >= 3 and min(steps[last - 3], steps[last - 2]) >= ABRUPT_DB
    faded = steps[-1] > END_QUIET_DB
    if faded:
        n = min(len(samples), rate * channels * END_FADE_MS // 1000)
        for k in range(n):
            samples[len(samples) - n + k] = int(samples[len(samples) - n + k] * (n - 1 - k) / n)
        out = array.array("h", samples)
        if sys.byteorder == "big":
            out.byteswap()
        tmp = path.with_suffix(".part")
        with wave.open(str(tmp), "wb") as w:
            w.setnchannels(channels)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(out.tobytes())
        tmp.replace(path)
    return {"peak_db": round(max(steps), 1), "abrupt": abrupt, "faded": faded}


class LocalVoice:
    """The free voice service: same face as voice.Higgsfield. Tests hand in their own workers."""

    paid = False       # nothing is quoted, reserved against the day's cap or protected as a purchase
    uses_gpu = True    # one take at a time, and never while a video renders (scheduler.Engine._gpu)
    # No opening blip to cut: the 15 takes whose openings were measured on 2026-12-02 all begin with 100 to 170 ms
    # of near-silence (under -55 dB) and then the first word. `voice.find_blip`, run on 36 takes, found one "blip":
    # the "Yet" of "Yet another". Where there is no blip the cut can only take a short first word for one, so it
    # stays off for this voice.
    trim_blip = False
    ext = ".wav"

    def __init__(self, qwen_python: str, whisper_python: str = "", *, tts: Optional[Worker] = None, ears: Optional[Worker] = None,
                 check_files: bool = True) -> None:
        here = Path(__file__).resolve().parent
        self.pythons = (qwen_python, whisper_python)
        self.tts = tts or Worker("local-voice", [qwen_python, str(here / "qwen_worker.py")])
        self.ears = ears or (Worker("word-check", [whisper_python, str(here / "whisper_worker.py"), WHISPER_MODEL]) if whisper_python else None)
        self._check_files = check_files and tts is None
        self.name, self.prompt = "", Path("")
        self.last: dict[str, Any] = {}   # what the last take's checks found (the bench and the tests read it)
        self.take_note = ""              # a doubt about the take just kept, for the chunk's note (voice.take reads it)
        self.deaf = ""                   # why the word check is not being made, when it is not

    def use(self, name: str, prompt: Path) -> None:
        self.name, self.prompt = name, Path(prompt)

    @property
    def label(self) -> str:
        who = house.get()["owner"]
        return f"{who} · local clone {self.name}" if who else f"Local clone {self.name}"

    @property
    def voice_id(self) -> str:
        return f"local:{self.name}"

    def balance(self) -> Optional[float]:
        return None  # there is no account

    def quote(self, text: str) -> float:
        return 0.0

    def stop(self, wait: bool = True) -> None:
        """End both workers. `wait` false: do not queue behind a take in flight (the engine has ended them already)."""
        for w in (self.tts, self.ears):
            if w is not None and (wait or w._lock.acquire(timeout=0.5)):
                if not wait:
                    w._lock.release()
                w.stop()

    # -- one take ---------------------------------------------------------------------------------
    def _missing(self) -> Optional[str]:
        """What this PC lacks for the local voice, in plain words, or None. Only the user can cure any of it."""
        python = self.pythons[0]
        if not python or not Path(python).is_file():
            return (f"The local voice runs in its own Python environment, and its python was not found at {python or '(no path is set)'}. "
                    "Set the path in Settings, under Voice, or choose the Higgsfield voice there.")
        if not self.prompt.is_file():
            return (f"The voice file for {self.name} was not found. It is expected at {self.prompt}. "
                    "Choose the folder that holds the voice files in Settings, under Voice, or choose another voice.")
        if not any((model_cache() / MODEL_FOLDER / "snapshots").glob("*")):
            return (f"The local voice model (Qwen3-TTS 1.7B Base) is not on this PC. It is expected in {model_cache() / MODEL_FOLDER}. "
                    "Until it is there, choose the Higgsfield voice in Settings.")
        return None

    def generate(self, text: str, dest: Path) -> None:
        """Make one take of `text` at `dest` (WAV). A take that fails its checks is made again, up to TRIES_PER_TAKE
        in all; then VoiceError, worth another try later. What cannot work until the user acts is VoiceError(retry=False)."""
        if self._check_files and (why := self._missing()):
            raise VoiceError(why, retry=False)
        spoken = speakable(text)
        dest.parent.mkdir(parents=True, exist_ok=True)
        limit = round(len(spoken.split()) * SLOWEST_SECONDS_PER_WORD + SLACK_SECONDS, 1)
        wrong = doubt = ""
        self.take_note = ""
        for attempt in range(1, TRIES_PER_TAKE + 1):
            made = self._say(spoken, dest, limit)
            self.last = {"attempt": attempt, "seconds": made.get("seconds"), "compute_s": made.get("compute_s"), "vram_gb": made.get("vram_gb"),
                         "load_s": self.tts.ready.get("load_s"), "sent": spoken, "score": None, "heard": None, "faded": False, "abrupt": False}
            wrong, doubt = self._judge(text, spoken, dest, made)
            # for the problem report (trace.py): what was asked for and what the listener heard, take by take
            trace.note("fact", what=f"Local take {attempt} of {TRIES_PER_TAKE} ({self.label}): {wrong or doubt or 'kept'}",
                       value=f"asked for: {text}\n" + (f"sent to the model as: {spoken}\n" if spoken != text else "")
                             + f"heard: {self.last['heard'] if self.last['heard'] is not None else '(not listened to: ' + (self.deaf or 'not reached') + ')'}\n"
                             + f"word match {self.last['score']}, {made.get('seconds')} s of audio made in {made.get('compute_s')} s")
            if not wrong and not doubt:
                return
        if not wrong:  # three takes and each left the same small doubt about its ending: kept, and said on the chunk
            self.take_note = self.last["note"] = doubt
            return
        dest.unlink(missing_ok=True)
        raise VoiceError(f"The local voice did not get this chunk right in {TRIES_PER_TAKE} takes. The last one: {wrong}")

    def _say(self, spoken: str, dest: Path, limit: float) -> dict[str, Any]:
        try:
            r = self.tts.ask({"op": "say", "text": spoken, "prompt": str(self.prompt), "out": str(dest), "max_seconds": limit},
                             TAKE_TIMEOUT_BASE + COMPUTE_PER_SECOND * limit)
        except WorkerError as e:
            raise self._plain(e.kind, e.detail, limit) from None
        if not r.get("ok"):
            raise self._plain(str(r.get("kind") or "error"), str(r.get("error") or ""), limit)
        return r

    def _plain(self, kind: str, detail: str, limit: float) -> VoiceError:
        """A worker's trouble as a sentence the user can act on, with whether trying again by itself may help."""
        trace.note("fact", what=f"The local voice's worker had trouble ({kind})",
                   value=f"{trace.tail(detail, 1500)}\nthe end of what the worker printed:\n{trace.tail(self.tts.printed(), 1500)}")
        if kind == "oom":
            return VoiceError("The graphics card ran out of memory while the local voice was working. Something else may be using it: "
                              "a game, a render, another AI program. Close it, or just wait: the app tries again by itself.")
        if kind == "timeout":
            return VoiceError(f"The local voice took too long over this chunk (more than {TAKE_TIMEOUT_BASE + COMPUTE_PER_SECOND * limit:.0f} s) and was stopped.")
        if kind == "died":
            return VoiceError("The local voice program stopped in the middle of a take, twice in a row.")
        if kind == "model":
            return VoiceError(f"The local voice model (Qwen3-TTS 1.7B Base) is not on this PC. It is expected in {model_cache() / MODEL_FOLDER}.", retry=False)
        if kind == "gpu":
            return VoiceError("The local voice needs an NVIDIA graphics card, and its environment found none it can use.", retry=False)
        if kind == "prompt":
            return VoiceError(f"The voice file {self.prompt} could not be read. Make the clone again, or choose another voice in Settings.", retry=False)
        first = next((l.strip() for l in reversed(detail.splitlines()) if l.strip()), "")[:200]
        if kind == "start":
            return VoiceError(f"The local voice program could not be started with {self.pythons[0]}. {first} "
                              "Check the python path in Settings, under Voice, and that the environment still has qwen-tts.", retry=False)
        return VoiceError(f"The local voice could not make this take. {first}".strip())

    def _judge(self, text: str, spoken: str, dest: Path, made: dict[str, Any]) -> tuple[str, str]:
        """(what is wrong with the take just made, what is doubtful about it); "" = nothing. Wrong: no sound, cut off
        by the limit, too short for its words, or not the words that were asked for (heard by the word check's
        listener). Doubtful: its ending. Either gets it made again; only a wrong take is ever refused."""
        seconds = made.get("seconds")
        words = len(spoken.split())
        if made.get("capped"):
            return f"it ran to the {seconds:.0f} s limit for {words} words, so the voice lost its way.", ""
        level = tidy_end(dest)
        if level is None:
            return "its audio file could not be read.", ""
        self.last.update(faded=level["faded"], abrupt=level["abrupt"])
        if level["peak_db"] < SILENT_DB:
            return "it is silent.", ""
        if clipped(spoken, seconds):
            return f"it is {seconds:.1f} s for {words} words, too short to hold them.", ""
        doubt = ("This take may stop a touch early: the voice was still at full level when it ended. Listen to its last word, then regenerate if needed."
                 if level["abrupt"] else "")
        heard = self._hear(dest)
        if heard is None:
            return "", doubt  # no listener on this PC: the checks above are all there is
        got = word_match(text, heard)
        self.last.update(heard=heard, score=got["score"])
        if got["score"] < WORD_MATCH_LOW:
            return f"the words do not match ({got['score']:.0%} alike). Asked for: “{trace.head(text, 400)}” Heard: “{trace.head(heard, 400)}”", ""
        if got["last"] and got["last"][0] != got["last"][1]:
            doubt = f"The end of this take was heard as “{got['last'][1]}”, not “{got['last'][0]}”. Listen, then regenerate if needed."
        return "", doubt

    def _hear(self, wav: Path) -> Optional[str]:
        """The take's words as the listener hears them. None when there is no listener: that never fails a take."""
        if self.ears is None:
            self.deaf = "no python with faster-whisper is set, so takes are not checked word for word"
            return None
        try:
            r = self.ears.ask({"op": "hear", "file": str(wav)}, HEAR_TIMEOUT)
        except WorkerError as e:
            r = {"ok": False, "kind": e.kind, "error": e.detail}
        if not r.get("ok"):
            self.deaf = f"the word check could not listen ({r.get('kind')}: {str(r.get('error'))[:200]}), so this take was not checked word for word"
            trace.note("fact", what="Word check", value=self.deaf)
            return None
        self.deaf = ""
        return str(r.get("text") or "")
