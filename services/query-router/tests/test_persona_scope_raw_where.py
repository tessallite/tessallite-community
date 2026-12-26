"""Persona default filters still apply when the caller's WHERE is kept verbatim.

A cross-year period window is an OR over year and month, so the source path
keeps the caller's WHERE as written. The persona's mandatory defaults were
merged into ``resolved_filters`` and must be AND-ed into the same statement.
"""
from __future__ import annotations

import sqlite3
import types

from src.ir.logical_query import BoundQuery, LogicalFilter
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite import source_sql as S

_CROSS_YEAR = (
    'SELECT SUM("amount") FROM t WHERE ("year" = 2025 AND "month" >= 9) '
    'OR ("year" = 2026 AND "month" <= 9)'
)
_PHYS = {
    "year": '"t"."year"',
    "month": '"t"."month"',
    "country": '"t"."country"',
    "region": '"t"."region"',
}
_TYPES = {"year": "INTEGER", "month": "INTEGER", "country": "TEXT", "region": "TEXT"}


def _where(filters):
    bound = types.SimpleNamespace(
        logical_query=types.SimpleNamespace(
            has_unresolvable_where=True, input_dialect="postgres", raw_query=_CROSS_YEAR,
        ),
        resolved_measures=[],
        resolved_filters=filters,
    )
    return S._build_where_clause(
        'SELECT SUM("t"."amount") FROM t',
        bound,
        dimensions_by_name={name: object() for name in _PHYS},
        _order_measures=[],
        field_expr_by_name=dict(_PHYS),
        filter_col_type_by_name=dict(_TYPES),
        _get_phys_expr=lambda name, pg_canonical=False: _PHYS.get(name),
        _get_col_type=_TYPES.get,
    )


def _total(sql):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE t (year INTEGER, month INTEGER, country TEXT, region TEXT, amount INTEGER)")
    db.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?)", [
        (2025, 10, "GB", "EMEA", 100),
        (2025, 10, None, "EMEA", 1000),
        (2026, 3, "US", "AMER", 10000),
        (2026, 3, "FR", "EMEA", 10),
        (2024, 3, "GB", "EMEA", 100000),
    ])
    return db.execute(sql).fetchone()[0]


def test_without_defaults_the_caller_where_is_unchanged():
    assert _total(_where([])) == 11110


def test_is_not_null_default_ands_into_the_or_window():
    sql = _where([LogicalFilter("country", "is_not_null", None, mandatory=True)])
    assert _total(sql) == 10110


def test_equality_and_null_defaults_both_apply():
    sql = _where([
        LogicalFilter("country", "is_not_null", None, mandatory=True),
        LogicalFilter("region", "eq", "EMEA", mandatory=True),
    ])
    assert _total(sql) == 110


def test_a_caller_filter_is_not_duplicated_from_resolved_filters():
    sql = _where([LogicalFilter("region", "eq", "AMER")])
    assert sql.count("AMER") == 0
    assert _total(sql) == 11110


def test_raw_where_uses_source_owners_field_resolution():
    """Logical field names still resolve to the owner's physical column."""
    logical = parse_sql_to_ir(
        "SELECT SUM(amount) FROM modely WHERE location = 'GB' OR location = 'FR'",
        model_id="modely",
    )
    bound = BoundQuery(logical, None, [], [], [])
    physical = {"location": '"t"."country"'}
    sql = S._build_where_clause(
        'SELECT SUM("t"."amount") FROM t', bound,
        dimensions_by_name={"location": object()}, _order_measures=[],
        field_expr_by_name=physical, filter_col_type_by_name={"location": "TEXT"},
        _get_phys_expr=lambda name, pg_canonical=False: physical.get(name),
    )
    assert _total(sql) == 100110
