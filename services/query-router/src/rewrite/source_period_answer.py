"""Source-path period answers: lifting the asked period out of a time-intelligence figure and assembling the period answer (Bug-5171: split out of ``source_sql``)."""
from __future__ import annotations

from typing import Sequence
import sqlglot
from sqlglot import exp
from shared.connector_qualify import identifier_node, safe_ident
from shared.schemas.measure_formats import (
    PERIOD_FIGURE_VARIANT_KINDS,
)
from shared.semantic.field_compatibility import is_time_level
from shared.semantic.sql_nodes import fragment, number, paren, render
from src.ir.logical_query import (
    BoundQuery,
    SemanticBindingError,
    raw_query_statement,
)
from src.rewrite.period_operations import (
    CORRESPONDENCE_PREFIX,
    MIXED_MEMBERS_PREFIX,
    SELECTION_PREFIX,
    PeriodSelection,
    layer_period_operations,
)
from src.rewrite.variant_date import (
    dimension_hierarchy_ids,
    query_variant_axes,
)
from src.rewrite.conditions import (
    _render_where,
)
from src.rewrite.dialects import (
    _dialect_to_connector,
)
from shared.connector_qualify import normalize_type_token as _cq_normalize_type_token
from src.rewrite.source_measure_select import (
    _VARIANT_DATE_ANCHOR_TYPES,
)
from src.rewrite.source_select_pieces import (
    _standalone_column_occurrences,
)


def _lift_period_figure_filters(bound_query: BoundQuery, dimensions_by_name: dict, *, predicate_stages: dict | None = None):
    """Show the asked period outside the persona model query.

    SQL generation rule 4: the figure is calculated on the persona-scoped
    query, then the asked period is an outer filter. A persona default
    filter is marked ``mandatory`` and stays on the inner scan, including
    a year or month restriction. Row security is not in this list; it is
    injected into each table scan of the inner query. Only a time filter
    that came from the question, on a selected time level, moves outside.
    A question period that cannot move outside (a time level that is not
    selected, or a time column inside a WHERE kept as written) is refused:
    on the inner scan it would hide the earlier rows the figure needs.
    """
    figures = [
        measure for measure in bound_query.resolved_measures
        if getattr(measure, "variant_kind", None) in PERIOD_FIGURE_VARIANT_KINDS
    ]
    filters = list(bound_query.resolved_filters or [])
    if not figures:
        return filters, []
    selected_names = (
        set(getattr(bound_query.logical_query, "grain", None) or [])
        | set(getattr(bound_query.logical_query, "requested_dimensions", None) or [])
    )
    time_dims = [
        dim for name, dim in dimensions_by_name.items()
        if name in selected_names and (is_time_level(dim) or bool(getattr(dim, "time_grain", None)))
    ]
    # Bug-10950 / Bug-10951: each figure's date is its base measure's default
    # date dimension, and its periods are the time fields built on that date
    # (``rewrite.variant_date``). The report's time fields do not choose it.
    _axes_by_name = query_variant_axes(bound_query)
    axes = [_axes_by_name[measure.name] for measure in figures]
    for axis in axes:
        axis.require()
    hierarchy_rows = axes[0].hierarchy_rows if axes else ()

    def _on_figure_axis(dim):
        return all(axis.holds(dim) for axis in axes)

    def _is_time(name):
        dim = dimensions_by_name.get(name)
        if not dim:
            return False
        is_period_field = bool(is_time_level(dim) or getattr(dim, "time_grain", None))
        is_date_itself = any(axis.backs(dim) for axis in axes)
        return (is_period_field or is_date_itself) and _on_figure_axis(dim)

    refusal = (
        "A year-to-date or prior-period figure needs the asked period applied "
        "after the figure is calculated. Group the answer by the period you "
        "filter on, and filter it with simple conditions on those columns."
    )
    try:
        raw_ast = raw_query_statement(bound_query.logical_query)
    except (sqlglot.errors.ParseError, TypeError):
        raw_ast = None
    time_names = {name.lower() for name in dimensions_by_name if _is_time(name)}

    def _clause_columns(kind):
        columns = {
            column.name.lower()
            for clause in (raw_ast.find_all(kind) if raw_ast is not None else [])
            for column in clause.find_all(exp.Column)
        }
        if kind is exp.Having and getattr(bound_query.logical_query, "having_raw", None):
            try:
                having_ast = sqlglot.parse_one(
                    "SELECT 1 " + bound_query.logical_query.having_raw, read="postgres",
                )
                columns.update(column.name.casefold() for column in having_ast.find_all(exp.Column))
            except sqlglot.errors.ParseError as exc:
                raise SemanticBindingError("Cannot resolve a period figure predicate safely") from exc
        return columns

    # Bug-10761: a second time hierarchy can be a cohort, not the figure's
    # period. Neither a time flag nor a shared physical type proves that it
    # belongs to the figure's calendar. The renderer keeps every time field
    # that is not one of the figure's own periods in its window partition, so
    # refuse an undeclared second axis before it can move a cohort filter
    # outside the calculation or blend cohort values. A time field is proven
    # to be the figure's period by its date: it is the figure's date itself,
    # or a level of a hierarchy built on it.
    for dim in time_dims:
        if not _on_figure_axis(dim):
            # A hierarchy declared on another date or calendar groups and
            # filters the governed input; it is a cohort for every figure.
            cohort_hierarchies = dimension_hierarchy_ids(
                dim, hierarchy_rows, time_only=True,
            )
            if predicate_stages is not None and cohort_hierarchies and all(
                not (axis.hierarchy_ids & cohort_hierarchies)
                and axis.dimensions(time_dims)
                for axis in axes
            ):
                continue
            declared_cohort = bool(cohort_hierarchies) and any(
                not (axis.hierarchy_ids & cohort_hierarchies) for axis in axes
            )
            # A date column other than the figures' date (ship date, due
            # date) is an ordinary grouping: the figure is calculated per
            # value of it. Without a user predicate there is no presentation
            # population to move.
            if (not declared_cohort
                    and len(time_dims) == 1 and all(item.mandatory for item in filters)
                    and not _clause_columns(exp.Where)
                    and not _clause_columns(exp.Having)
                    and not getattr(bound_query, "resolved_measure_filters", None)):
                continue
            if declared_cohort:
                # Bug-10848: with no period of the figure's own calendar in
                # the grouping there is no period to calculate it for.
                raise SemanticBindingError(
                    f"The time field {dim.name!r} is built on a different "
                    "date or calendar than this period figure, so it is an independent "
                    "time cohort and cannot be the period the figure is "
                    "calculated for. Add a period of the figure's own date "
                    f"(for example its year or month) to the grouping; "
                    f"{dim.name!r} can then stay as an ordinary grouping."
                )
            raise SemanticBindingError(
                "This period figure combines time fields whose relationship "
                "to its date and calendar is not declared. Use one declared "
                "period axis; an independent time cohort cannot be safely "
                "included in this figure."
            )

    # Bug-10784: a predicate on the completed period figure cannot consume its
    # base input before the window. Bound measure/SELECT identities distinguish
    # these predicates from valid restrictions on an ordinary base statistic.
    figure_names = {measure.name.casefold() for measure in figures}
    figure_names.update(
        item.alias.casefold()
        for item in getattr(bound_query.logical_query, "select_expressions", None) or []
        if item.alias and (item.inner_column or "").casefold() in figure_names
    )
    if predicate_stages is not None:
        predicate_stages["figure_names"] = figure_names
        having = raw_ast.args.get("having") if isinstance(raw_ast, exp.Select) else None
        completed_names = figure_names | (time_names & {name.casefold() for name in selected_names})
        if having is not None and _clause_columns(exp.Having) & completed_names:
            # Independent base-statistic conjuncts still govern the input
            # population. Move a Boolean alternative as one intact expression.
            terms = list(having.this.flatten()) if isinstance(having.this, exp.And) else [having.this]
            outer_terms = [term.copy() for term in terms if {
                column.name.casefold() for column in term.find_all(exp.Column)
            } & completed_names]
            inner_terms = [term.copy() for term in terms if not {
                column.name.casefold() for column in term.find_all(exp.Column)
            } & completed_names]
            predicate_stages["outer_having"] = exp.and_(*outer_terms)
            predicate_stages["having_raw"] = (
                exp.Having(this=exp.and_(*inner_terms)).sql(dialect="postgres") if inner_terms else None
            )
        predicate_stages["measure_filters"] = [
            item for item in getattr(bound_query, "resolved_measure_filters", None) or []
            if item.measure_name.casefold() in figure_names
        ]
    if (
        _clause_columns(exp.Where) & figure_names
        or (predicate_stages is None and _clause_columns(exp.Having) & figure_names)
        or any(item.dimension_name.casefold() in figure_names for item in filters)
        or (predicate_stages is None and any(
            item.measure_name.casefold() in figure_names
            for item in getattr(bound_query, "resolved_measure_filters", None) or []
        ))
    ):
        raise SemanticBindingError(
            "Filtering a completed period figure is not supported by this "
            "query shape; its predicate must run after the period calculation."
        )

    # HAVING runs before the figure's window, so a period there would hide
    # the earlier rows the figure needs.
    if _clause_columns(exp.Having) & time_names and not (predicate_stages or {}).get("outer_having"):
        raise SemanticBindingError(refusal)
    if getattr(bound_query.logical_query, "has_unresolvable_where", False):
        if raw_ast is None or _clause_columns(exp.Where) & time_names:
            if predicate_stages is None or not isinstance(raw_ast, exp.Select):
                raise SemanticBindingError(refusal)
            where = raw_ast.args.get("where")

            def conjuncts(node):
                while isinstance(node, exp.Paren):
                    node = node.this
                if isinstance(node, exp.And):
                    return conjuncts(node.this) + conjuncts(node.expression)
                return [node]

            from src.parsing.sql_parser import _conjunct_to_filter

            inner_terms, outer_terms = [], []
            for term in conjuncts(where.this):
                names = {column.name.casefold() for column in term.find_all(exp.Column)}
                if names & time_names:
                    extracted = _conjunct_to_filter(term)
                    if extracted is not None and any(
                        not item.mandatory
                        and item.dimension_name.casefold() == extracted.dimension_name.casefold()
                        and item.operator == extracted.operator
                        for item in filters
                    ):
                        continue
                    # A mixed OR remains a whole expression. Every non-period
                    # operand must have a grouped identity for the outer stage.
                    if names - time_names - {name.casefold() for name in selected_names}:
                        raise SemanticBindingError(refusal + " A compound condition crosses an ungrouped population field.")
                    outer_terms.append(term.copy())
                else:
                    inner_terms.append(term.copy())
            rewritten = raw_ast.copy()
            rewritten.set("where", exp.Where(this=exp.and_(*inner_terms)) if inner_terms else None)
            predicate_stages["raw_query"] = rewritten.sql(dialect="postgres")
            predicate_stages["outer_where"] = exp.and_(*outer_terms) if outer_terms else None
    selected = set(getattr(bound_query.logical_query, "requested_dimensions", None) or [])
    if (getattr(bound_query.logical_query, "select_expressions", None)
            and getattr(bound_query.logical_query, "protocol", "jdbc") in ("jdbc", "mcp")):
        selected = set(_standalone_column_occurrences(bound_query))
    def _is_other_business_date(dim) -> bool:
        """Bug-10850: a date column other than every figure's proven date
        (ship date, due date) only limits which rows count. A numeric or text
        period part stays unproven: it may be derived from the figure's date.
        """
        source_column = getattr(dim, "source_column_id", None)
        if source_column is None or not axes or any(
            axis.holds(dim) for axis in axes
        ):
            return False
        shape = getattr(bound_query, "deployed_shape", None)
        column = (getattr(shape, "columns_by_id", None) or {}).get(str(source_column))
        data_type = (
            column.get("data_type") if isinstance(column, dict)
            else getattr(column, "data_type", None)
        )
        return _cq_normalize_type_token(data_type) in _VARIANT_DATE_ANCHOR_TYPES

    inner, outer = [], []
    for item in filters:
        is_time = _is_time(item.dimension_name)
        dim = dimensions_by_name.get(item.dimension_name)
        if (not is_time and not item.mandatory and dim is not None
                and (is_time_level(dim) or getattr(dim, "time_grain", None))
                and item.dimension_name not in selected_names
                and not _is_other_business_date(dim)
                and not all(
                    getattr(dim, "hierarchy_id", None) is not None
                    and hierarchy_id is not None
                    and str(getattr(dim, "hierarchy_id")) != str(hierarchy_id)
                    for hierarchy_id in (axis.declared_hierarchy_id for axis in axes)
                )):
            raise SemanticBindingError(
                f"The filtered time field {item.dimension_name!r} has no "
                "declared relationship to this period figure's date and "
                "calendar, so it is not known whether it is the figure's "
                "period or only limits which rows count. Put it on a time "
                "hierarchy in the model so that relationship is declared."
            )
        if (is_time and not item.mandatory and item.dimension_name not in selected
                and predicate_stages is None):
            raise SemanticBindingError(refusal + " The outer filter requires a projected period column.")
        if is_time and not item.mandatory:
            outer.append(item)
        else:
            inner.append(item)
    return inner, outer

def _select_over(
    sql: str, projection: Sequence[str], alias: str, where: Sequence[str] = (),
) -> str:
    """``SELECT <projection, or *> FROM (sql) AS "alias" [WHERE (w1) AND (w2)]``.

    ``sql``, the projection items and the conditions are SQL another builder
    already rendered; each is an opaque leaf of the statement.
    """
    statement = exp.Select(expressions=[fragment(item) for item in projection] or [exp.Star()]).from_(
        exp.Subquery(this=fragment(sql), alias=exp.TableAlias(this=identifier_node(alias, strip_existing=False))),
        copy=False,
    )
    conditions = [paren(fragment(item)) for item in where]
    if conditions:
        condition = conditions[0]
        for item in conditions[1:]:
            condition = exp.And(this=condition, expression=item)
        statement.set("where", exp.Where(this=condition))
    return render(statement)


def _wrap_period_answer(
    sql: str, outer_filters, filter_col_type_by_name, target_dialect: str,
    output_alias: dict | None = None,
    *, outer_predicates: Sequence[str] = (), final_projection: Sequence[str] = (),
) -> str:
    """Outer ``SELECT`` over the persona model query. ``sql`` already carries
    the persona's default filters and, after injection, its row security.
    Each filter addresses the column name the inner query exposes.
    """
    if not outer_filters and not outer_predicates:
        # Private output names still need their public names.
        if final_projection:
            return _select_over(sql, final_projection, "period_answer")
        return sql
    output_alias = output_alias or {}
    alias_expr = {
        item.dimension_name: safe_ident(output_alias.get(item.dimension_name, item.dimension_name))
        for item in outer_filters
    }
    where = _render_where(
        outer_filters,
        alias_expr,
        "postgresql",
        filter_col_type_by_name,
        like_target_connector=_dialect_to_connector(target_dialect),
        source_connector=_dialect_to_connector(target_dialect),
    )
    conditions = [item for item in [where, *outer_predicates] if item]
    if not conditions:
        return _select_over(sql, final_projection, "period_answer") if final_projection else sql
    return _select_over(sql, final_projection, "period_answer", conditions)

def _assemble_period_answer(
    inner_sql: str,
    outer_filters,
    filter_col_type_by_name,
    target_dialect: str,
    order_clause: str,
    limit,
    offset,
    output_alias: dict | None = None,
    *, outer_predicates: Sequence[str] = (), final_projection: Sequence[str] = (),
    period_plans: dict | None = None, period_maps: dict | None = None,
    selection_filters: Sequence = (),
    composition=None,
) -> str:
    """Period filter, then sort and limit, over the persona model query.

    Time comparisons are calculated first, as operations on hierarchy members
    over the persona model query (``period_operations``); the asked period is
    applied to their result.

    The balance step runs on the inner statement, before the wrap, so it
    still sees a flat query. Sort and limit stay outside the subquery:
    BigQuery and Spark reject ``ORDER BY`` inside a derived table that
    has no limit, and a limit inside the wrap would drop rows the asked
    period still needs.
    """
    selection = None
    if selection_filters:
        # Periods chosen by filters on fields the report does not show.
        selection = PeriodSelection(
            names=frozenset(item.dimension_name for item in selection_filters),
            predicate=lambda columns: _render_where(
                list(selection_filters), dict(columns), "postgresql",
                filter_col_type_by_name,
                like_target_connector=_dialect_to_connector(target_dialect),
                source_connector=_dialect_to_connector(target_dialect),
            ),
        )
    sql = layer_period_operations(
        inner_sql,
        {plan.token: plan for plan in (period_plans or {}).values()},
        period_maps or {},
        selection,
        composition,
    )
    if final_projection and period_plans:
        # The private member-count columns travel with the answer; the execute
        # path reads them and removes them.
        final_projection = list(final_projection) + [
            safe_ident(item.alias_or_name)
            for item in sqlglot.parse_one(sql, read="postgres").expressions
            if item.alias_or_name.startswith((MIXED_MEMBERS_PREFIX, SELECTION_PREFIX, CORRESPONDENCE_PREFIX))
        ]
    # Bug-11220 (GR2-06): a sort expression may read a hidden ranking column
    # (``__period_value_N``) or a private output source that the public
    # projection removes from the answer. When it does, the projection keeps
    # those columns available to the relation that sorts and limits, and the
    # client reads only the public surface of the final statement. The
    # analysis needs the order clause and the public projection only, so it
    # runs before the wrap.
    _sort_keys: list = []
    if order_clause:
        # A sort key that is an expression over the answer's columns
        # (``COALESCE(prior_year, 0)``) cannot name the SELECT's output
        # aliases: inside an expression the source reads input columns. Such a
        # sort is applied over the answer as a derived table.
        try:
            _sort_keys = sqlglot.parse_one(order_clause, read="postgres", into=exp.Order).expressions
        except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
            _sort_keys = []
    _expression_sort = any(
        not isinstance(key.this, (exp.Column, exp.Literal)) for key in _sort_keys
    )
    _public_surface: list[str] = []
    if _expression_sort and final_projection:
        _public_set: set[str] = set()
        _referenced: set[str] = set()
        for _frag in final_projection:
            if not str(_frag).strip():
                continue
            try:
                _parsed = sqlglot.parse_one(str(_frag), read="postgres")
            except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
                continue
            # Bug-11250 (MO3): only fragments the middle relation exposes
            # under a NAME may be selected by name — an explicit alias, or a
            # plain column (its own name). Anything else (an unaliased literal
            # or expression) has no database-published label: alias_or_name
            # returns its SQL TEXT and quoting that text fabricates a column
            # nobody published ("42"). Raw fragments are re-emitted as written;
            # they re-evaluate over the middle's pass-through columns.
            _frag_name: str | None = None
            if isinstance(_parsed, exp.Alias):
                _frag_name = _parsed.alias
            elif isinstance(_parsed, exp.Column):
                _frag_name = _parsed.name
            if _frag_name:
                _public_set.add(_frag_name)
                # Bug-11263: aliases already read unique private period
                # outputs. Keep that positional reference rather than looking
                # up a possibly repeated public name in the middle relation.
                _public_surface.append(
                    str(_frag) if isinstance(_parsed, exp.Alias) else safe_ident(_frag_name)
                )
            else:
                _public_surface.append(str(_frag))
            for _frag_col in _parsed.find_all(exp.Column):
                _referenced.add(_frag_col.name)
        _referenced |= {
            _sort_col.name
            for key in _sort_keys
            for _sort_col in key.find_all(exp.Column)
        }
        _hidden_kept = sorted(_referenced - _public_set)
        if _hidden_kept:
            final_projection = [
                *final_projection,
                *(safe_ident(_h) for _h in _hidden_kept),
            ]
        else:
            _public_surface = []
    sql = _wrap_period_answer(
        sql, outer_filters, filter_col_type_by_name, target_dialect, output_alias,
        outer_predicates=outer_predicates, final_projection=final_projection,
    )
    if order_clause:
        if _expression_sort:
            if _public_surface:
                # Hide the kept ranking columns again: the client reads the
                # public surface; the sort and the limit run at this level.
                sql = _select_over(sql, _public_surface, "period_sorted")
            else:
                sql = _select_over(sql, (), "period_sorted")
        # The order clause is SQL the caller already rendered: it follows the
        # statement, both opaque.
        sql = " ".join((sql, order_clause))
    if limit is None and offset is None:
        return sql
    statement: exp.Expression = fragment(sql)
    if limit is not None:
        statement = exp.Limit(this=statement, expression=number(limit))
    if offset is not None:
        statement = exp.Offset(this=statement, expression=number(offset))
    return render(statement)
