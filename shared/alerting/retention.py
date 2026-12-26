"""Notification delivery retention — bounded purge of delivery records.

Bug-8385: ``notification_deliveries`` (added by Bug-8053 so an email
outcome is visible in the product rather than only in application logs) had no
retention lifecycle. ``webhook_deliveries`` has one, audit events and query
logs have one, this table had none — so every tenant's ``_meta`` schema grew a
row per notification attempt forever.

The growth is not theoretical. The dispatcher writes a ``failed`` record for
every misconfiguration skip (SMTP unset, no recipients, no webhook URL) and
does so BEFORE claiming the send-dedup window, deliberately — a broken channel
must always be operator-visible, and consuming the window would suppress the
next real alert (Bug-7340). So the default configuration (``SMTP_HOST`` unset)
plus one enabled route produces a steady stream of rows that nothing throttles
and nothing removed.

This module holds the single implementation of that purge so the scheduler
sweep and any future maintenance path share one rule, mirroring
``shared/webhooks/retention.py``.

Every row is eligible on age alone. Unlike a webhook delivery there is no
in-flight state to protect: ``dispatch_alert`` writes a
``NotificationDelivery`` only once an attempt has reached a TERMINAL outcome
(``sent`` on a genuine successful send, ``failed`` on a send that raised or a
channel that was skipped as misconfigured). Filtering on a status allow-list
would therefore be a trap rather than a safeguard — any status added later
would be silently exempted from retention and grow without bound again.

Bug-7338: ``notification_dispatch_dedup`` holds one row per alert key and only
matters inside the dedup window; ``purge_expired_dispatch_dedup`` removes rows
past it in the same daily sweep.

All operations are scoped to one tenant DB session.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.alerting.dispatcher import DEDUP_WINDOW_SECONDS
from shared.retention import BATCH_SIZE, purge_batches
from shared.db.models import NotificationDelivery, NotificationDispatchDedup

logger = logging.getLogger(__name__)

# Fallback window when a caller passes no explicit retention. Mirrors the
# ``scheduler.notification_delivery_retention_days`` registry default.
DEFAULT_NOTIFICATION_DELIVERY_RETENTION_DAYS = 30


async def purge_expired_notification_deliveries(
    db: AsyncSession,
    retention_days: int = DEFAULT_NOTIFICATION_DELIVERY_RETENTION_DAYS,
    *,
    batch_size: int = BATCH_SIZE,
    max_batches: int | None = None,
    limited: list[str] | None = None,
    tenant_slug: str = "",
) -> int:
    """Purge notification delivery records older than the retention window.

    Deletes rows whose ``created_at`` predates the cutoff, in batches of
    ``batch_size``, committing each batch until drained or out of time.
    Returns the total number of rows deleted. The bounded-batch shape is
    the same one Bug-7335 established for every other purge in this codebase:
    a single sweep never opens an unbounded DELETE that locks the table or
    builds a huge transaction, and the next sweep continues a large backlog.

    ``retention_days <= 0`` disables the purge (records kept indefinitely).
    """
    if retention_days <= 0:
        return 0

    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    total = await purge_batches(
        db, NotificationDelivery.id,
        NotificationDelivery.created_at < cutoff,
        batch_size=batch_size, max_batches=max_batches, limited=limited,
    )
    if total:
        logger.info(
            "Notification delivery retention tenant=%s purged=%s "
            "retention_days=%s",
            tenant_slug, total, retention_days,
        )
    return total


async def purge_expired_dispatch_dedup(
    db: AsyncSession,
    *,
    batch_size: int = BATCH_SIZE,
    max_batches: int | None = None,
    limited: list[str] | None = None,
    tenant_slug: str = "",
) -> int:
    """Delete dedup rows whose last send is older than the dedup window.

    Such a row no longer suppresses anything: the next claim for that key
    inserts or refreshes it either way. The DELETE repeats the age condition,
    so a key re-claimed between the select and the delete keeps its fresh
    window. Bounded batches, one commit each, like every purge here.
    """
    expired = NotificationDispatchDedup.last_dispatched_at < (
        func.now() - text(f"interval '{DEDUP_WINDOW_SECONDS} seconds'")
    )
    total = await purge_batches(
        db, NotificationDispatchDedup.dedup_key, expired,
        batch_size=batch_size, max_batches=max_batches, limited=limited,
    )
    if total:
        logger.info("Notification dedup retention tenant=%s purged=%s", tenant_slug, total)
    return total
