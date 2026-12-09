"""The editor: the edit plan and its limits, the sound library, zooms and the sound mix in the render, moving a shot's
footage, rendering again from Review, and every route the editing screen uses.

Nothing here reaches a paid or outside service. The render and measuring tests build their own clips and sounds and
need ffmpeg.
"""
from __future__ import annotations

import copy
import http.client
import json
import math
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

from engine import assemble, edit, footage, places, procs, sfx
from engine.errors import ApiError, EngineStopping, JobCancelled
from engine.scheduler import OLD_JOB, RENDERING
from engine.voice import envelope

from .helpers import TOKEN, jobs_by, wait_until
from .test_blip import write_wav
from .test_final import FinalStages, clip
from .test_master import HAVE_FFMPEG

HAVE = HAVE_FFMPEG and bool(shutil.which("ffprobe"))


def good_plan() -> dict:
    return {"sounds": [{"id": "s1", "sound": "boom", "t": 1.5, "align": "onset", "gain_db": 0, "max_s": None}],
            "zooms": [{"id": "z1", "t0": 1.0, "t1": 2.0, "amount": 1.3, "x": 0.5, "y": 0.5, "move": "hold"}],
            "music": {"track": "song", "gain_db": -3, "start": 4, "fade_in": 0.5, "fade_out": 1.5}, "whoosh_on_cuts": True}


def clean(plan, seconds: float = 10.0):
    return edit.clean(plan, seconds, lambda sid: sid in ("boom", "pop"), lambda tid: 30.0 if tid == "song" else None)


def burst(path: Path, lead: float = 0.1, seconds: float = 0.3, amp: float = 0.8, tail: float = 0.1, rate: int = 48000, hz: float = 1000.0) -> Path:
    """A sound effect: silence, a tone that starts dead on `lead` and fades away, silence."""
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = bytearray()
    for n in range(int((lead + seconds + tail) * rate)):
        t = n / rate - lead
        frames += struct.pack("<h", int(amp * 30000 * math.exp(-t * 6) * math.sin(2 * math.pi * hz * t)) if 0 <= t < seconds else 0)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return path


class PlanLimits(unittest.TestCase):
    def refused(self, plan, *words, seconds: float = 10.0) -> str:
        with self.assertRaises(ApiError) as cm:
            clean(plan, seconds)
        self.assertEqual(cm.exception.status, 400)
        for w in words:
            self.assertIn(w, cm.exception.message)
        self.assertTrue(cm.exception.message.endswith("."), cm.exception.message)
        return cm.exception.message

    def change(self, path: str, value) -> dict:
        plan = good_plan()
        at = plan
        keys = [int(k) if k.isdigit() else k for k in path.split(".")]
        for k in keys[:-1]:
            at = at[k]
        at[keys[-1]] = value
        return plan

    def test_the_empty_plan_is_the_contracts_and_passes(self):
        self.assertEqual(edit.empty(), {"sounds": [], "zooms": [], "music": {"track": None, "gain_db": 0, "start": 0, "fade_in": 0.5, "fade_out": 1.5}, "whoosh_on_cuts": False, "transitions": [], "captions": []})
        self.assertEqual(clean(edit.empty()), edit.empty())
        self.assertFalse(edit.has_audio(edit.empty()))
        self.assertFalse(edit.has_audio(None))
        self.assertTrue(edit.has_audio(clean(good_plan())))

    def test_a_good_plan_comes_back_tidy(self):
        plan = good_plan()
        plan["sounds"].insert(0, {"id": "s0", "sound": "pop", "t": 9.99999, "align": "peak", "gain_db": 12, "max_s": 0.5, "colour": "x"})
        plan["zooms"].insert(0, {"id": "z0", "t0": 5.0004, "t1": 10.03, "amount": 2, "x": 0, "y": 1, "move": "push"})
        plan["extra"] = {"anything": 1}
        got = clean(plan)
        self.assertEqual([s["id"] for s in got["sounds"]], ["s1", "s0"], "sounds in time order")
        self.assertEqual([z["id"] for z in got["zooms"]], ["z1", "z0"], "zooms in time order")
        self.assertEqual(got["sounds"][1], {"id": "s0", "sound": "pop", "t": 10.0, "align": "peak", "gain_db": 12.0, "max_s": 0.5}, "fields nobody asked for are left out")
        self.assertEqual(got["zooms"][1]["t1"], 10.0, "a hair past the end is the end")
        self.assertEqual(set(got), {"sounds", "zooms", "music", "whoosh_on_cuts", "transitions", "captions"})
        self.assertEqual(clean(got), got, "a stored plan passes unchanged")

    def test_every_limit_is_refused_in_words_that_name_the_field(self):
        r, c = self.refused, self.change
        for bad in (None, [], "plan", 5):
            self.assertEqual(r(bad), "The edit must be a group of settings.")
        for key in ("sounds", "zooms", "music", "whoosh_on_cuts"):
            plan = good_plan()
            del plan[key]
            r(plan, key, "missing")
        r(c("sounds", {}), "sounds:", "list")
        r(c("sounds", ["x"]), "sounds[0]")
        r(c("sounds", [dict(good_plan()["sounds"][0], id=f"s{i}") for i in range(21)]), "sounds:", "at most 20")
        self.assertEqual(len(clean(c("sounds", [dict(good_plan()["sounds"][0], id=f"s{i}") for i in range(20)]))["sounds"]), 20)
        r(c("sounds.0.sound", "nope"), "sounds[0].sound", "no longer in the library")
        r(c("sounds.0.sound", 7), "sounds[0].sound")
        r(c("sounds.0.t", -0.1), "sounds[0].t", "from 0 to")
        r(c("sounds.0.t", 10.2), "sounds[0].t", "the video is 10.0 s long")
        r(c("sounds.0.t", "1"), "sounds[0].t", "number")
        r(c("sounds.0.align", "end"), "sounds[0].align", "onset or peak")
        r(c("sounds.0.gain_db", 12.5), "sounds[0].gain_db", "from -12 to 12")
        r(c("sounds.0.gain_db", -13), "sounds[0].gain_db")
        r(c("sounds.0.max_s", 0), "sounds[0].max_s")
        r(c("sounds.0.max_s", "all"), "sounds[0].max_s")
        r(c("sounds.0.id", ""), "sounds[0].id")
        r(c("sounds.0.id", "x" * 41), "sounds[0].id")
        r(c("sounds", [good_plan()["sounds"][0]] * 2), "sounds[1].id", "used twice")
        r(c("zooms", [dict(good_plan()["zooms"][0], id=f"z{i}", t0=i * 0.3, t1=i * 0.3 + 0.2) for i in range(31)]), "zooms:", "at most 30")
        r(c("zooms.0.t1", 1.19), "zooms[0]", "at least 0.2 s")
        self.assertEqual(clean(c("zooms.0.t1", 1.2))["zooms"][0]["t1"], 1.2)
        r(c("zooms.0.amount", 1.04), "zooms[0].amount", "from 1.05 to 2")
        r(c("zooms.0.amount", 2.01), "zooms[0].amount")
        r(c("zooms.0.x", 1.1), "zooms[0].x", "from 0 to 1")
        r(c("zooms.0.y", -0.1), "zooms[0].y")
        r(c("zooms.0.move", "spin"), "zooms[0].move", "punch, hold or push")
        r(c("zooms.0.t1", 11), "zooms[0].t1", "the video is 10.0 s long")
        r(c("zooms", [good_plan()["zooms"][0], dict(good_plan()["zooms"][0], id="z2", t0=1.9, t1=3)]), "zooms:", "overlap")
        self.assertEqual(len(clean(c("zooms", [good_plan()["zooms"][0], dict(good_plan()["zooms"][0], id="z2", t0=2.0, t1=3)]))["zooms"]), 2, "touching is not overlapping")
        r(c("music", []), "music:")
        r(c("music.track", "gone"), "music.track", "no longer in the music folder")
        r(c("music.gain_db", 13), "music.gain_db")
        r(c("music.start", -1), "music.start")
        r(c("music.start", 30), "music.start", "only 30.0 s long")
        r(c("music.fade_in", 5.1), "music.fade_in", "from 0 to 5")
        r(c("music.fade_out", -1), "music.fade_out")
        r(c("whoosh_on_cuts", "yes"), "whoosh_on_cuts", "true or false")
        self.assertIsNone(clean(c("music.track", None))["music"]["track"])

    def test_hostile_values_are_refused_never_stored(self):
        for bad in (float("nan"), float("inf"), -float("inf"), True, None, [], {}, "1e9", 1e308):
            self.refused(self.change("sounds.0.t", bad), "sounds[0].t")
            self.refused(self.change("zooms.0.amount", bad), "zooms[0].amount")
            self.refused(self.change("music.gain_db", bad), "music.gain_db")
        for bad in (None, 5, "a\nb", "\x00", ["a"], {"a": 1}):
            self.refused(self.change("zooms.0.id", bad), "zooms[0].id")
        for bad in (None, 5, [], {"$ne": 1}, "../../x"):
            self.refused(self.change("sounds.0.sound", bad), "sounds[0].sound")
        self.refused(self.change("music.track", ["song"]), "music.track")
        self.refused(self.change("zooms.0.move", ["hold"]), "zooms[0].move")

    def test_a_stored_plan_is_trimmed_to_a_video_that_got_shorter(self):
        plan = clean(good_plan())
        plan["sounds"].append(dict(plan["sounds"][0], id="late", t=8.0))
        plan["zooms"] += [dict(plan["zooms"][0], id="over", t0=4.5, t1=6.0), dict(plan["zooms"][0], id="gone", t0=7.0, t1=8.0)]
        got = edit.fit(plan, 5.0)
        self.assertEqual([s["id"] for s in got["sounds"]], ["s1"])
        self.assertEqual([(z["id"], z["t1"]) for z in got["zooms"]], [("z1", 2.0), ("over", 5.0)])
        self.assertEqual(edit.fit(None, 5.0), edit.empty())
        self.assertEqual(len(plan["zooms"]), 3, "the stored plan itself is not changed")

    def test_the_three_moves(self):
        z = {"t0": 1.0, "t1": 3.0, "amount": 1.5, "x": 0.5, "y": 0.5}
        at = lambda move, t: round(edit.zoom_at(dict(z, move=move), t), 3)
        self.assertEqual([at("punch", t) for t in (0.99, 1.0, 1.04, 1.08, 2.0, 2.99, 3.0)], [1.0, 1.0, 1.4, 1.5, 1.5, 1.5, 1.0], "snaps in over 3 frames, holds, cuts back")
        self.assertEqual([at("push", t) for t in (0.5, 1.0, 2.0, 2.99, 3.0)], [1.0, 1.0, 1.25, 1.498, 1.0], "grows steadily, cuts back")
        self.assertEqual([at("hold", t) for t in (1.0, 1.125, 1.25, 2.0, 2.75, 2.875, 3.0)], [1.0, 1.25, 1.5, 1.5, 1.5, 1.25, 1.0], "eases in over 0.25 s and out over 0.25 s")
        short = {"t0": 0.0, "t1": 0.2, "amount": 2.0, "x": 0.5, "y": 0.5, "move": "hold"}
        self.assertEqual(round(edit.zoom_at(short, 0.1), 3), 2.0, "a hold too short for both eases is all ease, and still gets there")

    def test_a_zoom_is_centred_on_its_aim_and_kept_inside_the_picture(self):
        self.assertEqual(edit.zoom_window(2.0, 0.5, 0.5), (0.25, 0.25), "half the picture, from a quarter in")
        self.assertEqual(edit.zoom_window(2.0, 0.3, 0.75), (0.05, 0.5))
        self.assertEqual(edit.zoom_window(2.0, 0.1, 0.95), (0.0, 0.5), "an aim near an edge is pushed back inside: no edge ever comes into view")
        self.assertEqual(edit.zoom_window(1.0, 0.0, 1.0), (0.0, 0.0))


class ZoomGraph(unittest.TestCase):
    OLD = ("[2:v]crop=10:20:30:40,split=2[g2][b2];[g2]scale=1080:1620:force_original_aspect_ratio=increase:flags=lanczos,crop=1080:1620[gg2];"
           "[b2]scale=270:74:force_original_aspect_ratio=increase,crop=270:74,boxblur=10:2,eq=brightness=-0.12:saturation=0.8,scale=1080:300[bb2];"
           "[gg2][bb2]vstack=inputs=2,drawbox=x=0:y=1617:w=1080:h=6:color=black:t=fill,fps=60,setsar=1,format=yuv420p,"
           "tpad=stop_mode=clone:stop_duration=2,trim=end_frame=150,setpts=PTS-STARTPTS[v2]")

    def test_a_shot_no_zoom_touches_is_laid_out_exactly_as_before(self):
        self.assertEqual(assemble.shot_graph(2, "crop=10:20:30:40,", 150), self.OLD, "the graph of 0.12.1, but for the shot's length: now a count of frames")
        self.assertIsNone(assemble.zoom_exprs([], 0.0, 5.0))
        zooms = [{"t0": 5.0, "t1": 6.0, "amount": 1.5, "x": 0.5, "y": 0.5, "move": "hold"}]
        self.assertIsNone(assemble.zoom_exprs(zooms, 0.0, 5.0), "a zoom that starts as the shot ends is not this shot's")
        self.assertIsNone(assemble.zoom_exprs(zooms, 6.0, 9.0))
        self.assertIsNotNone(assemble.zoom_exprs(zooms, 5.9, 9.0))

    def test_a_zoom_acts_on_the_picture_only(self):
        z = assemble.zoom_exprs([{"t0": 5.0, "t1": 6.0, "amount": 1.5, "x": 0.25, "y": 0.75, "move": "push"}], 4.0, 7.0)
        self.assertEqual(z, ("1+gte(t,0.9917)*lt(t,1.9917)*0.5000*max(0,(t-(1.0000))/1.0000)", "0.5+gte(t,0.9917)*lt(t,1.9917)*(-0.2500)", "0.5+gte(t,0.9917)*lt(t,1.9917)*(0.2500)"),
                         "times are counted from the shot's own first frame; a frame is in or out by half a frame, so rounding cannot move it")
        g = assemble.shot_graph(2, "", 180, z)
        self.assertTrue(g.startswith("[2:v]fps=60,setpts=PTS-STARTPTS,split=2[g2][b2];"), "on the 60 fps clock first, so the times in the zoom are exact")
        self.assertIn(f"[zs2]scale=w='2*trunc(540*({z[0]}))':h='2*trunc(810*({z[0]}))':eval=frame", g, "the 1080x1620 picture grows")
        self.assertIn(f"[zb2][zz2]overlay=x='-max(0,min(w-W,w*({z[1]})-W/2))':y='-max(0,min(h-H,h*({z[2]})-H/2))':eval=frame[gz2]", g,
                      "centred on its aim, never moved so far that an edge shows, cut off at the picture's own edges")
        self.assertIn("[gz2][bb2]vstack=inputs=2,drawbox=", g, "the band is joined on afterwards, untouched")
        self.assertEqual(g.count("[bb2]"), 2, "the band is made once and never passes through the zoom")
        self.assertTrue(g.endswith("trim=end_frame=180,setpts=PTS-STARTPTS[v2]"))

    def test_the_moves_as_ffmpeg_writes_them(self):
        one = lambda move, **kw: assemble.zoom_exprs([dict({"t0": 1.0, "t1": 3.0, "amount": 1.5, "x": 0.5, "y": 0.5, "move": move}, **kw)], 0.0, 4.0)[0]
        self.assertEqual(one("punch"), "1+gte(t,0.9917)*lt(t,2.9917)*0.5000*max(0,min(1,(t-(1.0000))/0.0500))")
        self.assertEqual(one("punch", t1=1.03), "1+gte(t,0.9917)*lt(t,1.0250)*0.5000*max(0,min(1,(t-(1.0000))/0.0333))", "a zoom's ends sit on frames: 1.03 s is frame 62")
        hold = one("hold")
        self.assertIn("if(lt(t,1.2500),((t-(1.0000))/0.2500)*((t-(1.0000))/0.2500)*(3-2*((t-(1.0000))/0.2500))", hold)
        self.assertIn("if(gt(t,2.7500),((3.0000-t)/0.2500)*((3.0000-t)/0.2500)*(3-2*((3.0000-t)/0.2500)),1)", hold)
        two = assemble.zoom_exprs([{"t0": 0.0, "t1": 1.0, "amount": 1.2, "x": 0.5, "y": 0.5, "move": "push"},
                                   {"t0": 1.0, "t1": 2.0, "amount": 1.4, "x": 0.1, "y": 0.9, "move": "punch"}], 0.5, 1.5)
        self.assertEqual(two[0].count("gte("), 2, "two zooms in one shot")
        self.assertIn("gte(t,-0.5083)*lt(t,0.4917)", two[0], "a zoom that began in the shot before carries on where it was")

    def test_the_plate_is_never_zoomed(self):
        z = assemble.zoom_exprs([{"t0": 0.0, "t1": 1.0, "amount": 1.5, "x": 0.5, "y": 0.5, "move": "hold"}], 0.0, 2.0)
        g = assemble.shot_graph(0, "", 120, z, plate=True)
        self.assertIn("[gg0]split=3[zb0][zs0][gp0]", g)
        self.assertIn("[gz0][ba0]vstack=inputs=2", g, "the Short: the zoomed picture")
        self.assertIn("[gp0][bp0]vstack=inputs=2", g, "the plate: the picture as it was")
        self.assertTrue(g.endswith("[q0]"))
        self.assertTrue(assemble.shot_graph(0, "", 120, None, plate=True).endswith(",split=2[v0][q0]"), "an unzoomed shot is simply shown twice")

    def test_a_zoom_that_ends_on_a_shot_change_never_touches_the_next_shot(self):
        # 33.8167 s is frame 2029; stored to three places it reads 33.817, a hair past that frame.
        z = [{"t0": 32.0, "t1": 33.817, "amount": 1.5, "x": 0.5, "y": 0.5, "move": "punch"}]
        self.assertIsNone(assemble.zoom_exprs(z, 2029 / 60, 2150 / 60), "it ends on the cut, so the next shot is clear of it")
        on = assemble.zoom_exprs(z, 1900 / 60, 2029 / 60)[0]
        self.assertIn("lt(t,2.1417)", on, "its last frame is the shot's last frame (129 frames in: on up to 128.5)")

    def test_every_shot_changes_on_the_frame_nearest_its_planned_time(self):
        shots = [{"start": 0.0, "end": 2.027}, {"start": 2.027, "end": 4.055}, {"start": 4.055, "end": 6.082}, {"start": 6.082, "end": 7.972}]
        self.assertEqual(assemble.shot_frames(shots), [122, 121, 122, 113], "from the frame nearest the start to the frame nearest the end")
        self.assertEqual(assemble.cut_times(shots), [0.0, 2.0333, 4.05, 6.0833])
        # A long Short of shots whose lengths all round the same way: each shot's own length rounded to frames (the old
        # way) is off by 0.38 of a frame per shot, which was 0.086 s by the end of a real 33-shot Short.
        long = [{"start": round(i * 1.923, 3), "end": round((i + 1) * 1.923, 3)} for i in range(40)]
        cuts, frames = assemble.cut_times(long), assemble.shot_frames(long)
        for s, at in zip(long, cuts):
            self.assertLessEqual(abs(at - s["start"]), 0.5 / assemble.FPS + 1e-4, "within half a frame of the plan, first shot to last")
        self.assertEqual(sum(frames), round(long[-1]["end"] * assemble.FPS), "the video is as long as the plan, to the frame")
        self.assertEqual([round(sum(frames[:i]) / assemble.FPS, 4) for i in range(len(frames))], cuts, "the frames given out add up to the cut times reported")
        self.assertTrue(all(n > 0 for n in frames))


@unittest.skipUnless(HAVE, "needs ffmpeg and ffprobe")
class CutsInTheRender(unittest.TestCase):
    def test_the_rendered_shots_change_on_the_planned_frames(self):
        """Light and dark shots in turn, of lengths that are not whole frames: read every frame of the render back."""
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for name, colour in (("light", "white"), ("dark", "0x202020")):
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color={colour}:s=320x180:r=30:d=3", "-c:v", "libx264", "-preset", "ultrafast",
                                "-pix_fmt", "yuv420p", str(d / f"{name}.mp4")], check=True, stdin=subprocess.DEVNULL)
            ends = [0.427, 0.855, 1.282, 1.709, 2.137, 2.564, 2.991]   # 25.62 frames each: rounding each alone gives 26, 0.38 of a frame over every time
            shots = [{"start": a, "end": b, "file": str(d / ("light.mp4" if i % 2 == 0 else "dark.mp4")), "at": 0.5, "credit": None, "missing": False}
                     for i, (a, b) in enumerate(zip([0.0] + ends, ends))]
            write_wav(d / "voice.wav", [(ends[-1], 0.2)], rate=48000)
            r = assemble.render(shots, d / "voice.wav", [], [], d / "short.mp4", nvenc=False)
            self.assertEqual(r["cuts"], [0.0, 0.4333, 0.85, 1.2833, 1.7167, 2.1333, 2.5667])
            raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(d / "short.mp4"), "-vf", "crop=200:200:440:200,scale=1:1,format=gray", "-f", "rawvideo", "-"],
                                 capture_output=True, check=True, stdin=subprocess.DEVNULL).stdout
            light = [v > 128 for v in raw]
            changes = [n for n in range(1, len(light)) if light[n] != light[n - 1]]
            self.assertEqual(changes, [26, 51, 77, 103, 128, 154], "each shot starts on the frame nearest its planned time; the old render cut at 26, 52, 78, 104, 130, 156")
            self.assertEqual(len(light), 179, "2.991 s is 179.46 frames: every frame counted out is in the file, so the video ends within half a frame of the voice")
            size = assemble.probe(d / "short.mp4")
            self.assertAlmostEqual(size["seconds"], 2.991, delta=0.012)


EDIT_MATH = Path(__file__).resolve().parents[2] / "src" / "renderer" / "src" / "editor" / "editMath.ts"


@unittest.skipUnless(EDIT_MATH.is_file(), "the editing screen's source is not beside this engine")
class ThePreviewUsesTheRendersNumbers(unittest.TestCase):
    """The editing screen draws captions and zooms itself, from its own copy of the render's numbers (editMath.ts).
    A number changed here and not there would make the preview lie, so the two are read side by side."""

    def ts(self, name: str) -> float:
        import re
        m = re.search(rf"^export const {name} = ([\d.]+)\s*$", EDIT_MATH.read_text(encoding="utf-8"), re.M)
        self.assertIsNotNone(m, f"{name} is not a plain number in editMath.ts any more")
        return float(m.group(1))

    def test_the_frame_the_limits_and_the_zoom_timings(self):
        for name, ours in (("VW", assemble.WIDTH), ("VH", assemble.HEIGHT), ("BAND", assemble.BAND_HEIGHT), ("FPS", assemble.FPS),
                           ("MAX_SOUNDS", edit.MAX_SOUNDS), ("MAX_ZOOMS", edit.MAX_ZOOMS), ("ZOOM_MIN_LEN", edit.MIN_ZOOM_SECONDS), ("ZOOM_MIN", edit.ZOOM_MIN),
                           ("ZOOM_MAX", edit.ZOOM_MAX), ("PUNCH_IN", edit.PUNCH_IN), ("EASE", edit.EASE), ("MAX_S_MIN", edit.MAX_S_MIN), ("MAX_S_MAX", edit.MAX_S_MAX)):
            self.assertEqual(self.ts(name), ours, name)

    def test_the_caption(self):
        style = next(l for l in assemble.ASS_HEAD.splitlines() if l.startswith("Style: Cap,")).split(",")
        for name, ours in (("CAPTION_FONT", assemble.CAPTION_FONT), ("CAPTION_CHARS", assemble.CAPTION_CHARS), ("STRESS_SCALE", assemble.STRESS_SCALE),
                           ("POP_FROM", assemble.POP_FROM), ("POP_OVER", assemble.POP_OVER), ("POP_UP_MS", assemble.POP_UP_MS), ("POP_MS", assemble.POP_MS),
                           ("POP_FADE_MS", assemble.POP_FADE_MS), ("CAPTION_OUTLINE", float(style[16])), ("CAPTION_SHADOW", float(style[17]))):
            self.assertEqual(self.ts(name), ours, name)
        self.assertEqual((style[1], style[2], style[3], style[5], style[18]), (assemble.CAPTION_FACE, "128", "&H00FFFFFF", "&H00101010", "5"),
                         "white on a near-black outline, centred on its point: what editor.css draws")
        self.assertEqual(assemble.STRESS_COLOUR, r"\c&H00D7FF&", "the stress yellow is #FFD700 in editor.css (ASS writes it blue-green-red)")
        self.assertEqual(assemble.CAPTION_Y, (assemble.HEIGHT - assemble.BAND_HEIGHT) // 2 + assemble.CAPTION_BELOW)
        self.assertEqual(assemble.WORDS_PER_CAPTION, 1, "the preview shows one word at a time")

    def test_the_caption_face_measures_what_the_preview_assumes(self):
        """libass sizes a face by its Windows ascent and descent; the preview turns the ASS size into a CSS size and
        places the baseline with the same four numbers (CAPTION_EM and CAPTION_DROP in editMath.ts)."""
        raw = (sfx.assets("fonts") / "Montserrat-Black.otf").read_bytes()
        tables = {raw[12 + 16 * i:16 + 16 * i]: struct.unpack(">I", raw[20 + 16 * i:24 + 16 * i])[0] for i in range(struct.unpack(">H", raw[4:6])[0])}
        units = struct.unpack(">H", raw[tables[b"head"] + 18:tables[b"head"] + 20])[0]
        typo_up, typo_down, _gap, win_up, win_down = struct.unpack(">hhhHH", raw[tables[b"OS/2"] + 68:tables[b"OS/2"] + 78])
        self.assertEqual((units, win_up, win_down, typo_up, -typo_down), (1000, 1109, 270, 968, 251))
        text = EDIT_MATH.read_text(encoding="utf-8")
        self.assertIn("export const CAPTION_EM = 1000 / (1109 + 270)", text)
        self.assertIn("export const CAPTION_DROP = ((1109 - 270) / 2 - (968 - 251) / 2) / 1000", text)


class SoundMix(unittest.TestCase):
    def snd(self, **kw) -> dict:
        return dict({"path": Path("boom.wav"), "category": "Impacts", "seconds": 2.0, "onset": 0.1, "peak": 0.5, "end": 1.8, "env": [0.01] * 100}, **kw)

    def ev(self, **kw) -> dict:
        return dict({"sound": self.snd(), "t": 5.0, "align": "onset", "gain_db": 0.0, "max_s": None, "level": 3.5, "window": (0.0, 0.6)}, **kw)

    def test_a_sounds_cue_point_lands_on_its_time(self):
        p = assemble.place_sound(self.ev(), 60.0, -20.0)
        self.assertEqual((p["begin"], p["head"], p["stop"], p["cut_tail"]), (4.9, 0.0, 2.0, False), "the file starts early by its onset")
        self.assertEqual(assemble.place_sound(self.ev(align="peak"), 60.0, -20.0)["begin"], 4.5)
        p = assemble.place_sound(self.ev(max_s=0.5), 60.0, -20.0)
        self.assertEqual((p["stop"], p["cut_tail"]), (0.5, True), "max_s cuts the tail")
        p = assemble.place_sound(self.ev(t=0.3, align="peak"), 60.0, -20.0)
        self.assertEqual((p["begin"], p["head"], p["soft_head"]), (0.0, 0.2, True), "a sound that would start before the video loses its head")
        p = assemble.place_sound(self.ev(t=59.5), 60.0, -20.0)
        self.assertEqual((p["begin"], p["stop"], p["cut_tail"]), (59.4, 0.6, True), "and one that would run past the end is cut there")
        self.assertIsNone(assemble.place_sound(self.ev(t=60.09), 60.0, -20.0), "nothing left to play")

    def test_a_sound_is_levelled_against_the_voice(self):
        level = lambda **kw: assemble.place_sound(self.ev(**kw), 60.0, -20.0)["gain"]
        self.assertEqual(level(), 3.5, "a sound as loud as the voice (-20 dB in the phone band) is set to its category's level")
        self.assertEqual(level(gain_db=-6.0), -2.5, "the user's own gain is added")
        self.assertEqual(level(level=-4.0, window=None), -4.0)
        self.assertEqual(level(sound=self.snd(env=[0.0001] * 100)), 6.0, "a very quiet file is turned up by 6 dB at most")
        self.assertEqual(level(sound=self.snd(env=[0.0001] * 100), gain_db=6.0), 12.0, "before the user's gain")
        self.assertEqual(assemble.SOUND_LEVELS, {"Impacts": 3.5, "Risers": 2.5, "Glitch": 0.0, "Whooshes": -2.0, "Pops": -4.0, "Shutter": -4.0, "Other": -6.0})
        self.assertEqual(set(assemble.SOUND_LEVELS), set(sfx.CATEGORIES))

    def test_placed_sounds_and_a_whoosh_on_every_shot_change_but_the_first(self):
        shots = [{"start": 0.0, "end": 2.0}, {"start": 2.0, "end": 4.0}, {"start": 4.0, "end": 6.0}, {"start": 6.0, "end": 8.0}]
        a, b = self.snd(path=Path("a.wav"), category="Whooshes"), self.snd(path=Path("b.wav"), category="Whooshes")
        plan = dict(edit.empty(), whoosh_on_cuts=True, sounds=[{"id": "s", "sound": "boom", "t": 3.0, "align": "onset", "gain_db": 2.0, "max_s": 1.0},
                                                               {"id": "g", "sound": "gone", "t": 5.0, "align": "onset", "gain_db": 0.0, "max_s": None}])
        evs = assemble.sound_events(plan, shots, {"sounds": {"boom": self.snd(), "gone": None}, "whooshes": [a, b, self.snd(path=Path("c.wav"))]})
        self.assertEqual([(e["sound"]["path"].name, e["t"]) for e in evs], [("a.wav", 2.037), ("boom.wav", 3.0), ("b.wav", 4.037), ("a.wav", 6.037)],
                         "never at 0, two whooshes take turns, a sound no longer in the library is left out")
        self.assertEqual((evs[0]["level"], evs[0]["align"], evs[1]["level"], evs[1]["gain_db"]), (-12.0, "peak", 3.5, 2.0))
        self.assertEqual(assemble.sound_events(dict(plan, whoosh_on_cuts=False, sounds=[]), shots, {}), [])
        self.assertEqual(len(assemble.sound_events(plan, shots, {"sounds": {"boom": self.snd()}})), 1, "no whoosh files, no whooshes")

    def test_the_graph_keeps_the_voice_as_it_is_and_ducks_the_music_under_it(self):
        placed = [{"path": Path("a.wav"), "head": 0.0, "stop": 1.0, "begin": 2.5, "gain": -3.0, "cut_tail": True, "soft_head": False},
                  {"path": Path("b.wav"), "head": 0.2, "stop": 0.9, "begin": 0.0, "gain": 1.0, "cut_tail": False, "soft_head": True}]
        music = {"path": Path("song.mp3"), "start": 8.0, "fade_in": 0.5, "fade_out": 1.5, "gain": -12.0}
        inputs, g = assemble.audio_graph(placed, 10.0, music, bus_db=-2.0, limit_db=-1.5)
        self.assertEqual(inputs, ["-i", "a.wav", "-i", "b.wav", "-stream_loop", "-1", "-i", "song.mp3"], "the track loops when it is shorter than the video")
        parts = g.split(";")
        self.assertEqual(parts[0], "[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=mono,asplit=2[vo][vk]", "the voice: no gain, no filter")
        self.assertIn("atrim=start=0.0000:end=1.0000", parts[1])
        self.assertIn("afade=t=out:st=0.6500:d=0.3500", parts[1], "a cut tail is faded so it cannot click")
        self.assertIn("volume=-5.00dB,adelay=120000S:all=1[s1]", parts[1], "its gain with the bus, then delayed to the sample (2.5 s at 48 kHz)")
        self.assertIn("afade=t=in:d=0.04", parts[2])
        self.assertNotIn("adelay", parts[2], "a sound that starts with the video is not delayed")
        self.assertEqual(parts[3], "[3:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=mono,atrim=start=8.000,asetpts=PTS-STARTPTS,"
                                   "atrim=0:10.000,asetpts=PTS-STARTPTS,volume=-14.00dB,afade=t=in:d=0.50,afade=t=out:st=8.50:d=1.50[mu]")
        self.assertEqual(parts[4], "[mu][vk]sidechaincompress=threshold=0.02:ratio=4:attack=15:release=350[md]", "the voice pushes the music down")
        self.assertEqual(parts[5], "[vo][s1][s2][md]amix=inputs=4:normalize=0:duration=first:dropout_transition=0,"
                                   "aresample=192000,alimiter=limit=0.8414:attack=5:release=50:level=0:latency=1,aresample=48000[aout]",
                         "summed as they are, then limited at four times the sample rate")
        inputs, g = assemble.audio_graph([], 10.0)
        self.assertEqual((inputs, g.split(";")[0]), ([], "[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=mono[vo]"))

    @unittest.skipUnless(HAVE, "needs ffmpeg and ffprobe")
    def test_a_real_mix_puts_the_sound_on_its_cue_and_stays_at_the_voices_loudness(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            write_wav(d / "voice.wav", [(1.0, 0.355), (2.0, 0), (3.0, 0.355)], rate=48000)  # speech, a gap, speech: about -14 LUFS
            write_wav(d / "song.wav", [(1.5, 0.5)], rate=48000)                          # shorter than the video: it must loop
            hit = sfx.measure_file(burst(d / "hit.wav", lead=0.1))
            self.assertAlmostEqual(hit["onset"], 0.1, delta=0.002)
            kit = {"sounds": {"hit": dict(hit, path=d / "hit.wav", category="Impacts")}, "track": {"path": d / "song.wav", "seconds": 1.5}}
            shots = [{"start": 0.0, "end": 6.0}]
            base = dict(edit.empty(), sounds=[{"id": "a", "sound": "hit", "t": 2.0, "align": "onset", "gain_db": 0.0, "max_s": None}])
            plain = assemble.loudness(d / "voice.wav")
            got = assemble.mix_audio(base, shots, d / "voice.wav", kit, d / "mix.m4a")
            self.assertEqual((got["sounds"], got["music"]), (1, False))
            self.assertLessEqual(abs(plain["lufs"] + 14.0), 0.5, "the test voice is at the house loudness")
            self.assertLessEqual(abs(got["lufs"] + 14.0), 1.0, "one hit does not change how loud the Short is")
            self.assertLessEqual(got["peak"], -1.0)
            env = envelope(d / "mix.m4a", 6.0)
            starts = next(i for i in range(110, 300) if env[i] > -45.0) / 100.0  # the first sound in the gap
            self.assertAlmostEqual(starts, 2.0, delta=0.02, msg="the hit lands within 20 ms of its cue, after the AAC encode too")
            said = lambda e: sum(e[20:80]) / 60
            self.assertAlmostEqual(said(env), said(envelope(d / "voice.wav", 6.0)), delta=0.5, msg="the voice comes out as loud as it went in")

            music = dict(base, sounds=[], music={"track": "song", "gain_db": 0.0, "start": 0.5, "fade_in": 0.0, "fade_out": 0.0})
            got = assemble.mix_audio(music, shots, d / "voice.wav", kit, d / "music.m4a")
            self.assertTrue(got["music"])
            self.assertLessEqual(abs(got["lufs"] + 14.0), 1.0)
            env = envelope(d / "music.m4a", 6.0)
            gap = sum(env[200:290]) / 90
            self.assertGreater(gap, -50.0, "the music is there in the gap, 2 s in, though the track is 1.5 s long")
            self.assertLess(gap, said(env) - 4.0, "and well under the voice")
            loud = assemble.mix_audio(dict(music, music=dict(music["music"], gain_db=12.0)), shots, d / "voice.wav", kit, d / "loud.m4a")
            self.assertLessEqual(loud["lufs"], -13.0, "music turned right up is turned back down, not the voice")
            self.assertLess(loud["bus_db"], 0.0)
            self.assertAlmostEqual(said(envelope(d / "loud.m4a", 6.0)), said(envelope(d / "voice.wav", 6.0)), delta=1.0)
            self.assertLessEqual(loud["peak"], -1.0)


@unittest.skipUnless(HAVE, "needs ffmpeg and ffprobe")
class EditedRender(unittest.TestCase):
    def gray(self, video: Path, at: float, box: str) -> bytes:
        p = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{at}", "-i", str(video), "-frames:v", "1", "-vf", f"crop={box},format=gray", "-f", "rawvideo", "-"],
                           capture_output=True, check=True, stdin=subprocess.DEVNULL)
        return p.stdout

    def test_zoom_sound_and_plate_in_one_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            a = clip(d / "a.mp4")
            write_wav(d / "voice.wav", [(4.0, 0.2)], rate=48000)
            shots = [{"start": 0.0, "end": 2.0, "file": str(a), "at": 1.0, "credit": None, "missing": False},
                     {"start": 2.0, "end": 4.0, "file": str(a), "at": 3.0, "credit": None, "missing": False}]
            chunks, texts = [{"start": 0.0, "end": 4.0}], ["one two three four five six"]
            hit = dict(sfx.measure_file(burst(d / "hit.wav")), path=d / "hit.wav", category="Pops")
            plan = dict(edit.empty(), zooms=[{"id": "z", "t0": 0.5, "t1": 1.5, "amount": 1.6, "x": 0.5, "y": 0.5, "move": "punch"}],
                        sounds=[{"id": "s", "sound": "hit", "t": 3.0, "align": "onset", "gain_db": 0.0, "max_s": None}])
            plain = assemble.render(shots, d / "voice.wav", chunks, texts, d / "plain.mp4", nvenc=False, plan=edit.empty())
            self.assertEqual((plain["audio"], plain["plate"], plain["cuts"]), (None, False, [0.0, 2.0]))
            r = assemble.render(shots, d / "voice.wav", chunks, texts, d / "out" / "short.mp4", nvenc=False, plan=plan, kit={"sounds": {"hit": hit}}, plate=d / "out" / "plate.mp4")
            self.assertEqual((r["width"], r["height"], r["plate"], r["audio"]["sounds"]), (1080, 1920, True, 1))
            self.assertEqual([w["text"] for w in r["captions"]], ["ONE", "TWO", "THREE", "FOUR", "FIVE", "SIX"])
            self.assertEqual(sorted(p.name for p in (d / "out").iterdir()), ["plate.mp4", "short.mp4"], "no work files left behind")
            size = assemble.probe(d / "out" / "plate.mp4")
            self.assertEqual((size["width"], size["height"]), (540, 960))
            self.assertAlmostEqual(size["seconds"], 4.0, delta=0.3)
            band, top = "1080:290:0:1626", "1080:600:0:100"
            diff = lambda x, y: sum(abs(p - q) for p, q in zip(x, y)) / len(x)
            self.assertLess(diff(self.gray(d / "out" / "short.mp4", 1.0, band), self.gray(d / "plain.mp4", 1.0, band)), 2.0, "the band is not zoomed")
            self.assertGreater(diff(self.gray(d / "out" / "short.mp4", 1.0, top), self.gray(d / "plain.mp4", 1.0, top)), 8.0, "the picture is")
            self.assertLess(diff(self.gray(d / "out" / "short.mp4", 1.7, top), self.gray(d / "plain.mp4", 1.7, top)), 2.0, "and is back as it was when the zoom ends")
            self.assertLess(diff(self.gray(d / "out" / "short.mp4", 3.0, top), self.gray(d / "plain.mp4", 3.0, top)), 2.0, "a shot no zoom touches is the same picture")
            small = lambda video, at: subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{at}", "-i", str(video), "-frames:v", "1", "-vf", "scale=270:480,crop=270:150:0:25,format=gray",
                                                      "-f", "rawvideo", "-"], capture_output=True, check=True, stdin=subprocess.DEVNULL).stdout
            self.assertLess(diff(small(d / "out" / "plate.mp4", 1.0), small(d / "plain.mp4", 1.0)), 4.0, "the plate shows the picture without the zoom")
            edges = self.gray(d / "out" / "short.mp4", 1.0, "1080:1616:0:0")
            self.assertGreater(min(sum(edges[row * 1080:row * 1080 + 1080]) / 1080 for row in (0, 1, 1614, 1615)), 20, "no black edge above or below the zoomed picture")


@unittest.skipUnless(HAVE, "needs ffmpeg and ffprobe")
class SoundLibrary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.data, self.built, self.user, self.songs = d / "data", d / "app" / "sfx", d / "My Sounds", d / "Music"
        burst(self.built / "earshot" / "impact__deep.wav", lead=0.05)
        burst(self.built / "earshot" / "whoosh_fast__tight.wav", lead=0.2)
        burst(self.built / "earshot" / "swish__flick.wav")
        burst(self.built / "earshot" / "pro_typing_run__standard.wav")
        burst(self.built / "cc0" / "shutter__camera_shutter_roachpowder.wav")
        (self.built / "cc0" / "manifest.json").write_text(json.dumps([{"file": "shutter__camera_shutter_roachpowder.wav", "title": "Camera  Shutter", "license": "cc0"}]))
        (self.built / "earshot" / "manifest.json").write_text("[]")
        burst(self.user / "Hits Pack" / "deep" / "Big Impact 01.wav", lead=0.3)
        burst(self.user / "Misc" / "white noise.wav")
        burst(self.user / "Whooshes" / "fast one.wav")
        burst(self.user / "UI" / "PopClick.wav")
        burst(self.user / "UI" / "surprise.wav")
        burst(self.user / "loose riser.wav")
        (self.user / "UI" / "notes.txt").write_text("not a sound")
        (self.user / "UI" / "broken.wav").write_bytes(b"RIFF this is not audio")
        (self.songs / "more").mkdir(parents=True)
        write_wav(self.songs / "Calm Song.wav", [(2.0, 0.2)])
        write_wav(self.songs / "more" / "Other.wav", [(1.0, 0.2)])
        self.lib = sfx.Library(self.data, self.built)

    def test_listing_packs_categories_and_ids(self):
        got = self.lib.sounds(self.user)
        by = {s["name"]: s for s in got["sounds"]}
        self.assertEqual(got["categories"], ["Impacts", "Whooshes", "Risers", "Pops", "Glitch", "Shutter", "Other"])
        self.assertEqual(got["packs"], ["Built in", "Hits Pack", "Misc", "My Sounds", "UI", "Whooshes"], "built in first; a file loose in the folder takes the folder's name")
        self.assertEqual({n: (s["pack"], s["category"]) for n, s in by.items()}, {
            "Impact deep": ("Built in", "Impacts"), "Whoosh fast tight": ("Built in", "Whooshes"), "Swish flick": ("Built in", "Whooshes"),
            "Pro typing run standard": ("Built in", "Other"), "Camera Shutter": ("Built in", "Shutter"),
            "Big Impact 01": ("Hits Pack", "Impacts"), "white noise": ("Misc", "Other"), "fast one": ("Whooshes", "Whooshes"),
            "PopClick": ("UI", "Pops"), "surprise": ("UI", "Other"), "loose riser": ("My Sounds", "Risers"), "broken": ("UI", "Other")})
        self.assertEqual(set(by["Impact deep"]), {"id", "name", "category", "pack", "seconds", "onset", "peak", "measured"})
        self.assertTrue(all(s["measured"] and s["seconds"] > 0 for s in got["sounds"] if s["pack"] == "Built in"), "the built-in sounds are measured before the list answers")
        self.assertAlmostEqual(by["Impact deep"]["onset"], 0.05, delta=0.003)
        self.assertAlmostEqual(by["Whoosh fast tight"]["onset"], 0.2, delta=0.003)
        self.assertEqual(got["pending"], 7, "the user's own are listed at once and measured later")
        self.assertEqual((by["Big Impact 01"]["measured"], by["Big Impact 01"]["seconds"]), (False, 0.0))
        ids = [s["id"] for s in got["sounds"]]
        self.assertEqual(len(set(ids)), len(ids))
        self.assertTrue(all(i.isalnum() and str(Path(self.tmp.name).name) not in i for i in ids), "an id says nothing about the PC's folders")
        again = sfx.Library(self.data, self.built).sounds(self.user)
        self.assertEqual([s["id"] for s in again["sounds"]], ids, "and is the same from run to run")
        self.assertEqual(self.lib.sounds(None)["packs"], ["Built in"])
        self.assertEqual(self.lib.sounds(Path(self.tmp.name) / "no such folder")["packs"], ["Built in"])

    def test_measuring_happens_once_and_is_kept_in_the_data_folder(self):
        with mock.patch.object(sfx, "measure_file", wraps=sfx.measure_file) as measured:
            first = self.lib.sounds(self.user)
            self.assertEqual(measured.call_count, 5, "the built-in five")
            self.assertEqual(self.lib.measure_pending(lambda: False), 7)
            self.assertEqual(measured.call_count, 12)
            got = self.lib.sounds(self.user)
            self.assertEqual((got["pending"], measured.call_count), (0, 12))
            self.assertNotIn("broken", [s["name"] for s in got["sounds"]], "a file that is not audio after all drops out of the list")
            self.assertAlmostEqual(next(s for s in got["sounds"] if s["name"] == "Big Impact 01")["onset"], 0.3, delta=0.003)
            saved = json.loads((self.data / "sounds.json").read_text(encoding="utf-8"))
            self.assertEqual(len(saved["files"]), 12)
            fresh = sfx.Library(self.data, self.built)  # the next run of the app
            self.assertEqual(fresh.sounds(self.user)["pending"], 0)
            self.assertEqual(fresh.measure_pending(lambda: False), 0)
            self.assertEqual(measured.call_count, 12, "nothing is measured twice")
            burst(self.user / "Whooshes" / "fast one.wav", lead=0.25, seconds=0.5)  # the file was replaced
            self.assertEqual(fresh.sounds(self.user)["pending"], 1)
            one = fresh.sound(next(s["id"] for s in first["sounds"] if s["name"] == "fast one"), self.user)
            self.assertAlmostEqual(one["onset"], 0.25, delta=0.003)
            self.assertEqual(measured.call_count, 13, "a changed file is measured again, when it is asked for")
        self.assertEqual(sorted(p.name for p in self.user.rglob("*") if p.is_file()), sorted(["Big Impact 01.wav", "white noise.wav", "fast one.wav", "PopClick.wav",
                         "surprise.wav", "loose riser.wav", "notes.txt", "broken.wav"]), "nothing is ever written into the user's folder")
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), ["sounds.json"])

    def test_asking_how_far_measuring_has_got_does_not_walk_the_folder_again(self):
        self.assertEqual(self.lib.sounds(self.user)["pending"], 7)
        asked = []
        def stopping() -> bool:  # called between batches: the interface asking again while the pass runs
            with mock.patch.object(sfx, "_walk", side_effect=AssertionError("the folder was walked again")):
                asked.append(self.lib.sounds(self.user)["pending"])
            return False
        with mock.patch.object(sfx, "MEASURE_AT_ONCE", 1):  # two files a batch, so the pass is asked about several times
            self.assertEqual(self.lib.measure_pending(stopping), 7)
        self.assertEqual(asked, [7, 5, 3, 1], "each answer shows what has been measured since, from the list read when the pass began")
        with mock.patch.object(sfx, "_walk", wraps=sfx._walk) as walked:
            self.assertEqual(self.lib.sounds(self.user)["pending"], 0)
            self.assertEqual(walked.call_count, 2, "once the pass is over the folders are looked at afresh (built-in and the user's)")

    def test_one_sound_in_full_and_the_cut_whooshes(self):
        listed = self.lib.sounds(self.user)["sounds"]
        s = self.lib.sound(next(x["id"] for x in listed if x["name"] == "Big Impact 01"), self.user)
        self.assertEqual(set(s), {"id", "name", "category", "pack", "path", "seconds", "onset", "peak", "end", "env"})
        self.assertEqual((s["path"], s["category"]), (self.user / "Hits Pack" / "deep" / "Big Impact 01.wav", "Impacts"))
        self.assertAlmostEqual(s["seconds"], 0.7, delta=0.01)
        self.assertTrue(0.29 <= s["onset"] <= s["peak"] <= s["end"] <= 0.7)
        self.assertGreater(max(s["env"]), 0.001, "its level in the phone band, for setting it against the voice")
        self.assertIsNone(self.lib.sound("nope", self.user))
        self.assertIsNone(self.lib.sound(next(x["id"] for x in listed if x["name"] == "broken"), self.user))
        self.assertTrue(self.lib.has_sound(listed[0]["id"], self.user))
        self.assertFalse(self.lib.has_sound("nope", self.user))
        self.assertFalse(self.lib.has_sound(next(x["id"] for x in listed if x["name"] == "fast one"), None), "a sound from a folder no longer chosen is gone")
        self.assertEqual([w["name"] for w in self.lib.cut_whooshes()], ["Whoosh fast tight", "Swish flick"])
        self.assertEqual(sfx.Library(self.data, Path(self.tmp.name) / "nothing").cut_whooshes(), [], "an app without its sounds simply adds no whoosh")

    def test_music_is_every_track_under_the_folder_with_its_length(self):
        got = self.lib.music(self.songs)
        self.assertEqual([(t["name"], t["seconds"]) for t in got["tracks"]], [("Calm Song", 2.0), ("Other", 1.0)])
        self.assertEqual(set(got["tracks"][0]), {"id", "name", "seconds"})
        t = self.lib.track(got["tracks"][1]["id"], self.songs)
        self.assertEqual((t["path"], t["seconds"]), (self.songs / "more" / "Other.wav", 1.0))
        self.assertIsNone(self.lib.track("nope", self.songs))
        self.assertEqual(self.lib.music(None), {"tracks": []})

    def test_the_voices_speaking_level_ignores_its_pauses(self):
        d = Path(self.tmp.name)
        write_wav(d / "talk.wav", [(2.0, 0.25)])
        write_wav(d / "pauses.wav", [(1.0, 0.25), (3.0, 0), (1.0, 0.25)])
        self.assertAlmostEqual(sfx.speech_level(d / "talk.wav"), sfx.speech_level(d / "pauses.wav"), delta=0.5)
        self.assertAlmostEqual(sfx.speech_level(d / "talk.wav"), 20 * math.log10(0.25 * 30000 / 32768 / math.sqrt(2)), delta=2.5)
        self.assertIsNone(sfx.speech_level(d / "missing.wav"))

    def test_the_app_ships_its_sixty_eight_sounds_and_its_fonts(self):
        files = [p for p in sfx.assets("sfx").rglob("*.wav")]
        self.assertEqual(len(files), 68)
        self.assertEqual({p.parent.name for p in files}, {"earshot", "cc0"})
        self.assertEqual({category for category in (sfx.category_of(f"{p.parent.name}/{p.name}", True) for p in files)},
                         {"Impacts", "Whooshes", "Risers", "Pops", "Glitch", "Shutter", "Other"})
        self.assertTrue(all((sfx.assets("sfx") / rel).is_file() for rel in sfx.CUT_WHOOSHES))
        self.assertLessEqual({"Montserrat-Black.otf", "Montserrat-Bold.otf", "Montserrat-ExtraBold.otf"}, {p.name for p in sfx.assets("fonts").glob("*.otf")})
        self.assertIn("Style: Cap,Montserrat Black,128,", assemble.ASS_HEAD)
        self.assertIn("Style: Credit,Montserrat,34,", assemble.ASS_HEAD)


class Places(unittest.TestCase):
    """Moving a shot by hand obeys the rules the Footage stage placed it by."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / "footage"
        self.cache.mkdir()
        self.a, self.b, self.c = (self.cache / n for n in ("aaa.mp4", "bbb.mp4", "ccc.mp4"))
        for f in (self.a, self.b, self.c):
            f.write_bytes(b"x" * 500)
        subjects = [{"name": "Game One", "shots": [0, 1, 2]}, {"name": "Game Two", "shots": [3]}]
        src = lambda f, label, **kw: dict({"file": str(f), "label": label, "credit": None, "seconds": 60.0, "cuts": [10.0, 20.0, 23.0, 40.0], "dark": [(30.0, 33.0)],
                                           "trailer": True, "crop": None}, **kw)
        sources_of = {"Game One": [src(self.a, "Trailer A"), src(self.b, "Gameplay B", trailer=False, cuts=[], dark=[], seconds=9.0, credit="Footage from B")],
                      "Game Two": [src(self.c, "Trailer C")]}
        wants_of = {"Game One": [[], [{"source": 0, "at": 45.0, "fit": 2, "what": "a city"}, {"source": 1, "at": 4.0, "fit": 3, "what": "a car"}], []], "Game Two": None}
        self.table = places.table(subjects, sources_of, wants_of, 4)
        shot = lambda start, sub, f, at: {"start": start, "end": start + 2.0, "subject": sub, "file": str(f), "at": at, "missing": False}
        self.shots = places.with_src([shot(0.0, "Game One", self.a, 5.0), shot(2.0, "Game One", self.a, 12.0), shot(4.0, "Game One", self.b, 1.0), shot(6.0, "Game Two", self.c, 5.0)], self.table)

    def test_the_table_numbers_the_sources_and_keeps_the_matchers_wishes(self):
        self.assertEqual([(r["label"], r["subject"], r["trailer"]) for r in self.table["sources"]],
                         [("Trailer A", "Game One", True), ("Gameplay B", "Game One", False), ("Trailer C", "Game Two", True)])
        self.assertEqual([s["src"] for s in self.shots], [0, 0, 1, 2])
        self.assertEqual(self.table["wants"][1], [{"src": 0, "at": 45.0, "fit": 2, "what": "a city"}, {"src": 1, "at": 4.0, "fit": 3, "what": "a car"}])
        json.dumps(self.table)  # it is stored on the job as JSON
        self.assertEqual(places.with_src([{"file": None, "missing": True}], self.table)[0]["src"], None)
        bad = places.table([{"name": "G", "shots": [0]}], {"G": [{"file": "f"}]}, {"G": "nonsense"}, 1)
        self.assertEqual(bad["wants"], [[]], "a matcher's answer in the wrong shape loses the wishes, not the table")

    def test_options_are_the_shots_own_subjects_footage_under_the_placing_rules(self):
        got = places.options(self.shots, 1, self.table, self.cache)
        self.assertEqual(got["sources"], [{"src": 0, "label": "Trailer A", "seconds": 60.0}, {"src": 1, "label": "Gameplay B", "seconds": 9.0}], "never another game's footage")
        opts = got["options"]
        self.assertEqual([(o["src"], o["what"]) for o in opts[:2]], [(1, "a car"), (0, "a city")], "what the matcher asked for comes first, best fit first")
        self.assertEqual(set(opts[0]), {"src", "at", "what", "seconds", "focus_x"})
        rest = [(o["src"], o["at"]) for o in opts[2:]]
        self.assertEqual(rest, sorted(rest), "then source by source in time order")
        self.assertLessEqual(len(opts), places.MAX_OPTIONS)
        for o in opts:
            row, end = self.table["sources"][o["src"]], o["at"] + 2.0
            self.assertTrue(any(a <= o["at"] and end <= b for a, b in footage.runs(row)), f"{o} sits inside one clear stretch")
            self.assertFalse(any(o["at"] < c < end for c in row["cuts"]), "no cut inside")
            self.assertFalse(any(a < end and b > o["at"] for a, b in row["dark"]), "not on a card")
            if row["trailer"]:
                self.assertTrue(o["at"] >= 3.0 and end <= 55.0, "not in a trailer's first 3 s or last 5 s")
            for j, other in enumerate(self.shots):
                if j != 1 and other["src"] == o["src"]:
                    self.assertFalse(o["at"] < other["at"] + 2.0 and other["at"] < end, f"{o} is footage shot {j + 1} already shows")
        self.assertEqual(sum(1 for o in opts if o["src"] == 0 and 20.0 <= o["at"] < 23.0), 1, "the 3 s stretch between two cuts is offered once")
        self.assertTrue(any(o["src"] == 0 and o["seconds"] == 14.92 for o in opts), "seconds is the length of the clear stretch the place sits in")
        self.assertEqual({o["src"] for o in places.options(self.shots, 3, self.table, self.cache)["options"]}, {2})

    def test_a_shot_that_borrows_footage_is_offered_the_footage_it_shows(self):
        shots = copy.deepcopy(self.shots)
        shots[3].update(subject="A Game With Nothing", fallback="Game One", file=str(self.a), src=0, at=45.0)
        got = places.options(shots, 3, self.table, self.cache)
        self.assertEqual([s["src"] for s in got["sources"]], [0, 1])
        moved = places.move(shots, 3, self.table, 1, 5.0, self.cache)
        self.assertEqual((moved["fallback"], moved["file"]), ("Game One", str(self.b)), "and still says whose footage it is showing")

    def test_a_move_is_checked_and_refused_in_plain_words(self):
        ok = places.move(self.shots, 1, self.table, 1, 5.004, self.cache)
        self.assertEqual((ok["file"], ok["at"], ok["src"], ok["credit"], ok["source"], ok["missing"], ok["fallback"]), (str(self.b), 5.0, 1, "Footage from B", "Gameplay B", False, None))
        self.assertEqual((ok["start"], ok["end"], ok["subject"]), (2.0, 4.0, "Game One"), "only the footage changes")
        self.assertEqual(self.shots[1]["src"], 0, "the plan handed in is not changed")
        self.assertEqual(places.move(self.shots, 1, self.table, 0, 10.1, self.cache)["at"], 10.1, "a nudge along the same footage")

        def no(src, at, *words):
            with self.assertRaises(places.MoveError) as cm:
                places.move(self.shots, 1, self.table, src, at, self.cache)
            for w in words:
                self.assertIn(w, str(cm.exception))

        no(2, 5.0, "not for this shot")           # another game's trailer
        no(9, 5.0, "not for this shot")
        no("0", 5.0, "not for this shot")
        no(True, 5.0, "not for this shot")
        no(0, "5", "in seconds")
        no(0, -1, "in seconds")
        no(0, float("nan"), "in seconds")
        no(0, 54.0, "too close to the end", "2.0 s", "55.0 s", "last 5 s")
        no(1, 8.0, "too close to the end", "8.8 s")
        no(0, 1.0, "first 3 s")
        no(0, 9.0, "a cut at 10.0 s")
        no(0, 29.0, "title card or black")
        self.a.unlink()
        no(0, 45.0, "no longer on this PC")

    def test_a_description_follows_the_shot_when_the_source_was_described(self):
        from engine import match
        row = self.table["sources"][1]
        match.save(match.cache_file(row, self.cache), row, [{"start": 0.0, "end": 4.0, "what": "a red car", "mood": "fast", "card": False},
                                                            {"start": 4.0, "end": 6.0, "what": "a logo", "mood": "", "card": True},
                                                            {"start": 6.0, "end": 8.8, "what": "a sunset", "mood": "calm", "card": False}], "test-model")
        moved = places.move(self.shots, 1, self.table, 1, 6.5, self.cache)
        self.assertEqual((moved["scene"], moved["source"]), ("a sunset", "Gameplay B · shows: a sunset"))
        whats = [o["what"] for o in places.options(self.shots, 0, self.table, self.cache)["options"] if o["src"] == 1]
        self.assertEqual(whats, ["a sunset"], "the car is what shot 3 shows, and the logo is never offered")

    def test_what_a_render_depends_on(self):
        sig = places.signature(self.shots)
        self.assertEqual(sig[0], [str(self.a), 5.0, None, 0.0, 2.0])
        moved = self.shots[:1] + [places.move(self.shots, 1, self.table, 0, 12.5, self.cache)] + self.shots[2:]
        self.assertNotEqual(places.signature(moved), sig)
        self.assertEqual(places.signature([dict(s, what="other words") for s in self.shots]), sig, "what a shot is called does not change the picture")


@unittest.skipUnless(HAVE, "needs ffmpeg and ffprobe")
class EditingAJob(FinalStages):
    """A real job at Review (fake planner, fake sources, the real Master, Footage and Assemble), edited."""

    PLAN = {"sounds": [], "zooms": [{"id": "z1", "t0": 0.5, "t1": 1.5, "amount": 1.4, "x": 0.5, "y": 0.5, "move": "hold"}],
            "music": {"track": None, "gain_db": 0, "start": 0, "fade_in": 0.5, "fade_out": 1.5}, "whoosh_on_cuts": False}

    def setUp(self):
        super().setUp()
        d = Path(self.tmp.name)
        burst(d / "app" / "sfx" / "earshot" / "impact__deep.wav")
        burst(d / "app" / "sfx" / "earshot" / "whoosh_fast__tight.wav")
        burst(d / "My Sounds" / "Pack" / "pop one.wav")
        (d / "Music").mkdir()
        write_wav(d / "Music" / "Song.wav", [(3.0, 0.3)])
        self.eng.sfx = sfx.Library(Path(self.dir), d / "app" / "sfx")  # a small set, so listing it is quick

    def finder(self, game, need, log):
        self.finds.append((game, round(need, 1)))
        return {"cost": 0.002, "sources": [{"file": str(self.clip), "label": "Test Trailer · Test Channel", "credit": "Footage from Test Channel",
                                           "seconds": 12.0, "cuts": [6.0], "dark": [(10.0, 11.0)], "trailer": False}]}

    def get(self, path, headers=None, token=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("GET", path + (("&" if "?" in path else "?") + f"token={TOKEN}" if token else ""), headers=headers or {})
        r = conn.getresponse()
        body = r.read()
        conn.close()
        return r, body

    def rerendered(self, jid):
        wait_until(lambda: self.eng.job_detail(jid)["job"]["stage"] == 8, timeout=120, msg="back at Review")
        return self.eng.job_detail(jid)

    def test_edit_render_again_and_approve(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        d = e.job_detail(jid)
        self.assertEqual(set(d), {"job", "source", "tics", "games", "publish", "popups", "cost", "credits", "voice", "video", "script", "chunks", "shots", "master", "history",
                                  "edit", "edit_state", "words", "cuts", "plate", "plate_old", "moved", "report", "research", "clips", "qc"})
        self.assertEqual((d["edit"], d["edit_state"]), (edit.empty(), {"can_edit": True, "changed": False, "rendering": False, "needs_render": False, "why": ""}))
        self.assertEqual((d["plate"], d["plate_old"], d["moved"]), (True, False, []))
        self.assertEqual(set(d["words"][0]), {"text", "start", "end", "stress", "c", "w"})
        self.assertEqual(" ".join(w["text"] for w in d["words"]), "HOOK LINE HERE SECOND BEAT HERE LAST BEAT HERE")
        self.assertTrue(all(s["src"] == 0 for s in d["shots"]), "every shot says which source its footage is from")
        self.assertEqual((len(d["cuts"]), d["cuts"][0]), (len(d["shots"]), 0.0))
        video = Path(self.dir) / "video" / f"job{jid}" / "short.mp4"
        plate = video.with_name("plate.mp4")
        made = (video.stat().st_mtime_ns, plate.stat().st_mtime_ns)

        # the plate: a small video, with byte ranges so the player can seek
        r, body = self.get(f"/api/jobs/{jid}/plate", {"Range": "bytes=0-99"})
        self.assertEqual((r.status, r.getheader("Content-Type"), len(body), r.getheader("Content-Range")[:11]), (206, "video/mp4", 100, "bytes 0-99/"))
        self.assertEqual(self.get(f"/api/jobs/{jid}/plate", token=False)[0].status, 401)
        self.assertEqual(self.get("/api/jobs/9999/plate")[0].status, 404)

        # saving a plan renders nothing and shows as changed
        s, body, _ = self.call("POST", f"/api/jobs/{jid}/edit", dict(self.PLAN, zooms=[dict(self.PLAN["zooms"][0], amount=3)]))
        self.assertEqual((s, body["error"]), (400, "zooms[0].amount: this must be from 1.05 to 2."))
        self.assertEqual(self.call("POST", f"/api/jobs/{jid}/edit", self.PLAN, token="wrong")[0], 401)
        s, d, _ = self.call("POST", f"/api/jobs/{jid}/edit", self.PLAN)
        self.assertEqual((s, d["edit"]["zooms"][0]["amount"], d["edit_state"]["changed"], d["job"]["status"]), (200, 1.4, True, "waiting"))
        self.assertEqual(video.stat().st_mtime_ns, made[0], "Save does not render")
        self.assertEqual(self.call("POST", f"/api/jobs/{jid}/edit", edit.empty())[1]["edit_state"]["changed"], False, "back to what the video was made with")
        self.call("POST", f"/api/jobs/{jid}/edit", self.PLAN)

        # rendering again runs at once, with Start off
        s, st, _ = self.call("POST", f"/api/jobs/{jid}/action", {"action": "rerender"})
        self.assertEqual((s, st["running"]), (200, False))
        job = next(j for j in st["jobs"] if j["id"] == jid)
        self.assertEqual((job["stage"], job["status"]), (7, "working"), "it holds the render slot like any render")
        seen: list[float] = []
        wait_until(lambda: seen.append(jobs_by(e)[jid]["progress"]) or jobs_by(e)[jid]["stage"] == 8, timeout=120, step=0.1, msg="back at Review")
        self.assertTrue(any(10 < p < 100 for p in seen), f"the board shows how far the render has got: {sorted(set(seen))}")
        e.job_action(jid, "rerender")
        now = e.job_detail(jid)["edit_state"]
        self.assertEqual((now["rendering"], now["can_edit"], now["why"]), (True, False, "The video is being rendered again. The editor opens when it has finished."))
        for action in ("approve", "rerender", "remaster", "retry"):
            s, body, _ = self.call("POST", f"/api/jobs/{jid}/action", {"action": action})
            self.assertEqual((s, body["error"]), (409, RENDERING), action)
        self.assertEqual(self.call("POST", f"/api/jobs/{jid}/edit", self.PLAN)[0], 409)
        self.assertEqual(self.call("POST", f"/api/jobs/{jid}/shots/0", {"src": 0, "at": 1.0})[0], 409)
        d = self.rerendered(jid)
        self.assertEqual((d["job"]["status"], d["job"]["note"], d["edit_state"]), ("waiting", "", {"can_edit": True, "changed": False, "rendering": False, "needs_render": False, "why": ""}))
        self.assertGreater(video.stat().st_mtime_ns, made[0], "a new video")
        self.assertEqual(plate.stat().st_mtime_ns, made[1], "the plate shows the shots, which did not change: it is not made again")
        self.assertTrue(self.lines(e, jid)[-1].startswith("Rendered again: "))
        self.assertFalse(e.state()["running"], "and Start is still off")

        # approving saves the video as it is now, even with a newer edit not yet rendered
        s, d, _ = self.call("POST", f"/api/jobs/{jid}/edit", dict(self.PLAN, zooms=[]))
        self.assertTrue(d["edit_state"]["changed"])
        self.assertEqual(self.call("POST", f"/api/jobs/{jid}/action", {"action": "approve"})[0], 200)
        d = e.job_detail(jid)
        self.assertEqual(Path(d["video"]["saved"]).read_bytes(), video.read_bytes(), "the current video is what is saved")
        self.assertEqual((d["job"]["status"], d["edit_state"]["can_edit"], d["edit_state"]["changed"], d["edit_state"]["why"]),
                         ("done", False, True, "This Short is already approved and saved."))
        self.assertEqual(self.call("POST", f"/api/jobs/{jid}/action", {"action": "rerender"})[0], 409)

    def test_moving_a_shot_and_the_routes_around_it(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        shots = e.job_detail(jid)["shots"]
        n = len(shots)
        s, got, _ = self.call("GET", f"/api/jobs/{jid}/shots/0/options")
        self.assertEqual((s, got["sources"]), (200, [{"src": 0, "label": "Test Trailer · Test Channel", "seconds": 12.0}]))
        need = shots[0]["end"] - shots[0]["start"]
        self.assertTrue(got["options"], "there are other places for it")
        for o in got["options"]:
            self.assertFalse(o["at"] < 6.0 < o["at"] + need, "never across the cut at 6 s")
            self.assertFalse(o["at"] < 11.0 and o["at"] + need > 10.0, "never on the card at 10 to 11 s")
            self.assertFalse(any(o["at"] < x["at"] + x["end"] - x["start"] and x["at"] < o["at"] + need for x in shots[1:]), "never footage another shot shows")
        self.assertEqual(self.call("GET", f"/api/jobs/{jid}/shots/{n}/options")[0], 404)
        self.assertEqual(self.call("GET", f"/api/jobs/{jid}/shots/0/options", token=None)[0], 401)

        # a thumbnail of that place, made once
        o = got["options"][0]
        r, jpg = self.get(f"/api/jobs/{jid}/frame?src={o['src']}&at={o['at']}")
        self.assertEqual((r.status, r.getheader("Content-Type"), jpg[:2]), (200, "image/jpeg", b"\xff\xd8"))
        size = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height", "-of", "csv=p=0", "-i", "pipe:0"], input=jpg, capture_output=True).stdout.decode().strip()
        self.assertEqual(size, "270,405", "270 wide, in the game picture's shape")
        kept = list((Path(self.dir) / "frames").iterdir())
        self.assertEqual(len(kept), 1)
        with mock.patch.object(procs, "run", side_effect=AssertionError("made twice")):
            self.assertEqual(self.get(f"/api/jobs/{jid}/frame?src={o['src']}&at={o['at']}")[1], jpg, "the second time it comes from the data folder")
        self.assertEqual(self.get(f"/api/jobs/{jid}/frame?src=0&at=1", token=False)[0].status, 401)
        self.assertEqual(self.get(f"/api/jobs/{jid}/frame?src=5&at=1")[0].status, 404)
        self.assertEqual(self.get(f"/api/jobs/{jid}/frame?src=x&at=1")[0].status, 400)
        self.assertEqual(self.get(f"/api/jobs/{jid}/frame")[0].status, 400)
        self.assertEqual(self.get(f"/api/jobs/{jid}/frame?src=0&at=500")[0].status, 404, "past the end of the footage")

        # a move that does not fit is refused and changes nothing
        for body, words in (({"src": 0, "at": 5.5}, "a cut at 6.0 s"), ({"src": 0, "at": 9.5}, "title card"), ({"src": 0, "at": 11.5}, "too close to the end"),
                            ({"src": 3, "at": 1.0}, "not for this shot"), ({"at": 1.0}, "not for this shot"), ({"src": 0}, "in seconds")):
            s, err, _ = self.call("POST", f"/api/jobs/{jid}/shots/0", body)
            self.assertEqual(s, 400, body)
            self.assertIn(words, err["error"])
        self.assertEqual(self.call("POST", f"/api/jobs/{jid}/shots/{n}", {"src": 0, "at": 1.0})[0], 404)
        self.assertEqual(e.job_detail(jid)["shots"], shots)

        # a move that fits is saved, shows as changed, and the next render makes a new plate
        plate = Path(self.dir) / "video" / f"job{jid}" / "plate.mp4"
        made = plate.stat().st_mtime_ns
        s, d, _ = self.call("POST", f"/api/jobs/{jid}/shots/0", {"src": o["src"], "at": o["at"]})
        self.assertEqual((s, d["shots"][0]["at"], d["shots"][0]["src"], d["edit_state"]["changed"], d["job"]["status"]), (200, o["at"], 0, True, "waiting"))
        self.assertFalse(d["plate"], "the plate still shows the old footage, so it does not count until the next render")
        self.assertEqual((d["plate_old"], d["moved"]), (True, [0]), "but it is still there to look at, and the detail says which shots it is old for")
        self.assertEqual(self.get(f"/api/jobs/{jid}/plate", {"Range": "bytes=0-99"})[0].status, 206, "the earlier plate is still served: the editor keeps showing it")
        on_board = next(j for j in self.call("GET", "/api/state")[1]["jobs"] if j["id"] == jid)
        self.assertEqual(on_board["edit_state"], d["edit_state"], "the board says the same about the job as its detail")
        self.assertEqual(d["shots"][1:], shots[1:])
        self.assertEqual(plate.stat().st_mtime_ns, made, "moving renders nothing")
        e.job_action(jid, "rerender")
        d = self.rerendered(jid)
        self.assertEqual((d["edit_state"]["changed"], d["job"]["note"], d["plate"], d["plate_old"], d["moved"]), (False, "", True, False, []))
        self.assertGreater(plate.stat().st_mtime_ns, made, "the shots changed, so the plate was made again")

    def test_sounds_music_and_folders_over_http(self):
        e, d = self.eng, Path(self.tmp.name)
        st = self.call("GET", "/api/state")[1]
        self.assertEqual((st["folders"]["sounds"], st["folders"]["music"]), ("", ""))
        s, got, _ = self.call("GET", "/api/sfx")
        self.assertEqual((s, set(got), got["packs"], got["pending"]), (200, {"sounds", "categories", "packs", "pending"}, ["Built in"], 0))
        self.assertEqual(self.call("GET", "/api/music")[1], {"tracks": []})
        for bad in ("relative", str(d / "no such folder"), 5):
            self.assertEqual(self.call("POST", "/api/settings", {"sounds_dir": bad})[0], 400, bad)
            self.assertEqual(self.call("POST", "/api/settings", {"music_dir": bad})[0], 400, bad)
        s, st, _ = self.call("POST", "/api/settings", {"sounds_dir": str(d / "My Sounds"), "music_dir": str(d / "Music")})
        self.assertEqual((s, st["folders"]["sounds"], st["folders"]["music"]), (200, str(d / "My Sounds"), str(d / "Music")))
        self.assertEqual(e.store.get_setting("sounds_dir"), str(d / "My Sounds"), "the choice is kept")

        got = self.call("GET", "/api/sfx")[1]
        self.assertEqual((got["packs"], len(got["sounds"])), (["Built in", "Pack"], 3))
        wait_until(lambda: self.call("GET", "/api/sfx")[1]["pending"] == 0, timeout=30, msg="the user's sounds measured in the background")
        pop = next(x for x in self.call("GET", "/api/sfx")[1]["sounds"] if x["name"] == "pop one")
        self.assertEqual((pop["category"], pop["pack"], pop["measured"]), ("Pops", "Pack", True))
        self.assertAlmostEqual(pop["onset"], 0.1, delta=0.003)
        whole = (d / "My Sounds" / "Pack" / "pop one.wav").read_bytes()
        r, body = self.get(f"/api/sfx/file?id={pop['id']}")
        self.assertEqual((r.status, r.getheader("Content-Type"), body), (200, "audio/wav", whole))
        r, body = self.get(f"/api/sfx/file?id={pop['id']}", {"Range": "bytes=10-19"})
        self.assertEqual((r.status, body, r.getheader("Content-Range")), (206, whole[10:20], f"bytes 10-19/{len(whole)}"))
        self.assertEqual(self.get(f"/api/sfx/file?id={pop['id']}", token=False)[0].status, 401)
        for bad in ("nope", "..%2F..%2Fpipeline.db", ""):
            self.assertEqual(self.get(f"/api/sfx/file?id={bad}")[0].status, 404, bad)
        self.assertEqual(self.get("/api/sfx/file")[0].status, 404)

        tracks = self.call("GET", "/api/music")[1]["tracks"]
        self.assertEqual([(t["name"], t["seconds"]) for t in tracks], [("Song", 3.0)])
        r, body = self.get(f"/api/music/file?id={tracks[0]['id']}", {"Range": "bytes=0-3"})
        self.assertEqual((r.status, body, r.getheader("Content-Type")), (206, b"RIFF", "audio/wav"))
        self.assertEqual(self.get("/api/music/file?id=nope")[0].status, 404)
        self.assertEqual(self.get(f"/api/music/file?id={tracks[0]['id']}", token=False)[0].status, 401)
        self.assertEqual(self.call("GET", "/api/sfx", token=None)[0], 401)
        self.assertEqual(self.call("GET", "/api/music", token="bad")[0], 401)

        # a plan may only name sounds and tracks that are there
        jid = self.at_review()
        e.set_running(False)
        plan = dict(self.PLAN, sounds=[{"id": "a", "sound": pop["id"], "t": 1.0, "align": "onset", "gain_db": 0, "max_s": None}],
                    music=dict(self.PLAN["music"], track=tracks[0]["id"]), whoosh_on_cuts=True)
        self.assertEqual(self.call("POST", f"/api/jobs/{jid}/edit", plan)[0], 200)
        s, body, _ = self.call("POST", f"/api/jobs/{jid}/edit", dict(plan, music=dict(plan["music"], start=3.0)))
        self.assertEqual((s, body["error"]), (400, "music.start: the track is only 3.0 s long."))
        e.job_action(jid, "rerender")
        d2 = self.rerendered(jid)
        self.assertEqual(d2["job"]["note"], "")
        line = self.lines(e, jid)[-1]
        self.assertRegex(line, r"sound mixed to -1[345]\.\d LUFS, peak -\d+\.\d dB, with \d+ sounds and music$", "the mix is measured and stays at the voice's loudness")
        self.assertEqual(self.call("POST", "/api/settings", {"sounds_dir": "", "music_dir": ""})[1]["folders"]["music"], "", "an empty path chooses no folder")
        s, body, _ = self.call("POST", f"/api/jobs/{jid}/edit", plan)
        self.assertEqual((s, body["error"]), (400, "sounds[0].sound: that sound is no longer in the library. Pick another."))
        e.job_action(jid, "rerender")  # the saved plan still names them: the render stops and says which, it never leaves a sound out
        note = self.rerendered(jid)["job"]["note"]
        self.assertTrue(note.startswith("The video was not rendered again. The sound “pop one” at 1.0 s could not be read"), note)
        self.assertEqual(self.call("POST", "/api/settings", {"sounds_dir": str(d / "My Sounds"), "music_dir": str(d / "Music")})[0], 200)
        e.job_action(jid, "rerender")
        self.assertEqual(self.rerendered(jid)["job"]["note"], "", "with the folders back it renders, and the note is cleared")

    def test_only_one_render_at_a_time_and_only_from_review(self):
        e = self.eng
        sample = e.create_job(title="sample", channel="x", multiple=3.0, stage=8, status="waiting", progress=100)
        d = e.job_detail(sample)
        self.assertEqual((d["edit"], d["words"], d["plate"]), (edit.empty(), [], False))
        self.assertEqual(d["edit_state"], {"can_edit": False, "changed": False, "rendering": False, "needs_render": False, "why": "This is a sample job. It has no real video to edit."})
        for path, body in ((f"/api/jobs/{sample}/edit", edit.empty()), (f"/api/jobs/{sample}/action", {"action": "rerender"}), (f"/api/jobs/{sample}/shots/0", {"src": 0, "at": 1})):
            s, err, _ = self.call("POST", path, body)
            self.assertIn(s, (404, 409), path)
        self.assertEqual(self.call("POST", f"/api/jobs/{sample}/edit", edit.empty())[1]["error"], "This is a sample job. It has no real video to edit.")
        self.assertEqual(self.call("GET", f"/api/jobs/{sample}/plate")[0], 404)

        jid = self.at_review()
        e.set_running(False)
        other = self.at_review()
        e.set_running(False)
        going, release = threading.Event(), threading.Event()
        real = assemble.render

        def slow(*a, **kw):
            going.set()
            release.wait(30)
            return real(*a, **kw)

        with mock.patch.object(assemble, "render", slow):
            e.job_action(jid, "rerender")
            self.assertTrue(going.wait(10))
            with self.assertRaises(ApiError) as cm:
                e.job_action(other, "rerender")
            self.assertEqual((cm.exception.status, cm.exception.message), (409, "Another video is rendering."))
            # a third job that reaches Assemble meanwhile waits for the slot, as it would behind any render
            with e.cond:
                e.store.update_job(other, stage=7, status="queued", video=None, rendered=None)
            e.set_running(True)
            time.sleep(0.3)
            self.assertEqual((jobs_by(e)[other]["stage"], jobs_by(e)[other]["status"]), (7, "queued"))
            release.set()
            self.rerendered(jid)
            self.reviewed(other)
        self.assertEqual(e.job_detail(jid)["edit_state"]["rendering"], False)

    def test_a_failed_render_leaves_the_video_it_had(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        video = Path(self.dir) / "video" / f"job{jid}" / "short.mp4"
        before = video.read_bytes()
        with mock.patch.object(assemble, "render", side_effect=assemble.AssembleError("ffmpeg could not render the Short.")):
            e.job_action(jid, "rerender")
            d = self.rerendered(jid)
        self.assertEqual((d["job"]["status"], d["job"]["note"]), ("waiting", "The video was not rendered again. ffmpeg could not render the Short."))
        self.assertEqual((video.read_bytes(), d["edit_state"]["can_edit"]), (before, True))
        self.assertEqual(self.lines(e, jid)[-1], "The video was not rendered again: ffmpeg could not render the Short.")
        with mock.patch.object(assemble, "render", side_effect=assemble.MissingFootage([2])):
            e.job_action(jid, "rerender")
            d = self.rerendered(jid)
        self.assertIn("Shot 3's footage file is no longer on this PC", d["job"]["note"])
        self.assertFalse(any(s["missing"] for s in d["shots"]), "the plan is left as it was, for the user to move the shot")
        e.job_action(jid, "rerender")
        self.assertEqual(self.rerendered(jid)["job"]["note"], "", "a good render clears the note")

    def child_running(self, started: threading.Event):
        """A stand-in for the render: a real ffmpeg that would run for a minute, started the way the render starts its own."""
        def render(*a, **kw):
            started.set()
            procs.run(["ffmpeg", "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc2=s=64x64:r=5:d=60", "-f", "null", "-"], capture_output=True, stdin=subprocess.DEVNULL)
            raise AssertionError("the render was not ended")
        return render

    def test_removing_the_job_ends_its_render(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        started = threading.Event()
        with mock.patch.object(assemble, "render", self.child_running(started)):
            e.job_action(jid, "rerender")
            self.assertTrue(started.wait(10))
            wait_until(lambda: e._procs._live, msg="the child process")
            t0 = time.monotonic()
            e.job_action(jid, "remove")
            wait_until(lambda: not e._procs._live and not any(t.name == f"rerender-{jid}" and t.is_alive() for t in threading.enumerate()), timeout=10, msg="the render to end")
            self.assertLess(time.monotonic() - t0, 5.0)
        self.assertNotIn(jid, jobs_by(e))
        self.assertNotIn(jid, e._rerendering)
        wait_until(lambda: not (Path(self.dir) / "video" / f"job{jid}").exists(), msg="its folder gone")

    def test_stopping_the_engine_ends_the_render_and_the_job_is_back_at_review_with_its_video(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        video = Path(self.dir) / "video" / f"job{jid}" / "short.mp4"
        before = video.read_bytes()
        started = threading.Event()
        with mock.patch.object(assemble, "render", self.child_running(started)):
            e.job_action(jid, "rerender")
            self.assertTrue(started.wait(10))
            wait_until(lambda: e._procs._live, msg="the child process")
            child = next(iter(e._procs._live))
            e.stop()
            self.assertIsNotNone(child.poll(), "its ffmpeg was ended with the engine")
        e2 = self.engine(start=False, data=self.dir)
        d = e2.job_detail(jid)
        self.assertEqual((d["job"]["stage"], d["job"]["status"], d["edit_state"]["can_edit"]), (8, "waiting", True))
        self.assertEqual(video.read_bytes(), before)
        self.assertEqual(d["history"][-1]["text"], "Engine restarted while the video was being rendered again. The earlier video is kept")

    def test_a_short_from_before_the_editor_opens_and_becomes_editable_when_rendered_again(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        with e.cond:  # as 0.12.1 left it: no table of sources, no record of the render, no src on the shots
            old = [{k: v for k, v in s.items() if k != "src"} for s in e.store.job(jid)["shots"]]
            e.store.update_job(jid, shots=old, sources=None, rendered=None)
        (Path(self.dir) / "video" / f"job{jid}" / "plate.mp4").unlink()
        s, d, _ = self.call("GET", f"/api/jobs/{jid}")
        self.assertEqual(s, 200)
        self.assertEqual(d["edit_state"], {"can_edit": False, "changed": False, "rendering": False, "needs_render": True, "why": "Made by an older version. Render it again to edit."})
        self.assertEqual((d["edit"], d["words"], d["cuts"], d["plate"]), (edit.empty(), [], [], False))
        self.assertNotIn("src", d["shots"][0])
        for method, path, body in (("POST", f"/api/jobs/{jid}/edit", self.PLAN), ("POST", f"/api/jobs/{jid}/shots/0", {"src": 0, "at": 1.0}), ("GET", f"/api/jobs/{jid}/shots/0/options", None)):
            s, err, _ = self.call(method, path, body)
            self.assertEqual((s, err["error"]), (409, OLD_JOB), path)
        self.assertEqual(self.call("GET", f"/api/jobs/{jid}/plate")[0], 404)
        self.assertEqual(self.get(f"/api/jobs/{jid}/frame?src=0&at=1")[0].status, 404)
        said, read = [], places.table_from_shots
        def reading(*a, **kw):  # the minute in which the progress bar stands still: the board must say what is going on
            said.append(next(j for j in e.state()["jobs"] if j["id"] == jid)["edit_state"])
            return read(*a, **kw)
        with mock.patch.object(places, "table_from_shots", reading):
            self.assertEqual(self.call("POST", f"/api/jobs/{jid}/action", {"action": "rerender"})[0], 200, "rendering it again is allowed, and is the cure")
            d = self.rerendered(jid)
        self.assertEqual(len(said), 1)
        self.assertEqual((said[0]["rendering"], said[0]["can_edit"], said[0]["needs_render"]), (True, False, False))
        self.assertIn("Reading this Short's footage again first", said[0]["why"])
        self.assertEqual((d["edit_state"], d["job"]["note"]), ({"can_edit": True, "changed": False, "rendering": False, "needs_render": False, "why": ""}, ""))
        self.assertTrue(d["plate"] and d["words"] and all(s["src"] == 0 for s in d["shots"]))
        got = self.call("GET", f"/api/jobs/{jid}/shots/0/options")[1]
        self.assertEqual([s["label"] for s in got["sources"]], ["Test Trailer · Test Channel"], "the source's name was read back off the shots")
        self.assertTrue(got["options"])
        self.assertEqual(self.call("POST", f"/api/jobs/{jid}/edit", self.PLAN)[0], 200)

    def test_a_rebuilt_voice_track_throws_the_render_record_away_but_keeps_the_edit(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        self.call("POST", f"/api/jobs/{jid}/edit", self.PLAN)
        e.job_action(jid, "remaster")
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 5, timeout=30, msg="back at Shot plan")
        d = e.job_detail(jid)
        self.assertEqual((d["video"], d["words"], d["plate"], d["edit_state"]["changed"], d["edit_state"]["can_edit"]), (None, [], False, False, False))
        self.assertEqual(d["edit"]["zooms"][0]["id"], "z1")
        e.set_running(True)
        d = self.reviewed(jid)
        self.assertEqual((d["edit_state"]["changed"], d["edit"]["zooms"][0]["id"]), (False, "z1"), "the new video was rendered with the saved edit")


if __name__ == "__main__":
    unittest.main()
