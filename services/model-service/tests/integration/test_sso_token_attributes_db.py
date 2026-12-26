"""Integration tests for SSO configuration and session attributes."""
from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException, Request
from jose import jwt
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.auth import browser_logout
from shared.auth.backend import AuthOutcome, UserIdentity
from shared.auth.middleware import CurrentUser, get_current_user
from shared.auth.pat_session import PAT_ACCESS_REVISION_HEADER
from shared.auth.project_access import ensure_project_model_access
from shared.config import bootstrap
from shared.config.settings import get_settings
from shared.db import session as sessions
from shared.db.model_lock import acquire_model_definition_lock
from shared.db.models import (
    AuditEvent, BrowserSession, LocalUser, LoginAddressFailure, LoginLockout, Model, PersonalAccessToken, Project, RowSecurityRule, SystemTenant,
    TenantBrowserSession, TenantSetting, UserAccessBinding,
)
from shared.middleware import rate_limiter
from shared.middleware.internal_bypass import internal_request_headers
from shared.security.credential_crypto import encrypt_str
from shared.security.predicate_compiler import Principal, compile_row_security
from src.api import auth, auth_windows, group_mappings, models, pat_tokens, projects, sso
from src.auth import ldap_backend, ntlm_password, oidc_backend, pat_backend, saml_backend, sso_overlay
from src.auth.chain import PatTerminalAuthChain
from src.auth.jit import jit_adopt_user
from src.auth.local_auth_backend import LocalAuthBackend
from src.auth.local_backend import authenticate_user, create_access_token, decode_access_token, hash_password
from src.auth.pat import generate_token
from src.main import app
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model
from tests.ntlm_client import authenticate_message, negotiate_message


pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no disposable versioning DB URL configured"),
]

TENANT = "sso-attributes"
PASSWORD_CLIENT = "192.0.2.146"
ADMIN = CurrentUser(user_id="admin", tenant_id=TENANT, email="admin@example.com")


@pytest.fixture
async def tenant_db(monkeypatch):
    async with sessions.SystemSessionLocal.begin() as db:
        connection = await db.connection()
        await connection.execute(text("CREATE SCHEMA IF NOT EXISTS tess_system"))
        for table in (SystemTenant, BrowserSession, LoginAddressFailure, LoginLockout):
            await connection.run_sync(table.__table__.create, checkfirst=True)
        db.add(SystemTenant(
            slug=TENANT, display_name="SSO attributes", db_schema_prefix=TENANT, encrypted_db_url=encrypt_str(_DB_URL),
        ))

    # Address and account locks stay held while the authority check needs
    # its own system connection. Keep both off the two-slot authority pool.
    quota_engine = create_async_engine(_DB_URL)
    quota_session = async_sessionmaker(quota_engine, expire_on_commit=False)
    monkeypatch.setattr(auth, "login_account_db", quota_session)
    monkeypatch.setattr(rate_limiter, "login_address_db", quota_session)

    def install(factory):
        async def get_db(tenant_id):
            assert tenant_id == TENANT
            async with factory() as session:
                yield session

        from shared.auth import middleware

        for module in (auth, group_mappings, middleware, pat_backend, sso):
            monkeypatch.setattr(module, "get_tenant_db", get_db)
        return get_db

    try:
        yield install
    finally:
        await quota_engine.dispose()
        async with sessions.SystemSessionLocal.begin() as db:
            await db.execute(delete(LoginAddressFailure).where(LoginAddressFailure.client_address == PASSWORD_CLIENT))
            await db.execute(delete(LoginLockout).where(LoginLockout.scope_key == TENANT))
            await db.execute(delete(BrowserSession).where(BrowserSession.tenant_id == TENANT))
            await db.execute(delete(SystemTenant).where(SystemTenant.slug == TENANT))


async def test_tenant_oidc_credentials_stay_with_their_client(monkeypatch, tenant_db, tenant_schema_pool):
    settings = SimpleNamespace(
        SAML_IDP_METADATA_URL="https://deployment.example/metadata",
        SAML_IDP_METADATA_XML="<metadata/>",
        OIDC_ISSUER="https://deployment.example",
        OIDC_CLIENT_ID="deployment-client",
        OIDC_CLIENT_SECRET="deployment-secret",
        OIDC_SCOPES="openid",
        OIDC_GROUPS_CLAIM="groups",
    )
    monkeypatch.setattr(oidc_backend, "get_settings", lambda: settings)
    monkeypatch.setattr(saml_backend, "get_settings", lambda: settings)
    tenant_client = {"issuer": "https://tenant.example", "client_id": "tenant-client"}
    async with _isolated_schema(pool=tenant_schema_pool, tables=("tenant_settings", "audit_events")) as (factory, _):
        get_db = tenant_db(factory)

        async def load_overlay(tenant_id):
            async for db in get_db(tenant_id):
                row = await db.get(TenantSetting, sso.SSO_CONFIG_KEY)
                return row.value_json if row else {}

        monkeypatch.setattr(sso_overlay, "load_tenant_overlay", load_overlay)

        async with sso_overlay.tenant_sso_overlay(TENANT):
            assert oidc_backend.get_oidc_config()["client_secret"] == settings.OIDC_CLIENT_SECRET

        inherited = await sso.get_sso_config(ADMIN)
        assert inherited["effective"]["issuer"] == settings.OIDC_ISSUER
        assert inherited["effective"]["client_id"] == settings.OIDC_CLIENT_ID
        assert inherited["effective"]["idp_metadata_url"] == settings.SAML_IDP_METADATA_URL
        assert inherited["effective"]["saml_inherited"] and inherited["effective"]["oidc_inherited"]
        assert settings.OIDC_CLIENT_SECRET not in str(inherited)

        with pytest.raises(HTTPException, match="requires a client secret"):
            await sso.put_sso_config({"oidc": tenant_client}, ADMIN)

        # An already stored overlay can have an unreadable secret after key rotation.
        async with factory() as db:
            db.add(TenantSetting(
                key=sso.SSO_CONFIG_KEY,
                value_json={"oidc": {**tenant_client, "client_secret_enc": "unreadable"}},
            ))
            await db.commit()
        async with sso_overlay.tenant_sso_overlay(TENANT):
            assert oidc_backend.get_oidc_config() is None

        payload = await sso.put_sso_config({"oidc": {"client_secret": "tenant-secret"}}, ADMIN)
        assert payload["oidc"] == {**tenant_client, "client_secret_set": True}
        with pytest.raises(HTTPException, match="requires a client secret"):
            await sso.put_sso_config({"oidc": {"issuer": "https://replacement.example"}}, ADMIN)
        async with sso_overlay.tenant_sso_overlay(TENANT):
            config = oidc_backend.get_oidc_config()
            assert config["issuer"] == tenant_client["issuer"]
            assert config["client_id"] == tenant_client["client_id"]
            assert config["client_secret"] == "tenant-secret"

        await sso.put_sso_config({"saml": {"idp_metadata_url": ""}}, ADMIN)
        async with sso_overlay.tenant_sso_overlay(TENANT):
            assert not sso._saml_configured()
            assert saml_backend._get_saml_settings("https://example.test") is None
            assert sso._oidc_configured()
        await sso.put_sso_config({"oidc": {"issuer": "", "client_id": ""}}, ADMIN)
        async with sso_overlay.tenant_sso_overlay(TENANT):
            assert not sso._oidc_configured()
            assert not sso._saml_configured()
        disabled = (await sso.get_sso_config(ADMIN))["effective"]
        assert not disabled["oidc_enabled"] and not disabled["saml_enabled"]
        assert oidc_backend.get_oidc_config({})["issuer"] == settings.OIDC_ISSUER
        restored = await sso.put_sso_config({
            "oidc": {**tenant_client, "client_secret": "replacement"},
            "saml": {"idp_metadata_url": "https://tenant.example/metadata"},
        }, ADMIN)
        assert restored["effective"]["oidc_enabled"] and restored["effective"]["saml_enabled"]
        assert not restored["effective"]["oidc_inherited"] and not restored["effective"]["saml_inherited"]


async def test_oidc_interactive_claims_do_not_grant_unverifiable_pat_access(
    monkeypatch, tenant_db, tenant_schema_pool,
):
    identity = UserIdentity(
        email="lead@example.com", source_backend="oidc",
        groups=["finance-leads"], groups_claim_present=True,
        raw_claims={"scope": ["reports:read"], "private": "not released to the session"},
    )
    exchange = AsyncMock(return_value=identity)
    monkeypatch.setattr(sso, "exchange_code", exchange)
    monkeypatch.setattr(sso, "consume_state", AsyncMock(return_value=(TENANT, None, None, None)))
    monkeypatch.setattr(browser_logout, "record_tenant_locator", AsyncMock())
    monkeypatch.setattr(auth, "assert_not_locked", AsyncMock())
    monkeypatch.setattr(auth, "record_login_success", AsyncMock())
    monkeypatch.setattr(auth, "get_auth_chain", lambda: PatTerminalAuthChain([pat_backend.PatAuthBackend()]))

    tables = (
        "audit_events", "idp_group_role_mappings", "local_users", "personal_access_tokens",
        "projects", "project_settings", "row_security_rules", TenantBrowserSession.__tablename__, "tenant_settings",
        "user_access_bindings",
    )
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _):
        get_db = tenant_db(factory)
        monkeypatch.setattr("shared.db.session.get_tenant_db", get_db)
        monkeypatch.setattr(browser_logout, "get_tenant_db", get_db)
        token, prefix, token_hash = generate_token()
        async with factory() as db:
            model_id = await _seed_model(db)
            await acquire_model_definition_lock(db, model_id)
            project_id = await db.scalar(select(Project.id))
            user = LocalUser(
                username=identity.email, email=identity.email, auth_source="oidc",
                role="member", hashed_password="unusable",
            )
            db.add_all([
                user,
                RowSecurityRule(
                    model_id=model_id, name="Report scope", dimension_path="sales.region",
                    rule_type="role_predicate", attribute_source="oidc_scope",
                    attribute_claim_name="scope",
                ),
            ])
            await db.flush()
            db.add(PersonalAccessToken(
                user_id=user.id, token_prefix=prefix, token_hash=token_hash,
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            ))
            await db.commit()
        await group_mappings.create_group_mapping(
            group_mappings.GroupMappingCreate(idp_group_name="finance-leads", project_id=project_id, role="admin"),
            ADMIN,
        )

        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as browser,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as tool,
        ):
            async def sign_in_sso():
                response = await browser.get("/api/v1/auth/oidc/callback", params={"code": "code", "state": "state"})
                assert response.status_code == 302, response.text
                sid = browser_logout.session_id(response.cookies[browser_logout.CSRF_COOKIE])
                return decode_access_token(response.cookies[browser_logout.access_cookie(sid)])

            async def sign_in_pat(path="/login"):
                tool.cookies.clear()
                response = await tool.post(
                    f"/api/v1/auth{path}",
                    headers={"X-Tessallite-Client": "pat"},
                    json={"email": identity.email, "password": token, "tenant_id": TENANT},
                )
                assert response.status_code == 200, response.text
                return decode_access_token(response.json()["access_token"])

            assert not (await sign_in_pat()).get("groups")
            interactive = await sign_in_sso()
            assert interactive["role"] == "member"
            assert interactive["groups"] == ["finance-leads"]
            assert interactive["claims"] == {"scope": ["reports:read"]}

            async with factory() as db:
                binding = (await db.execute(select(UserAccessBinding))).scalar_one()
                assert (binding.project_id, binding.role) == (project_id, "admin")

            settings = get_settings()
            sid = browser_logout.session_id(browser.cookies[browser_logout.CSRF_COOKIE])
            legacy_claims = {key: value for key, value in interactive.items() if key != "pat_session"}
            legacy = jwt.encode(legacy_claims, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
            cookie = browser_logout.access_cookie(sid)
            browser.cookies.delete(cookie)
            browser.cookies.set(cookie, legacy)
            profile = await browser.get("/api/v1/auth/users/me")
            assert profile.status_code == 200
            assert PAT_ACCESS_REVISION_HEADER not in profile.headers
            caller = await get_current_user(Request({
                "type": "http", "app": app, "headers": [(b"authorization", f"Bearer {legacy}".encode())],
            }))
            assert caller.groups == interactive["groups"]
            assert caller.claims == interactive["claims"]
            async with factory() as db:
                await ensure_project_model_access(db, caller, project_id=project_id, min_role="admin")
                await db.delete(await db.get(TenantBrowserSession, sid))
                await db.commit()
            assert (await browser.get("/api/v1/auth/users/me")).status_code == 401

            for path in ("/login", "/login/discover"):
                session = await sign_in_pat(path)
                assert session["role"] == interactive["role"]
                assert not session.get("groups")
                assert not session.get("claims")

            exchange.return_value = replace(identity, groups=["x" * 100_000])
            oversized = await browser.get("/api/v1/auth/oidc/callback", params={"code": "code", "state": "state"})
            assert oversized.status_code == 413
            assert not (await sign_in_pat()).get("groups")

            # Bug-14257: a sign-in keeps a project's last administrator, so a
            # second administrator lets the de-provisioning sign-in revoke this one.
            async with factory() as db:
                db.add_all([
                    LocalUser(username="owner@example.com", email="owner@example.com",
                              role="member", hashed_password="unusable"),
                    UserAccessBinding(user_identity="owner@example.com", project_id=project_id, role="admin"),
                ])
                await db.commit()
            exchange.return_value = replace(identity, groups=[], raw_claims={})
            await sign_in_sso()
            session = await sign_in_pat()
            assert not session.get("groups")
            assert not session.get("claims")
            async with factory() as db:
                assert await db.scalar(
                    select(UserAccessBinding.id).where(UserAccessBinding.user_identity == identity.email)
                ) is None
                db.add(TenantSetting(key=sso.SSO_CONFIG_KEY, value_json={"oidc": {
                    "issuer": "https://directory.example.com", "client_id": "reports", "client_secret": "test",
                }}))
                await db.commit()

            entry = SimpleNamespace(
                entry_dn="CN=lead,DC=example,DC=com", mail=identity.email,
                entryUUID=SimpleNamespace(raw_values=[b"lead"]), userAccountControl="512",
            )
            connection = MagicMock(bound=True, entries=[entry], result={"result": 0})
            monkeypatch.setattr(ldap_backend, "_Connection", MagicMock(return_value=connection))
            monkeypatch.setattr("src.auth.chain.ldap_backend_enabled", lambda: True)
            monkeypatch.setattr(settings, "LDAP_URL", "ldaps://directory.example.com")
            # The existing account needs a verified link from interactive sign-in.
            assert (await browser.get("/api/v1/auth/users/me")).status_code == 401
            await sign_in_sso()
            assert (await browser.get("/api/v1/auth/users/me")).status_code == 200
            csrf = {"X-CSRF-Token": browser.cookies[browser_logout.CSRF_COOKIE]}
            refresh = "/api/v1/auth/refresh"
            assert (await browser.post(refresh, headers=csrf)).status_code == 200
            await sign_in_pat()
            current_sid = browser_logout.session_id(browser.cookies[browser_logout.CSRF_COOKIE])
            bearer = browser.cookies[browser_logout.access_cookie(current_sid)]
            downstream = Request({
                "type": "http", "app": SimpleNamespace(state=SimpleNamespace()),
                "headers": [(b"authorization", f"Bearer {bearer}".encode())],
            })
            monkeypatch.setattr("shared.auth.middleware.httpx", SimpleNamespace(
                AsyncClient=lambda **kw: httpx.AsyncClient(transport=httpx.ASGITransport(app=app), **kw),
                HTTPStatusError=httpx.HTTPStatusError,
            ))
            assert (await get_current_user(downstream)).pat_access is None
            entry.userAccountControl = "514"
            with pytest.raises(HTTPException) as refused:
                await get_current_user(downstream)
            assert refused.value.status_code == 401
            assert (await browser.get("/api/v1/auth/users/me")).status_code == 401
            assert (await browser.post(refresh, headers=csrf)).status_code == 401
            tool.cookies.clear()
            assert (await tool.post(
                "/api/v1/auth/login", headers={"X-Tessallite-Client": "pat"},
                json={"email": identity.email, "password": token, "tenant_id": TENANT},
            )).status_code == 401


@pytest.mark.parametrize("backend,disable_first", [
    ("oidc", True), ("saml", True), ("ldap", True), ("discovery", True), ("oidc", False),
])
async def test_external_login_orders_session_and_audit_with_deactivation(
    monkeypatch, tenant_db, tenant_schema_pool, backend, disable_first,
):
    from shared.schemas.domains.auth import UserUpdate

    discovery = backend == "discovery"
    if discovery:
        backend = "ldap"
    identity = UserIdentity(email="reader@example.com", source_backend=backend)
    if backend == "ldap":
        chain = SimpleNamespace(authenticate_outcome=AsyncMock(return_value=AuthOutcome(
            status="authenticated", identity=identity, backend_name=backend,
        )))
        monkeypatch.setattr(auth, "get_auth_chain", lambda: chain)
    monkeypatch.setattr(sso, "consume_state", AsyncMock(return_value=(TENANT, None, None, None)))
    monkeypatch.setattr(sso, "exchange_code", AsyncMock(return_value=identity))
    monkeypatch.setattr(sso, "process_saml_response", lambda *a, **kw: saml_backend.SamlAssertionResult(
        identity=identity, assertion_id="assertion", not_on_or_after=None,
    ))
    monkeypatch.setattr(sso, "record_assertion_or_reject", AsyncMock(return_value=True))
    monkeypatch.setattr(browser_logout, "record_tenant_locator", AsyncMock())
    monkeypatch.setattr(auth, "emit_webhook", AsyncMock())
    tables = (
        "audit_events", "local_users", "personal_access_tokens", "tenant_settings",
        "row_security_rules", TenantBrowserSession.__tablename__, "user_access_bindings",
    )
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _):
        get_db = tenant_db(factory)
        monkeypatch.setattr(browser_logout, "get_tenant_db", get_db)
        monkeypatch.setattr("shared.db.session.get_tenant_db", get_db)
        async with factory() as db:
            account = LocalUser(username=identity.email, email=identity.email, auth_source=backend,
                                role="viewer", hashed_password="unusable")
            db.add(account)
            await db.commit()

        async def disable():
            await auth.update_user(str(account.id), UserUpdate(is_active=False), ADMIN)

        async def adopt_then_disable(*args, **kwargs):
            adopted = await jit_adopt_user(*args, **kwargs)
            # A separate administration transaction commits before issuance resumes.
            await disable()
            return adopted

        if disable_first:
            monkeypatch.setattr(auth if backend == "ldap" else sso, "jit_adopt_user", adopt_then_disable)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as client:
            if backend == "ldap":
                path = "/api/v1/auth/login/discover" if discovery else "/api/v1/auth/login"
                response = await client.post(path, json={
                    "email": identity.email, "tenant_id": TENANT, "password": "password",
                })
            elif backend == "oidc":
                response = await client.get("/api/v1/auth/oidc/callback?code=code&state=state")
            else:
                response = await client.post("/api/v1/auth/saml/acs", data={
                    "SAMLResponse": "valid", "RelayState": "state",
                })
            if disable_first:
                assert response.status_code == 401, response.text
                assert not response.cookies and "access_token" not in response.json()
            else:
                assert response.status_code == 302, response.text
                assert (await client.get("/api/v1/auth/users/me")).status_code == 200
                await disable()
                assert (await client.get("/api/v1/auth/users/me")).status_code == 401
        async with factory() as db:
            events = (await db.scalars(select(AuditEvent).where(
                AuditEvent.action.in_(["auth.login_failure", "auth.login_success"]),
            ))).all()
            [event] = events
            assert event.actor_id == account.id
            if disable_first:
                assert (event.action, event.detail["reason"]) == ("auth.login_failure", "account_inactive")
            else:
                assert event.action == "auth.login_success"


async def test_pat_requests_keep_only_verified_directory_and_independent_grants(
    monkeypatch, tenant_db, tenant_schema_pool,
):
    from shared.db.models import Persona
    from shared.security.persona_resolver import get_assigned_personas

    email = "reporter@example.com"
    dn = "cn=reporter,ou=users,dc=example,dc=com"
    group = "cn=finance,ou=groups,dc=example,dc=com"
    viewer_group = "cn=report-viewers,ou=groups,dc=example,dc=com"
    ldap_id = SimpleNamespace(raw_values=[b"a52d7414-22a3-4511-ad11-6d547fab2508"])
    entry = SimpleNamespace(
        entry_dn=dn, entryUUID=ldap_id, mail=email, displayName="Reporter", memberOf=[group, viewer_group],
    )
    connection = MagicMock(bound=True, entries=[entry], result={"result": 0})
    user_conn = MagicMock(result={"result": 49})
    user_conn.bind.return_value = True
    monkeypatch.setattr(ldap_backend, "_Connection", lambda server, name, *args, **kw: user_conn if name == dn else connection)
    monkeypatch.setattr(auth, "record_login_failure", AsyncMock())
    monkeypatch.setattr("src.auth.chain.ldap_backend_enabled", lambda: True)
    settings = get_settings()
    monkeypatch.setattr(settings, "LDAP_URL", "ldaps://directory.example.com")
    monkeypatch.setattr(auth, "assert_not_locked", AsyncMock())
    monkeypatch.setattr(auth, "record_login_success", AsyncMock())
    monkeypatch.setattr(auth, "get_auth_chain", lambda: PatTerminalAuthChain(
        [pat_backend.PatAuthBackend(), ldap_backend.LdapAuthBackend()],
    ))

    tables = (
        "aggregate_definitions", "audit_events", "data_sources", "idp_group_role_mappings",
        "local_users", "model_settings", "model_versions", "personal_access_tokens",
        "projects", "project_settings", "personas", "persona_tag_restrictions", "persona_users", "row_security_rules", "tenant_settings", "user_access_bindings",
    )
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _):
        get_db = tenant_db(factory)
        monkeypatch.setattr(models, "get_tenant_db", get_db)
        monkeypatch.setattr(projects, "get_tenant_db", get_db)
        monkeypatch.setattr("shared.db.session.get_tenant_db", get_db)
        token, prefix, token_hash = generate_token()
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = await db.scalar(select(Project.id))
            group_model_id = await _seed_model(db)
            group_project_id = (await db.get(Model, group_model_id)).project_id
            sibling_id = uuid4()
            db.add(Model(id=sibling_id, project_id=project_id, slug="sibling", display_name="Sibling", seed=sibling_id.hex))
            db.add(LocalUser(
                username=email, email=email, auth_source="ldap", role="viewer", role_source="sso", hashed_password="unusable",
            ))
            await acquire_model_definition_lock(db, model_id)
            db.add_all([
                Persona(model_id=model_id, name="Technical", slug="technical",
                        is_builtin_technical=True, includes_hidden_columns=True, audience_roles=["model_technical"]),
                Persona(model_id=model_id, name="Reader", slug="reader", audience_roles=["viewer"]),
                RowSecurityRule(
                    model_id=model_id, name="Finance rows", dimension_path="region",
                    rule_type="role_predicate", attribute_source="idp_group", applies_to_roles=[group],
                    predicate_expression="dimension_equals('region', 'Finance')",
                ),
                RowSecurityRule(
                    model_id=model_id, name="Public rows", dimension_path="region",
                    rule_type="role_predicate", attribute_source="jwt_role", applies_to_roles=["viewer"],
                    predicate_expression="dimension_equals('region', 'Public')",
                ),
                UserAccessBinding(
                    user_identity=email, role="viewer", project_id=project_id, model_id=model_id, source="manual",
                ),
            ])
            await db.commit()
        await group_mappings.create_group_mapping(
            group_mappings.GroupMappingCreate(idp_group_name=group, project_id=project_id, role="admin"), ADMIN,
        )
        await group_mappings.create_group_mapping(
            group_mappings.GroupMappingCreate(idp_group_name=viewer_group, project_id=project_id, role="viewer"), ADMIN,
        )
        await group_mappings.create_group_mapping(
            group_mappings.GroupMappingCreate(idp_group_name=group, project_id=group_project_id, role="admin"), ADMIN,
        )
        async with factory() as db:
            user, _ = await jit_adopt_user(db, ldap_backend.LdapAuthBackend()._identity(entry, fallback_email=email),
                                         TENANT, token_claims={})
            db.add(PersonalAccessToken(
                user_id=user.id, token_prefix=prefix, token_hash=token_hash,
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            ))
            await db.commit()

        async def assert_access(bearer, *, finance, viewer=False, upstream=False):
            request = Request({
                "type": "http",
                "app": SimpleNamespace(state=SimpleNamespace()) if upstream else app,
                "headers": [(b"authorization", f"Bearer {bearer}".encode())],
            })
            caller = await get_current_user(request)
            async with factory() as db:
                assert caller.role == "viewer"
                assigned = await get_assigned_personas(db, caller, model_id)
                assert [(p.slug, p.includes_hidden_columns) for p in assigned] == [("reader", False)]
                if finance:
                    await ensure_project_model_access(db, caller, project_id=project_id, min_role="admin")
                elif viewer:
                    await ensure_project_model_access(db, caller, project_id=project_id)
                    with pytest.raises(HTTPException, match="caller has 'viewer'"):
                        await ensure_project_model_access(db, caller, project_id=project_id, min_role="admin")
                else:
                    with pytest.raises(HTTPException, match="no binding"):
                        await ensure_project_model_access(db, caller, project_id=project_id)
                await ensure_project_model_access(db, caller, project_id=project_id, model_id=model_id)
                predicate = await compile_row_security(
                    model_id, Principal.from_current_user(caller), db,
                    model_scope={
                        "group_id": "sales", "groups": {"sales": {"sales"}},
                        "dimensions": {
                            "region": {
                                "column_name": "region", "data_type": "text",
                                "families": frozenset({"sales"}), "owners": [("region", "sales")],
                            },
                        },
                    },
                )
                rows = await db.scalars(text(
                    "SELECT sales.region FROM (VALUES ('Finance'), ('Public')) AS sales(region) "
                    f"WHERE {predicate.sql_expression} ORDER BY sales.region"
                ))
                assert rows.all() == (["Finance", "Public"] if finance else ["Public"])

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://model-service") as client:
            # Carry the same bearer across the actual upstream lookup boundary.
            def upstream_client(**kwargs):
                return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), **kwargs)

            monkeypatch.setattr("shared.auth.pat_session.httpx", SimpleNamespace(AsyncClient=upstream_client))

            async def login(path="/login"):
                client.cookies.clear()
                response = await client.post(
                    f"/api/v1/auth{path}", headers={"X-Tessallite-Client": "pat"},
                    json={"email": email, "tenant_id": TENANT, "password": token},
                )
                assert response.status_code == 200, response.text
                bearer = response.json()["access_token"]
                assert decode_access_token(bearer)["role"] == "viewer"
                return bearer

            async def assert_discovery(bearer, *, finance, viewer=False):
                headers = {"Authorization": f"Bearer {bearer}"}
                expected_projects = {str(project_id): finance}
                expected_models = {str(model_id): False}
                if finance or viewer:
                    expected_models[str(sibling_id)] = finance
                if finance:
                    expected_projects[str(group_project_id)] = True

                discovered = await client.get("/api/v1/projects", headers=headers)
                assert discovered.status_code == 200, discovered.text
                assert {row["id"]: row["caller_can_author"] for row in discovered.json()} == expected_projects

                listed = await client.get(f"/api/v1/projects/{project_id}/models", headers=headers)
                assert listed.status_code == 200, listed.text
                assert {row["id"]: row["caller_can_author"] for row in listed.json()} == expected_models

                group_list = await client.get(f"/api/v1/projects/{group_project_id}/models", headers=headers)
                assert group_list.status_code == (200 if finance else 403), group_list.text
                if finance:
                    assert {row["id"]: row["caller_can_author"] for row in group_list.json()} == {
                        str(group_model_id): True,
                    }

            for path in ("/login", "/login/discover"):
                rejected = await client.post(
                    f"/api/v1/auth{path}", headers={"X-Tessallite-Client": "spa"},
                    json={"email": email, "tenant_id": TENANT, "password": token},
                )
                assert rejected.status_code == 401, rejected.text
                assert not rejected.cookies

            issued = await login()
            await sso.put_sso_config({"jit_default_role": "model_technical"}, ADMIN)
            async with factory() as db:
                saved = await db.get(LocalUser, user.id)
                assert (saved.role, saved.role_source) == ("viewer", "sso")
                _, browser_role = await jit_adopt_user(
                    db, ldap_backend.LdapAuthBackend()._identity(entry, fallback_email=email), TENANT, token_claims={},
                )
                assert browser_role == "viewer"
            assert (await client.get("/api/v1/auth/users/me")).status_code == 401
            await assert_access(issued, finance=True, upstream=True)
            await assert_discovery(issued, finance=True)
            discovered_token = await login("/login/discover")
            await assert_access(discovered_token, finance=True)
            await assert_discovery(discovered_token, finance=True)
            headers = {"Authorization": f"Bearer {issued}"}
            before = await client.get("/api/v1/auth/users/me", headers=headers)
            assert before.status_code == 200, before.text
            assert before.headers[PAT_ACCESS_REVISION_HEADER] == decode_access_token(issued)["pat_access_revision"]
            legacy_claims = decode_access_token(issued)
            for key in ("pat_session", "pat_access_revision", "pat_account_role"):
                del legacy_claims[key]
            legacy = jwt.encode(legacy_claims, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)

            # Change only directory membership. Neither the JWT nor the
            # saved SSO bindings are updated by another sign-in.
            entry.memberOf = [viewer_group]
            await assert_access(issued, finance=False, viewer=True, upstream=True)
            await assert_discovery(issued, finance=False, viewer=True)
            after = await client.get("/api/v1/auth/users/me", headers=headers)
            assert after.status_code == 200, after.text
            assert after.headers[PAT_ACCESS_REVISION_HEADER] != before.headers[PAT_ACCESS_REVISION_HEADER]
            await assert_access(legacy, finance=False, viewer=True)
            renewed = await login()
            await assert_access(renewed, finance=False, viewer=True)
            await assert_discovery(renewed, finance=False, viewer=True)
            entry.memberOf = [group, viewer_group]

            connection.search.side_effect = OSError("directory unavailable")
            await assert_access(issued, finance=False)
            await assert_discovery(issued, finance=False)
            renewed = await login("/login/discover")
            await assert_access(renewed, finance=False)
            await assert_discovery(renewed, finance=False)
            connection.search.side_effect = None

            entry.entryUUID = SimpleNamespace(raw_values=[b"ca0b1dae-35f9-4a27-9c6a-0a2cec052bdb"])
            await assert_access(issued, finance=False)
            entry.entryUUID = ldap_id
            entry.memberOf = [group, "x" * 100_000]
            await assert_access(issued, finance=False)
            entry.memberOf = [group, viewer_group]

            # A disabled or removed entry ends every token session and token
            # sign-in, here and behind another service, until it is restored.
            async def assert_refused():
                for upstream in (False, True):
                    with pytest.raises(HTTPException) as refused:
                        await assert_access(issued, finance=False, upstream=upstream)
                    assert refused.value.status_code == 401
                for path in ("/login", "/login/discover"):
                    client.cookies.clear()
                    response = await client.post(
                        f"/api/v1/auth{path}", headers={"X-Tessallite-Client": "pat"},
                        json={"email": email, "tenant_id": TENANT, "password": token},
                    )
                    assert response.status_code == 401, response.text

            entry.userAccountControl = "514"
            await assert_refused()

            def filtered_search(_base, query, **kwargs):
                connection.entries = [entry] if query.startswith("(entryUUID=") else []

            connection.search.side_effect = filtered_search
            await assert_refused()
            entry.userAccountControl = "512"
            await assert_access(issued, finance=False)
            connection.search.side_effect = None
            await assert_access(issued, finance=True)
            connection.entries = []
            await assert_refused()
            connection.entries = [entry]
            await assert_access(issued, finance=True)

            monkeypatch.setattr(settings, "LDAP_URL", "")
            await assert_access(issued, finance=False)
            await assert_access(await login(), finance=False)

            # An Excel directory password sign-in is renewed only while the
            # directory still verifies the groups and claims it carries.
            async def excel_sign_in(expected=200):
                client.cookies.clear()
                response = await client.post(
                    "/api/v1/auth/login", headers={"X-Tessallite-Client": "excel"},
                    json={"email": email, "tenant_id": TENANT, "password": "directory-password"},
                )
                assert response.status_code == expected, response.text
                return response.json().get("access_token")

            async def renew(bearer):
                return await client.post("/api/v1/auth/refresh", headers={
                    "Authorization": f"Bearer {bearer}", "X-Tessallite-Client": "excel",
                })

            monkeypatch.setattr(settings, "LDAP_URL", "ldaps://directory.example.com")
            excel = await excel_sign_in()
            assert not decode_access_token(excel)["pat_session"]
            await assert_access(excel, finance=True)
            assert (await renew(excel)).status_code == 401  # no authoritative status
            entry.userAccountControl = SimpleNamespace(raw_values=[b"512"])
            renewal = await renew(excel)
            assert renewal.status_code == 200, renewal.text
            await assert_access(renewal.json()["access_token"], finance=True)

            entry.userAccountControl.raw_values = [b"514"]
            user_conn.bind.return_value = False
            assert await excel_sign_in(401) is None
            assert (await renew(excel)).status_code == 401
            user_conn.bind.return_value = True
            entry.userAccountControl.raw_values = [b"512"]

            connection.search.side_effect = OSError("directory unavailable")
            assert (await renew(excel)).status_code == 401
            connection.search.side_effect = None

            entry.memberOf = [viewer_group]
            assert (await renew(excel)).status_code == 401
            await assert_access(await excel_sign_in(), finance=False, viewer=True)


@pytest.mark.parametrize("provider,backend,singleton", [
    ("entra", "oidc", False), ("entra", "oidc", True), ("entra", "saml", False),
    ("okta", "oidc", False), ("okta", "oidc", True), ("okta", "saml", False), ("okta-org", "oidc", False),
])
async def test_sso_pat_rechecks_project_and_row_access(
    provider, backend, singleton, monkeypatch, tenant_db, tenant_schema_pool,
):
    from json import dumps
    from urllib.parse import parse_qs

    from pydantic import SecretStr
    from src.auth import entra_directory, okta_directory
    from src.auth.claim_bounds import bound_login_claims
    from src.auth.pat import resolve_pat_access

    app_id, graph_app, other_app, directory, other_directory = (str(uuid4()) for _ in range(5))
    email = "reporter@example.com"
    settings = get_settings()
    group_claim = "groups"
    profile_claim = "department"
    source = "oidc_scope" if backend == "oidc" else "saml_claim"
    scalar_okta_group = provider == "okta" and backend == "oidc" and singleton
    office = "Finance" if backend == "oidc" else ["Finance"]
    claim_scope = "reports:read" if backend == "oidc" else ["reports:read"]
    org_url = "https://reporting.okta.com"
    if provider == "entra":
        verifier = entra_directory
        setting = "AUTH_ENTRA_PAT_DIRECTORIES"
        account, group, other_group = (str(uuid4()) for _ in range(3))
        profile_field = "department"
        if backend == "oidc":
            issuer = f"https://login.microsoftonline.com/{directory}/v2.0"
            claims = {"tid": directory, "oid": account}
            tenant_app = {"oidc_client_id": app_id}
        else:
            profile_claim = "https://example.com/claims/cost-center"
            profile_field = f"extension_{uuid4().hex}_costCenter"
            group_claim = "http://schemas.microsoft.com/ws/2008/06/identity/claims/groups"
            metadata = (f"https://login.microsoftonline.com/{directory}/"
                        f"federationmetadata/2007-06/federationmetadata.xml?appid={app_id}")
            entity_id = f"https://sts.windows.net/{directory}/"
            claims = {
                "http://schemas.microsoft.com/identity/claims/tenantid": [directory],
                "http://schemas.microsoft.com/identity/claims/objectidentifier": [account],
            }
            tenant_app = {"saml_app_id": app_id}
        tenant_config = {
            **tenant_app, "directory_id": directory, "graph_client_id": graph_app,
            "graph_client_secret": "tenant-graph-secret",
            "profile_claims": {} if backend == "oidc" else {profile_claim: profile_field},
        }
        other_config = {**tenant_config, "directory_id": other_directory, "graph_client_id": other_app}
        user_url = f"https://graph.microsoft.com/v1.0/users/{account}"
    else:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        verifier = okta_directory
        setting = "AUTH_OKTA_PAT_DIRECTORIES"
        account = "00uReporter"
        group, other_group = "Reporting reviewers", "Unrelated"
        group_ids = {group: "00gReporting", other_group: "00gUnrelated"}
        profile_field = "department"
        if backend == "oidc":
            issuer = org_url if provider == "okta-org" else f"{org_url}/oauth2/default"
            if provider == "okta-org":
                profile_claim, profile_field = "name", "displayName"
            group_claim = "reporting_groups"
            claims = {"sub" if provider == "okta-org" else "okta_user_id": account}
            tenant_app = {"oidc_issuer": issuer, "oidc_client_id": app_id, "oidc_groups_claim": group_claim}
        else:
            metadata = f"{org_url}/app/reporting/exkReporting/sso/saml/metadata"
            entity_id = "http://www.okta.com/exkReporting"
            group_claim = "reporting_groups"
            claims = {"okta_user_id": [account]}
            tenant_app = {
                "saml_metadata_url": metadata, "saml_entity_id": entity_id, "saml_groups_attribute": group_claim,
            }
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private_key = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ).decode()
        tenant_config = {
            **tenant_app, "org_url": org_url, "service_client_id": graph_app, "service_key_id": "key",
            "service_private_key": private_key, "groups_by_id": {v: k for k, v in group_ids.items()},
            "profile_claims": {profile_claim: profile_field},
        }
        other_config = {
            **tenant_config, "org_url": "https://different.okta.com", "service_client_id": other_app,
            "service_private_key": "other-key",
        }
        if backend == "oidc":
            other_config["oidc_issuer"] = issuer.replace(org_url, other_config["org_url"])
        else:
            other_config["saml_metadata_url"] = metadata.replace(org_url, other_config["org_url"])
        user_url = f"{org_url}/api/v1/users/{account}"

    released_groups = [group] if singleton else [group, other_group]
    claims.update({group_claim: group if singleton else released_groups, profile_claim: office, "scope": claim_scope})
    if backend == "oidc":
        link = verifier.oidc_directory_link(issuer, app_id, claims)
        overlay = {"oidc": {
            "issuer": issuer, "client_id": app_id, "client_secret": "sign-in-secret", "groups_claim": group_claim,
        }}
    else:
        link = verifier.saml_directory_link(metadata, entity_id, claims)
        overlay = {"saml": {"idp_metadata_url": metadata, "groups_attribute": group_claim}}
    assert link
    identity = UserIdentity(
        email=email, source_backend=backend, groups=released_groups, groups_claim_present=True,
        raw_claims=claims, directory_id=link,
    )
    monkeypatch.setattr(settings, setting, SecretStr(dumps({TENANT: tenant_config, "another-tenant": other_config})))

    present = True
    other_present = False
    department = "Finance"
    unavailable = False
    wrong_account = False
    invalid_page = False
    account_state = "active"
    directory_requests = []

    def directory_api(request):
        directory_requests.append(request)
        if request.method == "POST":
            body = parse_qs(request.content.decode())
            if provider == "entra":
                assert str(request.url) == f"https://login.microsoftonline.com/{directory}/oauth2/v2.0/token"
                assert body == {
                    "grant_type": ["client_credentials"], "client_id": [graph_app],
                    "client_secret": ["tenant-graph-secret"], "scope": ["https://graph.microsoft.com/.default"],
                }
            else:
                assert str(request.url) == f"{org_url}/oauth2/v1/token"
                assert body["grant_type"] == ["client_credentials"]
                assert body["scope"] == ["okta.users.read"]
                assert body["client_assertion_type"] == ["urn:ietf:params:oauth:client-assertion-type:jwt-bearer"]
                assertion = body["client_assertion"][0]
                assert jwt.get_unverified_header(assertion)["kid"] == "key"
                service_claims = jwt.decode(assertion, key.public_key(), algorithms=["RS256"], audience=str(request.url))
                assert service_claims["iss"] == service_claims["sub"] == graph_app
            return httpx.Response(200, json={"access_token": "directory-token"})
        assert request.headers["Authorization"] == "Bearer directory-token"
        if unavailable:
            return httpx.Response(503)
        groups = [value for value, active in ((group, present), (other_group, other_present)) if active]
        if provider == "entra":
            if request.url.path.endswith("/transitiveMemberOf"):
                if "$skiptoken" not in request.url.params:
                    return httpx.Response(200, json={
                        "value": [],
                        "@odata.nextLink": f"{user_url}/transitiveMemberOf?$skiptoken=page-two",
                    })
                return httpx.Response(200, json={"value": [
                    {"@odata.type": "#microsoft.graph.group", "id": value} for value in groups
                ]})
            assert str(request.url).startswith(f"{user_url}?")
            assert set(request.url.params["$select"].split(",")) <= {"id", "accountEnabled", profile_field}
            if account_state == "deleted":
                return httpx.Response(404)
            return httpx.Response(200, json={
                "id": str(uuid4()) if wrong_account else account,
                "accountEnabled": account_state == "active", profile_field: department,
            })
        if request.url.path.endswith("/groups"):
            if "after" not in request.url.params:
                next_url = "https://different.okta.com/groups" if invalid_page else f"{user_url}/groups?after=page-two"
                return httpx.Response(200, json=[], headers={"Link": f'<{next_url}>; rel="next"'})
            return httpx.Response(200, json=[{"id": group_ids[value], "profile": {"name": value}} for value in groups])
        assert str(request.url) == user_url
        if account_state == "deleted":
            return httpx.Response(404)
        return httpx.Response(200, json={
            "id": "00uReplacement" if wrong_account else account,
            "status": "ACTIVE" if account_state == "active" else "SUSPENDED", "profile": {profile_field: department},
        })

    def directory_client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(directory_api), **kwargs)

    monkeypatch.setattr(verifier, "httpx", SimpleNamespace(AsyncClient=directory_client, HTTPError=httpx.HTTPError))
    monkeypatch.setattr(auth, "get_auth_chain", lambda: PatTerminalAuthChain([pat_backend.PatAuthBackend()]))
    monkeypatch.setattr(auth, "assert_not_locked", AsyncMock())
    monkeypatch.setattr(auth, "record_login_success", AsyncMock())

    tables = (
        "audit_events", "idp_group_role_mappings", "local_users", "personal_access_tokens",
        "projects", "project_settings", "row_security_rules", "tenant_settings", "user_access_bindings",
    )
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _):
        get_db = tenant_db(factory)
        monkeypatch.setattr("shared.db.session.get_tenant_db", get_db)
        pat, prefix, token_hash = generate_token()
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = await db.scalar(select(Project.id))
            await acquire_model_definition_lock(db, model_id)
            db.add_all([
                TenantSetting(key=sso.SSO_CONFIG_KEY, value_json=overlay),
                RowSecurityRule(
                    model_id=model_id, name="Scope rows", dimension_path="region",
                    rule_type="role_predicate", attribute_source=source, attribute_claim_name="scope",
                    applies_to_roles=["reports:read"], predicate_expression="dimension_equals('region', 'Scope')",
                ),
                RowSecurityRule(
                    model_id=model_id, name="Group rows", dimension_path="region",
                    rule_type="role_predicate", attribute_source="idp_group", applies_to_roles=[group],
                    predicate_expression="dimension_equals('region', 'Group')",
                ),
                RowSecurityRule(
                    model_id=model_id, name="Department rows", dimension_path="region",
                    rule_type="role_predicate", attribute_source=source, attribute_claim_name=profile_claim,
                    applies_to_roles=["Finance"], predicate_expression="dimension_equals('region', 'Department')",
                ),
                RowSecurityRule(
                    model_id=model_id, name="Operations rows", dimension_path="region",
                    rule_type="role_predicate", attribute_source=source, attribute_claim_name=profile_claim,
                    applies_to_roles=["Operations"], predicate_expression="dimension_equals('region', 'Operations')",
                ),
                RowSecurityRule(
                    model_id=model_id, name="Other group rows", dimension_path="region",
                    rule_type="role_predicate", attribute_source=source, attribute_claim_name=group_claim,
                    applies_to_roles=[other_group], predicate_expression="dimension_equals('region', 'Unrelated')",
                ),
            ])
            if scalar_okta_group:
                db.add(RowSecurityRule(
                    model_id=model_id, name="Group claim rows", dimension_path="region",
                    rule_type="role_predicate", attribute_source=source, attribute_claim_name=group_claim,
                    applies_to_roles=["Reporting"], predicate_expression="dimension_equals('region', 'Group claim')",
                ))
            await db.commit()
        await group_mappings.create_group_mapping(
            group_mappings.GroupMappingCreate(idp_group_name=group, project_id=project_id, role="admin"), ADMIN,
        )
        async with factory() as db:
            browser_claims = await bound_login_claims(db, identity)
            user, _ = await jit_adopt_user(db, identity, TENANT, token_claims=browser_claims)
            db.add_all([
                PersonalAccessToken(
                    user_id=user.id, token_prefix=prefix, token_hash=token_hash,
                    expires_at=datetime.now(timezone.utc) + timedelta(days=1),
                ),
                UserAccessBinding(
                    user_identity=email, role="viewer", project_id=project_id, model_id=model_id, source="manual",
                ),
            ])
            await db.commit()
            requests_before = len(directory_requests)
            crossed = await resolve_pat_access(db, user, "another-tenant", [group])
            assert not crossed.project_roles and not crossed.groups and not crossed.claims
            assert len(directory_requests) == requests_before

        async def assert_access(bearer, *, admin, regions, legacy_group_claim=False):
            caller = await get_current_user(Request({
                "type": "http", "app": app, "headers": [(b"authorization", f"Bearer {bearer}".encode())],
            }))
            async with factory() as db:
                if admin:
                    await ensure_project_model_access(db, caller, project_id=project_id, min_role="admin")
                else:
                    with pytest.raises(HTTPException, match="no binding"):
                        await ensure_project_model_access(db, caller, project_id=project_id)
                await ensure_project_model_access(db, caller, project_id=project_id, model_id=model_id)
                predicate = await compile_row_security(
                    model_id, Principal.from_current_user(caller), db,
                    model_scope={
                        "group_id": "sales", "groups": {"sales": {"sales"}},
                        "dimensions": {
                            "region": {
                                "column_name": "region", "data_type": "text",
                                "families": frozenset({"sales"}), "owners": [("region", "sales")],
                            },
                        },
                    },
                )
                rows = await db.scalars(text(
                    "SELECT sales.region FROM (VALUES ('Department'), ('Group'), ('Group claim'), "
                    "('Operations'), ('Unrelated')) "
                    "AS sales(region) "
                    f"WHERE {predicate.sql_expression} ORDER BY sales.region"
                ))
                if scalar_okta_group and "Group" in regions and not legacy_group_claim:
                    regions = sorted([*regions, "Group claim"])
                assert rows.all() == regions

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://model-service") as client:
            async def sign_in():
                client.cookies.clear()
                response = await client.post(
                    "/api/v1/auth/login", headers={"X-Tessallite-Client": "pat"},
                    json={"email": email, "tenant_id": TENANT, "password": pat},
                )
                assert response.status_code == 200, response.text
                return response.json()["access_token"]

            issued = await sign_in()
            assert "scope" not in decode_access_token(issued).get("claims", {})
            await assert_access(issued, admin=True, regions=["Department", "Group"])
            other_present = not singleton
            browser = create_access_token(
                sub=email, account_id=user.id, tenant_id=TENANT, role=user.role, groups=released_groups,
                claims=browser_claims, token_version=user.token_version,
            )
            expected_regions = ["Department", "Group"] + ([] if singleton else ["Unrelated"])
            await assert_access(browser, admin=True, regions=expected_regions)
            await assert_access(await sign_in(), admin=True, regions=expected_regions)
            if provider != "entra":
                invalid_page = True
                requests_before = len(directory_requests)
                await assert_access(issued, admin=False, regions=[])
                assert {request.url.host for request in directory_requests[requests_before:]} == {"reporting.okta.com"}
                invalid_page = False
            wrong_account = True
            await assert_access(issued, admin=False, regions=[])
            wrong_account = False
            department = "Operations"
            await assert_access(issued, admin=True, regions=["Group"])
            await assert_access(await sign_in(), admin=True, regions=expected_regions[1:])
            other_present = False
            present = False
            await assert_access(issued, admin=False, regions=[])
            await assert_access(await sign_in(), admin=False, regions=[])

            present = True
            department = "Finance"
            unavailable = True
            await assert_access(issued, admin=False, regions=[])
            failed_login = await sign_in()
            await assert_access(failed_login, admin=False, regions=[])
            # A bearer issued with reduced access cannot recover the group
            # simply because the directory starts answering again.
            unavailable = False
            await assert_access(failed_login, admin=False, regions=["Department"])

            department = "Operations"
            updated_claims = {**claims, profile_claim: department if backend == "oidc" else [department]}
            async with factory() as db:
                updated_identity = replace(identity, raw_claims=updated_claims)
                await jit_adopt_user(
                    db, updated_identity, TENANT, token_claims=await bound_login_claims(db, updated_identity),
                )
            await assert_access(await sign_in(), admin=True, regions=["Group", "Operations"])

            # A disabled or deleted directory account has no valid token; the
            # refusal ends when the directory reports the account active.
            for account_state in ("disabled", "deleted"):
                with pytest.raises(HTTPException) as refused:
                    await assert_access(issued, admin=False, regions=[])
                assert refused.value.status_code == 401
                client.cookies.clear()
                response = await client.post(
                    "/api/v1/auth/login", headers={"X-Tessallite-Client": "pat"},
                    json={"email": email, "tenant_id": TENANT, "password": pat},
                )
                assert response.status_code == 401, response.text
            # A release with only the stable link must still reach the status check.
            async with factory() as db:
                stored_user = await db.get(LocalUser, user.id)
                original = stored_user.sso_token_attributes
                link_key = "entra_link" if provider == "entra" else "okta_link"
                stored_user.sso_token_attributes = {link_key: original[link_key]}
                await db.commit()
                account_state = "disabled"
                with pytest.raises(HTTPException) as refused:
                    await assert_access(issued, admin=False, regions=[])
                assert refused.value.status_code == 401
                account_state = "active"
                await assert_access(issued, admin=False, regions=[])
                stored_user.sso_token_attributes = original
                await db.commit()
            await assert_access(await sign_in(), admin=True, regions=["Group", "Operations"])

            if scalar_okta_group:
                async with factory() as db:
                    stored_user = await db.get(LocalUser, user.id)
                    stored_user.sso_token_attributes = {
                        **stored_user.sso_token_attributes, "okta_released_group_claim": True,
                    }
                    await db.commit()
                await assert_access(await sign_in(), admin=True, regions=["Group", "Operations"], legacy_group_claim=True)

            async with factory() as db:
                config = await db.get(TenantSetting, sso.SSO_CONFIG_KEY)
                config.value_json = {
                    "oidc": {"issuer": "https://another.example", "client_id": app_id, "client_secret": "other"},
                    "saml": {"idp_metadata_url": "https://another.example/metadata"},
                }
                await db.commit()
            requests_before = len(directory_requests)
            await assert_access(issued, admin=False, regions=[])
            assert len(directory_requests) == requests_before

            # A fresh interactive sign-in during a verifier configuration change
            # supersedes the old claim release while retaining the account link.
            with monkeypatch.context() as unconfigured:
                unconfigured.setattr(settings, setting, SecretStr("{}"))
                async with factory() as db:
                    config = await db.get(TenantSetting, sso.SSO_CONFIG_KEY)
                    config.value_json = overlay
                    await jit_adopt_user(db, replace(identity, groups=[], raw_claims={}), TENANT, token_claims={})
            await assert_access(await sign_in(), admin=False, regions=[])
            async with factory() as db:
                replacement = replace(identity, directory_id=f"{link}:replacement")
                with pytest.raises(HTTPException, match="Account linking"):
                    await jit_adopt_user(db, replacement, TENANT, token_claims=claims)


def _account_headers(account):
    token = create_access_token(
        account.email, TENANT, role=account.role, account_id=account.id, token_version=0,
    )
    return {"Authorization": f"Bearer {token}"}


async def test_token_lifetime_is_bounded_for_members_and_administrators(monkeypatch, tenant_db, tenant_schema_pool):
    tables = ("local_users", "tenant_settings", "personal_access_tokens", "audit_events")
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _):
        monkeypatch.setattr(pat_tokens, "get_tenant_db", tenant_db(factory))
        async with factory.begin() as db:
            user = LocalUser(username="member", email="member@example.com", hashed_password="unused")
            admin = LocalUser(
                username="admin", email="admin@example.com", hashed_password="unused",
                role="tenant_admin", auth_source="oidc",
            )
            db.add_all([user, admin])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            for account, options, days in (
                (user, {}, 90), (admin, {"expires_in_days": None}, 90), (admin, {"expires_in_days": 365}, 365),
            ):
                result = await client.post("/api/v1/auth/tokens", headers=_account_headers(account), json=options)
                assert result.status_code == 201
                async with factory() as db:
                    saved = await db.get(PersonalAccessToken, UUID(result.json()["pat"]["id"]))
                    assert saved.user_id == account.id
                    assert saved.expires_at - saved.created_at == timedelta(days=days)
            refused = await client.post(
                "/api/v1/auth/tokens", headers=_account_headers(admin), json={"expires_in_days": 366},
            )
            assert refused.status_code == 422


async def test_local_password_change_requires_current_password_and_ends_pending_sign_ins(
    monkeypatch, tenant_db, tenant_schema_pool,
):
    """A password change ends issued sessions and refuses every sign-in whose
    password check passed before the change but had not yet received a session.

    Covers Bug-14021 and Bug-18423.
    """
    from shared.auth import lockout

    monkeypatch.setattr(lockout, "_MAX_FAILURES", 3)
    monkeypatch.setitem(bootstrap._SNAPSHOT, "xmla.windows_auth.enabled", True)
    monkeypatch.setattr(
        auth,
        "get_auth_chain",
        lambda: PatTerminalAuthChain([pat_backend.PatAuthBackend(), LocalAuthBackend()]),
    )
    tables = ("audit_events", "local_users", "row_security_rules", "tenant_settings")
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _):
        tenant_db(factory)
        old, new = f"Old1{uuid4()}", f"New2{uuid4()}"
        p2, p3, p4 = f"Next2{uuid4()}", f"Next3{uuid4()}", f"Next4{uuid4()}"
        async with factory.begin() as db:
            user = LocalUser(username="member", email="member@example.com", hashed_password=hash_password(old))
            external = LocalUser(
                username="admin", email="admin@example.com", hashed_password="unused",
                role="tenant_admin", auth_source="oidc",
            )
            db.add_all([
                user,
                external,
                TenantSetting(key=ntlm_password.SETTING, value_json=True),
            ])

        change = "/api/v1/auth/users/me/change-password"
        data = {"current_password": old, "password": new}
        transport = httpx.ASGITransport(app=app, client=(PASSWORD_CLIENT, 40000))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            async def sign_in_direct(password: str):
                response = await client.post(
                    "/api/v1/auth/login",
                    headers={"X-Tessallite-Client": "api"},
                    json={"tenant_id": TENANT, "email": user.email, "password": password},
                )
                client.cookies.clear()
                return response

            async def sign_in_discover(password: str):
                response = await client.post(
                    "/api/v1/auth/login/discover",
                    headers={"X-Tessallite-Client": "api"},
                    json={"tenant_id": TENANT, "email": user.email, "password": password},
                )
                client.cookies.clear()
                return response

            async def sign_in_ntlm(password: str):
                negotiate = negotiate_message()
                first = await client.post(
                    "/api/v1/auth/login/windows",
                    headers={**internal_request_headers(), "X-Tessallite-Client": "api"},
                    json={"token": base64.b64encode(negotiate).decode(), "tenant_id": TENANT},
                )
                assert first.status_code == 401, first.text
                leg = first.json()
                proof = authenticate_message(
                    negotiate, base64.b64decode(leg["challenge"]),
                    user=user.email, domain="", password=password,
                )
                response = await client.post(
                    "/api/v1/auth/login/windows",
                    headers={**internal_request_headers(), "X-Tessallite-Client": "api"},
                    json={
                        "token": base64.b64encode(proof).decode(),
                        "handshake": leg["handshake"],
                        "tenant_id": TENANT,
                    },
                )
                client.cookies.clear()
                return response

            async def assert_session_active(token: str) -> dict[str, str]:
                headers = {"Authorization": f"Bearer {token}"}
                me = await client.get("/api/v1/auth/users/me", headers=headers)
                assert me.status_code == 200, me.text
                return headers

            refused = await client.post(change, headers=_account_headers(external), json=data)
            assert refused.status_code == 403, refused.text
            assert refused.json()["detail"] == "Externally managed password"
            initial_headers = _account_headers(user)
            for value, expected in (("short", 422), (old, 422), ("é" * 36 + "Aa1", 400), ("tesspat_" + new, 422)):
                assert (
                    await client.post(change, headers=initial_headers, json={**data, "password": value})
                ).status_code == expected
            wrong = await client.post(change, headers=initial_headers, json={**data, "current_password": new})
            assert wrong.status_code == 400
            async with sessions.SystemSessionLocal() as db:
                assert await db.scalar(select(func.count(LoginAddressFailure.slot)).where(
                    LoginAddressFailure.client_address == PASSWORD_CLIENT,
                )) == 1
                assert await db.scalar(select(LoginLockout.failed_count).where(
                    LoginLockout.scope_key == TENANT, LoginLockout.email_canonical == user.email,
                )) == 1
            assert (await client.post(change, headers=initial_headers, json=data)).status_code == 204
            assert (await client.get("/api/v1/auth/users/me", headers=initial_headers)).status_code == 401

            signed_in = await sign_in_direct(new)
            assert signed_in.status_code == 200, signed_in.text
            active_headers = await assert_session_active(signed_in.json()["access_token"])

            # Pause direct sign-in after verification releases its locks and
            # replace the password before session issuance begins.
            original_get_tenant_db = auth.get_tenant_db
            with monkeypatch.context() as race:
                async def change_after_verification(tenant_id):
                    async with asynccontextmanager(original_get_tenant_db)(tenant_id) as db:
                        yield db
                    race.undo()
                    changed = await client.post(
                        change, headers=active_headers,
                        json={"current_password": new, "password": p2},
                    )
                    assert changed.status_code == 204, changed.text

                race.setattr(auth, "get_tenant_db", change_after_verification)
                raced = await sign_in_direct(new)
            assert raced.status_code == 401, raced.text
            assert "access_token" not in raced.json() and not raced.cookies
            assert (await client.get("/api/v1/auth/users/me", headers=active_headers)).status_code == 401
            assert (await sign_in_direct(new)).status_code == 401
            fresh = await sign_in_direct(p2)
            assert fresh.status_code == 200, fresh.text
            active_headers = await assert_session_active(fresh.json()["access_token"])

            # Exercise discovery and local-password NTLM through the same
            # verification-to-issuance boundary.
            for target_module, sign_in, current_pw, next_pw in (
                (auth, sign_in_discover, p2, p3),
                (auth_windows, sign_in_ntlm, p3, p4),
            ):
                original_issue = target_module.issue_discovered_login
                with monkeypatch.context() as race:
                    async def change_before_issuance(*args, **kwargs):
                        race.undo()
                        changed = await client.post(
                            change, headers=active_headers,
                            json={"current_password": current_pw, "password": next_pw},
                        )
                        assert changed.status_code == 204, changed.text
                        return await original_issue(*args, **kwargs)

                    race.setattr(target_module, "issue_discovered_login", change_before_issuance)
                    raced = await sign_in(current_pw)
                assert raced.status_code == 401, raced.text
                assert "access_token" not in raced.json() and not raced.cookies
                assert (await client.get("/api/v1/auth/users/me", headers=active_headers)).status_code == 401
                assert (await sign_in(current_pw)).status_code == 401
                fresh = await sign_in(next_pw)
                assert fresh.status_code == 200, fresh.text
                active_headers = await assert_session_active(fresh.json()["access_token"])

        async with factory() as db:
            assert await authenticate_user(db, user.email, old) is None
            assert await authenticate_user(db, user.email, p3) is None
            assert (await authenticate_user(db, user.email, p4)).id == user.id
            assert (await db.get(LocalUser, user.id)).token_version == 4
            assert (await db.get(LocalUser, external.id)).token_version == 0
            assert await db.scalar(select(func.count(AuditEvent.id)).where(
                AuditEvent.action == "user.password_change",
                AuditEvent.target_id == user.id,
            )) == 4


@pytest.mark.parametrize("backend", ["oidc", "saml"])
async def test_sso_pat_follows_the_ldap_entry_of_a_directory_backed_provider(
    backend, monkeypatch, tenant_db, tenant_schema_pool,
):
    from src.auth.claim_bounds import bound_login_claims

    email = "analyst@example.com"
    analysts, unlisted = "report-analysts", "report-unlisted"
    analysts_dn = f"CN={analysts},CN=Users,DC=example,DC=com"
    ldap_id = SimpleNamespace(raw_values=[bytes.fromhex("8f3c2a1e5b7d4c9e0a1b2c3d4e5f6a7b")])
    entry = SimpleNamespace(
        entry_dn="CN=analyst,CN=Users,DC=example,DC=com", objectGUID=ldap_id, mail=email,
        displayName="Analyst", memberOf=[analysts_dn], userAccountControl="512", department="Finance",
    )
    connection = MagicMock(bound=True, entries=[entry], result={"result": 0})
    monkeypatch.setattr(ldap_backend, "_Connection", MagicMock(return_value=connection))
    monkeypatch.setattr("src.auth.chain.ldap_backend_enabled", lambda: True)
    monkeypatch.setattr(get_settings(), "LDAP_URL", "ldaps://directory.example.com")
    monkeypatch.setattr(auth, "assert_not_locked", AsyncMock())
    monkeypatch.setattr(auth, "record_login_success", AsyncMock())
    monkeypatch.setattr(auth, "get_auth_chain", lambda: PatTerminalAuthChain([pat_backend.PatAuthBackend()]))
    if backend == "oidc":
        overlay = {"oidc": {
            "issuer": "https://idp.example.com/realms/reporting", "client_id": "tessallite",
            "client_secret": "sign-in-secret", "groups_claim": "groups",
        }}
        source = "oidc_scope"
    else:
        overlay = {"saml": {"idp_metadata_url": "https://idp.example.com/saml/metadata", "groups_attribute": "groups"}}
        source = "saml_claim"
    released = [analysts, unlisted]
    identity = UserIdentity(
        email=email, source_backend=backend, groups=released, groups_claim_present=True,
        raw_claims={"groups": released, "department": "Finance" if backend == "oidc" else ["Finance"]},
    )

    tables = (
        "audit_events", "idp_group_role_mappings", "local_users", "personal_access_tokens",
        "projects", "project_settings", "row_security_rules", "tenant_settings", "user_access_bindings",
    )
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _):
        get_db = tenant_db(factory)
        monkeypatch.setattr("shared.db.session.get_tenant_db", get_db)
        pat, prefix, token_hash = generate_token()
        async with factory() as db:
            model_id = await _seed_model(db)
            project_id = await db.scalar(select(Project.id))
            await acquire_model_definition_lock(db, model_id)
            db.add_all([
                TenantSetting(key=sso.SSO_CONFIG_KEY, value_json=overlay),
                RowSecurityRule(
                    model_id=model_id, name="Department rows", dimension_path="region",
                    rule_type="role_predicate", attribute_source=source, attribute_claim_name="department",
                    applies_to_roles=["Finance"], predicate_expression="dimension_equals('region', 'Finance')",
                ),
                RowSecurityRule(
                    model_id=model_id, name="Analyst rows", dimension_path="region",
                    rule_type="role_predicate", attribute_source="idp_group", applies_to_roles=[analysts],
                    predicate_expression="dimension_equals('region', 'Analysts')",
                ),
                RowSecurityRule(
                    model_id=model_id, name="Unlisted rows", dimension_path="region",
                    rule_type="role_predicate", attribute_source=source, attribute_claim_name="groups",
                    applies_to_roles=[unlisted], predicate_expression="dimension_equals('region', 'Unlisted')",
                ),
            ])
            await db.commit()
        await group_mappings.create_group_mapping(
            group_mappings.GroupMappingCreate(idp_group_name=analysts, project_id=project_id, role="admin"), ADMIN,
        )
        async with factory() as db:
            user, _ = await jit_adopt_user(db, identity, TENANT, token_claims=await bound_login_claims(db, identity))
            assert user.sso_token_attributes["ldap_entry_id"] == f"objectGUID:{ldap_id.raw_values[0].hex()}"
            db.add(PersonalAccessToken(
                user_id=user.id, token_prefix=prefix, token_hash=token_hash,
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            ))
            await db.commit()

        async with factory() as db:
            bounded = await bound_login_claims(db, identity)
            await jit_adopt_user(db, identity, TENANT, token_claims=bounded)
            entry.objectGUID = SimpleNamespace(raw_values=[b"replacement"])
            with pytest.raises(HTTPException, match="Account linking"):
                await jit_adopt_user(db, identity, TENANT, token_claims=bounded)
            entry.objectGUID = ldap_id

        async def assert_access(bearer, *, admin, department=False, interactive=False):
            caller = await get_current_user(Request({
                "type": "http", "app": app, "headers": [(b"authorization", f"Bearer {bearer}".encode())],
            }))
            async with factory() as db:
                if admin:
                    await ensure_project_model_access(db, caller, project_id=project_id, min_role="admin")
                else:
                    with pytest.raises(HTTPException, match="no binding"):
                        await ensure_project_model_access(db, caller, project_id=project_id)
                predicate = await compile_row_security(
                    model_id, Principal.from_current_user(caller), db,
                    model_scope={
                        "group_id": "sales", "groups": {"sales": {"sales"}},
                        "dimensions": {
                            "region": {
                                "column_name": "region", "data_type": "text",
                                "families": frozenset({"sales"}), "owners": [("region", "sales")],
                            },
                        },
                    },
                )
                rows = await db.scalars(text(
                    "SELECT sales.region FROM (VALUES ('Analysts'), ('Unlisted'), ('Finance')) AS sales(region) "
                    f"WHERE {predicate.sql_expression} ORDER BY sales.region"
                ))
                expected = ["Analysts"] if admin else []
                if department:
                    expected.append("Finance")
                if interactive:
                    expected.append("Unlisted")
                assert rows.all() == expected

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://model-service") as client:
            async def sign_in(expected=200):
                client.cookies.clear()
                response = await client.post(
                    "/api/v1/auth/login/discover", headers={"X-Tessallite-Client": "pat"},
                    json={"email": email, "tenant_id": TENANT, "password": pat},
                )
                assert response.status_code == expected, response.text
                return response.json().get("access_token")

            # Only the released group the directory entry still holds is kept,
            # in the project grant, the group rules and the signed groups claim.
            issued = await sign_in()
            session = decode_access_token(issued)
            assert session["groups"] == [analysts]
            assert session["claims"] == {"groups": [analysts], "department": bounded["department"]}
            interactive = create_access_token(
                sub=email, tenant_id=TENANT, role=user.role, account_id=user.id, token_version=user.token_version,
                groups=identity.groups, claims=bounded,
            )
            await assert_access(interactive, admin=True, department=True, interactive=True)
            await assert_access(issued, admin=True, department=True)
            entry.department = "Operations"
            await assert_access(issued, admin=True)
            del entry.department
            await assert_access(await sign_in(), admin=True)

            entry.memberOf = []
            await assert_access(issued, admin=False)
            entry.memberOf = [analysts_dn]
            await assert_access(issued, admin=True)

            entry.userAccountControl = "514"
            with pytest.raises(HTTPException) as refused:
                await assert_access(issued, admin=False)
            assert refused.value.status_code == 401
            await sign_in(401)
            entry.userAccountControl = "512"

            # Groups released by a provider the tenant has since replaced are
            # not verified by the directory.
            async with factory() as db:
                config = await db.get(TenantSetting, sso.SSO_CONFIG_KEY)
                config.value_json = {"oidc": {
                    "issuer": "https://other.example.com", "client_id": "tessallite", "client_secret": "other",
                }}
                await db.commit()
            await assert_access(issued, admin=False)
            assert not decode_access_token(await sign_in()).get("groups")
            async with factory() as db:
                with pytest.raises(HTTPException, match="Account linking"):
                    await jit_adopt_user(db, identity, TENANT, token_claims=bounded)
