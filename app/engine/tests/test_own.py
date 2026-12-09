"""The user's own recordings as footage (own.py): reading an index, cutting a stretch once and keeping it, the share
of a Short that shows it, Start again with a choice of its own, and the editor's swap.

Nothing here reaches the network. The "recording" is a small test picture made on the spot; the cutting is real ffmpeg.
"""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from engine import own
from engine.stages import footage_worker, real_assemble, real_master, shots_worker

from .helpers import Gauge, instrumented_stages, quiet
from .test_final import FinalStages, clip, fake_planner
from .test_master import HAVE_FFMPEG, seed_voiced_job


def index(folder: Path, recording: Path, game: str = "Test Game", name: str = "Test Game Folder", count: int = 6) -> Path:
    """An index as the indexing tools write it: `count` good stretches of 6 s, then a menu and a poor one."""
    stretches = [{"id": k, "start": 6.0 * k, "end": 6.0 * k + 6.0, "kind": "combat", "quality": 3 if k % 2 else 2, "note": f"fight number {k}", "thumb": ""} for k in range(count)]
    stretches += [{"id": count, "start": 6.0 * count, "end": 6.0 * count + 6.0, "kind": "menu", "quality": 3, "note": "a menu", "thumb": ""},
                  {"id": count + 1, "start": 6.0 * count + 6.0, "end": 6.0 * count + 12.0, "kind": "combat", "quality": 1, "note": "dull", "thumb": ""}]
    (folder / name).mkdir(parents=True, exist_ok=True)
    (folder / name / "index.json").write_text(json.dumps({"version": 1, "game": game, "folder": name, "recordings": [{"file": str(recording), "stretches": stretches}]}), encoding="utf-8")
    return folder / name


class Shares(unittest.TestCase):
    def test_which_shots_show_own_footage(self):
        self.assertEqual(own.pick_shots(list(range(10)), 50, 0), [1, 3, 5, 7, 9], "half, spread evenly, never the opening shot")
        self.assertEqual(own.pick_shots(list(range(10)), 100, 0), list(range(10)), "all of it means the opening shot too")
        self.assertEqual(own.pick_shots(list(range(10)), 0, 0), [])
        self.assertEqual(len(own.pick_shots(list(range(10)), None, 0)), 4, "automatic is four shots in ten")
        self.assertEqual(own.pick_shots([4, 5, 6], 25, 0), [5], "a game talked about later in the Short")
        self.assertEqual(own.pick_shots([2], 25, 0), [])

    def test_a_share_is_auto_or_a_percent(self):
        self.assertEqual([own.percent_of(v) for v in (None, "auto", 0, 40, 100.0)], [None, None, 0, 40, 100])
        for bad in (-1, 101, "40", True, float("nan")):
            with self.assertRaises(ValueError):
                own.percent_of(bad)


@unittest.skipUnless(HAVE_FFMPEG and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class IndexAndClips(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.rec = clip(self.root / "recordings" / "session.mp4", 50.0)
        self.dir = index(self.root / "index", self.rec)
        self.cache = self.root / "cache"

    def test_a_game_is_found_by_any_of_its_names_and_only_good_stretches_count(self):
        for name in ("Test Game", "test game!", "Test Game Folder"):
            self.assertIsNotNone(own.find(self.root / "index", name), name)
        self.assertIsNone(own.find(self.root / "index", "Another Game"))
        self.assertIsNone(own.find(self.root / "nowhere", "Test Game"))
        idx = own.find(self.root / "index", "Test Game")
        self.assertEqual(len(idx["stretches"]), 6, "the menu and the poor stretch are left out")
        self.assertEqual(own.games(self.root / "index", fresh=True), [{"game": "Test Game", "stretches": 6, "minutes": 1, "saved": 0}])

    def test_a_stretch_is_cut_once_kept_and_the_least_used_come_first(self):
        idx = own.find(self.root / "index", "Test Game")
        log: list[str] = []
        got = own.take(idx, 2, log.append, cache=self.cache)
        self.assertEqual((len(got), log), (2, []))
        for src in got:
            self.assertTrue(Path(src["file"]).is_file() and Path(src["file"]).parent == self.dir / "clips")
            self.assertEqual((src["own"], src["cuts"], src["trailer"], src["label"]), (True, [], False, "Your footage · Test Game"))
            self.assertAlmostEqual(src["seconds"], 6.0, delta=0.3)
            self.assertIn("fight number", src["what"])
        self.assertTrue(all("fight number" in s["what"] and s["framing"] == "gameplay" for s in own.match.load(own.match.cache_file(got[0], self.cache), got[0])),
                        "described from the index, no model asked")
        made = {Path(s["file"]).name: Path(s["file"]).stat().st_mtime_ns for s in got}
        self.assertEqual(set(own.ledger(self.dir)), set(made))
        own.mark(idx, [got[0]["file"]], 7)
        again = own.take(idx, 6, log.append, cache=self.cache)
        self.assertEqual(len(again), 6)
        self.assertEqual(Path(again[-1]["file"]).name, Path(got[0]["file"]).name, "the one a job used comes last")
        self.assertEqual({n: (self.dir / "clips" / n).stat().st_mtime_ns for n in made}, made, "nothing was cut a second time")
        self.assertEqual(own.ledger(self.dir)[Path(got[0]["file"]).name]["jobs"], [7])
        others = own.take(idx, 6, log.append, cache=self.cache, avoid={Path(s["file"]).name for s in again[:5]})
        self.assertEqual([Path(s["file"]).name for s in others], [Path(got[0]["file"]).name], "nothing that was said to be avoided")
        self.assertEqual(own.take(idx, 1, log.append, cache=self.cache, need=9.0), [], "no stretch is long enough for a 9 s shot")
        self.assertEqual(len(own.saved(idx, self.cache, {again[0]["file"]})), 5)
        self.assertEqual(own.games(self.root / "index", fresh=True)[0]["saved"], 6)

    def test_moments_of_action_come_first_and_a_shot_can_ask_for_another_kind(self):
        path = self.dir / "index.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["recordings"][0]["stretches"] += [
            {"id": "a0", "start": 13.0, "end": 18.0, "kind": "combat", "quality": 3, "note": "player firing at bugs", "action": True},
            {"id": "a1", "start": 25.0, "end": 30.0, "kind": "combat", "quality": 3, "note": "player firing a laser", "action": True},
            {"id": 90, "start": 31.0, "end": 36.0, "kind": "drop", "quality": 2, "note": "pod coming down", "thumb": ""}]
        path.write_text(json.dumps(raw), encoding="utf-8")
        idx = own.find(self.root / "index", "Test Game")
        log: list[str] = []
        first = own.take(idx, 2, log.append, cache=self.cache)
        self.assertEqual(sorted(s["what"] for s in first), ["player firing a laser", "player firing at bugs"], log)
        self.assertTrue(all(s["action"] and abs(s["seconds"] - 5.0) < 0.6 for s in first))
        own.mark(idx, [s["file"] for s in first], 3)
        again = own.take(idx, 3, log.append, cache=self.cache)
        self.assertEqual([s["action"] for s in again], [True, True, False], "a used fight still beats an unused whole stretch")
        asked = own.take(idx, 2, log.append, cache=self.cache, asked=["Then your drop pod slams into the planet", "a fight"])
        self.assertEqual([s["what"] for s in asked][0], "pod coming down")
        self.assertTrue(asked[1]["action"])
        self.assertEqual({s["what"] for s in own.saved(idx, self.cache, set())}, {"player firing a laser", "player firing at bugs"},
                         "clips of whole stretches are no longer offered once the index marks action")

    def test_drives_crashes_deaths_and_people_take_turns_with_the_fights(self):
        path = self.dir / "index.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["recordings"][0]["stretches"] += [
            {"id": "a0", "start": 1.0, "end": 6.0, "kind": "combat", "quality": 3, "note": "player firing at police", "action": True},
            {"id": "a1", "start": 7.0, "end": 12.0, "kind": "combat", "quality": 3, "note": "player firing from a car", "action": True},
            {"id": "m0", "start": 13.0, "end": 18.0, "kind": "driving", "quality": 3, "note": "player speeding down a highway"},
            {"id": "m1", "start": 19.0, "end": 24.0, "kind": "crash", "quality": 3, "note": "player's car hitting a truck"},
            {"id": "m2", "start": 25.0, "end": 30.0, "kind": "death", "quality": 3, "note": "player run over, screen fading"},
            {"id": "m3", "start": 31.0, "end": 36.0, "kind": "npc", "quality": 3, "note": "player arguing with a shopkeeper"}]
        path.write_text(json.dumps(raw), encoding="utf-8")
        idx = own.find(self.root / "index", "Test Game")
        log: list[str] = []
        got = own.take(idx, 5, log.append, cache=self.cache)
        kinds = {next(k for k in ("highway", "truck", "fading", "shopkeeper", "firing") if k in s["what"]) for s in got}
        self.assertEqual(kinds, {"highway", "truck", "fading", "shopkeeper", "firing"}, "one of each sort before a second fight")
        asked = own.take(idx, 2, log.append, cache=self.cache, asked=["and then you crash straight into a wall"])
        self.assertIn("truck", asked[0]["what"], "a shot that talks of a crash gets one first")
        self.assertEqual(len(own.saved(idx, self.cache, set())), 5, "the editor is offered them like the moments of action")

    def test_a_recording_that_moved_is_said_not_fatal(self):
        idx = own.find(self.root / "index", "Test Game")
        self.rec.unlink()
        log: list[str] = []
        self.assertEqual(own.take(idx, 2, log.append, cache=self.cache), [])
        self.assertTrue(log and "not where the index says" in log[0])


@unittest.skipUnless(HAVE_FFMPEG and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class AShortWithOwnFootage(FinalStages):
    """A voiced job run through the real Master, Shot plan, Footage and Assemble, with a trailer from the finder and
    an index of the user's own footage of the same game."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.trailer = clip(self.root / "trailer.mp4", 40.0)
        self.rec = clip(self.root / "recordings" / "session.mp4", 50.0)
        self.own_dir = index(self.root / "index", self.rec)
        self.found = True

        def finder(game, need, log):
            if not self.found:
                raise own.footage.FootageError("No official footage was found.", retry=False)
            return {"cost": 0.0, "sources": [{"file": str(self.trailer), "label": "Test Trailer · Test Channel", "credit": None, "seconds": 40.0, "cuts": [10.0, 20.0, 30.0], "trailer": False}]}

        real = {"master": real_master, "shots": shots_worker(fake_planner), "assemble": real_assemble,
                "footage": footage_worker(finder, lambda game, plan, sources, log: {"wants": None, "cost": 0.0})}
        self._stages = [replace(s, work=real[s.key]) if s.key in real else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        super(FinalStages, self).setUp()

    def run_job(self, percent=None, folder=True) -> tuple[int, dict]:
        e = self.eng
        quiet(e)
        e.set_folders(finished=str(self.root / "Finished"), **({"own_dir": str(self.root / "index")} if folder else {}))
        if percent != "unset":
            e.set_own_percent("auto" if percent is None else percent)
        jid = seed_voiced_job(e, self.dir, texts=("Hook line here, said slowly.", "Second beat here, with more to say about it all.", "Third beat here, again with words.", "Last beat here."))
        e.set_running(True)
        return jid, self.reviewed(jid)

    def rows(self, jid: int) -> list[dict]:
        with self.eng.cond:
            return self.eng.store.job(jid)["sources"]["sources"]

    def newest(self) -> int:
        with self.eng.cond:
            return max(j["id"] for j in self.eng.store.jobs_full())

    @staticmethod
    def mine(d: dict) -> list[int]:
        return [i for i, s in enumerate(d["shots"]) if str(s.get("source") or "").startswith("Your footage")]

    def test_automatic_puts_some_shots_on_own_footage_and_never_the_first(self):
        jid, d = self.run_job()
        mine = self.mine(d)
        n = len(d["shots"])
        self.assertEqual(len(mine), int(0.4 * n + 0.5), f"four in ten of {n} shots")
        self.assertNotIn(0, mine, "the opening shot keeps the trailer")
        for i in mine:
            s = d["shots"][i]
            self.assertEqual((Path(s["file"]).parent, s["missing"], s["fallback"], s["credit"]), (self.own_dir / "clips", False, None, None))
            self.assertTrue(self.rows(jid)[s["src"]]["own"])
        self.assertTrue(all(d["shots"][i]["file"] == str(self.trailer) for i in range(n) if i not in mine))
        used = own.ledger(self.own_dir)
        self.assertEqual({Path(d["shots"][i]["file"]).name for i in mine}, {name for name, rec in used.items() if rec["jobs"] == [jid]}, "the clips shown are marked as used by this job")
        self.assertIn("Your own footage:", " ".join(h["text"] for h in d["history"]))
        code, st, _ = self.call("GET", "/api/state")
        self.assertEqual((code, st["own"]["percent"], st["own"]["auto_percent"], st["own"]["games"][0]["game"], st["folders"]["own"]), (200, None, 40, "Test Game", str(self.root / "index")))

    def test_none_all_and_no_index(self):
        _, d = self.run_job(percent=0)
        self.assertEqual(self.mine(d), [], "0%: none")
        self.assertEqual(own.ledger(self.own_dir), {}, "and nothing was cut")

    def test_all_of_it(self):
        _, d = self.run_job(percent=100)
        self.assertEqual(self.mine(d), list(range(len(d["shots"]))))

    def test_without_an_index_folder_nothing_changes(self):
        _, d = self.run_job(percent="unset", folder=False)
        self.assertEqual(self.mine(d), [])

    def test_own_footage_alone_makes_the_short_when_nothing_else_is_found(self):
        self.found = False
        _, d = self.run_job(percent=25)
        self.assertEqual(self.mine(d), list(range(len(d["shots"]))), "no trailer was found, so every shot shows own footage")

    def test_a_short_nothing_is_found_for_shows_own_footage_of_another_game(self):
        # Job 62, 2026-12-08: a Short about a company found nothing official and stopped. It is filled with gameplay.
        shutil.rmtree(self.own_dir)
        other = index(self.root / "index", self.rec, game="Zzyzx Racer", name="Zzyzx Racer Folder")
        self.found = False
        _, d = self.run_job(percent=25)
        self.assertEqual(self.mine(d), list(range(len(d["shots"]))), "every shot shows own footage")
        self.assertTrue(all(Path(s["file"]).parent == other / "clips" and not s["missing"] for s in d["shots"]))
        self.assertIn("No official footage was found for this Short, so it shows your own footage of Zzyzx Racer instead", " ".join(h["text"] for h in d["history"]))

    def test_the_editor_swaps_a_shot_for_an_unused_stretch_and_offers_the_saved_ones(self):
        jid, d = self.run_job(percent=0)
        code, opts, _ = self.call("GET", f"/api/jobs/{jid}/shots/1/options")
        self.assertEqual((code, opts["own"]["game"]), (200, "Test Game"))
        self.assertGreater(opts["own"]["left"], 0)
        self.assertFalse(any(o.get("own") for o in opts["options"]), "nothing is saved yet")
        code, d1, _ = self.call("POST", f"/api/jobs/{jid}/shots/1/own", {})
        self.assertEqual(code, 200, d1)
        s = d1["shots"][1]
        self.assertTrue(s["source"].startswith("Your footage · Test Game") and Path(s["file"]).is_file() and self.rows(jid)[s["src"]]["own"])
        self.assertIn(1, d1["moved"], "the video still shows the old footage there")
        code, d2, _ = self.call("POST", f"/api/jobs/{jid}/shots/1/own", {})
        self.assertEqual(code, 200, d2)
        self.assertNotEqual(d2["shots"][1]["file"], s["file"], "asked again, it is another stretch")
        used = own.ledger(self.own_dir)
        self.assertEqual(sorted(len(r["jobs"]) for r in used.values()), [1, 1])
        # a second shot is offered the clip the first one left behind
        code, opts, _ = self.call("GET", f"/api/jobs/{jid}/shots/2/options")
        mine = [o for o in opts["options"] if o.get("own")]
        self.assertEqual(len(mine), 1, "the saved clip no shot shows now; the one shot 2 would share with shot 1 is not offered twice")
        code, d3, _ = self.call("POST", f"/api/jobs/{jid}/shots/2", {"src": mine[0]["src"], "at": mine[0]["at"]})
        self.assertEqual((code, d3["shots"][2]["file"]), (200, s["file"]))
        # a job with no index for its game says so
        with self.eng.cond:
            self.eng.own_dir = self.root / "nowhere"
        code, body, _ = self.call("POST", f"/api/jobs/{jid}/shots/0/own", {})
        self.assertEqual(code, 409)
        self.assertIn("indexed", body["error"])

    def test_start_again_takes_notes_and_links_and_the_next_one_keeps_them(self):
        jid, d = self.run_job(percent=0)
        for bad in ("show the menu", {"notes": 5}, {"links": [{"url": "https://example.com/video"}]}, {"links": [{"url": "dQw4w9WgXcQ", "start": 10, "end": 11}]},
                    {"links": [{"url": "dQw4w9WgXcQ"}] * 6}):
            code, _, _ = self.call("POST", f"/api/jobs/{jid}/action", {"action": "restart_edit", "brief": bad})
            self.assertEqual(code, 400, bad)
        code, _, _ = self.call("POST", f"/api/jobs/{jid}/action", {"action": "approve", "brief": {"notes": "x"}})
        self.assertEqual(code, 400, "only a Start again takes it")
        asked = {"notes": "  Shadow is a class of this game.\nShow the death recap. ",
                 "links": [{"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=5s", "note": "the mod's camera", "start": 80, "end": 400}, {"url": "https://youtu.be/aaaaaaaaaaa"}]}
        code, _, _ = self.call("POST", f"/api/jobs/{jid}/action", {"action": "restart_edit", "brief": asked})
        self.assertEqual(code, 200)
        new = self.newest()
        self.assertNotEqual(new, jid)
        d = self.reviewed(new)
        kept = {"notes": "Shadow is a class of this game. Show the death recap.",
                "links": [{"video": "dQw4w9WgXcQ", "note": "the mod's camera", "start": 80.0, "end": 260.0}, {"video": "aaaaaaaaaaa", "note": ""}]}
        self.assertEqual(self.call("GET", f"/api/jobs/{new}/own")[1]["brief"], kept, "cleaned, the stretch held to three minutes")
        self.assertIn("With your notes and 2 links", " ".join(h["text"] for h in d["history"]))
        # said nothing the next time: what was asked still holds
        code, _, _ = self.call("POST", f"/api/jobs/{new}/action", {"action": "restart_edit"})
        self.assertEqual(code, 200)
        last = self.newest()
        self.assertNotEqual(last, new)
        self.reviewed(last)
        self.assertEqual(self.call("GET", f"/api/jobs/{last}/own")[1]["brief"], kept)
        # and cleared on purpose, it is gone
        code, _, _ = self.call("POST", f"/api/jobs/{last}/action", {"action": "restart_edit", "brief": {"notes": "", "links": []}})
        self.assertEqual(code, 200)
        gone = self.newest()
        self.reviewed(gone)
        self.assertEqual(self.call("GET", f"/api/jobs/{gone}/own")[1]["brief"], {"notes": "", "links": []})

    def test_start_again_takes_a_share_and_games_of_its_own(self):
        jid, d = self.run_job(percent=0)
        code, info, _ = self.call("GET", f"/api/jobs/{jid}/own")
        self.assertEqual((code, info), (200, {"percent": 0, "any": True, "brief": {"notes": "", "links": []}, "games": [{"name": "Test Game", "indexed": True, "stretches": 6}]}))
        for bad in ({"percent": 140, "games": None}, {"percent": 50, "games": "Test Game"}, "all"):
            code, _, _ = self.call("POST", f"/api/jobs/{jid}/action", {"action": "restart_edit", "own": bad})
            self.assertEqual(code, 400, bad)
        code, _, _ = self.call("POST", f"/api/jobs/{jid}/action", {"action": "approve", "own": {"percent": 50, "games": None}})
        self.assertEqual(code, 400, "only a Start again takes it")
        code, _, _ = self.call("POST", f"/api/jobs/{jid}/action", {"action": "restart_edit", "own": {"percent": 100, "games": ["Test Game"]}})
        self.assertEqual(code, 200)
        new = self.newest()
        self.assertNotEqual(new, jid)
        d = self.reviewed(new)
        self.assertEqual(self.mine(d), list(range(len(d["shots"]))), "the new job's own choice wins over the setting (0%)")
        self.assertIn("Your own footage: 100%, of Test Game", " ".join(h["text"] for h in d["history"]))
        # and a game left unticked gets none
        code, _, _ = self.call("POST", f"/api/jobs/{new}/action", {"action": "restart_edit", "own": {"percent": 100, "games": []}})
        self.assertEqual(code, 200)
        last = self.newest()
        self.assertNotEqual(last, new)
        self.assertEqual(self.mine(self.reviewed(last)), [])
