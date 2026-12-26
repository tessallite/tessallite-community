"""A measure's own default aggregation decides the statistic it is served by.

On the aggregate route the required stat column is the measure's
``default_agg``; the derived-exact request asks for the same stat. (The DAX
inline aggregate overrides that Bug-7796 once applied here were retired with
the router's DAX protocol, Bug-10554 / Bug-12446.)
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from conftest import make_measure, make_dimension, make_agg_col, make_aggregate, make_bound_query
from src.routing.aggregate_matcher import find_best_aggregate

_PATCH = "src.routing.aggregate_matcher.load_active_aggregates"

pytestmark = pytest.mark.asyncio


async def test_default_agg_is_the_required_stat():
    """The measure's default_agg is the required stat. Aggregate matches."""
    m = make_measure("amount", default_agg="avg")
    agg = make_aggregate(
        ["country"],
        [
            make_agg_col(m, "avg"),
            make_agg_col(m, "sum"),
            make_agg_col(m, "count"),
        ],
    )
    bq = make_bound_query([make_dimension("country")], [m])

    with patch(_PATCH, new_callable=AsyncMock, return_value=[agg]):
        result = await find_best_aggregate(bq, AsyncMock())

    assert result.aggregate is agg


async def test_derived_exact_request_uses_default_agg():
    """_build_measure_requests asks for the measure's default_agg."""
    from src.routing.router import _build_measure_requests

    m = make_measure("amount", default_agg="avg")
    bq = make_bound_query([make_dimension("country")], [m])

    result = _build_measure_requests(bq)

    assert result is not None
    assert len(result) == 1
    assert result[0].measure_name == "amount"
    assert result[0].requested_stat == "avg"
