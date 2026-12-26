"""Named Query relations on the JDBC catalogue (gateway).

``SELECT * FROM @name`` is the Named Query reference shape (invariant 5). The
query-router intercepts it, but the JDBC path reaches the router only after the
gateway resolves a MODEL from the query's tables — and ``@name`` names no model
table. These tests pin the gateway catalogue seam that makes the reference
resolvable:

  * deployed Named Queries are registered as ``@name`` relations carrying the
    owning model id and the snapshot-derived output columns;
  * model resolution keeps the ``@`` namespace for quoted and unquoted
    references;
  * the relation's query_name is the ``@name`` itself, so relation rewriting
    never aliases it away before the router intercepts it.

Test escape: no test exercised the gateway catalogue for a reference shape
that names no model table, so the interceptor was unreachable over JDBC.
Guard: this module. Tier: T1.
"""
from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from shared.middleware.internal_bypass import INTERNAL_BYPASS_HEADER, is_internal_request_header
from src import router_client
from src.jdbc.server import PGWireServer
from src.jdbc import protocol as proto
from src.router_client import build_named_query_relation_columns


def _server(**attrs) -> PGWireServer:
    srv = object.__new__(PGWireServer)
    for key, value in attrs.items():
        setattr(srv, key, value)
    return srv


# ---------------------------------------------------------------------------
# Relation column builder
# ---------------------------------------------------------------------------

def test_named_query_relation_columns_map_output_types() -> None:
    nq = {
        "name": "top_cities",
        "output_columns": [
            {"name": "city_name", "type": "string"},
            {"name": "total", "type": "number"},
            {"name": "flag", "type": "boolean"},
        ],
    }
    cols = build_named_query_relation_columns(nq)
    assert [c["name"] for c in cols] == ["city_name", "total", "flag"]
    assert [c["data_type"] for c in cols] == ["text", "numeric", "bool"]
    assert [c["ordinal_position"] for c in cols] == [1, 2, 3]
    assert cols[0]["kind"] == "dimension"
    assert cols[1]["kind"] == "measure"


def test_named_query_relation_columns_tolerate_star_and_junk() -> None:
    nq = {
        "name": "slice",
        "output_columns": [
            {"name": "*", "type": "string"},
            {"name": "", "type": "string"},
            "not-a-dict",
            None,
        ],
    }
    cols = build_named_query_relation_columns(nq)
    assert [c["name"] for c in cols] == ["*"]
    assert cols[0]["data_type"] == "text"


# ---------------------------------------------------------------------------
# Model resolution of @name references
# ---------------------------------------------------------------------------

def test_resolution_keeps_the_named_query_namespace() -> None:
    srv = _server(
        _table_model_id={
            "modely": "model-1",
            "top_cities": "model-2",
            "@top_cities": "model-1",
        },
        _table_include_hidden={"@top_cities": False},
        _table_persona_id={"@top_cities": None},
        _model_id=None,
    )
    for relation in ('@top_cities', '"@top_cities"', '@"top_cities"'):
        assert srv._resolve_model_id_and_variant(f"SELECT * FROM {relation}") == (
            "model-1", False, None,
        )
    assert srv._resolve_model_id_and_variant("SELECT * FROM top_cities")[0] == "model-2"


def test_resolution_is_case_insensitive_like_other_relations() -> None:
    srv = _server(
        _table_model_id={"@TopCities": "model-9"},
        _table_include_hidden={"@TopCities": True},
        _table_persona_id={"@TopCities": "p-1"},
        _model_id=None,
    )
    model_id, include_hidden, persona_id = srv._resolve_model_id_and_variant(
        "SELECT * FROM @topcities"
    )
    assert model_id == "model-9"
    assert include_hidden is True
    assert persona_id == "p-1"


def test_unknown_reference_falls_back_to_session_model_then_none() -> None:
    srv = _server(
        _table_model_id={"modely": "model-1"},
        _table_include_hidden={},
        _table_persona_id={},
        _model_id="session-model",
        _persona_id=None,
    )
    assert srv._resolve_model_id_and_variant(
        "SELECT * FROM @undeployed_name"
    )[0] == "session-model"

    srv._model_id = None
    assert srv._resolve_model_id_and_variant(
        "SELECT * FROM @undeployed_name"
    )[0] is None


def test_column_type_map_reads_at_keyed_relation() -> None:
    srv = _server(
        _table_columns={
            "@Top_Cities": [{"name": "total", "data_type": "numeric"}],
            "top_cities": [{"name": "total", "data_type": "text"}],
        },
    )
    type_map = srv._column_type_map("SELECT * FROM @top_cities")
    assert type_map.get("total") == "numeric"
    assert srv._column_type_map("SELECT * FROM top_cities") == {"total": "text"}


@pytest.mark.asyncio
async def test_named_query_numeric_types_align_jdbc_describe_and_execute(monkeypatch) -> None:
    """Bug-13094: a post-deploy refresh changes Describe without redeploying."""
    precise = Decimal("123456789012345.678901")
    nq = {
        "output_columns": [
            {"name": "average", "type": "number"},
            {"name": "count", "type": "number"},
            {"name": "amount", "type": "number"},
            {"name": "small_count", "type": "number"},
            {"name": "unproved", "type": "number"},
        ],
    }
    # The deployed snapshot predates the first materialisation.
    assert [col["data_type"] for col in build_named_query_relation_columns(nq)] == [
        "numeric", "numeric", "numeric", "numeric", "numeric",
    ]
    # The router attaches these types from the fresh, generation-validated
    # artifact; the immutable deployed definition above stays pinned.
    nq["artifact_column_types"] = {
        "average": "double precision",
        "count": "bigint",
        "amount": "numeric(24, 6)",
        "small_count": "TINYINT",
    }
    columns = build_named_query_relation_columns(nq)
    assert [col["data_type"] for col in columns] == [
        "float8", "int8", "numeric", "int2", "numeric",
    ]
    srv = PGWireServer()
    srv._table_columns = {"@figures": columns}
    srv._table_model_id = {"@figures": "model-1"}
    srv._jwt_token = "test-token"
    srv._tenant_slug = "test-tenant"

    async def valid_session():
        return None

    async def governed_execute(**_kwargs):
        return {"columns": names, "rows": [{
            "average": 1.25, "count": 7, "amount": str(precise),
            "small_count": 255, "unproved": 2.5,
        }]}

    monkeypatch.setattr(srv, "_revalidate_session", valid_session)
    monkeypatch.setattr("src.jdbc.server.execute_query", governed_execute)
    sql = "SELECT * FROM @figures"
    names = ["average", "count", "amount", "small_count", "unproved"]
    described = await srv._describe_columns_for_client(sql)
    assert [oid for _, oid in described] == [
        proto.OID_FLOAT8, proto.OID_INT8, proto.OID_NUMERIC, proto.OID_INT2,
        proto.OID_NUMERIC,
    ]
    executed_columns, rows, error = await srv._execute_for_extended(sql)
    assert error is None
    assert executed_columns == described
    assert rows == [["1.25", "7", "123456789012345.678901", "255", "2.5"]]
    assert Decimal(rows[0][2]) == precise
    assert proto.row_description(described)[0:1] == b"T"
    assert proto.data_row(rows[0], col_oids=[oid for _, oid in described])[0:1] == b"D"


# ---------------------------------------------------------------------------
# Persona-variant relations beside the model's Named Queries (Bug-9186)
# ---------------------------------------------------------------------------

def _variant_server() -> PGWireServer:
    """A catalogue with a base model, a persona variant and a Named Query."""
    return _server(
        _table_model_id={
            "modely": "model-1",
            "modely_analyst": "model-1",
            "@top_cities": "model-1",
        },
        _table_include_hidden={},
        _table_persona_id={
            "modely": None,
            "modely_analyst": "p-1",
            "@top_cities": None,
        },
        _table_query_name={
            "modely": "modely",
            "modely_analyst": "modely",
            "@top_cities": "@top_cities",
        },
        _model_id=None,
    )


@pytest.mark.parametrize("left,right", [
    ("modely_analyst", "modely_finance"),
    ("modely_finance", "modely_analyst"),
    ("modely", "modely_analyst"),
    ('"@top_cities"', "modely_finance"),
    ("@top_cities", "modely_finance"),
])
@pytest.mark.asyncio
async def test_jdbc_forwards_both_catalogue_personas_to_the_router(monkeypatch, left, right):
    srv = PGWireServer()
    catalogue = _variant_server()
    catalogue._table_model_id["modely_finance"] = "model-1"
    catalogue._table_persona_id["modely_finance"] = "p-2"
    srv._table_model_id = catalogue._table_model_id
    srv._table_persona_id = catalogue._table_persona_id
    srv._jwt_token = "test-token"
    srv._tenant_slug = "test-tenant"
    sql = f"SELECT a.region FROM {left} AS a CROSS JOIN {right} AS b"
    forwarded = []

    def respond(request):
        assert is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER))
        body = json.loads(request.content)
        assert body["raw_query"] == sql
        forwarded.append({
            name: persona for name, (_model, persona, _hidden) in body["jdbc_relation_scopes"].items()
        })
        return httpx.Response(422, json={
            "detail": {"message": "Different persona scopes", "sqlstate": "0A000"},
        })

    client = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(router_client.httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))

    columns, rows, error = await srv._execute_for_extended(sql)
    assert (columns, rows) == (None, None)
    assert error == ("Different persona scopes", "0A000")

    writer = Mock(drain=AsyncMock())
    await srv._handle_user_query(sql, writer)
    assert b"0A000" in writer.write.call_args_list[0].args[0]
    expected_personas = {
        name.strip('"'): catalogue._table_persona_id[name.strip('"')]
        for name in (left, right)
    }
    assert forwarded == [expected_personas, expected_personas]


def test_query_local_cte_does_not_select_a_catalogue_persona():
    srv = _variant_server()
    sql = """
        WITH modely AS (SELECT region FROM modely_analyst)
        SELECT * FROM modely
    """
    assert srv._resolve_model_id_and_variant(sql) == ("model-1", False, "p-1")


@pytest.mark.parametrize("delete_base", [False, True])
@pytest.mark.parametrize("mode", ["simple", "extended"])
async def test_withdrawn_named_query_stays_unavailable_after_redeploy(monkeypatch, delete_base, mode):
    """Bug-16444. A new connection retains the exact meaning of a published name."""
    from test_session_var_capture import _FakeWriter, _backend_messages

    model = {
        "id": "model-1", "slug": "customers", "project_slug": "sales",
        "project_id": "project-1", "deployed_version_id": "v1",
    }
    persona = {"id": "sales-persona", "slug": "sales", "applies_by_default": True}
    monkeypatch.setattr(router_client, "list_all_models_for_tenant", AsyncMock(return_value=[model]))
    monkeypatch.setattr(router_client, "get_model_personas", AsyncMock(return_value=[persona]))
    monkeypatch.setattr(router_client, "get_model_kpis", AsyncMock(return_value=[]))
    monkeypatch.setenv("GATEWAY_JDBC_COLUMN_WARMUP", "false")

    definitions = [
        {"id": "base", "name": "Customers", "output_columns": [{"name": "region"}]},
        {"id": "suffix", "name": "Customers_sales", "output_columns": [{"name": "customer"}]},
    ]
    retired = definitions[0 if delete_base else 1]
    survivor = definitions[1 if delete_base else 0]
    retired_relation = f"@{retired['name']}"
    surviving_relation = f"@{survivor['name']}"
    result_rows = {"@customers": {"region": "north"}, "@customers_sales": {"customer": "alice"}}
    withdrawn = False

    def respond(request):
        internal = is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER))
        if request.url.path == "/api/v1/execute":
            body = json.loads(request.content)
            relation = body["raw_query"].split(" FROM ", 1)[1].strip('"').lower()
            aliases = {name.lower(): target.lower() for name, target in body.get("relation_aliases", {}).items()}
            target = aliases.get(relation, relation)
            if withdrawn and target == retired_relation.lower():
                return httpx.Response(400, json={"detail": f"Unknown Named Query reference {relation}"})
            if target not in result_rows:
                return httpx.Response(400, json={"detail": f"Unknown Named Query reference {relation}"})
            assert body["persona_id"] == persona["id"]
            row = result_rows[target]
            return httpx.Response(200, json={"columns": list(row), "rows": [row]})
        result = {
            "deployed_version_id": model["deployed_version_id"],
            "named_queries": [survivor] if withdrawn else definitions,
        }
        if internal:
            result["withdrawn_named_queries"] = (
                {retired["name"]: retired["id"]} if withdrawn and model["deployed_version_id"] == "v1" else {}
            )
        return httpx.Response(200, json=result)

    transport = httpx.MockTransport(respond)
    test_client = httpx.AsyncClient
    monkeypatch.setattr(router_client.httpx, "AsyncClient", lambda **kw: test_client(transport=transport, **kw))

    async def execute(server, relation, row):
        sql = f'SELECT * FROM "{relation}"'
        if mode == "extended":
            _, rows, error = await server._execute_for_extended(sql)
            if row is None:
                assert rows is None and error and "Unknown Named Query reference" in error[0]
            else:
                assert error is None and rows == [list(row.values())]
        else:
            writer = _FakeWriter()
            await server._handle_user_query(sql, writer)
            messages = _backend_messages(writer)
            if row is None:
                assert [kind for kind, _ in messages] == ["E", "Z"]
                assert b"Unknown Named Query reference" in messages[0][1]
            else:
                data = [payload for kind, payload in messages if kind == "D"]
                assert len(data) == 1 and next(iter(row.values())).encode() in data[0]

    for phase in ("published", "withdrawn", "redeployed"):
        withdrawn = phase != "published"
        if phase == "redeployed":
            model["deployed_version_id"] = "v2"
        server = PGWireServer()
        server._model_id = model["id"]
        server._jwt_token = "jwt"
        server._tenant_slug = "acme"
        monkeypatch.setattr(server, "_revalidate_session", AsyncMock())
        assert await server._load_metadata(Mock())
        try:
            assert {name for name in server._model_names if name.startswith("@")} == (
                {surviving_relation} if withdrawn else {surviving_relation, retired_relation}
            )
            await execute(server, retired_relation, None if withdrawn else result_rows[retired_relation.lower()])
            await execute(server, surviving_relation, result_rows[surviving_relation.lower()])
        finally:
            server._catalogue.close()
