"""Bug-10472 — a governed ratio of two counts must not truncate.

COUNT and COUNT DISTINCT are bigint in PostgreSQL (and SUM of an integer is an
integer on Redshift), so the old ``(left / right)`` rendering returned 2 for
5 orders over 2 customers. The renderer promotes the dividend to an exact
decimal and keeps a zero denominator from failing the query.
"""
from __future__ import annotations

import sqlglot

from src.tools.expressions import SELECT, normalize_node, render

COUNT_ORDERS = {"fn": "count", "args": [{"field": "order_id"}]}
DISTINCT_CUSTOMERS = {"fn": "count_distinct", "args": [{"field": "customer_id"}]}


def _render(raw):
    return render(normalize_node(raw, clause=SELECT))


def test_count_ratio_renders_exact_zero_safe_division():
    sql = _render({"arith": "div", "left": COUNT_ORDERS, "right": DISTINCT_CUSTOMERS})
    assert sql == (
        '(COUNT("order_id") * 1.0 / NULLIF(COUNT(DISTINCT "customer_id"), 0))'
    )


def test_planner_nullif_is_not_wrapped_twice():
    sql = _render({"arith": "div", "left": COUNT_ORDERS, "right": {
        "fn": "nullif", "args": [DISTINCT_CUSTOMERS, {"literal": 0}]}})
    assert sql == (
        '(COUNT("order_id") * 1.0 / NULLIF(COUNT(DISTINCT "customer_id"), 0))'
    )


def test_non_zero_literal_divisor_needs_no_guard():
    assert _render({"arith": "div", "left": COUNT_ORDERS, "right": {"literal": 100}}) == (
        '(COUNT("order_id") * 1.0 / 100)'
    )
    assert _render({"arith": "div", "left": COUNT_ORDERS, "right": {"literal": 0}}) == (
        '(COUNT("order_id") * 1.0 / NULLIF(0, 0))'
    )


def test_ratio_to_total_promotes_the_share():
    sql = _render({"fn": "ratio_to_total", "args": [COUNT_ORDERS]})
    assert sql == '(COUNT("order_id")) * 1.0 / NULLIF(SUM(COUNT("order_id")) OVER (), 0)'


def test_rendered_division_transpiles_to_every_source_dialect():
    expr = _render({"arith": "div", "left": COUNT_ORDERS, "right": DISTINCT_CUSTOMERS})
    for dialect in ("bigquery", "snowflake", "redshift", "postgres", "databricks"):
        out = sqlglot.transpile(f"SELECT {expr}", read="postgres", write=dialect)[0]
        assert "* 1.0 /" in out and "NULLIF(" in out, (dialect, out)
