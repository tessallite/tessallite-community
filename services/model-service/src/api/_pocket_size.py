"""Pocket row count and the pocket.max_rows refusal for manual pockets.

The row count is a governed ``SELECT COUNT(*)`` over the pocket's defining SQL
(``pocket_count_sql``). Dry-run reports it under the modeller's own identity;
create and definition edits refuse a pocket above ``pocket.max_rows``, counted
by ``shared.pocket.cardinality`` under the refresh identity (owner decision
2026-11-08: "refuse future pockets"). The refresh ceiling in
``shared/pocket/refresh.py`` stays the post-build check; existing pockets are
not re-checked here.
"""
from __future__ import annotations

from typing import Awaitable, Callable
from uuid import UUID

from fastapi import HTTPException, status

from shared.config.bootstrap import system_snapshot_get
from shared.config.resolver import get_setting
from shared.db.session import SystemSessionLocal
from shared.pocket.cardinality import count_pocket_sql_rows
from shared.pocket.predicate_sql import pocket_count_sql

RouteQuery = Callable[..., Awaitable[dict]]


async def measure_pocket_rows(
    route_query: RouteQuery, model_id: UUID, sql: str, bearer: str, **group_context,
) -> int:
    """Row count of the pocket slice. Raises what ``route_query`` raises."""
    timeout_s = float(system_snapshot_get("gateway.router_client_timeout_xlong") or 300)
    result = await route_query(model_id, pocket_count_sql(sql, "__c"), bearer, timeout_s, **group_context)
    rows = result.get("rows") or []
    if len(rows) != 1 or rows[0].get("__c") is None:
        raise ValueError("The pocket row count returned no measured value")
    return int(rows[0]["__c"])


async def refuse_pocket_over_row_limit(
    db, model_id: UUID, sql: str, *, tenant_id: str, fact_group_id: UUID | None = None,
    bearer: str | None = None,
) -> None:
    """Refuse (409) a pocket whose slice exceeds pocket.max_rows, or whose size
    cannot be measured: the refresh ceiling fails closed the same way.

    Counted by the pocket cardinality owner under the identity refresh builds
    with, never the modeller's: their row security would undercount (Bug-13307).
    Call it before taking the model lock; the count waits on the source."""
    async with SystemSessionLocal() as sys_db:
        max_rows = int(await get_setting(
            "pocket.max_rows", system_session=sys_db, tenant_session=db, model_id=model_id,
        ))
    if max_rows <= 0:  # 0 or less disables the ceiling, as in refresh
        return
    try:
        row_count = await count_pocket_sql_rows(
            model_id, sql, tenant_id=tenant_id, fact_group_id=fact_group_id,
            bearer_token=bearer,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "POCKET_SIZE_UNKNOWN",
                "message": (
                    "The pocket's row count could not be measured, so it cannot be checked "
                    f"against pocket.max_rows ({max_rows}). {exc}"
                ),
                "max_rows": max_rows,
            },
        ) from exc
    if row_count > max_rows:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "POCKET_TOO_LARGE",
                "message": (
                    f"This pocket would hold {row_count} rows, more than pocket.max_rows "
                    f"({max_rows}). Narrow its filter, or raise pocket.max_rows."
                ),
                "row_count": row_count,
                "max_rows": max_rows,
            },
        )
