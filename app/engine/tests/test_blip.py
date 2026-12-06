"""The opening blip: the voice starts every take with a short burst, a gap, then the first word. Detect it and cut it.

The envelopes below are the real first 700 ms of the six takes the rule was built from (2026-12-01), in dBFS per 10 ms.
The file tests build their own audio and need ffmpeg; they are skipped without it. No credits are spent.
"""
from __future__ import annotations

import math
import shutil
import struct
import tempfile
import unittest
import wave
from pathlib import Path

from engine import voice

from .helpers import FakeVoice

REAL = {
    "chunk 1": ([-90, -77, -71, -67, -25, -20, -20, -24, -24, -23, -29, -35, -44, -50, -56, -60, -55, -61, -73, -79,
                 -84, -82, -77, -76, -76, -72, -72, -70, -72, -75, -76, -75, -72, -70, -69, -67, -68, -67, -67, -69,
                 -64, -45, -21, -18, -18, -15, -15, -16, -20, -19, -21, -20, -18, -17, -20, -21, -21, -23, -25, -28], 390),
    "chunk 2": ([-90, -71, -64, -60, -23, -20, -20, -20, -20, -22, -21, -24, -26, -28, -38, -50, -52, -53, -58, -60,
                 -61, -60, -60, -62, -62, -67, -67, -65, -64, -68, -65, -67, -71, -73, -70, -71, -73, -71, -59, -70,
                 -64, -62, -62, -64, -70, -72, -66, -67, -63, -65, -54, -48, -42, -24, -13, -12, -17, -21, -20, -21], 500),
    "chunk 3": ([-90, -86, -79, -77, -30, -23, -22, -22, -23, -25, -26, -28, -30, -38, -48, -52, -54, -57, -62, -64,
                 -68, -72, -72, -83, -88, -78, -65, -66, -72, -72, -71, -72, -68, -52, -47, -37, -52, -57, -55, -23,
                 -15, -21, -18, -22, -20, -19, -20, -21, -24, -30, -32, -29, -32, -30, -31, -30, -29, -27, -27, -17], 360),
    "chunk 4": ([-90, -84, -76, -73, -27, -23, -24, -23, -26, -31, -30, -32, -37, -36, -37, -49, -59, -67, -66, -65,
                 -69, -71, -70, -68, -72, -73, -70, -68, -69, -70, -69, -69, -70, -68, -70, -69, -71, -71, -62, -43,
                 -19, -15, -15, -16, -16, -17, -16, -17, -17, -19, -20, -21, -22, -23, -24, -25, -25, -22, -24, -22], 370),
    "chunk 5": ([-90, -84, -77, -75, -28, -21, -25, -22, -26, -30, -41, -44, -49, -54, -55, -57, -57, -61, -73, -74,
                 -74, -73, -74, -73, -76, -75, -72, -66, -57, -55, -55, -57, -48, -47, -57, -63, -61, -62, -67, -69,
                 -66, -63, -55, -52, -46, -39, -33, -30, -20, -17, -16, -17, -18, -20, -17, -18, -19, -19, -19, -20], 420),
    "first test": ([-90, -72, -65, -63, -29, -21, -21, -22, -22, -21, -22, -23, -26, -34, -41, -52, -54, -57, -63, -68,
                    -71, -73, -73, -72, -79, -71, -63, -61, -68, -84, -76, -59, -60, -70, -60, -63, -63, -60, -58, -60,
                    -29, -16, -13, -16, -20, -22, -22, -21, -22, -18, -16, -17, -17, -19, -21, -28, -32, -32, -28, -27], 370),
}

Q, L = -70.0, -20.0  # quiet and loud, for made-up envelopes


class FindingTheBlip(unittest.TestCase):
    def test_all_six_real_takes_are_cut_just_before_the_first_word(self):
        for name, (env, cut) in REAL.items():
            self.assertEqual(voice.find_blip([float(x) for x in env]), cut, name)

    def test_a_take_that_opens_straight_into_speech_is_left_alone(self):
        self.assertIsNone(voice.find_blip([Q] * 4 + [L] * 100), "speech that never stops is not a blip")
        self.assertIsNone(voice.find_blip([Q] * 4 + [L] * 40 + [Q] * 30 + [L] * 40), "a first sound longer than 250 ms is a word")

    def test_no_gap_or_a_late_start_or_silence_is_left_alone(self):
        self.assertIsNone(voice.find_blip([Q] * 4 + [L] * 8 + [Q] * 6 + [L] * 60), "a 60 ms gap is too short to be sure")
        self.assertIsNone(voice.find_blip([Q] * 30 + [L] * 8 + [Q] * 30 + [L] * 60), "a burst that starts after 150 ms is not the blip")
        self.assertIsNone(voice.find_blip([Q] * 120), "silence")
        self.assertIsNone(voice.find_blip([Q] * 4 + [L] * 8 + [Q] * 100), "a burst with no speech after it")
        self.assertIsNone(voice.find_blip([]))

    def test_one_stray_loud_step_in_the_gap_is_not_taken_for_speech(self):
        env = [Q] * 4 + [L] * 10 + [Q] * 15 + [-37.0] + [Q] * 8 + [L] * 60
        self.assertEqual(voice.find_blip(env), 380 - voice.LEAD_IN_MS)


def write_wav(path: Path, parts: list[tuple[float, float]], rate: int = 24000) -> None:
    """parts = [(seconds, amplitude 0..1)], each a 220 Hz tone (amplitude 0 = silence)."""
    frames = bytearray()
    n = 0
    for seconds, amp in parts:
        for _ in range(int(seconds * rate)):
            frames += struct.pack("<h", int(amp * 30000 * math.sin(2 * math.pi * 220 * n / rate)))
            n += 1
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class CuttingTheBlip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_the_blip_is_cut_and_the_original_is_kept(self):
        src = self.dir / "chunk01_take1.mp3"  # named like a real take; the content is WAV, which ffmpeg reads by content
        write_wav(src, [(0.04, 0), (0.10, 0.3), (0.26, 0), (1.0, 0.3)])
        before = src.read_bytes()
        out, cut = voice.cut_blip(src)
        self.assertEqual((out.name, cut), ("chunk01_take1.wav", 370))
        self.assertEqual(src.read_bytes(), before, "the original take is never changed")
        self.assertAlmostEqual(voice.audio_seconds(out), 1.40 - 0.37, delta=0.02)
        env = voice.envelope(out, 0.2)
        self.assertLess(max(env[:2]), voice.QUIET_DB, "it opens on a short quiet lead-in")
        self.assertGreater(env[4], voice.LOUD_DB, "then the speech")
        self.assertIsNone(voice.find_blip(voice.envelope(out)), "nothing left to cut on a second pass")

    def test_a_clean_take_is_not_touched(self):
        src = self.dir / "clean.mp3"
        write_wav(src, [(0.04, 0), (1.2, 0.3)])
        self.assertEqual(voice.cut_blip(src), (src, 0))
        self.assertFalse(src.with_suffix(".wav").exists())

    def test_unreadable_audio_is_left_alone_and_reported_as_unchecked(self):
        src = self.dir / "junk.mp3"
        src.write_bytes(b"not audio at all")
        self.assertEqual(voice.cut_blip(src), (src, None))

    def test_a_purchased_take_comes_back_trimmed_and_measured_after_the_cut(self):
        class Blippy(FakeVoice):
            trim_blip = True

            def generate(self, text, dest):
                self.made.append(text)
                dest.parent.mkdir(parents=True, exist_ok=True)
                write_wav(dest, [(0.04, 0), (0.10, 0.3), (0.26, 0), (3.0, 0.3)])

        dest = self.dir / "audio" / "chunk01_take1.mp3"
        r = voice.take(Blippy(), "one two three four five six", dest, lambda price: None)
        self.assertEqual((r["file"].name, r["trimmed"], r["note"]), ("chunk01_take1.wav", 370, ""))
        self.assertAlmostEqual(r["seconds"], 3.40 - 0.37, delta=0.02)
        self.assertTrue(dest.is_file() and r["file"].is_file())
