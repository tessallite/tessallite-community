"""Binding-only model access shared by metadata and versioning adapters."""
from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.project_access import ensure_project_model_access, load_scoped_record
from shared.db.models import Model
from src.auth.middleware import CurrentUser, forbid_embed_user


async def ensure_model_access(
    project_id: UUID, model_id: UUID, current_user: CurrentUser, tenant_db: AsyncSession
) -> Model:
    await forbid_embed_user(current_user)
    model = await load_scoped_record(tenant_db, Model, model_id, project_id=project_id)
    if model is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Model {model_id} not found in project {project_id}",
        )
    await ensure_project_model_access(
        tenant_db, current_user, project_id=project_id, model_id=model_id,
    )
    return model
