"""Mathematical syntax and native PostgreSQL outcomes through the source owner."""
from __future__ import annotations

import json
import os
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
import sqlglot

from shared.semantic.mathematical_functions import (
    has_volatile_mathematics,
    mathematical_function_names,
    validate_mathematical_tree,
)
from shared.source_executor import SourceConnection

CASES = json.loads(Path(__file__).with_name("mathematical_cases.json").read_text())
NATIVE_DSN = os.environ.get("TESSALLITE_MATH_TEST_DSN", "")


def test_case_matrix_covers_the_required_functions():
    assert {case["fn"] for case in CASES} == mathematical_function_names()


@pytest.mark.parametrize("sql,expected", [
    ("SELECT @ -5.0", "ABS"),
    ("SELECT @ (@ -5 + 2)", "ABS"),
    ("SELECT $1", "$1"),
    ("SELECT '@ -5'", "'@ -5'"),
    ('SELECT "@field" FROM model', '"@field"'),
])
def test_postgresql_absolute_syntax_preserves_other_tokens(sql, expected):
    tree = sqlglot.parse_one(sql, read="postgres")
    assert expected in tree.sql(dialect="postgres")


@pytest.mark.parametrize("sql,volatile", [
    ("SELECT random()", True),
    ("SELECT random_normal(0, 1)", True),
    ("SELECT power(random(), 2)", True),
    ("SELECT 'random()'", False),
    ('SELECT "random" FROM model', False),
    ("SELECT pi(), abs(-5)", False),
])
def test_volatility_follows_function_calls(sql, volatile):
    assert has_volatile_mathematics(sqlglot.parse_one(sql, read="postgres")) is volatile


def test_structured_math_refuses_random_bounds():
    """Bug-14718. Structured requests can ask for an unseeded draw only."""
    with pytest.raises(ValueError, match=r"random requires 0 argument\(s\), got 2"):
        validate_mathematical_tree(sqlglot.parse_one("random(1, 10)", read="postgres"))


@pytest_asyncio.fixture
async def mathematical_source():
    if not NATIVE_DSN:
        pytest.skip("TESSALLITE_MATH_TEST_DSN must name an isolated PostgreSQL fixture")
    connection = await asyncpg.connect(NATIVE_DSN)
    try:
        yield SourceConnection(connection, "postgresql")
    finally:
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
async def test_native_mathematical_values(mathematical_source, case):
    statement = sqlglot.parse_one("SELECT " + case["sql"] + " AS result", read="postgres")
    rows = await mathematical_source.fetch(statement.sql(dialect="postgres"))
    value = rows[0]["result"]
    if "range" in case:
        assert case["range"][0] <= value < case["range"][1]
    else:
        assert float(value) == pytest.approx(case["expected"], rel=1e-12, abs=1e-12)


@pytest.mark.asyncio
@pytest.mark.parametrize("expression,expected", [
    ("2 + 3", 5), ("2 - 3", -1), ("2 * 3", 6), ("5 / 2", 2),
    ("5 % 4", 1), ("2 ^ 3 ^ 2", 64), ("|/ 25.0", 5),
    ("||/ -64.0", -4), ("@ -5.0", 5), ("@ (-5 + 2)", 3), ("@abs(-5)", 5),
    ("-(-4)", 4), ("+ 3.5", 3.5),
    ("@ -2 * -3", 6), ("@ -2 + -3", 5),
    ("|/ -4 ^ 2", 4), ("|/ 9 + 7", 4), ("||/ -8 + -19", -3),
])
async def test_native_operator_semantics(mathematical_source, expression, expected):
    statement = sqlglot.parse_one("SELECT " + expression + " AS result", read="postgres")
    rows = await mathematical_source.fetch(statement.sql(dialect="postgres"))
    assert float(rows[0]["result"]) == pytest.approx(expected)


@pytest.mark.asyncio
async def test_native_null_domain_and_parameters(mathematical_source):
    rows = await mathematical_source.fetch("SELECT SQRT(NULL::numeric) AS result")
    assert rows == [{"result": None}]
    statement = sqlglot.parse_one("SELECT @ (-$1::numeric) AS result", read="postgres")
    assert (await mathematical_source.fetch(statement.sql(dialect="postgres"), 5))[0]["result"] == 5
    with pytest.raises(asyncpg.DataError):
        await mathematical_source.fetch("SELECT SQRT(-1::numeric)")
    statement = sqlglot.parse_one("SELECT @ -4 ^ 0.5", read="postgres")
    with pytest.raises(asyncpg.DataError):
        await mathematical_source.fetch(statement.sql(dialect="postgres"))


@pytest.mark.asyncio
async def test_native_random_calls_are_fresh(mathematical_source):
    first = await mathematical_source.fetch("SELECT RANDOM() AS result")
    second = await mathematical_source.fetch("SELECT RANDOM() AS result")
    assert 0 <= first[0]["result"] < 1
    assert 0 <= second[0]["result"] < 1
    assert first != second
    bounded = sqlglot.parse_one("SELECT random(4, 4) AS result", read="postgres")
    assert await mathematical_source.fetch(bounded.sql(dialect="postgres")) == [{"result": 4}]
