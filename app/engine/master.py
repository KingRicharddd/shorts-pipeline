"""The real Master stage: turn a job's separate voice takes into one finished voice track.

Runs on this PC with ffmpeg. No paid service, no credits.

  1. Each take has the dead air at its two ends trimmed back to a short even margin, and is converted to 48 kHz mono.
  2. The takes are joined in order with a set pause between beats. Where each chunk sits in the track is recorded,
     because the Shot plan times visuals to it.
  3. The track is levelled to the house target (-14 LUFS, true peak under -1 dB) with ffmpeg's two-pass loudnorm.
  4. The result is measured, not assumed. Outside tolerance it gets one corrective pass, then the build fails
     with the numbers.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import wave
from pathlib import Path
from typing import Any, Optional

from . import procs
from .errors import Failure

RATE = 48000
TARGET_LUFS = -14.0
PEAK_CEILING = -1.0       # dBTP
LUFS_TOLERANCE = 0.7      # how far from the target a finished track may land
PEAK_TOLERANCE = 0.3      # how far above the ceiling a measured peak may read before it counts as a miss
DEFAULT_PAUSE = 0.25      # seconds of silence between beats
PAUSE_MIN, PAUSE_MAX = 0.0, 1.0
EDGE_DB = -45             # quieter than this at a take's ends is dead air
HEAD_MARGIN = 0.03        # seconds kept before the first sound of a take
TAIL_MARGIN = 0.08        # seconds kept after the last sound of a take (word endings fade slowly)
MIN_TAKE_SECONDS = 0.2
# A played clip (clips.py) sits in the track between the takes, with its own sound. It is set to the loudness of the
# voice around it, a touch under, so it reads as a cut-away and never jumps out, and its two ends are faded.
CLIP_UNDER = 1.0          # LU under the voice
CLIP_FADE = 0.06          # seconds, at each end
CLIP_GAIN_MAX = 20.0      # dB either way; a clip that would need more is left at the limit
# A clip brings music, crowds and laughter, whose peaks grow more than a lone voice's when the video's sound is
# encoded (a track at -1.0 dB read -0.6 dBTP in the finished file, 2026-12-02). A track with a clip is therefore held
# a decibel lower, so the finished file stays under the -1 dB ceiling.
CLIP_TRACK_PEAK = PEAK_CEILING - 1.0


class MasterError(Failure):
    """The track could not be built. The message is plain words, shown to the user as is. `retry` (errors.Failure) is
    False when building it again cannot help: ffmpeg is not there, or a take is missing or unusable and has to be
    regenerated."""


def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise MasterError("ffmpeg is not installed on this PC, so the voice track cannot be built.", retry=False)
    return exe


def _run(args: list[str], timeout: float = 300) -> subprocess.CompletedProcess:
    try:
        return procs.run([_ffmpeg(), "-hide_banner", "-nostdin", *args], capture_output=True, timeout=timeout, text=True,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise MasterError("ffmpeg took too long building the voice track.") from None
    except OSError:
        raise MasterError("ffmpeg could not be started.", retry=False) from None


def prepare_take(src: Path, dest: Path) -> float:
    """Trim the dead air at both ends of one take and write it as 48 kHz mono WAV. Returns its length in seconds."""
    edge = (f"silenceremove=start_periods=1:start_duration=0:start_threshold={EDGE_DB}dB:start_silence={{keep}}")
    chain = ",".join([edge.format(keep=HEAD_MARGIN), "areverse", edge.format(keep=TAIL_MARGIN), "areverse"])
    p = _run(["-v", "error", "-y", "-i", str(src), "-af", chain, "-ac", "1", "-ar", str(RATE), "-c:a", "pcm_s16le", str(dest)])
    if p.returncode != 0 or not dest.is_file():
        raise MasterError(f"A voice take could not be read ({src.name}). Regenerate that chunk.", retry=False)
    with wave.open(str(dest), "rb") as w:
        seconds = w.getnframes() / float(w.getframerate())
    if seconds < MIN_TAKE_SECONDS:
        raise MasterError(f"A voice take is silent or nearly empty ({src.name}). Regenerate that chunk.", retry=False)
    return seconds


def loudness_of(path: Path) -> Optional[float]:
    """A file's loudness (LUFS), or None when it is too short or too quiet to say."""
    try:
        got = measure(path)["lufs"]
    except MasterError:
        return None
    return got if got > -60 else None


def prepare_clip(src: Path, dest: Path, voice_lufs: Optional[float]) -> float:
    """One played clip for the track: 48 kHz mono, set CLIP_UNDER below the voice's loudness, faded at both ends,
    its peaks held. Returns its length in seconds. Nothing is trimmed off it: its length is the picture's length."""
    plain = dest.with_name(dest.stem + "_plain.wav")
    p = _run(["-v", "error", "-y", "-i", str(src), "-vn", "-ac", "1", "-ar", str(RATE), "-c:a", "pcm_s16le", str(plain)])
    if p.returncode != 0 or not plain.is_file():
        raise MasterError(f"A clip's sound could not be read ({src.name}).")
    with wave.open(str(plain), "rb") as w:
        seconds = w.getnframes() / float(w.getframerate())
    if seconds < MIN_TAKE_SECONDS:
        raise MasterError(f"A clip's sound is empty ({src.name}).", retry=False)
    own = loudness_of(plain)
    gain = max(-CLIP_GAIN_MAX, min(CLIP_GAIN_MAX, voice_lufs - CLIP_UNDER - own)) if own is not None and voice_lufs is not None else 0.0
    fade = min(CLIP_FADE, seconds / 4)
    limit = 10 ** ((PEAK_CEILING - 0.5) / 20)
    chain = f"volume={gain:.2f}dB,alimiter=limit={limit:.4f}:level=false,afade=t=in:d={fade:.3f},afade=t=out:st={seconds - fade:.3f}:d={fade:.3f}"
    p = _run(["-v", "error", "-y", "-i", str(plain), "-af", chain, "-ac", "1", "-ar", str(RATE), "-c:a", "pcm_s16le", str(dest)])
    plain.unlink(missing_ok=True)
    if p.returncode != 0 or not dest.is_file():
        raise MasterError(f"A clip's sound could not be levelled ({src.name}).")
    return seconds


def join(parts: list[Path], dest: Path, pause: float) -> list[dict[str, float]]:
    """Join prepared takes with `pause` seconds between them. Returns each one's start and end in the joined track."""
    gap = b"\x00\x00" * int(round(pause * RATE))
    spans: list[dict[str, float]] = []
    frames_done = 0
    with wave.open(str(dest), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        for i, part in enumerate(parts):
            if i:
                out.writeframes(gap)
                frames_done += len(gap) // 2
            with wave.open(str(part), "rb") as w:
                n = w.getnframes()
                out.writeframes(w.readframes(n))
            spans.append({"start": round(frames_done / RATE, 3), "end": round((frames_done + n) / RATE, 3)})
            frames_done += n
    return spans


def measure(path: Path) -> dict[str, float]:
    """Integrated loudness (LUFS), true peak (dBTP) and length of a file, as ffmpeg's EBU R128 meter reads it."""
    p = _run(["-v", "info", "-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"])
    summary = p.stderr[p.stderr.rfind("Summary:"):] if "Summary:" in p.stderr else ""
    loud = re.search(r"I:\s*(-?[\d.]+)\s*LUFS", summary)
    peak = re.search(r"Peak:\s*(-?[\d.]+|-inf)\s*dBFS", summary)
    if p.returncode != 0 or not loud or not peak:
        raise MasterError("The finished track's loudness could not be measured.")
    with wave.open(str(path), "rb") as w:
        seconds = w.getnframes() / float(w.getframerate())
    return {"lufs": round(float(loud.group(1)), 1), "peak": round(float(peak.group(1)) if peak.group(1) != "-inf" else -99.0, 1),
            "seconds": round(seconds, 2)}


def _loudnorm(src: Path, dest: Path) -> None:
    """Two-pass loudnorm to the house target: measure, then apply one even gain (it only compresses if the peak forces it)."""
    spec = f"loudnorm=I={TARGET_LUFS}:TP={PEAK_CEILING}:LRA=11"
    first = _run(["-v", "info", "-i", str(src), "-af", spec + ":print_format=json", "-f", "null", "-"])
    blob = first.stderr[first.stderr.rfind("{"):first.stderr.rfind("}") + 1]
    try:
        m = json.loads(blob)
        got = {k: float(m[k]) for k in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")}
    except (ValueError, KeyError, TypeError):
        raise MasterError("The voice track's loudness could not be analysed.") from None
    second = spec + (f":measured_I={got['input_i']}:measured_TP={got['input_tp']}:measured_LRA={got['input_lra']}"
                     f":measured_thresh={got['input_thresh']}:offset={got['target_offset']}:linear=true")
    p = _run(["-v", "error", "-y", "-i", str(src), "-af", second, "-ac", "1", "-ar", str(RATE), "-c:a", "pcm_s16le", str(dest)])
    if p.returncode != 0 or not dest.is_file():
        raise MasterError("The voice track could not be levelled.")


def _nudge(src: Path, dest: Path, gain_db: float) -> None:
    """Corrective pass: a fixed gain, then a limiter holding the peak ceiling."""
    limit = 10 ** ((PEAK_CEILING - 0.2) / 20)
    p = _run(["-v", "error", "-y", "-i", str(src), "-af", f"volume={gain_db:.2f}dB,alimiter=limit={limit:.4f}:level=false",
              "-ac", "1", "-ar", str(RATE), "-c:a", "pcm_s16le", str(dest)])
    if p.returncode != 0 or not dest.is_file():
        raise MasterError("The voice track could not be levelled.")


def in_tolerance(m: dict[str, float]) -> bool:
    return abs(m["lufs"] - TARGET_LUFS) <= LUFS_TOLERANCE and m["peak"] <= PEAK_CEILING + PEAK_TOLERANCE


def build(takes: list[Path], dest: Path, pause: float = DEFAULT_PAUSE, clips: Optional[set[int]] = None) -> dict[str, Any]:
    """Build the finished track at `dest` from the takes, in order.

    `clips` names the takes (by position) that are not the voice but a played clip's own sound: those are levelled
    to the voice and faded instead of trimmed (`prepare_clip`), and sit in the track where they fall.
    Returns {"lufs", "peak", "seconds", "pause", "passes", "spans": [{"start", "end"} per take]}.
    """
    clips = clips or set()
    if not takes:
        raise MasterError("There are no voice takes to build a track from.", retry=False)
    work = dest.parent / (dest.stem + "_work")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    try:
        parts = []
        for i, t in enumerate(takes):
            if not t.is_file():
                raise MasterError(f"The audio for chunk {i + 1} is missing. Regenerate that chunk.", retry=False)
            part = work / f"part{i:02d}.wav"
            if i not in clips:
                prepare_take(t, part)
            parts.append(part)
        if clips:  # the clips are set against the voice as it is before the whole track is levelled
            said = [p for i, p in enumerate(parts) if i not in clips]
            voice_lufs = None
            if said:
                join(said, work / "voice_only.wav", pause)
                voice_lufs = loudness_of(work / "voice_only.wav")
            for i in sorted(clips):
                prepare_clip(takes[i], parts[i], voice_lufs)
        joined = work / "joined.wav"
        spans = join(parts, joined, pause)
        levelled = work / "levelled.wav"
        _loudnorm(joined, levelled)
        got = measure(levelled)
        passes = 1
        if not in_tolerance(got):
            fixed = work / "fixed.wav"
            _nudge(levelled, fixed, TARGET_LUFS - got["lufs"])
            levelled, got, passes = fixed, measure(fixed), 2
            if not in_tolerance(got):
                raise MasterError(f"The voice track would not level: it measures {got['lufs']} LUFS with a {got['peak']} dB peak "
                                  f"(target {TARGET_LUFS:g} LUFS, peak under {PEAK_CEILING:g} dB).")
        if clips and got["peak"] > CLIP_TRACK_PEAK:
            held = work / "held.wav"
            p = _run(["-v", "error", "-y", "-i", str(levelled), "-af", f"alimiter=limit={10 ** (CLIP_TRACK_PEAK / 20):.4f}:level=false",
                      "-ac", "1", "-ar", str(RATE), "-c:a", "pcm_s16le", str(held)])
            if p.returncode != 0 or not held.is_file():
                raise MasterError("The voice track could not be levelled.")
            levelled, got, passes = held, measure(held), passes + 1
            if not in_tolerance(got):
                raise MasterError(f"The voice track would not level: it measures {got['lufs']} LUFS with a {got['peak']} dB peak "
                                  f"(target {TARGET_LUFS:g} LUFS, peak under {PEAK_CEILING:g} dB).")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".part.wav")
        shutil.copyfile(levelled, tmp)
        tmp.replace(dest)
        return dict(got, pause=pause, passes=passes, spans=spans)
    finally:
        shutil.rmtree(work, ignore_errors=True)
