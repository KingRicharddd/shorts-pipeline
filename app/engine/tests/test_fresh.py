"""Footage stays fresh: a stretch is shown again only when nothing unshown is left, then the one shown longest ago,
and footage cut too fast to fill REPEAT_AFTER seconds gets one more source."""
from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from engine import footage


def fast(seconds: float = 40.0, long_runs: tuple[float, ...] = (5.0, 15.0, 25.0, 33.0)) -> dict:
    """A source cut every second, except for a 2.5 s clear run at each of `long_runs`."""
    cuts = sorted({float(k) for k in range(1, int(seconds)) if not any(a < k < a + 2.5 for a in long_runs)} | {a + 2.5 for a in long_runs})
    return {"file": "fast.mp4", "label": "Fast", "credit": None, "seconds": seconds, "cuts": cuts, "trailer": False, "dark": []}


def shots(n: int, each: float = 2.0) -> list[dict]:
    return [{"start": i * each, "end": (i + 1) * each} for i in range(n)]


class Placing(unittest.TestCase):
    def test_reuse_goes_round_every_stretch_before_any_comes_back(self):
        src = fast()
        self.assertEqual(len(footage.seats(src, 2.0)), 4)
        got = footage.fill(shots(12), [src])
        at = [s["at"] for s in got]
        self.assertFalse(any(s["missing"] for s in got))
        self.assertEqual(len(set(at[:4])), 4, "four different stretches first")
        for k in (4, 8):
            self.assertEqual(sorted(at[k:k + 4]), sorted(at[:4]), "then each once more before any a third time")
        self.assertTrue(all(at[i] != at[i + 1] for i in range(11)), "never the same stretch twice in a row")
        gaps = [got[j]["start"] - got[i]["start"] for i in range(12) for j in range(i + 1, 12) if at[i] == at[j]]
        self.assertGreaterEqual(min(gaps), 8.0, "4 stretches of 2 s: a repeat is 8 s away, the most this footage allows")

    def test_enough_footage_never_repeats_and_repeats_are_counted(self):
        slow = {"file": "slow.mp4", "label": "Slow", "credit": None, "seconds": 120.0, "cuts": [], "trailer": False, "dark": []}
        got = footage.fill(shots(30), [slow])
        self.assertEqual(footage.repeats(got), 0)
        self.assertGreater(footage.repeats(footage.fill(shots(12), [fast()])), 0)

    def test_matched_shots_are_part_of_what_was_shown(self):
        src = fast()
        wants = [[{"source": 0, "at": 16.0, "fit": 3, "what": "x"}]] + [[] for _ in range(4)]
        got = footage.fill(shots(5), [src], wants)
        self.assertTrue(15.0 <= got[0]["at"] <= 16.0 <= got[0]["at"] + 2.0, "the wish is granted")
        self.assertEqual(len({round(s["at"]) for s in got[:4]}), 4, "the other three go to the three stretches the wish left")
        self.assertNotEqual(got[4]["at"], got[3]["at"])


class OneMoreSource(unittest.TestCase):
    def found(self, cuts, need=60.0):
        said: list[str] = []
        results = [{"id": i, "title": f"Game trailer {i}", "channel": "Maker", "seconds": 60} for i in ("a1", "b2", "c3", "d4")]
        with mock.patch.object(footage, "search", lambda q, count=8: [dict(r) for r in results]),                 mock.patch.object(footage, "choose", lambda game, res, model, count=2, kind="game": {"picks": [dict(r, trailer=True) for r in res][:count], "cost": 0.0}),                 mock.patch.object(footage, "download", side_effect=lambda i, cache: Path(f"{i}.mp4")),                 mock.patch.object(footage, "seconds_of", return_value=40.0), mock.patch.object(footage, "scene_cuts", return_value=cuts),                 mock.patch.object(footage, "black_bars", return_value=None), mock.patch.object(footage, "dark_spans", return_value=[]):
            got = footage.find_sources("Subject", need, said.append, library=None, cache=Path("no-such-folder"), model="m")
        return got, said

    def test_fast_cut_footage_gets_a_third_source_and_no_more(self):
        got, said = self.found(fast()["cuts"])
        self.assertEqual((len(got["sources"]), got["downloads"]), (3, 3))
        self.assertTrue(any("cut too fast" in t for t in said))

    def test_footage_with_room_keeps_to_two(self):
        got, said = self.found([])
        self.assertEqual(got["downloads"], 2)
        self.assertFalse(any("cut too fast" in t for t in said))
