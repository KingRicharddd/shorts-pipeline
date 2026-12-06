"""The final-cut tweaks (0.18.0): transitions on shot changes, a voice clip changed in the editor, the three places
a finished Short can be started again from, and where the captions sit."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from engine import assemble, edit, retime, sfx
from engine.errors import ApiError

from .helpers import jobs_by, wait_until
from .test_blip import write_wav
from .test_editor import burst, clean, good_plan
from .test_final import FinalStages, LongVoice, clip
from .test_master import HAVE_FFMPEG

HAVE = HAVE_FFMPEG and bool(shutil.which("ffprobe"))


def push(cut: int = 1, **more) -> dict:
    return dict({"id": f"t{cut}", "cut": cut, "kind": "push_left", "seconds": 0.2, "blur": True, "sound": None, "gain_db": 0}, **more)


class TransitionsInThePlan(unittest.TestCase):
    def refused(self, plan, *words, shots=4) -> None:
        with self.assertRaises(ApiError) as cm:
            edit.clean(plan, 10.0, lambda sid: sid in ("boom", "pop"), lambda tid: 30.0 if tid == "song" else None, shots=shots)
        for w in words:
            self.assertIn(w, cm.exception.message)

    def test_a_plan_from_before_transitions_has_none(self):
        self.assertEqual(clean(good_plan())["transitions"], [])
        old = {k: v for k, v in edit.empty().items() if k != "transitions"}
        self.assertEqual(edit.whole(old), edit.empty())
        self.assertEqual(edit.whole(None), edit.empty())
        self.assertEqual(edit.fit(old, 10.0)["transitions"], [])

    def test_transitions_come_back_tidy_and_in_order(self):
        plan = dict(good_plan(), transitions=[push(3, kind="fade", blur=False, sound="pop", gain_db=-3, colour="x"), push(1)])
        got = edit.clean(plan, 10.0, lambda sid: sid in ("boom", "pop"), lambda tid: 30.0, shots=4)["transitions"]
        self.assertEqual([t["cut"] for t in got], [1, 3])
        self.assertEqual(got[1], {"id": "t3", "cut": 3, "kind": "fade", "seconds": 0.2, "blur": False, "sound": "pop", "gain_db": -3.0})

    def test_what_is_refused(self):
        plan = lambda *t: dict(good_plan(), transitions=list(t))
        self.refused(plan(push(0)), "transitions[0].cut", "shot change")
        self.refused(plan(push(4)), "transitions[0].cut")
        self.refused(plan(push(1), push(1, id="other")), "two transitions")
        self.refused(plan(push(1, kind="spin")), "transitions[0].kind")
        self.refused(plan(push(1, seconds=2)), "transitions[0].seconds", "0.1 to 0.6")
        self.refused(plan(push(1, sound="gone")), "no longer in the library")
        self.refused(plan(push(1, blur="yes")), "transitions[0].blur")

    def test_a_transition_on_a_shot_change_that_has_gone_is_dropped_and_its_sound_counts_as_audio(self):
        plan = dict(edit.empty(), transitions=[push(1), push(5, sound="pop")])
        self.assertEqual([t["cut"] for t in edit.fit(plan, 10.0, 3)["transitions"]], [1])
        self.assertTrue(edit.has_audio(plan))
        self.assertFalse(edit.has_audio(dict(edit.empty(), transitions=[push(1)])))


class TransitionsInTheRender(unittest.TestCase):
    SHOTS = [{"start": 0.0, "end": 1.5}, {"start": 1.5, "end": 2.5}, {"start": 2.5, "end": 2.55}, {"start": 2.55, "end": 4.0}]

    def test_without_transitions_the_shots_are_joined_as_before(self):
        self.assertEqual(assemble.join_graph(3, [60, 60, 60], []), "[v0][v1][v2]concat=n=3:v=1:a=0")

    def test_a_transition_takes_at_most_half_of_each_shot_and_a_cut_too_short_for_one_stays_a_cut(self):
        plan = dict(edit.empty(), transitions=[push(1), push(2, seconds=0.6), push(3)])
        spans = assemble.transition_spans(plan, self.SHOTS)
        self.assertEqual([(s["cut"], s["half"]) for s in spans], [(1, 6)], "shot 3 is 3 frames long: nothing fits on either side of it")
        long = assemble.transition_spans(dict(edit.empty(), transitions=[push(1, seconds=0.6)]), [{"start": 0.0, "end": 0.4}, {"start": 0.4, "end": 4.0}])
        self.assertEqual(long[0]["half"], 12, "half of the 24-frame shot before it")

    def test_the_graph_holds_a_frame_each_side_so_the_length_never_changes(self):
        g = assemble.join_graph(3, [90, 60, 75], [{"cut": 1, "kind": "push_left", "half": 6, "blur": True}, {"cut": 2, "kind": "fade", "half": 6, "blur": True}])
        self.assertIn("[t0_]trim=start_frame=84,settb=1/60,setpts=N,tpad=stop=6:stop_mode=clone,settb=1/60,setpts=N[t0]", g, "the outgoing shot plays out, then holds")
        self.assertIn("[h1_]trim=end_frame=6,tpad=start=6:start_mode=clone,settb=1/60,setpts=N[h1]", g, "the incoming shot holds, then plays")
        self.assertIn("[b1_]trim=start_frame=6:end_frame=54,settb=1/60,setpts=N[b1]", g)
        self.assertIn("[t0][h1]hstack=inputs=2,crop=1080:1920:x='1080*(if(lt((n/12),0.5),4*(n/12)*(n/12)*(n/12),1-pow(2-2*(n/12),3)/2))':y=0:exact=1,"
                      "gblur=sigma=33.8:sigmaV=0:steps=1:enable='between(n,4,8)'", g, "an eased push, blurred across and only while it is fast")
        self.assertIn("[t1][h2]xfade=transition=fade:duration=0.200000:offset=0,settb=1/60,setpts=N[x2]", g)
        self.assertEqual(g.count("gblur"), 1, "only the push is blurred")
        self.assertTrue(g.endswith("[b0][x1][b1][x2][b2]concat=n=5:v=1:a=0"), g[-80:])

    def test_a_push_starts_slow_is_fastest_on_the_shot_change_and_ends_where_it_should(self):
        self.assertEqual((assemble.ease(0), assemble.ease(0.5), assemble.ease(1)), (0, 0.5, 1))
        self.assertLess(assemble.ease(0.25), 0.1)
        self.assertGreater(assemble.ease(0.75), 0.9)

    def test_a_shot_all_taken_up_by_its_two_transitions_has_no_middle_piece(self):
        g = assemble.join_graph(3, [60, 12, 60], [{"cut": 1, "kind": "push_up", "half": 6, "blur": False}, {"cut": 2, "kind": "push_down", "half": 6, "blur": False}])
        self.assertNotIn("[b1]", g)
        self.assertIn("[t0][h1]vstack=inputs=2,crop=1080:1920:x=0:y='1920*(", g)
        self.assertIn("[h2][t1]vstack=inputs=2,crop=1080:1920:x=0:y='1920*(1-(", g, "a push down has the new shot above the old one")
        self.assertTrue(g.endswith("[b0][x1][x2][b2]concat=n=4:v=1:a=0"))

    def test_a_transitions_sound_lands_on_its_shot_change_and_replaces_the_plain_whoosh_there(self):
        snd = {"path": "x", "seconds": 0.5, "onset": 0.1, "peak": 0.15, "category": "Whooshes", "env": [0.1] * 25}
        plan = dict(edit.empty(), whoosh_on_cuts=True, transitions=[push(1, sound="sw", gain_db=2.0)])
        ev = assemble.sound_events(plan, self.SHOTS, {"sounds": {"sw": snd}, "whooshes": [snd, snd]})
        self.assertEqual(len(ev), 3, "one for each of the three shot changes, never two on one")
        first = ev[0]
        self.assertEqual((round(first["t"], 3), first["align"], first["gain_db"], first["level"]), (1.537, "peak", 2.0, assemble.TRANSITION_LEVEL))
        self.assertIn("transition into shot 2", assemble.missing_sound(plan, self.SHOTS, {"sounds": {}, "whooshes": [snd]}))

    @unittest.skipUnless(HAVE, "needs ffmpeg and ffprobe")
    def test_a_real_render_with_a_push_is_frame_for_frame_as_long_and_only_differs_around_the_cut(self):
        gray = lambda video, at: subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{at}", "-i", str(video), "-frames:v", "1", "-vf", "crop=1080:1500:0:60,scale=270:375,format=gray",
                                                 "-f", "rawvideo", "-"], capture_output=True, check=True, stdin=subprocess.DEVNULL).stdout
        count = lambda video: int(subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(video)],
                                                 capture_output=True, text=True, check=True, stdin=subprocess.DEVNULL).stdout.strip().split(",")[0])
        diff = lambda x, y: sum(abs(p - q) for p, q in zip(x, y)) / len(x)
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            a = clip(d / "a.mp4", 10.0)
            write_wav(d / "voice.wav", [(4.0, 0.2)], rate=48000)
            shots = [{"start": 0.0, "end": 1.5, "file": str(a), "at": 1.0, "credit": None, "missing": False},
                     {"start": 1.5, "end": 2.5, "file": str(a), "at": 4.0, "credit": None, "missing": False},
                     {"start": 2.5, "end": 4.0, "file": str(a), "at": 7.0, "credit": None, "missing": False}]
            chunks, texts = [{"start": 0.0, "end": 4.0}], ["one two three four"]
            swish = dict(sfx.measure_file(burst(d / "swish.wav")), path=d / "swish.wav", category="Whooshes")
            plan = dict(edit.empty(), transitions=[push(1, sound="swish"), push(2, kind="push_up", blur=False)])
            plain = assemble.render(shots, d / "voice.wav", chunks, texts, d / "plain.mp4", nvenc=False, plan=edit.empty())
            r = assemble.render(shots, d / "voice.wav", chunks, texts, d / "moved.mp4", nvenc=False, plan=plan, kit={"sounds": {"swish": swish}})
            self.assertEqual((r["transitions"], plain["transitions"], r["audio"]["sounds"]), (2, 0, 1))
            self.assertEqual(count(d / "moved.mp4"), count(d / "plain.mp4"), "not a frame longer or shorter")
            self.assertEqual(count(d / "moved.mp4"), 240)
            for at in (1.2, 1.8, 2.2, 2.8):
                self.assertLess(diff(gray(d / "moved.mp4", at), gray(d / "plain.mp4", at)), 2.0, f"away from the shot changes the picture is the same ({at} s)")
            for at in (1.47, 1.53, 2.53):
                self.assertGreater(diff(gray(d / "moved.mp4", at), gray(d / "plain.mp4", at)), 6.0, f"inside a transition both shots are on screen ({at} s)")


class FittedToANewVoice(unittest.TestCase):
    OLD = [{"start": 0.0, "end": 2.0}, {"start": 2.5, "end": 4.5}, {"start": 5.0, "end": 6.0}]
    NEW = [{"start": 0.0, "end": 2.0}, {"start": 2.5, "end": 5.5}, {"start": 6.0, "end": 7.0}]   # the middle clip is a second longer

    def test_a_moment_keeps_its_place_in_the_words(self):
        at = retime.warp(self.OLD, self.NEW, 6.0, 7.0)
        self.assertEqual([round(at(t), 3) for t in (0.0, 1.0, 2.25, 2.5, 3.5, 4.5, 5.5, 6.0, 9.0)], [0.0, 1.0, 2.25, 2.5, 4.0, 5.5, 6.5, 7.0, 7.0])

    def test_shots_stay_end_to_end_and_only_the_changed_clips_shots_change_length(self):
        at = retime.warp(self.OLD, self.NEW, 6.0, 7.0)
        row = {"file": "f", "seconds": 30.0, "cuts": [10.0], "dark": [], "trailer": False}
        plan = [{"start": 0.0, "end": 2.2, "src": 0, "at": 1.0}, {"start": 2.2, "end": 4.5, "src": 0, "at": 7.5}, {"start": 4.5, "end": 6.0, "src": 0, "at": 20.0, "clip": True}]
        got, tight = retime.shots(plan, at, 7.0, [row])
        self.assertEqual([(s["start"], s["end"]) for s in got], [(0.0, 2.2), (2.2, 5.5), (5.5, 7.0)])
        self.assertEqual(got[0]["at"], 1.0)
        self.assertEqual((got[1]["at"], tight), (6.7, []), "3.3 s no longer fits from 7.5 s before the cut at 10 s, so it starts earlier in the same stretch")
        self.assertEqual(got[2]["at"], 20.0)
        row = dict(row, cuts=[5.0, 8.0])
        got, tight = retime.shots([dict(plan[0]), dict(plan[1], at=5.2), dict(plan[2])], at, 7.0, [row])
        self.assertEqual((got[1]["at"], tight), (5.08, [1]), "a stretch too short for the longer shot: it is said, never hidden")

    def test_sounds_and_zooms_move_with_the_words(self):
        at = retime.warp(self.OLD, self.NEW, 6.0, 7.0)
        p = dict(good_plan(), sounds=[{"id": "s", "sound": "boom", "t": 3.5, "align": "onset", "gain_db": 0, "max_s": None}],
                 zooms=[{"id": "z", "t0": 5.0, "t1": 6.0, "amount": 1.3, "x": 0.5, "y": 0.5, "move": "hold"}])
        got = retime.plan(p, at, 7.0)
        self.assertEqual((got["sounds"][0]["t"], got["zooms"][0]["t0"], got["zooms"][0]["t1"], got["transitions"]), (4.0, 6.0, 7.0, []))


class TheCaptionSitsUnderTheMiddle(unittest.TestCase):
    def test_500_px_under_the_middle_of_the_game_picture_and_the_preview_agrees(self):
        self.assertEqual((assemble.CAPTION_BELOW, assemble.CAPTION_Y), (400, 1210))
        ts = (Path(__file__).resolve().parents[2] / "src" / "renderer" / "src" / "editor" / "editMath.ts").read_text(encoding="utf-8")
        self.assertTrue("export const CAPTION_BELOW = 400\n" in ts, "CAPTION_BELOW in editMath.ts")
        self.assertTrue("export const CAPTION_Y = Math.floor(PIC_H / 2) + CAPTION_BELOW\n" in ts, "CAPTION_Y in editMath.ts")


@unittest.skipUnless(HAVE, "needs ffmpeg and ffprobe")
class TweakedAtReview(FinalStages):
    def finder(self, game, need, log):
        self.finds.append((game, round(need, 1)))
        return {"cost": 0.002, "sources": [{"file": str(self.clip), "label": "Test Trailer · Test Channel", "credit": "Footage from Test Channel",
                                           "seconds": 12.0, "cuts": [], "trailer": False}]}

    def test_a_clip_given_new_words_is_fitted_into_the_video_by_the_next_render(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        before = e.job_detail(jid)
        self.assertFalse(before["edit_state"]["changed"])
        e.voice_service = LongVoice()
        with self.assertRaises(ApiError):
            e.revoice_chunk(jid, 1, "   ")
        e.revoice_chunk(jid, 1, "Second beat   rewritten now.")
        wait_until(lambda: e.job_detail(jid)["chunks"][1]["take"] == 2 and e.job_detail(jid)["chunks"][1]["status"] == "ready", msg="take 2")
        d = e.job_detail(jid)
        self.assertEqual(d["chunks"][1]["text"], "Second beat rewritten now.")
        self.assertIn("Second beat rewritten now.", d["script"]["text"])
        self.assertEqual((d["master"]["stale"], d["edit_state"]["changed"], d["edit_state"]["can_edit"]), (True, True, True))
        self.assertEqual(d["video"]["stamp"], before["video"]["stamp"], "the video is untouched until it is rendered again")
        e.job_action(jid, "rerender")
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 8 and not e.job_detail(jid)["edit_state"]["rendering"], timeout=120, msg="back at Review")
        d = e.job_detail(jid)
        self.assertEqual(jobs_by(e)[jid]["note"], "")
        self.assertEqual((d["master"]["stale"], d["edit_state"]["changed"]), (False, False))
        self.assertGreater(d["master"]["seconds"], before["master"]["seconds"] + 1.0, "the new take is longer")
        self.assertAlmostEqual(d["shots"][-1]["end"], d["master"]["seconds"], places=2)
        self.assertEqual(len(d["shots"]), len(before["shots"]), "the same shots, moved: nothing was planned or fetched again")
        self.assertEqual([s["file"] for s in d["shots"]], [s["file"] for s in before["shots"]])
        self.assertIn("REWRITTEN", [w["text"] for w in d["words"]])
        self.assertAlmostEqual(d["video"]["seconds"], d["master"]["seconds"], delta=0.2)
        self.assertTrue(any(l.startswith("Voice changed: the track is now") for l in self.lines(e, jid)))

    def test_a_take_that_fails_leaves_the_words_as_they_were(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        from engine import voice
        e.voice_service.error = voice.VoiceError("no credits")
        e.revoice_chunk(jid, 0, "Other words.")
        wait_until(lambda: e.job_detail(jid)["chunks"][0]["status"] == "ready" and e.job_detail(jid)["chunks"][0]["note"], msg="the failed take")
        d = e.job_detail(jid)
        self.assertEqual((d["chunks"][0]["text"], d["chunks"][0]["take"], d["master"]["stale"]), ("Hook line here.", 1, False))

    def test_started_again_from_the_voice_or_from_the_footage(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        old = e.job_detail(jid)
        old_files = [Path(self.dir) / e.store.chunk_file(jid, c["index"]) for c in old["chunks"]]
        e.job_action(jid, "restart_edit")
        jobs = jobs_by(e)
        (cut,) = jobs
        self.assertNotEqual(cut, jid, "the old card is gone: the new job took its place")
        self.assertEqual((jobs[cut]["stage"], jobs[cut]["status"]), (4, "queued"))
        self.assertEqual(e.job_detail(cut)["script"]["text"], old["script"]["text"])
        self.assertTrue(e.store.job(cut)["breakdown"])
        wait_until(lambda: not any(f.exists() for f in old_files), msg="the old job's working files are cleared")
        kept = e.job_detail(cut)["chunks"]
        self.assertEqual([(c["text"], c["take"], c["status"], c["audio"]) for c in kept], [(c["text"], c["take"], "ready", True) for c in old["chunks"]])
        files = [e.store.chunk_file(cut, c["index"]) for c in kept]
        self.assertTrue(all(f.startswith(f"audio/job{cut}/") and (Path(self.dir) / f).is_file() for f in files), "its own copies: removing the old job did not take them")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[cut]["stage"] == 8 or jobs_by(e)[cut]["status"] == "stuck", timeout=120, msg="the new job at Review")
        self.assertEqual((jobs_by(e)[cut]["status"], jobs_by(e)[cut]["note"]), ("waiting", ""))
        self.assertTrue(e.job_detail(cut)["video"])
        e.set_running(False)
        e.job_action(cut, "restart_voice")
        jobs = jobs_by(e)
        (voiced,) = jobs
        self.assertEqual((jobs[voiced]["stage"], jobs[voiced]["status"]), (3, "queued"))
        self.assertEqual(e.job_detail(voiced)["script"]["text"], old["script"]["text"])
        self.assertEqual(e.job_detail(voiced)["chunks"], [], "the voice is bought again")


if __name__ == "__main__":
    unittest.main()
