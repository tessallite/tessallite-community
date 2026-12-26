"""Result fixtures: nulls, additive totals, canonical rows."""
from __future__ import annotations

from src.planning.contracts import FieldRole
from src.planning.enums import AxisRole, ValueRole
from src.planning.fixtures import build_result_fixtures


def test_two_row_additive_result_has_no_derived_totals_or_shares():
    """Bug-10362: replaces additive-total expectations because only returned values are narrated."""
    roles = [
        FieldRole(name="city", role=AxisRole.CATEGORY, confidence="metadata", source="dimension"),
        FieldRole(
            name="amount",
            role=ValueRole.SINGLE_METRIC,
            confidence="metadata",
            source="measure",
            is_additive=True,
        ),
        FieldRole(
            name="rate",
            role=ValueRole.SINGLE_METRIC,
            confidence="metadata",
            source="measure",
            notes=["calculated_measure_treated_non_additive"],
            is_additive=False,
        ),
    ]
    rows = [
        {"city": "London", "amount": 10, "rate": 0.2},
        {"city": "Paris", "amount": 5, "rate": 0.3},
    ]
    fixtures = build_result_fixtures(rows=rows, roles=roles)
    assert fixtures.row_count == 2
    assert fixtures.measures["amount"]["null_count"] == 0
    assert fixtures.measures["amount"]["minimum"] == 5
    assert fixtures.measures["amount"]["maximum"] == 10
    assert "total" not in fixtures.measures["amount"]
    assert "share_of_total" not in fixtures.measures["amount"]
    assert "adds_up_to_whole" not in fixtures.as_payload()
    assert fixtures.first_row["city"] == "London"
    assert fixtures.last_row["city"] == "Paris"


def test_null_cells_are_counted_without_becoming_zero():
    """Preserves the null-cell guard after removing derived totals (Bug-10362)."""
    role = FieldRole(name="amount", role=ValueRole.SINGLE_METRIC, confidence="metadata", source="measure")
    fixtures = build_result_fixtures(rows=[{"amount": None}, {"amount": 5}], roles=[role])
    assert fixtures.measures["amount"]["null_count"] == 1
    assert fixtures.measures["amount"]["minimum"] == 5
