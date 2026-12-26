"""Cumulative KPI calculations must not combine per-period distinct counts."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.api import kpis


@pytest.mark.asyncio
@pytest.mark.parametrize("calculation", ["trailing_sum", "moving_avg"])
@pytest.mark.parametrize(("expression", "aggregation"), [
    ('count_distinct(measure("customers"))', "sum"),
    ('measure("customers")', "count_distinct"),
    ('measure("revenue") + count_distinct(measure("customers"))', "sum"),
])
async def test_period_evaluation_refuses_distinct_counts_before_querying(
    monkeypatch, calculation, expression, aggregation,
):
    execute = AsyncMock()
    monkeypatch.setattr(kpis, "_execute_via_router", execute)
    result = await kpis._evaluate_expression_via_sql(
        f'{calculation}({expression}, "month", 3)', uuid4(), "Sales", "token",
        {"customers": SimpleNamespace(default_agg=aggregation)},
        SimpleNamespace(calc_agg_mode="automatic"),
        time_column="order_date",
    )

    assert isinstance(result, kpis._TIDecompositionFailed)
    assert "double-count distinct values" in result.detail
    execute.assert_not_called()
