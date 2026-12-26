"""Report whether a materialisation has missed its refresh schedule.

The grace window starts at the first scheduled fire after the successful
refresh. The result therefore stays overdue across later schedule ticks until
a refresh succeeds. Missing and invalid schedules have no overdue verdict; an
unreadable grace setting is logged and replaced by the registry default.
Request-time serving eligibility belongs to saved_result_legality.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from croniter import croniter

logger = logging.getLogger(__name__)


def _as_utc(value: datetime) -> datetime:
    """Coerce a naive datetime to UTC (matches the scheduler's own handling)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


# Config key template for the schedule reporting grace window.
OVERDUE_GRACE_CONFIG_KEY = "{kind}.serve_overdue_grace_hours"

# Artifact kinds with a configurable schedule reporting grace window.
OVERDUE_GRACE_KINDS: frozenset[str] = frozenset(
    {"aggregate", "pocket", "named_query"}
)


def overdue_grace_config_key(kind: str) -> str:
    """Registry key holding the schedule reporting grace window for *kind*."""
    if kind not in OVERDUE_GRACE_KINDS:
        raise ValueError(
            f"Unknown artifact kind {kind!r} for schedule reporting; "
            f"expected one of {sorted(OVERDUE_GRACE_KINDS)}"
        )
    return OVERDUE_GRACE_CONFIG_KEY.format(kind=kind)


def resolve_overdue_grace_seconds(kind: str) -> int:
    """Resolve the schedule reporting grace window in seconds.

    The system snapshot supplies the registry default when a setting is
    missing. Zero enables immediate reporting. An unreadable value is logged
    and the registry default preserves schedule reporting.
    """
    from shared.config.bootstrap import system_snapshot_get
    from shared.config.registry import default_for_key

    # A misconfigured artifact kind must remain visible to the caller.
    config_key = overdue_grace_config_key(kind)
    value = system_snapshot_get(config_key)
    try:
        return int(value) * 3600
    except (TypeError, ValueError, OverflowError):
        logger.warning(
            "schedule reporting: %s=%r is not a whole number of hours; using the "
            "registry default", config_key, value,
        )
        return int(default_for_key(config_key)) * 3600


def artifact_overdue(
    cron_expression: str | None,
    last_refresh_at: datetime | None,
    now: datetime,
    grace_seconds: float,
) -> bool:
    """Return True when a scheduled artifact has missed a refresh past grace.

    ``cron_expression`` — the artifact's refresh cron (the SAME schedule the
    scheduler uses to refresh it). ``None``/empty => not schedule-driven =>
    never overdue (see module docstring fail-safe contract).

    ``last_refresh_at`` — when the artifact was last materialised. ``None`` =>
    there is no successful refresh to use as the schedule baseline.

    ``now`` — current time (UTC-aware or naive; naive treated as UTC).

    ``grace_seconds`` — how long after a scheduled fire to report it as missed.
    A negative value is clamped to zero.
    """
    if not cron_expression:
        return False
    if last_refresh_at is None:
        return False

    now = _as_utc(now)
    last = _as_utc(last_refresh_at)

    try:
        prev_fire = _as_utc(croniter(cron_expression, now).get_prev(datetime))
        # Anchor at the first missed fire so a short schedule cannot reset
        # its grace window on every tick.
        first_missed = _as_utc(croniter(cron_expression, last).get_next(datetime))
    except Exception as exc:  # invalid cron — mirror scheduler: skip, don't crash
        logger.warning(
            "schedule reporting: invalid cron %r — treating as not overdue: %s",
            cron_expression, exc,
        )
        return False

    # DUE: a scheduled fire has passed since the last refresh. OVERDUE:
    # additionally, now is past the grace window after the FIRST such missed fire,
    # so the refresh was genuinely missed rather than merely pending the next
    # cadence sweep.
    is_due = last < prev_fire
    if not is_due:
        return False
    return (now - first_missed).total_seconds() > max(0.0, grace_seconds)
