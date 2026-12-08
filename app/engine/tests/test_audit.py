"""The AI audit of a draft (audit.py) and its place in the Script stage.

Nothing here touches the network or needs a key: the model call is swapped for a scripted one.
"""
from __future__ import annotations

import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from engine import audit, rewrite
from engine.openrouter import ModelError
from engine.stages import make_script

from .helpers import EngineCase, Gauge, instrumented_stages, jobs_by, quiet, wait_until
from .test_rewrite import PASSING as GOOD, SRC, answer, bd

GOOD_SCRIPT = "\n\n".join(GOOD)

# A draft that passes every check the Script stage had before the audit, and still has a hard ban in it.
TELL = [GOOD[0], "The studio now says it needs until next year; that's the plan.", GOOD[2]]
FIXED = [GOOD[0], "The studio now says it needs until next year, and that's the plan.", GOOD[2]]


def draft(beats: list[str] = TELL) -> dict:
    """What rewrite.run hands the stage for those beats."""
    return {"script": "\n\n".join(beats), "problems": [], "match": 74, "cost": 0.008, "tokens_in": 1500, "tokens_out": 300, "mode": "keep",
            "seconds": 11.0, "blocks": [{"kind": "beat", "from": [i + 1]} for i in range(len(beats))], "used": [], "short": ""}


def says(texts: list[str], flags: list[str] | None = None, cost: float = 0.006):
    """A model that answers the audit with these blocks."""
    sent: list[dict] = []

    def chat(body: dict) -> dict:
        sent.append(body)
        return {"text": json.dumps({"blocks": [{"n": i + 1, "text": t} for i, t in enumerate(texts)], "flags": flags or []}),
                "cost": cost, "tokens_in": 2000, "tokens_out": 250, "citations": []}

    chat.sent = sent  # type: ignore[attr-defined]
    return chat


class TheCopyOfTheLinter(unittest.TestCase):
    def test_the_patterns_are_there_and_every_one_compiles(self):
        self.assertTrue(audit.READY)
        self.assertGreater(len(audit.PATTERNS), 200)
        self.assertIn("contraction_rate_pct", audit.LIMITS)

    def test_the_engines_copy_is_the_skills_own_files(self):
        skill = Path.home() / ".claude" / "skills" / "ai-auditor" / "lint"
        if not skill.is_dir():
            self.skipTest("no AI Auditor skill on this PC")
        engine = Path(audit.__file__).resolve().parent
        for theirs, ours in (("audit_lint.py", "audit_lint.py"), ("patterns.json", "audit_patterns.json")):
            self.assertEqual((skill / theirs).read_bytes(), (engine / ours).read_bytes(), f"{ours} has drifted from the skill: run scripts/sync-auditor.py")


class TheLint(unittest.TestCase):
    def test_a_plain_script_is_clean(self):
        got = audit.lint(GOOD)
        self.assertEqual((got["hard"], got["strong"], audit.summary(got), audit.hard_problems(got)), ([], [], "clean", []))

    def test_hard_bans_are_found_with_their_block(self):
        got = audit.lint(["The patch is not just a balance pass but a full rework.", "It lands next week; servers go down first."])
        self.assertEqual([(h["id"], h["block"]) for h in got["hard"]], [("not-just-but", 1), ("semicolon", 2)])
        self.assertTrue(audit.summary(got).startswith("2 hard bans"), audit.summary(got))
        said = audit.hard_problems(got)
        self.assertEqual(len(said), 2)
        self.assertTrue(said[1].startswith('Block 2 uses ";", a shape the house bans because it sounds machine-written.'), said)

    def test_the_old_check_passed_what_the_lint_catches(self):
        self.assertEqual(rewrite.problems(TELL, SRC, []), [], "the draft passes the Script stage's own checks")
        self.assertEqual([h["id"] for h in audit.lint(TELL)["hard"]], ["semicolon"])


class TheFactFreeze(unittest.TestCase):
    def test_a_rewording_that_keeps_its_names_and_figures_stands(self):
        self.assertEqual(audit.frozen("So Arrowhead cut the cap to 250, and I think that's fair.", "Arrowhead cut the cap to 250, which I think is fair."), "")

    def test_a_moved_figure_or_name_does_not(self):
        before = "So Arrowhead cut the cap to 250 for the MASSIVE update."
        self.assertEqual(audit.frozen(before, "So Arrowhead cut the cap to 300 for the MASSIVE update."), "a figure changed")
        self.assertEqual(audit.frozen(before, "So the studio cut the cap to 250 for the MASSIVE update."), '"arrowhead" was dropped')
        self.assertEqual(audit.frozen(before, "So Arrowhead cut the cap to 250 for the big update."), '"massive" was dropped')
        self.assertEqual(audit.frozen(before, "So Arrowhead and Sony cut the cap to 250 for the MASSIVE update."), '"sony" was added')
        self.assertEqual(audit.frozen("It costs three dollars.", "It costs 3 dollars."), "a figure changed")


class ThePass(unittest.TestCase):
    def run_with(self, chat, r: dict | None = None) -> dict:
        with mock.patch.object(audit.openrouter, "chat", chat):
            return audit.run(bd(), r or draft(), "some/model")

    def test_a_reply_must_be_one_text_per_block(self):
        self.assertEqual(audit.parse('```json\n{"blocks": [{"n": 1, "text": "a  b"}, "c"], "flags": ["Block 2 needs a source.", 7]}\n```', 2),
                         (["a b", "c"], ["Block 2 needs a source."], {}))
        self.assertEqual(audit.parse('{"blocks": ["a", "b"], "kept": [{"block": 2, "why": "a  plain statement"}, {"block": "x", "why": "no"}, {"block": 1}]}', 2)[2], {2: "a plain statement"})
        for junk in ("Sure, here it is", '{"blocks": []}', '{"blocks": [{"n": 1, "text": "a"}]}', '{"blocks": [{"n": 1}, {"n": 2, "text": "b"}]}'):
            with self.assertRaises(ModelError):
                audit.parse(junk, 2)

    def test_a_good_audit_replaces_the_draft_and_its_cost_is_kept_apart(self):
        chat = says(FIXED, flags=["Block 2 has no source for the date."])
        got = self.run_with(chat)
        a = got["audit"]
        self.assertEqual((got["script"], got["problems"], got["cost"]), ("\n\n".join(FIXED), [], 0.008))
        self.assertEqual((a["ran"], a["used"], a["changed"], a["blocks"], a["cost"], a["before"], a["after"]), (True, True, 1, 3, 0.006, "1 hard ban", "clean"))
        self.assertEqual(a["flags"], ["Block 2 has no source for the date."])
        task = json.loads(chat.sent[0]["messages"][1]["content"])
        self.assertEqual(([row["words"] for row in task["script"]], task["lint"]), ([15, 12, 20], [{"block": 2, "found": ";", "kind": "semicolon"}]))
        self.assertEqual(chat.sent[0]["model"], "some/model")
        sent = json.dumps(chat.sent).lower()
        for private in ("richard", "crimson", "oni", "darth"):
            self.assertNotIn(private, sent.replace("opinion", ""), "nothing personal goes to the model")

    def test_a_block_that_moved_a_figure_is_put_back_and_its_ban_then_fails_the_draft(self):
        got = self.run_with(says([GOOD[0], "The studio now says it needs until 2027, and that's the plan.", GOOD[2]]))
        self.assertEqual(got["script"], "\n\n".join(TELL))
        self.assertEqual((got["audit"]["used"], got["audit"]["ran"]), (False, True))
        self.assertIn("a figure changed", got["audit"]["why"])
        self.assertEqual(len(got["problems"]), 1)
        self.assertIn('Block 2 uses ";"', got["problems"][0])

    def test_a_loose_pattern_kept_on_purpose_does_not_fail_the_draft_but_an_exact_one_always_does(self):
        loose = "Players weren't expecting that from the game, and the first chapter is slow. You're picking up booze for a neighbor."
        got = audit.lint([loose, "It lands next week; servers go down first."])
        self.assertEqual([(h["id"], h["cat"]) for h in got["hard"]], [("not-x-its-y", "contrast"), ("semicolon", "written")])
        self.assertEqual(len(audit.hard_problems(got)), 2)
        left = audit.hard_problems(got, {1: "a plain statement", 2: "I like semicolons"})
        self.assertEqual(len(left), 1)
        self.assertIn('Block 2 uses ";"', left[0])

    def test_what_was_kept_on_purpose_is_said_with_its_reason(self):
        def chat(body):
            return {"text": json.dumps({"blocks": TELL, "kept": [{"block": 2, "why": "It reads fine aloud."}], "flags": []}), "cost": 0.006, "tokens_in": 1, "tokens_out": 1, "citations": []}

        got = self.run_with(chat)
        self.assertEqual((got["audit"]["kept"], len(got["problems"])), ([], 1), "a semicolon is exact: it cannot be kept")

    def test_an_audit_that_breaks_the_drafts_own_checks_is_thrown_away(self):
        long = FIXED[1] + " and honestly that is a very long time to ask anybody to sit around waiting for it"
        got = self.run_with(says([GOOD[0], long, GOOD[2]]))
        self.assertEqual(got["script"], "\n\n".join(TELL))
        self.assertIn("failed the draft's own checks", got["audit"]["why"])

    def test_an_audit_that_adds_a_tell_is_thrown_away(self):
        got = self.run_with(says([GOOD[0] + " Let that sink in.", GOOD[1], GOOD[2]]), draft(GOOD))
        self.assertEqual((got["script"], got["problems"], got["audit"]["used"]), (GOOD_SCRIPT, [], False))
        self.assertIn("linted worse", got["audit"]["why"])

    def test_nothing_to_change_leaves_a_clean_draft_alone(self):
        got = self.run_with(says(GOOD), draft(GOOD))
        self.assertEqual((got["script"], got["problems"], got["audit"]["why"], got["audit"]["cost"]), (GOOD_SCRIPT, [], "nothing needed changing", 0.006))

    def test_a_call_that_cannot_be_made_or_read_costs_the_draft_nothing(self):
        def refused(body):
            raise ModelError("The model did not answer.")

        got = self.run_with(refused, draft(GOOD))
        self.assertEqual((got["script"], got["problems"], got["audit"]["ran"]), (GOOD_SCRIPT, [], False))
        self.assertIn("could not be made", got["audit"]["why"])

        def junk(body):
            return {"text": "Sure! Here is the script.", "cost": 0.002, "tokens_in": 10, "tokens_out": 5, "citations": []}

        got = self.run_with(junk, draft(GOOD))
        self.assertEqual((got["script"], got["audit"]["ran"], got["audit"]["cost"], got["audit"]["why"]),
                         (GOOD_SCRIPT, True, 0.002, "The audit's reply was not in the expected format."))


class InTheScriptStage(EngineCase):
    def start(self, runner, auditor):
        stages = [replace(s, work=make_script(runner, auditor=auditor)) if s.key == "script" else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        e = self.engine(stages=stages, approve_scripts=True)
        quiet(e)
        return e

    def job(self, e):
        jid = e.create_job(title="Real Short", channel="Moxsy", multiple=3.0, stage=2, status="queued", video_id="abc123XYZ_-")
        with e.cond:
            e.store.update_job(jid, breakdown=bd())
        return jid

    @staticmethod
    def lines(e, jid):
        return [h["text"] for h in e.job_detail(jid)["history"]]

    def test_the_audited_draft_is_what_reaches_the_gate_and_its_cost_is_counted(self):
        seen = []

        def auditor(b, r, model):
            seen.append((r["script"], model))
            return dict(r, script="\n\n".join(FIXED), audit={"ran": True, "cost": 0.006, "tokens_in": 2000, "tokens_out": 250, "blocks": 3, "changed": 1, "used": True,
                                                             "why": "", "before": "1 hard ban", "after": "clean", "measures": ["Contraction rate %: 67 (needs at least 80)"],
                                                             "flags": ["Block 2 has no source for the date."]})

        e = self.start(lambda b, m, p, f: answer("\n\n".join(TELL)), auditor)
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "waiting" and jobs_by(e)[jid]["stage"] == 2, msg="job waiting at the script gate")
        self.assertEqual(seen, [("\n\n".join(TELL), "anthropic/claude-sonnet-5.5")])
        d = e.job_detail(jid)
        self.assertEqual((d["script"]["text"], d["cost"]), ("\n\n".join(FIXED), 0.014))
        said = self.lines(e, jid)
        for line in ("AI audit by anthropic/claude-sonnet-5.5: $0.0060 (2,000 tokens in, 250 out)",
                     "AI audit: 1 of 3 blocks reworded to sound less machine-written. Lint before: 1 hard ban. After: clean.",
                     "AI audit note (not a failed check): Contraction rate %: 67 (needs at least 80)",
                     "The auditor flags for you: Block 2 has no source for the date."):
            self.assertIn(line, said)

    def test_a_ban_the_audit_leaves_behind_sends_the_draft_back_to_the_writer(self):
        told = []
        drafts = ["\n\n".join(TELL), GOOD_SCRIPT]

        def runner(b, model, previous, feedback):
            told.append(feedback)
            return answer(drafts.pop(0))

        def auditor(b, r, model):
            left = ['Block 2 uses ";", a shape the house bans because it sounds machine-written.'] if ";" in r["script"] else []
            return dict(r, problems=left, audit={"ran": True, "cost": 0.006, "tokens_in": 1, "tokens_out": 1, "blocks": 3, "changed": 0, "used": False,
                                                 "why": "nothing needed changing", "before": "x", "after": "x", "measures": [], "flags": []})

        e = self.start(runner, auditor)
        jid = self.job(e)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "waiting" and jobs_by(e)[jid]["stage"] == 2, msg="job waiting at the script gate")
        self.assertEqual(told, [None, ['Block 2 uses ";", a shape the house bans because it sounds machine-written.']])
        self.assertEqual(e.job_detail(jid)["script"]["text"], GOOD_SCRIPT)
        self.assertIn('Draft rejected: Block 2 uses ";", a shape the house bans because it sounds machine-written.', self.lines(e, jid))
        self.assertIn("AI audit: the draft stands as written, because nothing needed changing. Lint: x", self.lines(e, jid))
