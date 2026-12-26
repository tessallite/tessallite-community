"""Savings comparisons over recorded executions and materialisation refreshes.

The one accounting of displayed and recorded savings: Usage Analytics, Model
Health, aggregate ROI and the measured saving a retirement records all read
``display_savings_by_artifact``. Request statistics exclude internal split
reads. Artifact ROI and retirement include those executions when they are
comparable. Cache re-serves and metadata probes provide neither a source
baseline nor an accelerated observation.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, case, func, literal, or_, select, true
from sqlalchemy.orm import aliased

from shared.db.models import (
    AggregateDefinition, AggregateLifecycleEvent, AggregateRefreshRun,
    PocketDefinition, PocketRefreshRun, QueryLog,
)
from shared.materialization.status import DISABLED, RETIRED
from shared.query_log_client_kinds import INTERNAL_SPLIT_PROTOCOL, OPTIMIZER_EXCLUDED_CLIENT_KINDS

#: Protocol of member-discovery probes (Bug-6425) and cache status of a
#: result-cache re-serve (Bug-6426): neither executed a route.
DISCOVERY_PROTOCOL = "discover_members"
CACHE_HIT_STATUS = "cache_hit"
ACCELERATED_ROUTES = ("aggregate", "pocket")


def executed_route_filters(*, include_split_parts: bool = False, query_log=QueryLog) -> list:
    """Filter real route executions; request metrics exclude split children.

    Optimizer valuation opts into the independently executed governed children.
    Composite parents are excluded by its source/aggregate route predicate.
    Cache re-serves and member-discovery probes never execute a route.
    """
    return [
        query_log.cache_status.is_distinct_from(CACHE_HIT_STATUS),
        query_log.protocol.is_distinct_from(DISCOVERY_PROTOCOL),
        *([] if include_split_parts else [
            query_log.protocol.is_distinct_from(INTERNAL_SPLIT_PROTOCOL),
        ]),
        (query_log.client_kind.not_in(OPTIMIZER_EXCLUDED_CLIENT_KINDS)
         | query_log.client_kind.is_(None)),
    ]


# Fingerprints fold literal values into one demand shape. Display comparisons
# keep literal variants and their recorded caller context apart.
_DISPLAY_IDENTITY = (
    QueryLog.query_fingerprint, QueryLog.raw_query, QueryLog.persona_id,
    QueryLog.actor_account_id, QueryLog.user_identity, QueryLog.protocol, QueryLog.fact_group_id,
)


def _difference(baseline: float, count: int, actual: float) -> float:
    return float(baseline) * count - float(actual)


@dataclass(frozen=True)
class SavingFigure:
    amount: float
    matched_runs: int
    baseline_from: datetime | None = None
    baseline_to: datetime | None = None


@dataclass(frozen=True)
class WindowSavings:
    accelerated_runs: int
    measured: SavingFigure | None = None
    estimated: SavingFigure | None = None


def combine_savings(windows: Iterable[WindowSavings]) -> WindowSavings:
    """Combine disjoint routes or artifacts, keeping each comparison basis separate."""
    windows = list(windows)

    def combine(figures: list[SavingFigure]) -> SavingFigure | None:
        if not figures:
            return None
        return SavingFigure(
            sum(f.amount for f in figures),
            sum(f.matched_runs for f in figures),
            min((f.baseline_from for f in figures if f.baseline_from is not None), default=None),
            max((f.baseline_to for f in figures if f.baseline_to is not None), default=None),
        )

    return WindowSavings(
        sum(w.accelerated_runs for w in windows),
        combine([w.measured for w in windows if w.measured is not None]),
        combine([w.estimated for w in windows if w.estimated is not None]),
    )


def _matching_query(previous, request_columns):
    return and_(
        previous.query_fingerprint == request_columns.query_fingerprint,
        *(
            getattr(previous, field.key).is_not_distinct_from(request_columns[field.key])
            for field in _DISPLAY_IDENTITY[1:]
        ),
    )


def _display_comparison(model_id, since, until, value, builds, artifact_id, route, *, split_parts):
    route_filters = executed_route_filters(include_split_parts=split_parts)
    window = (
        QueryLog.model_id == model_id, QueryLog.status == "success",
        QueryLog.created_at >= since, QueryLog.created_at <= until, *route_filters,
    )
    accelerated = (
        select(
            artifact_id.label("artifact_id"), *_DISPLAY_IDENTITY,
            func.count().label("runs"), func.count(value).label("timed_runs"),
            func.sum(value).label("actual"),
        )
        .join(builds, builds.c.artifact_id == artifact_id)
        .where(*window, QueryLog.route_type == route)
        .group_by(artifact_id, *_DISPLAY_IDENTITY)
        .subquery("accelerated")
    )
    previous = aliased(QueryLog)
    matching = _matching_query(previous, accelerated.c)
    # Use the same probe and cache filters on both sides of the comparison.
    previous_filters = executed_route_filters(query_log=previous, include_split_parts=split_parts)
    observed = (
        select(func.count().label("runs"), func.avg(getattr(previous, value.key)).label("mean"))
        .where(
            matching, previous.model_id == model_id, previous.status == "success",
            previous.route_type == "source", previous.created_at >= since,
            previous.created_at <= until, *previous_filters,
        )
        .correlate(accelerated)
        .lateral("same_window")
    )
    prior = (
        select(getattr(previous, value.key).label("value"), previous.created_at)
        .where(
            matching, observed.c.runs == 0, previous.model_id == model_id,
            previous.status == "success", previous.created_at < builds.c.build_at,
            previous.route_type.in_(("source", *ACCELERATED_ROUTES)),
            getattr(previous, artifact_id.key).is_distinct_from(accelerated.c.artifact_id),
            getattr(previous, value.key).is_not(None), *previous_filters,
        )
        .order_by(previous.created_at.desc(), previous.id.desc())
        .limit(1)
        .correlate(accelerated, builds, observed)
        .lateral("pre_build")
    )
    return (
        select(
            builds.c.artifact_id, builds.c.refresh_cost, accelerated.c.runs,
            accelerated.c.timed_runs, accelerated.c.actual, observed.c.mean,
            prior.c.value, prior.c.created_at,
        )
        .select_from(builds)
        .outerjoin(accelerated, accelerated.c.artifact_id == builds.c.artifact_id)
        .outerjoin(observed, true())
        .outerjoin(prior, true())
    )


async def _retained_build_baselines(db, model_id, missing_ids, since, until, builds, *, split_parts):
    """Reuse recorded optimizer build baselines when their source logs expired."""
    from shared.aggregate_eviction import VALUE_PREDICTED
    from shared.workload_context import context_runs, workload_context_scope

    events = (await db.execute(
        select(AggregateLifecycleEvent)
        .where(
            AggregateLifecycleEvent.model_id == model_id,
            AggregateLifecycleEvent.aggregate_id.in_(missing_ids),
            AggregateLifecycleEvent.event_type == VALUE_PREDICTED,
            AggregateLifecycleEvent.occurred_at <= until,
            AggregateLifecycleEvent.payload["context_baseline_ms"].as_string().is_not(None),
        )
        .order_by(AggregateLifecycleEvent.occurred_at.desc(), AggregateLifecycleEvent.id.desc())
    )).scalars()
    baselines = {}
    keys = set()
    for event in events:
        baseline = (event.payload or {}).get("context_baseline_ms")
        if not isinstance(baseline, dict) or not baseline or event.aggregate_id in baselines:
            continue
        scoped = {}
        for key, amount in baseline.items():
            try:
                workload_context_scope(key)
            except (TypeError, ValueError):
                continue
            if type(amount) in (int, float):
                scoped[key] = amount
        if scoped:
            baselines[event.aggregate_id] = (event.occurred_at, scoped)
            keys.update(scoped)
    if not keys:
        return {}

    previous = aliased(QueryLog)
    match = _matching_query(previous, QueryLog.__table__.c)
    build_at = (
        select(builds.c.build_at)
        .where(builds.c.artifact_id == QueryLog.aggregate_id)
        .correlate(QueryLog)
        .scalar_subquery()
    )
    has_baseline = (
        select(previous.id).where(
            match, previous.model_id == model_id, previous.status == "success",
            *executed_route_filters(query_log=previous, include_split_parts=split_parts),
            or_(
                and_(previous.route_type == "source", previous.created_at >= since,
                     previous.created_at <= until),
                and_(previous.created_at < build_at, previous.route_type.in_(("source", *ACCELERATED_ROUTES)),
                     previous.aggregate_id.is_distinct_from(QueryLog.aggregate_id),
                     previous.execution_ms.is_not(None)),
            ),
        ).correlate(QueryLog).exists()
    )
    totals = defaultdict(float)
    counts = defaultdict(int)
    async with aclosing(context_runs(
        db, model_id, keys, QueryLog.aggregate_id.in_(baselines),
        QueryLog.route_type == "aggregate", QueryLog.created_at >= since,
        QueryLog.created_at <= until, ~has_baseline,
        *([] if split_parts else [QueryLog.protocol.is_distinct_from(INTERNAL_SPLIT_PROTOCOL)]),
    )) as runs:
        async for context, run in runs:
            captured_at, baseline = baselines[run.aggregate_id]
            if run.bind_rows == 1 and context in baseline and run.created_at >= captured_at:
                totals[run.aggregate_id] += _difference(baseline[context], 1, run.execution_ms)
                counts[run.aggregate_id] += 1
    return {
        key: SavingFigure(amount, counts[key], baselines[key][0], baselines[key][0])
        for key, amount in totals.items()
    }


async def display_savings_by_artifact(
    db, model_id: UUID, since: datetime, until: datetime, *,
    value=QueryLog.execution_ms, route: str = "aggregate",
    ids: Iterable[UUID] | None = None, include_split_parts: bool = False,
    include_retired: bool = False,
) -> dict[UUID, WindowSavings]:
    """Return signed savings, with costs charged once per artifact in the window.

    An estimated comparison uses the latest retained observation of the same
    request before the first successful build. Missing history stays unknown.
    Refresh elapsed time has a comparable unit. Scan telemetry for refreshes is
    unavailable, so byte figures represent query bytes only.

    Current figures cover live artifacts only. ``include_retired`` keeps
    retired and disabled artifacts, for the saving a retirement records about
    the window that ends with it.
    """
    if route == "aggregate":
        artifact, run, artifact_id, refresh_id = (
            AggregateDefinition, AggregateRefreshRun,
            QueryLog.aggregate_id, AggregateRefreshRun.aggregate_definition_id,
        )
    elif route == "pocket":
        artifact, run, artifact_id, refresh_id = (
            PocketDefinition, PocketRefreshRun,
            QueryLog.pocket_id, PocketRefreshRun.pocket_definition_id,
        )
    else:
        raise ValueError(f"Unsupported saving route: {route}")

    refresh_ms = func.extract("epoch", run.completed_at - run.started_at) * 1000
    completed_in_window = and_(
        run.completed_at >= since, run.completed_at <= until,
        run.status == AggregateRefreshRun.STATUS_COMPLETED,
    )
    refresh_cost = (
        func.coalesce(func.sum(case((completed_in_window, refresh_ms))), 0)
        if value.key == "execution_ms" else literal(0)
    )
    builds = (
        select(
            artifact.id.label("artifact_id"),
            func.min(run.started_at).filter(
                run.status == AggregateRefreshRun.STATUS_COMPLETED, run.completed_at <= until,
            ).label("build_at"),
            refresh_cost.label("refresh_cost"),
        )
        .outerjoin(run, refresh_id == artifact.id)
        .where(artifact.model_id == model_id)
        .group_by(artifact.id)
    )
    if not include_retired:
        builds = builds.where(artifact.retired_at.is_(None), artifact.status.not_in((RETIRED, DISABLED)))
    if ids is not None:
        ids = tuple(ids)
        if not ids:
            return {}
        builds = builds.where(artifact.id.in_(ids))
    builds = builds.cte("builds")
    statement = _display_comparison(
        model_id, since, until, value, builds, artifact_id, route,
        split_parts=include_split_parts,
    )

    by_artifact: dict[UUID, list[WindowSavings]] = {}
    costs: dict[UUID, float] = {}
    for artifact_key, cost, runs, timed, actual, mean, baseline, date in (await db.execute(statement)):
        costs[artifact_key] = float(cost)
        runs, timed = runs or 0, timed or 0
        measured = estimated = None
        if timed and mean is not None:
            measured = SavingFigure(_difference(mean, timed, actual), timed)
        elif timed and baseline is not None:
            estimated = SavingFigure(_difference(baseline, timed, actual), timed, date, date)
        by_artifact.setdefault(artifact_key, []).append(WindowSavings(runs, measured, estimated))

    windows = {key: combine_savings(observations) for key, observations in by_artifact.items()}
    if route == "aggregate" and value.key == "execution_ms":
        missing = [
            key for key, w in windows.items()
            if w.accelerated_runs > sum(f.matched_runs for f in (w.measured, w.estimated) if f)
        ]
        if missing:
            retained = await _retained_build_baselines(
                db, model_id, missing, since, until, builds, split_parts=include_split_parts,
            )
            for key, figure in retained.items():
                windows[key] = combine_savings([windows[key], WindowSavings(0, estimated=figure)])

    result = {}
    for key, window in windows.items():
        cost = costs[key]
        measured, estimated = window.measured, window.estimated
        covered = (measured.matched_runs if measured else 0) + (estimated.matched_runs if estimated else 0)
        # Assign each unit of refresh time once, in proportion to comparable runs.
        if measured:
            measured = SavingFigure(measured.amount - cost * measured.matched_runs / covered, measured.matched_runs)
        elif not window.accelerated_runs and cost:
            measured = SavingFigure(-cost, 0)
        if estimated:
            estimated = SavingFigure(
                estimated.amount - cost * estimated.matched_runs / covered,
                estimated.matched_runs, estimated.baseline_from, estimated.baseline_to,
            )
        result[key] = WindowSavings(window.accelerated_runs, measured, estimated)
    return result
