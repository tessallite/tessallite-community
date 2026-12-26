"""
Model validation endpoint.

POST /api/v1/projects/{project_id}/models/{model_id}/validate

Returns the model faults of the one validity pass (``model_verdicts`` in
``shared.semantic.model_validator``, the pass ``revalidate_model`` records):
invalid dimensions and measures, shared calculations that cannot be computed
and the fact-group fault. Read-only: nothing is written. ``valid`` is false
whenever a model fault exists.

Aggregates are not part of it: an aggregate only accelerates, so its state
never changes whether the model is valid. One that no longer fits the model
is disabled with its reason (``shared.semantic.model_validator``).

Auth: modeler or above.
"""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from shared.db.session import get_tenant_db
from shared.schemas.pydantic_models import MeasureWarningResponse
from shared.semantic.model_validator import model_verdicts
from src.api._measure_warnings import measure_role_warnings
from src.api._scope import ensure_model_in_project
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}",
    tags=["validation"],
)


class Violation(BaseModel):
    object_type: str
    object_id: str
    object_name: str
    reason: str


class ValidationResult(BaseModel):
    valid: bool
    violations: list[Violation]
    measure_warnings: list[MeasureWarningResponse] = []


@router.post(
    "/validate",
    response_model=ValidationResult,
    dependencies=[require_role("modeler")],
)
async def validate_model(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> ValidationResult:
    violations: list[Violation] = []
    async for db in get_tenant_db(current_user.tenant_id):
        # Bug-8862: require_role gates the caller's ROLE on the PATH project;
        # it never proves the model named in the path belongs to it. Without
        # this, a modeler in project A could enumerate every dimension
        # and measure NAME of a model in project B via the violation
        # payload.
        model = await ensure_model_in_project(db, project_id=project_id, model_id=model_id)

        verdicts = await model_verdicts(model_id, db)
        violations.extend(
            Violation(object_type=kind, object_id=str(row.id), object_name=row.name, reason=reason)
            for kind, rows in (("dimension", verdicts.dimensions), ("measure", verdicts.measures))
            for row, reason in rows
            if reason
        )
        # Shared calculations of the model that are not composite measures.
        violations.extend(
            Violation(
                object_type="shared_calculation",
                object_id=str(fault.recipe_id),
                object_name=fault.name,
                reason=fault.reason,
            )
            for fault in verdicts.shared_calculations
        )
        # The fact-group fault belongs to the model, as its alert does.
        if verdicts.fact_group_error:
            violations.append(
                Violation(
                    object_type="model",
                    object_id=str(model_id),
                    object_name=model.display_name,
                    reason=verdicts.fact_group_error,
                )
            )

        # Measure-vs-dimension validation (declared keys + cardinality, Bug-10645)
        all_measure_warnings = await measure_role_warnings(db, model_id)

        return ValidationResult(
            valid=len(violations) == 0,
            violations=violations,
            measure_warnings=all_measure_warnings,
        )
