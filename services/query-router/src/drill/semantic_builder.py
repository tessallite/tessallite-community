"""Semantic drill-through builder.

Builds model-level SQL that routes through the query-router's
parse → bind → route → rewrite → execute pipeline.  Every drill
query is a GROUP BY against the model slug, so UDAs, row security,
persona gating, and aggregate routing work automatically.

Hierarchy-aware: when a grouping dimension belongs to a hierarchy
and is not at the leaf level, the drill query aggregates at the
next hierarchy level.  At leaf (or for non-hierarchy dims), the
query aggregates at the leaf grain.

Drill requests use the pinned deployed shape for every definition used
in discovery and SQL generation.
"""
from __future__ import annotations

import types
from dataclasses import dataclass, field
from typing import Any, Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.deploy_resolver_core import coerce_snapshot_field
from shared.drill_limits import DRILL_MAX_ROW_LIMIT
from shared.type_family import resolve_source_scalar_type
from shared.schemas.measure_kinds import default_aggregation, is_time_variant
from shared.semantic.field_compatibility import (
    _field_table_id,
    evaluate_field_compatibility,
)
from shared.semantic.drill_curation import (
    drill_dimension_keeps_rows,
    drill_dimensions_by_column,
    drill_override_cardinality,
    drill_path_keeps_rows,
)
from shared.db.models import (
    Dimension,
    DrillThroughSet,
    HierarchyDefinition,
    HierarchyLevel,
    Join,
    Measure,
    Model,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
)

from sqlglot import expressions as exp

from shared.semantic.sql_nodes import call, fragment, ordered, render
from shared.sqlglot_postgres_functions import postgres_binary_literal

from src.execution.dispatcher import model_result_max_rows
from src.semantic.snapshot_resolver import DeployedShape, deployed_table_connectors, require_deployed_shape

from src.drill.cursor import (
    MAX_ORDER_TERMS,
    CursorOrderTerm,
    CursorValidationError,
    CursorValue,
    DrillCursorSpec,
)
from src.drill.predicate import (
    DrillPredicateError,
    compile_where_expression,
)


class DrillSemanticError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = code


@dataclass
class DrillProjection:
    visible_window_sql: str | None = None
    needs_extra_row: bool = False
    column_types: dict[str, str] = field(default_factory=dict)
    measure_column: str | None = None


@dataclass
class DrillableHierarchy:
    hierarchy_id: UUID
    hierarchy_name: str
    current_level_name: str
    current_level_ordinal: int
    next_level_name: str
    next_level_ordinal: int
    next_level_dimension_id: UUID
    next_level_dimension_name: str
    next_level_dimension_display_name: str


@dataclass
class DrillDimension:
    id: UUID
    name: str
    display_name: str


@dataclass
class HierarchyPathEntry:
    level_name: str
    dimension_name: str
    value: Any



_DEFAULT_LIMIT = 1000
_MAX_LIMIT = DRILL_MAX_ROW_LIMIT


def _clamp_limit(n: int | None) -> int:
    if n is None or n <= 0:
        return _DEFAULT_LIMIT
    return min(n, _MAX_LIMIT)


def _column_node(name: str) -> exp.Column:
    # Escaped identifier quoting via sqlglot (F-019-12): doubles embedded
    # quotes so a crafted column/measure name cannot break out of the
    # quoting. Mirrors the frontend ``quoteIdent``.
    return exp.column(name, quoted=True)


def _cursor_literal(value: CursorValue) -> exp.Expression:
    """Render a verified typed cursor value as a sqlglot expression."""
    if value.kind == "null":
        return exp.Null()
    if value.kind == "bool":
        return exp.Boolean(this=bool(value.value))
    if value.kind in {"int", "decimal", "float"}:
        return exp.Literal.number(str(value.value))
    if value.kind == "bytes":
        return postgres_binary_literal(value.value)
    literal = exp.Literal.string(str(value.value))
    if value.kind == "date":
        return exp.Cast(this=literal, to=exp.DataType.build("DATE"))
    # A zoned value keeps its offset in a zoned type: cast to the plain type,
    # the offset is dropped and the session time zone moves the boundary.
    zoned = value.kind in {"datetime", "time"} and value.value.tzinfo is not None
    if value.kind == "datetime":
        return exp.Cast(
            this=literal, to=exp.DataType.build("TIMESTAMPTZ" if zoned else "TIMESTAMP")
        )
    if value.kind == "time":
        return exp.Cast(
            this=literal, to=exp.DataType.build("TIMETZ" if zoned else "TIME")
        )
    return literal


def _cursor_column(name: str) -> exp.Column:
    return exp.Column(this=exp.Identifier(this=name, quoted=True))


def _keyset_continuation_expression(
    spec: DrillCursorSpec,
    values: Sequence[CursorValue],
) -> exp.Expression:
    """Build a NULLS-LAST lexicographic continuation predicate.

    Every branch fixes the preceding order terms and advances the current
    term. The complete key ends in a projectable unique dimension whenever a
    leaf result can be continued, so no OFFSET-relative position remains to be
    shifted by inserts or deletes before the continuation point.
    """
    branches: list[exp.Expression] = []
    for index, (term, value) in enumerate(zip(spec.order_terms, values)):
        if value.kind == "null":
            # NULLS LAST: no value sorts after NULL at this term. A later term
            # can still advance under the equality-prefix branch below.
            continue
        column = _cursor_column(term.name)
        literal = _cursor_literal(value)
        comparison: exp.Expression
        if term.descending:
            comparison = exp.LT(this=column, expression=literal)
        else:
            comparison = exp.GT(this=column, expression=literal)
        # Explicit NULLS LAST means NULL follows every non-null value.
        # ``exp.or_``/``exp.and_`` parenthesise nested connectors; the bare
        # node constructors render without parentheses, so AND would bind
        # tighter than this OR and admit rows outside the equality prefix.
        comparison = exp.or_(
            comparison,
            exp.Is(this=_cursor_column(term.name), expression=exp.Null()),
        )
        branch = comparison
        for prior_term, prior_value in reversed(
            list(zip(spec.order_terms[:index], values[:index]))
        ):
            if prior_value.kind == "null":
                equality = exp.Is(
                    this=_cursor_column(prior_term.name), expression=exp.Null()
                )
            else:
                equality = exp.EQ(
                    this=_cursor_column(prior_term.name),
                    expression=_cursor_literal(prior_value),
                )
            branch = exp.and_(equality, branch)
        branches.append(branch)

    if not branches:
        return exp.Boolean(this=False)
    combined = branches[0]
    for branch in branches[1:]:
        combined = exp.or_(combined, branch)
    return combined


# Bug-6273: aggregate functions allowed as a drill-through per-column override.
# Only explicit caller choices are validated here. Model-defined aggregations
# are applied by the normal semantic binding and rewrite path.
_DRILL_SUPPORTED_AGGS: frozenset[str] = frozenset({
    "SUM", "COUNT", "COUNT_DISTINCT", "AVG", "MIN", "MAX",
})


def _resolve_drill_agg(override_agg: str | None) -> str | None:
    """Delegate to the model or validate an explicitly selected step-down aggregate."""
    normalized = (override_agg or "").strip().upper()
    if not normalized or normalized == "AS_DEFINED":
        return None
    if normalized not in _DRILL_SUPPORTED_AGGS:
        raise DrillSemanticError(
            "UNSUPPORTED_AGG",
            f"Unsupported drill-through aggregate {override_agg!r}; "
            f"supported: {', '.join(sorted(_DRILL_SUPPORTED_AGGS))}.",
        )
    return normalized


@dataclass
class DrillCuration:
    """Resolved drill-through curation for a measure.

    detail_dim_names / joined_dim_names are model dimension *names* (the only
    thing the semantic binder can resolve in ``FROM "slug"`` SQL); fact_table
    is the physical name of the effective source table for the transparency
    response field.

    The detail columns come from one place, in this order (Bug-11005):

    1. the measure's own drill-through column set;
    2. the model's default drill-through columns;
    3. every attribute of the model that can be listed beside a row of the
       measure's table (``_model_attribute_names``), by name.

    The caller then takes them from the calling persona's own model. No
    hierarchy is consulted to choose them.
    """
    detail_dim_names: list[str]
    joined_dim_names: list[str]
    row_limit_override: int | None
    fact_table: str | None
    # Dimensions over every component of the effective source table's primary
    # key, in canonical schema order. The complete tuple is a guaranteed-unique
    # tie-breaker that makes the leaf ORDER BY a TOTAL order (Bug-8048 R1).
    # Empty when the table has no PK or any PK component is not projectable.
    #
    # 3546 — RESIDUAL: when tiebreaker_dim_names is empty, the leaf ORDER BY
    # orders by the full projection (all detail/joined dims + the measure
    # value). This is NOT a strict total order when two contributing fact rows
    # have identical values across the entire projection. In that case the
    # endpoint returns the first page but refuses to mint a continuation token.
    # cannot be closed within the semantic SQL path because connector-specific
    # pseudo-columns (PostgreSQL ctid, BigQuery _TABLE_SUFFIX, Snowflake
    # METADATA$ROW_ID) are physical identifiers not projectable through the
    # semantic binder's FROM-slug resolution. Mitigations:
    #   (1) Model a PK dimension on the source table — the builder detects
    #       it automatically and the sort becomes total.
    #   (2) Keep the result single-page when no unique key is projectable.
    tiebreaker_dim_names: tuple[str, ...]
    source_join_path: list[str]
    # Explicit defaults/joined columns need the same row-preservation proof
    # as automatic detail columns, after the caller's field surface narrows them.
    configured_dimension_names: tuple[str, ...] = ()
    # Every dimension over each detail column, in declaration order, keyed by
    # the name in ``detail_dim_names``. Under a persona the caller projects the
    # first one its own model contains.
    detail_dim_candidates: dict[str, tuple[str, ...]] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 5262+3971 — Deployed-snapshot metadata resolution
# ---------------------------------------------------------------------------

@dataclass
class _SnapshotMeta:
    """Hydrated drill metadata from a deployed snapshot.

    Provides the same data the builder used to read from live tables, but
    resolved from the immutable snapshot_json so drill SQL aligns with
    what the deployed binder will bind.
    """
    measure_by_id: dict[UUID, Any]
    dimensions_by_name: dict[str, Any]  # name -> dimension-like namespace
    dimensions_by_id: dict[UUID, Any]
    dimensions_by_source_col: dict[UUID, Any]  # source_column_id -> dim
    # source_column_id -> every dimension name over it, in declaration order
    dimension_names_by_source_col: dict[UUID, tuple[str, ...]]
    dimensions_by_uda: dict[UUID, Any]  # user_defined_attribute_id -> dim
    drill_sets_by_measure: dict[UUID, Any]  # measure_id -> drill-set namespace
    columns_by_id: dict[UUID, Any]  # column id -> column namespace
    attributes_by_id: dict[UUID, Any]
    tables_by_id: dict[UUID, Any]  # table id -> table namespace
    joins_by_id: dict[UUID, Any]  # join id -> join namespace (F-019-01 cardinality)
    hierarchy_defs: list[Any]  # hierarchy definition namespaces
    hierarchy_levels: list[Any]  # hierarchy level namespaces
    levels_by_hier: dict[UUID, list[Any]]  # hierarchy_id -> ordered levels
    model_id: UUID
    compatibility_rows: tuple
    shape: DeployedShape
    # The model's default drill-through columns (dimension ids, in order).
    default_drill_dimension_ids: tuple[UUID, ...] = ()


def _drill_metadata(model_id: UUID, shape: DeployedShape) -> _SnapshotMeta:
    """Index the pinned shape for drill curation and hierarchy traversal."""

    measure_by_id = {measure.id: measure for measure in shape.measures}
    dims_by_name = {dimension.name: dimension for dimension in shape.dimensions}
    dims_by_id = {dimension.id: dimension for dimension in shape.dimensions}
    dims_by_src_col: dict[UUID, Any] = {}
    dims_by_uda: dict[UUID, Any] = {}
    for dimension in shape.dimensions:
        col_id = dimension.source_column_id
        if col_id is not None:
            dims_by_src_col[col_id] = dimension
        if dimension.user_defined_attribute_id is not None:
            dims_by_uda[dimension.user_defined_attribute_id] = dimension

    # Drill-through sets
    drill_sets: dict[UUID, Any] = {}
    for ds in shape.drill_through_set_rows:
        ds_mid = coerce_snapshot_field(ds.get("measure_id"), DrillThroughSet, "measure_id")
        if ds_mid is None:
            continue
        drill_sets[ds_mid] = types.SimpleNamespace(
            id=coerce_snapshot_field(ds.get("id"), DrillThroughSet) or UUID(int=0),
            measure_id=ds_mid,
            source_table_id=coerce_snapshot_field(ds.get("source_table_id"), DrillThroughSet, "source_table_id"),
            detail_columns=ds.get("detail_columns"),
            joined_dimension_ids=ds.get("joined_dimension_ids"),
            row_limit_override=ds.get("row_limit_override"),
            source_join_path=ds.get("source_join_path"),
        )

    compatibility_rows = _drill_compatibility_rows(shape)
    _, _, tables, columns, joins, attributes = compatibility_rows
    cols_by_id = {column.id: column for column in columns}
    tables_by_id = {table.id: table for table in tables}
    joins_by_id = {join.id: join for join in joins}

    # Hierarchies
    hier_defs: list[Any] = []
    hier_levels: list[Any] = []
    levels_by_hier: dict[UUID, list[Any]] = {}
    for h in shape.hierarchy_rows:
        hid = coerce_snapshot_field(h.get("id"), HierarchyDefinition)
        if hid is None:
            continue
        hier_defs.append(types.SimpleNamespace(
            id=hid,
            model_id=model_id,
            name=h.get("name", ""),
        ))
        for lvl in sorted(
            h.get("levels", []) or [],
            key=lambda l: int(l.get("ordinal", 0)),
        ):
            lvl_ns = types.SimpleNamespace(
                hierarchy_id=hid,
                ordinal=int(lvl.get("ordinal", 0)),
                name=lvl.get("name", ""),
                key_attribute_id=coerce_snapshot_field(lvl.get("key_attribute_id"), HierarchyLevel, "key_attribute_id"),
                key_attribute_source=lvl.get("key_attribute_source", ""),
            )
            hier_levels.append(lvl_ns)
            levels_by_hier.setdefault(hid, []).append(lvl_ns)

    default_drill = tuple(
        dimension_id
        for dimension_id in (
            coerce_snapshot_field(value, Dimension)
            for value in (
                shape.model_row.get("default_drill_dimension_ids") or []
            )
        )
        if dimension_id is not None
    )

    return _SnapshotMeta(
        measure_by_id=measure_by_id,
        dimensions_by_name=dims_by_name,
        dimensions_by_id=dims_by_id,
        dimensions_by_source_col=dims_by_src_col,
        dimension_names_by_source_col={
            column_id: tuple(dimension.name for dimension in dimensions)
            for column_id, dimensions in drill_dimensions_by_column(shape.dimensions).items()
        },
        dimensions_by_uda=dims_by_uda,
        drill_sets_by_measure=drill_sets,
        columns_by_id=cols_by_id,
        attributes_by_id={attribute.id: attribute for attribute in attributes},
        tables_by_id=tables_by_id,
        joins_by_id=joins_by_id,
        hierarchy_defs=hier_defs,
        hierarchy_levels=hier_levels,
        levels_by_hier=levels_by_hier,
        model_id=model_id,
        compatibility_rows=compatibility_rows,
        shape=shape,
        default_drill_dimension_ids=default_drill,
    )


def _drill_compatibility_rows(shape: DeployedShape):
    from src.api.field_compatibility import _snapshot_rows

    graph = {
        "tables": list(shape.tables_by_id.values()),
        "columns": list(shape.columns_by_id.values()),
        "joins": shape.join_rows,
        "user_defined_attributes": shape.user_defined_attribute_rows,
    }
    return (shape.measures, shape.dimensions, *(_snapshot_rows(graph, key) for key in graph))


async def _drill_inputs(
    db: AsyncSession,
    measure_id: UUID,
    model: Any | None,
) -> tuple[Any, Any, _SnapshotMeta | None]:
    # Serving routes supply the authorized model and use its request pin.
    if model is None:
        live_measure = await db.get(Measure, measure_id)
        if live_measure is None:
            raise DrillSemanticError("MEASURE_NOT_FOUND", "Measure not found")
        model = await db.get(Model, live_measure.model_id)
        if model is None or model.deployed_version_id is None:
            return model, live_measure, None

    shape = await require_deployed_shape(model, db)
    snap = _drill_metadata(model.id, shape)
    measure = snap.measure_by_id.get(measure_id)
    if measure is None:
        raise DrillSemanticError(
            "DRILL_MEASURE_NOT_DEPLOYED", "Measure not found in the deployed model."
        )
    return model, measure, snap


def _snap_dim_names_for_col_ids(
    snap: _SnapshotMeta, col_ids: list[UUID],
) -> list[tuple[str, ...]]:
    """Every dimension name over each detail column (ModelColumn id), in
    declaration order; an empty tuple for a column with no dimension."""
    return [snap.dimension_names_by_source_col.get(cid, ()) for cid in col_ids]


def _snap_dim_names_for_dim_ids(
    snap: _SnapshotMeta, dim_ids: list[UUID],
) -> list[str]:
    """Map joined_dimension_ids to dimension names via snapshot."""
    names = []
    for did in dim_ids:
        dim = snap.dimensions_by_id.get(did)
        if dim is not None and dim.name:
            names.append(dim.name)
    return names


def _snap_effective_source_table(
    snap: _SnapshotMeta, measure: Any, drill_set: Any | None,
) -> Any | None:
    """Resolve effective source table from snapshot."""
    if drill_set is not None and drill_set.source_table_id is not None:
        return snap.tables_by_id.get(drill_set.source_table_id)
    return _snap_intrinsic_source_table(snap, measure)


def _snap_intrinsic_source_table(
    snap: _SnapshotMeta, measure: Any,
) -> Any | None:
    """Resolve the measure's intrinsic source table from snapshot."""
    table_id = _field_table_id(measure, snap.columns_by_id, snap.attributes_by_id)
    return snap.tables_by_id.get(table_id) if table_id is not None else None


def _snap_pk_tiebreaker_dims(
    snap: _SnapshotMeta, fact_table: Any | None,
) -> tuple[str, ...]:
    """Resolve the complete projectable PK tuple from a deployed snapshot."""
    if fact_table is None:
        return ()
    # Column name is the stable schema-level order available in both the live
    # metadata and deployed snapshot. UUID is a deterministic final tie-break.
    pk_columns = sorted(
        (
            c for c in snap.columns_by_id.values()
            if c.model_table_id == fact_table.id and getattr(c, "is_primary_key", False)
        ),
        key=lambda c: (c.column_name, str(c.id)),
    )
    if not pk_columns:
        return ()
    names: list[str] = []
    for column in pk_columns:
        dim = snap.dimensions_by_source_col.get(column.id)
        if dim is None or not dim.name:
            # A prefix of a composite key is not unique. Fail closed to an
            # unstable first page rather than pretending it is a tie-breaker.
            return ()
        names.append(dim.name)
    return tuple(names)


async def _load_curation(
    db: AsyncSession, measure: Any,
    snap: _SnapshotMeta | None = None,
) -> DrillCuration:
    """Resolve the measure's DrillThroughSet into model-name curation.

    5262+3971: when ``snap`` is provided (deployed model), metadata is
    resolved from the snapshot rather than live tables, so the drill SQL
    aligns with what the deployed binder will bind.

    detail_columns (ModelColumn ids) and joined_dimension_ids (Dimension ids)
    are mapped to the model dimension *names* the semantic binder can resolve.
    A detail column with no dimension over it is not projectable through the
    semantic chokepoint and raises ``DRILL_DETAIL_COLUMN_NOT_PROJECTABLE``
    (5261: fail loud rather than silently dropping). The effective source
    table -- the measure's intrinsic table, or the curated override -- supplies
    the ``fact_table`` transparency field and bounds projectable detail dims.
    """
    # --- resolve drill set ---
    if snap is not None:
        drill_set = snap.drill_sets_by_measure.get(measure.id)
    else:
        result = await db.execute(
            select(DrillThroughSet).where(DrillThroughSet.measure_id == measure.id)
        )
        drill_set = result.scalar_one_or_none()

    # --- resolve effective source table ---
    if snap is not None:
        fact_table = _snap_effective_source_table(snap, measure, drill_set)
    else:
        fact_table = await _resolve_effective_source_table(db, measure, drill_set)
    fact_table_name = fact_table.physical_name if fact_table is not None else None

    if drill_set is None:
        if snap is not None:
            tiebreaker = _snap_pk_tiebreaker_dims(snap, fact_table)
        else:
            tiebreaker = await _resolve_pk_tiebreaker_dims(db, measure.model_id, fact_table)
        detail_names, configured = await _default_detail_dim_names(db, measure, fact_table, snap)
        return DrillCuration(
            detail_names, [], None, fact_table_name, tiebreaker, [],
            tuple(detail_names) if configured else (),
        )

    # --- resolve detail columns -> dimension names ---
    detail_dim_names: list[str] = []
    detail_dim_candidates: dict[str, tuple[str, ...]] = {}
    if drill_set.detail_columns:
        col_ids = [UUID(str(c)) for c in drill_set.detail_columns]
        if snap is not None:
            per_column = _snap_dim_names_for_col_ids(snap, col_ids)
        else:
            dim_rows = await db.execute(
                select(Dimension.source_column_id, Dimension.name).where(
                    Dimension.model_id == measure.model_id,
                    Dimension.source_column_id.in_(col_ids),
                ).order_by(Dimension.created_at, Dimension.id)
            )
            names_by_col: dict[UUID, tuple[str, ...]] = {}
            for col_id, name in dim_rows.all():
                if name:
                    names_by_col[col_id] = (*names_by_col.get(col_id, ()), name)
            per_column = [names_by_col.get(cid, ()) for cid in col_ids]
        # One name per column; every other dimension over the same column
        # stays available for the caller's persona to choose from.
        for candidates in per_column:
            if candidates:
                detail_dim_names.append(candidates[0])
                detail_dim_candidates[candidates[0]] = candidates
        # 5261: surface unprojectable detail columns loudly rather than
        # silently dropping them. Counted per column, so a column with
        # several dimensions cannot hide one with none.
        if len(detail_dim_names) < len(col_ids):
            n_dropped = len(col_ids) - len(detail_dim_names)
            raise DrillSemanticError(
                "DRILL_DETAIL_COLUMN_NOT_PROJECTABLE",
                f"{n_dropped} drill-through detail column(s) have no "
                f"dimension and cannot be projected through the semantic "
                f"layer. Create a dimension over each column or remove "
                f"it from the drill-through set.",
            )

    # --- resolve joined dimension names ---
    joined_dim_names: list[str] = []
    if drill_set.joined_dimension_ids:
        dim_ids = [coerce_snapshot_field(d, Dimension) for d in drill_set.joined_dimension_ids]
        if snap is not None:
            joined_dim_names = _snap_dim_names_for_dim_ids(snap, dim_ids)
        else:
            jrows = await db.execute(
                select(Dimension.name).where(
                    Dimension.model_id == measure.model_id,
                    Dimension.id.in_(dim_ids),
                )
            )
            joined_dim_names = [n for n in jrows.scalars().all() if n]

    # --- tiebreaker ---
    if snap is not None:
        tiebreaker = _snap_pk_tiebreaker_dims(snap, fact_table)
    else:
        tiebreaker = await _resolve_pk_tiebreaker_dims(db, measure.model_id, fact_table)

    configured_names = list(joined_dim_names)
    if not detail_dim_names and not joined_dim_names:
        # A set that names no column (a row limit or a source table only)
        # does not define the columns.
        detail_dim_names, configured = await _default_detail_dim_names(
            db, measure, fact_table, snap,
        )
        if configured:
            configured_names.extend(detail_dim_names)

    source_join_path = [str(jid) for jid in (drill_set.source_join_path or [])]

    # --- join-path validation ---
    if drill_set.source_table_id is not None:
        intrinsic_table = (
            _snap_intrinsic_source_table(snap, measure) if snap is not None
            else await _resolve_intrinsic_source_table(db, measure)
        )
        if intrinsic_table is None and source_join_path:
            raise DrillSemanticError(
                "DRILL_INTRINSIC_TABLE_UNRESOLVABLE",
                "The measure's intrinsic source table could not be resolved from "
                "the deployed snapshot. The drill-through source-table override "
                "cannot be verified as non-multiplying. Redeploy the model to "
                "refresh the snapshot, or remove the source-table override.",
            )
        if intrinsic_table is not None and drill_set.source_table_id != intrinsic_table.id:
            if not source_join_path:
                raise DrillSemanticError(
                    "DRILL_JOIN_PATH_REQUIRED",
                    "This drill-through source-table override has no executable join path. "
                    "Choose and save a source join path before drilling.",
                )
            # The intrinsic table supplies the measure value. An expanding
            # path from it repeats that value in the detail rows.
            path_joins = _resolve_path_joins(source_join_path, snap) if snap is not None \
                else await _resolve_path_joins_live(db, measure.model_id, source_join_path)
            # Opus-R1-F2: if the saved join path references stale/garbage IDs
            # that don't resolve, path_joins is shorter than source_join_path.
            # An unresolvable path has unknowable cardinality — fail toward
            # rejection (wrong number is worse than a refused drill).
            if len(path_joins) < len(source_join_path):
                raise DrillSemanticError(
                    "DRILL_JOIN_PATH_UNRESOLVABLE",
                    "The saved source join path references join(s) that no longer "
                    "exist in the deployed model. Redeploy the model or reconfigure "
                    "the drill-through source join path.",
                )
            # Fable-R1-F1: the persisted source_join_path is ordered
            # override→fact (model-service _enumerate_join_paths DFSes from the
            # override to the fact). We need the cardinality FROM the fact
            # (intrinsic) table TOWARD the override, so reverse the path.
            cardinality = drill_override_cardinality(intrinsic_table.id, path_joins)
            if cardinality in ("one-to-many", "mixed"):
                raise DrillSemanticError(
                    "DRILL_EXPANDING_OVERRIDE_MULTIPLIES_MEASURE",
                    "This drill-through uses a finer-grained source table reached "
                    "by a one-to-many join, so the clicked measure value would be "
                    "repeated on every child row and its sum would not reconcile "
                    "with the cell. Add a detail measure on the override table or "
                    "choose a non-expanding source join path.",
                )

    return DrillCuration(
        detail_dim_names=detail_dim_names,
        joined_dim_names=joined_dim_names,
        row_limit_override=drill_set.row_limit_override,
        fact_table=fact_table_name,
        tiebreaker_dim_names=tiebreaker,
        source_join_path=source_join_path,
        configured_dimension_names=tuple(configured_names),
        detail_dim_candidates=detail_dim_candidates,
    )


async def _default_detail_dim_names(
    db: AsyncSession, measure: Any, fact_table: Any | None,
    snap: _SnapshotMeta | None,
) -> tuple[list[str], bool]:
    """Detail columns of a measure that has no column set of its own.

    The model's default drill-through columns when the modeller defined them;
    otherwise every attribute of the model that can be listed beside a row of
    the measure's table (``_model_attribute_names``). Empty when the measure
    has no table of its own. The flag identifies an explicit model default.
    """
    if snap is not None:
        chosen = _snap_dim_names_for_dim_ids(
            snap, list(snap.default_drill_dimension_ids),
        )
        if chosen:
            return chosen, True
    else:
        model = await db.get(Model, measure.model_id)
        default_ids = [
            dimension_id
            for dimension_id in (
                coerce_snapshot_field(value, Dimension)
                for value in (getattr(model, "default_drill_dimension_ids", None) or [])
            )
            if dimension_id is not None
        ]
        if default_ids:
            rows = await db.execute(
                select(Dimension.id, Dimension.name).where(
                    Dimension.model_id == measure.model_id,
                    Dimension.id.in_(default_ids),
                )
            )
            by_id = {row[0]: row[1] for row in rows.all()}
            chosen = [by_id[i] for i in default_ids if by_id.get(i)]
            if chosen:
                return chosen, True
    if fact_table is None:
        return [], False
    return await _model_attribute_names(db, measure, fact_table, snap), False


async def _validate_configured_dimension_paths(
    db: AsyncSession, measure: Any, names: list[str], snap: _SnapshotMeta | None,
) -> None:
    """A curated leaf column must not repeat the measure's value row.

    These are already admitted detail columns, not an authorization surface.
    Use the existing deployed/live metadata and field-table resolution owners.
    """
    if not names:
        return
    from src.api.field_compatibility import _load_field_compatibility_metadata

    _measures, dimensions, _tables, columns, joins, attributes = (
        snap.compatibility_rows if snap is not None else
        await _load_field_compatibility_metadata(measure.model_id, None, db)
    )
    columns_by_id = {column.id: column for column in columns}
    attributes_by_id = {attribute.id: attribute for attribute in attributes}
    dimensions_by_name = {dimension.name: dimension for dimension in dimensions}
    value_table_id = _field_table_id(measure, columns_by_id, attributes_by_id)
    for name in names:
        dimension = dimensions_by_name.get(name)
        if dimension is None or not drill_dimension_keeps_rows(
            dimension, value_table_id, columns_by_id, attributes_by_id, joins,
        ):
            raise DrillSemanticError(
                "DRILL_DIMENSION_MULTIPLIES_MEASURE",
                f"Drill-through column '{name}' cannot be listed beside a row "
                f"of '{measure.name}' without potentially repeating its value. "
                "Choose a column on the measure's table or a unique path of "
                "joins declared many-to-one or one-to-one, so the detail rows "
                "add up to the clicked total.",
            )


async def _model_attribute_names(
    db: AsyncSession, measure: Any, fact_table: Any, snap: _SnapshotMeta | None,
) -> list[str]:
    """Every attribute of the model that can be listed beside a row of the
    measure's table, by name.

    Which dimensions a measure can be combined with is the field-compatibility
    rule's answer (``shared.semantic.field_compatibility``), over the same
    model definition the execute path evaluates it on: the deployed version,
    or the draft rows of a model that was never deployed. That rule leaves out
    a dimension with no join path to the measure, one behind an ambiguous or
    many-to-many path, and one on a column the modeller hid (a modeller who
    wants a hidden field in the detail rows names it in a set). The aggregate
    inventory is not an input.

    A detail row is one row of the measure's table. A dimension whose join
    path from that table can repeat its rows (a one-to-many hop, or a hop
    whose cardinality is not declared) would repeat the measure's value and
    the rows would no longer add up to the cell, so it is not listed.

    No persona is applied here: the caller takes the columns from the calling
    persona's own bound field surface.
    """
    # Imported here: the routes module imports the drill routes.
    from src.api.field_compatibility import _load_field_compatibility_metadata

    measure_id = coerce_snapshot_field(measure.id, Measure)
    measures, dimensions, tables, columns, joins, attributes = (
        snap.compatibility_rows if snap is not None else
        await _load_field_compatibility_metadata(measure.model_id, None, db)
    )
    result = evaluate_field_compatibility(
        model_id=measure.model_id,
        measures=measures,
        dimensions=dimensions,
        tables=tables,
        columns=columns,
        joins=joins,
        user_defined_attributes=attributes,
        selected_measure_ids=[measure_id],
    )
    entry = result.measures.get(measure_id)
    if entry is None:
        return []
    compatible = set(entry.compatible_dimension_ids)
    columns_by_id = {column.id: column for column in columns}
    attributes_by_id = {attribute.id: attribute for attribute in attributes}
    names = {
        dimension.name for dimension in dimensions
        if coerce_snapshot_field(dimension.id, Dimension) in compatible and dimension.name
        and drill_dimension_keeps_rows(dimension, fact_table.id, columns_by_id, attributes_by_id, joins)
    }
    return sorted(names, key=lambda name: (name.casefold(), name))


def validate_drill_join_tree(
    measures: Sequence[Any], columns_by_id: dict[Any, Any],
    attributes_by_id: dict[Any, Any], base_table_id: Any, selected_joins: list[Any],
) -> None:
    """Prove the exact executed tree, after persona binding and dependencies.

    A safe alternative in the model graph is irrelevant: only the edges the
    FROM renderer actually selected can prove one row per measure value.
    Include intermediate/filter/security/population tables as well as outputs.
    """
    table_ids = {base_table_id} | {
        table_id for join in selected_joins
        for table_id in (join.left_table_id, join.right_table_id)
    }
    value_tables = {
        _field_table_id(measure, columns_by_id, attributes_by_id)
        for measure in measures
    }
    if not value_tables or None in value_tables or any(
        not drill_path_keeps_rows(value_table_id, table_id, selected_joins)
        for value_table_id in value_tables for table_id in table_ids
    ):
        raise DrillSemanticError(
            "DRILL_DIMENSION_MULTIPLIES_MEASURE",
            "The selected drill-through joins cannot keep each contributing "
            "measure value once. Choose columns reached by joins declared "
            "many-to-one or one-to-one.",
        )


async def _resolve_effective_source_table(
    db: AsyncSession, measure: Measure, drill_set: DrillThroughSet | None,
) -> ModelTable | None:
    """Effective source table = curated override, else the measure's
    intrinsic source table. Mirrors model-service's resolver so the runtime
    reads the same table the curator validated detail columns against.
    """
    if drill_set is not None and drill_set.source_table_id is not None:
        return await _resolve_model_table(db, measure.model_id, drill_set.source_table_id)
    return await _resolve_intrinsic_source_table(db, measure)


async def _resolve_model_table(
    db: AsyncSession, model_id: UUID, table_id: UUID,
) -> ModelTable | None:
    return (await db.execute(
        select(ModelTable).where(ModelTable.id == table_id, ModelTable.model_id == model_id)
    )).scalar_one_or_none()


async def _resolve_model_column(
    db: AsyncSession, model_id: UUID, column_id: UUID,
) -> ModelColumn | None:
    return (await db.execute(
        select(ModelColumn)
        .join(ModelTable, ModelColumn.model_table_id == ModelTable.id)
        .where(ModelColumn.id == column_id, ModelTable.model_id == model_id)
    )).scalar_one_or_none()


async def _resolve_intrinsic_source_table(
    db: AsyncSession, measure: Measure,
) -> ModelTable | None:
    """Resolve the measure's own physical source table, without curation."""
    table_id = await _measure_value_table_id_live(db, measure)
    return await _resolve_model_table(db, measure.model_id, table_id) if table_id is not None else None


async def _measure_value_table_id_live(db: AsyncSession, measure: Measure) -> UUID | None:
    """Resolve the measure's backing table ID from model-scoped live rows."""
    column_id = getattr(measure, "source_column_id", None)
    if column_id is not None:
        column = await _resolve_model_column(db, measure.model_id, column_id)
        table_id = _field_table_id(measure, {column_id: column}, {})
        if table_id is not None:
            return table_id
    attribute_id = getattr(measure, "user_defined_attribute_id", None)
    if attribute_id is not None:
        attribute = (await db.execute(
            select(UserDefinedAttribute).where(
                UserDefinedAttribute.id == attribute_id,
                UserDefinedAttribute.model_id == measure.model_id,
            )
        )).scalar_one_or_none()
        return _field_table_id(measure, {}, {attribute_id: attribute})
    return None


def _resolve_path_joins(join_ids: list[str], snap: _SnapshotMeta) -> list[Any]:
    """Resolve a saved source_join_path (join id strings) to snapshot joins."""
    out: list[Any] = []
    for jid in join_ids:
        j = coerce_snapshot_field(jid, Join)
        if j is None:
            continue
        join = snap.joins_by_id.get(j)
        if join is not None:
            out.append(join)
    return out


async def _resolve_path_joins_live(
    db: AsyncSession, model_id: UUID, join_ids: list[str],
) -> list[Any]:
    """Resolve a saved source_join_path (join id strings) to live Join rows,
    preserving the saved path order."""
    ids = [coerce_snapshot_field(j, Join) for j in join_ids]
    ids = [j for j in ids if j is not None]
    if not ids:
        return []
    rows = await db.execute(
        select(Join).where(Join.model_id == model_id, Join.id.in_(ids))
    )
    by_id = {j.id: j for j in rows.scalars().all()}
    return [by_id[j] for j in ids if j in by_id]


async def _resolve_pk_tiebreaker_dims(
    db: AsyncSession, model_id: UUID, fact_table: ModelTable | None,
) -> tuple[str, ...]:
    """Resolve every projectable primary-key component for leaf ordering.

    Returns dimension names over every primary-key column of the effective
    source table. Appending the complete tuple to the leaf ORDER BY turns the
    sort into a TOTAL order, so keyset pagination cannot skip or duplicate rows
    on any engine
    (PostgreSQL/BigQuery/Spark/Snowflake/Redshift) regardless of scan order.

    Returns an empty tuple when the source table is unknown, has no primary
    key, or any component lacks a projectable dimension. A composite-key prefix
    is never treated as unique.
    """
    if fact_table is None:
        return ()
    result = await db.execute(
        select(ModelColumn.id, ModelColumn.column_name, Dimension.name)
        .outerjoin(
            Dimension,
            (Dimension.source_column_id == ModelColumn.id)
            & (Dimension.model_id == model_id),
        )
        .where(
            ModelColumn.model_table_id == fact_table.id,
            ModelColumn.is_primary_key.is_(True),
        )
        .order_by(ModelColumn.column_name, ModelColumn.id, Dimension.name)
    )
    rows = result.all()
    if not rows:
        return ()
    names: list[str] = []
    seen_columns: set[UUID] = set()
    for column_id, _column_name, dimension_name in rows:
        if column_id in seen_columns:
            continue
        seen_columns.add(column_id)
        if not dimension_name:
            return ()
        names.append(dimension_name)
    return tuple(names)


def normalize_object_id(value: Any) -> str:
    """Canonical comparison form for a persona allow-list id.

    Bug-6832: a UUID reaches this code as a ``UUID``, as lower-case hex, as
    upper-case hex, or wrapped in braces depending on whether it came from the
    ORM, a deployed snapshot, or a request body. Every allow-list comparison in
    the drill surface goes through this one function so a case variant can never
    make the option catalogue and the executor disagree.
    """
    return str(value).lower().strip("{}")


def filter_drillable_by_persona(
    drillable: Sequence[DrillableHierarchy],
    allowed_hierarchy_ids: set[str] | None,
    *, empty_is_unrestricted: bool = True,
) -> list[DrillableHierarchy]:
    """Narrow a drillable set to the persona's ``included_hierarchy_ids``.

    Bug-6274 / Bug-8560 (audit rows A33/A34): ``/drill-options`` advertises the
    drills and ``build_drill_sql`` selects the one to execute. Both narrow by
    the persona hierarchy allow-list, and they must narrow IDENTICALLY —
    anything the catalogue offers must be executable, and anything the executor
    would accept must be offered. They share this function so the two cannot
    drift; previously each route filtered with its own inline comparison, and
    only one of them normalised the id.

    An empty or absent allow-list imposes no restriction.
    """
    if allowed_hierarchy_ids is None or (not allowed_hierarchy_ids and empty_is_unrestricted):
        return list(drillable)
    allow = {normalize_object_id(h) for h in allowed_hierarchy_ids}
    return [
        h for h in drillable
        if normalize_object_id(h.hierarchy_id) in allow
    ]


async def resolve_drill_options(
    *,
    measure_id: UUID,
    grouping_levels: Sequence[dict[str, Any]],
    db: AsyncSession,
    model: Any | None = None,
    visible_dimension_names: frozenset[str] | None = None,
) -> list[DrillableHierarchy]:
    """Return drillable hierarchies for a set of grouping dimensions."""
    _, measure, snap = await _drill_inputs(db, measure_id, model)

    dim_names = [g["column"] for g in grouping_levels if g.get("column")]
    if not dim_names:
        return []

    dims = await _load_dimensions_by_name(db, measure.model_id, dim_names, snap=snap)
    return await _find_drillable_hierarchies(
        db, measure.model_id, dims, snap=snap, visible_dimension_names=visible_dimension_names,
    )



def bounded_order_columns(order_cols: list[str], tiebreakers: tuple[str, ...]) -> list[str]:
    """The detail-row order key, kept within ``MAX_ORDER_TERMS``.

    A wide projection keeps as many leading columns as fit and always keeps
    the PK-backed tail (``tiebreakers``), which alone makes the order total.
    A key that already fits is returned unchanged.
    """
    if len(order_cols) <= MAX_ORDER_TERMS:
        return list(order_cols)
    tail = [c for c in order_cols if c in tiebreakers]
    head = [c for c in order_cols if c not in tiebreakers]
    return head[: max(MAX_ORDER_TERMS - len(tail), 0)] + tail[:MAX_ORDER_TERMS]


async def build_drill_sql(
    *,
    measure_id: UUID,
    hierarchy_id: UUID | None,
    grouping_levels: Sequence[dict[str, Any]],
    filters: Sequence[dict[str, Any]] | None = None,
    cursor: str | None = None,
    limit: int | None = None,
    db: AsyncSession,
    allowed_hierarchy_ids: set[str] | None = None,
    empty_hierarchy_allowlist_is_unrestricted: bool = True,
    override_agg: str | None = None,
    tenant_id: str = "",
    security_context: dict[str, Any] | None = None,
    request_context: dict[str, Any] | None = None,
    grouping_alternatives: Sequence[Sequence[dict[str, Any]]] | None = None,
    detail_rows: bool = False,
    visible_dimension_names: frozenset[str] | None = None,
    model: Any | None = None,
    projection: DrillProjection | None = None,
) -> tuple[
    str, str, DrillCursorSpec, int, DrillDimension | None, str,
    list[HierarchyPathEntry], list[DrillableHierarchy], str | None, list[str],
]:
    """Build semantic SQL for a drill-through.

    Two products, decided by ``drill_mode``:

    * ``hierarchy`` -- the cell sits on a hierarchy dimension above its leaf,
      so the drill steps down one level and aggregates the measure at the
      next level using the model's definition or an explicit override.
    * ``leaf`` -- the cell is at the bottom of its hierarchy (or on a
      non-hierarchy dimension), so the drill returns the *contributing detail
      rows* behind the cell: the curated detail dimensions (plus any joined
      dimensions), projected without rolling the measure up. This is the
      "which rows made up this number?" product (F-019-02).

    Curation (F-019-01): the measure's DrillThroughSet narrows the leaf
    projection to its detail columns (PII / noise hiding), adds joined
    dimensions, and overrides the page limit. Curation does not change the
    hierarchy step-down product.

    ``filters`` (F-019-03) are additional predicates (active slicers) ANDed
    with the cell coordinates so the drill reconciles with the clicked cell.

    ``detail_rows`` asks for the leaf product whatever hierarchies are
    drillable. No hierarchy is chosen for it (Bug-11005); a caller that wants
    a step down names the hierarchy in ``hierarchy_id``.

    ``visible_dimension_names`` is the dimension surface of the caller's
    persona, from the persona-bound field surface. The detail columns are
    taken from it: a column outside the persona's model is not part of the
    answer. ``None`` when no persona applies.

    When supplied, ``projection`` receives the measure column and the declared
    types of the output and its hierarchy coordinates. The ordinary execute
    bind remains the authority for every field.

    Serving callers use the same request-pinned deployed shape as binding.

    Returns (sql, model_id_str, cursor_spec, effective_limit, drill_dimension,
             drill_mode, hierarchy_path, drillable_hierarchies, fact_table,
             source_join_path).
    """
    model, measure, snap = await _drill_inputs(db, measure_id, model)
    if model is None:
        raise DrillSemanticError("MODEL_NOT_FOUND", "Model not found")

    curation = await _load_curation(db, measure, snap=snap)

    coordinate_levels = list(grouping_levels)
    for alternative in grouping_alternatives or []:
        for coordinate in alternative:
            column = coordinate.get("column")
            if column and not any(level.get("column") == column for level in coordinate_levels):
                coordinate_levels.append({"column": column})
    dim_names = [g["column"] for g in coordinate_levels if g.get("column")]
    dims_by_name = await _load_dimensions_by_name(
        db, measure.model_id, dim_names, snap=snap,
    )

    drillable = await _find_drillable_hierarchies(
        db, measure.model_id, dims_by_name, snap=snap,
        visible_dimension_names=visible_dimension_names,
    )

    # Bug-6274 [SECURITY] / Bug-8560: honour the persona hierarchy allow-list
    # through the SAME function ``/drill-options`` advertises with, so the
    # catalogue and the executor cannot disagree. Filtering happens BEFORE
    # selection so neither an explicit ``hierarchy_id`` nor the single-hierarchy
    # auto-select can step down a hierarchy the persona is not permitted to see.
    # An empty/None allow-list imposes no restriction.
    drillable = filter_drillable_by_persona(drillable, allowed_hierarchy_ids,
        empty_is_unrestricted=empty_hierarchy_allowlist_is_unrestricted)

    drill_target: DrillableHierarchy | None = None
    if detail_rows:
        # The contributing rows were asked for: nothing is stepped down.
        pass
    elif hierarchy_id is not None:
        # Pick the deepest level for this hierarchy — when grouping_levels
        # contain Year+Month from the same hierarchy, we need Month→Day,
        # not Year→Month.
        candidates = [h for h in drillable if h.hierarchy_id == hierarchy_id]
        if not candidates:
            # Bug-6277: an explicit hierarchy_id that is not drillable from the
            # current cell (wrong hierarchy, already at leaf, or filtered out by
            # the persona allow-list) must fail loudly rather than silently
            # falling through to leaf detail mode — which returns a different
            # product than the caller asked for.
            raise DrillSemanticError(
                "HIERARCHY_NOT_DRILLABLE",
                f"Hierarchy {hierarchy_id} is not drillable from the current cell",
            )
        drill_target = max(candidates, key=lambda h: h.current_level_ordinal)
    elif len(drillable) == 1:
        drill_target = drillable[0]

    # Row-limit precedence: explicit request limit > curated override >
    # global default. All clamped to the 10k ceiling.
    # The signed size is the visible window. Only the dispatcher may
    # authorize the extra internal row when this fills the model budget.
    budget = await model_result_max_rows(db, measure.model_id)
    requested = limit if limit is not None else curation.row_limit_override
    effective_limit = min(_clamp_limit(requested), budget)

    # Bug-11559 / Bug-11560: the path holds the coordinates with one value for
    # the whole cell. A coordinate that differs between the selected cells
    # (alternatives) has no single value; it is read from each row instead.
    hierarchy_path = _build_path(grouping_levels, dims_by_name)
    varying_coordinates = [
        level["column"] for level in coordinate_levels[len(grouping_levels):]
        if level.get("column")
    ]

    leaf_tiebreakers: tuple[str, ...] = ()
    if drill_target is not None:
        drill_dim = DrillDimension(
            id=drill_target.next_level_dimension_id,
            name=drill_target.next_level_dimension_name,
            display_name=drill_target.next_level_dimension_display_name,
        )
        drill_mode = "hierarchy"
    else:
        drill_dim = None
        drill_mode = "leaf"

    if drill_target is not None:
        # A grouped measure reference delegates the model calculation to the router.
        agg = _resolve_drill_agg(override_agg)
        measure_column = _column_node(measure.name)
        measure_expr: exp.Expression = measure_column
        if agg:
            aggregate = (
                exp.Count(this=exp.Distinct(expressions=[measure_column]))
                if agg == "COUNT_DISTINCT"
                else call(agg, measure_column)
            )
            measure_expr = exp.alias_(aggregate, exp.to_identifier(measure.name, quoted=True))
        target_dim_name = drill_target.next_level_dimension_name
        select_cols = [
            _column_node(target_dim_name),
            measure_expr,
        ]
        group_by = [_column_node(target_dim_name)]
        order_terms = [CursorOrderTerm(target_dim_name)]
    else:
        # Leaf detail mode (F-019-02): project the contributing rows, NOT a
        # restated aggregate. Projection = curated detail dimensions (else the
        # cell's own grouping dimensions) plus any joined dimensions, and the
        # measure's own value column UN-aggregated so the rows reconcile with
        # the clicked cell (SUM of the projected measure column == cell value).
        # No GROUP BY and no aggregation — these are the contributing fact rows.
        if is_time_variant(measure):
            # A time comparison is an operation on the periods of its base
            # measure: it has no value on a fact row, so it has no detail rows
            # of its own. (A step down to the next level is answered above.)
            base_id = getattr(measure, "variant_of_measure_id", None)
            if base_id is None:
                base = None
            elif snap is not None:
                base = snap.measure_by_id.get(base_id)
            else:
                base = (await db.execute(
                    select(Measure).where(
                        Measure.id == base_id,
                        Measure.model_id == measure.model_id,
                    )
                )).scalar_one_or_none()
            where = (
                f"show the detail rows of '{base.name}'" if base is not None
                else "show the detail rows of its base measure"
            )
            raise DrillSemanticError(
                "DRILL_TIME_COMPARISON_HAS_NO_ROWS",
                f"'{measure.name}' is a time comparison. It is calculated from "
                "the periods of its base measure and has no rows of its own, so "
                "there are no detail rows to list for it. To see the rows behind "
                f"a number, {where} for the period you are interested in.",
            )
        leaf_dims = _resolve_leaf_detail_dimensions(coordinate_levels, curation)
        leaf_dims = [*varying_coordinates, *(n for n in leaf_dims if n not in varying_coordinates)]
        tiebreakers = curation.tiebreaker_dim_names
        if visible_dimension_names is not None:
            # The answer is built from the persona's own model: a detail
            # column that is not in it is not part of the answer. The cell's
            # coordinates are bound by the query itself.
            coordinates = {g["column"] for g in coordinate_levels if g.get("column")}
            configured = bool(leaf_dims)
            leaf_dims = list(dict.fromkeys(
                _visible_detail_name(name, curation, visible_dimension_names, coordinates)
                for name in leaf_dims
            ))
            leaf_dims = [name for name in leaf_dims if name is not None]
            if configured and not leaf_dims:
                raise DrillSemanticError(
                    "DRILL_NO_COLUMN_AVAILABLE",
                    "None of the detail columns of this drill-through is "
                    "available with your current access, so there are no "
                    "detail rows to show. Ask the model owner to add columns "
                    "you can see to the drill-through columns.",
                )
            if any(name not in visible_dimension_names for name in tiebreakers):
                tiebreakers = ()
        await _validate_configured_dimension_paths(
            db, measure,
            [name for name in leaf_dims if name in curation.configured_dimension_names],
            snap,
        )
        # The bare measure name binds to its raw value column (the semantic
        # binder resolves an un-aggregated measure reference to its source
        # column), so it appears once per contributing fact row.
        projected = [*leaf_dims, measure.name]
        # De-duplicate in case the measure column is also a curated detail dim.
        seen: set[str] = set()
        cols: list[str] = []
        for c in projected:
            if c and c not in seen:
                seen.add(c)
                cols.append(c)
        # Bug-1108 + 3546 — TOTAL-ORDER leaf ORDER BY. ``leaf_dims`` are the
        # cell's grouping coordinates, which are CONSTANT for a given cell
        # (e.g. account_type='WALLET'), so ordering by them alone sorts by a
        # constant and scan pages are only stable by accident of the
        # engine's scan order. To make the sort a total order we order by:
        #   1. the full projection (leaf detail dims + joined dims + the
        #      un-aggregated measure value) — every projected attribute breaks
        #      ties, the widest deterministic key reachable through the binder;
        #   2. a PK-backed dimension on the source table when one is
        #      projectable — a guaranteed-unique tail so two fact rows with
        #      identical projected values still get a distinct sort position.
        # Both are dialect-neutral (sqlglot quoting; downstream transpile).
        # 3546 RESIDUAL: when no PK-backed dimension exists, two fact rows
        # with identical values across the full projection share the same
        # sort position. No continuation cursor is minted in that case.
        # Connector pseudo-columns (ctid, ROW_ID) are not projectable through
        # the semantic binder. The modeller can enable continuation by adding
        # a PK dimension to the source table and including it in the detail columns.
        order_cols = list(cols)
        # Curation owns the visible projection. A cursor may use the complete
        # key already present there, never restore an intentionally removed ID.
        leaf_tiebreakers = tuple(tiebreakers) if all(tb in cols for tb in tiebreakers) else ()
        # The order key is bounded (``MAX_ORDER_TERMS``). A wide projection
        # (the fallback lists every attribute that goes with the measure)
        # keeps as many leading columns as fit and always keeps the PK-backed
        # tail, which alone makes the order total. Without such a tail no
        # continuation cursor is minted, as before.
        order_cols = bounded_order_columns(order_cols, leaf_tiebreakers)
        order_terms = [
            CursorOrderTerm(c, descending=(c == measure.name))
            for c in order_cols
        ]
        select_cols = [_column_node(c) for c in cols]
        group_by = []

    cursor_scope = {
        "tenant_id": tenant_id,
        "project_id": (
            str(model.project_id) if getattr(model, "project_id", None) else None
        ),
        "model_id": str(model.id),
        "deployed_version_id": (
            str(model.deployed_version_id) if model.deployed_version_id else None
        ),
        "deploy_epoch": int(getattr(model, "deploy_epoch", 0) or 0),
        "data_epoch": int(getattr(model, "data_epoch", 0) or 0),
        "measure_id": str(measure_id),
        "hierarchy_id": str(hierarchy_id) if hierarchy_id else None,
        "grouping_levels": list(grouping_levels),
        "grouping_alternatives": [list(alternative) for alternative in grouping_alternatives or []],
        "filters": list(filters or []),
        "override_agg": override_agg,
        "detail_rows": bool(detail_rows),
        "page_size": effective_limit,
        "security": security_context or {},
        "request": request_context or {},
    }
    # Hierarchy output is grouped by its only order key, so it is unique at
    # that grain. Leaf output needs a projectable PK-backed tail; without one,
    # returning a continuation token would make a stability promise the model
    # cannot prove.
    cursor_spec = DrillCursorSpec.build(
        scope=cursor_scope,
        order_terms=order_terms,
        stable=(drill_mode == "hierarchy" or bool(leaf_tiebreakers)),
    )
    try:
        cursor_values = cursor_spec.decode(cursor)
    except CursorValidationError as exc:
        raise DrillSemanticError(exc.code, str(exc)) from exc

    # Bug-7285: predicate compilation via sqlglot expression trees (F-019-05).
    # Predicates are composed as sqlglot AST nodes (typed literals, escaped
    # identifiers) and combined as a single expression tree before rendering.
    # The WHERE clause is rendered once from the combined AST; the full SQL
    # is still string-composed (SELECT/GROUP BY/ORDER BY/LIMIT are built
    # separately). Values are escaped typed sqlglot literals, not driver
    # bound parameters — the downstream parse->bind->rewrite pipeline
    # transpiles the canonical postgres SQL to the target dialect via
    # sqlglot, and the source executor handles driver-level execution.
    try:
        coord_expr = compile_where_expression(list(grouping_levels))
        alternatives_expr = None
        # Validate each branch, including those after an unrestricted coordinate.
        branches = [compile_where_expression(alternative) for alternative in grouping_alternatives or []]
        for branch in branches:
            if branch is None:
                alternatives_expr = exp.true()
                break
            alternatives_expr = branch if alternatives_expr is None else exp.or_(alternatives_expr, branch)
        if alternatives_expr is not None:
            coord_expr = exp.and_(coord_expr, alternatives_expr) if coord_expr is not None else alternatives_expr
        filter_expr = compile_where_expression(list(filters or []))
    except DrillPredicateError as exc:
        raise DrillSemanticError(exc.error_code, str(exc)) from exc

    # Combine coordinate and filter predicates with AND.
    where_expr: exp.Expression | None = None
    if coord_expr is not None and filter_expr is not None:
        where_expr = exp.and_(coord_expr, filter_expr)
    elif coord_expr is not None:
        where_expr = coord_expr
    elif filter_expr is not None:
        where_expr = filter_expr

    continuation_expr = None
    if cursor_values is not None:
        continuation_expr = _keyset_continuation_expression(
            cursor_spec, cursor_values
        )
        where_expr = (
            exp.and_(where_expr, continuation_expr)
            if where_expr is not None
            else continuation_expr
        )

    # Build the SELECT from nodes. The WHERE tree keeps the plain PostgreSQL
    # rendering it has always had (an opaque leaf here).
    query = exp.select(*select_cols).from_(exp.Table(this=exp.to_identifier(model.slug, quoted=True)))
    if where_expr:
        query = query.where(fragment(where_expr.sql(dialect="postgres")))
    if group_by:
        query = query.group_by(*group_by)
    # Deterministic ORDER BY (F-019-04): without it, continuation pagination
    # can repeat or skip rows between pages on PostgreSQL / BigQuery / Spark.
    # Bug-5344: in LEAF-detail mode the un-aggregated measure VALUE is sorted
    # DESCENDING so the first page surfaces the biggest contributing rows
    # ("which rows made up this number?"), not the smallest — e.g. a whole first
    # page of 0.00 when many fact rows have a zero measure and the leaf
    # projection is just the bare measure column (no dimensions / no curated
    # detail columns). The detail/grouping dimensions and the PK tiebreaker stay
    # ASC, so the ordering KEY SET is unchanged and the sort is still a total
    # order (Bug-1108) — only the measure's direction flips. (Ordering by a
    # measure value is valid SQL; the antipattern is a measure in GROUP BY,
    # which this builder never emits — GROUP BY is the next-level dimension in
    # hierarchy mode and absent in leaf mode.)
    if order_terms:
        query = query.order_by(*(
            ordered(_column_node(term.name), "DESC" if term.descending else "ASC", nulls_first=False)
            for term in order_terms
        ))
    fetch_limit = effective_limit + 1
    sql = render(query.limit(fetch_limit))

    if projection is not None:
        projection.visible_window_sql = render(query.limit(effective_limit))
        projection.needs_extra_row = effective_limit == budget
        projection.measure_column = measure.name
        from src.api.field_compatibility import _load_field_compatibility_metadata
        from src.semantic.snapshot_resolver import output_type_of_aggregation

        # Reuse the same deployed/draft metadata owner as detail curation.
        # Types follow backing IDs, never names that merely look like dates or
        # numbers, and are available even when execution returns no rows.
        measures, dimensions, _tables, columns, _joins, attributes = (
            snap.compatibility_rows if snap is not None
            else await _load_field_compatibility_metadata(model.id, None, db)
        )
        columns_by_id = {str(c.id): c for c in columns}
        attributes_by_id = {str(a.id): a for a in attributes}
        projected_names = (
            {drill_target.next_level_dimension_name, measure.name}
            if drill_target is not None else set(cols)
        ) | {entry.dimension_name for entry in hierarchy_path}
        table_connectors = None
        for field in [*dimensions, *measures]:
            if field.name not in projected_names:
                continue
            backing = columns_by_id.get(str(getattr(field, "source_column_id", None)))
            attribute = attributes_by_id.get(str(getattr(field, "user_defined_attribute_id", None)))
            declared = (
                getattr(backing, "data_type", None)
                or getattr(attribute, "output_data_type", None)
                or getattr(field, "data_type", None)
            )
            table_id = getattr(backing, "model_table_id", None)
            if table_id and declared and snap is not None:
                if table_connectors is None:
                    table_connectors = await deployed_table_connectors(db, model.project_id, snap.shape)
                declared = resolve_source_scalar_type(str(declared), table_connectors.get(str(table_id)))
            if field.name == measure.name and drill_target is not None:
                output_agg = agg or default_aggregation(measure)
                if output_agg.strip().casefold() not in {"min", "max"} or not declared:
                    declared = output_type_of_aggregation(output_agg)
            if declared:
                projection.column_types[field.name] = str(declared)

    return (
        sql,
        str(measure.model_id),
        cursor_spec,
        effective_limit,
        drill_dim,
        drill_mode,
        hierarchy_path,
        drillable,
        curation.fact_table,
        curation.source_join_path,
    )


def _build_path(
    grouping_levels: Sequence[dict[str, Any]],
    dims_by_name: dict[str, Dimension],
) -> list[HierarchyPathEntry]:
    path = []
    for g in grouping_levels:
        col = g.get("column", "")
        dim = dims_by_name.get(col)
        display = dim.display_name if dim else col
        path.append(HierarchyPathEntry(
            level_name=display or col,
            dimension_name=col,
            value=g.get("value"),
        ))
    return path


def _visible_detail_name(
    name: str,
    curation: DrillCuration,
    visible: frozenset[str],
    coordinates: set[str],
) -> str | None:
    """The detail column's name in the caller's persona model, or None.

    A detail column may carry several dimensions; the first one the persona
    model contains is projected, so declaration order cannot hide a column the
    caller may see.
    """
    if name in coordinates:
        return name
    for candidate in curation.detail_dim_candidates.get(name, (name,)):
        if candidate in visible:
            return candidate
    return None


def _resolve_leaf_detail_dimensions(
    grouping_levels: Sequence[dict[str, Any]],
    curation: DrillCuration,
) -> list[str]:
    """Resolve the leaf-detail projection.

    Curated detail columns (F-019-01) take priority — these are the columns
    the modeller chose to expose, so a column they removed (PII, internal id)
    is genuinely absent from the projection. Joined dimensions are appended.
    The detail columns are the measure's own set, else the model's default
    set, else the attributes of the model that can be listed beside a row of
    the measure's table (``_load_curation``).
    Only a measure with no table of its own (and no set) has none; it shows
    the cell's grouping dimensions. De-duplicates while preserving order.
    """
    if curation.detail_dim_names:
        base = list(curation.detail_dim_names)
    else:
        base = [g["column"] for g in grouping_levels if g.get("column")]
    ordered: list[str] = []
    seen: set[str] = set()
    for name in [*base, *curation.joined_dim_names]:
        if name and name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered


async def _load_dimensions_by_name(
    db: AsyncSession, model_id: UUID, names: list[str],
    snap: _SnapshotMeta | None = None,
) -> dict[str, Any]:
    if not names:
        return {}
    if snap is not None:
        return {n: snap.dimensions_by_name[n]
                for n in names if n in snap.dimensions_by_name}
    result = await db.execute(
        select(Dimension).where(
            Dimension.model_id == model_id,
            Dimension.name.in_(names),
        )
    )
    return {d.name: d for d in result.scalars().all()}


async def _find_drillable_hierarchies(
    db: AsyncSession,
    model_id: UUID,
    dims_by_name: dict[str, Any],
    snap: _SnapshotMeta | None = None,
    visible_dimension_names: frozenset[str] | None = None,
) -> list[DrillableHierarchy]:
    """For each grouping dimension, check if it belongs to a hierarchy
    and has a next level with a corresponding Dimension row."""
    if not dims_by_name:
        return []

    attr_ids: dict[str, UUID] = {}
    for name, dim in dims_by_name.items():
        if visible_dimension_names is not None and name not in visible_dimension_names:
            continue
        if dim.user_defined_attribute_id:
            attr_ids[name] = dim.user_defined_attribute_id
        elif dim.source_column_id:
            attr_ids[name] = dim.source_column_id

    if not attr_ids:
        return []

    all_attr_id_set = set(attr_ids.values())

    if snap is not None:
        # Resolve from snapshot hierarchy data
        levels = [l for l in snap.hierarchy_levels
                  if l.key_attribute_id in all_attr_id_set]
        if not levels:
            return []
        hierarchy_ids = {lvl.hierarchy_id for lvl in levels}
        hierarchies = {h.id: h for h in snap.hierarchy_defs
                       if h.id in hierarchy_ids and h.model_id == model_id}
        levels_by_hier = {hid: snap.levels_by_hier.get(hid, [])
                          for hid in hierarchy_ids}
    else:
        levels_result = await db.execute(
            select(HierarchyLevel).where(
                HierarchyLevel.key_attribute_id.in_(all_attr_id_set)
            )
        )
        levels = list(levels_result.scalars().all())
        if not levels:
            return []

        hierarchy_ids = {lvl.hierarchy_id for lvl in levels}
        hier_result = await db.execute(
            select(HierarchyDefinition).where(
                HierarchyDefinition.id.in_(hierarchy_ids),
                HierarchyDefinition.model_id == model_id,
            )
        )
        hierarchies = {h.id: h for h in hier_result.scalars().all()}

        all_levels_result = await db.execute(
            select(HierarchyLevel).where(
                HierarchyLevel.hierarchy_id.in_(hierarchy_ids)
            ).order_by(HierarchyLevel.ordinal)
        )
        all_levels = list(all_levels_result.scalars().all())
        levels_by_hier: dict[UUID, list] = {}
        for lvl in all_levels:
            levels_by_hier.setdefault(lvl.hierarchy_id, []).append(lvl)

    drillable: list[DrillableHierarchy] = []
    for dim_name, attr_id in attr_ids.items():
        for lvl in levels:
            if lvl.key_attribute_id != attr_id:
                continue
            hier = hierarchies.get(lvl.hierarchy_id)
            if hier is None:
                continue
            siblings = levels_by_hier.get(lvl.hierarchy_id, [])
            next_lvl = next(
                (s for s in siblings if s.ordinal == lvl.ordinal + 1), None
            )
            if next_lvl is None:
                continue
            next_dim = await _resolve_level_dimension(
                db, model_id, next_lvl, snap=snap, visible_dimension_names=visible_dimension_names,
            )
            if next_dim is None:
                continue
            drillable.append(DrillableHierarchy(
                hierarchy_id=hier.id,
                hierarchy_name=hier.name,
                current_level_name=lvl.name,
                current_level_ordinal=lvl.ordinal,
                next_level_name=next_lvl.name,
                next_level_ordinal=next_lvl.ordinal,
                next_level_dimension_id=next_dim.id,
                next_level_dimension_name=next_dim.name,
                next_level_dimension_display_name=next_dim.display_name or next_dim.name,
            ))
    return drillable


async def _resolve_level_dimension(
    db: AsyncSession, model_id: UUID, level: Any,
    snap: _SnapshotMeta | None = None,
    visible_dimension_names: frozenset[str] | None = None,
) -> Any | None:
    """Find the Dimension that corresponds to a hierarchy level."""
    if snap is not None:
        is_uda = level.key_attribute_source == "user_defined_attribute"
        by_attribute = snap.dimensions_by_uda if is_uda else snap.dimensions_by_source_col
        dimension = by_attribute.get(level.key_attribute_id)
        if dimension is None or visible_dimension_names is None or dimension.name in visible_dimension_names:
            return dimension
        key = "user_defined_attribute_id" if is_uda else "source_column_id"
        return next((
            dim for name, dim in snap.dimensions_by_name.items()
            if name in visible_dimension_names and getattr(dim, key) == level.key_attribute_id
        ), None)

    if level.key_attribute_source == "user_defined_attribute":
        result = await db.execute(
            select(Dimension).where(
                Dimension.model_id == model_id,
                Dimension.user_defined_attribute_id == level.key_attribute_id,
            )
        )
        return result.scalar_one_or_none()
    result = await db.execute(
        select(Dimension).where(
            Dimension.model_id == model_id,
            Dimension.source_column_id == level.key_attribute_id,
        )
    )
    return result.scalar_one_or_none()
