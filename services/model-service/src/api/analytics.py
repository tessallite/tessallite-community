"""
Usage analytics API: query volume, top measures, top aggregates, summary.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import case, column, func, select, text, true

from shared.db.models import (
    AggregateDefinition,
    QueryLog,
)
from shared.db.session import get_tenant_db
from shared.hit_rate import (
    ACCELERATED_ROUTE_TYPES,
    COMPOSITE_ROUTE_TYPE,
    UNACCELERATABLE_ROUTE_TYPES,
    eligible_hit_rate,
    query_statistics_filters,
)
from shared.fingerprint_saving import (
    ACCELERATED_ROUTES,
    CACHE_HIT_STATUS as _CACHE_HIT_STATUS,
    WindowSavings,
    combine_savings,
    display_savings_by_artifact,
    executed_route_filters,
)
from src.api._miss_analytics import windowed_miss_runs
from src.api._scope import ensure_model_in_project
from src.api.logs import query_activity_scope
from src.auth.middleware import CurrentUser, forbid_embed_user, is_human_tenant_admin
from src.auth.rbac import caller_has_role, require_role

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/analytics",
    tags=["analytics"],
)

def _exclude_probes(stmt):
    return stmt.where(*query_statistics_filters(QueryLog))


class QueryVolumeBucket(BaseModel):
    bucket: str
    count: int


class TopMeasure(BaseModel):
    measure_name: str
    query_count: int


class TopAggregate(BaseModel):
    aggregate_id: str
    physical_table_name: str
    query_count: int
    grain: list[str] | None = None


class AnalyticsSummary(BaseModel):
    total_queries: int
    # The headline rate includes aggregate, pocket and materialised Named Query serves.
    acceleration_rate: float
    aggregate_hit_rate: float
    top_measure: str | None
    # Live materialised Named Query serves have their own route count and
    # contribute to the model's acceleration rate.
    named_query_hits: int = 0
    # Bug-9412 (F-030-08): the average of the query-router's route execution
    # time (QueryLog.execution_ms). It starts after the gateway's work and
    # excludes result-cache re-serves, so it is NOT end-to-end response time
    # and is named for what it measures.
    avg_route_execution_ms: float | None
    # Bug-9127: the average measured end-to-end response time
    # (QueryLog.response_ms: gateway time before the router call + router wall
    # time), over every successful query that carries it, cache re-serves
    # included with their real wall time. None when no row carries it (rows
    # written before migration 0253, or outside a timed request).
    avg_response_ms: float | None = None


def _date_range(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


@router.get("/query-volume", response_model=list[QueryVolumeBucket])
async def query_volume(
    project_id: UUID,
    model_id: UUID,
    days: int = Query(30, ge=1, le=365),
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("viewer"),  # F-030-02
) -> list[QueryVolumeBucket]:
    since = _date_range(days)
    async for db in get_tenant_db(current_user.tenant_id):
        # F-030-02: the model must belong to the path project (404 otherwise) —
        # without this an analytics path with a foreign model_id would read
        # another project's usage.
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        stmt = (
            select(
                func.date_trunc("day", QueryLog.created_at).label("bucket"),
                func.count().label("cnt"),
            )
            .where(QueryLog.model_id == model_id, QueryLog.created_at >= since, QueryLog.status == "success")
            .group_by(text("1"))
            .order_by(text("1"))
        )
        stmt = _exclude_probes(stmt)
        result = await db.execute(stmt)
        return [
            QueryVolumeBucket(bucket=str(row.bucket.date()), count=row.cnt)
            for row in result.all()
        ]
    return []


async def _top_missed_measures(db, model_id: UUID, since: datetime, limit: int) -> list[TopMeasure]:
    # Count events in the selected window. A miss row supplies the measures,
    # but its lifetime counter tells us nothing about when the requests ran.
    misses = windowed_miss_runs(model_id, since).subquery()
    measures = func.jsonb_array_elements_text(
        case(
            (func.jsonb_typeof(misses.c.requested_measures) == "array", misses.c.requested_measures),
            else_=None,
        )
    ).table_valued(column("measure_name")).render_derived().lateral()
    count = func.count(func.distinct(misses.c.query_id)).label("query_count")
    statement = (
        select(measures.c.measure_name, count)
        .select_from(misses)
        .join(measures, true())
        .where(measures.c.measure_name.is_not(None))
        .group_by(measures.c.measure_name)
        .order_by(count.desc(), measures.c.measure_name)
        .limit(limit)
    )
    return [
        TopMeasure(measure_name=name, query_count=count)
        for name, count in (await db.execute(statement)).all()
    ]


@router.get("/top-measures", response_model=list[TopMeasure])
async def top_measures(
    project_id: UUID,
    model_id: UUID,
    days: int = Query(30, ge=1, le=365),
    limit: int = Query(10, ge=1, le=50),
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> list[TopMeasure]:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        return await _top_missed_measures(db, model_id, _date_range(days), limit)
    return []


@router.get("/top-aggregates", response_model=list[TopAggregate])
async def top_aggregates(
    project_id: UUID,
    model_id: UUID,
    days: int = Query(30, ge=1, le=365),
    limit: int = Query(10, ge=1, le=50),
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> list[TopAggregate]:
    # F-030-24: honour the same ``days`` window as every sibling endpoint and
    # exclude introspect probes, so the top-aggregates panel is consistent with
    # the rest of Usage Analytics instead of reporting all-time totals.
    since = _date_range(days)
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        stmt = (
            select(
                QueryLog.aggregate_id,
                func.count().label("cnt"),
            )
            .where(
                QueryLog.model_id == model_id,
                QueryLog.aggregate_id.is_not(None),
                QueryLog.cache_status.is_distinct_from(_CACHE_HIT_STATUS),
                QueryLog.route_type == "aggregate",
                QueryLog.created_at >= since,
                QueryLog.status == "success",
            )
            .group_by(QueryLog.aggregate_id)
            .order_by(text("cnt DESC"))
            .limit(limit)
        )
        stmt = _exclude_probes(stmt)
        result = await db.execute(stmt)
        rows = result.all()
        agg_ids = [row.aggregate_id for row in rows]
        counts = {row.aggregate_id: row.cnt for row in rows}

        if not agg_ids:
            return []

        agg_stmt = select(AggregateDefinition).where(
            AggregateDefinition.model_id == model_id,
            AggregateDefinition.id.in_(agg_ids),
        )
        agg_result = await db.execute(agg_stmt)
        aggs_by_id = {a.id: a for a in agg_result.scalars().all()}

        out: list[TopAggregate] = []
        for aid in agg_ids:
            agg = aggs_by_id.get(aid)
            if agg:
                out.append(TopAggregate(
                    aggregate_id=str(agg.id),
                    physical_table_name=agg.physical_table_name,
                    query_count=counts[aid],
                    grain=agg.grain,
                ))
        return out
    return []


@router.get("/summary", response_model=AnalyticsSummary)
async def analytics_summary(
    project_id: UUID,
    model_id: UUID,
    days: int = Query(7, ge=1, le=365),
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("viewer"),  # F-030-02
) -> AnalyticsSummary:
    since = _date_range(days)
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        count_stmt = _exclude_probes(select(func.count()).where(
            QueryLog.model_id == model_id,
            QueryLog.created_at >= since,
            QueryLog.status == "success",
        ))
        total_result = await db.execute(count_stmt)
        total_queries = total_result.scalar_one()

        # Count live aggregate, pocket and materialised Named Query serves for
        # the headline rate. Keep the aggregate-only count for its own rate.
        _is_live = QueryLog.cache_status.is_distinct_from(_CACHE_HIT_STATUS)
        hit_stmt = _exclude_probes(select(
            func.count().label("total"),
            func.sum(
                case((QueryLog.aggregate_id.isnot(None) & _is_live, 1), else_=0)
            ).label("agg_hits"),
            func.sum(
                case(
                    (QueryLog.route_type.in_(["aggregate", "pocket"]) & _is_live, 1),
                    else_=0,
                )
            ).label("accel_hits"),
            # F-030-05 (Bug-9134): count structurally unacceleratable ``raw``
            # detail queries so the acceleration-rate DENOMINATOR excludes them,
            # exactly like Model Health's eligible_hit_rate. Without this the two
            # tabs divided by different totals and showed two percentages.
            func.sum(
                case(
                    (QueryLog.route_type.in_(UNACCELERATABLE_ROUTE_TYPES), 1),
                    else_=0,
                )
            ).label("unacceleratable"),
            # Bug-9412: live materialised Named Query serves.
            func.sum(
                case(
                    ((QueryLog.route_type == "named_query") & _is_live, 1),
                    else_=0,
                )
            ).label("named_query_hits"),
        ).where(
            QueryLog.model_id == model_id,
            QueryLog.created_at >= since,
            QueryLog.status == "success",
        ))
        hit_result = await db.execute(hit_stmt)
        hit_row = hit_result.one()
        total_for_rate = int(hit_row.total) if hit_row.total else 0
        accel_hits = int(hit_row.accel_hits or 0)
        agg_hits = int(hit_row.agg_hits or 0)
        unacceleratable = int(hit_row.unacceleratable or 0)
        named_query_hits = int(getattr(hit_row, "named_query_hits", 0) or 0)
        eligible_for_rate = total_for_rate - unacceleratable
        aggregate_hit_rate = (
            (agg_hits / eligible_for_rate * 100) if eligible_for_rate > 0 else 0.0
        )
        # F-030-05: ONE formula, shared with Model Health. accel_hits already
        # excludes cache re-serves (numerator); the denominator excludes raw.
        acceleration_rate = eligible_hit_rate(
            aggregate_hits=accel_hits,
            pocket_hits=0,
            total_queries=total_for_rate,
            unacceleratable_queries=unacceleratable,
            named_query_hits=named_query_hits,
        ) * 100

        # Bug-6426: a cache re-serve carries execution_ms=0 as a served-from-cache
        # SENTINEL, not a measured latency. Averaging those zeros drags the
        # reported avg response time toward 0 and misrepresents real execution
        # latency (models.py: these zeros "must never be averaged into" savings/
        # timing). Exclude cache re-serves so avg_route_execution_ms reflects
        # real runs.
        # Bug-9412: also exclude structurally unacceleratable (``raw``) queries
        # from the average — raw detail queries execute against the source
        # without any acceleration and are often much slower, dragging the
        # average up in a way that misrepresents the governed model's
        # performance. The same denominator exclusion already applied to the
        # hit-rate numerator/denominator must apply here.
        avg_stmt = _exclude_probes(select(func.avg(QueryLog.execution_ms)).where(
            query_activity_scope(current_user),
            QueryLog.model_id == model_id,
            QueryLog.created_at >= since,
            QueryLog.execution_ms.isnot(None),
            QueryLog.cache_status.is_distinct_from(_CACHE_HIT_STATUS),
            QueryLog.route_type.notin_(UNACCELERATABLE_ROUTE_TYPES),
            QueryLog.status == "success",
        ))
        avg_result = await db.execute(avg_stmt)
        avg_ms = avg_result.scalar_one()

        # Bug-9127: end-to-end response time. Unlike execution_ms, response_ms
        # is a real measurement for cache re-serves too, so they are included.
        response_stmt = _exclude_probes(select(func.avg(QueryLog.response_ms)).where(
            query_activity_scope(current_user),
            QueryLog.model_id == model_id,
            QueryLog.created_at >= since,
            QueryLog.response_ms.isnot(None),
            QueryLog.status == "success",
        ))
        response_avg = (await db.execute(response_stmt)).scalar_one()

        can_author = await caller_has_role(db, current_user, project_id, "modeler", model_id)
        top = await _top_missed_measures(db, model_id, since, 1) if can_author else []

        return AnalyticsSummary(
            total_queries=total_queries,
            acceleration_rate=round(acceleration_rate, 1),
            aggregate_hit_rate=round(aggregate_hit_rate, 1),
            top_measure=top[0].measure_name if top else None,
            named_query_hits=named_query_hits,
            avg_route_execution_ms=(
                round(float(avg_ms), 1) if avg_ms is not None else None
            ),
            avg_response_ms=(
                round(float(response_avg), 1) if response_avg is not None else None
            ),
        )
    return AnalyticsSummary(
        total_queries=0,
        acceleration_rate=0.0,
        aggregate_hit_rate=0.0,
        top_measure=None,
        named_query_hits=0,
        avg_route_execution_ms=None,
        avg_response_ms=None,
    )


class RoutingBreakdown(BaseModel):
    route_type: str
    count: int
    pct: float


@router.get("/routing-breakdown", response_model=list[RoutingBreakdown])
async def routing_breakdown(
    project_id: UUID,
    model_id: UUID,
    days: int = Query(30, ge=1, le=365),
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("viewer"),  # F-030-02
) -> list[RoutingBreakdown]:
    since = _date_range(days)
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Cache hits count only as cache. Other rows keep their recorded route.
        effective_route = case(
            (QueryLog.cache_status == _CACHE_HIT_STATUS, "cache"),
            else_=QueryLog.route_type,
        ).label("route_type")
        stmt = (
            select(
                effective_route,
                func.count().label("cnt"),
            )
            .where(
                QueryLog.model_id == model_id,
                QueryLog.created_at >= since,
                QueryLog.status == "success",
                QueryLog.route_type.in_(
                    ("source", "raw", *ACCELERATED_ROUTE_TYPES, COMPOSITE_ROUTE_TYPE)
                ),
            )
            .group_by(effective_route)
            .order_by(text("cnt DESC"))
        )
        stmt = _exclude_probes(stmt)
        result = await db.execute(stmt)
        rows = result.all()
        total = sum(r.cnt for r in rows) or 1
        return [
            RoutingBreakdown(
                route_type=r.route_type,
                count=r.cnt,
                pct=round(r.cnt / total * 100, 1),
            )
            for r in rows
        ]
    return []


class EstimatedSavings(BaseModel):
    accelerated_queries: int
    total_queries: int
    # Kept for consumers of the original measured figure. Estimates use their
    # own field and are never included in this value.
    time_saved_ms: int | None
    matched_queries: int = 0
    time_savings: WindowSavings


@router.get("/estimated-savings", response_model=EstimatedSavings)
async def estimated_savings(
    project_id: UUID,
    model_id: UUID,
    days: int = Query(30, ge=1, le=365),
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("modeler"),
) -> EstimatedSavings:
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Retirement changes savings eligibility, never the recorded route.
        counts = _exclude_probes(select(
            func.count(),
            func.count().filter(
                QueryLog.route_type.in_(ACCELERATED_ROUTES), *executed_route_filters(),
            ),
        ).where(
            QueryLog.model_id == model_id,
            QueryLog.created_at >= since,
            QueryLog.created_at <= now,
            QueryLog.status == "success",
        ))
        total, accelerated = (await db.execute(counts)).one()
        aggregates = await display_savings_by_artifact(db, model_id, since, now)
        pockets = await display_savings_by_artifact(db, model_id, since, now, route="pocket")
        savings = combine_savings([*aggregates.values(), *pockets.values()])
        return EstimatedSavings(
            accelerated_queries=accelerated,
            total_queries=total,
            time_saved_ms=round(savings.measured.amount) if savings.measured else None,
            matched_queries=savings.measured.matched_runs if savings.measured else 0,
            time_savings=savings,
        )
    return EstimatedSavings(
        accelerated_queries=0, total_queries=0, time_saved_ms=None, time_savings=WindowSavings(0),
    )


class TopUser(BaseModel):
    user_identity: str
    query_count: int


@router.get("/top-users", response_model=list[TopUser])
async def top_users(
    project_id: UUID,
    model_id: UUID,
    days: int = Query(30, ge=1, le=365),
    limit: int = Query(10, ge=1, le=50),
    current_user: CurrentUser = Depends(forbid_embed_user),
    _: None = require_role("viewer"),  # F-030-02
) -> list[TopUser]:
    if not is_human_tenant_admin(current_user):
        raise HTTPException(status_code=403, detail="Tenant admin access required")
    since = _date_range(days)
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        identity = func.coalesce(QueryLog.actor_identity, QueryLog.user_identity)
        stmt = (
            select(
                identity.label("user_identity"),
                func.count().label("cnt"),
            )
            .where(
                QueryLog.model_id == model_id,
                QueryLog.created_at >= since,
                identity.is_not(None),
                QueryLog.status == "success",
            )
            .group_by(identity)
            .order_by(text("cnt DESC"))
            .limit(limit)
        )
        stmt = _exclude_probes(stmt)
        result = await db.execute(stmt)
        return [
            TopUser(user_identity=row.user_identity, query_count=row.cnt)
            for row in result.all()
        ]
    return []
