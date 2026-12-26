"""Bug-10154 — every statement Excel's CUBE functions send is answered correctly.

The owner's Windows Excel session of 2026-09-29 (gateway log, ~21:08 and 21:16)
shows CUBEVALUE/CUBEMEMBER failing. Excel validates each member with a probe::

    WITH MEMBER [Measures].[XL_SD0] AS 'strtomember("<m>").UniqueName'
         MEMBER [Measures].[XL_SD1] AS 'strtomember("<m>").properties("caption")'
         MEMBER [Measures].[XL_SD2] AS
           '{strtomember("<m>")}.item(0).item(0).level.UniqueName'
    SELECT {XL_SD0, XL_SD1, XL_SD2} ON 0 FROM [<cube>] CELL PROPERTIES VALUE

and fetches the number with ``SELECT FROM [<cube>] WHERE (<tuple>)``.

Two defects, both guarded here through the real ``_handle_execute``:

* The probe for a DIMENSION member carried no real measure, so the SQL
  translator expanded it to every model measure and faulted (live: the
  LAST_NON_EMPTY companion rule) -- CUBEMEMBER on a dimension member never
  resolved. A dimension probe verifies its coordinate without projecting measures.
* The level of a measure was answered as ``[Measures]`` -- the HIERARCHY. SSAS
  answers ``[Measures].[MeasuresLevel]``, in the probe, in MDSCHEMA_LEVELS and in
  every cellset ``LName``; all three now use that one value.

Test escape: the Bug-10150 suite drove the calc-member evaluator directly with a
hand-made row, never the Execute entry, so the SQL expansion before evaluation
and the SSAS level name were both outside its reach. Guard: this file. Tier: T2.
"""
from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock

import pytest
import sqlglot
from defusedxml import ElementTree as ET
from sqlglot import exp

from modely_excel_support import FactRouter, discover, execute, install_modely, parse_dataset
from shared.typed_member_ref import encode_member_key_token, serialize_jsonb_value
from src.dax import mdschema
from src.dax import xmla_server
from src.dax.cube_model import build_cube_dimensions
from src.dax.member_uname import (
    MEASURES_LEVEL_UNIQUE_NAME, canonical_member_uname, escape_member_key, parse_member_uname,
)
from src.router_client import GatewayQueryRateLimitExceeded, QueryRouterError

CUBE = "acme-demo__project1__modely"

_MEASURES = [
    {"id": "m1", "name": "base_amount", "display_name": "base amount",
     "default_agg": "sum"},
    # Formatted, so the cell builders emit FmtValue/FormatString for it.
    {"id": "m2", "name": "fee_amount", "default_agg": "sum", "format": "currency"},
    # A LAST_NON_EMPTY measure with no time dimension: expanding a probe to
    # "every measure" faults on it, as the live model did.
    {"id": "m3", "name": "balance", "default_agg": "LAST_NON_EMPTY"},
]
_DIMENSIONS = [{"id": "d1", "name": "channel_code"}]

_MDX_NS = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"


def _probe(member: str, *, with_name: bool = False) -> str:
    # Byte-for-byte the shape Excel sent (gateway log 2026-09-29 21:08:52).
    name_definition = f'''MEMBER [Measures].[XL_SD3] AS 'strtomember("{member}").Name' ''' if with_name else ""
    name_position = ",[Measures].[XL_SD3]" if with_name else ""
    return (
        "WITH MEMBER [Measures].[XL_SD0] AS "
        f"'strtomember(\"{member}\").UniqueName' "
        "MEMBER [Measures].[XL_SD1] AS "
        f"'strtomember(\"{member}\").properties(\"caption\")' "
        "MEMBER [Measures].[XL_SD2] AS "
        f"'{{strtomember(\"{member}\")}}.item(0).item(0).level.UniqueName' "
        f"{name_definition}"
        f"SELECT {{[Measures].[XL_SD0],[Measures].[XL_SD1],[Measures].[XL_SD2]{name_position}}} "
        f"ON 0 FROM [{CUBE}] CELL PROPERTIES VALUE"
    )


_VALUE_TAIL = (
    " CELL PROPERTIES VALUE, FORMAT_STRING, LANGUAGE, BACK_COLOR, FORE_COLOR, "
    "FONT_FLAGS"
)


async def _execute(statement, monkeypatch, *, router_rows=None, session_id=""):
    sqls: list[str] = []

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        return "model-1", "project-1", None, None

    async def fake_measures(*a, **kw):
        return [dict(m) for m in _MEASURES]

    async def fake_dimensions(*a, **kw):
        return [dict(d) for d in _DIMENSIONS]

    async def fake_empty(*a, **kw):
        return []

    async def fake_execute_query(sql, model_id, tenant_slug, jwt_token,
                                 protocol="dax", **_kw):
        sqls.append(sql)
        rows = router_rows(sql) if callable(router_rows) else router_rows
        rows = rows if rows is not None else []
        return {
            "columns": list(rows[0]) if rows else [], "rows": rows, "truncated": False,
            "executed_deployed_version_id": "version-1", "executed_deploy_epoch": 1,
        }

    async def fake_trust(*a, **kw):
        return {"_info_last_refreshed": "2026-09-29T21:20:03"}

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)

    async def fake_resolve_model_slug(catalog, model_id, tenant_slug, jwt_token):
        return "modely"

    monkeypatch.setattr(xmla_server, "_resolve_model_slug", fake_resolve_model_slug)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_empty)
    monkeypatch.setattr(xmla_server, "get_model_named_sets", fake_empty)
    monkeypatch.setattr(xmla_server, "get_model_kpis", fake_empty)
    monkeypatch.setattr(xmla_server, "execute_query", fake_execute_query)
    monkeypatch.setattr(xmla_server, "_fetch_trust_values", fake_trust)

    escaped = (
        statement.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )
    envelope = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{escaped}</Statement></Command>
      <Properties><PropertyList><Catalog>{CUBE}</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""
    method_el = xmla_server._find_method(ET.fromstring(envelope))
    resp = await xmla_server._handle_execute(
        method_el, tenant_slug="acme-demo", jwt_token="tok", session_id=session_id,
    )
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
    return body, sqls


def _cells(body: str) -> dict[int, str | None]:
    root = ET.fromstring(body)
    out: dict[int, str | None] = {}
    for cell in root.iter(f"{_MDX_NS}Cell"):
        value = cell.find(f"{_MDX_NS}Value")
        out[int(cell.get("CellOrdinal"))] = value.text if value is not None else None
    return out


def _lnames(body: str) -> list[str]:
    root = ET.fromstring(body)
    # Axis members only (the AxesInfo declaration element carries no text).
    return [el.text for el in root.iter(f"{_MDX_NS}LName") if el.text]


# --------------------------------------------------------------------------
# Member probes
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_measure_probe_answers_as_ssas(monkeypatch):
    """The exact logged statement: identity, caption, SSAS Measures level."""
    body, sqls = await _execute(_probe("[Measures].[base_amount]"), monkeypatch)
    assert "Fault" not in body, body
    assert _cells(body) == {
        0: "[Measures].[base_amount]",
        1: "base amount",
        2: "[Measures].[MeasuresLevel]",
    }
    # Identities only: no fact query is sent for a probe.
    assert sqls == []
    # The probe's own axis members sit on the same Measures level.
    assert set(_lnames(body)) == {MEASURES_LEVEL_UNIQUE_NAME}


# A standalone flat attribute is published under the ``[Dimensions]`` group
# node (MDSCHEMA_HIERARCHIES), so that is the WIRE form Excel sends and must get
# back; the internal ``[channel_code].[channel_code]`` spelling resolves too.
_WIRE = "[Dimensions].[channel_code]"


@pytest.mark.parametrize("member", [
    f"{_WIRE}.&[WEB]",
    # The published flat name is the text key.
    f"{_WIRE}.[WEB]",
    "[channel_code].[channel_code].&[WEB]",
])
@pytest.mark.asyncio
async def test_dimension_member_probe_resolves_instead_of_faulting(monkeypatch, member):
    """Before the fix this faulted: with no real measure the probe expanded to
    every model measure and tripped the LAST_NON_EMPTY rule."""
    body, sqls = await _execute(_probe(member), monkeypatch, router_rows=[{"channel_code": "WEB"}])
    assert "Fault" not in body, body
    assert _cells(body) == {
        0: canonical_member_uname(_WIRE, "channel_code", ["WEB"], is_multi_level=False),
        1: "WEB",
        2: f"{_WIRE}.[channel_code]",
    }
    # Each spelling: one member lookup, then the probe.
    assert len(sqls) == 2, sqls


@pytest.mark.asyncio
@pytest.mark.parametrize("key, router_rows", [
    ("NO_SUCH_CHANNEL", []),
    ("web", [{"channel_code": "WEB"}]),
    (escape_member_key("1", for_unique_name=True), [{"channel_code": 1}]),
    ("None", [{"channel_code": None}]),
])
async def test_dimension_probe_requires_the_requested_member(monkeypatch, key, router_rows):
    """Bug-13512."""
    body, _ = await _execute(_probe(f"{_WIRE}.[{key}]"), monkeypatch, router_rows=router_rows)
    assert "Fault" not in body, body
    assert not any(_cells(body).values())


@pytest.mark.asyncio
@pytest.mark.parametrize("key, caption", [
    (None, "(blank)"), ("", "(blank)"), (42, "42"), (date(2025, 1, 2), "2025-01-02"),
])
async def test_dimension_probe_returns_the_typed_member_identity(monkeypatch, key, caption):
    token = escape_member_key(key)
    body, _ = await _execute(
        _probe(f"{_WIRE}.&[{token}]"), monkeypatch, router_rows=[{"channel_code": key}],
    )
    assert "Fault" not in body, body
    assert _cells(body) == {0: f"{_WIRE}.[{token}]", 1: caption, 2: f"{_WIRE}.[channel_code]"}
    types = {
        value.get("{http://www.w3.org/2001/XMLSchema-instance}type")
        for value in ET.fromstring(body).iterfind(f".//{_MDX_NS}Cell/{_MDX_NS}Value")
    }
    assert types == {"xsd:string"}


@pytest.mark.asyncio
async def test_dimension_probe_requires_the_full_ancestor_path(monkeypatch):
    """Bug-13512."""
    router = FactRouter([
        {"business_date_year": year, "business_date_quarter": 2, "business_date_month": 4}
        for year in (2024, 2025)
    ])
    install_modely(monkeypatch, router)
    hierarchy = "[Time].[business date quarter hierarchy]"
    level = f"{hierarchy}.[Month]"
    valid_path = f"{level}.&[{escape_member_key(2025)}]&[{escape_member_key(2)}]&[{escape_member_key(4)}]"
    missing_path = f"{level}.&[{escape_member_key(2026)}]&[{escape_member_key(2)}]&[{escape_member_key(4)}]"
    known = await execute(_probe(valid_path))
    assert _cells(known) == {0: valid_path, 1: "4", 2: level}
    unknown = await execute(_probe(missing_path))
    assert "Fault" not in unknown, unknown
    assert not any(_cells(unknown).values())


_HIERARCHY = "[Hierarchies].[Geography]"
_DISTRICT = f"{_HIERARCHY}.[District]"
_GEO_DIMENSIONS = [
    {"name": "Region", "source_column_id": "Region", "data_type": "TEXT"},
    {"name": "District", "source_column_id": "District", "data_type": "JSONB"},
]
_GEO_MODEL = {"name": "Geography", "levels": [
    {"name": name, "ordinal": ordinal,
     "key_attribute": {"id": name, "source": "physical_column"}}
    for ordinal, name in enumerate(("Region", "District"))
]}


def _install_geography(
    monkeypatch, districts, *, truncated=False, result_limit=None, jsonb_region=False,
    district_type="JSONB",
):
    router = FactRouter([
        {"Region": serialize_jsonb_value(region) if jsonb_region else region,
         "District": serialize_jsonb_value(district) if district_type == "JSONB" else district,
         "base_amount": 10 * ordinal}
        for ordinal, (region, district) in enumerate(districts, start=1)
    ])

    async def query(*, sql, **kwargs):
        # The fixture stores JSONB in transport form. Comparing that text
        # to the JSONB literal's payload preserves number/text distinctions.
        tree = sqlglot.parse_one(sql, read="postgres")
        for cast in tree.find_all(exp.Cast):
            if cast.to.is_type(exp.DataType.Type.JSONB):
                cast.replace(cast.this)
        result = await router(sql=tree.sql(), **kwargs)
        if "District" in result["columns"]:
            result["caption_columns"] = {"District": "District__caption"}
            result["columns"].append("District__caption")
            for row in result["rows"]:
                row["District__caption"] = "Central district"
        if result_limit is not None and len(result["rows"]) > result_limit:
            return {**result, "rows": result["rows"][:result_limit], "truncated": True}
        return {**result, "truncated": truncated}

    async def hierarchies(*_args, **_kwargs):
        return [_GEO_MODEL]

    dimensions = [_GEO_DIMENSIONS[0], {**_GEO_DIMENSIONS[1], "data_type": district_type}]
    if jsonb_region:
        dimensions = [{**dimensions[0], "data_type": "JSONB"}, dimensions[1]]
    install_modely(monkeypatch, query, measures=_MEASURES, dimensions=dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", hierarchies)


@pytest.mark.asyncio
@pytest.mark.parametrize("reference, key, district_type, resolved_key", [
    ("[District].[District].&[2025]", 2025, "JSONB", 2025),
    ("[Dimensions].[District].[Central district]", 2025, "JSONB", 2025),
    pytest.param("[Dimensions].[District].&[2025-01-06]", "2025-01-06", "DATE",
                 date(2025, 1, 6), id="untagged-date"),
])
async def test_flat_probe_returns_the_published_identity_for_legacy_references(
    monkeypatch, reference, key, district_type, resolved_key,
):
    _install_geography(monkeypatch, [("north", key)], district_type=district_type)
    data = parse_dataset(await execute(_probe(reference, with_name=True)))
    assert data.fault is None, data.fault
    hierarchy = "[Dimensions].[District]"
    assert data.cells == {
        0: f"{hierarchy}.[{escape_member_key(resolved_key)}]",
        1: "Central district",
        2: f"{hierarchy}.[District]",
        3: "Central district",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("result_limit", [None, 1], ids=["complete-domain", "oversized-domain"])
@pytest.mark.parametrize("selection", ["cube-member", "set-intersection"])
async def test_discovered_flat_text_member_round_trips_despite_caption_collision(
    monkeypatch, result_limit, selection,
):
    key = "Central district"
    keys = ["central", key]
    _install_geography(monkeypatch, [("north", "central"), ("south", key)], result_limit=result_limit)

    async def members(*_args, **_kwargs):
        return {"complete": True, "members": [
            {"name": value, "value": value, "caption": key} for value in keys
        ]}

    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    hierarchy = "[Dimensions].[District]"
    discovered = await discover(
        "MDSCHEMA_MEMBERS", f"<HIERARCHY_UNIQUE_NAME>{hierarchy}</HIERARCHY_UNIQUE_NAME>",
        "sid-excel",
    )
    row, = [member for member in discovered if member["MEMBER_KEY"] == key]
    assert row["MEMBER_CAPTION"] == key
    name = row["MEMBER_UNIQUE_NAME"]
    if selection == "cube-member":
        data = parse_dataset(await execute(_probe(name, with_name=True)))
        assert data.fault is None, data.fault
        assert data.cells == {
            0: name, 1: key, 2: row["LEVEL_UNIQUE_NAME"], 3: row["MEMBER_NAME"],
        }
    else:
        equivalent = f"{hierarchy}.&[{key}]"
        if result_limit is not None:
            legacy = await execute(
                f"WITH SET Selected AS Intersect({{{name}}}, {{{equivalent}}}) "
                f"SELECT Selected ON 0 FROM [{CUBE}]"
            )
            assert "requires complete member results" in (parse_dataset(legacy).fault or "")
            equivalent = f"{hierarchy}.&[{encode_member_key_token(key, force_typed=True)}]"
        data = parse_dataset(await execute(
            f"WITH SET Selected AS Intersect({{{name}}}, {{{equivalent}}}) "
            f"SELECT Selected ON 0 FROM [{CUBE}]"
        ))
        assert data.fault is None, data.fault
        assert data.unames("Axis0") == [(name,)]


@pytest.mark.asyncio
async def test_hierarchy_probe_name_agrees_with_discover_and_execute(monkeypatch):
    _install_geography(monkeypatch, [("north", 2025)])
    uname = f"{_DISTRICT}.&[north]&[{escape_member_key(2025)}]"
    row, = mdschema._rows_members(
        catalog=CUBE, measures=[],
        dimensions=build_cube_dimensions(_GEO_DIMENSIONS, [_GEO_MODEL]),
        restrictions={"LEVEL_UNIQUE_NAME": [_DISTRICT]},
        member_data={"Geography": {"members_by_level": {"1": [
            {"name": "2025", "caption": "Central district", "key_path": ["north", 2025]},
        ]}}},
    )
    axis = ET.fromstring(await execute(
        f"SELECT {{{_DISTRICT}.Members}} DIMENSION PROPERTIES MEMBER_NAME ON 0 FROM [{CUBE}]",
    ))
    member = axis.find(f".//{_MDX_NS}Axis[@name='Axis0']//{_MDX_NS}Member")
    assert member is not None
    assert member.findtext(f"{_MDX_NS}MEMBER_NAME") == row["MEMBER_NAME"] == "2025"
    assert member.findtext(f"{_MDX_NS}Caption") == row["MEMBER_CAPTION"] == "Central district"
    response = await execute(_probe(uname, with_name=True))
    assert _cells(response) == {
        0: row["MEMBER_UNIQUE_NAME"], 1: row["MEMBER_CAPTION"], 2: _DISTRICT,
        3: row["MEMBER_NAME"],
    }
    name_value = ET.fromstring(response).find(f".//{_MDX_NS}Cell[@CellOrdinal='3']/{_MDX_NS}Value")
    assert name_value.get("{http://www.w3.org/2001/XMLSchema-instance}type") == "xsd:string"


@pytest.mark.asyncio
@pytest.mark.parametrize("parent, found", [("north", True), ("east", False)])
async def test_typed_text_probe_verifies_full_path_above_result_limit(monkeypatch, parent, found):
    _install_geography(monkeypatch, [("north", "central"), ("south", "central")], result_limit=1)
    uname = f"{_DISTRICT}.&[{parent}]&[central]"
    typed = f"{_DISTRICT}.&[{encode_member_key_token(parent, force_typed=True)}]" \
        f"&[{encode_member_key_token('central', force_typed=True)}]"
    legacy = parse_dataset(await execute(_probe(uname, with_name=True)))
    assert "requires complete member results" in (legacy.fault or "")
    data = parse_dataset(await execute(_probe(typed, with_name=True)))
    assert data.fault is None, data.fault
    if found:
        assert data.cells == {0: uname, 1: "Central district", 2: _DISTRICT, 3: "central"}
    else:
        assert not any(data.cells.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("parent, other_district, truncated, fault", [
    ("north", None, False, None),
    ("north", ("south", "2025"), False, None),
    ("north", ("north", "2025"), False, "ambiguous"),
    ("7", ("7", "2025"), False, "ambiguous"),
    ("north", None, True, "requires complete member results"),
])
async def test_legacy_hierarchy_probe_requires_one_complete_typed_coordinate(
    monkeypatch, parent, other_district, truncated, fault,
):
    districts = [(parent, 2025)]
    if other_district:
        districts.append(other_district)
    _install_geography(monkeypatch, districts, truncated=truncated)

    ancestor = f"{_DISTRICT}.&[{escape_member_key(parent, for_unique_name=True)}]"
    response = await execute(_probe(f"{ancestor}&[2025]"))
    if fault:
        assert fault in response and "Fault" in response
        if fault == "ambiguous":
            assert "Use the typed unique name" in response
            canonical = f"{ancestor}&[{escape_member_key('2025', for_unique_name=True)}]"
            assert _cells(await execute(_probe(canonical))) == {
                0: canonical, 1: "Central district", 2: _DISTRICT,
            }
    else:
        assert _cells(response) == {
            0: f"{ancestor}&[{escape_member_key(2025)}]",
            1: "Central district", 2: _DISTRICT,
        }


@pytest.mark.asyncio
async def test_probe_does_not_use_a_typed_child_to_resolve_an_ambiguous_parent(monkeypatch):
    _install_geography(monkeypatch, [(2025, 4), ("2025", 5)], jsonb_region=True)
    data = parse_dataset(await execute(_probe(f"{_DISTRICT}.&[2025]&[{escape_member_key(5)}]")))
    assert data.fault and "ambiguous" in data.fault and "Use the typed unique name" in data.fault


@pytest.mark.asyncio
@pytest.mark.parametrize("comparison_parent, expected", [
    ("north", 10), ("south", 20), (1, 10), (2, 20), (3, None),
])
async def test_conditional_subselect_compares_full_member_coordinates(
    monkeypatch, comparison_parent, expected,
):
    typed = isinstance(comparison_parent, int)
    first, second, leaf = (1, 2, 4) if typed else ("north", "south", "central")
    _install_geography(
        monkeypatch, [(first, leaf), (second, leaf)], result_limit=1, jsonb_region=typed,
    )
    leaf_key = escape_member_key(leaf, for_unique_name=True)
    north = f"{_DISTRICT}.&[{encode_member_key_token(first, force_typed=True)}]&[{leaf_key}]"
    south = f"{_DISTRICT}.&[{encode_member_key_token(second, force_typed=True)}]&[{leaf_key}]"
    compared = f"{_HIERARCHY}.&[{encode_member_key_token(comparison_parent, force_typed=True)}]&[{leaf_key}]"
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0 FROM ("
        f"SELECT Iif(Count(Intersect({{{north}}}, {{{compared}}})) = 1, "
        f"{{{north}}}, {{{south}}}) ON 0 FROM [{CUBE}])"
    ))
    if expected is None:
        assert data.fault and "could not be resolved" in data.fault
        return
    assert data.fault is None, data.fault
    assert float(data.cells[0]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("districts, selected_parent, selected_leaf, fault", [
    pytest.param([(1, 4), (2, 4)], 2, "4", None, id="legacy-key"),
    pytest.param([(1, 4), (2, 4), (2, "4")], 2, "4", "ambiguous", id="ambiguous-key"),
    pytest.param(
        [(1, 4), (2, 4)], 3, escape_member_key(4), "could not be resolved", id="missing-parent",
    ),
])
async def test_conditional_subselect_verifies_every_selected_member(
    monkeypatch, districts, selected_parent, selected_leaf, fault,
):
    _install_geography(monkeypatch, districts, jsonb_region=True)
    first = f"{_DISTRICT}.&[{escape_member_key(1)}]&[{escape_member_key(4)}]"
    selected = f"{_DISTRICT}.&[{escape_member_key(selected_parent)}]&[{selected_leaf}]"
    unused = f"{_DISTRICT}.&[{escape_member_key(9)}]&[{escape_member_key(4)}]"
    data = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0 FROM ("
        f"SELECT Iif(1 = 1, {{{first}, {selected}}}, {{{unused}}}) ON 0 FROM [{CUBE}])"
    ))
    if fault:
        assert data.fault and fault in data.fault
    else:
        assert data.fault is None, data.fault
        assert float(data.cells[0]) == 30


@pytest.mark.asyncio
@pytest.mark.parametrize("second_key, first_operand", [
    ("central", "caption"),
    ("another", "caption"),
    ("Central district", "caption"),
    ("Central district", "key"),
    ("Central district", "level"),
])
async def test_flat_set_members_resolve_a_caption_only_when_unique(
    monkeypatch, second_key, first_operand,
):
    _install_geography(monkeypatch, [("north", "central"), ("south", second_key)])
    hierarchy = "[Dimensions].[District]"
    legacy = f"{{{hierarchy}.[Central district]}}"
    operands = {
        "caption": (legacy, f"{{{hierarchy}.&[central]}}"),
        "key": (f"{{{hierarchy}.&[Central district]}}", legacy),
        "level": (f"{hierarchy}.Members", legacy),
    }
    left, right = operands[first_operand]
    data = parse_dataset(await execute(
        f"WITH SET Selected AS Intersect({left}, {right}) SELECT Selected ON 0 FROM [{CUBE}]"
    ))
    if second_key == "central":
        assert data.fault is None, data.fault
        name = canonical_member_uname(hierarchy, "District", ["central"], is_multi_level=False)
        assert data.unames("Axis0") == [(name,)]
    elif second_key == "Central district":
        # [District].[Central district] is that member's own published name:
        # its text key decides, never another member's equal caption.
        assert data.fault is None, data.fault
        name = canonical_member_uname(hierarchy, "District", ["Central district"], is_multi_level=False)
        assert data.unames("Axis0") == ([] if first_operand == "caption" else [(name,)])
    else:
        assert data.fault and "ambiguous" in data.fault and "Use the typed unique name" in data.fault


@pytest.mark.asyncio
@pytest.mark.parametrize("operator, selected_parent", [("Intersect", "north"), ("Except", "south")])
@pytest.mark.parametrize("key, result_limit", [(2025, None), ("central", 1)])
async def test_statement_sets_compare_the_full_governed_coordinate(
    monkeypatch, operator, selected_parent, key, result_limit,
):
    _install_geography(monkeypatch, [("north", key), ("south", key)], result_limit=result_limit)
    published = escape_member_key(key, for_unique_name=True)
    north, south = (encode_member_key_token(parent, force_typed=True) for parent in ("north", "south"))
    body = await execute(
        f"WITH SET Selected AS {operator}("
        f"{{{_DISTRICT}.&[{north}]&[{published}], {_DISTRICT}.&[{south}]&[{key}]}}, "
        f"{{{_HIERARCHY}.&[{north}]&[{key}]}}) SELECT Selected ON 0 FROM [{CUBE}]"
    )
    data = parse_dataset(body)
    assert data.fault is None, data.fault
    assert data.unames("Axis0") == [(
        f"{_DISTRICT}.&[{selected_parent}]&[{published}]",
    )]


@pytest.mark.asyncio
@pytest.mark.parametrize("districts, path, jsonb_region, fault", [
    ([("north", 2025), ("south", 2025)], "&[north]&[2025]", False, None),
    ([("north", 2025), ("north", "2025")], "&[north]&[2025]", False, "ambiguous"),
    ([(2025, 4), ("2025", 5)], f"&[2025]&[{escape_member_key(5)}]", True, "ambiguous"),
])
async def test_slicer_membership_resolves_legacy_keys_under_their_parent(
    monkeypatch, districts, path, jsonb_region, fault,
):
    _install_geography(monkeypatch, districts, jsonb_region=jsonb_region)
    data = parse_dataset(await execute(
        f"WITH SET Selected AS {{{_HIERARCHY}.{path}}} "
        f"MEMBER [Measures].[Related] AS Intersect({_HIERARCHY}.CurrentMember, Selected).Count "
        f"SELECT {{[Measures].[Related]}} ON 0, {_DISTRICT}.Members ON 1 FROM [{CUBE}]"
    ))
    if fault:
        assert data.fault and fault in data.fault
    else:
        assert data.fault is None, data.fault
        assert {member: data.cells[index] for index, member in enumerate(data.unames("Axis1"))} == {
            (f"{_DISTRICT}.&[north]&[{escape_member_key(2025)}]",): "1",
            (f"{_DISTRICT}.&[south]&[{escape_member_key(2025)}]",): "0",
        }


@pytest.mark.asyncio
async def test_statement_set_cannot_compare_an_incomplete_level_coordinate(monkeypatch):
    _install_geography(monkeypatch, [("north", 2025)])
    data = parse_dataset(await execute(
        f"WITH SET Selected AS Except("
        f"{{{_DISTRICT}.&[north]&[2025]}}, {{{_DISTRICT}.&[2025]}}) "
        f"SELECT Selected ON 0 FROM [{CUBE}]"
    ))
    assert data.fault and "complete hierarchy path" in data.fault


@pytest.fixture
def drill_filters(monkeypatch):
    from src.dax import drillthrough_handler

    filters = []

    async def drill(measure_id, grouping_levels, jwt_token, **kwargs):
        filters.extend(grouping_levels)
        return {"rows": [], "columns": []}

    monkeypatch.setattr(drillthrough_handler, "execute_drill_through", drill)
    return filters


@pytest.mark.asyncio
@pytest.mark.parametrize("districts, key, expected, fault, placement, result_limit", [
    ([("north", 2025), ("south", "2025")], "2025", "2025", None, "slicer", None),
    ([("north", 2025)], "2025", "2025", None, "subselect", None),
    ([("north", 2025)], "2025", "2025", None, "columns", None),
    ([("north", 2025)], "2025", "2025", None, "columns-with-slicer", None),
    ([("north", 2025), ("north", "2025")], "2025", None, "ambiguous", "slicer", None),
    ([("north", 2025)], "2024", None, "could not be resolved", "slicer", None),
    ([("north", "central"), ("south", "central")], "central", '"central"', None, "slicer", 1),
    ([("north", "east"), ("south", "central")], "central", None, "could not be resolved", "slicer", 1),
])
async def test_drill_uses_the_resolved_jsonb_coordinate(
    monkeypatch, drill_filters, districts, key, expected, fault, placement, result_limit,
):
    _install_geography(monkeypatch, districts, result_limit=result_limit)
    north = encode_member_key_token("north", force_typed=True)
    member = f"{_DISTRICT}.&[{north}]&[{key}]"
    measure = f"[Measures].[{_MEASURES[0]['name']}]"
    statements = {
        "slicer": f"SELECT FROM [{CUBE}] WHERE ({measure}, {member})",
        "subselect": f"SELECT FROM (SELECT {{{member}}} ON 0 FROM [{CUBE}]) WHERE ({measure})",
        "columns": f"SELECT {{({measure}, {member})}} ON 0 FROM [{CUBE}]",
        "columns-with-slicer": (
            f"SELECT {{({measure}, {member})}} ON 0 FROM [{CUBE}] "
            'WHERE (StrToMember("[Dimensions].[Region].&[north]"))'
        ),
    }
    response = await execute(f"DRILLTHROUGH {statements[placement]}")
    if fault:
        assert fault in response and "Fault" in response
        assert drill_filters == []
    else:
        assert "Fault" not in response, response
        assert sorted((item["column"], item["value"]) for item in drill_filters) == [
            ("District", expected), ("Region", "north"),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("parent", [2, 3], ids=["existing-parent", "missing-parent"])
@pytest.mark.parametrize("district_type", ["JSONB", "INTEGER"])
async def test_drill_verifies_the_full_typed_coordinate(
    monkeypatch, drill_filters, parent, district_type,
):
    jsonb = district_type == "JSONB"
    regions = (1, 2) if jsonb else ("north", "south")
    parent = parent if jsonb else {2: "south", 3: "east"}[parent]
    _install_geography(
        monkeypatch, [(region, 4) for region in regions],
        result_limit=1, jsonb_region=jsonb, district_type=district_type,
    )
    member = f"{_DISTRICT}.&[{encode_member_key_token(parent, force_typed=True)}]&[{escape_member_key(4)}]"
    response = await execute(
        f"DRILLTHROUGH SELECT FROM [{CUBE}] WHERE ([Measures].[base_amount], {member})"
    )
    if parent not in regions:
        data = parse_dataset(response)
        assert data.fault and "could not be resolved" in data.fault
        assert drill_filters == []
    else:
        assert "Fault" not in response, response
        assert drill_filters == [
            {"column": "District", "value": "4" if jsonb else 4},
            {"column": "Region", "value": "2" if jsonb else parent},
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["central", "missing"])
async def test_drill_verifies_a_flat_text_key_before_routing(monkeypatch, drill_filters, key):
    _install_geography(monkeypatch, [("north", "central")], district_type="TEXT")
    data = await execute(
        f"DRILLTHROUGH SELECT FROM [{CUBE}] WHERE "
        f"([Measures].[base_amount], [Dimensions].[District].&[{key}])"
    )
    if key == "missing":
        assert "Fault" in data and "could not be resolved" in data
        assert drill_filters == []
    else:
        assert "Fault" not in data, data
        assert drill_filters == [{"column": "District", "value": key}]


@pytest.mark.asyncio
async def test_drill_resolves_an_existing_legacy_date_key(monkeypatch, drill_filters):
    _install_geography(monkeypatch, [("north", "2025-01-06")], district_type="DATE")
    data = await execute(
        f"DRILLTHROUGH SELECT FROM [{CUBE}] WHERE "
        "([Measures].[base_amount], [Dimensions].[District].&[2025-01-06])"
    )
    assert "Fault" not in data, data
    assert drill_filters == [{"column": "District", "value": "2025-01-06"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("member, keys, result_limit, expected", [
    ("[Dimensions].[District].&[2025]", [2025], None, "2025"),
    ("[Dimensions].[District].[2025]", [2025], None, "2025"),
    pytest.param("[Dimensions].[District].[2025]", [2025, "2025"], None, None,
                 id="caption-matches-text-and-number"),
    ('StrToMember("[Dimensions].[District].&[2025]")', [2025], None, "2025"),
    pytest.param(
        canonical_member_uname("[Dimensions].[District]", "District", ["District"], is_multi_level=False),
        ["District", "central"], 1, '"District"',
        id="published-text",
    ),
    pytest.param("[Dimensions].[District].[Central district]", [2025], None, "2025",
                 id="caption-differs-from-key"),
    pytest.param("[Dimensions].[District].[Central district]", ["All"], None, '"All"',
                 id="caption-for-all-like-data-key"),
    pytest.param(
        'StrToSet("{[Dimensions].[District].[Central district]}")', ['central"annex'], None,
        serialize_jsonb_value('central"annex'), id="caption-in-set-literal",
    ),
    pytest.param("[Dimensions].[District].[Central district]", [2025, 2026], None, None,
                 id="ambiguous-caption"),
])
async def test_drill_verifies_flat_jsonb_member_names(
    monkeypatch, drill_filters, member, keys, result_limit, expected,
):
    _install_geography(monkeypatch, [("north", key) for key in keys], result_limit=result_limit)
    response = await execute(
        f"DRILLTHROUGH SELECT FROM [{CUBE}] WHERE ([Measures].[base_amount], {member})"
    )
    if expected is None:
        data = parse_dataset(response)
        assert data.fault and "ambiguous" in data.fault and "Use the typed unique name" in data.fault
        assert drill_filters == []
        return
    assert "Fault" not in response, response
    assert drill_filters == [{"column": "District", "value": expected}]


@pytest.mark.asyncio
@pytest.mark.parametrize("error, status, fault_code, message", [
    (QueryRouterError("Source execution failed", 502), 200,
     xmla_server.XMLA_SERVER_FAULT_CODE, "Source execution failed"),
    (QueryRouterError("Member access denied", 403), 403,
     xmla_server.XMLA_CLIENT_FAULT_CODE, "Member access denied"),
    (GatewayQueryRateLimitExceeded(7), 200,
     xmla_server.XMLA_CLIENT_FAULT_CODE, "Query rate limit exceeded. Try again in 7 seconds."),
])
async def test_dimension_probe_preserves_the_governed_lookup_fault(
    monkeypatch, error, status, fault_code, message,
):
    router = FactRouter([{"channel_code": "WEB"}])
    install_modely(monkeypatch, router, measures=_MEASURES, dimensions=_DIMENSIONS)

    async def refuse_query(**_kwargs):
        raise error

    monkeypatch.setattr(xmla_server, "execute_query", refuse_query)
    method = ET.fromstring(
        f"<Execute><Command><Statement/></Command><Properties><PropertyList>"
        f"<Catalog>{CUBE}</Catalog></PropertyList></Properties></Execute>"
    )
    method.find("./Command/Statement").text = _probe(f"{_WIRE}.[WEB]")
    response = await xmla_server._handle_execute(method, "acme-demo", "token")
    assert response.status_code == status
    soap = "{http://schemas.xmlsoap.org/soap/envelope/}"
    fault = ET.fromstring(response.body).find(f".//{soap}Fault")
    assert fault.findtext(f"{soap}faultcode") == fault_code
    assert fault.findtext(f"{soap}faultstring") == message


@pytest.mark.asyncio
async def test_all_member_probe_resolves(monkeypatch):
    body, sqls = await _execute(_probe(f"{_WIRE}.[All]"), monkeypatch)
    assert "Fault" not in body, body
    cells = _cells(body)
    assert cells[0] == f"{_WIRE}.[All]"
    assert cells[2] == f"{_WIRE}.[(All)]"
    assert sqls == []


@pytest.mark.asyncio
async def test_unknown_member_probe_stays_unresolved(monkeypatch):
    """Fail closed: a measure the catalogue does not publish is NULL (#N/A)."""
    body, sqls = await _execute(_probe("[Measures].[no_such_measure]"), monkeypatch)
    assert "Fault" not in body, body
    assert all(v is None for v in _cells(body).values())
    assert sqls == []


@pytest.mark.asyncio
async def test_probe_mixed_with_a_real_measure_still_goes_to_the_source(monkeypatch):
    """Only a PURE probe skips the fact query; a real measure on the axis is
    still served by the governed query."""
    stmt = (
        "WITH MEMBER [Measures].[XL_SD0] AS "
        "'strtomember(\"[Measures].[base_amount]\").UniqueName' "
        "SELECT {[Measures].[XL_SD0],[Measures].[fee_amount]} ON 0 "
        f"FROM [{CUBE}] CELL PROPERTIES VALUE"
    )
    body, sqls = await _execute(
        stmt, monkeypatch, router_rows=[{"fee_amount": 12.5}],
    )
    assert "Fault" not in body, body
    assert len(sqls) == 1 and "fee_amount" in sqls[0]
    assert _cells(body)[0] == "[Measures].[base_amount]"


# --------------------------------------------------------------------------
# CUBEVALUE value queries -- the number still comes from the governed query
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cubevalue_measure_only(monkeypatch):
    stmt = (
        f"SELECT  FROM [{CUBE}] WHERE ([Measures].[base_amount])" + _VALUE_TAIL
    )
    body, sqls = await _execute(
        stmt, monkeypatch, router_rows=[{"base_amount": 180442041.28}],
    )
    assert "Fault" not in body, body
    assert len(sqls) == 1 and 'SUM("base_amount")' in sqls[0]
    assert float(_cells(body)[0]) == pytest.approx(180442041.28)


@pytest.mark.parametrize("member", [
    "[Dimensions].[channel_code].&[WEB]",
    "[Dimensions].[channel_code].[WEB]",
])
@pytest.mark.asyncio
async def test_cubevalue_measure_and_member_tuple(monkeypatch, member):
    stmt = (
        f"SELECT  FROM [{CUBE}] WHERE ([Measures].[base_amount],{member})"
        + _VALUE_TAIL
    )

    def rows(sql):
        # The untyped slicer member is verified in the governed member domain
        # (grouped by the member's column) before the value query filters on
        # it (xmla-contract.md).
        if "GROUP BY" in sql:
            return [{"channel_code": "WEB", "base_amount": 25312170.58}]
        return [{"base_amount": 25312170.58}]

    body, sqls = await _execute(stmt, monkeypatch, router_rows=rows)
    assert "Fault" not in body, body
    assert len(sqls) == 2, sqls
    value_sql = sqls[-1]
    assert "GROUP BY" in sqls[0] and "GROUP BY" not in value_sql
    assert '"channel_code"' in value_sql and "'WEB'" in value_sql, value_sql
    assert float(_cells(body)[0]) == pytest.approx(25312170.58)


# --------------------------------------------------------------------------
# One Measures-level name across Discover and Execute
# --------------------------------------------------------------------------

def test_mdschema_publishes_the_same_measures_level():
    levels = mdschema._rows_levels(CUBE, [dict(d) for d in _DIMENSIONS], {})
    measures_level = [r for r in levels if r["HIERARCHY_UNIQUE_NAME"] == "[Measures]"]
    assert [r["LEVEL_UNIQUE_NAME"] for r in measures_level] == [
        MEASURES_LEVEL_UNIQUE_NAME,
    ]
    assert MEASURES_LEVEL_UNIQUE_NAME == "[Measures].[MeasuresLevel]"
    # MDSCHEMA_MEMBERS: the measure rows carry it, and a restriction by either
    # the SSAS name or the legacy one still returns them.
    for level in (MEASURES_LEVEL_UNIQUE_NAME, "[Measures]"):
        members = mdschema._rows_members(
            CUBE, [dict(m) for m in _MEASURES], [],
            {"LEVEL_UNIQUE_NAME": [level]},
        )
        assert {r["MEMBER_UNIQUE_NAME"] for r in members} == {
            "[Measures].[base_amount]", "[Measures].[fee_amount]",
            "[Measures].[balance]",
        }
        assert {r["LEVEL_UNIQUE_NAME"] for r in members} == {
            MEASURES_LEVEL_UNIQUE_NAME,
        }


# --------------------------------------------------------------------------
# Cell properties: only what CELL PROPERTIES asks for (MDX "Using Cell
# Properties": "If the CELL PROPERTIES keyword is used, only those cell
# properties explicitly stated with the keyword are returned"; without it,
# VALUE, FORMATTED_VALUE, CELL_ORDINAL). Owner re-test 2026-09-29 ~23:00: the
# probe asked for VALUE and got a CellInfo of seven properties; Excel accepted
# the HTTP 200 answer, sent no value query and every CUBE cell stayed #N/A.
# --------------------------------------------------------------------------

def _cell_info(body: str) -> list[tuple[str, str | None, str | None]]:
    root = ET.fromstring(body)
    info = next(root.iter(f"{_MDX_NS}CellInfo"))
    return [
        (child.tag.replace(_MDX_NS, ""), child.get("name"), child.get("type"))
        for child in info
    ]


def _cell_children(body: str) -> set[str]:
    root = ET.fromstring(body)
    return {
        child.tag.replace(_MDX_NS, "")
        for cell in root.iter(f"{_MDX_NS}Cell")
        for child in cell
    }


@pytest.mark.asyncio
async def test_probe_declares_and_returns_only_value(monkeypatch):
    body, _ = await _execute(_probe("[Measures].[base_amount]"), monkeypatch)
    assert _cell_info(body) == [("Value", "VALUE", None)]
    assert _cell_children(body) == {"Value"}


@pytest.mark.asyncio
async def test_cubevalue_cell_info_follows_the_request(monkeypatch):
    """Excel's value query: CellInfo lists exactly the six requested properties
    in request order; the unrequested FmtValue is not sent, FormatString is."""
    stmt = f"SELECT  FROM [{CUBE}] WHERE ([Measures].[fee_amount])" + _VALUE_TAIL
    body, _ = await _execute(stmt, monkeypatch, router_rows=[{"fee_amount": 12.5}])
    assert "Fault" not in body, body
    assert _cell_info(body) == [
        ("Value", "VALUE", None),
        ("FormatString", "FORMAT_STRING", "xs:string"),
        ("Language", "LANGUAGE", "xs:unsignedInt"),
        ("BackColor", "BACK_COLOR", "xs:unsignedInt"),
        ("ForeColor", "FORE_COLOR", "xs:unsignedInt"),
        ("FontFlags", "FONT_FLAGS", "xs:int"),
    ]
    assert _cell_children(body) == {"Value", "FormatString"}
    assert float(_cells(body)[0]) == pytest.approx(12.5)


@pytest.mark.asyncio
async def test_no_cell_properties_clause_uses_the_ssas_default_set(monkeypatch):
    stmt = f"SELECT {{[Measures].[fee_amount]}} ON 0 FROM [{CUBE}]"
    body, _ = await _execute(stmt, monkeypatch, router_rows=[{"fee_amount": 12.5}])
    assert "Fault" not in body, body
    assert _cell_info(body) == [
        ("Value", "VALUE", None),
        ("FmtValue", "FORMATTED_VALUE", "xs:string"),
        ("CellOrdinal", "CELL_ORDINAL", "xs:unsignedInt"),
    ]
    assert _cell_children(body) == {"Value", "FmtValue"}


def test_requested_cell_properties_parsing():
    from src.dax.mdx_execute import requested_cell_properties

    assert requested_cell_properties(_probe("[Measures].[x]")) == ["VALUE"]
    assert requested_cell_properties(
        "SELECT FROM [c] CELL PROPERTIES [FORMATTED_value], format, value, NOPE;"
    ) == ["VALUE", "FORMATTED_VALUE", "FORMAT_STRING"]
    assert requested_cell_properties("SELECT FROM [c]") == [
        "VALUE", "FORMATTED_VALUE", "CELL_ORDINAL",
    ]


@pytest.mark.asyncio
async def test_probe_response_echoes_the_session(monkeypatch):
    """MSOLAP expects the SessionId back on every response of a session."""
    body, _ = await _execute(
        _probe("[Measures].[base_amount]"), monkeypatch, session_id="sess-42",
    )
    root = ET.fromstring(body)
    sessions = [
        el for el in root.iter("{urn:schemas-microsoft-com:xml-analysis}Session")
    ]
    assert [el.get("SessionId") for el in sessions] == ["sess-42"]


@pytest.mark.asyncio
@pytest.mark.parametrize("data_type, first, second, other", [
    ("numeric(6,2)", 1.25, 2.5, 7.5), ("date", "2026-01-05", "2026-01-06", "2026-02-01"),
])
async def test_value_over_a_set_of_numbers_or_dates_is_answered(monkeypatch, data_type, first, second, other):
    """Bug-19512: Excel names a CUBESET XL_SD0 and reads the value at that name.
    Such a name is text, and the router refuses to compare it with a number."""
    router = FactRouter([
        {"price": key, "base_amount": amount} for key, amount in ((first, 10), (second, 20), (other, 400))
    ])

    async def query(*, sql, **kwargs):
        assert "XL_SD0" not in sql, sql
        return await router(sql=sql, **kwargs)

    install_modely(monkeypatch, query, measures=_MEASURES[:1], dimensions=[
        {"id": "d1", "name": "price", "source_column_id": "price", "data_type": data_type},
    ])
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", AsyncMock(return_value=[]))
    data = parse_dataset(await execute(
        f"WITH MEMBER [price].[price].[XL_SD0] AS "
        f"'AGGREGATE({{[price].[price].&[{first}],[price].[price].&[{second}]}})' "
        f"SELECT {{([Measures].[base_amount])}} ON 0 FROM [{CUBE}] "
        f"WHERE([price].[price].[XL_SD0]){_VALUE_TAIL}"
    ))
    assert data.fault is None, data.fault
    assert [float(value) for value in data.cells.values()] == [30.0]


def _regions(monkeypatch):
    """Facts by region; the router answers in the order Z, B, A, not as written."""
    router = FactRouter([
        {"region": name, "price": price, "code": "c", "base_amount": amount, "fee_amount": amount / 10}
        for name, price, amount in (("Z", 1.25, 10), ("B", 2.5, 20), ("A", 7.5, 400))
    ])

    async def query(*, sql, **kwargs):
        answer = await router(sql=sql, **kwargs)
        answer["rows"].sort(key=lambda row: str(row.get("region")), reverse=True)
        return answer

    install_modely(monkeypatch, query, measures=_MEASURES[:2], dimensions=[
        {"id": "d1", "name": "region", "source_column_id": "region", "data_type": "text"},
        {"id": "d2", "name": "price", "source_column_id": "price", "data_type": "numeric(6,2)"},
        {"id": "d3", "name": "code", "source_column_id": "code", "data_type": "text"},
    ])
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", AsyncMock(return_value=[]))


_BASE, _FEE = "[Measures].[base_amount]", "[Measures].[fee_amount]"


def _region(name):
    return f"[region].[region].[{name}]"


def _price(key):
    return f"[price].[price].&[{key}]"


@pytest.mark.asyncio
@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("points, expected", [
    ([(_region("A"), _BASE), (_region("Z"), _BASE), (_region("B"), _BASE)], [400, 10, 20]),
    # A complete grid of two members and two measures, and only a part of it.
    ([(_region("B"), _FEE), (_region("A"), _BASE), (_region("B"), _BASE), (_region("A"), _FEE)],
     [2, 400, 20, 40]),
    ([(_region("B"), _BASE), (_region("A"), _FEE)], [20, 40]),
    # The same cell asked twice, and members that have no rows for the request.
    ([(_region("B"), _BASE), (_region("A"), _BASE), (_region("B"), _BASE)], [20, 400, 20]),
    ([(_region("A"), _BASE), (_region("Gone"), _BASE), (_region("Z"), _BASE)], [400, None, 10]),
    # Pairs of two fields: not every price exists for every region.
    ([(_region("B"), _price("2.50"), _BASE), (_region("A"), _price("7.5"), _FEE)], [20, 40]),
    ([(_region("A"), _price("7.5"), _BASE), (_region("Z"), _price("2.5"), _BASE),
      (_region("B"), _price("2.5"), _BASE)], [400, None, 20]),
    ([(_region("A"), "[price].[price].[All]", _BASE), (_region("Z"), "[price].[price].[All]", _FEE)], [400, 1]),
])
async def test_each_cell_of_a_written_list_keeps_its_place(monkeypatch, points, expected, axis):
    """Bug-19515, Bug-19518: Excel reads several CUBEVALUE cells with one list
    of tuples and takes each answer from the position it wrote."""
    _regions(monkeypatch)
    written = "{" + ",".join(f"({','.join(point)})" for point in points) + "}"
    axes = f"{written} ON 0" if axis == 0 else f"{{[code].[code].[All]}} ON 0, {written} ON 1"
    data = parse_dataset(await execute(f"SELECT {axes} FROM [{CUBE}]{_VALUE_TAIL}"))
    assert data.fault is None, data.fault

    def own_name(uname):
        return uname[uname.rindex("[") + 1:-1].replace("2.50", "2.5")

    assert [
        [own_name(m["UName"]) if m["UName"].startswith("[Measures]")
         else m["Caption"].removesuffix(" price") for m in position]
        for position in data.axes[f"Axis{axis}"]
    ] == [[own_name(uname) for uname in point] for point in points]
    assert [None if value is None else float(value) for _, value in sorted(data.cells.items())] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("written", ["2.5", "2.50"])
async def test_a_number_member_in_a_filter_is_found_by_value(monkeypatch, written):
    """Bug-19492: Excel shows 2.50, and a user types that; the member is 2.5."""
    _regions(monkeypatch)
    data = parse_dataset(await execute(
        f"SELECT {{([Measures].[base_amount])}} ON 0 FROM [{CUBE}] "
        f"WHERE({{[price].[price].&[{written}]}}){_VALUE_TAIL}"
    ))
    assert data.fault is None, data.fault
    assert [float(value) for value in data.cells.values()] == [20.0]


@pytest.mark.asyncio
async def test_months_of_different_years_keep_their_places(monkeypatch):
    """Bug-19518: a member below the top level is found by its whole path. June
    2024 has no rows, and it is not June 2025."""
    install_modely(monkeypatch, FactRouter([
        {"business_date_calendar_year": year, "business_date_calendar_month": month,
         "base_amount": amount, "fee_amount": amount / 10}
        for year, month, amount in ((2024, 5, 10), (2025, 5, 20), (2025, 6, 400))
    ]))

    def month(year, number):
        return f"[Hierarchies].[business_date Calendar].[Month].&[{year}]&[{number}]"

    points = [(month(2025, 6), _BASE), (month(2024, 6), _BASE), (month(2024, 5), _FEE), (month(2025, 5), _BASE)]
    written = ",".join(f"({','.join(point)})" for point in points)
    data = parse_dataset(await execute(f"SELECT {{{written}}} ON 0 FROM [{CUBE}]{_VALUE_TAIL}"))
    assert data.fault is None, data.fault
    assert [parse_member_uname(position[0]["UName"])[3] for position in data.axes["Axis0"]] == [
        [2025, 6], [2024, 6], [2024, 5], [2025, 5],
    ]
    assert [None if value is None else float(value) for _, value in sorted(data.cells.items())] == [400, None, 1, 20]


def test_a_member_spelled_like_a_special_number_is_not_a_number():
    from decimal import Decimal

    from src.dax.member_uname import LegacyMemberIndex, UnresolvedMemberKeyPath

    index = LegacyMemberIndex()
    index.add("price", Decimal("2.5"), None)
    for spelling in ("sNaN", "NaN", "Infinity"):
        with pytest.raises(UnresolvedMemberKeyPath):
            index.resolve_key(spelling)
