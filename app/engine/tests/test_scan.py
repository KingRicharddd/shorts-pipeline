"""The real scan: reading a Shorts feed, scoring, turning over-performers into candidates, and the daily tidy-up.

Nothing here touches the network. Feed reading is tested on a saved piece of feed; the engine is given a fake scanner.
"""
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from engine import scan
from engine.scan import ChannelCheck, ScanError, Short
from engine.store import Store

from .helpers import EngineCase, wait_until

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
RECENT = "2026-11-29T10:00:00+00:00"
OLD = "2026-11-01T10:00:00+00:00"

FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/" xmlns="http://www.w3.org/2005/Atom">
 <title>Short videos</title>
 <author><name>Some Channel</name></author>
 <entry>
  <yt:videoId>4DsgP0b90ug</yt:videoId>
  <title>Time to replay   it again</title>
  <published>2026-11-30T18:41:06+00:00</published>
  <media:group><media:community><media:statistics views="78743"/></media:community></media:group>
 </entry>
 <entry>
  <yt:videoId>0RLXnj7HwrU</yt:videoId>
  <title>No view count on this one</title>
  <published>2026-11-28T20:47:28+00:00</published>
  <media:group><media:community></media:community></media:group>
 </entry>
 <entry>
  <yt:videoId>abcDEF12345</yt:videoId>
  <title></title>
  <published>2026-11-27T20:47:28+00:00</published>
  <media:group><media:community><media:statistics views="12"/></media:community></media:group>
 </entry>
</feed>"""


def shorts(views: list[int], tag: str = "a", published: str = RECENT) -> list[Short]:
    return [Short(f"{tag}{i:02d}", f"Short {tag}{i}", v, published) for i, v in enumerate(views)]


class FeedReading(unittest.TestCase):
    def test_feed_address_swaps_the_channel_prefix(self):
        self.assertEqual(scan.feed_url("UCe4_UPAmhz2sqorGbF8oZHA"), "https://www.youtube.com/feeds/videos.xml?playlist_id=UUSHe4_UPAmhz2sqorGbF8oZHA")
        for bad in ("", "e4_UPAmhz2sqorGbF8oZHA", "UCshort", "UCe4_UPAmhz2sqorGbF8oZHA&x=1"):
            with self.assertRaises(ScanError):
                scan.feed_url(bad)

    def test_parse_keeps_good_entries_and_drops_ones_without_views(self):
        name, found = scan.parse_feed(FEED)
        self.assertEqual(name, "Some Channel")
        self.assertEqual([(s.video_id, s.title, s.views) for s in found],
                         [("4DsgP0b90ug", "Time to replay it again", 78743), ("abcDEF12345", "(untitled Short)", 12)])
        self.assertEqual(found[0].url, "https://www.youtube.com/shorts/4DsgP0b90ug")
        with self.assertRaises(ScanError):
            scan.parse_feed(b"<html>not a feed")

    def test_score_uses_the_median_and_flags_only_recent_over_performers(self):
        feed = shorts([100] * 6 + [250, 900]) + [Short("old", "Old hit", 5000, OLD)]
        scored = {s.video_id: (m, f) for s, m, f in scan.score(feed, NOW)}
        self.assertEqual(scored["a00"], (1.0, False))
        self.assertEqual(scored["a06"], (2.5, True))
        self.assertEqual(scored["a07"], (9.0, True))
        self.assertEqual(scored["old"], (50.0, False), "a big Short from a month ago is not news")

    def test_too_few_shorts_or_no_views_means_no_score(self):
        self.assertEqual(scan.score(shorts([10, 10, 10, 5000]), NOW), [])
        self.assertEqual(scan.score(shorts([0, 0, 0, 0, 0, 900]), NOW), [])


class ScanCase(EngineCase):
    def start(self, scanner, only=("@Moxsy",), **kw):
        e = self.engine(start=False, scanner=scanner, **kw)
        e.now_fn = lambda: NOW
        for c in e.state()["channels"]:
            if only is not None and c["handle"] not in only:
                e.set_channel_enabled(c["id"], False)
        e.start()
        return e

    @staticmethod
    def candidates(e):
        return [j for j in e.state()["jobs"] if j["status"] == "candidate"]


class ScanIntoCandidates(ScanCase):
    def test_over_performers_from_script_channels_become_candidates_and_footage_channels_never_do(self):
        calls = []

        def scanner(ch):
            calls.append(ch["handle"])
            return ChannelCheck(ch["channel_id"], None, shorts([100] * 6 + [250, 900], tag=ch["handle"][1:4]))

        e = self.start(scanner, only=("@Moxsy", "@IGN"))
        e.set_running(True)
        wait_until(lambda: len(calls) >= 2, msg="both channels checked")
        wait_until(lambda: len(self.candidates(e)) == 2, msg="two candidates")
        self.assertEqual(set(calls), {"@Moxsy", "@IGN"}, "footage channels are checked too")
        cands = self.candidates(e)
        self.assertEqual({c["channel"] for c in cands}, {"Moxsy"})
        self.assertEqual(sorted(c["multiple"] for c in cands), [2.5, 9.0])
        self.assertEqual({(c["stage"], c["progress"]) for c in cands}, {(0, 0)})
        strong = next(c for c in cands if c["multiple"] == 9.0)
        self.assertEqual(strong["url"], "https://www.youtube.com/shorts/Mox07")
        self.assertEqual(e.job_detail(strong["id"])["job"]["url"], strong["url"])
        lines = [h["text"] for h in e.job_detail(strong["id"])["history"]]
        self.assertEqual(lines, ["Found by the scan: 900 views, 9.0x this channel's usual (strong)", "https://www.youtube.com/shorts/Mox07"])

    def test_a_short_is_never_offered_twice(self):
        calls = []

        def scanner(ch):
            calls.append(1)
            return ChannelCheck(ch["channel_id"], None, shorts([100] * 6 + [250, 900]))

        e = self.start(scanner)
        e.scan_now()
        wait_until(lambda: len(self.candidates(e)) == 2, msg="two candidates")
        a, b = self.candidates(e)
        e.job_action(a["id"], "skip")
        e.job_action(b["id"], "pick")
        n = len(calls)
        e.scan_now()
        wait_until(lambda: len(calls) > n, msg="another sweep")
        time.sleep(0.1)
        self.assertEqual(self.candidates(e), [], "neither the skipped nor the picked Short comes back")
        self.assertEqual(len(e.state()["jobs"]), 1)

    def test_a_waiting_candidate_keeps_its_numbers_fresh(self):
        views = [250]

        def scanner(ch):
            return ChannelCheck(ch["channel_id"], None, shorts([100] * 6 + [views[0]]))

        e = self.start(scanner)
        e.scan_now()
        wait_until(lambda: [c["multiple"] for c in self.candidates(e)] == [2.5], msg="first find")
        views[0] = 400
        e.scan_now()
        wait_until(lambda: [c["multiple"] for c in self.candidates(e)] == [4.0], msg="multiple refreshed")
        self.assertEqual(len(e.state()["jobs"]), 1)

    def test_old_shorts_and_thin_feeds_produce_nothing(self):
        feeds = {"@Moxsy": shorts([100] * 6 + [900], published=OLD), "@JorRaptor": shorts([10, 10, 900], tag="j")}
        calls = []

        def scanner(ch):
            calls.append(ch["handle"])
            return ChannelCheck(ch["channel_id"], None, feeds[ch["handle"]])

        e = self.start(scanner, only=tuple(feeds))
        e.scan_now()
        wait_until(lambda: len(calls) >= 2, msg="both checked")
        time.sleep(0.1)
        self.assertEqual(e.state()["jobs"], [])

    def test_an_added_channel_learns_its_id_and_name_on_its_first_check(self):
        e = self.start(lambda ch: ChannelCheck("UC" + "a" * 22, "Brand New", []), only=())
        e.add_channel("@BrandNew", "script")
        e.scan_now()
        wait_until(lambda: e.state()["channels"][-1]["channel_id"], msg="channel id learned")
        c = e.state()["channels"][-1]
        self.assertEqual((c["handle"], c["name"], c["channel_id"]), ("@BrandNew", "Brand New", "UC" + "a" * 22))
        self.assertEqual(e.state()["channels"][0]["name"], "Luke Stephens", "a named channel keeps its name")


class ScanHealth(ScanCase):
    def test_a_failed_check_raises_an_alert_that_clears_when_the_channel_answers_again(self):
        fail = [True]

        def scanner(ch):
            if fail[0]:
                raise ScanError("Could not reach YouTube.")
            return ChannelCheck(ch["channel_id"], None, [])

        e = self.start(scanner)
        e.scan_now()
        wait_until(lambda: e.state()["alerts"], msg="an alert")
        self.assertEqual(e.state()["alerts"], [{"kind": "engine", "text": "Could not check Moxsy. Could not reach YouTube.", "job_id": None}])
        fail[0] = False
        e.scan_now()
        wait_until(lambda: not e.state()["alerts"], msg="alert cleared")

    def test_a_crashing_scanner_is_reported_in_plain_words_and_the_sweep_carries_on(self):
        calls = []

        def scanner(ch):
            calls.append(ch["handle"])
            if ch["handle"] == "@Moxsy":
                raise RuntimeError("boom")
            return ChannelCheck(ch["channel_id"], None, [])

        e = self.start(scanner, only=("@Moxsy", "@IGN"))
        with self.assertLogs("engine", level="ERROR"):
            e.scan_now()
            wait_until(lambda: "@IGN" in calls, msg="the next channel still gets checked")
        self.assertIn("stopped unexpectedly", e.state()["alerts"][0]["text"])
        self.assertNotIn("boom", e.state()["alerts"][0]["text"])

    def test_checking_shows_on_the_channel_and_stop_hides_it(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def scanner(ch):
            gate.wait(5)
            return ChannelCheck(ch["channel_id"], None, [])

        e = self.start(scanner, only=None)
        self.assertFalse(any(c["scanning"] for c in e.state()["channels"]))
        e.scan_now()
        self.assertFalse(e.state()["running"])
        wait_until(lambda: [c for c in e.state()["channels"] if c["scanning"]], msg="a channel being checked")
        self.assertEqual([c["handle"] for c in e.state()["channels"] if c["scanning"]], ["@LukeStephensTV"])
        e.set_running(False)
        self.assertFalse(any(c["scanning"] for c in e.state()["channels"]))

    def test_the_scan_rests_between_sweeps_until_scan_now(self):
        calls = []

        def scanner(ch):
            calls.append(ch["handle"])
            return ChannelCheck(ch["channel_id"], None, [])

        e = self.start(scanner, only=("@Moxsy", "@IGN"), scan_interval=3600.0 * 300)  # an hour even at test speed
        e.set_running(True)
        wait_until(lambda: len(calls) == 2, msg="first sweep")
        time.sleep(0.3)
        self.assertEqual(len(calls), 2, "no second sweep while resting")
        e.scan_now()
        wait_until(lambda: len(calls) == 4, msg="scan now sweeps again")

    def test_scan_now_is_one_sweep_and_never_the_start_switch(self):
        calls = []

        def scanner(ch):
            calls.append(ch["handle"])
            return ChannelCheck(ch["channel_id"], None, shorts([100] * 6 + [900], tag=ch["handle"][1:4]))

        e = self.start(scanner, only=("@Moxsy", "@IGN"), scan_interval=0.3)  # a millisecond of rest at test speed
        queued = e.create_job(title="Queued", channel="x", multiple=3.0, stage=1, status="queued")
        e.scan_now()
        wait_until(lambda: len(calls) == 2, msg="one sweep of both channels")
        wait_until(lambda: len(self.candidates(e)) == 1, msg="what the sweep found")
        time.sleep(0.4)
        st = e.state()
        self.assertFalse(st["running"], "one click on Scan now must not turn the app on")
        self.assertEqual({j["id"]: j["status"] for j in st["jobs"]}[queued], "queued", "so no queued job starts, and nothing is spent")
        self.assertEqual(calls, ["@Moxsy", "@IGN"], "one sweep, not a scan that keeps going")
        self.assertFalse(any(c["scanning"] for c in st["channels"]))
        e.scan_now()
        wait_until(lambda: len(calls) == 4, msg="the next click sweeps again")
        e.set_running(True)
        wait_until(lambda: e.state()["jobs"] and {j["id"]: j["status"] for j in e.state()["jobs"]}[queued] != "queued", msg="Start is what starts jobs")

    def test_scan_now_during_a_sweep_lets_it_carry_on(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        calls = []

        def scanner(ch):
            calls.append(ch["handle"])
            gate.wait(5)
            return ChannelCheck(ch["channel_id"], None, [])

        e = self.start(scanner, only=("@Moxsy", "@IGN"), scan_interval=3600.0 * 300)
        e.scan_now()
        wait_until(lambda: len(calls) == 1, msg="the first channel being checked")
        e.scan_now()
        e.scan_now()
        gate.set()
        wait_until(lambda: len(calls) == 2, msg="the second channel")
        time.sleep(0.3)
        self.assertEqual(len(calls), 2, "the sweep under way was neither restarted nor followed by another")
        self.assertFalse(e.state()["running"])

    def test_stop_ends_a_scan_now_sweep(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        calls = []

        def scanner(ch):
            calls.append(ch["handle"])
            gate.wait(5)
            return ChannelCheck(ch["channel_id"], None, [])

        e = self.start(scanner, only=("@Moxsy", "@IGN"))
        e.scan_now()
        wait_until(lambda: len(calls) == 1, msg="the first channel being checked")
        e.set_running(False)  # Stop, pressed while already stopped: still means stop
        gate.set()
        time.sleep(0.3)
        self.assertEqual(len(calls), 1)


class NewDay(EngineCase):
    def test_a_new_day_restarts_the_count_and_drops_stale_candidates_only(self):
        e = self.engine(start=False)
        e.now_fn = lambda: NOW
        done = e.create_job(title="Ready", channel="Moxsy", multiple=3.0, stage=8, status="waiting", progress=100)
        e.job_action(done, "approve")
        self.assertEqual(e.state()["today"]["finished"], 1)
        stale = e.create_job(title="Stale", channel="Moxsy", multiple=3.0, video_id="stale1", published=OLD)
        fresh = e.create_job(title="Fresh", channel="Moxsy", multiple=3.0, video_id="fresh1", published=RECENT)
        manual = e.create_job(title="No video", channel="Moxsy", multiple=3.0)
        with e.cond:
            e._roll_day_locked()
        self.assertEqual(e.state()["today"]["finished"], 1, "same day: nothing changes")

        e.today_fn = lambda: "2099-01-01"
        with e.cond:
            e._roll_day_locked()
        st = e.state()
        self.assertEqual(st["today"]["finished"], 0)
        ids = {j["id"] for j in st["jobs"]}
        self.assertEqual(ids, {done, fresh, manual})
        self.assertIsNone({j["id"]: j["url"] for j in st["jobs"]}[manual], "a job with no source Short has no link")
        self.assertNotIn(stale, ids)
        self.assertEqual({j["id"]: j["status"] for j in st["jobs"]}[done], "done", "a finished job stays on the board")

    def test_the_running_engine_notices_the_new_day_by_itself(self):
        e = self.engine()
        job = e.create_job(title="Ready", channel="Moxsy", multiple=3.0, stage=8, status="waiting", progress=100)
        e.job_action(job, "approve")
        e.today_fn = lambda: "2099-01-01"
        wait_until(lambda: e.state()["today"]["finished"] == 0, msg="count restarted")


class OlderDatabase(unittest.TestCase):
    def test_a_0_1_database_opens_and_gains_the_new_columns(self):
        tmp = tempfile.mkdtemp(prefix="engine-old-")
        self.addCleanup(shutil.rmtree, tmp, True)
        path = Path(tmp, "pipeline.db")
        db = sqlite3.connect(str(path))
        db.executescript(
            "CREATE TABLE jobs(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, channel TEXT NOT NULL, multiple REAL NOT NULL,"
            " stage INTEGER NOT NULL, progress REAL NOT NULL DEFAULT 0, status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',"
            " script TEXT NOT NULL DEFAULT '', variant INTEGER NOT NULL DEFAULT 0, master TEXT, shots TEXT NOT NULL DEFAULT '[]',"
            " fail_once INTEGER NOT NULL DEFAULT 0);"
            "INSERT INTO jobs(title, channel, multiple, stage, status) VALUES('Old job', 'Moxsy', 2.0, 0, 'candidate');"
        )
        db.commit()
        db.close()
        for _ in range(2):  # opening twice must not try to add the columns twice
            store = Store(path)
            self.assertEqual(store.job(1)["title"], "Old job")
            self.assertIsNone(store.job(1)["video_id"])
            store.close()
        store = Store(path)
        self.addCleanup(store.close)
        jid = store.create_job("New", "Moxsy", 3.0, video_id="v1", published=RECENT, views=5)
        self.assertEqual((store.job(jid)["video_id"], store.job(jid)["views"]), ("v1", 5))
        store.mark_seen("v1")
        store.mark_seen("v1")
        self.assertEqual(store.seen_ids(["v1", "v2"]), {"v1"})
