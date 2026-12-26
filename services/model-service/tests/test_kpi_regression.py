"""KPI v2 regression tests (Phase 14).

Verifies that the v2 KPI changes don't break existing functionality:
- Backward compatibility of API response schema
- ORM column presence (v1 + v2)
- Expression-only creation works without v1 fields
"""
from __future__ import annotations

import uuid

import pytest

from shared.db.models import KPI, KPISnapshot
from shared.schemas.pydantic_models import (
    KPICreate,
    KPIResponse,
    KPIUpdate,
    KPIEvaluateResponse,
    KPIValidationResponse,
    KPIBatchResponse,
    KPISnapshotResponse,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 5.2  ORM column presence
# ---------------------------------------------------------------------------

class TestORMColumnPresence:
    """Verify the KPI ORM model has both v1 and v2 columns."""

    # v1 legacy columns — must still exist for migration compatibility
    _V1_COLUMNS = [
        "value_measure_id",
        "goal_measure_id",
        "status_expression",
        "status_graphic",
        "trend_graphic",
    ]

    # v2 columns
    _V2_COLUMNS = [
        "kpi_type",
        "expression",
        "calc_agg_mode",
        "inner_agg",
        "inner_grain",
        "outer_agg",
        "at_grain",
        "non_additive_agg",
        "carry_forward",
        "target_type",
        "target_value",
        "target_measure_id",
        "target_expression",
        "target_period",
        "direction",
        "presentation_type",
        "presentation_meta",
        "trend_period",
        "trend_threshold",
        "trend_sparkline_periods",
        "format_token",
        "format_custom",
        "unit_label",
        "null_display_value",
        "indicator_type",
        "evaluation_order",
        "time_dimension_id",
        "is_deployed",
        "deployed_at",
        "snapshot_frequency",
        "snapshot_retention",
        "created_by",
    ]

    @pytest.mark.parametrize("col", _V1_COLUMNS)
    def test_v1_column_exists(self, col: str):
        assert hasattr(KPI, col), f"KPI ORM missing v1 column: {col}"

    @pytest.mark.parametrize("col", _V2_COLUMNS)
    def test_v2_column_exists(self, col: str):
        assert hasattr(KPI, col), f"KPI ORM missing v2 column: {col}"

    def test_kpi_snapshots_table_exists(self):
        assert KPISnapshot.__tablename__ == "kpi_snapshots"

    def test_kpi_snapshots_columns(self):
        expected = ["id", "kpi_id", "snapshot_at", "value", "target",
                     "status", "status_label", "trend_pct",
                     "filters_applied", "evaluation_ms", "created_at"]
        for col in expected:
            assert hasattr(KPISnapshot, col), (
                f"KPISnapshot ORM missing column: {col}"
            )


# ---------------------------------------------------------------------------
# 5.3  API response backward compatibility
# ---------------------------------------------------------------------------

class TestAPIResponseBackwardCompat:
    """Verify KPIResponse includes v1 fields as defaults."""

    def test_kpi_response_has_v1_fields(self):
        """KPIResponse schema must still include v1 fields."""
        fields = KPIResponse.model_fields
        assert "value_measure_id" in fields
        assert "goal_measure_id" in fields
        assert "status_expression" in fields
        assert "status_graphic" in fields
        assert "trend_graphic" in fields

    def test_kpi_response_v1_fields_default_none(self):
        """v1 reference fields default to None."""
        fields = KPIResponse.model_fields
        # should default to None
        for fld in ["value_measure_id", "goal_measure_id",
                     "status_expression"]:
            assert fields[fld].default is None, (
                f"{fld} should default to None, got {fields[fld].default}"
            )

    def test_kpi_response_has_v2_fields(self):
        """KPIResponse schema must include all v2 fields."""
        v2_fields = [
            "kpi_type", "expression", "calc_agg_mode", "direction",
            "target_type", "target_value", "target_expression",
            "trend_period", "trend_threshold", "trend_sparkline_periods",
            "format_token", "format_custom", "unit_label", "null_display_value",
            "indicator_type", "evaluation_order", "is_deployed",
            "snapshot_frequency", "snapshot_retention", "created_by",
        ]
        fields = KPIResponse.model_fields
        for fld in v2_fields:
            assert fld in fields, f"KPIResponse missing v2 field: {fld}"


# ---------------------------------------------------------------------------
# 5.4  KPICreate with expression only (no v1 fields)
# ---------------------------------------------------------------------------

class TestKPICreateExpressionOnly:
    """Creating a KPI with only v2 expression fields should work."""

    def test_create_with_expression_only(self):
        """KPICreate should accept expression without v1 fields."""
        payload = KPICreate(
            name="test_kpi",
            expression='measure("Revenue")',
            kpi_type="simple_measure",
            direction="higher_is_better",
        )
        assert payload.name == "test_kpi"
        assert payload.expression == 'measure("Revenue")'
        assert payload.kpi_type == "simple_measure"

    def test_create_with_all_v2_fields(self):
        """KPICreate should accept all v2 fields."""
        payload = KPICreate(
            name="full_kpi",
            expression='safe_div(measure("Revenue"), measure("Costs"))',
            kpi_type="ratio",
            direction="higher_is_better",
            target_type="static",
            target_value=1.5,
            trend_period="quarter",
            trend_threshold=0.02,
            trend_sparkline_periods=8,
            format_token="percent",
            null_display_value="--",
        )
        assert payload.kpi_type == "ratio"
        assert payload.target_type == "static"
        assert payload.target_value == 1.5
        assert payload.trend_period == "quarter"
        assert payload.format_token == "percent"

    def test_create_does_not_require_v1_fields(self):
        """v1 fields should not be required in KPICreate."""
        # This should not raise ValidationError
        payload = KPICreate(
            name="expr_only",
            expression='measure("Sales")',
        )
        # v1 fields not present on the create schema at all
        # (they are only on the ORM model and response)
        assert payload.name == "expr_only"

    def test_update_with_expression(self):
        """KPIUpdate should accept expression field."""
        payload = KPIUpdate(
            expression='safe_div(measure("A"), measure("B"))',
            kpi_type="ratio",
        )
        assert payload.expression == 'safe_div(measure("A"), measure("B"))'
        assert payload.kpi_type == "ratio"


# ---------------------------------------------------------------------------
# 5.5  Evaluate response structure
# ---------------------------------------------------------------------------

class TestEvaluateResponseStructure:
    """Verify evaluate response has all expected fields."""

    def test_evaluate_response_fields(self):
        resp = KPIEvaluateResponse(
            kpi_id=uuid.uuid4(),
            value=42.5,
            target=50.0,
            status=0,
            status_label="Near Target",
            status_color="#F57C00",
            formatted_value="$42.50",
            formatted_target="$50.00",
        )
        assert resp.value == 42.5
        assert resp.status == 0
        assert resp.status_label == "Near Target"

    def test_evaluate_response_has_trend_fields(self):
        fields = KPIEvaluateResponse.model_fields
        assert "trend" in fields
        assert "trend_label" in fields
        assert "trend_series" in fields

    def test_evaluate_response_legacy_fields(self):
        """v1 legacy fields (goal, formatted_goal) should still exist."""
        fields = KPIEvaluateResponse.model_fields
        assert "goal" in fields
        assert "formatted_goal" in fields

    def test_batch_response_structure(self):
        resp = KPIBatchResponse(
            results=[],
            evaluation_ms=15,
        )
        assert resp.evaluation_ms == 15
        assert resp.results == []

    def test_validation_response_structure(self):
        resp = KPIValidationResponse(
            valid=True,
            referenced_measures=["Revenue"],
        )
        assert resp.valid is True
        assert resp.referenced_measures == ["Revenue"]


# ---------------------------------------------------------------------------
# 5.6  Snapshot response structure
# ---------------------------------------------------------------------------

class TestSnapshotResponseStructure:
    """Verify snapshot response schema."""

    def test_snapshot_response_fields(self):
        from datetime import datetime
        resp = KPISnapshotResponse(
            id=uuid.uuid4(),
            kpi_id=uuid.uuid4(),
            snapshot_at=datetime.now(),
            value=100.0,
            target=90.0,
            status=1,
            status_label="On Track",
            evaluation_ms=5,
            created_at=datetime.now(),
        )
        assert resp.value == 100.0
        assert resp.status == 1
        assert resp.status_label == "On Track"


# ---------------------------------------------------------------------------
# Bug-6663: target_query_failed distinguishes query FAILURE from NO DATA
# ---------------------------------------------------------------------------

class TestTargetQueryFailedFlag:
    """Bug-6663 guard: EvaluationContext.target_query_failed must exist and
    default to False so callers can set it True on a target measure query
    failure, distinguishing failure from no-data (target_value=None).
    """

    def test_target_query_failed_defaults_false(self):
        from src.kpi_evaluator import EvaluationContext
        ctx = EvaluationContext(kpi_id=uuid.uuid4(), kpi_name="test")
        assert ctx.target_query_failed is False

    def test_target_query_failed_can_be_set_true(self):
        from src.kpi_evaluator import EvaluationContext
        ctx = EvaluationContext(kpi_id=uuid.uuid4(), kpi_name="test")
        ctx.target_query_failed = True
        assert ctx.target_query_failed is True
