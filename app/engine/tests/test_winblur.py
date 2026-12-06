import subprocess
import sys
import unittest

from engine import winblur


class WinBlur(unittest.TestCase):
    def run_it(self, *args: str) -> int:
        return subprocess.run([sys.executable, "-m", "engine.winblur", *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=20).returncode

    def test_bad_arguments_are_refused(self):
        self.assertEqual(self.run_it(), 2)
        self.assertEqual(self.run_it("not-a-number"), 2)
        self.assertEqual(self.run_it("123", "sparkles"), 2)

    def test_a_handle_that_is_not_a_window_fails_cleanly(self):
        self.assertFalse(winblur.apply(0, "acrylic"))
        self.assertEqual(self.run_it("0"), 1)

    def test_the_tint_is_see_through_but_not_fully(self):
        alpha = winblur.TINT >> 24
        self.assertTrue(0 < alpha < 255, "acrylic shows nothing with a zero alpha, and no blur with a solid one")


if __name__ == "__main__":
    unittest.main()
