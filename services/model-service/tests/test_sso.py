"""Tests for Block B — SAML/OIDC SSO and group-to-role mapping."""
from __future__ import annotations

import logging
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import httpx

from shared.auth import browser_logout
from shared.auth.backend import UserIdentity
from shared.auth.jwt import decode_access_token
from src.main import app
from src.auth.middleware import CurrentUser, get_current_user, require_tenant_admin
from .conftest import (
    TEST_TENANT,
    TEST_USER_ID,
    NOW,
    async_gen_from,
    make_mock_db,
)

pytestmark = pytest.mark.unit

# Parametrize values are part of the test ids; parallel workers must collect
# the same ids, so a project id here is fixed rather than generated.
_PARAM_PROJECT_ID = "3f5b8c1e-2a4d-4e6f-9b0a-7c1d2e3f4a5b"


@pytest.fixture(autouse=True)
def _isolate_browser_session_store(monkeypatch):
    monkeypatch.setattr(browser_logout, "begin_session", AsyncMock())
    monkeypatch.setattr("src.api.auth.require_active_tenant", AsyncMock())


def _browser_access_token(response):
    sid = browser_logout.session_id(response.cookies[browser_logout.CSRF_COOKIE])
    return response.cookies[browser_logout.access_cookie(sid)]


@pytest.fixture(autouse=True)
def _empty_sso_overlay(monkeypatch):
    async def _empty(_tid: str) -> dict:
        return {}
    monkeypatch.setattr("src.auth.sso_overlay.load_tenant_overlay", _empty)


# Bug-6307: the SSO callback origin is no longer reconstructed from
# client-supplied Host / X-Forwarded-Host headers. The autouse
# ``configure_public_base_url`` fixture in conftest.py makes every route test
# run as a correctly configured deployment; the guard itself is covered in
# test_sso_base_url_injection.py.


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _saml_result(identity, assertion_id: str = "assert-1", not_on_or_after=None):
    """F-021-03: wrap a UserIdentity in the SamlAssertionResult that
    process_saml_response now returns (identity + replay-ledger fields)."""
    from src.auth.saml_backend import SamlAssertionResult
    return SamlAssertionResult(
        identity=identity,
        assertion_id=assertion_id,
        not_on_or_after=not_on_or_after,
    )


def _admin_override():
    user = CurrentUser(
        user_id=TEST_USER_ID, tenant_id=TEST_TENANT,
        email=TEST_USER_ID, role="tenant_admin",
    )
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[require_tenant_admin] = lambda: user
    return user


def _clear_overrides():
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(require_tenant_admin, None)


# ---------------------------------------------------------------------------
# Auth backends discovery
# ---------------------------------------------------------------------------

class TestBackendsDiscovery:

    @pytest.mark.asyncio
    async def test_list_backends_default(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as ac:
            resp = await ac.get("/api/v1/auth/backends")
        assert resp.status_code == 200
        data = resp.json()
        assert "backends" in data
        assert isinstance(data["saml_enabled"], bool)
        assert isinstance(data["oidc_enabled"], bool)

    @pytest.mark.asyncio
    async def test_list_backends_with_saml_oidc(self):
        settings = MagicMock()
        settings.AUTH_BACKENDS = "local,saml,oidc"
        settings.SAML_IDP_METADATA_URL = "https://idp.example/metadata"
        settings.SAML_IDP_METADATA_XML = ""
        settings.OIDC_ISSUER = "https://issuer.example"
        settings.OIDC_CLIENT_ID = "client"
        settings.OIDC_CLIENT_SECRET = "tenant-secret"
        with (
            patch("shared.config.settings.get_settings", return_value=settings),
            patch("src.auth.saml_backend.get_settings", return_value=settings),
            patch("src.auth.oidc_backend.get_settings", return_value=settings),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as ac:
                resp = await ac.get("/api/v1/auth/backends")
        assert resp.status_code == 200
        data = resp.json()
        assert data["saml_enabled"] is True
        assert data["oidc_enabled"] is True


# ---------------------------------------------------------------------------
# SAML endpoints
# ---------------------------------------------------------------------------

class TestSamlEndpoints:

    @pytest.mark.asyncio
    async def test_saml_metadata_not_configured(self):
        with patch("src.auth.saml_backend.get_settings") as mock_s:
            s = MagicMock()
            s.SAML_IDP_METADATA_URL = ""
            s.SAML_IDP_METADATA_XML = ""
            mock_s.return_value = s
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as ac:
                resp = await ac.get("/api/v1/auth/saml/metadata")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_saml_login_not_configured(self):
        from src.api import sso as sso_api

        with (
            patch("src.auth.saml_backend.get_settings") as mock_s,
            patch("src.api.sso.load_tenant_overlay", AsyncMock(return_value={
                "signin_link_hash": sso_api._hash_signin_key("link-key"),
            })),
            patch("src.api.sso.create_state", new_callable=AsyncMock,
                  return_value=("st", "n", "on", "cv")),
            # F-021-03: an unconfigured backend fails the build; the just-created
            # orphan state is discarded. Patch the discard so it doesn't touch
            # the system DB in this unit test.
            patch("src.api.sso.discard_state", new_callable=AsyncMock),
        ):
            s = MagicMock()
            s.SAML_IDP_METADATA_URL = ""
            s.SAML_IDP_METADATA_XML = ""
            mock_s.return_value = s
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                follow_redirects=False,
            ) as ac:
                ac.cookies.set(sso_api._SIGNIN_COOKIE, "state.nonce")
                grant = ("acme", None, sso_api._hash_signin_key("link-key"), None)
                with patch("src.api.sso.consume_state", AsyncMock(return_value=grant)):
                    resp = await ac.get("/api/v1/auth/saml/login?tenant_id=acme")
        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_saml_acs_invalid_state(self):
        with patch("src.api.sso.consume_state", new_callable=AsyncMock, return_value=None):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as ac:
                resp = await ac.post(
                    "/api/v1/auth/saml/acs",
                    data={"SAMLResponse": "invalid", "RelayState": "bad-state"},
                )
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_saml_acs_success(self):
        identity = UserIdentity(
            email="saml-user@corp.com", display_name="SAML User",
            groups=["engineers"], source_backend="saml", raw_claims={},
        )
        db = _make_sso_db([])

        state_key = "test-state-saml"

        with (
            patch("src.api.sso.consume_state", new_callable=AsyncMock,
                  return_value=("acme", None, "req-1", None)),
            patch("src.api.sso.process_saml_response",
                  return_value=_saml_result(identity)),
            patch("src.api.sso.record_assertion_or_reject",
                  new_callable=AsyncMock, return_value=True),
            patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
            patch("src.auth.jit.hash_password", return_value="$2b$12$fakehash"),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                follow_redirects=False,
            ) as ac:
                resp = await ac.post(
                    "/api/v1/auth/saml/acs",
                    data={"SAMLResponse": "valid-assertion", "RelayState": state_key},
                )

        assert resp.status_code == 302
        location = resp.headers["location"]
        assert "/sso/callback" in location
        assert "token=" not in location, "token must not leak in redirect URL"
        assert _browser_access_token(resp), "access_token cookie must be set"

    @pytest.mark.asyncio
    async def test_saml_acs_denies_unadmitted_external_identity(self):
        identity = UserIdentity(
            email="outsider@corp.com", display_name="Outsider",
            groups=[], source_backend="saml", raw_claims={},
        )
        db = make_mock_db()
        no_row = MagicMock()
        no_row.scalar_one_or_none.return_value = None
        no_row.first.return_value = None
        db.execute = AsyncMock(return_value=no_row)

        with (
            patch("src.api.sso.consume_state", new_callable=AsyncMock,
                  return_value=("acme", None, "req-1", None)),
            patch("src.api.sso.process_saml_response",
                  return_value=_saml_result(identity)),
            patch("src.api.sso.record_assertion_or_reject",
                  new_callable=AsyncMock, return_value=True),
            patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                follow_redirects=False,
            ) as ac:
                resp = await ac.post(
                    "/api/v1/auth/saml/acs",
                    data={"SAMLResponse": "valid-assertion", "RelayState": "state"},
                )

        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# OIDC endpoints
# ---------------------------------------------------------------------------

class TestOidcEndpoints:

    @pytest.mark.asyncio
    async def test_oidc_login_not_configured(self):
        from src.api import sso as sso_api

        with (
            patch("src.api.sso.load_tenant_overlay", AsyncMock(return_value={
                "signin_link_hash": sso_api._hash_signin_key("link-key"),
            })),
            patch("src.api.sso._oidc_configured", return_value=False),
            patch("src.auth.oidc_backend.get_settings") as mock_s,
            patch("src.api.sso.create_state", new_callable=AsyncMock,
                  return_value=("st", "n", "on", "cv")),
            patch("src.api.sso.discard_state", new_callable=AsyncMock) as mock_discard,
        ):
            s = MagicMock()
            s.OIDC_ISSUER = ""
            s.OIDC_CLIENT_ID = ""
            mock_s.return_value = s
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                follow_redirects=False,
            ) as ac:
                ac.cookies.set(sso_api._SIGNIN_COOKIE, "state.nonce")
                grant = ("acme", None, sso_api._hash_signin_key("link-key"), None)
                with patch("src.api.sso.consume_state", AsyncMock(return_value=grant)):
                    resp = await ac.get("/api/v1/auth/oidc/login?tenant_id=acme")
        assert resp.status_code == 404
        # Not-configured fails closed before create_state, so there is no
        # orphan row to discard (same as SAML login not-configured).
        mock_discard.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_oidc_callback_invalid_state(self):
        with patch("src.api.sso.consume_state", new_callable=AsyncMock, return_value=None):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as ac:
                resp = await ac.get("/api/v1/auth/oidc/callback?code=abc&state=bad-state")
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_oidc_callback_success(self):
        identity = UserIdentity(
            email="oidc-user@corp.com", display_name="OIDC User",
            groups=["devops"], source_backend="oidc", raw_claims={},
        )
        db = _make_sso_db([])

        state_key = "test-state-oidc"

        with (
            patch("src.api.sso.consume_state", new_callable=AsyncMock,
                  return_value=("acme", None, None, "cv-oidc")),
            patch("src.api.sso.exchange_code", new_callable=AsyncMock, return_value=identity),
            patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
            patch("src.auth.jit.hash_password", return_value="$2b$12$fakehash"),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                follow_redirects=False,
            ) as ac:
                resp = await ac.get(f"/api/v1/auth/oidc/callback?code=test-code&state={state_key}")

        assert resp.status_code == 302
        location = resp.headers["location"]
        assert "/sso/callback" in location
        assert "token=" not in location, "token must not leak in redirect URL"
        assert _browser_access_token(resp), "access_token cookie must be set"


    @pytest.mark.asyncio
    @pytest.mark.parametrize("path,patched", [
        ("/api/v1/auth/oidc/callback?code=c&state=s", "src.api.sso.exchange_code"),
        ("/api/v1/auth/saml/acs", "src.api.sso.process_saml_response"),
    ])
    async def test_a_refused_identity_shows_its_reason_and_admits_nobody(self, path, patched):
        """The person signing in reads why the provider's answer cannot be
        used; the failure is audited and no account is adopted (Bug-14262)."""
        from shared.auth.backend import IdentityRefused

        reason = "The identity provider has not verified this e-mail address."
        db = make_mock_db()
        audit_mock, jit_mock = AsyncMock(), AsyncMock()
        with (
            patch("src.api.sso.consume_state", new_callable=AsyncMock, return_value=("acme", None, None, None)),
            patch(patched, side_effect=IdentityRefused(reason)),
            patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
            patch("src.api.sso.audit", audit_mock),
            patch("src.api.sso.jit_adopt_user", jit_mock),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
            ) as ac:
                if "saml" in path:
                    resp = await ac.post(path, data={"SAMLResponse": "x", "RelayState": "s"})
                else:
                    resp = await ac.get(path)

        assert (resp.status_code, resp.json()["detail"]) == (401, reason)
        assert audit_mock.await_args.kwargs["detail"]["reason"] == "identity_refused"
        jit_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# JIT with group-to-role mapping
# ---------------------------------------------------------------------------

class TestJitGroupMapping:

    @pytest.mark.asyncio
    async def test_resolve_group_role_with_match(self):
        from src.auth.jit import resolve_group_role
        db = make_mock_db()
        mapping = types.SimpleNamespace(
            id=uuid.uuid4(), idp_group_name="engineers",
            project_id=None, role="model_technical",
        )
        result = MagicMock()
        result.scalars.return_value.all.return_value = [mapping]
        db.execute = AsyncMock(return_value=result)

        role = await resolve_group_role(db, ["engineers"])
        assert role == "model_technical"

    @pytest.mark.asyncio
    async def test_resolve_group_role_no_match(self):
        from src.auth.jit import resolve_group_role
        db = make_mock_db()
        result = MagicMock()
        result.scalars.return_value.all.return_value = []
        db.execute = AsyncMock(return_value=result)

        role = await resolve_group_role(db, ["unknown-group"])
        assert role is None

    @pytest.mark.asyncio
    async def test_resolve_group_role_empty_groups(self):
        from src.auth.jit import resolve_group_role
        db = make_mock_db()
        role = await resolve_group_role(db, [])
        assert role is None

    @pytest.mark.asyncio
    async def test_resolve_group_role_highest_wins(self):
        from src.auth.jit import resolve_group_role
        db = make_mock_db()
        mappings = [
            types.SimpleNamespace(id=uuid.uuid4(), idp_group_name="viewers", project_id=None, role="viewer"),
            types.SimpleNamespace(id=uuid.uuid4(), idp_group_name="admins", project_id=None, role="admin"),
        ]
        result = MagicMock()
        result.scalars.return_value.all.return_value = mappings
        db.execute = AsyncMock(return_value=result)

        role = await resolve_group_role(db, ["viewers", "admins"])
        assert role == "admin"

    @pytest.mark.asyncio
    async def test_jit_uses_default_for_a_legacy_unscoped_modeller_mapping(self):
        from src.auth.jit import jit_adopt_user
        db = make_mock_db()

        user_result = MagicMock()
        user_result.scalar_one_or_none.return_value = None

        mapping = types.SimpleNamespace(
            id=uuid.uuid4(), idp_group_name="eng", project_id=None, role="modeler",
        )
        group_result = MagicMock()
        group_result.scalars.return_value.all.return_value = [mapping]

        setting_result = MagicMock()
        setting_result.scalar_one_or_none.return_value = None
        empty_bindings = MagicMock()
        empty_bindings.scalars.return_value.all.return_value = []
        revoke_scan = MagicMock()
        revoke_scan.scalars.return_value.all.return_value = []
        # The group-binding plan (project mappings, the user's bindings) runs
        # before the locks and again in the sync; no project mapping matches.
        db.execute = AsyncMock(side_effect=[
            empty_bindings, empty_bindings, user_result, group_result,
            user_result, MagicMock(),  # first admission: no account, mapped group
            setting_result,  # sign-in settings: no tenant default role
            setting_result,  # imported project defaults: none
            empty_bindings, revoke_scan,
        ])

        async def _refresh(obj):
            obj.id = uuid.uuid4()
            obj.created_at = NOW
        db.refresh = _refresh

        identity = UserIdentity(
            email="eng@corp.com", display_name="Engineer",
            groups=["eng"], source_backend="oidc", raw_claims={},
        )

        with patch("src.auth.jit.hash_password", return_value="$2b$12$fakehash"):
            user, role = await jit_adopt_user(db, identity, "acme")

        assert role == "viewer"
        assert user.role == "viewer"

    @pytest.mark.asyncio
    async def test_jit_adopt_tenant_wide_admin_elevates_to_tenant_admin(self):
        """F-021-03: a tenant-wide ``admin`` group mapping grants real access by
        elevating the user to ``tenant_admin`` (which require_role honours),
        instead of a cosmetic ``admin`` string that no check recognises."""
        from src.auth.jit import jit_adopt_user
        db = make_mock_db()

        user_result = MagicMock()
        user_result.scalar_one_or_none.return_value = None
        mapping = types.SimpleNamespace(
            id=uuid.uuid4(), idp_group_name="admins", project_id=None, role="admin",
        )
        group_result = MagicMock()
        group_result.scalars.return_value.all.return_value = [mapping]
        empty_bindings = MagicMock()
        empty_bindings.scalars.return_value.all.return_value = []
        # Bug-6666: the new-user tenant_admin path now emits an audit event
        # via _audit_sso_reconcile, which calls audit() -> _get_audit_level()
        # (one db.execute for the TenantSetting lookup).
        audit_level_result = MagicMock()
        audit_level_result.scalar_one_or_none.return_value = None
        # Bug-6303: trailing sso_group revocation scan (empty).
        revoke_scan = MagicMock()
        revoke_scan.scalars.return_value.all.return_value = []
        db.execute = AsyncMock(
            side_effect=[
                empty_bindings, empty_bindings,  # group-binding plan before the locks
                user_result, group_result,
                user_result, MagicMock(),  # first admission: no account, mapped group
                audit_level_result,  # Bug-6666: audit level query
                empty_bindings, revoke_scan,
            ]
        )

        async def _refresh(obj):
            obj.id = uuid.uuid4()
            obj.created_at = NOW
        db.refresh = _refresh

        identity = UserIdentity(
            email="boss@corp.com", display_name="Boss",
            groups=["admins"], source_backend="oidc", raw_claims={},
        )
        with patch("src.auth.jit.hash_password", return_value="$2b$12$fakehash"):
            user, role = await jit_adopt_user(db, identity, "acme")
        assert role == "tenant_admin"
        assert user.role == "tenant_admin"
        from shared.db.models import AuditEvent
        events = [call.args[0] for call in db.add.call_args_list
                  if isinstance(call.args[0], AuditEvent)]
        grants = [event for event in events if event.action == "user.sso_role_reconcile"]
        assert len(grants) == 1
        assert grants[0].severity == "critical"
        assert grants[0].detail == {
            "outcome": "grant", "from_role": "(new_user)",
            "to_role": "tenant_admin", "reason": "idp_group_membership_change",
        }

    @pytest.mark.asyncio
    async def test_jit_adopt_project_scoped_mapping_creates_binding(self):
        """F-021-03: a project-scoped group mapping materialises a real
        ``UserAccessBinding`` so the SSO user actually gains the mapped role on
        that project — previously these rows were stored but never consulted."""
        from src.auth.jit import jit_adopt_user
        from shared.db.models import UserAccessBinding
        db = make_mock_db()
        project_id = uuid.uuid4()

        user_result = MagicMock()
        user_result.scalar_one_or_none.return_value = None
        # Tenant-wide resolution: no tenant-wide mapping matches.
        tenant_group_result = MagicMock()
        tenant_group_result.scalars.return_value.all.return_value = []
        setting_result = MagicMock()
        setting_result.scalar_one_or_none.return_value = None
        # Project-scoped binding sync: one project-scoped modeler mapping.
        proj_mapping = types.SimpleNamespace(
            id=uuid.uuid4(), idp_group_name="eng", project_id=project_id, role="modeler",
        )
        proj_mappings_result = MagicMock()
        proj_mappings_result.scalars.return_value.all.return_value = [proj_mapping]
        # The user's bindings: none, so the plan creates one on that project.
        no_bindings = MagicMock()
        no_bindings.scalars.return_value.all.return_value = []

        # The plan runs before the locks (to name the project to lock) and
        # again in the sync; between them the account and its default role.
        db.execute = AsyncMock(side_effect=[
            proj_mappings_result, no_bindings,
            user_result, tenant_group_result,
            user_result, MagicMock(),  # first admission: no account, mapped group
            setting_result,  # sign-in settings: no tenant default role
            setting_result,  # imported project defaults: none
            proj_mappings_result, no_bindings,
        ])

        async def _refresh(obj):
            obj.id = uuid.uuid4()
            obj.created_at = NOW
        db.refresh = _refresh

        identity = UserIdentity(
            email="eng2@corp.com", display_name="Eng2",
            groups=["eng"], source_backend="oidc", raw_claims={},
        )
        with patch("src.auth.jit.hash_password", return_value="$2b$12$fakehash"):
            await jit_adopt_user(db, identity, "acme")

        added_bindings = [
            c.args[0] for c in db.add.call_args_list
            if isinstance(c.args[0], UserAccessBinding)
        ]
        assert len(added_bindings) == 1
        b = added_bindings[0]
        assert str(b.project_id) == str(project_id)
        assert b.role == "modeler"
        assert b.model_id is None
        assert b.user_identity == "eng2@corp.com"
        # Bug-6303: group-materialised bindings are stamped sso_group so they
        # can be reconciled/revoked on de-provisioning without touching manual
        # grants.
        assert b.source == "sso_group"

    @pytest.mark.asyncio
    async def test_jit_adopt_fallback_default_role(self):
        from src.auth.jit import jit_adopt_user
        db = make_mock_db()

        user_result = MagicMock()
        user_result.scalar_one_or_none.return_value = None

        setting_result = MagicMock()
        setting_result.scalar_one_or_none.return_value = None

        no_rows = MagicMock()
        no_rows.scalars.return_value.all.return_value = []
        # The admitted group maps to no account role. Sign-in settings, then
        # imported project defaults: neither sets a default role.
        db.execute = AsyncMock(side_effect=[
            no_rows, no_rows, user_result, no_rows,
            user_result, MagicMock(),  # first admission: no account, mapped group
            setting_result, setting_result, no_rows, no_rows,
        ])

        async def _refresh(obj):
            obj.id = uuid.uuid4()
            obj.created_at = NOW
        db.refresh = _refresh

        identity = UserIdentity(
            email="nogroup@corp.com", display_name="No Group",
            groups=["staff"], source_backend="saml", raw_claims={},
        )

        with patch("src.auth.jit.hash_password", return_value="$2b$12$fakehash"):
            user, role = await jit_adopt_user(db, identity, "acme")

        assert role == "viewer"
        from shared.db.models import AuditEvent
        assert not any(isinstance(call.args[0], AuditEvent)
                       and call.args[0].action == "user.sso_role_reconcile"
                       for call in db.add.call_args_list)


# ---------------------------------------------------------------------------
# Group mappings CRUD API
# ---------------------------------------------------------------------------

class TestGroupMappingsApi:

    @pytest.mark.asyncio
    async def test_list_empty(self):
        _admin_override()
        db = make_mock_db()
        try:
            with patch("src.api.group_mappings.get_tenant_db", async_gen_from(db)):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                ) as ac:
                    resp = await ac.get("/api/v1/admin/group-mappings")
            assert resp.status_code == 200
            assert resp.json() == []
        finally:
            _clear_overrides()

    @pytest.mark.asyncio
    async def test_create_mapping(self):
        _admin_override()
        db = make_mock_db()

        existing_result = MagicMock()
        existing_result.scalar_one_or_none.return_value = None

        audit_result = MagicMock()
        audit_result.scalar_one_or_none.return_value = None

        db.execute = AsyncMock(side_effect=[existing_result, audit_result])

        async def _refresh(obj):
            obj.id = uuid.uuid4()
            obj.created_at = NOW
        db.refresh = _refresh

        try:
            with patch("src.api.group_mappings.get_tenant_db", async_gen_from(db)):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                ) as ac:
                    resp = await ac.post(
                        "/api/v1/admin/group-mappings",
                        json={"idp_group_name": "CN=Data Engineers,OU=Teams,DC=Example,DC=com", "role": "model_technical"},
                    )
            assert resp.status_code == 201
            assert resp.json()["idp_group_name"] == "CN=Data Engineers,OU=Teams,DC=Example,DC=com"
            assert resp.json()["role"] == "model_technical"
        finally:
            _clear_overrides()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["", "  \t "])
    @pytest.mark.parametrize("project_id", [None, _PARAM_PROJECT_ID])
    async def test_blank_group_cannot_create_a_mapping(self, name, project_id):
        _admin_override()
        db = make_mock_db()
        try:
            with patch("src.api.group_mappings.get_tenant_db", async_gen_from(db)):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                ) as client:
                    response = await client.post("/api/v1/admin/group-mappings", json={
                        "idp_group_name": name, "project_id": project_id,
                        "role": "modeler" if project_id else "viewer",
                    })
            assert response.status_code == 422
            assert response.json()["detail"][0]["loc"][-1] == "idp_group_name"
            db.add.assert_not_called()
            db.commit.assert_not_awaited()
        finally:
            _clear_overrides()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("role", "project_id"), [
        ("superadmin", None), ("modeler", None), ("model_technical", _PARAM_PROJECT_ID),
    ])
    async def test_create_mapping_invalid_role(self, role, project_id):
        _admin_override()
        db = make_mock_db()
        try:
            with patch("src.api.group_mappings.get_tenant_db", async_gen_from(db)):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                ) as ac:
                    resp = await ac.post(
                        "/api/v1/admin/group-mappings",
                        json={"idp_group_name": "eng", "role": role, "project_id": project_id},
                    )
            assert resp.status_code == 400
        finally:
            _clear_overrides()

    @pytest.mark.asyncio
    async def test_delete_mapping(self):
        _admin_override()
        db = make_mock_db()

        mapping = types.SimpleNamespace(
            id=uuid.uuid4(), idp_group_name="old-group",
            project_id=None, role="viewer",
        )
        db.get = AsyncMock(return_value=mapping)

        audit_result = MagicMock()
        audit_result.scalar_one_or_none.return_value = None
        db.execute = AsyncMock(return_value=audit_result)

        try:
            with patch("src.api.group_mappings.get_tenant_db", async_gen_from(db)):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                ) as ac:
                    resp = await ac.delete(f"/api/v1/admin/group-mappings/{mapping.id}")
            assert resp.status_code == 204
        finally:
            _clear_overrides()

    @pytest.mark.asyncio
    async def test_update_mapping(self):
        _admin_override()
        db = make_mock_db()

        mapping = types.SimpleNamespace(
            id=uuid.uuid4(), idp_group_name="eng",
            project_id=None, role="viewer", created_at=NOW,
        )
        db.get = AsyncMock(return_value=mapping)

        audit_result = MagicMock()
        audit_result.scalar_one_or_none.return_value = None
        db.execute = AsyncMock(return_value=audit_result)

        async def _refresh(obj):
            pass
        db.refresh = _refresh

        try:
            with patch("src.api.group_mappings.get_tenant_db", async_gen_from(db)):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                ) as ac:
                    resp = await ac.put(
                        f"/api/v1/admin/group-mappings/{mapping.id}",
                        json={"role": "admin"},
                    )
            assert resp.status_code == 200
            assert resp.json()["role"] == "admin"
        finally:
            _clear_overrides()


# ---------------------------------------------------------------------------
# Auth chain registration
# ---------------------------------------------------------------------------

class TestAuthChainRegistration:

    def test_saml_oidc_not_added_to_credential_chain(self):
        with patch("src.auth.chain.get_settings") as mock_s:
            s = MagicMock()
            s.AUTH_BACKENDS = "local,saml,oidc"
            mock_s.return_value = s

            from src.auth.chain import _build_backends
            backends = _build_backends()
            names = [b.name for b in backends]
            assert "local" in names
            assert "saml" not in names
            assert "oidc" not in names


# ---------------------------------------------------------------------------
# Async generator helper (same as conftest)
# ---------------------------------------------------------------------------

async def _yield(value):
    yield value


class TestModelTechnicalGrantPath:
    """H-1 (B1 deep review): the model_technical audience role must be
    grantable — through the SSO group-mapping API here, and through the
    local-user role validator (see test_auth.py)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("role", "project_id"), [
        ("model_technical", None), ("model_viewer", _PARAM_PROJECT_ID),
    ])
    async def test_create_mapping_accepts_supported_role(self, role, project_id):
        _admin_override()
        db = make_mock_db()
        db.get = AsyncMock(return_value=object())

        existing_result = MagicMock()
        existing_result.scalar_one_or_none.return_value = None
        audit_result = MagicMock()
        audit_result.scalar_one_or_none.return_value = None
        db.execute = AsyncMock(side_effect=[existing_result, audit_result])

        async def _refresh(obj):
            obj.id = uuid.uuid4()
            obj.created_at = NOW
        db.refresh = _refresh

        try:
            with patch("src.api.group_mappings.get_tenant_db", async_gen_from(db)):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                ) as ac:
                    resp = await ac.post(
                        "/api/v1/admin/group-mappings",
                        json={
                            "idp_group_name": "data-engineers",
                            "role": role,
                            "project_id": project_id,
                        },
                    )
            assert resp.status_code == 201
            assert resp.json()["role"] == role
        finally:
            _clear_overrides()


# ---------------------------------------------------------------------------
# Bug-1072 — JWT claim bounding on SSO callbacks
# ---------------------------------------------------------------------------

def _make_sso_db(referenced_claim_names: list[str]):
    """make_mock_db variant whose execute() answers the row_security_rules
    claim-name query with *referenced_claim_names* and everything else with
    the empty defaults."""
    db = make_mock_db()

    async def _refresh(obj):
        obj.id = uuid.uuid4()
        obj.created_at = NOW
        default.scalar_one_or_none.return_value = obj
    db.refresh = _refresh

    default = MagicMock()
    default.scalar_one_or_none.return_value = None
    default.scalars.return_value.all.return_value = []
    rules = MagicMock()
    rules.scalars.return_value.all.return_value = list(referenced_claim_names)

    async def _execute(stmt, *args, **kwargs):
        if "row_security_rules" in str(stmt).lower():
            return rules
        return default

    db.execute = _execute
    return db


class TestJwtClaimBounding:
    """The SSO callbacks must not embed an unbounded IdP attribute set in
    the signed JWT: unreferenced attributes are dropped (with a log) and
    an oversized referenced set fails the login cleanly."""

    def test_unreferenced_attributes_are_dropped_with_log(self, caplog, monkeypatch):
        from src.auth.claim_bounds import bound_token_claims
        raw = {"department": "sales", "memberships": ["g1", "g2"], "phone": "x"}
        # In-process migration fixtures may reconfigure the runner's loggers.
        monkeypatch.setattr(logging.getLogger("src.auth.claim_bounds"), "disabled", False)
        with caplog.at_level("INFO", logger="src.auth.claim_bounds"):
            kept = bound_token_claims(
                raw, {"department"}, backend="saml", subject="a@x",
            )
        assert kept == {"department": "sales"}
        assert any(
            "dropped 2 IdP attribute" in r.getMessage() for r in caplog.records
        ), "dropping attributes must be logged"

    def test_allowlist_keeps_extra_claims(self):
        from src.auth.claim_bounds import bound_token_claims
        with patch("src.auth.claim_bounds.get_settings") as gs:
            s = MagicMock()
            s.AUTH_JWT_CLAIMS_ALLOWLIST = "department, locale"
            s.AUTH_JWT_CLAIMS_MAX_BYTES = 4096
            gs.return_value = s
            kept = bound_token_claims(
                {"department": "d", "locale": "en", "junk": "x"},
                set(), backend="oidc", subject="a@x",
            )
        assert kept == {"department": "d", "locale": "en"}

    def test_oversized_referenced_claims_raise(self):
        from src.auth.claim_bounds import ClaimsTooLargeError, bound_token_claims
        with pytest.raises(ClaimsTooLargeError):
            bound_token_claims(
                {"blob": "x" * 10000}, {"blob"}, backend="saml", subject="a@x",
            )

    @pytest.mark.asyncio
    async def test_saml_acs_filters_token_claims_to_referenced(self):
        """Oversized *unreferenced* attribute set: login succeeds and the
        token carries only the rule-referenced claim."""
        raw = {"department": "sales"}
        raw.update({f"attr_{i}": "v" * 50 for i in range(60)})
        identity = UserIdentity(
            email="saml-user@corp.com", display_name="SAML User",
            groups=["engineers"], source_backend="saml", raw_claims=raw,
        )
        db = _make_sso_db(["department"])

        state_key = "test-state-saml-bound"

        with (
            patch("src.api.sso.consume_state", new_callable=AsyncMock,
                  return_value=("acme", None, "req-1", None)),
            patch("src.api.sso.process_saml_response",
                  return_value=_saml_result(identity)),
            patch("src.api.sso.record_assertion_or_reject",
                  new_callable=AsyncMock, return_value=True),
            patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
            patch("src.auth.jit.hash_password", return_value="$2b$12$fakehash"),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                follow_redirects=False,
            ) as ac:
                resp = await ac.post(
                    "/api/v1/auth/saml/acs",
                    data={"SAMLResponse": "valid", "RelayState": state_key},
                )

        assert resp.status_code == 302
        assert decode_access_token(_browser_access_token(resp))["claims"] == {"department": "sales"}

    @pytest.mark.asyncio
    async def test_saml_acs_oversized_referenced_set_returns_413(self):
        """Oversized *referenced* attribute set: dropping it could widen row
        access, so the login fails with a clean 413 instead."""
        identity = UserIdentity(
            email="saml-user@corp.com", display_name="SAML User",
            groups=["engineers"], source_backend="saml",
            raw_claims={"blob": "x" * 10000},
        )
        db = _make_sso_db(["blob"])

        state_key = "test-state-saml-oversize"

        with (
            patch("src.api.sso.consume_state", new_callable=AsyncMock,
                  return_value=("acme", None, "req-1", None)),
            patch("src.api.sso.process_saml_response",
                  return_value=_saml_result(identity)),
            patch("src.api.sso.record_assertion_or_reject",
                  new_callable=AsyncMock, return_value=True),
            patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
            patch("src.api.sso.jit_adopt_user", new_callable=AsyncMock) as jit_mock,
            patch("src.api.sso.audit", new_callable=AsyncMock) as audit_mock,
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                follow_redirects=False,
            ) as ac:
                resp = await ac.post(
                    "/api/v1/auth/saml/acs",
                    data={"SAMLResponse": "valid", "RelayState": state_key},
                )

        assert resp.status_code == 413
        assert "AUTH_JWT_CLAIMS_MAX_BYTES" in resp.json()["detail"]
        jit_mock.assert_not_awaited()
        audit_mock.assert_not_awaited()
        db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_oidc_callback_filters_token_claims_to_referenced(self):
        raw = {"scope": "openid reports:read", "picture": "p" * 500}
        identity = UserIdentity(
            email="oidc-user@corp.com", display_name="OIDC User",
            groups=["devops"], source_backend="oidc", raw_claims=raw,
        )
        db = _make_sso_db(["scope"])

        state_key = "test-state-oidc-bound"

        with (
            patch("src.api.sso.consume_state", new_callable=AsyncMock,
                  return_value=("acme", None, None, "cv-oidc")),
            patch("src.api.sso.exchange_code", new_callable=AsyncMock, return_value=identity),
            patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
            patch("src.auth.jit.hash_password", return_value="$2b$12$fakehash"),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                follow_redirects=False,
            ) as ac:
                resp = await ac.get(
                    f"/api/v1/auth/oidc/callback?code=test-code&state={state_key}"
                )

        assert resp.status_code == 302
        assert decode_access_token(_browser_access_token(resp))["claims"] == {
            "scope": "openid reports:read"
        }

    @pytest.mark.asyncio
    async def test_oidc_callback_oversized_referenced_set_returns_413_without_jit(self):
        identity = UserIdentity(
            email="oidc-user@corp.com", display_name="OIDC User",
            groups=["devops"], source_backend="oidc",
            raw_claims={"scope": "x" * 10000},
        )
        db = _make_sso_db(["scope"])

        state_key = "test-state-oidc-oversize"

        with (
            patch("src.api.sso.consume_state", new_callable=AsyncMock,
                  return_value=("acme", None, None, "cv-oidc")),
            patch("src.api.sso.exchange_code", new_callable=AsyncMock, return_value=identity),
            patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
            patch("src.api.sso.jit_adopt_user", new_callable=AsyncMock) as jit_mock,
            patch("src.api.sso.audit", new_callable=AsyncMock) as audit_mock,
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                follow_redirects=False,
            ) as ac:
                resp = await ac.get(
                    f"/api/v1/auth/oidc/callback?code=test-code&state={state_key}"
                )

        assert resp.status_code == 413
        assert "AUTH_JWT_CLAIMS_MAX_BYTES" in resp.json()["detail"]
        jit_mock.assert_not_awaited()
        audit_mock.assert_not_awaited()
        db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# Bug-9302: OIDC token_endpoint must use SSRF-safe transport
# ---------------------------------------------------------------------------

class TestOidcTokenEndpointSsrf:

    @pytest.mark.asyncio
    async def test_bug_9302_oidc_token_endpoint_localhost_never_fetched(
        self, monkeypatch
    ):
        """A tenant-admin-set token_endpoint of http://localhost:9999 must not
        be fetched. exchange_code returns None.
        """
        from src.auth import oidc_backend

        fetched: list[str] = []

        monkeypatch.setattr(
            oidc_backend,
            "get_oidc_config",
            lambda: {
                "issuer": "https://idp.example.com",
                "client_id": "cid",
                "client_secret": "sec",
                "scopes": "openid",
                "groups_claim": "groups",
            },
        )

        async def _disc(_issuer):
            return {
                "token_endpoint": "http://localhost:9999",
                "jwks_uri": "https://idp.example.com/jwks",
            }

        monkeypatch.setattr(oidc_backend, "_discover", _disc)

        class SpyClient:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, **kwargs):
                fetched.append(str(url))
                raise AssertionError(f"must not POST to {url}")

            async def get(self, url, **kwargs):
                fetched.append(str(url))
                raise AssertionError(f"must not GET {url}")

        monkeypatch.setattr(oidc_backend.httpx, "AsyncClient", SpyClient)

        result = await oidc_backend.exchange_code(
            "https://app.example.com", "the-code"
        )
        assert result is None
        assert fetched == []
        assert not any("localhost:9999" in u for u in fetched)


# ---------------------------------------------------------------------------
# Bug-9325: PUT /sso-config must PRESERVE overlay keys the form omits
# ---------------------------------------------------------------------------

def _written_sso_payload(insert_stmt) -> dict:
    """Pull the value_json (sso.config) dict bound into the pg INSERT."""
    from sqlalchemy.dialects import postgresql

    params = insert_stmt.compile(dialect=postgresql.dialect()).params
    for value in params.values():
        if isinstance(value, dict):
            return value
    raise AssertionError("no sso.config payload bound in insert statement")


def _put_sso_config_db(existing_overlay: dict):
    """A mock AsyncSession whose FOR UPDATE select returns *existing_overlay*
    and whose INSERT is captured for inspection. audit_required is patched out
    by the caller, so only the overlay select and the config insert reach here.
    """
    db = make_mock_db()
    captured: dict = {}

    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = types.SimpleNamespace(
        value_json=existing_overlay
    )

    async def _execute(stmt, *args, **kwargs):
        if getattr(stmt, "is_select", False):
            captured["select"] = stmt
            return existing_result
        if getattr(stmt, "is_insert", False):
            captured["insert"] = stmt
            return MagicMock()
        default = MagicMock()
        default.scalar_one_or_none.return_value = None
        return default

    db.execute = _execute
    return db, captured


class TestPutSsoConfigPreserveOverlay:
    """Bug-9325 (G-021-02 overlay round-trip): the Identity-provider Save form
    submits only a subset of overlay keys. The backend must preserve the keys
    it omits (oidc.scopes, oidc.groups_claim, saml.idp_metadata_xml, and the
    stored client_secret_enc), which the OIDC/SAML backends consume, and must
    do the read+write in one FOR UPDATE-locked transaction."""

    @pytest.mark.asyncio
    async def test_put_sso_config_preserves_unedited_overlay_keys_and_secret(self):
        import base64
        from shared.security.credential_crypto import encrypt_str

        _admin_override()
        enc = base64.b64encode(encrypt_str("tenant-client-secret")).decode("ascii")
        existing = {
            "oidc": {
                "issuer": "https://old-issuer.example",
                "client_id": "old-client",
                "scopes": "openid profile email",
                "groups_claim": "groups",
                "client_secret_enc": enc,
            },
            "saml": {
                "idp_metadata_url": "https://old-idp.example/meta",
                "idp_metadata_xml": "<EntityDescriptor>preserved</EntityDescriptor>",
                "sp_entity_id": "urn:tessallite:acme",
            },
        }
        db, captured = _put_sso_config_db(existing)
        # The OIDC client stays the same while SAML settings change.
        body = {
            "oidc": {
                "issuer": "https://old-issuer.example",
                "client_id": "old-client",
            },
            "saml": {"idp_metadata_url": "https://new-idp.example/meta", "groups_attribute": "roles"},
        }
        try:
            with (
                patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
                patch("src.api.sso.audit_required", new_callable=AsyncMock),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                ) as ac:
                    resp = await ac.put("/api/v1/auth/sso-config", json=body)
        finally:
            _clear_overrides()

        assert resp.status_code == 200

        payload = _written_sso_payload(captured["insert"])
        # Omitted keys survive unchanged (the actual bug).
        assert payload["oidc"]["scopes"] == "openid profile email"
        assert payload["oidc"]["groups_claim"] == "groups"
        assert payload["saml"]["idp_metadata_xml"] == (
            "<EntityDescriptor>preserved</EntityDescriptor>"
        )
        # Stored secret preserved because no new one was supplied.
        assert payload["oidc"]["client_secret_enc"] == enc
        # Submitted keys override.
        assert payload["oidc"]["issuer"] == "https://old-issuer.example"
        assert payload["oidc"]["client_id"] == "old-client"
        assert payload["saml"]["idp_metadata_url"] == "https://new-idp.example/meta"
        assert payload["saml"]["groups_attribute"] == "roles"
        assert payload["saml"]["sp_entity_id"] == "urn:tessallite:acme"

        # Read+write serialise: the overlay row is locked FOR UPDATE.
        from sqlalchemy.dialects import postgresql
        select_sql = str(
            captured["select"].compile(dialect=postgresql.dialect())
        ).lower()
        assert "for update" in select_sql

        # Response never leaks the secret but reports it is set.
        data = resp.json()
        assert "client_secret_enc" not in data["oidc"]
        assert "client_secret" not in data["oidc"]
        assert data["oidc"]["client_secret_set"] is True
        assert data["oidc"]["scopes"] == "openid profile email"

    @pytest.mark.asyncio
    async def test_put_sso_config_supplied_secret_replaces_enc(self):
        import base64
        from shared.security.credential_crypto import decrypt_str

        _admin_override()
        existing = {
            "oidc": {
                "issuer": "https://issuer.example",
                "client_id": "client",
                "scopes": "openid",
                "client_secret_enc": "OLD_ENC_BLOB",
            },
            "saml": {},
        }
        db, captured = _put_sso_config_db(existing)
        body = {
            "oidc": {
                "issuer": "https://issuer.example",
                "client_id": "client",
                "client_secret": "brand-new-secret",
            },
            "saml": {},
        }
        try:
            with (
                patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
                patch("src.api.sso.audit_required", new_callable=AsyncMock),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                ) as ac:
                    resp = await ac.put("/api/v1/auth/sso-config", json=body)
        finally:
            _clear_overrides()

        assert resp.status_code == 200
        payload = _written_sso_payload(captured["insert"])
        new_enc = payload["oidc"]["client_secret_enc"]
        assert new_enc != "OLD_ENC_BLOB"
        # The new secret is what the OIDC backend will decrypt at login.
        assert decrypt_str(base64.b64decode(new_enc)) == "brand-new-secret"
        # Non-secret submitted plaintext must never be persisted.
        assert "client_secret" not in payload["oidc"]
        # Unedited key still preserved alongside the secret rotation.
        assert payload["oidc"]["scopes"] == "openid"

    @pytest.mark.asyncio
    async def test_put_sso_config_first_ever_save_inserts_subset(self):
        from shared.security.credential_crypto import decrypt_str
        import base64

        """First-ever save (no existing row): the FOR UPDATE select returns
        None and the submitted subset is written as-is."""
        _admin_override()
        db = make_mock_db()
        captured: dict = {}

        none_result = MagicMock()
        none_result.scalar_one_or_none.return_value = None

        async def _execute(stmt, *args, **kwargs):
            if getattr(stmt, "is_insert", False):
                captured["insert"] = stmt
                return MagicMock()
            return none_result

        db.execute = _execute
        body = {
            "oidc": {"issuer": "https://i.example", "client_id": "c", "client_secret": "tenant-secret"},
            "saml": {},
        }
        try:
            with (
                patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
                patch("src.api.sso.audit_required", new_callable=AsyncMock),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                ) as ac:
                    resp = await ac.put("/api/v1/auth/sso-config", json=body)
        finally:
            _clear_overrides()

        assert resp.status_code == 200
        payload = _written_sso_payload(captured["insert"])
        assert payload["oidc"]["issuer"] == "https://i.example"
        assert payload["oidc"]["client_id"] == "c"
        assert "client_secret" not in payload["oidc"]
        assert decrypt_str(base64.b64decode(payload["oidc"]["client_secret_enc"])) == "tenant-secret"
        assert payload["saml"] == {}

    @pytest.mark.asyncio
    async def test_put_sso_config_takes_tenant_advisory_lock_before_reading(self):
        """Bug-9377: FOR UPDATE locks nothing on a first-ever save, so the
        handler must first take a transaction advisory lock keyed on the
        tenant and the sso.config key; every save, first or not, serialises."""
        _admin_override()
        db, _captured = _put_sso_config_db({"oidc": {}, "saml": {}})
        inner = db.execute
        order: list = []

        async def _recording(stmt, *args, **kwargs):
            order.append(stmt)
            return await inner(stmt, *args, **kwargs)

        db.execute = _recording
        try:
            with (
                patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
                patch("src.api.sso.audit_required", new_callable=AsyncMock),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                ) as ac:
                    resp = await ac.put(
                        "/api/v1/auth/sso-config",
                        json={"saml": {"idp_metadata_url": "https://i.example/metadata"}},
                    )
        finally:
            _clear_overrides()

        assert resp.status_code == 200, resp.text
        first = order[0]
        assert "pg_advisory_xact_lock" in str(first)
        assert first.compile().params["k"].endswith(":sso.config")
        # The lock precedes the FOR UPDATE read.
        assert getattr(order[1], "is_select", False)


class TestPrivateSigninLink:
    """Bug-14253: workspace SSO is discoverable and startable only from its private link."""

    @pytest.mark.asyncio
    async def test_workspace_sso_requires_the_private_link(self, monkeypatch):
        from src.api import sso as sso_api

        token = "sso_private_link_token"
        overlay = {
            "signin_link_hash": sso_api._hash_signin_key(token),
            "saml": {"idp_metadata_url": "https://idp.example/meta"},
        }

        async def load_overlay(tenant_id):
            if tenant_id != "acme":
                raise ValueError("Tenant not found")
            return overlay

        monkeypatch.setattr(sso_api, "load_tenant_overlay", load_overlay)
        monkeypatch.setattr(
            sso_api, "_saml_configured",
            lambda: bool(sso_api.current_overlay().get("saml")),
        )
        monkeypatch.setattr(sso_api, "_oidc_configured", lambda: True)
        db = make_mock_db()
        monkeypatch.setattr("src.auth.sso_state.get_system_db", async_gen_from(db))
        requests = []

        async def capture(request):
            requests.append(str(request.url))

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://testserver",
            follow_redirects=False, event_hooks={"request": [capture]},
        ) as ac:
            async def discover(key):
                return await ac.get("/api/v1/auth/backends?tenant_id=acme",
                                    headers={"X-Tessallite-Signin-Key": key})

            plain = await ac.get("/api/v1/auth/backends?tenant_id=acme")
            wrong = await discover("wrong")
            absent = await ac.get("/api/v1/auth/backends?tenant_id=missing")
            assert plain.status_code == wrong.status_code == absent.status_code == 200
            assert plain.json() == wrong.json() == absent.json()
            assert not plain.json()["workspace_verified"] and not plain.json()["saml_enabled"]
            assert (await ac.get("/api/v1/auth/saml/login?tenant_id=acme")).status_code == 404

            for provider in ("saml", "oidc"):
                valid = await discover(token)
                assert valid.json()["workspace_verified"] and valid.json()[f"{provider}_enabled"]
                assert valid.headers["cache-control"] == "no-store"
                assert token not in str(valid.headers)
                grant = db.add.call_args.args[0]
                assert ac.cookies[sso_api._SIGNIN_COOKIE] == f"{grant.state}.{grant.browser_nonce}"
                db.execute.return_value.first.return_value = (
                    grant.tenant_id, grant.browser_nonce, grant.oidc_nonce, grant.flow_type,
                    grant.expires_at, grant.request_id, grant.code_verifier,
                )
                target = "https://idp.example/sso"
                with (
                    patch("src.api.sso.build_authn_request", return_value=(target, "request-id")),
                    patch("src.api.sso.build_authorization_url", AsyncMock(return_value=target)),
                ):
                    url = f"/api/v1/auth/{provider}/login?tenant_id=acme"
                    started = await ac.get(url)
                assert started.status_code == 302, started.text
                assert started.headers["location"] == target
                assert started.headers["cache-control"] == "no-store"
                assert sso_api.SSO_NONCE_COOKIE in started.cookies
                assert (await ac.get(url)).status_code == 404

            await discover(token)
            grant = db.add.call_args.args[0]
            db.execute.return_value.first.return_value = (
                grant.tenant_id, grant.browser_nonce, grant.oidc_nonce, grant.flow_type,
                grant.expires_at, grant.request_id, grant.code_verifier,
            )
            overlay["signin_link_hash"] = sso_api._hash_signin_key("replacement")
            assert (await ac.get("/api/v1/auth/oidc/login?tenant_id=acme")).status_code == 404
            assert not (await discover(token)).json()["workspace_verified"]
            assert (await discover("replacement")).json()["workspace_verified"]
            del overlay["signin_link_hash"]
            assert not (await discover("replacement")).json()["workspace_verified"]
        assert all(token not in url for url in requests)

    @pytest.mark.asyncio
    async def test_tenant_admin_issues_and_revokes_the_link(self):
        from src.api import sso as sso_api

        _admin_override()
        db, captured = _put_sso_config_db({})
        try:
            with (
                patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
                patch("src.api.sso.audit_required", new_callable=AsyncMock),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                ) as ac:
                    issued = await ac.post("/api/v1/auth/sso-config/signin-link")
        finally:
            _clear_overrides()

        assert issued.status_code == 200, issued.text
        token = issued.json()["token"]
        assert issued.headers["cache-control"] == "no-store"
        assert issued.json()["path"] == f"/login?tenant={TEST_TENANT}#key={token}"
        payload = _written_sso_payload(captured["insert"])
        assert payload["signin_link_hash"] == sso_api._hash_signin_key(token)
        assert token not in str(payload)

        _admin_override()
        db, captured = _put_sso_config_db({"signin_link_hash": payload["signin_link_hash"]})
        try:
            with (
                patch("src.api.sso.get_tenant_db", lambda tid: _yield(db)),
                patch("src.api.sso.audit_required", new_callable=AsyncMock),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                ) as ac:
                    revoked = await ac.delete("/api/v1/auth/sso-config/signin-link")
        finally:
            _clear_overrides()

        assert revoked.status_code == 200
        assert "signin_link_hash" not in _written_sso_payload(captured["insert"])


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path"), [
    ("GET", "oidc/callback?error=access_denied&error_description=private"),
    ("GET", "oidc/callback?code=private&state=expired"),
    ("POST", "saml/acs"),
    ("GET", "oidc/login"),
    ("GET", "saml/login"),
])
async def test_browser_sign_in_failure_returns_to_login_without_provider_details(method, path):
    with patch("src.api.sso.consume_state", AsyncMock(return_value=None)):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as browser:
            response = await browser.request(
                method, f"/api/v1/auth/{path}", headers={"Accept": "text/html,application/xhtml+xml"},
                data={"SAMLResponse": "private", "RelayState": "expired"} if method == "POST" else None,
            )
    assert response.status_code == 303
    assert response.headers["location"] == "/login?sso=failed"
