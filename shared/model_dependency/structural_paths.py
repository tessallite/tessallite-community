"""Differential join reachability over the tables of each declared fact group."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Generic, Mapping, TypeVar

from .snapshot import ModelDependencySnapshot, RelationshipRow
from .types import NodeKey

_ObjectKey = TypeVar("_ObjectKey", str, NodeKey)


@dataclass(frozen=True)
class TablePathRequirement:
    anchor: str
    tables: tuple[str, ...]
    group_tables: frozenset[str] | None = None


@dataclass(frozen=True)
class RelationshipImpact(Generic[_ObjectKey]):
    hard_break_object_ids: tuple[_ObjectKey, ...]
    soft_degrade_object_ids: tuple[_ObjectKey, ...]
    witness_path: tuple[str, ...]


def _table_graph(relationships: tuple[RelationshipRow, ...]) -> dict[str, set[str]]:
    adjacency: dict[str, set[str]] = {}
    for relationship in relationships:
        if not relationship.predicate_usable:
            continue
        adjacency.setdefault(relationship.left_table_id, set()).add(relationship.right_table_id)
        adjacency.setdefault(relationship.right_table_id, set()).add(relationship.left_table_id)
    return adjacency


@dataclass(frozen=True)
class _Reachability:
    distance: dict[str, int]
    parent: dict[str, str]

    def path_to(self, table: str) -> tuple[str, ...]:
        path = [table]
        while path[-1] in self.parent:
            path.append(self.parent[path[-1]])
        return tuple(reversed(path))


def _paths(adjacency: dict[str, set[str]], anchor: str, scope: frozenset[str] | None) -> _Reachability:
    """Keep a shortest-path tree and reconstruct a witness only when needed."""
    distance = {anchor: 0}
    parent: dict[str, str] = {}
    pending = deque([anchor])
    while pending:
        table = pending.popleft()
        for neighbour in sorted(adjacency.get(table, ())):
            if neighbour not in distance and (scope is None or neighbour in scope):
                distance[neighbour] = distance[table] + 1
                parent[neighbour] = table
                pending.append(neighbour)
    return _Reachability(distance, parent)


def relationship_removal_impact(
    snapshot: ModelDependencySnapshot,
    relationship_id: str,
    *,
    object_required_tables: Mapping[_ObjectKey, tuple[TablePathRequirement, ...]],
) -> RelationshipImpact[_ObjectKey]:
    """Use the same reachability calculation as an endpoint change."""
    relationships = snapshot.relationships
    return relationship_change_impact(
        relationships, tuple(row for row in relationships if row.id != relationship_id),
        object_required_tables=object_required_tables,
    )


def relationship_change_impact(
    baseline_relationships: tuple[RelationshipRow, ...],
    proposed_relationships: tuple[RelationshipRow, ...],
    *,
    object_required_tables: Mapping[_ObjectKey, tuple[TablePathRequirement, ...]],
) -> RelationshipImpact[_ObjectKey]:
    before = _table_graph(baseline_relationships)
    after = _table_graph(proposed_relationships)
    paths_by_group: dict[tuple[str, frozenset[str] | None], tuple[_Reachability, _Reachability]] = {}
    hard = []
    soft = []
    witness: tuple[str, ...] = ()

    for object_key, requirements in object_required_tables.items():
        lost = False
        longer_path = False
        for requirement in requirements:
            group = requirement.anchor, requirement.group_tables
            if group not in paths_by_group:
                paths_by_group[group] = _paths(before, *group), _paths(after, *group)
            baseline_paths, proposed_paths = paths_by_group[group]
            # An already invalid binding can't be broken again by this edit.
            if not all(table in baseline_paths.distance for table in requirement.tables):
                continue
            missing = next((table for table in requirement.tables if table not in proposed_paths.distance), None)
            if missing is not None:
                lost = True
                witness = witness or baseline_paths.path_to(missing)
            elif any(baseline_paths.distance[table] != proposed_paths.distance[table] for table in requirement.tables):
                longer_path = True
        if lost:
            hard.append(object_key)
        elif longer_path:
            soft.append(object_key)

    return RelationshipImpact(tuple(hard), tuple(soft), witness)
