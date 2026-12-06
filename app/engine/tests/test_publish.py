"""Titles, description, hashtags and covers for a finished Short (engine/publish.py and the engine's `kit` action)."""
from __future__ import annotations

import base64
import http.client
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from engine import openrouter, publish, voice
from engine.errors import ApiError
from engine.openrouter import ModelError
from engine.voice import VoiceError

from .helpers import wait_until
from .test_final import FinalStages, clip
from .test_master import HAVE_FFMPEG

REPLY = {
    "titles": ["GTA 6 might launch at 30 FPS", "gta 6 might launch at 30 fps", "Is GTA 6 stuck at 30 FPS on console?", "x" * 71, "Why 30 FPS could hurt GTA 6"],
    "description": "Rockstar has not promised 60 — here is why. Would you still play it?",
    "hashtags": ["#GTA6", "gta 6", "#gaming", "shorts", "#"],
    "cover": {"shot": 99, "lines": ["NO SUCH SHOT"], "punch": 1},
    "covers": [
        {"shot": 2, "subject": "the driver in the red car", "scene": "a sunset city — on fire", "lines": ["gta 6", "30 fps?"], "punch": 2},
        {"shot": 1, "lines": ["A SECOND ONE"], "punch": 1},
    ],
}


class Parsing(unittest.TestCase):
    def test_a_reply_is_cleaned_into_a_kit(self):
        k = publish.parse("```json\n" + json.dumps(REPLY) + "\n```", 5)
        self.assertEqual(k["titles"], ["GTA 6 might launch at 30 FPS", "Is GTA 6 stuck at 30 FPS on console?", "Why 30 FPS could hurt GTA 6"], "no repeats, none over 70 characters")
        self.assertNotIn("—", k["description"])
        self.assertEqual(k["hashtags"], ["#GTA6", "#gaming", "#shorts"])
        self.assertEqual(k["covers"], [{"shot": 1, "lines": ["GTA 6", "30 FPS?"], "punch": 1, "subject": "the driver in the red car", "scene": "a sunset city , on fire"}],
                         "one cover: the first usable one")

    def test_a_reply_without_a_usable_title_is_refused_in_plain_words(self):
        for text in ("not json", "[]", json.dumps({"titles": ["x" * 80]})):
            with self.assertRaises(ModelError):
                publish.parse(text, 3)

    def test_the_block_goes_as_low_as_the_subject_lets_it_and_narrows_when_it_must(self):
        sizes = [(1400, 150, 0, 0), (1400, 150, 0, 0)]

        def matte(top, left=0, right=publish.MAP_W):                  # a subject from `top` (in cover pixels) to the bottom edge
            return [bytes(255 if r * 10 >= top and left <= c < right else 0 for c in range(publish.MAP_W)) for r in range(publish.MAP_H)]
        low = publish.fit(sizes, matte(1500))
        self.assertEqual((low[0]["y"], low[0]["w"]), (publish.TEXT_LOW, publish.layout(sizes)[0]["w"]), "a small subject: the block drops to its lowest place at full width")
        mid = publish.fit(sizes, matte(500))
        self.assertTrue(publish.TEXT_HIGH <= mid[0]["y"] < publish.TEXT_LOW and mid[1]["y"] + mid[1]["h"] > 500, mid)
        self.assertLessEqual(publish.hidden(matte(500), mid[1]["x"], mid[1]["y"], mid[1]["w"], mid[1]["h"]), publish.LINE_HIDDEN)
        post = matte(0, 50, 58)                                        # a thin post right up the frame: little of a line, but a whole letter of it
        self.assertLessEqual(publish.hidden(post, low[0]["x"], low[0]["y"], low[0]["w"], low[0]["h"]), publish.LINE_HIDDEN)
        self.assertGreater(publish.worst_letter(post, low[0]), publish.LETTER_HIDDEN, "a letter gone missing is caught even when the line as a whole is mostly clear")
        tall = publish.fit(sizes, matte(250, 30, 78))
        self.assertLess(tall[0]["w"], low[0]["w"], "a subject reaching the top: the block narrows")
        self.assertEqual(round(publish.hidden(matte(960), 0, 0, 1080, 1920), 2), 0.5)
        self.assertEqual((publish.subject_top(matte(740)), publish.zoom_for(matte(500)), round(publish.zoom_for(matte(740)), 3), publish.zoom_for(matte(1500))),
                         (740, 1.0, round(1320 / 1180, 3), publish.MOST_ZOOM), "a subject that stops low is zoomed in on, up to a limit")
        self.assertIn(":ih-1920", publish.fill(1.1))

    def test_his_own_size_and_place_are_measured_from_the_automatic_ones(self):
        sizes = [(1400, 150, 0, 0), (1400, 150, 0, 0)]
        auto = publish.layout(sizes)
        small = publish.layout(sizes, top=auto[0]["y"] + 100, widest=auto[0]["w"] * 0.5)
        self.assertEqual((small[0]["y"], abs(small[0]["w"] - auto[0]["w"] // 2) <= 4), (auto[0]["y"] + 100, True))
        tall = [(500, 150, 0, 0)]                                      # one short word: held back by the line height until that is lifted
        self.assertGreater(publish.layout(tall, widest=1040, block=publish.BLOCK_HEIGHT * 1.4, line=publish.LINE_HEIGHT * 1.4)[0]["h"], publish.layout(tall)[0]["h"])
        self.assertEqual(publish.own_style(None, 2), {"scale": 1.0, "shift": 0, "front": False, "fonts": ["auto", "auto"], "colors": ["auto", "auto"]})

    def test_lines_with_digits_use_the_clean_font(self):
        self.assertEqual((publish.font_for("TOO SLOW?"), publish.font_for("30 FPS")), (publish.BRUSH_FONT, publish.CLEAN_FONT))

    def test_every_line_of_the_block_is_drawn_the_same_width(self):
        rows = publish.layout([(1400, 150, 10, 40), (500, 150, 4, 36)])   # two words over one short word
        self.assertTrue(all(abs(r["w"] - publish.TEXT_WIDTH) <= 6 for r in rows), rows)
        self.assertGreater(rows[1]["size"], rows[0]["size"] * 2, "the short line is drawn bigger to match the long one")
        self.assertTrue(rows[0]["y"] == publish.TEXT_TOP and rows[1]["y"] == rows[0]["y"] + rows[0]["h"] + publish.LINE_GAP)
        self.assertTrue(all(r["tx"] < r["x"] and r["ty"] < r["y"] and r["border"] == rows[0]["border"] for r in rows), "drawn so the ink, not the text box, lands on the block")

    def test_a_block_that_would_be_too_tall_narrows_with_its_lines_still_equal(self):
        rows = publish.layout([(900, 150), (300, 150)])                   # "GTA" under a long line would be enormous at full width
        self.assertLess(rows[0]["w"], publish.TEXT_WIDTH)
        self.assertLessEqual(abs(rows[0]["w"] - rows[1]["w"]), 6)
        self.assertLessEqual(rows[1]["y"] + rows[1]["h"] - publish.TEXT_TOP, publish.BLOCK_HEIGHT + 2)
        self.assertTrue(all(r["h"] <= publish.LINE_HEIGHT + 2 for r in rows))
        self.assertEqual(len(publish.layout([None])), 1)

    def test_cover_word_candidates_are_kept_only_when_they_can_be_set_as_an_equal_block(self):
        got = publish.parse_words(json.dumps({"ideas": [
            {"lines": ["only", "30 fps"], "punch": 2}, {"lines": ["ONLY", "30 FPS"], "punch": 1}, {"lines": ["ONE LINE"]},
            {"lines": ["A VERY LONG LINE HERE", "NO"]}, {"lines": ["DELAYED AGAIN", "NO"]}, {"lines": ["GTA 6", "DELAYED —"], "punch": 9}, "junk"]}))
        self.assertEqual(got, [{"lines": ["ONLY", "30 FPS"], "punch": 1}, {"lines": ["GTA 6", "DELAYED ,"], "punch": 1}])
        self.assertEqual((publish.parse_words("no"), publish.parse_words("[]")), ([], []))
        self.assertEqual(publish.parse_pick('{"best": 3, "next": [1, 3, 9, true]}', 4), [2, 0])
        self.assertEqual(publish.parse_pick("nope", 4), [])

    def test_the_words_pass_writes_then_a_cold_reader_picks(self):
        calls = []

        def chat(body):
            calls.append(body)
            if len(calls) == 1:
                return {"text": json.dumps({"ideas": [{"lines": ["ONLY", "30 FPS"], "punch": 2}, {"lines": ["GTA 6", "DELAYED"], "punch": 2}, {"lines": ["PS5 PRO", "TOO SLOW"], "punch": 2}]}), "cost": 0.01}
            if self.judge_fails:
                raise ModelError("busy")
            return {"text": '{"best": 2, "next": [3]}', "cost": 0.002}
        real, publish.openrouter.chat = publish.openrouter.chat, chat
        self.addCleanup(setattr, publish.openrouter, "chat", real)
        self.judge_fails = False
        got = publish.cover_words("script", "GTA 6", ["a title"], "m")
        self.assertEqual((got["lines"], got["punch"], got["others"], round(got["cost"], 3)), (["GTA 6", "DELAYED"], 1, [["PS5 PRO", "TOO SLOW"], ["ONLY", "30 FPS"]], 0.012))
        self.assertNotIn("ONLY", json.dumps(calls[1]["messages"][0]), "the reader is not shown which one the writer liked")
        calls.clear()
        self.judge_fails = True
        self.assertEqual(publish.cover_words("script", "GTA 6", [], "m")["lines"], ["ONLY", "30 FPS"], "no pick: the first candidate stands")

    def test_the_text_file_lists_everything_ready_to_copy(self):
        k = publish.parse(json.dumps(REPLY), 5)
        text = publish.text_file(k)
        self.assertTrue(text.startswith("TITLES\r\n1. GTA 6 might launch at 30 FPS\r\n"))
        self.assertIn("HASHTAGS\r\n#GTA6 #gaming #shorts\r\n", text)
        self.assertIn("1. GTA 6 / 30 FPS? (generated from shot 2)", text)

    def test_the_picture_request_follows_the_playbook(self):
        p = publish.plate_prompt("GTA 6", "the driver in the red car", "a sunset city")
        for must in ("9:16", "GTA 6", "the driver in the red car", "ONLY for the subject's design", "LOWER 70 percent", "a sunset city", "no text", "top 30 percent", "wall of other thumbnails"):
            self.assertIn(must, p)
        self.assertNotIn("mascot", p.lower())


class FakePlates:
    """Stands in for Higgsfield: the "generated" picture is the reference it was handed."""

    def __init__(self, price: float = 3.5, fail: str = ""):
        self.price, self.fail, self.bought = price, fail, []
        self.cut_price, self.cut_fail, self.cuts = 1.0, "", []

    def quote(self, text):
        return self.price

    def generate(self, text, dest, reference=None):
        if self.fail:
            raise VoiceError(self.fail)
        self.bought.append((text, Path(reference).name))
        shutil.copyfile(reference, dest)

    def quote_cutout(self, image):
        return self.cut_price

    def cutout(self, image, dest):
        if self.cut_fail:
            raise VoiceError(self.cut_fail)
        self.cuts.append(Path(image).name)
        self.draw_cutout(image, dest)

    def draw_cutout(self, image, dest):
        shutil.copyfile(image, dest)              # no see-through part: not a usable cutout, so the text goes on top


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class Cover(unittest.TestCase):
    COVER = {"lines": ["GTA 6", "30 FPS?"], "punch": 1, "subject": "the driver", "scene": "a city"}

    def test_a_cover_is_generated_from_a_frame_of_the_shots_own_footage(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = clip(Path(tmp) / "game.mp4", 6.0)
            dest = Path(tmp) / "out" / "cover.jpg"
            plates, reserved = FakePlates(), []
            spent = publish.build_cover({"file": str(src), "at": 1.0, "start": 0.0, "end": 2.0}, self.COVER, "GTA 6", dest, Path(tmp) / "work", plates, reserved.append)
            self.assertTrue(dest.is_file() and dest.stat().st_size > 5000)
            self.assertEqual((spent, reserved, plates.bought[0][1], plates.cuts), (4.5, [3.5, 1.0], "reference.jpg", ["plate.png"]))
            self.assertIn("the driver", plates.bought[0][0])

    def test_with_a_cutout_the_text_goes_behind_the_subject(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            plate, cut = work / "plate.png", work / "cutout.png"
            publish._run(["-f", "lavfi", "-i", "color=0x2040A0:s=540x960", "-frames:v", "1", "-y", str(plate)], work)
            # the "subject": a green slab over the lower 70 percent, see-through above it
            publish._run(["-f", "lavfi", "-i", "color=0x00FF00:s=540x960,format=rgba", "-vf", "geq=r='r(X,Y)':g='g(X,Y)':b='b(X,Y)':a='255*gte(Y,290)'", "-frames:v", "1", "-y", str(cut)], work)
            behind, front = Path(tmp) / "behind.jpg", Path(tmp) / "front.jpg"
            self.assertTrue(publish.compose(plate, ["HEADS OR", "KNEECAPS?"], 1, behind, work, cut))
            self.assertFalse(publish.compose(plate, ["HEADS OR", "KNEECAPS?"], 1, front, work, plate), "a picture with no see-through part is not a cutout")
            self.assertFalse(publish.compose(plate, ["HEADS OR", "KNEECAPS?"], 1, front, work))

            def green_rows(f):                    # how much of the strip just under the subject's top edge is still the subject's colour
                p = publish._run(["-i", str(f), "-vf", "crop=1080:40:0:600,scale=1:1:flags=area", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-y", str(work / "px.raw")], work)
                r, g, b = (work / "px.raw").read_bytes()[:3]
                return g - max(r, b)
            self.assertGreater(green_rows(behind), 150, "behind: the subject is unbroken where the text crosses it")
            self.assertLess(green_rows(front), green_rows(behind) - 30, "on top: the letters cover the subject there")

    def test_a_cutout_that_fails_still_leaves_a_cover_and_no_price_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = clip(Path(tmp) / "game.mp4", 6.0)
            shot = {"file": str(src), "at": 1.0, "start": 0.0, "end": 2.0}
            for n, (cut_price, cut_fail, want) in enumerate(((1.0, "Higgsfield took too long to answer.", (3.5, [3.5, 1.0])),)):
                plates, reserved, dest = FakePlates(), [], Path(tmp) / f"c{n}.jpg"
                plates.cut_price, plates.cut_fail = cut_price, cut_fail
                spent = publish.build_cover(shot, self.COVER, "GTA 6", dest, Path(tmp) / f"w{n}", plates, reserved.append)
                self.assertEqual((spent, reserved, plates.cuts, dest.is_file()), (*want, [], True))
            dear, reserved, dest = FakePlates(price=40.0), [], Path(tmp) / "dear.jpg"      # nothing caps a picture's price: the user asked for it
            dear.cut_price = 9.0
            spent = publish.build_cover(shot, self.COVER, "GTA 6", dest, Path(tmp) / "wd", dear, reserved.append)
            self.assertEqual((spent, reserved, len(dear.bought), len(dear.cuts), dest.is_file()), (49.0, [40.0, 9.0], 1, 1, True))
            self.assertFalse(hasattr(publish, "COVER_CEILING"))

    def test_nothing_is_bought_without_a_reference_or_when_the_spend_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = clip(Path(tmp) / "game.mp4", 6.0)
            dest, work = Path(tmp) / "cover.jpg", Path(tmp) / "work"
            shot = {"file": str(src), "at": 1.0, "start": 0.0, "end": 2.0}
            plates = FakePlates()
            with self.assertRaises(publish.PublishError):
                publish.build_cover(dict(shot, file=str(Path(tmp) / "gone.mp4")), self.COVER, "GTA 6", dest, work, plates, lambda _p: None)

            def full(_price):
                raise publish.PublishError("allowance used up")
            with self.assertRaises(publish.PublishError):
                publish.build_cover(shot, self.COVER, "GTA 6", dest, work, plates, full)
            with self.assertRaises(publish.PublishError) as cm:
                publish.build_cover(shot, self.COVER, "GTA 6", dest, work, FakePlates(fail="Higgsfield took too long to answer."), lambda _p: None)
            self.assertEqual(str(cm.exception), "Higgsfield took too long to answer.")
            self.assertEqual((plates.bought, dest.exists()), ([], False))


@unittest.skipUnless(HAVE_FFMPEG and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class TheKitAction(FinalStages):
    def asker(self, source_title, script, games_line, shots, model):
        self.asked.append((source_title, len(shots), model))
        if self.fail:
            raise ModelError(self.fail)
        return dict(publish.parse(json.dumps(REPLY), len(shots)), cost=0.01, tokens_in=1, tokens_out=1)

    def setUp(self):
        super().setUp()
        self.asked: list = []
        self.fail = ""
        self.eng.kit_asker = self.asker
        self.plates = self.eng.plates = FakePlates()

    def made(self, jid: int) -> dict:
        e = self.eng
        wait_until(lambda: not e.job_detail(jid)["publish"]["making"], timeout=60, msg="kit made")
        return e.job_detail(jid)

    def test_at_review_they_are_made_on_request_and_copied_beside_the_video_on_approval(self):
        e = self.eng
        jid = self.at_review()
        d = e.job_detail(jid)
        self.assertEqual((d["publish"]["made"], d["publish"]["titles"], d["publish"]["making"]), (0, [], False))
        cost, credits = d["cost"], d["credits"]
        e.job_action(jid, "kit")
        d = self.made(jid)
        k = d["publish"]
        self.assertEqual((len(k["titles"]), len(k["covers"]), k["error"], k["saved"], k["credits"]), (3, 1, "", "", 4.5))
        self.assertEqual((d["credits"], len(self.plates.bought)), (credits + 4.5, 1))
        self.assertEqual(k["covers"][0], {"lines": ["GTA 6", "30 FPS?"], "shot": 2, "punch": 2, "others": [], "style": None, "editable": True})
        self.assertAlmostEqual(d["cost"], cost + 0.01, places=6)
        self.assertIn("Titles, description, hashtags and the cover made, 4.5 credits", self.lines(e, jid))
        self.assertTrue(e.job_cover(jid, 1).is_file())
        with self.assertRaises(ApiError) as cm:
            e.job_cover(jid, 2)
        self.assertEqual(cm.exception.status, 404)

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", f"/api/jobs/{jid}/cover/1?token=secret")
        r = conn.getresponse()
        body = r.read()
        conn.close()
        self.assertEqual((r.status, r.getheader("Content-Type")), (200, "image/jpeg"))
        self.assertTrue(body.startswith(b"\xff\xd8"))

        e.job_action(jid, "approve")
        d = e.job_detail(jid)
        saved = Path(d["video"]["saved"])
        self.assertEqual(d["publish"]["saved"], str(saved.parent))
        self.assertEqual(sorted(p.name for p in saved.parent.iterdir()),
                         sorted([saved.name, f"{saved.stem} - titles.txt", f"{saved.stem} - cover 1.jpg"]))
        self.assertEqual((len(self.asked), len(self.plates.bought)), (1, 1), "approving does not pay for them a second time")

    def test_the_cover_words_can_be_changed_for_free_on_the_picture_already_bought(self):
        e = self.eng
        jid = self.at_review()
        e.job_action(jid, "kit")
        d = self.made(jid)
        before, made, credits = e.job_cover(jid, 1).read_bytes(), d["publish"]["made"], d["credits"]
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        conn.request("POST", f"/api/jobs/{jid}/cover/1?token=secret", json.dumps({"lines": ["only", "30 fps"], "punch": 1}), {"Content-Type": "application/json"})
        r = conn.getresponse()
        d = json.loads(r.read())
        conn.close()
        k = d["publish"]
        self.assertEqual((r.status, k["covers"][0]["lines"], k["covers"][0]["punch"], k["making"], d["credits"], len(self.plates.bought)), (200, ["ONLY", "30 FPS"], 1, False, credits, 1))
        self.assertTrue(k["made"] > made and e.job_cover(jid, 1).read_bytes() != before, "a new picture, at a new address")
        self.assertIn("Cover text changed to ONLY / 30 FPS", self.lines(e, jid))
        self.assertEqual(k["covers"][0]["style"], {"scale": 1.0, "shift": 0, "front": False, "fonts": ["auto", "auto"], "colors": ["auto", "auto"]})
        plain = e.job_cover(jid, 1).read_bytes()
        look = {"scale": 0.7, "shift": 120, "front": True, "fonts": ["clean"], "colors": ["yellow", "black"]}
        d = e.set_cover_words(jid, 1, ["ONLY", "30 FPS"], 1, look)
        self.assertEqual(d["publish"]["covers"][0]["style"], dict(look, fonts=["clean", "auto"]))
        self.assertNotEqual(e.job_cover(jid, 1).read_bytes(), plain)
        for bad in ({"scale": 3}, {"shift": 5000}, {"fonts": ["comic"]}, {"colors": ["pink"]}, "big"):
            with self.assertRaises(ApiError) as cm:
                e.set_cover_words(jid, 1, ["ONLY"], 1, bad)
            self.assertEqual(cm.exception.status, 400)
        for lines in ([], ["A LINE FAR TOO LONG TO DRAW"], ["A", "B", "C", "D"], "ONLY"):
            with self.assertRaises(ApiError) as cm:
                e.set_cover_words(jid, 1, lines, 1)
            self.assertEqual(cm.exception.status, 400)
        with self.assertRaises(ApiError) as cm:
            e.set_cover_words(jid, 2, ["ONLY"], 1)
        self.assertEqual(cm.exception.status, 404)
        (e._kit_dir(jid) / "plate1.png").unlink()
        with self.assertRaises(ApiError) as cm:
            e.set_cover_words(jid, 1, ["ONLY"], 1)
        self.assertEqual(cm.exception.status, 409)
        self.assertFalse(e.job_detail(jid)["publish"]["covers"][0]["editable"])
        e.job_action(jid, "approve")
        wait_until(lambda: e.job_detail(jid)["publish"]["saved"], timeout=60, msg="copies saved")
        self.assertIn("ONLY / 30 FPS", next(Path(e.job_detail(jid)["publish"]["saved"]).glob("* - titles.txt")).read_text(encoding="utf-8-sig"))

    def test_with_auto_kit_on_they_are_made_by_themselves_when_a_short_is_approved(self):
        e = self.eng
        jid = self.at_review()
        e.auto_kit = True
        e.job_action(jid, "approve")
        d = self.made(jid)
        saved = Path(d["video"]["saved"])
        self.assertEqual((d["publish"]["saved"], len(self.asked)), (str(saved.parent), 1))
        self.assertTrue((saved.parent / f"{saved.stem} - titles.txt").is_file() and (saved.parent / f"{saved.stem} - cover 1.jpg").is_file())
        e.job_action(jid, "kit")  # "Make again" works on an approved Short too
        self.made(jid)
        self.assertEqual(len(self.asked), 2)

    def test_a_failed_request_is_reported_and_keeps_what_was_there(self):
        e = self.eng
        jid = self.at_review()
        e.job_action(jid, "kit")
        self.made(jid)
        self.fail = "The model did not answer."
        e.job_action(jid, "kit")
        k = self.made(jid)["publish"]
        self.assertEqual((k["error"], len(k["titles"])), ("The model did not answer.", 3))
        self.assertIn("Titles and covers could not be made. The model did not answer.", self.lines(e, jid))

    def test_nothing_caps_what_a_day_spends_on_covers(self):
        e = self.eng
        jid = self.at_review()
        for n in (1, 2, 3, 4, 5):     # 22.5 credits in a day: each one was asked for
            e.job_action(jid, "kit")
            k = self.made(jid)["publish"]
            self.assertEqual((len(k["covers"]), k["error"], len(self.plates.bought)), (1, "", n))
        self.assertFalse(hasattr(publish, "COVER_DAILY_CAP"))

    def test_make_again_takes_the_users_direction_for_the_cover(self):
        e = self.eng
        jid = self.at_review()
        heard = []
        def asker(source_title, script, games_line, shots, model, direction=""):
            heard.append(direction)
            return self.asker(source_title, script, games_line, shots, model)
        e.kit_asker = asker
        for bad in (5, ["darker"]):
            with self.assertRaises(ApiError):
                e.job_action(jid, "kit", direction=bad)
        with self.assertRaises(ApiError):
            e.job_action(jid, "approve", direction="darker")
        e.job_action(jid, "kit", direction="  Show the boss,   not the hero. Night time. ")
        k = self.made(jid)["publish"]
        self.assertEqual((heard, k["direction"]), (["Show the boss, not the hero. Night time."], "Show the boss, not the hero. Night time."))
        self.assertIn("The editor's own direction for this picture, which wins wherever it differs from the above: Show the boss, not the hero. Night time. Absolutely no text", self.plates.bought[-1][0])
        e.job_action(jid, "kit")      # nothing said this time: the last direction still stands
        kept = self.made(jid)["publish"]["direction"]
        self.assertEqual((heard[-1], kept, len(heard)), ("Show the boss, not the hero. Night time.", "Show the boss, not the hero. Night time.", 2))
        e.job_action(jid, "kit", direction="")      # cleared
        cleared = self.made(jid)["publish"]["direction"]
        self.assertEqual((heard[-1], cleared, len(heard)), ("", "", 3))
        self.assertNotIn("editor's own direction", self.plates.bought[-1][0])
        self.assertNotIn("editor_direction", publish.plate_prompt("Game", "", ""))

    def test_removing_the_job_removes_its_covers(self):
        e = self.eng
        jid = self.at_review()
        e.job_action(jid, "kit")
        self.made(jid)
        folder = Path(self.dir) / "publish" / f"job{jid}"
        self.assertTrue((folder / "cover1.jpg").is_file())
        e.job_action(jid, "remove")
        wait_until(lambda: not folder.exists(), msg="covers removed")


class OpenRouterPicture(unittest.TestCase):
    """The cover picture bought through OpenRouter (publish.OpenPlates), with the request itself stood in for."""

    PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 4000

    def setUp(self):
        self.sent: list = []
        self.reply: object = {"data": [{"b64_json": base64.b64encode(self.PNG).decode(), "media_type": "image/png"}], "usage": {"cost": 0.17}}
        self.real = openrouter.image
        openrouter.image = self.image
        self.addCleanup(setattr, openrouter, "image", self.real)

    def image(self, body):
        self.sent.append(body)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def test_it_sends_the_reference_frame_and_saves_the_picture_and_says_what_it_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            ref, dest = Path(tmp) / "reference.jpg", Path(tmp) / "work" / "plate.png"
            ref.write_bytes(b"\xff\xd8frame")
            reserved: list = []
            spent = publish.buy_plate(publish.OpenPlates(), "a driver in a red car", ref, dest, reserved.append)
            self.assertEqual((spent, reserved, dest.read_bytes()), (0.17, [0.0], self.PNG))
            body = self.sent[0]
            self.assertEqual((body["model"], body["aspect_ratio"], body["quality"], body["n"], body["prompt"]), ("openai/gpt-image-2", "9:16", "high", 1, "a driver in a red car"))
            self.assertEqual(body["input_references"], [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8frame").decode()}}])

    def test_a_refusal_or_an_empty_reply_is_said_in_plain_words_and_nothing_is_left_behind(self):
        with tempfile.TemporaryDirectory() as tmp:
            ref, dest = Path(tmp) / "reference.jpg", Path(tmp) / "plate.png"
            ref.write_bytes(b"\xff\xd8frame")
            self.reply = ModelError("The OpenRouter account is out of credit. Top it up, then press Retry.", retry=False)
            with self.assertRaises(publish.PublishError) as cm:
                publish.buy_plate(publish.OpenPlates(), "x", ref, dest, lambda _p: None)
            self.assertEqual(str(cm.exception), "The OpenRouter account is out of credit. Top it up, then press Make again.")
            self.reply = {"data": []}
            with self.assertRaises(publish.PublishError) as cm:
                publish.buy_plate(publish.OpenPlates(), "x", ref, dest, lambda _p: None)
            self.assertIn("did not finish the cover picture", str(cm.exception))
            self.assertFalse(dest.exists())

    def test_it_sells_no_cutout_so_the_words_go_on_top(self):
        with tempfile.TemporaryDirectory() as tmp:
            plate, cut = Path(tmp) / "plate.png", Path(tmp) / "cutout.png"
            plate.write_bytes(self.PNG)
            self.assertEqual((publish.buy_cutout(publish.OpenPlates(), plate, cut, lambda _p: None), cut.exists()), (0.0, False))


class DollarPlates(FakePlates):
    """Stands in for OpenRouter: priced afterwards, in dollars, with no cutout."""

    name, label, dollars = "OpenRouter", "OpenRouter · GPT Image 2", True

    def quote(self, text):
        return 0.0

    def generate(self, text, dest, reference=None):
        super().generate(text, dest, reference)
        return 0.17

    def quote_cutout(self, image):
        raise VoiceError("OpenRouter sells no cutout.", retry=False)


@unittest.skipUnless(HAVE_FFMPEG and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class TheKitWithoutHiggsfield(TheKitAction):
    """On a PC with no Higgsfield tool the cover is bought through OpenRouter and counted in dollars."""

    def setUp(self):
        super().setUp()
        self.eng.plates = publish.Plates()            # the real default, as on a new owner's PC
        self.plates = self.eng.open_plates = DollarPlates()
        real = voice.find_program

        def missing():
            raise VoiceError("The Higgsfield tool is not installed.", retry=False)
        voice.find_program = missing
        self.addCleanup(setattr, voice, "find_program", real)

    def test_at_review_they_are_made_on_request_and_copied_beside_the_video_on_approval(self):
        e = self.eng
        jid = self.at_review()
        d = e.job_detail(jid)
        self.assertEqual(d["publish"]["service"], "OpenRouter")
        cost, credits = d["cost"], d["credits"]
        e.job_action(jid, "kit")
        d = self.made(jid)
        k = d["publish"]
        self.assertEqual((len(k["covers"]), k["error"], k["credits"], k["cover_cost"], len(self.plates.bought), self.plates.cuts), (1, "", 0.0, 0.17, 1, []))
        self.assertEqual(d["credits"], credits)
        self.assertAlmostEqual(d["cost"], cost + 0.01 + 0.17, places=6)
        self.assertTrue(any("the cover made, $0.17 on OpenRouter" in x for x in self.lines(e, jid)), self.lines(e, jid))
        self.assertTrue(e.job_cover(jid, 1).is_file())

    def test_with_the_tool_installed_higgsfield_still_makes_it(self):
        e = self.eng
        voice.find_program = lambda: "hf.exe"
        self.assertIs(e._cover_plates(), e.plates)
        fake = e.plates = FakePlates()
        self.assertIs(e._cover_plates(), fake)
