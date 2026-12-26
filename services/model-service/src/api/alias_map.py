"""Per-model phrase -> canonical attribute alias map.

A single jsonb row per model. Used by the conversational agent to disambiguate
business terminology (e.g., "revenue" -> "gross_amount") when
parsing user questions.

Endpoints:
  GET    /projects/{p}/models/{m}/alias-map           — fetch (empty if unset);
         consumers read the deployed map over their persona's fields
  PUT    /projects/{p}/models/{m}/alias-map           — replace whole map
  POST   /projects/{p}/models/{m}/alias-map/import    — bulk JSON import
"""
from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from sqlalchemy import select

from shared.audit.agent import audit_management
from shared.db.models import Dimension, Measure, ModelAliasMap
from shared.db.session import get_tenant_db
from src.api._field_surface import catalogue_snapshot, catalogue_surface, requested_query_scope
from src.api._scope import ensure_model_in_project
from src.api._model_lock import acquire_model_definition_lock
from src.auth.middleware import CurrentUser, forbid_embed_user
from src.auth.rbac import require_role
from src.deployed_metadata import DeployedFamily

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/alias-map",
    tags=["alias-map"],
)


class AliasMapResponse(BaseModel):
    model_id: UUID
    alias_map: dict[str, str] = Field(default_factory=dict)


class AliasMapReplace(BaseModel):
    alias_map: dict[str, str] = Field(default_factory=dict)


class AliasMapImport(BaseModel):
    """Bulk import payload.

    `mode='replace'` overwrites existing entries; `mode='merge'` keeps existing
    keys not present in the payload. Default is merge.
    """
    alias_map: dict[str, str] = Field(default_factory=dict)
    mode: str = Field(default="merge", pattern="^(replace|merge)$")


def _validate_pairs(pairs: dict[str, Any]) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for k, v in pairs.items():
        if not isinstance(k, str) or not k.strip():
            raise HTTPException(
                status_code=400,
                detail="Alias keys must be non-empty strings.",
            )
        if not isinstance(v, str) or not v.strip():
            raise HTTPException(
                status_code=400,
                detail=f"Alias value for '{k}' must be a non-empty string.",
            )
        cleaned[k.strip()] = v.strip()
    return cleaned


async def _check_targets(db, model_id: UUID, pairs: dict[str, str]) -> None:
    targets = set(pairs.values())
    if not targets:
        return
    fields = select(Dimension.name).where(Dimension.model_id == model_id, ~Dimension.is_invalid).union(
        select(Measure.name).where(Measure.model_id == model_id, ~Measure.is_invalid)
    )
    missing = targets.difference((await db.execute(fields)).scalars())
    if missing:
        raise HTTPException(status_code=400, detail="Unknown alias targets: " + ", ".join(sorted(missing)))


def _published_aliases(catalogue: DeployedFamily, surface: dict) -> dict[str, str]:
    """The deployed aliases whose target the caller's bound surface exposes."""
    names = {
        row.get("name")
        for family in ("dimensions", "measures")
        for row in catalogue.snapshot.get(family) or []
        if str(row.get("id")) in surface[family]
    }
    aliases = (catalogue.snapshot.get("model_alias_map") or {}).get("alias_map") or {}
    return {phrase: target for phrase, target in aliases.items() if target in names}


@router.get("", response_model=AliasMapResponse, dependencies=[require_role("viewer")])
async def get_alias_map(
    project_id: UUID,
    model_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
    persona_id: Annotated[UUID | None, Query()] = None,
    deployed_only: Annotated[bool, Query()] = False,
    query_scope: Annotated[dict | None, Depends(requested_query_scope)] = None,
) -> AliasMapResponse:
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        surface = await catalogue_surface(
            db, current_user, project_id, model_id,
            persona_id=persona_id, deployed_only=deployed_only, query_scope=query_scope,
        )
        if surface is not None:
            catalogue = await catalogue_snapshot(db, model_id, "measures", surface)
            return AliasMapResponse(model_id=model_id, alias_map=_published_aliases(catalogue, surface))
        record = await db.get(ModelAliasMap, model_id)
        if record is None:
            return AliasMapResponse(model_id=model_id, alias_map={})
        return AliasMapResponse(
            model_id=model_id, alias_map=record.alias_map or {}
        )
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.put(
    "", response_model=AliasMapResponse, dependencies=[require_role("modeler")]
)
async def replace_alias_map(
    project_id: UUID,
    model_id: UUID,
    body: AliasMapReplace,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> AliasMapResponse:
    cleaned = _validate_pairs(body.alias_map)
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-7982 finding 7 then 3: auth before lock; ModelAliasMap is
        # snapshot-owned (truncate-reinserted on revert).
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        await _check_targets(db, model_id, cleaned)
        record = await db.get(ModelAliasMap, model_id)
        if record is None:
            record = ModelAliasMap(model_id=model_id, alias_map=cleaned)
            db.add(record)
        else:
            record.alias_map = cleaned
        await audit_management(db, current_user, project_id, "alias_map.replace", model_id, count=len(cleaned))
        await db.commit()
        return AliasMapResponse(model_id=model_id, alias_map=cleaned)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post(
    "/import",
    response_model=AliasMapResponse,
    dependencies=[require_role("modeler")],
)
async def import_alias_map(
    project_id: UUID,
    model_id: UUID,
    body: AliasMapImport,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> AliasMapResponse:
    """Bulk import. `mode=merge` keeps existing keys; `mode=replace` overwrites."""
    incoming = _validate_pairs(body.alias_map)
    async for db in get_tenant_db(current_user.tenant_id):
        await ensure_model_in_project(db, project_id=project_id, model_id=model_id)
        # Bug-7982 finding 7 then 3: auth before lock; ModelAliasMap is
        # snapshot-owned (truncate-reinserted on revert).
        await acquire_model_definition_lock(db, model_id)  # Bug-7982 cross-family lock
        record = await db.get(ModelAliasMap, model_id)
        final = incoming
        if record is not None and body.mode == "merge":
            final = {**(record.alias_map or {}), **incoming}
        await _check_targets(db, model_id, final)
        if record is None:
            db.add(ModelAliasMap(model_id=model_id, alias_map=final))
        else:
            record.alias_map = final
        await audit_management(db, current_user, project_id, "alias_map.import", model_id,
                               mode=body.mode, count=len(final))
        await db.commit()
        return AliasMapResponse(model_id=model_id, alias_map=final)
    raise HTTPException(status_code=500, detail="DB session exhausted")
