"""Bounded relation I/O for disposable runtime workarea generations."""
from __future__ import annotations

from datetime import datetime
from itertools import islice
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shared.connector_qualify import identifier_node, quote_table_ref
from shared.db.runtime_workarea_contracts import (
    WorkareaCleanupError,
    WorkareaColumn,
    WorkareaGeneration,
    WorkareaGenerationState,
    WorkareaLimitExceeded,
    WorkareaReservation,
    WorkareaStateError,
    WorkareaUsage,
    assert_preview_workarea_cleanup,
    columns,
    quoted_relation,
    session_factory_or_default,
    type_kind,
    normalize_value,
)
from shared.dry_run_write_fence import in_dry_run_write_fence, refuse_under_dry_run


async def create_unlogged_operand_relation(
    session: AsyncSession,
    reservation: WorkareaReservation,
    column_definitions: Sequence[WorkareaColumn],
) -> None:
    """Create one validated cross-session UNLOGGED operand relation."""
    refuse_under_dry_run("create a runtime working table")
    definitions = columns(column_definitions)
    pieces = []
    for column in definitions:
        _kind, canonical = type_kind(column.sql_type)
        nullable = "" if column.nullable else " NOT NULL"
        collation = ""
        if column.collation is not None:
            qualified = ".".join(identifier_node(part, strip_existing=False).sql(dialect="postgres")
                                 for part in column.collation.name)
            collation = f" COLLATE {qualified}"
        pieces.append(
            f'{quote_table_ref("postgresql", column.name)} {canonical}{collation}{nullable}'
        )
    statement = (
        f"CREATE UNLOGGED TABLE {quoted_relation(reservation.relation_name)} "
        f"({', '.join(pieces)})"
    )
    await session.execute(text(statement))


async def insert_operand_rows(
    session: AsyncSession,
    reservation: WorkareaReservation,
    column_definitions: Sequence[WorkareaColumn],
    rows: Iterable[Mapping[str, Any]],
) -> int:
    """Stream typed rows in bounded batches with cumulative size checks.

    The caller's transaction remains the rollback boundary.  Each bounded
    batch is visible to the current PostgreSQL session, so the relation size is
    checked before the next batch can be consumed or inserted.
    """
    refuse_under_dry_run("insert runtime working-table rows")
    definitions = columns(column_definitions)
    names = [column.name for column in definitions]
    placeholders = [f":v{index}" for index in range(len(definitions))]
    statement = (
        f"INSERT INTO {quoted_relation(reservation.relation_name)} "
        f"({', '.join(quote_table_ref('postgresql', name) for name in names)}) "
        f"VALUES ({', '.join(placeholders)})"
    )
    expected = set(names)
    batch_rows = getattr(reservation, "insert_batch_rows", reservation.row_limit)
    if isinstance(batch_rows, bool) or not isinstance(batch_rows, int) or batch_rows <= 0:
        raise ValueError("workarea insert batch size must be a positive integer")
    total_rows = 0
    iterator = iter(rows)
    while True:
        remaining_rows = reservation.row_limit - total_rows
        batch = list(islice(iterator, min(batch_rows, remaining_rows + 1)))
        if not batch:
            return total_rows
        if total_rows + len(batch) > reservation.row_limit:
            raise WorkareaLimitExceeded(
                f"operand rows exceed configured limit {reservation.row_limit}"
            )
        params: list[dict[str, Any]] = []
        for row in batch:
            if not isinstance(row, Mapping):
                raise TypeError("workarea rows must be mappings")
            unknown = set(row).difference(expected)
            if unknown:
                raise ValueError(
                    f"workarea row contains unknown columns: {sorted(unknown)!r}"
                )
            values: dict[str, Any] = {}
            for index, column in enumerate(definitions):
                value = row.get(column.name)
                if value is None and not column.nullable:
                    raise ValueError(f"workarea column {column.name!r} is not nullable")
                values[f"v{index}"] = normalize_value(value, column)
            params.append(values)
        await session.execute(text(statement), params)
        total_rows += len(batch)
        await _measure_relation_bytes(session, reservation)


async def analyze_operand_relation(
    session: AsyncSession,
    reservation: WorkareaReservation,
) -> None:
    """Collect PostgreSQL statistics before measuring a relation."""
    refuse_under_dry_run("analyze a runtime working table")
    await session.execute(text(f"ANALYZE {quoted_relation(reservation.relation_name)}"))


async def measure_operand_relation(
    session: AsyncSession,
    reservation: WorkareaReservation,
) -> WorkareaUsage:
    """Measure actual rows/bytes and fail closed when a limit is exceeded."""
    row_result = await session.execute(
        text(f"SELECT COUNT(*) FROM {quoted_relation(reservation.relation_name)}")
    )
    row_count = int(row_result.scalar_one())
    if row_count > reservation.row_limit:
        raise WorkareaLimitExceeded(
            f"operand rows {row_count} exceed configured limit {reservation.row_limit}"
        )
    byte_count = await _measure_relation_bytes(session, reservation)
    return WorkareaUsage(row_count=row_count, byte_count=byte_count)


async def _measure_relation_bytes(
    session: AsyncSession,
    reservation: WorkareaReservation,
) -> int:
    size_result = await session.execute(
        text("SELECT pg_total_relation_size(CAST(:relation_name AS regclass))"),
        {"relation_name": f"workarea.{reservation.relation_name}"},
    )
    byte_count = int(size_result.scalar_one())
    if byte_count > reservation.byte_limit:
        raise WorkareaLimitExceeded(
            f"operand bytes {byte_count} exceed configured limit {reservation.byte_limit}"
        )
    return byte_count


async def drop_relation(
    relation_name: str,
    *,
    session_factory: async_sessionmaker[AsyncSession],
    require_eligible: bool = False,
    preview_claimed_at: datetime | None = None,
) -> None:
    """Drop one internally generated relation in a short runtime transaction.

    Cleanup workers use the database-owned, state-checked capability installed
    by the runtime migration.  The direct path remains available to the
    application owner for request-abort cleanup.
    """
    preview = in_dry_run_write_fence()
    if preview and (require_eligible or preview_claimed_at is None):
        refuse_under_dry_run("drop a runtime working table without a preview cleanup claim")
    async with session_factory() as session:
        async with session.begin():
            if preview:
                generation = (await session.execute(
                    select(WorkareaGeneration)
                    .where(WorkareaGeneration.relation_name == relation_name)
                    .with_for_update()
                )).scalar_one_or_none()
                assert_preview_workarea_cleanup(generation)
                if (
                    generation is None
                    or generation.state != WorkareaGenerationState.EVICTING.value
                    or generation.cleanup_claimed_at != preview_claimed_at
                ):
                    refuse_under_dry_run("drop a runtime working table without a preview cleanup claim")
            if require_eligible:
                result = await session.execute(
                    text("SELECT workarea.drop_eligible_relation(:relation_name)"),
                    {"relation_name": relation_name},
                )
                if not result.scalar_one():
                    raise WorkareaStateError(
                        "runtime workarea relation is not eligible for cleanup"
                    )
            else:
                await session.execute(
                    text(f"DROP TABLE IF EXISTS {quoted_relation(relation_name)}")
                )


async def _build_relation(
    reservation: WorkareaReservation,
    column_definitions: Sequence[WorkareaColumn],
    fill: Any,
    session_factory: async_sessionmaker[AsyncSession] | None,
) -> WorkareaUsage:
    """Create, fill, analyze and measure one relation, then release its build
    slot; retire it on any failure.

    The build transaction holds a key-share lock on its generation row, so
    restart recovery never retires a generation while its relation is being
    built (recovery skips a locked row), and a generation retired before the
    build starts is not built.
    """
    refuse_under_dry_run("build a runtime working table")
    factory = await session_factory_or_default(session_factory)
    from shared.db.runtime_workarea_lifecycle import (
        release_workarea_build_slot,
        retire_workarea_generation,
    )

    try:
        async with factory() as session:
            async with session.begin():
                state = (await session.execute(
                    select(WorkareaGeneration.state)
                    .where(WorkareaGeneration.generation_id == reservation.generation_id)
                    .with_for_update(read=True, key_share=True)
                )).scalar_one_or_none()
                if state != WorkareaGenerationState.BUILDING.value:
                    raise WorkareaStateError("workarea generation was retired before its build")
                await create_unlogged_operand_relation(
                    session, reservation, column_definitions
                )
                await fill(session)
                await analyze_operand_relation(session, reservation)
                usage = await measure_operand_relation(session, reservation)
        await release_workarea_build_slot(
            reservation.generation_id, usage, session_factory=factory
        )
        return usage
    except BaseException:
        try:
            await retire_workarea_generation(
                reservation.generation_id,
                drop_relation=True,
                session_factory=factory,
            )
        except BaseException as cleanup_exc:
            raise WorkareaCleanupError(
                "workarea build failed and its reservation/relation cleanup failed"
            ) from cleanup_exc
        raise


async def build_operand_relation(
    reservation: WorkareaReservation,
    column_definitions: Sequence[WorkareaColumn],
    rows: Iterable[Mapping[str, Any]],
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> WorkareaUsage:
    """Build, validate, analyze, and commit one request-bound relation."""
    async def fill(session: AsyncSession) -> None:
        await insert_operand_rows(session, reservation, column_definitions, rows)

    return await _build_relation(reservation, column_definitions, fill, session_factory)


__all__ = [
    "analyze_operand_relation",
    "build_operand_relation",
    "create_unlogged_operand_relation",
    "drop_relation",
    "insert_operand_rows",
    "measure_operand_relation",
]
