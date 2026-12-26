"""Aggregate refresh/create population-plan parity (P3-C6.3-S2).

Create narrows include-all measures to the miss's join plan
(``optimizer...creator._narrow_effective_measures_to_query_population``).
Refresh rebuilds the *stored* grain + measure set. If the deployed join graph
(or ``population_participation``) later changes, a rebuild can silently widen
(or unprove) the CTAS population while keeping the same measure columns.

This module is the shared PRODUCER-side plan fingerprint:

* ``compute_aggregate_population_plan`` — grain + measures → plan bound + digest
* ``refuse_refresh_for_population_plan`` — fail-closed decision for refresh
* stamp helpers for create/refresh success paths

Fingerprint is live build metadata (like ``built_for_source_binding``): snapshot-
excluded and cleared on import/rehydrate. NULL on legacy rows means "not yet
stamped"; the next successful build records it. A *mismatch* against a stamped
value refuses refresh rather than widening.
"""
from __future__ import annotations

import types
import hashlib
import re
import logging
from dataclasses import dataclass
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import Dimension, Join, Measure, ModelColumn
from shared.semantic.aggregate_plan_bound import aggregate_plan_upper_bound
from shared.semantic.calculated_columns import is_calculated
from shared.semantic.graph_order import (
    canonical_table_order,
    pick_anchor_table,
    select_model_tables,
)
from shared.semantic.join_population_serving import population_defining_table_ids

logger = logging.getLogger(__name__)

#: Mirror pocket's ineligible reason so operators see the same class of refusal.
AGGREGATE_POPULATION_MISMATCH_REASON = "Ineligible: aggregate population mismatch"

__all__ = [
    "AGGREGATE_POPULATION_MISMATCH_REASON",
    "AggregatePopulationPlan",
    "compute_aggregate_population_plan",
    "measure_relation_ids",
    "resolve_grain_relation_ids",
    "refuse_refresh_for_population_plan",
    "population_refusal_run_message",
    "population_refusal_recorded_for",
    "population_refusal_reason",
    "is_population_refusal",
    "population_refusal_clause",
    "apply_population_fingerprint",
    "clear_population_fingerprint",
]


@dataclass(frozen=True)
class AggregatePopulationPlan:
    """One grain+measure population plan on the live join graph."""

    ok: bool
    reason: str | None
    plan_table_ids: frozenset[str]
    population_defining_table_ids: frozenset[str]
    needed_table_ids: frozenset[str]
    fingerprint: str | None

    @property
    def refusal_message(self) -> str:
        if self.ok:
            return ""
        detail = self.reason or "unproven"
        return f"{AGGREGATE_POPULATION_MISMATCH_REASON} ({detail})"


def _fingerprint(
    *,
    grain_names: Iterable[str],
    measure_names: Iterable[str],
    plan_table_ids: Iterable[str],
    population_defining_table_ids: Iterable[str],
) -> str:
    payload = "|".join(
        [
            "v1",
            "g=" + ",".join(sorted(str(n) for n in grain_names if n)),
            # Canonical semantic measure SET (not per-statistic columns). Full
            # refresh passes unique measure names; incremental may pass one name
            # per AggregateColumn — both must hash identically for unchanged
            # population (Phase 3 review H1).
            "m="
            + ",".join(
                sorted(
                    {
                        str(n)
                        for n in measure_names
                        if n and n != "__row_count"
                    }
                )
            ),
            "p=" + ",".join(sorted(str(t) for t in plan_table_ids if t)),
            "d=" + ",".join(sorted(str(t) for t in population_defining_table_ids if t)),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def measure_relation_ids(
    measure: Any,
    *,
    measure_by_name: dict[str, Any],
    table_by_col_id: dict[str, str],
) -> tuple[set[str], str | None]:
    """The relations ``measure`` contributes to an aggregate's CTAS FROM clause.

    Returns ``(table_ids, unresolved_reason)``; a non-None reason means the
    relations could not be fully determined and ``table_ids`` must not be
    trusted. This is the PRODUCER's copy of the consumer's rule
    (query-router ``aggregate_population.aggregate_needed_table_ids``); the two
    services cannot share a module, so they are kept aligned by the Bug-9410 /
    Bug-8664 contract tests. The optimizer's include-all narrowing calls this
    function rather than keeping its own copy.

    * a declared ``source_column_id`` contributes its owning relation (plain and
      variant measures alike);
    * a CALCULATED measure additionally contributes the relations of the
      measures its expression references, one hop only;
    * an unresolvable binding, an empty or unparsable expression, an unknown
      reference and a nested calculation are each unresolvable.
    """
    tables: set[str] = set()
    col_id = getattr(measure, "source_column_id", None)
    if col_id is not None:
        table = table_by_col_id.get(str(col_id))
        if table is None:
            return set(), "unresolved_source_column"
        tables.add(table)
    if not is_calculated(measure):
        return tables, None

    from shared.semantic.calculated_expression import (
        ExpressionValidationError,
        parse_expression,
    )

    expression = str(getattr(measure, "expression", "") or "")
    if not expression:
        return set(), "empty_calculated_expression"
    try:
        parsed = parse_expression(expression)
    except ExpressionValidationError:
        return set(), "unparsable_calculated_expression"
    except Exception:  # pragma: no cover - defensive
        return set(), "unparsable_calculated_expression"
    for ref in parsed.references:
        ref_measure = measure_by_name.get(str(getattr(ref, "name", "") or ""))
        if ref_measure is None:
            return set(), "unknown_calculated_reference"
        if is_calculated(ref_measure):
            return set(), "nested_calculated_reference"
        ref_col_id = getattr(ref_measure, "source_column_id", None)
        if ref_col_id is None:
            continue
        ref_table = table_by_col_id.get(str(ref_col_id))
        if ref_table is None:
            return set(), "unresolved_calculated_reference_column"
        tables.add(ref_table)
    return tables, None


def _empty_fail(reason: str) -> AggregatePopulationPlan:
    return AggregatePopulationPlan(
        ok=False,
        reason=reason,
        plan_table_ids=frozenset(),
        population_defining_table_ids=frozenset(),
        needed_table_ids=frozenset(),
        fingerprint=None,
    )


async def resolve_grain_relation_ids(
    db: AsyncSession,
    *,
    model_id: object,
    grain_names: Iterable[str],
    table_by_col_id: dict[str, str],
    model_table_ids: Iterable[str],
) -> tuple[set[str], str | None]:
    """The relation each grain attribute is read from, for the CTAS plan.

    Returns ``(table_ids, None)``, or ``(set(), "unresolved_grain:<name>")``
    when any grain name cannot be placed (fail closed).

    The rule is the consumer's (query-router ``aggregate_population.
    _index_from_rows``) and the layout resolver's (``grain_resolver.
    resolve_aggregate_layout``): a grain attribute is a ``Dimension`` or a
    hierarchy level; its relation is the owning table of ``source_column_id``,
    or the declared ``table_id`` of its ``user_defined_attribute_id``. A
    user-defined attribute is an ordinary attribute of the table it is defined
    on, materialised from its stored expression; it is never expanded into the
    columns that expression reads (Bug-9858).

    Shared by refresh/create stamping and the optimizer's include-all narrowing
    so the producer has one grain rule.
    """
    grain = [str(n) for n in grain_names if n]
    dims_result = await db.execute(
        select(
            Dimension.name,
            Dimension.source_column_id,
            Dimension.user_defined_attribute_id,
        ).where(Dimension.model_id == model_id)
    )
    dims: list[Any] = [
        types.SimpleNamespace(
            name=str(name),
            source_column_id=col_id,
            user_defined_attribute_id=uda_id,
            id=None,
        )
        for name, col_id, uda_id in dims_result.all()
        if name
    ]
    # Same hierarchy vocabulary as materialization
    # (``resolve_aggregate_layout_with_hierarchy_levels``). Only load when a
    # grain is absent from flat Dimension rows — do not require duplicate
    # Dimension records for hierarchy levels (Phase 3 review H2).
    flat_names = {d.name for d in dims}
    if any(g not in flat_names for g in grain):
        from shared.semantic.hierarchy_resolver import (
            load_dimensions_with_hierarchy_levels,
        )

        dims = await load_dimensions_with_hierarchy_levels(model_id, db, dims)
    dim_by_name = {
        str(getattr(d, "name", "") or ""): d for d in dims if getattr(d, "name", None)
    }

    uda_ids = {
        str(d.user_defined_attribute_id)
        for g in grain
        if (d := dim_by_name.get(g)) is not None
        and getattr(d, "source_column_id", None) is None
        and getattr(d, "user_defined_attribute_id", None) is not None
    }
    table_by_uda_id: dict[str, str] = {}
    if uda_ids:
        from shared.db.models import UserDefinedAttribute

        known_tables = {str(t) for t in model_table_ids}
        uda_result = await db.execute(
            select(UserDefinedAttribute.id, UserDefinedAttribute.table_id).where(
                UserDefinedAttribute.model_id == model_id
            )
        )
        table_by_uda_id = {
            str(uid): str(tid)
            for uid, tid in uda_result.all()
            if tid is not None and str(tid) in known_tables
        }

    needed: set[str] = set()
    for gname in grain:
        dim = dim_by_name.get(gname)
        table: str | None = None
        if dim is not None:
            col_id = getattr(dim, "source_column_id", None)
            uda_id = getattr(dim, "user_defined_attribute_id", None)
            if col_id is not None:
                table = table_by_col_id.get(str(col_id))
            elif uda_id is not None:
                table = table_by_uda_id.get(str(uda_id))
        if table is None:
            return set(), f"unresolved_grain:{gname}"
        needed.add(table)
    return needed, None


async def aggregate_fact_group_tables(db, *, model_id, tables, fact_group_id):
    """Scope build population metadata to the explicitly selected model group."""
    if fact_group_id is None:
        return tables
    from uuid import UUID
    from shared.db.models import FactGroup, FactGroupTableBinding

    members = set((await db.execute(
        select(FactGroupTableBinding.model_table_id).join(
            FactGroup, FactGroup.id == FactGroupTableBinding.fact_group_id,
        ).where(FactGroup.model_id == model_id, FactGroup.id == UUID(str(fact_group_id)))
    )).scalars().all())
    if not members:
        raise ValueError("Selected fact group is absent or has no tables in this model")
    return [table for table in tables if table.id in members]


async def compute_aggregate_population_plan(
    db: AsyncSession,
    *,
    model_id: object,
    grain_names: Iterable[str],
    measure_names: Iterable[str],
    fact_group_id: str | None = None,
) -> AggregatePopulationPlan:
    """Compute the CTAS population plan fingerprint for grain + measures.

    Fail-closed: any unresolvable grain/measure binding, malformed population
    edge, or unprovable plan bound returns ``ok=False`` (never a partial plan
    that refresh could rebuild from).
    """
    grain = [str(n) for n in grain_names if n]
    # Unique semantic measures; preserve sorted order for stable needed-set walks.
    measures = sorted(
        {str(n) for n in measure_names if n and n != "__row_count"}
    )

    tables_result = await db.execute(select_model_tables(model_id))
    all_tables = await aggregate_fact_group_tables(
        db, model_id=model_id, tables=canonical_table_order(tables_result.scalars().all()),
        fact_group_id=fact_group_id,
    )
    if not all_tables:
        return _empty_fail("no_tables")
    table_ids = [str(t.id) for t in all_tables]
    anchor = pick_anchor_table(all_tables)
    anchor_id = str(anchor.id) if anchor is not None else None

    edges_result = await db.execute(
        select(
            Join.left_table_id,
            Join.right_table_id,
            Join.population_participation,
        ).where(Join.model_id == model_id)
    )
    edge_rows = edges_result.all()
    edges: list[tuple[str, str]] = []
    population_rows: list[dict] = []
    for row in edge_rows:
        left = getattr(row, "left_table_id", None)
        right = getattr(row, "right_table_id", None)
        participation = getattr(row, "population_participation", None)
        if left is None and isinstance(row, (tuple, list)):
            left, right = row[0], row[1]
            participation = row[2] if len(row) > 2 else None
        if fact_group_id is not None and (str(left) not in table_ids or str(right) not in table_ids):
            continue
        edges.append((str(left), str(right)))
        population_rows.append(
            {
                "left_table_id": left,
                "right_table_id": right,
                "population_participation": participation,
            }
        )
    population_tables = population_defining_table_ids(population_rows)
    if population_tables is None:
        return _empty_fail("malformed_population_edge")

    cols_result = await db.execute(
        select(ModelColumn.id, ModelColumn.model_table_id).where(
            ModelColumn.model_table_id.in_([t.id for t in all_tables])
        )
    )
    table_by_col_id = {str(cid): str(tid) for cid, tid in cols_result.all()}

    needed, grain_unresolved = await resolve_grain_relation_ids(
        db,
        model_id=model_id,
        grain_names=grain,
        table_by_col_id=table_by_col_id,
        model_table_ids=table_ids,
    )
    if grain_unresolved is not None:
        return _empty_fail(grain_unresolved)

    meas_result = await db.execute(select(Measure).where(Measure.model_id == model_id))
    measure_by_name: dict[str, Any] = {
        str(m.name): m for m in meas_result.scalars().all()
    }
    for mname in measures:
        m = measure_by_name.get(mname)
        if m is None:
            return _empty_fail(f"unknown_measure:{mname}")
        tables, unresolved = measure_relation_ids(
            m, measure_by_name=measure_by_name, table_by_col_id=table_by_col_id,
        )
        if unresolved is not None:
            return _empty_fail(f"unresolvable_measure:{mname}:{unresolved}")
        needed |= tables

    plan_bound = aggregate_plan_upper_bound(
        table_ids=table_ids,
        edges=edges,
        anchor_table_id=anchor_id,
        needed_table_ids=needed,
        population_defining_table_ids=population_tables,
    )
    if plan_bound is None:
        return _empty_fail("query_plan_unprovable")

    fp = _fingerprint(
        grain_names=grain,
        measure_names=measures,
        plan_table_ids=plan_bound,
        population_defining_table_ids=population_tables,
    )
    return AggregatePopulationPlan(
        ok=True,
        reason=None,
        plan_table_ids=frozenset(plan_bound),
        population_defining_table_ids=frozenset(population_tables),
        needed_table_ids=frozenset(needed),
        fingerprint=fp,
    )


def refuse_refresh_for_population_plan(
    *,
    plan: AggregatePopulationPlan,
    stamped_fingerprint: str | None,
) -> str | None:
    """Return a refusal message, or None when refresh may proceed.

    * Unproven plan → refuse.
    * Stamped fingerprint present and differs → refuse (graph/participation
      widened or shrank relative to the build that earned the stamp).
    * NULL stamp (legacy / rehydrated) → allow; caller stamps on success.
    """
    if not plan.ok or not plan.fingerprint:
        return plan.refusal_message or AGGREGATE_POPULATION_MISMATCH_REASON
    if stamped_fingerprint and stamped_fingerprint != plan.fingerprint:
        return (
            f"{AGGREGATE_POPULATION_MISMATCH_REASON} "
            f"(fingerprint_mismatch: stored plan no longer matches live join graph)"
        )
    return None


def _deployed_marker(version_id: Any, epoch: Any) -> str:
    return f"[deployed version {version_id} epoch {epoch}]"


# The trailing " " + _deployed_marker(...) that population_refusal_run_message appends.
_DEPLOYED_MARKER_SUFFIX = re.compile(r" \[deployed version [^\s\]]+ epoch [^\s\]]+\]\Z")


def population_refusal_run_message(
    refusal: str, *, deployed_version_id: Any, deploy_epoch: Any
) -> str:
    """Failed-run message for a population refusal, stamped with the deployed
    pointer it was decided under (Bug-10493).

    The fingerprint is computed on the join graph the deployed-definition drift
    guard has just proven equal to the deployed snapshot, so the same deployed
    pointer always yields the same refusal. The stamp lets the sweep record the
    refusal once per deployed version instead of failing again every sweep.
    """
    marker = _deployed_marker(deployed_version_id, deploy_epoch)
    return f"{refusal[:1000 - len(marker) - 1]} {marker}"


def is_population_refusal(reason: str | None) -> bool:
    return bool(reason and reason.startswith(AGGREGATE_POPULATION_MISMATCH_REASON))


def population_refusal_clause(reason_column):
    """SQL equivalent of is_population_refusal for stored reasons and run messages."""
    return reason_column.startswith(AGGREGATE_POPULATION_MISMATCH_REASON, autoescape=True)


def population_refusal_reason(message: str) -> str:
    """Keep the deployment stamp in history, out of the displayed withdrawal
    reason, whichever deployment the refusal was recorded under."""
    return _DEPLOYED_MARKER_SUFFIX.sub("", message)


def population_refusal_recorded_for(
    error_message: str | None, *, deployed_version_id: Any, deploy_epoch: Any
) -> bool:
    """True when ``error_message`` is a population refusal recorded under this
    deployed pointer; a new deploy or a revert moves the pointer and retries."""
    return (
        deployed_version_id is not None
        and error_message is not None
        and is_population_refusal(error_message)
        and error_message.endswith(_deployed_marker(deployed_version_id, deploy_epoch))
    )


def apply_population_fingerprint(agg_def: Any, plan: AggregatePopulationPlan) -> None:
    """Stamp the live plan fingerprint onto the aggregate definition."""
    if plan.ok and plan.fingerprint:
        agg_def.built_for_population_fingerprint = plan.fingerprint


def clear_population_fingerprint(agg_def: Any) -> None:
    """Clear live population stamp (import / rehydrate / retire paths)."""
    if hasattr(agg_def, "built_for_population_fingerprint"):
        agg_def.built_for_population_fingerprint = None
