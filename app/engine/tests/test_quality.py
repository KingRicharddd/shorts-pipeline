"""The quality round: every Short written to 70 to 90 s (tightened, kept or expanded with research), and played
clips kept with their own picture and sound instead of being dubbed.

Nothing here touches the network or needs a key: research, clip finding and every model call are fakes. The tests
that build a track or render need ffmpeg, like the rest of the suite's.
"""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from engine import assemble, breakdown, clips, master, research, rewrite, scan, shots, topics, voice
from engine.openrouter import ModelError
from engine.scan import ChannelCheck, Short
from engine.stages import make_script, real_voice

from .helpers import EngineCase, FakeVoice, Gauge, instrumented_stages, jobs_by, quiet, wait_until


def sentence(n: int, seed: str = "word") -> str:
    """A sentence of exactly n words."""
    return " ".join(f"{seed}{i}" for i in range(n - 1)) + " end."


def source(beat_words: list[int], clip_at: int | None = None, clip_seconds: float = 6.0) -> dict:
    """A breakdown whose beats have these word counts, each beat ten seconds; with `clip_at`, a played clip after
    that beat (counted from 0)."""
    lines, beats, t = [], [], 0.0
    for i, n in enumerate(beat_words):
        said = sentence(n, f"b{i}w")
        lines.append({"start": t, "end": t + 10, "text": said[:-1] + "?" if i == len(beat_words) - 1 else said})  # a Short closes on a question
        beats.append({"start": t, "end": t + 10, "purpose": "hook" if not i else "detail", "summary": "x"})
        t += 10
        if clip_at == i:
            lines.append({"start": t, "end": t + clip_seconds, "text": "We are about eighteen months behind the original date."})
            beats[-1]["end"] = t + clip_seconds
            t += clip_seconds
    b = {"duration_seconds": t, "hook": lines[0]["text"], "transcript": lines, "beats": beats, "on_screen": [{"start": 0.0, "end": t, "what": "gameplay", "text": ""}],
         "creator_tics": [], "real_seconds": t}
    if clip_at is not None:
        breakdown.mark_clips(b, json.dumps({"clips": [{"lines": [clip_at + 2], "who": "the studio's CEO", "shown": "an interview on a stage"}], "captions": True}))
    return b


def beat(n: int, text: str) -> dict:
    return {"kind": "beat", "from": [n], "text": text}


def reword(text: str) -> str:
    """The same beat with about a quarter of its words changed: what a 30% rewrite does to the match."""
    w = text.split()
    return " ".join("other" if i % 4 == 0 else x for i, x in enumerate(w))


FACTS = [{"text": "The studio said on 12 November that the patch adds 40 new missions.", "source_title": "Studio blog", "source_url": "https://studio.example/blog/patch"},
         {"text": "Eurogamer reported that players finished the campaign in about 25 hours.", "source_title": "Eurogamer", "source_url": "https://www.eurogamer.net/a"}]


class Budget(unittest.TestCase):
    def test_the_estimate_reproduces_the_three_measured_tracks(self):
        for words, chunks, seconds in ((55, 4, 20.58), (205, 7, 65.11), (541, 12, 162.13)):
            self.assertAlmostEqual(rewrite.estimate_seconds(words, chunks), seconds, delta=0.2)

    def test_the_word_budget_is_the_estimate_turned_round_and_leaves_room_for_clips(self):
        n = rewrite.word_budget(78, 8)
        self.assertEqual(n, 248)
        self.assertAlmostEqual(rewrite.estimate_seconds(n, 8), 78, delta=0.3)
        with_clip = rewrite.word_budget(78, 8, clip_seconds=10, clips=1)
        self.assertAlmostEqual(rewrite.estimate_seconds(with_clip, 8, 10, 1), 78, delta=0.3)
        self.assertLess(with_clip, n)

    def test_the_three_cases(self):
        short, fits, long = rewrite.plan(source([12, 14, 14, 14])), rewrite.plan(source([30, 40, 40, 40, 40, 40])), rewrite.plan(source([50] * 12))
        self.assertEqual([p["mode"] for p in (short, fits, long)], ["expand", "keep", "tighten"])
        self.assertTrue(70 <= fits["estimate"] <= 90 and short["estimate"] < 70 and long["estimate"] > 90)
        for p in (short, long):  # what the writer is asked for lands inside the range the check accepts
            self.assertTrue(p["words"]["low"] < p["words"]["target"] < p["words"]["high"])
        self.assertEqual(fits["words"]["target"], 230)

    def test_a_clip_counts_its_own_length_and_none_of_its_words(self):
        plain, with_clip = rewrite.plan(source([30, 40, 40, 40])), rewrite.plan(source([30, 40, 40, 40], clip_at=1, clip_seconds=20))
        self.assertEqual(len(with_clip["beats"]), 4)
        self.assertAlmostEqual(with_clip["estimate"] - plain["estimate"], 20 + rewrite.CLIP_EDGE_SECONDS, delta=0.11)
        script = "One two three.\n\n[clip 1] The CEO: “We are behind.”\n\nFour five."
        self.assertEqual(voice.split_for_voice(script), ["One two three.", "Four five."])
        self.assertEqual([p["kind"] for p in voice.script_parts(script)], ["voice", "clip", "voice"])
        self.assertAlmostEqual(rewrite.script_seconds(script, {1: 6.0}), rewrite.estimate_seconds(5, 2, 6.0, 1))


class Checks(unittest.TestCase):
    def test_a_long_source_that_the_whole_text_gauge_rejected_now_passes_beat_by_beat(self):
        # Ten beats that share a vocabulary: each rewritten beat borrows a third of its words from OTHER beats, so
        # against the whole source it reads as nearly all the source's words, against its own beat as about 70%.
        vocab = [f"w{i}" for i in range(40)]
        src = [" ".join(vocab[(b * 7 + i) % 40] for i in range(24)) for b in range(10)]
        draft = [" ".join((vocab[(b * 7 + i) % 40] if i % 3 else vocab[(b * 7 + i + 26) % 40]) for i in range(24)) for b in range(10)]
        draft[-1] += "?"
        self.assertGreater(rewrite.match_percent(" ".join(src), " ".join(draft)), rewrite.MATCH_HIGH)
        self.assertLessEqual(rewrite.beat_match(list(zip(src, draft))), rewrite.MATCH_HIGH)
        self.assertEqual(rewrite.problems(draft, src, []), [])

    def test_keep_with_a_clip_wants_every_beat_and_the_clip_in_its_place(self):
        p = rewrite.plan(source([30, 40, 40, 40, 40, 40], clip_at=1, clip_seconds=4))
        good = [beat(1, reword(p["beats"][0])), beat(2, reword(p["beats"][1])), {"kind": "clip", "n": 1}] + [beat(i, reword(p["beats"][i - 1])) for i in (3, 4, 5, 6)]
        self.assertEqual(p["mode"], "keep")
        self.assertEqual(rewrite.check(good, p, [])["problems"], [])
        moved = [good[0], good[2], good[1]] + good[3:]
        self.assertIn("A clip is not in its place between the same beats as in the source.", rewrite.check(moved, p, [])["problems"])
        self.assertTrue(any("Every clip stays" in x for x in rewrite.check([g for g in good if g["kind"] != "clip"], p, [])["problems"]))
        text = rewrite.script_text(good, p["clips"])
        self.assertIn("[clip 1] the studio's CEO: “We are about eighteen months behind the original date.”", text)
        self.assertEqual(rewrite.check(good, p, [])["problems"], [], "a clip's own words (and its brackets) are never judged as narration")

    def test_tightened(self):
        p = rewrite.plan(source([40] * 14))
        self.assertEqual(p["mode"], "tighten")
        keep = [1, 2, 4, 6, 9, 12, 14]
        good = [beat(n, reword(p["beats"][n - 1])) for n in keep]
        got = rewrite.check(good, p, [])
        self.assertEqual(got["problems"], [])
        self.assertTrue(rewrite.CHECK_LOW <= got["seconds"] <= rewrite.CHECK_HIGH)
        merged = good[:2] + [{"kind": "beat", "from": [4, 5], "text": reword(p["beats"][3])}] + good[3:]
        self.assertEqual(rewrite.check(merged, p, [])["problems"], [], "a beat may cover several source beats")
        says = lambda items: " ".join(rewrite.check(items, p, [])["problems"])  # noqa: E731
        self.assertIn("The hook must stay", says(good[1:]))
        self.assertIn("out of the source's order", says([good[0], good[2], good[1]] + good[3:]))
        self.assertIn("never longer than what it covers", says(good[:1] + [beat(2, reword(p["beats"][1]) + " " + sentence(30, "extra"))] + good[2:]))
        self.assertIn("It must come in under 88 s", says([beat(n, reword(p["beats"][n - 1])) for n in range(1, 13)]))
        self.assertIn("It was cut too far", says(good[:3]))
        self.assertIn("Nothing may be added here", says(good[:3] + [{"kind": "added", "facts": [1], "text": "A new thing."}] + good[3:]))
        self.assertIn("which source beats it covers", says([good[0], {"kind": "beat", "from": [], "text": "Something."}]))

    def expanded(self, p, paragraphs):
        items = [beat(1, reword(p["beats"][0]))] + paragraphs + [beat(i, reword(p["beats"][i - 1])) for i in range(2, len(p["beats"]) + 1)]
        return items

    def test_expanded(self):
        p = rewrite.plan(source([14, 30, 30, 30, 30]))
        self.assertEqual(p["mode"], "expand")
        facts = FACTS + [{"text": sentence(40, f"fact{i}x"), "source_title": "t", "source_url": f"https://e.example/{i}"} for i in range(3)]
        para = lambda nums, text: {"kind": "added", "facts": nums, "text": text}  # noqa: E731
        body = [para([1], "The studio said on 12 November that the patch adds 40 new missions, which is a lot."), para([2], "Eurogamer reported players finished the campaign in about 25 hours."),
                para([3], sentence(40, "fact0x")), para([4], sentence(40, "fact1x")), para([5], sentence(22, "fact2x"))]
        got = rewrite.check(self.expanded(p, body), p, [], facts)
        self.assertEqual(got["problems"], [])
        self.assertEqual((got["used"], got["short"]), ([1, 2, 3, 4, 5], ""))
        self.assertTrue(rewrite.CHECK_LOW <= got["seconds"] <= rewrite.CHECK_HIGH)
        says = lambda paragraphs: " ".join(rewrite.check(self.expanded(p, paragraphs), p, [], facts)["problems"])  # noqa: E731
        self.assertIn("does not name the research facts", says(body[:4] + [para([], "Something new happened.")]))
        self.assertIn("does not name the research facts", says(body[:4] + [para([9], "Something new happened.")]))
        self.assertIn("has a figure (90) that is not in the facts it cites", says(body[:4] + [para([1], "The patch adds 90 new missions.")]))
        self.assertIn("That is padding", says(body[:4] + [para([2], sentence(80, "waffle"))]))
        self.assertIn("Use more of the research facts (2 of 5 used)", says(body[:2]))
        first = [body[0]] + self.expanded(p, body[1:])
        self.assertIn("may not open or close the script", " ".join(rewrite.check(first, p, [], facts)["problems"]))
        stretched = [dict(i, text=i["text"] + " " + sentence(20, "stretch")) if i.get("from") == [2] else i for i in self.expanded(p, body)]
        self.assertIn("Beat 2 is", " ".join(rewrite.check(stretched, p, [], facts)["problems"]), "an existing line is never stretched to gain length")

    def test_too_little_real_material_passes_short_and_says_so(self):
        p = rewrite.plan(source([14, 30, 30, 30, 30]))
        body = [{"kind": "added", "facts": [1, 2], "text": "The studio said on 12 November that the patch adds 40 new missions. Eurogamer reported players finished the campaign in about 25 hours."}]
        got = rewrite.check(self.expanded(p, body), p, [], FACTS)
        self.assertEqual(got["problems"], [])
        self.assertIn("under the 70 s floor: all 2 researched facts are used and nothing was padded", got["short"])
        none = rewrite.check([beat(i, reword(t)) for i, t in enumerate(p["beats"], 1)], p, [], [])
        self.assertEqual(none["problems"], [], "with no facts the source's own length is all there is")

    def test_the_house_voice_rules_hold_in_every_case_and_on_added_paragraphs(self):
        p = rewrite.plan(source([14, 30, 30, 30, 30]))
        for bad, word in (("The studio said the patch adds 40 new missions — a lot.", "dash"), ("Subscribe for more, the patch adds 40 new missions.", "subscribe"),
                          ("The patch adds 40 new missions (really).", "brackets"), ("It's not a patch, it's a whole game with 40 new missions.", "reveal")):
            found = " ".join(rewrite.check(self.expanded(p, [{"kind": "added", "facts": [1], "text": bad}]), p, [], FACTS)["problems"])
            self.assertIn(word, found)

    def test_the_gauge_for_the_editor_follows_the_draft_and_survives_hand_edits(self):
        b = source([14, 30, 30])
        src = rewrite.source_beats(b)
        script = "\n\n".join([reword(src[0]), "A paragraph added from research with nothing of the source in it.", reword(src[1]), reword(src[2])])
        blocks = [{"kind": "beat", "from": [1]}, {"kind": "added", "facts": [1]}, {"kind": "beat", "from": [2]}, {"kind": "beat", "from": [3]}]
        with_plan = rewrite.gauge(b, script, blocks)
        self.assertTrue(70 <= with_plan <= 80, with_plan)
        by_hand = rewrite.gauge(b, script + "\n\nOne more line typed by hand.", blocks)
        self.assertLess(by_hand, with_plan, "blocks no longer line up: every spoken block is matched to its nearest source beat")
        self.assertIsNone(rewrite.gauge(None, script))

    def test_the_reply_is_read_in_both_layouts(self):
        self.assertEqual(rewrite.parse_items('{"beats": ["One.", "Two."]}'), [beat(1, "One."), beat(2, "Two.")])
        got = rewrite.parse_items(json.dumps({"beats": [{"from": [1], "text": "One."}, {"clip": 1}, {"added": True, "facts": [2], "text": "New."}, {"from": [2, 3], "text": "Two."}]}))
        self.assertEqual([g["kind"] for g in got], ["beat", "clip", "added", "beat"])
        self.assertEqual(rewrite.parse('{"beats": [{"from": [1], "text": "One."}, {"clip": 1}]}'), ["One."])
        for junk in ("nope", '{"beats": []}', '{"beats": [{"from": [1]}]}'):
            with self.assertRaises(ModelError):
                rewrite.parse_items(junk)

    def test_the_request_only_changes_when_the_source_needs_it(self):
        fits = rewrite.plan(source([30, 40, 40, 40, 40, 40]))
        self.assertEqual(rewrite.messages(fits, [])[0]["content"], rewrite.PROMPT, "a source that fits and plays no clip gets the locked method word for word")
        self.assertEqual(rewrite.messages(fits["beats"], [])[0]["content"], rewrite.PROMPT)
        long = rewrite.messages(rewrite.plan(source([50] * 12)), [])[0]["content"]
        self.assertIn("The source is too long", long)
        short = rewrite.plan(source([12, 14, 14, 14]))
        asked = rewrite.messages(short, [], facts=FACTS)
        self.assertIn("The source is too short", asked[0]["content"])
        self.assertEqual(json.loads(asked[1]["content"])["research_facts"][0], {"fact": 1, "text": FACTS[0]["text"]},
                         "the outlet's name is kept from the model, or it writes the outlet into the read")
        self.assertEqual(rewrite.messages(short, [])[0]["content"], rewrite.PROMPT, "nothing to expand with: the plain rewrite")
        clip = rewrite.messages(rewrite.plan(source([30, 40, 40, 40, 40, 40], clip_at=1)), [])
        self.assertIn("Never rewrite it", clip[0]["content"])
        self.assertEqual(json.loads(clip[1]["content"])["source"][2]["clip"], 1)
        for m in (long, asked[0]["content"], clip[0]["content"]):
            self.assertIn("No em-dashes or en-dashes", m)
            self.assertNotIn("—", m)


class Research(unittest.TestCase):
    PAGES = [{"url": "https://studio.example/blog/patch/", "title": "Patch notes | Studio", "content": "On 12 November the studio said the patch adds 40 new missions and a new map."},
             {"url": "https://www.reddit.com/r/games/x", "title": "thread", "content": "the patch adds 40 new missions"},
             {"url": "https://www.eurogamer.net/a?utm_source=x", "title": "Eurogamer piece", "content": ""}]

    def facts(self, *rows):
        return json.dumps({"facts": [{"text": t, "source_url": u, "source_title": "what the model called it"} for t, u in rows]})

    def test_a_reply_is_read_with_or_without_a_fence_or_a_sentence_round_it(self):
        raw = self.facts(("A  fact.", "https://a.example/x"))
        for text in (raw, "```json\n" + raw + "\n```", "Here you go:\n" + raw):
            self.assertEqual(research.read(text), [{"text": "A fact.", "source_url": "https://a.example/x", "source_title": "what the model called it"}])
        self.assertEqual(research.read('{"facts": []}'), [])
        for junk in ("no", '{"facts": 3}'):
            with self.assertRaises(ModelError):
                research.read(junk)

    def test_only_a_fact_tied_to_a_returned_page_is_kept(self):
        rows = research.read(self.facts(
            ("The studio said on 12 November that the patch adds 40 new missions.", "https://www.studio.example/blog/patch"),   # the same page, written another way
            ("The patch adds 40 new missions.", "https://studio.example/blog/invented-by-the-model"),                          # an address the search never returned
            ("The studio said the patch adds 55 new missions.", "https://studio.example/blog/patch"),                          # a figure the page does not have
            ("Reviewers across Europe called the expansion a masterpiece of design.", "https://studio.example/blog/patch"),    # wording the page does not have
            ("The patch adds 40 new missions.", "https://www.reddit.com/r/games/x"),                                           # a forum
            ("Players finished it in 25 hours.", "https://www.eurogamer.net/a")))                                              # nothing of the page came back to check against
        kept, dropped = research.tie(rows, self.PAGES)
        self.assertEqual(kept, [{"text": "The studio said on 12 November that the patch adds 40 new missions.", "source_title": "Patch notes | Studio", "source_url": "https://studio.example/blog/patch/", "source_date": None}])
        self.assertEqual([d["why"] for d in dropped], ["its source address was not among the search results", "its figure 55 is not in what the page says",
                                                       "only 0% of its wording is in what the page says", "its source is a forum, social or video site",
                                                       "the search returned none of the page's words to check it against"])

    def test_run_sends_only_the_story_and_returns_what_survived(self):
        sent = {}

        def chat(body):
            sent.update(body)
            return {"text": self.facts(("The studio said the patch adds 40 new missions.", "https://studio.example/blog/patch"), ("Made up.", "https://nowhere.example/")),
                    "cost": 0.009, "tokens_in": 4000, "tokens_out": 300, "citations": self.PAGES}

        r = research.run("Big patch lands #gaming 🔥", "2026-11-30T10:00:00+00:00", "The patch is out.", "some/model", chat)
        self.assertEqual((len(r["facts"]), len(r["dropped"]), r["pages"], r["cost"]), (1, 1, 3, 0.009))
        self.assertEqual(sent["plugins"][0]["id"], "web")
        self.assertEqual(sent["messages"][1]["content"], "Big patch lands (November 2026): background, context and reaction to this gaming news story")
        self.assertIn("uploaded on 2026-11-30", sent["messages"][0]["content"])
        with self.assertRaises(ModelError) as bad:
            research.run("t", "", "s", "m", lambda body: {"text": "sorry", "cost": 0.004, "citations": []})
        self.assertEqual(bad.exception.cost, 0.004, "an unreadable answer was still paid for")


class SpeakerMarking(unittest.TestCase):
    def plain(self):
        return source([10, 12, 12, 12])

    def test_a_short_with_no_clip_is_unchanged(self):
        b = self.plain()
        before = copy.deepcopy(b)
        self.assertEqual(breakdown.mark_clips(b, '{"creator_voice": "a man", "clips": [], "captions": true}'), [])
        self.assertEqual(b, before)
        self.assertEqual([p["kind"] for p in breakdown.parts(b)], ["beat"] * 4)

    def test_lines_are_marked_only_on_a_clear_answer(self):
        b = self.plain()
        b["transcript"][1]["end"], b["transcript"][2]["start"] = 14.0, 14.5
        notes = breakdown.mark_clips(b, json.dumps({"clips": [{"lines": [2, 3], "who": "a  news anchor", "shown": "a studio desk"}, {"lines": [99, "x", True]}], "captions": False}))
        self.assertEqual(notes, [])
        self.assertEqual([(c["n"], c["start"], c["end"], c["who"]) for c in b["clips"]], [(1, 10.0, 30.0, "a news anchor")])
        self.assertTrue(b["clips"][0]["shown"].startswith("a studio desk"))
        self.assertIs(b["captions"], False)
        self.assertEqual([r.get("clip") for r in b["transcript"]], [None, 1, 1, None])
        self.assertEqual([p["kind"] for p in breakdown.parts(b)], ["beat", "clip", "beat"])
        self.assertEqual(len(rewrite.source_beats(b)), 2, "the clip's words are not the narrator's")
        self.assertIn("▶ Clip (a news anchor)", breakdown.source_view(b)["beats"][0])
        for junk in ("nope", '{"clips": 4}'):
            fresh = self.plain()
            with self.assertRaises(breakdown.BreakdownError):
                breakdown.mark_clips(fresh, junk)
            self.assertEqual(fresh, self.plain())

    def test_a_stretch_too_short_to_cut_to_and_a_short_that_is_mostly_clip_stay_the_narrators(self):
        b = self.plain()
        b["transcript"][1].update(end=11.0, text="Stop!")
        self.assertEqual(breakdown.mark_clips(b, '{"clips": [{"lines": [2], "who": "x"}]}'), [])
        self.assertNotIn("clips", b)
        self.assertNotIn("speaker", b["transcript"][1])
        mostly = self.plain()
        notes = breakdown.mark_clips(mostly, '{"clips": [{"lines": [1, 2, 3], "who": "x"}]}')
        self.assertIn("75% of the speech", notes[0])
        self.assertNotIn("clips", mostly)

    def test_asking_about_clips_never_fails_a_breakdown(self):
        real = breakdown.ask_clips
        self.addCleanup(setattr, breakdown, "ask_clips", real)
        b, base = self.plain(), {"cost": 0.0, "tokens_in": 0, "tokens_out": 0}
        breakdown.ask_clips = lambda model, vid, lines: {"text": "nonsense", "cost": 0.004, "tokens_in": 10, "tokens_out": 2}
        notes = breakdown.find_clips(b, "m", "vid", base)
        self.assertIn("Could not check this Short for played clips", notes[0])
        self.assertEqual((round(base["cost"], 3), b), (0.008, self.plain()), "two goes, both paid for, the breakdown untouched")

        def down(model, vid, lines):
            raise ModelError("No OpenRouter key found.", retry=False)

        breakdown.ask_clips = down
        self.assertIn("No OpenRouter key", breakdown.find_clips(b, "m", "vid", base)[0])


def tone(path: Path, seconds: float, hz: int = 220, video: bool = False) -> Path:
    """A real media file: a tone, with a test picture when `video`."""
    args = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"sine=frequency={hz}:duration={seconds}"]
    if video:
        args += ["-f", "lavfi", "-i", f"testsrc2=s=360x640:r=30:d={seconds}", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac"]
    subprocess.run(args + [str(path)], check=True, capture_output=True)
    return path


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class ClipInTheTrack(unittest.TestCase):
    """The voice track, the shots and the captions with a played clip at the start, in the middle and at the end."""

    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp(prefix="quality-"))
        cls.takes = [tone(cls.dir / f"take{i}.wav", 3.0, 200 + 40 * i) for i in range(3)]
        cls.clip = tone(cls.dir / "clip.mp4", 8.0, 600, video=True)
        cls.sound = clips.cut_sound(cls.clip, 2.0, 4.0, cls.dir / "clip01.wav")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    def build(self, at: int):
        order = self.takes[:at] + [self.sound] + self.takes[at:]
        m = master.build(order, self.dir / f"master{at}.wav", 0.25, clips={at})
        texts = ["One two three."] * 3
        texts.insert(at, "We are behind schedule.")
        return m, texts

    def test_the_clip_keeps_its_length_and_place_and_the_track_still_levels(self):
        for at in (0, 1, 3):
            m, texts = self.build(at)
            spans = m["spans"]
            self.assertAlmostEqual(spans[at]["end"] - spans[at]["start"], 4.0, delta=0.01, msg="a clip is never trimmed: its length is its picture's")
            for a, b in zip(spans, spans[1:]):
                self.assertAlmostEqual(b["start"] - a["end"], 0.25, delta=0.001)
            self.assertAlmostEqual(m["seconds"], spans[-1]["end"], delta=0.01)
            self.assertTrue(master.in_tolerance(m), m)
            # the shots: those that cover the clip show the clip, in step with its sound; the rest are untouched
            cells = shots.grid([dict(s, index=i) for i, s in enumerate(spans)], texts, m["seconds"])
            rec = {"n": 1, "from": "source_short", "file": str(self.clip), "at": 2.0, "seconds": 4.0, "who": "the CEO", "credit": None}
            marked = clips.mark_shots(cells, {at: spans[at]}, {at: rec})
            mine = [s for s in marked if s.get("clip")]
            self.assertEqual([s["chunk"] for s in mine], [at] * len(mine))
            self.assertTrue(mine and all(s["clip_from"] == "source_short" and s["file"] == str(self.clip) and s["credit"] is None for s in mine))
            for s in mine:  # picture and sound stay together: the file's moment moves with the shot's start
                self.assertAlmostEqual(s["at"], max(0.0, 2.0 + s["start"] - spans[at]["start"]), delta=0.002)
            self.assertEqual([s for s in marked if not s.get("clip")], [c for c in cells if c["chunk"] != at])
            self.assertEqual(clips.mark_shots(marked, {at: spans[at]}, {at: rec}), marked, "safe to run again")
            self.assertEqual(marked[0]["start"], 0.0)
            self.assertAlmostEqual(marked[-1]["end"], m["seconds"], delta=0.01)

    def test_a_render_with_a_clip_in_the_middle_keeps_the_editors_data_whole(self):
        m, texts = self.build(1)
        spans = m["spans"]
        footage = tone(self.dir / "game.mp4", 20.0, 100, video=True)
        cells = shots.grid(spans, texts, m["seconds"])
        plan = [dict(c, file=str(footage), at=1.0 + i, credit=None, missing=False, what="x", kind="gameplay") for i, c in enumerate(cells)]
        plan = clips.mark_shots(plan, {1: spans[1]}, {1: {"n": 1, "from": "original", "file": str(self.clip), "at": 2.0, "seconds": 4.0, "who": "the CEO", "credit": "Footage from CNBC", "channel": "CNBC"}})
        out = self.dir / "short.mp4"
        r = assemble.render(plan, self.dir / "master1.wav", spans, texts, out, nvenc=False, plate=self.dir / "plate.mp4")
        self.assertAlmostEqual(r["seconds"], m["seconds"], delta=0.1)
        self.assertEqual(len(r["cuts"]), len(plan))
        self.assertTrue(r["plate"] and (self.dir / "plate.mp4").is_file())
        said = [w for w in r["captions"] if spans[1]["start"] <= w["start"] < spans[1]["end"]]
        self.assertEqual([w["text"] for w in said], ["WE", "ARE", "BEHIND", "SCHEDULE"], "the clip's own words are captioned in the same one-word style")
        self.assertIn("SOURCE: CNBC", assemble.ass_file(r["captions"], plan))
        quiet_run = assemble.render(plan, self.dir / "master1.wav", spans, texts, out, nvenc=False, no_captions=[(spans[1]["start"], spans[1]["end"])])
        self.assertEqual([w["text"] for w in quiet_run["captions"]], ["ONE", "TWO", "THREE"] * 3, "burned-in captions: none of ours over that clip")
        loud = assemble.loudness(out)
        self.assertTrue(loud and abs(loud["lufs"] + 14.0) <= 1.0 and loud["peak"] <= -0.5, loud)


class WhereAClipComesFrom(unittest.TestCase):
    CLIP = {"n": 1, "start": 10.2, "end": 14.1, "who": "the studio's CEO", "said": "We are about eighteen months behind the original date.", "shown": "a stage"}
    STORY = {"video_id": "srcSHORT001", "title": "The CEO admits the delay", "channel": "Some Creator", "published": "2026-11-30T00:00:00+00:00"}
    MODELS = {"pick": "cheap/model", "watch": "watching/model"}
    CURVE = [(-20.0 if (i // 7) % 2 else -45.0) + (i % 5) for i in range(1000)]   # the source Short's sound: 20 s at 20 ms steps

    def tools(self, same: bool = True, found: bool = True, short_ok: bool = True, results=None):
        calls = {"sections": [], "chat": 0}

        def search(q, n=8):
            return results if results is not None else [
                {"id": "origVIDEO01", "title": "CEO interview, full", "channel": "CNBC Television", "seconds": 420, "views": 9},
                {"id": "srcSHORT001", "title": "the Short itself", "channel": "Some Creator", "seconds": 51, "views": 9},
                {"id": "other000001", "title": "another creator's take", "channel": "Some Creator", "seconds": 300, "views": 9}]

        def chat(body):
            calls["chat"] += 1
            if body["model"] == "cheap/model":
                return {"text": json.dumps({"picks": [{"id": "origVIDEO01", "maker": False}, {"id": "never-listed", "maker": True}]}), "cost": 0.001}
            raise AssertionError("no model is asked where the words are")

        def short(video_id, cache):
            if not short_ok:
                raise clips.ClipError("The source Short could not be downloaded.")
            return Path(cache) / f"short_{video_id}.mp4"

        def section(video_id, start, end, dest, sound_only):
            calls["sections"].append((video_id, round(start, 2), round(end, 2), sound_only))
            return dest

        def levels(path, start=0.0, seconds=None):
            if "clipcheck" not in Path(path).name:
                return self.CURVE
            ref = self.CURVE[int(10.2 / clips.STEP):int(14.1 / clips.STEP)]
            if not found:
                return [-30.0 - (i * 13 % 7) for i in range(21000)]
            return [-30.0] * 9950 + ([x + 6 for x in ref] if same else [-25.0 - (i * 37 % 11) for i in range(len(ref))]) + [-30.0] * 250

        return clips.Tools(search=search, chat=chat, short=short, section=section, levels=levels, channel=lambda vid: "Looked Up Channel"), calls

    def resolve(self, **kw):
        tools, calls = self.tools(**kw)
        log = []
        got = clips.resolve([self.CLIP], self.STORY, Path("cache"), self.MODELS, tools, log.append, burned_captions=True)
        return got["clips"][0], got["cost"], calls, log

    def test_a_verified_original_is_used_cut_to_the_exact_stretch_with_the_outlets_credit(self):
        rec, cost, calls, log = self.resolve()
        self.assertEqual((rec["from"], rec["credit"], rec["captions"]), ("original", "SOURCE: CNBC Television", True))
        self.assertRegex(rec["found_url"], r"^https://www\.youtube\.com/watch\?v=origVIDEO01&t=19[89]s$")
        self.assertEqual(calls["sections"][0], ("origVIDEO01", 0.0, 420.0, True), "the candidate's whole sound first, to check it")
        vid, start, end, sound_only = calls["sections"][1]
        self.assertEqual((vid, sound_only), ("origVIDEO01", False), "the picture only once it has verified")
        self.assertAlmostEqual(start, 199.0, delta=0.05, msg="cut from where the sound lined up, not from where the model said")
        self.assertAlmostEqual(end - start, rec["seconds"], delta=0.02)
        self.assertAlmostEqual(cost, 0.001)
        self.assertEqual(clips.manual_count([rec]), 0)
        self.assertTrue(any("found and verified" in l for l in log))

    def test_a_search_result_without_its_channel_has_it_looked_up_for_the_credit(self):
        rec, _cost, _calls, _log = self.resolve(results=[{"id": "origVIDEO01", "title": "CEO interview, full", "channel": "", "seconds": 420, "views": 9}])
        self.assertEqual((rec["from"], rec["credit"]), ("original", "SOURCE: Looked Up Channel"))

    def test_a_candidate_whose_sound_does_not_line_up_is_not_trusted(self):
        rec, _cost, calls, log = self.resolve(same=False)
        self.assertEqual((rec["from"], rec["credit"], rec["found_url"], rec["captions"]), ("source_short", None, None, False))
        self.assertEqual((rec["file"], rec["seconds"]), (str(Path("cache") / "short_srcSHORT001.mp4"), round(rec["end"] - rec["start"], 2)))
        self.assertEqual(rec["at"], rec["start"])
        self.assertTrue(abs(rec["start"] - 10.2) <= clips.SNAP_REACH and abs(rec["end"] - 14.1) <= clips.SNAP_REACH)
        self.assertEqual([s[3] for s in calls["sections"]], [True], "no picture is downloaded for a candidate that did not verify")
        self.assertTrue(any("is not the original" in l for l in log) and any("Find the original and edit it in by hand" in l for l in log))
        self.assertEqual(clips.manual_count([rec]), 1)

    def test_not_found_at_all_falls_back_to_the_source_short(self):
        for kw in ({"found": False}, {"results": []}):
            rec, _cost, calls, _log = self.resolve(**kw)
            self.assertEqual((rec["from"], rec["credit"]), ("source_short", None))
            self.assertFalse(any(not sound_only for _v, _a, _b, sound_only in calls["sections"]))

    def test_several_clips_of_one_speaker_are_searched_for_once(self):
        for same, origins, searches in ((True, ["original", "original"], 2), (False, ["source_short", "source_short"], 2)):
            tools, calls = self.tools(same=same)
            asked = []
            search = tools.search
            tools.search = lambda q, n=8: (asked.append(q), search(q, n))[1]
            two = [self.CLIP, dict(self.CLIP, n=2)]
            got = clips.resolve(two, self.STORY, Path("cache"), self.MODELS, tools, lambda _t: None)
            self.assertEqual(([r["from"] for r in got["clips"]], len(asked), calls["chat"]), (origins, searches, 1))
            self.assertEqual(len([c for c in calls["sections"] if c[3]]), 1, "the candidate's sound is fetched once")

    def test_the_creators_own_uploads_and_overlong_videos_are_never_candidates(self):
        rec, _c, calls, log = self.resolve(results=[{"id": "other000001", "title": "x", "channel": "some creator", "seconds": 300, "views": 1},
                                                    {"id": "long0000001", "title": "a three hour stream", "channel": "CNBC", "seconds": 9000, "views": 1}])
        self.assertEqual((rec["from"], calls["chat"]), ("source_short", 0))

    def test_nothing_fetchable_is_narrated_as_the_last_resort(self):
        rec, _cost, _calls, log = self.resolve(short_ok=False)
        self.assertEqual((rec["from"], rec["file"]), ("narrated", None))
        self.assertEqual(clips.manual_count([rec]), 1)
        self.assertEqual(clips.narrated_line(rec), "As the studio's CEO put it, we are about eighteen months behind the original date.")

    def test_the_credit_rule_per_origin(self):
        self.assertEqual(clips.credit_for("original", "BBC News", False), "SOURCE: BBC News")
        self.assertEqual(clips.credit_for("original", "BBC News", False, "@BBCNews"), "SOURCE: @BBCNews")   # an outlet's own broadcast is its recording
        self.assertIsNone(clips.credit_for("original", "Rockstar Games", True))                      # a publisher's own trailer
        self.assertIsNone(clips.credit_for("source_short", "Some Creator", False))                   # his instruction: no credit added
        self.assertIsNone(clips.credit_for("narrated", "", False))

    def test_the_sound_check_itself(self):
        ref = self.CURVE[100:300]
        self.assertEqual(clips.align(ref, [-33.0] * 40 + [x - 9 for x in ref] + [-33.0] * 60), (1.0, 40))
        self.assertLess(clips.align(ref, [-25.0 - (i * 37 % 11) for i in range(400)])[0], clips.MIN_ALIGN)
        self.assertEqual(clips.align(ref[:10], ref), (0.0, 0))


class ThroughTheEngine(EngineCase):
    """The Script and Voice workers with fakes for the model, the research and the clip finder."""

    def start(self, runner, researcher=None, clip_finder=None, tries=None):
        swap = {"script": make_script(runner, researcher, clip_finder), "voice": real_voice}
        stages = [replace(s, work=swap[s.key]) if s.key in swap else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        self.fake = FakeVoice()
        e = self.engine(stages=stages, approve_scripts=True, voice_service=self.fake, tries=tries)
        quiet(e)
        return e

    def job(self, e, b):
        jid = e.create_job(title="Real Short", channel="Some Creator", multiple=3.0, stage=2, status="queued", video_id="abc123XYZ_-", published="2026-11-30T00:00:00+00:00")
        with e.cond:
            e.store.update_job(jid, breakdown=b)
        return jid

    @staticmethod
    def lines(e, jid):
        return [h["text"] for h in e.job_detail(jid)["history"]]

    def at_gate(self, e, jid):
        wait_until(lambda: jobs_by(e)[jid]["status"] == "waiting" and jobs_by(e)[jid]["stage"] == 2, msg="job waiting at the script gate")

    def expanding(self, b):
        src = rewrite.source_beats(b)
        script = "\n\n".join([reword(src[0]), "The studio said on 12 November that the patch adds 40 new missions."] + [reword(t) for t in src[1:]])
        blocks = [{"kind": "beat", "from": [1]}, {"kind": "added", "facts": [1]}] + [{"kind": "beat", "from": [i]} for i in range(2, len(src) + 1)]
        return {"script": script, "problems": [], "match": 75, "cost": 0.03, "tokens_in": 1, "tokens_out": 1, "mode": "expand", "seconds": 44.0, "blocks": blocks, "used": [1], "short": "x"}

    def test_a_short_source_is_researched_once_and_the_panel_lists_each_added_fact_with_its_source(self):
        b = source([14, 30, 30, 30])
        asked, given = [], []

        def researcher(title, published, said, model):
            asked.append((title, published, model))
            return {"facts": FACTS, "dropped": [{"text": "x", "why": "y"}], "pages": 8, "cost": 0.009}

        def runner(bd, model, previous, feedback):
            given.append(bd.get("research"))
            return self.expanding(bd)

        e = self.start(runner, researcher)
        jid = self.job(e, b)
        e.set_running(True)
        self.at_gate(e, jid)
        self.assertEqual(asked, [("Real Short", "2026-11-30T00:00:00+00:00", "anthropic/claude-haiku-5.5")])
        self.assertEqual(given, [FACTS])
        d = e.job_detail(jid)
        self.assertEqual(d["research"]["facts"], [dict(FACTS[0], source_date=None)], "the facts the script uses, each with the page the search returned and its date when known")
        self.assertEqual((d["research"]["cost"], d["cost"]), (0.009, 0.039))
        self.assertGreater(d["research"]["added_seconds"], 0)
        self.assertEqual((d["script"]["mode"], d["script"]["seconds"], d["script"]["match"]), ("expand", 44.0, rewrite.gauge(b, d["script"]["text"], d["script"]["blocks"])))
        said = " ".join(self.lines(e, jid))
        self.assertIn("so real context is researched to add to it", said)
        self.assertIn("Research by anthropic/claude-haiku-5.5: 2 usable facts from 8 pages, $0.0090 (1 dropped", said)
        self.assertIn("Note: this Short will run about 44 s, under the 70 s floor, because every usable researched fact is in and nothing was padded.", said)
        self.assertIn("under the 70 s floor", jobs_by(e)[jid]["under_floor"])
        e.job_action(jid, "rewrite")
        self.at_gate(e, jid)
        self.assertEqual((len(asked), given[1]), (1, FACTS), "a rewrite reuses the research: it is paid for once")

    def test_research_that_cannot_be_reached_is_retried_then_written_without_and_a_missing_key_needs_the_user(self):
        b = source([14, 30, 30, 30])
        calls = []

        def down(title, published, said, model):
            calls.append(1)
            e = ModelError("Could not reach OpenRouter.")
            e.cost = 0.0
            raise e

        e = self.start(lambda bd, m, p, f: self.expanding(bd) | {"used": [], "script": "\n\n".join(reword(t) for t in rewrite.source_beats(bd)),
                                                                   "blocks": [], "seconds": 30.0}, down, tries=2)
        e.retry_waits = (0.01,)
        jid = self.job(e, b)
        e.set_running(True)
        wait_until(lambda: (jobs_by(e)[jid]["tries"], jobs_by(e)[jid]["status"]) == (1, "queued") or jobs_by(e)[jid]["status"] == "waiting", msg="first try failed and is retried")
        self.at_gate(e, jid)
        said = " ".join(self.lines(e, jid))
        self.assertEqual(len(calls), 2)
        self.assertIn("Script failed (try 1 of 2): The research for added context did not work. Could not reach OpenRouter.", said)
        self.assertIn("so the script is written without it", said)
        self.assertIn("no usable research was found to add to it", jobs_by(e)[jid]["under_floor"])

        def no_key(title, published, said, model):
            raise ModelError("No OpenRouter key found. Set OPENROUTER_API_KEY in Windows, then press Retry.", retry=False)

        e2 = self.start(lambda bd, m, p, f: self.expanding(bd), no_key)
        j2 = self.job(e2, b)
        e2.set_running(True)
        wait_until(lambda: jobs_by(e2)[j2]["status"] == "stuck", msg="stuck at once")
        self.assertEqual(jobs_by(e2)[j2]["tries"], 1, "what only the user can cure is not tried again")

    def clip_job(self, tmp: Path, origin: str = "source_short"):
        b = source([30, 40, 40, 40, 40, 40], clip_at=1, clip_seconds=4)
        media = tone(tmp / "short_abc.mp4", 8.0, 500, video=True)
        seen = {}

        def finder(found, story, cache, models, log=None, burned_captions=False):
            seen.update(story=story, models=models, burned=burned_captions, n=len(found))
            rec = dict(found[0], **{"from": origin}, file=str(media) if origin != "narrated" else None, at=2.0 if origin != "narrated" else None,
                       seconds=4.0 if origin != "narrated" else 0.0, found_url=None, credit=None, captions=origin != "source_short")
            return {"clips": [rec], "cost": 0.02}

        def runner(bd, model, previous, feedback):
            seen["clips_given"] = len(bd.get("clips") or [])
            p = rewrite.plan(bd)
            items, n = [], 0
            for part in p["parts"]:
                n += part["kind"] == "beat"
                items.append({"kind": "clip", "n": part["n"]} if part["kind"] == "clip" else beat(n, reword(part["text"])))
            return {"script": rewrite.script_text(items, p["clips"]), "problems": rewrite.check(items, p, [])["problems"], "match": 75, "cost": 0.03, "tokens_in": 1, "tokens_out": 1,
                    "mode": "keep", "seconds": 80.0, "blocks": [{k: v for k, v in i.items() if k != "text"} for i in items], "used": [], "short": ""}

        return b, finder, runner, seen

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_a_clip_is_never_voiced_or_bought_and_the_card_says_to_find_it(self):
        tmp = Path(tempfile.mkdtemp(prefix="quality-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        b, finder, runner, seen = self.clip_job(tmp)
        e = self.start(runner, None, finder)
        jid = self.job(e, b)
        e.set_running(True)
        self.at_gate(e, jid)
        self.assertEqual((seen["n"], seen["burned"], seen["story"]["channel"], seen["models"]["watch"]), (1, True, "Some Creator", "google/gemini-3.1-flash-lite"))
        self.assertEqual(jobs_by(e)[jid]["manual"], {"clips": 1})
        d = e.job_detail(jid)
        self.assertIn("[clip 1] the studio's CEO: “We are about eighteen months behind the original date.”", d["script"]["text"])
        self.assertEqual([(c["from"], c["who"], c["in_video"]) for c in d["clips"]], [("source_short", "the studio's CEO", False)])
        e.job_action(jid, "approve")
        wait_until(lambda: jobs_by(e)[jid]["stage"] > 3, msg="voiced")
        chunks = e.job_detail(jid)["chunks"]
        self.assertEqual([c["clip"] for c in chunks], [None, None, 1, None, None, None, None])
        self.assertEqual(len(self.fake.made), 6)
        self.assertFalse(any("eighteen months" in t for t in self.fake.quoted + self.fake.made), "a clip's words are never sent to the voice, not even for a price")
        self.assertEqual((chunks[2]["status"], chunks[2]["seconds"], chunks[2]["audio"]), ("ready", 4.0, True))
        self.assertTrue((Path(self.dir) / "audio" / f"job{jid}" / "clip01.wav").is_file())
        self.assertIn("Voiced 6 chunks, 1.2 credits this run; 1 played clip keeps its own sound", " ".join(self.lines(e, jid)))
        with self.assertRaises(Exception) as refused:
            e.job_action(jid, "regen_chunk", 2)
        self.assertIn("played clip with its own sound", str(refused.exception))
        # the shot plan: whatever sets the shots, the ones over the clip show the clip
        with e.cond:
            j = e.store.job(jid)
            spans = [{"index": i, "start": 10.0 * i, "end": 10.0 * i + 9.75} for i in range(7)]
            e.store.update_job(jid, master={"lufs": -14.0, "peak": -1.0, "seconds": 69.75, "file": "x", "chunks": spans, "takes": [1] * 7})
            j = e.store.job(jid)
            marked = e._with_clips(j, shots.grid(spans, [c["text"] for c in chunks], 69.75))
        self.assertTrue(all(s.get("clip") is True and s["clip_from"] == "source_short" for s in marked if s["chunk"] == 2))
        self.assertFalse(any(s.get("clip") for s in marked if s["chunk"] != 2))
        with e.cond:
            view = e._clips_view(e.store.job(jid), chunks)
        self.assertEqual((view[0]["start"], view[0]["end"], view[0]["in_video"]), (20.0, 29.75, True), "once the track exists, where it plays in the finished video")

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_a_verified_original_needs_nothing_by_hand_and_a_lost_clip_is_narrated(self):
        tmp = Path(tempfile.mkdtemp(prefix="quality-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        b, finder, runner, _seen = self.clip_job(tmp, "original")
        e = self.start(runner, None, finder)
        jid = self.job(e, b)
        e.set_running(True)
        self.at_gate(e, jid)
        self.assertIsNone(jobs_by(e)[jid]["manual"])
        b2, finder2, runner2, seen2 = self.clip_job(tmp, "narrated")
        e2 = self.start(runner2, None, finder2)
        j2 = self.job(e2, b2)
        e2.set_running(True)
        self.at_gate(e2, j2)
        self.assertEqual(seen2["clips_given"], 0, "the writer gets a lost clip as the narrator's own line")
        self.assertNotIn("[clip", e2.job_detail(j2)["script"]["text"])
        self.assertEqual(jobs_by(e2)[j2]["manual"], {"clips": 1})
        self.assertIn("could not be fetched at all, so its words are narrated with who said them", " ".join(self.lines(e2, j2)))

    def test_a_clip_whose_file_has_gone_needs_the_user(self):
        b, _finder, runner, _seen = self.clip_job(Path(self.dir))
        gone = lambda found, story, cache, models, log=None, burned_captions=False: {"cost": 0.0, "clips": [dict(found[0], **{"from": "source_short"}, file=str(Path(self.dir) / "nope.mp4"), at=1.0, seconds=4.0, found_url=None, credit=None, captions=True)]}  # noqa: E731
        e = self.start(runner, None, gone)
        jid = self.job(e, b)
        e.set_running(True)
        self.at_gate(e, jid)
        e.job_action(jid, "approve")
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", msg="stuck at Voice")
        self.assertEqual(jobs_by(e)[jid]["tries"], 1)
        self.assertIn("is no longer on this PC", jobs_by(e)[jid]["note"])

    def test_without_a_clip_finder_every_line_is_the_narrators(self):
        b = source([30, 40, 40, 40, 40, 40], clip_at=1)
        got = {}

        def runner(bd, model, previous, feedback):
            got["clips"] = len(bd.get("clips") or [])
            got["beats"] = len(rewrite.source_beats(bd))
            return {"script": "One.\n\nTwo.", "problems": [], "match": 70, "cost": 0.0, "tokens_in": 1, "tokens_out": 1}

        e = self.start(runner)
        jid = self.job(e, b)
        e.set_running(True)
        self.at_gate(e, jid)
        self.assertEqual(got["clips"], 0)
        self.assertIsNone(jobs_by(e)[jid]["manual"])


class SourceLength(EngineCase):
    def test_scan_and_topic_candidates_carry_the_sources_length(self):
        now = "2026-12-02T00:00:00+00:00"
        feed = [Short(f"vid{i:08d}", f"Short {i}", 100, now) for i in range(6)] + [Short("hit00000001", "A hit", 900, now)]
        e = self.engine(scanner=lambda ch: ChannelCheck(ch["channel_id"], None, feed, {"hit00000001": 21.0}), start=False)
        e.now_fn = lambda: __import__("datetime").datetime(2026, 12, 2, 1, tzinfo=__import__("datetime").timezone.utc)
        e.add_channel("@someone", "script")
        e.start()
        e.scan_now()
        job = wait_until(lambda: next((j for j in e.state()["jobs"] if j["title"] == "A hit"), None), msg="the candidate")
        self.assertEqual((job["source_seconds"], job["manual"], job["under_floor"], job["tries"]), (21.0, None, None, 0))
        with e.cond:
            added = e._apply_research_locked(topics.Result("a topic", offers=[topics.Row("topic000001", "From a topic", channel="C", views=9000, seconds=143.0, published=now, multiple=3.0)]))
        self.assertEqual(added, 1)
        self.assertEqual(next(j for j in e.state()["jobs"] if j["title"] == "From a topic")["source_seconds"], 143.0)

    def test_lengths_are_read_once_per_short(self):
        real, asked = scan._get, []
        self.addCleanup(setattr, scan, "_get", real)
        scan._LENGTHS.clear()

        def page(url):
            asked.append(url)
            if "bad" in url:
                raise scan.ScanError("Could not reach YouTube.")
            return b'..."lengthSeconds":"75"...'

        scan._get = page
        self.assertEqual(scan.lengths(["aaa", "bad", "aaa"]), {"aaa": 75.0})
        self.assertEqual(scan.lengths(["aaa"]), {"aaa": 75.0})
        self.assertEqual(len([u for u in asked if "aaa" in u]), 1)


class NamesAndNumbersAreNotWording(unittest.TestCase):
    """A list of titles and dates cannot be reworded: the gauge must not count them against a draft."""

    SOURCE = "First up on December 1st is Hela: Of Mice & Magic, a cozy co-op adventure where you play a small mouse. Then Rayman Legends Retold lands with 70 missions."

    def test_names_and_figures_are_found(self):
        got = rewrite.fixed_words(self.SOURCE)
        self.assertTrue({"december", "1st", "hela", "mice", "magic", "rayman", "legends", "retold", "70"} <= got)
        self.assertFalse({"first", "then", "cozy", "adventure", "mouse", "missions"} & got, "a capital that opens a sentence is not a name")

    def test_a_reworded_list_is_not_called_a_copy(self):
        draft = "December 1st kicks off with Hela: Of Mice & Magic, where you're a brave little rodent on a snug co-op trip. After that, Rayman Legends Retold arrives packing 70 missions."
        self.assertGreater(rewrite.match_percent(self.SOURCE, draft), 55, "counted whole, the names alone make it look copied")
        self.assertLess(rewrite.wording_match([(self.SOURCE, draft)]), 45)

    def test_a_real_copy_is_still_caught(self):
        self.assertGreater(rewrite.wording_match([(self.SOURCE, self.SOURCE)]), 95)


class ResearchLooksTwice(unittest.TestCase):
    def test_nothing_usable_is_asked_for_once_more_and_both_are_paid_for(self):
        from engine import research
        from unittest import mock
        empty = {"facts": [], "dropped": [{"text": "x", "why": "y"}], "pages": 8, "cost": 0.01, "tokens_in": 5, "tokens_out": 5}
        full = {"facts": [{"text": "a"}], "dropped": [], "pages": 8, "cost": 0.01, "tokens_in": 5, "tokens_out": 5}
        with mock.patch.object(research, "search", side_effect=[dict(empty), dict(full)]) as s:
            got = research.run("t", "", "said", "m")
        self.assertEqual((s.call_count, len(got["facts"]), got["cost"], len(got["dropped"])), (2, 1, 0.02, 1))
        with mock.patch.object(research, "search", side_effect=[dict(full)]) as s:
            research.run("t", "", "said", "m")
        self.assertEqual(s.call_count, 1, "a search that found something is not repeated")
