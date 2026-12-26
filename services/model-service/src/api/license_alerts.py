"""Licence expiry alert, asked for once a day by the scheduler (Bug-17871).

``licensing_guard`` owns the expiry calculation and the existing alert routes
carry the message, so an administrator hears about it outside the licence
screen."""
from __future__ import annotations

import html

from fastapi import APIRouter, Depends

from shared.alerting.dispatcher import dispatch_alert
from shared.auth.middleware import CurrentUser, require_service_scope
from shared.auth.service_principal import SCOPE_LICENSE_EXPIRY_ALERT
from shared.config.settings import get_settings
from shared.db.session import get_tenant_db
from src.licensing_guard import _ensure_fresh_manager, license_status

internal_router = APIRouter(prefix="/internal/license", tags=["internal"])


def is_reminder_day(days_remaining: int, warning_days: int) -> bool:
    """Once a week from the start of the warning period, every day in its last week."""
    return days_remaining < 7 or (warning_days - days_remaining) % 7 == 0


@internal_router.post("/expiry-alert", include_in_schema=False)
async def send_license_expiry_alert(
    service_user: CurrentUser = Depends(require_service_scope(SCOPE_LICENSE_EXPIRY_ALERT)),
) -> dict[str, int]:
    """Send today's reminder to the tenant's alert routes; ``sent`` counts them."""
    status = license_status(await _ensure_fresh_manager())
    days = status.get("days_remaining")
    if not status.get("expiring_soon") or not is_reminder_day(days, get_settings().LICENSE_EXPIRY_WARNING_DAYS):
        return {"sent": 0}
    message = (
        f"The Tessallite license expires on {status['expires_at']} (days remaining: {days}). "
        "After that date nobody can add tenants, models or users. "
        "A system administrator can upload a renewed license on the License & edition page."
    )
    sent = 0
    async for db in get_tenant_db(service_user.tenant_id):
        sent = await dispatch_alert(
            db, event_type="license_expiring", project_id=None,
            incident_key=f"{status['expires_at']}:{days}",
            subject=f"The license expires soon (days remaining: {days})",
            body_html=html.escape(message), body_text=message,
        )
    return {"sent": sent}
