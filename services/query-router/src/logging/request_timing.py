"""End-to-end response timing for QueryLog.response_ms (Bug-9127).

``QueryLog.execution_ms`` is the route execution time measured inside the
query-router, and a cache re-serve records it as the 0 sentinel. Neither is the
time a user waited. This module measures that time for every request:

- the ASGI middleware stamps the moment the query-router received the request
  and reads the gateway's ``X-Tessallite-Gateway-Elapsed-Ms`` header, the time
  the gateway had already spent on this query before calling the router
  (authentication, catalogue refresh);
- ``current_response_ms()`` returns ``gateway_elapsed + router wall time so
  far``. ``log_query`` calls it when it writes the QueryLog row, so live and
  cache-hit rows both carry a real, nonzero measurement.

Outside a timed request (background jobs, tests that call handlers directly)
it returns None, never a fabricated number. The header only feeds telemetry;
it is clamped to a sane range and never affects routing, security or results.
"""
from __future__ import annotations

import contextvars
import time
from typing import Optional

from shared.config.settings import get_settings

GATEWAY_ELAPSED_HEADER = "x-tessallite-gateway-elapsed-ms"

# A request-scoped (started_monotonic, gateway_elapsed_ms) pair.
_REQUEST_TIMING: contextvars.ContextVar[Optional[tuple[float, int]]] = (
    contextvars.ContextVar("tessallite_request_timing", default=None)
)

def parse_gateway_elapsed_ms(raw: Optional[str]) -> int:
    """Parse the gateway header; absent or malformed means 0 (router-only)."""
    if not raw:
        return 0
    try:
        value = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(value, get_settings().QUERY_ROUTER_MAX_GATEWAY_ELAPSED_MS))


def begin_request(gateway_elapsed_ms: int = 0) -> contextvars.Token:
    """Start timing the current request. Returns the token for ``end_request``."""
    return _REQUEST_TIMING.set((time.monotonic(), int(gateway_elapsed_ms)))


def end_request(token: contextvars.Token) -> None:
    _REQUEST_TIMING.reset(token)


def current_response_ms() -> Optional[int]:
    """Gateway elapsed + router wall time so far, or None outside a request."""
    timing = _REQUEST_TIMING.get()
    if timing is None:
        return None
    started, gateway_elapsed_ms = timing
    router_ms = int((time.monotonic() - started) * 1000)
    # A request is never answered in zero time; 1 ms is the floor so a
    # measured row can never be mistaken for the old cache-hit 0 sentinel.
    return max(gateway_elapsed_ms + router_ms, 1)


class RequestTimingMiddleware:
    """Pure ASGI middleware: time every HTTP request for QueryLog.response_ms."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        raw = None
        for name, value in scope.get("headers") or ():
            if name.decode("latin-1").lower() == GATEWAY_ELAPSED_HEADER:
                raw = value.decode("latin-1")
                break
        token = begin_request(parse_gateway_elapsed_ms(raw))
        try:
            await self.app(scope, receive, send)
        finally:
            end_request(token)
