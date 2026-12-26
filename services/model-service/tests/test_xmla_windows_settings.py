"""Tenant settings for XMLA Windows sign-in (Bug-10554)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import src.api.xmla_windows_settings as xs

pytestmark = pytest.mark.unit


def _admin(tenant="acme"):
    return SimpleNamespace(tenant_id=tenant, email="admin@acme.test", user_id="admin@acme.test", role="admin")


@pytest.fixture
def store(monkeypatch):
    values: dict = {}
    audits: list = []

    class _Db:
        async def execute(self, stmt):
            pass

    async def tenant_db(_slug):
        yield _Db()

    async def get_setting(key, tenant_session=None, tenant_id=None, system_session=None):
        return values.get(key, {xs._DELEGATING: [], xs._NTLM: False, xs.ntlm_password.SETTING: False}[key])

    async def set_setting(key, value, *, actor, tenant_session, tenant_id, tenant_scope):
        assert tenant_scope and tenant_id == "acme"
        values[key] = value

    async def audit_required(_db, **kwargs):
        audits.append(kwargs)

    async def lock_setting(_db):
        return bool(values.get(xs.ntlm_password.SETTING, False))

    monkeypatch.setattr("shared.db.session.get_tenant_db", tenant_db)
    monkeypatch.setattr(xs, "get_setting", get_setting)
    monkeypatch.setattr(xs, "system_snapshot_get", lambda key: values.get(key, False))
    monkeypatch.setattr(xs, "set_setting", set_setting)
    monkeypatch.setattr(xs, "audit_required", audit_required)
    monkeypatch.setattr(xs.ntlm_password, "lock_setting", lock_setting)
    return SimpleNamespace(values=values, audits=audits)


async def test_round_trip_and_audit(store):
    body = xs.XmlaWindowsSettings(
        delegating_accounts=[" svc-pbigw@CORP.EXAMPLE ", ""], ntlm_token_fallback=True,
    )
    saved = await xs.put_xmla_windows_settings("acme", body, current_user=_admin())
    assert saved.delegating_accounts == ["svc-pbigw@CORP.EXAMPLE"]
    assert saved.ntlm_token_fallback is True
    assert saved.deployment_enabled is False
    assert store.values == {
        xs._DELEGATING: ["svc-pbigw@CORP.EXAMPLE"], xs._NTLM: True, xs.ntlm_password.SETTING: False,
    }
    assert store.audits[0]["detail"]["before"] == {
        "delegating_accounts": [], "ntlm_token_fallback": False, "ntlm_password_sign_in": False,
        "deployment_enabled": False,
    }
    read = await xs.get_xmla_windows_settings("acme", current_user=_admin())
    assert read == saved


async def test_deployment_switch_is_read_only_and_reflects_system_setting(store):
    store.values["xmla.windows_auth.enabled"] = True
    read = await xs.get_xmla_windows_settings("acme", current_user=_admin())
    assert read.deployment_enabled is True
    assert "deployment_enabled" not in xs.XmlaWindowsSettings.model_fields
    assert xs.XmlaWindowsSettingsResponse.model_fields["deployment_enabled"].is_required()
    saved = await xs.put_xmla_windows_settings("acme", xs.XmlaWindowsSettings(), current_user=_admin())
    assert saved.deployment_enabled is True
    assert "xmla.windows_auth.enabled" not in {xs._DELEGATING, xs._NTLM, xs.ntlm_password.SETTING}


def test_account_must_be_a_principal():
    with pytest.raises(ValidationError, match="Windows principal"):
        xs.XmlaWindowsSettings(delegating_accounts=["CORP\\svc"])


async def test_another_tenant_is_refused(store):
    with pytest.raises(HTTPException) as exc:
        await xs.get_xmla_windows_settings("other", current_user=_admin())
    assert exc.value.status_code == 403
