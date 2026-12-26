"""Round-3 P1-C: temporal fixture ordering and grain handling."""
from __future__ import annotations

from src.planning.contracts import FieldRole
from src.planning.enums import AxisRole, ValueRole
from src.planning.fixtures import build_result_fixtures


def test_daily_observed_range_is_chronological_not_input_order():
    roles = [
        FieldRole(name="d", role=AxisRole.TEMPORAL, confidence="metadata", source="dimension"),
        FieldRole(
            name="amount",
            role=ValueRole.SINGLE_METRIC,
            confidence="metadata",
            source="measure",
            is_additive=True,
        ),
    ]
    rows = [
        {"d": "2026-01-31", "amount": 3},
        {"d": "2026-01-01", "amount": 1},
        {"d": "2026-01-15", "amount": 2},
    ]
    fixtures = build_result_fixtures(rows=rows, roles=roles, plan=None)
    assert fixtures.observed_range["d"] == {
        "first": "2026-01-01",
        "last": "2026-01-31",
    }


def test_daily_axis_does_not_emit_missing_monthly_periods():
    roles = [
        FieldRole(name="d", role=AxisRole.TEMPORAL, confidence="metadata", source="dimension"),
        FieldRole(
            name="amount",
            role=ValueRole.SINGLE_METRIC,
            confidence="metadata",
            source="measure",
            is_additive=True,
        ),
    ]
    rows = [
        {"d": "2026-01-01", "amount": 1},
        {"d": "2026-01-03", "amount": 2},
    ]
    fixtures = build_result_fixtures(rows=rows, roles=roles, plan=None)
    gap, = fixtures.missing_periods
    assert gap["code"] == "missing_daily_periods"
    assert gap["missing_count"] == 1
    warning = next(item for item in fixtures.safeguard_findings if item["code"] == gap["code"])
    assert "daily" in warning["message"] and "monthly" not in warning["message"]
