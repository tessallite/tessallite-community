"""Aggregate equivalence: when an existing aggregate already is the one asked for.

One rule serves every path that could put a second, equivalent aggregate into
service: the optimizer creator before it builds, and the model service before
it approves or re-enables a definition the scheduler would then build. A
definition is satisfied by a FRESH aggregate of the same model, fact group,
target and grain (order-insensitive) that covers the requested measures and
stores every requested statistic. Measure ids resolve to names through the
DEPLOYED snapshot, so a never-deployed rename cannot hide an equivalent.

Creates and approvals of one (model, target, grain) serialise on one advisory
key, ``same_grain_lock_name``: the creator holds it as a session lock around
its build, and an approval takes it for its transaction, so neither can commit
a second equivalent while the other is in flight.
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.aggregate_selection import statistics_cover
from shared.db.models import AggregateColumn, AggregateDefinition, Measure, Model
from shared.refresh_lock_core import lock_id
from shared.semantic.variant_columns import is_variant

logger = logging.getLogger(__name__)

ROW_COUNT_COLUMN = "__row_count__count"


class DeployedMeasuresUnavailable(ValueError):
    """The model is deployed but its snapshot cannot be read (fail closed)."""


async def deployed_measure_rows(
    model: Any, db: AsyncSession
) -> list[dict] | None:
    """The measure rows of the model's DEPLOYED snapshot.

    ``None`` means "no deployed authority available" — either the model is
    genuinely undeployed (nothing is served from it, so there is nothing to
    diverge from) or its snapshot is unreadable. Callers must NOT fall back to
    live draft rows on the second case: materialising a definition the deployed
    contract does not expose is Bug-9032/Bug-9033. An unreadable snapshot
    returns ``[]``.

    Reads through the SHARED ``deploy_resolver_core.load_deployed_snapshot``, the
    same authority the advisor's ``shared/deployed_shape`` and the query-router's
    pinned shape use — not a second snapshot loader.
    """
    from shared.deploy_resolver_core import load_deployed_snapshot

    try:
        snapshot = await load_deployed_snapshot(
            db, model, family="measures", error_cls=DeployedMeasuresUnavailable,
        )
    except DeployedMeasuresUnavailable:
        logger.warning(
            "Deployed snapshot for model %s is unreadable; refusing to inject "
            "live draft measures into the build (Bug-9033)",
            getattr(model, "id", None),
        )
        return []
    if snapshot is None:
        return None
    return [
        row for row in snapshot.get("measures") or []
        if isinstance(row, dict) and row.get("id") and row.get("name")
    ]


def measure_index(rows: list[dict] | None) -> dict[str, str] | None:
    if rows is None:
        return None
    return {str(row["id"]): str(row["name"]) for row in rows}


def same_grain_lock_name(
    model_id: object,
    grain: list[str],
    target_id: object,
) -> str:
    """Stable advisory-lock name for a (model, grain, target) create.

    Bug-7055: two creators of the SAME grain (a demand ``run_optimizer``
    REST call, a predictive build, and an AI run each call
    ``create_aggregate`` under different — or no — run-level locks) would
    each build a distinct physical table and insert a duplicate
    same-grain ``AggregateDefinition``. Serialise them on ONE key derived
    from the create's identity, not the caller's run type, so any second
    concurrent create waits and then finds the first's committed row.

    Target identity is included because aggregates on distinct validated
    targets are distinct artifacts and must be buildable concurrently. Grain
    is order-insensitive, so the key sorts it. An aggregate is a model object,
    so no persona enters its identity.
    """
    grain_key = ",".join(sorted(str(g) for g in (grain or [])))
    return f"aggregate_create:{model_id}:{target_id}:{grain_key}"


async def find_equivalent_fresh_aggregate(
    *,
    model_id: object,
    grain: list[str],
    fact_group_id: str | None = None,
    measure_names: list[str],
    db: AsyncSession,
    require_exact_measures: bool = False,
    required_statistics=None,
    target_id: object | None = None,
    include_stats: bool = False,
    include_quantiles: bool = False,
    exclude_id: object | None = None,
) -> AggregateDefinition | None:
    """Return an existing ACTIVE aggregate that is a TRUE duplicate of the
    requested (grain, measures), or None.

    A create is a duplicate only when an active aggregate already has the
    identical grain (set-based, order-insensitive) AND already covers every
    requested measure. Requiring measure coverage is
    what keeps this guard from short-circuiting an INTENTIONAL same-grain
    rebuild that adds measures (``backfill_include_all_measures`` creates a
    replacement at the same grain with a wider measure set before retiring the
    old one) — that rebuild's requested measures are NOT a subset of the stale
    aggregate's columns, so it correctly proceeds.

    ``require_exact_measures`` (Bug-9209) tightens "covers" to "IS". It is set
    by ``create_aggregate`` when the build was triggered by a shape the router
    RECORDED refusing at this grain (``MissCandidate.coverage_refuted``). For
    such a shape a superset artifact is not evidence that the shape is served —
    it is the artifact that did not serve it, and its extra columns are the
    reason: they drag relations into the CTAS that the query's own plan does not
    join, so the Bug-8664 population proof refuses it. Deduping the narrow
    rebuild onto that artifact is the second half of the Bug-9209 deadlock (the
    first is the analyzer's coverage gate). The tightening is deliberately
    conditional: for every ordinary create a superset artifact DOES serve, and
    requiring equality there would build a second same-grain aggregate per
    measure subset a caller happens to ask for.

    Bug-9033 (fourth site): turning an ``AggregateColumn.measure_id`` into a
    semantic NAME is a DEFINITION read, so it resolves through the DEPLOYED
    snapshot. Resolving it against LIVE ``Measure.name`` meant a never-deployed
    RENAME made this comparison miss — the requested (deployed) names did not
    match the live-resolved coverage of an aggregate that already covers them,
    and the create proceeded to build a duplicate at the same grain, burning a
    cap slot and a CTAS. An undeployed model has no snapshot and keeps the live
    join; a column whose measure id is absent from the deployed snapshot
    materialises something the contract does not expose and contributes no
    coverage.
    """
    grain_set = set(grain or [])
    result = await db.execute(
        select(AggregateDefinition).where(
            AggregateDefinition.model_id == model_id,
            AggregateDefinition.status == "fresh",
        )
    )
    # Bug-10900: an aggregate on another target, or one that lacks the
    # statistics the request needs, is not an equivalent definition.
    same_grain = [
        agg for agg in result.scalars().all()
        if (exclude_id is None or agg.id != exclude_id)
        and (str(agg.fact_group_id) if getattr(agg, "fact_group_id", None) is not None else None) == (str(fact_group_id) if fact_group_id is not None else None)
        and set(agg.grain or []) == grain_set
        and (target_id is None or str(getattr(agg, "target_id", target_id)) == str(target_id))
        and (not include_stats or getattr(agg, "include_stats", False) is True)
        and (not include_quantiles or getattr(agg, "include_quantiles", False) is True)
    ]
    if not same_grain:
        return None

    # __row_count is synthetic (always present); ignore it for coverage.
    requested = {n for n in (measure_names or []) if n != "__row_count"}
    model = await db.get(Model, model_id)
    deployed_rows = (
        await deployed_measure_rows(model, db) if model is not None else None
    )
    deployed_names = measure_index(deployed_rows)
    # Bug-10900: a time variant is never stored in an aggregate (Bug-11016), so
    # no equivalent aggregate covers it. Compare only what a build stores, or a
    # request that names a variant never matches and every deploy or demand
    # request builds another copy. A request made only of variants is left as
    # is; the build refuses it.
    variants = {
        str(row["name"]) for row in deployed_rows or []
        if is_variant(row) and str(row["name"]) in requested
    }
    if variants and variants != requested:
        requested -= variants
    for agg in same_grain:
        if required_statistics is not None:
            stored, _unresolved = await stored_statistics(
                db, agg.id, deployed_names, model_id,
            )
            if not statistics_cover(stored, required_statistics, same_grain=True):
                continue
        if not requested and not require_exact_measures:
            # No specific measures requested — any same-grain active aggregate
            # is an equivalent duplicate.
            return agg
        if deployed_names is None:
            cols = await db.execute(
                select(Measure.name)
                .select_from(AggregateColumn)
                .join(Measure, Measure.id == AggregateColumn.measure_id)
                .where(AggregateColumn.aggregate_definition_id == agg.id)
            )
            covered = set(cols.scalars().all())
        else:
            col_ids = await db.execute(
                select(AggregateColumn.measure_id).where(
                    AggregateColumn.aggregate_definition_id == agg.id,
                    AggregateColumn.measure_id.isnot(None),
                )
            )
            covered = {
                name
                for mid in col_ids.scalars().all()
                if (name := deployed_names.get(str(mid))) is not None
            }
        if require_exact_measures:
            if covered == requested:
                return agg
        elif requested.issubset(covered):
            return agg
    return None


async def find_aggregate_satisfying(
    db: AsyncSession, definition: AggregateDefinition, *, require_exact_measures: bool,
) -> AggregateDefinition | None:
    """A fresh aggregate that already stores everything ``definition`` would.

    The requested measures and statistics are the definition's own columns,
    so an aggregate is equivalent only when it holds every one of them on the
    same model, fact group, target and grain. The definition itself never
    counts, whatever its status.
    """
    model = await db.get(Model, definition.model_id)
    names = measure_index(
        await deployed_measure_rows(model, db) if model is not None else None
    )
    statistics, unresolved = await stored_statistics(
        db, definition.id, names, definition.model_id,
    )
    if unresolved:
        # A column the deployed contract cannot name (an unreadable snapshot
        # or a measure no longer deployed) cannot be proved to be stored
        # elsewhere, so nothing is taken as equivalent.
        return None
    found = await find_equivalent_fresh_aggregate(
        model_id=definition.model_id,
        grain=list(definition.grain or []),
        fact_group_id=getattr(definition, "fact_group_id", None),
        measure_names=sorted({name for name, _stat in statistics}),
        db=db,
        required_statistics=statistics,
        target_id=definition.target_id,
        include_stats=bool(getattr(definition, "include_stats", False)),
        include_quantiles=bool(getattr(definition, "include_quantiles", False)),
        exclude_id=definition.id,
        require_exact_measures=require_exact_measures,
    )
    return found


async def claim_same_grain_create(
    db: AsyncSession, *, model_id: object, grain: list[str], target_id: object,
) -> bool:
    """Take the create key of (model, target, grain) for this transaction.

    ``False`` means a create of the same aggregate holds it now; its result
    is not committed yet, so the caller cannot decide and must refuse.
    """
    key = lock_id(same_grain_lock_name(model_id, grain, target_id))
    return bool(await db.scalar(
        text("SELECT pg_try_advisory_xact_lock(:key)").bindparams(key=key)
    ))


async def stored_statistics(
    db: AsyncSession,
    aggregate_id: object,
    names: dict[str, str] | None,
    model_id: object,
) -> tuple[set[tuple[str, str]], bool]:
    """``(measure name, statistic)`` pairs an aggregate's columns store, and
    whether any measure column could not be named.

    ``names`` is the deployed index; ``None`` (an undeployed model) names
    columns by the live measures.
    """
    columns = (await db.execute(
        select(AggregateColumn.measure_id, AggregateColumn.stat_type, AggregateColumn.physical_col_name)
        .where(AggregateColumn.aggregate_definition_id == aggregate_id)
    )).all()
    if names is None:
        names = {str(mid): name for mid, name in (await db.execute(
            select(Measure.id, Measure.name).where(Measure.model_id == model_id)
        )).all()}
    stored = {(names[str(mid)], st.lower()) for mid, st, _physical in columns
              if mid is not None and str(mid) in names and st}
    if any(physical == ROW_COUNT_COLUMN for _mid, _st, physical in columns):
        stored.add(("__row_count", "count"))
    unresolved = any(mid is not None and str(mid) not in names for mid, _st, _p in columns)
    return stored, unresolved
