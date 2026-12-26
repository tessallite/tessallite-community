"""Result-cache and implicit Named Query repeatability of governed queries."""
from __future__ import annotations

from collections.abc import Sequence
from copy import copy
from typing import Any
from uuid import UUID

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope

from shared.cache.result_cache import ResultCache
from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.semantic.mathematical_functions import has_volatile_mathematics
from shared.semantic.standard_sql_functions import (
    SourceColumnArgument, common_source_type, extract_source_casts, extract_source_operators,
    extract_source_routines,
)
from shared.source_introspection import source_expressions_are_repeatable
from shared.sqlglot_time_of_query import has_time_of_query
from src.ir.logical_query import BoundQuery


def _result_cache_limits() -> dict[str, Any]:
    settings = get_settings()
    return {
        "ttl_seconds": settings.QUERY_CACHE_TTL_SECONDS,
        "max_entries": settings.QUERY_CACHE_MAX_ENTRIES,
        "max_bytes": system_snapshot_get("result.cache_max_bytes"),
    }


# Per replica, bounded by the entry, byte and TTL limits above. The governed
# query and its tenant/security context own the result. Eviction, invalidation
# or restart means a miss, never permission to reuse another caller's result.
_cache = ResultCache(**_result_cache_limits())


def configure_result_cache() -> None:
    """Bind the replica's result-cache budget after loading system settings.

    The cache object is configured in place: other modules (``routes``)
    hold it by name, and a second object would leave them on a dead cache.
    """
    _cache.configure(**_result_cache_limits())


def _field(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _is_simple_single_relation(tree: exp.Expression, *, has_complex_sql: bool = False) -> bool:
    relation = tree.args.get("from_")
    return (
        isinstance(tree, exp.Select)
        and relation is not None
        and isinstance(table := relation.this, exp.Table)
        and isinstance(table.this, exp.Identifier)
        and not (table.db or table.catalog or table.alias_column_names)
        and not (tree.args.get("joins") or tree.args.get("with_") or has_complex_sql)
        and not any(
            node is not tree
            for node in tree.find_all(exp.Select, exp.Subquery, exp.SetOperation, exp.Values)
        )
    )


def _direct_dimension_types_from_bound(tree: exp.Expression, bound: BoundQuery) -> dict[str, str]:
    type_by_name = getattr(bound, "dim_type_by_name", None)
    if not type_by_name or not _is_simple_single_relation(
        tree, has_complex_sql=bool(getattr(bound.logical_query, "has_complex_sql", False)),
    ):
        return {}
    types: dict[str, str] = {}
    filter_dims = getattr(bound, "resolved_filter_dimensions_by_name", None) or {}
    selected_dims = getattr(bound, "resolved_dimensions_by_name", None) or {}
    measures_by_name = getattr(bound, "resolved_measures_by_name", None) or {}
    for name in {column.name for column in tree.find_all(exp.Column)}:
        data_type = type_by_name.get(name)
        dimension = filter_dims.get(name) or selected_dims.get(name)
        if (
            data_type and dimension is not None and _field(dimension, "source_column_id") is not None
            and not (_field(dimension, "calc_expression") or _field(dimension, "user_defined_attribute_id"))
            and name not in measures_by_name
        ):
            types[name] = data_type
    return types


def has_volatile_request(
    tree: exp.Expression,
    bound: BoundQuery,
    *,
    sql: str,
    dialect: str,
    check_routines: bool = True,
) -> bool:
    """Check the request's repeatability with the binder's available types."""
    if has_volatile_mathematics(tree):
        return True
    schema = None
    types = _direct_dimension_types_from_bound(tree, bound)
    if types:
        table = tree.args["from_"].this
        schema = {table.name: types}
    return has_time_of_query(
        tree, sql=sql, dialect=dialect, schema=schema, check_routines=check_routines,
    )



def _source_column_arguments(tree: exp.Expression) -> dict[int, str | SourceColumnArgument]:
    """Trace arguments through the rendered SQL's own relation scopes.

    Use physical columns, unchanged projections and typed VALUES columns.
    Other expressions and ambiguous references stay unproven.
    """
    columns: dict[int, str | SourceColumnArgument] = {}
    outputs: dict[Scope, dict[str, str | SourceColumnArgument]] = {}
    for scope in traverse_scope(tree):
        values = scope.expression
        if isinstance(values, exp.Values):
            aliases = values.args.get("alias")
            names = [_pg_name(col) for col in aliases.columns] if aliases else []
            if len(names) == len(set(names)) and all(len(row.expressions) == len(names) for row in values.expressions):
                outputs[scope] = {
                    name: data_type
                    for name, operands in zip(names, zip(*(row.expressions for row in values.expressions)))
                    if (data_type := common_source_type(operands)) is not None
                }
            continue
        sources = scope.selected_sources
        for column in scope.find_all(exp.Column):
            if column.db or column.catalog:
                continue
            table = column.args.get("table")
            relation = sources.get(_pg_name(table)) if table else None
            if table is None and len(sources) == 1:
                relation = next(iter(sources.values()))
            if relation is None:
                continue
            reference, source = relation
            if reference.alias_column_names and not isinstance(reference, exp.Values):
                continue
            name = _pg_name(column.this)
            if isinstance(source, exp.Table) and isinstance(source.this, exp.Identifier):
                physical = ".".join(part.sql(dialect="postgres") for part in source.parts)
                columns[id(column)] = SourceColumnArgument(physical, name)
            elif isinstance(source, Scope) and name in outputs.get(source, {}):
                columns[id(column)] = outputs[source][name]
        if not isinstance(scope.expression, exp.Select) or scope.outer_columns:
            continue
        projected = {}
        names = set()
        for projection in scope.expression.expressions:
            value = projection.this if isinstance(projection, exp.Alias) else projection
            identifier = projection.args.get("alias") if isinstance(projection, exp.Alias) else value.this
            if not isinstance(identifier, exp.Identifier) or value.is_star:
                # Stars can introduce an output with the same name as an explicit field.
                if value.is_star:
                    break
                continue
            name = _pg_name(identifier)
            if name in names:
                projected.pop(name, None)
            elif isinstance(value.unnest(), exp.Column) and id(value.unnest()) in columns:
                projected[name] = columns[id(value.unnest())]
            names.add(name)
        else:
            outputs[scope] = projected
    return columns


def _pg_name(identifier: exp.Identifier) -> str:
    return identifier.name if identifier.quoted else identifier.name.lower()


async def _repeatable_render(
    sql: str, tables: dict[Any, Any], bound: BoundQuery, db: Any,
) -> bool:
    from sqlalchemy import select
    from shared.db.models import DataSource, ProjectConnection
    from src.rewrite.dialect_resolution import source_ids_from_rendered_tables
    from src.rewrite.table_resolution import source_type_schema

    tree = sqlglot.parse_one(sql, read="postgres")
    if tree is None or has_volatile_mathematics(tree):
        return False
    if has_time_of_query(tree, sql=sql, check_routines=False):
        columns = getattr(getattr(bound, "deployed_shape", None), "columns_by_id", None)
        if not columns or has_time_of_query(
            tree, sql=sql, check_routines=False, schema=source_type_schema(tables, columns),
        ):
            return False
    arguments = _source_column_arguments(tree)

    def column_argument(column):
        return arguments.get(id(column))

    routines, unresolvable = extract_source_routines(
        tree, sql=sql, column_argument=column_argument,
    )
    operators = extract_source_operators(tree, sql=sql, column_argument=column_argument)
    if unresolvable or operators is None:
        return False
    casts = extract_source_casts(tree, column_argument=column_argument)
    if not (routines or casts or operators):
        return True

    sources = source_ids_from_rendered_tables(tables)
    if len(sources) != 1:
        return False
    connection = (await db.execute(
        select(ProjectConnection)
        .join(DataSource, DataSource.project_connection_id == ProjectConnection.id)
        .where(DataSource.id == next(iter(sources)), DataSource.model_id == bound.model.id)
    )).scalar_one_or_none()
    return await source_expressions_are_repeatable(
        connection, routines, casts, operators=operators, tenant_session=db,
    )


async def has_volatile_semantics(
    bound: BoundQuery,
    db: Any,
    *,
    request_tree: exp.Expression,
    request_sql: str,
    request_dialect: str = "postgres",
    force_route: str | None = None,
    security: Any = None,
    persona: Any = None,
) -> bool:
    """Inspect the SQL emitted by the governed source and detail rewriters."""
    from src.api.governed_query import _effective_security_column_owners
    from src.rewrite.fact_grain_sql import selected_group_requires_exact_grain
    from src.rewrite.raw_sql import RawRouteUnsupported, rewrite_for_raw
    from src.rewrite.source_sql import rewrite_for_source
    from src.routing.router import _effective_force_route, _inject_security_where

    # Some original routine spellings lower to syntax during parsing/rendering.
    authored, unresolvable = extract_source_routines(
        request_tree, sql=request_sql, dialect=request_dialect,
    )
    if unresolvable or (
        request_dialect == "postgres" and extract_source_operators(request_tree, sql=request_sql) is None
    ):
        return True
    # A deployment always supplies a real model identity. Unbound callers
    # have no source evidence with which to prove a routine or cast.
    try:
        UUID(str(bound.model.id))
    except (TypeError, ValueError):
        return bool(
            authored or extract_source_casts(request_tree)
            or extract_source_operators(request_tree, sql=request_sql) != ()
        )

    owners = _effective_security_column_owners(security, persona)
    options = {"target_dialect": "postgres", "security_column_owners": owners}
    effective_route = _effective_force_route(bound, force_route)
    allow_fanout = selected_group_requires_exact_grain(bound)

    async def repeatable(sql: str, tables: dict[Any, Any]) -> bool:
        if owners:
            sql = _inject_security_where(
                sql, security, dialect="postgres", force_route=effective_route,
            )
        return await _repeatable_render(sql, tables, bound, db)

    try:
        # Check the source answer even when a detail or materialised route may
        # match. An acceleration cannot establish that the source is repeatable.
        tables: dict[Any, Any] = {}
        sql = await rewrite_for_source(
            copy(bound), db, **options, allow_fanout=allow_fanout, source_tables=tables,
        )
        if not await repeatable(sql, tables):
            return True
        if effective_route == "raw" and not allow_fanout:
            tables = {}
            try:
                sql = await rewrite_for_raw(copy(bound), db, **options, source_tables=tables)
            except RawRouteUnsupported:
                return False  # The source fallback was already proved.
            return not await repeatable(sql, tables)
    except Exception:  # The normal governed route owns refusals and error reporting.
        return True
    return False


async def is_repeatable_for_implicit_named_query(
    model_id: str,
    db: Any,
    statements: Sequence[tuple[exp.Expression, str]],
    *,
    request: Any = None,
    parsed_query: Any = None,
    principal: Any = None,
    persona: Any = None,
    persona_id: str | None = None,
    current_user: Any = None,
    user_identity: str = "",
    tenant_id: str = "",
) -> bool:
    """Check both the ordinary question and the canonical population rewrite."""
    from shared.named_query.population_contract import (
        NQ_CANONICAL_DIALECT,
        NQ_CANONICAL_FORCE_ROUTE,
        NQ_CANONICAL_INCLUDE_HIDDEN,
        NQ_CANONICAL_PROTOCOL,
    )
    from shared.named_query.star_expansion import expand_named_query_star_definition, is_expandable_star_definition
    from src.api.governed_query import _prepare_governed_query
    from src.api.named_query_execution import _deployed_named_query_snapshot
    from src.api.query_contracts import ExecuteRequest
    from src.api.query_parameters import _parse
    from src.parsing.sql_parser import _normalize_dialect

    for tree, sql in statements:
        if has_volatile_mathematics(tree) or has_time_of_query(tree, sql=sql, check_routines=False):
            return False
    if db is None or not hasattr(db, "get"):
        # The parser cannot prove source routines, casts or operators without a model.
        return all(
            not (any(extract_source_routines(tree, sql=sql)) or extract_source_casts(tree))
            and extract_source_operators(tree, sql=sql) == ()
            for tree, sql in statements
        )

    def canonical_request(sql: str) -> ExecuteRequest:
        return ExecuteRequest(
            model_id=model_id, raw_query=sql, protocol=NQ_CANONICAL_PROTOCOL,
            dialect=NQ_CANONICAL_DIALECT, include_hidden=NQ_CANONICAL_INCLUDE_HIDDEN,
            force_route=NQ_CANONICAL_FORCE_ROUTE,
        )

    async def prepare(body: ExecuteRequest, *, population: bool = False, star_expanded: bool = False):
        logical = (
            copy(parsed_query) if not population and parsed_query is not None
            else _parse(body, admitted_query=parsed_query)
        )
        logical.star_expanded = star_expanded
        return await _prepare_governed_query(
            logical, body, db, principal=None if population else principal,
            persona_id=None if population else persona_id, persona=None if population else persona,
            user_identity=user_identity, tenant_id=tenant_id, current_user=current_user, read_only=True,
        )

    async def repeatable(prepared, body, tree, sql):
        dialect = _normalize_dialect(body.dialect)
        return not (
            has_volatile_request(tree, prepared.bound, sql=sql, dialect=dialect, check_routines=False)
            or await has_volatile_semantics(
                prepared.bound, db, request_tree=tree, request_sql=sql, request_dialect=dialect,
                force_route=body.force_route, security=prepared.compiled_rls, persona=prepared.persona,
            )
        )

    try:
        tree, sql = statements[0]
        ordinary = request if request is not None else canonical_request(sql)
        prepared = await prepare(ordinary)
        if not await repeatable(prepared, ordinary, tree, sql):
            return False

        definition_tree, definition_sql = statements[-1]
        star_expanded = is_expandable_star_definition(definition_sql, statement=definition_tree)
        if star_expanded:
            snapshot = await _deployed_named_query_snapshot(db, prepared.bound.model)
            definition_sql_expanded = expand_named_query_star_definition(
                definition_sql, snapshot, statement=definition_tree,
            )
        else:
            definition_sql_expanded = definition_sql
        population = canonical_request(definition_sql_expanded)
        if request is None and definition_sql == sql and not star_expanded:
            return True
        prepared = await prepare(population, population=True, star_expanded=star_expanded)
        return await repeatable(prepared, population, definition_tree, definition_sql)
    except Exception:  # Reuse is optional. Let ordinary execution report any refusal.
        return False
