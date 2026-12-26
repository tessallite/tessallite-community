"""Tests for narration formatting (Bug-216, Bug-220, Bug-221).

Bug-216: Numbers in narration should be formatted per measure format tokens.
Bug-220: Narration prompt should prohibit LLM-computed percentages.
Bug-221: Narration prompt should include actual date range from data.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from tests.prompt_data import prompt_data

from src.narrate.formatting import (
    extract_date_ranges,
    format_number,
    format_rows,
)

pytestmark = pytest.mark.unit


class TestFormatNumber:
    def test_currency(self):
        assert format_number(1234567.89, "currency", currency_symbol="$") == "$1,234,567.89"

    def test_currency_no_symbol(self):
        assert format_number(1234567.89, "currency") == "1,234,567.89"

    def test_currency_with_decimal(self):
        assert format_number(Decimal("9384627642323.3383"), "currency", currency_symbol="$") == "$9,384,627,642,323.34"

    def test_percent_2dp_fraction(self):
        # Bug-1200: percent_2dp stores a decimal ratio; scale by 100.
        assert format_number(0.125, "percent_2dp") == "12.50%"

    def test_percent_2dp_above_one(self):
        # 1.234 ratio == 123.40% (matches frontend measureFormat.test.ts).
        assert format_number(1.234, "percent_2dp") == "123.40%"

    def test_percent(self):
        # Bug-1200: percent stores a decimal ratio; scale by 100, 0 dp.
        assert format_number(0.5, "percent") == "50%"

    def test_percent_cross_layer_agreement(self):
        # Bug-1200: narration must render the same string the UI/KPI layer
        # produces for the same stored value. The canonical convention
        # (kpi_formatter.py:128-130, measureFormat.ts:76-79) treats a percent
        # value as a decimal ratio scaled by 100. For 0.452 the UI shows
        # "45.20%" (percent_2dp); narration must not show "0.45%".
        assert format_number(0.452, "percent_2dp") == "45.20%"
        assert format_number(0.452, "percent_2dp") != "0.45%"
        # `percent` token renders at 0 dp, matching the frontend "45%".
        assert format_number(0.452, "percent") == "45%"

    def test_integer(self):
        assert format_number(1234567, "integer") == "1,234,567"

    def test_decimal_0(self):
        assert format_number(1234.567, "decimal_0") == "1,235"

    def test_decimal_2dp(self):
        assert format_number(1234.5, "decimal_2dp") == "1,234.50"

    def test_decimal_3(self):
        assert format_number(1.23456, "decimal_3") == "1.235"

    def test_none_format_large_number(self):
        result = format_number(1234567.89, None)
        assert result == "1234567.89"

    def test_none_format_small_whole(self):
        assert format_number(42, None) == "42"

    def test_none_value(self):
        assert format_number(None, "currency") == ""

    def test_non_numeric(self):
        assert format_number("abc", "currency") == "abc"

    def test_decimal_type(self):
        result = format_number(Decimal("1234.56"), "currency", currency_symbol="$")
        assert result == "$1,234.56"

    def test_exact_governed_numbers_do_not_pass_through_float(self):
        assert format_number(9007199254740993, "integer") == "9,007,199,254,740,993"
        assert format_number("999999999999999.99", "currency", currency_symbol="$") == "$999,999,999,999,999.99"
        assert format_number(Decimal("999999999999999.99"), "currency", currency_symbol="$") == "$999,999,999,999,999.99"
        assert format_number("9007199254740993.01", "decimal_2") == "9,007,199,254,740,993.01"
        assert format_number("90071992547409.9301", "percent_2dp") == "9,007,199,254,740,993.01%"


    @pytest.mark.parametrize("pattern,value,expected", [
        ("#,##0.00 €", "1234.565", "1,234.57 €"),
        ('"kr "#,##0.00', "-9007199254740993.01", "kr -9,007,199,254,740,993.01"),
        ("#,##0.000%", "0.25", "25.000%"),
        ('0,,.0"M";(0,,.0"M");"zero"', "-1234500", "(1.2M)"),
        ("0.00E+00", "0.0042", "0.0042"),
    ])
    def test_saved_literal_measure_format(self, pattern, value, expected):
        assert format_number(value, pattern, currency_code="USD") == expected


class TestFormatRows:
    def test_exact_governed_values_reach_narration_rows(self):
        rows = [{"count": 9007199254740993, "amount": "999999999999999.99"}]
        assert format_rows(rows, ["count", "amount"], {"count": "integer", "amount": "currency"}) == [
            {"count": "9,007,199,254,740,993", "amount": "$999,999,999,999,999.99"},
        ]

    def test_formats_measure_columns(self):
        rows = [{"month": "Jan", "revenue": Decimal("1234567.89")}]
        columns = ["month", "revenue"]
        formats = {"revenue": "currency"}
        result = format_rows(rows, columns, formats)
        assert result == [{"month": "Jan", "revenue": "$1,234,567.89"}]

    def test_leaves_non_measures_as_strings(self):
        rows = [{"country": "Germany", "count": 42}]
        columns = ["country", "count"]
        formats = {"count": "integer"}
        result = format_rows(rows, columns, formats)
        assert result[0]["country"] == "Germany"
        assert result[0]["count"] == "42"

    def test_multiple_measures(self):
        rows = [{"sales": Decimal("9999.99"), "margin": Decimal("0.15")}]
        columns = ["sales", "margin"]
        formats = {"sales": "currency", "margin": "percent_2dp"}
        result = format_rows(rows, columns, formats)
        assert result[0]["sales"] == "$9,999.99"
        # Bug-1200: 0.15 decimal ratio renders as 15.00% (matches UI/KPI).
        assert result[0]["margin"] == "15.00%"


class TestExtractDateRanges:
    def test_date_column_by_name(self):
        rows = [
            {"business_date": "2025-01-01", "revenue": 100},
            {"business_date": "2025-08-01", "revenue": 200},
        ]
        result = extract_date_ranges(rows, ["business_date", "revenue"])
        assert "business_date" in result
        assert result["business_date"] == ("2025-01-01", "2025-08-01")

    def test_month_no_column(self):
        rows = [
            {"month_no": 1, "revenue": 100},
            {"month_no": 8, "revenue": 200},
        ]
        result = extract_date_ranges(rows, ["month_no", "revenue"], temporal_columns={"month_no"})
        assert "month_no" in result
        rows = [{"month_no": m} for m in (9, 10, "12", 1)]
        assert extract_date_ranges(rows, ["month_no"], temporal_columns={"month_no"}) == {"month_no": ("1", "12")}
        rows = [{"month_no": m} for m in ("April", "January", "September")]
        assert extract_date_ranges(rows, ["month_no"], temporal_columns={"month_no"}) == {"month_no": ("January", "September")}
        # A label of year and month number is ordered in time, not as text.
        for labels in (("2024-1", "2025-9", "2025-12"), ("01/2024", "9/2025", "12/2025")):
            rows = [{"label": label} for label in labels]
            assert extract_date_ranges(rows, ["label"], temporal_columns={"label"}) == {"label": (labels[0], labels[2])}
        rows = [{"month_no": m} for m in ("April", "January", "September")]
        # Bug-10646: undeclared, an integer column is never a date by its name.
        assert extract_date_ranges(rows, ["month_no", "revenue"]) == {}

    def test_names_never_make_a_column_a_date(self):
        rows = [
            {"customer_lifetime_value": 10, "downtime_hours": 1, "days_overdue": 3},
            {"customer_lifetime_value": 90, "downtime_hours": 7, "days_overdue": 30},
        ]
        cols = ["customer_lifetime_value", "downtime_hours", "days_overdue"]
        assert extract_date_ranges(rows, cols) == {}

    def test_measures_are_never_date_ranges(self):
        rows = [{"order_date": "2025-01-01"}, {"order_date": "2025-08-01"}]
        assert extract_date_ranges(
            rows, ["order_date"], temporal_columns={"order_date"},
            measure_columns={"order_date"},
        ) == {}

    def test_no_date_columns(self):
        rows = [{"country": "DE", "count": 42}]
        result = extract_date_ranges(rows, ["country", "count"])
        assert result == {}

    def test_single_value_no_range(self):
        rows = [{"business_date": "2025-01-01", "revenue": 100}]
        result = extract_date_ranges(rows, ["business_date", "revenue"])
        assert result == {}

    def test_datetime_values(self):
        rows = [
            {"created_at": datetime(2025, 1, 1), "v": 1},
            {"created_at": datetime(2025, 6, 15), "v": 2},
        ]
        result = extract_date_ranges(rows, ["created_at", "v"])
        assert "created_at" in result

    def test_date_values_detected_by_value(self):
        rows = [
            {"when": "2025-01-15", "v": 1},
            {"when": "2025-08-20", "v": 2},
        ]
        result = extract_date_ranges(rows, ["when", "v"])
        assert "when" in result

    def test_month_names_sorted_chronologically(self):
        rows = [
            {"month": "Feb 2025", "v": 1},
            {"month": "Jan 2026", "v": 2},
            {"month": "Nov 2024", "v": 3},
        ]
        result = extract_date_ranges(rows, ["month", "v"], temporal_columns={"month"})
        assert result["month"] == ("Nov 2024", "Jan 2026")

    def test_quarter_labels_sorted(self):
        rows = [
            {"quarter": "2025-Q3", "v": 1},
            {"quarter": "2024-Q4", "v": 2},
            {"quarter": "2025-Q1", "v": 3},
        ]
        result = extract_date_ranges(rows, ["quarter", "v"], temporal_columns={"quarter"})
        assert result["quarter"] == ("2024-Q4", "2025-Q3")

    def test_integer_year_values(self):
        rows = [
            {"year": 2023, "v": 1},
            {"year": 2025, "v": 2},
            {"year": 2024, "v": 3},
        ]
        result = extract_date_ranges(rows, ["year", "v"], temporal_columns={"year"})
        assert result["year"] == ("2023", "2025")


class TestNarrationPromptGuards:
    """Verify the narration prompt includes guard instructions for Bug-220/221."""

    @pytest.mark.parametrize("source_count", [None, 6468])
    def test_scalar_payload_distinguishes_output_rows_from_contributing_records(self, source_count):
        """Bug-10905: one aggregate row carries no source-population evidence.
        A governed COUNT remains an ordinary returned fact, unchanged."""
        from src.exec.query import QueryExecution
        from src.judge.judge import _build_judge_user_prompt, judge_facts_from_shape_trace
        from src.narrate.narrate import _build_narrate_prompt
        from src.planning.contracts import FieldRole
        from src.planning.enums import ValueRole
        from src.planning.fixtures import build_result_fixtures

        row = {"amount": Decimal("11781571.91")}
        if source_count is not None:
            row["contributing_records"] = source_count
        roles = [FieldRole(name=name, role=ValueRole.SINGLE_METRIC,
                           confidence="metadata", source="measure") for name in row]
        execution = QueryExecution(sql="SELECT ... FROM model", columns=list(row),
                                   rows=[row], rows_returned=1, route_type="source",
                                   routed_sql=None, aggregate_id=None, pocket_id=None, execution_ms=10)
        fixtures = build_result_fixtures(rows=execution.rows, roles=roles).as_payload()
        _, narrator = _build_narrate_prompt("sys", "Show the total.", execution, fixtures=fixtures)
        facts = judge_facts_from_shape_trace({"fixtures": fixtures})
        judge = _build_judge_user_prompt(None, "Show the total.", None, "context", {},
                                         [row], 1, "The total is 11781571.91.", shape_facts=facts)

        assert fixtures["output_row_count"] == 1
        assert "source_record_count" not in fixtures
        assert "count of contributing source records" in narrator
        assert "count of contributing source records" in judge
        assert '"output_row_count": 1' in narrator and '"output_row_count": 1' in judge
        body = prompt_data(narrator)[-1]
        assert body["sample_rows"] == [{**row, "amount": str(row["amount"])}]
        assert ("6468" in narrator) is (source_count is not None)

    @pytest.mark.parametrize("returned_difference", [None, Decimal("200")])
    def test_prompt_forbids_derived_calculations(self, returned_difference):
        """Bug-11033/11034. Test escape: guidance is not returned evidence.
        Guard: real narration assembly transports only executed cells alongside
        the selected template, without adding calculated facts. Tier: T1 wiring;
        model obedience still requires independent live qualification.
        """
        from src.narrate.narrate import _build_narrate_prompt
        from src.exec.query import QueryExecution
        from src.planning.matcher import effective_question_patterns

        row = {"first": Decimal("500"), "baseline": Decimal("300"), "relative": Decimal("66.67")}
        if returned_difference is not None:
            row["difference"] = returned_difference
        execution = QueryExecution(
            sql="SELECT ... FROM model",
            columns=list(row),
            rows=[row],
            rows_returned=1,
            route_type="source",
            routed_sql=None,
            aggregate_id=None,
            pocket_id=None,
            execution_ms=10,
        )
        template = next(p for p in effective_question_patterns(None) if p["id"] == "member_comparison")
        _, user_prompt = _build_narrate_prompt("sys", "Compare the selected members.", execution,
                                              question_template=template)
        assert "never compute" in user_prompt.lower()
        assert "percentages" in user_prompt
        assert template["narration_instructions"] in user_prompt
        data = user_prompt.split("## Data\n\n", 1)[1]
        body = prompt_data(data)[-1]
        assert body == {"columns": list(row), "rows_returned": 1,
                        "sample_rows": [{key: str(value) for key, value in row.items()}]}
        assert execution.rows == [row]

    def test_prompt_forbids_date_generalisation(self):
        from src.narrate.narrate import _build_narrate_prompt
        from src.exec.query import QueryExecution

        execution = QueryExecution(
            sql="SELECT 1",
            columns=["business_date", "revenue"],
            rows=[
                {"business_date": "2025-01-01", "revenue": 100},
                {"business_date": "2025-08-01", "revenue": 200},
            ],
            rows_returned=2,
            route_type="source",
            routed_sql=None,
            aggregate_id=None,
            pocket_id=None,
            execution_ms=10,
        )
        _, user_prompt = _build_narrate_prompt("sys", "q", execution)
        assert "throughout the year" in user_prompt
        assert "Date range in the data" in user_prompt
        assert "2025-01-01" in user_prompt
        assert "2025-08-01" in user_prompt

    def test_Bug_9971_prompt_trusts_explicit_top_one_boundary(self):
        from src.narrate.narrate import _build_narrate_prompt
        from src.exec.query import QueryExecution

        execution = QueryExecution(
            sql="SELECT ...",
            columns=["account_type", "transaction_amount"],
            rows=[{
                "account_type": "WALLET",
                "transaction_amount": 32829598.09,
            }],
            rows_returned=1,
            route_type="source",
            routed_sql=None,
            aggregate_id=None,
            pocket_id=None,
            execution_ms=10,
        )
        shape_trace = {
            "shape": "ranking",
            "narration_facts": {
                "ranking": {
                    "sort_metric": "transaction_amount",
                    "direction": "desc",
                    "limit": 1,
                    "limit_explicit": True,
                    "top_boundary": {
                        "account_type": "WALLET",
                        "transaction_amount": 32829598.09,
                    },
                },
            },
        }

        _, user_prompt = _build_narrate_prompt(
            "sys", "Which account type has processed the most money in 2026?",
            execution, shape_trace=shape_trace,
        )

        lower = user_prompt.lower()
        assert "definitive requested result" in lower
        assert "do not say the requested winner cannot be confirmed" in lower
        assert "rerunning without the row cap" in lower

    def test_narration_uses_governed_display_values(self):
        from src.exec.query import QueryExecution
        from src.narrate.narrate import _build_narrate_prompt

        row = {
            "defect_rate": 0.0042,
            "avg_basket_qty": 2.5,
            "revenue": Decimal("1234.565"),
            "net": Decimal("-1234.5"),
        }
        execution = QueryExecution(
            sql="SELECT 1",
            columns=list(row),
            rows=[row],
            rows_returned=1,
            route_type="source",
            routed_sql=None,
            aggregate_id=None,
            pocket_id=None,
            execution_ms=10,
        )
        _, user_prompt = _build_narrate_prompt(
            "sys", "q", execution,
            measure_formats={
                "defect_rate": None, "avg_basket_qty": None,
                "revenue": "decimal_2dp", "net": "currency",
            },
            currency_code="JPY",
        )
        result = prompt_data(user_prompt)[-1]
        assert result["sample_rows"] == [{
            "defect_rate": "0.0042", "avg_basket_qty": "2.5",
            "revenue": "1,234.57", "net": "-¥1,235",
        }]


def test_single_query_prompt_forbids_derived_calculations():
    """Replaces compound narration guard: only returned row values may be stated."""
    from src.narrate.narrate import _GUARD_NO_DERIVE
    assert "only when they appear verbatim in the returned rows" in _GUARD_NO_DERIVE


def test_compound_narration_path_is_absent():
    """Replaces intermediate-step tests: the compound narrator was removed."""
    import src.narrate.narrate as narration
    assert not hasattr(narration, "narrate_compound_answer")



_TREND_COLS = ("month", "revenue")
_TREND_POINTS = [(1, 120), (2, 90), (3, 150), (4, 130), (5, 170), (6, 110)]
_TREND_ROWS = tuple(
    {"month": f"2026-{m:02d}", "revenue": f"${v:,}"}
    for m, v in _TREND_POINTS
)


class TestTrendProseExample:
    """A plain-format trend with complete rows gets an example that follows
    the TREND DATA SUMMARY RULES (range + low/high), not a list of every row."""

    @pytest.mark.parametrize("output_format,style_marker,row_marker", [
        ("plain", "without markdown", "2026-01 at $120"),
        ("json", "without markdown", "2026-01 at $120"),
        ("markup", "**text**", "**2026-01:** $120"),
        ("html", "<strong>", "<p><strong>2026-01:</strong> $120</p>"),
        ("rich_html", "<table>", "<li><strong>2026-02:</strong> $90</li>"),
    ])
    @pytest.mark.parametrize("sampled", [False, True])
    @pytest.mark.parametrize("threshold,count,summary", [(2, 2, False), (2, 3, True), (8, 6, False)])
    def test_summary_tracks_configured_boundary(
        self, monkeypatch, output_format, style_marker, row_marker, sampled, threshold, count, summary,
    ):
        from shared.config import bootstrap
        from src.narrate.narrate import _build_format_block

        monkeypatch.setitem(bootstrap._SNAPSHOT, "agent.trend_threshold_rows", threshold)
        monkeypatch.setitem(bootstrap._SNAPSHOT, "agent.example_rows", 3)
        monkeypatch.setitem(bootstrap._SNAPSHOT, "agent.rich_example_rows", 3)
        block = _build_format_block(
            list(_TREND_COLS), list(_TREND_ROWS[:count]), output_format, has_dates=True,
            sample_capped=sampled, sample_showing=count, sample_total=8 if sampled else count,
        )
        assert style_marker in block
        assert (row_marker in block) is not summary
        assert ("Example:" in block) is not summary
        assert ("absolute lowest and highest" in block) == (summary and not sampled)
        assert ("AMONG THE ROWS SHOWN" in block) == (summary and sampled)
        if summary:
            assert "more than 5 rows" not in block
            assert "2026-03" not in block

    def test_example_states_range_and_extremes(self):
        from src.narrate.narrate import _build_format_block
        from src.planning.contracts import FieldRole
        from src.planning.enums import AxisRole, ValueRole
        from src.planning.fixtures import build_result_fixtures

        fixtures = build_result_fixtures(
            rows=[{"month": f"2026-{m:02d}", "revenue": v} for m, v in _TREND_POINTS],
            roles=[FieldRole("month", AxisRole.TEMPORAL, "metadata", "dimension"),
                   FieldRole("revenue", ValueRole.SINGLE_METRIC, "metadata", "measure")],
        ).as_payload()

        block = _build_format_block(
            list(_TREND_COLS), list(_TREND_ROWS), "plain", has_dates=True,
            fixtures=fixtures,
        )
        assert (
            "From 2026-01 to 2026-06, revenue ranged from a low of $90 in "
            "2026-02 to a high of $170 in 2026-05." in block
        )
        assert "2026-03 at" not in block  # no row-by-row listing

    def test_no_example_when_rows_are_sampled(self):
        from src.narrate.narrate import _build_format_block

        block = _build_format_block(
            list(_TREND_COLS), list(_TREND_ROWS), "plain", has_dates=True,
            sample_capped=True, sample_showing=6, sample_total=40,
        )
        assert "Example:" not in block

    def test_no_example_without_a_period_column(self):
        from src.narrate.narrate import _trend_prose_example

        rows = [{"region": f"R{i}", "revenue": i} for i in range(6)]
        assert _trend_prose_example(rows, ["region", "revenue"]) == ""


def _column_meanings(prompt):
    return next((value for value in prompt_data(prompt)
                 if isinstance(value, str) and value.startswith("Computed columns (")), "")


class TestComputedColumnDefinitions:
    """Bug-11396: a running total must reach the narrator as a running total."""

    def _call(self, projections):
        import json
        from src.tools.spec import parse_tool_call

        body = {"query": {
            "model_id": "00000000-0000-0000-0000-000000000001",
            "measures": ["amount"], "dimensions": ["region"],
            "projections": projections, "where": [], "having": [],
            "sort": [{"name": "amount", "direction": "desc"}], "limit": 10,
        }}
        return parse_tool_call(json.dumps(body))

    def _prompt(self, call):
        from src.exec.query import QueryExecution
        from src.narrate.narrate import _build_narrate_prompt
        from src.narrate.narrate import computed_columns_of

        execution = QueryExecution(
            sql="SELECT 1", columns=["region", "amount", "combined"],
            rows=[{"region": "EMEA", "amount": 500, "combined": 500}],
            rows_returned=1, route_type="source", routed_sql=None,
            aggregate_id=None, pocket_id=None, execution_ms=1,
        )
        prompt = _build_narrate_prompt(
            "sys", "q", execution, computed_columns=computed_columns_of(call))[1]
        instructions, data = prompt.split("## Data\n\n", 1)
        return instructions + "\n" + _column_meanings(data)

    def test_running_sum_definition_and_rule_reach_the_prompt(self):
        running = {"fn": "running_sum", "args": [{"fn": "sum", "args": [{"field": "amount"}]}],
                   "over": {"order_by": [{"expr": {"fn": "sum", "args": [{"field": "amount"}]},
                                          "direction": "desc"}]}}
        prompt = self._prompt(self._call([{"expr": running, "alias": "combined"}]))
        assert "Computed columns" in prompt
        block = prompt.split("Computed columns (definitions from the query):\n", 1)[1]
        first = block.splitlines()[0]
        assert first.startswith("  combined: cumulative:") and '"running_sum"' in first
        assert "Never attribute a direct running total to the row's own entity" in prompt

    def test_prompt_distinguishes_direct_rounding_from_derived_running_values(self):
        running = {"fn": "running_sum", "args": [{"fn": "sum", "args": [{"field": "amount"}]}],
                   "over": {"order_by": [{"expr": {"field": "month"}, "direction": "asc"}]}}
        rounded = {"fn": "round", "args": [running, {"literal": 2}]}
        scaled = {"left": running, "arith": "mul", "right": {"literal": 2}}
        rounded_divided = {"fn": "round", "args": [
            {"left": running, "arith": "div", "right": {"literal": 100}},
            {"literal": 2}]}
        rounded_multiplied = {"fn": "round", "args": [
            {"left": running, "arith": "mul", "right": {"literal": 2}},
            {"literal": 2}]}
        share = {"left": running, "arith": "div", "right": {
            "fn": "sum", "args": [{"fn": "sum", "args": [{"field": "amount"}]}], "over": {}}}
        call = self._call([
            {"expr": running, "alias": "direct"},
            {"expr": rounded, "alias": "rounded"},
            {"expr": scaled, "alias": "scaled"},
            {"expr": rounded_divided, "alias": "rounded_divided"},
            {"expr": rounded_multiplied, "alias": "rounded_multiplied"},
            {"expr": share, "alias": "share"},
        ])
        prompt = self._prompt(call)
        block = prompt.split("Computed columns (definitions from the query):" + chr(10), 1)[1]
        meanings = {line.split(":", 1)[0].strip(): line for line in block.splitlines()}
        assert meanings["direct"].strip().startswith("direct: cumulative:")
        assert meanings["rounded"].strip().startswith("rounded: rounded running total through each row")
        assert "reduced precision" in meanings["rounded"]
        assert meanings["scaled"].strip().startswith("scaled: derived from a running total")
        assert "not itself a running total" in meanings["scaled"]
        expected_derived = ("derived from a running total in the window order (month asc); "
                            "it is not itself a running total, so describe the returned "
                            "expression by its definition")
        assert meanings["rounded_divided"].strip().startswith("rounded_divided: " + expected_derived)
        assert meanings["rounded_multiplied"].strip().startswith("rounded_multiplied: " + expected_derived)
        assert meanings["share"].strip().startswith("share: derived from a running total")
        assert "not itself a running total" in meanings["share"]

    def test_nested_rounding_keeps_reduced_running_total_meaning(self):
        """Bug-12567: successive rounding remains rounding, not scaling."""
        running = {"fn": "running_sum", "args": [{"field": "amount"}],
                   "over": {"order_by": [{"expr": {"field": "month"}}]}}
        rounded = {"fn": "round", "args": [
            {"fn": "round", "args": [running, {"literal": 2}]}, {"literal": 1}]}
        prompt = self._prompt(self._call([{"expr": rounded, "alias": "combined"}]))
        assert "combined: successively rounded running total through each row" in prompt
        assert "reduced precision, not as the exact unrounded sum" in prompt
        assert "combined: derived from a running total" not in prompt

    def test_null_rounding_precision_does_not_claim_a_running_total(self):
        """Bug-12568: ROUND with NULL precision does not return a total."""
        running = {"fn": "running_sum", "args": [{"field": "amount"}],
                   "over": {"order_by": [{"expr": {"field": "month"}}]}}
        rounded = {"fn": "round", "args": [running, {"literal": None}]}
        prompt = self._prompt(self._call([{"expr": rounded, "alias": "combined"}]))
        assert "combined: calculated from a running total" in prompt
        assert "not itself a running total" in prompt
        assert "combined: rounded running total" not in prompt
        assert "combined: cumulative:" not in prompt

    def test_sync_and_streamed_narration_receive_exact_rounded_and_derived_meanings(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        from src.exec.query import QueryExecution
        from src.narrate.narrate import computed_columns_of, narrate_answer, narrate_answer_stream

        running = {"fn": "running_sum", "args": [{"fn": "sum", "args": [{"field": "amount"}]}],
                   "over": {"order_by": [{"expr": {"field": "month"}, "direction": "asc"}]}}
        rounded = {"fn": "round", "args": [running, {"literal": 2}]}
        rounded_scaled = {"fn": "round", "args": [
            {"left": running, "arith": "div", "right": {"literal": 100}}, {"literal": 2}]}
        call = self._call([
            {"expr": rounded, "alias": "rounded"},
            {"expr": rounded_scaled, "alias": "scaled"},
        ])
        execution = QueryExecution(
            sql="SELECT 1", columns=["month", "amount", "rounded", "scaled"],
            rows=[{"month": "2026-01", "amount": 300, "rounded": 300, "scaled": 3}],
            rows_returned=1, route_type="source", routed_sql=None,
            aggregate_id=None, pocket_id=None, execution_ms=1,
        )
        meanings = {column["alias"]: column["meaning"] for column in computed_columns_of(call)}
        expected = {
            "rounded": ("rounded running total through each row in the window order (month asc); "
                        "the value is expressed at reduced precision, not as the exact unrounded "
                        "sum; the rows may be shown in a different order"),
            "scaled": ("derived from a running total in the window order (month asc); it is not "
                       "itself a running total, so describe the returned expression by its definition"),
        }
        assert meanings == expected

        async def check_prompts():
            adapter = MagicMock()
            adapter.complete = AsyncMock(return_value="Answer")
            await narrate_answer(adapter, "sys", "q", execution, computed_columns=computed_columns_of(call))
            sync_prompt = adapter.complete.await_args.args[1]

            streamed_prompt = {}
            async def stream_complete(_system, user_prompt, **_kwargs):
                streamed_prompt["text"] = user_prompt
                yield "Answer"
            adapter.stream_complete = stream_complete
            publisher = MagicMock()
            publisher.emit = AsyncMock()
            await narrate_answer_stream(adapter, "sys", "q", execution, publisher,
                                        computed_columns=computed_columns_of(call))
            return sync_prompt, streamed_prompt["text"]

        sync_prompt, stream_prompt = asyncio.run(check_prompts())
        for prompt in (sync_prompt, stream_prompt):
            for meaning in expected.values():
                assert meaning in prompt

    def test_outer_rounded_percentage_dimension_reaches_sync_and_stream_prompts(self):
        import asyncio
        import json
        import sqlite3
        from unittest.mock import AsyncMock, MagicMock

        from src.exec.query import QueryExecution, build_sql
        from src.narrate.narrate import computed_columns_of, narrate_answer, narrate_answer_stream
        from src.tools.spec import parse_tool_call

        percentage = {
            "left": {"literal": 100}, "arith": "mul",
            "right": {"fn": "ratio_to_total", "args": [
                {"fn": "sum", "args": [{"field": "amount"}]}]},
        }
        rounded = {"fn": "round", "args": [{"field": "inner_pct"}, {"literal": 0}]}
        body = {"query": {
            "model_id": "00000000-0000-0000-0000-000000000001",
            "measures": ["amount"], "dimensions": ["region"],
            "projections": [{"expr": percentage, "alias": "inner_pct"}],
            "where": [], "having": [], "sort": [], "limit": 10,
            "outer": {"dimensions": [{"expr": rounded, "alias": "rounded_pct"}],
                        "projections": [{"expr": {"fn": "sum", "args": [{"field": "amount"}]},
                                           "alias": "group_amount"}]},
        }}
        call = parse_tool_call(json.dumps(body))
        sql = build_sql("percentage_rows", call, {"amount": "SUM"}, {"region"})
        db = sqlite3.connect(":memory:")
        try:
            db.execute("CREATE TABLE percentage_rows (region TEXT, amount REAL)")
            db.executemany("INSERT INTO percentage_rows VALUES (?, ?)", [
                ("A", 25), ("B", 25), ("C", 51),
            ])
            rows = db.execute(sql).fetchall()
        finally:
            db.close()
        assert rows == [(25.0, 50.0), (50.0, 51.0)]
        execution = QueryExecution(
            sql=sql, columns=["rounded_pct", "group_amount"],
            rows=[dict(zip(("rounded_pct", "group_amount"), row, strict=True)) for row in rows],
            rows_returned=len(rows), route_type="source", routed_sql=None,
            aggregate_id=None, pocket_id=None, execution_ms=1,
        )
        computed = computed_columns_of(call)
        returned = next(c for c in computed if c["alias"] == "rounded_pct")
        assert returned["definition"] == {
            "fn": "round", "args": [percentage, {"literal": 0}]}
        assert "already in percent" in returned["meaning"]
        assert any(c.get("lineage") and c["alias"] == "inner_pct" for c in computed)

        async def check_prompts():
            adapter = MagicMock()
            adapter.complete = AsyncMock(return_value="Answer")
            await narrate_answer(adapter, "sys", "q", execution, computed_columns=computed, max_rows=1)
            sync_prompt = adapter.complete.await_args.args[1]
            captured = {}
            async def stream_complete(_system, prompt, **_kwargs):
                captured["prompt"] = prompt
                yield "Answer"
            adapter.stream_complete = stream_complete
            publisher = MagicMock()
            publisher.emit = AsyncMock()
            await narrate_answer_stream(adapter, "sys", "q", execution, publisher, computed_columns=computed, max_rows=1)
            return sync_prompt, captured["prompt"]

        for prompt in asyncio.run(check_prompts()):
            assert prompt_data(prompt)[-1]["sample_rows"] == execution.rows[:1]
            assert "rounded_pct: already in percent" in prompt
            assert json.dumps(percentage, sort_keys=True) in _column_meanings(prompt)

    def test_share_derived_from_a_running_total_is_not_itself_cumulative(self):
        running = {"fn": "running_sum", "args": [{"fn": "sum", "args": [{"field": "amount"}]}],
                   "over": {"order_by": [{"expr": {"fn": "sum", "args": [{"field": "amount"}]},
                                          "direction": "desc"}]}}
        share = {"left": {"literal": 100}, "arith": "mul",
                 "right": {"left": running, "arith": "div",
                           "right": {"fn": "sum", "args": [{"fn": "sum", "args": [{"field": "amount"}]}],
                                     "over": {}}}}
        prompt = self._prompt(self._call([{"expr": share, "alias": "combined_share"}]))
        assert "  combined_share: derived from a running total" in prompt
        assert "not itself a running total" in prompt

    def test_zero_scaled_running_sum_is_not_narrated_as_a_running_total(self):
        running = {"fn": "running_sum", "args": [{"fn": "sum", "args": [{"field": "amount"}]}],
                   "over": {"order_by": [{"expr": {"field": "month"}, "direction": "asc"}]}}
        projections = [
            {"expr": {"left": running, "arith": "mul", "right": {"literal": 0}}, "alias": "zero_scaled"},
            {"expr": {"left": running, "arith": "mul", "right": {"literal": 2}}, "alias": "scaled"},
            {"expr": running, "alias": "direct"},
        ]
        prompt = self._prompt(self._call(projections))
        block = prompt.split("Computed columns (definitions from the query):" + chr(10), 1)[1]
        lines = {line.split(":", 1)[0].strip(): line for line in block.splitlines()}
        assert "not itself a running total" in lines["zero_scaled"]
        assert not lines["zero_scaled"].strip().startswith("zero_scaled: cumulative:")
        assert lines["scaled"].strip().startswith("scaled: derived from a running total")
        assert "not itself a running total" in lines["scaled"]
        assert lines["direct"].strip().startswith("direct: cumulative:")
        assert "Derived expressions from a running total are not themselves running totals" in prompt

    def test_scaled_running_totals_are_not_narrated_as_the_running_total(self):
        running = {"fn": "running_sum", "args": [{"fn": "sum", "args": [{"field": "amount"}]}],
                   "over": {"order_by": [{"expr": {"field": "month"}, "direction": "asc"}]}}
        expressions = {
            "running": running,
            "half": {"left": running, "arith": "div", "right": {"literal": 2}},
            "negative": {"left": running, "arith": "mul", "right": {"literal": -1}},
        }
        lines = {}
        for alias, expression in expressions.items():
            prompt = self._prompt(self._call([{"expr": expression, "alias": alias}]))
            lines[alias] = prompt.split("Computed columns (definitions from the query):\n", 1)[1].splitlines()[0]
            assert "(month asc)" in lines[alias]
        assert lines["running"].startswith("  running: cumulative:")
        for alias in ("half", "negative"):
            assert "derived from a running total" in lines[alias]
            assert "not itself a running total" in lines[alias]
            assert not lines[alias].startswith(f"  {alias}: cumulative:")
        from src.narrate.narrate import _COMPUTED_COLUMN_RULES
        assert "A column marked cumulative holds, on each row, the total" in _COMPUTED_COLUMN_RULES
        assert "Derived expressions from a running total are not themselves running totals" in _COMPUTED_COLUMN_RULES

    def test_wrapped_abs_share_meaning_reaches_actual_narrator_prompt(self):
        share = {"fn": "ratio_to_total", "args": [{"fn": "sum", "args": [{"field": "amount"}]}]}
        wrapped = {"fn": "coalesce", "args": [{"fn": "abs", "args": [share]}, {"literal": 0}]}
        prompt = self._prompt(self._call([{"expr": wrapped, "alias": "absolute_share"}]))
        line = prompt.split("Computed columns (definitions from the query):\n", 1)[1].splitlines()[0]
        assert "magnitude" in line and "ABS removes the sign" in line
        assert "not the signed contribution" in line and "not a percent" in line
        assert '"coalesce"' in line and '"abs"' in line

    def test_mixed_coalesce_and_case_do_not_claim_sign_removal_in_actual_prompt(self):
        amount = {"fn": "sum", "args": [{"field": "amount"}]}
        share = {"fn": "ratio_to_total", "args": [amount]}
        expressions = [
            {"fn": "coalesce", "args": [share, {"fn": "abs", "args": [share]}]},
            {"case": [{"when": {"left": {"field": "amount"}, "op": "gt", "right": {"literal": 0}}, "then": share}],
             "else": {"fn": "abs", "args": [share]}},
        ]
        coalesce_prompt = self._prompt(self._call([{"expr": expressions[0], "alias": "value"}]))
        coalesce_line = coalesce_prompt.split("Computed columns (definitions from the query):\n", 1)[1].splitlines()[0]
        assert "ABS removes the sign" not in coalesce_line
        assert "magnitude of" not in coalesce_line

        case_prompt = self._prompt(self._call([{"expr": expressions[1], "alias": "value"}]))
        case_line = case_prompt.split("Computed columns (definitions from the query):\n", 1)[1].splitlines()[0]
        assert "conditional: each row takes one branch" in case_line
        assert "only together with its condition" in case_line
        assert "magnitude of" in case_line
        assert "signed contribution" in case_line

    def test_coalesce_abs_zero_is_proven_magnitude_in_actual_prompt(self):
        amount = {"fn": "sum", "args": [{"field": "amount"}]}
        share = {"fn": "ratio_to_total", "args": [amount]}
        expression = {"fn": "coalesce", "args": [{"fn": "abs", "args": [share]}, {"literal": 0}]}
        prompt = self._prompt(self._call([{"expr": expression, "alias": "value"}]))
        line = prompt.split("Computed columns (definitions from the query):\n", 1)[1].splitlines()[0]
        assert "magnitude of" in line and "ABS removes the sign" in line

    def test_both_abs_percentage_orders_reach_actual_prompt_with_group_scope(self):
        amount = {"fn": "sum", "args": [{"field": "amount"}]}
        group_total = {"fn": "sum", "args": [amount], "over": {"partition_by": [{"field": "region"}]}}
        group_share = {"arith": "div", "left": amount, "right": group_total}
        expressions = [
            {"fn": "abs", "args": [{"arith": "mul", "left": {"literal": 100}, "right": group_share}]},
            {"arith": "mul", "left": {"literal": 100}, "right": {"fn": "abs", "args": [group_share]}},
        ]
        for expression in expressions:
            prompt = self._prompt(self._call([{"expr": expression, "alias": "magnitude_pct"}]))
            line = prompt.split("Computed columns (definitions from the query):\n", 1)[1].splitlines()[0]
            assert "magnitude of already in percent of its group's total" in line
            assert "not a percent of the overall total" in line
            assert "ABS removes the sign" in line

    def test_no_block_without_projections(self):
        prompt = self._prompt(self._call([]))
        assert "Computed columns" not in prompt

    def test_a_running_total_states_its_order_and_partition_not_a_last_row_total(self):
        # Bug-11464: the row shown last is not the total of a partitioned or
        # differently ordered window.
        running = {"fn": "running_sum", "args": [{"fn": "sum", "args": [{"field": "amount"}]}],
                   "over": {"partition_by": [{"field": "region"}],
                            "order_by": [{"expr": {"fn": "sum", "args": [{"field": "amount"}]},
                                          "direction": "desc"}]}}
        prompt = self._prompt(self._call([{"expr": running, "alias": "combined"}]))
        line = prompt.split("Computed columns (definitions from the query):\n", 1)[1].splitlines()[0]
        assert "(sum(amount) desc)" in line and "restarting for each region" in line
        assert "last row shown holds the total" not in prompt
        assert "from the last row shown, as the total" not in prompt
        assert "Never call a cumulative value the total of all rows" in prompt

    def test_limited_output_explains_that_unshown_rows_can_feed_a_running_value(self):
        import json
        import sqlite3

        from src.exec.query import QueryExecution, build_sql
        from src.narrate.narrate import _build_narrate_prompt, computed_columns_of
        from src.tools.spec import parse_tool_call

        running = {
            "fn": "running_sum",
            "args": [{"fn": "sum", "args": [{"field": "amount"}]}],
            "over": {"order_by": [{"expr": {"field": "month"}, "direction": "asc"}]},
        }
        body = {"query": {
            "model_id": "m1", "measures": ["amount"], "dimensions": ["month"],
            "projections": [{"expr": running, "alias": "running_total"}],
            "where": [], "having": [],
            "sort": [{"name": "month", "direction": "desc"}],
            "limit": 1, "limit_explicit": True,
        }}
        call = parse_tool_call(json.dumps(body))
        sql = build_sql(
            "monthly_values", call, {"amount": "SUM"}, {"month"},
            sql_row_limit=call.limit,
        )
        db = sqlite3.connect(":memory:")
        try:
            db.execute("CREATE TABLE monthly_values (month TEXT, amount INTEGER)")
            db.executemany("INSERT INTO monthly_values VALUES (?, ?)", [
                ("2026-01", 100), ("2026-02", 200), ("2026-03", 300),
            ])
            visible = db.execute(sql).fetchall()
        finally:
            db.close()

        assert call.limit == 1 and call.limit_explicit
        assert call.sort == [{"name": "month", "direction": "desc"}]
        assert visible == [("2026-03", 300, 600)]
        execution = QueryExecution(
            sql=sql, columns=["month", "amount", "running_total"],
            rows=[dict(zip(("month", "amount", "running_total"), visible[0], strict=True))],
            rows_returned=1, route_type="source", routed_sql=None,
            aggregate_id=None, pocket_id=None, execution_ms=1,
        )
        prompt = _build_narrate_prompt(
            "sys", "Show only the latest month and its running amount", execution,
            computed_columns=computed_columns_of(call),
        )[1]
        assert "before final result filtering, limiting, or narration sampling" in prompt
        assert "may include rows that are not displayed" in prompt
        assert "rows not shown are not counted" not in prompt
        assert "the row shown last need not be last in the window order" in prompt

    def test_an_outer_aggregate_is_described_by_the_outer_definition(self):
        # Bug-11466: AVG of an inner running total is an average, not cumulative.
        import json
        from src.tools.spec import parse_tool_call
        from src.narrate.narrate import computed_columns_of

        running = {"fn": "running_sum", "args": [{"fn": "sum", "args": [{"field": "amount"}]}],
                   "over": {"order_by": [{"expr": {"field": "region"}, "direction": "asc"}]}}
        body = {"query": {
            "model_id": "00000000-0000-0000-0000-000000000001",
            "measures": ["amount"], "dimensions": ["region"],
            "projections": [{"expr": running, "alias": "running_total"}],
            "where": [], "having": [], "sort": [], "limit": 10,
            "outer": {"projections": [
                {"expr": {"fn": "avg", "args": [{"field": "running_total"}]}, "alias": "avg_rt"},
                {"expr": {"field": "running_total"}, "alias": "rt"}]},
        }}
        columns = computed_columns_of(parse_tool_call(json.dumps(body)))
        by_alias = {c["alias"]: c for c in columns if not c.get("lineage")}
        assert by_alias["avg_rt"]["meaning"] is None
        assert by_alias["rt"]["meaning"].startswith("cumulative:")
        lineage = [c for c in columns if c.get("lineage")]
        assert [c["alias"] for c in lineage] == ["running_total"] and lineage[0]["meaning"] is None
        from src.narrate.narrate import _computed_columns_block
        block = _computed_columns_block(columns)
        returned, inner = block.split("Inner-level columns", 1)
        assert "  avg_rt: Definition:" in returned and "running_total: Definition:" in inner


class TestComputedShareScale:
    """Bug-11404: a share computed as a fraction is not narrated as a percent."""

    def _meaning(self, expr):
        from src.narrate.narrate import _column_meaning
        return _column_meaning(expr) or ""

    _SUM = {"fn": "sum", "args": [{"field": "amount"}]}
    _TOTAL = {"fn": "sum", "args": [_SUM], "over": {}}

    def test_a_share_of_its_own_total_is_marked_as_a_share(self):
        # Bug-11465: the narrator is never told to multiply a returned value.
        meaning = self._meaning({"left": self._SUM, "arith": "div", "right": self._TOTAL})
        assert "share of the total" in meaning and "not a percent" in meaning
        assert "multiply" not in meaning

    def test_a_division_of_two_measures_is_a_ratio_not_a_share(self):
        # Bug-11465: actual / budget = 1.25 is not a share from 0 to 1.
        budget = {"fn": "sum", "args": [{"field": "budget"}]}
        meaning = self._meaning({"left": self._SUM, "arith": "div", "right": budget})
        assert "ratio of two values" in meaning and "share" not in meaning
        assert "0 to 1" not in meaning and "multiply" not in meaning

    def test_a_computed_share_is_shown_with_the_decimals_of_a_percentage(self):
        import json
        from src.narrate.formatting import format_rows
        from src.narrate.narrate import computed_column_formats
        from src.tools.spec import parse_tool_call

        share = {"fn": "ratio_to_total", "args": [self._SUM]}
        percent = {"arith": "mul", "left": {"literal": 100}, "right": share}
        projections = {"share": share, "percent": percent,
                       "rounded": {"fn": "round", "args": [percent, {"literal": 4}]},
                       "total": self._SUM}
        query = {"model_id": "00000000-0000-0000-0000-000000000001", "measures": ["amount"],
                 "dimensions": ["region"], "limit": 10,
                 "projections": [{"expr": expr, "alias": alias} for alias, expr in projections.items()]}
        row = {"share": "0.20274909320988487520", "percent": "20.274909320988487520",
               "rounded": "20.2749", "total": "36709974.24"}
        shown = {"share": "0.2027", "percent": "20.27", "rounded": "20.2749", "total": "36709974.24"}
        call = parse_tool_call(json.dumps({"query": query}))
        assert format_rows([row], list(row), computed_column_formats(call)) == [shown]

        # An outer level returns the inner percentage under its own name.
        query["outer"] = {"projections": [{"expr": {"field": "percent"}, "alias": "p"}]}
        call = parse_tool_call(json.dumps({"query": query}))
        assert format_rows([{"p": row["percent"]}], ["p"], computed_column_formats(call)) == [{"p": "20.27"}]

    def test_ratio_to_total_is_marked_as_a_share(self):
        # Bug-11467: ratio_to_total is a function node, not an arith division.
        meaning = self._meaning({"fn": "ratio_to_total", "args": [self._SUM]})
        assert "share of the total" in meaning and "not a percent" in meaning
        meaning = self._meaning({"fn": "ratio_to_total", "args": [self._SUM],
                                 "over": {"partition_by": [{"field": "channel"}]}})
        assert "share of its group's total" in meaning

    def test_overall_average_is_named_as_the_average_of_all_rows(self):
        meaning = self._meaning({"fn": "overall_avg", "args": [{"field": "amount"}]})
        assert "average over all rows" in meaning

    def test_ratio_rule_forbids_rescaling(self):
        from src.narrate.narrate import _COMPUTED_COLUMN_RULES
        assert "never multiply or rescale it" in _COMPUTED_COLUMN_RULES
        assert "multiply it by 100" not in _COMPUTED_COLUMN_RULES

    def test_a_share_times_100_is_already_a_percent(self):
        share = {"left": {"literal": 100}, "arith": "mul",
                 "right": {"left": self._SUM, "arith": "div", "right": self._TOTAL}}
        meaning = self._meaning(share)
        assert "already in percent" in meaning and "fraction" not in meaning

    def test_an_inverse_share_is_not_called_a_share(self):
        # Bug-11555: the unit follows the root operation, not any function inside.
        share = {"fn": "ratio_to_total", "args": [self._SUM]}
        meaning = self._meaning({"left": {"literal": 1}, "arith": "div", "right": share})
        assert "unit cannot be established" in meaning
        assert "a share of the total as a ratio" not in meaning
        assert "already in percent" not in meaning

    def test_a_share_rounded_or_times_100_keeps_its_unit(self):
        share = {"fn": "ratio_to_total", "args": [self._SUM]}
        rounded = self._meaning({"fn": "round", "args": [share, {"literal": 2}]})
        assert "a share of the total as a ratio" in rounded
        percent = self._meaning({"left": share, "arith": "mul", "right": {"literal": 100}})
        assert "already in percent" in percent

    def test_abs_share_is_described_as_its_magnitude_without_rescaling(self):
        # Signed contributions -10 and +20 over net total 10 return ABS values 1 and 2.
        share = {"fn": "ratio_to_total", "args": [self._SUM]}
        definition = {"fn": "abs", "args": [share]}
        meaning = self._meaning(definition)
        assert "magnitude of a share of the total as a ratio" in meaning
        assert "ABS removes the sign" in meaning and "not the signed contribution" in meaning
        assert "not a percent" in meaning and "state it as returned" in meaning
        assert "multiply" not in meaning
        assert definition == {"fn": "abs", "args": [share]}
        assert "a share of the total as a ratio" in self._meaning(share)

    @pytest.mark.parametrize("wrapper", ["coalesce", "round", "case"])
    def test_wrapped_abs_share_retains_magnitude_and_scale(self, wrapper):
        share = {"fn": "ratio_to_total", "args": [self._SUM]}
        magnitude = {"fn": "abs", "args": [share]}
        if wrapper == "coalesce": definition = {"fn": "coalesce", "args": [magnitude, {"literal": 0}]}
        elif wrapper == "round": definition = {"fn": "round", "args": [magnitude, {"literal": 2}]}
        else: definition = {"case": [{"when": {"literal": True}, "then": magnitude}], "else": {"literal": 0}}
        meaning = self._meaning(definition)
        assert "magnitude of a share of the total as a ratio" in meaning
        assert "ABS removes the sign" in meaning and "not the signed contribution" in meaning
        assert "not a percent" in meaning and "state it as returned" in meaning

    def test_percent_of_group_abs_share_keeps_scope_and_sign_qualification(self):
        amount = self._SUM
        group_share = {"arith": "div", "left": amount, "right": {"fn": "sum", "args": [amount],
                       "over": {"partition_by": [{"field": "region"}]}}}
        expression = {"arith": "mul", "left": {"literal": 100}, "right": {"fn": "abs", "args": [group_share]}}
        meaning = self._meaning(expression)
        assert "magnitude of already in percent of its group's total" in meaning
        assert "restarts for each group" in meaning and "not a percent of the overall total" in meaning
        assert "ABS removes the sign" in meaning

    @pytest.mark.parametrize("scope", ["share", "group_share"])
    @pytest.mark.parametrize("abs_outside", [True, False])
    def test_abs_and_percent_scaling_orders_keep_only_proven_share_scope(self, scope, abs_outside):
        amount = self._SUM
        if scope == "share":
            share = {"fn": "ratio_to_total", "args": [amount]}
        else:
            total = {"fn": "sum", "args": [amount], "over": {"partition_by": [{"field": "region"}]}}
            share = {"arith": "div", "left": amount, "right": total}
        hundred = {"literal": 100}
        scaled = {"arith": "mul", "left": hundred, "right": share}
        expression = {"fn": "abs", "args": [scaled]} if abs_outside else {
            "arith": "mul", "left": hundred, "right": {"fn": "abs", "args": [share]}}
        meaning = self._meaning(expression)
        assert "magnitude of" in meaning and "ABS removes the sign" in meaning
        assert ("group's total" in meaning) == (scope == "group_share")
        if scope == "group_share":
            assert "not a percent of the overall total" in meaning

    def test_equivalent_division_percentage_forms_keep_abs_sign_and_group_scope(self):
        from src.narrate.narrate import _computed_columns_block
        from src.narrate.narrate import computed_columns_of
        from src.tools.spec import parse_tool_call
        import json
        import sqlite3

        amount = self._SUM
        total = {"fn": "sum", "args": [amount], "over": {"partition_by": [{"field": "region"}]}}
        safe_total = {"fn": "nullif", "args": [total, {"literal": 0}]}
        share = {"arith": "div", "left": amount, "right": safe_total}
        forms = [
            {"fn": "abs", "args": [{"arith": "mul", "left": {"literal": 100}, "right": share}]},
            {"fn": "abs", "args": [{"arith": "div", "left": {"arith": "mul", "left": {"literal": 100}, "right": amount}, "right": safe_total}]},
        ]
        meanings = [self._meaning(expr) for expr in forms]
        assert meanings[0] == meanings[1]
        for meaning in meanings:
            assert "magnitude of already in percent of its group's total" in meaning
            assert "not a percent of the overall total" in meaning
            assert "ABS removes the sign" in meaning and "not the signed contribution" in meaning

        for i, expr in enumerate(forms):
            call = parse_tool_call(json.dumps({"query": {
                "model_id": "00000000-0000-0000-0000-000000000001",
                "measures": ["amount"], "dimensions": ["region"],
                "projections": [{"expr": expr, "alias": f"magnitude_{i}"}],
                "where": [], "having": [], "sort": [], "limit": 10}}))
            column = computed_columns_of(call)[0]
            assert column["meaning"] == meanings[i]
            block = _computed_columns_block([column])
            assert "ABS removes the sign" in block and "not the signed contribution" in block

        call = parse_tool_call(json.dumps({"query": {
            "model_id": "00000000-0000-0000-0000-000000000001",
            "measures": ["amount"], "dimensions": ["region", "entity"],
            "projections": [{"expr": expr, "alias": f"magnitude_{i}"} for i, expr in enumerate(forms)],
            "where": [], "having": [], "sort": [{"name": "entity", "direction": "asc"}], "limit": 10}}))
        from src.exec.query import QueryExecution, build_sql
        from src.narrate.narrate import _build_narrate_prompt
        sql = build_sql("signed_values", call, {"amount": "SUM"}, {"region", "entity"}, sql_row_limit=call.limit)
        db = sqlite3.connect(":memory:")
        try:
            db.execute("CREATE TABLE signed_values (region TEXT, entity TEXT, amount INTEGER)")
            db.executemany("INSERT INTO signed_values VALUES (?, ?, ?)", [
                ("EMEA", "negative", -10), ("EMEA", "positive", 20),
                ("AMER", "negative", -4), ("AMER", "positive", 4),
            ])
            rows = db.execute(sql).fetchall()
        finally:
            db.close()
        values = {(row[0], row[1]): row[-2:] for row in rows}
        assert values == {
            ("AMER", "negative"): (None, None), ("AMER", "positive"): (None, None),
            ("EMEA", "negative"): (100, 100), ("EMEA", "positive"): (200, 200),
        }
        execution = QueryExecution(sql=sql, columns=["region", "entity", "magnitude_0", "magnitude_1"],
                                   rows=[{"region": "EMEA", "entity": "negative", "magnitude_0": 100, "magnitude_1": 100}],
                                   rows_returned=1, route_type="source", routed_sql=None, aggregate_id=None,
                                   pocket_id=None, execution_ms=1)
        prompt = _build_narrate_prompt("sys", "q", execution, computed_columns=computed_columns_of(call))[1]
        for alias in ("magnitude_0", "magnitude_1"):
            line = next(line for line in _column_meanings(prompt).splitlines() if line.startswith(f"  {alias}:"))
            assert "already in percent of its group's total" in line
            assert "ABS removes the sign" in line and "not the signed contribution" in line

    @pytest.mark.parametrize("outer", [False, True])
    def test_zero_safe_group_share_keeps_sql_values_and_narration(self, outer):
        import json
        import sqlite3
        from src.exec.query import build_sql
        from src.narrate.narrate import computed_columns_of
        from src.tools.spec import parse_tool_call

        amount = {"fn": "sum", "args": [{"field": "amount"}]}
        total = {"fn": "sum", "args": [amount],
                 "over": {"partition_by": [{"field": "region"}]}}
        safe_total = {"fn": "nullif", "args": [total, {"literal": 0}]}
        share = {"arith": "div", "left": amount, "right": safe_total}
        magnitude = {"fn": "nullif", "args": [{"fn": "abs", "args": [share]}, {"literal": 0}]}
        outer_magnitude = {"fn": "nullif", "args": [{"fn": "abs", "args": [{"field": "group_share"}]}, {"literal": 0}]}
        if outer:
            inner_projections = [{"expr": share, "alias": "group_share"}]
            projections = inner_projections
            outer_query = {"dimensions": ["region", "entity"], "projections": [{
                "expr": outer_magnitude,
                "alias": "magnitude"}]}
        else:
            projections = [{"expr": magnitude, "alias": "magnitude"}]
            outer_query = None
        query = {
            "model_id": "00000000-0000-0000-0000-000000000001",
            "measures": ["amount"], "dimensions": ["region", "entity"],
            "projections": projections, "where": [], "having": [],
            "sort": [{"name": "entity", "direction": "asc"}], "limit": 10,
        }
        if outer_query is not None:
            query["outer"] = outer_query
        call = parse_tool_call(json.dumps({"query": query}))
        sql = build_sql("signed_values", call, {"amount": "SUM"}, {"region", "entity"}, sql_row_limit=call.limit)
        db = sqlite3.connect(":memory:")
        try:
            db.execute("CREATE TABLE signed_values (region TEXT, entity TEXT, amount INTEGER)")
            db.executemany("INSERT INTO signed_values VALUES (?, ?, ?)", [
                ("EMEA", "negative", -10), ("EMEA", "positive", 20),
                ("AMER", "negative", -4), ("AMER", "positive", 4),
            ])
            rows = db.execute(sql).fetchall()
        finally:
            db.close()
        values = {(row[0], row[1]): row[-1] for row in rows}
        assert values == {
            ("AMER", "negative"): None, ("AMER", "positive"): None,
            ("EMEA", "negative"): 1, ("EMEA", "positive"): 2,
        }
        columns = computed_columns_of(call)
        magnitude_columns = [c for c in columns if c.get("alias") == "magnitude"]
        assert len(magnitude_columns) == 1
        for column in magnitude_columns:
            meaning = column["meaning"]
            assert "magnitude" in meaning and "group's total" in meaning
            assert "ABS removes the sign" in meaning and "not the signed contribution" in meaning

    def test_nullif_preserves_share_units_and_zero_safe_group_scope(self):
        from src.narrate.narrate import _scale, _share_scope
        group_total = {"fn": "sum", "args": [self._SUM], "over": {"partition_by": [{"field": "region"}]}}
        wrapped_total = {"fn": "nullif", "args": [group_total, {"literal": 0}]}
        share = {"arith": "div", "left": self._SUM, "right": wrapped_total}
        magnitude = {"fn": "nullif", "args": [{"fn": "abs", "args": [share]}, {"literal": 0}]}
        assert _share_scope(share) == "group_share"
        assert _scale(magnitude) == "group_share"
        meaning = self._meaning(magnitude)
        assert "magnitude of a share of its group's total" in meaning
        assert "ABS removes the sign" in meaning and "not the signed contribution" in meaning

    def test_zero_safe_total_does_not_prove_arbitrary_percentages_are_shares(self):
        arbitrary_total = {"fn": "sum", "args": [{"fn": "sum", "args": [{"field": "budget"}]}], "over": {}}
        arbitrary = {"fn": "abs", "args": [{"arith": "div",
                     "left": {"arith": "mul", "left": {"literal": 100}, "right": self._SUM},
                     "right": arbitrary_total}]}
        meaning = self._meaning(arbitrary)
        assert "magnitude of" not in meaning and "ABS removes the sign" not in meaning

    def test_abs_of_arbitrary_percent_rate_is_not_called_share_magnitude(self):
        rate = {"arith": "mul", "left": {"literal": 100}, "right": {
            "arith": "div", "left": self._SUM,
            "right": {"fn": "sum", "args": [{"fn": "sum", "args": [{"field": "budget"}]}], "over": {}}}}
        meaning = self._meaning({"fn": "abs", "args": [rate]})
        assert "magnitude of" not in meaning
        assert "ABS removes the sign" not in meaning

    def test_null_safe_abs_share_keeps_signed_sql_values_unchanged(self):
        import json
        import sqlite3
        from src.exec.query import build_sql
        from src.tools.spec import parse_tool_call

        amount = {"fn": "sum", "args": [{"field": "amount"}]}
        share = {"fn": "ratio_to_total", "args": [amount]}
        expression = {"fn": "coalesce", "args": [{"fn": "abs", "args": [share]},
                                                       {"literal": 0}]}
        body = {"query": {
            "model_id": "00000000-0000-0000-0000-000000000001",
            "measures": ["amount"], "dimensions": ["entity"],
            "projections": [{"expr": expression, "alias": "magnitude"}],
            "where": [], "having": [], "sort": [{"name": "entity", "direction": "asc"}],
            "limit": 10,
        }}
        call = parse_tool_call(json.dumps(body))
        sql = build_sql("signed_values", call, {"amount": "SUM"}, {"entity"}, sql_row_limit=call.limit)
        db = sqlite3.connect(":memory:")
        try:
            db.execute("CREATE TABLE signed_values (entity TEXT, amount INTEGER)")
            db.executemany("INSERT INTO signed_values VALUES (?, ?)", [("negative", -10), ("positive", 20)])
            rows = db.execute(sql).fetchall()
        finally:
            db.close()
        assert [row[-1] for row in rows] == [1, 2]
        assert expression["args"][0]["args"][0]["fn"] == "ratio_to_total"
        assert "abs" in sql.lower()

    def test_signed_coalesce_fallback_returns_negative_and_prompt_does_not_claim_abs(self):
        import json
        import sqlite3
        from src.exec.query import build_sql
        from src.tools.spec import parse_tool_call
        from src.narrate.narrate import computed_columns_of
        amount = {"fn": "sum", "args": [{"field": "amount"}]}
        share = {"arith": "div", "left": amount,
                 "right": {"fn": "sum", "args": [amount], "over": {}}}
        expression = {"fn": "coalesce", "args": [share, {"fn": "abs", "args": [share]}]}
        call = parse_tool_call(json.dumps({"query": {
            "model_id": "00000000-0000-0000-0000-000000000001",
            "measures": ["amount"], "dimensions": ["entity"],
            "projections": [{"expr": expression, "alias": "value"}],
            "where": [], "having": [], "sort": [{"name": "entity", "direction": "asc"}], "limit": 10}}))
        sql = build_sql("signed_values", call, {"amount": "SUM"}, {"entity"}, sql_row_limit=call.limit)
        db = sqlite3.connect(":memory:")
        try:
            db.execute("CREATE TABLE signed_values (entity TEXT, amount INTEGER)")
            db.executemany("INSERT INTO signed_values VALUES (?, ?)", [("negative", -10), ("positive", 20)])
            values = [row[-1] for row in db.execute(sql).fetchall()]
        finally:
            db.close()
        meaning = computed_columns_of(call)[0]["meaning"]
        assert values == [-1, 2]
        assert "ABS removes the sign" not in meaning
        assert "magnitude of" not in meaning

    def test_both_abs_percentage_orders_return_magnitudes_for_negative_shares(self):
        import json
        import sqlite3
        from src.exec.query import build_sql
        from src.tools.spec import parse_tool_call
        amount = {"fn": "sum", "args": [{"field": "amount"}]}
        share = {"arith": "div", "left": amount,
                 "right": {"fn": "sum", "args": [amount], "over": {}}}
        expressions = [
            {"fn": "abs", "args": [{"arith": "mul", "left": {"literal": 100}, "right": share}]},
            {"arith": "mul", "left": {"literal": 100}, "right": {"fn": "abs", "args": [share]}},
        ]
        call = parse_tool_call(json.dumps({"query": {
            "model_id": "00000000-0000-0000-0000-000000000001",
            "measures": ["amount"], "dimensions": ["entity"],
            "projections": [{"expr": expr, "alias": f"value_{i}"} for i, expr in enumerate(expressions)],
            "where": [], "having": [], "sort": [{"name": "entity", "direction": "asc"}], "limit": 10}}))
        sql = build_sql("signed_values", call, {"amount": "SUM"}, {"entity"}, sql_row_limit=call.limit)
        db = sqlite3.connect(":memory:")
        try:
            db.execute("CREATE TABLE signed_values (entity TEXT, amount INTEGER)")
            db.executemany("INSERT INTO signed_values VALUES (?, ?)", [("negative", -10), ("positive", 20)])
            rows = db.execute(sql).fetchall()
        finally:
            db.close()
        assert [row[-2:] for row in rows] == [(100, 100), (200, 200)]

    def test_a_value_over_a_constant_is_not_a_ratio(self):
        meaning = self._meaning({"left": self._SUM, "arith": "div", "right": {"literal": 1000}})
        assert "ratio" not in meaning and "percent" not in meaning

    def test_a_hundred_times_value_over_the_same_quantity_is_a_percent(self):
        budget = {"fn": "sum", "args": [{"case": [
            {"when": {"literal": True}, "then": {"field": "amount"}}]}]}
        hundred = {"left": {"literal": 100}, "arith": "mul", "right": self._SUM}
        meaning = self._meaning({"left": hundred, "arith": "div", "right": budget})
        assert "already in percent" in meaning


class TestOuterColumnMeaning:
    """Bug-11556: an outer column that transforms an inner computed column keeps
    the inner meaning; an aggregate over it does not (Bug-11466)."""

    _RUNNING = {"fn": "running_sum", "args": [{"fn": "sum", "args": [{"field": "amount"}]}],
                "over": {"order_by": [{"expr": {"field": "region"}, "direction": "asc"}]}}

    def _columns(self, inner_expr, outer_exprs):
        import json
        from src.tools.spec import parse_tool_call
        from src.narrate.narrate import computed_columns_of

        body = {"query": {
            "model_id": "00000000-0000-0000-0000-000000000001",
            "measures": ["amount"], "dimensions": ["region"],
            "projections": [{"expr": inner_expr, "alias": "inner_col"}],
            "where": [], "having": [], "sort": [], "limit": 10,
            "outer": {"dimensions": ["region"], "projections": [
                {"expr": e, "alias": a} for a, e in outer_exprs.items()]},
        }}
        columns = computed_columns_of(parse_tool_call(json.dumps(body)))
        return {c["alias"]: c for c in columns if not c.get("lineage")}

    def test_outer_rounding_keeps_meaning_only_when_it_directly_wraps_running_total(self):
        rounded_direct = {"fn": "round", "args": [{"field": "inner_col"}, {"literal": 2}]}
        rounded_divided = {"fn": "round", "args": [
            {"left": {"field": "inner_col"}, "arith": "div", "right": {"literal": 100}},
            {"literal": 2}]}
        rounded_multiplied = {"fn": "round", "args": [
            {"left": {"field": "inner_col"}, "arith": "mul", "right": {"literal": 2}},
            {"literal": 2}]}
        cols = self._columns(self._RUNNING, {
            "outer_rounded": rounded_direct,
            "outer_divided": rounded_divided,
            "outer_multiplied": rounded_multiplied,
        })
        assert cols["outer_rounded"]["meaning"] == (
            "rounded running total through each row in the window order (region asc); "
            "the value is expressed at reduced precision, not as the exact unrounded sum; "
            "the rows may be shown in a different order")
        derived = ("derived from a running total in the window order (region asc); it is not "
                   "itself a running total, so describe the returned expression by its definition")
        assert cols["outer_divided"]["meaning"] == derived
        assert cols["outer_multiplied"]["meaning"] == derived

    def test_half_a_running_total_is_cumulative_not_a_ratio(self):
        cols = self._columns(self._RUNNING, {"half": {
            "left": {"field": "inner_col"}, "arith": "div", "right": {"literal": 2}}})
        meaning = cols["half"]["meaning"]
        assert meaning.startswith("derived from a running total")
        assert "not itself a running total" in meaning
        assert "(region asc)" in meaning and "ratio" not in meaning
        assert cols["half"]["definition"] == {
            "left": {"field": "inner_col"}, "arith": "div", "right": {"literal": 2}}

    def test_an_outer_transform_of_an_inner_share_is_not_a_share(self):
        share = {"fn": "ratio_to_total", "args": [{"fn": "sum", "args": [{"field": "amount"}]}]}
        cols = self._columns(share, {
            "pct": {"left": {"field": "inner_col"}, "arith": "mul", "right": {"literal": 100}},
            "inverse": {"left": {"literal": 1}, "arith": "div", "right": {"field": "inner_col"}}})
        assert "already in percent" in cols["pct"]["meaning"]
        assert "unit cannot be established" in cols["inverse"]["meaning"]

    def test_both_outer_abs_percentage_orders_keep_share_meaning_after_substitution(self):
        share = {"fn": "ratio_to_total", "args": [{"fn": "sum", "args": [{"field": "amount"}]}]}
        outer_abs = {"fn": "abs", "args": [{"arith": "mul", "left": {"literal": 100},
                                               "right": {"field": "inner_col"}}]}
        outer_scale = {"arith": "mul", "left": {"literal": 100},
                       "right": {"fn": "abs", "args": [{"field": "inner_col"}]}}
        for expr in (outer_abs, outer_scale):
            meaning = self._columns(share, {"magnitude": expr})["magnitude"]["meaning"]
            assert "magnitude of already in percent" in meaning
            assert "ABS removes the sign" in meaning

    def test_outer_abs_of_inner_share_is_called_its_magnitude(self):
        share = {"fn": "ratio_to_total", "args": [{"fn": "sum", "args": [{"field": "amount"}]}]}
        cols = self._columns(share, {
            "magnitude": {"fn": "abs", "args": [{"field": "inner_col"}]}})
        meaning = cols["magnitude"]["meaning"]
        assert "magnitude of a share of the total as a ratio" in meaning
        assert "ABS removes the sign" in meaning and "not the signed contribution" in meaning
        assert cols["magnitude"]["definition"] == {
            "fn": "abs", "args": [{"field": "inner_col"}]}


class TestRunningTotalArithmetic:
    """Bug-11642: arithmetic on a running total is cumulative only when every
    row is scaled by the same value; Bug-11643: a share is of the overall total
    only over OVER (); Bug-11644: CASE and COALESCE branches must agree."""

    _SUM = {"fn": "sum", "args": [{"field": "amount"}]}
    _BY_REGION = [{"field": "region"}]

    def _running(self, partition=None):
        over = {"order_by": [{"expr": {"field": "month"}, "direction": "asc"}]}
        if partition:
            over["partition_by"] = partition
        return {"fn": "running_sum", "args": [self._SUM], "over": over}

    def _meaning(self, expr):
        from src.narrate.narrate import _column_meaning
        return _column_meaning(expr) or ""

    def test_running_total_over_the_row_value_is_a_ratio_not_cumulative(self):
        meaning = self._meaning({"left": self._running(), "arith": "div", "right": self._SUM})
        assert not meaning.startswith("cumulative")
        assert "not itself a running total" in meaning and "(month asc)" in meaning
        assert "ratio of two values" in meaning

    def test_difference_and_product_with_a_measure_are_not_cumulative(self):
        for op in ("sub", "add", "mul"):
            meaning = self._meaning({"left": self._running(), "arith": op, "right": self._SUM})
            assert not meaning.startswith("cumulative"), op
            assert "not itself a running total" in meaning, op

    def test_running_total_over_the_overall_total_stays_cumulative(self):
        total = {"fn": "sum", "args": [self._SUM], "over": {}}
        meaning = self._meaning({"left": {"fn": "round", "args": [
            {"left": self._running(), "arith": "div", "right": total}, {"literal": 2}]},
            "arith": "mul", "right": {"literal": 100}})
        assert meaning.startswith("derived from a running total")
        assert "not itself a running total" in meaning

    def test_running_total_over_a_mismatched_partition_total_is_not_cumulative(self):
        by_product = {"fn": "sum", "args": [self._SUM],
                      "over": {"partition_by": [{"field": "product"}]}}
        same = {"fn": "sum", "args": [self._SUM], "over": {"partition_by": self._BY_REGION}}
        running = self._running(self._BY_REGION)
        mismatched = self._meaning({"left": running, "arith": "div", "right": by_product})
        assert "not itself a running total" in mismatched
        matched = self._meaning({"left": running, "arith": "div", "right": same})
        assert matched.startswith("derived from a running total") and "restarting for each region" in matched
        assert "not itself a running total" in matched

    def test_ordered_window_denominator_is_not_a_share(self):
        to_date = {"fn": "sum", "args": [self._SUM],
                   "over": {"order_by": [{"expr": {"field": "month"}, "direction": "asc"}]}}
        meaning = self._meaning({"left": self._SUM, "arith": "div", "right": to_date})
        assert "share" not in meaning and "ratio of two values" in meaning

    def test_partitioned_window_denominator_is_a_group_share(self):
        group = {"fn": "sum", "args": [self._SUM], "over": {"partition_by": self._BY_REGION}}
        meaning = self._meaning({"left": self._SUM, "arith": "div", "right": group})
        assert "share of its group's total" in meaning
        assert "not a share of the overall total" in meaning
        overall = self._meaning({"left": self._SUM, "arith": "div",
                                 "right": {"fn": "sum", "args": [self._SUM], "over": {}}})
        assert "a share of the total as a ratio" in overall

    def test_abs_group_share_keeps_its_partition_scope(self):
        group = {"fn": "sum", "args": [self._SUM], "over": {"partition_by": self._BY_REGION}}
        share = {"left": self._SUM, "arith": "div", "right": group}
        meaning = self._meaning({"fn": "abs", "args": [share]})
        assert "magnitude of a share of its group's total" in meaning
        assert "window restarts for each group" in meaning
        assert "not a share of the overall total" in meaning
        assert "ABS removes the sign" in meaning

    def test_coalesce_or_case_mixing_a_share_and_a_number_has_no_unit(self):
        share = {"fn": "ratio_to_total", "args": [self._SUM]}
        mixed = self._meaning({"fn": "coalesce", "args": [share, {"literal": 100}]})
        assert "unit cannot be established" in mixed and "share of the total as" not in mixed
        case = self._meaning({"case": [{"when": {"literal": True}, "then": share}],
                              "else": self._SUM})
        assert "unit cannot be established" in case

    def test_coalesce_or_case_with_null_or_zero_keeps_the_share(self):
        share = {"fn": "ratio_to_total", "args": [self._SUM]}
        assert "share of the total as a ratio" in self._meaning(
            {"fn": "coalesce", "args": [share, {"literal": 0}]})
        assert "share of the total as a ratio" in self._meaning(
            {"case": [{"when": {"literal": True}, "then": share}], "else": {"literal": None}})
        assert "share of the total as a ratio" in self._meaning(
            {"case": [{"when": {"literal": True}, "then": share}]})

    def test_abs_of_a_running_total_is_not_cumulative(self):
        # Bug-11725: amounts 10 and -15 give running totals 10 and -5; ABS
        # returns 5 for month two, which is not the running total.
        meaning = self._meaning({"fn": "abs", "args": [self._running()]})
        assert not meaning.startswith("cumulative")
        assert "absolute value of a running total" in meaning and "(month asc)" in meaning
        assert "never call it cumulative" in meaning

    def test_coalesce_fallback_of_a_running_total_is_not_an_accumulated_amount(self):
        meaning = self._meaning({"fn": "coalesce", "args": [self._running(), {"literal": 999}]})
        assert not meaning.startswith("cumulative")
        assert "otherwise the fallback value 999" in meaning
        assert "not an accumulated amount" in meaning

    def test_rounded_running_total_stays_cumulative(self):
        meaning = self._meaning({"fn": "round", "args": [self._running(), {"literal": 2}]})
        assert meaning.startswith("rounded running total through each row")
        assert "reduced precision" in meaning and "not as the exact unrounded sum" in meaning
        assert "(month asc)" in meaning

    def test_case_over_a_running_total_share_or_rank_is_conditional(self):
        # Bug-11726: the window meaning of a CASE branch is kept and marked
        # conditional, never applied to every row.
        emea = {"compare": "=", "left": {"field": "region"}, "right": {"literal": "EMEA"}}
        running = self._meaning({"case": [{"when": emea, "then": self._running()}],
                                 "else": {"literal": 0}})
        assert running.startswith("conditional:") and "running total" in running
        assert "(month asc)" in running and "never as a running total" in running
        rank = {"fn": "rank", "args": [], "over": {"order_by": [
            {"expr": self._SUM, "direction": "desc"}]}}
        ranked = self._meaning({"case": [{"when": emea, "then": rank}]})
        assert ranked.startswith("conditional:") and "rank position" in ranked
        share = {"fn": "ratio_to_total", "args": [self._SUM]}
        shared = self._meaning({"case": [{"when": emea, "then": share}], "else": {"literal": 0}})
        assert shared.startswith("conditional:") and "share of the total as a ratio" in shared
        plus_one = self._meaning({"left": {"case": [{"when": emea, "then": self._running()}]},
                                  "arith": "add", "right": {"literal": 1}})
        assert "not itself a running total" in plus_one

    def test_a_group_share_times_100_is_a_percent_of_the_group(self):
        group = {"fn": "sum", "args": [self._SUM], "over": {"partition_by": self._BY_REGION}}
        meaning = self._meaning({"left": {"left": self._SUM, "arith": "div", "right": group},
                                 "arith": "mul", "right": {"literal": 100}})
        assert "percent of its group's total" in meaning
        assert "not a percent of the overall total" in meaning


class TestComputedPercentageUncertainty:
    """Bug-11891: incomplete unit evidence never proves a unit absent."""

    # Both periods use the same declared measure. Different field names alone
    # cannot establish compatible units (Bug-12073).
    _CURRENT = {"fn": "sum", "args": [{"case": [{"when": {
        "op": "eq", "left": {"field": "year"}, "right": {"literal": 2026}},
        "then": {"field": "amount"}}]}]}
    _PRIOR = {"fn": "sum", "args": [{"case": [{"when": {
        "op": "eq", "left": {"field": "year"}, "right": {"literal": 2025}},
        "then": {"field": "amount"}}]}]}

    def _growth_forms(self, zero_safe=False):
        denominator = {"fn": "nullif", "args": [self._PRIOR, {"literal": 0}]} if zero_safe else self._PRIOR
        ratio = {"arith": "div", "left": self._CURRENT, "right": denominator}
        return [
            {"arith": "mul", "left": {"literal": 100}, "right": {
                "arith": "sub", "left": ratio, "right": {"literal": 1}}},
            {"arith": "div", "left": {"arith": "mul", "left": {"literal": 100},
                "right": {"arith": "sub", "left": self._CURRENT, "right": self._PRIOR}},
                "right": denominator},
        ]

    @pytest.mark.parametrize("zero_safe", [False, True])
    def test_equivalent_growth_percentages_keep_their_unit_in_the_prompt(self, zero_safe):
        helper = TestComputedColumnDefinitions()
        for expr in self._growth_forms(zero_safe):
            prompt = helper._prompt(helper._call([{"expr": expr, "alias": "growth"}]))
            line = prompt.split("  growth: ", 1)[1].splitlines()[0]
            assert "already in percent" in line
            assert "not a percent" not in line
            assert "Do not rescale a returned value" in prompt

    def test_denominator_scaled_expression_matches_percent_meaning_and_value(self):
        from src.narrate.narrate import _column_meaning

        denominator_scaled = {
            "arith": "div", "left": self._CURRENT,
            "right": {"arith": "div", "left": self._PRIOR, "right": {"literal": 100}},
        }
        forms = [*self._growth_forms()[1:2],
                 {"arith": "mul",
                  "left": {"arith": "div", "left": self._CURRENT, "right": self._PRIOR},
                  "right": {"literal": 100}},
                 denominator_scaled]
        meanings = [_column_meaning(expr) for expr in forms]
        assert all("already in percent" in meaning for meaning in meanings)
        assert all("not a percent" not in meaning for meaning in meanings)
        assert 100 * 25 / 100 == (25 / 100) * 100 == 25 / (100 / 100) == 25
        call = TestComputedColumnDefinitions()._call([
            {"expr": denominator_scaled, "alias": "share"},
        ])
        prompt = TestComputedColumnDefinitions()._prompt(call)
        assert "share: already in percent" in prompt
        outer = TestOuterColumnMeaning()._columns(denominator_scaled, {
            "average": {"fn": "avg", "args": [{"field": "inner_col"}]},
        })
        assert "already in percent" in outer["average"]["meaning"]
        assert "Do not rescale a returned value" in prompt
        rounded = {"fn": "round", "args": [denominator_scaled, {"literal": 2}]}
        assert "already in percent" in _column_meaning(rounded)
        same_measure_ratio = {
            "arith": "div", "left": self._CURRENT, "right": self._PRIOR,
        }
        assert "a ratio of two values, not a percent" in _column_meaning(same_measure_ratio)

    def test_unlike_unit_denominator_scaled_rate_remains_uncertain(self):
        from src.narrate.narrate import _column_meaning
        expression = {
            "arith": "div", "left": {"field": "revenue"},
            "right": {"arith": "div", "left": {"field": "orders"}, "right": {"literal": 100}},
        }
        meaning = _column_meaning(expression)
        assert "a ratio of two values, not a percent" in meaning
        assert "already in percent" not in meaning

    @pytest.mark.parametrize("zero_safe", [False, True])
    def test_an_outer_average_of_percentages_stays_in_percent(self, zero_safe):
        percent = self._growth_forms(zero_safe)[1]
        columns = TestOuterColumnMeaning()._columns(percent, {
            "average": {"fn": "avg", "args": [{"field": "inner_col"}]}})
        assert "already in percent" in columns["average"]["meaning"]
        assert "not a percent" not in columns["average"]["meaning"]

    def test_unknown_units_express_uncertainty_without_denying_percent_or_share(self):
        from src.narrate.narrate import _column_meaning
        percent = self._growth_forms()[1]
        unknown = {"arith": "mul", "left": percent, "right": {"field": "factor"}}
        meaning = _column_meaning(unknown)
        assert "unit cannot be established" in meaning
        assert "not a percent" not in meaning
        assert "not a share" not in meaning
        assert "never rescale" in meaning


class TestDerivedWindowMeanings:
    """Bug-11892: depending on a window does not make its result that window."""

    _SUM = {"fn": "sum", "args": [{"field": "amount"}]}
    _OVER = {"order_by": [{"expr": {"field": "period"}, "direction": "asc"}]}
    _MOVING = {"fn": "moving_avg", "args": [_SUM, {"literal": 2}], "over": _OVER}
    _RANK = {"fn": "rank", "args": [], "over": _OVER}

    def test_deviation_and_moving_average_have_different_meanings_and_definitions(self):
        from src.narrate.narrate import computed_columns_of
        deviation = {"arith": "sub", "left": self._SUM, "right": self._MOVING}
        call = TestComputedColumnDefinitions()._call([
            {"expr": self._MOVING, "alias": "average"},
            {"expr": deviation, "alias": "deviation"}])
        columns = {c["alias"]: c for c in computed_columns_of(call)}
        assert columns["average"]["meaning"].startswith("moving average")
        assert columns["deviation"]["meaning"].startswith("calculated from a moving average")
        assert columns["deviation"]["definition"] == deviation
        prompt = TestComputedColumnDefinitions()._prompt(call)
        assert "  deviation: calculated from a moving average" in prompt
        assert '"arith": "sub"' in prompt

    def test_arithmetic_on_rank_is_not_labelled_as_a_position(self):
        from src.narrate.narrate import _column_meaning
        assert _column_meaning(self._RANK).startswith("rank position")
        for transformed in (
            {"arith": "mul", "left": self._RANK, "right": {"literal": 100}},
            {"fn": "round", "args": [self._RANK, {"literal": -1}]},
        ):
            assert _column_meaning(transformed).startswith("calculated from a rank position")
        rounded = {"fn": "round", "args": [self._RANK, {"literal": 0}]}
        assert _column_meaning(rounded).startswith("rank position")

    def test_growth_against_the_previous_period_is_a_percentage(self):
        from src.narrate.narrate import _column_meaning, _scale
        previous = {"fn": "lag", "args": [self._SUM], "over": self._OVER}
        change = {"arith": "sub", "left": self._SUM, "right": previous}
        safe = {"fn": "nullif", "args": [previous, {"literal": 0}]}
        growth = {"arith": "div", "left": {
            "arith": "mul", "left": {"literal": 100}, "right": change}, "right": safe}
        assert _column_meaning(previous).startswith("value from an earlier row")
        assert _scale(growth) == "percent"
        assert _scale({"arith": "div", "left": change, "right": safe}) == "relative_ratio"

    def test_outer_column_substitution_keeps_the_derived_window_distinction(self):
        for window, label in ((self._MOVING, "moving average"), (self._RANK, "rank position")):
            columns = TestOuterColumnMeaning()._columns(window, {
                "plain": {"field": "inner_col"},
                "derived": {"arith": "sub", "left": self._SUM, "right": {"field": "inner_col"}},
                "rounded": {"fn": "round", "args": [{"field": "inner_col"}, {"literal": 2}]},
            })
            assert columns["plain"]["meaning"].startswith(label)
            assert columns["derived"]["meaning"].startswith("calculated from a " + label)
            assert columns["rounded"]["meaning"].startswith(label)
            assert columns["derived"]["definition"]["right"] == {"field": "inner_col"}


@pytest.mark.parametrize("placement", ["around_ratio", "on_numerator", "after_ratio", "reversed_numerator"])
@pytest.mark.parametrize("wrapper", ["direct", "round", "outer_avg"])
def test_rates_per_hundred_keep_uncertain_units_in_the_actual_prompt(placement, wrapper):
    # Bug-12073, also protects the unknown-unit contract of Bug-11891.
    revenue = {"fn": "sum", "args": [{"field": "revenue"}]}
    units = {"fn": "sum", "args": [{"field": "units"}]}
    ratio = {"arith": "div", "left": revenue, "right": units}
    hundred = {"literal": 100}
    forms = {
        "around_ratio": {"arith": "mul", "left": hundred, "right": ratio},
        "after_ratio": {"arith": "mul", "left": ratio, "right": hundred},
        "on_numerator": {"arith": "div", "left": {
            "arith": "mul", "left": hundred, "right": revenue}, "right": units},
        "reversed_numerator": {"arith": "div", "left": {
            "arith": "mul", "left": revenue, "right": hundred}, "right": units},
    }
    expr = forms[placement]
    if wrapper == "round":
        expr = {"fn": "round", "args": [expr, {"literal": 2}]}
    if wrapper == "outer_avg":
        columns = TestOuterColumnMeaning()._columns(expr, {
            "rate": {"fn": "avg", "args": [{"field": "inner_col"}]}})
        meaning = columns["rate"]["meaning"]
    else:
        helper = TestComputedColumnDefinitions()
        prompt = helper._prompt(helper._call([{"expr": expr, "alias": "rate"}]))
        meaning = prompt.split("  rate: ", 1)[1].split("Definition:", 1)[0]
    assert "unit cannot be established" in meaning
    assert "already in percent" not in meaning
    assert "never rescale" in meaning


@pytest.mark.parametrize("codes", [[f"SKU{i}" for i in range(6, 0, -1)],
                                    [str(2030-i) for i in range(6)]])
def test_grouped_trend_examples_never_interpret_codes_as_measures_or_periods(codes):
    # Bug-12074; regression family Bug-10110 / Bug-10646 / Bug-10419.
    from src.exec.query import QueryExecution
    from src.narrate.narrate import _build_narrate_prompt
    from src.planning.contracts import FieldRole
    from src.planning.enums import AxisRole, ValueRole
    from src.planning.fixtures import build_result_fixtures

    rows = [{"product": code, "month": f"2026-{i:02d}-01", "sales": i*100}
            for i, code in enumerate(codes, 1)]
    roles = [FieldRole("product", AxisRole.CATEGORY, "metadata", "dimension"),
             FieldRole("month", AxisRole.TEMPORAL, "metadata", "dimension"),
             FieldRole("sales", ValueRole.SINGLE_METRIC, "metadata", "measure")]
    fixtures = build_result_fixtures(rows=rows, roles=roles).as_payload()
    execution = QueryExecution(sql="SELECT 1", columns=["product", "month", "sales"],
        rows=rows, rows_returned=len(rows), route_type="source", routed_sql=None,
        aggregate_id=None, pocket_id=None, execution_ms=1)
    prompt = _build_narrate_prompt("sys", "How did sales change each month by product?",
        execution, temporal_columns={"month"}, measure_formats={"sales": "currency"},
        currency_symbol="£", fixtures=fixtures)[1]
    assert "product ranged from a low" not in prompt
    assert "Example:" not in prompt  # the single-series example cannot describe this grouping
    import json
    assert '"minimum": ' + json.dumps("£100.00", ensure_ascii=False) in prompt
    assert '"maximum": ' + json.dumps("£600.00", ensure_ascii=False) in prompt
    assert '"sales": ' + json.dumps("£600.00", ensure_ascii=False) in prompt


def test_narrator_receives_governed_extrema_from_outside_its_row_sample():
    from src.exec.query import QueryExecution
    from src.narrate.narrate import DEFAULT_NARRATE_ROWS, _build_narrate_prompt
    from src.planning.contracts import FieldRole
    from src.planning.enums import AxisRole, ValueRole
    from src.planning.fixtures import build_result_fixtures

    rows = [
        {"group": "sample", "month": "2025-01", "ratio": 0.125, "amount": 12.3, "count": 9007199254740992}
    ] * DEFAULT_NARRATE_ROWS
    rows.extend([
        {"group": "sample", "month": "2025-02", "ratio": 0.125, "amount": 12.3, "count": 9007199254740993},
        {"group": "outside", "month": "2025-02", "ratio": 0.875, "amount": 42.1, "count": 5},
    ])
    formats = {"ratio": "percent_2dp", "amount": "currency", "count": "integer"}
    roles = [
        FieldRole("group", AxisRole.CATEGORY, "metadata", "dimension"),
        FieldRole("month", AxisRole.TEMPORAL, "metadata", "dimension"),
        FieldRole("count", ValueRole.SINGLE_METRIC, "metadata", "measure"),
        FieldRole("ratio", ValueRole.SINGLE_METRIC, "metadata", "measure"),
        FieldRole("amount", ValueRole.SINGLE_METRIC, "metadata", "measure"),
    ]
    fixtures = build_result_fixtures(
        rows=rows, roles=roles, measure_formats=formats,
        rows_sent_to_narrator=DEFAULT_NARRATE_ROWS,
        ranking_boundary={"sort_metric": "ratio", "boundary_value": 0.875},
    ).as_payload()
    execution = QueryExecution(
        sql="SELECT", columns=list(rows[0]), rows=rows, rows_returned=len(rows),
        route_type="source", routed_sql=None, aggregate_id=None, pocket_id=None, execution_ms=1,
    )
    _, prompt = _build_narrate_prompt(
        "sys", "Which group has the highest ratio?", execution,
        measure_formats=formats, currency_code="EUR", fixtures=fixtures,
    )
    fixture_block = next(block for block in prompt.split("\n\n") if block.startswith("Deterministic fixtures"))
    displayed = prompt_data(fixture_block)[-1]
    sample = prompt_data(prompt)[-1]["sample_rows"]
    assert all(row["group"] == "sample" for row in sample)
    expected = {"group": "outside", "month": "2025-02", "ratio": "87.50%", "amount": "€42.10", "count": "5"}
    assert displayed["measures"]["ratio"]["maximum"] == "87.50%"
    assert displayed["measures"]["ratio"]["max_row"] == displayed["last_row"] == expected
    assert displayed["ranking"]["boundary_value"] == "87.50%"
    assert displayed["series"]["by_series"]["sample"]["min_value"] == "9,007,199,254,740,992"
    assert displayed["series"]["by_series"]["sample"]["max_value"] == "9,007,199,254,740,993"
    assert fixtures["series"]["by_series"]["sample"]["max_value"] == 9007199254740993
    assert fixtures["measures"]["ratio"]["maximum"] == 0.875
    assert fixtures["measures"]["ratio"]["max_row"] == rows[-1]


def test_conditional_window_meaning_keeps_each_branch_scale_and_window_context():
    # Bug-12073 root-cause pass: branches use the same full meaning as outputs,
    # rather than a window-only path that drops the branch's percentage scale.
    from src.narrate.narrate import _column_meaning

    helper = TestRunningTotalArithmetic()
    running = helper._running()
    total = {"fn": "sum", "args": [helper._SUM], "over": {}}
    percent = {"arith": "mul", "left": {"literal": 100}, "right": {
        "arith": "div", "left": running, "right": total}}
    case = {"case": [{"when": {"literal": True}, "then": percent}], "else": helper._SUM}
    meaning = _column_meaning(case)
    assert meaning.startswith("conditional:")
    assert "window order (month asc)" in meaning
    assert "already in percent" in meaning
    assert "unit cannot be established" in meaning  # the other branch is an amount
