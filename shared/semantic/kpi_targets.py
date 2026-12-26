"""Interpret authored and saved KPI targets by their selected target type."""
from __future__ import annotations

from shared.semantic.kpi_expression import (
    FunctionCall,
    KPIExpressionError,
    StringLiteral,
    VALID_GRAINS,
    parse_kpi_expression,
)
from shared.semantic.kpi_formatter import serialize_kpi_number


_KPI_TARGET_INPUTS = {
    "static": {"value": "target_value"},
    "measure": {"measure_id": "target_measure_id", "expression": "target_expression"},
    "expression": {"expression": "target_expression"},
    "prior_period": {"expression": "target_expression", "period": "target_period"},
}
KPI_TARGET_FIELDS = ("target_type", "target_value", "target_measure_id", "target_expression", "target_period")


def normalize_kpi_target(data: dict, *, replaces_business_definition: bool = False) -> None:
    if replaces_business_definition:
        # The compiled definition supplies defaults for its own target. Any
        # remaining omissions clear fields belonging to the previous target.
        for field in KPI_TARGET_FIELDS:
            data.setdefault(field, None)
    if "target_type" not in data:
        return
    kind = data["target_type"]
    if kind is not None and not isinstance(kind, str):
        return  # Snapshot field validation owns malformed type errors.
    if kind == "none":
        kind = data["target_type"] = None
    active = _KPI_TARGET_INPUTS.get(kind, {}).values()
    for field in KPI_TARGET_FIELDS[1:]:
        if field not in active:
            data[field] = None


def _edit_prior_period_grain(expression: str | None, period: str | None) -> str | None:
    """Change the outer period of an authored prior_period call."""
    if not isinstance(expression, str) or not expression or period not in VALID_GRAINS:
        return expression
    try:
        call = parse_kpi_expression(expression)
    except KPIExpressionError:
        return expression  # Expression validation owns syntax errors.
    if isinstance(call, FunctionCall) and call.name == "prior_period" and len(call.args) == 2:
        grain = call.args[1]
        if isinstance(grain, StringLiteral) and grain.value != period:
            return f'{expression[:grain.pos_start]}"{period}"{expression[grain.pos_end:]}'
    # An arbitrary explicit expression defines its own time semantics.
    return expression


def sync_business_target(
    definition: dict | None, fields: dict, *, editing: bool = False,
) -> dict | None:
    """Overlay authoritative target fields on the guided definition before compilation."""
    if not definition or not any(field in fields for field in KPI_TARGET_FIELDS):
        return definition

    previous = definition.get("target")
    previous = previous if isinstance(previous, dict) else {}
    kind = fields.get("target_type", previous.get("type"))
    if kind is not None and not isinstance(kind, str):
        return definition  # The guided validator reports the malformed type.
    if kind in (None, "none"):
        if "target_type" not in fields:
            return definition
        synced = dict(definition)
        synced.pop("target", None)
        return synced

    if kind != previous.get("type"):
        previous = {}
    target = {"type": kind}
    for key, field in _KPI_TARGET_INPUTS.get(kind, {}).items():
        value = fields.get(field, previous.get(key))
        # A replacement expression can explicitly unbind a measure target.
        if key == "measure_id" and value is None and not fields.get("target_expression", previous.get("expression")):
            value = previous.get(key)
        if value is None:
            continue
        if key == "measure_id":
            value = str(value)
        elif key == "value" and not isinstance(value, str):
            value = serialize_kpi_number(value)
        target[key] = value
    if kind == "measure" and target.get("measure_id"):
        measure_changed = target["measure_id"] != previous.get("measure_id")
        if measure_changed and "target_expression" not in fields:
            target.pop("expression", None)
    elif editing and kind == "prior_period" and "expression" in target:
        if target.get("period") != previous.get("period") and "target_expression" not in fields:
            target["expression"] = _edit_prior_period_grain(target["expression"], target.get("period"))

    synced = dict(definition)
    synced["target"] = target
    return synced


def normalize_saved_kpi_target(data: dict) -> None:
    """Interpret saved scalar fields by target type, including legacy guided copies."""
    for field in KPI_TARGET_FIELDS:
        data.setdefault(field, None)
    normalize_kpi_target(data)
    definition = data.get("business_definition")
    if data.get("target_type") not in (None, "static") or not isinstance(definition, dict):
        return
    if "target" in definition:
        definition = sync_business_target(definition, data)
    compiled = definition.get("_compiled")
    if isinstance(compiled, dict) and "target_expression" in compiled:
        definition = {
            **definition,
            "_compiled": {key: value for key, value in compiled.items() if key != "target_expression"},
        }
    data["business_definition"] = definition


def _id_str(value: object) -> str | None:
    return None if value is None else str(value)


def normalize_kpi_target_update(current: dict, updates: dict, *, editing: bool = True) -> None:
    """Normalize a partial target patch against the complete effective target."""
    saved = {field: current.get(field) for field in KPI_TARGET_FIELDS}
    normalize_kpi_target(saved)
    effective = {
        **saved,
        **{field: updates[field] for field in KPI_TARGET_FIELDS if field in updates},
    }
    new_kind = None if effective["target_type"] == "none" else effective["target_type"]
    if "target_type" in updates and new_kind != saved["target_type"]:
        for field in KPI_TARGET_FIELDS[1:]:
            if field not in updates:
                effective[field] = None
    elif new_kind == "measure":
        measure_changed = (
            effective["target_measure_id"] is not None
            and _id_str(effective["target_measure_id"]) != _id_str(saved["target_measure_id"])
        )
        expression_changed = (
            bool(effective["target_expression"])
            and effective["target_expression"] != saved["target_expression"]
        )
        if measure_changed and "target_expression" not in updates:
            effective["target_expression"] = None
        if expression_changed and "target_measure_id" not in updates:
            effective["target_measure_id"] = None
    elif editing and new_kind == "prior_period":
        period_changed = effective["target_period"] != saved["target_period"]
        if period_changed and "target_expression" not in updates:
            effective["target_expression"] = _edit_prior_period_grain(
                saved["target_expression"], effective["target_period"],
            )
    normalize_kpi_target(effective)
    for field in KPI_TARGET_FIELDS:
        if field in updates or effective[field] != current.get(field):
            updates[field] = effective[field]


def saved_target_expression(target_type: str | None, expression: str | None) -> str | None:
    """Return the saved expression only for target types that evaluate it."""
    if isinstance(target_type, str) and "expression" in _KPI_TARGET_INPUTS.get(target_type, {}):
        return expression
    return None
