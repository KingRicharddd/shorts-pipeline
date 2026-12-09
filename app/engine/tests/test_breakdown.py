"""The real Breakdown: reading the model's reply, the sanity checks, and the worker's behaviour in the engine.

Nothing here touches the network or needs a key: the worker is given a fake runner.
"""
from __future__ import annotations

import json
import unittest
from dataclasses import replace

from engine import breakdown
from engine.breakdown import BreakdownError
from engine.stages import make_breakdown

from .helpers import EngineCase, Gauge, Harness, instrumented_stages, jobs_by, quiet, wait_until


def reply(seconds: float = 60.0, last: float = 58.0, duration: float | None = None) -> dict:
    """A well-formed breakdown of a Short `seconds` long whose speech ends at `last`."""
    third = last / 3
    return {
        "duration_seconds": seconds if duration is None else duration,
        "hook": "This game just got delayed again.",
        "transcript": [
            {"start": 0, "end": third, "text": "This game just got delayed again."},
            {"start": third, "end": 2 * third, "text": "The studio says it needs until next year."},
            {"start": 2 * third, "end": last, "text": "Is it still worth the wait?  Tell me below."},
        ],
        "beats": [
            {"start": 0, "end": third, "purpose": "hook", "summary": "The delay"},
            {"start": third, "end": 2 * third, "purpose": "detail", "summary": "The new date"},
            {"start": 2 * third, "end": last, "purpose": "call to action", "summary": "Asks the viewer"},
        ],
        "on_screen": [{"start": 0, "end": last, "what": "gameplay", "text": ""}],
        "creator_tics": ["Tell me below"],
    }


def result(b: dict | None = None, real: float = 60.0, cost: float = 0.01) -> dict:
    """What `breakdown.run` hands the worker for a given model reply."""
    clean = breakdown.parse(json.dumps(reply() if b is None else b))
    return {"breakdown": clean, "problems": breakdown.problems(clean, real), "real_seconds": real, "model": "test/model",
            "cost": cost, "tokens_in": 1000, "tokens_out": 200}


class ReadingTheReply(unittest.TestCase):
    def test_parse_accepts_a_code_fence_and_tidies_text(self):
        b = breakdown.parse("```json\n" + json.dumps(reply()) + "\n```")
        self.assertEqual(len(b["transcript"]), 3)
        self.assertEqual(b["transcript"][2]["text"], "Is it still worth the wait? Tell me below.")
        self.assertEqual(b["creator_tics"], ["Tell me below"])
        self.assertEqual(b["duration_seconds"], 60.0)

    def test_parse_drops_broken_rows_and_refuses_junk(self):
        r = reply()
        r["transcript"] += [{"start": "soon", "end": 5, "text": "bad start"}, {"start": 9, "end": 4, "text": "ends before it starts"},
                            {"start": 1, "end": 2, "text": "   "}, "not a row"]
        r["beats"] = "none"
        b = breakdown.parse(json.dumps(r))
        self.assertEqual(len(b["transcript"]), 3)
        self.assertEqual(b["beats"], [])
        for junk in ("I could not watch that video.", "[1, 2]", json.dumps({"transcript": []})):
            with self.assertRaises(BreakdownError):
                breakdown.parse(junk)

    def test_checks_pass_a_good_breakdown_and_one_that_ends_before_a_quiet_outro(self):
        self.assertEqual(breakdown.problems(breakdown.parse(json.dumps(reply())), 60.0), [])
        self.assertEqual(breakdown.problems(breakdown.parse(json.dumps(reply(seconds=180, last=155))), 179.0), [])
        self.assertEqual(breakdown.problems(breakdown.parse(json.dumps(reply())), None), [], "unknown real length: nothing to compare")

    def test_checks_catch_squeezed_timings_a_wrong_length_and_missing_beats(self):
        squeezed = breakdown.parse(json.dumps(reply(seconds=260, last=59.5)))  # what gemini-2.5-flash-lite did to a 179 s Short
        found = breakdown.problems(squeezed, 179.0)
        self.assertEqual(found, ["The model thought the Short is 260 s long; it is 179 s.", "The transcript stops at 60 s of 179 s."])
        overrun = breakdown.parse(json.dumps(reply(seconds=60, last=90)))
        self.assertEqual(breakdown.problems(overrun, 60.0), ["The transcript runs to 90 s but the Short is only 60 s long."])
        no_beats = reply()
        no_beats["beats"] = []
        self.assertEqual(breakdown.problems(breakdown.parse(json.dumps(no_beats)), 60.0), ["The breakdown has no beats."])

    def test_times_that_run_a_little_past_the_end_are_squeezed_to_fit_not_refused(self):
        # Job 54, 2026-12-08: a 77 s Short whose lines the model timed to 88 s, the same in three replies of three.
        raw = {"duration_seconds": 118, "hook": "a", "creator_tics": [],
               "transcript": [{"start": 0, "end": 44, "text": "first half"}, {"start": 44, "end": 88, "text": "second half"}],
               "beats": [{"start": 0, "end": 88, "purpose": "hook", "summary": "all of it"}],
               "on_screen": [{"start": 83, "end": 88, "what": "gameplay", "text": ""}]}
        b, notes = breakdown.read(json.dumps(raw), 77.0)
        self.assertEqual(breakdown.problems(b, 77.0), [])
        self.assertEqual([(r["start"], r["end"]) for r in b["transcript"]], [(0.0, 38.5), (38.5, 77.0)])
        self.assertEqual((b["beats"][0]["end"], b["on_screen"][0]["end"], b["duration_seconds"]), (77.0, 77.0, 78.0))
        self.assertIn("The model's times ran to 88 s on a Short of 77 s, so every time was squeezed evenly to fit.", notes)
        far, _ = breakdown.read(json.dumps(dict(raw, transcript=[{"start": 0, "end": 110, "text": "far too long"}])), 77.0)
        self.assertEqual(breakdown.problems(far, 77.0), ["The transcript runs to 110 s but the Short is only 77 s long."], "well past the end is still wrong")

    def test_source_view_groups_the_spoken_words_by_beat(self):
        view = breakdown.source_view(breakdown.parse(json.dumps(reply())))
        self.assertEqual(view, {"hook": "This game just got delayed again.",
                                "beats": ["The studio says it needs until next year.", "Is it still worth the wait? Tell me below."]})
        no_beats = reply()
        no_beats["beats"] = []
        self.assertEqual(breakdown.source_view(breakdown.parse(json.dumps(no_beats)))["beats"], [])
        self.assertIsNone(breakdown.source_view(None))


class WorkerCase(EngineCase):
    def start(self, runner):
        stages = [replace(s, work=make_breakdown(runner)) if s.key == "breakdown" else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        e = self.engine(stages=stages, approve_scripts=True)  # the job is watched arriving at the script gate
        quiet(e)
        return e

    def job(self, e, **kw):
        fields = dict(title="Real Short", channel="Moxsy", multiple=3.0, stage=1, status="queued", video_id="abc123XYZ_-")
        fields.update(kw)
        done = fields.pop("breakdown", None)
        jid = e.create_job(**fields)
        if done:
            with e.cond:
                e.store.update_job(jid, breakdown=done)
        return jid

    @staticmethod
    def lines(e, jid):
        return [h["text"] for h in e.job_detail(jid)["history"]]


class BreakdownWorker(WorkerCase):
    def test_a_good_breakdown_is_stored_and_feeds_the_script_editor(self):
        calls = []

        def runner(video_id, model):
            calls.append((video_id, model))
            return result()

        e = self.start(runner)
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 2 and jobs_by(e)[jid]["status"] == "waiting", msg="job at the script gate")
        self.assertEqual(calls, [("abc123XYZ_-", "google/gemini-3.1-flash-lite")])
        d = e.job_detail(jid)
        self.assertEqual(d["source"]["hook"], "This game just got delayed again.")
        self.assertEqual(len(d["source"]["beats"]), 2)
        self.assertEqual((d["tics"], d["cost"]), (["Tell me below"], 0.01))
        self.assertIn("Breakdown by google/gemini-3.1-flash-lite: $0.0100 (1,000 tokens in, 200 out)", self.lines(e, jid))
        self.assertIn("3 transcript lines, 3 beats, 1 on-screen notes", self.lines(e, jid))
        with e.cond:
            stored = e.store.job(jid)["breakdown"]
        self.assertEqual((stored["real_seconds"], stored["model"]), (60.0, "google/gemini-3.1-flash-lite"))

    def test_a_breakdown_that_fails_its_checks_gets_one_more_go(self):
        answers = [result(reply(seconds=260, last=20), real=179.0, cost=0.012), result(reply(seconds=180, last=170), real=179.0, cost=0.01)]
        e = self.start(lambda v, m: answers.pop(0))
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 2, msg="job moved on")
        self.assertEqual(answers, [])
        self.assertEqual(e.job_detail(jid)["cost"], 0.022, "both attempts are paid for")
        self.assertIn("Breakdown rejected: The model thought the Short is 260 s long; it is 179 s.", self.lines(e, jid))

    def test_failing_twice_sticks_the_job_with_the_reason(self):
        calls = []

        def runner(video_id, model):
            calls.append(1)
            return result(reply(seconds=260, last=20), real=179.0)

        e = self.start(runner)
        e.max_tries = 1  # one try: two attempts, then stuck (three tries: test_flow.WorkersUnderRetry)
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="job stuck")
        self.assertEqual(len(calls), 2)
        self.assertEqual(jobs_by(e)[jid]["note"], "The breakdown failed its checks twice. The model thought the Short is 260 s long; it is 179 s.")
        with e.cond:
            self.assertIsNone(e.store.job(jid)["breakdown"])
        self.assertEqual(e.job_detail(jid)["cost"], 0.02)

    def test_a_reply_that_is_not_a_breakdown_counts_as_a_failed_check(self):
        bad = {"breakdown": None, "problems": ["The model's breakdown was not in the expected format."], "real_seconds": 60.0,
               "model": "m", "cost": 0.003, "tokens_in": 10, "tokens_out": 5}
        answers = [bad, result()]
        e = self.start(lambda v, m: answers.pop(0))
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 2, msg="job moved on")
        self.assertEqual(e.job_detail(jid)["cost"], 0.013)

    def test_a_missing_key_or_a_refused_call_sticks_the_job_in_plain_words(self):
        def runner(video_id, model):
            raise BreakdownError("No OpenRouter key found. Set OPENROUTER_API_KEY in Windows, then press Retry.")

        e = self.start(runner)
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="job stuck")
        self.assertEqual(jobs_by(e)[jid]["note"], "No OpenRouter key found. Set OPENROUTER_API_KEY in Windows, then press Retry.")
        self.assertEqual(e.job_detail(jid)["cost"], 0.0)

    def test_a_sample_job_and_a_job_already_broken_down_cost_nothing(self):
        calls = []

        def runner(video_id, model):
            calls.append(video_id)
            return result()

        e = self.start(runner)
        sample = self.job(e, video_id=None)
        done = self.job(e, breakdown=breakdown.parse(json.dumps(reply())))
        e.set_running(True)
        wait_until(lambda: all(jobs_by(e)[j]["stage"] == 2 for j in (sample, done)), msg="both moved on")
        self.assertEqual(calls, [])
        self.assertIn("No source Short on this job, so the breakdown is pretend", self.lines(e, sample))
        self.assertEqual(len(e.job_detail(sample)["source"]["beats"]), 4, "a sample job still shows the sample source")

    def test_the_chosen_model_is_the_one_used(self):
        calls = []

        def runner(video_id, model):
            calls.append(model)
            return result()

        e = self.start(runner)
        e.set_models({"breakdown": "google/gemini-3.5-flash-lite"})
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 2, msg="job moved on")
        self.assertEqual(calls, ["google/gemini-3.5-flash-lite"])


class ModelSetting(Harness):
    def test_models_over_http_are_validated_saved_and_survive_a_restart(self):
        quiet(self.eng)
        self.assertEqual(self.call("GET", "/api/state")[1]["models"], {"breakdown": "google/gemini-3.1-flash-lite", "script": "anthropic/claude-sonnet-5.5",
                                                                   "shots": "google/gemini-3.1-flash-lite", "footage": "google/gemini-3.1-flash-lite", "match": "google/gemini-3.1-flash-lite",
                                                                   "topics": "google/gemini-3.1-flash-lite", "research": "anthropic/claude-haiku-5.5", "qc": "google/gemini-3.1-flash-lite"})
        s, st, _ = self.call("POST", "/api/settings", {"models": {"breakdown": " google/gemini-3.5-flash-lite "}, "parallel": 3})
        self.assertEqual((s, st["models"]["breakdown"], st["parallel"]), (200, "google/gemini-3.5-flash-lite", 3))
        for bad in ({}, {"voice": "a/b"}, {"breakdown": "no-slash"}, {"breakdown": 5}, {"breakdown": "a/b c"}, "x", None):
            self.assertEqual(self.call("POST", "/api/settings", {"models": bad})[0], 400, bad)
        self.assertEqual(self.call("POST", "/api/settings", {})[0], 400)
        self.eng.stop()
        again = self.engine(start=False)
        self.assertEqual(again.state()["models"]["breakdown"], "google/gemini-3.5-flash-lite")
