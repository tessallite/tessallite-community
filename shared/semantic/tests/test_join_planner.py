from types import SimpleNamespace

import pytest

from shared.semantic.join_planner import AmbiguousJoinPath, plan_join_tree


@pytest.mark.parametrize("anchor, required", [("fact", "period"), ("period", "fact")])
def test_parallel_relationships_on_a_required_path_need_a_saved_choice(anchor, required):
    """Bug-14077. An intermediate join can be ambiguous in either direction."""
    order = SimpleNamespace(id="a", left_table_id="fact", right_table_id="calendar")
    shipment = SimpleNamespace(id="b", left_table_id="calendar", right_table_id="fact")
    period = SimpleNamespace(id="c", left_table_id="calendar", right_table_id="period")
    customer = SimpleNamespace(id="d", left_table_id=anchor, right_table_id="customer")
    joins = [customer, period, shipment, order]

    assert [step.join for step in plan_join_tree(anchor, {"customer"}, joins)] == [customer]
    with pytest.raises(AmbiguousJoinPath, match="Relationships a, b"):
        plan_join_tree(anchor, {required}, joins, allow_disconnected=True)

    # The saved path selects the higher-id relationship even when the path
    # has to be read backwards from the current anchor.
    steps = plan_join_tree(anchor, {required}, joins, preferred_join_ids=[shipment.id, period.id])
    expected = [shipment, period] if anchor == "fact" else [period, shipment]
    assert [step.join for step in steps] == expected


def test_saved_path_must_include_the_parallel_population_defining_join():
    """Bug-14077. A saved path must retain the model's declared row population."""
    order = SimpleNamespace(
        id="a", left_table_id="fact", right_table_id="calendar",
        population_participation="population_defining",
    )
    shipment = SimpleNamespace(id="b", left_table_id="fact", right_table_id="calendar")
    joins = [order, shipment]

    steps = plan_join_tree("fact", {"calendar"}, joins, preferred_join_ids=[order.id])
    assert [step.join for step in steps] == [order]
    with pytest.raises(AmbiguousJoinPath, match="Relationships a, b"):
        plan_join_tree("fact", {"calendar"}, joins, preferred_join_ids=[shipment.id])


@pytest.mark.parametrize("anchor, other", [("fact", "dim"), ("dim", "fact")])
def test_a_second_relationship_chain_to_a_required_table_is_refused(anchor, other):
    """Bug-13707. Both paths are named; a saved path or the assistant's reference tree still plans."""
    direct = SimpleNamespace(id="direct", left_table_id="fact", right_table_id="dim")
    via = SimpleNamespace(id="via", left_table_id="fact", right_table_id="bridge")
    bridge = SimpleNamespace(id="bridge", left_table_id="bridge", right_table_id="dim")
    customer = SimpleNamespace(id="customer", left_table_id=anchor, right_table_id="customer")
    joins = [direct, via, bridge, customer]

    assert [step.join for step in plan_join_tree(anchor, {"customer"}, joins)] == [customer]
    with pytest.raises(AmbiguousJoinPath, match="by different paths") as refused:
        plan_join_tree(anchor, {other}, joins)
    paths = {frozenset(step.join.id for step in path) for path in (refused.value.first, refused.value.second)}
    assert paths == {frozenset({"direct"}), frozenset({"via", "bridge"})}

    steps = plan_join_tree(anchor, {other}, joins, preferred_join_ids=[via.id, bridge.id])
    assert [step.join for step in steps] == ([via, bridge] if anchor == "fact" else [bridge, via])
    reference = plan_join_tree(anchor, {other}, joins, for_diagnostics=True)
    assert [step.join for step in reference] == [direct]
