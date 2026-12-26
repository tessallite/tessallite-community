"""Git integration settings (Lane 9: project level, tenant level kept as the default).

  GET    /projects/{project_id}/git-settings        — the project's remote (token masked)
  PUT    /projects/{project_id}/git-settings        — save remote URL, branch, token
  DELETE /projects/{project_id}/git-settings        — fall back to the tenant default
  POST   /projects/{project_id}/git-settings/test   — check access (git ls-remote)
  GET    /tenants/me/git-settings                   — tenant default remote (kept, §8a)
  PUT    /tenants/me/git-settings
  POST   /tenants/me/git-settings/test

A project uses its own remote when it has one, otherwise the tenant default; with
neither, saves and deploys make no git commit. The token is stored encrypted like
connection credentials and handed to git only per command (shared.git.model_repo).
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import ProjectSetting, TenantSetting
from shared.db.session import get_tenant_db
from shared.git.model_repo import GitRemote, check_remote
from shared.security.credential_crypto import get_credential_fernet
from src.api.project_settings import _get_project_or_404
from src.auth.middleware import CurrentUser, forbid_embed_user, require_tenant_admin
from src.auth.rbac import require_role

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/tenants/me/git-settings",
    tags=["git-settings"],
)
project_router = APIRouter(
    prefix="/projects/{project_id}/git-settings",
    tags=["git-settings"],
)

GIT_REMOTE_SETTING_KEY = "git_remote"


class GitSettingsRead(BaseModel):
    remote_url: Optional[str] = None
    has_token: bool = False
    branch: str = "main"
    #: project endpoints only: "project" (own remote), "tenant" (default) or None.
    source: Optional[str] = None


class GitSettingsWrite(BaseModel):
    remote_url: str
    token: Optional[str] = None
    branch: Optional[str] = None


class GitTestResult(BaseModel):
    success: bool
    message: str


def _read(value: dict | None, source: str | None = None) -> GitSettingsRead:
    value = value or {}
    return GitSettingsRead(
        remote_url=value.get("remote_url"),
        has_token=bool(value.get("encrypted_token")),
        branch=value.get("branch") or "main",
        source=source if value.get("remote_url") else None,
    )


def _merged(stored: dict, body: GitSettingsWrite) -> dict:
    """``stored`` updated from ``body``; an empty token clears it, None keeps it."""
    stored = dict(stored)
    stored["remote_url"] = body.remote_url
    if body.branch is not None:
        stored["branch"] = body.branch
    try:
        _remote(stored)  # URL without credentials, safe branch name
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    if body.token:
        stored["encrypted_token"] = get_credential_fernet().encrypt(body.token.encode()).decode()
    elif body.token == "":
        stored.pop("encrypted_token", None)
    return stored


def _remote(value: dict) -> GitRemote:
    enc = value.get("encrypted_token")
    return GitRemote(
        url=value["remote_url"],
        branch=value.get("branch") or "main",
        token=get_credential_fernet().decrypt(enc.encode()).decode() if enc else None,
    )


async def _test(value: dict | None) -> GitTestResult:
    if not (value or {}).get("remote_url"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No remote URL configured.")
    try:
        await asyncio.to_thread(check_remote, _remote(value))
        return GitTestResult(success=True, message="OK")
    except Exception:
        # Git diagnostics can echo credential material. Never return them.
        return GitTestResult(success=False, message="Git remote unavailable or credentials rejected.")


async def resolve_git_remote(tenant_db: AsyncSession, project_id: UUID) -> GitRemote | None:
    """The remote a project's saves go to: its own, else the tenant default, else None."""
    row = await tenant_db.get(ProjectSetting, (project_id, GIT_REMOTE_SETTING_KEY))
    value = row.value_json if row is not None else None
    if not (value or {}).get("remote_url"):
        tenant_row = await tenant_db.get(TenantSetting, GIT_REMOTE_SETTING_KEY)
        value = tenant_row.value_json if tenant_row is not None else None
    if not (value or {}).get("remote_url"):
        return None
    return _remote(value)


class GitNotConfigured(LookupError):
    """The project has no remote (own or tenant default): git steps are skipped."""


async def git_target(tenant_db: AsyncSession, project_id: UUID) -> tuple[GitRemote, str] | None:
    """(remote, project slug) for a project's git operations, or None when it has no remote."""
    from shared.db.models import Project

    remote = await resolve_git_remote(tenant_db, project_id)
    if remote is None:
        return None
    project = await tenant_db.get(Project, project_id)
    return (remote, project.slug) if project is not None else None


# --- tenant default (addresses kept, plan §8a) --------------------------------

@router.get("", response_model=GitSettingsRead)
async def get_git_settings(
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> GitSettingsRead:
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        row = await tenant_db.get(TenantSetting, GIT_REMOTE_SETTING_KEY)
        return _read(row.value_json if row is not None else None)
    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "unavailable")


@router.put("", response_model=GitSettingsRead)
async def save_git_settings(
    body: GitSettingsWrite,
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> GitSettingsRead:
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        # Locked like the credential rotation sweep, so neither writes back the
        # other's stale token.
        row = await tenant_db.get(TenantSetting, GIT_REMOTE_SETTING_KEY, with_for_update=True)
        stored = _merged(row.value_json if row is not None else {}, body)
        actor = current_user.email or current_user.user_id
        if row is None:
            tenant_db.add(TenantSetting(key=GIT_REMOTE_SETTING_KEY, value_json=stored, updated_by=actor))
        else:
            row.value_json = stored
            row.updated_by = actor
        await tenant_db.commit()
        return _read(stored)
    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "unavailable")


@router.post("/test", response_model=GitTestResult)
async def test_git_connection(
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> GitTestResult:
    """Run git ls-remote against the configured remote to verify access."""
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        row = await tenant_db.get(TenantSetting, GIT_REMOTE_SETTING_KEY)
        return await _test(row.value_json if row is not None else None)
    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "unavailable")


# --- project level -------------------------------------------------------------

@project_router.get("", response_model=GitSettingsRead, dependencies=[require_role("modeler")])
async def get_project_git_settings(
    project_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> GitSettingsRead:
    """The project's own remote, or the tenant default it falls back to."""
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        await _get_project_or_404(project_id, tenant_db)
        row = await tenant_db.get(ProjectSetting, (project_id, GIT_REMOTE_SETTING_KEY))
        if row is not None and (row.value_json or {}).get("remote_url"):
            return _read(row.value_json, "project")
        tenant_row = await tenant_db.get(TenantSetting, GIT_REMOTE_SETTING_KEY)
        return _read(tenant_row.value_json if tenant_row is not None else None, "tenant")
    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "unavailable")


@project_router.put("", response_model=GitSettingsRead, dependencies=[require_role("modeler")])
async def save_project_git_settings(
    project_id: UUID,
    body: GitSettingsWrite,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> GitSettingsRead:
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        await _get_project_or_404(project_id, tenant_db)
        row = await tenant_db.get(
            ProjectSetting, (project_id, GIT_REMOTE_SETTING_KEY), with_for_update=True,
        )
        stored = _merged(row.value_json if row is not None else {}, body)
        actor = current_user.email or current_user.user_id
        if row is None:
            tenant_db.add(ProjectSetting(
                project_id=project_id, key=GIT_REMOTE_SETTING_KEY, value_json=stored, updated_by=actor,
            ))
        else:
            row.value_json = stored
            row.updated_by = actor
        await tenant_db.commit()
        return _read(stored, "project")
    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "unavailable")


@project_router.delete(
    "", status_code=status.HTTP_204_NO_CONTENT, dependencies=[require_role("modeler")],
)
async def delete_project_git_settings(
    project_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        await _get_project_or_404(project_id, tenant_db)
        row = await tenant_db.get(ProjectSetting, (project_id, GIT_REMOTE_SETTING_KEY))
        if row is not None:
            await tenant_db.delete(row)
            await tenant_db.commit()
        return None
    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "unavailable")


@project_router.post("/test", response_model=GitTestResult, dependencies=[require_role("modeler")])
async def test_project_git_connection(
    project_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> GitTestResult:
    async for tenant_db in get_tenant_db(current_user.tenant_id):
        await _get_project_or_404(project_id, tenant_db)
        remote = await resolve_git_remote(tenant_db, project_id)
        if remote is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "No remote URL configured.")
        try:
            await asyncio.to_thread(check_remote, remote)
            return GitTestResult(success=True, message="OK")
        except Exception:
            return GitTestResult(success=False, message="Git remote unavailable or credentials rejected.")
    raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "unavailable")
