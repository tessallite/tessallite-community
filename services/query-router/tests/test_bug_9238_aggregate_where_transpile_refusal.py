"""A filtered aggregate whose SQL cannot render falls back to the governed source."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from src.ir.logical_query import LogicalFilter
from src.rewrite import aggregate as aggregate_mod

from conftest import make_agg_col, make_aggregate, make_bound_query, make_dimension, make_measure


def _filtered_query():
    m = make_measure("revenue")
    agg = make_aggregate(["country"], [make_agg_col(m)])
    agg.is_stale = False
    bq = make_bound_query(
        [make_dimension("country")], [m],
        filters=[LogicalFilter("country", "eq", "DE")],
        grain=["country"],
    )
    bq.resolved_dimensions_by_name = {"country": make_dimension("country")}
    return bq, agg


@pytest.mark.parametrize("render_error", [ValueError, RuntimeError])
async def test_router_serves_from_source_when_the_filtered_aggregate_cannot_render(
    monkeypatch, render_error,
):
    from src.routing.aggregate_matcher import AggregateMatchResult
    from src.routing.pocket_matcher import PocketMatchResult
    from src.routing.router import route_query

    render = aggregate_mod.render_tree_for_dialect

    def fail_render(statement, target_dialect):
        if statement.args.get("where"):
            raise render_error("SQL generation failed")
        return render(statement, target_dialect)

    monkeypatch.setattr(aggregate_mod, "render_tree_for_dialect", fail_render)
    bq, agg = _filtered_query()

    with (
        patch("src.routing.router._try_derived_exact_route", return_value=None),
        patch("src.routing.router.find_best_pocket", new_callable=AsyncMock) as mock_pocket,
        patch("src.routing.router.find_best_aggregate", new_callable=AsyncMock) as mock_agg,
        patch("src.routing.router.validate_aggregate_route") as mock_validate,
        patch("src.routing.router.rewrite_for_source", new_callable=AsyncMock) as mock_source,
        patch("src.routing.router._check_aggregate_connection", AsyncMock(return_value=("bigquery", "bigquery", None, None))),
        patch("src.routing.router.record_aggregate_miss", new_callable=AsyncMock),
    ):
        mock_pocket.return_value = PocketMatchResult()
        mock_agg.return_value = AggregateMatchResult(
            aggregate=agg, logical_to_aggregate_grain={"country": "country"},
        )
        mock_validate.return_value = (True, "")
        mock_source.return_value = "SELECT `country`, SUM(`revenue`) FROM `src` WHERE `country` = 'DE' GROUP BY `country`"

        decision = await route_query(bq, AsyncMock())

    assert decision.route_type == "source"
    assert decision.rewritten_query == mock_source.return_value
    assert "SQL generation failed" in decision.reason
