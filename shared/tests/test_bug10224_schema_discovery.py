"""Bug-10224: shared schema discovery dispatches per connector, checks the
endpoint policy before connecting, and reports truncation as a flag."""
from __future__ import annotations

import types
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from shared import source_schema_discovery as ssd


def _conn(connection_type):
    return types.SimpleNamespace(
        id="c1", connection_type=connection_type, encrypted_credentials=b"x",
        config={}, project_id="p1",
    )


def _wire(monkeypatch, names):
    order = []
    monkeypatch.setattr(ssd._si, "_decrypt", MagicMock(return_value={}))

    @asynccontextmanager
    async def _audited(*a, **k):
        order.append("audit")
        yield

    monkeypatch.setattr(ssd._si, "_audited_introspection", _audited)
    monkeypatch.setattr(ssd._si, "session_tenant_id", MagicMock(return_value="t"))

    async def _pg(*a, **k):
        order.append("connect")
        return ssd._capped(list(names))

    monkeypatch.setitem(ssd._DISCOVER_SCHEMAS_DISPATCH, "postgresql", _pg)
    return order


@pytest.mark.asyncio
async def test_empty_schemas_are_listed_and_the_audit_runs_first(monkeypatch):
    order = _wire(monkeypatch, ["public", "empty_staging"])
    result = await ssd.discover_schemas(_conn("postgresql"))
    assert result == {"schemas": ["public", "empty_staging"], "truncated": False}
    assert order == ["audit", "connect"]


@pytest.mark.asyncio
async def test_more_than_the_cap_is_flagged_truncated(monkeypatch):
    _wire(monkeypatch, [f"s{i}" for i in range(ssd._SCHEMA_CAP + 1)])
    result = await ssd.discover_schemas(_conn("postgresql"))
    assert result["truncated"] is True
    assert len(result["schemas"]) == ssd._SCHEMA_CAP


@pytest.mark.asyncio
async def test_unsupported_connector_is_refused():
    with pytest.raises(ValueError):
        await ssd.discover_schemas(_conn("oracle"))


def test_every_table_discovery_connector_has_schema_discovery():
    from shared.source_introspection import _DISCOVER_TABLES_DISPATCH

    assert set(ssd._DISCOVER_SCHEMAS_DISPATCH) == set(_DISCOVER_TABLES_DISPATCH)


# Bug-10234: exact-name system exclusions; no array parameter for Redshift.

def test_sqlserver_excludes_builtin_role_schemas_but_keeps_customer_db_schemas():
    names = ssd._SQLSERVER_SYSTEM_SCHEMAS
    assert "db_datareader" in names and "sys" in names
    rendered = ssd._sql_literal_list(names)
    assert "'db_owner'" in rendered
    assert "db_sales" not in rendered and "LIKE" not in rendered


@pytest.mark.asyncio
async def test_pg_and_redshift_query_binds_no_array_parameter(monkeypatch):
    seen = {}

    class _Conn:
        async def fetch(self, sql, *args):
            seen["sql"], seen["args"] = sql, args
            return [{"schema_name": "public"}, {"schema_name": "db_sales"}]

    @asynccontextmanager
    async def _acquire(*_a, **_k):
        yield _Conn()

    import shared.source_pool as source_pool

    monkeypatch.setattr(source_pool, "acquire_source_connection", _acquire)
    monkeypatch.setattr(ssd._si, "resolve_source_db_endpoint",
                        AsyncMock(return_value=("h", 5432, "db")))
    monkeypatch.setattr(ssd._si, "_introspect_scope", MagicMock(return_value="s"))
    names, truncated = await ssd._schemas_pg({"user": "u"}, {})
    assert names == ["public", "db_sales"] and truncated is False
    assert seen["args"] == ()
    assert "text[]" not in seen["sql"] and "ALL(" not in seen["sql"]
    assert "NOT IN ('pg_catalog', 'information_schema', 'pg_toast')" in seen["sql"]
