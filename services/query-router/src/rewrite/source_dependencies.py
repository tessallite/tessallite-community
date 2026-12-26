"""Source-path query dependencies: the fields, filters and sort keys a source query reads, gathered before its join graph is bound (Bug-5171: split out of source_sql)."""
from __future__ import annotations

from typing import Any, Callable, NamedTuple
import sqlglot
from sqlglot import exp
from shared.schemas.measure_kinds import default_aggregation, is_calculated, is_semi_additive, is_time_variant
from src.ir.logical_query import (
    BoundOrderColumns,
    BoundOrderTarget,
    BoundQuery,
    SemanticBindingError,
    bound_dimension_identity,
)
from src.parsing.sql_parser import flatten_identity_derived_table
from src.rewrite.calendar_support import (
    _is_time_dimension,
    _unaggregated_measure_names,
    default_date_on_persona_surface,
    measure_default_date,
)
from src.rewrite.variant_date import (
    variant_base,
)
from src.rewrite.dialects import (
    RewriteReparseError,
)


async def _all_model_dimensions(bound_query: BoundQuery, db: Any) -> list:
    """Every dimension of the model version the query runs against."""
    shape = getattr(bound_query, "deployed_shape", None)
    if shape is not None:
        return list(getattr(shape, "dimensions", None) or [])
    from sqlalchemy import select as sa_select
    from shared.db.models import Dimension

    result = await db.execute(
        sa_select(Dimension).where(Dimension.model_id == bound_query.model.id)
    )
    return list(result.scalars().all())

_COUNTING_AGGREGATIONS = frozenset({"count", "count_distinct"})


def _preserved_where_names(query: Any) -> list[str]:
    """The names in a WHERE the parser could not reduce to filters
    (arithmetic, a function, OR), read from the statement itself."""
    if not query.has_unresolvable_where or query.has_complex_sql:
        return []
    select = flatten_identity_derived_table(_strict_raw_tree(query)).find(exp.Select)
    where = select.args.get("where") if select is not None else None
    return [column.name for column in where.find_all(exp.Column)] if where is not None else []


def _measure_filter_references(bound_query: BoundQuery) -> list[Any]:
    """Bound measure references in row filters, with dimension precedence.

    Bug-10301: the ordinary aggregate builder consumes dimension filters.
    A measure used only in WHERE needs its row value projected by the scoped
    model relation before the caller filters and aggregates it. Use the
    binder's approved namespace; the full snapshot is not a field authority.
    A name that also binds as a dimension keeps its existing dimension path.
    Bug-19479: the measures of a preserved WHERE are references too.
    """
    dimension_names = {
        str(n).casefold() for n in (
            *(getattr(bound_query, "resolved_dimensions_by_name", None) or {}),
            *(getattr(bound_query, "resolved_filter_dimensions_by_name", None) or {}),
        )
    }
    measures_by_name = {
        str(getattr(m, "name", "")).casefold(): m
        for m in [
            *(getattr(bound_query, "resolved_measures", None) or []),
            *(getattr(bound_query, "resolved_measures_by_name", None) or {}).values(),
        ]
    }
    names = [
        *(str(getattr(f, "dimension_name", "") or "")
          for f in getattr(bound_query, "resolved_filters", None) or []),
        *_preserved_where_names(bound_query.logical_query),
    ]
    return list({
        name: measures_by_name[name]
        for name in map(str.casefold, names)
        if name in measures_by_name and name not in dimension_names
    }.values())


def bare_grouped_measure(tree: exp.Expression, bound_query: BoundQuery) -> str | None:
    """A model measure named without an aggregate in HAVING or in the ORDER
    BY of any grouped SELECT scope (Bug-11095), or ``None``.

    In ORDER BY a SELECT output alias names that output and is not
    reported; in HAVING a name always reads the input column.
    """
    measures = {
        (getattr(m, "name", "") or "").casefold()
        for m in [
            *(getattr(bound_query, "resolved_measures", None) or []),
            *(getattr(getattr(bound_query, "deployed_shape", None), "measures", None) or []),
        ]
    }
    measures.discard("")
    # The parser can bind through transparent wrappers. Inspect the original
    # statement's SELECT scopes too, before storage-column remapping, without
    # changing the caller's SQL or duplicating parser normalization.
    for select in tree.find_all(exp.Select):
        grouped = select.args.get("group") is not None or select.args.get("having") is not None or any(
            projection.find(exp.AggFunc) is not None for projection in select.expressions
        )
        if not grouped:
            continue
        aliases = {
            (projection.alias or "").casefold()
            for projection in select.expressions
            if isinstance(projection, exp.Alias)
        }
        for clause in (select.args.get("having"), select.args.get("order")):
            if clause is None:
                continue
            for column in clause.find_all(exp.Column):
                name = column.name.casefold()
                if column.find_ancestor(exp.Select) is not select:
                    continue
                if column.find_ancestor(exp.AggFunc) is not None or name not in measures:
                    continue
                if isinstance(clause, exp.Order) and not column.table and name in aliases:
                    continue
                return column.name
    return None


def refuse_unsupported_measure_row_filters(bound_query: BoundQuery) -> list[Any]:
    """Refuse a WHERE condition on a measure that no route may answer, and
    return the measures of the conditions that need the model relation.

    Bug-19474: whether a question is allowed does not depend on the route, so
    the source and the pocket rewrite both ask here. Refused are:

    - a counting measure: its row expression is the column it counts, so
      ``WHERE transaction_count > 5`` would compare that column, not a count;
    - a measure written without an aggregate in a grouped query (Bug-10307):
      it means the completed value of the group, and the condition is applied
      to the rows before they are grouped;
    - a measure without a value per fact row (``row_level_unsupported``).
    """
    from src.rewrite.model_relation import refuse_measures_without_row_value

    measures = _measure_filter_references(bound_query)
    for m in measures:
        if default_aggregation(m) in _COUNTING_AGGREGATIONS:
            raise SemanticBindingError(
                f"{str(getattr(m, 'name', ''))!r} is a counting measure; it has no value on a single row "
                "and cannot filter rows in WHERE. Filter on a dimension, or use "
                "HAVING with GROUP BY."
            )
    refuse_measures_without_row_value(measures)
    # The ordinary builder resolves a selected measure in a preserved WHERE.
    query = bound_query.logical_query
    if query.has_unresolvable_where:
        filtered = {str(f.dimension_name).casefold() for f in bound_query.resolved_filters}
        selected = {str(m.name).casefold() for m in bound_query.resolved_measures}
        measures = [
            m for m in measures
            if m.name.casefold() in filtered or m.name.casefold() not in selected
        ]
    if measures and (
        query.grain or query.grouping_sets or query.having_raw
        or query.explicit_empty_grouping or query.group_by_gate_deferred
    ):
        bare = next(iter(sorted(_unaggregated_measure_names(bound_query))), None)
        if bare is None:
            bare = bare_grouped_measure(_strict_raw_tree(query), bound_query)
        if bare is not None:
            raise SemanticBindingError(
                f"{bare!r} is written without an aggregate in a grouped query that "
                "also filters rows on a measure. Write the aggregate you want around "
                "it, as in SUM(sales)."
            )
    return measures


def _name_as_read(identifier: Any) -> str:
    """A written name as PostgreSQL reads it: exact when quoted, lower case otherwise."""
    return identifier.name if identifier.args.get("quoted") else identifier.name.lower()

def _strict_raw_tree(logical_query: Any) -> exp.Expression:
    """The query's own text as one statement, from the request's shared parse,
    with the strictness of ``parse_one_strict`` (F-006-03): a parse error, no
    statement or several statements raise ``RewriteReparseError``."""
    from src.ir.logical_query import raw_query_statements

    try:
        statements = [s for s in raw_query_statements(logical_query) if s is not None]
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError) as exc:
        raise RewriteReparseError(
            f"Refusing to reparse malformed SQL under a recovered tree: {exc}"
        ) from exc
    if len(statements) != 1:
        raise RewriteReparseError(
            "Could not reparse the SQL as exactly one statement."
        )
    return statements[0]


def _select_output_names(select: exp.Expression | None) -> dict[str, str]:
    names: dict[str, str] = {}
    for expression in (select.expressions if isinstance(select, exp.Select) else []):
        if isinstance(expression, exp.Alias):
            names.setdefault(_name_as_read(expression.args["alias"]), expression.alias)
    return names


def _extract_raw_order_node(logical_query: Any) -> Any:
    """Re-parse the raw SQL and return its top-level ``ORDER BY`` node.

    Used by the F-003-01 raw-ORDER-BY preservation path: when the parser
    flagged ``has_unresolvable_order`` the extracted ``order_by`` list is
    partial, so the rewriter reconstructs the sort from the original SQL's
    ORDER BY node verbatim (with semantic→physical column substitution).
    Mirrors the raw-WHERE re-parse, including the subquery-wrapper case where
    the ORDER BY may live inside the wrapped SELECT.
    """
    # F-006-03: reparse strictly. A recovered tree from malformed SQL could
    # reproduce an altered ORDER BY (silently different sort -> arbitrary
    # top-N). RewriteReparseError fails loud; other parse issues (a tree that
    # simply has no ORDER BY node) still return None below.
    try:
        raw_ast = _strict_raw_tree(logical_query)
    except RewriteReparseError:
        raise
    except Exception:
        return None
    raw_select = raw_ast if isinstance(raw_ast, exp.Select) else raw_ast.find(exp.Select)
    if raw_select is None:
        return None
    order = raw_select.args.get("order")
    if order is None:
        from_clause = raw_select.args.get("from_")
        if from_clause is not None and isinstance(from_clause.this, exp.Subquery):
            inner = from_clause.this.this
            if isinstance(inner, exp.Select):
                order = inner.args.get("order")
    return order


BOUND_ORDER_TARGET_META = "bound_order_target"


def bind_order_clause(
    logical_query: Any,
    resolved_dimensions: list[Any],
    resolve_input: Callable[[str, bool], tuple[Any, Any]] | None = None,
    *,
    raw_order: Any = None,
) -> BoundOrderColumns:
    """Bind ORDER BY references once over the caller's persona surface.

    Shared by binder invalid-object detection, source dependency planning and
    source/raw rendering so output aliases, projected input dimensions and
    model inputs resolve identically everywhere.
    """
    order_by = getattr(logical_query, "order_by", None) or []
    if not order_by and getattr(logical_query, "has_unresolvable_order", False) is not True:
        return BoundOrderColumns()
    if raw_order is None and (getattr(logical_query, "raw_query", None) or "").strip():
        raw_order = _extract_raw_order_node(logical_query)

    dimensions: dict[str, Any] = {}
    measures: dict[str, Any] = {}
    projected_dims_exact = {
        dim.name: dim for dim in (resolved_dimensions or ()) if getattr(dim, "name", None)
    }
    projected_dims_cf: dict[str, Any] = {}
    for dim in (resolved_dimensions or ()):
        dim_name = getattr(dim, "name", None)
        if dim_name:
            projected_dims_cf.setdefault(dim_name.casefold(), dim)

    def _matching_projected_dim(name: str, exact: bool) -> Any | None:
        if exact:
            return projected_dims_exact.get(name)
        return projected_dims_exact.get(name) or projected_dims_cf.get(name.casefold())

    # A measure the query projects as its raw value (a grouping key or a detail
    # row value) is that value outside an aggregate, whichever spelling names it.
    raw_values = {
        bound_dimension_identity(dim): dim for dim in (resolved_dimensions or ())
        if getattr(dim, "is_measure_as_dimension", False) and getattr(dim, "id", None) is not None
    }

    def _bind_input(
        name: str, exact: bool, *, output_alias: str | None = None, aggregate_operand: bool = False,
    ) -> BoundOrderTarget:
        if resolve_input is not None:
            dimension, measure = resolve_input(name, exact)
            if dimension is None and measure is not None and not aggregate_operand:
                dimension = raw_values.get((str(getattr(measure, "id", None)), True))
            if dimension is not None and output_alias is None:
                dimensions[dimension.name] = dimension
                return BoundOrderTarget("dimension", dimension.name)
            if measure is not None:
                measures[measure.name] = measure
                return BoundOrderTarget("measure", measure.name)
        if output_alias is not None:
            return BoundOrderTarget("output_alias", output_alias)
        return BoundOrderTarget("unresolved", name)

    raw_column_targets: tuple[BoundOrderTarget, ...] | None = None
    bound_raw_order: Any = None
    order_by_targets: list[BoundOrderTarget] = []
    if raw_order is not None:
        outputs = _select_output_names(raw_order.parent)
        bound_raw_order = raw_order.copy()
        targets: list[BoundOrderTarget] = []
        for column in bound_raw_order.find_all(exp.Column):
            if not column.name or column.is_star:
                continue
            is_quoted = bool(getattr(column.this, "args", {}).get("quoted"))
            if column.find_ancestor(exp.AggFunc) is not None:
                target = _bind_input(column.name, is_quoted, aggregate_operand=True)
            elif isinstance(column.parent, exp.Ordered):
                if not column.table and (alias := outputs.get(_name_as_read(column.this))) is not None:
                    target = BoundOrderTarget("output_alias", alias)
                else:
                    target = _bind_input(column.name, is_quoted)
            elif column.table:
                target = _bind_input(column.name, is_quoted)
            elif (projected_dim := _matching_projected_dim(column.name, is_quoted)) is not None:
                dimensions[projected_dim.name] = projected_dim
                target = BoundOrderTarget("dimension", projected_dim.name)
            else:
                # A compound key can read the scoped measure even when the
                # same label names a SELECT output.
                target = _bind_input(
                    column.name, is_quoted, output_alias=outputs.get(_name_as_read(column.this)),
                )
            column.meta[BOUND_ORDER_TARGET_META] = target
            targets.append(target)
        raw_column_targets = tuple(targets)

        if getattr(logical_query, "has_unresolvable_order", False) is not True:
            select_items = raw_order.parent.expressions if isinstance(raw_order.parent, exp.Select) else []
            alias_names_cf = {
                str(a).casefold()
                for a in (getattr(logical_query, "order_by_alias_names", None) or ())
            }
            for idx, (col, _direction) in enumerate(order_by):
                written_key = (
                    raw_order.expressions[idx].this
                    if idx < len(raw_order.expressions)
                    else None
                )
                if (
                    isinstance(written_key, exp.Column)
                    and not written_key.table
                    and written_key.name.casefold() == col.casefold()
                ):
                    if (alias := outputs.get(_name_as_read(written_key.this))) is not None:
                        order_by_targets.append(BoundOrderTarget("output_alias", alias))
                    else:
                        order_by_targets.append(
                            _bind_input(
                                written_key.name,
                                bool(getattr(written_key.this, "args", {}).get("quoted")),
                            )
                        )
                elif isinstance(written_key, exp.Column):
                    order_by_targets.append(
                        _bind_input(
                            written_key.name,
                            bool(getattr(written_key.this, "args", {}).get("quoted")),
                        )
                    )
                elif isinstance(written_key, exp.Literal) and written_key.is_int:
                    pos = int(written_key.this) - 1
                    item = select_items[pos] if 0 <= pos < len(select_items) else None
                    if (
                        isinstance(item, exp.Alias)
                        and item.alias
                        and item.alias.casefold() == col.casefold()
                        and col.casefold() in alias_names_cf
                    ):
                        order_by_targets.append(BoundOrderTarget("output_alias", item.alias))
                    else:
                        order_by_targets.append(_bind_input(col, False))
                elif col.casefold() in alias_names_cf:
                    order_by_targets.append(BoundOrderTarget("output_alias", col))
                else:
                    order_by_targets.append(_bind_input(col, False))
    else:
        aliases_cf: dict[str, str] = {}
        for alias in (getattr(logical_query, "order_by_alias_names", None) or ()):
            aliases_cf.setdefault(str(alias).casefold(), str(alias))
        for expr in (getattr(logical_query, "select_expressions", None) or ()):
            alias = getattr(expr, "alias", None)
            if alias:
                aliases_cf.setdefault(str(alias).casefold(), str(alias))
        for col, _direction in order_by:
            if (alias := aliases_cf.get(str(col).casefold())) is not None:
                order_by_targets.append(BoundOrderTarget("output_alias", alias))
            else:
                order_by_targets.append(_bind_input(str(col), False))

    return BoundOrderColumns(
        dimensions=dimensions,
        measures=measures,
        raw_column_targets=raw_column_targets,
        order_by_targets=tuple(order_by_targets),
        bound_raw_order=bound_raw_order,
    )


class _SourceDependencies(NamedTuple):
    """Request-local physical inputs shared by selection and source rendering."""

    col_ids: set[Any]
    uda_ids: set[Any]
    dimensions_by_name: dict[str, Any]
    filter_dim_names: set[str]
    predicate_measures: list[Any]
    order_col_names: set[str]
    order_measures: list[Any]
    variant_anchor_ids: set[Any]
    variant_base_map: dict[str, Any]
    calc_parsed_by_name: dict[str, Any]
    calc_ref_measures_by_name: dict[str, Any]
    sa_default_dates: tuple[tuple[str, Any], ...]
    sa_has_time_in_grain: bool
    calc_expression_table_ids: set[Any]

async def _prepare_source_dependencies(
    bound_query: BoundQuery, db: Any,
) -> _SourceDependencies:
    """Resolve the source request once, without choosing a FactGroup or base."""
    # Collect source ids referenced by selected fields and filters.
    col_ids = set()
    uda_ids = set()
    dimensions_by_name = dict(
        getattr(bound_query, "resolved_dimensions_by_name", {}) or {}
    )
    if not dimensions_by_name:
        dimensions_by_name = {dim.name: dim for dim in bound_query.resolved_dimensions}
    if getattr(bound_query.logical_query, "drill_detail_rows", False):
        # A leaf measure is already bound as a raw projected column. Its
        # continuation predicate must use that same row expression, even when
        # the ordinary dimension-name map has other selected fields.
        dimensions_by_name.update({
            dim.name: dim for dim in bound_query.resolved_dimensions
            if getattr(dim, "is_measure_as_dimension", False)
        })
    filter_dim_names = {f.dimension_name for f in bound_query.resolved_filters}
    predicate_measures: list[Any] = []
    for predicate in getattr(bound_query, "resolved_measure_filters", None) or []:
        predicate_measure = getattr(predicate, "measure", None)
        if predicate_measure is None:
            predicate_measure = next(
                (
                    measure for measure in bound_query.resolved_measures
                    if measure.name == predicate.measure_name
                ),
                None,
            )
        if predicate_measure is None:
            raise SemanticBindingError(
                f"Cannot resolve measure predicate {predicate.measure_name!r} "
                "to a deployed physical measure."
            )
        predicate_measures.append(predicate_measure)
    # Bug-5488: dimensions referenced ONLY inside an unresolvable WHERE
    # predicate (function-wrapped or OR-compound) never produce a LogicalFilter,
    # so they are absent from ``resolved_filters``. The binder collected them by
    # walking the raw WHERE AST; fold them in here so their physical columns are
    # loaded (``col_ids``) and their tables joined (``required_table_ids``),
    # which lets ``_get_phys_expr`` resolve them in ``_qualify_where`` instead of
    # leaking the bare semantic name to the source DB ("column does not exist").
    filter_dim_names |= set(getattr(bound_query, "where_referenced_dimensions", None) or set())

    # F-013-01 residual (Lane A2): dimensions referenced only in an
    # unresolvable-WHERE backfill (not in SELECT) are resolved from the DEPLOYED
    # snapshot for a deployed model (live ORM only for undeployed). A draft
    # dimension edit must not change a deployed model's WHERE resolution. Fail
    # closed: a deployed model with an unresolvable snapshot resolves nothing.
    from src.rewrite.snapshot_graph_resolvers import resolve_dimensions_by_name

    missing_filter_dims = filter_dim_names - set(dimensions_by_name)
    if missing_filter_dims:
        for name, dim in (
            await resolve_dimensions_by_name(
                bound_query.model,
                db,
                set(missing_filter_dims),
                deployed_shape=getattr(bound_query, "deployed_shape", None),
            )
        ).items():
            dimensions_by_name[name] = dim

    still_missing = missing_filter_dims - set(dimensions_by_name)
    if still_missing:
        for name, dim in (
            await resolve_dimensions_by_name(
                bound_query.model,
                db,
                set(still_missing),
                case_insensitive=True,
                deployed_shape=getattr(bound_query, "deployed_shape", None),
            )
        ).items():
            dimensions_by_name[name] = dim

    _lq = bound_query.logical_query
    having = (
        getattr(bound_query, "resolved_having", None)
        if getattr(_lq, "having_raw", None) else None
    )
    having_dimensions = having.dimensions if having is not None else {}
    having_measures = having.measures if having is not None else {}
    dimensions_by_name.update(having_dimensions)

    # Include dimensions read only by predicates in the bulk column/UDA load.
    for fname in filter_dim_names | having_dimensions.keys():
        fdim = dimensions_by_name.get(fname)
        if not fdim:
            continue
        fsc = getattr(fdim, "source_column_id", None)
        if fsc:
            col_ids.add(fsc)
        fuda = getattr(fdim, "user_defined_attribute_id", None)
        if fuda:
            uda_ids.add(fuda)

    # Load physical dependencies for sort inputs, including fields absent
    # from the projected dimension and measure lists. Reuse the binder's
    # persona-scoped ORDER BY binding when present.
    has_order = bool(getattr(_lq, "order_by", None) or getattr(_lq, "has_unresolvable_order", False))
    resolved_order = getattr(bound_query, "resolved_order", None) if has_order else None
    resolved_names = set(dimensions_by_name) | {m.name for m in bound_query.resolved_measures}
    # Bug-11095: a measure named only in a grouped-value condition (HAVING) is
    # resolved with the sort-only measures: it is read, not returned.
    _order_measures: list = []
    if resolved_order is not None:
        dimensions_by_name.update(resolved_order.dimensions)
        order_col_names = set(resolved_order.dimensions) | set(resolved_order.measures)
        resolved_names |= set(resolved_order.dimensions)
        _order_measures = [
            measure
            for name, measure in resolved_order.measures.items()
            if name not in resolved_names
        ]
    else:
        fallback_order = bind_order_clause(_lq, bound_query.resolved_dimensions)
        fallback_targets = (
            fallback_order.raw_column_targets
            if fallback_order.raw_column_targets is not None
            else fallback_order.order_by_targets
        )
        order_col_names = {
            target.name
            for target in fallback_targets
            if target.kind != "output_alias"
        }
        missing_order_names = order_col_names - resolved_names - having_measures.keys()
        if missing_order_names:
            # F-013-01 residual (Lane A2): ORDER BY-only dimensions/measures resolve
            # from the DEPLOYED snapshot for a deployed model (live ORM only for
            # undeployed); fail closed otherwise.
            from src.rewrite.snapshot_graph_resolvers import (
                resolve_dimensions_by_name,
                resolve_measures_by_name,
            )
            for name, dim in (
                await resolve_dimensions_by_name(
                    bound_query.model,
                    db,
                    set(missing_order_names),
                    deployed_shape=getattr(bound_query, "deployed_shape", None),
                )
            ).items():
                dimensions_by_name[name] = dim
                missing_order_names.discard(name)
            if missing_order_names:
                _order_measures = await resolve_measures_by_name(
                    bound_query.model,
                    db,
                    set(missing_order_names),
                    deployed_shape=getattr(bound_query, "deployed_shape", None),
                )
    if having is not None:
        existing_order_measure_names = {m.name for m in _order_measures}
        _order_measures.extend(
            measure
            for name, measure in having_measures.items()
            if name not in resolved_names and name not in existing_order_measure_names
        )
    elif getattr(_lq, "having_columns", None):
        from src.rewrite.snapshot_graph_resolvers import resolve_measures_by_name

        _order_measures = [*_order_measures, *(
            await resolve_measures_by_name(
                bound_query.model,
                db,
                set(_lq.having_columns) - resolved_names - order_col_names,
                deployed_shape=getattr(bound_query, "deployed_shape", None),
            )
        )]

    for dim in bound_query.resolved_dimensions:
        source_col_id = getattr(dim, "source_column_id", None)
        if source_col_id:
            col_ids.add(source_col_id)
        uda_id = getattr(dim, "user_defined_attribute_id", None)
        if uda_id:
            uda_ids.add(uda_id)
    _variant_base_map: dict[str, Any] = {}
    _variant_base_ids_to_load: set[str] = set()
    for meas in bound_query.resolved_measures:
        source_col_id = getattr(meas, "source_column_id", None)
        if source_col_id:
            col_ids.add(source_col_id)
        uda_id = getattr(meas, "user_defined_attribute_id", None)
        if uda_id:
            uda_ids.add(uda_id)
        if getattr(meas, "variant_of_measure_id", None):
            _variant_base_ids_to_load.add(str(meas.variant_of_measure_id))
    for meas in predicate_measures:
        source_col_id = getattr(meas, "source_column_id", None)
        if source_col_id:
            col_ids.add(source_col_id)
        uda_id = getattr(meas, "user_defined_attribute_id", None)
        if uda_id:
            uda_ids.add(uda_id)

    shape = getattr(bound_query, "deployed_shape", None)
    if _variant_base_ids_to_load and shape is not None:
        from src.rewrite.snapshot_graph_resolvers import resolve_measures_by_id

        _base_measures = await resolve_measures_by_id(
            bound_query.model, db, _variant_base_ids_to_load, deployed_shape=shape,
        )
        for meas in bound_query.resolved_measures:
            base_id = getattr(meas, "variant_of_measure_id", None)
            if base_id and str(base_id) in _base_measures:
                base_m = _base_measures[str(base_id)]
                _variant_base_map[meas.name] = base_m
                if base_m.source_column_id:
                    col_ids.add(base_m.source_column_id)
                if getattr(base_m, "user_defined_attribute_id", None):
                    uda_ids.add(base_m.user_defined_attribute_id)

    # Bug-10950 / Bug-10951: a time variant's date is its base measure's
    # default date dimension (a column or a user-defined attribute), read
    # from the same deployed model as the base. Pre-load it and keep its
    # owner in the join plan even when the date is not on the report. A
    # column date can belong to a different occurrence from the projected
    # grain, so its canonical leaf is bound before alias scoping. A variant
    # with no date, or with one the caller's surface does not hold, loads
    # nothing here and is refused where the variant is resolved.
    variant_anchor_ids: set[Any] = set()
    _variant_default_dates: list[tuple[str, Any]] = []
    for _variant in bound_query.resolved_measures:
        if not is_time_variant(_variant):
            continue
        _variant_owner = variant_base(_variant, _variant_base_map)
        _variant_reference = (
            measure_default_date(_variant_owner) if _variant_owner is not None else None
        )
        if _variant_reference is None or not default_date_on_persona_surface(
            bound_query, _variant_owner
        ):
            continue
        if _variant_reference not in _variant_default_dates:
            _variant_default_dates.append(_variant_reference)
        if _variant_reference[0] == "column":
            variant_anchor_ids.add(_variant_reference[1])
            col_ids.add(_variant_reference[1])
        else:
            uda_ids.add(_variant_reference[1])

    from src.semantic.snapshot_resolver import resolve_calculated_measure_inputs

    calc_parsed_by_name, calc_ref_measures_by_name = await resolve_calculated_measure_inputs(
        bound_query.model, db,
        [*bound_query.resolved_measures, *predicate_measures, *_order_measures,
         *[base for base in _variant_base_map.values()
           if is_calculated(base)]],
        deployed_shape=getattr(bound_query, "deployed_shape", None),
    )
    for measure in calc_ref_measures_by_name.values():
        if getattr(measure, "source_column_id", None):
            col_ids.add(measure.source_column_id)
        if getattr(measure, "user_defined_attribute_id", None):
            uda_ids.add(measure.user_defined_attribute_id)
    for dim_name in filter_dim_names:
        dim = dimensions_by_name.get(dim_name)
        source_col_id = getattr(dim, "source_column_id", None) if dim else None
        if source_col_id:
            col_ids.add(source_col_id)
        uda_id = getattr(dim, "user_defined_attribute_id", None) if dim else None
        if uda_id:
            uda_ids.add(uda_id)
    # ORDER BY dimensions already added to dimensions_by_name above; collect
    # their column IDs.  ORDER BY measures need separate handling.
    for dim_name in order_col_names:
        dim = dimensions_by_name.get(dim_name)
        if dim:
            source_col_id = getattr(dim, "source_column_id", None)
            if source_col_id:
                col_ids.add(source_col_id)
            uda_id = getattr(dim, "user_defined_attribute_id", None)
            if uda_id:
                uda_ids.add(uda_id)
    for meas in _order_measures:
        source_col_id = getattr(meas, "source_column_id", None)
        if source_col_id:
            col_ids.add(source_col_id)
        uda_id = getattr(meas, "user_defined_attribute_id", None)
        if uda_id:
            uda_ids.add(uda_id)

    # Semi-additive (Bug-10929): each measure works from its OWN default date
    # dimension, read from the deployed measure. Pre-load that date's column
    # or user-defined attribute so the per-date totals can be built at every
    # grain, including a grand total and a grouping with no date on it
    # (Bug-7192). The model's other time dimensions take no part: a model-wide
    # pick is arbitrary when a model has several dates. A measure with no
    # default date, or one the caller's surface does not hold, loads nothing
    # here and is refused where the behaviour is rendered.
    _sa_default_dates: list[tuple[str, Any]] = []
    _sa_has_time_in_grain = False
    for _sa_measure in [*bound_query.resolved_measures, *predicate_measures, *_order_measures]:
        if is_calculated(_sa_measure):
            continue
        if not is_semi_additive(_sa_measure):
            continue
        _sa_reference = measure_default_date(_sa_measure)
        if _sa_reference is None or not default_date_on_persona_surface(
            bound_query, _sa_measure
        ):
            continue
        if _sa_reference not in _sa_default_dates:
            _sa_default_dates.append(_sa_reference)
        if _sa_reference[0] == "column":
            col_ids.add(_sa_reference[1])
        else:
            uda_ids.add(_sa_reference[1])
    if _sa_default_dates:
        _grain_early = set(bound_query.logical_query.grain)
        _sa_has_time_in_grain = any(
            d.name in _grain_early
            for d in bound_query.resolved_dimensions
            if _is_time_dimension(d)
        )

    # Calculated dimensions carry table-only lineage when their expression
    # has no direct source column. Keep those references on the main source
    # path so a selected alias can bind the canonical table family before the
    # required-table resolver chooses the FROM relation. A calc-only query
    # therefore cannot fall through to the no-column path and lose its
    # physical owner.
    # Only dimensions that contribute to this bound request may contribute
    # calculated table lineage. ``resolved_dimensions_by_name`` is the binder's
    # complete catalog map, so scanning all of it would let an unused calculated
    # dimension divert an otherwise ordinary COUNT/no-column query into the
    # selected-group source path.
    request_dimensions = [*bound_query.resolved_dimensions, *having_dimensions.values()]
    request_dimensions.extend(
        dimension
        for name in filter_dim_names | order_col_names
        if (dimension := dimensions_by_name.get(name)) is not None
    )
    calc_expression_table_ids = {
        table_id
        for dimension in request_dimensions
        for table_id in (getattr(dimension, "calc_expression_tables", None) or [])
    }

    return _SourceDependencies(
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
        # Every default date the statement works from: semi-additive measures
        # and time variants. Their tables join the plan.
        tuple(_sa_default_dates) + tuple(
            reference for reference in _variant_default_dates
            if reference not in _sa_default_dates
        ),
        _sa_has_time_in_grain,
        calc_expression_table_ids,
    )
