"""The real Voice stage: chunking, the quote-first purchase with its limits, the clip check, and the worker in the engine.

Nothing here runs the Higgsfield tool or spends a credit: the engine is given a fake voice service.
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path

from engine import breakdown, voice
from engine.stages import real_voice
from engine.errors import ApiError
from engine.voice import VoiceError

from .helpers import EngineCase, FakeVoice, Gauge, Harness, instrumented_stages, jobs_by, quiet, wait_until
from .test_breakdown import reply

SCRIPT = "This game just slipped again.\n\nThe studio now says it needs until next year.\n\nIs it still worth waiting for? Let me know."


class Chunking(unittest.TestCase):
    def test_one_chunk_per_beat_and_long_beats_split_between_sentences(self):
        self.assertEqual(len(voice.split_for_voice(SCRIPT)), 3)
        long = " ".join(["This sentence has exactly seven words here."] * 20)  # 140 words
        parts = voice.split_for_voice("Short hook.\n\n" + long)
        self.assertEqual(parts[0], "Short hook.")
        self.assertTrue(all(len(p.split()) <= voice.MAX_CHUNK_WORDS for p in parts))
        self.assertTrue(all(p.endswith(".") for p in parts), "never cut inside a sentence")
        self.assertEqual(" ".join(parts[1:]), long, "no word lost or reordered")
        self.assertEqual(voice.split_for_voice("  \n\n "), [])

    def test_clip_check(self):
        text = "one two three four five six seven eight nine ten eleven"
        self.assertTrue(voice.clipped(text, 1.0))
        self.assertFalse(voice.clipped(text, 4.0))
        self.assertFalse(voice.clipped(text, None), "no measurement, no verdict")
        self.assertFalse(voice.clipped("Yes.", 0.3), "too few words to judge")

    def test_tool_errors_become_plain_sentences(self):
        self.assertEqual(voice._plain("Error: 401 Unauthorized"), "The Higgsfield sign-in has expired. Run: higgsfield auth login")
        self.assertEqual(voice._plain("insufficient credits"), "The Higgsfield account is out of credits.")
        self.assertEqual(voice._plain("\nsomething odd happened\nmore"), "Higgsfield refused the request. something odd happened")


class Purchase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.dest = Path(self.dir.name) / "a" / "take.mp3"
        self.reserved: list[float] = []

    def take(self, service, lengths, text="one two three four five six seven eight nine ten", reserve=None):
        seq = list(lengths)
        return voice.take(service, text, self.dest, reserve or self.reserved.append, measure=lambda p: seq.pop(0))

    def test_quote_then_buy_then_measure(self):
        s = FakeVoice(price=0.3)
        self.assertEqual(self.take(s, [4.0]), {"credits": 0.3, "seconds": 4.0, "note": "", "file": self.dest, "trimmed": None})
        self.assertEqual((len(s.quoted), len(s.made), self.reserved), (1, 1, [0.3]))
        self.assertTrue(self.dest.is_file())

    def test_a_quote_over_the_ceiling_spends_nothing(self):
        s = FakeVoice(price=voice.CHUNK_CEILING + 0.5)
        with self.assertRaises(VoiceError) as cm:
            self.take(s, [4.0])
        self.assertIn("above the 2 credit ceiling. Nothing was spent", str(cm.exception))
        self.assertEqual((s.made, self.reserved), ([], []))

    def test_a_clipped_take_is_bought_once_more_then_flagged(self):
        s = FakeVoice(price=0.2)
        self.assertEqual(self.take(s, [1.0, 4.0]), {"credits": 0.4, "seconds": 4.0, "note": "", "file": self.dest, "trimmed": None})
        s2 = FakeVoice(price=0.2)
        r = self.take(s2, [1.0, 1.2])
        self.assertEqual((r["credits"], len(s2.made)), (0.4, 2))
        self.assertEqual(r["note"], "Sounds cut short: 1.2 s for 10 words. Listen, then regenerate if needed.")

    def test_when_the_retry_cannot_be_bought_the_first_take_is_kept_and_flagged(self):
        s = FakeVoice(price=0.2)
        calls = []

        def reserve(price):
            calls.append(price)
            if len(calls) == 2:
                raise VoiceError("Today's voice budget is used up.")

        r = self.take(s, [1.0], reserve=reserve)
        self.assertEqual((r["credits"], len(s.made)), (0.2, 1))
        self.assertTrue(r["note"].startswith("Sounds cut short"))


class VoiceCase(EngineCase):
    def start(self, service=None, **kw):
        self.svc = service or FakeVoice()
        stages = [replace(s, work=real_voice) if s.key == "voice" else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        e = self.engine(stages=stages, voice_service=self.svc, **kw)
        quiet(e)
        return e

    def job(self, e, real=True, **kw):
        fields = dict(title="Real Short", channel="Moxsy", multiple=3.0, stage=3, status="queued", script=SCRIPT, video_id="abc123XYZ_-")
        fields.update(kw)
        jid = e.create_job(**fields)
        if real:
            with e.cond:
                e.store.update_job(jid, breakdown=breakdown.parse(json.dumps(reply())))
        return jid

    @staticmethod
    def lines(e, jid):
        return [h["text"] for h in e.job_detail(jid)["history"]]


class VoiceWorker(VoiceCase):
    def test_every_chunk_is_voiced_saved_and_paid_for(self):
        e = self.start()
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] >= 4, msg="job past Voice")
        d = e.job_detail(jid)
        self.assertEqual([(c["status"], c["take"], c["audio"], c["note"]) for c in d["chunks"]], [("ready", 1, True, "")] * 3)
        self.assertEqual((d["credits"], d["voice"].split(". ")[0]), (0.6, "Fake voice"))
        self.assertEqual(self.svc.made, voice.split_for_voice(SCRIPT))
        self.assertIn("Voiced 3 chunks, 0.6 credits this run", self.lines(e, jid))
        files = sorted(p.name for p in (Path(self.dir) / "audio" / f"job{jid}").iterdir())
        self.assertEqual(files, ["chunk01_take1.mp3", "chunk02_take1.mp3", "chunk03_take1.mp3"])
        self.assertEqual(e.state()["spend"], {"today": 0.6, "cap": 25.0})
        wait_until(lambda: e.state()["credits"] == 99.4, msg="balance refreshed after spending")
        self.assertEqual(e.chunk_audio(jid, 1).read_bytes(), b"ID3fake-audio:The studio now says it needs until next year.")

    def test_the_daily_cap_stops_the_job_and_raising_it_lets_retry_finish_without_paying_twice(self):
        e = self.start(FakeVoice(price=2.0))
        e.set_credit_cap(5)
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="job stuck at the cap")
        self.assertEqual(jobs_by(e)[jid]["note"], "Chunk 3: Today's voice budget is used up: 4 of 5 credits spent and this take costs 2. "
                                                  "Raise the cap in the top bar, or carry on tomorrow.")
        self.assertEqual([c["status"] for c in e.job_detail(jid)["chunks"]], ["ready", "ready", "pending"])
        self.assertEqual(len(self.svc.made), 2)
        e.set_credit_cap(10)
        e.job_action(jid, "retry")
        wait_until(lambda: jobs_by(e)[jid]["stage"] >= 4, msg="job past Voice")
        self.assertEqual(len(self.svc.made), 3, "the chunks already voiced are not bought again")
        self.assertEqual(e.state()["spend"]["today"], 6.0)

    def test_a_new_day_resets_the_spend(self):
        e = self.start(FakeVoice(price=3.0))
        e.set_credit_cap(5)
        e._reserve_credits(3.0)
        with self.assertRaises(VoiceError):
            e._reserve_credits(3.0)
        e.today_fn = lambda: "2099-01-01"
        self.assertEqual(e.state()["spend"]["today"], 0.0)
        e._reserve_credits(3.0)

    def test_an_expired_sign_in_sticks_the_job_in_plain_words(self):
        svc = FakeVoice()
        svc.error = VoiceError("The Higgsfield sign-in has expired. Run: higgsfield auth login")
        e = self.start(svc)
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="job stuck")
        self.assertEqual(jobs_by(e)[jid]["note"], "Chunk 1: The Higgsfield sign-in has expired. Run: higgsfield auth login")
        self.assertEqual(e.job_detail(jid)["chunks"][0]["status"], "pending")

    def test_regenerate_buys_a_new_take_and_keeps_the_old_file(self):
        e = self.start()
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] >= 4, msg="job past Voice")
        e.set_running(False)
        e.job_action(jid, "regen_chunk", 1)
        wait_until(lambda: e.job_detail(jid)["chunks"][1]["take"] == 2 and e.job_detail(jid)["chunks"][1]["status"] == "ready", msg="take 2")
        folder = Path(self.dir) / "audio" / f"job{jid}"
        self.assertTrue((folder / "chunk02_take1.mp3").is_file() and (folder / "chunk02_take2.mp3").is_file())
        self.assertEqual(e.job_detail(jid)["credits"], 0.8)
        self.assertIn("Chunk 2 ready (take 2), 0.2 credits", self.lines(e, jid))

    def test_a_failed_regenerate_keeps_the_old_take_and_says_why(self):
        e = self.start()
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] >= 4, msg="job past Voice")
        self.svc.error = VoiceError("The Higgsfield account is out of credits.")
        e.job_action(jid, "regen_chunk", 0)
        wait_until(lambda: e.job_detail(jid)["chunks"][0]["note"], msg="the reason on the chunk")
        c = e.job_detail(jid)["chunks"][0]
        self.assertEqual((c["status"], c["take"], c["audio"], c["note"]), ("ready", 1, True, "The Higgsfield account is out of credits."))
        self.assertEqual(e.chunk_audio(jid, 0).name, "chunk01_take1.mp3")

    def test_removing_a_job_deletes_its_audio(self):
        e = self.start()
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] >= 4, msg="job past Voice")
        folder = Path(self.dir) / "audio" / f"job{jid}"
        self.assertTrue(folder.is_dir())
        e.job_action(jid, "remove")
        self.assertFalse(folder.exists())

    def test_a_sample_job_gets_the_pretend_voice_and_costs_nothing(self):
        e = self.start()
        jid = self.job(e, real=False)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] >= 4, msg="job past Voice")
        d = e.job_detail(jid)
        self.assertEqual((self.svc.made, d["credits"], d["voice"]), ([], 0.0, "Pretend voice (sample job)"))
        self.assertFalse(any(c["audio"] for c in d["chunks"]))


class GatedVoice(FakeVoice):
    """A voice service whose takes wait at a gate, so a test can act while a purchase is in flight."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.gate = threading.Event()
        self.gate.set()
        self.started: list[str] = []

    def generate(self, text, dest):
        self.started.append(text)
        self.gate.wait(30)
        super().generate(text, dest)


class OnePurchaseAtATime(VoiceCase):
    """One chunk of one job can never have two purchases in flight, whoever asks."""

    TEXTS = voice.split_for_voice(SCRIPT)

    def start(self, **kw):
        e = super().start(GatedVoice(), **kw)
        self.addCleanup(self.svc.gate.set)
        return e

    def voiced(self, e, ready: int, **kw) -> int:
        """A real job whose first `ready` chunks have a finished take on disk."""
        jid = self.job(e, **kw)
        with e.cond:
            e.store.replace_chunks(jid, self.TEXTS)
            for i in range(ready):
                rel = Path("audio") / f"job{jid}" / f"chunk{i + 1:02d}_take1.mp3"
                (Path(self.dir) / rel).parent.mkdir(parents=True, exist_ok=True)
                (Path(self.dir) / rel).write_bytes(b"ID3first-take")
                e.store.update_chunk(jid, i, status="ready", progress=100, take=1, file=rel.as_posix())
        return jid

    def test_regenerate_then_retry_on_a_stuck_voice_job_buys_the_chunk_once(self):
        e = self.start()
        jid = self.voiced(e, ready=1, status="stuck")
        self.svc.gate.clear()
        e.job_action(jid, "regen_chunk", 0)  # the user regenerates the finished chunk 1 ...
        wait_until(lambda: self.svc.started == self.TEXTS[:1], msg="the regeneration to be at Higgsfield")
        e.set_running(True)
        e.job_action(jid, "retry")           # ... and presses Retry while it is still generating
        wait_until(lambda: jobs_by(e)[jid]["status"] == "working", msg="the Voice worker to start")
        time.sleep(0.4)
        self.assertEqual(self.svc.started, self.TEXTS[:1], "the worker waits for the take in flight instead of buying the chunk again")
        self.svc.gate.set()
        wait_until(lambda: jobs_by(e)[jid]["stage"] >= 4, msg="job past Voice")
        self.assertEqual(self.svc.made, self.TEXTS, "chunk 1 once (the regeneration), then chunks 2 and 3")
        d = e.job_detail(jid)
        self.assertEqual([(c["status"], c["take"]) for c in d["chunks"]], [("ready", 2), ("ready", 1), ("ready", 1)])
        self.assertEqual((d["credits"], e.state()["spend"]["today"]), (0.6, 0.6))
        self.assertEqual(sorted(p.name for p in (Path(self.dir) / "audio" / f"job{jid}").iterdir()),
                         ["chunk01_take1.mp3", "chunk01_take2.mp3", "chunk02_take1.mp3", "chunk03_take1.mp3"])

    def test_two_askers_for_the_same_unvoiced_chunk_make_one_purchase(self):
        e = self.start()
        jid = self.voiced(e, ready=0, status="stuck")
        self.svc.gate.clear()
        got: list = []
        threads = [threading.Thread(target=lambda: got.append(e.voice_take(jid, 0)), daemon=True) for _ in range(2)]
        threads[0].start()
        wait_until(lambda: self.svc.started, msg="the first purchase to be in flight")
        threads[1].start()
        time.sleep(0.3)
        self.assertEqual(len(self.svc.started), 1)
        self.svc.gate.set()
        for t in threads:
            t.join(10)
        self.assertEqual((len(self.svc.made), sorted(r["credits"] for r in got)), (1, [0.0, 0.2]), "the second asker is handed the finished take")
        self.assertEqual(e.job_detail(jid)["chunks"][0]["take"], 1)
        self.assertEqual(e.job_detail(jid)["credits"], 0.2)

    def test_an_approved_short_cannot_buy_a_new_take(self):
        e = self.start()
        jid = self.voiced(e, ready=3, stage=8, status="done")
        with self.assertRaises(ApiError) as cm:
            e.job_action(jid, "regen_chunk", 1)
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(e.job_detail(jid)["chunks"][1]["take"], 1, "nothing was bought")

    def test_a_chunk_cannot_be_regenerated_twice_at_once(self):
        e = self.start()
        jid = self.voiced(e, ready=3, stage=5, status="waiting")
        self.svc.gate.clear()
        e.job_action(jid, "regen_chunk", 1)
        with self.assertRaises(ApiError) as cm:
            e.job_action(jid, "regen_chunk", 1)
        self.assertEqual((cm.exception.status, cm.exception.message), (409, "That chunk is still being generated."))
        self.svc.gate.set()
        wait_until(lambda: e.job_detail(jid)["chunks"][1]["take"] == 2, msg="take 2")
        self.assertEqual(len(self.svc.made), 1)

    def test_removing_a_job_while_its_take_is_in_flight_leaves_no_folder_behind(self):
        e = self.start()
        jid = self.voiced(e, ready=0)
        folder = Path(self.dir) / "audio" / f"job{jid}"
        self.svc.gate.clear()
        e.set_running(True)
        wait_until(lambda: self.svc.started, msg="a take in flight")
        e.job_action(jid, "remove")
        self.svc.gate.set()
        wait_until(lambda: self.svc.made, msg="the take to land")
        wait_until(lambda: not e._workers, msg="the worker to end")
        self.assertFalse(folder.exists(), "the audio that arrived after the job was removed is deleted too")

    def test_a_stop_waits_for_a_purchase_in_flight_and_records_it(self):
        e = self.start()
        jid = self.voiced(e, ready=3, stage=5, status="waiting")
        self.svc.gate.clear()
        e.job_action(jid, "regen_chunk", 1)
        wait_until(lambda: self.svc.started, msg="the purchase to be in flight")
        threading.Timer(0.6, self.svc.gate.set).start()
        t0 = time.monotonic()
        e.stop()
        self.assertGreaterEqual(time.monotonic() - t0, 0.5, "the stop waited for the take that was already paid for")
        again = self.engine(start=False, voice_service=FakeVoice())
        d = again.job_detail(jid)
        self.assertEqual((d["chunks"][1]["status"], d["chunks"][1]["take"], d["chunks"][1]["note"], d["credits"]), ("ready", 2, "", 0.2))

    def test_a_stop_does_not_wait_for_ever_and_nothing_is_bought_again_at_the_next_start(self):
        e = self.start()
        e.purchase_grace = 0.3
        jid = self.voiced(e, ready=3, stage=5, status="waiting")
        with e.cond:
            e.store.update_chunk(jid, 2, file="audio/gone.mp3")  # a take whose file has since been lost
        self.svc.gate.clear()
        e.job_action(jid, "regen_chunk", 1)
        e.job_action(jid, "regen_chunk", 2)
        wait_until(lambda: len(self.svc.started) == 2, msg="both purchases to be in flight")
        t0 = time.monotonic()
        e.stop()
        self.assertLess(time.monotonic() - t0, 3.0)
        svc = FakeVoice()
        again = self.engine(voice_service=svc)  # started, as the app does
        time.sleep(0.4)
        d = again.job_detail(jid)
        self.assertEqual((svc.made, svc.quoted, again.state()["running"]), ([], [], False), "a restart spends nothing: Start is off and nobody asked")
        why = "Regeneration was interrupted. Press Regenerate to try again."
        self.assertEqual([(c["status"], c["take"], c["note"]) for c in d["chunks"]], [("ready", 1, ""), ("ready", 1, why), ("pending", 1, why)],
                         "back to the take it had; a chunk whose take file is gone waits to be voiced")
        again.job_action(jid, "regen_chunk", 2)  # the note's advice works for both
        again.job_action(jid, "regen_chunk", 1)
        wait_until(lambda: [c["take"] for c in again.job_detail(jid)["chunks"]] == [1, 2, 2], msg="both regenerated on request")
        self.assertEqual(again.job_detail(jid)["chunks"][1]["note"], "")


class LossyVoice(FakeVoice):
    """Makes (and bills) each take at Higgsfield, but the audio only arrives when the line is up."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.billed = 0
        self.line_up = False
        self.gone = False
        self.fetched: list[str] = []

    def generate(self, text, dest):
        self.billed += 1
        url = f"https://cdn.example.invalid/take{self.billed}.mp3"
        if not self.line_up:
            raise voice.TakeNotDownloaded(url)
        super().generate(text, dest)

    def fetch(self, url, dest):
        self.fetched.append(url)
        if self.gone:
            raise voice.TakeGone("The take is no longer at Higgsfield.")
        if not self.line_up:
            raise voice.TakeNotDownloaded(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"ID3fetched:" + url.encode())


class PaidButNotDownloaded(VoiceCase):
    ONE = "Only beat here now."

    def stuck(self):
        self.svc = LossyVoice()
        e = self.start(self.svc, tries=1)  # one try: what Retry does with a take that is paid for is the subject here
        jid = self.job(e, script=self.ONE)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="job stuck on the download")
        self.assertIn("could not be downloaded", jobs_by(e)[jid]["note"])
        self.assertEqual((self.svc.billed, e.job_detail(jid)["credits"], e.state()["spend"]["today"]), (1, 0.2, 0.2), "the take is paid for and counted")
        return e, jid

    def test_retry_fetches_the_take_already_paid_for_instead_of_buying_it_again(self):
        e, jid = self.stuck()
        self.svc.line_up = True
        e.job_action(jid, "retry")
        wait_until(lambda: jobs_by(e)[jid]["stage"] >= 4, msg="job past Voice")
        self.assertEqual((self.svc.billed, self.svc.fetched), (1, ["https://cdn.example.invalid/take1.mp3"]))
        d = e.job_detail(jid)
        self.assertEqual((d["credits"], e.state()["spend"]["today"]), (0.2, 0.2), "credits are recorded once")
        self.assertEqual((d["chunks"][0]["status"], d["chunks"][0]["take"]), ("ready", 1))
        self.assertEqual(e.chunk_audio(jid, 0).read_bytes(), b"ID3fetched:https://cdn.example.invalid/take1.mp3")

    def test_while_the_line_is_still_down_retry_buys_nothing(self):
        e, jid = self.stuck()
        e.job_action(jid, "retry")
        wait_until(lambda: len(self.svc.fetched) == 1 and jobs_by(e)[jid]["status"] == "stuck", msg="stuck again")
        self.assertEqual((self.svc.billed, e.job_detail(jid)["credits"]), (1, 0.2))

    def test_the_address_survives_a_restart(self):
        e, jid = self.stuck()
        e.stop()
        self.svc.line_up = True
        again = self.start(self.svc)
        again.job_action(jid, "retry")
        again.set_running(True)
        wait_until(lambda: jobs_by(again)[jid]["stage"] >= 4, msg="job past Voice")
        self.assertEqual((self.svc.billed, len(self.svc.fetched)), (1, 1))

    def test_only_a_take_that_is_gone_from_higgsfield_is_bought_again(self):
        e, jid = self.stuck()
        self.svc.line_up = self.svc.gone = True
        e.job_action(jid, "retry")
        wait_until(lambda: jobs_by(e)[jid]["stage"] >= 4, msg="job past Voice")
        self.assertEqual((self.svc.billed, len(self.svc.fetched), e.job_detail(jid)["credits"]), (2, 1, 0.4))
        self.svc.gone = False
        e.job_action(jid, "regen_chunk", 0)
        wait_until(lambda: e.job_detail(jid)["chunks"][0]["take"] == 2, msg="take 2")
        self.assertEqual((self.svc.billed, len(self.svc.fetched)), (3, 1), "a used address is forgotten")


class AudioOverHttp(Harness):
    def test_audio_is_served_with_a_token_and_missing_audio_is_404(self):
        quiet(self.eng)
        jid = self.eng.create_job(title="A", channel="x", multiple=2.0, stage=4, status="queued", script=SCRIPT)
        with self.eng.cond:
            self.eng.store.update_job(jid, breakdown=breakdown.parse(json.dumps(reply())))
            self.eng.store.replace_chunks(jid, voice.split_for_voice(SCRIPT))
        self.assertIsNotNone(self.eng.voice_take(jid, 0))
        import http.client
        for path, want in ((f"/api/jobs/{jid}/chunks/0/audio?token=secret&take=1", 200), (f"/api/jobs/{jid}/chunks/0/audio", 401),
                           (f"/api/jobs/{jid}/chunks/1/audio?token=secret", 404), ("/api/jobs/999/chunks/0/audio?token=secret", 404)):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.request("GET", path)
            r = conn.getresponse()
            body = r.read()
            conn.close()
            self.assertEqual(r.status, want, path)
            if want == 200:
                self.assertEqual((r.getheader("Content-Type"), body), ("audio/mpeg", b"ID3fake-audio:This game just slipped again."))

    def test_the_cap_setting_is_validated_and_saved(self):
        quiet(self.eng)
        self.assertEqual(self.call("POST", "/api/settings", {"credit_cap": 20})[1]["spend"], {"today": 0.0, "cap": 20.0})
        for bad in (0, 4.9, 201, "15", None, True):
            self.assertEqual(self.call("POST", "/api/settings", {"credit_cap": bad})[0], 400, bad)
        self.eng.stop()
        self.assertEqual(self.engine(start=False).state()["spend"]["cap"], 20.0)
