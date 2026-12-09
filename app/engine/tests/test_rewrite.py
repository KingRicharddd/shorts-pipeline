"""The real Script stage: the draft checks and the worker's behaviour in the engine.

Nothing here touches the network or needs a key: the worker is given a fake runner.
"""
from __future__ import annotations

import json
import threading
import unittest
from dataclasses import replace

from engine import breakdown, rewrite
from engine.openrouter import ModelError
from engine.stages import make_script

from .helpers import EngineCase, Gauge, instrumented_stages, jobs_by, quiet, wait_until
from .test_breakdown import reply

SRC = ["This game just got delayed again.", "The studio says it needs until next year.", "Is it still worth the wait? Tell me below."]
GOOD = ["This game just slipped again.", "The studio now says it needs until next year.", "Is it still worth waiting for? Let me know."]
GOOD_SCRIPT = "\n\n".join(GOOD)
TICS = ["Signs off with 'Tell me below'", "Uses 'Listen,' to start"]
# a draft that passes the checks: a hook written fresh from the idea, and an ending of a stance and a question about it
PASSING = ["This studio just pushed its game back again, and the reason it gives is thin.", "The studio now says it needs until next year.",
           "A second delay is a bad sign. Is this game still worth the wait, or are you done with it?"]


def bd(seconds: float = 80.0) -> dict:
    b = breakdown.parse(json.dumps(reply()))
    b["real_seconds"] = seconds
    return b


def answer(script: str = GOOD_SCRIPT, problems: list | None = None, cost: float = 0.008) -> dict:
    return {"script": script, "problems": problems or [], "match": 74, "cost": cost, "tokens_in": 1500, "tokens_out": 300}



class TheClose(unittest.TestCase):
    def test_a_script_must_close_on_a_question_and_never_speak_for_the_studio(self):
        ok = ["The new league starts next week.", "It adds a trade menu you open from the map. Is that menu enough to bring you back, or is this league a skip?"]
        self.assertEqual(rewrite.voice_problems(ok, []), [])
        for tail in ("Will you be playing at launch? Let me know.", "Is it enough to bring you back? Let me know."):
            trailing = rewrite.voice_problems([ok[0], "It adds a trade menu. " + tail], [])
            self.assertTrue(any("does not end on a question" in x for x in trailing), (tail, trailing))
        for tail in ("What do you think?", "So, what are your thoughts on this?", "Will you be playing at launch?", "Are you excited?", "Good or bad?"):
            anyone = rewrite.voice_problems([ok[0], "It adds a trade menu. " + tail], [])
            self.assertTrue(any("would fit any video" in x for x in anyone), (tail, anyone))
        flat = rewrite.voice_problems(["Is it any good? Hard to say.", "The new league starts next week. That is all we know."], [])
        self.assertTrue(any("does not end on a question" in x for x in flat), flat)
        studio = rewrite.voice_problems(["The new league starts next week.", "The team hopes to see you there. Will you go?"], [])
        self.assertTrue(any("speaks for the studio" in x for x in studio), studio)

class DatesAsTheyAreSaid(unittest.TestCase):
    def test_the_day_of_a_date_gets_its_ending_and_no_other_number_does(self):
        said = {"Out December 2 on PS5.": "Out December 2nd on PS5.", "December 2, 2026": "December 2nd, 2026", "May 26.": "May 26th.",
                "Nov. 11 and Sept 23": "Nov. 11th and Sept 23rd", "March 1 or August 31": "March 1st or August 31st",
                "June 12, then April 22": "June 12th, then April 22nd"}
        for text, want in said.items():
            self.assertEqual(rewrite.say_dates(text), want)
        for same in ("December 2nd", "June 21st", "December 2027", "GTA 6 and Chapter 2", "State of Decay 2", "March 3.5 percent",
                     "March 1,000 players", "you may 5 times", "December 2-4", "May 50%"):
            self.assertEqual(rewrite.say_dates(same), same)

    def test_a_script_from_the_model_has_its_dates_written_as_said(self):
        items = rewrite.parse_items(json.dumps({"beats": ["It lands December 2 on PS5.", {"from": [2], "text": "GTA 6 slipped to May 26."}]}))
        self.assertEqual([i["text"] for i in items], ["It lands December 2nd on PS5.", "GTA 6 slipped to May 26th."])
        self.assertEqual(rewrite.parse_present(json.dumps({"beats": [{"text": "Out March 3."}]}), 1)[0]["text"], "Out March 3rd.")


class DraftChecks(unittest.TestCase):
    def test_the_match_gauge_agrees_with_the_editor(self):
        self.assertEqual(rewrite.match_percent("the cat sat", "The CAT stood!"), 67)
        self.assertEqual(rewrite.match_percent("anything", ""), 0)
        self.assertEqual(rewrite.source_beats(bd()), SRC)

    def test_a_good_draft_passes(self):
        self.assertEqual(rewrite.problems(PASSING, SRC, TICS), [])

    def test_the_hook_is_judged_as_a_hook_not_against_the_sources_opening(self):
        self.assertEqual(rewrite.hook_problems(PASSING[0]), [])
        self.assertIn("The hook is 5 words. It is one or two sentences, 12 to 32 words.", rewrite.problems(GOOD, SRC, []))
        slow = rewrite.hook_problems("Wait, this studio just pushed its game back again, and the reason is thin.")
        self.assertTrue(any('opens on "Wait,"' in x for x in slow), slow)
        for must in ("NOT a rewording of the source's opening line", 'from "idea"', "a stance and then a question", "would fit any video"):
            self.assertIn(must, rewrite.PROMPT)
        b = bd()
        self.assertNotIn("idea", json.loads(rewrite.messages(rewrite.plan(b), [])[1]["content"]))
        task = json.loads(rewrite.messages(rewrite.plan(dict(b, idea="The game slipped a second time.")), [])[1]["content"])
        self.assertEqual(task["idea"], "The game slipped a second time.")

    def test_shape_and_length_problems(self):
        self.assertEqual(rewrite.problems(GOOD[:2], SRC, []), ["The draft has 2 beats; the source has 3."])
        long = [GOOD[0], GOOD[1] + " and honestly that is a very long time to ask anybody to sit around for it", GOOD[2]]
        found = rewrite.problems(long, SRC, [])
        self.assertIn("Beat 2 is 25 words; the source beat is 8.", found)
        self.assertIn("The draft is 25 words; the source is 8.", found, "the hook and the last beat are not held to their source beats")
        tail = [PASSING[0], PASSING[1], PASSING[2] + " " + " ".join(["and more"] * 20)]
        self.assertIn("The last beat is 60 words; the source's is 9. Rewrite it, then the stance and the question, and no more.", rewrite.problems(tail, SRC, []))

    def test_too_close_and_too_far(self):
        self.assertIn("100% of the draft's wording is the source's own. It is too close to the original.", rewrite.problems(SRC, SRC, []))
        far = ["Another slip for our favourite title.", "Developers claim they require twelve more months.", "Would you keep holding out? Comment your thoughts please."]
        self.assertTrue(any("drifted too far" in p for p in rewrite.problems(far, SRC, [])))

    def test_house_voice_problems(self):
        def with_tail(tail):
            return [GOOD[0], GOOD[1], tail]

        cases = {
            "Is it still worth it — let me know.": "contains a dash",
            "Is it still worth it? [pause] Let me know.": "brackets",
            "Is it still worth it? Subscribe and let me know.": "subscribe, like or follow",
            "It's not a delay, it's a still worth the wait year.": "reveal",
            "Right. Is it still worth the wait this year?": '"Right."',
        }
        for tail, needle in cases.items():
            found = rewrite.problems(with_tail(tail), SRC, [])
            self.assertTrue(any(needle in p for p in found), (tail, found))

    def test_the_source_creators_habits_are_caught(self):
        self.assertEqual(rewrite.tic_phrases(TICS), ["tell me below", "listen"])
        kept = [GOOD[0], GOOD[1], "Is it still worth waiting for? Tell me below."]
        self.assertIn('The draft keeps the source creator\'s phrase "tell me below".', rewrite.problems(kept, SRC, TICS))
        opener = ["Listen, this game just slipped again.", GOOD[1], GOOD[2]]
        self.assertIn('A beat opens with "listen", one of the source creator\'s habits.', rewrite.problems(opener, SRC, TICS))
        self.assertEqual(rewrite.problems(PASSING, SRC, ["Speaks quickly"]), [], "a habit with no quoted phrase cannot be searched for")

    def test_the_editors_notes_reach_the_writer_only_when_there_are_some(self):
        plain = rewrite.messages(SRC, TICS)
        self.assertNotIn("editor_notes", plain[0]["content"] + plain[1]["content"])
        msgs = rewrite.messages(SRC, TICS, notes="Shadow is a class of this game.")
        self.assertIn("editor_notes", msgs[0]["content"])
        self.assertEqual(json.loads(msgs[1]["content"])["editor_notes"], "Shadow is a class of this game.")

    def test_parse_and_the_request(self):
        self.assertEqual(rewrite.parse('```json\n{"beats": ["a  b", "c"]}\n```'), ["a b", "c"])
        for junk in ("Here is your script", '{"beats": []}', '{"beats": ["ok", 5]}', "[]"):
            with self.assertRaises(ModelError):
                rewrite.parse(junk)
        msgs = rewrite.messages(SRC, TICS, previous="old draft", feedback=["Beat 2 is 25 words; the source beat is 8."])
        task = json.loads(msgs[1]["content"])
        self.assertEqual([b["words"] for b in task["source_beats"]], [6, 8, 9])
        self.assertEqual((task["previous_draft"], task["fix"][1]), ("old draft", "Beat 2 is 25 words; the source beat is 8."))
        sent = json.dumps(msgs).lower()
        for private in ("richard", "crimson", "oni", "darth"):
            self.assertNotIn(private, sent.replace("opinion", ""), "nothing personal goes to the model")


class ScriptCase(EngineCase):
    def start(self, runner):
        stages = [replace(s, work=make_script(runner)) if s.key == "script" else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        e = self.engine(stages=stages, approve_scripts=True)  # these tests watch the draft arrive at the gate
        quiet(e)
        return e

    def job(self, e, seconds=80.0, **kw):
        fields = dict(title="Real Short", channel="Moxsy", multiple=3.0, stage=2, status="queued", video_id="abc123XYZ_-")
        fields.update(kw)
        jid = e.create_job(**fields)
        if seconds is not None:
            with e.cond:
                e.store.update_job(jid, breakdown=bd(seconds))
        return jid

    @staticmethod
    def lines(e, jid):
        return [h["text"] for h in e.job_detail(jid)["history"]]

    def at_gate(self, e, jid):
        wait_until(lambda: jobs_by(e)[jid]["status"] == "waiting" and jobs_by(e)[jid]["stage"] == 2, msg="job waiting at the script gate")


class ScriptWorker(ScriptCase):
    def test_a_good_draft_lands_at_the_gate_with_its_cost(self):
        calls = []

        def runner(b, model, previous, feedback):
            calls.append((model, previous, feedback))
            return answer()

        e = self.start(runner)
        jid = self.job(e)
        e.set_running(True)
        self.at_gate(e, jid)
        self.assertEqual(calls, [("anthropic/claude-sonnet-5.5", "", None)])
        d = e.job_detail(jid)
        self.assertEqual((d["script"]["text"], d["cost"]), (GOOD_SCRIPT, 0.008))
        self.assertIn("Script by anthropic/claude-sonnet-5.5: $0.0080 (1,500 tokens in, 300 out)", self.lines(e, jid))
        self.assertIn("Draft written, 23 words of narration, 74% match to the source, about 11 s when voiced", self.lines(e, jid))

    def test_a_short_source_gets_a_note_about_the_house_floor(self):
        e = self.start(lambda b, m, p, f: answer())
        jid = self.job(e, seconds=49.0)
        e.set_running(True)
        self.at_gate(e, jid)
        self.assertIn("Note: this Short will run about 11 s, under the 70 s floor, because no usable research was found to add to it. Nothing was invented to reach it.", self.lines(e, jid))
        self.assertEqual(jobs_by(e)[jid]["under_floor"], "About 11 s, under the 70 s floor: no usable research was found to add to it.")

    def test_a_failed_draft_gets_one_more_go_and_is_told_what_was_wrong(self):
        calls = []
        answers = [answer("too close", ["It is too close to the original."], cost=0.007), answer(cost=0.008)]

        def runner(b, model, previous, feedback):
            calls.append(feedback)
            return answers.pop(0)

        e = self.start(runner)
        jid = self.job(e)
        e.set_running(True)
        self.at_gate(e, jid)
        self.assertEqual(calls, [None, ["It is too close to the original."]])
        d = e.job_detail(jid)
        self.assertEqual((d["script"]["text"], d["cost"]), (GOOD_SCRIPT, 0.015))
        self.assertIn("Draft rejected: It is too close to the original.", self.lines(e, jid))

    def test_failing_twice_sticks_the_job_but_keeps_the_draft_and_retry_sends_it_on(self):
        calls = []

        def runner(b, model, previous, feedback):
            calls.append(1)
            return answer("a flawed draft", ["Beat 2 is 25 words; the source beat is 8."])

        e = self.start(runner)
        e.max_tries = 1  # one try, to see what it leaves behind (three tries: test_flow.WorkersUnderRetry)
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="job stuck")
        self.assertEqual(len(calls), 2)
        self.assertEqual(jobs_by(e)[jid]["note"], "The draft failed its checks twice. Beat 2 is 25 words; the source beat is 8. "
                                                  "It is in the editor: fix it and press Retry, or press Rewrite.")
        self.assertEqual(e.job_detail(jid)["script"]["text"], "a flawed draft")
        e.save_script(jid, "a draft fixed by hand")
        e.job_action(jid, "retry")
        self.at_gate(e, jid)
        self.assertEqual(len(calls), 2, "Retry does not pay for another draft")
        self.assertEqual(e.job_detail(jid)["script"]["text"], "a draft fixed by hand")

    def test_a_refused_call_sticks_the_job_in_plain_words(self):
        def runner(b, model, previous, feedback):
            raise ModelError("The OpenRouter account is out of credit. Top it up, then press Retry.")

        e = self.start(runner)
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="job stuck")
        self.assertEqual(jobs_by(e)[jid]["note"], "The OpenRouter account is out of credit. Top it up, then press Retry.")

    def test_a_script_typed_by_hand_is_never_overwritten_until_rewrite_is_pressed(self):
        calls = []

        def runner(b, model, previous, feedback):
            calls.append(previous)
            return answer()

        e = self.start(runner)
        jid = self.job(e, script="my own words")
        e.set_running(True)
        self.at_gate(e, jid)
        self.assertEqual((calls, e.job_detail(jid)["script"]["text"]), ([], "my own words"))
        e.job_action(jid, "rewrite")
        wait_until(lambda: calls, msg="the model asked for a rewrite")
        self.at_gate(e, jid)
        self.assertEqual(calls, ["my own words"], "the model sees the old text so the new one differs")
        self.assertEqual(e.job_detail(jid)["script"]["text"], GOOD_SCRIPT)
        self.assertIn("Rewrite requested", self.lines(e, jid))

    def test_rewrite_while_stopped_keeps_the_text_until_the_new_draft_arrives(self):
        e = self.start(lambda b, m, p, f: answer())
        jid = self.job(e, script="draft one", status="waiting", progress=100)
        e.job_action(jid, "rewrite")
        self.assertEqual((jobs_by(e)[jid]["status"], e.job_detail(jid)["script"]["text"]), ("queued", "draft one"))
        e.set_running(True)
        self.at_gate(e, jid)
        self.assertEqual(e.job_detail(jid)["script"]["text"], GOOD_SCRIPT)

    def test_a_restart_does_not_pay_for_the_same_draft_twice(self):
        calls = []

        def runner(b, model, previous, feedback):
            calls.append(1)
            return answer()

        e = self.start(runner)
        jid = self.job(e)
        e.set_running(True)
        self.at_gate(e, jid)
        with e.cond:  # as if the engine died after the draft was saved but before the job reached the gate
            e.store.update_job(jid, status="queued", progress=0)
            e._changed()
        self.at_gate(e, jid)
        self.assertEqual(len(calls), 1)

    def typing_while_the_model_writes(self, results, typed="MY OWN HAND-TYPED SCRIPT", **job):
        """Run the Script worker with the model held at a gate, type into the editor meanwhile, then let it answer."""
        gate, calls, seq = threading.Event(), [], list(results)
        self.addCleanup(gate.set)

        def runner(b, model, previous, feedback):
            calls.append(previous)
            gate.wait(10)
            return seq.pop(0)

        e = self.start(runner)
        jid = self.job(e, **job)
        e.set_running(True)
        wait_until(lambda: calls, msg="the model to be asked")
        e.save_script(jid, typed)
        gate.set()
        self.at_gate(e, jid)
        return e, jid, calls

    def test_text_typed_while_the_first_draft_is_being_written_is_kept(self):
        e, jid, calls = self.typing_while_the_model_writes([answer()])
        d = e.job_detail(jid)
        self.assertEqual(d["script"]["text"], "MY OWN HAND-TYPED SCRIPT")
        self.assertEqual(d["cost"], 0.008, "the call was made, so it is still paid for and shown")
        self.assertIn("Script by anthropic/claude-sonnet-5.5: $0.0080 (1,500 tokens in, 300 out)", self.lines(e, jid))
        self.assertIn("Kept your text; the new draft was discarded", self.lines(e, jid))
        self.assertFalse(any(l.startswith("Draft written") for l in self.lines(e, jid)))
        with e.cond:  # the stage runs again (a restart, say): the request counts as answered, so nothing is paid twice
            e.store.update_job(jid, status="queued", progress=0)
            e._changed()
        self.at_gate(e, jid)
        self.assertEqual((len(calls), e.job_detail(jid)["script"]["text"]), (1, "MY OWN HAND-TYPED SCRIPT"))

    def test_text_typed_while_a_rewrite_is_in_flight_is_kept(self):
        e, jid, calls = self.typing_while_the_model_writes([answer()], script="draft one", variant=1)
        self.assertEqual(calls, ["draft one"])
        self.assertEqual(e.job_detail(jid)["script"]["text"], "MY OWN HAND-TYPED SCRIPT")
        self.assertIn("Kept your text; the new draft was discarded", self.lines(e, jid))

    def test_saving_the_text_unchanged_does_not_block_the_draft(self):
        e, jid, _calls = self.typing_while_the_model_writes([answer()], typed="draft one", script="draft one", variant=1)
        self.assertEqual(e.job_detail(jid)["script"]["text"], GOOD_SCRIPT)
        self.assertNotIn("Kept your text; the new draft was discarded", self.lines(e, jid))

    def test_text_typed_while_a_draft_fails_its_checks_is_kept_and_goes_to_the_gate(self):
        bad = answer("a flawed draft", ["Beat 2 is 25 words; the source beat is 8."])
        e, jid, calls = self.typing_while_the_model_writes([bad, bad])
        self.assertEqual(len(calls), 2)
        d = e.job_detail(jid)
        self.assertEqual((d["script"]["text"], d["job"]["status"], d["cost"]), ("MY OWN HAND-TYPED SCRIPT", "waiting", 0.016))
        self.assertIn("Kept your text; the new draft was discarded", self.lines(e, jid))

    def test_a_sample_job_gets_the_pretend_script(self):
        calls = []
        e = self.start(lambda b, m, p, f: calls.append(1) or answer())
        jid = self.job(e, seconds=None)
        e.set_running(True)
        self.at_gate(e, jid)
        self.assertEqual(calls, [])
        self.assertTrue(e.job_detail(jid)["script"]["text"].strip())
