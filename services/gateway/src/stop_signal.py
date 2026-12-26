"""When the gateway's stop signal arrived, for its JDBC share of the shutdown grace.

uvicorn's graceful shutdown (``--timeout-graceful-shutdown``) waits only for its
own HTTP connections. The JDBC listener is a separate ``asyncio.Server``, so the
gateway needs the signal time to give JDBC sessions the same X seconds counted
from the signal (Bug-8438 owner ruling), not a second X after the HTTP drain.

``watch`` chains in front of the handler uvicorn installed, so uvicorn still
receives the signal. It works the same under the uvicorn CLI and under
``python -m src.main``. Outside the main thread no handler can be installed and
the stop time stays unknown.
"""
from __future__ import annotations

import asyncio
import signal
import time
from typing import Callable

_SIGNALS = (signal.SIGINT, signal.SIGTERM)


class StopSignal:
    """Records the first stop signal and runs ``on_stop`` on the event loop."""

    def __init__(self) -> None:
        self.at: float | None = None
        self._previous: dict[int, object] = {}

    def watch(self, loop: asyncio.AbstractEventLoop, on_stop: Callable[[], None]) -> None:
        def _handler(signum, frame):
            if self.at is None:
                self.at = time.monotonic()
                loop.call_soon_threadsafe(on_stop)
            previous = self._previous.get(signum)
            if callable(previous):
                previous(signum, frame)

        for sig in _SIGNALS:
            try:
                self._previous[sig] = signal.signal(sig, _handler)
            except ValueError:  # not the main thread
                return

    def restore(self) -> None:
        for sig, previous in self._previous.items():
            signal.signal(sig, previous)
        self._previous.clear()

    def seconds_left(self, grace: float) -> float:
        """Grace remaining since the signal; the whole grace if none was seen."""
        if self.at is None:
            return grace
        return max(0.0, self.at + grace - time.monotonic())
