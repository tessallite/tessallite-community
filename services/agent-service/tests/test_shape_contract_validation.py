"""Plan completeness lives in the planner prompt, not Python wording checks."""
from __future__ import annotations

import src.planning.validation as validation
from src.planning.measure_metadata import MeasureRoleMetadata
from src.planning.roles import infer_field_roles
from src.prompt.assembler import _TASK_PREAMBLE
from src.tools.expressions import normalize_dimensions


def test_wording_shape_validation_and_repairs_are_gone():
    assert not hasattr(validation, "validate_shape_contract_before_execution")
    assert not hasattr(validation, "apply_shape_contract_repairs")
    assert not hasattr(validation, "_repair_ranking_shape")
    assert not hasattr(validation, "_repair_cyclical_trend_axis")


def test_planner_prompt_carries_the_deleted_plan_rules():
    text = _TASK_PREAMBLE
    assert "PLAN COMPLETENESS" in text
    assert "MUST include sort on the ranking measure and a limit" in text
    assert "A trend MUST include a date/time dimension" in text
    assert "evaluate_kpi is only for a named KPI" in text
    assert "never preview_named_set" in text


def test_semi_additive_measure_is_still_marked_non_additive_from_metadata():
    metadata = MeasureRoleMetadata(
        name="account_balance",
        default_agg="sum",
        is_additive=True,
        semi_additive_behavior="last_non_empty",
    )
    roles = infer_field_roles(
        selected_measures=["account_balance"],
        selected_dimensions=["region"],
        dimension_refs=normalize_dimensions(["region"]),
        result_columns=["region", "account_balance"],
        result_rows=[{"region": "EU", "account_balance": 90}],
        model_profiles={},
        measure_metadata={"account_balance": metadata},
    )
    assert "semi_additive_treated_non_additive" in next(
        role for role in roles if role.name == "account_balance"
    ).notes
