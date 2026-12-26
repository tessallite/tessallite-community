"""
Unit tests for hierarchy helper behavior.
"""
from __future__ import annotations

import types
import uuid

import pytest

from shared.tests.scoped_records import scoped_scalar
from fastapi import HTTPException
from unittest.mock import AsyncMock

from src.api.hierarchies import (
    _date_component_expression,
    _normalize_hierarchy_type,
    _resolve_attribute,
    _slugify_name,
    _hierarchy_wire_type,
    _transpile_uda_expression,
)

pytestmark = pytest.mark.unit


def test_hierarchy_preview_refuses_stored_uda_byte_literal():
    """Bug-13382: a legacy UDA byte literal cannot reach hierarchy source SQL."""
    with pytest.raises(HTTPException, match="Byte literals are not supported") as refused:
        _transpile_uda_expression("b'abc'", "bigquery")
    assert refused.value.status_code == 422


def test_normalize_hierarchy_type_accepts_supported_values():
    assert _normalize_hierarchy_type("explicit") == "explicit"
    assert _normalize_hierarchy_type("date_embedded") == "date_embedded"
    assert _normalize_hierarchy_type("segment") == "segment"


def test_normalize_hierarchy_type_rejects_unsupported_values():
    with pytest.raises(HTTPException) as exc:
        _normalize_hierarchy_type("unsupported")
    assert exc.value.status_code == 422


def test_slugify_name_normalizes_special_characters():
    assert _slugify_name("Payment Date") == "payment_date"
    assert _slugify_name(" account-code ") == "account_code"


def test_date_component_expression_generates_sql():
    assert _date_component_expression("payment_date", "year") == "EXTRACT(YEAR FROM (payment_date))"
    assert _date_component_expression("payment_date", "half_year").startswith("CASE WHEN EXTRACT(MONTH FROM")
    # Bug-11016: the day of the month, a value that repeats under every month.
    assert _date_component_expression("payment_date", "day") == "EXTRACT(DAY FROM (payment_date))"


def test_date_component_expression_rejects_unknown_component():
    with pytest.raises(HTTPException) as exc:
        _date_component_expression("payment_date", "unknown")
    assert exc.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("connector, expected", [("sqlserver", "bytea"), ("postgresql", "timestamp")])
async def test_resolve_attribute_allows_fact_table_when_not_required(connector, expected):
    model_id = uuid.uuid4()
    table_id = uuid.uuid4()
    col_id = uuid.uuid4()

    fact_table = types.SimpleNamespace(
        id=table_id,
        model_id=model_id,
        table_type="fact",
        alias="fact_txn",
        display_name="Fact Txn",
        physical_name="fact_txn",
    )
    column = types.SimpleNamespace(
        id=col_id,
        model_table_id=table_id,
        data_type="timestamp",
        column_name="transaction_date",
    )

    async def _fake_get(entity, entity_id):
        name = getattr(entity, "__name__", "")
        if name == "ModelColumn" and entity_id == col_id:
            return column
        if name == "ModelTable" and entity_id == table_id:
            return fact_table
        return None

    mock_db = AsyncMock()
    mock_db.get = AsyncMock(side_effect=_fake_get)
    project_id = uuid.uuid4()
    mock_db.scalar = scoped_scalar(mock_db, default=connector, project_id=project_id)

    resolved = await _resolve_attribute(
        mock_db,
        project_id=project_id, model_id=model_id,
        attribute_id=col_id,
        source="physical_column",
    )

    assert resolved.ref.data_type == expected
    assert resolved.ref.table_id == table_id
    assert resolved.ref.name == "transaction_date"
    assert resolved.table.table_type == "fact"



def test_hierarchy_wire_type_tags_decimal_values_explicitly():
    from decimal import Decimal

    assert _hierarchy_wire_type(Decimal("1.230")) == "decimal"
    assert _hierarchy_wire_type(9007199254740993) is None
    assert _hierarchy_wire_type("1.230") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("data_type,wire_type,text,wire_value", [
    ("NUMERIC(60,30)", "decimal", "9007199254740993.12345678901234567890123456789", "9007199254740993.12345678901234567890123456789"),
    ("DATE", "date", "2026-10-26", "2026-10-26"),
    ("TIMESTAMPTZ", "timestamp", "2026-10-26T12:34:56.123456+01:30", "2026-10-26T12:34:56.123456+01:30"),
    ("UUID", "uuid", "12345678-1234-5678-9012-123456789abc", "12345678-1234-5678-9012-123456789abc"),
    ("TIMETZ", "time", "12:34:56.123456+01:30", "12:34:56.123456+01:30"),
    ("JSONB", "jsonb", "null", "null"),
    ("JSONB", None, "1", 1),
    ("JSONB", None, '"1"', "1"),
    ("JSONB", None, '"null"', "null"),
    ("JSONB", None, '"abc"', "abc"),
    ("JSONB", None, "true", True),
    ("JSONB", "decimal", "1.25000000000000001", "1.25000000000000001"),
    ("JSONB", "jsonb", '{"n":1.25000000000000001}', '{"n":1.25000000000000001}'),
    ("JSONB", "jsonb", '[1,"1",null]', '[1,"1",null]'),
])
@pytest.mark.parametrize("expand_level", [0, 1])
async def test_preview_preserves_declared_scalar_types_over_router_http(
    client, monkeypatch, data_type, wire_type, text, wire_value, expand_level,
):
    """Bug-12586: preview and Execute restore the same declared source key."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from src.api import hierarchies
    from ._hierarchy_preview_harness import (
        entered, get_preview, make_levels, preview_patches,
    )

    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps({
                "columns": ["Parent", "Key"],
                "column_types": {"Parent": data_type, "Key": data_type},
                "rows": [{"Parent": text, "Key": text, "__member_caption": "caption"}],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(hierarchies.settings, "QUERY_ROUTER_URL", f"http://127.0.0.1:{server.server_port}")
    hid = uuid.uuid4()
    patches = preview_patches(
        routed=None, persona=None, levels=make_levels(2), hierarchy_id=hid,
        level_dims=["Parent", "Key"],
    )
    # Keep the actual HTTP bridge; all other patches supply only model metadata.
    patches = [p for p in patches if p.attribute != "_execute_via_router"]
    try:
        with entered(patches):
            response = await get_preview(
                client, hid,
                f"sample_size=10&include_level_counts=false&include_key_path=true&expand_level={expand_level}",
            )
        assert response.status_code == 200, response.text
        member, = response.json()["members"]
        assert member["value"] == wire_value
        assert member["value_type"] == wire_type
        assert "JSON_NULL_MEMBER" not in response.text
        from shared.typed_member_ref import decode_member_source_value, encode_member_key_token

        source_key = decode_member_source_value(text, data_type)
        preview_key = decode_member_source_value(member["value"], member["value_type"])
        assert type(preview_key) is type(source_key)
        assert encode_member_key_token(preview_key) == encode_member_key_token(source_key)
        if expand_level:
            assert member["value_path"] == [wire_value, wire_value]
            assert member["value_path_types"] == [wire_type, wire_type]
            assert member["parent_value"] == wire_value
        assert calls[0]["client_kind"] == "hierarchy_preview"
        assert calls[0]["raw_query"].startswith("SELECT DISTINCT")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
