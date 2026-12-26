"""QT-B — analytic expression vocabulary (statistics, windows) and the two
derived levels (result_filter, outer). The agent only renders governed SQL;
the query router computes every value."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.exec.query import build_sql
from src.pipeline import _field_roles_for_query_call, _plan_dict
from src.tools.expressions import (
    HAVING,
    SELECT,
    WHERE,
    ExpressionError,
    base_field_names,
    normalize_node,
    render,
)
from src.tools.spec import ToolCallParseError, parse_tool_call

SUM = {"fn": "sum", "args": [{"field": "net_sales"}]}
BY_SUM_DESC = {"order_by": [{"expr": SUM, "direction": "desc"}]}

_MATHEMATICAL_CASES = json.loads(
    (Path(__file__).resolve().parents[3] / "shared/semantic/tests/mathematical_cases.json").read_text()
)


@pytest.mark.parametrize("case", _MATHEMATICAL_CASES, ids=lambda case: case["id"])
def test_mathematical_tool_requests_are_advertised_and_accepted(case):
    from src.tools.spec import make_tool_spec

    expression = {"fn": case["fn"], "args": [{"literal": value} for value in case["args"]]}
    node = normalize_node(expression, clause=SELECT)
    assert base_field_names(node) == set()
    assert case["fn"] in make_tool_spec()
    call = parse_tool_call(json.dumps({"query": {
        "model_id": "math-model", "measures": [], "dimensions": [],
        "projections": [{"expr": expression, "alias": "result"}],
    }}))
    assert call.projection_refs[0].alias == "result"


@pytest.mark.parametrize("expression", [
    {"fn": "width_bucket", "args": [{"literal": 1}] * 3},
    {"fn": "random", "args": [{"literal": 1}]},
    {"fn": "random", "args": [{"literal": 1}, {"literal": 10}]},
    {"fn": "setseed", "args": [{"literal": 0.1}]},
    {"literal": [{"sql": "SELECT secret"}]},
])
def test_invalid_mathematical_tool_requests_fail_before_execution(expression):
    """Bug-14718. A bounded random request must not become a seeded draw."""
    with pytest.raises(ExpressionError):
        normalize_node(expression, clause=SELECT)


@pytest.mark.parametrize("operator", ["mod", "pow"])
def test_mathematical_binary_operators_retain_field_lineage(operator):
    node = normalize_node({"arith": operator, "left": SUM, "right": {"literal": 2}}, clause=SELECT)
    assert base_field_names(node) == {"net_sales"}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _MATHEMATICAL_CASES, ids=lambda case: case["id"])
async def test_native_mathematical_agent_query_values(case):
    import asyncpg
    from shared.source_executor import SourceConnection

    dsn = os.environ.get("TESSALLITE_MATH_TEST_DSN")
    if not dsn:
        pytest.skip("TESSALLITE_MATH_TEST_DSN must name an isolated PostgreSQL fixture")
    expression = {"fn": case["fn"], "args": [{"literal": value} for value in case["args"]]}
    call = parse_tool_call(json.dumps({"query": {
        "model_id": "math-model", "measures": [], "dimensions": [],
        "projections": [{"expr": expression, "alias": "result"}],
    }}))
    sql = build_sql("math_model", call, {})
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute("CREATE TEMP TABLE math_model(value numeric)")
        await connection.execute("INSERT INTO math_model VALUES (1)")
        rows = await SourceConnection(connection, "postgresql").fetch(sql)
        value = rows[0]["result"]
        if "range" in case:
            assert case["range"][0] <= value < case["range"][1]
        else:
            assert float(value) == pytest.approx(case["expected"], rel=1e-12, abs=1e-12)
    finally:
        await connection.close()


def _render(raw, clause=SELECT):
    return render(normalize_node(raw, clause=clause))


@pytest.mark.parametrize("raw,sql", [
    ({"fn": "stddev", "args": [{"field": "net_sales"}]}, 'STDDEV("net_sales")'),
    ({"fn": "variance", "args": [{"field": "net_sales"}]}, 'VARIANCE("net_sales")'),
    ({"fn": "median", "args": [{"field": "net_sales"}]},
     'PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "net_sales")'),
    ({"fn": "percentile", "args": [{"literal": 0.9}, {"field": "net_sales"}]},
     'PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY "net_sales")'),
    ({"fn": "ntile", "args": [{"literal": 4}], "over": BY_SUM_DESC},
     'NTILE(4) OVER (ORDER BY SUM("net_sales") DESC)'),
    ({"fn": "rank", "over": {"partition_by": [{"field": "channel_code"}], **BY_SUM_DESC}},
     'RANK() OVER (PARTITION BY "channel_code" ORDER BY SUM("net_sales") DESC)'),
    ({"fn": "dense_rank", "over": BY_SUM_DESC},
     'DENSE_RANK() OVER (ORDER BY SUM("net_sales") DESC)'),
    ({"fn": "row_number", "over": BY_SUM_DESC},
     'ROW_NUMBER() OVER (ORDER BY SUM("net_sales") DESC)'),
    ({"fn": "running_sum", "args": [SUM],
      "over": {"order_by": [{"expr": {"field": "business_date_month"}}]}},
     'SUM(SUM("net_sales")) OVER (ORDER BY "business_date_month" ASC '
     'ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)'),
    ({"fn": "moving_avg", "args": [SUM, {"literal": 3}],
      "over": {"order_by": [{"expr": {"field": "business_date_month"}}]}},
     'AVG(SUM("net_sales")) OVER (ORDER BY "business_date_month" ASC '
     'ROWS BETWEEN 2 PRECEDING AND CURRENT ROW)'),
    ({"fn": "lag", "args": [SUM],
      "over": {"order_by": [{"expr": {"field": "business_date_month"}}]}},
     'LAG(SUM("net_sales")) OVER (ORDER BY "business_date_month" ASC)'),
    ({"fn": "lag", "args": [SUM, {"literal": 12}],
      "over": {"order_by": [{"expr": {"field": "business_date_month"}}]}},
     'LAG(SUM("net_sales"), 12) OVER (ORDER BY "business_date_month" ASC)'),
    ({"fn": "avg", "args": [SUM], "over": {}}, 'AVG(SUM("net_sales")) OVER ()'),
    ({"fn": "ratio_to_total", "args": [SUM], "over": {"partition_by": [{"field": "channel_code"}]}},
     '(SUM("net_sales")) * 1.0 / NULLIF(SUM(SUM("net_sales")) OVER (PARTITION BY "channel_code"), 0)'),
    ({"fn": "stddev", "args": [SUM], "over": {}}, 'STDDEV(SUM("net_sales")) OVER ()'),
])
def test_new_functions_render_governed_sql(raw, sql):
    assert _render(raw) == sql


@pytest.mark.parametrize("raw,clause,message", [
    ({"fn": "rank"}, SELECT, "needs \"over\""),
    ({"fn": "rank", "over": {}}, SELECT, "needs over.order_by"),
    ({"fn": "rank", "over": BY_SUM_DESC}, WHERE, "not allowed in the where clause"),
    ({"fn": "rank", "over": BY_SUM_DESC}, HAVING, "not allowed in the having clause"),
    ({"fn": "avg", "args": [SUM], "over": {}}, HAVING, "not allowed in the having clause"),
    ({"fn": "sum", "args": [SUM]}, SELECT, "needs \"over\""),
    ({"fn": "median", "args": [SUM]}, SELECT, "needs \"over\""),
    ({"fn": "median", "args": [{"field": "x"}], "over": {}}, SELECT, "does not accept"),
    ({"fn": "count_distinct", "args": [{"field": "x"}], "over": {}}, SELECT, "does not accept"),
    ({"fn": "ratio_to_total", "args": [SUM], "over": {}}, SELECT, "does not accept"),
    ({"fn": "ratio_to_total", "args": [SUM], "over": BY_SUM_DESC}, SELECT, "does not accept"),
    ({"fn": "overall_avg", "args": [SUM]}, SELECT, "takes a measure field"),
    ({"fn": "overall_avg", "args": [{"case": [{"when": {"left": {"field": "x"}, "op": "gt",
      "right": {"literal": 1}}, "then": {"field": "x"}}]}]}, SELECT, "takes a measure field"),
    ({"fn": "overall_avg", "args": [{"field": "x"}]}, HAVING, "not allowed in the having clause"),
    ({"fn": "percentile", "args": [{"literal": 1.5}, {"field": "x"}]}, SELECT, "from 0 to 1"),
    ({"fn": "percentile", "args": [{"field": "p"}, {"field": "x"}]}, SELECT, "from 0 to 1"),
    ({"fn": "ntile", "args": [{"literal": 1}], "over": BY_SUM_DESC}, SELECT, "from 2 to 100"),
    ({"fn": "ntile", "args": [{"literal": "4"}], "over": BY_SUM_DESC}, SELECT, "from 2 to 100"),
    ({"fn": "moving_avg", "args": [SUM, {"literal": 1}],
      "over": {"order_by": [{"expr": {"field": "m"}}]}}, SELECT, "from 2 to 366"),
    ({"fn": "lag", "args": [SUM]}, SELECT, "needs \"over\""),
    ({"fn": "lag", "args": [SUM, {"literal": 0}], "over": BY_SUM_DESC}, SELECT, "from 1 to 366"),
    ({"arith": "div", "left": {"arith": "sub", "left": SUM, "right": SUM},
      "right": SUM}, SELECT, "always zero"),
    ({"fn": "sum", "args": [{"fn": "rank", "over": BY_SUM_DESC}]}, SELECT,
     "cannot take a window"),
    ({"fn": "rank", "over": {"order_by": [{"expr": {"fn": "rank", "over": BY_SUM_DESC}}]}},
     SELECT, "nested inside another window"),
    ({"fn": "rank", "over": {"order_by": [{"expr": SUM, "direction": "up"}]}}, SELECT,
     "direction"),
    ({"fn": "rank", "over": {"frame": "rows"}, "args": []}, SELECT, "unexpected key"),
])
def test_invalid_analytic_expressions_are_rejected(raw, clause, message):
    with pytest.raises(ExpressionError, match=message):
        normalize_node(raw, clause=clause)


def test_ranking_by_average_with_the_overall_average_and_a_split_within_a_group():
    """Bug-19626, Bug-19627: known answers on groups of unequal size. City A has
    the higher total, B the higher average; the average of averages is 75."""
    import sqlite3

    amount = {"field": "amount"}
    db = sqlite3.connect(":memory:")
    db.execute('CREATE TABLE "sales" ("city" TEXT, "card" TEXT, "amount" REAL)')
    db.executemany('INSERT INTO "sales" VALUES (?, ?, ?)', [
        ("A", "yes", 0), ("A", "no", 110), ("A", "no", 40), ("B", "yes", 100)])
    ranked = _call(measures=["amount"], dimensions=["city"], projections=[
        {"expr": {"fn": "avg", "args": [amount]}, "alias": "average"},
        {"expr": {"fn": "overall_avg", "args": [amount]}, "alias": "overall"},
    ], sort=[{"name": "average", "direction": "desc"}], limit=1, limit_explicit=True)
    rows = db.execute(build_sql("sales", ranked, {"amount": "SUM"}, sql_row_limit=1)).fetchall()
    assert rows == [("B", 100, 100, 62.5)]

    # A condition on the groups must not change the overall average: having
    # would leave only city A and turn 62.5 into 50, so it is sent back.
    kept = {"dimensions": ["city"], "measures": [], "projections": [
        {"expr": {"fn": "count", "args": [amount]}, "alias": "sales"},
        {"expr": {"fn": "round", "args": [{"fn": "overall_avg", "args": [amount]}, {"literal": 2}]},
         "alias": "overall"}]}
    for condition in ({"name": "amount", "op": "gt", "value": 120},
                      {"left": {"fn": "count", "args": [amount]}, "op": "gt", "right": {"literal": 1}}):
        with pytest.raises(ToolCallParseError, match="result_filter"):
            _call(**kept, having=[condition])
    filtered = _call(**kept, result_filter=[{"name": "sales", "op": "gt", "value": 1}])
    rows = db.execute(build_sql("sales", filtered, {})).fetchall()
    assert rows == [("A", 3, 62.5)]
    with pytest.raises(ToolCallParseError, match="not in outer"):
        _call(measures=["amount"], dimensions=["city"], outer={"projections": [
            {"expr": {"fn": "overall_avg", "args": [amount]}, "alias": "overall"}]})

    share = {"fn": "ratio_to_total", "args": [{"fn": "sum", "args": [amount]}],
             "over": {"partition_by": [{"field": "city"}]}}
    split = _call(measures=[], dimensions=["city", "card"],
                  projections=[{"expr": share, "alias": "part"}])
    rows = db.execute(build_sql("sales", split, {})).fetchall()
    assert rows == [("A", "no", 1.0), ("A", "yes", 0.0), ("B", "yes", 1.0)]


def test_scalar_functions_may_wrap_window_values():
    """round/abs over a share or a z-score stay valid (SQL allows a window
    inside a scalar function, only not inside an aggregate or window)."""
    share = {"fn": "ratio_to_total", "args": [SUM]}
    assert _render({"fn": "round", "args": [
        {"arith": "mul", "left": share, "right": {"literal": 100}}, {"literal": 2}]}) == (
        'ROUND(((SUM("net_sales")) * 1.0 / NULLIF(SUM(SUM("net_sales")) OVER (), 0) * 100), 2)'
    )
    z = {"arith": "div",
         "left": {"arith": "sub", "left": SUM, "right": {"fn": "avg", "args": [SUM], "over": {}}},
         "right": {"fn": "nullif", "args": [
             {"fn": "stddev", "args": [SUM], "over": {}}, {"literal": 0}]}}
    assert _render({"fn": "abs", "args": [z]}) == (
        'ABS(((SUM("net_sales") - AVG(SUM("net_sales")) OVER ()) * 1.0 / '
        'NULLIF(STDDEV(SUM("net_sales")) OVER (), 0)))'
    )


def test_window_fields_are_walked_for_persona_scope():
    node = normalize_node(
        {"fn": "rank", "over": {"partition_by": [{"field": "channel_code"}],
                                "order_by": [{"expr": SUM}]}},
        clause=SELECT,
    )
    assert base_field_names(node) == {"channel_code", "net_sales"}


def _call(**query):
    body = {"model_id": "00000000-0000-0000-0000-000000000001", "where": [],
            "having": [], "sort": [], **query}
    return parse_tool_call(json.dumps({"query": body}))


TOP_PER_GROUP = dict(
    measures=["net_sales"],
    dimensions=["channel_code", "merchant_category"],
    projections=[{"expr": {"fn": "row_number", "over": {
        "partition_by": [{"field": "channel_code"}], **BY_SUM_DESC}}, "alias": "rank_in_channel"}],
    sort=[{"name": "channel_code", "direction": "asc"},
          {"name": "rank_in_channel", "direction": "asc"}],
    result_filter=[{"name": "rank_in_channel", "op": "lte", "value": 2}],
)


def test_result_filter_renders_an_outer_select_over_the_governed_query():
    sql = build_sql("modelx", _call(**TOP_PER_GROUP), {"net_sales": "SUM"})
    assert sql == (
        'SELECT "channel_code", "merchant_category", "net_sales", "rank_in_channel" FROM '
        '(SELECT "channel_code", "merchant_category", SUM("net_sales") AS "net_sales", '
        'ROW_NUMBER() OVER (PARTITION BY "channel_code" ORDER BY SUM("net_sales") DESC) '
        'AS "rank_in_channel" FROM "modelx" GROUP BY "channel_code", "merchant_category") '
        'AS "ranked" WHERE "rank_in_channel" <= 2 '
        'ORDER BY "channel_code" ASC, "rank_in_channel" ASC NULLS LAST LIMIT 101'
    )


AVG_MONTHLY = dict(
    measures=["net_sales"],
    dimensions=[{"name": "business_date", "grain": "month"}],
    outer={"projections": [{"expr": {"fn": "avg", "args": [{"field": "net_sales"}]},
                            "alias": "avg_monthly_net_sales"}]},
)

COHORT = dict(
    measures=["net_sales"],
    dimensions=["customer_id"],
    projections=[{"expr": {"fn": "min", "args": [{"field": "business_date"}]},
                  "alias": "first_date"}],
    outer={
        "dimensions": [{"name": "first_date", "grain": "month"}],
        "projections": [
            {"expr": {"fn": "count", "args": [{"field": "customer_id"}]}, "alias": "customers"},
            {"expr": {"fn": "sum", "args": [{"field": "net_sales"}]}, "alias": "cohort_net_sales"},
        ],
    },
)


def test_outer_aggregates_the_inner_result_as_a_derived_table():
    sql = build_sql("modelx", _call(**AVG_MONTHLY), {"net_sales": "SUM"})
    assert sql.startswith(
        'SELECT AVG("net_sales") AS "avg_monthly_net_sales" FROM (SELECT '
        'DATE_TRUNC(\'month\', "business_date") AS "business_date_month", '
        'SUM("net_sales") AS "net_sales" FROM "modelx" GROUP BY '
        'DATE_TRUNC(\'month\', "business_date")) AS "base" LIMIT '
    )
    cohort = build_sql("modelx", _call(**COHORT), {"net_sales": "SUM"})
    assert cohort == (
        'SELECT DATE_TRUNC(\'month\', "first_date") AS "first_date_month", '
        'COUNT("customer_id") AS "customers", SUM("net_sales") AS "cohort_net_sales" '
        'FROM (SELECT "customer_id", SUM("net_sales") AS "net_sales", '
        'MIN("business_date") AS "first_date" FROM "modelx" GROUP BY "customer_id") AS "base" '
        'GROUP BY DATE_TRUNC(\'month\', "first_date") ORDER BY "first_date_month" ASC LIMIT 101'
    )


@pytest.mark.parametrize("query,message", [
    (dict(AVG_MONTHLY, outer={"projections": [
        {"expr": {"fn": "avg", "args": [{"field": "discount_amount"}]}}]}),
     "not an output column of the inner query"),
    (dict(AVG_MONTHLY, outer={"dimensions": ["channel_code"], "projections": [
        {"expr": {"fn": "avg", "args": [{"field": "net_sales"}]}}]}),
     "not an output column of the inner query"),
    (dict(AVG_MONTHLY, outer={"dimensions": ["business_date_month"]}),
     "at least one projection"),
    (dict(AVG_MONTHLY, outer={"projections": [], "having": []}), "unexpected key"),
    (dict(TOP_PER_GROUP, result_filter=[{"name": "net_sales_rank", "op": "lte", "value": 2}]),
     "not an output column"),
    (dict(TOP_PER_GROUP, result_filter=[{"name": "rank_in_channel", "op": "like", "value": "1"}]),
     "Invalid result_filter operator"),
    (dict(TOP_PER_GROUP, result_filter=[{"name": "rank_in_channel", "op": "between", "value": 2}]),
     "2-element list"),
    (dict(TOP_PER_GROUP, result_filter=[{"name": "rank_in_channel", "op": "lte",
                                         "value": {"field": "x"}}]),
     "numbers or strings"),
    (dict(TOP_PER_GROUP, sort=[{"name": "merchant_name", "direction": "asc"}]),
     "must be an output column"),
    (dict(AVG_MONTHLY, sort=[{"name": "net_sales", "direction": "desc"}]),
     "must be an output column"),
])
def test_derived_levels_reject_references_outside_the_inner_output(query, message):
    with pytest.raises(ToolCallParseError, match=message):
        _call(**query)


def test_derived_levels_round_trip_through_the_plan_and_block_excel_replay():
    for query in (TOP_PER_GROUP, COHORT):
        call = _call(**query)
        replayed = parse_tool_call(json.dumps(_plan_dict(call)))
        assert build_sql("modelx", replayed, {"net_sales": "SUM"}) == build_sql(
            "modelx", call, {"net_sales": "SUM"})
    from src.pipeline import _has_calculated_output
    assert _has_calculated_output(_call(**AVG_MONTHLY))
    assert _has_calculated_output(_call(**TOP_PER_GROUP))
    assert not _has_calculated_output(_call(measures=["net_sales"], dimensions=["channel_code"]))


def test_outer_result_roles_come_from_the_outer_columns():
    roles = _field_roles_for_query_call(_call(**COHORT), SimpleNamespace(model_profiles=[]))
    by_name = {role.name: role for role in roles}
    assert set(by_name) == {"first_date_month", "customers", "cohort_net_sales"}
    assert by_name["customers"].role.value == "single_metric"

