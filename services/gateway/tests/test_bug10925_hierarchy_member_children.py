"""Bug-10925: ``<member>.Children`` on a hierarchy is the next level under it.

Excel fills a report filter on a hierarchy by asking for the children of one
member at a time: ``[H].[H].[All].Children``, then
``[H].[H].[Year].&[2025].Children`` and so on. The gateway answered the first
request with the hierarchy's LAST level (every date), so the filter listed
dates at the top level and nothing could be picked by year, quarter or month.

The statements below are the ones the owner's Excel session sent. Member
names must be the ones the Rows-axis path emits, so Excel can place a child
under its parent and ask for that child's children in turn.

Test escape: report-filter browsing of a multi-level hierarchy had no test.
Guard: this module. Tier: T2.
"""
from __future__ import annotations

import pytest

from modely_excel_support import (
    flat_member_name,
    FactRouter, execute, install_modely, modely_dimensions, modely_hierarchies,
    parse_dataset,
)
from shared.semantic.hierarchy_resolver import resolve_hierarchy_dimension_map
from src.dax.subtotal_engine import rewrite_hierarchy_member_children

DATE = "[business date quarter hierarchy].[business date quarter hierarchy]"
DATE_WIRE = "[Time].[business date quarter hierarchy]"
GEO = "[Geography Channel].[Geography Channel]"
GEO_WIRE = "[Hierarchies].[Geography Channel]"


def _fact(year, quarter, month, day, country, city, channel, amount):
    return {
        "business_date_year": year, "business_date_quarter": quarter,
        "business_date_month": month, "business_date_day": day,
        "country_code": country, "city_name": city, "channel_name": channel,
        "base_amount": amount, "Total_Value_ytd": amount, "base_amount_qtd": amount,
    }


_FACTS = [
    _fact(2024, 4, 12, "2024-12-30", "AE", "Dubai", "Web", 1.0),
    _fact(2024, 4, 12, "2024-12-31", "AE", "Dubai", "POS", 2.0),
    _fact(2025, 1, 1, "2025-01-01", "AE", "Abu Dhabi", "Web", 4.0),
    _fact(2025, 1, 2, "2025-02-01", "GB", "London", "Web", 8.0),
    _fact(2025, 1, 2, "2025-02-02", "GB", "London", "Web", 16.0),
    _fact(2025, 4, 10, "2025-10-05", "GB", "London", "POS", 32.0),
]


def _browse(member_set: str) -> str:
    """Excel's report-filter member request, as logged."""
    return (
        f"SELECT {{AddCalculatedMembers({{{member_set}}})}} DIMENSION PROPERTIES "
        "MEMBER_TYPE ON COLUMNS FROM [acme-demo__project1__modely] "
        "CELL PROPERTIES CELL_ORDINAL"
    )


async def _run(monkeypatch, statement):
    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)
    dataset = parse_dataset(await execute(statement))
    assert dataset.fault is None, dataset.fault
    return dataset, router


def _members(dataset, axis="Axis0"):
    """(unique name, caption, parent unique name, level number) per position."""
    return [
        (m["UName"], m["Caption"], m["PARENT_UNIQUE_NAME"], m["LNum"])
        for (m,) in dataset.axes[axis]
    ]


def _has_children(dataset, axis="Axis0"):
    # DISPLAY_INFO bits 0-15 carry the children count / "has children" flag.
    return [int(m["DisplayInfo"]) & 0xFFFF > 0 for (m,) in dataset.axes[axis]]


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [DATE, DATE_WIRE])
async def test_children_of_all_are_the_first_level_not_the_last(monkeypatch, prefix):
    dataset, router = await _run(monkeypatch, _browse(f"{prefix}.[All].Children"))

    assert _members(dataset) == [
        (f"{DATE_WIRE}.[Year].&[~TessalliteKey:v1:~i:MjAyNA]", "2024", f"{DATE_WIRE}.[All]", "1"),
        (f"{DATE_WIRE}.[Year].&[~TessalliteKey:v1:~i:MjAyNQ]", "2025", f"{DATE_WIRE}.[All]", "1"),
    ]
    assert _has_children(dataset) == [True, True]
    assert all(m["LName"] == f"{DATE_WIRE}.[Year]" for (m,) in dataset.axes["Axis0"])
    # One query, grouped by the year alone: the day level is never read.
    assert len(router.sql) == 1
    assert '"business_date_year"' in router.sql[0]
    assert "business_date_day" not in router.sql[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [DATE, DATE_WIRE])
async def test_children_of_a_year_are_its_quarters(monkeypatch, prefix):
    dataset, router = await _run(
        monkeypatch, _browse(f"{prefix}.[Year].&[2025].Children"),
    )

    parent = f"{DATE_WIRE}.[Year].&[~TessalliteKey:v1:~i:MjAyNQ]"
    assert _members(dataset) == [
        (f"{DATE_WIRE}.[Quarter].&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:MQ]", "1", parent, "2"),
        (f"{DATE_WIRE}.[Quarter].&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:NA]", "4", parent, "2"),
    ]
    assert _has_children(dataset) == [True, True]
    # The source is asked for that year's quarters only.
    assert len(router.sql) == 1
    assert '''WHERE "business_date_year" = '2025\'''' in router.sql[0]


@pytest.mark.asyncio
async def test_children_of_a_quarter_are_its_months(monkeypatch):
    dataset, router = await _run(
        monkeypatch, _browse(f"{DATE}.[Quarter].&[2025]&[1].Children"),
    )

    parent = f"{DATE_WIRE}.[Quarter].&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:MQ]"
    assert _members(dataset) == [
        (f"{DATE_WIRE}.[Month].&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:MQ]&[~TessalliteKey:v1:~i:MQ]", "1", parent, "3"),
        (f"{DATE_WIRE}.[Month].&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:MQ]&[~TessalliteKey:v1:~i:Mg]", "2", parent, "3"),
    ]
    assert '"business_date_quarter" = \'1\'' in router.sql[0]
    assert '"business_date_year" = \'2025\'' in router.sql[0]


@pytest.mark.asyncio
async def test_children_of_a_month_are_its_days_and_days_are_leaves(monkeypatch):
    dataset, _router = await _run(
        monkeypatch, _browse(f"{DATE}.[Month].&[2025]&[1]&[2].Children"),
    )

    parent = f"{DATE_WIRE}.[Month].&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:MQ]&[~TessalliteKey:v1:~i:Mg]"
    assert _members(dataset) == [
        (f"{DATE_WIRE}.[Day].&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:MQ]&[~TessalliteKey:v1:~i:Mg]&[2025-02-01]", "2025-02-01", parent, "4"),
        (f"{DATE_WIRE}.[Day].&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:MQ]&[~TessalliteKey:v1:~i:Mg]&[2025-02-02]", "2025-02-02", parent, "4"),
    ]
    assert _has_children(dataset) == [False, False]


@pytest.mark.asyncio
async def test_a_day_has_no_children(monkeypatch):
    dataset, _router = await _run(
        monkeypatch,
        _browse(f"{DATE}.[Day].&[2025]&[1]&[2]&[2025-02-01].Children"),
    )

    assert dataset.axes.get("Axis0", []) == []


@pytest.mark.asyncio
async def test_all_level_members_is_the_all_member_alone(monkeypatch):
    dataset, _router = await _run(monkeypatch, _browse(f"{DATE}.[(All)].Members"))

    assert [(m["UName"], m["LNum"], m["MEMBER_TYPE"]) for (m,) in dataset.axes["Axis0"]] == [
        (f"{DATE_WIRE}.[All]", "0", "2"),
    ]
    assert _has_children(dataset) == [True]


@pytest.mark.asyncio
async def test_geography_hierarchy_browses_level_by_level(monkeypatch):
    top, _ = await _run(monkeypatch, _browse(f"{GEO}.[All].Children"))
    assert _members(top) == [
        (f"{GEO_WIRE}.[Country].&[AE]", "AE", f"{GEO_WIRE}.[All]", "1"),
        (f"{GEO_WIRE}.[Country].&[GB]", "GB", f"{GEO_WIRE}.[All]", "1"),
    ]

    cities, router = await _run(monkeypatch, _browse(f"{GEO}.[Country].&[AE].Children"))
    assert _members(cities) == [
        (f"{GEO_WIRE}.[City].&[AE]&[Abu Dhabi]", "Abu Dhabi", f"{GEO_WIRE}.[Country].&[AE]", "2"),
        (f"{GEO_WIRE}.[City].&[AE]&[Dubai]", "Dubai", f"{GEO_WIRE}.[Country].&[AE]", "2"),
    ]
    assert '"country_code" = \'AE\'' in router.sql[0]

    channels, _ = await _run(
        monkeypatch, _browse(f"{GEO}.[City].&[AE]&[Dubai].Children"),
    )
    assert _members(channels) == [
        (f"{GEO_WIRE}.[Channel].&[AE]&[Dubai]&[POS]", "POS", f"{GEO_WIRE}.[City].&[AE]&[Dubai]", "3"),
        (f"{GEO_WIRE}.[Channel].&[AE]&[Dubai]&[Web]", "Web", f"{GEO_WIRE}.[City].&[AE]&[Dubai]", "3"),
    ]
    assert _has_children(channels) == [False, False]

    leaf, _ = await _run(
        monkeypatch, _browse(f"{GEO}.[Channel].&[AE]&[Dubai]&[Web].Children"),
    )
    assert leaf.axes.get("Axis0", []) == []


@pytest.mark.asyncio
async def test_children_names_match_the_rows_axis_names(monkeypatch):
    """The Rows-axis expand and the filter browse name one member one way."""
    rows, _ = await _run(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON COLUMNS, NON EMPTY Hierarchize("
        f"DrilldownLevel(DrilldownLevel({{{DATE}.[All]}}),{DATE}.[Year])) "
        "DIMENSION PROPERTIES PARENT_UNIQUE_NAME ON ROWS "
        "FROM [acme-demo__project1__modely]",
    )
    on_rows = {m["UName"]: m["PARENT_UNIQUE_NAME"] for (m,) in rows.axes["Axis1"]}

    years, _ = await _run(monkeypatch, _browse(f"{DATE}.[All].Children"))
    quarters, _ = await _run(monkeypatch, _browse(f"{DATE}.[Year].&[2025].Children"))
    for uname, _caption, parent, _level in _members(years) + _members(quarters):
        assert on_rows[uname] == parent


@pytest.mark.asyncio
async def test_children_on_rows_carry_only_that_members_values(monkeypatch):
    dataset, _router = await _run(
        monkeypatch,
        "SELECT {[Measures].[base_amount]} ON COLUMNS, "
        f"{{{DATE}.[Year].&[2025].Children}} ON ROWS "
        "FROM [acme-demo__project1__modely]",
    )

    assert dataset.unames("Axis1") == [
        (f"{DATE_WIRE}.[Quarter].&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:MQ]",), (f"{DATE_WIRE}.[Quarter].&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:NA]",),
    ]
    assert dataset.grid() == [["28.0"], ["32.0"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_children_of_two_members_keep_written_parent_order(monkeypatch, reverse):
    """Bug-14169: one level expansion serves both ordered parent selections."""
    years = [2025, 2024] if reverse else [2024, 2025]
    requested = ",".join(f"{DATE}.[Year].&[{year}].Children" for year in years)
    dataset, _router = await _run(monkeypatch, _browse(requested))
    expected = [
        (f"{DATE_WIRE}.[Quarter].&[~TessalliteKey:v1:~i:MjAyNA]&[~TessalliteKey:v1:~i:NA]", f"{DATE_WIRE}.[Year].&[~TessalliteKey:v1:~i:MjAyNA]"),
        (f"{DATE_WIRE}.[Quarter].&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:MQ]", f"{DATE_WIRE}.[Year].&[~TessalliteKey:v1:~i:MjAyNQ]"),
        (f"{DATE_WIRE}.[Quarter].&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:NA]", f"{DATE_WIRE}.[Year].&[~TessalliteKey:v1:~i:MjAyNQ]"),
    ]

    if reverse:
        expected = expected[1:] + expected[:1]
    assert [(u, p) for u, _c, p, _l in _members(dataset)] == expected
    rewritten, changed = _rewrite(_browse(requested))
    assert changed and rewritten.count(f"{DATE}.[Quarter].Members") == 1


@pytest.mark.asyncio
async def test_flat_attribute_children_of_all_are_unchanged(monkeypatch):
    dataset, _router = await _run(
        monkeypatch, _browse("[country_code].[country_code].[All].Children"),
    )

    assert [u for u, _c, _p, _l in _members(dataset)] == [
        flat_member_name("[Dimensions].[country_code]", "AE"),
        flat_member_name("[Dimensions].[country_code]", "GB"),
    ]


# ---------------------------------------------------------------------------
# The rewrite itself
# ---------------------------------------------------------------------------

def _rewrite(statement: str) -> tuple[str, bool]:
    _, level_dim_map, _ = resolve_hierarchy_dimension_map(
        modely_dimensions(), modely_hierarchies(),
    )
    return rewrite_hierarchy_member_children(
        statement, modely_hierarchies(), level_dim_map, {"country_code"},
    )


def test_rewrite_all_children_to_first_level_members():
    out, changed = _rewrite(f"SELECT {{{DATE}.[All].Children}} ON COLUMNS FROM [m]")

    assert changed
    assert out == f"SELECT {{{DATE}.[Year].Members}} ON COLUMNS FROM [m]"


def test_rewrite_member_children_to_next_level_inside_a_parent_subselect():
    out, changed = _rewrite(
        f"SELECT {{{DATE}.[Quarter].&[2025]&[4].Children}} ON COLUMNS "
        "FROM [m] WHERE ([Measures].[base_amount])"
    )

    assert changed
    assert out == (
        f"SELECT {{{DATE}.[Month].Members}} ON COLUMNS "
        f"FROM (SELECT ({{{DATE}.[Quarter].&[2025]&[4]}}) ON COLUMNS FROM [m]) "
        "WHERE ([Measures].[base_amount])"
    )


def test_rewrite_keeps_an_existing_subselect_inside_the_parent_subselect():
    out, changed = _rewrite(
        f"SELECT {{{GEO}.[Country].&[AE].Children}} ON COLUMNS FROM "
        "(SELECT ({[country_code].[country_code].&[AE]}) ON COLUMNS FROM [m])"
    )

    assert changed
    assert out == (
        f"SELECT {{{GEO}.[City].Members}} ON COLUMNS FROM "
        f"(SELECT ({{{GEO}.[Country].&[AE]}}) ON COLUMNS FROM "
        "(SELECT ({[country_code].[country_code].&[AE]}) ON COLUMNS FROM [m]))"
    )


@pytest.mark.parametrize("statement", [
    # A member of the last level has no level below it.
    f"SELECT {{{DATE}.[Day].&[2025]&[1]&[2]&[2025-02-01].Children}} ON COLUMNS FROM [m]",
    # The hierarchy is also used another way on the axes: a subselect on the
    # parent would scope that other member away.
    f"SELECT {{{DATE}.[Year].&[2024],{DATE}.[Year].&[2025].Children}} ON COLUMNS FROM [m]",
    # Children at two different levels cannot be one level set.
    f"SELECT {{{DATE}.[All].Children,{DATE}.[Year].&[2025].Children}} ON COLUMNS FROM [m]",
    # A key path that does not match the level's depth.
    f"SELECT {{{DATE}.[Quarter].&[4].Children}} ON COLUMNS FROM [m]",
    # A flat attribute is not a defined hierarchy.
    "SELECT {[country_code].[country_code].[All].Children} ON COLUMNS FROM [m]",
    # No children request at all.
    f"SELECT {{{DATE}.[Year].Members}} ON COLUMNS FROM [m]",
])
def test_rewrite_leaves_other_shapes_alone(statement):
    assert _rewrite(statement) == (statement, False)


@pytest.mark.asyncio
async def test_typed_numeric_leaf_children_is_empty(monkeypatch):
    from src.dax.member_uname import canonical_member_uname

    hierarchies = modely_hierarchies()
    calendar = next(h for h in hierarchies if h["name"] == "business date quarter hierarchy")
    calendar["levels"] = calendar["levels"][:3]
    monkeypatch.setattr("modely_excel_support.modely_hierarchies", lambda: hierarchies)
    leaf = canonical_member_uname(DATE, "Month", [2025, 1, 2], is_multi_level=True)
    dataset, _router = await _run(monkeypatch, _browse(f"{leaf}.Children"))
    assert dataset.fault is None
    assert dataset.axes.get("Axis0", []) == []
