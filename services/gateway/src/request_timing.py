"""Gateway-side query timing (Bug-9127).

The query-router's ``execution_ms`` starts after the gateway has already
authenticated the caller and (for JDBC) refreshed the catalogue, so a
multi-second gateway delay was invisible to every response-time figure. The
gateway therefore times each query itself:

- ``begin_query()`` marks the start of a query (the first frontend message of a
  JDBC query cycle, or an HTTP request such as an XMLA Execute);
- ``gateway_elapsed_headers()`` gives the router call the time spent so far in
  ``X-Tessallite-Gateway-Elapsed-Ms``; the query-router adds its own wall time
  and stores the sum as ``QueryLog.response_ms``;
- ``finish_query()`` records the JDBC query-cycle histogram and clears the mark.

The mark lives in a context variable, so it follows the connection's task (and
the cancellable sub-task that performs the router call) without plumbing.
"""
from __future__ import annotations

import contextvars
import time
from typing import Optional

from shared.metrics import GATEWAY_JDBC_QUERY_DURATION

GATEWAY_ELAPSED_HEADER = "X-Tessallite-Gateway-Elapsed-Ms"

_QUERY_STARTED: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar(
    "tessallite_gateway_query_started", default=None
)


def begin_query() -> None:
    """Mark the start of a query, unless one is already being timed."""
    if _QUERY_STARTED.get() is None:
        _QUERY_STARTED.set(time.monotonic())


def elapsed_ms() -> Optional[int]:
    started = _QUERY_STARTED.get()
    if started is None:
        return None
    return int((time.monotonic() - started) * 1000)


def gateway_elapsed_headers() -> dict[str, str]:
    """The header that carries the gateway's elapsed time to the query-router."""
    ms = elapsed_ms()
    return {} if ms is None else {GATEWAY_ELAPSED_HEADER: str(ms)}


def finish_query() -> None:
    """End a JDBC query cycle: record its duration and clear the mark."""
    started = _QUERY_STARTED.get()
    if started is None:
        return
    GATEWAY_JDBC_QUERY_DURATION.observe(time.monotonic() - started)
    _QUERY_STARTED.set(None)


class GatewayRequestTimingMiddleware:
    """Pure ASGI middleware: every HTTP request (XMLA Execute, ...) is timed."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        token = _QUERY_STARTED.set(time.monotonic())
        try:
            await self.app(scope, receive, send)
        finally:
            _QUERY_STARTED.reset(token)
