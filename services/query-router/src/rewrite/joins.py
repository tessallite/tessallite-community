"""Join-clause construction for the query rewriter.

Builds the JOIN graph traversal and FROM clause (PostgreSQL-canonical) and the
diagnostic message raised when a hierarchy path cannot be joined.

Extracted from query_rewriter.py (Phase 3 decomposition); behaviour-identical.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Sequence

from sqlglot import exp

from shared.connector_qualify import (
    CONNECTOR_TO_SQLGLOT, coerce_join_types, column_node, identifier_node, join_on, registered_relation,
)
from shared.semantic.join_keyword import join_keyword as _join_keyword  # noqa: F401 -- re-exported
from shared.semantic.join_keyword import join_node
from shared.semantic.join_planner import AmbiguousJoinPath, plan_join_tree
from shared.semantic.join_population_serving import population_defining_join_rows
from shared.semantic.join_predicate import join_predicate
from src.ir.logical_query import SemanticBindingError



def _coerce_join_pair(
    lhs_expr: str | exp.Expression, lhs_type: str | None,
    rhs_expr: str | exp.Expression, rhs_type: str | None,
) -> tuple[str | exp.Expression, str | exp.Expression]:
    """Truncate the TIMESTAMP side to DATE when joining DATE to TIMESTAMP columns.

    Delegates to ``shared.connector_qualify.coerce_join_types`` — the single
    source of truth for cross-type join coercion. Node operands return nodes.
    """
    return coerce_join_types(lhs_expr, lhs_type, rhs_expr, rhs_type)


def _join_step(
    join: Any, flipped: bool, table: Any, alias: str,
    lhs_alias: str, lhs_col: Any, rhs_alias: str, rhs_col: Any,
) -> exp.Join:
    """One ``<join> <table> AS <alias> ON <lhs> = <rhs>`` as SQLGlot nodes."""
    return join_node(
        getattr(join, "join_type", None), flipped=flipped,
        table=_relation(table, alias),
        on=join_on(
            column_node(lhs_alias, lhs_col.column_name, strip_existing=False),
            getattr(lhs_col, "data_type", None),
            column_node(rhs_alias, rhs_col.column_name, strip_existing=False),
            getattr(rhs_col, "data_type", None),
        ),
    )


def _relation(table: Any, alias: str) -> exp.Table:
    """The registered table's own relation under its query alias.

    The physical name always resolves through the one registered-relation
    resolver.
    """
    return registered_relation(table.physical_name, identifier_node(alias, strip_existing=False))


def _from_clause_sql(base: exp.Table, join_nodes: list[exp.Join]) -> str:
    """Render the FROM items (base table and joins) as PostgreSQL-canonical SQL."""
    select = exp.select("*").from_(base)
    select.set("joins", join_nodes)
    return select.sql(dialect="postgres").removeprefix("SELECT * FROM ")


def _build_joined_from_clause(
    *,
    base_table_id: Any,
    required_table_ids: set[Any],
    joins: list[Any],
    tables_by_id: dict[Any, Any],
    columns_by_id: dict[Any, Any],
    alias_by_table_id: dict[Any, str],
    connector: str = "postgresql",
    preferred_join_ids: Sequence[str] | None = None,
    selected_joins: list[Any] | None = None,
    source_tables: dict[Any, Any] | None = None,
    allow_disconnected: bool = False,
) -> str | None:
    base_table = tables_by_id.get(base_table_id)
    if not base_table:
        return None

    # The FROM clause is PostgreSQL-canonical; sqlglot translates it at the
    # one final boundary. A connector-native caller would mix quoting styles.
    if CONNECTOR_TO_SQLGLOT.get(connector, "postgres") != "postgres":
        raise ValueError(f"The FROM builder emits PostgreSQL-canonical SQL, not {connector!r}.")

    try:
        plan = plan_join_tree(
            base_table_id, required_table_ids, joins,
            table_ids=tables_by_id, preferred_join_ids=preferred_join_ids,
            allow_disconnected=allow_disconnected,
        )
    except AmbiguousJoinPath as exc:
        def describe(path):
            table_ids = [path[0].from_table_id, *(step.to_table_id for step in path)]
            return " → ".join(getattr(tables_by_id[table_id], "alias", None) or str(table_id) for table_id in table_ids)

        first, second = describe(exc.first), describe(exc.second)
        if first == second:
            step_a, step_b = next((a, b) for a, b in zip(exc.first, exc.second) if a.join is not b.join)
            first += f" (relationship {step_a.join.id})"
            second += f" (relationship {step_b.join.id})"
        required_path = bool(population_defining_join_rows(step.join for step in [*exc.first, *exc.second]))
        explanation = "The paths include a population-defining join. " if required_path else ""
        raise SemanticBindingError(
            f"Ambiguous join path. Two join paths can answer this query: {first} and {second}. "
            f"{explanation}"
            "Choose a relationship path or give each role its own table alias in the model.",
            reason="ambiguous_join_path",
        ) from exc
    if plan is None:
        return None

    base = _relation(base_table, alias_by_table_id[base_table_id])
    join_nodes: list[exp.Join] = []
    rendered_tables = {base_table_id: base_table}
    rendered_joins: list[Any] = []
    for step in plan:
        table_id, join, next_table_id = step.from_table_id, step.join, step.to_table_id
        next_table = tables_by_id[next_table_id]
        if next_table_id not in alias_by_table_id:
            alias_by_table_id[next_table_id] = next_table.alias or f"t_{len(alias_by_table_id)}"
        if getattr(join, "key_pairs", None) is not None:
            pairs = getattr(join, "resolved_key_pairs", None)
            if not pairs:
                raise SemanticBindingError("A join on this query's path has an invalid key definition.")
            alias = alias_by_table_id[next_table_id]
            join_nodes.append(join_node(
                join.join_type, flipped=step.flipped,
                table=_relation(next_table, alias),
                on=join_predicate(
                    pairs, alias_by_table_id[join.left_table_id], alias_by_table_id[join.right_table_id],
                ),
            ))
            rendered_tables[next_table_id] = next_table
            rendered_joins.append(join)
            continue
        current_col_id = join.left_column_id if join.left_table_id == table_id else join.right_column_id
        next_col_id = join.right_column_id if join.left_table_id == table_id else join.left_column_id
        current_col = columns_by_id.get(current_col_id)
        next_col = columns_by_id.get(next_col_id)
        if not current_col or not next_col:
            return None
        join_nodes.append(_join_step(
            join, step.flipped, next_table, alias_by_table_id[next_table_id],
            alias_by_table_id[table_id], current_col, alias_by_table_id[next_table_id], next_col,
        ))
        rendered_tables[next_table_id] = next_table
        rendered_joins.append(join)

    if selected_joins is not None:
        selected_joins.extend(rendered_joins)
    if source_tables is not None:
        source_tables.update(rendered_tables)
    return _from_clause_sql(base, join_nodes)


# Bug-7018 / Bug-7775 / Bug-8628: the join-type vocabulary and the flip rule
# now live in ONE place for every SQL builder —
# ``shared/semantic/join_keyword.py``, imported as ``_join_keyword`` at the top
# of this module. This module keeps the name (``query_rewriter`` re-exports it
# and the Bug-7775 suite imports it) but no longer owns a second copy of the
# logic: the CTAS builder in ``shared/semantic/sql_builder.py`` had drifted to
# a flat, flip-blind map and materialised the opposite row population to what
# this route served. See
# docs/architecture/architecture_join-orientation-and-cardinality.md
# (invariant 1: one join-keyword function, not two).


def _missing_join_error_message(
    *,
    base_table_id: Any,
    required_table_ids: set[Any],
    joins: list[Any],
    tables_by_id: dict[Any, Any],
) -> str:
    adjacency: dict[Any, list[Any]] = defaultdict(list)
    for join in joins:
        adjacency[join.left_table_id].append(join.right_table_id)
        adjacency[join.right_table_id].append(join.left_table_id)

    reachable: set[Any] = {base_table_id}
    queue: list[Any] = [base_table_id]
    while queue:
        current = queue.pop(0)
        for nxt in adjacency.get(current, []):
            if nxt in reachable:
                continue
            reachable.add(nxt)
            queue.append(nxt)

    missing = sorted(required_table_ids - reachable, key=str)
    if not missing:
        return "Cannot resolve hierarchy path. Missing join between required hierarchy tables."

    base_table = tables_by_id.get(base_table_id)
    missing_table = tables_by_id.get(missing[0])
    base_name = (
        (base_table.alias or base_table.physical_name)
        if base_table is not None
        else str(base_table_id)
    )
    missing_name = (
        (missing_table.alias or missing_table.physical_name)
        if missing_table is not None
        else str(missing[0])
    )
    return f"Cannot resolve hierarchy path. Missing join between '{base_name}' and '{missing_name}'."
