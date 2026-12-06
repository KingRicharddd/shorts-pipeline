"""Exceptions shared by the store, the scheduler, the stage workers and the HTTP layer."""
from __future__ import annotations

from typing import Any, Optional


class ApiError(Exception):
    """A request that cannot be honoured. Becomes `{"error": message}` with this HTTP status."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class JobCancelled(Exception):
    """Raised inside a worker when its job was removed while it ran. Workers must not catch it."""


class EngineStopping(Exception):
    """Raised inside a worker (or any store call) once the engine is shutting down."""


class Failure(Exception):
    """A stage could not do its work, said in plain words that are shown to the user as they are.

    `retry` is the decision every failure carries: True when trying again by itself may help (the model answered
    badly, the network dropped, a download or a program failed), False when only the user can cure it (no credit,
    sign-in expired, the day's voice cap, a program that is not installed, a folder that is not there). The engine
    retries the first kind on its own and takes the second straight to `stuck`. Each `raise` says which it is; left
    unsaid it is True, the same as for an exception nobody expected.
    """

    retry = True

    def __init__(self, *args: Any, retry: Optional[bool] = None) -> None:
        super().__init__(*args)
        if retry is not None:
            self.retry = retry


class StageFailed(Exception):
    """Raised by `ctx.fail(note)`. `note` is shown to the user in plain words. `retry` as in Failure; `cause` is the
    exception behind it, when there was one, for the problem report."""

    def __init__(self, note: str, retry: bool = True, cause: Optional[BaseException] = None) -> None:
        super().__init__(note)
        self.note = note
        self.retry = retry
        self.cause = cause
