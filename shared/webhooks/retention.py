"""Webhook delivery retention — bounded purge of terminal delivery rows.

Bug-6316: ``webhook_deliveries`` had no retention purge, so every delivered
(success) and dead-lettered (``dlq``) row accumulated forever, growing the
per-tenant table without bound. This module holds the single source of truth
for purging those terminal rows so the scheduler sweep (and any manual
maintenance endpoint) share one implementation.

Only TERMINAL deliveries are eligible:

  - ``delivered`` — successfully sent.
  - ``dlq``       — dead-lettered (retries exhausted or non-retryable).
  - ``failed``    — a failed test delivery, which is never retried.

``pending`` rows are in-flight (the scheduler drain retries them on their
backoff schedule) and are NEVER purged regardless of age.

The purge is bounded: it deletes in fixed-size batches, committing each batch,
until the time budget expires, so a single sweep never opens an unbounded
DELETE that locks the table or builds a huge transaction. The caller can invoke
it again on the next sweep to continue draining a large backlog.

All operations are scoped to one tenant DB session.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from shared.retention import BATCH_SIZE, purge_batches
from shared.db.models import WebhookDelivery

logger = logging.getLogger(__name__)

# Fallback window when a caller passes no explicit retention. Mirrors the
# ``scheduler.webhook_delivery_retention_days`` registry default.
DEFAULT_WEBHOOK_DELIVERY_RETENTION_DAYS = 30

# Delivery statuses safe to purge. ``pending`` is deliberately excluded — those
# rows are still being retried by the scheduler drain.
_TERMINAL_STATUSES: tuple[str, ...] = ("delivered", "dlq", "failed")


async def purge_expired_deliveries(
    db: AsyncSession,
    retention_days: int = DEFAULT_WEBHOOK_DELIVERY_RETENTION_DAYS,
    *,
    batch_size: int = BATCH_SIZE,
    max_batches: int | None = None,
    limited: list[str] | None = None,
    tenant_slug: str = "",
) -> int:
    """Purge terminal webhook deliveries older than the retention window.

    Deletes ``delivered`` / ``dlq`` / ``failed`` rows whose ``created_at`` predates the
    cutoff, in batches of ``batch_size``, committing each batch until drained
    or out of time. Returns the total number of rows deleted.

    ``retention_days <= 0`` disables the purge (rows kept indefinitely). Does
    not touch ``pending`` (in-flight) deliveries.
    """
    if retention_days <= 0:
        return 0

    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    total = await purge_batches(
        db, WebhookDelivery.id,
        (WebhookDelivery.created_at < cutoff) & WebhookDelivery.status.in_(_TERMINAL_STATUSES),
        batch_size=batch_size, max_batches=max_batches, limited=limited,
    )
    if total:
        logger.info(
            "Webhook delivery retention tenant=%s purged=%s retention_days=%s",
            tenant_slug, total, retention_days,
        )
    return total
