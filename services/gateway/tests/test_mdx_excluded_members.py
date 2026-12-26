"""A PivotTable filter that names the members left out (Bug-19519).

Excel writes it when "Include new items in manual filter" is switched on. The
statements are the ones that Excel sent.
"""
from __future__ import annotations

import pytest

from modely_excel_support import FactRouter, execute, install_modely, parse_dataset

CUBE = "acme-demo__project1__modely"
_TAIL = " CELL PROPERTIES VALUE, FORMAT_STRING, LANGUAGE, BACK_COLOR, FORE_COLOR, FONT_FLAGS"
_PROPERTIES = "DIMENSION PROPERTIES PARENT_UNIQUE_NAME,HIERARCHY_UNIQUE_NAME"
_BLANK = "~TessalliteKey:v1:~n:bnVsbA"
_GEO = "[Hierarchies].[Geography Channel]"


def _report(field, subselect):
    return (
        f"SELECT NON EMPTY Hierarchize(AddCalculatedMembers({{DrilldownLevel({{{field}.[All]}})}})) {_PROPERTIES} "
        f"ON COLUMNS  FROM (SELECT {subselect} FROM [{CUBE}]) WHERE ([Measures].[base_amount]){_TAIL}"
    )


def _without(field, *members):
    level = f"[Dimensions].[{field}].[{field}].Members"
    named = ",".join(f"[Dimensions].[{field}].[{member}]" for member in members)
    return f"(Intersect(Except({{{level}}}, {{{named}}}), {level}))"


_CITIES = (
    f"(Intersect(Except({{DrilldownLevel(%s,{_GEO}.[Country])}}, {{{_GEO}.[City].&[AE]&[Dubai]}}), "
    f"{_GEO}.[City].Members)) ON COLUMNS"
)
_COUNTRIES = f"{{{_GEO}.[Country].Members}}"
_NOT_DE = f"Except({_COUNTRIES}, {{{_GEO}.[Country].&[DE]}})"


@pytest.fixture
def router(monkeypatch):
    rows = [
        ("US", "Austin", "card", 1), ("AE", "Dubai", "card", 2), ("AE", "Ajman", "cash", 4),
        ("DE", "Dubai", "cash", 8), ("DE", "Bonn", "card", 16), (None, None, None, 32), ("AE", None, "card", 64),
    ]
    facts = FactRouter([
        dict(zip(("country_code", "city_name", "channel_name", "base_amount"), row)) for row in rows
    ])
    install_modely(monkeypatch, facts)
    return facts


@pytest.mark.asyncio
@pytest.mark.parametrize("statement, expected", [
    # Leaving out a member keeps the empty member.
    (_report("[Dimensions].[channel_name]", _without("channel_name", "cash") + " ON COLUMNS"),
     {"All": 115, "card": 83, "(blank)": 32}),
    (_report("[Dimensions].[channel_name]", _without("channel_name", _BLANK, "cash") + " ON COLUMNS"),
     {"All": 83, "card": 83}),
    # Two fields on rows stand side by side: both apply. One can be ticked members.
    (_report("[Dimensions].[channel_name]", "(" + _without("channel_name", "cash")[1:-1] + ","
             + _without("country_code", "US")[1:-1] + ") ON COLUMNS"),
     {"All": 114, "card": 82, "(blank)": 32}),
    (_report("[Dimensions].[channel_name]", "(" + _without("channel_name", "cash")[1:-1]
             + ",{[Dimensions].[country_code].[US],[Dimensions].[country_code].[AE]}) ON COLUMNS"),
     {"All": 67, "card": 67}),
    # One axis per field: both apply.
    (_report("[Dimensions].[channel_name]", _without("channel_name", "cash") + " ON COLUMNS , "
             + _without("country_code", "US") + " ON ROWS "),
     {"All": 114, "card": 82, "(blank)": 32}),
    (_report(_GEO, f"(Intersect({_NOT_DE}, {_GEO}.[Country].Members)) ON COLUMNS"),
     {"All": 103, "US": 1, "AE": 70, "(blank)": 32}),
    # Dubai in AE is left out; Dubai in DE and the empty city of AE stay.
    (_report(_GEO, _CITIES % _COUNTRIES), {"All": 125, "US": 1, "AE": 68, "DE": 24, "(blank)": 32}),
    (_report(_GEO, _CITIES % _NOT_DE), {"All": 101, "US": 1, "AE": 68, "(blank)": 32}),
], ids=["one", "with the empty member", "side by side", "beside ticked members", "two fields", "country", "city", "country and city"])
async def test_the_members_left_out_are_the_only_rows_that_go(router, statement, expected):
    data = parse_dataset(await execute(statement))
    assert data.fault is None, data.fault
    captions = ["All" if caption.startswith("All ") else caption for (caption,) in data.captions("Axis0")]
    assert {
        caption: float(value)
        for caption, value in zip(captions, data.grid()[0])
    } == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("subselect", [
    # Not the level it started from.
    f"(Intersect(Except({_COUNTRIES}, {{{_GEO}.[Country].&[DE]}}), {_GEO}.[City].Members)) ON COLUMNS",
    # The left-out member belongs to another field.
    "(Intersect(Except({[Dimensions].[channel_name].[channel_name].Members}, {[Dimensions].[country_code].[US]}), "
    "[Dimensions].[channel_name].[channel_name].Members)) ON COLUMNS",
], ids=["other level", "other field"])
async def test_another_set_difference_is_refused(router, subselect):
    data = parse_dataset(await execute(_report("[Dimensions].[channel_name]", subselect)))
    assert "Unsupported MDX function" in (data.fault or "")
