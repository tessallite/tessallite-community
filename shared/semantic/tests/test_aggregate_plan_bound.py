"""Conservative aggregate population-bound behavior; governed source rendering is checked at the query-router boundary."""
from __future__ import annotations


from shared.semantic.aggregate_plan_bound import (
    aggregate_plan_upper_bound,
    induced_connected,
    reachable_from,
)

# ---------------------------------------------------------------------------
# Pure bound behaviour
# ---------------------------------------------------------------------------

_A, _B, _C, _D, _E = "a", "b", "c", "d", "e"


def _bound(edges, anchor, needed, tables=None):
    return aggregate_plan_upper_bound(
        table_ids=tables or {_A, _B, _C, _D, _E},
        edges=edges,
        anchor_table_id=anchor,
        needed_table_ids=needed,
    )


def test_star_plan_is_exactly_the_anchor_plus_needed():
    """A star whose needed dims all hang directly off the anchor needs no
    stepping stone, so the bound must not inflate to the whole model — that is
    what keeps the gate a correctness check instead of an acceleration outage."""
    edges = [(_A, _B), (_A, _C), (_A, _D), (_A, _E)]
    assert _bound(edges, _A, {_B, _C}) == frozenset({_A, _B, _C})


def test_no_needed_relations_bounds_the_whole_component():
    """``build_from_clause`` receives ``needed_table_ids=None`` when the
    aggregate resolves no grain/measure relation and then joins EVERYTHING
    reachable, so the bound must too. Anything narrower would be an
    under-estimate."""
    edges = [(_A, _B), (_B, _C)]
    assert _bound(edges, _A, set()) == frozenset({_A, _B, _C})


def test_a_disconnected_needed_set_falls_back_to_the_component():
    """When the needed relations are not connected among themselves the
    optimizer's builder pulls in an intermediate whose choice is not bounded by
    shortest paths, so the bound widens to the whole reachable component."""
    edges = [(_A, _B), (_B, _C), (_C, _D)]
    # {_A, _D} share no direct edge: D attaches only through B and C.
    assert _bound(edges, _A, {_D}) == frozenset({_A, _B, _C, _D})


def test_tied_shortest_paths_are_both_inside_the_bound():
    """``_join_closure``'s BFS parent choice between two equal-length
    anchor->needed paths is a tie-break this module must not have to reproduce.
    Both candidate stepping stones are therefore in the bound."""
    edges = [(_A, _B), (_B, _D), (_A, _C), (_C, _D)]
    assert _bound(edges, _A, {_D}) == frozenset({_A, _B, _C, _D})


def test_a_longer_detour_is_not_pulled_in():
    """The bound stays tight: a relation that is on NO shortest anchor->needed
    path cannot be added by either builder, so it stays out."""
    edges = [(_A, _B), (_A, _C), (_C, _D), (_D, _B)]
    # Shortest A->B is the direct edge; the C-D detour is longer.
    assert _bound(edges, _A, {_B}) == frozenset({_A, _B})


def test_unknown_anchor_is_unproven():
    assert _bound([(_A, _B)], "missing", {_B}) is None
    assert _bound([(_A, _B)], None, {_B}) is None


def test_a_needed_relation_outside_the_graph_is_unproven():
    """The graph does not describe this aggregate, so it cannot bound its plan.
    Returning a partial set here would silently drop the unknown relation."""
    assert _bound([(_A, _B)], _A, {"not-in-graph"}) is None


def test_empty_universe_is_unproven():
    assert aggregate_plan_upper_bound(
        table_ids=[], edges=[], anchor_table_id=_A, needed_table_ids=[],
    ) is None


def test_edges_naming_unknown_relations_are_ignored_not_trusted():
    """An edge to a relation the graph does not declare must not widen the
    universe the bound reasons over."""
    edges = [(_A, _B), (_B, "ghost")]
    assert _bound(edges, _A, {_B}, tables={_A, _B}) == frozenset({_A, _B})


def test_self_edges_do_not_connect_anything():
    adj = {"x": set(), "y": set()}
    assert induced_connected(frozenset({"x"}), adj) is True
    assert induced_connected(frozenset({"x", "y"}), adj) is False
    assert reachable_from({"x"}, adj) == frozenset({"x"})


# ---------------------------------------------------------------------------
# Contract: the real scheduler-side builder stays inside the bound
# ---------------------------------------------------------------------------
