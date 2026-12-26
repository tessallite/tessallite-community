"""Bug-10065 — a pie is a chosen presentation, not a wording parse.

Live turn 8edd3e06 (2026-09-16) asked for a pie of account-type totals. Chart
choice now comes from eligible presentations (C8–C10) or a result rule, not
from words in the question. One category and one measure is eligible as both
a bar breakdown and a pie composition; locking the composition presentation
must render a pie.
"""
from __future__ import annotations

import json
import types
from dataclasses import replace
from decimal import Decimal

import pytest

from src.pipeline import (
    _field_roles_for_query_call,
    _render_shaped_output,
    _shape_limits_from_config,
)
from src.planning.matcher import (
    contract_for_presentation,
    list_eligible_shapes,
    load_shape_registry,
    match_shape_contract,
)
from src.planning.shape import normalize_result_shape
from src.tools.spec import parse_tool_call

PLAN = {
    "query": {
        "sort": [{"name": "base_amount", "direction": "desc"}],
        "limit": 100,
        "where": [{"op": "between", "name": "business_date", "value": ["2025-01-01", "2025-12-31"]}],
        "having": [],
        "measures": ["base_amount"],
        "model_id": "58118363-b947-4c40-8edb-baf9f486c230",
        "dimensions": ["account_type"],
    }
}
COLUMNS = ["account_type", "base_amount"]
ROWS = [
    {"account_type": "CREDIT", "base_amount": "12846856.30"},
    {"account_type": "LOAN", "base_amount": "12800602.84"},
    {"account_type": "CURRENT", "base_amount": "12787368.74"},
    {"account_type": "SAVINGS", "base_amount": "12748363.31"},
    {"account_type": "WALLET", "base_amount": "12737461.58"},
]


def _call_and_roles(rows: list[dict]):
    call = parse_tool_call(json.dumps(PLAN))
    roles = _field_roles_for_query_call(call, None, result_columns=COLUMNS, result_rows=rows)
    # This fixture models a deployed additive amount, not an unknown measure.
    roles = [replace(role, is_additive=True) if role.name == "base_amount" else role for role in roles]
    limits = _shape_limits_from_config(types.SimpleNamespace(chart_max_rows=500))
    return call, roles, limits


def test_composition_presentation_on_single_category_renders_a_pie():
    call, roles, limits = _call_and_roles(ROWS)
    registry = load_shape_registry()
    eligible = list_eligible_shapes(roles, registry)
    assert any(entry.id == "composition_single_category" for entry in eligible)
    entry = next(item for item in eligible if item.id == "composition_single_category")
    contract = contract_for_presentation(entry, roles, "pie", limits)
    shaped = normalize_result_shape(
        COLUMNS, ROWS, roles, contract, limits,
        filter_where=call.where, locked_presentation="pie", decimal_columns=["base_amount"],
    )
    trace = shaped.as_trace()
    assert shaped.chart_type == "pie"
    assert trace["output_mode"] == "chart_table"
    assert "chart_request_rejected=pie" not in trace["notes"]
    assert shaped.contract.shape_id == "composition_single_category"


def test_first_match_without_a_presentation_choice_keeps_the_bar_breakdown():
    call, roles, limits = _call_and_roles(ROWS)
    contract = match_shape_contract(
        field_roles=roles,
        call=call,
        chart_type_selector="auto",
        limits=limits,
    )
    shaped = normalize_result_shape(COLUMNS, ROWS, roles, contract, limits, filter_where=call.where)
    assert shaped.chart_type == "bar"
    assert "registry_entry=single_category_breakdown" in shaped.as_trace()["notes"]


@pytest.mark.parametrize(("amounts", "decimal_columns", "blocked_by"), [
    ([100, "0042"], None, "pie_unavailable_values"),
    (["100", "42"], ["base_amount"], None),
    ([Decimal("1"), Decimal("1E-400")], None, "pie_unavailable_values"),
    ([1e308, 1e308], None, "pie_nonfinite_total"),
])
def test_pie_is_kept_only_when_every_weight_is_a_drawable_number(amounts, decimal_columns, blocked_by):
    """Text is not a weight unless the router declared it an exact decimal, and a
    weight or a total the chart scale cannot hold blocks the pie; the table keeps
    the values. Guards Bug-17337 and Bug-17344."""
    pie = blocked_by is None
    call, roles, limits = _call_and_roles(ROWS)
    entry = next(item for item in load_shape_registry() if item.id == "composition_single_category")
    contract = contract_for_presentation(entry, roles, "pie", limits)
    rows = [{"account_type": member, "base_amount": amount} for member, amount in zip(["CREDIT", "LOAN"], amounts)]
    shaped = normalize_result_shape(
        COLUMNS, rows, roles, contract, limits,
        filter_where=call.where, locked_presentation="pie", decimal_columns=decimal_columns,
    )
    rendered = _render_shaped_output(
        types.SimpleNamespace(chart_renderer="html"), shaped.chart_type, shaped.columns, shaped.rows,
        binding=shaped.contract.renderer_binding, include_table=True, decimal_columns=decimal_columns,
    )

    assert shaped.chart_type == ("pie" if pie else None)
    assert ("charts-css pie" in rendered) is pie
    pie_blocks = {
        finding.code for finding in shaped.quality_findings
        if finding.severity == "block_chart" and finding.code.startswith("pie_")
    }
    assert pie_blocks == (set() if pie else {blocked_by})
    assert [row[1] for row in shaped.rows] == amounts
