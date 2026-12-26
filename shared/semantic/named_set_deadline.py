"""Time budget carried by the internal named-set reference lookup."""
from __future__ import annotations

import asyncio
import math
import time

NAMED_SET_DEADLINE_HEADER = "X-Tessallite-Named-Set-Deadline"


def received_deadline(value: str | None) -> float | None:
    """An upstream deadline can only shorten the receiver's own budget."""
    try:
        deadline = float(value)
    except (TypeError, ValueError):
        return None
    return deadline if math.isfinite(deadline) else None


def lookup_deadline(timeout: float, upstream: float | None = None) -> float:
    local = time.time() + timeout
    return min(local, upstream) if upstream is not None else local


def binding_deadline(timeout: float, upstream: float | None) -> float:
    now = time.time()
    deadline = lookup_deadline(timeout, upstream)
    # Leave time for dependency admission, serialization and the HTTP reply.
    return deadline - min(1.0, max(0.0, deadline - now) / 10)


def deadline_timeout(deadline: float | None) -> asyncio.Timeout:
    # Use wall time on the wire and the loop's monotonic clock for waiting.
    remaining = deadline - time.time() if deadline is not None else None
    return asyncio.timeout(remaining)
