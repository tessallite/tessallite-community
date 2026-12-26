"""Set F — Gateway XMLA/Excel conformance tests.

Covers:
- Bug-5430: Power BI / Tabular discovery rowsets (DISCOVER_CALC_DEPENDENCY,
  and persona filtering of $SYSTEM.TMSCHEMA_* DMV Execute). Their shape
  against the reference engine is in test_tabular_surface.py.
- Bug-5434: flat-dimension MEMBER_KEY vs MEMBER_CAPTION separation.
- Bug-5436b: XMLA response compression (gzip/deflate) and the <Cancel> command.
"""
from __future__ import annotations

import gzip
import re
import zlib

import pytest
from defusedxml import ElementTree as ET
from xml.etree.ElementTree import Element

from modely_excel_support import flat_member_name
from src.dax import xmla_server
from src.dax.mdschema import build_discover_response


def _set_bound_surface(
    monkeypatch, *, measures: set[str], dimensions: set[str] | None = None,
    expressions: dict[str, str] | None = None, hidden: set[str] | None = None,
):
    async def surface(*_args, **_kwargs):
        return {
            "measures": measures,
            "dimensions": dimensions or set(),
            "hierarchies": set(),
            "measure_expressions": expressions or {},
            "catalogue_hidden_measures": hidden or set(),
        }

    monkeypatch.setattr(xmla_server, "get_model_field_surface", surface)


@pytest.fixture(autouse=True)
def _tabular_table_name(monkeypatch):
    """The DMV tests here are about persona filtering; the table name a model
    gets in Power BI is covered in test_tabular_surface.py."""
    async def name(*_args, **_kwargs):
        return "mymodel"

    monkeypatch.setattr(xmla_server, "_tabular_table_name", name)


@pytest.fixture(autouse=True)
def _reset_accept_encoding():
    """The Accept-Encoding ContextVar is request-scoped in production (set at
    each HTTP entry point), but pytest runs every test in the same context, so
    a value set by one compression test would bleed into the next and gzip an
    unrelated response. Reset it to identity around every test."""
    token = xmla_server._accept_encoding.set("")
    try:
        yield
    finally:
        xmla_server._accept_encoding.reset(token)


def _execute_method(xml_body: str) -> Element:
    root = ET.fromstring(xml_body)
    method_el = xmla_server._find_method(root)
    assert method_el is not None
    return method_el


def _local(tag: str) -> str:
    """Strip any XML namespace prefix from an element tag."""
    return tag.rsplit("}", 1)[-1]


def _tmschema_measure_rows(root: Element) -> list[dict[str, str]]:
    """Parse a TMSCHEMA rowset SOAP response into a list of row dicts keyed by
    the (namespace-stripped) cell tag. Used by the Bug-5493 RBAC tests to assert
    per-measure Expression / IsHidden values rather than substring presence."""
    out: list[dict[str, str]] = []
    for el in root.iter():
        if _local(el.tag) != "row":
            continue
        row: dict[str, str] = {}
        for cell in list(el):
            row[_local(cell.tag)] = (cell.text or "")
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# Bug-5430 — Power BI / Tabular discovery rowsets
# ---------------------------------------------------------------------------

def test_calc_dependency_rowset_is_conformant_empty():
    """DISCOVER_CALC_DEPENDENCY returns a conformant empty rowset (no Tabular
    calculation dependency objects), not a fault."""
    xml = build_discover_response(
        request_type="DISCOVER_CALC_DEPENDENCY",
        catalog_name="mymodel",
        model_id="m1",
        measures=[],
        dimensions=[],
    )
    assert "<root" in xml
    assert xml.count("<row>") == 0
    # Schema still declares the dependency columns so strict clients parse it.
    assert "OBJECT_TYPE" in xml


def test_schema_rowsets_advertise_tabular_surfaces():
    """A discovering client must see the new Tabular rowsets advertised in
    DISCOVER_SCHEMA_ROWSETS so it knows the gateway dispatches them.

    MSOLAP validates the advertised schema-rowset metadata strictly; an empty
    SchemaGuid element violates the inline uuid pattern and makes Excel stop
    before it asks for DBSCHEMA_CATALOGS.
    """
    xml = build_discover_response(
        request_type="DISCOVER_SCHEMA_ROWSETS",
        catalog_name="",
        model_id="",
        measures=[],
        dimensions=[],
    )
    assert "DISCOVER_CSDL_METADATA" in xml
    assert "DISCOVER_CALC_DEPENDENCY" in xml
    uuid_pattern = re.compile(
        r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
        r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
    )
    for row_xml in re.findall(r"<row>(.*?)</row>", xml, flags=re.S):
        name = re.search(r"<SchemaName>(.*?)</SchemaName>", row_xml)
        guid = re.search(r"<SchemaGuid>(.*?)</SchemaGuid>", row_xml)
        assert name is not None
        assert guid is not None, f"{name.group(1)} missing SchemaGuid"
        assert uuid_pattern.match(guid.group(1)), (
            f"{name.group(1)} has invalid SchemaGuid {guid.group(1)!r}"
        )


def test_is_tmschema_dmv_detection():
    assert xmla_server._is_tmschema_dmv(
        "SELECT [Name] FROM $SYSTEM.TMSCHEMA_MEASURES"
    )
    assert xmla_server._is_tmschema_dmv(
        "select * from [$SYSTEM].[TMSCHEMA_TABLES]"
    )
    assert (
        xmla_server._tmschema_table_name(
            "SELECT * FROM $SYSTEM.TMSCHEMA_COLUMNS"
        )
        == "TMSCHEMA_COLUMNS"
    )
    # A normal MDX Execute is not a TMSCHEMA DMV.
    assert not xmla_server._is_tmschema_dmv(
        "SELECT {[Measures].[Sales]} ON 0 FROM [cube]"
    )
    assert not xmla_server._is_tmschema_dmv(None)
    # Bug-8721 / L27-CLASSIFIER-TOKEN-ERROR: tokenizer rejection is not a DMV match.
    for malformed in (
        "SELECT 'unterminated ON 0 FROM [cube]",
        "SELECT * FROM $SYSTEM.TMSCHEMA_MEASURES WHERE NAME = 'unterminated",
    ):
        assert not xmla_server._is_tmschema_dmv(malformed)
        assert xmla_server._tmschema_table_name(malformed) == ""


@pytest.mark.parametrize(
    "statement",
    [
        # Wave C #3: a missing structured parser now fails closed for EVERY
        # statement class — simple SELECT too — never a fallback interpretation.
        "SELECT {[Measures].[Sales]} ON 0 FROM [cube]",
        "DRILLTHROUGH SELECT {[Measures].[Sales]} ON 0 FROM [cube]",
        "WITH MEMBER [Measures].[X] AS '1' SELECT {[Measures].[X]} ON 0 FROM [cube]",
    ],
)
def test_parse_mdx_for_execute_fails_closed_when_parser_missing(
    monkeypatch, statement,
):
    def missing_parser(_statement):
        raise xmla_server.MDXParserUnavailableError("tree_sitter missing")

    monkeypatch.setattr(xmla_server, "parse_mdx_statement", missing_parser)

    with pytest.raises(ValueError, match="structured MDX parser"):
        xmla_server._parse_mdx_for_execute(statement)


@pytest.mark.asyncio
async def test_handle_execute_dispatches_tmschema_dmv(monkeypatch):
    """A $SYSTEM.TMSCHEMA_* Execute is answered from model metadata as a flat
    Rowset, not routed through MDX translation."""
    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        return "model-1", "project-1", None, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [{"name": "Sales", "expression": "SUM(x)"}]

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [{"name": "Region"}]

    async def fake_get_model_hierarchies(model_id, tenant_slug, jwt_token, project_id="", include_details=False, **kw):
        return []

    def _boom(*_a, **_k):
        raise AssertionError("TMSCHEMA DMV must not reach MDX translation")

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_get_model_hierarchies)
    monkeypatch.setattr(xmla_server, "_statement_to_sql", _boom)

    execute = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>SELECT [Name] FROM $SYSTEM.TMSCHEMA_MEASURES</Statement></Command>
      <Properties><PropertyList><Catalog>mymodel</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_execute(
        _execute_method(execute), tenant_slug="demo", jwt_token="token", session_id="sid-tm",
    )
    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "<soap11env:Fault>" not in body
    assert "<tns:ExecuteResponse>" in body
    assert "Sales" in body


@pytest.mark.asyncio
async def test_tmschema_dmv_persona_excludes_access_restricted_includes_hidden(monkeypatch):
    """Lane 15.2 deliberately replaces the old TMSCHEMA hidden exception:
    both access restriction and hidden-field mode now follow the router star
    bind, so only bound measures (and their DAX text) reach this DMV.
    """
    persona = {
        "id": "persona-1",
        "includes_hidden_columns": False,
        # Allow Sales AND the hidden measure — the hidden flag alone must not
        # remove the measure from the allow list.
        "included_measure_ids": ["m-sales", "m-hidden"],
    }

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        return "model-1", "project-1", persona, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [
            {"id": "m-sales", "name": "Sales", "expression": "SUM(amount)"},
            {"id": "m-secret", "name": "SecretMargin", "expression": "SUM(secret_margin)"},
            {"id": "m-hidden", "name": "HiddenCost", "expression": "SUM(cost)", "is_hidden": True},
        ]

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [{"id": "d-region", "name": "Region"}]

    async def fake_get_model_hierarchies(model_id, tenant_slug, jwt_token, project_id="", include_details=False, **kw):
        return []

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_get_model_hierarchies)
    _set_bound_surface(monkeypatch, measures={"m-sales"}, dimensions={"d-region"})

    execute = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>SELECT * FROM $SYSTEM.TMSCHEMA_MEASURES</Statement></Command>
      <Properties><PropertyList><Catalog>mymodel_restricted</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_execute(
        _execute_method(execute), tenant_slug="demo", jwt_token="token", session_id="sid-rbac",
    )
    body = response.body.decode("utf-8")
    root = ET.fromstring(body)
    rows = _tmschema_measure_rows(root)
    by_name = {r.get("Name"): r for r in rows}

    assert response.status_code == 200
    # ACCESS-restricted (non-allowed) measure: absent, no DAX leak.
    assert "SecretMargin" not in by_name
    assert "SecretMargin" not in body
    assert "secret_margin" not in body
    assert not by_name["Sales"].get("Expression")
    assert by_name["Sales"]["IsHidden"] == "false"
    # Lane 15.2: even an allow-listed hidden field is absent unless the
    # router star bind was asked to include hidden fields.
    assert "HiddenCost" not in by_name


@pytest.mark.asyncio
@pytest.mark.parametrize("can_read_formulas", [False, True])
async def test_tmschema_dmv_cls_restricted_column_measure_excluded(monkeypatch, can_read_formulas):
    """Bug-5493 — a measure bound to a persona/CLS restricted source column is an
    ACCESS restriction at column granularity: it must be excluded entirely so
    neither its name nor its DAX expression reaches the client, even when it sits
    inside the persona's measure allow list."""
    persona = {
        "id": "persona-2",
        "includes_hidden_columns": False,
        # Both measures are allow-listed; column-level CLS still removes the one
        # bound to the restricted column.
        "included_measure_ids": ["m-sales", "m-salary"],
        "restricted_column_ids": ["col-salary"] if can_read_formulas else None,
    }

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        return "model-1", "project-1", persona, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [
            {"id": "m-sales", "name": "Sales", "expression": "unscoped formula",
             "source_column_id": "col-amount"},
            {"id": "m-salary", "name": "AvgSalary", "expression": "AVG(salary)",
             "source_column_id": "col-salary"},
        ]

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [{"id": "d-region", "name": "Region", "source_column_id": "col-region"}]

    async def fake_get_model_hierarchies(model_id, tenant_slug, jwt_token, project_id="", include_details=False, **kw):
        return []

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_get_model_hierarchies)
    expression = 'measure("sales rate")'
    _set_bound_surface(
        monkeypatch, measures={"m-sales"}, dimensions={"d-region"},
        expressions={"m-sales": expression} if can_read_formulas else {}, hidden={"m-sales"},
    )

    execute = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>SELECT * FROM $SYSTEM.TMSCHEMA_MEASURES</Statement></Command>
      <Properties><PropertyList><Catalog>mymodel_cls</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_execute(
        _execute_method(execute), tenant_slug="demo", jwt_token="token", session_id="sid-cls",
    )
    body = response.body.decode("utf-8")
    root = ET.fromstring(body)
    by_name = {r.get("Name"): r for r in _tmschema_measure_rows(root)}

    assert response.status_code == 200
    # Both callers can see the admitted measure. The router controls formula disclosure.
    assert by_name["Sales"].get("Expression", "") == (expression if can_read_formulas else "")
    assert by_name["Sales"]["IsHidden"] == "true"
    assert "unscoped formula" not in body
    # CLS-restricted-column measure: gone entirely — name and DAX must not leak.
    assert "AvgSalary" not in by_name
    assert "AvgSalary" not in body
    assert "salary" not in body


@pytest.mark.asyncio
async def test_tmschema_dmv_cls_transitive_variant_and_uda_excluded(monkeypatch):
    """F-008-04 — the XMLA/Excel catalogue must hide objects that reach a
    restricted column TRANSITIVELY (a variant of a restricted base measure, a
    UDA-backed dimension whose UDA references a restricted column), matching the
    JDBC catalogue and the runtime serving gate. Before the fix these carried no
    direct source_column_id and were advertised in full over XMLA."""
    persona = {
        "id": "persona-tr",
        "includes_hidden_columns": False,
        "included_measure_ids": ["m-salary", "m-salary-ytd", "m-sales"],
        "included_dimension_ids": ["d-region", "d-band"],
        "restricted_column_ids": ["col-salary"],
    }

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        return "model-1", "project-1", persona, None

    async def fake_get_model_measures(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [
            {"id": "m-sales", "name": "Sales", "expression": "SUM(amount)",
             "source_column_id": "col-amount"},
            {"id": "m-salary", "name": "Salary", "expression": "SUM(salary)",
             "source_column_id": "col-salary"},
            # Variant of the restricted base — no direct source column.
            {"id": "m-salary-ytd", "name": "SalaryYTD", "expression": "",
             "source_column_id": None, "variant_of_measure_id": "m-salary"},
        ]

    async def fake_get_model_dimensions(model_id, tenant_slug, jwt_token, project_id="", **kw):
        return [
            {"id": "d-region", "name": "Region", "source_column_id": "col-region"},
            # UDA-backed dimension whose UDA references the restricted column.
            {"id": "d-band", "name": "SalaryBand", "source_column_id": None,
             "user_defined_attribute_id": "uda-band"},
        ]

    async def fake_get_model_hierarchies(model_id, tenant_slug, jwt_token, project_id="", include_details=False, **kw):
        return []

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_get_model_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_get_model_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_get_model_hierarchies)
    _set_bound_surface(monkeypatch, measures={"m-sales"}, dimensions={"d-region"})

    execute = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>SELECT * FROM $SYSTEM.TMSCHEMA_MEASURES</Statement></Command>
      <Properties><PropertyList><Catalog>mymodel_tr</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_execute(
        _execute_method(execute), tenant_slug="demo", jwt_token="token", session_id="sid-tr",
    )
    body = response.body.decode("utf-8")
    root = ET.fromstring(body)
    by_name = {r.get("Name"): r for r in _tmschema_measure_rows(root)}

    assert response.status_code == 200
    # Non-restricted measure stays.
    assert "Sales" in by_name
    # Direct restricted + its variant are both gone (transitive channel).
    assert "Salary" not in by_name
    assert "SalaryYTD" not in by_name
    assert "salary" not in body


def _member_rows(member_data):
    from src.dax.mdschema import _rows_members
    dims = [{"name": "Product", "levels": ["Product"]}]
    rows = _rows_members("cat", [], dims, {}, member_data)
    # Drop the synthetic (All) member (MEMBER_TYPE 2).
    return [r for r in rows if r.get("MEMBER_TYPE") != "2"]


def test_flat_dim_distinct_display_attribute_separates_key_and_caption():
    """A flat dim whose member data carries a distinct display caption emits
    MEMBER_KEY (the key) separate from MEMBER_CAPTION/MEMBER_NAME (the display)."""
    member_data = {
        "Product": {
            "levels": ["Product"],
            "members": [
                {"name": "P1", "key": "P1", "caption": "Widget",
                 "level": "Product", "ordinal": 0, "parent": ""},
            ],
        }
    }
    rows = _member_rows(member_data)
    assert len(rows) == 1
    r = rows[0]
    assert r["MEMBER_KEY"] == "P1"
    assert r["MEMBER_CAPTION"] == "Widget"
    assert r["MEMBER_NAME"] == "Widget"
    assert r["MEMBER_KEY"] != r["MEMBER_CAPTION"]
    # Member is still identified by its KEY in the unique name.
    assert r["MEMBER_UNIQUE_NAME"] == flat_member_name("[Dimensions].[Product]", "P1")


def test_flat_dim_without_display_attribute_is_unchanged():
    """When no display caption is present, key == caption == name (no regression)."""
    member_data = {
        "Product": {
            "levels": ["Product"],
            "members": [
                {"name": "P1", "key": "P1",
                 "level": "Product", "ordinal": 0, "parent": ""},
            ],
        }
    }
    r = _member_rows(member_data)[0]
    assert r["MEMBER_KEY"] == "P1"
    assert r["MEMBER_CAPTION"] == "P1"
    assert r["MEMBER_NAME"] == "P1"
    assert r["MEMBER_UNIQUE_NAME"] == flat_member_name("[Dimensions].[Product]", "P1")


# ---------------------------------------------------------------------------
# Bug-5436b — compression + Cancel
# ---------------------------------------------------------------------------

def _big_body() -> str:
    return (
        "<tns:DiscoverResponse>"
        + ("<row>payload</row>" * 200)
        + "</tns:DiscoverResponse>"
    )


def test_soap_response_gzip_when_client_accepts(monkeypatch):
    xmla_server._accept_encoding.set("gzip, deflate")
    resp = xmla_server._soap_response(_big_body(), session_id="sess-1")
    assert resp.headers.get("Content-Encoding") == "gzip"
    assert resp.headers.get("Vary") == "Accept-Encoding"
    decoded = gzip.decompress(resp.body).decode("utf-8")
    assert "DiscoverResponse" in decoded
    assert 'Session SessionId="sess-1"' in decoded
    # Content-Length matches the compressed body.
    assert resp.headers["Content-Length"] == str(len(resp.body))


def test_soap_response_deflate_when_only_deflate_offered():
    xmla_server._accept_encoding.set("deflate")
    resp = xmla_server._soap_response(_big_body())
    assert resp.headers.get("Content-Encoding") == "deflate"
    assert zlib.decompress(resp.body).decode("utf-8").startswith("<?xml")


def test_soap_response_identity_when_no_accept_encoding():
    xmla_server._accept_encoding.set("")
    resp = xmla_server._soap_response(_big_body())
    assert "Content-Encoding" not in resp.headers
    # Body is the plain UTF-8 envelope.
    assert resp.body.decode("utf-8").startswith("<?xml")


def test_soap_response_small_body_not_compressed():
    xmla_server._accept_encoding.set("gzip")
    resp = xmla_server._soap_response("<tns:X/>")
    assert "Content-Encoding" not in resp.headers


def test_is_cancel_command_detection():
    cancel = (
        '<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body>'
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command>'
        '<Cancel><ConnectionID>7</ConnectionID></Cancel>'
        '</Command></Execute></Body></Envelope>'
    )
    method = xmla_server._find_method(ET.fromstring(cancel))
    assert xmla_server._is_cancel_command(method)

    normal = (
        '<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/"><Body>'
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command>'
        '<Statement>SELECT 1</Statement>'
        '</Command></Execute></Body></Envelope>'
    )
    assert not xmla_server._is_cancel_command(
        xmla_server._find_method(ET.fromstring(normal))
    )


@pytest.mark.asyncio
async def test_handle_execute_cancel_returns_empty_success(monkeypatch):
    """A <Cancel> command is acknowledged with an empty-success ExecuteResponse
    and never reaches model resolution or MDX translation."""
    def _boom(*_a, **_k):
        raise AssertionError("Cancel must not resolve a model or translate MDX")

    monkeypatch.setattr(xmla_server, "_resolve_model_id", _boom)
    monkeypatch.setattr(xmla_server, "_statement_to_sql", _boom)

    cancel = """<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Cancel><ConnectionID>7</ConnectionID></Cancel></Command>
    </Execute>
  </soap:Body>
</soap:Envelope>"""

    response = await xmla_server._handle_execute(
        _execute_method(cancel), tenant_slug="demo", jwt_token="token", session_id="sid-c",
    )
    body = response.body.decode("utf-8")
    assert response.status_code == 200
    assert "<soap11env:Fault>" not in body
    assert "<tns:ExecuteResponse>" in body
    assert "xml-analysis:empty" in body
    assert 'Session SessionId="sid-c"' in body
