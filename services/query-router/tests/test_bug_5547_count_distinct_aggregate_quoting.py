"""Stored aggregate statistics are read as physical identifiers."""
from __future__ import annotations

import pytest
import sqlglot
from sqlglot import exp

from src.ir.logical_query import SelectExpression
from src.rewrite.query_rewriter import rewrite_for_aggregate

from conftest import (
    make_agg_col,
    make_aggregate,
    make_bound_query,
    make_dimension,
    make_measure,
)


@pytest.mark.parametrize("dialect", ["postgres", "bigquery", "redshift", "spark"])
@pytest.mark.parametrize("statistic,expression", [
    ("count_distinct", "COUNT(DISTINCT customer_id)"),
    ("p50", "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY customer_id)"),
])
def test_exact_grain_reads_the_requested_statistic_column(dialect, statistic, expression):
    measure = make_measure("metric", default_agg=statistic, is_additive=False)
    aggregate = make_aggregate(["region"], [make_agg_col(measure, statistic)])
    bound = make_bound_query([make_dimension("region")], [measure], grain=["region"])
    bound.logical_query.select_expressions = [SelectExpression(
        raw_text=expression,
        alias="metric",
        classification="analytical",
        agg_function=statistic,
        inner_column="metric",
        inner_literal=None,
    )]

    statement = sqlglot.parse_one(rewrite_for_aggregate(bound, aggregate, dialect), read=dialect)
    value = statement.expressions[0].this
    assert isinstance(value, exp.Column)
    assert value.name == f"metric__{statistic}"


def test_additive_sum_still_correct_on_bigquery():
    """Guard: the fix must not break the additive path that already worked."""
    m = make_measure("revenue", default_agg="sum")
    d = make_dimension("region")
    agg = make_aggregate(["region"], [make_agg_col(m, "sum")])
    agg.grain_physical_cols = ["region"]

    sel = SelectExpression(
        raw_text="SUM(revenue)",
        alias="revenue",
        classification="analytical",
        agg_function="sum",
        inner_column="revenue",
        inner_literal=None,
    )
    bq = make_bound_query([d], [m], grain=["region"])
    bq.logical_query.select_expressions = [sel]

    sql = rewrite_for_aggregate(bq, agg, target_dialect="bigquery")
    assert "`revenue__sum`" in sql
    assert '"revenue__sum"' not in sql
