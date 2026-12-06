"""Several games in one Short, and Shorts about no game: the subject of each shot, footage found per subject within
the download limits, borrowed footage when a subject has none, and placing that never crosses subjects.

Every model call, search and download is a fake. The worker tests build their own clips and need ffmpeg.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from engine import footage, match, procs, shots
from engine.openrouter import ModelError
from engine.stages import footage_worker, real_assemble, real_master, shots_worker

from .helpers import EngineCase, Gauge, instrumented_stages, jobs_by, quiet, wait_until
from .test_final import clip, fake_planner
from .test_master import HAVE_FFMPEG, seed_voiced_job
from .test_match import TRAILER, broke_no_rule, reply, scene_rows


def cells(chunks: list[int]) -> list[dict]:
    """Two-second shots, one per entry, each in the chunk (beat of the script) given."""
    return [{"start": 2.0 * i, "end": 2.0 * i + 2.0, "chunk": c, "words": f"words {i + 1}"} for i, c in enumerate(chunks)]


def rows(*subjects, kind="game", search="") -> list[dict]:
    """What a planner wrote per shot. An entry is a name, or (name, type) or (name, type, search phrase)."""
    out = []
    for s in subjects:
        name, typ, phrase = (s, kind, search) if isinstance(s, str) or s is None else (*s, "")[:3]
        out.append({"what": "A picture", "kind": "gameplay", "subject": name, "type": typ, "search": phrase})
    return out


def settled(planned: list[dict], chunks: list[int], main: str = ""):
    about, main = shots.settle(planned, cells(chunks), main)
    return [a["subject"] for a in about], main


def source(name: str, seconds: float = 60.0, credit=None, **more) -> dict:
    return dict({"file": f"{name}.mp4", "label": f"{name} Trailer · Publisher", "credit": credit, "seconds": seconds, "cuts": [], "trailer": True, "crop": None}, **more)


class TheSubjectOfEachShot(unittest.TestCase):
    def test_the_plan_keeps_what_the_model_said_about_each_shot(self):
        text = json.dumps({"game": "Halo 7", "shots": [
            {"n": 1, "subject": " Metroid  Prime 4: Beyond ", "type": "Game", "search": "", "what": "Samus on a bike", "kind": "trailer"},
            {"n": 2, "subject": "PlayStation 5 Pro", "type": "hardware", "search": "PlayStation 5 Pro console", "what": "The console on a desk", "kind": "odd"}]})
        got = shots.parse(text, 2)
        self.assertEqual(got["shots"][0], {"what": "Samus on a bike", "kind": "trailer", "subject": "Metroid Prime 4: Beyond", "type": "game", "search": "", "topic": "", "group": ""})
        self.assertEqual((got["shots"][1]["subject"], got["shots"][1]["type"], got["shots"][1]["search"], got["shots"][1]["kind"]),
                         ("PlayStation 5 Pro", "hardware", "PlayStation 5 Pro console", "gameplay"))
        nameless = json.dumps({"shots": [{"n": 1, "what": "A city", "subject": "it"}]})
        with self.assertRaises(ModelError) as cm:
            shots.parse(nameless, 1)
        self.assertEqual(str(cm.exception), "The model's shot plan did not say what the video is about.")
        self.assertEqual(shots.parse(json.dumps({"shots": [{"n": 1, "what": "A city", "subject": "Fable"}]}), 1)["game"], "", "a subject on a shot is enough")

    def test_names_that_mean_one_subject(self):
        same = [("Metroid Prime 4", "Metroid Prime 4: Beyond"), ("GTA 6", "Grand Theft Auto VI"), ("Pokémon Legends Z-A", "pokemon legends: z-a"),
                ("Black Ops 7", "Call of Duty: Black Ops 7"), ("Hollow Knight Silksong", "Hollow Knight: Silk Song"), ("Final Fantasy VII Rebirth", "Final Fantasy 7 Rebirth"),
                ("Resident Evil Requiem", "Resident Evil Requiem!"), ("Marathon", "Marathon: Symbiosis"), ("Assasin's Creed Shadows", "Assassin's Creed Shadows")]
        for a, b in same:
            self.assertTrue(shots.same_subject(a, b) and shots.same_subject(b, a), f"{a} / {b}")
        different = [("Destiny", "Destiny 2"), ("Borderlands 3", "Borderlands 4"), ("Fable", "Forza Horizon 6"), ("PS5", "PlayStation 5"), ("Go", "God of War"),
                     ("Nintendo", "Nintendo Switch 2"), ("Halo Infinite", "Halo Wars"), ("", "Fable"), ("...", "Fable")]
        for a, b in different:
            self.assertFalse(shots.same_subject(a, b) or shots.same_subject(b, a), f"{a} / {b}")

    def test_wavering_names_become_one_subject(self):
        names, main = settled(rows("Metroid Prime 4", "Metroid Prime 4: Beyond", "metroid prime 4 beyond", "GTA 6", "Grand Theft Auto VI"), [0, 0, 0, 1, 1], "Metroid Prime 4")
        self.assertEqual(names, ["Metroid Prime 4: Beyond"] * 3 + ["Grand Theft Auto VI"] * 2, "one spelling each, the fullest")
        self.assertEqual(main, "Metroid Prime 4: Beyond", "the main subject is spelt like the shots are")

    def test_a_shot_that_names_nothing_takes_its_neighbours_subject(self):
        names, _ = settled(rows("", "Fable", "it", "The sequel", "Halo 7", "same", None), [0, 0, 0, 1, 2, 2, 3])
        self.assertEqual(names, ["Fable", "Fable", "Fable", "Fable", "Halo 7", "Halo 7", "Halo 7"], "carried forward, and an opening shot takes the first name")

    def test_inside_one_beat_a_shot_about_nothing_in_particular_stays_on_the_game(self):
        planned = rows(("Game releases", "general"), "Fable", ("Looks great", "general"), ("Industry news", "general"), ("Industry news", "general"), "Halo 7")
        names, _ = settled(planned, [0, 0, 0, 1, 1, 2])
        self.assertEqual(names, ["Fable", "Fable", "Fable", "Industry news", "Industry news", "Halo 7"],
                         "an intro and an aside take their beat's game; a whole beat about no game keeps its own subject")

    def test_a_two_second_cutaway_in_the_middle_of_a_sentence_is_undone(self):
        planned = rows("Halo 7", ("Xbox Game Studios", "company"), "Halo 7", "Halo 7", "Fable", "Halo 7", ("Xbox Game Studios", "company"), "Fable")
        names, _ = settled(planned, [0, 0, 0, 1, 1, 1, 2, 3])
        self.assertEqual(names[:3], ["Halo 7"] * 3, "the model wavered to the studio for one shot of a sentence about the game")
        self.assertEqual(names[3:6], ["Halo 7", "Fable", "Halo 7"], "another game named in passing is kept: its words say so")
        self.assertEqual(names[6], "Halo 7", "a studio with two seconds of a Short about games is not worth cutting to: it stays on the game before it")

    def test_the_kind_and_search_phrase_follow_the_subject(self):
        planned = rows(("PlayStation 5 Pro", "hardware", "PlayStation 5 Pro console"), ("Playstation 5 Pro", "company", ""), ("PlayStation 5 Pro", "hardware", "PS5 Pro reveal"),
                       ("Sony", "company", ""), ("Fable", "weird", "fable gameplay"))
        about, main = shots.settle(planned, cells([0, 1, 2, 3, 4]))
        self.assertEqual([(a["subject"], a["kind"], a["search"]) for a in about[:3]], [("PlayStation 5 Pro", "hardware", "PlayStation 5 Pro console")] * 3, "the kind most shots gave it, its first phrase")
        self.assertEqual((about[3]["kind"], about[3]["search"]), ("company", "Sony"), "no phrase given: the name is searched for")
        self.assertEqual((about[4]["kind"], about[4]["search"]), ("game", ""), "an unknown kind is a game, and a game has no phrase")
        self.assertEqual(main, "PlayStation 5 Pro", "with no main subject named, the one with the most screen time")
        self.assertEqual(shots.settle(planned, cells([0, 1, 2, 3, 4]), "New consoles of 2026")[1], "PlayStation 5 Pro", "a main subject no shot is about is not one")

    def test_a_planner_that_names_no_subjects_means_one_game_as_before(self):
        about, main = shots.settle([{"what": "x", "kind": "gameplay"}] * 3, cells([0, 0, 1]), "Test Game")
        self.assertEqual((about, main), ([{"subject": "Test Game", "kind": "game", "search": ""}] * 3, "Test Game"))
        plan = shots.build("Title", [{"start": 0.0, "end": 3.0}, {"start": 3.25, "end": 6.0}], ["one two three", "four five six"], 6.0, "m", fake_planner)
        self.assertEqual((plan["game"], plan["subjects"]), ("Test Game", ["Test Game"]))
        self.assertTrue(all((s["game"], s["subject"], s["subject_kind"], s["search"]) == ("Test Game", "Test Game", "game", "") for s in plan["shots"]))
        self.assertEqual(shots.main_subject(plan["shots"]), "Test Game")
        self.assertIsNone(shots.main_subject([]))
        with self.assertRaises(ModelError):
            shots.settle([{"what": "x"}], cells([0]), "")

    def test_the_model_gets_the_whole_script_and_each_shot_is_given_its_subject(self):
        asked: list = []

        def chat(body):
            asked.append(body)
            return reply({"game": "Fable", "shots": [{"n": 1, "subject": "Fable", "type": "game", "what": "A forest", "kind": "gameplay"},
                                                     {"n": 2, "subject": "the sequel", "type": "game", "what": "A castle", "kind": "gameplay"},
                                                     {"n": 3, "subject": "Xbox Series X", "type": "hardware", "search": "Xbox Series X console", "what": "The console", "kind": "trailer"}]}, 0.002)

        with mock.patch.object(shots.openrouter, "chat", chat):
            plan = shots.build("A title", [{"start": 0.0, "end": 4.0}, {"start": 4.25, "end": 6.25}], ["Fable is back and it looks great", "The console got dearer"], 6.25, "m")
        task = json.loads(asked[0]["messages"][1]["content"])
        self.assertEqual(task["script"], "Fable is back and it looks great\n\nThe console got dearer", "all of it, so that 'it' can be worked out")
        self.assertEqual([s["words"] for s in task["shots"]], ["Fable is back", "and it looks great", "The console got dearer"])
        self.assertEqual(set(task), {"source_title", "script", "shots"}, "the title, the script and the shots: nothing else leaves the PC")
        self.assertEqual([(s["subject"], s["subject_kind"], s["search"], s["game"]) for s in plan["shots"]],
                         [("Fable", "game", "", "Fable"), ("Fable", "game", "", "Fable"), ("Xbox Series X", "hardware", "Xbox Series X console", "Fable")])
        self.assertEqual((plan["subjects"], plan["cost"]), (["Fable", "Xbox Series X"], 0.002))


def plan_of(*subjects, kind="game") -> list[dict]:
    """A stored shot plan: 2 s shots, one per entry (a name, or (name, kind))."""
    out = []
    for i, s in enumerate(subjects):
        name, k = (s, kind) if isinstance(s, str) else s
        out.append({"start": 2.0 * i, "end": 2.0 * i + 2.0, "what": "A picture", "words": f"words {i + 1}", "game": "Alpha", "subject": name,
                    "subject_kind": k, "search": "" if k == "game" else name + " footage"})
    return out


class SourcesPerSubject(unittest.TestCase):
    def test_subjects_are_listed_with_their_screen_time_most_first(self):
        subs = footage.subjects_of(plan_of("Alpha", "Beta", "Beta", "Alpha", "Alpha", ("Console X", "hardware")))
        self.assertEqual([(s["name"], s["seconds"], s["shots"], s["kind"], s["search"]) for s in subs],
                         [("Alpha", 6.0, [0, 3, 4], "game", ""), ("Beta", 4.0, [1, 2], "game", ""), ("Console X", 2.0, [5], "hardware", "Console X footage")])
        old = [{"start": 0.0, "end": 4.0, "game": "Test Game"}, {"start": 4.0, "end": 8.0, "game": "Test Game"}, {"start": 8.0, "end": 9.0}]
        self.assertEqual([(s["name"], s["seconds"], s["kind"]) for s in footage.subjects_of(old, "The Title")], [("Test Game", 8.0, "game"), ("The Title", 1.0, "game")],
                         "a plan made before subjects existed is about its one game")

    def test_a_subject_gets_one_download_under_ten_seconds_and_two_otherwise_within_the_shorts_limit(self):
        self.assertEqual((footage.ONE_SOURCE_UNDER, footage.MAX_DOWNLOADS, footage.MAX_DOWNLOADS_PER_SHORT), (10.0, 2, 8))
        self.assertEqual([footage.allowance(9.9, 8, 0), footage.allowance(10.0, 8, 0), footage.allowance(40.0, 8, 0)], [1, 2, 2])
        self.assertEqual(footage.allowance(30.0, 3, 2), 1, "a second source would leave a later subject with none")
        self.assertEqual(footage.allowance(30.0, 3, 1), 2)
        self.assertEqual((footage.allowance(30.0, 1, 5), footage.allowance(30.0, 0, 0), footage.allowance(4.0, 0, 3)), (1, 0, 0), "nothing once the limit is spent")

    def find_all(self, needs: list[float], give=None):
        subs = [{"name": f"Game {i + 1}", "kind": "game", "search": "", "seconds": n, "shots": [i]} for i, n in enumerate(needs)]
        allowed: list[int] = []

        def find_one(sub, limit, log):
            allowed.append(limit)
            if give is not None:
                return give(sub, limit)
            if not limit:
                raise footage.FootageError(f"No official footage was found for \"{sub['name']}\".")
            return {"cost": 0.001, "downloads": limit, "sources": [source(f"{sub['name']}-{k}", url="u") for k in range(limit)]}

        steps: list[int] = []
        return footage.find_for_subjects(subs, lambda _t: None, find_one, steps.append), allowed, steps

    def test_a_short_with_many_games_downloads_eight_at_most_and_the_least_needed_go_without(self):
        found, allowed, steps = self.find_all([12.0, 11.0, 4.0, 4.0, 4.0, 4.0])
        self.assertEqual(allowed, [2, 2, 1, 1, 1, 1], "six games: the two long ones get a second source")
        found, allowed, steps = self.find_all([12.0, 11.0] + [4.0] * 5)
        self.assertEqual((allowed, sum(allowed)), ([2, 1, 1, 1, 1, 1, 1], 8), "seven: one second source is all the limit leaves")
        found, allowed, steps = self.find_all([20.0, 6.0, 5.0, 4.0, 4.0, 3.0, 3.0, 2.0, 2.0, 2.0])
        self.assertEqual(allowed, [1] * 8 + [0, 0], "ten games: the eight with the most screen time get one each")
        self.assertEqual(sorted(found["sources"]), [f"Game {i}" for i in range(1, 9)])
        self.assertEqual(sorted(found["errors"]), ["Game 10", "Game 9"])
        self.assertEqual((round(found["cost"], 3), steps), (0.008, list(range(1, 11))))

    def test_subjects_searched_side_by_side_keep_to_the_same_limits(self):
        subs = [{"name": f"Game {i + 1}", "kind": "game", "search": "", "seconds": n, "shots": [i]} for i, n in enumerate([20.0, 12.0] + [4.0] * 9)]
        allowed: dict[str, int] = {}
        groups: list[int] = []

        def find_one(sub, limit, log):
            allowed[sub["name"]] = limit
            if sub["name"] in ("Game 2", "Game 3"):
                raise footage.FootageError("Nothing.")  # allowed one each, used none
            return {"downloads": limit, "sources": [source(f"{sub['name']}-{k}", url="u") for k in range(limit)]}

        def side_by_side(calls):
            groups.append(len(calls))
            return procs.together(calls)

        steps: list[int] = []
        found = footage.find_for_subjects(subs, lambda _t: None, find_one, steps.append, side_by_side, at_once=4)
        self.assertEqual((groups, steps), ([4, 4, 3], [4, 8, 11]))
        self.assertEqual(list(allowed.values()), [1] * 10 + [0], "what two subjects did not use went to the ninth and tenth; the eleventh goes without")
        self.assertEqual(sum(len(v) for v in found["sources"].values()), 8)
        self.assertEqual(sorted(found["errors"]), ["Game 11", "Game 2", "Game 3"])

    def test_a_download_a_subject_did_not_use_goes_to_the_next_and_one_subjects_trouble_does_not_stop_the_rest(self):
        def give(sub, limit):
            if sub["name"] == "Game 1":
                return {"cost": 0.001, "downloads": 0, "sources": [source("library clip")]}  # the library had enough
            if sub["name"] == "Game 2":
                e = footage.FootageError("No official footage was found for \"Game 2\".")
                e.cost = 0.002
                raise e
            if sub["name"] == "Game 3":
                raise ModelError("OpenRouter is rate-limiting requests.")
            return {"cost": 0.001, "sources": [source(sub["name"], url="u")][:limit]}

        found, allowed, _ = self.find_all([12.0] * 3 + [4.0] * 8, give)
        self.assertEqual(allowed, [1, 1, 1] + [1] * 8, "eleven subjects, yet all were allowed one: three of the first used none of the eight")
        self.assertEqual(found["errors"], {"Game 2": "No official footage was found for \"Game 2\".", "Game 3": "OpenRouter is rate-limiting requests."})
        self.assertEqual(len(found["sources"]), 9)
        self.assertEqual(round(found["cost"], 3), 0.011, "what a failed search spent on the model is still charged")

    def test_one_file_never_serves_two_subjects(self):
        found, _, _ = self.find_all([6.0, 4.0], lambda sub, limit: {"sources": [source("same showcase", url="u")], "downloads": 1})
        self.assertEqual((list(found["sources"]), found["errors"]), (["Game 1"], {"Game 2": "No footage was found for \"Game 2\"."}))

    def found_with(self, results, picks, limit=2, kind="game", phrase="", download=None, library=None, cache=Path("no-such-folder")):
        searched: list[str] = []
        chosen: list = []

        def search(q, count=8):
            searched.append(q)
            return [dict(r) for r in results]

        def choose(game, res, model, count=2, kind="game"):
            chosen.append((game, count, kind))
            return {"picks": [dict(p) for p in picks][:count], "cost": 0.001}

        with mock.patch.object(footage, "search", search), mock.patch.object(footage, "choose", choose), \
                mock.patch.object(footage, "download", side_effect=download or (lambda i, cache: Path(f"{i}.mp4"))), \
                mock.patch.object(footage, "seconds_of", return_value=60.0), mock.patch.object(footage, "scene_cuts", return_value=[]), \
                mock.patch.object(footage, "black_bars", return_value=None), mock.patch.object(footage, "dark_spans", return_value=[]):
            try:
                got = footage.find_sources("Subject", 6.0, lambda _t: None, library=library, cache=cache, model="m", kind=kind, phrase=phrase, limit=limit)
            except footage.FootageError as e:
                got = e
        return got, searched, chosen

    RESULTS = [{"id": "a1", "title": "PS5 Pro - Announce Trailer", "channel": "PlayStation", "seconds": 90}, {"id": "b2", "title": "PS5 Pro price rise explained", "channel": "Outlet", "seconds": 200}]

    def test_the_limit_reaches_the_search_for_one_subject(self):
        picks = [dict(self.RESULTS[0], trailer=True), dict(self.RESULTS[1], trailer=False)]
        got, searched, chosen = self.found_with(self.RESULTS, picks, limit=1)
        self.assertEqual(([Path(s["file"]).name for s in got["sources"]], got["downloads"], chosen), (["a1.mp4"], 1, [("Subject", 3, "game")]), "more are picked than fetched: the rest are spares")
        self.assertEqual(searched, ["Subject official trailer", "Subject official gameplay trailer"], "a game is searched for as it always was")
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "b2.mp4").write_bytes(b"x")
            got, _, _ = self.found_with(self.RESULTS, picks, limit=1, cache=Path(tmp))
            self.assertEqual([Path(s["file"]).name for s in got["sources"]], ["b2.mp4"], "of two picks with one allowed, the one already on disk is used: no download")
            got, _, _ = self.found_with(self.RESULTS, picks, limit=2, cache=Path(tmp))
            self.assertEqual([Path(s["file"]).name for s in got["sources"]], ["a1.mp4", "b2.mp4"], "with both allowed the order is the model's, as before")
        got, searched, chosen = self.found_with(self.RESULTS, picks, limit=0)
        self.assertIsInstance(got, footage.FootageError, "no allowance and nothing in the library: nothing found")
        self.assertEqual((searched, chosen, got.cost), ([], [], 0.0), "and YouTube was not asked")

    def test_a_subject_that_is_not_a_game_is_searched_with_the_planners_phrase_and_outlet_footage_is_credited(self):
        picks = [dict(self.RESULTS[0], trailer=True), dict(self.RESULTS[1], trailer=False)]
        got, searched, chosen = self.found_with(self.RESULTS, picks, kind="hardware", phrase="PlayStation 5 Pro console")
        self.assertEqual(searched, ["PlayStation 5 Pro console official trailer", "PlayStation 5 Pro console"])
        self.assertEqual(chosen, [("Subject", 3, "hardware")])
        self.assertEqual([s["credit"] for s in got["sources"]], [None, "SOURCE: Outlet"], "the maker's own trailer carries none; an outlet's footage is another channel's work")
        self.assertEqual(footage.queries("Valve", "company", "Valve headquarters"), ["Valve headquarters official", "Valve headquarters"])
        self.assertEqual(footage.queries("Gabe Newell", "person"), ["Gabe Newell official", "Gabe Newell"], "no phrase: the name")

    def test_the_picker_is_told_what_counts_for_a_subject_that_is_not_a_game(self):
        asked: list = []

        def chat(body):
            asked.append(body)
            return {"text": '{"picks": [{"id": "b2"}, {"id": "a1", "trailer": true}]}', "cost": 0.001}

        with mock.patch.object(footage.openrouter, "chat", chat):
            picks = footage.choose("PlayStation 5 Pro", [dict(r) for r in self.RESULTS], "m", 2, "hardware")["picks"]
            footage.choose("Fable", [dict(r) for r in self.RESULTS], "m", 2)
        rules = asked[0]["messages"][0]["content"]
        for words in ("product trailer", "news footage or b-roll", "major outlet", "commentary", "reaction", "face-cam", "another creator's edit"):
            self.assertIn(words, rules)
        self.assertEqual(json.loads(asked[0]["messages"][1]["content"])["subject"], "PlayStation 5 Pro")
        self.assertEqual([(p["id"], p["trailer"]) for p in picks], [("b2", False), ("a1", True)], "when the model does not say, an outlet's report is not the maker's trailer")
        self.assertEqual(asked[1]["messages"][0]["content"], footage.CHOOSE_PROMPT.format(n=2), "a game is judged by the rules it always was")
        self.assertEqual(set(json.loads(asked[1]["messages"][1]["content"])), {"game", "results"})

    def test_a_pick_that_will_not_download_does_not_lose_the_subject_its_other_source(self):
        picks = [dict(self.RESULTS[0], trailer=True), dict(self.RESULTS[1], trailer=False)]

        def download(video_id, cache):
            if video_id == "a1":
                raise footage.FootageError("A trailer could not be downloaded. Video unavailable")
            return Path(f"{video_id}.mp4")

        for limit in (2, 1):  # with one source allowed, the second pick is the spare
            got, _, _ = self.found_with(self.RESULTS, picks, limit=limit, download=download)
            self.assertEqual(([Path(s["file"]).name for s in got["sources"]], got["downloads"]), (["b2.mp4"], 1))
        got, _, _ = self.found_with(self.RESULTS, picks[:1], download=download)
        self.assertEqual((str(got), got.cost), ("A trailer could not be downloaded. Video unavailable", 0.001), "the only pick failing is still said in those words")
        got, _, _ = self.found_with(self.RESULTS, [])
        self.assertEqual(str(got), "No official footage was found for \"Subject\". Add clips to a \"Subject\" folder in the footage library, then press Retry.")

    def test_the_library_finds_a_folder_that_names_the_game_another_way(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            for rel in ("GTA 6/drive.mp4", "Borderlands 3/loot.mp4", "Metroid Prime 4/bike.mp4"):
                (lib / rel).parent.mkdir(parents=True, exist_ok=True)
                (lib / rel).write_bytes(b"x")
            self.assertEqual([p.name for p in footage.library_clips(lib, "Grand Theft Auto VI")], ["drive.mp4"])
            self.assertEqual([p.name for p in footage.library_clips(lib, "Metroid Prime 4: Beyond")], ["bike.mp4"])
            self.assertEqual(footage.library_clips(lib, "Borderlands 4"), [], "still never a different game")


class PlacingBySubject(unittest.TestCase):
    def owner(self, shot: dict) -> str:
        return Path(shot["file"]).stem.split("-")[0]

    def test_a_shot_only_ever_sits_on_footage_of_its_own_subject(self):
        plan = plan_of("Alpha", "Beta", "Alpha", "Gamma", "Beta", "Alpha")
        sources_of = {"Alpha": [source("Alpha-1"), source("Alpha-2")], "Beta": [source("Beta-1", credit="Footage from Outlet")], "Gamma": [source("Gamma-1")]}
        wants_of = {"Alpha": [[{"source": 1, "at": 30.0, "fit": 3, "what": "A hero"}], [], []], "Beta": None}
        filled = footage.fill_by_subject(plan, footage.subjects_of(plan), sources_of, wants_of, "Alpha")
        self.assertEqual([self.owner(s) for s in filled], ["Alpha", "Beta", "Alpha", "Gamma", "Beta", "Alpha"])
        self.assertTrue(all(s["fallback"] is None and not s["missing"] for s in filled))
        self.assertEqual((filled[0]["file"], filled[0]["at"], filled[0]["scene"]), ("Alpha-2.mp4", 29.0, "A hero"), "the matcher's wish, inside its own subject's footage")
        self.assertEqual([s["credit"] for s in filled], [None, "Footage from Outlet", None, None, "Footage from Outlet", None], "each shot carries its own source's credit")
        used = [(s["file"], s["at"]) for s in filled]
        self.assertEqual(len(set(used)), len(used), "no stretch is used twice")

    def test_one_subject_is_filled_exactly_as_before(self):
        plan = plan_of("Alpha", "Alpha", "Alpha", "Alpha")
        srcs = [dict(TRAILER, file="a.mp4"), source("Alpha-2")]
        wants = [[{"source": 0, "at": 16.0, "fit": 3, "what": "A crowd"}], [], [{"source": 1, "at": 20.0, "fit": 2, "what": "A car"}], []]
        for w in (wants, None):
            old = footage.fill(plan, [dict(s) for s in srcs], w)
            new = footage.fill_by_subject(plan, footage.subjects_of(plan), {"Alpha": [dict(s) for s in srcs]}, {"Alpha": w}, "Alpha")
            self.assertEqual(new, [dict(s, fallback=None) for s in old])
        short = footage.fill_by_subject([dict(plan[0], end=90.0)], footage.subjects_of([dict(plan[0], end=90.0)]), {"Alpha": srcs}, None, "Alpha")
        self.assertEqual((short[0]["missing"], short[0]["source"], short[0]["fallback"]), (True, "Not found", None), "and a shot nothing is long enough for is still missing")

    def test_a_subject_with_no_footage_borrows_the_main_subjects_then_its_nearest_neighbours(self):
        plan = plan_of("Alpha", "Beta", ("Valve", "company"), "Gamma", "Alpha", "Delta")
        sources_of = {"Alpha": [source("Alpha-1", seconds=40.0)], "Beta": [source("Beta-1")], "Gamma": [source("Gamma-1")]}
        filled = footage.fill_by_subject(plan, footage.subjects_of(plan), sources_of, None, "Alpha")
        self.assertEqual([(self.owner(s), s["fallback"]) for s in filled], [("Alpha", None), ("Beta", None), ("Alpha", "Alpha"), ("Gamma", None), ("Alpha", None), ("Alpha", "Alpha")])
        self.assertEqual([s["subject"] for s in filled], [s["subject"] for s in plan], "what a shot is about does not change when it borrows")
        alpha = [s for s in filled if self.owner(s) == "Alpha"]
        for a in alpha:
            for b in alpha:
                self.assertTrue(a is b or a["at"] + 2.0 <= b["at"] or b["at"] + 2.0 <= a["at"], "a borrowed stretch is not one the lender's own shots use")
            self.assertFalse(broke_no_rule(sources_of["Alpha"][0], a["at"], 2.0))
        del sources_of["Alpha"]  # now the main subject is the one with nothing
        filled = footage.fill_by_subject(plan, footage.subjects_of(plan), sources_of, None, "Alpha")
        self.assertEqual([(self.owner(s), s["fallback"]) for s in filled],
                         [("Beta", "Beta"), ("Beta", None), ("Beta", "Beta"), ("Gamma", None), ("Gamma", "Gamma"), ("Gamma", "Gamma")], "the subject talked about nearest to the shot")
        self.assertTrue(all(not s["missing"] for s in filled))

    def test_a_shot_too_long_for_its_own_footage_borrows_too_and_only_no_footage_at_all_leaves_it_missing(self):
        plan = plan_of("Alpha", "Beta")
        plan[1]["end"] = 12.0
        sources_of = {"Alpha": [source("Alpha-1")], "Beta": [source("Beta-1", seconds=6.0, trailer=False)]}
        filled = footage.fill_by_subject(plan, footage.subjects_of(plan), sources_of, None, "Alpha")
        self.assertEqual((self.owner(filled[1]), filled[1]["fallback"], filled[1]["missing"]), ("Alpha", "Alpha", False))
        nothing = footage.fill_by_subject(plan, footage.subjects_of(plan), {}, None, "Alpha")
        self.assertEqual([(s["missing"], s["source"], s["fallback"]) for s in nothing], [(True, "Not found", None)] * 2)


class MatchingOneSubject(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name) / "footage"
        self.cache.mkdir()
        (self.cache / "abc123.mp4").write_bytes(b"x" * 500)
        self.src = dict(TRAILER, file=str(self.cache / "abc123.mp4"))
        self.asked: list = []

    def ask(self, body):
        self.asked.append(body)
        if isinstance(body["messages"][0]["content"], list):
            return reply(scene_rows(len(match.windows(self.src)), card={3}), 0.004)
        return reply({"shots": [{"n": 1, "picks": [{"id": 3, "fit": 3}]}, {"n": 2, "picks": [{"id": 1, "fit": 2}]}]}, 0.001)

    def run_it(self, shots_, src=None, kind="game", name="Test Game"):
        logs: list = []
        got = match.run(name, shots_, [src or self.src], logs.append, model="m", cache=self.cache, ask=self.ask, snapper=lambda path, at, crop: b"JPEG", kind=kind)
        return got, logs

    def test_a_subject_with_one_shot_is_described_but_the_model_is_not_asked_to_choose(self):
        one = [{"start": 10.0, "end": 12.0, "words": "then the sequel", "what": "A castle"}]
        got, logs = self.run_it(one)
        self.assertEqual((got["wants"], round(got["cost"], 4), len(self.asked)), (None, 0.004, 1), "one call: the frames. Nothing to choose between for one shot")
        self.assertEqual(len(logs), 1, "and no line saying matching failed, because it did not")
        self.assertIn((10.08, 12.0), self.src["dark"], "the card the frames showed is still kept off screen")
        self.assertFalse(broke_no_rule(self.src, footage.fill(one, [self.src])[0]["at"], 2.0))

    def test_a_subject_with_one_usable_scene_is_not_asked_about_either(self):
        tight = dict(self.src, seconds=14.0, cuts=[], dark=[], trailer=False)  # 13.8 s of one take: four scenes described
        two = [{"start": 4.0, "end": 16.0, "words": "a", "what": "x"}, {"start": 16.0, "end": 28.0, "words": "b", "what": "y"}]
        self.ask = lambda body: self.asked.append(body) or reply(scene_rows(4, card={1, 2, 3}), 0.002)
        got, logs = self.run_it(two, tight)
        self.assertEqual((got["wants"], len(self.asked)), (None, 1))

    def test_several_shots_are_matched_in_one_call_and_only_an_opening_subject_has_a_hook(self):
        later = [{"start": 8.0, "end": 10.0, "words": "a big city", "what": "x"}, {"start": 10.0, "end": 12.0, "words": "a fast car", "what": "y"}]
        got, _ = self.run_it(later)
        self.assertEqual((len(self.asked), [len(w) for w in got["wants"]]), (2, [1, 1]), "frames once, then one call for all of the subject's shots")
        self.assertNotIn("Shot 1 is the hook", self.asked[1]["messages"][0]["content"], "these shots do not open the Short")
        self.asked.clear()
        first = [dict(later[0], start=0.0, end=2.0), dict(later[1], start=2.0, end=4.0)]
        self.run_it(first)
        self.assertEqual(len(self.asked), 1, "the scene list was saved: the second subject or job pays for matching only")
        self.assertEqual(self.asked[0]["messages"][0]["content"], match.MATCH_PROMPT.format(picks=3, hook=match.HOOK_RULE, **match._about("Test Game", "game")))
        self.assertIn('about the game "Test Game"', self.asked[0]["messages"][0]["content"])

    def test_footage_of_a_console_is_not_called_a_game_or_a_trailer(self):
        got, _ = self.run_it([{"start": 0.0, "end": 2.0, "words": "the price went up", "what": "x"}, {"start": 2.0, "end": 4.0, "words": "again", "what": "y"}], kind="hardware", name="PlayStation 5 Pro")
        described, matched = self.asked[0]["messages"][0]["content"][0]["text"], self.asked[1]["messages"][0]["content"]
        for text in (described, matched):
            self.assertIn('"PlayStation 5 Pro" (gaming news', text)
            self.assertNotIn("the game", text)
            self.assertNotIn("abc123", text)
        self.assertIn("a product film, an event or a news report", described)
        self.assertEqual(match.DESCRIBE_PROMPT.format(**match._about("Test Game", "game")).splitlines()[0],
                         'You are logging footage of the video game "Test Game" for a video editor. You get numbered frames, each taken from the middle of one scene of an official trailer or gameplay video.',
                         "a game's footage is described in the words it always was")


class SideBySide(unittest.TestCase):
    def test_calls_run_together_for_the_same_owner_and_answer_in_order(self):
        group = procs.Group()
        seen: list = []
        gate = threading.Barrier(3, timeout=10)

        def call(n):
            def inner():
                gate.wait()  # passes only if all three are running at once
                seen.append(getattr(procs._local, "owner", None))
                return n * 10
            return inner

        with group.owner(7):
            self.assertEqual(procs.together([call(1), call(2), call(3)]), [10, 20, 30])
        self.assertEqual(seen, [(group, 7, False)] * 3, "their child processes are tracked as this job's")
        self.assertEqual(procs.together([lambda: "alone"]), ["alone"])
        self.assertEqual(procs.together([]), [])

    def test_every_call_is_waited_for_and_the_first_failure_is_raised(self):
        done: list = []

        def bad():
            raise footage.FootageError("first")

        def slow():
            time.sleep(0.2)
            done.append(1)

        def worse():
            raise ValueError("second")

        with self.assertRaises(footage.FootageError):
            procs.together([bad, slow, worse])
        self.assertEqual(done, [1])

    def test_no_more_than_the_limit_run_at_once(self):
        lock, now, most = threading.Lock(), [0], [0]

        def call():
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
            time.sleep(0.05)
            with lock:
                now[0] -= 1

        procs.together([call] * 9, at_once=3)
        self.assertEqual(most[0], 3)


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class ReadingASource(unittest.TestCase):
    def test_cuts_and_black_stretches_come_from_one_run_through_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "trailer.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=2", "-f", "lavfi", "-i", "color=black:s=320x180:r=30:d=1",
                            "-f", "lavfi", "-i", "smptebars=s=320x180:r=30:d=2", "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1", "-c:v", "libx264", "-preset", "ultrafast",
                            "-pix_fmt", "yuv420p", str(path)], check=True, stdin=subprocess.DEVNULL)
            runs: list = []
            real = footage._run
            with mock.patch.object(footage, "_run", side_effect=lambda args, timeout: runs.append(args) or real(args, timeout)):
                cuts, dark = footage.scene_cuts(path), footage.dark_spans(path)
                again = footage.scene_cuts(path)
            self.assertEqual(len(runs), 1, "the file is decoded once for both, and not again while it is unchanged")
            self.assertEqual((cuts, again), ([2.0, 3.0], [2.0, 3.0]), "into black and out of it")
            self.assertEqual(len(dark), 1)
            self.assertTrue(1.9 <= dark[0][0] <= 2.1 and 2.9 <= dark[0][1] <= 3.1, dark)
            self.assertEqual((footage.scene_cuts(Path(tmp) / "gone.mp4"), footage.dark_spans(Path(tmp) / "gone.mp4")), ([], []))


def planner_for(subject_of_chunk: list) -> shots.Planner:
    """A planner that gives each shot the subject of its chunk: a name, or (name, type, search phrase)."""

    def planner(title, cells_, model):
        out = []
        for c in cells_:
            s = subject_of_chunk[c["chunk"]]
            name, typ, phrase = (s, "game", "") if isinstance(s, str) else s
            out.append({"what": f"Footage of {name}", "kind": "gameplay", "subject": name, "type": typ, "search": phrase})
        return {"game": "Alpha", "shots": out, "cost": 0.001, "tokens_in": 10, "tokens_out": 5}

    return planner


@unittest.skipUnless(HAVE_FFMPEG and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class SeveralSubjectsThroughTheEngine(EngineCase):
    """A voiced job through real Master, Shot plan, Footage and Assemble: several subjects, fake sources and matcher."""

    TEXTS = ("Alpha is out now.", "Beta comes next.", "The console costs more.", "Alpha again to end.")

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clips = {name: clip(Path(self.tmp.name) / f"{name}.mp4", 12.0) for name in ("Alpha", "Beta", "Console X")}
        self.have = {"Alpha", "Beta", "Console X"}
        self.finds: list = []
        self.matches: list = []

    def finder(self, subject, need, log):
        self.finds.append((subject, round(need, 1)))
        if subject not in self.have:
            raise footage.FootageError(f"No official footage was found for \"{subject}\". Add clips to a \"{subject}\" folder in the footage library, then press Retry.", retry=False)
        credit = "Footage from News Outlet" if subject == "Console X" else None
        return {"cost": 0.002, "sources": [{"file": str(self.clips[subject]), "label": f"{subject} Trailer · Channel", "credit": credit, "seconds": 12.0, "cuts": [], "trailer": False}]}

    def matcher(self, subject, shots_, sources, log):
        self.matches.append((subject, [s["subject"] for s in shots_], [Path(s["file"]).stem for s in sources]))
        log("matched")
        return {"cost": 0.001, "wants": [[{"source": 0, "at": 9.0, "fit": 3, "what": f"{subject} on screen"}]] + [[] for _ in shots_[1:]]}

    def go(self, subject_of_chunk, expect="waiting"):
        real = {"master": real_master, "shots": shots_worker(planner_for(subject_of_chunk)), "footage": footage_worker(self.finder, self.matcher), "assemble": real_assemble}
        e = self.engine(stages=[replace(s, work=real[s.key]) if s.key in real else s for s in instrumented_stages(Gauge(), seconds=0.01)])
        quiet(e)
        jid = seed_voiced_job(e, self.dir, texts=self.TEXTS)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 8 or jobs_by(e)[jid]["status"] == "stuck", timeout=120, msg="job at Review or stuck")
        self.assertEqual(jobs_by(e)[jid]["status"], expect, jobs_by(e)[jid]["note"])
        return e.job_detail(jid), jobs_by(e)[jid]

    def test_each_stretch_of_the_voice_shows_the_game_being_talked_about(self):
        d, _ = self.go(["Alpha", "Beta", ("Console X", "hardware", "Console X console"), "Alpha"])
        plan = d["shots"]
        self.assertEqual([s["subject"] for s in plan], ["Alpha", "Beta", "Console X", "Alpha"])
        self.assertEqual([Path(s["file"]).stem for s in plan], ["Alpha", "Beta", "Console X", "Alpha"], "never another subject's footage")
        self.assertEqual([s["credit"] for s in plan], [None, None, "Footage from News Outlet", None], "the credit is each source's own")
        self.assertTrue(all(s["fallback"] is None and s["game"] == "Alpha" for s in plan))
        self.assertEqual(sorted(self.finds), sorted([("Alpha", round(plan[0]["end"] + plan[3]["end"] - plan[3]["start"], 1)), ("Beta", round(plan[1]["end"] - plan[1]["start"], 1)),
                                                     ("Console X", round(plan[2]["end"] - plan[2]["start"], 1))]), "footage is looked for once per subject, for the seconds it is on screen")
        self.assertEqual(self.finds[0][0], "Alpha", "the subject with the most screen time first")
        self.assertEqual(sorted(self.matches), [("Alpha", ["Alpha", "Alpha"], ["Alpha"]), ("Beta", ["Beta"], ["Beta"]), ("Console X", ["Console X"], ["Console X"])],
                         "the matcher sees one subject's shots and that subject's footage, never a mix")
        self.assertEqual(plan[0]["scene"], "Alpha on screen")
        self.assertEqual(d["cost"], 0.01, "the plan, three searches and three matches")
        lines = [h["text"] for h in d["history"]]
        self.assertTrue(any("4 shots for 3 subjects (Alpha, Beta, Console X), mainly \"Alpha\"" in l for l in lines))
        self.assertIn("Beta: matched", lines, "a subject's history lines say whose they are")
        self.assertTrue(any(l.startswith("Footage placed on 4 shots from 3 sources for 3 of 3 subjects; 3 matched to the words") for l in lines))
        self.assertTrue(d["video"]["seconds"] > 0, "and it renders")

    def test_a_subject_with_no_footage_borrows_and_the_job_carries_on(self):
        self.have = {"Alpha", "Beta"}
        d, _ = self.go(["Alpha", "Beta", ("Console X", "hardware", "Console X console"), "Alpha"])
        plan = d["shots"]
        self.assertEqual([(Path(s["file"]).stem, s["fallback"]) for s in plan], [("Alpha", None), ("Beta", None), ("Alpha", "Alpha"), ("Alpha", None)], "the main subject's footage stands in")
        self.assertEqual(plan[2]["subject"], "Console X")
        self.assertNotEqual(plan[2]["at"], plan[0]["at"])
        self.assertNotEqual(plan[2]["at"], plan[3]["at"])
        lines = [h["text"] for h in d["history"]]
        self.assertIn("No footage of \"Console X\" could be used, so shot 3 shows \"Alpha\" instead. To fix it, add clips to a \"Console X\" folder in the footage library.", lines)
        self.assertTrue(any(l.startswith("Footage placed on 4 shots from 2 sources for 2 of 3 subjects") for l in lines))
        self.assertTrue(d["video"]["seconds"] > 0)

    def test_only_no_footage_at_all_stops_the_job(self):
        self.have = set()
        d, job = self.go(["Alpha", "Beta", ("Console X", "hardware", "Console X console"), "Alpha"], expect="stuck")
        self.assertEqual((job["stage"], job["note"]), (6, "No official footage was found for \"Alpha\". Add clips to a \"Alpha\" folder in the footage library, then press Retry."))
        self.assertEqual(len(self.finds), 3, "every subject was tried first")

    def test_a_short_about_no_game_goes_through_the_same_way(self):
        self.clips["PlayStation 5 Pro"] = self.clips["Console X"]
        self.have = {"PlayStation 5 Pro"}
        console = ("PlayStation 5 Pro", "hardware", "PlayStation 5 Pro console")
        d, _ = self.go([console, ("Sony", "company", "Sony headquarters"), console, console])
        plan = d["shots"]
        self.assertEqual([(s["subject"], s["subject_kind"], s["search"]) for s in plan][:2], [("PlayStation 5 Pro", "hardware", "PlayStation 5 Pro console"), ("Sony", "company", "Sony headquarters")])
        self.assertEqual({s["game"] for s in plan}, {"PlayStation 5 Pro"}, "the main subject is the one with the most screen time, whatever the planner called the video")
        self.assertEqual([s["fallback"] for s in plan], [None, "PlayStation 5 Pro", None, None])
        self.assertTrue(all(Path(s["file"]).stem == "Console X" and not s["missing"] for s in plan))
        self.assertTrue(d["video"]["seconds"] > 0)

    def test_one_game_is_found_and_matched_once_with_the_whole_short(self):
        d, _ = self.go(["Alpha"] * 4)
        plan = d["shots"]
        self.assertEqual(self.finds, [("Alpha", round(plan[-1]["end"], 1))], "one search, for the whole length, as before")
        self.assertEqual([(m[0], len(m[1])) for m in self.matches], [("Alpha", 4)])
        lines = [h["text"] for h in d["history"]]
        self.assertTrue(any("4 shots for \"Alpha\", $0.0010" in l for l in lines))
        self.assertIn("matched", lines, "no subject name in front of the history lines of a one-game Short")
        self.assertTrue(any(l.startswith("Footage placed on 4 shots from 1 sources; 1 matched to the words by ") for l in lines))
        self.assertEqual(d["cost"], 0.004)


class AsidesStayOnTheGame(unittest.TestCase):
    """An outlet being quoted or a store a game is coming to is not something to cut to."""

    def cells(self, n):
        return [{"chunk": i // 2, "start": float(i * 2), "end": float(i * 2 + 2)} for i in range(n)]

    def test_a_passing_mention_takes_the_nearest_game(self):
        rows = [{"subject": "Xbox Game Pass", "type": "general"}, {"subject": "GameRant", "type": "company"},
                {"subject": "Dig Together", "type": "game"}, {"subject": "Dig Together", "type": "game"},
                {"subject": "Windup Games", "type": "company"}, {"subject": "Hela", "type": "game"},
                {"subject": "Hela", "type": "game"}, {"subject": "Microsoft", "type": "company"},
                {"subject": "Dumpster Gang", "type": "game"}, {"subject": "Dumpster Gang", "type": "game"}]
        about, _main = shots.settle(rows, self.cells(10))
        self.assertEqual([a["subject"] for a in about],
                         ["Dig Together", "Dig Together", "Dig Together", "Dig Together", "Dig Together", "Hela", "Hela", "Hela", "Dumpster Gang", "Dumpster Gang"])
        self.assertTrue(all(a["kind"] == "game" for a in about))

    def test_a_short_that_is_about_a_company_keeps_it(self):
        rows = [{"subject": "Sony", "type": "company", "search": "Sony headquarters"}] * 4 + [{"subject": "Astro Bot", "type": "game"}] * 4
        about, _main = shots.settle(rows, self.cells(8))
        self.assertEqual([a["subject"] for a in about], ["Sony"] * 4 + ["Astro Bot"] * 4)

    def test_a_short_with_no_game_is_left_alone(self):
        rows = [{"subject": "PlayStation 5 Pro", "type": "hardware", "search": "PS5 Pro"}] * 5 + [{"subject": "Sony", "type": "company", "search": "Sony"}]
        about, _main = shots.settle(rows, self.cells(6))
        self.assertEqual([a["subject"] for a in about], ["PlayStation 5 Pro"] * 5 + ["Sony"])
