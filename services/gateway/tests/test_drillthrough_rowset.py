"""Unit tests for the DRILLTHROUGH Rowset XML formatter.

Validates ``build_drillthrough_rowset`` produces correct XMLA Rowset
XML for flat DRILLTHROUGH results.
"""
from __future__ import annotations

from defusedxml import ElementTree as ET
from xml.etree.ElementTree import Element

import pytest
from decimal import Decimal

from src.dax.drillthrough_handler import (
    build_drillthrough_rowset,
    _augment_hierarchy_columns,
    _extract_measure_name,
    _parse_value,
    _xml_safe_name,
)
from src.dax.ts_mdx_parser import parse_mdx


_ROWSET_NS = "urn:schemas-microsoft-com:xml-analysis:rowset"


def _parse_rowset(xml: str) -> Element:
    """Wrap the rowset body in a container and parse."""
    wrapped = f'<wrapper xmlns:tns="urn:schemas-microsoft-com:xml-analysis">{xml}</wrapper>'
    return ET.fromstring(wrapped)


def _find_rows(xml: str) -> list[Element]:
    root_el = ET.fromstring(xml.split("<return>")[1].split("</return>")[0].replace(
        f'xmlns="{_ROWSET_NS}"', ""))
    return root_el.findall("row")


# ---------------------------------------------------------------------------
# build_drillthrough_rowset
# ---------------------------------------------------------------------------

def test_empty_result():
    xml = build_drillthrough_rowset([], [])
    assert "<return>" in xml
    assert "<root" in xml
    assert "<row" not in xml


def test_single_row_single_column():
    xml = build_drillthrough_rowset(["amount"], [{"amount": 100}])
    assert "<return>" in xml
    rows = _find_rows(xml)
    assert len(rows) == 1
    assert rows[0].find("amount").text == "100"


def test_multiple_rows_multiple_columns():
    rows_data = [
        {"month": "Jan", "amount": 100},
        {"month": "Feb", "amount": 200},
        {"month": "Mar", "amount": 300},
    ]
    xml = build_drillthrough_rowset(["month", "amount"], rows_data)
    rows = _find_rows(xml)
    assert len(rows) == 3
    assert rows[0].find("month").text == "Jan"
    assert rows[0].find("amount").text == "100"
    assert rows[2].find("month").text == "Mar"


def test_xml_special_characters_escaped():
    xml = build_drillthrough_rowset(
        ["name"],
        [{"name": 'AT&T <Corp> "Inc"'}],
    )
    assert "&amp;" in xml
    assert "&lt;" in xml
    assert "&gt;" in xml
    assert "&quot;" in xml
    rows = _find_rows(xml)
    assert len(rows) == 1


def test_null_values_omitted():
    xml = build_drillthrough_rowset(
        ["a", "b"],
        [{"a": "x", "b": None}],
    )
    rows = _find_rows(xml)
    assert len(rows) == 1
    assert rows[0].find("a").text == "x"
    assert rows[0].find("b") is None


def test_numeric_values_rendered_as_string():
    xml = build_drillthrough_rowset(
        ["count", "ratio"],
        [{"count": 42, "ratio": 3.14}],
    )
    rows = _find_rows(xml)
    assert rows[0].find("count").text == "42"
    assert rows[0].find("ratio").text == "3.14"


def test_schema_contains_column_definitions():
    xml = build_drillthrough_rowset(["month", "amount"], [])
    assert 'name="month"' in xml
    assert 'name="amount"' in xml
    # Built-in XSD types must be xs:-prefixed so the inline schema is valid and
    # Excel/MSOLAP accepts the rowset (Bug-5518); a bare type="string" resolves to
    # the rowset target namespace where it is undefined.
    assert 'type="xs:string"' in xml
    assert 'type="string"' not in xml


@pytest.mark.parametrize("empty", [False, True])
def test_declared_column_types_survive_null_and_empty_results(empty):
    declarations = {
        "exact amount": "numeric(38,18)", "count": "bigint", "day": "date",
        "at": "timestamp with time zone", "enabled": "boolean",
        "identifier": "text", "missing": "decimal(12,2)", "blank": "varchar",
    }
    values = {
        "exact amount": Decimal("12345678901234567890.123456789012345678"),
        "count": 123, "day": "2026-10-15", "at": "2026-10-15T04:05:06.123456789+00:00",
        "enabled": True, "identifier": "00123", "missing": None, "blank": "",
    }
    xml = build_drillthrough_rowset(list(declarations), [] if empty else [values], declarations)
    root = _parse_rowset(xml)
    schema = root.find(".//{http://www.w3.org/2001/XMLSchema}schema")
    fields = schema.find("{http://www.w3.org/2001/XMLSchema}complexType")
    types = {e.attrib["name"]: e.attrib["type"] for e in fields.iter()
             if e.tag == "{http://www.w3.org/2001/XMLSchema}element"}
    assert types == {
        _xml_safe_name(c): t for c, t in zip(declarations, [
            "xs:decimal", "xs:integer", "xs:dateTime", "xs:dateTime", "xs:boolean",
            "xs:string", "xs:decimal", "xs:string",
        ])
    }
    rows = _find_rows(xml)
    if empty:
        assert rows == []
    else:
        row = rows[0]
        assert row.find(_xml_safe_name("exact amount")).text == str(values["exact amount"])
        assert row.find("count").text == "123"
        # Bug-10938: MSOLAP requires its temporal rowset value at midnight;
        # its native date parser rejects the date-only lexical value.
        assert row.find("day").text == "2026-10-15T00:00:00"
        assert row.find("at").text == values["at"]
        assert row.find("enabled").text == "true"
        assert row.find("identifier").text == "00123"
        assert row.find("missing") is None
        assert row.find("blank") is not None


@pytest.mark.parametrize("declaration", ["bit", "BIT", "bool", "boolean"])
@pytest.mark.parametrize("values", [[True, False, None], []], ids=["populated", "empty"])
def test_native_boolean_declarations_share_the_boolean_rowset_carrier(declaration, values):
    """Bug-12048: SQL_BIT values and empty schemas must both satisfy the XSD."""
    from lxml import etree

    xml = build_drillthrough_rowset(["enabled"], [{"enabled": value} for value in values],
                                   {"enabled": declaration})
    root = etree.fromstring(xml.removeprefix("<return>").removesuffix("</return>"))
    schema_element = root.find("{http://www.w3.org/2001/XMLSchema}schema")
    # Compile a standalone schema document, retaining inherited namespace
    # declarations. lxml otherwise compiles the enclosing rowset document.
    schema = etree.XMLSchema(etree.fromstring(etree.tostring(schema_element)))
    root.remove(schema_element)
    schema.assertValid(root)
    assert 'type="xs:boolean"' in xml
    assert [row.find("enabled").text if row.find("enabled") is not None else None
            for row in _find_rows(xml)] == (["true", "false", None] if values else [])


@pytest.mark.parametrize("declaration", ["bit(1)", "bit(8)"])
@pytest.mark.parametrize("populated", [True, False])
def test_postgresql_bit_strings_use_the_string_rowset_carrier(declaration, populated):
    from lxml import etree

    value = "1" if declaration == "bit(1)" else "01010011"
    xml = build_drillthrough_rowset(["bits"], [{"bits": value}] if populated else [], {"bits": declaration})
    root = etree.fromstring(xml.removeprefix("<return>").removesuffix("</return>"))
    schema_element = root.find("{http://www.w3.org/2001/XMLSchema}schema")
    schema = etree.XMLSchema(etree.fromstring(etree.tostring(schema_element)))
    root.remove(schema_element)
    schema.assertValid(root)
    assert 'type="xs:string"' in xml
    assert [row.find("bits").text for row in _find_rows(xml)] == ([value] if populated else [])


@pytest.mark.parametrize("declaration,carrier,value,lexical", [
    ("int64", "integer", 17, "17"), ("tinyint", "integer", 1, "1"),
    ("number(20,4)", "decimal", Decimal("12.5000"), "12.5000"),
    ("float64", "double", 1.5, "1.5"),
    ("float32", "double", 1.5, "1.5"),
    ("uint16", "integer", 17, "17"), ("uint32", "integer", 17, "17"),
    ("uint64", "integer", 18446744073709551615, "18446744073709551615"),
    ("money", "decimal", Decimal("12.5000"), "12.5000"),
    ("smallmoney", "decimal", Decimal("12.5000"), "12.5000"),
    ("datetime2(7)", "dateTime", "2026-10-21T01:02:03.1234567", "2026-10-21T01:02:03.1234567"),
    ("timestamp_ntz", "dateTime", "2026-10-21T01:02:03", "2026-10-21T01:02:03"),
    ("datetimeoffset", "dateTime", "2026-10-21T01:02:03+02:00", "2026-10-21T01:02:03+02:00"),
    ("nvarchar(20)", "string", "00123", "00123"),
    ("unrecognised_type", "string", "True", "True"),
])
def test_native_scalar_declarations_keep_precise_protocol_carriers(declaration, carrier, value, lexical):
    """The Boolean correction keeps the existing numeric/date/text type family."""
    xml = build_drillthrough_rowset(["value"], [{"value": value}], {"value": declaration})
    assert f'type="xs:{carrier}"' in xml
    assert _find_rows(xml)[0].find("value").text == lexical


@pytest.mark.parametrize("declaration", ["bit varying", "bit varying(8)", "varbit", "varbit(8)", "bit(8)", "BIT ( 16 )"])
@pytest.mark.parametrize("empty", [False, True])
def test_bit_string_declarations_preserve_text_and_empty_schema(declaration, empty):
    """Bug-12093: a sequence of bits is not a scalar yes/no value."""
    from lxml import etree

    values = [] if empty else [{"mask": "01010011"}, {"mask": "0"}, {"mask": None}]
    xml = build_drillthrough_rowset(["mask"], values, {"mask": declaration})
    assert 'type="xs:string"' in xml
    root = etree.fromstring(xml.removeprefix("<return>").removesuffix("</return>"))
    schema_element = root.find("{http://www.w3.org/2001/XMLSchema}schema")
    schema = etree.XMLSchema(etree.fromstring(etree.tostring(schema_element)))
    root.remove(schema_element)
    schema.assertValid(root)
    assert [row.find("mask").text if row.find("mask") is not None else None
            for row in _find_rows(xml)] == ([] if empty else ["01010011", "0", None])


@pytest.mark.parametrize("declaration", ["point", "point[]", "custom_integer_point", "boolish", "datetimeish"])
@pytest.mark.parametrize("empty", [False, True])
def test_unsupported_native_declarations_keep_schema_valid_text(declaration, empty):
    """Bug-12124: a real native Point survives the JSON and XML boundaries."""
    from typing import Any
    from asyncpg.types import Point
    from pydantic import TypeAdapter
    from lxml import etree

    rows = [] if empty else [{"value": Point(1, 2)}]
    # Same typed rows field as the router's DrillThroughResponse.
    wire_rows = TypeAdapter(list[dict[str, Any]]).dump_python(rows, mode="json")
    xml = build_drillthrough_rowset(["value"], wire_rows, {"value": declaration})
    assert 'type="xs:string"' in xml
    root = etree.fromstring(xml.removeprefix("<return>").removesuffix("</return>"))
    schema_element = root.find("{http://www.w3.org/2001/XMLSchema}schema")
    schema = etree.XMLSchema(etree.fromstring(etree.tostring(schema_element)))
    root.remove(schema_element)
    schema.assertValid(root)
    assert [row.find("value").text for row in _find_rows(xml)] == ([] if empty else ["[1.0, 2.0]"])


@pytest.mark.parametrize(
    "raw,expected",
    [
        (True, "true"),
        ("true", "true"),
        ("TRUE ", "true"),
        ("t", "true"),
        ("T", "true"),
        ("1", "true"),
        (1, "true"),
        ("yes", "true"),
        ("YES", "true"),
        (False, "false"),
        ("false", "false"),
        (" FALSE ", "false"),
        ("f", "false"),
        ("F", "false"),
        ("0", "false"),
        (0, "false"),
        ("no", "false"),
        ("NO", "false"),
    ],
)
def test_boolean_rowset_normalises_known_forms(raw, expected):
    xml = build_drillthrough_rowset(["flag"], [{"flag": raw}], {"flag": "boolean"})
    rows = _find_rows(xml)
    assert rows[0].find("flag").text == expected


@pytest.mark.parametrize("raw", ["maybe", "2", "y", "n", "", "   ", 2])
def test_boolean_rowset_rejects_unrecognised_values(raw):
    with pytest.raises(ValueError, match="Invalid boolean value"):
        build_drillthrough_rowset(["flag"], [{"flag": raw}], {"flag": "boolean"})


@pytest.mark.parametrize(
    "raw,expected",
    [
        (float("nan"), "NaN"), (Decimal("NaN"), "NaN"), ("NaN", "NaN"),
        (float("inf"), "INF"), (float("-inf"), "-INF"), (Decimal("-Infinity"), "-INF"),
        ("Infinity", "INF"), (1.5, "1.5"), (Decimal("2.25"), "2.25"),
    ],
)
def test_double_rowset_writes_xsd_double_forms(raw, expected):
    """Bug-11665: xs:double spells non-finite values NaN, INF and -INF."""
    xml = build_drillthrough_rowset(["ratio"], [{"ratio": raw}], {"ratio": "double precision"})
    assert 'type="xs:double"' in xml
    assert _find_rows(xml)[0].find("ratio").text == expected


@pytest.mark.parametrize("raw", [Decimal("NaN"), "NaN", Decimal("Infinity"), float("-inf")])
def test_decimal_rowset_rejects_non_finite_values(raw):
    """Bug-11665: xs:decimal has no NaN or infinity, so no invalid row is written."""
    with pytest.raises(ValueError, match="Invalid decimal value"):
        build_drillthrough_rowset(["amount"], [{"amount": raw}], {"amount": "numeric(12,2)"})


def test_parseable_xml():
    xml = build_drillthrough_rowset(
        ["region", "sales"],
        [{"region": "US", "sales": 500}],
    )
    full = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<tns:ExecuteResponse xmlns:tns="urn:schemas-microsoft-com:xml-analysis">'
        f'{xml}'
        f'</tns:ExecuteResponse>'
    )
    root = ET.fromstring(full)
    assert root is not None


def test_empty_string_value():
    xml = build_drillthrough_rowset(["name"], [{"name": ""}])
    rows = _find_rows(xml)
    assert len(rows) == 1
    assert rows[0].find("name").text is None or rows[0].find("name").text == ""


def test_column_order_preserved():
    rows_data = [{"c": 3, "a": 1, "b": 2}]
    xml = build_drillthrough_rowset(["a", "b", "c"], rows_data)
    rows = _find_rows(xml)
    children = list(rows[0])
    assert [c.tag for c in children] == ["a", "b", "c"]


# ---------------------------------------------------------------------------
# _augment_hierarchy_columns
# ---------------------------------------------------------------------------

def test_augment_no_hierarchy_path():
    cols, rows = _augment_hierarchy_columns(
        ["month", "amount"], [{"month": 1, "amount": 100}], [],
    )
    assert cols == ["month", "amount"]


def test_augment_adds_upper_levels():
    cols, rows = _augment_hierarchy_columns(
        ["month", "amount"],
        [{"month": 1, "amount": 100}, {"month": 2, "amount": 200}],
        [{"level_name": "Year", "dimension_name": "year", "value": 2025}],
    )
    assert cols == ["year", "month", "amount"]
    assert rows[0]["year"] == 2025
    assert rows[1]["year"] == 2025
    assert rows[0]["month"] == 1


def test_augment_skips_existing_column():
    cols, rows = _augment_hierarchy_columns(
        ["year", "amount"],
        [{"year": 2025, "amount": 100}],
        [{"level_name": "Year", "dimension_name": "year", "value": 2025}],
    )
    assert cols == ["year", "amount"]
    assert len(rows) == 1


def test_augment_multiple_ancestors():
    cols, rows = _augment_hierarchy_columns(
        ["day", "amount"],
        [{"day": 15, "amount": 50}],
        [
            {"level_name": "Year", "dimension_name": "year", "value": 2025},
            {"level_name": "Month", "dimension_name": "month", "value": 5},
        ],
    )
    assert cols == ["year", "month", "day", "amount"]
    assert rows[0]["year"] == 2025
    assert rows[0]["month"] == 5


# ---------------------------------------------------------------------------
# _extract_measure_name
# ---------------------------------------------------------------------------

def test_extract_measure_from_drillthrough():
    p = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[Sales]} ON COLUMNS FROM [Sales]"
    )
    assert _extract_measure_name(p) == "Sales"


def test_extract_measure_case_insensitive():
    p = parse_mdx(
        "DRILLTHROUGH SELECT {[measures].[Amount]} ON COLUMNS FROM [demo]"
    )
    assert _extract_measure_name(p) == "Amount"


def test_extract_measure_none_when_no_columns():
    p = parse_mdx("DRILLTHROUGH SELECT FROM [demo]")
    assert _extract_measure_name(p) is None


# ---------------------------------------------------------------------------
# _parse_value
# ---------------------------------------------------------------------------

def test_parse_value_int():
    assert _parse_value("2025") == 2025


def test_parse_value_float():
    assert _parse_value("3.14") == 3.14


def test_parse_value_string():
    assert _parse_value("US") == "US"


# ---------------------------------------------------------------------------
# _xml_safe_name
# ---------------------------------------------------------------------------

def test_xml_safe_name_normal():
    assert _xml_safe_name("amount") == "amount"


def test_xml_safe_name_spaces():
    assert _xml_safe_name("my column") == "my_column"


def test_xml_safe_name_leading_digit():
    assert _xml_safe_name("1st_col") == "_1st_col"


def test_xml_safe_name_special_chars():
    assert _xml_safe_name("col@#$") == "col___"
