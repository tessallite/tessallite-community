"""Bug-7153 / Bug-5918 / F-014-05: source schema listing via connection-introspect.

After Bug-7153, ``list_schemas`` routes through the query-router's
connection-introspect ``discover-tables`` endpoint and extracts unique schema
names. The payload may be a list (legacy) or ``{tables, truncated}``.
"""
from __future__ import annotations

import pytest

from src.api.connections import tables_from_discover_payload


def test_schemas_extracted_from_discover_tables_response():
    tables = [
        {"schema": "public", "table": "orders", "type": "BASE TABLE"},
        {"schema": "public", "table": "customers", "type": "BASE TABLE"},
        {"schema": "sales", "table": "invoices", "type": "BASE TABLE"},
        {"schema": "analytics", "table": "reports", "type": "VIEW"},
    ]
    schemas = sorted({
        t["schema"] for t in tables_from_discover_payload(tables) if "schema" in t
    })
    assert schemas == ["analytics", "public", "sales"]


def test_schemas_extracted_from_structured_payload():
    payload = {
        "tables": [
            {"schema": "public", "table": "orders", "type": "BASE TABLE"},
            {"schema": "sales", "table": "invoices", "type": "BASE TABLE"},
        ],
        "truncated": True,
    }
    schemas = sorted({
        t["schema"] for t in tables_from_discover_payload(payload) if "schema" in t
    })
    assert schemas == ["public", "sales"]


def test_schemas_empty_for_empty_response():
    tables = []
    schemas = sorted({
        t["schema"] for t in tables_from_discover_payload(tables) if "schema" in t
    })
    assert schemas == []


def test_schemas_single_schema():
    tables = [
        {"schema": "default", "table": "t1", "type": "BASE TABLE"},
        {"schema": "default", "table": "t2", "type": "BASE TABLE"},
    ]
    schemas = sorted({
        t["schema"] for t in tables_from_discover_payload(tables) if "schema" in t
    })
    assert schemas == ["default"]


def test_build_schema_listing_sql_removed():
    """Bug-7153: the hand-built SQL function must not exist in sources.py."""
    with pytest.raises(ImportError):
        from src.api.sources import _build_schema_listing_sql  # noqa: F401


# ---------------------------------------------------------------------------
# Bug-10224: the route calls the router's real discover-schemas action, lists
# empty schemas, signals truncation, and never hides a failure behind a
# table-derived fallback.
# ---------------------------------------------------------------------------

import types  # noqa: E402
import uuid  # noqa: E402
from unittest.mock import AsyncMock, MagicMock, patch  # noqa: E402

from fastapi import HTTPException, Response  # noqa: E402

from shared.tests.scoped_records import scoped_scalar  # noqa: E402


async def _list(router_reply):
    from src.api import sources

    model_id = uuid.uuid4()
    project_id = uuid.uuid4()
    db = MagicMock()
    db.get = AsyncMock(return_value=types.SimpleNamespace(model_id=model_id))
    db.scalar = scoped_scalar(db)

    async def _tenant_db(_t):
        yield db

    user = MagicMock(tenant_id="t", raw_token="session-jwt")
    response = Response()
    calls = []

    async def _router(action, body, bearer):
        calls.append((action, bearer))
        if isinstance(router_reply, Exception):
            raise router_reply
        return router_reply

    with (
        patch.object(sources, "get_tenant_db", _tenant_db),
        patch.object(sources, "ensure_model_in_project", AsyncMock()),
        patch.object(sources, "resolve_source_connection",
                     AsyncMock(return_value=types.SimpleNamespace(id=uuid.uuid4()))),
        patch("src.api.connections._connection_introspect_via_router", _router),
    ):
        result = await sources.list_schemas(
            MagicMock(), response, project_id, model_id, uuid.uuid4(), user,
        )
    return result, response, calls


@pytest.mark.asyncio
async def test_bug10224_lists_empty_schemas_from_discover_schemas():
    result, response, calls = await _list(
        {"schemas": ["sales", "empty_staging", "public"], "truncated": False},
    )
    assert result == ["empty_staging", "public", "sales"]
    assert calls == [("discover-schemas", "session-jwt")]
    assert "X-Tessallite-Truncated" not in response.headers


@pytest.mark.asyncio
async def test_bug10224_truncation_is_visible_to_the_caller():
    _result, response, _calls = await _list({"schemas": ["a"], "truncated": True})
    assert response.headers["X-Tessallite-Truncated"] == "true"


@pytest.mark.asyncio
async def test_bug10224_router_refusal_is_not_hidden_by_a_fallback():
    with pytest.raises(HTTPException) as exc_info:
        await _list(HTTPException(status_code=403, detail="forbidden"))
    assert exc_info.value.status_code == 403
