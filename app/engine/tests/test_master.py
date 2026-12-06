"""The real Master stage: trimming and joining takes, levelling to the house target, and the worker in the engine.

The tests build their own audio and need ffmpeg; they are skipped without it. No credits are spent.
"""
from __future__ import annotations

import http.client
import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from engine import breakdown, master
from engine.errors import ApiError
from engine.master import MasterError
from engine.stages import real_master

from .helpers import EngineCase, FakeVoice, Gauge, Harness, instrumented_stages, jobs_by, quiet, wait_until
from .test_blip import write_wav
from .test_breakdown import reply

HAVE_FFMPEG = bool(shutil.which("ffmpeg"))


def tone(path: Path, seconds: float, amp: float = 0.3, head: float = 0.3, tail: float = 0.4) -> None:
    """A take: silence, a tone, silence."""
    path.parent.mkdir(parents=True, exist_ok=True)
    write_wav(path, [(head, 0), (seconds, amp), (tail, 0)])


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class Building(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def takes(self, specs):
        out = []
        for i, (seconds, amp) in enumerate(specs):
            p = self.dir / f"take{i}.wav"
            tone(p, seconds, amp)
            out.append(p)
        return out

    def test_takes_are_trimmed_joined_with_the_pause_and_levelled_to_the_house_target(self):
        takes = self.takes([(1.0, 0.3), (2.0, 0.05), (1.5, 0.6)])  # a normal, a very quiet and a loud take
        m = master.build(takes, self.dir / "out" / "master.wav", pause=0.25)
        self.assertLessEqual(abs(m["lufs"] - master.TARGET_LUFS), master.LUFS_TOLERANCE)
        self.assertLessEqual(m["peak"], master.PEAK_CEILING + master.PEAK_TOLERANCE)
        spans = m["spans"]
        self.assertEqual(spans[0]["start"], 0.0)
        for want, s in zip((1.0, 2.0, 1.5), spans):
            self.assertAlmostEqual(s["end"] - s["start"], want + master.HEAD_MARGIN + master.TAIL_MARGIN, delta=0.06,
                                   msg="the 0.3 s and 0.4 s of dead air at the ends are trimmed to the margins")
        for a, b in zip(spans, spans[1:]):
            self.assertAlmostEqual(b["start"] - a["end"], 0.25, places=3)
        self.assertAlmostEqual(m["seconds"], spans[-1]["end"], delta=0.02)
        self.assertEqual(sorted(p.name for p in (self.dir / "out").iterdir()), ["master.wav"], "no work files left behind")
        again = master.measure(self.dir / "out" / "master.wav")
        self.assertEqual((again["lufs"], again["peak"]), (m["lufs"], m["peak"]), "the stored numbers are the file's real numbers")

    def test_the_pause_is_what_was_asked_for(self):
        takes = self.takes([(1.0, 0.3), (1.0, 0.3)])
        none = master.build(takes, self.dir / "a.wav", pause=0.0)
        long = master.build(takes, self.dir / "b.wav", pause=0.6)
        self.assertAlmostEqual(none["spans"][1]["start"] - none["spans"][0]["end"], 0.0, places=3)
        self.assertAlmostEqual(long["seconds"] - none["seconds"], 0.6, delta=0.02)

    def test_problems_are_reported_in_plain_words(self):
        good = self.takes([(1.0, 0.3)])
        with self.assertRaises(MasterError) as cm:
            master.build(good + [self.dir / "gone.wav"], self.dir / "m.wav")
        self.assertEqual(str(cm.exception), "The audio for chunk 2 is missing. Regenerate that chunk.")
        silent = self.dir / "silent.wav"
        write_wav(silent, [(1.0, 0)])
        with self.assertRaises(MasterError) as cm:
            master.build(good + [silent], self.dir / "m.wav")
        self.assertIn("silent or nearly empty (silent.wav)", str(cm.exception))
        junk = self.dir / "junk.wav"
        junk.write_bytes(b"not audio")
        with self.assertRaises(MasterError) as cm:
            master.build([junk], self.dir / "m.wav")
        self.assertIn("could not be read (junk.wav)", str(cm.exception))
        with self.assertRaises(MasterError):
            master.build([], self.dir / "m.wav")
        self.assertFalse((self.dir / "m.wav").exists(), "a failed build leaves no track behind")

    def test_tolerance(self):
        self.assertTrue(master.in_tolerance({"lufs": -14.5, "peak": -1.0}))
        self.assertFalse(master.in_tolerance({"lufs": -15.0, "peak": -1.0}))
        self.assertFalse(master.in_tolerance({"lufs": -14.0, "peak": -0.2}))


class ToneVoice(FakeVoice):
    """A voice service whose takes are real audio (a tone), so they can be mastered."""

    def generate(self, text, dest):
        self.made.append(text)
        tone(dest, 1.0 + 0.1 * len(self.made), 0.3)


def seed_voiced_job(e, data_dir: str, texts=("Hook line here.", "Second beat here.", "Last beat here."), real=True, stage=4) -> int:
    """A job that has finished Voice: chunks marked ready, each pointing at a real audio file."""
    jid = e.create_job(title="Voiced", channel="Moxsy", multiple=3.0, stage=stage, status="queued", script="\n\n".join(texts), video_id="abc123XYZ_-")
    with e.cond:
        if real:
            e.store.update_job(jid, breakdown=breakdown.parse(json.dumps(reply())))
        e.store.replace_chunks(jid, list(texts))
        for i in range(len(texts)):
            rel = Path("audio") / f"job{jid}" / f"chunk{i + 1:02d}_take1.wav"
            if real:
                tone(Path(data_dir) / rel, 1.0 + 0.5 * i, 0.2 + 0.1 * i)
            e.store.update_chunk(jid, i, status="ready", progress=100, take=1, file=rel.as_posix() if real else None)
    return jid


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class MasterWorker(EngineCase):
    def start(self):
        self.svc = ToneVoice()
        stages = [replace(s, work=real_master) if s.key == "master" else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        e = self.engine(stages=stages, voice_service=self.svc)
        quiet(e)
        return e

    @staticmethod
    def lines(e, jid):
        return [h["text"] for h in e.job_detail(jid)["history"]]

    def mastered(self, e, jid):
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] >= 5 or jobs_by(e)[jid]["status"] == "stuck", msg="job past Master")
        e.set_running(False)
        return e.job_detail(jid)["master"]

    def test_the_track_is_built_measured_and_mapped_to_its_chunks(self):
        e = self.start()
        jid = seed_voiced_job(e, self.dir)
        m = self.mastered(e, jid)
        self.assertEqual((m["audio"], m["stale"], m["building"]), (True, False, False))
        self.assertLessEqual(abs(m["lufs"] - (-14.0)), 0.7)
        self.assertEqual([c["index"] for c in m["chunks"]], [0, 1, 2])
        self.assertAlmostEqual(m["chunks"][1]["start"] - m["chunks"][0]["end"], 0.25, places=3)
        self.assertAlmostEqual(m["chunks"][-1]["end"], m["seconds"], delta=0.02)
        self.assertEqual(e.master_audio(jid).name, "master.wav")
        self.assertTrue(any(l.startswith("Voice track built: ") and l.endswith("from 3 takes") for l in self.lines(e, jid)))

    def test_a_regenerated_chunk_marks_the_track_stale_and_rebuild_clears_it(self):
        e = self.start()
        jid = seed_voiced_job(e, self.dir)
        first = self.mastered(e, jid)  # Start is now off, with the (pretend) Shot plan worker parked part way through the job
        with self.assertRaises(ApiError) as cm:
            e.job_action(jid, "remaster")
        self.assertEqual(cm.exception.message, "Shot plan is paused part way through this job. Press Start to let it finish, then rebuild the voice track.")
        e.set_running(True)
        wait_until(lambda: (jobs_by(e)[jid]["stage"], jobs_by(e)[jid]["status"]) == (8, "waiting"), msg="job at Review")
        e.set_running(False)
        e.job_action(jid, "regen_chunk", 1)
        wait_until(lambda: e.job_detail(jid)["chunks"][1]["take"] == 2 and e.job_detail(jid)["chunks"][1]["status"] == "ready", msg="take 2")
        self.assertTrue(e.job_detail(jid)["master"]["stale"])
        e.job_action(jid, "remaster")
        wait_until(lambda: not e.job_detail(jid)["master"]["stale"] and not e.job_detail(jid)["master"]["building"], msg="track rebuilt")
        second = e.job_detail(jid)["master"]
        self.assertNotEqual(second["seconds"], first["seconds"], "the new take is a different length, so the track is too")
        self.assertIn("Voice track rebuild requested", self.lines(e, jid))
        self.assertTrue(any(l.startswith("Voice track rebuilt: ") for l in self.lines(e, jid)))
        self.assertEqual((jobs_by(e)[jid]["stage"], jobs_by(e)[jid]["status"]), (5, "queued"), "what was made for the old track is remade")

    def test_a_missing_take_sticks_the_job_and_retry_finishes_it_once_fixed(self):
        e = self.start()
        jid = seed_voiced_job(e, self.dir)
        lost = Path(self.dir) / "audio" / f"job{jid}" / "chunk02_take1.wav"
        keep = lost.read_bytes()
        lost.unlink()
        self.assertIsNone(self.mastered(e, jid))
        self.assertEqual(jobs_by(e)[jid]["note"], "The audio for chunk 2 is missing. Regenerate that chunk.")
        lost.write_bytes(keep)
        e.job_action(jid, "retry")
        self.assertTrue(self.mastered(e, jid)["audio"])

    def test_rebuild_is_refused_where_it_makes_no_sense(self):
        e = self.start()
        sample = seed_voiced_job(e, self.dir, real=False)
        unbuilt = seed_voiced_job(e, self.dir)
        for jid in (sample, unbuilt):
            with self.assertRaises(ApiError) as cm:
                e.job_action(jid, "remaster")
            self.assertEqual(cm.exception.status, 409)
        m = self.mastered(e, sample)
        self.assertEqual((m["audio"], m["stale"], m["chunks"]), (False, False, []), "a sample job gets the pretend numbers")

    def test_the_pause_setting_is_used_and_validated(self):
        e = self.start()
        e.set_beat_pause(0.5)
        self.assertEqual(e.state()["beat_pause"], 0.5)
        jid = seed_voiced_job(e, self.dir)
        m = self.mastered(e, jid)
        self.assertAlmostEqual(m["chunks"][1]["start"] - m["chunks"][0]["end"], 0.5, places=3)
        for bad in (-0.1, 1.5, "0.3", None, True):
            with self.assertRaises(ApiError):
                e.set_beat_pause(bad)


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class TrackOverHttp(Harness):
    def test_the_track_is_served_and_the_pause_is_settable(self):
        quiet(self.eng)
        jid = seed_voiced_job(self.eng, self.dir)
        self.assertEqual(self.call("GET", f"/api/jobs/{jid}/master/audio")[0], 404)
        self.assertIsNotNone(self.eng.build_master(jid))
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", f"/api/jobs/{jid}/master/audio?token=secret&v=1")
        r = conn.getresponse()
        body = r.read()
        conn.close()
        self.assertEqual((r.status, r.getheader("Content-Type"), body[:4]), (200, "audio/wav", b"RIFF"))
        self.assertEqual(self.call("POST", "/api/settings", {"beat_pause": 0.4})[1]["beat_pause"], 0.4)
        self.assertEqual(self.call("POST", "/api/settings", {"beat_pause": 2})[0], 400)
        self.assertEqual(self.call("POST", f"/api/jobs/{jid}/action", {"action": "remaster"})[0], 200)
        wait_until(lambda: not self.call("GET", f"/api/jobs/{jid}")[1]["master"]["building"], msg="rebuild over http")
