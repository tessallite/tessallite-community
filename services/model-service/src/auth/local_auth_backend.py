"""Local email/password auth backend using the ``local_users`` table.

Wraps the existing ``authenticate_user`` function behind the
``AuthBackend`` protocol so it can participate in the auth chain
alongside LDAP, GCP IAM, or other SSO backends.
"""
from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.backend import AuthBackend, UserIdentity
from shared.db.session import get_tenant_db
from src.auth import ntlm_password
from src.auth.local_backend import RECOVERY_PASSWORD_PREFIX, authenticate_user


class LocalAuthBackend:
    """Auth backend backed by the per-tenant ``local_users`` table."""

    name: str = "local"
    checks_password_hash = True

    def __init__(self, *, recovery: bool = False) -> None:
        self._recovery = recovery

    async def authenticate(
        self, *, tenant_id: str, email: str, password: str,
        tenant_session: AsyncSession | None = None, **kwargs: Any,
    ) -> UserIdentity | None:
        session = (
            nullcontext(tenant_session) if tenant_session is not None
            else asynccontextmanager(get_tenant_db)(tenant_id)
        )
        async with session as db:
            if self._recovery:
                user = await authenticate_user(
                    db, email, password.removeprefix(RECOVERY_PASSWORD_PREFIX), recovery=True,
                )
            else:
                user = await authenticate_user(db, email, password)
            if user is None:
                return None
            if not self._recovery:
                await ntlm_password.remember(db, user, password)
            return UserIdentity(
                email=user.email,
                display_name=user.username or user.email,
                groups=[],
                source_backend=self.name,
                raw_claims={"role": user.role, "user_id": str(user.id)},
                recovery_token_version=user.token_version if self._recovery else None,
                local_password_token_version=None if self._recovery else user.token_version,
            )


assert isinstance(LocalAuthBackend(), AuthBackend)
