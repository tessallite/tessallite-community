"""Model metrics endpoint for query routing observability."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import case, func, select

from shared.db.models import (
    AggregateDefinition,
    AggregateRefreshPolicy,
    AggregateRefreshRun,
    PocketDefinition,
    QueryLog,
)
from shared.db.session import get_tenant_db
from shared.hit_rate import (
    UNACCELERATABLE_ROUTE_TYPES,
    eligible_hit_rate as _eligible_hit_rate,
    query_statistics_filters,
)
from shared.materialization.status import FRESH, RETIRED, STALE
from shared.pocket.budget import current_pocket_usage
from shared.fingerprint_saving import (
    CACHE_HIT_STATUS as _CACHE_HIT_STATUS,
    WindowSavings,
    combine_savings,
    display_savings_by_artifact,
)
from shared.staleness_gate import artifact_overdue, resolve_overdue_grace_seconds
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import caller_has_role, require_role
from src.api._miss_analytics import windowed_miss_runs
from src.api._scope import ensure_model_in_project

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}",
    tags=["metrics"],
)

# Bug-6426: an in-TTL result-cache re-serve is logged with the ORIGINAL
# route_type (aggregate/pocket/source) so volume/top-user analytics stay
# correct, but with ``execution_ms=0``/``bytes_processed=0`` that are NOT real
# measurements. ``cache_status="cache_hit"`` marks these rows. Acceleration-rate
# and cost-savings rollups MUST exclude them: a cache re-serve is not a new
# acceleration hit, and its zeros must not be averaged into savings. NULL means
# a live execution, so ``IS DISTINCT FROM 'cache_hit'`` keeps historical/live
# rows counted while dropping cache re-serves.

# Bug-8180 / F-030-05: the unacceleratable route-type set and the eligible
# hit-rate formula now live in ``shared.hit_rate`` so Model Health and Usage
# Analytics compute ONE number. Aliased to the historical private name so the
# existing SQL references below are unchanged.
_UNACCELERATABLE_ROUTE_TYPES = UNACCELERATABLE_ROUTE_TYPES


class HourlyVolume(BaseModel):
    hour: str
    total: int
    aggregate_hits: int
    pocket_hits: int
    source_hits: int
    # Bug-6426: cache re-serves per hour, kept distinct from real acceleration.
    cache_hits: int = 0
    # Bug-9412: live materialised Named Query serves per hour, kept out of
    # source_hits so the source bar only counts real source executions.
    named_query_hits: int = 0


class RefreshHealthItem(BaseModel):
    aggregate_id: str
    physical_table_name: str
    status: str
    last_status: str | None
    last_completed_at: str | None
    next_refresh_cron: str | None
    schedule_overdue: bool
    rows_written: int | None


class MissSummaryItem(BaseModel):
    query_fingerprint: str
    occurrence_count: int
    last_seen_at: str
    grain: list[str]
    measures: list[str]


class PocketSummaryItem(BaseModel):
    pocket_id: str
    physical_table_name: str
    status: str
    hit_count: int
    ttl_days: int
    last_refresh_at: str | None
    last_access_at: str | None


class ModelMetrics(BaseModel):
    model_id: str
    window_hours: int
    total_queries: int
    aggregate_hits: int
    pocket_hits: int
    source_hits: int
    # Bug-6426: in-TTL result-cache re-serves. They keep their original
    # route_type for volume/top-user analytics but are NOT real acceleration
    # events, so they are reported as a DISTINCT number and excluded from
    # aggregate_hits / pocket_hits / hit_rate / bytes_avoided. Business report:
    # "queries accelerated by an aggregate/pocket" vs "queries served from the
    # result cache" are separate, decomposable figures — never conflated.
    cache_hits: int
    # Live materialised Named Query serves have their own route count and
    # contribute to both model hit rates along with aggregate and pocket serves.
    named_query_hits: int = 0
    hit_rate: float
    # Bug-8180: structurally unacceleratable queries (route_type="raw" —
    # explicit ungrouped flat-row detail pulls) are reported both as a rate
    # of total traffic (``unacceleratable``) and a raw count
    # (``unacceleratable_queries``), and excluded from a second,
    # eligibility-scoped hit rate so a rise in detail-query traffic cannot
    # be misread as a drop in acceleration coverage.
    unacceleratable: float
    unacceleratable_queries: int
    eligible_queries: int
    eligible_hit_rate: float
    # Bug-9412 (F-030-11): an ESTIMATE, from source-route baselines per query
    # fingerprint. None when accelerated queries ran but none of them has a
    # source baseline to compare against: the saving is unknown, not zero, and
    # the UI shows a dash.
    bytes_avoided: int | None
    query_byte_savings: WindowSavings | None = None
    hourly_volume: list[HourlyVolume]
    refresh_health: list[RefreshHealthItem]
    miss_summary: list[MissSummaryItem]
    pocket_hit_rate: float
    pocket_time_saved_ms: int | None
    pocket_time_savings: WindowSavings | None = None
    pocket_storage_bytes: int | None
    pocket_evictions_24h: int
    top_pockets: list[PocketSummaryItem]


@router.get("/metrics", response_model=ModelMetrics)
async def get_model_metrics(
    project_id: UUID,
    model_id: UUID,
    window_hours: int = Query(24, ge=1, le=720),
    current_user: CurrentUser = Depends(forbid_embed_user),
    # F-030-02: project RBAC — model metrics expose per-model usage; a caller
    # with no binding to this project gets 403. The model-in-project check
    # below stays (404 for a foreign/missing model id).
    _: None = require_role("viewer"),
) -> ModelMetrics:
    async for db in get_tenant_db(current_user.tenant_id):
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)

        now = datetime.now(timezone.utc)
        since = now - timedelta(hours=window_hours)

        # F-030-09: exclude introspect probe rows from every count.
        # F-030-12: aggregate route counts in SQL rather than loading the whole
        # window into memory.
        base_filters = (
            QueryLog.model_id == model_id,
            QueryLog.created_at >= since,
            QueryLog.status == "success",
            *query_statistics_filters(QueryLog),
        )

        # Bug-6426: a cache re-serve (cache_status="cache_hit") is NOT an
        # acceleration event — its zeros would inflate the acceleration rate and
        # dilute savings. Count real aggregate/pocket acceleration only for LIVE
        # rows, and report cache re-serves as a separate ``cache_hits`` figure.
        _is_live = QueryLog.cache_status.is_distinct_from(_CACHE_HIT_STATUS)
        _is_cache_hit = QueryLog.cache_status == _CACHE_HIT_STATUS
        rollup_stmt = select(
            func.count().label("total"),
            func.coalesce(
                func.sum(
                    case(
                        ((QueryLog.route_type == "aggregate") & _is_live, 1),
                        else_=0,
                    )
                ),
                0,
            ).label("aggregate_hits"),
            func.coalesce(
                func.sum(
                    case(
                        ((QueryLog.route_type == "pocket") & _is_live, 1),
                        else_=0,
                    )
                ),
                0,
            ).label("pocket_hits"),
            func.coalesce(
                func.sum(case((_is_cache_hit, 1), else_=0)), 0
            ).label("cache_hits"),
            # Bug-9412: live materialised Named Query serves, a distinct kind.
            func.coalesce(
                func.sum(
                    case(
                        ((QueryLog.route_type == "named_query") & _is_live, 1),
                        else_=0,
                    )
                ),
                0,
            ).label("named_query_hits"),
            # Bug-8180: count structurally unacceleratable rows in the same
            # rollup so eligible_hit_rate can exclude them from the
            # denominator without a second query.
            func.coalesce(
                func.sum(
                    case(
                        (QueryLog.route_type.in_(_UNACCELERATABLE_ROUTE_TYPES), 1),
                        else_=0,
                    )
                ),
                0,
            ).label("unacceleratable_queries"),
        ).where(*base_filters)
        rollup = (await db.execute(rollup_stmt)).one()

        total_queries = int(rollup.total or 0)
        aggregate_hits = int(rollup.aggregate_hits or 0)
        pocket_hits = int(rollup.pocket_hits or 0)
        cache_hits = int(rollup.cache_hits or 0)
        named_query_hits = int(rollup.named_query_hits or 0)
        unacceleratable_queries = int(rollup.unacceleratable_queries or 0)
        # source_hits = live source executions. total = live source + live
        # aggregate + live pocket + cache re-serves, so source is the remainder.
        # (route_type="raw" unacceleratable rows are NOT their own bucket here —
        # they remain part of source_hits/total for volume accounting, same as
        # before; Bug-8180 only changes the acceleration-rate DENOMINATOR below.)
        # Bug-9412: live materialised Named Query serves are their own bucket.
        source_hits = (
            total_queries - aggregate_hits - pocket_hits - named_query_hits - cache_hits
        )
        # Acceleration rate reflects REAL acceleration only; cache re-serves are
        # neither numerator nor conflated with it (they are reported separately).
        hit_rate = (
            (aggregate_hits + pocket_hits + named_query_hits) / total_queries
            if total_queries else 0.0
        )
        # Bug-8180 / F-030-05: eligible_hit_rate excludes structurally
        # unacceleratable queries from the denominator so a rise in raw-route
        # detail traffic cannot be misread as declining coverage. Computed
        # through the shared formula so Usage Analytics agrees exactly.
        eligible_queries = total_queries - unacceleratable_queries
        eligible_hit_rate = _eligible_hit_rate(
            aggregate_hits=aggregate_hits,
            pocket_hits=pocket_hits,
            total_queries=total_queries,
            unacceleratable_queries=unacceleratable_queries,
            named_query_hits=named_query_hits,
        )
        unacceleratable = unacceleratable_queries / total_queries if total_queries else 0.0
        can_author = await caller_has_role(db, current_user, project_id, "modeler", model_id)
        query_byte_savings = None
        if can_author:
            aggregate_bytes = await display_savings_by_artifact(
                db, model_id, since, now, value=QueryLog.bytes_processed,
            )
            pocket_bytes = await display_savings_by_artifact(
                db, model_id, since, now, value=QueryLog.bytes_processed, route="pocket",
            )
            query_byte_savings = combine_savings([*aggregate_bytes.values(), *pocket_bytes.values()])

        hourly_volume = await _build_hourly_volume(db, base_filters, since, now)

        refresh_health: list[RefreshHealthItem] = []
        miss_summary: list[MissSummaryItem] = []
        pockets: list[PocketDefinition] = []
        pocket_time_savings = None
        pocket_storage_bytes = None
        pocket_evictions_24h = 0
        if can_author:
            aggs_result = await db.execute(
                select(AggregateDefinition)
                .where(AggregateDefinition.model_id == model_id, AggregateDefinition.status != RETIRED)
            )
            aggs = list(aggs_result.scalars().all())

            grace = resolve_overdue_grace_seconds("aggregate")
            for agg in aggs:
                run_result = await db.execute(
                    select(AggregateRefreshRun)
                    .where(AggregateRefreshRun.aggregate_definition_id == agg.id)
                    .order_by(AggregateRefreshRun.started_at.desc())
                    .limit(1)
                )
                latest_run = run_result.scalar_one_or_none()

                policy_result = await db.execute(
                    select(AggregateRefreshPolicy)
                    .where(AggregateRefreshPolicy.aggregate_definition_id == agg.id)
                )
                policy = policy_result.scalar_one_or_none()

                agg_status = STALE if agg.status == FRESH and agg.is_stale else agg.status
                cron = policy.cron_expression if policy and policy.is_enabled else None
                overdue = (
                    agg.status == FRESH and grace is not None
                    and artifact_overdue(cron, agg.last_refreshed_at, now, grace)
                )

                refresh_health.append(
                    RefreshHealthItem(
                        aggregate_id=str(agg.id),
                        physical_table_name=agg.physical_table_name,
                        status=agg_status,
                        last_status=latest_run.status if latest_run else None,
                        last_completed_at=(latest_run.completed_at.isoformat() if latest_run and latest_run.completed_at else None),
                        next_refresh_cron=cron,
                        schedule_overdue=overdue,
                        rows_written=latest_run.rows_written if latest_run else None,
                    )
                )

            misses = windowed_miss_runs(model_id, since).subquery()
            miss_count = func.count(misses.c.query_id)
            latest = func.max(misses.c.occurred_at)
            miss_rows = (await db.execute(
                select(
                    misses.c.query_fingerprint, misses.c.requested_grain,
                    misses.c.requested_measures, miss_count, latest,
                )
                .group_by(misses.c.miss_id, misses.c.query_fingerprint,
                          misses.c.requested_grain, misses.c.requested_measures)
                .order_by(miss_count.desc(), misses.c.miss_id)
                .limit(10)
            )).all()
            miss_summary = [
                MissSummaryItem(
                    query_fingerprint=fingerprint, occurrence_count=count,
                    last_seen_at=seen.isoformat(), grain=grain or [], measures=measures or [],
                )
                for fingerprint, grain, measures, count, seen in miss_rows
            ]

            pockets_result = await db.execute(
                select(PocketDefinition)
                .where(PocketDefinition.model_id == model_id)
                .order_by(PocketDefinition.hit_count.desc(), PocketDefinition.last_access_at.desc().nullslast())
            )
            pockets = list(pockets_result.scalars().all())

            pocket_time = await display_savings_by_artifact(db, model_id, since, now, route="pocket")
            pocket_time_savings = combine_savings(pocket_time.values())
            pocket_storage_bytes = await current_pocket_usage(model_id, db)
            day_ago = now - timedelta(hours=24)
            pocket_evictions_24h = sum(
                1
                for p in pockets
                if p.retired_at is not None
                and (p.retired_at if p.retired_at.tzinfo else p.retired_at.replace(tzinfo=timezone.utc)) >= day_ago
            )
        pocket_hit_rate = pocket_hits / total_queries if total_queries else 0.0

        top_pockets = [
            PocketSummaryItem(
                pocket_id=str(p.id),
                physical_table_name=p.physical_table_name,
                status=p.status,
                hit_count=int(p.hit_count or 0),
                ttl_days=int(p.ttl_days or 0),
                last_refresh_at=p.last_refresh_at.isoformat() if p.last_refresh_at else None,
                last_access_at=p.last_access_at.isoformat() if p.last_access_at else None,
            )
            for p in pockets[:10]
        ]

        return ModelMetrics(
            model_id=str(model_id),
            window_hours=window_hours,
            total_queries=total_queries,
            aggregate_hits=aggregate_hits,
            pocket_hits=pocket_hits,
            source_hits=source_hits,
            cache_hits=cache_hits,
            named_query_hits=named_query_hits,
            hit_rate=round(hit_rate, 4),
            unacceleratable=round(unacceleratable, 4),
            unacceleratable_queries=unacceleratable_queries,
            eligible_queries=eligible_queries,
            eligible_hit_rate=round(eligible_hit_rate, 4),
            bytes_avoided=(
                round(query_byte_savings.measured.amount)
                if query_byte_savings and query_byte_savings.measured
                else (0 if can_author and not (aggregate_hits or pocket_hits) else None)
            ),
            query_byte_savings=query_byte_savings,
            hourly_volume=hourly_volume,
            refresh_health=refresh_health,
            miss_summary=miss_summary,
            pocket_hit_rate=round(pocket_hit_rate, 4),
            pocket_time_saved_ms=(
                round(pocket_time_savings.measured.amount)
                if pocket_time_savings and pocket_time_savings.measured else None
            ),
            pocket_time_savings=pocket_time_savings,
            pocket_storage_bytes=pocket_storage_bytes,
            pocket_evictions_24h=pocket_evictions_24h,
            top_pockets=top_pockets,
        )


async def _build_hourly_volume(
    db, base_filters: tuple, since: datetime, now: datetime
) -> list[HourlyVolume]:
    """Aggregate per-hour route-type counts in SQL (``date_trunc('hour', ...)``
    GROUP BY) so the window's rows are never loaded into memory (F-030-12).

    The window is already bounded by ``window_hours <= 720`` on the route, so the
    returned histogram is at most 720 rows. Empty hours within the window are
    backfilled to zero so the bar strip renders a continuous timeline.
    """
    hour_col = func.date_trunc("hour", QueryLog.created_at)
    # Bug-6426: real acceleration counts are LIVE-only; cache re-serves are a
    # distinct series so source_hits is not polluted by them.
    _is_live = QueryLog.cache_status.is_distinct_from(_CACHE_HIT_STATUS)
    _is_cache_hit = QueryLog.cache_status == _CACHE_HIT_STATUS
    stmt = (
        select(
            hour_col.label("hour"),
            func.count().label("total"),
            func.coalesce(
                func.sum(
                    case(((QueryLog.route_type == "aggregate") & _is_live, 1), else_=0)
                ),
                0,
            ).label("aggregate_hits"),
            func.coalesce(
                func.sum(
                    case(((QueryLog.route_type == "pocket") & _is_live, 1), else_=0)
                ),
                0,
            ).label("pocket_hits"),
            func.coalesce(
                func.sum(case((_is_cache_hit, 1), else_=0)), 0
            ).label("cache_hits"),
            func.coalesce(
                func.sum(
                    case(((QueryLog.route_type == "named_query") & _is_live, 1), else_=0)
                ),
                0,
            ).label("named_query_hits"),
        )
        .where(*base_filters)
        .group_by(hour_col)
        .order_by(hour_col)
    )
    rows = (await db.execute(stmt)).all()

    counts: dict[str, dict[str, int]] = {}
    for row in rows:
        ts = row.hour
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        key = ts.strftime("%Y-%m-%dT%H:00:00Z")
        total = int(row.total or 0)
        agg = int(row.aggregate_hits or 0)
        pocket = int(row.pocket_hits or 0)
        cache = int(row.cache_hits or 0)
        named_query = int(getattr(row, "named_query_hits", 0) or 0)
        counts[key] = {
            "total": total,
            "aggregate_hits": agg,
            "pocket_hits": pocket,
            "cache_hits": cache,
            "named_query_hits": named_query,
            "source_hits": total - agg - pocket - named_query - cache,
        }

    out: list[HourlyVolume] = []
    cursor = since.replace(minute=0, second=0, microsecond=0)
    _empty = {
        "total": 0, "aggregate_hits": 0, "pocket_hits": 0, "cache_hits": 0,
        "named_query_hits": 0, "source_hits": 0,
    }
    while cursor <= now:
        key = cursor.strftime("%Y-%m-%dT%H:00:00Z")
        vals = counts.get(key, _empty)
        out.append(
            HourlyVolume(
                hour=key,
                total=vals["total"],
                aggregate_hits=vals["aggregate_hits"],
                pocket_hits=vals["pocket_hits"],
                cache_hits=vals["cache_hits"],
                named_query_hits=vals["named_query_hits"],
                source_hits=vals["source_hits"],
            )
        )
        cursor += timedelta(hours=1)

    return out
