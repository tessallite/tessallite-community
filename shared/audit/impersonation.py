"""Durable audit of an admitted security simulation."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from shared.audit.logger import audit_required
from shared.auth.middleware import CurrentUser
from shared.security import Principal


async def record_impersonation(
    db: AsyncSession,
    *,
    actor: CurrentUser,
    model_id: UUID,
    project_id: UUID,
    principal: Principal,
    persona_id: UUID | None,
    operation: str,
) -> None:
    """Commit the evidence before the request can use the simulated identity."""
    await audit_required(
        db,
        action="security.impersonation",
        severity="critical",
        actor_id=getattr(actor, "account_id", None),
        actor_email=actor.email,
        target_type="model",
        target_id=model_id,
        detail={
            "project_id": str(project_id),
            "operation": operation,
            "subject": principal.user_identity,
            "roles": sorted(principal.roles),
            "groups": sorted(principal.groups),
            "claim_names": sorted(principal.claims),
            "persona_id": str(persona_id) if persona_id else None,
        },
    )
    await db.commit()
