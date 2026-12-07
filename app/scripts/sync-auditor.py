"""Refresh the engine's copy of the AI Auditor's linter from the skill it belongs to.

The skill is the one place the linter and its patterns are edited:

    %USERPROFILE%\\.claude\\skills\\ai-auditor\\lint\\audit_lint.py
    %USERPROFILE%\\.claude\\skills\\ai-auditor\\lint\\patterns.json

The engine cannot read a skill folder (and a copy of the app on someone else's PC has none), so it carries its own
copy: engine\\audit_lint.py and engine\\audit_patterns.json, byte for byte. Run this after the skill's linter changes:

    python scripts\\sync-auditor.py           copy what differs, say what changed
    python scripts\\sync-auditor.py --check   change nothing; exit 1 if the copies differ

On a PC without the skill it says so and changes nothing. The engine's tests fail when the copies have drifted
(engine\\tests\\test_audit.py), on any PC that has the skill.
"""
from __future__ import annotations

import sys
from pathlib import Path

SKILL = Path.home() / ".claude" / "skills" / "ai-auditor" / "lint"
ENGINE = Path(__file__).resolve().parent.parent / "engine"
PAIRS = [(SKILL / "audit_lint.py", ENGINE / "audit_lint.py"), (SKILL / "patterns.json", ENGINE / "audit_patterns.json")]


def main() -> int:
    check = "--check" in sys.argv[1:]
    if not SKILL.is_dir():
        print(f"No AI Auditor skill on this PC ({SKILL}). The engine's copy is left as it is.")
        return 0
    differ = 0
    for src, dst in PAIRS:
        new = src.read_bytes()
        if dst.is_file() and dst.read_bytes() == new:
            print(f"same     {dst.name}")
            continue
        differ += 1
        if check:
            print(f"DIFFERS  {dst.name}")
        else:
            dst.write_bytes(new)
            print(f"copied   {dst.name}")
    return 1 if check and differ else 0


if __name__ == "__main__":
    sys.exit(main())
