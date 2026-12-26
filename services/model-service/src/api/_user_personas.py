"""Personas an administrator gives to named users (Bug-19447).

``persona_resolver.get_assigned_personas`` reads these assignments on every
request, so a change applies to the user's next query without a new sign-in.
"""
from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import Model, Persona, PersonaUser, Project
from shared.schemas.domains.auth import AssignablePersona


async def assignable_personas(db: AsyncSession) -> list[AssignablePersona]:
    """Every persona of the tenant, with the accounts it was given to."""
    holders: dict[UUID, list[UUID]] = {}
    for persona_id, user_id in (
        await db.execute(select(PersonaUser.persona_id, PersonaUser.user_id))
    ).all():
        holders.setdefault(persona_id, []).append(user_id)
    rows = (await db.execute(
        select(Persona.id, Persona.name, Model.display_name, Project.display_name)
        .join(Model, Model.id == Persona.model_id)
        .join(Project, Project.id == Model.project_id)
        .order_by(Project.display_name, Model.display_name, Model.id, Persona.name)
    )).all()
    return [
        AssignablePersona(
            id=persona_id, name=name, model_name=model_name, project_name=project_name,
            user_ids=holders.get(persona_id, []),
        )
        for persona_id, name, model_name, project_name in rows
    ]


async def replace_user_personas(
    db: AsyncSession, user_id: UUID, persona_ids: list[UUID],
) -> tuple[list[str], list[str]] | None:
    """Give the account exactly these personas; the caller commits.

    Returns the ids before and after for the audit record, or None when nothing
    changed. The personas are held against deletion until the caller commits.
    """
    wanted = set(persona_ids)
    held = set((await db.execute(
        select(PersonaUser.persona_id).where(PersonaUser.user_id == user_id)
    )).scalars().all())
    if wanted == held:
        return None
    added = wanted - held
    if added:
        found = set((await db.execute(
            select(Persona.id).where(Persona.id.in_(added)).with_for_update(read=True, key_share=True)
        )).scalars().all())
        if found != added:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A selected persona no longer exists. Reload the page and choose again.",
            )
        db.add_all([PersonaUser(persona_id=pid, user_id=user_id) for pid in added])
    if held - wanted:
        await db.execute(delete(PersonaUser).where(
            PersonaUser.user_id == user_id, PersonaUser.persona_id.in_(held - wanted),
        ))
    return sorted(map(str, held)), sorted(map(str, wanted))
