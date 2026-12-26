"""Source-path SQL construction for the query rewriter.

Builds executable SQL against the model's source database when no aggregate or
pocket route exists: the raw-SQL pass-through (``rewrite_for_source``), the
persona ``SELECT *`` expansion (``_build_persona_star_sql``), table-name
substitution (``_substitute_table_names``), and the full semantic-to-physical
star builder (``_build_source_sql``).

``_resolve_target_dialect`` is imported here so the test suite patches it at
``src.rewrite.source_sql.*`` (the module where the call actually resolves).
Measure time comparisons operate on hierarchy members
(``rewrite/period_operations.py``). The model service evaluates KPI time
calculations through governed queries.

Extracted from query_rewriter.py (Phase 3 decomposition); behaviour-identical.

Bug-5171 moved whole helpers into sibling modules, unchanged: ``source_graph``
(row-preserving joins, security owners, graph binding), ``source_dependencies``
(fields, filters and sort keys a query reads), ``source_select_pieces``
(dimension, literal and completed-aggregate SELECT pieces),
``source_measure_select`` (measure SELECT pieces), ``source_period_answer``
(time-intelligence period answers) and ``source_where`` (WHERE clause). Every
moved name is re-exported here. Functions that call a name the test suite
patches on this module (``_resolve_target_dialect``, ``_load_model_graph``,
``_lift_period_figure_filters``, ``_build_no_columns_sql``,
``_build_source_sql``) stay in this module so those patches keep applying.
"""
from __future__ import annotations

from shared.aggregate_stats import is_aggregate_input
from shared.security.predicate_compiler import SecurityColumnOwner

from dataclasses import replace
import re
from typing import Any, NamedTuple, NoReturn, Sequence

import sqlglot
from sqlglot import exp

from shared.connector_qualify import identifier_node, physical_table_key, registered_relation, safe_ident
from shared.semantic.sql_nodes import call, fragment, number, paren, render
from shared.semantic.sql_nodes import ordered as sort_item
from shared.schemas.measure_formats import (
    TIME_VARIANT_FAMILY,
    compares_by_identity,
)
from shared.semantic.calculated_expression import guard_query_divisions
from shared.schemas.measure_kinds import default_aggregation, is_calculated, is_derived, is_semi_additive, is_time_variant
from shared.config.bootstrap import system_snapshot_get
from shared.semantic.join_population_serving import augment_required_table_ids

from src.ir.logical_query import (
    BoundQuery,
    DeployedSnapshotUnavailableError,
    LogicalFilter,
    MeasureUndefinedAtGrainError,
    SemanticBindingError,
    UnsupportedSQL,
    bound_dimension_names,
    raw_query_statement,
    retain_raw_query_statement,
)
from src.rewrite.bare_aggregate import completed_operand
from src.rewrite.calculated_in_statement import statement_needs_expansion
from src.rewrite.calendar_support import (
    _is_time_dimension,
    measure_default_date,
    unjoinable_default_date_error,
)
from src.rewrite.period_map import (
    PeriodPlan,
    calendar_position,
    cell_position_sql,
    member_date_bounds,
    member_row_fields,
    member_rows_statement,
    reads_counterpart,
    resolve_period_plan,
)
from src.rewrite.period_operations import (
    ROLLUP_LATTICE_REFUSAL,
    layer_period_operations,
)
from src.rewrite.variant_date import (
    VariantAxis,
    resolve_variant_axes,
    unjoinable_variant_date_error,
    variant_hierarchy_rows,
    with_unshown_time_comparisons,
)
from src.rewrite.conditions import (
    _render_condition,
    _render_where,
)
from src.rewrite.dialect_resolution import _resolve_target_dialect
from src.rewrite.dialects import (
    AUTHORED_WEEK_REWRITE,
    CANONICAL,
    PassthroughTranspileError,
    dialect_capability,
    _connector_to_dialect,
    _dialect_to_connector,
    _render_for_dialect,
    _translate_raw_sql,
    _transpile_to_dialect,
    is_bare_session_keyword,
    parse_one_strict,
)
from src.rewrite.joins import (
    _build_joined_from_clause,
    _missing_join_error_message,
)
from src.rewrite.model_scope import model_table_ids, physical_table_nodes
from src.rewrite.table_resolution import (
    bind_selected_fact_group_graph,
    _load_model_graph,
    lookup_selected_table_occurrence,
)
from src.rewrite.uda import _render_uda_expression



# Bug-3607: the date-family physical types that can legitimately back a
# time-variant's fact_date_column. A derived numeric grain dimension (e.g.
# business_date_month = EXTRACT(MONTH FROM business_date), output INTEGER) is
# NOT a valid anchor — the period emitter would wrap the number in
# EXTRACT(YEAR/QUARTER/... FROM <numeric>), a source-side type error. The set
# mirrors shared.connector_qualify's join-coercion type families (single source
# of truth for "what is a date").
from src.rewrite.source_graph import (
    _PopulationSourceGraph,
    _SourceGraph as _SourceGraph,
    _bind_no_column_source_graph,
    _bind_source_dependency_graph,
    _edge_preserves_rows_from as _edge_preserves_rows_from,
    _rendered_join_ids,
    _resolve_security_owner_table_ids,
    _row_preserving_reachable as _row_preserving_reachable,
)
from src.rewrite.source_dependencies import (
    _strict_raw_tree,
    _SourceDependencies as _SourceDependencies,
    _all_model_dimensions,
    _extract_raw_order_node,
    _prepare_source_dependencies,
    refuse_unsupported_measure_row_filters,
    BOUND_ORDER_TARGET_META,
    bind_order_clause,
)
from src.rewrite.source_select_pieces import (
    _bigquery_exact_quantile_sql,
    _bind_calc_dimension,
    _build_dimension_select_pieces,
    _build_literal_passthrough_pieces,
    _calculated_filter_owner_ids,
    _completed_aggregate_value,
    _record_consumed_default,
    _render_calc_filter,
    _standalone_column_occurrences,
)
from src.rewrite.source_measure_select import (
    _SA_NON_SQL_AGGS,
    _VARIANT_DATE_ANCHOR_TYPES as _VARIANT_DATE_ANCHOR_TYPES,
    _build_measure_select_pieces,
    _missing_variant_axis_message,
    _no_period_message,
    _tested_statistics as _tested_statistics,
    _variant_date_expression as _variant_date_expression,
    _wrap_agg,
)
from src.rewrite.source_period_answer import (
    _assemble_period_answer,
    _lift_period_figure_filters,
    _wrap_period_answer as _wrap_period_answer,
)
from src.rewrite.source_where import (
    _build_where_clause,
)

# Reason on the refusal of a narrowed whole-model listing whose allowed columns
# sit on tables with no join between them. The field list reads it to discover
# the persona's fields one by one instead of failing as a whole.
STAR_SPANS_UNJOINED_TABLES = "star_spans_unjoined_tables"


# Bug-5173: the statement pieces below are SQLGlot nodes rendered once in
# PostgreSQL-canonical form. Text another builder already rendered (a FROM
# clause, a WHERE clause, a qualified expression) is an opaque leaf.
def _ident(name: str) -> exp.Identifier:
    return identifier_node(name, strip_existing=False)


def _column_sql(alias: str, column: str) -> str:
    """``"alias"."column"``."""
    return render(exp.Column(this=_ident(column), table=_ident(alias)))


def _aliased(expression: str, name: str) -> exp.Alias:
    """``<expression> AS "name"``."""
    return exp.Alias(this=fragment(expression), alias=_ident(name))


def _paren_sql(expression: str) -> str:
    return render(paren(fragment(expression)))


def _select(projection: Sequence[str | exp.Expression], source: exp.Expression | None = None, *,
            distinct: bool = False) -> exp.Select:
    """``SELECT [DISTINCT] <projection> [FROM <source>]``."""
    select = exp.Select(expressions=[fragment(item) for item in projection])
    if source is not None:
        select = select.from_(source)
    if distinct:
        select.set("distinct", exp.Distinct())
    return select


def _from_text(from_clause: str) -> exp.Table:
    """A FROM clause another builder rendered, as an opaque source."""
    return exp.Table(this=fragment(from_clause))


def _append(sql: str, *clauses: exp.Expression) -> str:
    """The statement followed by each rendered clause."""
    return " ".join([sql, *(render(clause) for clause in clauses)])


def _page(limit: Any, offset: Any) -> list[exp.Expression]:
    """The ``LIMIT`` and ``OFFSET`` clauses that are set."""
    clauses: list[exp.Expression] = []
    if limit is not None:
        clauses.append(exp.Limit(expression=number(limit)))
    if offset is not None:
        clauses.append(exp.Offset(expression=number(offset)))
    return clauses


def _parse_projection(rendered: str) -> exp.Expression:
    """One rendered SELECT item, parsed back into its node."""
    return sqlglot.parse_one(render(_select([rendered])), read="postgres").expressions[0]


async def _period_maps(
    bound_query: BoundQuery, db: Any, period_plans: dict, *,
    target_dialect: str, security_column_owners, allow_fanout: bool,
    composition=None, lifted_filters: Sequence[LogicalFilter] = (),
) -> dict:
    """The member order of each period plan, from the persona model's rows.

    Each list is the model query itself, grouped by the hierarchy's level
    fields and the date: the same builder, the caller's persona default
    filters, and (after injection) row security in every scan. The report's
    own filters narrow the list only when they leave all needed members
    intact. With ``composition`` the list is recorded and read from its relation (``rewrite.period_composition``).
    """
    from src.parsing.sql_parser import parse_sql_to_ir

    maps: dict = {}
    lq = bound_query.logical_query
    for plan in period_plans.values():
        if plan.map_key in maps:
            continue
        shared_plans = [other for other in period_plans.values() if other.map_key == plan.map_key]
        # A running total shares its member map with a counterpart but needs
        # no comparison field of its own. Use the counterpart's bound fields
        # when one is present, regardless of SELECT order.
        plan = max(shared_plans, key=lambda other: len(other.identity_fields))
        dimensions = list(plan.path)
        # The date, and the comparison value of each level whose identity is
        # declared that way, are read with the member paths.
        for extra in [plan.date_dimension, *plan.identity_fields.values()]:
            if all(d is not extra and d.name != extra.name for d in dimensions):
                dimensions.append(extra)
        model_reference = next(iter(getattr(lq, "from_tables", None) or []), None) or getattr(
            bound_query.model, "slug", None,
        ) or "model"
        date_name = plan.date_dimension.name
        date_type = (bound_query.dim_type_by_name or {}).get(date_name)
        bounds = member_date_bounds(shared_plans, lifted_filters, lq.grain or (), date_type)
        member_sql = member_rows_statement(
            plan, model_reference, _render_where(
                bounds, col_type_by_name={date_name: date_type},
                source_connector=_dialect_to_connector(target_dialect),
            ),
        )
        member_query = replace(
            bound_query,
            logical_query=replace(
                parse_sql_to_ir(
                    member_sql,
                    str(getattr(lq, "model_id", None) or bound_query.model.id),
                    protocol="jdbc",
                ),
                # The member list is read from the same fact group as the cells.
                composed_fact_group_id=getattr(lq, "composed_fact_group_id", None),
            ),
            resolved_measures=[],
            resolved_dimensions=dimensions,
            resolved_dimensions_by_name={d.name: d for d in dimensions},
            resolved_filters=[
                *[f for f in bound_query.resolved_filters or [] if f.mandatory], *bounds,
            ],
            resolved_measure_filters=[],
            has_passthrough_expressions=False,
            where_referenced_dimensions=set(),
            bound_derived_expressions=[],
            quantile_requests=[],
            bound_group_key_projections=[],
            variant_axes=None,
            resolved_having=None,
            resolved_order=None,
        )
        rows_sql = await _build_source_sql(
            member_query, db, target_dialect=target_dialect,
            security_column_owners=security_column_owners,
            allow_fanout=allow_fanout, canonical=True,
        )
        if composition is not None:
            rows_sql = composition.member_relation(
                plan.map_key, member_sql, member_row_fields(plan), rows_sql,
            )
        same_map = [
            other for other in shared_plans if other.reference is not None
        ]
        index = calendar_position(plan) if any(other.rolling for other in shared_plans) else None
        if composition is not None and index is not None:
            composition.calendar_indices.append(render(index))
        maps[plan.map_key] = cell_position_sql(
            plan, rows_sql, [other.reference for other in same_map],
            [other.reference for other in same_map if reads_counterpart(other.kind)],
            window_index=index,
            identity_references=[
                other.reference for other in same_map
                if reads_counterpart(other.kind) and compares_by_identity(other.kind)
            ],
            identity_distances=[
                (other.reference, other.n) for other in same_map
                if other.kind == "cagr" and other.n is not None and other.n != 1
            ],
        )
    return maps


async def _ordinary_bound_passthrough(bound_query: BoundQuery, db: Any) -> bool:
    """Recognize flat bound SELECT items the ordinary source renderer owns.

    This is source dispatch, not matcher admission or field authorization.
    Field identities already came from the caller's persona-bound namespace.
    Opaque/nested expressions retain the model-relation fallback.
    """
    from src.rewrite.model_relation import row_level_unsupported

    query = bound_query.logical_query
    if (db is None or query.has_complex_sql or query.has_window_functions
            or query.has_unresolvable_where or query.has_function_grain
            or query.grouping_sets or query.select_star):
        return False
    tree = _strict_raw_tree(query)
    if (not isinstance(tree, exp.Select) or tree.args.get("with_")
            or tree.args.get("joins")
            or tree.find(exp.Subquery, exp.Window, exp.GroupingSets, exp.Rollup, exp.Cube)):
        return False
    dimensions = {dimension.name.casefold() for dimension in bound_query.resolved_dimensions}
    grain = {name.casefold() for name in query.grain}
    dimension_names = bound_dimension_names(bound_query)
    aggregated = bool(query.grain) or any(
        projection.find(exp.AggFunc) for projection in tree.expressions
    )
    measures = {measure.name.casefold(): measure for measure in bound_query.resolved_measures}
    ungrouped = {str(name).casefold() for name in query.ungrouped_bare_columns or ()}

    def bound_name(spelling: str, inputs: dict) -> str:
        # The field the binder bound this spelling to, including a source
        # column name accepted for a renamed measure.
        return getattr(inputs.get(spelling), "name", spelling).casefold()

    columns_by_id = None
    for item in query.select_expressions:
        if item.classification != "passthrough":
            continue
        node = parse_one_strict(item.raw_text, read="postgres")
        if isinstance(node, exp.Alias):
            node = node.this
        if isinstance(node, exp.Column):
            if (aggregated and node.name.casefold() in ungrouped
                    and bound_name(node.name, bound_query.bare_measure_inputs) in measures):
                # A bare measure outside the grouping key, completed at its
                # own aggregation by the measure renderer.
                continue
            dimension = dimension_names.get(node.name)
            if dimension is not None:
                if aggregated and dimension not in query.grain:
                    return False
                continue
            if (node.name.casefold() not in dimensions
                    or (aggregated and node.name.casefold() not in grain)):
                return False
            continue
        aggregates = list(node.find_all(exp.AggFunc))
        if not aggregates or node.find(exp.Anonymous):
            return False
        owners = set()
        for column in node.find_all(exp.Column):
            # A column outside an aggregate is not an inline row aggregate.
            if not any(column.find_ancestor(exp.AggFunc) is aggregate for aggregate in aggregates):
                return False
            measure = measures.get(bound_name(column.name, bound_query.aggregate_measure_inputs))
            if (measure is None or not getattr(measure, "source_column_id", None)
                    or row_level_unsupported(measure)):
                return False
            if columns_by_id is None:
                _, _, columns_by_id, _ = await _load_model_graph(bound_query, db, set())
            physical = columns_by_id.get(measure.source_column_id)
            if physical is None:
                return False
            owners.add(physical.model_table_id)
        if len(owners) != 1 or any(aggregate.this.find(exp.AggFunc) for aggregate in aggregates):
            return False
    return bool(query.select_expressions)



def _grouped_completed_scalar(bound_query: BoundQuery) -> bool:
    """Bug-10804: a grouped scalar over completed semantic measures belongs to
    the existing completed-value renderer, never a row-level model relation."""
    if not (getattr(bound_query, "has_passthrough_expressions", False)
            and bound_query.logical_query.grain
            and not bound_query.logical_query.has_complex_sql
            and any(is_time_variant(measure) or is_calculated(measure)
                    for measure in bound_query.resolved_measures)):
        return False
    tree = raw_query_statement(bound_query.logical_query)
    bound_names = {measure.name.casefold() for measure in bound_query.resolved_measures} | {name.casefold() for name in bound_query.logical_query.grain}
    return (isinstance(tree, exp.Select) and not tree.args.get("with_")
        and not tree.find(exp.Subquery, exp.Window)
        and all(column.name.casefold() in bound_names for projection in tree.expressions for column in projection.find_all(exp.Column))
        and not any(projection.find(exp.AggFunc) for projection in tree.expressions))


def _passthrough_over_model(bound_query: BoundQuery, *, ordinary: bool) -> bool:
    """Whether the passthrough branch of ``rewrite_for_source`` serves the
    statement: over the model relation, or with model names substituted."""
    if statement_needs_expansion(bound_query):
        return True
    return (bool(getattr(bound_query, "has_passthrough_expressions", False))
            and not ordinary and not _grouped_completed_scalar(bound_query))


async def serves_passthrough_over_model(bound_query: BoundQuery, db: Any) -> bool:
    """The passthrough dispatch decision, for source tracing (Bug-11552).

    Such a statement can read any table of the model graph (the anchor, its
    mandatory population joins, connecting tables), not only the tables of
    the fields it names.
    """
    if not getattr(bound_query, "has_passthrough_expressions", False):
        return statement_needs_expansion(bound_query)
    return _passthrough_over_model(
        bound_query, ordinary=await _ordinary_bound_passthrough(bound_query, db),
    )


async def rewrite_for_source(
    bound_query: BoundQuery,
    db: Any = None,
    *,
    target_dialect: str | None = None,
    security_column_owners: Sequence[SecurityColumnOwner] | None = None,
    allow_fanout: bool = False,
    source_tables: dict[Any, Any] | None = None,
) -> str:
    """Render source SQL and retain its selected tables for source dispatch.

    Explicit ``source_tables`` callers collect their own trace (including the
    early dialect probe). Only the actual routed render publishes execution
    evidence on the bound query.
    """
    if source_tables is not None:
        from copy import copy
        from src.rewrite.dialects import historical_read_render_scope

        if getattr(bound_query, "source_evidence", None) is not None:
            bound_query = copy(bound_query)
            bound_query.source_evidence = copy(bound_query.source_evidence)
        with historical_read_render_scope(None):
            return await _rewrite_for_source_impl(
                bound_query, db, target_dialect=target_dialect,
                security_column_owners=security_column_owners,
                allow_fanout=allow_fanout, source_tables=source_tables,
            )
    evidence = getattr(bound_query, "source_evidence", None)
    if evidence is not None:
        evidence.rendered_source_tables = None
        evidence.rendered_sql = None
        evidence.period_composition = None
        evidence.canonical_sql = None
        evidence.rendered_dialect = None
        evidence.rendered_security_stage = None
    selected_tables: dict[Any, Any] = {}
    rendered = await _rewrite_for_source_impl(
        bound_query, db, target_dialect=target_dialect,
        security_column_owners=security_column_owners,
        allow_fanout=allow_fanout, source_tables=selected_tables,
    )
    if evidence is not None:
        evidence.rendered_source_tables = selected_tables
        evidence.rendered_sql = rendered
        evidence.rendered_dialect = target_dialect
        evidence.rendered_security_stage = "pre_injection"
    return rendered


async def _rewrite_for_source_impl(
    bound_query: BoundQuery,
    db: Any = None,
    *,
    target_dialect: str | None = None,
    security_column_owners: Sequence[SecurityColumnOwner] | None = None,
    allow_fanout: bool = False,
    source_tables: dict[Any, Any] | None = None,
) -> str:
    """
    Build a SQL query against the source table.

    Keep the caller's clauses for passthrough expressions and SELECT *.
    Model references use the already-bound model relation; physical references
    retain their existing table-substitution fallback.

    Otherwise, if resolved measures/dimensions are available, build a proper
    SQL query using physical table/column names.

    ``allow_fanout`` is only for the exact source routing path, which finalizes
    this SQL after security injection with physical measure-row preservation.
    Other callers must retain the default flat-aggregation safety checks.

    ``source_tables`` collects the model-table identities selected by the
    rendering owners for source resolution; SQL names never reconstruct them.
    """
    # F-27: Accept pre-resolved dialect to skip redundant DB lookup.
    if target_dialect is not None:
        _target_dialect = target_dialect
    elif db is not None:
        try:
            _target_dialect = await _resolve_target_dialect(db, bound_query.model.id)
        except Exception:
            _target_dialect = "postgres"
    else:
        _target_dialect = "postgres"
    _connector = _dialect_to_connector(_target_dialect)

    if (bound_query.completed_model_derivation
            and not getattr(bound_query.logical_query, "drill_detail_rows", False)):
        # Before the row filter check: a condition on a name the statement's
        # own nested SELECT publishes is not a condition on the measure.
        from src.rewrite.model_relation import substitute_completed_relation

        return await substitute_completed_relation(
            bound_query, db, target_dialect=_target_dialect,
            security_column_owners=security_column_owners, allow_fanout=allow_fanout,
            source_tables=source_tables,
        )

    measure_filter_references = refuse_unsupported_measure_row_filters(bound_query)
    if measure_filter_references:
        from src.rewrite.model_relation import substitute_model_relation

        query = bound_query.logical_query
        # Bug-10301: COUNT projects only a synthetic __row_count, but its
        # WHERE still reads a bound model measure. Give the existing relation
        # owner that approved input surface; retain the caller's outer SELECT
        # and filters unchanged. A nested SELECT * also expands over model
        # fields, never the count result. Visibility has already been bound.
        relation_bound = replace(
            bound_query,
            resolved_dimensions=bound_query.resolved_dimensions if query.select_star else list((
                bound_query.resolved_dimensions_by_name
                or {d.name: d for d in bound_query.resolved_dimensions}
            ).values()),
            resolved_measures=bound_query.resolved_measures if query.select_star else list((
                bound_query.resolved_measures_by_name
                or {m.name: m for m in bound_query.resolved_measures
                    if getattr(m, "id", None) is not None}
            ).values()),
            # A curation-hidden join key may be read explicitly in WHERE
            # without joining the implicit star projection above.
            resolved_dimensions_by_name={
                **bound_query.resolved_filter_dimensions_by_name,
                **bound_query.resolved_dimensions_by_name,
            },
        )
        served = await substitute_model_relation(
            relation_bound, db, target_dialect=_target_dialect,
            source_tables=source_tables,
            security_column_owners=security_column_owners,
            force_relation=True,
        )
        if served is None:
            names = ", ".join(repr(m.name) for m in measure_filter_references)
            raise SemanticBindingError(
                f"Cannot render the row filter on measure {names} over its "
                "bound model relation."
            )
        return served

    if (getattr(bound_query.logical_query, "drill_detail_rows", False)
            and bound_query.logical_query.has_complex_sql):
        # A continued leaf page is an outer query over the same governed
        # model relation. Anchor-only substitution would lose its join proof.
        if security_column_owners:
            raise SemanticBindingError(
                "Cannot rewrite RLS source SQL through a passthrough shape: "
                "the security owner relation cannot be proven in the source "
                "join plan."
            )
        from src.rewrite.model_relation import substitute_model_relation

        served = await substitute_model_relation(
            bound_query, db, target_dialect=_target_dialect, source_tables=source_tables,
        )
        if served is None:
            from src.drill.semantic_builder import DrillSemanticError

            raise DrillSemanticError(
                "DRILL_DIMENSION_MULTIPLIES_MEASURE",
                "The continued drill-through cannot prove its contributing "
                "value rows over the model relation.",
            )
        return served

    ordinary_passthrough = (
        getattr(bound_query, "has_passthrough_expressions", False)
        and await _ordinary_bound_passthrough(bound_query, db)
    )
    if _passthrough_over_model(bound_query, ordinary=ordinary_passthrough):
        if security_column_owners or any(
            getattr(f, "mandatory", False) for f in bound_query.resolved_filters
        ):
            # Bug-12393: prove the owners inside the model relation, never
            # against the flattened outer query. The router still applies
            # the live predicate to every physical scan of this statement.
            # Bug-13084: a persona default filter is a row predicate of the
            # same scoped model, so it is served inside that relation or the
            # statement is refused; the anchor substitution below drops it.
            from src.rewrite.model_relation import substitute_model_relation

            served = await substitute_model_relation(
                bound_query, db, target_dialect=_target_dialect,
                source_tables=source_tables,
                security_column_owners=security_column_owners,
            )
            if served is not None:
                return served
            raise SemanticBindingError(
                "Cannot rewrite secured source SQL through a passthrough shape: "
                "the persona's row scope cannot be proven in the source "
                "join plan."
            )
        # Power BI DirectQuery filter folding (owner test 2026-09-30): serve
        # the statement with the derived-table columns its enclosing query
        # never reads pruned, the same parse the checks, fact-group selection
        # and receipt use (model_relation.parse_passthrough). Every path below
        # then runs exactly the statement that was checked.
        from src.rewrite.model_relation import parse_passthrough
        _lq = bound_query.logical_query
        if dialect_capability(getattr(_lq, "input_dialect", None), CANONICAL):
            try:
                _unpruned_tree = raw_query_statement(_lq)
                _pruned_tree = parse_passthrough(_lq.raw_query, "postgres", statement=_unpruned_tree)
                _pruned = _pruned_tree.sql(dialect="postgres")
                _unpruned = _unpruned_tree.sql(dialect="postgres")
                # Replace only when a projection was actually dropped, so shapes
                # with nothing to prune keep their byte-identical SQL.
                if _pruned != _unpruned:
                    import dataclasses as _dc

                    pruned_query = _dc.replace(_lq, raw_query=_pruned)
                    retain_raw_query_statement(pruned_query, _pruned_tree)
                    bound_query = _dc.replace(bound_query, logical_query=pruned_query)
            except Exception:  # noqa: BLE001 - unparseable text keeps its path below
                pass
        # Bug-10286: when the statement references a model field that is not
        # an anchor-table column of the same name (a joined or calendar
        # dimension, a renamed field), serve it over the model relation so the
        # field binds through the semantic model instead of reaching the
        # source unbound. Shapes the anchor serves keep the substitution below.
        from src.rewrite.model_relation import substitute_model_relation
        served = await substitute_model_relation(
            bound_query, db, target_dialect=_target_dialect, source_tables=source_tables,
        )
        if served:
            return served
        # Passthrough: raw SQL kept as-is, but substitute semantic table
        # names with physical names so the query can execute against the DB.
        rewritten = await _substitute_table_names(bound_query, db, _connector, source_tables=source_tables)
        if rewritten:
            return rewritten
        # Bug-904: apply dialect translation so passthrough SQL is not returned
        # in PostgreSQL syntax when the target is a different connector.
        return _translate_raw_sql(
            bound_query.logical_query.raw_query, _target_dialect,
            getattr(bound_query.logical_query, "input_dialect", "postgres"),
        )
    if bound_query.logical_query.select_star:
        from src.rewrite.model_relation import _model_reference_names

        query = bound_query.logical_query
        tree = raw_query_statement(query)
        if not model_table_ids(tree, _model_reference_names(bound_query)):
            # Internal physical callers keep their existing fallback. Public
            # physical FROM references are still refused by the binder.
            if security_column_owners:
                raise SemanticBindingError(
                    "Cannot rewrite RLS SELECT * source SQL: the security owner "
                    "relation could not be proven in the source join plan."
                )
            substituted = await _substitute_table_names(
                bound_query, db, _connector, source_tables=source_tables,
            )
            return substituted or _translate_raw_sql(
                query.raw_query, _target_dialect, query.input_dialect,
            )
        return await _build_persona_star_sql(
            bound_query, db, _connector, _target_dialect,
            security_column_owners=security_column_owners,
            source_tables=source_tables,
        )
    from_tables = getattr(bound_query.logical_query, "from_tables", [])
    if db is not None and (bound_query.resolved_measures or bound_query.resolved_dimensions or from_tables):
        rewritten = await _build_source_sql(
            bound_query,
            db,
            target_dialect=_target_dialect,
            security_column_owners=security_column_owners,
            allow_fanout=allow_fanout,
            source_tables=source_tables,
        )
        if ordinary_passthrough:
            # Record that execution uses the rendered governed source graph.
            bound_query.has_passthrough_expressions = False
        return rewritten
    # Final fallback: still try table name substitution before returning raw.
    rewritten = await _substitute_table_names(bound_query, db, _connector, source_tables=source_tables)
    if rewritten:
        return rewritten
    if security_column_owners:
        raise SemanticBindingError(
            "Cannot rewrite RLS source SQL: no owner-aware source join plan "
            "could be built."
        )
    # Bug-904: apply dialect translation so the final raw-query fallback is not
    # returned in PostgreSQL syntax when the target is a different connector.
    return _translate_raw_sql(
            bound_query.logical_query.raw_query, _target_dialect,
            getattr(bound_query.logical_query, "input_dialect", "postgres"),
        )



async def _build_persona_star_sql(
    bound_query: BoundQuery,
    db: Any,
    connector: str = "postgresql",
    target_dialect: str = "postgres",
    *,
    security_column_owners: Sequence[SecurityColumnOwner] | None = None,
    source_tables: dict[Any, Any] | None = None,
) -> str:
    """Expand every model ``SELECT *`` to its explicit bound projection.

    The binder's resolved fields are authoritative even without persona/CLS
    narrowing: a physical column added after deployment is not a model field.
    This builds an explicit projection of those dimensions and measures,
    spanning the base (fact) table
    AND any joined dimension tables, then resolves WHERE/GROUP BY/ORDER BY
    against that allowed set.

    Binding has already resolved visibility. A missing physical mapping or
    unsupported expression is a rendering failure, never a second column-security
    verdict. The complete sort and pagination must survive or the query fails.
    """
    def _unrenderable(ref_name: str = "projection", *, reason: str | None = None) -> NoReturn:
        raise SemanticBindingError(
            f"Cannot render bound SELECT *: unresolved {ref_name!r}"
            + (f" ({reason})" if reason else "")
            + ".",
            reason=reason,
        )

    # F-013-01 residual (Lane A2): resolve the base table + physical columns +
    # UDAs from the DEPLOYED snapshot for a deployed model (live ORM only for an
    # undeployed model). A draft table/column/UDA edit must not change a deployed
    # persona star before the next deploy. Fail-closed: a deployed model whose
    # snapshot cannot resolve yields no base table -> reject (never a raw star).
    from src.rewrite.snapshot_graph_resolvers import (
        resolve_base_table,
        resolve_columns_by_id,
        resolve_dimensions_by_name,
        resolve_udas_by_id,
    )

    base_table = await resolve_base_table(
        bound_query.model,
        db,
        deployed_shape=getattr(bound_query, "deployed_shape", None),
        bound_query=bound_query,
    )
    if base_table is None:
        # Missing physical storage cannot degrade to an unbound raw star.
        _unrenderable()

    # The binder keeps filter-only dimensions outside the star projection.
    # Their identities still determine physical columns and required joins.
    projected_fields = list(bound_query.resolved_dimensions) + list(bound_query.resolved_measures)
    bound_dimensions = {field.name: field for field in bound_query.resolved_dimensions}
    bound_dimensions.update({
        field.name: field
        for field in (bound_query.resolved_filter_dimensions_by_name or {}).values()
    })
    filter_dimensions = {name.casefold(): field for name, field in bound_dimensions.items()}
    private_filter_names = {
        filter_.dimension_name for filter_ in bound_query.resolved_filters
        if filter_.mandatory and filter_.dimension_name not in bound_dimensions
    }
    private_filter_dimensions = await resolve_dimensions_by_name(
        bound_query.model, db, private_filter_names,
        deployed_shape=bound_query.deployed_shape,
    )
    filter_only_fields = []
    projected_names = {field.name.casefold() for field in projected_fields}
    filter_only_names = set()
    for filter_ in bound_query.resolved_filters:
        if filter_.mandatory and filter_.dimension_name in private_filter_names:
            if filter_.dimension_name not in private_filter_dimensions:
                _unrenderable(filter_.dimension_name, reason=STAR_SPANS_UNJOINED_TABLES)
            continue
        field = filter_dimensions.get(filter_.dimension_name.casefold())
        if field is None:
            _unrenderable(filter_.dimension_name, reason=STAR_SPANS_UNJOINED_TABLES)
        if field.name.casefold() not in projected_names | filter_only_names:
            filter_only_fields.append(field)
            filter_only_names.add(field.name.casefold())

    # ORDER BY may read a curation-hidden field that SELECT * does not project.
    # Use its already-bound identity for physical resolution.
    sort_only_fields = []
    raw_order = None
    has_order = bool(
        getattr(bound_query.logical_query, "order_by", None)
        or getattr(bound_query.logical_query, "has_unresolvable_order", False)
    )
    resolved_order = getattr(bound_query, "resolved_order", None) if has_order else None
    if getattr(bound_query.logical_query, "has_unresolvable_order", False):
        raw_order = _extract_raw_order_node(bound_query.logical_query)
        if raw_order is None:
            _unrenderable("ORDER BY")
        sort_names = (
            iter(resolved_order.dimensions)
            if resolved_order is not None
            else (column.name for column in raw_order.find_all(exp.Column))
        )
    else:
        sort_names = (
            iter(resolved_order.dimensions)
            if resolved_order is not None
            else (name for name, _ in bound_query.logical_query.order_by or [])
        )
    for name in sort_names:
        field = filter_dimensions.get(name.casefold())
        if field is not None and field.name.casefold() not in projected_names | filter_only_names:
            sort_only_fields.append(field)
            filter_only_names.add(field.name.casefold())

    # Private policy fields can require additional joins, but only a bound
    # user field can supply a name or type to a user-authored clause.
    public_fields = [*projected_fields, *filter_only_fields, *sort_only_fields]
    fields = [*public_fields, *private_filter_dimensions.values()]
    public_col_ids = {src for obj in public_fields if (src := getattr(obj, "source_column_id", None))}
    col_ids = {src for obj in fields if (src := getattr(obj, "source_column_id", None))}
    uda_ids = {uid for obj in fields if (uid := getattr(obj, "user_defined_attribute_id", None))}
    private_calc_table_ids = {
        table_id
        for dimension in private_filter_dimensions.values()
        if getattr(dimension, "calc_expression", None)
        for table_id in (getattr(dimension, "calc_expression_tables", None) or [])
    }

    if not col_ids and not uda_ids:
        # Nothing allowed resolves to a physical column or UDA — reject.
        _unrenderable()

    columns_by_id: dict = await resolve_columns_by_id(
        bound_query.model,
        db,
        col_ids,
        deployed_shape=getattr(bound_query, "deployed_shape", None),
    )
    uda_by_id: dict = await resolve_udas_by_id(
        bound_query.model,
        db,
        uda_ids,
        deployed_shape=getattr(bound_query, "deployed_shape", None),
    )

    # Load the graph to qualify the explicit persona-scoped projection,
    # including allowed columns on joined dimension tables.
    model_tables_by_id, joins, all_columns_by_id, _uda_graph = await _load_model_graph(
        bound_query, db, uda_ids,
    )
    # Merge the targeted UDA load (allowed objects) with the graph UDAs so
    # joined-table UDAs are also resolvable.
    for _uid, _ua in (_uda_graph or {}).items():
        uda_by_id.setdefault(_uid, _ua)

    # A persona-star projection still follows the selected FactGroup's
    # request-local physical occurrence. Keep Join endpoints keyed by their
    # actual ids, and overlay only unambiguous inherited canonical columns.
    (
        _fact_group_table_ids,
        _fact_group_anchor,
        joins,
        tables_by_id,
        all_columns_by_id,
        selected_table_occurrences,
    ) = bind_selected_fact_group_graph(
        bound_query,
        model_tables_by_id,
        joins,
        all_columns_by_id,
        referenced_column_ids=col_ids,
        referenced_table_ids={getattr(base_table, "id", None)} | private_calc_table_ids,
        referenced_uda_ids=uda_ids,
        uda_by_id=uda_by_id,
    )
    selected_base_table = lookup_selected_table_occurrence(
        getattr(base_table, "id", None),
        tables_by_id,
        selected_table_occurrences,
    )
    if selected_base_table is None:
        raise SemanticBindingError(
            "Cannot rewrite persona SELECT *: the base table is outside "
            "the selected fact group or has an ambiguous occurrence."
        )
    base_table = selected_base_table
    scoped_table_tokens = {str(table_id) for table_id in tables_by_id}
    all_columns_by_id = {
        column_id: column
        for column_id, column in all_columns_by_id.items()
        if str(getattr(column, "model_table_id", None)) in scoped_table_tokens
    }
    columns_by_id = {
        column_id: all_columns_by_id[column_id]
        for column_id in col_ids
        if column_id in all_columns_by_id
    }

    # Resolve a stable alias per table. The base table keeps its model alias
    # (or "base"); joined tables use their model alias (or a deterministic
    # fallback). Mirrors the aliasing in ``_build_source_sql``.
    alias_by_table_id: dict = {}

    def _alias_for(table_id: Any) -> str:
        a = alias_by_table_id.get(table_id)
        if a:
            return a
        tbl = tables_by_id.get(table_id)
        if str(table_id) == str(base_table.id):
            a = (getattr(tbl, "alias", None) if tbl else None) or getattr(base_table, "alias", None) or "base"
        else:
            a = (getattr(tbl, "alias", None) if tbl else None) or f"t_{len(alias_by_table_id)}"
        alias_by_table_id[table_id] = a
        return a

    _alias_for(base_table.id)

    # Build the explicit column list across base + joined relations, and the
    # semantic-name → qualified-physical map for WHERE/GROUP BY/ORDER BY.
    seen: set[str | tuple[str, str, str]] = set()
    select_parts: list[str] = []
    # Tables (besides base) that the projection / clauses require a JOIN to.
    security_owner_table_ids = _resolve_security_owner_table_ids(
        security_column_owners, tables_by_id,
        joins=joins, base_table_id=base_table.id,
        columns_by_id=all_columns_by_id,
    )
    required_table_ids: set = {base_table.id} | security_owner_table_ids
    # semantic name (lower) → qualified physical reference ("alias"."col" or
    # a UDA expression). Spans base + joined relations.
    name_to_physical: dict[str, str] = {}
    # Bug-6123: semantic name (lower) → source column type, so the persona-star
    # WHERE renderer applies the SAME numeric-literal typing the general path
    # enforces (a numeric filter value against an INT/NUMERIC column must render
    # as a bare token, never a quoted string, or it silently mis-compares on a
    # strictly-typed connector). Populated alongside name_to_physical.
    name_to_coltype: dict[str, str] = {}
    # lowercase physical column name → qualified physical reference, for the
    # raw-ORDER-BY reconstruction path (column names only, no object ids).
    colname_to_physical: dict[str, str] = {}
    private_filter_fields: dict[str, tuple[str, str | None]] = {}
    calculated_filters: list[tuple[str, str, set[Any]]] = []

    for obj in fields:
        private = obj is private_filter_dimensions.get(obj.name)
        projected = not private and obj.name.casefold() in projected_names
        src_id = getattr(obj, "source_column_id", None)
        col = columns_by_id.get(src_id) or all_columns_by_id.get(src_id) if src_id else None
        if col is not None:
            _t_id = col.model_table_id
            if _t_id not in tables_by_id and str(_t_id) != str(base_table.id):
                # Column maps to a table outside the model graph — cannot
                # qualify or join it safely. Skip projection (still allowed
                # for clause resolution only if it is the base table).
                continue
            _alias = _alias_for(_t_id)
            required_table_ids.add(_t_id)
            _qualified = _column_sql(_alias, col.column_name)
            _col_dtype = getattr(col, "data_type", None)
            if private:
                private_filter_fields[obj.name] = (_qualified, _col_dtype)
                continue
            name_to_physical.setdefault(obj.name.lower(), _qualified)
            if _col_dtype is not None:
                name_to_coltype.setdefault(obj.name.lower(), _col_dtype)
            colname_to_physical.setdefault(col.column_name.lower(), _qualified)
            # A bound model field remains a distinct output even when another
            # allowed field uses the same source column (including variants).
            # Dropping that alias also removes it from materialized pockets.
            _proj_key = (str(_t_id), col.column_name, obj.name)
            if projected and _proj_key not in seen:
                seen.add(_proj_key)
                select_parts.append(
                    render(_aliased(_qualified, obj.name))
                    if col.column_name != obj.name
                    else _qualified
                )
            continue
        calc_expression = getattr(obj, "calc_expression", None)
        if private and calc_expression:
            try:
                calc_owner_ids = _calculated_filter_owner_ids(obj, tables_by_id, selected_table_occurrences)
            except SemanticBindingError:
                _unrenderable(obj.name, reason=STAR_SPANS_UNJOINED_TABLES)
            required_table_ids.update(calc_owner_ids)
            calculated_filters.append((obj.name, calc_expression, calc_owner_ids))
            continue
        uid = getattr(obj, "user_defined_attribute_id", None)
        if uid and uid in uda_by_id:
            uda = uda_by_id[uid]
            owner_table = lookup_selected_table_occurrence(
                getattr(uda, "table_id", None),
                tables_by_id,
                selected_table_occurrences,
            )
            if owner_table is None:
                raise SemanticBindingError(
                    "Cannot rewrite persona SELECT *: a UDA owner is "
                    "outside the selected fact group or ambiguous."
                )
            _t_id = owner_table.id
            if _t_id not in tables_by_id and str(_t_id) != str(base_table.id):
                continue
            _alias = _alias_for(_t_id)
            required_table_ids.add(_t_id)
            if private or obj.name not in seen:
                # F-006-02: stored UDA expressions may carry backtick quoting
                # (BigQuery/MySQL style, e.g. EXTRACT(YEAR FROM `full_date`))
                # from legacy/imported rows. sqlglot's postgres parser rejects
                # backticks (ParseError); normalise to PG-canonical, qualify
                # against the owning table's alias, and on any residual parse
                # failure reject (never raw SELECT *) so a hidden column is
                # never read.
                try:
                    rendered = _render_uda_expression(
                        expression=uda.expression,
                        table_alias=_alias,
                        target_dialect="postgres",
                    )
                    physical = _paren_sql(rendered)
                    if private:
                        private_filter_fields[obj.name] = (physical, getattr(uda, "output_data_type", None))
                    else:
                        seen.add(obj.name)
                        if projected:
                            select_parts.append(render(_aliased(physical, obj.name)))
                        name_to_physical.setdefault(obj.name.lower(), physical)
                except SemanticBindingError:
                    raise
                except Exception:
                    _unrenderable(obj.name)

    # Bug-8615 / L3-CH-001: a persona/CLS star may project only fact columns,
    # but its deployed population is still defined by mandatory joins. Apply
    # the same closure used by ordinary source and aggregate builders before
    # deciding whether the FROM clause can remain base-only.
    required_table_ids = augment_required_table_ids(
        required_table_ids, joins, table_ids=tables_by_id,
    )
    if required_table_ids is None:
        _unrenderable("(population-defining join)")
    for _table_id in required_table_ids:
        _alias_for(_table_id)

    if not select_parts:
        # A missing bound projection cannot degrade to an unbound raw star.
        _unrenderable()

    # Build the FROM clause. When every allowed/required column lives on the
    # base table, a single-table FROM is correct (and identical to the prior
    # behaviour). When allowed columns span joined tables, build the join
    # graph so those columns can be qualified and read — without reverting to
    # a raw star.
    if required_table_ids - {base_table.id}:
        selected_joins = []
        from_clause = _build_joined_from_clause(
            base_table_id=base_table.id,
            required_table_ids=required_table_ids,
            joins=joins,
            tables_by_id=tables_by_id,
            columns_by_id=all_columns_by_id,
            alias_by_table_id=alias_by_table_id,
            connector="postgresql",
            source_tables=source_tables,
            selected_joins=selected_joins,
        )
        if not from_clause:
            # The persona-allowed columns span tables that cannot be joined.
            # Refuse rather than read them via a raw star.
            _unrenderable("(joined dimension)", reason=STAR_SPANS_UNJOINED_TABLES)
        star_source: exp.Expression = _from_text(from_clause)
        bound_query.source_evidence.join_ids = _rendered_join_ids(selected_joins)
    else:
        star_source = registered_relation(base_table.physical_name, _alias_for(base_table.id))
        if source_tables is not None:
            source_tables[base_table.id] = base_table
        bound_query.source_evidence.join_ids = []
    for name, expression, owner_ids in calculated_filters:
        try:
            private_filter_fields[name] = _render_calc_filter(
                expression, all_columns_by_id, alias_by_table_id,
                model_tables_by_id=model_tables_by_id, tables_by_id=tables_by_id,
                selected_table_occurrences=selected_table_occurrences, owner_ids=owner_ids,
            )
        except SemanticBindingError:
            _unrenderable(name)
    sql = render(_select(
        select_parts, star_source,
        distinct=bool(getattr(bound_query.logical_query, "has_distinct", False)),
    ))

    # Stars use the same WHERE owner as ordinary source SQL. In particular,
    # raw OR/function predicates and mandatory persona defaults must survive.
    lq = bound_query.logical_query
    def _star_physical(name: str, *, pg_canonical: bool = True) -> str | None:
        return name_to_physical.get(name.lower()) or colname_to_physical.get(name.lower())

    expressions = {**colname_to_physical, **name_to_physical}
    public_columns = [column for col_id, column in columns_by_id.items() if col_id in public_col_ids]
    column_types = {column.column_name.lower(): getattr(column, "data_type", None)
                    for column in public_columns}
    column_types.update(name_to_coltype)
    for filter_ in bound_query.resolved_filters:
        name = filter_.dimension_name
        if filter_.mandatory and name in private_filter_names:
            if name not in private_filter_fields:
                _unrenderable(name, reason=STAR_SPANS_UNJOINED_TABLES)
            continue
        physical = name_to_physical.get(name.lower())
        if physical is None:
            _unrenderable(name, reason=STAR_SPANS_UNJOINED_TABLES)
        expressions[name] = physical
        column_types[name] = name_to_coltype.get(name.lower())
    for field in [*bound_query.resolved_dimensions, *bound_query.resolved_measures]:
        physical = _star_physical(field.name)
        if physical is not None:
            expressions[field.name] = physical
            column_types[field.name] = column_types.get(field.name.lower())
    qualified_types = {(_alias_for(column.model_table_id).lower(), column.column_name.lower()):
                       getattr(column, "data_type", None) for column in public_columns}
    sql = _build_where_clause(
        sql, bound_query,
        dimensions_by_name={field.name: field for field in bound_query.resolved_dimensions},
        _order_measures=[], field_expr_by_name=expressions,
        filter_col_type_by_name=column_types, _get_phys_expr=_star_physical,
        _get_col_type=lambda name: column_types.get(name.lower()),
        _get_col_type_for_field=lambda node: qualified_types.get((node.table.lower(), node.name.lower()))
        or column_types.get(node.name.lower()),
        target_dialect=target_dialect,
        private_filter_fields=private_filter_fields,
    )

    # Render the bound grain; an absent physical mapping cannot become raw SQL.
    grain = getattr(lq, "grain", None) or []
    if grain:
        group_parts = []
        for g in grain:
            phys = name_to_physical.get(g.lower())
            if not phys:
                _unrenderable(g)
            group_parts.append(phys)
        if group_parts:
            sql = _append(sql, exp.Group(expressions=[fragment(part) for part in group_parts]))

    # Translate the bound sort exactly; an unavailable mapping is a rendering
    # error. Dropping the sort or pagination would change the user's request.
    if getattr(lq, "has_unresolvable_order", False):
        excluded_sort_column = False
        def _qualify_order(node):
            nonlocal excluded_sort_column
            if isinstance(node, exp.Column):
                phys = _star_physical(node.name)
                if phys is None:
                    excluded_sort_column = True
                    return node
                return sqlglot.parse_one(phys, read="postgres")
            return node

        qualified_order = guard_query_divisions(raw_order).transform(_qualify_order)
        if excluded_sort_column:
            _unrenderable("ORDER BY")
        sql = _append(sql, qualified_order)
    else:
        order_parts = []
        for col_name, direction in getattr(lq, "order_by", None) or []:
            phys = _star_physical(col_name)
            if phys is None:
                _unrenderable(col_name)
            order_parts.append(sort_item(fragment(phys), direction))
        if order_parts:
            sql = _append(sql, exp.Order(expressions=order_parts))

    sql = _append(sql, *_page(lq.limit, lq.offset))

    if dialect_capability(target_dialect, CANONICAL):
        return _transpile_to_dialect(sql, target_dialect)

    from src.rewrite.table_resolution import source_type_schema

    # UDA operands can use deployed physical columns outside the star's
    # projection. The selected fact-group graph supplies their types.
    schema = source_type_schema(tables_by_id, all_columns_by_id)
    return _transpile_to_dialect(sql, target_dialect, schema=schema)



async def _population_star_from_clause(
    bound_query: BoundQuery, db: Any, base_table: Any,
) -> _PopulationSourceGraph:
    """Carry the model's mandatory population joins into an unrestricted star.

    A raw SELECT * has no bound projection inventory, but replacing its model
    relation with only the anchor fact table changes rows for models with
    population-defining joins. Resolve the selected source graph and return its
    closure for the caller's FROM renderer; fail closed if a required edge is
    absent.
    """
    tables_by_id, joins, columns_by_id, uda_by_id = await _load_model_graph(
        bound_query, db, set(),
    )
    (
        _selected_table_ids,
        _selected_anchor,
        selected_joins,
        tables_by_id,
        columns_by_id,
        selected_occurrences,
    ) = bind_selected_fact_group_graph(
        bound_query,
        tables_by_id,
        joins,
        columns_by_id,
        referenced_table_ids={getattr(base_table, "id", None)},
        uda_by_id=uda_by_id,
    )
    selected_base = lookup_selected_table_occurrence(
        getattr(base_table, "id", None), tables_by_id, selected_occurrences,
    )
    if selected_base is None:
        raise SemanticBindingError(
            "Cannot rewrite SELECT *: the base table is outside the selected "
            "fact group or has an ambiguous occurrence."
        )
    required_table_ids = augment_required_table_ids(
        {selected_base.id}, selected_joins, table_ids=tables_by_id,
    )
    if required_table_ids is None:
        raise SemanticBindingError(
            "Cannot rewrite SELECT *: a population-defining join is absent "
            "from the deployed source graph."
        )
    alias_by_table_id: dict[Any, str] = {}
    for table_id, table in tables_by_id.items():
        alias = getattr(table, "alias", None)
        if not alias:
            alias = "base" if str(table_id) == str(selected_base.id) else f"t_{len(alias_by_table_id)}"
        alias_by_table_id[table_id] = str(alias)
    return _PopulationSourceGraph(
        base_table_id=selected_base.id,
        required_table_ids=required_table_ids,
        joins=list(selected_joins),
        tables_by_id=tables_by_id,
        columns_by_id=columns_by_id,
        alias_by_table_id=alias_by_table_id,
    )


async def _substitute_table_names(
    bound_query: BoundQuery,
    db: Any,
    connector: str = "postgresql",
    *,
    source_tables: dict[Any, Any] | None = None,
) -> str | None:
    """Replace semantic table names with physical table names in raw SQL.
    Model projection stars are expanded by the bound projection owners.
    Returns None if substitution cannot be performed."""
    if db is None:
        return None

    from_tables = getattr(bound_query.logical_query, "from_tables", [])
    # Even if from_tables is empty (e.g. malformed AST from WARN-mode parse),
    # proceed if the raw SQL contains the model slug — we can still substitute.
    model_slug_check = (getattr(bound_query.model, "slug", "") or "").lower()
    if not from_tables and model_slug_check and model_slug_check not in bound_query.logical_query.raw_query.lower():
        return None

    # F-013-01 residual (Lane A2): resolve the physical tables from the DEPLOYED
    # snapshot for a deployed model (live ORM only for undeployed). A draft
    # physical-name change must not alter production table substitution before
    # the next deploy. Fail closed: a deployed model with an unresolvable
    # snapshot yields no tables -> return None (no substitution).
    from src.rewrite.snapshot_graph_resolvers import resolve_all_tables
    try:
        all_tables = await resolve_all_tables(
            bound_query.model,
            db,
            deployed_shape=getattr(bound_query, "deployed_shape", None),
        )
    except DeployedSnapshotUnavailableError:
        # Bug-7981: a BLOCKED deployment must stay loud on every rewrite path.
        # Returning None here means "no substitution", which sends the raw
        # SEMANTIC table name to the source instead of failing closed — the
        # exact fail-open the typed error exists to prevent.
        raise
    except Exception:
        return None

    if not all_tables:
        return None

    # Pick the base/fact table for substitution.  Prefer the fact table;
    # fall back to the first table in canonical order if no fact table exists.
    # Bug-8605: through the shared rule rather than a fourth local copy of it —
    # a second, independent anchor expression is how these sites drift apart.
    from shared.semantic.graph_order import pick_anchor_table

    base_table = pick_anchor_table(all_tables)

    # Build a set of names to match against the SQL table reference.
    # Only match the MODEL SLUG — NOT the display name (which can collide
    # with real physical table names, causing wrong-table substitution —
    # Bug-7915) and NOT individual table aliases.  Dim tables referenced by
    # their physical names (e.g. demo_data.dim_payment_status) should not
    # be substituted.
    from src.rewrite.model_relation import _is_projection_star, _model_reference_names

    match_names = _model_reference_names(bound_query)

    # Use regex-based replacement for the table-name swap itself (avoids a
    # full-statement sqlglot rewrite at this stage and keeps the SQL byte-exact
    # except for the FROM/JOIN table reference).
    #
    # Bug-5339 / Bug-5340: substitute the physical table in PostgreSQL-CANONICAL
    raw = bound_query.logical_query.raw_query

    # Bug-7915 / Codex gate: AST-based table substitution.  Substitute only
    # exp.Table identifier nodes whose name matches the model slug (from
    # match_names).  This inherently protects string literals, dollar-quoted
    # strings, E-strings, and comments -- the structural boundary the
    # Codex review requires.  Falls back to the regex path ONLY when the
    # AST parse fails (and even then only for non-string-literal-quoting
    # dialects where un-transpiled PG SQL is acceptable).
    _input_dialect = getattr(
        bound_query.logical_query, "input_dialect", "postgres",
    )
    _sub_dialect = _connector_to_dialect(connector)

    # Bug-7915 / Codex gate: AST-based table substitution for ALL targets.
    # Substitute only exp.Table identifier nodes whose name matches the
    # model slug. This structural boundary inherently protects string
    # literals, dollar-quoted strings, E-strings, and comments.

    # Codex gate R2 finding 4: track whether _replace_table actually fired
    # so a no-op substitution returns None (byte-identical-when-off).
    _sub_fired = False
    population_result: _PopulationSourceGraph | None = None
    population_from: str | None = None
    star_closure_needed = False
    star_model_ids: set[int] = set()

    def _replace_table(node):
        nonlocal _sub_fired
        if isinstance(node, exp.Table):
            # Bug-10293: a CTE that shadows the model name is not the model.
            if id(node) in _model_ids:
                # Codex gate R3 finding 3: identity mapping (slug ==
                # physical table name) is a semantic no-op; skip to
                # preserve byte-identical-when-off.
                physical = registered_relation(base_table.physical_name)
                _node_full = physical_table_key(node, _input_dialect or "postgres")
                _phys_full = physical_table_key(physical, connector)
                needs_population = star_closure_needed and id(node) in star_model_ids
                if _node_full == _phys_full and not needs_population:
                    return node  # Identity: no change needed.
                _sub_fired = True
                if needs_population:
                    base_alias = population_result.alias_by_table_id[population_result.base_table_id]
                    inner_select = sqlglot.parse_one(render(_select(
                        [exp.Column(this=exp.Star(), table=_ident(base_alias))],
                        _from_text(population_from),
                    )), read="postgres")
                    # Keep the model/explicit alias so qualified outer references
                    # continue to bind to the wrapped model relation.
                    alias = node.args.get("alias") or exp.TableAlias(
                        this=exp.to_identifier(node.name, quoted=True),
                    )
                    return exp.Subquery(this=inner_select, alias=alias)
                # Codex gate R3 finding 2: preserve the table alias.
                physical.set("alias", node.args.get("alias"))
                return physical
        return node

    try:
        # The whole statement is the caller's own text: every division in it
        # follows the query's division rule, as on the other routes.
        tree = guard_query_divisions(raw_query_statement(bound_query.logical_query))

        if dialect_capability(_input_dialect, AUTHORED_WEEK_REWRITE) and _sub_dialect != _input_dialect:
            from shared.sqlglot_compat import rewrite_bigquery_week_to_postgres
            from sqlglot.schema import MappingSchema

            # Reuse the binder's declared semantic types and its pinned
            # snapshot for physical anchor columns; never guess from names.
            types = dict(getattr(bound_query, "dim_type_by_name", None) or {})
            shape = getattr(bound_query, "deployed_shape", None)
            for column in (getattr(shape, "columns_by_id", None) or {}).values():
                if (str(column.get("model_table_id")) == str(base_table.id)
                        and column.get("data_type")):
                    types.setdefault(column["column_name"], column["data_type"])
            schema = MappingSchema(dialect=_sub_dialect)
            model_ids = model_table_ids(tree, match_names)
            for table in tree.find_all(exp.Table):
                if id(table) in model_ids:
                    schema.add_table(table, column_mapping=types)
            try:
                tree = rewrite_bigquery_week_to_postgres(
                    tree, target_dialect=_sub_dialect, schema=schema,
                )
            except ValueError as exc:
                raise PassthroughTranspileError(str(exc)) from exc

        _model_ids = model_table_ids(tree, match_names)
        if source_tables is not None and _model_ids:
            if any(id(table) not in _model_ids for table in physical_table_nodes(tree)):
                raise SemanticBindingError("Cannot trace a source identity for an unbound table reference.")
            source_tables[base_table.id] = base_table
        star_model_ids = {
            id(table)
            for table in tree.find_all(exp.Table)
            if id(table) in _model_ids
            and (select := table.find_ancestor(exp.Select)) is not None
            and any(
                _is_projection_star(projection)
                and (
                    isinstance(projection, exp.Star)
                    or projection.table.lower() == table.alias_or_name.lower()
                )
                for projection in select.expressions
            )
        }
        if star_model_ids:
            # Unrestricted SELECT * still reads the model's complete row
            # population. Anchor-only physical substitution silently drops
            # mandatory inner joins. Wrap only the model sources read by a
            # model star, retaining the anchor schema across those joins.
            population_result = await _population_star_from_clause(
                bound_query, db, base_table,
            )
            star_closure_needed = (
                population_result.required_table_ids
                != {population_result.base_table_id}
            )
            if star_closure_needed:
                selected_joins: list[Any] = []
                population_from = _build_joined_from_clause(
                    base_table_id=population_result.base_table_id,
                    required_table_ids=population_result.required_table_ids,
                    joins=population_result.joins,
                    tables_by_id=population_result.tables_by_id,
                    columns_by_id=population_result.columns_by_id,
                    alias_by_table_id=population_result.alias_by_table_id,
                    connector="postgresql",
                    selected_joins=selected_joins,
                    source_tables=source_tables,
                )
                if not population_from:
                    raise SemanticBindingError(
                        "Cannot rewrite SELECT *: population-defining source "
                        "joins cannot be rendered."
                    )
        tree = tree.transform(_replace_table, copy=False)
        if not _sub_fired:
            return None  # No table matched: byte-identical-when-off.

        _norm_input = (_input_dialect or "postgres").lower()
        if _norm_input == "postgresql":
            _norm_input = "postgres"
        canonical = dialect_capability(_norm_input, CANONICAL) or (
            dialect_capability(_norm_input, AUTHORED_WEEK_REWRITE) and _sub_dialect != _norm_input
        )
        from src.rewrite.table_resolution import source_type_schema

        shape_columns = getattr(getattr(bound_query, "deployed_shape", None), "columns_by_id", None)
        type_schema = (
            source_type_schema({table.id: table for table in all_tables}, shape_columns)
            if shape_columns else None
        )
        if type_schema is None and tree.find(exp.Array) is not None:
            type_tables, _type_joins, type_columns, _type_udas = await _load_model_graph(bound_query, db, set())
            type_schema = source_type_schema(type_tables, type_columns)
        result = _render_for_dialect(
            tree, _sub_dialect, pg_canonical=canonical,
            schema=type_schema, input_dialect=_norm_input,
        )
    except (PassthroughTranspileError, SemanticBindingError):
        raise
    except Exception:
        # AST parse failed. For BQ/Spark the downstream fail-loud policy
        # catches unparseable SQL via _translate_raw_sql.
        return None

    return result



async def _build_no_columns_sql(
    bound_query: BoundQuery,
    db: Any,
    target_dialect: str,
    *,
    security_column_owners: Sequence[SecurityColumnOwner] | None = None,
    allow_fanout: bool = False,
    source_tables: dict[Any, Any] | None = None,
) -> str:
    """Build SQL for a query that resolves to no physical columns/UDAs.

    Covers SELECT TRUE / SELECT COUNT(*) and single-table passthrough by
    substituting the semantic FROM table with the model's physical base
    table.  Always returns a final-transpiled SQL string. A statement that
    reads the model is refused when its source tables cannot be substituted:
    the model name never reaches the source.
    """
    def _final_transpile(pg_sql: str) -> str:
        return _transpile_to_dialect(pg_sql, target_dialect)

    def _relation_free_statement() -> str:
        """The caller's statement reads no relation: translate it from its
        input dialect, through the one raw-statement translator."""
        return _translate_raw_sql(
            bound_query.logical_query.raw_query, target_dialect,
            getattr(bound_query.logical_query, "input_dialect", "postgres"),
        )

    from_tables = getattr(bound_query.logical_query, "from_tables", [])
    # For single-table queries with no resolvable columns (e.g.
    # SELECT TRUE, SELECT COUNT(*)), substitute the semantic table
    # name with the model's physical base table.
    base_table = None
    if len(from_tables) <= 1:
        # F-013-01 residual (Lane A2): resolve the base table from the DEPLOYED
        # snapshot for a deployed model (live ORM only for undeployed). Prefer the
        # fact table so COUNT(*) counts fact rows, not dim rows (Bug-119). Fail
        # closed: a deployed model with an unresolvable snapshot yields no base
        # table (the query falls through to its no-base path).
        from src.rewrite.snapshot_graph_resolvers import resolve_base_table
        try:
            base_table = await resolve_base_table(
                bound_query.model,
                db,
                deployed_shape=getattr(bound_query, "deployed_shape", None),
                bound_query=bound_query,
            )
        except DeployedSnapshotUnavailableError:
            # Bug-7981: see _substitute_table_names — falling through here
            # returns the raw semantic SQL for a blocked deployment.
            raise
        except Exception:
            base_table = None
        if base_table is not None and not isinstance(getattr(base_table, "physical_name", None), str):
            base_table = None
        if base_table:
            async def _population_from_clause() -> str:
                """Resolve the COUNT/constant source FROM through G3 closure."""
                tables_by_id, joins, columns_by_id, _uda_by_id = await _load_model_graph(
                    bound_query, db, set()
                )
                (
                    tables_by_id, joins, columns_by_id, _occurrences,
                    required, graph_base, security_owner_table_ids,
                ) = _bind_no_column_source_graph(
                    bound_query, base_table, tables_by_id, joins, columns_by_id,
                    security_column_owners=security_column_owners,
                    allow_fanout=allow_fanout,
                )
                # Keep the established single-table rendering byte-for-byte
                # stable when no deployed population-defining edge is needed.
                # The joined form below is required only when the G3 closure
                # actually expands beyond the base table; it supplies aliases
                # so ON predicates remain qualified and deterministic.
                if required == {graph_base.id}:
                    if source_tables is not None:
                        source_tables[graph_base.id] = graph_base
                    if getattr(bound_query, "source_evidence", None) is not None:
                        bound_query.source_evidence.join_ids = []
                    composed = getattr(
                        bound_query.logical_query,
                        "composed_fact_group_id",
                        None,
                    ) is not None
                    return render(registered_relation(
                        graph_base.physical_name,
                        (graph_base.alias or "base") if composed else None,
                    ))
                aliases = {
                    table_id: getattr(table, "alias", None) or f"t_{index}"
                    for index, (table_id, table) in enumerate(
                        sorted(tables_by_id.items(), key=lambda item: str(item[0]))
                    )
                }
                aliases.setdefault(graph_base.id, getattr(graph_base, "alias", None) or "base")
                selected_joins = []
                from_clause = _build_joined_from_clause(
                    base_table_id=graph_base.id,
                    required_table_ids=required,
                    joins=joins,
                    tables_by_id=tables_by_id,
                    columns_by_id=columns_by_id,
                    alias_by_table_id=aliases,
                    connector="postgresql",
                    source_tables=source_tables,
                    selected_joins=selected_joins,
                )
                if not from_clause and security_owner_table_ids:
                    raise SemanticBindingError(
                        "Cannot rewrite RLS no-column source SQL: a security "
                        "owner table is absent or unreachable from the query "
                        "base table."
                    )
                if not from_clause:
                    raise SemanticBindingError(
                        "Cannot rewrite no-column source SQL: population "
                        "defining joins are not reachable from the base table."
                    )
                if getattr(bound_query, "source_evidence", None) is not None:
                    bound_query.source_evidence.join_ids = _rendered_join_ids(selected_joins)
                return from_clause

            has_row_count = any(m.name == "__row_count" for m in bound_query.resolved_measures)
            # Constant/no-column queries still have a model row population.
            # Use the same mandatory-edge closure as COUNT(*) instead of
            # substituting only the fact table.
            if not from_tables and not has_row_count:
                if security_column_owners:
                    raise SemanticBindingError(
                        "Cannot rewrite RLS no-column source SQL: the query has "
                        "no proven source relation for the security predicate."
                    )
                return _relation_free_statement()
            if not getattr(bound_query.logical_query, "raw_query", None):
                if security_column_owners:
                    raise SemanticBindingError(
                        "Cannot rewrite RLS no-column source SQL: the query has "
                        "no proven source relation for the security predicate."
                    )
                return _relation_free_statement()
            try:
                _constant_from = await _population_from_clause()
                _constant_tree = raw_query_statement(bound_query.logical_query)
                # Parse the generated FROM once so sqlglot owns the JOIN AST;
                # attaching a fabricated Identifier would quote the whole
                # clause as one table name.  Complex original forms retain
                # their existing substitution path below.
                if isinstance(_constant_tree, exp.Select) and not _constant_tree.args.get("joins"):
                    # The caller's own statement: its divisions follow the query's division rule.
                    _constant_tree = guard_query_divisions(_constant_tree)
                    if has_row_count:
                        # Retain the published default count name on every target,
                        # while keeping all original output occurrences.
                        _constant_tree.set("expressions", [
                            exp.alias_(item, "count", quoted=True)
                            if isinstance(item, exp.Count) else item
                            for item in _constant_tree.expressions
                        ])
                    _replacement = sqlglot.parse_one(
                        render(_select([exp.true()], _from_text(_constant_from))), read="postgres",
                    )
                    _constant_tree.set("from_", _replacement.args.get("from_"))
                    _constant_tree.set("joins", _replacement.args.get("joins"))
                    return _final_transpile(_constant_tree.sql(dialect="postgres"))
            except (SemanticBindingError, DeployedSnapshotUnavailableError):
                raise
            except Exception as exc:
                # Never fall back to the unspecialised raw FROM when an RLS
                # owner was required; that would silently drop the secured join.
                if security_column_owners:
                    raise SemanticBindingError(
                        "Cannot rewrite RLS no-column source SQL: the owner-aware "
                        "source join plan could not be built."
                    ) from exc
                pass

            # Bug-12171: the substitution below renders the base table alone,
            # without the security owner the plan above joins.
            if security_column_owners:
                raise SemanticBindingError(
                    "Cannot rewrite RLS no-column source SQL: the owner-aware "
                    "source join plan could not be built."
                )

            # General case: replace the FROM table name in the raw SQL
            # with the physical table reference.
            if from_tables:
                try:
                    tree = guard_query_divisions(raw_query_statement(bound_query.logical_query))
                    def _replace_table(node):
                        if isinstance(node, exp.Table) and node.name == from_tables[0]:
                            physical = registered_relation(base_table.physical_name)
                            physical.set("alias", node.args.get("alias"))
                            return physical
                        return node
                    return _final_transpile(tree.transform(_replace_table).sql(dialect="postgres"))
                except Exception:
                    pass
    if security_column_owners:
        raise SemanticBindingError(
            "Cannot rewrite RLS no-column source SQL: the owner-aware source "
            "join plan could not be built."
        )
    if from_tables:
        raise SemanticBindingError(
            "Cannot rewrite no-column source SQL: the model's source tables "
            "could not be resolved."
        )
    return _relation_free_statement()



GROUPING_MARKER_PREFIX = "_grouping__"


def grouping_sets_dialects() -> frozenset[str]:
    """Sqlglot dialects configured to serve a rollup lattice (Bug-9864).

    Fails CLOSED on a missing or unreadable setting: an empty allow-list means
    no dialect serves the lattice and every caller keeps the per-grain path,
    which returns the same numbers.
    """
    try:
        raw = system_snapshot_get("query_router.grouping_sets_dialects")
    except Exception:
        return frozenset()
    if not raw:
        return frozenset()
    return frozenset(
        part.strip().lower() for part in str(raw).split(",") if part.strip()
    )


class _GroupingSetsRender(NamedTuple):
    """Rendered pieces for a rollup-lattice request (Bug-9864)."""

    marker_pieces: list[str]   # extra SELECT items, one GROUPING() per grain col
    group_by_clause: str       # the full "GROUP BY GROUPING SETS (...)" text


def _build_grouping_sets_render(
    bound_query: BoundQuery,
    *,
    dim_group_expr_by_name: dict[str, str],
    variant_extra_group_by: list[str],
    target_dialect: str | None,
    qid,
) -> "_GroupingSetsRender | None":
    """Render ``GROUP BY GROUPING SETS`` plus its markers, or None.

    Returns None for every ordinary query, so the plain GROUP BY path is
    byte-identical when no lattice was requested.

    The lattice arrives as ``LogicalQuery.grouping_sets`` -- semantic dimension
    names already proven to be a subset of the bound grain by the execute
    handler, which means each one survived binding, CLS and the persona allow
    list as an ordinary grain column. This function only turns them into SQL, so
    the persona model query underneath is exactly the one the equivalent
    per-grain queries would have run against.

    Everything it cannot render EXACTLY it refuses, because each failure mode is
    a silent wrong-numbers bug in a pivot:

    * a set naming a grain column with no physical expression -- the set would
      silently group at a coarser grain than asked for;
    * duplicate sets -- PostgreSQL happily returns the group twice, and the
      caller, which maps rows back to grains by their grouping-marker vector,
      would count it twice;
    * a period-variant extra GROUP BY expression -- those are appended to the
      grain unconditionally, so they are in every set, which is not the lattice
      anyone asked for;
    * a marker name colliding with a projected output name.
    """
    lq = bound_query.logical_query
    sets = getattr(lq, "grouping_sets", None)
    if not sets:
        return None

    allowed = grouping_sets_dialects()
    if (target_dialect or "postgres").lower() not in allowed:
        # Not an error in the request -- the caller simply cannot be served the
        # lattice against this source. ``UnsupportedSQL`` is the typed 422 the
        # XMLA gateway catches to fall back to one query per grain.
        raise UnsupportedSQL(
            f"Rollup lattices (GROUP BY GROUPING SETS) are not enabled for "
            f"source dialect {target_dialect!r}."
        )

    if variant_extra_group_by:
        raise SemanticBindingError(
            "Cannot serve a rollup lattice for a query that also needs "
            "period-variant grouping expressions: the variant expression "
            "would be added to every grouping set, which is not the "
            "requested lattice."
        )

    grain_names = set(lq.grain or [])
    ordered_grain = [
        dim.name for dim in bound_query.resolved_dimensions
        if dim.name in grain_names and dim.name in dim_group_expr_by_name
    ]
    _seen: set[str] = set()
    ordered_grain = [
        n for n in ordered_grain if not (n in _seen or _seen.add(n))
    ]

    # Names that must never be shadowed by a marker alias.
    _reserved = {n.lower() for n in ordered_grain}
    _reserved |= {n.lower() for n in (lq.requested_dimensions or [])}
    _reserved |= {n.lower() for n in (lq.requested_measures or [])}
    for _se in getattr(lq, "select_expressions", []) or []:
        if getattr(_se, "alias", None):
            _reserved.add(str(_se.alias).lower())

    marker_pieces: list[str] = []
    for name in ordered_grain:
        marker = f"{GROUPING_MARKER_PREFIX}{name}"
        if marker.lower() in _reserved:
            raise SemanticBindingError(
                f"Cannot serve a rollup lattice: the grouping marker for "
                f"{name!r} would collide with the projected column "
                f"{marker!r}."
            )
        marker_pieces.append(render(exp.Alias(
            this=call("GROUPING", fragment(dim_group_expr_by_name[name])),
            alias=fragment(qid(marker)),
        )))

    rendered_sets: list[exp.Tuple] = []
    seen_sets: set[tuple[str, ...]] = set()
    for gs in sets:
        exprs: list[str] = []
        for name in gs:
            expr = dim_group_expr_by_name.get(name)
            if expr is None:
                raise SemanticBindingError(
                    f"Cannot serve a rollup lattice: grouping set names "
                    f"{name!r}, which has no physical column in this query."
                )
            exprs.append(expr)
        key = tuple(sorted(exprs))
        if key in seen_sets:
            raise SemanticBindingError(
                "Cannot serve a rollup lattice: two grouping sets group by "
                "the same columns, so their rows could not be told apart."
            )
        seen_sets.add(key)
        rendered_sets.append(exp.Tuple(expressions=[fragment(expr) for expr in exprs]))

    return _GroupingSetsRender(
        marker_pieces=marker_pieces,
        group_by_clause=_append("", exp.Group(
            grouping_sets=[exp.GroupingSets(expressions=rendered_sets)],
        )),
    )


async def _build_source_sql(
    bound_query: BoundQuery,
    db: Any,
    *,
    target_dialect: str | None = None,
    security_column_owners: Sequence[SecurityColumnOwner] | None = None,
    allow_fanout: bool = False,
    canonical: bool = False,
    source_tables: dict[Any, Any] | None = None,
    period_composition: Any = None,
) -> str:
    """Build SQL using physical table/column names from the semantic model.

    ``canonical`` returns the PostgreSQL-form statement before the dialect
    boundary, for a caller that layers it into a larger statement which is
    translated once. ``period_composition`` (``rewrite.period_composition``)
    records the parts of a time-comparison statement and reads them from
    named relations.
    """
    # Resolve the target dialect so _final_transpile knows where to send the SQL.
    if target_dialect is None:
        target_dialect = await _resolve_target_dialect(db, bound_query.model.id)

    # A time comparison named only in a grouped-value condition or a sort key
    # is calculated like a shown one (``rewrite.variant_date``).
    bound_query = with_unshown_time_comparisons(bound_query)

    # All identifier and table quoting inside _build_source_sql uses
    # PostgreSQL double-quote form.  The single _final_transpile() call on
    # every return path converts the canonical PG SQL to the target dialect.
    # Bug-7023: use safe_ident (escapes embedded double-quotes) instead of
    # bare f'"{name}"' to prevent identifier-context SQL injection.
    def _qid(name: str) -> str:
        return safe_ident(name)

    def _qcol(alias: str, col: str) -> str:
        return _column_sql(alias, col)

    # Kept for callers that explicitly need PG form regardless of the
    # surrounding context (e.g. variant expression builders).
    def _pg_qid(name: str) -> str:
        return safe_ident(name)

    def _pg_qcol(alias: str, col: str) -> str:
        return _column_sql(alias, col)

    def _final_transpile(pg_sql: str) -> str:
        """Translate PostgreSQL-canonical SQL to target_dialect.

        This is the architectural boundary between logical SQL construction
        (always PostgreSQL syntax) and physical execution (target dialect).
        Every return path in _build_source_sql must pass through here.

        Bug-982: for a BigQuery target, a percentile ordered-set aggregate is
        rendered in the EXACT analytic form (or raises
        ``ExactQuantileUnavailable``) rather than the silent ``APPROX_QUANTILES``
        transform. ``_bigquery_exact_quantile_sql`` returns None for every non-
        BigQuery target and every statement without a percentile, so the normal
        transpile boundary is used unchanged in all other cases.
        """
        if canonical:
            return pg_sql
        if source_tables is not None and getattr(bound_query, "source_evidence", None) is not None:
            bound_query.source_evidence.canonical_sql = pg_sql
        exact_bq = _bigquery_exact_quantile_sql(pg_sql, target_dialect)
        if exact_bq is not None:
            return exact_bq
        # The graph is the deployed shape already selected by the binder.
        # Supply source types at the shared boundary; never infer an AVG
        # column's numeric kind from its name (Bug-12713).
        from src.rewrite.table_resolution import source_type_schema

        schema = source_type_schema(tables_by_id, columns_by_id)
        return _transpile_to_dialect(pg_sql, target_dialect, schema=schema)

    (
        col_ids,
        uda_ids,
        dimensions_by_name,
        filter_dim_names,
        predicate_measures,
        order_col_names,
        _order_measures,
        variant_anchor_ids,
        _variant_base_map,
        calc_parsed_by_name,
        calc_ref_measures_by_name,
        _sa_default_dates,
        _sa_has_time_in_grain,
        calc_expression_table_ids,
    ) = dependencies = await _prepare_source_dependencies(bound_query, db)

    # Grouped predicates and sorts consume the same completed value as a shown
    # measure. Plan the unshown measure through the normal renderer while keeping
    # its intermediate private in the completed-answer layer.
    logical = bound_query.logical_query
    if (logical.grain or getattr(logical, "having_raw", None)
            or getattr(bound_query, "resolved_measure_filters", None)
            or any(item.agg_function for item in getattr(logical, "select_expressions", []))):
        shown = {measure.name for measure in bound_query.resolved_measures}
        unshown = {
            measure.name: measure for measure in [*predicate_measures, *_order_measures]
            if measure.name not in shown and measure.name not in dimensions_by_name
        }
        if unshown:
            bound_query = replace(
                bound_query,
                resolved_measures=[*bound_query.resolved_measures, *unshown.values()],
                unshown_measure_names=frozenset(bound_query.unshown_measure_names) | unshown.keys(),
            )

    if not col_ids and not uda_ids and not calc_expression_table_ids:
        return await _build_no_columns_sql(
            bound_query,
            db,
            target_dialect,
            security_column_owners=security_column_owners,
            allow_fanout=allow_fanout,
            source_tables=source_tables,
        )

    # Load model graph + resolve required/base tables (extracted to
    # table_resolution.py — Phase 3 internal decomposition).
    model_tables_by_id, joins, columns_by_id, uda_by_id = await _load_model_graph(
        bound_query, db, uda_ids
    )

    # Bug-10950 / Bug-10951: resolve every time variant's date (its base
    # measure's default date dimension) and period hierarchies once, over the
    # caller's persona-scoped model, before any SQL is planned. A variant with
    # no date, a date outside the caller's model, or a hierarchy built on
    # another date is refused here: no number is calculated for it.
    variant_axes: dict[str, VariantAxis] = {}
    if any(
        is_time_variant(measure)
        for measure in bound_query.resolved_measures
    ):
        variant_axes = resolve_variant_axes(
            bound_query,
            _variant_base_map,
            hierarchy_rows=variant_hierarchy_rows(bound_query),
            joins=joins,
        )
        for _axis in variant_axes.values():
            _axis.require()
    bound_query.variant_axes = variant_axes

    (
        tables_by_id,
        joins,
        columns_by_id,
        selected_table_occurrences,
        required_table_ids,
        base_table,
        security_owner_table_ids,
    ) = _bind_source_dependency_graph(
        bound_query, dependencies, model_tables_by_id, joins, columns_by_id, uda_by_id,
        security_column_owners=security_column_owners,
        allow_fanout=allow_fanout,
    )

    # The binding seam retains the full graph so actual Join endpoint columns
    # remain available. Field-name and calculated-expression scans must use
    # only selected physical owners, otherwise an unselected canonical column
    # can win a duplicate-name lookup beside its alias occurrence.
    scoped_table_tokens = {str(table_id) for table_id in tables_by_id}
    columns_by_id = {
        column_id: column
        for column_id, column in columns_by_id.items()
        if str(getattr(column, "model_table_id", None)) in scoped_table_tokens
    }

    alias_by_table_id = {
        table_id: (tables_by_id[table_id].alias or f"t_{idx}")
        for idx, table_id in enumerate(sorted(required_table_ids, key=str))
        if table_id in tables_by_id
    }
    alias_by_table_id.setdefault(base_table.id, base_table.alias or "base")

    selected_source_joins = []
    from_clause = _build_joined_from_clause(
        base_table_id=base_table.id,
        required_table_ids=required_table_ids,
        joins=joins,
        tables_by_id=tables_by_id,
        columns_by_id=columns_by_id,
        alias_by_table_id=alias_by_table_id,
        connector="postgresql",
        preferred_join_ids=getattr(bound_query.logical_query, "drill_join_path_ids", None),
        selected_joins=selected_source_joins,
        source_tables=source_tables,
    )
    if from_clause:
        bound_query.source_evidence.join_ids = _rendered_join_ids(selected_source_joins)
    if from_clause and getattr(bound_query.logical_query, "drill_detail_rows", False):
        from src.drill.semantic_builder import validate_drill_join_tree

        validate_drill_join_tree(
            [*bound_query.resolved_measures, *(
                dimension for dimension in bound_query.resolved_dimensions
                if getattr(dimension, "is_measure_as_dimension", False)
            )], columns_by_id, uda_by_id,
            base_table.id, selected_source_joins,
        )

    if not from_clause:
        if security_owner_table_ids:
            raise SemanticBindingError(
                "Cannot rewrite source SQL: an RLS security owner table is "
                "absent or unreachable from the query base table."
            )
        # Bug-10929: when the table that cannot be reached is the one holding
        # a measure's default date dimension, say so in the modeller's terms.
        for _sa_measure in bound_query.resolved_measures:
            _sa_axis = variant_axes.get(_sa_measure.name)
            _sa_reference = (
                _sa_axis.reference if _sa_axis is not None
                else measure_default_date(_sa_measure)
            )
            if _sa_reference is None or _sa_reference not in _sa_default_dates:
                continue
            if _sa_reference[0] == "column":
                _sa_owner = columns_by_id.get(_sa_reference[1])
                _sa_table_id = getattr(_sa_owner, "model_table_id", None)
            else:
                _sa_owner = uda_by_id.get(_sa_reference[1])
                _sa_table_id = getattr(_sa_owner, "table_id", None)
            if _sa_table_id is None or not _build_joined_from_clause(
                base_table_id=base_table.id,
                required_table_ids={base_table.id, _sa_table_id},
                joins=joins,
                tables_by_id=tables_by_id,
                columns_by_id=columns_by_id,
                alias_by_table_id={
                    **alias_by_table_id,
                    _sa_table_id: alias_by_table_id.get(_sa_table_id, "sa_date"),
                },
                connector="postgresql",
            ):
                if _sa_axis is not None:
                    raise unjoinable_variant_date_error(_sa_measure)
                raise unjoinable_default_date_error(_sa_measure)
        if len(required_table_ids) > 1:
            raise ValueError(
                _missing_join_error_message(
                    base_table_id=base_table.id,
                    required_table_ids=required_table_ids,
                    joins=joins,
                    tables_by_id=tables_by_id,
                )
            )
        # Phase 2 fail-loud (Finding 3): a single required table but no
        # FROM clause could be built — refuse to fall back to the raw
        # (semantic) query.
        raise SemanticBindingError(
            "Cannot rewrite query to source SQL: failed to build a FROM "
            f"clause for base table "
            f"{getattr(base_table, 'physical_name', base_table.id)!r}."
        )

    # Build translated UDA expressions keyed by UDA id.
    uda_expr_by_id: dict[Any, str] = {}
    for uda_id, uda in uda_by_id.items():
        if uda.validated is False:
            detail = uda.validation_error or "validation failed"
            raise ValueError(f"User-defined attribute '{uda.name}' is invalid: {detail}")
        owner_table = lookup_selected_table_occurrence(
            uda.table_id, tables_by_id, selected_table_occurrences,
        )
        table_alias = (
            alias_by_table_id.get(owner_table.id)
            if owner_table is not None
            else None
        )
        if not table_alias:
            continue
        uda_expr_by_id[uda_id] = _render_uda_expression(
            expression=uda.expression,
            table_alias=table_alias,
            target_dialect="postgres",
        )

    calc_dimension_bindings: dict[Any, tuple[str, str | None]] = {}

    def _calc_dimension_binding(dim: Any) -> tuple[str, str | None]:
        """Bind a calculated dimension once; every clause reuses that binding."""
        key = getattr(dim, "id", None) or dim.name
        if key not in calc_dimension_bindings:
            calc_dimension_bindings[key] = _bind_calc_dimension(
                dim, columns_by_id, alias_by_table_id,
                model_tables_by_id=model_tables_by_id, tables_by_id=tables_by_id,
                selected_table_occurrences=selected_table_occurrences,
            )
        return calc_dimension_bindings[key]

    def _get_phys_expr(semantic_name: str, *, pg_canonical: bool = False) -> str | None:
        _q_col = _pg_qcol if pg_canonical else _qcol
        _q_id = _pg_qid if pg_canonical else _qid
        dim = dimensions_by_name.get(semantic_name)
        if dim:
            mc = columns_by_id.get(getattr(dim, "source_column_id", None))
            if mc:
                alias = alias_by_table_id.get(mc.model_table_id)
                if alias: return _q_col(alias, mc.column_name)
            calc_expr = getattr(dim, "calc_expression", None)
            if calc_expr:
                # F-006-04: return the QUALIFIED calculated expression, not the
                # SELECT alias. This value is consumed by WHERE (_qualify_where
                # and _render_where via field_expr_by_name), window PARTITION BY,
                # and HAVING qualification — all of which reject a SELECT alias
                # (PostgreSQL/BigQuery: aliases are valid only in ORDER BY). The
                # alias previously emitted here produced a "column does not
                # exist" source error or, worse, bound to a same-named physical
                # column (wrong rows). The expression is PG-canonical and shared
                # with the SELECT/GROUP BY builder so the same calc dimension
                # renders identically everywhere; the single boundary transpile
                # then translates it to the target dialect.
                return _calc_dimension_binding(dim)[0]
            uda_id = getattr(dim, "user_defined_attribute_id", None)
            if uda_id:
                uda_expr = uda_expr_by_id.get(uda_id)
                if uda_expr is not None:
                    return _paren_sql(uda_expr)
                # Bug-917: the UDA's table is not in the FROM clause, so its
                # expression was never built. Treat as unresolved (fall through)
                # rather than emitting the literal string "(None)".
        for m in list(bound_query.resolved_measures) + predicate_measures + _order_measures:
            if m.name == semantic_name:
                mc = columns_by_id.get(getattr(m, "source_column_id", None))
                if mc:
                    alias = alias_by_table_id.get(mc.model_table_id)
                    if alias: return _q_col(alias, mc.column_name)
                uda_id = getattr(m, "user_defined_attribute_id", None)
                if uda_id:
                    uda_expr = uda_expr_by_id.get(uda_id)
                    if uda_expr is not None:
                        return _paren_sql(uda_expr)
                    # Bug-917: unresolved UDA (table not in FROM) — return None,
                    # never the literal string "(None)".
                    return None
        # A source column name the binder accepted for a renamed measure
        # reads that measure's own column, never a same-named one elsewhere.
        bound = (
            bound_query.aggregate_measure_inputs.get(semantic_name)
            or bound_query.bare_measure_inputs.get(semantic_name)
        )
        if bound is not None and bound.name != semantic_name:
            return _get_phys_expr(bound.name, pg_canonical=pg_canonical)
        return None

    # Physical-column-name -> data_type fallback. The raw ``_qualify_where``
    # path rewrites the field side to its PHYSICAL column before the value side
    # is visited (sqlglot transform is bottom-up, left-to-right), so a
    # by-semantic-name lookup misses there. Keying physical names too lets
    # ``_get_col_type`` type the value correctly in both paths.
    # When two tables share a column name but declare DIFFERENT types, the
    # physical-name lookup is ambiguous — record None so the renderer keeps its
    # safe string-literal default rather than guessing a wrong (possibly
    # numeric) type. Same-name same-type is fine.
    _data_type_by_phys_name: dict[str, str | None] = {}
    for _mc in columns_by_id.values():
        _cn = getattr(_mc, "column_name", None)
        _dt = getattr(_mc, "data_type", None)
        if not _cn or not _dt:
            continue
        _key = _cn.lower()
        if _key in _data_type_by_phys_name:
            if (_data_type_by_phys_name[_key] or "").upper() != _dt.upper():
                _data_type_by_phys_name[_key] = None  # ambiguous
        else:
            _data_type_by_phys_name[_key] = _dt

    # Bug-5538 (Codex round-2 finding 4): a QUALIFIED physical lookup keyed by
    # ``table_alias.column`` (lower-cased) is unambiguous even when a bare column
    # name collides with a semantic dimension name or repeats across tables.
    # After ``_qualify_where`` rewrites a semantic field to its physical column,
    # the field node carries the table alias, so the qualified key resolves the
    # CORRECT type. The bare-name path stays a last resort and refuses to guess
    # on any semantic/physical name collision (see ``_bare_name_is_ambiguous``).
    _data_type_by_qualified_phys: dict[str, str] = {}
    for _mc in columns_by_id.values():
        _cn = getattr(_mc, "column_name", None)
        _dt = getattr(_mc, "data_type", None)
        _alias = alias_by_table_id.get(getattr(_mc, "model_table_id", None))
        if not _cn or not _dt or not _alias:
            continue
        _data_type_by_qualified_phys[f"{_alias.lower()}.{_cn.lower()}"] = _dt

    # Semantic dimension names whose lower-cased form collides with a physical
    # column name of a DIFFERENT type. A bare lookup of such a name cannot decide
    # which type is meant (semantic-for-INT vs physical-for-string), so it must
    # resolve to UNKNOWN — the renderer then keeps its safe string-literal
    # default rather than emitting a wrong-typed (possibly numeric) bare token.
    _ambiguous_bare_names: set[str] = set()
    for _dname, _dim in dimensions_by_name.items():
        _key = _dname.lower()
        _phys_dt = _data_type_by_phys_name.get(_key)
        if _phys_dt is None:
            continue
        _mc = columns_by_id.get(getattr(_dim, "source_column_id", None))
        _sem_dt = getattr(_mc, "data_type", None) if _mc is not None else None
        if _sem_dt and _phys_dt.upper() != _sem_dt.upper():
            _ambiguous_bare_names.add(_key)

    def _get_col_type(name: str) -> str | None:
        """Resolve a field's source data type (e.g. ``INT64``, ``STRING``,
        ``DATE``) so WHERE rendering can emit a type-correct literal. Resolution
        order mirrors ``_get_phys_expr``: dimension physical column / UDA, then
        measure physical column / UDA, then a direct physical-column-name match.

        Returns None when no type is known (the renderers then keep their
        existing string-literal default). Used by BOTH WHERE paths — the
        extracted-filter path (``filter_col_type_by_name``) and the raw
        ``_qualify_where`` path — so an INTEGER-keyed dimension filter emits a
        numeric literal regardless of which path the query takes.
        """
        dim = dimensions_by_name.get(name)
        if dim is not None:
            mc = columns_by_id.get(getattr(dim, "source_column_id", None))
            if mc is not None and getattr(mc, "data_type", None):
                return mc.data_type
            uda_id = getattr(dim, "user_defined_attribute_id", None)
            uda = uda_by_id.get(uda_id) if uda_id else None
            if uda is not None and getattr(uda, "output_data_type", None):
                return uda.output_data_type
        for m in list(bound_query.resolved_measures) + predicate_measures + _order_measures:
            if m.name == name:
                mc = columns_by_id.get(getattr(m, "source_column_id", None))
                if mc is not None and getattr(mc, "data_type", None):
                    return mc.data_type
                uda_id = getattr(m, "user_defined_attribute_id", None)
                uda = uda_by_id.get(uda_id) if uda_id else None
                if uda is not None and getattr(uda, "output_data_type", None):
                    return uda.output_data_type
                break
        # Bug-5538 (Codex round-2 finding 4): a bare name that collides between a
        # semantic dimension and a physical column of a DIFFERENT type is
        # ambiguous; refuse to guess (fail safe). Reached only when neither the
        # semantic dimension nor a measure above produced a type — i.e. the bare
        # name is the rewritten PHYSICAL column whose semantic twin has a
        # different declared type. Prefer the qualified resolver for these.
        if name.lower() in _ambiguous_bare_names:
            return None
        # Fallback: the raw-WHERE path passes the already-rewritten PHYSICAL
        # column name.
        return _data_type_by_phys_name.get(name.lower())

    def _get_col_type_for_field(field_node) -> str | None:
        """Type resolver for the raw ``_qualify_where`` path that prefers the
        UNAMBIGUOUS qualified physical key (``table_alias.column``) when the
        rewritten field node carries a table alias. Falls back to the bare-name
        ``_get_col_type`` (which itself refuses ambiguous collisions). Bug-5538
        (Codex round-2 finding 4): resolving by qualified physical expression
        first prevents a semantic/physical bare-name collision from assigning the
        wrong type (string-for-INT or numeric-for-string)."""
        if isinstance(field_node, exp.Column):
            tbl = field_node.table
            col = field_node.name
            if tbl and col:
                qualified = _data_type_by_qualified_phys.get(
                    f"{tbl.lower()}.{col.lower()}"
                )
                if qualified is not None:
                    return qualified
            if col:
                return _get_col_type(col)
        return None

    # Bug-11016: a time comparison's periods are members of a hierarchy level
    # built on its date, as the model's rows define them. Choose, per measure,
    # the hierarchy the report's period fields belong to and the level the
    # kind refers to. A measure with no period of its own date on the report,
    # or whose kind has no reference level at the report's level, has no value
    # at this grain (typed outcome).
    period_plans: dict[str, PeriodPlan] = {}
    _variant_measures = [
        m for m in bound_query.resolved_measures
        if is_time_variant(m)
    ]
    if _variant_measures:
        _report_grain = set(bound_query.logical_query.grain)
        def _grouped_periods(measure):
            return [
                d for d in variant_axes[measure.name].dimensions(
                    bound_query.resolved_dimensions
                )
                if d.name in _report_grain
            ]

        def _no_period_outcome(measures):
            return MeasureUndefinedAtGrainError(
                _missing_variant_axis_message(
                    measures[0], bound_query, variant_axes[measures[0].name],
                ) if any(
                    _is_time_dimension(d) for d in bound_query.resolved_dimensions
                ) else _no_period_message([m.name for m in measures]),
                [m.name for m in measures],
                cause=MeasureUndefinedAtGrainError.NO_PERIOD,
            )

        # A period the question filters on without grouping by it is part of
        # each row's period too: a year filter with months on rows (Bug-10847),
        # and a single period chosen only through a report filter or slicer,
        # with no date field on the report at all. The filter is applied after
        # the comparison (``_lift_period_figure_filters``), and the level joins
        # the persona query's grouping as a private key, so the counterpart's
        # rows stay reachable.
        _ungrouped = [m for m in _variant_measures if not _grouped_periods(m)]
        try:
            _, _asked_periods = _lift_period_figure_filters(
                bound_query, dimensions_by_name, predicate_stages={},
            )
        except SemanticBindingError:
            if _ungrouped:
                raise _no_period_outcome(_ungrouped) from None
            raise
        _filtered_levels = [
            dimensions_by_name[item.dimension_name] for item in _asked_periods
            if item.dimension_name not in _report_grain
            and item.dimension_name in dimensions_by_name
        ]

        def _period_fields(measure):
            fields = _grouped_periods(measure)
            return fields + [
                d for d in variant_axes[measure.name].dimensions(_filtered_levels)
                if all(d.name != f.name for f in fields)
            ]

        # No period of the measure's date anywhere on the report, neither a
        # field nor a filter: no value at this grain (Bug-10966 message).
        _without_period = [m for m in _variant_measures if not _period_fields(m)]
        if _without_period:
            raise _no_period_outcome(_without_period)
        _model_dimensions = await _all_model_dimensions(bound_query, db)
        for _index, _measure in enumerate(_variant_measures):
            period_plans[_measure.name] = resolve_period_plan(
                _measure, getattr(_measure, "variant_kind", None),
                variant_axes[_measure.name],
                token=f"p{_index}",
                report_dimensions=_period_fields(_measure),
                model_dimensions=_model_dimensions,
                persona_surface=getattr(bound_query, "persona_date_surface", None),
            )
        # A running total restarts at a member of the reference level. Its
        # level fields above the report's own are read with the rows (a running
        # distinct count marks each value once per member before grouping), so
        # they join the statement's field dependencies like a filter field.
        _restart_fields = {
            dimension.name: dimension
            for plan in period_plans.values()
            if plan.reference is not None
            and TIME_VARIANT_FAMILY.get(plan.kind) == "period_to_date"
            for dimension in plan.path[: plan.reference + 1]
        }
        _unloaded = set(_restart_fields) - set(dimensions_by_name)
        if _unloaded:
            return await _build_source_sql(
                replace(
                    bound_query,
                    where_referenced_dimensions=(
                        set(bound_query.where_referenced_dimensions or set()) | _unloaded
                    ),
                    resolved_dimensions_by_name={
                        **dimensions_by_name,
                        **{name: _restart_fields[name] for name in _unloaded},
                    },
                    variant_axes=None,
                ),
                db, target_dialect=target_dialect,
                security_column_owners=security_column_owners,
                allow_fanout=allow_fanout, canonical=canonical, period_composition=period_composition,
                source_tables=source_tables,
            )

    # Build SELECT parts.  Each piece is stored as (position, sql) so we
    # can preserve the user's original SELECT order at the end — the source
    # rewriter used to emit dimensions, then measures, then literals, then
    # passthroughs, which silently reordered the output columns.
    select_pieces: list[tuple[int, str]] = []
    _TAIL = 10**9  # sentinel for items that must be appended after SELECT items
    dim_group_exprs: list[str] = []
    dim_group_expr_by_name: dict[str, str] = {}  # Bug-874: name-keyed lookup
    field_expr_by_name: dict[str, str] = {}
    _variant_extra_group_by: list[str] = []

    _se_list = list(getattr(bound_query.logical_query, "select_expressions", []))

    def _position_for_column(col_name: str) -> int:
        """Find the first select_expression that originates from this
        column/measure/dimension name.  Returns _TAIL if not directly
        referenced (e.g. grain-only columns added for GROUP BY)."""
        for idx, _se in enumerate(_se_list):
            if _se.inner_column == col_name:
                return idx
            if _se.alias == col_name:
                return idx
        return _TAIL

    # Identify dimension names that appear as standalone bare columns in the
    # original SELECT.  Dimensions wrapped in scalar functions (CASE,
    # COALESCE, CONCAT, SUBSTRING, etc.) are NOT standalone — those are
    # emitted by the passthrough expression loop with the full expression
    # tree intact (Bug-879).
    _standalone_dim_occurrences = _standalone_column_occurrences(bound_query)
    _standalone_dim_names = set(_standalone_dim_occurrences)
    _dim_user_alias: dict[str, str] = {}
    for name, occurrences in _standalone_dim_occurrences.items():
        for _, item in occurrences:
            if item.alias:
                _dim_user_alias[name] = item.alias
    # Grain-only dimensions (in GROUP BY but not in SELECT) should also be
    # emitted as standalone columns so the DB can group by them.
    grain_names_set = set(bound_query.logical_query.grain)

    (
        _dim_pieces,
        _dim_group_exprs,
        _dim_group_expr_by_name,
        _dim_field_exprs,
    ) = _build_dimension_select_pieces(
        bound_query,
        columns_by_id=columns_by_id,
        alias_by_table_id=alias_by_table_id,
        uda_expr_by_id=uda_expr_by_id,
        calc_dimension_sql=lambda dim: _calc_dimension_binding(dim)[0],
        get_col_type=_get_col_type,
        _se_list=_se_list,
        _standalone_dim_names=_standalone_dim_names,
        _standalone_dim_occurrences=_standalone_dim_occurrences,
        grain_names_set=grain_names_set,
        _dim_user_alias=_dim_user_alias,
        _position_for_column=_position_for_column,
    )
    select_pieces.extend(_dim_pieces)
    dim_group_exprs.extend(_dim_group_exprs)
    dim_group_expr_by_name.update(_dim_group_expr_by_name)
    field_expr_by_name.update(_dim_field_exprs)

    # Build measure SELECT pieces (extracted to _build_measure_select_pieces
    # — Phase 3 internal decomposition).
    (
        _meas_pieces, _meas_field_exprs, _meas_variant_group_by,
        _semi_additive_value_by_name,
        _completed_expression_by_name,
    ) = _build_measure_select_pieces(
        bound_query,
        columns_by_id=columns_by_id,
        alias_by_table_id=alias_by_table_id,
        uda_expr_by_id=uda_expr_by_id,
        _variant_base_map=_variant_base_map,
        variant_axes=variant_axes,
        period_plans=period_plans,
        calc_parsed_by_name=calc_parsed_by_name,
        calc_ref_measures_by_name=calc_ref_measures_by_name,
        _se_list=_se_list,
        grain_names_set=grain_names_set,
        _sa_has_time_in_grain=_sa_has_time_in_grain,
        _qid=_qid,
        _qcol=_qcol,
        _pg_qcol=_pg_qcol,
        _get_phys_expr=_get_phys_expr,
        _position_for_column=_position_for_column,
    )
    select_pieces.extend(_meas_pieces)
    field_expr_by_name.update(_meas_field_exprs)
    _variant_extra_group_by.extend(_meas_variant_group_by)
    # Literal + raw-passthrough SELECT pieces (extracted to
    # _build_literal_passthrough_pieces — Phase 3 internal decomposition).
    select_pieces.extend(
        _build_literal_passthrough_pieces(
            bound_query,
            _se_list=_se_list,
            field_expr_by_name=field_expr_by_name,
            _get_phys_expr=_get_phys_expr,
            completed_expression_by_name=_completed_expression_by_name,
            emitted_positions=frozenset(position for position, _ in select_pieces),
        )
    )
    # Stable sort by SELECT-expression position, then fall back to insertion
    # order within the same position.  This preserves the user's original
    # SELECT order while keeping grain-only / ORDER-BY-only columns at the end.
    select_pieces.sort(key=lambda p: p[0])
    select_parts: list[str] = [sql for _, sql in select_pieces]

    # Bug-9864: a rollup-lattice request projects one GROUPING() marker per
    # grain column alongside the ordinary SELECT list, and replaces the plain
    # GROUP BY below. None for every other query.
    _grouping_sets_render = _build_grouping_sets_render(
        bound_query,
        dim_group_expr_by_name=dim_group_expr_by_name,
        variant_extra_group_by=_variant_extra_group_by,
        target_dialect=target_dialect,
        qid=_qid,
    )
    if _grouping_sets_render is not None:
        select_parts.extend(_grouping_sets_render.marker_pieces)

    if not select_parts:
        # Phase 2 fail-loud (Finding 3): nothing could be rendered into the
        # SELECT list despite a resolved FROM clause — refuse to fall back
        # to the raw (semantic) query.
        raise SemanticBindingError(
            "Cannot rewrite query to source SQL: no SELECT expressions "
            "could be rendered from the bound query."
        )

    filter_col_type_by_name: dict[str, str] = {}
    private_filter_fields: dict[str, tuple[str, str | None]] = {}
    mandatory_filter_names = {f.dimension_name for f in bound_query.resolved_filters if f.mandatory}
    for dim_name in filter_dim_names:
        dim = dimensions_by_name.get(dim_name)
        mc = columns_by_id.get(getattr(dim, "source_column_id", None)) if dim else None
        alias = alias_by_table_id.get(mc.model_table_id) if mc else None
        if alias and mc:
            field_expr_by_name[dim_name] = _qcol(alias, mc.column_name)
            if getattr(mc, "data_type", None):
                filter_col_type_by_name[dim_name] = mc.data_type
            continue
        # F-006-04: calculated-dimension filters must render the qualified
        # calc EXPRESSION in WHERE, not the SELECT alias (line ~812 seeds the
        # alias for ORDER BY use). Without this override the extracted-filter
        # path (_render_where via field_expr_by_name) emits the alias into
        # WHERE, which PostgreSQL/BigQuery reject. Mirrors the calc branch in
        # _get_phys_expr (used by the raw-WHERE / PARTITION BY / HAVING paths).
        calc_expr = getattr(dim, "calc_expression", None) if dim else None
        if calc_expr:
            predicate = _calc_dimension_binding(dim)
            if dim_name in mandatory_filter_names:
                private_filter_fields[dim_name] = predicate
            field_expr_by_name[dim_name] = predicate[0]
            continue
        uda_id = getattr(dim, "user_defined_attribute_id", None) if dim else None
        uda = uda_by_id.get(uda_id) if uda_id else None
        expr_body = uda_expr_by_id.get(uda_id) if uda_id else None
        if expr_body:
            field_expr_by_name[dim_name] = _paren_sql(expr_body)
            if uda and getattr(uda, "output_data_type", None):
                filter_col_type_by_name[dim_name] = uda.output_data_type

    sql = render(_select(
        select_parts, _from_text(from_clause),
        distinct=bool(getattr(bound_query.logical_query, "has_distinct", False)),
    ))

    period_predicate_stages: dict = {}
    inner_filters, outer_period_filters = _lift_period_figure_filters(
        bound_query, dimensions_by_name, predicate_stages=period_predicate_stages,
    )
    where_query = bound_query.logical_query
    if "raw_query" in period_predicate_stages:
        where_query = replace(
            where_query, raw_query=period_predicate_stages["raw_query"], input_dialect="postgres",
        )
    where_bound = replace(bound_query, resolved_filters=inner_filters, logical_query=where_query)
    sql = _build_where_clause(
            sql,
            where_bound,
            dimensions_by_name=dimensions_by_name,
            _order_measures=_order_measures,
            field_expr_by_name=field_expr_by_name,
            filter_col_type_by_name=filter_col_type_by_name,
            _get_phys_expr=_get_phys_expr,
            _get_col_type=_get_col_type,
            _get_col_type_for_field=_get_col_type_for_field,
            target_dialect=target_dialect,
            private_filter_fields=private_filter_fields,
    )
    has_explicit_agg = any(e.agg_function is not None for e in getattr(bound_query.logical_query, "select_expressions", []))
    # Use the bound GROUP BY columns, not all dimensions.
    # When grain is empty (no GROUP BY in original), do NOT fabricate one.
    _statement_groups = bool(has_explicit_agg)
    if grain_names_set:
        # Bug-874: use name-keyed dict instead of positional index.
        # dim_group_exprs may be shorter than resolved_dimensions when
        # a dimension's physical column could not be resolved (skipped
        # during the dimension loop above).
        grain_group_exprs = [
            dim_group_expr_by_name[dim.name]
            for dim in bound_query.resolved_dimensions
            if dim.name in grain_names_set and dim.name in dim_group_expr_by_name
        ]
        if _variant_extra_group_by:
            grain_group_exprs.extend(_variant_extra_group_by)
        # Bug-7015: emit GROUP BY whenever grain is non-empty AND the
        # query requires grouping. The old guard
        # ``(resolved_measures or has_explicit_agg)`` silently dropped the
        # GROUP BY for dimension-only queries with an explicit GROUP BY
        # (e.g. ``SELECT region FROM model GROUP BY region``), producing
        # duplicate rows on the source route. The fix emits GROUP BY when:
        #   - there are measures or explicit aggregates (original condition),
        #     OR
        #   - the query is NOT a DISTINCT query (a non-DISTINCT, non-aggregate
        #     query with grain means the user wrote GROUP BY explicitly).
        # A DISTINCT query that has grain but no measures/aggs does NOT need
        # a redundant GROUP BY -- DISTINCT already handles deduplication.
        _needs_group_by = (
            bound_query.resolved_measures
            or has_explicit_agg
            or not getattr(bound_query.logical_query, "has_distinct", False)
        )
        if grain_group_exprs and _needs_group_by:
            _statement_groups = True
            # Bug-9864: the lattice replaces the plain GROUP BY. The grain, the
            # FROM, the WHERE (persona default filters, CLS, RLS) and every
            # projection above are unchanged -- only the grouping clause differs
            # from the per-grain query this one source operation replaces.
            if _grouping_sets_render is not None:
                sql += _grouping_sets_render.group_by_clause
            else:
                sql = _append(sql, exp.Group(expressions=[fragment(e) for e in grain_group_exprs]))

    # Build SELECT alias map so HAVING and ORDER BY can reference aliases like
    # "total_amount" from "SUM(transaction_amount) AS total_amount".
    # Bug-5196: moved BEFORE HAVING so aliases are resolved there too.
    _select_alias_map: dict[str, str] = {}
    # Bug-6122: map each SELECT alias to the UNDERLYING expression text (the
    # aggregate/column before ``AS``). PostgreSQL and SQL Server reject a SELECT
    # alias in HAVING (unlike ORDER BY / GROUP BY), so a HAVING that references
    # ``total`` from ``SUM(amount) AS total`` must be rewritten to the source
    # aggregate ``SUM("f"."amount")`` — emitting the quoted alias produces a
    # "column does not exist" error at the source.
    _alias_to_raw_expr: dict[str, str] = {}
    for _e in getattr(bound_query.logical_query, "select_expressions", []):
        if _e.alias and _e.alias not in field_expr_by_name:
            _select_alias_map[_e.alias] = _qid(_e.alias)
        if _e.alias and getattr(_e, "raw_text", None):
            # Strip the trailing ``AS <alias>`` to recover the underlying
            # expression. Parse the SELECT item and take the aliased node's
            # child so a quoted alias containing a space (``... AS "my total"``)
            # is handled correctly; fall back to a regex strip only if the raw
            # text does not parse standalone.
            try:
                _raw_ast = sqlglot.parse_one(
                    _e.raw_text, read="postgres"
                )
                # A threshold on the column's name reads the same division as the column.
                _raw_underlying = guard_query_divisions(
                    _raw_ast.this if isinstance(_raw_ast, exp.Alias) else _raw_ast).sql(dialect="postgres")
            except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
                _raw_underlying = re.sub(
                    r"\s+AS\s+\S+$", "", _e.raw_text, flags=re.IGNORECASE
                )
            _alias_to_raw_expr[_e.alias] = _raw_underlying

    # HAVING: preserve from original query if present.
    # Bug-5196: resolve SELECT aliases in HAVING qualification, not just
    # physical column names. A HAVING clause like ``HAVING total > 100``
    # where ``total`` is ``SUM(amount) AS total`` must resolve to the
    # underlying aggregate (Bug-6122) so the source DB can evaluate it.
    having_raw = period_predicate_stages.get("having_raw", getattr(bound_query.logical_query, "having_raw", None))
    _statement_groups = _statement_groups or bool(having_raw) or bool(
        getattr(bound_query, "resolved_measure_filters", None)
    )
    _grouped_value_measures = {
        measure.name: measure
        for measure in [
            *predicate_measures, *_order_measures, *bound_query.resolved_measures,
        ]
    }

    def _grouped_measure_value(name: str) -> str | None:
        """Bug-11095: the group's value of a measure named bare in HAVING or
        in the sort of a grouped statement.

        A bare measure means the measure's value for the group, as a bare
        measure in the SELECT does: its own aggregation over its physical
        column (or user-defined attribute). Emitting the physical column alone
        asked the source for an ungrouped column. Calculated measures, time
        comparisons and a shown semi-additive measure have their own paths and
        are left to them (None). An unshown semi-additive measure needs its
        per-date totals, which only a shown one has: refused with a message
        about the statement.
        """
        if not _statement_groups or name in dimensions_by_name:
            return None
        measure = _grouped_value_measures.get(name)
        if measure is None:
            return None
        if is_derived(measure):
            # The calculated measure builder has already completed this value
            # over the governed input. Reuse that private expression for a bare
            # HAVING or sort reference; never resolve the name to a physical
            # column or expose it as a public SELECT item.
            return _completed_expression_by_name.get(name.casefold())
        if is_time_variant(measure):
            return None
        if name in _semi_additive_value_by_name:
            return None
        # Bug-11215 (GR2-01): an UNSHOWN semi-additive measure has no per-date
        # totals here, and a plain aggregation of its column is not its value:
        # SUM over a balance adds the dates together. Refuse with the message
        # the aggregation-token branch below gives, instead of testing or
        # sorting by a number the measure does not have.
        if is_semi_additive(measure):
            raise SemanticBindingError(
                f"The measure {name!r} adds up differently over time; to filter "
                f"or sort by it, include it among the selected columns."
            )
        physical = _get_phys_expr(name)
        if not physical:
            return None
        aggregation = default_aggregation(measure).upper()
        if aggregation in _SA_NON_SQL_AGGS:
            raise SemanticBindingError(
                f"The measure {name!r} adds up differently over time; to filter "
                f"or sort by it, include it among the selected columns."
            )
        _record_consumed_default(bound_query, measure)
        return _wrap_agg(aggregation, physical)

    _calculated_names = {
        measure.name.casefold() for measure in bound_query.resolved_measures
        if is_calculated(measure)
    }

    def _calculated_statistic(node: exp.Expression) -> exp.Expression | None:
        """The completed value of a function over a calculated measure, as the
        SELECT list shows it (Bug-19739). Its name is never a physical input."""
        if not isinstance(node, exp.AggFunc) or not any(
            column.name.casefold() in _calculated_names for column in node.find_all(exp.Column)
        ):
            return None
        value = _completed_aggregate_value(node, _completed_expression_by_name)
        return None if value is None else paren(sqlglot.parse_one(value, read="postgres"))

    raw_having_condition = None
    if having_raw:
        having_is_bound = getattr(bound_query, "resolved_having", None) is not None
        try:
            having_ast = sqlglot.parse_one(
                _append(render(_select([number(1)])), fragment(having_raw)), read="postgres"
            )
            having_node = having_ast.find(exp.Having)
            if having_node is None:
                # A recoverable parse must still contribute a real HAVING
                # operand; never append its text beside grouped predicates.
                condition_text = re.sub(r"^\s*HAVING\b", "", having_raw, flags=re.IGNORECASE).strip()
                recovered = sqlglot.parse_one(condition_text, read="postgres")
                if not isinstance(recovered, exp.Condition):
                    raise SemanticBindingError("Cannot render HAVING: missing condition.")
                having_node = exp.Having(this=recovered)
            if having_node:
                def _semi_additive_value(node):
                    # Bug-10656: a bare (not aggregated) reference to a
                    # semi-additive measure the SELECT returns tests that
                    # measure's grouped value: the same placeholder the
                    # SELECT item carries, which ``layer_semi_additive``
                    # turns into the period rule over the per-date totals.
                    # Resolving it to the physical column instead compared
                    # one fact row (or, from the XMLA gateway's former
                    # ``SUM(m)``, the sum of every balance) with the value.
                    if is_aggregate_input(node):
                        return None
                    value = _semi_additive_value_by_name.get(node.name)
                    if value is None:
                        return None
                    return sqlglot.parse_one(value, read="postgres")

                def _bare_grouped_value(node):
                    if is_aggregate_input(node):
                        return None
                    value = _grouped_measure_value(node.name)
                    if value is None:
                        return None
                    return completed_operand(value, node)

                def _qualify_cols_only(node):
                    # Qualify bare column references to their physical form
                    # WITHOUT re-expanding SELECT aliases — used when inlining an
                    # alias's underlying aggregate so a self-named alias
                    # (``SUM(amount) AS amount``) cannot recurse forever.
                    if isinstance(node, exp.Column):
                        sa_value = _semi_additive_value(node)
                        if sa_value is not None:
                            return sa_value
                        grouped = _bare_grouped_value(node)
                        if grouped is not None:
                            return grouped
                        phys = _get_phys_expr(node.name)
                        if phys:
                            return sqlglot.parse_one(phys, read="postgres")
                        fld = field_expr_by_name.get(node.name)
                        if fld:
                            return sqlglot.parse_one(fld, read="postgres")
                    return node

                def _qualify_having(node):
                    calculated = _calculated_statistic(node)
                    if calculated is not None:
                        return calculated
                    if isinstance(node, exp.Column):
                        if is_bare_session_keyword(node, include_system_user=False):
                            return node
                        sa_value = _semi_additive_value(node)
                        if sa_value is not None:
                            return sa_value
                        # Bug-6122: a BARE alias reference (one NOT nested
                        # anywhere inside an aggregate) must expand to the
                        # underlying aggregate, not the quoted alias. A column
                        # anywhere inside an aggregate is already an aggregate
                        # argument (``SUM(amount)``, ``SUM(amount * 2)``) where
                        # the alias must NOT apply — otherwise
                        # ``SUM(amount) AS amount`` + ``HAVING SUM(amount * 2)``
                        # would double-aggregate to ``SUM(SUM(...) * 2)``.
                        if (not having_is_bound and not node.table
                                and not is_aggregate_input(node)):
                            raw_underlying = _alias_to_raw_expr.get(node.name)
                            if raw_underlying is not None:
                                try:
                                    inner = sqlglot.parse_one(
                                        raw_underlying, read="postgres"
                                    )
                                    return inner.transform(_qualify_cols_only)
                                except (sqlglot.errors.ParseError,
                                        sqlglot.errors.TokenError):
                                    pass
                        grouped = _bare_grouped_value(node)
                        if grouped is not None:
                            return grouped
                        # Try physical column expression (dimension / measure
                        # name -> qualified physical reference).
                        phys = _get_phys_expr(node.name)
                        if phys:
                            return sqlglot.parse_one(phys, read="postgres")
                        # Try field expression map (semantic name -> physical).
                        fld = field_expr_by_name.get(node.name)
                        if fld:
                            return sqlglot.parse_one(fld, read="postgres")
                        # Last resort: quoted alias (only valid where the target
                        # dialect accepts SELECT aliases in HAVING).
                        alias_expr = None if having_is_bound else _select_alias_map.get(node.name)
                        if alias_expr:
                            return sqlglot.parse_one(alias_expr, read="postgres")
                        if having_is_bound:
                            raise SemanticBindingError(
                                f"Cannot render HAVING column {node.name!r} on the source route."
                            )
                    return node
                # The one division rule of a query holds in a threshold as in a shown column.
                raw_having_condition = guard_query_divisions(having_node).transform(_qualify_having).this
        except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
            raise SemanticBindingError("Cannot render HAVING: invalid clause.") from None

    # Bug-9824: render structured measure predicates after grouping. Keeping
    # these out of ``resolved_filters`` is the root-cause guard against turning
    # a grouped-value condition into a row-level WHERE predicate.
    structured_having_parts: list[str] = []
    for predicate in getattr(bound_query, "resolved_measure_filters", None) or []:
        if predicate in period_predicate_stages.get("measure_filters", []):
            continue
        measure_expr = _get_phys_expr(predicate.measure_name)
        if not measure_expr:
            raise SemanticBindingError(
                f"Cannot resolve measure predicate {predicate.measure_name!r} "
                "to a source expression."
            )
        aggregation = (predicate.effective_aggregation or "").lower()
        if aggregation == "count_distinct":
            aggregate = exp.Count(this=exp.Distinct(expressions=[fragment(measure_expr)]))
        elif aggregation == "count":
            aggregate = exp.Count(this=fragment(measure_expr))
        else:
            aggregate = call(aggregation.upper(), fragment(measure_expr))
        aggregate_expr = render(aggregate)
        structured_having_parts.append(
            _render_condition(
                aggregate_expr,
                predicate.operator,
                predicate.value,
                predicate.value_type or _get_col_type(predicate.measure_name),
                like_escape=predicate.like_escape,
                connector="postgresql",
                source_connector=_dialect_to_connector(target_dialect),
            )
        )
    if raw_having_condition is not None or structured_having_parts:
        # The caller's condition and the structured predicates must all hold:
        # the caller's is one operand, so an OR in it never captures them.
        conditions = [fragment(part) for part in structured_having_parts]
        if raw_having_condition is not None:
            conditions.insert(0, paren(raw_having_condition) if conditions else raw_having_condition)
        sql += " " + exp.Having(this=exp.and_(*conditions)).sql(dialect="postgres")

    # F-003-01: the parser only extracts ORDER BY items that are faithfully
    # representable as ``(bare_column, direction)``. When the ORDER BY contains
    # any expression sort key (function, arithmetic, CASE, aggregate), the
    # parser sets ``has_unresolvable_order`` and the extracted ``order_by`` list
    # would be partial — emitting it would silently change the sort (and, with
    # LIMIT, the returned rows). Preserve the FULL raw ORDER BY instead, mapping
    # each semantic column to its physical expression (mirrors the raw-WHERE
    # preservation above), so the user's exact sort expression is honoured.
    #
    # Bug-10699: a period figure wraps this statement. The sort is then on
    # the outer query, by the output name, because the physical column is
    # inside the persona query. A limit stays outside that wrap too.
    # The rendered SELECT occurrences own outer-column identity. Semantic
    # dependencies can have several output occurrences and are not outputs.
    completed_outer_predicates: list[str] = []
    selection_filters: list = []
    completed_final_projection: list[str] = []
    completed_output_aliases = dict(_dim_user_alias)
    _has_period_answer = bool(
        period_plans
        or outer_period_filters or period_predicate_stages.get("outer_having") is not None
        or period_predicate_stages.get("outer_where") is not None
        or period_predicate_stages.get("measure_filters")
    )
    needs_internal_period_key = any(
        item.dimension_name not in _standalone_dim_occurrences
        for item in outer_period_filters
    )
    # Bug-10849: a sort by an aggregate expression (top months by SUM(amount))
    # is evaluated in the persona query and carried out as a private column,
    # so the outer query can sort and limit after the asked period is applied.
    raw_period_order = None
    period_order_clause = ""
    if _has_period_answer and getattr(bound_query.logical_query, "has_unresolvable_order", False):
        _candidate_order = _extract_raw_order_node(bound_query.logical_query)
        if _candidate_order is not None and _candidate_order.find(exp.AggFunc):
            raw_period_order = _candidate_order
    # A time comparison the statement sorts by and does not show is carried
    # out of the persona query as a private column, like a sort expression.
    _sort_names = {name.casefold() for name in order_col_names}
    # The completed-period wrapper owns only hidden time comparisons. Other
    # hidden calculated measures are evaluated by the ordinary grouped source
    # path and must not become private period columns in the public result.
    _unshown_time_names = {name.casefold() for name in _variant_base_map}
    unshown_sort_names = sorted(
        name.casefold() for name in bound_query.unshown_measure_names
        if name.casefold() in _sort_names and name.casefold() in _unshown_time_names
    )
    unshown_sort_outputs: dict[str, str] = {}
    if (period_predicate_stages.get("outer_having") is not None
            or period_predicate_stages.get("outer_where") is not None
            or period_predicate_stages.get("measure_filters") or needs_internal_period_key
            or raw_period_order is not None or unshown_sort_names):
        # Complete each figure on the governed input, then filter its value.
        # Private intermediate columns keep wrappers/aliases and the public
        # output inventory independent from the predicate's operands.
        period_ast = sqlglot.parse_one(sql, read="postgres")
        public_to_private: dict[str, str] = {}
        anonymous_compositions: list[tuple[int, str]] = []
        for index, item in enumerate(list(period_ast.expressions)):
            public = item.alias_or_name
            private = f"__period_output_{index}"
            value = item.this if isinstance(item, exp.Alias) else item
            period_ast.expressions[index] = exp.alias_(value.copy(), private, quoted=True)
            position = select_pieces[index][0] if index < len(select_pieces) else _TAIL
            if not _se_list or 0 <= position < len(_se_list):
                if not isinstance(item,(exp.Alias,exp.Column)) and not item.find(exp.Column) and not item.find(exp.AggFunc):
                    completed_final_projection.append(item.sql(dialect="postgres"))
                elif not isinstance(item,exp.Alias) and _se_list and getattr(_se_list[position],"composable",False):
                    anonymous_compositions.append((len(completed_final_projection),_se_list[position].raw_text))
                    completed_final_projection.append("")
                else:
                    completed_final_projection.append(render(_aliased(_qid(private), public)))
            public_to_private.setdefault(public.casefold(), private)
            if index < len(select_pieces):
                position = select_pieces[index][0]
                if 0 <= position < len(_se_list):
                    semantic = _se_list[position].inner_column
                    if semantic:
                        completed_output_aliases.setdefault(semantic, private)
        for semantic, public in list(completed_output_aliases.items()):
            completed_output_aliases[semantic] = public_to_private.get(str(public).casefold(), public)
        hidden_values: dict[str, str] = {}

        def _hidden_value(key: str, value_sql: str) -> exp.Column:
            if key not in hidden_values:
                private = f"__period_value_{len(hidden_values)}"
                hidden_values[key] = private
                period_ast.append("expressions", exp.alias_(sqlglot.parse_one(value_sql, read="postgres"), private, quoted=True))
            return exp.column(hidden_values[key], quoted=True)

        def _completed_predicate_operand(node):
            if isinstance(node, exp.AggFunc):
                completed_sql = _completed_aggregate_value(node,_completed_expression_by_name)
                if completed_sql is not None:
                    return _hidden_value(node.sql(dialect="postgres"),completed_sql)
                qualified = node.copy().transform(
                    lambda item: sqlglot.parse_one(_get_phys_expr(item.name), read="postgres")
                    if isinstance(item, exp.Column) and _get_phys_expr(item.name) else item
                )
                return _hidden_value(node.sql(dialect="postgres"), qualified.sql(dialect="postgres"))
            if isinstance(node, exp.Column):
                name = node.name.casefold()
                if name in _completed_expression_by_name:
                    return _hidden_value(name, _completed_expression_by_name[name])
                private = public_to_private.get(name) or completed_output_aliases.get(node.name)
                if private:
                    return exp.column(private, quoted=True)
                dim = next((dim for key, dim in dimensions_by_name.items() if key.casefold() == name), None)
                if dim is not None and dim.name in grain_names_set:
                    column = _hidden_value("dimension:" + name, _get_phys_expr(dim.name))
                    completed_output_aliases[dim.name] = column.name
                    return column
                raise SemanticBindingError(f"Completed predicate column {node.name!r} needs a grouped output identity.")
            return node

        for index,raw in anonymous_compositions:
            expression = sqlglot.parse_one(raw, read="postgres")
            completed_final_projection[index] = expression.transform(_completed_predicate_operand).sql(dialect="postgres")

        outer_having = period_predicate_stages.get("outer_having")
        if outer_having is not None:
            completed_outer_predicates.append(outer_having.transform(_completed_predicate_operand).sql(dialect="postgres"))
        outer_where = period_predicate_stages.get("outer_where")
        if outer_where is not None:
            completed_outer_predicates.append(outer_where.transform(_completed_predicate_operand).sql(dialect="postgres"))
        for predicate in outer_period_filters:
            name = predicate.dimension_name
            if name not in completed_output_aliases:
                if name.casefold() in public_to_private:
                    completed_output_aliases[name] = public_to_private[name.casefold()]
                    continue
                dim = dimensions_by_name.get(name)
                key_sql = _get_phys_expr(name) if dim is not None else None
                if not key_sql:
                    raise SemanticBindingError(
                        f"The period filter on {name!r} cannot be applied to this "
                        "period figure because that field is not available in "
                        f"this query. Add {name!r} to the grouping."
                    )
                if name not in grain_names_set:
                    # A period field the report filters and does not show (a
                    # report filter, a slicer, a Timeline range) chooses the
                    # report's periods: one member or several. The field joins
                    # the persona query's grouping as a private key, so the
                    # rows of the chosen members, of their counterparts and of
                    # the periods before them all stay reachable; the chosen
                    # members are then applied over the member list
                    # (``period_operations._layer_selected_periods``).
                    group = period_ast.args.get("group")
                    if group is None:
                        group = exp.Group(expressions=[])
                        period_ast.set("group", group)
                    if any(group.args.get(key) for key in ("grouping_sets", "rollup", "cube", "totals")):
                        raise UnsupportedSQL(ROLLUP_LATTICE_REFUSAL)
                    key_node = sqlglot.parse_one(key_sql, read="postgres")
                    if key_node not in group.expressions:
                        group.append("expressions", key_node)
                    selection_filters.append(predicate)
                    continue
                column = _hidden_value("dimension:" + name.casefold(), key_sql)
                completed_output_aliases[name] = column.name
        for predicate in period_predicate_stages.get("measure_filters", []):
            name = predicate.measure_name.casefold()
            column = _hidden_value(name, _completed_expression_by_name[name])
            completed_outer_predicates.append(_render_condition(
                column.sql(dialect="postgres"), predicate.operator, predicate.value,
                predicate.value_type or _get_col_type(predicate.measure_name),
                like_escape=predicate.like_escape, connector="postgresql",
                source_connector=_dialect_to_connector(target_dialect),
            ))
        for name in unshown_sort_names:
            unshown_sort_outputs[name] = _hidden_value(
                name, _completed_expression_by_name[name],
            ).name
        if raw_period_order is not None:
            for aggregate in raw_period_order.find_all(exp.AggFunc):
                for column in aggregate.find_all(exp.Column):
                    if (column.name.casefold() not in _completed_expression_by_name
                            and not _get_phys_expr(column.name)):
                        raise SemanticBindingError(
                            f"Cannot sort the period answer by an aggregate of "
                            f"{column.name!r}: it is not a measure or dimension "
                            "of this model."
                        )
            period_order_clause = guard_query_divisions(raw_period_order).transform(
                _completed_predicate_operand,
            ).sql(dialect="postgres")
        sql = period_ast.sql(dialect="postgres")

    projection_outputs: list[str] = []
    projection_lineage: dict[str, set[str]] = {}
    if _has_period_answer:
        for position, rendered in select_pieces:
            item = _parse_projection(rendered)
            output = item.alias_or_name
            projection_outputs.append(output)
            if 0 <= position < len(_se_list):
                semantic_name = _se_list[position].inner_column
                if semantic_name:
                    projection_lineage.setdefault(semantic_name.lower(), set()).add(output)
    output_names = {name.lower(): name for name in projection_outputs if name}

    def _quoted_output(col: str) -> str:
        output = output_names.get(col.lower())
        if output:
            return _qid(output)
        if col.casefold() in unshown_sort_outputs:
            return _qid(unshown_sort_outputs[col.casefold()])
        if completed_final_projection and col in completed_output_aliases:
            return _qid(completed_output_aliases[col])
        aliases = projection_lineage.get(col.lower(), set())
        if len(aliases) > 1:
            raise SemanticBindingError(
                f"Cannot sort the period answer by {col!r}: it is selected "
                f"under several names. Sort by one of them."
            )
        if aliases:
            return _qid(next(iter(aliases)))
        raise SemanticBindingError(
            f"Cannot sort the period answer by {col!r}: it is not a "
            f"column of the persona query."
        )

    order_clause = ""
    _resolved_order = getattr(bound_query, "resolved_order", None)

    if getattr(bound_query.logical_query, "has_unresolvable_order", False):
        raw_order = _extract_raw_order_node(bound_query.logical_query)
        if period_order_clause:
            order_clause = period_order_clause
        elif raw_order is not None:
            _output_expression_by_name: dict[str, exp.Expression] = {}
            _output_expression_by_name_cf: dict[str, exp.Expression] = {}
            for _position, _rendered in select_pieces:
                try:
                    _item = _parse_projection(_rendered)
                except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
                    continue
                if isinstance(_item, exp.Alias):
                    _output_expression_by_name.setdefault(_item.alias, _item.this)
                    _output_expression_by_name_cf.setdefault(_item.alias.casefold(), _item.this)

            _bound_raw_order = (
                _resolved_order.bound_raw_order
                if _resolved_order is not None and _resolved_order.bound_raw_order is not None
                else bind_order_clause(
                    bound_query.logical_query,
                    bound_query.resolved_dimensions,
                    raw_order=raw_order,
                ).bound_raw_order
            )
            _guarded_order = guard_query_divisions(
                _bound_raw_order if _bound_raw_order is not None else raw_order
            )

            def _as_operand(expression: exp.Expression) -> exp.Expression:
                return exp.Paren(this=expression) if isinstance(expression, exp.Binary) else expression

            def _qualify_order(node):
                calculated = None if _has_period_answer else _calculated_statistic(node)
                if calculated is not None:
                    return calculated
                if isinstance(node, exp.Column):
                    name = node.name
                    target = node.meta.get(BOUND_ORDER_TARGET_META)
                    resolved_name = (
                        target.name
                        if target is not None and target.kind in ("dimension", "measure")
                        else name
                    )
                    if _has_period_answer:
                        period_name = (
                            target.name
                            if target is not None and target.kind != "unresolved"
                            else name
                        )
                        return sqlglot.parse_one(_quoted_output(period_name), read="postgres")
                    if node.find_ancestor(exp.AggFunc) is not None:
                        # Bug-11276: a written aggregate reads its bound row
                        # input. A SELECT label is not an input variable here.
                        input_expression = (
                            None if resolved_name in _semi_additive_value_by_name
                            or resolved_name.casefold() in _completed_expression_by_name
                            else _get_phys_expr(resolved_name)
                        )
                        if not input_expression:
                            raise SemanticBindingError(
                                f"Cannot resolve the input of the ORDER BY aggregate "
                                f"for {name!r}; sort by its selected output instead."
                            )
                        return _as_operand(sqlglot.parse_one(input_expression, read="postgres"))
                    if target is not None and target.kind == "output_alias":
                        if isinstance(node.parent, exp.Ordered):
                            return sqlglot.parse_one(_qid(target.name), read="postgres")
                        output = (
                            _output_expression_by_name.get(target.name)
                            or _output_expression_by_name_cf.get(target.name.casefold())
                        )
                        if output is not None:
                            return _as_operand(output.copy())
                        raise SemanticBindingError(
                            f"Cannot resolve ORDER BY column {name!r}: it is not a "
                            f"selected expression, a SELECT alias, or a known "
                            f"dimension/measure of this model."
                        )
                    if not isinstance(node.parent, exp.Ordered):
                        # Compound sort expressions resolve model inputs via the
                        # shared persona-scoped sort binding: dimensions to
                        # physical expressions, semi-additive/grouped measures
                        # to their governed values (never an output alias).
                        if target is not None and target.kind == "dimension":
                            input_expression = _get_phys_expr(resolved_name)
                            if input_expression:
                                return _as_operand(sqlglot.parse_one(input_expression, read="postgres"))
                        semi_additive = _semi_additive_value_by_name.get(resolved_name)
                        if semi_additive is not None:
                            return _as_operand(sqlglot.parse_one(semi_additive, read="postgres"))
                        grouped = _grouped_measure_value(resolved_name)
                        if grouped:
                            return _as_operand(sqlglot.parse_one(grouped, read="postgres"))
                        expr = _get_phys_expr(resolved_name)
                        if not expr:
                            raise SemanticBindingError(
                                f"Cannot resolve ORDER BY column {name!r}: it is not a "
                                f"selected expression, a SELECT alias, or a known "
                                f"dimension/measure of this model."
                            )
                        return _as_operand(sqlglot.parse_one(expr, read="postgres"))
                    expr = field_expr_by_name.get(resolved_name)
                    if not expr and (target is None or target.kind == "unresolved"):
                        expr = _select_alias_map.get(name)
                    if not expr:
                        expr = _grouped_measure_value(resolved_name)
                    if not expr:
                        # Bug-11977: an unshown balance sorts by its per-date value.
                        expr = _semi_additive_value_by_name.get(resolved_name)
                    if not expr:
                        expr = _get_phys_expr(resolved_name)
                    if not expr:
                        raise SemanticBindingError(
                            f"Cannot resolve ORDER BY column {name!r}: it is not a "
                            f"selected expression, a SELECT alias, or a known "
                            f"dimension/measure of this model."
                        )
                    return sqlglot.parse_one(expr, read="postgres")
                return node
            order_clause = _guarded_order.transform(_qualify_order, copy=False).sql(dialect="postgres")
    elif bound_query.logical_query.order_by:
        order_parts = []
        raw_outer_order = _extract_raw_order_node(bound_query.logical_query) if _has_period_answer else None
        _plain_order = _extract_raw_order_node(bound_query.logical_query)
        _order_targets = (
            _resolved_order.order_by_targets
            if _resolved_order is not None
            and len(_resolved_order.order_by_targets) == len(bound_query.logical_query.order_by)
            else bind_order_clause(
                bound_query.logical_query,
                bound_query.resolved_dimensions,
                raw_order=_plain_order,
            ).order_by_targets
        )
        for order_index, (col, direction) in enumerate(bound_query.logical_query.order_by):
            # Resolve ORDER BY columns via the shared persona-scoped sort
            # binding, then field_expr_by_name, grouped/semi-additive measure
            # values, and _get_phys_expr for columns not in SELECT.
            if _has_period_answer:
                ordered = (
                    raw_outer_order.expressions[order_index].this
                    if raw_outer_order is not None else None
                )
                if isinstance(ordered, exp.Literal) and ordered.is_int:
                    position = int(ordered.this) - 1
                    if not 0 <= position < len(projection_outputs):
                        raise SemanticBindingError("Period answer sort position is outside its projection.")
                    expr = str(position + 1)
                else:
                    expr = _quoted_output(col)
            else:
                target = _order_targets[order_index] if order_index < len(_order_targets) else None
                if target is not None and target.kind == "output_alias":
                    expr = _qid(target.name)
                else:
                    resolved_name = (
                        target.name
                        if target is not None and target.kind in ("dimension", "measure")
                        else col
                    )
                    expr = field_expr_by_name.get(resolved_name)
                    if not expr and (target is None or target.kind == "unresolved"):
                        expr = _select_alias_map.get(col)
                    if not expr:
                        expr = _grouped_measure_value(resolved_name)
                    if not expr:
                        # Bug-11977: an unshown balance sorts by its per-date value.
                        expr = _semi_additive_value_by_name.get(resolved_name)
                    if not expr:
                        expr = _get_phys_expr(resolved_name)
                if not expr:
                    raise SemanticBindingError(
                        f"Cannot resolve ORDER BY column {col!r}: it is not a "
                        f"selected expression, a SELECT alias, or a known "
                        f"dimension/measure of this model."
                    )
            order_parts.append(sort_item(fragment(expr), direction))
        order_clause = render(exp.Order(expressions=order_parts))

    if _has_period_answer:
        if period_composition is None and not canonical and getattr(bound_query, "source_evidence", None) is not None:
            from src.rewrite.period_composition import PeriodComposition

            period_composition = PeriodComposition(capture_source=True)
            bound_query.source_evidence.period_composition = period_composition
        if period_composition is not None:
            period_composition.lifted = frozenset(item.dimension_name for item in outer_period_filters)
            period_composition.selected = frozenset(item.dimension_name for item in selection_filters)
            period_composition.outer_predicates = any(
                period_predicate_stages.get(key) is not None and period_predicate_stages.get(key) != []
                for key in ("outer_having", "outer_where", "measure_filters", "raw_query")
            )
        # Balance step first, on the flat persona query. The asked period,
        # the sort and the limit are the outer derivation (Bug-10699).
        sql = _assemble_period_answer(
            sql,
            [item for item in outer_period_filters if item not in selection_filters],
            filter_col_type_by_name,
            target_dialect,
            order_clause,
            bound_query.logical_query.limit,
            bound_query.logical_query.offset,
            completed_output_aliases,
            outer_predicates=completed_outer_predicates,
            final_projection=completed_final_projection,
            period_plans=period_plans,
            selection_filters=selection_filters,
            period_maps=await _period_maps(
                bound_query, db, period_plans,
                target_dialect=target_dialect,
                security_column_owners=security_column_owners,
                allow_fanout=allow_fanout,
                composition=period_composition, lifted_filters=outer_period_filters,
            ),
            composition=period_composition,
        )
        if period_composition is not None and period_composition.capture_source:
            period_composition.source_sql = sql
        return _final_transpile(sql)

    if order_clause:
        sql = _append(sql, fragment(order_clause))
    sql = _append(sql, *_page(bound_query.logical_query.limit, bound_query.logical_query.offset))

    # Bug-10610: a semi-additive rule applies to per-date totals, so its
    # placeholders become an inner per-date window step over this same
    # governed relation and an outer aggregate (no-op without one).
    sql = layer_period_operations(sql, {}, {})
    return _final_transpile(sql)
