"""The flow changes of 2026-12-02: times written as minutes and seconds, automatic retry, problem reports, and the
Script approval that can be switched off.

Nothing here touches the network or spends anything. Workers are scripted (`scripted`), the paid calls are faked.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import unittest
import urllib.error
from dataclasses import replace
from pathlib import Path
from unittest import mock

from engine import assemble, breakdown, footage, master, openrouter, procs, report, trace, voice
from engine.errors import ApiError, Failure, StageFailed
from engine.openrouter import ModelError
from engine.stages import STAGES, make_breakdown, make_script, real_voice, shots_worker, footage_worker
from engine.voice import VoiceError

from .helpers import EngineCase, FakeVoice, Gauge, Harness, instrumented_stages, jobs_by, quiet, wait_until

PY = "python"

# -- A. times ---------------------------------------------------------------------------------------
# The reply that stuck a real job on 2026-12-02 (a 75 s Short), as captured: every number and the layout are the
# model's own, the spoken words are replaced by placeholders. The lines run in plain seconds to 76; the total is 116.
REAL_LINES = [(0, 4), (4, 10), (10, 13), (13, 20), (20, 24), (24, 30), (30, 35), (35, 41), (41, 44), (44, 51), (51, 52), (52, 59), (59, 62),
              (62, 68), (68, 70), (70, 73), (73, 76)]
REAL_BEATS = [(0, 4, "hook"), (4, 10, "setup"), (10, 24, "detail"), (24, 41, "detail"), (41, 51, "turn"), (51, 73, "payoff"), (73, 76, "call to action")]
REAL_SCREEN = [(0, 4), (4, 10), (10, 13), (13, 20), (20, 24), (24, 30), (30, 35), (35, 41), (41, 44), (44, 51), (51, 59), (59, 62), (62, 68), (68, 70), (70, 76)]
REAL_REPLY = ('{\n  "duration_seconds": 116,\n  "hook": "Words of line 1.",\n  "transcript": [\n'
              + ",\n".join(f'    {{"start": {a}, "end": {b}, "text": "Words of line {i}."}}' for i, (a, b) in enumerate(REAL_LINES, 1))
              + '\n  ],\n  "beats": [\n'
              + ",\n".join(f'    {{"start": {a}, "end": {b}, "purpose": "{p}", "summary": "What beat {i} does."}}' for i, (a, b, p) in enumerate(REAL_BEATS, 1))
              + '\n  ],\n  "on_screen": [\n'
              + ",\n".join(f'    {{"start": {a}, "end": {b}, "what": "face cam over gameplay", "text": "CAPTION {i}"}}' for i, (a, b) in enumerate(REAL_SCREEN, 1))
              + '\n  ],\n  "creator_tics": ["Uses a split-screen format with face cam on top and gameplay on bottom"]\n}')
REAL_SECONDS = 75.0


def digits(seconds: float) -> float:
    """A time the way a model writes it when it runs minutes and seconds together: 76 -> 116, 125.5 -> 205.5."""
    return (seconds // 60) * 100 + seconds % 60


def colon(seconds: float) -> str:
    return f"{int(seconds // 60)}:{seconds % 60:04.1f}"


def short(seconds: float, write=lambda t: t, total=None) -> str:
    """A model's reply for a Short `seconds` long: a line every 4.5 s to its end. `write` is how it writes a time on
    its lines, `total` how it writes the length (the same way when left out)."""
    edges = [round(min(k * 4.5, seconds), 1) for k in range(int(seconds // 4.5) + 2)]
    edges = sorted(set(edges))
    rows = [{"start": write(a), "end": write(b), "text": f"Line {i}."} for i, (a, b) in enumerate(zip(edges, edges[1:]), 1)]
    third = len(rows) // 3
    beats = [{"start": rows[0]["start"], "end": rows[third]["end"], "purpose": "hook", "summary": "one"},
             {"start": rows[third + 1]["start"], "end": rows[-1]["end"], "purpose": "payoff", "summary": "two"}]
    return json.dumps({"duration_seconds": (total or write)(seconds), "hook": "Line 1.", "transcript": rows, "beats": beats,
                       "on_screen": [{"start": write(0), "end": write(seconds), "what": "gameplay", "text": ""}], "creator_tics": []})


class Times(unittest.TestCase):
    def test_the_reply_that_stuck_a_real_job_is_now_read_and_passes(self):
        b, notes = breakdown.read(REAL_REPLY, REAL_SECONDS)
        self.assertEqual(b["duration_seconds"], 76.0)
        self.assertEqual(notes, ["The model wrote the Short's length as 116, meaning 1:16, so it was read as 76 s."])
        self.assertEqual(breakdown.problems(b, REAL_SECONDS), [])
        self.assertEqual((len(b["transcript"]), b["transcript"][-1]["end"], len(b["beats"]), b["beats"][-1]["end"]), (17, 76.0, 7, 76.0))
        self.assertEqual([(r["start"], r["end"]) for r in b["transcript"]], [(float(a), float(b)) for a, b in REAL_LINES], "the lines were plain seconds and stay so")

    def test_read_the_old_way_it_fails_exactly_as_the_job_did(self):
        with mock.patch.object(breakdown, "as_clock", lambda v: None):
            b, notes = breakdown.read(REAL_REPLY, REAL_SECONDS)
        self.assertEqual((b["duration_seconds"], notes), (116.0, []))
        self.assertEqual(breakdown.problems(b, REAL_SECONDS), ["The model thought the Short is 116 s long; it is 75 s."])

    def test_shorts_of_every_length_in_every_way_of_writing_a_time(self):
        for seconds in (59, 61, 75, 119, 125, 179):
            ways = {"plain seconds": short(seconds), "the total as digits": short(seconds, total=digits),
                    "every time as digits": short(seconds, digits), "every time with a colon": short(seconds, colon),
                    "lines with a colon, the total as digits": short(seconds, colon, digits), "numbers in quotes": short(seconds, lambda t: f"{t}s")}
            for way, text in ways.items():
                with self.subTest(seconds=seconds, way=way):
                    b, notes = breakdown.read(text, float(seconds))
                    self.assertEqual(breakdown.problems(b, float(seconds)), [])
                    self.assertEqual(b["duration_seconds"], float(seconds))
                    self.assertEqual((b["transcript"][0]["start"], b["transcript"][-1]["end"], b["on_screen"][0]["end"]), (0.0, float(seconds), float(seconds)))
                    starts = [r["start"] for r in b["transcript"]]
                    self.assertEqual(starts, sorted(starts))
                    self.assertTrue(all(0 < r["end"] - r["start"] <= 4.5 for r in b["transcript"]), "no line was stretched or squeezed by the reading")
                    said = "digits" in way and seconds > 59
                    self.assertEqual(len(notes), 1 if said else 0, notes)

    def test_one_reply_is_never_read_two_ways(self):
        # Lines in digits up to 2:05 (205): the line at "45" is 45 s in both readings, the one at "130" is 1:30, never 130 s.
        b, notes = breakdown.read(short(125, digits), 125.0)
        ends = [r["end"] for r in b["transcript"]]
        self.assertEqual(ends, sorted(ends))
        self.assertLessEqual(max(ends), 125.0)
        self.assertEqual(notes, ["The model wrote its times as minutes and seconds run together (205 for 2:05), so every time was read that way."])
        # One time that cannot be a clock time (175 would be 1:75) and the whole reply is taken as plain seconds, and rejected.
        raw = json.loads(short(125, digits))
        raw["transcript"][5]["end"] = 175
        b, notes = breakdown.read(json.dumps(raw), 125.0)
        self.assertEqual(notes, ["The model wrote the Short's length as 205, meaning 2:05, so it was read as 125 s."], "the total is judged by itself; the lines are not touched")
        self.assertIn("The transcript runs to 205 s but the Short is only 125 s long.", breakdown.problems(b, 125.0))

    def test_a_reply_that_is_simply_wrong_is_still_rejected(self):
        cases = {
            "the model believes a 75 s Short runs 140 s": (short(75, total=lambda t: 140), 75.0, "The model thought the Short is 140 s long; it is 75 s."),
            "a total that is no clock time": (short(75, total=lambda t: 175), 75.0, "The model thought the Short is 175 s long; it is 75 s."),
            "lines running on to 116 s of a 75 s Short": (short(116), 75.0, "The transcript runs to 116 s but the Short is only 75 s long."),
            "a 179 s Short squeezed into a minute": (short(60, total=lambda t: 179), 179.0, "The transcript stops at 60 s of 179 s."),
            "lines that fit as plain seconds are left as they are, and stop short": (short(60, digits, lambda t: 259), 179.0, "The transcript stops at 100 s of 179 s."),
            "lines that go backwards when read as a clock": (json.dumps(dict(json.loads(short(125, digits)), transcript=[
                {"start": 130, "end": 205, "text": "a"}, {"start": 100, "end": 110, "text": "b"}])), 125.0, "The transcript runs to 205 s but the Short is only 125 s long."),
        }
        for name, (text, real, problem) in cases.items():
            with self.subTest(name):
                self.assertIn(problem, breakdown.problems(breakdown.read(text, real)[0], real))

    def test_without_the_real_length_the_lines_are_left_as_written(self):
        b, notes = breakdown.read(short(125, digits), None)
        self.assertEqual((b["transcript"][-1]["end"], b["duration_seconds"], notes), (205.0, 205.0, []), "nothing to tell the readings apart with")
        b, notes = breakdown.read(short(125), None)
        self.assertEqual((b["transcript"][-1]["end"], notes), (125.0, []))
        b, notes = breakdown.read(REAL_REPLY, None)
        self.assertEqual((b["duration_seconds"], len(notes)), (76.0, 1), "the total is still judged, against where the transcript ends")
        three_long_lines = json.dumps({"duration_seconds": 180, "transcript": [{"start": 0, "end": 51.67, "text": "a"}, {"start": 51.67, "end": 103.33, "text": "b"},
                                                                              {"start": 103.33, "end": 155, "text": "c"}], "beats": []})
        self.assertEqual(breakdown.read(three_long_lines, None)[0]["transcript"][-1]["end"], 155.0, "a gap between 59 and 100 is not a sign of anything")

    def test_the_small_parts(self):
        self.assertEqual([breakdown.as_clock(v) for v in (116, 205.5, 59, 100, 160, 175, -1)], [76, 125.5, 59, 60, None, None, None])
        self.assertEqual([breakdown._seconds(v) for v in ("1:16", "1:16.4", "0:01:16", " 76.4s ", 76, "1:75", "soon", None, True)],
                         [(76.0, True), (76.4, True), (76.0, True), (76.4, False), (76.0, False), (None, False), (None, False), (None, False), (None, False)])


# -- scripted workers -------------------------------------------------------------------------------
NEEDS_USER = "The account is out of credit. Top it up, then press Retry."


def scripted(outcomes: list, calls: list):
    """A worker that does what the list says, one entry per run: "ok", "crash", "folder", "user" (a failure only the
    user can cure) or any other text (a failure worth retrying, with that reason). Past the end of the list: "ok"."""
    def work(job, ctx):
        ctx.progress(50)
        what = outcomes.pop(0) if outcomes else "ok"
        calls.append(what)
        if what == "crash":
            raise ZeroDivisionError("boom")
        if what == "folder":
            raise FileNotFoundError(2, "No such file or directory", "X:\\gone\\clip.mp4")
        if what == "user":
            ctx.fail(NEEDS_USER, retry=False)
        if what != "ok":
            ctx.keep("What the worker saw", "a fact for the report")
            ctx.fail(what)
        if ctx.stage.gate and not ctx.data.script().strip():
            ctx.data.set_script("A script.\n\nIn two beats.")
    return work


class FlowCase(EngineCase):
    def start(self, plans: dict, waits=(0.05, 0.05), speed=300.0, data=None, **kw):
        """An engine whose stages named in `plans` (key -> list of outcomes) are scripted; the others just pass.
        `waits` are the real seconds before the second and third try."""
        self.calls = {key: [] for key in plans}
        stages = [replace(s, work=scripted(plans[s.key], self.calls[s.key])) if s.key in plans else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        e = self.engine(stages=stages, speed=speed, data=data, **kw)
        e.retry_waits = tuple(w * e.speed for w in waits)
        quiet(e)
        return e

    @staticmethod
    def lines(e, jid):
        return [h["text"] for h in e.job_detail(jid)["history"]]

    def stuck(self, e, jid):
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="job stuck")
        return wait_until(lambda: e.job_detail(jid)["report"], msg="the problem report")


class AutomaticRetry(FlowCase):
    def test_a_stage_that_fails_twice_is_tried_a_third_time_by_itself(self):
        e = self.start({"breakdown": ["The model answered badly.", "Could not reach OpenRouter"]}, waits=(0.6, 0.05))
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=1, status="queued")
        e.set_running(True)
        j = wait_until(lambda: (lambda j: j if j["retry"] else None)(jobs_by(e)[jid]), msg="waiting to retry")
        self.assertEqual((j["status"], j["note"], j["stage"], j["progress"]), ("queued", "The model answered badly.", 1, 0))
        self.assertEqual((j["retry"]["attempt"], j["retry"]["of"], j["retry"]["in_seconds"]), (2, 3, 1))
        self.assertEqual(e.job_detail(jid)["job"]["retry"], j["retry"])
        self.assertIsNone(e.job_detail(jid)["report"])
        self.assertFalse(any(a["kind"] == "stuck" for a in e.state()["alerts"]))
        wait_until(lambda: jobs_by(e)[jid]["stage"] > 1, msg="past Breakdown")
        self.assertEqual(self.calls["breakdown"], ["The model answered badly.", "Could not reach OpenRouter", "ok"])
        lines = self.lines(e, jid)
        self.assertIn("Breakdown failed (try 1 of 3): The model answered badly. Trying again in 1 s.", lines)
        self.assertIn("Breakdown failed (try 2 of 3): Could not reach OpenRouter. Trying again in 1 s.", lines)
        self.assertEqual([l for l in lines if l.startswith("Breakdown started")], ["Breakdown started", "Breakdown started (try 2 of 3)", "Breakdown started (try 3 of 3)"])
        j = jobs_by(e)[jid]
        self.assertEqual((j["retry"], j["note"]), (None, ""))

    def test_three_failures_stick_the_job_with_a_report_and_retry_gives_three_more(self):
        e = self.start({"voice": ["one", "two", "three", "four", "five", "six"]})
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=3, status="queued", script="x")
        e.set_running(True)
        path = self.stuck(e, jid)
        j = jobs_by(e)[jid]
        self.assertEqual((j["status"], j["note"], j["retry"], j["stage"]), ("stuck", "three", None, 3))
        self.assertEqual(self.calls["voice"], ["one", "two", "three"])
        self.assertTrue(Path(path).is_file() and Path(path).parent == Path(e.state()["folders"]["reports"]))
        lines = self.lines(e, jid)
        self.assertIn("Voice failed (try 3 of 3): three", lines)
        self.assertEqual(lines[-1], f"Stuck after 3 tries. Problem report: {path}")
        self.assertTrue(any(a["kind"] == "stuck" and a["job_id"] == jid for a in e.state()["alerts"]))
        e.set_running(False)
        e.job_action(jid, "retry")
        self.assertEqual((jobs_by(e)[jid]["retry"], e.job_detail(jid)["report"]), (None, None), "a fresh start: no count, no report")
        e.set_running(True)
        second = self.stuck(e, jid)
        self.assertEqual(self.calls["voice"], ["one", "two", "three", "four", "five", "six"], "the user's Retry is three tries again")
        self.assertNotEqual(second, path)
        text = Path(second).read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^- Reason shown to the user: (\w+)$", text, re.M), ["four", "five", "six"], "only the tries since the Retry")

    def test_a_failure_only_the_user_can_cure_is_not_retried(self):
        e = self.start({"voice": ["user"]})
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=3, status="queued", script="x")
        e.set_running(True)
        path = self.stuck(e, jid)
        self.assertEqual(self.calls["voice"], ["user"])
        self.assertEqual(jobs_by(e)[jid]["note"], NEEDS_USER)
        self.assertEqual(self.lines(e, jid)[-2:], [f"Voice failed: {NEEDS_USER}", f"This needs you, so it was not tried again. Problem report: {path}"])
        self.assertIn("did NOT try again by itself", Path(path).read_text(encoding="utf-8"))

    def test_a_stage_that_fails_differently_each_time(self):
        e = self.start({"master": ["crash", "A program failed.", "user"]})
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=4, status="queued", script="x")
        e.set_running(True)
        text = Path(self.stuck(e, jid)).read_text(encoding="utf-8")
        self.assertEqual(self.calls["master"], ["crash", "A program failed.", "user"])
        self.assertEqual(re.findall(r"^- Reason shown to the user: (.+)$", text, re.M),
                         ["Master stopped unexpectedly. Details are in the engine log.", "A program failed.", NEEDS_USER])
        self.assertIn("ZeroDivisionError: boom", text)
        self.assertIn("Master was tried 3 times and failed each time", text)
        self.assertEqual(text.count("Classed as: worth retrying."), 2)
        self.assertEqual(text.count("Classed as: needs the user (not retried)."), 1)

    def test_a_worker_that_crashes_is_retried_and_a_missing_folder_is_not(self):
        e = self.start({"breakdown": ["crash"], "voice": ["folder"]})
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=1, status="queued", script="x")
        e.set_running(True)
        self.stuck(e, jid)
        self.assertEqual((self.calls["breakdown"], self.calls["voice"]), (["crash", "ok"], ["folder"]))
        self.assertEqual(jobs_by(e)[jid]["note"], "Voice could not use a file or folder: X:\\gone\\clip.mp4 (No such file or directory). "
                                                  "Check that the folder is there, that it can be written to and that the drive has room, then press Retry.")
        self.assertIn("Breakdown failed (try 1 of 3): Breakdown stopped unexpectedly. Details are in the engine log. Trying again in 1 s.", self.lines(e, jid))

    def test_the_count_belongs_to_one_stage_and_starts_afresh_at_the_next(self):
        e = self.start({"breakdown": ["a", "b"], "voice": ["c", "d", "e"]})
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=1, status="queued")
        e.set_running(True)
        self.stuck(e, jid)
        self.assertEqual((self.calls["breakdown"], self.calls["voice"], jobs_by(e)[jid]["stage"]), (["a", "b", "ok"], ["c", "d", "e"], 3))
        self.assertIn("Voice failed (try 1 of 3): c. Trying again in 1 s.", self.lines(e, jid))

    def test_the_wait_holds_no_lane(self):
        e = self.start({"breakdown": ["fails"]}, waits=(30, 30))
        e.set_parallel(1)
        first = e.create_job(title="A", channel="c", multiple=2.0, stage=1, status="queued")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[first]["retry"], msg="first job waiting to retry")
        second = e.create_job(title="B", channel="c", multiple=2.0, stage=1, status="queued")
        wait_until(lambda: jobs_by(e)[second]["stage"] > 1, msg="the second job used the lane meanwhile")
        self.assertEqual((jobs_by(e)[first]["status"], jobs_by(e)[first]["stage"]), ("queued", 1))
        self.assertGreater(jobs_by(e)[first]["retry"]["in_seconds"], 20)

    def test_stop_during_the_wait_holds_the_retry_until_start(self):
        e = self.start({"breakdown": ["fails"]}, waits=(0.4, 0.4))
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=1, status="queued")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["retry"], msg="waiting to retry")
        e.set_running(False)
        self.assertEqual(jobs_by(e)[jid]["retry"], {"attempt": 2, "of": 3, "in_seconds": 0})
        time.sleep(1.6)  # well past the wait, and past the dispatcher's next look
        j = jobs_by(e)[jid]
        self.assertEqual((j["status"], j["retry"], self.calls["breakdown"]), ("queued", {"attempt": 2, "of": 3, "in_seconds": 0}, ["fails"]), "nothing retries while Start is off")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] > 1, msg="retried once Start is on")
        self.assertEqual(self.calls["breakdown"], ["fails", "ok"])

    def test_a_job_removed_during_the_wait_is_simply_gone(self):
        e = self.start({"breakdown": ["fails"]}, waits=(0.3, 0.3))
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=1, status="queued")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["retry"], msg="waiting to retry")
        e.job_action(jid, "remove")
        time.sleep(1.5)
        self.assertNotIn(jid, jobs_by(e))
        self.assertEqual(self.calls["breakdown"], ["fails"])
        with e.cond:
            self.assertEqual(e.store.failures(jid, 1), [])
        other = e.create_job(title="B", channel="c", multiple=2.0, stage=1, status="queued")
        wait_until(lambda: jobs_by(e)[other]["stage"] > 1, msg="the engine carries on")

    def test_the_count_survives_a_restart_during_the_wait(self):
        plans = {"breakdown": ["first", "second", "third"]}
        e = self.start(plans, waits=(0.5, 0.05))
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=1, status="queued")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["retry"], msg="waiting to retry")
        e.stop()
        seen = list(self.calls["breakdown"])
        e2 = self.start(plans, waits=(0.05, 0.05))
        j = jobs_by(e2)[jid]
        self.assertEqual((j["status"], j["note"], j["retry"]), ("queued", "first", {"attempt": 2, "of": 3, "in_seconds": 0}))
        e2.set_running(True)
        self.stuck(e2, jid)
        self.assertEqual(seen + self.calls["breakdown"], ["first", "second", "third"], "three tries in all, not three more")
        self.assertIn("Breakdown started (try 2 of 3)", self.lines(e2, jid))
        self.assertEqual(re.findall(r"^- Reason shown to the user: (\w+)$", Path(e2.job_detail(jid)["report"]).read_text(encoding="utf-8"), re.M), ["first", "second", "third"])

    def test_a_try_cut_short_by_a_restart_does_not_count(self):
        e = self.start({"breakdown": []})
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=1, status="working")  # as a crash would leave it
        e.stop()
        e2 = self.start({"breakdown": ["x", "y", "z"]})
        self.assertEqual((jobs_by(e2)[jid]["status"], jobs_by(e2)[jid]["retry"]), ("queued", None))
        e2.set_running(True)
        self.stuck(e2, jid)
        self.assertEqual(self.calls["breakdown"], ["x", "y", "z"])

    def test_the_state_changes_each_second_of_a_countdown(self):
        e = self.start({"breakdown": ["fails"]}, waits=(4.5, 4.5))
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=1, status="queued")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["retry"], msg="waiting to retry")
        seen = set()
        end = time.monotonic() + 8
        while time.monotonic() < end and jobs_by(e)[jid]["stage"] == 1:
            with e.cond:
                e.cond.wait(1.5)  # woken by a change, as the live feed is
                r = e._state_locked()["jobs"][0]["retry"]
            if r:
                seen.add(r["in_seconds"])
        self.assertTrue({3, 2, 1} <= seen, f"each second was sent: {seen}")

    def test_retry_pressed_during_the_wait_means_now_and_keeps_the_count(self):
        e = self.start({"breakdown": ["one", "two", "three"]}, waits=(30, 30))
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=1, status="queued")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["retry"], msg="waiting to retry")
        self.assertEqual(jobs_by(e)[jid]["tries"], 1)
        with self.assertRaises(ApiError) as cm:
            e.job_action(jid, "approve")
        self.assertEqual(cm.exception.status, 409)
        e.job_action(jid, "retry")
        wait_until(lambda: len(self.calls["breakdown"]) == 2 and jobs_by(e)[jid]["retry"], msg="tried again at once, waiting for the third")
        self.assertEqual((jobs_by(e)[jid]["retry"]["attempt"], jobs_by(e)[jid]["tries"]), (3, 2), "the same count, not a fresh one")
        e.set_running(False)
        e.job_action(jid, "retry")
        self.assertEqual((jobs_by(e)[jid]["status"], jobs_by(e)[jid]["retry"]), ("queued", {"attempt": 3, "of": 3, "in_seconds": 0}), "with Start off nothing runs")
        e.set_running(True)
        self.stuck(e, jid)
        self.assertEqual((self.calls["breakdown"], jobs_by(e)[jid]["tries"]), (["one", "two", "three"], 3))
        self.assertIn("Retry requested: not waiting any longer", self.lines(e, jid))
        other = e.create_job(title="B", channel="c", multiple=2.0, stage=1, status="queued")
        e.set_running(False)
        with self.assertRaises(ApiError):
            e.job_action(other, "retry")  # queued, but not waiting to retry: nothing to hurry
        self.assertEqual(jobs_by(e)[other]["tries"], 0)


class AssembleWithoutFootage(FlowCase):
    def plans(self, assemble_runs: list):
        """Assemble marks a shot missing the way the real worker does, then fails; Footage puts it back."""
        runs = {"footage": [], "assemble": []}

        def footage_work(job, ctx):
            runs["footage"].append(1)
            ctx.data.set_shots([{"start": 0, "end": 2, "missing": False, "file": "clip.mp4"}])

        def assemble_work(job, ctx):
            what = assemble_runs.pop(0) if assemble_runs else "ok"
            runs["assemble"].append(what)
            if what == "missing":
                ctx.data.set_shots([{"start": 0, "end": 2, "missing": True, "file": None}])
                ctx.fail(str(assemble.MissingFootage([0])), cause=assemble.MissingFootage([0]))

        stages = [replace(s, work=footage_work) if s.key == "footage" else replace(s, work=assemble_work) if s.key == "assemble" else s
                  for s in instrumented_stages(Gauge(), seconds=0.01)]
        e = self.engine(stages=stages)
        e.retry_waits = (0.05 * e.speed, 0.05 * e.speed)
        quiet(e)
        return e, runs

    def test_a_shot_without_footage_sends_the_job_back_through_footage_by_itself(self):
        e, runs = self.plans(["missing"])
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=7, status="queued", script="x")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 8, msg="at Review")
        self.assertEqual(runs, {"footage": [1], "assemble": ["missing", "ok"]})
        self.assertIn("Assemble failed: a shot has no footage, so the job goes back through Footage by itself", self.lines(e, jid))
        with e.cond:
            self.assertIsNone(e.store.job(jid)["tries"], "nothing is carried past Assemble")

    def test_only_once_then_the_job_is_stuck_and_retry_sends_it_back_as_before(self):
        e, runs = self.plans(["missing", "missing", "missing"])
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=7, status="queued", script="x")
        e.set_running(True)
        self.stuck(e, jid)
        self.assertEqual(runs, {"footage": [1], "assemble": ["missing", "missing"]}, "sent back once, then no rendering again and again")
        self.assertEqual((jobs_by(e)[jid]["stage"], jobs_by(e)[jid]["note"]), (7, "Shot 1 has no footage. Press Retry: the job goes back through Footage to find it again."))
        e.set_running(False)
        e.job_action(jid, "retry")
        self.assertEqual((jobs_by(e)[jid]["stage"], jobs_by(e)[jid]["status"]), (6, "queued"))
        self.assertIn("Retry requested: a shot has no footage, so the job goes back through Footage", self.lines(e, jid))
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 8, msg="at Review")
        self.assertEqual(runs, {"footage": [1, 1, 1], "assemble": ["missing", "missing", "missing", "ok"]}, "the user's Retry is a fresh start: one more send-back is allowed")


# -- what each failure is classed as ------------------------------------------------------------------
class Classes(unittest.TestCase):
    def test_a_failure_is_retried_unless_it_says_otherwise(self):
        self.assertTrue(Failure("x").retry and ModelError("x").retry and VoiceError("x").retry and footage.FootageError("x").retry)
        self.assertFalse(ModelError("x", retry=False).retry)
        self.assertEqual(str(VoiceError("words", retry=False)), "words")
        self.assertTrue(StageFailed("x").retry)
        self.assertTrue(assemble.MissingFootage([2]).retry and voice.TakeNotDownloaded("https://x/y").retry)

    def http(self, code):
        return urllib.error.HTTPError("https://x", code, "no", {}, None)  # type: ignore[arg-type]

    def test_model_calls(self):
        want = {401: False, 402: False, 403: False, 404: False, 429: True, 400: True, 500: True, 502: True, 503: True}
        for code, retry in want.items():
            with self.subTest(code=code), mock.patch.object(openrouter, "key", return_value="k"), \
                    mock.patch.object(openrouter.urllib.request, "urlopen", side_effect=self.http(code)):
                with self.assertRaises(ModelError) as cm:
                    openrouter.chat({"model": "m", "messages": []})
                self.assertEqual(cm.exception.retry, retry)
        with mock.patch.object(openrouter, "key", return_value="k"), mock.patch.object(openrouter.urllib.request, "urlopen", side_effect=OSError("down")):
            with self.assertRaises(ModelError) as cm:
                openrouter.chat({"model": "m", "messages": []})
            self.assertTrue(cm.exception.retry, "the network: worth another go")
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}), mock.patch("winreg.OpenKey", side_effect=OSError(), create=True):
            with self.assertRaises(ModelError) as cm:
                openrouter.key()
            self.assertFalse(cm.exception.retry, "no key: only the user can cure it")
        for reply in ({"error": {"message": "overloaded"}}, {"choices": []}):
            with mock.patch.object(openrouter, "key", return_value="k"), mock.patch.object(openrouter, "_post", return_value=reply):
                with self.assertRaises(ModelError) as cm:
                    openrouter.chat({"model": "m", "messages": []})
                self.assertTrue(cm.exception.retry)

    def test_the_voice_tool(self):
        class Done:
            def __init__(self, code, err="", out="{}"):
                self.returncode, self.stderr, self.stdout = code, err, out

        h = voice.Higgsfield()
        cases = {"Error: 401 Unauthorized": False, "insufficient credits": False, "request timed out": True, "socket hang up": True}
        for said, retry in cases.items():
            with self.subTest(said), mock.patch.object(voice, "find_program", return_value="hf"), mock.patch.object(voice.procs, "run", return_value=Done(1, said)):
                with self.assertRaises(VoiceError) as cm:
                    h.balance()
                self.assertEqual(cm.exception.retry, retry)
        with mock.patch.object(voice, "find_program", return_value="hf"), mock.patch.object(voice.procs, "run", side_effect=OSError("no")):
            with self.assertRaises(VoiceError) as cm:
                h.balance()
            self.assertFalse(cm.exception.retry, "the tool cannot be started")
        with mock.patch.dict(os.environ, {"SHORTS_PIPELINE_HIGGSFIELD": "Z:\\nowhere\\hf.exe"}):
            with self.assertRaises(VoiceError) as cm:
                voice.find_program()
            self.assertFalse(cm.exception.retry)
        dear = FakeVoice(price=voice.CHUNK_CEILING + 1)
        with self.assertRaises(VoiceError) as cm:
            voice.take(dear, "some words to say", Path("x.mp3"), lambda price: None)
        self.assertFalse(cm.exception.retry, "over the ceiling for one take")

    def test_footage_says_per_subject_whether_looking_again_may_help(self):
        subjects = [{"name": "A", "kind": "game", "search": "", "seconds": 5.0, "shots": [0]}, {"name": "B", "kind": "game", "search": "", "seconds": 4.0, "shots": [1]}]

        def find_one(sub, allowed, log):
            if sub["name"] == "A":
                raise footage.FootageError("A trailer could not be downloaded. HTTP Error 503")
            raise footage.FootageError('No official footage was found for "B".', retry=False)

        got = footage.find_for_subjects(subjects, lambda t: None, find_one)
        self.assertEqual((got["sources"], got["retry"]), ({}, {"A": True, "B": False}))
        with mock.patch.dict(os.environ, {"PATH": "", "SHORTS_PIPELINE_YTDLP": ""}), mock.patch.object(footage.shutil, "which", return_value=None):
            with self.assertRaises(footage.FootageError) as cm:
                footage._tool("yt-dlp", "SHORTS_PIPELINE_YTDLP")
            self.assertFalse(cm.exception.retry, "a program that is not installed")
        with mock.patch.object(footage, "library_clips", return_value=[]), mock.patch.object(footage, "search", return_value=[]):
            with self.assertRaises(footage.FootageError) as cm:
                footage.find_sources("B", 5.0, lambda t: None, library=None, cache=Path("nowhere"), model="m")
            self.assertFalse(cm.exception.retry, "a real search that found nothing")

    def test_the_voice_track_and_the_render(self):
        with mock.patch.object(master.shutil, "which", return_value=None):
            with self.assertRaises(master.MasterError) as cm:
                master._ffmpeg()
            self.assertFalse(cm.exception.retry)
        with self.assertRaises(master.MasterError) as cm:
            master.build([], Path("x.wav"), 0.25)
        self.assertFalse(cm.exception.retry)
        with mock.patch.object(assemble.procs, "run", side_effect=assemble.subprocess.TimeoutExpired("ffmpeg", 1)):
            with self.assertRaises(assemble.AssembleError) as cm:
                assemble._run(["ffmpeg"], "The render", 1, "The render took too long.")
            self.assertTrue(cm.exception.retry, "a run that ran out of time may pass next time")
        with mock.patch.object(assemble.procs, "run", side_effect=OSError(2, "not found")):
            with self.assertRaises(assemble.AssembleError) as cm:
                assemble._run(["ffmpeg"], "The render", 1, "late")
            self.assertFalse(cm.exception.retry)
        with self.assertRaises(assemble.AssembleError) as cm:
            assemble.render([], Path("v.wav"), [], [], Path("out.mp4"))
        self.assertFalse(cm.exception.retry)

    def test_a_short_that_is_gone_from_youtube(self):
        page = b'... "playabilityStatus":{"status":"ERROR","reason":"This video is unavailable","errorScreen":{} ...'
        with mock.patch.object(breakdown.scan, "_get", return_value=page), mock.patch.object(openrouter, "key", return_value="k"), \
                mock.patch.object(breakdown, "ask_model", side_effect=AssertionError("no paid call for a Short that is gone")):
            with self.assertRaises(ModelError) as cm:
                breakdown.run("abc123XYZ_-", "m")
        self.assertEqual((str(cm.exception), cm.exception.retry),
                         ("This Short can no longer be watched on YouTube (This video is unavailable), so it cannot be broken down. Remove the job.", False))
        for page in (b'"playabilityStatus":{"status":"OK","playableInEmbed":true', b'"playabilityStatus":{"status":"LOGIN_REQUIRED","reason":"Sign in to confirm you are not a bot"', b"nothing"):
            with mock.patch.object(breakdown.scan, "_get", return_value=page):
                self.assertEqual(breakdown.unavailable("abc123XYZ_-"), "")


class WhatAStageDid(unittest.TestCase):
    def test_model_calls_failed_programs_and_helper_threads_all_land_in_one_record(self):
        reply = {"choices": [{"message": {"content": "the raw reply"}}], "usage": {"cost": 0.002}}
        body = {"model": "m/x", "messages": [{"role": "system", "content": "the rules"}, {"role": "user", "content": [
            {"type": "text", "text": "the question"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}]}]}
        with trace.recording() as did:
            with mock.patch.object(openrouter, "key", return_value="k"), mock.patch.object(openrouter, "_post", return_value=reply):
                procs.together([lambda: openrouter.chat(body), lambda: trace.note("fact", what="from a helper thread", value=1)])
            with mock.patch.object(openrouter, "key", return_value="k"), mock.patch.object(openrouter, "_post", side_effect=ModelError("Could not reach OpenRouter.")):
                with self.assertRaises(ModelError):
                    openrouter.chat(body)
            done = procs.run([sys.executable, "-c", "import sys; sys.stderr.write('x' * 5000 + ' the last words'); sys.exit(3)"], capture_output=True, text=True)
            procs.run([sys.executable, "-c", "pass"], capture_output=True, text=True)  # a program that ends well is not noted
        self.assertEqual(done.returncode, 3)
        items = {(i["kind"], i.get("what") or i.get("how") or ("error" if "error" in i else "reply")): i for i in did.items()}
        self.assertEqual(set(items), {("model", "reply"), ("fact", "from a helper thread"), ("model", "error"), ("program", "ended with code 3")})
        call = items[("model", "reply")]
        self.assertEqual((call["model"], call["sent"], call["reply"], call["cost"]), ("m/x", "the question\n[image_url]", "the raw reply", 0.002), "the user part only, pictures named not copied")
        self.assertEqual(items[("model", "error")]["error"], "Could not reach OpenRouter.")
        program = items[("program", "ended with code 3")]
        self.assertTrue(program["printed"].endswith(" the last words") and program["printed"].startswith("[the first ") and len(program["printed"]) < 3200, "the END of what it printed")
        self.assertIn("sys.exit(3)", program["command"])
        self.assertIsNone(trace.current(), "nothing is recorded outside a stage")
        trace.note("fact", what="dropped")  # and noting then is harmless
        self.assertEqual(trace.head("a" * 30, 10), "aaaaaaaaaa\n[... cut here: 20 more characters were not kept]")


# -- the real workers under automatic retry -----------------------------------------------------------
def a_breakdown() -> dict:
    return dict(breakdown.read(short(40), 40.0)[0], real_seconds=40.0)


class WorkersUnderRetry(EngineCase):
    def start(self, swap: dict, service=None):
        self.svc = service or FakeVoice()
        stages = [replace(s, work=swap[s.key]) if s.key in swap else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        e = self.engine(stages=stages, voice_service=self.svc)
        e.retry_waits = (0.05 * e.speed, 0.05 * e.speed)
        quiet(e)
        return e

    def job(self, e, stage, **kw):
        jid = e.create_job(**dict(dict(title="Real Short", channel="Moxsy", multiple=3.0, stage=stage, status="queued", video_id="abc123XYZ_-"), **kw))
        with e.cond:
            e.store.update_job(jid, breakdown=a_breakdown())
        return jid

    @staticmethod
    def lines(e, jid):
        return [h["text"] for h in e.job_detail(jid)["history"]]

    def test_breakdown_says_once_that_times_were_read_as_minutes_and_seconds(self):
        def runner(video_id, model):
            b, notes = breakdown.read(REAL_REPLY, REAL_SECONDS)
            return {"breakdown": b, "problems": breakdown.problems(b, REAL_SECONDS), "notes": notes, "real_seconds": REAL_SECONDS, "model": model,
                    "cost": 0.004, "tokens_in": 7094, "tokens_out": 1589}

        e = self.start({"breakdown": make_breakdown(runner)})
        jid = e.create_job(title="Real Short", channel="Moxsy", multiple=3.0, stage=1, status="queued", video_id="49zIltR__Ss")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] > 1, msg="past Breakdown at the first try")
        lines = self.lines(e, jid)
        self.assertEqual(lines.count("The model wrote the Short's length as 116, meaning 1:16, so it was read as 76 s."), 1)
        self.assertIn("17 transcript lines, 7 beats, 15 on-screen notes", lines)
        self.assertFalse(any("failed" in l for l in lines))

    def test_breakdown_that_fails_its_checks_costs_two_calls_a_try_and_six_at_most(self):
        calls = []

        def runner(video_id, model):
            calls.append(1)
            b = breakdown.read(short(40, total=lambda t: 140), 40.0)[0]
            return {"breakdown": b, "problems": breakdown.problems(b, 40.0), "notes": [], "real_seconds": 40.0, "model": model, "cost": 0.004, "tokens_in": 1, "tokens_out": 1}

        e = self.start({"breakdown": make_breakdown(runner)})
        jid = e.create_job(title="Real Short", channel="Moxsy", multiple=3.0, stage=1, status="queued", video_id="abc123XYZ_-")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="stuck")
        self.assertEqual(len(calls), 6)
        self.assertEqual(e.job_detail(jid)["cost"], 0.024, "every call is counted on the job")

    def test_a_refused_key_is_one_call_and_no_retry(self):
        calls = []

        def runner(*a):
            calls.append(1)
            raise ModelError("OpenRouter rejected the key. Check OPENROUTER_API_KEY, then press Retry.", retry=False)

        for key, worker, stage in (("breakdown", make_breakdown(runner), 1), ("script", make_script(runner), 2), ("shots", shots_worker(runner), 5)):
            with self.subTest(key):
                calls.clear()
                e = self.start({key: worker})
                jid = self.job(e, stage)
                with e.cond:
                    e.store.update_job(jid, master={"lufs": -14, "peak": -1, "seconds": 4.0, "chunks": [{"index": 0, "start": 0.0, "end": 4.0}]},
                                       breakdown=None if key == "breakdown" else a_breakdown())
                    e.store.replace_chunks(jid, ["Some words to say here."])
                e.set_running(True)
                wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="stuck")
                self.assertEqual(len(calls), 1)
                self.assertIn("OpenRouter rejected the key", jobs_by(e)[jid]["note"])
                e.stop()

    def test_a_draft_that_fails_its_checks_is_written_again_not_sent_on(self):
        drafts = []

        def runner(b, model, previous, feedback):
            drafts.append(previous)
            good = len(drafts) == 5
            return {"script": f"draft {len(drafts)}", "problems": [] if good else ["It is too close to the original."], "match": 70 if good else 90,
                    "cost": 0.01, "tokens_in": 1, "tokens_out": 1}

        e = self.start({"script": make_script(runner)})
        jid = self.job(e, 2)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] > 2, msg="past Script")
        self.assertEqual(drafts, ["", "", "", "", ""], "each try starts from an empty editor: no failed draft was left in it")
        self.assertEqual(e.job_detail(jid)["script"]["text"], "draft 5", "the draft that passed is the one that went on")
        self.assertEqual(e.job_detail(jid)["cost"], 0.05)

    def test_after_the_last_try_the_failed_draft_is_left_for_the_user(self):
        drafts = []

        def runner(b, model, previous, feedback):
            drafts.append(1)
            return {"script": f"draft {len(drafts)}", "problems": ["It is too close to the original."], "match": 90, "cost": 0.01, "tokens_in": 1, "tokens_out": 1}

        e = self.start({"script": make_script(runner)})
        jid = self.job(e, 2)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="stuck")
        self.assertEqual(len(drafts), 6, "two drafts a try, three tries")
        d = e.job_detail(jid)
        self.assertEqual((d["script"]["text"], d["script"]["editable"]), ("draft 6", True))
        self.assertEqual(d["job"]["note"], "The draft failed its checks twice. It is too close to the original. It is in the editor: fix it and press Retry, or press Rewrite.")
        e.save_script(jid, "fixed by hand")
        e.job_action(jid, "retry")
        wait_until(lambda: jobs_by(e)[jid]["stage"] > 2, msg="past Script")
        self.assertEqual((len(drafts), e.job_detail(jid)["script"]["text"]), (6, "fixed by hand"), "Retry pays for nothing and sends on the user's text")

    def test_a_voice_retry_never_buys_a_finished_chunk_again(self):
        class Flaky(FakeVoice):
            def generate(self, text, dest):
                if text.startswith("Second") and sum(1 for t in self.tried if t.startswith("Second")) < 2:
                    self.tried.append(text)
                    raise VoiceError("Higgsfield took too long to answer.")
                self.tried.append(text)
                super().generate(text, dest)

        svc = Flaky()
        svc.tried = []
        e = self.start({"voice": real_voice}, svc)
        jid = self.job(e, 3, script="First beat of it.\n\nSecond beat of it.\n\nThird beat of it.")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] > 3, msg="past Voice")
        self.assertEqual(svc.made, ["First beat of it.", "Second beat of it.", "Third beat of it."], "each chunk bought exactly once")
        self.assertEqual(svc.tried.count("First beat of it."), 1)
        self.assertEqual(e.job_detail(jid)["credits"], 0.6)
        self.assertIn("Voice failed (try 1 of 3): Chunk 2: Higgsfield took too long to answer. Trying again in 1 s.", self.lines(e, jid))
        self.assertEqual(e.state()["spend"]["today"], 1.0, "a take that was asked for counts against the day whether or not it arrived")

    def test_footage_retries_a_failed_download_but_not_an_empty_search(self):
        plan = [{"start": 0.0, "end": 2.0, "what": "x", "kind": "gameplay", "words": "a b", "chunk": 0, "game": "Some Game", "subject": "Some Game",
                 "subject_kind": "game", "search": "", "missing": False, "file": None, "at": None}]
        for error, tries in ((footage.FootageError("A trailer could not be downloaded. HTTP Error 503"), 3),
                             (footage.FootageError('No official footage was found for "Some Game".', retry=False), 1)):
            with self.subTest(str(error)):
                calls = []

                def find_sources(*a, **kw):
                    calls.append(1)
                    raise error

                e = self.start({"footage": footage_worker()})
                jid = self.job(e, 6, shots=plan)
                with mock.patch.object(footage, "find_sources", find_sources):
                    e.set_running(True)
                    wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="stuck")
                self.assertEqual((len(calls), jobs_by(e)[jid]["note"]), (tries, str(error)))
                e.stop()


# -- C. problem reports ---------------------------------------------------------------------------------
class Reports(FlowCase):
    def test_what_a_report_holds(self):
        e = self.start({"voice": ["The tool said no.", "crash", "The tool said no."]})
        jid = e.create_job(title='My "Only" Issue: with <GTA 6>?', channel="JorRaptor", multiple=3.2, stage=3, status="queued", script="One.\n\nTwo.", video_id="49zIltR__Ss")
        e.set_running(True)
        path = Path(self.stuck(e, jid))
        self.assertRegex(path.name, r"^\d{4}-\d{2}-\d{2} \d{6} job %d voice - My Only Issue with GTA 6\.md$" % jid)
        self.assertEqual([p.name for p in path.parent.iterdir()], [path.name], "written whole: nothing half-written is left beside it")
        text = path.read_bytes().decode("utf-8")
        for part in (f"# Problem report: job {jid} stuck at Voice", "was tried 3 times and failed each time", "## Where to look", "`engine/voice.py`", "## Versions", "- Engine: ",
                     "- Python: 3.", "- ffmpeg: ", "- yt-dlp: ", "- Higgsfield tool: ", "- Source Short: https://www.youtube.com/shorts/49zIltR__Ss", "- Channel: JorRaptor",
                     "- Model cost so far: $0.0000", "- Higgsfield credits so far: 0", "### Try 1, failed 20", "### Try 3, failed 20", "- Raised as: `ctx.fail (the stage stopped itself)`. Classed as: worth retrying.",
                     "- Raised as: `ZeroDivisionError`", 'raise ZeroDivisionError("boom")', "What the worker saw: a fact for the report", "## Inputs of the Voice stage",
                     "## The job's history (complete)", "Voice failed (try 1 of 3): The tool said no. Trying again in 1 s.", "## Settings in force", "- Start switch: on",
                     "- Approve scripts: off", "breakdown = `google/gemini-3.1-flash-lite`", "daily cap 25 credits", f"- Folder: reports: `{path.parent}`", "## Engine log, the last lines about this job",
                     f"job {jid}: Voice failed (try 2 of 3, retry): Voice stopped unexpectedly", "## About this file"):
            self.assertIn(part, text)
        self.assertEqual(e.job_detail(jid)["report"], str(path))
        self.assertEqual(e.state()["folders"]["reports"], str(Path(self.dir) / "reports"))

    def test_no_secret_reaches_a_report(self):
        key = "sk-or-v1-0123456789abcdef0123456789abcdef"

        def work(job, ctx):
            ctx.progress(10)
            trace.note("model", model="m", sent=f"Authorization: Bearer {key}", reply=f'the key is {key} and "api_key": "hunter2hunter2"', cost=0.0)
            trace.note("program", command=f"curl http://127.0.0.1:8791/api/events?token=tok-123456 -H 'X-Token: tok-123456'", how="ended with code 1", printed="token=tok-123456")
            ctx.fail(f"It said {key}.", retry=False)

        stages = [replace(s, work=work) if s.key == "voice" else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        e = self.engine(stages=stages)
        quiet(e)
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=3, status="queued", script="x")
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": key, "SHORTS_PIPELINE_TOKEN": "tok-123456"}):
            e.set_running(True)
            text = Path(self.stuck(e, jid)).read_text(encoding="utf-8")
        for secret in (key, "tok-123456", "hunter2hunter2", "0123456789abcdef"):
            self.assertNotIn(secret, text)
        self.assertIn("token=<hidden>", text)
        self.assertNotIn("OPENROUTER_API_KEY=", text, "no dump of the environment")

    def test_the_folder_keeps_the_newest_two_hundred_and_touches_nothing_else(self):
        folder = Path(self.dir) / "r"
        folder.mkdir()
        (folder / "my notes.md").write_text("mine", encoding="utf-8")
        (folder / "2026-01-01 000000 job 1 voice - not a report.txt").write_text("mine", encoding="utf-8")
        for i in range(report.KEEP + 4):
            p = folder / f"2026-01-01 {i:06d} job {i} voice - Old.md"
            p.write_text("old", encoding="utf-8")
            os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))
        new = report.write(folder, report.file_name(time.localtime(), 7, "voice", "New"), "new")
        names = sorted(p.name for p in folder.iterdir())
        self.assertEqual(len([n for n in names if report.NAME.fullmatch(n)]), report.KEEP)
        self.assertIn(new.name, names)
        self.assertNotIn("2026-01-01 000004 job 4 voice - Old.md", names)
        self.assertIn("2026-01-01 000005 job 5 voice - Old.md", names)
        self.assertTrue({"my notes.md", "2026-01-01 000000 job 1 voice - not a report.txt"} <= set(names))
        self.assertEqual(new.read_bytes(), b"new")

    def test_a_folder_that_cannot_be_written_to_still_sticks_the_job_and_says_so(self):
        e = self.start({"voice": ["user"]})
        blocker = Path(self.dir) / "a file, not a folder"
        blocker.write_text("x", encoding="utf-8")
        e.reports_dir = blocker / "reports"
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=3, status="queued", script="x")
        e.set_running(True)
        wait_until(lambda: any("could not be written" in l for l in self.lines(e, jid)), msg="the history line")
        self.assertEqual((jobs_by(e)[jid]["status"], e.job_detail(jid)["report"]), ("stuck", None))
        self.assertIn(f"The problem report could not be written to {blocker / 'reports'}. Details are in the engine log.", self.lines(e, jid))

    def test_the_breakdown_report_shows_the_raw_reply_and_what_the_checks_compared(self):
        """The real failure, replayed: the captured reply read the old way (before minutes and seconds were understood)."""
        reply = {"choices": [{"message": {"content": REAL_REPLY}}], "usage": {"cost": 0.004157, "prompt_tokens": 7094, "completion_tokens": 1589}}
        e = self.engine(stages=[replace(s, work=make_breakdown()) if s.key == "breakdown" else s for s in instrumented_stages(Gauge(), seconds=0.01)])
        e.retry_waits = (0.05 * e.speed, 0.05 * e.speed)
        quiet(e)
        jid = e.create_job(title="My Only Issue With GTA 6...", channel="JorRaptor", multiple=3.2, stage=1, status="queued", video_id="49zIltR__Ss", views=248288)
        with mock.patch.object(breakdown, "as_clock", lambda v: None), mock.patch.object(breakdown, "video_seconds", return_value=REAL_SECONDS), \
                mock.patch.object(openrouter, "key", return_value="k"), mock.patch.object(openrouter, "_post", return_value=reply) as post:
            e.set_running(True)
            wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="stuck")
            text = Path(wait_until(lambda: e.job_detail(jid)["report"], msg="the report")).read_text(encoding="utf-8")
        self.assertEqual(post.call_count, 6)
        self.assertEqual(jobs_by(e)[jid]["note"], "The breakdown failed its checks twice. The model thought the Short is 116 s long; it is 75 s.")
        self.assertEqual(text.count('"duration_seconds": 116,'), 6, "the raw reply of every call, as the model sent it")
        self.assertIn('{"start": 73, "end": 76, "text": "Words of line 17."}', text)
        self.assertIn("The Short's real length, from its YouTube page: 75.0 s", text)
        self.assertIn("The reply was read as: duration_seconds 116.0; 17 transcript lines, the last ending at 76.0 s; 7 beats, the last ending at 76.0 s.", text)
        self.assertIn("[video: https://www.youtube.com/watch?v=49zIltR__Ss]", text)
        self.assertIn("You are breaking down a YouTube Short", text)
        self.assertEqual(text.count("You are breaking down a YouTube Short"), 1, "the same request is quoted once, not six times")
        self.assertIn("Every try failed with the same words, so this is probably not bad luck", text)
        self.assertIn("breakdown.read(RAW_REPLY_TEXT, REAL_SECONDS)", text)
        self.assertEqual(e.job_detail(jid)["cost"], round(6 * 0.004157, 4))


class ReportsSetting(Harness):
    def test_the_reports_folder_is_a_setting_like_the_other_folders(self):
        self.assertEqual(self.eng.state()["folders"]["reports"], str(Path(self.dir) / "reports"))
        target = Path(self.dir) / "elsewhere" / "reports"
        status, body, _ = self.call("POST", "/api/settings", {"reports_dir": str(target)})
        self.assertEqual((status, body["folders"]["reports"]), (200, str(target)))
        self.assertTrue(target.is_dir(), "created if missing")
        self.assertEqual(self.call("POST", "/api/settings", {"reports_dir": "relative\\path"})[0], 400)
        self.assertEqual(self.call("POST", "/api/settings", {"reports_dir": ""})[0], 400)
        self.assertEqual(self.eng.state()["folders"]["reports"], str(target), "a refused folder changes nothing")
        e2 = self.engine(data=self.dir, start=False)
        self.assertEqual(e2.state()["folders"]["reports"], str(target), "kept across a restart")

    def test_the_job_detail_always_has_a_report_field(self):
        jid = self.eng.create_job(title="A", channel="c", multiple=2.0)
        status, body, _ = self.call("GET", f"/api/jobs/{jid}")
        self.assertEqual((status, body["report"], body["job"]["retry"], body["job"]["tries"]), (200, None, None, 0))
        self.assertIsNone(self.call("GET", "/api/state")[1]["jobs"][0]["retry"])


# -- D. script approval -----------------------------------------------------------------------------------
class ScriptApproval(FlowCase):
    def gate(self, e):
        return {s["key"]: s["gate"] for s in e.state()["stages"]}

    def test_off_by_default_a_picked_short_runs_through_script_without_stopping(self):
        e = self.start({})
        self.assertIs(e.state()["approve_scripts"], False)
        self.assertEqual((self.gate(e)["script"], self.gate(e)["review"]), (False, True))
        jid = e.create_job(title="A", channel="c", multiple=2.0)
        e.job_action(jid, "pick")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 8, msg="at Review")
        self.assertEqual(jobs_by(e)[jid]["status"], "waiting", "Review always waits")
        lines = self.lines(e, jid)
        self.assertNotIn("Script ready, waiting for your OK", lines)
        self.assertLess(lines.index("Script finished"), lines.index("Voice started"))

    def test_on_it_waits_at_script_as_before(self):
        e = self.start({})
        e.set_approve_scripts(True)
        self.assertEqual((e.state()["approve_scripts"], self.gate(e)["script"], self.gate(e)["review"]), (True, True, True))
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=1, status="queued")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "waiting", msg="waiting")
        self.assertEqual(jobs_by(e)[jid]["stage"], 2)
        self.assertIn("Script ready, waiting for your OK", self.lines(e, jid))
        e.job_action(jid, "approve")
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 8, msg="at Review")

    def test_turned_off_while_a_job_waits_it_moves_on_by_itself(self):
        e = self.start({})
        e.set_approve_scripts(True)
        jid = e.create_job(title="A", channel="c", multiple=2.0, stage=1, status="queued")
        empty = e.create_job(title="B", channel="c", multiple=2.0, stage=2, status="waiting", script="  ")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "waiting", msg="waiting at Script")
        e.set_running(False)
        e.set_approve_scripts(False)
        self.assertEqual((jobs_by(e)[jid]["stage"], jobs_by(e)[jid]["status"]), (3, "queued"), "it was waiting only for the gate")
        self.assertIn("Script approval is off, so this job carries on by itself", self.lines(e, jid))
        self.assertEqual((jobs_by(e)[empty]["stage"], jobs_by(e)[empty]["status"]), (2, "waiting"), "an empty script has nothing to voice: it stays")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 8, msg="at Review")

    def test_turned_on_mid_flight_only_touches_jobs_that_have_not_passed_script(self):
        e = self.start({})
        past = e.create_job(title="Past", channel="c", multiple=2.0, stage=4, status="queued", script="x")
        coming = e.create_job(title="Coming", channel="c", multiple=2.0, stage=1, status="queued")
        e.set_approve_scripts(True)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[past]["stage"] == 8 and jobs_by(e)[coming]["status"] == "waiting", msg="one through, one waiting")
        self.assertEqual(jobs_by(e)[coming]["stage"], 2)

    def test_a_database_from_before_the_setting(self):
        e = self.start({}, start=False)
        with e.cond:
            waiting = e.store.create_job("Waiting since the old version", "c", 2.0, stage=2, status="waiting", script="An old draft.")
            e.store._x("DELETE FROM settings WHERE key='approve_scripts'")
        e.stop()
        e2 = self.start({}, start=False)
        self.assertEqual((jobs_by(e2)[waiting]["stage"], jobs_by(e2)[waiting]["status"], e2.state()["approve_scripts"]), (3, "queued", False))
        self.assertIs(e2.state()["running"], False, "and nothing is voiced until Start is pressed")
        e2.stop()
        # Chosen on: a job waiting at Script stays there across a restart, and Approve still works on it.
        e3 = self.start({})
        e3.set_approve_scripts(True)
        held = e3.create_job(title="Held", channel="c", multiple=2.0, stage=2, status="waiting", script="A draft.")
        e3.stop()
        e4 = self.start({})
        self.assertEqual((jobs_by(e4)[held]["status"], e4.state()["approve_scripts"]), ("waiting", True))
        e4.job_action(held, "approve")
        self.assertEqual(jobs_by(e4)[held]["stage"], 3)
        # Chosen off: a job left waiting at Script (a sample job, or one with a script emptied by hand) is not pushed on at start-up.
        e4.set_approve_scripts(False)
        e4.stop()
        e5 = self.start({}, start=False)
        with e5.cond:
            sample = e5.store.create_job("Sample", "c", 2.0, stage=2, status="waiting", script="A draft.")
        e5.stop()
        e6 = self.start({}, start=False)
        self.assertEqual(jobs_by(e6)[sample]["status"], "waiting")
        e6.job_action(sample, "approve")
        self.assertEqual(jobs_by(e6)[sample]["stage"], 3, "Approve works whatever the setting")

    def test_with_the_gate_off_the_voice_cap_and_ceiling_still_stop_the_spending(self):
        script = "First beat of it.\n\nSecond beat of it.\n\nThird beat of it.\n\nFourth beat of it."
        for price, cap, bought, note in ((1.9, 5.0, 2, "Chunk 3: Today's voice budget is used up: 3.8 of 5 credits spent and this take costs 1.9. Raise the cap in the top bar, or carry on tomorrow."),
                                         (2.5, 50.0, 0, "Chunk 1: Higgsfield quoted 2.5 credits for one chunk, above the 2 credit ceiling. Nothing was spent on it.")):
            with self.subTest(price=price):
                svc = FakeVoice(price=price)

                def write(job, ctx):
                    ctx.data.set_script(script)

                stages = [replace(s, work=real_voice) if s.key == "voice" else replace(s, work=write) if s.key == "script" else s for s in instrumented_stages(Gauge(), seconds=0.01)]
                e = self.engine(stages=stages, voice_service=svc)
                e.retry_waits = (0.05 * e.speed, 0.05 * e.speed)
                quiet(e)
                e.set_credit_cap(cap)
                before = e.state()["spend"]["today"]
                jid = e.create_job(title="Real Short", channel="Moxsy", multiple=3.0, video_id="abc123XYZ_-")
                with e.cond:
                    e.store.update_job(jid, breakdown=a_breakdown())
                e.job_action(jid, "pick")
                e.set_running(True)  # nobody approves anything from here on
                self.stuck(e, jid)
                j = jobs_by(e)[jid]
                self.assertEqual((j["stage"], j["note"], len(svc.made)), (3, note, bought))
                self.assertEqual(e.state()["spend"]["today"], round(before + price * bought, 3))
                self.assertEqual(len([l for l in self.lines(e, jid) if l.startswith("Voice started")]), 1, "a limit is not retried: only the user can lift it")
                e.stop()


class ScriptApprovalSetting(Harness):
    def test_the_setting_over_http(self):
        self.assertIs(self.call("GET", "/api/state")[1]["approve_scripts"], False)
        status, body, _ = self.call("POST", "/api/settings", {"approve_scripts": True})
        self.assertEqual((status, body["approve_scripts"], [s["gate"] for s in body["stages"] if s["key"] in ("script", "review")]), (200, True, [True, True]))
        self.assertIs(self.engine(data=self.dir, start=False).state()["approve_scripts"], True, "kept across a restart")
        status, body, _ = self.call("POST", "/api/settings", {"approve_scripts": False})
        self.assertEqual((status, body["approve_scripts"], [s["gate"] for s in body["stages"] if s["key"] in ("script", "review")]), (200, False, [False, True]))
        for bad in ("yes", 1, None):
            status, body, _ = self.call("POST", "/api/settings", {"approve_scripts": bad})
            self.assertEqual((status, body), (400, {"error": "approve_scripts must be true or false."}))
        self.assertEqual(self.call("POST", "/api/settings", {})[0], 400)


if __name__ == "__main__":
    unittest.main()
