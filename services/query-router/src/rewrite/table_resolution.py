"""Physical table resolution for the source-path SQL builder.

Two helpers carved out of ``_build_source_sql`` (Phase 3 internal
decomposition; behaviour-identical, extracted byte-for-byte):

- ``_load_model_graph`` — load (and cache) the model's tables, joins,
  columns, and UDAs for a query.
- ``_resolve_required_and_base_tables`` — map the query's dimensions,
  measures, filters, and ORDER BY references to the physical tables that
  must appear in the FROM/JOIN graph, then pick the base (fact/dimension)
  table.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Iterable

from src.ir.logical_query import (
    BoundQuery,
    DeployedSnapshotUnavailableError,
    SemanticBindingError,
)
from shared.deploy_resolver_core import coerce_snapshot_column
from src.rewrite.join_graph_cache import _get_join_graph, _put_join_graph
from shared.semantic.join_population_serving import (
    augment_required_table_ids,
    population_defining_join_rows,
)
from shared.semantic.model_table_alias import (
    ModelTableAliasError,
    resolve_selected_table_occurrences,
)

if TYPE_CHECKING:
    # F-006-10: the local helpers below are annotated ``-> ModelTable | None``.
    # ModelTable is imported lazily inside ``_load_model_graph`` (to keep the
    # heavy shared.db.models import out of module load), so it was never bound
    # at module scope — harmless under ``from __future__ import annotations``
    # but it broke ``typing.get_type_hints`` and misled readers. Bind it for
    # type-checkers only.
    from shared.db.models import ModelTable


def _hydrate_orm(model_cls: type, row: dict[str, Any], model_id: Any) -> Any:
    """Build a transient (un-persisted) ORM instance from a snapshot row.

    Only keys that map to real ORM columns are passed, so an extra serialised
    key does not blow up construction. ``model_id`` is re-stamped so every
    object is anchored to the model even though it is detached.
    """
    columns = model_cls.__table__.columns
    kwargs: dict[str, Any] = {}
    for k, v in row.items():
        if k not in columns:
            continue
        # The column's declared type decides, so a column name that looks like
        # a UUID or a timestamp stays text (Bug-13111).
        kwargs[k] = coerce_snapshot_column(v, columns[k])
    if "model_id" in columns:
        kwargs["model_id"] = model_id
    return model_cls(**kwargs)


def source_type_schema(tables_by_id: dict, columns_by_id: dict):
    """Declared physical types for SQLGlot, from the already-bound graph."""
    from sqlglot.schema import MappingSchema
    from shared.connector_qualify import registered_relation
    from collections.abc import Mapping

    def field(row, name):
        return row.get(name) if isinstance(row, Mapping) else getattr(row, name, None)

    # Columns grouped by table in one pass, in their own order (Bug-11288: the
    # former scan of every column for every table was quadratic per check).
    types_by_table: dict[str, dict] = {}
    for column in columns_by_id.values():
        if field(column, "data_type"):
            types_by_table.setdefault(str(field(column, "model_table_id")), {})[
                field(column, "column_name")] = field(column, "data_type")
    schema = MappingSchema(normalize=False)
    for table_id, table in tables_by_id.items():
        types = types_by_table.get(str(table_id))
        if types:
            physical = registered_relation(table.physical_name)
            types = {**(schema.find(physical, raise_on_missing=False) or {}), **types}
            schema.add_table(
                physical,
                types, dialect="postgres", match_depth=False,
            )
    return schema


def _expand_uda_references(
    uda_by_id: dict, columns_by_id: dict, tables_by_id: dict
) -> dict:
    """Bug-10639: give every UDA that uses another UDA its expanded expression.

    A UDA may name another UDA of its table; the shared expansion puts the
    referenced UDA's governed expression in its place, so every renderer that
    reads ``uda.expression`` from this graph sees physical columns only. A UDA
    that names no other UDA keeps the very same object (unchanged SQL). A
    changed one is a transient copy, so a live ORM row is never modified. A
    reference cycle makes the copy invalid, and the renderers refuse it.
    """
    from shared.db.models import UserDefinedAttribute
    from shared.semantic.uda_expansion import UdaReferenceError, expand_uda_expression

    udas = list(uda_by_id.values())
    columns = list(columns_by_id.values())
    valid_cols = [c.name for c in UserDefinedAttribute.__table__.columns]
    out: dict = {}
    for uda_id, uda in uda_by_id.items():
        original = getattr(uda, "expression", None) or ""
        try:
            owner_table = _graph_row(tables_by_id, getattr(uda, "table_id", None))
            text = expand_uda_expression(
                uda, udas, columns, owner_table=owner_table
            )
            error = None
        except UdaReferenceError as exc:  # a reference cycle
            text, error = original, str(exc)
        except Exception:
            # Unparseable stored text: left exactly as before; the renderer
            # reports it as it always has.
            out[uda_id] = uda
            continue
        if text == original and error is None:
            out[uda_id] = uda
            continue
        copy = UserDefinedAttribute(
            **{name: getattr(uda, name, None) for name in valid_cols}
        )
        copy.expression = text
        if error is not None:
            copy.validated = False
            copy.validation_error = error
        out[uda_id] = copy
    return out


def _build_graph_from_snapshot(
    snapshot: dict[str, Any], model_id: Any,
) -> tuple[dict, list, dict, dict] | None:
    """Build a (tables_by_id, joins, columns_by_id, uda_by_id) graph from
    the deployed snapshot's serialised table/column/join/UDA families.

    F-013-01: source SQL must be assembled from the DEPLOYED snapshot's
    physical graph, not from live ORM tables. A draft join/table/column/UDA
    change must not alter production SQL before the next deploy.

    Returns None if the snapshot does not carry enough graph data to hydrate.
    """
    from shared.db.models import Join, ModelColumn, ModelTable, UserDefinedAttribute

    snap_tables = snapshot.get("tables") or []
    snap_columns = snapshot.get("columns") or []
    snap_joins = snapshot.get("joins") or []
    snap_udas = snapshot.get("user_defined_attributes") or []

    # Must have at least tables and columns to form a valid graph.
    if not snap_tables:
        return None

    # Bug-8605 round-3 review: the stored list order of a snapshot written
    # before the serialiser emitted canonical order is NOT canonical, and a
    # version snapshot rehydrated from an imported bundle carries whatever
    # order that bundle had, permanently. Normalise on the way in so the
    # deployed graph is a pure function of the rows, exactly as the live
    # branch below already is.
    from shared.semantic.graph_order import (
        canonical_join_order,
        canonical_table_order,
    )

    tables_by_id = {}
    for t in canonical_table_order(
        _hydrate_orm(ModelTable, t, model_id) for t in snap_tables
    ):
        tables_by_id[t.id] = t

    columns_by_id = {}
    for c in snap_columns:
        obj = _hydrate_orm(ModelColumn, c, model_id)
        columns_by_id[obj.id] = obj

    joins = canonical_join_order(
        _hydrate_orm(Join, j, model_id) for j in snap_joins
    )

    uda_by_id = {}
    for u in snap_udas:
        obj = _hydrate_orm(UserDefinedAttribute, u, model_id)
        uda_by_id[obj.id] = obj
    _resolve_compound_joins(joins, tables_by_id, columns_by_id, uda_by_id)
    uda_by_id = _expand_uda_references(uda_by_id, columns_by_id, tables_by_id)

    return tables_by_id, joins, columns_by_id, uda_by_id


def _resolve_compound_joins(joins, tables_by_id, columns_by_id, uda_by_id) -> None:
    from shared.semantic.join_predicate import JoinPredicateGraph

    compound = [join for join in joins if getattr(join, "key_pairs", None) is not None]
    if not compound:
        return
    graph = JoinPredicateGraph(tables_by_id.values(), columns_by_id.values(), uda_by_id.values())
    for join in compound:
        try:
            join.resolved_key_pairs = graph.resolve(join)
        except ValueError:
            # Return the graph for queries that do not use the invalid edge.
            # The source renderer refuses when it selects that edge.
            join.resolved_key_pairs = None


def selected_fact_group_source_scope(
    bound_query: BoundQuery,
    tables_by_id: dict,
    joins: Iterable[Any],
) -> tuple[set[Any] | None, Any | None, tuple[Any, ...]]:
    """Return the declared source population for a selected fact group.

    Ordinary queries return ``(None, None, joins)`` so their existing graph
    resolution is unchanged. A selected child must instead use the group's
    declared table bindings as its graph boundary; a model-wide population
    closure would allow another fact table into the child query. The deployed
    semantic guard validates the selection before binding, but this source seam
    repeats the structural checks so an invalid or hand-built ``BoundQuery``
    still fails closed. The starting table is intentionally left to the full
    bound-query table resolver: group membership is not a stored anchor.
    """
    selected_id = getattr(
        getattr(bound_query, "logical_query", None),
        "composed_fact_group_id",
        None,
    )
    if selected_id is None:
        return None, None, tuple(joins)

    shape = getattr(bound_query, "deployed_shape", None)
    groups = getattr(shape, "fact_groups", None) if shape is not None else None
    if not isinstance(groups, list):
        raise SemanticBindingError(
            "Cannot rewrite composed source SQL: the selected fact group is "
            "not available in the deployed snapshot."
        )
    matches = [
        group for group in groups
        if isinstance(group, dict) and str(group.get("id")) == str(selected_id)
    ]
    if len(matches) != 1:
        raise SemanticBindingError(
            f"Cannot rewrite composed source SQL: selected fact group "
            f"{selected_id} is missing or duplicated in the deployed snapshot."
        )
    group = matches[0]
    table_lookup = {str(table_id): table_id for table_id in tables_by_id}
    bindings = group.get("table_bindings")
    if not isinstance(bindings, list) or not bindings:
        raise SemanticBindingError(
            f"Cannot rewrite composed source SQL: fact group {selected_id} "
            "has no declared source-table bindings."
        )
    bound_table_ids: set[Any] = set()
    seen_binding_ids: set[str] = set()
    for index, binding in enumerate(bindings):
        if not isinstance(binding, dict):
            raise SemanticBindingError(
                f"Cannot rewrite composed source SQL: fact group {selected_id} "
                f"table binding {index} is malformed."
            )
        table_id = binding.get("model_table_id")
        table_key = str(table_id) if table_id is not None else ""
        if not table_key:
            raise SemanticBindingError(
                f"Cannot rewrite composed source SQL: fact group {selected_id} "
                f"table binding {index} has no model table id."
            )
        if table_key in seen_binding_ids:
            raise SemanticBindingError(
                f"Cannot rewrite composed source SQL: fact group {selected_id} "
                f"declares duplicate table binding {table_key}."
            )
        binding_group_id = binding.get("fact_group_id")
        if (
            binding_group_id is not None
            and str(binding_group_id) != str(selected_id)
        ):
            raise SemanticBindingError(
                f"Cannot rewrite composed source SQL: fact group {selected_id} "
                "has a table binding with the wrong fact group id."
            )
        table_native = table_lookup.get(table_key)
        if table_native is None:
            raise SemanticBindingError(
                f"Cannot rewrite composed source SQL: fact group {selected_id} "
                f"binds unknown source table {table_key}."
            )
        seen_binding_ids.add(table_key)
        bound_table_ids.add(table_native)

    join_rows = tuple(joins)
    if population_defining_join_rows(join_rows) is None:
        raise SemanticBindingError(
            "Cannot rewrite composed source SQL: the population-defining join "
            "graph is malformed."
        )
    allowed_text = {str(table_id) for table_id in bound_table_ids}
    scoped_joins = tuple(
        join
        for join in join_rows
        if str(getattr(join, "left_table_id", None)) in allowed_text
        and str(getattr(join, "right_table_id", None)) in allowed_text
        or (
            isinstance(join, dict)
            and str(join.get("left_table_id")) in allowed_text
            and str(join.get("right_table_id")) in allowed_text
        )
    )
    return bound_table_ids, None, scoped_joins


def _graph_value(row: Any, name: str, default: Any = None) -> Any:
    """Read one table/column/UDA field from an ORM or snapshot-like row."""
    if isinstance(row, Mapping):
        return row.get(name, default)
    return getattr(row, name, default)


def _graph_row(rows: Mapping[Any, Any], row_id: Any) -> Any | None:
    """Look up a graph row while accepting UUID or snapshot-string keys."""
    if row_id is None:
        return None
    row = rows.get(row_id)
    if row is not None:
        return row
    token = str(row_id)
    for key, candidate in rows.items():
        if str(key) == token:
            return candidate
    return None


def _canonical_table_id(table: Any) -> Any | None:
    """Return the direct canonical id for one table occurrence."""
    table_id = _graph_value(table, "id")
    if table_id is None:
        return None
    return _graph_value(table, "alias_of_table_id") or table_id


def lookup_selected_table_occurrence(
    table_id: Any,
    tables_by_id: Mapping[Any, Any],
    selected_table_occurrences: Mapping[Any, Any],
) -> Any | None:
    """Resolve a source table reference against a request-local occurrence.

    Physical Join endpoints remain keyed by their actual selected table ids.
    This lookup is only for inherited semantic references such as a UDA's
    canonical ``table_id``; it never changes either graph map or ORM row.
    """
    direct = _graph_row(tables_by_id, table_id)
    if direct is not None:
        return direct
    return _graph_row(selected_table_occurrences, table_id)


def bind_selected_fact_group_graph(
    bound_query: BoundQuery,
    tables_by_id: Mapping[Any, Any],
    joins: Iterable[Any],
    columns_by_id: Mapping[Any, Any],
    *,
    referenced_column_ids: Iterable[Any] = (),
    referenced_table_ids: Iterable[Any] = (),
    referenced_uda_ids: Iterable[Any] = (),
    uda_by_id: Mapping[Any, Any] | None = None,
) -> tuple[
    set[Any] | None,
    Any | None,
    tuple[Any, ...],
    dict[Any, Any],
    dict[Any, Any],
    dict[Any, Any],
]:
    """Bind selected FactGroup leaves to their physical table occurrences.

    The graph returned here is request-local: selected table rows and Join
    rows retain their actual ids, while only an unqualified canonical field
    family with exactly one selected occurrence receives a canonical-column
    overlay. A repeated family is left with its directly referenced physical
    ids so qualified dimension occurrences remain valid; an inherited
    canonical reference that cannot be scoped is rejected by the existing
    required-table resolver. Alias validation is delegated to the shared
    ``resolve_selected_table_occurrences`` helper.

    Returns ``(selected_table_ids, anchor, joins, tables, columns,
    selected_table_occurrences)``. ``anchor`` remains ``None`` because group
    membership is a scope, never a persisted starting-table choice.
    """
    table_rows = dict(tables_by_id)
    column_rows = dict(columns_by_id)
    selected_table_ids, anchor, scoped_joins = selected_fact_group_source_scope(
        bound_query, table_rows, joins,
    )
    if selected_table_ids is None:
        return (
            None,
            anchor,
            scoped_joins,
            table_rows,
            column_rows,
            {},
        )

    selected_text = {str(table_id) for table_id in selected_table_ids}
    scoped_tables = {
        table_id: table
        for table_id, table in table_rows.items()
        if str(table_id) in selected_text
    }

    selected_by_family: dict[str, list[Any]] = {}
    for table_id, table in scoped_tables.items():
        family_id = _canonical_table_id(table)
        if family_id is not None:
            selected_by_family.setdefault(str(family_id), []).append(table_id)

    referenced_families: set[str] = set()
    for column_id in referenced_column_ids:
        column = _graph_row(column_rows, column_id)
        table = _graph_row(
            table_rows,
            _graph_value(column, "model_table_id") if column is not None else None,
        )
        # An alias column id is already a qualified occurrence reference. Only
        # canonical source ids need inherited-family binding.
        if table is not None and _graph_value(table, "alias_of_table_id") is None:
            table_id = _graph_value(table, "id")
            if table_id is not None:
                referenced_families.add(str(table_id))

    for table_id in referenced_table_ids:
        table = _graph_row(table_rows, table_id)
        if table is not None and _graph_value(table, "alias_of_table_id") is None:
            canonical_id = _graph_value(table, "id")
            if canonical_id is not None:
                referenced_families.add(str(canonical_id))

    for uda_id in referenced_uda_ids:
        uda = _graph_row(uda_by_id or {}, uda_id)
        table = _graph_row(
            table_rows,
            _graph_value(uda, "table_id") if uda is not None else None,
        )
        if table is not None and _graph_value(table, "alias_of_table_id") is None:
            table_id = _graph_value(table, "id")
            if table_id is not None:
                referenced_families.add(str(table_id))

    resolved_columns: dict[Any, Any] = {}
    resolved_tables: dict[Any, Any] = {}
    for family_id in sorted(referenced_families):
        occurrence_ids = selected_by_family.get(family_id, [])
        # Repeated qualified dimension occurrences remain direct physical
        # references. Do not feed them to the helper as one unqualified family.
        if len(occurrence_ids) != 1:
            continue
        try:
            family_columns, family_tables = resolve_selected_table_occurrences(
                table_rows,
                column_rows,
                occurrence_ids,
            )
        except ModelTableAliasError as exc:
            raise SemanticBindingError(
                "Cannot bind selected fact-group physical occurrence: "
                f"{exc}"
            ) from exc
        resolved_columns.update(family_columns)
        resolved_tables.update(family_tables)

    bound_columns = dict(column_rows)
    bound_columns.update(resolved_columns)
    return (
        selected_table_ids,
        anchor,
        scoped_joins,
        scoped_tables,
        bound_columns,
        resolved_tables,
    )


async def _load_model_graph(bound_query: BoundQuery, db: Any, uda_ids: set) -> tuple:
    """Load (and cache) the model graph: tables, joins, columns, UDAs.

    F-013-01 (Bug-7979 fail-closed): when the model is deployed, the graph is
    built from the DEPLOYED snapshot (tables/columns/joins/UDAs serialised at
    save+deploy time). Draft changes to the physical graph do not affect
    production source SQL until the next deploy. The cache is keyed by
    ``(model_id, deployed_version_id, deploy_epoch)`` so a deploy/revert
    naturally invalidates the cache entry.

    For undeployed models (no deployed_version_id), the live ORM tables are
    the authority (original behaviour).

    The two branches are mutually exclusive and there is NO path from the
    deployed branch to the live branch (Bug-7981 round 3). A deployed model
    either builds its graph from its pinned snapshot or raises
    ``DeployedSnapshotUnavailableError`` (-> HTTP 409); it never reads live
    rows and never writes live rows under a deployed cache key.

    Returns ``(tables_by_id, joins, columns_by_id, uda_by_id)``.
    """
    from sqlalchemy import select as sa_select
    from shared.db.models import ModelColumn, ModelTable, UserDefinedAttribute

    model = bound_query.model
    deployed_version_id = getattr(model, "deployed_version_id", None)
    deploy_epoch = getattr(model, "deploy_epoch", 0) or 0

    # Cache key includes version/epoch so the graph is pinned per deployment
    # and self-invalidates on deploy/revert. For undeployed models, fallback
    # to the bare model_id key with epoch 0 / version None (original scheme).
    cache_key = (str(model.id), str(deployed_version_id), deploy_epoch)
    _cached_graph = _get_join_graph(cache_key)
    if _cached_graph is not None:
        tables_by_id = dict(_cached_graph.tables_by_id)
        joins = list(_cached_graph.joins)
        columns_by_id = dict(_cached_graph.columns_by_id)
        uda_by_id = dict(_cached_graph.uda_by_id)
        # Bug-894: refill UDAs not present in the cache (built before fix, or
        # models that gained UDAs between the cache-build and now).
        _missing_udas = uda_ids - set(uda_by_id)
        if _missing_udas and db is not None:
            if deployed_version_id is not None:
                # Deployed model: UDAs should come from the snapshot. If they're
                # missing from the snapshot-built cache, the snapshot was built
                # before they were added — fail closed (leave unresolved).
                pass
            else:
                # Undeployed: the live ORM is the authority. Reload every UDA
                # of the model so a new UDA that uses another UDA is expanded
                # with its siblings (Bug-10639), like the build path below.
                _refill = await db.execute(
                    sa_select(UserDefinedAttribute).where(
                        UserDefinedAttribute.model_id == model.id
                    )
                )
                uda_by_id = _expand_uda_references(
                    {_ua.id: _ua for _ua in _refill.scalars().all()},
                    columns_by_id,
                    tables_by_id,
                )
    elif deployed_version_id is not None:
        # ------------------------------------------------------------------
        # DEPLOYED model: the pinned snapshot is the ONLY physical-graph
        # authority. There is deliberately no live-ORM fallback on this branch.
        # ------------------------------------------------------------------
        # Bug-7981: consume the SAME request-selected deployed snapshot the
        # binder used. A backward revert deletes every newer ModelVersion at
        # commit; independently re-resolving the version row here let an
        # already-bound request observe ``None`` after commit and fall through
        # to the rehydrated LIVE graph, mixing old semantic objects with new
        # tables/columns/joins.
        #
        # Two independent guarantees now make that impossible:
        #  1. ``BoundQuery.deployed_shape`` carries the binder's exact shape.
        #  2. ``resolve_deployed_shape`` is request-pinned (see the contract in
        #     ``semantic/snapshot_resolver.py``), so ANY consumer -- including
        #     one that does not thread the shape -- gets the identical object
        #     for the request's deployment identity even after the process
        #     cache is evicted and the version row is deleted.
        from src.semantic.snapshot_resolver import resolve_deployed_shape

        deployed_shape = getattr(bound_query, "deployed_shape", None)
        if deployed_shape is None:
            deployed_shape = await resolve_deployed_shape(model, db)
        if deployed_shape is None:
            # A deployed identity must never populate its versioned cache key
            # from mutable live ORM rows.
            raise DeployedSnapshotUnavailableError(
                "The deployed snapshot selected for this query is no longer "
                "available; the query was blocked to prevent mixed-version "
                "source SQL. Retry against the current deployment."
            )
        snapshot = {
            "tables": list(
                (getattr(deployed_shape, "tables_by_id", {}) or {}).values()
            ),
            "columns": list(
                (getattr(deployed_shape, "columns_by_id", {}) or {}).values()
            ),
            "joins": list(
                getattr(deployed_shape, "join_rows", []) or []
            ),
            "user_defined_attributes": list(
                getattr(
                    deployed_shape,
                    "user_defined_attribute_rows",
                    [],
                )
                or []
            ),
        }
        graph = _build_graph_from_snapshot(snapshot, model.id)
        if graph is None:
            # Bug-7981 round 3 (CRITICAL): the pinned shape carries semantic
            # members but no physical tables. The previous code fell through to
            # the live ORM here and then cached those mutable draft rows UNDER
            # THE DEPLOYED VERSION/EPOCH KEY -- both a direct F-013-01 breach
            # (unpublished table/join/column edits reach production SQL) and a
            # poisoned deployed cache entry served to every later request.
            #
            # There is no correct live fallback for a deployed model: the live
            # graph is by definition a different authority from the one the
            # request's semantic objects came from. Fail closed, exactly as
            # Bug-8306 already decided for the columns-without-tables shape.
            # Nothing is written to the cache on this path.
            raise DeployedSnapshotUnavailableError(
                "The deployed snapshot for this model carries no physical "
                "table graph, so source SQL cannot be generated from the "
                "deployed contract. Re-deploy the model to repair it; the "
                "query was blocked rather than served from unpublished draft "
                "tables."
            )
        tables_by_id, joins, columns_by_id, uda_by_id = graph
        _put_join_graph(
            cache_key, tables_by_id, joins, columns_by_id, uda_by_id,
        )
    else:
        # ------------------------------------------------------------------
        # UNDEPLOYED model: the live ORM IS the authority (authoring paths).
        # ------------------------------------------------------------------
        # Bug-8605: canonically ordered like every other model-graph read on
        # this path, so a future positional consumer cannot inherit an
        # unordered one. (The dict below is order-insensitive today.)
        from shared.semantic.graph_order import order_model_columns

        result = await db.execute(
            order_model_columns(
                sa_select(ModelColumn).where(ModelColumn.model_table_id.in_(
                    sa_select(ModelTable.id).where(ModelTable.model_id == model.id)
                ))
            )
        )
        columns_by_id = {c.id: c for c in result.scalars().all()}

        result = await db.execute(
            sa_select(UserDefinedAttribute).where(
                UserDefinedAttribute.model_id == model.id
            )
        )
        uda_rows = {a.id: a for a in result.scalars().all()}

        # Bug-8605: canonical ``id`` order, the same order
        # ``_build_graph_from_snapshot`` normalises the deployed graph to, so
        # the live authoring path and the deployed path enumerate identically.
        # Table order feeds positional base-table selection; join order feeds
        # the JOIN planner's tie-breaking between equally short paths, which
        # decides which INTERMEDIATE tables reach the FROM clause.
        from shared.semantic.graph_order import (
            canonical_join_order,
            canonical_table_order,
            select_model_joins,
            select_model_tables,
        )

        result = await db.execute(select_model_tables(model.id))
        tables_by_id = {
            t.id: t for t in canonical_table_order(result.scalars().all())
        }

        uda_by_id = _expand_uda_references(
            uda_rows, columns_by_id, tables_by_id
        )

        result = await db.execute(select_model_joins(model.id))
        joins = canonical_join_order(result.scalars().all())
        _resolve_compound_joins(joins, tables_by_id, columns_by_id, uda_rows)

        _put_join_graph(
            cache_key, tables_by_id, joins, columns_by_id, uda_by_id,
        )
    return tables_by_id, joins, columns_by_id, uda_by_id


def _resolve_required_and_base_tables(
    bound_query: BoundQuery,
    columns_by_id: dict,
    tables_by_id: dict,
    uda_by_id: dict,
    dimensions_by_name: dict,
    filter_dim_names: set,
    order_col_names: set,
    _order_measures: list,
    calc_ref_measures_by_name: dict,
    _sa_default_dates: Iterable[tuple[str, Any]],
    _sa_has_time_in_grain: bool,
    joins: Iterable[Any] = (),
    measure_predicate_measures: Iterable[Any] = (),
    fact_group_table_ids: set[Any] | None = None,
    fact_group_anchor: Any | None = None,
    selected_table_occurrences: Mapping[Any, Any] | None = None,
    required_column_ids: Iterable[Any] = (),
) -> tuple:
    """Resolve the required physical tables and the base table.

    Returns ``(required_table_ids, base_table)``; raises
    ``SemanticBindingError`` when no physical table can be mapped.
    """
    def _table_for_id(table_id: Any) -> ModelTable | None:
        table = lookup_selected_table_occurrence(
            table_id,
            tables_by_id,
            selected_table_occurrences or {},
        )
        if table is None and fact_group_table_ids is not None and table_id is not None:
            raise SemanticBindingError(
                "Cannot rewrite composed source SQL: a requested physical "
                f"table occurrence {table_id!r} is outside the selected fact group."
            )
        return table

    def _table_for_column(column_id: Any) -> ModelTable | None:
        col = columns_by_id.get(column_id)
        return _table_for_id(col.model_table_id) if col else None

    def _table_ids_for_dimension(dim: Any) -> list[Any]:
        if not dim:
            return []
        source_col_id = getattr(dim, "source_column_id", None)
        if source_col_id:
            table = _table_for_column(source_col_id)
            return [table.id] if table is not None else []
        uda_id = getattr(dim, "user_defined_attribute_id", None)
        if uda_id:
            uda = uda_by_id.get(uda_id)
            table = _table_for_id(uda.table_id) if uda else None
            return [table.id] if table is not None else []
        calc_table_ids = getattr(dim, "calc_expression_tables", None) or []
        resolved: list[Any] = []
        for table_id in calc_table_ids:
            table = _table_for_id(table_id)
            if table is not None:
                resolved.append(table.id)
        return resolved

    def _table_for_dimension(dim: Any) -> ModelTable | None:
        table_ids = _table_ids_for_dimension(dim)
        return _table_for_id(table_ids[0]) if table_ids else None

    def _table_for_measure(measure: Any) -> ModelTable | None:
        if not measure:
            return None
        source_col_id = getattr(measure, "source_column_id", None)
        if source_col_id:
            return _table_for_column(source_col_id)
        uda_id = getattr(measure, "user_defined_attribute_id", None)
        if uda_id:
            uda = uda_by_id.get(uda_id)
            return _table_for_id(uda.table_id) if uda else None
        return None

    required_table_ids: set[Any] = set()
    for column_id in required_column_ids:
        table = _table_for_column(column_id)
        if table is None:
            raise SemanticBindingError(
                "Cannot resolve the required physical column for a time variant."
            )
        required_table_ids.add(table.id)
    for dim in bound_query.resolved_dimensions:
        required_table_ids.update(_table_ids_for_dimension(dim))
    having = getattr(bound_query, "resolved_having", None)
    if having is not None and getattr(bound_query.logical_query, "having_raw", None):
        for dim in having.dimensions.values():
            required_table_ids.update(_table_ids_for_dimension(dim))
    for meas in bound_query.resolved_measures:
        tbl = _table_for_measure(meas)
        if tbl:
            required_table_ids.add(tbl.id)
    # Bug-9824: a measure used only by a grouped predicate still contributes
    # its source table/column to the source route. It is not in the SELECT
    # measure list, but its aggregate expression must be rendered in HAVING.
    for meas in measure_predicate_measures:
        tbl = _table_for_measure(meas)
        if tbl:
            required_table_ids.add(tbl.id)
    # Phase 4A — pull in tables referenced by calculated measures' base
    # measures so the JOIN planner sees them.
    for _ref_meas in calc_ref_measures_by_name.values():
        tbl = _table_for_measure(_ref_meas)
        if tbl:
            required_table_ids.add(tbl.id)
    for dim_name in filter_dim_names:
        dim = dimensions_by_name.get(dim_name)
        required_table_ids.update(_table_ids_for_dimension(dim))
    # ORDER BY columns may reference tables not in SELECT — include them.
    for dim_name in order_col_names:
        dim = dimensions_by_name.get(dim_name)
        required_table_ids.update(_table_ids_for_dimension(dim))
    for meas in _order_measures:
        tbl = _table_for_measure(meas)
        if tbl:
            required_table_ids.add(tbl.id)

    # Semi-additive (Bug-10929): the table of each measure's default date
    # dimension joins the plan so the per-date totals can be built.
    #
    # Bug-7192: the table is needed at ALL grains, not only when a date is in
    # the GROUP BY. A grand total or a grouping by region still returns the
    # balance of the last date, and that date lives on this table.
    for _sa_kind, _sa_ref in _sa_default_dates or ():
        if _sa_kind == "column":
            _sa_table = _table_for_column(_sa_ref)
        else:
            _sa_uda = uda_by_id.get(_sa_ref)
            _sa_table = _table_for_id(_sa_uda.table_id) if _sa_uda else None
        if _sa_table:
            required_table_ids.add(_sa_table.id)

    if fact_group_table_ids is not None:
        outside_group = required_table_ids - fact_group_table_ids
        if outside_group:
            raise SemanticBindingError(
                "Cannot rewrite composed source SQL: the selected fact group "
                "does not bind every requested source table."
            )
        if fact_group_anchor is not None:
            required_table_ids.add(fact_group_anchor.id)

    # Bug-8615 / G3: deployed population-defining joins belong to the source
    # row population even when projection, filters, and ordering do not name
    # their far table.  Keep this closure shared with aggregate and pocket
    # consumers.  Unknown participation stays elidable; malformed mandatory
    # endpoints refuse the source route rather than silently widening it.
    _required_with_population = augment_required_table_ids(
        required_table_ids,
        joins,
        table_ids=tables_by_id,
    )
    if _required_with_population is None:
        raise SemanticBindingError(
            "Cannot resolve source SQL: deployed population-defining join "
            "has an unknown or malformed graph endpoint."
        )
    required_table_ids = _required_with_population

    if not required_table_ids:
        # Phase 2 fail-loud (Finding 3): the query references columns,
        # measures, or dimensions but none could be mapped to a physical
        # source table.  Returning the raw (semantic) query would skip
        # physical-name substitution and leak semantic names to the source.
        raise SemanticBindingError(
            "Cannot rewrite query to source SQL: the query references "
            "columns or measures but none could be mapped to a physical "
            "source table."
        )

    base_table = fact_group_anchor
    if base_table is None and fact_group_table_ids is not None:
        from shared.semantic.graph_order import is_fact_table, pick_anchor_table

        member_ids = {str(table_id) for table_id in fact_group_table_ids}
        if sum(
            is_fact_table(table)
            for table_id, table in tables_by_id.items()
            if str(table_id) in member_ids
        ) > 1:
            # A first-projected-measure base changes mixed outer/inner join
            # association when SELECT fields are reordered. Choose from this
            # request's required graph using the existing canonical rule.
            base_table = pick_anchor_table(
                tables_by_id[table_id]
                for table_id in required_table_ids
                if table_id in tables_by_id
            )
    for meas in bound_query.resolved_measures:
        if base_table is not None:
            break
        base_table = _table_for_measure(meas)
        if base_table:
            break
    # Calculated measures have no source_column_id themselves; fall back to
    # any referenced base measure so queries against only calculated
    # measures (no dims, no regular measures) still pick a fact table.
    if base_table is None:
        for ref_meas in calc_ref_measures_by_name.values():
            base_table = _table_for_measure(ref_meas)
            if base_table:
                break
    if base_table is None:
        for meas in measure_predicate_measures:
            base_table = _table_for_measure(meas)
            if base_table:
                break
    # __row_count has no source_column_id so the measure loop yields nothing.
    # Pick the first fact table from tables_by_id to avoid falling through to
    # a dimension table (which counts dimension rows, not fact rows). (Bug-119)
    if base_table is None:
        if any(m.name == "__row_count" for m in bound_query.resolved_measures):
            # Bug-8605: the shared fact test, so COUNT(*) cannot disagree with
            # the anchor rule about which row is the fact table.
            from shared.semantic.graph_order import is_fact_table

            for _tbl in tables_by_id.values():
                if is_fact_table(_tbl):
                    base_table = _tbl
                    break
    if base_table is None:
        for dim in bound_query.resolved_dimensions:
            base_table = _table_for_dimension(dim)
            if base_table:
                break
    if base_table is None:
        for dim_name in filter_dim_names:
            dim = dimensions_by_name.get(dim_name)
            base_table = _table_for_dimension(dim)
            if base_table:
                break
    # ORDER BY-only measures may be the only table reference.
    if base_table is None:
        for meas in _order_measures:
            base_table = _table_for_measure(meas)
            if base_table:
                break
    if base_table is None:
        for dim_name in order_col_names:
            dim = dimensions_by_name.get(dim_name)
            if dim:
                base_table = _table_for_dimension(dim)
                if base_table:
                    break
    if base_table is None:
        # Phase 2 fail-loud (Finding 3): no base (fact/dimension) table
        # could be resolved for the requested measures and dimensions.
        raise SemanticBindingError(
            "Cannot rewrite query to source SQL: no base (fact or "
            "dimension) table could be resolved for the requested "
            "measures and dimensions."
        )

    return required_table_ids, base_table
