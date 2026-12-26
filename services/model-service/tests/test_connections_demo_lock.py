"""Demo source lock on test-connection endpoints (SSRF prevention).

Verifies that enforce_demo_source_locked gates all three test-connection
endpoints so a locked demo tenant cannot use them to probe arbitrary hosts:

- test_connection         (POST /{connection_id}/test)
- test_connection_payload (POST /test)
- test_connection_merged  (POST /{connection_id}/test_edit)

A locked demo tenant must receive a 403 BEFORE any outbound connection is
attempted. Normal (unlisted) tenants must pass through unblocked.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from shared.tests.scoped_records import scoped_scalar


class _DummyRequest:
    headers = {"authorization": "Bearer dummy"}
    cookies: dict = {}

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_PROJECT_ID = uuid4()
_CONNECTION_ID = uuid4()
_LOCKED_TENANT = "acme-demo"
_NORMAL_TENANT = "customer-tenant"


def _fake_connection(project_id=_PROJECT_ID, connection_type="postgresql"):
    conn = MagicMock()
    conn.id = _CONNECTION_ID
    conn.project_id = project_id
    conn.connection_type = connection_type
    conn.encrypted_credentials = b"encrypted"
    conn.config = {}
    return conn


def _fake_user(tenant_id):
    user = MagicMock()
    user.tenant_id = tenant_id
    user.email = "admin@test.local"
    return user


# ---------------------------------------------------------------------------
# Locked demo tenant: connection mutations must reject with 403
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["register", "delete"])
async def test_locked_tenant_cannot_add_or_remove_model_sources(monkeypatch, operation):
    from shared.schemas.pydantic_models import DataSourceCreate
    from src.api import sources

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", _LOCKED_TENANT)
    body = DataSourceCreate(project_connection_id=_CONNECTION_ID, source_type="bigquery", display_name="Benchmark")
    with patch.object(sources, "get_tenant_db") as database:
        with pytest.raises(HTTPException) as exc:
            if operation == "register":
                await sources.create_source(_PROJECT_ID, uuid4(), body, _fake_user(_LOCKED_TENANT))
            else:
                await sources.delete_source(_PROJECT_ID, uuid4(), uuid4(), _fake_user(_LOCKED_TENANT))

    assert exc.value.status_code == 403
    database.assert_not_called()


@pytest.mark.asyncio
async def test_create_connection_rejects_locked_demo_tenant(monkeypatch):
    """POST /connections must reject a locked demo tenant before DB access."""
    from src.api.connections import create_connection
    from shared.schemas.pydantic_models import ConnectionCreate

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", _LOCKED_TENANT)
    user = _fake_user(_LOCKED_TENANT)
    body = ConnectionCreate(
        display_name="Blocked",
        connection_type="postgresql",
        credentials={"host": "db", "database": "d", "username": "u"},
        config={},
    )

    with (
        patch("src.api.connections.get_tenant_db") as mock_db,
        pytest.raises(HTTPException) as exc_info,
    ):
        await create_connection(
            project_id=_PROJECT_ID,
            body=body,
            current_user=user,
        )

    assert exc_info.value.status_code == 403
    assert "fixed and read-only" in str(exc_info.value.detail)
    mock_db.assert_not_called()


@pytest.mark.asyncio
async def test_update_connection_rejects_locked_demo_tenant(monkeypatch):
    """PATCH /connections/{id} must reject a locked demo tenant before DB access."""
    from src import licensing_guard
    from src.api.connections import update_connection
    from shared.schemas.pydantic_models import ConnectionUpdate

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", _LOCKED_TENANT)
    monkeypatch.setattr(
        licensing_guard, "get_settings",
        lambda: SimpleNamespace(LICENSE_ENFORCEMENT_ENABLED=True),
    )
    freshness = AsyncMock(side_effect=AssertionError("env lock must refuse first"))
    monkeypatch.setattr(licensing_guard, "_ensure_fresh_manager", freshness)
    user = _fake_user(_LOCKED_TENANT)
    body = ConnectionUpdate(display_name="Blocked edit")

    with (
        patch("src.api.connections.get_tenant_db") as mock_db,
        pytest.raises(HTTPException) as exc_info,
    ):
        await update_connection(
            project_id=_PROJECT_ID,
            connection_id=_CONNECTION_ID,
            body=body,
            current_user=user,
        )

    assert exc_info.value.status_code == 403
    assert "fixed and read-only" in str(exc_info.value.detail)
    mock_db.assert_not_called()
    freshness.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cached_demo_tenant", [None, _NORMAL_TENANT])
async def test_update_connection_refreshes_licence_classification(
    monkeypatch, cached_demo_tenant
):
    """Bug-6815: activation/replacement locks the new demo after the TTL."""
    from src import licensing_guard
    from src.api import connections
    from shared.schemas.pydantic_models import ConnectionUpdate

    monkeypatch.delenv("DEMO_SOURCE_LOCKED_TENANTS", raising=False)
    monkeypatch.setattr(
        licensing_guard, "get_settings",
        lambda: SimpleNamespace(LICENSE_ENFORCEMENT_ENABLED=True),
    )
    monkeypatch.setattr(licensing_guard.time, "monotonic", lambda: 100.0)
    old_manager = SimpleNamespace(
        classify_tenant=lambda tid: "demo" if tid == cached_demo_tenant else "own"
    )
    fresh_manager = SimpleNamespace(
        classify_tenant=lambda tid: "demo" if tid == _LOCKED_TENANT else "own"
    )
    monkeypatch.setattr(licensing_guard, "_MANAGER", old_manager)
    monkeypatch.setattr(licensing_guard, "_MANAGER_LOADED_AT", 0.0)

    async def reload_manager():
        licensing_guard._MANAGER = fresh_manager
        licensing_guard._MANAGER_LOADED_AT = 100.0
        return fresh_manager

    reload_spy = AsyncMock(side_effect=reload_manager)
    monkeypatch.setattr(licensing_guard, "reload_license_manager", reload_spy)

    async def unexpected_db(_tenant_id):
        raise HTTPException(status_code=404, detail="Reached connection database")
        yield  # pragma: no cover

    db_spy = MagicMock(side_effect=unexpected_db)
    monkeypatch.setattr(connections, "get_tenant_db", db_spy)
    with pytest.raises(HTTPException) as exc_info:
        await connections.update_connection(
            project_id=_PROJECT_ID,
            connection_id=_CONNECTION_ID,
            body=ConnectionUpdate(display_name="Blocked after activation"),
            current_user=_fake_user(_LOCKED_TENANT),
        )
    assert exc_info.value.status_code == 403
    assert "fixed and read-only" in str(exc_info.value.detail)
    db_spy.assert_not_called()
    reload_spy.assert_awaited_once()

    # An ordinary tenant stays writable, including the formerly bound demo.
    await licensing_guard.enforce_demo_source_locked(_NORMAL_TENANT)
    with pytest.raises(HTTPException) as repeat:
        await licensing_guard.enforce_demo_source_locked(_LOCKED_TENANT)
    assert repeat.value.status_code == 403
    reload_spy.assert_awaited_once()  # classification reads inside the TTL reuse it


@pytest.mark.asyncio
async def test_delete_connection_rejects_locked_demo_tenant(monkeypatch):
    """DELETE /connections/{id} must reject a locked demo tenant before DB access."""
    from src.api.connections import delete_connection

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", _LOCKED_TENANT)
    user = _fake_user(_LOCKED_TENANT)

    with (
        patch("src.api.connections.get_tenant_db") as mock_db,
        pytest.raises(HTTPException) as exc_info,
    ):
        await delete_connection(
            project_id=_PROJECT_ID,
            connection_id=_CONNECTION_ID,
            current_user=user,
        )

    assert exc_info.value.status_code == 403
    assert "fixed and read-only" in str(exc_info.value.detail)
    mock_db.assert_not_called()


@pytest.mark.asyncio
async def test_project_import_rejects_locked_demo_tenant(monkeypatch):
    """Project import can create/update/prune connections and must be locked."""
    from src.api.project_import_export import ProjectImportRequest, import_project_endpoint

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", _LOCKED_TENANT)
    user = _fake_user(_LOCKED_TENANT)
    body = ProjectImportRequest(
        bundle={
            "credentials_included": False,
            "included_sections": ["connections"],
            "project": {"slug": "imported", "display_name": "Imported"},
            "connections": [],
            "models": [],
        },
        mode="create",
    )

    with (
        patch("src.api.project_import_export.get_tenant_db") as mock_db,
        patch("src.api.project_import_export.import_project", AsyncMock()) as mock_import,
        pytest.raises(HTTPException) as exc_info,
    ):
        await import_project_endpoint(body=body, current_user=user)

    assert exc_info.value.status_code == 403
    mock_db.assert_not_called()
    mock_import.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("module_name", "func_name", "kwargs"),
    [
        ("src.api.dbt_import", "import_dbt_semantic_models", {"file": MagicMock()}),
        ("src.api.cube_import", "import_cube_models", {"file": MagicMock()}),
        ("src.api.atscale_import", "import_atscale_sml", {"file": MagicMock()}),
        (
            "src.api.yaml_export",
            "import_project_yaml",
            {"request": _DummyRequest(), "file": MagicMock()},
        ),
        (
            "src.api.catalog_import",
            "import_from_catalog",
            {"body": MagicMock(catalog_type="datahub")},
        ),
    ],
)
async def test_placeholder_importers_reject_locked_demo_tenant(
    monkeypatch, module_name, func_name, kwargs
):
    """Placeholder-import endpoints must reject locked demo tenants before DB access."""
    import importlib

    module = importlib.import_module(module_name)
    func = getattr(module, func_name)
    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", _LOCKED_TENANT)
    user = _fake_user(_LOCKED_TENANT)

    with (
        patch(f"{module_name}.get_tenant_db") as mock_db,
        pytest.raises(HTTPException) as exc_info,
    ):
        await func(
            project_id=_PROJECT_ID,
            current_user=user,
            **kwargs,
        )

    assert exc_info.value.status_code == 403
    mock_db.assert_not_called()


# ---------------------------------------------------------------------------
# Locked demo tenant: all 3 test endpoints must reject with 403
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_test_connection_rejects_locked_demo_tenant(monkeypatch):
    """POST /{connection_id}/test must reject a locked demo tenant with 403
    BEFORE any DB lookup or outbound connection attempt."""
    from src.api.connections import test_connection

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", _LOCKED_TENANT)
    user = _fake_user(_LOCKED_TENANT)

    mock_run = AsyncMock()
    with (
        patch("src.api.connections._run_connection_test", mock_run),
        patch("src.api.connections.get_tenant_db") as mock_db,
        pytest.raises(HTTPException) as exc_info,
    ):
        await test_connection(
            request=_DummyRequest(),
            project_id=_PROJECT_ID,
            connection_id=_CONNECTION_ID,
            current_user=user,
        )

    assert exc_info.value.status_code == 403
    assert "fixed and read-only" in str(exc_info.value.detail)
    # No outbound connection was attempted.
    mock_run.assert_not_awaited()
    # No DB session was even opened.
    mock_db.assert_not_called()


@pytest.mark.asyncio
async def test_test_connection_payload_rejects_locked_demo_tenant(monkeypatch):
    """POST /test (ad-hoc payload) must reject a locked demo tenant with 403
    BEFORE any outbound connection attempt."""
    from src.api.connections import test_connection_payload
    from shared.schemas.pydantic_models import ConnectionTestRequest

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", _LOCKED_TENANT)
    user = _fake_user(_LOCKED_TENANT)

    body = ConnectionTestRequest(
        connection_type="postgresql",
        credentials={"host": "evil.internal", "port": 5432,
                      "database": "probe", "username": "x", "password": "y"},
    )

    mock_run = AsyncMock()
    with (
        patch("src.api.connections._run_connection_test", mock_run),
        patch("src.api.connections.get_tenant_db") as mock_db,
        pytest.raises(HTTPException) as exc_info,
    ):
        await test_connection_payload(
            request=_DummyRequest(),
            project_id=_PROJECT_ID,
            body=body,
            current_user=user,
        )

    assert exc_info.value.status_code == 403
    assert "fixed and read-only" in str(exc_info.value.detail)
    mock_run.assert_not_awaited()
    mock_db.assert_not_called()


@pytest.mark.asyncio
async def test_test_connection_merged_rejects_locked_demo_tenant(monkeypatch):
    """POST /{connection_id}/test_edit must reject a locked demo tenant with
    403 BEFORE any DB lookup or outbound connection attempt."""
    from src.api.connections import test_connection_merged
    from shared.schemas.pydantic_models import ConnectionUpdate

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", _LOCKED_TENANT)
    user = _fake_user(_LOCKED_TENANT)

    body = ConnectionUpdate(credentials={"host": "evil.internal"})

    mock_run = AsyncMock()
    with (
        patch("src.api.connections._run_connection_test", mock_run),
        patch("src.api.connections.get_tenant_db") as mock_db,
        pytest.raises(HTTPException) as exc_info,
    ):
        await test_connection_merged(
            request=_DummyRequest(),
            project_id=_PROJECT_ID,
            connection_id=_CONNECTION_ID,
            body=body,
            current_user=user,
        )

    assert exc_info.value.status_code == 403
    assert "fixed and read-only" in str(exc_info.value.detail)
    mock_run.assert_not_awaited()
    mock_db.assert_not_called()


# ---------------------------------------------------------------------------
# Normal tenant: all 3 endpoints must allow through
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_test_connection_allows_normal_tenant(monkeypatch):
    """POST /{connection_id}/test must allow a normal (unlisted) tenant
    through to the actual connection test."""
    from src.api.connections import test_connection

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", _LOCKED_TENANT)
    user = _fake_user(_NORMAL_TENANT)
    fake_conn = _fake_connection()

    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)
    mock_db.scalar = AsyncMock(side_effect=scoped_scalar(mock_db))

    async def _fake_tenant_db(tenant_id):
        yield mock_db

    mock_router = AsyncMock(return_value={"ok": True})
    with (
        patch("src.api.connections.get_tenant_db", side_effect=_fake_tenant_db),
        patch("src.api.connections._connection_introspect_via_router", mock_router),
    ):
        result = await test_connection(
            request=_DummyRequest(),
            project_id=_PROJECT_ID,
            connection_id=_CONNECTION_ID,
            current_user=user,
        )

    assert result == {"ok": True, "behaviour": "not_measured"}  # the stand-in router measures nothing
    # A passing test then measures the behaviour (constitution 4.17).
    assert [c.args[0] for c in mock_router.await_args_list] == ["test", "behaviour"]


@pytest.mark.asyncio
async def test_test_connection_payload_allows_normal_tenant(monkeypatch):
    """POST /test (ad-hoc payload) must allow a normal tenant through."""
    from src.api.connections import test_connection_payload
    from shared.schemas.pydantic_models import ConnectionTestRequest

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", _LOCKED_TENANT)
    user = _fake_user(_NORMAL_TENANT)

    body = ConnectionTestRequest(
        connection_type="postgresql",
        credentials={"host": "my-db.internal", "port": 5432,
                      "database": "mydb", "username": "u", "password": "p"},
    )

    mock_db = AsyncMock()

    async def _fake_tenant_db(tenant_id):
        yield mock_db

    mock_run = AsyncMock(return_value={"ok": True})
    with (
        patch("src.api.connections.get_tenant_db", side_effect=_fake_tenant_db),
        patch("src.api.connections._run_connection_test", mock_run),
    ):
        result = await test_connection_payload(
            request=_DummyRequest(),
            project_id=_PROJECT_ID,
            body=body,
            current_user=user,
        )

    assert result == {"ok": True}
    mock_run.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("value,expected", [
    (None, {"username": "stored"}),
    ("", {"username": "stored"}),
    ("__CLEAR__", {}),
    ("__EMPTY__", {"username": ""}),
    ("replacement", {"username": "replacement"}),
])
async def test_test_connection_merged_allows_normal_tenant(monkeypatch, value, expected):
    """POST /{connection_id}/test_edit must allow a normal tenant through."""
    from src.api.connections import test_connection_merged
    from shared.schemas.pydantic_models import ConnectionUpdate

    monkeypatch.setenv("DEMO_SOURCE_LOCKED_TENANTS", _LOCKED_TENANT)
    user = _fake_user(_NORMAL_TENANT)
    fake_conn = _fake_connection()

    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=fake_conn)
    mock_db.scalar = AsyncMock(side_effect=scoped_scalar(mock_db))

    async def _fake_tenant_db(tenant_id):
        yield mock_db

    # Bug-11627: a non-endpoint field; blanking host/port/database is refused.
    changes = {"host": "my-db.internal", "username": value}
    stored = {"host": "db", "username": "stored", "password": "saved-secret"}
    body = ConnectionUpdate(credentials=changes)

    mock_run = AsyncMock(return_value={"ok": True})
    with (
        patch("src.api.connections.get_tenant_db", side_effect=_fake_tenant_db),
        patch("src.api.connections._run_connection_test", mock_run),
        patch("src.api.connections._decrypt", return_value=stored),
    ):
        result = await test_connection_merged(
            request=_DummyRequest(),
            project_id=_PROJECT_ID,
            connection_id=_CONNECTION_ID,
            body=body,
            current_user=user,
        )

    assert result == {"ok": True}
    mock_run.assert_awaited_once()
    assert mock_run.call_args.args[1] == {"host": "my-db.internal", "password": "saved-secret", **expected}
    assert stored == {"host": "db", "username": "stored", "password": "saved-secret"}
    assert body.credentials == changes
