"""Source-path join graph: which joins keep each row at most once, which tables own the security columns, and the table set a source query depends on (Bug-5171: split out of ``source_sql``)."""
from __future__ import annotations

from shared.security.predicate_compiler import SecurityColumnOwner

from typing import Any, NamedTuple, Sequence
from shared.connector_qualify import registered_relation
from shared.security.predicate_compiler import _physical_table_token
from shared.semantic.join_population_serving import augment_required_table_ids
from src.ir.logical_query import (
    BoundQuery,
    SemanticBindingError,
)
from src.rewrite.joins import (
    _build_joined_from_clause,
)
from src.rewrite.table_resolution import (
    bind_selected_fact_group_graph,
    _resolve_required_and_base_tables,
    lookup_selected_table_occurrence,
)
from src.rewrite.source_dependencies import (
    _SourceDependencies,
)


class SecurityOwnerMultipliesRows(SemanticBindingError):
    """The row-security owner is reachable from the query base only through a
    join that multiplies rows. The rewrite reports it as a binding refusal; the
    router turns it into the row-security refusal (owner, 15 Dec 2026)."""


def _edge_preserves_rows_from(
    join: Any,
    from_table_id: Any,
    tables_by_id: dict[Any, Any],
    columns_by_id: dict[Any, Any] | None = None,
) -> bool:
    """Does traversing ``join`` away from ``from_table_id`` keep every row of
    the ``from`` side at most once (a to-one step)?

    Evidence is read in this order and the first that decides wins:

    1. Declared cardinality through :func:`edge_cardinality`, the one place
       that also coerces a legacy ``many_to_one`` token parked in ``join_type``
       (architecture_join-orientation-and-cardinality.md invariant 4): a legacy
       row is classified, never rejected.  ``many_to_one`` preserves
       left->right; ``one_to_many`` preserves right->left; ``one_to_one``
       preserves both; ``many_to_many`` preserves neither.  A declaration the
       data does not keep is a warning of the publish check, never a refusal
       here (constitution 7.17).
    2. Key metadata (invariant 5): far-side join columns that hold the whole
       primary key prove to-one; a near-side primary key joined to a non-key far
       column proves the far side is the many side.
    3. Otherwise the step is undeclared.  It is accepted unless the far table
       is the model's fact table: a fact-to-dimension edge is the star-schema
       to-one step every governed model has relied on and deployed models
       carry many such edges with neither cardinality nor keys declared, while
       an undeclared edge INTO the anchor fact from a non-anchor relation is
       structurally the many side (Bug-9930).  An undeclared edge into a
       measure-bearing non-fact relation is not provable here; declaring its
       cardinality or keys makes rule 1 or 2 decide it.
    """
    from shared.semantic.graph_order import is_fact_table
    from shared.semantic.join_keyword import edge_cardinality
    from shared.semantic.join_predicate import joined_key_is_declared

    left_id = getattr(join, "left_table_id", None)
    right_id = getattr(join, "right_table_id", None)
    if from_table_id == left_id:
        far_id, forward = right_id, True
        near_col_id = getattr(join, "left_column_id", None)
    elif from_table_id == right_id:
        far_id, forward = left_id, False
        near_col_id = getattr(join, "right_column_id", None)
    else:
        return False
    cardinality = edge_cardinality(join)
    if cardinality == "many_to_one":
        return forward
    if cardinality == "one_to_many":
        return not forward
    if cardinality == "one_to_one":
        return True
    if cardinality == "many_to_many":
        return False
    declared = [
        col.id for col in (columns_by_id or {}).values()
        if col.model_table_id == far_id and getattr(col, "is_primary_key", False)
    ]
    if joined_key_is_declared(
        join, declared, side=1 if forward else 0, resolved_pairs=getattr(join, "resolved_key_pairs", None),
    ):
        return True
    if getattr(join, "key_pairs", None) is not None:
        return False
    if columns_by_id:
        near_col = columns_by_id.get(near_col_id)
        if near_col is not None and getattr(near_col, "is_primary_key", False):
            return False
    far = tables_by_id.get(far_id)
    return far is not None and not is_fact_table(far)

def _row_preserving_reachable(
    base_table_id: Any,
    joins: Sequence[Any],
    tables_by_id: dict[Any, Any],
    columns_by_id: dict[Any, Any] | None = None,
) -> set[Any]:
    """Tables reachable from ``base_table_id`` over to-one steps only, i.e.
    relations that can be joined without multiplying the base's rows."""
    reachable: set[Any] = {base_table_id}
    queue: list[Any] = [base_table_id]
    while queue:
        current = queue.pop(0)
        for join in joins:
            if current not in (
                getattr(join, "left_table_id", None),
                getattr(join, "right_table_id", None),
            ):
                continue
            if not _edge_preserves_rows_from(join, current, tables_by_id, columns_by_id):
                continue
            nxt = (
                join.right_table_id
                if join.left_table_id == current
                else join.left_table_id
            )
            if nxt not in reachable:
                reachable.add(nxt)
                queue.append(nxt)
    return reachable

def _is_alias_occurrence_of(table: Any, parent: Any, parent_id: Any) -> bool:
    """True when ``table`` is a dimension alias reading ``parent``'s physical rows."""
    return bool(
        table is not None
        and parent is not None
        and str(getattr(table, "alias_of_table_id", "")) == str(parent_id)
        and all(
            getattr(table, field, None) == getattr(parent, field, None)
            for field in ("source_id", "physical_name", "table_type")
        )
    )


def _resolve_security_owner_table_ids(
    security_column_owners: Sequence[SecurityColumnOwner] | None,
    tables_by_id: dict[Any, Any],
    *,
    joins: Sequence[Any] | None = None,
    base_table_id: Any = None,
    columns_by_id: dict[Any, Any] | None = None,
    allow_fanout: bool = False,
    preferred_owner_table_ids: set[Any] | None = None,
) -> set[Any]:
    """Resolve compiled RLS owners to the deployed model graph.

    ``CompiledPredicate.security_column_owners`` carries a pinned table ID
    for scoped policies and preserves full physical qualification for SQL
    scan matching. Legacy entries without an ID require a unique graph owner.  Entries for each security column are ordered
    candidates.  The first candidate that maps uniquely into this graph is
    the owner to require; absent candidates are skipped because the injector
    applies the same ordered-fallback rule to aliases that are actually
    scanned.  A candidate that maps to multiple graph tables is unsafe to
    choose.

    An owner token must resolve to exactly one model-graph table.  Returning a
    best-effort table, or silently choosing between duplicate physical tokens,
    would let the injector qualify the predicate against a different relation
    from the one the security compiler proved.  Callers therefore receive a
    typed error and fail closed when the mapping is not unique.

    Bug-9930 / F-R2-02: when ``joins`` and ``base_table_id`` are supplied, a
    candidate is usable only if the base can reach it over to-one steps
    (:func:`_row_preserving_reachable`).  Joining an owner that is reachable
    only across a many side -- another fact through a conformed dimension --
    repeats every base row once per owner row before aggregation, so a fully
    admitted principal receives an inflated total.  Such a candidate is skipped
    in favour of the next ordered owner; when none remains the query fails
    closed with the same typed refusal as an absent owner.  Both routes
    (source and raw) call this resolver, so they refuse the same shapes.

    The exact multi-fact source finalizer may set ``allow_fanout``: it retains
    each physical measure row through the secured population rather than
    aggregating this flat join. In that case the existing shared FROM builder
    must still prove an actual path to the owner. Default/raw callers retain
    the to-one requirement; unknown, ambiguous and disconnected owners refuse.
    """
    if not security_column_owners:
        return set()

    preserving: set[Any] | None = None
    if joins is not None and base_table_id is not None:
        preserving = _row_preserving_reachable(
            base_table_id, joins, tables_by_id, columns_by_id,
        )

    candidates_by_column: dict[str, list[tuple[str, str | None]]] = {}
    for owner in security_column_owners:
        if not isinstance(owner, (tuple, list)) or len(owner) not in (2, 3):
            raise SemanticBindingError(
                "Cannot resolve RLS security owner: owner metadata is malformed."
            )
        column_token = str(owner[0] or "").strip()
        physical_token = _physical_table_token(owner[1] or "")
        owner_id = str(owner[2]) if len(owner) == 3 and owner[2] else None
        if not column_token or not physical_token or (len(owner) == 3 and owner_id is None):
            raise SemanticBindingError(
                "Cannot resolve RLS security owner: owner metadata is incomplete."
            )
        candidates_by_column.setdefault(column_token.casefold(), []).append(
            (physical_token, owner_id)
        )

    table_ids_by_token: dict[str, list[Any]] = {}
    legacy_table_ids: dict[str, list[Any]] = {}
    table_ids_by_identity = {str(table_id): table_id for table_id in tables_by_id}
    for table_id, table in tables_by_id.items():
        token = _physical_table_token(getattr(table, "physical_name", "") or "")
        if token:
            table_ids_by_token.setdefault(token, []).append(table_id)
            # Legacy hints are usable only when the scoped graph proves one owner.
            try:
                name = registered_relation(token).name
            except ValueError:
                continue  # no usable relation, so no legacy hint can name it
            legacy_table_ids.setdefault(name, []).append(table_id)

    required_table_ids: set[Any] = set()
    for column_token, owner_tokens in candidates_by_column.items():
        selected_table_id = None
        multiplying_seen = False
        for owner_token, owner_id in owner_tokens:
            if owner_id is not None:
                selected = table_ids_by_identity.get(owner_id)
                matches = [selected] if selected is not None else []
                # A pinned owner read only through a dimension alias of it in
                # this graph binds to that occurrence: the alias scans the same
                # physical rows (Bug-11983).
                occurrences = [
                    table_id for table_id in tables_by_id
                    if str(getattr(tables_by_id[table_id], "alias_of_table_id", "") or "") == owner_id
                    and _physical_table_token(getattr(tables_by_id[table_id], "physical_name", "") or "") == owner_token
                ]
                if preferred_owner_table_ids is not None and selected not in preferred_owner_table_ids:
                    occurrences = [t for t in occurrences if t in preferred_owner_table_ids]
                elif selected is not None:
                    occurrences = []
                if len(occurrences) == 1:
                    matches = occurrences
            else:
                matches = table_ids_by_token.get(owner_token, []) or legacy_table_ids.get(owner_token, [])
            if len(matches) > 1 and preferred_owner_table_ids is not None:
                selected_matches = [
                    table_id for table_id in matches
                    if table_id in preferred_owner_table_ids
                ]
                if selected_matches:
                    matches = selected_matches
            if len(matches) > 1:
                raise SemanticBindingError(
                    "Cannot resolve RLS security owner: a physical owner table "
                    "is ambiguous in the model graph."
                )
            if len(matches) == 1:
                selected_alias_is_base = False
                if (
                    preferred_owner_table_ids is not None
                    and matches[0] in preferred_owner_table_ids
                ):
                    selected_alias_is_base = _is_alias_occurrence_of(
                        tables_by_id.get(matches[0]), tables_by_id.get(base_table_id), base_table_id,
                    )
                if (
                    preserving is not None
                    and matches[0] not in preserving
                    and not selected_alias_is_base
                ):
                    if allow_fanout and _build_joined_from_clause(
                        base_table_id=base_table_id,
                        required_table_ids={base_table_id, matches[0]},
                        joins=joins,
                        tables_by_id=tables_by_id,
                        columns_by_id=columns_by_id or {},
                        alias_by_table_id={key: f"t_{index}" for index, key in enumerate(sorted(tables_by_id, key=str))},
                        connector="postgresql",
                    ):
                        selected_table_id = matches[0]
                        break
                    # Present, but joinable only across a many side: the owner
                    # would multiply the base's rows. Try the next candidate.
                    multiplying_seen = True
                    continue
                selected_table_id = matches[0]
                break
        if selected_table_id is None:
            if multiplying_seen:
                raise SecurityOwnerMultipliesRows(
                    "Cannot resolve RLS security owner: the relation that owns "
                    "the row-security column is reachable from the query base "
                    "only through a join that would multiply its rows."
                )
            raise SemanticBindingError(
                "Cannot resolve RLS security owner: no ordered owner candidate "
                "is present in the model graph."
            )
        required_table_ids.add(selected_table_id)
    return required_table_ids

class _PopulationSourceGraph(NamedTuple):
    base_table_id: Any
    required_table_ids: set[Any]
    joins: list[Any]
    tables_by_id: dict[Any, Any]
    columns_by_id: dict[Any, Any]
    alias_by_table_id: dict[Any, str]

def _bind_no_column_source_graph(
    bound_query: BoundQuery, base_table: Any, tables_by_id: dict,
    joins: Sequence[Any], columns_by_id: dict,
    *, security_column_owners: Sequence[SecurityColumnOwner] | None = None,
    allow_fanout: bool = False,
) -> _SourceGraph:
    """Resolve the existing COUNT/constant source population for one scope."""
    graph_base = next(
        (
            table
            for table_id, table in tables_by_id.items()
            if str(table_id) == str(getattr(base_table, "id", ""))
        ),
        None,
    )
    if graph_base is None:
        graph_base = next(
            (
                table
                for table in tables_by_id.values()
                if str(getattr(table, "physical_name", ""))
                == str(getattr(base_table, "physical_name", ""))
            ),
            None,
        )
    if graph_base is None:
        raise SemanticBindingError(
            "Cannot rewrite no-column source SQL: base table is "
            "absent from the deployed graph."
        )
    (
        _fact_group_table_ids,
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
        referenced_table_ids={graph_base.id},
    )
    selected_base_table = lookup_selected_table_occurrence(
        graph_base.id,
        tables_by_id,
        selected_table_occurrences,
    )
    if selected_base_table is None:
        raise SemanticBindingError(
            "Cannot rewrite no-column source SQL: the base table "
            "is outside the selected fact group or ambiguous."
        )
    graph_base = selected_base_table
    scoped_table_tokens = {str(table_id) for table_id in tables_by_id}
    columns_by_id = {
        column_id: column
        for column_id, column in columns_by_id.items()
        if str(getattr(column, "model_table_id", None))
        in scoped_table_tokens
    }
    security_owner_table_ids = _resolve_security_owner_table_ids(
        security_column_owners, tables_by_id,
        joins=joins, base_table_id=graph_base.id,
        columns_by_id=columns_by_id,
        allow_fanout=allow_fanout,
    )
    required = augment_required_table_ids(
        {graph_base.id} | security_owner_table_ids,
        joins,
        table_ids=tables_by_id,
    )
    if required is None:
        raise SemanticBindingError(
            "Cannot rewrite no-column source SQL: malformed "
            "population-defining join graph."
        )
    return _SourceGraph(
        tables_by_id, joins, columns_by_id, selected_table_occurrences,
        required, graph_base, security_owner_table_ids,
    )

def _rendered_join_ids(joins: Sequence[Any]) -> list[str] | None:
    """Transport the renderer's evidence; missing legacy identity is unknown."""
    ids = [getattr(join, "id", None) for join in joins]
    return [str(value) for value in ids] if all(value is not None for value in ids) else None

class _SourceGraph(NamedTuple):
    """Selected source occurrences and the existing query-derived join base."""

    tables_by_id: Any
    joins: Any
    columns_by_id: Any
    selected_table_occurrences: Any
    required_table_ids: Any
    base_table: Any
    security_owner_table_ids: Any

def _bind_source_dependency_graph(
    bound_query: BoundQuery, dependencies: _SourceDependencies,
    tables_by_id: dict, joins: Sequence[Any], columns_by_id: dict, uda_by_id: dict,
    *, security_column_owners: Sequence[SecurityColumnOwner] | None = None,
    allow_fanout: bool = False,
) -> _SourceGraph:
    """Use the source base and row-preserving security rules for this scope."""
    col_ids = dependencies.col_ids
    uda_ids = dependencies.uda_ids
    dimensions_by_name = dependencies.dimensions_by_name
    filter_dim_names = dependencies.filter_dim_names
    predicate_measures = dependencies.predicate_measures
    order_col_names = dependencies.order_col_names
    _order_measures = dependencies.order_measures
    variant_anchor_ids = dependencies.variant_anchor_ids
    calc_ref_measures_by_name = dependencies.calc_ref_measures_by_name
    _sa_default_dates = dependencies.sa_default_dates
    _sa_has_time_in_grain = dependencies.sa_has_time_in_grain
    calc_expression_table_ids = dependencies.calc_expression_table_ids
    (
        fact_group_table_ids,
        fact_group_anchor,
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

    # Bug-9978: a dimension-only secured query defines the visible member set
    # from rows admitted by the security-owning relation. Starting at the
    # selected dimension makes that owner look like a one-to-many fan-out and
    # correctly trips the aggregate safety guard below, even though this query
    # has no measure to inflate. Resolve the owner first so a dimension-only
    # GROUP BY can start there when every selected relation is reachable over
    # to-one joins. If no owner has that safe outward path, keep the ordinary
    # base and let the existing resolver fail closed.
    dimension_only = not (
        bound_query.resolved_measures
        or calc_ref_measures_by_name
        or predicate_measures
        or _order_measures
    )
    unresolved_security_owner_ids = (
        _resolve_security_owner_table_ids(security_column_owners, tables_by_id)
        if dimension_only
        else set()
    )

    # Bug-9837: a grouped subtotal may roll a security dimension out of the
    # projection and GROUP BY while its compiled RLS predicate still belongs
    # to that dimension's physical relation.  Keep the proven owner relation
    # in the source join plan without projecting its security column.  The
    # existing injector then qualifies the predicate against the owner alias
    # and places it before aggregation.
    required_table_ids, base_table = _resolve_required_and_base_tables(
        bound_query,
        columns_by_id,
        tables_by_id,
        uda_by_id,
        dimensions_by_name,
        filter_dim_names,
        order_col_names,
        _order_measures,
        calc_ref_measures_by_name,
        _sa_default_dates,
        _sa_has_time_in_grain,
        measure_predicate_measures=predicate_measures,
        joins=joins,
        fact_group_table_ids=fact_group_table_ids,
        fact_group_anchor=fact_group_anchor,
        selected_table_occurrences=selected_table_occurrences,
        required_column_ids=variant_anchor_ids,
    )
    if dimension_only and unresolved_security_owner_ids:
        for owner_table_id in sorted(unresolved_security_owner_ids, key=str):
            preserving = _row_preserving_reachable(
                owner_table_id, joins, tables_by_id, columns_by_id,
            )
            if required_table_ids.issubset(preserving):
                base_table = tables_by_id[owner_table_id]
                break
    # Bug-9930: the owner is resolved AFTER the base is chosen so the resolver
    # can refuse an owner the base reaches only across a many side.
    security_owner_table_ids = _resolve_security_owner_table_ids(
        security_column_owners, tables_by_id,
        joins=joins, base_table_id=base_table.id,
        columns_by_id=columns_by_id,
        allow_fanout=allow_fanout,
    )
    if security_owner_table_ids:
        required_table_ids = augment_required_table_ids(
            required_table_ids | security_owner_table_ids,
            joins,
            table_ids=tables_by_id,
        )
        if required_table_ids is None:
            raise SemanticBindingError(
                "Cannot resolve source SQL: malformed join graph for an "
                "RLS security owner."
            )

    return _SourceGraph(
        tables_by_id,
        joins,
        columns_by_id,
        selected_table_occurrences,
        required_table_ids,
        base_table,
        security_owner_table_ids,
    )
