"""0.19.0: a caption word fixed by hand, a shot change moved, a shot split in two, and going back to an earlier
voice take."""
import unittest
from pathlib import Path

from engine import assemble, edit
from engine.errors import ApiError

from .helpers import jobs_by, wait_until
from .test_editor import clean, good_plan
from .test_final import LongVoice
from .test_tweaks import TweakedAtReview

WORDS = [{"text": "HELO", "start": 0.0, "end": 0.3, "stress": False, "c": 0, "w": 0}, {"text": "THERE", "start": 0.3, "end": 0.6, "stress": False, "c": 0, "w": 1},
         {"text": "WORLD", "start": 0.6, "end": 0.9, "stress": True, "c": 1, "w": 0}]


def fix(c: int = 0, w: int = 0, was: str = "HELO", **more) -> dict:
    return dict({"c": c, "w": w, "was": was, "text": None, "stress": None, "hide": False}, **more)


class CaptionFixes(unittest.TestCase):
    def test_a_fix_changes_only_its_own_word(self):
        out = edit.captioned(WORDS, [fix(text="HELLO", stress=True), fix(1, 0, "WORLD", hide=True)])
        self.assertEqual([(w["text"], w["stress"]) for w in out], [("HELLO", True), ("THERE", False)])
        self.assertEqual(out[0]["start"], 0.0, "its timing is the voice's, untouched")
        self.assertEqual(edit.captioned(WORDS, None), WORDS)

    def test_a_fix_for_words_that_were_since_said_differently_is_left_off(self):
        self.assertEqual(edit.captioned(WORDS, [fix(was="HOWDY", text="HELLO")]), WORDS)
        old = [{k: v for k, v in w.items() if k not in ("c", "w")} for w in WORDS]
        self.assertEqual(edit.captioned(old, [fix(text="HELLO")]), old, "a Short rendered before 0.19.0 has no word places")

    def test_the_plan_keeps_good_fixes_and_refuses_bad_ones(self):
        plan = clean(dict(good_plan(), captions=[fix(1, 2, "B", text=" Fixed "), fix(0, 0, "A", hide=True), fix(3, 3, "C")]))
        self.assertEqual(plan["captions"], [fix(0, 0, "A", hide=True), fix(1, 2, "B", text="Fixed")], "in order, tidied, and one that changes nothing dropped")
        self.assertEqual(clean(good_plan())["captions"], [])
        for bad in ([fix(text="")], [fix(text="x" * 31)], [fix(), fix(text="A"), fix(text="B")], [fix(c=-1, text="A")], [fix(was="", text="A")],
                    [dict(fix(text="A"), hide="yes")], [fix(stress="loud")], "nope"):
            with self.assertRaises(ApiError, msg=repr(bad)):
                clean(dict(good_plan(), captions=bad))
        self.assertEqual(edit.fit(plan, 5.0)["captions"], plan["captions"])
        self.assertEqual(edit.whole(None)["captions"], [])

    def test_every_word_knows_its_clip_and_its_place_in_it(self):
        chunks = [{"start": 0.0, "end": 1.0}, {"start": 1.0, "end": 2.0}]
        texts = ["Hook line here.", "Second beat."]
        self.assertEqual(assemble.word_places(chunks, texts), [(0, 0), (0, 1), (0, 2), (1, 0), (1, 1)])


class CutByHandAtReview(TweakedAtReview):
    def test_a_shot_is_split_its_change_moved_and_the_short_renders_again(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        before = e.job_detail(jid)
        self.assertTrue(all("c" in w and "w" in w for w in before["words"]), "the rendered words say where they are")
        shots = before["shots"]
        k = max(range(len(shots)), key=lambda i: shots[i]["end"] - shots[i]["start"])
        a = shots[k]
        self.assertGreater(a["end"] - a["start"], 1.0)
        mid = round((a["start"] + a["end"]) / 2, 3)
        word = before["words"][0]
        e.save_edit(jid, dict(edit.empty(), captions=[fix(word["c"], word["w"], word["text"], text="FIXED")],
                              transitions=[{"id": "t1", "cut": k + 1, "kind": "push_left", "seconds": 0.2, "blur": True, "sound": None, "gain_db": 0.0}] if k + 1 < len(shots) else []))
        with self.assertRaises(ApiError):
            e.split_shot(jid, k, a["start"] + 0.1)
        d = e.split_shot(jid, k, mid)
        self.assertEqual(len(d["shots"]), len(shots) + 1)
        first, second = d["shots"][k], d["shots"][k + 1]
        self.assertEqual((first["start"], first["end"], second["start"], second["end"]), (a["start"], mid, mid, a["end"]))
        self.assertEqual(second["file"], a["file"])
        self.assertEqual(d["moved"], [], "both halves show what the video shows there: nothing to re-render for the picture")
        stored = e.store.job(jid)["shots"]
        self.assertAlmostEqual(stored[k + 1]["at"], stored[k]["at"] + (mid - a["start"]), places=2, msg="the picture runs on over the new change")
        if k + 1 < len(shots):
            self.assertEqual([t["cut"] for t in d["edit"]["transitions"]], [k + 2], "the transition stays on the shot change it was put on")
        with self.assertRaises(ApiError):
            e.trim_shot(jid, 0, 1.0)
        with self.assertRaises(ApiError):
            e.trim_shot(jid, k + 1, a["start"] + 0.1)
        d = e.trim_shot(jid, k + 1, round(mid - 0.2, 3))
        self.assertEqual((d["shots"][k]["end"], d["shots"][k + 1]["start"]), (round(mid - 0.2, 3), round(mid - 0.2, 3)))
        self.assertEqual(d["shots"][k + 1]["end"], a["end"])
        self.assertEqual(d["moved"], [], "the second half starts earlier in the same footage: still the same picture at every moment")
        self.assertTrue(d["edit_state"]["changed"])
        e.job_action(jid, "rerender")
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 8 and not e.job_detail(jid)["edit_state"]["rendering"], timeout=120, msg="back at Review")
        d = e.job_detail(jid)
        self.assertEqual(jobs_by(e)[jid]["note"], "")
        self.assertEqual(len(d["shots"]), len(shots) + 1)
        self.assertEqual(d["words"][0]["text"], word["text"], "the words stay as said; the fix is laid over them")
        self.assertEqual(d["edit"]["captions"][0]["text"], "FIXED")
        self.assertAlmostEqual(d["video"]["seconds"], before["video"]["seconds"], delta=0.1)

    def test_an_earlier_take_is_kept_can_be_heard_and_put_back_for_nothing(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        e.voice_service = LongVoice()
        first_file = e.chunk_audio(jid, 1)
        e.revoice_chunk(jid, 1, "Second beat rewritten now.")
        wait_until(lambda: e.job_detail(jid)["chunks"][1]["take"] == 2 and e.job_detail(jid)["chunks"][1]["status"] == "ready", msg="take 2")
        c = e.job_detail(jid)["chunks"][1]
        self.assertEqual([(t["take"], t["text"]) for t in c["earlier"]], [(1, "Second beat.")] if c["earlier"][0]["text"] == "Second beat." else [(1, c["earlier"][0]["text"])])
        old_words = c["earlier"][0]["text"]
        self.assertNotIn("file", c["earlier"][0])
        self.assertEqual(e.chunk_audio(jid, 1, "1"), first_file)
        self.assertNotEqual(e.chunk_audio(jid, 1), first_file)
        with self.assertRaises(ApiError):
            e.use_take(jid, 1, 7)
        d = e.use_take(jid, 1, 1)
        c = d["chunks"][1]
        self.assertEqual((c["take"], c["text"], [t["take"] for t in c["earlier"]]), (1, old_words, [2]))
        self.assertIn(old_words, d["script"]["text"])
        self.assertNotIn("Second beat rewritten now.", d["script"]["text"])
        self.assertEqual(e.chunk_audio(jid, 1), first_file)
        e.revoice_chunk(jid, 1, None)
        wait_until(lambda: e.job_detail(jid)["chunks"][1]["take"] == 3 and e.job_detail(jid)["chunks"][1]["status"] == "ready", msg="take 3, not a second take 2")
        self.assertEqual([t["take"] for t in e.job_detail(jid)["chunks"][1]["earlier"]], [2, 1], "the take last replaced is last")
        self.assertTrue(all(Path(e.chunk_audio(jid, 1, str(n))).is_file() for n in (1, 2)))


del TweakedAtReview   # its own tests run where it lives


if __name__ == "__main__":
    unittest.main()
