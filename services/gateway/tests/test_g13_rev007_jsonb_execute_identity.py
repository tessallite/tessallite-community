from decimal import Decimal
from datetime import date, datetime, time
from uuid import UUID

import pytest

from shared.typed_member_ref import JSON_NULL_MEMBER
from src.dax.member_uname import canonical_member_uname, member_filter_matches
from src.dax.mdx_execute import build_real_execute_response, normalize_declared_member_rows


@pytest.mark.parametrize("raw,wire,wire_type", [
    ("1", 1, None),
    ('"1"', "1", None),
    ('"null"', "null", None),
    ('"abc"', "abc", None),
    ('{"n":1.25000000000000001}', '{"n":1.25000000000000001}', "jsonb"),
    ('[1,"1",null]', '[1,"1",null]', "jsonb"),
    ("null", "null", "jsonb"),
    (None, None, None),
])
@pytest.mark.parametrize("level", [0, 1])
@pytest.mark.asyncio
async def test_preview_jsonb_wire_matches_discover_execute_identity(monkeypatch, raw, wire, wire_type, level):
    """Bug-12586: consume the preview wire contract through the real XMLA adapter."""
    from defusedxml import ElementTree as ET
    from shared.typed_member_ref import decode_member_source_value
    from src.dax.cube_model import build_cube_dimensions
    from src.dax.mdschema import _rows_members
    from src.dax.xmla_server import _to_preview_member_row
    from src.dax import xmla_server
    from modely_excel_support import execute, install_modely

    dimensions = [{"name": name, "source_column_id": name, "data_type": "JSONB"}
                  for name in ("Parent", "Key")]
    hierarchy = {"name": "H", "levels": [
        {"ordinal": index, "name": name, "key_attribute": {"id": name, "source": "physical_column"}}
        for index, name in enumerate(("Parent", "Key"))
    ]}
    names = ["Parent", "Key"][:level + 1]
    preview = {
        "key_value": str(wire), "value": wire, "value_present": True, "value_type": wire_type,
        "level_name": names[-1], "caption": "shared caption",
        "value_path": [wire] * len(names) if level else None,
        "value_path_types": [wire_type] * len(names) if level else None,
    }
    cube_dims = build_cube_dimensions(dimensions, [hierarchy])
    discovered = _rows_members(
        catalog="demo", measures=[], dimensions=cube_dims,
        restrictions={"HIERARCHY_UNIQUE_NAME": ["[Hierarchies].[H]"],
                      "LEVEL_UNIQUE_NAME": [f"[Hierarchies].[H].[{names[-1]}]"]},
        member_data={"H": {"members_by_level": {
            str(level): [_to_preview_member_row(preview, 0)],
        }}},
    )
    key = decode_member_source_value(raw, "JSONB")
    expected = canonical_member_uname("[Hierarchies].[H]", names[-1], [key] * len(names), is_multi_level=True)
    assert [member["MEMBER_UNIQUE_NAME"] for member in discovered] == [expected]
    async def query(**kwargs):
        return {
            "columns": [*names, "Amount"],
            "rows": [{**dict.fromkeys(names, raw), "Amount": 43}],
            "executed_deployed_version_id": "v1", "executed_deploy_epoch": 1,
            "truncated": False,
        }

    install_modely(monkeypatch, query, dimensions=dimensions,
                   measures=[{"name": "Amount", "default_agg": "sum"}])

    async def hierarchies(*args, **kwargs):
        return [hierarchy]

    monkeypatch.setattr(xmla_server, "get_model_hierarchies", hierarchies)
    result = ET.fromstring(await execute(
        f"SELECT {{[Measures].[Amount]}} ON 0, [H].[H].[{names[-1]}].Members ON 1 FROM [modely]",
    ))
    assert expected in [node.text for node in result.iter() if node.tag.endswith("UName")]
    assert "43.0" in [node.text for node in result.iter() if node.tag.endswith("Value")]


@pytest.mark.asyncio
@pytest.mark.parametrize("navigation,expected", [("Lag(1)", [10, 20]), ("Lead(1)", [-20, 30])])
@pytest.mark.parametrize("at_root", [False, True])
async def test_jsonb_relative_hierarchy_execute_keeps_governed_member_sequence(monkeypatch, navigation, expected, at_root):
    """Bug-12590: real Execute restores the same keys in peers and enumeration."""
    from defusedxml import ElementTree as ET
    from src.dax import xmla_server
    from modely_excel_support import execute, install_modely

    dimensions = [{"name": "Root", "source_column_id": "root", "data_type": "JSONB" if at_root else "TEXT"},
                  {"name": "Key", "source_column_id": "key", "data_type": "TEXT" if at_root else "JSONB"}]
    hierarchy = {"name": "H", "levels": [
        {"ordinal": 0, "name": "Root", "key_attribute": {"id": "root", "source": "physical_column"}},
        {"ordinal": 1, "name": "Key", "key_attribute": {"id": "key", "source": "physical_column"}},
    ]}
    calls = []
    member_calls = []
    level_name = "Root" if at_root else "Key"
    names = ["Root"] if at_root else ["Root", "Key"]

    async def query(**kwargs):
        calls.append(kwargs["sql"])
        return {
            "columns": [*names, "Amount"],
            "rows": [{**({} if at_root else {"Root": "root"}), level_name: key, "Amount": amount}
                     for key, amount in [("1", 10), ('"1"', 30)]],
            "executed_deployed_version_id": "v1", "executed_deploy_epoch": 1,
            "truncated": False,
        }

    install_modely(monkeypatch, query, dimensions=dimensions,
                   measures=[{"name": "Amount", "default_agg": "sum"}])

    async def hierarchies(*args, **kwargs):
        return [hierarchy]

    monkeypatch.setattr(xmla_server, "get_model_hierarchies", hierarchies)
    # Root levels use the governed flat discovery endpoint rather than a
    # multi-level enumeration query. Its public values are already decoded.
    async def members(*args, **kwargs):
        member_calls.append(kwargs)
        return {"complete": True, "members": [{"value": 1}, {"value": "1"}],
                "executed_deployed_version_id": "v1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    xml = ET.fromstring(await execute(
        f"WITH MEMBER [Measures].[Delta] AS [Measures].[Amount] - "
        f"([Measures].[Amount], [H].[H].CurrentMember.{navigation}) "
        f"SELECT {{[Measures].[Delta]}} ON 0, [H].[H].[{level_name}].Members ON 1 FROM [modely]",
    ))
    values = [None if node.text is None else float(node.text)
              for node in xml.findall(".//{urn:schemas-microsoft-com:xml-analysis:mddataset}CellData/"
                                      "{urn:schemas-microsoft-com:xml-analysis:mddataset}Cell/"
                                      "{urn:schemas-microsoft-com:xml-analysis:mddataset}Value")]
    assert values == expected, ET.tostring(xml, encoding="unicode")
    assert len(calls) >= (1 if at_root else 2)
    assert bool(member_calls) == at_root


def test_g13_rev007_jsonb_discover_execute_identity_and_cells():
    columns = ["payload", "Amount"]
    dimensions = [{"name": "payload", "data_type": "jsonb"}]
    raw_rows = [
        {"payload": '{"a":1,"b":"x"}', "Amount": 17},
        {"payload": "null", "Amount": 23},
        {"payload": None, "Amount": 31},
    ]
    rows = normalize_declared_member_rows(columns, raw_rows, dimensions)
    object_value = {"a": 1, "b": "x"}
    assert rows[0]["payload"] == object_value
    assert rows[1]["payload"] is JSON_NULL_MEMBER
    assert rows[2]["payload"] is None

    # The same typed reference published by discovery selects the matching key.
    hierarchy = "[Dimensions].[payload]"
    discovered_ref = canonical_member_uname(
        hierarchy, "payload", [object_value], is_multi_level=False,
    )
    assert member_filter_matches(
        discovered_ref, candidate_hier_bracket=hierarchy,
        candidate_level_name=None, candidate_key_path=[object_value],
    )
    selected_rows = [
        row for row in rows
        if member_filter_matches(
            discovered_ref, candidate_hier_bracket=hierarchy,
            candidate_level_name=None, candidate_key_path=[row["payload"]],
        )
    ]
    assert [row["Amount"] for row in selected_rows] == [17]

    expected_uname = canonical_member_uname(
        hierarchy, "payload", [object_value], is_multi_level=False,
    )
    mdx = "SELECT {[Measures].[Amount]} ON COLUMNS, [payload].[payload].Members ON ROWS FROM [demo]"
    xml = build_real_execute_response(
        mdx=mdx, catalog="demo", columns=columns, rows=raw_rows,
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dimensions_meta=dimensions,
    )
    assert expected_uname in xml
    selected_xml = build_real_execute_response(
        mdx=mdx, catalog="demo", columns=columns, rows=selected_rows,
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dimensions_meta=dimensions,
    )
    assert "17" in selected_xml
    assert "23" not in selected_xml and "31" not in selected_xml
    json_null_uname = canonical_member_uname(
        hierarchy, "payload", [JSON_NULL_MEMBER], is_multi_level=False,
    )
    sql_null_uname = canonical_member_uname(
        hierarchy, "payload", [None], is_multi_level=False,
    )
    assert json_null_uname in xml and sql_null_uname in xml
    assert json_null_uname != sql_null_uname
    assert "17" in xml and "23" in xml and "31" in xml
    assert "JSON_NULL" not in xml


def test_g13_rev007_jsonb_axis_alias_uses_declared_source_type():
    rows = normalize_declared_member_rows(
        ["PayloadLevel"], [{"PayloadLevel": '[1,true]'}],
        [{"name": "payload", "data_type": "JSONB"}],
        {"PayloadLevel": "payload"},
    )
    assert rows == [{"PayloadLevel": [1, True]}]



def test_g13_dr001_execute_builder_consumes_predecoded_jsonb_once():
    columns = ["payload", "Amount"]
    dimensions = [{"name": "payload", "data_type": "jsonb"}]
    rows = normalize_declared_member_rows(
        columns, [{"payload": '"abc"', "Amount": 17}], dimensions,
    )
    assert rows[0]["payload"] == "abc"
    xml = build_real_execute_response(
        mdx="SELECT {[Measures].[Amount]} ON COLUMNS, [payload].[payload].Members ON ROWS FROM [demo]",
        catalog="demo", columns=columns, rows=rows,
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dimensions_meta=dimensions, member_rows_normalized=True,
    )
    assert "abc" in xml and "17" in xml



def test_jsonb_numeric_equivalents_share_execute_member_identity():
    from decimal import Decimal
    from src.dax.member_uname import canonical_member_uname, member_key_paths_equal
    from shared.typed_member_ref import encode_jsonb_member_key_token

    hier = "[payload].[payload]"
    assert canonical_member_uname(hier, "payload", [1], is_multi_level=False) == canonical_member_uname(
        hier, "payload", [Decimal("1.0")], is_multi_level=False,
    )
    assert canonical_member_uname(hier, "payload", [{"n": 1}], is_multi_level=False) == canonical_member_uname(
        hier, "payload", [{"n": Decimal("1.0")}], is_multi_level=False,
    )
    assert encode_jsonb_member_key_token(Decimal("0.00")) == encode_jsonb_member_key_token(0)
    assert member_key_paths_equal([Decimal("1.0"), {"n": Decimal("1.00")}], [1, {"n": 1}])


@pytest.mark.asyncio
@pytest.mark.parametrize(("data_type", "value"), [
    ("NUMERIC(60,30)", Decimal("9007199254740993.12345678901234567890123456789")),
    ("NUMERIC", Decimal("12")),
    ("NUMERIC", Decimal("12.00")),
    ("NUMERIC", Decimal("12.3400")),
    ("NUMERIC", Decimal("12.34")),
    ("DATE", date(2026, 10, 26)),
    ("TIMESTAMP(6) WITHOUT TIME ZONE", datetime(2026, 10, 26, 12, 34, 56, 123456)),
    ("TIMESTAMP WITH TIME ZONE", datetime.fromisoformat("2026-10-26T12:34:56.123456+01:30")),
    ("TIMESTAMPTZ", datetime.fromisoformat("2026-10-26T12:34:56.123456+01:30")),
    ("UUID", UUID("12345678-1234-5678-9012-123456789abc")),
    ("TIME(6) WITHOUT TIME ZONE", time(12, 34, 56, 123456)),
    ("TIME WITH TIME ZONE", time.fromisoformat("12:34:56.123456+01:30")),
    ("TEXT", "9007199254740993.12345678901234567890123456789"),
    ("TEXT", "2026-10-26"),
    ("TEXT", "12345678-1234-5678-9012-123456789abc"),
])
async def test_f3_declared_scalar_http_roundtrip_matches_discover_and_selected_cells(monkeypatch, data_type, value):
    """Use a real HTTP socket: client JSON parsing must not change key identity."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from defusedxml import ElementTree as ET

    from src import router_client
    from src.dax.cube_model import hierarchy_unique_name_for
    from src.dax.member_uname import parse_member_uname
    from src.dax.mdschema import build_discover_response
    from src.dax.xmla_server import _mdx_extract_where_filters, _where_literal

    dim = {"name": "Key", "data_type": data_type, "source_column_id": "key-source"}
    hierarchy = hierarchy_unique_name_for(dim)
    ref = canonical_member_uname(hierarchy, "Key", [value], is_multi_level=False)
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            # Mirrors the router's lossless decimal and ISO temporal JSON values.
            key = value.isoformat() if isinstance(value, (date, datetime, time)) else str(value)
            body = json.dumps({
                "columns": ["Key", "Amount"], "rows": [{"Key": key, "Amount": 43}],
                "executed_deployed_version_id": "v1", "executed_deploy_epoch": 1,
                "truncated": False,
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
    monkeypatch.setattr(router_client.settings, "QUERY_ROUTER_URL", f"http://127.0.0.1:{server.server_port}")
    try:
        result = await router_client.execute_query("model", 'SELECT "Key", "Amount" FROM "demo"', "tenant", "token")
        assert requests[0]["model_id"] == "model"
        assert isinstance(result["rows"][0]["Key"], str)
        xml = ET.fromstring(build_real_execute_response(
            mdx="SELECT {[Measures].[Amount]} ON COLUMNS, [Key].[Key].Members ON ROWS FROM [demo]",
            catalog="demo", columns=result["columns"], rows=result["rows"],
            dimensions_meta=[dim], measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        ))
        assert ref in [node.text for node in xml.iter() if node.tag.endswith("UName")]
        assert "43.0" in [node.text for node in xml.iter() if node.tag.endswith("Value")]
        discovery = ET.fromstring(build_discover_response(
            request_type="MDSCHEMA_MEMBERS", catalog_name="demo", model_id="model",
            measures=[], dimensions=[dim], member_data={"Key": {"members": [
                {"name": str(value), "value": str(value), "member_ref": ref},
            ]}},
        ))
        assert ref in [node.text for node in discovery.iter() if node.tag.endswith("MEMBER_UNIQUE_NAME")]
        # Echo the reference as a cube-member selection and render the actual
        # predicate scalar used by the governed query owner.
        filters = _mdx_extract_where_filters(ref, {"Key"}, hierarchy_default_dim_map={"key": "Key"})
        assert filters
        key = parse_member_uname(ref)[3][-1]
        assert _where_literal(key, data_type)
        typed = normalize_declared_member_rows(result["columns"], result["rows"], [dim])[0]["Key"]
        assert type(typed) is type(value) and typed == value
        assert member_filter_matches(ref, candidate_hier_bracket=hierarchy,
                                     candidate_level_name=None, candidate_key_path=[typed])
        # The server owns grouped wire-prefix resolution before calling the
        # response builder; drive an echoed Excel reference through that path.
        from modely_excel_support import execute, install_modely
        from src.dax import xmla_server

        install_modely(monkeypatch, router_client.execute_query,
                       dimensions=[{**dim, "id": "key-id"}],
                       measures=[{"id": "amount-id", "name": "Amount", "default_agg": "sum"}])

        async def no_hierarchies(*args, **kwargs):
            return []

        monkeypatch.setattr(xmla_server, "get_model_hierarchies", no_hierarchies)
        selected = ET.fromstring(await execute(
            f"SELECT {{[Measures].[Amount]}} ON COLUMNS, {{{ref}}} ON ROWS FROM [modely]",
        ))
        assert ref in [node.text for node in selected.iter() if node.tag.endswith("UName")]
        assert "43.0" in [node.text for node in selected.iter() if node.tag.endswith("Value")]
        import sqlglot
        from sqlglot import exp

        predicate = sqlglot.parse_one(requests[-1]["raw_query"], read="postgres").args.get("where")
        assert predicate is not None
        # Bug-12442: the echoed NUMERIC key has canonical scale, with its
        # exact value preserved. Temporal and text keys retain their spelling.
        expected_literal = (str(key) if isinstance(value, Decimal) else
                            value.isoformat() if isinstance(value, (date, datetime, time)) else str(value))
        assert expected_literal in [item.this for item in predicate.find_all(exp.Literal)]
        alias_rows = normalize_declared_member_rows(
            ["Alias"], [{"Alias": result["rows"][0]["Key"]}], [dim], {"Alias": "Key"},
        )
        assert alias_rows == [{"Alias": value}]
        # F4 / Bug-12256: the displayed first-level name can differ from its
        # source dimension. Its visible alias is decoded after the HTTP hop;
        # a hidden copy of the source key must not supply cell coordinates.
        async def defined_hierarchies(*args, **kwargs):
            return [{"id": "exact", "name": "Exact", "levels": [
                {"ordinal": 0, "name": "Shown", "key_attribute": {
                    "id": "key-source", "source": "physical_column"}},
                {"ordinal": 1, "name": "Child", "key_attribute": {
                    "id": "child-source", "source": "physical_column"}},
            ]}]

        monkeypatch.setattr(xmla_server, "get_model_hierarchies", defined_hierarchies)
        # The fixture has just changed its model definition after the flat
        # query. Start a fresh metadata view for that synthetic deployment.
        xmla_server.member_cache._reset_for_tests()
        aliased = ET.fromstring(await execute(
            "SELECT {[Measures].[Amount]} ON COLUMNS, "
            "[Exact].[Exact].[Shown].Members ON ROWS FROM [modely]",
        ))
        expected_alias = canonical_member_uname(
            hierarchy_unique_name_for({"name": "Exact", "source": "hierarchy"}),
            "Shown", [value], is_multi_level=True,
        )
        assert expected_alias in [node.text for node in aliased.iter() if node.tag.endswith("UName")]
        assert "43.0" in [node.text for node in aliased.iter() if node.tag.endswith("Value")]

    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.asyncio
@pytest.mark.parametrize("navigation,expected", [("Lag(1)", [10, 20]), ("Lead(1)", [-20, 30])])
@pytest.mark.parametrize("at_root", [False, True])
@pytest.mark.parametrize("data_type,keys", [
    ("NUMERIC", [Decimal("1.25"), Decimal("2.50")]),
    ("DATE", [date(2026, 1, 1), date(2026, 1, 2)]),
    ("TIMESTAMPTZ", [datetime.fromisoformat("2026-01-01T12:00:00+01:00"), datetime.fromisoformat("2026-01-02T12:00:00+01:00")]),
    ("UUID", [UUID(int=1), UUID(int=2)]),
    ("TIME", [time(12, 0, 0), time(13, 0, 0)]),
    ("JSONB", [1, "1"]),
    ("JSONB", [{"n": 1}, [1]]),
])
async def test_relative_execute_restores_member_ref_after_discovery_http(
    monkeypatch, navigation, expected, at_root, data_type, keys,
):
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from src import router_client
    from src.dax import xmla_server
    from shared.middleware.internal_bypass import has_gateway_query_admission
    from shared.typed_member_ref import serialize_jsonb_value
    from modely_excel_support import execute, install_modely, parse_dataset

    requests = []
    refs = [canonical_member_uname('[Dimensions].[Key]', 'Key', [key], is_multi_level=False) for key in keys]

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if request.get('execution_context') and not has_gateway_query_admission(self.headers):
                self.send_error(429, 'Independent query allowance exhausted.')
                return
            requests.append(request)
            body = json.dumps({'complete': True, 'members': [
                {'value': key, 'member_ref': ref} for key, ref in zip(keys, refs)],
                'executed_deployed_version_id': 'v1', 'executed_deploy_epoch': 1}, default=str).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(router_client.settings, 'QUERY_ROUTER_URL', f'http://127.0.0.1:{server.server_port}')
    def wire(key):
        if data_type == 'JSONB':
            return serialize_jsonb_value(key)
        return key.isoformat() if isinstance(key, (date, datetime, time)) else str(key)

    async def query(**kwargs):
        return {'columns': ['Key', 'Amount'],
                'rows': [{'Key': wire(key), 'Amount': amount} for key, amount in zip(keys, [10, 30])],
                'executed_deployed_version_id': 'v1', 'executed_deploy_epoch': 1,
                'truncated': False}

    install_modely(monkeypatch, query,
        dimensions=[{'name': 'Key', 'source_column_id': 'key', 'data_type': data_type},
                    {'name': 'Child', 'source_column_id': 'child', 'data_type': 'TEXT'}],
        measures=[{'name': 'Amount', 'default_agg': 'sum'}])

    async def hierarchies(*args, **kwargs):
        return [{'name': 'H', 'levels': [
            {'ordinal': 0, 'name': 'Key', 'key_attribute': {'id': 'key', 'source': 'physical_column'}},
            {'ordinal': 1, 'name': 'Child', 'key_attribute': {'id': 'child', 'source': 'physical_column'}},
        ]}] if at_root else []

    monkeypatch.setattr(xmla_server, 'get_model_hierarchies', hierarchies)
    monkeypatch.setattr(xmla_server, 'get_dimension_members', router_client.get_dimension_members)
    hierarchy = '[H].[H]' if at_root else '[Key].[Key]'
    axis = f'{hierarchy}.[Key].Members' if at_root else f'{hierarchy}.Members'
    try:
        result = parse_dataset(await execute(
            f'WITH MEMBER [Measures].[Delta] AS [Measures].[Amount] - '
            f'([Measures].[Amount], {hierarchy}.CurrentMember.{navigation}) '
            f'SELECT {{[Measures].[Delta]}} ON 0, {axis} ON 1 FROM [modely]',
        ))
        assert result.fault is None, result.fault
        assert [float(value) for value in result.cells.values()] == expected
        contexts = [request for request in requests if request.get('execution_context')]
        assert len(contexts) == 1 and contexts[0]['dimension_name'] == 'Key'
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.asyncio
async def test_bug12752_discover_drills_transport_typed_parents_and_ancestors(monkeypatch):
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from urllib.parse import parse_qs, urlsplit
    from xml.sax.saxutils import escape
    from shared.typed_member_ref import decode_member_key_token, serialize_jsonb_value
    from src import router_client
    from src.dax import xmla_server
    from src.dax.member_uname import member_key_identity, parse_member_uname
    from modely_excel_support import discover, install_modely

    parents = [1, '1', False, {'p': 1}, [1]]
    calls = []

    def wire(value):
        return (serialize_jsonb_value(value), 'jsonb') if isinstance(value, (dict, list)) else (value, None)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            params = parse_qs(urlsplit(self.path).query)
            level = int(params.get('expand_level', ['0'])[0])
            parent = decode_member_key_token(params['parent_key'][0]) if 'parent_key' in params else None
            ancestors = [decode_member_key_token(value) for value in params.get('ancestor_keys', [])]
            calls.append((level, parent, ancestors))
            values = parents if level == 0 else [{'child': parent}] if level == 1 else [{'leaf': [*ancestors, parent]}]
            members = []
            for value in values:
                val, tag = wire(value)
                members.append({'value': val, 'value_type': tag, 'value_present': True,
                    'key_value': str(val), 'caption': str(val), 'level_name': ['Root', 'Child', 'Leaf'][level],
                    'parent_key': params.get('parent_key', [None])[0]})
            body = json.dumps({'members': members}).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(router_client.settings, 'MODEL_SERVICE_URL', f'http://127.0.0.1:{server.server_port}')

    async def no_query(**kwargs):
        raise AssertionError('Discovery must use governed hierarchy preview')

    install_modely(monkeypatch, no_query, dimensions=[], measures=[])

    async def hierarchies(*args, **kwargs):
        return [{'id': 'h1', 'name': 'H', 'levels': [
            {'ordinal': i, 'name': name} for i, name in enumerate(['Root', 'Child', 'Leaf'])]}]

    monkeypatch.setattr(xmla_server, 'get_model_hierarchies', hierarchies)
    monkeypatch.setattr(xmla_server, 'get_hierarchy_preview', router_client.get_hierarchy_preview)
    restriction = '<HIERARCHY_UNIQUE_NAME>[Hierarchies].[H]</HIERARCHY_UNIQUE_NAME>'
    try:
        roots = await discover('MDSCHEMA_MEMBERS', restriction +
            '<LEVEL_UNIQUE_NAME>[Hierarchies].[H].[Root]</LEVEL_UNIQUE_NAME>', 'typed-roots')
        roots = [row for row in roots if row['LEVEL_UNIQUE_NAME'].endswith('.[Root]')]
        assert len(roots) == len(parents)
        for row in roots:
            ref = row['MEMBER_UNIQUE_NAME']
            parent = parse_member_uname(ref)[3][-1]
            for tree_op in [1, 16]:
                children = await discover('MDSCHEMA_MEMBERS', restriction +
                    f'<MEMBER_UNIQUE_NAME>{escape(ref)}</MEMBER_UNIQUE_NAME><TREE_OP>{tree_op}</TREE_OP>', f'typed-child-{tree_op}')
                # TREE_OP 1 is the children; 16 is every descendant (Bug-12771): the child and its leaf.
                levels = [row['LEVEL_UNIQUE_NAME'].rsplit('.', 1)[-1] for row in children]
                assert levels == (['[Child]'] if tree_op == 1 else ['[Child]', '[Leaf]'])
                children = [row for row in children if row['LEVEL_UNIQUE_NAME'].endswith('.[Child]')]
                path = parse_member_uname(children[0]['MEMBER_UNIQUE_NAME'])[3]
                assert member_key_identity(path[0]) == member_key_identity(parent)
                assert member_key_identity(path[-1]) == member_key_identity({'child': parent})
            child_ref = children[0]['MEMBER_UNIQUE_NAME']
            siblings = await discover('MDSCHEMA_MEMBERS', restriction +
                f'<MEMBER_UNIQUE_NAME>{escape(child_ref)}</MEMBER_UNIQUE_NAME><TREE_OP>4</TREE_OP>', 'typed-sibling')
            assert [row['MEMBER_UNIQUE_NAME'] for row in siblings] == [child_ref]
            grandchildren = await discover('MDSCHEMA_MEMBERS', restriction +
                f'<MEMBER_UNIQUE_NAME>{escape(child_ref)}</MEMBER_UNIQUE_NAME><TREE_OP>1</TREE_OP>', 'typed-grandchild')
            assert len(grandchildren) == 1
            assert member_key_identity(calls[-1][2][0]) == member_key_identity(parent)
            assert member_key_identity(calls[-1][1]) == member_key_identity({'child': parent})
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize('caption', ['null', '"caption"', '{"a": 1, "b": 2}', '[1, "a"]', None])
def test_bug12755_preview_discover_execute_share_jsonb_caption(caption):
    from defusedxml import ElementTree as ET
    from src.dax.cube_model import build_cube_dimensions
    from src.dax.mdschema import _rows_members
    from src.dax.xmla_server import _to_preview_member_row

    dimensions = [{'name': 'Key', 'source_column_id': 'key', 'data_type': 'JSONB'}]
    hierarchy = {'name': 'H', 'levels': [
        {'ordinal': 0, 'name': 'Key', 'key_attribute': {'id': 'key', 'source': 'physical_column'}},
        {'ordinal': 1, 'name': 'Child'},
    ]}
    expected = caption if caption is not None else '{"key": 1}'
    preview = {'value': '{"key":1}', 'value_type': 'jsonb', 'value_present': True,
               'key_value': '{"key":1}', 'caption': expected, 'level_name': 'Key'}
    members = _rows_members(catalog='demo', measures=[],
        dimensions=build_cube_dimensions(dimensions, [hierarchy]),
        restrictions={'HIERARCHY_UNIQUE_NAME': ['[Hierarchies].[H]'],
                      'LEVEL_UNIQUE_NAME': ['[Hierarchies].[H].[Key]']},
        member_data={'H': {'members_by_level': {'0': [_to_preview_member_row(preview, 0)]}}})
    assert [row['MEMBER_CAPTION'] for row in members] == [expected]
    xml = ET.fromstring(build_real_execute_response(
        mdx='SELECT {[Measures].[Amount]} ON 0, [Key].[Key].Members ON 1 FROM [demo]',
        catalog='demo', columns=['Key', 'Key__caption', 'Amount'],
        rows=[{'Key': '{"key": 1}', 'Key__caption': expected, 'Amount': 43}],
        measures_meta=[{'name': 'Amount', 'default_agg': 'sum'}], dimensions_meta=dimensions,
        caption_columns={'Key': 'Key__caption'},
    ))
    assert expected in [node.text for node in xml.iter() if node.tag.endswith('Caption')]
