"""The real Voice stage: each chunk of the approved script goes to Eleven v4 Turbo, through Higgsfield, in the cloned voice.

Runs the official Higgsfield program that is already installed and signed in on this PC (the `@higgsfield/cli`
npm package). The npm launcher is a .cmd file, which mangles text with quotes or ampersands, so this calls the real
program behind it (`vendor\\hf.exe`) directly with a plain argument list. No key or token passes through this code.

Every spend is quoted first. A take is only bought when the quote is under the per-chunk ceiling and the day's cap.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from . import house, procs
from .errors import Failure

# Eleven v4 Turbo, bought through Higgsfield (the owner's choice of 2026-12-02, at the two settings he tested by ear).
# Before it: Seed Speech (`text2speech_v2`, variant `seed_speech`) with the same voice.
MODEL = "elevenlabs_v4_turbo"
VOICE_TYPE = "element"
STABILITY = 0.6
SIMILARITY = 0.7
# The owner's voice was cloned on Higgsfield on 2026-12-02 from the 16 s recording the local clone V09 was made from,
# after he found the local model robotic on full scripts.
# Which voice that is now lives in house.json (and in Settings): see house.py.
NO_VOICE = "No cloned voice is chosen yet. Paste its voice ID in Settings, under Voice."

MAX_CHUNK_WORDS = 60        # Seed tends to clip the end of long takes: longer beats are split at a sentence boundary
DEFAULT_DAILY_CAP = 25.0    # credits the app may spend on voice in one local day
CAP_MIN, CAP_MAX = 5.0, 200.0
CHUNK_CEILING = 2.0         # a single take quoted above this is refused (a 12-word line quotes 0.2)
FASTEST_WORDS_PER_SECOND = 5.5  # a take shorter than its words allow at this pace has been clipped
QUOTE_TIMEOUT = 60
CREATE_TIMEOUT = 360
MAX_AUDIO_BYTES = 30_000_000
DOWNLOAD_TRIES = 3          # a take is paid for before its audio is fetched, so one dropped connection must not lose it
DOWNLOAD_PAUSE = 2.0        # seconds between those tries


class VoiceError(Failure):
    """A take could not be made. The message is plain words, shown to the user as is. `retry` (errors.Failure) is False
    when asking again cannot help: the tool is not installed, the sign-in has expired, the account or the day's cap is
    used up, or the take is priced over the ceiling."""


class TakeNotDownloaded(VoiceError):
    """A take was made and paid for, but its audio could not be fetched (the connection, not Higgsfield).

    `url` is where the audio waits: the next attempt fetches it from there instead of buying the take again.
    `credits` is what was spent getting this far (0 when this was itself such a second attempt).
    """

    def __init__(self, url: str) -> None:
        super().__init__(f"The take was bought but its audio could not be downloaded after {DOWNLOAD_TRIES} tries. "
                         "Check the connection, then try again: the take already paid for is fetched, not bought again.")
        self.url = url
        self.credits = 0.0


class TakeGone(VoiceError):
    """A take's audio is no longer at the address Higgsfield gave (the server said so). Only buying again helps."""


# A played clip stands in the script as a block of its own: `[clip 1] Who: “what is said”`. It is never voiced: the
# clip's own sound plays there (clips.py). Everything else is narration for the cloned voice.
CLIP_BLOCK = re.compile(r"^\[clip (\d+)\]\s*(.*)$", re.S | re.I)


def script_blocks(script: str) -> list[dict[str, Any]]:
    """The script's blocks (blank lines between them), in order: {"kind": "voice", "text"} for narration,
    {"kind": "clip", "n", "text"} for a played clip (`text` is what is said in it, without who says it)."""
    out: list[dict[str, Any]] = []
    for beat in (p.strip() for p in re.split(r"\n\s*\n", script.replace("\r\n", "\n").strip())):
        if not beat:
            continue
        beat = " ".join(beat.split())
        m = CLIP_BLOCK.match(beat)
        if m:
            said = re.search(r"“(.*)”", m.group(2))
            out.append({"kind": "clip", "n": int(m.group(1)), "text": (said.group(1) if said else m.group(2)).strip()})
        else:
            out.append({"kind": "voice", "text": beat})
    return out


def script_parts(script: str) -> list[dict[str, Any]]:
    """`script_blocks` as the voice track is built: a narration beat over MAX_CHUNK_WORDS is split between sentences
    into several parts. One chunk per part, clips included, in this order."""
    out: list[dict[str, Any]] = []
    for block in script_blocks(script):
        beat = block["text"]
        if block["kind"] == "clip" or len(beat.split()) <= MAX_CHUNK_WORDS:
            out.append(block)
            continue
        part: list[str] = []
        for sentence in re.split(r"(?<=[.?!…])\s+", beat):
            if part and len(" ".join(part + [sentence]).split()) > MAX_CHUNK_WORDS:
                out.append({"kind": "voice", "text": " ".join(part)})
                part = []
            part.append(sentence)
        if part:
            out.append({"kind": "voice", "text": " ".join(part)})
    return out


def split_for_voice(script: str) -> list[str]:
    """What is sent to the voice: one chunk per beat (blank-line blocks); a beat over MAX_CHUNK_WORDS is split between
    sentences. A played clip is not among them."""
    return [p["text"] for p in script_parts(script) if p["kind"] == "voice"]


def find_program() -> str:
    """Path to the real Higgsfield program. Raises VoiceError when it is not installed."""
    override = os.environ.get("SHORTS_PIPELINE_HIGGSFIELD", "").strip()
    if override:
        if Path(override).is_file():
            return override
        raise VoiceError("SHORTS_PIPELINE_HIGGSFIELD points at a file that does not exist.", retry=False)
    roots = []
    shim = shutil.which("higgsfield")
    if shim:
        roots.append(Path(shim).parent)
    if os.environ.get("APPDATA"):
        roots.append(Path(os.environ["APPDATA"]) / "npm")
    for root in roots:
        for name in ("hf.exe", "hf"):
            exe = root / "node_modules" / "@higgsfield" / "cli" / "vendor" / name
            if exe.is_file():
                return str(exe)
    raise VoiceError("The Higgsfield tool is not installed on this PC. Install it with: npm install -g @higgsfield/cli", retry=False)


SIGNED_OUT = "The Higgsfield sign-in has expired. Run: higgsfield auth login"
NO_CREDITS = "The Higgsfield account is out of credits."


def _plain(problem: str) -> str:
    """Turn the tool's own error text into a sentence the user can act on."""
    low = problem.lower()
    if any(w in low for w in ("unauthor", "not logged", "not authenticated", "login", "401", "token")):
        return SIGNED_OUT
    if any(w in low for w in ("insufficient", "not enough credit", "402", "balance")):
        return NO_CREDITS
    if any(w in low for w in ("timeout", "timed out", "deadline")):
        return "Higgsfield took too long to answer."
    first = next((l.strip() for l in problem.splitlines() if l.strip()), "")
    return f"Higgsfield refused the request. {first[:200]}".strip()


class Higgsfield:
    """The paid voice service. Tests replace this whole object."""

    name = "Higgsfield"
    unit = "Higgsfield credits"
    pace = "eleven"  # which of rewrite.PACES a script for this voice is written to
    download_pause = DOWNLOAD_PAUSE

    def __init__(self, voice_id: Optional[str] = None, voice_name: Optional[str] = None) -> None:
        mine = house.get()["higgsfield_voice"]
        self.voice_id = (voice_id if voice_id is not None else mine["id"]).strip()
        self.voice_name = (voice_name if voice_name is not None else mine["name"] if self.voice_id == mine["id"] else "").strip()
        self.label = f"Higgsfield · {self.voice_name or 'your cloned voice'} · Eleven v4 Turbo"

    def _run(self, args: list[str], timeout: float) -> Any:
        exe = find_program()
        try:
            p = procs.run([exe, *args, "--json"], capture_output=True, timeout=timeout, text=True, encoding="utf-8",
                               errors="replace", stdin=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise VoiceError("Higgsfield took too long to answer.") from None
        except OSError:
            raise VoiceError("The Higgsfield tool could not be started.", retry=False) from None
        if p.returncode != 0:
            why = _plain((p.stderr or "") + "\n" + (p.stdout or ""))
            raise VoiceError(why, retry=why not in (SIGNED_OUT, NO_CREDITS))  # those two only the user can cure
        try:
            return json.loads(p.stdout)
        except ValueError:
            raise VoiceError("Higgsfield sent a reply that could not be read.") from None

    def _params(self, text: str) -> list[str]:
        # One speech turn. The tool takes the turns as JSON; it is passed as one argument, never through a shell.
        if not self.voice_id:
            raise VoiceError(NO_VOICE, retry=False)
        turns = json.dumps([{"text": text, "voice_type": VOICE_TYPE, "voice_id": self.voice_id}], ensure_ascii=False)
        return [MODEL, "--dialogue", turns, "--stability", f"{STABILITY:g}", "--similarity_boost", f"{SIMILARITY:g}"]

    def balance(self) -> Optional[float]:
        data = self._run(["account", "status"], QUOTE_TIMEOUT)
        v = data.get("credits") if isinstance(data, dict) else None
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    def quote(self, text: str) -> float:
        data = self._run(["generate", "cost", *self._params(text)], QUOTE_TIMEOUT)
        v = data.get("credits") if isinstance(data, dict) else None
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            raise VoiceError("Higgsfield did not give a price for this chunk, so nothing was generated.")
        return float(v)

    def generate(self, text: str, dest: Path) -> None:
        """Buy one take and save its audio at `dest`."""
        data = self._run(["generate", "create", *self._params(text), "--wait", "--wait-timeout", "5m"], CREATE_TIMEOUT)
        job = data[0] if isinstance(data, list) and data else data
        url = job.get("result_url") if isinstance(job, dict) else None
        if not isinstance(job, dict) or job.get("status") != "completed" or not isinstance(url, str) or not url.startswith("https://"):
            status = job.get("status") if isinstance(job, dict) else None
            raise VoiceError(f"Higgsfield did not finish the take (status: {status or 'unknown'}).")
        self.fetch(url, dest)

    def fetch(self, url: str, dest: Path) -> None:
        """Save a finished take's audio from `url` at `dest`. Raises TakeNotDownloaded (try again later) or TakeGone."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        body = self._download(url)
        if not body or len(body) > MAX_AUDIO_BYTES:
            raise VoiceError("The take was made but its audio file was empty or far too large.")
        tmp.write_bytes(body)
        tmp.replace(dest)

    def _download(self, url: str) -> bytes:
        """Fetch a finished take's audio. Tried a few times: the take is already paid for, and giving up means buying it again."""
        gone = False
        for attempt in range(1, DOWNLOAD_TRIES + 1):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=120) as r:
                    return r.read(MAX_AUDIO_BYTES + 1)
            except (OSError, http.client.HTTPException) as e:  # URLError and timeouts are OSError; a download cut off part way is not
                gone = isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500  # the server answered: it is not there
                if attempt < DOWNLOAD_TRIES:
                    time.sleep(self.download_pause)
        if gone:
            raise TakeGone("The take was bought but its audio is no longer at Higgsfield, so it cannot be fetched.")
        raise TakeNotDownloaded(url)


ELEVEN_API = "https://api.elevenlabs.io/v1"
ELEVEN_KEY = "ELEVENLABS_API_KEY"
ELEVEN_FORMAT = "mp3_44100_128"
ELEVEN_TIMEOUT = 180
CHARS_PER_CREDIT = 1000.0   # ElevenLabs bills by the character: the app counts one credit per 1,000 of them
NO_ELEVEN_KEY = f"No ElevenLabs key found. Set {ELEVEN_KEY} in Windows, then press Retry."
BAD_ELEVEN_KEY = f"ElevenLabs rejected the key. Check {ELEVEN_KEY}, then press Retry."
NO_ELEVEN_QUOTA = "The ElevenLabs account has no characters left this month."


def eleven_key() -> str:
    """The ElevenLabs key, from the environment or the Windows user settings. It is never logged, stored or returned
    to the interface: it goes in the one request header and nowhere else."""
    k = os.environ.get(ELEVEN_KEY, "").strip()
    if not k and os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as h:
                k = str(winreg.QueryValueEx(h, ELEVEN_KEY)[0]).strip()
        except OSError:
            k = ""
    if not k:
        raise VoiceError(NO_ELEVEN_KEY, retry=False)
    return k


class ElevenLabs:
    """A voice cloned on ElevenLabs, asked for directly: needs only an ElevenLabs account and its key.

    The same shape as Higgsfield above, so voice.take treats the two alike. What differs: the price is worked out here
    (ElevenLabs bills by the character and has no quote call), counted as one credit per 1,000 characters so the day's
    cap and the per-chunk ceiling mean about the same as they do on Higgsfield; and the audio comes back in the answer
    itself, so there is no second download and nothing to fetch later.
    """

    name = "ElevenLabs"
    unit = "ElevenLabs characters (thousands)"
    pace = "eleven"
    api = ELEVEN_API

    def __init__(self, voice_id: Optional[str] = None, model: Optional[str] = None, voice_name: Optional[str] = None) -> None:
        mine = house.get()["elevenlabs_voice"]
        self.voice_id = (voice_id if voice_id is not None else mine["id"]).strip()
        self.model = (model or mine["model"] or house.ELEVEN_MODEL).strip()
        self.voice_name = (voice_name if voice_name is not None else mine["name"] if self.voice_id == mine["id"] else "").strip()
        self.label = f"ElevenLabs · {self.voice_name or 'your cloned voice'}"

    def _call(self, path: str, body: Optional[dict[str, Any]] = None) -> bytes:
        """One request: the answer's bytes, or VoiceError in plain words. Tests replace this."""
        req = urllib.request.Request(self.api + path, data=None if body is None else json.dumps(body).encode("utf-8"),
                                     headers={"xi-api-key": eleven_key(), "Content-Type": "application/json", "Accept": "*/*"})
        try:
            with urllib.request.urlopen(req, timeout=ELEVEN_TIMEOUT) as r:
                return r.read(MAX_AUDIO_BYTES + 1)
        except urllib.error.HTTPError as e:
            status = said = ""
            try:
                detail = json.loads(e.read()).get("detail")
                if isinstance(detail, dict):
                    status, said = str(detail.get("status") or ""), str(detail.get("message") or "")
                elif isinstance(detail, str):
                    said = detail
            except (ValueError, AttributeError, OSError):
                pass
            if "quota" in status or "quota" in said.lower():
                raise VoiceError(NO_ELEVEN_QUOTA, retry=False) from None
            if e.code == 401 or "api_key" in status:
                raise VoiceError(BAD_ELEVEN_KEY, retry=False) from None
            if e.code == 404 or "voice_not_found" in status:
                raise VoiceError("ElevenLabs has no voice with that ID on this account. Check the voice ID in Settings.", retry=False) from None
            if e.code == 429:
                raise VoiceError("ElevenLabs is busy or rate-limiting requests.") from None
            raise VoiceError(f"ElevenLabs refused the request ({e.code}). {said[:200]}".strip(), retry=e.code >= 500) from None
        except (OSError, http.client.HTTPException):
            raise VoiceError("ElevenLabs could not be reached. Check the connection.") from None

    def _json(self, path: str) -> Any:
        try:
            return json.loads(self._call(path))
        except ValueError:
            raise VoiceError("ElevenLabs sent a reply that could not be read.") from None

    def balance(self) -> Optional[float]:
        """Characters left this month, in thousands."""
        data = self._json("/user/subscription")
        used, limit = (data.get(k) if isinstance(data, dict) else None for k in ("character_count", "character_limit"))
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (used, limit)):
            return None
        return round(max(0.0, float(limit) - float(used)) / CHARS_PER_CREDIT, 1)  # type: ignore[arg-type]

    def voices(self) -> list[tuple[str, str]]:
        """(voice ID, name) of every voice on the account: what the setup check prints."""
        data = self._json("/voices")
        rows = data.get("voices") if isinstance(data, dict) else None
        return [(str(v.get("voice_id") or ""), str(v.get("name") or "")) for v in rows or [] if isinstance(v, dict)]

    def quote(self, text: str) -> float:
        if not self.voice_id:
            raise VoiceError(NO_VOICE, retry=False)
        return round(len(text) / CHARS_PER_CREDIT, 3)

    def generate(self, text: str, dest: Path) -> None:
        """Buy one take and save its audio at `dest`."""
        if not self.voice_id:
            raise VoiceError(NO_VOICE, retry=False)
        body = self._call(f"/text-to-speech/{urllib.parse.quote(self.voice_id, safe='')}?output_format={ELEVEN_FORMAT}",
                          {"text": text, "model_id": self.model,
                           "voice_settings": {"stability": STABILITY, "similarity_boost": SIMILARITY}})
        if len(body) < 200 or len(body) > MAX_AUDIO_BYTES:
            raise VoiceError("ElevenLabs answered, but the audio was empty or far too large.")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        tmp.write_bytes(body)
        tmp.replace(dest)


def audio_seconds(path: Path) -> Optional[float]:
    """Length of an audio file by ffprobe. None when ffprobe is missing or cannot read it."""
    probe = shutil.which("ffprobe")
    if not probe:
        return None
    try:
        p = procs.run([probe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
                           capture_output=True, timeout=30, text=True, stdin=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return round(float(p.stdout.strip()), 2) if p.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def clipped(text: str, seconds: Optional[float]) -> bool:
    """True when the audio is too short to hold the words, i.e. Seed cut the take off."""
    words = len(text.split())
    return seconds is not None and words >= 4 and seconds < words / FASTEST_WORDS_PER_SECOND


# -- the opening blip -----------------------------------------------------------------------------
# The cloned voice starts every take with a short burst of sound, then a gap, then the first word. Measured on six
# takes (2026-12-01): burst from 40 ms lasting 60 to 110 ms at speech loudness, 240 to 380 ms of near-silence, speech
# from 390 to 530 ms. The gap is what makes the cut safe: a real first word does not stop dead for a quarter second.
ENV_STEP_MS = 10
ENV_SECONDS = 1.2
LOUD_DB = -40.0          # at or above this a 10 ms step counts as sound
QUIET_DB = -45.0         # at or below this it counts as silence
BLIP_LATEST_START_MS = 150
BLIP_LONGEST_MS = 250
BLIP_SHORTEST_GAP_MS = 120
LEAD_IN_MS = 30          # kept before the first word
FADE_IN_MS = 10


def envelope(path: Path, seconds: float = ENV_SECONDS) -> Optional[list[float]]:
    """Loudness (dBFS) of the start of an audio file in 10 ms steps. None when ffmpeg is missing or cannot read it."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    rate = 24000
    try:
        p = procs.run([ffmpeg, "-v", "error", "-i", str(path), "-t", str(seconds), "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"],
                           capture_output=True, timeout=60, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0 or len(p.stdout) < 2:
        return None
    import array
    import math
    samples = array.array("h")
    samples.frombytes(p.stdout[: len(p.stdout) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    win = rate * ENV_STEP_MS // 1000
    out = []
    for i in range(0, len(samples) - win + 1, win):
        rms = math.sqrt(sum(x * x for x in samples[i:i + win]) / win)
        out.append(20 * math.log10(max(rms, 1.0) / 32768.0))
    return out


def find_blip(env: list[float]) -> Optional[int]:
    """Where to cut (ms from the start) to drop an opening blip, or None when the take does not open with one.

    A blip is: sound that begins within the first 150 ms, lasts at most 250 ms, then at least 120 ms without sound
    before speech (two loud steps in a row) begins.
    """
    step = ENV_STEP_MS
    start = next((i for i, db in enumerate(env) if db >= LOUD_DB), None)
    if start is None or start * step > BLIP_LATEST_START_MS:
        return None
    end = next((i for i in range(start, len(env)) if env[i] <= QUIET_DB), None)
    if end is None or (end - start) * step > BLIP_LONGEST_MS:
        return None
    onset = next((i for i in range(end, len(env) - 1) if env[i] >= LOUD_DB and env[i + 1] >= LOUD_DB), None)
    if onset is None or (onset - end) * step < BLIP_SHORTEST_GAP_MS:
        return None
    return max(0, onset * step - LEAD_IN_MS)


def cut_name(src: Path) -> Path:
    """Where a take's trimmed copy goes: beside it as .wav, and never on top of a take that is itself a .wav."""
    return src.with_suffix(".cut.wav" if src.suffix.lower() == ".wav" else ".wav")


def cut_blip(src: Path) -> tuple[Path, Optional[int]]:
    """Remove the opening blip from a take.

    Returns (file to use, ms trimmed). The original is never changed: a trimmed copy is written beside it as .wav.
    (src, 0) = checked, no blip found. (src, None) = could not be checked (no ffmpeg, unreadable audio).
    """
    env = envelope(src)
    if env is None:
        return src, None
    cut = find_blip(env)
    if cut is None or cut <= 0:
        return src, 0
    ffmpeg = shutil.which("ffmpeg")
    dest = cut_name(src)
    tmp = src.with_suffix(".part.wav")
    try:
        p = procs.run([ffmpeg, "-v", "error", "-y", "-i", str(src), "-ss", f"{cut / 1000:.3f}",
                            "-af", f"afade=t=in:st=0:d={FADE_IN_MS / 1000:.3f}", "-c:a", "pcm_s16le", str(tmp)],
                           capture_output=True, timeout=120, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return src, None
    if p.returncode != 0 or not tmp.is_file() or tmp.stat().st_size < 1000:
        tmp.unlink(missing_ok=True)
        return src, None
    tmp.replace(dest)
    return dest, cut


Reserve = Callable[[float], None]


def take(service: Any, text: str, dest: Path, reserve: Reserve, measure: Callable[[Path], Optional[float]] = audio_seconds,
         resume_url: Optional[str] = None) -> dict[str, Any]:
    """Quote, check the limits, buy one take, check it for clipping (one free-standing retry).

    `reserve(credits)` is called right before each purchase; it raises VoiceError when the day's cap would be passed.
    `resume_url` is where a take that was paid for earlier but never arrived is waiting (see TakeNotDownloaded): it is
    fetched first, at no cost, and a take is only bought if Higgsfield says that one is gone.
    Each take then has its opening blip cut (see cut_blip); the length check runs on the trimmed audio.
    Returns {"credits": spent, "seconds": length or None, "note": "" or a warning, "file": the audio to use,
    "trimmed": ms cut from the start, 0 when no blip was found, None when it could not be checked}.
    """
    spent = 0.0
    seconds: Optional[float] = None
    final: Path = dest
    trimmed: Optional[int] = None
    trims = getattr(service, "trim_blip", True)
    fetch = getattr(service, "fetch", None)
    for attempt in (1, 2):
        price = 0.0
        try:
            fetched = False
            if attempt == 1 and resume_url and fetch is not None:
                try:
                    fetch(resume_url, dest)
                    fetched = True
                except TakeGone:
                    pass  # nothing is left of the take that was paid for: it has to be bought again
            if not fetched:
                price = service.quote(text)
                if price > CHUNK_CEILING:
                    raise VoiceError(f"{getattr(service, 'name', 'Higgsfield')} quoted {price:g} credits for one chunk, above the {CHUNK_CEILING:g} credit ceiling. Nothing was spent on it.", retry=False)
                reserve(price)
                service.generate(text, dest)
        except TakeNotDownloaded as e:
            if attempt == 1:
                e.credits = round(price, 3)  # paid, though nothing arrived
                raise
            spent += price
            break  # the retry was paid for but did not arrive: keep the first take, flagged below
        except VoiceError:
            if attempt == 1:
                raise
            break  # the retry could not be bought: keep the first take, flagged below
        spent += price
        if trims:
            cut_name(dest).unlink(missing_ok=True)  # a trimmed copy left by the attempt before this one
        final, trimmed = cut_blip(dest) if trims else (dest, None)
        seconds = measure(final)
        if not clipped(text, seconds):
            # `take_note`: a doubt the service itself has about the take it kept (the local voice's ending checks)
            return {"credits": round(spent, 3), "seconds": seconds, "note": getattr(service, "take_note", "") or "", "file": final, "trimmed": trimmed}
    return {"credits": round(spent, 3), "seconds": seconds, "file": final, "trimmed": trimmed,
            "note": f"Sounds cut short: {seconds:.1f} s for {len(text.split())} words. Listen, then regenerate if needed."}
