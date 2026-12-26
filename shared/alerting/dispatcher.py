"""Alert dispatcher — routes lifecycle events to configured notification channels.

Given an event type and the caller's tenant DB session, looks up matching
NotificationRoute entries and dispatches to the appropriate channel: SMTP email, or an in-app alert recorded
for the Alerts panel (Bug-10446: Slack removed).
"""
from __future__ import annotations

import asyncio
import html
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.config.settings import get_settings as _get_settings
from shared.db.models import (
    NotificationDelivery,
    NotificationDispatchDedup,
    NotificationRoute,
)
from shared.webhooks.dispatcher import backoff_delay

logger = logging.getLogger(__name__)

# Events of the whole installation. Only a tenant administrator can route them.
TENANT_EVENT_TYPES = frozenset({"core_restarted", "license_expiring"})

EVENT_TYPES = TENANT_EVENT_TYPES | frozenset({
    "refresh_failure",
    "schema_drift",
    "sla_breach",
    "query_failure_spike",
    "aggregate_retired",
    # F-012-11: refresh dependencies are an ordering primitive, not a data-flow
    # edge — an upstream failure does not make the downstream stale. The event
    # is named for what actually happened (an upstream refresh failed) rather
    # than the misleading "stale dependency".
    "refresh_upstream_failed",
    # Bug-8114: pocket refresh failures are a distinct acceleration-asset
    # failure domain from aggregate refresh failures (separate event type so
    # operators can route/filter the two independently), dispatched from
    # shared/pocket/refresh.py::refresh_pocket_definition.
    "pocket_refresh_failure",
})

DEDUP_WINDOW_SECONDS = 300
# Admission belongs to each service event loop and covers all of its tenants.
# At most four isolated notification sessions are open, even while callers
# retain their own failed checkouts. The loop owns the semaphore until shutdown;
# no tenant state survives restart. Durable dedup remains in PostgreSQL.
_DISPATCH_CONNECTION_LIMIT = 4


def _dedup_key(
    event_type: str,
    channel_type: str,
    target: str,
    *,
    route_id: UUID | str,
    incident_key: str | None,
) -> str:
    """Build the durable dedup key for a notification claim.

    F-022-03: the key MUST include a stable per-incident identity
    (``incident_key``) — otherwise two DISTINCT incidents of the same event
    type, routed to the same destination within the dedup window, collapse into
    one and the second is silently suppressed. The incident key is derived by
    the caller from the failing object identity (model/aggregate/pocket id) plus
    the relevant content, so genuinely-repeated copies of the SAME incident
    still share a key (intended suppression) while distinct incidents do not.

    ``incident_key`` may be ``None`` only for a legacy/coarse caller that has no
    object identity; that preserves the prior event-type-level collapse for that
    caller alone rather than changing its behaviour silently.
    """
    incident = incident_key if incident_key is not None else "-"
    return f"{event_type}:{route_id}:{channel_type}:{target}:{incident}"


async def _claim_dispatch(db: AsyncSession, key: str) -> bool:
    """Atomically claim the dedup window for ``key`` across replicas.

    Returns True if this caller should send (no send within the window),
    False if a recent send already occurred. Implemented as a single
    ``INSERT ... ON CONFLICT DO UPDATE`` that only refreshes
    ``last_dispatched_at`` (and reports the row) when the stored timestamp
    is older than the window. Because the upsert is atomic at the DB level,
    exactly one of N concurrent replicas wins the window.
    """
    window = f"{DEDUP_WINDOW_SECONDS} seconds"
    stmt = (
        pg_insert(NotificationDispatchDedup)
        .values(dedup_key=key, last_dispatched_at=func.now())
        .on_conflict_do_update(
            index_elements=[NotificationDispatchDedup.dedup_key],
            set_={"last_dispatched_at": func.now()},
            where=(
                NotificationDispatchDedup.last_dispatched_at
                < func.now() - text(f"interval '{window}'")
            ),
        )
        .returning(NotificationDispatchDedup.dedup_key)
    )
    result = await db.execute(stmt)
    claimed = result.scalar_one_or_none() is not None
    # The claim must be durable before we send, so a crash after sending
    # does not re-open the window for another replica.
    await db.commit()
    return claimed


async def _release_dispatch(db: AsyncSession, key: str) -> None:
    """Re-open the dedup window for ``key`` after a failed send (F-022-03).

    The claim is committed before the email send so concurrent replicas do
    not double-send. If THIS send then fails, the claim must not consume the
    window — otherwise a single transient sender failure suppresses the next
    eligible notification for the whole window. Rewinding
    ``last_dispatched_at`` past the window lets the next attempt re-claim.
    Best-effort: a failure to release is logged, never raised.
    """
    window = f"{DEDUP_WINDOW_SECONDS} seconds"
    try:
        await db.execute(
            pg_insert(NotificationDispatchDedup)
            .values(
                dedup_key=key,
                last_dispatched_at=func.now() - text(f"interval '{window}'") - text("interval '1 second'"),
            )
            .on_conflict_do_update(
                index_elements=[NotificationDispatchDedup.dedup_key],
                set_={
                    "last_dispatched_at": func.now()
                    - text(f"interval '{window}'")
                    - text("interval '1 second'")
                },
            )
        )
        await db.commit()
    except Exception:
        logger.exception("Failed to release dedup claim for key %s", key)


async def _record_delivery(
    db: AsyncSession,
    *,
    route: NotificationRoute,
    project_id: UUID | str | None,
    event_type: str,
    channel_type: str,
    target: str,
    status: str,
    error: str | None,
    subject: str | None = None,
    message: str | None = None,
    dedup_key: str | None = None,
    retry: bool = False,
) -> None:
    """Persist a durable, operator-visible record of one notification attempt.

    Bug-8053 (F-022-04): an email delivery outcome must be visible in the
    product, not only in application logs. ``status='sent'`` is written ONLY for
    a genuine successful send; every failed send and every misconfiguration skip
    (SMTP unset, no recipients) is written as ``status='failed'``
    with a bounded reason, so a broken channel can no longer fail indefinitely
    without appearing anywhere an operator looks.

    ``target`` must be a NON-SECRET destination hint (joined recipients for
    email, ``in-app`` for an in-app alert). Bug-10446: an in-app alert carries
    its ``subject`` and ``message`` — the record is the alert the panel shows.

    ``dedup_key`` names the incident of an email attempt. This attempt replaces
    any retry still owed for the same incident, so an incident that repeats
    during a mail outage is retried once, not once per repeat. ``retry`` makes
    the scheduler send this failed email again (Bug-14387).

    Best-effort: a failure to persist the record is logged, never raised.
    Recording evidence must not turn a delivered notification into an error, nor
    mask the send outcome it is recording.
    """
    try:
        if dedup_key:
            await db.execute(
                update(NotificationDelivery)
                .where(NotificationDelivery.dedup_key == dedup_key)
                .where(NotificationDelivery.next_attempt_at.is_not(None))
                .values(next_attempt_at=None)
            )
        db.add(
            NotificationDelivery(
                route_id=getattr(route, "id", None),
                project_id=project_id,
                event_type=event_type,
                channel_type=channel_type,
                target=(target or "")[:512],
                status=status,
                error_message=(str(error)[:1000] if error else None),
                subject=(subject[:512] if subject else None),
                message=(message[:4000] if message else None),
                dedup_key=dedup_key,
                attempts=1,
                next_attempt_at=_next_attempt(1) if retry else None,
            )
        )
        await db.commit()
    except Exception:
        logger.exception(
            "Failed to persist notification delivery record "
            "(route=%s, channel=%s, status=%s)",
            getattr(route, "id", None), channel_type, status,
        )


def _next_attempt(attempts_made: int) -> datetime | None:
    """When the scheduler may send a failed email again; None once the retries end."""
    delay = backoff_delay(attempts_made)
    return None if delay is None else datetime.now(timezone.utc) + timedelta(seconds=delay)


async def retry_failed_emails(db: AsyncSession) -> int:
    """Send failed alert emails again; return how many were attempted (Bug-14387).

    Run by the scheduler with the webhook drain and on the same backoff. The
    record of the first attempt is updated in place. The attempt is counted and
    committed before the send, so an interrupted sender cannot repeat an email
    without bound. A retry stops when its route is deleted or switched off, and
    it uses the recipients the route has now.
    """
    from shared.alerting.smtp_sender import send_email

    attempted = 0
    due = select(NotificationDelivery.id).where(
        NotificationDelivery.next_attempt_at <= func.now(),
    )
    for delivery_id in (await db.execute(due.order_by(NotificationDelivery.next_attempt_at))).scalars().all():
        delivery = (await db.execute(
            select(NotificationDelivery)
            .where(NotificationDelivery.id == delivery_id)
            .where(NotificationDelivery.next_attempt_at <= func.now())
            .with_for_update(skip_locked=True)
        )).scalar_one_or_none()
        if delivery is None:
            continue
        route = await db.get(NotificationRoute, delivery.route_id) if delivery.route_id else None
        recipients = list((route.channel_config or {}).get("recipients") or []) if route else []
        if not (recipients and route.enabled and route.channel_type == "email"):
            delivery.next_attempt_at = None
            await db.commit()
            continue
        delivery.attempts += 1
        delivery.next_attempt_at = _next_attempt(delivery.attempts)
        delivery.target = ",".join(sorted(recipients))[:512]
        key, subject, message = delivery.dedup_key, delivery.subject, delivery.message
        await db.commit()
        # The incident was mailed again meanwhile: this retry has nothing to add.
        if not await _claim_dispatch(db, key):
            values = {"next_attempt_at": None}
        else:
            attempted += 1
            try:
                await send_email(
                    to=recipients, subject=f"[Tessallite] {subject}",
                    body_html=f"<pre>{html.escape(message)}</pre>", body_text=message,
                )
                values = {"status": "sent", "error_message": None, "next_attempt_at": None}
            except Exception as exc:
                logger.warning("Alert email retry failed for delivery %s: %s", delivery_id, exc)
                await _release_dispatch(db, key)
                values = {"error_message": str(exc)[:1000]}
        await db.execute(
            update(NotificationDelivery).where(NotificationDelivery.id == delivery_id).values(**values)
        )
        await db.commit()
    return attempted


@asynccontextmanager
async def _own_session(caller: AsyncSession):
    """A fresh session for the caller's tenant (Bug-8386).

    The caller's session only names the tenant; every dispatcher read and
    write (routes, dedup claim, delivery record) runs on this one.
    """
    tenant_id = caller.info.get("tenant_id")
    if not tenant_id:
        raise ValueError("dispatch_alert needs a tenant session (session.info['tenant_id'] is not set)")
    # Bug-12418: a separate session on the caller's bounded pool still blocks
    # when its only connection belongs to a failed transaction. Reuse the
    # tenant's NullPool factory so dispatch opens and closes its own connection.
    from shared.db.session import get_tenant_snapshot_session_factory
    loop = asyncio.get_running_loop()
    slots = getattr(loop, "_tessallite_alert_slots", None)
    if slots is None:
        slots = asyncio.Semaphore(_DISPATCH_CONNECTION_LIMIT)
        loop._tessallite_alert_slots = slots
    async with slots:
        factory = await get_tenant_snapshot_session_factory(tenant_id)
        async with factory() as session:
            yield session


async def dispatch_alert(
    db: AsyncSession,
    *,
    event_type: str,
    project_id: UUID | str | None = None,
    subject: str,
    body_html: str,
    body_text: str | None = None,
    incident_key: str | None = None,
    tenant_already_alerted: bool = False,
) -> int:
    """Dispatch a lifecycle alert to configured notification channels.

    Callers own the HTML template and must escape dynamic text before passing
    it. The dispatcher preserves trusted formatting; body_text stays plain.

    ``incident_key`` (F-022-03) is a stable per-incident identity — typically
    the failing object id plus a short content discriminator — so DISTINCT
    incidents of the same event type are not collapsed by dedup, while repeated
    copies of the SAME incident are suppressed. Callers that raise alerts for a
    specific object MUST pass it.

    ``tenant_already_alerted`` keeps a project's alert to the project's own
    routes, for a caller that has sent the tenant-wide routes one alert about
    the same event.

    Bug-8386: ``db`` is used only to identify the tenant. The dispatch runs on
    its own session, so a caller whose transaction has already failed still gets
    its delivery record written, and the caller's uncommitted state is never
    committed by the dispatcher.
    """
    if event_type not in EVENT_TYPES:
        logger.warning("Unknown alert event type: %s", event_type)
        return 0

    async with _own_session(db) as session:
        return await _dispatch_on(
            session, event_type=event_type, project_id=project_id, subject=subject,
            body_html=body_html, body_text=body_text, incident_key=incident_key,
            tenant_already_alerted=tenant_already_alerted,
        )


async def _dispatch_on(
    db: AsyncSession,
    *,
    event_type: str,
    project_id: UUID | str | None,
    subject: str,
    body_html: str,
    body_text: str | None,
    incident_key: str | None,
    tenant_already_alerted: bool,
) -> int:
    """Route and send one alert; every read and write uses ``db``."""
    # A tenant-wide route covers every project, beside the project's own routes
    # (Bug-7332, Bug-13815). A tenant-wide event reaches tenant routes only.
    scope = NotificationRoute.project_id.is_(None)
    if project_id is not None:
        own = NotificationRoute.project_id == project_id
        scope = own if tenant_already_alerted else or_(own, scope)
    result = await db.execute(
        select(NotificationRoute)
        .where(NotificationRoute.event_type == event_type)
        .where(NotificationRoute.enabled.is_(True))
        .where(scope)
    )
    routes = list(result.scalars().all())

    if not routes:
        return 0

    sent = 0

    for route in routes:
        # Whether THIS route already produced a delivery record on its own
        # branch. Guards the outer-except safety net below from writing a second
        # (duplicate) record when a send-failure branch already recorded and
        # re-raised. Reset per route.
        recorded = False
        try:
            if route.channel_type == "email":
                recipients = route.channel_config.get("recipients", [])
                # Non-secret destination hint for the durable delivery record.
                target = ",".join(sorted(recipients)) if recipients else "(no recipients)"
                if not recipients:
                    # Bug-8053: a route that reaches dispatch with no recipients
                    # is a misconfiguration that would otherwise be dropped
                    # silently. Record it as a failed delivery so an operator
                    # can see the route never fires.
                    await _record_delivery(
                        db, route=route, project_id=project_id,
                        event_type=event_type, channel_type="email",
                        target=target, status="failed",
                        error="Email route has no recipients configured.",
                    )
                    continue

                # Bug-7340: check SMTP availability BEFORE claiming the dedup
                # window. If SMTP is not configured the claim must not be
                # consumed, otherwise the next real alert within the 5-minute
                # window is suppressed by a no-op send.
                from shared.alerting.smtp_sender import (
                    send_email,
                )
                _smtp_host = getattr(_get_settings(), "SMTP_HOST", "")
                if not _smtp_host:
                    logger.warning(
                        "SMTP not configured; skipping email alert for "
                        "route %s (%s) without consuming dedup window",
                        route.id, event_type,
                    )
                    # Bug-8053: SMTP-not-configured is exactly the "broken
                    # channel fails indefinitely without appearing in the
                    # product" gap. Record a durable failed delivery so it is
                    # operator-visible, while still not consuming the dedup
                    # window (Bug-7340).
                    await _record_delivery(
                        db, route=route, project_id=project_id,
                        event_type=event_type, channel_type="email",
                        target=target, status="failed",
                        error="SMTP is not configured (SMTP_HOST unset); "
                              "email notification could not be sent.",
                    )
                    continue

                key = _dedup_key(
                    event_type,
                    "email",
                    ",".join(sorted(recipients)),
                    route_id=route.id,
                    incident_key=incident_key,
                )
                if not await _claim_dispatch(db, key):
                    logger.debug("Dedup: skipping email for %s", key)
                    continue

                try:
                    await send_email(
                        to=recipients,
                        subject=f"[Tessallite] {subject}",
                        body_html=body_html,
                        body_text=body_text,
                    )
                except Exception as send_exc:
                    # F-022-03: a failed send must not consume the dedup window,
                    # otherwise the next eligible notification is suppressed.
                    await _release_dispatch(db, key)
                    # Bug-8053: persist a durable failed record before
                    # re-raising, so an operator can see and prove the failure.
                    await _record_delivery(
                        db, route=route, project_id=project_id,
                        event_type=event_type, channel_type="email",
                        target=target, status="failed", error=str(send_exc),
                        subject=subject, message=body_text or subject,
                        dedup_key=key,
                        # The Core launcher repeats its own alert (core_restart.py).
                        retry=event_type != "core_restarted",
                    )
                    recorded = True
                    raise
                # Bug-8053: only a genuine successful send is recorded as sent.
                await _record_delivery(
                    db, route=route, project_id=project_id,
                    event_type=event_type, channel_type="email",
                    target=target, status="sent", error=None, dedup_key=key,
                )
                sent += 1

            elif route.channel_type == "in_app":
                # Bug-10446: an in-app alert is the delivery record itself —
                # subject and message are stored and listed in the Alerts panel.
                key = _dedup_key(
                    event_type,
                    "in_app",
                    "in-app",
                    route_id=route.id,
                    incident_key=incident_key,
                )
                if not await _claim_dispatch(db, key):
                    logger.debug("Dedup: skipping in-app alert for %s", key)
                    continue
                await _record_delivery(
                    db, route=route, project_id=project_id,
                    event_type=event_type, channel_type="in_app",
                    target="in-app", status="sent", error=None,
                    subject=subject, message=body_text or subject,
                )
                sent += 1

            else:
                # Bug-8053: an unknown channel type (e.g. a legacy/imported
                # route that predates _VALID_CHANNELS) would otherwise be
                # dropped with only a log line. Record it as failed so the
                # broken route is operator-visible.
                logger.warning("Unknown channel type: %s", route.channel_type)
                await _record_delivery(
                    db, route=route, project_id=project_id,
                    event_type=event_type,
                    channel_type=str(route.channel_type),
                    target="(unknown channel)", status="failed",
                    error=f"Unknown channel type: {route.channel_type!r}",
                )
                recorded = True

        except Exception as exc:
            logger.error(
                "Alert dispatch failed for route %s (%s/%s): %s",
                route.id, route.channel_type, route.event_type, exc,
            )
            # Bug-8053: an UNEXPECTED failure inside a route branch (e.g. a
            # NULL channel_config, a claim error) must still leave durable
            # operator evidence. Skip when the branch already recorded and
            # re-raised (a send failure) to avoid a duplicate row.
            if not recorded:
                await _record_delivery(
                    db, route=route, project_id=project_id,
                    event_type=event_type,
                    channel_type=str(getattr(route, "channel_type", "") or ""),
                    target="(dispatch error)", status="failed", error=str(exc),
                )

    return sent
