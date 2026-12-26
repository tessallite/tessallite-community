"""Delete retired aggregate definitions whose physical table is already gone.

Bug-10128. Retired definitions were never removed: only a manual script deleted
them, so they and their dependent rows grew without bound. This module is the one
home of that delete. ``scripts/purge_retired_aggregates.py`` (manual, per tenant)
and the scheduler's daily retirement sweep (automatic, per model) both call it.

Safety rules, enforced in the DELETE itself rather than only in the selection:

- only ``status='retired'`` rows are deleted;
- only rows whose physical table is known to be gone: ``physical_table_purged_at``
  is set, or no ``physical_table_name`` was ever recorded. A retired row that
  still records a table is left alone (and reported), so its table is never
  stranded without metadata. This module never drops a table;
- an optional ``retired_before`` cutoff keeps recently retired rows.

Dependent rows go with the definition: ``aggregate_columns``, refresh policies,
refresh runs, quantile coverage and refresh dependencies are ``ON DELETE
CASCADE``; lifecycle events and AI recommendations are ``ON DELETE SET NULL``.

``query_logs.aggregate_id`` has no foreign key. Its reference to a deleted
definition is set to NULL in the same transaction as the delete, matching the
``SET NULL`` rule of the other history tables: the row keeps
``route_type='aggregate'`` (how the query was served), and no id points at a
definition that no longer exists. (The manual purge of 2026-09-18 left 81 such
dangling ids.)
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import AggregateDefinition, AggregateLifecycleEvent, QueryLog

RETIRED = "retired"
DEFAULT_BATCH_SIZE = 500


def purgeable_clauses(
    *,
    model_id: uuid.UUID | None = None,
    retired_before: datetime | None = None,
) -> list:
    """WHERE clauses selecting the retired definitions that may be deleted."""
    clauses = [
        AggregateDefinition.status == RETIRED,
        or_(
            AggregateDefinition.physical_table_purged_at.isnot(None),
            AggregateDefinition.physical_table_name.is_(None),
        ),
    ]
    if model_id is not None:
        clauses.append(AggregateDefinition.model_id == model_id)
    if retired_before is not None:
        clauses.append(AggregateDefinition.retired_at < retired_before)
    return clauses


@dataclass(frozen=True)
class RetiredDefinitionSurvey:
    retired_total: int
    purgeable: int
    held_back_table_present: int
    still_live: int
    orphan_events: int


async def _count(db: AsyncSession, model, *clauses) -> int:
    result = await db.execute(select(func.count()).select_from(model).where(*clauses))
    return int(result.scalar() or 0)


async def survey_retired_definitions(
    db: AsyncSession,
    *,
    model_id: uuid.UUID | None = None,
    retired_before: datetime | None = None,
) -> RetiredDefinitionSurvey:
    """Counts before any write, so a dry run reports exactly what a purge does."""
    scope = [AggregateDefinition.model_id == model_id] if model_id is not None else []
    return RetiredDefinitionSurvey(
        retired_total=await _count(
            db, AggregateDefinition, AggregateDefinition.status == RETIRED, *scope,
        ),
        purgeable=await _count(
            db, AggregateDefinition,
            *purgeable_clauses(model_id=model_id, retired_before=retired_before),
        ),
        held_back_table_present=await _count(
            db, AggregateDefinition,
            AggregateDefinition.status == RETIRED,
            AggregateDefinition.physical_table_purged_at.is_(None),
            AggregateDefinition.physical_table_name.isnot(None),
            *scope,
        ),
        still_live=await _count(
            db, AggregateDefinition, AggregateDefinition.status != RETIRED, *scope,
        ),
        orphan_events=await _count(
            db, AggregateLifecycleEvent, AggregateLifecycleEvent.aggregate_id.is_(None),
        ),
    )


async def purge_retired_definitions(
    db: AsyncSession,
    *,
    model_id: uuid.UUID | None = None,
    retired_before: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> int:
    """Delete purgeable retired definitions in batches, committing each batch.

    Each batch re-applies the purge rules in the DELETE, so a row whose status
    changed after it was selected is not deleted, and nulls the query-log
    references of exactly the rows it deleted. Returns the number deleted.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    clauses = purgeable_clauses(model_id=model_id, retired_before=retired_before)
    deleted = 0
    while True:
        batch = list((await db.execute(
            select(AggregateDefinition.id).where(*clauses).limit(batch_size)
        )).scalars().all())
        if not batch:
            break
        gone = list((await db.execute(
            delete(AggregateDefinition)
            .where(AggregateDefinition.id.in_(batch), *clauses)
            .returning(AggregateDefinition.id)
        )).scalars().all())
        if gone:
            await db.execute(
                update(QueryLog)
                .where(QueryLog.aggregate_id.in_(gone))
                .values(aggregate_id=None)
            )
        await db.commit()
        deleted += len(gone)
        if len(batch) < batch_size or not gone:
            break
    return deleted


async def purge_orphan_lifecycle_events(
    db: AsyncSession, *, batch_size: int = DEFAULT_BATCH_SIZE,
) -> int:
    """Delete lifecycle events that point at no aggregate (manual script only)."""
    deleted = 0
    while True:
        batch = list((await db.execute(
            select(AggregateLifecycleEvent.id)
            .where(AggregateLifecycleEvent.aggregate_id.is_(None))
            .limit(batch_size)
        )).scalars().all())
        if not batch:
            break
        await db.execute(
            delete(AggregateLifecycleEvent).where(AggregateLifecycleEvent.id.in_(batch))
        )
        await db.commit()
        deleted += len(batch)
    return deleted
