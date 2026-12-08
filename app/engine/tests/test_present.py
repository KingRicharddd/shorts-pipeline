"""A source that is a reaction, or plays many clips, is presented instead of rewritten (breakdown.settle_kind, rewrite's "present")."""
from __future__ import annotations

import json
import unittest

from engine import breakdown, rewrite


def source(clip_lines: tuple[int, ...] = ()) -> dict:
    lines = ["What? They changed the rewards.", "You guys are the worst studio alive.", "Rewards now need a login during the order.",
             "You disgust me, honestly.", "It used to carry over for weeks.", "This is a whole other level, man.", "So that is the change."]
    rows = [{"start": i * 5.0, "end": i * 5.0 + 4.0, "text": t} for i, t in enumerate(lines)]
    return {"duration_seconds": 35.0, "hook": lines[0], "transcript": rows,
            "beats": [{"start": 0.0, "end": 15.0, "purpose": "hook", "summary": "a"}, {"start": 15.0, "end": 35.0, "purpose": "payoff", "summary": "b"}],
            "on_screen": [{"start": 0.0, "end": 35.0, "what": "face cam over an article", "text": "Major Order rewards now need a login in the period."}],
            "creator_tics": [], "_clips": [{"lines": [n], "who": "streamer on video", "shown": "face cam"} for n in clip_lines]}


def answer(b: dict, kind: str, news: str = "Rewards now need a login during the order.") -> str:
    return json.dumps({"creator_voice": "a man", "clips": b.pop("_clips"), "captions": True, "kind": kind, "news": news})


class TheKindOfSource(unittest.TestCase):
    def test_a_reaction_keeps_no_clip_and_is_presented(self):
        b = source((2, 4))
        notes = breakdown.mark_clips(b, answer(b, "reaction"))
        self.assertEqual((b["style"], b["kind"], b["news"], "clips" in b, "captions" in b), ("present", "reaction", "Rewards now need a login during the order.", False, False))
        self.assertFalse(any("clip" in r or "speaker" in r for r in b["transcript"]))
        self.assertIn("presents the news itself", notes[-1])
        self.assertEqual(rewrite.plan(b)["mode"], "present")

    def test_more_than_two_clips_is_presented_and_two_are_kept(self):
        many = source((2, 4, 6))
        notes = breakdown.mark_clips(many, answer(many, "report"))
        self.assertEqual((many.get("style"), "clips" in many), ("present", False))
        self.assertIn("plays 3 clips", notes[-1])
        two = source((2, 4))
        breakdown.mark_clips(two, answer(two, "commentary"))
        self.assertEqual((two.get("style"), len(two["clips"]), two["kind"]), (None, 2, "commentary"))
        plain = source()
        breakdown.mark_clips(plain, answer(plain, "nonsense"))
        self.assertEqual((plain.get("style"), plain.get("kind"), "clips" in plain), (None, None, False), "an unknown kind changes nothing")

    def test_a_skit_is_presented_from_its_point_and_every_kind_keeps_its_idea(self):
        b = source((2, 4))
        raw = json.loads(answer(b, "skit", news=""))
        raw["idea"] = "Helldivers now pays out a Major Order only to players who log in while it runs, and the joke is that loyal players get nothing."
        notes = breakdown.mark_clips(b, json.dumps(raw))
        self.assertEqual((b["style"], b["kind"], b["news"], b["idea"], "clips" in b), ("present", "skit", raw["idea"], raw["idea"], False))
        self.assertIn("is a skit", notes[-1])
        p = rewrite.plan(b)
        self.assertEqual((p["mode"], p["kind"], p["idea"]), ("present", "skit", raw["idea"]))
        system, user = rewrite.messages(p, [])
        self.assertIn("The source Short is a skit", system["content"])
        self.assertIn("write no dialogue and no characters", system["content"])
        self.assertNotIn("personal reaction to a piece of news", system["content"])
        self.assertEqual(json.loads(user["content"])["idea"], raw["idea"])
        plain = source()
        raw = json.loads(answer(plain, "report"))
        raw["idea"] = "Rewards changed."
        breakdown.mark_clips(plain, json.dumps(raw))
        self.assertEqual((plain.get("style"), plain["idea"]), (None, "Rewards changed."), "a report is rewritten as before, with its idea kept for the hook")
        for must in ('"skit"', "One person plays every part", "TO EACH OTHER", "playing every part", '"idea"', "never the plot of the scene"):
            self.assertIn(must, breakdown.CLIP_PROMPT)

    def test_the_question_tells_a_composed_opinion_from_venting(self):
        for must in ('"commentary"', '"reaction"', "SEEN talking", "never how the creator feels", 'answer "commentary"'):
            self.assertIn(must, breakdown.CLIP_PROMPT)


HOOK = "Helldivers just changed who gets paid for a Major Order, and you now have to log in while it runs."


class ThePresentation(unittest.TestCase):
    FACTS = [{"text": "The Steam rating fell to Mostly Negative with 37% positive reviews.", "source_title": "t", "source_url": "u"}]

    def shape(self) -> dict:
        b = source()
        breakdown.mark_clips(b, answer(b, "reaction"))
        return rewrite.plan(b)

    def test_the_writer_is_given_the_news_the_screen_and_the_facts_not_a_beat_list(self):
        p = self.shape()
        system, user = rewrite.messages(p, [], facts=self.FACTS)
        task = json.loads(user["content"])
        self.assertEqual((task["news"], task["on_screen_text"], task["research_facts"][0]["fact"], len(task["source_says"])),
                         ("Rewards now need a login during the order.", ["Major Order rewards now need a login in the period."], 1, 2))
        for must in ("PRESENTS the news itself", "REPORTED, never adopted", "Never mention the source creator", "about " + str(p["words"]["target"]) + " words"):
            self.assertIn(must, system["content"])
        self.assertNotIn("30 percent", system["content"])

    def draft(self, hook: str, words: int = 250) -> list[dict]:
        body = " ".join(["Players now have to be online while an order runs to get paid for it, and plenty of them are unhappy about that."] * 30).split()[:words]
        return rewrite.parse_present(json.dumps({"beats": [{"text": hook, "facts": []}, {"text": " ".join(body) + ". Is a forced login a fair price for those rewards, or should Helldivers hand them back?", "facts": [1]}]}), 2)

    def test_a_draft_is_checked_for_borrowed_feeling_figures_and_length(self):
        p = self.shape()
        good = rewrite.check_present(self.draft(HOOK), p, [], self.FACTS)
        self.assertEqual((good["problems"], good["used"]), ([], [1]))
        self.assertTrue(rewrite.HOUSE_FLOOR_SECONDS <= good["seconds"] <= rewrite.HOUSE_CEILING_SECONDS)
        mine = rewrite.check_present(self.draft(HOOK + " Honestly, this disgusts me."), p, [], self.FACTS)
        self.assertTrue(any("takes the reaction as its own" in x for x in mine["problems"]), mine["problems"])
        made_up = rewrite.check_present(self.draft(HOOK + " It lost 90% of its players."), p, [], self.FACTS)
        self.assertTrue(any("figure (90)" in x for x in made_up["problems"]), made_up["problems"])
        long = rewrite.check_present(self.draft(HOOK, 420), p, [], self.FACTS)
        self.assertTrue(any("must come in under" in x for x in long["problems"]))
        thin = rewrite.check_present(self.draft(HOOK, 60), p, [], self.FACTS)
        self.assertEqual((thin["problems"], "nothing was padded" in thin["short"]), ([], True), "short is allowed once the research is used up")
        self.assertEqual(self.draft("x")[0]["from"], [1, 2], "each block is matched against the whole source")

    def test_one_paid_call_writes_it(self):
        b = source()
        breakdown.mark_clips(b, answer(b, "reaction"))
        reply = json.dumps({"beats": [{"text": i["text"], "facts": i["facts"]} for i in self.draft(HOOK)]})
        real, rewrite.openrouter.chat = rewrite.openrouter.chat, lambda body: {"text": reply, "cost": 0.02, "tokens_in": 1, "tokens_out": 1}
        self.addCleanup(setattr, rewrite.openrouter, "chat", real)
        got = rewrite.run(dict(b, research=self.FACTS), "m")
        self.assertEqual((got["mode"], got["problems"], got["used"], "[clip" in got["script"]), ("present", [], [1], False))


from .helpers import EngineCase, jobs_by, wait_until  # noqa: E402
from .test_quality import FACTS, ThroughTheEngine as _Engine  # noqa: E402


class PresentedThroughTheEngine(EngineCase):
    """The Script worker on a reaction: research is asked about the news, and a source with nothing under it stops."""

    start, job, at_gate = _Engine.start, _Engine.job, _Engine.at_gate
    lines = staticmethod(_Engine.lines)

    def reaction(self, news: str = "Rewards now need a login during the order.", screen: bool = True) -> dict:
        b = source()
        b.pop("_clips")
        if not screen:
            b["on_screen"][0]["text"] = ""
        breakdown.settle_kind(b, "reaction", news)
        return b

    def test_a_reaction_is_researched_from_its_news_and_written_as_a_presentation(self):
        asked, given = [], []

        def researcher(title, published, said, model):
            asked.append(said)
            return {"facts": FACTS, "dropped": [], "pages": 4, "cost": 0.01}

        def runner(bd, model, previous, feedback):
            given.append((bd.get("style"), bd.get("research")))
            return {"script": "Rewards now need a login during the order.\n\nThe studio said on 12 November that the patch adds 40 new missions.", "problems": [], "match": 20, "cost": 0.02,
                    "tokens_in": 1, "tokens_out": 1, "mode": "present", "seconds": 72.0, "blocks": [{"kind": "beat", "from": [1, 2], "facts": []}, {"kind": "beat", "from": [1, 2], "facts": [1]}],
                    "used": [1], "short": ""}

        e = self.start(runner, researcher)
        jid = self.job(e, self.reaction())
        e.set_running(True)
        self.at_gate(e, jid)
        self.assertEqual(len(asked), 1)
        self.assertIn("Rewards now need a login during the order.", asked[0])
        self.assertEqual(given, [("present", FACTS)])
        d = e.job_detail(jid)
        self.assertEqual(d["script"]["mode"], "present")
        self.assertEqual([f["text"] for f in d["research"]["facts"]], [FACTS[0]["text"]])
        self.assertIn("The source is a reaction, not a report, so the news underneath it is researched and presented instead", " ".join(self.lines(e, jid)))

    def test_a_reaction_with_no_news_under_it_stops_and_says_why(self):
        called = []

        def runner(bd, model, previous, feedback):
            called.append(1)
            raise AssertionError("nothing to write from")

        e = self.start(runner, lambda *a: {"facts": [], "dropped": [], "pages": 0, "cost": 0.0})
        jid = self.job(e, self.reaction(news="", screen=False))
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="the job stops")
        self.assertEqual(called, [])
        self.assertIn("no news could be found underneath it to present", json.dumps(e.job_detail(jid)))


del _Engine


class StartFromScratch(EngineCase):
    """A finished Short can be made again from its source as a new job, which takes the old one's place."""

    def test_a_finished_job_starts_again_as_a_new_job_at_the_breakdown(self):
        e = self.engine()
        old = e.create_job(title="Real Short", channel="Some Creator", multiple=3.0, stage=8, status="done", script="kept", video_id="abc123XYZ_-",
                           published="2026-11-30T00:00:00+00:00", views=900, topic="a topic")
        e.job_action(old, "restart")
        jobs = jobs_by(e)
        new = max(jobs)
        self.assertEqual(list(jobs), [new], "the old card is gone")
        self.assertGreater(new, old)
        row = e.store.job(new)
        self.assertEqual((row["stage"], row["status"], row["title"], row["video_id"], row["topic"], row["views"], row["published"]),
                         (1, "queued", "Real Short", "abc123XYZ_-", "a topic", 900, "2026-11-30T00:00:00+00:00"))
        self.assertIn(f"the same source Short as job {old}", " ".join(h["text"] for h in e.job_detail(new)["history"]))

    def test_only_a_finished_job_with_a_source_can_start_again(self):
        from engine.scheduler import ApiError
        e = self.engine()
        busy = e.create_job(title="x", channel="c", multiple=1.0, stage=3, status="queued", video_id="abc123XYZ_-")
        bare = e.create_job(title="x", channel="c", multiple=1.0, stage=8, status="done")
        for jid in (busy, bare):
            with self.assertRaises(ApiError):
                e.job_action(jid, "restart")
        self.assertEqual(len(jobs_by(e)), 2)
