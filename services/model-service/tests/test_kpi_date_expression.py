"""Bug-11038: the date expressions a KPI filter or time window accepts.

Each case is the text a modeller writes and the PostgreSQL text the KPI
predicate carries. What PostgreSQL makes of that text is proven in
``integration/test_kpi_date_expression_real_postgres.py``.
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from shared.semantic.kpi_expression import validate_expression
from shared.semantic.expression_functions import parse_scalar_expression
from shared.semantic.uda_validation import ALLOWED_FUNCTIONS, validate_uda_ast
from src.kpi_date_expression import (
    KPI_DATE_FUNCTIONS,
    compile_kpi_date_expression,
)

pytestmark = pytest.mark.unit

# (what the modeller writes, what the predicate carries)
ACCEPTED = [
    ("now()", "(CURRENT_TIMESTAMP)"),
    ("CURRENT_TIMESTAMP", "(CURRENT_TIMESTAMP)"),
    ("transaction_timestamp()", "(CURRENT_TIMESTAMP)"),
    ("CURRENT_DATE", "(CURRENT_DATE)"),
    ("CURRENT_TIME", "(CURRENT_TIME)"),
    ("LOCALTIMESTAMP", "(LOCALTIMESTAMP)"),
    ("LOCALTIME", "(LOCALTIME)"),
    ("statement_timestamp()", "(STATEMENT_TIMESTAMP())"),
    ("clock_timestamp()", "(CLOCK_TIMESTAMP())"),
    ("CAST(timeofday() AS TIMESTAMP)", "(CAST(TIMEOFDAY() AS TIMESTAMP))"),
    ("'today'", "((CURRENT_DATE))"),
    ("'tomorrow'", "((CAST(CURRENT_DATE + INTERVAL '1 DAY' AS DATE)))"),
    ("'yesterday'", "((CAST(CURRENT_DATE - INTERVAL '1 DAY' AS DATE)))"),
    ("'now'", "((CURRENT_TIMESTAMP))"),
    ("CAST('today' AS DATE)", "(CAST((CURRENT_DATE) AS DATE))"),
    ("TIMESTAMP 'now'", "(CAST((CURRENT_TIMESTAMP) AS TIMESTAMP))"),
    ("EXTRACT(YEAR FROM CURRENT_DATE)", "(EXTRACT(YEAR FROM CURRENT_DATE))"),
    ("date_part('year', now())", "(EXTRACT(year FROM CURRENT_TIMESTAMP))"),
    ("DATE_TRUNC('month', CURRENT_DATE)", "(DATE_TRUNC('MONTH', CURRENT_DATE))"),
    ("age(CURRENT_DATE, DATE '2026-01-01')", "(AGE(CURRENT_DATE, CAST('2026-01-01' AS DATE)))"),
    ("CURRENT_DATE - INTERVAL '30 days'", "(CURRENT_DATE - INTERVAL '30 DAYS')"),
    ("'2026-01-01'", "(CAST('2026-01-01' AS DATE))"),
    ("CURRENT_DATE -- a note", "(CURRENT_DATE)"),
]

# (what the modeller writes, part of the reason given)
REFUSED = [
    ("order_date", "cannot refer to a field of the model"),
    ("DATE_TRUNC('month', order_date)", "cannot refer to a field of the model"),
    ("(SELECT MAX(d) FROM t)", "is not allowed in a KPI date expression"),
    ("SUM(1)", "is not allowed in a KPI date expression"),
    ("CURRENT_DATE > '2026-01-01'", "is not allowed in a KPI date expression"),
    ("pg_sleep(5)", "Unsupported function(s) in a KPI date expression: PG_SLEEP"),
    ("to_char(now(), 'YYYY')", "Unsupported function(s)"),
    ("UPPER('today')", "Unsupported function(s) in a KPI date expression: UPPER"),
    ("'next week'", "is not a date"),
    ("CURRENT_DATE, CURRENT_DATE", "exactly one expression is expected"),
    ("CURRENT_DATE FROM payments", "exactly one expression is expected"),
    ("CURRENT_DATE; DROP TABLE payments", "Expression parse error"),
    ("", "a date expression is required"),
    (None, "a date expression is required"),
]


@pytest.mark.parametrize("written, carried", ACCEPTED)
def test_an_allowed_date_expression_is_carried_as_standard_sql(written, carried):
    assert compile_kpi_date_expression(written) == carried


@pytest.mark.parametrize("written, reason", REFUSED)
def test_anything_else_is_refused_with_the_reason(written, reason):
    with pytest.raises(ValueError) as refused:
        compile_kpi_date_expression(written)
    assert reason in str(refused.value)


def test_what_is_carried_is_itself_an_allowed_expression():
    """Nothing outside the list is ever written into a predicate."""
    for _written, carried in ACCEPTED:
        compile_kpi_date_expression(carried)


TIME_OF_QUERY = [
    "now()", "CURRENT_TIMESTAMP", "transaction_timestamp()", "CURRENT_DATE", "CURRENT_TIME",
    "LOCALTIMESTAMP", "LOCALTIME", "statement_timestamp()", "clock_timestamp()", "timeofday()",
    "DATE_TRUNC('month', order_date)", "age(order_date)",
]


def test_the_time_of_query_functions_are_on_the_kpi_list_only():
    """A user-defined attribute feeds measures, time comparisons and
    aggregates, whose values must not depend on when a query runs."""
    assert KPI_DATE_FUNCTIONS & ALLOWED_FUNCTIONS == {"EXTRACT", "CAST"}


@pytest.mark.parametrize("expression", TIME_OF_QUERY)
def test_a_user_defined_attribute_still_refuses_them(expression):
    import types

    table = types.SimpleNamespace(alias="orders", physical_name="s.orders", schema_name="s")
    columns = {"order_date": types.SimpleNamespace(id="c1", column_name="order_date")}
    with pytest.raises(ValueError) as refused:
        validate_uda_ast(parse_scalar_expression(expression), table=table, columns_by_name=columns)
    assert "Unsupported function(s)" in str(refused.value)


@pytest.mark.parametrize("expression", [
    "now()", "CURRENT_DATE", "date_trunc('month', measure(\"Revenue\"))",
    "measure(\"Revenue\") * extract(year from current_date)",
])
def test_a_kpi_formula_still_refuses_them(expression):
    result = validate_expression(expression, model_measures={"Revenue"})
    assert not result.valid


@pytest.mark.parametrize("keyword", ["CURRENT_DATE", "CURRENT_TIME", "LOCALTIME", "LOCALTIMESTAMP"])
@pytest.mark.parametrize("dialect", ["postgres", "bigquery", "redshift", "tsql", "snowflake"])
def test_kpi_date_keywords_reach_the_shared_dialect_owner(keyword, dialect):
    import sqlglot
    from shared.sqlglot_compat import register_bigquery_patches

    register_bigquery_patches()
    compiled = sqlglot.parse_one(compile_kpi_date_expression(keyword), read="postgres").unnest()
    original = sqlglot.parse_one(keyword, read="postgres")
    assert compiled.key == original.key
    assert compiled.sql(dialect=dialect) == original.sql(dialect=dialect)
