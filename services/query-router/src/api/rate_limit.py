"""Shared admission for authenticated query-router HTTP requests."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import math
import time

from fastapi import HTTPException, Request, status

from shared.auth.middleware import CurrentServiceUser, CurrentUser
from shared.config.settings import get_settings
from shared.metrics import RATE_LIMIT_REJECTIONS
from shared.middleware.internal_bypass import has_gateway_query_admission


# Per replica. A bucket unused for a full refill interval is already full.
_buckets: OrderedDict[tuple[str, str], tuple[float, float]] = OrderedDict()
_buckets_lock = asyncio.Lock()


async def check_rate_limit(
    current_user: CurrentUser, *, gateway_request: Request | None = None,
) -> int:
    """Charge one request to the authenticated user within their tenant."""
    capacity = get_settings().HEADLESS_RATE_LIMIT
    if capacity <= 0 or isinstance(current_user, CurrentServiceUser):
        return capacity
    if gateway_request is not None and has_gateway_query_admission(gateway_request.headers):
        return capacity

    key = (current_user.tenant_id, current_user.user_id)
    refill_per_second = capacity / 60
    async with _buckets_lock:
        now = time.monotonic()
        while _buckets:
            oldest = next(iter(_buckets))
            if now - _buckets[oldest][1] < 60:
                break
            _buckets.popitem(last=False)
        tokens, last_refill = _buckets.pop(key, (capacity, now))
        tokens = min(capacity, tokens + (now - last_refill) * refill_per_second)
        if tokens < 1:
            _buckets[key] = (tokens, now)
            retry_after = math.ceil((1 - tokens) / refill_per_second)
            RATE_LIMIT_REJECTIONS.inc()
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded. Try again later.",
                headers={"Retry-After": str(retry_after), "X-RateLimit-Remaining": "0"},
            )
        remaining = tokens - 1
        _buckets[key] = (remaining, now)
        return int(remaining)
