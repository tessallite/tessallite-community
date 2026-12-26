"""Bug-11763: a NEW BigQuery connection takes its starting query-cost cap from
DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED; the admin's stated cap wins; other
connector types get none (docs/architecture/architecture_query-cost-caps.md)."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from shared.config.settings import get_settings
from shared.schemas.pydantic_models import ConnectionCreate, ConnectionUpdate
from shared.tests.scoped_records import scoped_scalar


@pytest.fixture(autouse=True)
def _fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class _FakeDb:
    def __init__(self):
        self.added = []
        self.flush = AsyncMock(side_effect=self._assign_id)
        self.commit = AsyncMock()
        self.refresh = AsyncMock()

    def add(self, obj):
        self.added.append(obj)

    async def _assign_id(self):
        for obj in self.added:
            obj.id = obj.id or uuid4()


async def _create(connection_type, config, credentials):
    from src.api import connections

    db = _FakeDb()

    async def _tenant_db(_tenant):
        yield db

    user = MagicMock(tenant_id="customer-tenant", email="admin@test.local")
    body = ConnectionCreate(
        display_name="c", connection_type=connection_type,
        credentials=credentials, config=config,
    )
    with (
        patch.object(connections, "get_tenant_db", _tenant_db),
        patch.object(connections, "audit_required", AsyncMock()),
        patch.object(connections, "_encrypt", lambda _c: b"x"),
        patch.object(connections, "_to_response", lambda c: c),
    ):
        conn = await connections.create_connection(
            project_id=uuid4(), body=body, current_user=user,
        )
    return conn.config


_BQ_CREDS = {"service_account_json": {
    "type": "service_account", "project_id": "p", "private_key": "unit-test-key",
    "client_email": "unit@example.test", "token_uri": "https://oauth2.googleapis.com/token",
}}
_PG_CREDS = {"host": "db", "database": "d", "username": "u"}


@pytest.mark.asyncio
@pytest.mark.parametrize("existing,patch_config,expected", [
    ({}, None, {}),
    ({"bq_max_bytes_billed": 7}, None, {"bq_max_bytes_billed": 7}),
    ({}, {}, {}),
    ({"bq_max_bytes_billed": 7}, {"bq_max_bytes_billed": 7}, {"bq_max_bytes_billed": 7}),
    ({"bq_max_bytes_billed": 7}, {"bq_max_bytes_billed": "9"}, {"bq_max_bytes_billed": 9}),
    (
        {"bq_max_bytes_billed": 7},
        {"bq_max_bytes_billed": "9007199254740995"},
        {"bq_max_bytes_billed": 9007199254740995},
    ),
    ({"bq_max_bytes_billed": 7}, {"bq_max_bytes_billed": None}, {"bq_max_bytes_billed": None}),
    ({"bq_max_bytes_billed": 7}, {"bq_max_bytes_billed": " "}, None),
])
async def test_edit_bigquery_cap_never_reapplies_creation_default(monkeypatch, existing, patch_config, expected):
    """Bug-12233/F002: omitted config preserves, explicit unset removes the cap."""
    from types import SimpleNamespace
    from src.api import connections
    from shared.source_executor import _resolve_bq_max_bytes

    monkeypatch.setenv("DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED", "4096")
    project_id = uuid4()
    conn = SimpleNamespace(
        id=uuid4(), project_id=project_id, connection_type="bigquery",
        display_name="old", config=existing.copy(), encrypted_credentials=b"x",
    )
    db = AsyncMock()
    db.get.return_value = conn
    db.scalar = scoped_scalar(db)
    async def tenant_db(_tenant):
        yield db
    fields = {"display_name": "edited"}
    if patch_config is not None:
        fields["config"] = patch_config
    with (
        patch.object(connections, "get_tenant_db", tenant_db),
        patch.object(connections, "audit_required", AsyncMock()),
        patch.object(connections, "_decrypt", lambda _: _BQ_CREDS),
        patch.object(connections, "_to_response", lambda c: c),
    ):
        if expected is None:
            from fastapi import HTTPException
            with pytest.raises(HTTPException) as error:
                await connections.update_connection(
                    project_id, conn.id, ConnectionUpdate(**fields),
                    current_user=MagicMock(tenant_id="customer-tenant", email="admin@test.local"),
                )
            assert error.value.status_code == 422
            assert conn.config == existing
            db.commit.assert_not_awaited()
            return
        result = await connections.update_connection(
            project_id, conn.id, ConnectionUpdate(**fields),
            current_user=MagicMock(tenant_id="customer-tenant", email="admin@test.local"),
        )
    assert result.config == expected
    assert _resolve_bq_max_bytes(result.config) == expected.get("bq_max_bytes_billed")
    db.commit.assert_awaited_once()


@pytest.mark.parametrize("stored,shown", [
    (9007199254740991, 9007199254740991),
    (9007199254740995, "9007199254740995"),
    (None, None),
])
def test_connection_reads_return_a_cap_the_browser_holds_exactly(stored, shown):
    """Bug-19247: a cap above 2**53 - 1 is returned as decimal text, so a
    browser that reads and saves the connection keeps the stated byte count;
    the stored cap stays an exact integer."""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from src.api import connections
    from shared.source_executor import _parse_bq_max_bytes

    row = SimpleNamespace(
        id=uuid4(), project_id=uuid4(), connection_type="bigquery",
        display_name="bq", config={"project_id": "p", "bq_max_bytes_billed": stored},
        encrypted_credentials=None,
        created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
    )
    response = connections._to_response(row)
    assert response.config["bq_max_bytes_billed"] == shown
    assert row.config["bq_max_bytes_billed"] == stored
    assert _parse_bq_max_bytes(response.config["bq_max_bytes_billed"], allow_unset=True) == stored


@pytest.mark.asyncio
async def test_new_bigquery_connection_takes_the_configured_default(monkeypatch):
    monkeypatch.setenv("DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED", "4096")
    assert await _create("bigquery", {"project_id": "p"}, _BQ_CREDS) == {
        "project_id": "p", "bq_max_bytes_billed": 4096,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("stated", [None, "", "   "])
async def test_explicit_admin_cap_is_uncapped_or_refused_on_creation(monkeypatch, stated):
    monkeypatch.setenv("DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED", "4096")
    if stated is not None:
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as error:
            await _create("bigquery", {"bq_max_bytes_billed": stated}, _BQ_CREDS)
        assert error.value.status_code == 422
        return
    assert await _create(
        "bigquery", {"bq_max_bytes_billed": stated}, _BQ_CREDS,
    ) == {"bq_max_bytes_billed": None}


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "edit", "test_edit"])
@pytest.mark.parametrize("stated", ["invalid", 0, -1, 1.5, True, {}, []])
async def test_malformed_caps_return_validation_feedback_without_persisting(client, operation, stated):
    import copy
    from sqlalchemy import select
    from shared.db.models import Project, ProjectConnection
    from shared.security.credential_crypto import encrypt_json
    from src.api import connections
    from .integration.test_versioning_consistency_db import _isolated_schema

    async with _isolated_schema(tables=["projects", "project_connections"]) as (factory, _schema):
        project_id, connection_id = uuid4(), uuid4()
        original = {"project_id": "p", "bq_max_bytes_billed": 7}
        credentials = encrypt_json(_BQ_CREDS)
        async with factory() as db:
            db.add(Project(id=project_id, slug=f"caps-{project_id.hex}", display_name="Caps"))
            await db.flush()
            db.add(ProjectConnection(
                id=connection_id, project_id=project_id, display_name="Stored",
                connection_type="bigquery", encrypted_credentials=credentials, config=copy.deepcopy(original),
            ))
            await db.commit()

        async def tenant_db(_tenant):
            async with factory() as session:
                yield session

        payload = {"display_name": "Changed", "credentials": _BQ_CREDS,
                   "config": {"bq_max_bytes_billed": stated}}
        path = f"/api/v1/projects/{project_id}/connections"
        method = "POST"
        if operation == "create":
            payload["connection_type"] = "bigquery"
        else:
            path += f"/{connection_id}"
            if operation == "edit":
                method = "PATCH"
            else:
                path += "/test_edit"
        with (
            patch.object(connections, "get_tenant_db", tenant_db),
            patch.object(connections, "calendar_storage_guard_db", factory),
        ):
            response = await client.request(
                method, path, json=payload, headers={"Authorization": "Bearer cap-validation-test"},
            )
        assert response.status_code == 422, response.text
        error = response.json()["detail"][0]
        assert error["loc"] == ["body", "config", "bq_max_bytes_billed"]
        assert error["type"] == "value_error"
        assert "positive integer byte count" in error["msg"]
        async with factory() as db:
            rows = list((await db.execute(select(ProjectConnection))).scalars())
            assert len(rows) == 1
            assert rows[0].id == connection_id
            assert rows[0].config == original
            assert rows[0].display_name == "Stored"
            assert rows[0].encrypted_credentials == credentials


@pytest.mark.asyncio
@pytest.mark.parametrize("stated,expected", [("9", {"bq_max_bytes_billed": 9}), (None, {"bq_max_bytes_billed": None}), (" ", None)])
async def test_pending_cap_http_test_uses_normalized_config_without_writes(client, stated, expected):
    from types import SimpleNamespace
    from src.api import connections

    project_id, connection_id = uuid4(), uuid4()
    conn = SimpleNamespace(
        id=connection_id, project_id=project_id, connection_type="bigquery",
        config={"bq_max_bytes_billed": 7}, encrypted_credentials=b"stored",
    )
    db = AsyncMock()
    db.add = MagicMock()
    db.get.return_value = conn
    db.scalar = scoped_scalar(db)

    async def tenant_db(_tenant):
        yield db

    with (
        patch.object(connections, "get_tenant_db", tenant_db),
        patch.object(connections, "_decrypt", lambda _: _BQ_CREDS),
        patch.object(connections, "_run_connection_test", AsyncMock(return_value={"ok": True})) as source_test,
    ):
        response = await client.post(
            f"/api/v1/projects/{project_id}/connections/{connection_id}/test_edit",
            json={"config": {"bq_max_bytes_billed": stated}},
            headers={"Authorization": "Bearer test"},
        )
    if expected is None:
        assert response.status_code == 422, response.text
        source_test.assert_not_awaited()
    else:
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}
        assert source_test.await_args.args == ("bigquery", _BQ_CREDS, expected)
    assert conn.config == {"bq_max_bytes_billed": 7}
    db.add.assert_not_called()
    db.flush.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_stated_cap_wins_over_the_default(monkeypatch):
    monkeypatch.setenv("DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED", "4096")
    assert await _create("bigquery", {"bq_max_bytes_billed": 7}, _BQ_CREDS) == {
        "bq_max_bytes_billed": 7,
    }


@pytest.mark.asyncio
async def test_zero_default_and_other_connectors_get_no_cap(monkeypatch):
    monkeypatch.setenv("DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED", "0")
    assert await _create("bigquery", {}, _BQ_CREDS) == {}
    monkeypatch.setenv("DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED", "4096")
    get_settings.cache_clear()
    assert await _create("postgresql", {}, _PG_CREDS) == {}


@pytest.mark.parametrize("method,path", [("POST", ""), ("PATCH", "/{connection_id}")])
def test_only_admins_write_connection_config(method, path):
    # The cap lives in the connection config; only the admin routes write it.
    import inspect

    from src.api.connections import router

    route = next(
        r for r in router.routes
        if method in r.methods and r.path == f"/projects/{{project_id}}/connections{path}"
    )
    roles = {
        inspect.getclosurevars(d.dependency).nonlocals.get("min_role")
        for d in route.dependencies
    }
    assert "admin" in roles
