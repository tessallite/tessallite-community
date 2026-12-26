"""Model alerts recorder + lifecycle.

The ``model_alerts`` table is an event stream with database-level
dedup. This module is the single place every
service goes through to record or resolve an alert so the dedup
contract stays consistent.

Two writers matter:

- **Structural revalidation** (``model_validator.revalidate_model``)
  calls :func:`record_alert` for every currently-invalid object and
  :func:`resolve_alert` for every object that transitioned back to
  valid. The partial-unique index on ``(model_id, category,
  related_object_type, related_object_id) WHERE open`` means repeat
  record_alert calls on the same condition just bump
  ``occurrence_count`` + ``last_seen_at`` rather than creating a
  flood of rows.
- **Runtime events** (refresh failures, optimiser failures, query
  router fallbacks) call :func:`record_alert` with their own
  category. Auto-resolve comes from whatever condition fires later
  (e.g. a successful refresh resolves the previous refresh-failure
  alert by category+object).

Readers are the Model Health tab via the model-service's
``/alerts`` endpoint (Phase 2 API) and any future notification
consumers. All readers go through :func:`list_open_alerts`.
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Collection
from datetime import datetime, timezone
from typing import Optional
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import ModelAlert
from shared.named_list_compiler import stored_without_definition_notice


logger = logging.getLogger(__name__)


# Recognised severities. Kept here so every call-site uses the same
# vocabulary — add new levels only at the top to keep comparisons
# consistent.
SEVERITY_INFO = "info"
SEVERITY_WARNING = "warning"
SEVERITY_ERROR = "error"
SEVERITY_CRITICAL = "critical"
SEVERITIES_BY_RANK = (SEVERITY_INFO, SEVERITY_WARNING, SEVERITY_ERROR, SEVERITY_CRITICAL)

# Recognised categories. Kept as string constants rather than an Enum
# so new categories can be introduced via code change only (no
# migration).
CATEGORY_INVALID_DIMENSION = "invalid_dimension"
CATEGORY_INVALID_MEASURE = "invalid_measure"
CATEGORY_INVALID_AGGREGATE = "invalid_aggregate"
CATEGORY_INVALID_FACT_GROUP = "invalid_fact_group"
# Shared calculations and composite measures have their own place in Model
# Health: a composite measure (object type ``measure``) or a shared
# calculation that is not a composite measure (``shared_calculation``).
CATEGORY_INVALID_SHARED_CALCULATION = "invalid_shared_calculation"
CATEGORY_REFRESH_FAILURE = "refresh_failure"
CATEGORY_OPTIMISER_FAILURE = "optimiser_failure"
CATEGORY_QUERY_FALLBACK = "query_fallback"
CATEGORY_SCHEMA_DRIFT = "schema_drift"
CATEGORY_DATA_QUALITY = "data_quality"
# Bug-8768: the periodic full reconciliation found sealed aggregate buckets that
# diverged from a fresh full rebuild — the source broke the append-only contract
# an incremental refresh policy declared. Distinct from CATEGORY_REFRESH_FAILURE
# (a run that errored) and CATEGORY_SCHEMA_DRIFT (model definitions vs deployed
# snapshot): here the run SUCCEEDED but proved historical data was silently wrong.
CATEGORY_AGGREGATE_DRIFT = "aggregate_drift"

OBJECT_DIMENSION = "dimension"
OBJECT_MEASURE = "measure"
OBJECT_AGGREGATE = "aggregate"
OBJECT_FACT_GROUP = "fact_group"
OBJECT_MODEL = "model"
OBJECT_DATA_QUALITY_RULE = "data_quality_rule"
# Bug-8114: pocket tables are a distinct acceleration-asset lifecycle from
# aggregates (operators need to tell "aggregate refresh failed" from "pocket
# refresh failed" apart to route incidents correctly), so pocket refresh
# failures get their own related_object_type rather than reusing
# OBJECT_AGGREGATE.
OBJECT_POCKET = "pocket"
OBJECT_NAMED_SET = "named_set"
OBJECT_SHARED_CALCULATION = "shared_calculation"


def _compute_detail_hash(title: str, detail: Optional[str] = None) -> str:
    """Bug-7453: derive a stable hash from the alert content.

    Only a model-wide alert (no related object) carries it. With both
    ``related_object_type`` and ``related_object_id`` NULL, the NULLS NOT
    DISTINCT dedup index would collapse every alert of one category, so the
    hash of ``title`` plus ``detail`` keeps different model-wide findings
    apart. An alert about an object is identified by the object alone.
    """
    payload = title
    if detail:
        payload = f"{title}\x00{detail}"
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()[:32]


async def record_alert(
    db: AsyncSession,
    *,
    model_id: UUID,
    severity: str,
    category: str,
    title: str,
    detail: Optional[str] = None,
    related_object_type: Optional[str] = None,
    related_object_id: Optional[UUID] = None,
) -> ModelAlert:
    """Insert or bump an open alert for the given dedup key.

    If an open alert exists for the same ``(model_id, category,
    related_object_type, related_object_id)`` tuple, increment its
    ``occurrence_count`` + refresh ``last_seen_at`` and return it, with
    this occurrence's title and detail. Otherwise create a new row. The
    wording is not part of the key: a repeat of one fault on one object
    is one alert, however its message reads.

    The dedup key uses IS NOT DISTINCT FROM semantics so a NULL
    ``related_object_id`` matches another NULL. A model-wide alert (no
    object) is told apart by its content hash instead.

    Caller must ``db.commit()``; this function only flushes.
    """
    if severity not in SEVERITIES_BY_RANK:
        raise ValueError(f"Unknown alert severity: {severity!r}")

    now = datetime.now(timezone.utc)

    model_wide = related_object_type is None and related_object_id is None
    d_hash = _compute_detail_hash(title, detail) if model_wide else None

    stmt = (
        select(ModelAlert)
        .where(ModelAlert.model_id == model_id)
        .where(ModelAlert.category == category)
        .where(ModelAlert.resolved_at.is_(None))
        .where(ModelAlert.dismissed_at.is_(None))
    )
    if related_object_type is None:
        stmt = stmt.where(ModelAlert.related_object_type.is_(None))
    else:
        stmt = stmt.where(ModelAlert.related_object_type == related_object_type)
    if related_object_id is None:
        stmt = stmt.where(ModelAlert.related_object_id.is_(None))
    else:
        stmt = stmt.where(ModelAlert.related_object_id == related_object_id)
    if model_wide:
        stmt = stmt.where(ModelAlert.detail_hash == d_hash)
    # Lock matching rows in a consistent order and refresh any cached instances
    # so concurrent reports each increment the current occurrence count.
    stmt = (
        stmt.order_by(ModelAlert.first_seen_at, ModelAlert.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    matching = (await db.execute(stmt)).scalars().all()
    if not matching:
        alert = ModelAlert(
            model_id=model_id,
            severity=severity,
            category=category,
            title=title,
            detail=detail,
            detail_hash=d_hash,
            related_object_type=related_object_type,
            related_object_id=related_object_id,
            first_seen_at=now,
            last_seen_at=now,
            occurrence_count=1,
        )
        # If another transaction inserts the same alert first, roll back only
        # the savepoint and update the winner under the same row lock.
        try:
            async with db.begin_nested():
                db.add(alert)
                await db.flush()
            return alert
        except IntegrityError:
            matching = (await db.execute(stmt)).scalars().all()
            if not matching:
                raise
            logger.info("record_alert raced on (%s, %s, %s)", model_id, category, related_object_id)

    existing, *redundant = matching
    now = datetime.now(timezone.utc)
    if redundant:
        severity = max(severity, *(row.severity for row in redundant), key=_severity_rank)
    _apply_update(existing, severity, title, detail, now)
    for duplicate in redundant:
        duplicate.resolved_at = now
    await db.flush()
    return existing


def _apply_update(
    existing: ModelAlert,
    severity: str,
    title: str,
    detail: Optional[str],
    now: datetime,
) -> None:
    """Shared bump path for both the hit and the race-retry flows."""
    existing.occurrence_count = (existing.occurrence_count or 1) + 1
    existing.last_seen_at = now
    if severity != existing.severity and _severity_rank(severity) > _severity_rank(existing.severity):
        existing.severity = severity
    if title != existing.title:
        existing.title = title
    existing.detail = detail


async def resolve_alert(
    db: AsyncSession,
    *,
    model_id: UUID,
    category: str,
    related_object_type: Optional[str] = None,
    related_object_id: Optional[UUID] = None,
) -> int:
    """Mark any open alert matching the dedup key as resolved.

    Returns the number of alerts closed (0 or 1 under normal
    conditions given the dedup constraint). Caller must ``commit``.
    """
    now = datetime.now(timezone.utc)
    stmt = (
        update(ModelAlert)
        .where(ModelAlert.model_id == model_id)
        .where(ModelAlert.category == category)
        .where(ModelAlert.resolved_at.is_(None))
        .where(ModelAlert.dismissed_at.is_(None))
        .values(resolved_at=now)
    )
    if related_object_type is None:
        stmt = stmt.where(ModelAlert.related_object_type.is_(None))
    else:
        stmt = stmt.where(ModelAlert.related_object_type == related_object_type)
    if related_object_id is None:
        stmt = stmt.where(ModelAlert.related_object_id.is_(None))
    else:
        stmt = stmt.where(ModelAlert.related_object_id == related_object_id)

    result = await db.execute(stmt)
    await db.flush()
    return result.rowcount or 0


async def resolve_alerts_except(
    db: AsyncSession,
    *,
    model_id: UUID,
    category: str,
    related_object_type: str,
    keep_object_ids: Collection[UUID] = (),
    keep_alert_ids: Collection[UUID] = (),
) -> int:
    """Close every open alert of one category and object type of a model,
    except the listed alerts and alerts on the listed objects.

    For objects whose fault is not stored on a row of their own: the caller
    records an alert for each object that is faulty now and closes the rest.
    Returns the number closed. Caller must ``commit``.
    """
    stmt = (
        update(ModelAlert)
        .where(ModelAlert.model_id == model_id)
        .where(ModelAlert.category == category)
        .where(ModelAlert.related_object_type == related_object_type)
        .where(ModelAlert.resolved_at.is_(None))
        .where(ModelAlert.dismissed_at.is_(None))
        .values(resolved_at=datetime.now(timezone.utc))
    )
    if keep_object_ids:
        stmt = stmt.where(ModelAlert.related_object_id.notin_(keep_object_ids))
    if keep_alert_ids:
        stmt = stmt.where(ModelAlert.id.notin_(keep_alert_ids))
    result = await db.execute(stmt)
    await db.flush()
    return result.rowcount or 0


async def reconcile_named_list_definition_alert(
    db: AsyncSession,
    *,
    model_id: UUID,
    named_set_id: UUID,
    name: object,
    list_type: object,
    builder_definition: object,
) -> bool:
    """Keep the Model Health alert of one named list in step with its state.

    A stored list of a structured kind without its definition gets an open
    alert that names the list and says how to repair it; any other state
    closes that alert. There is no alert category for named lists, so the
    nearest one, ``invalid_dimension`` (a named list is a list of the members
    of one dimension), is used with the object type ``named_set``.

    Returns True when the list is reported. Caller must ``commit``.
    """
    notice = stored_without_definition_notice(name, list_type, builder_definition)
    if notice is None:
        await resolve_alert(
            db,
            model_id=model_id,
            category=CATEGORY_INVALID_DIMENSION,
            related_object_type=OBJECT_NAMED_SET,
            related_object_id=named_set_id,
        )
        return False
    await record_alert(
        db,
        model_id=model_id,
        severity=SEVERITY_WARNING,
        category=CATEGORY_INVALID_DIMENSION,
        title=f"Named list {str(name or '<unnamed>')!r} has no definition",
        detail=notice,
        related_object_type=OBJECT_NAMED_SET,
        related_object_id=named_set_id,
    )
    return True


async def dismiss_alert(
    db: AsyncSession,
    *,
    alert_id: UUID,
    dismissed_by: Optional[UUID] = None,
) -> Optional[ModelAlert]:
    """Manually dismiss an alert by id. Idempotent: a second dismiss
    call is a no-op. Returns the alert row or None if not found."""
    alert = await db.get(ModelAlert, alert_id)
    if alert is None:
        return None
    if alert.dismissed_at is not None:
        return alert
    alert.dismissed_at = datetime.now(timezone.utc)
    alert.dismissed_by = dismissed_by
    await db.flush()
    return alert


async def list_open_alerts(
    db: AsyncSession,
    *,
    model_id: UUID,
    severity: Optional[str] = None,
    category: Optional[str] = None,
    include_resolved: bool = False,
    include_dismissed: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> list[ModelAlert]:
    """Return alerts for a model, newest first, paginated.

    Defaults to open alerts only; pass ``include_resolved`` or
    ``include_dismissed`` to widen the result set (used by the Model
    Health tab's history view).
    """
    stmt = select(ModelAlert).where(ModelAlert.model_id == model_id)
    if not include_resolved:
        stmt = stmt.where(ModelAlert.resolved_at.is_(None))
    if not include_dismissed:
        stmt = stmt.where(ModelAlert.dismissed_at.is_(None))
    if severity is not None:
        stmt = stmt.where(ModelAlert.severity == severity)
    if category is not None:
        stmt = stmt.where(ModelAlert.category == category)
    stmt = stmt.order_by(ModelAlert.last_seen_at.desc()).limit(limit).offset(offset)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def count_open_alerts(
    db: AsyncSession,
    *,
    model_id: UUID,
) -> int:
    stmt = (
        select(func.count())
        .select_from(ModelAlert)
        .where(ModelAlert.model_id == model_id)
        .where(ModelAlert.resolved_at.is_(None))
        .where(ModelAlert.dismissed_at.is_(None))
    )
    return int((await db.execute(stmt)).scalar_one() or 0)


async def count_filtered_alerts(
    db: AsyncSession,
    *,
    model_id: UUID,
    severity: Optional[str] = None,
    category: Optional[str] = None,
    include_resolved: bool = False,
    include_dismissed: bool = False,
) -> int:
    """Count alerts under the SAME filter predicate as ``list_open_alerts``.

    Used to give the Model Health alerts table a real total so pagination
    cannot run past the end (F-030-23).
    """
    stmt = (
        select(func.count())
        .select_from(ModelAlert)
        .where(ModelAlert.model_id == model_id)
    )
    if not include_resolved:
        stmt = stmt.where(ModelAlert.resolved_at.is_(None))
    if not include_dismissed:
        stmt = stmt.where(ModelAlert.dismissed_at.is_(None))
    if severity is not None:
        stmt = stmt.where(ModelAlert.severity == severity)
    if category is not None:
        stmt = stmt.where(ModelAlert.category == category)
    return int((await db.execute(stmt)).scalar_one() or 0)


def _severity_rank(severity: str) -> int:
    try:
        return SEVERITIES_BY_RANK.index(severity)
    except ValueError:
        return 0
