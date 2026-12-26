"""Negation must apply to the outer predicate, including nested SQL predicates."""

import sqlite3

import pytest

from sqlglot import exp, parse_one

from shared.semantic.sql_nodes import render
from shared.semantic.time_variants_sql import _not_null


def test_window_guard_preserves_is_inside_partition_expression():
    previous_month = parse_one(
        "LAG(month) OVER (PARTITION BY CASE WHEN region IS NULL "
        "THEN 'n/a' ELSE region END ORDER BY month)",
        read="postgres",
    )
    guard = render(_not_null(previous_month))
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE months(region TEXT, month INTEGER)")
        db.executemany("INSERT INTO months VALUES (?, ?)", [(None, 1), (None, 2)])
        rows = db.execute(f"SELECT {guard} FROM months ORDER BY month").fetchall()
    assert rows == [(0,), (1,)]


def test_not_in_excludes_outer_members_without_changing_inner_case():
    predicate = parse_one(
        "CASE WHEN region IN ('x') THEN 'blocked' ELSE 'allowed' END "
        "IN ('other')", read="postgres",
    )
    sql = render(exp.Not(this=predicate))
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE regions(region TEXT)")
        db.executemany("INSERT INTO regions VALUES (?)", [("x",), ("y",)])
        rows = db.execute(f"SELECT {sql} FROM regions ORDER BY region").fetchall()
    assert rows == [(1,), (1,)]


def test_not_like_keeps_a_like_inside_its_expression():
    predicate = parse_one(
        "CASE WHEN region LIKE 'x%' THEN 'blocked' ELSE 'allowed' END "
        "LIKE 'other'", read="postgres",
    )
    sql = render(exp.Not(this=predicate))
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE regions(region TEXT)")
        db.executemany("INSERT INTO regions VALUES (?)", [("x1",), ("y1",)])
        rows = db.execute(f"SELECT {sql} FROM regions ORDER BY region").fetchall()
    assert rows == [(1,), (1,)]


@pytest.mark.parametrize("negative,positive,values", [
    ("x NOT LIKE 'a%'", "x LIKE 'a%'", ["abc", "bcd", None]),
    ("x NOT LIKE 'a%' ESCAPE '!'", "x LIKE 'a%' ESCAPE '!'", ["abc", "bcd", None]),
    ("x NOT IN (1, 2)", "x IN (1, 2)", [1, 3, None]),
    ("x IS NOT NULL", "x IS NULL", [1, None]),
    ("x NOT BETWEEN 1 AND 3", "x BETWEEN 1 AND 3", [1, 4, None]),
])
def test_double_negation_restores_original_predicate(negative, positive, values):
    """Bug-13355: nested negation preserves each predicate's truth value."""
    sql = render(parse_one(f"NOT ({negative})", read="postgres"))
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE values_to_check(x)")
        db.executemany("INSERT INTO values_to_check VALUES (?)", [(value,) for value in values])
        actual = db.execute(f"SELECT {sql} FROM values_to_check").fetchall()
        expected = db.execute(f"SELECT {positive} FROM values_to_check").fetchall()
    assert actual == expected
