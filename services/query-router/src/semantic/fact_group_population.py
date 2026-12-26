"""Adapt selected source plans to the existing row-population proof.

Aliases are validated before physical endpoints are expressed as canonical
column IDs. This is a request-local adapter, not a stored identity or planner.
"""
from __future__ import annotations

from typing import Any, Sequence

from shared.semantic.join_planner import AmbiguousJoinPath, JoinStep, plan_join_tree
from shared.semantic.join_population_serving import (
    POPULATION_PARTICIPATION_POPULATION_DEFINING,
    normalized_population_participation,
    population_defining_join_rows,
)
from shared.semantic.model_table_alias import (
    ModelTableAliasError,
    resolve_selected_table_occurrences,
)
from src.routing.pocket_population import JoinEdge, ModelJoinGraph, population_proven


def source_population_plan(candidate: Any) -> list[JoinStep] | None:
    """Reuse the shared plan only if it includes every declared population edge."""
    try:
        steps = plan_join_tree(
            candidate.base_table.id, candidate.required_table_ids,
            candidate.joins, table_ids=candidate.tables_by_id,
        )
    except AmbiguousJoinPath:
        return None
    mandatory = population_defining_join_rows(candidate.joins)
    if steps is None or mandatory is None:
        return None
    planned_join_ids = {str(step.join.id) for step in steps}
    if any(str(join.id) not in planned_join_ids for join in mandatory):
        return None
    return steps


def source_candidates_have_same_population(
    candidates: Sequence[Any], *, tables_by_id: dict, columns_by_id: dict,
) -> bool:
    """Prove every source candidate equal using validated physical leaves.

    The caller supplies graphs prepared from one pinned bound request and one
    effective security predicate. A shared family name, row count, fingerprint
    or route cost never substitutes for a population proof.
    """
    if len(candidates) < 2:
        return False
    plans: list[tuple[frozenset[str], frozenset[JoinEdge], frozenset[str], frozenset[JoinEdge]]] = []
    canonical_column_owners: dict[str, str] = {}
    for candidate in candidates:
        steps = source_population_plan(candidate)
        if steps is None:
            return False
        actual_tables = {candidate.base_table.id} | {step.to_table_id for step in steps}
        try:
            canonical_columns, canonical_tables = resolve_selected_table_occurrences(
                tables_by_id, columns_by_id, actual_tables,
            )
        except ModelTableAliasError:
            return False
        table_ids = {
            str(actual.id): str(canonical_id)
            for canonical_id, actual in canonical_tables.items()
        }
        column_ids = {
            str(actual.id): str(canonical_id)
            for canonical_id, actual in canonical_columns.items()
        }
        for canonical_id, actual_column in canonical_columns.items():
            owner = table_ids.get(str(actual_column.model_table_id))
            if owner is None:
                return False
            canonical_column_owners[str(canonical_id)] = owner
        edges: set[JoinEdge] = set()
        for step in steps:
            join = step.join
            left = table_ids.get(str(join.left_table_id))
            right = table_ids.get(str(join.right_table_id))
            left_column = column_ids.get(str(join.left_column_id))
            right_column = column_ids.get(str(join.right_column_id))
            if None in (left, right, left_column, right_column):
                return False
            if canonical_column_owners.get(left_column) != left or canonical_column_owners.get(right_column) != right:
                return False
            edges.add(JoinEdge(
                left_table_id=left, right_table_id=right,
                left_column_id=left_column, right_column_id=right_column,
                join_type=join.join_type,
                population_participation=normalized_population_participation(join),
            ))
        mandatory_edges = frozenset(
            edge for edge in edges
            if edge.population_participation == POPULATION_PARTICIPATION_POPULATION_DEFINING
        )
        security_owners = frozenset(
            table_ids[str(owner)] for owner in candidate.security_owner_table_ids
        )
        plans.append((frozenset(table_ids.values()), frozenset(edges), security_owners, mandatory_edges))

    reference_tables, reference_edges, reference_security, reference_mandatory = plans[0]
    for plan_tables, plan_edges, security_owners, mandatory_edges in plans[1:]:
        if security_owners != reference_security or mandatory_edges != reference_mandatory:
            return False
        graph = ModelJoinGraph(
            table_ids=reference_tables | plan_tables,
            edges=tuple(reference_edges | plan_edges),
            table_id_by_column_id=canonical_column_owners,
        )
        common = reference_tables & plan_tables
        if not population_proven(graph=graph, query_table_ids=common, plan_table_ids=reference_tables):
            return False
        if not population_proven(graph=graph, query_table_ids=common, plan_table_ids=plan_tables):
            return False
    return True
