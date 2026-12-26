"""Bug-10602: explicitly hidden fields are never advertised to a client.

Owner decision 2026-10-01 (verbatim): "hide explicitly hidden fields from excel
and ALL other channls (xmla/jdbc/..)". The router's governed field surface owns
the hidden rule; a channel only chooses which view it asks for. A persona-less
XMLA caller used to ask for the hidden-inclusive view, so Excel listed hidden
objects. Only the built-in Technical persona may query explicitly hidden
fields. Auto-hidden join keys remain queryable; Execute keeps translation
metadata and delegates requested-field authorization to the router.

Test escape: the lane-15 test asserted the persona-less hidden mode as
expected behaviour. Guard: this module. Tier: T2.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from src import router_client
from src.dax import xmla_server
from src.dax.member_uname import parse_member_uname


_MEASURES = [
    {"id": "m-visible", "name": "revenue", "default_agg": "sum"},
    {"id": "m-hidden", "name": "cost_key", "default_agg": "sum", "is_hidden": True},
]


def _router_surface(calls: list[str | None]):
    """Return the router verdict for the requested persona."""

    async def surface(*_args, persona_id, **_kwargs):
        calls.append(persona_id)
        ids = {"m-visible"} | ({"m-hidden"} if persona_id == "technical" else set())
        return {"measures": ids, "dimensions": set(), "hierarchies": set()}

    return surface


def _wire_discover(monkeypatch, persona, calls):
    async def resolve(*_args, **_kwargs):
        return "model", "project", persona, "version"

    async def metadata(*_args, **_kwargs):
        return [dict(m) for m in _MEASURES], [], []

    async def no_kpis(*_args, **_kwargs):
        return []

    async def models(*_args, **_kwargs):
        return [{"id": "model", "project_id": "project", "project_slug": "project", "slug": "modely", "trust_meta": {}}]

    async def freshness(*_args, **_kwargs):
        return {"model_id": "model", "model_slug": "modely", "project_slug": "project", "status": "active",
                "deployed_version_id": "version", "deploy_epoch": 1,
                "persona_slug": persona["slug"] if persona else None,
                "kpi_fingerprint": "current"}

    monkeypatch.setattr(xmla_server, "_resolve_model_id", resolve)
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", metadata)
    monkeypatch.setattr(xmla_server, "get_model_field_surface", _router_surface(calls))
    monkeypatch.setattr(xmla_server, "get_model_kpis", no_kpis)
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)


_DISCOVER_MEASURES = '''<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
<soap:Body><Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
<RequestType>MDSCHEMA_MEASURES</RequestType>
<Restrictions><RestrictionList/></Restrictions>
<Properties><PropertyList><Catalog>modely</Catalog></PropertyList></Properties>
</Discover></soap:Body></soap:Envelope>'''


async def _discovered_measure_names(monkeypatch, persona) -> tuple[list[str], list[str | None]]:
    calls: list[str | None] = []
    _wire_discover(monkeypatch, persona, calls)
    root = ET.fromstring(_DISCOVER_MEASURES)
    response = await xmla_server._handle_discover(
        xmla_server._find_method(root), tenant_slug="tenant", jwt_token="jwt",
    )
    body = ET.fromstring(response.body)
    names = [
        child.text
        for row in body.iter() if row.tag.endswith("}row")
        for child in row if child.tag.endswith("}MEASURE_NAME")
    ]
    return names, calls


@pytest.mark.asyncio
async def test_persona_less_excel_catalogue_does_not_list_a_hidden_measure(monkeypatch):
    names, calls = await _discovered_measure_names(monkeypatch, None)

    assert "revenue" in names
    assert "cost_key" not in names
    assert calls == [None]


@pytest.mark.asyncio
async def test_technical_persona_still_lists_hidden_measures(monkeypatch):
    """The technical view is the documented, persona-granted exception."""
    names, calls = await _discovered_measure_names(
        monkeypatch,
        {"id": "technical", "slug": "technical", "includes_hidden_columns": True},
    )

    assert "cost_key" in names
    assert calls == ["technical"]


@pytest.mark.asyncio
async def test_persona_less_dmv_asks_for_the_business_view(monkeypatch):
    calls: list[str | None] = []
    _wire_discover(monkeypatch, None, calls)

    await xmla_server._handle_tmschema_dmv(
        "SELECT * FROM $SYSTEM.TMSCHEMA_MEASURES", "modely", "tenant", "jwt", "s1",
    )

    assert calls == [None]


@pytest.mark.parametrize("language,dimension,data_type,namespace,keys", [
    ("mdx", "CustomerCode", "varchar", "Dimensions", ["A", "B"]),
    ("mdx", "OrderDate", "date", "Time", ["2026-01-01", "2026-01-02"]),
    ("dax", "CustomerCode", "varchar", None, ["A", "B"]),
])
@pytest.mark.parametrize("measure,denied", [
    ("revenue", None), ("cost_key", None), ("cost_key", "measure"), ("revenue", "dimension"),
])
@pytest.mark.asyncio
async def test_execute_keeps_join_keys_omitted_from_the_catalogue(
    monkeypatch, language, dimension, data_type, namespace, keys, measure, denied,
):
    import sqlglot

    calls: list[str | None] = []
    _wire_discover(monkeypatch, None, calls)
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", AsyncMock(return_value="modely"))
    hierarchies = [{
        "id": "customer-hierarchy", "name": dimension,
        "levels": [{"name": "Code", "ordinal": 0, "key_attribute_id": "code-column"}],
    }] if language == "mdx" and dimension == "CustomerCode" else []
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached",
                        AsyncMock(return_value=([_MEASURES[0]], [], hierarchies)))

    async def bind(_model, statements, _token, **_scope):
        fields = {}
        if denied != "dimension":
            fields[dimension.casefold()] = {
                "kind": "dimension", "name": dimension, "data_type": data_type,
                "is_time_dim": data_type == "date",
            }
        if denied != "measure":
            fields["cost_key"] = {
                "kind": "measure", "name": "cost_key", "data_type": "bigint", "default_agg": "sum",
            }
        requested = [sqlglot.parse_one(sql, read="postgres").named_selects[0] for sql in statements]
        assert set(requested) == {dimension.casefold()} | ({"cost_key"} if measure == "cost_key" else set())
        return [fields[name] for name in requested if name in fields]

    monkeypatch.setattr(xmla_server, "bound_join_key_fields", bind)

    async def answer(**kwargs):
        tree = sqlglot.parse_one(kwargs["sql"], read="postgres")
        refused_name = {"dimension": dimension, "measure": measure}.get(denied)
        if refused_name and any(col.name.casefold() == refused_name.casefold()
                                for col in tree.find_all(sqlglot.exp.Column)):
            raise router_client.QueryRouterError("Requested field is unavailable", 422)
        assert [node.name for node in tree.args["group"].expressions] == [dimension]
        columns = tree.named_selects
        label = columns[-1]
        assert columns[0] == dimension
        assert any(node.name == measure for node in tree.expressions[-1].find_all(sqlglot.exp.Column))
        return {
            "columns": columns,
            "rows": [{dimension: key, label: value} for key, value in zip(keys, (10, 20))],
            "column_types": {dimension: data_type},
        }

    execute = AsyncMock(side_effect=answer)
    monkeypatch.setattr(xmla_server, "execute_query", execute)
    if language == "mdx":
        statement = (f'SELECT {{[Measures].[{measure}]}} ON 0, '
                     f'NON EMPTY [{namespace}].[{dimension}].Members ON 1 FROM [modely]')
    else:
        statement = f'EVALUATE SUMMARIZECOLUMNS(modely[{dimension}], "Amount", [{measure}])'
    app_name = "Excel" if language == "mdx" else "Microsoft Power BI Desktop"
    method = ET.fromstring(
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
        + statement + '</Statement></Command><Properties><PropertyList><Catalog>modely</Catalog>'
        f'<SspropInitAppName>{app_name}</SspropInitAppName></PropertyList></Properties></Execute>')
    response = await xmla_server._handle_execute(method, tenant_slug="tenant", jwt_token="jwt")

    assert response.status_code == 200
    root = ET.fromstring(response.body)
    fault = root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault")
    if denied:
        assert fault is not None
        if language == "dax":
            assert not execute.await_count
        for call in execute.await_args_list:
            query = sqlglot.parse_one(call.kwargs["sql"], read="postgres")
            refused_name = dimension if denied == "dimension" else measure
            assert refused_name.casefold() in {c.name.casefold() for c in query.find_all(sqlglot.exp.Column)}
        return
    assert fault is None
    if language == "dax":
        rows = root.findall(".//{urn:schemas-microsoft-com:xml-analysis:rowset}row")
        assert [(row[0].text, float(row[1].text)) for row in rows] == [("A", 10), ("B", 20)]
        return
    ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    assert [float(v.text) for v in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == [10, 20]
    members = [parse_member_uname(v.text) for v in root.findall(f".//{ns}UName") if v.text]
    hierarchy = f"[{namespace}].[{dimension}]"
    assert [str(path[-1]) for group, _, _, path in members if group == hierarchy and path] == keys


@pytest.mark.parametrize("field_access", ["join_key", "catalogued", "withheld"])
@pytest.mark.asyncio
async def test_execute_keeps_flat_and_hierarchy_grains_for_the_same_name(monkeypatch, field_access):
    import sqlglot

    _wire_discover(monkeypatch, {"id": "persona", "slug": "sales"}, [])
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", AsyncMock(return_value="modely"))
    hierarchies = [{
        "id": "customer-hierarchy", "name": "CustomerCode", "levels": [
            {"name": "Region", "ordinal": 0, "key_attribute_id": "region-column"},
            {"name": "Territory", "ordinal": 1, "key_attribute_id": "territory-column"},
        ],
    }, {
        "id": "supplier-hierarchy", "name": "Suppliers",
        "levels": [{"name": "Region", "ordinal": 0, "key_attribute_id": "supplier-column"}],
    }]
    flat = {"kind": "dimension", "name": "CustomerCode", "data_type": "text"}
    dimensions = [flat] if field_access == "catalogued" else []
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached",
                        AsyncMock(return_value=([_MEASURES[0]], dimensions, hierarchies)))

    async def bind(model_id, statements, token, *, persona_id, deployed_version_id):
        assert (model_id, token, persona_id, deployed_version_id) == ("model", "jwt", "persona", "version")
        assert [sqlglot.parse_one(sql, read="postgres").named_selects for sql in statements] == [["customercode"]]
        return [flat] if field_access == "join_key" else []

    async def answer(**kwargs):
        tree = sqlglot.parse_one(kwargs["sql"], read="postgres")
        grain = {node.name for node in tree.args["group"].expressions}
        columns = tree.named_selects
        if tree.find(sqlglot.exp.Sum) and grain == {"CustomerCode.Region"}:
            rows = [{"CustomerCode.Region": "West", columns[-1]: 30}]
        elif tree.find(sqlglot.exp.Sum):
            assert grain == {"CustomerCode", "CustomerCode.Region"}
            rows = [
                {"CustomerCode": code, "CustomerCode.Region": "West", columns[-1]: amount}
                for code, amount in (("A", 10), ("B", 20))
            ]
        elif grain == {"CustomerCode"}:
            rows = [{"CustomerCode": code} for code in ("A", "B")]
        else:
            assert grain == {"CustomerCode.Region"}
            rows = [{"CustomerCode.Region": "West"}]
        return {
            "columns": columns, "rows": rows, "truncated": False,
            "executed_deployed_version_id": "version", "executed_deploy_epoch": 1,
        }

    execute = AsyncMock(side_effect=answer)
    monkeypatch.setattr(xmla_server, "bound_join_key_fields", bind)
    monkeypatch.setattr(xmla_server, "execute_query", execute)
    method = ET.fromstring(
        '<Execute><Command><Statement>SELECT {[Measures].[revenue]} ON 0, '
        'NON EMPTY CrossJoin([dimensions].[customercode].Members, '
        '[Hierarchies].[CustomerCode].[Region].Members) ON 1 FROM [modely]'
        '</Statement></Command><Properties><PropertyList><Catalog>modely</Catalog>'
        '<SspropInitAppName>Excel</SspropInitAppName></PropertyList></Properties></Execute>'
    )
    response = await xmla_server._handle_execute(method, tenant_slug="tenant", jwt_token="jwt")
    root = ET.fromstring(response.body)
    fault = root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault")
    if field_access == "withheld":
        assert fault is not None
        assert "unavailable" in response.body.decode()
        execute.assert_not_awaited()
        return

    assert fault is None, response.body.decode()
    ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    tuples = root.findall(f".//{ns}Axis[@name='Axis1']/{ns}Tuples/{ns}Tuple")
    members = [
        [(group, path[-1]) for group, _, _, path in (
            parse_member_uname(member.findtext(f"{ns}UName")) for member in row
        )]
        for row in tuples
    ]
    assert members == [
        [("[Dimensions].[CustomerCode]", code), ("[Hierarchies].[CustomerCode]", "West")]
        for code in ("A", "B")
    ]
    assert [float(v.text) for v in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == [10, 20]
    if field_access == "catalogued":
        method.find("./Command/Statement").text = (
            "SELECT {[Measures].[revenue]} ON 0, "
            "[Hierarchies].[CustomerCode].[Region].Members ON 1 FROM [modely]"
        )
        response = await xmla_server._handle_execute(method, tenant_slug="tenant", jwt_token="jwt")
        root = ET.fromstring(response.body)
        assert root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is None, response.body.decode()
        member, = root.findall(f".//{ns}Axis[@name='Axis1']//{ns}UName")
        assert parse_member_uname(member.text)[0] == "[Hierarchies].[CustomerCode]"
        assert [float(v.text) for v in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == [30]


@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.asyncio
async def test_execute_binds_the_join_key_introduced_by_a_saved_set(monkeypatch, allowed):
    import sqlglot

    _wire_discover(monkeypatch, {"id": "persona", "slug": "sales"}, [])
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", AsyncMock(return_value="modely"))
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached",
                        AsyncMock(return_value=([_MEASURES[0]], [], [])))
    monkeypatch.setattr(xmla_server, "get_model_named_sets", AsyncMock(return_value=[{
        "name": "Customers", "expression": "[Dimensions].[CustomerCode].Members",
        "persona_visible": True,
    }]))

    async def bind(_model, statements, token, *, persona_id, deployed_version_id):
        assert (token, persona_id, deployed_version_id) == ("jwt", "persona", "version")
        return [
            {"kind": "dimension", "name": "CustomerCode", "data_type": "text"}
            for statement in statements if allowed
            and sqlglot.parse_one(statement, read="postgres").named_selects == ["customercode"]
        ]

    async def execute(**kwargs):
        sql = sqlglot.parse_one(kwargs["sql"], read="postgres")
        if not allowed:
            raise router_client.QueryRouterError("Requested field is unavailable", 422)
        assert [node.name for node in sql.args["group"].expressions] == ["CustomerCode"]
        label = sql.named_selects[-1]
        return {"columns": ["CustomerCode", label], "rows": [{"CustomerCode": "A", label: 10}]}

    monkeypatch.setattr(xmla_server, "bound_join_key_fields", bind)
    monkeypatch.setattr(xmla_server, "execute_query", execute)
    method = ET.fromstring(
        '<Execute><Command><Statement>SELECT {[Measures].[revenue]} ON 0, '
        'NON EMPTY {[Customers]} ON 1 FROM [modely]</Statement></Command>'
        '<Properties><PropertyList><Catalog>modely</Catalog><SspropInitAppName>Excel</SspropInitAppName>'
        '</PropertyList></Properties></Execute>'
    )
    response = await xmla_server._handle_execute(method, tenant_slug="tenant", jwt_token="jwt")
    root = ET.fromstring(response.body)
    fault = root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault")
    if not allowed:
        assert fault is not None
        return
    assert fault is None, response.body
    ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    assert [float(v.text) for v in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == [10]
    assert any(
        parse_member_uname(node.text)[-1] == ["A"]
        for node in root.findall(f".//{ns}UName") if node.text
    )


@pytest.mark.parametrize("data_type,keys", [
    ("date", [
        ("2026-01-01", date(2026, 1, 1)), ("2026-01-02", date(2026, 1, 2)),
    ]),
    ("uuid", [
        ("1827a5d8-a5ae-41e5-aa2b-db1562b84c21", UUID("1827a5d8-a5ae-41e5-aa2b-db1562b84c21")),
        ("1827a5d8-a5ae-41e5-aa2b-db1562b84c22", UUID("1827a5d8-a5ae-41e5-aa2b-db1562b84c22")),
    ]),
    ("numeric", [
        ("12345678.123456780", Decimal("12345678.12345678")),
        ("12345678.123456790", Decimal("12345678.12345679")),
    ]),
    ("withheld", []),
])
@pytest.mark.asyncio
async def test_calculated_set_members_keep_the_bound_join_key_identity(monkeypatch, data_type, keys):
    import sqlglot
    from sqlglot import exp

    _wire_discover(monkeypatch, {"id": "persona", "slug": "sales"}, [])
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", AsyncMock(return_value="modely"))
    hierarchies = [{
        "id": "account-hierarchy", "name": "JoinKey",
        "levels": [{"name": "Account", "ordinal": 0, "key_attribute_id": "account-column"}],
    }] if data_type == "uuid" else []
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached",
                        AsyncMock(return_value=([_MEASURES[0]], [], hierarchies)))
    monkeypatch.setattr(xmla_server, "get_model_named_sets", AsyncMock(return_value=[{
        "name": "Selected Keys", "expression": "[JoinKey].[JoinKey].Members",
        "persona_visible": True, "bind_dimension": "JoinKey",
        "builder_definition": {
            "type": "topN",
            "saved_query": 'SELECT "JoinKey", SUM("revenue") AS rank FROM "modely" '
                           'GROUP BY "JoinKey" ORDER BY rank DESC LIMIT 2',
        },
    }]))

    async def bind(model_id, statements, token, *, persona_id, deployed_version_id):
        assert (model_id, token, persona_id, deployed_version_id) == ("model", "jwt", "persona", "version")
        return [
            {"kind": "dimension", "name": "JoinKey", "data_type": data_type}
            for statement in statements if keys
            and sqlglot.parse_one(statement, read="postgres").named_selects == ["joinkey"]
        ]

    filtered = False

    async def execute(**kwargs):
        nonlocal filtered
        assert kwargs["persona_id"] == "persona"
        sql = sqlglot.parse_one(kwargs["sql"], read="postgres")
        if not keys:
            raise router_client.QueryRouterError("Requested field is unavailable", 403)
        if "rank" in sql.named_selects:
            return {
                "rows": [{"JoinKey": raw, "rank": rank} for (raw, _), rank in zip(reversed(keys), (20, 10))],
                "executed_deployed_version_id": "version",
            }

        predicate = sql.args.get("where")
        if predicate:
            literals = list(predicate.find_all(exp.Literal))
            if data_type == "numeric":
                assert all(not literal.is_string for literal in literals)
                assert {Decimal(literal.this) for literal in literals} == {key for _, key in keys}
            else:
                assert all(literal.is_string for literal in literals)
                assert {literal.this for literal in literals} == {str(key) for _, key in keys}
            filtered = True
        label = sql.named_selects[-1]
        return {
            "columns": ["JoinKey", label],
            "rows": [{"JoinKey": raw, label: amount} for (raw, _), amount in zip(keys, (10, 20))],
            "column_types": {"JoinKey": data_type}, "executed_deployed_version_id": "version",
        }

    monkeypatch.setattr(xmla_server, "bound_join_key_fields", bind)
    monkeypatch.setattr(xmla_server, "execute_query", execute)

    async def answer(axis):
        method = ET.fromstring(
            '<Execute><Command><Statement>SELECT {[Measures].[revenue]} ON 0, '
            f'NON EMPTY {axis} ON 1 FROM [modely]</Statement></Command>'
            '<Properties><PropertyList><Catalog>modely</Catalog><SspropInitAppName>Excel</SspropInitAppName>'
            '</PropertyList></Properties></Execute>'
        )
        response = await xmla_server._handle_execute(method, tenant_slug="tenant", jwt_token="jwt")
        return ET.fromstring(response.body)

    saved = await answer("{[Selected Keys]}")
    fault = saved.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault")
    if not keys:
        assert fault is not None and "Requested field is unavailable" in ET.tostring(fault, encoding="unicode")
        return
    assert fault is None, ET.tostring(saved, encoding="unicode")
    assert filtered
    direct = await answer("[Dimensions].[JoinKey].Members")
    ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    direct_names = {node.text for node in direct.findall(f".//{ns}Axis[@name='Axis1']//{ns}UName")}
    saved_names = [node.text for node in saved.findall(f".//{ns}Axis[@name='Axis1']//{ns}UName")]
    assert set(saved_names) == direct_names
    assert [parse_member_uname(name)[-1][0] for name in saved_names] == [key for _, key in reversed(keys)]
    assert [float(v.text) for v in saved.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == [20, 10]


@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.asyncio
async def test_kpi_value_and_status_use_the_bound_join_key_slicer(monkeypatch, allowed):
    """A router-bound join key can slice a KPI (Bug-17540, Bug-17335)."""
    import httpx
    import json
    import sqlglot

    _wire_discover(monkeypatch, {"id": "persona", "slug": "sales"}, [])
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", AsyncMock(return_value="modely"))
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached",
                        AsyncMock(return_value=([_MEASURES[0]], [], [])))
    monkeypatch.setattr(xmla_server, "get_model_kpis", AsyncMock(return_value=[{
        "id": "kpi", "name": "Sales", "value_measure_id": "m-visible",
        "target_type": "static", "target_value": 20,
    }]))
    monkeypatch.setattr(xmla_server, "evaluate_kpi_governed",
                        AsyncMock(side_effect=AssertionError("unsliced KPI evaluation")))
    batch_calls = []
    real_client = httpx.AsyncClient

    async def member_domain(**kwargs):
        query = sqlglot.parse_one(kwargs["sql"], read="postgres")
        assert "CustomerCode" in query.named_selects
        assert query.args["from_"].this.name == "modely"
        assert kwargs["persona_id"] == "persona"
        return {
            "columns": ["CustomerCode"], "rows": [{"CustomerCode": "A"}],
            "column_types": {"CustomerCode": "text"}, "truncated": False,
            "executed_deployed_version_id": "version", "executed_deploy_epoch": 1,
        }

    read_members = AsyncMock(side_effect=member_domain)
    monkeypatch.setattr(xmla_server, "execute_query", read_members)

    def respond(request):
        body = json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer jwt"
        if request.url.path.endswith("/explain/batch"):
            assert body["persona_id"] == "persona"
            assert body["expected_deployed_version_id"] == "version"
            assert len(body["statements"]) == 1
            return httpx.Response(200, json={
                "verdicts": [allowed],
                "join_key_fields": [
                    {"kind": "dimension", "name": "CustomerCode", "id": "customer-id", "data_type": "text"}
                    if allowed else None,
                ],
            })
        assert request.url.path.endswith("/kpis/evaluate-batch")
        assert request.url.params["persona_id"] == "persona"
        batch_calls.append(body["filters"])
        return httpx.Response(200, json={"results": [{"kpi_id": "kpi", "value": 12, "status": -1}]})

    monkeypatch.setattr(router_client.httpx, "AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    method = ET.fromstring(
        '<Execute><Command><Statement>SELECT {KPIValue("Sales"), KPIStatus("Sales")} ON 0 '
        'FROM [modely] WHERE ([Dimensions].[CustomerCode].&amp;[A])</Statement></Command>'
        '<Properties><PropertyList><Catalog>modely</Catalog><SspropInitAppName>Excel</SspropInitAppName>'
        '</PropertyList></Properties></Execute>'
    )
    response = await xmla_server._handle_execute(method, tenant_slug="tenant", jwt_token="jwt")
    root = ET.fromstring(response.body)
    fault = root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault")
    if not allowed:
        assert fault is not None
        assert "no available hierarchy" in response.body.decode()
        read_members.assert_not_awaited()
        assert not batch_calls
        return
    assert fault is None, response.body.decode()
    read_members.assert_awaited_once()
    from shared.typed_member_ref import decode_member_key_token

    [[slicer]] = batch_calls
    assert (slicer["dimension_id"], slicer["operator"], decode_member_key_token(slicer["value"])) == (
        "customer-id", "eq", "A",
    )
    ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    assert [float(v.text) for v in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == [12, -1]
