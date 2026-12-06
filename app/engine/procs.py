"""Child processes (ffmpeg, ffprobe, yt-dlp, the Higgsfield tool) are started here, so none outlives the engine.

Two nets:
  1. Every child is put in a Windows Job Object set to end its members when its last handle closes. This process
     holds the only handle, so the children die with the engine however it ends, a hard kill included. Where the
     job object cannot be made (not Windows, or refused), only the second net applies.
  2. Each engine has a `Group`. Its threads say whose work they are doing (`with group.owner(job_id):`), `run` tags
     every child with that, and the engine ends one job's children when the job is removed (`end_job`) or all of
     them when it stops (`stop`, then `close`). A `run` cut short this way raises JobCancelled or EngineStopping,
     never a result, so callers cannot mistake a killed ffmpeg for a failed one.

A purchase is the exception. Killing the Higgsfield tool while it waits for a take does not undo the charge, it
only loses the audio. Children started inside `with group.purchase():` are therefore left alone by `end_job` and
`stop`; only `close` ends them, and the engine calls that after giving the purchase time to finish.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

from . import trace
from .errors import EngineStopping, JobCancelled

GRACE = 1.0  # seconds a child gets to end after being asked, before it is killed outright

_local = threading.local()  # .owner = (group, job id or None, part of a purchase)
_job_lock = threading.Lock()
_job: Any = None            # (kernel32, job handle) once made; False when it cannot be


def _job_object() -> Any:
    """The kill-on-close job object, made on first use. False when there is none to be had."""
    global _job
    with _job_lock:
        if _job is None:
            _job = _make_job_object() or False
        return _job


def _make_job_object() -> Any:
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_ulonglong * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.CreateJobObjectW(None, None)  # not inheritable, so no child can keep the job alive
        if not handle:
            return None
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(handle, 9, ctypes.byref(info), ctypes.sizeof(info)):  # 9 = extended limits
            k32.CloseHandle(handle)
            return None
        return k32, handle
    except Exception:  # no job object is a weaker net, never a reason to fail
        return None


def _adopt(p: subprocess.Popen) -> None:
    job = _job_object()
    if job:
        try:
            job[0].AssignProcessToJobObject(job[1], int(p._handle))  # type: ignore[attr-defined]
        except Exception:
            pass


def _end(victims: list[subprocess.Popen], grace: float) -> None:
    """Ask each child to end, wait up to `grace` seconds for all of them, kill whatever is left."""
    for p in victims:
        try:
            p.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline and any(p.poll() is None for p in victims):
        time.sleep(0.02)
    for p in victims:
        if p.poll() is None:
            try:
                p.kill()
            except OSError:
                pass


class Group:
    """One engine's children."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: dict[subprocess.Popen, tuple[Optional[int], bool]] = {}  # child -> (job id, part of a purchase)
        self._gone: set[int] = set()  # jobs that were removed
        self._stopping = False        # ordinary children are refused
        self._closed = False          # a purchase's children too

    @contextmanager
    def owner(self, job: Optional[int] = None) -> Iterator[None]:
        """Children started by this thread inside the block belong to this group and, when given, to `job`."""
        before = getattr(_local, "owner", None)
        _local.owner = (self, job, False)
        try:
            yield
        finally:
            _local.owner = before

    @contextmanager
    def purchase(self) -> Iterator[None]:
        """Children started by this thread inside the block are part of a purchase: see the module notes."""
        before = getattr(_local, "owner", None)
        _local.owner = (self, before[1] if before and before[0] is self else None, True)
        try:
            yield
        finally:
            _local.owner = before

    def _refusal(self, job: Optional[int], kept: bool) -> Optional[Exception]:
        if self._closed or (self._stopping and not kept):
            return EngineStopping()
        if job in self._gone and not kept:
            return JobCancelled()
        return None

    def _cut(self, which: Any) -> list[subprocess.Popen]:
        return [p for p, tag in self._live.items() if which(*tag)]

    def end_job(self, job: int, grace: float = GRACE) -> None:
        """The job was removed: end its children (a purchase in flight is left to finish) and refuse it new ones."""
        with self._lock:
            self._gone.add(job)
            victims = self._cut(lambda j, kept: j == job and not kept)
        _end(victims, grace)

    def stop(self, grace: float = GRACE) -> None:
        """The engine is stopping: end every child except a purchase in flight, and refuse new ones."""
        with self._lock:
            self._stopping = True
            victims = self._cut(lambda j, kept: not kept)
        _end(victims, grace)

    def close(self, grace: float = GRACE) -> None:
        """End everything that is left, purchases included."""
        with self._lock:
            self._stopping = self._closed = True
            victims = self._cut(lambda j, kept: True)
        _end(victims, grace)


def together(calls: list[Callable[[], Any]], at_once: int = 4) -> list[Any]:
    """Run the calls side by side, at most `at_once` at a time, and give their results in order.

    Each runs on its own thread but for the same owner as the thread that asked, so the children it starts are
    tracked, and ended with the job or the engine, exactly like that thread's own. Every call is waited for; if any
    raised, the first one's exception (in the order given) is raised here."""
    if len(calls) < 2:
        return [c() for c in calls]
    owner, record = getattr(_local, "owner", None), trace.current()

    def as_owner(call: Callable[[], Any]) -> Any:
        _local.owner = owner  # a fresh thread of this pool: nothing to put back
        trace.adopt(record)   # and what it does is noted where the asking thread's is (see trace.py)
        return call()

    with ThreadPoolExecutor(max_workers=max(1, min(at_once, len(calls)))) as pool:
        waiting = [pool.submit(as_owner, c) for c in calls]
    return [w.result() for w in waiting]


def run(args: list[str], *, timeout: Optional[float] = None, capture_output: bool = False, **kw: Any) -> subprocess.CompletedProcess:
    """`subprocess.run` for the engine's children: same arguments, same result, same TimeoutExpired and OSError.

    The child is tracked as described in the module notes. Raises EngineStopping or JobCancelled instead of returning
    when the engine is stopping or the job this thread works for has been removed.
    """
    group, job, kept = getattr(_local, "owner", None) or (None, None, False)
    if capture_output:
        kw["stdout"] = kw["stderr"] = subprocess.PIPE
    if group is None:
        p = subprocess.Popen(args, **kw)
    else:
        with group._lock:  # started under the lock, so a stop can never miss a child that is just being born
            no = group._refusal(job, kept)
            if no is not None:
                raise no
            p = subprocess.Popen(args, **kw)
            group._live[p] = (job, kept)
    _adopt(p)
    no = None
    try:
        with p:
            try:
                out, err = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as e:
                p.kill()
                e.stdout, e.stderr = p.communicate()
                _note(args, f"stopped after {timeout:g} s without finishing", e.stderr, e.stdout)
                raise
            except BaseException:
                p.kill()
                raise
    finally:
        if group is not None:
            with group._lock:
                group._live.pop(p, None)
                no = group._refusal(job, kept)
    if no is not None:  # it was ended (or finished as the stop came): whatever it printed means nothing now
        raise no
    if p.returncode != 0:
        _note(args, f"ended with code {p.returncode}", err, out)
    return subprocess.CompletedProcess(args, p.returncode, out, err)


def spawn(args: list[str], **kw: Any) -> subprocess.Popen:
    """Start a child that stays: a helper kept for the session (the local voice's worker), talked to over its pipes.

    It belongs to the engine of the thread that starts it, not to the job whose work that thread is doing, so a
    removed job leaves it running; `stop` ends it like any other child, and it sits in the kill-on-close job object.
    Raises EngineStopping when the engine is stopping. The caller calls `release` once the child has ended."""
    group = (getattr(_local, "owner", None) or (None,))[0]
    if group is None:
        p = subprocess.Popen(args, **kw)
    else:
        with group._lock:
            if group._stopping:
                raise EngineStopping()
            p = subprocess.Popen(args, **kw)
            group._live[p] = (None, False)
            p._engine_group = group  # type: ignore[attr-defined]
    _adopt(p)
    return p


def release(p: subprocess.Popen) -> None:
    """A child started by `spawn` has ended (or been ended): stop tracking it."""
    group = getattr(p, "_engine_group", None)
    if group is not None:
        with group._lock:
            group._live.pop(p, None)


def _note(args: list[str], how: str, err: Any, out: Any) -> None:
    """Keep a child that ended badly for the problem report (trace.py): its command line and the end of what it
    printed. Costs nothing when no stage is being recorded."""
    if trace.current() is None:
        return
    said = trace.tail(err) or trace.tail(out)
    trace.note("program", command=trace.head(subprocess.list2cmdline([str(a) for a in args]), 6000), how=how, printed=said)


def carry(fn: Any) -> Any:
    """`fn`, wrapped so that on another thread (a pool) it still starts its children under the caller's owner.

    Whose work a thread is doing is kept per thread, so a helper thread would otherwise start children that a stop
    does not know about.
    """
    owner, record = getattr(_local, "owner", None), trace.current()

    def run_as(*args: Any, **kw: Any) -> Any:
        before, recorded = getattr(_local, "owner", None), trace.current()
        _local.owner = owner
        trace.adopt(record)
        try:
            return fn(*args, **kw)
        finally:
            _local.owner = before
            trace.adopt(recorded)

    return run_as
