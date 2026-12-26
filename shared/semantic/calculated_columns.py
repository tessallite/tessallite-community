"""Calculated-measure column rendering helpers shared across services.

Originally lived in optimizer/src/ddl/_calculated_columns.py. Moved to shared
so the scheduler can render calculated-measure expressions during aggregate
refresh without importing across service boundaries.

A calculated measure carries a SQL-flavoured expression (parsed by
:func:`shared.semantic.calculated_expression.parse_expression`) and a
``calc_agg_mode`` that decides how it is materialised:

* ``per_row_then_aggregate`` — substitute each ``measure("x")`` reference
  with its row contribution, then wrap the full expression in the
  calculated measure's own ``default_agg`` (e.g. ``SUM(price * qty)``).
* ``expression_as_written`` — substitute each ``measure("x")`` reference
  with its aggregated form (e.g. ``SUM("revenue") / SUM("cost")``). The
  materialised value is not re-aggregatable; aggregate matcher requires
  exact grain match.

The expression is returned in canonical PostgreSQL. The caller places it in
its canonical statement, which the render boundary transpiles for the target.
"""
from __future__ import annotations

from typing import Any, Callable
from uuid import UUID

import sqlglot
from sqlglot import exp

from shared.aggregate_quantiles import aggregate_sql, is_quantile_agg_token
from shared.connector_qualify import column_node, identifier_node
from shared.schemas.measure_kinds import calculation_mode, is_calculated, is_time_variant
from shared.semantic.calculated_expression import (
    ExpressionValidationError,
    expand_safe_helpers,
    parse_expression,
)
from shared.semantic.sql_nodes import case_when, number


def per_row_operand_kind(default_agg: str | None) -> str:
    """Classify the effect of a measure's default on a per-row reference."""
    agg = (default_agg or "sum").lower()
    if agg == "count_distinct" or is_quantile_agg_token(agg):
        return "unsupported"
    if agg == "count":
        return "count"
    return "raw"


def per_row_measure_operand(
    operand: exp.Expression,
    *,
    measure_name: str,
    reference_name: str,
    reference_agg: str,
    outer_agg: str,
) -> exp.Expression:
    """Resolve an already bound operand's contribution to a per-row calculation."""
    kind = per_row_operand_kind(reference_agg)
    if kind == "unsupported":
        raise ValueError(
            f"calculated measure {measure_name!r} uses "
            f"per_row_then_aggregate but references non-additive "
            f"measure {reference_name!r}, whose value is a property of the "
            f"row set (a distinct count or a quantile) and cannot be "
            f"evaluated at fact grain; switch to expression_as_written"
        )
    if kind == "count":
        if outer_agg.lower() == "count_distinct":
            raise ValueError(
                f"calculated measure {measure_name!r} uses count_distinct "
                f"with per_row_then_aggregate but references COUNT measure "
                f"{reference_name!r}; distinct-counting COUNT's per-row 0/1 "
                f"contributions would change the requested measure semantics; "
                f"switch to expression_as_written"
            )
        return case_when(exp.Is(this=operand, expression=exp.Null()), number(0), number(1))
    return operand


def render_calculated_column_sql(
    measure: Any,
    *,
    ref_measures_by_name: dict[str, Any],
    source_column_names: dict[UUID, str],
    table_aliases: dict | None = None,
    source_table_ids: dict[UUID, UUID] | None = None,
) -> str:
    """Render the physical SELECT-list expression for a calculated measure column.

    Parameters
    ----------
    measure
        The calculated Measure ORM row being materialised.
    ref_measures_by_name
        Mapping of referenced measure name → Measure ORM row.
    source_column_names
        Mapping of referenced measure's ``id`` → its physical source column name.
    table_aliases
        Optional ``source_table_id → alias`` mapping for qualified references.
    source_table_ids
        Optional ``measure_id → source_table_id`` mapping for alias qualification.

    Returns
    -------
    str
        The physical SQL expression in canonical PostgreSQL (no trailing ``AS``).

    Raises
    ------
    ValueError
        When the expression references an unknown / calculated / variant measure,
        when a per-row reference is non-additive, or when outer count_distinct
        would operate on a COUNT reference's 0/1 row contributions.
    """
    def physical_operand(ref_meas: Any, ref_name: str) -> exp.Expression:
        ref_id = getattr(ref_meas, "id", None)
        col = source_column_names.get(ref_id)
        if not col:
            raise ValueError(
                f"calculated measure {measure.name!r}: referenced measure "
                f"{ref_name!r} has no resolvable source column"
            )
        ref_table_id = (source_table_ids or {}).get(ref_id)
        alias = table_aliases.get(ref_table_id) if table_aliases and ref_table_id is not None else None
        # Resolved catalogue names: delimiter characters are part of the name.
        if alias:
            return column_node(alias, col, strip_existing=False)
        return exp.Column(this=identifier_node(col, strip_existing=False))

    return _render_calculated(
        measure, ref_measures_by_name=ref_measures_by_name, operand=physical_operand,
    )


def render_calculated_model_expression(measure: Any, *, ref_measures_by_name: dict[str, Any]) -> str:
    """Render a calculated measure over the model surface, in canonical PostgreSQL.

    Each ``measure("x")`` operand names the referenced semantic measure, never
    its physical column: a physical name can equal another measure's name, and
    the governed model compiler owns resolving a measure to its source column.
    """
    return _render_calculated(
        measure, ref_measures_by_name=ref_measures_by_name,
        # Resolved catalogue names: delimiter characters are part of the name.
        operand=lambda ref_meas, _ref_name: exp.Column(
            this=identifier_node(str(ref_meas.name), strip_existing=False),
        ),
    )


def calculated_uses_percentile(measure: Any, ref_measures_by_name: dict[str, Any]) -> bool:
    """Whether the calculated measure's value is, or contains, an ordered-set percentile.

    True for a per-row measure whose own aggregation is a pNN or median, and
    for a calculated measure whose expanded leaves (at any nesting depth)
    default to a pNN or median measure.
    """
    def _uses(current: Any, seen: set[str]) -> bool:
        name = getattr(current, "name", None)
        if name in seen:
            return False
        seen.add(name)
        mode = calculation_mode(current)
        if mode == "per_row_then_aggregate" and is_quantile_agg_token(
            getattr(current, "default_agg", None)
        ):
            return True
        try:
            references = parse_expression(getattr(current, "expression", None) or "").references
        except ExpressionValidationError:
            return False
        for reference in references:
            ref_meas = ref_measures_by_name.get(reference.name)
            if ref_meas is None:
                continue
            if is_calculated(ref_meas):
                if _uses(ref_meas, seen):
                    return True
            elif is_quantile_agg_token(getattr(ref_meas, "default_agg", None)):
                return True
        return False

    return _uses(measure, set())


def _render_calculated(
    measure: Any,
    *,
    ref_measures_by_name: dict[str, Any],
    operand: Callable[[Any, str], exp.Expression],
) -> str:
    """Expand a calculated measure with ``operand`` per reference, then render it in canonical PostgreSQL.

    A calculated measure may reference another calculated measure. Its
    expression is expanded in calculation order: an as-written reference is
    the complete value of the referenced measure; a per-row reference is
    expanded at row level and aggregated once by its owning measure, or by
    the per-row measure that contains it.
    """
    expanded_ast = _expand_calculated(
        measure, ref_measures_by_name=ref_measures_by_name,
        operand=operand, context="aggregate", stack=(),
    )

    # The render boundary lowers an ordered-set percentile for the target.
    try:
        return expanded_ast.sql(dialect="postgres")
    except Exception as exc:
        raise ValueError(
            f"calculated measure {measure.name!r}: failed to render SQL: {exc}"
        ) from exc


def render_calculated_with_operand(
    measure: Any,
    *,
    ref_measures_by_name: dict[str, Any],
    operand: Callable[[Any, str], exp.Expression],
) -> str:
    """Render a calculated measure with a caller-supplied physical operand.

    Shared by the CTAS renderer and the modeller's bounded sample preview, so
    both expand nesting, calculation order and division guards the same way.
    """
    return _render_calculated(
        measure, ref_measures_by_name=ref_measures_by_name, operand=operand,
    )


def render_calculated_row_with_operand(
    measure: Any,
    *,
    ref_measures_by_name: dict[str, Any],
    operand: Callable[[Any, str], exp.Expression],
) -> str:
    """The row value of a per-row calculated measure, before any aggregation."""
    return _expand_calculated(
        measure, ref_measures_by_name=ref_measures_by_name,
        operand=operand, context="row", stack=(),
    ).sql(dialect="postgres")


def _wrap_per_row_aggregate(expanded: exp.Expression, outer_agg: str) -> exp.Expression:
    if outer_agg == "COUNT_DISTINCT":
        return exp.Count(this=exp.Distinct(expressions=[expanded]))
    return sqlglot.parse_one(
        aggregate_sql(outer_agg, expanded.sql(dialect="postgres")), read="postgres",
    )


def _expand_calculated(
    measure: Any,
    *,
    ref_measures_by_name: dict[str, Any],
    operand: Callable[[Any, str], exp.Expression],
    context: str,
    stack: tuple[str, ...],
    row_outer_agg: str | None = None,
) -> exp.Expression:
    """The expanded AST of one calculated measure in ``aggregate`` or ``row`` context."""
    measure_name = str(getattr(measure, "name", ""))
    if measure_name in stack:
        cycle = " -> ".join((*stack, measure_name))
        raise ValueError(f"calculated measures reference each other in a cycle: {cycle}")
    expression = getattr(measure, "expression", None) or ""
    try:
        parsed = parse_expression(expression)
    except ExpressionValidationError as exc:
        raise ValueError(
            f"calculated measure {measure.name!r} has an invalid expression: {exc}"
        ) from exc

    mode = calculation_mode(measure)
    own_outer_agg = (
        (getattr(measure, "default_agg", None) or "sum").upper()
        if mode == "per_row_then_aggregate"
        else None
    )
    if context == "row" and own_outer_agg is None:
        raise ValueError(
            f"calculated measure {measure.name!r} cannot be used at row level: "
            "an expression_as_written calculated measure is only a completed "
            "value and cannot be nested inside a per_row_then_aggregate "
            "calculated measure"
        )
    child_row_agg = row_outer_agg if context == "row" else own_outer_agg
    row_context = context == "row" or mode == "per_row_then_aggregate"
    replacements: dict[str, exp.Expression] = {}
    for ref in parsed.references:
        ref_meas = ref_measures_by_name.get(ref.name)
        if ref_meas is None:
            raise ValueError(
                f"calculated measure {measure.name!r} references unknown "
                f"measure {ref.name!r}"
            )
        if is_calculated(ref_meas):
            replacements[ref.placeholder] = exp.Paren(this=_expand_calculated(
                ref_meas,
                ref_measures_by_name=ref_measures_by_name,
                operand=operand,
                context="row" if row_context else context,
                stack=(*stack, measure_name),
                row_outer_agg=child_row_agg,
            ))
            continue
        if is_time_variant(ref_meas):
            raise ValueError(
                f"calculated measure {measure.name!r} cannot be materialised: "
                f"it references variant measure {ref.name!r} "
                f"(nested variant — out of scope for CTAS)"
            )
        # Bug-7183: reject semi-additive measures — their aggregation
        # semantics (LAST/FIRST_NON_EMPTY) cannot be expressed as a
        # plain AGG(col) in a CTAS SELECT.  The previous code silently
        # emitted the raw default_agg tag (e.g. "LAST_NON_EMPTY(col)")
        # which is not valid SQL, or fell back to SUM — wrong numbers.
        _ref_sa_behavior = getattr(ref_meas, "semi_additive_behavior", None)
        if _ref_sa_behavior:
            raise ValueError(
                f"calculated measure {measure.name!r} cannot be materialised: "
                f"it references semi-additive measure {ref.name!r} "
                f"(behavior: {_ref_sa_behavior}); semi-additive aggregation "
                f"semantics cannot be preserved in a calculated expression"
            )
        quoted_col = operand(ref_meas, ref.name)
        if row_context:
            replacements[ref.placeholder] = per_row_measure_operand(
                quoted_col,
                measure_name=measure.name,
                reference_name=ref.name,
                reference_agg=getattr(ref_meas, "default_agg", None) or "sum",
                outer_agg=child_row_agg or own_outer_agg or "SUM",
            )
        else:
            agg = (getattr(ref_meas, "default_agg", None) or "sum").upper()
            if agg == "COUNT_DISTINCT":
                # big_int: a PostgreSQL COUNT is bigint, so SQL Server writes COUNT_BIG.
                replacements[ref.placeholder] = exp.Count(
                    this=exp.Distinct(expressions=[quoted_col]), big_int=True,
                )
            else:
                # The source route's renderer: a pNN or median default is an
                # ordered-set percentile, never a function named P50.
                replacements[ref.placeholder] = sqlglot.parse_one(
                    aggregate_sql(agg, quoted_col.sql(dialect="postgres")), read="postgres",
                )

    def _substitute(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Column) and node.name in replacements:
            return replacements[node.name].copy()
        return node

    expanded_ast = expand_safe_helpers(parsed.ast.copy().transform(_substitute))
    # A per-row measure wrapped by its parent context carries its own outer
    # aggregate; when the parent itself is per-row, the ancestor's outer
    # aggregate wraps the combined expression once.
    if mode == "per_row_then_aggregate" and context != "row" and own_outer_agg is not None:
        expanded_ast = _wrap_per_row_aggregate(expanded_ast, own_outer_agg)
    return expanded_ast


def calculated_physical_col_name(measure: Any) -> str:
    """Physical column name for a calculated measure in the CTAS."""
    from shared.semantic.grain_resolver import bound_ident

    mode = calculation_mode(measure)
    if mode == "per_row_then_aggregate":
        agg = (getattr(measure, "default_agg", None) or "sum").lower()
        return bound_ident(f"{measure.name}__{agg}")
    return bound_ident(f"{measure.name}__calculated")


def calculated_stat_type(measure: Any) -> str:
    """``stat_type`` recorded on the ``AggregateColumn`` row."""
    mode = calculation_mode(measure)
    if mode == "per_row_then_aggregate":
        return (getattr(measure, "default_agg", None) or "sum").lower()
    return "calculated"


def single_value_statistics(value_sql: str) -> dict[str, str]:
    """What each SQL function returns over the one value ``value_sql`` of a group.

    A measure calculated as written has one value per result row, so a function
    around it reads a set of one value, as PostgreSQL would. Functions that are
    absent here (SUM, AVG, MIN, MAX, a percentile) return the value itself.
    """
    count = f"CAST(CASE WHEN ({value_sql}) IS NULL THEN 0 ELSE 1 END AS BIGINT)"
    population = f"CASE WHEN ({value_sql}) IS NULL THEN NULL ELSE 0 END"
    # Always NULL, and written over the value: without the aggregates of the
    # value a statement with no GROUP BY would return one row per fact row.
    sample = f"CAST(CASE WHEN ({value_sql}) IS NULL THEN NULL ELSE NULL END AS NUMERIC)"
    return {
        "count": count, "count_distinct": count,
        "stddev": sample, "stddev_samp": sample, "variance": sample, "var_samp": sample,
        "stddev_pop": population, "var_pop": population, "variance_pop": population,
    }
