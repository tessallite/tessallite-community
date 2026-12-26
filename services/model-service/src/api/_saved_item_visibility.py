"""Read scope for definitions shared with someone other than their owner."""

from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import Depends, HTTPException, Query

from shared.security import RowSecurityCompileError
from src.api._field_surface import parse_model_choices
from src.api._persona_scope import resolve_effective_persona
from src.api._population_scope import effective_row_security_narrows


@dataclass(frozen=True)
class RequestedLibraryScope:
    persona_id: UUID | None
    fact_group_id: UUID | None
    model_persona: list[str] | None
    model_fact_group: list[str] | None


def requested_library_scope(
    persona_id: UUID | None = None,
    fact_group_id: UUID | None = None,
    model_persona: Annotated[list[str] | None, Query()] = None,
    model_fact_group: Annotated[list[str] | None, Query()] = None,
) -> RequestedLibraryScope:
    return RequestedLibraryScope(persona_id, fact_group_id, model_persona, model_fact_group)


LibraryScope = Annotated[RequestedLibraryScope, Depends(requested_library_scope)]


@dataclass(frozen=True)
class SharedItemScope:
    persona_id: str | None
    fact_group_id: str | None
    model_personas: dict[str, str]
    model_fact_groups: dict[str, str]


async def shared_item_scope(
    db, model_id: UUID, current_user, requested: RequestedLibraryScope,
) -> SharedItemScope | None:
    """Saved literals carry no proof of the row population they came from."""
    try:
        persona = await resolve_effective_persona(
            db, current_user=current_user, model_id=model_id, requested_persona_id=requested.persona_id,
        )
        if persona is not None and persona.default_filters:
            return None
        if await effective_row_security_narrows(
            db, model_id=model_id, current_user=current_user,
            bypasses_rls=bool(persona is not None and persona.bypass_row_security),
        ):
            return None
        return SharedItemScope(
            persona_id=str(persona.id) if persona is not None else None,
            fact_group_id=str(requested.fact_group_id) if requested.fact_group_id is not None else None,
            model_personas=parse_model_choices(requested.model_persona),
            model_fact_groups=parse_model_choices(requested.model_fact_group),
        )
    except (HTTPException, RowSecurityCompileError):
        return None
