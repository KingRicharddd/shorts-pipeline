"""A voice clip was changed after the Short was cut: move everything that was timed to the old voice track onto
the new one, without choosing the footage again.

The track is its clips one after the other with pauses between, so the old and the new track line up clip by clip.
`warp` is the map from a time in the old track to the same moment in the new one: straight lines between the
starts and ends of the clips. A shot, a sound or a zoom keeps its place in the words it sat on; a shot inside the
clip that changed gets longer or shorter with it.
"""
from __future__ import annotations

from typing import Any, Callable

from . import edit, footage


def warp(old: list[dict[str, float]], new: list[dict[str, float]], old_end: float, new_end: float) -> Callable[[float], float]:
    """The map from old-track time to new-track time. `old` and `new` are the clips' spans ({"start", "end"}) in the
    two tracks, in the same order; the ends of the tracks map onto each other."""
    xs, ys = [0.0], [0.0]
    for o, n in zip(old, new):
        for k in ("start", "end"):
            x, y = float(o[k]), float(n[k])
            if x > xs[-1] + 1e-6 and y >= ys[-1]:
                xs.append(x)
                ys.append(y)
    if old_end > xs[-1] + 1e-6:
        xs.append(float(old_end))
        ys.append(max(float(new_end), ys[-1]))

    def at(t: float) -> float:
        if t <= 0:
            return 0.0
        for i in range(1, len(xs)):
            if t <= xs[i]:
                return ys[i - 1] + (ys[i] - ys[i - 1]) * (t - xs[i - 1]) / (xs[i] - xs[i - 1])
        return ys[-1]

    return at


def shots(plan: list[dict[str, Any]], at: Callable[[float], float], seconds: float, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[int]]:
    """The shots on the new track, still one after the other and ending where the track ends, each on the footage
    it had. A shot that got longer and would now run over a cut in its footage is slid earlier inside the same
    stretch; when the stretch is too short for it, it stays and its number is in the second list (it needs a look).
    `rows` is the job's table of sources (places.table)."""
    edges = [0.0] + [round(at(float(s["end"])), 3) for s in plan]
    edges[-1] = round(float(seconds), 3)
    out, tight = [], []
    for i, s in enumerate(plan):
        a, b = edges[i], max(edges[i + 1], edges[i] + 0.05)
        edges[i + 1] = b
        new = dict(s, start=a, end=b)
        need, had, src, was = b - a, float(s["end"]) - float(s["start"]), s.get("src"), s.get("at")
        row = rows[src] if isinstance(src, int) and not isinstance(src, bool) and 0 <= src < len(rows) else None
        if row and not s.get("clip") and need > had + 0.02 and isinstance(was, (int, float)):
            run = next(((x, y) for x, y in footage.runs(row) if x - 0.011 <= was < y), None)
            if run and was + need > run[1] + 0.011:
                new["at"] = round(max(run[0], run[1] - need), 2)
                if new["at"] + need > run[1] + 0.011:
                    tight.append(i)
            elif not run and was + need > float(row.get("seconds") or 0.0):
                new["at"] = round(max(0.0, float(row.get("seconds") or 0.0) - need), 2)
        out.append(new)
    out[-1]["end"] = round(float(seconds), 3)
    return out, tight


def plan(p: dict[str, Any], at: Callable[[float], float], seconds: float) -> dict[str, Any]:
    """The edit plan on the new track: every sound and zoom at the same moment of the voice. A transition sits on a
    shot change, which it follows by itself."""
    p = edit.whole(p)
    zooms = [dict(z, t0=round(at(z["t0"]), 3), t1=round(min(seconds, at(z["t1"])), 3)) for z in p["zooms"]]
    return dict(p, sounds=[dict(s, t=round(min(seconds, at(s["t"])), 3)) for s in p["sounds"]],
                zooms=[z for z in zooms if z["t1"] - z["t0"] >= edit.MIN_ZOOM_SECONDS - 1e-9])
