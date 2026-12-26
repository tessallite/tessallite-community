"""Source-path SELECT pieces for dimensions, literals and completed aggregates (Bug-5171: split out of ``source_sql``)."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.annotate_types import annotate_types
from shared.connector_qualify import column_node, identifier_node
from shared.semantic.calculated_expression import guard_query_divisions
from shared.semantic.hierarchy_resolver import effective_member_caption_sql
from shared.semantic.sql_nodes import fragment, paren, render
from shared.type_family import parse_scalar_type
from src.ir.logical_query import (
    BoundQuery,
    SemanticBindingError,
    bound_dimension_names,
)
from src.rewrite.bare_aggregate import completed_operand
from src.rewrite.dialects import (
    _render_for_dialect,
)
from src.rewrite.table_resolution import lookup_selected_table_occurrence
from shared.sqlglot_compat import (
    UnsupportedByteLiteralError,
    refuse_authored_byte_literals,
    rewrite_bigquery_exact_quantiles,
)


def _bigquery_exact_quantile_sql(pg_sql: str, target_dialect: str) -> str | None:
    """Bug-982: capability-select the BigQuery quantile rendering at the
    transpile boundary.

    A percentile falling to a BigQuery source must return an EXACT value, not a
    silent ``APPROX_QUANTILES`` approximation. EXACT mode is the default (spec
    I9: absent policy means exact), so for a BigQuery target this rewrites the
    PostgreSQL-canonical ``PERCENTILE_CONT|DISC(p) WITHIN GROUP (ORDER BY col)``
    aggregate statement to the exact analytic ``PERCENTILE_CONT|DISC(col, frac
    IGNORE NULLS) OVER (PARTITION BY <grain>)`` form with ``SELECT DISTINCT`` and
    no ``GROUP BY`` (``shared.sqlglot_compat.rewrite_bigquery_exact_quantiles``).

    Returns:
    - ``None`` when no exact-quantile rewrite applies (non-BigQuery target, the
      statement carries no percentile ordered-set aggregate, or the PG SQL could
      not be parsed here) — the caller then runs its normal transpile boundary,
      so every non-quantile query is byte-identical to before.
    - the final BigQuery SQL string when the exact rewrite fired.

    The exact analytic form uses ``IGNORE NULLS``, which the PostgreSQL dialect
    cannot represent, so the transformed AST is emitted DIRECTLY as BigQuery
    here (a PG round-trip would drop ``IGNORE NULLS`` and collapse the analytic
    call back to the ordered-set form, re-triggering the APPROX transform). The
    emission is still a single sqlglot generator pass (SQL Rule 1); identifiers
    are already PG-canonical-quoted and the generator re-quotes them to BigQuery
    backticks.

    Propagates :class:`ExactQuantileUnavailable` (reason
    ``EXACT_QUANTILE_UNAVAILABLE``) when the statement shape cannot be rendered
    exactly, so the caller surfaces a typed error rather than a wrong number.
    """
    if target_dialect != "bigquery":
        return None
    try:
        tree = sqlglot.parse_one(pg_sql, read="postgres")
    except Exception:
        # Unparseable here — defer to the caller's normal transpile boundary.
        # Only percentile statements are affected and those are AST-built and
        # parseable, so a parse failure means there is nothing to rewrite.
        return None
    if not any(
        isinstance(n.this, (exp.PercentileCont, exp.PercentileDisc))
        for n in tree.find_all(exp.WithinGroup)
    ):
        return None
    tree = rewrite_bigquery_exact_quantiles(tree)
    # Codex gate R3: route through _render_for_dialect so WEEK->ISOWEEK fires.
    return _render_for_dialect(tree, "bigquery")

def _record_consumed_default(bound_query: BoundQuery, measure: Any) -> None:
    """Report a default actually used by this renderer, without changing SQL."""
    value = getattr(measure, "id", None)
    if value is not None:
        ids = bound_query.source_evidence.default_aggregation_measure_ids
        if str(value) not in ids:
            ids.append(str(value))

def _calculated_filter_owner_ids(
    dimension: Any, tables_by_id: dict, selected_table_occurrences: dict,
) -> set[Any]:
    owners = set()
    for table_id in getattr(dimension, "calc_expression_tables", None) or ():
        owner = lookup_selected_table_occurrence(table_id, tables_by_id, selected_table_occurrences)
        if owner is None:
            raise SemanticBindingError("Cannot bind a table in the calculated dimension expression.")
        owners.add(owner.id)
    return owners


def _render_calc_filter(
    calc_expression: str,
    columns_by_id: dict,
    alias_by_table_id: dict,
    *,
    model_tables_by_id: dict,
    tables_by_id: dict,
    selected_table_occurrences: dict,
    owner_ids: set[Any],
) -> tuple[str, str | None]:
    """Bind a calculated expression to the deployed table occurrences in its source query."""
    # Resolve names before checking which occurrences the query joined. A
    # coincidentally joined table cannot make an ambiguous reference unique.
    input_ids = owner_ids or tables_by_id.keys()
    reference_tables: dict[str, set[Any]] = {}
    for table in model_tables_by_id.values():
        if table.alias:
            reference_tables.setdefault(table.alias, set()).add(table.id)

    def bind_column(node: exp.Column) -> Any:
        if not isinstance(node.this, exp.Identifier) or node.db or node.catalog:
            raise SemanticBindingError("Cannot bind a column in the calculated dimension expression.")
        candidate_table_ids = input_ids
        if node.table:
            qualifier = node.args["table"]
            qualified_table_ids = {
                table_id for alias, table_ids in reference_tables.items()
                if (alias == node.table if qualifier.quoted else alias.lower() == node.table.lower())
                for table_id in table_ids
            }
            if len(qualified_table_ids) != 1:
                raise SemanticBindingError("Cannot bind a table in the calculated dimension expression.")
            owner = lookup_selected_table_occurrence(
                next(iter(qualified_table_ids)), tables_by_id, selected_table_occurrences,
            )
            if owner is None:
                raise SemanticBindingError("Cannot bind a table in the calculated dimension expression.")
            # A qualified reference identifies its occurrence even when legacy
            # lineage is incomplete. Bare references still use the saved owners.
            candidate_table_ids = {owner.id}
        # The graph may contain both a selected alias column and its canonical
        # overlay. Count physical columns by occurrence, independently of SQL alias.
        candidates = {
            (column.model_table_id, column.column_name): column
            for column in columns_by_id.values()
            if column.model_table_id in candidate_table_ids
            and (column.column_name == node.name if node.this.quoted
                 else column.column_name.lower() == node.name.lower())
        }
        if len(candidates) != 1:
            raise SemanticBindingError("Cannot bind a column in the calculated dimension expression.")
        column = next(iter(candidates.values()))
        if column.model_table_id not in alias_by_table_id:
            raise SemanticBindingError("Cannot bind a table in the calculated dimension expression.")
        return column

    tree = _calc_expression_node(calc_expression, alias_by_table_id, bind_column=bind_column)
    annotate_types(tree, dialect="postgres", overwrite_types=False)
    data_type = tree.type
    # Pass the numeric family. Exact subtypes can differ by source, for
    # example EXTRACT can produce a fractional result despite an integer annotation.
    result_type = "numeric" if data_type and data_type.this in exp.DataType.NUMERIC_TYPES else None
    return paren(tree).sql(dialect="postgres"), result_type


def _bind_calc_dimension(
    dimension: Any,
    columns_by_id: dict,
    alias_by_table_id: dict,
    *,
    model_tables_by_id: dict,
    tables_by_id: dict,
    selected_table_occurrences: dict,
) -> tuple[str, str | None]:
    """Bind a calculated dimension to the table occurrences its definition names.

    A qualified reference reads its own table, a bare reference reads the
    tables the deployed definition records, and an ambiguous reference is
    refused. SELECT, GROUP BY, WHERE, HAVING and policy predicates all use
    this one binding, so a same-named column of another joined table is
    never read in its place.
    """
    owner_ids = _calculated_filter_owner_ids(dimension, tables_by_id, selected_table_occurrences)
    return _render_calc_filter(
        dimension.calc_expression, columns_by_id, alias_by_table_id,
        model_tables_by_id=model_tables_by_id, tables_by_id=tables_by_id,
        selected_table_occurrences=selected_table_occurrences, owner_ids=owner_ids,
    )


def _calc_expression_node(
    calc_expression: str,
    alias_by_table_id: dict,
    *,
    bind_column: Callable[[exp.Column], Any],
) -> exp.Expression:
    try:
        _calc_tree = sqlglot.parse_one(calc_expression, read="postgres")
    except Exception as exc:
        if isinstance(exc, (sqlglot.errors.ParseError, sqlglot.errors.TokenError)):
            try:
                refuse_authored_byte_literals(unparsed_sql=calc_expression)
            except UnsupportedByteLiteralError as byte_exc:
                raise SemanticBindingError(str(byte_exc)) from exc
        raise SemanticBindingError(
            f"Cannot resolve calculated dimension expression "
            f"{calc_expression!r}: failed to parse: {exc}"
        ) from exc
    try:
        refuse_authored_byte_literals(_calc_tree)
    except UnsupportedByteLiteralError as exc:
        raise SemanticBindingError(str(exc)) from exc

    def _qualify_calc(node):
        if not isinstance(node, exp.Column):
            return node
        column = bind_column(node)
        alias = alias_by_table_id[column.model_table_id]
        qualified = column_node(alias, column.column_name, strip_existing=False)
        if data_type := getattr(column, "data_type", None):
            qualified.type = parse_scalar_type(data_type)
        return qualified

    return _calc_tree.transform(_qualify_calc)

def _standalone_column_occurrences(bound_query: BoundQuery) -> dict[str, list[tuple[int, Any]]]:
    """Ordered bare SELECT occurrences, separate from semantic field inventory."""
    logical_query = bound_query.logical_query
    dimension_names = bound_dimension_names(bound_query)
    occurrences: dict[str, list[tuple[int, Any]]] = {}
    for index, item in enumerate(getattr(logical_query, "select_expressions", None) or []):
        if item.classification != "passthrough" or not item.inner_column or item.agg_function:
            continue
        try:
            node = sqlglot.parse_one(
                item.raw_text, read="postgres",
            )
        except sqlglot.errors.ParseError:
            continue
        if isinstance(node, exp.Alias):
            node = node.this
        if isinstance(node, exp.Column) and node.name.casefold() == item.inner_column.casefold():
            name = dimension_names.get(item.inner_column, item.inner_column)
            occurrences.setdefault(name, []).append((index, item))
    return occurrences

def _build_dimension_select_pieces(
    bound_query: BoundQuery,
    *,
    columns_by_id: dict,
    alias_by_table_id: dict,
    uda_expr_by_id: dict,
    calc_dimension_sql: Callable[[Any], str],
    get_col_type,
    _se_list: list,
    _standalone_dim_names: set,
    _standalone_dim_occurrences: dict,
    grain_names_set: set,
    _dim_user_alias: dict,
    _position_for_column,
) -> tuple:
    """Render bare/grain dimension SELECT pieces and GROUP BY expressions.

    Returns ``(select_pieces, dim_group_exprs, dim_group_expr_by_name,
    field_expr_by_name)`` contributions for the caller to merge.  All
    identifier quoting is PostgreSQL-canonical (double quotes).
    """
    # Bug-7023: use safe_ident to escape embedded quotes in identifiers.
    def _qid(name: str) -> str:
        return render(identifier_node(name, strip_existing=False))

    def _qcol(alias: str, col: str) -> str:
        return render(column_node(alias, col, strip_existing=False))

    def _projected(expr: str, name: str) -> str:
        return render(exp.Alias(this=fragment(expr), alias=identifier_node(name, strip_existing=False)))

    select_pieces: list[tuple[int, str]] = []
    dim_group_exprs: list[str] = []
    dim_group_expr_by_name: dict[str, str] = {}
    field_expr_by_name: dict[str, str] = {}
    _sql_select_list_authoritative = bool(_se_list) and getattr(
        bound_query.logical_query, "protocol", "jdbc",
    ) in ("jdbc", "mcp")
    def _dimension_expression(dim):
        mc = columns_by_id.get(getattr(dim, "source_column_id", None))
        if mc is not None:
            alias = alias_by_table_id.get(mc.model_table_id)
            if not alias:
                # Phase 2 fail-loud (supersedes the Bug-893 bare-identifier
                # fallback): the dimension's physical column maps to a table
                # that is not in the query's FROM/JOIN graph.  Emitting an
                # unqualified identifier would mask the binding failure and
                # risk wrong results, so refuse and raise instead.
                raise SemanticBindingError(
                    f"Cannot resolve dimension {dim.name!r}: its physical "
                    f"column {mc.column_name!r} belongs to a table that is "
                    f"not in the query's FROM/JOIN graph."
                )
            expr = _qcol(alias, mc.column_name)
        elif getattr(dim, "calc_expression", None):
            # The caller binds each calculated dimension once and every clause
            # reuses it; an expression that cannot be bound is refused, never
            # dropped from SELECT or GROUP BY.
            try:
                expr = calc_dimension_sql(dim)
            except SemanticBindingError as exc:
                raise SemanticBindingError(
                    f"Cannot resolve calculated dimension {dim.name!r}: {exc}"
                ) from exc
        else:
            uda_id = getattr(dim, "user_defined_attribute_id", None)
            expr_body = uda_expr_by_id.get(uda_id)
            if not expr_body:
                # Phase 2 fail-loud (supersedes the Bug-893 bare-name
                # fallback): the dimension has no resolvable physical mapping
                # (orphaned source_column_id or missing/unjoined UDA).
                # Refuse to emit a bare semantic identifier.
                raise SemanticBindingError(
                    f"Cannot resolve dimension {dim.name!r} to a physical "
                    f"column: no source column, calculated expression, or "
                    f"user-defined attribute mapping was found."
                )
            expr = render(paren(fragment(expr_body)))
        return expr

    for dim in bound_query.resolved_dimensions:
        mc = columns_by_id.get(getattr(dim, "source_column_id", None))
        expr = _dimension_expression(dim)
        if getattr(dim, "caption_of_dimension_id", None) is not None:
            key_dim = next((candidate for candidate in bound_query.resolved_dimensions
                            if getattr(candidate, "id", None) == dim.caption_of_dimension_id), None)
            if key_dim is None:
                raise SemanticBindingError(f"Cannot resolve the key of caption {dim.name!r}.")
            expr = effective_member_caption_sql(
                expr, _dimension_expression(key_dim),
                caption_data_type=get_col_type(dim.name), key_data_type=get_col_type(key_dim.name),
            )
        # Only add as standalone SELECT column if the dim appears as a bare
        # column in the original SELECT.  Grain-only dimensions (in GROUP BY
        # but not in SELECT) are included in dim_group_exprs for GROUP BY
        # but not duplicated into SELECT — the passthrough loop will emit
        # any complex expressions (CASE, COALESCE, etc.) that reference them.
        # Grain dimensions that ARE also bare standalone SELECT columns are
        # emitted here; grain dimensions that are ONLY referenced inside
        # complex expressions are NOT emitted here (Bug-879).
        is_standalone = dim.name in _standalone_dim_names
        # Bug-10287: a GROUP BY dimension absent from a SQL SELECT list is a
        # grouping key only (PostgreSQL semantics); projecting it returned
        # columns the caller never asked for and broke the JDBC column
        # description. Only a query without a SQL SELECT list (structured
        # callers, DAX) projects its grain.
        is_grain_only = (
            not _sql_select_list_authoritative
            and dim.name in grain_names_set
            and dim.name not in _standalone_dim_names
            and not any(
                _e.classification == "passthrough"
                and _e.inner_column == dim.name
                and not _e.agg_function
                and _e.inner_column not in _standalone_dim_names
                for _e in _se_list
            )
        )
        if is_standalone:
            for pos, item in _standalone_dim_occurrences[dim.name]:
                out_alias = item.alias or dim.name
                select_pieces.append((pos, _projected(expr, out_alias)))
        elif is_grain_only:
            pos = _position_for_column(dim.name)
            out_alias = _dim_user_alias.get(dim.name, dim.name)
            select_pieces.append((pos, _projected(expr, out_alias)))
        group_expr = expr
        if mc is None:
            group_value = sqlglot.parse_one(expr, read="postgres").unnest()
            if isinstance(group_value, exp.Literal) and group_value.is_string:
                # Bug-10914: PostgreSQL rejects a bare text constant as a
                # grouping item. Keep the key (including on empty input),
                # without changing the projected value or using an ordinal.
                group_expr = exp.Cast(
                    this=group_value.copy(), to=exp.DataType.build("TEXT"),
                ).sql(dialect="postgres")
        dim_group_exprs.append(group_expr)
        dim_group_expr_by_name[dim.name] = group_expr  # Bug-874
        # Sort by an actual projection identity, not the semantic name that
        # AS may have replaced. An unselected key keeps its physical/group
        # expression so exact-grain finalization can carry the sort as well.
        field_expr_by_name[dim.name] = (
            _qid(_dim_user_alias.get(dim.name, dim.name))
            if is_standalone or is_grain_only else expr
        )
    return select_pieces, dim_group_exprs, dim_group_expr_by_name, field_expr_by_name

def _completed_aggregate_value(node: exp.Expression, completed: dict | None) -> str | None:
    if isinstance(node, exp.Column):
        return (completed or {}).get(node.name.casefold())
    if not isinstance(node, exp.AggFunc):
        return None
    columns = list(node.find_all(exp.Column))
    if not any(column.name.casefold() in (completed or {}) for column in columns):
        return None
    if len(columns) != 1:
        # Never fall back to a source column: a completed measure has none.
        raise SemanticBindingError("A completed operand requires its whole declared aggregate; put scalar arithmetic around the completed value")
    argument = node.this
    function = node.sql_name().casefold()
    if isinstance(node, exp.Count) and isinstance(argument, exp.Distinct):
        if len(argument.expressions) != 1:
            raise SemanticBindingError("A completed operand requires one declared measure")
        argument = argument.expressions[0]
        function = "count_distinct"
    if not isinstance(argument, exp.Column):
        raise SemanticBindingError("A completed operand requires its whole declared aggregate; put scalar arithmetic around the completed value")
    name = columns[0].name.casefold()
    return completed.get((name, function), completed[name])

def _build_literal_passthrough_pieces(
    bound_query: BoundQuery,
    *,
    _se_list: list,
    field_expr_by_name: dict,
    _get_phys_expr,
    completed_expression_by_name: dict[str | tuple[str, str], str] | None = None,
    emitted_positions: frozenset[int] = frozenset(),
) -> list:
    """Render literal and raw-passthrough SELECT pieces (extracted from
    ``_build_source_sql``; Phase 3 internal decomposition, behaviour-identical).

    Returns a list of ``(position, sql)`` pieces to extend the caller's
    ``select_pieces``. ``emitted_positions`` are the SELECT positions the
    dimension and measure writers already rendered; a bare occurrence there
    (for example a source column name accepted for a renamed measure) is not
    rendered again.
    """
    select_pieces: list[tuple[int, str]] = []
    # Handle literal expressions (CURRENT_DATE, CURRENT_TIMESTAMP, etc.)
    # These don't reference columns.  Re-render through SQLGlot with the
    # target dialect to normalise syntax (e.g. strip empty parens on
    # CURRENT_TIMESTAMP for PostgreSQL).
    for idx, expr in enumerate(_se_list):
        if expr.classification == "literal" and not expr.agg_function:
            try:
                lit_ast = sqlglot.parse_one(
                    expr.raw_text,
                    read="postgres",
                )
                select_pieces.append((idx, lit_ast.sql(dialect="postgres")))
            except Exception:
                select_pieces.append((idx, expr.raw_text))

    # Handle raw passthrough expressions.
    # Exclude bare column passthroughs (inner_column set, no agg_function,
    # raw_text is just the column name) — those are dimensions or measures
    # handled by the loops above.  Include everything else: opaque expressions,
    # complex aggregates, CASE/COALESCE/function expressions with inner_column.
    _names_already_emitted = (
        {d.name for d in bound_query.resolved_dimensions} | set(field_expr_by_name)
    )
    bare_occurrence_indices = {
        index for occurrences in _standalone_column_occurrences(bound_query).values()
        for index, _ in occurrences
    }
    passthrough_exprs: list[tuple[int, Any]] = []
    for idx, _e in enumerate(_se_list):
        if _e.classification != "passthrough":
            continue
        if not _e.inner_column or _e.agg_function:
            # Opaque passthrough or complex aggregate — always include
            passthrough_exprs.append((idx, _e))
        elif _e.inner_column and (
            _e.inner_column in _names_already_emitted or idx in emitted_positions
        ):
            # Has inner_column that was already emitted as a dimension or
            # measure — skip only if the raw_text is just the column name
            # or a simple alias of it (col AS alias).  Complex expressions
            # (CASE, COALESCE, CONCAT, SUBSTRING, etc.) must NOT be skipped
            # even when they have an alias — Bug-879.
            if idx not in bare_occurrence_indices:
                passthrough_exprs.append((idx, _e))
        else:
            passthrough_exprs.append((idx, _e))
    # The parser stores select-item raw text in PostgreSQL form.
    for idx, expr in passthrough_exprs:
        try:
            ast = sqlglot.parse_one(expr.raw_text, read="postgres")
            def _qualify(node):
                completed_sql = _completed_aggregate_value(node,completed_expression_by_name)
                if completed_sql is not None:
                    return completed_operand(completed_sql, node)
                # _get_phys_expr returns canonical Postgres, so its result is
                # always re-parsed as postgres regardless of the input dialect.
                if isinstance(node, exp.Column) and _get_phys_expr(node.name):
                    return sqlglot.parse_one(_get_phys_expr(node.name), read="postgres")
                return node
            select_pieces.append((idx, guard_query_divisions(ast).transform(_qualify).sql(dialect="postgres")))
        except SemanticBindingError:
            raise
        except Exception:
            select_pieces.append((idx, expr.raw_text))

    return select_pieces
