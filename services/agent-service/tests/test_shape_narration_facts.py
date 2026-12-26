from __future__ import annotations

import html
import json
import types
from datetime import date
from decimal import Decimal

import pytest

from shared.result_members import wire_column_members

from src.charts.renderer import render_chart, render_visual_artifact
from src.pipeline import _field_roles_for_query_call
from src.planning.contracts import FieldRole, ShapeContract, ShapeLimits
from src.planning.enums import AnalyticalShape, AxisRole, ValueRole
from src.planning.fixtures import build_result_fixtures
from src.planning.shape import grouped_temporal_filter_ranges, normalize_result_shape
from src.tools.expressions import normalize_dimension, normalize_filter
from src.tools.spec import QueryToolCall


def _role(name, role, source="dimension", notes=None, is_additive=None):
    if is_additive is None and source == "measure":
        is_additive = True
    return FieldRole(
        name=name,
        role=role,
        confidence="metadata",
        source=source,
        notes=notes or [],
        is_additive=is_additive,
    )


def _contract(shape, binding, chart=None, table_required=False, checks=None):
    return ShapeContract(
        shape=shape,
        required_axes=[],
        optional_axes=[],
        value_role=ValueRole.SINGLE_METRIC,
        chart_preference=chart,
        table_required=table_required,
        renderer_binding=binding,
        data_quality_checks=checks or [],
        narration_fact_contract=shape.value,
    )


def test_Bug_11122_missing_month_keeps_returned_values_and_chart_available():
    rows = [{"period": "2026-01", "amount": 10}, {"period": "2026-03", "amount": 30}]
    shaped = normalize_result_shape(
        ["period", "amount"], rows,
        [_role("period", AxisRole.TEMPORAL),
         _role("amount", ValueRole.SINGLE_METRIC, source="measure")],
        _contract(AnalyticalShape.TIME_SERIES, {"x": "period", "y": "amount"},
                  chart="line", checks=["time_series"]),
        ShapeLimits(),
    )
    assert shaped.rows == [["2026-01", 10], ["2026-03", 30]]
    assert shaped.chart_type == "line"
    assert shaped.output_mode == "chart_table"
    assert [(f.code, f.severity) for f in shaped.quality_findings] == [
        ("missing_monthly_periods", "warning"),
    ]
    assert shaped.narration_facts.gaps == [{"code": "missing_monthly_periods"}]
    assert rows == [{"period": "2026-01", "amount": 10}, {"period": "2026-03", "amount": 30}]


@pytest.mark.parametrize("scope", [
    {"plan": types.SimpleNamespace(sort=[{"name": "amount", "direction": "desc"}])},
    {"plan": types.SimpleNamespace(limit=2, limit_explicit=True)},
    {"plan": types.SimpleNamespace(where=[{"name": "period", "op": "ne", "value": "2026-02"}])},
    {"plan": types.SimpleNamespace(having=[{"name": "amount", "op": "gt", "value": 0}])},
    {"plan": types.SimpleNamespace(where_refs=[{"op": "or"}])},
    {"plan": types.SimpleNamespace(having_refs=[{"op": "gt"}])},
    {"plan": types.SimpleNamespace(result_filter=[{"name": "amount", "op": "gt", "value": 0}])},
    {"ranking_boundary": {"sort_metric": "amount"}},
    {"truncated": True},
    {"rows_available": 3},
])
def test_selected_periods_do_not_imply_missing_data(scope):
    rows = [{"period": "2026-03", "amount": 30}, {"period": "2026-01", "amount": 10}]
    roles = [_role("period", AxisRole.TEMPORAL), _role("amount", ValueRole.SINGLE_METRIC, source="measure")]
    fixtures = build_result_fixtures(rows=rows, roles=roles, **scope)
    assert fixtures.missing_periods is None
    assert not any(item["code"] == "missing_monthly_periods" for item in fixtures.safeguard_findings)
    shaped = normalize_result_shape(
        ["period", "amount"], rows, roles,
        _contract(AnalyticalShape.TIME_SERIES, {"x": "period", "y": "amount"},
                  chart="line", checks=["time_series"]),
        ShapeLimits(), **scope,
    )
    assert not shaped.narration_facts.gaps
    assert not any(item.code == "missing_monthly_periods" for item in shaped.quality_findings)


def test_multi_series_facts_include_full_period_coverage_and_extrema():
    shaped = normalize_result_shape(
        ["period", "country", "amount"],
        [
            {"period": "2026-01", "country": "GB", "amount": 10},
            {"period": "2026-02", "country": "GB", "amount": 9007199254740992},
            {"period": None, "country": "GB", "amount": 9007199254740993},
            {"period": "2026-01", "country": "DE", "amount": 20},
        ],
                [
            _role("period", AxisRole.TEMPORAL),
            _role("country", AxisRole.CATEGORY),
            _role("amount", ValueRole.SINGLE_METRIC, source="measure"),
        ],
        _contract(
            AnalyticalShape.MULTI_SERIES_TIME,
            {"x": "period", "series": "country", "y": "amount"},
            chart="multi_line",
        ),
        ShapeLimits(),
    )

    facts = shaped.narration_facts
    assert facts.output_mode == "chart_table"
    assert facts.separate_series is True
    assert facts.date_range["period"] == ("2026-01", "2026-02")
    assert facts.series_coverage["GB"]["row_count"] == 3
    assert facts.series_coverage["GB"]["first_period"] == "2026-01"
    assert facts.series_coverage["GB"]["last_period"] == "2026-02"
    assert facts.series_coverage["GB"]["max_value"] == 9007199254740993
    assert facts.series_coverage["GB"]["max_period"] is None
    assert facts.extrema["amount"]["max_row"] == {
        "period": None, "country": "GB", "amount": 9007199254740993,
    }


def test_member_captions_follow_the_rows_of_a_calendar_axis():
    original = [
        {"period": "March", "country": "12.50", "amount": 49},
        {"period": "January", "country": Decimal("12.50"), "amount": 17},
    ]
    members = wire_column_members(["period", "country"], original)
    wire_rows = json.loads(json.dumps(original, default=str))
    shaped = normalize_result_shape(
        ["period", "country", "amount"], wire_rows,
        [
            _role("period", AxisRole.TEMPORAL, notes=["month_name"]),
            _role("country", AxisRole.SERIES),
            _role("amount", ValueRole.SINGLE_METRIC, source="measure"),
        ],
        _contract(
            AnalyticalShape.MULTI_SERIES_TIME,
            {"x": "period", "series": "country", "y": "amount"},
            chart="multi_line",
        ),
        ShapeLimits(),
        chart_members=members,
    )
    encoded = json.loads(render_visual_artifact(
        shaped.chart_type, shaped.columns, shaped.rows, chart_members=shaped.chart_members,
    ))
    assert [(member["label"], row["amount"]) for member, row in zip(
        encoded["chart_members"]["country"], encoded["rows"],
    )] == [('"12.50"', 49), ("12.50", 17)]
    assert {
        caption: facts["max_value"] for caption, facts in shaped.narration_facts.series_coverage.items()
    } == {"12.50": 17, '"12.50"': 49}


def test_series_coverage_counts_period_keys_before_display_conversion():
    rows = [
        {"period": date(2026, 1, 1), "country": "GB"},
        {"period": "2026-01-01", "country": "GB"},
        {"period": date(2026, 1, 1), "country": "US"},
        {"period": None, "country": "US"},
    ]
    members = wire_column_members(["period", "country"], rows)
    wire_rows = json.loads(json.dumps(rows, default=str))
    fixtures = build_result_fixtures(
        rows=wire_rows,
        roles=[_role("period", AxisRole.TEMPORAL), _role("country", AxisRole.CATEGORY)],
        chart_members=members,
    )

    assert fixtures.series["by_series"]["GB"]["period_count"] == 2
    assert fixtures.series["by_series"]["US"]["period_count"] == 1
    assert fixtures.series["even_coverage"] is False


def test_numeric_period_labels_use_numeric_date_range_bounds():
    shaped = normalize_result_shape(
        ["month", "method", "amount"],
        [
            {"month": "1", "method": "CARD", "amount": 10},
            {"month": "9", "method": "CARD", "amount": 20},
            {"month": "12", "method": "CARD", "amount": 30},
        ],
                [
            _role("month", AxisRole.TEMPORAL),
            _role("method", AxisRole.CATEGORY),
            _role("amount", ValueRole.SINGLE_METRIC, source="measure"),
        ],
        _contract(
            AnalyticalShape.MULTI_SERIES_TIME,
            {"x": "month", "series": "method", "y": "amount"},
            chart="multi_line",
        ),
        ShapeLimits(),
    )

    assert shaped.narration_facts.date_range["month"] == ("1", "12")


def test_ranking_facts_are_present_only_when_the_plan_ranks():
    plan = types.SimpleNamespace(
        sort=[{"name": "amount", "direction": "desc"}],
        limit=2,
        limit_explicit=True,
    )
    shaped = normalize_result_shape(
        ["country", "amount"],
        [
            {"country": "GB", "amount": 30},
            {"country": "DE", "amount": 10},
        ],
        [
            _role("country", AxisRole.CATEGORY),
            _role("amount", ValueRole.SINGLE_METRIC, source="measure"),
        ],
        _contract(AnalyticalShape.RANKING, {"y": "country", "x": "amount"}, chart="h_bar"),
        ShapeLimits(),
        plan=plan,
    )

    assert shaped.narration_facts.ranking == {
        "sort_metric": "amount",
        "direction": "desc",
        "limit": 2,
        "limit_explicit": True,
        "top_boundary": {"country": "GB", "amount": 30},
        "bottom_boundary": {"country": "DE", "amount": 10},
        "row_count": 2,
        "tie_at_boundary": False,
        "tie_disclosed": False,
        "tied_winner_count": None,
    }
    assert shaped.narration_facts.date_range == {}


def test_Bug_9971_most_result_has_explicit_top_boundary_facts():
    plan = types.SimpleNamespace(
        sort=[{"name": "transaction_amount", "direction": "desc"}],
        limit=1,
        limit_explicit=True,
    )
    shaped = normalize_result_shape(
        ["account_type", "transaction_amount"],
        [{"account_type": "WALLET", "transaction_amount": 32829598.09}],
        [
            _role("account_type", AxisRole.CATEGORY),
            _role("transaction_amount", ValueRole.SINGLE_METRIC, source="measure"),
        ],
        _contract(
            AnalyticalShape.RANKING,
            {"x": "transaction_amount", "y": "account_type"},
            chart="h_bar",
        ),
        ShapeLimits(),
        plan=plan,
    )

    assert shaped.shape == AnalyticalShape.RANKING
    assert shaped.narration_facts.ranking == {
        "sort_metric": "transaction_amount",
        "direction": "desc",
        "limit": 1,
        "limit_explicit": True,
        "top_boundary": {"account_type": "WALLET", "transaction_amount": 32829598.09},
        "bottom_boundary": {"account_type": "WALLET", "transaction_amount": 32829598.09},
        "row_count": 1,
        "tie_at_boundary": False,
        "tie_disclosed": False,
        "tied_winner_count": None,
    }


def test_table_only_quality_facts_are_serialised_for_narration():
    shaped = normalize_result_shape(
        ["category", "amount"],
        [{"category": f"C{i}", "amount": i} for i in range(30)],
                [
            _role("category", AxisRole.CATEGORY),
            _role("amount", ValueRole.SINGLE_METRIC, source="measure"),
        ],
        _contract(
            AnalyticalShape.BREAKDOWN,
            {"x": "category", "y": "amount"},
            chart="bar",
            checks=["category_limit"],
        ),
        ShapeLimits(max_bar_categories=25),
    )

    trace = shaped.as_trace()
    assert trace["output_mode"] == "table"
    assert trace["narration_facts"]["table"]["table_only_reason"] == "chart_rejected_or_disabled"
    assert trace["narration_facts"]["data_quality_findings"][0]["code"] == "too_many_bar_categories"


def test_matrix_facts_include_two_axis_visual_mode():
    rows = [
        {"country": True, "payment_method": [1], "Revenue": 10},
        {"country": 1, "payment_method": {"code": 1}, "Revenue": 5},
        {"country": False, "payment_method": [1], "Revenue": 7},
        {"country": False, "payment_method": [True], "Revenue": 2},
    ]
    members = wire_column_members(["country", "payment_method"], rows)
    shaped = normalize_result_shape(
        ["country", "payment_method", "Revenue"],
        rows,
        [
            _role("country", AxisRole.CATEGORY),
            _role("payment_method", AxisRole.CATEGORY),
            _role("Revenue", ValueRole.SINGLE_METRIC, source="measure"),
        ],
        _contract(
            AnalyticalShape.MATRIX,
            {"x": "country", "series": "payment_method", "y": "Revenue"},
            chart="stacked_bar",
            checks=["matrix_size", "additive_values"],
        ),
        ShapeLimits(),
        chart_members=members,
    )

    artifact = json.loads(render_visual_artifact(
        shaped.chart_type, shaped.columns, shaped.rows,
        binding=shaped.contract.renderer_binding, chart_members=shaped.chart_members,
    ))
    matrix = shaped.narration_facts.matrix
    assert shaped.output_mode == "chart_table"
    assert matrix == {
        "row_axis": "country",
        "column_axis": "payment_method",
        "primary_axis": "country",
        "secondary_axis": "payment_method",
        "row_axis_count": 3,
        "column_axis_count": 3,
        "populated_cell_count": 4,
        "visual_mode": "stacked_bar",
    }
    for column in ("country", "payment_method"):
        keys = {member["key"] for member in artifact["chart_members"][column]}
        labels = {row.get(column, str(value[column]))
                  for row, value in zip(artifact["table_member_labels"], artifact["rows"])}
        assert len(keys) == len(labels) == 3


@pytest.mark.parametrize("chart", ["bar", "h_bar"])
def test_breakdown_counts_governed_jsonb_members(chart):
    rows = [
        {"member": value, "amount": 10}
        for value in ("1", "1.0", '"1"', "true", '{"code": [1]}',
                      '{"code": [1.0]}', '{"code": ["1"]}', "null", None)
    ]
    members = wire_column_members(["member"], rows, column_types={"member": "jsonb"})
    binding = dict(zip(("x", "y"), ("amount", "member") if chart == "h_bar" else ("member", "amount")))
    shaped = normalize_result_shape(
        ["member", "amount"],
        rows,
        [_role("member", AxisRole.CATEGORY), _role("amount", ValueRole.SINGLE_METRIC, source="measure")],
        _contract(AnalyticalShape.BREAKDOWN, binding, chart=chart),
        ShapeLimits(),
        chart_members=members,
    )

    artifact = json.loads(render_visual_artifact(
        shaped.chart_type, shaped.columns, shaped.rows, chart_members=shaped.chart_members,
    ))
    facts = shaped.narration_facts.breakdown
    captions = {row.get("member", value["member"])
                for row, value in zip(artifact["table_member_labels"], artifact["rows"])}
    assert facts["category_field"] == "member"
    assert facts["category_count"] == len({entry["key"] for entry in artifact["chart_members"]["member"]}) == 7
    assert artifact["rows"] == rows
    assert captions == {"1", '"1"', "true", '{"code": [1.0]}', '{"code": ["1"]}', "null", "NULL"}
    rendered = render_chart(
        "stacked_bar", ["period", "member", "amount"],
        [[str(index), row["member"], row["amount"]] for index, row in enumerate(rows)],
        binding={"x": "period", "series": "member", "y": "amount"},
        chart_members=members, include_table=False,
    )
    for caption in captions:
        assert f'data-series="{html.escape(caption)}"' in rendered
    assert 'data-series="1.0"' not in rendered
    assert rendered.count('<span class="data">10</span>') == len(rows)


def test_composition_shape_preserves_returned_values_for_pie_output():
    """Bug-10389: replaces derived share-column assertions with returned-value binding."""
    shaped = normalize_result_shape(
        ["payment_method", "Revenue"],
        [
            {"payment_method": "BANK_TRANSFER", "Revenue": "41392449.19"},
            {"payment_method": "CHEQUE", "Revenue": "42439991.05"},
            {"payment_method": "CARD", "Revenue": "41892652.29"},
        ],
                [
            _role("payment_method", AxisRole.CATEGORY),
            _role("Revenue", ValueRole.SINGLE_METRIC, source="measure"),
        ],
        _contract(
            AnalyticalShape.STACKED_COMPOSITION,
            {"segment": "payment_method", "value": "Revenue"},
            chart="pie",
            checks=["pie_suitable"],
        ),
        ShapeLimits(),
    )

    assert shaped.columns == ["payment_method", "Revenue"]
    assert shaped.rows[0] == ["BANK_TRANSFER", "41392449.19"]
    assert shaped.contract.renderer_binding["value"] == "Revenue"
    assert shaped.narration_facts.value_label == "Revenue"
    assert shaped.narration_facts.extrema["Revenue"]["max"] == "42439991.05"


@pytest.mark.parametrize("source_kind", ["hierarchy", "expression", "unproven", "structured_filter"])
def test_grouped_temporal_axis_uses_only_its_own_source_filter(source_kind):
    axis = "year_bucket"
    deployed = ("version", 3)
    profile = types.SimpleNamespace(
        id="model",
        deployment_identity=deployed,
        dimensions={axis: {"is_time_dim": True, "time_grain": "year"}},
        hierarchies=[{
            "kind": "time", "date_dimension": "business_date",
            "levels": [{"dimension": axis, "time_unit": "year"}],
        }],
    )
    dim = normalize_dimension(
        {"name": "business_date", "grain": "year"} if source_kind == "expression" else axis,
        set(),
    )
    axis = dim.alias
    coverage = ["2026-01-01", "2026-09-10"]
    call = QueryToolCall(
        model_id="model", measures=["amount"], dimensions=[axis], dimension_refs=[dim],
        where=[
            {"name": "posting_date", "op": "between", "value": ["2024-01-01", "2024-12-31"]},
            {"name": "business_date", "op": "between", "value": coverage},
        ],
        having=[], sort=[],
    )
    if source_kind == "structured_filter":
        call.where.pop()
        call.where_refs = [normalize_filter({
            "op": "between", "left": {"field": "business_date"},
            "right": [{"literal": bound} for bound in coverage],
        }, clause="WHERE")]
    rows = [
        {axis: "2026-01-01T00:00:00Z", "amount": 10},
        {axis: "2026-01-01T00:00:00Z", "amount": 20},
    ]
    roles = _field_roles_for_query_call(
        call, types.SimpleNamespace(model_profiles=[profile]),
        result_columns=[axis, "amount"], result_rows=rows,
        deployment_identity=deployed if source_kind != "unproven" else ("other_version", 5),
    )
    shaped = normalize_result_shape(
        [axis, "amount"], rows, roles,
        _contract(
            AnalyticalShape.BREAKDOWN,
            {"x": axis, "y": "amount"},
            chart="bar",
        ),
        ShapeLimits(), filter_where=call.where, plan=call,
    )

    fixtures = build_result_fixtures(rows=rows, roles=roles, plan=call)
    if source_kind == "unproven":
        assert fixtures.filter_window is None
        assert grouped_temporal_filter_ranges(roles, rows, call) == {}
        assert shaped.narration_facts.date_range[axis] == (rows[0][axis], rows[1][axis])
    else:
        assert fixtures.filter_window == {"field": "business_date", "start": coverage[0], "end": coverage[1]}
        assert grouped_temporal_filter_ranges(roles, rows, call) == {axis: tuple(coverage)}
        assert shaped.narration_facts.date_range[axis] == tuple(coverage)


def test_ungrouped_temporal_axis_reports_observed_dates():
    raw = normalize_result_shape(
        ["business_date", "amount"],
        [
            {"business_date": "2026-02-01", "amount": 10},
            {"business_date": "2026-03-01", "amount": 20},
        ],
                [
            _role("business_date", AxisRole.TEMPORAL),
            _role("amount", ValueRole.SINGLE_METRIC, source="measure"),
        ],
        _contract(
            AnalyticalShape.BREAKDOWN,
            {"x": "business_date", "y": "amount"},
            chart="bar",
        ),
        ShapeLimits(),
        filter_where=[{
            "name": "business_date",
            "op": "between",
            "value": ["2026-01-01", "2026-09-10"],
        }],
    )
    assert raw.narration_facts.date_range["business_date"] == (
        "2026-02-01",
        "2026-03-01",
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_narration_and_charts_associate_the_same_values_with_typed_members(reverse):
    source = [("NULL", 10), (None, 20), ("", 30), ('""', 40),
              (9007199254740993, 50), ("9007199254740993", 60), ('"NULL"', 70),
              (Decimal("NaN"), 80)]
    rows = [
        {"day": "2026-01-01", "member": member, "amount": value}
        for member, value in (reversed(source) if reverse else source)
    ]
    roles = [
        _role("day", AxisRole.TEMPORAL), _role("member", AxisRole.CATEGORY),
        _role("amount", ValueRole.SINGLE_METRIC, source="measure"),
    ]
    shaped = normalize_result_shape(
        ["day", "member", "amount"], rows, roles,
        _contract(
            AnalyticalShape.MULTI_SERIES_TIME,
            {"x": "day", "series": "member", "y": "amount"},
            chart="multi_line",
        ),
        ShapeLimits(), locked_presentation="multi_line",
    )
    fixtures = build_result_fixtures(rows=rows, roles=roles)
    expected = {'"NULL" [2]': 10, "NULL": 20, '""': 30, json.dumps('""'): 40,
                "9007199254740993": 50, '"9007199254740993"': 60, '"NULL"': 70, "NaN": 80}
    for coverage in (fixtures.series["by_series"], shaped.narration_facts.series_coverage):
        assert {label: member["max_value"] for label, member in coverage.items()} == expected

    artifact = json.loads(render_visual_artifact("multi_line", shaped.columns, shaped.rows))
    members = artifact["chart_members"]["member"]
    by_amount = {row["amount"]: (row["member"], member) for row, member in zip(artifact["rows"], members)}
    assert by_amount[50][0] == by_amount[60][0] == "9007199254740993"
    assert by_amount[20][0] is by_amount[80][0] is None
    assert len({member["key"] for member in members}) == len(expected)
    assert {member["label"]: value for value, (_, member) in by_amount.items()} == expected

    rendered = render_chart("stacked_bar", shaped.columns, shaped.rows, include_table=False,
                            binding={"x": "day", "series": "member", "y": "amount"})
    for label, amount in expected.items():
        assert f'data-series="{html.escape(label)}"' in rendered
        assert f'<span class="data">{amount}</span>' in rendered
