"""Where the two halves of the quality round meet: a played clip (the Script side: clips.py) carried through Footage,
framing, Assemble, the check, the plate, the editor and a re-render (the Picture side: framing.py, qc.py, places.py);
and the date limit on researched facts.

Nothing here reaches the network. The clip is a small picture with a tone made on the spot; the model that finds a
subject and the one that judges a shot are stand-ins. The render, the voice track and the listening are real ffmpeg.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from engine import clips, places, qc, research
from engine.openrouter import _citations
from engine.stages import footage_worker, real_assemble, real_master, shots_worker

from .helpers import Gauge, instrumented_stages, jobs_by, quiet, wait_until
from .test_final import FinalStages, clip, fake_planner
from .test_master import HAVE_FFMPEG, seed_voiced_job


def recording(path: Path, seconds: float, size: str = "640x360") -> Path:
    """Someone else's recording: a moving picture with a steady tone under it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency=500:duration={seconds}", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=30:d={seconds}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)], check=True, capture_output=True, stdin=subprocess.DEVNULL)
    return path


CLEAN = lambda body: {"text": json.dumps({"shots": [{"n": k + 1, "problems": []} for k in range(sum(1 for p in body["messages"][0]["content"] if p["type"] == "image_url"))]}), "cost": 0.0}  # noqa: E731


@unittest.skipUnless(HAVE_FFMPEG and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class AClipFromTheScriptToARerender(FinalStages):
    """A job whose middle chunk is a played clip, exactly as the Script and Voice stages leave it (a record in
    `jobs.clips`, a chunk with `clip` and the clip's own sound as its take), run through the real Master, Shot plan,
    Footage, Assemble and check."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clip = clip(Path(self.tmp.name) / "trailer.mp4", 40.0)
        self.finds = []
        self.asked_for = []
        self.looked = []

        def finder(game, need, log):
            self.asked_for.append(round(need, 1))
            return {"cost": 0.0, "sources": [{"file": str(self.clip), "label": "Test Trailer · Test Channel", "credit": None, "seconds": 40.0, "cuts": [10.0, 20.0, 30.0], "trailer": False}]}

        def looker(logged, frames):
            self.looked.append(logged)
            return {"cost": 0.0, "frames": [{"framing": "subject", "boxes": [(0.7, 0.8)]}] * len(frames)}

        real = {"master": real_master, "shots": shots_worker(fake_planner), "assemble": real_assemble,
                "footage": footage_worker(finder, lambda game, plan, sources, log: {"wants": None, "cost": 0.0}, looker=looker, snapper=lambda p, at, crop: b"j")}
        self._stages = [replace(s, work=real[s.key]) if s.key in real else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        super(FinalStages, self).setUp()

    def clip_job(self, origin: str, size: str = "640x360") -> int:
        e = self.eng
        quiet(e)
        e.set_folders(finished=str(Path(self.tmp.name) / "Finished"))
        self.played = recording(Path(self.tmp.name) / f"played_{origin}.mp4", 9.0, size)
        jid = seed_voiced_job(e, self.dir, texts=("Hook line here.", "[clip 1] the studio's CEO: “We are late.”", "Last beat here."))
        with e.cond:
            e.store.update_job(jid, clips=[{"n": 1, "start": 3.0, "end": 7.0, "who": "the studio's CEO", "said": "We are late.", "from": origin, "file": str(self.played), "at": 2.0, "seconds": 4.0,
                                            "found_url": None, "credit": "Clip from Some Outlet" if origin == "original" else None, "channel": "Some Outlet", "captions": True, "used": True}])
            e.store.update_chunk(jid, 1, clip=1)
        e.clip_take(jid, 1)   # what the Voice stage does for a clip chunk: the clip's own sound, cut from its file
        return jid

    def check_with(self, **more):
        frames = lambda video, at, fps, work: [{"jpeg": b"j", "dark": False, "level": 90.0}] * len(at)
        self.eng.qc_tools = qc.Tools(ask=CLEAN, grab=frames, preview=lambda shot, shares, work: [{"jpeg": b"j", "dark": False, "level": 90.0}] * len(shares),
                                     join=lambda frames, work: [b"p"] * len(frames), looker=lambda logged, f: {"cost": 0.0, "frames": [{"framing": "subject", "boxes": []}] * len(f)},
                                     snapper=lambda p, at, crop: b"j", **more)   # `loud` is left real: the finished file is listened to

    def to_review(self, jid: int) -> dict:
        self.eng.set_running(True)
        return self.reviewed(jid)

    def test_a_clip_from_the_source_short_keeps_its_picture_and_sound_all_the_way(self):
        jid = self.clip_job("source_short")
        self.check_with()
        d = self.to_review(jid)
        mine = [i for i, s in enumerate(d["shots"]) if s.get("clip")]
        rest = [i for i, s in enumerate(d["shots"]) if not s.get("clip")]
        span = d["master"]["chunks"][1]
        self.assertTrue(mine and rest)
        self.assertEqual({d["shots"][i]["chunk"] for i in mine}, {1}, "exactly the shots over the clip chunk")
        for i in mine:
            s = d["shots"][i]
            self.assertEqual((s["file"], s["clip_from"], s["missing"]), (str(self.played), "source_short", False), "Footage left it on the clip")
            self.assertAlmostEqual(s["at"], 2.0 + s["start"] - span["start"], places=2, msg="the picture stays with its sound")
            self.assertEqual((s["framing"], s["focus_x"]), ("subject", 0.75), "framed like any other shot")
            self.assertIsInstance(s["src"], int, "it has a row of its own in the table of sources")
        self.assertTrue(all(d["shots"][i]["file"] == str(self.clip) for i in rest), "and the others got the trailer")
        self.assertIn("a recording played inside a gaming news video", " ".join(self.looked), "the model is not told a clip is the game")
        need = round(sum(d["shots"][i]["end"] - d["shots"][i]["start"] for i in rest), 1)
        self.assertEqual(self.asked_for, [need], "footage was only looked for to cover the narrated shots")
        # the check: the fields the Script side really writes are read, and the finished file is listened to
        self.assertEqual([(it["shot"], it["kind"]) for it in d["qc"]["issues"]], [(mine[0], "manual_clip")],
                         "its sound is there (no clip_silent), and it is listed for replacing by hand: once, on its first shot")
        level = qc.loud(Path(self.dir) / "video" / f"job{jid}" / "short.mp4", d["shots"][mine[0]]["start"] + 0.1, d["shots"][mine[-1]]["end"] - 0.1)
        self.assertGreater(level, -40.0, "the clip's own sound is in the finished video across its stretch")
        job = jobs_by(self.eng)[jid]
        self.assertEqual((job["manual"], job["qc"]), ({"clips": 1}, {"ok": False, "issues": 1, "error": False}), "one clip to find, one shot to look at")
        self.assertTrue(d["plate"], "the editor's plate was made")
        # the editor: slid, never moved
        i = mine[0]
        code, opts, _ = self.call("GET", f"/api/jobs/{jid}/shots/{i}/options")
        self.assertEqual((code, opts["clip"], opts["options"], opts["slide"]), (200, True, [], [0.1875, 0.8125]))
        code, body, _ = self.call("POST", f"/api/jobs/{jid}/shots/{i}", {"src": 0, "at": 12.0})
        self.assertEqual((code, body["error"]), (400, places.CLIP_STAYS))
        other = self.call("GET", f"/api/jobs/{jid}/shots/{rest[0]}/options")[1]
        self.assertTrue(other["options"] and all(o["src"] == 0 for o in other["options"]), "the clip's file is never offered to another shot")
        self.assertEqual(self.call("POST", f"/api/jobs/{jid}/shots/{rest[0]}", {"src": d["shots"][i]["src"], "at": 1.0})[0], 400)
        code, body, _ = self.call("POST", f"/api/jobs/{jid}/shots/{i}", {"focus_x": 0.3})
        self.assertEqual((code, body["shots"][i]["focus_x"], body["shots"][i]["file"], body["shots"][i]["at"]), (200, 0.3, str(self.played), d["shots"][i]["at"]))
        # a re-render: still the clip, still its sound, checked again
        self.assertEqual(self.call("POST", f"/api/jobs/{jid}/action", {"action": "rerender"})[0], 200)
        wait_until(lambda: jid not in self.eng._rerendering, timeout=120, msg="rendered again")
        again = self.eng.job_detail(jid)
        self.assertEqual((again["job"]["stage"], again["job"]["status"], again["job"]["note"]), (8, "waiting", ""))
        self.assertEqual([(s["file"], s["at"], s.get("clip")) for s in again["shots"]], [(s["file"], s["at"], s.get("clip")) for s in d["shots"]])
        self.assertEqual(again["shots"][i]["focus_x"], 0.3)
        self.assertNotEqual(again["video"]["stamp"], d["video"]["stamp"])
        self.assertEqual([(it["shot"], it["kind"]) for it in again["qc"]["issues"]], [(mine[0], "manual_clip")])
        self.assertGreater(qc.loud(Path(self.dir) / "video" / f"job{jid}" / "short.mp4", again["shots"][i]["start"] + 0.1, again["shots"][mine[-1]]["end"] - 0.1), -40.0)

    def test_a_verified_original_needs_nothing_by_hand_and_an_upright_clip_has_nothing_to_slide(self):
        jid = self.clip_job("original", "360x640")
        self.check_with()
        d = self.to_review(jid)
        mine = [i for i, s in enumerate(d["shots"]) if s.get("clip")]
        self.assertEqual({d["shots"][i]["clip_from"] for i in mine}, {"original"})
        self.assertEqual((d["qc"]["ok"], d["qc"]["issues"]), (True, []), "its sound is there and nothing needs replacing")
        self.assertEqual((jobs_by(self.eng)[jid]["manual"], jobs_by(self.eng)[jid]["qc"]["issues"]), (None, 0))
        self.assertTrue(all(d["shots"][i].get("focus_x") is None for i in mine), "an upright clip shows whole across")
        opts = self.call("GET", f"/api/jobs/{jid}/shots/{mine[0]}/options")[1]
        self.assertEqual((opts["clip"], opts["slide"]), (True, [0.5, 0.5]))

    def test_a_silent_stretch_where_a_clip_should_play_is_reported(self):
        jid = self.clip_job("original")
        self.check_with(loud=lambda video, a, b: -90.0)
        d = self.to_review(jid)
        self.assertEqual({it["kind"] for it in d["qc"]["issues"]}, {"clip_silent"})


class WhatTheCheckReadsIsWhatTheScriptSideWrites(unittest.TestCase):
    def test_marked_shots_carry_the_fields_the_check_looks_for(self):
        grid = [{"chunk": 0, "start": 0.0, "end": 3.0, "what": "a"}, {"chunk": 1, "start": 3.0, "end": 5.0, "what": "b"}, {"chunk": 1, "start": 5.0, "end": 7.0, "what": "c"}, {"chunk": 2, "start": 7.0, "end": 9.0, "what": "d"}]
        rec = {"n": 1, "who": "a developer", "from": "source_short", "file": "X:/short.mp4", "at": 10.0, "seconds": 4.0, "credit": None}
        marked = clips.mark_shots(grid, {1: {"start": 3.0, "end": 7.0}}, {1: rec})
        self.assertEqual([(s.get("clip"), s.get("clip_from"), s.get("at")) for s in marked], [(None, None, None), (True, "source_short", 10.0), (True, "source_short", 12.0), (None, None, None)])
        heard = []

        def listen(video, a, b):
            heard.append((a, b))
            return -90.0 if a < 5 else -20.0

        found = qc.sound_issues(marked, Path("v.mp4"), listen)
        self.assertEqual([(it["shot"], it["kind"]) for it in found], [(1, "clip_silent"), (1, "manual_clip")], "silence is said per shot, the replacing once per clip")
        self.assertEqual(heard, [(3.1, 4.9), (5.1, 6.9)], "only the clip's shots are listened to")
        original = clips.mark_shots(grid, {1: {"start": 3.0, "end": 7.0}}, {1: dict(rec, **{"from": "original"})})
        self.assertEqual(qc.sound_issues(original, Path("v.mp4"), lambda *a: -20.0), [])
        self.assertEqual(qc.settle(marked[1], [{"kind": "talking_head", "text": "x"}], [{"dark": False, "level": 90.0}]), [], "on a clip the person talking IS the sound")

    def test_a_clip_row_is_in_the_table_for_its_own_shot_only(self):
        shots = [{"subject": "Test Game", "file": "T:/trailer.mp4", "at": 1.0, "start": 0.0, "end": 2.0},
                 {"subject": "Test Game", "file": "X:/clip.mp4", "at": 10.0, "start": 2.0, "end": 4.0, "clip": True, "clip_from": "original", "source": "Clip · a developer · from Some Outlet", "credit": "c"}]
        base = {"sources": [{"file": "T:/trailer.mp4", "label": "Trailer", "credit": None, "seconds": 40.0, "cuts": [], "dark": [], "trailer": False, "crop": None, "subject": "Test Game"}], "wants": [[], []]}
        tab = places.with_clip_rows(base, shots)
        self.assertEqual([(r["file"], bool(r.get("clip"))) for r in tab["sources"]], [("T:/trailer.mp4", False), ("X:/clip.mp4", True)])
        self.assertEqual(len(base["sources"]), 1, "the table given is not changed")
        self.assertEqual(places.with_clip_rows(tab, shots), tab, "safe to run again")
        placed = places.with_src(shots, tab)
        self.assertEqual([s["src"] for s in placed], [0, 1])
        self.assertEqual((places._mine(placed[0], tab), places._mine(placed[1], tab)), ([0], [0]), "never offered as footage, not even to itself")
        with self.assertRaises(places.MoveError) as no:
            places.move(placed, 1, tab, 0, 5.0, Path("."))
        self.assertEqual(str(no.exception), places.CLIP_STAYS)
        self.assertEqual(qc.candidates(placed, 1, {"text_card", "talking_head"}, tab, Path("."), None), [], "the check never swaps a clip's footage either")


class TheDateLimitOnResearch(unittest.TestCase):
    PAGE = "The studio said it sold 12 million copies in the first week after launch, a record for the series."
    FACT = "The studio said it sold 12 million copies in the first week."

    def tie(self, cites, uploaded="2026-11-20T15:00:00Z"):
        facts = [{"text": self.FACT + (" " * k), "source_url": c["url"], "source_title": ""} for k, c in enumerate(cites)]
        return research.tie(facts, [dict(c, title="T", content=self.PAGE) for c in cites], uploaded)

    def test_a_page_dated_after_the_upload_is_dropped_and_an_undated_one_is_kept_and_marked(self):
        kept, dropped = self.tie([{"url": "https://a.example/news/late", "published": "2026-11-25T08:00:00.000Z"},
                                  {"url": "https://b.example/news/early", "published": "2026-11-19"},
                                  {"url": "https://c.example/news/same-day", "published": "2026-11-20"},
                                  {"url": "https://d.example/news/undated", "published": ""},
                                  {"url": "https://e.example/2026/12/01/in-its-address"},
                                  {"url": "https://f.example/2026-11-02-older-in-its-address"}])
        self.assertEqual([(k["source_url"].split("/")[2], k["source_date"]) for k in kept],
                         [("b.example", "2026-11-19"), ("c.example", "2026-11-20"), ("d.example", None), ("f.example", "2026-11-02")])
        self.assertEqual([d["why"] for d in dropped], ["its page is dated 2026-11-25, after the Short was uploaded (2026-11-20)",
                                                      "its page is dated 2026-12-01, after the Short was uploaded (2026-11-20)"])

    def test_without_an_upload_date_nothing_is_dropped_for_its_date(self):
        kept, dropped = self.tie([{"url": "https://a.example/x", "published": "2026-11-25"}], uploaded="")
        self.assertEqual(([k["source_date"] for k in kept], dropped), (["2026-11-25"], []))

    def test_dates_are_read_carefully(self):
        self.assertEqual(research.page_date({"url": "https://x.example/a", "published": "2026-13-40"}), "", "not a day")
        self.assertEqual(research.page_date({"url": "https://x.example/2026/11/3/a"}), "", "only a full date in the address counts")
        self.assertEqual(research.page_date({"url": "https://x.example/game-2077/11/30/"}), "")
        self.assertEqual(research.page_date({"url": "https://www.reuters.example/business/studio-delays-game-2026-11-06/"}), "2026-11-06", "a date closing the page's name")
        self.assertEqual(research.page_date({"url": "https://x.example/news/articles/cx2nr219xk0o"}), "")
        self.assertEqual(research.page_date({"url": "https://x.example/2026/11/30"}), "2026-11-30")
        self.assertEqual(research.page_date({"url": "https://x.example/2020/01/01/a", "published": "2026-11-30"}), "2026-11-30", "the search's own date comes first")

    def test_the_search_results_date_is_read_from_the_reply_and_run_enforces_it(self):
        note = lambda url, **more: {"type": "url_citation", "url_citation": dict(url=url, title="T", content=self.PAGE, **more)}  # noqa: E731
        message = {"annotations": [note("https://a.example/late", published_date="2026-11-25T00:00:00.000Z"), note("https://b.example/undated")]}
        self.assertEqual([c["published"] for c in _citations(message)], ["2026-11-25T00:00:00.000Z", ""])
        reply = {"text": json.dumps({"facts": [{"text": self.FACT, "source_url": "https://a.example/late"}, {"text": self.FACT + " ", "source_url": "https://b.example/undated"}]}),
                 "cost": 0.01, "citations": _citations(message)}
        got = research.run("A title", "2026-11-20T10:00:00Z", "said", "m", chat=lambda body: reply)
        self.assertEqual([(f["source_url"], f["source_date"]) for f in got["facts"]], [("https://b.example/undated", None)])
        self.assertIn("after the Short was uploaded", got["dropped"][0]["why"])


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class TheCheckReadsAsManyFramesAsItAsksFor(unittest.TestCase):
    def test_a_hundred_and_twenty_frames_are_read_in_one_run(self):
        self.assertEqual(qc._any_of([1, 2, 3], group=2), "(eq(n,1)+eq(n,2))+(eq(n,3))")
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=108x192:r=30:d=8.2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(d / "plate.mp4")],
                           check=True, stdin=subprocess.DEVNULL)
            for count in (117, qc.MAX_FRAMES):   # 39 shots at three frames each is what a real Short stopped the check with
                got = qc.grab(d / "plate.mp4", [(2 * k + 1) / 30 for k in range(count)], 30, d / "work")
                self.assertEqual(len(got), count)
            self.assertNotEqual(got[0]["jpeg"], got[-1]["jpeg"])


class EveryModelHasItsRowInSettings(unittest.TestCase):
    def test_each_thinking_stage_has_one_recommended_choice_and_a_row_on_the_settings_screen(self):
        from engine import scheduler
        for key, default in scheduler.DEFAULT_MODELS.items():
            self.assertEqual([i for i, _name, _note in scheduler.MODEL_CHOICES[key]].count(default), 1, key)
        self.assertEqual(set(scheduler.MODEL_CHOICES), set(scheduler.DEFAULT_MODELS))
        screen = (Path(__file__).resolve().parents[2] / "src" / "renderer" / "src" / "Settings.tsx").read_text(encoding="utf-8")
        table = screen[screen.index("const MODEL_STAGES"):screen.index("function Folder")]
        rows = re.findall(r"\['(\w+)', '", table)
        self.assertEqual(sorted(rows), sorted(scheduler.DEFAULT_MODELS), "one row per model setting, no more and no fewer")


if __name__ == "__main__":
    unittest.main()
