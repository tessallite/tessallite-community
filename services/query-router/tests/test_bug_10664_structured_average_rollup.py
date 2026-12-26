"""Bug-10664: an average rolled up from a finer aggregate is total / count on
the structured-query path too (no SELECT expressions: headless / plugin).

Source rows UK/A: 10, 10; UK/B: 100. The average by country is
(20 + 100) / (2 + 1) = 40; summing the stored city averages gives 110.
Tier: T3 (wrong numbers).
"""
from __future__ import annotations

import sqlite3
import uuid
from types import SimpleNamespace

import pytest
import sqlglot

from conftest import make_agg_col, make_aggregate, make_bound_query, make_dimension, make_measure
from src.rewrite.aggregate import AggregateRewriteUnsupported, rewrite_for_aggregate

pytestmark = pytest.mark.unit


def _rewrite(stats):
    amount = make_measure("amount", default_agg="avg", is_additive=False)
    aggregate = make_aggregate(["country", "city"], [make_agg_col(amount, s) for s in stats])
    aggregate.grain_physical_cols = ["country", "city"]
    bound = make_bound_query([make_dimension("country")], [amount], grain=["country"])
    assert not bound.logical_query.select_expressions  # the structured path
    return rewrite_for_aggregate(bound, aggregate, "postgres")


@pytest.mark.parametrize("input_type", ["INTEGER", "DECIMAL(18,2)"])
def test_structured_average_rolls_up_from_sum_and_count(input_type):
    amount = make_measure("amount", default_agg="avg", is_additive=False)
    amount.source_column_id = uuid.uuid4()
    aggregate = make_aggregate(["country", "city"], [make_agg_col(amount, s) for s in ("sum", "count", "avg")])
    aggregate.grain_physical_cols = ["country", "city"]

    def build(exact: bool) -> str:
        grain = ["country", "city"] if exact else ["country"]
        bound = make_bound_query([make_dimension(name) for name in grain], [amount], grain=grain)
        bound.deployed_shape = SimpleNamespace(columns_by_id={
            str(amount.source_column_id): {"data_type": input_type},
        })
        assert not bound.logical_query.select_expressions  # the structured path
        return rewrite_for_aggregate(bound, aggregate, "postgres")

    conn = sqlite3.connect(":memory:")
    conn.execute("ATTACH DATABASE ':memory:' AS aggregates")
    conn.execute(
        "CREATE TABLE aggregates.agg_table (country TEXT, city TEXT, "
        '"amount__sum" REAL, "amount__count" REAL, "amount__avg" REAL)'
    )
    conn.executemany(
        "INSERT INTO aggregates.agg_table VALUES (?, ?, ?, ?, ?)",
        [
            ("UK", "A", 20, 2, 10),
            ("UK", "B", 100, 1, 100),
            ("UK", "C", None, None, None),
            ("ZERO", "Z", 0, 0, None),
        ],
    )
    coarser = dict(conn.execute(sqlglot.transpile(build(False), read="postgres", write="sqlite")[0]).fetchall())
    assert coarser == {"UK": 40.0, "ZERO": None}
    exact = {
        (country, city): value
        for country, city, value in conn.execute(
            sqlglot.transpile(build(True), read="postgres", write="sqlite")[0]
        ).fetchall()
    }
    assert exact == {("UK", "A"): 10.0, ("UK", "B"): 100.0, ("UK", "C"): None, ("ZERO", "Z"): None}


def test_an_aggregate_with_only_stored_averages_cannot_roll_up():
    with pytest.raises(AggregateRewriteUnsupported):
        _rewrite(["avg"])


@pytest.mark.parametrize("input_type", ["INTEGER", "BIGINT", "DECIMAL(18,2)", None])
@pytest.mark.parametrize("exact", [True, False])
def test_redshift_stored_average_is_answered_by_the_source(input_type, exact):
    """Bug-16432, Bug-13423: a Redshift-stored total / count cannot keep the
    source AVG's widened scale, so the aggregate route refuses and the source answers."""
    amount = make_measure("amount", default_agg="avg", is_additive=False)
    amount.source_column_id = uuid.uuid4()
    aggregate = make_aggregate(["country", "city"], [
        make_agg_col(amount, stat) for stat in ("sum", "count", "avg")
    ])
    aggregate.grain_physical_cols = ["country", "city"]
    grain = ["country", "city"] if exact else ["country"]
    bound = make_bound_query([make_dimension(name) for name in grain], [amount], grain=grain)
    if input_type is not None:
        bound.deployed_shape = SimpleNamespace(columns_by_id={
            str(amount.source_column_id): {"data_type": input_type},
        })
    with pytest.raises(AggregateRewriteUnsupported, match="unknown numerator type"):
        rewrite_for_aggregate(bound, aggregate, "redshift", source_dialect="redshift")


_TARGETS = {
    "postgresql": "postgres", "bigquery": "bigquery", "hadoop_spark": "spark",
    "databricks": "databricks", "snowflake": "snowflake", "sqlserver": "tsql",
}
# A whole-number average follows the target's own AVG of whole numbers:
# floating point on BigQuery and Spark, exact division elsewhere.
_WHOLE_NUMBER_NUMERATOR = {
    "postgresql": "DECIMAL", "bigquery": "FLOAT64", "hadoop_spark": "DOUBLE",
    "databricks": "DOUBLE", "snowflake": "* 1.", "sqlserver": "* 1.",
}


def _numerator(sql: str, dialect: str) -> str:
    division = sqlglot.parse_one(sql, read=dialect).find(sqlglot.exp.Div)
    assert isinstance(division.expression, sqlglot.exp.Nullif)
    numerator = division.this
    if isinstance(numerator, sqlglot.exp.Cast):
        return numerator.to.sql(dialect=dialect)
    assert isinstance(numerator, sqlglot.exp.Mul) and numerator.expression.this == "1."
    return "* 1."


@pytest.mark.parametrize("connector", list(_TARGETS))
@pytest.mark.parametrize("input_type", ["INTEGER", "DECIMAL(18,2)"])
@pytest.mark.parametrize("exact", [True, False])
def test_stored_average_and_its_probe_render_the_same_target_arithmetic(connector, input_type, exact):
    """Bug-16432: the shared builder emits one canonical average; the render
    boundary alone applies the target's arithmetic, for serving and for the
    connection probe that certifies it."""
    from shared.connection_behaviour import probes_for
    from src.rewrite.dialects import render_behaviour_probe

    dialect = _TARGETS[connector]
    amount = make_measure("amount", default_agg="avg", is_additive=False)
    amount.source_column_id = uuid.uuid4()
    aggregate = make_aggregate(["country", "city"], [
        make_agg_col(amount, stat) for stat in ("sum", "count", "avg")
    ])
    aggregate.grain_physical_cols = ["country", "city"]
    grain = ["country", "city"] if exact else ["country"]
    bound = make_bound_query([make_dimension(name) for name in grain], [amount], grain=grain)
    bound.deployed_shape = SimpleNamespace(columns_by_id={
        str(amount.source_column_id): {"data_type": input_type},
    })
    served = rewrite_for_aggregate(bound, aggregate, dialect, source_dialect="postgres")
    probe_key = "rollup_int_third" if input_type == "INTEGER" else "rollup_decimal_third"
    probe = next(p for p in probes_for(connector) if p.key == probe_key)
    measured = render_behaviour_probe(connector, probe.statement)
    expected = _WHOLE_NUMBER_NUMERATOR[connector] if input_type == "INTEGER" else "* 1."
    assert _numerator(served, dialect) == _numerator(measured, dialect) == expected


@pytest.mark.parametrize("connector", ["bigquery", "hadoop_spark", "snowflake", "sqlserver"])
def test_measure_filter_keeps_whole_number_average_arithmetic(connector):
    from src.ir.logical_query import BoundMeasurePredicate

    dialect = _TARGETS[connector]
    amount = make_measure("amount", default_agg="avg", is_additive=False)
    amount.source_column_id = uuid.uuid4()
    aggregate = make_aggregate(["country", "city"], [
        make_agg_col(amount, stat) for stat in ("sum", "count", "avg")
    ])
    aggregate.grain_physical_cols = ["country", "city"]
    bound = make_bound_query([make_dimension("country")], [amount], grain=["country"])
    bound.deployed_shape = SimpleNamespace(columns_by_id={
        str(amount.source_column_id): {"data_type": "INTEGER"},
    })
    bound.resolved_measure_filters = [
        BoundMeasurePredicate(
            measure_id=str(amount.id),
            measure_name="amount",
            effective_aggregation="avg",
            operator="gt",
            value=10,
            value_type="number",
        )
    ]
    served = rewrite_for_aggregate(bound, aggregate, dialect, source_dialect="postgres")
    tree = sqlglot.parse_one(served, read=dialect)
    having = tree.args.get("having")
    assert having is not None
    assert _numerator(having.this.sql(dialect=dialect), dialect) == _WHOLE_NUMBER_NUMERATOR[connector]


def _division_numerator(node: sqlglot.exp.Expression) -> sqlglot.exp.Expression:
    division = node if isinstance(node, sqlglot.exp.Div) else node.find(sqlglot.exp.Div)
    assert isinstance(division.expression, sqlglot.exp.Nullif)
    return division.this


@pytest.mark.parametrize(("connector", "float_type"), [("bigquery", "FLOAT64"), ("hadoop_spark", "DOUBLE")])
def test_authored_decimal_division_keeps_its_cast_beside_a_generated_average(connector, float_type):
    """Only a generated average takes the target's floating AVG arithmetic.

    An authored ``CAST(SUM(a) AS NUMERIC) / NULLIF(SUM(b), 0)`` has the same
    shape as the canonical average and must stay exact decimal arithmetic in
    the projection, inside a larger expression, and in HAVING.
    """
    from src.parsing.sql_parser import parse_sql_to_ir

    dialect = _TARGETS[connector]
    amount = make_measure("amount", default_agg="avg", is_additive=False)
    amount.source_column_id = uuid.uuid4()
    quantity = make_measure("quantity")
    aggregate = make_aggregate(["country", "city"], [
        *(make_agg_col(amount, stat) for stat in ("sum", "count", "avg")),
        make_agg_col(quantity, "sum"),
    ])
    aggregate.grain_physical_cols = ["country", "city"]
    ratio = "CAST(SUM(amount) AS NUMERIC) / NULLIF(SUM(quantity), 0)"
    raw = (
        f"SELECT country, AVG(amount) AS average, {ratio} AS ratio, "
        f"AVG(amount) + {ratio} AS combined FROM model GROUP BY country "
        f"HAVING {ratio} > 1 AND AVG(amount) > 10"
    )
    bound = make_bound_query(
        [make_dimension("country")], [amount, quantity], raw_sql=raw, grain=["country"],
    )
    parsed = parse_sql_to_ir(raw, "model-1")
    bound.logical_query.select_expressions = parsed.select_expressions
    bound.logical_query.having_raw = parsed.having_raw
    bound.deployed_shape = SimpleNamespace(columns_by_id={
        str(amount.source_column_id): {"data_type": "INTEGER"},
    })

    served = sqlglot.parse_one(
        rewrite_for_aggregate(bound, aggregate, dialect, source_dialect="postgres"), read=dialect,
    )
    outputs = {select.alias_or_name: select.this for select in served.selects}

    def is_float(numerator):
        return isinstance(numerator, sqlglot.exp.Cast) and numerator.to.sql(dialect=dialect) == float_type

    def is_decimal(numerator):
        return isinstance(numerator, sqlglot.exp.Cast) and numerator.to.is_type("decimal")

    assert is_float(_division_numerator(outputs["average"]))
    assert is_decimal(_division_numerator(outputs["ratio"]))
    combined = outputs["combined"].unnest()
    assert isinstance(combined, sqlglot.exp.Add)
    assert is_float(_division_numerator(combined.this.unnest()))
    assert is_decimal(_division_numerator(combined.expression.unnest()))
    having = served.args["having"].this.unnest()
    assert isinstance(having, sqlglot.exp.And)
    assert is_decimal(_division_numerator(having.this.unnest().this.unnest()))
    assert is_float(_division_numerator(having.expression.unnest().this.unnest()))


@pytest.mark.parametrize("dialect", ["bigquery", "spark", "snowflake", "tsql", "redshift"])
def test_authored_division_shaped_like_an_average_is_not_retyped(dialect):
    """SQL text, including a metadata comment, cannot mark a division as a generated average."""
    from shared.semantic.calculated_expression import is_whole_number_average, weighted_average
    from src.rewrite.dialects import render_tree_for_dialect

    generated = weighted_average(sqlglot.exp.column("x"), sqlglot.exp.column("y"), input_type="integer")
    assert is_whole_number_average(generated.unnest())
    for authored in (
        generated.sql(dialect="postgres"),
        "CAST(x AS NUMERIC) /* sqlglot.meta tessallite_whole_number_average */ / NULLIF(y, 0)",
    ):
        tree = sqlglot.parse_one(f"SELECT {authored} AS ratio FROM t", read="postgres")
        assert not any(is_whole_number_average(node) for node in tree.find_all(sqlglot.exp.Div))
        numerator = _division_numerator(sqlglot.parse_one(render_tree_for_dialect(tree, dialect), read=dialect))
        assert isinstance(numerator, sqlglot.exp.Cast)
        assert numerator.to.is_type("decimal")
