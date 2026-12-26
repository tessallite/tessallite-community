"""Power BI tabular surface against the reference engine (Bug-10554, lane P2+P3).

``fixtures/tabular_reference`` holds answers of the Analysis Services engine
shipped with Power BI Desktop for a small reference model (capture scripts and
model in ``work/issue-group-28-evidence/p2p3-reference/``). These tests hold
the gateway's model description, TMSCHEMA rowsets and DAX answers to the same
layout: column lists and types, element and field names, annotation structure.

Test escape: the earlier Tabular rowsets (Bug-5430) were asserted only for
being well formed, so a single all-text table with no hierarchies passed.
Guard: this module. Tier: T2.
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from base64 import b64decode
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.dax import xmla_server
from src.dax.mdschema import build_discover_response
from src.dax.tabular_csdl import csdl_document
from src.dax.tabular_model import (
    CONFIG, build_tabular_model, dax_cell, dax_rowset, tmschema_rowset, xml_name,
)
from src.router_client import dimensions_from_field_surface

REF = Path(__file__).parent / "fixtures" / "tabular_reference"
_XSD = "{http://www.w3.org/2001/XMLSchema}"
_ROWSET = "{urn:schemas-microsoft-com:xml-analysis:rowset}"
_EDM = "{http://schemas.microsoft.com/ado/2008/09/edm}"
_BI = "{http://schemas.microsoft.com/sqlbi/2010/10/edm/extensions}"
_SQL_FIELD = "{urn:schemas-microsoft-com:xml-sql}field"

_DIMENSIONS = [
    {"id": "d1", "name": "Region", "display_name": "Sales Region", "data_type": "varchar(40)",
     "description": "Where the order was placed", "display_folder": "Geography",
     "source_column_id": "c1"},
    {"id": "d2", "name": "order_date", "display_name": "Order Date", "data_type": "date",
     "source_column_id": "c2"},
    {"id": "d3", "name": "year", "display_name": "Year", "data_type": "integer",
     "source_column_id": "c3"},
    {"id": "d4", "name": "is_shipped", "data_type": "boolean", "source_column_id": "c4"},
    {"id": "d5", "name": "rate", "data_type": "double precision", "is_invalid": True,
     "source_column_id": "c5"},
]
_HIERARCHIES = [{
    "id": "h1", "name": "Calendar", "levels": [
        {"name": "Year", "ordinal": 0, "key_attribute": {"source": "physical_column", "id": "c3"}},
        {"name": "Month", "ordinal": 1, "data_type": "varchar"},
    ],
}]
_MEASURES = [
    {"id": "m1", "name": "Revenue", "default_agg": "sum", "format": "currency",
     "description": "Net sales", "expression": "amount"},
    {"id": "m2", "name": "Orders", "default_agg": "count", "display_folder": "Volume"},
]


def _model(table_name: str = "Sales Model"):
    return build_tabular_model(table_name, _MEASURES, _DIMENSIONS, _HIERARCHIES)


def _root(xml_text: str) -> ET.Element:
    """The rowset ``root`` element, inside a SOAP envelope or ``<return>`` or bare."""
    root = ET.fromstring(xml_text.lstrip("﻿"))
    return next(root.iter(f"{_ROWSET}root"), root)


def _schema(xml_text: str) -> list[tuple[str, str, str]]:
    """``(element name, sql:field, type without prefix)`` of a rowset's columns."""
    row_type = next(
        t for t in _root(xml_text).iter(f"{_XSD}complexType") if t.get("name") == "row"
    )
    return [
        (e.get("name"), e.get(_SQL_FIELD), e.get("type").split(":")[-1])
        for e in row_type.iter(f"{_XSD}element")
    ]


def _rows(xml_text: str) -> list[dict[str, str]]:
    return [
        {cell.tag.replace(_ROWSET, ""): cell.text or "" for cell in row}
        for row in _root(xml_text).findall(f"{_ROWSET}row")
    ]


def _reference(name: str) -> str:
    return (REF / name).read_text(encoding="utf-8-sig")


@pytest.mark.parametrize("table", [
    "TMSCHEMA_MODEL", "TMSCHEMA_TABLES", "TMSCHEMA_COLUMNS", "TMSCHEMA_MEASURES",
    "TMSCHEMA_HIERARCHIES", "TMSCHEMA_LEVELS", "TMSCHEMA_PARTITIONS",
    "TMSCHEMA_RELATIONSHIPS", "TMSCHEMA_PERSPECTIVES", "TMSCHEMA_ROLES",
])
def test_tmschema_columns_are_the_reference_columns(table):
    expected = [(n, t) for n, _f, t in _schema(_reference(f"tm_{table[9:].lower()}.xml"))]
    col_defs, rows = tmschema_rowset(_model(), table)
    assert [(c["name"], c["type"]) for c in col_defs] == expected
    names = {n for n, _t in expected}
    assert all(set(row) <= names for row in rows)


@pytest.mark.parametrize("value", [2 ** 63, -(2 ** 63) - 1, 1.5, "not a number"])
def test_int64_cells_refuse_values_outside_the_declared_wire_type(value):
    """G28R-02 / Bug-12913: integer arithmetic cannot emit an invalid long."""
    with pytest.raises(ValueError, match="Int64"):
        dax_cell(value, "int64")


def test_tmschema_describes_one_typed_table_with_its_hierarchy():
    model = _model()

    def rows(table):
        return tmschema_rowset(model, table)[1]

    (table,) = rows("TMSCHEMA_TABLES")
    assert table["Name"] == "Sales Model"
    columns = {c["ExplicitName"]: c for c in rows("TMSCHEMA_COLUMNS")}
    assert {c["TableID"] for c in columns.values()} == {table["ID"]}
    # TOM DataType: String 2, Int64 6, Double 8, DateTime 9, Boolean 11.
    assert {n: columns[n]["ExplicitDataType"] for n in (
        "Region", "order_date", "year", "is_shipped", "rate")} == {
        "Region": "2", "order_date": "9", "year": "6", "is_shipped": "11", "rate": "8"}
    assert columns["rate"]["IsHidden"] == "true"  # an invalid field is hidden
    assert columns["Region"]["DisplayFolder"] == "Geography"
    assert all(c["SummarizeBy"] == "2" for c in columns.values())  # never summed
    row_number = columns[CONFIG["row_number_column"]]
    assert (row_number["Type"], row_number["IsKey"], row_number["IsHidden"]) == ("3", "true", "true")

    measures = {m["Name"]: m for m in rows("TMSCHEMA_MEASURES")}
    assert (measures["Revenue"]["DataType"], measures["Orders"]["DataType"]) == ("8", "6")
    assert measures["Revenue"]["FormatString"]
    assert measures["Orders"]["DisplayFolder"] == "Volume"

    (hierarchy,) = rows("TMSCHEMA_HIERARCHIES")
    levels = rows("TMSCHEMA_LEVELS")
    by_id = {c["ID"]: c for c in columns.values()}
    assert [(lv["Name"], by_id[lv["ColumnID"]]["ExplicitName"]) for lv in levels] == [
        ("Year", "year"), ("Month", "Month")]
    assert {lv["HierarchyID"] for lv in levels} == {hierarchy["ID"]}
    assert by_id[levels[1]["ColumnID"]]["IsHidden"] == "true"  # virtual level column

    assert rows("TMSCHEMA_RELATIONSHIPS") == []  # joins stay in Tessallite
    assert rows("TMSCHEMA_MODEL")[0]["DiscourageImplicitMeasures"] == "true"


def test_csdl_has_the_reference_structure():
    ours = ET.fromstring(csdl_document(_model()))
    ref = ET.fromstring(_reference("csdl.pretty.xml"))
    assert ours.tag == ref.tag == f"{_EDM}Schema"
    assert ours.get(f"{_BI}Version") == ref.get(f"{_BI}Version") == "2.0"

    def capabilities(root):
        caps = root.find(f"{_EDM}EntityContainer/{_BI}EntityContainer/{_BI}ModelCapabilities")
        return [e.tag for e in caps.iter()]

    assert capabilities(ours) == capabilities(ref)

    (entity,) = ours.findall(f"{_EDM}EntityType")
    (entity_set,) = ours.findall(f"{_EDM}EntityContainer/{_EDM}EntitySet")
    assert entity_set.get("EntityType") == f"{CONFIG['csdl_namespace']}.{entity.get('Name')}"
    assert entity_set.find(f"{_BI}EntitySet").get("Caption") == "Sales Model"
    props = {p.get("Name"): p for p in entity.findall(f"{_EDM}Property")}
    assert all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) for name in props)
    key = entity.find(f"{_EDM}Key/{_EDM}PropertyRef").get("Name")
    assert props[key].find(f"{_BI}Property").get("Contents") == "RowNumber"

    region = props["Region"]
    assert region.get("Type") == "String" and region.get("MaxLength") == "Max"
    assert region.find(f"{_BI}Property").get("Caption") == "Sales Region"
    assert region.find(f"{_EDM}Documentation/{_EDM}Summary").text == "Where the order was placed"
    assert props["order_date"].get("Type") == "DateTime"
    assert props["year"].find(f"{_BI}Property").get("DefaultAggregateFunction") == "None"
    revenue = props["Revenue"].find(f"{_BI}Measure")
    assert props["Revenue"].get("Type") == "Double" and revenue.get("FormatString")
    assert props["Orders"].get("Type") == "Int64"

    annotations = entity.find(f"{_BI}EntityType")
    (hierarchy,) = annotations.findall(f"{_BI}Hierarchy")
    sources = [lv.find(f"{_BI}Source/{_BI}PropertyRef").get("Name")
               for lv in hierarchy.findall(f"{_BI}Level")]
    assert sources[0] == "year" and all(s in props for s in sources)
    folders = {f.get("Name"): [r.get("Name") for r in f] for f in annotations.iter(f"{_BI}DisplayFolder")}
    assert folders == {"Geography": ["Region"], "Volume": ["Orders"]}


def test_csdl_advertises_what_power_bi_needs_for_summarizecolumns():
    """Power BI Desktop writes its SUMMARIZECOLUMNS query form only when all
    five are on (BatchQueryModelChecker.CheckDaxQueryBatchingSupport); with any
    off it falls back to GENERATE/ADDCOLUMNS (owner answer 15, Bug-10554)."""
    caps = ET.fromstring(csdl_document(_model())).find(
        f"{_EDM}EntityContainer/{_BI}EntityContainer/{_BI}ModelCapabilities")
    flags = {e.tag.removeprefix(_BI): e.text for e in caps.iter()}
    for name in ("QueryBatching", "Variables", "LeftOuterJoin", "SubstituteWithIndex", "SummarizeColumns"):
        assert flags[name] == "1", name


def test_csdl_identifiers_keep_the_dax_name_as_reference_name():
    model = build_tabular_model("Sales Model", [{"name": "Sales Model", "default_agg": "sum"}],
                                [{"name": "Sales Region", "data_type": "text"}],
                                [{"name": "Fiscal 4-4", "levels": [
                                    {"name": "Fiscal Year", "ordinal": 0, "data_type": "integer"}]}])
    # As the reference engine writes a level whose name is no identifier.
    level = ET.fromstring(csdl_document(model)).find(f".//{_BI}Hierarchy/{_BI}Level")
    assert level.attrib == {"Name": "Fiscal_Year", "Caption": "Fiscal Year", "ReferenceName": "Fiscal Year"}
    entity = ET.fromstring(csdl_document(model)).find(f"{_EDM}EntityType")
    props = {p.get("Name"): p for p in entity.findall(f"{_EDM}Property")}
    assert props["Sales_Region"].find(f"{_BI}Property").get("ReferenceName") == "Sales Region"
    # A measure named like the table still gets an identifier of its own.
    measure = next(p for p in props.values() if p.find(f"{_BI}Measure") is not None)
    assert measure.get("Name") != entity.get("Name")
    assert measure.find(f"{_BI}Measure").get("ReferenceName") == "Sales Model"


def test_a_conformed_dimension_named_like_the_models_own_field_is_one_column():
    """Power BI refuses to open a model with two columns of one name."""
    own = {"id": "d1", "name": "channel_code", "display_name": "channel code", "data_type": "text", "is_hidden": True}
    model = build_tabular_model("m", [], dimensions_from_field_surface([own], {
        "dimensions": {"d1"},
        "grouping": {"conformed_dimensions": [{"id": "c1", "name": "channel_code", "data_type": "text"}]},
    }))
    column, = (c for c in model.columns if not c.row_number)
    assert (column.reference_name, column.caption, column.hidden) == ("channel_code", "channel code", False)


def test_csdl_is_escaped_text_in_the_metadata_column():
    doc = csdl_document(_model())
    xml = build_discover_response(
        request_type="DISCOVER_CSDL_METADATA", catalog_name="c", model_id="m",
        measures=[], dimensions=[], csdl_metadata=doc,
    )
    assert _schema(xml) == [("METADATA", "METADATA", "string")]
    (row,) = _rows(xml)
    assert row["METADATA"] == doc
    assert html.unescape(_schema(_reference("info_csdl.xml"))[0][1]) == "[METADATA]"


@pytest.mark.parametrize("declaration,value,edm,tom,xsd,wire", [
    ("INT64", 9007199254740993, "Int64", "6", "long", "9007199254740993"),
    ("UINT64", 2**63 - 1, "Int64", "6", "long", str(2**63 - 1)),
    ("NUMBER(38,0)", "12345678901234567", "Int64", "6", "long", "12345678901234567"),
    ("BIGNUMERIC", "12.25", "Double", "8", "double", "12.25"),
    ("FLOAT64", 0.25, "Double", "8", "double", "0.25"),
    ("money", "12.34", "Double", "8", "double", "12.34"),
    ("numeric(10,-2)", "1200", "Int64", "6", "long", "1200"),
    ("DECIMAL(17, -2)", "900719925474099300", "Int64", "6", "long", "900719925474099300"),
    ("numeric(10,2)", "12.25", "Double", "8", "double", "12.25"),
    ("decimal(18)", "123456789012345678", "Int64", "6", "long", "123456789012345678"),
    ("TIMESTAMP_NTZ(9)", "2026-10-08T01:30:00.123456789", "DateTime", "9", "dateTime",
     "2026-10-08T01:30:00.123456789"),
    ("TIMESTAMP_TZ(9)", "2026-10-08T01:30:00+01:00", "DateTime", "9", "dateTime", "2026-10-08T01:30:00"),
    ("datetime2(7)", "2026-10-08T01:30:00", "DateTime", "9", "dateTime", "2026-10-08T01:30:00"),
    ("time(7)", "01:30:00.125", "DateTime", "9", "dateTime", "1899-12-30T01:30:00.125000"),
    ("bit", True, "Boolean", "11", "boolean", "true"),
    ("bit(3)", "101", "String", "2", "string", "101"),
    ("ARRAY<INT64>", "[1,2]", "String", "2", "string", "[1,2]"),
])
def test_tabular_metadata_and_cells_agree_on_native_types(declaration, value, edm, tom, xsd, wire):
    """Cover native metadata and cell parity for Bug-13697 and Bug-17735."""
    model = build_tabular_model("Sales", [], [{"name": "native", "data_type": declaration}], [])
    csdl = ET.fromstring(csdl_document(model))
    prop = csdl.find(f".//{_EDM}Property[@Name='native']")
    assert prop.get("Type") == edm
    dim = next(row for row in tmschema_rowset(model, "TMSCHEMA_COLUMNS")[1]
               if row["ExplicitName"] == "native")
    assert dim["ExplicitDataType"] == tom
    field = "Sales[native]"
    answer = dax_rowset([(field, model.column("native").type)], [{field: value}])
    assert _schema(answer) == [(xml_name(field), field, xsd)]
    assert _rows(answer) == [{xml_name(field): wire}]


def test_dax_answer_has_the_reference_layout():
    ours = dax_rowset(
        [("Sales Model[Sales Region]", "string"), ("[Revenue]", "double")],
        [{"Sales Model[Sales Region]": "East", "[Revenue]": 1.5},
         {"Sales Model[Sales Region]": "West", "[Revenue]": 2}],
    )
    reference = _reference("dax_space.xml")
    assert _schema(ours) == _schema(reference)
    assert [list(r) for r in _rows(ours)] == [list(r) for r in _rows(reference)]
    assert [(r["Sales_x0020_Model_x005B_Sales_x0020_Region_x005D_"],
             float(r["_x005B_Revenue_x005D_"])) for r in _rows(ours)] == [("East", 1.5), ("West", 2.0)]


def test_dax_answer_omits_blank_cells_and_keeps_the_schema_when_empty():
    cols = [("Sales Model[Region]", "string"), ("[Revenue]", "double"),
            ("Sales Model[order_date]", "datetime"), ("[Ratio]", "double")]
    ours = dax_rowset(cols, [{"Sales Model[Region]": "East", "[Revenue]": None,
                              "Sales Model[order_date]": "2024-01-15", "[Ratio]": float("inf")}])
    assert _rows(ours) == [{
        "Sales_x0020_Model_x005B_Region_x005D_": "East",
        "Sales_x0020_Model_x005B_order_date_x005D_": "2024-01-15T00:00:00",
        "_x005B_Ratio_x005D_": "INF",
    }]
    empty = dax_rowset(cols, [])
    assert _rows(empty) == [] and len(_schema(empty)) == 4
    assert _rows(_reference("dax_empty.xml")) == [] and _schema(_reference("dax_empty.xml"))


@pytest.mark.parametrize("fixture", ["dax_space.xml", "dax_summarize.xml", "dax_row.xml", "dax_empty.xml"])
def test_element_names_are_encoded_as_analysis_services_encodes_them(fixture):
    for name, field, _type in _schema(_reference(fixture)):
        assert xml_name(field) == name


def test_dax_rowset_uses_xml_name_characters_and_distinguishes_literal_escapes():
    """Cover XmlConvert name and literal escape parity for Bug-14174."""
    fields = {
        "tax_xref": "tax_xref",
        "aA_b": "aA_b",
        "a_x0041_b": "a_x005F_x0041_b",
        "a_X0041_b": "a_x005F_X0041_b",
        "a_x0001F600_b": "a_x005F_x0001F600_b",
        "a😀b": "a_x0001F600_b",
        "a²": "a_x00B2_",
        "á": "á",
        "́a": "_x0301_a",
        "a·b": "a·b",
    }
    values = {field: str(index) for index, field in enumerate(fields)}
    answer = dax_rowset([(field, "string") for field in fields], [values])
    assert [(field, name) for name, field, _type in _schema(answer)] == list(fields.items())
    assert _rows(answer) == [{name: values[field] for field, name in fields.items()}]


def _dax_execute(statement: str):
    return ET.fromstring(
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
        f"{statement}</Statement></Command><Properties><PropertyList>"
        "<Catalog>demo</Catalog></PropertyList></Properties></Execute>"
    )


def _wire_execute(monkeypatch, result):
    monkeypatch.setattr(xmla_server, "_resolve_model_id", AsyncMock(
        return_value=("model-1", "project-1", {"id": "persona-1"}, None)))
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", AsyncMock(return_value="demo"))
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(
        return_value=([dict(m) for m in _MEASURES], [dict(d) for d in _DIMENSIONS], [])))
    monkeypatch.setattr(xmla_server, "get_model_field_surface", AsyncMock(return_value={
        "measures": {"m1", "m2"}, "dimensions": {"d1", "d2", "d3", "d4", "d5"},
        "hierarchies": set()}))
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", AsyncMock(
        return_value=[{"id": "model-1", "display_name": "Sales Model", "slug": "demo"}]))
    execute = AsyncMock(return_value=result)
    monkeypatch.setattr(xmla_server, "execute_query", execute)
    return execute


@pytest.mark.asyncio
async def test_dax_evaluate_is_answered_with_a_governed_tabular_rowset(monkeypatch):
    execute = _wire_execute(monkeypatch, {
        "columns": ["Region", "Revenue"], "row_count": 2, "truncated": False,
        "rows": [{"Region": "East", "__b0": 10.5}, {"Region": "West", "__b0": None}]})
    response = await xmla_server._handle_execute(
        _dax_execute("EVALUATE SUMMARIZECOLUMNS('Sales Model'[Region], \"Revenue\", [Revenue])"),
        tenant_slug="demo", jwt_token="jwt", session_id="s1")
    assert response.status_code == 200
    body = response.body.decode()
    assert "mddataset" not in body
    assert [(f, t) for _n, f, t in _schema(body)] == [
        ("Sales Model[Region]", "string"), ("[Revenue]", "double")]
    # A row whose measures are all blank is not returned (Analysis Services).
    assert _rows(body) == [
        {"Sales_x0020_Model_x005B_Region_x005D_": "East", "_x005B_Revenue_x005D_": "10.5"}]
    execute.assert_awaited_once()
    assert execute.await_args.kwargs["sql"] == (
        'SELECT "Region", SUM("Revenue") AS "__b0" FROM "demo" GROUP BY "Region"')
    assert execute.await_args.kwargs["persona_id"] == "persona-1"
    assert execute.await_args.kwargs["model_id"] == "model-1"


@pytest.mark.parametrize(("query", "value_type", "value"), [
    ('ROW("Result", [Revenue] - [Orders])', "decimal", "-0.0001"),
    ('ROW("Result", [Revenue] + BLANK())', "decimal", "900719925474099.1234"),
    ('ROW("Result", ([Orders] - [Revenue]) * 2)', "decimal", "0.0002"),
    ('ROW("Result", 0.5 * ([Orders] - [Revenue]))', "decimal", "0.0001"),
    ('ROW("Result", ([Revenue] - [Orders]) / 2)', "decimal", "-0.0001"),
    ('ROW("Result", 2 / ([Orders] - [Revenue]))', "double", "20000"),
    ('ROW("Result", SUMX(VALUES(\'Sales Model\'[Region]), [Revenue]))', "decimal", "900719925474099.1235"),
    ('GROUPBY(SUMMARIZECOLUMNS("a", [Revenue], "b", [Orders]), '
     '"Result", SUMX(CURRENTGROUP(), [a] - [b]))', "decimal", "-0.0001"),
    ('ROW("Result", COALESCE(BLANK(), [Revenue], [Orders]))', "decimal", "900719925474099.1234"),
    ('ROW("Result", COALESCE([Revenue], 0))', "decimal", "900719925474099.1234"),
    ('ROW("Result", SUM(\'Sales Model\'[Revenue]))', "decimal", "900719925474099.1234"),
    ('ROW("Result", AVERAGE(\'Sales Model\'[Revenue]))', "double", "900719925474099.1"),
    ('ROW("Result", [Choice])', "double", "900719925474099.1"),
    ('ROW("Result", IF(TRUE(), [Revenue], 0.25))', "double", "900719925474099.1"),
    ('ROW("Result", SWITCH(1, 1, [Revenue], 0.25))', "double", "900719925474099.1"),
    ('SELECTCOLUMNS(SUMMARIZECOLUMNS("Money", [Revenue]), '
     '"Result", IF(TRUE(), [Money], 0.25))', "double", "900719925474099.1"),
])
async def test_dax_currency_calculations_in_execute(monkeypatch, query, value_type, value):
    """Bug-16816 and Bug-16817: XMLA advertises and returns the computed type."""
    from sqlglot import exp, parse_one

    execute = _wire_execute(monkeypatch, {})
    measures = [
        dict(measure, default_agg="sum", source_column_data_type="money")
        for measure in _MEASURES
    ]
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(
        return_value=(measures, _DIMENSIONS, [])))

    async def governed_result(*, sql, **_):
        fields = parse_one(sql, read="postgres").expressions
        values = {"Revenue": "900719925474099.1234", "Orders": "900719925474099.1235"}
        if any(field.name == "Region" for field in fields):
            return {"rows": [
                {field.alias_or_name: region if field.name == "Region" or
                 any(c.name == "Region" for c in field.find_all(exp.Column)) else amount
                 for field in fields}
                for region, amount in (("East", values["Revenue"]), ("West", "0.0001"))
            ]}
        return {"rows": [{field.alias: values[next(field.find_all(exp.Column)).name]
                          for field in fields}]}

    execute.side_effect = governed_result
    response = await xmla_server._handle_execute(
        _dax_execute("DEFINE MEASURE 'Sales Model'[Choice] = COALESCE([Revenue], 0.25) "
                     f"EVALUATE {query}"),
        tenant_slug="demo", jwt_token="jwt", session_id="s1",
    )
    body = response.body.decode()
    assert ET.fromstring(body).find(".//{*}Fault") is None, body
    assert _schema(body) == [(xml_name("[Result]"), "[Result]", value_type)]
    assert _rows(body) == [{xml_name("[Result]"): value}]


@pytest.mark.asyncio
@pytest.mark.parametrize(("expression", "variant_name", "variant_kind"), [
    ("CALCULATE([Revenue], SAMEPERIODLASTYEAR('Sales Model'[order_date]))", "Prior Revenue", "prior_year"),
    ("CALCULATE([Period Value], DATEADD('Sales Model'[order_date], -1, YEAR))", "Prior Revenue", "prior_year"),
    ("TOTALYTD(COALESCE([Revenue], 0), 'Sales Model'[order_date])", "YTD Revenue", "ytd"),
    ("[Prior Revenue]", "Prior Revenue", "prior_year"),
    ("[Annual Growth]", "Annual Growth", "yoy_growth"),
])
async def test_dax_currency_periods_cancel_exactly_in_execute(monkeypatch, expression, variant_name, variant_kind):
    from sqlglot import exp, parse_one

    base = dict(_MEASURES[0], source_column_data_type="money")
    measures = [base, dict(
        base, id="m2", name=variant_name, measure_type="variant", variant_of_measure_id="m1",
        variant_kind=variant_kind, date_dimension_column_id="c2",
    )]
    execute = _wire_execute(monkeypatch, {})
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(
        return_value=(measures, _DIMENSIONS, [])))
    requested = set()

    async def governed_result(*, sql, persona_id, **_):
        assert persona_id == "persona-1"
        fields = parse_one(sql, read="postgres").expressions
        row = {}
        for field in fields:
            name = next(field.find_all(exp.Column)).name
            requested.add(name)
            row[field.alias] = "900719925474099.1234"
        return {"rows": [row]}

    execute.side_effect = governed_result
    response = await xmla_server._handle_execute(
        _dax_execute("DEFINE MEASURE 'Sales Model'[Period Value] = VAR v = [Revenue] RETURN v + BLANK() "
                     f'EVALUATE ROW("Result", {expression} - [Revenue])'),
        tenant_slug="demo", jwt_token="jwt", session_id="s1",
    )
    body = response.body.decode()
    assert ET.fromstring(body).find(".//{*}Fault") is None, body
    wire = xml_name("[Result]")
    assert _schema(body) == [(wire, "[Result]", "decimal")]
    assert _rows(body) == [{wire: "0.0000"}]
    assert requested == {"Revenue", variant_name}


@pytest.mark.asyncio
async def test_dax_monetary_aggregates_follow_the_executed_operation(monkeypatch):
    from sqlglot import exp, parse_one

    execute = _wire_execute(monkeypatch, {})
    measure = dict(_MEASURES[0], default_agg="avg", source_column_data_type="money")
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(
        return_value=([measure], _DIMENSIONS, [])))

    async def governed_result(*, sql, **_):
        amounts = {exp.Sum: "900719925474099.1234", exp.Avg: "900719925474099.1234",
                   exp.Min: "0.0001", exp.Max: "900719925474099.1233", exp.Count: 2}
        fields = parse_one(sql, read="postgres").expressions
        return {"rows": [{field.alias: amounts[type(field.this)] for field in fields}]}

    execute.side_effect = governed_result
    response = await xmla_server._handle_execute(
        _dax_execute('EVALUATE ROW("Net", SUM([Revenue]) - MAX([Revenue]), '
                     '"Sum", SUM([Revenue]), "Min", MIN([Revenue]), "Count", COUNT([Revenue]), '
                     '"Average", AVERAGE([Revenue]), "Published", [Revenue])'),
        tenant_slug="demo", jwt_token="jwt", session_id="s1",
    )
    body = response.body.decode()
    assert ET.fromstring(body).find(".//{*}Fault") is None, body
    cells = [
        ("Net", "decimal", "0.0001"), ("Sum", "decimal", "900719925474099.1234"),
        ("Min", "decimal", "0.0001"), ("Count", "long", "2"),
        ("Average", "double", "900719925474099.1"), ("Published", "double", "900719925474099.1"),
    ]
    assert _schema(body) == [(xml_name(f"[{name}]"), f"[{name}]", kind) for name, kind, _ in cells]
    assert _rows(body) == [{xml_name(f"[{name}]"): value for name, _, value in cells}]


@pytest.mark.asyncio
@pytest.mark.parametrize("group", [
    "DISTINCT(Mixed)", "SUMMARIZE(Mixed, [Key])", "GROUPBY(Mixed, [Key])",
    'GROUPBY(Mixed, "Key", MINX(CURRENTGROUP(), [Key]))',
    'GROUPBY(Mixed, "Key", MAXX(CURRENTGROUP(), [Key]))',
])
@pytest.mark.parametrize("calculated_first", [True, False])
@pytest.mark.parametrize("member", [9007199254740992, 9007199254740993])
async def test_dax_grouped_union_keeps_an_equal_dimension_key(monkeypatch, group, calculated_first, member):
    _wire_execute(monkeypatch, {"rows": [{"year": member}]})
    dimensions = [dict(d, data_type="bigint") if d["name"] == "year" else d for d in _DIMENSIONS]
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(
        return_value=(_MEASURES, dimensions, [])))
    source = """SELECTCOLUMNS(VALUES('Sales Model'[year]), "Key", 'Sales Model'[year])"""
    calculated = f'ROW("Key", {member})'
    first, second = (calculated, source) if calculated_first else (source, calculated)
    response = await xmla_server._handle_execute(
        _dax_execute(f'DEFINE VAR Mixed = UNION({first}, {second}) '
                     f'EVALUATE UNION({group}, ROW("Key", 1.25))'),
        tenant_slug="demo", jwt_token="jwt", session_id="s1",
    )
    body = response.body.decode()
    fault = ET.fromstring(body).find(".//{*}Fault")
    if member == 9007199254740993:
        assert fault is not None, body
        assert "This exact numeric member cannot be represented as a DAX Double." in body
        assert not _rows(body)
    else:
        assert fault is None, body
        wire = xml_name("[Key]")
        assert _schema(body) == [(wire, "[Key]", "double")]
        assert [float(row[wire]) for row in _rows(body)] == [member, 1.25]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("member", "nested"), [
    (9007199254740992, False), (9007199254740993, False), (9007199254740993, True),
])
async def test_dax_union_serializes_only_representable_integer_members(monkeypatch, reverse, member, nested):
    """Bug-16818: a Double rowset cannot substitute a rounded dimension key."""
    _wire_execute(monkeypatch, {"rows": [{"year": member}]})
    dimensions = [dict(d, data_type="bigint") if d["name"] == "year" else d for d in _DIMENSIONS]
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(
        return_value=(_MEASURES, dimensions, [])))
    dimension = "VALUES('Sales Model'[year])"
    if nested:
        dimension = f'UNION(ROW("calculated", -1), {dimension})'
    operands = [dimension, 'ROW("fraction", 1.25)']
    if reverse:
        operands.reverse()
    response = await xmla_server._handle_execute(
        _dax_execute(f"EVALUATE UNION({', '.join(operands)})"),
        tenant_slug="demo", jwt_token="jwt", session_id="s1",
    )
    body = response.body.decode()
    fault = ET.fromstring(body).find(".//{*}Fault")
    if member == 9007199254740993:
        assert fault is not None, body
        assert "This exact numeric member cannot be represented as a DAX Double." in body
        assert not _rows(body)
    else:
        assert fault is None, body
        field = "[fraction]" if reverse else "Sales Model[year]"
        wire_name = xml_name(field)
        assert _schema(body) == [(wire_name, field, "double")]
        values = [1.25, member] if reverse else [member, 1.25]
        assert [float(row[wire_name]) for row in _rows(body)] == values


@pytest.mark.asyncio
async def test_unreadable_dax_is_refused_not_read_as_mdx(monkeypatch):
    execute = _wire_execute(monkeypatch, {"columns": [], "rows": []})
    response = await xmla_server._handle_execute(
        _dax_execute("EVALUATE SUMMARIZECOLUMNS('Sales Model'[Region]"),
        tenant_slug="demo", jwt_token="jwt", session_id="s1")
    assert b"could not be read" in response.body
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_truncated_router_result_is_refused(monkeypatch):
    _wire_execute(monkeypatch, {"columns": ["Region"], "rows": [{"Region": "East"}], "truncated": True})
    response = await xmla_server._handle_execute(
        _dax_execute("EVALUATE VALUES('Sales Model'[Region])"),
        tenant_slug="demo", jwt_token="jwt", session_id="s1")
    assert b"more rows than this server returns" in response.body


@pytest.mark.asyncio
async def test_dmv_names_the_table_after_the_model_and_faults_when_unlisted(monkeypatch):
    _wire_execute(monkeypatch, {"columns": [], "rows": []})
    response = await xmla_server._handle_tmschema_dmv(
        "SELECT * FROM $SYSTEM.TMSCHEMA_TABLES", "demo", "demo", "jwt", "s1")
    assert [r["Name"] for r in _rows(response.body.decode())] == ["Sales Model"]

    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", AsyncMock(return_value=[]))
    response = await xmla_server._handle_tmschema_dmv(
        "SELECT * FROM $SYSTEM.TMSCHEMA_TABLES", "demo", "demo", "jwt", "s1")
    assert b"Fault" in response.body


@pytest.mark.asyncio
async def test_dmv_lists_only_the_persona_surface(monkeypatch):
    _wire_execute(monkeypatch, {"columns": [], "rows": []})
    monkeypatch.setattr(xmla_server, "get_model_field_surface", AsyncMock(return_value={
        "measures": {"m1"}, "dimensions": {"d1"}, "hierarchies": set()}))
    columns = _rows((await xmla_server._handle_tmschema_dmv(
        "SELECT * FROM $SYSTEM.TMSCHEMA_COLUMNS", "demo", "demo", "jwt", "s1")).body.decode())
    measures = _rows((await xmla_server._handle_tmschema_dmv(
        "SELECT * FROM $SYSTEM.TMSCHEMA_MEASURES", "demo", "demo", "jwt", "s1")).body.decode())
    assert [c["ExplicitName"] for c in columns if c.get("Type") == "1"] == ["Region"]
    assert [m["Name"] for m in measures] == ["Revenue"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("declaration", "wide"), [
    ("numeric(38,0)", 2**63 - 1),
    ("numeric(38,0)", 2**63),
    ("numeric(38,0)", -(2**63)),
    ("numeric(38,0)", -(2**63) - 1),
    ("numeric(17,-2)", -9_223_372_036_854_775_800),
    ("numeric(17,-2)", -9_223_372_036_854_775_900),
])
async def test_xmla_discovery_and_execution_agree_for_binary_and_whole_numeric_members(
    monkeypatch, declaration, wide,
):
    """Check the signed range and metadata for Bug-13697 and Bug-17765."""
    binary = bytes.fromhex("00000000ff8007d1")
    _wire_execute(monkeypatch, {
        "columns": ["revision", "sequence"],
        "rows": [
            {"revision": binary.hex(), "sequence": str(wide)},
            {"revision": "", "sequence": None},
        ],
    })
    # The deployed model-service response carries the resolved declarations.
    dimensions = [
        {"id": "rev", "name": "revision", "data_type": "bytea"},
        {"id": "seq", "name": "sequence", "data_type": declaration},
        {"id": "private", "name": "private_revision", "data_type": "bytea"},
    ]
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(
        return_value=([], dimensions, [])))
    monkeypatch.setattr(xmla_server, "get_model_field_surface", AsyncMock(return_value={
        "measures": set(), "dimensions": {"rev", "seq"}, "hierarchies": set(),
    }))
    request = ET.fromstring(
        '<Discover xmlns="urn:schemas-microsoft-com:xml-analysis">'
        '<RequestType>DISCOVER_CSDL_METADATA</RequestType>'
        '<Properties><PropertyList><Catalog>demo</Catalog></PropertyList></Properties>'
        '</Discover>'
    )
    response = await xmla_server._handle_discover(request, "demo", "jwt", session_id="s1")
    metadata, = _rows(response.body.decode())
    csdl = ET.fromstring(metadata["METADATA"])
    props = {prop.get("Name"): prop.get("Type") for prop in csdl.iter(f"{_EDM}Property")}
    assert {name: props[name] for name in ("revision", "sequence")} == {
        "revision": "Binary", "sequence": "Int64",
    }
    assert "private_revision" not in props

    response = await xmla_server._handle_tmschema_dmv(
        "SELECT * FROM $SYSTEM.TMSCHEMA_COLUMNS", "demo", "demo", "jwt", "s1",
    )
    assert {row["ExplicitName"]: row["ExplicitDataType"] for row in _rows(response.body.decode())
            if row["Type"] == "1"} == {"revision": "17", "sequence": "6"}

    response = await xmla_server._handle_execute(
        _dax_execute("EVALUATE SUMMARIZECOLUMNS('Sales Model'[revision], 'Sales Model'[sequence])"),
        tenant_slug="demo", jwt_token="jwt", session_id="s1",
    )
    body = response.body.decode()
    if not -(2**63) <= wide < 2**63:
        assert ET.fromstring(body).find(".//{*}Fault") is not None
        assert "signed 64-bit range" in body
        assert _rows(body) == []
        return
    columns = _schema(body)
    assert [(field, typ) for _, field, typ in columns] == [
        ("Sales Model[revision]", "base64Binary"), ("Sales Model[sequence]", "long"),
    ]
    revision, sequence = [name for name, _, _ in columns]
    first, second = _rows(body)
    assert b64decode(first[revision], validate=True) == binary
    assert first[sequence] == str(wide)
    assert second == {revision: ""}


@pytest.mark.asyncio
async def test_tabular_discovery_and_dax_distinguish_a_column_from_its_namesake_hierarchy(monkeypatch):
    from sqlglot import parse_one

    execute = _wire_execute(monkeypatch, {})
    dimensions = [
        {"id": "flat", "name": "Calendar", "data_type": "text", "is_time_dim": True},
        {"id": "reserved", "name": "calendar (hierarchy)", "data_type": "text"},
    ]
    hierarchy = {
        "id": "hierarchy", "name": "Calendar", "dimension_kind": "time",
        "description": "Year & month", "display_folder": "Dates & holidays",
        "levels": [{"name": "Year", "ordinal": 0, "key_attribute": None, "data_type": "integer"}],
    }
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(
        return_value=([], dimensions, [hierarchy])))
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", AsyncMock(return_value=[
        {"id": "model-1", "display_name": "Calendar", "slug": "demo"},
    ]))
    monkeypatch.setattr(xmla_server, "get_model_field_surface", AsyncMock(return_value={
        "measures": set(), "dimensions": {"flat", "reserved"}, "hierarchies": {"hierarchy"},
    }))

    async def dmv(table):
        response = await xmla_server._handle_tmschema_dmv(
            f"SELECT * FROM $SYSTEM.{table}", "demo", "demo", "jwt", "s1",
        )
        return _rows(response.body.decode())

    columns = {row["ID"]: row for row in await dmv("TMSCHEMA_COLUMNS")}
    hierarchy_row, = await dmv("TMSCHEMA_HIERARCHIES")
    level, = await dmv("TMSCHEMA_LEVELS")
    hierarchy_name = hierarchy_row["Name"]
    assert hierarchy_name.casefold() not in {row["ExplicitName"].casefold() for row in columns.values()}
    assert level["HierarchyID"] == hierarchy_row["ID"]
    assert columns[level["ColumnID"]]["ExplicitName"] == "Year"
    assert columns[level["ColumnID"]]["ExplicitDataType"] == "6"

    request = ET.fromstring(
        '<Discover xmlns="urn:schemas-microsoft-com:xml-analysis">'
        '<RequestType>DISCOVER_CSDL_METADATA</RequestType>'
        '<Properties><PropertyList><Catalog>demo</Catalog></PropertyList></Properties>'
        '</Discover>'
    )
    response = await xmla_server._handle_discover(request, "demo", "jwt", session_id="s1")
    metadata, = _rows(response.body.decode())
    entity = ET.fromstring(metadata["METADATA"]).find(f"{_EDM}EntityType")
    csdl_hierarchy = entity.find(f"{_BI}EntityType/{_BI}Hierarchy")
    assert csdl_hierarchy.get("ReferenceName", csdl_hierarchy.get("Name")) == hierarchy_name
    assert csdl_hierarchy.findtext(f"{_BI}Documentation/{_BI}Summary") == hierarchy_row["Description"]
    folder = entity.find(f"{_BI}EntityType/{_BI}DisplayFolders/{_BI}DisplayFolder")
    assert folder.get("Name") == hierarchy_row["DisplayFolder"]
    assert folder.find(f"{_BI}HierarchyRef").get("Name") == csdl_hierarchy.get("Name")
    properties = entity.findall(f"{_EDM}Property")
    assert csdl_hierarchy.get("Name").casefold() not in {prop.get("Name").casefold() for prop in properties}
    level_ref = csdl_hierarchy.find(f"{_BI}Level/{_BI}Source/{_BI}PropertyRef").get("Name")
    assert (level_ref, entity.find(f"{_EDM}Property[@Name='{level_ref}']").get("Type")) == ("Year", "Int64")
    calendar, = [prop for prop in properties if
                 prop.find(f"{_BI}Property").get("ReferenceName", prop.get("Name")) == "Calendar"]
    assert calendar.get("Type") == "String"

    async def governed_response(**kwargs):
        values = {"Calendar": "Gregorian", "Year": 2026}
        query = parse_one(kwargs["sql"], read="postgres")
        assert kwargs["persona_id"] == "persona-1"
        row = {projection.alias_or_name: values[projection.name] for projection in query.expressions}
        return {"columns": list(row), "rows": [row]}

    execute.side_effect = governed_response
    for qualifier in (hierarchy_name, "Calendar"):
        dax = f"EVALUATE SUMMARIZECOLUMNS('Calendar'[Calendar], '{qualifier}'[Year])"
        answer = await xmla_server._handle_execute(
            _dax_execute(dax), tenant_slug="demo", jwt_token="jwt", session_id="s1",
        )
        body = answer.body.decode()
        assert [(field, typ) for _name, field, typ in _schema(body)] == [
            ("Calendar[Calendar]", "string"), ("Calendar[Year]", "long"),
        ]
        row, = _rows(body)
        assert list(row.values()) == ["Gregorian", "2026"]


@pytest.mark.asyncio
async def test_tabular_column_alias_round_trips_without_renaming_its_namesake_measure(monkeypatch):
    from sqlglot import exp, parse_one

    execute = _wire_execute(monkeypatch, {})
    dimensions = [
        {"id": "d1", "name": "revenue", "data_type": "text"},
        {"id": "d2", "name": "revenue (column)", "data_type": "text"},
    ]
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", AsyncMock(
        return_value=(_MEASURES[:1], dimensions, []),
    ))
    discover = ET.fromstring(
        '<Discover xmlns="urn:schemas-microsoft-com:xml-analysis">'
        '<RequestType>DISCOVER_CSDL_METADATA</RequestType>'
        '<Properties><PropertyList><Catalog>demo</Catalog></PropertyList></Properties>'
        '</Discover>'
    )
    response = await xmla_server._handle_discover(discover, "demo", "jwt", session_id="s1")
    doc = ET.fromstring(_rows(response.body.decode())[0]["METADATA"])
    column_alias = "revenue (Column 2)"
    references = {
        (annotation.tag, annotation.get("ReferenceName", prop.get("Name")))
        for prop in doc.findall(f".//{_EDM}EntityType/{_EDM}Property")
        for annotation in prop if annotation.tag in {f"{_BI}Property", f"{_BI}Measure"}
    }
    assert (f"{_BI}Property", column_alias) in references
    assert (f"{_BI}Property", "revenue (column)") in references
    assert (f"{_BI}Property", "revenue") not in references
    assert (f"{_BI}Measure", "Revenue") in references

    dmv = await xmla_server._handle_tmschema_dmv(
        "SELECT * FROM $SYSTEM.TMSCHEMA_COLUMNS", "demo", "demo", "jwt", "s1",
    )
    column = next(row for row in _rows(dmv.body.decode()) if row.get("SourceColumn") == "revenue")
    assert column["ExplicitName"] == column_alias

    async def governed_response(**kwargs):
        assert kwargs["persona_id"] == "persona-1"
        query = parse_one(kwargs["sql"], read="postgres")
        row = {}
        for projection in query.expressions:
            if isinstance(projection, exp.Column):
                assert projection.name == "revenue"
                row[projection.alias_or_name] = "East"
            else:
                assert projection.this.this.name == "Revenue"
                row[projection.alias_or_name] = 42
        return {"rows": [row]}

    execute.side_effect = governed_response
    answer = await xmla_server._handle_execute(
        _dax_execute(f'EVALUATE SUMMARIZECOLUMNS(\'Sales Model\'[{column_alias}], "Total", [Revenue])'),
        tenant_slug="demo", jwt_token="jwt", session_id="s1",
    )
    body = answer.body.decode()
    assert [(field, kind) for _, field, kind in _schema(body)] == [
        (f"Sales Model[{column_alias}]", "string"), ("[Total]", "double"),
    ]
    row, = _rows(body)
    assert list(row.values()) == ["East", "42"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("rowset", "builder"), [
    ("MDSCHEMA_HIERARCHIES", "build_cube_dimensions"),
    ("DISCOVER_CSDL_METADATA", "build_tabular_model"),
    ("TMSCHEMA_COLUMNS", "build_tabular_model"),
])
async def test_discover_faults_when_its_metadata_cannot_be_built(monkeypatch, rowset, builder):
    _wire_execute(monkeypatch, {})

    async def discover():
        if rowset == "TMSCHEMA_COLUMNS":
            return await xmla_server._handle_tmschema_dmv(
                f"SELECT * FROM $SYSTEM.{rowset}", "demo", "demo", "jwt", "s1",
            )
        request = ET.fromstring(
            '<Discover xmlns="urn:schemas-microsoft-com:xml-analysis">'
            f'<RequestType>{rowset}</RequestType>'
            '<Properties><PropertyList><Catalog>demo</Catalog></PropertyList></Properties>'
            '</Discover>'
        )
        return await xmla_server._handle_discover(request, "demo", "jwt")

    def broken_cube(*_):
        raise ValueError("internal cube error")

    with monkeypatch.context() as failure:
        failure.setattr(xmla_server, builder, broken_cube)
        response = await discover()
    body = response.body.decode()
    assert ET.fromstring(body).find(".//{*}Fault") is not None
    assert _rows(body) == []
    assert "Model metadata is temporarily unavailable" in body
    assert "internal cube error" not in body
    response = await discover()
    rows = _rows(response.body.decode())
    if rowset == "DISCOVER_CSDL_METADATA":
        assert ET.fromstring(rows[0]["METADATA"]).find(f".//{_EDM}Property[@Name='Region']") is not None
    elif rowset == "TMSCHEMA_COLUMNS":
        assert any(row["ExplicitName"] == "Region" for row in rows)
    else:
        assert any(row["HIERARCHY_CAPTION"] == "Sales Region" for row in rows)


@pytest.mark.parametrize(("value", "type_key", "wire"), [
    ("249771252.030000000", "double", "249771252.03"),
    ("31043195.16", "double", "31043195.16"),
    ("250.000", "double", "250"),
    ("12.000", "int64", "12"),
    (7, "int64", "7"),
])
def test_number_cells_have_one_spelling_for_their_type(value, type_key, wire):
    """The router's decimal text is written as the column's declared type."""
    assert dax_cell(value, type_key) == wire


def test_a_dax_batch_is_answered_with_one_root_per_evaluate(monkeypatch):
    """Query batching: the results element of Analysis Services' batch answer,
    one rowset per EVALUATE in order (owner answer 15, Bug-10554)."""
    import asyncio

    monkeypatch.setattr(xmla_server, "_tabular_table_name", AsyncMock(return_value="Sales"))

    async def execute(**kw):
        return {"rows": [{"__b0": 7}] if "GROUP BY" not in kw["sql"] else [{"Region": "East", "__b0": 7}]}

    response = asyncio.run(xmla_server._dax_answer(
        'EVALUATE ROW("r", [Revenue]) EVALUATE SUMMARIZECOLUMNS(Sales[Region], "r", [Revenue])',
        execute_query_fn=execute, model_id="m", tenant_slug="t", jwt_token="j", persona_id=None,
        include_hidden=False, measures_meta=[{"id": "m1", "name": "Revenue", "default_agg": "sum"}],
        dimensions_meta=[{"id": "d1", "name": "Region", "data_type": "varchar", "source_column_id": "c1"}],
        hierarchy_defs=[], model_slug="demo", session_id="",
    ))
    body = response.body.decode()
    ns = "http://schemas.microsoft.com/analysisservices/2003/xmla-multipleresults"
    results = ET.fromstring(body).find(f".//{{{ns}}}results")
    roots = [r for r in results if r.tag.endswith("}root")]
    assert len(roots) == 2
    assert [len([c for c in r if c.tag.endswith("}row")]) for r in roots] == [1, 1]
