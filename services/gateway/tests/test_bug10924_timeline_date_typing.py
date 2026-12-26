"""Bug-10924: Excel is offered a Timeline, and the Timeline's date range works.

Real Excel refused Insert Timeline: "no field formatted as Date". Three
things were wrong or missing:

1. The Day level was announced as MINUTES and the Week level as DAYS
   (MDLEVEL_TYPE codes 1028 / 516 where 516 / 260 belong).
2. No date field was typed as a date anywhere: every level was text
   (LEVEL_DBTYPE 130), every member value a string, and no field of the time
   dimension was a key attribute, which is what Excel bases a Timeline on
   ([MS-XLSX] Timeline Cache; ECMA-376 cacheHierarchy keyAttribute and
   memberValueDatatype).
3. The statement a Timeline sends was refused: its date set is written
   ``<hierarchy>.Levels(1).AllMembers`` and its range is a ``Filter()`` on
   ``CurrentMember.MemberValue`` between two ``CDate`` literals, in a
   subselect (form taken from a published profiler trace of Excel).

Test escape: Timeline behaviour was tested with hand-written range MDX; no
test asserted the level type codes, the date typing, or Excel's own Timeline
statement. Guard: this module. Tier: T2.
"""
from __future__ import annotations

import pytest
from defusedxml import ElementTree as ET

from modely_excel_support import (
    flat_member_name,
    FactRouter, MD, XSI, execute, execute_response, install_modely, modely_dimensions,
    modely_hierarchies, parse_dataset,
)
from src.dax import mdschema
from src.dax.cube_model import build_cube_dimensions, date_level_names
from src.dax.drillthrough_handler import _range_filter_alternatives
from src.dax.ts_mdx_parser import parse_mdx, parse_mdx_expression

CATALOG = "modely"
BD = "[Time].[business_date]"
QH = "[Time].[business date quarter hierarchy]"


def _typed_dimensions():
    """The modely fields with the column types the model service reports."""
    dims = modely_dimensions()
    for d in dims:
        if d["name"] == "business_date":
            d.update(data_type="date", time_grain="day")
        elif d["name"] == "transaction_ts":
            d.update(data_type="timestamp without time zone", time_grain="day")
        elif d["name"] == "country_code":
            d.update(data_type="character varying")
    return dims


def _cube():
    return build_cube_dimensions(_typed_dimensions(), modely_hierarchies())


# ---------------------------------------------------------------------------
# 1. Level type codes
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("unit, code", [
    ("year", "20"), ("half", "36"), ("quarter", "68"), ("month", "132"),
    ("week", "260"), ("day", "516"),
])
def test_time_level_type_codes_are_the_ole_db_for_olap_constants(unit, code):
    # MDLEVEL_TYPE_TIME_*: 0x14, 0x24, 0x44, 0x84, 0x104, 0x204.
    assert mdschema._level_time_type("ignored", unit) == code


def test_no_time_unit_is_announced_as_minutes():
    assert "1028" not in set(mdschema._TIME_UNIT_LEVEL_TYPES.values())


# ---------------------------------------------------------------------------
# 2. Date typing in the schema rowsets
# ---------------------------------------------------------------------------

def test_date_levels_are_the_day_level_and_flat_date_fields_only():
    by_name = {d["name"]: date_level_names(d) for d in _cube()}

    assert by_name["business date quarter hierarchy"] == {"Day"}
    assert by_name["business_date Calendar"] == {"Day"}
    assert by_name["business_date"] == {"business_date"}
    assert by_name["transaction_ts"] == {"transaction_ts"}
    assert by_name["Geography Channel"] == frozenset()
    assert by_name["country_code"] == frozenset()


def _level_rows():
    return {
        row["LEVEL_UNIQUE_NAME"]: row
        for row in mdschema._rows_levels(CATALOG, _cube(), {})
    }


def test_levels_rowset_types_date_levels_as_dates_and_nothing_else():
    rows = _level_rows()

    day = rows[f"{QH}.[Day]"]
    assert (day["LEVEL_TYPE"], day["LEVEL_DBTYPE"]) == ("516", "7")
    flat = rows[f"{BD}.[business_date]"]
    assert (flat["LEVEL_TYPE"], flat["LEVEL_DBTYPE"], flat["LEVEL_ORIGIN"]) == ("516", "7", "6")
    stamp = rows["[Time].[transaction_ts].[transaction_ts]"]
    assert (stamp["LEVEL_TYPE"], stamp["LEVEL_DBTYPE"], stamp["LEVEL_ORIGIN"]) == ("516", "7", "6")

    assert (rows[f"{QH}.[Year]"]["LEVEL_TYPE"], rows[f"{QH}.[Year]"]["LEVEL_DBTYPE"]) == ("20", "130")
    assert (rows[f"{QH}.[Quarter]"]["LEVEL_TYPE"], rows[f"{QH}.[Quarter]"]["LEVEL_DBTYPE"]) == ("68", "130")
    assert (rows[f"{QH}.[Month]"]["LEVEL_TYPE"], rows[f"{QH}.[Month]"]["LEVEL_DBTYPE"]) == ("132", "130")
    assert rows[f"{QH}.[Day]"]["LEVEL_ORIGIN"] == "2"
    assert rows[f"{QH}.[(All)]"]["LEVEL_DBTYPE"] == "130"
    country = rows["[Dimensions].[country_code].[country_code]"]
    assert (country["LEVEL_TYPE"], country["LEVEL_DBTYPE"], country["LEVEL_ORIGIN"]) == ("0", "130", "2")
    # Exactly the date levels carry the date type.
    dated = {name for name, row in rows.items() if row["LEVEL_DBTYPE"] == "7"}
    assert all(name.endswith((".[Day]", ".[business_date]", ".[transaction_ts]")) for name in dated)


def test_hierarchies_rowset_marks_a_flat_date_field_as_the_key_attribute():
    rows = {
        row["HIERARCHY_UNIQUE_NAME"]: row
        for row in mdschema._rows_hierarchies(CATALOG, _cube())
    }

    # MD_ORIGIN_ATTRIBUTE | MD_ORIGIN_KEY_ATTRIBUTE, in the time dimension.
    assert rows[BD]["HIERARCHY_ORIGIN"] == "6"
    assert rows[BD]["DIMENSION_TYPE"] == "1"
    assert rows[BD]["DIMENSION_UNIQUE_NAME"] == "[Time]"
    assert rows["[Time].[transaction_ts]"]["HIERARCHY_ORIGIN"] == "6"
    assert rows[QH]["HIERARCHY_ORIGIN"] == "1"
    assert rows["[Hierarchies].[Geography Channel]"]["HIERARCHY_ORIGIN"] == "1"
    assert rows["[Dimensions].[country_code]"]["HIERARCHY_ORIGIN"] == "2"


@pytest.mark.parametrize("request_type, column, builder", [
    ("MDSCHEMA_HIERARCHIES", "HIERARCHY_ORIGIN",
     lambda: mdschema._rows_hierarchies(CATALOG, _cube())),
    ("MDSCHEMA_LEVELS", "LEVEL_ORIGIN",
     lambda: mdschema._rows_levels(CATALOG, _cube(), {})),
])
def test_an_attribute_origin_restriction_still_returns_the_date_field(
    request_type, column, builder,
):
    """Origin is a bit mask: a key attribute is also an attribute."""
    rows = mdschema._apply_restrictions(request_type, builder(), {column: ["2"]})
    names = {row["HIERARCHY_UNIQUE_NAME"] for row in rows}

    assert BD in names
    assert "[Dimensions].[country_code]" in names

    key_only = mdschema._apply_restrictions(request_type, builder(), {column: ["4"]})
    assert {row["HIERARCHY_UNIQUE_NAME"] for row in key_only} == {
        BD, "[Time].[transaction_ts]",
    }


def test_properties_rowset_types_member_value_per_level():
    rows = mdschema._rows_md_properties(
        CATALOG, _cube(), [], {"PROPERTY_TYPE": ["1"]},
        properties={"SspropInitAppName": "ADOMD.NET"},
    )
    value_type = {
        row["LEVEL_UNIQUE_NAME"]: row["DATA_TYPE"]
        for row in rows if row["PROPERTY_NAME"] == "MEMBER_VALUE"
    }

    assert value_type[f"{BD}.[business_date]"] == "7"
    assert value_type[f"{QH}.[Day]"] == "7"
    assert value_type[f"{QH}.[Month]"] == "130"
    assert value_type[f"{BD}.[(All)]"] == "130"
    assert value_type["[Dimensions].[country_code].[country_code]"] == "130"
    keys = {row["DATA_TYPE"] for row in rows if row["PROPERTY_NAME"] == "MEMBER_KEY"}
    assert keys == {"130"}


_EXCEL = {"SspropInitAppName": "Microsoft Office Excel"}


@pytest.mark.parametrize("restrictions", [
    # Sent when the PivotTable is created.
    {"CUBE_NAME": [CATALOG], "PROPERTY_NAME": ["MEMBER_VALUE"],
     "PROPERTY_TYPE": ["5"], "PROPERTY_VISIBILITY": ["3"]},
    {"PROPERTY_NAME": ["MEMBER_VALUE"], "PROPERTY_TYPE": ["4"]},
])
def test_excel_is_told_the_member_value_type_it_asks_for(restrictions):
    """Real Excel asks for MEMBER_VALUE alone, as an internal property."""
    rows = mdschema._rows_md_properties(
        CATALOG, _cube(), [], restrictions, properties=_EXCEL,
    )

    assert rows and {row["PROPERTY_NAME"] for row in rows} == {"MEMBER_VALUE"}
    # Never the member-property type Excel turns into pivot-cache fields.
    assert {row["PROPERTY_TYPE"] for row in rows} == {"4"}
    value_type = {row["LEVEL_UNIQUE_NAME"]: row["DATA_TYPE"] for row in rows}
    assert value_type[f"{BD}.[business_date]"] == "7"
    assert value_type["[Time].[transaction_ts].[transaction_ts]"] == "7"
    assert value_type[f"{QH}.[Day]"] == "7"
    assert value_type[f"{QH}.[Month]"] == "130"
    assert value_type["[Dimensions].[country_code].[country_code]"] == "130"


def test_excel_member_value_request_for_one_hierarchy():
    rows = mdschema._rows_md_properties(
        CATALOG, _cube(), [],
        {"CUBE_NAME": [CATALOG], "HIERARCHY_UNIQUE_NAME": [BD],
         "PROPERTY_NAME": ["MEMBER_VALUE"], "PROPERTY_TYPE": ["5"]},
        properties=_EXCEL,
    )

    assert [(row["LEVEL_UNIQUE_NAME"], row["DATA_TYPE"]) for row in rows] == [
        (f"{BD}.[(All)]", "130"), (f"{BD}.[business_date]", "7"),
    ]


@pytest.mark.parametrize("restrictions", [
    {"PROPERTY_TYPE": ["1"]},
    {"HIERARCHY_UNIQUE_NAME": [BD], "PROPERTY_TYPE": ["1"]},
    {"PROPERTY_NAME": ["MEMBER_VALUE"], "PROPERTY_TYPE": ["1"]},
    {"PROPERTY_TYPE": ["5"]},
    {"PROPERTY_NAME": ["MEMBER_VALUE", "MEMBER_KEY"], "PROPERTY_TYPE": ["5"]},
    {"PROPERTY_NAME": ["MEMBER_VALUE"]},
    {},
])
def test_excel_still_receives_no_member_property_enumeration(restrictions):
    """Bug-9772: those rows make Excel refuse to save the workbook."""
    rows = mdschema._rows_md_properties(
        CATALOG, _cube(), [], restrictions, properties=_EXCEL,
    )

    assert [row for row in rows if row["PROPERTY_TYPE"] != "2"] == []


# ---------------------------------------------------------------------------
# 3. Date typing on the Execute axis
# ---------------------------------------------------------------------------

def _fact(day, stamp, year, quarter, month, country, amount):
    return {
        "business_date": day, "business_date_day": day, "transaction_ts": stamp,
        "business_date_year": year, "business_date_quarter": quarter,
        "business_date_month": month, "country_code": country,
        "base_amount": amount,
    }


_FACTS = [
    # SQLite compares these as text. Use the same ISO form as typed member predicates.
    _fact("2025-11-30", "2025-11-30T23:59:59", 2025, 4, 11, "AE", 1.0),
    _fact("2025-12-31", "2025-12-31T08:15:00", 2025, 4, 12, "AE", 2.0),
    _fact("2026-01-31", "2026-01-31T17:30:00", 2026, 1, 1, "GB", 4.0),
    _fact("2026-02-01", "2026-02-01T00:00:00", 2026, 1, 2, "GB", 8.0),
]


async def _run(monkeypatch, statement):
    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router, dimensions=_typed_dimensions())
    body = await execute(statement)
    return body, router


def _axis_members(body, axis):
    root = ET.fromstring(body).find(f".//{{{MD}}}root")
    found = root.find(f"{{{MD}}}Axes/{{{MD}}}Axis[@name='{axis}']")
    return list(found.iter(f"{{{MD}}}Member"))


def _member_values(body, axis="Axis1"):
    """(member unique name, xsi:type of MEMBER_VALUE, MEMBER_VALUE text)."""
    out = []
    for member in _axis_members(body, axis):
        value = member.find(f"{{{MD}}}MEMBER_VALUE")
        out.append((
            member.findtext(f"{{{MD}}}UName"),
            value.attrib.get(f"{{{XSI}}}type"), value.text,
        ))
    return out


def _declared_member_value_types(body):
    root = ET.fromstring(body).find(f".//{{{MD}}}root")
    return {
        info.attrib["name"]: info.find(f"{{{MD}}}MEMBER_VALUE").attrib.get("type")
        for info in root.iter(f"{{{MD}}}HierarchyInfo")
        if info.find(f"{{{MD}}}MEMBER_VALUE") is not None
    }


@pytest.mark.asyncio
async def test_flat_date_field_members_carry_date_typed_values(monkeypatch):
    body, _router = await _run(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON COLUMNS, "
        f"{{{BD}.[business_date].Members}} ON ROWS FROM [modely]",
    )

    assert _member_values(body) == [
        (_date_member_name("2025-11-30"), "xsd:dateTime", "2025-11-30T00:00:00"),
        (_date_member_name("2025-12-31"), "xsd:dateTime", "2025-12-31T00:00:00"),
        (_date_member_name("2026-01-31"), "xsd:dateTime", "2026-01-31T00:00:00"),
        (_date_member_name("2026-02-01"), "xsd:dateTime", "2026-02-01T00:00:00"),
    ]
    # Declared without one fixed type; each member states its own.
    assert _declared_member_value_types(body) == {BD: None}
    # The values the cells carry are unchanged.
    assert parse_dataset(body).grid() == [["1.0"], ["2.0"], ["4.0"], ["8.0"]]


@pytest.mark.asyncio
async def test_timestamp_field_members_keep_their_time_of_day(monkeypatch):
    body, _router = await _run(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON COLUMNS, "
        "{[Time].[transaction_ts].[transaction_ts].Members} ON ROWS FROM [modely]",
    )

    assert [(kind, value) for _name, kind, value in _member_values(body)] == [
        ("xsd:dateTime", "2025-11-30T23:59:59"),
        ("xsd:dateTime", "2025-12-31T08:15:00"),
        ("xsd:dateTime", "2026-01-31T17:30:00"),
        ("xsd:dateTime", "2026-02-01T00:00:00"),
    ]


@pytest.mark.asyncio
async def test_in_a_date_hierarchy_only_the_day_level_is_a_date(monkeypatch):
    internal = "[business date quarter hierarchy].[business date quarter hierarchy]"
    body, _router = await _run(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON COLUMNS, NON EMPTY Hierarchize("
        f"DrilldownLevel(DrilldownLevel(DrilldownLevel(DrilldownLevel({{{internal}.[All]}}),"
        f"{internal}.[Year]),{internal}.[Quarter]),{internal}.[Month])) ON ROWS FROM [modely]",
    )

    by_level: dict[str, set[tuple[str | None, str]]] = {}
    for member in _axis_members(body, "Axis1"):
        level = member.findtext(f"{{{MD}}}LName").rsplit(".", 1)[-1]
        value = member.find(f"{{{MD}}}MEMBER_VALUE")
        by_level.setdefault(level, set()).add(
            (value.attrib.get(f"{{{XSI}}}type"), value.text),
        )

    assert by_level["[Day]"] == {
        ("xsd:dateTime", "2025-11-30T00:00:00"), ("xsd:dateTime", "2025-12-31T00:00:00"),
        ("xsd:dateTime", "2026-01-31T00:00:00"), ("xsd:dateTime", "2026-02-01T00:00:00"),
    }
    assert by_level["[Year]"] == {("xsd:string", "2025"), ("xsd:string", "2026")}
    assert {kind for kind, _v in by_level["[Month]"]} == {"xsd:string"}
    assert {kind for kind, _v in by_level["[(All)]"]} == {"xsd:string"}
    assert _declared_member_value_types(body) == {QH: None}


@pytest.mark.asyncio
async def test_a_field_that_is_not_a_date_is_untouched(monkeypatch):
    body, _router = await _run(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON COLUMNS, "
        "{[country_code].[country_code].[country_code].Members} ON ROWS FROM [modely]",
    )

    assert _member_values(body) == [
        (flat_member_name("[Dimensions].[country_code]", "AE"), None, "AE"),
        (flat_member_name("[Dimensions].[country_code]", "GB"), None, "GB"),
    ]
    assert _declared_member_value_types(body) == {"[Dimensions].[country_code]": "xs:string"}


@pytest.mark.asyncio
async def test_a_date_level_value_that_is_not_a_date_stays_text(monkeypatch):
    router = FactRouter([dict(_FACTS[0], business_date="unknown")])
    install_modely(monkeypatch, router, dimensions=_typed_dimensions())
    body = await execute(
        "SELECT {[Measures].[base_amount]} ON COLUMNS, "
        f"{{{BD}.[business_date].Members}} ON ROWS FROM [modely]",
    )

    assert _member_values(body) == [(flat_member_name(BD, "unknown"), "xsd:string", "unknown")]


# ---------------------------------------------------------------------------
# 4. The statement an Excel Timeline sends
# ---------------------------------------------------------------------------

def _timeline(start, end, upper="<", hierarchy=BD, date_set=None):
    date_set = date_set or f"{hierarchy}.Levels(1).AllMembers"
    return (
        f"Filter({date_set}, ({hierarchy}.CurrentMember.MemberValue>=CDate(\"{start}\") "
        f"AND {hierarchy}.CurrentMember.MemberValue{upper}CDate(\"{end}\")))"
    )


def _excel_timeline_statement(filter_text):
    # Shape of the published Excel trace: a pivot under a Timeline subselect.
    return (
        "SELECT NON EMPTY Hierarchize({DrilldownLevel({[country_code].[country_code].[All]},,,"
        "INCLUDE_CALC_MEMBERS)}) DIMENSION PROPERTIES PARENT_UNIQUE_NAME,"
        f"HIERARCHY_UNIQUE_NAME ON COLUMNS FROM (SELECT {filter_text} ON COLUMNS "
        "FROM [acme-demo__project1__modely]) WHERE ([Measures].[base_amount]) "
        "CELL PROPERTIES VALUE, FORMAT_STRING, LANGUAGE, BACK_COLOR, FORE_COLOR, FONT_FLAGS"
    )


def test_the_timeline_date_set_parses():
    assert not parse_mdx_expression(f"{BD}.Levels(1).AllMembers").has_error
    assert not parse_mdx_expression(f"{BD}.Levels(1).Members").has_error
    assert not parse_mdx(
        _excel_timeline_statement(_timeline("2025-12-01", "2026-02-01"))
    ).has_error


@pytest.mark.asyncio
async def test_timeline_range_across_a_year_boundary_limits_every_query(monkeypatch):
    body, router = await _run(
        monkeypatch,
        _excel_timeline_statement(_timeline("2025-12-01", "2026-02-01")),
    )
    dataset = parse_dataset(body)

    assert dataset.fault is None, dataset.fault
    # December 2025 and January 2026; 1 February is the excluded end.
    assert dataset.unames("Axis0") == [
        ("[Dimensions].[country_code].[All]",),
        (flat_member_name("[Dimensions].[country_code]", "AE"),),
        (flat_member_name("[Dimensions].[country_code]", "GB"),),
    ]
    assert dataset.grid() == [["6.0", "2.0", "4.0"]]
    assert router.sql
    for sql in router.sql:
        assert '"business_date" >= \'2025-12-01\'' in sql
        assert '"business_date" < \'2026-02-01\'' in sql


@pytest.mark.asyncio
async def test_timeline_range_with_an_inclusive_end(monkeypatch):
    body, router = await _run(
        monkeypatch,
        _excel_timeline_statement(_timeline("2025-12-01", "2026-02-01", upper="<=")),
    )

    assert parse_dataset(body).grid() == [["14.0", "2.0", "12.0"]]
    assert '"business_date" <= \'2026-02-01\'' in router.sql[0]


@pytest.mark.asyncio
async def test_timeline_range_on_a_timestamp_field_keeps_the_last_day_whole(monkeypatch):
    stamp = "[Time].[transaction_ts]"
    body, _router = await _run(
        monkeypatch,
        _excel_timeline_statement(_timeline("2025-12-01", "2026-02-01", hierarchy=stamp)),
    )

    # 31 January 17:30 is inside the range; 1 February 00:00 is not.
    assert parse_dataset(body).grid() == [["6.0", "2.0", "4.0"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_text", [
    # Any other condition is not a date range.
    f"Filter({BD}.Levels(1).AllMembers, ({BD}.CurrentMember.MemberValue>=CDate(\"2025-12-01\") "
    f"OR {BD}.CurrentMember.MemberValue<CDate(\"2026-02-01\")))",
    # One bound only.
    f"Filter({BD}.Levels(1).AllMembers, {BD}.CurrentMember.MemberValue>=CDate(\"2025-12-01\"))",
    # A literal that is not an ISO date.
    _timeline("December 2025", "2026-02-01"),
    # The bounds test two different fields.
    f"Filter({BD}.Levels(1).AllMembers, ({BD}.CurrentMember.MemberValue>=CDate(\"2025-12-01\") "
    "AND [Time].[transaction_ts].CurrentMember.MemberValue<CDate(\"2026-02-01\")))",
    # The set filtered is another field than the one tested.
    _timeline("2025-12-01", "2026-02-01",
              date_set="[country_code].[country_code].[country_code].AllMembers"),
    # A multi-level hierarchy: the current member is not one date field.
    _timeline("2025-12-01", "2026-02-01", hierarchy=QH),
])
async def test_any_other_filter_in_a_subselect_is_refused_not_ignored(monkeypatch, filter_text):
    body, router = await _run(monkeypatch, _excel_timeline_statement(filter_text))

    assert parse_dataset(body).fault is not None
    assert router.sql == []


def test_drill_through_under_a_timeline_gets_the_same_half_open_range():
    # The drill handler reads the statement after the inbound name mapping,
    # where the field is written [business_date].[business_date].
    alternatives = _range_filter_alternatives(
        _timeline(
            "2025-12-01", "2026-02-01",
            hierarchy="[business_date].[business_date]",
        ),
        _typed_dimensions(), modely_hierarchies(),
    )

    assert alternatives == [[
        {"column": "business_date", "op": "gte", "value": "2025-12-01"},
        {"column": "business_date", "op": "lt", "value": "2026-02-01"},
    ]]


# ---------------------------------------------------------------------------
# 6. The first and last date Excel asks for before it draws a Timeline
# ---------------------------------------------------------------------------

def _bounds_statement(hierarchy: str) -> str:
    """The statement real Excel sent on Insert Timeline, as logged."""
    return (
        "with\r\n member [Measures].[__XLTimeValue] as "
        f"{hierarchy}.Currentmember.membervalue \r\n\t\t"
        "set __XLNonEmptyMembers as NONEMPTY("
        f"{hierarchy}.levels(1).members, [Measures].[__XLTimeValue]) \r\n\t\t"
        "select { [Measures].[__XLTimeValue] } on 0, \r\n\t\t"
        "UNION(BOTTOMCOUNT({__XLNonEmptyMembers}, 1, [Measures].[__XLTimeValue]), \r\n\t\t"
        "TOPCOUNT({__XLNonEmptyMembers}, 1, [Measures].[__XLTimeValue]) ) on 1 \r\n\t\t"
        f"from [{CATALOG}] \r\n\t\tcell properties value"
    )


def _typed_cells(body):
    root = ET.fromstring(body).find(f".//{{{MD}}}root")
    return [
        (cell.attrib["CellOrdinal"], cell.find(f"{{{MD}}}Value").attrib.get(f"{{{XSI}}}type"),
         cell.find(f"{{{MD}}}Value").text)
        for cell in root.findall(f"{{{MD}}}CellData/{{{MD}}}Cell")
    ]


def _date_member_name(value):
    """DATE keys have the same typed identity as Discover's native date keys."""
    from datetime import date
    from src.dax.member_uname import canonical_member_uname

    return canonical_member_uname(BD, "business_date", [date.fromisoformat(value)], is_multi_level=False)


@pytest.mark.asyncio
async def test_timeline_bounds_preserve_access_denial(monkeypatch):
    from src.router_client import QueryRouterError

    async def refused(**_kwargs):
        raise QueryRouterError("Timeline access denied", 403)

    install_modely(monkeypatch, FactRouter(_FACTS), dimensions=_typed_dimensions())
    monkeypatch.setattr("src.dax.xmla_server.execute_query", refused)
    response = await execute_response(_bounds_statement(BD))
    assert response.status_code == 403, response.body
    assert parse_dataset(response.body.decode("utf-8")).fault == "Timeline access denied"


@pytest.mark.asyncio
@pytest.mark.parametrize("hierarchy", [
    "[business_date].[business_date]", "[Time].[business_date]",
])
async def test_timeline_bounds_are_the_first_and_last_date(monkeypatch, hierarchy):
    body, router = await _run(monkeypatch, _bounds_statement(hierarchy))
    data = parse_dataset(body)

    assert data.fault is None, data.fault
    assert data.unames("Axis0") == [("[Measures].[__XLTimeValue]",)]
    assert data.unames("Axis1") == [(_date_member_name("2025-11-30"),), (_date_member_name("2026-02-01"),)]
    assert _typed_cells(body) == [
        ("0", "xsd:dateTime", "2025-11-30T00:00:00"),
        ("1", "xsd:dateTime", "2026-02-01T00:00:00"),
    ]
    # Members only: no measure of the model is read to find two dates.
    assert all("SUM(" not in sql and "base_amount" not in sql for sql in router.sql)
    # Bug-10941: the first and last date are asked for as such, and the two
    # members by key. The field's whole member list is never read.
    assert sum("MIN(" in sql and "MAX(" in sql for sql in router.sql) == 1
    assert all(
        "MIN(" in sql or " IN (" in sql
        for sql in router.sql if '"business_date"' in sql
    ), router.sql


@pytest.mark.asyncio
async def test_timeline_bounds_follow_the_filter_of_the_statement(monkeypatch):
    """The same governed request as the member list, filters included: under
    a selection of one country the bounds are that country's dates."""
    statement = _bounds_statement(BD).replace(
        f"from [{CATALOG}]",
        "from (SELECT ({[Dimensions].[country_code].&[GB]}) ON COLUMNS "
        f"FROM [{CATALOG}])",
    )
    body, router = await _run(monkeypatch, statement)

    assert parse_dataset(body).fault is None
    assert [value for _o, _t, value in _typed_cells(body)] == [
        "2026-01-31T00:00:00", "2026-02-01T00:00:00",
    ]
    bounds = [sql for sql in router.sql if "MIN(" in sql]
    assert len(bounds) == 1 and "'GB'" in bounds[0]


def test_member_bounds_request_is_the_member_request_asked_for_two_values():
    from src.dax.mdx_timeline_bounds import member_bounds_sql

    sql = member_bounds_sql(
        'SELECT "d" FROM "m" WHERE "c" IN (\'x\', \'y\') GROUP BY "d" ORDER BY "d"'
    )
    # Same model and filter; the two values in place of the list.
    assert 'MIN("d") AS "first_member"' in sql and 'MAX("d") AS "last_member"' in sql
    assert 'FROM "m" WHERE "c" IN (\'x\', \'y\')' in sql
    assert "GROUP BY" not in sql and "ORDER BY" not in sql
    # Anything that is not one field's member list is refused, not guessed.
    for other in (
        'SELECT "d", "e" FROM "m" GROUP BY "d", "e"',
        'SELECT "d", SUM("v") AS "v" FROM "m" GROUP BY "d"',
        'SELECT SUM("v") AS "v" FROM "m"',
        'SELECT "d" FROM "m" GROUP BY "d" HAVING SUM("v") > 1',
        'SELECT "d" FROM "m" GROUP BY "d" LIMIT 5',
    ):
        with pytest.raises(ValueError):
            member_bounds_sql(other)


def test_timeline_bound_members_are_addressed_by_their_typed_key():
    """The two bound members are asked for by the key the field declares.

    Covers Bug-14167: the bounds are read by the field's declared type and the
    members are written by the shared key producer, so a date or timestamp key
    reads back as that date or timestamp, not as text.
    """
    from datetime import date, datetime
    from decimal import Decimal

    from src.dax.mdx_timeline_bounds import member_request_field
    from src.dax.member_uname import member_key_reference, parse_member_uname
    from src.dax.mdx_execute import normalize_declared_member_rows

    assert member_request_field('SELECT "business_date" FROM "m" GROUP BY "business_date"') == "business_date"
    row = normalize_declared_member_rows(
        ["first_member", "last_member"],
        [{"first_member": "2025-11-30", "last_member": "2026-02-01"}],
        _typed_dimensions(),
        {"first_member": "business_date", "last_member": "business_date"},
    )[0]
    assert row == {"first_member": date(2025, 11, 30), "last_member": date(2026, 2, 1)}
    for key in (date(2025, 11, 30), datetime(2025, 11, 30, 23, 59, 59), "2025-11-30", Decimal("5")):
        hierarchy, _level, grammar, keys = parse_member_uname(member_key_reference(BD, [key]))
        assert (hierarchy, grammar, keys) == (BD, "key", [key])
        assert type(keys[0]) is type(key)


@pytest.mark.asyncio
async def test_timeline_bounds_of_a_timestamp_field_keep_the_time(monkeypatch):
    from datetime import datetime

    from src.dax.member_uname import canonical_member_uname

    hierarchy = "[Time].[transaction_ts]"
    body, _ = await _run(monkeypatch, _bounds_statement(hierarchy))
    data = parse_dataset(body)

    assert data.fault is None, data.fault
    assert _typed_cells(body) == [
        ("0", "xsd:dateTime", "2025-11-30T23:59:59"),
        ("1", "xsd:dateTime", "2026-02-01T00:00:00"),
    ]
    assert data.unames("Axis1") == [
        (canonical_member_uname(hierarchy, "transaction_ts", [key], is_multi_level=False),)
        for key in (datetime(2025, 11, 30, 23, 59, 59), datetime(2026, 2, 1))
    ]


@pytest.mark.asyncio
async def test_timeline_bounds_of_a_field_that_is_not_a_date_are_refused(monkeypatch):
    body, _ = await _run(monkeypatch, _bounds_statement("[Dimensions].[country_code]"))

    fault = parse_dataset(body).fault
    assert fault and "no members with a date value" in fault


def test_other_member_value_statements_are_not_timeline_bounds():
    from src.dax.mdx_timeline_bounds import match_timeline_bounds_statement

    statement = _bounds_statement(BD)
    assert match_timeline_bounds_statement(statement) is not None
    # Top 2, another measure as the ranking value, a different set: not this.
    assert match_timeline_bounds_statement(statement.replace("}, 1, ", "}, 2, ")) is None
    assert match_timeline_bounds_statement(statement.replace(
        "TOPCOUNT({__XLNonEmptyMembers}, 1, [Measures].[__XLTimeValue])",
        "TOPCOUNT({__XLNonEmptyMembers}, 1, [Measures].[base_amount])",
    )) is None
    assert match_timeline_bounds_statement(statement.replace(
        f"NONEMPTY({BD}.levels(1).members", "NONEMPTY([Dimensions].[country_code].levels(1).members",
    )) is None
