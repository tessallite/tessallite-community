"""Tests for stress-test root-cause fixes (Phases 1-7)."""
from __future__ import annotations

import pytest


# ── Phase 1: HAVING clause aggregate wrapping ────────────────────────────────

class TestHavingClause:
    def test_having_wraps_with_aggregate(self):
        from src.exec.query import _filter_to_sql
        pred = _filter_to_sql(
            {"name": "base_amount", "op": "gt", "value": 100000},
            agg_wrap="SUM",
        )
        assert pred == 'SUM("base_amount") > 100000'

    def test_having_wraps_count_agg(self):
        from src.exec.query import _filter_to_sql
        pred = _filter_to_sql(
            {"name": "transaction_count", "op": "gte", "value": 1000},
            agg_wrap="COUNT",
        )
        assert pred == 'COUNT("transaction_count") >= 1000'

    def test_where_no_wrap(self):
        from src.exec.query import _filter_to_sql
        pred = _filter_to_sql(
            {"name": "country_code", "op": "eq", "value": "GB"},
        )
        assert pred == "\"country_code\" = 'GB'"

    def test_build_sql_having_uses_measure_agg(self):
        from src.exec.query import build_sql
        from src.tools.spec import QueryToolCall
        call = QueryToolCall(
            model_id="test",
            measures=["base_amount"],
            dimensions=["country_code"],
            where=[],
            having=[{"name": "base_amount", "op": "gt", "value": 100000000}],
            sort=[],
            limit=100,
        )
        sql = build_sql("model_slug", call, measure_aggs={"base_amount": "SUM"})
        assert 'HAVING SUM("base_amount") > 100000000' in sql
        assert 'GROUP BY "country_code"' in sql


# ── Phase 1: Error humanization ──────────────────────────────────────────────

class TestErrorHumanization:
    def test_having_error_humanized(self):
        from src.pipeline import _humanize_query_error
        msg = _humanize_query_error(
            "HAVING clause expression references base_amount "
            "which is neither grouped nor aggregated"
        )
        assert "threshold filter" in msg.lower() or "rephras" in msg.lower()
        assert "HAVING" not in msg

    def test_column_not_found_humanized(self):
        from src.pipeline import _humanize_query_error
        msg = _humanize_query_error(
            "column gross_margin does not exist in model"
        )
        assert "field" in msg.lower() or "model" in msg.lower()

    def test_missing_source_relation_not_humanized_as_field_error(self):
        # Bug-5356: a missing source TABLE is a data-availability fault, not a
        # model-field error. It must NOT tell the user to rephrase, and must not
        # be mislabelled as "one of the fields ... does not exist".
        from src.pipeline import (
            _humanize_query_error,
            _SOURCE_TABLE_MISSING_MESSAGE,
        )
        msg = _humanize_query_error(
            'relation "cmb_digital_banking.fct_digital_onboarding_nps" '
            "does not exist"
        )
        assert msg == _SOURCE_TABLE_MISSING_MESSAGE
        # Names the real cause (data availability), not a phrasing problem.
        assert "data-availability" in msg.lower() or "unavailable" in msg.lower()
        assert "will not help" in msg.lower()
        assert "field" not in msg.lower()

    def test_undefined_table_error_class_humanized_as_source_missing(self):
        # The asyncpg class name can surface in the propagated detail too.
        from src.pipeline import (
            _humanize_query_error,
            _SOURCE_TABLE_MISSING_MESSAGE,
        )
        msg = _humanize_query_error(
            "asyncpg.exceptions.UndefinedTableError: relation \"x\" "
            "does not exist"
        )
        assert msg == _SOURCE_TABLE_MISSING_MESSAGE

    def test_missing_column_still_humanized_as_field_error(self):
        # Regression guard: the column case must keep the field-error message,
        # not get swept into the source-missing branch.
        from src.pipeline import _humanize_query_error
        msg = _humanize_query_error(
            'column "acquisition_source" does not exist'
        )
        assert "field" in msg.lower() or "model" in msg.lower()
        assert "source connection" not in msg.lower()

    def test_unknown_error_fallback(self):
        from src.pipeline import _humanize_query_error
        msg = _humanize_query_error("something unexpected happened")
        assert "rephras" in msg.lower()

    # Bug-3587: router-side security denials must narrate as an access
    # restriction, NOT the generic "rephrase your metric" fallback.
    def test_persona_gate_rejection_humanized_as_security(self):
        from src.pipeline import _humanize_query_error, _QUERY_ERROR_FALLBACK
        msg = _humanize_query_error(
            "Query rejected by router (HTTP 403): Measure 'revenue' is not "
            "included in persona 'Regional Analyst'."
        )
        assert "security restriction" in msg.lower()
        assert "persona" in msg.lower() or "access" in msg.lower()
        assert msg != _QUERY_ERROR_FALLBACK

    def test_column_restricted_humanized_as_security(self):
        from src.pipeline import _humanize_query_error, _QUERY_ERROR_FALLBACK
        msg = _humanize_query_error(
            "Query rejected by router (HTTP 403): COLUMN_RESTRICTED — salary "
            "is not visible under your column-level security tags."
        )
        assert "security restriction" in msg.lower()
        assert msg != _QUERY_ERROR_FALLBACK

    def test_row_security_humanized_as_security(self):
        from src.pipeline import _humanize_query_error, _QUERY_ERROR_FALLBACK
        msg = _humanize_query_error(
            "Query rejected by router (HTTP 403): row security filter not "
            "permitted to be removed for this principal."
        )
        assert "security restriction" in msg.lower()
        assert msg != _QUERY_ERROR_FALLBACK

    def test_non_security_error_still_not_flagged_as_security(self):
        # A plain field/syntax error must NOT be mislabelled as a security denial.
        from src.pipeline import _humanize_query_error
        msg = _humanize_query_error("column gross_margin does not exist in model")
        assert "security restriction" not in msg.lower()

    # Bug-3587 / F-P7-01: a field whose NAME contains "restricted" must narrate
    # as a field-not-found error, NOT a security denial (no bare-substring match).
    def test_field_named_restricted_not_flagged_as_security(self):
        from src.pipeline import _humanize_query_error
        msg = _humanize_query_error(
            "column restricted_sales does not exist in model"
        )
        assert "security restriction" not in msg.lower()
        assert "field" in msg.lower() or "model" in msg.lower()

    def test_field_compatibility_message_is_preserved(self):
        from src.pipeline import _humanize_query_error

        msg = _humanize_query_error(
            "Query rejected by router (HTTP 422): There is no aggregation path "
            "between Average Student Age and Teacher Name. Average Student Age "
            "can be used with: Student Grade, School."
        )

        assert "aggregation path between Average Student Age and Teacher Name" in msg
        assert "Student Grade, School" in msg
        # Bug-10497: the transport wrapper is not relayed to the user.
        assert "HTTP 422" not in msg and "Query rejected by router" not in msg

    @pytest.mark.parametrize("detail", [
        "Query rejected by router (HTTP 404): Persona 7f3c not found.",
        "Query rejected by router (HTTP 422): model_persona must be "
        "'<model_id>:<persona_id>'",
        "column persona_segment does not exist in model",
    ])
    def test_persona_word_alone_is_not_a_security_denial(self, detail):
        # Bug-10497: a configuration or field error that merely mentions a
        # persona must not tell the user they lack access.
        from src.pipeline import _humanize_query_error
        msg = _humanize_query_error(detail)
        assert "security restriction" not in msg.lower()
        assert "Persona 7f3c" not in msg and "model_persona" not in msg

    def test_effective_persona_denial_is_security(self):
        from src.pipeline import _humanize_query_error
        msg = _humanize_query_error(
            "Query rejected by router (HTTP 400): Measure not included in "
            "effective persona"
        )
        assert "security restriction" in msg.lower()


# ── Chart selector deleted (presentation is C8–C10) ─────────────────────────

class TestChartSelectorRemoved:
    def test_selector_module_is_gone(self):
        with pytest.raises((ModuleNotFoundError, ImportError)):
            from src.charts.selector import select_chart_type  # noqa: F401


# ── Chart wording is not read by Python ──────────────────────────────────

class TestUserChartTypeExtractionRemoved:
    def test_question_chart_words_are_not_parsed(self):
        import src.pipeline as pipeline
        assert not hasattr(pipeline, "_extract_user_chart_type")


def test_compound_value_rounding_is_retired():
    """Replaces computed-value rounding tests: agent arithmetic output no longer exists."""
    import src.pipeline as pipeline
    assert not hasattr(pipeline, "_round_for_display")


# ── Phase 7: Multi-KPI rendering ─────────────────────────────────────────────

class TestMultiKpiRendering:
    def test_single_value_kpi(self):
        from src.charts.renderer import render_chart
        html = render_chart(
            "kpi", ["total"], [[5000]], include_table=False, measure_formats={"total": "integer"},
        )
        assert "5,000" in html

    def test_multi_value_kpi(self):
        from src.charts.renderer import render_chart
        html = render_chart(
            "kpi",
            ["transaction_count", "transaction_amount", "net_amount"],
            [[100, 5000, 4500]],
            include_table=False,
            measure_formats={"transaction_count": "integer", "transaction_amount": "integer", "net_amount": "integer"},
        )
        assert "100" in html
        assert "5,000" in html
        assert "4,500" in html
        assert "Transaction Count" in html
        assert "Transaction Amount" in html
        assert "Net Amount" in html


# ── Phase 9.2: Compound narration includes result_rows ─────────────────────

class TestRetiredCompoundNarration:
    def test_only_returned_rows_reach_narration(self):
        """Replaces compound sample tests: no compound narrator remains to fabricate rows."""
        import src.narrate.narrate as narration
        assert not hasattr(narration, "_build_compound_narrate_prompt")
