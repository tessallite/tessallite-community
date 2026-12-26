"""One retention cutoff and bounded purge for scheduler and manual actions."""

from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.config.settings import get_settings
from shared.db.models import SystemLog
from shared.retention import purge_batches
from shared.system_logs.config import CONFIG
from shared.system_logs.metrics import LOG_PURGED


def retention_cutoff(now: datetime | None = None) -> datetime | None:
    days = get_settings().SYSTEM_LOG_RETENTION_DAYS
    return (now or datetime.now(timezone.utc)) - timedelta(days=days) if days else None


async def purge_expired_logs(
    db: AsyncSession, cutoff: datetime | None, *, limited: list[str] | None = None,
    budget_seconds: float | None = None,
) -> int:
    if cutoff is None:
        return 0
    progress = {}
    try:
        return await purge_batches(
            db, SystemLog.id, SystemLog.timestamp < cutoff, limited=limited,
            batch_size=CONFIG["purge_batch_size"], order_by=(SystemLog.timestamp, SystemLog.id),
            skip_locked=True, on_commit=LOG_PURGED.inc, progress=progress,
            budget_seconds=budget_seconds,
            statement_timeout_ms=(
                CONFIG["manual_statement_timeout_ms"] if budget_seconds is not None else None
            ),
        )
    except DBAPIError as exc:
        # Only a bounded interactive wait can end as saved partial progress.
        if (
            budget_seconds is None
            or limited is None
            or getattr(exc.orig, "sqlstate", None) not in {"57014", "55P03"}
        ):
            raise
        await db.rollback()
        limited.append("System log retention interrupted by a database wait")
        return progress.get("deleted", 0)
