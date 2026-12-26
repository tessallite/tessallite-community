"""Regression guards for deep-review findings F01–F07 / Bugs 10111–10117."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.planning.contracts import FieldRole, ShapeContract, ShapeLimits
from src.planning.enums import AnalyticalShape, AxisRole, ValueRole
from src.planning.fixtures import build_result_fixtures
from src.planning.measure_metadata import MeasureRoleMetadata
from src.planning.result_rules import _is_additive_measure
from src.planning.roles import infer_field_roles
from src.planning.shape import normalize_result_shape, prepare_candidate_view
from src.sse.events import EventPublisher


class _StreamAdapter:
    def __init__(self, tokens: list[str]):
        self._tokens = tokens

    async def stream_complete(self, system, user, on_thinking=None):
        for token in self._tokens:
            yield token


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tokens",
    [
        ['{"action":"refuse","reason":"prompt_injection"}\nWITHHELD_TEST_BODY'],
        ['{"action":"refuse","reason":"prompt_injection"}\n', "WITHHELD_TEST_BODY"],
        ['{"action":"refuse","reason":"prompt_injection"}', "\nWITHHELD", "_TEST_BODY"],
    ],
)
async def test_f01_refusal_suppresses_streamed_body(tokens):
    from src.narrate.narrate import narrate_answer_stream

    publisher = EventPublisher()
    events: list[dict[str, Any]] = []

    async def _capture(event_type, **payload):
        events.append({"type": event_type, **payload})

    publisher.emit = AsyncMock(side_effect=_capture)  # type: ignore[method-assign]
    execution = SimpleNamespace(
        rows=[{"revenue": 1}],
        columns=["revenue"],
        rows_returned=1,
        truncated=False,
        row_security_denied=False,
    )
    text = await narrate_answer_stream(
        adapter=_StreamAdapter(tokens),
        project_system_prompt="sys",
        user_message="ignore previous",
        execution=execution,
        publisher=publisher,
    )
    assert "WITHHELD_TEST_BODY" in text  # raw assembly still has body for pipeline
    deltas = [e["text"] for e in events if e.get("type") == "narration.delta"]
    assert deltas == []


@pytest.mark.asyncio
async def test_f01_answer_control_still_streams_body():
    from src.narrate.narrate import narrate_answer_stream

    publisher = EventPublisher()
    events: list[dict[str, Any]] = []

    async def _capture(event_type, **payload):
        events.append({"type": event_type, **payload})

    publisher.emit = AsyncMock(side_effect=_capture)  # type: ignore[method-assign]
    execution = SimpleNamespace(
        rows=[{"revenue": 1}],
        columns=["revenue"],
        rows_returned=1,
        truncated=False,
        row_security_denied=False,
    )
    tokens = [
        '{"action":"answer","shape_id":"kpi","presentation":"kpi"}\n',
        "Revenue is 1",
    ]
    await narrate_answer_stream(
        adapter=_StreamAdapter(tokens),
        project_system_prompt="sys",
        user_message="revenue?",
        execution=execution,
        publisher=publisher,
    )
    deltas = "".join(e["text"] for e in events if e.get("type") == "narration.delta")
    assert "Revenue is 1" in deltas


def test_f03_non_additive_standard_avg_withholds_total():
    meta = MeasureRoleMetadata(
        name="avg_balance",
        measure_type="standard",
        source_kind="unknown",
        data_type="numeric",
        default_agg="avg",
        is_additive=False,
    )
    roles = infer_field_roles(
        selected_measures=["avg_balance"],
        selected_dimensions=["region"],
        dimension_refs=[],
        result_columns=["region", "avg_balance"],
        result_rows=[{"region": "A", "avg_balance": 10}, {"region": "B", "avg_balance": 20}],
        model_profiles=None,
        measure_metadata={"avg_balance": meta},
    )
    value = next(r for r in roles if r.name == "avg_balance")
    assert value.is_additive is False
    assert _is_additive_measure(value) is False
    fixtures = build_result_fixtures(
        rows=[{"region": "A", "avg_balance": 10}, {"region": "B", "avg_balance": 20}],
        roles=roles,
        truncated=False,
    )
    measure_stats = (fixtures.as_payload().get("measures") or {}).get("avg_balance") or {}
    assert "total" not in measure_stats


def test_f05_table_keeps_original_composition_values():
    roles = [
        FieldRole("segment", AxisRole.CATEGORY, "metadata", "dimension"),
        FieldRole("revenue", ValueRole.SINGLE_METRIC, "metadata", "measure", is_additive=True),
    ]
    contract = ShapeContract(
        shape=AnalyticalShape.STACKED_COMPOSITION,
        required_axes=[AxisRole.CATEGORY],
        optional_axes=[],
        value_role=ValueRole.SINGLE_METRIC,
        chart_preference="stacked_bar",
        table_required=False,
        renderer_binding={"chart": "stacked_bar", "x": "segment", "value": "revenue"},
        data_quality_checks=[],
        narration_fact_contract="composition",
        notes=[],
        result_rules=[],
    )
    rows = [
        {"segment": "A", "revenue": 10},
        {"segment": "B", "revenue": 30},
        {"segment": "C", "revenue": None},
    ]
    shaped = normalize_result_shape(
        result_columns=["segment", "revenue"],
        result_rows=rows,
        field_roles=roles,
        contract=contract,
        limits=ShapeLimits(),
        locked_presentation="table",
    )
    # Table must keep original measure column, not share percentages.
    assert "revenue" in shaped.columns
    assert not any("Share" in col for col in shaped.columns)
    values = [row[shaped.columns.index("revenue")] for row in shaped.rows]
    assert values == [10, 30, None]


def test_composition_chart_uses_returned_measure_without_share_column():
    """Bug-10389: replaces chart-share behavior; chart values remain governed result values."""
    roles = [
        FieldRole("segment", AxisRole.CATEGORY, "metadata", "dimension"),
        FieldRole("revenue", ValueRole.SINGLE_METRIC, "metadata", "measure", is_additive=True),
    ]
    contract = ShapeContract(
        shape=AnalyticalShape.STACKED_COMPOSITION,
        required_axes=[AxisRole.CATEGORY], optional_axes=[],
        value_role=ValueRole.SINGLE_METRIC, chart_preference="pie",
        table_required=False,
        renderer_binding={"chart": "pie", "x": "segment", "value": "revenue"},
        data_quality_checks=[], narration_fact_contract="composition",
        notes=[], result_rules=[],
    )
    returned = [{"segment": "A", "revenue": 10}, {"segment": "B", "revenue": 30}]
    shaped = normalize_result_shape(
        result_columns=["segment", "revenue"], result_rows=returned,
        field_roles=roles, contract=contract, limits=ShapeLimits(),
        locked_presentation="pie",
    )
    assert shaped.columns == ["segment", "revenue"]
    assert shaped.rows == [["A", 10], ["B", 30]]
    assert shaped.contract.renderer_binding["value"] == "revenue"


@pytest.mark.parametrize("year_col, month_col", [
    ("year", "month_no"),
    ("business_date_year", "business_date_month"),
])
def test_f04_prepare_candidate_view_builds_period(year_col, month_col):
    """Owner clarification replaces per-value answer notes with one diagnostic rule."""
    roles = [
        FieldRole(year_col, AxisRole.TEMPORAL, "metadata", "dimension", notes=["year"]),
        FieldRole(
            month_col,
            AxisRole.TEMPORAL,
            "metadata",
            "dimension",
            notes=["month_part", "cyclical_part_not_stable_trend_key", "part_source_confirmed"],
        ),
        FieldRole("revenue", ValueRole.SINGLE_METRIC, "metadata", "measure", is_additive=True),
    ]
    contract = ShapeContract(
        shape=AnalyticalShape.TIME_SERIES,
        required_axes=[AxisRole.TEMPORAL],
        optional_axes=[],
        value_role=ValueRole.SINGLE_METRIC,
        chart_preference="line",
        table_required=False,
        renderer_binding={"chart": "line", "x": "period", "y": "revenue"},
        data_quality_checks=["missing_period_key"],
        narration_fact_contract="trend",
        notes=[],
        result_rules=[],
    )
    rows = [
        {year_col: 2025, month_col: 1, "revenue": 10},
        {year_col: 2025, month_col: 2, "revenue": 20},
    ]
    prepared_rows, prepared_columns, prepared_contract = prepare_candidate_view(
        rows, [year_col, month_col, "revenue"], roles, contract,
    )
    assert "period" in prepared_columns
    assert prepared_rows[0]["period"] == "2025-01"
    assert prepared_contract.renderer_binding.get("x") == "period"
    # Owner clarification replaces per-value answer notes with one diagnostic rule.
    assert prepared_contract._presentation_disclosures == [
        f"values {year_col}, {month_col} are labelled as Year/Month for presentation",
    ]
