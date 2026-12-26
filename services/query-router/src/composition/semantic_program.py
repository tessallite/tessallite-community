"""Prepare pinned semantic-program operands through the ordinary query path.

This module stops at governed ``BoundQuery`` and ``RouteDecision`` objects.
Source execution and parent receipt publication belong to the next composition
stage.  The only semantic authority accepted here is the already-resolved
deployed snapshot; live rows are used only for the existing authorization and
persona checks.
"""
from __future__ import annotations


import asyncio

import dataclasses
import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

import sqlglot
from sqlglot import exp as sqlglot_exp

from shared.auth.middleware import CurrentUser
from shared.aggregate_quantiles import is_quantile_stat_type, quantile_suffix_to_fraction
from shared.auth.project_access import load_authorized_model
from shared.connector_qualify import identifier_node
from shared.postgres_collation import PostgresCollation
from shared.schemas.measure_kinds import default_aggregation
from shared.semantic.sql_nodes import call, number, render
from src.ir.logical_query import (
    BoundQuery,
    DeployedSnapshotUnavailableError,
    LogicalFilter,
    LogicalQuery,
    RouteDecision,
    UnsupportedComposedQueryError,
    raw_query_statement,
)
from src.parsing.sql_parser import parse_sql_to_ir
from src.semantic.snapshot_resolver import (
    DeployedShape,
    SelectedSemanticProgram,
    ensure_deployed_query_execution_supported,
    measure_belongs_to_fact_group,
    output_type_of_aggregation,
    resolve_conformed_binding,
    resolve_deployed_shape,
)
from src.composition.semantic_expression import (
    NumericExpressionError,
    numeric_expression_references,
    validate_numeric_expression,
)
from src.rewrite.bare_aggregate import is_bare_aggregate


_SUPPORTED_AGGREGATIONS = frozenset(
    {"sum", "avg", "min", "max", "count", "count_distinct"}
)


@dataclasses.dataclass(frozen=True, slots=True)
class PreparedSemanticOperand:
    """One distinct, fully governed composition operand."""

    operand_ids: tuple[str, ...]
    model_id: str
    fact_group_id: str
    measure_id: str
    measure_name: str
    aggregation: str
    logical_query: LogicalQuery
    bound: BoundQuery
    decision: RouteDecision | None
    persona: Any | None
    canonical_description: dict[str, Any]
    operand_hash: str
    # Pinned same-grain output keys for a row-aligned program.  Scalar and
    # measure programs leave this empty, preserving their accepted contract.
    alignment: tuple["PreparedSemanticAlignment", ...] = ()
    # A row-aligned child that lacks any requested output key remains prepared
    # for authorization/evidence, but is not routed as a grouped child.  The
    # later alignment runtime represents its entire contribution as NULL.
    non_conformed: bool = False
    unrestricted_population: bool = False
    persona_defaults_applied: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class PreparedSemanticAlignment:
    """One output key resolved from a child's deployed snapshot."""

    conformed_dimension_id: str
    grain_rank: int
    binding_id: str | None
    dimension_id: str | None
    key_column_id: str | None
    key_column_name: str | None
    key_data_type: str
    key_table_id: str | None
    compatibility: str
    model_id: str | None
    fact_group_id: str | None
    dimension_name: str | None
    semantic_key: str
    is_conformed: bool = True


@dataclasses.dataclass(frozen=True, slots=True)
class PreparedCombineReference:
    """One original combine reference mapped to a prepared operand index."""

    operand_id: str
    measure_id: str
    prepared_operand_index: int


@dataclasses.dataclass(frozen=True, slots=True)
class ParentProjection:
    """One parent SELECT item: declared field plus caller-visible label.

    ``canonical`` is the pinned dimension/output name used internally for
    alignment and receipts. ``public_label`` is the caller-facing column name
    (``AS`` alias when present, otherwise the canonical name). Order matches
    the parent SELECT list (Phase 3 review H3 / F6).
    """

    canonical: str
    public_label: str


@dataclasses.dataclass(frozen=True, slots=True)
class PreparedSemanticProgram:
    """Pinned declaration plus distinct operands and expression references."""

    selected: SelectedSemanticProgram
    operands: tuple[PreparedSemanticOperand, ...]
    combine_refs: tuple[PreparedCombineReference, ...]
    combine_operator: str
    output_alignment: tuple[PreparedSemanticAlignment, ...] = ()
    # The ordinary parent selector may choose a declared output order.  Empty
    # preserves the existing declaration order for neutral/legacy callers.
    requested_output_columns: tuple[str, ...] = ()
    parent_order_by: tuple[tuple[str, str], ...] = ()
    # Composition retains NULL placement independently of the ordinary parser's
    # name/direction IR, whose lossless source fallback remains unchanged.
    parent_nulls_first: tuple[bool | None, ...] = ()
    # A numeric COALESCE fallback applies to the completed output, never a child.
    parent_order_coalesce: tuple[str | None, ...] = ()
    # SELECT-order public projection (empty = response uses runtime columns).
    parent_projections: tuple[ParentProjection, ...] = ()
    # Complete declared correspondence for filters, independently of the
    # selected output grain. This is semantic metadata, never authorization.
    filter_alignment: tuple[PreparedSemanticAlignment, ...] = ()
    result_stage: Any | None = None
    # This request's proven runtime collation for each text alignment key.
    key_comparisons: tuple[PostgresCollation | None, ...] = ()


@dataclasses.dataclass(slots=True)
class _AuthorizedOperand:
    """Child context after model and current-persona gates have passed."""

    operand_ids: list[str]
    model_id: str
    fact_group_id: str
    measure_id: str
    measure_name: str
    aggregation: str
    child_model: Any
    child_body: Any | None
    child_logical: LogicalQuery | None
    child_persona: Any | None
    alignment: tuple[PreparedSemanticAlignment | None, ...]
    non_conformed: bool = False
    filter_alignment: tuple[PreparedSemanticAlignment, ...] = ()


def _refuse(detail: str) -> UnsupportedComposedQueryError:
    return UnsupportedComposedQueryError(
        f"The combined answer cannot be prepared: {detail}"
    )


def _uuid_text(value: Any, *, label: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise _refuse(f"{label} is not a valid stable UUID") from exc


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _canonical_id_or_text(value: Any) -> str:
    """Canonicalize UUID-shaped snapshot ids while preserving legacy text ids."""
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        return str(value)


def _canonical_operand_sql(
    *,
    model_slug: str,
    measure_name: str,
    aggregation: str,
    alignment: tuple[PreparedSemanticAlignment, ...] = (),
    output_alignment: tuple[PreparedSemanticAlignment, ...] = (),
) -> str:
    """Build a bounded child query from pinned semantic names.

    Row-aligned keys are emitted through semantic Dimension names that were
    already resolved by stable snapshot IDs.  The ordinary binder therefore
    remains the authority that rewrites each name to its governed physical
    source expression; this helper never emits a cross-fact query.
    """
    model_table = sqlglot_exp.Table(this=identifier_node(model_slug))
    measure_column = sqlglot_exp.Column(this=identifier_node(measure_name))
    if aggregation == "count_distinct":
        expression = sqlglot_exp.Count(this=sqlglot_exp.Distinct(expressions=[measure_column]))
    elif is_quantile_stat_type(aggregation):
        # A median or percentile measure is asked for in the form a client
        # writes; "P50(x)" is not an aggregate the router knows.
        fraction = quantile_suffix_to_fraction(aggregation)
        expression = sqlglot_exp.WithinGroup(
            this=sqlglot_exp.PercentileCont(this=number(fraction)),
            expression=sqlglot_exp.Order(expressions=[sqlglot_exp.Ordered(this=measure_column)]),
        )
    else:
        expression = call(aggregation.upper(), measure_column)
    value = sqlglot_exp.alias_(expression, identifier_node("__tessallite_operand_value"))
    if not output_alignment:
        return render(sqlglot_exp.select(value).from_(model_table))
    by_spec = {
        (item.conformed_dimension_id, item.grain_rank): item
        for item in alignment
        if item.is_conformed
    }
    projections: list[sqlglot_exp.Expression] = []
    group_expressions: list[sqlglot_exp.Expression] = []
    for index, output_key in enumerate(output_alignment):
        child_key = by_spec.get(
            (output_key.conformed_dimension_id, output_key.grain_rank)
        )
        if child_key is None or not child_key.dimension_name:
            raise _refuse(
                "a grouped child is missing a requested conformed alignment key"
            )
        key_expression = sqlglot_exp.Column(this=identifier_node(child_key.dimension_name))
        group_expressions.append(key_expression)
        # Keep the child dimension projection as a bare semantic column.  An
        # alias here makes the ordinary binder classify the otherwise simple
        # column as passthrough, which prevents the normal source rewriter from
        # proving RLS ownership for a selected fact group.  The workarea uses
        # its own stable alignment-column names; that rename belongs at the
        # evidence/staging boundary, after governed source execution.
        projections.append(key_expression.copy())
    projections.append(value)
    query = sqlglot_exp.select(*projections).from_(model_table)
    if group_expressions:
        query = query.group_by(*group_expressions)
    return render(query)


def _measure_from_shape(shape: DeployedShape, measure_id: str) -> Any:
    matches = [
        measure
        for measure in shape.measures
        if _canonical_id_or_text(getattr(measure, "id", "")) == measure_id
    ]
    if len(matches) != 1:
        raise _refuse(
            f"pinned measure {measure_id} is missing or duplicated in its deployed snapshot"
        )
    return matches[0]


def _fact_group_in_shape(shape: DeployedShape, fact_group_id: str) -> bool:
    return any(
        isinstance(group, dict)
        and _canonical_id_or_text(group.get("id")) == fact_group_id
        for group in shape.fact_groups
    )


def _alignment_specs(program: dict[str, Any], *, allow_empty: bool = False) -> tuple[tuple[str, int], ...]:
    """Return the output alignment in its pinned declaration order."""
    output = program.get("output")
    alignment = output.get("alignment") if isinstance(output, dict) else None
    if not isinstance(alignment, list) or (not alignment and not allow_empty):
        raise _refuse("row-aligned output requires a non-empty alignment")
    specs: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for index, declaration in enumerate(alignment):
        if not isinstance(declaration, dict):
            raise _refuse(f"output alignment {index} is malformed")
        conformed_id = _uuid_text(
            declaration.get("conformed_dimension_id"),
            label=f"output alignment {index} conformed_dimension_id",
        )
        grain_rank = declaration.get("grain_rank")
        if isinstance(grain_rank, bool) or not isinstance(grain_rank, int) or grain_rank < 0:
            raise _refuse(f"output alignment {index} grain_rank is invalid")
        spec = (conformed_id, grain_rank)
        if spec in seen:
            raise _refuse("output alignment dimensions must be unique")
        seen.add(spec)
        specs.append(spec)
    return tuple(specs)


def _declared_alignment_key(
    operand: dict[str, Any],
    *,
    alignment_specs: tuple[tuple[str, int], ...],
) -> tuple[tuple[str, int, str | None], ...]:
    """Build a dedupe key in output-alignment declaration order."""
    bindings = operand.get("dimension_bindings", [])
    if not isinstance(bindings, list):
        raise _refuse("operand dimension_bindings must be a list")
    result: list[tuple[str, int, str | None]] = []
    requested_specs = set(alignment_specs)
    seen: set[tuple[str, int]] = set()
    for index, binding in enumerate(bindings):
        if not isinstance(binding, dict):
            raise _refuse(f"operand dimension binding {index} is malformed")
        conformed_id = _uuid_text(
            binding.get("conformed_dimension_id"),
            label=f"operand dimension binding {index} conformed_dimension_id",
        )
        binding_id = _uuid_text(
            binding.get("binding_id"),
            label=f"operand dimension binding {index} binding_id",
        )
        grain_rank = binding.get("grain_rank")
        if isinstance(grain_rank, bool) or not isinstance(grain_rank, int) or grain_rank < 0:
            raise _refuse(f"operand dimension binding {index} grain_rank is invalid")
        key = (conformed_id, grain_rank)
        if key in seen:
            raise _refuse("operand dimension bindings must be unique by dimension and grain")
        if key not in requested_specs:
            raise _refuse(
                f"operand dimension binding {binding_id} is outside output alignment"
            )
        seen.add(key)
        result.append((conformed_id, grain_rank, binding_id))
    bindings_by_spec = {
        (conformed_id, grain_rank): binding_id
        for conformed_id, grain_rank, binding_id in result
    }
    return tuple(
        (conformed_id, grain_rank, bindings_by_spec.get((conformed_id, grain_rank)))
        for conformed_id, grain_rank in alignment_specs
    )


def _resolve_operand_alignment(
    shape: DeployedShape,
    *,
    model_id: str,
    fact_group_id: str,
    operand: dict[str, Any],
    alignment_specs: tuple[tuple[str, int], ...],
) -> tuple[PreparedSemanticAlignment | None, ...]:
    """Resolve one operand's exact bindings from its deployed snapshot.

    A child may omit an output alignment dimension.  That is a valid
    non-conformed operand and is represented by ``None`` for this preparation
    unit; the later alignment runtime will represent its whole contribution as
    NULL. Every binding that is present is proved by the shared snapshot
    resolver.
    """
    declared_bindings = operand.get("dimension_bindings", [])
    if not isinstance(declared_bindings, list):
        raise _refuse("operand dimension_bindings must be a list")
    by_spec: dict[tuple[str, int], dict[str, Any]] = {}
    requested_specs = set(alignment_specs)
    for index, declaration in enumerate(declared_bindings):
        if not isinstance(declaration, dict):
            raise _refuse(f"operand dimension binding {index} is malformed")
        conformed_id = _uuid_text(
            declaration.get("conformed_dimension_id"),
            label=f"operand dimension binding {index} conformed_dimension_id",
        )
        binding_id = _uuid_text(
            declaration.get("binding_id"),
            label=f"operand dimension binding {index} binding_id",
        )
        grain_rank = declaration.get("grain_rank")
        if isinstance(grain_rank, bool) or not isinstance(grain_rank, int) or grain_rank < 0:
            raise _refuse(f"operand dimension binding {index} grain_rank is invalid")
        spec = (conformed_id, grain_rank)
        if spec in by_spec:
            raise _refuse("operand dimension bindings must be unique by dimension and grain")
        if spec not in requested_specs:
            raise _refuse(
                f"operand dimension binding {binding_id} is outside output alignment"
            )
        by_spec[spec] = {"binding_id": binding_id}

    resolved: list[PreparedSemanticAlignment | None] = []
    for conformed_id, grain_rank in alignment_specs:
        declaration = by_spec.get((conformed_id, grain_rank))
        if declaration is None:
            resolved.append(None)
            continue
        binding_id = declaration["binding_id"]
        if (binding_id == conformed_id and grain_rank == 0
                and conformed_id in shape.dimensions_by_id):
            from src.semantic.group_dimensions import resolve_neutral_binding

            binding = resolve_neutral_binding(
                shape, model_id=model_id, fact_group_id=fact_group_id,
                dimension_id=conformed_id,
            )
        else:
            binding = resolve_conformed_binding(
                shape=shape,
                model_id=model_id,
                fact_group_id=fact_group_id,
                conformed_dimension_id=conformed_id,
                binding_id=binding_id,
                grain_rank=grain_rank,
                model_label=model_id,
            )
        resolved.append(
            PreparedSemanticAlignment(
                conformed_dimension_id=binding.conformed_dimension_id,
                grain_rank=binding.grain_rank,
                binding_id=binding.binding_id,
                dimension_id=binding.dimension_id,
                key_column_id=binding.key_column_id,
                key_column_name=binding.key_column_name,
                key_data_type=binding.key_data_type,
                key_table_id=binding.key_table_id,
                compatibility=binding.compatibility,
                model_id=binding.model_id,
                fact_group_id=binding.fact_group_id,
                dimension_name=binding.dimension_name,
                semantic_key=binding.semantic_key,
            )
        )
    return tuple(resolved)


def _is_neutral_parent(parent: LogicalQuery) -> bool:
    select_expressions = getattr(parent, "select_expressions", None) or []
    return (
        len(select_expressions) == 1
        and getattr(select_expressions[0], "classification", None) == "literal"
    )


def _validate_parent_request_shape(
    parent: LogicalQuery,
    *,
    selected: SelectedSemanticProgram,
    output_shape: str | None,
    result_stage: bool = False,
) -> None:
    """Reject unsupported parent decorations before any child preparation."""
    if output_shape == "row_aligned" and not result_stage and getattr(parent, "has_unresolvable_order", False):
        _parent_ordering(parent)
    for expression in getattr(parent, "select_expressions", None) or []:
        raw = getattr(expression, "raw_text", None)
        if not isinstance(raw, str):
            continue
        try:
            node = sqlglot.parse_one(f"SELECT {raw}", read="postgres")
        except sqlglot.errors.ParseError:
            continue  # The ordinary parent-shape checks reject unsupported expressions.
        if any(
            isinstance(aggregate.this, sqlglot_exp.Distinct)
            and not isinstance(aggregate, sqlglot_exp.Count)
            for aggregate in node.find_all(sqlglot_exp.AggFunc)
        ):
            raise _refuse(
                "aggregate DISTINCT other than COUNT DISTINCT is not supported "
                "for measures combined across fact groups or models"
            )
    unsupported = (
        bool(getattr(parent, "measure_filters", None)) and not result_stage,
        bool(getattr(parent, "grouping_sets", None)),
        bool(getattr(parent, "has_complex_sql", False)),
        bool(getattr(parent, "has_window_functions", False)),
        bool(getattr(parent, "has_function_grain", False)),
        bool(getattr(parent, "has_distinct", False)),
        bool(getattr(parent, "having_raw", None)) and not result_stage,
        bool(getattr(parent, "having_columns", None)) and not result_stage,
        bool(getattr(parent, "has_unresolvable_where", False)),
        bool(getattr(parent, "has_unresolvable_order", False))
        and not result_stage and output_shape != "row_aligned",
        bool(getattr(parent, "select_star", False)),
    )
    if any(unsupported):
        raise UnsupportedComposedQueryError(
            "A question across fact groups supports filters joined by AND, grouping by "
            "fields, ordering and one calculated column. It does not support OR between "
            "filters, DISTINCT, ranking or window functions, subtotals, an expression "
            "as a grouping field or SELECT *."
        )
    if _is_neutral_parent(parent) and not any(
        (
            parent.requested_measures,
            parent.requested_dimensions,
            parent.filters,
            parent.grain,
            parent.order_by,
            getattr(parent, "from_tables", None),
        )
    ):
        return
    if output_shape != "row_aligned" and not _is_ordinary_composite_total(parent, selected):
        if (getattr(selected, "declaration", None) or {}).get("ordinary_derived"):
            raise _refuse(
                "a composite measure must be selected on its own as a plain "
                "aggregate, for example SUM(margin) AS margin; arithmetic, "
                "functions and extra columns around it are not supported"
            )
        raise _refuse(
            "ordinary parent requests require a neutral literal parent projection "
            "or row-aligned output"
        )
    from_tables = getattr(parent, "from_tables", None) or []
    model_slug = getattr(getattr(selected, "model", None), "slug", None)
    if (
        not isinstance(model_slug, str)
        or len(from_tables) != 1
        or not isinstance(from_tables[0], str)
        or from_tables[0].strip().strip('"`').casefold() != model_slug.strip().casefold()
    ):
        raise _refuse("the parent FROM clause must name only the selected model")


def _is_bare_aggregate(expression: Any) -> bool:
    """True when a SELECT item is exactly ``AGG(column)``, optionally aliased.

    The parser classifies ``SUM(m) * 100``, ``ROUND(SUM(m), 2)`` and
    ``COALESCE(SUM(m), 0)`` as ``analytical`` with the same inner column as
    ``SUM(m)``. A composite parent returns each declared output as computed, so
    any wrapper around it would be silently dropped (Bug-10383).
    """
    raw = getattr(expression, "raw_text", None)
    if getattr(expression, "classification", None) != "analytical" or not isinstance(raw, str):
        return False
    return is_bare_aggregate(raw, require_column=True)


def _is_ordinary_composite_total(parent: LogicalQuery, selected: SelectedSemanticProgram) -> bool:
    """Lane 4: an ordinary request for one composite measure's unfiltered total.

    The resolver derived this program from the request itself
    (``resolve_ordinary_composite_measure_program``), so the only requested
    field is the program's one output column, selected as a bare aggregate.
    """
    declaration = getattr(selected, "declaration", None) or {}
    program = getattr(selected, "semantic_program", None) or {}
    columns = (program.get("output") or {}).get("columns") or []
    output_name = str(columns[0].get("name", "")).strip().casefold() if len(columns) == 1 else None
    requested = [str(name).strip().casefold() for name in (parent.requested_measures or [])]
    expressions = getattr(parent, "select_expressions", None) or []
    return (
        bool(declaration.get("ordinary_derived"))
        and program.get("kind") == "composite_measure"
        and output_name is not None
        and requested == [output_name]
        and len(expressions) == 1
        and _is_bare_aggregate(expressions[0])
        and str(getattr(expressions[0], "agg_function", "") or "").casefold() == "sum"
        and str(getattr(expressions[0], "inner_column", "") or "").strip().casefold() == output_name
        and not parent.requested_dimensions
        and not parent.filters
        and not parent.grain
    )


def _parent_field_name(expression: Any) -> str | None:
    alias = getattr(expression, "alias", None)
    if isinstance(alias, str) and alias.strip():
        return alias.strip()
    inner_column = getattr(expression, "inner_column", None)
    if isinstance(inner_column, str) and inner_column.strip():
        return inner_column.strip()
    return None


def _declared_output_columns(program: Mapping[str, Any]) -> list[dict[str, Any]]:
    output = program.get("output")
    columns = output.get("columns") if isinstance(output, Mapping) else None
    if not isinstance(columns, list) or not columns:
        raise _refuse("the pinned output declaration has no output columns")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, column in enumerate(columns):
        if not isinstance(column, Mapping):
            raise _refuse(f"output column {index} is malformed")
        name = column.get("name")
        if not isinstance(name, str) or not name.strip() or "\x00" in name:
            raise _refuse(f"output column {index} has an invalid name")
        key = name.strip().casefold()
        if key in seen:
            raise _refuse("pinned output column names must be unique")
        seen.add(key)
        result.append(dict(column))
    return result


def _validate_parent_row_request(
    parent: LogicalQuery,
    *,
    program: Mapping[str, Any],
    output_alignment: tuple[PreparedSemanticAlignment, ...],
    ordinary: bool = False,
) -> tuple[tuple[str, ...], tuple[ParentProjection, ...]]:
    """Validate an ordinary parent against the pinned declared alignment.

    The deployed program may declare a finer common grain than this request
    needs.  A non-empty subset is ordinary OLAP roll-up: every child is grouped
    by the requested keys and PostgreSQL aligns those already-aggregated rows.
    """
    if _is_neutral_parent(parent) and not any(
        (
            parent.requested_measures,
            parent.requested_dimensions,
            parent.filters,
            parent.grain,
            parent.order_by,
            getattr(parent, "from_tables", None),
        )
    ):
        declared = tuple(
            column["name"].strip()
            for column in _declared_output_columns(program)
        )
        # Neutral SELECT (e.g. SELECT 1 + program id) still returns the full
        # row-aligned surface: pinned alignment keys, then declared outputs.
        # Projecting measures alone would drop shared grain columns from the
        # HTTP response (Phase 3 gate regression after H3/F6).
        alignment_names = tuple(
            str(item.semantic_key).strip()
            for item in output_alignment
            if getattr(item, "semantic_key", None)
        )
        public_schema = alignment_names + declared
        return declared, tuple(
            ParentProjection(canonical=name, public_label=name)
            for name in public_schema
        )
    alignment_names = tuple(item.semantic_key for item in output_alignment)
    alignment_keys = [name.casefold() for name in alignment_names]
    dimensions = [str(name).strip() for name in (parent.requested_dimensions or [])]
    grain = [str(name).strip() for name in (parent.grain or [])]
    dimension_keys = {name.casefold() for name in dimensions}
    grain_keys = {name.casefold() for name in grain}
    # Bug-10335: no dimensions at all is the roll-up to zero keys, a grand total:
    # each child returns its one total row and the rows are combined into one.
    if (
        len(dimensions) != len(set(name.casefold() for name in dimensions))
        or len(grain) != len(set(name.casefold() for name in grain))
        or dimension_keys != grain_keys
        or not dimension_keys.issubset(alignment_keys)
    ):
        raise _refuse(
            "the parent dimensions and GROUP BY must match a subset of "
            "the pinned alignment"
        )
    declarations = _declared_output_columns(program)
    declaration_by_name = {
        column["name"].strip().casefold(): column for column in declarations
    }
    expressions = getattr(parent, "select_expressions", None) or []
    expected_dimension_keys = dimension_keys
    accepted_field_keys = expected_dimension_keys | set(declaration_by_name)

    def _semantic_field_name(expression: Any) -> str | None:
        """Resolve the declared field a parent projection reads.

        ``inner_column`` is the semantic identity when it names a pinned
        dimension or output. An ``AS`` alias may differ (client presentation)
        without changing which declared field is read. When ``inner_column`` is
        absent, the alias alone may name the declared field.
        """
        inner_column = getattr(expression, "inner_column", None)
        alias = getattr(expression, "alias", None)
        inner = (
            inner_column.strip()
            if isinstance(inner_column, str) and inner_column.strip()
            else None
        )
        alias_name = (
            alias.strip()
            if isinstance(alias, str) and alias.strip()
            else None
        )
        if inner is not None:
            if inner.casefold() not in accepted_field_keys:
                return None
            # If the alias also names a *different* declared field, refuse —
            # that would be an ambiguous remap, not a cosmetic label.
            if (
                alias_name is not None
                and alias_name.casefold() in accepted_field_keys
                and alias_name.casefold() != inner.casefold()
            ):
                return None
            return inner
        if alias_name is not None and alias_name.casefold() in accepted_field_keys:
            return alias_name
        return None

    expression_names = [_semantic_field_name(expression) for expression in expressions]
    if any(name is None for name in expression_names):
        raise _refuse(
            "every parent projection must read a declared dimension or output"
        )
    names = [str(name).strip() for name in expression_names if name is not None]
    if len(names) != len(set(name.casefold() for name in names)):
        raise _refuse("parent projection names must be unique")
    projected_dimensions = [
        name.casefold() for name in names if name.casefold() in expected_dimension_keys
    ]
    projected_outputs = [name for name in names if name.casefold() in declaration_by_name]
    if set(projected_dimensions) != expected_dimension_keys or len(projected_dimensions) != len(dimensions):
        raise _refuse("parent projections must include exactly the pinned dimensions")
    if len(projected_outputs) != len(declarations) or set(
        name.casefold() for name in projected_outputs
    ) != set(declaration_by_name):
        raise _refuse("parent projections must include exactly the declared outputs")
    # Order may follow the SELECT list; only the measure *set* must match.
    requested_measure_keys = [
        str(name).strip().casefold()
        for name in (parent.requested_measures or [])
        if isinstance(name, str) and str(name).strip()
    ]
    if (
        len(requested_measure_keys) != len(projected_outputs)
        or set(requested_measure_keys)
        != {name.casefold() for name in projected_outputs}
    ):
        raise _refuse("parent aggregate outputs must match declared output columns")
    for expression, name in zip(expressions, names, strict=True):
        if name.casefold() in expected_dimension_keys:
            try:
                node = sqlglot.parse_one(
                    f"SELECT {expression.raw_text}", read="postgres"
                ).expressions[0]
            except (sqlglot.errors.ParseError, AttributeError, IndexError) as exc:
                raise _refuse("parent dimensions must be plain columns, optionally aliased") from exc
            if isinstance(node, sqlglot_exp.Alias):
                node = node.this
            if not isinstance(node, sqlglot_exp.Column):
                raise _refuse(
                    "parent dimensions must be plain columns, optionally aliased; "
                    "expressions over composed dimensions are not supported"
                )
            continue
        if name.casefold() not in declaration_by_name:
            raise _refuse(f"parent output {name!r} is not declared by the program")
        if not _is_bare_aggregate(expression):
            raise _refuse(
                "declared parent outputs must be plain aggregates; arithmetic, "
                "functions and CASE around a composed output are not supported"
            )
        requested_agg = str(getattr(expression, "agg_function", "") or "").casefold()
        # An ordinary drill-across runs each child at the requested grain with the
        # caller's own aggregation (T20-DEEP-AUDIT F03); a published program's
        # operands fix their aggregation, so its parent only re-reads them (SUM).
        if ordinary:
            if requested_agg not in _SUPPORTED_AGGREGATIONS:
                raise _refuse(f"aggregation {requested_agg!r} is not supported across fact groups")
            if declaration_by_name[name.casefold()].get("source") is None and requested_agg != "sum":
                raise _refuse(
                    "calculated composite outputs must be read with SUM; "
                    "other outer aggregations are not supported"
                )
        elif requested_agg != "sum":
            raise _refuse(
                "parent output aggregate must be SUM for exact-grain composition"
            )
    for item in parent.filters or []:
        name = getattr(item, "dimension_name", None)
        if not isinstance(name, str) or name.strip().casefold() not in alignment_keys:
            raise _refuse("parent filters must reference pinned alignment dimensions")
    accepted_names = expected_dimension_keys | set(declaration_by_name)
    order_aliases = _order_by_aliases(parent)
    for name, direction, _nulls_first, _empty_value in _parent_ordering(parent):
        if not isinstance(name, str) or order_aliases.get(
            name.strip().casefold(), name.strip().casefold()
        ) not in accepted_names:
            raise _refuse("parent ordering must reference declared output names")
        if str(direction).casefold() not in {"asc", "desc"}:
            raise _refuse("parent ordering direction is unsupported")

    projections: list[ParentProjection] = []
    for expression, canonical in zip(expressions, names, strict=True):
        alias = getattr(expression, "alias", None)
        public = (
            alias.strip()
            if isinstance(alias, str) and alias.strip()
            else canonical
        )
        projections.append(
            ParentProjection(canonical=canonical, public_label=public)
        )
    # Uniqueness of public labels (caller-visible schema).
    if len(projections) != len(
        {item.public_label.casefold() for item in projections}
    ):
        raise _refuse("parent projection names must be unique")
    return tuple(projected_outputs), tuple(projections)


def _requested_output_alignment(
    parent: LogicalQuery,
    *,
    declared_alignment: tuple[PreparedSemanticAlignment, ...],
) -> tuple[PreparedSemanticAlignment, ...]:
    """Select the declared keys needed by this ordinary parent request."""
    if _is_neutral_parent(parent) and not any(
        (
            parent.requested_measures,
            parent.requested_dimensions,
            parent.filters,
            parent.grain,
            parent.order_by,
            getattr(parent, "from_tables", None),
        )
    ):
        return declared_alignment
    requested_names = {
        str(name).strip().casefold()
        for name in (parent.requested_dimensions or [])
        if isinstance(name, str) and name.strip()
    }
    selected = tuple(
        item for item in declared_alignment
        if item.semantic_key.casefold() in requested_names
    )
    if len(selected) != len(requested_names):
        raise _refuse("the parent grouping does not identify the pinned alignment keys")
    return selected


def _order_by_aliases(parent: LogicalQuery) -> dict[str, str]:
    """Output names (``AS`` aliases) of the parent SELECT, mapped to the field
    each reads, so ``ORDER BY <output name>`` orders by that field (Bug-10335)."""
    aliases: dict[str, str] = {}
    for expression in getattr(parent, "select_expressions", None) or []:
        alias = getattr(expression, "alias", None)
        inner = getattr(expression, "inner_column", None)
        if isinstance(alias, str) and alias.strip() and isinstance(inner, str) and inner.strip():
            aliases.setdefault(alias.strip().casefold(), inner.strip().casefold())
    return aliases


def _parent_ordering(parent: LogicalQuery) -> tuple[tuple[str, str, bool | None, str | None], ...]:
    """Read simple composition ordering losslessly from the existing SQL AST.

    The ordinary parser intentionally falls back to raw source SQL for a NULL
    policy its IR cannot retain. Composition owns the combined result instead,
    so it retains the policy here without changing that parser fallback.
    """
    # Bug-11261: reuse the existing lossless reader for the numeric COALESCE
    # form generated by MDX Top/BottomCount. Declared-output validation remains
    # here; the fallback is retained for the post-combination sort.
    from src.rewrite.aggregate import null_placed_order

    lossless = null_placed_order(parent)
    if lossless is not None:
        return tuple(lossless[0])
    try:
        statement = raw_query_statement(parent)
    except (sqlglot.errors.ParseError, AttributeError):
        statement = None
    order = statement.args.get("order") if isinstance(statement, sqlglot_exp.Select) else None
    if order is None:
        if getattr(parent, "has_unresolvable_order", False):
            raise _refuse("parent ordering must reference declared output names")
        return tuple((name, direction, None, None) for name, direction in (parent.order_by or ()))
    result: list[tuple[str, str, bool | None, str | None]] = []
    for item in order.expressions:
        key = item.this
        if isinstance(key, (sqlglot_exp.Column, sqlglot_exp.Identifier)):
            name = key.name
        elif isinstance(key, sqlglot_exp.Literal) and key.is_int:
            index = int(key.this) - 1
            expressions = parent.select_expressions or []
            name = _parent_field_name(expressions[index]) if 0 <= index < len(expressions) else None
        else:
            name = None
        if not isinstance(name, str) or not name.strip():
            raise _refuse("parent ordering must reference declared output names; expressions are unsupported")
        nulls_first = item.args.get("nulls_first")
        if nulls_first is not None and not isinstance(nulls_first, bool):
            raise _refuse("parent NULL ordering is unsupported")
        result.append((name, "desc" if item.args.get("desc") else "asc", nulls_first, None))
    return tuple(result)


def _canonical_parent_order_by(
    parent: LogicalQuery,
    *,
    program: Mapping[str, Any],
    output_alignment: tuple[PreparedSemanticAlignment, ...],
) -> tuple[tuple[tuple[str, str], ...], tuple[bool | None, ...], tuple[str | None, ...]]:
    """Return validated order names and NULL placement using pinned spelling."""
    declarations = _declared_output_columns(program)
    canonical_names = {
        item.semantic_key.casefold(): item.semantic_key
        for item in output_alignment
    }
    canonical_names.update(
        {
            column["name"].strip().casefold(): column["name"].strip()
            for column in declarations
        }
    )
    order_aliases = _order_by_aliases(parent)
    result: list[tuple[str, str]] = []
    nulls: list[bool | None] = []
    empty_values: list[str | None] = []
    for name, direction, nulls_first, empty_value in _parent_ordering(parent):
        if not isinstance(name, str):
            raise _refuse("parent ordering must reference declared output names")
        key = name.strip().casefold()
        canonical = canonical_names.get(key) or canonical_names.get(order_aliases.get(key, key))
        if canonical is None:
            raise _refuse("parent ordering must reference declared output names")
        normalized_direction = str(direction).casefold()
        if normalized_direction not in {"asc", "desc"}:
            raise _refuse("parent ordering direction is unsupported")
        result.append((canonical, normalized_direction))
        nulls.append(nulls_first)
        empty_values.append(empty_value)
    return tuple(result), tuple(nulls), tuple(empty_values)


def _child_logical_query(
    *,
    body: Any,
    model_id: str,
    model_slug: str,
    measure_name: str,
    aggregation: str,
    fact_group_id: str,
    deployed_version_id: str,
    alignment: tuple[PreparedSemanticAlignment, ...] = (),
    output_alignment: tuple[PreparedSemanticAlignment, ...] = (),
    filters: Sequence[LogicalFilter] = (),
    persona_id: str | None = None,
    user_identity: str | None = None,
) -> LogicalQuery:
    raw_query = _canonical_operand_sql(
        model_slug=model_slug,
        measure_name=measure_name,
        aggregation=aggregation,
        alignment=alignment,
        output_alignment=output_alignment,
    )
    try:
        logical = parse_sql_to_ir(
            raw_query,
            model_id,
            protocol="jdbc",
            # The composer emits its own quoted canonical SQL, independent of
            # the caller's wire dialect. Source rewriting still transpiles the
            # resulting bound query to the chosen source connector.
            input_dialect="postgres",
        )
    except Exception as exc:
        raise _refuse("the pinned operand could not form a canonical governed query") from exc
    # The parser supplies the same select-expression metadata as ordinary SQL.
    # Replace only request-shape fields that the child contract fixes, and do
    # not carry parent names/filters across models.  A row-aligned child must
    # retain parser-produced dimensions and grain so the ordinary binder owns
    # its SELECT/GROUP BY semantics.
    logical.protocol = getattr(body, "protocol", "jdbc")
    logical.filters = list(filters)
    if not output_alignment:
        logical.requested_dimensions = []
        logical.grain = []
    logical.order_by = []
    logical.limit = None if output_alignment else 1
    logical.offset = None
    logical.measure_filters = []
    logical.grouping_sets = None
    logical.composed_fact_group_id = fact_group_id
    logical.resolved_parameters = dict(getattr(body, "resolved_parameters", {}) or {})
    # Bug-10040 / EXT-R1 F02: include effective security scope so two callers
    # with the same semantic child but different Persona / project-persona /
    # principal cannot collide on a PUBLISHED workarea generation.
    logical.query_fingerprint = hashlib.sha256(
        _canonical_json({
            "model_id": model_id,
            "fact_group_id": fact_group_id,
            "measure_name": measure_name,
            "aggregation": aggregation,
            "deployed_version_id": deployed_version_id,
            "persona_id": persona_id,
            "user_identity": user_identity,
            "alignment": [
                {
                    "conformed_dimension_id": item.conformed_dimension_id,
                    "grain_rank": item.grain_rank,
                    "binding_id": item.binding_id,
                    "is_conformed": item.is_conformed,
                }
                for item in alignment
            ],
            "filters": [
                {
                    "dimension_name": item.dimension_name,
                    "operator": item.operator,
                    "value": item.value,
                    "like_escape": item.like_escape,
                }
                for item in filters
            ],
            "resolved_parameters": logical.resolved_parameters,
        }).encode("utf-8")
    ).hexdigest()
    return logical


async def prepare_selected_semantic_program(
    selected: SelectedSemanticProgram,
    body: Any,
    parent_logical_query: LogicalQuery,
    db: Any,
    *,
    principal: Any,
    current_user: CurrentUser | None,
    service_scope_verified: bool = False,
    user_identity: str,
    tenant_id: str,
    route_operands: bool = True,
) -> PreparedSemanticProgram:
    """Prepare each distinct pinned operand through shared router helpers.

    ``route_operands=False`` stops after each operand's governed preparation
    (bind, persona gate, field compatibility, row security): the caller only
    needs the permission decision, not where the rows would be read from.
    Operands then carry ``decision=None`` and must not be executed.

    The route module is imported lazily to keep this composition layer below
    the public API module and avoid a circular import.  Those helpers are the
    same bind/persona/compatibility/RLS/route functions ordinary execution uses.
    """
    import src.api.field_compatibility as _owner_api_field_compatibility
    import src.api.governed_query as _owner_api_governed_query
    if current_user is None:
        raise _refuse("authenticated current-user context is required for child authorization")

    from src.security.persona_gate import (
        resolve_execution_persona,
    )

    program = selected.semantic_program
    operands = program.get("operands")
    combine = program.get("combine")
    if not isinstance(operands, list) or not isinstance(combine, dict):
        raise _refuse("the pinned composite-measure declaration is malformed")
    output = program.get("output")
    output_shape = output.get("shape") if isinstance(output, dict) else None
    declaration = getattr(selected, "declaration", None)
    ordinary = isinstance(declaration, Mapping) and bool(declaration.get("ordinary_derived"))
    kpi_composite_home_model_id = (
        uuid.UUID(str(selected.model.id))
        if service_scope_verified
        and getattr(body, "client_kind", None) == "kpi"
        and (
            program.get("kind") == "composite_measure"
            or (ordinary and declaration.get("composite_measures"))
        )
        else None
    )
    # Bug-10384: JSON grouping sets never reach the parsed parent and each child
    # is sent without them, so a composed answer silently omitted the requested
    # totals. Refuse before any child work; the XMLA gateway answers this
    # refusal with one query per subtotal grain.
    if getattr(body, "grouping_sets", None):
        raise _refuse(
            "grouping sets (subtotals and grand totals) are not supported for "
            "measures combined across fact groups or models; request the detail "
            "and the total separately"
        )
    _validate_parent_request_shape(
        parent_logical_query,
        selected=selected,
        output_shape=output_shape,
        result_stage=ordinary and output_shape == "row_aligned",
    )
    alignment_specs = _alignment_specs(program, allow_empty=ordinary) if output_shape == "row_aligned" else ()
    result_stage = None
    parent_for_validation = parent_logical_query
    # A request that carries no query text (a stored answer read again for
    # its permission check) has no calculation, threshold or order to prepare.
    if ordinary and output_shape == "row_aligned" and (getattr(parent_logical_query, "raw_query", None) or "").strip():
        from src.composition.result_stage import prepare_result_stage

        key_names = {str(d["id"]): d["name"] for d in selected.shape.conformed_dimensions}
        key_names.update({str(d.id): d.name for d in selected.shape.dimensions})
        result_stage, parent_for_validation = prepare_result_stage(
            parent_logical_query, program, [key_names[key] for key, _rank in alignment_specs],
            {str(m.name).casefold(): default_aggregation(m)
             for m in selected.shape.measures},
        )
    # The caller's aggregation per output, applied to the operand that output reads
    # (ordinary requests only; each output column names its source operand).
    requested_by_output = {
        name.casefold(): str(expression.agg_function).casefold()
        for expression in (getattr(parent_for_validation, "select_expressions", None) or [])
        if ordinary
        and getattr(expression, "classification", None) == "analytical"
        and getattr(expression, "agg_function", None)
        for name in (getattr(expression, "inner_column", None), getattr(expression, "alias", None))
        if isinstance(name, str) and name.strip()
    }
    operand_aggregations: dict[str, str] = {}
    for column in (output.get("columns") or []) if isinstance(output, dict) else []:
        source = column.get("source") if isinstance(column, dict) else None
        name = column.get("name") if isinstance(column, dict) else None
        if result_stage is not None and isinstance(name, str) and name.strip().casefold() in requested_by_output:
            # The stage settled every output's aggregation, also for a figure
            # only tested or ordered by; its type follows that aggregation.
            column["data_type"] = output_type_of_aggregation(requested_by_output[name.strip().casefold()])
        if isinstance(source, dict) and isinstance(name, str) and name.strip().casefold() in requested_by_output:
            operand_aggregations[_uuid_text(source.get("operand_id"), label="output source operand id")] = (
                requested_by_output[name.strip().casefold()]
            )
    try:
        combine_operator = validate_numeric_expression(combine)
    except NumericExpressionError as exc:
        raise _refuse(str(exc)) from exc

    home_label = getattr(selected.model, "display_name", None) or selected.model.id
    authorized: list[_AuthorizedOperand] = []
    by_key: dict[tuple[str, str, str, tuple[tuple[str, int, str | None], ...], str], int] = {}
    aggregation_defaults: dict[tuple[str, str, str], str] = {}

    for operand in operands:
        if not isinstance(operand, dict):
            raise _refuse("an operand declaration is malformed")
        operand_id = _uuid_text(operand.get("id"), label="operand id")
        model_id = _uuid_text(operand.get("model_id"), label="operand model id")
        fact_group_id = _uuid_text(
            operand.get("fact_group_id"), label="operand fact-group id"
        )
        measure_ids = operand.get("measure_ids")
        if not isinstance(measure_ids, list) or len(measure_ids) != 1:
            raise _refuse(
                f"operand {operand_id} must declare exactly one measure"
            )
        measure_id = _uuid_text(measure_ids[0], label="operand measure id")
        alignment_key = (
            _declared_alignment_key(operand, alignment_specs=alignment_specs)
            if output_shape == "row_aligned"
            else ()
        )
        measure_key = (model_id, fact_group_id, measure_id)
        aggregation = operand_aggregations.get(
            operand_id, aggregation_defaults.get(measure_key)
        )
        key = (*measure_key, alignment_key, aggregation)
        # Sharing is valid only for the same effective aggregation. Defaults
        # already resolved from this pinned measure avoid repeated authorization
        # for an otherwise identical operand.
        if aggregation is not None and key in by_key:
            authorized[by_key[key]].operand_ids.append(operand_id)
            continue

        child_model = await load_authorized_model(
            db,
            current_user,
            model_id=model_id,
            min_role="viewer",
            # The outer /execute dependency has already verified service scope;
            # this is the same authorization seam used for the parent model.
            service_scope_verified=service_scope_verified,
        )
        child_shape = await resolve_deployed_shape(child_model, db)
        if child_shape is None:
            raise DeployedSnapshotUnavailableError(
                f'Model "{home_label}": an operand deployed snapshot is unavailable or corrupt.'
            )
        if not _fact_group_in_shape(child_shape, fact_group_id):
            raise _refuse(
                f"operand fact group {fact_group_id} is not in the pinned model snapshot"
            )
        measure = _measure_from_shape(child_shape, measure_id)
        if not measure_belongs_to_fact_group(
            child_shape,
            measure,
            fact_group_id,
            model_label=home_label,
            allow_parent_alias_lineage=True,
        ):
            raise _refuse(
                f"operand measure {measure_id} is outside fact group {fact_group_id}"
            )
        measure_name = getattr(measure, "name", None)
        if not isinstance(measure_name, str) or not measure_name.strip():
            raise _refuse(f"pinned measure {measure_id} has no usable semantic name")
        aggregation_defaults[measure_key] = str(getattr(measure, "default_agg", "") or "").lower()
        aggregation = operand_aggregations.get(operand_id, aggregation_defaults[measure_key])
        key = (*measure_key, alignment_key, aggregation)
        if aggregation not in _SUPPORTED_AGGREGATIONS:
            raise _refuse(
                f"pinned measure {measure_id} uses unsupported aggregation {aggregation!r}"
            )
        model_slug = getattr(child_model, "slug", None)
        if not isinstance(model_slug, str) or not model_slug.strip():
            raise _refuse("an operand has no canonical model identity")

        resolved_alignment = (
            _resolve_operand_alignment(
                child_shape,
                model_id=model_id,
                fact_group_id=fact_group_id,
                operand=operand,
                alignment_specs=alignment_specs,
            )
            if output_shape == "row_aligned"
            else ()
        )

        # Bug-10048 / EXT-R1 F10: body.persona_id is model-scoped to the parent
        # request model. Passing it unchanged into a different child model
        # conflicts with that child model's own Personas. Use the explicit
        # Persona only when this operand is the same model; otherwise the
        # user's live Persona assignment for the child model resolves it.
        parent_model_id = getattr(body, "model_id", None)
        parent_model_key = (
            str(parent_model_id).strip().casefold()
            if parent_model_id is not None
            else ""
        )
        # Bug-10452: a foreign operand uses the caller's chosen Persona for
        # ITS model, when one was given; the resolver validates it against that
        # model and the caller's assignments like any direct query.
        chosen_by_model = {
            str(key).strip().casefold(): value
            for key, value in (getattr(body, "model_personas", None) or {}).items()
        }
        child_requested_persona_id = (
            getattr(body, "persona_id", None)
            if parent_model_key and str(model_id).strip().casefold() == parent_model_key
            else chosen_by_model.get(str(model_id).strip().casefold())
        )
        # The operand's model, deployed fact group and measure have all been
        # validated. Use the home grant only for this child's persona decision.
        child_persona = await resolve_execution_persona(
            db,
            current_user=current_user,
            model_id=model_id,
            requested_persona_id=child_requested_persona_id,
            kpi_composite_home_model_id=kpi_composite_home_model_id,
        )
        by_key[key] = len(authorized)
        authorized.append(
            _AuthorizedOperand(
                operand_ids=[operand_id],
                model_id=model_id,
                fact_group_id=fact_group_id,
                measure_id=measure_id,
                measure_name=measure_name,
                aggregation=aggregation,
                child_model=child_model,
                child_body=None,
                child_logical=None,
                child_persona=child_persona,
                alignment=resolved_alignment,
                non_conformed=False,
            )
        )

    output_alignment: tuple[PreparedSemanticAlignment, ...] = ()
    if output_shape == "row_aligned":
        canonical: list[PreparedSemanticAlignment] = []
        for index, (conformed_id, grain_rank) in enumerate(alignment_specs):
            candidates = [
                context.alignment[index]
                for context in authorized
                if context.alignment[index] is not None
            ]
            if not candidates:
                raise _refuse(
                    f"output alignment {conformed_id} has no conforming operand"
                )
            first = candidates[0]
            assert first is not None
            if any(
                candidate.key_data_type != first.key_data_type
                or candidate.semantic_key != first.semantic_key
                for candidate in candidates[1:]
            ):
                raise _refuse(
                    f'the field "{first.semantic_key}" has a different type in the fact groups '
                    "of this question, so their rows cannot be lined up by it"
                )
            canonical.append(
                dataclasses.replace(
                    first,
                    conformed_dimension_id=conformed_id,
                    grain_rank=grain_rank,
                    binding_id=None,
                    dimension_id=None,
                    key_column_id=None,
                    key_column_name=None,
                    key_table_id=None,
                    model_id=None,
                    fact_group_id=None,
                    dimension_name=None,
                    # Same program grain as operands: exact at rank 0, else
                    # hierarchy-proven roll-up label from resolve_conformed_binding.
                    compatibility="exact" if grain_rank == 0 else "rollup",
                    is_conformed=True,
                )
            )
        output_alignment = tuple(canonical)
        for context in authorized:
            context.alignment = tuple(
                item
                if item is not None
                else PreparedSemanticAlignment(
                    conformed_dimension_id=output_key.conformed_dimension_id,
                    grain_rank=output_key.grain_rank,
                    binding_id=None,
                    dimension_id=None,
                    key_column_id=None,
                    key_column_name=None,
                    key_data_type=output_key.key_data_type,
                    key_table_id=None,
                    compatibility="non_conformed",
                    model_id=context.model_id,
                    fact_group_id=context.fact_group_id,
                    dimension_name=None,
                    semantic_key=output_key.semantic_key,
                    is_conformed=False,
                )
                for item, output_key in zip(context.alignment, output_alignment, strict=True)
            )

    requested_output_columns = ()
    declared_alignment = output_alignment
    parent_projections: tuple[ParentProjection, ...] = ()
    if output_shape == "row_aligned":
        # Validate against the complete deployed declaration before selecting
        # the caller's grouping.  This keeps every published operand binding
        # and every declared output key covered by the strict snapshot gate.
        requested_output_columns, parent_projections = _validate_parent_row_request(
            parent_for_validation,
            program=program,
            output_alignment=output_alignment,
            ordinary=ordinary,
        )
        # The same plain request names the caller's grouping: a measure named
        # bare in it is one of the figures, not a grouping key.
        output_alignment = _requested_output_alignment(
            parent_for_validation,
            declared_alignment=output_alignment,
        )
        # Arrange every child's selected alignment by the same stable declared
        # keys. Public SELECT order is handled separately by parent_projections;
        # filter remaps continue to use the full declared filter alignment.
        parent_order = tuple(
            (item.conformed_dimension_id, item.grain_rank)
            for item in output_alignment
        )
        for context in authorized:
            # WHERE uses every declared conformed field even when SELECT and
            # GROUP BY request fewer keys. Each child still binds its filters
            # over its own persona surface through ordinary preparation.
            context.filter_alignment = context.alignment
            by_spec = {
                (item.conformed_dimension_id, item.grain_rank): item
                for item in context.alignment
            }
            context.alignment = tuple(
                by_spec[spec] for spec in parent_order if spec in by_spec
            )
    elif _is_ordinary_composite_total(parent_logical_query, selected):
        # Bug-10383: the scalar total answers under the caller's alias.
        expression = parent_logical_query.select_expressions[0]
        canonical = str(expression.inner_column).strip()
        alias = getattr(expression, "alias", None)
        parent_projections = (
            ParentProjection(
                canonical=canonical,
                public_label=alias.strip() if isinstance(alias, str) and alias.strip() else canonical,
            ),
        )
    parent_order_by, parent_nulls_first, parent_order_coalesce = (
        (result_stage.order_by, result_stage.order_nulls_first, result_stage.order_coalesce)
        if result_stage is not None else
        _canonical_parent_order_by(
            parent_logical_query,
            program=program,
            output_alignment=output_alignment,
        )
        if output_shape == "row_aligned"
        else ((), (), ())
    )
    if result_stage is not None:
        parent_projections = tuple(ParentProjection(canonical=name, public_label=label)
                                   for name, label in result_stage.projections)

    # Form each child query only after all output keys have a canonical pinned
    # type. A non-conformed child is authorized and bound as an ungrouped
    # child. Its contribution is an empty cell and needs no physical route.
    requested_for = getattr(body, "requested_group_for", lambda _model: None)
    if requested_for(body.model_id) is not None and not any(
        str(context.model_id).casefold() == str(body.model_id).casefold() for context in authorized
    ):
        raise _refuse("requested home fact group has no home-model operand")
    for context in authorized:
        model_slug = getattr(context.child_model, "slug", None)
        requested_group = requested_for(context.model_id)
        if requested_group is not None and requested_group != context.fact_group_id:
            raise _refuse("requested fact group conflicts with the published operand group")
        child_alignment = context.alignment
        child_output_alignment = output_alignment
        if output_shape == "row_aligned" and any(
            not item.is_conformed for item in context.alignment
        ):
            context.non_conformed = True
            child_alignment = ()
            child_output_alignment = ()
        child_filters: list[LogicalFilter] = []
        if output_shape == "row_aligned" and parent_logical_query.filters:
            child_filter_alignment = {
                item.semantic_key.casefold(): item
                for item in context.filter_alignment
            }
            for parent_filter in parent_logical_query.filters:
                filter_name = getattr(parent_filter, "dimension_name", None)
                child_item = (
                    child_filter_alignment.get(filter_name.strip().casefold())
                    if isinstance(filter_name, str)
                    else None
                )
                if (
                    child_item is None
                    or not child_item.is_conformed
                    or not child_item.dimension_name
                ):
                    context.non_conformed = True
                    child_alignment = ()
                    child_output_alignment = ()
                    child_filters = []
                    break
                child_filters.append(
                    dataclasses.replace(
                        parent_filter,
                        dimension_name=child_item.dimension_name,
                    )
                )
        context.child_body = body.model_copy(update={
            "model_id": context.model_id,
            "fact_group_id": requested_group,
            "raw_query": _canonical_operand_sql(
                model_slug=model_slug,
                measure_name=context.measure_name,
                aggregation=context.aggregation,
                alignment=child_alignment,
                output_alignment=child_output_alignment,
            ),
            "persona_id": (
                str(context.child_persona.id)
                if context.child_persona is not None else None
            ),
            "caption_dimensions": None,
            "grouping_sets": None,
            "row_limit": None,
        })
        context.child_logical = _child_logical_query(
            body=context.child_body,
            model_id=context.model_id,
            model_slug=model_slug,
            measure_name=context.measure_name,
            aggregation=context.aggregation,
            fact_group_id=context.fact_group_id,
            deployed_version_id=str(
                getattr(context.child_model, "deployed_version_id", "") or ""
            ),
            alignment=child_alignment,
            output_alignment=child_output_alignment,
            filters=child_filters,
            persona_id=(
                str(context.child_persona.id)
                if context.child_persona is not None
                else None
            ),
            user_identity=user_identity,
        )

    # No binder, RLS compiler, or router work is allowed until every distinct
    # operand has passed model-access, pinned-shape, and current-persona gates.
    # A later child denial therefore cannot leave partial routing observations.
    prepared: list[PreparedSemanticOperand] = []
    for context in authorized:
        child_logical = context.child_logical
        child_body = context.child_body
        if child_logical is None or child_body is None:
            raise _refuse("a prepared operand has no canonical governed query")
        await ensure_deployed_query_execution_supported(
            context.model_id,
            db,
            logical_query=child_logical,
            # Lane 3: a child over a group of linked facts is served by the
            # exact linked-fact source SQL (route_query).
            allow_exact_source=True,
        )
        child_persona_id = (
            str(context.child_persona.id)
            if context.child_persona is not None
            else None
        )

        async def _governed(child_logical=child_logical, child_body=child_body,
                            child_persona_id=child_persona_id, context=context):
            return await _owner_api_governed_query._prepare_governed_query(
                child_logical,
                child_body,
                db,
                principal=principal,
                persona_id=child_persona_id,
                persona=context.child_persona,
                user_identity=user_identity,
                tenant_id=tenant_id,
                current_user=current_user,
            )

        memo = None if route_operands else _owner_api_field_compatibility.request_preparation_memo.get()
        if memo is None:
            preparation = await _governed()
        else:
            # Permission-only preparation for the same caller within one
            # request: an identical operand query under the same persona gets
            # the same decision, so concurrent receipt checks share it.
            memo_key = (
                "authorize_operand", user_identity, child_persona_id,
                repr(child_logical), child_body.model_dump_json(),
            )
            if memo_key not in memo:
                memo[memo_key] = asyncio.ensure_future(_governed())
            preparation = await memo[memo_key]
        decision = await _owner_api_governed_query._route_prepared_query(
            preparation,
            child_body,
            db,
            principal=principal,
            user_identity=user_identity,
            tenant_id=tenant_id,
        ) if route_operands and not context.non_conformed else None
        description = {
            "model_id": context.model_id,
            "fact_group_id": context.fact_group_id,
            "measure_id": context.measure_id,
            "measure_name": context.measure_name,
            "aggregation": context.aggregation,
            "deployed_version_id": str(
                getattr(context.child_model, "deployed_version_id", "") or ""
            ),
            "query_fingerprint": child_logical.query_fingerprint,
            "alignment": [
                {
                    "conformed_dimension_id": item.conformed_dimension_id,
                    "grain_rank": item.grain_rank,
                    "semantic_key": item.semantic_key,
                    "key_data_type": item.key_data_type,
                    "compatibility": item.compatibility,
                    "is_conformed": item.is_conformed,
                }
                for item in context.alignment
            ],
        }
        operand_hash = hashlib.sha256(
            _canonical_json(description).encode("utf-8")
        ).hexdigest()
        prepared.append(
            PreparedSemanticOperand(
                operand_ids=tuple(context.operand_ids),
                model_id=context.model_id,
                fact_group_id=context.fact_group_id,
                measure_id=context.measure_id,
                measure_name=context.measure_name,
                aggregation=context.aggregation,
                logical_query=child_logical,
                bound=preparation.bound,
                decision=decision,
                persona=preparation.persona,
                canonical_description=description,
                operand_hash=operand_hash,
                alignment=tuple(context.alignment),
                non_conformed=context.non_conformed,
                persona_defaults_applied=getattr(preparation, "persona_defaults_applied", False),
                unrestricted_population=getattr(preparation, "unrestricted_population", False),
            )
        )

    combine_refs: list[PreparedCombineReference] = []
    try:
        references = numeric_expression_references(combine)
    except NumericExpressionError as exc:
        raise _refuse(str(exc)) from exc
    for operand_id_raw, measure_id_raw in references:
        operand_id = _uuid_text(operand_id_raw, label="combine operand id")
        measure_id = _uuid_text(measure_id_raw, label="combine measure id")
        prepared_index = next(
            (
                index
                for index, operand in enumerate(prepared)
                if operand_id in operand.operand_ids
                and operand.measure_id == measure_id
            ),
            None,
        )
        if prepared_index is None:
            raise _refuse("the composite combine references an unprepared operand")
        combine_refs.append(
            PreparedCombineReference(
                operand_id=operand_id,
                measure_id=measure_id,
                prepared_operand_index=prepared_index,
            )
        )

    return PreparedSemanticProgram(
        selected=selected,
        operands=tuple(prepared),
        combine_refs=tuple(combine_refs),
        combine_operator=combine_operator,
        output_alignment=output_alignment,
        requested_output_columns=requested_output_columns,
        parent_order_by=parent_order_by,
        parent_nulls_first=parent_nulls_first,
        parent_order_coalesce=parent_order_coalesce,
        parent_projections=parent_projections,
        filter_alignment=declared_alignment,
        result_stage=result_stage,
    )



def apply_parent_projections(
    *,
    columns: list[str] | tuple[str, ...],
    rows: list[dict] | tuple[dict, ...],
    projections: tuple[ParentProjection, ...] | list[ParentProjection],
) -> tuple[list[str], list[dict]]:
    """Remap runtime canonical columns/rows to the caller SELECT schema.

    Internal alignment order may differ; the returned columns and row keys
    follow ``projections`` (SELECT order + public labels).
    """
    if not projections:
        return list(columns), [dict(row) for row in rows]
    public_columns = [item.public_label for item in projections]
    remapped_rows: list[dict] = []
    for row in rows:
        row_map = {str(key).casefold(): value for key, value in dict(row).items()}
        out: dict = {}
        for item in projections:
            key = item.canonical.casefold()
            if key not in row_map:
                # Already remapped / public key present.
                key = item.public_label.casefold()
            if key not in row_map:
                raise KeyError(
                    f"parent projection {item.canonical!r} missing from runtime row"
                )
            out[item.public_label] = row_map[key]
        remapped_rows.append(out)
    return public_columns, remapped_rows


__all__ = [
    "ParentProjection",
    "apply_parent_projections",
    "PreparedCombineReference",
    "PreparedSemanticAlignment",
    "PreparedSemanticOperand",
    "PreparedSemanticProgram",
    "prepare_selected_semantic_program",
]
