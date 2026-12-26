"""The aggregate population proof uses the selected fact group's anchor (Bug-10891).

A model with two fact groups: the linked Orders group (orders, payments) and an
independent group. The independent fact table's id sorts first, so the
model-wide anchor (first fact table by id) is outside the Orders group. A summary
table of the Orders group must still be proven for a query on that group.
"""
from types import SimpleNamespace

from src.routing.aggregate_population import (
    AggregateObjectIndex,
    aggregate_population_proven,
    scope_graph_to_selected_fact_group,
)
from src.routing.pocket_population import JoinEdge, ModelJoinGraph

INDEPENDENT, ORDERS, PAYMENTS = "00000000-independent", "11111111-orders", "22222222-payments"


def _graph():
    return ModelJoinGraph(
        table_ids=frozenset({INDEPENDENT, ORDERS, PAYMENTS}),
        edges=(JoinEdge(ORDERS, PAYMENTS, "orders-region", "payments-region", "left"),),
        pk_column_ids=frozenset({"payments-region"}),
        table_id_by_column_id={"orders-region": ORDERS, "payments-region": PAYMENTS},
        anchor_table_id=INDEPENDENT,  # the model-wide verdict: first fact table by id
    )


def _bound_query(group="orders-group"):
    shape = SimpleNamespace(
        tables_by_id={
            INDEPENDENT: {"table_type": "fact"},
            ORDERS: {"table_type": "fact"},
            PAYMENTS: {"table_type": "fact"},
        },
        fact_groups=[
            {"id": "orders-group", "table_bindings": [
                {"model_table_id": ORDERS}, {"model_table_id": PAYMENTS},
            ]},
            {"id": "independent-group", "table_bindings": [{"model_table_id": INDEPENDENT}]},
        ],
    )
    return SimpleNamespace(
        logical_query=SimpleNamespace(composed_fact_group_id=group),
        deployed_shape=shape,
    )


_INDEX = AggregateObjectIndex(
    dimension_names=frozenset({"region"}),
    table_by_dimension_name={"region": ORDERS},
    measure_id_by_name={"value": "m-value", "budget_value": "m-budget"},
    table_by_measure_id={"m-value": ORDERS, "m-budget": PAYMENTS},
)
_AGGREGATE = SimpleNamespace(
    grain=["region"],
    columns=[
        SimpleNamespace(measure=SimpleNamespace(name="value")),
        SimpleNamespace(measure=SimpleNamespace(name="budget_value")),
    ],
)


def _proven(graph):
    return aggregate_population_proven(
        aggregate=_AGGREGATE, graph=graph, index=_INDEX,
        query_table_ids={ORDERS, PAYMENTS},
    )


def test_the_model_wide_anchor_refuses_the_group_summary_table():
    """The defect: anchored on the other group's fact table, the plan bound
    cannot cover the Orders group and the summary table is refused."""
    assert _proven(_graph()) == (False, "join_population_mismatch")


def test_the_selected_group_anchor_proves_the_group_summary_table():
    scoped = scope_graph_to_selected_fact_group(_graph(), _bound_query())
    assert scoped.anchor_table_id == ORDERS
    assert scoped.table_ids == frozenset({ORDERS, PAYMENTS})
    assert _proven(scoped) == (True, None)


def test_without_a_selected_group_the_model_wide_graph_is_kept():
    graph = _graph()
    assert scope_graph_to_selected_fact_group(graph, _bound_query(group=None)) is graph
    unknown = _bound_query(group="no-such-group")
    assert scope_graph_to_selected_fact_group(graph, unknown) is graph


async def test_identical_columns_do_not_authorize_a_different_selected_group():
    from src.routing.aggregate_population import AggregatePopulationChecker

    checker = AggregatePopulationChecker(_bound_query(), None, split_codes=True)
    checker._resolved = True
    checker._graph = scope_graph_to_selected_fact_group(_graph(), _bound_query())
    checker._index = _INDEX
    checker._query_table_ids = {ORDERS, PAYMENTS}
    aggregate = SimpleNamespace(**vars(_AGGREGATE), fact_group_id="orders-group")
    assert await checker.proven(aggregate) == (True, None)
    aggregate.fact_group_id = "independent-group"
    assert await checker.proven(aggregate) == (False, "population_plan_mismatch")
