"""Guards for residual L7 KPI debt Bugs 9478 / 9480 / 9481."""
from __future__ import annotations

import pytest

from src.kpi_compiler import CompilerContext, compile_expression


@pytest.mark.parametrize(
    "mode",
    [
        "automatic",
        "aggregate_first",
        "aggregate_of_aggregate",
        "semi_additive",
        "manual",
        "row_first",
        "pre_aggregated",
    ],
)
def test_bug9480_agg_of_agg_never_nests_sum_sum(mode: str):
    """Bug-9480: inner grain wrap must not double-aggregate the measure."""
    ctx = CompilerContext(
        model_slug="m",
        calc_agg_mode=mode,
        inner_agg="sum",
        outer_agg="avg",
        inner_grain="month",
        time_column="as_of_date",
    )
    sql = compile_expression('measure("Balance")', ctx).sql
    assert "SUM(SUM(" not in sql.upper().replace(" ", ""), sql
    assert 'SUM("Balance")' in sql or '"Balance"' in sql, sql


def test_bug9481_carry_forward_share_refuses_at_compile():
    ctx = CompilerContext(
        model_slug="m",
        calc_agg_mode="row_first",
        carry_forward=True,
        share_type="share_of",
        share_dimension="Region",
        base_expression='measure("Balance")',
        time_column="as_of_date",
    )
    with pytest.raises(ValueError, match="carry_forward"):
        compile_expression('measure("Balance")', ctx)
