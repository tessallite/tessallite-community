"""Invalidate model caches on every replica when a policy edit commits."""

from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import Model


async def bump_security_epoch(db: AsyncSession, model_id: UUID) -> None:
    """Advance the live cache identity in the policy writer's transaction."""
    await db.execute(
        update(Model)
        .where(Model.id == model_id)
        .values(security_epoch=Model.security_epoch + 1)
    )
