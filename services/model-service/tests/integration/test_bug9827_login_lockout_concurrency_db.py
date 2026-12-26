"""Bug-9827 real-PostgreSQL regression tests for login lockout concurrency.

The first-failure path must count two simultaneous absent-row failures without
turning one request into an HTTP 500.  The reset path must also remain ordered
with a concurrent failure update.  Mocked sessions cannot prove either
property, so these tests use a disposable PostgreSQL database and the real
model-service login route/helper.

Run against a throwaway database only::

    TESSALLITE_LOCKOUT_TEST_DB_URL=postgresql+asyncpg://user:pw@localhost/db \
        pytest tests/integration/test_bug9827_login_lockout_concurrency_db.py -v
"""

from __future__ import annotations

import asyncio
import base64
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Request
from prometheus_client import REGISTRY
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.sql import Select

from shared.auth import lockout as lockout_module
from shared.auth.backend import AuthChain, AuthOutcome, UserIdentity
from shared.auth.lockout import record_login_failure, record_login_success
from shared.config import bootstrap
from shared.config.settings import get_settings
from shared.db.models import LoginAddressFailure, LoginLockout, SystemTenant
from src.main import app

_TEST_ADDRESSES = ("192.0.2.1", "192.0.2.2", "192.0.2.3", "192.0.2.4")


@pytest.fixture(autouse=True)
def _lockout_enabled(monkeypatch):
    """Use a small quota for the counter and concurrency cases."""
    monkeypatch.setattr(lockout_module, "_MAX_FAILURES", 5)
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.login_per_minute", 0)

pytestmark = [pytest.mark.integration]

_DB_URL = os.environ.get("TESSALLITE_LOCKOUT_TEST_DB_URL") or os.environ.get(
    "TESSALLITE_VERSIONING_DB_URL"
)


@asynccontextmanager
async def _lockout_database(*scopes: str):
    """Create the migrated lockout table and clean only this test's rows."""
    if not _DB_URL:
        pytest.skip("set TESSALLITE_LOCKOUT_TEST_DB_URL to a disposable PostgreSQL URL")

    engine = create_async_engine(_DB_URL, future=True)
    async with engine.begin() as connection:
        await connection.execute(text("CREATE SCHEMA IF NOT EXISTS tess_system"))
        await connection.run_sync(LoginLockout.__table__.create, checkfirst=True)
        await connection.run_sync(LoginAddressFailure.__table__.create, checkfirst=True)

    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        async with factory() as cleanup:
            await cleanup.execute(delete(LoginLockout).where(LoginLockout.scope_key.in_(scopes)))
            await cleanup.execute(delete(LoginAddressFailure).where(
                LoginAddressFailure.client_address.in_(_TEST_ADDRESSES),
            ))
            await cleanup.commit()
        await engine.dispose()


class _ObservedSession:
    """Mark the first SQL call while preserving the real session boundary."""

    def __init__(self, session, execute_started: asyncio.Event) -> None:
        self._session = session
        self._execute_started = execute_started

    async def execute(self, *args, **kwargs):
        self._execute_started.set()
        return await self._session.execute(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._session, name)


def _system_db_with_tenants(factory, *slugs):
    from ..result_fakes import FakeResult

    async def system_db():
        async with factory() as db:
            execute = db.execute

            async def execute_with_tenants(statement, *args, **kwargs):
                if isinstance(statement, Select) and statement.column_descriptions[0].get("entity") is SystemTenant:
                    return FakeResult([SimpleNamespace(slug=slug) for slug in slugs])
                return await execute(statement, *args, **kwargs)

            db.execute = execute_with_tenants
            yield db

    return system_db


@pytest.mark.asyncio
async def test_directory_outage_charges_public_address_only(monkeypatch):
    from shared.middleware import rate_limiter
    from src.api import auth

    scope = f"quota-{uuid.uuid4().hex}"
    email = "quota@example.test"
    address = _TEST_ADDRESSES[0]
    directory = SimpleNamespace(name="ldap", authenticate=AsyncMock(side_effect=[None, OSError()]))
    monkeypatch.setattr(auth, "get_auth_chain", lambda: AuthChain([directory]))
    monkeypatch.setattr(auth, "audit", AsyncMock())
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.login_per_minute", 3)

    async def tenant_db(_tenant):
        yield AsyncMock()

    monkeypatch.setattr(auth, "get_tenant_db", tenant_db)
    async with _lockout_database(scope) as factory, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(address, 40000)),
        base_url="http://testserver",
    ) as client:
        monkeypatch.setattr(auth, "login_account_db", factory)
        monkeypatch.setattr(rate_limiter, "login_address_db", factory)
        for address_failures in (1, 2):
            response = await client.post(
                "/api/v1/auth/login", json={"tenant_id": scope, "email": email, "password": "wrong"},
            )
            assert response.status_code == 401
            async with factory() as db:
                assert await db.scalar(select(LoginLockout.failed_count).where(
                    LoginLockout.scope_key == scope, LoginLockout.email_canonical == email,
                )) == 1
                assert await db.scalar(select(func.count(LoginAddressFailure.slot)).where(
                    LoginAddressFailure.client_address == address,
                )) == address_failures


@pytest.mark.asyncio
async def test_direct_and_discovery_share_one_tenant_account_quota(monkeypatch):
    from fastapi.responses import JSONResponse
    from src.api import auth

    threshold = get_settings().TESSALLITE_LOGIN_LOCKOUT_MAX_FAILURES
    monkeypatch.setattr(lockout_module, "_MAX_FAILURES", threshold)
    scope = f"quota-{uuid.uuid4().hex}"
    other = f"other-{scope}"
    email = "quota@example.test"

    async def discover(*, tenant_id, **_kwargs):
        if tenant_id == other:
            return AuthOutcome(status="authenticated", identity=UserIdentity(email=email))
        return AuthOutcome(status="rejected")

    authenticate_outcome = AsyncMock(side_effect=discover)
    monkeypatch.setattr(auth, "get_auth_chain", lambda: SimpleNamespace(
        authenticate_outcome=authenticate_outcome,
    ))
    monkeypatch.setattr(auth, "audit", AsyncMock())
    monkeypatch.setattr(auth, "identity_admitted", AsyncMock(return_value=True))

    async def issue(_request, *, slug, **_kwargs):
        return JSONResponse({"tenant_id": slug})

    async def tenant_db(_tenant):
        yield AsyncMock()

    monkeypatch.setattr(auth, "issue_discovered_login", issue)
    monkeypatch.setattr(auth, "get_tenant_db", tenant_db)
    async with _lockout_database(scope, other) as factory:
        monkeypatch.setattr(auth, "get_system_db", _system_db_with_tenants(factory, scope, other))

        async def login(ip, identity, *, tenant=scope, path="login"):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=(ip, 40000)),
                base_url="http://testserver",
            ) as client:
                return await client.post(
                    f"/api/v1/auth/{path}",
                    json={"tenant_id": tenant, "email": identity, "password": "wrong"},
                )

        for i in range(threshold):
            identity = email if i % 2 else email.upper()
            path = "login" if i % 2 else "login/discover"
            assert (await login(f"192.0.2.{i + 1}", identity, path=path)).status_code == 401
        for path in ("login", "login/discover"):
            refused = await login("198.51.100.2", email, path=path)
            assert refused.status_code == 401
            assert "Retry-After" not in refused.headers
        assert authenticate_outcome.await_count == threshold

        unhinted = await login("198.51.100.2", email, tenant="_discover", path="login/discover")
        assert unhinted.status_code == 200 and unhinted.json()["tenant_id"] == other
        assert authenticate_outcome.await_args.kwargs["tenant_id"] == other
        assert authenticate_outcome.await_count == threshold + 1

        async with factory() as db:
            row = (await db.execute(select(LoginLockout).where(
                LoginLockout.scope_key == scope, LoginLockout.email_canonical == email,
            ))).scalar_one()
            assert row.failed_count == threshold
            row.locked_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            await db.commit()
        assert (await login("198.51.100.2", email)).status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["password", "token", "no_hash"])
async def test_windows_only_charges_checked_proofs(monkeypatch, method):
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    from shared.middleware.internal_bypass import LOGIN_CLIENT_ADDRESS_HEADER, internal_request_headers
    from shared.middleware import rate_limiter
    from shared.security.credential_crypto import encrypt_blob
    from src.api import auth, auth_windows
    from src.auth import ntlm
    from ..ntlm_client import authenticate_message, negotiate_message
    from ..service_modules import import_service
    from ..result_fakes import FakeResult

    auth_basic, credential_cache, windows_auth, router_client = import_service(
        "gateway",
        "src.dax.auth_basic", "src.dax.credential_cache", "src.dax.windows_auth", "src.router_client",
    )
    WindowsLoginResult = router_client.WindowsLoginResult

    account_limit, address_limit = 3, 2
    monkeypatch.setattr(lockout_module, "_MAX_FAILURES", account_limit)
    monkeypatch.setitem(bootstrap._SNAPSHOT, "xmla.windows_auth.enabled", True)
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.login_per_minute", address_limit)
    monkeypatch.setattr(windows_auth, "enabled", lambda: True)
    windows_auth._reset_for_tests()
    credential_cache._reset_for_tests()
    scope = f"ntlm-{uuid.uuid4().hex}"
    email = "user@example.test"
    encrypted = encrypt_blob(ntlm.nt_hash("stored-password"))
    user = SimpleNamespace(
        id=uuid.uuid4(), username="user", email=email, is_active=True, auth_source="local",
        ntlm_password_hash_encrypted=encrypted, role="viewer", token_version=0,
    )
    rows = {
        "password": [user], "token": [(uuid.uuid4(), encrypted)], "no_hash": [],
    }
    basic_calls = AsyncMock(return_value=AuthOutcome(
        status="authenticated", identity=UserIdentity(email=email, source_backend="local"),
    ))

    async def tenant_db(_tenant):
        yield AsyncMock(execute=AsyncMock(return_value=FakeResult(rows[method])))

    async def token_fallback(*_args, **_kwargs):
        return method == "token"

    async def passwords_enabled(_db):
        return method != "token"

    monkeypatch.setattr(auth, "get_tenant_db", tenant_db)
    monkeypatch.setattr(auth, "jit_adopt_user", AsyncMock(return_value=(user, user.role)))
    monkeypatch.setattr(auth, "audit", AsyncMock())
    monkeypatch.setattr(auth, "get_auth_chain", lambda: SimpleNamespace(authenticate_outcome=basic_calls))
    monkeypatch.setattr(auth_windows, "get_setting", token_fallback)
    monkeypatch.setattr(auth_windows.ntlm_password, "enabled", passwords_enabled)

    async def endpoint(request):
        return JSONResponse({"signed_in": bool(request.state.jwt_token)})

    gateway = Starlette(routes=[Route("/api/v1/xmla/" + scope, endpoint, methods=["POST"])])
    gateway.add_middleware(auth_basic.BasicAuthMiddleware)

    async with _lockout_database(scope) as factory, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://model-service",
    ) as authority:
        monkeypatch.setattr(auth, "get_system_db", _system_db_with_tenants(factory, scope))
        monkeypatch.setattr(rate_limiter, "login_address_db", factory)

        async def relay_windows(**kwargs):
            payload = {**kwargs, "tenant_id": kwargs["tenant_hint"]}
            upstream = await authority.post(
                "/api/v1/auth/login/windows", json=payload,
                headers={**internal_request_headers(), LOGIN_CLIENT_ADDRESS_HEADER: kwargs["client_ip"]},
            )
            if upstream.status_code != 401:
                upstream.raise_for_status()
            data = upstream.json()
            return WindowsLoginResult(
                challenge=data.get("challenge"), handshake=data.get("handshake"),
                failed_password_attempt=data.get("failed_password_attempt") is True,
            )

        async def relay_basic(tenant, username, password, *, client_ip):
            upstream = await authority.post(
                "/api/v1/auth/login",
                json={"tenant_id": tenant, "email": username, "password": password},
                headers={**internal_request_headers(), LOGIN_CLIENT_ADDRESS_HEADER: client_ip},
            )
            upstream.raise_for_status()
            return upstream.cookies["access_token"]

        monkeypatch.setattr(auth_basic, "login_windows", relay_windows)
        monkeypatch.setattr(auth_basic, "login_for_token", relay_basic)

        async def windows_attempt(client):
            negotiate = negotiate_message()
            first = await client.post(
                "/api/v1/xmla/" + scope,
                headers={"Authorization": "NTLM " + base64.b64encode(negotiate).decode()},
            )
            assert first.status_code == 401
            scheme, challenge = first.headers["WWW-Authenticate"].split(" ", 1)
            assert scheme == "NTLM"
            proof = authenticate_message(
                negotiate, base64.b64decode(challenge), user=email, domain="",
                password="wrong-password",
            )
            return await client.post(
                "/api/v1/xmla/" + scope,
                headers={"Authorization": "NTLM " + base64.b64encode(proof).decode()},
            )

        async def basic_attempt(client):
            credential = base64.b64encode(f"{email}:stored-password".encode()).decode()
            return await client.post(
                "/api/v1/xmla/" + scope, headers={"Authorization": "Basic " + credential},
            )

        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gateway, client=("192.0.2.1", 40000)),
                base_url="http://gateway",
            ) as first_client,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gateway, client=("192.0.2.2", 40000)),
                base_url="http://gateway",
            ) as second_client,
        ):
            windows_attempts = account_limit + 1 if method == "no_hash" else address_limit
            for _ in range(windows_attempts):
                response = await windows_attempt(first_client)
                assert response.status_code == 401
                assert response.headers["WWW-Authenticate"] == 'Basic realm="Analysis Services"'

            async with factory() as db:
                row = (await db.execute(select(LoginLockout).where(
                    LoginLockout.scope_key == scope, LoginLockout.email_canonical == email,
                ))).scalar_one_or_none()
                if method == "no_hash":
                    assert row is None
                else:
                    assert row is not None and row.failed_count == address_limit

            basic = await basic_attempt(first_client)
            if method == "no_hash":
                assert basic.status_code == 200 and basic.json()["signed_in"] is True
                basic_calls.assert_awaited_once()
            else:
                assert basic.status_code == 429
                basic_calls.assert_not_awaited()
                assert (await windows_attempt(second_client)).status_code == 401
                assert (await windows_attempt(second_client)).status_code == 429
                # Basic hides an account lock, then the next attempt meets the address limit.
                assert (await basic_attempt(second_client)).status_code == 401
                assert (await basic_attempt(second_client)).status_code == 429
                basic_calls.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("threshold", "second_path"), [(1, "login"), (5, "login"), (1, "login/discover")])
async def test_concurrent_first_failures_respect_the_account_quota(threshold, second_path, monkeypatch):
    from src.api import auth

    monkeypatch.setattr(lockout_module, "_MAX_FAILURES", threshold)
    scope = f"concurrent-{uuid.uuid4().hex}"
    email = "concurrent@example.test"
    verifier_entered = asyncio.Event()
    second_admission_started = asyncio.Event()
    calls = []

    async def authenticate(**_kwargs):
        calls.append(1)
        verifier_entered.set()
        await second_admission_started.wait()
        return AuthOutcome(status="rejected")

    monkeypatch.setattr(auth, "get_auth_chain", lambda: SimpleNamespace(
        authenticate_outcome=authenticate,
    ))
    monkeypatch.setattr(auth, "verify_password", lambda *_args: False)
    monkeypatch.setattr(auth, "audit", AsyncMock())

    async def tenant_db(_tenant_id):
        yield AsyncMock()

    monkeypatch.setattr(auth, "get_tenant_db", tenant_db)
    async with _lockout_database(scope) as factory:
        async def account_db():
            async with factory() as db:
                if verifier_entered.is_set():
                    yield _ObservedSession(db, second_admission_started)
                else:
                    yield db

        monkeypatch.setattr(auth, "get_system_db", _system_db_with_tenants(factory, scope))
        monkeypatch.setattr(auth, "login_account_db", asynccontextmanager(account_db))

        async def post_login(ip, path="login"):
            transport = httpx.ASGITransport(app=app, client=(ip, 40000))
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                return await client.post(
                    f"/api/v1/auth/{path}",
                    json={"tenant_id": scope, "email": email, "password": "wrong-password"},
                )

        async def second_login():
            await verifier_entered.wait()
            return await post_login("192.0.2.2", second_path)

        first, second = await asyncio.wait_for(
            asyncio.gather(post_login("192.0.2.1"), second_login()), 10,
        )
        expected_count = min(2, threshold)
        assert [first.status_code, second.status_code] == [401, 401]
        assert len(calls) == expected_count
        async with factory() as verify:
            row = (await verify.execute(select(LoginLockout).where(
                LoginLockout.scope_key == scope, LoginLockout.email_canonical == email,
            ))).scalar_one()
            assert row.failed_count == expected_count
            assert (row.locked_until is not None) == (threshold == 1)


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no disposable lockout DB URL configured")
async def test_bug9827_reset_serializes_before_failure_and_preserves_new_count():
    """Bug-9827: a failure waits for a successful reset/delete transaction.

    Test escape: mock-only reset tests can assert that ``record_login_success``
    was called but cannot observe its uncommitted row lock.  Guard: this test
    flushes a real delete, verifies the real failure statement remains blocked,
    commits the reset, and then checks the post-reset failure row.
    Tier: T3 (authentication state serialization).
    """
    suffix = uuid.uuid4().hex
    scope = f"bug9827-{suffix}"
    email = f"reset-race-{suffix}@example.test"
    async with _lockout_database(scope) as factory:
        async with factory() as seed:
            seed.add(
                LoginLockout(
                    id=uuid.uuid4(),
                    scope_key=scope,
                    email_canonical=email,
                    failed_count=1,
                    locked_until=None,
                )
            )
            await seed.commit()

        async with factory() as reset_db, factory() as failure_db:
            await record_login_success(reset_db, scope, email)

            execute_started = asyncio.Event()
            failure_task = asyncio.create_task(
                record_login_failure(
                    _ObservedSession(failure_db, execute_started), scope, email
                )
            )
            await asyncio.wait_for(execute_started.wait(), timeout=2)

            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(failure_task), timeout=2)

            await reset_db.commit()
            await asyncio.wait_for(failure_task, timeout=5)

        async with factory() as verify:
            row = (
                await verify.execute(
                    select(LoginLockout).where(
                        LoginLockout.scope_key == scope,
                        LoginLockout.email_canonical == email,
                    )
                )
            ).scalar_one()
            assert row.failed_count == 1
            assert row.locked_until is None


@pytest.mark.asyncio
@pytest.mark.parametrize("threshold", [0, 1, 5])
async def test_first_failure_obeys_configured_threshold_and_reset(monkeypatch, threshold):
    """Bug-11389: initial insert, expiry and reset use the same threshold.

    Test escape: the real-PG fixture forced threshold 5 while settings accepted
    1 independently. Guard: threshold 0 writes no row and admits; persisted
    deadlines and actual admission for 1/5, including expiry, successful reset
    and independent account/scope admission.
    Tier: T3 (authentication correctness).
    """
    from fastapi import HTTPException

    monkeypatch.setattr(lockout_module, "_MAX_FAILURES", threshold)
    suffix = uuid.uuid4().hex
    scope = f"first-failure-{suffix}"
    email = f"first-{suffix}@example.test"
    async with _lockout_database(scope) as factory:
        async with factory() as db:
            transaction_started = await db.scalar(select(func.now()))
            query = select(LoginLockout).where(
                LoginLockout.scope_key == scope,
                LoginLockout.email_canonical == email,
            ).execution_options(populate_existing=True)
            await record_login_failure(db, scope, email)
            if threshold == 0:
                # Disabled lockout records nothing and admits every attempt.
                assert (await db.execute(query)).scalar_one_or_none() is None
                await lockout_module.assert_not_locked(db, scope, email)
                return
            row = (await db.execute(query)).scalar_one()
            assert row.failed_count == 1
            assert row.updated_at > transaction_started
            if threshold == 1:
                assert row.locked_until is not None
                remaining = row.locked_until - datetime.now(timezone.utc)
                assert timedelta(minutes=14) < remaining <= timedelta(minutes=15)
                with pytest.raises(HTTPException) as error:
                    await lockout_module.assert_not_locked(db, scope, email)
                assert error.value.status_code == 429
                await lockout_module.assert_not_locked(db, f"other-{scope}", email)
                await lockout_module.assert_not_locked(db, scope, f"other-{email}")

                row.locked_until = datetime.now(timezone.utc) - timedelta(seconds=1)
                await db.commit()
                await lockout_module.assert_not_locked(db, scope, email)
                await record_login_failure(db, scope, email)
                row = (await db.execute(query)).scalar_one()
                assert row.failed_count == 1
                assert row.locked_until > datetime.now(timezone.utc)
                with pytest.raises(HTTPException) as after_expiry:
                    await lockout_module.assert_not_locked(db, scope, email)
                assert after_expiry.value.status_code == 429
            else:
                assert row.locked_until is None
                await lockout_module.assert_not_locked(db, scope, email)

            await record_login_success(db, scope, email)
            await db.commit()
            assert (await db.execute(query)).scalar_one_or_none() is None
            await lockout_module.assert_not_locked(db, scope, email)


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no disposable lockout DB URL configured")
async def test_bug9827_failure_upsert_preserves_threshold_and_expiry_semantics():
    """The atomic path keeps the existing threshold and expired-row behavior.

    Test escape: the old implementation's Python branches were not covered by
    a real database contract, so a SQL expression could change the reset or
    threshold boundary while fixing the race.  Guard: real PostgreSQL asserts
    the fifth failure locks for 15 minutes and an expired lock restarts at one.
    Tier: T3 (authentication throttle correctness).
    """
    suffix = uuid.uuid4().hex
    scope = f"bug9827-{suffix}"
    other_scope = f"bug9827-other-{suffix}"
    email = f"semantics-{suffix}@example.test"
    async with _lockout_database(scope) as factory, _lockout_database(other_scope):
        async with factory() as seed:
            seed.add(
                LoginLockout(
                    id=uuid.uuid4(),
                    scope_key=scope,
                    email_canonical=email,
                    failed_count=4,
                    locked_until=None,
                )
            )
            await seed.commit()

        async with factory() as failure_db:
            await record_login_failure(failure_db, scope, email)

        async with factory() as other_db:
            await record_login_failure(other_db, other_scope, email)

        async with factory() as verify:
            row = (
                await verify.execute(
                    select(LoginLockout).where(
                        LoginLockout.scope_key == scope,
                        LoginLockout.email_canonical == email,
                    )
                )
            ).scalar_one()
            assert row.failed_count == 5
            assert row.locked_until is not None
            remaining = row.locked_until - datetime.now(timezone.utc)
            assert timedelta(minutes=14) < remaining <= timedelta(minutes=15)
            independent = (
                await verify.execute(select(LoginLockout).where(
                    LoginLockout.scope_key == other_scope,
                    LoginLockout.email_canonical == email,
                ))
            ).scalar_one()
            assert independent.failed_count == 1
            assert independent.locked_until is None

            row.failed_count = 5
            row.locked_until = datetime.now(timezone.utc) - timedelta(seconds=1)
            await verify.commit()

        async with factory() as failure_db:
            await record_login_failure(failure_db, scope, email)

        async with factory() as verify:
            row = (
                await verify.execute(
                    select(LoginLockout).where(
                        LoginLockout.scope_key == scope,
                        LoginLockout.email_canonical == email,
                    )
                )
            ).scalar_one()
            assert row.failed_count == 1
            assert row.locked_until is None


async def test_address_capacity_is_shared_before_verification_and_released_on_success(monkeypatch):
    from fastapi import FastAPI, HTTPException
    from shared.middleware import rate_limiter

    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.login_per_minute", 2)
    started = asyncio.Event()
    finish = asyncio.Event()
    verified = []

    def replica():
        server = FastAPI()

        @server.post("/auth/login")
        async def login(request: Request, email: str, accept: bool = False):
            verified.append(email)
            if len(verified) == 2:
                started.set()
            await finish.wait()
            if accept:
                return {"authenticated": True}
            request.state.failed_password_attempt = True
            raise HTTPException(401, "Invalid credentials")

        rate_limiter.attach_limiter(server, rate_limiter.build_limiter(), login_only=True)
        return server

    def client(server, address):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server, client=(address, 40000)),
            base_url="http://testserver",
        )

    first, second = replica(), replica()
    async with (
        _lockout_database() as factory,
        client(first, _TEST_ADDRESSES[0]) as user,
        client(second, _TEST_ADDRESSES[0]) as same_user,
        client(second, _TEST_ADDRESSES[1]) as different_user,
    ):
        monkeypatch.setattr(rate_limiter, "login_address_db", factory)
        good = asyncio.create_task(user.post("/auth/login?email=one&accept=true"))
        rejected = asyncio.create_task(same_user.post("/auth/login?email=two"))
        try:
            await asyncio.wait_for(started.wait(), 5)
            refused = await same_user.post("/auth/login?email=three")
            assert refused.status_code == 429
            assert sorted(verified) == ["one", "two"]
        finally:
            finish.set()
            good_response, bad_response = await asyncio.gather(good, rejected)
        assert good_response.status_code == 200
        assert bad_response.status_code == 401
        assert (await user.post("/auth/login?email=three")).status_code == 401
        assert (await same_user.post("/auth/login?email=four")).status_code == 429
        assert (await different_user.post("/auth/login?email=five&accept=true")).status_code == 200

        async with factory() as db:
            await db.execute(
                LoginAddressFailure.__table__.update()
                .where(LoginAddressFailure.client_address == _TEST_ADDRESSES[0])
                .values(expires_at=func.clock_timestamp() - timedelta(seconds=1))
            )
            await db.commit()
        assert (await same_user.post("/auth/login?email=four&accept=true")).status_code == 200


@pytest.mark.parametrize("relay", [False, True])
async def test_discovery_accounts_for_rejections_only_when_no_tenant_signs_in(monkeypatch, relay):
    from fastapi.responses import JSONResponse
    from shared.middleware.internal_bypass import internal_request_headers
    from src.api import auth

    first, second = (f"{prefix}-{uuid.uuid4().hex}" for prefix in ("alpha", "beta"))
    email = "member@example.test"
    monkeypatch.setattr(lockout_module, "_MAX_FAILURES", 2)

    async def verify(*, tenant_id, password, **_kwargs):
        if password == tenant_id:
            return AuthOutcome(status="authenticated", identity=UserIdentity(email=email))
        return AuthOutcome(status="rejected")

    async def tenant_db(_tenant):
        yield AsyncMock()

    async def issue(_request, *, slug, **_kwargs):
        return JSONResponse({"tenant_id": slug})

    monkeypatch.setattr(auth, "get_auth_chain", lambda: SimpleNamespace(authenticate_outcome=verify))
    monkeypatch.setattr(auth, "get_tenant_db", tenant_db)
    monkeypatch.setattr(auth, "identity_admitted", AsyncMock(return_value=True))
    monkeypatch.setattr(auth, "issue_discovered_login", issue)
    monkeypatch.setattr(auth, "verify_password", lambda *_args: False)
    async with _lockout_database(first, second) as factory, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(_TEST_ADDRESSES[0], 40000)),
        base_url="http://testserver",
    ) as client:
        monkeypatch.setattr(auth, "get_system_db", _system_db_with_tenants(factory, first, second))

        async def sign_in(password, tenant="_discover"):
            return await client.post(
                "/api/v1/auth/login/discover",
                json={"tenant_id": tenant, "email": email, "password": password},
                headers=internal_request_headers() if relay else {},
                params={"preferred_tenant": first} if relay else {},
            )

        for _ in range(3):
            success = await sign_in(second)
            assert success.status_code == 200
            assert success.json()["tenant_id"] == second

        assert (await sign_in(first, first)).status_code == 200
        assert (await sign_in("wrong")).status_code == 401
        assert (await sign_in("wrong")).status_code == 401
        assert (await sign_in(first, first)).status_code == 401
        assert (await sign_in(second, second)).status_code == 401

        if not relay:
            # Only the second tenant is available. A preferred tenant lockout
            # would be terminal, so exercise discovery without a preference.
            async with factory.begin() as db:
                await record_login_success(db, second, email)
            metric = "tessallite_rate_limit_rejections_total"
            before = REGISTRY.get_sample_value(metric)
            recovered = await sign_in(second)
            assert recovered.status_code == 200
            assert recovered.json()["tenant_id"] == second
            assert REGISTRY.get_sample_value(metric) == before


async def test_hosted_sign_in_keeps_account_limits_for_a_shared_peer(monkeypatch):
    from fastapi.responses import JSONResponse
    from shared.middleware import rate_limiter
    from shared.middleware.internal_bypass import LOGIN_CLIENT_ADDRESS_HEADER, internal_request_headers
    from src.api import auth

    tenant = f"hosted-{uuid.uuid4().hex}"
    monkeypatch.setattr(get_settings(), "LOGIN_CLIENT_ADDRESS_VERIFIED", False)
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.login_per_minute", 1)
    monkeypatch.setattr(lockout_module, "_MAX_FAILURES", 2)

    async def verify(*, email, password, **_kwargs):
        if password == "correct":
            return AuthOutcome(status="authenticated", identity=UserIdentity(email=email))
        return AuthOutcome(status="rejected")

    async def tenant_db(_tenant):
        yield AsyncMock()

    async def issue(_request, *, slug, **_kwargs):
        return JSONResponse({"tenant_id": slug})

    monkeypatch.setattr(auth, "get_auth_chain", lambda: SimpleNamespace(authenticate_outcome=verify))
    monkeypatch.setattr(auth, "get_tenant_db", tenant_db)
    monkeypatch.setattr(auth, "identity_admitted", AsyncMock(return_value=True))
    monkeypatch.setattr(auth, "issue_discovered_login", issue)
    monkeypatch.setattr(auth, "verify_password", lambda *_args: False)
    async with _lockout_database(tenant) as factory, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=(_TEST_ADDRESSES[0], 40000)),
        base_url="http://testserver",
    ) as client:
        monkeypatch.setattr(auth, "get_system_db", _system_db_with_tenants(factory, tenant))

        monkeypatch.setattr(rate_limiter, "login_address_db", factory)

        async def sign_in(email, password, **kwargs):
            return await client.post("/api/v1/auth/login/discover", json={
                "tenant_id": tenant, "email": email, "password": password,
            }, **kwargs)

        rejected = "first@example.test"
        assert (await sign_in(rejected, "wrong")).status_code == 401
        assert (await sign_in(rejected, "wrong")).status_code == 401
        metric = "tessallite_rate_limit_rejections_total"
        before = REGISTRY.get_sample_value(metric)
        # The public answer hides the lock; the operator metric still counts it.
        refused = await sign_in(rejected, "correct")
        assert refused.status_code == 401
        assert "Retry-After" not in refused.headers
        assert REGISTRY.get_sample_value(metric) == before + 1
        assert (await sign_in("second@example.test", "correct")).status_code == 200

        assert REGISTRY.get_sample_value(metric) == before + 1

        relay = {**internal_request_headers(), LOGIN_CLIENT_ADDRESS_HEADER: _TEST_ADDRESSES[1]}
        assert (await sign_in("gateway@example.test", "wrong", headers=relay)).status_code == 401
        assert (await sign_in("fresh@example.test", "correct", headers=relay)).status_code == 429


@pytest.mark.asyncio
@pytest.mark.parametrize("windows", [False, True])
async def test_directory_refusal_is_audited_only_when_no_tenant_admits(
    monkeypatch, tenant_schema_pool, windows,
):
    from fastapi.responses import JSONResponse
    from shared.db.models import LocalUser
    from shared.middleware.internal_bypass import internal_request_headers
    from src.api import auth, auth_windows
    from .test_account_lifecycle_bindings_db import _audits
    from .test_versioning_consistency_db import _isolated_schema

    slug = f"inactive-{uuid.uuid4().hex}"
    other = f"active-{uuid.uuid4().hex}"
    email = "directory@example.test"
    identity = UserIdentity(email=email, source_backend="ldap", groups=["staff"])
    directory = SimpleNamespace(name="ldap", authenticate=AsyncMock(return_value=identity))
    monkeypatch.setattr(auth, "get_auth_chain", lambda: AuthChain([directory]))
    monkeypatch.setitem(bootstrap._SNAPSHOT, "xmla.windows_auth.enabled", True)
    ticket = SimpleNamespace(principal=email, service_realm="EXAMPLE.TEST", response_token=None)
    monkeypatch.setattr(auth_windows, "accept_kerberos", AsyncMock(return_value=ticket))
    monkeypatch.setattr(auth_windows.LdapAuthBackend, "lookup_principal", AsyncMock(return_value=identity))

    async def issue(_request, *, slug, **_kwargs):
        return JSONResponse({"tenant_id": slug})

    monkeypatch.setattr(auth, "issue_discovered_login", issue)
    monkeypatch.setattr(auth_windows, "issue_discovered_login", issue)
    async with (
        _lockout_database(slug, other) as system,
        _isolated_schema(pool=tenant_schema_pool, tables=("local_users", "audit_events", "tenant_settings")) as (inactive, _),
        _isolated_schema(pool=tenant_schema_pool, tables=("local_users",)) as (active, _),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client,
    ):
        async def tenant_db(name):
            async with (inactive if name == slug else active)() as db:
                yield db

        monkeypatch.setattr(auth, "get_tenant_db", tenant_db)
        monkeypatch.setattr(auth, "login_account_db", system)
        monkeypatch.setattr(auth, "get_system_db", _system_db_with_tenants(system, slug))
        async with inactive.begin() as db:
            account = LocalUser(username=email, email=email, auth_source="ldap", hashed_password="x", is_active=False)
            db.add(account)
        async with active.begin() as db:
            db.add(LocalUser(username=email, email=email, auth_source="ldap", hashed_password="x"))

        async def login():
            if windows:
                response = await client.post(
                    "/api/v1/auth/login/windows", headers=internal_request_headers(),
                    json={"token": base64.b64encode(b"kerberos").decode()},
                )
            else:
                response = await client.post(
                    "/api/v1/auth/login/discover",
                    json={"tenant_id": "_discover", "email": email, "password": "valid"},
                )
            await asyncio.gather(*auth._DISCOVER_AUDIT_TASKS)
            return response

        response = await login()
        assert response.status_code == 401, response.text
        assert "set-cookie" not in response.headers and "access_token" not in response.json()
        assert not response.json().get("failed_password_attempt")
        [failure] = await _audits(inactive, "auth.login_failure")
        assert (failure.actor_id, failure.actor_email, failure.severity) == (account.id, email, "critical")
        assert failure.detail == {"backend": "ldap", "reason": "account_inactive"}
        assert not await _audits(inactive, "auth.login_success")
        async with system() as db:
            assert await db.scalar(select(LoginLockout.failed_count).where(LoginLockout.scope_key == slug)) is None

        monkeypatch.setattr(auth, "get_system_db", _system_db_with_tenants(system, slug, other))
        assert (await login()).json() == {"tenant_id": other}
        assert len(await _audits(inactive, "auth.login_failure")) == 1


@pytest.mark.asyncio
async def test_prune_and_clear_release_login_failure_rows():
    """Bug-14255: expired and stale rows prune and an administrator clears a lock."""
    scope = f"maintenance-{uuid.uuid4().hex}"
    now = datetime.now(timezone.utc)
    async with _lockout_database(scope) as factory:
        async with factory() as db:
            db.add_all([
                LoginLockout(
                    scope_key=scope, email_canonical="expired@example.test", failed_count=5,
                    locked_until=now - timedelta(seconds=1), updated_at=now - timedelta(seconds=10),
                ),
                LoginLockout(
                    scope_key=scope, email_canonical="active@example.test", failed_count=5,
                    locked_until=now + timedelta(minutes=5), updated_at=now,
                ),
                LoginLockout(
                    scope_key=scope, email_canonical="stale@example.test", failed_count=1,
                    locked_until=None, updated_at=now - timedelta(seconds=1000),
                ),
            ])
            await db.commit()
            assert await lockout_module.prune_login_failures(db) == 2
            remaining = (await db.scalars(
                select(LoginLockout.email_canonical).where(LoginLockout.scope_key == scope)
            )).all()
            assert remaining == ["active@example.test"]
            assert await lockout_module.clear_login_failures(db, scope, "active@example.test") == 1
            assert await db.scalar(
                select(func.count()).select_from(LoginLockout).where(LoginLockout.scope_key == scope)
            ) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["login", "login/discover"])
@pytest.mark.parametrize("account_limit,address_limit", [(0, 2), (1, 0)])
async def test_public_refusal_sequence_hides_workspace_state(monkeypatch, path, account_limit, address_limit):
    from shared.middleware import rate_limiter
    from src.api import auth

    states = [f"{prefix}-{uuid.uuid4().hex}" for prefix in ("known", "missing", "disabled", "unavailable")]
    known, missing, disabled, unavailable = states
    monkeypatch.setattr(get_settings(), "LOGIN_CLIENT_ADDRESS_VERIFIED", True)
    monkeypatch.setitem(bootstrap._SNAPSHOT, "rate_limit.login_per_minute", address_limit)
    monkeypatch.setattr(lockout_module, "_MAX_FAILURES", account_limit)
    monkeypatch.setattr(auth, "verify_password", lambda *_: False)
    monkeypatch.setattr(auth, "audit", AsyncMock())
    verifier = AsyncMock(return_value=AuthOutcome(status="rejected"))
    monkeypatch.setattr(auth, "get_auth_chain", lambda: SimpleNamespace(authenticate_outcome=verifier))

    async def tenant_db(slug):
        if slug == missing:
            raise ValueError("unknown tenant")
        if slug == disabled:
            raise auth.TenantDisabledError()
        if slug == unavailable:
            raise auth.TenantReadinessError(tenant_slug=slug, operation="login", cause="unavailable")
        yield AsyncMock()

    monkeypatch.setattr(auth, "get_tenant_db", tenant_db)
    async with _lockout_database(*states) as factory:
        monkeypatch.setattr(auth, "get_system_db", _system_db_with_tenants(factory, known, unavailable))
        monkeypatch.setattr(rate_limiter, "login_address_db", factory)
        outcomes = []
        for slug, address in zip(states, _TEST_ADDRESSES, strict=True):
            sequence = []
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=(address, 40000)), base_url="http://testserver",
            ) as client:
                for _ in range(3):
                    response = await client.post(f"/api/v1/auth/{path}", json={
                        "tenant_id": slug, "email": "member@example.test", "password": "wrong",
                    })
                    sequence.append((response.status_code, response.json()["detail"], response.headers.get("Retry-After")))
            outcomes.append(sequence)
        assert all(sequence == outcomes[0] for sequence in outcomes)
        assert [item[0] for item in outcomes[0]] == [401, 401, 429 if address_limit else 401]
        assert verifier.await_count == (1 if account_limit else 2)
        async with factory() as db:
            rows = (await db.scalars(select(LoginLockout).where(LoginLockout.scope_key.in_(states)))).all()
            assert [(row.scope_key, row.failed_count) for row in rows] == ([(known, 1)] if account_limit else [])
