"""Conservative relation bound for aggregate row-population admission.

Creation and full/incremental refresh compile the model query through
``aggregate_model_query.compile_aggregate_model_query``. The query router owns
its join plan; this module does not render SQL or implement another planner.
The bound is retained for the serving population proof and persisted population
fingerprints, including artifacts built before governed compilation.

The needed grain/measure/reference relations and all population-defining
relations augment the canonical anchor. Empty needed sets conservatively cover
the anchor component. Connected required sets include shortest-path tables;
otherwise the bound covers the reachable component. Over-estimation can add a
refusal, never admit an unproved population.

The serving proof requires ``component_is_acyclic``. On accepted tree
components, paths are unique and the tight bound is exact. Both the acyclicity
and induced-connectivity checks remain necessary for that proof; deleting a
retired renderer does not justify weakening them.
"""
from __future__ import annotations

from collections import deque
from typing import Iterable, Mapping

__all__ = [
    "aggregate_plan_upper_bound",
    "component_is_acyclic",
    "induced_connected",
    "reachable_from",
]


def _adjacency(
    table_ids: frozenset[str], edges: Iterable[tuple[str, str]]
) -> dict[str, set[str]]:
    """Undirected adjacency restricted to relations the graph declares.

    An edge naming a relation outside ``table_ids`` describes a graph this
    bound does not model, so it is dropped rather than silently widening the
    universe. ``aggregate_plan_upper_bound`` refuses outright when a REQUIRED
    relation is missing, so a dropped edge can never hide a needed table.
    """
    adj: dict[str, set[str]] = {t: set() for t in table_ids}
    for left, right in edges:
        left, right = str(left), str(right)
        if left in adj and right in adj and left != right:
            adj[left].add(right)
            adj[right].add(left)
    return adj


def reachable_from(
    seeds: Iterable[str], adj: Mapping[str, set[str]]
) -> frozenset[str]:
    """Every relation reachable from ``seeds`` over declared edges."""
    seen = {s for s in seeds if s in adj}
    queue = deque(seen)
    while queue:
        for neighbour in adj.get(queue.popleft(), ()):
            if neighbour not in seen:
                seen.add(neighbour)
                queue.append(neighbour)
    return frozenset(seen)


def induced_connected(nodes: frozenset[str], adj: Mapping[str, set[str]]) -> bool:
    """True when ``nodes`` is connected using ONLY edges between ``nodes``."""
    if not nodes:
        return True
    start = next(iter(nodes))
    seen = {start}
    queue = deque([start])
    while queue:
        for neighbour in adj.get(queue.popleft(), ()):
            if neighbour in nodes and neighbour not in seen:
                seen.add(neighbour)
                queue.append(neighbour)
    return seen == set(nodes)


def _bfs_levels(start: str, adj: Mapping[str, set[str]]) -> dict[str, int]:
    """Hop distance from ``start`` to every relation it can reach."""
    dist = {start: 0}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        for neighbour in adj.get(node, ()):
            if neighbour not in dist:
                dist[neighbour] = dist[node] + 1
                queue.append(neighbour)
    return dist


def _shortest_path_tables(
    anchor: str, targets: frozenset[str], adj: Mapping[str, set[str]]
) -> frozenset[str]:
    """Every relation lying on SOME shortest ``anchor`` -> ``target`` path.

    ``t`` is on a shortest path to ``r`` exactly when
    ``d(anchor, t) + d(t, r) == d(anchor, r)``. ``_join_closure`` walks a BFS
    parent chain, and every such chain is one of these paths, so whatever it can
    add is in here — without this module having to reproduce its tie-break.
    """
    from_anchor = _bfs_levels(anchor, adj)
    on_path: set[str] = {anchor}
    for target in targets:
        total = from_anchor.get(target)
        if total is None:
            continue
        from_target = _bfs_levels(target, adj)
        for node, d_anchor in from_anchor.items():
            d_target = from_target.get(node)
            if d_target is not None and d_anchor + d_target == total:
                on_path.add(node)
    return frozenset(on_path)


def component_is_acyclic(
    *,
    seeds: Iterable[str],
    table_ids: Iterable[str],
    edges: Iterable[tuple[str, str]],
) -> bool:
    """True when the connected component holding ``seeds`` has no cycle.

    Bug-8637: the served SOURCE SQL and the aggregate CTAS expand a model's join
    graph with two DIFFERENT traversals
    (``query-router/rewrite/joins._build_joined_from_clause`` extends from a set
    of already-joined relations; the historical materialization renderer swept the
    canonically ordered join list). On a graph where two paths connect the same
    pair of relations, the FROM clause is a spanning-tree CHOICE, the two
    traversals make DIFFERENT choices, and the aggregate then answers the same
    question over a different row population than source — measured on 192 of
    300 random id assignments for one legal snowflake diamond, permanently and
    with no staleness signal.

    ``pocket_population._plan_is_comparable`` already refuses a non-tree
    component for pockets. This is the same refusal for the aggregate route,
    applied to the whole COMPONENT rather than only to the relations inside the
    plan bound: a second path can leave the bound and come back, and the source
    route can traverse it, so bounding the check to the plan would leave exactly
    the divergence this refuses.

    Edges are counted as a MULTISET. Two distinct ``Join`` rows over the same
    pair of relations are two edges and therefore a cycle — the FROM clause has
    to pick one of them — even though an adjacency SET would collapse them into
    one. A self-join is counted for the same reason.
    """
    universe = frozenset(str(t) for t in table_ids if str(t))
    edge_list = [(str(left), str(right)) for left, right in edges]
    in_graph = [
        (left, right) for left, right in edge_list
        if left in universe and right in universe
    ]
    adj = _adjacency(universe, in_graph)
    component = reachable_from((str(s) for s in seeds), adj)
    if not component:
        return False
    component_edges = [
        (left, right) for left, right in in_graph
        if left in component and right in component
    ]
    return len(component_edges) == len(component) - 1


def aggregate_plan_upper_bound(
    *,
    table_ids: Iterable[str],
    edges: Iterable[tuple[str, str]],
    anchor_table_id: str | None,
    needed_table_ids: Iterable[str],
    population_defining_table_ids: Iterable[str] = (),
) -> frozenset[str] | None:
    """Upper bound on the relations an aggregate CTAS over this graph joins.

    Returns ``None`` when the bound cannot be established — no anchor, an anchor
    the graph does not contain, or a required relation the graph does not
    contain. ``None`` means UNPROVEN to every caller and must fail closed; it is
    never "no constraint".
    """
    universe = frozenset(str(t) for t in table_ids if str(t))
    if not universe:
        return None
    anchor = str(anchor_table_id) if anchor_table_id else ""
    if anchor not in universe:
        return None

    needed = frozenset(str(t) for t in needed_table_ids if str(t))
    # Bug-8615 / G3: aggregate creation and refresh include the same
    # population-defining endpoints as source serving, even when the
    # aggregate's selected grain/measures do not name the far table.
    needed |= frozenset(str(t) for t in population_defining_table_ids if str(t))
    if not needed.issubset(universe):
        # The aggregate needs a relation this graph does not describe, so the
        # graph cannot bound its plan.
        return None

    adj = _adjacency(universe, edges)

    if not needed:
        # Legacy materializations with no explicit needed set joined the
        # anchor's whole connected component.
        return reachable_from({anchor}, adj)

    required = needed | {anchor}
    if induced_connected(required, adj):
        return required | _shortest_path_tables(anchor, required, adj)
    return reachable_from(required, adj)
