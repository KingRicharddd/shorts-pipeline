"""Whose app this is: the few values that belong to one person rather than to the program.

They live in `house.json` beside this file, so a copy handed to someone else differs in that one file and nowhere in
the code: the cloned voices, the channels a new install starts with, the cover's lettering. Everything here is only
a starting value. The voice can be changed in Settings and the channels on the Channels screen, and what is chosen
there is kept in the app's own data, not in this file.

No key, password or token ever goes in house.json: those stay in Windows settings (see openrouter.py and voice.py).

An update replaces this folder with the plain build from GitHub, whose house.json is blank. So the first time an engine
with a filled house.json runs, it keeps a copy in its data folder (`<data>\\house.json`, and the cover's display font in
`<data>\\fonts`), and from then on the copy in the data folder is the one that counts. To change a value later, edit
the copy in the data folder.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from typing import Any, Optional

FILE = Path(__file__).resolve().parent / "house.json"
ELEVEN_MODEL = "eleven_multilingual_v2"   # ElevenLabs' steady long-form model, on every plan
ACCENT = "0xE20A18"

# What an app with no house.json is: nobody's yet.
BLANK: dict[str, Any] = {
    "owner": "",                                        # a first name, shown in the local clone's label
    "brand": "",                                        # the channel's name, shown small in the title bar
    "higgsfield_voice": {"id": "", "name": ""},         # a voice cloned on Higgsfield
    "elevenlabs_voice": {"id": "", "name": "", "model": ELEVEN_MODEL},   # a voice cloned on ElevenLabs
    "channels": [],                                     # [name, @handle, channel id, subscribers as text, "script" or "footage"]
    "cover": {"brush_font": "", "accent": ACCENT},      # a display font file in fonts\ for letters-only cover lines; "" = the clean face
    # The optional free voice made on this PC's graphics card (localvoice.py): where its files are, as full paths.
    "local_voice": {"clones_dir": "", "qwen_python": "", "whisper_python": ""},
}

_house: Optional[dict[str, Any]] = None


def _merged(given: Any) -> dict[str, Any]:
    """BLANK with whatever of `given` has the right shape laid over it: a damaged file never stops the app."""
    out: dict[str, Any] = json.loads(json.dumps(BLANK))
    if not isinstance(given, dict):
        return out
    for key in ("owner", "brand"):
        if isinstance(given.get(key), str):
            out[key] = given[key].strip()[:40]
    for key in ("higgsfield_voice", "elevenlabs_voice", "cover", "local_voice"):
        if isinstance(given.get(key), dict):
            for k in out[key]:
                if isinstance(given[key].get(k), str) and given[key][k].strip():
                    out[key][k] = given[key][k].strip()[:260]
    rows = given.get("channels")
    if isinstance(rows, list):
        out["channels"] = [[str(v) for v in r] for r in rows
                           if isinstance(r, list) and len(r) == 5 and r[4] in ("script", "footage")]
    return out


def data_dir() -> Optional[Path]:
    """The engine's data folder (`--data` on its command line); None for anything else that imports this (the tests,
    the setup check)."""
    try:
        return Path(sys.argv[sys.argv.index("--data") + 1])
    except (ValueError, IndexError):
        return None


def fonts_dir() -> Optional[Path]:
    """Where the owner's own cover font is kept across updates; None outside an engine."""
    d = data_dir()
    return d / "fonts" if d is not None else None


def _read(file: Path) -> Any:
    try:
        return json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _keep(values: dict[str, Any], kept: Path) -> None:
    """Copy a filled house.json and its cover font into the data folder. A failure only means it is tried again next run."""
    try:
        kept.parent.mkdir(parents=True, exist_ok=True)
        font = values["cover"]["brush_font"]
        src = FILE.parent.parent / "fonts" / font
        if font and "/" not in font and "\\" not in font and src.is_file():
            (kept.parent / "fonts").mkdir(exist_ok=True)
            shutil.copyfile(src, kept.parent / "fonts" / font)
        kept.write_text(json.dumps(values, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def get() -> dict[str, Any]:
    """The house values, read once: the copy kept in the data folder if there is one, else the file beside this one
    (which is then kept there, if it says anything)."""
    global _house
    if _house is None:
        d = data_dir()
        kept = d / "house.json" if d is not None else None
        if kept is not None and kept.is_file():
            _house = _merged(_read(kept))
        else:
            _house = _merged(_read(FILE))
            if kept is not None and _house != _merged(None):
                _keep(_house, kept)
    return _house


def use(values: Any) -> None:
    """Replace the house values for this run (the tests, which must not depend on whose copy they run in)."""
    global _house
    _house = _merged(values)
