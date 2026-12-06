"""Fixes from the code review: a bought take survives a flaky download, the token stays out of the error log,
an id too large to exist is a 404, and a channel handle in any alphabet can be checked.

Nothing here runs the Higgsfield tool or touches the network: the tool call and the download are faked.
"""
from __future__ import annotations

import http.client
import socket
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from engine import scan, voice
from engine.scheduler import normalise_handle
from engine.voice import VoiceError

from .helpers import TOKEN, Harness, quiet

AUDIO = b"ID3" + b"x" * 500
BIG = "99999999999999999999999"  # more than SQLite can hold in an integer


class Reply:
    """What urlopen hands back: a body, usable in a `with`."""

    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self) -> "Reply":
        return self

    def __exit__(self, *a: object) -> None:
        return None

    def read(self, n: int = -1) -> bytes:
        return self.body


class BoughtOnce(voice.Higgsfield):
    """The real service object with the tool call faked: every `generate create` is one paid take."""

    download_pause = 0.0
    trim_blip = False  # the "audio" here is not real audio

    def __init__(self) -> None:
        super().__init__()
        self.bought = 0
        self.quoted = 0

    def _run(self, args, timeout):
        if args[:2] == ["generate", "cost"]:
            self.quoted += 1
            return {"credits": 0.2}
        self.bought += 1
        return [{"status": "completed", "result_url": "https://cdn.example.invalid/take.mp3"}]


class TakeDownload(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.dest = Path(self.dir.name) / "a" / "take.mp3"
        self.svc = BoughtOnce()

    def download(self, outcomes):
        """Run generate() with the download answering from `outcomes` in turn. Returns how many times it was tried."""
        seq = list(outcomes)
        tried = []

        def urlopen(req, timeout=None):
            tried.append(req.full_url)
            o = seq.pop(0)
            if isinstance(o, Exception):
                raise o
            return Reply(o)

        with mock.patch.object(voice.urllib.request, "urlopen", urlopen):
            try:
                self.svc.generate("Hello there.", self.dest)
            finally:
                self.tried = len(tried)

    def test_a_download_that_fails_once_is_tried_again_without_buying_the_take_twice(self):
        self.download([OSError("connection reset"), AUDIO])
        self.assertEqual((self.svc.bought, self.tried), (1, 2))
        self.assertEqual(self.dest.read_bytes(), AUDIO)
        self.assertFalse(self.dest.with_suffix(".mp3.part").exists())

    def test_a_download_cut_off_part_way_is_tried_again(self):
        self.download([http.client.IncompleteRead(b"ID3", 500), TimeoutError(), AUDIO])
        self.assertEqual((self.svc.bought, self.tried), (1, 3))
        self.assertEqual(self.dest.read_bytes(), AUDIO)

    def test_after_three_failed_downloads_it_says_the_take_was_bought(self):
        with self.assertRaises(VoiceError) as cm:
            self.download([OSError("reset"), http.client.IncompleteRead(b"", 9), http.client.RemoteDisconnected("gone"), AUDIO])
        self.assertEqual((self.svc.bought, self.tried), (1, 3))
        self.assertIn("was bought", str(cm.exception))
        self.assertIn("could not be downloaded", str(cm.exception))
        self.assertNotIn("second time", str(cm.exception), "trying again no longer buys it again")
        self.assertIsInstance(cm.exception, voice.TakeNotDownloaded)
        self.assertEqual(cm.exception.url, "https://cdn.example.invalid/take.mp3", "the address is handed back so the take can be fetched later")
        self.assertFalse(self.dest.exists())

    def gone(self):
        return urllib.error.HTTPError("https://cdn.example.invalid/take.mp3", 404, "Not Found", None, None)

    def resume(self, outcomes):
        """Run voice.take() for a chunk whose last take was paid for but never arrived."""
        seq = list(outcomes)
        self.tried, self.reserved = [], []

        def urlopen(req, timeout=None):
            self.tried.append(req.full_url)
            o = seq.pop(0)
            if isinstance(o, Exception):
                raise o
            return Reply(o)

        with mock.patch.object(voice.urllib.request, "urlopen", urlopen):
            return voice.take(self.svc, "Hello there.", self.dest, self.reserved.append, measure=lambda p: 4.0, resume_url="https://cdn.example.invalid/old.mp3")

    def test_the_next_attempt_fetches_the_paid_take_first_and_buys_nothing(self):
        r = self.resume([OSError("reset"), AUDIO])
        self.assertEqual((self.svc.bought, self.svc.quoted, self.reserved, r["credits"]), (0, 0, [], 0.0))
        self.assertEqual(self.tried, ["https://cdn.example.invalid/old.mp3"] * 2)
        self.assertEqual(self.dest.read_bytes(), AUDIO)

    def test_a_take_that_is_gone_is_bought_again(self):
        r = self.resume([self.gone(), self.gone(), self.gone(), AUDIO])
        self.assertEqual((self.svc.bought, self.reserved, r["credits"]), (1, [0.2], 0.2))
        self.assertEqual(self.tried[-1], "https://cdn.example.invalid/take.mp3")

    def test_a_connection_error_is_not_a_reason_to_buy_again(self):
        with self.assertRaises(voice.TakeNotDownloaded) as cm:
            self.resume([OSError("reset"), TimeoutError(), OSError("reset"), AUDIO])
        self.assertEqual((self.svc.bought, self.reserved, cm.exception.url, cm.exception.credits), (0, [], "https://cdn.example.invalid/old.mp3", 0.0))

    def test_a_fresh_take_that_cannot_be_downloaded_reports_what_it_cost(self):
        with mock.patch.object(voice.urllib.request, "urlopen", side_effect=OSError("reset")):
            with self.assertRaises(voice.TakeNotDownloaded) as cm:
                voice.take(self.svc, "Hello there.", self.dest, lambda price: None, measure=lambda p: 4.0)
        self.assertEqual((self.svc.bought, cm.exception.credits), (1, 0.2))

    def test_it_waits_between_tries(self):
        self.svc.download_pause = 0.5
        with mock.patch.object(voice.time, "sleep") as sleep:
            self.download([OSError("reset"), OSError("reset"), AUDIO])
        self.assertEqual([c.args for c in sleep.call_args_list], [(0.5,), (0.5,)])

    def test_a_first_time_download_is_unchanged(self):
        with mock.patch.object(voice.time, "sleep") as sleep:
            self.download([AUDIO])
        self.assertEqual((self.svc.bought, self.tried, sleep.call_count), (1, 1, 0))
        self.assertEqual(self.dest.read_bytes(), AUDIO)


class ErrorLogAndHugeIds(Harness):
    def setUp(self):
        super().setUp()
        quiet(self.eng)

    def test_an_unexpected_error_never_writes_the_token_to_the_log(self):
        def boom(job_id):
            raise RuntimeError("deliberate failure for this test")

        self.eng.job_detail = boom
        with self.assertLogs("engine.http", level="ERROR") as logs:
            s, body, _ = self.call("GET", f"/api/jobs/1?token={TOKEN}&x=1", token=None)
        self.assertEqual(s, 500)
        self.assertEqual(list(body), ["error"])
        text = "\n".join(logs.output)
        self.assertIn("/api/jobs/1?token=<hidden>&x=1", text)
        self.assertNotIn("token=" + TOKEN, text)

    def test_the_request_line_and_the_error_line_hide_the_token_the_same_way(self):
        from engine import api
        self.assertEqual(api.hide_token("GET /api/events?token=abc123 HTTP/1.1"), "GET /api/events?token=<hidden> HTTP/1.1")
        self.assertEqual(api.hide_token("/a?x=1&token=abc&y=2"), "/a?x=1&token=<hidden>&y=2")
        self.assertEqual(api.hide_token("/api/state"), "/api/state")

    def test_an_id_too_large_to_exist_is_a_plain_404_on_every_route(self):
        routes = [("GET", f"/api/jobs/{BIG}", None), ("POST", f"/api/jobs/{BIG}/action", {"action": "pick"}),
                  ("POST", f"/api/jobs/{BIG}/script", {"text": "x"}), ("GET", f"/api/jobs/{BIG}/chunks/0/audio", None),
                  ("GET", f"/api/jobs/{BIG}/master/audio", None), ("GET", f"/api/jobs/{BIG}/video", None),
                  ("GET", f"/api/jobs/1/chunks/{BIG}/audio", None),
                  ("POST", f"/api/channels/{BIG}", {"enabled": True}), ("DELETE", f"/api/channels/{BIG}", None)]
        with self.assertNoLogs("engine.http", level="ERROR"):
            for method, path, body in routes:
                s, data, _ = self.call(method, path, body)
                self.assertEqual(s, 404, f"{method} {path}")
                self.assertEqual(list(data), ["error"])
        self.assertEqual(self.call("GET", f"/api/jobs/{2 ** 63 - 1}")[0], 404, "the largest id the database can hold is still just unknown")
        self.assertEqual(self.call("DELETE", f"/api/jobs/{BIG}")[0], 405, "the method rule is not changed by the id")


class HandleInAnyAlphabet(unittest.TestCase):
    HANDLE = "@ゲーム"  # three katakana letters
    PAGE = ('<link rel="canonical" href="https://www.youtube.com/channel/UC' + "a" * 22 + '">'
            '<meta property="og:title" content="Game &amp; Co">').encode("utf-8")

    def test_the_handle_is_accepted_when_added(self):
        self.assertEqual(normalise_handle("https://www.youtube.com/@%E3%82%B2%E3%83%BC%E3%83%A0"), self.HANDLE)

    def test_the_channel_page_is_asked_for_with_the_handle_percent_encoded(self):
        asked = []

        def urlopen(req, timeout=None):
            asked.append(req.full_url)
            return Reply(self.PAGE)

        with mock.patch.object(scan.urllib.request, "urlopen", urlopen):
            self.assertEqual(scan.resolve_handle(self.HANDLE), ("UC" + "a" * 22, "Game & Co"))
        self.assertEqual(asked, ["https://www.youtube.com/@%E3%82%B2%E3%83%BC%E3%83%A0"])
        asked[0].encode("ascii")  # what the HTTP layer does to the address; it must not raise
        with mock.patch.object(scan.urllib.request, "urlopen", urlopen):
            scan.resolve_handle("@Plain_Name-1.x")
        self.assertEqual(asked[1], "https://www.youtube.com/@Plain_Name-1.x", "an ordinary handle is sent as it is")

    def test_with_no_connection_the_check_fails_in_plain_words_not_with_a_crash(self):
        # The real urlopen, with the socket layer refusing: before the fix the address itself blew up first.
        with mock.patch.object(socket, "create_connection", side_effect=OSError("no network in tests")), \
                mock.patch.object(scan.urllib.request, "getproxies", return_value={}):
            with self.assertRaises(scan.ScanError) as cm:
                scan.check_channel(self.HANDLE, None)
        self.assertEqual(str(cm.exception), "Could not reach YouTube.")

    def test_any_other_failure_while_fetching_is_a_scan_error(self):
        for problem in (UnicodeEncodeError("ascii", "ゲ", 0, 1, "ordinal not in range(128)"), http.client.InvalidURL("bad address"),
                        http.client.IncompleteRead(b"<html", 100), ValueError("unknown url type")):
            with mock.patch.object(scan.urllib.request, "urlopen", side_effect=problem):
                with self.assertRaises(scan.ScanError) as cm:
                    scan.resolve_handle(self.HANDLE)
            self.assertEqual(str(cm.exception), "Could not reach YouTube.", type(problem).__name__)


if __name__ == "__main__":
    unittest.main()
