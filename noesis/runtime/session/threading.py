"""Thread and task admission for NoesisSession."""

from __future__ import annotations

from contextlib import contextmanager
from threading import RLock
from typing import Iterator

from noesis.domain.run_lifecycle import RunLifecycleError

__all__ = ["SessionLock"]


class SessionLock:
    """Queue fresh synchronous work across threads, never re-enter a running session."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._active = False

    @contextmanager
    def scoped(self, *, wait: bool = False) -> Iterator[None]:
        if not self._lock.acquire(blocking=wait):
            raise RunLifecycleError("session busy")
        try:
            # Another task on this thread can acquire an RLock during an await.
            if self._active:
                raise RunLifecycleError("session busy")
            self._active = True
            try:
                yield
            finally:
                self._active = False
        finally:
            self._lock.release()
