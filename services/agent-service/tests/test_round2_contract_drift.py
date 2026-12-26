"""Round-2 contract guards for empty match, fixtures, AI review, charts, numbers."""
from __future__ import annotations

import copy
from pathlib import Path

import pytest

from src.judge.judge import _find_format_equivalents
from src.planning.contracts import FieldRole
from src.planning.enums import AnalyticalShape, AxisRole, ValueRole
from src.planning.fixtures import build_result_fixtures
from src.planning.matcher import (
    ShapeRegistryEntry,
    _entry_matches,
    list_eligible_shapes,
    load_default_registry_document,
    load_shape_registry,
)
from src.planning.shape_registry_schema import (
    SHAPE_CHARTS,
    RegistryValidationError,
    validate_registry_document,
)


def _role(name, role, **kwargs):
    defaults = {"confidence": "metadata", "source": "dimension"}
    defaults.update(kwargs)
    return FieldRole(name=name, role=role, **defaults)


def test_empty_match_never_runtime_eligible():
    roles = [
        _role("region", AxisRole.CATEGORY),
        _role("revenue", ValueRole.SINGLE_METRIC, source="measure", is_additive=True),
    ]
    eligible_ids = {entry.id for entry in list_eligible_shapes(roles)}
    assert "detail_representable_table" not in eligible_ids


def test_empty_match_entry_does_not_match_any_counts():
    entry = ShapeRegistryEntry(
        id="planner_only",
        family="matrix_detail_distribution",
        shape=AnalyticalShape.DETAIL_TABLE,
        match={},
        required_constraints=[],
        renderer_binding={},
        data_quality_checks=[],
        fallback="table",
        narration_fact_contract="detail_table",
    )
    assert _entry_matches(entry, {"axes": 0, "temporal": 0, "categories": 0, "values": 0}) is False
    assert _entry_matches(entry, {"axes": 1, "temporal": 0, "categories": 1, "values": 1}) is False


def test_runtime_shapes_have_narrator_descriptions():
    for entry in load_shape_registry():
        if entry.family in {"guards", "review_table_coverage"}:
            continue
        assert entry.description, f"{entry.id} missing description"


def test_shape_validation_prompt_rejects_intent_matcher_language():
    prompt = (
        Path(__file__).resolve().parents[1]
        / "config"
        / "shape_validation_prompt.txt"
    ).read_text(encoding="utf-8").lower()
    forbidden = (
        "intent-specific",
        "shape hint",
        "detects ranking/composition",
        "optional intent",
        "match has an intent",
    )
    for phrase in forbidden:
        assert phrase not in prompt, phrase
    assert "narrator chooses" in prompt
    assert "empty match never" in prompt


def test_project_cannot_add_guard_family_entry():
    builtin = load_default_registry_document()
    doc = copy.deepcopy(builtin)
    doc["families"]["guards"].append({
        "id": "project_sneaky_guard",
        "shape": "unsupported",
        "match": {"values": 0},
        "renderer_binding": {},
        "required_constraints": [],
        "data_quality_checks": [],
        "fallback": "table",
        "narration_fact_contract": "unsupported",
    })
    with pytest.raises(RegistryValidationError, match="guards family"):
        validate_registry_document(doc, builtin)


def test_fixtures_populate_missing_periods_series_and_findings():
    roles = [
        _role("month", AxisRole.TEMPORAL),
        _role("region", AxisRole.SERIES),
        _role("revenue", ValueRole.SINGLE_METRIC, source="measure", is_additive=True),
    ]
    rows = [
        {"month": "2026-01", "region": "EU", "revenue": 10},
        {"month": "2026-03", "region": "EU", "revenue": 12},
        {"month": "2026-01", "region": "US", "revenue": 8},
    ]
    fixtures = build_result_fixtures(
        rows=rows,
        roles=roles,
        measure_formats={"revenue": "currency"},
    )
    assert fixtures.missing_periods
    assert fixtures.missing_periods[0]["missing"] == ["2026-02"]
    assert fixtures.series is not None
    assert fixtures.series["even_coverage"] is False
    assert fixtures.measures["revenue"]["display_format"] == "currency"
    codes = {item["code"] for item in fixtures.safeguard_findings}
    assert "missing_monthly_periods" in codes
    assert "uneven_series_coverage" in codes


def test_observed_range_uses_month_name_order_not_lexicographic():
    roles = [_role("month", AxisRole.TEMPORAL)]
    rows = [{"month": "September"}, {"month": "April"}, {"month": "June"}]
    fixtures = build_result_fixtures(rows=rows, roles=roles)
    assert fixtures.observed_range["month"]["first"] == "April"
    assert fixtures.observed_range["month"]["last"] == "September"


def test_frontend_backend_distribution_chart_parity():
    # Keep in sync with frontend shapesForm.ts CHART_CHOICES.distribution
    frontend_distribution = ["bar"]
    assert set(frontend_distribution) == set(SHAPE_CHARTS["distribution"])


@pytest.mark.parametrize(
    "display,returned",
    [
        ("-25", -25),
        ("1234", 1234),
        ("1,234", 1234),
        ("1234.56", "1234.56"),
        ("1.2M", 1200000),
        ("-1.2M", -1200000),
    ],
)
def test_judge_verifies_value_preserving_numeric_formats(display, returned):
    assert _find_format_equivalents(
        f"Revenue was {display}.", [{"revenue": returned}], decimal_columns=["revenue"],
    ) == [display]


def test_judge_verifies_multiple_formats_in_answer_order():
    rows = [{"revenue": 1200000}, {"revenue": 1234}, {"revenue": -25}]
    result = _find_format_equivalents("Revenue was -25 then 1234 and 1.2M overall.", rows)
    assert result == ["-25", "1234", "1.2M"]
