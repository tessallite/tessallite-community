"""Judge rubric CRUD (Phase Agent-B4.1).

A rubric is a project-scoped, versioned list of `sections` — each
section is a free-form heading + bullet list the judge LLM is told to
score against. The schema is intentionally loose JSON so authors can
iterate without a migration; the judge module renders it into prompt
text at evaluation time.

Endpoints:
  GET    /projects/{project_id}/agent/rubrics
  POST   /projects/{project_id}/agent/rubrics
  GET    /projects/{project_id}/agent/rubrics/{rubric_id}
  PUT    /projects/{project_id}/agent/rubrics/{rubric_id}
  DELETE /projects/{project_id}/agent/rubrics/{rubric_id}
  POST   /projects/{project_id}/agent/rubrics/bulk-import
"""
from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from shared.auth.project_access import load_scoped_record
from shared.db.models import AgentJudgeRubric
from shared.audit.agent import audit_management
from shared.db.session import get_tenant_db
# Bug-8460 — every route in this module shipped with NO authorization
# beyond `forbid_embed_user` (which only rejects an embed token and
# performs no binding lookup), so any authenticated tenant user could
# read, overwrite, bulk-replace and DELETE any project's judge rubrics.
# Reuse this service's canonical gates rather than adding a sixth
# hand-rolled copy (Bug-8445 tracks collapsing all of them into one).
from src.api.agent_config import (
    _require_project_modeller,
    _require_project_viewer,
)
from src.api.input_limits import RUBRIC_BYTES
from src.auth.middleware import CurrentUser, forbid_embed_user

logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/projects/{project_id}/agent/rubrics",
    tags=["agent-rubrics"],
)


class _RubricFields(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    sections: list[dict[str, Any]] = Field(default_factory=list)


class RubricBody(_RubricFields):
    @field_validator("sections")
    @classmethod
    def valid_sections(cls, sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len(json.dumps(sections, ensure_ascii=False, separators=(",", ":")).encode()) > RUBRIC_BYTES:
            raise ValueError(f"Rubric sections exceed {RUBRIC_BYTES} bytes")
        for section in sections:
            for key in ("title", "name", "body", "text"):
                if section.get(key) is not None and not isinstance(section[key], str):
                    raise ValueError(f"Rubric {key} must be text")
            bullets = section.get("bullets", [])
            if not isinstance(bullets, list) or any(not isinstance(b, str) for b in bullets):
                raise ValueError("Rubric bullets must be a list of text entries")
        return sections


class RubricResponse(_RubricFields):
    model_config = ConfigDict(from_attributes=True)

    id: UUID


def _serialise(record: AgentJudgeRubric) -> RubricResponse:
    return RubricResponse(
        id=record.id,
        name=record.name,
        sections=list(record.sections or []),
    )


@router.get("", response_model=list[RubricResponse])
async def list_rubrics(
    project_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[RubricResponse]:
    await _require_project_viewer(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        rows = await db.execute(
            select(AgentJudgeRubric)
            .where(AgentJudgeRubric.project_id == project_id)
            .order_by(AgentJudgeRubric.name)
        )
        return [_serialise(r) for r in rows.scalars().all()]
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.post("", response_model=RubricResponse, status_code=201)
async def create_rubric(
    project_id: UUID,
    body: RubricBody,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> RubricResponse:
    await _require_project_modeller(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        record = AgentJudgeRubric(
            project_id=project_id,
            name=body.name,
            sections=list(body.sections),
        )
        db.add(record)
        await db.flush()
        await audit_management(db, current_user, project_id, "agent_rubric.create", record.id)
        await db.commit()
        await db.refresh(record)
        return _serialise(record)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.get("/{rubric_id}", response_model=RubricResponse)
async def get_rubric(
    project_id: UUID,
    rubric_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> RubricResponse:
    await _require_project_viewer(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        record = await load_scoped_record(
            db, AgentJudgeRubric, rubric_id, project_id=project_id
        )
        if record is None:
            raise HTTPException(status_code=404, detail="Rubric not found")
        return _serialise(record)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.put("/{rubric_id}", response_model=RubricResponse)
async def update_rubric(
    project_id: UUID,
    rubric_id: UUID,
    body: RubricBody,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> RubricResponse:
    await _require_project_modeller(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        record = await load_scoped_record(
            db, AgentJudgeRubric, rubric_id, project_id=project_id
        )
        if record is None:
            raise HTTPException(status_code=404, detail="Rubric not found")
        record.name = body.name
        record.sections = list(body.sections)
        await audit_management(db, current_user, project_id, "agent_rubric.update", rubric_id)
        await db.commit()
        await db.refresh(record)
        return _serialise(record)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.delete("/{rubric_id}", status_code=204)
async def delete_rubric(
    project_id: UUID,
    rubric_id: UUID,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> None:
    await _require_project_modeller(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        record = await load_scoped_record(
            db, AgentJudgeRubric, rubric_id, project_id=project_id
        )
        if record is None:
            raise HTTPException(status_code=404, detail="Rubric not found")
        await db.delete(record)
        await audit_management(db, current_user, project_id, "agent_rubric.delete", rubric_id)
        await db.commit()


class BulkImportBody(BaseModel):
    rubrics: list[RubricBody]


@router.post("/bulk-import", response_model=list[RubricResponse])
async def bulk_import_rubrics(
    project_id: UUID,
    body: BulkImportBody,
    current_user: CurrentUser = Depends(forbid_embed_user),
) -> list[RubricResponse]:
    """Replace-by-name import. A row whose name matches an existing rubric
    in this project gets updated; new names get inserted. Other rubrics
    are left untouched."""
    await _require_project_modeller(project_id, current_user)
    async for db in get_tenant_db(current_user.tenant_id):
        rows = await db.execute(
            select(AgentJudgeRubric).where(
                AgentJudgeRubric.project_id == project_id
            )
        )
        by_name = {r.name: r for r in rows.scalars().all()}
        out: list[AgentJudgeRubric] = []
        for incoming in body.rubrics:
            existing = by_name.get(incoming.name)
            if existing is None:
                created = AgentJudgeRubric(
                    project_id=project_id,
                    name=incoming.name,
                    sections=list(incoming.sections),
                )
                db.add(created)
                out.append(created)
            else:
                existing.sections = list(incoming.sections)
                out.append(existing)
        await audit_management(db, current_user, project_id, "agent_rubric.import", count=len(out))
        await db.commit()
        for r in out:
            await db.refresh(r)
        return [_serialise(r) for r in out]
    raise HTTPException(status_code=500, detail="DB session exhausted")
