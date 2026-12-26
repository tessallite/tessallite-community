"""Tenant settings for XMLA Windows sign-in (Bug-10554).

A tenant administrator chooses which Windows accounts may send
``EffectiveUserName`` (the on-premises data gateway's service account) and
whether NTLM sign-in with personal access tokens, or with a local account's
password (Bug-12522), is accepted. All are
registry settings (``xmla.windows_auth.*``); the deployment-wide switch
``xmla.windows_auth.enabled`` stays in System settings.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from shared.audit.logger import audit_required
from shared.config.bootstrap import system_snapshot_get
from shared.config.resolver import get_setting, set_setting
from src.api.tenants import _resolve_calendar_target_tenant as _resolve_target_tenant
from src.auth import ntlm_password
from src.auth.middleware import CurrentUser, require_tenant_admin

router = APIRouter(prefix="/tenants", tags=["tenants"])

_DELEGATING = "xmla.windows_auth.delegating_accounts"
_NTLM = "xmla.windows_auth.ntlm_token_fallback"


class XmlaWindowsSettings(BaseModel):
    delegating_accounts: list[str] = Field(default_factory=list, max_length=50)
    ntlm_token_fallback: bool = False
    ntlm_password_sign_in: bool = False

    @field_validator("delegating_accounts")
    @classmethod
    def _principals(cls, value: list[str]) -> list[str]:
        cleaned = []
        for item in value:
            name = item.strip()
            if not name:
                continue
            if "@" not in name or len(name) > 256:
                raise ValueError(f"{name!r} is not a Windows principal (user@REALM)")
            cleaned.append(name)
        return cleaned


class XmlaWindowsSettingsResponse(XmlaWindowsSettings):
    deployment_enabled: bool


async def _read(db, tenant_id: str) -> XmlaWindowsSettingsResponse:
    return XmlaWindowsSettingsResponse(
        deployment_enabled=bool(system_snapshot_get("xmla.windows_auth.enabled")),
        delegating_accounts=await get_setting(_DELEGATING, tenant_session=db, tenant_id=tenant_id) or [],
        ntlm_token_fallback=bool(await get_setting(_NTLM, tenant_session=db, tenant_id=tenant_id)),
        ntlm_password_sign_in=bool(
            await get_setting(ntlm_password.SETTING, tenant_session=db, tenant_id=tenant_id)
        ),
    )


@router.get("/{tenant_id}/xmla-windows-auth", response_model=XmlaWindowsSettingsResponse)
async def get_xmla_windows_settings(
    tenant_id: str,
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> XmlaWindowsSettingsResponse:
    from shared.db.session import get_tenant_db

    target = _resolve_target_tenant(tenant_id, current_user)
    async for db in get_tenant_db(target):
        return await _read(db, target)
    raise HTTPException(status_code=500, detail="DB session exhausted")


@router.put("/{tenant_id}/xmla-windows-auth", response_model=XmlaWindowsSettingsResponse)
async def put_xmla_windows_settings(
    tenant_id: str,
    body: XmlaWindowsSettings,
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> XmlaWindowsSettingsResponse:
    from shared.db.session import get_tenant_db

    target = _resolve_target_tenant(tenant_id, current_user)
    actor = current_user.email or current_user.user_id
    async for db in get_tenant_db(target):
        before = await _read(db, target)
        await audit_required(
            db, action="settings.update", severity="warn",
            actor_email=actor, target_type="tenant_setting", target_name=target,
            detail={
                "setting": "xmla.windows_auth",
                "before": before.model_dump(),
                "after": body.model_dump(),
            },
        )
        await set_setting(
            _DELEGATING, body.delegating_accounts, actor=actor,
            tenant_session=db, tenant_id=target, tenant_scope=True,
        )
        await set_setting(
            _NTLM, body.ntlm_token_fallback, actor=actor,
            tenant_session=db, tenant_id=target, tenant_scope=True,
        )
        try:
            await ntlm_password.lock_setting(db)
            if not body.ntlm_password_sign_in:
                # Delete before set_setting commits, including retries of an
                # already-disabled setting that may still have retained hashes.
                await ntlm_password.forget_all(db)
            await set_setting(
                ntlm_password.SETTING, body.ntlm_password_sign_in, actor=actor,
                tenant_session=db, tenant_id=target, tenant_scope=True,
            )
        except Exception:
            await db.rollback()
            raise
        return await _read(db, target)
    raise HTTPException(status_code=500, detail="DB session exhausted")
