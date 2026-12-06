"""Blocks: a passage of a Short that explains one thing gets footage of that thing, then of its kind, then anything."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from engine import match, shots, things


def shot(n: int, topic: str = "", group: str = "", subject: str = "Path of Exile 2", kind: str = "game") -> dict:
    return {"start": n * 2.0, "end": n * 2.0 + 2.0, "words": f"words {n}", "what": "x", "subject": subject, "subject_kind": kind, "topic": topic, "group": group}


class TheGameFile(unittest.TestCase):
    def folder(self) -> Path:
        d = Path(tempfile.mkdtemp())
        (d / "POE 2").mkdir()
        (d / "POE 2" / "things.json").write_text(json.dumps({"version": 1, "game": "Path of Exile 2", "things": [
            {"name": "Passive Skill Tree", "group": "Menu", "also": ["passive tree", "skill tree"], "what": "a web of round nodes joined by lines", "shots": ["things/tree.jpg"]},
            {"name": "", "group": "menu"}, "junk", {"name": "No group"}]}), encoding="utf-8")
        (d / "Broken").mkdir()
        (d / "Broken" / "things.json").write_text("{", encoding="utf-8")
        return d

    def test_a_games_things_are_found_by_any_of_its_names_and_bad_entries_are_dropped(self):
        d = self.folder()
        for name in ("Path of Exile 2", "POE 2", "Path of Exile II"):
            got = things.of(d, name)
            self.assertEqual([(t["name"], t["group"]) for t in got], [("Passive Skill Tree", "menu")], name)
        self.assertEqual(things.of(d, "Diablo IV"), [])
        self.assertEqual(things.of(None, "Path of Exile 2"), [])
        got = things.of(d, "Path of Exile 2")
        self.assertEqual(things.find(got, "the Skill-Tree".replace("the ", ""))["name"], "Passive Skill Tree")
        self.assertIsNone(things.find(got, "Atlas"))

    def test_where_a_thing_is_seen_is_read_and_a_missing_recording_is_said_not_fatal(self):
        d = Path(tempfile.mkdtemp())
        (d / "G").mkdir()
        (d / "G" / "things.json").write_text(json.dumps({"game": "G", "things": [{"name": "Map", "group": "menu", "seen": [
            {"file": str(d / "gone.mp4"), "start": 10, "end": 400}, {"video": "abcDEF12345", "start": 5, "end": 6}, {"file": "", "start": 1, "end": 9}, {"start": 1, "end": 9}, "x"]}]}), encoding="utf-8")
        thing = things.of(d, "G")[0]
        self.assertEqual(thing["seen"], [{"file": str(d / "gone.mp4"), "start": 10.0, "end": 10.0 + things.LONGEST_SEEN}], "too short, unnamed and malformed stretches are dropped; a long one is capped")
        said = []
        self.assertEqual(things.sources(thing, d, said.append), [])
        self.assertIn("is not there (gone.mp4)", said[0])


class Blocks(unittest.TestCase):
    def test_a_topic_held_for_two_shots_is_a_block_and_a_passing_one_is_not(self):
        plan = [shot(0), shot(1, "Trade Menu", "menu"), shot(2, "trade menu", "screen"), shot(3, "Trade Menu", "menu"), shot(4, "Shadow Step", "skill"), shot(5)]
        got = shots.set_blocks(plan)
        self.assertEqual(got, [{"topic": "Trade Menu", "group": "menu", "looks": "", "subject": "Path of Exile 2", "shots": [1, 2, 3]}])
        self.assertEqual([s["topic"] for s in plan], ["", "Trade Menu", "Trade Menu", "Trade Menu", "", ""], "one spelling through the run; a single shot is a mention")
        self.assertEqual(plan[4]["group"], "")

    def test_a_thing_on_file_names_the_block_and_a_block_never_spans_two_subjects_or_a_non_game(self):
        known = [{"name": "Passive Skill Tree", "group": "menu", "also": ["passive tree"], "what": "a web of nodes"}]
        plan = [shot(0, "passive tree", "screen"), shot(1, "Passive tree", "ui"), shot(2, "Console UI", "menu", "PlayStation 5", "hardware"),
                shot(3, "Console UI", "menu", "PlayStation 5", "hardware"), shot(4, "passive tree", "menu", "Diablo IV"), shot(5, "passive tree", "menu")]
        got = shots.set_blocks(plan, known)
        self.assertEqual(got, [{"topic": "Passive Skill Tree", "group": "menu", "looks": "a web of nodes", "subject": "Path of Exile 2", "shots": [0, 1]}])
        self.assertEqual(shots.blocks(plan), got)

    def test_the_planners_reply_keeps_topic_and_group_and_drops_a_vague_topic(self):
        reply = json.dumps({"game": "Path of Exile 2", "shots": [
            {"n": 1, "subject": "Path of Exile 2", "type": "game", "what": "the passive tree", "kind": "menu", "topic": "Passive Skill Tree", "group": "Menu"},
            {"n": 2, "subject": "Path of Exile 2", "type": "game", "what": "a fight", "kind": "gameplay", "topic": "the game"}]})
        got = shots.parse(reply, 2)["shots"]
        self.assertEqual([(s["topic"], s["group"]) for s in got], [("Passive Skill Tree", "menu"), ("", "")])


class TheMatcherIsTold(unittest.TestCase):
    def test_a_block_shot_carries_its_topic_and_a_source_found_for_it_is_marked(self):
        seen = []

        def ask(body):
            seen.append(json.loads(body["messages"][1]["content"]))
            return {"text": json.dumps({"shots": [{"n": 1, "picks": [{"id": 1, "fit": 3}]}, {"n": 2, "picks": [{"id": 2, "fit": 1}]}]}), "cost": 0.0}

        plan = [dict(shot(0, "Passive Skill Tree", "menu"), looks="a web of nodes"), shot(1)]
        offered = [{"id": 1, "source": 1, "what": "a web of nodes", "mood": "calm", "shots": [1, 2], "about": "Passive Skill Tree"}, {"id": 2, "source": 2, "what": "a fight", "mood": "tense", "shots": [1, 2]}]
        got = match.choose("Path of Exile 2", plan, offered, "m", ask)
        self.assertEqual(got["picks"][0][0], {"id": 1, "fit": 3})
        self.assertEqual(seen[0]["shots"][0] | {}, {"n": 1, "seconds": 2.0, "words": "words 0", "idea": "x", "topic": "Passive Skill Tree", "group": "menu", "looks": "a web of nodes"})
        self.assertNotIn("topic", seen[0]["shots"][1])
        self.assertIn('never put a fight or a landscape ahead', match.MATCH_PROMPT)


class VideoStretches(unittest.TestCase):
    def test_a_stretch_of_a_video_is_cut_to_a_clip_once_and_dark_menus_stay_open(self):
        from unittest import mock
        from engine import footage, own
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            thing = {"name": "Tree", "dir": d, "seen": [{"video": "abc", "start": 5.0, "end": 9.0}]}
            cut = []

            def fake_cut(st, out):
                cut.append(st)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"x")
            with mock.patch.object(things, "_whole", return_value=d / "abc.whole.mp4") as whole, mock.patch.object(own, "_cut", fake_cut), \
                    mock.patch.object(footage, "seconds_of", return_value=4.0), mock.patch.object(footage, "scene_cuts", return_value=[]), \
                    mock.patch.object(footage, "black_bars", return_value=None), mock.patch.object(footage, "dark_spans", return_value=[(0.0, 4.0)]):
                a = things.sources(thing, d, print)
                b = things.sources(thing, d, print)
            self.assertEqual(whole.call_count, 1, "the second time the clip is already there")
            self.assertEqual(cut, [{"file": str(d / "abc.whole.mp4"), "start": 5.0, "end": 9.0}])
            self.assertEqual(a[0]["dark"], [])
            self.assertEqual((a[0]["topic"], a[0]["url"], a[0]["file"]), ("Tree", "https://www.youtube.com/watch?v=abc", b[0]["file"]))


class Held(unittest.TestCase):
    def test_a_blocks_shots_are_joined_to_about_five_seconds_and_the_rest_are_left(self):
        def shot(a, b, topic=""):
            return {"start": a, "end": b, "words": f"w{a:g}", "topic": topic, "subject": "G", "chunk": 0}
        plan = [shot(0, 2), shot(2, 4, "Tree"), shot(4, 6, "Tree"), shot(6, 8, "Tree"), shot(8, 10, "Tree"), shot(10, 12, "Tree"), shot(12, 14), shot(14, 16, "Map"), shot(16, 18, "Map")]
        got = shots.hold(plan)
        self.assertEqual([(s["start"], s["end"], s["topic"]) for s in got], [(0, 2, ""), (2, 6, "Tree"), (6, 12, "Tree"), (12, 14, ""), (14, 18, "Map")])
        self.assertEqual(got[1]["words"], "w2 w4")
        self.assertEqual(shots.blocks(got)[0]["shots"], [1, 2])


class ThingsOfTheGame(unittest.TestCase):
    THINGS = [{"name": "Shadow", "group": "character", "also": [], "what": "", "seen": []},
              {"name": "Death Recap", "group": "menu", "also": ["death summary"], "what": "a window", "seen": [{"video": "abc", "start": 1.0, "end": 9.0}]}]

    def test_a_class_named_as_a_game_goes_back_to_the_game(self):
        rows = [{"subject": "Shadow", "type": "game", "topic": ""}, {"subject": "Total War", "type": "game", "topic": ""}, {"subject": "Path of Exile 2", "type": "game"}]
        shots.own_things(rows, self.THINGS, "Path of Exile 2")
        self.assertEqual([(r["subject"], r.get("topic")) for r in rows], [("Path of Exile 2", "Shadow"), ("Total War", ""), ("Path of Exile 2", None)])

    def test_one_shot_that_names_a_thing_with_footage_is_a_block(self):
        def shot(words, subject="Path of Exile 2"):
            return {"start": 0, "end": 2, "words": words, "topic": "", "group": "", "subject": subject, "subject_kind": "game"}
        plan = [shot("live reveal, which let GGG show"), shot("the new Death Summary screen."), shot("the Shadow is new"), shot("a death summary screen", "Diablo IV")]
        shots.mentions(plan, self.THINGS, "Path of Exile 2")
        found = shots.set_blocks(plan, self.THINGS)
        self.assertEqual([s["topic"] for s in plan], ["", "Death Recap", "", ""])
        self.assertEqual([(b["topic"], b["shots"]) for b in found], [("Death Recap", [1])])


class BlocksKeepTheirFootage(unittest.TestCase):
    def test_a_blocks_shots_all_sit_on_its_footage_even_when_it_must_repeat(self):
        from engine import footage
        trailer = {"file": "t.mp4", "label": "Trailer", "credit": None, "seconds": 120.0, "cuts": [], "trailer": False}
        recap = {"file": "r.mp4", "label": "On file", "credit": None, "seconds": 12.0, "cuts": [], "trailer": False, "topic": "Death Recap"}
        plan = [{"start": 5.0 * i, "end": 5.0 * i + 5.0, "topic": "Death Recap" if 1 <= i <= 5 else ""} for i in range(7)]
        got = footage.fill(plan, [trailer, recap])
        self.assertEqual([s["file"] for s in got], ["t.mp4"] + ["r.mp4"] * 5 + ["t.mp4"])


class Brief(unittest.TestCase):
    def test_links_and_notes_are_checked(self):
        from engine import links
        self.assertEqual(links.video_id("https://youtu.be/dQw4w9WgXcQ?t=4"), "dQw4w9WgXcQ")
        self.assertEqual(links.video_id("https://www.youtube.com/watch?app=desktop&v=dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertIsNone(links.video_id("https://example.com/watch?v=1"))
        got = links.read({"notes": "  show the  menu ", "links": [{"url": "https://www.youtube.com/shorts/dQw4w9WgXcQ", "note": "the mod", "start": 10, "end": 500}]})
        self.assertEqual(got, {"notes": "show the menu", "links": [{"video": "dQw4w9WgXcQ", "note": "the mod", "start": 10.0, "end": 10.0 + links.LONGEST_STRETCH}]})
        for bad in ({"links": [{"url": "nope"}]}, {"links": [{"url": "dQw4w9WgXcQ", "start": 5, "end": 6}]}, {"notes": 3}):
            with self.assertRaises(ValueError):
                links.read(bad)
        self.assertEqual(links.stored("junk"), links.blank())
