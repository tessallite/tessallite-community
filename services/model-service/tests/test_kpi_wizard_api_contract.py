"""Contract tests: KPI wizard-offered values accepted by API schema.

Bug-7236: every aggregation mode offered by the wizard must be accepted by
the API schema (KPICreate/KPIUpdate).
Bug-7237: every target type offered by the wizard (including "none") must
be accepted by the API schema.
Bug-14774 / Bug-14590: the builder preview accepts exactly what the save
accepts, and neither the update nor the preview accepts a field it does not
declare; publication changes only through its own routes.

These tests verify producer/consumer alignment between the frontend wizard
picker values and the backend Pydantic validators, preventing regressions
where the enum is narrowed without updating the wizard (or vice versa).
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from shared.schemas.domains.governance_advanced import KPIAdhocRequest, KPICreate, KPIUpdate

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Canonical wizard-offered values (match frontend types_domains/kpis.ts and
# wizard component MenuItems exactly)
# ---------------------------------------------------------------------------

WIZARD_CALC_AGG_MODES = [
    "automatic",
    "aggregate_first",
    "row_first",
    "aggregate_of_aggregate",
    "pre_aggregated",
]

WIZARD_TARGET_TYPES = [
    "none",
    "static",
    "measure",
    "prior_period",
    "expression",
]


# ---------------------------------------------------------------------------
# Bug-7236: aggregation mode acceptance
# ---------------------------------------------------------------------------

class TestCalcAggModeContract:
    """Every calc_agg_mode the wizard offers must be accepted by KPICreate
    and KPIUpdate without raising a ValidationError."""

    @pytest.mark.parametrize("mode", WIZARD_CALC_AGG_MODES)
    def test_create_accepts_wizard_agg_mode(self, mode: str):
        payload = KPICreate(name="contract_test", calc_agg_mode=mode)
        assert payload.calc_agg_mode == mode

    @pytest.mark.parametrize("mode", WIZARD_CALC_AGG_MODES)
    def test_update_accepts_wizard_agg_mode(self, mode: str):
        payload = KPIUpdate(calc_agg_mode=mode)
        assert payload.calc_agg_mode == mode

    def test_invalid_agg_mode_rejected(self):
        with pytest.raises(ValidationError, match="calc_agg_mode"):
            KPICreate(name="contract_test", calc_agg_mode="nonexistent_mode")

    def test_invalid_agg_mode_rejected_on_update(self):
        with pytest.raises(ValidationError, match="calc_agg_mode"):
            KPIUpdate(calc_agg_mode="nonexistent_mode")


@pytest.mark.parametrize("schema, payload", [
    (KPICreate, {"name": "Closing balance"}),
    (KPIUpdate, {}),
    (KPIAdhocRequest, {}),
])
@pytest.mark.parametrize("field", ["inner_agg", "outer_agg"])
def test_reduction_fields_refuse_expressions_and_accept_supported_aggregations(schema, payload, field):
    with pytest.raises(ValidationError, match=field):
        schema(**payload, **{field: "sum(1) + count"})
    assert getattr(schema(**payload, **{field: "COUNT_DISTINCT"}), field) == "count_distinct"


# ---------------------------------------------------------------------------
# Bug-7237: target type acceptance
# ---------------------------------------------------------------------------

class TestTargetTypeContract:
    """Every target_type the wizard offers must be accepted by KPICreate
    and KPIUpdate.  The string "none" must be normalised to None (SQL NULL)."""

    @pytest.mark.parametrize("tt", WIZARD_TARGET_TYPES)
    def test_create_accepts_wizard_target_type(self, tt: str):
        payload = KPICreate(name="contract_test", target_type=tt)
        # "none" should be normalised to None, others kept as-is.
        if tt == "none":
            assert payload.target_type is None
        else:
            assert payload.target_type == tt

    @pytest.mark.parametrize("tt", WIZARD_TARGET_TYPES)
    def test_update_accepts_wizard_target_type(self, tt: str):
        payload = KPIUpdate(target_type=tt)
        if tt == "none":
            assert payload.target_type is None
        else:
            assert payload.target_type == tt

    def test_null_target_type_accepted(self):
        """Omitting target_type (None) is valid — equivalent to no target."""
        payload = KPICreate(name="contract_test", target_type=None)
        assert payload.target_type is None

    def test_invalid_target_type_rejected(self):
        with pytest.raises(ValidationError, match="target_type"):
            KPICreate(name="contract_test", target_type="nonexistent_type")


# ---------------------------------------------------------------------------
# Preview and update accept exactly what the save accepts
# ---------------------------------------------------------------------------

class TestPreviewAndUpdateMatchTheSave:

    @pytest.mark.parametrize("mode", WIZARD_CALC_AGG_MODES)
    def test_preview_accepts_wizard_agg_mode(self, mode: str):
        assert KPIAdhocRequest(expression="literal(1)", calc_agg_mode=mode).calc_agg_mode == mode

    @pytest.mark.parametrize("field,value", [
        ("calc_agg_mode", "nonexistent_mode"),
        ("direction", "sideways"),
        ("presentation_meta", {"evaluation_type": "nonexistent_type"}),
    ])
    def test_preview_refuses_a_value_the_save_refuses(self, field: str, value):
        with pytest.raises(ValidationError):
            KPICreate(name="contract_test", **{field: value})
        with pytest.raises(ValidationError):
            KPIAdhocRequest(expression="literal(1)", **{field: value})

    @pytest.mark.parametrize("peer,valid", [
        (None, False), ("", False), ("   ", False), (7, False), ("region", True),
    ])
    def test_preview_needs_the_percentile_peer_dimension_the_save_needs(self, peer, valid: bool):
        """Top-level and nested edit previews apply the save's peer-dimension rule."""
        meta = {"evaluation_type": "percentile_rank"}
        if peer is not None:
            meta["peer_dimension"] = peer
        edit = {"kpi_id": "00000000-0000-0000-0000-000000000001", "changes": {"presentation_meta": meta}}
        for payload in (
            {"expression": "literal(1)", "presentation_meta": meta},
            {"expression": "literal(1)", "edit": edit},
        ):
            if valid:
                KPIAdhocRequest.model_validate(payload)
            else:
                with pytest.raises(ValidationError, match="peer_dimension"):
                    KPIAdhocRequest.model_validate(payload)

    @pytest.mark.parametrize("payload", [
        {"is_deployed": True},
        {"nmae": "misspelt"},
    ])
    def test_update_refuses_an_undeclared_field(self, payload: dict):
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            KPIUpdate.model_validate(payload)

    @pytest.mark.parametrize("payload", [
        {"expression": "literal(1)", "expresion": "literal(2)"},
        {"edit": {"kpi_id": "00000000-0000-0000-0000-000000000001", "changes": {"is_deployed": True}}},
    ])
    def test_preview_refuses_an_undeclared_field(self, payload: dict):
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            KPIAdhocRequest.model_validate(payload)
