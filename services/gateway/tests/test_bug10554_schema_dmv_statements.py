"""Bug-10554 — Power BI Desktop's navigator reads the schema rowsets as statements.

Power BI Desktop's Analysis Services connector lists a model with Execute
statements such as::

    select [MEASURE_UNIQUE_NAME], ... from $system.mdschema_measures
    where [CUBE_NAME] = @CubeName and [MEASURE_IS_VISIBLE]

(the six statements below are copied from Microsoft.MashupEngine.dll). The
gateway sent them to the MDX parser, which refused them, so Desktop reported
"Unable to connect" after a successful sign-in.

Driven through the real ``_handle_execute`` and ``_handle_discover`` on the
modely test model: a statement returns the Discover rows of its rowset, with
its WHERE clause and column list applied.

Test escape: Power BI Desktop was rehearsed with its ADOMD client and DAX
only; the navigator's Power Query path was never run. Guard: this file.
Tier: T2.
"""
from __future__ import annotations

import zlib
from xml.sax.saxutils import escape

import pytest
from defusedxml import ElementTree as ET

from modely_excel_support import CATALOG, ROWSET, FactRouter, install_modely
from src.dax import xmla_server

_SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
_XMLA = "urn:schemas-microsoft-com:xml-analysis"
SID = "sid-pbi"

NAVIGATOR = {
    "MDSCHEMA_DIMENSIONS": "select [DIMENSION_UNIQUE_NAME], [DIMENSION_CAPTION] from $system.mdschema_dimensions where [CUBE_NAME] = @CubeName and [DIMENSION_UNIQUE_NAME] <> '[Measures]'",
    "MDSCHEMA_HIERARCHIES": "select [DIMENSION_UNIQUE_NAME], [HIERARCHY_UNIQUE_NAME], [HIERARCHY_CAPTION], [HIERARCHY_DISPLAY_FOLDER], [HIERARCHY_ORIGIN], [HIERARCHY_IS_VISIBLE] from $system.mdschema_hierarchies where [CUBE_NAME] = @CubeName and [DIMENSION_UNIQUE_NAME] <> '[Measures]'",
    "MDSCHEMA_KPIS": "select [KPI_NAME], [KPI_CAPTION], [MEASUREGROUP_NAME], [KPI_DISPLAY_FOLDER], [KPI_GOAL], [KPI_STATUS], [KPI_TREND], [KPI_VALUE] from $system.mdschema_kpis where [CUBE_NAME] = @CubeName",
    "MDSCHEMA_LEVELS": "select [DIMENSION_UNIQUE_NAME], [HIERARCHY_UNIQUE_NAME], [LEVEL_UNIQUE_NAME], [LEVEL_NUMBER], [LEVEL_CAPTION] from $system.mdschema_levels where [CUBE_NAME] = @CubeName and [LEVEL_NAME] <> '(All)' and [DIMENSION_UNIQUE_NAME] <> '[Measures]'",
    "MDSCHEMA_MEASUREGROUPS": "select [MEASUREGROUP_NAME], [MEASUREGROUP_CAPTION] from $system.mdschema_measuregroups where [CUBE_NAME] = @CubeName",
    "MDSCHEMA_MEASURES": "select [MEASURE_UNIQUE_NAME], [MEASURE_CAPTION], [DATA_TYPE], [MEASUREGROUP_NAME], [MEASURE_DISPLAY_FOLDER] from $system.mdschema_measures where [CUBE_NAME] = @CubeName and [MEASURE_IS_VISIBLE]",
}


@pytest.fixture
def modely(monkeypatch):
    install_modely(monkeypatch, FactRouter([{"country_code": "DE", "base_amount": 1.0}]))


async def _execute(statement: str, params: dict[str, str], *, accept_deflate: bool = False) -> str:
    parameters = "".join(
        f"<Parameter><Name>{name}</Name><Value>{escape(value)}</Value></Parameter>"
        for name, value in params.items()
    )
    envelope = ET.fromstring(
        f'''<soap:Envelope xmlns:soap="{_SOAP}"><soap:Body>
        <Execute xmlns="{_XMLA}">
          <Command><Statement>{escape(statement)}</Statement></Command>
          <Properties><PropertyList><Catalog>{CATALOG}</Catalog></PropertyList></Properties>
          <Parameters>{parameters}</Parameters>
        </Execute></soap:Body></soap:Envelope>'''
    )
    token = xmla_server._accept_encoding.set("deflate" if accept_deflate else "")
    try:
        response = await xmla_server._handle_execute(
            xmla_server._find_method(envelope), tenant_slug="acme-demo",
            jwt_token="token", session_id=SID,
        )
    finally:
        xmla_server._accept_encoding.reset(token)
    body = response.body
    if accept_deflate:
        assert response.headers.get("Content-Encoding") == "deflate", body
        body = zlib.decompress(body)
    return body.decode("utf-8")


def _rows(body: str) -> list[dict[str, str]]:
    assert "Fault" not in body, body
    tag = f"{{{ROWSET}}}"
    return [
        {cell.tag.replace(tag, ""): cell.text or "" for cell in row}
        for row in ET.fromstring(body).iter(f"{tag}row")
    ]


def _project(rows: list[dict[str, str]], statement: str) -> list[dict[str, str]]:
    columns = [part.strip(" []") for part in statement.split(" from ")[0][len("select "):].split(",")]
    return [{c: row[c] for c in columns if c in row} for row in rows]


async def _discover(rowset: str, restrictions: str = "") -> list[dict[str, str]]:
    """The same rowset as a plain Discover (no client-specific shaping)."""
    envelope = ET.fromstring(
        f'''<soap:Envelope xmlns:soap="{_SOAP}"><soap:Body>
        <Discover xmlns="{_XMLA}"><RequestType>{rowset}</RequestType>
          <Restrictions><RestrictionList>{restrictions}</RestrictionList></Restrictions>
          <Properties><PropertyList><Catalog>{CATALOG}</Catalog></PropertyList></Properties>
        </Discover></soap:Body></soap:Envelope>'''
    )
    response = await xmla_server._handle_discover(
        xmla_server._find_method(envelope), tenant_slug="acme-demo",
        jwt_token="token", endpoint_url="", session_id=SID,
    )
    return _rows(response.body.decode("utf-8"))


async def _cube() -> str:
    return (await _discover("MDSCHEMA_CUBES"))[0]["CUBE_NAME"]


@pytest.mark.asyncio
@pytest.mark.parametrize("rowset", sorted(NAVIGATOR))
async def test_each_navigator_statement_returns_its_discover_rows(modely, rowset):
    cube = await _cube()
    expected = await _discover(rowset, f"<CUBE_NAME>{cube}</CUBE_NAME>")
    expected = [
        row for row in expected
        if row.get("DIMENSION_UNIQUE_NAME") != "[Measures]"
        and row.get("LEVEL_NAME") != "(All)"
        and row.get("MEASURE_IS_VISIBLE", "true") == "true"
    ]

    rows = _rows(await _execute(
        NAVIGATOR[rowset], {"CubeName": cube}, accept_deflate=rowset == "MDSCHEMA_MEASURES",
    ))

    assert rows == _project(expected, NAVIGATOR[rowset])
    if rowset in ("MDSCHEMA_DIMENSIONS", "MDSCHEMA_LEVELS", "MDSCHEMA_MEASURES"):
        assert rows, f"modely has {rowset} rows"


@pytest.mark.asyncio
async def test_the_where_clause_and_parameter_decide_the_rows(modely):
    cube = await _cube()
    measures = _rows(await _execute(
        "select [MEASURE_NAME] from $system.mdschema_measures where [CUBE_NAME] = @CubeName",
        {"CubeName": cube},
    ))
    one = measures[0]["MEASURE_NAME"]

    by_name = (
        "SELECT [MEASURE_NAME] FROM [$System].[MDSCHEMA_MEASURES] "
        "WHERE [CUBE_NAME] = @CubeName AND ([MEASURE_NAME] = @Name)"
    )
    assert _rows(await _execute(by_name, {"CubeName": cube, "Name": one})) == [{"MEASURE_NAME": one}]
    # Names compare exactly, as a Discover restriction does.
    assert _rows(await _execute(by_name, {"CubeName": cube, "Name": one.upper()})) == []
    assert _rows(await _execute(
        "select [MEASURE_NAME] from $system.mdschema_measures where [CUBE_NAME] = @CubeName",
        {"CubeName": "no-such-cube"},
    )) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("statement, params, message", [
    ("select [MEASURE_NAME] from $system.mdschema_measures where [CUBE_NAME] = @CubeName", {},
     "parameter @CubeName"),
    ("select [NO_SUCH] from $system.mdschema_measures", {}, "no column"),
    ("select [MEASURE_NAME] from $system.mdschema_measures order by [MEASURE_NAME]", {},
     "only a column list and a WHERE clause"),
    ("select [MEASURE_NAME] from $system.mdschema_measures where [MEASURE_NAME] like 'a%'", {},
     "does not answer the condition"),
])
async def test_an_unsupported_statement_is_refused_with_its_reason(modely, statement, params, message):
    body = await _execute(statement, params)
    assert "Fault" in body and message in body


_ENGINE = "http://schemas.microsoft.com/analysisservices/2003/engine"


async def _discover_body(rowset: str, restrictions: str) -> str:
    envelope = ET.fromstring(
        f'''<soap:Envelope xmlns:soap="{_SOAP}"><soap:Body>
        <Discover xmlns="{_XMLA}"><RequestType>{rowset}</RequestType>
          <Restrictions><RestrictionList>{restrictions}</RestrictionList></Restrictions>
          <Properties><PropertyList><Catalog>{CATALOG}</Catalog></PropertyList></Properties>
        </Discover></soap:Body></soap:Envelope>'''
    )
    response = await xmla_server._handle_discover(
        xmla_server._find_method(envelope), tenant_slug="acme-demo",
        jwt_token="token", endpoint_url="", session_id=SID,
    )
    return response.body.decode("utf-8")


@pytest.mark.asyncio
async def test_live_connection_reads_the_server_description(modely):
    """Power BI's live connection reads the server object before the model.

    Analysis Services answers DISCOVER_XML_METADATA with ObjectExpansion
    ReferenceOnly with one row whose METADATA cell is the <Server> element.
    The gateway sent an empty rowset, and Power BI reported "Unable to connect".
    """
    body = await _discover_body(
        "DISCOVER_XML_METADATA", "<ObjectExpansion>ReferenceOnly</ObjectExpansion>",
    )
    assert "Fault" not in body, body
    rows = list(ET.fromstring(body).iter(f"{{{ROWSET}}}row"))
    assert len(rows) == 1
    server = rows[0].find(f"{{{ROWSET}}}METADATA").find(f"{{{_ENGINE}}}Server")
    assert server is not None, body
    version = (await _discover("DISCOVER_PROPERTIES", "<PropertyName>DBMSVersion</PropertyName>"))[0]["Value"]
    assert server.findtext(f"{{{_ENGINE}}}Version") == version
    assert server.findtext(f"{{{_ENGINE}}}Name")
    mode = next(el.text for el in server if el.tag.endswith("}ServerMode"))
    assert mode == "Tabular"


@pytest.mark.asyncio
@pytest.mark.parametrize("restrictions", [
    "<ObjectExpansion>ExpandFull</ObjectExpansion>",
    "<DatabaseID>demo</DatabaseID><ObjectExpansion>ReferenceOnly</ObjectExpansion>",
    "",
])
async def test_other_xml_metadata_requests_are_refused_with_the_reason(modely, restrictions):
    body = await _discover_body("DISCOVER_XML_METADATA", restrictions)
    assert "Fault" in body and "ObjectExpansion ReferenceOnly" in body


# Taken from the Analysis Services engine shipped with Power BI Desktop
# (17.0.61.24): DISCOVER_SCHEMA_ROWSETS GUID and restriction names in order.
_ENGINE_ROWSETS = {
    "DISCOVER_CSDL_METADATA": (
        "87B86062-21C3-460F-B4F8-5BE98394F13B",
        ["CATALOG_NAME", "PERSPECTIVE_NAME", "VERSION", "IGNORE_TRANSLATIONS", "PRINT_ALL_TRANSLATIONS"],
    ),
    "DISCOVER_CALC_DEPENDENCY": (
        "A07CCD46-8148-11D0-87BB-00C04FC33942",
        ["DATABASE_NAME", "OBJECT_TYPE", "QUERY", "KIND", "OBJECT_CATEGORY"],
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("rowset", sorted(_ENGINE_ROWSETS))
async def test_tabular_rowsets_are_advertised_as_the_engine_does(modely, rowset):
    """Power BI finds the model-description rowset by its GUID.

    The gateway advertised DISCOVER_CSDL_METADATA under an invented GUID, so
    Power BI concluded the server cannot describe a model: "Cannot load model".
    """
    body = await _discover_body("DISCOVER_SCHEMA_ROWSETS", f"<SchemaName>{rowset}</SchemaName>")
    assert "Fault" not in body, body
    row = next(ET.fromstring(body).iter(f"{{{ROWSET}}}row"))
    guid, names = _ENGINE_ROWSETS[rowset]
    assert row.findtext(f"{{{ROWSET}}}SchemaGuid").upper() == guid
    assert [r.findtext(f"{{{ROWSET}}}Name") for r in row.iter(f"{{{ROWSET}}}Restrictions")] == names
    assert row.findtext(f"{{{ROWSET}}}RestrictionsMask") == str((1 << len(names)) - 1)
