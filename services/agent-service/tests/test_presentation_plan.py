"""C5/C9 presentation plan: eligibility, result-rule default, safeguards."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.planning.contracts import FieldRole, ShapeLimits
from src.planning.enums import AxisRole, ValueRole
from src.planning.matcher import contract_for_presentation, load_shape_registry
from src.planning.measure_metadata import MeasureRoleMetadata
from src.planning.presentation import default_choice, plan_presentation
from src.planning.roles import infer_field_roles
from src.planning.shape import normalize_result_shape


def _roles() -> list[FieldRole]:
    return [
        FieldRole(name="city", role=AxisRole.CATEGORY, confidence="metadata", source="dimension"),
        FieldRole(
            name="amount",
            role=ValueRole.SINGLE_METRIC,
            confidence="metadata",
            source="measure",
            is_additive=True,
        ),
    ]


def _plan(rows, decimal_columns=None):
    return plan_presentation(
        rows=rows,
        columns=["city", "amount"],
        roles=_roles(),
        registry=load_shape_registry(),
        limits=ShapeLimits(),
        chart_setting="auto",
        decimal_columns=decimal_columns,
    )


def test_single_row_defaults_to_the_matching_result_rule():
    plan = _plan([{"city": "London", "amount": 5000}])
    shape_id, presentation = default_choice(plan)
    assert shape_id == "single_category_breakdown"
    assert presentation == "kpi"
    assert plan.offered[0].presentations[0] == "kpi"


@pytest.mark.parametrize(("amounts", "decimal_columns"), [([60, 40], None), (["60", "40"], ["amount"])])
def test_percent_of_whole_defaults_to_pie_ahead_of_the_shape_chart(amounts, decimal_columns):
    rows = [{"city": "London", "amount": amounts[0]}, {"city": "Paris", "amount": amounts[1]}]
    plan = _plan(rows, decimal_columns)
    shape_id, presentation = default_choice(plan)
    assert shape_id == "single_category_breakdown"
    assert presentation == "pie"
    assert plan.offered[0].presentations[0] == "pie"


def test_undeclared_numeric_text_is_never_offered_as_a_pie():
    plan = _plan([{"city": "London", "amount": "60"}, {"city": "Paris", "amount": "40"}])
    assert plan.offered
    assert all("pie" not in offered.presentations for offered in plan.offered)


def test_requested_pie_whose_total_overflows_falls_back_to_the_table():
    """Finite weights whose total no chart can draw are not offered as a pie. Guards Bug-17344."""
    rows = [{"city": "London", "amount": 1e308}, {"city": "Paris", "amount": 1e308}]
    plan = plan_presentation(
        rows=rows,
        columns=["city", "amount"],
        roles=_roles(),
        registry=load_shape_registry(),
        limits=ShapeLimits(),
        chart_setting="pie",
    )
    assert plan.offered
    assert all("pie" not in offered.presentations for offered in plan.offered)
    assert default_choice(plan)[1] == "table"


def test_plain_breakdown_defaults_to_the_shape_chart():
    plan = _plan([{"city": "London", "amount": 5000}, {"city": "Paris", "amount": 4000}])
    shape_id, presentation = default_choice(plan)
    assert shape_id == "single_category_breakdown"
    assert presentation == "bar"


def test_empty_result_fixes_presentation_to_none():
    plan = _plan([])
    assert plan.fixed_presentation == "none"
    assert plan.fixed_reason == "empty_result"
    shape_id, presentation = default_choice(plan)
    assert presentation == "none"
    assert shape_id is None


@pytest.mark.parametrize("by_category", [False, True])
@pytest.mark.parametrize("encoding,keys", [
    ("year_month_integer", [202512, 202601]),
    ("year_month_text_dash", ["2025-12", "2026-01"]),
])
def test_declared_full_period_key_preserves_trend_and_category_series(by_category, encoding, keys):
    dimensions = ["annual", "bucket"] + (["group"] if by_category else [])
    rows = [
        {"annual": year, "bucket": key, "amount": value, **({"group": group} if by_category else {})}
        for year, key, value in [(2025, keys[0], 10), (2026, keys[1], 20)]
        for group in (["A", "B"] if by_category else [None])
    ]
    original = [dict(row) for row in rows]
    profile = SimpleNamespace(
        dimensions={
            "annual": {"is_time_dim": True, "time_grain": "year", "data_type": "integer"},
            "bucket": {"is_time_dim": True, "time_grain": "month", "key_encoding": encoding,
                       "data_type": "integer" if isinstance(keys[0], int) else "text"},
            "group": {"is_time_dim": False},
        },
        hierarchies=[{"kind": "time", "levels": [
            {"dimension": "annual", "time_unit": "year", "key_encoding": "year_integer"},
            {"dimension": "bucket", "time_unit": "month", "key_encoding": encoding},
        ]}],
    )
    columns = dimensions + ["amount"]
    roles = infer_field_roles(
        selected_measures=["amount"], selected_dimensions=dimensions,
        dimension_refs=[], result_columns=columns, result_rows=rows,
        model_profiles=profile, measure_metadata={"amount": MeasureRoleMetadata(name="amount")},
    )
    bucket = next(role for role in roles if role.name == "bucket")
    assert bucket.role == AxisRole.TEMPORAL
    assert "month_part" not in bucket.notes
    registry = load_shape_registry()
    plan = plan_presentation(rows=rows, columns=columns, roles=roles, registry=registry,
        limits=ShapeLimits(), chart_setting="auto")
    chart = "multi_line" if by_category else "line"
    shape = next(item for item in plan.offered if chart in item.presentations)
    entry = next(entry for entry in registry if entry.id == shape.shape_id)
    contract = contract_for_presentation(entry, roles, chart, ShapeLimits())
    result = normalize_result_shape(columns, rows, roles, contract, ShapeLimits(), locked_presentation=chart)
    assert result.chart_type == chart
    assert result.contract.renderer_binding["x"] == "bucket"
    if by_category:
        assert result.contract.renderer_binding["series"] == "group"
    assert result.columns == columns
    assert result.rows == [[row[column] for column in columns] for row in original]
    assert rows == original


@pytest.mark.parametrize("kind,encoding,unit", [
    ("category", "year_month_integer", "month"),
    ("time", None, "month"),
    ("time", "year_month_integer", "year"),
])
def test_undeclared_or_conflicting_period_keys_remain_categories(kind, encoding, unit):
    roles = infer_field_roles(
        selected_measures=[], selected_dimensions=["bucket"], dimension_refs=[],
        result_columns=["bucket"], result_rows=[{"bucket": 202601}],
        model_profiles=SimpleNamespace(
            dimensions={"bucket": {"is_time_dim": False, "data_type": "integer"}},
            hierarchies=[{"kind": kind, "levels": [
                {"dimension": "bucket", "time_unit": unit, "key_encoding": encoding},
            ]}],
        ), measure_metadata={},
    )
    assert roles[0].role == AxisRole.CATEGORY


def _share_result_roles(projection_refs):
    from src.planning.roles import infer_field_roles

    roles = infer_field_roles(
        selected_measures=["Revenue"],
        selected_dimensions=["payment_method"],
        dimension_refs=[],
        result_columns=["payment_method", "Revenue", *[ref.alias for ref in projection_refs]],
        result_rows=None,
        model_profiles=None,
        measure_metadata={},
        projection_refs=projection_refs,
    )
    roles[0].is_additive = True  # Revenue is an additive sum measure
    return roles


def test_share_and_population_total_keep_a_composition_eligible_for_pie():
    """Bug-13436: a composition_share result returns the measure, its rounded
    share and the population total; it must still be offered as a pie."""
    from src.tools.expressions import Arith, FieldRef, FuncCall, Literal, ProjRef, Window

    total_of = FuncCall("sum", (FieldRef("Revenue"),))
    share = ProjRef(
        alias="revenue_share_pct",
        node=FuncCall("round", (Arith("*", FuncCall("ratio_to_total", (total_of,)), Literal(100)), Literal(2))),
        raw=None,
    )
    total = ProjRef(alias="total_revenue", node=FuncCall("sum", (total_of,), over=Window()), raw=None)
    roles = _share_result_roles([share, total])
    assert [role.role for role in roles[2:]] == [ValueRole.SINGLE_METRIC, ValueRole.SINGLE_METRIC]
    methods = ["CHEQUE", "WALLET", "CARD", "BANK_TRANSFER", "DIRECT_DEBIT", "CASH"]
    rows = [
        {"payment_method": m, "Revenue": 41_000_000 + i, "revenue_share_pct": 16.6, "total_revenue": 246_000_015}
        for i, m in enumerate(methods)
    ]
    plan = plan_presentation(
        rows=rows,
        columns=["payment_method", "Revenue", "revenue_share_pct", "total_revenue"],
        roles=roles,
        registry=load_shape_registry(),
        limits=ShapeLimits(),
        chart_setting="auto",
    )
    assert not plan.dump
    offered = {item.shape_id: item.presentations for item in plan.offered}
    assert "pie" in offered["composition_single_category"]

    # Bug-13442: the same result filtered to one category would draw a single
    # segment filling the whole circle; pie is withheld, the table stays.
    single = plan_presentation(
        rows=rows[:1],
        columns=["payment_method", "Revenue", "revenue_share_pct", "total_revenue"],
        roles=roles,
        registry=load_shape_registry(),
        limits=ShapeLimits(),
        chart_setting="auto",
    )
    single_offered = {item.shape_id: item.presentations for item in single.offered}
    assert single_offered["composition_single_category"] == ["table"]


def test_scalar_call_over_a_bare_field_stays_a_category():
    from src.tools.expressions import FieldRef, FuncCall, Literal, ProjRef

    rounded = ProjRef(alias="rounded_code", node=FuncCall("round", (FieldRef("code"), Literal(0))), raw=None)
    roles = _share_result_roles([rounded])
    assert roles[2].role == AxisRole.CATEGORY
