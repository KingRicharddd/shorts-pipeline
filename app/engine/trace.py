"""What a stage did while it ran, kept so that a failure can show it: every model call with what was sent and the
raw reply, every child program that ended badly with the end of what it printed, and the facts a worker notes.

The local voice (localvoice.py) notes, as facts: every take with the words asked for, the words its listener heard,
the word match and the verdict (kept, made again and why); any trouble its worker had (out of memory, not started,
stopped, too slow) with the end of what the worker printed; and when the word check could not listen.

Nothing here is paid for or run again: the engine starts a `recording()` around a stage, the places that already
talk to the outside (`openrouter.chat`, `procs.run`) and the workers add to it with `note`, and when the stage
fails the list goes into the job's failure record and from there into the problem report (report.py). When no
recording is under way `note` does nothing, so everything else is unchanged.

Whose recording a thread adds to is kept per thread; `procs.together` and `procs.carry` hand it to their helper
threads the same way they hand over whose children are whose.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator, Optional

MAX_ITEMS = 80          # per run of a stage; the oldest are dropped first and counted
MAX_TEXT = 20_000       # characters kept of one prompt or one raw reply
MAX_TAIL = 3_000        # characters kept from the END of what a program printed (the error is at the end)

_local = threading.local()


class Trace:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: list[dict[str, Any]] = []
        self.dropped = 0

    def add(self, kind: str, **fields: Any) -> None:
        item = {"at": time.strftime("%H:%M:%S"), "kind": kind, **fields}
        with self._lock:
            self._items.append(item)
            if len(self._items) > MAX_ITEMS:
                del self._items[0]
                self.dropped += 1

    def items(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._items)


def current() -> Optional[Trace]:
    return getattr(_local, "trace", None)


def adopt(trace: Optional[Trace]) -> None:
    """Make this thread add to `trace` (a helper thread working for the one that is recording)."""
    _local.trace = trace


@contextmanager
def recording() -> Iterator[Trace]:
    """Everything noted by this thread (and its helpers) inside the block lands in the Trace this gives."""
    before = current()
    trace = _local.trace = Trace()
    try:
        yield trace
    finally:
        _local.trace = before


def note(kind: str, **fields: Any) -> None:
    trace = current()
    if trace is not None:
        trace.add(kind, **fields)


def head(text: Any, limit: int = MAX_TEXT) -> str:
    """The start of a long text, saying how much was left off."""
    s = text if isinstance(text, str) else str(text)
    return s if len(s) <= limit else s[:limit] + f"\n[... cut here: {len(s) - limit:,} more characters were not kept]"


def tail(text: Any, limit: int = MAX_TAIL) -> str:
    """The end of a long text, saying how much was left off."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    s = text if isinstance(text, str) else str(text or "")
    return s if len(s) <= limit else f"[the first {len(s) - limit:,} characters were not kept ...]\n" + s[-limit:]
