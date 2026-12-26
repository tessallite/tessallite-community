"""Model-service-owned durable Core exit recorder, invoked by Core's launcher."""
from __future__ import annotations

import asyncio
import html
import logging
import sys
import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from shared.alerting.dispatcher import dispatch_alert
from shared.core_restart import active_tenant_slugs, last_restart, record_child_exit
from shared.db.models import NotificationRoute, SystemAuditEvent, SystemSetting
from shared.db.session import SystemSessionLocal, get_tenant_db

logger = logging.getLogger(__name__)


# Bug-10455: a tenant is DONE only when its alert was delivered (or it has no
# route, so there is nothing to deliver). A failed attempt releases its claim;
# a claim abandoned by a crash can be taken again once it is older than this.
_CLAIM_STALE_SECONDS = 300
# Bounded retries: after this many attempts the tenant is given up and audited.
MAX_ALERT_ATTEMPTS = 10
#: Exit status of ``--alert`` while delivery is still owed (EX_TEMPFAIL); the
#: Core launcher calls the hook again later.
ALERT_PENDING_EXIT = 75


async def _claim_alert(restart_id: str, tenant: str) -> bool:
    """Claim before external delivery so a repeated hook cannot send twice."""
    now = datetime.now(timezone.utc)
    async with SystemSessionLocal() as db:
        async with db.begin():
            setting = await db.get(SystemSetting, "core.last_restart", with_for_update=True)
            if (setting is None or setting.value_json.get("id") != restart_id
                    or not setting.value_json.get("alert_pending")):
                return False
            detail = dict(setting.value_json)
            if tenant in (detail.get("alerted_tenants") or []):
                return False
            claims = dict(detail.get("alert_claims") or {})
            held = claims.get(tenant)
            if held and (now - datetime.fromisoformat(held)).total_seconds() < _CLAIM_STALE_SECONDS:
                return False
            attempts = dict(detail.get("alert_attempts") or {})
            attempts[tenant] = int(attempts.get(tenant, 0)) + 1
            claims[tenant] = now.isoformat()
            detail["alert_claims"] = claims
            detail["alert_attempts"] = attempts
            setting.value_json = detail
            return True


async def _finish_tenant_alert(restart_id: str, tenant: str, *, delivered: bool) -> bool:
    """Release this tenant's claim; mark it done when delivered or out of attempts.

    Returns True when the tenant was given up after its last attempt failed.
    """
    async with SystemSessionLocal() as db:
        async with db.begin():
            setting = await db.get(SystemSetting, "core.last_restart", with_for_update=True)
            if setting is None or setting.value_json.get("id") != restart_id:
                return False
            detail = dict(setting.value_json)
            claims = dict(detail.get("alert_claims") or {})
            claims.pop(tenant, None)
            detail["alert_claims"] = claims
            attempts = int((detail.get("alert_attempts") or {}).get(tenant, 0))
            gave_up = not delivered and attempts >= MAX_ALERT_ATTEMPTS
            if delivered or gave_up:
                done = list(detail.get("alerted_tenants") or [])
                if tenant not in done:
                    done.append(tenant)
                detail["alerted_tenants"] = done
            if gave_up:
                detail["alert_given_up"] = sorted(set(detail.get("alert_given_up") or []) | {tenant})
            setting.value_json = detail
            return gave_up


async def _complete_alert(restart_id: str, tenants: list[str]) -> bool:
    """Close the incident's alert once every tenant is done; True while still owed."""
    async with SystemSessionLocal() as db:
        async with db.begin():
            setting = await db.get(SystemSetting, "core.last_restart", with_for_update=True)
            if setting is None or setting.value_json.get("id") != restart_id:
                return False
            detail = dict(setting.value_json)
            done = set(detail.get("alerted_tenants") or [])
            if not set(tenants) <= done:
                return True
            detail["alert_pending"] = False
            setting.value_json = detail
            return False


async def _log_alert(restart_id: str, tenant: str, status: str, sent: int, detail: dict) -> None:
    async with SystemSessionLocal() as db:
        async with db.begin():
            db.add(SystemAuditEvent(
                timestamp=datetime.now(timezone.utc),
                action="core.restarted_alert",
                target_type="core_restart",
                target_id=uuid.UUID(restart_id),
                severity="info" if status == "sent" else "warn",
                detail={"tenant": tenant, "status": status, "channels_sent": sent, **detail},
            ))


async def send_core_restarted_alerts() -> bool:
    """Deliver the pending restart alert; True while some tenant is still owed."""
    record = await last_restart()
    if record is None or not record.get("alert_pending"):
        return False
    restarted_at = datetime.now(timezone.utc)
    exited_at = datetime.fromisoformat(record["exited_at"]).astimezone(timezone.utc)
    duration = max(0.0, (restarted_at - exited_at).total_seconds())
    fields = {
        "process": record["process"],
        "exit_code": record["exit_code"],
        "exited_at": exited_at.isoformat(),
        "restart_duration_seconds": round(duration, 3),
        "cleaned": record.get("cleaned") or {},
    }
    lines = [
        f"Process: {fields['process']}",
        f"Exit code: {fields['exit_code']}",
        f"Exit time (UTC): {fields['exited_at']}",
        f"Restart duration: {fields['restart_duration_seconds']} seconds",
        f"Cleaned: {fields['cleaned']}",
    ]
    message = "\n".join(lines)
    tenants = await active_tenant_slugs()
    for tenant in tenants:
        if not await _claim_alert(record["id"], tenant):
            continue
        status, sent = "failed", 0
        try:
            async for db in get_tenant_db(tenant):
                routes = await db.execute(select(NotificationRoute.id).where(
                    NotificationRoute.project_id.is_(None),
                    NotificationRoute.event_type == "core_restarted",
                    NotificationRoute.enabled.is_(True),
                ).limit(1))
                if routes.scalar_one_or_none() is None:
                    status = "no_route"
                    logger.warning("No core_restarted route configured for tenant %s", tenant)
                else:
                    sent = await dispatch_alert(
                        db, event_type="core_restarted", project_id=None,
                        incident_key=record["id"], subject="Core restarted",
                        body_html=html.escape(message), body_text=message,
                    )
                    status = "sent" if sent else "failed"
        except Exception as exc:
            logger.warning("core_restarted delivery failed for tenant %s (%s)", tenant, type(exc).__name__)
        # A tenant without a route has nothing to deliver; a failed delivery
        # is retried by a later hook call (Bug-10455).
        gave_up = await _finish_tenant_alert(
            record["id"], tenant, delivered=status in ("sent", "no_route"),
        )
        await _log_alert(record["id"], tenant, "given_up" if gave_up else status, sent, fields)
    return await _complete_alert(record["id"], tenants)


def main(argv: list[str]) -> int:
    if argv == ["--alert"]:
        return ALERT_PENDING_EXIT if asyncio.run(send_core_restarted_alerts()) else 0
    if len(argv) != 3:
        return 2
    service, code, timestamp = argv
    asyncio.run(record_child_exit(service, int(code), datetime.fromisoformat(timestamp)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
