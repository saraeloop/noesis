"""Invocation-local exception delivery outside episode and session ownership."""

from __future__ import annotations

import sys
from types import TracebackType
from typing import Never


def _reraise(error: Exception) -> Never:
    if sys.exception() is None:
        raise error
    # Inside a host except block, "raise error" would overwrite the graph's
    # own __context__. Throwing into a closed generator propagates the same
    # exception directly to the caller, without entering a generator frame
    # (which would translate StopIteration) or assigning exception attributes.
    closed = (None for _ in ())
    closed.close()
    closed.throw(error)
    raise AssertionError("closed generator returned")


def _chain_if_available(primary: BaseException, invocation: Exception) -> None:
    # Consult the built-in slots without calling a custom exception accessor.
    if (
        issubclass(type(primary), Exception) and primary is not invocation
        and vars(BaseException)["__cause__"].__get__(primary) is None
        and not vars(BaseException)["__suppress_context__"].__get__(primary)
    ):
        raise primary from invocation


class _GraphFailure:
    def __init__(self, enabled: bool) -> None:
        if type(enabled) is not bool:
            raise TypeError("raise_on_error must be a bool")
        self.enabled = enabled
        self.invocation: Exception | None = None
        self.recording: Exception | None = None

    def __enter__(self) -> _GraphFailure | None:
        return self if self.enabled else None

    def __exit__(
        self,
        kind: type[BaseException] | None,
        failure: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        invocation, recording = self.invocation, self.recording
        self.invocation = self.recording = None
        if invocation is None:
            return

        if failure is not None:
            # Preserve the escaping failure, including native cancellation.
            _chain_if_available(failure, invocation)
        elif recording is not None:
            # The runner recovered and finalized. Restore the recording error
            # as the active exception before chaining to keep its own context.
            try:
                _reraise(recording)
            except Exception as exc:
                _chain_if_available(exc, invocation)
                raise
        else:
            _reraise(invocation)
