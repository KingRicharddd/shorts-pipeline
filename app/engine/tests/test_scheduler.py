"""Scheduler behaviour: lanes, priority, gates, pause, durability, failure and retry (the scan has its own file)."""
from __future__ import annotations

import engine
import threading
import time

from engine.samples import REWRITES
from engine.seed import STUCK_NOTE
from engine.stages import STAGES, make_master, make_shots

from .helpers import EngineCase, Gauge, instrumented_stages, jobs_by, quiet, wait_until

LANE = {s.id: s.lane for s in STAGES}
SCRIPT = REWRITES[0]


class Sampler:
    """Polls the engine's own job table and records the peak number of `working` jobs per lane."""

    def __init__(self, engine) -> None:
        self.e = engine
        self.peak = {"gpu": 0, "net": 0, "cpu": 0, "all": 0}
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                jobs = self.e.state()["jobs"]
            except Exception:
                return
            cnt = {"gpu": 0, "net": 0, "cpu": 0}
            n = 0
            for j in jobs:
                if j["status"] == "working":
                    cnt[LANE[j["stage"]]] += 1
                    n += 1
            for k, v in cnt.items():
                self.peak[k] = max(self.peak[k], v)
            self.peak["all"] = max(self.peak["all"], n)
            time.sleep(0.002)

    def stop(self) -> None:
        self._stop.set()
        self._t.join(1)


def add(e, stage, status="queued", n=1, **kw):
    ids = []
    for i in range(n):
        ids.append(e.create_job(title=f"job s{stage} #{i}", channel="Moxsy", multiple=3.0, stage=stage, status=status, script=SCRIPT, **kw))
    return ids


class LaneTests(EngineCase):
    def test_gpu_lane_never_exceeds_one_even_with_parallel_4(self):
        g = Gauge()
        e = self.engine(speed=1.0, stages=instrumented_stages(g, 0.06))
        quiet(e)
        e.set_parallel(4)
        add(e, 1, n=3)          # breakdown (net), stops at the script gate
        add(e, 7, n=3)          # assemble (gpu)
        add(e, 3, n=2)          # net, will flow on to gpu stage 7 later
        s = Sampler(e)
        e.set_running(True)
        wait_until(lambda: all(j["status"] == "waiting" for j in e.state()["jobs"]), timeout=15, msg="all jobs parked at a gate")
        s.stop()
        self.assertEqual(g.peak["gpu"], 1, "instrumented workers overlapped on the gpu lane")
        self.assertLessEqual(s.peak["gpu"], 1, "job table showed two gpu jobs working at once")
        self.assertGreaterEqual(g.runs["gpu"], 3 + 2)  # every assemble ran, plus the two that flowed in

    def test_net_lane_respects_parallel_and_runtime_changes(self):
        g = Gauge()
        e = self.engine(speed=1.0, stages=instrumented_stages(g, 0.12))
        quiet(e)
        e.set_parallel(1)
        add(e, 5, n=20)  # shots (net) -> footage (net) -> assemble (gpu)...
        e.set_running(True)
        wait_until(lambda: g.cur["net"] == 1, msg="first net job")
        time.sleep(0.4)
        self.assertEqual(g.peak["net"], 1)

        e.set_parallel(3)  # raising it takes effect while running
        wait_until(lambda: g.peak["net"] >= 3, timeout=4, msg="net lane to widen to 3")
        self.assertLessEqual(g.peak["net"], 3)

        e.set_parallel(1)  # lowering it: running jobs finish, no new ones start above the limit
        wait_until(lambda: g.cur["net"] <= 1, timeout=4, msg="net lane to drain to 1")
        g.reset_peak()
        time.sleep(0.5)
        self.assertLessEqual(g.peak["net"], 1)
        self.assertGreaterEqual(g.runs["net"], 6)

    def test_total_working_never_exceeds_parallel_plus_one(self):
        g = Gauge()
        e = self.engine(speed=1.0, stages=instrumented_stages(g, 0.05))
        quiet(e)
        e.set_parallel(2)
        add(e, 7, n=2)   # gpu
        add(e, 4, n=2)   # cpu
        add(e, 6, n=4)   # net
        s = Sampler(e)
        e.set_running(True)
        wait_until(lambda: all(j["status"] == "waiting" for j in e.state()["jobs"]), timeout=15, msg="all jobs parked")
        s.stop()
        self.assertLessEqual(g.peak["all"], 3)
        self.assertLessEqual(s.peak["all"], 3)
        self.assertEqual(g.peak["all"], 3, "the cap should actually be reached with this much queued work")
        self.assertLessEqual(g.peak["cpu"], 1)

    def test_prefers_furthest_along_then_oldest(self):
        net_starts: list[tuple[int, int]] = []
        from dataclasses import replace

        def tracking(st):
            inner = st.work
            if inner is None or st.lane != "net":
                return st

            def work(job, ctx):
                net_starts.append((job.id, job.stage))
                inner(job, ctx)

            return replace(st, work=work)

        e = self.engine(speed=1.0, stages=[tracking(s) for s in instrumented_stages(Gauge(), 0.05)])
        quiet(e)
        e.set_parallel(1)  # one net job at a time, so the order of starts is the scheduler's choice
        early = add(e, 3, n=2)      # older, less far along
        late = add(e, 6, n=2)       # newer, further along
        e.set_running(True)
        wait_until(lambda: len(net_starts) >= 8, msg="all eight net starts")
        self.assertEqual(net_starts[0], (late[0], 6), "furthest along wins even though it is the newer job")
        self.assertEqual(net_starts[1], (late[1], 6), "ties go to the oldest")


class GateTests(EngineCase):
    def test_script_gate_then_review_gate_and_the_finished_count(self):
        e = self.engine(speed=300.0, approve_scripts=True)
        quiet(e)
        a = e.create_job(title="A", channel="Moxsy", multiple=3.0)
        b = e.create_job(title="B", channel="Moxsy", multiple=3.0)
        e.job_action(a, "pick")
        e.job_action(b, "pick")
        e.set_running(True)

        wait_until(lambda: jobs_by(e)[a]["status"] == "waiting", msg="A at the script gate")
        ja = jobs_by(e)[a]
        self.assertEqual((ja["stage"], ja["progress"]), (2, 100))
        time.sleep(0.3)  # it must stay put without approval
        ja = jobs_by(e)[a]
        self.assertEqual((ja["stage"], ja["status"]), (2, "waiting"))
        self.assertEqual(e.job_detail(a)["script"]["text"], REWRITES[0])

        e.job_action(a, "approve")
        wait_until(lambda: jobs_by(e)[a]["stage"] == 8, msg="A to reach review")
        ja = jobs_by(e)[a]
        self.assertEqual((ja["status"], ja["progress"]), ("waiting", 100))
        d = e.job_detail(a)
        self.assertGreaterEqual(len(d["chunks"]), 5)
        self.assertTrue(all(c["status"] == "ready" and c["take"] == 1 for c in d["chunks"]))
        self.assertIsNotNone(d["master"])
        self.assertGreaterEqual(len(d["shots"]), 4)

        e.job_action(a, "approve")
        self.assertEqual(jobs_by(e)[a]["status"], "done")
        self.assertEqual(e.state()["today"], {"finished": 1, "goal": 3})
        self.assertEqual(e.job_detail(a)["history"][-1]["text"], "Approved", "a sample job has no file to save")

        wait_until(lambda: jobs_by(e)[b]["status"] == "waiting" and jobs_by(e)[b]["stage"] == 2, msg="B at script gate")
        e.job_action(b, "approve")
        wait_until(lambda: jobs_by(e)[b]["stage"] == 8 and jobs_by(e)[b]["status"] == "waiting", msg="B at review")
        e.job_action(b, "approve")
        self.assertEqual(e.state()["today"]["finished"], 2)

    def test_the_daily_goal_is_a_count_not_a_limit_and_removing_takes_one_off(self):
        e = self.engine(start=False)
        ids = [e.create_job(title=f"R{i}", channel="x", multiple=3.0, stage=8, status="waiting", progress=100) for i in range(4)]
        for i in ids:
            e.job_action(i, "approve")
        self.assertEqual(e.state()["today"], {"finished": 4, "goal": 3}, "a fourth Short in a day is allowed")
        e.job_action(ids[0], "remove")
        self.assertEqual(e.state()["today"]["finished"], 3)

    def test_empty_script_cannot_be_approved(self):
        from engine.errors import ApiError
        e = self.engine(start=False)
        j = e.create_job(title="E", channel="x", multiple=3.0, stage=2, status="waiting", progress=100, script="  \n")
        with self.assertRaises(ApiError) as cm:
            e.job_action(j, "approve")
        self.assertEqual(cm.exception.status, 409)


class ScriptAndChunkTests(EngineCase):
    def test_rewrite_rotates_variants_and_keeps_user_text_safe(self):
        e = self.engine(speed=300.0, approve_scripts=True)
        quiet(e)
        j = e.create_job(title="S", channel="x", multiple=3.0, stage=1, status="queued")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[j]["stage"] == 2 and jobs_by(e)[j]["status"] == "waiting", msg="script gate")
        seen = [e.job_detail(j)["script"]["text"]]
        for _ in range(3):
            e.job_action(j, "rewrite")
            seen.append(e.job_detail(j)["script"]["text"])  # the new variant is there at once, never a blank editor
            wait_until(lambda: jobs_by(e)[j]["status"] == "waiting", msg="rewrite pass to finish")
            self.assertEqual(e.job_detail(j)["script"]["text"], seen[-1], "the worker must not overwrite the variant")
        self.assertEqual(seen[0], REWRITES[0])
        self.assertEqual(len(set(seen[:3])), 3, "three distinct variants")
        self.assertEqual(seen[3], seen[0], "the rotation wraps")

    def test_a_script_the_user_edited_survives_the_script_worker(self):
        e = self.engine(speed=300.0)
        quiet(e)
        j = e.create_job(title="U", channel="x", multiple=3.0, stage=2, status="queued", script="My own words.")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[j]["status"] == "waiting", msg="script gate")
        self.assertEqual(e.job_detail(j)["script"]["text"], "My own words.")

    def test_rewrite_while_stopped_leaves_a_queued_job_with_new_text(self):
        e = self.engine(speed=300.0)
        quiet(e)
        j = e.create_job(title="W", channel="x", multiple=3.0, stage=2, status="waiting", progress=100, script=REWRITES[0])
        e.job_action(j, "rewrite")
        d = e.job_detail(j)
        self.assertEqual((d["job"]["status"], d["job"]["progress"], d["job"]["stage"]), ("queued", 0, 2))
        self.assertEqual(d["script"]["text"], REWRITES[1])
        self.assertTrue(d["script"]["editable"])

    def test_regen_chunk_runs_even_while_stopped_and_bumps_the_take(self):
        e = self.engine(speed=300.0)
        quiet(e)
        j = e.create_job(title="G", channel="x", multiple=3.0, stage=4, status="waiting", progress=100, script=SCRIPT)
        e.store.replace_chunks(j, [c for c in SCRIPT.split("\n\n")])
        for i in range(5):
            e.store.update_chunk(j, i, status="ready", progress=100, take=1)
        self.assertFalse(e.state()["running"])
        e.job_action(j, "regen_chunk", 2)
        self.assertEqual(e.job_detail(j)["chunks"][2]["status"], "generating")
        wait_until(lambda: e.job_detail(j)["chunks"][2]["status"] == "ready", msg="regen")
        self.assertEqual(e.job_detail(j)["chunks"][2]["take"], 2)
        self.assertEqual(e.job_detail(j)["chunks"][1]["take"], 1)


class PauseTests(EngineCase):
    def test_stop_parks_workers_keeping_working_and_start_resumes(self):
        e = self.engine(speed=20.0)
        quiet(e)
        j = e.create_job(title="P", channel="x", multiple=3.0, stage=6, status="queued", script=SCRIPT,
                         shots=make_shots(1, 15.0, "IGN"))
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[j]["status"] == "working" and jobs_by(e)[j]["progress"] > 0, msg="working")
        e.set_running(False)
        time.sleep(0.2)  # lets the in-flight step land and the worker park
        p1 = jobs_by(e)[j]["progress"]
        time.sleep(0.5)
        job = jobs_by(e)[j]
        self.assertEqual(job["progress"], p1, "progress must not move while stopped")
        self.assertEqual(job["status"], "working", "a parked worker keeps status working")
        self.assertEqual(job["stage"], 6)
        self.assertFalse(e.state()["running"])

        e.set_running(True)
        wait_until(lambda: jobs_by(e)[j]["stage"] >= 7, msg="to resume and finish footage")

    def test_stopped_engine_starts_nothing(self):
        e = self.engine(speed=300.0)
        quiet(e)
        j = e.create_job(title="N", channel="x", multiple=3.0, stage=1, status="queued")
        time.sleep(0.3)
        self.assertEqual(jobs_by(e)[j]["status"], "queued")


class DurabilityTests(EngineCase):
    def test_restart_keeps_everything_and_requeues_working_jobs(self):
        a = self.engine(speed=12.0)
        quiet(a)
        a.set_parallel(3)
        a.add_channel("@NewOne", "footage")
        voice = a.create_job(title="V", channel="Moxsy", multiple=3.0, stage=3, status="queued", script=SCRIPT)
        review = a.create_job(title="Done one", channel="Moxsy", multiple=4.0, stage=8, status="waiting", progress=100, script=SCRIPT)
        a.job_action(review, "approve")
        cand = a.create_job(title="C", channel="Moxsy", multiple=2.5)
        a.set_running(True)
        wait_until(lambda: any(c["status"] == "generating" for c in a.job_detail(voice)["chunks"]), msg="a chunk mid-generation")
        self.assertEqual(jobs_by(a)[voice]["status"], "working")
        before_channels = a.state()["channels"]
        a.stop()

        b = self.engine(speed=12.0, start=False)
        st = b.state()
        self.assertFalse(st["running"], "running always starts false")
        self.assertEqual(st["parallel"], 3)
        self.assertEqual([c["handle"] for c in st["channels"]], [c["handle"] for c in before_channels])
        self.assertEqual([c["enabled"] for c in st["channels"]], [c["enabled"] for c in before_channels])
        jobs = {j["id"]: j for j in st["jobs"]}
        self.assertEqual({voice, review, cand}, set(jobs))
        self.assertEqual((jobs[voice]["status"], jobs[voice]["stage"]), ("queued", 3), "working -> queued at the same stage")
        self.assertEqual(jobs[review]["status"], "done")
        self.assertEqual(jobs[cand]["status"], "candidate")
        self.assertEqual(st["today"]["finished"], 1)
        chunks = b.job_detail(voice)["chunks"]
        self.assertTrue(chunks and all(c["status"] in ("pending", "ready") for c in chunks), "no chunk stays generating")
        self.assertEqual(b.job_detail(voice)["script"]["text"], SCRIPT)
        self.assertTrue(any("restarted" in h["text"] for h in b.job_detail(voice)["history"]))

        b.start()
        time.sleep(0.4)
        self.assertEqual(jobs_by(b)[voice]["status"], "queued", "nothing runs until Start is pressed")

        b.set_running(True)  # and it carries on from where it was
        wait_until(lambda: jobs_by(b)[voice]["stage"] >= 5, timeout=20, msg="voice job to finish voice and master")
        self.assertTrue(all(c["status"] == "ready" for c in b.job_detail(voice)["chunks"]))

    def test_an_interrupted_regen_is_put_back_not_redone_after_restart(self):
        a = self.engine(speed=300.0, start=False)
        j = a.create_job(title="R", channel="x", multiple=3.0, stage=5, status="waiting", progress=100, script=SCRIPT)
        a.store.replace_chunks(j, SCRIPT.split("\n\n"))
        for i in range(5):
            a.store.update_chunk(j, i, status="ready", progress=100, take=1)
        a.store.update_chunk(j, 1, status="generating", progress=40)  # as if the engine died mid-regen
        a.stop()
        b = self.engine(speed=300.0, start=True)
        time.sleep(0.3)  # long enough for a pretend regeneration to finish, had one been started
        c = b.job_detail(j)["chunks"][1]
        self.assertEqual((c["status"], c["take"], c["progress"]), ("ready", 1, 100), "the chunk is back as it was: nothing is regenerated unasked")
        self.assertEqual(c["note"], "Regeneration was interrupted. Press Regenerate to try again.")
        self.assertFalse(b.state()["running"])
        b.job_action(j, "regen_chunk", 1)  # and pressing Regenerate does what the note says
        wait_until(lambda: b.job_detail(j)["chunks"][1]["take"] == 2, msg="the regeneration the user asked for")

    def test_seeded_once_only(self):
        a = self.engine(start=False, demo=True)
        n = len(a.state()["jobs"])
        a.stop()
        b = self.engine(start=False, demo=True)
        self.assertEqual(len(b.state()["jobs"]), n)
        self.assertEqual(len(b.state()["channels"]), 8)


class FailureTests(EngineCase):
    def _flagged(self, e):
        seconds = make_master(1, 50)["seconds"]
        return e.create_job(title="F", channel="x", multiple=3.0, stage=6, status="queued", script=SCRIPT,
                            shots=make_shots(1, seconds, "IGN"), fail_once=True)

    def test_footage_fails_once_then_succeeds_after_retry(self):
        e = self.engine(speed=100.0, tries=1)  # one try per stage, so the failure sticks and Retry can be pressed
        quiet(e)
        j = self._flagged(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[j]["status"] == "stuck", msg="stuck")
        job = jobs_by(e)[j]
        self.assertEqual(job["stage"], 6)
        self.assertTrue(job["note"].startswith('Shot 4: no clip found for "'), job["note"])
        self.assertTrue(e.job_detail(j)["shots"][3]["missing"])
        alerts = e.state()["alerts"]
        self.assertEqual(alerts[0], {"kind": "stuck", "text": "Job stuck in Footage: F", "job_id": j})
        time.sleep(0.2)
        self.assertEqual(jobs_by(e)[j]["status"], "stuck", "a stuck job does not retry itself")

        e.job_action(j, "retry")
        self.assertEqual(jobs_by(e)[j]["note"], "")
        wait_until(lambda: jobs_by(e)[j]["stage"] == 8, msg="finish the pipeline after retry")
        self.assertFalse(any(s["missing"] for s in e.job_detail(j)["shots"]))
        hist = [h["text"] for h in e.job_detail(j)["history"]]
        self.assertTrue(any("failed" in h for h in hist) and "Retry requested" in hist)

    def test_crashing_worker_makes_the_job_stuck_in_plain_words(self):
        from dataclasses import replace
        stages = [replace(s, work=(lambda job, ctx: 1 / 0)) if s.id == 1 else s for s in instrumented_stages(Gauge())]
        e = self.engine(speed=100.0, stages=stages)
        quiet(e)
        j = e.create_job(title="X", channel="x", multiple=3.0, stage=1, status="queued")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[j]["status"] == "stuck", msg="stuck after a crash")
        self.assertIn("Breakdown", jobs_by(e)[j]["note"])
        self.assertNotIn("Traceback", jobs_by(e)[j]["note"])

    def test_removing_a_working_job_cancels_its_worker(self):
        e = self.engine(speed=5.0)
        quiet(e)
        j = e.create_job(title="K", channel="x", multiple=3.0, stage=1, status="queued")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[j]["status"] == "working", msg="working")
        e.job_action(j, "remove")
        wait_until(lambda: not e._workers, msg="worker thread to end")
        self.assertNotIn(j, jobs_by(e))


class AlertTests(EngineCase):
    def test_waiting_alert_counts_and_points_at_the_oldest(self):
        e = self.engine(start=False)
        a = e.create_job(title="One", channel="x", multiple=3.0, stage=2, status="waiting", progress=100, script=SCRIPT)
        e.create_job(title="Two", channel="x", multiple=3.0, stage=8, status="waiting", progress=100)
        al = e.state()["alerts"]
        self.assertEqual(al, [{"kind": "waiting", "text": "2 jobs waiting for you", "job_id": a}])
        e.job_action(a, "approve")  # one left (the other is now queued at voice)
        self.assertEqual(e.state()["alerts"][0]["text"], "1 job waiting for you")


class DemoSeedTests(EngineCase):
    def test_demo_board_shape_and_complete_detail(self):
        e = self.engine(start=False, demo=True)
        st = e.state()
        self.assertTrue(st["sample"] and st["dev"] and st["credits"] is None and not st["running"])
        self.assertEqual(st["version"], engine.__version__)
        self.assertEqual([s["id"] for s in st["stages"]], list(range(9)))
        self.assertEqual(len(st["channels"]), 8)
        shape = sorted((j["stage"], j["status"]) for j in st["jobs"])
        self.assertEqual(shape, [(0, "candidate")] * 3 + [(1, "queued"), (2, "waiting"), (3, "queued"), (6, "stuck"), (8, "waiting")])
        by = {(j["stage"]): j for j in st["jobs"] if j["stage"] > 0}
        stuck = by[6]
        self.assertEqual(stuck["note"], STUCK_NOTE)
        d = e.job_detail(stuck["id"])
        self.assertTrue(d["shots"][3]["missing"] and not any(s["missing"] for i, s in enumerate(d["shots"]) if i != 3))
        review = e.job_detail(by[8]["id"])
        self.assertTrue(review["script"]["text"] and review["master"] and len(review["shots"]) >= 4)
        self.assertTrue(all(c["status"] == "ready" for c in review["chunks"]))
        self.assertFalse(review["script"]["editable"])
        self.assertTrue(e.job_detail(by[2]["id"])["script"]["editable"])
        voice = e.job_detail(by[3]["id"])
        self.assertEqual([c["status"] for c in voice["chunks"]], ["ready", "ready", "pending", "pending", "pending"])
        for j in st["jobs"]:
            if j["stage"] > 0:
                self.assertTrue(e.job_detail(j["id"])["history"], "seeded jobs carry history")
        self.assertEqual([a["kind"] for a in st["alerts"]], ["stuck", "waiting"])

    def test_demo_stuck_job_recovers_after_retry(self):
        e = self.engine(speed=200.0, demo=True)
        quiet(e)
        stuck = next(j for j in e.state()["jobs"] if j["status"] == "stuck")
        e.job_action(stuck["id"], "retry")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[stuck["id"]]["stage"] == 8, msg="demo stuck job to reach review")
        self.assertFalse(any(s["missing"] for s in e.job_detail(stuck["id"])["shots"]))
