"""Logical KPI member metadata derived from an already admitted definition."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from shared.semantic.kpi_expression import (
    FunctionCall,
    KPIExpressionError,
    StringLiteral,
    extract_measure_names,
    parse_kpi_expression,
)
from shared.semantic.measure_numeric_type import NumericMemberType


class KPINativeMetadata(BaseModel):
    value_measure_id: UUID | str | None = None
    value_measure_name: str | None = None
    value_governed: bool = False
    value_data_type: NumericMemberType = "number"
    goal_measure_id: UUID | str | None = None
    goal_measure_name: str | None = None
    goal_governed: bool = False
    goal_data_type: NumericMemberType = "number"
    status_kind: Literal["governed", "literal", "unsupported"] = "governed"
    status_value: int | None = None
    has_bands: bool = False


def single_kpi_measure_name(expression: str | None) -> str | None:
    if not expression:
        return None
    try:
        node = parse_kpi_expression(expression)
    except KPIExpressionError:
        return None
    if isinstance(node, FunctionCall) and node.name == "measure" and len(node.args) == 1:
        reference = node.args[0]
        if isinstance(reference, StringLiteral):
            return reference.value
    return None


def scoped_kpi_value_measure_name(expression: str | None) -> str | None:
    names = extract_measure_names(expression) if expression else ()
    return names[0] if len(names) == 1 else None


def native_kpi_metadata(
    kpi: dict, *, value_data_type: NumericMemberType = "number",
    goal_data_type: NumericMemberType = "number", period_value: bool = False,
) -> KPINativeMetadata:
    """Describe executable members without transporting the authored expressions."""
    scoped = (
        period_value or bool(kpi.get("business_definition"))
        or kpi.get("kpi_type") == "composite"
        or (kpi.get("calc_agg_mode") or "automatic") != "automatic"
        or any(kpi.get(field) for field in (
            "inner_agg", "inner_grain", "outer_agg", "at_grain", "non_additive_agg", "carry_forward",
        ))
    )
    value_expression = kpi.get("expression")
    value_name = (
        scoped_kpi_value_measure_name(value_expression) if scoped
        else single_kpi_measure_name(value_expression)
    )

    target_type = kpi.get("target_type")
    target_expression = kpi.get("target_expression")
    target_id = kpi.get("target_measure_id")
    goal_id = goal_name = None
    goal_governed = bool(
        (target_type == "expression" and target_expression)
        or (target_type == "prior_period" and (target_expression or value_expression))
    )
    if target_type == "measure":
        goal_id = target_id
        goal_name = single_kpi_measure_name(target_expression)
        if target_expression and not goal_name:
            goal_governed = True
    elif target_type not in {"static", "expression", "prior_period"}:
        goal_id = kpi.get("goal_measure_id")

    status = str(kpi.get("status_expression") or "").strip()
    literal = int(status) if status in {"-1", "0", "1"} else None
    return KPINativeMetadata(
        value_measure_id=None if value_expression else kpi.get("value_measure_id"),
        value_measure_name=value_name,
        value_governed=scoped,
        value_data_type=value_data_type,
        goal_measure_id=goal_id,
        goal_measure_name=goal_name,
        goal_governed=goal_governed,
        goal_data_type=goal_data_type,
        status_kind="literal" if literal is not None else "unsupported" if status else "governed",
        status_value=literal,
        has_bands=bool((kpi.get("presentation_meta") or {}).get("bands")),
    )
