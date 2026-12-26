"""Retired project-persona API: model-service owns Agent personas and CLS.

Every route answers 410 Gone. The project gate still runs first (Bug-10267):
a project-scoped route keeps the same authorization as every other agent
surface, so a caller without access to the project gets 403 rather than
learning anything about it, and the route-authorization guard needs no
exemption.
"""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from shared.auth.middleware import CurrentServiceUser
from shared.db.session import get_tenant_db
from src.auth.middleware import CurrentUser, require_capability
from src.auth.project_access import (
    ANY_ROLE,
    MODELER_BINDING_ROLES,
    require_project_role,
)

router = APIRouter(prefix="/projects/{project_id}/agent/personas", tags=["agent-personas"])

_RETIRED_DETAIL = "Project personas are retired. Use the model-service personas API for each model."


async def _require_project_viewer(project_id: UUID, current_user: CurrentUser) -> None:
    await require_project_role(
        project_id, current_user, db_factory=get_tenant_db,
        roles=ANY_ROLE, detail="No project binding found",
    )


async def _require_project_modeller(project_id: UUID, current_user: CurrentUser) -> None:
    await require_project_role(
        project_id, current_user, db_factory=get_tenant_db,
        roles=MODELER_BINDING_ROLES, detail="Modeller or Admin access required",
    )


def _refuse_service_principal(current_user: CurrentUser) -> None:
    if isinstance(current_user, CurrentServiceUser):
        raise HTTPException(403, "Service principals cannot manage Agent personas.")


@router.get("")
@router.get("/{persona_id}")
async def retired_read_project_personas(
    project_id: UUID,
    persona_id: UUID | None = None,
    current_user: CurrentUser = Depends(require_capability("chat")),
):
    _refuse_service_principal(current_user)
    await _require_project_viewer(project_id, current_user)
    raise HTTPException(410, _RETIRED_DETAIL)


@router.post("")
@router.api_route("/{persona_id}", methods=["PATCH", "DELETE"])
async def retired_write_project_personas(
    project_id: UUID,
    persona_id: UUID | None = None,
    current_user: CurrentUser = Depends(require_capability("chat")),
):
    _refuse_service_principal(current_user)
    await _require_project_modeller(project_id, current_user)
    raise HTTPException(410, _RETIRED_DETAIL)
