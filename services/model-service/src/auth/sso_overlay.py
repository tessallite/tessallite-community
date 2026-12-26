"""Per-request tenant SSO overlay (G-021-02).

Tenant-admin IdP settings live in ``tenant_settings`` key ``sso.config``.
Login/callback handlers bind that document onto a ContextVar for the request
so OIDC/SAML backends read tenant issuer/metadata instead of only process env.
"""
from __future__ import annotations

from contextlib import aclosing, asynccontextmanager
from contextvars import ContextVar
from typing import Any, AsyncIterator

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import TenantSetting

SSO_CONFIG_KEY = "sso.config"

_overlay: ContextVar[dict[str, Any]] = ContextVar("sso_overlay", default={})


def current_overlay() -> dict[str, Any]:
    return _overlay.get() or {}


async def read_sso_overlay(db: AsyncSession) -> dict[str, Any]:
    result = await db.execute(select(TenantSetting).where(TenantSetting.key == SSO_CONFIG_KEY))
    row = result.scalar_one_or_none()
    return dict(row.value_json) if row is not None else {}


async def load_tenant_overlay(tenant_id: str) -> dict[str, Any]:
    from shared.db.session import get_tenant_db

    async with aclosing(get_tenant_db(tenant_id)) as sessions:
        db = await anext(sessions)
        return await read_sso_overlay(db)


@asynccontextmanager
async def overlay_context(overlay: dict[str, Any] | None) -> AsyncIterator[dict[str, Any]]:
    ov = overlay or {}
    token = _overlay.set(ov)
    try:
        yield ov
    finally:
        _overlay.reset(token)


@asynccontextmanager
async def tenant_sso_overlay(tenant_id: str) -> AsyncIterator[dict[str, Any]]:
    ov = await load_tenant_overlay(tenant_id)
    async with overlay_context(ov):
        yield ov
