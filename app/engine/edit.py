"""The edit plan: what the user adds to a rendered Short by hand (sounds, zooms, a music bed, a whoosh on cuts).

A plan is plain data, stored on the job and handed to the render. This module only says what a plan may hold:
`clean` checks one that came from the interface and gives back the tidy copy that is stored, `fit` trims a stored
one to the video it is about to be rendered on, and `zoom_at` is the one statement of how each zoom move grows,
which the render's ffmpeg expression (assemble.zoom_exprs) follows and the interface's preview must match.

All times are seconds in the finished video.
"""
from __future__ import annotations

import math
from typing import Any, Callable, Optional

from .errors import ApiError

MAX_SOUNDS = 20
MAX_ZOOMS = 30
MIN_ZOOM_SECONDS = 0.2
ZOOM_MIN, ZOOM_MAX = 1.05, 2.0
GAIN_MIN, GAIN_MAX = -12.0, 12.0
FADE_MAX = 5.0
MAX_S_MIN, MAX_S_MAX = 0.05, 60.0     # the shortest and longest stretch of a sound that `max_s` may keep
MUSIC_START_MAX = 3600.0
ID_CHARS = 40
ALIGNS = ("onset", "peak")
MOVES = ("punch", "hold", "push")
MAX_TRANSITIONS = 80
TRANSITIONS = ("push_left", "push_right", "push_up", "push_down", "fade", "zoom")   # a push is named by the way the picture moves
TRANSITION_MIN, TRANSITION_MAX = 0.1, 0.6   # seconds a transition may last, half before the shot change and half after
MAX_CAPTION_FIXES = 300
CAPTION_TEXT_MAX = 30                  # letters a caption word typed by hand may have
PUNCH_IN = 0.05                        # seconds a punch takes to snap in: 3 frames at 60 fps
EASE = 0.25                            # seconds a hold eases in over, and out over
SLACK = 0.05                           # a time may overshoot the end of the video by this much (rounding in the interface)


def empty() -> dict[str, Any]:
    """The plan of a Short nobody has edited."""
    return {"sounds": [], "zooms": [], "music": {"track": None, "gain_db": 0.0, "start": 0.0, "fade_in": 0.5, "fade_out": 1.5},
            "whoosh_on_cuts": False, "transitions": [], "captions": []}


def whole(plan: Optional[dict[str, Any]]) -> dict[str, Any]:
    """A stored plan with every part this version knows: one saved before transitions existed has none."""
    return dict(plan or empty(), transitions=list((plan or {}).get("transitions") or []), captions=list((plan or {}).get("captions") or []))


def captioned(words: list[dict[str, Any]], fixes: Optional[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """The caption words as they are drawn, with the user's fixes (`captions` in the plan) laid over them. A word is
    known by its voice clip (`c`) and its place in that clip (`w`), so a fix stays on its word when another clip is
    said again. A fix whose word no longer reads as it did when the fix was made (`was`) is left off: the clip was
    given new words, and the fix belonged to the old ones. A hidden word is left out."""
    by = {(f["c"], f["w"]): f for f in fixes or []}
    out = []
    for word in words:
        f = by.get((word.get("c"), word.get("w")))
        if not f or f["was"] != word["text"]:
            out.append(word)
        elif not f["hide"]:
            out.append(dict(word, text=f["text"] if f["text"] is not None else word["text"],
                            stress=f["stress"] if f["stress"] is not None else word.get("stress")))
    return out


def has_audio(plan: Optional[dict[str, Any]]) -> bool:
    """Whether a plan adds anything to the sound: without, the voice track is the audio exactly as before."""
    return bool(plan) and bool(plan["sounds"] or plan["music"]["track"] or plan["whoosh_on_cuts"]
                               or any(t.get("sound") for t in plan.get("transitions") or []))


def _bad(field: str, why: str) -> ApiError:
    return ApiError(400, f"{field}: {why}")


def _number(v: Any, field: str, lo: float, hi: float, unit: str = "") -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not math.isfinite(v)):
        raise _bad(field, "this must be a number.")
    if not lo <= v <= hi:  # checked before it is made a float: a whole number of 400 digits cannot be one (it was a crash, not a refusal)
        raise _bad(field, f"this must be from {lo:g} to {hi:g}{unit}.")
    return round(float(v), 3)


def _id(v: Any, field: str, seen: set[str]) -> str:
    if not isinstance(v, str) or not v.strip() or len(v) > ID_CHARS or any(ord(c) < 32 for c in v):
        raise _bad(field, f"this must be a short name of up to {ID_CHARS} characters.")
    if v in seen:
        raise _bad(field, f"\"{v}\" is used twice.")
    seen.add(v)
    return v


def _rows(v: Any, field: str, most: int, what: str) -> list[dict[str, Any]]:
    if not isinstance(v, list):
        raise _bad(field, "this must be a list.")
    if len(v) > most:
        raise _bad(field, f"a Short can have at most {most} {what}.")
    for i, row in enumerate(v):
        if not isinstance(row, dict):
            raise _bad(f"{field}[{i}]", "this must be a group of settings.")
    return v


def clean(raw: Any, seconds: float, sound_ok: Callable[[str], bool], track_seconds: Callable[[str], Optional[float]],
          shots: Optional[int] = None) -> dict[str, Any]:
    """Check a plan from the interface against every limit and give back the tidy copy to store.

    `shots` is how many shots the Short has: a transition sits on the change to shot `cut` (counted from 0), so
    `cut` runs from 1 to the last shot. A plan without `transitions` (an older screen) has none.

    `seconds` is the video's length. `sound_ok(id)` says whether a sound is in the library; `track_seconds(id)` gives
    a music track's length, or None when there is no such track. Raises ApiError(400) naming the field in plain
    words. Fields this version does not know are left out, sounds are put in time order and so are zooms.
    """
    if not isinstance(raw, dict):
        raise ApiError(400, "The edit must be a group of settings.")
    for key in ("sounds", "zooms", "music", "whoosh_on_cuts"):
        if key not in raw:
            raise _bad(key, "this is missing.")
    end = seconds + SLACK
    long = f" (the video is {seconds:.1f} s long)"
    sounds: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, s in enumerate(_rows(raw["sounds"], "sounds", MAX_SOUNDS, "sounds")):
        at = f"sounds[{i}]"
        sound = s.get("sound")
        if not isinstance(sound, str) or not sound:
            raise _bad(f"{at}.sound", "pick a sound from the library.")
        if not sound_ok(sound):
            raise _bad(f"{at}.sound", "that sound is no longer in the library. Pick another.")
        if s.get("align") not in ALIGNS:
            raise _bad(f"{at}.align", "this must be onset or peak.")
        max_s = s.get("max_s")
        sounds.append({"id": _id(s.get("id"), f"{at}.id", seen), "sound": sound,
                       "t": min(seconds, _number(s.get("t"), f"{at}.t", 0.0, end, " s" + long)), "align": s["align"],
                       "gain_db": _number(s.get("gain_db"), f"{at}.gain_db", GAIN_MIN, GAIN_MAX, " dB"),
                       "max_s": None if max_s is None else _number(max_s, f"{at}.max_s", MAX_S_MIN, MAX_S_MAX, " s")})
    zooms: list[dict[str, Any]] = []
    seen = set()
    for i, z in enumerate(_rows(raw["zooms"], "zooms", MAX_ZOOMS, "zooms")):
        at = f"zooms[{i}]"
        t0 = _number(z.get("t0"), f"{at}.t0", 0.0, end, " s" + long)
        t1 = min(seconds, _number(z.get("t1"), f"{at}.t1", 0.0, end, " s" + long))
        if t1 - t0 < MIN_ZOOM_SECONDS - 1e-9:
            raise _bad(at, f"a zoom must last at least {MIN_ZOOM_SECONDS:g} s.")
        if z.get("move") not in MOVES:
            raise _bad(f"{at}.move", "this must be punch, hold or push.")
        zooms.append({"id": _id(z.get("id"), f"{at}.id", seen), "t0": t0, "t1": round(t1, 3),
                      "amount": _number(z.get("amount"), f"{at}.amount", ZOOM_MIN, ZOOM_MAX),
                      "x": _number(z.get("x"), f"{at}.x", 0.0, 1.0), "y": _number(z.get("y"), f"{at}.y", 0.0, 1.0), "move": z["move"]})
    zooms.sort(key=lambda z: z["t0"])
    for a, b in zip(zooms, zooms[1:]):
        if b["t0"] < a["t1"] - 1e-9:
            raise _bad("zooms", f"two zooms overlap ({a['t0']:g} to {a['t1']:g} s and {b['t0']:g} to {b['t1']:g} s).")
    m = raw["music"]
    if not isinstance(m, dict):
        raise _bad("music", "this must be a group of settings.")
    track = m.get("track")
    length: Optional[float] = None
    if track is not None:
        if not isinstance(track, str) or not track:
            raise _bad("music.track", "pick a track from the music folder, or none.")
        length = track_seconds(track)
        if length is None:
            raise _bad("music.track", "that track is no longer in the music folder. Pick another, or none.")
    music = {"track": track, "gain_db": _number(m.get("gain_db"), "music.gain_db", GAIN_MIN, GAIN_MAX, " dB"),
             "start": _number(m.get("start"), "music.start", 0.0, MUSIC_START_MAX, " s"),
             "fade_in": _number(m.get("fade_in"), "music.fade_in", 0.0, FADE_MAX, " s"),
             "fade_out": _number(m.get("fade_out"), "music.fade_out", 0.0, FADE_MAX, " s")}
    if length and music["start"] >= length:
        raise _bad("music.start", f"the track is only {length:.1f} s long.")
    if not isinstance(raw["whoosh_on_cuts"], bool):
        raise _bad("whoosh_on_cuts", "this must be true or false.")
    moves: list[dict[str, Any]] = []
    seen, cuts = set(), set()
    for i, t in enumerate(_rows(raw.get("transitions") or [], "transitions", MAX_TRANSITIONS, "transitions")):
        at = f"transitions[{i}]"
        cut = t.get("cut")
        if isinstance(cut, bool) or not isinstance(cut, int) or cut < 1 or (shots is not None and cut >= shots):
            raise _bad(f"{at}.cut", "this must be a shot change of this Short.")
        if cut in cuts:
            raise _bad(f"{at}.cut", f"the change to shot {cut + 1} has two transitions.")
        cuts.add(cut)
        if t.get("kind") not in TRANSITIONS:
            raise _bad(f"{at}.kind", "this must be a push, a fade or a zoom.")
        if not isinstance(t.get("blur"), bool):
            raise _bad(f"{at}.blur", "this must be true or false.")
        sound = t.get("sound")
        if sound is not None:
            if not isinstance(sound, str) or not sound:
                raise _bad(f"{at}.sound", "pick a sound from the library, or none.")
            if not sound_ok(sound):
                raise _bad(f"{at}.sound", "that sound is no longer in the library. Pick another, or none.")
        moves.append({"id": _id(t.get("id"), f"{at}.id", seen), "cut": cut, "kind": t["kind"],
                      "seconds": _number(t.get("seconds"), f"{at}.seconds", TRANSITION_MIN, TRANSITION_MAX, " s"), "blur": t["blur"],
                      "sound": sound, "gain_db": _number(t.get("gain_db"), f"{at}.gain_db", GAIN_MIN, GAIN_MAX, " dB")})
    fixes: list[dict[str, Any]] = []
    places: set[tuple[int, int]] = set()
    for i, f in enumerate(_rows(raw.get("captions") or [], "captions", MAX_CAPTION_FIXES, "caption fixes")):
        at = f"captions[{i}]"
        c, w = f.get("c"), f.get("w")
        if any(isinstance(v, bool) or not isinstance(v, int) or not 0 <= v < 100000 for v in (c, w)):
            raise _bad(at, "this must name a caption word.")
        if (c, w) in places:
            raise _bad(at, "that word is fixed twice.")
        places.add((c, w))
        was, text, stress = f.get("was"), f.get("text"), f.get("stress")
        if not isinstance(was, str) or not was or len(was) > 200:
            raise _bad(f"{at}.was", "this must be the word as it was.")
        if text is not None:
            if not isinstance(text, str) or not text.strip() or len(text.strip()) > CAPTION_TEXT_MAX or any(ord(ch) < 32 for ch in text):
                raise _bad(f"{at}.text", f"a caption word is 1 to {CAPTION_TEXT_MAX} letters.")
            text = text.strip()
        if stress is not None and not isinstance(stress, bool):
            raise _bad(f"{at}.stress", "this must be true, false or left alone.")
        if not isinstance(f.get("hide"), bool):
            raise _bad(f"{at}.hide", "this must be true or false.")
        if text is None and stress is None and not f["hide"]:
            continue   # a fix that changes nothing is not kept
        fixes.append({"c": c, "w": w, "was": was, "text": text, "stress": stress, "hide": f["hide"]})
    return {"sounds": sorted(sounds, key=lambda s: s["t"]), "zooms": zooms, "music": music, "whoosh_on_cuts": raw["whoosh_on_cuts"],
            "transitions": sorted(moves, key=lambda t: t["cut"]), "captions": sorted(fixes, key=lambda f: (f["c"], f["w"]))}


def fit(plan: Optional[dict[str, Any]], seconds: float, shots: Optional[int] = None) -> dict[str, Any]:
    """A stored plan made safe to render on a video of `seconds` with `shots` shots: a voice track rebuilt since the
    plan was saved may have made the video shorter, so sounds past the end are dropped and zooms are cut off at it,
    and a transition on a shot change the Short no longer has is dropped."""
    plan = plan or empty()
    zooms = [dict(z, t1=min(z["t1"], seconds)) for z in plan["zooms"] if min(z["t1"], seconds) - z["t0"] >= MIN_ZOOM_SECONDS - 1e-9]
    return {"sounds": [dict(s) for s in plan["sounds"] if s["t"] <= seconds], "zooms": zooms,
            "music": dict(plan["music"]), "whoosh_on_cuts": bool(plan["whoosh_on_cuts"]),
            "transitions": [dict(t) for t in plan.get("transitions") or [] if shots is None or 0 < t["cut"] < shots],
            "captions": [dict(f) for f in plan.get("captions") or []]}


def smooth(u: float) -> float:
    """The ease of a hold: slow, fast, slow."""
    u = min(1.0, max(0.0, u))
    return u * u * (3.0 - 2.0 * u)


def zoom_at(z: dict[str, Any], t: float) -> float:
    """How far the game picture is zoomed by zoom `z` at time `t` (1.0 = not at all).

    punch: up to `amount` in the first PUNCH_IN seconds in a straight line, held to t1, then straight back to 1.
    hold:  eased (smooth) up to `amount` over the first EASE seconds, held, eased back over the last EASE seconds;
           a hold shorter than twice EASE eases for half its length each way.
    push:  a straight line from 1.0 at t0 to `amount` at t1, then straight back to 1.
    (x, y) is the middle of what the zoomed picture shows, as a share of the game picture, pushed back inside where
    it nears an edge, so the picture always covers its area (`zoom_window`).
    """
    t0, t1, more = z["t0"], z["t1"], z["amount"] - 1.0
    if not t0 <= t < t1:
        return 1.0
    if z["move"] == "push":
        return 1.0 + more * (t - t0) / (t1 - t0)
    if z["move"] == "punch":
        return 1.0 + more * min(1.0, (t - t0) / min(PUNCH_IN, t1 - t0))
    ease = min(EASE, (t1 - t0) / 2)
    return 1.0 + more * (smooth((t - t0) / ease) if t < t0 + ease else smooth((t1 - t) / ease) if t > t1 - ease else 1.0)


def zoom_window(amount: float, x: float, y: float) -> tuple[float, float]:
    """The left and top edge of what a picture zoomed by `amount` and aimed at (x, y) shows, as shares of the whole
    picture: the window is 1/amount wide and high, centred on the aim and kept inside the picture."""
    side = 1.0 / amount
    return round(min(max(x - side / 2, 0.0), 1.0 - side), 4), round(min(max(y - side / 2, 0.0), 1.0 - side), 4)
