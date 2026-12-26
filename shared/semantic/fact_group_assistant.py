"""Fact-group and path assistant: structural analysis (revival plan Lane 3a, D1).

The modeller authors FactGroups; this module only advises. From the model's tables,
joins and authored groups it derives the Assistant items shown in the Model Builder:

- suggested groups: canonical facts linked by fact-to-fact joins form one group,
  unlinked facts separate groups; each suggestion lists the dimension occurrences
  reachable from its facts without passing through another group's fact;
- a group whose facts are not connected by fact-to-fact joins (blocks deploy);
- facts linked by a join but placed in different groups (allowed, noted);
- tables a group's facts reach but the group does not list (queries using them are
  refused until they are added);
- a canonical fact bound in two groups (deploy refuses it): an alias of the
  fact takes its place in the other groups;
- several paths inside a group: every join the single planner
  (:func:`shared.semantic.join_planner.plan_join_tree`) leaves out of its tree opens
  a second path; the pair of paths is what the deploy-time proof compares
  (``shared/semantic/join_path_validator.py``).

Pure and deterministic: accepts ORM rows, snapshot dicts or namespaces, never touches
a database, and never applies anything. Design: ``work/tessallite-2-0-lane-3a-design.md``.
"""

from __future__ import annotations

import hashlib
from collections import deque
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Iterable

from shared.semantic.graph_order import (
    _row_list,
    _row_name,
    _row_value,
    canonical_join_order,
    is_fact_table,
)
from shared.semantic.join_planner import plan_join_tree

SEVERITY_BLOCKING = "blocking"
SEVERITY_WARNING = "warning"
SEVERITY_INFO = "info"

KIND_SUGGESTED_GROUPS = "suggested_groups"
KIND_GROUP_NOT_CONNECTED = "group_not_connected"
KIND_LINKED_FACTS_SPLIT = "linked_facts_split"
KIND_TABLE_OUTSIDE_GROUP = "table_outside_group"
KIND_SEVERAL_PATHS = "several_paths"
KIND_FACT_IN_TWO_GROUPS = "fact_in_two_groups"

SITUATION_ROLES = "roles"
SITUATION_DIRECT_VS_INDIRECT = "direct_vs_indirect"
SITUATION_FACT_LOOP = "fact_loop"


@dataclass(frozen=True)
class GroupSuggestion:
    """One suggested group: its facts, all member occurrences, and the evidence."""

    name: str
    fact_table_ids: tuple[str, ...]
    member_table_ids: tuple[str, ...]
    fact_join_ids: tuple[str, ...]


@dataclass(frozen=True)
class PathPair:
    """Two paths from one anchor fact to one target table: the unit of proof.

    ``planned`` is the planner's tree path; ``alternative`` reaches the same target
    through the join the planner left out. Both are join ids in order from the anchor.
    """

    anchor_table_id: str
    target_table_id: str
    planned: tuple[str, ...]
    alternative: tuple[str, ...]

    @property
    def key(self) -> str:
        return _digest(
            self.anchor_table_id, self.target_table_id,
            "|".join(self.planned), "|".join(self.alternative),
        )


@dataclass(frozen=True)
class AssistantItem:
    key: str
    kind: str
    severity: str
    group_id: str | None = None
    table_ids: tuple[str, ...] = ()
    join_ids: tuple[str, ...] = ()
    situation: str | None = None
    options: tuple[dict[str, Any], ...] = ()
    path_pairs: tuple[PathPair, ...] = ()
    suggestions: tuple[GroupSuggestion, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)


def _digest(*parts: Any) -> str:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode()).hexdigest()[:24]


def _sid(value: Any) -> str | None:
    return None if value is None else str(value)


def _tables(rows: Iterable[Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for row in _row_list(rows):
        table_id = _sid(_row_value(row, "id"))
        if table_id is None:
            continue
        out[table_id] = SimpleNamespace(
            id=table_id,
            table_type=_row_value(row, "table_type"),
            alias_of_table_id=_sid(_row_value(row, "alias_of_table_id")),
            name=_row_name(row),
        )
    return out


def _joins(rows: Iterable[Any], tables: dict[str, Any]) -> list[Any]:
    out = []
    for row in _row_list(rows):
        left = _sid(_row_value(row, "left_table_id"))
        right = _sid(_row_value(row, "right_table_id"))
        join_id = _sid(_row_value(row, "id"))
        if join_id is None or left not in tables or right not in tables or left == right:
            continue
        out.append(SimpleNamespace(
            id=join_id,
            left_table_id=left,
            right_table_id=right,
            cardinality=_row_value(row, "cardinality"),
        ))
    return canonical_join_order(out)


def _groups(rows: Iterable[Any], tables: dict[str, Any]) -> list[Any]:
    out = []
    for row in _row_list(rows):
        group_id = _sid(_row_value(row, "id"))
        if group_id is None:
            continue
        members = sorted({
            table_id
            for binding in _row_list(_row_value(row, "table_bindings"))
            if (table_id := _sid(_row_value(binding, "model_table_id"))) in tables
        })
        out.append(SimpleNamespace(
            id=group_id,
            name=_row_value(row, "name") or group_id,
            members=members,
        ))
    return sorted(out, key=lambda g: g.id)


def _other(join: Any, table_id: str) -> str:
    return join.right_table_id if join.left_table_id == table_id else join.left_table_id


def _adjacency(joins: Iterable[Any]) -> dict[str, list[Any]]:
    adjacency: dict[str, list[Any]] = {}
    for j in joins:
        adjacency.setdefault(j.left_table_id, []).append(j)
        adjacency.setdefault(j.right_table_id, []).append(j)
    return adjacency


def _fact_components(fact_ids: set[str], joins: list[Any]) -> list[list[str]]:
    """Facts connected by fact-to-fact joins, each component sorted, list sorted."""
    parent = {f: f for f in fact_ids}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for j in joins:
        if j.left_table_id in fact_ids and j.right_table_id in fact_ids:
            a, b = find(j.left_table_id), find(j.right_table_id)
            if a != b:
                parent[max(a, b)] = min(a, b)
    components: dict[str, list[str]] = {}
    for f in fact_ids:
        components.setdefault(find(f), []).append(f)
    return sorted((sorted(c) for c in components.values()), key=lambda c: c[0])


def _reach(
    start: Iterable[str], adjacency: dict[str, list[Any]], blocked: set[str],
) -> dict[str, tuple[str, ...]]:
    """Breadth-first reach from ``start`` never entering ``blocked`` tables.

    Returns each reached table with the join ids of one shortest path to it.
    """
    paths: dict[str, tuple[str, ...]] = {s: () for s in sorted(start)}
    queue = deque(sorted(start))
    while queue:
        current = queue.popleft()
        for j in adjacency.get(current, []):
            nxt = _other(j, current)
            if nxt in paths or nxt in blocked:
                continue
            paths[nxt] = paths[current] + (j.id,)
            queue.append(nxt)
    return paths


def suggest_fact_groups(tables: Iterable[Any], joins: Iterable[Any]) -> list[GroupSuggestion]:
    """Suggested groups from declared fact-to-fact joins (D1 assistant item 1)."""
    table_map = _tables(tables)
    join_list = _joins(joins, table_map)
    fact_ids = {t for t, row in table_map.items() if is_fact_table(row)}
    adjacency = _adjacency(join_list)
    suggestions = []
    for component in _fact_components(fact_ids, join_list):
        members = _reach(component, adjacency, fact_ids - set(component))
        fact_join_ids = tuple(sorted(
            j.id for j in join_list
            if j.left_table_id in component and j.right_table_id in component
        ))
        suggestions.append(GroupSuggestion(
            name=" + ".join(table_map[f].name for f in component),
            fact_table_ids=tuple(component),
            member_table_ids=tuple(sorted(members)),
            fact_join_ids=fact_join_ids,
        ))
    return suggestions


def _tree_paths(steps: list[Any], anchor: str) -> dict[str, tuple[str, ...]]:
    paths: dict[str, tuple[str, ...]] = {anchor: ()}
    for step in steps:
        paths[_sid(step.to_table_id)] = paths[_sid(step.from_table_id)] + (step.join.id,)
    return paths


def _path_tables(anchor: str, path: tuple[str, ...], joins_by_id: dict[str, Any]) -> list[str]:
    tables = [anchor]
    for join_id in path:
        tables.append(_other(joins_by_id[join_id], tables[-1]))
    return tables


def _several_paths_items(group: Any, table_map: dict[str, Any], join_list: list[Any]) -> list[AssistantItem]:
    members = set(group.members)
    facts = sorted(t for t in members if is_fact_table(table_map[t]))
    inner = [j for j in join_list if j.left_table_id in members and j.right_table_id in members]
    joins_by_id = {j.id: j for j in inner}
    # Pairs grouped by the loop they close: the joins on one path but not the other.
    # The same loop seen from another anchor fact is one item, not several.
    pairs_by_loop: dict[tuple[str, ...], list[PathPair]] = {}
    left_out_by_loop: dict[tuple[str, ...], list[str]] = {}
    for anchor in facts:
        # The planner's own tree over every reachable member: each pair compares
        # the path it takes with the one a left-out join opens.
        reachable = set(_reach([anchor], _adjacency(inner), set()))
        steps = plan_join_tree(anchor, reachable, inner, table_ids=members, for_diagnostics=True)
        if steps is None:
            continue
        tree_ids = {step.join.id for step in steps}
        paths = _tree_paths(steps, anchor)
        for j in inner:
            if j.id in tree_ids or j.left_table_id not in paths or j.right_table_id not in paths:
                continue
            for target, other in ((j.left_table_id, j.right_table_id), (j.right_table_id, j.left_table_id)):
                # Reaching ``target`` through ``other`` is a simple path only when
                # ``target`` is not already on the tree path to ``other``.
                if target in _path_tables(anchor, paths[other], joins_by_id):
                    continue
                pair = PathPair(
                    anchor_table_id=anchor,
                    target_table_id=target,
                    planned=paths[target],
                    alternative=paths[other] + (j.id,),
                )
                loop = tuple(sorted(set(pair.planned) ^ set(pair.alternative)))
                pairs_by_loop.setdefault(loop, []).append(pair)
                left_out_by_loop.setdefault(loop, [])
                if j.id not in left_out_by_loop[loop]:
                    left_out_by_loop[loop].append(j.id)
    items = []
    for loop in sorted(pairs_by_loop):
        pairs = tuple(pairs_by_loop[loop])
        first = pairs[0]
        loop_joins = [joins_by_id[join_id] for join_id in loop]
        loop_tables = sorted({t for j in loop_joins for t in (j.left_table_id, j.right_table_id)})
        loop_facts = [t for t in loop_tables if is_fact_table(table_map[t])]
        left_out = left_out_by_loop[loop][0]
        if len(loop_joins) == 2 and len(loop_tables) == 2:
            situation = SITUATION_ROLES
            dimension = next((t for t in loop_tables if t not in loop_facts), first.target_table_id)
            options = ({"code": "alias_dimension_per_role", "table_id": dimension, "join_id": left_out},)
        elif len(loop_facts) >= 2:
            situation = SITUATION_FACT_LOOP
            # Keep the header-to-detail (many-to-one) links; close the loop elsewhere.
            closing = next(
                (j for j in loop_joins if j.cardinality not in ("many_to_one", "one_to_many")),
                joins_by_id[left_out],
            )
            options = (
                {"code": "remove_closing_join", "join_id": closing.id, "cardinality": closing.cardinality},
                {"code": "split_group", "table_ids": loop_facts},
            )
        else:
            situation = SITUATION_DIRECT_VS_INDIRECT
            indirect = max(pairs, key=lambda p: abs(len(p.alternative) - len(p.planned)))
            longer = indirect.alternative if len(indirect.alternative) >= len(indirect.planned) else indirect.planned
            options = (
                {"code": "remove_indirect_join", "join_id": longer[-1]},
                {"code": "alias_dimension", "table_id": indirect.target_table_id, "join_id": longer[-1]},
            )
        items.append(AssistantItem(
            key=_digest(KIND_SEVERAL_PATHS, group.id, *loop),
            kind=KIND_SEVERAL_PATHS,
            severity=SEVERITY_WARNING,
            group_id=group.id,
            table_ids=tuple(loop_tables),
            join_ids=loop,
            situation=situation,
            options=options,
            path_pairs=pairs,
        ))
    return items


def analyse_fact_groups(
    tables: Iterable[Any],
    joins: Iterable[Any],
    fact_groups: Iterable[Any],
) -> list[AssistantItem]:
    """Every Assistant item for one model graph and its authored groups."""
    table_map = _tables(tables)
    join_list = _joins(joins, table_map)
    groups = _groups(fact_groups, table_map)
    fact_ids = {t for t, row in table_map.items() if is_fact_table(row)}
    adjacency = _adjacency(join_list)
    items: list[AssistantItem] = []

    suggestions = suggest_fact_groups(table_map.values(), join_list)
    authored = sorted(tuple(sorted(t for t in g.members if t in fact_ids)) for g in groups)
    suggested = sorted(s.fact_table_ids for s in suggestions)
    if suggestions and authored != suggested:
        items.append(AssistantItem(
            key=_digest(KIND_SUGGESTED_GROUPS, *(",".join(s) for s in suggested)),
            kind=KIND_SUGGESTED_GROUPS,
            severity=SEVERITY_WARNING if not groups else SEVERITY_INFO,
            options=({"code": "apply_suggested_groups"},),
            suggestions=tuple(suggestions),
        ))

    owner: dict[str, str] = {}
    owners: dict[str, list[str]] = {}
    for g in groups:
        for t in g.members:
            if t in fact_ids:
                owner.setdefault(t, g.id)
                owners.setdefault(t, []).append(g.id)
    for fact, fact_groups in sorted(owners.items()):
        if len(fact_groups) < 2 or table_map[fact].alias_of_table_id is not None:
            continue
        items.append(AssistantItem(
            key=_digest(KIND_FACT_IN_TWO_GROUPS, fact, *fact_groups),
            kind=KIND_FACT_IN_TWO_GROUPS,
            severity=SEVERITY_BLOCKING,
            group_id=fact_groups[0],
            table_ids=(fact,),
            options=({"code": "alias_fact", "table_id": fact, "group_ids": fact_groups[1:]},),
        ))

    for g in groups:
        group_facts = {t for t in g.members if t in fact_ids}
        components = _fact_components(group_facts, join_list)
        if len(components) > 1:
            items.append(AssistantItem(
                key=_digest(KIND_GROUP_NOT_CONNECTED, g.id, *(",".join(c) for c in components)),
                kind=KIND_GROUP_NOT_CONNECTED,
                severity=SEVERITY_BLOCKING,
                group_id=g.id,
                table_ids=tuple(sorted(group_facts)),
                options=(
                    {"code": "add_fact_join", "table_ids": [c[0] for c in components]},
                    {"code": "split_group", "components": components},
                ),
            ))
        reach = _reach(group_facts, adjacency, fact_ids - group_facts)
        missing = sorted(t for t in reach if t not in g.members)
        if missing:
            items.append(AssistantItem(
                key=_digest(KIND_TABLE_OUTSIDE_GROUP, g.id, *missing),
                kind=KIND_TABLE_OUTSIDE_GROUP,
                severity=SEVERITY_WARNING,
                group_id=g.id,
                table_ids=tuple(missing),
                options=({"code": "add_tables", "table_ids": missing},),
            ))
        items.extend(_several_paths_items(g, table_map, join_list))

    for j in join_list:
        a, b = owner.get(j.left_table_id), owner.get(j.right_table_id)
        if a and b and a != b:
            items.append(AssistantItem(
                key=_digest(KIND_LINKED_FACTS_SPLIT, j.id),
                kind=KIND_LINKED_FACTS_SPLIT,
                severity=SEVERITY_INFO,
                group_id=a,
                table_ids=tuple(sorted((j.left_table_id, j.right_table_id))),
                join_ids=(j.id,),
                options=({"code": "merge_groups", "group_ids": sorted((a, b))},),
            ))
    return items


def blocking_items(items: Iterable[AssistantItem]) -> list[AssistantItem]:
    """Structural blockers. Competing paths are adjudicated per query."""
    return [item for item in items if item.severity == SEVERITY_BLOCKING]


def item_payload(item: AssistantItem, proofs: dict[str, Any] | None = None) -> dict[str, Any]:
    """JSON shape of one item for the API and the deploy refusal.

    ``proofs`` maps a pair key to its evidence (``JoinPathCheck`` row or
    ``PathVerdict``) from the last deploy.
    """
    proofs = proofs or {}

    def proof(pair: PathPair) -> dict[str, Any] | None:
        evidence = proofs.get(pair.key)
        if evidence is None:
            return None
        return {
            "measured": bool(evidence.measured),
            "equivalent": evidence.equivalent,
            "metrics": dict(evidence.metrics or {}),
            "reason": evidence.reason,
        }

    return {
        "key": item.key,
        "kind": item.kind,
        "severity": item.severity,
        "blocking": item.severity == SEVERITY_BLOCKING,
        "group_id": item.group_id,
        "table_ids": list(item.table_ids),
        "join_ids": list(item.join_ids),
        "situation": item.situation,
        "options": [dict(option) for option in item.options],
        "suggestions": [
            {
                "name": s.name,
                "fact_table_ids": list(s.fact_table_ids),
                "member_table_ids": list(s.member_table_ids),
                "fact_join_ids": list(s.fact_join_ids),
            }
            for s in item.suggestions
        ],
        "path_pairs": [
            {
                "key": p.key,
                "anchor_table_id": p.anchor_table_id,
                "target_table_id": p.target_table_id,
                "planned_join_ids": list(p.planned),
                "alternative_join_ids": list(p.alternative),
                "proof": proof(p),
            }
            for p in item.path_pairs
        ],
    }
