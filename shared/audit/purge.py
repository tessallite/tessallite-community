"""Retention purge for audit events and query logs.

Deletes records older than the tenant-configured retention threshold.
A retention of 0 means indefinite -- no purge runs for that tenant.

Bug-7335: purges now use the same bounded-batch pattern as the webhook
retention purge (``shared/webhooks/retention.py``): id-batch SELECT +
bounded DELETE + per-batch COMMIT, so a single sweep never opens an
unbounded DELETE that locks the table or builds a huge transaction.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete as sa_delete
from sqlalchemy.ext.asyncio import AsyncSession

from shared.retention import BATCH_SIZE as _BATCH_SIZE, purge_batches
from shared.config.resolver import get_setting
from shared.db.models import (
    AuditEvent,
    KPIUsage,
    NamedSetUsage,
    QueryLog,
    QueryMissLog,
    RouteLog,
)

logger = logging.getLogger(__name__)

async def _batched_purge(
    db: AsyncSession,
    model,
    timestamp_col,
    cutoff: datetime,
    *,
    label: str,
    retention_days: int,
    pre_delete_fn=None,
    after_delete_fn=None,
    progress: dict | None = None,
    limited: list[str] | None = None,
) -> int:
    total = await purge_batches(
        db, model.id, timestamp_col < cutoff, batch_size=_BATCH_SIZE,
        pre_delete_fn=pre_delete_fn, after_delete_fn=after_delete_fn,
        progress=progress, limited=limited,
    )
    if total:
        logger.info("Purged %d %s older than %d days", total, label, retention_days)
    return total


def _retention_cutoff(retention_days: int) -> datetime:
    now = datetime.now(timezone.utc)
    # A retention period longer than the datetime range keeps every
    # representable timestamp. Clamp before constructing the timedelta.
    if retention_days >= now.toordinal():
        return datetime.min.replace(tzinfo=timezone.utc)
    return now - timedelta(days=retention_days)


async def purge_audit_events(db: AsyncSession, *, job: str, limited: list[str] | None = None) -> int:
    """Purge audit events past ``audit.retention_days`` and record the run.

    Bug-8144: each committed deletion batch includes its ``audit.purge``
    evidence in the same transaction, so failed evidence rolls back deletion.
    """
    retention_days = await get_setting("audit.retention_days", tenant_session=db, tenant_id="")

    # 0 means indefinite -- never purge (registry: "0 for indefinite retention").
    if retention_days == 0:
        return 0

    cutoff = _retention_cutoff(retention_days)
    progress = {"deleted": 0, "batch_limit_reached": False}
    async def record_batch(db_, deleted):
        await _record_audit_purge(
            db_, retention_days, cutoff, job, deleted,
            "batch_limit_reached" if progress["batch_limit_reached"] else "batch_committed",
        )

    try:
        deleted = await _batched_purge(
            db, AuditEvent, AuditEvent.timestamp, cutoff,
            label="audit events", retention_days=retention_days, limited=limited,
            after_delete_fn=record_batch, progress=progress,
        )
        await _record_audit_purge(
            db, retention_days, cutoff, job, deleted,
            "batch_limit_reached" if progress["batch_limit_reached"] else "complete",
        )
        await db.commit()
        return deleted
    except Exception as purge_error:
        try:
            await db.rollback()
        except Exception:
            logger.exception("Rollback failed after audit purge error")
        try:
            await _record_audit_purge(db, retention_days, cutoff, job, progress["deleted"], "failed")
            await db.commit()
        except Exception:
            logger.exception("Failed to record audit purge failure")
            await db.rollback()
        raise


async def _record_audit_purge(
    db: AsyncSession, retention_days: int, cutoff: datetime, job: str,
    deleted: int, result: str,
) -> None:
    from shared.audit.logger import audit_required
    await audit_required(
        db,
        action="audit.purge",
        severity="warn",
        detail={
            "retention_days": retention_days,
            "cutoff": cutoff.isoformat(),
            "job": job,
            "deleted": deleted,
            "result": result,
        },
    )


async def purge_query_logs(db: AsyncSession, *, limited: list[str] | None = None) -> int:
    retention_days = await get_setting("query_log.retention_days", tenant_session=db, tenant_id="")

    # 0 means indefinite -- never purge.
    if retention_days == 0:
        return 0

    cutoff = _retention_cutoff(retention_days)

    async def _delete_route_logs(db_: AsyncSession, query_log_ids) -> None:
        """Remove child RouteLog rows before deleting their parent QueryLogs."""
        await db_.execute(
            sa_delete(RouteLog).where(RouteLog.query_log_id.in_(query_log_ids))
        )

    return await _batched_purge(
        db, QueryLog, QueryLog.created_at, cutoff,
        label="query logs", retention_days=retention_days, limited=limited,
        pre_delete_fn=_delete_route_logs,
    )


async def purge_query_miss_logs(db: AsyncSession, *, limited: list[str] | None = None) -> int:
    """Purge miss-log rows whose last_seen_at predates the query-log retention.

    F-030-17: miss rows dedupe by fingerprint so their count is bounded by
    distinct query shapes, but stale shapes from deleted dashboards otherwise
    persist forever and keep influencing the optimizer's last_seen_at ordering.
    They share the ``query_log.retention_days`` setting (same observability data
    class); a retention of 0 means indefinite, matching the other purges.
    """
    retention_days = await get_setting("query_log.retention_days", tenant_session=db, tenant_id="")

    if retention_days == 0:
        return 0

    cutoff = _retention_cutoff(retention_days)
    return await _batched_purge(
        db, QueryMissLog, QueryMissLog.last_seen_at, cutoff,
        label="query miss logs", retention_days=retention_days, limited=limited,
    )


async def purge_entity_usage(db: AsyncSession, *, limited: list[str] | None = None) -> int:
    """Purge kpi_usage / named_set_usage rows older than the retention window.

    Bug-8382: both tables accrue ONE ROW PER USAGE REPORT — every Excel
    scorecard insert and every frontend usage ping — and nothing ever removed
    them. Unlike ``kpi_snapshots`` (purged to each KPI's ``snapshot_retention``)
    they had no lifecycle at all, so on a mature tenant they reach tens of
    thousands of rows per model. That became more than a storage concern once a
    model revert started CAPTURING and REINSERTING these rows inside the
    transaction that holds the per-model advisory lock (Bug-7982 preservation):
    unbounded growth turns a revert into a long lock-holding operation that
    blocks every other write to the model.

    They share ``query_log.retention_days`` — the same setting and the same
    reasoning as ``purge_query_miss_logs``: this is observability telemetry
    about how entities are used, not model configuration, and giving it its own
    knob would add a second retention control an admin has to reason about for
    no behavioural gain. A retention of 0 means indefinite, matching every
    other purge here.

    Returns the total rows deleted across both tables.
    """
    retention_days = await get_setting("query_log.retention_days", tenant_session=db, tenant_id="")

    # 0 means indefinite -- never purge.
    if retention_days == 0:
        return 0

    cutoff = _retention_cutoff(retention_days)

    total = await _batched_purge(
        db, KPIUsage, KPIUsage.reported_at, cutoff,
        label="KPI usage reports", retention_days=retention_days, limited=limited,
    )
    total += await _batched_purge(
        db, NamedSetUsage, NamedSetUsage.reported_at, cutoff,
        label="named-set usage reports", retention_days=retention_days, limited=limited,
    )
    return total
