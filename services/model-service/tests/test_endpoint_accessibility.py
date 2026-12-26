"""Endpoint accessibility — verify every registered route is reachable and does not crash.

For each route registered on the FastAPI app, fires a minimal request and
asserts the response status is not a 5xx server error.  Expected non-5xx
codes include 200 (success), 400/404 (missing entity with mock DB),
422 (empty body on POST/PUT/PATCH), and 403 (role checks beyond what the
mock covers).  The test does NOT validate business logic — only wiring.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import re
import sys
from types import SimpleNamespace
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.routing import APIRoute, APIWebSocketRoute
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.functions import count
from shared.db.models import TenantSetting
from starlette.routing import Route, WebSocketRoute

from .result_fakes import FakeResult, FakeScalarResult

from src.main import app
from src.auth.middleware import (
    CurrentUser,
    get_current_user,
    require_system_admin,
    require_tenant_admin,
)

# ── Constants ────────────────────────────────────────────────────────────
_DUMMY_UUID = "00000000-0000-4000-8000-000000000001"
_TEST_TENANT = "test-tenant"

_SKIP_METHODS = {"HEAD", "OPTIONS"}

# Floor for Bug-8448: the recursive walker below must find at least this many
# real APIRoutes. Well under the ~415 the service actually registers, but far
# above zero, so a FastAPI upgrade that hides included routers (0.139+ wraps
# them in an opaque container the old flat scan could not see) makes this suite
# FAIL CLOSED instead of passing on an empty parameter set.
_MIN_ROUTES = 300

_PATH_SUBS: dict[str, str] = {
    "project_id": _DUMMY_UUID,
    "model_id": _DUMMY_UUID,
    "tenant_id": _TEST_TENANT,
    "tenant_slug": _TEST_TENANT,
    "source_id": _DUMMY_UUID,
    "table_id": _DUMMY_UUID,
    "agg_id": _DUMMY_UUID,
    "hierarchy_id": _DUMMY_UUID,
    "health_id": _DUMMY_UUID,
    "dimension_id": _DUMMY_UUID,
    "measure_id": _DUMMY_UUID,
    "join_id": _DUMMY_UUID,
    "persona_id": _DUMMY_UUID,
    "rule_id": _DUMMY_UUID,
    "pocket_id": _DUMMY_UUID,
    "target_id": _DUMMY_UUID,
    "connection_id": _DUMMY_UUID,
    "attr_id": _DUMMY_UUID,
    "version_id": _DUMMY_UUID,
    "version_a_id": _DUMMY_UUID,
    "version_b_id": _DUMMY_UUID,
    "config_id": _DUMMY_UUID,
    "event_id": _DUMMY_UUID,
    "user_id": _DUMMY_UUID,
    "mapping_id": _DUMMY_UUID,
    "webhook_id": _DUMMY_UUID,
    "delivery_id": _DUMMY_UUID,
    "tag_id": _DUMMY_UUID,
    "restriction_id": _DUMMY_UUID,
    "key": "test-key",
}


def _resolve_path(path: str) -> str:
    def _sub(m: re.Match) -> str:
        name = m.group(1)
        if name in _PATH_SUBS:
            return _PATH_SUBS[name]
        if "id" in name:
            return _DUMMY_UUID
        return "test-value"

    return re.sub(r"\{(\w+)\}", _sub, path)


# Routes that legitimately require real infrastructure (an Alembic subprocess)
# and cannot run with mocks.
#
# Bug-8922: two more routes used to sit here. ``POST .../refresh/policy`` had
# been reachable under mocks for some time (a stale entry, XPASSing), and
# ``POST /projects/{project_id}/export`` became reachable once the DB
# isolation below stopped missing the snapshot-session entry point. A route
# parked here is a route this suite does not actually assert, so an entry that
# starts passing is removed rather than left XPASSing.
_INFRA_ROUTES: set[str] = {
    "POST /api/v1/admin/migrate/system",
}

# Bug-8928: every request is bounded, and a request that has not completed in
# the window FAILS. There used to be a streaming-route branch that treated a
# timeout as "streaming confirmed" and returned without asserting anything;
# under httpx's ASGITransport the status is not observable until the app has
# finished, so a timeout proves nothing about a 5xx. A streaming route must be
# asserted by a test of its own, not waved through here.
_REQUEST_TIMEOUT_S = 30.0


async def _bounded_request(client, method, url, *, timeout=_REQUEST_TIMEOUT_S, **kwargs):
    try:
        return await asyncio.wait_for(client.request(method, url, **kwargs), timeout=timeout)
    except asyncio.TimeoutError:
        pytest.fail(
            f"{method} {url} produced no complete response within {timeout}s; "
            "the no-5xx property was not asserted (Bug-8928)"
        )


# ── Route discovery ──────────────────────────────────────────────────────
class _UnknownRouteShape(TypeError):
    """A route object the walker does not recognise. Raised so the walker
    FAILS CLOSED on an un-enumerated shape instead of silently skipping it."""


# Non-API leaf routes the accessibility property does not cover: the
# docs / openapi / redoc endpoints Starlette mounts, and websockets.
_IGNORED_LEAF = (Route, WebSocketRoute, APIWebSocketRoute)


def _walk(router):
    """Recursively yield every APIRoute reachable from ``router``.

    Bug-8448. Enumeration scope, audited per CLAUDE.md's coverage-tool
    blind-spot rule. The walker is keyed on STRUCTURE (the presence of a
    ``.routes`` collection), never on a path shape, so it is not blind to a
    ``{project_id}``-shaped bulk route the way a ``{model_id}``-keyed matcher
    would be. For each child route:

      * ``APIRoute``                     -> yielded (the property applies).
      * a container exposing ``.routes`` -> descended: ``APIRouter``, Starlette
        ``Router``/``Mount``/``Host``, and FastAPI 0.139+'s opaque
        ``_IncludedRouter`` wrapper — matched by having ``.routes``, not by
        class name, so a future wrapper class is handled the same way.
      * a recognised non-API leaf        -> ignored: ``Route`` (docs/openapi),
        ``WebSocketRoute``/``APIWebSocketRoute``.

    Anything else raises ``_UnknownRouteShape`` — FAIL CLOSED, never skip.
    """
    routes = getattr(router, "routes", None)
    if routes is None:
        raise _UnknownRouteShape(f"{router!r} exposes no .routes to walk")
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif getattr(route, "routes", None) is not None:
            yield from _walk(route)
        elif isinstance(route, _IGNORED_LEAF):
            continue
        else:
            raise _UnknownRouteShape(
                f"unrecognised route shape {type(route).__name__} "
                f"({route!r}); refusing to skip it silently"
            )


def _collect_routes():
    seen: set[str] = set()
    for route in _walk(app):
        for method in sorted(route.methods - _SKIP_METHODS):
            key = f"{method} {route.path}"
            if key not in seen:
                seen.add(key)
                marks = (
                    [pytest.mark.xfail(reason="requires real infrastructure")]
                    if key in _INFRA_ROUTES
                    else []
                )
                yield pytest.param(method, route.path, id=key, marks=marks)


# ── Mock DB session ──────────────────────────────────────────────────────
#
# Every read API of ``AsyncSession`` has to be stubbed with the RESULT SHAPE it
# really returns, because the default is worse than useless: an un-stubbed
# ``AsyncMock`` attribute is a coroutine function whose awaited value is ANOTHER
# ``AsyncMock``, so ``(await db.scalars(q)).all()`` hands back a coroutine and
# ``list(...)`` raises ``TypeError``. The route is correct against PostgreSQL;
# only the double is wrong — and this suite then reports it as a 5xx.
#
# That is not hypothetical. ``execute`` was the only read API stubbed, which
# covered every route until the admin system-log routes (``GET
# /admin/system-logs``, ``POST /admin/system-logs/purge``) used ``scalars``.
# The two shapes are genuinely different — ``execute`` returns a ``Result``
# (rows via ``.scalars().all()``), ``scalars`` a ``ScalarResult`` (rows via
# ``.all()``) — so one stub could never have covered both.
#
# The shapes below are therefore DISCOVERED from ``AsyncSession``'s own return
# annotations rather than remembered, and the guard at the bottom of this file
# fails closed if the class grows a read API this double does not model.
# Listing them by hand is what let the last one through.


def _sync_result_double() -> FakeResult:
    """``Result``: rows through ``.scalars()``, or directly off the result."""
    return FakeResult()


def _sync_scalar_result_double() -> FakeScalarResult:
    """``ScalarResult``: already projected, so rows come straight off it."""
    return FakeScalarResult()


class _AsyncScalarResult:
    """Empty streaming result; row accessors are awaitable, unique is not."""

    async def all(self):
        return []

    async def first(self):
        return None

    async def one_or_none(self):
        return None

    def unique(self, *_args, **_kwargs):
        return self


class _AsyncResult(_AsyncScalarResult):
    def scalars(self, index=0):
        return _AsyncScalarResult()


# Keyed on the result class ``AsyncSession`` declares it returns, so a new or
# renamed read API is matched by SHAPE rather than by a remembered method name.
_RESULT_DOUBLES = {
    "Result": _sync_result_double,
    "ScalarResult": _sync_scalar_result_double,
    "AsyncResult": _AsyncResult,
    "AsyncScalarResult": _AsyncScalarResult,
}


def _result_returning_session_apis() -> dict[str, str]:
    """``AsyncSession``'s coroutine read APIs, mapped to their result class.

    SQLAlchemy uses ``from __future__ import annotations``, so a return
    annotation arrives as the SOURCE TEXT (``'ScalarResult[Any]'``), the same
    way ``_discover_session_entry_points`` above sees ``'async_sessionmaker'``.
    Take the leading identifier and drop any subscript.
    """
    found: dict[str, str] = {}
    for name, function in vars(AsyncSession).items():
        if name.startswith("_") or not inspect.iscoroutinefunction(function):
            continue
        annotation = getattr(function, "__annotations__", {}).get("return")
        if not isinstance(annotation, str):
            annotation = getattr(annotation, "__name__", "")
        result_cls = annotation.split("[")[0].strip()
        if result_cls in _RESULT_DOUBLES:
            found[name] = result_cls
    return found


def _make_mock_session() -> AsyncMock:
    s = AsyncMock()
    s.info = {}
    s.add = MagicMock()
    s.flush = AsyncMock()
    s.commit = AsyncMock()
    s.delete = AsyncMock()
    s.rollback = AsyncMock()

    for name, result_cls in _result_returning_session_apis().items():
        setattr(s, name, AsyncMock(return_value=_RESULT_DOUBLES[result_cls]()))

    setting_rows = {}

    async def _execute(statement, *args, **kwargs):
        # INSERT-if-absent followed by SELECT FOR UPDATE observes the inserted row.
        if getattr(statement, "is_insert", False) and statement.table.name == TenantSetting.__tablename__:
            values = statement.compile().params
            setting_rows.setdefault(values["key"], values["value_json"])
        # An empty DB returns one row for an ungrouped COUNT, and a DML
        # cursor reports zero affected rows. Keep these shapes real rather
        # than relying on MagicMock's implicit int/bool conversions.
        if getattr(statement, "is_dml", False):
            return types.SimpleNamespace(rowcount=0)
        columns = list(getattr(statement, "selected_columns", ()))
        if len(columns) == 1 and columns[0].shares_lineage(TenantSetting.__table__.c.value_json):
            key = statement.compile().params.get("key_1")
            return FakeResult([(setting_rows[key],)]) if key in setting_rows else FakeResult()
        if len(columns) == 1 and isinstance(columns[0], count):
            return FakeResult([(0,)])
        return FakeResult()

    s.execute = AsyncMock(side_effect=_execute)

    # ``scalar`` and ``get`` return a VALUE, not a result object, so they are
    # annotated ``Any`` / ``Optional[_O]`` and the discovery above cannot type
    # them. An empty database answers both with None.
    s.scalar = AsyncMock(return_value=None)
    s.get = AsyncMock(return_value=None)
    return s


# ── Fixtures ─────────────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def _admin_auth():
    user = CurrentUser(
        user_id="admin@test.com",
        tenant_id=_TEST_TENANT,
        email="admin@test.com",
        role="system_admin",
    )
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[require_system_admin] = lambda: user
    app.dependency_overrides[require_tenant_admin] = lambda: user
    yield
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(require_system_admin, None)
    app.dependency_overrides.pop(require_tenant_admin, None)


# ── DB isolation ─────────────────────────────────────────────────────────
#
# Bug-8922: this isolation used to name its stubs one at a time
# (``get_tenant_session_factory`` + ``SystemSessionLocal``). A route reaching
# the database through any OTHER entry point of ``shared.db.session`` opened a
# REAL connection and 500'd — which is exactly what the two export routes did
# via ``consistent_read_session`` → ``get_tenant_snapshot_session_factory``.
# Patching those two names would have re-opened the same hole the next time a
# session entry point was added, so the entry points are DISCOVERED
# structurally instead of listed.


def _discover_session_entry_points() -> tuple[list[str], list[str]]:
    """Return ``shared.db.session``'s session handles as (factories, getters).

    Structural, not name-based: an ``async_sessionmaker`` bound at module
    level, and a coroutine annotated ``-> async_sessionmaker``, are the only
    two shapes that hand a caller something it can open a real connection
    from. Maintenance resolves a DSN before reaching its factory and is
    isolated separately.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from shared.db import session as session_mod

    factories: list[str] = []
    factory_getters: list[str] = []
    for name, obj in vars(session_mod).items():
        if isinstance(obj, async_sessionmaker):
            factories.append(name)
        elif inspect.iscoroutinefunction(obj):
            annotation = getattr(obj, "__annotations__", {}).get("return")
            # ``session.py`` uses ``from __future__ import annotations``, so
            # the annotation arrives as a string; accept the object too in
            # case that import is ever dropped.
            if annotation is async_sessionmaker or (
                isinstance(annotation, str)
                and annotation.strip() == "async_sessionmaker"
            ):
                factory_getters.append(name)
    return factories, factory_getters


# Taken ONCE at import, before any fixture has replaced these attributes — a
# scan run from inside the fixture would only rediscover its own stubs.
_SESSION_FACTORIES, _SESSION_FACTORY_GETTERS = _discover_session_entry_points()


def _patch_session_name(stack: contextlib.ExitStack, name, replacement) -> None:
    """Replace ``shared.db.session.<name>`` AND every from-import of it.

    ``from shared.db.session import X`` binds X into the importing module's
    namespace, so patching only the definition module leaves that copy live.
    Rebinding by identity covers every current and future importer without
    this file having to know their names.
    """
    from shared.db import session as session_mod

    original = getattr(session_mod, name)
    stack.enter_context(patch.object(session_mod, name, replacement))
    for module in list(sys.modules.values()):
        if module is None or module is session_mod:
            continue
        try:
            # Only inspect actual bindings. Dynamic module lookups may invoke plugin loaders.
            bound = vars(module).get(name)
        except Exception:  # pragma: no cover - lazy / partially-initialised
            continue
        # Only the lookup is tolerant. A failure to REPLACE a copy we found
        # must raise: swallowing it would leave a live entry point behind and
        # fail open, which is the shape of the hole this closes.
        if bound is original:
            stack.enter_context(patch.object(module, name, replacement))


@pytest.fixture(autouse=True)
def _mock_handler_db():
    mock_session = _make_mock_session()

    @contextlib.asynccontextmanager
    async def mock_factory():
        yield mock_session

    async def maintenance_db(tenant_id: str):
        yield mock_session

    async def _fake_get_factory(tenant_id: str):
        return mock_factory

    # Fail closed. A rename or refactor that empties the discovery would
    # silently restore the exact hole Bug-8922 closed, and every route in this
    # suite would start talking to a real database.
    assert _SESSION_FACTORIES, "no async_sessionmaker found in shared.db.session"
    assert _SESSION_FACTORY_GETTERS, (
        "no '-> async_sessionmaker' coroutine found in shared.db.session"
    )

    with contextlib.ExitStack() as stack:
        _patch_session_name(stack, "get_tenant_maintenance_db", maintenance_db)
        for name in _SESSION_FACTORIES:
            _patch_session_name(stack, name, mock_factory)
        for name in _SESSION_FACTORY_GETTERS:
            _patch_session_name(stack, name, _fake_get_factory)
        yield mock_session


@pytest.fixture
async def client():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as ac:
        yield ac


# ── Tests ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("method,path", list(_collect_routes()))
@pytest.mark.asyncio
async def test_endpoint_accessible(client, method, path):
    url = _resolve_path(path)
    kwargs: dict = {}
    if method in ("POST", "PUT", "PATCH"):
        kwargs["json"] = {}

    key = f"{method} {path}"
    if key == "POST /api/v1/admin/migrate/runtime":
        # Exercise the configured runtime-migration endpoint branch without
        # starting an Alembic subprocess. The explicit refusal test below
        # preserves the production 503 contract when the owner DSN is absent.
        from src.api import admin as admin_module

        with (
            patch.object(
                admin_module,
                "get_settings",
                return_value=SimpleNamespace(
                    RUNTIME_MIGRATION_DATABASE_URL="postgresql://runtime-migration.test"
                ),
            ),
            patch.object(
                admin_module,
                "_run_alembic",
                return_value={
                    "status": "ok",
                    "mode": "runtime",
                    "output": "smoke fixture",
                },
            ) as run_alembic,
        ):
            resp = await _bounded_request(client, method, url, **kwargs)
        assert resp.status_code < 500, (
            f"{method} {url} -> {resp.status_code}: {resp.text[:300]}"
        )
        assert run_alembic.call_args.args == ("runtime",)
        assert run_alembic.call_args.kwargs["database_url"] == "postgresql://runtime-migration.test"
        return

    resp = await _bounded_request(client, method, url, **kwargs)
    assert resp.status_code < 500, (
        f"{method} {url} -> {resp.status_code}: {resp.text[:300]}"
    )


@pytest.mark.asyncio
async def test_bug_8928_a_request_that_never_completes_fails_not_passes():
    """Bug-8928 guard: a route whose response never completes inside the window
    must FAIL the accessibility check. The removed streaming branch returned on
    timeout having asserted nothing, so a hanging or crashing stream passed."""
    from fastapi import FastAPI
    from fastapi.responses import StreamingResponse

    hanging = FastAPI()

    @hanging.get("/stream")
    async def _stream():
        async def _never_ends():
            yield b"data: start\n\n"
            await asyncio.Event().wait()
        return StreamingResponse(_never_ends(), media_type="text/event-stream")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=hanging), base_url="http://testserver",
    ) as hanging_client:
        with pytest.raises(pytest.fail.Exception, match="Bug-8928"):
            await _bounded_request(hanging_client, "GET", "/stream", timeout=0.5)


@pytest.mark.parametrize("role,tenant,expected", [
    ("system_admin", "__system__", 200),
    ("tenant_admin", _TEST_TENANT, 403),
])
@pytest.mark.asyncio
async def test_migration_budget_reports_runner_setting_to_system_admin(
    client, monkeypatch, role, tenant, expected,
):
    from shared.config import bootstrap

    monkeypatch.setitem(bootstrap._SNAPSHOT, "control.admin_timeout", 480)
    monkeypatch.delitem(app.dependency_overrides, require_system_admin)
    user = CurrentUser(user_id="admin@test.com", tenant_id=tenant, email="admin@test.com", role=role)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)

    response = await client.get("/api/v1/admin/migrate/budget")

    assert response.status_code == expected
    if expected == 200:
        assert response.json() == {"timeout_seconds": 480, "request_timeout_seconds": 480}


@pytest.mark.asyncio
async def test_runtime_migration_refuses_without_config(client):
    """Runtime migration remains fail-closed when its owner DSN is absent."""
    from src.api import admin as admin_module

    with patch.object(
        admin_module,
        "get_settings",
        return_value=SimpleNamespace(RUNTIME_MIGRATION_DATABASE_URL=""),
    ):
        response = await client.post("/api/v1/admin/migrate/runtime")

    assert response.status_code == 503
    assert "not configured" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_bug_8922_every_session_entry_point_is_isolated(_mock_handler_db):
    """Bug-8922: the DB isolation must cover EVERY way to open a real session.

    Two export routes reached the tenant database through
    ``consistent_read_session`` → ``get_tenant_snapshot_session_factory``,
    which the isolation did not stub, so they opened a real connection and
    returned 500 (``ValueError: Tenant test-tenant not found in system DB``).

    Without this guard the hole is only visible while some route in this suite
    happens to use the missed entry point — the routes above would go green
    again the moment they changed, and the next entry point would land
    uncovered. Assert the property directly instead: every session handle
    ``shared.db.session`` exposes, and every from-import copy of one, resolves
    to the fixture's mock while the fixture is active.

    Test escape: the isolation named its stubs one at a time, so a new entry
    point was silently uncovered. Guard: this test. Tier: T1.
    """
    from shared.db import session as session_mod
    from shared.model_snapshot import consistent_read

    assert "SystemSessionLocal" in _SESSION_FACTORIES
    assert {
        "get_tenant_session_factory",
        "get_tenant_snapshot_session_factory",
    } <= set(_SESSION_FACTORY_GETTERS)

    for name in _SESSION_FACTORY_GETTERS:
        factory = await getattr(session_mod, name)(_TEST_TENANT)
        async with factory() as session:
            assert session is _mock_handler_db, f"{name} escaped the isolation"
    for name in _SESSION_FACTORIES:
        async with getattr(session_mod, name)() as session:
            assert session is _mock_handler_db, f"{name} escaped the isolation"

    async with contextlib.aclosing(session_mod.get_tenant_maintenance_db(_TEST_TENANT)) as sessions:
        assert await anext(sessions) is _mock_handler_db

    # The from-import copy — the exact miss in Bug-8922. ``consistent_read``
    # bound ``get_tenant_snapshot_session_factory`` into its own namespace, so
    # patching the definition module alone left the real one live.
    async with consistent_read.consistent_read_session(_TEST_TENANT) as session:
        assert session is _mock_handler_db


# ── Bug-8448: coverage guard must fail closed on route drift ──────────────
def _dummy_api_route(path: str = "/x") -> APIRoute:
    async def _ep():  # pragma: no cover - never invoked
        return {}

    return APIRoute(path, endpoint=_ep, methods=["GET"])


def test_route_coverage_floor():
    """Fail closed if route collection collapses.

    Under a FastAPI that wraps ``include_router`` routes in an opaque
    container, a flat ``app.routes`` + ``isinstance(APIRoute)`` scan silently
    collected zero routes and the parametrised suite passed on nothing. The
    recursive walker plus this floor make that regression RED instead.

    Test escape: a parametrised suite with zero parameters is green.
    Guard: this floor. Tier: T1.
    """
    collected = list(_walk(app))
    assert len(collected) >= _MIN_ROUTES, (
        f"route coverage floor breached: {len(collected)} < {_MIN_ROUTES}; "
        "the accessibility guard would pass vacuously"
    )


def test_walk_descends_opaque_included_router():
    """A route reachable only through a container that just exposes ``.routes``
    (the shape FastAPI 0.139+ produces for ``include_router``) is still found —
    the walker descends by structure, not by class name."""
    inner = _dummy_api_route("/nested")

    class _FakeIncludedRouter:  # opaque wrapper: no APIRoute-ness, only .routes
        routes = [inner]

    class _FakeApp:
        routes = [_FakeIncludedRouter()]

    assert list(_walk(_FakeApp())) == [inner]


def test_walk_fails_closed_on_unknown_shape():
    """An unrecognised route object raises instead of being silently skipped —
    the walker's own enumeration blind-spot guard."""

    class _FakeApp:
        routes = [object()]

    with pytest.raises(_UnknownRouteShape):
        list(_walk(_FakeApp()))


@pytest.mark.asyncio
async def test_every_result_returning_session_api_is_modelled(_mock_handler_db):
    """The mock session must answer every read API ``AsyncSession`` offers.

    ``execute`` was the only one stubbed. A route that read through ``scalars``
    instead got the ``AsyncMock`` default — a coroutine where a ``ScalarResult``
    belongs — so ``list(...)`` raised ``TypeError`` and this suite reported a
    5xx against a route that is correct against PostgreSQL. Two admin
    system-log routes did exactly that.

    Assert the property rather than the two routes: every coroutine on
    ``AsyncSession`` that returns a ``Result``/``ScalarResult`` is stubbed, and
    what it returns hands back real rows instead of a coroutine. Discovery is
    off the class itself, so a read API added by a SQLAlchemy upgrade fails here
    instead of surfacing later as an unexplained 500 on one route.

    Test escape: the double modelled one read API and the rest defaulted to a
    coroutine. Guard: this test. Tier: T1.
    """
    apis = _result_returning_session_apis()
    assert {"execute", "scalars"} <= set(apis), (
        f"discovery stopped seeing AsyncSession's read APIs: {sorted(apis)}"
    )

    for name, result_cls in apis.items():
        result = await getattr(_mock_handler_db, name)("statement")
        assert not inspect.iscoroutine(result), f"{name} was not stubbed"
        rows = result.all()
        if result_cls.startswith("Async"):
            rows = await rows
        assert rows == [], f"{name} -> {result_cls}.all() did not return rows"

    # ``Result`` projects through ``.scalars()``; ``ScalarResult`` is already
    # projected. Conflating the two is what a single shared stub would do.
    assert (await _mock_handler_db.execute("statement")).scalars().all() == []
    assert (await _mock_handler_db.scalars("statement")).all() == []

    # Empty aggregate/DML results have different shapes from empty row sets.
    from sqlalchemy import delete, func, select
    from shared.db.models import Project

    assert (await _mock_handler_db.execute(
        select(func.count()).select_from(Project)
    )).scalar_one() == 0
    assert (await _mock_handler_db.execute(delete(Project))).rowcount == 0
    streamed = await _mock_handler_db.stream("statement")
    projected = streamed.scalars()
    assert projected is not streamed
    assert await projected.all() == []
    assert await projected.first() is None
    assert await projected.one_or_none() is None
    assert projected.unique() is projected
