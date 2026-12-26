"""E5 enhancement SQL-builder coverage -- calendar coverage probe.

F-016-23: calendar coverage validation builds MIN/MAX range probes for the fact
and calendar tables and compares them. The builder emits canonical PostgreSQL
transpiled to the source dialect; these tests assert the SQL shape and dialect
quoting without touching a live source.

The hierarchy-preview builders this file also covered (F-016-24 cross-table
sample, the Bug-5424 RLS splice, the Bug-3617 caption and ancestor-path samples)
no longer exist: Bug-9895 re-expressed the preview as a projection over the
persona model query, so it builds no physical-table SQL of its own and the
router owns both dialect and row security. Their BEHAVIOUR is guarded through
the route in ``test_bug9895_preview_over_persona_model_query.py`` and
``test_bug9871_preview_ancestor_bound.py``.
"""
from __future__ import annotations

import pytest

from src.api.calendar import (
    _build_gap_count_sql, _build_minmax_sql, _build_unmatched_integer_keys_sql, _calendar_join_key_sql,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# F-016-23 -- calendar coverage MIN/MAX SQL
# ---------------------------------------------------------------------------


def test_minmax_sql_postgres_shape():
    sql = _build_minmax_sql("postgresql", table_name="public.orders", date_col="order_date")
    assert "MIN(" in sql.upper()
    assert "MAX(" in sql.upper()
    assert "order_date" in sql
    assert "orders" in sql
    assert "AS lo" in sql or "lo" in sql


@pytest.mark.parametrize("name", ["[day]", "`day`", '"day"'])
def test_calendar_checks_read_the_column_whose_name_carries_quotes(name):
    """Bug-19451. Quoting characters in a registered name belong to the name."""
    quoted = '"' + name.replace('"', '""') + '"'
    statements = [
        _build_minmax_sql("postgresql", table_name="public.cal", date_col=name),
        _build_gap_count_sql(
            "postgresql", table_name="public.cal", date_col=name,
            range_lo="2026-01-01", range_hi="2026-01-31",
        ),
        _calendar_join_key_sql(
            connection_type="postgresql", table_name="public.cal", column_name=name,
            left_type="date", right_type="date",
        ),
        _build_unmatched_integer_keys_sql(
            "postgresql", fact_table="public.sales", fact_column=name,
            calendar_table="public.cal", calendar_column=name,
        ),
    ]
    for sql in statements:
        assert quoted in sql
        assert '"day"' not in sql.replace(quoted, "")


def test_minmax_sql_bigquery_backticks():
    sql = _build_minmax_sql("bigquery", table_name="ds.orders", date_col="order_date")
    assert "`" in sql
    assert '"orders"' not in sql
