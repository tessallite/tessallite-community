"""The built-in marker, not a customer's chosen slug, authorizes demo reset."""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import socket
import subprocess
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import uvicorn
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared import tenant_reset
from shared.auth import browser_logout
from shared.db import session as db_session
from shared.db.models import (
    AuditEvent, BrowserSession, LocalUser, LoginAddressFailure, Model, Project, SystemAuditEvent,
    SystemTenant, UserAccessBinding,
)
from shared.tenant_reset import reset_tenant_storage, run_tenant_migrations
from src.api import auth, tenants
from src.auth.local_backend import hash_password
from src.main import app

DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL", "")
ROOT = Path(__file__).resolve().parents[5]
MIGRATIONS = ROOT / "tessallite/shared/db/migrations"
pytestmark = [pytest.mark.integration, pytest.mark.asyncio,
              pytest.mark.skipif(not DB_URL, reason="requires isolated PostgreSQL")]


def migrate_system(conn, revision="system@head"):
    config = Config(str(MIGRATIONS / "alembic.ini"))
    config.attributes.update(connection=conn, migrate_mode="system")
    command.upgrade(config, revision)


@asynccontextmanager
async def isolated_database(monkeypatch, *, tenant=None):
    database = "demo_reset_" + uuid4().hex
    owned_url = make_url(DB_URL).set(database=database).render_as_string(hide_password=False)
    admin_engine = create_async_engine(DB_URL, isolation_level="AUTOCOMMIT")
    engine = create_async_engine(owned_url)

    async def registry_snapshot(conn):
        if (await conn.execute(text("SELECT to_regclass('tess_system.tenants')"))).scalar_one() is None:
            return None
        return (await conn.execute(text(
            "SELECT to_jsonb(t) FROM tess_system.tenants t ORDER BY id"
        ))).scalars().all()

    settings = db_session.settings.model_copy(update={"SYSTEM_DATABASE_URL": owned_url})
    monkeypatch.setattr(db_session, "settings", settings)
    system_sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_session, "SystemSessionLocal", system_sessions)
    # Sign-in address quotas live in the system database. The process-wide pool
    # would reuse a connection opened on an earlier test's event loop.
    monkeypatch.setattr(db_session, "_login_address_sessions", system_sessions)
    monkeypatch.setattr(db_session, "_login_account_sessions", system_sessions)
    monkeypatch.setattr(tenants, "settings", settings)
    created = False
    try:
        async with admin_engine.connect() as conn:
            original_registry = await registry_snapshot(conn)
            await conn.execute(text(f'CREATE DATABASE "{database}"'))
            created = True
        async with AsyncExitStack() as cleanup:
            if tenant:
                cleanup.push_async_callback(db_session.evict_tenant_engine, tenant)
            yield engine, settings
    finally:
        await engine.dispose()
        try:
            if created:
                async with admin_engine.connect() as conn:
                    await conn.execute(text(f'DROP DATABASE "{database}" WITH (FORCE)'))
                    assert await registry_snapshot(conn) == original_registry
        finally:
            await admin_engine.dispose()


def load_seed_module(monkeypatch, directory, name):
    path = ROOT / "deploy" / directory
    monkeypatch.syspath_prepend(str(path))
    spec = importlib.util.spec_from_file_location(name, path / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def request_without_cookies(api, method, path, **kwargs):
    response = await api.request(method, path, **kwargs)
    api.cookies.clear()
    return response


async def test_browser_logout_acknowledges_only_completed_tenant_deletion(monkeypatch):
    from scripts import reset_acme_demo_tenant

    slug, email, password = "acme-demo", "logout-admin@example.test", "DemoAdministrator123"
    monkeypatch.setenv("TESSALLITE_TEST_TENANT_RESET", "1")
    monkeypatch.setenv("ACME_DEMO_EMAIL", email)
    monkeypatch.setenv("ACME_DEMO_PASSWORD", password)
    credentials = {"tenant_id": slug, "email": email, "password": password}
    browser_headers = {"X-Tessallite-Client": "spa"}
    auth_url = "/api/v1/auth"
    tenant_url = f"/api/v1/tenants/{slug}"
    async with (
        isolated_database(monkeypatch, tenant=slug) as (engine, settings),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                          base_url="https://test") as browser,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as operator,
    ):
        monkeypatch.setenv("SYSTEM_DATABASE_URL", settings.SYSTEM_DATABASE_URL)
        monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", settings.CREDENTIAL_ENCRYPTION_KEY)
        monkeypatch.setattr(reset_acme_demo_tenant, "get_settings", lambda: settings)
        async with engine.begin() as conn:
            await conn.run_sync(migrate_system)
        system = await operator.post(f"{auth_url}/system/login", json={
            "email": settings.SYSTEM_ADMIN_EMAIL, "password": settings.SYSTEM_ADMIN_PASSWORD,
        })
        assert system.status_code == 200, system.text
        operator.headers["Authorization"] = f"Bearer {system.json()['access_token']}"

        await reset_acme_demo_tenant._main(slug, "Acme Demo", provision_admin=True)
        signed_in = await browser.post(f"{auth_url}/login", json=credentials, headers=browser_headers)
        assert signed_in.status_code == 200, signed_in.text
        csrf = browser.cookies[browser_logout.CSRF_COOKIE]
        sid = browser_logout.session_id(csrf)
        access_cookie = browser_logout.access_cookie(sid)
        token = browser.cookies[access_cookie]

        async def logout():
            return await browser.post(f"{auth_url}/logout/session?revoke=true", json={"proof": csrf},
                                      headers={"X-CSRF-Token": browser.cookies.get(browser_logout.CSRF_COOKIE, csrf)})

        async with engine.begin() as conn:
            await conn.execute(text(f'ALTER TABLE "{slug}_meta".alembic_version RENAME TO unavailable_version'))
        try:
            outage = await logout()
            assert outage.status_code == 503, outage.text
            assert "set-cookie" not in outage.headers
            assert await browser_logout.session_tenant(sid) == slug
        finally:
            async with engine.begin() as conn:
                await conn.execute(text(f'ALTER TABLE "{slug}_meta".unavailable_version RENAME TO alembic_version'))
        assert (await browser.get(f"{auth_url}/users/me")).status_code == 200

        # Bug-16564: work in progress ends the reset with a clear refusal, and
        # the tenant stays as it was.
        with monkeypatch.context() as limited:
            limited.setattr(tenant_reset, "get_settings", lambda: settings.model_copy(
                update={"MODEL_DEFINITION_LOCK_TIMEOUT_SECONDS": 1},
            ))
            async with engine.connect() as reader:
                await reader.execute(text(f'SELECT count(*) FROM "{slug}_meta".models'))
                with pytest.raises(tenant_reset.TenantBusyError, match="nothing changed"):
                    await reset_acme_demo_tenant._main(slug, "Acme Demo", provision_admin=True)
        assert (await browser.get(f"{auth_url}/users/me")).status_code == 200
        async for db in db_session.get_tenant_db(slug):
            assert await db.scalar(select(AuditEvent.id).where(AuditEvent.action == "auth.logout")) is None

        async with engine.begin() as conn:
            await conn.execute(update(SystemTenant).where(SystemTenant.slug == slug).values(
                is_active=False, deletion_started_at=text("now()"),
            ))
            locator = (await conn.execute(select(BrowserSession.__table__).where(
                BrowserSession.id == sid,
            ))).mappings().one()
        pending = await logout()
        assert pending.status_code == 503, pending.text
        assert "set-cookie" not in pending.headers
        assert await browser_logout.session_tenant(sid) == slug

        read_locator = browser_logout.session_tenant

        async def delete_after_lookup(session_id):
            tenant_id = await read_locator(session_id)
            deleted = await operator.delete(tenant_url)
            assert deleted.status_code == 204, deleted.text
            assert await read_locator(session_id) is None
            return tenant_id

        with monkeypatch.context() as race:
            race.setattr(browser_logout, "session_tenant", delete_after_lookup)
            confirmed = await logout()
        assert confirmed.status_code == 204, confirmed.text
        assert browser.cookies[browser_logout.CSRF_COOKIE] == csrf
        assert access_cookie not in browser.cookies

        async with engine.begin() as conn:
            assert await conn.scalar(select(SystemTenant.id).where(SystemTenant.slug == slug)) is None
            assert await conn.scalar(text("SELECT to_regnamespace(:schema)"), {"schema": f'"{slug}_meta"'}) is None
            assert await conn.scalar(select(SystemAuditEvent.id).where(SystemAuditEvent.action == "auth.logout")) is None
            # A locator left in the system database by an older deletion must also be retired.
            await conn.execute(BrowserSession.__table__.insert().values(locator))
        assert (await logout()).status_code == 204
        assert await browser_logout.session_tenant(sid) is None

        await reset_acme_demo_tenant._main(slug, "Acme Demo", provision_admin=True)
        replacement = await browser.post(f"{auth_url}/login", json=credentials, headers=browser_headers)
        assert replacement.status_code == 200, replacement.text
        assert (await browser.get(f"{auth_url}/users/me")).status_code == 200
        replay = await browser.get(f"{auth_url}/users/me", headers={"Authorization": f"Bearer {token}"})
        assert replay.status_code == 401, replay.text
        old_session = {
            "Cookie": f"{browser_logout.CSRF_COOKIE}={csrf}; {access_cookie}={token}",
            "X-CSRF-Token": csrf,
        }
        renewal = await browser.post(f"{auth_url}/refresh", headers=old_session)
        assert renewal.status_code == 401, renewal.text
        assert (await logout()).status_code == 204
        assert (await browser.get(f"{auth_url}/users/me")).status_code == 200


async def test_customer_demo_is_preserved_and_only_seed_created_demo_can_be_reset(monkeypatch):
    def migrate_tenant(slug, conn):
        conn.execute(text(f'CREATE TABLE "{slug}_meta".content AS SELECT \'fresh\'::text AS value'))

    adapter = load_seed_module(monkeypatch, "demo-tenant", "reset_demo_tenant")
    monkeypatch.setenv("TESSALLITE_TEST_TENANT_RESET", "1")
    monkeypatch.setattr(adapter, "_run_tenant_migrations", migrate_tenant)

    async with isolated_database(monkeypatch) as (engine, settings):
        owned_url, key = settings.SYSTEM_DATABASE_URL, settings.CREDENTIAL_ENCRYPTION_KEY
        monkeypatch.setattr(adapter, "get_settings", lambda: settings)
        async with engine.begin() as conn:
            await conn.run_sync(migrate_system)
            # A customer named like the demo must not be adopted when the migration runs again.
            original_id = (await conn.execute(text("""
                INSERT INTO tess_system.tenants
                    (id, slug, display_name, encrypted_db_url, db_schema_prefix, is_active)
                VALUES (gen_random_uuid(), 'demo', 'Customer', :secret, 'demo', true)
                RETURNING id
            """), {"secret": b"unchanged"})).scalar_one()
            await conn.run_sync(migrate_system)
            await conn.execute(text("CREATE SCHEMA demo_meta"))
            await conn.execute(text("CREATE TABLE demo_meta.content AS SELECT 'customer'::text AS value"))

        with pytest.raises(ValueError, match="provenance does not match"):
            await adapter._main("demo", "Demo")
        async with engine.connect() as conn:
            row = (await conn.execute(select(SystemTenant.__table__))).mappings().one()
            assert (row["id"], row["display_name"], row["encrypted_db_url"], row["is_builtin_demo"]) == (
                original_id, "Customer", b"unchanged", False)
            assert (await conn.execute(text("SELECT value FROM demo_meta.content"))).scalar_one() == "customer"

        # Explicit fixture removal leaves a fresh installation for seed creation.
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM tess_system.tenants"))
            await conn.execute(text("DROP SCHEMA demo_meta CASCADE"))
        await adapter._main("demo", "Demo")
        async with engine.connect() as conn:
            seeded_id = (await conn.execute(select(SystemTenant.id).where(SystemTenant.is_builtin_demo.is_(True)))).scalar_one()
        await adapter._main("demo", "Demo")
        async with engine.connect() as conn:
            new_id = (await conn.execute(select(SystemTenant.id).where(SystemTenant.is_builtin_demo.is_(True)))).scalar_one()
            assert new_id != seeded_id
            assert (await conn.execute(text("SELECT value FROM demo_meta.content"))).scalar_one() == "fresh"

        def fail_migration(slug, conn):
            migrate_tenant(slug, conn)
            raise RuntimeError("migration refused")

        with pytest.raises(RuntimeError, match="migration refused"):
            await reset_tenant_storage("demo", owned_url, key, "Demo", migrate=fail_migration,
                                       builtin_demo=True, log_prefix="[test]")
        async with engine.connect() as conn:
            assert (await conn.execute(select(SystemTenant.id).where(SystemTenant.is_builtin_demo.is_(True)))).scalar_one() == new_id
            assert (await conn.execute(text("SELECT value FROM demo_meta.content"))).scalar_one() == "fresh"


async def test_payments_provisioning_uses_the_test_account_for_project_import(monkeypatch):
    from scripts import reset_acme_test_tenant, seed_acme_test_demo

    tenant = "acme-test"
    email = "payments-admin@example.test"
    password = "Aa1" + uuid4().hex
    monkeypatch.setenv("TESSALLITE_TEST_TENANT_RESET", "1")
    monkeypatch.setenv("ACME_TEST_EMAIL", email)
    monkeypatch.setenv("ACME_TEST_PASSWORD", password)
    async with isolated_database(monkeypatch) as (engine, settings):
        monkeypatch.setattr(reset_acme_test_tenant, "get_settings", lambda: settings)
        async with engine.begin() as conn:
            await conn.run_sync(migrate_system)
        try:
            await reset_acme_test_tenant._main(tenant, "Payments", provision_admin=True)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as api:
                login = await request_without_cookies(api, "POST", "/api/v1/auth/login", json={
                    "tenant_id": tenant, "email": email, "password": password,
                })
                assert login.status_code == 200, login.text
                assert login.json()["role"] == "tenant_admin"
                headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
                result = await api.post("/api/v1/projects/import", headers=headers,
                                        json=seed_acme_test_demo._payments_import())
                assert result.status_code == 200, result.text
                project = result.json()
                assert project["project_slug"] == "acme-payments"
                models = await api.get(f"/api/v1/projects/{project['project_id']}/models", headers=headers)
                assert models.status_code == 200, models.text
                assert [row["slug"] for row in models.json()] == ["payments"]
        finally:
            await db_session.evict_tenant_engine(tenant)


async def test_full_reseed_retires_existing_demo_bearer_and_browser_sessions(monkeypatch, tmp_path):
    seed = load_seed_module(monkeypatch, "demo-tenant", "seed_demo_project")

    from demo_credentials import take_admin_credential
    import reset_demo_tenant

    monkeypatch.setenv(seed.RESET_GATE, "1")
    monkeypatch.setenv("DEMO_ADMIN_CREDENTIAL_DIR", str(tmp_path / "delivery"))
    monkeypatch.delenv("DEMO_TENANT_SKIP_DIRECT_MATERIALIZE", raising=False)
    viewer_config = tmp_path / "demo-login.json"
    monkeypatch.setenv("DEMO_VIEWER_CONFIG_FILE", str(viewer_config))
    monkeypatch.setenv("DEMO_VIEWER_EMAIL", "viewer@example.test")
    monkeypatch.setenv("DEMO_VIEWER_PASSWORD", "ViewerFixture123")

    async def check_source(_dsn):
        pass

    async def import_project_fixture(db, _bundle, *, project_slug, **_kwargs):
        project = Project(slug=project_slug, display_name="Demo")
        db.add(project)
        await db.flush()
        return {"project_id": str(project.id), "warnings": []}

    async def skip_work(*_args):
        pass

    # The operator signs in through the real route from a separate address
    # while the original client still holds its sign-in reservation.
    transport = httpx.ASGITransport(app=app, client=("192.0.2.10", 443))
    monkeypatch.setattr(seed, "httpx", SimpleNamespace(
        AsyncClient=partial(httpx.AsyncClient, transport=transport),
    ))
    monkeypatch.setattr(seed, "check_demo_source", check_source)
    monkeypatch.setattr(seed, "_load_bundle", lambda: {"models": []})
    monkeypatch.setattr(seed, "_import_bundle", import_project_fixture)
    monkeypatch.setattr(seed, "_trigger_materialization", skip_work)
    async with isolated_database(monkeypatch, tenant="demo") as (engine, settings):
        monkeypatch.setattr(reset_demo_tenant, "get_settings", lambda: settings)
        async with engine.begin() as conn:
            await conn.run_sync(migrate_system)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as api, \
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as browser:
            dsn = "postgresql://demo_user:fixture@source.invalid:5432/demo"
            await seed._seed("demo", dsn)
            original = take_admin_credential()
            initial_login = await request_without_cookies(api, "POST", "/api/v1/auth/login", json=original)
            assert initial_login.status_code == 200, initial_login.text
            initial_headers = {"Authorization": f"Bearer {initial_login.json()['access_token']}"}
            account = await api.get("/api/v1/auth/users/me", headers=initial_headers)
            reset = await api.post(f"/api/v1/auth/users/{account.json()['id']}/reset-password",
                                   json={"password": original["password"]}, headers=initial_headers)
            assert reset.status_code == 200, reset.text
            bearer = await request_without_cookies(api, "POST", "/api/v1/auth/login", json=original)
            assert bearer.status_code == 200, bearer.text
            headers = {"Authorization": f"Bearer {bearer.json()['access_token']}"}
            assert (await api.get("/api/v1/auth/users/me", headers=headers)).status_code == 200
            signed_in = await browser.post("/api/v1/auth/login", json=original, headers={"X-Tessallite-Client": "spa"})
            assert signed_in.status_code == 200, signed_in.text
            assert (await browser.get("/api/v1/auth/users/me")).status_code == 200
            sid = browser_logout.session_id(browser.cookies[browser_logout.CSRF_COOKIE])

            async for db in db_session.get_tenant_db("demo"):
                project_id = await db.scalar(select(Project.id).where(Project.slug == "project-demo"))
            assert project_id is not None
            with monkeypatch.context() as invalid_viewer:
                invalid_viewer.setenv("DEMO_VIEWER_EMAIL", "viewer@example.test")
                invalid_viewer.setenv("DEMO_VIEWER_PASSWORD", "é" * 37)
                with pytest.raises(ValueError) as rejected:
                    await seed._seed("demo", dsn)
            async for db in db_session.get_tenant_db("demo"):
                assert (await db.get(Project, project_id)).display_name == "Demo"
            assert (await browser.get("/api/v1/auth/users/me")).status_code == 200
            assert "DEMO_VIEWER_PASSWORD must be at most 72 UTF-8 bytes" in str(rejected.value)

            old_config = viewer_config.read_bytes()

            def fail_migration(_slug, _connection):
                raise RuntimeError("tenant migration failed")

            with monkeypatch.context() as failed_reset:
                failed_reset.setenv("DEMO_VIEWER_PASSWORD", "DifferentViewer123")
                failed_reset.setattr(reset_demo_tenant, "_run_tenant_migrations", fail_migration)
                with pytest.raises(RuntimeError, match="tenant migration failed"):
                    await seed._seed("demo", dsn)
            assert viewer_config.read_bytes() == old_config
            viewer = await request_without_cookies(api, "POST", "/api/v1/auth/login", json=json.loads(old_config))
            assert viewer.status_code == 200, viewer.text
            assert viewer.json()["role"] == "member"

            # Hold a password-auth result across the reset without minting its JWT:
            # the reseed runs after the password check's session closes and
            # before the session that mints the token opens.
            chain = auth.get_auth_chain()
            tenant_db = auth.get_tenant_db
            race = {"verified": False, "reseeded": False}

            class RecordVerification:
                async def authenticate_outcome(self, **credentials):
                    outcome = await chain.authenticate_outcome(**credentials)
                    # The reseed's own sign-in must not start another reseed.
                    if outcome.authenticated and not race["reseeded"]:
                        race["verified"] = True
                    return outcome

            async def reseed_before_minting(tenant_id):
                if race["verified"]:
                    race.update(verified=False, reseeded=True)
                    await asyncio.wait_for(seed._seed("demo", dsn), timeout=120)
                async for db in tenant_db(tenant_id):
                    yield db

            with monkeypatch.context() as login_race:
                login_race.setattr(auth, "get_auth_chain", RecordVerification)
                login_race.setattr(auth, "get_tenant_db", reseed_before_minting)
                raced = await request_without_cookies(api, "POST", "/api/v1/auth/login", json=original)
                assert raced.status_code == 401
                assert race == {"verified": False, "reseeded": True}
            assert (await api.get("/api/v1/auth/users/me", headers=headers)).status_code == 401
            assert (await browser.get("/api/v1/auth/users/me")).status_code == 401
            assert await browser_logout.session_tenant(sid) is None
            new_login = await request_without_cookies(api, "POST", "/api/v1/auth/login", json=take_admin_credential())
            assert new_login.status_code == 200, new_login.text
            current = {"Authorization": f"Bearer {new_login.json()['access_token']}"}
            assert (await api.get("/api/v1/auth/users/me", headers=current)).status_code == 200


async def test_local_demo_upgrade_respects_tenant_ownership_and_removes_viewer_write_access(monkeypatch, tmp_path):
    seed = load_seed_module(monkeypatch, "local", "seed_demo")
    original, viewer_password = "LegacyBrowserFixture123", "ViewerFixture123"
    old_viewer_password = "OldViewerFixture123"
    slug = "acme-demo"
    admin_email, viewer_email = "admin@example.test", "viewer@example.test"
    config = tmp_path / ".env"
    config.write_text(
        f"VITE_DEMO_TENANT_SLUG={slug}\nVITE_DEMO_EMAIL={admin_email}\n"
        f"VITE_DEMO_PASSWORD={original}\nDEMO_VIEWER_EMAIL={viewer_email}\n"
        f"DEMO_VIEWER_PASSWORD={viewer_password}\n", encoding="utf-8")
    bundle = tmp_path / "seed.json"
    bundle.write_text(json.dumps({
        "export_format": "tessallite-project/v1", "models": [], "project": {"slug": "project-demo"},
    }), encoding="utf-8")
    digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
    (tmp_path / "MANIFEST.sha256").write_text(f"{digest}  {bundle.name}\n", encoding="utf-8")

    async with isolated_database(monkeypatch, tenant=slug) as (engine, settings):
        async with engine.begin() as conn:
            await conn.run_sync(migrate_system)
        address = "192.0.2.11"
        transport = httpx.ASGITransport(app=app, client=(address, 443))
        async with httpx.AsyncClient(transport=transport, base_url="https://test") as api:
            loop = asyncio.get_running_loop()

            def request(_base, path, *, method="GET", body=None, token="", ok=(200, 201, 204)):
                headers = {"Authorization": f"Bearer {token}"} if token else {}
                response = asyncio.run_coroutine_threadsafe(
                    request_without_cookies(api, method, path, json=body, headers=headers), loop).result()
                if response.status_code not in ok:
                    raise seed.SeedError(f"{method} {path} returned {response.status_code}")
                return response.status_code, response.json() if response.content else None

            async def login(tenant, email, password):
                return await request_without_cookies(api, "POST", "/api/v1/auth/login", json={
                    "tenant_id": tenant, "email": email, "password": password})

            monkeypatch.setattr(seed, "request", request)
            with config.open("a", encoding="utf-8") as handle:
                handle.write(f"SYSTEM_ADMIN_EMAIL={settings.SYSTEM_ADMIN_EMAIL}\n"
                             f"SYSTEM_ADMIN_PASSWORD={settings.SYSTEM_ADMIN_PASSWORD}\n")
            env = seed.read_compose_env(config)
            system_token = await asyncio.to_thread(seed.system_login, "", env)
            created = await api.post("/api/v1/tenants", json={"slug": slug, "display_name": "Acme Demo"},
                                     headers={"Authorization": f"Bearer {system_token}"})
            assert created.status_code == 201, created.text
            tenant_id = created.json()["id"]
            async with engine.begin() as conn:
                await conn.run_sync(lambda sync: run_tenant_migrations(slug, sync, alembic_ini=MIGRATIONS / "alembic.ini"))
            async for db in db_session.get_tenant_db(slug):
                db.add_all([
                    LocalUser(username="renamed-admin", email=admin_email, role="tenant_admin",
                              hashed_password=hash_password(original)),
                    LocalUser(username="viewer", email=viewer_email, role="member",
                              hashed_password=hash_password(old_viewer_password)),
                ])
                demo = Project(slug="project-demo", display_name="Demo")
                other = Project(slug="other-project", display_name="Other")
                db.add_all([demo, other])
                await db.flush()
                model = Model(project_id=demo.id, slug="sample", display_name="Sample", seed="fixture")
                db.add(model)
                await db.flush()
                db.add_all([
                    UserAccessBinding(user_identity=viewer_email, role="admin", project_id=demo.id),
                    UserAccessBinding(user_identity=viewer_email.upper(), role="admin", project_id=demo.id, model_id=model.id),
                    UserAccessBinding(user_identity=viewer_email, role="modeler", project_id=other.id),
                ])
                await db.commit()

            monkeypatch.setattr(seed, "validate_stack_endpoints", lambda *_: None)
            argv = ["seed_demo.py", "--env", str(config), "--bundle", str(bundle),
                    "--compose-file", "unused", "--base-url", "http://test", "--edge-url", "http://test"]
            monkeypatch.setattr(sys, "argv", [*argv, "--upgrade-credentials"])
            subprocess.run([sys.executable, str(ROOT / "deploy/local/write_env.py"),
                            "--env", str(config), "--config", str(tmp_path / "config.env"),
                            "--migrate-demo-credentials"], check=True)
            unmarked_config = config.read_text(encoding="utf-8")
            replacement = seed.read_compose_env(config)["DEMO_ADMIN_PASSWORD"]

            async def grants():
                async for db in db_session.get_tenant_db(slug):
                    columns = (UserAccessBinding.user_identity, UserAccessBinding.role,
                               UserAccessBinding.project_id, UserAccessBinding.model_id)
                    return set((await db.execute(select(*columns))).all())

            original_grants = await grants()
            confirmation = f"DEMO_LEGACY_SEED_TENANT_ID={tenant_id}\n"
            for extra, error in (
                ("", "no matching local demo seed record"),
                (f"DEMO_LEGACY_SEED_TENANT_ID={uuid4()}\n", "does not match the selected stack"),
                (f"DEMO_SEED_TENANT_ID={uuid4()}\n{confirmation}", "no matching local demo seed record"),
            ):
                config.write_text(unmarked_config + extra, encoding="utf-8")
                with pytest.raises(seed.SeedError, match=error):
                    await asyncio.to_thread(seed.main)
                assert config.read_text(encoding="utf-8") == unmarked_config + extra
                assert (await login(slug, admin_email, original)).status_code == 200
                assert (await login(slug, viewer_email, old_viewer_password)).status_code == 200
                assert await grants() == original_grants

            config.write_text(unmarked_config + confirmation, encoding="utf-8")
            monkeypatch.setattr(sys, "argv", [*argv, "--rotate-admin-only"])
            assert await asyncio.to_thread(seed.main) == 0
            upgraded = seed.read_compose_env(config)
            assert upgraded["DEMO_SEED_TENANT_ID"] == tenant_id
            assert not upgraded.get("DEMO_LEGACY_SEED_TENANT_ID")
            assert not upgraded.get("DEMO_ADMIN_ROTATION_PENDING")
            assert await grants() == original_grants
            renamed = await login(slug, admin_email, replacement)
            assert renamed.status_code == 200, renamed.text
            account = await api.get("/api/v1/auth/users/me",
                                    headers={"Authorization": f"Bearer {renamed.json()['access_token']}"})
            assert account.status_code == 200, account.text
            assert (account.json()["username"], account.json()["role"]) == ("renamed-admin", "tenant_admin")
            assert (await login(slug, admin_email, original)).status_code == 401
            async with engine.connect() as conn:
                assert (await conn.scalars(select(LoginAddressFailure.client_address))).all() == [address]

            monkeypatch.setattr(sys, "argv", [*argv, "--upgrade-credentials"])
            assert await asyncio.to_thread(seed.main) == 0
            viewer = await login(slug, viewer_email, viewer_password)
            assert viewer.status_code == 200, viewer.text
            headers = {"Authorization": f"Bearer {viewer.json()['access_token']}"}
            projects = await api.get("/api/v1/projects", headers=headers)
            assert projects.status_code == 200, projects.text
            assert [project["id"] for project in projects.json()] == [str(demo.id)]
            access = await api.get(f"/api/v1/projects/{demo.id}/access", headers=headers)
            assert access.status_code == 200, access.text
            assert {(grant["user_identity"], grant["role"], grant["model_id"]) for grant in access.json()} == {
                (viewer_email, "viewer", None), (admin_email, "admin", None),
            }
            path = f"/api/v1/projects/{demo.id}/models/{model.id}"
            assert (await api.get(path, headers=headers)).status_code == 200
            assert (await api.patch(path, headers=headers, json={"display_name": "Changed"})).status_code == 403
            assert (await api.delete(path, headers=headers)).status_code == 403
            assert (await login(slug, viewer_email, old_viewer_password)).status_code == 401


async def test_community_upgrade_retires_only_owned_legacy_credentials(monkeypatch, tmp_path):
    installer = (ROOT / "deploy/community/install.sh").read_text(encoding="utf-8")
    # Run the credential step between tenant migration and the optional seed.
    upgrade = "#" + installer.split("# Retire public credentials", 1)[1].split("# --- 6. Seed", 1)[0]
    shell = """
set -euo pipefail
docker() {
    [[ "$1" == compose && "$4" == exec && "$5" == -T ]]
    case "$6" in
        model-service) shift 6; "$@" ;;
        scheduler)
            [[ "$8" == /app/deploy/demo-tenant/demo_credentials.py ]]
            shift 6
            "$1" "$DEMO_CREDENTIALS_SCRIPT" "${@:3}"
            ;;
        *) return 1 ;;
    esac
}
ok() { echo "$@"; }
die() { echo "$@" >&2; exit 1; }
"""
    email, public_password = "viewer@demo.com", "demo-viewer"
    secure_password = "ViewerFixture123"
    admin_email, admin_public_password = "admin@demo.com", "demo"
    renamed_admin = "demo-maintainer"
    credential_dir = tmp_path / "admin-delivery"

    async with isolated_database(monkeypatch, tenant="demo") as (engine, settings):
        async with engine.begin() as conn:
            await conn.run_sync(migrate_system)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as api:
            system = await api.post("/api/v1/auth/system/login", json={
                "email": settings.SYSTEM_ADMIN_EMAIL, "password": settings.SYSTEM_ADMIN_PASSWORD,
            })
            assert system.status_code == 200, system.text
            system_token = system.json()["access_token"]
            headers = {"Authorization": f"Bearer {system_token}"}
            response = await request_without_cookies(api, "POST", "/api/v1/tenants", headers=headers,
                                                     json={"slug": "demo", "display_name": "Demo"})
            assert response.status_code == 201, response.text
            async with engine.begin() as conn:
                await conn.run_sync(lambda sync: run_tenant_migrations("demo", sync, alembic_ini=MIGRATIONS / "alembic.ini"))
                await conn.execute(SystemTenant.__table__.update().values(is_builtin_demo=True))
            async for db in db_session.get_tenant_db("demo"):
                project = Project(slug="project-demo", display_name="Demo")
                db.add_all([project, LocalUser(username="viewer", email=email, role="member",
                                               hashed_password=hash_password(secure_password))])
                await db.flush()
                model = Model(project_id=project.id, slug="sample", display_name="Sample", seed="fixture")
                db.add_all([model, UserAccessBinding(user_identity=email, role="model_viewer", project_id=project.id)])
                await db.commit()

            async def login(password, *, account_email=email):
                return await request_without_cookies(api, "POST", "/api/v1/auth/login", json={
                    "tenant_id": "demo", "email": account_email, "password": password,
                })

            async def model_request(token, method, **kwargs):
                return await api.request(method, f"/api/v1/projects/{project.id}/models/{model.id}",
                                         headers={"Authorization": f"Bearer {token}"}, **kwargs)

            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_config=None, access_log=False))
                running = asyncio.create_task(server.serve(sockets=[listener]))

                async def upgrade_without_seed():
                    model_service_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
                    env = dict(os.environ, SYSTEM_DATABASE_URL=settings.SYSTEM_DATABASE_URL,
                               PYTHONPATH=os.pathsep.join((
                                   str(ROOT / "tessallite"),
                                   str(ROOT / "tessallite/services/model-service"),
                               )),
                               ENV_FILE="unused", SYS_TOKEN=system_token, TENANT_SLUGS="demo",
                               MS=model_service_url, MODEL_SERVICE_URL=model_service_url, seed_demo="false",
                               DEMO_ADMIN_CREDENTIAL_DIR=str(credential_dir),
                               DEMO_CREDENTIALS_SCRIPT=str(ROOT / "deploy/demo-tenant/demo_credentials.py"))
                    installer_step = await asyncio.create_subprocess_exec(
                        "bash", "-c", shell + upgrade, env=env,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    )
                    output, _ = await installer_step.communicate()
                    assert installer_step.returncode == 0, output.decode()

                try:
                    await upgrade_without_seed()
                    secure = await login(secure_password)
                    assert secure.status_code == 200, secure.text
                    viewer_token = secure.json()["access_token"]
                    assert (await model_request(viewer_token, "GET")).status_code == 200
                    assert (await model_request(viewer_token, "PATCH", json={"display_name": "Forbidden"})).status_code == 403

                    async for db in db_session.get_tenant_db("demo"):
                        viewer = await db.scalar(select(LocalUser).where(LocalUser.email == email))
                        viewer.hashed_password = hash_password(public_password)
                        admin = LocalUser(username="admin", email=admin_email, role="tenant_admin",
                                          hashed_password=hash_password(admin_public_password))
                        db.add(admin)
                        db.add(UserAccessBinding(user_identity=email, role="admin", project_id=project.id, model_id=model.id))
                        await db.commit()
                    renamed = await request_without_cookies(api, "PATCH", f"/api/v1/auth/users/{admin.id}?tenant_id=demo",
                                                           headers=headers, json={"username": renamed_admin})
                    assert renamed.status_code == 200, renamed.text
                    assert renamed.json()["username"] == renamed_admin
                    async with engine.begin() as conn:
                        await conn.execute(SystemTenant.__table__.update().values(is_builtin_demo=False))
                    await upgrade_without_seed()
                    legacy = await login(public_password)
                    assert legacy.status_code == 200, legacy.text
                    legacy_token = legacy.json()["access_token"]
                    assert (await model_request(legacy_token, "PATCH", json={"display_name": "Before upgrade"})).status_code == 200
                    legacy_admin = await login(admin_public_password, account_email=admin_email)
                    assert legacy_admin.status_code == 200, legacy_admin.text
                    legacy_admin_headers = {"Authorization": f"Bearer {legacy_admin.json()['access_token']}"}

                    async with engine.begin() as conn:
                        await conn.execute(SystemTenant.__table__.update().values(is_builtin_demo=True))
                    await upgrade_without_seed()
                    assert (await login(public_password)).status_code == 401
                    assert (await model_request(legacy_token, "GET")).status_code == 401
                    assert (await login(admin_public_password, account_email=admin_email)).status_code == 401
                    assert (await api.get("/api/v1/auth/users/me", headers=legacy_admin_headers)).status_code == 401
                    async with engine.connect() as conn:
                        failures = await conn.scalars(select(LoginAddressFailure.client_address))
                        assert len(failures.all()) == 2
                    replacement = json.loads((credential_dir / "credential").read_text(encoding="utf-8"))
                    new_admin = await request_without_cookies(api, "POST", "/api/v1/auth/login", json=replacement)
                    assert new_admin.status_code == 200, new_admin.text
                    new_admin_headers = {"Authorization": f"Bearer {new_admin.json()['access_token']}"}
                    account = await api.get("/api/v1/auth/users/me", headers=new_admin_headers)
                    assert (account.json()["username"], account.json()["role"]) == (renamed_admin, "tenant_admin")
                finally:
                    server.should_exit = True
                    await running
