"""Integration tests for the XMLA DRILLTHROUGH handler.

Tests ``handle_drillthrough`` by mocking the router client call
(``execute_drill_through``).
Verifies: the detail-rows request (no hierarchy chosen), MAXROWS handling,
column augmentation, Rowset format, trimmed-rows warning, error cases.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, patch
from xml.sax.saxutils import escape

import pytest
from defusedxml import ElementTree as ET
from shared.typed_member_ref import JSON_NULL_MEMBER

from src.dax.cube_model import build_cube_dimensions, hierarchy_unique_name_for
from src.dax.drillthrough_handler import (
    DrillThroughResolutionError,
    _extract_grouping_levels,
    _extract_measure_name,
    _member_parts_to_groupings,
    _ref_to_groupings,
    handle_drillthrough,
)
from src.dax.member_uname import canonical_member_uname
from src.dax.ts_mdx_parser import MdxSegment, parse_mdx

_async = pytest.mark.asyncio


def _segments(*parts: str) -> tuple[MdxSegment, ...]:
    """Typed reference segments; a part written ``&k`` is the key segment ``&[k]``."""
    return tuple(
        MdxSegment("key", part[1:], False) if part.startswith("&")
        else MdxSegment("name", part, index > 0)
        for index, part in enumerate(parts)
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_MEASURES_META = [
    {"id": "meas-001", "name": "amount", "default_agg": "sum"},
    {"id": "meas-002", "name": "Sales", "default_agg": "sum"},
]

_DIMENSIONS_META = [
    {"name": "year", "display_name": "Year"},
    {"name": "month", "display_name": "Month"},
    {"name": "region", "display_name": "Region"},
    {"name": "day", "display_name": "Day"},
]

_HIERARCHY_DEFS = [
    {
        "name": "business_date",
        "levels": [
            {"ordinal": 0, "name": "Year", "key_attribute": {"id": "col-year", "source": "physical_column"}},
            {"ordinal": 1, "name": "Month", "key_attribute": {"id": "col-month", "source": "physical_column"}},
            {"ordinal": 2, "name": "Day", "key_attribute": {"id": "col-day", "source": "physical_column"}},
        ],
    }
]

_DIMS_WITH_IDS = [
    {"name": "year", "display_name": "Year", "source_column_id": "col-year"},
    {"name": "month", "display_name": "Month", "source_column_id": "col-month"},
    {"name": "day", "display_name": "Day", "source_column_id": "col-day"},
    {"name": "region", "display_name": "Region"},
]


def _drill_through_response(
    *,
    columns=None,
    rows=None,
    has_more=False,
    drill_mode="hierarchy",
    hierarchy_path=None,
):
    return {
        "columns": columns or ["month", "amount"],
        "rows": rows or [{"month": 1, "amount": 100}],
        "page": {"cursor": "c0", "next_cursor": "c1" if has_more else None, "has_more": has_more},
        "drill_mode": drill_mode,
        "drill_dimension": {"id": "dim-month", "name": "month", "display_name": "Month"},
        "hierarchy_path": hierarchy_path or [],
        "drillable_hierarchies": [],
        "route_type": "source",
        "execution_ms": 42,
    }


# ---------------------------------------------------------------------------
# Step down one hierarchy, or return the detail rows
# ---------------------------------------------------------------------------

_STEP_HIERARCHIES = [
    {
        "id": "hier-calendar", "name": "Calendar",
        "levels": [
            {"ordinal": 0, "name": "Year", "key_attribute": {"id": "col-year", "source": "physical_column"}},
            {"ordinal": 1, "name": "Month", "key_attribute": {"id": "col-month", "source": "physical_column"}},
            {"ordinal": 2, "name": "Day", "key_attribute": {"id": "col-day", "source": "physical_column"}},
        ],
    },
    {
        # Declared before "Calendar" by name and sharing its Year level: a
        # pick by name or by order would land here.
        "id": "hier-a-fiscal", "name": "A Fiscal",
        "levels": [
            {"ordinal": 0, "name": "Year", "key_attribute": {"id": "col-year", "source": "physical_column"}},
            {"ordinal": 1, "name": "Period", "key_attribute": {"id": "col-period", "source": "physical_column"}},
        ],
    },
    {
        "id": "hier-geography", "name": "Geography",
        "levels": [
            {"ordinal": 0, "name": "Country", "key_attribute": {"id": "col-country", "source": "physical_column"}},
            {"ordinal": 1, "name": "City", "key_attribute": {"id": "col-city", "source": "physical_column"}},
        ],
    },
]
_STEP_DIMENSIONS = [
    {"name": "year", "source_column_id": "col-year"},
    {"name": "month", "source_column_id": "col-month"},
    {"name": "day", "source_column_id": "col-day"},
    {"name": "period", "source_column_id": "col-period"},
    {"name": "country", "source_column_id": "col-country"},
    {"name": "city", "source_column_id": "col-city"},
    {"name": "region"},
]

_STEP_MEMBERS = [
    ("Calendar", "Year", [2026]),
    ("Calendar", "Month", [2026, 1]),
    ("Calendar", "Day", [2026, 1, 15]),
    ("A Fiscal", "Year", [2026]),
    ("Geography", "Country", ["GB"]),
    ("Geography", "City", ["GB", "London"]),
    ("region", None, ["EMEA"]),
]


def _member_lookup(dimensions, hierarchies, members):
    wire_names = {
        (dim["name"], dim["source"] == "hierarchy"): hierarchy_unique_name_for(dim)
        for dim in build_cube_dimensions(dimensions, hierarchies)
    }
    tuples = []
    for name, level, keys in members:
        hierarchy = wire_names[name, level is not None]
        uname = canonical_member_uname(hierarchy, level or name, keys, is_multi_level=level is not None)
        tuples.append(
            f"<Tuple><Member><UName>{escape(uname)}</UName>"
            f"<LName>{escape(hierarchy)}.[{escape(level or name)}]</LName></Member></Tuple>"
        )
    body = (
        '<root xmlns="urn:schemas-microsoft-com:xml-analysis:mddataset">'
        '<Axes><Axis name="Axis0"><Tuples>' + "".join(tuples) +
        '</Tuples></Axis></Axes></root>'
    )

    async def execute_members(_statement):
        return body

    return execute_members


async def _drill_request(
    where: str, *, warnings_out: list | None = None, dimensions: list | None = None,
    execute_members=None,
) -> dict:
    """What the gateway asks the query router for a cell. The result carries
    no warning unless the caller collects them in ``warnings_out``."""
    captured: dict = {}

    async def _fake_drill_through(measure_id, grouping_levels, jwt_token, **kwargs):
        captured.update(kwargs, grouping_levels=grouping_levels)
        return _drill_through_response(drill_mode="leaf")

    statement = "DRILLTHROUGH MAXROWS 1000 SELECT FROM [modely] WHERE " + where
    dimensions = _STEP_DIMENSIONS if dimensions is None else dimensions
    with patch("src.dax.drillthrough_handler.execute_drill_through",
               new=_fake_drill_through):
        _xml, warnings, _next = await handle_drillthrough(
            parse_mdx(statement), "acme", "jwt",
            _MEASURES_META, dimensions, _STEP_HIERARCHIES,
            execute_members=execute_members or _member_lookup(dimensions, _STEP_HIERARCHIES, _STEP_MEMBERS),
        )
    if warnings_out is None:
        assert warnings == []
    else:
        warnings_out.extend(warnings)
    return captured


@_async
@pytest.mark.parametrize(("where", "hierarchy_id"), [
    # Excel's wire form for a month cell of a date hierarchy.
    ("(([Measures].[amount],[Time].[Calendar].[Month].&[2026]&[1]))", "hier-calendar"),
    # The year of the hierarchy that is NOT first by name or order.
    ("(([Measures].[amount],[Time].[Calendar].[Year].&[2026]))", "hier-calendar"),
    # The same year named through the other hierarchy steps that one down.
    ("(([Measures].[amount],[Time].[A Fiscal].[Year].&[2026]))", "hier-a-fiscal"),
    # A plain attribute beside the hierarchy member does not change the answer.
    ("(([Measures].[amount],[Time].[Calendar].[Year].&[2026],[region].[region].&[EMEA]))",
     "hier-calendar"),
    # Two hierarchies in the tuple, one of them at its lowest level.
    ("(([Measures].[amount],[Time].[Calendar].[Year].&[2026],"
     "[Hierarchies].[Geography].[City].&[GB]&[London]))", "hier-calendar"),
])
async def test_a_cell_on_one_steppable_hierarchy_steps_that_hierarchy_down(where, hierarchy_id):
    """Exactly one hierarchy has a member in the cell's tuple with a level
    below it: the gateway asks for the next level of that hierarchy, the one
    the tuple names, never one found by name or order."""
    request = await _drill_request(where)
    assert request["hierarchy_id"] == hierarchy_id
    assert "detail_rows" not in request


@_async
@pytest.mark.parametrize("where", [
    # the grand total: no member at all
    "([Measures].[amount])",
    # a plain attribute
    "(([Measures].[amount],[region].[region].&[EMEA]))",
    # the lowest level of its hierarchy
    "(([Measures].[amount],[Time].[Calendar].[Day].&[2026]&[1]&[15]))",
    # the (All) member is above every level
    "(([Measures].[amount],[Time].[Calendar].[All]))",
])
async def test_a_cell_with_no_steppable_hierarchy_gets_detail_rows(where):
    """No hierarchy member, or a member at the lowest level: the rows behind
    the cell, with no notice. Their columns are the query router's rule
    (Bug-11005)."""
    request = await _drill_request(where)
    assert request["detail_rows"] is True
    assert "hierarchy_id" not in request


@_async
async def test_a_cell_on_several_steppable_hierarchies_gets_detail_rows_and_says_why():
    """Two hierarchies that could both be stepped down: none is picked, the
    rows behind the cell are returned, and the result's warnings say that the
    cell is on more than one hierarchy and name them (owner decision)."""
    warnings: list[str] = []
    request = await _drill_request(
        "(([Measures].[amount],[Time].[Calendar].[Year].&[2026],"
        "[Hierarchies].[Geography].[Country].&[GB]))",
        warnings_out=warnings,
    )
    assert request["detail_rows"] is True
    assert "hierarchy_id" not in request
    assert len(warnings) == 1
    assert "on more than one hierarchy (Calendar, Geography)" in warnings[0]
    assert "detail rows are shown" in warnings[0]


def test_the_step_down_decision_is_made_in_one_place():
    """Exactly one candidate is stepped down; none or several is detail rows,
    whatever their names or order."""
    from src.dax.drillthrough_handler import _step_down_hierarchy

    assert _step_down_hierarchy([]) is None
    assert _step_down_hierarchy(["b"]) == "b"
    assert _step_down_hierarchy(["a", "b"]) is None
    assert _step_down_hierarchy(["b", "a"]) is None


@_async
@pytest.mark.parametrize(("value", "data_type", "wire_value"), [
    (None, "text", None),
    ("", "text", ""),
    ("(blank)", "text", "(blank)"),
    ("42", "text", "42"),
    (Decimal("9007199254740993.25000000000000001"), "numeric",
     "9007199254740993.25000000000000001"),
    (date(2026, 10, 31), "date", "2026-10-31"),
    (JSON_NULL_MEMBER, "jsonb", "null"),
    ({"amount": Decimal("1.00000000000000001")}, "jsonb",
     '{"amount":1.00000000000000001}'),
    (True, "jsonb", "true"),
    (True, "boolean", True),
])
async def test_discovered_typed_members_drill_with_their_distinct_source_values(
    value, data_type, wire_value,
):
    """Bug-12119, Bug-12125, Bug-11811: echo the discovered identity, not its caption."""
    from src.dax.mdschema import _rows_members
    from src.dax.member_uname import parse_member_uname

    dimension = {"name": "region", "data_type": data_type}
    hierarchy = hierarchy_unique_name_for(dimension)
    values = [None, "", "(blank)"]
    if value not in values:
        values.append(value)
    members = _rows_members(
        catalog="acme__project__modely", measures=[], dimensions=[dimension],
        restrictions={"HIERARCHY_UNIQUE_NAME": [hierarchy]},
        member_data={"region": {"members": [
            {"name": "(blank)", "key_path": [key], "caption": "(blank)"}
            for key in values
        ]}},
    )
    members = [member for member in members if member["MEMBER_TYPE"] == "1"]
    assert len({member["MEMBER_UNIQUE_NAME"] for member in members}) == len(values)
    selected = next(
        member for member in members
        if parse_member_uname(member["MEMBER_UNIQUE_NAME"])[3] == [value]
    )
    uname = selected["MEMBER_UNIQUE_NAME"]

    async def execute_members(_statement):
        return (
            '<root xmlns="urn:schemas-microsoft-com:xml-analysis:mddataset">'
            '<Axes><Axis name="Axis0"><Tuples><Tuple><Member>'
            f"<UName>{escape(uname)}</UName>"
            f"<LName>{escape(selected['LEVEL_UNIQUE_NAME'])}</LName>"
            "</Member></Tuple></Tuples></Axis></Axes></root>"
        )

    request = await _drill_request(
        f"([Measures].[amount],{uname})",
        dimensions=[*(_STEP_DIMENSIONS[:-1]), dimension],
        execute_members=execute_members,
    )
    assert request["grouping_levels"] == [{"column": "region", "value": wire_value}]


@_async
@pytest.mark.parametrize("empty", [False, True])
async def test_drill_types_follow_return_order_and_added_coordinates(empty):
    from decimal import Decimal
    from defusedxml import ElementTree as ET

    async def drill(*_args, **_kwargs):
        return {
            "columns": ["day", "amount"],
            "rows": [] if empty else [{"day": 2, "amount": Decimal("12.123456789012345678")}],
            "column_types": {"year": "integer", "day": "integer", "amount": "numeric(38,18)"},
            "hierarchy_path": [{"level_name": "Year", "dimension_name": "year", "value": 2026}],
        }

    parsed = parse_mdx(
        "DRILLTHROUGH SELECT FROM [modely] WHERE ([Measures].[amount]) "
        "RETURN [Measures].[amount], [Calendar].[Year], [Calendar].[Day]"
    )
    with patch("src.dax.drillthrough_handler.execute_drill_through", new=drill):
        xml, _, _ = await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _STEP_DIMENSIONS, _STEP_HIERARCHIES,
        )
    root = ET.fromstring(xml)
    xs = "{http://www.w3.org/2001/XMLSchema}"
    fields = root.find(f".//{xs}complexType[@name='row']/{xs}sequence")
    assert [(f.attrib["name"], f.attrib["type"]) for f in fields] == [
        ("amount", "xs:decimal"), ("year", "xs:integer"), ("day", "xs:integer"),
    ]
    rows = root.findall(".//{urn:schemas-microsoft-com:xml-analysis:rowset}row")
    assert len(rows) == (0 if empty else 1)
    if rows:
        assert [c.text for c in rows[0]] == ["12.123456789012345678", "2026", "2"]


@_async
async def test_a_step_down_puts_the_cell_coordinates_in_front_of_the_next_level():
    """The stepped-down rows carry the cell's own coordinates, then the next
    level and the measure, as before."""
    async def _fake_drill_through(measure_id, grouping_levels, jwt_token, **kwargs):
        return _drill_through_response(
            columns=["day", "amount"],
            rows=[{"day": 1, "amount": 10}, {"day": 2, "amount": 20}],
            hierarchy_path=[
                {"level_name": "Month", "dimension_name": "month", "value": 1},
                {"level_name": "Year", "dimension_name": "year", "value": 2026},
            ],
        )

    statement = (
        "DRILLTHROUGH MAXROWS 1000 SELECT FROM [modely] WHERE "
        "(([Measures].[amount],[Time].[Calendar].[Month].&[2026]&[1]))"
    )
    with patch("src.dax.drillthrough_handler.execute_drill_through",
               new=_fake_drill_through):
        xml, _warnings, _next = await handle_drillthrough(
            parse_mdx(statement), "acme", "jwt",
            _MEASURES_META, _STEP_DIMENSIONS, _STEP_HIERARCHIES,
            execute_members=_member_lookup(_STEP_DIMENSIONS, _STEP_HIERARCHIES, _STEP_MEMBERS),
        )
    first_row = xml[xml.index("<row>"):xml.index("</row>")]
    assert [first_row.index(f"<{name}") for name in ("month", "year", "day", "amount")] == sorted(
        first_row.index(f"<{name}") for name in ("month", "year", "day", "amount")
    )
    assert xml.count("<row>") == 2


# ---------------------------------------------------------------------------
# MAXROWS
# ---------------------------------------------------------------------------

@_async
async def test_maxrows_passed_as_limit():
    parsed = parse_mdx(
        "DRILLTHROUGH MAXROWS 50 "
        "SELECT {[Measures].[amount]} ON COLUMNS FROM [modely]"
    )
    captured = {}

    async def _fake_drill_through(measure_id, grouping_levels, jwt_token, **kwargs):
        captured["limit"] = kwargs.get("limit")
        return _drill_through_response()

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through",
              new=_fake_drill_through),
    ):
        await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _DIMS_WITH_IDS, _HIERARCHY_DEFS,
        )

    assert captured["limit"] == 50


@_async
async def test_no_maxrows_passes_none_limit():
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modely]"
    )
    captured = {}

    async def _fake_drill_through(measure_id, grouping_levels, jwt_token, **kwargs):
        captured["limit"] = kwargs.get("limit")
        return _drill_through_response()

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through",
              new=_fake_drill_through),
    ):
        await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _DIMS_WITH_IDS, _HIERARCHY_DEFS,
        )

    assert captured["limit"] is None


# ---------------------------------------------------------------------------
# Trimmed-rows warning
# ---------------------------------------------------------------------------

@_async
async def test_trimmed_rows_report_the_router_page_size():
    """Bug-14162."""
    parsed = parse_mdx(
        "DRILLTHROUGH MAXROWS 100 "
        "SELECT {[Measures].[amount]} ON COLUMNS FROM [modely]"
    )

    page = _drill_through_response(has_more=True)
    with (
        patch("src.dax.drillthrough_handler.execute_drill_through",
              new=AsyncMock(return_value=page)),
    ):
        xml, warnings, _next = await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _DIMS_WITH_IDS, _HIERARCHY_DEFS,
        )

    assert xml.count("<row>") == 1 and _next == page["page"]["next_cursor"]
    assert warnings == [f"Result truncated to {len(page['rows'])} rows."]


@_async
async def test_no_warning_when_all_rows_returned():
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modely]"
    )

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through",
              new=AsyncMock(return_value=_drill_through_response(has_more=False))),
    ):
        xml, warnings, _next = await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _DIMS_WITH_IDS, _HIERARCHY_DEFS,
        )

    assert warnings == []


# ---------------------------------------------------------------------------
# Column augmentation with hierarchy path
# ---------------------------------------------------------------------------

@_async
async def test_columns_augmented_with_hierarchy_ancestors():
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS "
        "FROM [modely] WHERE ([Date].[Year].&[2025])"
    )
    path = [{"level_name": "Year", "dimension_name": "year", "value": 2025}]

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through",
              new=AsyncMock(return_value=_drill_through_response(
                  columns=["month", "amount"],
                  rows=[{"month": 1, "amount": 100}],
                  hierarchy_path=path,
              ))),
    ):
        xml, warnings, _next = await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _DIMS_WITH_IDS, _HIERARCHY_DEFS,
            execute_members=_member_lookup(_DIMS_WITH_IDS, _HIERARCHY_DEFS, [("year", None, [2025])]),
        )

    assert 'name="year"' in xml
    assert 'name="month"' in xml
    assert 'name="amount"' in xml


# ---------------------------------------------------------------------------
# Rowset format (not MDDataSet)
# ---------------------------------------------------------------------------

@_async
async def test_response_is_rowset_not_mddataset():
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modely]"
    )

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through",
              new=AsyncMock(return_value=_drill_through_response())),
    ):
        xml, _w, _next = await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _DIMS_WITH_IDS, _HIERARCHY_DEFS,
        )

    assert "<row>" in xml
    assert "MDDataSet" not in xml
    assert "urn:schemas-microsoft-com:xml-analysis:rowset" in xml


# ---------------------------------------------------------------------------
# Error cases
# ---------------------------------------------------------------------------

@_async
async def test_measure_not_found_raises():
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[nonexistent]} ON COLUMNS FROM [modely]"
    )

    with pytest.raises(ValueError, match="not found"):
        await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _DIMS_WITH_IDS, _HIERARCHY_DEFS,
        )


@_async
async def test_no_measure_on_columns_raises():
    parsed = parse_mdx("DRILLTHROUGH SELECT FROM [modely]")

    with pytest.raises(ValueError, match="no measure"):
        await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _DIMS_WITH_IDS, _HIERARCHY_DEFS,
        )


# ---------------------------------------------------------------------------
# Persona passthrough
# ---------------------------------------------------------------------------

@_async
async def test_persona_id_passed_to_drill_through():
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modely]"
    )
    captured = {}

    async def _fake_drill_through(measure_id, grouping_levels, jwt_token, **kwargs):
        captured["persona_id"] = kwargs.get("persona_id")
        return _drill_through_response()

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through",
              new=_fake_drill_through),
    ):
        await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _DIMS_WITH_IDS, _HIERARCHY_DEFS,
            persona_id="persona-xyz",
        )

    assert captured["persona_id"] == "persona-xyz"


# ---------------------------------------------------------------------------
# Grouping level extraction
# ---------------------------------------------------------------------------

def test_extract_grouping_from_where():
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS "
        "FROM [modely] WHERE ([Date].[Year].&[2025])"
    )
    levels = _extract_grouping_levels(parsed, _DIMS_WITH_IDS, _HIERARCHY_DEFS)
    assert len(levels) >= 1
    year_entries = [l for l in levels if l["column"] == "year"]
    assert len(year_entries) == 1
    assert year_entries[0]["value"] == 2025


def test_extract_grouping_from_rows_axis():
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS, "
        "{[Date].[Year].&[2025]} ON ROWS FROM [modely]"
    )
    levels = _extract_grouping_levels(parsed, _DIMS_WITH_IDS, _HIERARCHY_DEFS)
    year_entries = [l for l in levels if l["column"] == "year"]
    assert len(year_entries) == 1
    assert year_entries[0]["value"] == 2025


def test_extract_grouping_from_where_multiple():
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS "
        "FROM [modely] WHERE ([Date].[Year].&[2025], [region].[region].&[US])"
    )
    levels = _extract_grouping_levels(parsed, _DIMS_WITH_IDS, _HIERARCHY_DEFS)
    columns = {l["column"] for l in levels}
    assert "year" in columns


def test_extract_grouping_unresolvable_member_fails_loud():
    """Bug-3622: a WHERE-tuple member naming a non-existent level/dimension must
    fault rather than silently drop the filter and widen the drill rows."""
    from src.dax.drillthrough_handler import DrillThroughResolutionError

    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS "
        "FROM [modely] WHERE ([Nonexistent].[Nonexistent].&[X])"
    )
    with pytest.raises(DrillThroughResolutionError):
        _extract_grouping_levels(parsed, _DIMS_WITH_IDS, _HIERARCHY_DEFS)


def test_extract_grouping_measures_ref_skipped_not_faulted():
    """Bug-3622: a ``[Measures]`` ref in the WHERE tuple is a measure context,
    not a grouping filter — it must be skipped, never faulted."""
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS "
        "FROM [modely] WHERE ([Date].[Year].&[2025], [Measures].[amount])"
    )
    levels = _extract_grouping_levels(parsed, _DIMS_WITH_IDS, _HIERARCHY_DEFS)
    columns = {l["column"] for l in levels}
    assert "year" in columns
    assert "amount" not in columns


def test_extract_grouping_where_key_with_escaped_bracket():
    """Bug-1056: a WHERE member key containing ``]`` (escaped ``]]``) must not
    truncate at the first ``]`` — the full key ``A]B`` must reach the filter."""
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS "
        "FROM [modely] WHERE ([region].[region].&[A]]B])"
    )
    levels = _extract_grouping_levels(parsed, _DIMS_WITH_IDS, _HIERARCHY_DEFS)
    region_entries = [l for l in levels if l["column"] == "region"]
    assert len(region_entries) == 1
    assert region_entries[0]["value"] == "A]B"


# ---------------------------------------------------------------------------
# _member_parts_to_groupings
# ---------------------------------------------------------------------------

def test_member_parts_simple():
    dim_names = {"year": {}, "region": {}}
    result = _ref_to_groupings(
        _segments("Date", "Year", "&2025"), dim_names, {},
    )
    assert result == [] or result[0]["value"] == 2025


def test_member_parts_direct_dim():
    dim_names = {"region": {}}
    result = _ref_to_groupings(
        _segments("region", "&US"), dim_names, {},
    )
    assert result == [{"column": "region", "value": "US"}]


# ---------------------------------------------------------------------------
# Composite key paths (B8 round-3, Bug-1049): the deepest key filters the
# named level, ancestor keys filter their own level dims. The tuple echoed
# by Excel on double-click of a subtotal-pivot cell must drill the EXACT
# clicked member, not its ancestor.
# ---------------------------------------------------------------------------

_HIER_LEVEL_TO_DIM = {
    "business_date": {"year": "year", "month": "month", "day": "day"},
}


def test_member_parts_composite_deepest_key_filters_named_level():
    dim_names = {"year": {}, "month": {}, "day": {}}
    result = _ref_to_groupings(
        _segments("Date", "business_date", "Month", "&2025", "&4"),
        dim_names, _HIER_LEVEL_TO_DIM,
    )
    assert {"column": "month", "value": 4} in result
    assert {"column": "year", "value": 2025} in result
    assert len(result) == 2
    # The named level's filter comes first (deepest key — the clicked member).
    assert result[0] == {"column": "month", "value": 4}


def test_member_parts_composite_no_level_positional():
    dim_names = {"year": {}, "month": {}, "day": {}}
    result = _ref_to_groupings(
        _segments("Date", "business_date", "&2025", "&4"),
        dim_names, _HIER_LEVEL_TO_DIM,
    )
    assert {"column": "month", "value": 4} in result
    assert {"column": "year", "value": 2025} in result
    assert len(result) == 2


def test_member_parts_composite_deeper_than_hierarchy_is_refused():
    dim_names = {"year": {}, "month": {}, "day": {}}
    with pytest.raises(ValueError, match="complete hierarchy path"):
        _ref_to_groupings(
            _segments("Date", "business_date", "Year", "&X", "&2025"),
            dim_names, _HIER_LEVEL_TO_DIM,
        )


def test_member_parts_single_key_at_the_root():
    dim_names = {"year": {}, "month": {}, "day": {}}
    result = _ref_to_groupings(
        _segments("Date", "business_date", "Year", "&2025"),
        dim_names, _HIER_LEVEL_TO_DIM,
    )
    assert result == [{"column": "year", "value": 2025}]


@_async
@pytest.mark.parametrize("member", [
    "[Date].[business_date].[Month].&[4]",
    "[business_date].[Month].&[4]",
    "[Date].[business_date].[Month].[4]",
])
async def test_drill_refuses_a_child_without_its_ancestor(member):
    parsed = parse_mdx(f"DRILLTHROUGH SELECT FROM [modely] WHERE ([Measures].[amount], {member})")
    with patch("src.dax.drillthrough_handler.execute_drill_through", new_callable=AsyncMock) as execute:
        with pytest.raises(DrillThroughResolutionError, match="complete hierarchy path"):
            await handle_drillthrough(
                parsed, "acme", "jwt", _MEASURES_META, _DIMS_WITH_IDS, _HIERARCHY_DEFS,
            )
    execute.assert_not_awaited()


@_async
async def test_drill_refuses_a_range_with_incomplete_child_endpoints():
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT FROM (SELECT "
        "{[Date].[business_date].[Month].&[4]:[Date].[business_date].[Month].&[6]} "
        "ON 0 FROM [modely]) WHERE ([Measures].[amount])"
    )
    with patch("src.dax.drillthrough_handler.execute_drill_through", new_callable=AsyncMock) as execute:
        with pytest.raises(DrillThroughResolutionError, match="complete hierarchy path"):
            await handle_drillthrough(
                parsed, "acme", "jwt", _MEASURES_META, _DIMS_WITH_IDS, _HIERARCHY_DEFS,
            )
    execute.assert_not_awaited()


def test_extract_grouping_composite_where_tuple():
    """Reviewer's mandated shape: full composite tuple in WHERE."""
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS "
        "FROM [modely] WHERE ([Date].[business_date].[Month].&[2025]&[4], "
        "[region].[region].&[US])"
    )
    levels = _extract_grouping_levels(parsed, _DIMS_WITH_IDS, _HIERARCHY_DEFS)
    assert {"column": "month", "value": 4} in levels
    assert {"column": "year", "value": 2025} in levels
    assert {"column": "region", "value": "US"} in levels
    assert len(levels) == 3


def test_extract_grouping_composite_rows_axis():
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS, "
        "{[Date].[business_date].[Month].&[2026]&[4]} ON ROWS FROM [modely]"
    )
    levels = _extract_grouping_levels(parsed, _DIMS_WITH_IDS, _HIERARCHY_DEFS)
    assert {"column": "month", "value": 4} in levels
    assert {"column": "year", "value": 2026} in levels
    assert len(levels) == 2


@pytest.mark.parametrize("missing", ["year", "month"])
def test_drill_refuses_a_composite_coordinate_with_a_missing_ancestor(missing):
    """Bug-13508."""
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON 0 FROM [modely] "
        "WHERE ([Date].[business_date].[Day].&[2025]&[4]&[17])"
    )
    dimensions = [dimension for dimension in _DIMS_WITH_IDS if dimension["name"] != missing]
    with pytest.raises(ValueError, match="complete hierarchy path"):
        _extract_grouping_levels(parsed, dimensions, _HIERARCHY_DEFS)


def test_extract_grouping_dedupes_where_and_rows():
    """The same member in WHERE and ROWS yields one filter, not two."""
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS, "
        "{[Date].[business_date].[Month].&[2025]&[4]} ON ROWS "
        "FROM [modely] WHERE ([Date].[business_date].[Month].&[2025]&[4])"
    )
    levels = _extract_grouping_levels(parsed, _DIMS_WITH_IDS, _HIERARCHY_DEFS)
    # Bug-6662: lossless coercion preserves clean integers (BigQuery needs them).
    assert levels.count({"column": "month", "value": 4}) == 1
    assert levels.count({"column": "year", "value": 2025}) == 1
    assert len(levels) == 2


# ---------------------------------------------------------------------------
# Bug-6662: _parse_value must not corrupt zero-padded / typed member keys
# ---------------------------------------------------------------------------


def test_parse_value_preserves_zero_padded_key_bug6662():
    """Bug-6662: '007' must stay '007', not become 7 (which would filter
    on the wrong value and return empty/wrong drill-through rows)."""
    from src.dax.drillthrough_handler import _parse_value

    assert _parse_value("007") == "007"
    assert _parse_value("0042") == "0042"
    assert _parse_value("00") == "00"


def test_parse_value_preserves_scientific_notation_key_bug6662():
    """Bug-6662: '1e5' must stay '1e5', not become 100000.0."""
    from src.dax.drillthrough_handler import _parse_value

    assert _parse_value("1e5") == "1e5"
    assert _parse_value("2E10") == "2E10"


def test_parse_value_coerces_clean_integers_losslessly():
    """Bug-6662: clean integer strings still coerce (BigQuery needs numeric
    literals for INT64 columns). The lossless round-trip (str(int(x)) == x)
    ensures no leading zeros are dropped."""
    from src.dax.drillthrough_handler import _parse_value

    assert _parse_value("2025") == 2025
    assert _parse_value("4") == 4
    assert _parse_value("-1") == -1
    assert _parse_value("0") == 0


# ---------------------------------------------------------------------------
# Bug-8047 (XMLA surface) — the grand-total (All) coordinate must drop the
# filter, not filter ON the literal string "(All)".
#
# Registry Bug-8047 was raised against the WEB PIVOT (already fixed there:
# PivotGrid total-cell drill coordinates + drill.test.ts REST contract). The
# XMLA/Excel path had the same class of defect and no coverage at all: an
# (All) member arriving in the DRILLTHROUGH slicer became an ordinary caption
# member, producing a filter that matches no row.
#
# Test escape: every existing grouping-level test uses key-form members
# (``&[2025]``); no test ever sent a caption-form (All) member, so the
# caption branch was never exercised with the one token that means "no
# filter". Guard: the cases below. Tier: T1.
# ---------------------------------------------------------------------------

_GEO_DIMS = [
    {"name": "region", "display_name": "Region", "source_column_id": "col-region"},
    {"name": "city", "display_name": "City", "source_column_id": "col-city"},
]

_GEO_HIERARCHY = [
    {
        "name": "geo",
        "levels": [
            {"ordinal": 0, "name": "Region",
             "key_attribute": {"id": "col-region", "source": "physical_column"}},
            {"ordinal": 1, "name": "City",
             "key_attribute": {"id": "col-city", "source": "physical_column"}},
        ],
    }
]


@pytest.mark.parametrize(
    "member",
    [
        "[geo].[geo].[(All)]",   # SSAS LEVEL_UNIQUE_NAME form
        "[geo].[geo].[All]",     # SSAS MEMBER_UNIQUE_NAME form
        "[geo].[geo].[(all)]",   # client-lower-cased (Bug-5519 r2 evidence)
        "[geo].[geo].[ALL]",
        "[geo].[(All)]",         # two-part form Excel also emits
        "[geo].[All]",
    ],
)
def test_all_member_slicer_produces_no_filter_bug8047(member):
    """A grand-total coordinate must contribute ZERO grouping levels.

    Before the fix this produced ``{"column": "geo"/"region", "value":
    "(All)"}`` (a filter matching no row) or raised
    DrillThroughResolutionError, so the grand-total cell was undrillable.
    """
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS "
        f"FROM [modely] WHERE ({member})"
    )
    assert _extract_grouping_levels(parsed, _GEO_DIMS, _GEO_HIERARCHY) == []


def test_all_member_does_not_suppress_sibling_filters_bug8047():
    """Only the (All) dimension loses its filter; every other member in the
    same slicer tuple keeps its exact value.

    Both members are caption-form on purpose so both travel the same
    ``where_members`` branch the (All) skip lives on — a mixed key/caption
    tuple never reaches it, because the key-form regex short-circuits the
    fallback.
    """
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modely] "
        "WHERE ([geo].[geo].[(All)], [geo].[Region].[Europe])"
    )
    levels = _extract_grouping_levels(parsed, _GEO_DIMS, _GEO_HIERARCHY)
    assert levels == [{"column": "region", "value": "Europe"}]


def test_key_form_all_member_keeps_its_filter_bug8047():
    """A DATA member whose key is literally "All" must NOT be treated as the
    grand total.

    ``&[All]`` is the key grammar — it addresses one real row value. Dropping
    its filter would silently widen the drill and return rows the user never
    asked for, the exact failure Bug-3622 fails loud about. This is the guard
    against fixing the grand total by over-skipping.
    """
    levels = _ref_to_groupings(
        _segments("geo", "geo", "City", "&DE", "&All"),
        {d["name"]: d for d in _GEO_DIMS},
        {"geo": {"region": "region", "city": "city"}},
    )
    assert levels == [{"column": "city", "value": "All"}, {"column": "region", "value": "DE"}]


def test_caption_member_named_like_all_is_still_distinguished_bug8047():
    """A caption member that merely CONTAINS "all" is untouched."""
    levels = _member_parts_to_groupings(
        ["geo", "Region", "Alladale"],
        {d["name"]: d for d in _GEO_DIMS},
        {"geo": {"region": "region", "city": "city"}},
    )
    assert levels == [{"column": "region", "value": "Alladale"}]


# ---------------------------------------------------------------------------
# sol T3 review F-CR-01 / F-CR-02 — the (All) skip must not silently WIDEN a
# drill, and a mixed key/caption slicer must not silently DROP a filter.
#
# Both failure modes return more rows than the user selected, which is the one
# outcome a drill-through may never produce.
#
# Test escape (F-CR-01): the only negative case was ``Alladale`` — a caption
# that merely contains "all" — so an EXACT caption ``All`` at an explicit level
# was never exercised. Guard: the exact-caption cases below. Tier: T1.
# Test escape (F-CR-02): every mixed-grammar slicer test used two members of
# the SAME grammar, so the all-or-nothing fallback in ``_extract_grouping_levels``
# was never crossed. Guard: the mixed-slicer cases below. Tier: T1.
# ---------------------------------------------------------------------------

_COMBINED_DIMS = _GEO_DIMS + [
    {"name": "year", "display_name": "Year", "source_column_id": "col-year"},
]

_COMBINED_HIERARCHIES = _GEO_HIERARCHY + [
    {
        "name": "business_date",
        "levels": [
            {"ordinal": 0, "name": "Year",
             "key_attribute": {"id": "col-year", "source": "physical_column"}},
        ],
    },
]


def test_exact_caption_all_at_explicit_level_keeps_filter_review_f_cr_01():
    """``[geo].[geo].[Region].[All]`` is a DATA member whose region caption is the
    literal string "All", not the grand-total coordinate.

    The reference names an explicit level (``Region``), which the synthetic All
    member never does — it sits above every level. Dropping this filter would
    hand the query-router an unfiltered region coordinate and return every region.
    """
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS "
        "FROM [modely] WHERE ([geo].[geo].[Region].[All])"
    )
    assert _extract_grouping_levels(parsed, _GEO_DIMS, _GEO_HIERARCHY) == [
        {"column": "region", "value": "All"}
    ]


@pytest.mark.parametrize(
    "member,expected",
    [
        # Explicit level segment -> the trailing token is a data caption.
        ("[geo].[Region].[All]", [{"column": "region", "value": "All"}]),
        ("[geo].[geo].[Region].[(All)]", [{"column": "region", "value": "(All)"}]),
        # Unbalanced / doubled parentheses are ordinary captions, not totals:
        # ``strip("()")`` used to classify all three as the grand total.
        ("[geo].[geo].[All)]", [{"column": "geo", "value": "All)"}]),
        ("[geo].[geo].[(All]", [{"column": "geo", "value": "(All"}]),
        ("[geo].[geo].[((All))]", [{"column": "geo", "value": "((All))"}]),
    ],
)
def test_all_lookalike_captions_keep_their_filter_review_f_cr_01(member, expected):
    """Only an exact ``All``/``(All)`` token with no resolvable level segment is
    the grand total; every look-alike stays a data filter."""
    dims = _GEO_DIMS + [
        {"name": "geo", "display_name": "Geo", "source_column_id": "col-geo"},
    ]
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS "
        f"FROM [modely] WHERE ({member})"
    )
    assert _extract_grouping_levels(parsed, dims, _GEO_HIERARCHY) == expected


def test_mixed_key_and_caption_slicer_keeps_both_filters_review_f_cr_02():
    """A slicer mixing key-form and caption-form members must keep BOTH.

    The key-form regex used to short-circuit the caption branch entirely, so
    ``region = Europe`` was silently dropped and the drill returned every region
    in 2025.
    """
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modely] "
        "WHERE ([geo].[geo].[Region].[Europe], "
        "[Date].[business_date].[Year].&[2025])"
    )
    assert _extract_grouping_levels(
        parsed, _COMBINED_DIMS, _COMBINED_HIERARCHIES
    ) == [
        {"column": "year", "value": 2025},
        {"column": "region", "value": "Europe"},
    ]


def test_mixed_slicer_with_all_member_keeps_the_key_filter_review_f_cr_02():
    """The (All) member still drops its own filter inside a mixed slicer, and
    the key-form sibling is untouched."""
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modely] "
        "WHERE ([geo].[geo].[(All)], [Date].[business_date].[Year].&[2025])"
    )
    assert _extract_grouping_levels(
        parsed, _COMBINED_DIMS, _COMBINED_HIERARCHIES
    ) == [{"column": "year", "value": 2025}]


@pytest.mark.parametrize(
    "slicer,expected,row",
    [
        (
            "[Region].[Region].&[US]",
            [{"column": "region", "value": "US"}],
            {"region": "US", "city": None, "year": None, "amount": 42},
        ),
        (
            'StrToMember("[Region].[Region].&[US]")',
            [{"column": "region", "value": "US"}],
            {"region": "US", "city": None, "year": None, "amount": 42},
        ),
        (
            "StrToMember('[Region].[Region].&[US]')",
            [{"column": "region", "value": "US"}],
            {"region": "US", "city": None, "year": None, "amount": 42},
        ),
        (
            'StrToMember("[Region].[Region].&[US]", CONSTRAINED)',
            [{"column": "region", "value": "US"}],
            {"region": "US", "city": None, "year": None, "amount": 42},
        ),
        pytest.param(
            'StrToMember("' + canonical_member_uname(
                "[Region].[Region]", "Region", ["7"], is_multi_level=False,
            ) + '")',
            [{"column": "region", "value": "7"}],
            {"region": "7", "city": None, "year": None, "amount": 42},
            id="published-flat-text",
        ),
        (
            'StrToMember("[geo].[geo].[City].&[DE]&[Berlin]")',
            [
                {"column": "city", "value": "Berlin"},
                {"column": "region", "value": "DE"},
            ],
            {"region": "DE", "city": "Berlin", "year": None, "amount": 42},
        ),
        (
            "StrToMember('[geo].[geo].[City].&[DE]&[Berlin]'), "
            "[Date].[business_date].[Year].&[2025]",
            [
                {"column": "city", "value": "Berlin"},
                {"column": "region", "value": "DE"},
                {"column": "year", "value": 2025},
            ],
            {"region": "DE", "city": "Berlin", "year": 2025, "amount": 42},
        ),
    ],
)
@_async
async def test_strtomember_keyed_slicer_reaches_router_and_rows_bug10690(
    slicer, expected, row,
):
    """Owned StrToMember keys, including a composite mixed slicer, reach both
    drill calls and retain the selected result row (Bug-10690).

    Test escape: grouping extraction only walked the outer slicer, so the
    selected member inside a StrToMember string disappeared before routing.
    Guard: compare final drill arguments and row values for direct and wrapped
    equivalent members. Tier: T3.
    """
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[Sales]} ON COLUMNS FROM [modely] "
        f"WHERE ({slicer})"
    )
    captured = {}

    async def _fake_drill(measure_id, grouping_levels, jwt_token, **kwargs):
        captured["drill_groups"] = grouping_levels
        return _drill_through_response(
            columns=["region", "city", "year", "amount"], rows=[row],
        )

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through",
              new=_fake_drill),
    ):
        xml, warnings, _next = await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _COMBINED_DIMS,
            _COMBINED_HIERARCHIES,
            execute_members=_member_lookup(_COMBINED_DIMS, _COMBINED_HIERARCHIES, [
                ("region", None, ["US"]),
                ("region", None, ["7"]),
                ("geo", "Region", ["DE"]),
                ("geo", "City", ["DE", "Berlin"]),
                ("business_date", "Year", [2025]),
            ]),
        )

    assert captured["drill_groups"] == expected
    assert "<amount>42</amount>" in xml
    for grouping in expected:
        column = grouping["column"]
        assert f"<{column}>{grouping['value']}</{column}>" in xml
    assert warnings == []


@pytest.mark.parametrize(
    "slicer",
    [
        "StrToMember('[unknown].[unknown].&[US]')",
        "StrToMember('[geo].[geo].[City].[Berlin]')",
        'StrToMember("[geo].[geo].[City].&[Berlin")',
    ],
)
@_async
async def test_unresolved_or_unconsumed_strtomember_stops_before_router_bug10690(
    slicer,
):
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[Sales]} ON COLUMNS FROM [modely] "
        f"WHERE ({slicer})"
    )
    drill = AsyncMock(return_value=_drill_through_response())

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through", new=drill),
        pytest.raises(ValueError),
    ):
        await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _COMBINED_DIMS,
            _COMBINED_HIERARCHIES,
        )

    drill.assert_not_awaited()


@_async
async def test_drillthrough_rejects_untranslated_strtoset_before_router_bug10691():
    """An unsupported operator inside StrToSet cannot reach drill routing.

    Test escape: DRILLTHROUGH dispatch occurs before the ordinary statement
    admission pass. Guard: the owned set body is checked at the drill boundary
    and neither router operation runs. Tier: T3.
    """
    body = (
        "Except({[Region].[Region].&[US],[Region].[Region].&[UK]},"
        "{[Region].[Region].&[UK]})"
    )
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[Sales]} ON COLUMNS, "
        f"StrToSet('{body}') ON ROWS FROM [modely]"
    )
    drill = AsyncMock(return_value=_drill_through_response())
    execute_members = AsyncMock()

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through", new=drill),
        pytest.raises(ValueError, match="Except"),
    ):
        await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _COMBINED_DIMS,
            _COMBINED_HIERARCHIES, execute_members=execute_members,
        )

    execute_members.assert_not_awaited()
    drill.assert_not_awaited()


@pytest.mark.parametrize("quote", ['"', "'"])
@_async
async def test_embedded_multiselect_preserves_alternatives_through_drill_owner(
    quote,
):
    """A drill coordinate cannot flatten set alternatives into AND filters.

    Bug-10704. Test escape: both keyed members were flattened into the owner's
    AND list, producing a successful empty drill. Guard: the real parser input
    retains both alternative tuples through the governed drill owner. Tier: T3.
    """
    body = (
        "{[account_type].[account_type].&[CURRENT],"
        "[account_type].[account_type].&[CREDIT]}"
    )
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [demo] "
        f"WHERE (StrToSet({quote}{body}{quote}))"
    )
    dimensions = [{"name": "account_type", "display_name": "Account Type"}]
    drill = AsyncMock(return_value=_drill_through_response())

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through", new=drill),
    ):
        result = await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, dimensions, [],
            persona_id="persona-1", session_vars={"app.region": "EU"},
            execute_members=_member_lookup(dimensions, [], [
                ("account_type", None, ["CURRENT"]), ("account_type", None, ["CREDIT"]),
            ]),
        )

    assert "100" in result.xml_body
    drill.assert_awaited_once()
    assert drill.await_args.kwargs["grouping_levels"] == []
    assert drill.await_args.kwargs["grouping_alternatives"] == [
        [{"column": "account_type", "value": "CURRENT"}],
        [{"column": "account_type", "value": "CREDIT"}],
    ]
    assert drill.await_args.kwargs["persona_id"] == "persona-1"
    assert drill.await_args.kwargs["session_vars"] == {"app.region": "EU"}


@pytest.mark.parametrize("wrapped", [False, True])
def test_drill_selection_preserves_correlated_tuples_and_independent_slicer(wrapped):
    from src.dax.drillthrough_handler import _extract_grouping_selection
    selected = "{([country].[country].&[UK], [product].[product].&[A]), ([country].[country].&[France], [product].[product].&[B])}"
    if wrapped:
        selected = f"StrToSet('{selected}', CONSTRAINED)"
    parsed = parse_mdx("DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS, " + selected +
                       " ON ROWS FROM [demo] WHERE ([region].[region].&[EU])")
    levels, alternatives = _extract_grouping_selection(parsed, [{"name": name} for name in ("country", "product", "region")], [])
    assert levels == []
    assert alternatives == [
        [{"column": "region", "value": "EU"}, {"column": "country", "value": "UK"}, {"column": "product", "value": "A"}],
        [{"column": "region", "value": "EU"}, {"column": "country", "value": "France"}, {"column": "product", "value": "B"}],
    ]


def test_drill_alternatives_do_not_discard_a_second_selected_measure():
    from src.dax.drillthrough_handler import _extract_grouping_selection
    parsed = parse_mdx("DRILLTHROUGH SELECT {[Measures].[amount], [Measures].[orders]} ON COLUMNS, {[country].[country].&[UK], [country].[country].&[France]} ON ROWS FROM [demo]")
    with pytest.raises(DrillThroughResolutionError, match="one selected measure"):
        _extract_grouping_selection(parsed, [{"name": "country"}], [])


def test_embedded_singleton_strtoset_keeps_its_drill_coordinate():
    """Bug-10704 control: one member remains representable by the current list."""
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [demo] "
        "WHERE (StrToSet('{[account_type].[account_type].&[CURRENT]}'))"
    )

    assert _extract_grouping_levels(
        parsed, [{"name": "account_type"}], [],
    ) == [{"column": "account_type", "value": "CURRENT"}]


# ---------------------------------------------------------------------------
# Bug-8047 REOPENED (sol recheck) — the grand-total drill on a PLAIN dimension.
#
# A plain Tessallite dimension is one column exposed as its own attribute
# hierarchy, so its dimension name and hierarchy name always COINCIDE
# (cube_model._levels_are_multi -> ORIGIN_ATTRIBUTE; mdschema advertises
# HIERARCHY_UNIQUE_NAME = [dname].[dname]; mdx_execute emits the All member as
# [dname].[dname].[All]). This is the DEFAULT model shape, not an edge case.
#
# ``hierarchy_defs`` carries USER-DEFINED hierarchies only, so a plain
# dimension contributes nothing to the level map. The narrowed structural skip
# therefore resolved [dname].[dname].[All] to the column ``dname`` through the
# plain-dimension name fallback, the skip did not fire, and Excel's grand-total
# double-click produced ``WHERE dname = 'All'`` -> zero rows: Bug-8047 verbatim.
#
# Test escape: every Bug-8047 fixture was _GEO_DIMS (region/city under the
# hierarchy ``geo``), so NO fixture had a dimension sharing its hierarchy's
# name and the dominant model shape was structurally invisible to the suite.
# Guard: _PLAIN_DIMS below, covering both All spellings. Tier: T1.
# ---------------------------------------------------------------------------

_PLAIN_DIMS = [
    {"name": "country_code", "display_name": "Country Code",
     "source_column_id": "col-country"},
]

# A plain dimension has no user-defined hierarchy — this is what
# get_model_hierarchies() returns for such a model.
_PLAIN_HIERARCHIES: list[dict] = []


@pytest.mark.parametrize(
    "member",
    [
        "[country_code].[country_code].[All]",     # MEMBER_UNIQUE_NAME form
        "[country_code].[country_code].[(All)]",   # LEVEL_UNIQUE_NAME form
        "[country_code].[country_code].[all]",     # client-lower-cased
        "[country_code].[country_code].[(ALL)]",
        "[country_code].[All]",                    # two-part form
        "[country_code].[(All)]",
    ],
)
def test_plain_dimension_grand_total_produces_no_filter_bug8047_reopened(member):
    """The grand-total coordinate of a PLAIN dimension contributes no filter.

    Regression guard for the reopened Bug-8047: this returned
    ``[{"column": "country_code", "value": "All"}]`` — a filter matching no
    row — because the dimension name and the hierarchy name coincide and the
    plain-dimension fallback resolved the reference.
    """
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS "
        f"FROM [modelx] WHERE ({member})"
    )
    assert _extract_grouping_levels(
        parsed, _PLAIN_DIMS, _PLAIN_HIERARCHIES
    ) == []


def test_plain_dimension_grand_total_keeps_sibling_filters_bug8047_reopened():
    """Only the plain dimension's grand-total coordinate loses its filter."""
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modelx] "
        "WHERE ([country_code].[country_code].[All], "
        "[geo].[geo].[Region].[Europe])"
    )
    assert _extract_grouping_levels(
        parsed, _PLAIN_DIMS + _GEO_DIMS, _GEO_HIERARCHY
    ) == [{"column": "region", "value": "Europe"}]


def test_plain_dimension_data_member_still_filters_bug8047_reopened():
    """A plain dimension's ORDINARY caption member keeps its exact filter.

    The skip must key on the All token plus the absent level segment, never on
    the plain-dimension shape alone.
    """
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS "
        "FROM [modelx] WHERE ([country_code].[country_code].[DE])"
    )
    assert _extract_grouping_levels(
        parsed, _PLAIN_DIMS, _PLAIN_HIERARCHIES
    ) == [{"column": "country_code", "value": "DE"}]


def test_slicer_caption_beginning_with_ampersand_filters_by_name():
    """A caption ``[&Co]`` filters on the name ``&Co``, never as a key ``Co``.

    Covers Bug-14171: the drill reads the slicer's typed segments instead of
    a text marker, so a member name that begins with ``&`` keeps its filter.
    """
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modelx] "
        "WHERE ([geo].[geo].[Region].[&Co])"
    )
    assert _extract_grouping_levels(
        parsed, _GEO_DIMS, _GEO_HIERARCHY
    ) == [{"column": "region", "value": "&Co"}]


def test_plain_dimension_key_form_all_keeps_its_filter_bug8047_reopened():
    """``[country_code].[country_code].&[All]`` is a DATA member keyed "All".

    The key grammar never enters the guard, so a country whose code is
    literally "All" still filters exactly.
    """
    levels = _ref_to_groupings(
        _segments("country_code", "country_code", "&All"),
        {d["name"]: d for d in _PLAIN_DIMS},
        {},
    )
    assert levels == [{"column": "country_code", "value": "All"}]


def test_explicit_level_caption_all_survives_a_broken_level_map_review():
    """An explicit LEVEL segment keeps its filter even when the level map is
    empty.

    ``_build_hier_level_to_dim`` silently drops a hierarchy whose level
    key_attributes do not match any dimension. If the skip depended solely on
    the level map resolving, that drop would turn ``[geo].[geo].[City].[All]``
    back into an unfiltered drill over every city. The segment COUNT is the
    primary signal, so the filter survives.
    """
    levels = _member_parts_to_groupings(
        ["geo", "geo", "City", "All"],
        {d["name"]: d for d in _GEO_DIMS},
        {},  # level map lost
    )
    assert levels == [{"column": "city", "value": "All"}]


def test_level_named_like_its_hierarchy_keeps_its_filter_review():
    """A DECLARED level whose name equals its hierarchy's still names a level.

    ``[geo].[geo].[All]`` is the hierarchy's grand total on an ordinary model,
    but if the model declares a level literally called ``geo`` the same two
    segments are ``[Hier].[Level]`` and the trailing ``All`` is a data caption.
    The level map is consulted BEFORE the identical-segments rule so the filter
    is kept — the non-widening direction.
    """
    levels = _member_parts_to_groupings(
        ["geo", "geo", "All"],
        {d["name"]: d for d in _GEO_DIMS},
        {"geo": {"geo": "region", "city": "city"}},
    )
    assert levels == [{"column": "region", "value": "All"}]


def test_unresolvable_level_with_all_caption_fails_loud_review():
    """``[Dim].[Hier].[Bogus].[All]`` names a level, so the All token is a data
    caption — and an unresolvable level must FAULT, not drop the filter.

    Three name segments mean a level was named, which takes the reference out
    of grand-total territory entirely. Bug-3622 then applies: an unresolvable
    member reference fails loud rather than running the drill unfiltered.
    """
    with pytest.raises(DrillThroughResolutionError):
        _member_parts_to_groupings(
            ["geo", "geo", "NoSuchLevel", "All"],
            {d["name"]: d for d in _GEO_DIMS},
            {"geo": {"region": "region", "city": "city"}},
        )


@_async
async def test_plain_dimension_grand_total_reaches_router_unfiltered_bug8047():
    """End to end: a plain dimension's grand-total drill sends NO grouping
    level to the query-router and returns the contributing rows."""
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modelx] "
        "WHERE ([country_code].[country_code].[All])"
    )
    captured = {}

    async def _fake_drill_through(measure_id, grouping_levels, jwt_token, **kwargs):
        captured["grouping_levels"] = grouping_levels
        return _drill_through_response(
            columns=["country_code", "amount"],
            rows=[{"country_code": "DE", "amount": 42},
                  {"country_code": "FR", "amount": 17}],
        )

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through",
              new=_fake_drill_through),
    ):
        xml, warnings, _next = await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _PLAIN_DIMS, _PLAIN_HIERARCHIES,
        )

    assert captured["grouping_levels"] == []
    assert "<country_code>DE</country_code><amount>42</amount>" in xml
    assert "<country_code>FR</country_code><amount>17</amount>" in xml
    assert warnings == []


@_async
async def test_grand_total_drill_reaches_router_unfiltered_bug8047():
    """End to end: the grand-total drill sends NO grouping level to the
    query-router and returns the contributing rows."""
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modely] "
        "WHERE ([geo].[geo].[(All)])"
    )
    captured = {}

    async def _fake_drill_through(measure_id, grouping_levels, jwt_token, **kwargs):
        captured["grouping_levels"] = grouping_levels
        return _drill_through_response(
            columns=["city", "amount"],
            rows=[{"city": "Berlin", "amount": 30},
                  {"city": "Hamburg", "amount": 12}],
        )

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through",
              new=_fake_drill_through),
    ):
        xml, warnings, _next = await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _GEO_DIMS, _GEO_HIERARCHY,
        )

    assert captured["grouping_levels"] == []
    assert "<city>Berlin</city><amount>30</amount>" in xml
    assert "<city>Hamburg</city><amount>12</amount>" in xml
    assert warnings == []


# ---------------------------------------------------------------------------
# Bug-8048 — keyset cursor threaded through the gateway.
#
# The query-router already mints signed keyset tokens
# (query-router/src/drill/cursor.py, drill_routes.DrillThroughPageInfo). The
# gateway dropped them on the floor, so an XMLA client could never continue a
# multi-page drill stably.
#
# Test escape: the handler's return arity was pinned by tests, but nothing
# asserted what happened to ``page.next_cursor`` or that a supplied cursor
# reached the router. Guard: the cases below. Tier: T1.
# ---------------------------------------------------------------------------


@_async
async def test_cursor_is_forwarded_to_the_router_bug8048():
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modely]"
    )
    captured = {}

    async def _fake_drill_through(measure_id, grouping_levels, jwt_token, **kwargs):
        captured["cursor"] = kwargs.get("cursor")
        return _drill_through_response(has_more=True)

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through",
              new=_fake_drill_through),
    ):
        result = await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _DIMS_WITH_IDS,
            _HIERARCHY_DEFS, cursor="page-1-token",
        )

    assert captured["cursor"] == "page-1-token"
    assert result.next_cursor == "c1"


@_async
async def test_no_cursor_when_the_result_is_complete_bug8048():
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modely]"
    )
    captured = {}

    async def _fake_drill_through(measure_id, grouping_levels, jwt_token, **kwargs):
        captured["cursor"] = kwargs.get("cursor")
        return _drill_through_response(has_more=False)

    with (
        patch("src.dax.drillthrough_handler.execute_drill_through",
              new=_fake_drill_through),
    ):
        result = await handle_drillthrough(
            parsed, "acme", "jwt", _MEASURES_META, _DIMS_WITH_IDS, _HIERARCHY_DEFS,
        )

    assert captured["cursor"] is None
    assert result.next_cursor is None
    assert result.warnings == []


# ---------------------------------------------------------------------------
# Bug-8048 — XMLA Execute wiring: opt-in cursor property in, continuation
# element out.
#
# Pagination is a Tessallite extension, so it is OPT-IN: only a client that
# sends the ``DrillthroughCursor`` property gets the continuation element
# back. Excel and Power BI never send it and must therefore keep receiving a
# response with no unknown sibling element inside <tns:ExecuteResponse>.
# ---------------------------------------------------------------------------

from src.dax import xmla_server as _xs  # noqa: E402
from src.dax.drillthrough_handler import DrillthroughResult  # noqa: E402

_DRILL_MDX = (
    "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modely]"
)


def _execute_envelope(properties_xml: str) -> "object":
    from defusedxml import ElementTree as _ET
    envelope = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">'
        '<soap:Body>'
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis">'
        f'<Command><Statement>{_DRILL_MDX}</Statement></Command>'
        f'<Properties><PropertyList><Catalog>modely</Catalog>'
        f'{properties_xml}</PropertyList></Properties>'
        '</Execute></soap:Body></soap:Envelope>'
    )
    root = _ET.fromstring(envelope)
    for el in root.iter():
        if el.tag.endswith("}Execute") or el.tag == "Execute":
            return el
    raise AssertionError("Execute element not found")


def _patch_execute_metadata(monkeypatch, captured: dict) -> None:
    async def _resolve_model_id(catalog, tenant_slug, jwt_token):
        _xs._remember_model_slug("model-1", {"slug": "modely"})
        return "model-1", "project-1", None, None

    async def _meta(**kwargs):
        return ([{"id": "meas-001", "name": "amount"}], [], [])

    async def _named_sets(*a, **kw):
        return []

    async def _drill(**kwargs):
        captured["cursor"] = kwargs.get("cursor")
        return DrillthroughResult("<return><root/></return>", [], "next-token-9")

    monkeypatch.setattr(_xs, "_resolve_model_id", _resolve_model_id)
    monkeypatch.setattr(_xs, "_load_model_metadata_cached", _meta)
    monkeypatch.setattr(_xs, "get_model_named_sets", _named_sets)
    monkeypatch.setattr(_xs, "handle_drillthrough", _drill)


@_async
async def test_execute_forwards_cursor_property_and_returns_token_bug8048(monkeypatch):
    captured: dict = {}
    _patch_execute_metadata(monkeypatch, captured)

    response = await _xs._handle_execute(
        _execute_envelope("<DrillthroughCursor>page-1-token</DrillthroughCursor>"),
        tenant_slug="acme", jwt_token="jwt", session_id="sid-1",
    )
    body = response.body.decode("utf-8")

    assert captured["cursor"] == "page-1-token"
    assert "<tns:DrillthroughCursor>next-token-9</tns:DrillthroughCursor>" in body


@_async
async def test_execute_first_page_opt_in_uses_empty_property_bug8048(monkeypatch):
    """An empty property means "page 1, and I do want tokens"."""
    captured: dict = {}
    _patch_execute_metadata(monkeypatch, captured)

    response = await _xs._handle_execute(
        _execute_envelope("<DrillthroughCursor></DrillthroughCursor>"),
        tenant_slug="acme", jwt_token="jwt", session_id="sid-2",
    )
    body = response.body.decode("utf-8")

    assert captured["cursor"] is None
    assert "<tns:DrillthroughCursor>next-token-9</tns:DrillthroughCursor>" in body


@_async
async def test_execute_without_the_property_emits_no_cursor_element_bug8048(monkeypatch):
    """Excel / Power BI must see an unchanged ExecuteResponse."""
    captured: dict = {}
    _patch_execute_metadata(monkeypatch, captured)

    response = await _xs._handle_execute(
        _execute_envelope(""),
        tenant_slug="acme", jwt_token="jwt", session_id="sid-3",
    )
    body = response.body.decode("utf-8")

    assert captured["cursor"] is None
    assert "DrillthroughCursor" not in body
    assert "<tns:ExecuteResponse><return><root/></return></tns:ExecuteResponse>" in body


def test_slicer_measure_is_the_drilled_measure_for_excels_single_value_shape():
    """Owner's ALEX session 2026-09-04 16:49: native Excel keeps its one value
    member in the WHERE slicer, and the DRILLTHROUGH on a double-click keeps
    that shape. The COLUMNS-only search faulted it."""
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT NON EMPTY {[Geography Channel].[Geography Channel]"
        ".[Country].&[DE]} ON COLUMNS FROM [modely] "
        "WHERE ([Measures].[base_amount])"
    )
    assert _extract_measure_name(parsed) == "base_amount"
    # COLUMNS still wins when both carry a measure reference.
    both = parse_mdx(
        "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [modely] "
        "WHERE ([Measures].[other])"
    )
    assert _extract_measure_name(both) == "amount"


# ---------------------------------------------------------------------------
# Pivot filters (subselects) and member sets inside the slicer tuple
# ---------------------------------------------------------------------------

_FILTER_DIMS = [{"name": name} for name in ("Year", "Country", "Product")]


def test_drill_applies_the_report_filter_sent_as_a_subselect():
    """Bug-10867: the detail rows are those behind the cell, including the
    pivot's report filter or slicer."""
    from src.dax.drillthrough_handler import _extract_grouping_selection

    parsed = parse_mdx(
        "DRILLTHROUGH MAXROWS 1000 SELECT FROM "
        "(SELECT ({[Year].[Year].&[2024]}) ON COLUMNS FROM [m]) "
        "WHERE ([Measures].[Sales],[Country].[Country].&[FR])"
    )
    levels, alternatives = _extract_grouping_selection(parsed, _FILTER_DIMS, [])
    assert alternatives == []
    assert levels == [
        {"column": "Country", "value": "FR"}, {"column": "Year", "value": 2024},
    ]


def test_drill_keeps_a_multi_select_report_filter_as_alternatives():
    """Two years ticked in the report filter, nested with a product filter:
    rows of the cell for either year, for that product."""
    from src.dax.drillthrough_handler import _extract_grouping_selection

    parsed = parse_mdx(
        "DRILLTHROUGH SELECT FROM "
        "(SELECT ({[Year].[Year].&[2023], [Year].[Year].&[2024]}) ON COLUMNS FROM "
        "(SELECT ({[Product].[Product].&[A]}) ON COLUMNS FROM [m])) "
        "WHERE ([Measures].[Sales],[Country].[Country].&[FR])"
    )
    levels, alternatives = _extract_grouping_selection(parsed, _FILTER_DIMS, [])
    assert levels == []
    assert alternatives == [
        [{"column": "Country", "value": "FR"}, {"column": "Year", "value": 2023},
         {"column": "Product", "value": "A"}],
        [{"column": "Country", "value": "FR"}, {"column": "Year", "value": 2024},
         {"column": "Product", "value": "A"}],
    ]


def test_drill_applies_a_range_filter_within_one_level():
    """Bug-10887: a period range (an Excel Timeline) limits the detail rows."""
    from src.dax.drillthrough_handler import _extract_grouping_selection

    parsed = parse_mdx(
        "DRILLTHROUGH SELECT FROM "
        "(SELECT ({[Year].[Year].[Year].&[2022]:[Year].[Year].[Year].&[2024]}) ON COLUMNS FROM [m]) "
        "WHERE ([Measures].[Sales],[Country].[Country].&[FR])"
    )
    levels, alternatives = _extract_grouping_selection(parsed, _FILTER_DIMS, [])
    assert levels == []
    assert alternatives == [[
        {"column": "Country", "value": "FR"},
        {"column": "Year", "op": "between", "value": [2022, 2024]},
    ]]


def test_drill_range_and_mixed_member_selection_return_only_matching_rows():
    import sqlite3
    from contextlib import closing
    from pathlib import Path
    from runpy import run_path

    from sqlglot import exp

    from src.dax.drillthrough_handler import _extract_grouping_selection
    from src.dax.member_uname import escape_member_key

    compiler_path = Path(__file__).resolve().parents[2] / "query-router/src/drill/predicate.py"
    compile_where_expression = run_path(str(compiler_path))["compile_where_expression"]
    null_key = escape_member_key(None, for_unique_name=True)
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT FROM (SELECT CrossJoin("
        "{[Year].[Year].[Year].&[2022]:[Year].[Year].[Year].&[2024]}, "
        f"{{[Country].[Country].&[FR], [Country].[Country].&[DE], [Country].[Country].&[{null_key}]}}"
        ") ON COLUMNS FROM [m]) WHERE ([Measures].[Sales], [Product].[Product].&[A])"
    )
    levels, alternatives = _extract_grouping_selection(parsed, _FILTER_DIMS, [])
    where = exp.or_(*(compile_where_expression(levels + branch) for branch in alternatives))
    query = exp.select("id").from_("sales").where(where).order_by("id")
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE sales (id INTEGER, Year INTEGER, Country TEXT, Product TEXT)")
        db.executemany("INSERT INTO sales VALUES (?, ?, ?, ?)", [
            (1, 2022, "FR", "A"),
            (2, 2023, None, "A"),
            (3, 2024, "DE", "A"),
            (4, 2023, "GB", "A"),
            (5, 2021, "FR", "A"),
            (6, 2025, None, "A"),
            (7, 2023, "DE", "B"),
            (8, 2023, None, "B"),
        ])
        assert db.execute(query.sql(dialect="sqlite")).fetchall() == [(1,), (2,), (3,)]


def test_drill_keeps_typed_same_parent_range_bounds():
    from src.dax.drillthrough_handler import _extract_grouping_selection
    from src.dax.member_uname import escape_member_key

    dimensions = [
        {"name": "Year", "source_column_id": "c-year", "data_type": "integer"},
        {"name": "Month", "source_column_id": "c-month", "data_type": "integer"},
    ]
    hierarchies = [{"name": "Calendar", "levels": [
        {"name": "Year", "ordinal": 0, "key_attribute_id": "c-year"},
        {"name": "Month", "ordinal": 1, "key_attribute_id": "c-month"},
    ]}]
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT FROM (SELECT ({[Time].[Calendar].[Month].&["
        + escape_member_key(2025) + "]&[" + escape_member_key(2) + "]:"
        "[Time].[Calendar].[Month].&[" + escape_member_key(2025) + "]&["
        + escape_member_key(4) + "]}) ON COLUMNS FROM [m]) "
        "WHERE ([Measures].[Sales])"
    )
    levels, alternatives = _extract_grouping_selection(parsed, dimensions, hierarchies)
    assert levels == []
    assert alternatives == [[
        {"column": "Month", "op": "between", "value": [2, 4]},
        {"column": "Year", "value": 2025},
    ]]


def test_drill_applies_a_range_filter_that_crosses_a_parent_period():
    """November 2023 to February 2024: year and month are compared together."""
    from src.dax.drillthrough_handler import _extract_grouping_selection

    dimensions = [
        {"name": "Year", "source_column_id": "c-year"},
        {"name": "Month", "source_column_id": "c-month"},
    ]
    hierarchies = [{"name": "Calendar", "levels": [
        {"name": "Year", "ordinal": 0, "key_attribute_id": "c-year"},
        {"name": "Month", "ordinal": 1, "key_attribute_id": "c-month"},
    ]}]
    parsed = parse_mdx(
        "DRILLTHROUGH SELECT FROM (SELECT ({[Time].[Calendar].[Month].&[2023]&[11]:"
        "[Time].[Calendar].[Month].&[2024]&[2]}) ON COLUMNS FROM [m]) "
        "WHERE ([Measures].[Sales])"
    )
    levels, alternatives = _extract_grouping_selection(parsed, dimensions, hierarchies)
    assert levels == []

    def _holds(coordinate, row):
        value, bound = row[coordinate["column"]], coordinate["value"]
        return {
            None: value == bound, "gt": value > bound, "gte": value >= bound,
            "lt": value < bound, "lte": value <= bound,
        }[coordinate.get("op")]

    months = [(year, month) for year in (2023, 2024) for month in range(1, 13)]
    kept = [
        (year, month) for year, month in months
        if any(all(_holds(c, {"Year": year, "Month": month}) for c in alternative)
               for alternative in alternatives)
    ]
    assert kept == [(2023, 11), (2023, 12), (2024, 1), (2024, 2)]


def test_drill_still_refuses_a_calculated_set_filter():
    """A calculated set has no drill coordinate; unfiltered rows are not an answer."""
    from src.dax.drillthrough_handler import _extract_grouping_selection

    parsed = parse_mdx(
        "DRILLTHROUGH SELECT FROM "
        "(SELECT (Except([Year].[Year].Members, {[Year].[Year].&[2022]})) ON COLUMNS FROM [m]) "
        "WHERE ([Measures].[Sales])"
    )
    with pytest.raises(ValueError, match=r"Unsupported MDX function 'Except\(\)'"):
        _extract_grouping_selection(parsed, _FILTER_DIMS, [])


@pytest.mark.parametrize("member_set", [
    "{[Country].[Country].&[FR],[Country].[Country].&[DE]}",
    "StrToSet('{[Country].[Country].&[FR],[Country].[Country].&[DE]}')",
])
def test_drill_member_set_inside_the_slicer_tuple_is_alternatives(member_set):
    """Bug-10869: France or Germany, not France and Germany."""
    from src.dax.drillthrough_handler import _extract_grouping_selection

    parsed = parse_mdx(
        "DRILLTHROUGH SELECT FROM [m] "
        f"WHERE ([Measures].[Sales],{member_set})"
    )
    levels, alternatives = _extract_grouping_selection(parsed, _FILTER_DIMS, [])
    assert levels == []
    assert alternatives == [
        [{"column": "Country", "value": "FR"}], [{"column": "Country", "value": "DE"}],
    ]


@pytest.mark.parametrize(("detail", "expected"), [
    ({"error_code": "STALE_CURSOR", "detail": "Restart the drill."}, "Restart the drill."),
    ({"message": "Result exceeds 10 rows.", "error_type": "result_too_large"}, "Result exceeds 10 rows."),
    ({"error_code": "OBJECT_NOT_AVAILABLE", "message": "Not available."}, "Not available."),
    ({"error_code": "X"}, "Query router returned HTTP 400"),
    ("Plain text.", "Plain text."),
])
def test_drill_error_text_is_the_router_message_never_the_raw_body(detail, expected):
    """Both router error bodies reach the Excel user as their message."""
    import httpx
    from src.router_client import _extract_error_detail

    resp = httpx.Response(400, json={"detail": detail})
    assert _extract_error_detail(resp) == expected


def test_drill_error_text_keeps_the_reason_without_the_service_address():
    """Bug-14673."""
    import httpx
    from src.router_client import _extract_error_detail

    upstream = "https://router.test/drill"
    response = httpx.Response(503, json={"detail": f"Drill is temporarily unavailable at {upstream}."})
    detail = _extract_error_detail(response)
    assert "Drill is temporarily unavailable" in detail
    assert "router.test" not in detail
