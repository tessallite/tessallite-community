"""Drift-driven materialisation invalidation (F-012-01).

When schema-drift remediation finds a source column removed, retyped or
restored, every physical materialisation built from its table must be made
non-routable in the SAME transaction. Otherwise the matcher keeps serving old
aggregate/pocket rows as if they were current — silent wrong-number exposure.

The matcher already fails closed on ``AggregateDefinition.is_stale`` /
``invalid_reason`` (Bug-6984) and on ``PocketDefinition.status`` (only ``fresh``
pockets are candidates). This module is the missing PRODUCER: it trips those
canonical non-routable flags. Aggregates go through the one withdrawal path,
``shared.semantic.model_validator.withdraw_aggregates``, which also refuses any
refresh that started before the change. It never physically drops anything — a
stale aggregate is re-materialised by the refresh sweep; a stale pocket is
re-filled by the pocket refresh sweep. Fail-closed and self-correcting.

Dependency resolution: by build footprint (Bug-17372, 8 Dec 2026). A stored
result depends on the source tables it was built from, through any column:
fields, join keys, filters. Every live aggregate, pocket and named-query
artifact built from a table with a removed or retyped column is selected
through the footprint selection the source-update event uses
(``shared.source_updates.artifacts_built_from``); an unprovable footprint
counts as every table of the model. Aggregates go through
``withdraw_aggregates``, judged against the deployed model they serve
(Bug-17373); pockets and named-query artifacts take the pending source-update
request, so they stop serving and are rebuilt. A breaking event also marks
every currently-servable pocket of the model stale, as before.

Status: active. Last update 2026-12-08 (Bug-17372, Bug-17373).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import (
    AggregateDefinition,
    PocketDefinition,
)

logger = logging.getLogger(__name__)

# Eligibility and physical freshness are separate axes. A breaking schema
# event clears proof and build trust on every preserved pocket, including one
# already parked as ineligible; retired rows remain out of the lifecycle.


async def invalidate_dependent_materialisations(
    model_id: object,
    db: AsyncSession,
    *,
    table_ids: set,
    has_breaking_event: bool,
    reason: str,
) -> tuple[int, int]:
    """Take every stored result built from the changed tables out of service, in the
    caller's (uncommitted) transaction.

    Args:
        model_id: the model whose materialisations to resolve.
        db: tenant-scoped session (the drift transaction, NOT committed here).
        table_ids: model tables with a column removed or retyped this run.
        has_breaking_event: True when at least one breaking event was produced;
            it also marks every currently-servable pocket of the model stale.
        reason: human-readable reason stamped onto each pocket of that sweep. An
            aggregate takes the reason of its own validity verdict.

    Returns:
        ``(aggregates_marked, pockets_marked)``.
    """
    from shared.model_refresh_epoch import bump_data_epoch
    from shared.semantic.model_validator import withdraw_aggregates
    from shared.source_updates import artifacts_built_from, mark_source_update

    aggregates_marked = pockets_marked = 0
    if table_ids:
        by_family = await artifacts_built_from(db, model_id, table_ids)
        aggregate_ids = [i for family, _, ids in by_family if family == "aggregates" for i in ids]
        aggregates = list((await db.scalars(
            select(AggregateDefinition).where(AggregateDefinition.id.in_(aggregate_ids))
        )).all()) if aggregate_ids else []
        # Also moves the model's generation, refusing an aggregate creation in flight.
        await withdraw_aggregates(model_id, db, aggregates)
        aggregates_marked = len(aggregates)
        others = [(family, kind, ids) for family, kind, ids in by_family if family != "aggregates"]
        epoch = await bump_data_epoch(db, model_id, source_update=True) if others else None
        if epoch is not None:
            now = await db.scalar(select(func.clock_timestamp()))
            for family, kind, ids in others:
                await mark_source_update(db, kind, ids, epoch, now)
                if family == "pockets":
                    pockets_marked += len(ids)
        if aggregates_marked or pockets_marked:
            logger.warning(
                "Schema drift: withdrew %d aggregate(s) and %d pocket(s) of model %s built from a changed table",
                aggregates_marked, pockets_marked, model_id,
            )

    if has_breaking_event:
        pockets_marked += await _invalidate_model_pockets(model_id, db, reason=reason)

    return aggregates_marked, pockets_marked


async def _invalidate_model_pockets(
    model_id: object,
    db: AsyncSession,
    *,
    reason: str,
) -> int:
    """Flip every currently-servable pocket of the model to ``stale`` so the
    matcher stops serving cached rows that a breaking source change may have
    invalidated. The pocket refresh sweep re-materialises the survivors."""
    result = await db.execute(
        update(PocketDefinition)
        .where(
            PocketDefinition.model_id == model_id,
            PocketDefinition.retired_at.is_(None),
        )
        .values(
            status="stale",
            invalidation_reason=reason,
            updated_at=datetime.now(timezone.utc),
            row_manifest=None,
            active_refresh_run_id=None,
            built_for_version_id=None,
            built_for_epoch=None,
            population_eligibility="unknown",
            population_eligibility_reason=None,
            population_proof_fingerprint=None,
        )
    )
    count = int(result.rowcount or 0)
    if count:
        logger.warning(
            "Schema drift: marked %d pocket(s) stale for model %s after "
            "breaking source change — %s",
            count, model_id, reason,
        )
    return count
