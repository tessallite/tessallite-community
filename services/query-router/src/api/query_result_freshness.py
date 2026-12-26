"""Cache revalidation and freshness of served query results."""
from __future__ import annotations

import uuid as _owner_uuid
from datetime import datetime, timezone
from typing import Any

import sqlalchemy as _owner_sqlalchemy
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import shared.staleness_gate as shared_staleness_gate
import src.api.query_failure_log as _owner_api_query_failure_log
import src.ir.logical_query as _owner_ir_logical_query
from shared.db.models import (
    AggregateDefinition,
    AggregateRefreshPolicy,
    AggregateRefreshRun,
    PocketDefinition,
    PocketRefreshPolicy,
    PocketRefreshRun,
)
from shared.staleness_gate import resolve_overdue_grace_seconds
from src.api.query_contracts import ExecuteResponse, ResultFreshness
from src.ir.logical_query import RouteDecision


def _refresh_failure_verdict(status: str | None) -> bool | None:
    if status in {"failed", "completed", "skipped"}:
        return status == "failed"
    return None


def _latest_refresh_status(run, artifact_scope):
    return (
        select(run.status)
        .where(artifact_scope)
        .order_by(run.started_at.desc(), run.id.desc())
        .limit(1)
    )


def _artifact_schedule_overdue(
    kind: str, cron: str | None, refreshed_at: datetime | None,
) -> bool:
    grace = resolve_overdue_grace_seconds(kind)
    return shared_staleness_gate.artifact_overdue(
        cron, refreshed_at, datetime.now(timezone.utc), grace,
    )


async def _result_freshness(
    decision: RouteDecision,
    db: AsyncSession,
    *,
    model_id: Any,
    materialization_timestamp: datetime | None = None,
) -> ResultFreshness | None:
    """Return freshness for the exact route/artifact that served the result.

    The artifact lookup is constrained by both artifact id and model id. This
    prevents a signed-in caller (or a malformed internal decision) from using a
    cross-project artifact id as a metadata oracle. A lookup failure is
    diagnostic-only and fails closed to ``None`` rather than breaking an
    otherwise successful data query or fabricating freshness. After a scan the
    decision carries the refresh time observed with the scanned generation, and
    cache-hit callers pass the timestamp of the materialization that produced
    the cached rows; current artifact status, latest refresh attempt and policy
    are then applied to that original point in time instead of relabelling old
    rows with a newer refresh timestamp. Without either (a lookup before any
    scan), the artifact's current refresh time is reported.

    The artifact read runs inside a SAVEPOINT (the same best-effort pattern the
    Bug-5346 / Bug-6986 blocks in this module use). Swallowing the exception in
    Python is NOT sufficient to fail closed: a DB-level fault aborts the whole
    transaction, and on the RESULT-CACHE HIT path this SELECT is the request's
    FIRST statement -- the route stage is skipped -- so the abort would then
    take down ``record_query_cache_hit`` -> ``log_query`` (an unguarded
    ``add``/``flush``/``commit``) and turn a query whose rows were already in
    cache into a 500. The SAVEPOINT keeps the failure contained to this
    diagnostic read, which is what "fails closed to ``None``" has to mean.
    """
    route_type = str(getattr(decision, "route_type", "") or "").lower()
    if route_type in {"source", "raw"}:
        invalidation = getattr(decision, "source_invalidation", None)
        if invalidation is not None:
            return ResultFreshness(
                is_live=True, is_stale=False,
                last_refreshed_at=invalidation.last_refreshed_at,
                source_invalidated_at=invalidation.invalidated_at,
            )
        return ResultFreshness(is_live=True, is_stale=False)
    if route_type not in {"aggregate", "pocket"}:
        return None
    served = getattr(decision, "served_generation", None)
    if materialization_timestamp is None and served is not None:
        # Rows already read: report the refresh of the generation that was
        # proved to supply them, never the artifact's current one.
        if served.refreshed_at is None:
            return None
        materialization_timestamp = served.refreshed_at

    try:
        artifact_id = _owner_uuid.UUID(
            str(
                decision.aggregate_id
                if route_type == "aggregate"
                else decision.pocket_id
            )
        )
        scoped_model_id = _owner_uuid.UUID(str(model_id))

        if route_type == "aggregate":
            async with db.begin_nested():
                result = await db.execute(
                    _owner_sqlalchemy.select(
                        AggregateDefinition.last_refreshed_at,
                        AggregateDefinition.status,
                        AggregateDefinition.is_stale,
                        AggregateRefreshPolicy.cron_expression,
                        AggregateRefreshPolicy.is_enabled,
                        (
                            _latest_refresh_status(
                                AggregateRefreshRun,
                                AggregateRefreshRun.aggregate_definition_id == AggregateDefinition.id,
                            )
                            .scalar_subquery()
                            .label("latest_refresh_status")
                        ),
                    )
                    .outerjoin(
                        AggregateRefreshPolicy,
                        AggregateRefreshPolicy.aggregate_definition_id
                        == AggregateDefinition.id,
                    )
                    .where(
                        AggregateDefinition.id == artifact_id,
                        AggregateDefinition.model_id == scoped_model_id,
                    )
                )
            row = result.one_or_none()
            if row is None:
                return None
            served_timestamp = (
                materialization_timestamp
                if materialization_timestamp is not None
                else row.last_refreshed_at
            )
            if served_timestamp is None:
                return None
            overdue = _artifact_schedule_overdue(
                "aggregate", row.cron_expression if row.is_enabled else None, served_timestamp,
            )
            return ResultFreshness(
                last_refreshed_at=served_timestamp,
                latest_refresh_failed=_refresh_failure_verdict(getattr(row, "latest_refresh_status", None)),
                is_live=False,
                is_stale=bool(
                    row.is_stale or row.status != "fresh" or overdue
                ),
            )

        async with db.begin_nested():
            result = await db.execute(
                _owner_sqlalchemy.select(
                    PocketDefinition.last_refresh_at,
                    PocketDefinition.status,
                    PocketRefreshPolicy.cron_expression,
                    PocketRefreshPolicy.is_enabled,
                    (
                        _latest_refresh_status(
                            PocketRefreshRun,
                            PocketRefreshRun.pocket_definition_id == PocketDefinition.id,
                        )
                        .scalar_subquery()
                        .label("latest_refresh_status")
                    ),
                )
                .outerjoin(
                    PocketRefreshPolicy,
                    PocketRefreshPolicy.pocket_definition_id
                    == PocketDefinition.id,
                )
                .where(
                    PocketDefinition.id == artifact_id,
                    PocketDefinition.model_id == scoped_model_id,
                )
            )
        row = result.one_or_none()
        if row is None:
            return None
        served_timestamp = (
            materialization_timestamp
            if materialization_timestamp is not None
            else row.last_refresh_at
        )
        if served_timestamp is None:
            return None
        overdue = _artifact_schedule_overdue(
            "pocket", row.cron_expression if row.is_enabled else None, served_timestamp,
        )
        return ResultFreshness(
            last_refreshed_at=served_timestamp,
            latest_refresh_failed=_refresh_failure_verdict(getattr(row, "latest_refresh_status", None)),
            is_live=False,
            is_stale=bool(row.status != "fresh" or overdue),
        )
    except Exception as exc:
        _owner_api_query_failure_log.logger.warning(
            "Could not prove result freshness for route=%s artifact=%s model=%s: %s",
            route_type,
            getattr(decision, "aggregate_id", None)
            or getattr(decision, "pocket_id", None),
            model_id,
            exc,
            exc_info=True,
        )
        return None


async def _cached_artifact_still_servable(
    cached: ExecuteResponse,
    db: AsyncSession,
    *,
    model_id: Any,
    route_type: str,
) -> bool:
    """Bug-8581: is the aggregate/pocket this cached response names still there?

    False when the artifact row is GONE (deleted) or is in a state the matcher
    would refuse (aggregate not ``active``, pocket not ``fresh``/``stale`` —
    i.e. retired). A cached response naming such an artifact must not be
    replayed: its ``routed_sql`` may reference a physical table that has been
    dropped, and its route metadata tells the operator an artifact is serving
    when it is not.

    Scoped by artifact id AND model id, matching ``_result_freshness``, so a
    cross-project artifact id cannot be used as an existence oracle.

    Runs inside a SAVEPOINT for the same reason ``_result_freshness`` does: on
    the cache-hit path this is the request's FIRST statement, so a DB-level
    fault would abort the whole transaction and turn a query whose rows were
    already cached into a 500.

    Bug-9227 [FAIL CLOSED]: an unprovable lookup returns ``False`` — the entry
    is treated as a cache MISS and the query re-routes through the matcher
    gates. It used to return ``True`` (serve the cached rows), traded for
    avoiding "a cache stampede against the source" on a transient database
    blip. That trade spends CORRECTNESS on LATENCY: the whole purpose of this
    check is that the cache key cannot see an artifact being retired, deleted,
    marked stale or marked invalid, so the ONLY thing standing between a dead
    or stale artifact and a served result is this lookup. Failing it open
    re-opens exactly the window it was built to close, and the "next miss would
    catch it" argument is circular — a hit never becomes a miss while the entry
    keeps being served. A re-route is never wrong; it is only slower.
    """
    artifact_ref = (
        cached.aggregate_id if route_type == "aggregate" else cached.pocket_id
    )
    if artifact_ref is None:
        return True
    try:
        artifact_id = _owner_uuid.UUID(str(artifact_ref))
        scoped_model_id = _owner_uuid.UUID(str(model_id))
        if route_type == "aggregate":
            async with db.begin_nested():
                result = await db.execute(
                    _owner_sqlalchemy.select(
                        AggregateDefinition.status,
                        AggregateDefinition.is_stale,
                        AggregateDefinition.invalid_reason,
                    ).where(
                        AggregateDefinition.id == artifact_id,
                        AggregateDefinition.model_id == scoped_model_id,
                    )
                )
            row = result.one_or_none()
            if row is None:
                return False
            if str(getattr(row, "status", "")) != "fresh":
                return False
            if bool(getattr(row, "is_stale", False)):
                return False
            invalid = getattr(row, "invalid_reason", None)
            if invalid is not None and str(invalid).strip():
                return False
            return True
        async with db.begin_nested():
            result = await db.execute(
                _owner_sqlalchemy.select(
                    PocketDefinition.status,
                    PocketDefinition.retired_at,
                ).where(
                    PocketDefinition.id == artifact_id,
                    PocketDefinition.model_id == scoped_model_id,
                )
            )
        row = result.one_or_none()
        if row is None:
            return False
        # Bug-9239: admit exactly what ``pocket_matcher`` admits. The matcher
        # selects ``PocketDefinition.status == "fresh"`` only, so accepting
        # ``"stale"`` here meant a pocket the scheduler had flipped to stale on
        # a failed refresh or a schema drift kept replaying its cached rows for
        # the rest of the cache TTL, while the very same pocket was refused on
        # a miss. The cache must never be a wider door than the matcher.
        return (
            getattr(row, "retired_at", None) is None
            and str(getattr(row, "status", "")) == "fresh"
        )
    except Exception as exc:
        _owner_api_query_failure_log.logger.warning(
            "Bug-9227: could not prove the cached %s artifact %s is still "
            "servable for model %s (%s) — refusing the cached result and "
            "re-routing through the matcher gates (fail closed)",
            route_type, artifact_ref, model_id, exc, exc_info=True,
        )
        return False


async def _cached_response_with_current_freshness(
    cached: ExecuteResponse,
    db: AsyncSession,
    *,
    model_id: Any,
) -> ExecuteResponse | None:
    """Return a detached cache-hit response with a current stale verdict, or
    ``None`` when the artifact the cached response names is no longer servable
    (Bug-8581) and the caller must treat the entry as a cache MISS.

    Cached rows retain the materialization timestamp captured when they were
    produced. Aggregate/pocket status, policy and overdue state are read again
    at serve time, and the shared cached object is never mutated.

    L2-F7: an artifact lookup that cannot be PROVEN returns ``None`` — the
    caller re-routes. It does not (as this docstring used to say) merely strip
    the diagnostic freshness block and serve the rows anyway; that fail-open is
    the Bug-8581 defect and it was removed.
    """
    route_type = str(cached.route_type or "").lower()
    if route_type not in {"aggregate", "pocket"}:
        return cached.model_copy(deep=True, update={"cache_status": "cache_hit"})

    # Bug-8581: before anything else, prove the artifact this cached response
    # NAMES is still servable. Deleting or retiring a pocket (or an aggregate)
    # changes nothing in the cache key — an artifact is not part of the model
    # snapshot, so neither ``deployed_version_id`` nor ``deploy_epoch`` moves —
    # and this fast path returns BEFORE ``route_query``, so the matcher's
    # built_for gate never runs on a hit. Observed live (LIVE-POCKET-RLS-001,
    # 2026-08-04): a pocket was DELETEd, its physical table verified gone from
    # the target, and for 15+ seconds the same query kept returning
    # route_type=pocket with the deleted pocket's id and a routed SQL naming a
    # table that no longer existed. Two harms: route metadata and lineage
    # advertise an artifact that is gone, so an operator cannot tell whether the
    # delete took effect; and an operator who deleted the pocket BECAUSE it was
    # serving wrong numbers keeps being served them, with no signal.
    #
    # Returning None here makes the caller treat the entry as a MISS and re-route
    # for real. Checked at SERVE time on every replica, so it needs no eviction
    # message and no cross-replica coordination — the same reason the built_for
    # gate lives at serve time rather than at build time.
    if not await _cached_artifact_still_servable(
        cached, db, model_id=model_id, route_type=route_type
    ):
        return None

    original = cached.freshness
    if original is None or original.last_refreshed_at is None:
        return cached.model_copy(deep=True, update={"freshness": None, "cache_status": "cache_hit"})

    decision = _owner_ir_logical_query.RouteDecision(
        route_type=route_type,
        rewritten_query=cached.routed_sql or "",
        reason=cached.reason,
        aggregate_id=cached.aggregate_id,
        pocket_id=cached.pocket_id,
    )
    freshness = await _result_freshness(
        decision,
        db,
        model_id=model_id,
        materialization_timestamp=original.last_refreshed_at,
    )
    return cached.model_copy(deep=True, update={"freshness": freshness, "cache_status": "cache_hit"})
