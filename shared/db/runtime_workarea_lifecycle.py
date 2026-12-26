"""Capacity admission and bounded lifecycle cleanup for runtime workareas."""
from __future__ import annotations

import asyncio
import random
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shared.config.settings import get_settings
from shared.db.runtime import RuntimeDatabaseUnavailable
from shared.db.runtime_workarea_contracts import (
    CAPACITY_ID,
    WorkareaBusy,
    WorkareaCapacity,
    WorkareaCapacityExceeded,
    WorkareaCleanupSummary,
    WorkareaGeneration,
    WorkareaGenerationState,
    WorkareaLimits,
    WorkareaReservation,
    WorkareaStateError,
    assert_preview_workarea_cleanup,
    now_utc,
    session_factory_or_default,
    uuid_value,
    workarea_limits,
)
from shared.db.runtime_workarea_relations import drop_relation as drop_runtime_relation
from shared.dry_run_write_fence import in_dry_run_write_fence, refuse_under_dry_run
from shared.physical_retirement import complete_physical_retirement
from shared.process_presence import current_owner


def _bounded_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"workarea {field_name} must be an integer")
    return value


async def read_database_started_at(session: AsyncSession) -> datetime:
    """Read PostgreSQL's current server-start identity on this connection."""
    result = await session.execute(text("SELECT pg_postmaster_start_time()"))
    value = result.scalar_one()
    if not isinstance(value, datetime):
        raise RuntimeDatabaseUnavailable(
            "runtime database did not return its PostgreSQL start timestamp"
        )
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _row_is_due(
    generation: WorkareaGeneration,
    *,
    now: datetime,
    database_started_at: datetime,
) -> bool:
    if generation.state == WorkareaGenerationState.RETIRED.value:
        return False
    retry_after = generation.cleanup_retry_after
    if retry_after is not None and retry_after > now:
        return False
    if (
        generation.database_started_at is not None
        and generation.database_started_at != database_started_at
    ):
        return True
    if generation.state == WorkareaGenerationState.BUILDING.value:
        return (
            generation.orphan_purge_after is not None
            and generation.orphan_purge_after <= now
        )
    if generation.state == WorkareaGenerationState.PUBLISHED.value:
        return (
            generation.purge_after is not None and generation.purge_after <= now
        )
    return generation.state == WorkareaGenerationState.EVICTING.value



def _request_row_budget(
    generation: WorkareaGeneration, *, operand_max_rows: int
) -> int:
    """Fail-closed row contribution of one holding generation for a request."""
    if generation.state == WorkareaGenerationState.PUBLISHED.value:
        return int(generation.row_count or 0)
    # BUILDING / EVICTING still hold capacity: prefer measured row_count,
    # else the rows this generation reserved, else the whole operand budget.
    if generation.row_count is not None:
        return int(generation.row_count)
    if getattr(generation, "reserved_rows", None) is not None:
        return int(generation.reserved_rows)
    return int(operand_max_rows)


def require_free_workarea(
    capacity: WorkareaCapacity, limits: WorkareaLimits, *, byte_count: int, entries: int,
) -> None:
    """Raise ``WorkareaBusy`` unless the space, the entries and one build place are free."""
    if int(capacity.reserved_bytes) + byte_count > limits.max_bytes:
        raise WorkareaBusy("runtime workarea byte capacity is exhausted")
    if int(capacity.reserved_entries) + entries > limits.max_live_entries:
        raise WorkareaBusy("runtime workarea live-entry capacity is exhausted")
    if int(capacity.active_builds) + 1 > limits.max_concurrent_builds:
        raise WorkareaBusy("runtime workarea build capacity is exhausted")


_T = TypeVar("_T")


async def wait_for_workarea(attempt: Callable[[], Awaitable[_T]]) -> _T:
    """Repeat ``attempt`` while other requests hold the workarea, for a limited time.

    Only ``WorkareaBusy`` is repeated: a request that is itself too large is
    refused at once. ``attempt`` must not hold a transaction between calls.
    """
    deadline = time.monotonic() + get_settings().RUNTIME_WORKAREA_BUSY_WAIT_SECONDS
    while True:
        try:
            return await attempt()
        except WorkareaBusy:
            if time.monotonic() >= deadline:
                raise
        # Uneven pauses, so that waiting requests do not all ask together.
        await asyncio.sleep(random.uniform(0.1, 0.3))


async def reserve_workarea_generation(
    *,
    tenant_id: str,
    project_id: Any,
    model_id: Any,
    request_id: Any | None = None,
    origin_step_id: Any | None = None,
    reserved_bytes: int | None = None,
    row_limit: int | None = None,
    limits: WorkareaLimits | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    semantic_fingerprint: str | None = None,
    schema_fingerprint: str | None = None,
    comparison_unavailable: bool = False,
) -> WorkareaReservation:
    """Atomically reserve capacity and create one BUILDING generation row for
    one composite operand's result (a whole composite answer is never kept)."""
    refuse_under_dry_run("reserve a runtime working table")
    if not isinstance(comparison_unavailable, bool):
        raise TypeError("workarea comparison_unavailable must be a Boolean")
    selected_limits = limits or workarea_limits()
    bytes_to_reserve = (
        selected_limits.operand_max_bytes
        if reserved_bytes is None
        else _bounded_int(reserved_bytes, "reserved_bytes")
    )
    rows_allowed = (
        selected_limits.operand_max_rows
        if row_limit is None
        else _bounded_int(row_limit, "row_limit")
    )
    if bytes_to_reserve <= 0 or bytes_to_reserve > selected_limits.operand_max_bytes:
        raise WorkareaCapacityExceeded("requested workarea bytes exceed the operand limit")
    if rows_allowed <= 0 or rows_allowed > selected_limits.operand_max_rows:
        raise WorkareaCapacityExceeded("requested workarea rows exceed the operand limit")
    if not str(tenant_id).strip():
        raise ValueError("workarea tenant_id is required")
    project_uuid = uuid_value(project_id, "project_id")
    model_uuid = uuid_value(model_id, "model_id")
    request_uuid = (
        uuid_value(request_id, "request_id") if request_id is not None else uuid.uuid4()
    )
    origin_uuid = (
        uuid_value(origin_step_id, "origin_step_id")
        if origin_step_id is not None
        else uuid.uuid4()
    )
    generation_uuid = uuid.uuid4()
    relation_name = f"operand_{generation_uuid.hex}"
    created_at = now_utc()
    orphan_purge_after = created_at + timedelta(
        seconds=selected_limits.orphan_safety_seconds
    )
    factory = await session_factory_or_default(session_factory)
    async with factory() as session:
        async with session.begin():
            capacity = await session.get(
                WorkareaCapacity,
                CAPACITY_ID,
                with_for_update=True,
            )
            if capacity is None:
                raise RuntimeDatabaseUnavailable(
                    "runtime workarea capacity metadata is not initialized"
                )
            current_bytes = int(capacity.reserved_bytes)
            current_entries = int(capacity.reserved_entries)
            current_builds = int(capacity.active_builds)
            require_free_workarea(
                capacity, selected_limits, byte_count=bytes_to_reserve, entries=1,
            )

            # EXT-R1 §5.2: per-request cumulative capacity across multi-operand
            # reservations. Scoped to request_id; does not change the global ledger.
            holding_states = (
                WorkareaGenerationState.BUILDING.value,
                WorkareaGenerationState.PUBLISHED.value,
                WorkareaGenerationState.EVICTING.value,
            )
            existing_for_request = list(
                (
                    await session.execute(
                        select(WorkareaGeneration).where(
                            WorkareaGeneration.request_id == request_uuid,
                            WorkareaGeneration.state.in_(holding_states),
                        )
                    )
                )
                .scalars()
                .all()
            )
            existing_request_bytes = sum(
                int(generation.reserved_bytes) for generation in existing_for_request
            )
            if (
                existing_request_bytes + bytes_to_reserve
                > selected_limits.request_max_bytes
            ):
                raise WorkareaCapacityExceeded(
                    "request cumulative workarea byte capacity would exceed the request limit"
                )

            existing_request_rows = sum(
                _request_row_budget(
                    generation, operand_max_rows=selected_limits.operand_max_rows
                )
                for generation in existing_for_request
            )
            if existing_request_rows + rows_allowed > selected_limits.request_max_rows:
                raise WorkareaCapacityExceeded(
                    "request cumulative workarea row capacity would exceed the request limit"
                )

            from shared.workarea_physical_selection import (
                normalize_semantic_fingerprint,
            )

            # Bug-10314: record the incarnation the data is built in.
            built_in = await read_database_started_at(session)
            generation = WorkareaGeneration(
                generation_id=generation_uuid,
                tenant_id=str(tenant_id),
                project_id=project_uuid,
                model_id=model_uuid,
                request_id=request_uuid,
                origin_step_id=origin_uuid,
                relation_name=relation_name,
                relation_kind="operand",
                state=WorkareaGenerationState.BUILDING.value,
                reserved_bytes=bytes_to_reserve,
                reserved_rows=rows_allowed,
                row_count=None,
                byte_count=None,
                comparison_unavailable=comparison_unavailable,
                receipt_id=None,
                created_at=created_at,
                finalized_at=None,
                database_started_at=built_in,
                orphan_purge_after=orphan_purge_after,
                admit_until=None,
                purge_after=None,
                cleanup_claimed_at=None,
                cleanup_retry_after=None,
                semantic_fingerprint=normalize_semantic_fingerprint(
                    semantic_fingerprint
                ),
                schema_fingerprint=normalize_semantic_fingerprint(schema_fingerprint),
            )
            session.add(generation)
            capacity.reserved_bytes = current_bytes + bytes_to_reserve
            capacity.reserved_entries = current_entries + 1
            capacity.active_builds = current_builds + 1
            capacity.updated_at = now_utc()
            await session.flush()
    return WorkareaReservation(
        generation_id=generation_uuid,
        relation_name=relation_name,
        tenant_id=str(tenant_id),
        project_id=project_uuid,
        model_id=model_uuid,
        request_id=request_uuid,
        origin_step_id=origin_uuid,
        reserved_bytes=bytes_to_reserve,
        row_limit=rows_allowed,
        # Writes are held to what was reserved, as rows are (T20-R1-04): the full
        # operand cap would let a request exceed its request cap unaccounted.
        byte_limit=bytes_to_reserve,
        insert_batch_rows=selected_limits.insert_batch_rows,
        database_started_at=built_in,
    )


async def read_workarea_generation(
    generation_id: Any,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> WorkareaGeneration | None:
    """Read one generation by its immutable identity."""
    factory = await session_factory_or_default(session_factory)
    generation_uuid = uuid_value(generation_id, "generation_id")
    async with factory() as session:
        return await session.get(WorkareaGeneration, generation_uuid)


async def release_workarea_build_slot(
    generation_id: Any,
    usage: Any,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    """Release one generation's concurrent-build slot once its relation is built.

    The measured rows and bytes are recorded in the same locked transaction,
    and the byte reservation is lowered to the measured size. A recorded
    ``row_count`` is the marker that this has happened, so neither a repeated
    call nor publication or eviction releases the slot or the bytes a second
    time. The measured bytes and the entry stay reserved until retirement. A
    request therefore holds one build slot, and one unmeasured byte
    reservation, at a time however many operands it stages.
    """
    refuse_under_dry_run("release a runtime working-table build slot")
    factory = await session_factory_or_default(session_factory)
    generation_uuid = uuid_value(generation_id, "generation_id")
    async with factory() as session:
        async with session.begin():
            capacity = await session.get(
                WorkareaCapacity,
                CAPACITY_ID,
                with_for_update=True,
            )
            generation = await session.get(
                WorkareaGeneration,
                generation_uuid,
                with_for_update=True,
            )
            if capacity is None or generation is None:
                raise WorkareaStateError("workarea generation metadata is missing")
            if generation.state != WorkareaGenerationState.BUILDING.value:
                raise WorkareaStateError("workarea generation changed during its build")
            if generation.row_count is not None:
                return
            if int(capacity.active_builds) < 1:
                raise WorkareaStateError("workarea capacity build accounting is corrupt")
            promised_bytes = int(generation.reserved_bytes)
            if int(capacity.reserved_bytes) < promised_bytes:
                raise WorkareaStateError("workarea capacity byte accounting is corrupt")
            capacity.reserved_bytes = (
                int(capacity.reserved_bytes) - promised_bytes + int(usage.byte_count)
            )
            capacity.active_builds = int(capacity.active_builds) - 1
            capacity.updated_at = now_utc()
            generation.reserved_bytes = int(usage.byte_count)
            generation.row_count = int(usage.row_count)
            generation.byte_count = int(usage.byte_count)
            await session.flush()


async def _release_claimed_generation(
    generation_id: uuid.UUID,
    *,
    claimed_at: datetime,
    factory: async_sessionmaker[AsyncSession],
) -> WorkareaGeneration:
    async with factory() as session:
        async with session.begin():
            capacity = await session.get(
                WorkareaCapacity,
                CAPACITY_ID,
                with_for_update=True,
            )
            generation = await session.get(
                WorkareaGeneration,
                generation_id,
                with_for_update=True,
            )
            if capacity is None or generation is None:
                raise WorkareaStateError("workarea generation metadata is missing")
            state = WorkareaGenerationState(generation.state)
            if state is WorkareaGenerationState.RETIRED:
                return generation
            assert_preview_workarea_cleanup(generation)
            if state is not WorkareaGenerationState.EVICTING:
                raise WorkareaStateError("workarea generation changed during eviction")
            if generation.cleanup_claimed_at != claimed_at:
                raise WorkareaStateError("workarea cleanup claim changed during eviction")
            bytes_to_release = int(generation.reserved_bytes)
            builds_to_release = 1 if generation.row_count is None else 0
            if int(capacity.reserved_bytes) < bytes_to_release:
                raise WorkareaStateError("workarea capacity byte accounting is corrupt")
            if int(capacity.reserved_entries) < 1:
                raise WorkareaStateError("workarea capacity entry accounting is corrupt")
            if int(capacity.active_builds) < builds_to_release:
                raise WorkareaStateError("workarea capacity build accounting is corrupt")
            capacity.reserved_bytes = int(capacity.reserved_bytes) - bytes_to_release
            capacity.reserved_entries = int(capacity.reserved_entries) - 1
            capacity.active_builds = int(capacity.active_builds) - builds_to_release
            capacity.updated_at = now_utc()
            generation.state = WorkareaGenerationState.RETIRED.value
            generation.finalized_at = now_utc()
            generation.cleanup_claimed_at = None
            generation.cleanup_retry_after = None
            await session.flush()
    return generation


async def _schedule_claim_retry(
    generation_id: uuid.UUID,
    *,
    claimed_at: datetime,
    retry_after: datetime,
    factory: async_sessionmaker[AsyncSession],
) -> None:
    async with factory() as session:
        async with session.begin():
            generation = await session.get(
                WorkareaGeneration,
                generation_id,
                with_for_update=True,
            )
            if generation is None:
                return
            if (
                generation.state == WorkareaGenerationState.EVICTING.value
                and generation.cleanup_claimed_at == claimed_at
            ):
                assert_preview_workarea_cleanup(generation)
                generation.cleanup_claimed_at = None
                generation.cleanup_retry_after = retry_after
                await session.flush()


async def retire_workarea_generation(
    generation_id: Any,
    *,
    drop_relation: bool = True,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    limits: WorkareaLimits | None = None,
    abandoned_by: uuid.UUID | None = None,
    unowned: bool = False,
) -> WorkareaGeneration:
    """Drop one generation, releasing capacity only after the drop succeeds.

    ``abandoned_by`` makes the call a restart-recovery claim for the work of
    that ended process. It retires the generation only if, under the row
    lock, it is still a build or a held cleanup claim of that process
    (whatever its retry window). ``unowned`` makes it the startup claim for a
    build that records no process (written before ownership was recorded).
    A generation that has published since, or whose cleanup another process
    has claimed, is returned unchanged, and so is one whose row is locked:
    its relation is being built or its state is changing, so its process is
    still working on it.
    """
    recovery = abandoned_by is not None or unowned
    preview = in_dry_run_write_fence()
    if preview and (recovery or not drop_relation):
        refuse_under_dry_run("claim runtime working-table retirement")
    selected_limits = limits or workarea_limits()
    factory = await session_factory_or_default(session_factory)
    generation_uuid = uuid_value(generation_id, "generation_id")
    relation_name: str | None = None
    claimed_at: datetime | None = None
    async with factory() as session:
        async with session.begin():
            capacity = await session.get(
                WorkareaCapacity,
                CAPACITY_ID,
                with_for_update=True,
            )
            generation = await session.get(
                WorkareaGeneration,
                generation_uuid,
                with_for_update={"skip_locked": True} if recovery else True,
            )
            assert_preview_workarea_cleanup(generation)
            if generation is None and recovery:
                unchanged = await session.get(WorkareaGeneration, generation_uuid)
                if unchanged is not None:
                    return unchanged
            if capacity is None or generation is None:
                raise WorkareaStateError("workarea generation metadata is missing")
            relation_name = generation.relation_name
            state = WorkareaGenerationState(generation.state)
            if state is WorkareaGenerationState.RETIRED:
                return generation
            if state not in {
                WorkareaGenerationState.BUILDING,
                WorkareaGenerationState.PUBLISHED,
                WorkareaGenerationState.EVICTING,
            }:
                raise WorkareaStateError("unknown workarea generation state")
            now = now_utc()
            if unowned:
                if (state is not WorkareaGenerationState.BUILDING
                        or generation.owner_process_id is not None):
                    return generation
            elif abandoned_by is not None:
                in_flight = state is WorkareaGenerationState.BUILDING or (
                    state is WorkareaGenerationState.EVICTING
                    and generation.cleanup_claimed_at is not None
                )
                if not in_flight or generation.owner_process_id != abandoned_by:
                    return generation
            elif (
                state is WorkareaGenerationState.EVICTING
                and generation.cleanup_retry_after is not None
                and generation.cleanup_retry_after > now
            ):
                return generation
            claimed_at = now
            generation.state = WorkareaGenerationState.EVICTING.value
            generation.finalized_at = now
            generation.cleanup_claimed_at = claimed_at
            generation.owner_process_id = current_owner()
            generation.cleanup_retry_after = now + timedelta(
                seconds=selected_limits.cleanup_interval_seconds
            )
            await session.flush()
    if not drop_relation:
        return generation
    if relation_name is not None and claimed_at is not None:
        async def _release_after_drop() -> None:
            nonlocal generation
            generation = await _release_claimed_generation(
                generation_uuid,
                claimed_at=claimed_at,
                factory=factory,
            )

        async def _retry_after_drop(_failure: Exception | None) -> None:
            await _schedule_claim_retry(
                generation_uuid,
                claimed_at=claimed_at,
                retry_after=now_utc()
                + timedelta(seconds=selected_limits.cleanup_interval_seconds),
                factory=factory,
            )

        await complete_physical_retirement(
            lambda: drop_runtime_relation(
                relation_name,
                session_factory=factory,
                preview_claimed_at=claimed_at if preview else None,
            ),
            on_success=_release_after_drop,
            on_failure=_retry_after_drop,
        )
        return generation
    raise WorkareaStateError("workarea generation relation identity is missing")




async def lookup_reusable_workarea_generation(
    *,
    tenant_id: str,
    project_id: Any,
    model_id: Any,
    semantic_fingerprint: str,
    expected_columns: Any | None = None,
    schema_fingerprint: str | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    limits: WorkareaLimits | None = None,
    now: datetime | None = None,
) -> WorkareaGeneration | None:
    """P4.2: find a published working table still inside its admission window.

    Returns ``None`` on miss (including physical probe failure) so the caller
    rebuilds. Never returns a generation past ``admit_until`` or closed by a
    covering aggregate.
    """
    refuse_under_dry_run("admit a reusable runtime working table")
    from shared.workarea_physical_selection import (
        normalize_semantic_fingerprint,
        select_workarea_relation,
    )

    fingerprint = normalize_semantic_fingerprint(semantic_fingerprint)
    if fingerprint is None:
        return None
    if not str(tenant_id).strip():
        raise ValueError("workarea tenant_id is required")
    project_uuid = uuid_value(project_id, "project_id")
    model_uuid = uuid_value(model_id, "model_id")
    when = now or now_utc()
    reuse_window = timedelta(seconds=(limits or workarea_limits()).admit_seconds)
    schema_fp = normalize_semantic_fingerprint(schema_fingerprint)
    factory = await session_factory_or_default(session_factory)
    async with factory() as session:
        # Bug-10042 / EXT-R1 F04: UNLOGGED relations truncate on crash while
        # definitions remain. Fence against the live PostgreSQL start identity
        # before treating a candidate as selectable.
        live_started_at = await read_database_started_at(session)
        stmt = (
            select(WorkareaGeneration)
            .where(
                WorkareaGeneration.tenant_id == str(tenant_id),
                WorkareaGeneration.project_id == project_uuid,
                WorkareaGeneration.model_id == model_uuid,
                WorkareaGeneration.semantic_fingerprint == fingerprint,
                WorkareaGeneration.state == WorkareaGenerationState.PUBLISHED.value,
                WorkareaGeneration.admit_until > when,
                WorkareaGeneration.finalized_at > when - reuse_window,
            )
            .order_by(WorkareaGeneration.finalized_at.desc())
            .limit(8)
        )
        rows = list((await session.execute(stmt)).scalars().all())
        for generation in rows:
            if generation.database_started_at is None:
                continue
            if generation.database_started_at != live_started_at:
                continue
            if (
                schema_fp is not None
                and generation.schema_fingerprint is not None
                and generation.schema_fingerprint != schema_fp
            ):
                continue
            verdict = await select_workarea_relation(
                session,
                generation.relation_name,
                expected_columns=expected_columns,
            )
            if verdict.ok:
                # Give the sweep and admission one point of coordination. A
                # physical probe can still succeed after a sweep claims the row
                # but before it drops the relation. Recheck both deadlines and
                # state in the same write that protects this reader from eviction.
                admitted_at = now if now is not None else func.clock_timestamp()
                admitted = (await session.execute(
                    update(WorkareaGeneration)
                    .where(
                        WorkareaGeneration.generation_id == generation.generation_id,
                        WorkareaGeneration.state == WorkareaGenerationState.PUBLISHED.value,
                        WorkareaGeneration.admit_until > admitted_at,
                        WorkareaGeneration.finalized_at > admitted_at - reuse_window,
                    )
                    .values(last_used_at=func.greatest(WorkareaGeneration.last_used_at, admitted_at))
                    .returning(WorkareaGeneration)
                    .execution_options(populate_existing=True, synchronize_session=False)
                )).scalar_one_or_none()
                if admitted is not None:
                    await session.commit()
                    return admitted
                continue
            # Planning miss / schema mismatch → try next candidate.
            if verdict.planning_miss:
                continue
            # Unavailable probe: do not invent a hit.
            return None
    return None


def reservation_from_published_generation(
    generation: WorkareaGeneration,
    *,
    request_id: Any,
    origin_step_id: Any,
    limits: WorkareaLimits | None = None,
) -> WorkareaReservation:
    """Build a reused reservation that must not drop the shared relation."""
    selected = limits or workarea_limits()
    return WorkareaReservation(
        generation_id=generation.generation_id,
        relation_name=generation.relation_name,
        tenant_id=str(generation.tenant_id),
        project_id=generation.project_id,
        model_id=generation.model_id,
        request_id=uuid_value(request_id, "request_id"),
        origin_step_id=uuid_value(origin_step_id, "origin_step_id"),
        reserved_bytes=int(generation.byte_count or generation.reserved_bytes or 0),
        row_limit=selected.operand_max_rows,
        byte_limit=selected.operand_max_bytes,
        insert_batch_rows=selected.insert_batch_rows,
        reused=True,
        database_started_at=getattr(generation, "database_started_at", None),
    )


async def close_workarea_admission_for_model(
    model_id: Any,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    closed_at: datetime | None = None,
    limits: WorkareaLimits | None = None,
) -> int:
    """P4.2: stop choosing published working tables for this model.

    When a covering aggregate becomes ready to serve, published workarea
    generations must leave the admission window immediately. Physical deletion
    remains asynchronous via the existing cleanup sweep (no planner lock, no
    sync drop here).
    """
    refuse_under_dry_run("close runtime working-table admission")
    model_uuid = uuid_value(model_id, "model_id")
    when = closed_at or now_utc()
    grace = (limits or workarea_limits()).cleanup_grace
    factory = await session_factory_or_default(session_factory)
    async with factory() as session:
        async with session.begin():
            result = await session.execute(
                update(WorkareaGeneration)
                .where(
                    WorkareaGeneration.model_id == model_uuid,
                    WorkareaGeneration.state
                    == WorkareaGenerationState.PUBLISHED.value,
                    (
                        (WorkareaGeneration.admit_until.is_(None))
                        | (WorkareaGeneration.admit_until > when)
                    ),
                )
                .values(
                    admit_until=when,
                    purge_after=func.least(
                        WorkareaGeneration.purge_after,
                        func.greatest(WorkareaGeneration.last_used_at, when) + grace,
                    ),
                )
                .returning(WorkareaGeneration.generation_id)
            )
            closed = list(result.scalars().all())
    return len(closed)


#: Lane 5: reusable working tables live for their TTL; when the workarea passes the
#: high-water mark (bytes or entries) the cleanup sweep evicts the least recently
#: used published tables until the projection is under the low-water mark. The
#: marks are settings (``WorkareaLimits.pressure_*``, Bug-10575).


async def _pressure_eviction_candidates(
    session: AsyncSession,
    *,
    already: list[WorkareaGeneration],
    now: datetime,
    limits: WorkareaLimits,
) -> list[WorkareaGeneration]:
    """Least-recently-used PUBLISHED generations to evict under capacity pressure.

    A generation used within the admitted-request completion margin may still be
    read by an in-flight request and is never chosen.
    """
    capacity = await session.get(WorkareaCapacity, CAPACITY_ID)
    if capacity is None:
        return []
    claimed_ids = {g.generation_id for g in already}
    freed_bytes = sum(int(g.reserved_bytes or 0) for g in already)
    freed_entries = len(already)
    bytes_now = int(capacity.reserved_bytes) - freed_bytes
    entries_now = int(capacity.reserved_entries) - freed_entries
    if (
        bytes_now <= limits.pressure_high_water * limits.max_bytes
        and entries_now <= limits.pressure_high_water * limits.max_live_entries
    ):
        return []
    last_use = func.coalesce(WorkareaGeneration.last_used_at, WorkareaGeneration.finalized_at)
    stmt = (
        select(WorkareaGeneration)
        .where(
            WorkareaGeneration.state == WorkareaGenerationState.PUBLISHED.value,
            last_use < now - timedelta(seconds=limits.completion_margin_seconds),
            or_(
                WorkareaGeneration.cleanup_retry_after.is_(None),
                WorkareaGeneration.cleanup_retry_after <= now,
            ),
        )
        .order_by(last_use)
        .limit(limits.cleanup_batch_size)
        .with_for_update(skip_locked=True)
    )
    chosen: list[WorkareaGeneration] = []
    for generation in (await session.execute(stmt)).scalars().all():
        if generation.generation_id in claimed_ids:
            continue
        if (
            bytes_now <= limits.pressure_low_water * limits.max_bytes
            and entries_now <= limits.pressure_low_water * limits.max_live_entries
        ):
            break
        chosen.append(generation)
        bytes_now -= int(generation.reserved_bytes or 0)
        entries_now -= 1
    return chosen


async def cleanup_due_workarea_generations(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    limits: WorkareaLimits | None = None,
) -> WorkareaCleanupSummary:
    """Claim and physically clean due workareas without a planner-held lock."""
    refuse_under_dry_run("sweep runtime working tables")
    selected_limits = limits or workarea_limits()
    factory = await session_factory_or_default(session_factory)
    now = now_utc()
    claimed: list[tuple[uuid.UUID, str, datetime]] = []
    async with factory() as session:
        async with session.begin():
            database_started_at = await read_database_started_at(session)
            due = or_(
                and_(
                    WorkareaGeneration.state
                    == WorkareaGenerationState.BUILDING.value,
                    WorkareaGeneration.orphan_purge_after <= now,
                ),
                and_(
                    WorkareaGeneration.state
                    == WorkareaGenerationState.PUBLISHED.value,
                    WorkareaGeneration.purge_after <= now,
                ),
                WorkareaGeneration.state == WorkareaGenerationState.EVICTING.value,
                and_(
                    WorkareaGeneration.database_started_at.is_not(None),
                    WorkareaGeneration.database_started_at != database_started_at,
                ),
            )
            stmt = (
                select(WorkareaGeneration)
                .where(
                    WorkareaGeneration.state != WorkareaGenerationState.RETIRED.value,
                    due,
                    or_(
                        WorkareaGeneration.cleanup_retry_after.is_(None),
                        WorkareaGeneration.cleanup_retry_after <= now,
                    ),
                )
                .order_by(WorkareaGeneration.created_at)
                .limit(selected_limits.cleanup_batch_size)
                .with_for_update(skip_locked=True)
            )
            rows = list((await session.execute(stmt)).scalars().all())
            rows = [
                generation for generation in rows
                if _row_is_due(generation, now=now, database_started_at=database_started_at)
            ]
            rows += await _pressure_eviction_candidates(
                session,
                already=rows,
                now=now,
                limits=selected_limits,
            )
            for generation in rows:
                claimed_at = now_utc()
                generation.state = WorkareaGenerationState.EVICTING.value
                generation.cleanup_claimed_at = claimed_at
                generation.owner_process_id = current_owner()
                generation.cleanup_retry_after = claimed_at + timedelta(
                    seconds=selected_limits.cleanup_interval_seconds
                )
                claimed.append(
                    (generation.generation_id, generation.relation_name, claimed_at)
                )
            await session.flush()

    retired = 0
    failures = 0
    errors: list[str] = []
    for generation_id, relation_name, claimed_at in claimed:
        retry_error_type: str | None = None

        async def _release_after_drop(
            generation_id: uuid.UUID = generation_id,
            claimed_at: datetime = claimed_at,
        ) -> None:
            await _release_claimed_generation(
                generation_id,
                claimed_at=claimed_at,
                factory=factory,
            )

        async def _retry_after_drop(
            _failure: Exception | None,
            generation_id: uuid.UUID = generation_id,
            claimed_at: datetime = claimed_at,
        ) -> None:
            nonlocal retry_error_type
            try:
                await _schedule_claim_retry(
                    generation_id,
                    claimed_at=claimed_at,
                    retry_after=now_utc()
                    + timedelta(seconds=selected_limits.cleanup_interval_seconds),
                    factory=factory,
                )
            except Exception as retry_exc:
                retry_error_type = type(retry_exc).__name__

        try:
            completed = await complete_physical_retirement(
                lambda: drop_runtime_relation(
                    relation_name,
                    session_factory=factory,
                    require_eligible=True,
                ),
                on_success=_release_after_drop,
                on_failure=_retry_after_drop,
            )
        except Exception as exc:
            failures += 1
            if len(errors) < 20:
                errors.append(type(exc).__name__)
            if retry_error_type is not None and len(errors) < 20:
                errors.append(retry_error_type)
            continue
        if not completed:
            failures += 1
        else:
            retired += 1
    return WorkareaCleanupSummary(
        claimed=len(claimed),
        retired=retired,
        failed=failures,
        errors=tuple(errors),
    )


__all__ = [
    "read_database_started_at",
    "cleanup_due_workarea_generations",
    "read_workarea_generation",
    "release_workarea_build_slot",
    "require_free_workarea",
    "reserve_workarea_generation",
    "wait_for_workarea",
    "retire_workarea_generation",
]
