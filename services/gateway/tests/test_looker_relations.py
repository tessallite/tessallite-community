"""Table-grained JDBC relation contract required by generated LookML."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.jdbc.server import PGWireServer  # noqa: E402
from src.jdbc.catalogue import CatalogueDB  # noqa: E402
from src.router_client import QueryRouterError, execute_query, fetch_model_metadata  # noqa: E402


@pytest.mark.asyncio
@pytest.mark.parametrize("join_hidden", [False, True])
async def test_fetch_model_metadata_adds_table_scoped_looker_relations(monkeypatch, join_hidden) -> None:
    async def models(*_args, **_kwargs):
        return [{
            "id": "m1", "project_id": "p1", "slug": "7modelx", "description": "Model X",
            "looker_catalogue_allowed": True,
        }]

    async def dimensions(*_args, **_kwargs):
        return [
            {"id": "d1", "name": "payment_id", "source_column_id": "c1", "is_hidden": True},
            {"id": "d2", "name": "payment_status", "source_column_id": "c2"},
            {"id": "d3", "name": "account_type_code", "source_column_id": "c3"},
        ]

    async def measures(*_args, **_kwargs):
        return [{"id": "me1", "name": "amount", "source_column_id": "c4", "default_agg": "sum"}]

    async def personas(*_args, **_kwargs):
        return []

    async def snapshot(*_args, **_kwargs):
        return {
            "tables": [
                {"id": "t1", "alias": "payment_transaction", "table_type": "fact", "row_count_estimate": 2500},
                {"id": "t2", "alias": "8dim_account_type", "table_type": "dimension", "row_count_estimate": 12,
                 "source_id": "source"},
            ],
            "data_sources": [
                {"id": "source", "source_type": "snowflake"},
            ],
            "columns": [
                {"id": "c1", "model_table_id": "t1", "is_primary_key": True},
                {"id": "c2", "model_table_id": "t1"},
                {"id": "c3", "model_table_id": "t2", "is_primary_key": True, "is_nullable": False, "data_type": "INTEGER",
                 "is_hidden": join_hidden, "hidden_reason": "join" if join_hidden else None},
                {"id": "c4", "model_table_id": "t1"},
            ],
            "joins": [
                {
                    "left_table_id": "t2",
                    "right_table_id": "t1",
                    "left_column_id": "c3",
                    "right_column_id": "c2",
                }
            ],
        }

    import src.router_client as client

    monkeypatch.setattr(client, "list_all_models_for_tenant", models)
    monkeypatch.setattr(client, "get_model_dimensions", dimensions)
    monkeypatch.setattr(client, "get_model_measures", measures)
    monkeypatch.setattr(client, "get_model_personas", personas)
    monkeypatch.setattr(client, "get_model_snapshot", snapshot)
    async def surface(*_a, **_kw):
        return {"dimensions": {"d1", "d2"} | (set() if join_hidden else {"d3"}),
                "measures": {"me1"}, "hierarchies": set()}
    monkeypatch.setattr(client, "get_model_field_surface", surface)
    monkeypatch.setattr(client.settings, "LOOKER_GATEWAY_ENABLED", True)
    # Bug-9898 / audit row A42: the generated-relation surface is persona-blind,
    # so owner decision 4.5(b) requires it to run on a PRIVILEGED, documented
    # connection. This contract test is about the relation SHAPE; give it that
    # connection. The suite's field-list stub keeps every field; hidden fields
    # are left out by the router's list (Bug-11730, tested in
    # test_bug9898_looker_relations_privileged_only.py).
    monkeypatch.setattr(client, "get_model_kpis", personas)

    (
        names,
        columns,
        model_ids,
        _descriptions,
        _trust,
        _personas,
        include_hidden,
        query_names,
        foreign_keys,
        row_estimates,
        looker_relations,
        _project_slugs,
    ) = await fetch_model_metadata(None, "tenant", "token")

    fact_relation = "field_7modelx__payment_transaction"
    dimension_relation = "field_7modelx__field_8dim_account_type"
    assert fact_relation in names
    assert dimension_relation in names
    assert [item["name"] for item in columns[fact_relation]] == [
        "payment_id",
        "payment_status",
        "amount",
    ]
    assert [item["name"] for item in columns[dimension_relation]] == [
        "account_type_code",
    ]
    assert columns[fact_relation][0]["is_primary_key"] is True
    assert columns[dimension_relation][0]["is_primary_key"] is True
    assert columns[dimension_relation][0]["data_type"] == "numeric(38,0)"
    if join_hidden:
        assert "account_type_code" not in {column["name"] for column in columns["7modelx"]}
        assert columns[dimension_relation][0]["is_hidden"] is True
    else:
        base_key = next(column for column in columns["7modelx"] if column["name"] == "account_type_code")
        assert base_key["is_primary_key"] is True
        assert base_key["is_nullable"] is False
    assert model_ids[fact_relation] == "m1"
    assert include_hidden[fact_relation] is False  # Bug-11708
    assert query_names[fact_relation] == "7modelx"
    assert row_estimates["7modelx"] == 2500
    assert row_estimates[fact_relation] == 2500
    assert row_estimates[dimension_relation] == 12
    assert foreign_keys[fact_relation] == [
        {
            "column_name": "payment_status",
            "foreign_table_name": dimension_relation,
            "foreign_column_name": "account_type_code",
        }
    ]
    # Bug-11776: an auto-hidden primary key still forms a real catalogue FK,
    # including conkey/confkey positions used for Looker's aggregate SQL.
    catalogue = CatalogueDB(model_names=names, table_columns=columns,
                            table_foreign_keys=foreign_keys)
    result = catalogue.execute("SELECT contype FROM pg_constraint WHERE contype = 'f'")
    assert result is not None and len(result[1]) == 1
    assert looker_relations == {fact_relation, dimension_relation}

    monkeypatch.setattr(client.settings, "LOOKER_GATEWAY_ENABLED", False)
    disabled = await fetch_model_metadata(None, "tenant", "token")
    assert fact_relation not in disabled[0]
    assert disabled[-2] == {fact_relation, dimension_relation}


def test_generated_relation_resolves_catalogue_context() -> None:
    server = PGWireServer()
    server._model_id = "m1"
    server._table_model_id = {
        "modelx__payment_transaction": "m1",
        "modelx__dim_account_type": "m1",
    }
    server._table_persona_id = {
        "modelx__payment_transaction": None,
        "modelx__dim_account_type": None,
    }
    server._table_include_hidden = {"modelx__payment_transaction": True}
    server._table_query_name = {
        "modelx__payment_transaction": "modelx",
        "modelx__dim_account_type": "modelx",
    }

    sql = (
        'SELECT f.payment_id FROM public."modelx__payment_transaction" AS f '
        'JOIN public."modelx__dim_account_type" AS d '
        "ON f.account_type = d.account_type_code "
        "WHERE f.source_name = 'modelx__payment_transaction'"
    )
    assert server._resolve_model_id_and_variant(sql) == ("m1", True, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("query,message,sqlstate", [
    ("SELECT ROW_NUMBER() OVER () FROM modelx", "window unsupported", "0A000"),
    ("SELECT missing_field FROM modelx", "Unknown column: 'missing_field'", "42703"),
], ids=["unsupported-feature", "undefined-column"])
async def test_gateway_preserves_feature_not_supported_sqlstate(monkeypatch, query, message, sqlstate) -> None:
    server = PGWireServer()
    server._jwt_token = "token"
    server._tenant_slug = "tenant"
    server._table_model_id = {"modelx": "m1"}
    server._table_include_hidden = {"modelx": False}
    server._table_persona_id = {"modelx": None}
    server._table_query_name = {}

    async def reject(*_args, **_kwargs):
        raise QueryRouterError(message, 422, sqlstate=sqlstate)

    class Writer:
        def __init__(self) -> None:
            self.payload = b""

        def write(self, payload: bytes) -> None:
            self.payload += payload

        async def drain(self) -> None:
            pass

    monkeypatch.setattr("src.jdbc.server.execute_query", reject)
    writer = Writer()
    await server._handle_user_query(query, writer)

    assert b"C" + sqlstate.encode() + b"\x00" in writer.payload
    assert b"M" + message.encode() + b"\x00" in writer.payload


@pytest.mark.asyncio
async def test_generated_relation_plaintext_query_is_rejected_before_forwarding(monkeypatch) -> None:
    monkeypatch.setattr("src.jdbc.server.settings.LOOKER_GATEWAY_ENABLED", True)
    server = PGWireServer()
    server._jwt_token = "token"
    server._tenant_slug = "tenant"
    server._table_model_id = {"modelx__payment_transaction": "m1"}
    server._table_include_hidden = {"modelx__payment_transaction": True}
    server._table_persona_id = {"modelx__payment_transaction": None}
    server._table_query_name = {"modelx__payment_transaction": "modelx"}
    server._looker_relations = {"modelx__payment_transaction"}

    async def should_not_forward(*_args, **_kwargs):
        raise AssertionError("plaintext Looker query must not be forwarded")

    class Writer:
        def __init__(self) -> None:
            self.payload = b""

        def write(self, payload: bytes) -> None:
            self.payload += payload

        async def drain(self) -> None:
            pass

    monkeypatch.setattr("src.jdbc.server.execute_query", should_not_forward)
    writer = Writer()
    await server._handle_user_query(
        "SELECT payment_id FROM public.modelx__payment_transaction",
        writer,
    )

    assert b"C08004\x00" in writer.payload
    assert b"require TLS" in writer.payload


@pytest.mark.asyncio
async def test_disabled_looker_relation_is_rejected_even_with_model_id(monkeypatch) -> None:
    monkeypatch.setattr("src.jdbc.server.settings.LOOKER_GATEWAY_ENABLED", False)
    server = PGWireServer()
    server._tls_active = True
    server._jwt_token = "token"
    server._tenant_slug = "tenant"
    server._model_id = "m1"
    server._table_query_name = {"modelx": "modelx"}

    async def should_not_forward(*_args, **_kwargs):
        raise AssertionError("disabled Looker query must not be forwarded")

    class Writer:
        def __init__(self) -> None:
            self.payload = b""

        def write(self, payload: bytes) -> None:
            self.payload += payload

        async def drain(self) -> None:
            pass

    monkeypatch.setattr("src.jdbc.server.execute_query", should_not_forward)
    writer = Writer()
    await server._handle_user_query(
        "SELECT payment_id FROM public.modelx__payment_transaction",
        writer,
    )

    assert b"C0A000\x00" in writer.payload
    assert b"disabled" in writer.payload


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [
    {"message": "window unsupported", "error_type": "feature_not_supported", "sqlstate": "0A000"},
    {"message": "Unknown column: 'missing_field'", "sqlstate": "42703"},
], ids=["unsupported-feature", "undefined-column"])
async def test_router_client_reads_feature_sqlstate_envelope(monkeypatch, detail) -> None:
    import httpx

    client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(422, json={"detail": detail}),
    )
    monkeypatch.setattr(
        "src.router_client.httpx.AsyncClient", lambda **kwargs: client(transport=transport, **kwargs),
    )
    with pytest.raises(QueryRouterError) as exc:
        await execute_query("m1", "SELECT 1", "tenant", "token")

    assert exc.value.detail == detail["message"]
    assert exc.value.sqlstate == detail["sqlstate"]


@pytest.mark.asyncio
@pytest.mark.parametrize("query,message,sqlstate", [
    ("SELECT ROW_NUMBER() OVER () FROM modelx", "window unsupported", "0A000"),
    ("SELECT missing_field FROM modelx", "Unknown column: 'missing_field'", "42703"),
], ids=["unsupported-feature", "undefined-column"])
async def test_extended_query_preserves_feature_not_supported_sqlstate(monkeypatch, query, message, sqlstate) -> None:
    server = PGWireServer()
    server._jwt_token = "token"
    server._tenant_slug = "tenant"
    server._table_model_id = {"modelx": "m1"}
    server._table_include_hidden = {"modelx": False}
    server._table_persona_id = {"modelx": None}
    server._table_query_name = {}

    async def reject(*_args, **_kwargs):
        raise QueryRouterError(message, 422, sqlstate=sqlstate)

    monkeypatch.setattr("src.jdbc.server.execute_query", reject)
    _columns, _rows, error = await server._execute_for_extended(query)
    assert error == (message, sqlstate)


@pytest.mark.asyncio
async def test_gateway_forwards_declared_looker_client_kind(monkeypatch) -> None:
    monkeypatch.setattr("src.jdbc.server.settings.LOOKER_GATEWAY_ENABLED", True)
    server = PGWireServer()
    server._tls_active = True
    server._client_kind = "looker_cloud"
    server._jwt_token = "token"
    server._tenant_slug = "tenant"
    server._table_model_id = {"modelx": "m1"}
    server._table_include_hidden = {"modelx": False}
    server._table_persona_id = {"modelx": None}
    server._table_query_name = {}
    captured = {}

    async def capture(*_args, **kwargs):
        captured.update(kwargs)
        return {"columns": [], "rows": []}

    monkeypatch.setattr("src.jdbc.server.execute_query", capture)
    _columns, _rows, error = await server._execute_for_extended("SELECT payment_id FROM modelx")

    assert error is None
    assert captured["client_kind"] == "looker_cloud"


@pytest.mark.parametrize("mode", ["simple", "extended"])
@pytest.mark.parametrize("owner_refuses", [False, True])
@pytest.mark.parametrize(
    "sql",
    [
        'WITH base AS (SELECT f.payment_id FROM public."modelx__payment_transaction" f '
        'JOIN public."modelx__dim_account_type" d ON f.account_type = d.account_type_code) '
        'SELECT payment_id FROM base',
        'SELECT ROW_NUMBER() OVER (ORDER BY f.payment_id) AS payment_id '
        'FROM public."modelx__payment_transaction" f '
        'JOIN public."modelx__dim_account_type" d ON f.account_type = d.account_type_code',
        'SELECT payment_id FROM (SELECT f.payment_id FROM public."modelx__payment_transaction" f '
        'JOIN public."modelx__dim_account_type" d ON f.account_type = d.account_type_code) base',
    ],
)
@pytest.mark.asyncio
async def test_complex_generated_relation_reaches_its_owner(monkeypatch, sql, mode, owner_refuses) -> None:
    """Bug-11743: the whole question reaches the owner on either wire path."""
    import json
    import httpx
    from unittest.mock import AsyncMock
    from test_session_var_capture import _FakeWriter, _backend_messages

    server = PGWireServer()
    server._tls_active = True
    server._jwt_token = "token"
    server._tenant_slug = "tenant"
    server._table_model_id = {
        "modelx__payment_transaction": "m1",
        "modelx__dim_account_type": "m1",
    }
    server._table_include_hidden = {"modelx__payment_transaction": True}
    server._table_persona_id = {"modelx__payment_transaction": None}
    server._table_query_name = {
        "modelx__payment_transaction": "modelx",
        "modelx__dim_account_type": "modelx",
    }
    monkeypatch.setattr(server, "_revalidate_session", AsyncMock())
    calls = []
    message = "Owner does not support this bound shape"

    def owner(request):
        calls.append(json.loads(request.content))
        if owner_refuses:
            return httpx.Response(422, json={"detail": {"message": message, "sqlstate": "0A000"}})
        return httpx.Response(200, json={
            "columns": [{"name": "payment_id", "data_type": "bigint"}], "rows": [[17]],
        })

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(owner), **kw))
    if mode == "extended":
        columns, rows, error = await server._execute_for_extended(sql)
        if owner_refuses:
            assert error == (message, "0A000")
        else:
            assert error is None
            assert [name for name, _ in columns] == ["payment_id"]
            assert rows == [["17"]]
    else:
        writer = _FakeWriter()
        await server._handle_user_query(sql, writer)
        messages = _backend_messages(writer)
        if owner_refuses:
            assert [kind for kind, _ in messages] == ["E", "Z"]
            assert message.encode() in messages[0][1]
            assert b"C0A000\x00" in messages[0][1]
        else:
            assert [kind for kind, _ in messages] == ["T", "D", "C", "Z"]
            assert messages[1][1] == b"\x00\x01\x00\x00\x00\x0217"
    assert len(calls) == 1
    assert calls[0]["raw_query"] == sql
    assert calls[0]["model_id"] == "m1"
    assert calls[0]["relation_aliases"] == server._table_query_name


def test_declared_keys_are_exposed_to_looker_catalog_probes() -> None:
    names = ["modelx__payment_transaction", "modelx__dim_account_type"]
    columns = {
        "modelx__payment_transaction": [
            {"name": "payment_id", "is_primary_key": True},
            {"name": "account_type", "is_primary_key": False},
            {"name": "amount", "is_primary_key": False},
        ],
        "modelx__dim_account_type": [
            {"name": "account_type_code", "is_primary_key": True},
        ],
    }
    foreign_keys = {
        "modelx__payment_transaction": [
            {
                "column_name": "account_type",
                "foreign_table_name": "modelx__dim_account_type",
                "foreign_column_name": "account_type_code",
            }
        ]
    }
    cat = CatalogueDB(
        model_names=names,
        table_columns=columns,
        table_foreign_keys=foreign_keys,
    )

    # key_column_usage — PG-standard 9-column layout (Bug-5552/5553
    # standardisation for Npgsql): primary keys, then, as in PostgreSQL, each
    # foreign key's column (Bug-12842: Power BI's navigator reads it here).
    result = cat.execute(
        "SELECT constraint_name, table_name, column_name, ordinal_position "
        "FROM information_schema.key_column_usage"
    )
    assert result is not None
    _, rows = result
    assert [list(row) for row in rows] == [
        ["modelx__payment_transaction_pkey", "modelx__payment_transaction", "payment_id", "1"],
        ["modelx__dim_account_type_pkey", "modelx__dim_account_type", "account_type_code", "1"],
        ["modelx__payment_transaction_fkey_1", "modelx__payment_transaction", "account_type", "1"],
    ]

    # pg_index (Bug-10539: SELECT * returns PostgreSQL 15's column layout,
    # so rows are read by column name, not by the hand layout's positions)
    result = cat.execute("SELECT * FROM pg_catalog.pg_index")
    assert result is not None
    index_columns, index_rows = result
    index_names = [name for name, _oid in index_columns]
    assert len(index_rows) == 2
    assert all(row[index_names.index("indisunique")] == "t" for row in index_rows)
    assert all(row[index_names.index("indisprimary")] == "t" for row in index_rows)

    # pg_constraint (conkey / confkey in PostgreSQL's int2[] text form)
    result = cat.execute("SELECT * FROM pg_constraint")
    assert result is not None
    constraint_columns, constraint_rows = result
    names = [name for name, _oid in constraint_columns]
    assert [row[names.index("contype")] for row in constraint_rows] == ["p", "p", "f"]
    fk = constraint_rows[-1]
    assert [fk[names.index(c)] for c in ("conrelid", "conkey", "confrelid", "confkey")] == [
        "16384", "{2}", "16385", "{1}",
    ]

    # referential_constraints — PG-standard layout: the FK links to the
    # referenced table's UNIQUE constraint name, not to inline column names.
    result = cat.execute(
        "SELECT constraint_name, unique_constraint_name, match_option, "
        "update_rule, delete_rule "
        "FROM information_schema.referential_constraints"
    )
    assert result is not None
    _, foreign_rows = result
    assert [list(row) for row in foreign_rows] == [
        [
            "modelx__payment_transaction_fkey_1",
            "modelx__dim_account_type_pkey",
            "NONE",
            "NO ACTION",
            "NO ACTION",
        ]
    ]

    cat.close()

    # Disabled Looker relations → empty
    cat_disabled = CatalogueDB(
        model_names=names,
        table_columns=columns,
        looker_enabled=False,
        looker_relations=set(names),
    )
    result = cat_disabled.execute("SELECT * FROM pg_index")
    assert result is not None
    _, hidden_rows = result
    assert hidden_rows == []
    cat_disabled.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("enabled,sqlstate", [(False, "0A000"), (True, "08004")])
async def test_a_refused_adapter_statement_does_not_change_the_connection(
    monkeypatch, extended, enabled, sqlstate,
):
    from test_jdbc_protocol_fidelity_h14 import (
        _backend_frames, _bind_payload, _make_server, _parse_payload, _run_loop,
    )

    calls = []
    server = _make_server(monkeypatch, calls, ["region"], [["EMEA"]])
    server._looker_relations = {"modelx__detail"}
    server._table_model_id["modelx__detail"] = "m1"
    adapter_sql = "SELECT region FROM modelx__detail"
    ordinary_sql = "SELECT region FROM modelx"
    monkeypatch.setattr("src.jdbc.server.settings.LOOKER_GATEWAY_ENABLED", enabled)
    if extended:
        messages = [
            frame
            for sql in (adapter_sql, ordinary_sql)
            for frame in (("P", _parse_payload(sql)), ("B", _bind_payload([])),
                          ("E", b"\x00\x00\x00\x00\x00"), ("S", b""))
        ]
    else:
        messages = [("Q", sql.encode() + b"\x00") for sql in (adapter_sql, ordinary_sql)]

    writer = await _run_loop(server, messages)
    frames = _backend_frames(writer.payload)
    errors = [body for kind, body in frames if kind == "E"]
    assert len(errors) == 1 and f"C{sqlstate}\x00".encode() in errors[0]
    assert [body for kind, body in frames if kind == "D"] == [b"\x00\x01\x00\x00\x00\x04EMEA"]
    assert calls == [ordinary_sql]
