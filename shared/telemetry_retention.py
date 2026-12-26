"""Model telemetry snapshot retention: one rule for every pruner (Bug-7115).

The optimizer's collector writes a ``ModelTelemetrySnapshot`` per run and used to
prune only that model's old snapshots while collecting a new one, so a model
that stopped collecting (disabled, aggregations off) kept its snapshots past the
policy forever. The collector and the scheduler's daily tenant sweep both prune
through :func:`prune_telemetry_snapshots`, so the period is defined once.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import ModelTelemetrySnapshot
from shared.retention import purge_batches

TELEMETRY_RETENTION_DAYS = 90


async def prune_telemetry_snapshots(
    db: AsyncSession, *, now: Optional[datetime] = None, model_id: Any = None,
    commit_batches: bool = False, limited: list[str] | None = None,
) -> int:
    """Delete snapshots older than the retention period; return how many.

    ``model_id`` limits the prune to one model; None prunes every model in the
    tenant. Only the dedicated scheduler session commits per batch.
    """
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=TELEMETRY_RETENTION_DAYS)
    eligible = ModelTelemetrySnapshot.snapshot_at < cutoff
    if model_id is not None:
        eligible &= ModelTelemetrySnapshot.model_id == model_id
    return await purge_batches(
        db, ModelTelemetrySnapshot.id, eligible, commit_batches=commit_batches, limited=limited,
    )
