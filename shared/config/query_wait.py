"""How long a service waits for the answer to one source query.

Read by every caller that is not the query router itself, so that an outer
service never stops waiting before the inner one has reported its result.
"""
from __future__ import annotations

from shared.config.bootstrap import system_snapshot_get


def source_query_wait_seconds(hops: int = 1) -> float:
    """The wait of a caller ``hops`` service calls away from the query router.

    The router lets a query run for the configured query timeout. Each call on
    the way out waits longer than the one it makes by the configured source
    connect timeout, the time the router may need before the query starts.
    """
    return float(
        system_snapshot_get("query.statement_timeout_seconds")
        + hops * system_snapshot_get("query.connect_timeout_seconds")
    )
