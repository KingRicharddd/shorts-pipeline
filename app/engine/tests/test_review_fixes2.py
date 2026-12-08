"""Fixes from the second code review. The rule behind all of them: the app never spends unless Start is on and the
user asked for that thing, and never tells the user something untrue.

Nothing here runs the Higgsfield tool or touches the network: the voice service, the model calls and YouTube are fakes.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from engine import assemble, footage, openrouter, procs, scheduler
from engine.errors import ApiError, EngineStopping, JobCancelled

from .helpers import EngineCase, Gauge, instrumented_stages, jobs_by, quiet, wait_until

PY = sys.executable
# A child that writes its process id to the file it is given, then idles for the seconds it is given.
IDLER = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(float(sys.argv[2])); print('done')"


def alive(pid: int) -> bool:
    """Is a process with this id still running?"""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_uint32()
    k32.GetExitCodeProcess(h, ctypes.byref(code))
    k32.CloseHandle(h)
    return code.value == 259  # STILL_ACTIVE


def child_pid(path: Path) -> int:
    """The id an IDLER child wrote, once it has."""
    wait_until(lambda: path.is_file() and path.read_text().strip(), msg="the child to start")
    return int(path.read_text())


class LibraryFolderMatch(unittest.TestCase):
    def library(self, *names: str) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        lib = Path(tmp.name)
        for n in names:
            (lib / n).mkdir(parents=True)
            (lib / n / f"{n}.mp4").write_bytes(b"x")
        return lib

    def found(self, lib: Path, game: str) -> list[str]:
        return [p.parent.name for p in footage.library_clips(lib, game)]

    def test_the_exact_folder_wins_over_one_whose_name_is_only_part_of_the_game(self):
        lib = self.library("Destiny", "Destiny 2", "Destiny 2 Beta")
        self.assertEqual(self.found(lib, "Destiny 2"), ["Destiny 2"])
        self.assertEqual(self.found(lib, "destiny-2!"), ["Destiny 2"], "case, spaces and punctuation are still ignored")
        self.assertEqual(self.found(lib, "Destiny"), ["Destiny"])

    def test_a_very_short_folder_name_never_matches_by_being_part_of_the_game(self):
        lib = self.library("Go", "War")
        self.assertEqual(self.found(lib, "God of War"), [])
        self.assertEqual(self.found(lib, "Go"), ["Go"], "an exact match may be as short as it likes")
        self.assertEqual(self.found(self.library("GTA 6"), "GTA"), [], "nor does a very short game name match a longer folder")

    def test_without_an_exact_folder_the_longest_name_that_fits_is_used(self):
        lib = self.library("Destiny", "Destiny 2", "Halo")
        self.assertEqual(self.found(lib, "Destiny 2: The Final Shape"), ["Destiny 2"])
        self.assertEqual(self.found(lib, "Halo Infinite"), ["Halo"])
        self.assertEqual(self.found(self.library("Elden Ring Nightreign"), "Elden Ring"), ["Elden Ring Nightreign"], "a longer folder name that holds the game's name fits too")
        self.assertEqual(self.found(lib, "Hytale"), [])


class CreditText(unittest.TestCase):
    def test_a_carriage_return_in_a_credit_cannot_break_the_caption_line(self):
        self.assertEqual(assemble._safe("Footage from A\r\nB\rC{x}\\N"), "Footage from A  B C(x)/N")
        text = assemble.ass_file([], [{"start": 0.0, "end": 2.0, "credit": "Footage from Odd\rName"}])
        self.assertNotIn("\r", text)
        self.assertTrue(text.splitlines()[-1].endswith("SOURCE: Odd Name"))


class NothingAboutTheProjectLeavesThisPc(unittest.TestCase):
    def test_the_paid_call_sends_no_header_naming_the_project(self):
        sent = []

        class Reply:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return None

            def read(self):
                return json.dumps({"choices": [{"message": {"content": "ok"}}], "usage": {"cost": 0.001}}).encode()

        def urlopen(req, timeout=None):
            sent.append(req)
            return Reply()

        with mock.patch.object(openrouter, "key", return_value="k"), mock.patch.object(openrouter.urllib.request, "urlopen", urlopen):
            self.assertEqual(openrouter.chat({"model": "m", "messages": []})["text"], "ok")
        headers = {k.lower(): v for k, v in sent[0].header_items()}
        self.assertEqual(set(headers), {"authorization", "content-type"})
        self.assertNotIn("shorts", (json.dumps(headers) + sent[0].data.decode()).lower())


class Idlers(unittest.TestCase):
    """Runs IDLER children on side threads through procs.run and keeps what each call returned or raised."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.group = procs.Group()
        self.addCleanup(self.group.close, 0.2)
        self.results: dict[str, object] = {}

    def spawn(self, name: str, seconds: float, job=None, purchase: bool = False) -> int:
        args = [PY, "-c", IDLER, str(Path(self.tmp.name) / name), str(seconds)]

        def body():
            try:
                with self.group.owner(job):
                    if purchase:
                        with self.group.purchase():
                            self.results[name] = procs.run(args, capture_output=True, text=True, timeout=60)
                    else:
                        self.results[name] = procs.run(args, capture_output=True, text=True, timeout=60)
            except BaseException as e:
                self.results[name] = e

        t = threading.Thread(target=body, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        return child_pid(Path(self.tmp.name) / name)

    def result(self, name: str):
        return wait_until(lambda: self.results.get(name), msg=f"{name} to return")


class ChildProcesses(Idlers):
    def test_run_gives_what_subprocess_run_gives(self):
        r = procs.run([PY, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"], capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout.strip(), r.stderr.strip()), (3, "out", "err"))
        mark = Path(self.tmp.name) / "slow"
        with self.assertRaises(subprocess.TimeoutExpired):
            procs.run([PY, "-c", IDLER, str(mark), "30"], capture_output=True, timeout=1.5)
        self.assertFalse(alive(int(mark.read_text())), "a child that ran out of time is ended, not left behind")
        with self.assertRaises(OSError):
            procs.run([str(Path(self.tmp.name) / "no-such-program.exe")], capture_output=True, timeout=5)

    def test_stop_ends_the_children_and_refuses_new_ones(self):
        pid = self.spawn("a", 30, job=1)
        t0 = time.monotonic()
        self.group.stop()
        self.assertIsInstance(self.result("a"), EngineStopping, "a child that was ended is never handed back as a result")
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertFalse(alive(pid))
        with self.group.owner(1), self.assertRaises(EngineStopping):
            procs.run([PY, "-c", "pass"], timeout=10)

    def test_a_removed_job_loses_its_children_and_no_other_job_does(self):
        mine, other = self.spawn("mine", 30, job=1), self.spawn("other", 30, job=2)
        self.group.end_job(1)
        self.assertIsInstance(self.result("mine"), JobCancelled)
        self.assertFalse(alive(mine))
        self.assertTrue(alive(other))
        with self.group.owner(1), self.assertRaises(JobCancelled):
            procs.run([PY, "-c", "pass"], timeout=10)
        with self.group.owner(2):
            self.assertEqual(procs.run([PY, "-c", "pass"], timeout=30).returncode, 0)

    def test_a_purchase_in_flight_is_left_to_finish_and_only_close_ends_it(self):
        quick, slow = self.spawn("quick", 1.0, job=1, purchase=True), self.spawn("slow", 30, job=1, purchase=True)
        self.group.end_job(1)
        self.group.stop()
        self.assertTrue(alive(slow), "neither a removed job nor a stop ends a purchase")
        r = self.result("quick")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "done"), "and its result still comes back")
        self.group.close()
        self.assertIsInstance(self.result("slow"), EngineStopping)
        self.assertFalse(alive(slow))

    @unittest.skipUnless(os.name == "nt", "the job object is a Windows thing")
    def test_children_die_with_the_engine_process_even_when_it_is_killed_outright(self):
        mark = Path(self.tmp.name) / "orphan"
        parent = subprocess.Popen([PY, "-c", "import sys; from engine import procs; procs.run([sys.executable, '-c', sys.argv[1], sys.argv[2], '60'])", IDLER, str(mark)],
                                  cwd=str(Path(__file__).resolve().parents[2]), stdin=subprocess.DEVNULL)
        self.addCleanup(lambda: parent.poll() is None and parent.kill())
        pid = child_pid(mark)
        self.assertTrue(alive(pid))
        parent.kill()  # no clean-up code of any kind runs in the parent
        parent.wait(10)
        wait_until(lambda: not alive(pid), timeout=5, msg="the orphan to be ended by Windows")


class EngineChildren(EngineCase):
    """A stage whose work is a long-running child process, as a render or a download is."""

    def start(self):
        def work(job, ctx):
            ctx.progress(10)
            procs.run([PY, "-c", IDLER, str(Path(self.dir) / f"pid{job.id}"), "60"], capture_output=True, timeout=120)
            ctx.progress(100)

        e = self.engine(stages=[replace(s, work=work) if s.key == "assemble" else s for s in instrumented_stages(Gauge(), seconds=0.01)])
        quiet(e)
        jid = e.create_job(title="Render", channel="x", multiple=3.0, stage=7, status="queued")
        e.set_running(True)
        pid = child_pid(Path(self.dir) / f"pid{jid}")
        self.addCleanup(lambda: alive(pid) and os.kill(pid, 9))
        return e, jid, pid

    def test_stopping_the_engine_ends_the_child_and_the_job_is_queued_again_not_stuck(self):
        e, jid, pid = self.start()
        t0 = time.monotonic()
        with self.assertNoLogs("engine", level="ERROR"):
            e.stop()
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertFalse(alive(pid), "nothing is left writing into a folder the next engine will use")
        again = self.engine(start=False)
        self.assertEqual((jobs_by(again)[jid]["stage"], jobs_by(again)[jid]["status"]), (7, "queued"))

    def test_removing_a_job_ends_its_child(self):
        e, jid, pid = self.start()
        with self.assertNoLogs("engine", level="ERROR"):
            e.job_action(jid, "remove")
            wait_until(lambda: not e._workers, msg="the worker to end")
        self.assertFalse(alive(pid))
        self.assertNotIn(jid, jobs_by(e))


class SlowDrive(EngineCase):
    """The finished folder, the footage library and a job's own folders can sit on a slow or sleeping drive.
    None of that file work may hold the engine's one lock: the board has to stay live meanwhile."""

    SLOW = 0.8

    def rendered(self, e) -> int:
        """A job at Review whose rendered video is a small made-up file."""
        jid = e.create_job(title='A "Short": done?', channel="x", multiple=2.0, stage=8, status="waiting", progress=100)
        video = Path(self.dir) / "video" / f"job{jid}" / "short.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"v" * 5000)
        with e.cond:
            e.store.update_job(jid, video={"file": f"video/job{jid}/short.mp4", "seconds": 1.0, "encoder": "x264", "saved": ""})
        return jid

    def start(self):
        e = self.engine()
        quiet(e)
        self.finished = Path(self.dir) / "Finished"
        e.set_folders(finished=str(self.finished))
        return e

    def during(self, e, slow_call, action):
        """Run `action` on a side thread, and once it is inside `slow_call` report how long the board takes to answer."""
        inside = threading.Event()
        outcome: list = []

        def body():
            try:
                outcome.append(action())
            except BaseException as ex:
                outcome.append(ex)

        def slow(*a, **k):
            inside.set()
            time.sleep(self.SLOW)
            return slow_call(*a, **k)

        t = threading.Thread(target=body, daemon=True)
        return inside, slow, t, outcome

    def test_the_board_stays_live_while_an_approved_video_is_copied_and_the_job_cannot_be_touched_twice(self):
        e = self.start()
        jid = self.rendered(e)
        inside, slow, t, outcome = self.during(e, shutil.copyfile, lambda: e.job_action(jid, "approve"))
        with mock.patch.object(scheduler.shutil, "copyfile", slow):
            t.start()
            self.assertTrue(inside.wait(5))
            t0 = time.monotonic()
            st = e.state()
            self.assertLess(time.monotonic() - t0, 0.3, "state() had to wait for the copy")
            self.assertEqual(st["jobs"][0]["status"], "waiting", "not done until the file is really there")
            for action in ("approve", "remove", "skip"):
                with self.assertRaises(ApiError) as cm:
                    e.job_action(jid, action)
                self.assertEqual((cm.exception.status, cm.exception.message), (409, "Still saving."))
            self.assertEqual([p.name for p in self.finished.rglob("*") if p.is_file() and not p.name.endswith(".part")], [], "nothing under the final name while the copy runs")
            t.join(10)
        self.assertEqual(outcome, [None], "approve returned normally, once the file was saved")
        d = e.job_detail(jid)
        saved = Path(d["video"]["saved"])
        self.assertEqual((d["job"]["status"], saved.read_bytes(), [p.name for p in self.finished.rglob("*") if p.is_file()]), ("done", b"v" * 5000, [saved.name]))
        self.assertEqual((saved.parent.parent, saved.parent.name), (self.finished, time.strftime("%m.%d.%y")), "in the folder of the day")
        self.assertEqual(saved.name, "A Short done.mp4")
        self.assertEqual((d["history"][-1]["text"], e.state()["today"]["finished"]), (f"Approved. Saved to {saved}", 1))

    def test_a_copy_that_fails_part_way_leaves_no_file_and_the_job_can_be_approved_again(self):
        e = self.start()
        jid = self.rendered(e)

        def half(src, dst):
            Path(dst).write_bytes(b"v" * 2500)
            raise OSError(28, "No space left on device")

        with mock.patch.object(scheduler.shutil, "copyfile", half):
            with self.assertRaises(ApiError) as cm:
                e.job_action(jid, "approve")
        self.assertEqual((cm.exception.status, cm.exception.message),
                         (409, f"The video could not be saved to {self.finished / time.strftime('%m.%d.%y')}. Check that the folder is there and the drive has room, then approve again."))
        self.assertEqual([p for p in self.finished.rglob("*") if p.is_file()], [], "neither a cut-short video nor its part file is left")
        d = e.job_detail(jid)
        self.assertEqual((d["job"]["stage"], d["job"]["status"], d["video"]["saved"], e.state()["today"]["finished"]), (8, "waiting", "", 0))
        e.job_action(jid, "approve")
        self.assertEqual(jobs_by(e)[jid]["status"], "done")

    def test_approving_when_the_rendered_file_is_missing_queues_the_render_again(self):
        e = self.start()
        jid = self.rendered(e)
        (Path(self.dir) / "video" / f"job{jid}" / "short.mp4").unlink()
        with self.assertRaises(ApiError) as cm:
            e.job_action(jid, "approve")
        self.assertEqual((cm.exception.status, cm.exception.message), (409, "The rendered video was missing, so it is queued to be rendered again. Press Start to run it."))
        d = e.job_detail(jid)
        self.assertEqual((d["job"]["stage"], d["job"]["status"], d["video"], d["history"][-1]["text"]),
                         (7, "queued", None, "The rendered video was missing, so it will be rendered again"))

    def test_the_board_stays_live_while_a_removed_jobs_folders_are_deleted(self):
        e = self.start()
        jid = self.rendered(e)
        inside, slow, t, outcome = self.during(e, shutil.rmtree, lambda: e.job_action(jid, "remove"))
        with mock.patch.object(scheduler.shutil, "rmtree", slow):
            t.start()
            self.assertTrue(inside.wait(5))
            t0 = time.monotonic()
            st = e.state()
            self.assertLess(time.monotonic() - t0, 0.3, "state() had to wait for the folders to be deleted")
            self.assertEqual(st["jobs"], [], "the job is off the board at once")
            t.join(10)
        self.assertEqual(outcome, [None])
        self.assertFalse((Path(self.dir) / "video" / f"job{jid}").exists())

    def test_the_board_stays_live_while_a_new_folder_is_made(self):
        e = self.start()
        real = Path.mkdir
        inside = threading.Event()

        def slow(path, *a, **k):
            if path.name == "On a sleeping drive":
                inside.set()
                time.sleep(self.SLOW)
            return real(path, *a, **k)

        lib = Path(self.dir) / "On a sleeping drive"
        with mock.patch.object(Path, "mkdir", slow):
            t = threading.Thread(target=lambda: e.set_folders(library=str(lib)), daemon=True)
            t.start()
            self.assertTrue(inside.wait(5))
            t0 = time.monotonic()
            self.assertNotEqual(e.state()["folders"]["library"], str(lib))
            self.assertLess(time.monotonic() - t0, 0.3, "state() had to wait for the folder to be made")
            t.join(10)
        self.assertEqual((e.state()["folders"]["library"], lib.is_dir()), (str(lib), True))


if __name__ == "__main__":
    unittest.main()
