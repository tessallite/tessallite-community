"""Round-3 P1-B: non-additive measures must not stay pie/composition eligible."""
from __future__ import annotations

from src.planning.contracts import FieldRole, ShapeContract, ShapeLimits
from src.planning.enums import AnalyticalShape, AxisRole, ValueRole
from src.planning.quality import evaluate_shape_data_quality


def _contract(shape, binding, checks, axes=None):
    return ShapeContract(
        shape=shape,
        required_axes=axes or [],
        optional_axes=[],
        value_role=ValueRole.SINGLE_METRIC,
        chart_preference=binding.get("chart"),
        table_required=False,
        renderer_binding={k: v for k, v in binding.items() if k != "chart"},
        data_quality_checks=checks,
        narration_fact_contract=shape.value,
    )


def test_pie_suitable_blocks_non_additive_measure_roles():
    contract = _contract(
        AnalyticalShape.STACKED_COMPOSITION,
        {"chart": "pie", "segment": "region", "value": "avg_tx"},
        ["pie_suitable"],
        [AxisRole.CATEGORY],
    )
    roles = [
        FieldRole(name="region", role=AxisRole.CATEGORY, confidence="metadata", source="dimension"),
        FieldRole(
            name="avg_tx",
            role=ValueRole.SINGLE_METRIC,
            confidence="metadata",
            source="measure",
            is_additive=False,
        ),
    ]
    findings = evaluate_shape_data_quality(
        contract=contract,
        columns=["region", "avg_tx"],
        rows=[
            {"region": "London", "avg_tx": 120},
            {"region": "Paris", "avg_tx": 100},
        ],
        limits=ShapeLimits(),
        roles=roles,
    )
    assert any(f.code == "non_additive_composition" for f in findings)
    assert any(f.severity == "block_chart" for f in findings)


def test_additive_values_check_evaluates_is_additive():
    contract = _contract(
        AnalyticalShape.MATRIX,
        {"value": "avg_tx"},
        ["matrix_size", "additive_values"],
        [AxisRole.CATEGORY, AxisRole.CATEGORY],
    )
    roles = [
        FieldRole(
            name="avg_tx",
            role=ValueRole.SINGLE_METRIC,
            confidence="metadata",
            source="measure",
            is_additive=False,
        ),
    ]
    findings = evaluate_shape_data_quality(
        contract=contract,
        columns=["avg_tx"],
        rows=[{"avg_tx": 10}],
        limits=ShapeLimits(),
        roles=roles,
    )
    assert any(f.code == "additive_values_failed" for f in findings)
