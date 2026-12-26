"""
Project CRUD routes.

Role requirements:
  GET (list / get)  → viewer+
  POST              → tenant-level structural op → tenant_admin
  PATCH             → modeler+ for rename/config; admin for is_active (enable/disable)
  DELETE            → admin

See the Explorer RBAC matrix
(docs/architecture/architecture_explorer-rbac-matrix.md) for the full per-role
compliance table. A project modeller may rename a project but must not toggle its
active state (a structural, tenant-level effect) or delete it.
"""
from __future__ import annotations

from typing import Callable, TypeVar
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel
from sqlalchemy import select

from shared.audit.logger import audit_required
from shared.auth.authority_fence import fence_binding_targets
from shared.auth.identity import canonical_user_identity
from shared.db.models import Model, Project, UserAccessBinding
from shared.db.session import get_tenant_db
from shared.physical_cleanup import (
    delete_cleanup_detail, manual_cleanup_aggregates,
)
from src.api._cascade_delete import (
    delete_project_cascade, finish_delete, is_retryable_delete_conflict, models_reading_sources_of,
)
from shared.schemas.pydantic_models import ProjectChoice, ProjectCreate, ProjectResponse, ProjectUpdate
from src.api._new_slug import refuse_ambiguous_slug
from src.auth.middleware import (
    CurrentEmbedUser,
    CurrentUser,
    forbid_embed_user,
    forbid_service_user,
    get_current_user,
    require_human_user,
    require_tenant_admin,
    require_capability,
)
from src.auth.rbac import caller_has_role, list_project_authoring, require_role, role_can_author
from src.auth.middleware import enforce_embed_project_scope as _enforce_embed_project_scope
from src.licensing_guard import is_demo_source_locked

router = APIRouter(prefix="/projects", tags=["projects"])
T = TypeVar("T")




@router.post("", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
async def create_project(
    body: ProjectCreate,
    # Creating a project is a tenant-level structural action. ``require_role``
    # cannot gate it (no project_id exists yet), so enforce tenant_admin
    # explicitly — this is the backend half of the Explorer UI gate and closes
    # the gap where any authenticated member could create a project via the API.
    current_user: CurrentUser = Depends(require_tenant_admin),
    _: None = Depends(forbid_embed_user),
) -> ProjectResponse:
    refuse_ambiguous_slug(body.slug)
    async for db in get_tenant_db(current_user.tenant_id):
        # Projects are uncapped in Community — the constraint is total models.
        existing = await db.execute(
            select(Project).where(Project.slug == body.slug)
        )
        existing_project = existing.scalar_one_or_none()
        if existing_project:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Project with slug '{body.slug}' already exists",
            )
        project = Project(
            slug=body.slug,
            display_name=(body.display_name or body.slug),
            is_active=True,
            pocket_size_budget_bytes=body.pocket_size_budget_bytes,
        )
        db.add(project)
        # F-021-04 (Wave C decision #9): create the creator's admin binding
        # ATOMICALLY in the same transaction as the project. There is no
        # zero-binding bootstrap-admin grant any more, so a project must never
        # be persisted binding-less — otherwise every ordinary user (including
        # the creator once their tenant-admin bypass is scoped away) would be
        # denied. flush() assigns project.id before the binding references it.
        await db.flush()
        await fence_binding_targets(
            db, project.id, (), actor=current_user.user_id, account_id=current_user.account_id,
        )
        db.add(
            UserAccessBinding(
                user_identity=canonical_user_identity(current_user.user_id),
                role="admin",
                project_id=project.id,
                model_id=None,
                source="manual",
            )
        )
        await audit_required(
            db, action="project.create", severity="critical",
            actor_email=current_user.email or current_user.user_id,
            target_type="project", target_id=project.id, target_name=project.slug,
            detail={"is_active": project.is_active},
        )
        await db.commit()
        await db.refresh(project)
        response = ProjectResponse.model_validate(project)
        response.caller_can_author = True
        return response


async def _listed_projects(current_user: CurrentUser, present: Callable[[Project, bool], T]) -> list[T]:
    """Present each project the caller can see, with whether they may author it.

    Tenant discovery is a listing operation, not a per-project action, so
    ``require_role`` can't scope it. Instead ``list_project_authoring`` pulls
    the user's UserAccessBindings and filters out projects they don't have a
    binding on. F-021-04 (decision #9): a project with zero bindings is visible
    to NO ordinary user (no zero-binding bootstrap grant); human tenant/system
    admins still see every project. An embed token sees only the projects its
    verified ``project_ids`` and ``model_ids`` claims admit.
    """
    async for db in get_tenant_db(current_user.tenant_id):
        result = await db.execute(select(Project).order_by(Project.slug))
        projects = list(result.scalars().all())

        if isinstance(current_user, CurrentEmbedUser):
            if current_user.project_ids is not None:
                pid_set = {p.lower() for p in current_user.project_ids}
                projects = [
                    p for p in projects if str(p.id).lower() in pid_set
                ]
            if current_user.model_ids:
                mid_result = await db.execute(
                    select(Model.project_id).where(
                        Model.id.in_(current_user.model_ids)
                    )
                )
                scoped_pids = {r for r in mid_result.scalars().all()}
                projects = [p for p in projects if p.id in scoped_pids]
            authoring = dict.fromkeys((p.id for p in projects), False)
        else:
            authoring = await list_project_authoring(
                db, [p.id for p in projects], current_user
            )
        return [present(p, authoring[p.id]) for p in projects if p.id in authoring]


def _project_response(project: Project, can_author: bool) -> ProjectResponse:
    response = ProjectResponse.model_validate(project)
    response.caller_can_author = can_author
    return response


@router.get(
    "", response_model=list[ProjectResponse],
    dependencies=[Depends(require_capability("explore"))],
)
async def list_projects(
    current_user: CurrentUser = Depends(forbid_service_user),
) -> list[ProjectResponse]:
    """List projects the authenticated user can see.

    This scopes the XMLA catalog list and the Explorer project tree to just
    the tenants / projects the caller can actually use.
    """
    return await _listed_projects(current_user, _project_response)


@router.get(
    "/chat", response_model=list[ProjectChoice],
    dependencies=[Depends(require_capability("chat"))],
)
async def list_chat_projects(
    current_user: CurrentUser = Depends(forbid_service_user),
) -> list[ProjectChoice]:
    """List the projects a chat client may offer the caller.

    The same visible projects as the project list, with names only. Chat
    discovery needs the ``chat`` grant, not ``explore``, so an embedded chat
    can choose among its token's projects without browsing the catalogue.
    """
    return await _listed_projects(
        current_user, lambda project, _: ProjectChoice.model_validate(project),
    )


class SourceLockStatus(BaseModel):
    tenant_id: str
    demo_source_locked: bool


@router.get("/source-lock")
async def get_source_lock(
    response: Response,
    current_user: CurrentUser = Depends(require_human_user),
) -> SourceLockStatus:
    """Expose the lock decision for the signed-in tenant to operator tooling."""
    response.headers["Cache-Control"] = "no-store"
    return SourceLockStatus(
        tenant_id=current_user.tenant_id,
        demo_source_locked=await is_demo_source_locked(current_user.tenant_id),
    )


@router.get("/{project_id}", response_model=ProjectResponse)
async def get_project(
    project_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    caller_role: str = require_role("viewer"),
) -> ProjectResponse:
    _enforce_embed_project_scope(current_user, project_id)
    async for db in get_tenant_db(current_user.tenant_id):
        p = await db.get(Project, project_id)
        if p is None:
            raise HTTPException(status_code=404, detail="Project not found")
        response = ProjectResponse.model_validate(p)
        response.caller_can_author = role_can_author(caller_role)
        return response


@router.patch("/{project_id}", response_model=ProjectResponse)
async def update_project(
    project_id: UUID,
    body: ProjectUpdate,
    current_user: CurrentUser = Depends(get_current_user),
    _: None = require_role("modeler"),
) -> ProjectResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        p = await db.get(Project, project_id, with_for_update=True)
        if p is None:
            raise HTTPException(status_code=404, detail="Project not found")
        updates = body.model_dump(exclude_unset=True)
        # Enabling/disabling a project takes the whole project (and all its
        # models) on/offline — a structural, tenant-level effect. A modeller may
        # rename a project but must not flip its active state; require admin for
        # any is_active change. The route dependency already admits modeler+.
        if "is_active" in updates and not await caller_has_role(
            db, current_user, project_id, "admin"
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: enabling/disabling a project requires 'admin'",
            )
        old_slug = p.slug
        new_slug = updates.get("slug")
        if new_slug and new_slug != old_slug:
            refuse_ambiguous_slug(new_slug)
            existing = await db.execute(
                select(Project).where(Project.slug == new_slug, Project.id != project_id)
            )
            existing_project = existing.scalar_one_or_none()
            if existing_project:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Project with slug '{new_slug}' already exists",
                )
            if "display_name" not in updates and (not p.display_name or p.display_name == old_slug):
                updates["display_name"] = new_slug
        if "display_name" in updates and (updates["display_name"] is None or not str(updates["display_name"]).strip()):
            updates["display_name"] = new_slug or p.slug
        for key, val in updates.items():
            setattr(p, key, val)
        if updates:
            await audit_required(
                db, action="project.update", severity="critical" if "is_active" in updates else "warn",
                actor_email=current_user.email or current_user.user_id,
                target_type="project", target_id=p.id, target_name=p.slug,
                detail=updates,
            )
        await db.commit()
        await db.refresh(p)
        response = ProjectResponse.model_validate(p)
        response.caller_can_author = True
        return response


@router.delete(
    "/{project_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={200: {"description": "Deleted with remaining or unconfirmed table cleanup"}},
)
async def delete_project(
    project_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    _: None = require_role("admin"),
) -> Response:
    async for db in get_tenant_db(current_user.tenant_id):
        p = await db.get(Project, project_id)
        if p is None:
            raise HTTPException(status_code=404, detail="Project not found")
        project_name = p.display_name or p.slug
        try:
            model_ids = (await db.execute(
                select(Model.id).where(Model.project_id == project_id)
            )).scalars().all()
            referring = await models_reading_sources_of(db, model_ids) if model_ids else set()
            errors = await delete_project_cascade(db, project_id)
            if errors:
                await db.rollback()
                raise HTTPException(
                    status_code=500,
                    detail=f"Project deletion failed at: {'; '.join(errors)}",
                )
            manual_cleanup = delete_cleanup_detail(db, manual_cleanup_aggregates(db))
            await audit_required(
                db, action="project.delete", severity="critical",
                actor_email=current_user.email,
                target_type="project", target_id=project_id,
                target_name=project_name,
                detail=manual_cleanup or None,
            )
            await db.commit()
        except Exception as exc:
            if not is_retryable_delete_conflict(exc):
                raise
            await db.rollback()
            raise HTTPException(
                status_code=409,
                detail="Project deletion conflicted with another operation. Please retry.",
            ) from exc
        outcome = await finish_delete(
            db, current_user.tenant_id, manual_cleanup, referring_model_ids=referring,
        )
        return outcome
