"""Resolve one business term to its deployed, persona-visible definition.

The conversational agent relays this text instead of writing definition prose
itself. Visibility and the description precedence (approved glossary entry,
then the field description) come from the ordinary catalogue handlers.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from src.api.dimensions import list_dimensions
from src.api._field_surface import requested_query_scope
from src.api.kpis import _requested_kpi_scope, list_kpis
from src.api.measures import list_measures
from src.auth.middleware import CurrentUser, enforce_model_scope, get_current_user
from src.auth.rbac import require_role

router = APIRouter(
    prefix="/projects/{project_id}/models/{model_id}/definitions",
    tags=["definitions"],
)


class DefinitionResolveRequest(BaseModel):
    term: str | None = None
    persona_id: UUID | None = None
    fact_group_id: UUID | None = None
    model_personas: dict[UUID, UUID] | None = None
    model_fact_groups: dict[UUID, UUID] | None = None


class DefinitionResolveResponse(BaseModel):
    decision: Literal["execute", "unavailable"]
    reason: str | None = None
    definition_id: UUID | None = None
    definition_kind: Literal["measure", "dimension", "kpi"] | None = None
    definition_name: str | None = None
    definition_text: str | None = None


def _unavailable(reason: str) -> DefinitionResolveResponse:
    return DefinitionResolveResponse(decision="unavailable", reason=reason)


@router.post("/resolve", response_model=DefinitionResolveResponse)
async def resolve_definition(
    project_id: UUID,
    model_id: UUID,
    body: DefinitionResolveRequest,
    current_user: CurrentUser = Depends(get_current_user),
    _: None = require_role("viewer"),
) -> DefinitionResolveResponse:
    enforce_model_scope(current_user, str(model_id), project_id=str(project_id))
    if not isinstance(body.term, str) or not body.term.strip():
        return _unavailable("The definition request needs one canonical model term.")
    term = body.term.strip()
    scope: dict[str, Any] = dict(
        project_id=project_id, model_id=model_id, persona_id=body.persona_id,
        deployed_only=True, current_user=current_user,
    )
    query_scope = await requested_query_scope(
        model_id=model_id, persona_id=body.persona_id, fact_group_id=body.fact_group_id,
        model_persona=[f"{model}:{persona}" for model, persona in (body.model_personas or {}).items()] or None,
        model_fact_group=[f"{model}:{group}" for model, group in (body.model_fact_groups or {}).items()] or None,
        expected_deployed_version_id=None, current_user=current_user,
    )
    field_scope = dict(scope, reader_role=None, query_scope=query_scope, include_hidden=False)
    matches: list[tuple[str, Any, str | None]] = []
    matches += [("measure", m, m.effective_description)
                for m in await list_measures(**field_scope) if m.name == term]
    matches += [("dimension", d, d.effective_description)
                for d in await list_dimensions(**field_scope) if d.name == term]
    async with asynccontextmanager(_requested_kpi_scope)(query_scope, current_user):
        matches += [("kpi", k, k.description)
                    for k in await list_kpis(**scope, _=None, exact_name=term) if k.name == term]
    if len(matches) != 1:
        return _unavailable(
            "The deployed model does not expose one unambiguous definition for that term."
        )
    kind, field, text = matches[0]
    if not isinstance(text, str) or not text.strip():
        return _unavailable("The deployed model has no governed definition for that term.")
    return DefinitionResolveResponse(
        decision="execute", definition_id=field.id, definition_kind=kind,
        definition_name=field.name, definition_text=text.strip(),
    )
