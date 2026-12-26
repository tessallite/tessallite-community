"""Target-dialect resolution (DB-backed) for the query rewriter.

Resolves the SQL dialect for a model / bound query from its source
connection(s). ``_resolve_target_dialect`` is the monkeypatch seam used by the
test suite (patched at ``src.rewrite.dialect_resolution._resolve_target_dialect``).

Extracted from query_rewriter.py (Phase 3 decomposition); behaviour-identical.
"""
from __future__ import annotations

from typing import Any

from src.rewrite.dialects import _dialect_from_connection_type


async def resolve_target_dialect(db: Any, model_id: Any) -> str:
    """Public alias for the target-dialect resolver — used by router.py."""
    return await _resolve_target_dialect(db, model_id)


async def model_source_connection_types(db: Any, model_id: Any) -> tuple[tuple[str, str], ...]:
    """(source id, connection type) for every source of a model, sorted.

    The dialect a query is written in comes from these live rows; a connection
    type can change without a deploy (Bug-13188), so a cache of anything the
    dialect decides carries them in its key.
    """
    from sqlalchemy import select as sa_select
    from shared.db.models import DataSource, ProjectConnection
    from shared.schemas.connection_type import normalize_connection_type

    rows = (await db.execute(
        sa_select(DataSource.id, ProjectConnection.connection_type)
        .join(ProjectConnection, DataSource.project_connection_id == ProjectConnection.id)
        .where(DataSource.model_id == model_id)
    )).all()
    return tuple(sorted(
        (str(source_id), normalize_connection_type((connection_type or "").lower()))
        for source_id, connection_type in rows
    ))



async def touched_source_ids(
    db: Any, bound_query: Any, security_column_owners=(), *, require_rendered_source: bool = False,
) -> set:
    """The sources a bound query reads, from the deployed model it was bound to.

    The early dialect probe uses the model-table identities selected by the
    source renderer, including population joins, connecting tables and
    row-security owners. A render that cannot complete during dialect
    selection retains the field-based fallback so accelerated routes can still
    be matched. Routed execution instead consumes the evidence recorded by
    its actual source or raw render. The field walk also supports minimal
    bound-query fixtures that have no SQL text to render.
    """
    from sqlalchemy import select as sa_select
    from shared.db.models import (
        ModelColumn, ModelTable,
        UserDefinedAttribute,
    )

    # Bug-11486 / Bug-11552 / Bug-11575: a complex or passthrough statement is
    # served over the model relation, which the source planner builds from the
    # anchor table, its mandatory population joins and any connecting table,
    # not only from the fields the statement names. Its sources are those of
    # the tables the rendered statement reads, taken from the rendering itself,
    # never the whole model graph: an unrelated table on another source does
    # not refuse the statement; tables it really reads on two sources do.
    if getattr(getattr(bound_query, "logical_query", None), "has_complex_sql", False):
        return await _served_statement_source_ids(
            db, bound_query, security_column_owners, strict=require_rendered_source,
        )
    if getattr(bound_query, "has_passthrough_expressions", False):
        from src.rewrite.source_sql import serves_passthrough_over_model

        if await serves_passthrough_over_model(bound_query, db):
            return await _served_statement_source_ids(
                db, bound_query, security_column_owners, strict=require_rendered_source,
            )

    # An ordinary bound statement has the same hidden population/connector
    # tables as a complex one. Field ids alone do not describe its FROM clause.
    # Real bound statements carry SQL text. A failed render can retain the
    # previous dialect fallback before matching; an execution source cannot.
    if getattr(getattr(bound_query, "logical_query", None), "raw_query", None):
        rendered = await _served_statement_source_ids(
            db, bound_query, security_column_owners, strict=require_rendered_source,
        )
        if rendered or require_rendered_source:
            return rendered

    from src.rewrite.snapshot_graph_resolvers import (
        resolve_dimensions_by_name, resolve_measures_by_id, resolve_measures_by_name,
    )
    from src.ir.logical_query import SemanticBindingError
    from src.semantic.snapshot_resolver import resolve_calculated_measure_inputs
    from shared.schemas.measure_kinds import is_calculated

    shape = getattr(bound_query, "deployed_shape", None)
    logical = getattr(bound_query, "logical_query", None)
    dimensions = list(getattr(bound_query, "resolved_dimensions", None) or [])
    measures = list(getattr(bound_query, "resolved_measures", None) or [])
    measures.extend(
        predicate.measure for predicate in (getattr(bound_query, "resolved_measure_filters", None) or [])
        if getattr(predicate, "measure", None) is not None
    )
    inputs = [leaf for expression in (getattr(bound_query, "bound_derived_expressions", None) or [])
              for leaf in (getattr(expression, "inputs", None) or [])]
    expression_columns = {leaf.column_id for leaf in inputs if getattr(leaf, "column_id", None)}
    measure_ids = {str(leaf.measure_id) for leaf in inputs if getattr(leaf, "measure_id", None)}
    if measure_ids:
        bound_measures = await resolve_measures_by_id(
            bound_query.model, db, measure_ids, deployed_shape=shape,
        )
        if measure_ids - bound_measures.keys():
            raise SemanticBindingError("Cannot resolve a bound expression measure to its deployed source.")
        measures.extend(bound_measures.values())
    dimension_ids = {str(leaf.dimension_id) for leaf in inputs if getattr(leaf, "dimension_id", None)}
    if dimension_ids:
        bound_dimensions = {
            str(field.id): field for field in [
                *dimensions,
                *(getattr(bound_query, "resolved_dimensions_by_name", None) or {}).values(),
                *(getattr(bound_query, "resolved_filter_dimensions_by_name", None) or {}).values(),
            ] if getattr(field, "id", None) is not None
        }
        if dimension_ids - bound_dimensions.keys():
            raise SemanticBindingError("Cannot resolve a bound expression dimension to its deployed source.")
        dimensions.extend(bound_dimensions[identity] for identity in dimension_ids)
    filter_names = {f.dimension_name for f in (getattr(bound_query, "resolved_filters", None) or [])}
    filter_names.update(getattr(bound_query, "where_referenced_dimensions", None) or [])
    order_names = {name for name, _ in (getattr(logical, "order_by", None) or [])}
    having_names = set(getattr(logical, "having_columns", None) or [])
    extra_names = (filter_names | order_names | having_names) - {
        getattr(field, "name", "") for field in [*dimensions, *measures]
    }
    if extra_names:
        dimensions.extend((await resolve_dimensions_by_name(
            bound_query.model, db, extra_names, deployed_shape=shape,
        )).values())
        measures.extend(await resolve_measures_by_name(
            bound_query.model, db, extra_names, deployed_shape=shape,
        ))
    selected = [*dimensions, *measures]
    if any(is_calculated(measure) for measure in measures):
        _, measure_inputs = await resolve_calculated_measure_inputs(
            bound_query.model, db, measures, deployed_shape=shape,
        )
        selected.extend(measure_inputs.values())
    column_ids = expression_columns | {field.source_column_id for field in selected
                                      if getattr(field, "source_column_id", None) is not None}
    uda_ids = {field.user_defined_attribute_id for field in selected
               if getattr(field, "source_column_id", None) is None
               and getattr(field, "user_defined_attribute_id", None) is not None}
    if not column_ids and not uda_ids:
        if getattr(getattr(bound_query, "logical_query", None), "composed_fact_group_id", None) is not None:
            from src.rewrite.snapshot_graph_resolvers import resolve_all_tables
            from src.rewrite.table_resolution import selected_fact_group_source_scope

            tables = await resolve_all_tables(bound_query.model, db, deployed_shape=shape)
            selected_ids, _anchor, _joins = selected_fact_group_source_scope(
                bound_query, {table.id: table for table in tables}, (),
            )
            return {
                _as_uuid(table.source_id) for table in tables
                if table.id in selected_ids and table.source_id is not None
            }
        return set()

    sources: set = set()
    unpinned: set = set()
    columns_by_id = getattr(shape, "columns_by_id", None) or {}
    tables_by_id = getattr(shape, "tables_by_id", None) or {}
    for column_id in column_ids:
        column = columns_by_id.get(str(column_id))
        table = tables_by_id.get(str((column or {}).get("model_table_id"))) if column else None
        source_id = (table or {}).get("source_id")
        if source_id is None:
            unpinned.add(column_id)
        else:
            sources.add(_as_uuid(source_id))
    if unpinned and shape is not None:
        raise SemanticBindingError("Cannot resolve a bound column to its deployed source.")
    if unpinned:
        rows = await db.execute(
            sa_select(ModelTable.source_id)
            .join(ModelColumn, ModelColumn.model_table_id == ModelTable.id)
            .where(ModelColumn.id.in_(unpinned))
            .distinct()
        )
        sources |= {row[0] for row in rows.all() if row[0] is not None}
    # A user-defined attribute is an expression over one table: its source.
    uda_tables = {
        str(row.get("id")): row.get("table_id")
        for row in (getattr(shape, "user_defined_attribute_rows", None) or [])
    }
    unpinned_udas: set = set()
    for uda_id in uda_ids:
        table = tables_by_id.get(str(uda_tables.get(str(uda_id))))
        source_id = (table or {}).get("source_id")
        if source_id is None:
            unpinned_udas.add(uda_id)
        else:
            sources.add(_as_uuid(source_id))
    if unpinned_udas and shape is not None:
        raise SemanticBindingError("Cannot resolve a bound attribute to its deployed source.")
    if unpinned_udas:
        rows = await db.execute(
            sa_select(ModelTable.source_id)
            .join(UserDefinedAttribute, UserDefinedAttribute.table_id == ModelTable.id)
            .where(UserDefinedAttribute.id.in_(unpinned_udas))
            .distinct()
        )
        sources |= {row[0] for row in rows.all() if row[0] is not None}
    return sources


async def _served_statement_source_ids(
    db: Any, bound_query: Any, security_column_owners=(), *, strict: bool = False,
) -> set:
    """The sources of the tables the served statement reads.

    This early probe renders in canonical PostgreSQL. The routed statement is
    rendered separately in its chosen dialect and records its own table set.
    The selection owners carry model-table ids and source ids; physical names
    are not identities across connections.
    A rendering refusal, or a table without a bound identity,
    traces nothing: the executor then uses a single-source model's source or
    refuses a multi-source model, and the real rewrite reports its own error.
    """
    import copy

    from src.rewrite.source_sql import rewrite_for_source
    from src.rewrite.fact_grain_sql import selected_group_requires_exact_grain
    from src.ir.logical_query import SemanticBindingError

    source_tables: dict[Any, Any] = {}
    owner_sources = set()
    # route_query uses this exact-grain mode for a selected linked-fact group.
    # Without it this second render can reject a valid RLS owner across the
    # group's fanout, before the already-routed statement reaches its source.
    allow_fanout = selected_group_requires_exact_grain(bound_query)
    try:
        await rewrite_for_source(
            copy.copy(bound_query), db, target_dialect="postgres",
            security_column_owners=security_column_owners,
            allow_fanout=allow_fanout,
            source_tables=source_tables,
        )
    except Exception as exc:  # noqa: BLE001 - source tracing is fail-closed
        if strict or isinstance(exc, SemanticBindingError) and exc.reason == "ambiguous_join_path":
            raise
        if not security_column_owners:
            return set()
        # An arbitrary passthrough cannot prove that an RLS owner relation is
        # joined into its source SQL, so the actual rewrite correctly refuses.
        # For routing only, trace the statement without owners and add each
        # uniquely resolved owner source. This supports cross-source refusal;
        # it does not make the owner-bearing rewrite executable.
        source_tables.clear()
        try:
            await rewrite_for_source(
                copy.copy(bound_query), db, target_dialect="postgres",
                allow_fanout=allow_fanout,
                source_tables=source_tables,
            )
        except Exception as exc:  # noqa: BLE001 - base statement itself is untraceable
            if isinstance(exc, SemanticBindingError) and exc.reason == "ambiguous_join_path":
                raise
            return set()
        owner_sources = await _security_owner_source_ids(db, bound_query, security_column_owners)
        if owner_sources is None:
            return set()
    sources = source_ids_from_rendered_tables(source_tables, strict=strict)
    # A successful owner-bearing render already records its resolved owners.
    # Only the owner-free fallback needs additional source identities.
    sources.update(owner_sources)
    if strict and not sources:
        raise SemanticBindingError("Cannot trace the rendered statement to a source.")
    return sources


def source_ids_from_rendered_tables(source_tables: dict[Any, Any], *, strict: bool = True) -> set:
    """Read source identities recorded by a renderer's selected-table owners."""
    from src.ir.logical_query import SemanticBindingError

    if not source_tables:
        if strict:
            raise SemanticBindingError("Cannot trace the rendered statement to a source.")
        return set()
    sources = set()
    for table in source_tables.values():
        source_id = getattr(table, "source_id", None)
        if source_id is None:
            if strict:
                raise SemanticBindingError("Cannot trace a rendered table to its source.")
            return set()
        sources.add(_as_uuid(source_id))
    return sources


def verify_routed_source_sql(evidence: Any, decision: Any) -> None:
    """Verify execution integrity against the routed render.

    Replay live predicates for pre-injection evidence. The binder already
    decided which fields the caller may use.
    """
    from src.ir.logical_query import SemanticBindingError

    if (
        evidence is None
        or getattr(evidence, "rendered_source_tables", None) is None
        or getattr(evidence, "rendered_dialect", None) != decision.target_dialect
    ):
        raise SemanticBindingError("Cannot prove the routed statement's source tables and dialect.")
    rendered_sql = getattr(evidence, "rendered_sql", None)
    stage = getattr(evidence, "rendered_security_stage", None)
    if rendered_sql is None or stage not in {"pre_injection", "post_injection"}:
        raise SemanticBindingError("Cannot prove the routed statement's SQL render.")
    compiled = getattr(decision, "security_compiled", None)
    if stage == "pre_injection" and compiled is not None:
        from src.routing.router import _inject_security_where

        secured_sql = _inject_security_where(
            rendered_sql, compiled, dialect=decision.target_dialect or "postgres",
        )
        if secured_sql != decision.rewritten_query:
            raise SemanticBindingError("The routed SQL does not match its source-table render.")
        evidence.rendered_sql = secured_sql
        evidence.rendered_security_stage = "post_injection"
    elif rendered_sql != decision.rewritten_query:
        raise SemanticBindingError("The routed SQL does not match its source-table render.")


async def _security_owner_source_ids(db: Any, bound_query: Any, owners: Any) -> set | None:
    """Trace fallback owners through the renderer's selected deployed graph."""
    from src.rewrite.snapshot_graph_resolvers import resolve_all_tables
    from src.rewrite.table_resolution import selected_fact_group_source_scope
    from src.rewrite.source_sql import _resolve_security_owner_table_ids
    from src.ir.logical_query import SemanticBindingError

    try:
        tables = await resolve_all_tables(
            bound_query.model, db, deployed_shape=getattr(bound_query, "deployed_shape", None),
        )
        tables_by_id = {table.id: table for table in tables}
        selected_ids, _anchor, _joins = selected_fact_group_source_scope(bound_query, tables_by_id, ())
        if selected_ids is not None:
            tables_by_id = {key: table for key, table in tables_by_id.items() if key in selected_ids}
        owner_ids = _resolve_security_owner_table_ids(owners, tables_by_id)
    except SemanticBindingError:
        return None
    sources = set()
    for identity in owner_ids:
        source_id = getattr(tables_by_id[identity], "source_id", None)
        if source_id is None:
            return None
        sources.add(_as_uuid(source_id))
    return sources


def _as_uuid(value: Any) -> Any:
    import uuid

    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError):
        return value


async def resolve_target_dialect_for_bound(db: Any, bound_query: Any) -> str:
    """Resolve the SQL dialect from the source the bound query reads.

    The early source probe uses ``touched_source_ids``. If it cannot render
    before matching, the deployed field fallback remains. Execution chooses
    its connection from the routed SQL render's own table evidence.
    """
    from sqlalchemy import select as sa_select
    from shared.db.models import DataSource, ProjectConnection
    from shared.schemas.connection_type import normalize_connection_type

    touched = await touched_source_ids(db, bound_query)
    source_id: Any = next(iter(sorted(touched, key=str)), None)

    source = None
    if source_id is not None:
        source = await db.get(DataSource, source_id)

    if source is None:
        # No touched columns or source not found — fall back to model default.
        result = await db.execute(
            sa_select(DataSource)
            .where(DataSource.model_id == bound_query.model.id)
            .order_by(DataSource.created_at)
            .limit(1)
        )
        source = result.scalar_one_or_none()

    if source is None:
        return "postgres"

    conn = await db.get(ProjectConnection, source.project_connection_id)
    if conn is None:
        return "postgres"

    connector_type = normalize_connection_type((conn.connection_type or "").lower())
    return _dialect_from_connection_type(connector_type)



async def _resolve_target_dialect(db: Any, model_id: Any) -> str:
    """
    Resolve connector dialect from the model's primary source connection.
    Defaults to postgres-compatible SQL.

    Uses the first DataSource ordered by creation time. For queries where
    the correct source is already known, use resolve_target_dialect_for_bound
    instead — it probes the bound statement's selected tables first.
    """
    from sqlalchemy import select as sa_select
    from shared.db.models import DataSource, ProjectConnection
    from shared.schemas.connection_type import normalize_connection_type

    result = await db.execute(
        sa_select(DataSource)
        .where(DataSource.model_id == model_id)
        .order_by(DataSource.created_at)
        .limit(1)
    )
    source = result.scalar_one_or_none()
    if source is None:
        return "postgres"

    conn = await db.get(ProjectConnection, source.project_connection_id)
    if conn is None:
        return "postgres"

    connector_type = normalize_connection_type((conn.connection_type or "").lower())
    return _dialect_from_connection_type(connector_type)

