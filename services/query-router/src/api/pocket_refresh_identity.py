"""Resolve the signed pocket refresh context through the normal persona owner."""
from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException

from shared.auth.middleware import CurrentServiceUser, CurrentUser
from shared.auth.service_principal import SCOPE_POCKET_REFRESH
from shared.db.models import LocalUser
from shared.security.predicate_compiler import (
    POCKET_IDP_SUBJECT_REASON, pocket_creator_requires_idp_subject,
)
from shared.security.persona_resolver import load_technical_persona
from src.security.persona_gate import resolve_execution_persona


async def pocket_refresh_subject(db, service_user: CurrentUser, model_id: str):
    """Return the live creator and persona; ordinary service calls return None."""
    if not (
        isinstance(service_user, CurrentServiceUser)
        and service_user.service_principal == "pocket-refresh"
        and SCOPE_POCKET_REFRESH in service_user.service_scopes
        and service_user.pocket_creator_context
    ):
        return None

    creator_id = service_user.pocket_creator_id
    if creator_id is None:
        technical = await load_technical_persona(db, UUID(str(model_id)))
        if technical is None:
            raise HTTPException(status_code=403, detail="Technical pocket creator persona is unavailable")
        persona = await resolve_execution_persona(
            db, current_user=service_user, model_id=model_id,
            requested_persona_id=technical.id,
        )
        if await pocket_creator_requires_idp_subject(db, UUID(str(model_id)), persona):
            raise HTTPException(
                status_code=403,
                detail=POCKET_IDP_SUBJECT_REASON,
            )
        return service_user, persona

    creator = await db.get(LocalUser, UUID(creator_id))
    if creator is None or not creator.is_active:
        raise HTTPException(status_code=403, detail="Pocket creator account was deleted or disabled")

    effective_user = CurrentUser(
        user_id=creator.email, tenant_id=service_user.tenant_id,
        email=creator.email, role=creator.role, roles=[creator.role],
    )
    persona = await resolve_execution_persona(
        db, current_user=effective_user, model_id=model_id,
        requested_persona_id=None,
    )
    # A scheduled refresh has no current IdP token. Never infer missing group or
    # claim membership from the last login and accidentally widen the build.
    # A persona that explicitly bypasses row security needs no such subject.
    if await pocket_creator_requires_idp_subject(db, UUID(str(model_id)), persona):
        raise HTTPException(
            status_code=403,
            detail=POCKET_IDP_SUBJECT_REASON,
        )
    return effective_user, persona
