"""Closing an approved Short once it is posted, bringing it back, and the dated folder an approved Short is saved in."""
from __future__ import annotations

import time
from pathlib import Path

from engine.errors import ApiError

from .helpers import EngineCase, quiet


class Approved(EngineCase):
    def start(self, data=None):
        e = self.engine(data=data)
        quiet(e)
        self.finished = Path(self.dir) / "Finished"
        e.set_folders(finished=str(self.finished))
        return e

    def rendered(self, e, title="A Short", stamp=0) -> int:
        jid = e.create_job(title=title, channel="x", multiple=2.0, stage=8, status="waiting", progress=100)
        video = Path(self.dir) / "video" / f"job{jid}" / "short.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"v" * 500)
        with e.cond:
            e.store.update_job(jid, video={"file": f"video/job{jid}/short.mp4", "seconds": 1.0, "encoder": "x264", "saved": "", "stamp": stamp})
        return jid

    def approved(self, e, title="A Short") -> int:
        jid = self.rendered(e, title)
        e.job_action(jid, "approve")
        return jid

    def ids(self, e):
        return [j["id"] for j in e.state()["jobs"]]


class Closing(Approved):
    def test_a_closed_short_leaves_the_board_and_undo_brings_back_the_most_recent_first(self):
        e = self.start()
        a, b, c = (self.approved(e, t) for t in ("One", "Two", "Three"))
        e.job_action(a, "close")
        time.sleep(0.01)
        e.job_action(c, "close")
        st = e.state()
        self.assertEqual(([j["id"] for j in st["jobs"]], st["closed"]), ([b], [{"id": c, "title": "Three"}, {"id": a, "title": "One"}]))
        self.assertEqual(st["today"]["finished"], 3, "a closed Short was still finished today")
        e.job_action(st["closed"][0]["id"], "reopen")
        st = e.state()
        self.assertEqual(([j["id"] for j in st["jobs"]], st["closed"]), ([b, c], [{"id": a, "title": "One"}]))
        e.job_action(a, "reopen")
        st = e.state()
        self.assertEqual((self.ids(e), st["closed"]), ([a, b, c], []))
        self.assertEqual(e.job_detail(a)["job"]["status"], "done")

    def test_only_an_approved_short_closes_and_only_a_closed_one_comes_back(self):
        e = self.start()
        waiting, done = self.rendered(e), self.approved(e)
        for jid, action, why in ((waiting, "close", "Only an approved Short can be closed."), (done, "reopen", "This Short is not closed.")):
            with self.assertRaises(ApiError) as cm:
                e.job_action(jid, action)
            self.assertEqual((cm.exception.status, cm.exception.message), (409, why))
        e.job_action(done, "close")
        with self.assertRaises(ApiError) as cm:
            e.job_action(done, "close")
        self.assertEqual(cm.exception.message, "This Short is already closed.")

    def test_the_next_start_removes_closed_shorts_for_good_and_keeps_the_saved_video(self):
        e = self.start()
        kept, gone = self.approved(e, "Kept"), self.approved(e, "Gone")
        saved = Path(e.job_detail(gone)["video"]["saved"])
        work = Path(self.dir) / "video" / f"job{gone}"
        e.job_action(gone, "close")
        self.assertTrue(work.is_dir(), "nothing is deleted while Undo can still bring it back")
        e.stop()
        e2 = self.start()
        st = e2.state()
        self.assertEqual(([j["id"] for j in st["jobs"]], st["closed"]), ([kept], []))
        self.assertFalse(e2.store.job_exists(gone))
        self.assertFalse(work.exists())
        self.assertTrue(saved.is_file(), "the copy in the finished folder stays")


class DatedFolder(Approved):
    def test_an_approved_short_is_saved_under_the_day_it_was_rendered(self):
        e = self.start()
        e.today_fn = lambda: "2099-01-02"
        stamp = int(time.mktime((2026, 12, 7, 23, 30, 0, 0, 0, -1)) * 1000)
        old, new = self.rendered(e, "Old one"), self.rendered(e, "Dated", stamp)
        for jid in (old, new):
            e.job_action(jid, "approve")
        a, b = (Path(e.job_detail(j)["video"]["saved"]) for j in (old, new))
        self.assertEqual((a.parent.parent, a.parent.name, a.name), (self.finished, "01.02.99", "Old one.mp4"), "no render time: today")
        self.assertEqual((b.parent.parent, b.parent.name, b.name), (self.finished, "12.07.26", "Dated.mp4"))
        self.assertTrue(a.is_file() and b.is_file())

    def test_a_second_short_of_the_same_title_on_a_day_never_writes_over_the_first(self):
        e = self.start()
        first, second, third = (self.approved(e, "Same: title?") for _ in range(3))
        names = [Path(e.job_detail(j)["video"]["saved"]).name for j in (first, second, third)]
        self.assertEqual(names, ["Same title.mp4", "Same title (2).mp4", "Same title (3).mp4"])
        self.assertEqual(sorted(p.name for p in self.finished.rglob("*.mp4")), sorted(names))
