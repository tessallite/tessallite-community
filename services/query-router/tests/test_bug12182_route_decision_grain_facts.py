"""Bug-12182: the router copies the matcher's grain facts into its decision.

The optimizer values aggregates from ``required_grain`` and
``requires_exact_grain`` as the query log records them, and the logger reads
them from the route decision. The matcher and the logger are tested on their
own; this covers the step between them, on a source and an aggregate route.

Test escape: no test drove ``route_query`` with these fields set.
Guard: this file. Tier: T1.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from conftest import make_agg_col, make_aggregate, make_bound_query, make_dimension, make_measure


def _query():
    m = make_measure("revenue")
    agg = make_aggregate(["country", "region"], [make_agg_col(m)])
    agg.is_stale = False
    bq = make_bound_query([make_dimension("country")], [m], grain=["country"])
    bq.resolved_dimensions_by_name = {"country": make_dimension("country")}
    return bq, agg


@pytest.mark.parametrize("served", [False, True])
async def test_route_decision_carries_the_matchers_grain_facts(served):
    from src.routing.aggregate_matcher import AggregateMatchResult
    from src.routing.pocket_matcher import PocketMatchResult
    from src.routing.router import route_query

    bq, agg = _query()
    with (
        patch("src.routing.router.find_best_pocket", new_callable=AsyncMock) as mock_pocket,
        patch("src.routing.router.find_best_aggregate", new_callable=AsyncMock) as mock_agg,
        patch("src.routing.router.validate_aggregate_route") as mock_validate,
        patch("src.routing.router.rewrite_for_source", new_callable=AsyncMock) as mock_source,
        patch("src.routing.router._resolve_aggregate_target_dialect", new_callable=AsyncMock) as mock_dialect,
        patch("src.routing.router.record_aggregate_miss", new_callable=AsyncMock),
    ):
        mock_pocket.return_value = PocketMatchResult()
        mock_agg.return_value = AggregateMatchResult(
            aggregate=agg if served else None,
            logical_to_aggregate_grain={"country": "country"} if served else {},
            required_grain=["country"],
            requires_exact_grain=True,
            grouped_grain=["country"],
            required_statistics=[("revenue", "count_distinct")],
        )
        mock_validate.return_value = (True, "")
        mock_dialect.return_value = "postgres"
        mock_source.return_value = "SELECT 1"

        decision = await route_query(bq, AsyncMock())

    assert decision.route_type == ("aggregate" if served else "source")
    assert decision.required_grain == ["country"]
    assert decision.requires_exact_grain is True

    assert decision.grouped_grain == ["country"]
    assert decision.required_statistics == [("revenue", "count_distinct")]
