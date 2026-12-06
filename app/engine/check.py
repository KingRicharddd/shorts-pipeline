"""The setup check: is everything this app needs on this PC and answering?

    python -m engine.check

Run it from the folder that holds `engine` (a working copy's `app\\`, or an installed app's `resources\\`, with the
python in `resources\\python`). It prints one line per thing: OK, MISSING or PROBLEM, and for anything not OK the one
step that cures it. It spends nothing: every question it asks a service is a free one. No key is ever printed.

Exit code 0 when a Short can be made from start to finish (the two programs, the OpenRouter key, and one voice that
works); 1 otherwise.
"""
from __future__ import annotations

import json
import shutil
import sys
import urllib.error
import urllib.request
from typing import Callable

from . import house, openrouter, voice

OK, MISSING, PROBLEM, SKIP = "OK", "MISSING", "PROBLEM", "NOT SET UP"
KEY_INFO = "https://openrouter.ai/api/v1/key"   # what a key is and has spent: a free question


def _program(name: str, cure: str) -> tuple[str, str]:
    exe = shutil.which(name)
    return (OK, exe) if exe else (MISSING, cure)


def _openrouter() -> tuple[str, str]:
    try:
        k = openrouter.key()
    except openrouter.ModelError:
        return MISSING, "No OPENROUTER_API_KEY in the Windows user settings. Make a key at openrouter.ai/keys, set it, then open a NEW terminal."
    try:
        with urllib.request.urlopen(urllib.request.Request(KEY_INFO, headers={"Authorization": "Bearer " + k}), timeout=30) as r:
            data = (json.loads(r.read()) or {}).get("data") or {}
    except urllib.error.HTTPError as e:
        return PROBLEM, ("OpenRouter rejected the key: make a new one at openrouter.ai/keys and set it again." if e.code in (401, 403)
                         else f"OpenRouter answered {e.code}. Try again in a minute.")
    except (OSError, ValueError):
        return PROBLEM, "OpenRouter could not be reached. Check the internet connection."
    left = data.get("limit_remaining")
    return OK, "the key works" + (f"; ${left:.2f} left on this key's limit" if isinstance(left, (int, float)) and not isinstance(left, bool) else "")


def _elevenlabs() -> tuple[str, str]:
    try:
        voice.eleven_key()
    except voice.VoiceError:
        return SKIP, "No ELEVENLABS_API_KEY in the Windows user settings (only needed for the ElevenLabs voice)."
    s = voice.ElevenLabs()
    try:
        left, voices = s.balance(), s.voices()
    except voice.VoiceError as e:
        return PROBLEM, str(e)
    said = f"the key works; {left:g} thousand characters left; {len(voices)} voices on the account"
    if s.voice_id and s.voice_id not in {i for i, _ in voices}:
        return PROBLEM, said + f". But the voice ID in house.json ({s.voice_id}) is not one of them."
    return OK, said


def _higgsfield() -> tuple[str, str]:
    try:
        voice.find_program()
    except voice.VoiceError:
        return SKIP, "The Higgsfield tool is not installed (only needed for the Higgsfield voice; without it cover pictures are bought through OpenRouter): npm install -g @higgsfield/cli"
    try:
        left = voice.Higgsfield().balance()
    except voice.VoiceError as e:
        return PROBLEM, str(e)
    return OK, "signed in" + (f"; {left:g} credits" if left is not None else "")


def main() -> int:
    mine = house.get()
    checks: list[tuple[str, bool, Callable[[], tuple[str, str]]]] = [
        ("ffmpeg (renders the video)", True, lambda: _program("ffmpeg", "Install it: winget install Gyan.FFmpeg   then open a NEW terminal.")),
        ("ffprobe (measures audio and video)", True, lambda: _program("ffprobe", "It comes with ffmpeg: winget install Gyan.FFmpeg")),
        ("yt-dlp (finds and fetches footage)", True, lambda: _program("yt-dlp", "Install it: winget install yt-dlp.yt-dlp   then open a NEW terminal.")),
        ("OpenRouter (writes the scripts; makes covers when there is no Higgsfield)", True, _openrouter),
        ("ElevenLabs (voice)", False, _elevenlabs),
        ("Higgsfield (voice, and covers when installed)", False, _higgsfield),
    ]
    results = []
    for what, needed, ask in checks:
        try:
            state, said = ask()
        except Exception as e:  # a check must never take the others down with it
            state, said = PROBLEM, f"{type(e).__name__}: {e}"
        results.append((what, needed, state))
        print(f"[{state}] {what}: {said}")
    voices = [s for w, _, s in results if not _]
    have_voice = OK in voices
    print(f"[{OK if have_voice else MISSING}] A voice service: " + ("at least one answers." if have_voice else
          "neither ElevenLabs nor Higgsfield is ready. Set up one of them (SETUP.md, step 5)."))
    hf = next(s for w, _, s in results if w.startswith("Higgsfield"))
    print("[INFO] Cover pictures are made by: " + ("OpenRouter (GPT Image 2; words are drawn on top of the picture)" if hf == SKIP
          else "Higgsfield (GPT Image 2; words go behind the subject)"))
    for label, key in (("Higgsfield", "higgsfield_voice"), ("ElevenLabs", "elevenlabs_voice")):
        print(f"[INFO] {label} voice ID this copy starts with: {'set' if mine[key]['id'] else 'none (paste yours in Settings, under Voice)'}")
    print(f"[INFO] Channels a new install starts with: {len(mine['channels'])}")
    ready = have_voice and all(s == OK for _, needed, s in results if needed)
    print("\nREADY: a Short can be made from start to finish." if ready else "\nNOT READY: fix the lines above that are not OK, top to bottom, then run this again.")
    return 0 if ready else 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass
    sys.exit(main())
