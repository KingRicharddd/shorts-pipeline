"""A job made from an idea the user typed instead of a source Short (Engine.add_idea, breakdown.of_idea, research.idea)."""
from __future__ import annotations

import json
import unittest
from dataclasses import replace

from engine import breakdown, research, rewrite
from engine.errors import ApiError
from engine.stages import NO_FACTS_FOR_IDEA, make_breakdown, make_script

from .helpers import EngineCase, Gauge, instrumented_stages, jobs_by, quiet, wait_until
from .test_quality import FACTS

IDEA = "Why Helldivers 2 players are angry about Major Order rewards. Keep it fair to the studio."
HOOK = "Helldivers just changed who gets paid for a Major Order, and you now have to log in while it runs."


def page(url: str, words: str) -> dict:
    return {"url": url, "title": "A page", "content": words}


class TheIdeaAsASource(unittest.TestCase):
    def test_an_idea_is_presented_from_its_facts_alone(self):
        b = breakdown.of_idea(IDEA)
        p = rewrite.plan(b)
        self.assertEqual((p["mode"], p["kind"], p["news"], p["beats"], p["idea"]), ("present", "idea", IDEA, [], IDEA))
        system, user = rewrite.messages(p, [], facts=FACTS)
        task = json.loads(user["content"])
        self.assertEqual((task["news"], task["source_says"], task["on_screen_text"], len(task["research_facts"])), (IDEA, [], [], 2))
        for must in ("There is no source video", "comes from the research facts and from \"source_says\" and nowhere else", "PRESENTS the topic"):
            self.assertIn(must, system["content"])
        self.assertNotIn("personal reaction", system["content"])
        self.assertIsNone(breakdown.source_view(b))

    def test_one_paid_call_writes_it_and_a_made_up_figure_is_refused(self):
        body = " ".join(["The studio said the patch adds new missions, and players finished the campaign quickly, which is where the complaints start."] * 30).split()[:230]

        def reply(extra: str = "") -> str:
            return json.dumps({"beats": [{"text": HOOK, "facts": []},
                                         {"text": " ".join(body) + f".{extra} Is a forced login a fair price for those rewards, or should Helldivers hand them back?", "facts": [1, 2]}]})
        real = rewrite.openrouter.chat
        self.addCleanup(setattr, rewrite.openrouter, "chat", real)
        b = dict(breakdown.of_idea(IDEA), research=FACTS)
        rewrite.openrouter.chat = lambda body_: {"text": reply(), "cost": 0.02, "tokens_in": 1, "tokens_out": 1}
        good = rewrite.run(b, "m")
        self.assertEqual((good["mode"], good["problems"], good["used"]), ("present", [], [1, 2]))
        rewrite.openrouter.chat = lambda body_: {"text": reply(" It lost 90% of its players."), "cost": 0.02, "tokens_in": 1, "tokens_out": 1}
        self.assertTrue(any("figure (90)" in x for x in rewrite.run(b, "m")["problems"]))
        with self.assertRaises(rewrite.openrouter.ModelError):  # a real source with nothing said in it is still refused
            rewrite.run({"transcript": [], "beats": []}, "m")


class TheResearch(unittest.TestCase):
    def test_the_idea_is_searched_and_a_thin_first_search_gets_a_second_look(self):
        asked = []
        first = [{"text": "The studio said rewards now need a login during the order.", "source_url": "https://studio.example/a", "source_title": "x"}]
        second = [{"text": "The Steam rating fell to Mostly Negative with 37% positive reviews.", "source_url": "https://news.example/b", "source_title": "y"},
                  {"text": "The studio said rewards now need a login during the order.", "source_url": "https://studio.example/a", "source_title": "x"},
                  {"text": "It sold 90 million copies.", "source_url": "https://news.example/b", "source_title": "y"}]
        pages = [page("https://studio.example/a", "The studio said rewards now need a login during the order."),
                 page("https://news.example/b", "The Steam rating fell to Mostly Negative with 37% positive reviews this week.")]

        def chat(body: dict) -> dict:
            asked.append(body)
            return {"text": json.dumps({"facts": first if len(asked) == 1 else second}), "citations": pages, "cost": 0.01, "tokens_in": 10, "tokens_out": 5}
        got = research.idea(IDEA, "2026-12-08", "m", chat)
        self.assertEqual(len(asked), 2)
        self.assertIn(IDEA, asked[0]["messages"][0]["content"])
        self.assertIn("Today is 2026-12-08", asked[0]["messages"][0]["content"])
        self.assertTrue(asked[0]["messages"][1]["content"].startswith("Why Helldivers 2 players are angry"))
        self.assertIn("reacted", asked[1]["messages"][1]["content"])
        self.assertEqual(asked[0]["plugins"][0]["id"], "web")
        self.assertEqual([f["text"] for f in got["facts"]], [first[0]["text"], second[0]["text"]], "the repeat is left out, and so is the figure no page backs")
        self.assertEqual((got["cost"], got["pages"], len(got["dropped"])), (0.02, 4, 1))

    def test_enough_facts_from_one_search_is_one_search(self):
        facts = [{"text": f"The studio said the patch adds {n} new missions.", "source_url": "https://studio.example/a", "source_title": "x"} for n in range(40, 47)]
        calls = []

        def chat(body: dict) -> dict:
            calls.append(1)
            return {"text": json.dumps({"facts": facts}), "citations": [page("https://studio.example/a", " ".join(f["text"] for f in facts))], "cost": 0.01, "tokens_in": 1, "tokens_out": 1}
        got = research.idea(IDEA, "2026-12-08", "m", chat)
        self.assertEqual((len(calls), len(got["facts"])), (1, 7))


class ThroughTheEngine(EngineCase):
    def start(self, runner, idea_researcher, breakdown_runner=None):
        def never(*_a):
            raise AssertionError("an idea has no Short to break down")
        swap = {"breakdown": make_breakdown(breakdown_runner or never), "script": make_script(runner, idea_researcher=idea_researcher)}
        stages = [replace(s, work=swap[s.key]) if s.key in swap else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        e = self.engine(stages=stages, approve_scripts=True, tries=1)
        quiet(e)
        return e

    @staticmethod
    def written(bd, model, previous, feedback):
        return {"script": HOOK + "\n\nThe studio said on 12 November that the patch adds 40 new missions.", "problems": [], "match": 0, "cost": 0.02, "tokens_in": 1, "tokens_out": 1,
                "mode": "present", "seconds": 74.0, "blocks": [{"kind": "beat", "from": [], "facts": []}, {"kind": "beat", "from": [], "facts": [1]}], "used": [1], "short": ""}

    def test_a_typed_idea_becomes_a_job_is_researched_and_written(self):
        asked, given = [], []

        def idea_researcher(idea, today, model):
            asked.append((idea, len(today)))
            return {"facts": FACTS, "dropped": [], "pages": 6, "cost": 0.01}

        def runner(bd, model, previous, feedback):
            given.append((bd.get("style"), bd.get("kind"), bd.get("news"), bd.get("research")))
            return self.written(bd, model, previous, feedback)

        e = self.start(runner, idea_researcher)
        jid = e.add_idea("  " + IDEA.replace(". ", ".   \n\n ") + " ")
        tidy = IDEA.replace(". ", ".\n")
        j = e.store.job(jid)
        self.assertEqual((j["title"], j["channel"], j["stage"], j["status"], j["video_id"], j["idea"]),
                         ("Why Helldivers 2 players are angry about Major Order rewards", "Your idea", 1, "queued", None, {"text": tidy}))
        brief = jobs_by(e)[jid]
        self.assertEqual((brief["idea"], brief["url"], brief["multiple"]), (True, None, None))
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "waiting" and jobs_by(e)[jid]["stage"] == 2, msg="the idea's draft waits at the script gate")
        self.assertEqual(asked, [(tidy, 10)])
        self.assertEqual(given, [("present", "idea", tidy, FACTS)])
        d = e.job_detail(jid)
        self.assertEqual((d["source"], d["script"]["mode"]), ({"hook": tidy, "beats": []}, "present"))
        self.assertEqual([f["text"] for f in d["research"]["facts"]], [FACTS[0]["text"]])
        said = " ".join(h["text"] for h in d["history"])
        for line in ("Added from your idea", "there is nothing to break down", "its facts are researched first"):
            self.assertIn(line, said)
        self.assertEqual(e.store.job(jid)["breakdown"]["kind"], "idea")

    def test_an_idea_no_fact_is_found_for_stops_and_a_retry_searches_again(self):
        searches, wrote = [], []

        def idea_researcher(idea, today, model):
            searches.append(1)
            return {"facts": [] if len(searches) == 1 else FACTS, "dropped": [], "pages": 3, "cost": 0.01}

        def runner(bd, model, previous, feedback):
            wrote.append(1)
            return self.written(bd, model, previous, feedback)

        e = self.start(runner, idea_researcher)
        jid = e.add_idea(IDEA)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="the job stops with nothing to write from")
        self.assertEqual((len(searches), wrote), (1, []))
        self.assertIn(NO_FACTS_FOR_IDEA, json.dumps(e.job_detail(jid)))
        e.job_action(jid, "retry")
        wait_until(lambda: jobs_by(e)[jid]["status"] == "waiting" and jobs_by(e)[jid]["stage"] == 2, msg="the retry finds facts and writes")
        self.assertEqual((len(searches), wrote), (2, [1]))

    def test_what_is_not_an_idea_is_refused(self):
        e = self.start(self.written, lambda *a: {"facts": FACTS, "dropped": [], "pages": 1, "cost": 0.0})
        for bad, says in ((None, "as text"), ("GTA 6", "Say a little more"), ("x" * 1501, "under 1,500")):
            with self.assertRaises(ApiError) as c:
                e.add_idea(bad)
            self.assertEqual(c.exception.status, 400)
            self.assertIn(says, c.exception.message)
        e.add_idea(IDEA)
        with self.assertRaises(ApiError) as again:
            e.add_idea(IDEA.upper())
        self.assertEqual(again.exception.status, 409)
        self.assertEqual(len(e.state()["jobs"]), 1)


# -- ideas taken from a longer video (ideas.py, Engine.add_link) ---------------------------------------
from engine import ideas  # noqa: E402

from .test_topics import Fakes, detail  # noqa: E402

LONG = "longVIDEO01"
SAID = ["Arrowhead replaced GameGuard with Easy Anti-Cheat on October 20.", "Steam reviews that day were 265 positive and 1,667 negative."]


def found(*rows: dict) -> str:
    return json.dumps({"ideas": list(rows)})


def an_idea(title: str = "Helldivers 2 swapped its anti-cheat", start: object = 130, end: object = 275, picture: str = "gameplay", said: object = None, **more) -> dict:
    return dict({"title": title, "pitch": "Why the swap to Easy Anti-Cheat set off a review bomb.", "start": start, "end": end,
                 "said": SAID if said is None else said, "picture": picture}, **more)


class ReadingTheIdeas(unittest.TestCase):
    def test_only_ideas_that_stand_are_kept(self):
        got = ideas.read("Here you go:\n" + found(
            an_idea(), an_idea("A second story", "5:10", "7:45", "talking"), an_idea("Helldivers 2 swapped its anti-cheat"),
            an_idea("No facts under it", said=[]), an_idea("Too short a stretch", 300, 310), an_idea("Starts past the end", 700, 760),
            an_idea("", 10, 90), an_idea("Runs past the end", 500, 9999, "nonsense"), "junk"), 600.0)
        self.assertEqual([(i["title"], i["start"], i["end"], i["picture"]) for i in got],
                         [("Helldivers 2 swapped its anti-cheat", 130.0, 275.0, "gameplay"), ("A second story", 310.0, 465.0, "talking"), ("Runs past the end", 500.0, 600.0, "mixed")])
        self.assertEqual(got[0]["said"], SAID)
        self.assertEqual(ideas.read(found(), 600.0), [])
        for bad in ("not json", json.dumps({"ideas": "x"}), json.dumps([1])):
            with self.assertRaises(ideas.IdeasError):
                ideas.read(bad, 600.0)

    def test_the_video_is_handed_to_the_model_and_an_unreadable_reply_is_asked_for_again(self):
        asked = []

        def chat(body: dict) -> dict:
            asked.append(body)
            return {"text": "sorry" if len(asked) == 1 else found(an_idea()), "cost": 0.03, "tokens_in": 100, "tokens_out": 10}
        got = ideas.find(LONG, 600.0, "m", chat)
        self.assertEqual((len(asked), len(got["ideas"]), got["cost"]), (2, 1, 0.06))
        self.assertEqual(asked[0]["messages"][0]["content"][1], {"type": "video_url", "video_url": {"url": "https://www.youtube.com/watch?v=" + LONG}})
        with self.assertRaises(ideas.IdeasError) as c:
            ideas.find(LONG, 600.0, "m", lambda body: {"text": "sorry", "cost": 0.03, "tokens_in": 1, "tokens_out": 1})
        self.assertEqual(c.exception.cost, 0.06)

    def test_a_video_idea_gives_the_writer_what_the_video_states(self):
        p = rewrite.plan(breakdown.of_idea("Title\nPitch", SAID))
        self.assertEqual((p["mode"], p["beats"]), ("present", SAID))
        self.assertEqual(json.loads(rewrite.messages(p, [], facts=[])[1]["content"])["source_says"], SAID)


class ALongVideo(EngineCase):
    def engine_with(self, reply, seconds: float = 600):
        self.f = Fakes([], {LONG: detail(LONG, seconds=seconds, title="Ten Minutes Of News", width=1920, height=1080)},
                       chat=reply if callable(reply) else (lambda body: {"text": reply, "cost": 0.04, "tokens_in": 1, "tokens_out": 1}))
        return self.engine(start=False, topic_tools=self.f.tools())

    @staticmethod
    def settled(e):
        wait_until(lambda: not e.state()["research"]["busy"], msg="the video has been watched")
        return e.state()["research"]

    def test_a_long_video_is_watched_and_each_idea_is_offered_as_a_candidate(self):
        e = self.engine_with(found(an_idea(), an_idea("A second story", 310, 465, "talking")))
        self.assertIsNone(e.add_link("https://www.youtube.com/watch?v=" + LONG))
        r = self.settled(e)
        self.assertEqual((r["text"], r["ok"], r["cost"], r["spent"]), ('2 ideas found in "Ten Minutes Of News". Pick the ones you want', True, 0.04, 0.04))
        jobs = e.state()["jobs"]
        self.assertEqual([(j["title"], j["channel"], j["status"], j["stage"], j["idea"], j["idea_from"], j["url"]) for j in jobs],
                         [("Helldivers 2 swapped its anti-cheat", "Big Channel", "candidate", 0, True, "Ten Minutes Of News · 2:10 to 4:35", f"https://www.youtube.com/watch?v={LONG}&t=130s"),
                          ("A second story", "Big Channel", "candidate", 0, True, "Ten Minutes Of News · 5:10 to 7:45", f"https://www.youtube.com/watch?v={LONG}&t=310s")])
        first, second = (e.store.job(j["id"]) for j in jobs)
        self.assertEqual((first["video_id"], first["idea"]["said"], first["idea"]["text"]), (None, SAID, "Helldivers 2 swapped its anti-cheat\nWhy the swap to Easy Anti-Cheat set off a review bomb."))
        self.assertEqual(first["brief"]["links"], [{"video": LONG, "note": "the video this idea was taken from", "start": 130.0, "end": 275.0}], "a stretch that shows the game is offered as footage")
        self.assertIsNone(second["brief"], "a stretch of somebody talking is not")
        self.assertEqual(e.source_video(first["id"]), LONG)
        e.job_action(first["id"], "pick")
        j = e.store.job(first["id"])
        self.assertEqual((j["stage"], j["status"]), (1, "queued"))
        self.assertIn("Picked from the ideas found in a video", [h["text"] for h in e.job_detail(first["id"])["history"]])

    def test_a_direction_typed_with_the_link_decides_which_ideas_are_offered_and_stays_with_them(self):
        asked = []

        def reply(body):
            asked.append(body["messages"][0]["content"][0]["text"])
            return {"text": found(an_idea(), an_idea("A second story", 310, 465, "talking")), "cost": 0.04, "tokens_in": 1, "tokens_out": 1}
        e = self.engine_with(reply)
        self.assertIsNone(e.add_own("https://www.youtube.com/watch?v=" + LONG, "Only the anti-cheat story"))
        self.settled(e)
        self.assertTrue(asked[0].endswith("The direction: Only the anti-cheat story"))
        first, second = (e.store.job(j["id"]) for j in e.state()["jobs"])
        self.assertEqual((first["brief"]["notes"], len(first["brief"]["links"]), second["brief"]), ("Only the anti-cheat story", 1, {"notes": "Only the anti-cheat story", "links": []}))
        self.assertIn("Your direction: Only the anti-cheat story", [h["text"] for h in e.job_detail(first["id"])["history"]])
        e2 = self.engine_with(found())
        e2.add_own(LONG, "Only the anti-cheat story")
        self.assertEqual(self.settled(e2)["text"], 'No idea found in "Ten Minutes Of News" that fits your direction')
        e3 = self.engine_with(reply)
        e3.add_link(LONG)
        self.settled(e3)
        self.assertNotIn("The direction:", asked[-1], "no direction, no extra words in the request")

    def test_the_same_video_again_adds_nothing_twice_and_a_video_with_nothing_in_it_says_so(self):
        e = self.engine_with(found(an_idea()))
        e.add_link(LONG)
        self.settled(e)
        e.add_link(LONG)
        self.assertEqual(self.settled(e)["text"], 'The ideas in "Ten Minutes Of News" are already on the board')
        self.assertEqual(len(e.state()["jobs"]), 1)
        e2 = self.engine_with(found())
        e2.add_link(LONG)
        r = self.settled(e2)
        self.assertEqual((r["text"], r["ok"], len(e2.state()["jobs"])), ('No idea found in "Ten Minutes Of News" that would stand alone as a Short', False, 1))

    def test_a_video_that_cannot_be_watched_says_why_and_frees_the_slot(self):
        def chat(body):
            raise rewrite.openrouter.ModelError("OpenRouter is not answering.")
        e = self.engine_with(chat)
        e.add_link(LONG)
        r = self.settled(e)
        self.assertEqual((r["text"], r["ok"]), ('Could not get ideas from "Ten Minutes Of News". The video could not be watched. OpenRouter is not answering.', False))
        e.research_topic("new games")  # the slot is free again
        self.settled(e)

    def test_a_video_over_the_limit_is_refused(self):
        e = self.engine_with(found(an_idea()), seconds=20 * 60)
        with self.assertRaises(ApiError) as c:
            e.add_link(LONG)
        self.assertIn("20 minutes long", c.exception.message)
        self.assertEqual(self.f.asked, [])

    def test_a_picked_video_idea_is_written_from_what_the_video_states_when_research_finds_nothing(self):
        given = []

        def runner(bd, model, previous, feedback):
            given.append((bd.get("said"), bd.get("research")))
            return ThroughTheEngine.written(bd, model, previous, feedback)
        swap = {"breakdown": make_breakdown(lambda *a: self.fail("an idea has no Short to break down")),
                "script": make_script(runner, idea_researcher=lambda *a: {"facts": [], "dropped": [], "pages": 2, "cost": 0.01})}
        stages = [replace(s, work=swap[s.key]) if s.key in swap else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        f = Fakes([], {LONG: detail(LONG, seconds=600, title="Ten Minutes Of News")}, chat=lambda body: {"text": found(an_idea()), "cost": 0.04, "tokens_in": 1, "tokens_out": 1})
        e = self.engine(stages=stages, approve_scripts=True, tries=1, topic_tools=f.tools())
        quiet(e)
        e.add_link(LONG)
        self.settled(e)
        jid = e.state()["jobs"][0]["id"]
        e.job_action(jid, "pick")
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "waiting" and jobs_by(e)[jid]["stage"] == 2, msg="the draft waits at the script gate")
        self.assertEqual(given, [(SAID, [])])
        self.assertIn("rests on what the video this idea came from states", " ".join(h["text"] for h in e.job_detail(jid)["history"]))


if __name__ == "__main__":
    unittest.main()
