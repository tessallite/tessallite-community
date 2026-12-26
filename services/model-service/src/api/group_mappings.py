"""CRUD endpoints for IdP group-to-role mappings.

Tenant admins configure which IdP group names map to which project-scoped
roles.  When a user SSO-logs in, the JIT logic looks up these mappings to
assign the correct role instead of the default JIT role.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, field_validator
from sqlalchemy import select

from shared.audit.logger import audit_required
from shared.auth.roles import PROJECT_ROLE_SET, TENANT_ROLES_BY_GROUP_MAPPING
from shared.db.models import IdpGroupRoleMapping, Project
from shared.db.session import get_tenant_db
from src.api.access import _lock_project_grants, project_has_active_admin
from src.auth.middleware import CurrentUser, require_tenant_admin

router = APIRouter(prefix="/admin/group-mappings", tags=["group-mappings"])


class GroupMappingCreate(BaseModel):
    idp_group_name: str
    project_id: uuid.UUID | None = None
    role: str

    @field_validator("idp_group_name")
    @classmethod
    def require_group_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Enter a nonblank identity provider group name")
        return value


class GroupMappingUpdate(BaseModel):
    role: str


class GroupMappingResponse(BaseModel):
    id: uuid.UUID
    idp_group_name: str
    project_id: uuid.UUID | None
    role: str

    model_config = {"from_attributes": True}


async def _get_db(tenant_id: str):
    async for db in get_tenant_db(tenant_id):
        yield db


def _validate_mapping_role(role: str, project_id: uuid.UUID | None) -> None:
    allowed = TENANT_ROLES_BY_GROUP_MAPPING if project_id is None else PROJECT_ROLE_SET
    if role not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid role for mapping scope. Must be one of: {', '.join(sorted(allowed))}",
        )


async def _load_mapping_for_change(db, mapping_id: uuid.UUID) -> IdpGroupRoleMapping:
    """Load a mapping for update or delete. A project mapping can grant the
    project's working admin, so it is re-read under the project grant lock
    that the access routes' last-admin rule holds."""
    mapping = await db.get(IdpGroupRoleMapping, mapping_id)
    if mapping is not None and mapping.project_id is not None:
        await _lock_project_grants(db, project_id=mapping.project_id)
    if mapping is not None:
        mapping = await db.get(
            IdpGroupRoleMapping, mapping_id, populate_existing=True, with_for_update=True,
        )
    if mapping is None:
        raise HTTPException(status_code=404, detail="Mapping not found")
    return mapping


async def _administers_project(db, mapping: IdpGroupRoleMapping, tenant_id: str) -> bool:
    """Whether ``mapping`` is a project admin mapping on a project that may
    have a working admin now: only then can changing it leave the project
    without one. A group binding counts when its stored role is admin (a
    browser session uses it until the next sign-in) or when the directory
    cannot verify its current groups: an outage is not proof that its member
    is not an administrator through this mapping."""
    return (
        mapping.project_id is not None
        and mapping.role == "admin"
        and await project_has_active_admin(
            db, project_id=mapping.project_id, tenant_id=tenant_id, possible=True,
        )
    )


async def _refuse_leaving_no_project_admin(db, *, project_id: uuid.UUID, tenant_id: str) -> None:
    """Refuse the pending mapping change when no active user would still
    administer the project."""
    await db.flush()
    if not await project_has_active_admin(db, project_id=project_id, tenant_id=tenant_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This change could leave the project with no administrator. "
                "Grant admin to another active user on the project first. A group "
                "member counts as an administrator only while the directory confirms "
                "their groups."
            ),
        )


@router.get("", response_model=list[GroupMappingResponse])
async def list_group_mappings(
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> list[GroupMappingResponse]:
    async for db in get_tenant_db(current_user.tenant_id):
        result = await db.execute(
            select(IdpGroupRoleMapping).order_by(IdpGroupRoleMapping.idp_group_name)
        )
        return [GroupMappingResponse.model_validate(m) for m in result.scalars().all()]


@router.post("", response_model=GroupMappingResponse, status_code=status.HTTP_201_CREATED)
async def create_group_mapping(
    body: GroupMappingCreate,
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> GroupMappingResponse:
    _validate_mapping_role(body.role, body.project_id)

    async for db in get_tenant_db(current_user.tenant_id):
        # Bug-5272: validate that project_id references an existing project
        # in the tenant before persisting the mapping.
        if body.project_id is not None:
            project = await db.get(Project, body.project_id)
            if project is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Project {body.project_id} does not exist in this tenant",
                )

        existing = await db.execute(
            select(IdpGroupRoleMapping).where(
                IdpGroupRoleMapping.idp_group_name == body.idp_group_name,
                IdpGroupRoleMapping.project_id == body.project_id,
            )
        )
        if existing.scalar_one_or_none():
            raise HTTPException(status_code=409, detail="Mapping already exists for this group and project")

        mapping = IdpGroupRoleMapping(
            idp_group_name=body.idp_group_name,
            project_id=body.project_id,
            role=body.role,
        )
        db.add(mapping)
        await db.flush()
        await audit_required(
            db, action="group_mapping.create", severity="warn",
            actor_email=current_user.email or current_user.user_id,
            target_type="group_mapping", target_id=mapping.id, target_name=body.idp_group_name,
            detail={"role": body.role, "project_id": str(body.project_id) if body.project_id else None},
        )
        await db.commit()
        await db.refresh(mapping)
        return GroupMappingResponse.model_validate(mapping)


@router.put("/{mapping_id}", response_model=GroupMappingResponse)
async def update_group_mapping(
    mapping_id: uuid.UUID,
    body: GroupMappingUpdate,
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> GroupMappingResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        mapping = await _load_mapping_for_change(db, mapping_id)
        _validate_mapping_role(body.role, mapping.project_id)
        old_role = mapping.role
        guard = body.role != "admin" and await _administers_project(db, mapping, current_user.tenant_id)
        mapping.role = body.role
        if guard:
            await _refuse_leaving_no_project_admin(
                db, project_id=mapping.project_id, tenant_id=current_user.tenant_id,
            )
        await audit_required(
            db, action="group_mapping.update", severity="warn",
            actor_email=current_user.email or current_user.user_id,
            target_type="group_mapping", target_id=mapping.id,
            target_name=mapping.idp_group_name,
            detail={"old_role": old_role, "new_role": body.role},
        )
        await db.commit()
        await db.refresh(mapping)
        return GroupMappingResponse.model_validate(mapping)


@router.delete("/{mapping_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_group_mapping(
    mapping_id: uuid.UUID,
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> None:
    async for db in get_tenant_db(current_user.tenant_id):
        mapping = await _load_mapping_for_change(db, mapping_id)
        group_name = mapping.idp_group_name
        guard = await _administers_project(db, mapping, current_user.tenant_id)
        await db.delete(mapping)
        if guard:
            await _refuse_leaving_no_project_admin(
                db, project_id=mapping.project_id, tenant_id=current_user.tenant_id,
            )
        await audit_required(
            db, action="group_mapping.delete", severity="critical",
            actor_email=current_user.email or current_user.user_id,
            target_type="group_mapping", target_id=mapping_id,
            target_name=group_name,
        )
        await db.commit()
