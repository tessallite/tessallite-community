"""Read the effective project defaults used for tenant JIT provisioning."""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.roles import JIT_DEFAULT_ROLE_KEY, normalize_jit_default_role
from shared.db.model_lock import _reject_autocommit
from shared.db.models import ProjectSetting


async def load_jit_default_roles(
    db: AsyncSession, *, excluding_project_id: UUID | None = None,
) -> set[str]:
    configured_role = ProjectSetting.value_json["value"].as_string()
    statement = select(configured_role).where(
        ProjectSetting.key == JIT_DEFAULT_ROLE_KEY,
        configured_role.is_not(None),
    ).distinct()
    if excluding_project_id is not None:
        statement = statement.where(ProjectSetting.project_id != excluding_project_id)

    result = await db.execute(statement)
    return {normalize_jit_default_role(role) for role in result.scalars()}


async def lock_jit_default_import(db: AsyncSession) -> None:
    """Serialize default-setting imports through the tenant transaction's commit."""
    await _reject_autocommit(db)
    await db.execute(select(func.pg_advisory_xact_lock(
        func.hashtext(JIT_DEFAULT_ROLE_KEY), func.hashtext(func.current_schema()),
    )))
