"""Source-path SELECT pieces for measures, including time comparisons (Bug-5171: split out of ``source_sql``)."""
from __future__ import annotations

import types
from typing import Any
import sqlglot
from sqlglot import exp
from shared.aggregate_quantiles import aggregate_sql
from shared.connector_qualify import safe_ident
from shared.schemas.measure_kinds import calculation_mode, default_aggregation, is_calculated, is_composite, is_semi_additive, is_time_variant
from shared.semantic.calculated_columns import per_row_measure_operand, single_value_statistics
from shared.semantic.sql_nodes import fragment, number, paren, render
from shared.schemas.measure_formats import (
    TIME_VARIANT_FAMILY,
    variant_aggregation_error,
)
from shared.semantic.calculated_expression import expand_safe_helpers, guard_query_divisions
from shared.semantic.variant_date import calculation_over_variant_message
from src.ir.logical_query import (
    BoundQuery,
    MeasureUndefinedAtGrainError,
    SemanticBindingError,
)
from src.rewrite.calendar_support import (
    _is_time_dimension,
    _semi_additive_agg,
    DEFAULT_DATE_SETTING,
    default_date_on_persona_surface,
    measure_default_date,
    missing_default_date_error,
    unavailable_default_date_error,
    unjoinable_default_date_error,
)
from src.rewrite.comparison_in_statement import VALUE_KINDS, written_statistic
from src.rewrite.dialects import parse_one_strict
from src.rewrite.bare_aggregate import is_bare_aggregate, is_distinct_sum_avg, substitute_completed_aggregate
from src.rewrite.period_operations import (
    period_placeholder,
    period_reference_placeholder,
)
from src.rewrite.variant_date import (
    VariantAxis,
    unjoinable_variant_date_error,
)
from shared.connector_qualify import _DATE_TYPES as _CQ_DATE_TYPES
from shared.connector_qualify import _TIMESTAMP_TYPES as _CQ_TIMESTAMP_TYPES
from shared.connector_qualify import normalize_type_token as _cq_normalize_type_token
from src.rewrite.source_dependencies import (
    _extract_raw_order_node,
)
from src.rewrite.source_select_pieces import (
    _record_consumed_default,
)


_VARIANT_DATE_ANCHOR_TYPES: frozenset[str] = _CQ_DATE_TYPES | _CQ_TIMESTAMP_TYPES

# Legacy default aggregation tokens that encode a balance behaviour.
_SA_NON_SQL_AGGS: frozenset[str] = frozenset({
    "LAST_NON_EMPTY", "FIRST_NON_EMPTY", "BY_ACCOUNT", "AVG_OF_CHILDREN",
})


def _as(expression: str, quoted_alias: str) -> str:
    """``<expression> AS <alias>`` (Bug-5173: built as a node, rendered once)."""
    return render(exp.Alias(this=fragment(expression), alias=fragment(quoted_alias)))


def _paren_sql(expression: str) -> str:
    return render(paren(fragment(expression)))


def _wrap_agg(agg: str, inner: str) -> str:
    """Render the shared canonical SQL aggregate over inner."""
    return aggregate_sql(agg, inner)


def _measure_identity(measure: Any) -> Any:
    """The bound identity of a resolved measure record: its id, else its name."""
    return getattr(measure, "id", None) or measure.name


def _missing_variant_axis_message(measure: Any, bound_query: Any, axis: VariantAxis) -> str:
    """Say why a time variant found no period to be calculated for."""
    name = getattr(measure, "name", "")
    cohorts = [
        dimension.name for dimension in getattr(bound_query, "resolved_dimensions", None) or []
        if _is_time_dimension(dimension) and not axis.holds(dimension)
    ]
    if cohorts:
        # Bug-10848: a time field of another date or calendar is a cohort,
        # not the figure's period.
        return (
            f"The time field {cohorts[0]!r} is built on a different date or calendar than "
            f"the period figure {name!r}, so it is an independent time cohort "
            "and cannot be the period the figure is calculated for. Add a period "
            "of the figure's own date (for example its year or month) to the "
            f"grouping; {cohorts[0]!r} can then stay as an ordinary grouping."
        )
    return _no_period_message([name])

def _no_period_message(names: list[str]) -> str:
    """The reason given when a time-comparison measure has no period at all.

    One wording for every caller (SQL, the web, the Excel add-in and, through
    the gateway, a PivotTable): it names the measure and says what to add.
    """
    quoted = ", ".join(repr(name) for name in names)
    if len(names) == 1:
        return (
            f"Time-comparison measure {quoted} needs a date field on the report. "
            "Add a period of its date (for example the year or the month) to "
            "the report."
        )
    return (
        f"Time-comparison measures {quoted} need a date field on the report. "
        "Add a period of their date (for example the year or the month) to "
        "the report."
    )

def _variant_date_expression(
    axis: VariantAxis,
    measure: Any,
    *,
    columns_by_id: dict,
    alias_by_table_id: dict,
    uda_expr_by_id: dict,
    with_type: bool = False,
):
    """The physical expression of a time variant's date.

    Bug-10950 / Bug-10951: the date is the base measure's default date
    dimension, resolved by ``rewrite.variant_date`` over the caller's
    persona-scoped model. A physical column renders as its qualified column;
    a user-defined attribute of type date is inlined as its expression, the
    same way the semi-additive behaviours use it. The report's time fields,
    the hierarchy's own date and sibling dates are never consulted.

    When ``with_type`` is True, returns ``(expr, source_data_type)`` so a
    calendar-table join coerces the correct side.
    """
    axis.require()
    kind, reference_id = axis.reference
    if kind == "column":
        mc = columns_by_id.get(reference_id)
        alias = alias_by_table_id.get(mc.model_table_id) if mc is not None else None
        if not alias:
            raise unjoinable_variant_date_error(measure)
        dtype = _cq_normalize_type_token(getattr(mc, "data_type", None))
        if dtype not in _VARIANT_DATE_ANCHOR_TYPES:
            raise SemanticBindingError(
                f"Measure {getattr(measure, 'name', '')!r}: the "
                f"{DEFAULT_DATE_SETTING} of its base measure is not a date or "
                f"timestamp. Choose a date for the {DEFAULT_DATE_SETTING} and "
                f"deploy the model."
            )
        expr = f"{safe_ident(alias)}.{safe_ident(mc.column_name)}"
        return (expr, getattr(mc, "data_type", None)) if with_type else expr
    uda_expr = uda_expr_by_id.get(reference_id)
    if uda_expr is None:
        raise unjoinable_variant_date_error(measure)
    expr = _paren_sql(uda_expr)
    return (expr, "date") if with_type else expr

def _build_measure_select_pieces(
    bound_query: BoundQuery,
    *,
    columns_by_id: dict,
    alias_by_table_id: dict,
    uda_expr_by_id: dict,
    _variant_base_map: dict,
    variant_axes: dict,
    period_plans: dict,
    calc_parsed_by_name: dict,
    calc_ref_measures_by_name: dict,
    _se_list: list,
    grain_names_set: set,
    _sa_has_time_in_grain: bool,
    _qid,
    _qcol,
    _pg_qcol,
    _get_phys_expr,
    _position_for_column,
) -> tuple:
    """Render measure SELECT pieces (extracted from ``_build_source_sql``;
    Phase 3 internal decomposition, behaviour-identical).

    Returns ``(select_pieces, field_expr_by_name, _variant_extra_group_by,
    semi_additive_value_by_name)`` to be merged into the caller's
    accumulators.
    """
    select_pieces: list[tuple[int, str]] = []
    field_expr_by_name: dict[str, str] = {}
    # Bug-10656: the grouped value expression of each bare semi-additive
    # measure, keyed by measure name and output alias, so a HAVING that names
    # the measure tests the same value the SELECT returns.
    semi_additive_value_by_name: dict[str, str] = {}
    _variant_extra_group_by: list[str] = []
    _TAIL = 10**9  # sentinel for items appended after SELECT items
    from src.rewrite.calendar_support import _unaggregated_measure_occurrences

    # The binder has already resolved SQL's case-insensitive references and
    # recorded the measure each aggregated spelling bound to, including a
    # source column name accepted for a renamed measure. Every per-measure
    # inventory resolves an occurrence through that record (by measure id, as
    # a derived relation may relabel the measure), retaining raw_text and
    # projection ordinals for occurrence-specific rendering (F1/F2/F3).
    # Spellings of one bound measure may arrive as several records whose
    # names differ (a dimension's semantic and physical spellings, in any
    # case). The first record of each identity represents it: every inventory
    # is keyed by that record's name and the render loop emits that record.
    _measure_representatives: dict[Any, Any] = {}
    for measure in bound_query.resolved_measures:
        _measure_representatives.setdefault(_measure_identity(measure), measure)
    _resolved_measure_by_lower = {
        measure.name.lower(): _measure_representatives[_measure_identity(measure)]
        for measure in bound_query.resolved_measures
    }
    _resolved_measure_name_by_id = {
        measure.id: _measure_representatives[_measure_identity(measure)].name
        for measure in bound_query.resolved_measures
        if getattr(measure, "id", None) is not None
    }
    # A dimension aggregated in the query binds to a query-local measure; its
    # spellings resolve through the same record as a model measure's.
    _aggregate_inputs = {
        **bound_query.aggregated_dimension_inputs, **bound_query.aggregate_measure_inputs,
    }
    _aggregate_inputs_by_lower = {
        spelling.lower(): measure for spelling, measure in _aggregate_inputs.items()
    }

    def _canonical_measure_name(name: str) -> str:
        bound_id = getattr(
            _aggregate_inputs.get(name) or _aggregate_inputs_by_lower.get(name.lower()), "id", None,
        )
        named = _resolved_measure_by_lower.get(name.lower())
        if named is not None and getattr(named, "id", None) in (bound_id, None):
            return named.name
        return _resolved_measure_name_by_id.get(bound_id) or getattr(named, "name", name)

    # A bare projection the binder bound as a grouping value is a row value,
    # projected by the dimension writer; it is not an occurrence of the
    # measure. The binder completes a bare spelling outside the grouping key at
    # the measure's own aggregation and binds the others as that grouping value.
    _grouping_values = [
        dimension for dimension in bound_query.resolved_dimensions
        if getattr(dimension, "is_measure_as_dimension", False)
    ]
    _grouping_value_names = {dimension.name.casefold() for dimension in _grouping_values}
    _grouping_value_ids = {
        str(dimension.id) for dimension in _grouping_values if getattr(dimension, "id", None) is not None
    }
    _ungrouped_bare_spellings = {
        str(name).casefold()
        for name in getattr(bound_query.logical_query, "ungrouped_bare_columns", None) or ()
    }
    _bare_inputs_by_fold = {
        spelling.casefold(): measure for spelling, measure in bound_query.bare_measure_inputs.items()
    }

    def _binds_grouping_value(spelling: str) -> bool:
        folded = spelling.casefold()
        if folded in _ungrouped_bare_spellings:
            return False
        bound_id = getattr(_bare_inputs_by_fold.get(folded), "id", None)
        return folded in _grouping_value_names or (
            bound_id is not None and str(bound_id) in _grouping_value_ids
        )

    def _bare_label(item: Any, measure_name: str) -> str:
        """PostgreSQL's label for a bare occurrence: its alias or its spelling."""
        alias = getattr(item, "alias", None)
        if alias:
            return alias
        spelling = getattr(item, "inner_column", None) or measure_name
        if spelling.casefold() == measure_name.casefold():
            return measure_name
        raw_text = getattr(item, "raw_text", None)
        column = raw_text and sqlglot.parse_one(raw_text, read="postgres").find(exp.Column)
        if not column:
            return spelling
        return column.name if column.this.quoted else column.name.lower()

    _unaggregated_occurrences = _unaggregated_measure_occurrences(bound_query)
    _bare_projection_occurrences: dict[str, list[tuple[int, Any]]] = {}
    for _idx, _item, _name, _is_bare, _has_aggregate in _unaggregated_occurrences:
        if _has_aggregate and not _is_bare:
            raise SemanticBindingError(
                f"Measure {_name!r} is referenced outside an aggregate inside a "
                "grouped aggregate expression; this projection cannot be served "
                "without changing its meaning."
            )
        if _is_bare and _idx >= 0 and not _binds_grouping_value(
            getattr(_item, "inner_column", None) or _name,
        ):
            _bare_projection_occurrences.setdefault(_name, []).append((_idx, _item))
    _aggregate_occurrence_names = {
        _canonical_measure_name(_item.inner_column).lower()
        for _item in _se_list
        if getattr(_item, "inner_column", None)
        and getattr(_item, "agg_function", None)
    }
    _mixed_occurrence_measure_names = (
        set(_bare_projection_occurrences) & _aggregate_occurrence_names
    )
    _mixed_measure_names = {
        measure.name
        for measure in _measure_representatives.values()
        if (getattr(measure, "name", None) or "").lower()
        in _mixed_occurrence_measure_names
    }
    _repeated_bare_occurrence_names = {
        name.lower()
        for name, occurrences in _bare_projection_occurrences.items()
        if len(occurrences) > 1
    }
    _repeated_bare_measure_names = {
        measure.name
        for measure in _measure_representatives.values()
        if (getattr(measure, "name", None) or "").lower()
        in _repeated_bare_occurrence_names
        and not is_time_variant(measure)
    }

    # Identify measures handled by passthrough expressions (e.g. SUM(col * 2))
    # so the measure loop below can skip them and avoid duplicate SELECT items.
    passthrough_measure_names: set[str] = set()
    for e in _se_list:
        if e.classification == "passthrough" and e.inner_column and e.agg_function:
            passthrough_measure_names.add(_canonical_measure_name(e.inner_column))

    # Bug-1066: a composable aggregate expression (e.g. SUM(fee)/SUM(base),
    # CASE/COALESCE/ratio over aggregates) is rendered IN FULL by the
    # literal/passthrough loop. Its COMPONENT columns (fee, base) are recorded
    # as ``requested_measures`` by the parser so the matcher knows every column
    # the expression needs — but on the SOURCE path the measure loop must NOT
    # also emit each component as a standalone ``SUM(fee) AS fee`` column, or
    # the result leaks extra columns (``?column?, fee, base`` instead of one).
    # Collect the component columns of every composable expression, then skip
    # any that does NOT also appear as a standalone analytical/literal measure
    # of its own (a measure used both inside a composite AND on its own stays).
    _composable_component_names: set[str] = set()
    for e in _se_list:
        if getattr(e, "composable", False):
            for _col, _fn in getattr(e, "inner_aggregates", []) or []:
                if _col and _col != "__row_count":
                    _composable_component_names.add(_canonical_measure_name(_col))
        elif e.classification == "passthrough":
            node = sqlglot.parse_one(e.raw_text, read="postgres")
            bare = node.this if isinstance(node, exp.Alias) else node
            if not isinstance(bare, exp.Column):
                semantic_names = {measure.name for measure in _measure_representatives.values()}
                _composable_component_names.update(
                    name for column in node.find_all(exp.Column)
                    if (name := _canonical_measure_name(column.name)) in semantic_names
                )
    # A time comparison the statement only tests or sorts by is calculated
    # like an operand of a formula: completed, and not a column of the answer.
    _composable_component_names |= set(bound_query.unshown_measure_names)
    _standalone_measure_names: set[str] = set()
    for e in _se_list:
        if e.classification == "analytical" and e.inner_column:
            _standalone_measure_names.add(_canonical_measure_name(e.inner_column))
        elif e.classification == "literal" and e.agg_function == "count":
            _standalone_measure_names.add("__row_count")
    passthrough_measure_names |= (
        _composable_component_names - _standalone_measure_names
    )
    # An inline aggregate consumes a dependency, not every SELECT occurrence
    # of that measure. Keep separately requested analytical siblings.
    passthrough_measure_names -= _standalone_measure_names
    passthrough_measure_names -= _mixed_measure_names

    # Build measure → user alias map from select_expressions so we can
    # preserve user-provided aliases (e.g. SUM(amount) AS total_amount).
    _measure_user_alias: dict[str, str] = {}
    _unaliased_aggregate_names: dict[int, str] = {}
    for _idx, _e in enumerate(_se_list):
        if _e.classification == "analytical" and _e.inner_column and not _e.alias and _e.agg_function:
            _projection = parse_one_strict(
                _e.raw_text, read="postgres",
            )
            # PostgreSQL retains the inner function's label through casts
            # and parentheses, and names scalar wrappers for that function.
            while isinstance(_projection, (exp.Cast, exp.Paren)):
                _projection = _projection.this
            if isinstance(_projection, exp.Func):
                _unaliased_aggregate_names[_idx] = (
                    _projection.name if isinstance(_projection, exp.Anonymous)
                    else _projection.sql_name()
                ).lower()
        if (
            _e.classification == "analytical"
            and _e.inner_column
            and _e.alias
            and _canonical_measure_name(_e.inner_column).lower() not in _mixed_occurrence_measure_names
        ):
            _measure_user_alias[_canonical_measure_name(_e.inner_column)] = _e.alias
        elif _idx in _unaliased_aggregate_names:
            _measure_user_alias[_canonical_measure_name(_e.inner_column)] = _unaliased_aggregate_names[_idx]
    for _name, _bare_items in _bare_projection_occurrences.items():
        _canonical_name = getattr(_resolved_measure_by_lower.get(_name.lower()), "name", None)
        _bare_alias = _canonical_name and _bare_label(_bare_items[0][1], _canonical_name)
        if _canonical_name and _bare_alias != _canonical_name:
            if _canonical_name in _repeated_bare_measure_names:
                _measure_user_alias[_canonical_name] = _bare_alias
            else:
                _measure_user_alias.setdefault(_canonical_name, _bare_alias)
    for _name in _mixed_measure_names:
        _bare_items = _bare_projection_occurrences[_name.lower()]
        _measure_user_alias[_name] = _bare_label(_bare_items[0][1], _name)

    # Build measure → user-requested agg map so AVG/MIN/MAX queries are not
    # silently coerced to the measure's stored default_agg (Bug-118).
    _measure_requested_agg: dict[str, str] = {}
    for _e in _se_list:
        if _e.classification == "analytical" and _e.inner_column and _e.agg_function:
            if _canonical_measure_name(_e.inner_column).lower() not in _mixed_occurrence_measure_names:
                _measure_requested_agg[_canonical_measure_name(_e.inner_column)] = _e.agg_function
    # Bug-1066: a SCALAR-WRAPPED aggregate (ROUND(AVG(x), 2),
    # CAST(AVG(x) AS NUMERIC(18,4)), ABS(SUM(x)), …) is classified
    # "analytical" by the parser — inner_column=x, agg_function=avg — so it can
    # route to a matching aggregate. But on the SOURCE path the measure loop
    # below only re-emitted ``AGG(x)`` via ``_wrap_agg`` and DROPPED the outer
    # ROUND/CAST/ABS wrapper, returning the raw aggregate (wrong number, not
    # just wrong type). Capture the wrapped raw_text per measure so the loop can
    # render the FULL expression with the aggregate's inner column substituted
    # by its physical column. Keyed by inner_column; only stored when the
    # raw_text contains a scalar wrapper or a DISTINCT input modifier.
    # Keyed by inner_column (single-occurrence measures) AND by select-
    # expression index (so the multi-agg branch — SELECT CAST(SUM(x)),
    # CAST(AVG(x)) where the same measure appears twice — can preserve each
    # wrapper independently).
    _measure_scalar_wrapped_raw: dict[str, str] = {}
    _idx_scalar_wrapped_raw: dict[int, str] = {}
    for _idx_sw, _e in enumerate(_se_list):
        if (
            _e.classification == "analytical"
            and _e.inner_column
            and _e.agg_function
            and _e.raw_text
            and _canonical_measure_name(_e.inner_column).lower() not in _mixed_occurrence_measure_names
        ):
            # Alias belongs to this SELECT occurrence. CAST's AS and quoted
            # headings are expression syntax, so separate only the outer AST
            # Alias before deciding whether the aggregate is wrapped.
            _raw_ast = sqlglot.parse_one(
                _e.raw_text, read="postgres",
            )
            if isinstance(_raw_ast, exp.Alias):
                _raw_ast = _raw_ast.this
            _raw_no_alias = guard_query_divisions(_raw_ast).sql(dialect="postgres")
            # Bug-11239: SUM/AVG DISTINCT must retain their input modifier;
            # rebuilding these as ordinary AGG(column) changes the population.
            if is_distinct_sum_avg(_raw_ast) or not is_bare_aggregate(_raw_no_alias, parse_error_is_bare=True):
                _measure_scalar_wrapped_raw[_canonical_measure_name(_e.inner_column)] = _raw_no_alias
                _idx_scalar_wrapped_raw[_idx_sw] = _raw_no_alias

    # Bug-880: Build ordered list of (measure_name, agg_func, alias, pos)
    # for *every* analytical select_expression so that queries like
    # SELECT MIN(x), MAX(x) produce two SELECT columns, not one.
    # When a measure appears in multiple expressions, we emit one SELECT
    # piece per expression (not per resolved measure) and disambiguate
    # aliases using the same _emitted_aliases pattern as rewrite_for_aggregate.
    _multi_agg_expressions: list[tuple[str, str, str | None, int]] = []
    _measure_expr_count: dict[str, int] = {}
    for _idx, _e in enumerate(_se_list):
        if (
            _e.classification == "analytical"
            and _e.inner_column
            and _canonical_measure_name(_e.inner_column).lower() not in _mixed_occurrence_measure_names
        ):
            _name = _canonical_measure_name(_e.inner_column)
            _multi_agg_expressions.append((_name, _e.agg_function or "", _e.alias, _idx))
            _measure_expr_count[_name] = _measure_expr_count.get(_name, 0) + 1
    _has_multi_agg_measures = any(c > 1 for c in _measure_expr_count.values())
    _emitted_aliases: set[str] = set()

    def _phys_for_measure(ref_meas: Any) -> str | None:
        mc = columns_by_id.get(getattr(ref_meas, "source_column_id", None))
        if mc is not None:
            a = alias_by_table_id.get(mc.model_table_id)
            if a:
                return _qcol(a, mc.column_name)
        uda_id = getattr(ref_meas, "user_defined_attribute_id", None)
        if uda_id:
            body = uda_expr_by_id.get(uda_id)
            if body:
                return _paren_sql(body)
        return None

    def _measure_projection_position(measure_name: str) -> int:
        # A completed bare occurrence keeps its own SELECT ordinal, whatever
        # spelling bound it; the name lookup below cannot see a source-column
        # spelling of a renamed measure.
        bare_occurrences = _bare_projection_occurrences.get(measure_name.lower())
        if bare_occurrences:
            return bare_occurrences[0][0]
        for name, _, _, position in _multi_agg_expressions:
            if name == measure_name:
                return position
        return _position_for_column(measure_name)

    _bare_occurrence_expression_by_name: dict[str, str] = {}
    _mixed_physical_expression_by_name: dict[str, str] = {}
    _mixed_measure_seen: set[str] = set()
    _occurrence_preservation_names = (
        _mixed_measure_names | _repeated_bare_measure_names
    )

    def _calc_agg_or_fail(
        agg: str, measure_name: str, ref_name: str | None = None
    ) -> str:
        # F-015-12: inside a calculated-measure expansion, a semi-additive
        # ``default_agg`` token (LAST_NON_EMPTY, FIRST_NON_EMPTY, …) carried by
        # a measure whose ``semi_additive_behavior`` is unset — a data
        # inconsistency from an import or a row created before the save-time
        # gate existed — was previously replaced with SUM.  That silently turns
        # a point-in-time balance into a meaningless total of period snapshots:
        # a wrong number with no error.  Fail loud instead, mirroring the
        # semi-additive-reference gate above; the row must be repaired
        # (revalidation marks it ``is_invalid``), never summed.
        if (agg or "").upper() in _SA_NON_SQL_AGGS:
            if ref_name is not None:
                raise SemanticBindingError(
                    f"Calculated measure {measure_name!r} references "
                    f"{ref_name!r}, whose default aggregation {agg!r} is a "
                    f"semi-additive balance token but no semi_additive_behavior "
                    f"is set; it cannot be safely aggregated inside a calculated "
                    f"expression. Repair the measure definition — its "
                    f"aggregation is inconsistent."
                )
            raise SemanticBindingError(
                f"Calculated measure {measure_name!r} has default aggregation "
                f"{agg!r}, a semi-additive balance token but no "
                f"semi_additive_behavior is set; it cannot be aggregated as the "
                f"outer step of a per-row calculated measure. Repair the measure "
                f"definition — its aggregation is inconsistent."
            )
        return agg

    def _calculated_outer_agg(measure: Any) -> str:
        return _calc_agg_or_fail(
            default_aggregation(measure).upper(), measure.name,
        )

    def _expand_calculated_ast(
        measure: Any, *, context: str, row_outer_agg: str | None = None,
        stack: tuple[str, ...] = (), complete_period=None,
    ) -> exp.Expression:
        """Expand one calculated measure, including references to other calculations.

        ``context`` is ``row`` for a per-row expression that an enclosing
        measure will aggregate, or ``value`` for a completed value at the query
        grain. The calculation order is preserved: as-written references become
        completed values, and a per-row child is aggregated by its own measure
        unless its parent is per-row, where the parent aggregates once.
        """
        measure_name = str(getattr(measure, "name", ""))
        if measure_name in stack:
            raise SemanticBindingError(
                "Calculated measures reference each other in a cycle: "
                + " -> ".join((*stack, measure_name))
            )
        mode = calculation_mode(measure)
        if context == "row" and mode != "per_row_then_aggregate":
            raise SemanticBindingError(
                f"Calculated measure {measure.name!r} cannot be used at row level: "
                "an expression_as_written calculated measure is a completed value "
                "and cannot be nested inside a per_row_then_aggregate calculation."
            )
        build_row = context == "row" or (
            mode == "per_row_then_aggregate" and context == "value"
        )
        own_outer = (
            _calculated_outer_agg(measure)
            if mode == "per_row_then_aggregate" else None
        )
        effective_row_agg = row_outer_agg if context == "row" and row_outer_agg else own_outer
        parsed = calc_parsed_by_name.get(measure.name)
        if parsed is None:
            raise SemanticBindingError(
                f"Calculated measure {measure.name!r} is missing its parsed expression."
            )
        replacements: dict[str, exp.Expression] = {}
        for ref in parsed.references:
            ref_meas = calc_ref_measures_by_name.get(ref.name)
            if ref_meas is None:
                raise SemanticBindingError(
                    f"Calculated measure {measure.name!r} references unknown measure {ref.name!r}."
                )
            if is_calculated(ref_meas):
                replacements[ref.placeholder] = exp.Paren(this=_expand_calculated_ast(
                    ref_meas,
                    context="row" if build_row else "value",
                    row_outer_agg=effective_row_agg,
                    stack=(*stack, measure_name),
                    complete_period=complete_period,
                ))
                continue
            if is_time_variant(ref_meas):
                raise SemanticBindingError(
                    f"Calculated measure {measure.name!r} cannot be answered. "
                    + calculation_over_variant_message([ref.name])
                )
            if is_semi_additive(ref_meas):
                raise SemanticBindingError(
                    f"Calculated measure {measure.name!r} references the "
                    f"semi-additive measure {ref.name!r} "
                    f"(behavior: {ref_meas.semi_additive_behavior}); semi-additive "
                    "measures cannot be used inside a calculated expression because "
                    "their aggregation semantics (point-in-time balance) cannot be "
                    "preserved in a formula. Reference a non-semi-additive measure instead."
                )
            if (is_composite(ref_meas)
                    or getattr(ref_meas, "cross_model_source_model_id", None) is not None):
                raise SemanticBindingError(
                    f"Calculated measure {measure.name!r} cannot reference composite "
                    f"or cross-model measure {ref.name!r}. Use a measure backed by a "
                    "source column or user-defined attribute in this model."
                )
            phys = _phys_for_measure(ref_meas)
            if phys is None:
                raise SemanticBindingError(
                    f"Cannot resolve physical expression for {ref.name!r} "
                    f"referenced by {measure.name!r}."
                )
            ref_agg = default_aggregation(ref_meas)
            if build_row:
                operand = sqlglot.parse_one(phys, read="postgres")
                try:
                    replacements[ref.placeholder] = per_row_measure_operand(
                        operand,
                        measure_name=measure.name,
                        reference_name=ref.name,
                        reference_agg=ref_agg,
                        outer_agg=effective_row_agg or own_outer or "SUM",
                    )
                except ValueError as exc:
                    raise SemanticBindingError(str(exc)) from exc
            else:
                ref_agg = _calc_agg_or_fail(ref_agg, measure.name, ref.name)
                _record_consumed_default(bound_query, ref_meas)
                replacements[ref.placeholder] = sqlglot.parse_one(
                    (complete_period or _wrap_agg)(ref_agg, phys), read="postgres",
                )

        def _substitute(node: exp.Expression) -> exp.Expression:
            if isinstance(node, exp.Column) and node.name in replacements:
                return replacements[node.name].copy()
            return node

        expanded_ast = expand_safe_helpers(parsed.ast.copy().transform(_substitute))
        if mode == "per_row_then_aggregate" and context == "value" and own_outer is not None:
            complete = complete_period or _wrap_agg
            completed = complete(own_outer, expanded_ast.sql(dialect="postgres"))
            expanded_ast = sqlglot.parse_one(completed, read="postgres")
        return expanded_ast

    def _bind_period_plan(measure):
        """The measure's period plan, with the report's physical expressions."""
        plan = period_plans.get(measure.name)
        if plan is None:
            raise MeasureUndefinedAtGrainError(
                _missing_variant_axis_message(
                    measure, bound_query, variant_axes[measure.name],
                ),
                [measure.name],
                cause=MeasureUndefinedAtGrainError.NO_PERIOD,
            )
        grain = set(bound_query.logical_query.grain)
        plan.slice_expressions = []
        plan.report_expressions = {}
        fields = [d for d in bound_query.resolved_dimensions if d.name in grain]
        fields += [
            types.SimpleNamespace(name=name) for name in plan.report_levels
            if all(name != d.name for d in fields)
        ]
        for dimension in fields:
            physical = _get_phys_expr(dimension.name, pg_canonical=True)
            if physical is None:
                raise SemanticBindingError(
                    f"Cannot resolve physical column for grain dimension "
                    f"{dimension.name!r} required by time variant {measure.name!r}."
                )
            if dimension.name in plan.report_levels:
                plan.report_expressions[dimension.name] = physical
            else:
                plan.slice_expressions.append(physical)
        return plan

    _completed_occurrences_rendered: set[str] = set()
    completed_expression_by_name: dict[str | tuple[str, str], str] = {}
    _tested_statistics_by_name = _tested_statistics(bound_query)

    def _emit_completed_occurrences(measure, completed_sql, *, per_row_ast=None, completed_by_agg=None, written=None):
        """Render the ordered output inventory around one governed value."""
        completed_expression_by_name[measure.name.casefold()] = completed_sql
        for function, value in (completed_by_agg or {}).items():
            completed_expression_by_name[(measure.name.casefold(), function.casefold())] = value
        if per_row_ast is not None:
            for expression in _se_list:
                for name, function in getattr(expression, "inner_aggregates", None) or []:
                    if name and _canonical_measure_name(name) == measure.name:
                        completed_expression_by_name[(name.casefold(), function.casefold())] = _wrap_agg(
                            _calc_agg_or_fail(function, measure.name), per_row_ast.sql(dialect="postgres"),
                        )
            for function in _tested_statistics_by_name.get(measure.name.casefold(), ()):
                completed_expression_by_name[(measure.name.casefold(), function)] = _wrap_agg(
                    _calc_agg_or_fail(function, measure.name), per_row_ast.sql(dialect="postgres"),
                )
        written = written or {}
        occurrences = [
            (idx, item) for idx, item in enumerate(_se_list)
            if item.classification == "analytical"
            and _canonical_measure_name(item.inner_column or "") == measure.name
        ] + list(_bare_projection_occurrences.get(measure.name.casefold(), []))
        if not occurrences and measure.name not in _composable_component_names:
            occurrences = [(_measure_projection_position(measure.name), None)]
        for position, item in sorted(occurrences, key=lambda pair: pair[0]):
            alias = getattr(item, "alias", None) or (
                _unaliased_aggregate_names.get(position)
                or item.agg_function.lower()
                if item is not None and item.agg_function else measure.name
            )
            expression_sql = (completed_by_agg or {}).get(
                (getattr(item, "agg_function", None) or "").casefold(), completed_sql,
            )
            if alias in written:
                expression_sql = written[alias]
            elif item is not None and item.agg_function:
                if per_row_ast is not None:
                    requested_agg = _calc_agg_or_fail(item.agg_function, measure.name)
                    expression_sql = _wrap_agg(requested_agg, per_row_ast.sql(dialect="postgres"))
                try:
                    expression_sql = substitute_completed_aggregate(
                        item.raw_text, measure.name, expression_sql,
                        input_dialect="postgres",
                    )
                except (ValueError, sqlglot.errors.ParseError) as exc:
                    raise SemanticBindingError(
                        f"Cannot preserve completed projection for {measure.name!r}: {exc}"
                    ) from exc
            if per_row_ast is not None and not getattr(item, "agg_function", None):
                _record_consumed_default(bound_query, measure)
            select_pieces.append((position, _as(expression_sql, _qid(alias))))
            field_expr_by_name[alias] = _qid(alias)
            field_expr_by_name.setdefault(measure.name, _qid(alias))
        _completed_occurrences_rendered.add(measure.name)

    def _bind_measure_output(measure, out_alias: str) -> None:
        # A query-local measure (a statistic of a dimension) carries the
        # dimension's name, and a measure grouped by its raw value shares its
        # name with that grouping value; the name stays bound to the grouping
        # expression, so a sort or condition on it never reads the statistic's
        # output.
        if (not getattr(measure, "is_query_only", False)
                and str(getattr(measure, "id", None)) not in _grouping_value_ids):
            field_expr_by_name[measure.name] = _qid(out_alias)
        if out_alias != measure.name:
            field_expr_by_name[out_alias] = _qid(out_alias)

    for meas in _measure_representatives.values():
        # Each bound identity renders once, through its representative; its
        # inventory emits every requested SELECT occurrence in order.
        if meas.name in _mixed_measure_names:
            if meas.name in _mixed_measure_seen:
                continue
            _mixed_measure_seen.add(meas.name)
        if meas.name in passthrough_measure_names and not (
            is_time_variant(meas)
            or is_calculated(meas)
            # Bug-11977: a semi-additive measure a grouped condition or sort
            # names without showing it needs its per-date totals planned here.
            or (meas.name in bound_query.unshown_measure_names
                and is_semi_additive(meas))
        ):
            continue
        if is_calculated(meas):
            mode = calculation_mode(meas)
            if mode == "per_row_then_aggregate":
                outer_agg = _calculated_outer_agg(meas)
                expanded_ast = _expand_calculated_ast(
                    meas, context="row", row_outer_agg=outer_agg,
                )
                try:
                    expanded_sql = _wrap_agg(
                        outer_agg, expanded_ast.sql(dialect="postgres"),
                    )
                except Exception as exc:
                    raise SemanticBindingError(
                        f"Failed to render calculated measure {meas.name!r}: {exc}"
                    ) from exc
            else:
                expanded_ast = _expand_calculated_ast(
                    meas, context="value",
                )
                try:
                    expanded_sql = expanded_ast.sql(dialect="postgres")
                except Exception as exc:
                    raise SemanticBindingError(
                        f"Failed to render calculated measure {meas.name!r}: {exc}"
                    ) from exc
            _emit_completed_occurrences(
                meas, expanded_sql,
                per_row_ast=expanded_ast if mode == "per_row_then_aggregate" else None,
                completed_by_agg=(
                    None if mode == "per_row_then_aggregate"
                    else single_value_statistics(expanded_sql)
                ),
            )
            continue

        if meas.name == "__row_count":
            # The dependency is shared; each SELECT count remains an occurrence.
            count_occurrences = [
                (index, item) for index, item in enumerate(_se_list)
                if item.classification == "literal" and item.agg_function == "count"
            ]
            for index, item in count_occurrences:
                count_ast = sqlglot.parse_one(
                    item.raw_text,
                    read="postgres",
                )
                if isinstance(count_ast, exp.Alias):
                    count_ast = count_ast.this
                alias = item.alias or "count"
                select_pieces.append(
                    (index, _as(count_ast.sql(dialect='postgres'), _qid(alias)))
                )
                field_expr_by_name[alias] = _qid(alias)
            if not count_occurrences:
                select_pieces.append((_TAIL, render(exp.Alias(
                    this=exp.Count(this=exp.Star()), alias=fragment(_qid('count')),
                ))))
            first_count_alias = count_occurrences[0][1].alias if count_occurrences else None
            field_expr_by_name["__row_count"] = _qid(first_count_alias or "count")
            continue

        _effective_meas = _variant_base_map.get(meas.name, meas)
        if (is_time_variant(meas)
                and is_calculated(_effective_meas)):
            phys_name = None
        else:
            mc = columns_by_id.get(getattr(_effective_meas, "source_column_id", None))
            if mc is not None:
                alias = alias_by_table_id.get(mc.model_table_id)
                if not alias:
                    # Phase 2 fail-loud (measure twin of the Finding 2
                    # dimension fallback): the measure's physical column maps to
                    # a table that is not in the FROM/JOIN graph.  Silently
                    # dropping the measure would return wrong results, so raise.
                    raise SemanticBindingError(
                        f"Cannot resolve measure {meas.name!r}: its physical "
                        f"column {mc.column_name!r} belongs to a table that is "
                        f"not in the query's FROM/JOIN graph."
                    )
                phys_name = _qcol(alias, mc.column_name)
            else:
                uda_id = getattr(_effective_meas, "user_defined_attribute_id", None)
                expr_body = uda_expr_by_id.get(uda_id)
                if not expr_body:
                    # Phase 2 fail-loud: measure has no resolvable physical
                    # mapping (orphaned source_column_id or missing/unjoined
                    # UDA).  Refuse to silently drop it.
                    raise SemanticBindingError(
                        f"Cannot resolve measure {meas.name!r} to a physical "
                        f"column: no source column or user-defined attribute "
                        f"mapping was found."
                    )
                phys_name = _paren_sql(expr_body)
        if meas.name in _mixed_measure_names:
            _mixed_physical_expression_by_name[meas.name] = phys_name
        # Bug-880: When this measure appears in multiple analytical
        # select_expressions (e.g. SELECT MIN(x), MAX(x)), emit one SELECT
        # piece per expression instead of collapsing to a single column.
        if (_has_multi_agg_measures and _measure_expr_count.get(meas.name, 0) > 1
                and not is_time_variant(meas)
):
            _exprs_for_meas = [
                t for t in _multi_agg_expressions if t[0] == meas.name
            ]
            for _m_name, _m_agg, _m_alias, _m_pos in _exprs_for_meas:
                _m_agg_upper = (_m_agg or default_aggregation(meas)).upper()
                if _m_agg_upper in _SA_NON_SQL_AGGS:
                    _m_agg_upper = "SUM"
                # Disambiguate: explicit alias first, then measure name if
                # not yet used, then fall back to agg function name.
                if _m_alias:
                    _chosen = _m_alias
                elif _m_pos in _unaliased_aggregate_names:
                    _chosen = _unaliased_aggregate_names[_m_pos]
                elif _m_name not in _emitted_aliases:
                    _chosen = _m_name
                else:
                    _chosen = _m_agg.lower() if _m_agg else _m_name
                _emitted_aliases.add(_chosen)
                # Bug-1066: preserve a scalar wrapper (CAST/ROUND/ABS …) on the
                # specific expression at this index — the same measure can
                # appear twice with different wrappers (CAST(SUM(x)),
                # CAST(AVG(x))), so resolve per select-expression index.
                _m_wrapped = _idx_scalar_wrapped_raw.get(_m_pos)
                _m_piece = None
                if _m_wrapped is not None:
                    try:
                        _mw_ast = sqlglot.parse_one(_m_wrapped, read="postgres")
                        _mp_node = sqlglot.parse_one(phys_name, read="postgres")

                        def _sub_m_col(node, _pn=_mp_node):
                            if isinstance(node, exp.Column):
                                return _pn.copy()
                            return node

                        _m_piece = _mw_ast.transform(_sub_m_col).sql(dialect="postgres")
                    except Exception:
                        _m_piece = None
                if _m_piece is None:
                    _m_piece = _wrap_agg(_m_agg_upper, phys_name)
                select_pieces.append((_m_pos, _as(_m_piece, _qid(_chosen))))
                field_expr_by_name[_chosen] = _qid(_chosen)
            continue

        agg = (_measure_requested_agg.get(meas.name) or default_aggregation(meas)).upper()
        sa_behavior = getattr(meas, "semi_additive_behavior", None)
        if agg in _SA_NON_SQL_AGGS:
            if not sa_behavior:
                raise SemanticBindingError(
                    f"Measure {meas.name!r} has balance aggregation {agg!r} without "
                    "a semi-additive behaviour. Set the measure's balance behaviour "
                    "and deploy the model."
                )
            # The authored balance behaviour drives the period step. Its
            # input rows are summed per date before the period step is applied.
            agg = "SUM"
        out_alias = _measure_user_alias.get(meas.name, meas.name)
        pos = _measure_projection_position(meas.name)

        # Phase 2 Step 4 — Time-variant dispatch. Variant measures carry
        # `variant_kind` as a first-class column. Pure-window variants
        # (lag/trailing_n/moving_avg_n) wrap the aggregate with a window
        # ordered by the time-grain dimension and require no FROM-clause
        # change. Period-aware variants additionally consume the calendar
        # JOIN injected above (Bug-090 Part B) via calendar_columns.
        variant_kind = getattr(meas, "variant_kind", None)
        if variant_kind is not None:
            _sa_behavior_variant = (
                getattr(_effective_meas, "semi_additive_behavior", None)
                or getattr(meas, "semi_additive_behavior", None)
            )
            _variant_family = TIME_VARIANT_FAMILY.get(variant_kind)
            def validate_statistic(native_agg):
                native_agg = _calc_agg_or_fail(native_agg.upper(), meas.name)
                # One owner decides which comparisons an aggregation allows
                # (``shared.schemas.measure_formats``): the same rule the model
                # service applies when the variant is saved.
                refusal = variant_aggregation_error(
                    meas.name, variant_kind, native_agg, _sa_behavior_variant,
                )
                if refusal:
                    raise SemanticBindingError(refusal)
                return native_agg

            if is_calculated(_effective_meas):
                agg = _calculated_outer_agg(_effective_meas)
            agg = validate_statistic(agg)
            _plan = _bind_period_plan(meas)
            _axis = variant_axes[meas.name]
            # The date is the base measure's default date dimension. It is
            # read at row level only by the balance rule and by the running
            # distinct count; periods come from the hierarchy's members.
            pg_time_phys_raw = _variant_date_expression(
                _axis, meas,
                columns_by_id=columns_by_id,
                alias_by_table_id=alias_by_table_id,
                uda_expr_by_id=uda_expr_by_id,
            )
            def complete_statistic(native_agg, pg_phys):
                native_agg = validate_statistic(native_agg)
                native_base = (
                    _semi_additive_agg(_sa_behavior_variant, pg_phys, pg_time_phys_raw)
                    if _sa_behavior_variant else _wrap_agg(native_agg, pg_phys)
                )
                if native_agg == "COUNT_DISTINCT" and _variant_family == "period_to_date":
                    # A value counts once per parent member: the existing
                    # governed row-layer owner marks its first occurrence
                    # inside the reference member, before grouping. That
                    # member is identified by the levels of the path read
                    # with the row when they are all readable here, else by
                    # the period map's reference position for the row's
                    # period (the map the other to-date kinds use).
                    if _plan.reference is None:
                        raise SemanticBindingError(
                            f"Measure {meas.name!r} has no level to restart at."
                        )
                    levels = _plan.path[: _plan.reference + 1]
                    restart = [
                        _get_phys_expr(level_dimension.name, pg_canonical=True)
                        for level_dimension in levels
                    ]
                    if any(part is None for part in restart):
                        if not _plan.report_levels:
                            unreadable = next(
                                d.name for d, part in zip(levels, restart) if part is None
                            )
                            raise SemanticBindingError(
                                f"Measure {meas.name!r} is a running distinct count. "
                                f"The level {unreadable!r} of the hierarchy "
                                f"{_plan.hierarchy_name!r} it restarts at cannot be "
                                f"read with the measure's rows in this query."
                            )
                        restart = [period_reference_placeholder(_plan.token)]
                    membership = exp.Anonymous(this="TESSALLITE_SEMI_ADDITIVE", expressions=[
                        exp.Literal.string("count_distinct_period"),
                        sqlglot.parse_one(pg_phys, read="postgres"),
                        sqlglot.parse_one(pg_time_phys_raw, read="postgres"),
                        *[sqlglot.parse_one(part, read="postgres") for part in (
                            list(_plan.slice_expressions) + restart
                        )],
                    ])
                    native_base = membership.sql(dialect="postgres")
                return period_placeholder(_plan.token, native_base)

            def count_asked(function, value):
                # COUNT written around the comparison counts the rows of its
                # periods, and PostgreSQL's COUNT of no rows is 0. A counting
                # measure's own aggregation names the comparison itself, which
                # is empty without a counterpart period. A growth figure
                # compares two counts, so without one it stays empty.
                if (function.upper() in ("COUNT", "COUNT_DISTINCT")
                        and function.upper() != default_aggregation(_effective_meas).upper()
                        and variant_kind not in VALUE_KINDS):
                    return render(exp.Coalesce(this=fragment(value), expressions=[number(0)]))
                return value

            requested_aggs = {
                (item.agg_function or agg).upper()
                for item in _se_list
                if item.classification == "analytical"
                and _canonical_measure_name(item.inner_column or "") == meas.name
            }
            requested_aggs.update(
                function.upper() for item in _se_list
                for name, function in getattr(item, "inner_aggregates", None) or []
                if name and _canonical_measure_name(name) == meas.name
            )
            # A statistic asked in a grouped-value condition or a sort key
            # (HAVING AVG(m), ORDER BY MAX(m)) is completed like a shown one.
            requested_aggs.update(
                function.upper()
                for function in _tested_statistics_by_name.get(meas.name.casefold(), ())
            )
            requested_aggs.add(agg)
            if is_calculated(_effective_meas):
                if calculation_mode(_effective_meas) == "per_row_then_aggregate":
                    def render_requested(function):
                        function = validate_statistic(function)
                        row = _expand_calculated_ast(
                            _effective_meas, context="row", row_outer_agg=function,
                            stack=(meas.name,),
                        )
                        return count_asked(function, complete_statistic(function, row.sql(dialect="postgres")))
                else:
                    def render_requested(function):
                        expression = _expand_calculated_ast(
                            _effective_meas, context="value", stack=(meas.name,),
                            complete_period=complete_statistic,
                        )
                        # One value for the group, as the base measure has (Bug-19741).
                        value = period_placeholder(_plan.token, expression.sql(dialect="postgres"))
                        statistic = single_value_statistics(value).get(function.casefold())
                        if statistic is None and function.upper() not in {
                                default_aggregation(meas).upper(), "SUM", "AVG", "MIN", "MAX"}:
                            raise SemanticBindingError(
                                f"{function.upper()} is not supported over {meas.name!r}, a time "
                                "comparison of a calculated measure."
                            )
                        return statistic or value
            else:
                _eff_mc = mc
                if _eff_mc:
                    _eff_alias = alias_by_table_id.get(_eff_mc.model_table_id)
                    if not _eff_alias:
                        # Bug-6125: the base measure's table has no resolved alias in
                        # the join plan. Emitting ``_pg_qcol("", col)`` produced the
                        # malformed ``""."col"`` that the source DB rejects with a
                        # confusing syntax error. Fail loud with a diagnostic instead
                        # of a silently broken window base expression.
                        raise SemanticBindingError(
                            f"Time variant {meas.name!r}: cannot resolve a table "
                            f"alias for base measure column "
                            f"{_eff_mc.column_name!r} (table "
                            f"{_eff_mc.model_table_id!r} is not in the join plan)."
                        )
                    pg_phys = _pg_qcol(_eff_alias, _eff_mc.column_name)
                else:
                    pg_phys = phys_name

                def render_requested(function):
                    return count_asked(function, complete_statistic(function, pg_phys))

            completed_stats = {function.casefold(): render_requested(function)
                               for function in requested_aggs}
            per_row = is_calculated(_effective_meas) and (
                calculation_mode(_effective_meas) == "per_row_then_aggregate"
            )

            def row_value():
                if not per_row:
                    return pg_phys
                return _expand_calculated_ast(
                    _effective_meas, context="row", row_outer_agg=agg, stack=(meas.name,),
                ).sql(dialect="postgres")

            def refuse_unbuildable(function):
                refusal = variant_aggregation_error(
                    meas.name, variant_kind, function, _sa_behavior_variant,
                )
                if refusal:
                    raise SemanticBindingError(refusal)

            written = {
                alias: written_statistic(
                    aggregate, name=meas.name, kind=variant_kind,
                    reads_rows=not _sa_behavior_variant and (per_row or not is_calculated(_effective_meas)),
                    row_value=row_value,
                    group_value=lambda function: render_requested(function or agg),
                    statistic=lambda function, sql: count_asked(function, complete_statistic(function, sql)),
                    over_rows=lambda sql: period_placeholder(_plan.token, sql),
                    allowed=refuse_unbuildable,
                    field=lambda name: _get_phys_expr(name, pg_canonical=True),
                )
                for alias, aggregate in bound_query.written_aggregates.items()
                if any(_canonical_measure_name(column.name) == meas.name
                       for column in aggregate.find_all(exp.Column))
            }
            _emit_completed_occurrences(
                meas, completed_stats[agg.casefold()],
                completed_by_agg=completed_stats, written=written,
            )
            continue

        # Semi-additive: override aggregation when the measure carries a
        # semi_additive_behavior.  Skip when the caller explicitly requested
        # a different aggregate (e.g. the XMLA gateway sends SUM as a proxy
        # for LAST_NON_EMPTY and handles the real semantics itself).
        #
        # Bug-7192: semi-additive semantics must apply at ALL grains, not
        # only when a time dimension is projected in the GROUP BY.  A grand
        # total (no GROUP BY) or a non-time GROUP BY (e.g. GROUP BY region)
        # must return the LAST/FIRST non-empty balance across the time
        # domain, not SUM the period balances (which would be a meaningless
        # total of point-in-time snapshots).
        user_requested = meas.name in _measure_requested_agg
        # F-015-06: `by_account` requires per-account dispatch (each account's
        # additivity rule resolved through the configured account column,
        # then rolled up). That needs a per-account sub-aggregation the flat
        # GROUP BY path here cannot express, and the prior behaviour silently
        # emitted plain last-non-empty with the account column unused — wrong
        # for flow accounts. Until the per-account engine exists, fail loud
        # rather than return a silently wrong number. Tracked in
        # docs/execution/execution_future_features.md (per-account semi-additivity).
        if (
            sa_behavior
            and str(sa_behavior).lower() == "by_account"
            and not user_requested
        ):
            raise SemanticBindingError(
                f"Measure {meas.name!r} uses the 'by_account' semi-additive "
                f"behaviour, which is not yet supported at query time "
                f"(per-account aggregation dispatch is unimplemented). "
                f"Choose another semi-additive behaviour (last_non_empty, "
                f"first_non_empty, min, max, avg_of_children) until by_account "
                f"is available."
            )
        if sa_behavior and not user_requested:
            # Bug-10929: the measure's own default date dimension orders and
            # totals every semi-additive behaviour. No model-wide time
            # dimension is picked, a date on the report only groups, and a
            # measure without a usable default date is refused: a plain
            # aggregate over the rows would be a different number.
            _sa_reference = measure_default_date(meas)
            if _sa_reference is None:
                raise missing_default_date_error(meas)
            if not default_date_on_persona_surface(bound_query, meas):
                raise unavailable_default_date_error(meas)
            sa_order_col = None
            if _sa_reference[0] == "column":
                _sa_mc = columns_by_id.get(_sa_reference[1])
                _sa_alias = (
                    alias_by_table_id.get(_sa_mc.model_table_id) if _sa_mc else None
                )
                if _sa_alias:
                    sa_order_col = _qcol(_sa_alias, _sa_mc.column_name)
            else:
                _sa_uda_expr = uda_expr_by_id.get(_sa_reference[1])
                if _sa_uda_expr is not None:
                    sa_order_col = _paren_sql(_sa_uda_expr)
            if sa_order_col is None:
                raise unjoinable_default_date_error(meas)
            sa_sql = _semi_additive_agg(sa_behavior, phys_name, sa_order_col)
            if meas.name in bound_query.unshown_measure_names:
                # Private completed value for HAVING and the sort; not an output.
                completed_expression_by_name[meas.name.casefold()] = sa_sql
                semi_additive_value_by_name[meas.name] = sa_sql
                continue
            if meas.name in _occurrence_preservation_names:
                _bare_occurrence_expression_by_name[meas.name] = sa_sql
            select_pieces.append((pos, _as(sa_sql, _qid(out_alias))))
            _bind_measure_output(meas, out_alias)
            semi_additive_value_by_name[meas.name] = sa_sql
            if out_alias != meas.name:
                semi_additive_value_by_name[out_alias] = sa_sql
            continue

        # Bug-1066: preserve a scalar wrapper around the aggregate
        # (ROUND(AVG(x), 2), CAST(AVG(x) AS NUMERIC), ABS(SUM(x)), …). Render
        # the FULL original expression with every column reference inside it
        # rewritten to this measure's physical column, instead of dropping the
        # wrapper and emitting the bare aggregate.
        _wrapped_raw = _measure_scalar_wrapped_raw.get(meas.name)
        if _wrapped_raw is not None:
            try:
                _w_ast = sqlglot.parse_one(_wrapped_raw, read="postgres")
                _phys_node = sqlglot.parse_one(phys_name, read="postgres")

                def _sub_meas_col(node):
                    if isinstance(node, exp.Column):
                        return _phys_node.copy()
                    return node

                _w_sql = _w_ast.transform(_sub_meas_col).sql(dialect="postgres")
                select_pieces.append((pos, _as(_w_sql, _qid(out_alias))))
                _bind_measure_output(meas, out_alias)
                continue
            except Exception:
                # Fall through to the bare-aggregate emit on any parse failure
                # (still better than crashing; the wrapper loss is logged via
                # the issue registry as the known boundary).
                pass

        _base_agg_sql = _wrap_agg(agg, phys_name)
        if meas.name in _occurrence_preservation_names:
            _bare_occurrence_expression_by_name[meas.name] = _base_agg_sql
        select_pieces.append((pos, _as(_base_agg_sql, _qid(out_alias))))
        _bind_measure_output(meas, out_alias)

    # A bare grouped projection and an explicit aggregate of the same measure
    # are separate occurrences.  The measure loop above emits the model's
    # default/period aggregation at the bare item's position; render the
    # explicitly requested aggregate at its own position and alias.
    for _name in _occurrence_preservation_names:
        if _name in _completed_occurrences_rendered:
            continue
        _base_expression = _bare_occurrence_expression_by_name.get(_name)
        if _base_expression is None:
            raise SemanticBindingError(
                f"Cannot preserve repeated bare projections for measure {_name!r}."
            )
        _bare_items = _bare_projection_occurrences[_name.lower()]
        for _idx, _item in _bare_items[1:]:
            _alias = _bare_label(_item, _name)
            select_pieces.append(
                (_idx, _as(_base_expression, _qid(_alias)))
            )
            field_expr_by_name[_alias] = _qid(_alias)
            if _name in semi_additive_value_by_name:
                semi_additive_value_by_name[_alias] = _base_expression

        if _name not in _mixed_measure_names:
            continue
        _physical_expression = _mixed_physical_expression_by_name.get(_name)
        if _physical_expression is None:
            raise SemanticBindingError(
                f"Cannot preserve separate projections for measure {_name!r}."
            )
        for _idx, _item in enumerate(_se_list):
            if (
                _canonical_measure_name(_item.inner_column or "") != _name
                or not _item.agg_function
                or _item.classification != "analytical"
            ):
                continue
            _alias = getattr(_item, "alias", None) or _unaliased_aggregate_names.get(_idx)
            if not _alias:
                _bare_alias = _bare_label(_bare_items[0][1], _name)
                _alias = (
                    _item.agg_function.lower()
                    if _bare_alias.lower() == _name.lower()
                    else _name
                )
            try:
                _aggregate_ast = sqlglot.parse_one(
                    _item.raw_text,
                    read="postgres",
                )
                if isinstance(_aggregate_ast, exp.Alias):
                    _aggregate_ast = _aggregate_ast.this

                def _qualify_mixed_column(node):
                    if not isinstance(node, exp.Column):
                        return node
                    _replacement = (
                        _physical_expression
                        if _canonical_measure_name(node.name or "") == _name
                        else _get_phys_expr(node.name)
                    )
                    return (
                        sqlglot.parse_one(_replacement, read="postgres")
                        if _replacement
                        else node
                    )

                _aggregate_sql = _aggregate_ast.transform(
                    _qualify_mixed_column
                ).sql(dialect="postgres")
            except Exception as exc:
                raise SemanticBindingError(
                    f"Cannot render aggregate projection for measure {_name!r}."
                ) from exc
            select_pieces.append(
                (_idx, _as(_aggregate_sql, _qid(_alias)))
            )
            field_expr_by_name[_alias] = _qid(_alias)

    return (
        select_pieces, field_expr_by_name, _variant_extra_group_by,
        semi_additive_value_by_name, completed_expression_by_name,
    )


def _tested_statistics(bound_query: BoundQuery) -> dict[str, set[str]]:
    """The statistics a statement asks of a measure outside its SELECT list.

    ``HAVING AVG(m) > 5`` and ``ORDER BY MAX(m)`` ask for a statistic of the
    measure, exactly as ``SELECT AVG(m)`` does. A completed measure (a time
    comparison) prepares one value per asked statistic, so the ones asked in a
    grouped-value condition or a sort key are collected here, in the names
    ``_completed_aggregate_value`` looks them up by. Keys are casefolded
    measure names.
    """
    logical = bound_query.logical_query
    nodes: list[exp.Expression] = []
    having_raw = getattr(logical, "having_raw", None)
    if having_raw:
        try:
            nodes.append(sqlglot.parse_one(
                " ".join([render(exp.Select(expressions=[number(1)])), having_raw]), read="postgres",
            ))
        except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
            pass
    if getattr(logical, "has_unresolvable_order", False):
        order = _extract_raw_order_node(logical)
        if order is not None:
            nodes.append(order)
    asked: dict[str, set[str]] = {}
    for node in nodes:
        for aggregate in node.find_all(exp.AggFunc):
            columns = list(aggregate.find_all(exp.Column))
            if len(columns) != 1:
                continue
            function = aggregate.sql_name().casefold()
            if isinstance(aggregate, exp.Count) and isinstance(aggregate.this, exp.Distinct):
                function = "count_distinct"
            asked.setdefault(columns[0].name.casefold(), set()).add(function)
    return asked
