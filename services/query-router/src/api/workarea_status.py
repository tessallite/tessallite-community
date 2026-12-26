"""Deployment-wide working-table status for system administrators."""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import func, select, true
from sqlalchemy.exc import SQLAlchemyError

from shared.auth.middleware import CurrentUser, require_system_admin
from shared.db.runtime import RuntimeDatabaseUnavailable
from shared.db.runtime_workarea_contracts import (
    CAPACITY_ID,
    WorkareaCapacity,
    WorkareaGeneration,
    WorkareaGenerationState,
    published_reuse_enabled,
    session_factory_or_default,
    workarea_limits,
)

router = APIRouter(tags=["admin"])


class RuntimeWorkareaStateStatus(BaseModel):
    count: int
    oldest_age_seconds: int | None


class RuntimeWorkareaStatus(BaseModel):
    max_bytes: int
    reserved_bytes: int
    max_live_entries: int
    reserved_entries: int
    max_concurrent_builds: int
    active_builds: int
    operand_max_rows: int
    operand_max_bytes: int
    request_max_rows: int
    request_max_bytes: int
    updated_at: datetime | None = None
    states: dict[WorkareaGenerationState, RuntimeWorkareaStateStatus]
    stuck_builds: int
    published_reuse_enabled: bool
    reuse_window_seconds: int


def _unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "message": "The runtime database is unavailable.",
            "error_type": "runtime_database_unavailable",
        },
    )


@router.get("/admin/runtime-workarea", response_model=RuntimeWorkareaStatus)
async def runtime_workarea_status(
    _: CurrentUser = Depends(require_system_admin),
) -> RuntimeWorkareaStatus:
    limits = workarea_limits()
    generations = WorkareaGeneration
    building = WorkareaGenerationState.BUILDING.value
    by_state = (
        select(
            generations.state,
            func.count().label("count"),
            func.min(generations.created_at).label("oldest"),
            func.count().filter(
                generations.state == building,
                generations.orphan_purge_after <= func.statement_timestamp(),
            ).label("stuck"),
        )
        .group_by(generations.state)
        .subquery()
    )
    # Read both ledgers in one snapshot while reservation and cleanup continue.
    statement = (
        select(WorkareaCapacity, by_state, func.statement_timestamp())
        .select_from(WorkareaCapacity)
        .outerjoin(by_state, true())
        .where(WorkareaCapacity.capacity_id == CAPACITY_ID)
    )
    try:
        factory = await session_factory_or_default(None)
        async with factory() as session:
            rows = (await session.execute(statement)).all()
    except (RuntimeDatabaseUnavailable, SQLAlchemyError, OSError) as exc:
        raise _unavailable() from exc
    if not rows:
        raise _unavailable()
    capacity = rows[0][0]
    states = {
        state: RuntimeWorkareaStateStatus(count=0, oldest_age_seconds=None)
        for state in WorkareaGenerationState
    }
    stuck_builds = 0
    for _, state, count, oldest, stuck, observed_at in rows:
        if state is not None:
            states[WorkareaGenerationState(state)] = RuntimeWorkareaStateStatus(
                count=count,
                oldest_age_seconds=max(0, int((observed_at - oldest).total_seconds())),
            )
            stuck_builds += stuck
    return RuntimeWorkareaStatus(
        max_bytes=limits.max_bytes,
        reserved_bytes=int(capacity.reserved_bytes),
        max_live_entries=limits.max_live_entries,
        reserved_entries=int(capacity.reserved_entries),
        max_concurrent_builds=limits.max_concurrent_builds,
        active_builds=int(capacity.active_builds),
        operand_max_rows=limits.operand_max_rows,
        operand_max_bytes=limits.operand_max_bytes,
        request_max_rows=limits.request_max_rows,
        request_max_bytes=limits.request_max_bytes,
        updated_at=capacity.updated_at,
        states=states,
        stuck_builds=stuck_builds,
        published_reuse_enabled=published_reuse_enabled(),
        reuse_window_seconds=limits.admit_seconds,
    )
