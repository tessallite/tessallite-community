"""Bug-10551: a connection with no usable stored credentials says so.

An import left a BigQuery connection with an empty credential blob. Nothing
flagged it; the first use failed inside google-auth ("Service account info was
not in the expected format") and 48 aggregate refreshes failed. The connection
must show "credentials required", every use must fail with a clear connection
error, and entering credentials must make it usable again.

Test escape: the empty-blob connection was never treated as unconfigured, and
no test covered entering credentials on an import placeholder. Tier: T2.
"""
from __future__ import annotations

import types
import json
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.db.models import ProjectConnection
from shared.config.source_db import MissingConnectionHostError
from shared.security.credential_crypto import decrypt_json, encrypt_json
from shared.source_executor import (
    UnconfiguredConnectionError,
    _guard_unconfigured,
    connection_credentials_missing,
)
from shared.tests.scoped_records import scoped_scalar
from .result_fakes import FakeScalarResult

_SA = {
    "type": "service_account", "project_id": "p",
    "client_email": "x@p.iam.gserviceaccount.com",
    "private_key": "synthetic-unit-test-signing-key",
    "token_uri": "https://oauth2.googleapis.com/token",
}


def _conn(*, blob, config=None, connection_type="bigquery"):
    c = ProjectConnection(
        id=uuid.uuid4(), project_id=uuid.uuid4(), display_name="BQ-conn-large",
        connection_type=connection_type, encrypted_credentials=blob,
        config=config if config is not None else {"write_access": True},
    )
    c.created_at = c.updated_at = datetime.now(timezone.utc)
    return c


@pytest.mark.parametrize(
    "blob,config,missing",
    [
        (b"", None, True),                                   # credentialless import
        (encrypt_json({}), None, True),                     # empty object stored
        (encrypt_json(_SA), {"unconfigured": True}, True),  # import placeholder flag
        (encrypt_json({"service_account_json": _SA}), None, False),
        (encrypt_json({"project_id": "p"}), None, True),
        (encrypt_json({"service_account_json": ""}), None, True),
    ],
    # The encrypted value differs on every import; the names must not.
    ids=["no-credentials", "empty-object", "unconfigured", "service-account", "project-only", "empty-service-account"],
)
def test_credentials_missing_rule_and_response_flag(blob, config, missing):
    from src.api.connections import _to_response

    conn = _conn(blob=blob, config=config)
    assert connection_credentials_missing(conn) is missing
    assert _to_response(conn).credentials_required is missing


def test_use_fails_with_a_clear_connection_error():
    with pytest.raises(UnconfiguredConnectionError) as raised:
        _guard_unconfigured(_conn(blob=b""))
    assert "BQ-conn-large" in str(raised.value)
    assert "no stored credentials" in str(raised.value)
    assert "Enter them in Connections" in str(raised.value)


@pytest.mark.asyncio
async def test_connection_test_reports_missing_credentials_without_dialling():
    from shared import source_introspection

    with patch.object(source_introspection, "test_connection_raw", AsyncMock()) as raw:
        ok, detail = await source_introspection.test_connection(_conn(blob=b""))
    assert ok is False
    assert "no stored credentials" in detail
    raw.assert_not_awaited()


class _DB:
    def __init__(self, row):
        self.row = row
        self.committed = False

    async def get(self, _cls, _id, **_lock):
        return self.row

    async def scalar(self, statement):
        return await scoped_scalar(self)(statement)

    async def scalars(self, _statement):
        return FakeScalarResult()

    async def commit(self):
        self.committed = True

    async def refresh(self, _obj):
        return None


async def _update(conn, body):
    from src.api import connections as connections_mod

    db = _DB(conn)

    async def _tenant_db(_tenant):
        yield db

    with patch.object(connections_mod, "get_tenant_db", _tenant_db), \
         patch.object(connections_mod, "calendar_storage_guard_db", lambda: nullcontext(AsyncMock())), \
         patch.object(connections_mod, "enforce_demo_source_locked", AsyncMock()), \
         patch.object(connections_mod, "audit_required", AsyncMock()), \
         patch.object(connections_mod, "invalidate_artifacts_for_connection",
                      AsyncMock(return_value=(0, 0))), \
         patch.object(connections_mod, "model_ids_for_source_connection",
                      AsyncMock(return_value=[])):
        return await connections_mod.update_connection(
            project_id=conn.project_id, connection_id=conn.id, body=body,
            current_user=types.SimpleNamespace(tenant_id="acme", email="a@x", raw_token="t"),
        )


@pytest.mark.asyncio
async def test_entering_credentials_configures_an_import_placeholder():
    from shared.schemas.pydantic_models import ConnectionUpdate

    conn = _conn(blob=b"", config={"write_access": True, "unconfigured": True,
                                   "import_placeholder": True})
    resp = await _update(conn, ConnectionUpdate(credentials={"service_account_json": _SA}))

    assert conn.config == {"write_access": True}
    assert decrypt_json(conn.encrypted_credentials)["service_account_json"] == _SA
    assert resp.credentials_required is False


@pytest.mark.asyncio
async def test_a_rename_leaves_a_placeholder_flagged():
    from shared.schemas.pydantic_models import ConnectionUpdate

    conn = _conn(blob=b"", config={"unconfigured": True, "import_placeholder": True})
    resp = await _update(conn, ConnectionUpdate(display_name="BQ (needs key)"))

    assert conn.config.get("unconfigured") is True
    assert resp.credentials_required is True


@pytest.mark.asyncio
async def test_edited_bigquery_project_is_the_executor_project():
    """Bug-11790: persist the editor payload, then resolve it in the executor."""
    from shared import source_executor
    from shared.schemas.pydantic_models import ConnectionUpdate

    conn = _conn(
        blob=encrypt_json({"service_account_json": _SA}),
        config={"project_id": "old-project", "location": "EU", "name": "seed-tag"},
    )
    await _update(conn, ConnectionUpdate(
        credentials={"project_id": "edited-project"},
        config={"location": "EU", "name": "seed-tag"},
    ))
    with patch.object(source_executor, "_bq_service_account_credentials", return_value=object()), \
         patch("google.cloud.bigquery.Client") as client:
        source_executor._build_bq_client(conn)
    assert client.call_args.kwargs["project"] == "edited-project"
    assert client.call_args.kwargs["location"] == "EU"
    assert conn.config["name"] == "seed-tag"


# Bug-11513: no stored key survives a type change or exists on a placeholder,
# so a project ID alone must not be saved as a configured BigQuery connection.
@pytest.mark.asyncio
async def test_project_id_alone_does_not_configure_a_placeholder():
    from fastapi import HTTPException

    from shared.schemas.pydantic_models import ConnectionUpdate

    conn = _conn(blob=b"", config={"unconfigured": True, "import_placeholder": True})
    with pytest.raises(HTTPException) as raised:
        await _update(conn, ConnectionUpdate(credentials={"project_id": "p"}))
    assert raised.value.status_code == 422
    assert "service-account key" in raised.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("creds,accepted", [
    ({"project_id": "p"}, False),
    ({"project_id": "p", "service_account_json": _SA}, True),
])
async def test_switching_to_bigquery_requires_a_key(creds, accepted):
    from fastapi import HTTPException

    from shared.schemas.pydantic_models import ConnectionUpdate

    conn = _conn(
        blob=encrypt_json({"host": "h", "password": "secret"}),
        config={}, connection_type="postgresql",
    )
    body = ConnectionUpdate(connection_type="bigquery", credentials=creds)
    if not accepted:
        with pytest.raises(HTTPException) as raised:
            await _update(conn, body)
        assert raised.value.status_code == 422
        return
    resp = await _update(conn, body)
    assert decrypt_json(conn.encrypted_credentials) == creds
    assert resp.credentials_required is False


# Bug-11598: the same rule on create; no credentials at all stays allowed.
@pytest.mark.asyncio
@pytest.mark.parametrize("creds,accepted", [
    ({"project_id": "p"}, False),
    ({"project_id": "p", "service_account_json": _SA}, True),
    ({}, True),
    ({"service_account_json": {"project_id": "p"}}, False),
    ({"service_account_json": "{malformed"}, False),
    ({"service_account_json": ["not-an-object"]}, False),
    ({"service_account_json": "[]"}, False),
    ({"service_account_json": {**_SA, "type": "authorized_user"}}, False),
    *[({"service_account_json": {k: v for k, v in _SA.items() if k != field}}, False)
      for field in ("private_key", "client_email", "token_uri", "type")],
    *[({"service_account_json": {**_SA, field: "   "}}, False)
      for field in ("private_key", "client_email", "token_uri")],
    ({"service_account_json": {**_SA, "private_key": ["not-a-string"]}}, False),
    (_SA, True),
    ({"service_account_json": json.dumps(_SA)}, True),
    ({k: v for k, v in _SA.items() if k != "client_email"}, False),
])
async def test_creating_bigquery_with_credentials_requires_a_key(creds, accepted):
    from fastapi import HTTPException

    from shared.schemas.pydantic_models import ConnectionCreate
    from src.api import connections as connections_mod

    db = _DB(None)
    db.add = lambda obj: setattr(db, "row", obj)

    async def _flush():
        db.row.id = uuid.uuid4()
        db.row.created_at = db.row.updated_at = datetime.now(timezone.utc)

    db.flush = _flush

    async def _tenant_db(_tenant):
        yield db

    body = ConnectionCreate(display_name="BQ", connection_type="bigquery", credentials=creds)
    with patch.object(connections_mod, "get_tenant_db", _tenant_db), \
         patch.object(connections_mod, "enforce_demo_source_locked", AsyncMock()), \
         patch.object(connections_mod, "audit_required", AsyncMock()):
        call = connections_mod.create_connection(
            project_id=uuid.uuid4(), body=body,
            current_user=types.SimpleNamespace(tenant_id="acme", email="a@x", raw_token="t"),
        )
        if not accepted:
            with pytest.raises(HTTPException) as raised:
                await call
            assert raised.value.status_code == 422
            assert db.row is None
            return
        resp = await call
    assert resp.credentials_required is (creds == {})


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [
    {"project_id": "p"}, "{malformed", ["not-an-object"],
    *[{k: v for k, v in _SA.items() if k != field}
      for field in ("private_key", "client_email", "token_uri", "type")],
])
async def test_edit_and_test_reject_an_incomplete_service_account_object(key):
    """Bug-11598: every existing key-check caller uses the structural contract."""
    from fastapi import HTTPException
    from shared.schemas.pydantic_models import ConnectionUpdate
    from src.api import connections as connections_mod

    conn = _conn(blob=encrypt_json({"service_account_json": _SA}), config={})
    original_blob = conn.encrypted_credentials
    body = ConnectionUpdate(credentials={"service_account_json": key})
    with pytest.raises(HTTPException) as raised:
        await _update(conn, body)
    assert raised.value.status_code == 422
    assert conn.encrypted_credentials == original_blob

    async def _tenant_db(_tenant):
        yield _DB(conn)

    tester = AsyncMock()
    with patch.object(connections_mod, "get_tenant_db", _tenant_db), \
         patch.object(connections_mod, "enforce_demo_source_locked", AsyncMock()), \
         patch.object(connections_mod, "_extract_bearer", lambda _r: "t"), \
         patch.object(connections_mod, "_run_connection_test", tester), \
         pytest.raises(HTTPException) as tested:
        await connections_mod.test_connection_merged(
            request=None, project_id=conn.project_id, connection_id=conn.id, body=body,
            current_user=types.SimpleNamespace(tenant_id="acme", email="a@x", raw_token="t"),
        )
    assert tested.value.status_code == 422
    tester.assert_not_awaited()


# Bug-11628 / Bug-11934: removal of either supported key representation must
# enter the same credentials-required state on Save and edited Test.
@pytest.mark.asyncio
@pytest.mark.parametrize("key_field", ["service_account_json", "private_key"])
@pytest.mark.parametrize("sentinel", ["__CLEAR__", "__EMPTY__"])
async def test_removing_the_stored_bigquery_key_marks_credentials_required(key_field, sentinel):
    from shared.schemas.pydantic_models import ConnectionUpdate

    from src.api import connections as connections_mod

    stored = dict(_SA) if key_field == "private_key" else {"project_id": "p", "service_account_json": _SA}
    conn = _conn(blob=encrypt_json(stored), config={})
    body = ConnectionUpdate(credentials={key_field: sentinel})
    resp = await _update(conn, body)
    expected = {k: v for k, v in stored.items() if k != key_field}
    if sentinel == "__EMPTY__":
        expected[key_field] = ""
    assert decrypt_json(conn.encrypted_credentials) == expected
    assert resp.credentials_required is True
    with pytest.raises(UnconfiguredConnectionError):
        _guard_unconfigured(conn)
    from shared import source_introspection
    with patch.object(source_introspection, "test_connection_raw", AsyncMock()) as raw:
        ok, detail = await source_introspection.test_connection(conn)
    assert ok is False and "no stored credentials" in detail
    raw.assert_not_awaited()

    conn = _conn(blob=encrypt_json(stored), config={})

    async def _tenant_db(_tenant):
        yield _DB(conn)

    tester = AsyncMock()
    with patch.object(connections_mod, "get_tenant_db", _tenant_db), \
         patch.object(connections_mod, "enforce_demo_source_locked", AsyncMock()), \
         patch.object(connections_mod, "_extract_bearer", lambda _r: "t"), \
         patch.object(connections_mod, "_run_connection_test", tester):
        await connections_mod.test_connection_merged(
            request=None, project_id=conn.project_id, connection_id=conn.id, body=body,
            current_user=types.SimpleNamespace(tenant_id="acme", email="a@x", raw_token="t"),
        )
    tester.assert_awaited_once()
    assert tester.await_args.args[1] == expected
    assert decrypt_json(conn.encrypted_credentials) == stored


@pytest.mark.asyncio
async def test_editing_bigquery_project_keeps_the_stored_key():
    from shared.schemas.pydantic_models import ConnectionUpdate

    conn = _conn(blob=encrypt_json({"project_id": "p", "service_account_json": _SA}), config={})
    resp = await _update(conn, ConnectionUpdate(credentials={"project_id": "p2", "service_account_json": ""}))
    assert decrypt_json(conn.encrypted_credentials) == {"project_id": "p2", "service_account_json": _SA}
    assert resp.credentials_required is False


@pytest.mark.asyncio
@pytest.mark.parametrize("removed_field,replacement", [
    ("service_account_json", {k: v for k, v in _SA.items() if k != "client_email"}),
    ("private_key", {"service_account_json": {k: v for k, v in _SA.items() if k != "client_email"}}),
])
@pytest.mark.parametrize("sentinel", ["__CLEAR__", "__EMPTY__"])
async def test_key_removal_does_not_bypass_validation_of_a_replacement(removed_field, replacement, sentinel):
    """Bug-11598 / Bug-11934: removal cannot exempt a supplied signing key."""
    from fastapi import HTTPException
    from shared.schemas.pydantic_models import ConnectionUpdate

    stored = dict(_SA) if removed_field == "private_key" else {"service_account_json": _SA}
    conn = _conn(blob=encrypt_json(stored), config={})
    body = ConnectionUpdate(credentials={
        removed_field: sentinel, **replacement,
    })
    with pytest.raises(HTTPException) as raised:
        await _update(conn, body)
    assert raised.value.status_code == 422
    assert decrypt_json(conn.encrypted_credentials) == stored
    exc, tester = await _test_edit(conn, body)
    assert isinstance(exc, HTTPException) and exc.status_code == 422
    tester.assert_not_awaited()


async def _assert_endpoint_use_fails(conn, missing):
    """Exercise the real use-time owners; no pool or system default is touched."""
    from shared import source_executor, source_introspection, source_pool
    from shared.config import source_db
    from shared.db import session

    expected_error = (
        UnconfiguredConnectionError if connection_credentials_missing(conn)
        else MissingConnectionHostError if missing == "host" else KeyError
    )
    expected_detail = "no stored credentials" if expected_error is UnconfiguredConnectionError else missing
    with patch.object(source_pool, "acquire_source_connection", MagicMock()) as acquire, \
         patch.object(session, "SystemSessionLocal", MagicMock()) as system, \
         patch.object(source_db, "get_setting", AsyncMock()) as defaults:
        with pytest.raises(expected_error, match=expected_detail):
            await source_executor.execute_source_sql(conn, "SELECT 1", tenant_slug="isolated-source")
        with pytest.raises(expected_error, match=expected_detail):
            async with source_executor.open_source_connection(
                conn, purpose="connection_test", tenant_slug="isolated-source",
            ):
                pytest.fail("An incomplete external endpoint must not open")
        ok, detail = await source_introspection.test_connection(conn)
        assert ok is False and expected_detail in detail
        acquire.assert_not_called()
        system.assert_not_called()
        defaults.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("connection_type", ["postgresql", "redshift"])
@pytest.mark.parametrize("missing", ["host", "port", "database"])
async def test_creating_external_connection_preserves_missing_endpoint_and_fails_at_use(connection_type, missing):
    """Bug-11738: create never fills a source endpoint from system defaults."""
    from shared.schemas.pydantic_models import ConnectionCreate
    from src.api import connections as connections_mod

    creds = {"host": "source.example", "port": 5432, "database": "sales", "username": "u", "password": "s"}
    del creds[missing]
    db = _DB(None)
    db.add = lambda obj: setattr(db, "row", obj)

    async def _flush():
        db.row.id = uuid.uuid4()
        db.row.created_at = db.row.updated_at = datetime.now(timezone.utc)

    db.flush = _flush

    async def _tenant_db(_tenant):
        yield db

    with patch.object(connections_mod, "get_tenant_db", _tenant_db), \
         patch.object(connections_mod, "enforce_demo_source_locked", AsyncMock()), \
         patch.object(connections_mod, "audit_required", AsyncMock()):
        resp = await connections_mod.create_connection(
            project_id=uuid.uuid4(),
            body=ConnectionCreate(display_name="Incomplete source", connection_type=connection_type, credentials=creds),
            current_user=types.SimpleNamespace(tenant_id="acme", email="a@x", raw_token="t"),
        )
    assert db.committed is True
    assert decrypt_json(db.row.encrypted_credentials) == creds
    assert db.row.config == {}
    assert resp.credentials_required is False
    await _assert_endpoint_use_fails(db.row, missing)


# Bug-11627 / Bug-11792: saving is allowed; attempted use must fail without
# resolving the system database or acquiring a pool with driver defaults.
@pytest.mark.asyncio
@pytest.mark.parametrize("connection_type", ["postgresql", "redshift"])
@pytest.mark.parametrize("key", ["host", "port", "database"])
@pytest.mark.parametrize("sentinel", ["__CLEAR__", "__EMPTY__"])
async def test_clearing_an_endpoint_field_is_saved_and_fails_at_use(connection_type, key, sentinel):
    from shared.schemas.pydantic_models import ConnectionUpdate

    stored = {"host": "h", "port": 5432, "database": "sales", "username": "u", "password": "s"}
    conn = _conn(blob=encrypt_json(stored), config={}, connection_type=connection_type)
    body = ConnectionUpdate(credentials={key: sentinel})
    expected = {k: v for k, v in stored.items() if k != key}
    if sentinel == "__EMPTY__":
        expected[key] = ""
    exc, tester = await _test_edit(conn, body)
    assert exc is None
    tester.assert_awaited_once()
    assert tester.await_args.args == (connection_type, expected, {})
    assert decrypt_json(conn.encrypted_credentials) == stored
    await _assert_endpoint_use_fails(_conn(
        blob=encrypt_json(expected), config={}, connection_type=connection_type,
    ), key)

    await _update(conn, body)
    assert decrypt_json(conn.encrypted_credentials) == expected
    await _assert_endpoint_use_fails(conn, key)


@pytest.mark.asyncio
async def test_clearing_an_optional_postgres_field_is_still_allowed():
    from shared.schemas.pydantic_models import ConnectionUpdate

    conn = _conn(blob=encrypt_json({"host": "h", "database": "sales", "password": "s"}),
                 config={}, connection_type="postgresql")
    await _update(conn, ConnectionUpdate(credentials={"password": "__EMPTY__"}))
    assert decrypt_json(conn.encrypted_credentials) == {"host": "h", "database": "sales", "password": ""}


async def _test_edit(conn, body):
    from src.api import connections as connections_mod

    async def _tenant_db(_tenant):
        yield _DB(conn)

    tester = AsyncMock(return_value={"ok": True})
    with patch.object(connections_mod, "get_tenant_db", _tenant_db), \
         patch.object(connections_mod, "enforce_demo_source_locked", AsyncMock()), \
         patch.object(connections_mod, "_extract_bearer", lambda _r: "t"), \
         patch.object(connections_mod, "_run_connection_test", tester):
        try:
            await connections_mod.test_connection_merged(
                request=None, project_id=conn.project_id, connection_id=conn.id, body=body,
                current_user=types.SimpleNamespace(tenant_id="acme", email="a@x", raw_token="t"),
            )
        except Exception as exc:  # returned so callers can assert on Save and Test alike
            return exc, tester
    return None, tester


@pytest.mark.asyncio
@pytest.mark.parametrize("connection_type", ["jdbc", "hadoop_spark", "postgresql"])
async def test_edited_connection_without_type_keeps_stored_connector_and_secret(client, connection_type):
    """Bug-12010: the editor's partial request merges without rewriting the type."""
    from src.api import connections as connections_mod

    stored = {
        "host": "stored-source", "port": 10000, "database": "sales",
        "auth_method": "LDAP", "username": "reader", "password": "synthetic-test-secret",
    }
    blob = encrypt_json(stored)
    conn = _conn(blob=blob, config={"schema": "reporting"}, connection_type=connection_type)
    db = _DB(conn)

    async def tenant_db(_tenant):
        yield db

    router = AsyncMock(return_value={"ok": True})
    with patch.object(connections_mod, "get_tenant_db", tenant_db), \
         patch.object(connections_mod, "enforce_demo_source_locked", AsyncMock()), \
         patch.object(connections_mod, "_connection_introspect_via_router", router):
        response = await client.post(
            f"/api/v1/projects/{conn.project_id}/connections/{conn.id}/test_edit",
            headers={"Authorization": "Bearer unit-test-token"},
            json={
                "credentials": {"host": "edited-source", "port": 10000, "database": "sales"},
                "config": {"schema": "reporting", "name": "seed-tag"},
            },
        )

    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}
    router.assert_awaited_once()
    assert router.await_args.args[:2] == (
        "test-draft",
        {
            "project_id": str(conn.project_id), "connection_type": connection_type,
            "credentials": {**stored, "host": "edited-source"},
            "config": {"schema": "reporting", "name": "seed-tag"},
        },
    )
    assert conn.connection_type == connection_type
    assert conn.encrypted_credentials == blob
    assert conn.config == {"schema": "reporting"}
    assert not db.committed


# Bug-11627 / Bug-11792: config replacement obeys the same save/use boundary.
@pytest.mark.asyncio
@pytest.mark.parametrize("connection_type", ["postgresql", "redshift"])
@pytest.mark.parametrize("key", ["host", "port", "database", "all"])
async def test_config_edit_dropping_endpoint_is_saved_and_fails_at_use(connection_type, key):
    from shared.schemas.pydantic_models import ConnectionUpdate

    config = {"host": "h", "port": 5432, "database": "sales", "write_access": True}
    creds = {"username": "u", "password": "s"}
    remaining = {} if key == "all" else {k: v for k, v in config.items() if k != key}
    remaining["write_access"] = False
    body = ConnectionUpdate(config=remaining)

    conn = _conn(blob=encrypt_json(creds), config=dict(config), connection_type=connection_type)
    exc, tester = await _test_edit(conn, body)
    assert exc is None
    tester.assert_awaited_once()
    assert tester.await_args.args == (connection_type, creds, remaining)
    assert conn.config == config
    assert decrypt_json(conn.encrypted_credentials) == creds
    missing = "host" if key == "all" else key
    await _assert_endpoint_use_fails(_conn(
        blob=encrypt_json(creds), config=remaining, connection_type=connection_type,
    ), missing)

    await _update(conn, body)
    assert conn.config == remaining
    assert decrypt_json(conn.encrypted_credentials) == creds
    await _assert_endpoint_use_fails(conn, missing)


@pytest.mark.asyncio
@pytest.mark.parametrize("old_type,new_type", [
    (old, new) for old in ("snowflake", "sqlserver", "hadoop_spark", "bigquery", "postgresql", "redshift")
    for new in ("postgresql", "redshift") if old != new
])
@pytest.mark.parametrize("credentials", [None, {"username": "new-user"}, {"host": "new-source", "username": "new-user"}])
async def test_type_change_uses_only_new_credentials_and_refuses_missing_endpoint(old_type, new_type, credentials):
    """Bug-11792: the previous connector cannot police the new one."""
    from shared.schemas.pydantic_models import ConnectionUpdate

    stored = dict(_SA) if old_type == "bigquery" else {
        "host": "old-source", "port": 5432, "database": "old-db", "password": "old-secret",
    }
    if old_type == "snowflake":
        stored = {"database": "old-db", "password": "old-secret"}
    conn = _conn(blob=encrypt_json(stored), config={}, connection_type=old_type)
    body = ConnectionUpdate(connection_type=new_type, **({"credentials": credentials} if credentials is not None else {}))
    expected = credentials or {}
    exc, tester = await _test_edit(conn, body)
    assert exc is None
    tester.assert_awaited_once()
    assert tester.await_args.args == (new_type, expected, {})
    assert conn.connection_type == old_type
    assert decrypt_json(conn.encrypted_credentials) == stored
    missing = "port" if "host" in expected else "host"
    await _assert_endpoint_use_fails(_conn(
        blob=encrypt_json(expected), config={}, connection_type=new_type,
    ), missing)

    resp = await _update(conn, body)
    assert conn.connection_type == new_type
    assert decrypt_json(conn.encrypted_credentials) == expected
    assert resp.credentials_required is (not expected)
    await _assert_endpoint_use_fails(conn, missing)


@pytest.mark.asyncio
async def test_config_edit_keeps_endpoint_held_in_credentials():
    from shared.schemas.pydantic_models import ConnectionUpdate

    creds = {"host": "h", "port": 5432, "database": "sales", "username": "u", "password": "s"}
    conn = _conn(blob=encrypt_json(creds), config={"write_access": True}, connection_type="redshift")
    await _update(conn, ConnectionUpdate(config={"write_access": False}))
    assert conn.config == {"write_access": False}
    assert decrypt_json(conn.encrypted_credentials) == creds


# Bug-11628 (reopened): removing the key when it is the only stored credential
# leaves an empty credential set and is saved as credentials required.
@pytest.mark.asyncio
@pytest.mark.parametrize("sentinel", ["__CLEAR__", "__EMPTY__"])
async def test_removing_the_sole_bigquery_key_marks_credentials_required(sentinel):
    from shared.schemas.pydantic_models import ConnectionUpdate

    stored = {"service_account_json": _SA}
    body = ConnectionUpdate(credentials={"service_account_json": sentinel})
    conn = _conn(blob=encrypt_json(stored), config={})
    resp = await _update(conn, body)
    expected = {} if sentinel == "__CLEAR__" else {"service_account_json": ""}
    assert decrypt_json(conn.encrypted_credentials) == expected
    assert resp.credentials_required is True
    with pytest.raises(UnconfiguredConnectionError):
        _guard_unconfigured(conn)

    conn = _conn(blob=encrypt_json(stored), config={})
    exc, tester = await _test_edit(conn, body)
    assert exc is None
    tester.assert_awaited_once()
    assert tester.await_args.args[1] == expected
    assert decrypt_json(conn.encrypted_credentials) == stored


# Bug-11713: switching Spark from LDAP to NOSASL hides the username and password,
# so the merge drops them rather than keeping the obsolete secret.
@pytest.mark.asyncio
async def test_switching_spark_to_nosasl_removes_the_ldap_secret():
    from shared.schemas.pydantic_models import ConnectionUpdate

    stored = {"host": "h", "port": 10000, "database": "default", "auth_method": "LDAP",
              "username": "u", "password": "s"}
    body = ConnectionUpdate(credentials={"host": "h", "port": 10000, "database": "default",
                                         "auth_method": "NOSASL"})
    conn = _conn(blob=encrypt_json(stored), config={}, connection_type="hadoop_spark")

    exc, tester = await _test_edit(conn, body)
    assert exc is None
    tested_creds = tester.await_args.args[1]
    assert "password" not in tested_creds and "username" not in tested_creds

    await _update(conn, body)
    assert decrypt_json(conn.encrypted_credentials) == {
        "host": "h", "port": 10000, "database": "default", "auth_method": "NOSASL"}

    # An LDAP connection keeps its stored password across an unrelated edit.
    conn = _conn(blob=encrypt_json(stored), config={}, connection_type="hadoop_spark")
    await _update(conn, ConnectionUpdate(credentials={"database": "sales", "password": ""}))
    assert decrypt_json(conn.encrypted_credentials)["password"] == "s"


@pytest.mark.asyncio
async def test_type_change_replaces_an_undecryptable_blob():
    from shared.schemas.pydantic_models import ConnectionUpdate

    creds = {"host": "h", "port": 5432, "database": "sales", "username": "u", "password": "s"}
    body = ConnectionUpdate(connection_type="postgresql", credentials=creds)
    conn = _conn(blob=b"not-a-fernet-token", config={}, connection_type="redshift")

    exc, tester = await _test_edit(conn, body)
    assert exc is None
    tester.assert_awaited_once()

    await _update(conn, body)
    assert decrypt_json(conn.encrypted_credentials) == creds
