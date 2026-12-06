"""The local cloned voice: the worker's talk, the service, its checks, its place in the engine and its settings.

No model is ever started here: the workers are `fake_worker.py`, run by this Python, which answers from a plan.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from engine import breakdown, localvoice, procs, rewrite, trace, voice
from engine.errors import ApiError, EngineStopping
from engine.localvoice import LocalVoice, Worker, WorkerError
from engine.scheduler import Engine
from engine.stages import real_voice
from engine.voice import VoiceError

from .helpers import EngineCase, Gauge, Harness, instrumented_stages, jobs_by, quiet, wait_until
from .test_breakdown import reply

FAKE = str(Path(__file__).with_name("fake_worker.py"))
TEXT = "This game just slipped again, and the studio now says it needs until next year."
SCRIPT = "This game just slipped again.\n\nThe studio now says it needs until next year.\n\nIs it still worth waiting for? Let me know."


class Plans(unittest.TestCase):
    """Makes fake workers and always ends them."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="localvoice-test-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, True))
        self._n = 0

    def worker(self, **plan) -> Worker:
        self._n += 1
        path = self.tmp / f"plan{self._n}.json"
        path.write_text(json.dumps(plan), encoding="utf-8")
        w = Worker("fake", [sys.executable, FAKE, str(path)], start_timeout=plan.pop("start_timeout", 20), idle_seconds=plan.pop("idle", 0))
        self.addCleanup(w.stop)
        return w

    def service(self, say=("ok",), hear=None, **plan) -> LocalVoice:
        """A local voice whose worker follows `say`, and whose listener (when `hear` is given) hears those texts."""
        s = LocalVoice("qwen-python", "whisper-python", tts=self.worker(say=list(say), **plan), ears=self.worker(hear=list(hear)) if hear is not None else None)
        s.use("V09", self.tmp / "V09.pt")
        return s

    def ask(self, w: Worker, timeout: float = 20) -> dict:
        return w.ask({"op": "say", "text": TEXT, "prompt": "p", "out": str(self.tmp / "out.wav"), "max_seconds": 10}, timeout)


class WorkerTalk(Plans):
    def test_it_starts_with_the_first_question_and_is_kept(self):
        w = self.worker()
        self.assertEqual((w.starts, w.alive), (0, False), "nothing runs until a take is asked for")
        first, second = self.ask(w), self.ask(w)
        self.assertTrue(first["ok"] and second["ok"])
        self.assertEqual((w.starts, w.alive), (1, True), "the model is loaded once, not per chunk")
        self.assertNotEqual(first["id"], second["id"])

    def test_a_worker_that_died_is_started_again_once(self):
        w = self.worker(say=["ok", "die", "ok"])
        self.ask(w)
        self.assertTrue(self.ask(w)["ok"], "it died on this take, was started again and asked again")
        self.assertEqual(w.starts, 2)
        twice = self.worker(say=["die", "die", "ok"])
        with self.assertRaises(WorkerError) as c:
            self.ask(twice)
        self.assertEqual((c.exception.kind, twice.starts), ("died", 2), "once, not for ever")

    def test_a_worker_found_dead_between_takes_is_started_again(self):
        w = self.worker()
        self.ask(w)
        w._p.kill()
        w._p.wait()
        self.assertTrue(self.ask(w)["ok"])
        self.assertEqual(w.starts, 2)

    def test_it_is_ended_when_idle_and_comes_back_when_asked(self):
        w = self.worker(idle=0.3)
        self.ask(w)
        wait_until(lambda: not w.alive, timeout=5, msg="the idle worker to be ended")
        self.assertTrue(self.ask(w)["ok"])
        self.assertEqual(w.starts, 2)

    def test_a_take_that_hangs_is_cut_off(self):
        w = self.worker(say=["hang"])
        began = time.monotonic()
        with self.assertRaises(WorkerError) as c:
            self.ask(w, timeout=0.5)
        self.assertEqual(c.exception.kind, "timeout")
        self.assertLess(time.monotonic() - began, 10)
        self.assertFalse(w.alive, "whatever it was doing, it is not left running")
        self.assertEqual(w.starts, 1, "a hung take is not asked for again here: it would hang again")

    def test_a_worker_that_cannot_get_ready_says_why(self):
        w = self.worker(ready={"ready": False, "kind": "model", "error": "not in the cache"})
        with self.assertRaises(WorkerError) as c:
            self.ask(w)
        self.assertEqual((c.exception.kind, c.exception.detail), ("model", "not in the cache"))
        missing = Worker("fake", [str(self.tmp / "no-such-python.exe"), FAKE])
        with self.assertRaises(WorkerError) as c:
            self.ask(missing)
        self.assertEqual(c.exception.kind, "start")

    def test_it_ends_with_the_engine_and_is_refused_afterwards(self):
        group = procs.Group()
        w = self.worker()
        with group.owner(7):
            self.ask(w)
        p = w._p
        group.end_job(7)
        self.assertTrue(w.alive, "it is the engine's, not the job's: removing the job leaves it")
        group.stop()
        self.assertIsNotNone(p.poll(), "a stop ends it like any other child")
        with group.owner(), self.assertRaises(EngineStopping):
            self.ask(w)


class Checks(unittest.TestCase):
    def test_only_what_was_measured_to_go_wrong_is_respelt(self):
        self.assertEqual(localvoice.speakable("Out on Xbox Series X|S and Xbox One."), "Out on Xbox Series X and S and Xbox One.")
        self.assertEqual(localvoice.speakable("Xbox Series X | S"), "Xbox Series X and S")
        same = "It costs $9.99, 40,000 players are in GTA 6, and this is a HUGE deal: Dawn of War 4 & more."
        self.assertEqual(localvoice.speakable(same), same)

    def test_words_are_compared_without_punctuation_case_or_numbers(self):
        m = localvoice.word_match("It costs $9.99 a month, and 40,000 players are ALREADY in.", "it costs nine ninety nine a month and forty thousand players are already in")
        self.assertEqual((m["score"], m["differ"]), (1.0, 0))
        one = localvoice.word_match("The studio confirmed today it needs until 2027.", "The studio confirmed today in needs until 2027.")
        self.assertEqual(one["score"], 1.0, "one word heard differently never fails a take")
        self.assertEqual(localvoice.word_match("", "anything")["score"], 1.0)

    def test_real_takes_pass_and_the_real_gibberish_fails(self):
        asked = "Here's something I've noticed after way too many hours in games like this. The first twenty hours are almost always the best part."
        for heard in ("You you you you you you you you here's here here's here's what you Then fire", "You hear... This point... Lazy!", ""):
            self.assertLess(localvoice.word_match(asked, heard)["score"], localvoice.WORD_MATCH_LOW, heard)
        name = localvoice.word_match("Over on December 1st, Hela of Mice & Magic hands you a frog backpack.", "Over on December 1st, Halo of Mysomagic hands you a frog backpack.")
        self.assertGreaterEqual(name["score"], localvoice.WORD_MATCH_LOW, "a game's name heard another way is not gibberish")
        cut = localvoice.word_match("Hela of Mice & Magic hands you a frog backpack.", "Halo of Mice and Magic hands you a frog back.")
        self.assertEqual(cut["last"], ("backpack", "back"), "a lost last word shows, whatever the score")


class Service(Plans):
    def take(self, s: LocalVoice, text: str = TEXT) -> dict:
        self.reserved: list[float] = []
        return voice.take(s, text, self.tmp / "audio" / "chunk01_take1.wav", self.reserved.append)

    def test_same_face_as_the_paid_service_and_free(self):
        s = self.service(hear=[TEXT])
        self.assertEqual((s.label, s.voice_id, s.quote(TEXT), s.balance(), s.paid, s.uses_gpu), ("Richard · local clone V09", "local:V09", 0.0, None, False, True))
        r = self.take(s)
        self.assertEqual((r["credits"], r["note"], r["trimmed"]), (0.0, "", None))
        self.assertTrue(r["file"].is_file() and r["file"].suffix == ".wav")
        self.assertAlmostEqual(r["seconds"], 0.3 * len(TEXT.split()) + 0.4, delta=0.1)
        self.assertEqual(s.last["score"], 1.0)

    def test_the_text_is_respelt_for_the_model_only(self):
        s = self.service(hear=["out on xbox series x and s today okay then"])
        self.take(s, "Out on Xbox Series X|S today, okay then.")
        self.assertEqual(s.last["sent"], "Out on Xbox Series X and S today, okay then.")
        self.assertEqual(s.last["score"], 1.0, "the check is against the script's own words")

    def test_wrong_words_get_two_more_takes_then_the_take_fails_with_what_was_heard(self):
        s = self.service(hear=["you you you you here's here's what"] * 3)
        with trace.recording() as did, self.assertRaises(VoiceError) as c:
            self.take(s)
        self.assertTrue(c.exception.retry, "the next try of the stage may well come out right")
        self.assertIn("3 takes", str(c.exception))
        self.assertIn("you you you you", str(c.exception))
        noted = [i for i in did.items() if i["what"].startswith("Local take")]
        self.assertEqual([i["what"][:17] for i in noted], [f"Local take {n} of 3" for n in (1, 2, 3)])
        for i in noted:  # heard and asked for are in the problem report
            self.assertIn(f"asked for: {TEXT}", i["value"])
            self.assertIn("heard: you you you you here's here's what", i["value"])
        self.assertFalse((self.tmp / "audio" / "chunk01_take1.wav").exists(), "a refused take is not left to be used")

    def test_a_wrong_take_followed_by_a_right_one_is_kept(self):
        s = self.service(hear=["something else entirely was said here", TEXT])
        r = self.take(s)
        self.assertEqual((s.last["attempt"], r["note"]), (2, ""))

    def test_silent_runaway_and_too_short_takes_are_made_again(self):
        for bad in ("silent", "capped", "short", "oom"):
            with self.subTest(bad):
                s = self.service(say=[bad, "ok"], hear=[TEXT])
                if bad == "oom":
                    with self.assertRaises(VoiceError) as c:
                        self.take(s)
                    self.assertTrue(c.exception.retry)
                    self.assertIn("ran out of memory", str(c.exception))
                    self.assertIn("Something else may be using it", str(c.exception))
                else:
                    self.take(s)
                    self.assertEqual(s.last["attempt"], 2)

    def test_a_doubtful_ending_is_tried_again_and_at_worst_kept_with_a_note(self):
        s = self.service(say=["abrupt", "ok"], hear=[TEXT, TEXT])
        self.assertEqual((self.take(s)["note"], s.last["attempt"]), ("", 2))
        s = self.service(say=["abrupt"], hear=[TEXT] * 3)
        self.assertIn("may stop a touch early", self.take(s)["note"])
        s = self.service(hear=[TEXT.replace("next year.", "next")] * 3)
        self.assertIn("heard as “next”, not “year”", self.take(s)["note"])

    def test_a_take_that_ends_with_the_file_gets_a_fade_and_no_complaint(self):
        s = self.service(say=["open"], hear=[TEXT])
        self.assertEqual(self.take(s)["note"], "")
        self.assertTrue(s.last["faded"])
        self.assertFalse(localvoice.tidy_end(self.tmp / "audio" / "chunk01_take1.wav")["faded"], "it now ends in silence")

    def test_without_a_listener_the_other_checks_still_run(self):
        s = self.service(say=["silent", "ok"])
        self.take(s)
        self.assertEqual((s.last["attempt"], s.last["score"]), (2, None))
        self.assertIn("not checked word for word", s.deaf)

    def test_what_only_the_user_can_cure_is_not_tried_again(self):
        prompt = self.tmp / "V09.pt"
        s = LocalVoice(str(self.tmp / "missing" / "python.exe"), "")
        s.use("V09", prompt)
        with self.assertRaises(VoiceError) as c:
            s.generate(TEXT, self.tmp / "a.wav")
        self.assertFalse(c.exception.retry)
        self.assertIn(str(self.tmp / "missing" / "python.exe"), str(c.exception))
        s = LocalVoice(sys.executable, "")
        s.use("V09", prompt)
        with self.assertRaises(VoiceError) as c:
            s.generate(TEXT, self.tmp / "a.wav")
        self.assertFalse(c.exception.retry)
        self.assertIn(str(prompt), str(c.exception), "says where the voice file is expected")
        prompt.write_bytes(b"x")
        with mock.patch.dict("os.environ", {"HF_HUB_CACHE": str(self.tmp / "hub")}), self.assertRaises(VoiceError) as c:
            s.generate(TEXT, self.tmp / "a.wav")
        self.assertFalse(c.exception.retry)
        self.assertIn(str(self.tmp / "hub"), str(c.exception), "says where the model is expected")
        self.assertEqual(s.tts.starts, 0, "nothing was started to find any of this out")

    def test_each_kind_of_trouble_says_whether_trying_again_may_help(self):
        s = self.service()
        again = {k: s._plain(k, "detail", 10).retry for k in ("oom", "timeout", "died", "error", "model", "gpu", "prompt", "start")}
        self.assertEqual(again, {"oom": True, "timeout": True, "died": True, "error": True, "model": False, "gpu": False, "prompt": False, "start": False})
        for bad, words in ((["hang"], "took too long"), (["die", "die"], "stopped in the middle of a take")):
            s = self.service(say=bad)
            with mock.patch.object(localvoice, "TAKE_TIMEOUT_BASE", 0.5), mock.patch.object(localvoice, "COMPUTE_PER_SECOND", 0.0), self.assertRaises(VoiceError) as c:
                self.take(s)
            self.assertTrue(c.exception.retry)
            self.assertIn(words, str(c.exception))
        s = self.service(ready={"ready": False, "kind": "error", "error": "ModuleNotFoundError: No module named 'qwen_tts'"})
        with self.assertRaises(VoiceError) as c:
            self.take(s)
        self.assertTrue(c.exception.retry is False or "qwen_tts" in str(c.exception))


class Pace(unittest.TestCase):
    def test_the_budget_follows_the_voice(self):
        paid = rewrite.estimate_seconds(240, 8)
        self.assertEqual(paid, round(240 * 0.267 + 8 * 1.47, 1), "outside any block it is the Higgsfield voice, as before")
        per_word, per_chunk = rewrite.PACES["local"]
        with rewrite.voiced_by("local:V09"):
            self.assertEqual(rewrite.estimate_seconds(240, 8), round(240 * per_word + 8 * per_chunk, 1))
            words = rewrite.word_budget(78, 8)
            self.assertAlmostEqual(rewrite.estimate_seconds(words, 8), 78, delta=0.3, msg="78 s still lands at 78 s")
            self.assertNotEqual(words, 0)
            with rewrite.voiced_by("higgsfield"):
                self.assertEqual(rewrite.estimate_seconds(240, 8), paid)
            seen = []
            t = threading.Thread(target=lambda: seen.append(rewrite.estimate_seconds(240, 8)))
            t.start()
            t.join()
            self.assertEqual(seen, [paid], "another thread's script is not timed for this one's voice")
        self.assertEqual(rewrite.estimate_seconds(240, 8), paid)
        self.assertEqual(rewrite.pace_of("local:V03"), rewrite.PACES["local"], "a clone with no fit of its own uses V09's")
        self.assertEqual(rewrite.pace_of("something else"), rewrite.PACES["higgsfield"])
        from engine import voice
        self.assertEqual(rewrite.pace_of(voice.Higgsfield.pace), (0.325, 1.47), "the real Higgsfield voice is written to its own, slower pace")

    def test_the_script_stage_writes_for_the_voice_in_force(self):
        from engine.stages import make_script
        seen = []

        def runner(b, model, previous, feedback):
            seen.append(rewrite._pace())
            return {"script": "A draft.\n\nOf two beats.", "problems": [], "match": 60, "cost": 0.0, "tokens_in": 1, "tokens_out": 1}

        class Data:
            def voice_id(self):
                return "local:V11"

        class Ctx:
            data = Data()

        work = make_script(runner)
        with mock.patch("engine.stages.rewrite.voiced_by", wraps=rewrite.voiced_by) as used:
            try:
                work(None, Ctx())
            except AttributeError:
                pass  # the stand-in has nothing else: all that matters is which voice the work was wrapped in
        used.assert_called_once_with("local:V11")


class InTheEngine(EngineCase, Plans):
    def setUp(self):
        EngineCase.setUp(self)
        Plans.setUp(self)

    def start(self, service, **kw) -> Engine:
        stages = [replace(s, work=real_voice) if s.key == "voice" else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        e = self.engine(stages=stages, voice_service=service, **kw)
        quiet(e)
        return e

    def job(self, e, **kw) -> int:
        fields = dict(title="Real Short", channel="Moxsy", multiple=3.0, stage=3, status="queued", script=SCRIPT, video_id="abc123XYZ_-")
        fields.update(kw)
        jid = e.create_job(**fields)
        with e.cond:
            e.store.update_job(jid, breakdown=breakdown.parse(json.dumps(reply())))
        return jid

    def test_a_job_is_voiced_free_and_records_which_voice_made_each_take(self):
        s = self.service(hear=voice.split_for_voice(SCRIPT))
        e = self.start(s)
        with e.cond:
            e.store.set_setting("voice_day", e.today_fn())
            e.store.set_setting("voice_spent", repr(e.credit_cap))  # the day's credits are all spent: a free voice is not held up by it
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] >= 4, timeout=30, msg="job past Voice")
        d = e.job_detail(jid)
        self.assertEqual([(c["status"], c["take"], c["voice"]) for c in d["chunks"]], [("ready", 1, "Richard · local clone V09")] * 3)
        self.assertEqual(d["credits"], 0.0)
        self.assertTrue(d["voice"].startswith("Richard · local clone V09. New takes and Regenerate use this voice"))
        st = e.state()
        self.assertEqual((st["credits"], st["spend"]["today"], st["voice"]["local"]), (None, e.credit_cap, True), "nothing was reserved against the cap")
        self.assertTrue(all((e.data_dir / "audio" / f"job{jid}" / f"chunk{i:02d}_take1.wav").is_file() for i in (1, 2, 3)))
        self.assertEqual(s.tts.starts, 1, "one worker for the whole job")
        self.assertEqual({s["key"]: (s["lane"], s["hint"]) for s in st["stages"]}["voice"], ("gpu", "Chunks through the local clone"))

    def test_takes_made_by_another_voice_are_named_and_keep_it(self):
        s = self.service(hear=voice.split_for_voice(SCRIPT) + ["Is it still worth waiting for? Let me know."])
        e = self.start(s)
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] >= 4, timeout=30, msg="job past Voice")
        s.use("V03", self.tmp / "V03.pt")   # the voice is changed in Settings: nothing is voiced again
        d = e.job_detail(jid)
        self.assertEqual({c["take"] for c in d["chunks"]}, {1})
        self.assertIn("some here were made by Richard · local clone V09", d["voice"])
        e.job_action(jid, "regen_chunk", 2)
        wait_until(lambda: e.job_detail(jid)["chunks"][2]["take"] == 2, timeout=30, msg="the chunk to be regenerated")
        self.assertEqual([c["voice"][-3:] for c in e.job_detail(jid)["chunks"]], ["V09", "V09", "V03"], "Regenerate uses the voice chosen now")

    def test_trouble_only_the_user_can_cure_sticks_at_once_and_the_rest_is_tried_again(self):
        s = self.service(ready={"ready": False, "kind": "model", "error": "not in the cache"})
        e = self.start(s)
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", timeout=30, msg="the job to stick")
        j = jobs_by(e)[jid]
        self.assertEqual(j["tries"], 1, "not tried three times: waiting does not put the model on the PC")
        self.assertIn("is not on this PC", j["note"])
        s2 = self.service(say=["oom"])
        e2 = self.start(s2, data=tempfile.mkdtemp(dir=self.tmp))
        jid2 = self.job(e2)
        e2.set_running(True)
        wait_until(lambda: jobs_by(e2)[jid2]["retry"], timeout=30, msg="the job to wait for its retry")
        j = jobs_by(e2)[jid2]
        self.assertEqual((j["status"], j["retry"]["attempt"]), ("queued", 2))
        self.assertIn("ran out of memory", j["note"])

    def test_three_wrong_takes_fail_the_try_and_the_report_has_what_was_heard(self):
        s = self.service(hear=["nothing like it at all was said"] * 3)
        e = self.start(s, tries=1)
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: e.job_detail(jid)["report"], timeout=30, msg="the problem report")
        text = Path(e.job_detail(jid)["report"]).read_text(encoding="utf-8")
        self.assertIn("nothing like it at all was said", text)
        self.assertIn("This game just slipped again.", text)
        self.assertEqual(s.tts.starts, 1)

    def test_one_job_on_the_graphics_card_at_a_time(self):
        """A local take and a render never overlap: by the lanes for the stages, by the engine's own hold on the
        card for what runs outside them (Regenerate, Render again)."""
        s = self.service(hear=voice.split_for_voice(SCRIPT) * 3)
        busy, peak, lock = [0], [0], threading.Lock()

        made = s.generate

        def generate(text, dest):
            with lock:
                busy[0] += 1
                peak[0] = max(peak[0], busy[0])
            try:
                time.sleep(0.15)
                made(text, dest)
            finally:
                with lock:
                    busy[0] -= 1

        s.generate = generate

        def render(job, ctx):
            with ctx.e._gpu():  # as Engine.render_job holds it around assemble.render
                with lock:
                    busy[0] += 1
                    peak[0] = max(peak[0], busy[0])
                ctx.sleep(0.3)
                with lock:
                    busy[0] -= 1

        stages = [replace(st, work=real_voice) if st.key == "voice" else replace(st, work=render) if st.key == "assemble" else st
                  for st in instrumented_stages(Gauge(), seconds=0.01)]
        e = self.engine(stages=stages, voice_service=s, speed=1.0)
        quiet(e)
        e.set_parallel(4)
        voiced = [self.job(e, title=f"Voice {i}") for i in (1, 2)]
        rendered = [e.create_job(title=f"Render {i}", channel="c", multiple=2.0, stage=7, status="queued", script="x") for i in (1, 2)]
        seen = []

        def watch():
            while not e.stopping and len(seen) < 400:
                rows = [j for j in e.state()["jobs"] if j["status"] == "working" and j["stage"] in (3, 7)]
                seen.append(len(rows))
                time.sleep(0.01)

        threading.Thread(target=watch, daemon=True).start()
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[voiced[0]]["stage"] >= 4 and jobs_by(e)[voiced[1]]["stage"] >= 4 and all(jobs_by(e)[r]["stage"] == 8 for r in rendered),
                   timeout=60, msg="both voiced and both rendered")
        self.assertEqual(max(seen), 1, "the lanes never had a Voice job and a render, or two Voice jobs, working at once")
        # outside the lanes: a Regenerate while a "render" holds the card waits for it
        with e._gpu():
            e.job_action(voiced[0], "regen_chunk", 0)
            time.sleep(0.6)
            self.assertEqual(e.job_detail(voiced[0])["chunks"][0]["take"], 1, "the take waits for the card")
        wait_until(lambda: e.job_detail(voiced[0])["chunks"][0]["take"] == 2, timeout=30, msg="the take once the card is free")
        self.assertEqual(peak[0], 1, "no two heavy jobs were ever on the card together")

    def test_the_paid_voice_keeps_its_lane_and_its_purchase(self):
        from .helpers import FakeVoice
        e = self.start(FakeVoice())
        self.assertEqual({s["key"]: s["lane"] for s in e.state()["stages"]}["voice"], "net")
        self.assertEqual(e.state()["voice"]["local"], False)
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] >= 4, msg="job past Voice")
        self.assertEqual(e.state()["spend"]["today"], 0.6)
        self.assertTrue(all((e.data_dir / "audio" / f"job{jid}" / f"chunk{i:02d}_take1.mp3").is_file() for i in (1, 2, 3)))


class Settings(Harness, Plans):
    """Which voice, and where its files are. The owner's own paths are swapped for a made-up PC."""

    def setUp(self):
        Plans.setUp(self)
        self.clones = self.tmp / "prompts"
        self.clones.mkdir()
        for name in ("V03", "V09", "V11", "V12"):
            (self.clones / f"{name}.pt").write_bytes(b"x")
        (self.clones / "notes.txt").write_text("x")
        self.python = self.tmp / "python.exe"
        self.python.write_bytes(b"x")
        self.pc(clones=self.clones, python=self.python)
        Harness.setUp(self)
        # the harness hands its engine a stand-in voice; here the voice is the engine's own, made from the settings
        self.eng._fixed_voice = None
        self.eng.set_voice(clones_dir=str(self.clones), qwen_python=str(self.python))

    def pc(self, clones=None, python=None, whisper=None):
        """What is on "this PC" from now on."""
        for name, value in (("DEFAULT_CLONES_DIR", clones), ("DEFAULT_QWEN_PYTHON", python), ("DEFAULT_WHISPER_PYTHON", whisper)):
            p = mock.patch.object(localvoice, name, str(value or self.tmp / "nowhere" / name))
            p.start()
            self.addCleanup(p.stop)

    def fresh(self, **kw) -> Engine:
        e = Engine(tempfile.mkdtemp(dir=self.tmp), dev=True, scanner=lambda ch: None, **kw)
        self._engines.append(e)
        return e

    def test_a_local_clone_can_be_chosen_when_this_pc_has_it(self):
        e = self.fresh()
        self.assertEqual(e.state()["voice"]["id"], "higgsfield", "never picked for him: the local clones sounded robotic on full scripts")
        e.set_voice("local:V09")
        v = e.state()["voice"]
        self.assertEqual((v["id"], v["label"], v["local"]), ("local:V09", "Richard · local clone V09", True))
        self.assertEqual((v["clones_dir"], v["qwen_python"], v["whisper_python"]), (str(self.clones), str(self.python), ""))
        self.assertEqual([c["id"] for c in v["choices"]], ["local:V03", "local:V09", "local:V11", "local:V12", "higgsfield", "elevenlabs"])
        names = {c["id"]: c["name"] for c in v["choices"]}
        self.assertTrue(all("(" not in names[k].split("·")[0] for k in names if k.startswith("local:")))
        self.assertEqual(names["higgsfield"], "Richard-V09 on Eleven v4 Turbo, through Higgsfield (uses Higgsfield credits)")
        self.assertIsInstance(e.voice_service, LocalVoice)
        self.assertEqual(e.voice_service.tts.starts, 0, "choosing a voice starts nothing")
        self.assertEqual(e.state()["credits"], None)

    def test_higgsfield_is_the_default_when_anything_is_missing(self):
        for lacks in ("python", "clones", "prompt"):
            with self.subTest(lacks):
                if lacks == "prompt":
                    (self.clones / "V09.pt").unlink()
                self.pc(clones=None if lacks == "clones" else self.clones, python=None if lacks == "python" else self.python)
                e = self.fresh(voice_service=None)
                v = e.state()["voice"]
                self.assertEqual((v["id"], v["local"]), ("higgsfield", False))
                self.assertIsInstance(e.voice_service, voice.Higgsfield)

    def test_a_database_from_before_stays_on_higgsfield_and_a_choice_made_stays(self):
        self.pc()  # the app as it was: no local voice on the PC
        data = tempfile.mkdtemp(dir=self.tmp)
        old = Engine(data, dev=True, scanner=lambda ch: None)
        self.assertEqual(old.voice, "higgsfield")
        old.stop()
        self.pc(clones=self.clones, python=self.python)
        e = Engine(data, dev=True, scanner=lambda ch: None)
        self._engines.append(e)
        self.assertEqual(e.voice, "higgsfield", "nothing was ever chosen: a local clone is never picked for him")
        e.set_voice("local:V09")
        e.stop()
        e = Engine(data, dev=True, scanner=lambda ch: None)
        self._engines.append(e)
        self.assertEqual(e.voice, "local:V09", "a choice the user made is kept")

    def test_the_voice_and_its_paths_are_set_through_the_api(self):
        code, st, _ = self.call("POST", "/api/settings", {"voice": "local:V11"})
        self.assertEqual((code, st["voice"]["id"], st["voice"]["label"]), (200, "local:V11", "Richard · local clone V11"))
        local = self.eng.voice_service
        code, st, _ = self.call("POST", "/api/settings", {"voice": "local:V03"})
        self.assertIs(self.eng.voice_service, local, "another clone is the same worker with another voice file: the model stays loaded")
        self.assertEqual(self.eng.voice_service.prompt, self.clones / "V03.pt")
        code, st, _ = self.call("POST", "/api/settings", {"voice": "higgsfield"})
        self.assertEqual((code, st["voice"]["local"]), (200, False))
        other = self.tmp / "other"
        other.mkdir()
        (other / "V20.pt").write_bytes(b"x")
        code, st, _ = self.call("POST", "/api/settings", {"clones_dir": str(other), "voice": "local:V20", "whisper_python": str(self.python)})
        self.assertEqual((code, st["voice"]["id"], st["voice"]["clones_dir"], st["voice"]["whisper_python"]), (200, "local:V20", str(other), str(self.python)))
        self.assertEqual([c["id"] for c in st["voice"]["choices"]], ["local:V20", "higgsfield", "elevenlabs"])
        self.assertEqual(self.eng.store.get_setting("voice"), "local:V20")

    def test_bad_values_are_refused_in_plain_words(self):
        self.eng.set_voice("local:V09")  # chosen, not merely the default: taking its files away is then a mistake to refuse
        for body, words in (({"voice": "robot"}, "must be higgsfield, elevenlabs or a local clone"), ({"voice": 3}, "must be higgsfield"),
                            ({"voice": "local:V77"}, "There is no V77.pt in"), ({"clones_dir": "relative"}, "full path"),
                            ({"clones_dir": str(self.tmp / "gone")}, "does not exist"), ({"qwen_python": str(self.tmp / "gone.exe")}, "does not exist"),
                            ({"qwen_python": 5}, "full path"), ({"clones_dir": ""}, "There is no V09.pt"),
                            ({"qwen_python": "", "voice": "local:V09"}, "needs the python of its own environment")):
            with self.subTest(body):
                code, r, _ = self.call("POST", "/api/settings", body)
                self.assertEqual(code, 400)
                self.assertIn(words, r["error"])
        self.assertEqual(self.eng.voice, "local:V09", "nothing was changed by a refused request")
        code, st, _ = self.call("POST", "/api/settings", {"voice": "higgsfield", "clones_dir": "", "qwen_python": ""})
        self.assertEqual((code, st["voice"]["clones_dir"], st["voice"]["qwen_python"], st["voice"]["choices"][0]["id"]), (200, "", "", "higgsfield"))

    def test_paths_are_checked_before_the_engine_lock_is_taken(self):
        held = []
        real = Path.is_dir

        def is_dir(p):
            if p == self.clones:
                held.append(self.eng.store.lock._is_owned())
            return real(p)

        with mock.patch.object(Path, "is_dir", is_dir):
            self.eng.set_voice(clones_dir=str(self.clones))
        self.assertTrue(held and not any(held), held)


if __name__ == "__main__":
    unittest.main()
