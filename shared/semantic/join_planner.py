"""Deterministic spanning-tree planner for the governed source relation.

The query router renders these steps for live queries and for aggregate
creation/refresh compiled through the same model path. Shortest paths select
the required table pairs, each of which needs a unique or explicitly chosen
relationship, and no required table may be reachable by a second unchosen
path. The selected tree is then attached in canonical order so path selection
does not reorder outer joins. Aliases, quoting and physical-name resolution
remain with the renderer.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from shared.semantic.graph_order import canonical_join_order
from shared.semantic.join_population_serving import population_defining_join_rows


@dataclass(frozen=True)
class JoinStep:
    """One edge of the planned tree: attach ``to_table_id`` to the already
    joined ``from_table_id`` through ``join``."""

    from_table_id: Any
    join: Any
    to_table_id: Any

    @property
    def flipped(self) -> bool:
        """True when the already-joined side is the modeller's RIGHT table, so
        the renderer must flip the declared join keyword (Bug-7775 / Bug-8628)."""
        return self.from_table_id == self.join.right_table_id


class AmbiguousJoinPath(ValueError):
    """A query can reach a required table through competing relationships.

    ``first`` and ``second`` are two complete paths to the same table;
    ``joins`` are the competing relationships the message names.
    """

    def __init__(
        self, first: Sequence[JoinStep], second: Sequence[JoinStep],
        *, competing: Sequence[Any] | None = None,
    ) -> None:
        self.first, self.second = list(first), list(second)
        if competing is None:
            first_ids = {id(step.join) for step in self.first}
            second_ids = {id(step.join) for step in self.second}
            competing = [
                *(step.join for step in self.first if id(step.join) not in second_ids),
                *(step.join for step in self.second if id(step.join) not in first_ids),
            ]
        self.joins = list(competing)
        parallel = len(self.first) == len(self.second) == 1 and (
            {self.first[0].from_table_id, self.first[0].to_table_id}
            == {self.second[0].from_table_id, self.second[0].to_table_id}
        )
        relationships = ", ".join(str(join.id) for join in self.joins)
        where = "connect the same two model tables" if parallel else "reach the same model table by different paths"
        super().__init__(
            f"Ambiguous join path. Relationships {relationships} {where}. Ask a modeller "
            "to choose a relationship path or define separate dimension aliases for the roles."
        )


def has_join_cycle(joins: Iterable[Any]) -> bool:
    """Whether the undirected graph has competing paths, including parallel edges."""
    parents = {}

    def root(table_id):
        while table_id in parents:
            table_id = parents[table_id]
        return table_id

    for row in joins:
        if isinstance(row, dict):
            left, right = row.get("left_table_id"), row.get("right_table_id")
        else:
            left, right = row.left_table_id, row.right_table_id
        if left is None or right is None or left == right:
            continue
        left_root, right_root = root(left), root(right)
        if left_root == right_root:
            return True
        parents[left_root] = right_root
    return False


def plan_join_tree(
    anchor_id: Any,
    required_table_ids: Iterable[Any],
    joins: Iterable[Any],
    *,
    table_ids: Iterable[Any] | None = None,
    preferred_join_ids: Sequence[str] | None = None,
    allow_disconnected: bool = False,
    for_diagnostics: bool = False,
) -> list[JoinStep] | None:
    """Plan the ordered joins that connect ``anchor_id`` to every required table.

    ``table_ids`` restricts the graph to known tables (a join naming a table the
    caller does not know is ignored). A saved path is attached first. An
    invalid saved path returns ``None``, as does an unreachable required table
    when disconnected fields are disallowed. Raise ``AmbiguousJoinPath`` if a
    needed pair has competing joins without a saved choice, or if a required
    table is reachable by a second path that the plan does not choose. The
    fact-group assistant alone can request a reference tree to compare
    alternative paths.
    """
    known = set(table_ids) if table_ids is not None else None
    ordered_joins = [
        j for j in canonical_join_order(list(joins))
        if known is None or (j.left_table_id in known and j.right_table_id in known)
    ]
    adjacency: dict[Any, dict[Any, list[Any]]] = {}
    for join in ordered_joins:
        left, right = join.left_table_id, join.right_table_id
        adjacency.setdefault(left, {}).setdefault(right, []).append(join)
        if left != right:
            adjacency.setdefault(right, {}).setdefault(left, []).append(join)

    steps = []
    if preferred_join_ids:
        joins_by_id = {str(getattr(join, "id", "")): join for join in ordered_joins}
        try:
            preferred = [joins_by_id[str(join_id)] for join_id in preferred_join_ids]
        except KeyError:
            return None
        steps = _preferred_steps(anchor_id, preferred)
        if steps is None:
            steps = _preferred_steps(anchor_id, reversed(preferred))
        if steps is None:
            return None
        for step in steps:
            alternatives = adjacency[step.from_table_id][step.to_table_id]
            if len(alternatives) > 1:
                # A saved choice may not omit a parallel population-defining join.
                mandatory = population_defining_join_rows(alternatives)
                omitted = [join for join in mandatory or () if join is not step.join]
                if mandatory is None or omitted:
                    other = next(join for join in alternatives if join is not step.join)
                    raise AmbiguousJoinPath(
                        [step], [JoinStep(step.from_table_id, other, step.to_table_id)],
                        competing=alternatives,
                    )

    prefix = [anchor_id, *(step.to_table_id for step in steps)]
    joined = dict.fromkeys(prefix)
    required = set(required_table_ids)
    pending = required - joined.keys()
    paths: dict[Any, JoinStep] = {}

    while pending:
        path = _path_to_required(joined, pending, adjacency, for_diagnostics=for_diagnostics)
        if not path:
            if not allow_disconnected:
                return None
            break
        for step in path:
            paths[step.to_table_id] = step
            joined[step.to_table_id] = None
            pending.discard(step.to_table_id)

    # Preserve the saved prefix, then prefer reachable required tables before
    # intermediates. Within each priority use parent attachment order followed
    # by canonical edge order, as in the unpruned traversal.
    attached = {table_id: rank for rank, table_id in enumerate(prefix)}
    edge_order = {id(join): rank for rank, join in enumerate(ordered_joins)}
    while paths:
        step = min(
            (step for step in paths.values() if step.from_table_id in attached),
            key=lambda step: (
                step.to_table_id not in required,
                attached[step.from_table_id],
                edge_order[id(step.join)],
            ),
        )
        steps.append(step)
        attached[step.to_table_id] = len(attached)
        del paths[step.to_table_id]
    if not for_diagnostics and has_join_cycle(ordered_joins):
        _check_required_paths(steps, prefix, required, adjacency)
    return steps


def _check_required_paths(
    steps: list[JoinStep], prefix: list[Any], required: set[Any],
    adjacency: dict[Any, dict[Any, list[Any]]],
) -> None:
    """A different simple path must omit at least one unchosen step."""
    by_child = {step.to_table_id: step for step in steps}
    fixed_tables = set(prefix)
    for target in sorted((required & by_child.keys()) - fixed_tables, key=str):
        path = []
        current = target
        while current not in fixed_tables:
            step = by_child[current]
            path.append(step)
            current = step.from_table_id
        path.reverse()
        for step in path:
            alternative = _path_to_required(
                prefix, {target}, adjacency, for_diagnostics=False, excluded_join=step.join,
            )
            if alternative:
                raise AmbiguousJoinPath(path, alternative)


def _preferred_steps(anchor_id: Any, joins: Iterable[Any]) -> list[JoinStep] | None:
    joined = {anchor_id}
    steps = []
    for join in joins:
        left, right = join.left_table_id, join.right_table_id
        if left in joined and right in joined:
            return None
        if left in joined:
            step = JoinStep(left, join, right)
        elif right in joined:
            step = JoinStep(right, join, left)
        else:
            return None
        steps.append(step)
        joined.add(step.to_table_id)
    return steps


def _path_to_required(
    joined: Iterable[Any], pending: set[Any], adjacency: dict[Any, dict[Any, list[Any]]],
    *, for_diagnostics: bool, excluded_join: Any = None,
) -> list[JoinStep]:
    def choices(parent: Any, target: Any) -> list[Any]:
        return [join for join in adjacency[parent][target] if join is not excluded_join]

    queue = deque(joined)
    parents: dict[Any, Any] = dict.fromkeys(queue)
    while queue:
        current = queue.popleft()
        for target in adjacency.get(current, {}):
            if target in parents or not choices(current, target):
                continue
            parents[target] = current
            if target in pending:
                path = []
                while (parent := parents[target]) is not None:
                    alternatives = choices(parent, target)
                    if len(alternatives) > 1 and not for_diagnostics:
                        raise AmbiguousJoinPath(
                            [JoinStep(parent, alternatives[0], target)],
                            [JoinStep(parent, alternatives[1], target)],
                            competing=alternatives,
                        )
                    path.append(JoinStep(parent, alternatives[0], target))
                    target = parent
                return list(reversed(path))
            queue.append(target)
    return []
