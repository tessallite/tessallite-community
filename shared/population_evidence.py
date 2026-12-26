"""Population refusals shared by demand discovery, AI planning and approval."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import QueryLog, QueryMissLog, RouteLog
from shared.deployed_shape import AdvisorShape
from shared.fingerprint_saving import executed_route_filters
from shared.miss_reason_taxonomy import (
    BUILD, aggregate_excluded_history_sql, classify_execution_reason,
    current_demand_history_sql, execution_route_trace_sql,
    miss_excluded_from_optimization, reason_counts_refute_broader_coverage,
)
from shared.source_history import execution_refutes_coverage, valid_source_execution_ids

MISS_RECENCY_WINDOW = timedelta(weeks=1)


def normalize_grain(
    grain: set[str],
    name_to_canonical: dict[str, str] | None,
) -> set[str]:
    """Map each grain name to its canonical form."""
    if not name_to_canonical:
        return set(grain)
    return {name_to_canonical.get(name, name) for name in grain}


def row_refutes_broader_coverage(miss: QueryMissLog, week_ago: datetime) -> bool:
    """Does THIS miss row carry a RECENT coverage-refuting refusal? (Bug-8792)

    The refutation must be recent, and that is enforced on BOTH axes.
    ``occurrence_count`` is a lifetime BUILD total, so a group can clear the
    weekly-RATE branch on months-old population refusals while every miss this
    week is a REPAIR miss against a broader artifact that serves fine once
    refreshed; discounting that artifact buys a redundant CTAS and its refresh
    cadence forever.

    ``last_seen >= week_ago`` gates the ROW. It is not redundant with the
    group-level recency check in :func:`find_miss_candidates`: that one runs on
    the group's MAX last_seen, so a 190-day-old row rides into a group kept
    alive by a different fingerprint at the same grain — and its months-old
    current ``miss_reason`` would refute through the deliberately un-windowed
    fallback leg of ``reason_counts_refute_broader_coverage``. This is the
    precondition that function's docstring assumes; establish it, do not assume
    it (round-1 review found the history leg, round-2 the fallback leg; both
    executed counter-examples).

    ``since=week_ago`` then gates each HISTORY entry, so a recent row cannot
    refute on a refusal it stopped seeing months ago.

    Extracted as a named rule (Bug-9499) because the AI advisor needs the SAME
    answer this analyzer computes. Two copies of a two-axis recency window is
    exactly the drift the deterministic and LLM recommenders already suffered
    once (Bug-8465).
    """
    last_seen = miss.last_seen_at
    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)
    return last_seen >= week_ago and reason_counts_refute_broader_coverage(
        getattr(miss, "miss_reason_counts_json", None),
        getattr(miss, "miss_reason", None),
        since=week_ago,
    )


async def coverage_refuted_grains(
    model_id: object,
    db: AsyncSession,
    persona_id: object | None = None,
    *,
    shape: AdvisorShape | None = None,
    name_to_canonical: dict[str, str] | None = None,
) -> set[frozenset[str]]:
    """Return recently refuted grains, canonicalized when a name map is supplied.

    Use the same recency rule as demand discovery. A build association does
    not establish that the router could serve the missed query. Every
    persona's misses are read unless ``persona_id`` narrows the read.
    """
    predicates = [
        QueryMissLog.model_id == model_id,
    ]
    if persona_id is not None:
        predicates.append(QueryMissLog.persona_id == persona_id)
    week_ago = datetime.now(timezone.utc) - MISS_RECENCY_WINDOW
    misses = (await db.execute(select(QueryMissLog).where(*predicates))).scalars().all()
    execution_refutations = None
    if misses and shape is not None and shape.has_invalid_workload_fields:
        rows, verified = await recent_miss_executions(db, model_id, misses, week_ago, shape)
        execution_refutations = {
            (fp, persona) for fp, persona, bind, _, excluded, _, route, execution_id in rows
            if execution_id in verified and not excluded and classify_execution_reason(bind, route) == BUILD
            and execution_refutes_coverage(bind, route)
        }
    refuted: set[frozenset[str]] = set()
    for miss in misses:
        if miss_excluded_from_optimization(
            getattr(miss, "miss_reason_counts_json", None), getattr(miss, "miss_reason", None),
        ):
            continue
        grain = miss.requested_grain or []
        if not grain and not (miss.requested_measures or []):
            continue
        if execution_refutations is not None:
            if (miss.query_fingerprint, miss.persona_id) not in execution_refutations:
                continue
        elif not row_refutes_broader_coverage(miss, week_ago):
            continue
        if shape is None or not shape.invalid_workload_fields(
            miss.requested_dimensions, miss.requested_measures, grain=grain,
        ):
            refuted.add(frozenset(normalize_grain(set(grain), name_to_canonical)))
    return refuted


async def recent_miss_executions(db, model_id, misses, since, shape):
    route_trace = execution_route_trace_sql()
    rows = (await db.execute(
        select(QueryLog.query_fingerprint, QueryLog.persona_id, RouteLog.detail,
               QueryLog.fact_group_id, aggregate_excluded_history_sql(), QueryLog.created_at,
               route_trace, QueryLog.id)
        .select_from(QueryLog)
        .outerjoin(RouteLog, (RouteLog.query_log_id == QueryLog.id) & (RouteLog.route_stage == "bind"))
        .where(QueryLog.model_id == model_id,
               QueryLog.query_fingerprint.in_({m.query_fingerprint for m in misses}),
               QueryLog.status == "success", QueryLog.created_at >= since,
               QueryLog.route_type == "source", current_demand_history_sql(),
               *executed_route_filters(include_split_parts=True))
        .order_by(QueryLog.created_at, QueryLog.id, RouteLog.created_at.desc(), RouteLog.id.desc())
    )).all()
    if not shape.has_invalid_workload_fields:
        return rows, None
    scopes = {(m.query_fingerprint, m.persona_id) for m in misses}
    verified = await valid_source_execution_ids(
        db, model_id, shape, (
            execution_id for fp, persona, _, _, excluded, _, _, execution_id in rows
            if (fp, persona) in scopes and not excluded
        ),
    )
    return rows, verified
