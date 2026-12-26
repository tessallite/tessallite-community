import sqlite3
from contextlib import closing
from defusedxml import DefusedXmlException, ElementTree as ET
from xml.sax.saxutils import escape
from xml.etree.ElementTree import Element

import pytest
from types import SimpleNamespace

from modely_excel_support import flat_member_name
from shared.typed_member_ref import encode_member_key_token
from src.dax import xmla_server




def _discover_method(xml_body: str) -> Element:
    root = ET.fromstring(xml_body)
    method_el = xmla_server._find_method(root)
    assert method_el is not None
    return method_el


def _execute_method(xml_body: str) -> Element:
    root = ET.fromstring(xml_body)
    method_el = xmla_server._find_method(root)
    assert method_el is not None
    return method_el


@pytest.mark.asyncio
@pytest.mark.parametrize("discovery_limit", [3, 20])
async def test_discover_typed_navigation_past_the_sibling_page(monkeypatch, discovery_limit):
    """Cover exact and combined navigation for Bug-16722, Bug-16723 and Bug-16724."""
    hierarchy = "[Hierarchies].[Calendar]"
    levels = ["Year", "Month", "Day"]
    persona = "report-persona"

    async def resolve_model(*args):
        return "model-calendar", "project-calendar", {"id": persona}, None

    async def list_empty(*args, **kwargs):
        return []

    async def list_hierarchies(*args, **kwargs):
        return [{"id": "calendar", "name": "Calendar", "levels": [
            {"ordinal": index, "name": level} for index, level in enumerate(levels)
        ]}]

    def member(level, key, caption):
        return {"level_name": levels[level], "value": key, "value_present": True, "caption": caption}

    roots = [
        member(0, 2023, "Fiscal 2023"), member(0, 2024, "Fiscal 2024"),
        member(0, "2025", "Text 2025"), member(0, 2025, "Fiscal 2025"),
    ]
    months = [
        member(1, 6, "June"), member(1, 7, "July"),
        member(1, 8, "August"), member(1, 9, "September"),
    ]

    async def preview(**request):
        assert request["persona_id"] == persona
        level = request["expand_level"]
        path = request.get("member_path")
        siblings = roots if level == 0 else months
        if path is not None:
            if level:
                assert path[:-1] == [2025]
            return {"members": [
                {**row, "member_ordinal": index, "value_path": path}
                for index, row in enumerate(siblings)
                if type(row["value"]) is type(path[-1]) and row["value"] == path[-1]
            ]}
        if level == 1:
            assert request["parent_key"] == 2025
        if level == 2:
            assert request["ancestor_keys"] == [2025] and request["parent_key"] == 9
            siblings = [member(2, 1, "September 1")]
        return {"members": siblings[:request["sample_size"]]}

    monkeypatch.setattr(xmla_server._get_settings(), "MEMBER_DISCOVERY_LIMIT", discovery_limit)
    monkeypatch.setattr(xmla_server, "_resolve_model_id", resolve_model)
    monkeypatch.setattr(xmla_server, "get_model_measures", list_empty)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", list_empty)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", list_hierarchies)
    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", preview)

    def coordinate(level, *keys):
        return xmla_server.canonical_member_uname(hierarchy, level, list(keys), is_multi_level=True)

    async def discover(reference, operation):
        method = ET.fromstring(f"""<Discover>
          <RequestType>MDSCHEMA_MEMBERS</RequestType>
          <Restrictions><RestrictionList>
            <MEMBER_UNIQUE_NAME>{escape(reference)}</MEMBER_UNIQUE_NAME>
            <TREE_OP>{operation}</TREE_OP>
          </RestrictionList></Restrictions>
          <Properties><PropertyList><Catalog>calendar</Catalog></PropertyList></Properties>
        </Discover>""")
        return await xmla_server._handle_discover(method, "demo", "token")

    rowset = "{urn:schemas-microsoft-com:xml-analysis:rowset}"

    def rows(response):
        assert response.status_code == 200, response.body
        return [{cell.tag.removeprefix(rowset): cell.text for cell in row}
                for row in ET.fromstring(response.body).iter(f"{rowset}row")]

    year = coordinate("Year", 2025)
    september = coordinate("Month", 2025, 9)
    day = coordinate("Day", 2025, 9, 1)
    year_row, = rows(await discover(year, 8))
    month_row, = rows(await discover(september, 8))
    day_row, = rows(await discover(september, 1))
    assert (year_row["MEMBER_CAPTION"], year_row["MEMBER_ORDINAL"]) == ("Fiscal 2025", "3")
    assert (month_row["MEMBER_CAPTION"], month_row["MEMBER_ORDINAL"],
            month_row["PARENT_UNIQUE_NAME"], month_row["CHILDREN_CARDINALITY"]) == (
                "September", "3", year, "1",
            )
    assert (day_row["MEMBER_UNIQUE_NAME"], day_row["PARENT_UNIQUE_NAME"]) == (day, september)
    assert rows(await discover(september, 3)) == [year_row, day_row]
    all_row, *descendants_and_ancestors = rows(await discover(september, 50))
    assert all_row["MEMBER_UNIQUE_NAME"] == f"{hierarchy}.[All]"
    assert descendants_and_ancestors == [year_row, day_row]
    assert rows(await discover(day, 2)) == [month_row]
    all_row, *ancestors = rows(await discover(day, 32))
    assert all_row["MEMBER_UNIQUE_NAME"] == f"{hierarchy}.[All]"
    assert ancestors == [year_row, month_row]
    all_row, *children = rows(await discover(year, 3))
    assert all_row["MEMBER_UNIQUE_NAME"] == f"{hierarchy}.[All]"
    assert [row["MEMBER_CAPTION"] for row in children] == [
        row["caption"] for row in months[:discovery_limit]
    ]
    assert rows(await discover(coordinate("Month", 2026, 9), 8)) == []

    legacy_root = f"{hierarchy}.[Month].&[2025]&[{encode_member_key_token(9)}]"
    fault = await discover(legacy_root, 8)
    assert b"Fault" in fault.body
    if discovery_limit < len(roots):
        assert fault.headers.get("retry-after") == "1"
    else:
        assert b"typed unique name" in fault.body


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["key", "caption", "typed-number", "typed-text"])
async def test_discover_flat_member_uses_only_visible_identities(monkeypatch, reference):
    """Cover caller-scoped ambiguity and typed retries for Bug-17735."""
    from unittest.mock import AsyncMock

    hierarchy = "[Dimensions].[Number]"
    member_name = {
        "key": f"{hierarchy}.&[1]",
        "caption": f"{hierarchy}.[1]",
        "typed-number": flat_member_name(hierarchy, 1),
        "typed-text": f"{hierarchy}.&[{encode_member_key_token('1', force_typed=True)}]",
    }[reference]
    legacy = reference in {"key", "caption"}
    visible_members = {
        "both": [(1, None), ("1", None)],
        "reversed": [("1", None), (1, None)],
        "numeric": [(1, None)],
        "text": [("1", None)],
        "alias": [(7, "1")],
        "key_and_caption": [(1, "one"), (7, "1")],
        "text_key_and_caption": [("1", None), (7, "1")],
        "absent": [(2, None)],
        "partial": [(1, None)],
        "unverified": [(1, None)],
    }
    persona = "both"

    async def resolve(*_args):
        return "model-flat-members", "project-1", {"id": persona}, None

    async def members(_model, _dimension, _tenant, _jwt, *, persona_id, limit):
        rows = [{"name": str(key), "value": key, "caption": caption}
                for key, caption in visible_members[persona_id]]
        result = {"members": rows}
        if persona_id != "unverified":
            result["complete"] = persona_id != "partial"
        return result

    monkeypatch.setattr(xmla_server, "_resolve_model_id", resolve)
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(return_value=(
        [], [{"id": "attribute-1", "name": "Number"}], [],
    )))
    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", AsyncMock(return_value=[]))
    method = _discover_method(
        '<Envelope><Discover><RequestType>MDSCHEMA_MEMBERS</RequestType>'
        '<Restrictions><RestrictionList>'
        f'<MEMBER_UNIQUE_NAME>{escape(member_name)}</MEMBER_UNIQUE_NAME>'
        '<TREE_OP>8</TREE_OP></RestrictionList></Restrictions>'
        '<Properties><PropertyList><Catalog>model</Catalog></PropertyList></Properties>'
        '</Discover></Envelope>'
    )
    soap = "{http://schemas.xmlsoap.org/soap/envelope/}"
    rowset = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
    for persona in (*visible_members, "both"):
        response = await xmla_server._handle_discover(method, "tenant", "caller")
        root = ET.fromstring(response.body)
        fault = root.find(f".//{soap}Fault")
        ambiguous = (legacy and persona in {"both", "reversed"}) or (
            reference == "caption" and persona in {"key_and_caption", "text_key_and_caption"}
        )
        expected = []
        if ambiguous:
            assert fault is not None, response.body
            assert fault.findtext(f"{soap}faultcode") == xmla_server.XMLA_CLIENT_FAULT_CODE
            assert b"typed unique name" in response.body
        elif legacy and persona in {"partial", "unverified"}:
            assert fault is not None, response.body
            assert response.headers.get("retry-after") == "1"
        else:
            assert fault is None, response.body
            if reference == "typed-text":
                expected = ["1"] if persona in {"both", "reversed", "text", "text_key_and_caption"} else []
            elif persona in {"both", "reversed", "numeric", "key_and_caption", "partial", "unverified"}:
                expected = [1]
            elif persona == "text" and legacy:
                expected = ["1"]
            elif persona == "text_key_and_caption" and reference == "key":
                expected = ["1"]
            elif persona == "alias" and reference == "caption":
                expected = [7]
        assert [member.text for member in root.iter(f"{rowset}MEMBER_UNIQUE_NAME")] == [
            flat_member_name(hierarchy, key) for key in expected
        ]

    if reference != "typed-text":
        return

    import sqlglot
    from sqlglot import exp

    from modely_excel_support import FactRouter, discover, execute, install_modely, parse_dataset
    from shared.typed_member_ref import serialize_jsonb_value
    from src.dax.member_uname import parse_member_uname

    async def query(*, sql, **kwargs):
        # SQLite compares the stored transport text to the payload of each
        # JSONB literal, so numeric and text selections produce distinct values.
        assert kwargs["persona_id"] == persona
        tree = sqlglot.parse_one(sql, read="postgres")
        for cast in list(tree.find_all(exp.Cast)):
            if cast.to.is_type(exp.DataType.Type.JSONB):
                cast.replace(cast.this)
        result = await router(sql=tree.sql(dialect="sqlite"), **kwargs)
        if persona == "reversed":
            result["rows"].reverse()
        return result

    measures = [{"name": "base_amount", "default_agg": "sum"}]
    dimensions = [{"id": "attribute-1", "name": "Number", "data_type": "JSONB"}]
    install_modely(monkeypatch, query, measures=measures, dimensions=dimensions)
    monkeypatch.setattr(xmla_server, "_resolve_model_id", resolve)
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(return_value=(
        measures, dimensions, [],
    )))

    async def cube_value(name):
        return parse_dataset(await execute(
            f"SELECT FROM [modely] WHERE ([Measures].[base_amount], {name}) CELL PROPERTIES VALUE",
        ))

    values = {1: 17, "1": 29}
    for persona in ("both", "reversed"):
        router = FactRouter([
            {"Number": serialize_jsonb_value(key), "base_amount": values[key]}
            for key, _ in visible_members[persona]
        ])
        rows = await discover(
            "MDSCHEMA_MEMBERS", f"<HIERARCHY_UNIQUE_NAME>{hierarchy}</HIERARCHY_UNIQUE_NAME>",
            "sid-excel",
        )
        names = [row["MEMBER_UNIQUE_NAME"] for row in rows if row["MEMBER_TYPE"] == "1"]
        assert len(set(names)) == 2
        answers = {}
        for name in names:
            replayed = await discover(
                "MDSCHEMA_MEMBERS",
                f"<MEMBER_UNIQUE_NAME>{escape(name)}</MEMBER_UNIQUE_NAME><TREE_OP>8</TREE_OP>",
                "sid-excel",
            )
            assert [row["MEMBER_UNIQUE_NAME"] for row in replayed] == [name]
            data = await cube_value(name)
            assert data.fault is None, data.fault
            _, _, grammar, (key,) = parse_member_uname(name)
            assert grammar == "key"
            answers[type(key), key] = float(data.cells[0])
        assert answers == {(int, 1): 17, (str, "1"): 29}

        legacy_value = await cube_value(f"{hierarchy}.[1]")
        assert legacy_value.fault and "ambiguous" in legacy_value.fault
        assert "typed unique name" in legacy_value.fault


@pytest.mark.asyncio
@pytest.mark.parametrize(("origin", "limit", "budget", "expected_reads"), [
    ("[Hierarchies].[Geo].[All]", 1000, 4, 3),
    ("[Hierarchies].[Geo].[Country].&[A]", 1000, 4, 2),
    # The whole City level is over the limit, the part below A is not.
    ("[Hierarchies].[Geo].[Country].&[A]", 150, 128, 76),
    ("[Hierarchies].[Geo].[Country].&[A]", 150, 64, None),
])
async def test_descendants_read_each_level_once_whatever_the_number_of_parents(
    monkeypatch, origin, limit, budget, expected_reads,
):
    """Bug-19448: one read per parent was refused above 64 parents."""
    from src.dax.member_uname import parse_member_uname

    # Region keys repeat across countries.
    levels, regions = ["Country", "Region", "City"], 74
    cities = [[country, f"r{i}", f"{country}-c{i}"] for country in ("A", "B", "C") for i in range(regions)]
    reads = []

    async def preview(*, expand_level, sample_size, parent_key=None, ancestor_keys=None, **_kwargs):
        reads.append(expand_level)
        paths = list(dict.fromkeys(tuple(path[:expand_level + 1]) for path in cities))
        bound = (*(ancestor_keys or ()), parent_key) if parent_key is not None else ()
        paths = [path for path in paths if not bound or path[:-1] == bound][:sample_size]
        return {"members": [{
            "level_name": levels[expand_level], "value": path[-1], "value_present": True,
            **({"value_path": list(path)} if not bound else {}),
        } for path in paths], "warnings": []}

    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", preview)
    monkeypatch.setattr(xmla_server, "_subtotal_grain_budget", lambda: budget)
    monkeypatch.setattr(xmla_server._get_settings(), "MEMBER_DISCOVERY_LIMIT", limit)
    keys = parse_member_uname(origin)[3]
    request = xmla_server._load_hierarchy_member_data(
        model_id="m", project_id="p", tenant_slug="t", jwt_token="j", _member_path_verified=True,
        dimension=xmla_server._build_discover_dimensions([], [{"id": "h", "name": "Geo", "levels": [
            {"name": name, "ordinal": i} for i, name in enumerate(levels)]}])[0],
        restrictions={"MEMBER_UNIQUE_NAME": [origin], "TREE_OP": ["16"]},
    )
    if expected_reads is None:
        with pytest.raises(xmla_server.XmlaMetadataUnavailableError, match="query budget"):
            await request
        return
    data = await request
    assert len(reads) == expected_reads
    expected = [path for path in cities if not keys or path[0] == "A"]
    assert [row["key_path"] for row in data["members_by_level"]["2"]] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("origin_level", "tree_op", "budget", "member_limit", "expected_levels"), [
    ("All", 16, 64, None, ["Parent", "Child", "Leaf"]),
    ("Parent", 16, 64, None, ["Child", "Leaf"]),
    ("Child", 16, 64, None, ["Leaf"]),
    ("Child", 57, 64, None, ["Parent", "Child", "Leaf"]),
    ("Child", 61, 64, None, ["Parent", "Child", "Leaf"]),
    ("Parent", 16, 1, None, None),
    ("Parent", 16, 64, 10, None),
])
async def test_discover_loads_complete_descendants_with_full_parent_identity(
    monkeypatch, origin_level, tree_op, budget, member_limit, expected_levels,
):
    """Bug-12771: descendant loading reaches the leaf without borrowing another root."""
    import httpx
    from shared.typed_member_ref import decode_member_key_token, encode_member_key_token
    from src import router_client
    from src.dax.member_uname import canonical_member_uname

    hierarchy = "[Hierarchies].[Geo]"
    path = ["R"] if origin_level == "Parent" else ["R", "same"]
    origin = f"{hierarchy}.[All]"
    if origin_level != "All":
        keys = "".join(f"&[{encode_member_key_token(key, force_typed=True)}]" for key in path)
        origin = f"{hierarchy}.[{origin_level}].{keys}"
    levels = ["Parent", "Child", "Leaf"]
    calls = []

    async def resolve(*_args, **_kwargs):
        return "model-1", "project-1", {"id": "persona-1"}, "version-1"

    async def metadata(**_kwargs):
        return [], [], [{"id": "h-geo", "name": "Geo", "levels": [
            {"name": level, "ordinal": index} for index, level in enumerate(levels)
        ]}]

    async def models(*_args, **_kwargs):
        return [{"id": "model-1", "project_id": "project-1", "project_slug": "project", "slug": "model",
                 "deployed_version_id": "version-1"}]

    async def freshness(*_args, **_kwargs):
        return {"model_id": "model-1", "model_slug": "model", "project_slug": "project", "status": "active",
                "deployed_version_id": "version-1", "deploy_epoch": 1,
                "persona_slug": None, "kpi_fingerprint": "unchanged"}

    def preview(request):
        params = request.url.params
        parent = decode_member_key_token(params["parent_key"]) if "parent_key" in params else None
        ancestors = [decode_member_key_token(value) for value in params.get_list("ancestor_keys")]
        calls.append((parent, ancestors))
        assert request.headers["Authorization"] == "Bearer caller"
        assert params["persona_id"] == "persona-1"
        assert params["expected_deployed_version_id"] == "version-1"
        level = int(params["expand_level"])
        assert (level, parent, ancestors) in [(0, None, []), (1, "R", []), (2, "same", ["R"])]
        if "member_path" in params:
            assert member_limit and level == 0
            assert [decode_member_key_token(key) for key in params.get_list("member_path")] == ["R"]
            return httpx.Response(200, json={"members": [{
                "level_name": "Parent", "value": "R", "value_present": True,
                "value_path": ["R"], "member_ordinal": member_limit,
            }]})
        value = ["R", "same", "leaf"][level]
        values = ([str(index) for index in range(member_limit)] if member_limit else
                  ["same", "other"] if tree_op & 4 and level == 1 else [value])
        return httpx.Response(200, json={"members": [{
            "level_name": levels[level], "key_value": value,
            "value": value, "value_present": True,
            "parent_key": params.get("parent_key"),
        } for value in values], "warnings": []})

    client = httpx.AsyncClient
    monkeypatch.setattr(router_client.httpx, "AsyncClient",
                        lambda **kwargs: client(transport=httpx.MockTransport(preview), **kwargs))
    monkeypatch.setattr(xmla_server, "_resolve_model_id", resolve)
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", metadata)
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)
    monkeypatch.setattr(xmla_server, "_subtotal_grain_budget", lambda: budget)
    if member_limit:
        monkeypatch.setattr(xmla_server._get_settings(), "MEMBER_DISCOVERY_LIMIT", member_limit)
    from src.dax import member_cache
    member_cache._reset_for_tests()
    method = _discover_method(
        '<Envelope><Discover><RequestType>MDSCHEMA_MEMBERS</RequestType>'
        '<Restrictions><RestrictionList>'
        f'<HIERARCHY_UNIQUE_NAME>{hierarchy}</HIERARCHY_UNIQUE_NAME>'
        f'<MEMBER_UNIQUE_NAME>{origin.replace("&", "&amp;")}</MEMBER_UNIQUE_NAME>'
        f'<TREE_OP>{tree_op}</TREE_OP>'
        '</RestrictionList></Restrictions>'
        '<Properties><PropertyList><Catalog>acme__project__model</Catalog>'
        '</PropertyList></Properties></Discover></Envelope>'
    )
    scope_token = xmla_server.xmla_query_scope.set({})
    try:
        response = await xmla_server._handle_discover(method, "tenant", "caller")
    finally:
        xmla_server.xmla_query_scope.reset(scope_token)
    root = ET.fromstring(response.body)
    rows = [{child.tag.rsplit("}", 1)[-1]: child.text for child in row}
            for row in root.iter() if row.tag.rsplit("}", 1)[-1] == "row"]
    if expected_levels is None:
        assert response.status_code == 200
        assert root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is not None
        assert not rows
        assert calls == ([(None, []), (None, []), ("R", [])] if member_limit else [(None, []), ("R", [])])
    else:
        assert response.status_code == 200
        expected = [
            canonical_member_uname(hierarchy, level, ["R", "same", "leaf"][:levels.index(level) + 1],
                                   is_multi_level=True)
            for level in expected_levels
        ]
        if tree_op & 4:
            expected.insert(-1, canonical_member_uname(
                hierarchy, "Child", ["R", "other"], is_multi_level=True,
            ))
        if tree_op & 32:
            expected.insert(0, f"{hierarchy}.[All]")
        assert [row["MEMBER_UNIQUE_NAME"] for row in rows] == expected
        assert len({row["MEMBER_UNIQUE_NAME"] for row in rows}) == len(rows)
        assert len(calls) == len(levels) + bool(tree_op & 4)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_boundary", ["member_owner", "flat_transport", "hierarchy_transport"])
async def test_handle_discover_members_excel_self_query_fails_cleanly_on_member_fetch_failure(monkeypatch, failure_boundary):
    """Bug-10225 (owner decision 2026-09-23): when a dimension's members cannot
    be read, Excel's All-member self-query is refused, never answered from an
    incomplete rowset (whose All row would carry a wrong child count and hide
    the expand control). The refusal must be clean: the SSAS-shaped XMLA fault
    MSOLAP reads its dialog text from (``Error/@Description``), a message that
    tells the user to retry, a retry hint, no partial rowset, and no internal
    exception text.
    """
    async def fake_resolve_model_id(catalog: str, tenant_slug: str, jwt_token: str):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{"name": "base_amount", "default_agg": "sum"}]

    async def fake_get_model_dimensions(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        if failure_boundary == "hierarchy_transport":
            return [{
                "name": "account_type", "source": "hierarchy", "hierarchy_id": "h-1",
                "levels": [{"name": "Parent", "ordinal": 0}, {"name": "Child", "ordinal": 1}],
            }]
        return [{
            "name": "account_type",
            "source_column_name": "account_type",
            "user_defined_attribute_id": "uda-1",
            "user_defined_attribute_name": "fx_account_type",
        }]

    async def failing_get_dimension_members(
        model_id: str,
        dimension_name: str,
        tenant_slug: str,
        jwt_token: str,
        *,
        persona_id: str | None = None,
        limit: int | None = None,
    ):
        raise RuntimeError("simulated member discovery failure")

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    if failure_boundary == "member_owner":
        monkeypatch.setattr(xmla_server, "get_dimension_members", failing_get_dimension_members)
    else:
        import httpx
        from src import router_client

        class UnavailableClient:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, **kwargs):
                return httpx.Response(502, request=httpx.Request("POST", url),
                                      json={"detail": "simulated member discovery failure"})

            async def get(self, url, **kwargs):
                return httpx.Response(422, request=httpx.Request("GET", url),
                                      json={"detail": "simulated member discovery failure"})

        monkeypatch.setattr(router_client.httpx, "AsyncClient", UnavailableClient)

    discover = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>MDSCHEMA_MEMBERS</RequestType>
      <Restrictions>
        <RestrictionList>
          <CUBE_NAME>m</CUBE_NAME>
          <MEMBER_UNIQUE_NAME>[Dimensions].[account_type].[All]</MEMBER_UNIQUE_NAME>
          <TREE_OP>8</TREE_OP>
        </RestrictionList>
      </Restrictions>
      <Properties>
        <PropertyList>
          <Catalog>m</Catalog>
        </PropertyList>
      </Properties>
    </Discover>
  </soap:Body>
</soap:Envelope>"""
    if failure_boundary == "hierarchy_transport":
        discover = discover.replace("[Dimensions].[account_type].[All]",
                                    "[Hierarchies].[account_type].[Parent].&amp;[1]")

    response = await xmla_server._handle_discover(
        _discover_method(discover),
        tenant_slug="demo",
        jwt_token="token",
        endpoint_url="http://localhost:8080/api/v1/xmla/",
        session_id="sid-1",
    )

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert response.headers.get("retry-after") == "1"
    fault = ET.fromstring(body).find(
        ".//{http://schemas.xmlsoap.org/soap/envelope/}Fault"
    )
    assert fault is not None, body
    assert fault.findtext("{http://schemas.xmlsoap.org/soap/envelope/}faultcode") == (
        xmla_server.XMLA_SERVER_FAULT_CODE
    )
    error = fault.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Error")
    assert error is not None, "MSOLAP reads the dialog text from Error/@Description"
    description = error.get("Description") or ""
    assert "temporarily unavailable" in description
    assert "Retry" in description
    # No partial rowset, and nothing internal leaks into the user's dialog.
    assert "DiscoverResponse" not in body
    assert "[Dimensions].[account_type].[All]" not in body
    assert "simulated member discovery failure" not in body
    assert "Traceback" not in body


@pytest.mark.asyncio
async def test_handle_discover_members_excel_children_query_returns_members_for_uda_enriched_dimension(monkeypatch):
    async def fake_resolve_model_id(catalog: str, tenant_slug: str, jwt_token: str):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{"name": "base_amount", "default_agg": "sum"}]

    async def fake_get_model_dimensions(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{
            "name": "account_type",
            "source_column_name": "account_type",
            "user_defined_attribute_id": "uda-1",
            "user_defined_attribute_name": "fx_account_type",
        }]

    async def fake_get_dimension_members(
        model_id: str,
        dimension_name: str,
        tenant_slug: str,
        jwt_token: str,
        *,
        persona_id: str | None = None,
        limit: int | None = None,
    ):
        return {
            "members": [
                {"name": "CURRENT", "ordinal": 0},
                {"name": "LOAN", "ordinal": 1},
            ],
            "levels": [dimension_name],
        }

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_dimension_members", fake_get_dimension_members)

    discover = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>MDSCHEMA_MEMBERS</RequestType>
      <Restrictions>
        <RestrictionList>
          <CUBE_NAME>m</CUBE_NAME>
          <MEMBER_UNIQUE_NAME>[Dimensions].[account_type].[All]</MEMBER_UNIQUE_NAME>
          <TREE_OP>1</TREE_OP>
        </RestrictionList>
      </Restrictions>
      <Properties>
        <PropertyList>
          <Catalog>m</Catalog>
        </PropertyList>
      </Properties>
    </Discover>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_discover(
        _discover_method(discover),
        tenant_slug="demo",
        jwt_token="token",
        endpoint_url="http://localhost:8080/api/v1/xmla/",
        session_id="sid-2",
    )

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "<soap11env:Fault>" not in body
    # Bug-3617 (Phase 2): account_type is a FLAT dimension — keeps caption-form
    # unames (only multi-level hierarchies switch to the canonical key form).
    assert flat_member_name("[Dimensions].[account_type]", "CURRENT") in body
    assert flat_member_name("[Dimensions].[account_type]", "LOAN") in body
    assert "<MEMBER_UNIQUE_NAME>[Dimensions].[account_type].[All]</MEMBER_UNIQUE_NAME>" not in body


@pytest.mark.asyncio
async def test_handle_execute_excel_member_query_remains_stable_with_uda_metadata(monkeypatch):
    async def fake_resolve_model_id(catalog: str, tenant_slug: str, jwt_token: str):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{
            "name": "base_amount",
            "default_agg": "sum",
            "user_defined_attribute_id": "uda-meas-1",
        }]

    async def fake_get_model_dimensions(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{
            "name": "account_type",
            "user_defined_attribute_id": "uda-dim-1",
            "user_defined_attribute_name": "fx_account_type",
        }]

    captured: dict[str, str] = {}

    async def fake_execute_query(
        model_id: str,
        sql: str,
        tenant_slug: str,
        jwt_token: str,
        protocol: str = "dax",
        **_kwargs,
    ):
        captured["sql"] = sql
        # The query no longer groups by account_type: one ungrouped row.
        return {"columns": ["base_amount"], "rows": [{"base_amount": 10}]}

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "execute_query", fake_execute_query)

    execute = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command>
        <Statement>
          SELECT {AddCalculatedMembers({[Dimensions].[account_type].[(All)].Members})}
          DIMENSION PROPERTIES MEMBER_TYPE
          ON COLUMNS
          FROM [m]
          CELL PROPERTIES CELL_ORDINAL
        </Statement>
      </Command>
      <Properties>
        <PropertyList>
          <Catalog>m</Catalog>
          <SspropInitAppName>Excel</SspropInitAppName>
        </PropertyList>
      </Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_execute(
        _execute_method(execute),
        tenant_slug="demo",
        jwt_token="token",
        session_id="sid-3",
    )

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "<soap11env:Fault>" not in body
    assert "<tns:ExecuteResponse>" in body
    # MDX standard (owner decision 2026-10-01, Bug-9776): the (All) level's
    # members are the single All member, so the query does not group by
    # account_type and the axis carries only the All member. This replaces
    # the earlier Bug-XMLA-001 / Bug-9772 reading (All plus every child).
    assert "account_type" not in captured.get("sql", "")
    assert "<Caption>CURRENT</Caption>" not in body
    assert body.count("<UName>[Dimensions].[account_type].") == 1
    # Bug-9861: Excel gets the Discover caption ("All") for this unique name.
    assert "<Caption>All</Caption>" in body
    assert "[Dimensions].[account_type].[All]" in body


@pytest.mark.asyncio
async def test_handle_execute_flat_semi_additive_measure_is_sent_bare(monkeypatch):
    """Bug-10617: a semi-additive measure is sent bare at the pivot's grain, so
    the router applies the closing-balance rule there (per-date totals across
    members, then the last date). No hidden time grain, no client collapse;
    the cells are the router's values."""
    captured: list[str] = []

    async def fake_resolve_model_id(catalog: str, tenant_slug: str, jwt_token: str):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [{
            "name": "ending_balance",
            "default_agg": "sum",
            "semi_additive_behavior": "last_non_empty",
        }]

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [
            {"name": "region"},
            {
                "name": "business_month",
                "dimension_kind": "time",
                "is_time_dim": True,
                "time_grain": "month",
            },
        ]

    async def fake_execute_query(model_id, sql, tenant_slug, jwt_token, protocol="dax", **_kw):
        captured.append(sql)
        result_metadata = {
            "truncated": False,
            "executed_deployed_version_id": "fixture-v1",
            "executed_deploy_epoch": 1,
        }
        if '"ending_balance"' not in sql:
            return {
                **result_metadata,
                "columns": ["region"],
                "rows": [{"region": "East"}, {"region": "West"}],
            }
        return {
            **result_metadata,
            "columns": ["region", "ending_balance"],
            "rows": [
                {"region": "East", "ending_balance": 120},
                {"region": "West", "ending_balance": 70},
            ],
        }

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "execute_query", fake_execute_query)

    execute = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command>
        <Statement>
          SELECT {[Measures].[ending_balance]} ON COLUMNS,
                 {[region].[region].Members} ON ROWS
          FROM [m]
        </Statement>
      </Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_execute(
        _execute_method(execute),
        tenant_slug="demo",
        jwt_token="token",
        session_id="sid-sa-bare",
    )

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "<soap11env:Fault>" not in body
    detail, domain = captured
    assert detail == 'SELECT "region", "ending_balance" FROM "m" GROUP BY "region" ORDER BY "region"'
    assert '"region"' in domain and '"ending_balance"' not in domain and '"business_month"' not in domain
    for region, value in [("East", 120.0), ("West", 70.0)]:
        assert f"<Caption>{region}</Caption>" in body
        assert f'<Value xsi:type="xsd:double">{value}</Value>' in body


@pytest.mark.asyncio
async def test_handle_execute_maps_hierarchy_level_to_dimension_before_query_router(monkeypatch):
    captured: dict[str, str] = {}

    async def fake_resolve_model_id(catalog: str, tenant_slug: str, jwt_token: str):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{"name": "base_amount", "default_agg": "sum"}]

    async def fake_get_model_dimensions(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{"name": "region_dim", "source_column_id": "col-region"}]

    async def fake_get_model_hierarchies(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        include_details: bool = True,
        **kw,
    ):
        return [{
            "id": "h-geo",
            "name": "GeoHierarchy",
            "levels": [
                {
                    "ordinal": 0,
                    "name": "Region",
                    "key_attribute": {"id": "col-region", "source": "physical_column"},
                },
                {
                    "ordinal": 1,
                    "name": "Country",
                    "key_attribute": {"id": "col-country", "source": "physical_column"},
                },
            ],
        }]

    async def fake_execute_query(
        model_id: str,
        sql: str,
        tenant_slug: str,
        jwt_token: str,
        protocol: str = "dax",
        **_kwargs,
    ):
        result_metadata = {
            "truncated": False,
            "executed_deployed_version_id": "fixture-v1",
            "executed_deploy_epoch": 1,
        }
        if '"base_amount"' not in sql:
            return {**result_metadata, "columns": ["region_dim"], "rows": [{"region_dim": "EMEA"}]}
        captured.update(sql=sql, protocol=protocol)
        return {
            **result_metadata,
            "columns": ["region_dim", "base_amount"],
            "rows": [{"region_dim": "EMEA", "__b0": 100}],
        }

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_get_model_hierarchies)
    monkeypatch.setattr(xmla_server, "execute_query", fake_execute_query)

    execute = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command>
        <Statement>
          SELECT {[Measures].[base_amount]} ON COLUMNS,
                 {[Hierarchies].[GeoHierarchy].[Region].Members} ON ROWS
          FROM [m]
        </Statement>
      </Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_execute(
        _execute_method(execute),
        tenant_slug="demo",
        jwt_token="token",
        session_id="sid-h-1",
    )

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "<soap11env:Fault>" not in body
    assert captured["protocol"] == "jdbc"
    assert 'GROUP BY "region_dim"' in captured["sql"]
    assert "GeoHierarchy" not in captured["sql"]
    assert "<Caption>EMEA</Caption>" in body


@pytest.mark.asyncio
async def test_handle_execute_subselect_filter_reaches_subtotal_grain_queries(monkeypatch):
    """B8 round-3 regression (Bug-1050): Excel keep-only emits a subselect.

    The subtotal GRAIN queries must carry the subselect filter exactly as
    the detail query does — otherwise the response contradicts itself:
    filtered detail cells under an unfiltered grand total (live round-2
    evidence: Berlin 1,481,133.42 under an all-time 250,470,717.81).
    Every SQL sent to the query-router for this statement must be scoped
    to the subselect member.
    """
    captured_sqls: list[str] = []

    async def fake_resolve_model_id(catalog: str, tenant_slug: str, jwt_token: str):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{"name": "base_amount", "default_agg": "sum"}]

    async def fake_get_model_dimensions(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [
            {"name": "region_dim", "source_column_id": "col-region"},
            {"name": "country_dim", "source_column_id": "col-country"},
            {"name": "city_dim", "source_column_id": "col-city"},
        ]

    async def fake_get_model_hierarchies(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        include_details: bool = True,
        **kw,
    ):
        return [{
            "id": "h-geo",
            "name": "GeoHierarchy",
            "levels": [
                {
                    "ordinal": 0,
                    "name": "Region",
                    "key_attribute": {"id": "col-region", "source": "physical_column"},
                },
                {
                    "ordinal": 1,
                    "name": "Country",
                    "key_attribute": {"id": "col-country", "source": "physical_column"},
                },
            ],
        }]

    async def fake_execute_query(
        model_id: str,
        sql: str,
        tenant_slug: str,
        jwt_token: str,
        protocol: str = "dax",
        **_kwargs,
    ):
        # The sibling lookup projects city, which is absent from report grains.
        if '"city_dim"' not in sql.split(" FROM ", 1)[0]:
            captured_sqls.append(sql)
        cursor = source.execute(sql)
        return {"columns": [col[0] for col in cursor.description],
                "rows": [dict(row) for row in cursor.fetchall()]}

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_get_model_hierarchies)
    monkeypatch.setattr(xmla_server, "execute_query", fake_execute_query)

    execute = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command>
        <Statement>
          SELECT {[Measures].[base_amount]} ON COLUMNS,
                 NON EMPTY {[Hierarchies].[GeoHierarchy].Members} ON ROWS
          FROM (SELECT ({[city_dim].[city_dim].&amp;[Berlin]}) ON COLUMNS FROM [m])
        </Statement>
      </Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    with closing(sqlite3.connect(":memory:")) as source:
        source.row_factory = sqlite3.Row
        source.execute("CREATE TABLE m (region_dim, country_dim, city_dim, base_amount)")
        source.executemany("INSERT INTO m VALUES (?, ?, ?, ?)", [
            ("EMEA", "DE", "Berlin", 100),
            ("EMEA", "DE", "Munich", 200),
        ])
        response = await xmla_server._handle_execute(
            _execute_method(execute),
            tenant_slug="demo",
            jwt_token="token",
            session_id="sid-sub-1",
        )

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "<soap11env:Fault>" not in body
    dataset = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    values = [float(value.text) for value in ET.fromstring(body).iter(f"{dataset}Value") if value.text]
    assert values and set(values) == {100}
    # Detail query + at least one subtotal grain query were issued.
    assert len(captured_sqls) >= 2
    # EVERY query — detail and every grain — is scoped by the subselect
    # filter, so totals and details share one filter context.
    for sql in captured_sqls:
        assert "\"city_dim\" = 'Berlin'" in sql, (
            f"subselect filter missing from query: {sql}"
        )


@pytest.mark.asyncio
async def test_handle_execute_dax_summarizecolumns_maps_hierarchy_level_before_query_router(monkeypatch):
    """The grouped statement translates (its hierarchy level maps to the
    semantic dimension; the SQL itself is guarded in test_mdx_execute_pivot),
    then Bug-12203 refuses it: the Execute response cannot carry its rows per
    region, so the query router is never called."""
    captured: dict[str, str] = {}

    async def fake_resolve_model_id(catalog: str, tenant_slug: str, jwt_token: str):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{"name": "base_amount", "default_agg": "sum"}]

    async def fake_get_model_dimensions(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{"name": "region_dim", "source_column_id": "col-region"}]

    async def fake_get_model_hierarchies(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        include_details: bool = True,
        **kw,
    ):
        return [{
            "id": "h-geo",
            "name": "Geography",
            "levels": [
                {
                    "ordinal": 0,
                    "name": "Region",
                    "key_attribute": {"id": "col-region", "source": "physical_column"},
                },
            ],
        }]

    async def fake_execute_query(
        model_id: str,
        sql: str,
        tenant_slug: str,
        jwt_token: str,
        protocol: str = "dax",
        **_kwargs,
    ):
        captured["sql"] = sql
        captured["protocol"] = protocol
        return {
            "columns": ["region_dim", "base_amount"],
            "rows": [{"region_dim": "EMEA", "__b0": 100}],
        }

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_get_model_hierarchies)
    monkeypatch.setattr(xmla_server, "execute_query", fake_execute_query)

    async def fake_models(*_args, **_kwargs):
        return [{"id": "model-1", "display_name": "Sales", "slug": "m"}]

    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", fake_models)

    execute = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command>
        <Statement>
          EVALUATE
          SUMMARIZECOLUMNS(
            Geography[Region],
            FILTER(Geography, Geography[Region] = "EMEA"),
            "base_amount", SUM(Sales[base_amount])
          )
        </Statement>
      </Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_execute(
        _execute_method(execute),
        tenant_slug="demo",
        jwt_token="token",
        session_id="sid-h-dax-1",
    )

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "<soap11env:Fault>" not in body
    assert captured["protocol"] == "jdbc"
    assert captured["sql"] == (
        'SELECT "region_dim", SUM("base_amount") AS "__b0" FROM "m" '
        "WHERE LOWER(\"region_dim\") = LOWER('EMEA') GROUP BY \"region_dim\""
    )
    # Bug-10554: the answer is a tabular rowset naming the model's column.
    ns = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
    (row,) = ET.fromstring(response.body).iter(f"{ns}row")
    assert {cell.tag.replace(ns, ""): cell.text for cell in row} == {
        "Sales_x005B_region_dim_x005D_": "EMEA", "_x005B_base_amount_x005D_": "100",
    }


@pytest.mark.asyncio
async def test_handle_execute_dax_ambiguous_hierarchy_level_returns_client_fault(monkeypatch):
    async def fake_resolve_model_id(catalog: str, tenant_slug: str, jwt_token: str):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{"name": "base_amount", "default_agg": "sum"}]

    async def fake_get_model_dimensions(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [
            {"name": "region_a_dim", "source_column_id": "col-region-a"},
            {"name": "region_b_dim", "source_column_id": "col-region-b"},
        ]

    async def fake_get_model_hierarchies(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        include_details: bool = True,
        **kw,
    ):
        return [
            {
                "id": "h-geo-a",
                "name": "GeoA",
                "levels": [
                    {
                        "ordinal": 0,
                        "name": "Region",
                        "key_attribute": {"id": "col-region-a", "source": "physical_column"},
                    },
                ],
            },
            {
                "id": "h-geo-b",
                "name": "GeoB",
                "levels": [
                    {
                        "ordinal": 0,
                        "name": "Region",
                        "key_attribute": {"id": "col-region-b", "source": "physical_column"},
                    },
                ],
            },
        ]

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_get_model_hierarchies)

    async def fake_models(*_args, **_kwargs):
        return [{"id": "model-1", "display_name": "Sales", "slug": "m"}]

    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", fake_models)

    execute = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command>
        <Statement>
          EVALUATE
          SUMMARIZECOLUMNS(
            [Region],
            "base_amount", SUM(Fact[base_amount])
          )
        </Statement>
      </Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_execute(
        _execute_method(execute),
        tenant_slug="demo",
        jwt_token="token",
        session_id="sid-h-dax-amb-1",
    )

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "<soap11env:Fault" in body
    assert "Ambiguous DAX column reference 'Region'" in body


@pytest.mark.asyncio
async def test_handle_discover_levels_includes_hierarchy_levels_from_model_service(monkeypatch):
    async def fake_resolve_model_id(catalog: str, tenant_slug: str, jwt_token: str):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{"name": "base_amount", "default_agg": "sum"}]

    async def fake_get_model_dimensions(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{"name": "account_type"}]

    async def fake_get_model_hierarchies(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        include_details: bool = True,
        **kw,
    ):
        return [{
            "id": "h-1",
            "name": "GeoHierarchy",
            "levels": [
                {"ordinal": 0, "name": "Region"},
                {"ordinal": 1, "name": "Country"},
            ],
        }]

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_get_model_hierarchies)

    discover = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>MDSCHEMA_LEVELS</RequestType>
      <Restrictions><RestrictionList><CUBE_NAME>m</CUBE_NAME></RestrictionList></Restrictions>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Discover>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_discover(
        _discover_method(discover),
        tenant_slug="demo",
        jwt_token="token",
        endpoint_url="http://localhost:8080/api/v1/xmla/",
        session_id="sid-levels-1",
    )

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "[Hierarchies].[GeoHierarchy].[Region]" in body
    assert "[Hierarchies].[GeoHierarchy].[Country]" in body


@pytest.mark.asyncio
@pytest.mark.parametrize("root_domain, tree_op, restrict_name", [
    ("unique", tree_op, restrict_name)
    for tree_op in (8, 1, 9) for restrict_name in (False, True)
] + [
    ("ambiguous", 9, True), ("incomplete", 9, True),
    ("single_level", 1, True), ("single_level", 9, True),
])
async def test_discover_hierarchy_references_share_governed_metadata(
    monkeypatch, root_domain, tree_op, restrict_name,
):
    """Cover equivalent Discover references and leaf navigation."""
    single_level = root_domain == "single_level"

    async def fake_resolve_model_id(catalog: str, tenant_slug: str, jwt_token: str):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return [{"name": "base_amount", "default_agg": "sum"}]

    async def fake_get_model_dimensions(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        **kw,
    ):
        return []

    async def fake_get_model_hierarchies(
        model_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        include_details: bool = True,
        **kw,
    ):
        levels = [{"ordinal": 0, "name": "Region"}]
        if not single_level:
            levels.append({"ordinal": 1, "name": "Country"})
        return [{"id": "h-geo", "name": "GeoHierarchy", "levels": levels}]

    async def fake_get_hierarchy_preview(
        model_id: str,
        hierarchy_id: str,
        tenant_slug: str,
        jwt_token: str,
        project_id: str = "",
        *,
        sample_size: int = 1000,
        expand_level: int | None = None,
        parent_key: str | None = None,
        persona_id: str | None = None,
        include_key_path: bool = False,
        ancestor_keys: list[str] | None = None,
        include_level_counts: bool = True,
    ):
        if expand_level == 1 and parent_key == "EMEA":
            return {
                "members": [
                    {
                        "level_ordinal": 1,
                        "level_name": "Country",
                        "key_value": "United Kingdom",
                        "parent_key": "EMEA",
                    }
                ]
            }
        roots = [
            {"level_name": "Region", "key_value": "APAC", "caption": "Asia Pacific"},
            {"level_name": "Region", "key_value": "EMEA", "caption": "Europe"},
        ]
        if root_domain == "ambiguous":
            roots.append({"level_name": "Region", "key_value": "Europe", "caption": "Other"})
        warnings = [{"type": "preview_query_failed"}] if root_domain == "incomplete" else []
        return {"members": roots, "warnings": warnings}

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_get_model_hierarchies)
    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", fake_get_hierarchy_preview)

    hierarchy = "[Hierarchies].[GeoHierarchy]"
    caption_reference = f"{hierarchy}.[Europe]"
    key_reference = f"{hierarchy}.[Region].&[EMEA]"
    typed_key = encode_member_key_token("EMEA", force_typed=True)
    typed_reference = (flat_member_name(hierarchy, "EMEA") if single_level
                       else f"{hierarchy}.[Region].&[{typed_key}]")
    origin_name = "Europe" if single_level else "EMEA"
    member_name = f"<MEMBER_NAME>{origin_name}</MEMBER_NAME>" if restrict_name else ""

    async def discover(reference):
        request = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>MDSCHEMA_MEMBERS</RequestType>
      <Restrictions>
        <RestrictionList>
          <HIERARCHY_UNIQUE_NAME>{hierarchy}</HIERARCHY_UNIQUE_NAME>
          <MEMBER_UNIQUE_NAME>{escape(reference)}</MEMBER_UNIQUE_NAME>
          {member_name}
          <LEVEL_UNIQUE_NAME>{hierarchy}.[Region]</LEVEL_UNIQUE_NAME>
          <TREE_OP>{tree_op}</TREE_OP>
        </RestrictionList>
      </Restrictions>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Discover>
  </soap:Body>
</soap:Envelope>"""

        return await xmla_server._handle_discover(
            _discover_method(request),
            tenant_slug="demo",
            jwt_token="token",
            endpoint_url="http://localhost:8080/api/v1/xmla/",
            session_id="sid-members-1",
        )

    soap = "{http://schemas.xmlsoap.org/soap/envelope/}"
    rowset = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
    rows_by_reference = {}
    for reference in (caption_reference, key_reference, typed_reference):
        response = await discover(reference)
        root = ET.fromstring(response.body)
        fault = root.find(f".//{soap}Fault")
        rows = [{cell.tag.removeprefix(rowset): cell.text for cell in row}
                for row in root.iter(f"{rowset}row")]
        if root_domain == "incomplete":
            assert fault is not None, response.body
            assert response.headers.get("retry-after") == "1"
            assert not rows
        elif root_domain == "ambiguous" and reference == caption_reference:
            assert fault is not None, response.body
            assert fault.findtext(f"{soap}faultcode") == xmla_server.XMLA_CLIENT_FAULT_CODE
            assert b"typed unique name" in response.body
            assert not rows
        else:
            assert fault is None, response.body
            assert response.status_code == 200
            rows_by_reference[reference] = rows

    if root_domain == "incomplete":
        return
    if root_domain != "ambiguous":
        assert rows_by_reference[key_reference] == rows_by_reference[caption_reference]
    assert rows_by_reference[key_reference] == rows_by_reference[typed_reference]
    rows = rows_by_reference[key_reference]
    expected = []
    if tree_op & 8:
        origin_uname = flat_member_name(hierarchy, "EMEA") if single_level else key_reference
        expected.append((origin_uname, "Europe", "1", "0" if single_level else "1", f"{hierarchy}.[All]"))
    if tree_op & 1 and not single_level:
        expected.append((
            f"{hierarchy}.[Country].&[EMEA]&[United Kingdom]", "United Kingdom", "0", "0", key_reference,
        ))
    assert [
        (row["MEMBER_UNIQUE_NAME"], row["MEMBER_CAPTION"], row["MEMBER_ORDINAL"],
         row["CHILDREN_CARDINALITY"], row["PARENT_UNIQUE_NAME"])
        for row in rows
    ] == expected


# ---------------------------------------------------------------------------
# Bug-XMLA-002 — unknown catalog must fail fast at Discover time
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_handle_discover_unknown_catalog_returns_xmla_fault(monkeypatch):
    """Excel's connect handshake carries the `Catalog` property. When
    the catalog does not resolve to a real model, the gateway must
    respond with an XMLA Fault so Excel surfaces ``catalog not
    found`` during connect rather than deferring the failure until
    the first MDX query (Bug-XMLA-002).
    """

    async def fake_resolve_model_id(catalog: str, tenant_slug: str, jwt_token: str):
        return None, "", None, None

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)

    discover = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>MDSCHEMA_DIMENSIONS</RequestType>
      <Restrictions><RestrictionList/></Restrictions>
      <Properties><PropertyList><Catalog>bogus_catalog</Catalog></PropertyList></Properties>
    </Discover>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_discover(
        _discover_method(discover),
        tenant_slug="demo",
        jwt_token="token",
    )

    body = response.body.decode("utf-8")
    assert response.status_code == 404
    assert "Fault" in body
    assert "bogus_catalog" in body
    assert "not found" in body.lower()


@pytest.mark.asyncio
async def test_handle_discover_server_level_requests_without_catalog(monkeypatch):
    """DISCOVER_PROPERTIES describes server capabilities. When the
    client sends the request with NO catalog in the PropertyList it
    must succeed regardless of tenant state — Excel issues this as
    part of its server-level handshake before it has committed to a
    specific catalog.

    Post-Bug-XMLA-005: this test only covers the no-catalog case. The
    companion ``test_handle_discover_properties_with_unknown_catalog_faults``
    covers the "Excel passes Catalog=bogus on DISCOVER_PROPERTIES
    during Connection.Open" case which must now fault.
    """

    async def fake_resolve_model_id(catalog: str, tenant_slug: str, jwt_token: str):
        return None, "", None, None

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)

    discover = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>DISCOVER_PROPERTIES</RequestType>
      <Restrictions><RestrictionList/></Restrictions>
      <Properties><PropertyList/></Properties>
    </Discover>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_discover(
        _discover_method(discover),
        tenant_slug="demo",
        jwt_token="token",
    )

    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "Fault" not in body


def test_discover_properties_advertises_filtered_drillthrough():
    """Bug-10943 / Bug-11451: MSOLAP asks both the pre-session DbpropMsmdSubqueries
    probe and the in-session MdpropMdxSubqueries capability probe before creating its drill command."""
    from src.dax.mdschema import build_discover_response

    names = ["ServerName", "ProviderVersion", "MdpropMdxDdlExtensions",
             "MdpropMdxSubqueries", "MdpropMdxDrillFunctions", "MdpropMdxNamedSets"]
    method = _discover_method(
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>'
        '<Discover xmlns="urn:schemas-microsoft-com:xml-analysis"><Restrictions><RestrictionList><PropertyName>'
        + ''.join(f'<Value>{name}</Value>' for name in names)
        + '</PropertyName></RestrictionList></Restrictions></Discover></soap:Body></soap:Envelope>'
    )
    root = ET.fromstring(build_discover_response(
        "DISCOVER_PROPERTIES", "m", "model-1", [], [], "https://example/xmla",
        restrictions=xmla_server._parse_restrictions(method),
    ))
    ns = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
    rows = root.findall(".//" + ns + "row")
    properties = {row.findtext(ns + "PropertyName"): row for row in rows}
    assert set(properties) == set(names)
    assert int(properties["MdpropMdxSubqueries"].findtext(ns + "Value")) & 0x20
    ddl = properties["MdpropMdxDdlExtensions"]
    assert ddl.findtext(ns + "PropertyType") == "int"
    # Bug-11412: the SSAS reference value; 0 disables Excel's Group command.
    assert ddl.findtext(ns + "Value") == "31"

    # Bug-10943: the unrestricted list MSOLAP reads at connect names the
    # server version; Excel passes a Timeline range into Show Details only for
    # a server at the SSAS 2016 (13.x) level or later.
    all_root = ET.fromstring(build_discover_response(
        "DISCOVER_PROPERTIES", "m", "model-1", [], [], "https://example/xmla",
        restrictions={},
    ))
    all_props = {row.findtext(ns + "PropertyName"): row for row in all_root.findall(".//" + ns + "row")}
    dbms = all_props["DBMSVersion"]
    assert dbms.findtext(ns + "PropertyType") == "string"
    assert int(dbms.findtext(ns + "Value").split(".")[0]) >= 13

    pre_session_names = [
        "DbpropMsmdSubqueries",
        "DbpropMsmdOptimizeResponse",
        "DbpropMsmdActivityID",
        "DbpropMsmdCurrentActivityID",
        "ApplicationContext",
    ]
    pre_method = _discover_method(
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>'
        '<Discover xmlns="urn:schemas-microsoft-com:xml-analysis"><Restrictions><RestrictionList><PropertyName>'
        + ''.join(f'<Value>{name}</Value>' for name in pre_session_names)
        + '</PropertyName></RestrictionList></Restrictions></Discover></soap:Body></soap:Envelope>'
    )
    pre_root = ET.fromstring(build_discover_response(
        "DISCOVER_PROPERTIES", "", None, [], [], "https://example/xmla",
        restrictions=xmla_server._parse_restrictions(pre_method),
    ))
    pre_props = {row.findtext(ns + "PropertyName"): row for row in pre_root.findall(".//" + ns + "row")}
    assert set(pre_props) == set(pre_session_names)
    subq = pre_props["DbpropMsmdSubqueries"]
    assert subq.findtext(ns + "PropertyType") == "int"
    assert subq.findtext(ns + "PropertyAccessType") == "ReadWrite"
    assert subq.findtext(ns + "Value") == "2"
    opt = pre_props["DbpropMsmdOptimizeResponse"]
    assert opt.findtext(ns + "PropertyType") == "int"
    assert opt.findtext(ns + "PropertyAccessType") == "ReadWrite"
    assert opt.findtext(ns + "Value") == "0"


async def test_handle_discover_properties_with_unknown_catalog_faults(monkeypatch):
    """Bug-XMLA-005 fix: Excel's Connection.Open probe issues
    DISCOVER_PROPERTIES with the target catalog in PropertyList. If
    the catalog is unknown, the gateway must fault at handshake time
    so the connection fails fast instead of deferring the error to
    the first real MDX query.
    """

    async def fake_resolve_model_id(catalog: str, tenant_slug: str, jwt_token: str):
        return None, "", None, None  # unknown catalog

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)

    discover = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Discover xmlns="urn:schemas-microsoft-com:xml-analysis">
      <RequestType>DISCOVER_PROPERTIES</RequestType>
      <Restrictions><RestrictionList/></Restrictions>
      <Properties><PropertyList><Catalog>does_not_exist_zzz</Catalog></PropertyList></Properties>
    </Discover>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_discover(
        _discover_method(discover),
        tenant_slug="demo",
        jwt_token="token",
    )

    body = response.body.decode("utf-8")
    # _soap_fault returns status 404 with a SOAP Fault body
    assert response.status_code == 404
    assert "Fault" in body
    assert "does_not_exist_zzz" in body


def test_defusedxml_rejects_xxe_payload():
    """defusedxml must reject external entity payloads with DefusedXmlException,
    not ET.ParseError. This confirms the gateway's exception handling is correct."""
    xxe = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        '<soap:Body>&xxe;</soap:Body></soap:Envelope>'
    )
    with pytest.raises(DefusedXmlException):
        ET.fromstring(xxe)


@pytest.mark.parametrize("expression", [
    "2 * [Measures].[Amount] / ([Date].[(All)], [Measures].[Amount])",
    "[Measures].[Amount] / ([Date].[(All)], [Measures].[Revenue])",
    "2 * Rank([Region].[Region].CurrentMember, [Region].[Region].Members, [Measures].[Amount])",
    "2 * Sum(Head([Region].[Region].CurrentMember.Level.Members, 2), [Measures].[Amount])",
    "[Measures].[Amount] / Average(Descendants([Geography].[Geography].[(All)], [Geography].[Geography].[Country]), [Measures].[Amount]) * 100 + 7",
])
@pytest.mark.asyncio
async def test_with_member_near_match_returns_xmla_client_fault_before_execution(monkeypatch, expression):
    """Bug-10807: restored formulas return values; unrepresented sets still fault."""
    from unittest.mock import AsyncMock
    dimension = "Geography" if "[Geography]" in expression else "Region" if "[Region]" in expression else "Date"
    expected = (None if "Head(" in expression else 107 if "Average(" in expression
                else 0.2 if "[Measures].[Revenue]" in expression else 2)
    monkeypatch.setattr(xmla_server, "_resolve_model_id", AsyncMock(return_value=("model-1", "project-1", None, None)))
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", AsyncMock(return_value="demo"))
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(return_value=(
        [{"id": "amount", "name": "Amount", "default_agg": "sum"}, {"id": "revenue", "name": "Revenue", "default_agg": "sum"}],
        [{"id": "date", "name": "Date"}, {"id": "region", "name": "Region"}, {"id": "geography", "name": "Geography"}], [],
    )))
    execute = AsyncMock(return_value={
        "columns": [dimension, "Amount", "Revenue"], "rows": [{dimension: "A", "Amount": 10, "Revenue": 50}],
        "row_count": 1, "truncated": False,
        "executed_version": "fixture-v1", "executed_epoch": 1,
        "executed_deployed_version_id": "fixture-v1", "executed_deploy_epoch": 1,
    })
    monkeypatch.setattr(xmla_server, "execute_query", execute)
    method = ET.fromstring(
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
        'WITH MEMBER [Measures].[Result] AS ' + expression +
        ' SELECT {[Measures].[Result]} ON 0' +
        (f', {{[{dimension}].[{dimension}].&amp;[A]}} ON 1' if expected is not None else '') +
        ' FROM [demo]'
        '</Statement></Command><Properties><PropertyList><Catalog>demo</Catalog></PropertyList></Properties></Execute>'
    )
    response = await xmla_server._handle_execute(method, tenant_slug="demo", jwt_token="fixture-token", session_id="fixture-session")
    root = ET.fromstring(response.body)
    soap = "{http://schemas.xmlsoap.org/soap/envelope/}"
    fault = root.find(f".//{soap}Fault")
    if expected is not None:
        assert fault is None
        assert response.status_code == 200
        namespace = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        values = root.findall(f".//{namespace}CellData/{namespace}Cell/{namespace}Value")
        assert [float(value.text) for value in values] == pytest.approx([expected])
        assert execute.await_count == (3 if "Rank(" in expression else 2)
        if "Rank(" in expression:
            # A displayed member does not narrow the level named by Rank.
            assert "WHERE" in execute.await_args_list[0].kwargs["sql"]
            assert "WHERE" not in execute.await_args_list[1].kwargs["sql"]
            assert execute.await_args_list[1].kwargs["persona_id"] == execute.await_args_list[0].kwargs["persona_id"]
            # The third read is the complete member domain, without an
            # unrelated slicer or a business measure projection.
            domain = execute.await_args_list[2].kwargs
            assert 'SELECT "Region" FROM' in domain["sql"] and 'SUM(' not in domain["sql"]
            assert domain["persona_id"] == execute.await_args_list[0].kwargs["persona_id"]
        return
    assert fault is not None
    assert fault.findtext(f"{soap}faultcode") == "XMLAnalysisError.0xc10e0002"
    error = fault.find(f"{soap}detail/{soap}Error")
    assert "Unsupported MDX calculated expression" in error.get("Description")
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_dax_row_returns_all_requested_output_names_and_typed_cells(monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr(xmla_server, "_resolve_model_id", AsyncMock(return_value=("model-1", "project-1", {"id": "persona-1"}, None)))
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", AsyncMock(return_value="demo"))
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(return_value=(
        [{"id": "revenue", "name": "Revenue", "default_agg": "sum"}, {"id": "orders", "name": "Orders", "default_agg": "count"}], [], [],
    )))
    execute = AsyncMock(return_value={"columns": ["__b0", "__b1"],
        "rows": [{"__b0": 30.5, "__b1": 2}], "row_count": 1, "truncated": False})
    monkeypatch.setattr(xmla_server, "execute_query", execute)
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", AsyncMock(
        return_value=[{"id": "model-1", "display_name": "Demo"}]))
    method = ET.fromstring('<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
        'EVALUATE ROW("First", [Revenue], "Orders", [Orders], "Again", [Revenue])'
        '</Statement></Command><Properties><PropertyList><Catalog>demo</Catalog></PropertyList></Properties></Execute>')
    response = await xmla_server._handle_execute(method, tenant_slug="demo", jwt_token="fixture-token", session_id="fixture-session")
    assert response.status_code == 200
    root = ET.fromstring(response.body)
    ns = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
    xs = "{http://www.w3.org/2001/XMLSchema}"
    fields = [
        (el.get("{urn:schemas-microsoft-com:xml-sql}field"), el.get("type"))
        for el in root.iter(f"{xs}element") if el.get("name") not in ("root", "row")
    ]
    assert fields == [("[First]", "xs:double"), ("[Orders]", "xs:long"), ("[Again]", "xs:double")], response.body.decode()
    (row,) = root.iter(f"{ns}row")
    assert [float(cell.text) for cell in row] == [30.5, 2, 30.5]
    execute.assert_awaited_once()
    assert execute.await_args.kwargs["model_id"] == "model-1"
    assert execute.await_args.kwargs["persona_id"] == "persona-1"
    # One governed value per distinct measure; the answer repeats it per name.
    assert execute.await_args.kwargs["sql"] == 'SELECT SUM("Revenue") AS "__b0", COUNT("Orders") AS "__b1" FROM "demo"'


_NATIVE_MODEL = "00000000-0000-4000-8000-000000000001"
_NATIVE_PERSONA = "00000000-0000-4000-8000-000000000002"
_NATIVE_GROUP = "00000000-0000-4000-8000-000000000003"
_NATIVE_FOREIGN = "00000000-0000-4000-8000-000000000004"
_NATIVE_OTHER_GROUP = "00000000-0000-4000-8000-000000000005"
_NATIVE_VERSION = "00000000-0000-4000-8000-000000000006"


def _native_request(query, method="Execute", catalog="acme__project__demo", statement='EVALUATE ROW("Value", [Revenue])'):
    from starlette.requests import Request
    properties = f"<Properties><PropertyList><Catalog>{catalog}</Catalog></PropertyList></Properties>"
    command = (f"<Command><Statement>{statement}</Statement></Command>" if method == "Execute"
               else f"<RequestType>{statement}</RequestType>")
    body = (f'<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>'
            f'<{method} xmlns="urn:schemas-microsoft-com:xml-analysis">{command}{properties}</{method}>'
            f'</soap:Body></soap:Envelope>').encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request({
        "type": "http", "method": "POST", "scheme": "https",
        "path": "/api/v1/xmla/msmdpump.dll", "query_string": query.encode(),
        "headers": [], "server": ("gateway.example", 443),
        "state": {"username": "fixture", "jwt_token": "fixture-token"},
    }, receive=receive)
    return request


def _native_owner_fixtures(monkeypatch, *, refused_group=None, revision=lambda: 1):
    import json
    import httpx
    from src import router_client as rc
    from unittest.mock import AsyncMock

    calls = []
    models = [{"id": _NATIVE_MODEL, "slug": "demo", "project_id": "project", "project_slug": "project",
               "deployed_version_id": _NATIVE_VERSION}]
    monkeypatch.setattr(xmla_server, "verify_jwt_token", lambda token: SimpleNamespace(tenant_id="acme"))
    monkeypatch.setattr(xmla_server, "validate_session_upstream", AsyncMock())
    monkeypatch.setattr(xmla_server, "_tenant_from_jwt", lambda token: "acme")
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", AsyncMock(return_value=models))
    monkeypatch.setattr(xmla_server, "get_model_personas", AsyncMock(return_value=[
        {"id": _NATIVE_PERSONA, "slug": "analyst"},
    ]))

    async def freshness(*_args, persona_id=None):
        return {"model_id": _NATIVE_MODEL, "model_slug": "demo", "project_slug": "project",
                "status": "active", "deployed_version_id": _NATIVE_VERSION, "deploy_epoch": revision(),
                "persona_slug": "analyst" if persona_id == _NATIVE_PERSONA else None,
                "kpi_fingerprint": "unchanged"}

    monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", freshness)
    rc._field_surface_cache.clear()
    xmla_server.member_cache._reset_for_tests()
    # Use actual bridges, not fixtures that replace their HTTP boundary.
    monkeypatch.setattr(xmla_server, "get_model_field_surface", rc.get_model_field_surface)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", rc.get_model_hierarchies)
    monkeypatch.setattr(xmla_server, "get_model_named_sets", rc.get_model_named_sets)

    def upstream(request):
        calls.append(request)
        if request.url.path.endswith("/field-surface"):
            if refused_group is not None and request.url.params.get("fact_group_id") == refused_group:
                return httpx.Response(409, json={"detail": "Requested group unavailable"})
            return httpx.Response(200, json={"measures": ["revenue"], "dimensions": [], "hierarchies": [],
                                            "hidden_measures": [], "hidden_dimensions": [],
                                            "deployed_version_id": _NATIVE_VERSION,
                                            "cacheable_with_model_revision": True})
        if request.url.path.endswith("/measures"):
            return httpx.Response(200, json=[{"id": "revenue", "name": "Revenue", "default_agg": "sum"}])
        if request.url.path.endswith("/snapshot"):
            return httpx.Response(200, json={"measures": [], "dimensions": []})
        if request.url.path.endswith("/execute"):
            if refused_group is not None and json.loads(request.content).get("fact_group_id") == refused_group:
                return httpx.Response(409, json={"detail": "Requested group unavailable"})
            return httpx.Response(200, json={"columns": ["__b0"], "rows": [{"__b0": 17}], "row_count": 1})
        return httpx.Response(200, json=[])

    real_client = httpx.AsyncClient
    monkeypatch.setattr(rc.httpx, "AsyncClient", lambda *args, **kwargs:
                        real_client(transport=httpx.MockTransport(upstream), **kwargs))
    return calls


@pytest.mark.no_field_surface_stub
@pytest.mark.asyncio
@pytest.mark.parametrize("domain_state", ["complete", "incomplete", "refused", "stale"])
async def test_native_measureless_shared_field_uses_governed_domain(
    monkeypatch, serve_live_xmla_model, domain_state,
):
    """Excel adds its row field before any measure; this is member browsing."""
    from unittest.mock import AsyncMock

    monkeypatch.setattr(xmla_server, "_resolve_model_id", AsyncMock(return_value=("model-1", "project-1", None, "fixture-v1")))
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", AsyncMock(return_value="demo"))
    serve_live_xmla_model("fixture-v1", slug="demo")
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(return_value=(
        [{"id": "actual", "name": "actual", "default_agg": "sum"}], [], [],
    )))
    monkeypatch.setattr(xmla_server, "get_model_field_surface", AsyncMock(return_value={
        "measures": {"actual"}, "dimensions": set(), "hierarchies": set(),
        "grouping": {"conformed_dimensions": [{"id": "shared", "name": "aligned_region", "data_type": "TEXT"}]},
    }))
    async def backend(**kwargs):
        assert kwargs["model_id"] == "model-1"
        assert kwargs["jwt_token"] == "fixture-token"
        assert '"aligned_region"' in kwargs["sql"] and "GROUP BY" in kwargs["sql"]
        if domain_state in {"incomplete", "refused"}:
            raise ValueError("Member domain " + domain_state)
        return {"columns": ["aligned_region"],
                "rows": [{"aligned_region": key} for key in ["A", "B", "C"]],
                "executed_deployed_version_id": "stale" if domain_state == "stale" else "fixture-v1",
                "executed_deploy_epoch": 3}

    members = AsyncMock(side_effect=AssertionError("SQL browsing belongs to router Execute"))
    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    execute = AsyncMock(side_effect=backend)
    monkeypatch.setattr(xmla_server, "execute_query", execute)
    statement = ('SELECT NON EMPTY Hierarchize(AddCalculatedMembers({DrilldownLevel('
                 '{[aligned_region].[aligned_region].[All]})})) DIMENSION PROPERTIES '
                 'PARENT_UNIQUE_NAME,HIERARCHY_UNIQUE_NAME ON COLUMNS FROM [demo] '
                 'CELL PROPERTIES VALUE, FORMAT_STRING, LANGUAGE, BACK_COLOR, FORE_COLOR, FONT_FLAGS')
    method = ET.fromstring('<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
        + statement + '</Statement></Command><Properties><PropertyList><Catalog>demo</Catalog></PropertyList></Properties></Execute>')
    response = await xmla_server._handle_execute(method, tenant_slug="tenant", jwt_token="fixture-token", session_id="shared-field")
    root = ET.fromstring(response.body)
    fault = root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault")
    if domain_state == "complete":
        assert fault is None, response.body.decode()
        namespace = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        captions = {member.findtext(namespace + "Caption") for member in root.findall(".//" + namespace + "Axes//" + namespace + "Member")}
        assert {"A", "B", "C"}.issubset(captions)
        assert root.findall(".//" + namespace + "CellData/" + namespace + "Cell") == []
    else:
        assert fault is not None
        expected = {"incomplete": "complete", "refused": "refused", "stale": "deployment"}[domain_state]
        assert expected in response.body.decode().lower()
        assert "<Caption>A</Caption>" not in response.body.decode()
    execute.assert_awaited_once()
    members.assert_not_awaited()












@pytest.mark.asyncio
@pytest.mark.parametrize("field_access", ["conformed", "catalogued", "time", "join_key", "withheld"])
async def test_session_cube_grouping_uses_governed_domain(monkeypatch, tmp_path, field_access):
    """Grouping over a flat field keeps its grain beside a same-named hierarchy."""
    from unittest.mock import AsyncMock
    from sqlglot import exp, parse_one
    from src.dax import session_store

    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(tmp_path / "sessions.json"))
    session_store._reset_for_tests()
    await session_store.put("sid-shared-group", "fixture-token", principal=("acme-demo", "2cef7279-0641-4406-9676-8d93ccc8b7b3"))
    try:
        monkeypatch.setattr(xmla_server, "_resolve_model_id", AsyncMock(return_value=("model-1", "project-1", None, "fixture-v1")))
        monkeypatch.setattr(xmla_server, "_resolve_model_slug", AsyncMock(return_value="demo"))
        monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", AsyncMock(return_value=[
            {"id": "model-1", "project_id": "project-1", "project_slug": "project", "slug": "demo",
             "deployed_version_id": "fixture-v1"},
        ]))
        monkeypatch.setattr(xmla_server, "get_kpi_catalogue_freshness", AsyncMock(return_value={
            "model_id": "model-1", "model_slug": "demo", "project_slug": "project", "status": "active",
            "deployed_version_id": "fixture-v1", "deploy_epoch": 3,
            "persona_slug": None, "kpi_fingerprint": "unchanged",
        }))
        time_collision = field_access == "time"
        grouped_namespace = "Time" if time_collision else "Dimensions"
        flat_wire = "[Time].[aligned_region (Attribute)]" if time_collision else "[Dimensions].[aligned_region]"
        hierarchy_wire = "[Time].[aligned_region]" if time_collision else "[Hierarchies].[aligned_region]"
        grouped_wire = f"[{grouped_namespace}].[aligned_region]"
        hierarchies = [] if field_access == "conformed" else [{
            "id": "regions", "name": "aligned_region",
            "dimension_kind": "time" if time_collision else None,
            "levels": [{"name": "SalesArea", "ordinal": 0, "key_attribute_id": "sales-area"}],
        }]
        field = {"id": "shared", "name": "aligned_region", "data_type": "TEXT",
                 "source_column_id": "aligned", "is_time_dim": time_collision}
        calendar_period = {"id": "calendar", "name": "calendar_period",
                           "source_column_id": "sales-area", "data_type": "TEXT"}
        admitted = field_access in {"catalogued", "time"}
        monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(return_value=(
            [{"id": "actual", "name": "actual", "default_agg": "sum"}],
            ([field] if admitted or field_access == "withheld" else [])
            + ([calendar_period] if time_collision else []), hierarchies,
        )))
        monkeypatch.setattr(xmla_server, "get_model_field_surface", AsyncMock(return_value={
            "measures": {"actual"}, "dimensions": ({field["id"]} if admitted else set())
            | ({calendar_period["id"]} if time_collision else set()),
            "hierarchies": {h["id"] for h in hierarchies},
            "grouping": {"conformed_dimensions": [field] if field_access == "conformed" else []},
        }))

        async def bind(model_id, statements, token, *, persona_id, deployed_version_id):
            assert (model_id, token, deployed_version_id) == ("model-1", "fixture-token", "fixture-v1")
            assert statements == ['SELECT "aligned_region" FROM "demo" LIMIT 0']
            return [{**field, "kind": "dimension"}] if field_access == "join_key" else []

        bound_join_keys = AsyncMock(side_effect=bind)
        monkeypatch.setattr(xmla_server, "bound_join_key_fields", bound_join_keys)
        sql_calls = []

        async def backend(**kwargs):
            sql = kwargs["sql"]
            sql_calls.append(sql)
            if '"calendar_period"' in sql:
                values = {"aligned_region": "A", "calendar_period": "Calendar A", "actual": 7}
                row = {}
                for projection in parse_one(sql, read="postgres").expressions:
                    column = projection.find(exp.Column)
                    row[projection.alias_or_name] = values[column.name]
                return {"columns": list(row), "rows": [row], "truncated": False,
                        "executed_deployed_version_id": "fixture-v1", "executed_deploy_epoch": 3}
            if "SUM(" not in sql.upper():
                return {"columns": ["aligned_region"], "truncated": False,
                        "rows": [{"aligned_region": key} for key in ["A", "B", "C"]],
                        "executed_deployed_version_id": "fixture-v1", "executed_deploy_epoch": 3}
            total = 30.0 if "'A'" in sql and "'B'" in sql else 5.0
            return {
                "columns": ["actual"],
                "rows": [{"actual": total}],
                "truncated": False,
                "executed_deployed_version_id": "fixture-v1",
                "executed_deploy_epoch": 3,
            }

        members = AsyncMock(side_effect=AssertionError("SQL browsing belongs to router Execute"))
        monkeypatch.setattr(xmla_server, "get_dimension_members", members)
        monkeypatch.setattr(xmla_server, "execute_query", backend)

        create_stmt = (
            "CREATE SESSION CUBE [Grouped shared] FROM [demo] ("
            "MEASURE [demo].[actual] AS [actual], "
            f"DIMENSION [demo].{flat_wire} HIDDEN AS _XL_GROUPING77, "
            f"DIMENSION {grouped_wire} NOT_RELATED_TO_FACTS FROM _XL_GROUPING77 ("
            "LEVEL [(All)], LEVEL [Region1] GROUPING, LEVEL [aligned_region], "
            "GROUP [Region1].[North] ("
            f"MEMBER {flat_wire}.&amp;[A], "
            f"MEMBER {flat_wire}.&amp;[B])))"
        )
        create_el = ET.fromstring(
            '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
            + create_stmt
            + '</Statement></Command><Properties><PropertyList><Catalog>demo</Catalog></PropertyList></Properties></Execute>'
        )
        create_resp = await xmla_server._handle_execute(
            create_el, tenant_slug="tenant", jwt_token="fixture-token", session_id="sid-shared-group",
        )
        fault = ET.fromstring(create_resp.body).find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault")
        if field_access != "withheld":
            assert fault is None, create_resp.body.decode()
        if admitted or field_access == "withheld":
            discover_base = ET.fromstring(
                '<Discover xmlns="urn:schemas-microsoft-com:xml-analysis">'
                '<RequestType>MDSCHEMA_HIERARCHIES</RequestType>'
                '<Properties><PropertyList><Catalog>demo</Catalog></PropertyList></Properties>'
                '</Discover>'
            )
            metadata = await xmla_server._handle_discover(
                discover_base, tenant_slug="tenant", jwt_token="fixture-token",
                session_id="sid-shared-group",
            )
            ns = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
            identities = {
                name.text for name in ET.fromstring(metadata.body).iter(ns + "HIERARCHY_UNIQUE_NAME")
            }
            assert hierarchy_wire in identities
            assert (flat_wire in identities) == admitted
            if time_collision:
                rows = ET.fromstring(metadata.body).findall(".//" + ns + "row")
                names = {row.findtext(ns + "HIERARCHY_UNIQUE_NAME"): row.findtext(ns + "HIERARCHY_NAME")
                         for row in rows}
                assert names[flat_wire] == "aligned_region (Attribute)"
                assert names[hierarchy_wire] == "aligned_region"
        if field_access == "withheld":
            assert fault is not None
            assert "[demo].[Dimensions].[aligned_region] is unavailable" in create_resp.body.decode()
            assert await xmla_server.session_cubes.lookup("sid-shared-group", "demo", "Grouped shared") is None
            assert not sql_calls
            return

        discover_el = ET.fromstring(
            '<Discover xmlns="urn:schemas-microsoft-com:xml-analysis">'
            '<RequestType>MDSCHEMA_MEMBERS</RequestType>'
            '<Restrictions><RestrictionList>'
            '<CUBE_NAME>Grouped shared</CUBE_NAME>'
            f'<LEVEL_UNIQUE_NAME>{grouped_wire}.[Region1]</LEVEL_UNIQUE_NAME>'
            '</RestrictionList></Restrictions>'
            '<Properties><PropertyList><Catalog>demo</Catalog></PropertyList></Properties>'
            '</Discover>'
        )
        discover_resp = await xmla_server._handle_discover(
            discover_el, tenant_slug="tenant", jwt_token="fixture-token", session_id="sid-shared-group",
        )
        discover_root = ET.fromstring(discover_resp.body)
        assert discover_root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is None
        rowset_ns = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
        discovered_captions = [
            row.findtext(rowset_ns + "MEMBER_CAPTION")
            for row in discover_root.findall(".//" + rowset_ns + "row")
        ]
        assert discovered_captions == ["North", "Other"]
        assert all("SUM(" not in sql.upper() for sql in sql_calls)

        browse_stmt = (
            "SELECT NON EMPTY Hierarchize(AddCalculatedMembers({DrilldownLevel("
            f"{{{grouped_wire}.[All]}})}})) DIMENSION PROPERTIES "
            "PARENT_UNIQUE_NAME,HIERARCHY_UNIQUE_NAME ON COLUMNS FROM [Grouped shared]"
        )
        browse_el = ET.fromstring(
            '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
            + browse_stmt
            + '</Statement></Command><Properties><PropertyList><Catalog>demo</Catalog></PropertyList></Properties></Execute>'
        )
        browse_resp = await xmla_server._handle_execute(
            browse_el, tenant_slug="tenant", jwt_token="fixture-token", session_id="sid-shared-group",
        )
        browse_root = ET.fromstring(browse_resp.body)
        assert browse_root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is None, browse_resp.body.decode()
        namespace = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        browse_captions = {
            member.findtext(namespace + "Caption")
            for member in browse_root.findall(".//" + namespace + "Axes//" + namespace + "Member")
        }
        assert {"North", "Other"}.issubset(browse_captions)
        assert all("SUM(" not in sql.upper() for sql in sql_calls)

        query_stmt = (
            "SELECT {[Measures].[actual]} ON 0, "
            f"{{{grouped_wire}.[Region1].Members}} ON 1 "
            "FROM [Grouped shared]"
        )
        query_el = ET.fromstring(
            '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
            + query_stmt
            + '</Statement></Command><Properties><PropertyList><Catalog>demo</Catalog></PropertyList></Properties></Execute>'
        )
        query_resp = await xmla_server._handle_execute(
            query_el, tenant_slug="tenant", jwt_token="fixture-token", session_id="sid-shared-group",
        )
        query_root = ET.fromstring(query_resp.body)
        assert query_root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is None, query_resp.body.decode()
        namespace = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        axis_captions = [
            member.findtext(namespace + "Caption")
            for member in query_root.findall(".//" + namespace + "Axes/" + namespace + "Axis[@name='Axis1']//" + namespace + "Member")
        ]
        cell_values = [
            float(cell.findtext(namespace + "Value"))
            for cell in query_root.findall(".//" + namespace + "CellData/" + namespace + "Cell")
        ]
        assert axis_captions == ["North", "Other"]
        assert cell_values == [30.0, 5.0]
        assert any("IN ('A', 'B')" in sql for sql in sql_calls), sql_calls
        assert len([sql for sql in sql_calls if "SUM(" not in sql.upper()]) == 3
        members.assert_not_awaited()
        if admitted:
            bound_join_keys.assert_not_awaited()
        if time_collision:
            flat_members = AsyncMock(return_value={"members": [{"name": "A"}]})
            hierarchy_members = AsyncMock(return_value={
                "members": [{"level_name": "SalesArea", "key_value": "Calendar A"}],
            })
            monkeypatch.setattr(xmla_server, "get_dimension_members", flat_members)
            monkeypatch.setattr(xmla_server, "get_hierarchy_preview", hierarchy_members)
            for wire, level, expected in (
                (flat_wire, "aligned_region", "A"), (hierarchy_wire, "SalesArea", "Calendar A"),
            ):
                discover = ET.fromstring(
                    '<Discover xmlns="urn:schemas-microsoft-com:xml-analysis">'
                    '<RequestType>MDSCHEMA_MEMBERS</RequestType><Restrictions><RestrictionList>'
                    f'<LEVEL_UNIQUE_NAME>{wire}.[{level}]</LEVEL_UNIQUE_NAME>'
                    '</RestrictionList></Restrictions><Properties><PropertyList><Catalog>demo</Catalog>'
                    '</PropertyList></Properties></Discover>'
                )
                result = await xmla_server._handle_discover(
                    discover, tenant_slug="tenant", jwt_token="fixture-token", session_id="sid-shared-group",
                )
                rows = ET.fromstring(result.body).findall(".//" + rowset_ns + "row")
                assert [(row.findtext(rowset_ns + "HIERARCHY_UNIQUE_NAME"),
                         row.findtext(rowset_ns + "MEMBER_CAPTION")) for row in rows] == [(wire, expected)]
            assert flat_members.await_args.args[1] == "aligned_region"
            assert hierarchy_members.await_args.kwargs["hierarchy_id"] == "regions"

            async def execute(statement):
                request = ET.fromstring(
                    '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
                    + statement
                    + '</Statement></Command><Properties><PropertyList><Catalog>demo</Catalog>'
                    '</PropertyList></Properties></Execute>'
                )
                result = await xmla_server._handle_execute(
                    request, tenant_slug="tenant", jwt_token="fixture-token", session_id="sid-shared-group",
                )
                root = ET.fromstring(result.body)
                assert root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is None, result.body.decode()
                return root

            await execute(
                "CREATE SESSION CUBE [Two time fields] FROM [demo] ("
                "MEASURE [demo].[actual] AS [actual], "
                f"DIMENSION [demo].{flat_wire}, DIMENSION [demo].{hierarchy_wire})"
            )
            for cube in ("demo", "Two time fields"):
                sql_calls.clear()
                result = await execute(
                    f"SELECT {{[Measures].[actual]}} ON 0, "
                    f"NON EMPTY CrossJoin({flat_wire}.[aligned_region].Members, {hierarchy_wire}.[SalesArea].Members) "
                    f"ON 1 FROM [{cube}]"
                )
                axis = result.find(".//" + namespace + "Axis[@name='Axis1']")
                assert [member.text for member in axis.iter(namespace + "Caption")] == ["A", "Calendar A"], cube
                cells = result.findall(".//" + namespace + "CellData/" + namespace + "Cell")
                assert [float(cell.findtext(namespace + "Value")) for cell in cells] == [7], cube
                assert any('"aligned_region"' in sql and '"calendar_period"' in sql for sql in sql_calls), sql_calls
            sql_calls.clear()
            dax = await execute(
                "EVALUATE SUMMARIZECOLUMNS('demo'[aligned_region], "
                "'aligned_region'[SalesArea], \"Result\", [actual])"
            )
            dax_row, = dax.findall(".//" + rowset_ns + "row")
            assert [value.text for value in dax_row] == ["A", "Calendar A", "7"]
            assert any('"aligned_region"' in sql and '"calendar_period"' in sql for sql in sql_calls), sql_calls
            bound_join_keys.assert_not_awaited()
    finally:
        session_store._reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.no_field_surface_stub
async def test_native_url_scope_reaches_execute_and_dmv_and_resets(monkeypatch):
    import json
    from src import router_client as rc

    calls = _native_owner_fixtures(monkeypatch)
    query = (f"model_id={_NATIVE_MODEL}&persona_id={_NATIVE_PERSONA}&fact_group_id={_NATIVE_GROUP}"
             f"&model_fact_group={_NATIVE_FOREIGN}:{_NATIVE_OTHER_GROUP}")
    response = await xmla_server.xmla_server_endpoint(_native_request(query))
    assert response.status_code == 200, response.body.decode()
    ns = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
    assert [float(cell.text) for cell in ET.fromstring(response.body).iter(f"{ns}_x005B_Value_x005D_")] == [17]
    execute = next(r for r in calls if r.url.path.endswith("/execute"))
    body = json.loads(execute.content)
    assert body["model_id"] == _NATIVE_MODEL
    assert body["persona_id"] == _NATIVE_PERSONA
    assert body["fact_group_id"] == _NATIVE_GROUP
    assert body["model_fact_groups"] == {_NATIVE_FOREIGN: _NATIVE_OTHER_GROUP}
    assert body["model_personas"] == {_NATIVE_MODEL: _NATIVE_PERSONA}
    assert rc.xmla_query_scope.get() == {}

    response = await xmla_server.xmla_server_endpoint(_native_request(
        query, statement="SELECT * FROM $SYSTEM.TMSCHEMA_MEASURES",
    ))
    assert response.status_code == 200, response.body.decode()
    assert "Revenue" in response.body.decode()
    assert rc.xmla_query_scope.get() == {}
    metadata_calls = [r for r in calls if r.url.path.endswith(("/measures", "/field-surface"))]
    assert metadata_calls
    for request in metadata_calls:
        assert request.url.params["fact_group_id"] == _NATIVE_GROUP
        assert request.url.params["expected_deployed_version_id"] == _NATIVE_VERSION
        assert request.url.params["model_persona"] == f"{_NATIVE_MODEL}:{_NATIVE_PERSONA}"

    # Excel's first message to any address names no catalogue (Bug-19480).
    response = await xmla_server.xmla_server_endpoint(_native_request(
        query, method="Discover", catalog="", statement="DISCOVER_PROPERTIES",
    ))
    assert response.status_code == 200, response.body.decode()
    assert "Fault" not in response.body.decode()
    assert rc.xmla_query_scope.get() == {}

    calls.clear()
    response = await xmla_server.xmla_server_endpoint(_native_request(""))
    assert response.status_code == 200, response.body.decode()
    automatic = json.loads(next(r for r in calls if r.url.path.endswith("/execute")).content)
    assert not {"fact_group_id", "model_fact_groups", "model_personas"} & automatic.keys()
    assert rc.xmla_query_scope.get() == {}


@pytest.mark.asyncio
@pytest.mark.no_field_surface_stub
@pytest.mark.parametrize("query", [
    f"model_id={_NATIVE_FOREIGN}&fact_group_id={_NATIVE_GROUP}",
    f"model_id={_NATIVE_MODEL}&persona_id={_NATIVE_FOREIGN}",
    f"model_id={_NATIVE_MODEL}&fact_group_id={_NATIVE_GROUP}&model_fact_group={_NATIVE_MODEL}:{_NATIVE_OTHER_GROUP}",
    f"model_id={_NATIVE_MODEL}&fact_group_id=not-an-id",
    f"fact_group_id={_NATIVE_GROUP}",
])
async def test_native_conflicting_connection_refuses_before_query(monkeypatch, query):
    from src import router_client as rc
    calls = _native_owner_fixtures(monkeypatch)
    for request in (_native_request(query),
                    _native_request(query, method="Discover", catalog="", statement="DISCOVER_PROPERTIES")):
        response = await xmla_server.xmla_server_endpoint(request)
        assert response.status_code == 400
        assert ET.fromstring(response.body).find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is not None
        assert not any(r.url.path.endswith("/execute") for r in calls)
        assert rc.xmla_query_scope.get() == {}


@pytest.mark.asyncio
@pytest.mark.no_field_surface_stub
@pytest.mark.parametrize("statement", [
    'EVALUATE ROW("Value", [Revenue])', "SELECT * FROM $SYSTEM.TMSCHEMA_MEASURES",
])
async def test_native_statements_reread_the_model_only_when_it_changes(monkeypatch, statement):
    """Bug-19449: one Excel click sends many statements over the same model."""
    epoch = 1
    calls = _native_owner_fixtures(monkeypatch, revision=lambda: epoch)

    async def model_reads():
        calls.clear()
        response = await xmla_server.xmla_server_endpoint(_native_request("", statement=statement))
        body = response.body.decode()
        assert response.status_code == 200 and "Fault" not in body, body
        return {r.url.path.rsplit("/", 1)[-1] for r in calls} & {
            "measures", "dimensions", "with-levels", "field-surface"}

    everything = {"measures", "dimensions", "with-levels", "field-surface"}
    # Measure expressions are never kept, so that listing always asks the router.
    reread = {"field-surface"} if "TMSCHEMA" in statement else set()
    assert await model_reads() == everything
    assert await model_reads() == reread
    epoch = 2
    assert await model_reads() == everything


@pytest.mark.asyncio
@pytest.mark.no_field_surface_stub
async def test_native_rejected_group_has_no_unscoped_retry_or_partial_catalog(monkeypatch):
    from src import router_client as rc
    calls = _native_owner_fixtures(monkeypatch, refused_group=_NATIVE_OTHER_GROUP)
    query = f"model_id={_NATIVE_MODEL}&fact_group_id={_NATIVE_OTHER_GROUP}"
    for method, catalog, statement in [
        ("Execute", "acme__project__demo", 'EVALUATE ROW("Value", [Revenue])'),
        ("Discover", "acme__project__demo", "MDSCHEMA_MEASURES"),
        ("Discover", "", "DISCOVER_DATASOURCES"),
    ]:
        response = await xmla_server.xmla_server_endpoint(_native_request(
            query, method=method, catalog=catalog, statement=statement,
        ))
        # Both paths retain a SOAP fault; MSOLAP must be able to report the
        # refusal and recover instead of retrying a transport failure forever.
        assert response.status_code == 200
        assert ET.fromstring(response.body).find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is not None
        assert "Revenue" not in response.body.decode()
        assert rc.xmla_query_scope.get() == {}
    import json
    execute_calls = [r for r in calls if r.url.path.endswith("/execute")]
    assert len(execute_calls) == 1
    assert json.loads(execute_calls[0].content)["fact_group_id"] == _NATIVE_OTHER_GROUP
    verdict_calls = [r for r in calls if r.url.path.endswith("/field-surface")]
    assert verdict_calls and all(r.url.params["fact_group_id"] == _NATIVE_OTHER_GROUP for r in verdict_calls)


def test_native_discovered_datasource_retains_declared_connection_scope():
    from urllib.parse import urlsplit, parse_qs
    query = f"model_id={_NATIVE_MODEL}&fact_group_id={_NATIVE_GROUP}"
    response = xmla_server._build_datasources_server("https://gateway.example/api/v1/xmla/acme?" + query)
    root = ET.fromstring(response.body)
    url = next(el.text for el in root.iter() if el.tag.endswith("}URL"))
    assert urlsplit(url).path == "/api/v1/xmla/"
    assert parse_qs(urlsplit(url).query) == {"model_id": [_NATIVE_MODEL], "fact_group_id": [_NATIVE_GROUP]}





@pytest.mark.asyncio
@pytest.mark.parametrize("expression,source_value", [
    ("25 % 6", 1),
    ("25 % 0", None),
    ("NULL % 6", 0),
    ("25 % NULL", None),
    ("NULL % NULL", None),
])
async def test_native_modulo_xmla_returns_the_governed_value(monkeypatch, expression, source_value):
    """Bug-12664 and Bug-16775: native modulo survives member scans and returns governed cells."""
    from unittest.mock import AsyncMock
    from xml.sax.saxutils import escape
    from sqlglot import exp, parse_one

    monkeypatch.setattr(xmla_server, "_resolve_model_id", AsyncMock(return_value=("model-1", "project-1", None, None)))
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", AsyncMock(return_value="math_model"))
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(return_value=([], [], [])))
    execute = AsyncMock(return_value={
        "columns": ["Remainder"], "rows": [{"Remainder": source_value}],
        "row_count": 1, "truncated": False,
    })
    monkeypatch.setattr(xmla_server, "execute_query", execute)
    mdx = ("WITH MEMBER [Measures].[Remainder] AS '" + expression
           + "' SELECT {[Measures].[Remainder]} ON 0 FROM [math_model]")
    method = ET.fromstring(
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
        + escape(mdx) + '</Statement></Command><Properties><PropertyList>'
        '<Catalog>math_model</Catalog></PropertyList></Properties></Execute>'
    )
    response = await xmla_server._handle_execute(
        method, tenant_slug="demo", jwt_token="fixture-token", session_id="fixture-session",
    )
    root = ET.fromstring(response.body)
    assert root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault") is None, response.body.decode()
    execute.assert_awaited_once()
    kwargs = execute.await_args.kwargs
    assert kwargs["model_id"] == "model-1"
    assert kwargs["protocol"] == "jdbc"
    assert parse_one(kwargs["sql"], read="postgres").find(exp.Mod) is not None
    ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    values = [cell.findtext(f"{ns}Value") for cell in root.findall(f".//{ns}CellData/{ns}Cell")]
    if source_value is None:
        assert not any(value not in (None, "") for value in values)
    else:
        assert [float(value) for value in values] == [source_value]


@pytest.mark.asyncio
async def test_bug12401_default_created_bigint_measure_executes_without_rounding(monkeypatch):
    from shared.schemas.domains.dimensions_measures import MeasureCreate
    from src.dax.mdschema import measure_data_type

    metadata = MeasureCreate(name='qty').model_dump(mode='json')
    assert metadata['data_type'] == 'numeric'
    metadata.update(id='measure-qty', source_column_id='source-qty', source_column_data_type='BIGINT')
    assert measure_data_type(metadata) == '20'

    async def resolve(*_args, **_kwargs):
        xmla_server._remember_model_slug('model-bigint', {'slug': 'sales'})
        return 'model-bigint', 'project-bigint', None, None

    async def measures(*_args, **_kwargs):
        return [metadata]

    async def dimensions(*_args, **_kwargs):
        return []

    queries = []

    async def execute(model_id, sql, *args, **kwargs):
        queries.append(sql)
        # A router-returned exact integer exceeding double's exact range.
        return {'columns': ['qty'], 'rows': [{'qty': '1152921504606846977'}]}

    monkeypatch.setattr(xmla_server, '_resolve_model_id', resolve)
    monkeypatch.setattr(xmla_server, 'get_model_measures', measures)
    monkeypatch.setattr(xmla_server, 'get_model_dimensions', dimensions)
    monkeypatch.setattr(xmla_server, 'execute_query', execute)
    method = _execute_method('''<Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>SELECT {[Measures].[qty]} ON COLUMNS FROM [sales]</Statement></Command>
      <Properties><PropertyList><Catalog>sales</Catalog></PropertyList></Properties>
    </Execute>''')
    response = await xmla_server._handle_execute(
        method, tenant_slug='demo', jwt_token='token', session_id='bug12401',
    )
    body = response.body.decode()
    assert response.status_code == 200 and queries
    assert '<Value xsi:type="xsd:long">1152921504606846977</Value>' in body
    assert '<Value xsi:type="xsd:double">' not in body
    assert '<soap11env:Fault>' not in body
