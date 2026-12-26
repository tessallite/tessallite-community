"""Logout and token replay against the real revocation stores."""
from __future__ import annotations

import asyncio
import os
import time
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from jose import jwt

from shared.auth import authority_fence, browser_logout, embed_revocation
from shared.auth.backend import AuthChain, UserIdentity
from shared.auth.csrf import CSRFMiddleware
from shared.auth.middleware import (
    SYSTEM_ADMIN_TOKEN_VERSION_KEY,
    CurrentUser,
    _build_user_from_payload,
    get_current_user,
    get_system_admin_token_version,
    require_human_user,
    require_system_admin,
)
from shared.auth.pat_session import PatAccess
from shared.config.resolver import clear_cache
from shared.config.settings import get_settings
from shared.db import session as sessions
from shared.db.models import (
    AuditEvent, BrowserSession, EmbedTokenMint, LocalUser, LoginLockout, Model, PersonalAccessToken, Project, RevokedEmbedToken, SystemAuditEvent, SystemSetting, SystemTenant,
    TenantBrowserSession, TenantSetting, WebhookEndpoint,
)
from shared.security.credential_crypto import encrypt_json, encrypt_str
from shared import source_executor
from shared.source_pool import close_all_pools, reset_pool_manager_state
from shared.workload_binding import WorkloadCaller
from shared.tests.schema_setup import create_tenant_tables, tenant_tables
from src.api import admin, auth, model_settings, pat_tokens, tenants
from src.api.auth import router as auth_router
from src.auth import tenant_sessions
from src.auth.local_backend import create_access_token, create_embed_token, decode_access_token, hash_password

pytestmark = pytest.mark.integration


def _registry_row(slug, url):
    return SystemTenant(slug=slug, display_name=slug, db_schema_prefix=slug, encrypted_db_url=encrypt_str(url))


@pytest.mark.asyncio
async def test_embed_logout_persists_revocation_and_rejects_token_replay(monkeypatch):
    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not url:
        pytest.skip("requires an explicit disposable database")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(sessions, "SystemSessionLocal", factory)
    try:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE SCHEMA IF NOT EXISTS tess_system"))
            for table in (SystemTenant, RevokedEmbedToken):
                await connection.run_sync(table.__table__.create, checkfirst=True)
        async with factory.begin() as db:
            db.add(_registry_row("logout-test", url))
        token, _ = create_embed_token(user_identity="viewer@example.test", tenant_id="logout-test",
                                       capabilities=["query"], expiry_minutes=5)
        payload = decode_access_token(token)
        jti = UUID(payload["jti"])
        app = FastAPI()
        app.include_router(auth_router)
        probe = APIRouter()

        @probe.get("/identity")
        async def identity(user: CurrentUser = Depends(get_current_user)):
            return {"email": user.email}

        app.include_router(probe)
        headers = {"Authorization": f"Bearer {token}"}
        monkeypatch.setattr(embed_revocation, "_cache", {})
        monkeypatch.setattr(embed_revocation, "_cache_loaded_at", time.monotonic())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            before = await client.get("/identity", headers=headers)
            assert before.status_code == 200, before.text
            response = await client.post("/auth/logout", headers=headers)
            assert response.status_code == 200, response.text
            async with factory() as db:
                revoked = (await db.execute(select(RevokedEmbedToken).where(
                    RevokedEmbedToken.jti == jti, RevokedEmbedToken.tenant_id == "logout-test",
                ))).scalar_one()
                assert revoked.revoked_by == "viewer@example.test"
                assert revoked.expires_at.timestamp() == payload["exp"]
            # An independent replica must also reject the token on a cache miss.
            embed_revocation._cache.clear()
            replay = await client.get("/identity", headers=headers)
            assert replay.status_code == 401, replay.text
            assert replay.json()["detail"] == "Token has been revoked"
            assert (await client.post("/auth/logout", headers=headers)).status_code == 200
    finally:
        if "jti" in locals():
            async with factory() as db:
                await db.execute(delete(RevokedEmbedToken).where(
                    RevokedEmbedToken.jti == jti, RevokedEmbedToken.tenant_id == "logout-test",
                ))
                await db.commit()
        async with factory.begin() as db:
            await db.execute(delete(SystemTenant).where(SystemTenant.slug == "logout-test"))
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "system_admin"),
    [("before-renewal", False), ("after-renewal", False), ("legacy", False),
     ("failed-commit", False), ("before-renewal", True)],
    ids=["held-renewal", "delayed-response", "expired-legacy-browser", "failed-commit", "system-admin"],
)
async def test_browser_logout_preserves_independent_sign_ins_and_reporting(monkeypatch, scenario, system_admin):
    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not url:
        pytest.skip("requires an explicit disposable database")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(sessions, "SystemSessionLocal", factory)

    tenant_id = "__system__" if system_admin else "logout-test"
    email = f"logout-{uuid4()}@example.test"
    browser_ids = []

    async def tenant_factory(slug):
        assert slug == tenant_id
        return factory

    monkeypatch.setattr(sessions, "get_tenant_session_factory", tenant_factory)
    async def maintenance_db(slug):
        async with (await tenant_factory(slug))() as db:
            yield db

    monkeypatch.setattr(auth, "get_tenant_maintenance_db", maintenance_db)
    monkeypatch.setattr(browser_logout, "get_tenant_maintenance_db", maintenance_db)
    chain = AuthChain([SimpleNamespace(
        name="local", authenticate=AsyncMock(return_value=UserIdentity(email=email, source_backend="local")),
    )])
    monkeypatch.setattr(auth, "get_auth_chain", lambda: chain)
    monkeypatch.setattr(auth, "authenticate_system_admin", lambda *_: True)
    app = FastAPI()
    app.add_middleware(CSRFMiddleware)
    app.include_router(auth_router, prefix="/api/v1")

    refresh_ready, release_refresh = asyncio.Event(), asyncio.Event()
    api = "/api/v1/auth"
    login_url = f"{api}/system/login" if system_admin else f"{api}/login"
    identity_url = "/system-identity" if system_admin else f"{api}/users/me"
    logout_url, refresh_url = f"{api}/logout/session?revoke=true", f"{api}/refresh"
    login_body = {"email": email, "password": "fixture"}
    if not system_admin:
        login_body["tenant_id"] = tenant_id
    spa = {"X-Tessallite-Client": "spa"}

    @app.get("/system-identity")
    async def system_identity(user: CurrentUser = Depends(require_system_admin)):
        return {"email": user.email}

    @app.middleware("http")
    async def hold_renewed_response(request: Request, call_next):
        response = await call_next(request)
        if scenario == "after-renewal" and request.headers.get("x-delay-refresh"):
            refresh_ready.set()
            await release_refresh.wait()
        return response

    async def hold_authenticated_refresh(request: Request, user: CurrentUser = Depends(get_current_user)):
        if scenario == "before-renewal" and request.headers.get("x-delay-refresh"):
            refresh_ready.set()
            await release_refresh.wait()
        return await require_human_user(user)

    app.dependency_overrides[require_human_user] = hold_authenticated_refresh

    async def sign_in(browser):
        signed_in = await browser.post(login_url, json=login_body, headers=spa)
        assert signed_in.status_code == 200, signed_in.text
        assert "access_token" not in signed_in.json()
        csrf = signed_in.cookies[browser_logout.CSRF_COOKIE]
        browser_ids.append(browser_logout.session_id(csrf))
        cookie = browser_logout.access_cookie(browser_logout.session_id(csrf))
        return csrf, cookie, signed_in.cookies[cookie]

    def bearer(token):
        return {"Authorization": f"Bearer {token}"}

    try:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE SCHEMA IF NOT EXISTS tess_system"))
            for table in (SystemSetting, SystemAuditEvent, BrowserSession, LoginLockout,
                          AuditEvent, LocalUser, TenantSetting, TenantBrowserSession, SystemTenant):
                await connection.run_sync(table.__table__.create, checkfirst=True)

        if not system_admin:
            async with factory() as db:
                db.add(_registry_row(tenant_id, url))
                account = LocalUser(username=email, email=email, hashed_password="fixture", role="member")
                db.add(account)
                await db.commit()

        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="https://test.example") as browser,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test.example") as independent,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test.example") as renewal,
        ):
            _, independent_cookie, independent_token = await sign_in(independent)
            reporting_token = create_access_token(
                sub=email, tenant_id=tenant_id, role="system_admin" if system_admin else "member",
                token_version=await get_system_admin_token_version() if system_admin else 0,
                account_id=None if system_admin else account.id,
            )
            # For tenant users this is the same model-service check the JDBC/XMLA gateway uses
            # before accepting the reporting credential for a resumed session.
            assert (await independent.get(identity_url, headers=bearer(reporting_token))).status_code == 200

            if scenario == "legacy":
                # The pre-cutover browser reached expiry without a proof or a
                # completed upgrade refresh. A response from the old service
                # may still place its unexpired legacy cookie in the browser.
                csrf = "original-legacy-csrf"
                expired = create_access_token(
                    sub=email, tenant_id=tenant_id, role="member", token_version=0, expire_minutes=-1,
                )
                browser.cookies.set("access_token", expired)
                browser.cookies.set("csrf_token", csrf)
                assert (await browser.get(identity_url)).status_code == 401
                browser.cookies.clear()
                deadline = 0
                snapshot_get = auth.system_snapshot_get
                monkeypatch.setattr(auth, "system_snapshot_get", lambda key: (
                    deadline if key == "auth.legacy_browser_logout_deadline" else snapshot_get(key)
                ))
                assert (await browser.post(logout_url, json={"proof": csrf})).status_code == 202
                assert browser.cookies["legacy_logout_pending"] == "1"
                now = int(time.time())
                deadline = now + 60
                monkeypatch.setattr(auth, "time", lambda: now)
                status_url = f"{api}/logout/session?legacy_status=true"
                pending = await browser.post(status_url)
                assert pending.status_code == 202
                assert pending.headers["Retry-After"] == "60"
                assert not pending.cookies

                renewal.cookies.set("access_token", reporting_token)
                renewal.cookies.set("csrf_token", csrf)
                assert (await renewal.get(identity_url)).status_code == 401
                declined = await renewal.post(refresh_url, headers={"X-CSRF-Token": csrf})
                assert declined.status_code == 401
                assert not declined.cookies
                assert (await renewal.post(refresh_url, headers=bearer(reporting_token))).status_code == 401

                now = deadline
                assert (await browser.post(status_url)).status_code == 204
                assert "legacy_logout_pending" not in browser.cookies
                assert (await browser.get(identity_url, headers=bearer(expired))).status_code == 401
                replacement = await sign_in(browser)
                browser.cookies.update(renewal.cookies)
            elif scenario == "failed-commit":
                csrf, _, original_token = await sign_in(browser)
                renewal.cookies.update(browser.cookies)
                browser.cookies.clear()
                replacement = await sign_in(browser)
                original_id = browser_logout.session_id(csrf)
                audit_guard = f"reject_logout_{uuid4().hex}"
                async with factory.begin() as db:
                    await db.execute(delete(TenantBrowserSession).where(TenantBrowserSession.id == original_id))
                    await db.execute(update(BrowserSession).where(BrowserSession.id == original_id)
                                     .values(tenant_backed=False, subject=email))
                    await db.execute(text(f"""
                        CREATE FUNCTION {audit_guard}() RETURNS trigger LANGUAGE plpgsql AS $$
                        BEGIN RAISE EXCEPTION 'fixture commit failure'; END;
                        $$;
                    """))
                    await db.execute(text(f"""
                        CREATE CONSTRAINT TRIGGER {audit_guard} AFTER INSERT ON audit_events
                        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
                        WHEN (NEW.action = 'auth.logout' AND NEW.actor_email = '{email}')
                        EXECUTE FUNCTION {audit_guard}();
                    """))
                logout_events = select(AuditEvent.id).where(
                    AuditEvent.actor_email == email, AuditEvent.action == "auth.logout",
                )
                try:
                    assert (await browser.post(logout_url, json={"proof": csrf},
                                               headers={"X-CSRF-Token": replacement[0]})).status_code == 500
                    assert (await browser.get(identity_url, headers=bearer(original_token))).status_code == 200
                    async with factory() as db:
                        assert (await db.scalars(logout_events)).all() == []
                finally:
                    async with factory.begin() as db:
                        await db.execute(text(f"DROP TRIGGER {audit_guard} ON audit_events"))
                        await db.execute(text(f"DROP FUNCTION {audit_guard}()"))
                for _ in range(2):
                    assert (await browser.post(logout_url, json={"proof": csrf},
                                               headers={"X-CSRF-Token": replacement[0]})).status_code == 204
                assert (await browser.get(identity_url, headers=bearer(original_token))).status_code == 401
                async with factory() as db:
                    assert len((await db.scalars(logout_events)).all()) == 1
                assert (await renewal.post(refresh_url, headers={"X-CSRF-Token": csrf})).status_code == 401
            else:
                csrf, original_cookie, original_token = await sign_in(browser)
                assert original_cookie != independent_cookie
                renewal.cookies.update(browser.cookies)
                if scenario == "after-renewal":
                    sid = browser_logout.session_id(csrf)
                    access = PatAccess(role="member", groups=[], claims={}, project_roles={})
                    token = create_access_token(
                        sub=email, account_id=account.id, tenant_id=tenant_id, role="member", token_version=0,
                        browser_session_id=sid, pat_access_revision=access.revision(), pat_account_role="member",
                    )
                    app.state.resolve_pat_access = AsyncMock(return_value=access)
                    payload = decode_access_token(original_token)
                    del payload["pat_session"]
                    settings = get_settings()
                    unclassified = jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
                    for credential in (token, unclassified):
                        renewal.cookies.delete(original_cookie)
                        renewal.cookies.set(original_cookie, credential)
                        # The already-issued JWT is valid until its original expiry.
                        assert (await renewal.get(identity_url)).status_code == 200
                        declined = await renewal.post(refresh_url, headers={"X-CSRF-Token": csrf})
                        assert declined.status_code == 401, declined.text
                        assert not declined.cookies
                    original_token = create_access_token(
                        sub=email, account_id=account.id, tenant_id=tenant_id, role="member", token_version=0,
                        groups=["sales"], claims={"region": "east"},
                        browser_session_id=sid,
                    )
                    renewal.cookies.delete(original_cookie)
                    renewal.cookies.set(original_cookie, original_token)
                pending = asyncio.create_task(renewal.post(
                    refresh_url, headers={**spa, "X-CSRF-Token": csrf, "X-Delay-Refresh": "1"},
                ))
                try:
                    await asyncio.wait_for(refresh_ready.wait(), 5)
                    # The persistent selector still names the sign-in after
                    # the browser drops its access cookie or restarts.
                    browser.cookies.delete(original_cookie)
                    browser.cookies.jar.clear_session_cookies()
                    assert (await browser.get(identity_url)).status_code == 401
                    revoked = await browser.post(logout_url, json={"proof": csrf})
                    assert revoked.status_code == 204, revoked.text
                    replacement = await sign_in(browser)
                    assert replacement[1] != original_cookie
                finally:
                    release_refresh.set()
                    late = await asyncio.wait_for(pending, 5)

                assert (await browser.get(identity_url, headers=bearer(original_token))).status_code == 401
                if scenario == "after-renewal":
                    assert late.status_code == 200, late.text
                    renewed = late.cookies[original_cookie]
                    renewed_claims = decode_access_token(renewed)
                    original_claims = decode_access_token(original_token)
                    assert renewed_claims["browser_session_id"] == original_claims["browser_session_id"]
                    assert renewed_claims["exp"] == original_claims["exp"]
                    assert renewed_claims["account_id"] == str(account.id)
                    assert renewed_claims["groups"] == ["sales"]
                    assert renewed_claims["claims"] == {"region": "east"}
                    assert (await browser.get(identity_url, headers=bearer(renewed))).status_code == 401
                    browser.cookies.update(late.cookies)
                else:
                    assert late.status_code == 401, late.text
                    assert not late.cookies

                # A retry from a disconnected tab must leave the replacement selected.
                retried = await browser.post(
                    logout_url, json={"proof": csrf},
                    headers={"X-CSRF-Token": replacement[0]},
                )
                assert retried.status_code == 204, retried.text

            assert browser.cookies[browser_logout.CSRF_COOKIE] == replacement[0]
            assert independent.cookies[independent_cookie] == independent_token
            assert (await browser.get(identity_url)).status_code == 200
            assert (await independent.get(identity_url)).status_code == 200
            assert (await independent.get(identity_url, headers=bearer(reporting_token))).status_code == 200
    finally:
        async with factory() as db:
            await db.execute(delete(BrowserSession).where(BrowserSession.id.in_(browser_ids)))
            await db.execute(delete(TenantBrowserSession).where(TenantBrowserSession.id.in_(browser_ids)))
            await db.execute(delete(AuditEvent).where(AuditEvent.actor_email == email))
            await db.execute(delete(SystemAuditEvent).where(SystemAuditEvent.actor_email == email))
            await db.execute(delete(LocalUser).where(LocalUser.email == email))
            await db.commit()
        if not system_admin:
            async with factory.begin() as db:
                await db.execute(delete(SystemTenant).where(SystemTenant.slug == tenant_id))
        await engine.dispose()


async def _expire_waiting_logout(monkeypatch, send, delayed, release):
    # Advance the authority clock relative to this proof only, after admission.
    check = authority_fence.access_token_expired

    async def after_deadline(db, expires_at):
        assert delayed.is_set() and release.is_set()
        return await check(db, expires_at - 86400 * 365)

    with monkeypatch.context() as expiry:
        expiry.setattr(authority_fence, "access_token_expired", after_deadline)
        pending = asyncio.create_task(send())
        try:
            await asyncio.wait_for(delayed.wait(), 5)
        finally:
            release.set()
            response = await pending
        assert response.status_code == 401, response.text
        assert "set-cookie" not in response.headers
        delayed.clear()
        release.clear()


@pytest.mark.asyncio
async def test_delayed_system_logout_preserves_the_replacement_session(monkeypatch):
    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not url:
        pytest.skip("requires an explicit disposable database")
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(sessions, "SystemSessionLocal", factory)
    email = f"logout-{uuid4()}@example.test"
    key = SYSTEM_ADMIN_TOKEN_VERSION_KEY
    try:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE SCHEMA IF NOT EXISTS tess_system"))
            await connection.run_sync(SystemSetting.__table__.create, checkfirst=True)
            await connection.run_sync(SystemAuditEvent.__table__.create, checkfirst=True)
        async with factory() as db:
            prior = await db.get(SystemSetting, key)

        async def session_headers(minutes=15):
            token = create_access_token(sub=email, tenant_id="__system__", role="system_admin", expire_minutes=minutes,
                                        token_version=await get_system_admin_token_version())
            return {"Authorization": f"Bearer {token}"}

        app = FastAPI()
        app.add_middleware(CSRFMiddleware)
        app.include_router(auth_router)

        @app.get("/identity")
        async def identity(user: CurrentUser = Depends(require_system_admin)):
            return {"email": user.email}

        delayed, release = asyncio.Event(), asyncio.Event()
        original_request = ContextVar("original_logout", default=False)
        lock = authority_fence.lock_system_authority

        async def delay_original(db, **kwargs):
            if original_request.get():
                delayed.set()
                await release.wait()
            await lock(db, **kwargs)

        monkeypatch.setattr(authority_fence, "lock_system_authority", delay_original)
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test.example") as client,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test.example") as disconnected,
        ):
            old = await session_headers()
            logout_url = "/auth/logout/all"

            count = select(func.count()).select_from(SystemAuditEvent).where(
                SystemAuditEvent.actor_email == email, SystemAuditEvent.action == "auth.logout_all",
            )
            before = await get_system_admin_token_version()

            async def fail_audit(db, **kwargs):
                await real_audit(db, **kwargs)
                raise RuntimeError("audit write failed")

            real_audit = auth.system_audit
            with monkeypatch.context() as failure:
                failure.setattr(auth, "system_audit", fail_audit)
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                    base_url="https://test.example",
                ) as failing:
                    assert (await failing.post(logout_url, headers=old)).status_code == 500
            assert await get_system_admin_token_version() == before
            assert (await client.get("/identity", headers=old)).status_code == 200
            async with factory() as db:
                assert await db.scalar(count) == 0

            async def send_original():
                original_request.set(True)
                return await disconnected.post(logout_url, headers=old)

            independent = await session_headers(30)
            await _expire_waiting_logout(monkeypatch, send_original, delayed, release)
            assert await get_system_admin_token_version() == before
            assert (await client.get("/identity", headers=independent)).status_code == 200
            async with factory() as db:
                assert await db.scalar(count) == 0

            original = asyncio.create_task(send_original())
            await asyncio.wait_for(delayed.wait(), 5)
            try:
                assert (await client.post(logout_url, headers=old)).status_code == 200
                replacement = await session_headers()
                assert (await client.get("/identity", headers=old)).status_code == 401
            finally:
                release.set()
                stale = await original
                assert stale.status_code == 200
                assert "set-cookie" not in stale.headers
            fresh = await client.get("/identity", headers=replacement)
            assert fresh.status_code == 200, fresh.text
            assert fresh.json() == {"email": email}
            assert await get_system_admin_token_version() == before + 1
            async with factory() as db:
                assert await db.scalar(count) == 1
            client.cookies.clear()
            assert (await client.post("/auth/logout", params={"confirm_session": True})).status_code == 401
    finally:
        if "prior" in locals():
            async with factory() as db:
                await db.execute(delete(SystemAuditEvent).where(SystemAuditEvent.actor_email == email))
                if prior is None:
                    await db.execute(delete(SystemSetting).where(SystemSetting.key == key))
                else:
                    await db.merge(prior)
                await db.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_tenant_disable_and_account_deprovision_stop_existing_credentials(monkeypatch):
    """A tenant disable closes every session opened before it, also when its
    close fails or overlaps a later disable and enable (Bug-17577)."""
    url = os.environ.get("TESSALLITE_VERSIONING_DB_URL")
    if not url:
        pytest.skip("requires an explicit disposable database")

    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    slug = "session_" + uuid4().hex
    schema = f"{slug}_meta"
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    migration_dir = Path(sessions.__file__).parent / "migrations"
    config = Config(str(migration_dir / "alembic.ini"))
    tenant_head = ScriptDirectory.from_config(config).get_revision("tenant@head").revision

    email, password = "member@example.com", "fixture-password"
    app = FastAPI()
    app.state.resolve_pat_access = auth.resolve_pat_access
    app.state.require_directory_account = auth.require_directory_account
    app.add_middleware(sessions.TenantRequestSessionMiddleware)
    app.add_middleware(CSRFMiddleware)
    for router in (admin.router, auth_router, pat_tokens.router, tenants.router):
        app.include_router(router, prefix="/api/v1")

    @app.get("/identity")
    async def identity(user: CurrentUser = Depends(get_current_user)):
        return {"email": user.email}

    def bearer(value):
        return {"Authorization": f"Bearer {value}"}

    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE SCHEMA IF NOT EXISTS tess_system"))
            for table in (SystemTenant, SystemSetting, SystemAuditEvent, BrowserSession,
                          LoginLockout, RevokedEmbedToken):
                await conn.run_sync(table.__table__.create, checkfirst=True)
            await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            await conn.exec_driver_sql(f'SET LOCAL search_path TO "{schema}"')
            await create_tenant_tables(conn, tables=[
                "local_users", "personal_access_tokens", "browser_sessions", "audit_events",
                "tenant_settings", "project_settings", "idp_group_role_mappings", "user_access_bindings",
                "webhook_endpoints", "webhook_deliveries", "project_connections", "llm_provider_configs",
                "solidatus_connections", "collibra_connections", "row_security_rules",
                "model_settings", "embed_token_mints", "project_agent_configs",
                "physical_cleanup_tasks",
            ])
            await conn.exec_driver_sql("CREATE TABLE alembic_version (version_num varchar(64) PRIMARY KEY)")
            await conn.execute(text("INSERT INTO alembic_version VALUES (:revision)"), {"revision": tenant_head})
        async with factory.begin() as db:
            db.add(_registry_row(slug, url))

        # Model-service runs its tenant pool unlimited, as deployed
        # (infra/docker-compose.yml, REQUEST_DB_POOL_SIZE default 0). The test
        # holds several tenant sessions open across the disable, and the
        # disable then opens one more to close the tenant's sessions.
        # The engine builder retains its settings even after a cache clear.
        monkeypatch.setattr(sessions.settings, "TENANT_DB_POOL_SIZE", 0)
        tenant_factory = await sessions.get_tenant_session_factory(slug)
        previous_key = Fernet.generate_key()
        signing_secret = b"test-webhook-secret"
        async with tenant_factory() as db:
            member = LocalUser(username="member", email=email, hashed_password=hash_password(password), role="member")
            tenant_admin = LocalUser(username="admin", email="admin@example.com",
                                     hashed_password=hash_password(password), role="tenant_admin",
                                     auth_source="ldap")
            webhook = WebhookEndpoint(
                name="test webhook", url="https://example.test", is_active=False,
                signing_secret=Fernet(previous_key).encrypt(signing_secret),
            )
            project = Project(id=uuid4(), slug="project", display_name="Project")
            model = Model(project=project, slug="model", display_name="Model", seed="model")
            db.add_all([member, tenant_admin, webhook, model])
            await db.commit()
        # Model settings interleave tenant reads with system fallbacks. A capped
        # system pool must remain usable for admission between settings.
        one_slot = create_async_engine(url, pool_size=1, max_overflow=0)
        try:
            clear_cache()
            with monkeypatch.context() as scoped:
                one_slot_factory = async_sessionmaker(one_slot, expire_on_commit=False)
                scoped.setattr(sessions, "SystemSessionLocal", one_slot_factory)
                async with one_slot_factory() as system, asyncio.timeout(5):
                    listed = await model_settings.list_model_settings(
                        project.id, model.id, system,
                        CurrentUser(str(tenant_admin.id), slug, tenant_admin.email, role="tenant_admin"),
                    )
                    assert listed.model_id == str(model.id)
                    assert any(item.key == "pocket.target_id" for item in listed.items)
        finally:
            clear_cache()
            await one_slot.dispose()
        system_headers = bearer(create_access_token(
            sub="system@example.test", tenant_id="__system__", role="system_admin",
            token_version=await get_system_admin_token_version(),
        ))
        auth_url = "/api/v1/auth"
        login = {"tenant_id": slug, "email": email, "password": password}
        tenant_url = f"/api/v1/tenants/{slug}"
        member_url = f"{auth_url}/users/{member.id}?tenant_id={slug}"
        admin_reset_url = f"{auth_url}/users/{tenant_admin.id}/reset-password?tenant_id={slug}"
        spa = {"X-Tessallite-Client": "spa"}
        transport = httpx.ASGITransport(app=app)
        source = make_url(url)
        source_connection = SimpleNamespace(
            id=uuid4(), project_id=uuid4(), connection_type="postgresql", config={},
            encrypted_credentials=encrypt_json({
                "host": source.host, "port": source.port, "database": source.database,
                "user": source.username, "password": source.password,
            }),
        )

        async def exchange(credentials, *, headers=None, endpoint="login"):
            async with httpx.AsyncClient(transport=transport, base_url="https://test.example") as connection:
                return await connection.post(f"{auth_url}/{endpoint}", json=credentials, headers=headers)

        async with httpx.AsyncClient(transport=transport, base_url="https://test.example") as client:
            login_response = await exchange(login)
            assert login_response.status_code == 200, login_response.text
            user_headers = bearer(login_response.json()["access_token"])

            excel = {"X-Tessallite-Client": "excel"}

            async def renew(headers):
                return await exchange(None, headers={**headers, **excel}, endpoint="refresh")

            assert (await renew(user_headers)).status_code == 401
            with monkeypatch.context() as short_session:
                short_session.setattr("src.auth.local_backend.system_snapshot_get", lambda key: 1)
                original = (await exchange(login, headers=excel)).json()["access_token"]
            first = decode_access_token(original)
            refreshed = await renew(bearer(original))
            assert refreshed.status_code == 200, refreshed.text
            excel_headers = bearer(refreshed.json()["access_token"])
            second = decode_access_token(refreshed.json()["access_token"])
            assert first["exp"] < second["exp"] <= first["excel_deadline"]
            assert second["excel_deadline"] == first["excel_deadline"]
            assert abs(first["excel_deadline"] - first["iat"] - 8 * 3600) <= 1
            with monkeypatch.context() as last_window:
                last_window.setattr(auth, "time", lambda: int(time.time()) - 8 * 3600 + 120)
                near_limit = (await exchange(login, headers=excel)).json()["access_token"]
            last = decode_access_token((await renew(bearer(near_limit))).json()["access_token"])
            assert last["exp"] == decode_access_token(near_limit)["excel_deadline"]

            async def mint():
                result = await client.post(f"{auth_url}/tokens", headers=user_headers, json={})
                assert result.status_code == 201, result.text
                return result.json()

            revoked = await mint()
            issued = revoked["pat"]
            lifetime = datetime.fromisoformat(issued["expires_at"]) - datetime.fromisoformat(issued["created_at"])
            assert lifetime == timedelta(days=90)
            pat_login = {**login, "password": revoked["token"]}
            assert (await exchange(pat_login, headers=spa)).status_code == 401
            reply = await exchange(pat_login)
            assert reply.status_code == 200, reply.text
            exchanged = bearer(reply.json()["access_token"])
            excel_pat = (await exchange(pat_login, headers=excel)).json()["access_token"]
            pat_renewal = await renew(bearer(excel_pat))
            assert pat_renewal.status_code == 200, pat_renewal.text
            continued_pat = bearer(pat_renewal.json()["access_token"])

            await _check_request_sessions(monkeypatch, slug, project.id, login, user_headers, tenant_factory)

            delayed, release = asyncio.Event(), asyncio.Event()
            acquire = authority_fence.acquire_authority_fence
            logout_url = f"{auth_url}/logout/all"
            before = decode_access_token(reply.json()["access_token"])["token_version"]

            async def delay_original(db, **kwargs):
                if not delayed.is_set():
                    delayed.set()
                    await release.wait()
                return await acquire(db, **kwargs)

            with monkeypatch.context() as overlap:
                overlap.setattr(authority_fence, "acquire_authority_fence", delay_original)
                await _expire_waiting_logout(
                    monkeypatch, lambda: client.post(logout_url, headers=user_headers), delayed, release,
                )
                assert (await client.get("/identity", headers=exchanged)).status_code == 200
                async with tenant_factory() as db:
                    assert (await db.get(LocalUser, member.id)).token_version == before
                    assert await db.scalar(select(func.count()).select_from(AuditEvent).where(
                        AuditEvent.action == "auth.logout_all", AuditEvent.actor_email == email,
                    )) == 0

                duplicate = asyncio.create_task(client.post(logout_url, headers=user_headers))
                try:
                    await asyncio.wait_for(delayed.wait(), 5)
                    result = await client.post(logout_url, headers=user_headers)
                    assert result.status_code == 200, result.text
                    for old in (user_headers, exchanged):
                        assert (await client.get("/identity", headers=old)).status_code == 401
                    replacement = await exchange(pat_login)
                    assert replacement.status_code == 200, replacement.text
                    exchanged = bearer(replacement.json()["access_token"])
                finally:
                    release.set()
                    stale = await duplicate
                    assert stale.status_code == 200
                    assert "set-cookie" not in stale.headers
            assert (await client.get("/identity", headers=exchanged)).status_code == 200
            async with tenant_factory() as db:
                assert (await db.get(LocalUser, member.id)).token_version == before + 1
                assert await db.scalar(select(func.count()).select_from(AuditEvent).where(
                    AuditEvent.action == "auth.logout_all", AuditEvent.actor_email == email,
                )) == 1
            user_headers = bearer((await exchange(login)).json()["access_token"])

            discovered = await exchange(pat_login, endpoint="login/discover")
            assert discovered.status_code == 200, discovered.text
            claims = decode_access_token(discovered.json()["access_token"])
            assert (claims["sub"], claims["role"], claims["tenant_id"]) == (email, "member", slug)

            issue_discovered_login = auth.issue_discovered_login

            async def issue_for_prior_account(request, *, identity, **kwargs):
                # Model a completed discovery whose account ID differs from the active row.
                prior_identity = replace(
                    identity, raw_claims={**identity.raw_claims, "user_id": str(uuid4())},
                )
                return await issue_discovered_login(request, identity=prior_identity, **kwargs)

            with monkeypatch.context() as replaced_account:
                replaced_account.setattr(auth, "issue_discovered_login", issue_for_prior_account)
                refused = await exchange(pat_login, endpoint="login/discover")
            assert refused.status_code == 401
            assert refused.json() == {"detail": "Invalid credentials"}

            mint_tenant_session = auth._mint_tenant_session

            async def revoke_after_validation(db, **kwargs):
                async with httpx.AsyncClient(transport=transport, base_url="https://test.example") as revoker:
                    revoked_response = await revoker.delete(f"{auth_url}/tokens/{issued['id']}", headers=user_headers)
                    assert revoked_response.status_code == 204, revoked_response.text
                return await mint_tenant_session(db, **kwargs)

            with monkeypatch.context() as after_validation:
                after_validation.setattr(auth, "_mint_tenant_session", revoke_after_validation)
                assert (await exchange(pat_login)).status_code == 401

            assert (await renew(continued_pat)).status_code == 401
            expiring = await mint()
            resolve_pat_access = auth.resolve_pat_access

            async def expire_during_directory_lookup(db, user, tenant_id):
                async with tenant_factory() as another_db:
                    await another_db.execute(text("SET LOCAL lock_timeout = '2s'"))
                    await another_db.execute(
                        update(PersonalAccessToken)
                        .where(PersonalAccessToken.id == UUID(expiring["pat"]["id"]))
                        .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
                    )
                    await another_db.commit()
                return await resolve_pat_access(db, user, tenant_id)

            with monkeypatch.context() as during_lookup:
                during_lookup.setattr(auth, "resolve_pat_access", expire_during_directory_lookup)
                assert (await exchange(
                    {**login, "password": expiring["token"]}, endpoint="login/discover",
                )).status_code == 401

            assert (await exchange(pat_login)).status_code == 401
            assert (await client.get(f"{auth_url}/users/me", headers=exchanged)).status_code == 200
            assert (await client.post(f"{auth_url}/refresh", headers=exchanged)).status_code == 401

            later_pat = await mint()
            later_login = {**login, "password": later_pat["token"]}
            embed, _ = create_embed_token(user_identity=email, tenant_id=slug, capabilities=["query"])
            embed_claims = decode_access_token(embed)
            async with tenant_factory() as db:
                db.add(EmbedTokenMint(
                    jti=UUID(embed_claims["jti"]), actor_email=tenant_admin.email, user_identity=email,
                    capabilities=["query"], expires_at=datetime.fromtimestamp(embed_claims["exp"], timezone.utc),
                ))
                await db.commit()
            assert (await client.get("/identity", headers=bearer(embed))).status_code == 200
            signed_in = await client.post(f"{auth_url}/login", json=login, headers=spa)
            assert signed_in.status_code == 200
            csrf = signed_in.cookies[browser_logout.CSRF_COOKIE]
            browser_sid = browser_logout.session_id(csrf)
            browser_token = signed_in.cookies[browser_logout.access_cookie(browser_sid)]

            source_table = f'"{schema}".retained_writes'
            async with (
                tenant_factory() as admitted_db,
                tenant_factory() as pending_db,
                tenant_factory() as reading_db,
                tenant_factory() as writing_db,
                engine.connect() as blocker,
                source_executor.open_source_connection(
                    source_connection, purpose="calendar_ddl", tenant_session=admitted_db, transactional=True,
                ) as source_handle,
            ):
                # The pending write is on a row the session close does not
                # touch: closing sessions updates every account row.
                await pending_db.execute(
                    update(WebhookEndpoint).where(WebhookEndpoint.id == webhook.id).values(name="unpublished")
                )
                await source_executor.execute_source_ddl(
                    source_connection, f"CREATE TABLE {source_table} (id integer)", tenant_session=admitted_db,
                )
                await blocker.execute(text(f"LOCK TABLE {source_table} IN ACCESS EXCLUSIVE MODE"))
                savepoint = await reading_db.begin_nested()
                reading_pid = await reading_db.scalar(text("SELECT pg_backend_pid()"))

                async def attempt_ddl_batch():
                    with pytest.raises(sessions.TenantDisabledError):
                        await source_executor.execute_source_ddl(
                            source_connection,
                            [f"INSERT INTO {source_table} VALUES (1)", f"DROP TABLE {source_table}"],
                            tenant_session=writing_db,
                        )

                dispatched, finish = asyncio.Event(), asyncio.Event()
                fetch = source_executor._fetch_pg_records_with_columns

                async def hold_result(*args, **kwargs):
                    result = await fetch(*args, **kwargs)
                    dispatched.set()
                    await finish.wait()
                    return result

                async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
                    metadata = tasks.create_task(reading_db.scalar(
                        select(WebhookEndpoint.name).where(WebhookEndpoint.id == webhook.id).with_for_update(read=True)
                    ))
                    source_batch = tasks.create_task(attempt_ddl_batch())
                    try:
                        # Both statements must have reached PostgreSQL and be
                        # waiting there before the tenant can be disabled.
                        while not await blocker.scalar(text(
                            "SELECT cardinality(pg_blocking_pids(:pid)) > 0 AND EXISTS "
                            "(SELECT FROM pg_locks WHERE relation = to_regclass(:source) AND NOT granted)"
                        ), {"pid": reading_pid, "source": source_table}):
                            assert not metadata.done() and not source_batch.done()
                        with monkeypatch.context() as driver:
                            driver.setattr(source_executor, "_fetch_pg_records_with_columns", hold_result)
                            query = tasks.create_task(source_executor.execute_routed_query(
                                source_connection, "SELECT 7 AS value", tenant_session=admitted_db,
                            ))
                            try:
                                await dispatched.wait()
                                disabled = await client.patch(
                                    tenant_url, json={"is_active": False}, headers=system_headers,
                                )
                                assert disabled.status_code == 200, disabled.text
                            finally:
                                finish.set()
                            rows, _, _ = await query
                            assert rows == [{"value": 7}]
                        with pytest.raises(sessions.TenantDisabledError):
                            await pending_db.commit()
                    finally:
                        await pending_db.rollback()
                        await blocker.rollback()
                assert metadata.result() == "test webhook"
                await savepoint.rollback()
                await reading_db.rollback()
                # A request admitted before the disable may finish its metadata
                # reads (owner decision, 9 Dec 2026); its commit, its source
                # statements and any new session are refused below.
                assert await admitted_db.scalar(select(LocalUser.username).where(LocalUser.id == member.id)) == "member"
                await admitted_db.rollback()
                with pytest.raises(sessions.TenantDisabledError):
                    await source_executor.execute_routed_query(
                        source_connection, "SELECT 7 AS value", tenant_session=admitted_db,
                    )
                with pytest.raises(sessions.TenantDisabledError):
                    await source_executor.execute_source_ddl(
                        source_connection, f"DROP TABLE {source_table}", tenant_session=admitted_db,
                    )
                with pytest.raises(sessions.TenantDisabledError):
                    await source_handle.execute(f"INSERT INTO {source_table} VALUES (1)")
                with pytest.raises(sessions.TenantDisabledError):
                    await source_executor.bulk_insert_batched(
                        source_connection, schema, "retained_writes", ["id"], [{"id": 2}],
                        tenant_session=admitted_db,
                    )
                bq = SimpleNamespace(**{**vars(source_connection), "connection_type": "bigquery"})
                bq.encrypted_credentials = encrypt_json({"private_key": "fixture"})
                submit = Mock(side_effect=AssertionError("a suspended tenant submitted a job"))
                with monkeypatch.context() as driver:
                    driver.setattr(source_executor, "_build_bq_client_and_job", submit)
                    with pytest.raises(sessions.TenantDisabledError):
                        await source_executor.execute_routed_query(bq, "SELECT 7 AS value", tenant_session=admitted_db)
                bq_client = SimpleNamespace(query=submit, close=lambda: None)
                with monkeypatch.context() as driver:
                    driver.setattr(source_executor, "_build_bq_client", lambda _: bq_client)
                    with pytest.raises(sessions.TenantDisabledError):
                        await source_executor.execute_source_ddl(
                            bq, f"DROP TABLE {source_table}", tenant_session=admitted_db,
                        )
            async with engine.connect() as observer:
                assert (await observer.scalars(text(f"SELECT id FROM {source_table}"))).all() == [1]
            settings = get_settings()
            with monkeypatch.context() as rotation:
                rotation.setattr(settings, "CREDENTIAL_ENCRYPTION_KEY_PREVIOUS", previous_key.decode())
                rotated = await client.post("/api/v1/admin/rotate-credentials", headers=system_headers)
            assert rotated.status_code == 200, rotated.text
            assert rotated.json()["rotated"]["webhooks"] == 1
            with pytest.raises(sessions.TenantDisabledError):
                async with tenant_factory():
                    pytest.fail("retained tenant factory admitted work")
            assert (await client.get(f"{auth_url}/users/me", headers=user_headers)).status_code == 403
            assert (await client.get("/identity", headers=bearer(embed))).status_code == 401
            assert (await renew(excel_headers)).status_code == 403
            refused_login = await exchange(login)
            assert refused_login.status_code == 401
            assert refused_login.json()["detail"] == "Invalid credentials"
            assert (await exchange(later_login)).status_code == 401
            assert (await client.post(f"{auth_url}/refresh", headers={"X-CSRF-Token": csrf})).status_code == 403
            signed_out = await client.post(
                f"{auth_url}/logout/session?revoke=true", json={"proof": csrf}, headers={"X-CSRF-Token": csrf},
            )
            assert signed_out.status_code == 204, signed_out.text
            async for db in sessions.get_tenant_maintenance_db(slug):
                assert await db.get(TenantBrowserSession, browser_sid) is None
                assert (await db.get(WebhookEndpoint, webhook.id)).name == "test webhook"
            bearer_logout = await client.post(f"{auth_url}/logout", headers=user_headers)
            assert bearer_logout.status_code == 200, bearer_logout.text
            recovery_password = "Recovery-Password-9"
            recovery_login = {**login, "email": tenant_admin.email, "password": f"tessrecover_{recovery_password}"}
            recovered = await client.post(admin_reset_url, json={"password": recovery_password}, headers=system_headers)
            assert recovered.status_code == 200, recovered.text
            assert recovered.json()["auth_source"] == "ldap"
            assert (await exchange(recovery_login)).status_code == 401

            assert (await client.patch(tenant_url, json={"is_active": True}, headers=system_headers)).status_code == 200
            # The disable closed every session opened before it: an account token
            # and an embed token stay refused after the tenant is enabled again.
            assert (await client.get(f"{auth_url}/users/me", headers=exchanged)).status_code == 401
            assert (await client.get("/identity", headers=bearer(embed))).status_code == 401
            recovered_login = await exchange(recovery_login, endpoint="login/discover")
            assert recovered_login.status_code == 200, recovered_login.text
            assert 0 < recovered_login.json()["expires_in"] <= 3600
            recovery_headers = bearer(recovered_login.json()["access_token"])
            assert (await client.get(f"{auth_url}/users/me", headers=recovery_headers)).json()["id"] == str(tenant_admin.id)
            # A tenant administrator cannot issue these credentials.
            assert (await client.post(
                admin_reset_url, json={"password": recovery_password}, headers=recovery_headers,
            )).status_code == 400
            async with tenant_factory() as db:
                rotated_webhook = await db.get(WebhookEndpoint, webhook.id)
                assert Fernet(settings.CREDENTIAL_ENCRYPTION_KEY.encode()).decrypt(
                    rotated_webhook.signing_secret,
                ) == signing_secret
            assert (await client.get(f"{auth_url}/users/me", headers=bearer(browser_token))).status_code == 401
            assert (await client.get(f"{auth_url}/users/me", headers=user_headers)).status_code == 401
            assert (await renew(excel_headers)).status_code == 401
            login_again = await exchange(login, headers=excel)
            assert login_again.status_code == 200, login_again.text
            current_headers = bearer(login_again.json()["access_token"])
            pat_exchange = await exchange(later_login)
            assert pat_exchange.status_code == 200, pat_exchange.text
            current_pat_headers = bearer(pat_exchange.json()["access_token"])
            assert (await client.get(f"{auth_url}/users/me", headers=current_headers)).status_code == 200
            assert (await client.get(f"{auth_url}/users/me", headers=current_pat_headers)).status_code == 200
            blocked = await client.patch(member_url, json={"is_active": False}, headers=system_headers)
            assert blocked.status_code == 200, blocked.text
            assert (await renew(current_headers)).status_code == 401
            assert (await client.get(f"{auth_url}/users/me", headers=current_headers)).status_code == 401
            assert (await client.patch(member_url, json={"is_active": True}, headers=system_headers)).status_code == 200
            assert (await exchange(later_login)).status_code == 401
            assert (await client.get(f"{auth_url}/users/me", headers=current_pat_headers)).status_code == 401

            initial = await exchange(login)
            issued_for = decode_access_token(initial.json()["access_token"])
            recorded_caller = WorkloadCaller.from_user(_build_user_from_payload(issued_for))
            assert (await recorded_caller.resolve_user()).account_id == member.id
            async with tenant_factory() as db:
                await db.execute(delete(LocalUser).where(LocalUser.id == member.id))
                replacement = LocalUser(
                    username="member", email=email, role="member",
                    hashed_password=member.hashed_password, token_version=issued_for["token_version"],
                )
                db.add(replacement)
                await db.commit()
            assert (await client.get("/identity", headers=bearer(initial.json()["access_token"]))).status_code == 401
            with pytest.raises(HTTPException) as denied:
                await recorded_caller.resolve_user()
            assert denied.value.status_code == 403
            legacy = create_access_token(sub=email, tenant_id=slug, role="member", token_version=replacement.token_version)
            assert (await client.get("/identity", headers=bearer(legacy))).status_code == 401
            replacement_login = await exchange(login)
            assert replacement_login.status_code == 200, replacement_login.text
            assert (await client.get("/identity", headers=bearer(replacement_login.json()["access_token"]))).status_code == 200
            user_headers = bearer(replacement_login.json()["access_token"])
            replacement_pat = await mint()

            async def change_role_after_validation(db, **kwargs):
                async with httpx.AsyncClient(transport=transport, base_url="https://test.example") as admin_client:
                    changed = await admin_client.patch(
                        f"{auth_url}/users/{replacement.id}?tenant_id={slug}",
                        json={"role": "model_technical"}, headers=system_headers,
                    )
                    assert changed.status_code == 200, changed.text
                return await mint_tenant_session(db, **kwargs)

            with monkeypatch.context() as after_validation:
                after_validation.setattr(auth, "_mint_tenant_session", change_role_after_validation)
                reply = await exchange({**login, "password": replacement_pat["token"]})
            assert reply.status_code == 200, reply.text
            claims = decode_access_token(reply.json()["access_token"])
            assert reply.json()["role"] == claims["role"] == claims["claims"]["role"] == "model_technical"

            async with tenant_factory() as db:
                await db.execute(
                    update(LocalUser).where(LocalUser.id == tenant_admin.id)
                    .values(recovery_password_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
                )
                await db.commit()
            assert (await exchange(recovery_login)).status_code == 401

            async def open_sessions():
                signed = await exchange(login)
                assert signed.status_code == 200, signed.text
                embedded, _ = create_embed_token(user_identity=email, tenant_id=slug, capabilities=["query"])
                embedded_claims = decode_access_token(embedded)
                async with tenant_factory() as db:
                    db.add(EmbedTokenMint(
                        jti=UUID(embedded_claims["jti"]), actor_email=tenant_admin.email, user_identity=email,
                        capabilities=["query"],
                        expires_at=datetime.fromtimestamp(embedded_claims["exp"], timezone.utc),
                    ))
                    await db.commit()
                return bearer(signed.json()["access_token"]), bearer(embedded)

            async def set_active(active):
                return await client.patch(tenant_url, json={"is_active": active}, headers=system_headers)

            # A close that fails before ending any session keeps the tenant
            # disabled and unenableable until a repeated disable closes them.
            account_session, embed_session = await open_sessions()
            with monkeypatch.context() as interrupted:
                interrupted.setattr(
                    tenant_sessions, "revoke_embed_token", AsyncMock(side_effect=ConnectionError("interrupted")),
                )
                assert (await set_active(False)).status_code == 503
            refused_enable = await set_active(True)
            assert refused_enable.status_code == 409, refused_enable.text
            assert (await exchange(login)).status_code == 401
            assert (await set_active(False)).status_code == 200
            assert (await set_active(True)).status_code == 200
            assert (await client.get(f"{auth_url}/users/me", headers=account_session)).status_code == 401
            assert (await client.get("/identity", headers=embed_session)).status_code == 401

            # A close still running when a later disable has closed the same
            # sessions and the tenant was enabled again ends nothing new. The
            # stalled request holds no system connection, so the later disable
            # and its close fit the default two-connection system pool.
            account_session, embed_session = await open_sessions()
            stalled, resume = asyncio.Event(), asyncio.Event()
            revoke = tenant_sessions.revoke_embed_token
            calls = []

            async def stall_first_close(**kwargs):
                calls.append(kwargs["jti"])
                if len(calls) == 1:
                    stalled.set()
                    await resume.wait()
                return await revoke(**kwargs)

            with monkeypatch.context() as overlapping:
                overlapping.setattr(tenant_sessions, "revoke_embed_token", stall_first_close)
                async with asyncio.timeout(30):
                    first_disable = asyncio.create_task(set_active(False))
                    await stalled.wait()
                    assert (await set_active(True)).status_code == 409
                    assert (await set_active(False)).status_code == 200
                    assert (await set_active(True)).status_code == 200
                    fresh = await exchange(login)
                    assert fresh.status_code == 200, fresh.text
                    fresh_headers = bearer(fresh.json()["access_token"])
                    resume.set()
                    assert (await first_disable).status_code == 200
            assert len(calls) == 2
            assert (await client.get(f"{auth_url}/users/me", headers=fresh_headers)).status_code == 200
            assert (await client.get(f"{auth_url}/users/me", headers=account_session)).status_code == 401
            assert (await client.get("/identity", headers=embed_session)).status_code == 401
            async with factory() as db:
                registry = (await db.execute(select(SystemTenant).where(SystemTenant.slug == slug))).scalar_one()
                assert registry.is_active is True and registry.sessions_closing_since is None
    finally:
        await close_all_pools()
        reset_pool_manager_state()
        await sessions.evict_tenant_engine(slug)
        async with engine.begin() as conn:
            await conn.execute(delete(BrowserSession).where(BrowserSession.tenant_id == slug))
            await conn.execute(delete(LoginLockout).where(LoginLockout.scope_key == slug))
            await conn.execute(delete(SystemTenant).where(SystemTenant.slug == slug))
            await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await engine.dispose()


async def _check_request_sessions(monkeypatch, slug, project_id, login, headers, factory):
    from shared.auth import middleware
    from shared.auth.backend import UserIdentity
    from src.api import sso
    from shared.db.models import UserAccessBinding
    from src.auth import rbac
    from src.main import app as production

    email = login["email"]
    external = UserIdentity(email="oidc@example.com", source_backend="oidc")
    async with factory.begin() as db:
        db.add(LocalUser(username="oidc", email=external.email, auth_source="oidc",
                         role="member", hashed_password="unused"))
        binding = UserAccessBinding(user_identity=email, role="viewer", project_id=project_id)
        db.add(binding)
    app = FastAPI(middleware=production.user_middleware)
    app.state.limiter = production.state.limiter
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(sso.router, prefix="/api/v1")
    observed, closed = [], []
    ready = AsyncMock(wraps=sessions.ensure_tenant_schema_ready)
    validate, resolve = middleware._validate_local_session, rbac.effective_binding_role
    close = sessions._TenantReadinessSession.close

    async def validation(db, *args, **kwargs):
        observed.append(db)
        return await validate(db, *args, **kwargs)

    async def resolution(db, *args, **kwargs):
        observed.append(db)
        return await resolve(db, *args, **kwargs)

    async def closing(db):
        await close(db)
        closed.append(db)

    @app.get("/read/{project_id}")
    async def read(fail: bool, role=rbac.require_role("viewer")):
        async for db in sessions.get_tenant_db(slug):
            observed.append(db)
            project = await db.get(Project, project_id)
            if fail:
                raise RuntimeError("failed read")
            return project.slug

    with monkeypatch.context() as scope:
        scope.setattr(middleware, "_validate_local_session", validation)
        scope.setattr(rbac, "effective_binding_role", resolution)
        scope.setattr(sessions, "ensure_tenant_schema_ready", ready)
        scope.setattr(sessions._TenantReadinessSession, "close", closing)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="https://test.example",
        ) as client:
            for fail in (False, True):
                response = await client.get(f"/read/{project_id}", params={"fail": fail}, headers=headers)
                assert response.status_code == (500 if fail else 200), response.text
                if not fail:
                    assert response.json() == "project"
                assert len(closed) == ready.await_count == 1 + int(fail)
                assert observed == [closed[-1]] * 3
                observed.clear()
            assert closed[0] is not closed[1]

            successes = select(func.count()).select_from(AuditEvent).where(
                AuditEvent.action == "auth.login_success", AuditEvent.actor_email == email,
            )
            for endpoint in ("login", "login/discover"):
                async with factory() as db:
                    before = await db.scalar(successes)
                closed.clear()
                ready.reset_mock()
                client.cookies.clear()
                response = await client.post(f"/api/v1/auth/{endpoint}", json=login)
                assert response.status_code == 200, response.text
                assert decode_access_token(response.json()["access_token"])["sub"] == email
                assert len(closed) == ready.await_count == 1
                async with factory() as db:
                    assert await db.scalar(successes) == before + 1

            scope.setattr(sso, "consume_state", AsyncMock(return_value=(slug, "nonce", None, "verifier")))
            scope.setattr(sso, "exchange_code", AsyncMock(return_value=external))
            closed.clear()
            ready.reset_mock()
            client.cookies.clear()
            callback = await client.get("/api/v1/auth/oidc/callback?code=code&state=state")
            assert callback.status_code == 302, callback.text
            assert browser_logout.CSRF_COOKIE in callback.cookies
            assert len(closed) == ready.await_count == 1
            async with factory() as db:
                assert await db.scalar(select(AuditEvent.id).where(
                    AuditEvent.action == "auth.login_success", AuditEvent.actor_email == external.email,
                )) is not None
    async with factory.begin() as db:
        await db.delete(binding)
