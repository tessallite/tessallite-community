"""KPI CRUD helper functions — pure logic, no router calls.

Extracted from kpis.py (Bug-7219) to reduce the monolith's responsibility
count. Contains governance guards, snapshot serialisation,
and presentation coercion logic that is called by CRUD route handlers.

All public symbols are re-exported from kpis.py so existing imports
continue to work.
"""
from __future__ import annotations

import copy
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select

from shared.db.models import KPI, Dimension
from shared.semantic.kpi_dependency import extract_kpi_references, kpi_reference_literal, rename_kpi_reference
from shared.semantic.kpi_expression import KPIExpressionError
from shared.semantic.kpi_formatter import serialize_kpi_number
from shared.semantic.kpi_targets import saved_target_expression
from src.auth.rbac import caller_has_role
from src.kpi_threshold import get_preset_bands, serialize_bands


# ---------------------------------------------------------------------------
# Presentation metadata
# ---------------------------------------------------------------------------

_CLOSER_RATIO_BANDS = serialize_bands(get_preset_bands("centred"))


def _coerce_closer_absolute(data: dict) -> None:
    """Coerce closer_is_better + absolute_value to percentage_of_target.

    One-sided absolute bands cannot express two-sided closeness, so
    closer KPIs must always use percentage_of_target evaluation.
    Both the type AND the bands must be converted -- flipping the type
    alone leaves target-scaled bands that mis-match the ratio evaluation.
    """
    if data.get("direction") != "closer_is_better":
        return
    pm = data.get("presentation_meta")
    if not pm or not isinstance(pm, dict):
        return
    if pm.get("evaluation_type") == "absolute_value":
        pm["evaluation_type"] = "percentage_of_target"
        pm["bands"] = [dict(b) for b in _CLOSER_RATIO_BANDS] if pm.get("bands") else []


# ---------------------------------------------------------------------------
# Governance guards
# ---------------------------------------------------------------------------

# Fields that constitute the KPI's "definition" for versioning and
# certification-status reset purposes.
_DEFINITION_FIELDS = {
    "name", "display_name", "description", "display_folder",
    # v2 expression
    "kpi_type", "expression", "calc_agg_mode",
    "inner_agg", "inner_grain", "outer_agg",
    "business_definition",
    # Semi-additive
    "at_grain", "non_additive_agg", "carry_forward",
    # Target
    "target_type", "target_value", "target_measure_id",
    "target_expression", "target_period",
    # Direction and thresholds
    "direction", "presentation_type", "presentation_meta",
    # Trend
    "trend_period", "trend_threshold", "trend_sparkline_periods",
    # Formatting
    "format_token", "format_custom", "unit_label", "null_display_value",
    # Hierarchy
    "weight", "parent_kpi_id", "indicator_type",
    # Time dimension
    "time_dimension_id",
    # Snapshots
    "snapshot_frequency", "snapshot_retention",
    "status_graphic", "trend_graphic",
}

# Bug-6264: the certification lifecycle is a controlled enum, mirroring the
# frontend CertificationStatus type. A free string persisted here can render
# arbitrary markers in the BI catalogue.
_ALLOWED_CERTIFICATION_STATUSES = ("draft", "shared", "certified", "deprecated")
# Statuses that confer a "trusted/certified" signal in downstream BI clients
# (the XMLA catalogue renders "shared" as a [Certified] marker) and therefore
# require admin authority to set.
_PRIVILEGED_CERTIFICATION_STATUSES = ("certified", "deprecated", "shared")


async def _enforce_kpi_create_certification_guard(
    data: dict,
    current_user,
    *,
    db,
    project_id: UUID,
    model_id: UUID,
) -> None:
    """Keep KPI creation from minting privileged governance statuses.

    Bug-6264: born-certified/shared/deprecated is an admin-only exception —
    ordinary certification flows through the dedicated /certify endpoint. An
    effective modeler may create DRAFT KPIs and certify them through the
    separate /certify action; born-certification stays admin-only.

    Bug-9443 (Option A): authority is the caller's EFFECTIVE project/model
    binding, resolved through the SAME ``caller_has_role`` helper the /certify,
    /deprecate and PATCH-status endpoints use (F-017-12 / Bug-8728, decision
    #8) — NOT the coarse JWT token role. The prior check keyed on
    ``current_user.role``, so a JWT stamped ``role="admin"`` backing only a
    MODELER binding could born-certify while a plain modeler token was 403'd
    (RBAC-F2). ``caller_has_role`` preserves the human tenant_admin /
    canonical system_admin bypass, so those principals still born-certify;
    Bug-6264's admin-only rule is preserved, now measured by effective admin
    binding rather than token role.
    """
    requested_cert = data.get("certification_status")
    if requested_cert is None:
        return
    if requested_cert not in _ALLOWED_CERTIFICATION_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=(
                "certification_status must be one of: "
                + ", ".join(_ALLOWED_CERTIFICATION_STATUSES)
            ),
        )
    if requested_cert in _PRIVILEGED_CERTIFICATION_STATUSES:
        is_admin = await caller_has_role(
            db, current_user, project_id, "admin", model_id,
        )
        if not is_admin:
            raise HTTPException(
                status_code=403,
                detail="Only admins can set certified, shared, or deprecated status",
            )


# ---------------------------------------------------------------------------
# KPI snapshot serialisation
# ---------------------------------------------------------------------------

def _kpi_snapshot_dict(kpi: KPI) -> dict:
    """Serialise a KPI's versionable fields into a snapshot dict.

    This is the single source of truth for the snapshot shape, used both when
    writing a version row AND (Bug-6264/Bug-6613) when deciding on revert whether
    the reverted definition differs from the current one.
    """
    return {
        # Core
        "name": kpi.name,
        "display_name": kpi.display_name,
        "description": kpi.description,
        "display_folder": kpi.display_folder,
        # v2 expression
        "kpi_type": kpi.kpi_type,
        "expression": kpi.expression,
        "calc_agg_mode": kpi.calc_agg_mode,
        "inner_agg": kpi.inner_agg,
        "inner_grain": kpi.inner_grain,
        "outer_agg": kpi.outer_agg,
        "business_definition": kpi.business_definition,
        # Semi-additive
        "at_grain": kpi.at_grain,
        "non_additive_agg": kpi.non_additive_agg,
        "carry_forward": kpi.carry_forward,
        # Target
        "target_type": kpi.target_type,
        "target_value": serialize_kpi_number(kpi.target_value),
        "target_measure_id": str(kpi.target_measure_id) if kpi.target_measure_id else None,
        "target_expression": kpi.target_expression,
        "target_period": kpi.target_period,
        # Direction and thresholds
        "direction": kpi.direction,
        "presentation_type": kpi.presentation_type,
        "presentation_meta": kpi.presentation_meta,
        # Trend
        "trend_period": kpi.trend_period,
        "trend_threshold": float(kpi.trend_threshold) if kpi.trend_threshold is not None else None,
        "trend_sparkline_periods": kpi.trend_sparkline_periods,
        # Formatting
        "format_token": kpi.format_token,
        "format_custom": kpi.format_custom,
        "unit_label": kpi.unit_label,
        "null_display_value": kpi.null_display_value,
        # Hierarchy
        "weight": kpi.weight,
        "parent_kpi_id": str(kpi.parent_kpi_id) if kpi.parent_kpi_id else None,
        "indicator_type": kpi.indicator_type,
        # Time dimension
        "time_dimension_id": str(kpi.time_dimension_id) if kpi.time_dimension_id else None,
        # Governance
        "certification_status": kpi.certification_status,
        # Snapshots
        "snapshot_frequency": kpi.snapshot_frequency,
        "snapshot_retention": kpi.snapshot_retention,
        "status_graphic": kpi.status_graphic,
        "trend_graphic": kpi.trend_graphic,
    }


def _is_time_dimension(dim: Dimension) -> bool:
    return bool(dim.is_time_dim)


# ---------------------------------------------------------------------------
# kpi() references between KPIs
# ---------------------------------------------------------------------------

def _expression_kpi_references(expression: str | None) -> set[str]:
    if expression:
        try:
            return extract_kpi_references(expression)
        except KPIExpressionError:
            # Expression validation owns parse failures.
            pass
    return set()


def _guided_kpi_components(definition) -> list[dict]:
    """Guided composite-score components that name another KPI."""
    formula = definition.get("formula") if isinstance(definition, dict) else None
    components = formula.get("components") if isinstance(formula, dict) else None
    return [
        component for component in components or []
        if isinstance(component, dict) and component.get("kpi_name")
    ]


def _kpi_definition_references(kpi: KPI | dict) -> set[str]:
    """Names that must remain resolvable even while a guided formula is overridden."""
    field = kpi.get if isinstance(kpi, dict) else lambda key: getattr(kpi, key, None)
    expressions = [
        field("expression"),
        saved_target_expression(field("target_type"), field("target_expression")),
    ]
    definition = field("business_definition")
    names = {
        component["kpi_name"] for component in _guided_kpi_components(definition)
        if isinstance(component["kpi_name"], str)
    }
    if isinstance(definition, dict):
        target = definition.get("target")
        if isinstance(target, dict):
            expressions.append(saved_target_expression(target.get("type"), target.get("expression")))
        compiled = definition.get("_compiled")
        if isinstance(compiled, dict):
            expressions.extend(compiled.get(key) for key in ("expression", "base_expression", "target_expression"))

    for expression in {value for value in expressions if isinstance(value, str)}:
        names.update(_expression_kpi_references(expression))
    return names


def _renamed_kpi_expression(value: str | None, old_name: str, new_name: str) -> str | None:
    """Point the ``kpi("old")`` references of one expression at the new name.

    Malformed expressions have no validated references and stay unchanged.
    Raises ValueError when the new name cannot be written as a reference.
    """
    if not value:
        return value
    try:
        return rename_kpi_reference(value, old_name, new_name)
    except KPIExpressionError:
        return value


def _kpi_rename_refusal(old_name: str, unreachable: set[str]) -> HTTPException:
    """Refuse a rename whose references cannot be rewritten; an empty set names no KPI."""
    where = f' in {", ".join(sorted(unreachable))}' if unreachable else ""
    return HTTPException(
        status_code=409,
        detail=f'KPI "{old_name}" cannot be renamed: the references to it{where} could not be updated.',
    )


async def _rename_kpi_references(
    db, model_id: UUID, kpi_id: UUID, old_name: str, new_name: str,
) -> None:
    """Point every other KPI's ``kpi("old")`` reference at the renamed KPI.

    As with a measure rename, the saved definitions are rewritten in place:
    the reference keeps its meaning, so no version is recorded and no
    certified KPI is demoted. A reference the rewrite cannot reach refuses
    the rename rather than leaving a KPI that names nothing. The dependency
    validator checks the graph this rewrite produces before any write.
    """
    rows = (await db.execute(
        select(KPI).where(KPI.model_id == model_id, KPI.id != kpi_id)
    )).scalars().all()
    unreachable: set[str] = set()
    for row in rows:
        try:
            for field in ("expression", "target_expression"):
                value = getattr(row, field)
                rewritten = _renamed_kpi_expression(value, old_name, new_name)
                if rewritten != value:
                    setattr(row, field, rewritten)

            if not isinstance(row.business_definition, dict):
                continue
            definition = copy.deepcopy(row.business_definition)
            for component in _guided_kpi_components(definition):
                if component["kpi_name"] == old_name:
                    kpi_reference_literal(new_name)
                    component["kpi_name"] = new_name

            target = definition.get("target")
            if isinstance(target, dict):
                expression = saved_target_expression(target.get("type"), target.get("expression"))
                if expression:
                    target["expression"] = _renamed_kpi_expression(expression, old_name, new_name)

            # Rewrite provenance independently so authored overrides stay distinct.
            compiled = definition.get("_compiled")
            if isinstance(compiled, dict):
                for field in ("expression", "base_expression", "target_expression"):
                    if isinstance(compiled.get(field), str):
                        compiled[field] = _renamed_kpi_expression(compiled[field], old_name, new_name)
            if definition != row.business_definition:
                row.business_definition = definition
        except ValueError:
            unreachable.add(row.display_name or row.name)
    if unreachable:
        raise _kpi_rename_refusal(old_name, unreachable)
