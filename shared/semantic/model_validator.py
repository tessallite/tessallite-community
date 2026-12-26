"""Structural validation for dimensions, measures, and aggregates.

When a join, table, or column referenced by a semantic object is
deleted, that object becomes structurally invalid: the rewriter can
no longer qualify its source column, and queries (or aggregate CTAS
generation) against it will fail at the database with a cryptic
error. Rather than waiting for that runtime failure, this module
marks affected rows with a boolean ``is_invalid`` flag + a
human-readable ``invalid_reason`` so the gateway, scheduler, and
Model Health tab can behave correctly and surface the problem to
the modeler.

Three object types are validated:

- **Dimension**: invalid when its source column was deleted, its
  source table is no longer reachable from the fact anchor, or its
  UDA reference is dangling.
- **Measure**: same rules.
- **AggregateDefinition**: does not fit the model when any grain
  dimension's source table is unreachable, any referenced measure is
  gone, or the model has no tables at all. Such an aggregate is
  disabled with the reason; it never makes the model invalid.

All three run against a single pre-loaded ``_ModelStructure`` so a
full revalidation pass over a model issues only a handful of
queries regardless of how many objects need checking.

Recovery is automatic: dimensions, measures and aggregates revalidate
on every structural edit (delete/patch of joins, tables, columns, dims,
measures), and a disabled aggregate returns to service when it fits the
model again. On a change of model version the aggregates that still do
not fit are retired (``retire_invalid_aggregates``).
"""
from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Iterable, Iterator, Mapping, Optional
from uuid import UUID

logger = logging.getLogger(__name__)

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.aggregate_quantiles import is_quantile_agg_token
from shared.aggregate_stats import is_stat_type, stat_type_for_sqlglot_key
from shared.aggregate_type_mapping import source_numeric_kind
from shared.db.models import (
    AggregateColumn,
    AggregateDefinition,
    Dimension,
    FactGroup,
    FactGroupTableBinding,
    Measure,
    Model,
    ModelColumn,
    UserDefinedAttribute,
    UserDefinedAttributeColumnRef,
)
from shared.materialization.status import AWAITING_REVIEW, DISABLED, FRESH, INVALID, PENDING, RETIRED
from shared.schema_drift.comparison import measure_type_drift_reason
from shared.schemas.domains.dimensions_measures import (
    LEGACY_DEFAULT_AGG_SYNONYMS,
    _validate_variant_fields,
    derived_semi_additive_error,
    measure_source_conflict,
    measure_backing_required_error,
)
from shared.schemas.measure_kinds import (
    is_calculated,
    is_completed_calculation,
    is_composite,
    is_time_variant,
)
from shared.semantic.aggregate_refresh_population import is_population_refusal
from shared.semantic.conformed_binding import (
    ConformedBindingError,
    resolve_conformed_binding,
    snapshot_binding_shape,
)
from shared.semantic.graph_order import (
    canonical_join_order,
    canonical_table_order,
    fact_group_health_violation,
    is_fact_table,
    order_model_columns,
    pick_anchor_table,
    select_model_joins,
    select_model_tables,
)
from shared.semantic.variant_date import (
    calculation_over_variant_message, cross_fact_default_date_reason, date_joins,
    default_date_reference, variant_base_error,
)
from shared.schemas.measure_formats import variant_aggregation_reason
from shared.semantic.variant_eligibility import load_variant_hierarchies, variant_eligibility_reason


@dataclass
class _ModelStructure:
    dim_by_name: dict
    tables: dict
    columns: dict
    joins: list
    measure_ids: set
    measures_by_name: dict
    anchor_id: Optional[UUID]
    reachable_from_anchor: frozenset
    fact_group_reachable_tables: dict[UUID, frozenset[UUID]] = field(
        default_factory=dict
    )
    fact_groups: list = field(default_factory=list)
    has_complete_fact_groups: bool = False
    measures_by_id: dict = field(default_factory=dict)
    # Bug-10623: user-defined attributes by id, so a field built on a missing
    # or invalid attribute is reported invalid.
    attributes: dict = field(default_factory=dict)
    # Hierarchy levels an aggregate grain can name, by grain name; read on
    # first use by :func:`_grain_levels`.
    levels_by_name: Optional[dict] = None


async def _load_model_structure(
    model_id: UUID, db: AsyncSession
) -> _ModelStructure:
    """Load every structural row the validator needs in one pass.

    Called once per revalidation call so that a model with 50 aggregates
    doesn't trigger 300 small queries.
    """
    dims_result = await db.execute(
        select(Dimension).where(Dimension.model_id == model_id)
    )
    dim_by_name = {d.name: d for d in dims_result.scalars().all()}

    # Bug-8605 (round-1 review, finding 2): this validator is the SEVENTH site
    # of the positional-anchor pattern and the only one whose verdict is
    # PERSISTED. On a zero-fact model with a disconnected join graph, the
    # anchor decides which component ``reachable_from_anchor`` covers, and
    # every dimension/measure outside it is written ``is_invalid=true`` and
    # its aggregates refused. Over an unordered read that verdict flipped with
    # nothing but the storage engine's row order.
    tables_result = await db.execute(select_model_tables(model_id))
    ordered_tables = canonical_table_order(tables_result.scalars().all())
    tables = {t.id: t for t in ordered_tables}

    if tables:
        cols_result = await db.execute(
            order_model_columns(
                select(ModelColumn).where(
                    ModelColumn.model_table_id.in_(list(tables.keys()))
                )
            )
        )
        columns = {c.id: c for c in cols_result.scalars().all()}
    else:
        columns = {}

    joins_result = await db.execute(select_model_joins(model_id))
    joins = canonical_join_order(joins_result.scalars().all())

    measures_result = await db.execute(
        select(Measure).where(Measure.model_id == model_id)
    )
    measures_list = list(measures_result.scalars().all())

    groups: list = []
    table_bindings: list = []
    if any(is_fact_table(t) and getattr(t, "alias_of_table_id", None) is None for t in ordered_tables):
        groups_result = await db.execute(
            select(FactGroup).where(FactGroup.model_id == model_id)
        )
        groups = list(groups_result.scalars().all())
        group_ids = {group.id for group in groups}
        if group_ids:
            table_bindings_result = await db.execute(
                select(FactGroupTableBinding).where(
                    FactGroupTableBinding.fact_group_id.in_(group_ids)
                )
            )
            table_bindings = list(table_bindings_result.scalars().all())
    attributes: dict = {}
    # A model without tables is invalid before any attribute is consulted.
    if tables and any(
        getattr(field, "user_defined_attribute_id", None) is not None
        for field in list(dim_by_name.values()) + measures_list
    ):
        attributes_result = await db.execute(
            select(UserDefinedAttribute).where(UserDefinedAttribute.model_id == model_id)
        )
        attributes = {a.id: a for a in attributes_result.scalars().all()}

    return _assemble_structure(
        list(dim_by_name.values()), ordered_tables, columns, joins, measures_list,
        groups, table_bindings, attributes,
    )


def _assemble_structure(
    dimensions: list, ordered_tables: list, columns: dict, joins: list, measures_list: list,
    groups: list, table_bindings: list, attributes: dict,
) -> _ModelStructure:
    """The validator's structure from one model version's rows: the editable model's
    (``_load_model_structure``) or the deployed snapshot's (``deployed_model_structure``)."""
    dim_by_name = {d.name: d for d in dimensions}
    tables = {t.id: t for t in ordered_tables}
    measure_ids = {m.id for m in measures_list}
    measures_by_name = {m.name: m for m in measures_list}

    fact_group_reachable_tables: dict[UUID, frozenset[UUID]] = {}
    fact_groups: list = []
    has_complete_fact_groups = False
    fact_ids = {
        table.id
        for table in ordered_tables
        if is_fact_table(table) and getattr(table, "alias_of_table_id", None) is None
    }
    if fact_ids:
        group_ids = {group.id for group in groups}

        bound_tables_by_group: dict[UUID, set[UUID]] = {
            group_id: set() for group_id in group_ids
        }
        for binding in table_bindings:
            if binding.fact_group_id in bound_tables_by_group:
                bound_tables_by_group[binding.fact_group_id].add(
                    binding.model_table_id
                )
        owner_counts: dict[UUID, int] = {fact_id: 0 for fact_id in fact_ids}
        for group in groups:
            allowed = bound_tables_by_group[group.id]
            seeds = {
                table_id
                for table_id in allowed
                if table_id in fact_ids
            }
            reachable = set(seeds)
            changed = True
            while changed:
                changed = False
                for join in joins:
                    if (
                        join.left_table_id in allowed
                        and join.right_table_id in allowed
                        and join.left_table_id in reachable
                        and join.right_table_id not in reachable
                    ):
                        reachable.add(join.right_table_id)
                        changed = True
                    elif (
                        join.left_table_id in allowed
                        and join.right_table_id in reachable
                        and join.left_table_id not in reachable
                    ):
                        reachable.add(join.left_table_id)
                        changed = True
            fact_group_reachable_tables[group.id] = frozenset(reachable)
            for fact_id in seeds:
                owner_counts[fact_id] += 1
        has_complete_fact_groups = bool(groups) and all(
            count == 1 for count in owner_counts.values()
        )
        fact_groups = [
            {
                "id": group.id,
                "model_id": group.model_id,
                "table_bindings": [
                    {
                        "fact_group_id": group.id,
                        "model_table_id": table_id,
                    }
                    for table_id in sorted(
                        bound_tables_by_group[group.id], key=str
                    )
                ],
            }
            for group in groups
        ]

    anchor_id: Optional[UUID] = None
    reachable: set[UUID] = set()
    if tables:
        anchor = pick_anchor_table(ordered_tables)
        anchor_id = anchor.id
        reachable = {anchor.id}
        changed = True
        while changed:
            changed = False
            for j in joins:
                if j.left_table_id in reachable and j.right_table_id not in reachable:
                    reachable.add(j.right_table_id)
                    changed = True
                elif j.right_table_id in reachable and j.left_table_id not in reachable:
                    reachable.add(j.left_table_id)
                    changed = True
        if fact_group_reachable_tables:
            reachable = set().union(*fact_group_reachable_tables.values())

    return _ModelStructure(
        dim_by_name=dim_by_name,
        tables=tables,
        columns=columns,
        joins=joins,
        measure_ids=measure_ids,
        measures_by_id={m.id: m for m in measures_list},
        measures_by_name=measures_by_name,
        anchor_id=anchor_id,
        reachable_from_anchor=frozenset(reachable),
        fact_group_reachable_tables=fact_group_reachable_tables,
        fact_groups=fact_groups,
        has_complete_fact_groups=has_complete_fact_groups,
        attributes=attributes,
    )


def _uuid_fields(row: dict) -> dict:
    """A snapshot row with its id and foreign-key strings as UUIDs, nested rows included, so
    the deployed structure indexes like the editable model's ORM rows."""
    out = {}
    for key, value in row.items():
        if (key == "id" or key.endswith("_id")) and isinstance(value, str):
            try:
                value = UUID(value)
            except ValueError:
                pass
        elif isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
            value = [_uuid_fields(item) for item in value]
        out[key] = value
    return out


def _snapshot_rows(rows: Any) -> list[SimpleNamespace]:
    return [SimpleNamespace(**_uuid_fields(row)) for row in rows or []
            if isinstance(row, dict) and row.get("id") is not None]


async def _overlay_attribute_source_facts(
    model_id: UUID, db: AsyncSession, attributes: dict, columns: dict, tables: dict,
) -> None:
    """Bring the current source verdict into the deployed attributes, never a draft definition.

    The editable attribute's validity was proved against the current source for the editable
    definition. It stands for the deployed attribute only when both versions expand to the
    same physical expression (siblings included, ``expand_uda_expression``) and declare the same
    output type. Otherwise the deployed attribute keeps its own published verdict, and becomes
    invalid when a physical column of its deployed expansion has been removed from the source.
    """
    from shared.semantic.uda_expansion import UdaReferenceError, expand_uda_expression

    live_attributes = list((await db.scalars(
        select(UserDefinedAttribute).where(UserDefinedAttribute.model_id == model_id)
    )).all())
    live_by_id = {attribute.id: attribute for attribute in live_attributes}
    table_ids = {attribute.table_id for attribute in live_attributes}
    live_columns = list((await db.scalars(
        order_model_columns(
            select(ModelColumn).where(ModelColumn.model_table_id.in_(list(table_ids)))
        )
    )).all()) if table_ids else []
    deployed_list = list(attributes.values())
    deployed_columns = list(columns.values())

    for deployed in deployed_list:
        table_id = getattr(deployed, "table_id", None)
        owner_table = tables.get(table_id)
        dependencies: set[tuple[str, str]] = set()
        try:
            deployed_sql = expand_uda_expression(
                deployed, deployed_list, deployed_columns, owner_table=owner_table,
                dependencies=dependencies,
            )
        except UdaReferenceError:
            continue  # the published verdict stands
        removed = sorted(
            columns[UUID(key)].column_name for kind, key in dependencies
            if kind == "physical_column" and UUID(key) in columns
            and _column_was_removed(columns[UUID(key)], columns)
        )
        if removed:
            deployed.validated = False
            deployed.validation_error = f"Source column '{removed[0]}' no longer exists."
            continue
        live = live_by_id.get(deployed.id)
        if (live is not None and live.table_id == table_id
                and live.output_data_type == getattr(deployed, "output_data_type", None)):
            try:
                same = expand_uda_expression(
                    live, live_attributes, live_columns, owner_table=owner_table,
                ) == deployed_sql
            except UdaReferenceError:
                same = False
            if same:
                deployed.validated = live.validated
                deployed.validation_error = live.validation_error


async def deployed_model_structure(model_id: UUID, db: AsyncSession) -> Optional[_ModelStructure]:
    """The validator's structure of the active deployment, or None for an undeployed model.

    Definitions come only from the deployed snapshot, so an unpublished edit cannot decide
    the fate of an artifact that serves the deployment (Bug-17373).  Only live facts about
    the source are taken from the current rows: a column's ``drift_removed`` and current
    ``data_type`` (the deployed type becomes its previous type), and an attribute's source
    verdict as :func:`_overlay_attribute_source_facts` allows.  Raises ValueError for a
    deployed model whose snapshot is missing or malformed.
    """
    from shared.schema_drift.deployed_dependencies import load_published_snapshot

    model = await db.get(Model, model_id)
    published = await load_published_snapshot(db, model) if model else None
    if published is None:
        return None
    return await snapshot_model_structure(model_id, published.definition, db)


async def published_measure_drift_reasons(
    model_id: UUID, db: AsyncSession, definition: dict,
) -> dict[str, str]:
    """Use the same pinned published definition for export and drift validation."""
    structure = await snapshot_model_structure(model_id, definition, db)
    return {
        str(measure.id): reason
        for measure in structure.measures_by_id.values()
        if (reason := _field_drift_reason(measure, structure))
    }


async def snapshot_model_structure(model_id: UUID, snapshot: dict, db: AsyncSession) -> _ModelStructure:
    """The validator's structure of one saved version of the model.

    Definitions come only from ``snapshot``; the live facts about the source
    are overlaid as :func:`deployed_model_structure` describes.
    """
    from shared.semantic.hierarchy_resolver import hierarchy_level_dimensions_from_snapshot
    from shared.semantic.model_table_alias import normalize_legacy_alias_column_ids

    snapshot = normalize_legacy_alias_column_ids(snapshot)

    columns = {column.id: column for column in _snapshot_rows(snapshot.get("columns"))}
    current_columns = {}
    if columns:
        rows = await db.execute(select(ModelColumn).where(ModelColumn.id.in_(list(columns))))
        current_columns = {row.id: row for row in rows.scalars().all()}
    for column_id, column in columns.items():
        column.deployed_data_type = getattr(column, "data_type", None)
        current = current_columns.get(column_id)
        if current is not None:
            column.data_type = current.data_type
            column.drift_removed = current.drift_removed

    tables = canonical_table_order(_snapshot_rows(snapshot.get("tables")))
    attributes = {attribute.id: attribute for attribute in _snapshot_rows(snapshot.get("user_defined_attributes"))}
    if attributes:
        await _overlay_attribute_source_facts(model_id, db, attributes, columns, {table.id: table for table in tables})

    groups = _snapshot_rows(snapshot.get("fact_groups"))
    bindings = [SimpleNamespace(fact_group_id=group.id, model_table_id=binding.get("model_table_id"))
                for group in groups for binding in getattr(group, "table_bindings", None) or []]
    structure = _assemble_structure(
        _snapshot_rows(snapshot.get("dimensions")),
        tables,
        columns,
        canonical_join_order(_snapshot_rows(snapshot.get("joins"))),
        _snapshot_rows(snapshot.get("measures")),
        groups, bindings, attributes,
    )
    hierarchies = [_uuid_fields(row) for row in snapshot.get("hierarchies") or [] if isinstance(row, dict)]
    structure.levels_by_name = {
        level.name: level for level in hierarchy_level_dimensions_from_snapshot(hierarchies)
        if level.name not in structure.dim_by_name
    }
    return structure


def detect_chasm_trap(structure: _ModelStructure) -> Optional[str]:
    """Detect a chasm trap topology: two or more fact tables joined only
    through shared dimension tables.

    Returns a warning message if detected, or None.
    """
    # Multiple facts are intentional when complete FactGroups give each one a
    # separate population boundary. The warning remains useful for legacy or
    # incomplete multi-fact shapes where no such boundary is available.
    if structure.has_complete_fact_groups:
        return None

    # Bug-8605 R2 review (finding 1): one shared fact test, so this cannot
    # disagree with the anchor rule about what a fact table is.
    fact_ids = [
        tid for tid, t in structure.tables.items() if is_fact_table(t)
    ]
    if len(fact_ids) < 2:
        return None

    join_pairs: set[tuple[UUID, UUID]] = set()
    for j in structure.joins:
        join_pairs.add((j.left_table_id, j.right_table_id))
        join_pairs.add((j.right_table_id, j.left_table_id))

    for i, f1 in enumerate(fact_ids):
        for f2 in fact_ids[i + 1:]:
            if (f1, f2) in join_pairs:
                continue
            fact_names = [
                structure.tables[fid].physical_name
                for fid in fact_ids
                if fid in structure.tables
            ]
            logger.warning(
                "[MODEL_VALIDATOR] chasm trap detected: fact tables %s "
                "joined only through shared dimensions",
                fact_names,
            )
            return (
                f"This model contains multiple fact tables ({', '.join(fact_names)}) "
                "joined through shared dimensions. Aggregation queries that span "
                "both fact tables may produce incorrect results (fan-out / chasm "
                "trap). Consider splitting into separate models."
            )
    return None


#: ``default_agg`` spellings of a distinct-count measure (migration 0272).
_DISTINCT_COUNT_AGGS = ("count_distinct", "distinct_count")


async def validate_aggregate(
    agg: AggregateDefinition,
    db: AsyncSession,
    structure: Optional[_ModelStructure] = None,
) -> Optional[str]:
    """Return None if valid, or a short invalid_reason string.

    ``structure`` is an optional pre-loaded model snapshot. Pass it
    explicitly when validating several aggregates in a row to avoid
    reloading the same rows every iteration.
    """
    if structure is None:
        structure = await _load_model_structure(agg.model_id, db)

    if not structure.tables:
        return "Model has no tables"

    agg_cols_result = await db.execute(
        select(AggregateColumn).where(AggregateColumn.aggregate_definition_id == agg.id)
    )
    aggregate_columns = list(agg_cols_result.scalars().all())
    referenced_measures: dict[UUID, Measure] = {}
    for aggregate_column in aggregate_columns:
        if aggregate_column.measure_id is None:
            if aggregate_column.physical_col_name == "__row_count__count":
                continue
            return "A referenced measure was deleted"
        if aggregate_column.measure_id not in structure.measure_ids:
            return "Referenced measure no longer exists"
        # The structure's own definition: the deployed one when judging a deployed aggregate.
        measure = structure.measures_by_id.get(aggregate_column.measure_id)
        if measure is None:
            return "Referenced measure no longer exists"
        if (
            aggregate_column.stat_type == "count_distinct"
            and (measure.default_agg or "").lower() not in _DISTINCT_COUNT_AGGS
        ):
            # Bug-10654: a legacy layout no current build writes; its refresh
            # always fails (migration 0272 retires the ones already stored).
            return (
                f"Measure {measure.name!r} is stored as a distinct count,"
                " which is not how it is calculated"
            )
        referenced_measures[aggregate_column.measure_id] = measure

    for measure in referenced_measures.values():
        reason = (
            validate_measure(measure, structure) if is_calculated(measure)
            else _field_drift_reason(measure, structure)
        )
        if reason:
            return f"Measure {measure.name!r} is invalid: {reason}"

    grain_table_ids: set[UUID] = set()
    for grain_name in agg.grain or []:
        dim = structure.dim_by_name.get(grain_name)
        if dim is None:
            dim = (await _grain_levels(structure, agg.model_id, db)).get(grain_name)
        if dim is None:
            return f"Grain dimension {grain_name!r} no longer exists"
        if reason := _field_drift_reason(dim, structure):
            return f"Grain dimension {grain_name!r} is invalid: {reason}"
        if dim.source_column_id is None:
            # UDA / expression-based; cannot determine required table from
            # the structural view — skip reachability check for this grain.
            continue
        col = structure.columns.get(dim.source_column_id)
        if col is None or col.model_table_id not in structure.tables:
            return (
                f"Grain dimension {grain_name!r} references a missing column"
                f" or table"
            )
        grain_table_ids.add(col.model_table_id)

    selected_reachable = structure.reachable_from_anchor

    for tid in grain_table_ids:
        if tid not in selected_reachable:
            src = structure.tables.get(tid)
            # Bug-3816: use the human-readable table name, never a raw UUID.
            src_name = (
                (src.display_name or src.alias or src.physical_name)
                if src else "unknown table (removed)"
            )
            boundary = "declared fact population"
            return f"Table {src_name} is no longer reachable from the {boundary}"

    return None


def attribute_validation_error(validated: bool | None, validation_error: str | None) -> str | None:
    """Read the validity verdict shared by saved and live attribute definitions."""
    if validation_error:
        return validation_error
    if validated is False:
        return "validation failed"
    return None


def attribute_validation_reason(attribute: UserDefinedAttribute | SimpleNamespace | None) -> str | None:
    """Describe a missing or invalid user-defined attribute."""
    if attribute is None:
        return "User-defined attribute no longer exists"
    if detail := attribute_validation_error(
        getattr(attribute, "validated", None), getattr(attribute, "validation_error", None),
    ):
        name = getattr(attribute, "name", None) or attribute.id
        return f"User-defined attribute '{name}' is invalid: {detail}"
    return None


def _column_was_removed(column: ModelColumn | SimpleNamespace | None, columns: dict) -> bool:
    canonical = columns.get(getattr(column, "alias_of_column_id", None))
    return getattr(column, "drift_removed", False) or getattr(canonical, "drift_removed", False)


def _removed_column_reason(column: ModelColumn | None, structure: _ModelStructure) -> str | None:
    if _column_was_removed(column, structure.columns):
        name = getattr(column, "column_name", None) or getattr(column, "id", None)
        return f"Source column {name!r} was removed."
    return None


# Columns other than the source column that bind part of a measure's value
# (shared/model_change_impact.py lists the same references). Deleting a
# physical column is refused while a measure holds it in any of them.
MEASURE_COLUMN_REFERENCES = (
    "semi_additive_account_column_id", "resolved_date_col_id", "date_dimension_column_id",
)


def _measure_reference_reason(measure: Measure, structure: _ModelStructure) -> str | None:
    """Why a removed account or date column leaves the measure unusable, or None."""
    for name in MEASURE_COLUMN_REFERENCES:
        if reason := _removed_column_reason(structure.columns.get(getattr(measure, name, None)), structure):
            return reason
    return None


async def _grain_levels(structure: _ModelStructure, model_id: UUID, db: AsyncSession) -> dict:
    """Hierarchy levels an aggregate grain can name, by name.

    The vocabulary is the aggregate builders' (``load_dimensions_with_hierarchy_levels``):
    a dimension keeps its name, so a level is listed only under names no
    dimension uses. Read once per structure. Attributes the levels are keyed
    on join ``structure.attributes`` so their validity is judged like a
    dimension's.
    """
    if structure.levels_by_name is None:
        from shared.semantic.hierarchy_resolver import load_hierarchy_level_dimensions

        structure.levels_by_name = {
            level.name: level for level in await load_hierarchy_level_dimensions(model_id, db)
            if level.name not in structure.dim_by_name
        }
        missing = {
            level.user_defined_attribute_id for level in structure.levels_by_name.values()
        } - {None} - structure.attributes.keys()
        if missing:
            rows = await db.execute(select(UserDefinedAttribute).where(
                UserDefinedAttribute.model_id == model_id, UserDefinedAttribute.id.in_(missing),
            ))
            structure.attributes.update({row.id: row for row in rows.scalars().all()})
    return structure.levels_by_name


def _measure_attribute_reason(measure: Measure, structure: _ModelStructure) -> str | None:
    attribute = structure.attributes.get(measure.user_defined_attribute_id)
    if reason := attribute_validation_reason(attribute):
        return reason
    return measure_attribute_type_error(
        getattr(measure, "default_agg", None),
        getattr(attribute, "name", None) or str(measure.user_defined_attribute_id),
        getattr(attribute, "output_data_type", None),
    )


def measure_attribute_type_error(
    default_agg: str | None, attribute_name: str, output_type: str | None,
) -> str | None:
    if default_agg is not None and not isinstance(default_agg, str):
        return "Measure aggregation must be a string."
    aggregation = (default_agg or "").strip().lower() or "sum"
    aggregation = LEGACY_DEFAULT_AGG_SYNONYMS.get(aggregation, aggregation)
    if (
        aggregation in {"sum", "avg"}
        or is_stat_type(aggregation)
        or stat_type_for_sqlglot_key(aggregation)
        or is_quantile_agg_token(aggregation)
    ) and (
        not isinstance(output_type, str) or source_numeric_kind(output_type, "postgres") is None
    ):
        return (
            f"User-defined attribute '{attribute_name}' has type '{output_type}',"
            f" incompatible with aggregation '{default_agg}'."
        )
    return None


def _field_drift_reason(field: Dimension | Measure, structure: _ModelStructure) -> str | None:
    column = structure.columns.get(getattr(field, "source_column_id", None))
    if reason := _removed_column_reason(column, structure):
        return reason
    # A deployed structure's rows are snapshot records, not ORM instances: the role comes
    # from the structure, and a column's deployed type is its previous type.
    is_measure = getattr(field, "id", None) in structure.measures_by_id
    if is_measure and (
        reason := measure_type_drift_reason(field, column, getattr(column, "deployed_data_type", None))
        or _measure_reference_reason(field, structure)
    ):
        return reason
    attribute_id = getattr(field, "user_defined_attribute_id", None)
    if attribute_id is not None:
        if is_measure:
            return _measure_attribute_reason(field, structure)
        return attribute_validation_reason(structure.attributes.get(attribute_id))
    return None


def validate_dimension(
    dim: Dimension,
    structure: _ModelStructure,
) -> Optional[str]:
    """Return None if the dimension is structurally valid, or a reason
    string naming the specific broken reference.

    Pure: takes an already-loaded structure snapshot so a full pass
    over a model doesn't hit the DB per-dimension.
    """
    if not structure.tables:
        return "Model has no tables"
    # A snapshot row lacks the fields its version predates.
    source_column_id = getattr(dim, "source_column_id", None)
    attribute_id = getattr(dim, "user_defined_attribute_id", None)
    if source_column_id is None and attribute_id is None:
        # Nothing to check; the dimension is a pure semantic label with
        # no physical binding and will never be queryable anyway. Leave
        # it valid so the modeler can finish wiring it.
        return None
    if source_column_id is not None:
        col = structure.columns.get(source_column_id)
        if col is None:
            return "Source column no longer exists"
        if reason := _removed_column_reason(col, structure):
            return reason
        if col.model_table_id not in structure.tables:
            return "Source column's table has been removed from the model"
        if col.model_table_id not in structure.reachable_from_anchor:
            src = structure.tables.get(col.model_table_id)
            # Bug-3816: use the human-readable table name, never a raw UUID.
            src_name = (
                (getattr(src, "display_name", None) or getattr(src, "alias", None) or src.physical_name)
                if src else "unknown table (removed)"
            )
            boundary = "declared fact population"
            return f"Source table {src_name} is no longer reachable from the {boundary}"
    if attribute_id is not None:
        return attribute_validation_reason(structure.attributes.get(attribute_id))
    return None


def measure_source_table_error(table: Any) -> str | None:
    if not is_fact_table(table):
        if isinstance(table, dict):
            name = table.get("display_name") or table.get("alias") or table.get("physical_name")
        else:
            name = (
                getattr(table, "display_name", None)
                or getattr(table, "alias", None)
                or getattr(table, "physical_name", None)
            )
        return f"Measures must read from a fact table. '{name}' is not a fact table."
    return None


def calculated_measure_reference_error(references: Iterable[Measure]) -> str | None:
    references = list(references)
    variants = [ref.name for ref in references if is_time_variant(ref)]
    if variants:
        return calculation_over_variant_message(variants)
    balances = sorted(
        ref.name for ref in references
        if getattr(ref, "semi_additive_behavior", None) is not None
    )
    if balances:
        return (
            "Calculated measures cannot reference semi-additive measures. "
            "Their period rule cannot be preserved inside a calculated "
            f"expression: {', '.join(balances)}"
        )
    unsupported = sorted(
        ref.name for ref in references
        if is_composite(ref) or getattr(ref, "cross_model_source_model_id", None) is not None
    )
    if unsupported:
        return (
            "Calculated measures cannot reference composite or cross-model measures. "
            f"Use a measure backed by a source column or user-defined attribute: {', '.join(unsupported)}"
        )
    return None


def calculated_measure_references(
    measure: Measure | SimpleNamespace, structure: _ModelStructure | SimpleNamespace,
) -> tuple[list[Measure], str | None]:
    from shared.semantic.calculated_expression import ExpressionValidationError, parse_expression

    if not isinstance(getattr(measure, "expression", None), str) or not measure.expression:
        return [], "Calculated measure has no expression"
    try:
        parsed = parse_expression(measure.expression)
    except ExpressionValidationError as exc:
        return [], f"Invalid expression: {exc}"
    missing = sorted(set(parsed.referenced_names) - structure.measures_by_name.keys())
    references = [
        structure.measures_by_name[name]
        for name in parsed.referenced_names if name in structure.measures_by_name
    ]
    if missing:
        return references, f"Referenced measure(s) no longer exist: {', '.join(missing)}"
    return references, calculated_measure_reference_error(references)


def _operand_source_measures(measure: Measure | None, structure: _ModelStructure) -> list[Measure]:
    if measure is None:
        return []
    if is_time_variant(measure):
        base = structure.measures_by_id.get(getattr(measure, "variant_of_measure_id", None))
        return [] if is_time_variant(base) else _operand_source_measures(base, structure)
    if is_calculated(measure):
        return calculated_leaf_measures(measure, structure)
    return [measure]


def measure_in_fact_group(
    measure: Measure | None, structure: _ModelStructure, table_ids: set[UUID],
) -> bool:
    """Prove every operand leaf binds to a declared table occurrence."""
    from shared.semantic.model_table_alias import ModelTableAliasError, source_column_alias_occurrence

    sources = _operand_source_measures(measure, structure)
    if not sources:
        return False
    for source in sources:
        attribute = structure.attributes.get(getattr(source, "user_defined_attribute_id", None))
        if attribute is not None:
            if attribute.table_id not in table_ids:
                return False
            continue
        column = structure.columns.get(getattr(source, "source_column_id", None))
        if column is None:
            return False
        if column.model_table_id in table_ids:
            continue
        if column.model_table_id not in structure.tables:
            return False
        try:
            if source_column_alias_occurrence(
                column, table_ids, structure.tables, structure.columns.values(),
                source_table_id=column.model_table_id,
            ) is None:
                return False
        except ModelTableAliasError:
            return False
    return True


def snapshot_measure_structure(snapshot: dict) -> SimpleNamespace:
    """Index the pinned physical lineage used by typed-program operands.

    Every index reads one representation: an older snapshot is first decoded
    through its own qualified parent identities, as serving decodes it.
    """
    from shared.semantic.model_table_alias import normalize_legacy_alias_column_ids

    snapshot = normalize_legacy_alias_column_ids(snapshot)

    def index(family: str) -> dict[str, SimpleNamespace]:
        return {
            str(row["id"]): SimpleNamespace(**{
                **row, **{
                    field: str(row[field])
                    for field in (
                        "id", "model_table_id", "alias_of_table_id", "alias_of_column_id", "table_id",
                        "source_column_id", "user_defined_attribute_id", "variant_of_measure_id",
                    )
                    if row.get(field) is not None
                },
            })
            for row in snapshot.get(family) or []
            if isinstance(row, dict) and row.get("id") is not None
        }

    measures = index("measures")
    tables = index("tables")
    return SimpleNamespace(
        measures_by_id=measures,
        # The snapshot population gate proves each canonical fact has an owner.
        # Membership below proves the operand occurrence inside its own group.
        reachable_from_anchor=tables.keys(),
        measures_by_name={
            row.name: row for row in measures.values() if isinstance(getattr(row, "name", None), str)
        },
        columns=index("columns"),
        attributes=index("user_defined_attributes"),
        tables=tables,
        binding_shape=snapshot_binding_shape(snapshot),
        group_table_ids={
            str(group["id"]): {
                str(binding["model_table_id"]) for binding in group.get("table_bindings") or []
                if binding.get("model_table_id") is not None
            }
            for group in snapshot.get("fact_groups") or []
            if group.get("id") is not None
        },
    )


def snapshot_operand_problem(
    structure: SimpleNamespace, operand: dict,
) -> str | None:
    fact_group_id = str(operand["fact_group_id"])
    if fact_group_id not in structure.group_table_ids:
        return "fact_group_id: missing or belongs to another model"
    for measure_id in operand["measure_ids"]:
        measure = structure.measures_by_id.get(str(measure_id))
        if not measure_in_fact_group(measure, structure, structure.group_table_ids[fact_group_id]):
            return "measure_ids: references a measure missing from its model/FactGroup"
        if getattr(measure, "is_invalid", False):
            return "measure_ids: references a measure marked invalid in its snapshot"
        if reason := validate_measure(measure, structure):
            return f"measure_ids: {reason}"
    for index, declaration in enumerate(operand.get("dimension_bindings") or []):
        if reason := conformed_binding_problem(structure.binding_shape, operand, declaration):
            return f"dimension_bindings[{index}]: {reason}"
    return None


def conformed_binding_problem(shape: Any, operand: dict, declaration: dict) -> str | None:
    """Apply the serving binding rule to one declared operand binding."""
    try:
        resolve_conformed_binding(
            shape=shape,
            model_id=operand["model_id"],
            fact_group_id=operand["fact_group_id"],
            conformed_dimension_id=declaration["conformed_dimension_id"],
            binding_id=declaration["binding_id"],
            grain_rank=declaration["grain_rank"],
        )
    except ConformedBindingError as exc:
        return (
            f"the shared dimension binding cannot be used in this model version ({exc.detail}). "
            "The operand model needs the bound dimension with its key column and, for a "
            "coarser grain, one hierarchy whose levels roll that key up to a dimension at "
            "the declared grain"
        )
    return None


def calculated_leaf_measures(
    measure: Any, structure: _ModelStructure, *, completed: bool = False,
) -> list[Any]:
    """Return unique leaves only when every dependency resolves without cycles."""
    leaves = {}
    active = set()
    complete = set()

    def visit(node):
        key = getattr(node, "id", None) or node.name
        if key in active:
            return False
        if key in complete:
            return True
        # A row calculation completes one statistic over its whole formula.
        if is_calculated(node) and not (
            completed and getattr(node, "calc_agg_mode", None) == "per_row_then_aggregate"
        ):
            refs, reason = calculated_measure_references(node, structure)
            if reason or not refs or calculated_measure_mode_error(node, refs):
                return False
            active.add(key)
            if not all(visit(ref) for ref in refs):
                return False
            active.remove(key)
        else:
            leaves[key] = node
        complete.add(key)
        return True

    return list(leaves.values()) if visit(measure) else []


def calculated_measure_mode_error(
    measure: Any, references: Iterable[Measure],
) -> str | None:
    """A per-row calculation cannot read an expression_as_written calculation."""
    if getattr(measure, "calc_agg_mode", None) != "per_row_then_aggregate":
        return None
    incompatible = sorted(
        ref.name for ref in references
        if is_completed_calculation(ref)
    )
    if incompatible:
        return (
            f"Calculated measure {getattr(measure, 'name', '')!r} uses "
            "per_row_then_aggregate and cannot reference an expression_as_written "
            f"calculated measure ({', '.join(incompatible)}); it has no row-level value. "
            "Use expression_as_written on the outer measure."
        )
    return None


def calculated_measure_table_error(
    measure: Measure, references: Iterable[Measure], structure: _ModelStructure,
) -> str | None:
    references = list(references)
    if reason := calculated_measure_mode_error(measure, references):
        return reason
    if getattr(measure, "calc_agg_mode", None) != "per_row_then_aggregate":
        return None
    table_ids = set()
    leaves: list[Any] = []
    for ref in references:
        leaves.extend(calculated_leaf_measures(ref, structure))
    for ref in leaves:
        column = structure.columns.get(getattr(ref, "source_column_id", None))
        attribute = structure.attributes.get(getattr(ref, "user_defined_attribute_id", None))
        if column is not None:
            table_ids.add(column.model_table_id)
        elif attribute is not None:
            table_ids.add(attribute.table_id)
    return per_row_measure_source_error(table_ids)


def calculated_variant_statistics(base: Any, structure: _ModelStructure) -> tuple[str, ...]:
    if not is_calculated(base):
        return ()
    return tuple(dict.fromkeys(
        getattr(item, "default_agg", None) or "sum"
        for item in calculated_leaf_measures(base, structure, completed=True)
    ))


def calculated_statistic_error(kind: str, statistics: tuple[str, ...]) -> str | None:
    for statistic in statistics:
        if reason := variant_aggregation_reason(kind, statistic):
            return reason
    return None


def calculated_variant_error(base: Any, structure: _ModelStructure, kind: str | None = None) -> str | None:
    """Why a calculated measure cannot be the base of a time comparison.

    A time comparison of a calculated measure is supported when all its input
    measures are in the same fact group and work from the same Default date
    dimension. A composite or cross-model base is refused by
    ``variant_base_error`` before this check.
    """
    if not is_calculated(base):
        return None
    leaves = calculated_leaf_measures(base, structure)
    if not leaves:
        return "A calculated comparison needs valid input measures."
    base_ref = default_date_reference(base)
    for leaf in leaves:
        leaf_ref = default_date_reference(leaf)
        if base_ref is None or leaf_ref is None:
            return "The calculated measure and every input need a Default date dimension."
        if leaf_ref[0] != base_ref[0] or str(leaf_ref[1]) != str(base_ref[1]):
            return (
                f"Measure '{base.name}' has inputs that use different Default date dimensions. "
                "A time comparison needs every input on the same Default date dimension and calendar."
            )
    groups = getattr(structure, "group_table_ids", None)
    if groups is None:
        groups = {
            group["id"]: {binding["model_table_id"] for binding in group["table_bindings"]}
            for group in getattr(structure, "fact_groups", []) or []
        }
    if not any(measure_in_fact_group(base, structure, tables) for tables in groups.values()):
        return "A calculated time comparison requires all inputs within one fact group."
    if kind:
        return calculated_statistic_error(kind, calculated_variant_statistics(base, structure))
    return None


def _operand_reason(name: str, reason: str) -> str:
    return f"Referenced measure '{name}' is invalid: {reason}"


def per_row_measure_source_error(table_ids: Iterable[UUID]) -> str | None:
    if len(set(table_ids)) > 1:
        return (
            "per_row_then_aggregate calculated measures require all "
            "referenced measures to be on the same source table. "
            "Use 'expression_as_written' mode instead."
        )
    return None


def validate_measure(
    measure: Measure, structure: _ModelStructure, *, _visiting: set[Any] | None = None,
) -> str | None:
    """Check local bindings; project dependencies are resolved separately."""
    reason = _measure_binding_reason(measure, structure)
    if reason is not None or not is_calculated(measure):
        return reason
    visiting = set() if _visiting is None else _visiting
    key = getattr(measure, "id", None) or getattr(measure, "name", None)
    if key in visiting:
        return (
            "Calculated measures cannot reference each other in a cycle: "
            f"{getattr(measure, 'name', '')}"
        )
    visiting.add(key)
    try:
        references, reason = calculated_measure_references(measure, structure)
        if reason is not None:
            return reason
        for ref in references:
            if reason := validate_measure(ref, structure, _visiting=visiting):
                return _operand_reason(ref.name, reason)
        return calculated_measure_table_error(measure, references, structure)
    finally:
        visiting.discard(key)


def disabled_import_measure_reason(measure: Measure) -> str | None:
    # Older imports stored unsupported calculations as disabled stand-ins with
    # only the importer diagnostic distinguishing them from real sums.
    reason = getattr(measure, "invalid_reason", None)
    if (
        getattr(measure, "is_invalid", False) and isinstance(reason, str)
        and "imported as a disabled measure" in reason.casefold()
    ):
        return reason
    return None


def _measure_binding_reason(measure: Measure, structure: _ModelStructure) -> str | None:
    if reason := measure_source_conflict(measure) or disabled_import_measure_reason(measure):
        return reason
    if not structure.tables:
        return "Model has no tables"
    try:
        _validate_variant_fields(
            getattr(measure, "variant_kind", None),
            getattr(measure, "variant_of_measure_id", None),
            getattr(measure, "variant_n", None),
        )
    except (ValueError, TypeError) as exc:
        return str(exc)
    if reason := _measure_reference_reason(measure, structure):
        return reason
    if reason := derived_semi_additive_error(
        measure, getattr(measure, "semi_additive_behavior", None)
    ):
        return reason
    if is_calculated(measure):
        return None
    if is_time_variant(measure):
        base = structure.measures_by_id.get(measure.variant_of_measure_id)
        if base is None:
            return "Base measure not found in this model."
        if is_time_variant(base):
            return "A time variant cannot use another variant as its base."
        return (
            variant_base_error(measure.name, base)
            or validate_measure(base, structure)
            or calculated_variant_error(base, structure, measure.variant_kind)
        )
    # Composite measures carry no local source binding: their value comes from
    # operand measures in the same or other models, each bound and executed under
    # its own model's persona by the query router, which refuses the composite if
    # an operand does not bind. Structurally they need only their definition.
    if is_composite(measure):
        if getattr(measure, "semantic_program_id", None) is None:
            return "Composite measure has no definition"
        return None
    if getattr(measure, "cross_model_source_model_id", None) is not None:
        return None
    if reason := measure_backing_required_error(measure):
        return reason
    if reason := cross_fact_default_date_reason(
        measure, tables=structure.tables, columns=structure.columns, attributes=structure.attributes,
    ):
        return reason
    source_column_id = getattr(measure, "source_column_id", None)
    attribute_id = getattr(measure, "user_defined_attribute_id", None)
    if source_column_id is not None:
        col = structure.columns.get(source_column_id)
        if col is None:
            return "Source column no longer exists"
        if reason := _removed_column_reason(col, structure):
            return reason
        # A deployed structure's column carries its deployed type, the baseline of a retype.
        if reason := measure_type_drift_reason(measure, col, getattr(col, "deployed_data_type", None)):
            return reason
        if col.model_table_id not in structure.tables:
            return "Source column's table has been removed from the model"
        if col.model_table_id not in structure.reachable_from_anchor:
            src = structure.tables.get(col.model_table_id)
            # Bug-3816: use the human-readable table name, never a raw UUID.
            src_name = (
                (getattr(src, "display_name", None) or getattr(src, "alias", None) or src.physical_name)
                if src else "unknown table (removed)"
            )
            boundary = "declared fact population"
            return f"Source table {src_name} is no longer reachable from the {boundary}"
        if reason := measure_source_table_error(structure.tables[col.model_table_id]):
            return reason
    if attribute_id is not None:
        if reason := _measure_attribute_reason(measure, structure):
            return reason
        attribute = structure.attributes[attribute_id]
        table = structure.tables.get(attribute.table_id)
        if table is None:
            return "User-defined attribute's table has been removed from the model"
        return measure_source_table_error(table)
    return None


def apply_aggregate_validity(
    agg: AggregateDefinition, reason: Optional[str]
) -> Optional[bool]:
    """Apply one validation verdict to an aggregate; the single transition rule.

    Returns ``False`` when the aggregate is held disabled because it does not
    fit the model, ``True`` when it fits again and returns to service, and
    ``None`` when nothing changed.

    An aggregate only accelerates, so one that does not fit is disabled with
    its reason and is never a model fault. ``disabled`` with a recorded
    ``invalid_reason`` is the system's doing; ``disabled`` with no reason is
    the modeller's own switch and is left exactly as the modeller set it. One
    that fits again goes straight to ``fresh`` when its table is intact.
    Stale data or an interrupted refresh requires a rebuild, so recovery
    moves those artifacts to ``pending``.
    """
    if agg.status == AWAITING_REVIEW:
        return None
    if reason is not None:
        if agg.status == DISABLED and not agg.invalid_reason:
            return None
        agg.status = DISABLED
        agg.invalid_reason = reason
        return False
    refresh_owned = getattr(agg, "refresh_prior_status", None) in (FRESH, DISABLED)
    if agg.status == DISABLED and agg.invalid_reason:
        agg.status = PENDING if refresh_owned or agg.is_stale else FRESH
        if refresh_owned:
            agg.is_stale = True
        agg.invalid_reason = None
        return True
    if agg.status == INVALID and not refresh_owned and not is_population_refusal(agg.invalid_reason):
        # ``invalid`` is the refresh engine's "table in doubt" state. With no
        # refresh-owned snapshot it is a row written before invalid aggregates
        # were disabled; it fits the model, so it serves again.
        agg.status = PENDING if agg.is_stale else FRESH
        agg.invalid_reason = None
        return True
    return None


COMPOSITE_MEASURE = "composite measure"
SHARED_CALCULATION = "shared calculation"


async def _resolve_calculation_operands(
    db: AsyncSession, project_id: UUID, program: Any, *, kind: str,
    structures: dict[UUID, _ModelStructure | None],
) -> tuple[list[Measure], str | None]:
    from shared.recipes.schema import (
        SemanticProgramReferenceError,
        resolve_semantic_program_references,
        validate_semantic_program,
    )

    if not isinstance(program, dict):
        return [], f"The {kind} has no definition"
    try:
        validate_semantic_program(program)
        return await resolve_semantic_program_references(
            db, project_id, program, structures=structures,
        ), None
    except SemanticProgramReferenceError as exc:
        if exc.code == "measure_outside_fact_group":
            return [], (
                f"A measure this {kind} is built from is on a table "
                "that is no longer in its fact group. Add the table back to "
                f"the fact group, or change the {kind} so that it "
                "no longer uses that measure."
            )
        return [], (
            f"The {kind} no longer matches the model it is built "
            f"from ({exc}). Edit the {kind} and choose its "
            "measures again."
        )
    except (KeyError, TypeError, ValueError):
        return [], f"The {kind} has an invalid definition"


async def shared_calculation_reason(
    db: AsyncSession, project_id: UUID, program: Any, *, kind: str,
) -> str | None:
    """Use the typed-program resolver's verdict for a free-standing calculation."""
    validator = _MeasureDefinitionValidator(db, project_id)
    operands, reason = await _resolve_calculation_operands(
        db, project_id, program, kind=kind, structures=validator.structures,
    )
    if reason:
        return reason
    return await validator.operand_error(_program_measure_dependencies(operands))


_MISSING_SOURCE_MODEL = "Cross-model source model no longer exists in this project"
_MISSING_SOURCE_MEASURE = "Cross-model source measure no longer exists in the referenced model"
_MEASURE_CYCLE = "Cross-model measure references form a cycle"
_MeasureKey = tuple[UUID, UUID]


@dataclass(frozen=True)
class _MeasureDependency:
    key: _MeasureKey
    operand_name: str | None = None


def _program_measure_dependencies(
    operands: Iterable[Measure], home_model_id: UUID | None = None,
) -> Iterator[_MeasureDependency]:
    for measure in operands:
        yield _MeasureDependency(
            (measure.model_id, measure.id),
            measure.name if measure.model_id == home_model_id or is_time_variant(measure) else None,
        )


class _MeasureDefinitionValidator:
    """Resolve current draft definitions inside one project, independent of stored flags."""

    def __init__(
        self, db: AsyncSession, project_id: UUID, *,
        structures: dict[UUID, _ModelStructure] | None = None,
        authoring: bool = False,
        candidate: _MeasureKey | None = None,
    ):
        self.db = db
        self.project_id = project_id
        self.structures = structures if structures is not None else {}
        self.authoring = authoring
        self.candidate = candidate
        self.reasons: dict[_MeasureKey, str | None] = {}
        self.variant_context: dict[UUID, tuple[dict, list]] = {}

    @staticmethod
    def calculated_dependents(structure: _ModelStructure, measure_ids: set[UUID]) -> set[UUID]:
        """Find all local calculations affected by changed operands, even invalid ones."""
        return calculated_dependents_from_measures(structure.measures_by_id, measure_ids)

    async def _structure(self, model_id: UUID) -> _ModelStructure | None:
        if model_id not in self.structures:
            model = await self.db.get(Model, model_id)
            if model is None or model.project_id != self.project_id:
                return None
            self.structures[model_id] = await _load_model_structure(model_id, self.db)
        return self.structures[model_id]

    async def composite_dependencies(
        self, measure: Measure,
    ) -> tuple[list[_MeasureDependency], str | None]:
        from shared.db.models import ProjectCrossModelRecipe

        if measure.semantic_program_id is None:
            return [], "Composite measure has no definition"
        recipe = await self.db.get(ProjectCrossModelRecipe, measure.semantic_program_id)
        if recipe is None or recipe.project_id != self.project_id:
            return [], "Composite measure has no definition"
        operands, reason = await _resolve_calculation_operands(
            self.db, self.project_id, recipe.semantic_program, kind=COMPOSITE_MEASURE,
            structures=self.structures,
        )
        return list(_program_measure_dependencies(operands, measure.model_id)), reason

    async def _inspect(
        self, key: _MeasureKey,
    ) -> tuple[list[_MeasureDependency], str | None]:
        model_id, measure_id = key
        structure = await self._structure(model_id)
        if structure is None:
            return [], _MISSING_SOURCE_MODEL
        measure = structure.measures_by_id.get(measure_id)
        if measure is None:
            return [], _MISSING_SOURCE_MEASURE
        if reason := _measure_binding_reason(measure, structure):
            return [], reason
        if is_calculated(measure):
            references, reason = calculated_measure_references(measure, structure)
            if reason is None:
                reason = calculated_measure_table_error(measure, references, structure)
            return [_MeasureDependency((model_id, ref.id), ref.name) for ref in references], reason
        if is_time_variant(measure):
            if model_id not in self.variant_context:
                self.variant_context[model_id] = (
                    await load_variant_hierarchies(self.db, model_id),
                    date_joins(structure.joins, structure.tables.values(), structure.columns.values()),
                )
            hierarchies, joins = self.variant_context[model_id]
            base = structure.measures_by_id[measure.variant_of_measure_id]
            reason = await variant_eligibility_reason(
                self.db, model_id, base=base,
                kind=measure.variant_kind, hierarchy_id=measure.hierarchy_id,
                variant_name=measure.name, hierarchies=hierarchies, joins=joins,
            )
            return [], reason
        if is_composite(measure):
            return await self.composite_dependencies(measure)
        if getattr(measure, "cross_model_source_model_id", None) is not None:
            return [_MeasureDependency((
                measure.cross_model_source_model_id, measure.cross_model_source_measure_id,
            ))], None
        return [], None

    def dependency_reason(self, dependency: _MeasureDependency, reason: str) -> str:
        if reason == _MEASURE_CYCLE:
            return reason
        if dependency.operand_name is not None:
            return _operand_reason(dependency.operand_name, reason)
        if reason in (_MISSING_SOURCE_MODEL, _MISSING_SOURCE_MEASURE):
            return reason
        if self.authoring:
            model_id, measure_id = dependency.key
            return _operand_reason(self.structures[model_id].measures_by_id[measure_id].name, reason)
        # Persisted verdicts also appear in viewer-facing alerts.
        return "Cross-model source measure is invalid. Check its definition in the source model."

    async def reason(self, root: _MeasureKey) -> str | None:
        # Walk iteratively so long chains keep the same semantics as short ones.
        # Only an active ancestor closes a cycle; a completed operand can be reused.
        active = {root}
        parents: list[tuple[_MeasureKey, Iterator[_MeasureDependency], _MeasureDependency]] = []
        key = root
        dependencies: Iterator[_MeasureDependency] = iter(())
        entering = True
        while True:
            if entering:
                if key == self.candidate:
                    reason = _MEASURE_CYCLE
                elif key in self.reasons:
                    reason = self.reasons[key]
                else:
                    children, reason = await self._inspect(key)
                    dependencies = iter(children)
                entering = False

            if reason is None and (dependency := next(dependencies, None)) is not None:
                if dependency.key in active:
                    reason = _MEASURE_CYCLE
                    continue
                parents.append((key, dependencies, dependency))
                key = dependency.key
                active.add(key)
                dependencies = iter(())
                entering = True
                continue

            self.reasons[key] = reason
            if not parents:
                return reason
            active.remove(key)
            key, dependencies, dependency = parents.pop()
            if reason is not None:
                reason = self.dependency_reason(dependency, reason)

    async def operand_error(self, operands: Iterable[_MeasureDependency]) -> str | None:
        for operand in operands:
            if reason := await self.reason(operand.key):
                return self.dependency_reason(operand, reason)
        return None


async def calculated_measure_operand_error(
    db: AsyncSession, project_id: UUID, model_id: UUID, references: Iterable[Measure],
    structure: _ModelStructure, *, self_measure_id: UUID | None = None,
) -> str | None:
    """Validate the operands of a proposed expression against the same draft graph."""
    validator = _MeasureDefinitionValidator(
        db, project_id, structures={model_id: structure}, authoring=True,
        candidate=(model_id, self_measure_id) if self_measure_id is not None else None,
    )
    return await validator.operand_error(
        _MeasureDependency((model_id, ref.id), ref.name) for ref in references
    )


async def composite_measure_reason(
    db: AsyncSession, measure: Measure, *, authoring: bool = False,
) -> str | None:
    model = await db.get(Model, measure.model_id)
    if model is None:
        return "Composite measure has no definition"
    validator = _MeasureDefinitionValidator(db, model.project_id, authoring=authoring)
    return await validator.reason((measure.model_id, measure.id))


async def cross_model_source_reason(
    db: AsyncSession, project_id: UUID, source_model_id: UUID, source_measure_id: UUID,
    *, authoring: bool = False,
) -> str | None:
    """Validate the project-scoped source of a proposed reference."""
    validator = _MeasureDefinitionValidator(db, project_id, authoring=authoring)
    return await validator.operand_error([
        _MeasureDependency((source_model_id, source_measure_id))
    ])


async def measure_verdicts(
    model_id: UUID, db: AsyncSession, structure: _ModelStructure,
) -> list[tuple[Measure, str | None]]:
    """Full definition verdicts for Model Health and read-only validation."""
    home = await db.get(Model, model_id)
    if home is None:
        return [(measure, _MISSING_SOURCE_MODEL) for measure in structure.measures_by_id.values()]
    validator = _MeasureDefinitionValidator(db, home.project_id, structures={model_id: structure})
    return [
        (measure, await validator.reason((model_id, measure.id)))
        for measure in structure.measures_by_id.values()
    ]


def calculated_dependents_from_measures(
    measures_by_id: Mapping[UUID, Any],
    measure_ids: set[UUID],
) -> set[UUID]:
    """Find local calculated measures computed, directly or transitively, from ``measure_ids``.

    Accepts ORM ``Measure`` rows or snapshot measure dicts and resolves
    ``measure("...")`` references strictly within ``measures_by_id``.
    """
    from shared.semantic.calculated_expression import ExpressionValidationError, parse_expression

    measures_by_name: dict[str, list[UUID]] = defaultdict(list)
    for mid, measure in measures_by_id.items():
        name = measure.get("name") if isinstance(measure, Mapping) else getattr(measure, "name", None)
        if isinstance(name, str) and name:
            measures_by_name[name].append(mid)

    dependents: dict[UUID, set[UUID]] = defaultdict(set)
    for mid, measure in measures_by_id.items():
        if not is_calculated(measure):
            continue
        expression = (
            measure.get("expression") if isinstance(measure, Mapping) else getattr(measure, "expression", None)
        )
        if not isinstance(expression, str) or not expression.strip():
            continue
        try:
            parsed = parse_expression(expression)
        except ExpressionValidationError:
            continue
        for ref_name in parsed.referenced_names:
            if ref_name == "__row_count":
                continue
            ref_ids = measures_by_name.get(ref_name)
            if not ref_ids:
                continue
            for ref_id in ref_ids:
                dependents[ref_id].add(mid)

    seeds = set(measure_ids)
    affected = set(seeds)
    pending = list(seeds)
    while pending:
        newly_affected = dependents[pending.pop()] - affected
        affected.update(newly_affected)
        pending.extend(newly_affected)
    return affected - measure_ids


async def reconcile_drift_field_validity(
    model_id: UUID, db: AsyncSession, *, column_ids: set[UUID],
    attribute_ids: set[UUID], previous_types: dict[UUID, str],
) -> None:
    """Recheck the editable model's fields bound to changed source columns or attributes, and
    take the stored results built from their tables out of service (judged by the deployment).
    """
    from shared.schema_drift.artifact_invalidation import invalidate_dependent_materialisations

    await recheck_drift_fields(
        model_id, db, column_ids=column_ids, attribute_ids=attribute_ids,
        previous_types=previous_types,
    )
    table_ids = set()
    if column_ids:
        table_ids |= set((await db.scalars(
            select(ModelColumn.model_table_id).where(ModelColumn.id.in_(list(column_ids)))
        )).all())
    if attribute_ids:
        table_ids |= set((await db.scalars(
            select(ModelColumn.model_table_id)
            .join(UserDefinedAttributeColumnRef, UserDefinedAttributeColumnRef.column_id == ModelColumn.id)
            .where(UserDefinedAttributeColumnRef.attribute_id.in_(list(attribute_ids)))
        )).all())
        table_ids |= set((await db.scalars(
            select(UserDefinedAttribute.table_id).where(UserDefinedAttribute.id.in_(list(attribute_ids)))
        )).all())
    # Structural recovery does not rebuild the snapshot on the target.
    await invalidate_dependent_materialisations(
        model_id, db, table_ids=table_ids, has_breaking_event=False, reason="",
    )


async def recheck_drift_fields(
    model_id: UUID, db: AsyncSession, *, column_ids: set[UUID],
    attribute_ids: set[UUID], previous_types: dict[UUID, str],
    structure: Optional[_ModelStructure] = None,
) -> tuple[set[UUID], set[str]]:
    """Revalidate the fields that read changed source columns or attributes.

    Returns the ids of those measures and the grain names of those dimensions
    and hierarchy levels, valid or not: a field that still fits the model reads
    values whose stored copies the change outdated.
    """
    if structure is None:
        structure = await _load_model_structure(model_id, db)

    def affected(field: Dimension | Measure) -> bool:
        return (
            field.source_column_id in column_ids
            or field.user_defined_attribute_id in attribute_ids
            or any(getattr(field, name, None) in column_ids for name in MEASURE_COLUMN_REFERENCES)
            or getattr(field, "date_dimension_uda_id", None) in attribute_ids
        )

    dimension_names = set()
    for dimension in structure.dim_by_name.values():
        if affected(dimension):
            reason = validate_dimension(dimension, structure)
            dimension.is_invalid = reason is not None
            dimension.invalid_reason = reason
            dimension_names.add(dimension.name)

    measure_ids = {measure.id for measure in structure.measures_by_id.values() if affected(measure)}
    if measure_ids:
        home = await db.get(Model, model_id)
        validator = _MeasureDefinitionValidator(db, home.project_id, structures={model_id: structure})
        for measure_id in measure_ids:
            measure = structure.measures_by_id[measure_id]
            column = structure.columns.get(measure.source_column_id)
            reason = (
                disabled_import_measure_reason(measure)
                or measure_type_drift_reason(measure, column, previous_types.get(measure.source_column_id))
                or await validator.reason((model_id, measure.id))
            )
            measure.is_invalid = reason is not None
            measure.invalid_reason = reason
        measure_ids |= await recheck_calculated_dependents(
            model_id, db, measure_ids, structure=structure, validator=validator)

    # A grain can name a hierarchy level keyed on the column or attribute.
    dimension_names.update(
        name for name, level in (await _grain_levels(structure, model_id, db)).items()
        if affected(level)
    )
    return measure_ids, dimension_names


async def recheck_calculated_dependents(
    model_id: UUID, db: AsyncSession, measure_ids: set[UUID], *,
    structure: Optional[_ModelStructure] = None,
    validator: Optional["_MeasureDefinitionValidator"] = None,
) -> set[UUID]:
    """Revalidate the local calculations that read the changed measures, directly or through
    other calculations; their ids.  Their stored copies are outdated with their operands', so a
    caller withdrawing aggregates adds them (a removed or retyped source column, 8 Dec 2026)."""
    if not measure_ids:
        return set()
    if structure is None:
        structure = await _load_model_structure(model_id, db)
    if validator is None:
        home = await db.get(Model, model_id)
        validator = _MeasureDefinitionValidator(db, home.project_id, structures={model_id: structure})
    dependents = validator.calculated_dependents(structure, measure_ids)
    for measure_id in dependents:
        measure = structure.measures_by_id[measure_id]
        reason = await validator.reason((model_id, measure_id))
        measure.is_invalid = reason is not None
        measure.invalid_reason = reason
    return dependents


async def withdraw_aggregates(
    model_id: UUID,
    db: AsyncSession,
    aggregates: Iterable[AggregateDefinition],
    *,
    structure: Optional[_ModelStructure] = None,
) -> None:
    """Take aggregates whose stored rows a model or source change outdated out of service.

    The one path for every such change (schema drift, column restoration, a
    calendar rebuild). Each aggregate is marked stale and takes the verdict of
    :func:`validate_aggregate` through :func:`apply_aggregate_validity`, judged
    against the deployed model it serves (:func:`deployed_model_structure`; the
    editable model only when nothing is deployed), so one that no longer fits is
    disabled with the reason and one that fits waits for a rebuild. Its builds that started before the change are refused and a
    rebuild is queued (``fence_aggregate_builds``), so no refresh can mark it
    fresh over rows read before the change. The model's generation moves even
    when no aggregate is listed, which refuses an aggregate creation in flight.
    The caller holds the model definition lock and commits.
    """
    from shared.source_updates import fence_aggregate_builds

    aggregates = [aggregate for aggregate in aggregates if aggregate.status != RETIRED]
    await fence_aggregate_builds(db, model_id, aggregates)
    if not aggregates:
        return
    if structure is None:
        try:
            structure = await deployed_model_structure(model_id, db) or await _load_model_structure(model_id, db)
        except ValueError as exc:
            # Stale and fenced either way; without a readable deployment no fit verdict.
            logger.warning("Withdrawn aggregates of model %s keep their validity: %s", model_id, exc)
    for aggregate in aggregates:
        aggregate.is_stale = True
        if structure is not None:
            apply_aggregate_validity(aggregate, await validate_aggregate(aggregate, db, structure=structure))


@dataclass(frozen=True)
class SharedCalculationFault:
    """A shared calculation that is not a composite measure and cannot be computed."""

    recipe_id: UUID
    name: str
    reason: str


async def shared_calculations_of_model(db: AsyncSession, model_id: UUID) -> list[Any]:
    """The shared calculations that belong to a model without being a measure of it.

    A shared calculation that is not a composite measure (no measure is linked
    to it) belongs to every model it computes from.
    """
    from shared.db.models import Model, ProjectCrossModelRecipe
    from shared.recipes.schema import program_operand_model_ids

    model = await db.get(Model, model_id)
    if model is None:
        return []
    linked = set(
        (
            await db.execute(
                select(Measure.semantic_program_id)
                .join(Model, Model.id == Measure.model_id)
                .where(
                    Model.project_id == model.project_id,
                    Measure.semantic_program_id.is_not(None),
                )
            )
        ).scalars().all()
    )
    recipes = (
        await db.execute(
            select(ProjectCrossModelRecipe)
            .where(
                ProjectCrossModelRecipe.project_id == model.project_id,
                ProjectCrossModelRecipe.semantic_program.is_not(None),
            )
            .order_by(ProjectCrossModelRecipe.name, ProjectCrossModelRecipe.id)
        )
    ).scalars().all()
    return [
        recipe
        for recipe in recipes
        if recipe.id not in linked
        and str(model_id) in program_operand_model_ids(recipe.semantic_program)
    ]


async def shared_calculation_faults(
    db: AsyncSession, model_id: UUID
) -> list[SharedCalculationFault]:
    """The model's shared calculations (not composite measures) that cannot be computed."""
    from shared.db.models import Model
    from shared.recipes.schema import (
        SemanticProgramSchemaError,
        validate_semantic_program,
    )

    model = await db.get(Model, model_id)
    faults: list[SharedCalculationFault] = []
    for recipe in await shared_calculations_of_model(db, model_id):
        try:
            # The shape check Save applies first; the resolver assumes it passed.
            validate_semantic_program(recipe.semantic_program)
        except SemanticProgramSchemaError as exc:
            reason: Optional[str] = (
                f"The definition of the shared calculation is not valid ({exc}). "
                "Edit the shared calculation and save it again."
            )
        else:
            reason = await shared_calculation_reason(
                db, model.project_id, recipe.semantic_program,
                kind=SHARED_CALCULATION,
            )
        if reason:
            faults.append(SharedCalculationFault(recipe.id, recipe.name, reason))
    return faults


async def revalidate_aggregates(
    model_id: UUID,
    db: AsyncSession,
) -> tuple[list[tuple[UUID, str]], list[UUID]]:
    """Re-run aggregate validation for every aggregate in a model.

    Prefer ``revalidate_model`` for new call-sites — it runs the
    dim/measure passes as well against the same pre-loaded structure.
    Kept as a public helper because older code paths still import
    it; the contract is the new transition-aware ``(currently_invalid,
    newly_valid)`` tuple rather than the old flat list.
    """
    structure = await _load_model_structure(model_id, db)
    return await _revalidate_aggregates_with_structure(model_id, db, structure)


async def _revalidate_aggregates_with_structure(
    model_id: UUID,
    db: AsyncSession,
    structure: _ModelStructure,
) -> tuple[list[tuple[UUID, str]], list[UUID]]:
    """Walk every aggregate, mutate in place, and return two lists:

    - ``currently_invalid``: ``(id, reason)`` for every aggregate the system
      holds disabled because it does not fit the model (whether or not it was
      already so before this pass). Consumers call ``record_alert`` for each
      entry; the partial-unique dedup on the alerts table means repeat calls
      just bump ``occurrence_count``.
    - ``newly_valid``: ids of aggregates that fit the model again in this
      pass. Consumers call ``resolve_alert`` for each entry.

    The transition itself is :func:`apply_aggregate_validity`.
    """
    aggs_result = await db.execute(
        select(AggregateDefinition).where(
            AggregateDefinition.model_id == model_id
        )
    )
    currently_invalid: list[tuple[UUID, str]] = []
    newly_valid: list[UUID] = []
    for agg in aggs_result.scalars().all():
        if agg.status == RETIRED:
            continue
        reason = await validate_aggregate(agg, db, structure=structure)
        outcome = apply_aggregate_validity(agg, reason)
        if outcome is True:
            newly_valid.append(agg.id)
        elif reason is not None and agg.invalid_reason:
            currently_invalid.append((agg.id, reason))
    return currently_invalid, newly_valid


async def aggregate_verdicts(
    model_id: UUID,
    db: AsyncSession,
) -> list[tuple[AggregateDefinition, Optional[str]]]:
    """Every aggregate of the model that is not retired, with why it does not
    fit the model as it now is (``None`` when it fits).

    The verdict is :func:`validate_aggregate`'s; nothing is changed here.
    """
    structure = await _load_model_structure(model_id, db)
    aggs_result = await db.execute(
        select(AggregateDefinition)
        .where(
            AggregateDefinition.model_id == model_id,
            AggregateDefinition.status != RETIRED,
        )
        .order_by(AggregateDefinition.physical_table_name, AggregateDefinition.id)
    )
    return [
        (agg, await validate_aggregate(agg, db, structure=structure))
        for agg in aggs_result.scalars().all()
    ]


async def retire_invalid_aggregates(
    model_id: UUID,
    db: AsyncSession,
) -> list[AggregateDefinition]:
    """On a change of model version, retire the aggregates that no longer fit.

    Each aggregate is checked against the model as it now is, with the same
    :func:`validate_aggregate` every other path uses. One that does not fit is
    retired and returned so the caller can drop its table once the change has
    committed. A protected or hand-built aggregate is the modeller's work: it
    is disabled with the reason instead, and stays listed.
    """
    retired: list[AggregateDefinition] = []
    for agg, reason in await aggregate_verdicts(model_id, db):
        if reason is None:
            continue
        if agg.protected or agg.creation_reason == "manual":
            apply_aggregate_validity(agg, reason)
            continue
        agg.status = RETIRED
        agg.retired_at = datetime.now(timezone.utc)
        agg.invalid_reason = reason
        retired.append(agg)
    if retired:
        # A retired aggregate has nothing left to attend to: close the alert
        # that said it was disabled.
        from shared.semantic.model_alerts import (
            CATEGORY_INVALID_AGGREGATE,
            OBJECT_AGGREGATE,
            resolve_alert,
        )

        for agg in retired:
            await resolve_alert(
                db,
                model_id=model_id,
                category=CATEGORY_INVALID_AGGREGATE,
                related_object_type=OBJECT_AGGREGATE,
                related_object_id=agg.id,
            )
    return retired


@dataclass(frozen=True)
class ModelVerdicts:
    """Every model fault of the editable model, with nothing written.

    ``dimensions`` and ``measures`` pair each field with why it is invalid
    (``None`` when it is valid). :func:`revalidate_model` records these
    verdicts; the read-only validation route returns them.
    """

    structure: _ModelStructure
    dimensions: list[tuple[Dimension, str | None]]
    measures: list[tuple[Measure, str | None]]
    fact_group_error: str | None
    shared_calculations: list[SharedCalculationFault]


async def model_verdicts(model_id: UUID, db: AsyncSession) -> ModelVerdicts:
    """The one validity pass over the editable model (``architecture_model-health.md``)."""
    structure = await _load_model_structure(model_id, db)
    return ModelVerdicts(
        structure=structure,
        dimensions=[(dim, validate_dimension(dim, structure)) for dim in structure.dim_by_name.values()],
        measures=await measure_verdicts(model_id, db, structure),
        fact_group_error=fact_group_health_violation(
            structure.tables.values(),
            fact_groups=structure.fact_groups,
            joins=structure.joins,
            columns=structure.columns.values(),
        ),
        shared_calculations=await shared_calculation_faults(db, model_id),
    )


async def snapshot_definition_faults(model_id: UUID, snapshot: dict, db: AsyncSession) -> list[str]:
    """The invalid dimensions, measures and calculated attributes of a saved version.

    Publication applies the validator to the definitions it publishes, so a
    stored ``is_invalid`` flag that an import or another path left unrefreshed
    cannot let a broken field through. Each field is judged on its own bindings
    in the version, against the source as it now is
    (:func:`snapshot_model_structure`). Publication's own checks own the rest:
    fact-group ownership and connection, measures of other models, and time
    variants over hierarchies.
    """
    structure = await snapshot_model_structure(model_id, snapshot, db)
    faults = [
        f"dimension '{dim.name}' ({reason})"
        for dim in structure.dim_by_name.values()
        if (reason := validate_dimension(dim, structure))
    ]
    faults.extend(
        f"measure '{measure.name}' ({reason})"
        for measure in structure.measures_by_id.values()
        if (reason := validate_measure(measure, structure))
    )
    faults.extend(
        reason for attribute in structure.attributes.values()
        if (reason := attribute_validation_reason(attribute))
    )
    return faults


@dataclass(frozen=True)
class ModelRevalidationReport:
    """Outcome of a full model revalidation pass.

    All ``*_invalid_*`` lists hold the set of objects whose current
    state after the pass is invalid (with reason). ``invalid_aggregates``
    lists the aggregates disabled because they do not fit the model; an
    aggregate only accelerates, so it never makes the model invalid
    (``has_any_invalid`` ignores it). Repeat-invalid
    objects are re-listed on every pass; the alert recorder dedups
    via a partial-unique index.

    All ``*_newly_valid`` lists hold the subset that **transitioned**
    from invalid to valid in this pass. The alert recorder calls
    ``resolve_alert`` only for these, so closing the open alert is
    an O(transitions) cost instead of O(objects).
    """

    invalid_dimensions: list[tuple[UUID, str]]
    invalid_measures: list[tuple[UUID, str]]
    invalid_aggregates: list[tuple[UUID, str]]
    newly_valid_dimensions: list[UUID]
    newly_valid_measures: list[UUID]
    newly_valid_aggregates: list[UUID]
    fact_group_error: str | None = None
    warnings: list[str] = field(default_factory=list)
    #: the entries of ``invalid_measures`` that are composite measures, by
    #: id, with the measure's name.
    invalid_composite_measures: dict[UUID, str] = field(default_factory=dict)
    #: shared calculations of the model that are not composite measures and
    #: cannot be computed. A version that holds one cannot be saved, so it is
    #: a model fault.
    invalid_shared_calculations: list[SharedCalculationFault] = field(
        default_factory=list
    )

    @property
    def has_any_invalid(self) -> bool:
        return bool(
            self.invalid_dimensions
            or self.invalid_measures
            or self.invalid_shared_calculations
            or self.fact_group_error
        )


async def revalidate_model(
    model_id: UUID,
    db: AsyncSession,
    *,
    aggregates: bool = True,
) -> ModelRevalidationReport:
    """Re-run validation for every dimension, measure, and aggregate.

    Loads the model structure once, then sweeps all three object
    families against it. Flips invalid→valid rows automatically when
    the structural problem has been fixed since the last pass, and
    populates ``is_invalid`` / ``invalid_reason`` in-place on the ORM
    rows. Caller must ``db.commit()``.

    ``aggregates=False`` gives the draft fields their verdicts and leaves
    every aggregate, and its alert, as it is. An aggregate serves the
    deployed version, so an edit that changes only the draft's definitions
    is not an event that may disable or re-enable it (constitution 4.7);
    the deploy retires the aggregates the new version no longer fits.

    Returns a :class:`ModelRevalidationReport` so callers (including
    the Phase-2 alert recorder) can emit events for each state
    transition without re-querying.
    """
    verdicts = await model_verdicts(model_id, db)
    structure = verdicts.structure

    invalid_dims: list[tuple[UUID, str]] = []
    newly_valid_dims: list[UUID] = []
    for dim, reason in verdicts.dimensions:
        if reason is None:
            if dim.is_invalid:
                dim.is_invalid = False
                dim.invalid_reason = None
                newly_valid_dims.append(dim.id)
        else:
            dim.is_invalid = True
            dim.invalid_reason = reason
            invalid_dims.append((dim.id, reason))

    invalid_measures: list[tuple[UUID, str]] = []
    invalid_composites: dict[UUID, str] = {}
    newly_valid_measures: list[UUID] = []
    for measure, reason in verdicts.measures:
        if reason is None:
            if measure.is_invalid:
                measure.is_invalid = False
                measure.invalid_reason = None
                newly_valid_measures.append(measure.id)
        else:
            measure.is_invalid = True
            measure.invalid_reason = reason
            invalid_measures.append((measure.id, reason))
            if is_composite(measure):
                invalid_composites[measure.id] = measure.name

    invalid_aggs: list[tuple[UUID, str]] = []
    newly_valid_aggs: list[UUID] = []
    if aggregates:
        invalid_aggs, newly_valid_aggs = await _revalidate_aggregates_with_structure(
            model_id, db, structure
        )

    warnings: list[str] = []
    chasm = detect_chasm_trap(structure)
    if chasm:
        warnings.append(chasm)

    report = ModelRevalidationReport(
        invalid_dimensions=invalid_dims,
        invalid_measures=invalid_measures,
        invalid_aggregates=invalid_aggs,
        newly_valid_dimensions=newly_valid_dims,
        newly_valid_measures=newly_valid_measures,
        newly_valid_aggregates=newly_valid_aggs,
        fact_group_error=verdicts.fact_group_error,
        warnings=warnings,
        invalid_composite_measures=invalid_composites,
        invalid_shared_calculations=verdicts.shared_calculations,
    )
    await _sync_alerts_with_report(db, model_id, report)
    return report


async def _sync_alerts_with_report(
    db: AsyncSession,
    model_id: UUID,
    report: "ModelRevalidationReport",
) -> None:
    """Bridge a revalidation report into the model_alerts stream.

    Records an open alert for each currently-invalid object (dedup
    handled by the partial-unique index) and resolves any alert whose
    condition transitioned back to valid in this pass. Pulled into a
    helper so the model_validator stays free of alert-side imports
    until this function actually runs.
    """
    from shared.semantic.model_alerts import (
        CATEGORY_INVALID_AGGREGATE,
        CATEGORY_INVALID_DIMENSION,
        CATEGORY_INVALID_FACT_GROUP,
        CATEGORY_INVALID_MEASURE,
        CATEGORY_INVALID_SHARED_CALCULATION,
        OBJECT_AGGREGATE,
        OBJECT_DIMENSION,
        OBJECT_MEASURE,
        OBJECT_MODEL,
        OBJECT_SHARED_CALCULATION,
        SEVERITY_ERROR,
        SEVERITY_WARNING,
        record_alert,
        resolve_alert,
        resolve_alerts_except,
    )

    for dim_id, reason in report.invalid_dimensions:
        await record_alert(
            db,
            model_id=model_id,
            severity=SEVERITY_WARNING,
            category=CATEGORY_INVALID_DIMENSION,
            title="Dimension is structurally invalid",
            detail=reason,
            related_object_type=OBJECT_DIMENSION,
            related_object_id=dim_id,
        )
    # The pass is over the whole model, so an open alert whose dimension is not
    # invalid now is finished: the dimension became valid or was deleted.
    await resolve_alerts_except(
        db,
        model_id=model_id,
        category=CATEGORY_INVALID_DIMENSION,
        related_object_type=OBJECT_DIMENSION,
        keep_object_ids=[dim_id for dim_id, _reason in report.invalid_dimensions],
    )

    # A composite measure is listed with the shared calculations, in their own
    # category; every other measure under "invalid measure". An alert a
    # composite measure had in the other category is closed.
    measure_alerts: dict[str, list[UUID]] = {
        CATEGORY_INVALID_MEASURE: [],
        CATEGORY_INVALID_SHARED_CALCULATION: [],
    }
    for m_id, reason in report.invalid_measures:
        composite = m_id in report.invalid_composite_measures
        category = CATEGORY_INVALID_SHARED_CALCULATION if composite else CATEGORY_INVALID_MEASURE
        alert = await record_alert(
            db,
            model_id=model_id,
            severity=SEVERITY_WARNING,
            category=category,
            title=(
                f"Composite measure {report.invalid_composite_measures[m_id]!r} "
                "is invalid"
                if composite
                else "Measure is structurally invalid"
            ),
            detail=reason,
            related_object_type=OBJECT_MEASURE,
            related_object_id=m_id,
        )
        measure_alerts[category].append(alert.id)
    # Each open alert should describe the measure's current fault.
    for category, alert_ids in measure_alerts.items():
        await resolve_alerts_except(
            db,
            model_id=model_id,
            category=category,
            related_object_type=OBJECT_MEASURE,
            keep_alert_ids=alert_ids,
        )

    # A shared calculation that is not a composite measure has no row of its
    # own in the model, so its alert is the record: one per faulty
    # calculation, and every other open one of the model is closed.
    calculation_alert_ids: list[UUID] = []
    for fault in report.invalid_shared_calculations:
        alert = await record_alert(
            db,
            model_id=model_id,
            severity=SEVERITY_WARNING,
            category=CATEGORY_INVALID_SHARED_CALCULATION,
            title=f"Shared calculation {fault.name!r} is invalid",
            detail=fault.reason,
            related_object_type=OBJECT_SHARED_CALCULATION,
            related_object_id=fault.recipe_id,
        )
        calculation_alert_ids.append(alert.id)
    await resolve_alerts_except(
        db,
        model_id=model_id,
        category=CATEGORY_INVALID_SHARED_CALCULATION,
        related_object_type=OBJECT_SHARED_CALCULATION,
        keep_alert_ids=calculation_alert_ids,
    )

    for agg_id, reason in report.invalid_aggregates:
        await record_alert(
            db,
            model_id=model_id,
            severity=SEVERITY_WARNING,
            category=CATEGORY_INVALID_AGGREGATE,
            title="Aggregate is structurally invalid",
            detail=reason,
            related_object_type=OBJECT_AGGREGATE,
            related_object_id=agg_id,
        )
    for agg_id in report.newly_valid_aggregates:
        await resolve_alert(
            db,
            model_id=model_id,
            category=CATEGORY_INVALID_AGGREGATE,
            related_object_type=OBJECT_AGGREGATE,
            related_object_id=agg_id,
        )

    if report.fact_group_error:
        await record_alert(
            db,
            model_id=model_id,
            severity=SEVERITY_ERROR,
            category=CATEGORY_INVALID_FACT_GROUP,
            title="Fact group membership is invalid",
            detail=report.fact_group_error,
            related_object_type=OBJECT_MODEL,
            related_object_id=model_id,
        )
    else:
        await resolve_alert(
            db,
            model_id=model_id,
            category=CATEGORY_INVALID_FACT_GROUP,
            related_object_type=OBJECT_MODEL,
            related_object_id=model_id,
        )
