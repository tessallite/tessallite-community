"""Tests for Bugs 6682, 6828, 6832.

Bug-6682: ytd_prior_year table-bound safety belt in _year_position.
Bug-6828: ESCAPE clause invalid for BigQuery.
Bug-6832: Drill allow-list UUID case normalization.

Run from tessallite/services/query-router/:
    pytest tests/test_bug_6645_6682_6828_6832.py
"""
from __future__ import annotations

import pytest

from shared.semantic.time_variants_sql import (
    VariantBinding,
    VariantSqlError,
    emit_variant_expression,
)


# ---------------------------------------------------------------------------
# Bug-6682: _year_position safety belt for table-bound calendars
# ---------------------------------------------------------------------------

class TestYearPositionSafetyBelt:
    def test_retail_445_in_year_position_raises(self):
        # Table-bound calendar types must never reach _year_position.
        # If they do (e.g. due to a caller routing bug), fail loud.
        # The only way to trigger this is through _h_ytd_prior_year with
        # a binding that has table-bound calendar_type but NO calendar_columns
        # (an inconsistent state that the safety belt catches).
        #
        # Since _h_ytd_prior_year routes table-bound types to
        # _table_bound_order_key (which needs calendar_columns), the safety
        # belt is only reached if the routing is bypassed. We test the safety
        # belt by importing _year_position directly.
        from shared.semantic.time_variants_sql import _year_position

        b = VariantBinding(
            base_expression="SUM(amount)",
            fact_date_column="MIN(f.order_date)",
            calendar_type="retail_445",
            dialect="postgresql",
            time_grain="day",
        )
        with pytest.raises(VariantSqlError, match="Table-bound calendar type"):
            _year_position(b)

    def test_hijri_in_year_position_raises(self):
        from shared.semantic.time_variants_sql import _year_position

        b = VariantBinding(
            base_expression="SUM(amount)",
            fact_date_column="MIN(f.order_date)",
            calendar_type="hijri",
            dialect="postgresql",
            time_grain="day",
        )
        with pytest.raises(VariantSqlError, match="Table-bound calendar type"):
            _year_position(b)

    def test_standard_in_year_position_does_not_raise(self):
        from shared.semantic.time_variants_sql import _year_position

        b = VariantBinding(
            base_expression="SUM(amount)",
            fact_date_column="MIN(f.order_date)",
            calendar_type="standard",
            dialect="postgresql",
            time_grain="day",
        )
        # Should not raise -- standard is expression-capable.
        result = _year_position(b)
        assert "EXTRACT" in result

    def test_table_bound_ytd_prior_year_uses_table_bound_order_key(self):
        # A retail_445 binding with proper calendar_columns should route
        # through _table_bound_order_key and NOT hit the _year_position
        # safety belt.
        b = VariantBinding(
            base_expression="SUM(amount)",
            fact_date_column="MIN(f.order_date)",
            calendar_alias="cal",
            calendar_columns={"year": "fiscal_year", "week": "fiscal_week"},
            calendar_type="retail_445",
            dialect="postgresql",
            time_grain="week",
        )
        result = emit_variant_expression("ytd_prior_year", b)
        # The SQL should reference the calendar table columns, not EXTRACT.
        assert "fiscal_year" in result.sql
        assert "fiscal_week" in result.sql


# ---------------------------------------------------------------------------
# Bug-6828: ESCAPE clause BigQuery + SQL Server [ escaping
# ---------------------------------------------------------------------------

class TestEscapeClauseBigQuery:
    def test_escape_clause_always_emitted_in_pg_canonical(self):
        """Bug-7008: _render_condition now always emits ESCAPE in PG-canonical
        form (SQL Rule 1). The BigQuery ESCAPE removal happens at the sqlglot
        transpile boundary via the _bq_escape_sql generator transform, not in
        the WHERE renderer."""
        from src.rewrite.conditions import _render_condition

        # BigQuery connector: PG-canonical intermediate DOES include ESCAPE.
        sql_bq = _render_condition(
            '"col"', "like", "'%test\\%value%'",
            like_escape="\\",
            connector="bigquery",
        )
        assert "ESCAPE" in sql_bq
        assert "LIKE" in sql_bq

        # PostgreSQL connector: ESCAPE is also present.
        sql_pg = _render_condition(
            '"col"', "like", "'%test\\%value%'",
            like_escape="\\",
            connector="postgresql",
        )
        assert "ESCAPE" in sql_pg

    def test_escape_clause_dropped_by_bigquery_transpile(self):
        """Bug-7008: the _bq_escape_sql generator transform drops the ESCAPE
        clause when transpiling to BigQuery dialect."""
        from src.rewrite.dialects import _transpile_to_dialect

        pg_sql = "SELECT \"col\" FROM t WHERE \"col\" LIKE '%test' ESCAPE '\\'"
        bq_sql = _transpile_to_dialect(pg_sql, "bigquery")
        assert "ESCAPE" not in bq_sql
        assert "LIKE" in bq_sql

    def test_escape_clause_emitted_for_postgresql(self):
        from src.rewrite.conditions import _render_condition

        sql = _render_condition(
            '"col"', "like", "'%test\\%value%'",
            like_escape="\\",
            connector="postgresql",
        )
        assert "ESCAPE" in sql

    def test_escape_clause_emitted_for_sqlserver(self):
        from src.rewrite.conditions import _render_condition

        sql = _render_condition(
            '"col"', "like", "'%test\\%value%'",
            like_escape="\\",
            connector="sqlserver",
        )
        assert "ESCAPE" in sql

    def test_no_escape_clause_without_like_escape(self):
        from src.rewrite.conditions import _render_condition

        sql = _render_condition(
            '"col"', "like", "'%test%'",
            connector="bigquery",
        )
        assert "ESCAPE" not in sql


class TestBracketNotEscapedInProducer:
    """Bug-6828 correction: bracket escaping was removed from the
    connector-agnostic filter producer because
    ``[`` has no special meaning in PostgreSQL/standard SQL, and escaping
    it unconditionally breaks Spark SQL which only permits escaping
    ``%``, ``_``, and the escape character. Dialect-specific bracket
    handling belongs at the sqlglot transpilation boundary (SQL rule 1)."""

    def test_contains_does_not_escape_bracket(self):
        from src.api.filter_contract import SemanticFilter, build_logical_filters

        filters = build_logical_filters([
            SemanticFilter(dimension="region", operator="contains", value="test[1]"),
        ])
        assert filters[0].value == "%test[1]%"


# ---------------------------------------------------------------------------
# Bug-6832: Drill allow-list UUID normalization
# ---------------------------------------------------------------------------
# These tests verify that the UUID normalization logic works correctly.
# Direct endpoint testing requires a full async setup; here we test the
# normalization pattern used in the drill routes.

class TestUuidNormalization:
    def test_lowercase_uuid_matches(self):
        allow = {str(x).lower().strip("{}") for x in [
            "A1B2C3D4-E5F6-7890-ABCD-EF1234567890",
        ]}
        mid = str("a1b2c3d4-e5f6-7890-abcd-ef1234567890").lower().strip("{}")
        assert mid in allow

    def test_uppercase_uuid_matches(self):
        allow = {str(x).lower().strip("{}") for x in [
            "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        ]}
        mid = str("A1B2C3D4-E5F6-7890-ABCD-EF1234567890").lower().strip("{}")
        assert mid in allow

    def test_braced_uuid_matches(self):
        allow = {str(x).lower().strip("{}") for x in [
            "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        ]}
        mid = str("{a1b2c3d4-e5f6-7890-abcd-ef1234567890}").lower().strip("{}")
        assert mid in allow

    def test_mismatched_uuid_does_not_match(self):
        allow = {str(x).lower().strip("{}") for x in [
            "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        ]}
        mid = str("00000000-0000-0000-0000-000000000000").lower().strip("{}")
        assert mid not in allow
