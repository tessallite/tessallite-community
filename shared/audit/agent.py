"""Transactional management events. Never include prompts, URLs or credentials."""
from uuid import UUID

from shared.audit.logger import audit_required


async def audit_management(db, user, project_id: UUID, action: str, target_id: UUID | None = None, **detail):
    await audit_required(
        db, action=action, severity="warn",
        actor_email=getattr(user, "email", None) or str(user.user_id),
        target_type=action.split(".")[0], target_id=target_id or project_id,
        detail={"project_id": str(project_id), **detail},
    )
