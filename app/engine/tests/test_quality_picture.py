"""Framing (where a shot's picture sits across its footage) and the check of the finished video.

Nothing here reaches the network: the model that finds a subject, the one that judges a shot and the frame
grabbers are all stand-ins, except where a test says it runs ffmpeg on a small picture made on the spot.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from engine import assemble, footage, framing, match, places, qc
from engine.openrouter import ModelError
from engine.stages import footage_worker, real_assemble, real_master, shots_worker

from .helpers import TOKEN, Gauge, instrumented_stages, quiet, wait_until
from .test_final import FinalStages, clip, fake_planner
from .test_master import HAVE_FFMPEG, seed_voiced_job

WIDE = "1920:1080:0:0"   # a source row's `crop` that says "16:9" without a real file to measure


def two_tone(path: Path, seconds: float = 6.0, size: str = "320x360") -> Path:
    """A wide test picture whose left half is red and right half blue, so a crop's place can be read off its colour."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=red:s={size}:r=30:d={seconds}", "-f", "lavfi", "-i", f"color=blue:s={size}:r=30:d={seconds}",
                    "-filter_complex", "hstack", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)], check=True, stdin=subprocess.DEVNULL)
    return path


def colour(image: Path, at: float = 0.0, crop: str = "") -> tuple[int, int, int]:
    """The average colour of a picture (or of a video frame at a time), as (r, g, b)."""
    p = subprocess.run(["ffmpeg", "-v", "error", *(["-ss", f"{at}"] if at else []), "-i", str(image), "-frames:v", "1", "-vf", f"{crop}scale=1:1:flags=area", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                       capture_output=True, check=True, stdin=subprocess.DEVNULL)
    return tuple(p.stdout[:3])  # type: ignore[return-value]


class FocusAndTheCrop(unittest.TestCase):
    def test_a_focus_is_a_number_from_0_to_1_and_anything_else_is_the_middle(self):
        for shot, want in (({}, None), ({"focus_x": None}, None), ({"focus_x": 0.3}, 0.3), ({"focus_x": 0}, 0.0), ({"focus_x": 1}, 1.0), ({"focus_x": -0.2}, 0.0),
                           ({"focus_x": 7}, 1.0), ({"focus_x": "0.3"}, None), ({"focus_x": True}, None), ({"focus_x": float("nan")}, None), ({"focus_x": float("inf")}, None)):
            self.assertEqual(assemble.focus_of(shot), want, shot)

    def test_how_much_of_a_picture_shows_and_how_far_it_can_slide(self):
        self.assertAlmostEqual(assemble.visible_share(1920, 1080), 0.375)
        self.assertAlmostEqual(assemble.visible_share(1920, 816), 0.2833, places=4)
        self.assertEqual(assemble.visible_share(1080, 1920), 1.0, "an upright picture shows whole across")
        self.assertEqual(assemble.visible_share(0, 0), 1.0)
        self.assertEqual(assemble.settle_focus(0.0, 0.375), 0.1875, "the strip's centre cannot sit nearer an edge than half the strip")
        self.assertEqual(assemble.settle_focus(1.0, 0.375), 0.8125)
        self.assertEqual(assemble.settle_focus(0.4, 0.375), 0.4)
        self.assertIsNone(assemble.settle_focus(None, 0.375))
        self.assertIsNone(assemble.settle_focus(0.2, 1.0), "nothing to slide")

    def test_a_shot_without_a_focus_gets_exactly_the_filter_it_always_had(self):
        old = ("split=2[g3][b3];[g3]scale=1080:1620:force_original_aspect_ratio=increase:flags=lanczos,crop=1080:1620[gg3];"
               "[b3]scale=270:74:force_original_aspect_ratio=increase,crop=270:74,boxblur=10:2,eq=brightness=-0.12:saturation=0.8,scale=1080:300[bb3];"
               "[gg3][bb3]vstack=inputs=2,drawbox=x=0:y=1617:w=1080:h=6:color=black:t=fill")
        self.assertEqual(assemble.frame_filter(3), old)
        self.assertEqual(assemble.frame_filter(3, focus=None), old)
        zoom = ("1+0.2", "0.5", "0.5")
        for plate in (False, True):
            self.assertEqual(assemble.shot_graph(2, "", 120, plate=plate), assemble.shot_graph(2, "", 120, plate=plate, focus=None))
            self.assertEqual(assemble.shot_graph(2, "", 120, zoom, plate), assemble.shot_graph(2, "", 120, zoom, plate, focus=assemble.focus_of({"focus_x": "junk"})))
            self.assertNotIn(":x=", assemble.shot_graph(2, "", 120, plate=plate))

    def test_a_focus_moves_the_crop_and_nothing_else(self):
        slid = ":x='max(0,min(iw-1080,iw*0.2500-540))'"
        self.assertEqual(assemble.frame_filter(3, focus=0.25), assemble.frame_filter(3).replace("crop=1080:1620[gg3]", f"crop=1080:1620{slid}[gg3]"))
        self.assertIn(slid, assemble.frame_filter(0, band=0, focus=0.25))
        for plate in (False, True):   # zoomed or not, with a plate or not: one crop, before the zoom and before the plate is split off
            for zoom in (None, ("1+0.2", "0.5", "0.5")):
                g = assemble.shot_graph(1, "crop=1920:800:0:140,", 90, zoom, plate, focus=0.25)
                self.assertEqual(g.count(slid), 1, g)
                self.assertLess(g.index("crop=1920:800:0:140"), g.index(slid), "inside the source's own black bars")

    def test_the_signature_only_grows_for_a_shot_that_was_slid(self):
        shot = {"file": "a.mp4", "at": 1.0, "crop": None, "start": 0.0, "end": 2.0}
        self.assertEqual(places.signature([shot, dict(shot, focus_x=None)]), [["a.mp4", 1.0, None, 0.0, 2.0]] * 2, "a Short rendered before framing still matches its record")
        self.assertEqual(places.signature([dict(shot, focus_x=0.3)]), [["a.mp4", 1.0, None, 0.0, 2.0, 0.3]])

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_the_render_the_plate_and_the_thumbnail_all_show_the_slid_picture(self):
        from .test_blip import write_wav
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            wide = two_tone(d / "wide.mp4")
            write_wav(d / "voice.wav", [(2.0, 0.2)], rate=48000)
            reds = []
            for focus in (None, 0.0, 1.0):
                plan = [{"start": 0.0, "end": 2.0, "file": str(wide), "at": 1.0, "credit": None, "missing": False, "focus_x": focus}]
                assemble.render(plan, d / "voice.wav", [{"start": 0.0, "end": 2.0}], [""], d / "out" / "short.mp4", nvenc=False, plate=d / "out" / "plate.mp4")
                game = "crop=iw:ih*27/32:0:0,"
                reds.append((colour(d / "out" / "short.mp4", 1.0, game), colour(d / "out" / "plate.mp4", 1.0, game), colour(places.frame({"file": str(wide)}, 1.0, d / "frames", focus))))
            for video, plate, thumb in (reds[1],):
                for r, _g, b in (video, plate, thumb):
                    self.assertGreater(r, 150, "slid to the left edge: all red")
                    self.assertLess(b, 60)
            for r, _g, b in reds[2]:
                self.assertGreater(b, 150, "slid to the right edge: all blue")
                self.assertLess(r, 60)
            for r, _g, b in reds[0]:
                self.assertTrue(60 < r < 200 and 60 < b < 200, f"no focus: the middle, half red and half blue ({r}, {b})")
            self.assertEqual(places.frame({"file": str(wide)}, 1.0, d / "frames"), places.frame({"file": str(wide)}, 1.0, d / "frames", None), "the middle keeps the name it always had")
            self.assertNotEqual(places.frame({"file": str(wide)}, 1.0, d / "frames", 0.0), places.frame({"file": str(wide)}, 1.0, d / "frames", 1.0))
            self.assertEqual(footage.picture_size(str(wide)), (640, 360))
            self.assertEqual(footage.picture_size(str(wide), "600:300:20:30"), (600, 300), "less its black bars")
            self.assertIsNone(footage.picture_size(str(d / "gone.mp4")))


class ReadingTheSubject(unittest.TestCase):
    def test_boxes_are_read_as_far_as_they_can_be(self):
        self.assertEqual(framing.boxes_of([[310, 540], [900, 700]]), [(0.31, 0.54), (0.7, 0.9)])
        self.assertEqual(framing.boxes_of([[-50, 2000]]), [(0.0, 1.0)])
        self.assertEqual(framing.boxes_of([[1, 2, 3], "x", [True, 5], [5, 5], None, [100, "200"]]), [])
        self.assertEqual(framing.boxes_of("nonsense"), [])
        self.assertEqual(len(framing.boxes_of([[0, 100], [200, 300], [400, 500], [600, 700]])), 3)
        self.assertEqual(framing.boxes_of([[0.2, 0.4]], 1.0), [(0.2, 0.4)], "a saved list holds them from 0 to 1")

    def test_a_frame_list_must_answer_every_frame_once(self):
        good = json.dumps({"frames": [{"n": 2, "framing": "gameplay", "subjects": [[1, 999]]}, {"n": 1, "framing": "subject", "subjects": [[100, 300]]}]})
        self.assertEqual(framing.parse_frames("```json\n" + good + "\n```", 2), [{"framing": "subject", "boxes": [(0.1, 0.3)]}, {"framing": "gameplay", "boxes": []}])
        self.assertEqual(framing.parse_frames(json.dumps({"frames": [{"n": 1, "framing": "portrait"}]}), 1), [{"framing": "unknown", "boxes": []}])
        for bad in ("not json", "[]", json.dumps({"frames": [{"n": 1}]}), json.dumps({"frames": [{"n": 1}, {"n": 1}]}), json.dumps({"frames": [{"n": 3}, {"n": 1}]}), json.dumps({"frames": [{"n": True}, {"n": 2}]})):
            with self.assertRaises(ModelError, msg=bad):
                framing.parse_frames(bad, 2)

    def test_the_scene_log_reads_framing_and_never_rejects_a_reply_for_it(self):
        text = json.dumps({"scenes": [{"n": 1, "what": "a man at a desk", "mood": "calm", "card": False, "framing": "subject", "subjects": [[700, 900]]},
                                      {"n": 2, "what": "a fight seen from above", "framing": "gameplay", "subjects": [[0, 10]]}, {"n": 3, "what": "old style reply"}]})
        got = match.parse_scenes(text, 3)
        self.assertEqual([(s["framing"], s["boxes"]) for s in got], [("subject", [(0.7, 0.9)]), ("gameplay", []), ("unknown", [])])

    def test_a_talking_head_scene_is_kept_off_screen_like_a_card(self):
        text = json.dumps({"scenes": [{"n": 1, "what": "a man in a suit answers questions on a news set", "talking": True, "framing": "subject", "subjects": [[400, 600]]},
                                      {"n": 2, "what": "a console on a white table", "talking": False}, {"n": 3, "what": "a game character speaks", "talking": "yes"}]})
        self.assertEqual([(s["card"], s["talking"]) for s in match.parse_scenes(text, 3)], [(True, True), (False, False), (False, False)])
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / "abc.mp4").write_bytes(b"x" * 500)
            src = {"file": str(cache / "abc.mp4"), "seconds": 20.0, "cuts": [10.0], "trailer": False, "crop": WIDE, "label": "News", "credit": None, "dark": []}
            def ask(body):
                if isinstance(body["messages"][0]["content"], list):   # the scene log: the first scene is an interview
                    n = sum(1 for part in body["messages"][0]["content"] if part["type"] == "image_url")
                    return {"text": json.dumps({"scenes": [{"n": k + 1, "what": f"scene {k}", "talking": k < n // 2} for k in range(n)]}), "cost": 0.0}
                return {"text": "no usable answer", "cost": 0.0}   # the matcher: shots then go in order, around the interview

            shots = [{"start": 0.0, "end": 2.0, "words": "a"}, {"start": 2.0, "end": 4.0, "words": "b"}]
            match.run("Take-Two", shots, [src], lambda t: None, model="m", cache=cache, ask=ask, snapper=lambda p, at, crop: b"j", kind="company")
            self.assertEqual((min(a for a, _ in src["dark"]), max(b for _, b in src["dark"])), (0.0, 10.0), "the interview's stretch is off limits, like a card")
            placed = footage.fill(shots, [src])
            self.assertTrue(all(s["at"] >= 10.0 for s in placed), [s["at"] for s in placed])
            self.assertTrue(all(not s["talking"] for s in places._scenes(dict(src, subject="Take-Two"), cache)), "nor is it offered in the editor or to the check's swaps")

    def test_the_picker_for_news_subjects_is_told_never_to_take_a_talking_head(self):
        prompt = footage.SUBJECT_PROMPT.format(n=2)
        for words in ("mainly a person talking", "an interview", "news-desk", "a panel", "podcast", "bad dubbing", "nobody is speaking to the camera"):
            self.assertTrue(words in prompt, words)
        self.assertLess(prompt.index("Acceptable"), prompt.index("mainly a person talking"))
        self.assertTrue("Nothing is better than the wrong thing" in prompt, "with nothing clean to pick it picks nothing, and the subject borrows other footage as before")

    def test_describing_sees_the_whole_frame_and_keeps_where_the_subject_is(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / "abc.mp4").write_bytes(b"x" * 500)
            src = {"file": str(cache / "abc.mp4"), "seconds": 20.0, "cuts": [10.0], "trailer": False, "crop": WIDE}
            asked = []

            def ask(body):
                asked.append(body)
                n = sum(1 for part in body["messages"][0]["content"] if part["type"] == "image_url")
                return {"text": json.dumps({"scenes": [{"n": k + 1, "what": "a woman by a window", "framing": "subject", "subjects": [[700, 900]]} for k in range(n)]}), "cost": 0.01}

            got = match.describe(src, "Test Game", "m", ask, lambda path, at, crop: b"jpeg")
            self.assertEqual(len(asked), 1, "still one request per source")
            self.assertIn('"subjects"', asked[0]["messages"][0]["content"][0]["text"])
            self.assertTrue(all(s["framing"] == "subject" and s["focus_x"] == 0.8 and s["boxes"] == [[0.7, 0.9]] for s in got["scenes"]), got["scenes"])
            path = match.cache_file(src, cache)
            match.save(path, src, got["scenes"], "m")
            self.assertEqual(match.load(path, src), got["scenes"] if "mood" in got["scenes"][0] else None)
            self.assertEqual(match.VERSION, 2, "lists made when the model only saw the middle strip are described again")


class WhereTheStripGoes(unittest.TestCase):
    S = 0.375

    def test_one_subject_is_centred_inside_the_picture(self):
        self.assertIsNone(framing.aim([], self.S))
        self.assertIsNone(framing.aim([(0.1, 0.2)], 1.0), "an upright source: nothing to slide")
        self.assertAlmostEqual(framing.aim([(0.6, 0.8)], self.S), 0.7)
        self.assertAlmostEqual(framing.aim([(0.0, 0.1)], self.S), 0.1875, msg="kept inside the left edge")
        self.assertAlmostEqual(framing.aim([(0.9, 1.0)], self.S), 0.8125)
        self.assertAlmostEqual(framing.aim([(0.2, 0.9)], self.S), 0.55, msg="wider than the strip: its middle")

    def test_a_second_subject_is_taken_in_only_when_both_fit(self):
        self.assertAlmostEqual(framing.aim([(0.5, 0.6), (0.65, 0.75)], self.S), 0.625, msg="both fit: centred on the pair")
        self.assertAlmostEqual(framing.aim([(0.3, 0.45), (0.75, 0.9)], self.S), 0.375, msg="they do not: the first is kept whole, never the gap between them")

    def test_a_row_listed_left_to_right_shows_as_many_as_fit_nearest_the_middle(self):
        self.assertTrue(framing.in_a_row([(0.1, 0.2), (0.4, 0.5), (0.7, 0.8)]))
        self.assertFalse(framing.in_a_row([(0.4, 0.5), (0.1, 0.2), (0.7, 0.8)]))
        self.assertFalse(framing.in_a_row([(0.1, 0.2), (0.4, 0.5)]))
        self.assertAlmostEqual(framing.aim([(0.15, 0.3), (0.4, 0.55), (0.7, 0.85)], self.S), 0.475, msg="none fit together: the middle one, not the first listed")
        self.assertAlmostEqual(framing.aim([(0.2, 0.3), (0.35, 0.5), (0.7, 0.85)], self.S), 0.35, msg="two fit together: those two")

    def test_across_a_shot_the_strip_holds_the_subject_the_whole_time(self):
        self.assertIsNone(framing.hold([[], [], []], self.S))
        self.assertAlmostEqual(framing.hold([[(0.5, 0.6)], [(0.55, 0.65)], [(0.6, 0.7)]], self.S), 0.6, msg="it drifts inside one strip: the strip covers all of it")
        self.assertAlmostEqual(framing.hold([[(0.1, 0.2)], [(0.2, 0.3)], [(0.8, 0.9)]], self.S), 0.2, msg="it crosses the frame: where it stays longest")
        self.assertAlmostEqual(framing.hold([[(0.0, 0.1)], [(0.45, 0.55)], [(0.9, 1.0)]], self.S), 0.5, msg="it is never in one place: the middle look decides")
        self.assertAlmostEqual(framing.hold([[], [(0.7, 0.8)], []], self.S), 0.75, msg="looks with no subject say nothing")
        self.assertEqual(framing.kind_over(["gameplay", "gameplay", "subject"]), "gameplay")
        self.assertEqual(framing.kind_over(["gameplay", "subject", "unknown"]), "subject")
        self.assertEqual(framing.kind_over(["unknown", "unknown", "gameplay"]), "unknown")
        self.assertEqual(framing.look_times(10.0, 2.0), [10.24, 11.0, 11.76], "the shot's own stretch, not the scene's middle")


class FramingTheShots(unittest.TestCase):
    def shots(self):
        shot = lambda n, **kw: dict({"start": n * 2.0, "end": n * 2.0 + 2.0, "file": f"t{n}.mp4", "at": 10.0, "crop": WIDE, "missing": False}, **kw)
        return [shot(0), shot(1), shot(2), shot(3, crop="1080:1920:0:0"), shot(4, file=None, at=None, missing=True), shot(5, clip=True)]

    def test_gameplay_is_left_alone_and_the_rest_are_looked_at_over_their_own_length(self):
        scenes = {"t0.mp4": [{"start": 0, "end": 60, "framing": "gameplay", "focus_x": None}], "t1.mp4": [{"start": 0, "end": 60, "framing": "subject", "focus_x": 0.3}]}
        snaps, asked = [], []

        def looker(logged, frames):
            asked.append((logged, len(frames)))
            return {"cost": 0.02, "frames": [{"framing": "subject", "boxes": [(0.7, 0.8)]}] * len(frames)}

        got = framing.apply(self.shots(), lambda s: scenes.get(s["file"]), lambda t: None, looker=looker, snapper=lambda p, at, crop: snaps.append((p.name, at)) or b"j", about=lambda s: "a game")
        out = got["shots"]
        self.assertEqual((out[0]["framing"], out[0]["focus_x"]), ("gameplay", None), "gameplay stays in the middle and is not looked at")
        self.assertEqual([(s["framing"], s["focus_x"]) for s in (out[1], out[2], out[5])], [("subject", 0.75)] * 3, "a clip shot is framed like any other")
        self.assertNotIn("focus_x", out[3], "an upright source has nothing to slide")
        self.assertNotIn("focus_x", out[4], "nor has a shot without footage")
        self.assertEqual(asked, [("a game", 9)], "three shots, three frames each, one request")
        self.assertEqual(sorted({n for n, _ in snaps}), ["t1.mp4", "t2.mp4", "t5.mp4"])
        self.assertEqual([at for n, at in snaps if n == "t1.mp4"], [10.24, 11.0, 11.76])
        self.assertEqual((got["looked"], got["frames"], got["cost"]), (3, 9, 0.02))

    def test_without_a_looker_a_shot_takes_its_scenes_place_and_an_unframed_short_gains_nothing(self):
        scenes = {"t1.mp4": [{"start": 0, "end": 60, "framing": "subject", "focus_x": 0.05}]}
        out = framing.apply(self.shots(), lambda s: scenes.get(s["file"]), lambda t: None)["shots"]
        self.assertEqual((out[1]["framing"], out[1]["focus_x"]), ("subject", 0.1875), "kept inside the picture")
        self.assertEqual(out[2], self.shots()[2], "nothing known: not a key is added, so it renders as it always did")

    def test_a_looker_that_fails_costs_what_it_spent_and_leaves_the_shots_where_they_were(self):
        said = []

        def looker(logged, frames):
            e = ModelError("The model's frame list was not in the expected format.")
            e.cost = 0.03
            raise e

        got = framing.apply(self.shots(), lambda s: None, said.append, looker=looker, snapper=lambda p, at, crop: b"j")
        self.assertEqual(got["cost"], 0.03)
        self.assertEqual(got["shots"], self.shots())
        self.assertIn("keep where their scene put them", said[0])

    def test_look_asks_again_once_and_then_gives_up(self):
        replies = iter(["rubbish", json.dumps({"frames": [{"n": 1, "framing": "subject", "subjects": [[100, 200]]}]}), "rubbish", "rubbish"])
        ask = lambda body: {"text": next(replies), "cost": 0.01}
        self.assertEqual(framing.look("a game", [b"j"], "m", ask), {"frames": [{"framing": "subject", "boxes": [(0.1, 0.2)]}], "cost": 0.02})
        with self.assertRaises(ModelError) as cm:
            framing.look("a game", [b"j"], "m", ask)
        self.assertEqual(cm.exception.cost, 0.02)


class SlidingByHand(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name)
        (self.cache / "aaa.mp4").write_bytes(b"x" * 500)
        src = {"file": str(self.cache / "aaa.mp4"), "label": "Trailer A", "credit": None, "seconds": 60.0, "cuts": [20.0, 40.0], "dark": [], "trailer": False, "crop": WIDE}
        self.table = places.table([{"name": "Game", "shots": [0, 1]}], {"Game": [src]}, None, 2)
        shot = lambda start, at: {"start": start, "end": start + 2.0, "subject": "Game", "file": src["file"], "at": at, "missing": False, "crop": WIDE}
        self.shots = places.with_src([shot(0.0, 5.0), shot(2.0, 25.0)], self.table)
        scenes = [{"start": 0.0, "end": 20.0, "what": "a man on the left", "mood": "", "card": False, "framing": "subject", "focus_x": 0.25, "boxes": []},
                  {"start": 20.08, "end": 40.0, "what": "a fight", "mood": "", "card": False, "framing": "gameplay", "focus_x": None, "boxes": []},
                  {"start": 40.08, "end": 59.8, "what": "a face far right", "mood": "", "card": False, "framing": "subject", "focus_x": 0.95, "boxes": []}]
        match.save(match.cache_file(src, self.cache), src, scenes, "m")

    def test_a_slide_is_kept_inside_the_footage(self):
        self.assertEqual(places.slide_room(self.table["sources"][0]), (0.1875, 0.8125))
        self.assertEqual(places.slide_room({"file": "x.mp4", "crop": "1080:1920:0:0"}), (0.5, 0.5))
        self.assertEqual(places.slide_room({"file": str(self.cache / "gone.mp4")}), (0.5, 0.5), "a size that cannot be read: nothing to slide")
        self.assertEqual(places.slide(self.shots, 0, self.table, 0.3)["focus_x"], 0.3)
        self.assertEqual(places.slide(self.shots, 0, self.table, 0.0)["focus_x"], 0.1875)
        self.assertEqual(places.slide(self.shots, 0, self.table, 1)["focus_x"], 0.8125)
        self.assertIsNone(places.slide([dict(self.shots[0], focus_x=0.3)], 0, self.table, None)["focus_x"], "None = back to the middle")
        for bad in ("left", True, 1.5, -0.1, float("nan")):
            with self.assertRaises(places.MoveError, msg=str(bad)):
                places.slide(self.shots, 0, self.table, bad)
        with self.assertRaises(places.MoveError):
            places.slide([dict(self.shots[0], src=None)], 0, self.table, 0.3)

    def test_other_footage_starts_on_its_own_scenes_subject_and_a_nudge_keeps_its_place(self):
        slid = [dict(self.shots[0], focus_x=0.6, framing="subject"), self.shots[1]]
        self.assertEqual(places.move(slid, 0, self.table, 0, 6.0, self.cache)["focus_x"], 0.6, "nudged inside one scene")
        moved = places.move(slid, 0, self.table, 0, 45.0, self.cache)
        self.assertEqual((moved["focus_x"], moved["framing"]), (0.8125, "subject"), "another scene: its own subject, inside the picture")
        moved = places.move(slid, 0, self.table, 0, 30.0, self.cache)
        self.assertEqual((moved["focus_x"], moved["framing"]), (None, "gameplay"))
        opts = places.options(self.shots, 0, self.table, self.cache)
        self.assertEqual(opts["slide"], [0.1875, 0.8125])
        self.assertEqual({o["focus_x"] for o in opts["options"]}, {0.25, None, 0.8125})


class TheChecksFrames(unittest.TestCase):
    def test_three_frames_a_shot_then_two_then_one(self):
        self.assertEqual([qc.per_shot(n) for n in (1, 33, 40, 41, 60, 61, 90, 130)], [3, 3, 3, 2, 2, 1, 1, 1])
        cuts = [0.0, 2.0, 5.0]
        self.assertEqual(qc.spots(cuts, 9.0), [(0, 0.5), (0, 1.0), (0, 1.5), (1, 2.75), (1, 3.5), (1, 4.25), (2, 6.0), (2, 7.0), (2, 8.0)])
        for n in (33, 41, 61, 90):
            got = qc.spots([2.0 * k for k in range(n)], 2.0 * n)
            self.assertLessEqual(len(got), qc.MAX_FRAMES)
            self.assertEqual(len(got), n * qc.per_shot(n))
            self.assertEqual(sorted({i for i, _ in got}), list(range(n)), "every shot is looked at")
        self.assertEqual(len(qc.spots([2.0 * k for k in range(33)], 66.0)), 99)
        self.assertEqual(len(qc.spots([2.0 * k for k in range(90)], 180.0)), 90)

    def test_darkness_is_measured(self):
        self.assertEqual(qc._is_dark(bytes([8]) * 384), (True, 8.0))
        self.assertEqual(qc._is_dark(bytes([120]) * 384)[0], False)
        self.assertEqual(qc._is_dark(bytes([5]) * 340 + bytes([200]) * 44)[0], False, "a dark frame with something bright in it can be read")
        self.assertEqual(qc._is_dark(b""), (False, 255.0))

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_frames_come_from_the_video_cut_to_the_game_picture(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=white:s=256x432:r=30:d=2", "-f", "lavfi", "-i", "color=black:s=256x80:r=30:d=2", "-f", "lavfi", "-i", "sine=f=440:d=1",
                            "-filter_complex", "[0][1]vstack", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(d / "plate.mp4")], check=True, stdin=subprocess.DEVNULL)
            got = qc.grab(d / "plate.mp4", [0.5, 1.0, 1.5], 30, d / "work")
            self.assertEqual(len(got), 3)
            (d / "one.jpg").write_bytes(got[0]["jpeg"])
            self.assertGreater(min(colour(d / "one.jpg")), 200, "only the picture above the band: all white")
            self.assertTrue(all(f["level"] > 200 and not f["dark"] for f in got))
            with self.assertRaises(qc.QcError):
                qc.grab(d / "plate.mp4", [0.5, 0.501], 30, d / "work")
            with self.assertRaises(qc.QcError):
                qc.grab(d / "gone.mp4", [0.5], 30, d / "work")
            pictures = qc.join([got, got], d / "side")
            self.assertEqual(len(pictures), 2, "one picture a shot")
            self.assertEqual(qc.join([got[:1]], d / "side")[0][:2], b"\xff\xd8")
            self.assertGreater(qc.loud(d / "plate.mp4", 0.1, 0.9), -30)
            after = qc.loud(d / "plate.mp4", 1.3, 1.9)   # the sound stops after a second: silent, or nothing there to measure
            self.assertTrue(after is None or after < qc.SILENT_DB, after)
            wide = two_tone(d / "wide.mp4")
            shot = {"start": 0.0, "end": 2.0, "file": str(wide), "at": 1.0, "crop": None}
            for focus, want in ((0.0, 0), (1.0, 2)):
                frames = qc.preview(dict(shot, focus_x=focus), qc.SPOTS[3], d / "cand")
                self.assertEqual(len(frames), 3)
                (d / "c.jpg").write_bytes(frames[1]["jpeg"])
                rgb = colour(d / "c.jpg")
                self.assertGreater(rgb[want], 150, "a candidate is cut from its footage the way the render cuts it")


class JudgingAShot(unittest.TestCase):
    FRAMES = [{"jpeg": b"j", "dark": False, "level": 90.0}] * 3

    def test_a_reply_must_answer_every_shot_and_only_known_problems_count(self):
        text = json.dumps({"shots": [{"n": 1, "sees": "a face", "problems": []}, {"n": 2, "problems": [{"kind": "cut_off", "text": " The face  is cut. "}, {"kind": "ugly", "text": "x"},
                                                                                              {"kind": "cut_off", "text": "again"}, "dark", {"kind": "ok"}]}, {"n": 3}]})
        self.assertEqual(qc.parse("```json\n" + text + "\n```", 3), [[], [{"kind": "cut_off", "text": "The face is cut."}, {"kind": "dark", "text": qc.PLAIN["dark"]}], []])
        for bad in ("no", "{}", json.dumps({"shots": [{"n": 1}]}), json.dumps({"shots": [{"n": 1}, {"n": 1}, {"n": 2}]}), json.dumps({"shots": [{"n": 0}, {"n": 2}, {"n": 3}]})):
            with self.assertRaises(ModelError, msg=bad):
                qc.parse(bad, 3)

    def test_gameplay_needs_no_face_and_darkness_is_decided_by_measuring(self):
        said = [{"kind": k, "text": k} for k in ("cut_off", "empty", "text_card", "wrong_subject", "watermark", "dark")]
        kinds = lambda shot, frames=self.FRAMES: [p["kind"] for p in qc.settle(shot, said, frames)]
        self.assertEqual(kinds({"framing": "gameplay", "subject": "A Game"}), ["empty", "text_card", "watermark"], "bright frames are not dark, whatever was said")
        self.assertEqual(kinds({"framing": "subject", "subject": "A Game"}), ["cut_off", "empty", "text_card", "wrong_subject", "watermark"])
        self.assertNotIn("wrong_subject", kinds({"framing": "subject", "subject": "Sony", "subject_kind": "company"}), "only a named game can be the wrong one")
        dim = [{"jpeg": b"j", "dark": False, "level": 30.0}] * 3
        self.assertIn("dark", kinds({"framing": "subject", "subject": "A Game"}, dim), "dim, and the model says dark: believed")
        black = [{"jpeg": b"j", "dark": True, "level": 8.0}] * 2 + [{"jpeg": b"j", "dark": False, "level": 80.0}]
        self.assertEqual(qc.settle({"framing": "subject"}, [{"kind": "cut_off", "text": "x"}], black), [{"kind": "dark", "text": qc.PLAIN["dark"]}], "measured dark: dark, and nothing else can be judged")
        self.assertEqual(qc.settle({"framing": "subject"}, [], self.FRAMES), [])

    def test_the_model_is_told_names_only_and_asked_twelve_shots_at_a_time(self):
        self.assertEqual(qc.brief({"subject": "Test Game", "framing": "gameplay", "file": "C:\\secret\\a.mp4", "scene": "a man", "source": "Trailer"}), {"about": 'the game "Test Game"', "picture": "gameplay"})
        asked = []

        def ask(body):
            asked.append(body)
            n = sum(1 for part in body["messages"][0]["content"] if part["type"] == "image_url")
            return {"text": json.dumps({"shots": [{"n": k + 1, "problems": [{"kind": "empty", "text": "bare wall"}] if k == 0 else []} for k in range(n)]}), "cost": 0.01}

        shots = [{"subject": "Test Game", "framing": "subject"}] * 30
        got = qc.judge(shots, [self.FRAMES] * 30, "m", ask, pictures=[b"p"] * 30)
        self.assertEqual([sum(1 for part in b["messages"][0]["content"] if part["type"] == "image_url") for b in asked], [12, 12, 6], "one picture a shot")
        self.assertEqual([i for i, p in enumerate(got["problems"]) if p], [0, 12, 24])
        self.assertAlmostEqual(got["cost"], 0.03)
        self.assertNotIn("secret", json.dumps(asked[0]["messages"][0]["content"][1]))

    def test_a_bad_reply_gets_one_more_go_and_then_the_check_gives_up(self):
        replies = iter(["rubbish", json.dumps({"shots": [{"n": 1, "problems": []}]}), "rubbish", "rubbish"])
        asked = []

        def ask(body):
            asked.append(body)
            return {"text": next(replies), "cost": 0.01}

        self.assertEqual(qc.judge([{}], [self.FRAMES], "m", ask), {"problems": [[]], "cost": 0.02})
        self.assertIn("rejected", asked[1]["messages"][-1]["content"])
        with self.assertRaises(ModelError) as cm:
            qc.judge([{}], [self.FRAMES], "m", ask)
        self.assertEqual(cm.exception.cost, 0.02)

    def test_a_talking_head_is_a_problem_cured_by_other_footage_except_on_a_clip(self):
        said = [{"kind": "talking_head", "text": "A man is being interviewed on a news set."}]
        for shot in ({"framing": "subject", "subject": "Take-Two", "subject_kind": "company"}, {"framing": "gameplay"}, {}):
            self.assertEqual(qc.settle(shot, said, self.FRAMES), said, shot)
        self.assertEqual(qc.settle({"framing": "subject", "clip": True}, said, self.FRAMES), [], "on a clip the person on screen IS the sound")
        self.assertIn("talking_head", qc.SWAPPED)
        self.assertNotIn("talking_head", qc.REAIMED + qc.NOTED, "sliding the picture does not help, and it is a real problem, not a note")
        self.assertEqual(qc.parse(json.dumps({"shots": [{"n": 1, "problems": [{"kind": "talking_head"}]}]}), 1), [[{"kind": "talking_head", "text": "Someone is talking on screen while the voice-over speaks."}]])
        self.assertEqual(len(qc.open_issues([{"shot": 0, "kind": "talking_head", "text": "x", "fixed": False}])), 1)

    def test_clips_are_listened_to_and_source_short_clips_are_listed(self):
        shots = [{"start": 0.0, "end": 2.0}, {"start": 2.0, "end": 4.0, "clip": True, "clip_from": "original"}, {"start": 4.0, "end": 6.0, "clip": True, "clip_from": "source_short"}]
        heard = []
        got = qc.sound_issues(shots, Path("v.mp4"), lambda v, a, b: heard.append((a, b)) or (-70.0 if a < 3 else -20.0))
        self.assertEqual(heard, [(2.1, 3.9), (4.1, 5.9)], "only the clips")
        self.assertEqual([(i["shot"], i["kind"]) for i in got], [(1, "clip_silent"), (2, "manual_clip")])
        self.assertEqual(qc.sound_issues(shots[:1], Path("v.mp4"), lambda *a: self.fail("no clips: nothing is listened to")), [])
        self.assertEqual(qc.sound_issues(shots[1:2], Path("v.mp4"), lambda *a: None)[0]["kind"], "clip_silent", "a stretch that cannot be listened to is reported, not passed")


def answers(*per_call):
    """A stand-in checker: each call takes the next item, {shot number from 1: [kinds]} (missing = clean)."""
    calls = iter(per_call)
    asked = []

    def ask(body):
        wrong = next(calls)
        n = sum(1 for part in body["messages"][0]["content"] if part["type"] == "image_url")
        asked.append(n)
        return {"text": json.dumps({"shots": [{"n": k + 1, "problems": [{"kind": kind, "text": f"{kind} here"} for kind in wrong.get(k + 1, [])]} for k in range(n)]}), "cost": 0.01}

    ask.asked = asked  # type: ignore[attr-defined]
    return ask


class Repairs(unittest.TestCase):
    """Deciding what to change, on a table of two sources with described scenes. Nothing is rendered."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name)
        (self.cache / "aaa.mp4").write_bytes(b"x" * 500)
        src = {"file": str(self.cache / "aaa.mp4"), "label": "Trailer A", "credit": None, "seconds": 60.0, "cuts": [10.0, 20.0, 30.0, 40.0, 50.0], "dark": [], "trailer": False, "crop": WIDE}
        self.table = places.table([{"name": "Game", "shots": [0, 1, 2]}], {"Game": [src]}, None, 3)
        shot = lambda start, at, **kw: dict({"start": start, "end": start + 2.0, "subject": "Game", "file": src["file"], "at": at, "missing": False, "crop": WIDE, "framing": "subject"}, **kw)
        self.shots = places.with_src([shot(0.0, 4.0), shot(2.0, 14.0), shot(4.0, 24.0, framing="gameplay")], self.table)
        scene = lambda a, b, kind, focus: {"start": a, "end": b, "what": f"scene at {a}", "mood": "", "card": False, "framing": kind, "focus_x": focus, "boxes": []}
        match.save(match.cache_file(src, self.cache), src, [scene(0.0, 10.0, "subject", 0.3), scene(10.08, 20.0, "subject", 0.7), scene(20.08, 30.0, "gameplay", None),
                                                               scene(30.08, 40.0, "subject", 0.5), scene(40.08, 50.0, "gameplay", None), scene(50.08, 59.8, "subject", 0.4)], "m")
        self.bright = lambda shot, shares, work: [{"jpeg": b"j", "dark": False, "level": 90.0}] * len(shares)

    def tools(self, ask, measured=(0.6, 0.7), preview=None):
        looker = lambda logged, frames: {"cost": 0.005, "frames": [{"framing": "subject", "boxes": [measured] if measured else []}] * len(frames)}
        return qc.Tools(ask=ask, preview=preview or self.bright, join=lambda frames, work: [b"p"] * len(frames), looker=looker, snapper=lambda p, at, crop: b"j")

    def issue(self, shot, kind):
        return {"shot": shot, "kind": kind, "text": kind, "fixed": False}

    def plan(self, issues, ask, **kw):
        return qc.repairs(self.shots, self.table, issues, model="m", cache=self.cache, tools=self.tools(ask, **kw), work=self.cache / "w", log=lambda t: None)

    def test_a_cut_off_subject_is_slid_to_where_it_was_measured_then_to_its_scenes_place(self):
        cands = qc.candidates(self.shots, 0, {"cut_off"}, self.table, self.cache, dict(self.shots[0], focus_x=0.65))
        self.assertEqual([(c["how"], c["shot"].get("focus_x")) for c in cands[:2]], [("slid", 0.65), ("slid", 0.3)], "measured first, then the scene's own place")
        self.assertTrue(all(c["how"] == "swapped" for c in cands[2:]) and len(cands) == 2 + qc.SWAPS, "then other footage")
        self.assertEqual([c["how"] for c in qc.candidates([dict(self.shots[0], focus_x=0.3)] + self.shots[1:], 0, {"cut_off"}, self.table, self.cache, {"focus_x": 0.31})][:1], ["slid"],
                         "a place it already has is not tried again: only the middle is left")
        got = self.plan([self.issue(0, "cut_off")], answers({}))
        self.assertEqual((got["changed"], got["shots"][0]["focus_x"], got["shots"][0]["at"]), ({0: "slid"}, 0.65, 4.0), "the first clean candidate: same footage, slid")
        got = self.plan([self.issue(0, "cut_off")], answers({1: ["cut_off"], 2: ["cut_off"]}))
        self.assertEqual(got["changed"], {0: "swapped"}, "sliding did not cure it: other footage")

    def test_a_card_or_a_dark_shot_is_moved_and_gameplay_is_never_slid(self):
        self.assertEqual({c["how"] for c in qc.candidates(self.shots, 0, {"text_card"}, self.table, self.cache, None)}, {"swapped"})
        self.assertEqual({c["how"] for c in qc.candidates(self.shots, 2, {"empty"}, self.table, self.cache, None)}, {"swapped"}, "gameplay: the middle is right, so only other footage helps")
        self.assertEqual(qc.candidates([self.shots[0], self.shots[1], dict(self.shots[2], clip=True)], 2, {"text_card"}, self.table, self.cache, None), [], "a clip keeps its footage")
        got = self.plan([self.issue(0, "text_card")], answers({}))
        self.assertEqual(got["changed"], {0: "swapped"})
        self.assertNotEqual(got["shots"][0]["at"], 4.0)
        self.assertEqual(self.plan([self.issue(0, "watermark")], answers())["changed"], {}, "a watermark is a note: nothing is tried, nothing is asked")
        self.assertEqual(self.plan([dict(self.issue(0, "text_card"), fixed=True)], answers())["changed"], {})

    def test_no_stretch_is_ever_given_to_two_shots(self):
        got = self.plan([self.issue(0, "text_card"), self.issue(1, "text_card")], answers({}))
        self.assertEqual(got["changed"], {0: "swapped", 1: "swapped"})
        spans = sorted((s["at"], s["at"] + 2.0) for s in got["shots"])
        self.assertTrue(all(b <= c for (_a, b), (c, _d) in zip(spans, spans[1:])), spans)
        for i in range(3):
            self.assertTrue(qc._clear(got["shots"], i))

    def test_dim_footage_is_never_swapped_in_and_a_candidate_with_a_problem_is_passed_over(self):
        dim = lambda shot, shares, work: [{"jpeg": b"j", "dark": False, "level": 24.0}] * len(shares)
        self.assertEqual(self.plan([self.issue(0, "text_card")], answers({}), preview=dim)["changed"], {})
        got = self.plan([self.issue(0, "text_card")], answers({1: ["text_card"], 2: ["watermark"]}))
        self.assertEqual(got["changed"], {0: "swapped"}, "the second candidate: a watermark does not count against it")
        self.assertEqual(self.plan([self.issue(0, "text_card")], answers({1: ["empty"], 2: ["empty"], 3: ["text_card"]}))["changed"], {}, "nothing clean: nothing changed")


class TheWholeCheck(unittest.TestCase):
    def setUp(self):
        Repairs.setUp(self)   # the same table, shots and scenes

    def run_check(self, ask, render=None, grab=None, loud=None):
        frames = lambda video, at, fps, work: [{"jpeg": b"j", "dark": False, "level": 90.0}] * len(at)
        tools = Repairs.tools(self, ask)
        tools.grab, tools.loud = grab or frames, loud or (lambda *a: -20.0)
        seen = {"video": Path("short.mp4"), "plate": Path("plate.mp4"), "cuts": [0.0, 2.0, 4.0], "seconds": 6.0}
        return qc.run(self.shots, self.table, seen, model="m", cache=self.cache, work=self.cache / "w", tools=tools, log=lambda t: None, render=render)

    def test_a_clean_video_is_one_pass_and_renders_nothing(self):
        got = self.run_check(answers({}), render=lambda shots: self.fail("nothing to fix: no second render"))
        self.assertEqual((got["qc"]["ok"], got["qc"]["passes"], got["qc"]["issues"], got["qc"]["frames"]), (True, 1, [], 9))
        self.assertEqual(got["shots"], self.shots)
        self.assertRegex(qc.line(got["qc"]), r"^Checked the video: no problems \(9 frames looked at, \$0\.0100, \d+ s\)$")

    def test_a_fix_is_rendered_once_and_checked_again(self):
        renders = []

        def render(shots):
            renders.append(shots)
            return {"video": Path("short2.mp4"), "plate": Path("plate2.mp4"), "cuts": [0.0, 2.0, 4.0], "seconds": 6.0}

        ask = answers({1: ["text_card"], 2: ["watermark"]}, {}, {})   # the check, the candidates, the changed shot again
        got = self.run_check(ask, render)
        self.assertEqual(len(renders), 1)
        self.assertEqual(ask.asked, [3, qc.SWAPS, 1], "the second look is at the changed shot only")
        self.assertEqual([(i["shot"], i["kind"], i["fixed"]) for i in got["qc"]["issues"]], [(0, "text_card", True), (1, "watermark", False)])
        self.assertEqual((got["qc"]["ok"], got["qc"]["passes"]), (True, 2), "a watermark is listed but leaves the Short clean")
        self.assertEqual(got["shots"], renders[0])
        self.assertEqual(got["seen"]["video"], Path("short2.mp4"))
        self.assertEqual(qc.brief_of(got["qc"]), {"ok": True, "issues": 0, "error": False})
        self.assertIn("1 fixed by itself", qc.line(got["qc"]))

    def test_one_repair_pass_only_and_what_is_still_wrong_is_reported(self):
        renders = []
        ask = answers({1: ["text_card"], 2: ["empty"]}, {}, {1: ["text_card"]})   # shot 1 still bad after its swap; shot 2 gets a clean candidate too
        got = self.run_check(ask, lambda shots: renders.append(shots) or {"video": Path("b.mp4"), "plate": None, "cuts": [0.0, 2.0, 4.0], "seconds": 6.0})
        self.assertEqual(len(renders), 1, "never a second repair")
        self.assertEqual(len(ask.asked), 3)
        issues = {i["shot"]: i for i in got["qc"]["issues"]}
        self.assertEqual((issues[0]["fixed"], issues[0]["tried"]), (False, "The shot was moved to other footage. That did not cure it."))
        self.assertTrue(issues[1]["fixed"])
        self.assertEqual((got["qc"]["ok"], got["qc"]["passes"], qc.brief_of(got["qc"])["issues"]), (False, 2, 1))

    def test_nothing_to_try_or_a_render_that_fails_leaves_the_first_result(self):
        got = self.run_check(answers({1: ["text_card"]}, {1: ["empty"], 2: ["empty"], 3: ["empty"]}), lambda shots: self.fail("no clean candidate: no render"))
        self.assertEqual((got["qc"]["passes"], got["qc"]["issues"][0]["fixed"], got["qc"]["issues"][0]["tried"]), (1, False, "Nothing better was found for this shot automatically."))
        got = self.run_check(answers({1: ["text_card"]}, {}), lambda shots: None)
        self.assertEqual((got["qc"]["passes"], got["qc"]["issues"][0]["fixed"], got["shots"]), (1, False, self.shots), "the render failed: the first video and plan stand")

    def test_without_a_render_it_only_reports(self):
        ask = answers({1: ["cut_off"], 3: ["dark"]})
        got = self.run_check(ask)
        self.assertEqual(len(ask.asked), 1, "no candidates are looked at")
        self.assertEqual([(i["shot"], i["kind"], i["fixed"]) for i in got["qc"]["issues"]], [(0, "cut_off", False)], "the third shot is bright: not dark")
        self.assertEqual((got["qc"]["repaired"], got["shots"]), (False, self.shots))

    def test_trouble_of_its_own_is_a_result_never_an_error(self):
        def no_model(body):
            raise ModelError("Could not reach OpenRouter.")

        got = self.run_check(no_model, lambda shots: self.fail("nothing was found, so nothing is rendered"))
        self.assertEqual((got["qc"]["error"], got["qc"]["ok"], got["qc"]["issues"], got["qc"]["passes"]), ("The check could not be run: Could not reach OpenRouter.", False, [], 0))

        def no_frames(video, at, fps, work):
            raise qc.QcError("frames could not be read from the video")

        self.assertEqual(self.run_check(answers(), grab=no_frames)["qc"]["error"], "The check could not be run: frames could not be read from the video.")
        self.assertEqual(self.run_check(answers("rubbish", "rubbish") if False else (lambda b: {"text": "rubbish", "cost": 0.01}))["qc"]["error"][:28], "The check could not be run: ")
        self.assertEqual(qc.brief_of(qc.failed("x")), {"ok": False, "issues": 0, "error": True})
        self.assertIsNone(qc.brief_of(None))

    def test_a_clip_with_no_sound_is_an_issue(self):
        self.shots = [dict(self.shots[0], clip=True, clip_from="source_short")] + self.shots[1:]
        got = self.run_check(answers({}), loud=lambda *a: -80.0)
        self.assertEqual([(i["shot"], i["kind"]) for i in got["qc"]["issues"]], [(0, "clip_silent"), (0, "manual_clip")])
        self.assertFalse(got["qc"]["ok"])


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class InTheEngine(FinalStages):
    """A real job rendered at Review (fake planner and sources, real Master, Footage and Assemble) with the check on."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clip = clip(Path(self.tmp.name) / "trailer.mp4", 40.0)
        self.finds = []
        self.looks = []
        plan = shots_worker(fake_planner)

        def planned(job, ctx):   # the Script side's part: the last shot plays a clip of its own
            plan(job, ctx)
            if self.with_clip:
                shots = ctx.data.shots()
                shots[-1].update(clip=True, clip_from="source_short", file=str(self.clip), at=33.0, missing=False, source="A clip", credit=None, crop=None)
                ctx.data.set_shots(shots)

        def looker(logged, frames):
            self.looks.append(len(frames))
            return {"cost": 0.004, "frames": [{"framing": "subject", "boxes": [(0.7, 0.8)]}] * len(frames)}

        real = {"master": real_master, "shots": planned, "footage": footage_worker(lambda game, need, log: self.finder(game, need, log), lambda game, plan, sources, log: {"wants": None, "cost": 0.0},
                                                                                     looker=looker, snapper=lambda p, at, crop: b"j"), "assemble": real_assemble}
        self._stages = [replace(s, work=real[s.key]) if s.key in real else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        self.with_clip = False
        super(FinalStages, self).setUp()

    def finder(self, game, need, log):
        return {"cost": 0.0, "sources": [{"file": str(self.clip), "label": "Test Trailer · Test Channel", "credit": None, "seconds": 40.0, "cuts": [10.0, 20.0, 30.0], "trailer": False}]}

    def check_with(self, ask, **more):
        frames = lambda video, at, fps, work: [{"jpeg": b"j", "dark": False, "level": 90.0}] * len(at)
        self.eng.qc_tools = qc.Tools(ask=ask, grab=frames, preview=lambda shot, shares, work: [{"jpeg": b"j", "dark": False, "level": 90.0}] * len(shares),
                                     join=lambda frames, work: [b"p"] * len(frames), loud=lambda *a: -20.0, looker=lambda logged, f: {"cost": 0.0, "frames": [{"framing": "subject", "boxes": []}] * len(f)},
                                     snapper=lambda p, at, crop: b"j", **more)

    def lines(self, jid):
        return [h["text"] for h in self.eng.job_detail(jid)["history"]]

    def test_footage_frames_the_shots_and_a_clean_check_is_kept_on_the_job(self):
        self.check_with(lambda body: {"text": json.dumps({"shots": [{"n": k + 1, "problems": []} for k in range(sum(1 for p in body["messages"][0]["content"] if p["type"] == "image_url"))]}), "cost": 0.01})
        d = self.reviewed(self.at_review())
        self.assertTrue(all(s["framing"] == "subject" and s["focus_x"] == 0.75 for s in d["shots"]), [(s.get("framing"), s.get("focus_x")) for s in d["shots"]])
        self.assertEqual(self.looks, [3 * len(d["shots"])], "every shot looked at over its own length, in one request")
        self.assertEqual(places.signature(d["shots"])[0][-1], 0.75)
        self.assertEqual((d["qc"]["ok"], d["qc"]["passes"], d["qc"]["issues"], d["qc"]["stamp"]), (True, 1, [], d["video"]["stamp"]))
        self.assertEqual(set(d["qc"]), {"checked_at", "passes", "ok", "issues", "cost", "frames", "seconds", "repaired", "stamp"})
        job = self.eng.state()["jobs"][0]
        self.assertEqual(job["qc"], {"ok": True, "issues": 0, "error": False})
        self.assertTrue(any(l.startswith("Framing: ") for l in self.lines(d["job"]["id"])))
        self.assertTrue(any(l.startswith("Checked the video: no problems") for l in self.lines(d["job"]["id"])))
        self.assertFalse(d["edit_state"]["changed"], "the video was rendered with its framing")
        self.assertAlmostEqual(d["cost"], 0.001 + 0.004 + 0.01, places=4, msg="the check's and the framing's calls are on the job's bill")

    def test_the_shots_route_slides_a_picture_and_marks_the_shot_changed(self):
        self.eng.qc_tools = qc.Tools(off=True)
        jid = self.at_review()
        d = self.reviewed(jid)
        self.assertIsNone(d["qc"], "the check switched off: no result")
        code, body, _ = self.call("POST", f"/api/jobs/{jid}/shots/0", {"focus_x": 0.05})
        self.assertEqual((code, body["shots"][0]["focus_x"], body["shots"][0]["at"], body["moved"], body["edit_state"]["changed"]), (200, 0.1875, d["shots"][0]["at"], [0], True),
                         "kept inside the footage, on the footage it had, and marked changed until it is rendered")
        self.assertIn("Shot 1's picture slid to 19% across its footage", self.lines(jid))
        self.assertEqual(self.call("GET", f"/api/jobs/{jid}/shots/0/options")[1]["slide"], [0.1875, 0.8125])
        for bad in ("left", 3, True):
            self.assertEqual(self.call("POST", f"/api/jobs/{jid}/shots/0", {"focus_x": bad})[0], 400, bad)
        code, body, _ = self.call("POST", f"/api/jobs/{jid}/shots/0", {"src": 0, "at": 22.0, "focus_x": 0.6})
        self.assertEqual((code, body["shots"][0]["at"], body["shots"][0]["focus_x"]), (200, 22.0, 0.6), "moved and slid in one go")
        code, body, _ = self.call("POST", f"/api/jobs/{jid}/shots/0", {"src": 0, "at": d["shots"][0]["at"]})
        self.assertEqual((code, body["shots"][0]["at"]), (200, d["shots"][0]["at"]), "src and at alone still move a shot, as before")
        code, body, _ = self.call("POST", f"/api/jobs/{jid}/shots/0", {"focus_x": d["shots"][0]["focus_x"]})
        self.assertEqual((body["moved"], body["edit_state"]["changed"]), ([], False), "slid back: nothing differs from the video any more")
        import http.client
        frames = []
        for fx in ("", "&fx=0.19", "&fx=0.81", "&fx=junk"):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
            conn.request("GET", f"/api/jobs/{jid}/frame?src=0&at=5{fx}&token={TOKEN}")
            r = conn.getresponse()
            frames.append((r.status, r.read()))
            conn.close()
        self.assertEqual([s for s, _ in frames], [200, 200, 200, 400])
        self.assertEqual(len({b for _, b in frames[:3]}), 3, "the thumbnail shows where the picture was slid to")

    def test_a_bad_shot_is_repaired_once_and_a_rerender_only_reports(self):
        asked = []

        def ask(body):   # the first shot of every request is a title card, except when candidates are offered: those are clean
            n = sum(1 for p in body["messages"][0]["content"] if p["type"] == "image_url")
            asked.append(n)
            bad = len(asked) != 2
            return {"text": json.dumps({"shots": [{"n": k + 1, "problems": [{"kind": "text_card", "text": "A title card fills the picture."}] if bad and k == 0 else []} for k in range(n)]}), "cost": 0.01}

        self.check_with(ask)
        jid = self.at_review()
        d = self.reviewed(jid)
        self.assertEqual(asked, [len(d["shots"]), qc.SWAPS, 1], "the check, the candidates, the changed shot again: and no more")
        self.assertEqual(sum(1 for l in self.lines(jid) if l.startswith("The check found shots it can fix")), 1)
        self.assertEqual(sum(1 for l in self.lines(jid) if l.startswith("Rendered")), 2, "one render, one repair render")
        issue = d["qc"]["issues"][0]
        self.assertEqual((d["qc"]["passes"], d["qc"]["ok"], issue["shot"], issue["fixed"], issue["tried"]), (2, False, 0, False, "The shot was moved to other footage. That did not cure it."))
        self.assertEqual((d["job"]["stage"], d["job"]["status"], d["job"]["qc"]), (8, "waiting", {"ok": False, "issues": 1, "error": False}), "it still goes to Review: he decides")
        self.assertFalse(d["edit_state"]["changed"], "the video on show is the repaired plan's")
        spans = sorted((s["at"], s["at"] + s["end"] - s["start"]) for s in d["shots"])
        self.assertTrue(all(b <= c for (_a, b), (c, _d) in zip(spans, spans[1:])), "no stretch of footage is on screen twice")
        before = d["shots"]
        del asked[:]
        self.assertEqual(self.call("POST", f"/api/jobs/{jid}/action", {"action": "rerender"})[0], 200)
        wait_until(lambda: jid not in self.eng._rerendering, timeout=120, msg="rendered again")
        d = self.eng.job_detail(jid)
        self.assertEqual(asked, [len(d["shots"])], "a re-render is checked once and nothing is tried")
        self.assertEqual((d["shots"], d["qc"]["passes"], d["qc"]["repaired"], d["qc"]["issues"][0]["fixed"], d["qc"]["stamp"]), (before, 1, False, False, d["video"]["stamp"]))
        self.assertTrue(self.lines(jid)[-1].startswith("Checked the video: 1 shot needs a look"))

    def test_a_check_that_cannot_run_never_stops_the_job(self):
        def broken(body):
            raise ModelError("OpenRouter is rate-limiting requests.")

        self.check_with(broken)
        d = self.reviewed(self.at_review())
        self.assertEqual((d["job"]["status"], d["job"]["tries"], d["qc"]["error"]), ("waiting", 0, "The check could not be run: OpenRouter is rate-limiting requests."))
        self.assertEqual(d["job"]["qc"], {"ok": False, "issues": 0, "error": True})

        def crash(video, at, fps, work):
            raise RuntimeError("boom")

        self.check_with(broken, grab=crash) if False else None
        self.eng.qc_tools.grab = crash
        self.assertEqual(self.call("POST", f"/api/jobs/{d['job']['id']}/action", {"action": "rerender"})[0], 200)
        wait_until(lambda: d["job"]["id"] not in self.eng._rerendering, timeout=120, msg="rendered again")
        d = self.eng.job_detail(d["job"]["id"])
        self.assertEqual((d["job"]["stage"], d["job"]["status"], d["job"]["note"]), (8, "waiting", ""), "even a crash inside the check leaves a good render")
        self.assertEqual(d["qc"]["error"], "The check could not be run: it stopped unexpectedly. Details are in the engine log.")

    def test_a_clip_shot_keeps_its_footage_is_framed_and_is_listened_to(self):
        self.with_clip = True
        self.check_with(lambda body: {"text": json.dumps({"shots": [{"n": k + 1, "problems": []} for k in range(sum(1 for p in body["messages"][0]["content"] if p["type"] == "image_url"))]}), "cost": 0.0})
        self.eng.qc_tools.loud = lambda video, a, b: -90.0
        d = self.reviewed(self.at_review())
        last = d["shots"][-1]
        self.assertEqual((last["clip"], last["at"], last["source"]), (True, 33.0, "A clip"), "the Footage stage placed the other shots around it and left it be")
        self.assertEqual((last["framing"], last["focus_x"]), ("subject", 0.75), "but it is framed like the rest")
        self.assertTrue(all(s.get("file") for s in d["shots"]))
        n = len(d["shots"]) - 1
        self.assertEqual([(i["shot"], i["kind"]) for i in d["qc"]["issues"]], [(n, "clip_silent"), (n, "manual_clip")])
        self.assertEqual(d["job"]["qc"], {"ok": False, "issues": 1, "error": False})


if __name__ == "__main__":
    unittest.main()
