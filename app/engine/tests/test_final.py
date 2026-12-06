"""Shot plan, Footage and Assemble: the timing grid, placing footage, captions, the render, and the three workers
running back to back in the engine.

The model calls and YouTube are replaced by fakes. The render tests build their own clips and need ffmpeg.
"""
from __future__ import annotations

import http.client
import random
import shutil
import subprocess
import tempfile
import time
import unittest
from dataclasses import replace
from unittest import mock
from pathlib import Path

from engine import assemble, footage, shots, voice
from engine.errors import ApiError
from engine.openrouter import ModelError
from engine.stages import footage_worker, real_assemble, real_master, shots_worker

from .helpers import EngineCase, FakeVoice, Gauge, Harness, instrumented_stages, jobs_by, quiet, wait_until
from .test_master import HAVE_FFMPEG, seed_voiced_job, tone

CHUNKS = [{"start": 0.0, "end": 3.0}, {"start": 3.25, "end": 11.25}, {"start": 11.5, "end": 14.0}]
TEXTS = ["one two three four", "a b c d e f g h i j k l", "last words here"]


def clip(path: Path, seconds: float = 6.0) -> Path:
    """A small moving test picture, wide like a trailer."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s=640x360:r=30:d={seconds}", "-c:v", "libx264",
                    "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)], check=True, stdin=subprocess.DEVNULL)
    return path


def fake_planner(title, cells, model):
    return {"game": "Test Game", "shots": [{"what": f"Shot {i + 1} of the city", "kind": "gameplay"} for i in range(len(cells))],
            "cost": 0.001, "tokens_in": 10, "tokens_out": 5}


class TimingGrid(unittest.TestCase):
    def test_shots_tile_the_track_and_share_out_the_words(self):
        cells = shots.grid(CHUNKS, TEXTS, 14.0)
        self.assertEqual(cells[0]["start"], 0.0)
        self.assertEqual(cells[-1]["end"], 14.0)
        for a, b in zip(cells, cells[1:]):
            self.assertEqual(a["end"], b["start"], "no gaps and no overlaps")
        self.assertEqual([c["chunk"] for c in cells], [0, 1, 1, 1, 1, 2], "about 2 s a shot; a chunk too short to split stays one shot")
        self.assertEqual(cells[1]["start"], 3.125, "a chunk's time runs from the middle of the pause before it")
        self.assertEqual(" ".join(c["words"] for c in cells if c["chunk"] == 1), TEXTS[1], "every word lands in exactly one shot")
        self.assertTrue(all(c["end"] - c["start"] >= shots.MIN_SHOT_SECONDS for c in cells))
        self.assertEqual(shots.grid([], [], 10.0), [])

    def test_the_models_plan_must_cover_every_shot(self):
        good = '{"game": "Test Game", "shots": [{"n": 1, "what": "City at night", "kind": "trailer"}, {"n": 2, "what": "A car chase", "kind": "odd"}]}'
        got = shots.parse("```json\n" + good + "\n```", 2)
        self.assertEqual((got["game"], [s["kind"] for s in got["shots"]]), ("Test Game", ["trailer", "gameplay"]))
        for bad, n in ((good, 3), ('{"game": "", "shots": []}', 0), ("nope", 2), ('{"game": "G", "shots": [{"n": 1}]}', 1)):
            with self.assertRaises(ModelError):
                shots.parse(bad, n)

    def test_build_merges_timing_and_descriptions(self):
        plan = shots.build("Title", CHUNKS, TEXTS, 14.0, "m", fake_planner)
        self.assertEqual((plan["game"], len(plan["shots"]), plan["cost"]), ("Test Game", 6, 0.001))
        s = plan["shots"][0]
        self.assertEqual((s["what"], s["missing"], s["file"], s["game"]), ("Shot 1 of the city", False, None, "Test Game"))


class PlacingFootage(unittest.TestCase):
    def test_shots_avoid_cuts_take_turns_and_skip_a_trailers_ends(self):
        sources = [{"seconds": 60.0, "cuts": [5.0, 12.0, 20.0], "trailer": True}, {"seconds": 40.0, "cuts": [], "trailer": False}]
        spots = footage.place([4.0, 4.0, 4.0, 4.0], sources)
        self.assertEqual([s[0] for s in spots], [0, 1, 0, 1], "sources take turns")
        first = spots[0][1]
        self.assertAlmostEqual(first, 5.08, places=2, msg="starts after the trailer's opening seconds and after the cut at 5 s")
        for (src, at), need in zip(spots, [4.0] * 4):
            self.assertFalse(any(at + 0.15 < c < at + need - 0.05 for c in sources[src]["cuts"]), "no hard cut inside a shot")
        self.assertEqual(spots[1][1], 0.0, "a library clip is used from its start")

    def test_logo_and_title_cards_are_never_used(self):
        self.assertEqual(footage.merge_dark([3.0, 3.03, 3.07, 3.1, 8.0, 8.03, 20.0, 20.1, 20.2, 20.3, 20.4, 20.5]), [(20.0, 20.5)],
                         "frames close together join up; a blink of black is ignored")
        src = [{"seconds": 60.0, "cuts": [], "trailer": True, "dark": [(2.0, 8.5), (30.0, 33.0)]}]
        spots = footage.place([4.0] * 6, src)
        self.assertAlmostEqual(spots[0][1], 8.65, places=2, msg="the opening logo card is skipped")
        for _i, at in spots:
            self.assertFalse(any(a < at + 4.0 and b > at for a, b in src[0]["dark"]), "no shot touches a black stretch")

    def test_a_shot_longer_than_any_source_is_not_placed(self):
        self.assertEqual(footage.place([10.0], [{"seconds": 6.0, "cuts": [], "trailer": False}]), [None])
        filled = footage.fill([{"start": 0.0, "end": 10.0, "what": "x"}], [{"seconds": 6.0, "cuts": [], "trailer": False, "file": "a.mp4", "label": "L", "credit": None}])
        self.assertEqual((filled[0]["missing"], filled[0]["source"]), (True, "Not found"))

    def test_fill_writes_the_source_label_and_credit(self):
        srcs = [{"seconds": 30.0, "cuts": [], "trailer": False, "file": "lib.mp4", "label": "Your library · Test Game", "credit": None},
                {"seconds": 90.0, "cuts": [], "trailer": True, "file": "yt.mp4", "label": "Official Trailer · IGN", "credit": "Footage from IGN"}]
        filled = footage.fill([{"start": 0.0, "end": 3.0}, {"start": 3.0, "end": 6.0}], srcs)
        self.assertEqual([(s["file"], s["credit"], s["missing"]) for s in filled], [("lib.mp4", None, False), ("yt.mp4", "Footage from IGN", False)])
        self.assertEqual(filled[1]["at"], footage.HEAD_SKIP)

    def test_the_library_matches_a_game_folder_by_name_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            for rel in ("GTA 6/drive.mp4", "GTA 6/sub/city.MOV", "GTA 6/notes.txt", "Arc Raiders/run.mp4"):
                (lib / rel).parent.mkdir(parents=True, exist_ok=True)
                (lib / rel).write_bytes(b"x")
            self.assertEqual([p.name for p in footage.library_clips(lib, "gta-6")], ["drive.mp4", "city.MOV"])
            self.assertEqual(footage.library_clips(lib, "Hytale"), [])
            self.assertEqual(footage.library_clips(lib / "missing", "GTA 6"), [])
            self.assertEqual(footage.library_clips(None, "GTA 6"), [])


class Captions(unittest.TestCase):
    def test_words_are_cleaned_and_timed_inside_their_chunk(self):
        self.assertEqual([assemble.caption_word(w) for w in ("that's", "BILLIONS,", "…and", "13", "PS6.", "can’t", "--")],
                         ["THAT'S", "BILLIONS", "AND", "13", "PS6", "CAN'T", ""])
        words = assemble.word_times(CHUNKS, TEXTS)
        self.assertEqual(len(words), 19)
        self.assertEqual((words[0]["start"], words[3]["end"], words[4]["start"], words[-1]["end"]), (0.0, 3.25, 3.25, 14.0),
                         "the last word of a beat stays up through the short pause to the next")
        self.assertEqual(set(words[0]), {"text", "start", "end", "stress"})
        for a, b in zip(words, words[1:]):
            self.assertLessEqual(a["end"], b["start"] + 0.001)

    def test_a_word_is_cleared_before_a_long_silence_and_held_through_a_short_one(self):
        env = env_of((1.0, L), (0.5, Q), (1.0, L), (0.9, Q), (1.0, L), (0.6, Q))
        words = assemble.word_times([{"start": 0.0, "end": 5.0}], ["one two, three four. five six"], env)
        self.assertEqual([w["text"] for w in words], ["ONE", "TWO", "THREE", "FOUR", "FIVE", "SIX"])
        self.assertEqual((words[1]["end"], words[2]["start"]), (1.5, 1.5), "0.5 s of silence: the word stays up until the next one")
        self.assertEqual((words[3]["end"], words[4]["start"]), (2.75, 3.4), "0.9 s of silence: cleared a quarter second after it was said")
        self.assertEqual(words[5]["end"], 4.4, "the last word goes when the voice stops")
        self.assertEqual((assemble.CAPTION_GAP, assemble.CAPTION_LINGER), (0.6, 0.25))

    def test_stress_words_are_the_ones_in_capitals(self):
        words = assemble.word_times([{"start": 0.0, "end": 4.0}], ["a COMPLETE remake of GTA 6, it IS"])
        self.assertEqual([(w["text"], w["stress"]) for w in words], [("A", False), ("COMPLETE", True), ("REMAKE", False), ("OF", False), ("GTA", True), ("6", False),
                                                                    ("IT", False), ("IS", False)], "capitals, and more than two letters")

    def test_the_pop_in(self):
        self.assertEqual(assemble.pop_tags(0.5), "\\fad(50,0)\\fscx70\\fscy70\\t(0,80,\\fscx108\\fscy108)\\t(80,120,\\fscx100\\fscy100)",
                         "from 70% and clear, past its size to 108%, settled at 100% by 120 ms")
        self.assertEqual(assemble.pop_tags(0.5, 112), "\\fad(50,0)\\fscx78\\fscy78\\t(0,80,\\fscx120\\fscy120)\\t(80,120,\\fscx112\\fscy112)", "a stress word settles larger")
        self.assertEqual(assemble.pop_tags(0.12), assemble.pop_tags(5.0), "0.12 s is just long enough for the whole pop")
        self.assertEqual(assemble.pop_tags(0.06), "\\fad(30,0)\\fscx70\\fscy70\\t(0,40,\\fscx108\\fscy108)\\t(40,60,\\fscx100\\fscy100)",
                         "a word shorter than the pop pops faster and still ends at its full size")

    def test_the_subtitle_file_shows_one_word_at_a_time_and_credits_third_party_runs(self):
        words = assemble.word_times(CHUNKS, TEXTS)
        plan = [{"start": 0.0, "end": 3.0, "credit": None}, {"start": 3.0, "end": 7.0, "credit": "Footage from IGN"},
                {"start": 7.0, "end": 11.0, "credit": "Footage from IGN"}, {"start": 11.0, "end": 14.0, "credit": None}]
        text = assemble.ass_file(words, plan)
        caps = [l for l in text.splitlines() if ",Cap," in l]
        self.assertEqual(len(caps), 19, "one caption event per spoken word")
        long = assemble.word_times([{"start": 0.0, "end": 4.0}], ["discover that hardware supercalifragilisticexpialidocious"])
        groups = assemble.caption_groups(long)
        self.assertEqual([[w["text"] for w in g] for g in groups], [["DISCOVER"], ["THAT"], ["HARDWARE"], ["SUPERCALIFRAGILISTICEXPIALIDOCIOUS"]], "one word at a time")
        shown = [l for l in assemble.ass_file(long, []).splitlines() if ",Cap," in l]
        self.assertIn("\\fs41\\fad", shown[-1], "one very long word is shrunk to fit")
        self.assertNotIn("\\fs", shown[0].replace("\\fscx", "").replace("\\fscy", ""), "a word that fits is at full size")
        self.assertEqual((assemble.WORDS_PER_CAPTION, assemble.CAPTION_FONT, assemble.CAPTION_CHARS), (1, 128, 11))
        self.assertTrue(caps[0].endswith("}ONE") and caps[1].endswith("}TWO"), "each word alone")
        self.assertTrue(all(f"\\pos(540,{assemble.CAPTION_Y})" in l for l in caps), "centred across, and in the middle of the game picture")
        self.assertTrue(all("\\fad(" in l and "\\fscx70\\fscy70\\t(0," in l and l.count("\\t(") == 2 and "\\fscx100\\fscy100)}" in l for l in caps), "every word pops in, none pops out")
        self.assertFalse(any("\\c&H" in l for l in caps), "an ordinary word is the plain near-white")
        loud = [l for l in assemble.ass_file(assemble.word_times([{"start": 0.0, "end": 2.0}], ["a HUGE deal"]), []).splitlines() if ",Cap," in l]
        self.assertTrue(loud[1].endswith("\\fscx112\\fscy112)\\c&H00D7FF&}HUGE"), "a stress word is warm yellow and 12% larger")
        with mock.patch.object(assemble, "WORDS_PER_CAPTION", 3), mock.patch.object(assemble, "CAPTION_CHARS", 16):
            self.assertEqual([[w["text"] for w in g] for g in assemble.caption_groups(long)], [["DISCOVER", "THAT"], ["HARDWARE"], ["SUPERCALIFRAGILISTICEXPIALIDOCIOUS"]],
                             "the grouping still works for more than one word a caption")
        credits = [l for l in text.splitlines() if ",Credit," in l]
        self.assertEqual(len(credits), 3, "two shots in a row with the same credit share one credit: the YouTube mark's plate, its triangle, the words")
        self.assertTrue(all("0:00:03.00,0:00:11.00" in c for c in credits))
        self.assertEqual([c.rsplit("}", 1)[1] for c in credits], [assemble.CREDIT_MARK, assemble.CREDIT_PLAY, "SOURCE: IGN"], "a credit from before 0.26.1 is shown the new way")
        self.assertIn("SOURCE: @SomeOne", assemble.ass_file([], [{"start": 0.0, "end": 2.0, "credit": footage.credit("@SomeOne", "Some One")}]))
        self.assertEqual((footage.credit("", "Some One"), footage.credit("someone", "Some One"), footage.credit("", "")), ("SOURCE: Some One", "SOURCE: Some One", None),
                         "without a handle the channel's name stands in; with neither there is no credit")


Q, L = -70.0, -20.0  # quiet and loud, for made-up envelopes


def env_of(*parts: tuple[float, float]) -> list[float]:
    """A made-up loudness envelope in 10 ms steps: parts = (seconds, Q or L)."""
    return [db for seconds, db in parts for _ in range(int(round(seconds * 100)))]


def starts(words: list[dict]) -> dict[str, float]:
    return {w["text"]: w["start"] for w in words}


class WordTiming(unittest.TestCase):
    """Captions follow the voice: speech onset, real pauses tied to punctuation, length-sharing only in between."""

    SPAN = [{"start": 0.0, "end": 4.0}]

    def test_text_is_read_for_breaks_and_spoken_length(self):
        words, weights, breaks = assemble.chunk_words("It cost $13, or 6% -- they NEVER said (why)!")
        self.assertEqual(words, ["IT", "COST", "$13", "OR", "6%", "THEY", "NEVER", "SAID", "WHY"])
        self.assertEqual(breaks, [False, False, True, False, True, False, False, False, True], "a comma, a dash standing alone, a closing mark")
        self.assertEqual((assemble.spoken_letters("13"), assemble.spoken_letters("$13"), assemble.spoken_letters("6%"), assemble.spoken_letters("2026"), assemble.spoken_letters("PS6")),
                         (8, 15, 10, 20, 5), "numbers and signs count as they are said")
        self.assertEqual(weights[6] - weights[7], assemble.STRESSED + 1, "a stress word in capitals is given longer")
        self.assertEqual(assemble.chunk_words(" -- "), ([], [], []))

    def test_pauses_are_tied_to_the_punctuation(self):
        env = env_of((0.1, Q), (1.1, L), (0.3, Q), (1.4, L), (0.4, Q), (0.6, L), (0.1, Q))
        words = assemble.word_times(self.SPAN, ["one two three, four five six. seven eight"], env)
        at = starts(words)
        self.assertEqual((at["ONE"], at["FOUR"], at["SEVEN"]), (0.1, 1.5, 3.3), "the first word after each pause starts when the voice does")
        self.assertEqual(words[-1]["end"], 3.9, "the last word ends when the voice does, not at the chunk's edge")
        self.assertEqual(words[2]["end"], 1.5, "the word before a pause stays lit through it")
        self.assertTrue(1.2 > at["THREE"] > at["TWO"] > 0.1 and 2.9 > at["SIX"] > at["FIVE"] > 1.5)

    def test_fewer_pauses_than_punctuation(self):
        text = "aaa bbb, ccc ddd eee fff, ggg hhh"
        late = starts(assemble.word_times(self.SPAN, [text], env_of((3.0, L), (0.3, Q), (0.7, L))))
        self.assertEqual(late["GGG"], 3.3, "the one pause belongs to the comma its timing fits")
        self.assertLess(late["CCC"], 1.5, "the comma the voice ran through gets its share by length")
        early = starts(assemble.word_times(self.SPAN, [text], env_of((1.0, L), (0.3, Q), (2.7, L))))
        self.assertEqual(early["CCC"], 1.3)
        self.assertGreater(early["GGG"], 2.5)

    def test_the_real_take_that_ran_through_a_comma(self):
        # chunk 3 of the 2026-12-01 check track: three commas, two real pauses (0.21 s and 0.44 s), none after "crisis"
        text = ("I think they just didn't see the RAM crisis, the AI boom and all that stuff coming, and with thousands of employees "
                "and BILLIONS of dollars involved, that's a ship you can't turn around.")
        env = env_of((11.94, Q), (4.2, L), (0.21, Q), (3.38, L), (0.44, Q), (1.69, L), (0.1, Q))
        words = assemble.word_times([{"start": 11.916, "end": 21.955}], [text], env)
        at = starts(words)
        self.assertEqual((at["I"], at["THAT'S"], words[-1]["end"]), (11.94, 20.17, 21.86))
        self.assertEqual([w["text"] for w in words if w["start"] == 16.35], ["AND"], "the word after 'coming,' starts exactly when the voice comes back")
        self.assertTrue(13.2 < at["CRISIS"] < 14.2 and at["CRISIS"] < at["BOOM"] < 16.14)

    def test_more_pauses_than_punctuation(self):
        at = starts(assemble.word_times(self.SPAN, ["one two three four five six"], env_of((1.9, L), (0.2, Q), (1.9, L))))
        self.assertEqual(at["FOUR"], 2.1, "a pause with no punctuation still lands between two words")
        at = starts(assemble.word_times(self.SPAN, ["alpha beta gamma, delta epsilon zeta"], env_of((0.6, L), (0.2, Q), (1.0, L), (0.4, Q), (1.8, L))))
        self.assertEqual((at["BETA"], at["DELTA"]), (0.8, 2.2), "the comma takes the pause that fits it; the other falls where the pace says")
        words = assemble.word_times(self.SPAN, ["go now"], env_of((0.5, L), (0.2, Q), (0.5, L), (0.5, Q), (0.5, L), (0.3, Q), (1.5, L)))
        self.assertEqual([w["text"] for w in words], ["GO", "NOW"], "more pauses than gaps between words: the shortest are dropped")
        self.assertEqual((words[0]["start"], words[1]["start"], words[1]["end"]), (0.0, 1.7, 4.0), "the longest pause is the one kept")

    def test_no_pause_means_plain_sharing_by_length(self):
        text = "one two three four"
        letters = [3 + 2, 3 + 2, 5 + 2, 4 + 2 + assemble.PHRASE_END]
        for env, (a, b) in ((None, (0.0, 4.0)), (env_of((0.1, Q), (2.8, L), (1.1, Q)), (0.1, 2.9)),
                            (env_of((0.1, Q), (1.4, L), (0.1, Q), (1.3, L), (1.1, Q)), (0.1, 2.9)), (env_of((4.0, Q)), (0.0, 4.0))):
            words = assemble.word_times(self.SPAN, [text], env)
            want = [round(a + (b - a) * sum(letters[:k]) / sum(letters), 3) for k in range(4)]
            self.assertEqual([w["start"] for w in words], want, "a 100 ms gap is a consonant, not a pause; silence falls back to the chunk")
            self.assertEqual([w["end"] for w in words], want[1:] + [b])

    def test_a_click_in_a_silence_is_not_a_word(self):
        at = starts(assemble.word_times(self.SPAN, ["one two, three four"], env_of((1.0, L), (0.3, Q), (0.02, L), (0.3, Q), (1.0, L))))
        self.assertEqual(at["THREE"], 1.62)

    def test_words_never_overlap_or_leave_their_chunk(self):
        rng = random.Random(7)
        texts = ["This is a game that spent a full 13 years in development.", "Wait, what? No. Yes -- maybe, then.", "one", "a b c d e f g h i j k l",
                 "You just can't change course. What we got instead is a game built to be as AMBITIOUS as it could possibly be, because they'd assumed more."]
        for trial in range(300):
            spans, at = [], 0.0
            picked = [rng.choice(texts) for _ in range(rng.randint(1, 4))]
            for _ in picked:
                length = rng.uniform(0.3, 9.0)
                spans.append({"start": round(at, 3), "end": round(at + length, 3)})
                at += length + rng.choice((0.0, 0.25, 1.0))
            env: list[float] = []
            while len(env) < at * 100 * rng.choice((0.5, 1.0, 1.2)):  # sometimes shorter than the track
                env += [rng.choice((Q, Q, L, L, L, -34.0, -50.0, -90.0))] * rng.choice((1, 2, 5, 12, 15, 16, 30, 80, 200))
            words = assemble.word_times(spans, picked, rng.choice((env, env, env, None, [])))
            self.assertEqual(len(words), sum(len(assemble.chunk_words(t)[0]) for t in picked), "every word is timed")
            for a, b in zip(words, words[1:]):
                self.assertLessEqual(a["start"], b["start"], f"trial {trial}: words never go backwards")
                self.assertLessEqual(a["end"], b["start"] + 1e-9, f"trial {trial}: words never overlap")
            k = 0
            for span, text in zip(spans, picked):
                for _ in assemble.chunk_words(text)[0]:
                    w = words[k]
                    later = words[k + 1]["start"] if k + 1 < len(words) else span["end"]
                    self.assertTrue(span["start"] <= w["start"] <= span["end"], f"trial {trial}: {w} starts outside {span}")
                    self.assertTrue(w["start"] <= w["end"] <= max(span["end"], later), f"trial {trial}: {w} runs past its beat and the next word")
                    k += 1

    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    def test_a_real_file_is_heard_the_same_way(self):
        from .test_blip import write_wav
        with tempfile.TemporaryDirectory() as tmp:
            track = Path(tmp) / "voice.wav"
            write_wav(track, [(0.2, 0), (1.0, 0.3), (0.4, 0), (1.2, 0.3), (0.2, 0)], rate=48000)
            env = voice.envelope(track, seconds=4.0)
            self.assertEqual(len(env), 300, "the whole track, not only its first second")
            words = assemble.word_times([{"start": 0.0, "end": 3.0}], ["first part here, second part here"], env)
            self.assertAlmostEqual(words[0]["start"], 0.2, delta=0.011)
            self.assertAlmostEqual(words[3]["start"], 1.6, delta=0.011)
            self.assertAlmostEqual(words[-1]["end"], 2.8, delta=0.011)


@unittest.skipUnless(HAVE_FFMPEG and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class Rendering(unittest.TestCase):
    def test_a_short_is_rendered_upright_at_the_voice_tracks_length(self):
        from .test_blip import write_wav
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            a, b = clip(d / "a.mp4"), clip(d / "b.mp4", 2.0)  # b is shorter than its shot: its last frame is held
            write_wav(d / "voice.wav", [(5.0, 0.2)], rate=48000)
            plan = [{"start": 0.0, "end": 2.5, "file": str(a), "at": 1.0, "credit": "Footage from IGN", "missing": False},
                    {"start": 2.5, "end": 5.0, "file": str(b), "at": 0.5, "credit": None, "missing": False}]
            r = assemble.render(plan, d / "voice.wav", [{"start": 0.0, "end": 5.0}], ["it's a small test of the render"], d / "out" / "short.mp4", nvenc=False)
            self.assertEqual((r["width"], r["height"], r["encoder"], r["words"]), (1080, 1920, "x264", 7))
            self.assertAlmostEqual(r["seconds"], 5.0, delta=0.3)
            self.assertEqual([p.name for p in (d / "out").iterdir()], ["short.mp4"], "no work files left behind")
            with self.assertRaises(assemble.AssembleError) as cm:
                assemble.render([dict(plan[0], file=str(d / "gone.mp4"))], d / "voice.wav", [], [], d / "x.mp4", nvenc=False)
            self.assertIn("Shot 1 has no footage", str(cm.exception))
            with self.assertRaises(assemble.AssembleError):
                assemble.render(plan, d / "no-voice.wav", [], [], d / "x.mp4", nvenc=False)

    def test_a_voice_track_and_a_shot_plan_of_different_lengths_are_refused_not_cut_to_fit(self):
        from .test_blip import write_wav
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            a = clip(d / "a.mp4")
            write_wav(d / "voice.wav", [(5.0, 0.2)], rate=48000)  # the track was rebuilt longer than the plan it was made for
            plan = [{"start": 0.0, "end": 3.0, "file": str(a), "at": 1.0, "credit": None, "missing": False}]
            with self.assertRaises(assemble.AssembleError) as cm:
                assemble.render(plan, d / "voice.wav", [{"start": 0.0, "end": 5.0}], ["one two three"], d / "out" / "short.mp4", nvenc=False)
            self.assertEqual(str(cm.exception), "The voice track is 5.0 s but the shot plan covers 3.0 s, so they no longer fit. "
                                                "Rebuild the voice track: the shots and the video are then remade to match.")
            self.assertFalse((d / "out" / "short.mp4").exists(), "no video missing the end of the speech is ever written")
            plan[0]["end"] = 4.95  # a hair's difference is not a mismatch
            self.assertAlmostEqual(assemble.render(plan, d / "voice.wav", [{"start": 0.0, "end": 5.0}], ["one two three"], d / "out" / "short.mp4", nvenc=False)["seconds"], 4.95, delta=0.3)


class FinalStages(Harness):
    """An engine with the real Master, Shot plan, Footage and Assemble (a fake planner and fake sources)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clip = clip(Path(self.tmp.name) / "trailer.mp4", 12.0)
        self.finds: list = []
        real = {"master": real_master, "shots": shots_worker(fake_planner), "footage": footage_worker(lambda game, need, log: self.finder(game, need, log), lambda game, plan, sources, log: {"wants": None, "cost": 0.0}), "assemble": real_assemble}
        self._stages = [replace(s, work=real[s.key]) if s.key in real else s for s in instrumented_stages(Gauge(), seconds=0.01)]
        super().setUp()

    def engine(self, **kw):  # the Harness makes its engine through this
        kw["stages"] = self._stages
        return super().engine(**kw)

    def finder(self, game, need, log):
        self.finds.append((game, round(need, 1)))
        log("Fetched: Test Trailer (Test Channel, 12 s)")
        return {"cost": 0.002, "sources": [{"file": str(self.clip), "label": "Test Trailer · Test Channel", "credit": "Footage from Test Channel",
                                           "seconds": 12.0, "cuts": [], "trailer": False}]}

    def at_review(self, e=None) -> int:
        """A voiced job run all the way to Review."""
        e = e or self.eng
        quiet(e)
        e.set_folders(finished=str(Path(self.tmp.name) / "Finished"))
        jid = seed_voiced_job(e, self.dir)
        e.set_running(True)
        self.reviewed(jid)
        return jid

    def reviewed(self, jid: int) -> dict:
        e = self.eng
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 8 or jobs_by(e)[jid]["status"] == "stuck", timeout=120, msg="job at Review")
        self.assertEqual((jobs_by(e)[jid]["status"], jobs_by(e)[jid]["note"]), ("waiting", ""))
        return e.job_detail(jid)

    @staticmethod
    def lines(e, jid):
        return [h["text"] for h in e.job_detail(jid)["history"]]


class LongVoice(FakeVoice):
    """A regenerated take that is real audio and much longer than the take it replaces."""

    def generate(self, text, dest):
        self.made.append(text)
        tone(dest, 3.0, 0.3)


@unittest.skipUnless(HAVE_FFMPEG and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class VoiceChangedAfterTheShotPlan(FinalStages):
    """Rebuilding the voice track once shots exist sends the job back to Shot plan: nothing stale is ever approved."""

    CHANGED = "Voice changed: shots and video will be remade"

    def rebuild(self, jid: int) -> None:
        e = self.eng
        e.voice_service = LongVoice()
        e.job_action(jid, "regen_chunk", 0)
        wait_until(lambda: e.job_detail(jid)["chunks"][0]["take"] == 2 and e.job_detail(jid)["chunks"][0]["status"] == "ready", msg="take 2")
        self.assertTrue(e.job_detail(jid)["master"]["stale"])
        e.job_action(jid, "remaster")
        wait_until(lambda: not e.job_detail(jid)["master"]["building"], timeout=30, msg="track rebuilt")

    def test_at_review_the_old_video_can_no_longer_be_approved_and_a_new_one_is_made(self):
        e = self.eng
        jid = self.at_review()
        old = e.job_detail(jid)
        e.set_running(False)
        self.rebuild(jid)
        d = e.job_detail(jid)
        self.assertEqual((d["job"]["stage"], d["job"]["status"], d["shots"], d["video"]), (5, "queued", [], None))
        self.assertEqual(self.lines(e, jid)[-2:], [f"Voice track rebuilt: {d['master']['lufs']} LUFS, peak {d['master']['peak']} dB, {d['master']['seconds']} s", self.CHANGED])
        self.assertGreater(d["master"]["seconds"], old["master"]["seconds"] + 1.5)
        with self.assertRaises(ApiError) as cm:
            e.job_action(jid, "approve")
        self.assertEqual(cm.exception.status, 409)
        time.sleep(0.3)
        self.assertEqual(jobs_by(e)[jid]["status"], "queued", "nothing is remade until Start is on")
        e.set_running(True)
        d = self.reviewed(jid)
        self.assertEqual(d["shots"][-1]["end"], d["master"]["seconds"], "the new shots cover the new track")
        self.assertAlmostEqual(d["video"]["seconds"], d["master"]["seconds"], delta=0.4)
        e.job_action(jid, "approve")
        saved = Path(e.job_detail(jid)["video"]["saved"])
        self.assertAlmostEqual(assemble.probe(saved)["seconds"], d["master"]["seconds"], delta=0.4, msg="what is saved holds the new take, all of it")

    def test_a_job_stuck_at_footage_goes_back_too_and_the_video_holds_all_of_the_speech(self):
        e = self.eng
        real, failed = self.finder, []

        def finder(game, need, log):
            if not failed:
                failed.append(1)
                raise footage.FootageError("No official footage was found.", retry=False)  # as the real search says it: only the user can cure it
            return real(game, need, log)

        self.finder = finder
        quiet(e)
        jid = seed_voiced_job(e, self.dir)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", timeout=60, msg="stuck at Footage")
        self.assertEqual(jobs_by(e)[jid]["stage"], 6)
        self.rebuild(jid)
        d = self.reviewed(jid)  # no Retry needed: the job was put back in the queue at Shot plan
        self.assertIn(self.CHANGED, self.lines(e, jid))
        self.assertEqual(d["shots"][-1]["end"], d["master"]["seconds"])
        self.assertAlmostEqual(d["video"]["seconds"], d["master"]["seconds"], delta=0.4)

    def test_rebuild_is_refused_while_a_later_stage_is_working_or_after_approval(self):
        e = self.eng
        quiet(e)
        jid = seed_voiced_job(e, self.dir)
        self.assertIsNotNone(e.build_master(jid))
        for stage, name in ((5, "Shot plan"), (6, "Footage"), (7, "Assemble")):
            for running, why in ((True, f"{name} is working on this job right now. Rebuild the voice track when it has finished."),
                                 (False, f"{name} is paused part way through this job. Press Start to let it finish, then rebuild the voice track.")):
                with e.cond:
                    e.store.update_job(jid, stage=stage, status="working")  # as it is while a worker is on the job, running or parked by Stop
                    e.running = running
                with self.assertRaises(ApiError) as cm:
                    e.job_action(jid, "remaster")
                self.assertEqual((cm.exception.status, cm.exception.message), (409, why))
        with e.cond:
            e.store.update_job(jid, stage=8, status="done")
        with self.assertRaises(ApiError) as cm:
            e.job_action(jid, "remaster")
        self.assertEqual((cm.exception.status, cm.exception.message), (409, "This Short is already approved and saved, so its voice track is not rebuilt."))
        self.assertNotIn("Voice track rebuild requested", self.lines(e, jid))

    def test_while_the_track_is_being_rebuilt_the_job_is_neither_approved_nor_started(self):
        e = self.eng
        quiet(e)
        jid = seed_voiced_job(e, self.dir)
        self.assertIsNotNone(e.build_master(jid))
        with e.cond:
            e.store.update_job(jid, stage=8, status="waiting", video={"file": "video/x.mp4", "seconds": 1.0, "encoder": "x264", "saved": ""})
            e._remastering.add(jid)  # as it is from the click until the rebuild thread has finished
        with self.assertRaises(ApiError) as cm:
            e.job_action(jid, "approve")
        self.assertEqual((cm.exception.status, cm.exception.message), (409, "The voice track is being rebuilt. Approve when it has finished."))
        with e.cond:
            e.store.update_job(jid, stage=5, status="queued")
        e.set_running(True)
        time.sleep(0.4)
        self.assertEqual(jobs_by(e)[jid]["status"], "queued", "no later stage starts on a track that is about to change")
        with e.cond:
            e._remastering.discard(jid)
            e._changed()
        wait_until(lambda: jobs_by(e)[jid]["status"] != "queued", msg="the job to start once the rebuild is over")


@unittest.skipUnless(HAVE_FFMPEG and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class MissingFiles(FinalStages):
    def test_a_shot_whose_footage_file_has_gone_is_sent_back_through_footage_by_itself(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        gone = str(Path(self.tmp.name) / "gone.mp4")
        with e.cond:
            plan = e.store.job(jid)["shots"]
            plan[1]["file"] = gone  # the downloaded trailer was deleted after Footage placed it
            e.store.update_job(jid, stage=7, status="queued", shots=plan, video=None)
        finds = len(self.finds)
        e.set_running(True)
        d = self.reviewed(jid)  # nobody presses anything: Assemble cannot make footage appear, Footage can
        self.assertIn("Assemble failed: a shot has no footage, so the job goes back through Footage by itself", self.lines(e, jid))
        self.assertEqual(len(self.finds), finds + 1, "Footage ran again")
        self.assertTrue(all(s["file"] == str(self.clip) and not s["missing"] for s in d["shots"]))

    def test_when_footage_cannot_cure_it_the_job_sticks_and_retry_sends_it_back_as_before(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        gone = str(Path(self.tmp.name) / "gone.mp4")
        with e.cond:
            plan = e.store.job(jid)["shots"]
            plan[1]["file"] = gone
            # Assemble has already sent this job back once (`bounced`), and still finds the shot without footage.
            e.store.update_job(jid, stage=7, status="queued", shots=plan, video=None, tries={"stage": 7, "failed": 0, "bounced": 1})
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["status"] == "stuck", timeout=30, msg="stuck at Assemble")
        e.set_running(False)
        self.assertEqual((jobs_by(e)[jid]["stage"], jobs_by(e)[jid]["note"]), (7, "Shot 2 has no footage. Press Retry: the job goes back through Footage to find it again."))
        self.assertEqual([s["missing"] for s in e.job_detail(jid)["shots"]], [False, True] + [False] * (len(plan) - 2))
        finds = len(self.finds)
        e.job_action(jid, "retry")
        self.assertEqual((jobs_by(e)[jid]["stage"], jobs_by(e)[jid]["status"]), (6, "queued"), "Retry does what the note says")
        self.assertIn("Retry requested: a shot has no footage, so the job goes back through Footage", self.lines(e, jid))
        e.set_running(True)
        d = self.reviewed(jid)
        self.assertEqual(len(self.finds), finds + 1, "Footage ran again")
        self.assertTrue(all(s["file"] == str(self.clip) and not s["missing"] for s in d["shots"]))

    def test_approving_a_job_whose_rendered_file_has_gone_renders_it_again(self):
        e = self.eng
        jid = self.at_review()
        video = Path(self.dir) / "video" / f"job{jid}" / "short.mp4"
        video.unlink()
        with self.assertRaises(ApiError) as cm:
            e.job_action(jid, "approve")
        self.assertEqual((cm.exception.status, cm.exception.message), (409, "The rendered video was missing, so it is being rendered again."))
        self.assertIn("The rendered video was missing, so it will be rendered again", self.lines(e, jid))
        self.reviewed(jid)
        self.assertTrue(video.is_file())
        e.set_running(False)
        video.unlink()
        with self.assertRaises(ApiError) as cm:
            e.job_action(jid, "approve")
        self.assertEqual(cm.exception.message, "The rendered video was missing, so it is queued to be rendered again. Press Start to run it.")
        d = e.job_detail(jid)
        self.assertEqual((d["job"]["stage"], d["job"]["status"], d["video"]), (7, "queued", None))
        self.assertEqual(list((Path(self.tmp.name) / "Finished").glob("*")), [], "nothing was saved")
        e.set_running(True)
        self.reviewed(jid)
        e.job_action(jid, "approve")
        self.assertEqual(jobs_by(e)[jid]["status"], "done")


@unittest.skipUnless(HAVE_FFMPEG and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class LastThreeStages(FinalStages):
    """A voiced job goes through real Master, Shot plan, Footage and Assemble (with a fake planner and fake sources)."""

    def test_a_voiced_job_becomes_a_finished_short_waiting_for_review(self):
        e = self.eng
        quiet(e)
        e.set_folders(finished=str(Path(self.tmp.name) / "Finished"))
        jid = seed_voiced_job(e, self.dir)
        e.set_running(True)
        wait_until(lambda: jobs_by(e)[jid]["stage"] == 8 or jobs_by(e)[jid]["status"] == "stuck", timeout=120, msg="job at Review")
        self.assertEqual((jobs_by(e)[jid]["status"], jobs_by(e)[jid]["note"]), ("waiting", ""))
        d = e.job_detail(jid)
        self.assertEqual(self.finds[0][0], "Test Game")
        self.assertTrue(all(s["credit"] == "Footage from Test Channel" and not s["missing"] for s in d["shots"]))
        self.assertEqual(d["shots"][-1]["end"], d["master"]["seconds"])
        self.assertAlmostEqual(d["video"]["seconds"], d["master"]["seconds"], delta=0.4)
        self.assertEqual(d["cost"], 0.003, "the plan and the footage pick are both charged to the job")
        self.assertEqual(d["video"]["saved"], "", "nothing reaches the finished folder before it is approved")
        self.assertEqual(list((Path(self.tmp.name) / "Finished").iterdir()), [])
        lines = [h["text"] for h in d["history"]]
        self.assertTrue(any(l.startswith("Shot plan by ") for l in lines) and any(l.startswith("Rendered ") for l in lines))

        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", f"/api/jobs/{jid}/video?token=secret", headers={"Range": "bytes=0-99"})
        r = conn.getresponse()
        body = r.read()
        conn.close()
        self.assertEqual((r.status, r.getheader("Content-Type"), len(body)), (206, "video/mp4", 100))
        self.assertTrue(r.getheader("Content-Range").startswith("bytes 0-99/"))

        e.job_action(jid, "approve")
        d = e.job_detail(jid)
        saved = Path(d["video"]["saved"])
        self.assertTrue(saved.is_file() and saved.parent.name == "Finished" and saved.name.endswith(f"job {jid} - Voiced.mp4"))
        self.assertEqual((d["job"]["status"], d["history"][-1]["text"]), ("done", f"Approved. Saved to {saved}"))
        self.assertEqual(e.state()["today"]["finished"], 1)

        e.job_action(jid, "remove")
        self.assertFalse((Path(self.dir) / "video" / f"job{jid}").exists())
        self.assertTrue(saved.is_file(), "removing the job keeps the copy in the finished folder")

    def test_folders_must_be_full_paths(self):
        self.assertEqual(self.call("POST", "/api/settings", {"library_dir": "relative/folder"})[0], 400)
        lib = str(Path(self.tmp.name) / "Lib")
        self.assertEqual(self.call("POST", "/api/settings", {"library_dir": lib})[1]["folders"]["library"], lib)
        self.assertTrue(Path(lib).is_dir())


class Layout(unittest.TestCase):
    def test_the_band_takes_the_bottom_and_the_picture_the_rest(self):
        f = assemble.frame_filter(3, band=300)
        self.assertIn("scale=1080:1620:force_original_aspect_ratio=increase", f)
        self.assertIn("crop=1080:1620", f)
        self.assertIn("scale=1080:300", f)
        self.assertIn("boxblur", f)
        self.assertIn("drawbox=x=0:y=1617:w=1080:h=6", f, "a thin dark line where picture meets band")
        self.assertTrue(all(pad in f for pad in ("[g3]", "[b3]", "[gg3]", "[bb3]")), "pad names carry the shot number")

    def test_no_band_is_the_plain_full_height_crop(self):
        self.assertEqual(assemble.frame_filter(0, band=0), "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920")

    def test_captions_sit_in_the_middle_of_the_game_picture(self):
        self.assertEqual(assemble.CAPTION_Y, (assemble.HEIGHT - assemble.BAND_HEIGHT) // 2 + assemble.CAPTION_BELOW)
        self.assertEqual(assemble.CAPTION_Y, 1210, "with the 300 px band: 400 px under the middle of the game picture")
        self.assertLess(assemble.CAPTION_Y + assemble.CAPTION_FONT, assemble.HEIGHT - assemble.BAND_HEIGHT, "well out of the band")
