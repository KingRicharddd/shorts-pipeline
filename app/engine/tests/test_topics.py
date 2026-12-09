"""Topic research: the topic itself, reading YouTube's results, what counts as a recent Short, scoring, ranking,
the relevance check, and the engine side (one search at a time, candidates, never the Start switch).

Nothing here touches the network: the search page, yt-dlp, the channel feeds and the model are all fakes.
"""
from __future__ import annotations

import json
import threading
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from unittest import mock

from engine import openrouter, procs, scan, tiktok, topics
from engine.errors import ApiError
from engine.scan import Short
from engine.topics import Found, Row, Tools

from .helpers import EngineCase, Harness, wait_until

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
CID = "UC" + "a" * 22
SMALL = "UC" + "b" * 22   # a channel with too few Shorts for a usual-views figure
TOPIC = "New Games for December 2026"


def lockup(vid: str, title: str, views: str) -> dict:
    return {"shortsLockupViewModel": {"entityId": f"shorts-shelf-item-{vid}",
                                      "onTap": {"innertubeCommand": {"reelWatchEndpoint": {"videoId": vid}}},
                                      "overlayMetadata": {"primaryText": {"content": title}, "secondaryText": {"content": views}}}}


def page(*items: dict) -> str:
    data = {"contents": {"sectionListRenderer": {"contents": [{"gridShelfViewModel": {"contents": list(items)}}]}}}
    return "<html><script>var ytInitialData = " + json.dumps(data) + ";</script></html>"


def detail(vid: str, *, views: int = 20_000, seconds: float = 40, age: float = 3.0, cid: str = CID, channel: str = "Big Channel",
           width: int = 1080, height: int = 1920, title: str = "") -> dict:
    return {"id": vid, "title": title or f"Short {vid}", "channel": channel, "channel_id": cid, "view_count": views, "duration": seconds,
            "timestamp": (NOW - timedelta(days=age)).timestamp(), "width": width, "height": height}


def feed(usual: int, count: int = 9) -> list[Short]:
    return [Short(f"feed{i:02d}", f"Feed {i}", usual, "2026-11-20T10:00:00+00:00") for i in range(count)]


def keep_all(body: dict) -> dict:
    n = len(json.loads(body["messages"][1]["content"])["shorts"])
    return {"text": json.dumps({"results": [{"n": i, "keep": True, "why": "on topic"} for i in range(1, n + 1)]}), "cost": 0.0004}


class Fakes:
    """A `Tools` whose every outside call is local, with a record of what was asked."""

    def __init__(self, found: list[Found], details: dict[str, dict], feeds: dict[str, list[Short]] | None = None, chat=keep_all) -> None:
        self.found, self.info, self.feeds, self.chat = found, details, feeds if feeds is not None else {CID: feed(10_000)}, chat
        self.searched: list[str] = []
        self.looked_up: list[list[str]] = []
        self.feeds_read: list[str] = []
        self.asked: list[dict] = []
        self.gate = threading.Event()   # the search waits here until a test lets it through
        self.gate.set()
        self.search_error: Exception | None = None

    def tools(self) -> Tools:
        def search(topic: str) -> list[Found]:
            self.searched.append(topic)
            self.gate.wait(10)
            if self.search_error is not None:
                raise self.search_error
            return list(self.found)

        def details(ids: list[str]) -> dict[str, dict]:
            self.looked_up.append(list(ids))
            return {i: self.info[i] for i in ids if i in self.info}

        def read_feed(cid: str) -> list[Short]:
            self.feeds_read.append(cid)
            if cid not in self.feeds:
                raise scan.ScanError("YouTube has no Shorts feed for this channel.")
            return self.feeds[cid]

        def chat(body: dict) -> dict:
            self.asked.append(body)
            return self.chat(body)

        return Tools(search=search, details=details, feed=read_feed, chat=chat)


def simple(n: int = 3, **kw) -> Fakes:
    """n good recent Shorts on a channel whose usual is 10,000 views: 20,000, 30,000, ... views."""
    ids = [f"vid{i:05d}xxx" for i in range(n)]
    return Fakes([Found(v, f"Short {v}", 1000 * (i + 1)) for i, v in enumerate(ids)],
                 {v: detail(v, views=10_000 * (i + 2)) for i, v in enumerate(ids)}, **kw)


def run(f: Fakes, seen: set[str] | None = None, topic: str = TOPIC) -> topics.Result:
    return topics.research(topic, "some/model", f.tools(), NOW, lambda ids: set(ids) & (seen or set()))


class TheTopic(unittest.TestCase):
    def test_a_topic_is_trimmed_and_tidied(self):
        self.assertEqual(topics.clean_topic("  New   Games for\tDecember 2026 "), "New Games for December 2026")
        self.assertEqual(topics.clean_topic("Pok\u00e9mon Z-A: mega evolutions?"), "Pok\u00e9mon Z-A: mega evolutions?")
        self.assertEqual(len(topics.clean_topic("x" * 120)), 120)

    def test_bad_topics_are_refused_in_plain_words(self):
        for bad in ("", "   ", None, 7, ["a"], {"topic": "x"}, "x" * 121, "new\x00games", "new\x1bgames", "line\u2028break", "!!! ???",
                    "https://www.youtube.com/watch?v=abc", "www.example.com games", "youtube.com/shorts/abc", "see youtu.be/abc", "ftp://x/y"):
            with self.assertRaises(ApiError, msg=repr(bad)) as cm:
                topics.clean_topic(bad)
            self.assertEqual(cm.exception.status, 400)
            self.assertNotIn("Traceback", cm.exception.message)
        with self.assertRaises(ApiError):
            topics.clean_topic("new\ngames")  # a line break inside is a control character, not a space to tidy away

    def test_hostile_words_are_only_ever_search_text(self):
        for hostile in ("--exec calc.exe", "-o C:\\Windows\\x", "ytsearch50:free robux", "ytsearchdate:x", "games & del /q *", "$(reboot) `id` | cat",
                        "games&sp=EgIQAQ%3D%3D&search_query=other"):
            topic = topics.clean_topic(hostile)
            url = topics.search_url(topic, topics.FILTERS[0])
            parts = urllib.parse.urlsplit(url)
            self.assertEqual((parts.scheme, parts.netloc, parts.path), ("https", "www.youtube.com", "/results"))
            self.assertEqual(urllib.parse.parse_qs(parts.query), {"search_query": [topic], "sp": [topics.FILTERS[0]]}, "the topic cannot add or change a filter")
            self.assertNotIn(" ", url)

    def test_yt_dlp_is_only_given_checked_ids_after_the_end_of_options(self):
        calls = []

        def fake_run(args, **kw):
            calls.append(args)
            return mock.Mock(stdout="\n".join(json.dumps({"id": a.rsplit("/", 1)[-1]}) for a in args[args.index("--") + 1:]) + "\nnot json\n", returncode=0)

        with mock.patch.object(topics.footage, "_tool", return_value="yt-dlp.exe"), mock.patch.object(procs, "run", fake_run):
            got = topics.details(["abcDEF12345", "--exec", "--exec=calc", "a b", "x;y", "ok_id-9_abc", "https://evil.example/x", "", None, "abcDEF12345" + chr(10) + "--exec"])
        self.assertEqual(set(got), {"abcDEF12345", "ok_id-9_abc"})
        for args in calls:
            cut = args.index("--")
            self.assertTrue(all(a.startswith("https://www.youtube.com/shorts/") for a in args[cut + 1:]), args)
            self.assertNotIn("--exec", args)
        self.assertEqual(sorted(a.rsplit("/", 1)[-1] for args in calls for a in args[args.index("--") + 1:]), ["abcDEF12345", "ok_id-9_abc"])

    def test_recent_topics_newest_first_no_repeats_capped(self):
        recent: list[str] = []
        for i in range(12):
            recent = topics.remember(recent, f"topic {i}")
        self.assertEqual(recent, [f"topic {i}" for i in range(11, 3, -1)])
        self.assertEqual(len(recent), topics.MAX_RECENT)
        self.assertEqual(topics.remember(recent, "TOPIC 7")[:2], ["TOPIC 7", "topic 11"], "asked again: moved to the front, not listed twice")
        self.assertEqual(len(topics.remember(recent, "TOPIC 7")), topics.MAX_RECENT)


class ReadingTheResultsPage(unittest.TestCase):
    def test_shorts_are_read_in_order_without_repeats(self):
        html = page(lockup("aaaaaaaaaa1", "First   one", "1.4K views"), lockup("bbbbbbbbbb2", "Second", "2.5M views \u00b7 3h ago"),
                    lockup("aaaaaaaaaa1", "First one again", "9 views"), lockup("bad id!", "Broken", "5 views"), lockup("cccccccccc3", "", "5 views"),
                    {"videoRenderer": {"videoId": "landscape01", "title": "A normal video"}}, lockup("dddddddddd4", "No count", "No views"))
        self.assertEqual(topics.parse_results(html), [Found("aaaaaaaaaa1", "First one", 1400), Found("bbbbbbbbbb2", "Second", 2_500_000), Found("dddddddddd4", "No count", 0)])

    def test_a_page_that_is_not_a_results_page_is_an_error_in_plain_words(self):
        for bad in ("<html>consent wall</html>", "var ytInitialData = {broken;</script>", "var ytInitialData = [1,2];</script>"):
            with self.assertRaises(topics.TopicError):
                topics.parse_results(bad)
        self.assertEqual(topics.parse_results(page()), [], "a real page with no Shorts on it is just an empty answer")

    def test_rough_view_counts(self):
        for text, n in (("477 views", 477), ("1 view", 1), ("1.4K views", 1400), ("199K views", 199_000), ("2.5M views \u00b7 1d ago", 2_500_000),
                        ("1.1B views", 1_100_000_000), ("1,234 views", 1234), ("No views", 0), ("", 0), ("3h ago", 0)):
            self.assertEqual(topics.rough_views(text), n, text)

    def test_both_pages_are_merged_and_one_failing_page_is_survived(self):
        pages = {topics.FILTERS[0]: page(lockup("aaaaaaaaaa1", "Old hit", "2M views"), lockup("bbbbbbbbbb2", "Both", "9K views")),
                 topics.FILTERS[1]: page(lockup("bbbbbbbbbb2", "Both", "9K views \u00b7 2d ago"), lockup("cccccccccc3", "New", "50 views \u00b7 1h ago"))}
        asked = []

        def get(url):
            asked.append(url)
            return pages[urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["sp"][0]].encode()

        with mock.patch.object(scan, "_get", get):
            got = topics.search("ram prices")
        self.assertEqual([(f.video_id, f.recent) for f in got], [("aaaaaaaaaa1", False), ("bbbbbbbbbb2", True), ("cccccccccc3", True)])
        self.assertEqual(len(asked), 2)
        self.assertTrue(all("search_query=ram+prices" in u for u in asked), "only the topic goes to YouTube")

        def flaky(url):
            if topics.FILTERS[1] in urllib.parse.unquote(url):
                raise scan.ScanError("Could not reach YouTube.")
            return get(url)

        with mock.patch.object(scan, "_get", flaky):
            self.assertEqual([f.video_id for f in topics.search("ram prices")], ["aaaaaaaaaa1", "bbbbbbbbbb2"])
        with mock.patch.object(scan, "_get", side_effect=scan.ScanError("Could not reach YouTube.")):
            with self.assertRaises(topics.TopicError) as cm:
                topics.search("ram prices")
        self.assertEqual(str(cm.exception), "Could not reach YouTube.")

    def test_this_months_results_get_the_first_places(self):
        old = [Found(f"old{i:08d}", "Old", 5_000_000 - i) for i in range(20)]
        new = [Found(f"new{i:08d}", "New", 1000 - i, True) for i in range(20)]
        picked = topics.choose(old + new)
        self.assertEqual(len(picked), topics.MAX_EXAMINED)
        self.assertEqual([f.video_id for f in picked[:topics.RECENT_FIRST]], [f"new{i:08d}" for i in range(topics.RECENT_FIRST)])
        self.assertEqual({f.video_id[:3] for f in picked[topics.RECENT_FIRST:]}, {"old"}, "the rest go to the most viewed of everything left")
        self.assertEqual([f.video_id for f in topics.choose(new[:5])], [f.video_id for f in new[:5]])


class WhatCountsAsARecentShort(unittest.TestCase):
    def row(self, **kw) -> Row:
        return topics.read_row(Found("abcDEF12345", "From the page", 900), detail("abcDEF12345", **kw), NOW)

    def test_a_recent_upright_short_passes_and_carries_its_numbers(self):
        r = self.row(views=12_345, seconds=58, age=6.5, title="  The   real title ")
        self.assertEqual((r.fate, r.title, r.channel, r.channel_id, r.views, r.seconds, r.upright), ("", "The real title", "Big Channel", CID, 12_345, 58, True))
        self.assertAlmostEqual(r.age, 6.5, places=3)
        self.assertEqual(scan.age_days(r.published, NOW), r.age)
        self.assertEqual(r.url, "https://www.youtube.com/shorts/abcDEF12345")

    def test_not_a_short(self):
        self.assertEqual(self.row(seconds=181).fate, "too long to be a Short")
        self.assertEqual(self.row(seconds=180).fate, "")
        self.assertEqual(self.row(width=1920, height=1080).fate, "not an upright video, so not a Short", "a short landscape video is not a Short")
        self.assertEqual(self.row(width=1080, height=1080).fate, "not an upright video, so not a Short")
        d = detail("abcDEF12345")
        d.pop("width")
        self.assertEqual(topics.read_row(Found("abcDEF12345", "t", 1), d, NOW).fate, "not an upright video, so not a Short", "unknown shape is not confirmed")
        d = detail("abcDEF12345")
        d["duration"] = None
        self.assertEqual(topics.read_row(Found("abcDEF12345", "t", 1), d, NOW).fate, "too long to be a Short")
        self.assertEqual(topics.read_row(Found("abcDEF12345", "t", 1), None, NOW).fate, "could not be read on YouTube")

    def test_too_old(self):
        self.assertEqual(self.row(age=topics.MAX_AGE_DAYS - 0.1).fate, "")
        self.assertEqual(self.row(age=topics.MAX_AGE_DAYS + 0.1).fate, "older than 30 days")
        self.assertGreater(topics.MAX_AGE_DAYS, scan.MAX_AGE_DAYS, "a topic search looks further back than the channel scan")
        d = detail("abcDEF12345")
        d["timestamp"] = None
        self.assertEqual(topics.read_row(Found("abcDEF12345", "t", 1), d, NOW).fate, "older than 30 days", "no date is not recent")

    def test_odd_values_from_yt_dlp_do_not_break_a_row(self):
        d = {"id": "abcDEF12345", "title": None, "channel": None, "uploader": "Uploader Name", "channel_id": "not-an-id", "view_count": "many",
             "duration": True, "timestamp": "soon", "width": "wide", "height": None}
        r = topics.read_row(Found("abcDEF12345", "From the page", 900), d, NOW)
        self.assertEqual((r.title, r.channel, r.channel_id, r.views), ("From the page", "Uploader Name", None, 900))
        self.assertTrue(r.fate)


class ScoringAndRanking(unittest.TestCase):
    def test_score_with_a_median(self):
        r = Row("vid00001xxx", "t", views=30_000)
        topics.score(r, feed(10_000))
        self.assertEqual((r.multiple, r.usual), (3.0, 10_000.0))
        r = Row("feed03", "t", views=20_000)
        shorts = feed(10_000)
        shorts[3] = Short("feed03", "Feed 3", 45_000, shorts[3].published)
        topics.score(r, shorts)
        self.assertEqual((r.views, r.multiple), (45_000, 4.5), "the feed's exact, fresher count is used when the Short is in it")

    def test_score_without_a_median_is_none_never_a_made_up_number(self):
        for shorts in (None, [], feed(10_000, count=scan.MIN_SAMPLE - 1), feed(0)):
            r = Row("vid00001xxx", "t", views=30_000)
            topics.score(r, shorts)
            self.assertIsNone(r.multiple)
            self.assertIsNone(r.usual)

    def test_who_did_well(self):
        row = lambda views, multiple: Row("v", "t", views=views, multiple=multiple)  # noqa: E731
        self.assertEqual(topics.shortfall(row(50_000, 1.0)), "")
        self.assertEqual(topics.shortfall(row(50_000, 0.9)), "did worse than its channel's usual (0.9x)")
        self.assertEqual(topics.shortfall(row(999, 30.0)), "under 1,000 views, too few to tell", "a big multiple on almost no views is noise")
        self.assertEqual(topics.shortfall(row(5_000, None)), "")
        self.assertEqual(topics.shortfall(row(4_999, None)), "under 5,000 views and no usual figure for its channel")

    def test_ranking_best_first(self):
        rows = [Row("a", "t", views=257_000, multiple=1.0), Row("b", "t", views=40_000, multiple=7.5), Row("c", "t", views=1_400, multiple=29.8),
                Row("d", "t", views=900_000, multiple=None), Row("e", "t", views=600_000, multiple=15.1), Row("f", "t", views=8_000, multiple=None),
                Row("g", "t", views=5_000, multiple=2.0)]
        self.assertEqual([r.video_id for r in sorted(rows, key=topics.rank_key)], ["e", "b", "g", "d", "a", "f", "c"],
                         "proven over-performers by multiple, then everyone else by views")

    def test_a_whole_search_filters_scores_ranks_and_caps(self):
        ids = ["longvideo01", "landscape01", "toooldone01", "seenbefore1", "smallchan01", "tinychan001", "overperf001", "average0001", "underperf01", "unreadable1"]
        found = [Found(v, f"Title {v}", 1000 + i) for i, v in enumerate(ids)]
        info = {
            "longvideo01": detail("longvideo01", seconds=400), "landscape01": detail("landscape01", width=1920, height=1080),
            "toooldone01": detail("toooldone01", age=45), "seenbefore1": detail("seenbefore1"),
            "smallchan01": detail("smallchan01", cid=SMALL, channel="Small", views=80_000), "tinychan001": detail("tinychan001", cid=SMALL, channel="Small", views=2_000),
            "overperf001": detail("overperf001", views=60_000), "average0001": detail("average0001", views=11_000), "underperf01": detail("underperf01", views=4_000),
        }
        f = Fakes(found, info, feeds={CID: feed(10_000), SMALL: feed(500, count=3)})
        res = run(f, seen={"seenbefore1"})
        self.assertEqual((res.listed, res.known), (10, 1))
        self.assertNotIn("seenbefore1", f.looked_up[0], "a Short offered before is not even looked up")
        self.assertEqual([(r.video_id, r.multiple) for r in res.offers], [("overperf001", 6.0), ("smallchan01", None), ("average0001", 1.1)])
        fates = {r.video_id: r.fate for r in res.rows}
        self.assertEqual(fates, {
            "overperf001": "offered", "smallchan01": "offered", "average0001": "offered",
            "underperf01": "did worse than its channel's usual (0.4x)", "tinychan001": "under 5,000 views and no usual figure for its channel",
            "longvideo01": "too long to be a Short", "landscape01": "not an upright video, so not a Short", "toooldone01": "older than 30 days",
            "unreadable1": "could not be read on YouTube"})
        self.assertEqual(len(f.asked), 1, "one model call")
        sent = json.loads(f.asked[0]["messages"][1]["content"])
        self.assertEqual(len(sent["shorts"]), 5, "only recent true Shorts are worth asking about")
        self.assertEqual(sorted(f.feeds_read), sorted([CID] * 3 + [SMALL] * 2))
        self.assertEqual(res.cost, 0.0004)
        self.assertEqual(res.reason, "")

    def test_at_most_eighteen_are_examined_and_eight_offered(self):
        f = simple(30)
        res = run(f)
        self.assertEqual(len(f.looked_up[0]), topics.MAX_EXAMINED)
        self.assertEqual(len(res.offers), topics.MAX_OFFERED)
        self.assertEqual([r.multiple for r in res.offers], sorted((r.multiple for r in res.offers), reverse=True))
        self.assertEqual(res.offers[0].multiple, 31.0, "the most viewed on the page were the ones examined, and the best of them leads")
        self.assertEqual(sum(r.fate == "good, but only the best 8 are offered" for r in res.rows), topics.MAX_EXAMINED - topics.MAX_OFFERED)

    def test_nothing_to_offer_says_why(self):
        self.assertEqual(run(Fakes([], {})).reason, "YouTube listed no Shorts on that topic.")
        f = simple(2)
        self.assertEqual(run(f, seen={x.video_id for x in f.found}).reason, "every Short YouTube listed has been offered before.")
        self.assertEqual(f.looked_up, [])
        self.assertEqual(run(Fakes([Found("landscape01", "t", 5)], {"landscape01": detail("landscape01", width=1920, height=1080)})).reason,
                         "none of the results could be confirmed as a Short.")
        self.assertEqual(run(Fakes([Found("toooldone01", "t", 5)], {"toooldone01": detail("toooldone01", age=200)})).reason, "none are from the last 30 days.")
        drop = lambda body: {"text": json.dumps({"results": [{"n": 1, "keep": False, "why": "about football"}]}), "cost": 0.0001}  # noqa: E731
        res = run(Fakes([Found("offtopic001", "t", 5)], {"offtopic001": detail("offtopic001")}, chat=drop))
        self.assertEqual((res.reason, res.rows[0].fate), ("none of the recent ones are really about it.", "not about the topic: about football"))
        self.assertEqual(run(Fakes([Found("underperf01", "t", 5)], {"underperf01": detail("underperf01", views=2_000)})).reason, "none did well enough to be worth copying.")

    def test_youtube_or_yt_dlp_out_of_reach_is_an_error_in_plain_words(self):
        f = simple(2)
        f.search_error = scan.ScanError("Could not reach YouTube.")
        with self.assertRaises(topics.TopicError) as cm:
            run(f)
        self.assertEqual(str(cm.exception), "Could not reach YouTube.")
        with mock.patch.object(topics.footage, "_tool", side_effect=topics.footage.FootageError("yt-dlp is not installed")):
            with self.assertRaises(topics.TopicError) as cm:
                topics.details(["abcDEF12345"])
        self.assertIn("yt-dlp is not installed on this PC", str(cm.exception))


class TheRelevanceCheck(unittest.TestCase):
    def rows(self, n: int = 3) -> list[Row]:
        return [Row(f"vid{i:05d}xxx", f"Title {i}", channel=f"Channel {i}") for i in range(n)]

    @staticmethod
    def answer(*keeps: bool, cost: float = 0.0003) -> dict:
        return {"text": "```json\n" + json.dumps({"results": [{"n": i, "keep": k, "why": "because"} for i, k in enumerate(keeps, 1)]}) + "\n```", "cost": cost}

    def test_the_request_holds_only_the_topic_titles_and_channel_names(self):
        asked = []
        rows = self.rows()
        cost, unchecked = topics.judge(TOPIC, rows, "some/model", lambda body: asked.append(body) or self.answer(True, False, True))
        self.assertEqual((cost, unchecked), (0.0003, ""))
        self.assertEqual([(r.kept, r.why) for r in rows], [(True, "because"), (False, "because"), (True, "because")])
        body = asked[0]
        self.assertEqual((body["model"], body["temperature"], [m["role"] for m in body["messages"]]), ("some/model", 0, ["system", "user"]))
        self.assertEqual(json.loads(body["messages"][1]["content"]),
                         {"topic": TOPIC, "shorts": [{"n": i + 1, "title": f"Title {i}", "channel": f"Channel {i}"} for i in range(3)]})
        text = json.dumps(body).lower()
        for private in ("shorts pipeline", "crimson", ":\\", "users", "vid00000xxx", "youtube.com", "http"):
            self.assertNotIn(private, text, "nothing about the user, the project, this PC or even the links is sent")

    def test_no_rows_no_call(self):
        self.assertEqual(topics.judge(TOPIC, [], "m", lambda body: self.fail("must not be called")), (0.0, ""))

    def test_bad_replies_are_caught(self):
        bad = {
            "not json at all": "The reply was not JSON.",
            json.dumps([1, 2]): 'The reply had no "results" list.',
            json.dumps({"results": "all good"}): 'The reply had no "results" list.',
            json.dumps({"results": [{"n": 1, "keep": True}, {"n": 2, "keep": True}]}): "No answer for number 3.",
            json.dumps({"results": [{"n": 1, "keep": True}, {"n": 1, "keep": False}, {"n": 2, "keep": True}, {"n": 3, "keep": True}]}): "Number 1 was answered twice.",
            json.dumps({"results": [{"n": 1, "keep": "yes"}, {"n": 2, "keep": True}, {"n": 3, "keep": True}]}): 'Number 1 had no true/false "keep".',
            json.dumps({"results": [{"n": 1, "keep": True}, {"n": 2, "keep": True}, {"n": 3, "keep": True}, {"n": 9, "keep": True}]}): "An entry had a number that is not in the list.",
            json.dumps({"results": [{"n": True, "keep": True}, "x", {"n": 2, "keep": True}, {"n": 3, "keep": True}]}): "An entry had a number that is not in the list.",
        }
        for text, problem in bad.items():
            verdicts, problems = topics.parse_verdicts(text, 3)
            self.assertIn(problem, problems, text)
        verdicts, problems = topics.parse_verdicts(json.dumps({"results": [{"n": 2, "keep": False, "why": "  a   reaction "}, {"n": 1, "keep": True}, {"n": 3, "keep": True, "why": None}]}), 3)
        self.assertEqual((verdicts, problems), ({1: (True, ""), 2: (False, "a reaction"), 3: (True, "")}, []))

    def test_one_bad_reply_gets_one_more_attempt_and_is_told_why(self):
        replies = [{"text": "Sure! Here you go.", "cost": 0.0002}, self.answer(False, True, True)]
        asked = []
        rows = self.rows()
        cost, unchecked = topics.judge(TOPIC, rows, "m", lambda body: asked.append(body) or replies[len(asked) - 1])
        self.assertEqual((round(cost, 6), unchecked), (0.0005, ""), "both attempts are paid for and counted")
        self.assertEqual([r.kept for r in rows], [False, True, True])
        self.assertEqual(len(asked), 2)
        self.assertEqual([m["role"] for m in asked[1]["messages"]], ["system", "user", "assistant", "user"])
        self.assertIn("The reply was not JSON.", asked[1]["messages"][3]["content"])

    def test_two_bad_replies_keep_everything(self):
        asked = []
        rows = self.rows()
        with self.assertLogs("engine.topics", "WARNING") as logs:
            cost, unchecked = topics.judge(TOPIC, rows, "m", lambda body: asked.append(body) or {"text": '{"results": []}', "cost": 0.0002})
        self.assertEqual(len(asked), 2, "one retry, no more")
        self.assertEqual((round(cost, 6), unchecked), (0.0004, "No answer for number 1, 2, 3."))
        self.assertEqual([r.kept for r in rows], [None, None, None])
        self.assertIn("every result was kept", logs.output[0])

    def test_a_model_that_cannot_be_reached_keeps_everything_and_is_not_asked_twice(self):
        asked = []

        def down(body):
            asked.append(body)
            raise openrouter.ModelError("Could not reach OpenRouter.")

        f = simple(3, chat=down)
        with self.assertLogs("engine.topics", "WARNING"):
            res = run(f)
        self.assertEqual(len(asked), 1)
        self.assertEqual((len(res.offers), res.cost, res.unchecked), (3, 0.0, "Could not reach OpenRouter."), "the search is never lost to a model hiccup")


class EngineSide(EngineCase):
    def start(self, f: Fakes, **kw):
        e = self.engine(start=False, topic_tools=f.tools(), **kw)
        e.now_fn = lambda: NOW
        for c in e.state()["channels"]:
            e.set_channel_enabled(c["id"], False)
        e.start()
        return e

    @staticmethod
    def done(e):
        return not e.state()["research"]["busy"]

    def test_a_search_runs_in_the_background_and_becomes_candidates(self):
        f = Fakes([Found("overperf001", "p", 9000), Found("smallchan01", "p", 8000), Found("underperf01", "p", 7000)],
                  {"overperf001": detail("overperf001", views=60_000, title="The over-performer"),
                   "smallchan01": detail("smallchan01", cid=SMALL, channel="Small", views=80_000, title="Views only"),
                   "underperf01": detail("underperf01", views=4_000)}, feeds={CID: feed(10_000)})
        f.gate.clear()
        e = self.start(f)
        self.assertEqual(e.state()["research"], {"busy": False, "topic": "", "text": "", "ok": None, "cost": 0.0, "spent": 0.0, "recent": []})
        e.research_topic(f"  {TOPIC}  ")
        st = e.state()
        self.assertEqual(st["research"], {"busy": True, "topic": TOPIC, "text": f"Researching: {TOPIC}", "ok": None, "cost": 0.0, "spent": 0.0, "recent": [TOPIC]},
                         "the request returned at once, with the search shown as under way")
        self.assertEqual(st["jobs"], [])
        f.gate.set()
        wait_until(lambda: self.done(e), msg="search finished")
        st = e.state()
        self.assertEqual(st["research"], {"busy": False, "topic": TOPIC, "text": f"2 Shorts found for {TOPIC}", "ok": True, "cost": 0.0004, "spent": 0.0004, "recent": [TOPIC]})
        self.assertEqual(f.searched, [TOPIC])
        self.assertEqual([(j["title"], j["channel"], j["multiple"], j["views"], j["topic"], j["status"], j["stage"], j["progress"], j["url"]) for j in st["jobs"]], [
            ("The over-performer", "Big Channel", 6.0, 60_000, TOPIC, "candidate", 0, 0, "https://www.youtube.com/shorts/overperf001"),
            ("Views only", "Small", None, 80_000, TOPIC, "candidate", 0, 0, "https://www.youtube.com/shorts/smallchan01")],
            "ordinary candidates, best first; no usual figure shows as no multiple, never a made-up one")
        self.assertEqual(st["alerts"], [])
        over, alone = st["jobs"]
        self.assertEqual([h["text"] for h in e.job_detail(over["id"])["history"]],
                         [f"Found by researching {TOPIC}: 60,000 views. 6.0x this channel's usual (strong)", "https://www.youtube.com/shorts/overperf001"])
        self.assertEqual(e.job_detail(alone["id"])["history"][0]["text"],
                         f"Found by researching {TOPIC}: 80,000 views. This channel has too few Shorts to say what is usual for it, so it is judged on views alone")
        self.assertEqual(e.store.seen_ids(["overperf001", "smallchan01", "underperf01"]), {"overperf001", "smallchan01"}, "only what was offered is marked seen")

    def test_a_search_never_turns_start_on_or_starts_a_job(self):
        f = simple(3)
        e = self.start(f)
        queued = e.create_job(title="Queued", channel="x", multiple=3.0, stage=1, status="queued")
        e.research_topic(TOPIC)
        wait_until(lambda: self.done(e), msg="search finished")
        st = e.state()
        self.assertIs(st["running"], False)
        self.assertEqual(len([j for j in st["jobs"] if j["status"] == "candidate"]), 3)
        self.assertEqual({j["status"] for j in st["jobs"]}, {"candidate", "queued"}, "nothing was started")
        self.assertEqual(e.store.job_state(queued), (1, "queued"))
        self.assertEqual(e._workers, {})
        self.assertEqual(st["spend"]["today"], 0, "no Higgsfield credits")
        self.assertEqual(e.job_detail(st["jobs"][-1]["id"])["cost"], 0, "the search's model cost is the search's, not a job's")

    def test_a_search_works_while_start_is_on_too_and_leaves_it_on(self):
        e = self.start(simple(2))
        e.set_running(True)
        e.research_topic(TOPIC)
        wait_until(lambda: self.done(e), msg="search finished")
        self.assertIs(e.state()["running"], True)
        self.assertEqual({j["status"] for j in e.state()["jobs"]}, {"candidate"})

    def test_one_search_at_a_time(self):
        f = simple(2)
        f.gate.clear()
        e = self.start(f)
        e.research_topic(TOPIC)
        with self.assertRaises(ApiError) as cm:
            e.research_topic("GTA 6")
        self.assertEqual((cm.exception.status, cm.exception.message), (409, f"Still researching {TOPIC}. Wait for it to finish, then try again."))
        self.assertEqual(e.state()["research"]["recent"], [TOPIC], "a refused topic is not remembered")
        f.gate.set()
        wait_until(lambda: self.done(e), msg="search finished")
        e.research_topic("GTA 6")
        wait_until(lambda: self.done(e) and e.state()["research"]["topic"] == "GTA 6", msg="second search finished")
        self.assertEqual(f.searched, [TOPIC, "GTA 6"])

    def test_a_short_is_never_offered_twice(self):
        f = simple(3)
        e = self.start(f)
        e.research_topic(TOPIC)
        wait_until(lambda: self.done(e), msg="first search")
        first = [j["id"] for j in e.state()["jobs"]]
        self.assertEqual(len(first), 3)
        e.job_action(first[0], "skip")
        e.job_action(first[1], "pick")
        e.research_topic(TOPIC)
        wait_until(lambda: self.done(e) and len(f.searched) == 2, msg="second search")
        st = e.state()
        self.assertEqual(st["research"]["text"], f"No Shorts found for {TOPIC}: every Short YouTube listed has been offered before.")
        self.assertIs(st["research"]["ok"], False)
        self.assertEqual(st["alerts"], [], "finding nothing new is not an error")
        self.assertEqual([j["id"] for j in st["jobs"]], first[1:], "skipped stays gone, picked and waiting are not doubled")
        self.assertEqual(len(f.looked_up), 1, "nothing is looked up again")
        self.assertEqual(e.job_detail(first[1])["history"][-1]["text"], "Picked from topic research")
        self.assertEqual(e.store.job_state(first[1]), (1, "queued"))

    def test_a_short_the_scan_made_a_job_of_meanwhile_is_not_doubled(self):
        f = simple(2)
        e = self.start(f)
        real = f.tools().details

        def details(ids):
            with e.cond:  # the channel scan finds one of them while the search is still looking
                e.store.create_job("From the scan", "Big Channel", 4.0, video_id=ids[0])
                e.store.mark_seen(ids[0])
            return real(ids)

        e.topic_tools.details = details
        e.research_topic(TOPIC)
        wait_until(lambda: self.done(e), msg="search finished")
        jobs = e.state()["jobs"]
        self.assertEqual([(j["title"], j["topic"]) for j in jobs], [("From the scan", None), ("Short vid00000xxx", TOPIC)])
        self.assertEqual(e.state()["research"]["text"], f"1 Short found for {TOPIC}")

    def test_youtube_out_of_reach_ends_the_search_with_an_alert_in_plain_words(self):
        f = simple(2)
        f.search_error = topics.TopicError("Could not reach YouTube.")
        e = self.start(f)
        with self.assertLogs("engine", "WARNING"):
            e.research_topic(TOPIC)
            wait_until(lambda: self.done(e), msg="search finished")
        st = e.state()
        text = f"Could not research {TOPIC}. Could not reach YouTube."
        self.assertEqual((st["research"]["text"], st["research"]["ok"], st["research"]["busy"]), (text, False, False))
        self.assertEqual(st["alerts"], [{"kind": "engine", "text": text, "job_id": None}])
        self.assertEqual(st["jobs"], [])
        f.search_error = None
        e.research_topic(TOPIC)
        self.assertEqual(e.state()["alerts"], [], "the next search clears the alert")
        wait_until(lambda: self.done(e), msg="second search")
        self.assertEqual(e.state()["research"]["text"], f"2 Shorts found for {TOPIC}")

    def test_a_search_that_crashes_still_ends_so_another_can_start(self):
        f = simple(2)
        f.search_error = ZeroDivisionError("boom")
        e = self.start(f)
        with self.assertLogs("engine", "ERROR"):
            e.research_topic(TOPIC)
            wait_until(lambda: self.done(e), msg="search finished")
        self.assertEqual(e.state()["research"]["text"], f"Could not research {TOPIC}. The search stopped unexpectedly. Details are in the engine log.")
        f.search_error = None
        e.research_topic(TOPIC)
        wait_until(lambda: self.done(e), msg="second search")
        self.assertIs(e.state()["research"]["ok"], True)

    def test_a_model_hiccup_is_said_on_the_result_line_and_nothing_is_lost(self):
        def down(body):
            raise openrouter.ModelError("OpenRouter is rate-limiting requests.")

        e = self.start(simple(2, chat=down))
        with self.assertLogs("engine.topics", "WARNING"):
            e.research_topic(TOPIC)
            wait_until(lambda: self.done(e), msg="search finished")
        r = e.state()["research"]
        self.assertEqual(r["text"], f"2 Shorts found for {TOPIC} (not checked for being on topic: the model did not give a usable answer)")
        self.assertEqual((r["ok"], r["cost"]), (True, 0.0))

    def test_recent_topics_are_kept_newest_first_capped_and_survive_a_restart(self):
        f = Fakes([], {})
        e = self.start(f)
        for i in range(10):
            e.research_topic(f"topic {i}")
            wait_until(lambda: self.done(e), msg=f"search {i}")
        e.research_topic("Topic 5")
        wait_until(lambda: self.done(e), msg="repeat")
        want = ["Topic 5"] + [f"topic {i}" for i in (9, 8, 7, 6, 4, 3, 2)]
        self.assertEqual(e.state()["research"]["recent"], want)
        self.assertEqual(len(want), topics.MAX_RECENT)
        self.assertEqual(e.state()["research"]["text"], "No Shorts found for Topic 5: YouTube listed no Shorts on that topic.")
        e.stop()
        again = self.engine(start=False, topic_tools=f.tools())
        self.assertEqual(again.state()["research"], {"busy": False, "topic": "", "text": "", "ok": None, "cost": 0.0, "spent": 0.0, "recent": want},
                         "the topics are remembered; a search under way is not")

    def test_the_cost_of_every_search_is_added_up(self):
        f = simple(2)
        e = self.start(f)
        e.research_topic(TOPIC)
        wait_until(lambda: self.done(e), msg="first")
        f.found = [Found("another0001", "p", 5)]
        f.info["another0001"] = detail("another0001")
        e.research_topic("GTA 6")
        wait_until(lambda: self.done(e) and e.state()["research"]["topic"] == "GTA 6", msg="second")
        r = e.state()["research"]
        self.assertEqual((r["cost"], r["spent"]), (0.0004, 0.0008))

    def test_the_model_setting_is_used_and_listed(self):
        f = simple(1)
        e = self.start(f)
        st = e.state()
        self.assertEqual(st["models"]["topics"], "google/gemini-3.1-flash-lite")
        self.assertEqual([c["id"] for c in st["model_choices"]["topics"] if c["recommended"]], ["google/gemini-3.1-flash-lite"])
        e.set_models({"topics": "anthropic/claude-haiku-5.5"})
        e.research_topic(TOPIC)
        wait_until(lambda: self.done(e), msg="search finished")
        self.assertEqual(f.asked[0]["model"], "anthropic/claude-haiku-5.5")

    def test_topic_candidates_age_out_on_their_own_window_and_the_scan_can_give_one_a_multiple(self):
        day = ["2026-12-01"]
        f = Fakes([], {})
        e = self.engine(start=False, topic_tools=f.tools())
        e.now_fn = lambda: NOW
        e.today_fn = lambda: day[0]
        e._roll_day_locked()
        iso = lambda days: (NOW - timedelta(days=days)).isoformat()  # noqa: E731
        scan_old = e.create_job(title="Scan, 20 days", channel="x", multiple=3.0, video_id="scanold0001", published=iso(20))
        topic_ok = e.create_job(title="Topic, 20 days", channel="x", multiple=0.0, video_id="topicok0001", published=iso(20), topic=TOPIC, no_median=True, views=9000)
        topic_old = e.create_job(title="Topic, 31 days", channel="x", multiple=2.0, video_id="topicold001", published=iso(31), topic=TOPIC)
        day[0] = "2026-12-02"
        with e.cond:
            e._roll_day_locked()
        left = {j["id"]: j for j in e.state()["jobs"]}
        self.assertEqual(set(left), {topic_ok}, "the scan's 7 days for scan finds, 30 days for topic finds")
        self.assertNotIn(scan_old, left)
        self.assertNotIn(topic_old, left)
        self.assertIsNone(left[topic_ok]["multiple"])
        ch = e.store.channels()[0]
        with e.cond:  # a later channel scan meets the same Short on a channel it follows: now there is a usual figure
            e._apply_scan_locked(ch["id"], scan.ChannelCheck(ch["channel_id"], None, feed(1000) + [Short("topicok0001", "Topic, 20 days", 9500, iso(20))]), "")
        j = next(j for j in e.state()["jobs"] if j["id"] == topic_ok)
        self.assertEqual((j["multiple"], j["views"], j["topic"]), (9.5, 9500, TOPIC))


class APastedLink(EngineCase):
    VID = "abcDEF12345"

    def test_a_pasted_short_becomes_a_job_queued_for_breakdown(self):
        f = Fakes([], {self.VID: detail(self.VID, views=4321, seconds=48, title="A Short I Found")})
        e = self.engine(start=False, topic_tools=f.tools())
        jid = e.add_link(f"  https://www.youtube.com/shorts/{self.VID}?feature=share ")
        j = e.store.job(jid)
        self.assertEqual((j["title"], j["channel"], j["stage"], j["status"], j["video_id"], j["views"], j["source_seconds"]),
                         ("A Short I Found", "Big Channel", 1, "queued", self.VID, 4321, 48.0))
        self.assertEqual(f.looked_up, [[self.VID]])
        self.assertEqual(e.store.seen_ids([self.VID]), {self.VID})
        brief = next(x for x in e.state()["jobs"] if x["id"] == jid)
        self.assertIsNone(brief["multiple"])   # chosen by hand: never scored
        with self.assertRaises(ApiError) as again:
            e.add_link("https://youtu.be/" + self.VID)
        self.assertEqual((again.exception.status, again.exception.message), (409, "That Short is already on the board."))

    def test_a_link_and_an_idea_go_together_as_the_short_and_the_direction_for_it(self):
        f = Fakes([], {self.VID: detail(self.VID, views=4321, seconds=48, title="A Short I Found")})
        e = self.engine(start=False, topic_tools=f.tools())
        jid = e.add_own(f"https://www.youtube.com/shorts/{self.VID}", "  Only the part about the refund.\n Keep it fair to the studio. ")
        j = e.store.job(jid)
        self.assertEqual((j["video_id"], j["stage"], j["status"], j["idea"]), (self.VID, 1, "queued", None), "the link is the source: it is remade, not researched as an idea")
        self.assertEqual(j["brief"], {"notes": "Only the part about the refund. Keep it fair to the studio.", "links": []}, "the writer, shot planner and footage matcher are given it")
        self.assertIn("Your direction: Only the part about the refund. Keep it fair to the studio.", [h["text"] for h in e.job_detail(jid)["history"]])
        alone = e.add_own("", "Why the Helldivers 2 anti-cheat was swapped")
        self.assertEqual((e.store.job(alone)["video_id"], bool(e.store.job(alone)["idea"])), (None, True), "an idea with no link is researched and written")
        for url, text in (("", ""), (None, None), ("   ", "  ")):
            with self.assertRaises(ApiError) as c:
                e.add_own(url, text)
            self.assertEqual((c.exception.status, c.exception.message), (400, "Paste a link, type an idea, or both."))

    def test_what_cannot_be_added_is_refused_in_plain_words(self):
        f = Fakes([], {"longVIDEO01": detail("longVIDEO01", seconds=3600)})
        e = self.engine(start=False, topic_tools=f.tools())
        for url, status, says in (("https://www.tiktok.com/@someone", 400, "not a video"), ("not a link", 400, "not a YouTube or TikTok video address"), (None, 400, "not a YouTube"),
                                  ("https://www.youtube.com/watch?v=goneVIDEO01", 400, "would not show"), ("https://youtu.be/longVIDEO01", 400, "60 minutes long")):
            with self.assertRaises(ApiError) as c:
                e.add_link(url)
            self.assertEqual(c.exception.status, status)
            self.assertIn(says, c.exception.message)
        self.assertEqual(e.state()["jobs"], [])


class APastedTikTok(EngineCase):
    """A TikTok link (owner, 2026-12-08): looked up, queued for Breakdown, and handed to the model as a file."""
    NUM = "7700000000000000001"
    VID = "tt" + NUM
    LINK = f"https://www.tiktok.com/@someone/video/{NUM}?is_from_webapp=1&sender_device=pc"

    def engine_with(self, d):
        f = Fakes([], {})
        tools = f.tools()
        self.asked: list[str] = []

        def look(where: str):
            self.asked.append(where)
            return d
        tools.tiktok = look
        return self.engine(start=False, topic_tools=tools)

    @staticmethod
    def found(**kw) -> dict:
        return dict({"video_id": APastedTikTok.VID, "title": "Gaming news in one minute", "channel": "@someone", "views": 23200, "seconds": 65.0,
                     "published": "2026-12-04T10:00:00+00:00", "picture": True}, **kw)

    def test_addresses_are_read_and_rebuilt_never_passed_on_as_typed(self):
        self.assertEqual(tiktok.parse(self.LINK), f"https://www.tiktok.com/@someone/video/{self.NUM}")
        self.assertEqual(tiktok.parse(f"tiktok.com/embed/v2/{self.NUM}"), f"https://www.tiktok.com/@_/video/{self.NUM}")
        self.assertEqual(tiktok.parse("https://vm.tiktok.com/ZMabc123X/ --exec x"), "https://vm.tiktok.com/ZMabc123X/")
        self.assertEqual(tiktok.parse("https://www.tiktok.com/t/ZTabc123X"), "https://www.tiktok.com/t/ZTabc123X/")
        for not_one in ("https://www.tiktok.com/@someone", "https://www.youtube.com/shorts/abcdefghijk", "", None, "tiktok.com/@a/video/12"):
            self.assertIsNone(tiktok.parse(not_one))
        self.assertTrue(tiktok.is_id(self.VID))
        for not_id in ("abcdefghijk", "tt123", None, self.NUM):
            self.assertFalse(tiktok.is_id(not_id))
        self.assertEqual(tiktok.address(self.VID, "Some Display Name"), f"https://www.tiktok.com/@_/video/{self.NUM}")
        self.assertEqual(tiktok.player(self.VID), f"https://www.tiktok.com/player/v1/{self.NUM}")
        self.assertIsNone(tiktok.details("https://example.com/@a/video/" + self.NUM), "only a TikTok address is ever looked up")

    def test_a_tiktok_becomes_a_job_queued_for_breakdown(self):
        e = self.engine_with(self.found())
        jid = e.add_link(self.LINK)
        self.assertEqual(self.asked, [f"https://www.tiktok.com/@someone/video/{self.NUM}"])
        j = e.store.job(jid)
        self.assertEqual((j["video_id"], j["title"], j["channel"], j["stage"], j["status"], j["views"], j["source_seconds"]),
                         (self.VID, "Gaming news in one minute", "@someone", 1, "queued", 23200, 65.0))
        brief = next(x for x in e.state()["jobs"] if x["id"] == jid)
        self.assertEqual((brief["url"], brief["multiple"], brief["idea"]), (f"https://www.tiktok.com/@someone/video/{self.NUM}", None, False))
        self.assertEqual(e.source_video(jid), self.VID)
        self.assertIn("Added from a TikTok link you pasted: 23,200 views", [h["text"] for h in e.job_detail(jid)["history"]])
        with self.assertRaises(ApiError) as again:
            e.add_link(f"https://www.tiktok.com/@_/video/{self.NUM}")
        self.assertEqual((again.exception.status, again.exception.message), (409, "That TikTok is already on the board."))

    def test_what_cannot_be_remade_is_refused_in_plain_words(self):
        for d, says in ((None, "would not show"), (self.found(picture=False), "photo post"), (self.found(seconds=None), "photo post"),
                        (self.found(seconds=600.0), "10 minutes long")):
            e = self.engine_with(d)
            with self.assertRaises(ApiError) as c:
                e.add_link(self.LINK)
            self.assertEqual(c.exception.status, 400)
            self.assertIn(says, c.exception.message)
            self.assertEqual(e.state()["jobs"], [])
        e = self.engine_with(self.found())
        with self.assertRaises(ApiError) as c:
            e.add_link("https://www.tiktok.com/@someone")
        self.assertIn("not a video", c.exception.message)
        self.assertEqual(self.asked, [])

    def test_the_breakdown_hands_the_model_the_file_and_the_clip_check_too(self):
        from unittest import mock
        from engine import breakdown
        sent: list[tuple] = []

        def ask_model(model, video_id, url=None):
            sent.append(("model", video_id, url))
            return {"text": "not json", "cost": 0.003, "tokens_in": 10, "tokens_out": 5}
        with mock.patch.object(breakdown.tiktok, "for_model", lambda vid, folder, channel="": ("data:video/mp4;base64,AAAA", 65.2)), \
                mock.patch.object(breakdown, "ask_model", ask_model), mock.patch.object(breakdown.openrouter, "key", lambda: "k"), \
                mock.patch.object(breakdown, "video_seconds", lambda v: self.fail("a TikTok has no YouTube page")):
            r = breakdown.run(self.VID, "m")
        self.assertEqual(sent, [("model", self.VID, "data:video/mp4;base64,AAAA")])
        self.assertEqual((r["real_seconds"], r["breakdown"], r["cost"]), (65.2, None, 0.003))
        body = {}
        with mock.patch.object(breakdown.openrouter, "chat", lambda b: body.update(b) or {}):
            breakdown.ask_clips("m", self.VID, [{"start": 0, "end": 1, "text": "x"}], "data:video/mp4;base64,AAAA")
        self.assertEqual(body["messages"][0]["content"][1]["video_url"]["url"], "data:video/mp4;base64,AAAA")
        with mock.patch.object(breakdown.tiktok, "for_model", mock.Mock(side_effect=tiktok.TikTokError("The TikTok could not be downloaded.", retry=False))), \
                mock.patch.object(breakdown.openrouter, "key", lambda: "k"):
            with self.assertRaises(breakdown.BreakdownError) as c:
                breakdown.run(self.VID, "m")
        self.assertEqual((str(c.exception), c.exception.retry), ("The TikTok could not be downloaded.", False))


class OverHttp(Harness):
    def setUp(self) -> None:
        super().setUp()
        self.f = simple(2)
        self.eng.topic_tools = self.f.tools()
        for c in self.eng.state()["channels"]:
            self.eng.set_channel_enabled(c["id"], False)

    def test_post_topics_validates_starts_and_refuses_a_second(self):
        for body in ({}, {"topic": ""}, {"topic": "   "}, {"topic": 5}, {"topic": "x" * 121}, {"topic": "a\u0000b"}, {"topic": "https://youtu.be/abc"}):
            s, data, _ = self.call("POST", "/api/topics", body)
            self.assertEqual((s, list(data)), (400, ["error"]), body)
        self.assertEqual(self.f.searched, [])
        self.assertEqual(self.call("POST", "/api/topics", {"topic": TOPIC}, token="nope")[0], 401)
        self.assertEqual(self.call("GET", "/api/topics")[0], 405)
        self.f.gate.clear()
        s, st, _ = self.call("POST", "/api/topics", {"topic": TOPIC})
        self.assertEqual(s, 200)
        self.assertEqual((st["research"]["busy"], st["research"]["text"], st["running"]), (True, f"Researching: {TOPIC}", False))
        s, data, _ = self.call("POST", "/api/topics", {"topic": "GTA 6"})
        self.assertEqual((s, data), (409, {"error": f"Still researching {TOPIC}. Wait for it to finish, then try again."}))
        self.f.gate.set()
        wait_until(lambda: not self.eng.state()["research"]["busy"], msg="search finished")
        st = self.call("GET", "/api/state")[1]
        self.assertEqual((st["research"]["text"], st["running"]), (f"2 Shorts found for {TOPIC}", False))
        self.assertEqual(set(st["jobs"][0]), {"id", "title", "channel", "multiple", "views", "topic", "stage", "progress", "status", "note", "url", "edit_state", "retry", "tries", "source_seconds", "manual", "under_floor", "qc", "made", "compare_missing", "published", "idea", "idea_from"})
        s, st, _ = self.call("POST", f"/api/jobs/{st['jobs'][0]['id']}/action", {"action": "pick"})
        self.assertEqual((s, st["jobs"][0]["status"], st["jobs"][0]["stage"], st["running"]), (200, "queued", 1, False))
