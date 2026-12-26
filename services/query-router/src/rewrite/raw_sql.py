"""Raw-route SQL construction for the query rewriter.

Builds a flat-row (ungrouped) SQL query against the model's source database.
Selected by the router for a BI-client SELECT with no GROUP BY: the caller
wants per-row data, not aggregated summaries.

Key differences from ``rewrite_for_source`` (source_sql.py):
  * No GROUP BY clause.
  * No aggregation wrappers (SUM/AVG/COUNT) around measure columns.
  * Every compiled JOIN uses the shared orientation-aware keyword so raw
    rows keep the model's declared population, as the source route does.
  * Disconnected tables (unreachable from fact via join graph) are not joined;
    their columns appear as schema-preserving ``CAST(NULL AS <type>)`` so the
    result column count and order stay stable for BI clients.
  * Time-variant measures and COUNT(*) emit typed NULLs (meaningless at row
    level).
  * Dialect translation via ``_transpile_to_dialect`` (Bug-5900): this module
    builds SQL internally in PostgreSQL-canonical form (``_qid``/``_qcol``
    always emit double-quoted identifiers), so the translation step must
    always READ as postgres regardless of the query's ``input_dialect`` — the
    latter only describes how the *user's original SQL* was authored, not how
    this internally-generated SQL is quoted.
"""
from __future__ import annotations

from shared.schemas.measure_kinds import is_calculated, is_time_variant
from shared.security.predicate_compiler import SecurityColumnOwner

from typing import Any, Sequence

import sqlglot
from sqlglot import exp

from shared.semantic.calculated_expression import (
    ExpressionValidationError,
    expand_safe_helpers,
    parse_expression,
)
from shared.semantic.graph_order import is_fact_table
from shared.semantic.join_keyword import is_orientation_declared
from shared.semantic.join_population_serving import (
    augment_required_table_ids,
    population_defining_join_rows,
)

from shared.connector_qualify import column_node, identifier_node, safe_ident
from shared.semantic.sql_nodes import fragment
from src.ir.logical_query import BoundQuery, SemanticBindingError, raw_query_statement


class RawRouteUnsupported(Exception):
    """The raw route cannot faithfully represent this query.

    Raised instead of producing SQL that drops predicates or columns; the
    router catches it and falls back to the source (passthrough) rewrite,
    which preserves the original WHERE verbatim.
    """
from src.rewrite.conditions import _render_where
from src.rewrite.dialect_resolution import _resolve_target_dialect
from src.rewrite.dialects import _dialect_to_connector, _transpile_to_dialect
from src.rewrite.joins import _build_joined_from_clause
from src.rewrite.source_dependencies import (
    _extract_raw_order_node,
    bind_order_clause,
)
from src.rewrite.table_resolution import (
    bind_selected_fact_group_graph,
    _load_model_graph,
    lookup_selected_table_occurrence,
)
from src.rewrite.source_select_pieces import _bind_calc_dimension
from src.rewrite.uda import _render_uda_expression


_PG_TYPE_MAP = {
    "int2": "SMALLINT",
    "int4": "INTEGER",
    "int8": "BIGINT",
    "float4": "REAL",
    "float8": "DOUBLE PRECISION",
    "numeric": "NUMERIC",
    "decimal": "NUMERIC",
    "bool": "BOOLEAN",
    "boolean": "BOOLEAN",
    "text": "TEXT",
    "varchar": "TEXT",
    "char": "TEXT",
    "date": "DATE",
    "time": "TIME",
    "timetz": "TIME",
    "timestamp": "TIMESTAMP",
    "timestamptz": "TIMESTAMP",
    "timestamp_tz": "TIMESTAMP",
    "datetime": "TIMESTAMP",
    "uuid": "TEXT",
    "json": "TEXT",
    "jsonb": "TEXT",
    "bigint": "BIGINT",
    "integer": "INTEGER",
    "smallint": "SMALLINT",
    "real": "REAL",
    "double precision": "DOUBLE PRECISION",
}


def _pg_null(data_type: str | None, alias: str) -> str:
    mapped = _PG_TYPE_MAP.get((data_type or "").lower().split("(")[0].strip(), "TEXT")
    # Bug-7023: the alias node escapes embedded double-quotes. The mapped type
    # keeps its written spelling (INTEGER, not sqlglot's INT).
    return exp.alias_(
        exp.Cast(this=exp.Null(), to=exp.DataType(this=exp.DataType.Type.USERDEFINED, kind=mapped)),
        identifier_node(alias, strip_existing=False),
    ).sql(dialect="postgres")


def _pg(node: exp.Expression) -> str:
    """The node as PostgreSQL SQL (Bug-5173: the raw route renders nodes once)."""
    return node.sql(dialect="postgres")


def _as_sql(expression: str, name: str) -> str:
    """``<expression> AS "name"``."""
    return _pg(exp.alias_(fragment(expression), identifier_node(name, strip_existing=False)))


def _paren_sql(expression: str) -> str:
    return _pg(exp.Paren(this=fragment(expression)))


def _in_requested_order(select_parts: list[str], bound_query: BoundQuery) -> list[str]:
    """Return ``select_parts`` in the caller's SELECT-list order.

    The builder emits dimensions first, then measures. On an explicit detail
    projection a plain measure binds as a per-row value (a dimension) while a
    time-variant or calculated one stays a measure, so a BI table load that
    lists columns in catalogue order came back reordered, and the JDBC gateway
    rightly refused rows whose column order differs from the described one.

    Resolve plain input columns to their built expressions, preserving output
    aliases and repeated projections. Otherwise the built order stands.
    """
    lq = bound_query.logical_query
    if getattr(lq, "select_star", False):
        return select_parts
    try:
        tree = raw_query_statement(lq)
    except sqlglot.errors.ParseError:
        return select_parts
    if not isinstance(tree, exp.Select):
        return select_parts
    requested: list[tuple[str, str | None]] = []
    for item in tree.expressions:
        column = item.this if isinstance(item, exp.Alias) else item
        if not isinstance(column, exp.Column):
            return select_parts
        requested.append((column.name.lower(), item.alias if isinstance(item, exp.Alias) else None))
    built: dict[str, tuple[str, exp.Expression]] = {}
    for part in select_parts:
        try:
            expression = sqlglot.parse_one(
                _pg(exp.Select(expressions=[fragment(part)])), read="postgres",
            ).expressions[0]
        except sqlglot.errors.ParseError:
            return select_parts
        key = expression.alias_or_name.lower()
        if key in built:
            return select_parts
        built[key] = (part, expression.this if isinstance(expression, exp.Alias) else expression)
    if {name for name, _ in requested} != set(built):
        return select_parts
    return [
        exp.alias_(built[name][1].copy(), identifier_node(alias, strip_existing=False)).sql(dialect="postgres")
        if alias is not None else built[name][0]
        for name, alias in requested
    ]


async def rewrite_for_raw(
    bound_query: BoundQuery,
    db: Any,
    *,
    target_dialect: str | None = None,
    security_column_owners: Sequence[SecurityColumnOwner] | None = None,
    source_tables: dict[Any, Any] | None = None,
) -> str:
    """Build an ungrouped SQL query for the raw route.

    Returns a flat-row query with declared orientation-aware JOINs, no
    aggregation, and typed-NULL placeholders for columns backed by unreachable
    tables or unsupported measure types.

    Bug-9914: ``security_column_owners`` is the compiled row-security owner
    metadata (``CompiledPredicate.security_column_owners``). When present, the
    relation that owns the security column is kept in the join plan even if no
    projected column references it -- the same rule ``rewrite_for_source``
    applies (Bug-9837) -- so ``_inject_security_where`` can bind the predicate
    to the owner scan. Without it a raw plan that did not happen to join the
    owner dimension was refused ``security_column_owner_not_scanned`` for a
    query the source route answers correctly.
    """
    if getattr(bound_query.logical_query, "has_unresolvable_where", False):
        raise RawRouteUnsupported("WHERE clause requires the source route")
    if getattr(bound_query.logical_query, "has_unresolvable_order", False):
        raise RawRouteUnsupported("Expression ORDER BY requires the source route")
    evidence = getattr(bound_query, "source_evidence", None) if source_tables is None else None
    if evidence is not None:
        evidence.rendered_source_tables = None
        evidence.rendered_sql = None
        evidence.rendered_dialect = None
        evidence.rendered_security_stage = None
    if source_tables is None:
        source_tables = {}
    if target_dialect is not None:
        _target_dialect = target_dialect
    elif db is not None:
        try:
            _target_dialect = await _resolve_target_dialect(db, bound_query.model.id)
        except Exception:
            _target_dialect = "postgres"
    else:
        _target_dialect = "postgres"

    # Bug-7023: use safe_ident (escapes embedded double-quotes) instead of
    # bare f'"{name}"' to prevent SQL injection via malicious identifiers.
    def _qid(name: str) -> str:
        return safe_ident(name)

    def _qcol(alias: str, col: str) -> str:
        return column_node(alias, col, strip_existing=False).sql(dialect="postgres")

    col_ids: set = set()
    uda_ids: set = set()
    dimensions_by_name = dict(
        getattr(bound_query, "resolved_dimensions_by_name", {}) or {}
    )
    if not dimensions_by_name:
        dimensions_by_name = {
            dim.name: dim for dim in bound_query.resolved_dimensions
        }

    for dim in bound_query.resolved_dimensions:
        sc = getattr(dim, "source_column_id", None)
        if sc:
            col_ids.add(sc)
        ua = getattr(dim, "user_defined_attribute_id", None)
        if ua:
            uda_ids.add(ua)

    for meas in bound_query.resolved_measures:
        sc = getattr(meas, "source_column_id", None)
        if sc:
            col_ids.add(sc)
        ua = getattr(meas, "user_defined_attribute_id", None)
        if ua:
            uda_ids.add(ua)

    # WHERE/ORDER BY-only dimensions are part of the physical request even
    # when the binder did not include them in the projected lists. Load their
    # source leaves before the graph binding seam so inherited canonical
    # references can resolve to the selected physical occurrence.
    filter_dim_names = {
        getattr(f, "dimension_name", None)
        for f in bound_query.resolved_filters
    }
    filter_dim_names.discard(None)
    has_order = bool(
        getattr(bound_query.logical_query, "order_by", None)
        or getattr(bound_query.logical_query, "has_unresolvable_order", False)
    )
    resolved_order = getattr(bound_query, "resolved_order", None) if has_order else None
    order_col_names = (
        set(resolved_order.dimensions)
        if resolved_order is not None
        else {
            name
            for name, _direction in getattr(
                bound_query.logical_query, "order_by", None
            ) or []
        }
    )
    request_dimensions = list(bound_query.resolved_dimensions)
    request_dimensions.extend(
        dimension
        for name in filter_dim_names | order_col_names
        if (dimension := dimensions_by_name.get(name)) is not None
    )
    for dimension in request_dimensions:
        source_column_id = getattr(dimension, "source_column_id", None)
        if source_column_id:
            col_ids.add(source_column_id)
        uda_id = getattr(dimension, "user_defined_attribute_id", None)
        if uda_id:
            uda_ids.add(uda_id)

    # Calculated dimensions can depend on a table without carrying a direct
    # source column. Keep that table-only dependency in the binding request so
    # a selected alias can supply the physical owner before required-table
    # resolution.
    calc_expression_table_ids = {
        table_id
        for dimension in request_dimensions
        for table_id in (getattr(dimension, "calc_expression_tables", None) or [])
    }

    # Bug-7766 (R2 Codex Finding 1): a calculated measure references base
    # measures BY NAME in its expression, but the binder only puts EXPLICITLY
    # selected fields in ``resolved_measures`` — it does NOT add the base
    # measures referenced inside a selected calc measure. So a calc measure
    # selected ALONE (e.g. ``SELECT total_value`` where ``total_value =
    # measure("price") * measure("qty")`` and neither base is co-selected) has
    # references that are absent from ``resolved_measures``. The non-raw
    # ``_build_source_sql`` path loads those referenced base measures from the
    # DB (source_sql.py Phase 4A) so they resolve; the raw route did not, so
    # the reference lookup missed and the whole calc rendered as a silent NULL
    # (pre-7766) or — after the 7766 fail-loud — raised on a VALID query.
    #
    # This dependency load MUST run BEFORE ``_load_model_graph`` (R3 Codex
    # Finding 3): the dependency measures may be UDA-backed, and on a cache
    # HIT ``_load_model_graph`` only refills UDAs whose ids are passed in via
    # ``uda_ids``. Discovering the dependency UDA ids AFTER the graph load
    # would leave a newly-deployed dependency UDA absent from ``uda_by_id`` on
    # a cache hit -> spurious "UDA not found" on a VALID query. So: load the
    # dependency Measure rows first, fold their UDA ids into ``uda_ids``, THEN
    # load the graph. ``__row_count`` is a SYNTHETIC sentinel with no persisted
    # Measure row (R3 Codex Finding 2) — exclude it from the DB dependency
    # query; the renderer handles it (typed NULL) via its own branch, which
    # must be reachable without a map entry. (A ``count_star``-typed measure IS
    # persisted and loads normally; only ``__row_count`` lacks a row.)
    from src.semantic.snapshot_resolver import resolve_calculated_measure_inputs

    _, calc_ref_measures_by_name = await resolve_calculated_measure_inputs(
        bound_query.model, db, bound_query.resolved_measures,
        deployed_shape=getattr(bound_query, "deployed_shape", None),
    )
    for measure in calc_ref_measures_by_name.values():
        if getattr(measure, "source_column_id", None):
            col_ids.add(measure.source_column_id)
        if getattr(measure, "user_defined_attribute_id", None):
            uda_ids.add(measure.user_defined_attribute_id)

    tables_by_id, joins, columns_by_id, uda_by_id = await _load_model_graph(
        bound_query, db, uda_ids,
    )
    model_tables_by_id = tables_by_id

    (
        fact_group_table_ids,
        _fact_group_anchor,
        joins,
        tables_by_id,
        columns_by_id,
        selected_table_occurrences,
    ) = bind_selected_fact_group_graph(
        bound_query,
        tables_by_id,
        joins,
        columns_by_id,
        referenced_column_ids=col_ids,
        referenced_table_ids=calc_expression_table_ids,
        referenced_uda_ids=uda_ids,
        uda_by_id=uda_by_id,
    )

    def _selected_owner_id(table_id: Any) -> Any:
        owner = lookup_selected_table_occurrence(
            table_id,
            tables_by_id,
            selected_table_occurrences,
        )
        return getattr(owner, "id", table_id) if owner is not None else table_id

    required_table_ids: set = set()
    table_id_for_field: dict[str, Any] = {}

    for dim in bound_query.resolved_dimensions:
        sc_id = getattr(dim, "source_column_id", None)
        mc = columns_by_id.get(sc_id) if sc_id else None
        if mc:
            required_table_ids.add(mc.model_table_id)
            table_id_for_field[dim.name] = mc.model_table_id
        elif getattr(dim, "user_defined_attribute_id", None):
            uda = uda_by_id.get(dim.user_defined_attribute_id)
            # Bug-6121 (F-006-01): the ORM attribute on UserDefinedAttribute
            # is ``table_id``, not ``model_table_id``.  The wrong name made
            # getattr always return None, so every UDA-backed dimension fell
            # through to the typed-NULL path — silent NULL for every row.
            if uda and getattr(uda, "table_id", None):
                owner_id = _selected_owner_id(uda.table_id)
                required_table_ids.add(owner_id)
                table_id_for_field[dim.name] = owner_id

    # ORDER BY/WHERE-only dimensions are not necessarily projected. Their
    # physical owners still must be present in the raw join plan or an order
    # key could be silently treated as unresolved after the selected alias is
    # bound.
    for dim in request_dimensions:
        sc_id = getattr(dim, "source_column_id", None)
        mc = columns_by_id.get(sc_id) if sc_id else None
        if mc:
            required_table_ids.add(mc.model_table_id)
            table_id_for_field.setdefault(dim.name, mc.model_table_id)
            continue
        uda_id = getattr(dim, "user_defined_attribute_id", None)
        uda = uda_by_id.get(uda_id) if uda_id else None
        if uda and getattr(uda, "table_id", None):
            owner_id = _selected_owner_id(uda.table_id)
            required_table_ids.add(owner_id)
            table_id_for_field.setdefault(dim.name, owner_id)

    for meas in bound_query.resolved_measures:
        sc_id = getattr(meas, "source_column_id", None)
        mc = columns_by_id.get(sc_id) if sc_id else None
        if mc:
            required_table_ids.add(mc.model_table_id)
            table_id_for_field[meas.name] = mc.model_table_id
        elif getattr(meas, "user_defined_attribute_id", None):
            # Bug-6121-B: symmetric with the dimension UDA branch above —
            # a UDA-backed measure whose UDA lives on a non-base table must
            # register that table so it gets joined; without this, the
            # measure renders with a table alias absent from FROM (SQL error).
            uda = uda_by_id.get(meas.user_defined_attribute_id)
            if uda and getattr(uda, "table_id", None):
                owner_id = _selected_owner_id(uda.table_id)
                required_table_ids.add(owner_id)
                table_id_for_field[meas.name] = owner_id

    # Bug-7766 (R2 Codex Finding 1): register the tables that back calc-
    # referenced base measures (loaded above but absent from resolved_measures)
    # so the join planner reaches them. Without this a calc measure selected
    # alone would find its referenced columns on tables that were never added
    # to required_table_ids -> unreachable -> the calc renders as a typed NULL
    # even though the columns exist. Mirrors the non-raw path, where the loaded
    # referenced measures' source columns / UDAs drive join planning in the
    # same pass as regular measures.
    for _ref_meas in calc_ref_measures_by_name.values():
        _sc_id = getattr(_ref_meas, "source_column_id", None)
        _mc = columns_by_id.get(_sc_id) if _sc_id else None
        if _mc:
            required_table_ids.add(_mc.model_table_id)
        else:
            _uda_id = getattr(_ref_meas, "user_defined_attribute_id", None)
            _uda = uda_by_id.get(_uda_id) if _uda_id else None
            if _uda and getattr(_uda, "table_id", None):
                required_table_ids.add(_selected_owner_id(_uda.table_id))

    # A calculated dimension may carry only table lineage. Resolve those
    # owners through the selected occurrence map before choosing the base.
    for dimension in request_dimensions:
        for table_id in (getattr(dimension, "calc_expression_tables", None) or []):
            required_table_ids.add(_selected_owner_id(table_id))

    # Bug-5880: filters may reference model fields that are not in the SELECT
    # list (WHERE-only predicates). Resolve them against the full model
    # dimension map so their tables are joined and the predicate is rendered —
    # a dropped filter returns unfiltered rows and only the downstream
    # security audit catches it (fail-closed, but with an opaque error).
    filter_only_columns: dict[str, Any] = {}
    for f in bound_query.resolved_filters:
        fname = getattr(f, "dimension_name", None)
        if not fname or fname in table_id_for_field:
            continue
        fdim = dimensions_by_name.get(fname)
        sc_id = getattr(fdim, "source_column_id", None) if fdim else None
        mc = columns_by_id.get(sc_id) if sc_id else None
        if mc:
            required_table_ids.add(mc.model_table_id)
            table_id_for_field[fname] = mc.model_table_id
            filter_only_columns[fname] = mc

    # The selected FactGroup is a hard source scope. An inherited canonical
    # reference left outside it (for example, two selected aliases with no
    # canonical occurrence) must fail before base-table fallback can silently
    # turn the field into a typed NULL or omit it.
    if fact_group_table_ids is not None:
        selected_text = {str(table_id) for table_id in fact_group_table_ids}
        outside_group = {
            table_id
            for table_id in required_table_ids
            if str(table_id) not in selected_text
        }
        if outside_group:
            raise RawRouteUnsupported(
                "raw source route cannot bind every requested source table "
                "inside the selected fact group"
            )

    # Keep all selected physical Join endpoint columns while removing
    # unselected canonical rows from bare-name/calculated-expression scans.
    # The overlay retains canonical ids long enough for the required-table
    # guard above to reject an ambiguous inherited reference.
    scoped_table_tokens = {str(table_id) for table_id in tables_by_id}
    columns_by_id = {
        column_id: column
        for column_id, column in columns_by_id.items()
        if str(getattr(column, "model_table_id", None)) in scoped_table_tokens
    }

    # Bug-7016: prefer a fact table that the query actually references
    # (in ``required_table_ids``). On multi-fact models the old code picked
    # the first ``table_type="fact"`` unconditionally, which could select a
    # fact table whose columns are not queried — producing CAST(NULL) for
    # every requested column and the wrong fact's cardinality (silent wrong
    # data). Resolution order:
    #   1. Fact table in required_table_ids (best: queried fact).
    #   2. Any fact table (single-fact model fallback).
    #   3. Any table in required_table_ids (no fact table in model).
    #   4. Any table at all (last resort).
    # Deterministic tie-breaking (sorted by table id) prevents order-
    # dependent behaviour from dict iteration.
    base_table = None
    _sorted_tables = sorted(tables_by_id.items(), key=lambda kv: str(kv[0]))
    # Pass 1: fact table in required_table_ids.
    for tid, t in _sorted_tables:
        if is_fact_table(t) and tid in required_table_ids:
            base_table = t
            break
    # Pass 2: any fact table.
    if base_table is None:
        for tid, t in _sorted_tables:
            if is_fact_table(t):
                base_table = t
                break
    # Pass 3: any required table.
    if base_table is None:
        for tid, t in _sorted_tables:
            if tid in required_table_ids:
                base_table = t
                break
    # Pass 4: any table.
    if base_table is None and tables_by_id:
        base_table = _sorted_tables[0][1]
    if base_table is None:
        raise SemanticBindingError("No tables found in model for raw route")

    base_table_id = base_table.id

    # Bug-9914: keep the row-security owner relation(s) in the raw join plan.
    # The owner resolver is shared with the source rewriter so both routes
    # require the same proven owner; an owner that cannot be resolved uniquely
    # in this graph, or that the base can reach only across a many side
    # (Bug-9930: another fact through a conformed dimension, which would
    # repeat every queried row), hands the query back to the source route
    # (fail closed there), never a bare predicate against the wrong scan.
    # F-R2-02: owners are added AFTER the Bug-7016 base selection above so
    # an owner fact can never take the FROM position from the queried fact.
    security_owner_table_ids: set = set()
    if security_column_owners:
        from src.rewrite.source_sql import _resolve_security_owner_table_ids

        try:
            security_owner_table_ids = _resolve_security_owner_table_ids(
                security_column_owners, tables_by_id,
                joins=joins, base_table_id=base_table_id,
                columns_by_id=columns_by_id,
            )
        except SemanticBindingError as exc:
            raise RawRouteUnsupported(
                f"raw source route cannot bind the row-security owner: {exc}"
            ) from exc
        required_table_ids |= security_owner_table_ids

    # Bug-8615 / G3: raw/source row serving must not drop a deployed
    # population-defining edge merely because no projected column names its
    # far table.  Use the shared closure and refuse malformed graph data.
    population_required = augment_required_table_ids(
        required_table_ids,
        joins,
        table_ids=tables_by_id,
    )
    if population_required is None:
        raise RawRouteUnsupported(
            "raw source route cannot classify a population-defining join"
        )
    population_rows = population_defining_join_rows(joins)
    if population_rows is None:
        raise RawRouteUnsupported(
            "raw source route cannot classify a population-defining join"
        )
    # Raw serving can preserve the mandatory population only when the
    # modeller's orientation is declared.  A legacy/cardinality/unknown token
    # has no preserved side to prove; fail closed to the ordinary source route
    # rather than silently rendering it as the historical LEFT JOIN.
    if any(
        not is_orientation_declared(getattr(row, "join_type", None))
        for row in population_rows
    ):
        raise RawRouteUnsupported(
            "raw source route cannot prove the orientation of a "
            "population-defining join"
        )

    alias_by_table_id = {
        tid: getattr(table, "alias", None) or table.name
        for tid, table in tables_by_id.items()
    }
    drill_detail_rows = getattr(bound_query.logical_query, "drill_detail_rows", False)
    selected_joins: list[Any] = []
    rendered_tables: dict[Any, Any] = {}
    from_clause = _build_joined_from_clause(
        base_table_id=base_table_id, required_table_ids=population_required,
        joins=joins, tables_by_id=tables_by_id, columns_by_id=columns_by_id,
        alias_by_table_id=alias_by_table_id,
        preferred_join_ids=getattr(bound_query.logical_query, "drill_join_path_ids", None),
        selected_joins=selected_joins, source_tables=rendered_tables,
        allow_disconnected=not drill_detail_rows,
    )

    if drill_detail_rows:
        # A leaf drill promises one contributing value per row.
        from src.drill.semantic_builder import DrillSemanticError, validate_drill_join_tree

        if from_clause is None:
            raise DrillSemanticError(
                "DRILL_DIMENSION_MULTIPLIES_MEASURE",
                "The selected drill-through joins cannot connect its contributing value rows.",
            )
        validate_drill_join_tree(
            [*bound_query.resolved_measures, *(
                dimension for dimension in bound_query.resolved_dimensions
                if getattr(dimension, "is_measure_as_dimension", False)
            )], columns_by_id, uda_by_id, base_table_id, selected_joins,
        )

    if from_clause is None:
        raise RawRouteUnsupported("raw source route cannot render the selected joins")

    reachable = set(rendered_tables)
    reachable_aliases = {
        table_id: alias for table_id, alias in alias_by_table_id.items() if table_id in reachable
    }

    def _bind_calc(dimension: Any, aliases: dict) -> str:
        return _bind_calc_dimension(
            dimension, columns_by_id, aliases,
            model_tables_by_id=model_tables_by_id, tables_by_id=tables_by_id,
            selected_table_occurrences=selected_table_occurrences,
        )[0]

    unreachable_table_ids = population_required - reachable
    if security_owner_table_ids & unreachable_table_ids:
        raise RawRouteUnsupported(
            "raw source route cannot join the relation that owns the "
            "row-security column"
        )
    if any(row not in selected_joins for row in population_rows):
        raise RawRouteUnsupported(
            "raw source route cannot reach every population-defining join"
        )

    select_parts: list[str] = []

    for dim in bound_query.resolved_dimensions:
        tid = table_id_for_field.get(dim.name)
        if tid and tid in unreachable_table_ids:
            sc_id = getattr(dim, "source_column_id", None)
            mc = columns_by_id.get(sc_id) if sc_id else None
            dt = getattr(mc, "data_type", None) if mc else None
            select_parts.append(_pg_null(dt, dim.name))
            continue

        if getattr(dim, "calc_expression", None):
            # One binding owner for every route: a qualified reference reads
            # its own table and an ambiguous one is refused.
            try:
                select_parts.append(_as_sql(_bind_calc(dim, reachable_aliases), dim.name))
            except SemanticBindingError:
                # Refuse a definition that cannot be bound at all; one bound
                # to a table this route could not join is a typed NULL, like
                # every other field of that table.
                _bind_calc(dim, alias_by_table_id)
                select_parts.append(_pg_null(None, dim.name))
            continue

        uda_id = getattr(dim, "user_defined_attribute_id", None)
        if uda_id:
            uda = uda_by_id.get(uda_id)
            if uda is None:
                # Bug-7024: the UDA definition is missing/orphaned — fail loud.
                raise SemanticBindingError(
                    f"Cannot resolve UDA for dimension {dim.name!r}: "
                    f"user_defined_attribute_id {uda_id!r} not found in model."
                )
            owner_id = _selected_owner_id(getattr(uda, "table_id", None))
            if owner_id in reachable:
                alias = alias_by_table_id.get(owner_id, "")
                try:
                    rendered = _render_uda_expression(
                        expression=uda.expression,
                        table_alias=alias,
                        target_dialect="postgres",
                    )
                    select_parts.append(_as_sql(_paren_sql(rendered), dim.name))
                    continue
                except Exception as exc:
                    # Bug-7024: a reachable UDA expression that fails to
                    # render is an invalid object — fail loud rather than
                    # silently emitting NULL (which hides data corruption).
                    raise SemanticBindingError(
                        f"Cannot render UDA expression for dimension "
                        f"{dim.name!r}: {exc}"
                    ) from exc
            # UDA table is unreachable — typed NULL is the correct stable-
            # column-count behaviour for disconnected tables.
            select_parts.append(_pg_null(
                getattr(uda, "output_data_type", None),
                dim.name,
            ))
            continue

        sc_id = getattr(dim, "source_column_id", None)
        mc = columns_by_id.get(sc_id) if sc_id else None
        if mc:
            alias = alias_by_table_id.get(mc.model_table_id, "")
            select_parts.append(_as_sql(_qcol(alias, mc.column_name), dim.name))
        else:
            # Bug-7024: a dimension with no source column, no calc
            # expression, and no UDA is an invalid model object — fail loud.
            raise SemanticBindingError(
                f"Cannot resolve dimension {dim.name!r} to a physical "
                f"column in raw route: no source column, calculated "
                f"expression, or user-defined attribute mapping was found."
            )

    for meas in bound_query.resolved_measures:
        mt = getattr(meas, "measure_type", "standard")
        mname = meas.name

        if is_time_variant(meas):
            sc_id = getattr(meas, "source_column_id", None)
            mc = columns_by_id.get(sc_id) if sc_id else None
            dt = getattr(mc, "data_type", None) if mc else None
            select_parts.append(_pg_null(dt or "NUMERIC", mname))
            continue

        if mname == "__row_count" or mt == "count_star":
            select_parts.append(_pg_null("BIGINT", mname))
            continue

        if is_calculated(meas):
            rendered = _render_calc_measure_raw(
                meas, bound_query, columns_by_id, alias_by_table_id,
                tables_by_id, uda_by_id, reachable,
                calc_ref_measures_by_name=calc_ref_measures_by_name,
                selected_table_occurrences=selected_table_occurrences,
            )
            select_parts.append(_as_sql(rendered, mname))
            continue

        tid = table_id_for_field.get(mname)
        if tid and tid in unreachable_table_ids:
            sc_id = getattr(meas, "source_column_id", None)
            mc = columns_by_id.get(sc_id) if sc_id else None
            dt = getattr(mc, "data_type", None) if mc else None
            select_parts.append(_pg_null(dt or "NUMERIC", mname))
            continue

        uda_id = getattr(meas, "user_defined_attribute_id", None)
        if uda_id:
            uda = uda_by_id.get(uda_id)
            if uda is None:
                # Bug-7024: the UDA definition is missing/orphaned — fail loud.
                raise SemanticBindingError(
                    f"Cannot resolve UDA for measure {mname!r}: "
                    f"user_defined_attribute_id {uda_id!r} not found in model."
                )
            owner_id = _selected_owner_id(getattr(uda, "table_id", None))
            if owner_id in reachable:
                alias = alias_by_table_id.get(owner_id, "")
                try:
                    rendered = _render_uda_expression(
                        expression=uda.expression,
                        table_alias=alias,
                        target_dialect="postgres",
                    )
                    select_parts.append(_as_sql(_paren_sql(rendered), mname))
                    continue
                except Exception as exc:
                    # Bug-7024: a reachable UDA expression that fails to
                    # render is an invalid object — fail loud rather than
                    # silently emitting NULL (which hides data corruption).
                    raise SemanticBindingError(
                        f"Cannot render UDA expression for measure "
                        f"{mname!r}: {exc}"
                    ) from exc
            # UDA table is unreachable — typed NULL for stable column count.
            select_parts.append(_pg_null(
                getattr(uda, "output_data_type", None),
                mname,
            ))
            continue

        sc_id = getattr(meas, "source_column_id", None)
        mc = columns_by_id.get(sc_id) if sc_id else None
        if mc:
            alias = alias_by_table_id.get(mc.model_table_id, "")
            select_parts.append(_as_sql(_qcol(alias, mc.column_name), mname))
        else:
            # Bug-7024: a standard measure with no source column and no UDA
            # is an invalid model object — fail loud.
            raise SemanticBindingError(
                f"Cannot resolve measure {mname!r} to a physical column "
                f"in raw route: no source column or user-defined attribute "
                f"mapping was found."
            )

    if not select_parts:
        raise SemanticBindingError(
            "Cannot build raw query: no columns could be rendered"
        )

    select_parts = _in_requested_order(select_parts, bound_query)
    sql = _pg(exp.Select(expressions=[fragment(part) for part in select_parts]).from_(
        exp.Table(this=fragment(from_clause)),
    ))

    if bound_query.resolved_filters:
        field_expr_by_name: dict[str, str] = {}
        # Bug-6123: carry the source column type per filter field so the raw
        # route's WHERE applies the same numeric-literal typing as the general
        # path (a numeric value against an INT/NUMERIC column must render as a
        # bare token, not a quoted string, or it mis-compares on a strictly
        # typed connector). Built in lockstep with field_expr_by_name.
        col_type_by_name: dict[str, str] = {}
        for dim in bound_query.resolved_dimensions:
            sc_id = getattr(dim, "source_column_id", None)
            mc = columns_by_id.get(sc_id) if sc_id else None
            if mc and mc.model_table_id in reachable:
                alias = alias_by_table_id.get(mc.model_table_id, "")
                field_expr_by_name[dim.name] = _qcol(alias, mc.column_name)
                if getattr(mc, "data_type", None) is not None:
                    col_type_by_name[dim.name] = mc.data_type
        for dim in request_dimensions:
            sc_id = getattr(dim, "source_column_id", None)
            mc = columns_by_id.get(sc_id) if sc_id else None
            if mc and mc.model_table_id in reachable:
                alias = alias_by_table_id.get(mc.model_table_id, "")
                field_expr_by_name.setdefault(
                    dim.name, _qcol(alias, mc.column_name)
                )
                if getattr(mc, "data_type", None) is not None:
                    col_type_by_name.setdefault(dim.name, mc.data_type)
        for meas in bound_query.resolved_measures:
            sc_id = getattr(meas, "source_column_id", None)
            mc = columns_by_id.get(sc_id) if sc_id else None
            if mc and mc.model_table_id in reachable:
                alias = alias_by_table_id.get(mc.model_table_id, "")
                field_expr_by_name.setdefault(
                    meas.name, _qcol(alias, mc.column_name)
                )
                if getattr(mc, "data_type", None) is not None:
                    col_type_by_name.setdefault(meas.name, mc.data_type)
        for fname, mc in filter_only_columns.items():
            if mc.model_table_id in reachable:
                alias = alias_by_table_id.get(mc.model_table_id, "")
                field_expr_by_name.setdefault(fname, _qcol(alias, mc.column_name))
                if getattr(mc, "data_type", None) is not None:
                    col_type_by_name.setdefault(fname, mc.data_type)
        unrenderable = [
            f.dimension_name for f in bound_query.resolved_filters
            if f.dimension_name not in field_expr_by_name
        ]
        if unrenderable:
            # Bug-5880: never drop a filter silently — unfiltered detail rows
            # are a data-exposure bug the security audit would only catch with
            # an opaque fail-closed error. Hand the query back to the source
            # rewrite, which resolves hidden/persona-scoped filter fields.
            raise RawRouteUnsupported(
                "filter(s) "
                f"{', '.join(repr(n) for n in sorted(set(unrenderable)))} "
                "could not be resolved to a reachable source column"
            )
        where_str = _render_where(
            list(bound_query.resolved_filters),
            field_expr_by_name,
            col_type_by_name=col_type_by_name,
            like_target_connector=_dialect_to_connector(_target_dialect),
            # Bug-7918: ``col_type_by_name`` holds ``ModelColumn.data_type``,
            # the source's own spelling — tz-awareness needs the source dialect.
            source_connector=_dialect_to_connector(_target_dialect),
        )
        sql = " ".join([sql, _pg(exp.Where(this=fragment(where_str)))])

    if bound_query.logical_query.order_by:
        # Bug-7025: ORDER BY items may reference semantic fields that are
        # NOT in the SELECT projection (ORDER BY-only fields recognised by
        # dialect_resolution).  Resolve each key through the same
        # dimension/measure physical map used for WHERE. A written bare output
        # alias takes PostgreSQL precedence; qualified input references and
        # ordinals keep their input meaning (Bug-11902).
        _ob_phys: dict[str, str] = {}
        for dim in bound_query.resolved_dimensions:
            sc_id = getattr(dim, "source_column_id", None)
            mc = columns_by_id.get(sc_id) if sc_id else None
            if mc and mc.model_table_id in reachable:
                alias = alias_by_table_id.get(mc.model_table_id, "")
                _ob_phys.setdefault(dim.name, _qcol(alias, mc.column_name))
        for dim in request_dimensions:
            sc_id = getattr(dim, "source_column_id", None)
            mc = columns_by_id.get(sc_id) if sc_id else None
            if mc and mc.model_table_id in reachable:
                alias = alias_by_table_id.get(mc.model_table_id, "")
                _ob_phys.setdefault(dim.name, _qcol(alias, mc.column_name))
        for meas in bound_query.resolved_measures:
            sc_id = getattr(meas, "source_column_id", None)
            mc = columns_by_id.get(sc_id) if sc_id else None
            if mc and mc.model_table_id in reachable:
                alias = alias_by_table_id.get(mc.model_table_id, "")
                _ob_phys.setdefault(meas.name, _qcol(alias, mc.column_name))
        for fname, mc in filter_only_columns.items():
            if mc.model_table_id in reachable:
                alias = alias_by_table_id.get(mc.model_table_id, "")
                _ob_phys.setdefault(fname, _qcol(alias, mc.column_name))

        _projected_aliases = {
            item.alias_or_name
            for item in sqlglot.parse_one(sql, read="postgres").expressions
        }
        _written_order = _extract_raw_order_node(bound_query.logical_query)
        _order_targets = (
            resolved_order.order_by_targets
            if resolved_order is not None
            and len(resolved_order.order_by_targets) == len(bound_query.logical_query.order_by)
            else bind_order_clause(
                bound_query.logical_query,
                bound_query.resolved_dimensions,
                raw_order=_written_order,
            ).order_by_targets
        )

        ob_parts = []
        for index, (col_name, direction) in enumerate(bound_query.logical_query.order_by):
            target = _order_targets[index] if index < len(_order_targets) else None
            output_alias = target.name if target is not None and target.kind == "output_alias" else None
            resolved_name = (
                target.name
                if target is not None and target.kind in ("dimension", "measure")
                else col_name
            )
            if output_alias in _projected_aliases:
                ob_parts.append(f'{_qid(output_alias)} {direction}')
            elif resolved_name in _ob_phys:
                ob_parts.append(f'{_ob_phys[resolved_name]} {direction}')
            elif col_name in _projected_aliases:
                ob_parts.append(f'{_qid(col_name)} {direction}')
            else:
                raise RawRouteUnsupported(
                    f"ORDER BY field {col_name!r} could not be resolved "
                    "to a physical column in the raw route"
                )
        # Each sort item keeps the direction as the query wrote it.
        sql = " ".join([sql, _pg(exp.Order(expressions=[fragment(part) for part in ob_parts]))])

    if bound_query.logical_query.limit is not None:
        sql = " ".join([sql, _pg(exp.Limit(expression=exp.Literal.number(int(bound_query.logical_query.limit))))])
    if bound_query.logical_query.offset is not None:
        sql = " ".join([sql, _pg(exp.Offset(expression=exp.Literal.number(int(bound_query.logical_query.offset))))])

    # Bug-5900: this SQL was constructed above entirely in PostgreSQL-canonical
    # form (``_qid``/``_qcol`` always emit double-quoted identifiers). It is
    # NOT the user's originally-authored SQL, so the translation read-side
    # must always be "postgres" — reading it as the query's ``input_dialect``
    # (e.g. bigquery/spark) made sqlglot treat "table"."column" as a string
    # literal instead of an identifier, corrupting non-Postgres raw-route
    # output. ``_transpile_to_dialect`` always reads postgres and writes the
    # resolved target dialect, matching every other rewrite path's contract.
    from src.rewrite.table_resolution import source_type_schema

    rendered = _transpile_to_dialect(
        sql, _target_dialect, schema=source_type_schema(tables_by_id, columns_by_id),
    )
    source_tables.update(rendered_tables)
    if evidence is not None:
        from src.rewrite.source_graph import _rendered_join_ids

        evidence.join_ids = _rendered_join_ids(selected_joins)
        evidence.rendered_source_tables = dict(source_tables)
        evidence.rendered_sql = rendered
        evidence.rendered_dialect = target_dialect
        evidence.rendered_security_stage = "pre_injection"
    return rendered


def _render_calc_measure_raw(
    meas: Any,
    bound_query: BoundQuery,
    columns_by_id: dict,
    alias_by_table_id: dict,
    tables_by_id: dict,
    uda_by_id: dict,
    reachable: set,
    *,
    calc_ref_measures_by_name: dict | None = None,
    selected_table_occurrences: dict | None = None,
    _stack: tuple[str, ...] = (),
) -> str:
    """Render a calculated measure for raw mode.

    Walks the expression tree and substitutes measure() references with
    their physical column expressions. If any referenced measure is
    unreachable or itself a time-variant/count-star, emits a typed NULL.

    Bug-7766: an INVALID calc-measure object — an expression that will not
    parse, or a reference to a measure that is not in the model, or a base
    measure with no source-column mapping at all — is model corruption, not a
    disconnected/meaningless-at-row-level value.  Mirror the Bug-7024 fail-loud
    contract the standard dimension/measure branches in this module (and the
    non-raw ``_build_source_sql`` calc path) already enforce: raise
    ``SemanticBindingError`` rather than emitting a silent typed NULL that hides
    the corruption.  The legitimately-NULL cases are preserved untouched:
    variant references and ``__row_count`` (meaningless per row), and a
    reference whose physical column exists but lives on an UNREACHABLE table
    (stable-column-count policy for disconnected tables).

    Bug-7766 (R2 Codex Finding 1): ``calc_ref_measures_by_name`` carries base
    measures referenced by the calc expression that are NOT in
    ``resolved_measures`` (the binder only resolves EXPLICITLY selected fields).
    It is merged with ``resolved_measures`` so a calc measure selected alone
    resolves its references — mirroring the non-raw path's Phase-4A load. Only
    a reference absent from BOTH is a genuine unknown-measure object (fail loud).
    """
    if getattr(meas, "name", None) in _stack:
        raise SemanticBindingError(
            "Calculated measures reference each other in a cycle: "
            + " -> ".join((*_stack, str(getattr(meas, "name", ""))))
        )
    expression = getattr(meas, "expression", None) or ""
    try:
        parsed = parse_expression(expression)
    except ExpressionValidationError as exc:
        # Bug-7766: an unparseable calc expression is an invalid object —
        # fail loud instead of a silent typed NULL (was Bug-7024-F7).
        raise SemanticBindingError(
            f"Cannot render calculated measure {meas.name!r} in raw route: "
            f"its expression failed to parse: {exc}"
        ) from exc

    if not parsed.references:
        return _pg_null(None, meas.name).rsplit(" AS ", 1)[0]

    # Merge DB-loaded referenced base measures UNDER resolved_measures (selected
    # measures win on a name collision, matching the non-raw path).
    resolved_by_name = dict(calc_ref_measures_by_name or {})
    resolved_by_name.update({m.name: m for m in bound_query.resolved_measures})
    substitutions: dict[str, str] = {}

    for ref in parsed.references:
        # R3 Codex Finding 2: ``__row_count`` (COUNT(*)) is a SYNTHETIC
        # sentinel with no persisted Measure row, so it is never present in
        # resolved_by_name (neither the binder nor the DB dependency load
        # produce it). It is meaningless per row -> typed NULL. This check MUST
        # precede the unknown-measure raise below, or a calc selected alone that
        # references ``__row_count`` would be mis-classified as an invalid
        # object and raise on a VALID query.
        if ref.name == "__row_count":
            return _pg_null("BIGINT", meas.name).rsplit(" AS ", 1)[0]

        ref_meas = resolved_by_name.get(ref.name)
        if ref_meas is None:
            # Bug-7766: the calc references a measure that is not in the
            # resolved model — an invalid object. Fail loud (mirrors the
            # non-raw path's "references unknown measure" SemanticBindingError).
            raise SemanticBindingError(
                f"Cannot render calculated measure {meas.name!r} in raw route: "
                f"it references unknown measure {ref.name!r}."
            )

        if is_calculated(ref_meas):
            substitutions[ref.placeholder] = _render_calc_measure_raw(
                ref_meas, bound_query, columns_by_id, alias_by_table_id,
                tables_by_id, uda_by_id, reachable,
                calc_ref_measures_by_name=resolved_by_name,
                selected_table_occurrences=selected_table_occurrences,
                _stack=(*_stack, str(meas.name)),
            )
            continue
        if is_time_variant(ref_meas):
            return _pg_null("NUMERIC", meas.name).rsplit(" AS ", 1)[0]
        if ref_meas.name == "__row_count":
            return _pg_null("BIGINT", meas.name).rsplit(" AS ", 1)[0]

        sc_id = getattr(ref_meas, "source_column_id", None)
        mc = columns_by_id.get(sc_id) if sc_id else None
        if mc is not None:
            if mc.model_table_id in reachable:
                alias = alias_by_table_id.get(mc.model_table_id, "")
                substitutions[ref.placeholder] = (
                    f'{safe_ident(alias)}.{safe_ident(mc.column_name)}'
                )
                continue
            # Physical column exists but its table is unreachable from the fact
            # via the join graph — a disconnected table. Typed NULL is the
            # correct stable-column-count behaviour (NOT an invalid object).
            return _pg_null("NUMERIC", meas.name).rsplit(" AS ", 1)[0]

        # Bug-7766 (R1 Finding 1): a referenced base measure with no
        # source_column_id may still be UDA-backed — mirror the non-raw
        # ``_phys_for_measure`` contract (source_sql.py), which resolves the
        # source column FIRST and falls back to the user_defined_attribute
        # expression, only failing when BOTH are absent. Without this arm a
        # legitimate ``measure("uda_backed_base") * 2`` (valid, save-time
        # permitted) raised instead of rendering. The UDA arm mirrors the
        # standard-measure UDA branch above (reachable -> render expression;
        # unreachable table -> typed NULL; missing/unrenderable UDA -> raise).
        uda_id = getattr(ref_meas, "user_defined_attribute_id", None)
        if uda_id:
            uda = uda_by_id.get(uda_id)
            if uda is None:
                raise SemanticBindingError(
                    f"Cannot render calculated measure {meas.name!r} in raw "
                    f"route: referenced measure {ref.name!r} points at "
                    f"user_defined_attribute_id {uda_id!r} not found in model."
                )
            uda_owner = lookup_selected_table_occurrence(
                getattr(uda, "table_id", None),
                tables_by_id,
                selected_table_occurrences or {},
            )
            uda_tid = (
                getattr(uda_owner, "id", None)
                if uda_owner is not None
                else getattr(uda, "table_id", None)
            )
            if uda_tid in reachable:
                alias = alias_by_table_id.get(uda_tid, "")
                try:
                    rendered_uda = _render_uda_expression(
                        expression=uda.expression,
                        table_alias=alias,
                        target_dialect="postgres",
                    )
                except Exception as exc:
                    # A reachable UDA that fails to render is an invalid object
                    # — fail loud (mirrors the standard-measure UDA branch).
                    raise SemanticBindingError(
                        f"Cannot render calculated measure {meas.name!r} in raw "
                        f"route: UDA expression for referenced measure "
                        f"{ref.name!r} failed to render: {exc}"
                    ) from exc
                substitutions[ref.placeholder] = _paren_sql(rendered_uda)
                continue
            # UDA table is unreachable — typed NULL for stable column count.
            return _pg_null("NUMERIC", meas.name).rsplit(" AS ", 1)[0]

        # Bug-7766: neither a source column NOR a UDA — the referenced base
        # measure has no physical mapping at all (orphaned/invalid object).
        # Fail loud (mirrors the non-raw path's "cannot resolve physical
        # expression" SemanticBindingError).
        raise SemanticBindingError(
            f"Cannot render calculated measure {meas.name!r} in raw route: "
            f"referenced measure {ref.name!r} has no source-column or "
            f"user-defined-attribute mapping."
        )

    # Bug-10278: expand the Tessallite helpers (safe_div / safe_ratio) and the
    # float-division coercion exactly as the source and aggregate paths do;
    # emitting the AST as-is sent ``safe_div(...)`` to the source, which has
    # no such function.
    result = expand_safe_helpers(parsed.ast.copy()).sql(dialect="postgres")
    # Bug-7801: single-pass regex substitution keyed on full placeholder
    # tokens so (a) __tessallite_measure_ref__1 does not match inside
    # __tessallite_measure_ref__10 (prefix collision), and (b) a physical
    # expression emitted by an earlier substitution cannot be re-mutated
    # by a later one (sequential str.replace hazard). The regex matches
    # the placeholder optionally wrapped in double-quotes (sqlglot renders
    # identifiers quoted) and replaces all occurrences in one pass.
    import re as _re_mod
    if substitutions:
        # Build a combined pattern: match any placeholder (optionally quoted).
        # Sort by length descending in the alternation so the regex engine
        # tries longer tokens first (standard regex alternation semantics).
        sorted_phs = sorted(substitutions.keys(), key=len, reverse=True)
        escaped = [_re_mod.escape(ph) for ph in sorted_phs]
        # Match "placeholder" (quoted) or bare placeholder.
        pattern = "|".join(f'"{e}"|{e}' for e in escaped)

        def _sub(m: _re_mod.Match) -> str:
            token = m.group(0)
            # Strip surrounding quotes if present to get the dict key.
            key = token.strip('"')
            return substitutions[key]

        result = _re_mod.sub(pattern, _sub, result)

    return _paren_sql(result)
