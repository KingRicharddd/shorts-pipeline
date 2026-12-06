"""Frosted glass behind the app window on Windows 10 and 11.

Electron can make a window see-through but cannot blur what is behind it on Windows 10, and a see-through window
with no blur is unreadable over a busy desktop. Windows itself can blur behind any window (the same call the Start
menu and taskbar use), so the shell runs this once per window:

    python -m engine.winblur <window handle> [acrylic|blur|off]

Then it reads further modes from stdin, one per line, until stdin closes. The shell uses that to drop to the light
`blur` while the window is being dragged or resized (the strong `acrylic` blur makes Windows 10 drag windows slowly)
and back to `acrylic` when it lands. The setting belongs to the window, so it stays after this program exits.
"""
from __future__ import annotations

import ctypes
import sys

WCA_ACCENT_POLICY = 19
MODES = {"off": 0, "blur": 3, "acrylic": 4}
# Tint laid over the blur, as AABBGGRR: a dark warm near-black, mostly see-through. Acrylic needs a non-zero alpha.
TINT = 0x4008070B


class AccentPolicy(ctypes.Structure):
    _fields_ = [("state", ctypes.c_int), ("flags", ctypes.c_int), ("color", ctypes.c_uint), ("animation", ctypes.c_int)]


class CompositionData(ctypes.Structure):
    _fields_ = [("attribute", ctypes.c_int), ("data", ctypes.c_void_p), ("size", ctypes.c_size_t)]


def apply(hwnd: int, mode: str) -> bool:
    """Set the blur mode on a window. False when Windows refuses (not a window, or a Windows too old to know the call)."""
    accent = AccentPolicy(MODES[mode], 2, TINT, 0)
    data = CompositionData(WCA_ACCENT_POLICY, ctypes.cast(ctypes.pointer(accent), ctypes.c_void_p), ctypes.sizeof(accent))
    try:
        fn = ctypes.windll.user32.SetWindowCompositionAttribute
    except AttributeError:
        return False
    fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(CompositionData)]
    fn.restype = ctypes.c_int
    return bool(fn(ctypes.c_void_p(hwnd), ctypes.byref(data)))


def main(argv: list[str]) -> int:
    if len(argv) < 2 or not argv[1].isdigit() or (len(argv) > 2 and argv[2] not in MODES):
        print("usage: python -m engine.winblur <window handle> [acrylic|blur|off]", file=sys.stderr)
        return 2
    hwnd = int(argv[1])
    if not apply(hwnd, argv[2] if len(argv) > 2 else "acrylic"):
        return 1
    for line in sys.stdin:
        mode = line.strip()
        if mode in MODES:
            apply(hwnd, mode)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
