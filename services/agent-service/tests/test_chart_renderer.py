import json
import re
from decimal import Decimal
from types import SimpleNamespace

import pytest

from src.charts.renderer import render_chart, render_table, render_visual_artifact
from src.pipeline import _render_shaped_output


# ---------------------------------------------------------------------------
# Edge cases / empty returns
# ---------------------------------------------------------------------------

def test_none_chart_type_returns_empty():
    result = render_chart(None, ["region", "revenue"], [["North", 100]], "default", "md", False)
    assert result == ""


def test_empty_rows_returns_empty():
    result = render_chart("bar", ["region", "revenue"], [], "default", "md", False)
    assert result == ""


def test_empty_columns_returns_empty():
    result = render_chart("bar", [], [["North", 100]], "default", "md", False)
    assert result == ""


def test_unknown_chart_type_falls_back_to_data_table_radar():
    result = render_chart("radar", ["x", "y"], [[1, 2]], "default", "md", False)
    assert "<table" in result
    assert "1" in result
    assert "2" in result


def test_render_table_returns_escaped_table_html():
    html = render_table(["name"], [["<script>"]])

    assert "<table" in html
    assert "rendered-data-table" in html
    assert "padding:8px 10px" in html
    assert "border:1px solid #c8d6cf" in html
    assert "&lt;script&gt;" in html


def test_fallback_table_preserves_text_member_identity():
    rendered = render_table(
        ["account_code", "amount"],
        [["000123", 12], ["123", 13], ["1e3", 14]],
    )
    assert ">000123</td>" in rendered
    assert ">123</td>" in rendered
    assert ">1e3</td>" in rendered
    assert ">12</td>" in rendered and ">13</td>" in rendered
    assert ">1,000</td>" not in rendered


def test_table_renderers_share_governed_display_values():
    columns = ["account_code", "defect_rate", "transactions", "revenue"]
    rows = [["000123", 0.0042, Decimal("1.0E+5"), Decimal("1234.565")]]
    formats = {"defect_rate": None, "transactions": None, "revenue": "#,##0.00 £"}
    rendered = _render_shaped_output(
        SimpleNamespace(chart_renderer="html"), None, columns, rows, measure_formats=formats,
    )
    assert all(f">{value}</td>" in rendered for value in ("000123", "0.0042", "100000", "1,234.57 £"))
    artifact = json.loads(_render_shaped_output(
        SimpleNamespace(chart_renderer="echarts"), "bar", columns, rows, measure_formats=formats,
        include_table=False,
    ))
    assert artifact["table_display_rows"] == [
        {"account_code": "000123", "defect_rate": "0.0042", "transactions": "100000", "revenue": "1,234.57 £"},
    ]
    assert artifact["worksheet_formats"] == {"revenue": '#,##0.00" £"'}
    assert artifact["rows"][0]["revenue"] == 1234.565


def test_visual_artifact_returns_structured_echarts_payload():
    payload = render_visual_artifact(
        "bar",
        ["region", "revenue"],
        [["North", 100], ["South", 200]],
        "default",
        "md",
        True,
    )

    data = json.loads(payload)
    assert data["kind"] == "tessallite.visual.v1"
    assert data["renderer"] == "echarts"
    assert data["chart_type"] == "bar"
    assert data["columns"] == ["region", "revenue"]
    assert data["rows"] == [
        {"region": "North", "revenue": 100},
        {"region": "South", "revenue": 200},
    ]
    assert data["include_table"] is True
    assert "charts-css" not in payload


# ---------------------------------------------------------------------------
# KPI
# ---------------------------------------------------------------------------

def test_kpi_returns_html_with_value():
    h = render_chart("kpi", ["revenue"], [[1_234_567]], "default", "md", False)
    assert "1" in h
    assert "<div" in h.lower()


def test_kpi_integer_formatted_with_commas():
    h = render_chart("kpi", ["count"], [[1000000]], include_table=False, measure_formats={"count": "integer"})
    assert "1,000,000" in h


def test_kpi_table_keeps_the_unformatted_decimal():
    h = render_chart("kpi", ["count"], [[Decimal("1.0E+5")]], "default", "md", True)
    assert ">100000</td>" in h


# ---------------------------------------------------------------------------
# Bar (vertical) — Charts.css "column"
# ---------------------------------------------------------------------------

def test_bar_returns_charts_css_column():
    h = render_chart(
        "bar",
        ["region", "revenue"],
        [["North", 100], ["South", 200]],
        "default", "md", False,
    )
    assert "charts-css" in h
    assert "column" in h
    assert "show-data-on-hover" in h
    assert "data-spacing-5" in h
    assert "North" in h
    assert "South" in h


def test_bar_normalizes_values():
    h = render_chart(
        "bar",
        ["region", "revenue"],
        [["North", 100], ["South", 200]],
        "default", "md", False,
    )
    assert "--size: 0.5" in h
    assert "--size: 1.0" in h


# ---------------------------------------------------------------------------
# Horizontal bar — Charts.css "bar"
# ---------------------------------------------------------------------------

def test_h_bar_returns_charts_css_bar():
    h = render_chart(
        "h_bar",
        ["category", "count"],
        [[f"Cat{i}", i * 10] for i in range(1, 16)],
        "default", "md", False,
    )
    assert "charts-css" in h
    assert "charts-css bar " in h
    assert "show-data-on-hover" in h
    assert "data-spacing-5" in h
    assert "Cat1" in h


# ---------------------------------------------------------------------------
# Line chart — Charts.css "line"
# ---------------------------------------------------------------------------

def test_line_chart_returns_charts_css_line():
    h = render_chart(
        "line",
        ["month", "revenue"],
        [["2024-01", 100], ["2024-02", 150], ["2024-03", 200]],
        "default", "md", False,
    )
    assert "charts-css" in h
    assert "line" in h
    assert "--start" in h
    assert "--end" in h


def test_line_chart_has_labels():
    h = render_chart(
        "line",
        ["month", "revenue"],
        [["2024-01", 100], ["2024-02", 150]],
        "default", "md", False,
    )
    assert "2024-01" in h
    assert "2024-02" in h


# ---------------------------------------------------------------------------
# Multi-line chart — Charts.css "line multiple"
# ---------------------------------------------------------------------------

def test_multi_line_returns_charts_css_line_multiple():
    rows = [
        ["2024-01", "North", 100],
        ["2024-01", "South", 80],
        ["2024-02", "North", 120],
        ["2024-02", "South", 90],
    ]
    h = render_chart("multi_line", ["month", "region", "revenue"], rows, "default", "md", False)
    assert "charts-css" in h
    assert "line" in h
    assert "multiple" in h


# ---------------------------------------------------------------------------
# Multi-line-wide chart — Charts.css "line multiple" from wide-format data
# ---------------------------------------------------------------------------

def test_multi_line_wide_returns_charts_css_line_multiple():
    rows = [
        ["2024-01", 100, 60],
        ["2024-02", 150, 80],
        ["2024-03", 200, 90],
    ]
    h = render_chart("multi_line_wide", ["month", "revenue", "cost"], rows, "default", "md", False)
    assert "charts-css" in h
    assert "line" in h
    assert "multiple" in h


def test_multi_line_wide_has_legend_with_series_names():
    rows = [
        ["2024-01", 100, 60],
        ["2024-02", 150, 80],
    ]
    h = render_chart("multi_line_wide", ["month", "revenue", "cost"], rows, "default", "md", False)
    assert "revenue" in h
    assert "cost" in h


def test_multi_line_wide_has_hover_data():
    rows = [["2024-01", 10, 5], ["2024-02", 20, 10]]
    h = render_chart("multi_line_wide", ["month", "a", "b"], rows, "default", "md", False)
    assert "show-data-on-hover" in h


def test_multi_line_wide_has_labels():
    rows = [["Jan", 10, 5], ["Feb", 20, 10]]
    h = render_chart("multi_line_wide", ["month", "a", "b"], rows, "default", "md", False)
    assert "Jan" in h
    assert "Feb" in h


def test_multi_line_wide_keeps_incompatible_measure_scales_in_one_chart():
    rows = [["2025-06", 7_159_629.56, 2_871], ["2025-07", 21_194_459.53, 8_530]]

    h = render_chart(
        "multi_line_wide",
        ["period", "Revenue", "transaction_count"],
        rows,
        "default",
        "md",
        False,
        measure_formats={"Revenue": "decimal_2dp", "transaction_count": "integer"},
    )

    assert 'data-renderer="multi_metric_line"' in h
    assert "multi-metric-line-chart" in h
    assert "Dual-axis scale" in h
    assert "axis " in h
    assert "multi-measure-split-lines" not in h
    assert "width:100%;max-width:none" in h
    assert h.count("<svg") == 1
    assert "7,159,629.56" in h
    assert "8,530" in h
    assert 'data-series="Revenue"' in h
    assert 'data-label="2025-06"' in h
    assert 'data-value="7,159,629.56"' in h
    assert 'data-series="transaction_count"' in h
    assert 'data-value="8,530"' in h
    assert "Revenue" in h
    assert "transaction_count" in h


# ---------------------------------------------------------------------------
# Pie chart — Charts.css "pie"
# ---------------------------------------------------------------------------

def test_pie_chart_returns_charts_css_pie():
    h = render_chart(
        "pie",
        ["segment", "share"],
        [["A", 40], ["B", 35], ["C", 25]],
        "default", "md", False,
    )
    assert "charts-css" in h
    assert "pie" in h


def test_pie_chart_slices_sum_to_one():
    h = render_chart(
        "pie",
        ["segment", "share"],
        [["A", 50], ["B", 50]],
        "default", "md", False,
    )
    assert "--end: 1" in h or "--end: 1.0" in h


# ---------------------------------------------------------------------------
# Grouped bar — Charts.css "column multiple"
# ---------------------------------------------------------------------------

def test_grouped_bar_returns_charts_css_column_multiple():
    h = render_chart(
        "grouped_bar",
        ["region", "revenue", "cost"],
        [["North", 100, 60], ["South", 200, 80]],
        "default", "md", False,
    )
    assert "charts-css" in h
    assert "column" in h
    assert "multiple" in h
    assert "North" in h


def test_grouped_bar_has_legend():
    h = render_chart(
        "grouped_bar",
        ["region", "revenue", "cost"],
        [["North", 100, 60], ["South", 200, 80]],
        "default", "md", False,
    )
    assert "revenue" in h
    assert "cost" in h


def test_grouped_bar_labels_use_each_measure_format_and_size_uses_raw_values():
    rendered = render_chart(
        "grouped_bar",
        ["region", "ratio", "amount"],
        [["North", Decimal("0.125"), Decimal("0.5")]],
        include_table=False,
        measure_formats={"ratio": "percent_2dp", "amount": "currency"},
        currency_code="EUR",
    )
    assert [float(size) for size in re.findall(r"--size: ([\d.]+)", rendered)] == [0.25, 1.0]
    assert ">12.50%<" in rendered
    assert ">€0.50<" in rendered


def test_grouped_bar_splits_unlike_measure_scales_into_readable_small_multiples():
    h = render_chart(
        "grouped_bar",
        ["payment_method", "Revenue", "transaction_count"],
        [
            ["BANK_TRANSFER", Decimal("41392449.19"), 16504],
            ["CARD", Decimal("41984019.78"), 16751],
        ],
        "default",
        "md",
        True,
    )

    assert 'data-renderer="split_grouped_bar"' in h
    assert h.count('class="charts-css column show-labels') == 2
    assert "Revenue" in h
    assert "transaction_count" in h
    assert "BANK_TRANSFER" in h
    assert "rendered-data-table" in h
    assert "payment_method" in h


# ---------------------------------------------------------------------------
# Stacked bar — Charts.css "column multiple stacked"
# ---------------------------------------------------------------------------

def test_stacked_bar_returns_charts_css_column_stacked():
    h = render_chart(
        "stacked_bar",
        ["region", "revenue", "cost"],
        [["North", 100, 60], ["South", 200, 80]],
        "default", "md", False,
    )
    assert "charts-css" in h
    assert "column" in h
    assert "stacked" in h


def test_stacked_bar_has_multiple_tds_per_row():
    h = render_chart(
        "stacked_bar",
        ["region", "revenue", "cost"],
        [["North", 100, 60], ["South", 200, 80]],
        "default", "md", False,
    )
    assert h.count("--size") >= 4


def test_stacked_bar_supports_long_form_two_axis_rows():
    h = render_chart(
        "stacked_bar",
        ["country", "payment_method", "Revenue"],
        [
            ["AE", "BANK_TRANSFER", Decimal("9007199254740993")],
            ["AE", "CARD", 5],
            ["US", "BANK_TRANSFER", 7],
            ["US", "CARD", 3],
            ["GB", "BANK_TRANSFER", None],
        ],
        "default", "md", True,
        measure_formats={"Revenue": '0.0‰'},
    )

    assert "charts-css column multiple stacked" in h
    assert 'data-series="BANK_TRANSFER"' in h
    assert 'data-series="CARD"' in h
    assert 'class="matrix-pivot-table"' in h
    assert "<th>BANK_TRANSFER</th>" in h
    assert "AE - BANK_TRANSFER" not in h
    assert "country / payment_method" not in h
    assert h.count(">9007199254740993<") == 2
    cells = re.findall(r"<td[^>]*>([^<]*)</td>", h)
    assert cells[-3:] == ["GB", "—", "—"]


# ---------------------------------------------------------------------------
# Data table
# ---------------------------------------------------------------------------

def test_include_table_appends_html_table():
    h = render_chart(
        "bar",
        ["region", "revenue"],
        [["North", 100], ["South", 200]],
        "default", "md", True,
    )
    assert h.count("<table") == 2
    assert "North" in h


def test_exclude_table_no_data_table():
    h = render_chart(
        "bar",
        ["region", "revenue"],
        [["North", 100], ["South", 200]],
        "default", "md", False,
    )
    assert h.count("<table") == 1


# ---------------------------------------------------------------------------
# Palette
# ---------------------------------------------------------------------------

def test_tessallite_palette_colors_present():
    h = render_chart("bar", ["x", "y"], [["a", 1]], "tessallite", "md", False)
    assert "#006C35" in h


def test_colorblind_safe_palette():
    h = render_chart("bar", ["x", "y"], [["a", 1]], "colorblind_safe", "md", False)
    assert "#0072B2" in h


# ---------------------------------------------------------------------------
# Size
# ---------------------------------------------------------------------------

def test_size_sm_renders():
    h = render_chart("bar", ["x", "y"], [["a", 1]], "default", "sm", False)
    assert "max-width:400px" in h


def test_size_lg_renders():
    h = render_chart("bar", ["x", "y"], [["a", 1]], "default", "lg", False)
    assert "max-width:800px" in h


# ---------------------------------------------------------------------------
# Chart polish — title, labels-size, hover
# ---------------------------------------------------------------------------

def test_chart_has_visible_title():
    h = render_chart("bar", ["region", "revenue"], [["A", 1]], "default", "md", False)
    assert "font-weight:600" in h
    assert ">revenue<" in h


def test_labels_size_in_scoped_style():
    h = render_chart("bar", ["x", "y"], [["a", 1]], "default", "md", False)
    assert "--labels-size: 3rem" in h


def test_line_chart_has_hover_data():
    h = render_chart(
        "line", ["month", "val"],
        [["2024-01", 10], ["2024-02", 20]],
        "default", "md", False,
    )
    assert "show-data-on-hover" in h


def test_pie_chart_no_hover_data():
    h = render_chart(
        "pie", ["seg", "val"],
        [["A", 50], ["B", 50]],
        "default", "md", False,
    )
    assert "show-data-on-hover" not in h


def test_grouped_bar_has_spacing_and_hover():
    h = render_chart(
        "grouped_bar",
        ["region", "revenue", "cost"],
        [["N", 100, 60]],
        "default", "md", False,
    )
    assert "data-spacing-5" in h
    assert "show-data-on-hover" in h


# ---------------------------------------------------------------------------
# Decimal / non-float numeric type coercion
# ---------------------------------------------------------------------------

def test_decimal_values_render_correctly():
    from decimal import Decimal
    h = render_chart(
        "bar",
        ["country", "amount"],
        [["GB", Decimal("62170308.91")], ["DE", Decimal("20144911.01")]],
        "default", "md", False,
        measure_formats={"amount": "decimal_2dp"},
    )
    assert "--size: 1.0" in h
    assert "62,170,308.91" in h
    assert "20,144,911.01" in h


def test_decimal_pie_chart():
    from decimal import Decimal
    h = render_chart(
        "pie",
        ["country", "amount"],
        [["A", Decimal("50")], ["B", Decimal("50")]],
        "default", "md", False,
    )
    assert "--end: 1" in h or "--end: 1.0" in h


def test_decimal_kpi_formatted():
    h = render_chart(
        "kpi", ["total"], [[Decimal("1234567.89")]],
        include_table=False, measure_formats={"total": "decimal_2dp"},
    )
    assert "1,234,567.89" in h


@pytest.mark.parametrize("chart", ["kpi", "bar", "line", "pie"])
def test_html_chart_labels_keep_unformatted_returned_precision(chart):
    """Labels show the returned value: no float rounding, and text stays text."""
    rendered = render_chart(
        chart, ["region", "amount"],
        [["A", Decimal("0.00001")], ["B", Decimal("9007199254740993")], ["C", "0042"], ["D", "2.50"]],
        include_table=False,
    )
    assert ">0.00001<" in rendered
    if chart in {"bar", "line"}:
        assert ">9007199254740993<" in rendered
        # Text is not a coordinate: it keeps its spelling on an unplotted slot.
        assert 'title="0042" style="visibility:hidden"' in rendered
        assert 'title="2.50" style="visibility:hidden"' in rendered
    if chart == "pie":
        # A pie cannot leave a slice out, so the governed table is shown instead.
        assert "charts-css pie" not in rendered
        assert ">0042</td>" in rendered and ">2.50</td>" in rendered


@pytest.mark.parametrize("chart", ["bar", "h_bar", "line", "pie"])
def test_html_chart_plots_numbers_never_numeric_text(chart):
    columns, rows = ["region", "amount"], [["A", 100], ["B", 50], ["C", "0042"]]
    rendered = render_chart(chart, columns, rows, include_table=False)
    if chart == "pie":
        assert "charts-css pie" not in rendered and ">0042</td>" in rendered
    else:
        coordinates = re.findall(r"--(?:size|end): ([\d.]+)", rendered)
        assert [float(value) for value in coordinates] == [1.0, 0.5]
        assert 'title="0042" style="visibility:hidden"' in rendered

    # The router's declared exact decimal is a number and plots.
    declared = _render_shaped_output(
        SimpleNamespace(chart_renderer="html"), chart, columns, rows,
        include_table=False, decimal_columns=["amount"],
    )
    if chart == "pie":
        assert "charts-css pie" in declared and "--end: 1.0" in declared
    else:
        assert [float(value) for value in re.findall(r"--(?:size|end): ([\d.]+)", declared)] == [1.0, 0.5, 0.42]


def test_numeric_format_leaves_returned_text_unchanged():
    columns, rows = ["region", "amount"], [["A", Decimal("7")], ["B", "0042"]]
    formats = {"amount": "decimal_2dp"}
    rendered = render_table(columns, rows, measure_formats=formats)
    assert ">7.00</td>" in rendered and ">0042</td>" in rendered
    declared = _render_shaped_output(
        SimpleNamespace(chart_renderer="html"), None, columns, rows,
        measure_formats=formats, decimal_columns=["amount"],
    )
    assert ">42.00</td>" in declared


def test_artifact_keeps_numeric_digits_that_do_not_fit_in_a_browser_number():
    columns = ["label", "amount"]
    rows = [["A", 9007199254740993], ["B", Decimal("0.123456789012345678901")]]
    artifact = json.loads(render_visual_artifact(
        "line", columns, rows, table_columns=columns, table_rows=rows,
    ))

    assert artifact["rows"] == artifact["table_rows"] == [
        {"label": "A", "amount": "9007199254740993"},
        {"label": "B", "amount": "0.123456789012345678901"},
    ]
    assert artifact["decimal_columns"] == ["amount"]


def test_html_pie_with_an_unavailable_member_shows_the_governed_table():
    rendered = render_chart(
        "pie", ["region", "amount"], [["A", Decimal("0.452")], ["B", None]],
        include_table=False, measure_formats={"amount": "percent_2dp"},
    )

    assert "charts-css" not in rendered
    assert ">45.20<" not in rendered
    assert ">45.20%<" in rendered
    assert ">—<" in rendered


@pytest.mark.parametrize("chart", ["multi_line", "stacked_bar"])
def test_html_long_series_keeps_distinct_typed_members(chart):
    from shared.result_members import wire_column_members

    columns = ["category", "series", "amount"]
    rows = [
        [None, "", 101], ["", None, 202], ["(blank)", "(blank)", 303],
        [1, "1", 404], ["1", 1, 505],
        ["west", Decimal("12.50"), 606], ["west", "12.50", 707],
    ]
    typed = wire_column_members(columns[:2], [dict(zip(columns, row)) for row in rows])
    wire_rows = json.loads(json.dumps(rows, default=str))
    rendered = render_chart(
        chart, columns, wire_rows, include_table=False, chart_members=typed,
        binding={"x": "category", "series": "series", "y": "amount"},
    )

    assert 'charts-css' in rendered
    for value in (101, 202, 303, 404, 505, 606, 707):
        assert rendered.count(f'<span class="data">{value}</span>') == 1


@pytest.mark.parametrize("chart", ["line", "multi_line", "multi_line_wide"])
def test_html_line_rises_through_zero_and_restarts_after_a_gap(chart):
    values = [("A", -100), ("B", 10), ("C", None), ("D", 0)]
    if chart == "multi_line":
        columns = ["period", "series", "amount"]
        rows = [[period, "North", value] if value is not None else [period, "North"]
                for period, value in values]
    elif chart == "multi_line_wide":
        columns = ["period", "amount", "other"]
        rows = [[period, value, 2] for period, value in values]
    else:
        columns = ["period", "amount"]
        rows = [list(row) for row in values]

    rendered = render_chart(chart, columns, rows, include_table=False)
    cells = re.findall(r'--start: ([^;]+); --end: ([^;"]+)[^"]*"'
                       r'><span class="data">([^<]+)', rendered)
    coords = {value: (float(start), float(end)) for start, end, value in cells}
    zero_percent = float(re.search(r'bottom: clamp\(0px, ([^%]+)%', rendered).group(1))
    assert coords["-100"] == (0, 0)
    assert coords["10"] == (0, 1)
    assert coords["0"] == pytest.approx((100 / 110, 100 / 110))
    assert zero_percent == pytest.approx(coords["0"][1] * 100)
    assert 'title="—" style="visibility:hidden"' in rendered


def test_html_independent_line_axes_keep_the_trend_and_zero_reference_across_a_gap():
    rendered = render_chart(
        "multi_line_wide", ["period", "amount", "fraction"],
        [["A", -100, Decimal("0.01")], ["B", 10, None], ["C", 0, Decimal("0.02")]],
        include_table=False,
    )

    amounts = re.findall(
        r'<circle data-series="amount" data-label="[^"]+" data-value="([^"]+)" cx="[^"]+" cy="([^"]+)"',
        rendered,
    )
    coords = {value: float(y) for value, y in amounts}
    zero = float(re.search(r'data-zero-series="amount" x1="[^"]+" y1="([^"]+)"', rendered).group(1))
    assert coords["-100"] > zero > coords["10"]
    assert coords["0"] == zero
    assert re.findall(r'<circle data-series="fraction" data-label="([^"]+)"', rendered) == ["A", "C"]
    segments = re.findall(r'<polyline data-series="fraction"[^>]+points="([^"]+)"', rendered)
    assert len(segments) == 2
    assert all(" " not in segment for segment in segments)


def test_selector_handles_decimal():
    from decimal import Decimal
    html = render_chart(
        "bar",
        ["country", "amount"],
        [["GB", Decimal("100")], ["DE", Decimal("80")]],
        "default",
        "md",
        False,
    )
    assert "--size" in html or "charts-css" in html or "<table" in html


def test_unknown_chart_type_falls_back_to_data_table():
    html = render_chart(
        "scatter",
        ["country", "amount"],
        [["GB", 100], ["DE", 80]],
        "default",
        "md",
        False,
    )
    assert "<table" in html
    assert "GB" in html
    assert "100" in html
    assert "charts-css" not in html


def test_chart_draw_failure_falls_back_to_data_table(monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("cannot draw")

    monkeypatch.setattr("src.charts.renderer._render_column", boom)
    html = render_chart(
        "bar",
        ["country", "amount"],
        [["GB", 100]],
        "default",
        "md",
        False,
    )
    assert "<table" in html
    assert "GB" in html
    assert "100" in html


# ---------------------------------------------------------------------------
# Grouped bar skips non-numeric columns
# ---------------------------------------------------------------------------

def test_grouped_bar_skips_non_numeric_columns():
    h = render_chart(
        "grouped_bar",
        ["month", "country", "amount"],
        [[4, "GB", 100], [5, "DE", 200]],
        "default", "md", False,
    )
    assert "--size: 0.5" in h
    assert "--size: 1.0" in h
    assert h.count("--size") == 2



@pytest.mark.parametrize("chart", ["multi_line_wide", "grouped_bar", "stacked_bar"])
def test_wide_chart_shows_a_measure_that_is_available_only_in_the_last_row(chart):
    from shared.result_members import wire_column_members

    columns = ["region", "initial", "late", "code"]
    rows = [[f"Category {index}", 20, None, "101"] for index in range(21)]
    rows.append(["Last", 20, 37, "102"])
    rendered = _render_shaped_output(
        SimpleNamespace(chart_renderer="html"), chart, columns, rows,
        binding={"x": "region", "lines" if chart == "multi_line_wide" else "y": "initial"},
        chart_members=wire_column_members(["region", "code"], [dict(zip(columns, row)) for row in rows]),
    )
    assert '<span class="data">37</span>' in rendered
    assert '<span class="data">102</span>' not in rendered
    assert rendered.count("visibility:hidden") == 21


@pytest.mark.parametrize("layout", ["grouped", "stacked wide", "stacked long"])
def test_signed_columns_preserve_sides_of_zero_stacks_and_missing_slots(layout):
    from xml.etree import ElementTree

    series = ["first", "second", "third", "fourth", "last"]
    values = [100, -100, None, -50, 30]
    if layout == "stacked long":
        columns = ["category", "team", "amount"]
        rows = [["A", name, value] for name, value in zip(series, values)] + [["B", "third", 25]]
        binding = {"x": "category", "series": "team", "y": "amount"}
    else:
        columns = ["category", *series]
        rows = [["A", *values], ["B", None, None, 25, None, None]]
        binding = {"x": "category", "y": ", ".join(series)}
    chart = "grouped_bar" if layout == "grouped" else "stacked_bar"
    html = render_chart(chart, columns, rows, include_table=False, binding=binding)
    svg = ElementTree.fromstring("<svg " + html.split("<svg ", 1)[1].split("</svg>", 1)[0] + "</svg>")
    zero = float(svg.find("line").attrib["y1"])
    segments = {
        node.attrib["data-series"]: node for node in svg.findall("rect")
        if node.findtext("title").startswith("A ·")
    }
    assert set(segments) == {"first", "second", "fourth", "last"}
    first, second, fourth, last = (segments[name] for name in ("first", "second", "fourth", "last"))
    assert float(first.attrib["y"]) + float(first.attrib["height"]) == pytest.approx(zero, abs=0.001)
    assert float(second.attrib["y"]) == pytest.approx(zero, abs=0.001)
    assert float(first.attrib["height"]) == pytest.approx(float(second.attrib["height"]), abs=0.001)
    assert float(fourth.attrib["height"]) * 2 == pytest.approx(float(second.attrib["height"]), abs=0.001)
    assert fourth.findtext("title").endswith("-50")
    last_bottom = float(last.attrib["y"]) + float(last.attrib["height"])
    if layout == "grouped":
        assert float(fourth.attrib["y"]) == pytest.approx(zero, abs=0.001)
        assert last_bottom == pytest.approx(zero, abs=0.001)
        step = float(second.attrib["x"]) - float(first.attrib["x"])
        assert float(fourth.attrib["x"]) - float(second.attrib["x"]) == pytest.approx(2 * step, abs=0.001)
    else:
        assert float(fourth.attrib["y"]) == pytest.approx(
            zero + float(second.attrib["height"]), abs=0.001,
        )
        assert last_bottom == pytest.approx(float(first.attrib["y"]), abs=0.001)
        assert first.attrib["x"] == second.attrib["x"] == fourth.attrib["x"] == last.attrib["x"]


@pytest.mark.parametrize("chart", ["multi_line", "stacked_bar"])
def test_long_series_collision_without_extra_dimension_falls_back_to_governed_table(chart):
    """Rows sharing an axis and series are never overwritten in a chart (Bug-17065)."""
    columns = ["period", "region", "amount"]
    rows = [
        ["Jan", "North", 100],
        ["Jan", "North", 250],
    ]
    binding = {"x": "period", "series": "region", "y": "amount"}
    rendered = render_chart(
        chart, columns, rows, include_table=True, binding=binding,
    )

    assert "charts-css" not in rendered
    assert "chart-unavailable-notice" in rendered
    assert "rendered-data-table" in rendered
    assert ">100<" in rendered
    assert ">250<" in rendered


@pytest.mark.parametrize("chart", ["multi_line", "stacked_bar"])
def test_long_series_collision_preserves_full_member_identity_with_extra_governed_dimension(chart):
    """Other governed dimensions keep colliding rows apart (Bug-17065)."""
    from shared.result_members import wire_column_members

    full_columns = ["period", "region", "channel", "amount"]
    full_rows = [
        ["Jan", "North", "Online", 100],
        ["Jan", "North", "Retail", 250],
    ]
    members = wire_column_members(
        ["period", "region", "channel"],
        [dict(zip(full_columns, row)) for row in full_rows],
    )
    rendered = render_chart(
        chart,
        ["period", "region", "amount"],
        [["Jan", "North", 100], ["Jan", "North", 250]],
        include_table=True,
        binding={"x": "period", "series": "region", "y": "amount"},
        chart_members=members,
        table_columns=full_columns,
        table_rows=full_rows,
    )

    assert "charts-css" in rendered
    assert "North - Online" in rendered
    assert "North - Retail" in rendered
    assert '<span class="data">100</span>' in rendered
    assert '<span class="data">250</span>' in rendered

    artifact = json.loads(render_visual_artifact(
        chart,
        ["period", "region", "amount"],
        [["Jan", "North", 100], ["Jan", "North", 250]],
        binding={"x": "period", "series": "region", "y": "amount"},
        table_columns=full_columns,
        table_rows=full_rows,
        chart_members=members,
    ))
    assert "channel" in artifact["chart_members"]
