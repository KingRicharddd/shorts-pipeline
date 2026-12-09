"""Shared test plumbing: temp engines, an in-process HTTP harness, polling, and an instrumented stage set."""
from __future__ import annotations

import http.client
import json
import shutil
import socket
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from typing import Any, Callable, Optional

from engine import popups, qc, topics
from engine.api import make_server
from engine.samples import REWRITES
from engine.scan import ChannelCheck
from engine.scheduler import Engine
from engine.stages import STAGES

TOKEN = "secret"


def wait_until(pred: Callable[[], Any], timeout: float = 8.0, step: float = 0.01, msg: str = "condition") -> Any:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(step)
    raise AssertionError(f"timed out waiting for {msg}")


def jobs_by(engine: Engine) -> dict[int, dict]:
    return {j["id"]: j for j in engine.state()["jobs"]}


def quiet(engine: Engine) -> None:
    """Pause every channel so the scan thread adds no candidates to a test that does not want them."""
    for c in engine.state()["channels"]:
        engine.set_channel_enabled(c["id"], False)


def quiet_topic_tools() -> topics.Tools:
    """Topic research with nothing behind it: YouTube lists nothing, and any other outside call is a test's mistake."""
    def never(*_a: Any) -> Any:
        raise AssertionError("a test reached for the network through topic research")
    return topics.Tools(search=lambda topic: [], details=never, feed=never, chat=never)


class FakeVoice:
    """Stands in for Higgsfield: writes a tiny file per take, charges `price`, records what it was asked."""

    label = "Fake voice"
    trim_blip = False  # its "audio" is not real audio, so there is nothing to analyse

    def __init__(self, price: float = 0.2, credits: Optional[float] = 100.0) -> None:
        self.price = price
        self.credits = credits
        self.quoted: list[str] = []
        self.made: list[str] = []
        self.error: Optional[Exception] = None

    def balance(self) -> Optional[float]:
        return self.credits

    def quote(self, text: str) -> float:
        self.quoted.append(text)
        return self.price

    def generate(self, text: str, dest) -> None:
        if self.error is not None:
            raise self.error
        self.made.append(text)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"ID3fake-audio:" + text.encode("utf-8"))
        if self.credits is not None:
            self.credits = round(self.credits - self.price, 3)


class EngineCase(unittest.TestCase):
    """Makes engines on a temp dir and always stops them."""

    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="engine-test-")
        self._engines: list[Engine] = []
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.addCleanup(self._stop_all)

    def _stop_all(self) -> None:
        for e in self._engines:
            e.stop()

    def engine(self, speed: float = 300.0, demo: bool = False, stages: Optional[list] = None, start: bool = True, data: Optional[str] = None,
               scanner: Optional[Callable] = None, scan_interval: float = 1800.0, voice_service: Any = None,
               topic_tools: Optional[topics.Tools] = None, approve_scripts: Optional[bool] = None, tries: Optional[int] = None) -> Engine:
        """`approve_scripts` and `tries` are for tests of one thing at a time: the stop at Script switched on (it is off
        by default), and one try per stage instead of three, so that a failure can be looked at as it sticks."""
        # Tests never touch the network: without a scanner of their own, every channel check finds nothing.
        e = Engine(data or self.dir, speed=speed, demo=demo, dev=True, stages=stages,
                   scanner=scanner or (lambda ch: ChannelCheck(ch["channel_id"], None, [])), scan_interval=scan_interval,
                   voice_service=voice_service or FakeVoice(), topic_tools=topic_tools or quiet_topic_tools())
        e.qc_tools = qc.Tools(off=True)  # the check of a rendered video asks a model: off, unless a test puts its own tools here
        e.popup_tools = popups.Tools(off=True)  # the pop-up pictures ask a model and the web: off, unless a test puts its own tools here
        self._engines.append(e)
        if approve_scripts is not None:
            e.set_approve_scripts(approve_scripts)
        if tries is not None:
            e.max_tries = tries
        if start:
            e.start()
        return e


class Harness(EngineCase):
    """An engine plus the real HTTP server on a free port, in this process."""

    def setUp(self) -> None:
        super().setUp()
        self.eng = self.engine(demo=False)
        self.server = make_server(self.eng, 0, TOKEN)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        self.addCleanup(self._close_server)

    def _close_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def call(self, method: str, path: str, body: Any = None, token: Optional[str] = TOKEN, headers: Optional[dict] = None) -> tuple[int, Any, dict]:
        h = dict(headers or {})
        if token is not None:
            h["X-Token"] = token
        data = None
        if body is not None:
            data = json.dumps(body)
            h["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=data, headers=h)
            r = conn.getresponse()
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None), dict(r.getheaders())
        finally:
            conn.close()


# -- instrumented stages ---------------------------------------------------------------------------
class Gauge:
    """Counts how many instrumented workers are inside their work() per lane, and the peaks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.cur = {"gpu": 0, "net": 0, "cpu": 0, "all": 0}
        self.peak = dict(self.cur)
        self.runs = {"gpu": 0, "net": 0, "cpu": 0}

    def enter(self, lane: str) -> None:
        with self._lock:
            self.cur[lane] += 1
            self.cur["all"] += 1
            self.runs[lane] += 1
            for k in self.cur:
                self.peak[k] = max(self.peak[k], self.cur[k])

    def leave(self, lane: str) -> None:
        with self._lock:
            self.cur[lane] -= 1
            self.cur["all"] -= 1

    def reset_peak(self) -> None:
        with self._lock:
            self.peak = dict(self.cur)


def instrumented_stages(gauge: Gauge, seconds: float = 0.06) -> list:
    """The real stage table with every fake worker swapped for one that only sleeps and reports concurrency.

    This is also a worked example of the swap a later phase does: same Stage, different `work`.
    """
    out = []
    for st in STAGES:
        if st.work is None:
            out.append(st)
            continue

        def work(job, ctx, _lane=st.lane, _gate=st.gate):
            gauge.enter(_lane)
            try:
                for _ in range(3):
                    ctx.sleep(seconds / 3)
                    ctx.progress(50)
                if _gate and not ctx.data.script().strip():
                    ctx.data.set_script(REWRITES[0])
            finally:
                gauge.leave(_lane)

        out.append(replace(st, work=work))
    return out


class SSEClient:
    """A bare-socket Server-Sent Events client, so a test can hang up for real and read with short timeouts."""

    def __init__(self, port: int, path: str) -> None:
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.sock.sendall(f"GET {path} HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n".encode())
        self.buf = b""
        head = self._until(b"\r\n\r\n", 5.0)
        if head is None:
            raise AssertionError("no response head")
        lines = head.decode("latin-1").split("\r\n")
        self.status = int(lines[0].split()[1])
        self.headers = {k.strip().lower(): v.strip() for k, v in (l.split(":", 1) for l in lines[1:] if ":" in l)}

    def _until(self, sep: bytes, timeout: float):
        end = time.monotonic() + timeout
        while sep not in self.buf:
            left = end - time.monotonic()
            if left <= 0:
                return None
            self.sock.settimeout(min(left, 0.2))
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                raise EOFError("server closed the stream")
            self.buf += chunk
        head, _, self.buf = self.buf.partition(sep)
        return head

    def next(self, timeout: float = 5.0):
        """Next frame as ("state", dict) or ("comment", text); None if nothing arrives in time."""
        raw = self._until(b"\n\n", timeout)
        if raw is None:
            return None
        text = raw.decode("utf-8")
        if text.startswith(":"):
            return ("comment", text[1:].strip())
        name, data = "message", ""
        for line in text.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data += line[5:].strip()
        return (name, json.loads(data))

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass
