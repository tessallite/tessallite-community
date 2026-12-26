"""Bug-3617 (Phase 0.5c): the gateway preview-member mapping carries the member
KEY, CAPTION, and ancestor key PATH separately from the display name.

These are the fields the canonical member-identity layer (Phase 1/2) needs:
- ``key``     -> MEMBER_KEY / the key segment of MEMBER_UNIQUE_NAME
- ``caption`` -> MEMBER_CAPTION (may differ from the key)
- ``key_path``-> ancestor-first key path for the canonical composite uname,
                 present only when the model-service supplied one.
"""
from __future__ import annotations

import pytest

from src.dax.xmla_server import _to_preview_member_row

pytestmark = pytest.mark.unit


def test_carry_key_caption_and_path_when_present():
    row = _to_preview_member_row(
        {
            "key_value": "4",
            "caption": "April",
            "key_path": ["2025", "4"],
            "parent_key": "2025",
            "level_name": "Month",
        },
        ordinal=3,
    )
    assert row["key"] == "4"
    assert row["caption"] == "April"
    assert row["key_path"] == ["2025", "4"]
    assert row["parent"] == "2025"
    assert row["level"] == "Month"
    # name stays = key_value for back-compat with the caption-form emit (Phase 2).
    assert row["name"] == "4"


def test_caption_defaults_to_key_when_absent():
    row = _to_preview_member_row({"key_value": "DE"}, ordinal=0)
    assert row["key"] == "DE"
    assert row["caption"] == "DE"
    assert row["key_path"] is None


def test_key_path_none_when_not_a_list():
    row = _to_preview_member_row(
        {"key_value": "X", "key_path": "not-a-list"}, ordinal=0
    )
    assert row["key_path"] is None


def test_key_path_preserves_scalar_types():
    row = _to_preview_member_row(
        {"key_value": "4", "key_path": [2025, 4]}, ordinal=0
    )
    assert row["key_path"] == [2025, 4]


def test_preview_keeps_null_key_type_and_blank_caption():
    row = _to_preview_member_row(
        {"value": None, "key": None, "caption": None, "key_path": [None]},
        ordinal=0,
    )
    assert row["key"] is None
    assert row["key_path"] == [None]
    assert row["caption"] == "(blank)"


def test_additive_typed_preview_values_override_legacy_text():
    from shared.schemas.domains.hierarchies import HierarchyPreviewMember

    member = HierarchyPreviewMember(
        level_ordinal=2, level_name="Month", key_value="4", value=4,
        value_present=True, caption="April", key_path=["2025", "4"],
        value_path=[2025, 4], parent_key="2025", parent_value=2025,
        parent_value_present=True,
    )
    row = _to_preview_member_row(member.model_dump(), ordinal=0)
    assert row["key"] == 4
    assert row["key_path"] == [2025, 4]
    assert row["parent"] == 2025

def test_serialized_preview_identity_is_the_discovered_and_execute_identity():
    """T-XMLA-02: producer JSON survives the Discover boundary byte-for-byte."""
    from defusedxml import ElementTree as ET

    from shared.schemas.domains.hierarchies import HierarchyPreviewMember
    from src.dax.member_uname import canonical_member_uname
    from src.dax.mdschema import build_discover_response

    producer_json = HierarchyPreviewMember(
        level_ordinal=1, level_name="Month", key_value="4", value=4,
        value_present=True, caption="April", key_path=["2025", "4"],
        value_path=[2025, 4], parent_key="2025", parent_value=2025,
        parent_value_present=True,
    ).model_dump(mode="json")
    preview_row = _to_preview_member_row(producer_json, ordinal=0)
    dimensions = [{
        "name": "Calendar", "source": "hierarchy",
        "levels": [{"name": "Year"}, {"name": "Month"}],
    }]
    xml = build_discover_response(
        request_type="MDSCHEMA_MEMBERS", catalog_name="model", model_id="model",
        measures=[], dimensions=dimensions,
        member_data={"Calendar": {"members_by_level": {
            0: [{"name": "2025", "key": 2025, "key_path": [2025], "caption": "2025"}],
            1: [preview_row],
        }}},
    )
    root = ET.fromstring(xml)
    discovered_names = [
        element.text for element in root.iter()
        if element.tag.endswith("MEMBER_UNIQUE_NAME")
    ]
    from src.dax.cube_model import hierarchy_unique_name_for
    execute_name = canonical_member_uname(
        hierarchy_unique_name_for(dimensions[0]), "Month",
        producer_json["value_path"], is_multi_level=True,
    )
    assert execute_name in discovered_names


def test_preview_carries_decimal_key_and_path_type_metadata():
    row = _to_preview_member_row(
        {
            "value": "9007199254740993.125", "value_present": True,
            "value_type": "decimal", "value_path": ["2024", "9007199254740993.125"],
            "value_path_types": ["integer", "decimal"],
            "key_value": "legacy text", "key_path": ["2024", "legacy text"],
        },
        ordinal=0,
    )
    assert row["key"] == "9007199254740993.125"
    assert row["key_path"] == ["2024", "9007199254740993.125"]
    assert row["value_type"] == "decimal"
    assert row["value_path_types"] == ["integer", "decimal"]


@pytest.mark.asyncio
async def test_decimal_preview_http_transport_survives_mdschema_member_identity(monkeypatch):
    from decimal import Decimal
    from defusedxml import ElementTree as ET
    import httpx

    from shared.schemas.domains.hierarchies import HierarchyPreviewMember
    from src import router_client
    from src.dax import mdschema, xmla_server
    from src.dax.cube_model import hierarchy_unique_name_for
    from src.dax.member_uname import canonical_member_uname, parse_member_uname
    from src.dax.mdschema import build_discover_response

    huge = Decimal("9007199254740993.125")
    producer = HierarchyPreviewMember(
        level_ordinal=1, level_name="Month", key_value=str(huge), value=huge,
        value_present=True, value_type="decimal",
        value_path_types=["integer", "decimal"], caption="Exact decimal",
        key_path=["2024", str(huge)], value_path=[2024, huge],
        parent_key="2024", parent_value=2024, parent_value_present=True,
    ).model_dump(mode="json")
    wire = {"members": [producer], "levels": ["Year", "Month"]}
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(200, json=wire, request=request)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        router_client.httpx, "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    received = await router_client.get_hierarchy_preview(
        "model-id", "hierarchy-id", "tenant", "token", "project-id",
        sample_size=20, expand_level=1, include_key_path=True,
    )
    assert calls and calls[0].method == "GET"
    preview_row = _to_preview_member_row(received["members"][0], ordinal=0)
    assert preview_row["value_type"] == "decimal"
    assert preview_row["value_path_types"] == ["integer", "decimal"]

    hierarchy = {"name": "Calendar", "levels": [{"name": "Year"}, {"name": "Month"}]}
    dimensions = [{"name": "Calendar", "source": "hierarchy", "levels": hierarchy["levels"]}]
    xml = build_discover_response(
        request_type="MDSCHEMA_MEMBERS", catalog_name="model", model_id="model-id",
        measures=[], dimensions=dimensions, member_data={"Calendar": {
            "members_by_level": {
                0: [{"name": "2024", "key": 2024, "key_path": [2024], "caption": "2024"}],
                1: [preview_row],
            },
        }},
    )
    root = ET.fromstring(xml)
    discovered = [element.text for element in root.iter() if element.tag.endswith("MEMBER_UNIQUE_NAME")]
    canonical = canonical_member_uname(
        hierarchy_unique_name_for(hierarchy), "Month", [2024, huge], is_multi_level=True,
    )
    assert canonical in discovered
    assert parse_member_uname(canonical)[3] == [2024, huge]
    assert xmla_server._member_level_index(
        canonical, None, dimensions[0], ["Year", "Month"], 2,
    ) == 1
    echoed_path = mdschema._resolve_member_key_path(
        preview_row, str(huge), "2024", 1, {1: [preview_row]}, canonical,
    )
    assert echoed_path == [2024, huge]


@pytest.mark.parametrize("drilled,load_parent", [(False, False), (True, False), (True, True)])
def test_preview_decimal_without_path_preserves_canonical_member_identity(drilled, load_parent):
    from decimal import Decimal
    from defusedxml import ElementTree as ET
    from shared.schemas.domains.hierarchies import HierarchyPreviewMember
    from src.dax.cube_model import hierarchy_unique_name_for
    from src.dax.member_uname import canonical_member_uname
    from src.dax.mdschema import build_discover_response

    value = Decimal("9007199254740993.1234567890123456789")
    dimensions = [{"name": "Exact", "source": "hierarchy", "levels": (
        [{"name": "Parent"}, {"name": "Key"}] if drilled else [{"name": "Key"}]
    )}]
    hierarchy = hierarchy_unique_name_for(dimensions[0])
    parent = canonical_member_uname(hierarchy, "Parent", [2024], is_multi_level=True)
    producer = HierarchyPreviewMember(
        level_ordinal=int(drilled), level_name="Key", key_value=str(value),
        value=value, value_present=True, value_type="decimal",
        parent_key="2024" if drilled else None,
    ).model_dump(mode="json")
    row = _to_preview_member_row(producer, ordinal=0)
    assert row["value_present"] is True and row["value"] == str(value)
    by_level = {int(drilled): [row]}
    if load_parent:
        by_level[0] = [{"name": "2024", "value": 2024, "value_present": True, "key": 2024}]
    xml = ET.fromstring(build_discover_response(
        request_type="MDSCHEMA_MEMBERS", catalog_name="demo", model_id="m1",
        measures=[], dimensions=dimensions,
        restrictions={"MEMBER_UNIQUE_NAME": [parent], "TREE_OP": ["1"]} if drilled and not load_parent else {},
        member_data={"Exact": {"members_by_level": by_level}},
    ))
    expected = canonical_member_uname(
        hierarchy, "Key", [2024, value] if drilled else [value], is_multi_level=drilled,
    )
    assert expected in [node.text for node in xml.iter() if node.tag.endswith("MEMBER_UNIQUE_NAME")]


@pytest.mark.asyncio
@pytest.mark.parametrize("tree_op", ["1", "4"])
async def test_f2_decimal_preview_drill_and_siblings_keep_typed_leaf(monkeypatch, tree_op):
    from decimal import Decimal
    from defusedxml import ElementTree as ET
    from shared.schemas.domains.hierarchies import HierarchyPreviewMember
    from src.dax import xmla_server
    from src.dax.cube_model import hierarchy_unique_name_for
    from src.dax.member_uname import canonical_member_uname
    from src.dax.mdschema import build_discover_response

    values = [Decimal("9007199254740993.1234567890123456789"), Decimal("0.00")]
    dimension = {"name": "Exact", "source": "hierarchy", "hierarchy_id": "h1",
                 "levels": [{"name": "Parent"}, {"name": "Key"}]}
    hierarchy = hierarchy_unique_name_for(dimension)
    expected = [canonical_member_uname(hierarchy, "Key", [2024, value], is_multi_level=True)
                for value in values]
    parent = canonical_member_uname(hierarchy, "Parent", [2024], is_multi_level=True)
    restrictions = {"MEMBER_UNIQUE_NAME": [parent if tree_op == "1" else expected[0]],
                    "TREE_OP": [tree_op]}

    async def preview(**kwargs):
        if kwargs["expand_level"] == 0:
            return {"members": [{"level_name": "Parent", "value": 2024, "value_present": True}]}
        assert kwargs["parent_key"] == 2024
        return {"members": [HierarchyPreviewMember(
            level_ordinal=1, level_name="Key", key_value=str(value), value=value,
            value_present=True, value_type="decimal", parent_key="2024",
        ).model_dump(mode="json") for value in values], "levels": ["Parent", "Key"]}

    monkeypatch.setattr(xmla_server, "get_hierarchy_preview", preview)
    data = await xmla_server._load_hierarchy_member_data(
        model_id="m1", project_id="p1", dimension=dimension, tenant_slug="demo",
        jwt_token="test-token", restrictions=restrictions,
    )
    xml = ET.fromstring(build_discover_response(
        request_type="MDSCHEMA_MEMBERS", catalog_name="demo", model_id="m1",
        measures=[], dimensions=[dimension], restrictions=restrictions,
        member_data={"Exact": data},
    ))
    assert [node.text for node in xml.iter() if node.tag.endswith("MEMBER_UNIQUE_NAME")] == expected


@pytest.mark.parametrize("keys", [[1, "1"], [True, "True"]])
def test_display_only_ambiguous_ancestry_is_refused(keys):
    """F3 / Bug-12375: load order cannot choose a differently typed parent."""
    from src.dax.mdschema import _resolve_member_key_path

    parents = [{"name": str(key), "value": key, "value_present": True} for key in keys]
    child = {"name": "leaf", "parent": str(keys[0]), "value": "leaf", "value_present": True}
    for ordered in (parents, list(reversed(parents))):
        with pytest.raises(ValueError, match="Ambiguous hierarchy ancestry"):
            _resolve_member_key_path(child, "leaf", str(keys[0]), 1, {0: ordered, 1: [child]}, None)


@pytest.mark.parametrize("keys", [[1, "1"], [True, "True"]])
def test_explicit_typed_ancestry_keeps_navigation_and_counts_separate(keys):
    """F3: full coordinates preserve each child and its parent's child count."""
    from defusedxml import ElementTree as ET
    from src.dax.cube_model import hierarchy_unique_name_for
    from src.dax.member_uname import canonical_member_uname
    from src.dax.mdschema import build_discover_response

    dim = {"name": "Exact", "source": "hierarchy", "levels": [{"name": "Parent"}, {"name": "Key"}]}
    hierarchy = hierarchy_unique_name_for(dim)
    parents = [{"name": str(key), "value": key, "value_present": True, "value_path": [key]} for key in keys]
    children = [{"name": "leaf", "parent": str(key), "value": "leaf", "value_present": True,
                 "value_path": [key, "leaf"]} for key in keys]
    for key in keys:
        parent = canonical_member_uname(hierarchy, "Parent", [key], is_multi_level=True)
        root = ET.fromstring(build_discover_response(
            request_type="MDSCHEMA_MEMBERS", catalog_name="demo", model_id="m1", measures=[],
            dimensions=[dim], restrictions={},
            member_data={"Exact": {"members_by_level": {0: parents, 1: children}}},
        ))
        rows = [{node.tag.rsplit("}", 1)[-1]: node.text for node in row} for row in root.iter()
                if row.tag.rsplit("}", 1)[-1] == "row"]
        found, = [row for row in rows if row.get("MEMBER_UNIQUE_NAME") == parent]
        assert found["CHILDREN_CARDINALITY"] == "1"
        child_name = canonical_member_uname(hierarchy, "Key", [key, "leaf"], is_multi_level=True)
        found, = [row for row in rows if row.get("MEMBER_UNIQUE_NAME") == child_name]
        assert found["PARENT_UNIQUE_NAME"] == parent


@pytest.mark.asyncio
@pytest.mark.parametrize("data_type,text", [
    ("decimal", "9007199254740993.1234567890123456789"),
    ("date", "2026-10-26"),
    ("timestamp", "2026-10-26T12:34:56.123456+01:30"),
    ("uuid", "12345678-1234-5678-9012-123456789abc"),
    ("time", "12:34:56.123456+01:30"),
])
@pytest.mark.parametrize("tree_op", [None, "1", "4"])
async def test_preview_scalar_http_root_drill_and_sibling_identity(monkeypatch, data_type, text, tree_op):
    """F2: real preview HTTP bytes preserve the exact reference navigation uses."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from urllib.parse import parse_qs, urlparse
    from defusedxml import ElementTree as ET
    from shared.typed_member_ref import decode_member_source_value
    from src import router_client
    from src.dax import xmla_server
    from src.dax.cube_model import hierarchy_unique_name_for
    from src.dax.member_uname import canonical_member_uname, parse_member_uname
    from src.dax.mdschema import build_discover_response

    typed = decode_member_source_value(text, data_type)
    drilled = tree_op is not None
    levels = ["Parent", "Key"] if drilled else ["Key"]
    dim = {"name": "Exact", "source": "hierarchy", "hierarchy_id": "h1",
           "levels": [{"name": level} for level in levels]}
    hierarchy = hierarchy_unique_name_for(dim)
    expected = canonical_member_uname(hierarchy, "Key", [2024, typed] if drilled else [typed],
                                      is_multi_level=drilled)
    parent = canonical_member_uname(hierarchy, "Parent", [2024], is_multi_level=True)
    restrictions = ({"MEMBER_UNIQUE_NAME": [parent if tree_op == "1" else expected],
                     "TREE_OP": [tree_op]} if drilled else {})
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            params = parse_qs(urlparse(self.path).query)
            calls.append(params)
            if drilled and params["expand_level"] == ["0"]:
                member = {"level_name": "Parent", "value": 2024, "value_present": True}
            else:
                member = {
                    "level_ordinal": int(drilled), "level_name": "Key", "key_value": text,
                    "value": text, "value_present": True, "value_type": data_type,
                    "parent_key": "2024" if drilled else None,
                }
            body = json.dumps({"members": [member], "levels": levels}).encode()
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
    monkeypatch.setattr(router_client.settings, "MODEL_SERVICE_URL", f"http://127.0.0.1:{server.server_port}")
    try:
        data = await xmla_server._load_hierarchy_member_data(
            model_id="m1", project_id="p1", dimension=dim, tenant_slug="demo",
            jwt_token="test-token", restrictions=restrictions,
        )
        xml = ET.fromstring(build_discover_response(
            request_type="MDSCHEMA_MEMBERS", catalog_name="demo", model_id="m1", measures=[],
            dimensions=[dim], restrictions=restrictions, member_data={"Exact": data},
        ))
        assert expected in [node.text for node in xml.iter() if node.tag.endswith("MEMBER_UNIQUE_NAME")]
        assert type(parse_member_uname(expected)[3][-1]) is type(typed)
        if drilled:
            from shared.typed_member_ref import decode_member_key_token
            parent_value = decode_member_key_token(calls[-1]["parent_key"][0])
            assert parent_value == 2024 and type(parent_value) is int
            assert calls[-1]["typed_keys"] == ["true"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.asyncio
async def test_null_parent_identity_bounds_the_child_preview_on_the_wire(monkeypatch):
    """Bug-12125, Bug-11811: a selected NULL parent is not an unrestricted browse."""
    import httpx
    from shared.typed_member_ref import decode_member_key_token
    from src import router_client
    from src.dax import xmla_server
    from src.dax.cube_model import hierarchy_unique_name_for
    from src.dax.member_uname import canonical_member_uname
    from src.dax.mdschema import _rows_members

    dimension = {
        "name": "Exact", "source": "hierarchy", "hierarchy_id": "h1",
        "levels": [{"name": "Parent"}, {"name": "Key"}],
    }
    hierarchy = hierarchy_unique_name_for(dimension)
    parent = canonical_member_uname(hierarchy, "Parent", [None], is_multi_level=True)
    restrictions = {"MEMBER_UNIQUE_NAME": [parent], "TREE_OP": ["1"]}
    calls = []

    def preview(request):
        calls.append(request)
        assert request.headers["Authorization"] == "Bearer test-token"
        if request.url.params["expand_level"] == "0":
            return httpx.Response(200, json={"members": [{
                "level_name": "Parent", "value": None, "value_present": True,
            }]})
        assert decode_member_key_token(request.url.params["parent_key"]) is None
        assert request.url.params["typed_keys"] == "true"
        return httpx.Response(200, json={"members": [{
            "level_name": "Key", "key_value": "leaf", "value": "leaf",
            "value_present": True, "parent_key": request.url.params["parent_key"],
        }]})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        router_client.httpx, "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(preview), **kwargs),
    )
    data = await xmla_server._load_hierarchy_member_data(
        model_id="m1", project_id="p1", dimension=dimension, tenant_slug="demo",
        jwt_token="test-token", restrictions=restrictions,
    )
    rows = _rows_members(
        "demo", [], [dimension], restrictions, {"Exact": data},
    )
    assert [request.url.params["expand_level"] for request in calls] == ["0", "1"]
    assert [(row["MEMBER_UNIQUE_NAME"], row["PARENT_UNIQUE_NAME"]) for row in rows] == [(
        canonical_member_uname(hierarchy, "Key", [None, "leaf"], is_multi_level=True),
        parent,
    )]


@pytest.mark.parametrize("caption, expected", [
    (None, "K"), ("", "K"), (" ", "K"), ("\t\r\n", "K"),
    ("\u00a0\u2003", "K"), (" Friendly ", " Friendly "), (0, "0"), ("K", "K"),
])
@pytest.mark.parametrize("via_preview", [False, True])
@pytest.mark.parametrize("key", ["K", True, False])
def test_caption_fallback_matches_execute(caption, expected, via_preview, key):
    """Bug-11992: every Discover producer shares Execute's caption definition."""
    from src.dax.mdschema import _rows_members
    from src.dax.mdx_execute import build_real_execute_response
    from modely_excel_support import parse_dataset

    if caption is None or not str(caption).strip():
        expected = str(key)
    member = {"name": str(key), "key": key, "caption": caption}
    if via_preview:
        member = _to_preview_member_row({"key_value": key, "caption": caption}, ordinal=0)
        assert member["caption"] == expected
    discovered = _rows_members("demo", [], [{"name": "code"}], {}, {"code": {"members": [member]}})
    row = next(row for row in discovered if row["MEMBER_TYPE"] == "1")
    data = parse_dataset(build_real_execute_response(
        mdx="SELECT {[Measures].[Amount]} ON 0, [code].[code].Members ON 1 FROM [demo]",
        catalog="demo", columns=["code", "label", "Amount"],
        rows=[{"code": key, "label": caption, "Amount": 80}],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}], dimensions_meta=[{"name": "code"}],
        caption_columns={"code": "label"}, axis_format="TupleFormat",
    ))
    member = data.axes["Axis1"][0][0]
    assert row["MEMBER_CAPTION"] == member["Caption"] == expected
    from src.dax.member_uname import canonical_member_uname
    expected_name = canonical_member_uname("[Dimensions].[code]", "code", [key], is_multi_level=False)
    assert row["MEMBER_UNIQUE_NAME"] == member["UName"] == expected_name
    assert row["MEMBER_KEY"] == key
    assert type(row["MEMBER_KEY"]) is type(key)
    assert member["MEMBER_KEY"] == str(key)
    assert float(data.cells[0]) == 80
