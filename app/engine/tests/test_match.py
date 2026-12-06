"""Matching footage to the words: the scene list and its saved copy, the model's answers and their checks, the
placing rules, and the Footage worker with a matcher.

Every model call is a fake `ask` and every frame a fake `snap`, so nothing here touches the network or a video file.
The worker tests build their own clip and need ffmpeg.
"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from engine import footage, match
from engine.openrouter import ModelError
from engine.stages import footage_worker, real_assemble, real_master, shots_worker

from .helpers import EngineCase, Gauge, instrumented_stages, jobs_by, quiet, wait_until
from .test_final import clip, fake_planner
from .test_master import HAVE_FFMPEG, seed_voiced_job

TRAILER = {"seconds": 60.0, "cuts": [10.0, 12.0, 20.0, 31.0], "dark": [(40.0, 44.0)], "trailer": True,
           "label": "Official Trailer · Studio", "credit": "Footage from Studio", "crop": None}
SHOTS = [{"start": 0.0, "end": 4.0, "words": "thousands of people", "what": "A crowd"}, {"start": 4.0, "end": 8.0, "words": "a fast car", "what": "A chase"}]


def reply(obj, cost=0.001):
    return {"text": obj if isinstance(obj, str) else json.dumps(obj), "cost": cost, "tokens_in": 10, "tokens_out": 5}


def scene_rows(count, card=()):
    return {"scenes": [{"n": n, "what": f"Scene number {n} of the city", "mood": "calm", "card": n in card} for n in range(1, count + 1)]}


def broke_no_rule(src, at, need):
    lo, hi = footage._usable(src)
    return not (lo <= at and at + need <= hi) or any(at + 0.15 < c < at + need - 0.05 for c in src["cuts"]) or any(a < at + need and b > at for a, b in src.get("dark") or [])


class Scenes(unittest.TestCase):
    def test_a_source_is_cut_into_scenes_at_its_cuts_and_long_stretches_into_pieces(self):
        self.assertEqual(footage.runs(TRAILER), [(3.0, 10.0), (10.08, 12.0), (12.08, 20.0), (20.08, 31.0), (31.08, 40.0), (44.15, 55.0)])
        w = match.windows(TRAILER)
        self.assertEqual(w[:3], [(3.0, 6.5), (6.5, 10.0), (10.08, 12.0)], "a 7 s stretch is two scenes; a 1.9 s one is one")
        self.assertFalse(any(a < 44.15 and b > 40.0 for a, b in w), "nothing on the black stretch")
        self.assertTrue(all(b - a >= match.MIN_SCENE_SECONDS for a, b in match.windows(dict(TRAILER, cuts=[4.0, 5.0], dark=[]))), "a stretch no shot fits in is not described")
        long = {"seconds": 900.0, "cuts": [], "trailer": False}
        self.assertEqual(len(match.windows(long)), match.MAX_SCENES, "a very long source is sampled, not sent whole")

    def test_the_models_scene_list_must_cover_every_frame_once(self):
        got = match.parse_scenes("```json\n" + json.dumps(scene_rows(3, card={2})) + "\n```", 3)
        self.assertEqual([(s["what"], s["card"]) for s in got], [("Scene number 1 of the city", False), ("Scene number 2 of the city", True), ("Scene number 3 of the city", False)])
        two = scene_rows(2)
        for bad in ("nope", "[]", json.dumps(two), json.dumps({"scenes": two["scenes"] + [{"n": 2, "what": "again"}]}),
                    json.dumps({"scenes": two["scenes"] + [{"n": 9, "what": "out of range"}]}), json.dumps({"scenes": two["scenes"] + [{"n": 3, "what": " "}]})):
            with self.assertRaises(ModelError):
                match.parse_scenes(bad, 3)

    def test_describing_sends_frames_and_the_game_only_and_retries_once(self):
        asked: list = []
        answers = [reply("not json", 0.002), reply(scene_rows(len(match.windows(TRAILER))), 0.003)]

        def ask(body):
            asked.append(body)
            return answers[len(asked) - 1]

        src = dict(TRAILER, file=r"C:\Users\someone\Library\Game\clip.mp4")
        got = match.describe(src, "Test Game", "m", ask, lambda path, at, crop: b"JPEG")
        self.assertEqual((len(asked), round(got["cost"], 4), len(got["scenes"])), (2, 0.005, len(match.windows(TRAILER))))
        self.assertEqual((got["scenes"][0]["start"], got["scenes"][0]["end"], got["scenes"][0]["what"]), (3.0, 6.5, "Scene number 1 of the city"))
        sent = json.dumps(asked[0])
        self.assertIn("Test Game", sent)
        self.assertNotIn("someone", sent, "no file path or label leaves the PC")
        self.assertNotIn("Studio", sent)
        with self.assertRaises(ModelError) as cm:
            match.describe(src, "Test Game", "m", lambda body: reply("still not json", 0.002), lambda path, at, crop: b"JPEG")
        self.assertEqual(cm.exception.cost, 0.004, "two bad answers end it, and what they cost is still known")

    def test_the_scene_list_is_saved_once_and_dropped_when_the_file_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "footage"
            cache.mkdir()
            (cache / "abc123.mp4").write_bytes(b"x" * 500)
            down = dict(TRAILER, file=str(cache / "abc123.mp4"))
            lib = dict(TRAILER, file=str(Path(tmp) / "Library" / "Game" / "clip.mp4"))
            self.assertEqual(match.cache_file(down, cache), cache / "abc123.scenes.json", "beside the downloaded file")
            self.assertEqual(match.cache_file(lib, cache).parent, cache / "scenes", "never inside the library")
            scenes = [{"start": 3.0, "end": 6.5, "what": "A city at night", "mood": "calm", "card": False}]
            path = match.cache_file(down, cache)
            self.assertIsNone(match.load(path, down))
            match.save(path, down, scenes, "m")
            self.assertEqual(match.load(path, down), [dict(scenes[0], framing="unknown", focus_x=None, boxes=[], talking=False)], "a list saved without framing reads as: not known, in the middle")
            self.assertEqual(sorted(p.name for p in cache.iterdir()), ["abc123.mp4", "abc123.scenes.json"], "no work file left behind")
            (cache / "abc123.mp4").write_bytes(b"x" * 600)
            self.assertIsNone(match.load(path, down), "a different file under the same name is described again")
            (cache / "abc123.mp4").write_bytes(b"x" * 500)
            path.write_text(path.read_text(encoding="utf-8").replace(f'"version": {match.VERSION}', '"version": 1'), encoding="utf-8")
            self.assertIsNone(match.load(path, down), "a list made by an older method is not trusted")
            path.write_text("{broken", encoding="utf-8")
            self.assertIsNone(match.load(path, down))


class Picks(unittest.TestCase):
    def test_the_models_matches_must_answer_every_shot_with_real_scenes(self):
        good = {"shots": [{"n": 2, "picks": [{"id": 5, "fit": 3}, {"id": 1, "fit": 9}, {"id": 2, "fit": 1}, {"id": 3, "fit": 1}]}, {"n": 1, "picks": []}]}
        got = match.parse_picks(json.dumps(good), 2)
        self.assertEqual(got, [[], [{"id": 5, "fit": 3}, {"id": 1, "fit": 1}, {"id": 2, "fit": 1}]], "in shot order, three picks at most, an odd fit counts as the lowest")
        for bad in ("nope", '{"shots": 1}', json.dumps({"shots": good["shots"][:1]}), json.dumps({"shots": good["shots"] + [{"n": 3, "picks": []}]}),
                    json.dumps({"shots": [{"n": 1, "picks": []}, {"n": 1, "picks": []}]}), json.dumps({"shots": [{"n": 1, "picks": [{"id": "five"}]}, {"n": 2, "picks": []}]}),
                    json.dumps({"shots": [{"n": 1}, {"n": 2, "picks": []}]})):
            with self.assertRaises(ModelError):
                match.parse_picks(bad, 2)
        self.assertEqual(match.problems(got, {1, 2, 3, 5}), [])
        self.assertIn("do not exist (5)", match.problems(got, {1, 2, 3})[0])
        self.assertEqual(match.problems([[], []], {1}), ["The matches picked nothing for any shot."])
        same = [[{"id": 1, "fit": 3}]] * 4
        self.assertEqual(match.problems(same, {1}), ["The matches put the same few scenes on most shots."])

    def test_a_bad_answer_gets_one_more_go_and_is_told_why(self):
        offered = [{"id": 1, "source": 1, "what": "A crowd on a beach", "mood": "busy", "shots": [1, 2]}]
        asked: list = []
        answers = [reply({"shots": [{"n": 1, "picks": [{"id": 7, "fit": 3}]}, {"n": 2, "picks": []}]}), reply({"shots": [{"n": 1, "picks": [{"id": 1, "fit": 3}]}, {"n": 2, "picks": []}]})]

        def ask(body):
            asked.append(body)
            return answers[len(asked) - 1]

        got = match.choose("Test Game", SHOTS, offered, "m", ask)
        self.assertEqual((got["picks"], got["cost"]), ([[{"id": 1, "fit": 3}], []], 0.002))
        self.assertIn("do not exist (7)", asked[1]["messages"][-1]["content"])
        task = json.loads(asked[0]["messages"][1]["content"])
        self.assertEqual(task["shots"][0], {"n": 1, "seconds": 4.0, "words": "thousands of people", "idea": "A crowd"})
        self.assertEqual(task["scenes"], offered)
        twice = match.choose("Test Game", SHOTS, offered, "m", lambda body: reply("no"))
        self.assertEqual((twice["picks"], twice["cost"]), (None, 0.002))
        self.assertTrue(twice["why"])


class PlacingMatchedFootage(unittest.TestCase):
    def wish(self, at, fit=3, source=0, what="wanted"):
        return {"source": source, "at": at, "fit": fit, "what": what}

    def test_a_shot_sits_on_the_scene_it_asked_for_without_a_cut_inside(self):
        spots = footage.place_matched([4.0, 4.0], [TRAILER], [[self.wish(16.0, what="crowd")], [self.wish(25.5, what="car")]])
        self.assertEqual([(s[0], s[1], s[2]["what"]) for s in spots], [(0, 14.0, "crowd"), (0, 23.5, "car")], "centred on the wanted moment")
        edge = footage.place_matched([4.0], [TRAILER], [[self.wish(13.0)]])
        self.assertEqual(edge[0][1], 12.08, "pushed in from the cut rather than across it")
        for s in spots + edge:
            self.assertFalse(broke_no_rule(TRAILER, s[1], 4.0))

    def test_a_scene_that_is_too_short_falls_back_to_the_second_choice(self):
        spots = footage.place_matched([4.0], [TRAILER], [[self.wish(11.0, what="too short"), self.wish(35.0, fit=2, what="second")]])
        self.assertEqual((spots[0][1], spots[0][2]["what"]), (33.0, "second"), "the 1.9 s scene between the cuts at 10 and 12 cannot hold a 4 s shot")

    def test_footage_is_never_used_twice_and_the_better_fit_gets_it(self):
        wants = [[self.wish(16.0, fit=2, what="shared"), self.wish(35.0, fit=1, what="spare")], [self.wish(16.0, fit=3, what="shared")]]
        spots = footage.place_matched([4.0, 4.0], [TRAILER], wants)
        self.assertEqual([(s[1], s[2]["what"]) for s in spots], [(33.0, "spare"), (14.0, "shared")], "the stronger match keeps the scene; the other takes its second choice")
        long = dict(TRAILER, cuts=[], dark=[])
        near = footage.place_matched([4.0, 4.0], [long], [[self.wish(20.0)], [self.wish(23.0)]])
        self.assertEqual([s[1] for s in near], [18.0, 22.4], "two moments of one long take: the second slides clear of the first")
        self.assertIsNone(footage.place_matched([4.0, 4.0], [long], [[self.wish(20.0)], [self.wish(20.5)]])[1][2], "the very same moment is refused")

    def test_no_wish_is_granted_on_a_black_stretch_or_a_trailers_ends(self):
        spots = footage.place_matched([4.0, 4.0, 4.0], [TRAILER], [[self.wish(42.0)], [self.wish(1.0)], [self.wish(58.0)]])
        self.assertTrue(all(s is not None and s[2] is None for s in spots), "each is placed in order instead")
        for s in spots:
            self.assertFalse(broke_no_rule(TRAILER, s[1], 4.0))

    def test_shots_with_no_usable_wish_walk_forward_around_what_is_taken(self):
        spots = footage.place_matched([4.0, 4.0, 4.0], [TRAILER], [[], [self.wish(5.0)], [{"source": 7, "at": 1.0, "fit": 3, "what": "no such source"}]])
        self.assertEqual((spots[1][1], spots[1][2]["what"]), (3.0, "wanted"))
        self.assertEqual([(s[1], s[2]) for s in (spots[0], spots[2])], [(12.08, None), (20.08, None)], "the first free stretch after the taken one, then the next")
        self.assertEqual([s[:2] for s in footage.place_matched([4.0, 4.0], [TRAILER], [[], []])], footage.place([4.0, 4.0], [TRAILER]), "no wishes at all = the old placing")
        tight = {"seconds": 9.0, "cuts": [], "trailer": False}
        both = footage.place_matched([5.0, 5.0], [tight], [[self.wish(4.0)], []])
        self.assertEqual((both[0][1], both[1][:2]), (1.5, (0, 0.0)), "when everything is taken a shot reuses footage rather than going without")

    def test_between_equal_fits_the_source_used_least_wins(self):
        two = [dict(TRAILER, cuts=[], dark=[]), dict(TRAILER, cuts=[], dark=[])]
        wants = [[self.wish(10.0, source=0)], [self.wish(30.0, source=0, what="a"), self.wish(30.0, source=1, what="b")], [self.wish(40.0, source=0, fit=3, what="c"), self.wish(40.0, source=1, fit=2, what="d")]]
        spots = footage.place_matched([4.0] * 3, two, wants)
        self.assertEqual([(s[0], s[2]["what"]) for s in spots], [(0, "wanted"), (1, "b"), (0, "c")], "an equal fit goes to the quieter source; a better fit is never traded away")

    def test_fill_says_what_the_matched_footage_shows(self):
        src = dict(TRAILER, file="yt.mp4")
        filled = footage.fill(SHOTS, [src], [[self.wish(16.0, what="A crowd on a beach")], []])
        self.assertEqual((filled[0]["at"], filled[0]["scene"], filled[0]["source"]), (14.0, "A crowd on a beach", "Official Trailer · Studio · shows: A crowd on a beach"))
        self.assertEqual((filled[1]["scene"], filled[1]["source"], filled[1]["credit"]), (None, "Official Trailer · Studio", "Footage from Studio"))
        plain = footage.fill(SHOTS, [src])
        self.assertEqual([(s["at"], s["scene"], s["source"]) for s in plain], [(3.0, None, "Official Trailer · Studio"), (12.08, None, "Official Trailer · Studio")])


class WholeMatch(unittest.TestCase):
    """match.run with a fake model: describe, save, offer, pick."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / "footage"
        self.cache.mkdir()
        (self.cache / "abc123.mp4").write_bytes(b"x" * 500)
        self.src = dict(TRAILER, file=str(self.cache / "abc123.mp4"))
        self.count = len(match.windows(self.src))
        self.asked: list = []
        self.logs: list = []
        self.picks: object = {"shots": [{"n": 1, "picks": [{"id": 3, "fit": 3}]}, {"n": 2, "picks": [{"id": 1, "fit": 2}]}]}

    def ask(self, body):
        self.asked.append(body)
        if isinstance(body["messages"][0]["content"], list):  # frames: a describe call
            return reply(scene_rows(self.count, card={2}), 0.004)
        return reply(self.picks, 0.001)

    def run_it(self):
        return match.run("Test Game", SHOTS, [self.src], self.logs.append, model="m", cache=self.cache, ask=self.ask, snapper=lambda path, at, crop: b"JPEG")

    def test_scenes_are_described_once_then_matched_and_cards_are_kept_off_screen(self):
        got = self.run_it()
        self.assertEqual((len(self.asked), round(got["cost"], 4)), (2, 0.005))
        self.assertTrue((self.cache / "abc123.scenes.json").is_file())
        self.assertIn((6.5, 10.0), self.src["dark"], "the scene the model called a card is now treated like black")
        offered = json.loads(self.asked[1]["messages"][1]["content"])["scenes"]
        self.assertNotIn("Scene number 2 of the city", [o["what"] for o in offered])
        self.assertEqual([o["what"][13] for o in offered][:2], ["4", "5"], "scenes too short for any shot (1 beside the card, 3 at 1.9 s) are not offered")
        self.assertEqual(set(offered[0]), {"id", "source", "what", "mood", "shots"})
        self.assertNotIn("abc123", json.dumps(self.asked[1]), "no file name in the request")
        self.assertEqual([w[0]["what"] for w in got["wants"]], ["Scene number 6 of the city", "Scene number 4 of the city"], "ids are turned back into moments of footage")
        filled = footage.fill(SHOTS, [self.src], got["wants"])
        self.assertTrue(all(s["scene"] and not broke_no_rule(self.src, s["at"], 4.0) for s in filled))
        self.assertTrue(self.logs[0].startswith(f"Described {self.count} scenes of abc123.mp4"))

        self.asked.clear()
        again = self.run_it()
        self.assertEqual((len(self.asked), again["cost"]), (1, 0.001), "the second job with this trailer pays for matching only")

    def test_any_trouble_means_no_matches_and_a_line_in_the_history_never_an_error(self):
        self.picks = "not json"
        got = self.run_it()
        self.assertEqual((got["wants"], round(got["cost"], 4)), (None, 0.006))
        self.assertIn("placed in trailer order: the matching answer was unusable twice", self.logs[-1])

        def down(body):
            raise ModelError("Could not reach OpenRouter.")

        got = match.run("Test Game", SHOTS, [self.src], self.logs.append, model="m", cache=self.cache, ask=down, snapper=lambda *a: b"JPEG")
        self.assertEqual(got, {"wants": None, "cost": 0.0})
        self.assertIn("matching did not work. Could not reach OpenRouter.", self.logs[-1])

        (self.cache / "abc123.scenes.json").unlink()

        def no_frames(path, at, crop):
            raise footage.FootageError("A frame could not be read from abc123.mp4.")

        got = match.run("Test Game", SHOTS, [self.src], self.logs.append, model="m", cache=self.cache, ask=self.ask, snapper=no_frames)
        self.assertIsNone(got["wants"])
        self.assertIn("could not be described", self.logs[-2])
        self.assertIn("no described scene is long enough", self.logs[-1])
        self.assertEqual(footage.fill(SHOTS, [self.src], got["wants"])[0]["at"], 12.08, "and the shots go in order, past the card")


@unittest.skipUnless(HAVE_FFMPEG and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class FootageWorkerWithAMatcher(EngineCase):
    """A voiced job through real Master, Shot plan, Footage and Assemble, with a fake finder and a fake matcher."""

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clip = clip(Path(self.tmp.name) / "trailer.mp4", 12.0)
        self.seen: list = []

    def finder(self, game, need, log):
        return {"cost": 0.002, "sources": [{"file": str(self.clip), "label": "Test Trailer · Test Channel", "credit": "Footage from Test Channel",
                                           "seconds": 12.0, "cuts": [], "trailer": False}]}

    def go(self, matcher):
        real = {"master": real_master, "shots": shots_worker(fake_planner), "footage": footage_worker(self.finder, matcher), "assemble": real_assemble}
        e = self.engine(stages=[replace(s, work=real[s.key]) if s.key in real else s for s in instrumented_stages(Gauge(), seconds=0.01)])
        quiet(e)
        jid = seed_voiced_job(e, self.dir)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 8 or jobs_by(e)[jid]["status"] == "stuck", timeout=120, msg="job at Review")
        self.assertEqual((jobs_by(e)[jid]["status"], jobs_by(e)[jid]["note"]), ("waiting", ""))
        return e.job_detail(jid)

    def test_matched_shots_say_what_they_show_and_the_cost_is_charged(self):
        def matcher(game, shots_, sources, log):
            self.seen.append((game, [s["words"] for s in shots_], len(sources)))
            return {"cost": 0.004, "wants": [[{"source": 0, "at": 9.0, "fit": 3, "what": "A city at night"}]] + [[] for _ in shots_[1:]]}

        d = self.go(matcher)
        self.assertEqual((self.seen[0][0], self.seen[0][2]), ("Test Game", 1))
        self.assertTrue(all(self.seen[0][1]), "the matcher is given the words of every shot")
        first, rest = d["shots"][0], d["shots"][1:]
        self.assertEqual((first["scene"], first["source"]), ("A city at night", "Test Trailer · Test Channel · shows: A city at night"))
        self.assertTrue(all(s["scene"] is None and s["source"] == "Test Trailer · Test Channel" and not s["missing"] for s in rest))
        self.assertTrue(all(s["credit"] == "Footage from Test Channel" for s in d["shots"]))
        self.assertEqual(d["cost"], 0.007, "plan, footage pick and matching are all charged to the job")
        self.assertTrue(any(f"1 matched to the words by google/gemini-3.1-flash-lite, {len(rest)} in trailer order" in h["text"] for h in d["history"]))
        self.assertTrue(d["video"]["seconds"] > 0)

    def test_a_matcher_that_breaks_never_stops_the_job(self):
        def broken(game, shots_, sources, log):
            raise RuntimeError("boom")

        d = self.go(broken)
        self.assertTrue(all(s["scene"] is None and not s["missing"] and s["file"] for s in d["shots"]))
        lines = [h["text"] for h in d["history"]]
        self.assertIn("Footage was placed in trailer order: matching did not work (RuntimeError).", lines)
        self.assertTrue(any(l.startswith("Rendered ") for l in lines))

        wrong = self.go(lambda game, shots_, sources, log: {"cost": 0.0, "wants": [["not a wish"]]})
        self.assertIn("Footage was placed in trailer order: the matches could not be used.", [h["text"] for h in wrong["history"]])
        self.assertTrue(all(not s["missing"] for s in wrong["shots"]))


class WhoGetsACredit(unittest.TestCase):
    """A publisher's trailer needs no on-screen credit; gameplay another channel recorded does."""

    RESULTS = [{"id": "a1", "title": "Test Game - Official Trailer", "channel": "Publisher", "seconds": 90},
               {"id": "b2", "title": "Test Game - 12 Minutes of Gameplay", "channel": "Outlet", "seconds": 720},
               {"id": "c3", "title": "Test Game Reveal Teaser", "channel": "Outlet", "seconds": 60}]

    def pick(self, reply: str):
        from unittest import mock
        with mock.patch.object(footage.openrouter, "chat", return_value={"text": reply, "cost": 0.001}):
            return footage.choose("Test Game", [dict(r) for r in self.RESULTS], "m", count=3)["picks"]

    def test_the_model_says_which_picks_are_trailers(self):
        picks = self.pick('{"picks": [{"id": "a1", "trailer": true}, {"id": "b2", "trailer": false}]}')
        self.assertEqual([(p["id"], p["trailer"]) for p in picks], [("a1", True), ("b2", False)])

    def test_when_the_model_does_not_say_the_title_decides(self):
        picks = self.pick('{"ids": ["a1", "b2", "c3", "zz", "a1"]}')
        self.assertEqual([(p["id"], p["trailer"]) for p in picks], [("a1", True), ("b2", False), ("c3", True)])

    def test_only_recorded_gameplay_carries_a_credit(self):
        from unittest import mock
        picks = [dict(self.RESULTS[0], trailer=True), dict(self.RESULTS[1], trailer=False)]
        with mock.patch.object(footage, "search", return_value=[dict(r) for r in self.RESULTS]), \
                mock.patch.object(footage, "choose", return_value={"picks": picks, "cost": 0.0}), \
                mock.patch.object(footage, "download", side_effect=lambda i, cache: Path(f"{i}.mp4")), \
                mock.patch.object(footage, "seconds_of", return_value=60.0), mock.patch.object(footage, "scene_cuts", return_value=[]), \
                mock.patch.object(footage, "black_bars", return_value=None), mock.patch.object(footage, "dark_spans", return_value=[]):
            found = footage.find_sources("Test Game", 30.0, lambda _t: None, library=None, cache=Path("."), model="m")
        self.assertEqual([s["credit"] for s in found["sources"]], [None, "SOURCE: Outlet"])
