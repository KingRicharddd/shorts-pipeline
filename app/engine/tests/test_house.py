"""The owner's values outlive an update: a filled house.json is kept in the data folder, and that copy then wins (engine/house.py)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

from engine import house

MINE = {"owner": "Sam", "brand": "Sam Plays", "higgsfield_voice": {"id": "abc123", "name": "Sam"}, "cover": {"brush_font": "Sam-Brush.otf", "accent": "0x112233"}}


class KeptAcrossUpdates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.app, self.data = root / "resources" / "engine", root / "data"
        self.app.mkdir(parents=True)
        (root / "resources" / "fonts").mkdir()
        (root / "resources" / "fonts" / "Sam-Brush.otf").write_bytes(b"font")
        for name, now in (("FILE", self.app / "house.json"), ("_house", None)):
            self.addCleanup(setattr, house, name, getattr(house, name))
            setattr(house, name, now)
        argv = sys.argv
        self.addCleanup(setattr, sys, "argv", argv)
        sys.argv = ["engine", "--port", "0", "--data", str(self.data)]

    def bundled(self, values) -> None:
        house.FILE.write_text(json.dumps(values), encoding="utf-8")
        house._house = None

    def test_a_filled_house_is_copied_to_the_data_folder_with_its_font(self):
        self.bundled(MINE)
        self.assertEqual(house.get()["brand"], "Sam Plays")
        kept = json.loads((self.data / "house.json").read_text(encoding="utf-8"))
        self.assertEqual((kept["owner"], kept["higgsfield_voice"]["id"], kept["cover"]["accent"]), ("Sam", "abc123", "0x112233"))
        self.assertEqual(((self.data / "fonts" / "Sam-Brush.otf").read_bytes(), house.fonts_dir()), (b"font", self.data / "fonts"))

    def test_after_an_update_to_the_plain_build_the_kept_copy_still_counts(self):
        self.bundled(MINE)
        house.get()
        self.bundled({})                                   # the update: a blank house.json beside the engine
        got = house.get()
        self.assertEqual((got["owner"], got["brand"], got["higgsfield_voice"]["id"], got["cover"]["brush_font"]), ("Sam", "Sam Plays", "abc123", "Sam-Brush.otf"))

    def test_a_blank_house_keeps_nothing_and_nothing_is_kept_outside_an_engine(self):
        self.bundled({})
        self.assertEqual(house.get(), house._merged(None))
        self.assertFalse((self.data / "house.json").exists())
        sys.argv = ["python", "-m", "unittest"]
        self.bundled(MINE)
        self.assertEqual((house.get()["owner"], house.data_dir(), house.fonts_dir(), self.data.exists()), ("Sam", None, None, False))


if __name__ == "__main__":
    unittest.main()
