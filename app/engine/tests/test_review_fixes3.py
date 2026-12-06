"""The editor review of 2026-12-01: one test per defect found, each of which failed before its fix.

Nothing here reaches a paid or outside service. The render, mix and measuring tests build their own clips and sounds
and need ffmpeg.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from engine import assemble, edit, footage, places, procs, sfx
from engine.errors import ApiError
from engine.voice import envelope

from . import test_editor
from .helpers import wait_until
from .test_blip import write_wav
from .test_editor import HAVE, burst
from .test_final import clip

LONG = "a folder with a long name, like a sound pack's"   # 46 characters: three deep is a path of about 200


def noise(path: Path, seconds: float = 8.0) -> Path:
    """A long loud sound: pink noise near full scale."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"anoisesrc=color=pink:d={seconds}:a=0.9", str(path)], check=True, stdin=subprocess.DEVNULL)
    return path


def shots_of(n: int, each: float, file: Path) -> list[dict]:
    return [{"start": round(i * each, 3), "end": round((i + 1) * each, 3), "file": str(file), "at": 1.0 + (i % 8) * 0.5, "credit": None, "missing": False, "crop": "640:300:0:30"}
            for i in range(n)]


@unittest.skipUnless(HAVE, "needs ffmpeg and ffprobe")
class ALongShortRenders(unittest.TestCase):
    """1. The filter graphs go to ffmpeg in files. On its command line they passed what Windows allows (32,767
    characters) at about 56 shots, or at 33 shots with a dozen zooms, and the render died before ffmpeg started."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        deep = self.d / LONG / LONG / LONG   # real packs and libraries sit this deep
        self.src = clip(deep / "trailer one - official gameplay.mp4", 6.0)
        self.hit = dict(sfx.measure_file(burst(deep / "hit.wav")), path=deep / "hit.wav", category="Pops")
        self.whooshes = [dict(sfx.measure_file(burst(deep / f"whoosh{k}.wav", seconds=0.2)), path=deep / f"whoosh{k}.wav", category="Whooshes") for k in (1, 2)]
        write_wav(deep / "song.wav", [(3.0, 0.3)], rate=48000)
        self.track = {"path": deep / "song.wav", "seconds": 3.0}
        self.commands: list[int] = []

    def render(self, n: int, each: float, zooms: int, sounds: int, music: bool, whoosh: bool, text: str = "one two three") -> dict:
        d = self.d
        seconds = round(n * each, 3)
        write_wav(d / "voice.wav", [(seconds, 0.355)], rate=48000)
        plan = edit.clean({
            "sounds": [{"id": f"s{k}", "sound": "hit", "t": round(0.3 + k * (seconds - 1) / max(sounds, 1), 3), "align": "onset", "gain_db": 0, "max_s": None} for k in range(sounds)],
            "zooms": [{"id": f"z{k}", "t0": round(k * (seconds / zooms) + 0.1, 3), "t1": round(k * (seconds / zooms) + 0.1 + each, 3), "amount": 1.3, "x": 0.2, "y": 0.8,
                       "move": ("punch", "hold", "push")[k % 3]} for k in range(zooms)],   # each one as long as a shot, so it lies across two
            "music": {"track": "song" if music else None, "gain_db": 0, "start": 0.5, "fade_in": 0.5, "fade_out": 1.5}, "whoosh_on_cuts": whoosh},
            seconds, lambda sid: True, lambda tid: 3.0)
        real = procs.run

        def counted(args, **kw):
            self.commands.append(len(subprocess.list2cmdline(args)))
            return real(args, **kw)

        with mock.patch.object(procs, "run", counted):
            return assemble.render(shots_of(n, each, self.src), d / "voice.wav", [{"start": 0.0, "end": seconds}], [text], d / "out" / "short.mp4",
                                   plan=plan, kit={"sounds": {"hit": self.hit}, "whooshes": self.whooshes, "track": self.track}, plate=d / "out" / "plate.mp4")

    def test_ninety_shots_thirty_zooms_twenty_sounds_music_and_a_whoosh_on_every_cut(self):
        self.assertGreater(len(str(self.src)), 180, "the footage and sounds have paths as long as real ones")
        r = self.render(90, 0.5, zooms=30, sounds=20, music=True, whoosh=True)
        self.assertEqual((r["width"], r["height"], r["plate"], len(r["cuts"])), (1080, 1920, True, 90))
        self.assertAlmostEqual(r["seconds"], 45.0, delta=0.1)
        self.assertEqual((r["audio"]["sounds"], r["audio"]["music"]), (20 + 89, True), "every placed sound and a whoosh on each of the 89 cuts is in the mix")
        self.assertLessEqual(r["audio"]["lufs"], assemble.MIX_CEILING)
        self.assertLess(max(self.commands), 32767, "Windows starts no command longer than this")
        self.assertLess(max(self.commands), 90 * (len(str(self.src)) + 40) + 2000, f"what is left is the input list, about 30 characters and its path a shot: {max(self.commands)}")
        self.assertEqual(sorted(p.name for p in (self.d / "out").iterdir()), ["plate.mp4", "short.mp4"], "the graph files go with the work folder")

    def test_thirty_three_shots_with_twelve_zooms_and_numbers_in_the_captions(self):
        r = self.render(33, 0.5, zooms=12, sounds=0, music=False, whoosh=False, text="It costs $9.99, up 3.5 points or 50% in 4K, version 1.0.")
        self.assertEqual((r["plate"], len(r["cuts"]), r["audio"]), (True, 33, None))
        self.assertAlmostEqual(r["seconds"], 16.5, delta=0.1)
        self.assertEqual([w["text"] for w in r["captions"]], ["IT", "COSTS", "$9.99", "UP", "3.5", "POINTS", "OR", "50%", "IN", "4K", "VERSION", "1.0"],
                         "and the captions keep the point in a number and in a price")

    def test_the_graph_is_handed_over_by_file_and_a_repeated_sound_is_opened_once(self):
        placed = [{"path": Path("w1.wav"), "head": 0.0, "stop": 0.5, "begin": 1.0 + k, "gain": -12.0, "cut_tail": False, "soft_head": False} for k in range(3)]
        placed.insert(1, {"path": Path("hit.wav"), "head": 0.0, "stop": 0.4, "begin": 1.5, "gain": 0.0, "cut_tail": False, "soft_head": False})
        inputs, g = assemble.audio_graph(placed, 10.0, {"path": Path("song.mp3"), "start": 0.0, "fade_in": 0.0, "fade_out": 0.0, "gain": -9.0})
        self.assertEqual(inputs, ["-i", "w1.wav", "-i", "hit.wav", "-stream_loop", "-1", "-i", "song.mp3"], "one input per file, however often it plays")
        parts = g.split(";")
        self.assertEqual(parts[1], "[1:a]asplit=3[f1n0][f1n1][f1n2]")
        self.assertTrue(parts[2].startswith("[f1n0]atrim=") and parts[2].endswith("[s1]"))
        self.assertTrue(parts[3].startswith("[2:a]atrim=") and parts[3].endswith("[s2]"), "a file played once is read straight from its input")
        self.assertTrue(parts[4].startswith("[f1n1]") and parts[5].startswith("[f1n2]"))
        self.assertTrue(parts[6].startswith("[3:a]"), "the music is the input after the sounds' files")
        self.assertIn("[vo][s1][s2][s3][s4][md]amix=inputs=6", parts[-1])
        self.assertIn(assemble.GRAPH_FROM_FILE, ("-/filter_complex", "-filter_complex_script"))

    def test_a_program_that_cannot_be_started_is_said_in_plain_words(self):
        d = self.d
        write_wav(d / "voice.wav", [(2.0, 0.3)], rate=48000)
        args = (shots_of(2, 1.0, self.src), d / "voice.wav", [{"start": 0.0, "end": 2.0}], ["one two"], d / "out" / "short.mp4")
        for error in (OSError(206, "The filename or extension is too long"), FileNotFoundError(2, "The system cannot find the file specified"), PermissionError(13, "Access is denied")):
            with mock.patch.object(procs, "run", side_effect=error):
                with self.assertRaises(assemble.AssembleError) as cm:
                    assemble.render(*args, nvenc=False)
            self.assertIn("could not be started on this PC", str(cm.exception))
            self.assertIn(error.strerror, str(cm.exception))
        plan = dict(edit.empty(), sounds=[{"id": "a", "sound": "hit", "t": 1.0, "align": "onset", "gain_db": 0.0, "max_s": None}])
        with mock.patch.object(assemble, "_ffmpeg", return_value=str(d / "no such ffmpeg.exe")), mock.patch.object(assemble, "loudness", return_value={"lufs": -14.0, "peak": -3.0}):
            with self.assertRaises(assemble.AssembleError) as cm:
                assemble.mix_audio(plan, [{"start": 0.0, "end": 2.0}], d / "voice.wav", {"sounds": {"hit": self.hit}}, d / "mix.m4a")
        self.assertTrue(str(cm.exception).startswith("The sound mix could not be started on this PC."), cm.exception)
        with mock.patch.object(shutil, "which", return_value=str(d / "no such ffprobe.exe")):
            with self.assertRaises(assemble.AssembleError):
                assemble.probe(self.src)
        with self.assertRaises(assemble.AssembleError) as cm:   # and the rare command that still would not fit is refused in words, never by Windows
            assemble._run(["ffmpeg", "-i", "x" * 32760], "The render", 5, "late")
        self.assertIn("more than Windows allows", str(cm.exception))

    def test_the_worst_realistic_command_fits(self):
        """What is left on the command line is the list of inputs. 112 shots is 3 minutes at the shortest shot the
        planner makes (1.6 s); 150 characters is a long path for a footage file."""
        path = "E:\\" + "x" * 143 + ".mp4"
        args = ["C:\\Program Files\\ffmpeg\\bin\\ffmpeg.exe", "-hide_banner", "-nostdin", "-v", "error", "-y", "-progress", "progress.txt"]
        for i in range(112):
            args += ["-ss", "1234.567", "-t", "2.517", "-i", path]
        args += ["-i", path, "-i", "mix.m4a", assemble.GRAPH_FROM_FILE, "video.graph"] + ["-option", "value"] * 40
        self.assertEqual(len(path), 150)
        self.assertLess(len(subprocess.list2cmdline(args)), 22000)
        self.assertLess(len(subprocess.list2cmdline(args)), assemble.COMMAND_LIMIT)
        self.assertLess(assemble.COMMAND_LIMIT, 32767)
        mix = ["ffmpeg"] + ["-i", "D:\\" + "y" * 197 + ".wav"] * 20 + ["-i", "C:\\" + "z" * 97 + ".wav"] * 2 + ["-stream_loop", "-1", "-i", "D:\\" + "m" * 197 + ".mp3"]
        self.assertLess(len(subprocess.list2cmdline(mix)), 5000, "the mix: 20 sounds from long paths, the two whooshes once each, the music")


@unittest.skipUnless(HAVE, "needs ffmpeg and ffprobe")
class TheSavedMeasurements(unittest.TestCase):
    """2, 3 and 11a. One table held sounds and music by path, so a file listed as music broke the sound list for
    good; and any failure to read a file was remembered as "not audio" for ever."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.data, self.none, self.both = d / "data", d / "no built-in sounds", d / "Audio"
        self.none.mkdir()
        (self.both / "Music").mkdir(parents=True)
        write_wav(self.both / "Music" / "bed.wav", [(3.0, 0.3)])
        burst(self.both / "Hits" / "boom.wav", lead=0.1)
        self.bed, self.boom = sfx.sound_id("u", "Music/bed.wav"), sfx.sound_id("u", "Hits/boom.wav")

    def lib(self) -> sfx.Library:
        return sfx.Library(self.data, self.none)

    def test_a_music_folder_inside_the_sounds_folder(self):
        lib = self.lib()
        self.assertEqual([(t["name"], t["seconds"]) for t in lib.music(self.both / "Music")["tracks"]], [("bed", 3.0)])
        got = lib.sounds(self.both)   # used to be KeyError('onset'), which the route answered with a 500, for good
        self.assertEqual(sorted(s["name"] for s in got["sounds"]), ["bed", "boom"])
        lib.measure_pending(lambda: False)
        by = {s["name"]: s for s in lib.sounds(self.both)["sounds"]}
        self.assertTrue(by["bed"]["measured"] and by["boom"]["measured"])
        self.assertAlmostEqual(by["bed"]["seconds"], 3.0, delta=0.01)
        self.assertEqual(set(lib.sound(self.bed, self.both)), {"id", "name", "category", "pack", "path", "seconds", "onset", "peak", "end", "env"}, "the same file can be placed as a sound")
        self.assertEqual(lib.music(self.both)["tracks"][0]["name"], "boom", "and either file picked as music, when one folder is used for both")
        saved = json.loads((self.data / "sounds.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["version"], 2)
        self.assertEqual(sorted(k[:2] for k in saved["files"]), ["s|", "s|", "t|", "t|"], "each file is kept once as a sound and once as a track")
        again = self.lib()
        self.assertEqual((again.sounds(self.both)["pending"], len(again.music(self.both)["tracks"])), (0, 2), "and all of it is read back after a restart")

    def test_a_poisoned_file_from_the_version_before_is_cured_not_obeyed(self):
        bed, boom = self.both / "Music" / "bed.wav", self.both / "Hits" / "boom.wav"
        stamp = lambda p: {"size": p.stat().st_size, "mtime": int(p.stat().st_mtime)}
        self.data.mkdir()
        (self.data / "sounds.json").write_text(json.dumps({"version": 1, "files": {
            str(bed): dict(stamp(bed), seconds=3.0),                                              # listed as music first: no onset
            str(boom): dict(stamp(boom), bad=True)}}), encoding="utf-8")                          # its drive was away once
        lib = self.lib()
        with mock.patch.object(sfx, "_length", side_effect=AssertionError("measured again")):
            self.assertEqual(lib.music(self.both / "Music")["tracks"][0]["seconds"], 3.0, "what the old file knew about a track is kept")
        got = lib.sounds(self.both)
        self.assertEqual((len(got["sounds"]), got["pending"]), (2, 2), "both are listed, to be measured: neither the half record nor the old 'not audio' is believed")
        self.assertIsNotNone(lib.sound(self.boom, self.both))
        self.assertIsNotNone(lib.sound(self.bed, self.both))

    def test_a_damaged_file_never_breaks_the_list(self):
        self.data.mkdir()
        boom = self.both / "Hits" / "boom.wav"
        good = {"size": boom.stat().st_size, "mtime": int(boom.stat().st_mtime)}
        for body in ("", "not json at all {", "[1, 2, 3]", "null", '{"version": 2}', '{"version": 2, "files": [1, 2]}', '{"version": 2, "files": {"s|x": 5, "t|y": null, "zz": {}}}',
                     json.dumps({"version": 2, "files": {f"s|{boom}": dict(good, seconds=0.5)}}),                               # a sound's record with half its fields
                     json.dumps({"version": 2, "files": {f"s|{boom}": dict(good, seconds="0.5", onset=None, peak=[], end={})}}),  # and with the wrong things in them
                     json.dumps({"version": 2, "files": {f"s|{boom}": dict(good, seconds=0.5, onset=0.1, peak=0.1, end=0.4, env="loud")}}),
                     json.dumps({"version": 2, "files": {f"t|{boom}": dict(good, seconds="long")}}),
                     json.dumps({"version": 99, "files": {"s|x": {}}})):
            (self.data / "sounds.json").write_text(body, encoding="utf-8")
            lib = self.lib()
            got = lib.sounds(self.both)
            self.assertEqual((len(got["sounds"]), got["pending"]), (2, 2), body[:60])
            self.assertEqual(len(lib.music(self.both)["tracks"]), 2, body[:60])
            self.assertAlmostEqual(lib.sound(self.boom, self.both)["onset"], 0.1, delta=0.003, msg=body[:60])
            lib.save()
            self.assertEqual(json.loads((self.data / "sounds.json").read_text(encoding="utf-8"))["version"], 2, "and the file is written afresh")

    def test_a_file_that_could_not_be_read_is_tried_again_not_called_bad(self):
        pack = Path(self.tmp.name) / "Pack"
        for k in range(6):
            burst(pack / "Whooshes" / f"whoosh {k}.wav", hz=300 + 50 * k)
        (pack / "Whooshes" / "broken.wav").write_bytes(b"RIFF this is not audio")
        lib = self.lib()
        self.assertEqual(lib.sounds(pack)["pending"], 7)
        away = pack.with_name("Pack unplugged")
        os.rename(pack, away)                  # the drive drops out while the pack is being measured
        lib.measure_pending(lambda: False)
        os.rename(away, pack)                  # and comes back, the files untouched
        got = lib.sounds(pack)
        self.assertEqual((len(got["sounds"]), got["pending"]), (7, 7), "every sound is still listed and still to be measured")
        self.assertFalse((self.data / "sounds.json").exists() and json.loads((self.data / "sounds.json").read_text(encoding="utf-8"))["files"], "nothing was remembered about them")
        one = sfx.sound_id("u", "Whooshes/whoosh 0.wav")
        self.assertIsNotNone(lib.sound(one, pack), "a sound that is asked for is read at once, however lately it failed")
        self.assertEqual(lib.measure_pending(lambda: False), 0, "the rest are left alone for a while after failing")
        with mock.patch.object(sfx, "RETRY_AFTER", 0.0):
            fresh = self.lib()                 # the wait is not saved: a restart tries again at once
            self.assertEqual(fresh.sounds(pack)["pending"], 6)
            self.assertEqual(fresh.measure_pending(lambda: False), 6)
            got = fresh.sounds(pack)
        self.assertEqual((len(got["sounds"]), got["pending"]), (6, 0), "all measured; only the file ffmpeg really could not play has dropped out")
        self.assertNotIn("broken", [s["name"] for s in got["sounds"]])

    def test_only_what_ffmpeg_found_is_remembered(self):
        lib = self.lib()
        lib.sounds(self.both)
        for failure in (OSError("no such program"), subprocess.TimeoutExpired("ffmpeg", 120)):
            with mock.patch.object(procs, "run", side_effect=failure):
                self.assertIsNone(lib.sound(self.boom, self.both), "it cannot be read right now")
                with self.assertRaises(sfx.Unreadable):
                    sfx.measure_file(self.both / "Hits" / "boom.wav")
        with mock.patch.object(shutil, "which", return_value=None):   # ffmpeg and ffprobe not installed
            self.assertIsNone(lib.sound(self.boom, self.both))
            (self.both / "Music" / "song.mp3").write_bytes((self.both / "Music" / "bed.wav").read_bytes())
            self.assertIsNone(lib.track(sfx.sound_id("m", "song.mp3"), self.both / "Music"))
        self.assertFalse(lib._load(), "none of that was kept as 'not audio'")
        self.assertIsNotNone(lib.sound(self.boom, self.both), "so it works the moment it can be read")
        self.assertIsNotNone(lib.track(sfx.sound_id("m", "song.mp3"), self.both / "Music"))
        with self.assertRaises(sfx.Unreadable):
            sfx.measure_file(self.both / "Hits" / "gone.wav")
        (self.both / "Hits" / "text.wav").write_bytes(b"RIFF this is not audio")
        self.assertIsNone(sfx.measure_file(self.both / "Hits" / "text.wav"), "ffmpeg ran on a file that is there and found no audio: that is 'not audio'")
        self.assertIsNone(sfx.decode(self.both / "Hits" / "gone.wav"), "decode keeps its plain answer for the callers that only want samples")
        self.assertIsNone(sfx.audio_seconds(self.both / "Hits" / "gone.wav"))

    def test_a_render_never_leaves_a_planned_sound_out(self):
        shots = [{"start": 0.0, "end": 2.0}, {"start": 2.0, "end": 4.0}]
        hit = {"path": Path("hit.wav"), "category": "Pops", "seconds": 0.5, "onset": 0.1, "peak": 0.1, "end": 0.4, "env": [0.01] * 25}
        sound = lambda sid, t: {"id": sid + str(t), "sound": sid, "t": t, "align": "onset", "gain_db": 0.0, "max_s": None}
        plan = dict(edit.empty(), sounds=[sound("here", 1.0), sound("gone", 2.5)])
        self.assertIsNone(assemble.missing_sound(dict(plan, sounds=plan["sounds"][:1]), shots, {"sounds": {"here": hit}}))
        why = assemble.missing_sound(plan, shots, {"sounds": {"here": hit, "gone": None}, "names": {"gone": "Big Boom 3"}})
        self.assertTrue(why.startswith("The sound \u201cBig Boom 3\u201d at 2.5 s could not be read"), why)
        self.assertTrue(assemble.missing_sound(plan, shots, {"sounds": {"here": hit}}).startswith("The sound placed at 2.5 s could not be read"), "named by its time when its name is not known")
        music = dict(edit.empty(), music=dict(edit.empty()["music"], track="song"))
        self.assertIn("The music track could not be read", assemble.missing_sound(music, shots, {"track": None}))
        self.assertIsNone(assemble.missing_sound(music, shots, {"track": {"path": Path("song.mp3"), "seconds": 9.0}}))
        whoosh = dict(edit.empty(), whoosh_on_cuts=True)
        self.assertIn("The whoosh on shot changes could not be added", assemble.missing_sound(whoosh, shots, {"whooshes": []}))
        self.assertIsNone(assemble.missing_sound(whoosh, shots[:1], {}), "a Short of one shot has no shot change to put one on")
        d = Path(self.tmp.name)
        write_wav(d / "voice.wav", [(4.0, 0.3)], rate=48000)
        src = clip(d / "a.mp4")
        with mock.patch.object(procs, "run", side_effect=AssertionError("something was rendered")):
            with self.assertRaises(assemble.AssembleError) as cm:
                assemble.render(shots_of(2, 2.0, src), d / "voice.wav", [{"start": 0.0, "end": 4.0}], ["one two"], d / "out.mp4", nvenc=False, plan=plan,
                                kit={"sounds": {"here": hit, "gone": None}, "names": {"gone": "Big Boom 3"}})
        self.assertIn("Big Boom 3", str(cm.exception))
        with self.assertRaises(assemble.AssembleError):
            assemble.mix_audio(plan, shots, d / "voice.wav", {"sounds": {"here": hit}}, d / "mix.m4a")

    def test_links_are_not_followed_and_a_file_is_listed_once(self):
        pack = Path(self.tmp.name) / "Loop"
        outside = Path(self.tmp.name) / "Elsewhere"
        burst(pack / "a" / "hit.wav")
        burst(outside / "not in the pack.wav")
        made = [subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True).returncode == 0
                for link, target in ((pack / "a" / "up", pack), (pack / "out", outside))] if os.name == "nt" else []
        if os.name != "nt":
            try:
                os.symlink(pack, pack / "a" / "up", target_is_directory=True)
                os.symlink(outside, pack / "out", target_is_directory=True)
                made = [True, True]
            except OSError:
                made = [False]
        if not all(made):
            self.skipTest("no links can be made here")
        try:
            self.assertEqual([f[0] for f in sfx._walk(pack)], ["a/hit.wav"], "one real file, listed once; nothing from outside the folder")
            self.assertEqual([s["name"] for s in self.lib().sounds(pack)["sounds"]], ["hit"])
        finally:
            for link in (pack / "a" / "up", pack / "out"):   # the links themselves, never what they point at
                os.rmdir(link) if os.name == "nt" else os.unlink(link)


@unittest.skipUnless(HAVE, "needs ffmpeg and ffprobe")
class TheMixStaysInsideItsLimit(unittest.TestCase):
    """9. The loudness loop turned the sounds down in fixed steps and kept its fourth build whatever it measured."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        write_wav(self.d / "voice.wav", [(20.0, 0.355)], rate=48000)   # about -14 LUFS
        self.loud = dict(sfx.measure_file(noise(self.d / "noise.wav")), path=self.d / "noise.wav", category="Impacts")
        self.shots = [{"start": 0.0, "end": 20.0}]
        self.built: list[dict] = []

    def mix(self, sounds: list[dict]) -> dict:
        real = assemble.loudness

        def spy(path, *a, **kw):
            got = real(path, *a, **kw)
            if Path(path).name == "mix.m4a":
                self.built.append(got)
            return got

        with mock.patch.object(assemble, "loudness", spy):
            return assemble.mix_audio(dict(edit.empty(), sounds=sounds), self.shots, self.d / "voice.wav", {"sounds": {"x": self.loud}}, self.d / "mix.m4a")

    def sound(self, k: int, t: float, gain: float, max_s=None) -> dict:
        return {"id": f"s{k}", "sound": "x", "t": t, "align": "onset", "gain_db": gain, "max_s": max_s}

    def test_what_is_kept_is_what_was_measured_and_it_is_inside_the_limit(self):
        r = self.mix([self.sound(k, 2.0 + 4 * k, 6.0, 2.0) for k in range(4)])   # four loud two-second bursts
        self.assertGreater(self.built[0]["lufs"], assemble.MIX_CEILING, "as planned it is too loud")
        self.assertLess(r["bus_db"], 0.0, "so the sounds were turned down")
        self.assertLessEqual(len(self.built), 3, f"by what the measurement said was needed, not in blind steps: {self.built}")
        kept = assemble.loudness(self.d / "mix.m4a")
        self.assertEqual((r["lufs"], r["peak"]), (round(kept["lufs"], 1), round(kept["peak"], 1)), "the numbers are those of the file that is kept")
        self.assertLessEqual(kept["lufs"], assemble.MIX_CEILING)
        self.assertLessEqual(kept["peak"], assemble.PEAK_CEILING)
        self.assertGreater(kept["lufs"], assemble.MIX_CEILING - 1.0, "and not turned down further than was needed")
        said = lambda path: sum(envelope(path, 20.0)[30:150]) / 120   # 0.3 to 1.5 s: voice only
        self.assertAlmostEqual(said(self.d / "mix.m4a"), said(self.d / "voice.wav"), delta=0.5, msg="the voice itself is as loud as it went in")
        self.assertFalse((self.d / "mix.graph").exists())

    def test_a_plan_that_cannot_be_made_quiet_enough_is_refused_not_shipped(self):
        with self.assertRaises(assemble.AssembleError) as cm:
            self.mix([self.sound(k, 1.0 + k * 0.9, 12.0) for k in range(20)])   # the review's case: it shipped at -12.5 LUFS
        self.assertTrue(str(cm.exception).startswith("The sounds and music are too loud together"), cm.exception)
        self.assertLessEqual(len(self.built), assemble.MIX_TRIES)
        self.assertFalse((self.d / "mix.m4a").exists(), "no too-loud file is left where the render would pick it up")

    def test_the_sum_behind_each_step(self):
        want = assemble.bus_for(-10.6, -14.0, 0.0, -13.45)
        self.assertAlmostEqual(want, -9.74, delta=0.05, msg="the voice's power is taken off the measurement; only the rest is turned down")
        self.assertEqual(assemble.bus_for(-13.19, -14.0, -3.0, -13.2), -3.5, "never less than half a decibel, so a loud mix cannot stand still")
        self.assertIsNone(assemble.bus_for(-10.0, -14.0, -20.0, -13.45), "past the floor the answer is no")
        self.assertEqual((assemble.MIX_CEILING, assemble.PEAK_CEILING), (-13.2, -1.0))
        voice_graph = assemble.audio_graph([], 10.0, None, bus_db=-9.0)[1].split(";")[0]
        self.assertNotIn("volume", voice_graph, "the bus never touches the voice")


class PlanNumbers(unittest.TestCase):
    """11b. A whole number too large to be a float crashed the check (a 500) instead of being refused (a 400)."""

    def test_a_huge_whole_number_is_refused_in_words(self):
        huge = 10 ** 400
        sound = {"id": "a", "sound": "x", "t": 1.0, "align": "onset", "gain_db": 0, "max_s": None}
        zoom = {"id": "z", "t0": 1.0, "t1": 2.0, "amount": 1.3, "x": 0.5, "y": 0.5, "move": "hold"}
        cases = [("sounds[0].t", dict(edit.empty(), sounds=[dict(sound, t=huge)])), ("sounds[0].gain_db", dict(edit.empty(), sounds=[dict(sound, gain_db=-huge)])),
                 ("sounds[0].max_s", dict(edit.empty(), sounds=[dict(sound, max_s=huge)])), ("zooms[0].t1", dict(edit.empty(), zooms=[dict(zoom, t1=huge)])),
                 ("zooms[0].amount", dict(edit.empty(), zooms=[dict(zoom, amount=huge)])), ("music.start", dict(edit.empty(), music=dict(edit.empty()["music"], start=huge)))]
        for field, plan in cases:
            with self.assertRaises(ApiError) as cm:
                edit.clean(json.loads(json.dumps(plan)), 10.0, lambda s: True, lambda t: None)
            self.assertEqual(cm.exception.status, 400, field)
            self.assertTrue(cm.exception.message.startswith(f"{field}: this must be from "), cm.exception.message)
        self.assertEqual(edit.clean(dict(edit.empty(), sounds=[dict(sound, t=3)]), 10.0, lambda s: True, lambda t: None)["sounds"][0]["t"], 3.0, "an ordinary whole number is fine")


class NumbersInCaptions(unittest.TestCase):
    """11h. A caption dropped every point and comma: "3.5" was shown as 35 and "$9.99" as $999."""

    def test_numbers_prices_percentages_and_versions_read_as_written(self):
        for raw, shown in (("3.5", "3.5"), ("$9.99", "$9.99"), ("50%", "50%"), ("4K", "4K"), ("1.0", "1.0"), ("1,000", "1,000"), ("$1,299.99!", "$1,299.99"), ("v2.1.3", "V2.1.3"),
                           ("2026.", "2026"), ("3.5,", "3.5"), ("(60fps)", "60FPS"), ("GTA-6", "GTA-6"), ("U.S.", "US"), ("e.g.", "EG"), ("wait...", "WAIT"), ("it's", "IT'S"),
                           (".5", "5"), ("5.", "5"), ("...", ""), ("—", "")):
            self.assertEqual(assemble.caption_word(raw), shown, raw)
        self.assertEqual(assemble.chunk_words("It costs $9.99, up 3.5% — in 4K.")[0], ["IT", "COSTS", "$9.99", "UP", "3.5%", "IN", "4K"])
        self.assertEqual(assemble.chunk_words("It costs $9.99, up 3.5% — in 4K.")[2], [False, False, True, False, True, False, True], "the comma after the price and the dash are pauses; the point inside the price is not")
        self.assertEqual(assemble.spoken_letters("3.5"), len("threepointfive"))
        self.assertEqual(assemble.spoken_letters("1,000"), len("onethousand"))
        self.assertEqual(assemble.spoken_letters("$9.99"), len("ninepointninetyninedollars"))

    def test_the_subtitle_file_carries_them_whole_and_stays_safe(self):
        words = assemble.word_times([{"start": 0.0, "end": 4.0}], ["Only $9.99 for 3.5 hours, {\\an8}50% off\\N now"])
        self.assertEqual([w["text"] for w in words], ["ONLY", "$9.99", "FOR", "3.5", "HOURS", "AN850%", "OFFN", "NOW"], "nothing of an override tag or a line break survives as one")
        text = assemble.ass_file(words, [{"start": 0.0, "end": 4.0, "credit": "Footage from {Some\\Channel}, Inc."}])
        events = [l for l in text.splitlines() if l.startswith("Dialogue:")]
        shown = [l.rsplit("}", 1)[1] for l in events]
        self.assertEqual(shown[:5], ["ONLY", "$9.99", "FOR", "3.5", "HOURS"])
        for line in events:
            head, said = line.rsplit("}", 1)
            self.assertEqual(head.count("{"), 1, "one block of tags, written by the engine, per caption")
            self.assertFalse(set(said) & set("{}\\\n\r"), f"no brace or backslash reaches the text: {said!r}")
        self.assertEqual(shown[-1], "SOURCE: (Some/Channel), Inc.")
        self.assertEqual(len(events[1].split(",", 9)), 10, "a comma or point in the text does not disturb the nine fields before it")


@unittest.skipUnless(HAVE, "needs ffmpeg and ffprobe")
class Thumbnails(unittest.TestCase):
    """7 and 10. Every request for one frame wrote the same temp file; and nothing ever deleted a thumbnail."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)

    def test_the_same_frame_asked_for_many_times_at_once(self):
        row = {"file": str(clip(self.d / "clip.mp4", 12.0)), "crop": None}
        folder = self.d / "frames"
        for trial in range(8):
            got: list = []

            def one():
                try:
                    got.append(places.frame(row, 1.0 + trial, folder).read_bytes()[:2])
                except Exception as e:   # noqa: BLE001 - whatever it is, the test must show it
                    got.append(repr(e))

            asking = [threading.Thread(target=one) for _ in range(5)]
            for t in asking:
                t.start()
            for t in asking:
                t.join()
            self.assertEqual(got, [b"\xff\xd8"] * 5, f"round {trial}: every request gets the picture")
        self.assertEqual(len([p for p in folder.iterdir() if not p.name.endswith(".part.jpg")]), 8, "one file a frame")
        self.assertEqual([p.name for p in folder.iterdir() if p.name.endswith(".part.jpg")], [], "and no half-made file left behind")

    def test_after_a_failure_the_finished_file_is_served_if_another_request_made_it(self):
        row = {"file": str(clip(self.d / "clip.mp4", 4.0)), "crop": None}
        folder = self.d / "frames"
        good = places.frame(row, 1.0, folder)
        picture = good.read_bytes()
        good.unlink()

        def loses(args, **kw):   # this request's ffmpeg fails, while another request's frame lands
            good.write_bytes(picture)
            return subprocess.CompletedProcess(args, 1, b"", b"")

        with mock.patch.object(procs, "run", loses):
            self.assertEqual(places.frame(row, 1.0, folder), good)
        good.unlink()
        with mock.patch.object(procs, "run", return_value=subprocess.CompletedProcess([], 1, b"", b"")):
            with self.assertRaises(footage.FootageError):
                places.frame(row, 1.0, folder)
        self.assertEqual(list(folder.iterdir()), [])

    def test_the_folder_is_kept_inside_its_bounds_oldest_first(self):
        folder = self.d / "frames"
        folder.mkdir()
        now = time.time()
        for k in range(30):   # frame 00 was used longest ago
            (folder / f"{k:02d}.jpg").write_bytes(b"x" * 1000)
            os.utime(folder / f"{k:02d}.jpg", (now - 5000 + k * 10, now - 5000 + k * 10))
        (folder / "old.abc.part.jpg").write_bytes(b"half")
        os.utime(folder / "old.abc.part.jpg", (now - 5000, now - 5000))
        (folder / "new.abc.part.jpg").write_bytes(b"half")
        (folder / "notes.txt").write_text("not a frame")
        names = lambda: sorted(p.name for p in folder.iterdir())
        self.assertEqual(places.trim_frames(folder, most=40, most_bytes=10 ** 9, young=600), 1, "inside its bounds: only the abandoned half-made file goes")
        self.assertEqual(len(names()), 32)
        self.assertEqual(places.trim_frames(folder, most=20, most_bytes=10 ** 9, young=600), 14, "over the count: down to four fifths of it")
        self.assertEqual(names(), [f"{k:02d}.jpg" for k in range(14, 30)] + ["new.abc.part.jpg", "notes.txt"], "the longest unused went first; nothing else is touched")
        self.assertEqual(places.trim_frames(folder, most=1000, most_bytes=10000, young=600), 8, "over the size: down to four fifths of that")
        self.assertEqual(names()[0], "22.jpg")
        os.utime(folder / "22.jpg")   # shown just now
        self.assertEqual(places.trim_frames(folder, most=0, most_bytes=0, young=600), 7)
        self.assertEqual(names(), ["22.jpg", "new.abc.part.jpg", "notes.txt"], "a frame used in the last ten minutes is never deleted, whatever the bounds")
        self.assertEqual(places.trim_frames(self.d / "no such folder"), 0)
        self.assertLessEqual(places.FRAMES_MAX * 25_000, places.FRAMES_MAX_BYTES, "the count is the bound that bites: about 100 MB of thumbnails at most")


@unittest.skipUnless(HAVE, "needs ffmpeg and ffprobe")
class TheEngineAroundTheEditor(test_editor.EditingAJob):
    """10, 11b and 11g, on a real job at Review (that class's fixture; its own tests are not run a second time here)."""

    def test_each_render_has_a_new_stamp_and_a_failed_one_leaves_its_reason_until_the_next_good_one(self):
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        d = e.job_detail(jid)
        self.assertEqual(set(d["video"]), {"seconds", "encoder", "saved", "stamp"})
        first = d["video"]["stamp"]
        self.assertGreater(first, 1_700_000_000_000, "a time in milliseconds")
        time.sleep(0.01)
        e.job_action(jid, "rerender")
        d = self.rerendered(jid)
        self.assertGreater(d["video"]["stamp"], first, "the same Short rendered again is the same length, and still a different video")
        self.assertEqual(d["video"]["seconds"], e.job_detail(jid)["video"]["seconds"])
        with mock.patch.object(assemble, "render", side_effect=assemble.AssembleError("The sounds and music are too loud together.")):
            e.job_action(jid, "rerender")
            failed = self.rerendered(jid)
        self.assertEqual(failed["video"]["stamp"], d["video"]["stamp"], "a render that failed leaves the video, and its stamp, as they were")
        on_board = next(j for j in e.state()["jobs"] if j["id"] == jid)
        self.assertEqual((on_board["status"], on_board["note"]), ("waiting", "The video was not rendered again. The sounds and music are too loud together."),
                         "the reason rides on the job in the state, where the card and the editor read it")
        e.job_action(jid, "rerender")
        self.assertEqual(self.rerendered(jid)["job"]["note"], "", "and is cleared by the next render that works")
        # a plan with a number no float can hold is a refusal over HTTP too
        body = json.dumps(dict(self.PLAN, zooms=[dict(self.PLAN["zooms"][0], t1=1)])).replace('"t1": 1', '"t1": 1' + "0" * 400)
        s, got, _ = self.call("POST", f"/api/jobs/{jid}/edit", json.loads(body))
        self.assertEqual((s, got["error"][:35]), (400, "zooms[0].t1: this must be from 0 to"))

    def test_the_thumbnails_folder_is_tidied_at_startup_and_while_running(self):
        old = time.time() - 5000
        other = Path(self.tmp.name) / "another data folder"
        (other / "frames").mkdir(parents=True)
        for k in range(12):
            (other / "frames" / f"old{k:02d}.jpg").write_bytes(b"x" * 500)
            os.utime(other / "frames" / f"old{k:02d}.jpg", (old + k, old + k))
        with mock.patch.object(places, "FRAMES_MAX", 5):
            self.engine(data=str(other))   # an app starting on a folder that has grown
            wait_until(lambda: len(list((other / "frames").iterdir())) == 4, timeout=10, msg="the folder tidied at startup")
        self.assertEqual(sorted(p.name for p in (other / "frames").iterdir()), [f"old{k:02d}.jpg" for k in range(8, 12)])
        frames = Path(self.dir) / "frames"
        frames.mkdir(exist_ok=True)
        e = self.eng
        jid = self.at_review()
        e.set_running(False)
        for k in range(12):
            (frames / f"more{k:02d}.jpg").write_bytes(b"x" * 500)
            os.utime(frames / f"more{k:02d}.jpg", (old + 100 + k, old + 100 + k))
        with mock.patch.object(places, "FRAMES_MAX", 5), mock.patch("engine.scheduler.FRAMES_TIDY_EVERY", 3):
            for at in (1.0, 1.5, 2.0):
                self.assertTrue(e.source_frame(jid, 0, at).is_file())
            wait_until(lambda: len([p for p in frames.iterdir() if p.name.startswith(("old", "more"))]) <= 1, timeout=10, msg="the folder tidied after three thumbnails")
        self.assertEqual(len([p for p in frames.iterdir() if not p.name.startswith(("old", "more"))]), 3, "the three just made are kept")


for _name in [n for n in dir(test_editor.EditingAJob) if n.startswith("test_")]:
    setattr(TheEngineAroundTheEditor, _name, None)


if __name__ == "__main__":
    unittest.main()


from .helpers import EngineCase  # noqa: E402


class FilesUnderTheDataFolder(EngineCase):
    """Stored paths are compared as written. Resolving them breaks when Windows shows %APPDATA% at a second address."""

    def test_a_stored_file_is_found_and_a_path_that_climbs_out_is_not(self):
        e = self.engine(start=False)
        inside = Path(e.data_dir) / "video" / "job1" / "short.mp4"
        inside.parent.mkdir(parents=True)
        inside.write_bytes(b"x")
        outside = Path(e.data_dir).parent / "secret.txt"
        outside.write_bytes(b"x")
        self.assertEqual(e._data_file("video/job1/short.mp4"), inside)
        self.assertIsNone(e._data_file("video/job1/missing.mp4"))
        self.assertIsNone(e._data_file("../secret.txt"))
        self.assertIsNone(e._data_file(str(outside)))
        self.assertIsNone(e._data_file("."))
