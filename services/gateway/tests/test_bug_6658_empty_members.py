"""Bug-6658 (F-002-04): restore zero-fact axis members when NON EMPTY is absent.

SSAS renders every axis-level member — including members with no facts — unless
NON EMPTY prunes them. The fact-driven GROUP BY only returns members present in
facts, so a plain (no NON EMPTY) axis previously dropped zero-activity members.
These tests pin the gateway restoration: absent members are unioned into the
result with empty cells when NON EMPTY is absent, and pruned when it is present.
"""
import pytest

from src.dax import xmla_server
from src.dax.xmla_server import _mdx_axis_has_non_empty, _restore_empty_axis_members


def test_mdx_axis_has_non_empty_detects_keyword():
    mdx_ne = (
        "SELECT {[Measures].[Amount]} ON COLUMNS, "
        "NON EMPTY {[Product].[Product].[Product].Members} ON ROWS FROM [demo]"
    )
    mdx_plain = (
        "SELECT {[Measures].[Amount]} ON COLUMNS, "
        "{[Product].[Product].[Product].Members} ON ROWS FROM [demo]"
    )
    assert _mdx_axis_has_non_empty(mdx_ne, 1) is True
    assert _mdx_axis_has_non_empty(mdx_plain, 1) is False
    # The columns axis in both has no NON EMPTY.
    assert _mdx_axis_has_non_empty(mdx_ne, 0) is False


def test_mdx_axis_has_non_empty_rows_first_order():
    """Opus R1 F3: when MDX lists ROWS before COLUMNS, the detector must
    correctly isolate each axis's NON EMPTY, never leaking the ROWS keyword
    into the COLUMNS fragment."""
    # NON EMPTY on ROWS only, ROWS listed first.
    mdx_rows_ne = (
        "SELECT NON EMPTY {[Product].[Product].Members} ON ROWS, "
        "{[Measures].[Amount]} ON COLUMNS FROM [demo]"
    )
    assert _mdx_axis_has_non_empty(mdx_rows_ne, 1) is True
    assert _mdx_axis_has_non_empty(mdx_rows_ne, 0) is False  # bug: was True

    # NON EMPTY on COLUMNS only, ROWS listed first.
    mdx_cols_ne = (
        "SELECT {[Product].[Product].Members} ON ROWS, "
        "NON EMPTY {[Measures].[Amount]} ON COLUMNS FROM [demo]"
    )
    assert _mdx_axis_has_non_empty(mdx_cols_ne, 0) is True
    assert _mdx_axis_has_non_empty(mdx_cols_ne, 1) is False


def _member_rows(dimension, *keys):
    return {"rows": [{dimension: key} for key in keys]}


@pytest.mark.asyncio
async def test_empty_members_restored_without_non_empty():
    """A plain (no NON EMPTY) flat axis restores members with no facts as empty
    (NULL-cell) rows so planners see zero-activity members."""
    mdx = (
        "SELECT {[Measures].[Amount]} ON COLUMNS, "
        "{[Product].[Product].[Product].Members} ON ROWS FROM [demo]"
    )
    columns = ["Product", "Amount"]
    rows = [{"Product": "P1", "Amount": 10}]  # only P1 has facts

    async def fake_members(dim, _key_dims, _filters):
        assert dim == "Product"
        return _member_rows("Product", "P1", "P2", "P3")


    out = await _restore_empty_axis_members(
        read_member_domain=fake_members,
        dax_statement=mdx,
        columns=columns,
        rows=rows,
        dimensions_meta=[{"name": "Product"}],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dim_names={"Product"},
        hierarchy_level_dim_map={},
        hierarchy_default_dim_map={},
        model_id="m1",
        tenant_slug="demo",
        jwt_token="tok",
    )
    products = sorted(str(r.get("Product")) for r in out)
    assert products == ["P1", "P2", "P3"]
    # The restored members carry NULL measure cells (empty), not a fabricated 0.
    p2 = next(r for r in out if r["Product"] == "P2")
    p3 = next(r for r in out if r["Product"] == "P3")
    assert p2["Amount"] is None
    assert p3["Amount"] is None
    # The fact row is untouched.
    p1 = next(r for r in out if r["Product"] == "P1")
    assert p1["Amount"] == 10


@pytest.mark.asyncio
async def test_non_empty_axis_is_not_restored():
    """With NON EMPTY present the member domain is NOT fetched; zero-fact members
    stay pruned (NON EMPTY is an explicit pruning operation)."""
    mdx = (
        "SELECT {[Measures].[Amount]} ON COLUMNS, "
        "NON EMPTY {[Product].[Product].[Product].Members} ON ROWS FROM [demo]"
    )
    rows = [{"Product": "P1", "Amount": 10}]
    called = {"n": 0}

    async def fake_members(*a, **k):
        called["n"] += 1
        return _member_rows("Product", "P1", "P2", "P3")


    out = await _restore_empty_axis_members(
        read_member_domain=fake_members,
        dax_statement=mdx,
        columns=["Product", "Amount"],
        rows=rows,
        dimensions_meta=[{"name": "Product"}],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dim_names={"Product"},
        hierarchy_level_dim_map={},
        hierarchy_default_dim_map={},
        model_id="m1",
        tenant_slug="demo",
        jwt_token="tok",
    )
    assert called["n"] == 0
    assert [r["Product"] for r in out] == ["P1"]


@pytest.mark.asyncio
async def test_multi_dim_axis_holds_every_combination():
    """Bug-19547: an axis of two fields holds every combination of their members."""
    mdx = (
        "SELECT {[Measures].[Amount]} ON COLUMNS, "
        "{[Product].[Product].Members * [Region].[Region].Members} ON ROWS "
        "FROM [demo]"
    )
    rows = [{"Product": "P1", "Region": "R1", "Amount": 10}]

    async def fake_members(dim, _key_dims, _filters):
        return _member_rows(dim, *{"Product": ("P1", "P2"), "Region": ("R1", "R2")}[dim])


    out = await _restore_empty_axis_members(
        read_member_domain=fake_members,
        dax_statement=mdx,
        columns=["Product", "Region", "Amount"],
        rows=rows,
        dimensions_meta=[{"name": "Product"}, {"name": "Region"}],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dim_names={"Product", "Region"},
        hierarchy_level_dim_map={},
        hierarchy_default_dim_map={},
        model_id="m1",
        tenant_slug="demo",
        jwt_token="tok",
    )
    assert [(row["Product"], row["Region"], row["Amount"]) for row in out] == [
        ("P1", "R1", 10), ("P1", "R2", None), ("P2", "R1", None), ("P2", "R2", None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("domain_state", ["complete", "partial", "failed", "different_deploy"])
async def test_execute_requires_a_complete_member_domain(monkeypatch, domain_state):
    """Bug-15662: ordinary member lists only succeed with a complete governed domain."""
    from modely_excel_support import FactRouter, execute, install_modely, parse_dataset
    from src.router_client import QueryRouterError

    router = FactRouter([{"Product": "P1", "Amount": 10}])
    install_modely(monkeypatch, router, measures=[{"name": "Amount", "default_agg": "sum"}],
                   dimensions=[{"name": "Product"}])

    async def owner(**request):
        result = await router(**request)
        if "Amount" in result["columns"]:
            return result
        if domain_state == "failed":
            raise QueryRouterError("Member domain unavailable.", 503)
        return {
            **result, "rows": [{"Product": "P1"}, {"Product": "P2"}],
            "truncated": domain_state == "partial",
            "executed_deploy_epoch": 8 if domain_state == "different_deploy" else 7,
        }

    monkeypatch.setattr(xmla_server, "execute_query", owner)
    result = parse_dataset(await execute(
        "SELECT {[Measures].[Amount]} ON 0, [Product].[Product].Members ON 1 FROM [modely]"
    ))
    if domain_state == "complete":
        assert result.fault is None
        assert result.captions("Axis1") == [("P1",), ("P2",)]
        assert {index: float(value) for index, value in result.cells.items() if value is not None} == {0: 10.0}
    else:
        assert result.fault and not result.cells


@pytest.mark.asyncio
@pytest.mark.parametrize("axis, expected", [
    ("{[Year].[Year].[Year].Members}", ["2023", "2024", "2025"]),
    ("Order({[Year].[Year].[Year].Members}, [Measures].[Amount], BDESC)", ["2025", "2023", "2024"]),
])
async def test_restored_members_take_their_catalogue_position_bug9778(
    axis, expected,
):
    """Bug-9778: an empty member (2024) was appended after every fact row, so
    years rendered out of order. An explicit Order() keeps the query's order."""
    mdx = f"SELECT {{[Measures].[Amount]}} ON COLUMNS, {axis} ON ROWS FROM [demo]"
    rows = [{"Year": "2025", "Amount": 30}, {"Year": "2023", "Amount": 10}]
    if "Order" not in axis:
        rows = [{"Year": "2023", "Amount": 10}, {"Year": "2025", "Amount": 30}]

    async def fake_members(dim, _key_dims, _filters):
        return _member_rows(dim, "2023", "2024", "2025")

    out = await _restore_empty_axis_members(
        read_member_domain=fake_members,
        dax_statement=mdx, columns=["Year", "Amount"], rows=rows,
        dimensions_meta=[{"name": "Year"}],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dim_names={"Year"}, hierarchy_level_dim_map={}, hierarchy_default_dim_map={},
        model_id="m1", tenant_slug="demo", jwt_token="tok",
    )
    assert [str(r["Year"]) for r in out][: len(expected)] == expected


@pytest.mark.asyncio
async def test_typed_empty_member_restoration_preserves_null_and_integer_identity():
    """Actual key/value payload keeps SQL NULL distinct and preserves numeric keys."""
    mdx = (
        "SELECT {[Measures].[Amount]} ON COLUMNS, "
        "{[Product].[Product].[Product].Members} ON ROWS FROM [demo]"
    )
    rows = [{"Product": None, "Amount": 10}]

    async def fake_members(*a, **k):
        return _member_rows("Product", None, "", 10, False, "(blank)")

    out = await _restore_empty_axis_members(
        read_member_domain=fake_members,
        dax_statement=mdx, columns=["Product", "Amount"], rows=rows,
        dimensions_meta=[{"name": "Product"}],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dim_names={"Product"}, hierarchy_level_dim_map={},
        hierarchy_default_dim_map={}, model_id="m1", tenant_slug="demo",
        jwt_token="tok",
    )
    assert len(out) == 5
    assert {(type(r["Product"]), r["Product"]): r["Amount"] for r in out} == {
        (type(None), None): 10, (str, ""): None, (int, 10): None,
        (bool, False): None, (str, "(blank)"): None,
    }
    xml = xmla_server.build_real_execute_response(
        mdx=mdx, catalog="demo", columns=["Product", "Amount"], rows=out,
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dimensions_meta=[{"name": "Product"}],
    )
    assert "<Fault" not in xml
    assert "~TessalliteKey:v1:~n:bnVsbA" in xml
    assert "~TessalliteKey:v1:~s:IiI" in xml
    assert "~TessalliteKey:v1:~i:MTA" in xml
    assert "~TessalliteKey:v1:~b:ZmFsc2U" in xml
    assert "~TessalliteKey:v1:~s:IihibGFuayki" in xml


@pytest.mark.asyncio
async def test_float_empty_member_restoration_uses_typed_identity():
    """FLOAT catalogue values reconcile with same-typed facts, not int lookalikes."""
    mdx = (
        "SELECT {[Measures].[Amount]} ON COLUMNS, "
        "{[Product].[Product].[Product].Members} ON ROWS FROM [demo]"
    )
    rows = [{"Product": 1.0, "Amount": 12}]

    async def fake_members(*a, **k):
        return _member_rows("Product", 1.0, 1, 0.1)

    out = await _restore_empty_axis_members(
        read_member_domain=fake_members,
        dax_statement=mdx, columns=["Product", "Amount"], rows=rows,
        dimensions_meta=[{"name": "Product"}],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dim_names={"Product"}, hierarchy_level_dim_map={},
        hierarchy_default_dim_map={}, model_id="m1", tenant_slug="demo",
        jwt_token="tok",
    )
    assert {(type(row["Product"]), row["Product"]): row["Amount"] for row in out} == {
        (float, 1.0): 12, (int, 1): None, (float, 0.1): None,
    }


@pytest.mark.asyncio
async def test_jsonb_empty_axis_matches_transport_to_typed_catalogue_values():
    mdx = (
        "SELECT {[Measures].[Amount]} ON COLUMNS, "
        "{[Payload].[Payload].Members} ON ROWS FROM [demo]"
    )
    rows = [
        {"Payload": "true", "Amount": 1},
        {"Payload": "false", "Amount": 2},
    ]

    async def members(dim, _key_dims, _filters):
        assert dim == "Payload"
        return _member_rows(dim, "true", "false", "null", None)

    out = await _restore_empty_axis_members(
        read_member_domain=members,
        dax_statement=mdx, columns=["Payload", "Amount"], rows=rows,
        dimensions_meta=[{"name": "Payload", "data_type": "JSONB"}],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dim_names={"Payload"}, hierarchy_level_dim_map={},
        hierarchy_default_dim_map={}, model_id="m1", tenant_slug="demo", jwt_token="tok",
    )
    assert sum(row["Payload"] == "true" for row in out) == 1
    assert sum(row["Payload"] == "false" for row in out) == 1
    assert not any(row["Payload"] is True or row["Payload"] is False for row in out)
    # Restoration preserves raw transport form for the Execute boundary.
    assert any(row["Payload"] == "null" for row in out)
    assert any(row["Payload"] is None for row in out)


@pytest.mark.asyncio
async def test_jsonb_numeric_equivalents_do_not_replace_real_measure_rows():
    mdx = (
        "SELECT {[Measures].[Amount]} ON COLUMNS, "
        "{[Payload].[Payload].[Payload].Members} ON ROWS FROM [demo]"
    )
    rows = [
        {"Payload": "1.0", "Amount": 41},
        {"Payload": "{\"n\":1.0}", "Amount": 42},
    ]
    async def fake_members(*a, **k):
        return _member_rows("Payload", "1", '{"n":1.00}')
    out = await _restore_empty_axis_members(
        read_member_domain=fake_members,
        dax_statement=mdx, columns=["Payload", "Amount"], rows=rows,
        dimensions_meta=[{"name": "Payload", "data_type": "JSONB"}],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dim_names={"Payload"}, hierarchy_level_dim_map={},
        hierarchy_default_dim_map={}, model_id="m1", tenant_slug="demo",
        jwt_token="tok",
    )
    assert len(out) == 2
    assert [row["Amount"] for row in out] == [41, 42]
    xml = xmla_server.build_real_execute_response(
        mdx=mdx, catalog="demo", columns=["Payload", "Amount"], rows=out,
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dimensions_meta=[{"name": "Payload", "data_type": "JSONB"}],
    )
    assert "<Fault" not in xml
    # The real XMLA writer types general numeric measures as xsd:double.
    # Assert the exact numeric cells and their wire type, not an untyped form.
    assert '<Value xsi:type="xsd:double">41.0</Value>' in xml
    assert '<Value xsi:type="xsd:double">42.0</Value>' in xml


@pytest.mark.asyncio
async def test_f1_restoration_preserves_jsonb_strings_and_both_nulls_through_execute():
    from defusedxml import ElementTree as ET
    from shared.typed_member_ref import JSON_NULL_MEMBER, serialize_jsonb_value
    from src.dax.mdschema import build_discover_response
    from src.dax.member_uname import canonical_member_uname
    from src.dax.cube_model import hierarchy_unique_name_for

    values = ["abc", "123", "null", "true", 123, JSON_NULL_MEMBER, None]
    dimensions = [{"name": "Payload", "data_type": "JSONB"}]
    hierarchy = hierarchy_unique_name_for(dimensions[0])
    names = [canonical_member_uname(hierarchy, "Payload", [value], is_multi_level=False)
             for value in values]
    catalog = [{"name": str(value), "value": None if value is JSON_NULL_MEMBER else value,
                "member_ref": name} for value, name in zip(values, names)]

    async def members(dim, _key_dims, _filters):
        return _member_rows(dim, *(serialize_jsonb_value(value) if value is not None else None
                                   for value in values))

    mdx = "SELECT {[Measures].[Amount]} ON COLUMNS, [Payload].[Payload].Members ON ROWS FROM [demo]"
    # A numeric-looking JSON string has facts; the equal-looking JSON number
    # and ordinary strings must be restored with blank cells, without collision.
    rows = [{"Payload": serialize_jsonb_value("123"), "Amount": 37}]
    out = await _restore_empty_axis_members(
        read_member_domain=members,
        dax_statement=mdx, columns=["Payload", "Amount"], rows=rows,
        dimensions_meta=dimensions, measures_meta=[{"name": "Amount"}],
        dim_names={"Payload"}, hierarchy_level_dim_map={}, hierarchy_default_dim_map={},
        model_id="m1", tenant_slug="demo", jwt_token="tok",
    )
    assert len(out) == len(values)
    assert sum(row["Amount"] == 37 for row in out) == 1
    assert sum(row["Amount"] is None for row in out) == len(values) - 1
    execute = ET.fromstring(xmla_server.build_real_execute_response(
        mdx=mdx, catalog="demo", columns=["Payload", "Amount"], rows=out,
        dimensions_meta=dimensions, measures_meta=[{"name": "Amount", "default_agg": "sum"}],
    ))
    ns = {"m": "urn:schemas-microsoft-com:xml-analysis:mddataset"}
    assert [item.text for item in execute.findall('.//m:Axis[@name="Axis1"]//m:UName', ns)] == names
    cells = execute.findall('.//m:CellData/m:Cell', ns)
    populated = [(int(cell.attrib["CellOrdinal"]), cell.find("m:Value", ns).text)
                 for cell in cells if cell.find("m:Value", ns) is not None
                 and cell.find("m:Value", ns).text is not None]
    assert populated == [(1, "37.0")]
    discover = ET.fromstring(build_discover_response(
        request_type="MDSCHEMA_MEMBERS", catalog_name="demo", model_id="m1",
        dimensions=dimensions, measures=[], member_data={"Payload": {"members": catalog}},
    ))
    discovered = [node.text for node in discover.iter() if node.tag.endswith("MEMBER_UNIQUE_NAME")]
    assert set(names).issubset(discovered)


@pytest.mark.asyncio
@pytest.mark.parametrize("domain_state", ["complete", "truncated", "redeployed"])
async def test_execute_restores_empty_members_only_from_a_complete_current_domain(monkeypatch, domain_state):
    """Bug-14163."""
    from modely_excel_support import CATALOG, FactRouter, execute, install_modely, parse_dataset

    class MemberDomainRouter(FactRouter):
        async def __call__(self, **kwargs):
            result = await super().__call__(**kwargs)
            if result["columns"] == ["country_code"]:
                result["rows"].append({"country_code": "FR"})
                if domain_state == "truncated":
                    result["truncated"] = True
                elif domain_state == "redeployed":
                    result["executed_deploy_epoch"] += 1
            return result

    router = MemberDomainRouter([{"country_code": "DE", "base_amount": 10.0}])
    install_modely(monkeypatch, router)
    body = await execute(
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"[Dimensions].[country_code].Members ON 1 FROM [{CATALOG}]",
    )
    data = parse_dataset(body)
    if domain_state == "complete":
        assert data.fault is None, data.fault
        assert data.captions("Axis1") == [("DE",), ("FR",)]
        assert [None if row[0] is None else float(row[0]) for row in data.grid()] == [10, None]
    else:
        assert data.fault and "complete set from the executed model deployment" in data.fault
        assert not data.cells


_GEO = "[Hierarchies].[Geography Channel]"
_COUNTRY = "[Dimensions].[country_code]"
_ACCOUNT = "[Dimensions].[account_type]"
_YEAR = "[Dimensions].[sales_year]"
_SALES = [
    {"sales_year": year, "country_code": country, "city_name": city, "channel_name": "Web",
     "account_type": account, "base_amount": amount}
    for year, country, city, account, amount in (
        (2025, "AE", "Dubai", "Current", 1.0), (2025, "DE", "Berlin", "Savings", 2.0),
        (2025, "DE", "Bonn", None, 4.0), (2026, "DE", "Berlin", "Current", 8.0),
        (2026, "GB", "London", "Savings", 16.0),
    )
]


def _open(field):
    """Excel's set for a field: its total and its members."""
    return f"Hierarchize({{DrilldownLevel({{{field}.[All]}},,,INCLUDE_CALC_MEMBERS)}})"


def _amount(year=2025, **wanted):
    values = [row["base_amount"] for row in _SALES
              if year in (None, row["sales_year"]) and all(row[key] == value for key, value in wanted.items())]
    return sum(values) if values else None


async def _show(monkeypatch, rows, columns="{[Measures].[base_amount]}", source=f"[modely] WHERE ({_YEAR}.&[2025])", before=""):
    from modely_excel_support import FactRouter, execute, install_modely, modely_dimensions, parse_dataset

    router = FactRouter(_SALES)
    install_modely(monkeypatch, router, dimensions=[
        *modely_dimensions(), {"id": "sales_year", "name": "sales_year", "data_type": "INTEGER"},
    ])

    async def pinned(**request):
        return {**await router(**request), "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    async def members(_model, dimension, *_args, **_kwargs):
        values = sorted({row[dimension] for row in _SALES}, key=lambda value: (value is None, value))
        return {"members": [{"value": value, "key": value} for value in values], "complete": True,
                "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1}

    monkeypatch.setattr(xmla_server, "execute_query", pinned)
    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    data = parse_dataset(await execute(f"{before}SELECT {columns} ON 0, {rows} ON 1 FROM {source}"))
    return data, router


def _cells(data):
    return [(*names, *(None if cell is None else float(cell) for cell in cells))
            for names, cells in zip(data.captions("Axis1"), data.grid(), strict=True)]


_PLACES = [("All country_code", {}), *((code, {"country_code": code}) for code in ("AE", "DE", "GB"))]
_ACCOUNTS = [("All account_type", {}), ("Current", {"account_type": "Current"}),
             ("Savings", {"account_type": "Savings"}), ("(blank)", {"account_type": None})]


@pytest.mark.asyncio
async def test_two_fields_on_rows_show_every_combination_and_total(monkeypatch):
    """Bug-19547: GB has no data in 2025 and still has its total and its accounts."""
    rows = f"CrossJoin({_open(_COUNTRY)}, {_open(_ACCOUNT)})"
    data, router = await _show(monkeypatch, rows)
    assert data.fault is None, (data.fault, router.sql)
    assert _cells(data) == [
        (place, account, _amount(**country, **kind)) for place, country in _PLACES for account, kind in _ACCOUNTS
    ]
    data, _ = await _show(monkeypatch, "NON EMPTY " + rows)
    assert set(_cells(data)) == {
        (place, account, amount) for place, country in _PLACES for account, kind in _ACCOUNTS
        if (amount := _amount(**country, **kind)) is not None
    }


@pytest.mark.asyncio
async def test_a_hierarchy_beside_a_field_shows_every_combination_on_every_level(monkeypatch):
    """Bug-19547: a city stands below its own country only."""
    drilled = f"Hierarchize({{DrilldownLevel({{DrilldownLevel({{{_GEO}.[All]}})}},{_GEO}.[Country])}})"
    data, router = await _show(monkeypatch, f"CrossJoin({drilled}, {_open(_ACCOUNT)})")
    assert data.fault is None, (data.fault, router.sql)
    places = [("All Geography Channel", {})]
    for country, cities in (("AE", ["Dubai"]), ("DE", ["Berlin", "Bonn"]), ("GB", ["London"])):
        places.append((country, {"country_code": country}))
        places += [(city, {"country_code": country, "city_name": city}) for city in cities]
    assert _cells(data) == [
        (place, account, _amount(**path, **kind)) for place, path in places for account, kind in _ACCOUNTS
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("countries, shown", [
    (f"{{{_COUNTRY}.&[DE], {_COUNTRY}.&[GB]}}", ["DE", "GB"]),
    (f"TopCount({_COUNTRY}.[country_code].Members, 1, [Measures].[base_amount])", ["DE"]),
], ids=["written", "ranked"])
async def test_chosen_members_show_every_member_of_the_field_beside_them(monkeypatch, countries, shown):
    """Bug-19547: the choice itself does not grow."""
    data, router = await _show(monkeypatch, f"CrossJoin({countries}, {_ACCOUNT}.[account_type].Members)")
    assert data.fault is None, (data.fault, router.sql)
    assert _cells(data) == [
        (country, account, _amount(country_code=country, **kind)) for country in shown for account, kind in _ACCOUNTS[1:]
    ]


@pytest.mark.asyncio
async def test_a_filter_on_a_field_shortens_its_own_members_only(monkeypatch):
    """Bug-19547: with the years on Columns, the axis opposite keeps its own list."""
    data, router = await _show(
        monkeypatch, f"CrossJoin({_open(_COUNTRY)}, {_open(_ACCOUNT)})", columns=_open(_YEAR),
        source=f"(SELECT ({{{_COUNTRY}.&[GB]}}) ON 0 FROM [modely]) WHERE ([Measures].[base_amount])",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert data.captions("Axis0") == [("All sales_year",), ("2025",), ("2026",)]
    assert _cells(data) == [
        (place, account, *(_amount(year, country_code="GB", **kind) for year in (None, 2025, 2026)))
        for place in ("All country_code", "GB") for account, kind in _ACCOUNTS
    ]


@pytest.mark.asyncio
async def test_combinations_above_the_row_limit_are_refused_before_they_are_built(monkeypatch):
    """Bug-19547."""
    original = xmla_server.system_snapshot_get
    monkeypatch.setattr(xmla_server, "system_snapshot_get", lambda key: 8 if key == "result.max_rows" else original(key))
    data, _ = await _show(monkeypatch, f"CrossJoin({_open(_COUNTRY)}, {_open(_ACCOUNT)})")
    assert data.fault == (
        "Showing items with no data gives 9 combinations or more, above the limit of 8 rows. "
        "Filter the fields, use fewer of them, or hide the items with no data."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("opened", [True, False], ids=["with-totals", "plain"])
async def test_a_calculation_has_its_value_at_a_combination_without_data(monkeypatch, opened):
    """Bug-19547: AE has no savings in 2025, and one current sale to subtract."""
    fields = [_open(field) if opened else f"{field}.[{field.split('[')[-1]}.Members" for field in (_COUNTRY, _ACCOUNT)]
    data, router = await _show(
        monkeypatch, f"CrossJoin({','.join(fields)})", columns="{[Measures].[Change]}",
        before=f"WITH MEMBER [Measures].[Change] AS '[Measures].[base_amount] - "
               f"([Measures].[base_amount], {_ACCOUNT}.CurrentMember.PrevMember)' ",
    )
    assert data.fault is None, (data.fault, router.sql)
    assert ("AE", "Savings", -1.0) in _cells(data)
