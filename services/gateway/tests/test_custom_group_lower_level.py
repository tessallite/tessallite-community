"""Custom group over members of a lower hierarchy level (Bug-10846).

Owner decision 2026-10-06: the group follows the data top down. Each parent
holds only its own children, so the group appears under each parent with that
parent's members only; equal captions under different parents stay with their
own parent.
"""
import json
from datetime import date
from uuid import UUID

import pytest

from src.dax.mdx_calc_members import (
    build_requery_sql,
    evaluate_calc_members,
    parse_calc_members,
    plan_aggregate_requeried,
)
from src.dax.ts_mdx_parser import parse_mdx

_LEVELS = {"Calendar": ["year", "month"]}
_GROUP = (
    "WITH MEMBER [Time].[Calendar].[Month].[Winter] AS "
    "Aggregate({[Time].[Calendar].[Month].&[2025]&[1], [Time].[Calendar].[Month].&[2026]&[2]}) "
)


def _calcs(axis="[Time].[Calendar].[Year].Members * {[Time].[Calendar].[Month].[Winter]}"):
    mdx = _GROUP + f"SELECT {{[Measures].[Amount]}} ON 0, {axis} ON 1 FROM [m]"
    return parse_calc_members(parse_mdx(mdx).with_members)


def _rows():
    # Month 1 exists in both years; only 2025's January is in the group.
    return [
        {"year": "2025", "month": "1", "Amount": 10},
        {"year": "2025", "month": "2", "Amount": 20},
        {"year": "2026", "month": "1", "Amount": 100},
        {"year": "2026", "month": "2", "Amount": 200},
    ]


def test_each_parent_holds_only_its_own_members():
    rows = _rows()
    evaluate_calc_members(_calcs(), rows, ["Amount"], ["year", "month"], hierarchy_level_dims=_LEVELS)
    groups = {row["year"]: row["Amount"] for row in rows if row["month"] == "Winter"}
    # 2025 holds its January (10), 2026 its February (200); 2026's January and
    # 2025's February, equal captions of group members, are not in the group.
    assert groups == {"2025": 10, "2026": 200}


def test_without_the_parent_level_one_group_row_covers_every_member():
    rows = [{"month": "1", "Amount": 10}, {"month": "2", "Amount": 200}]
    evaluate_calc_members(
        _calcs("{[Time].[Calendar].[Month].[Winter]}"), rows, ["Amount"], ["month"],
        hierarchy_level_dims=_LEVELS,
    )
    assert [row["Amount"] for row in rows if row["month"] == "Winter"] == [210]


def test_the_owner_request_keeps_each_parent_to_its_own_members():
    """A distinct count is not added up. Its owner request pins the parent
    (as a number for a numeric field) and takes the members from the axis
    filter's per-member alternatives, never a caption list that would mix
    equal captions of other parents."""
    measures_meta = [{"name": "Amount", "default_agg": "count_distinct"}]
    specs = plan_aggregate_requeried(
        _calcs(), measures_meta, "m", ["year", "month"], _rows(),
        hierarchy_level_dims=_LEVELS,
    )
    by_year = {spec.partition_values[0]: spec for spec in specs}
    assert set(by_year) == {"2025", "2026"}
    spec = by_year["2026"]
    spec.dim_types = {"year": "integer", "month": "integer"}
    spec.extra_where = ['(("year" = 2025 AND "month" = 1) OR ("year" = 2026 AND "month" = 2))']
    sql = build_requery_sql(spec)
    assert '"year" = 2026' in sql
    assert '"month" IN' not in sql
    # The axis filter already wrote the same condition: it is not repeated.
    assert sql.count(spec.extra_where[0]) == 1


_FULL_LEVEL_AXIS = (
    "[Time].[Calendar].[Year].Members * "
    "{[Time].[Calendar].[Month].Members, [Time].[Calendar].[Month].[Winter]}"
)
_MEMBER_PATHS = '(("year" = 2025 AND "month" = 1) OR ("year" = 2026 AND "month" = 2))'


@pytest.mark.parametrize("agg", ["avg", "count_distinct"])
def test_with_the_full_level_the_owner_request_still_keeps_the_group_members(agg):
    """Excel sends the level's full expansion together with the group. The
    axis filter then writes no member condition (the level stays complete), so
    the owner request restricts itself to the group's member paths."""
    specs = plan_aggregate_requeried(
        _calcs(_FULL_LEVEL_AXIS), [{"name": "Amount", "default_agg": agg}], "m",
        ["year", "month"], _rows(), hierarchy_level_dims=_LEVELS,
    )
    by_year = {spec.partition_values[0]: spec for spec in specs}
    assert set(by_year) == {"2025", "2026"}
    for year, spec in by_year.items():
        spec.dim_types = {"year": "integer", "month": "integer"}
        assert spec.extra_where == []
        sql = build_requery_sql(spec)
        assert _MEMBER_PATHS in sql
        assert f'"year" = {year}' in sql
        assert '"month" IN' not in sql and "Winter" not in sql


def test_with_the_full_level_the_axis_filter_keeps_the_level_complete():
    """The group's caption is not a value of the field: left behind as a
    filter (month = 'Winter') it returned an empty pivot."""
    from src.dax.xmla_server import _CORRELATED_FILTER_KEY, _mdx_extract_axis_member_filters

    axis = "{[Time].[Calendar].[Month].Members, [Time].[Calendar].[Month].[Winter]}"
    filters = _mdx_extract_axis_member_filters(
        axis, {"year", "month"},
        hierarchy_level_dim_map={"calendar": {"year": "year", "month": "month"}},
        calc_members=_calcs(axis),
    )
    assert "month" not in filters
    assert _CORRELATED_FILTER_KEY not in filters


def test_with_the_full_level_every_month_and_the_group_carry_the_source_values():
    rows = _rows()
    evaluate_calc_members(
        _calcs(_FULL_LEVEL_AXIS), rows, ["Amount"], ["year", "month"],
        hierarchy_level_dims=_LEVELS,
    )
    cells = {(row["year"], row["month"]): row["Amount"] for row in rows}
    assert cells == {
        ("2025", "1"): 10, ("2025", "2"): 20, ("2026", "1"): 100, ("2026", "2"): 200,
        ("2025", "Winter"): 10, ("2026", "Winter"): 200,
    }


def test_the_axis_filter_sends_each_member_as_its_whole_path():
    from src.dax.xmla_server import _CORRELATED_FILTER_KEY, _mdx_extract_axis_member_filters

    filters = _mdx_extract_axis_member_filters(
        "{[Time].[Calendar].[Month].[Winter]}",
        {"year", "month"},
        hierarchy_level_dim_map={"calendar": {"year": "year", "month": "month"}},
        calc_members=_calcs("{[Time].[Calendar].[Month].[Winter]}"),
    )
    assert "month" not in filters
    entries = [json.loads(value) for value in filters[_CORRELATED_FILTER_KEY]]
    assert entries == [{"any": [[["year", "2025"], ["month", "1"]], [["year", "2026"], ["month", "2"]]]}]


def test_members_of_different_levels_are_refused_with_the_reason():
    mdx = (
        "WITH MEMBER [Time].[Calendar].[Month].[Mixed] AS "
        "Aggregate({[Time].[Calendar].[Month].&[2025]&[1], [Time].[Calendar].[Year].&[2026]}) "
        "SELECT {[Measures].[Amount]} ON 0, {[Time].[Calendar].[Month].[Mixed]} ON 1 FROM [m]"
    )
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    with pytest.raises(ValueError, match="cannot be resolved"):
        evaluate_calc_members(calcs, _rows(), ["Amount"], ["year", "month"], hierarchy_level_dims=_LEVELS)


@pytest.mark.parametrize("with_parent", [True, False])
def test_the_request_for_the_full_level_with_the_group_is_not_filtered_by_its_caption(with_parent):
    """The whole translation, as Excel sends it: no caption filter, no member
    restriction (the level is complete), so the pivot is not empty."""
    from src.dax.xmla_server import _mdx_to_sql

    months = "{[Time].[Calendar].[Month].Members, [Time].[Calendar].[Month].[Winter]}"
    axis = f"[Time].[Calendar].[Year].Members * {months}" if with_parent else months
    mdx = _GROUP + f"SELECT {{[Measures].[Amount]}} ON 0, {axis} ON 1 FROM [m]"
    sql, _ = _mdx_to_sql(
        mdx,
        [{"id": "m1", "name": "Amount", "default_agg": "sum"}],
        [{"id": "d1", "name": "year", "source_column_id": "c1", "data_type": "integer"},
         {"id": "d2", "name": "month", "source_column_id": "c2", "data_type": "integer"}],
        hierarchy_meta=[{"name": "Calendar", "dimension_name": "Time", "levels": [
            {"name": "Year", "ordinal": 0, "key_attribute_id": "c1"},
            {"name": "Month", "ordinal": 1, "key_attribute_id": "c2"},
        ]}],
        model_slug="m",
        calc_members=parse_calc_members(parse_mdx(mdx).with_members),
    )
    assert "Winter" not in sql
    assert "WHERE" not in sql.upper()
    assert '"month"' in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("ambiguous", [False, True])
@pytest.mark.parametrize("ancestor, leaf_key", [
    (2025, 9),
    (date(2025, 9, 1), 9),
    (UUID("55296828-3428-481d-a212-db39bc6fbb03"), "Paid"),
])
async def test_legacy_group_paths_use_governed_parent_keys(ambiguous, ancestor, leaf_key):
    """Bug-15693: a typed leaf keeps its type and cannot choose a legacy parent."""
    from xml.etree import ElementTree as ET

    import sqlite3

    from src.dax.mdx_calc_members import resolve_composite_aggregate_members
    from src.dax.mdx_statement_sets import MemberCanonicalizer
    from src.dax.member_uname import canonical_member_uname, escape_member_key

    hierarchy = "[Time].[Calendar]"
    leaf = f"{hierarchy}.[Month].&[{ancestor}]&[{escape_member_key(leaf_key)}]"
    statement = (
        f"WITH MEMBER {hierarchy}.[Month].[Bundle] AS Aggregate({{{leaf}}}) "
        f"SELECT {{[Measures].[Amount]}} ON 0, {{{hierarchy}.[Month].[Bundle]}} ON 1 FROM [m]"
    )
    calcs = parse_calc_members(parse_mdx(statement).with_members)
    reads = []

    async def governed_members(mdx):
        reads.append(mdx)
        root = ET.Element("root", xmlns="urn:schemas-microsoft-com:xml-analysis:mddataset")
        axis = ET.SubElement(ET.SubElement(root, "Axes"), "Axis", name="Axis0")
        tuples = ET.SubElement(axis, "Tuples")
        level = "Year" if f"{hierarchy}.[All].Children" in mdx else "Month"
        paths = [(ancestor,)] if level == "Year" else [(ancestor, leaf_key)]
        if ambiguous and level == "Year":
            paths.append((str(ancestor),))
        for path in paths:
            member = ET.SubElement(ET.SubElement(tuples, "Tuple"), "Member")
            ET.SubElement(member, "UName").text = canonical_member_uname(
                hierarchy, level, path, is_multi_level=True,
            )
            ET.SubElement(member, "LName").text = f"{hierarchy}.[{level}]"
        return ET.tostring(root, encoding="unicode")

    scope = MemberCanonicalizer(
        statement, {hierarchy.casefold(): (hierarchy, ("Year", "Month"))},
        governed_members, flat_levels={},
    )
    if ambiguous:
        with pytest.raises(ValueError, match="ambiguous"):
            await resolve_composite_aggregate_members(calcs[0], scope.coordinates)
        assert len(reads) == 1 and ".Children" in reads[0]
        return

    await resolve_composite_aggregate_members(calcs[0], scope.coordinates)
    other_leaf = str(leaf_key) if isinstance(leaf_key, int) else "Other"
    rows = [{"year": parent, "month": child, "Amount": amount} for parent, child, amount in (
        (ancestor, leaf_key, 20), (ancestor, other_leaf, 100), (str(ancestor), leaf_key, 200),
    )]
    result = evaluate_calc_members(
        calcs, list(rows), ["Amount"], ["year", "month"], hierarchy_level_dims=_LEVELS,
    )
    assert [(row["year"], row["Amount"]) for row in result if row["month"] == "Bundle"] == [(ancestor, 20)]

    specs = plan_aggregate_requeried(
        calcs, [{"name": "Amount", "default_agg": "avg"}], "m", ["year", "month"],
        rows, hierarchy_level_dims=_LEVELS,
    )
    assert len(specs) == 1
    with sqlite3.connect(":memory:") as source:
        source.execute('CREATE TABLE m (year, month, Amount)')
        source.executemany(
            "INSERT INTO m VALUES (?, ?, ?)",
            [tuple(str(value) if isinstance(value, (date, UUID)) else value for value in row.values())
             for row in rows if row["year"] == ancestor or isinstance(ancestor, int)],
        )
        assert source.execute(build_requery_sql(specs[0]).replace(" GROUP BY ()", "")).fetchall() == [(20,)]


@pytest.mark.asyncio
async def test_multi_level_reserved_group_round_trips_through_xmla_execute(monkeypatch):
    """Published multi-level calculated-group identities round-trip through XMLA Execute."""
    from modely_excel_support import CATALOG, FactRouter, execute, install_modely, parse_dataset
    from src.dax import xmla_server
    from src.dax.member_uname import canonical_member_uname

    router = FactRouter([
        {"region": "North", "year": "2025", "month": "1", "base_amount": 10.0},
        {"region": "North", "year": "2025", "month": "2", "base_amount": 20.0},
        {"region": "North", "year": "2026", "month": "1", "base_amount": 100.0},
        {"region": "North", "year": "2026", "month": "2", "base_amount": 200.0},
    ])
    dims = [
        {"id": "d_reg", "name": "region", "source_column_id": "c_reg", "data_type": "text"},
        {"id": "d_yr", "name": "year", "source_column_id": "c_yr", "data_type": "text"},
        {"id": "d_mo", "name": "month", "source_column_id": "c_mo", "data_type": "text"},
    ]
    hiers = [{
        "id": "h_cal",
        "name": "Calendar",
        "dimension_name": "Time",
        "levels": [
            {"name": "Year", "ordinal": 0, "key_attribute_id": "c_yr"},
            {"name": "Month", "ordinal": 1, "key_attribute_id": "c_mo"},
        ],
    }]
    install_modely(
        monkeypatch,
        router,
        measures=[{"id": "m1", "name": "base_amount", "default_agg": "sum"}],
        dimensions=dims,
    )

    async def get_hiers(*_a, **_k):
        return hiers

    monkeypatch.setattr(xmla_server, "get_model_hierarchies", get_hiers)

    decl = (
        "WITH MEMBER [Hierarchies].[Calendar].[Month].[G] AS Aggregate({"
        "[Hierarchies].[Calendar].[Month].&[2025]&[1], "
        "[Hierarchies].[Calendar].[Month].&[2025]&[2], "
        "[Hierarchies].[Calendar].[Month].&[2026]&[1], "
        "[Hierarchies].[Calendar].[Month].&[2026]&[2]}) "
    )

    # Extract both published ancestor-qualified calculated-group identities.
    full = parse_dataset(await execute(
        f"{decl}SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{[Hierarchies].[Calendar].[Month].Members, [Hierarchies].[Calendar].[Month].[G]}} ON ROWS "
        f"FROM [{CATALOG}]",
        session_id="",
    ))
    assert full.fault is None, full.fault
    group_members = [
        pos[0] for pos in full.axes["Axis1"]
        if pos[0].get("Caption") == "G"
    ]
    assert len(group_members) == 2
    year_2025 = canonical_member_uname("[Hierarchies].[Calendar]", "Year", ["2025"], is_multi_level=True)
    year_2026 = canonical_member_uname("[Hierarchies].[Calendar]", "Year", ["2026"], is_multi_level=True)
    by_parent = {m.get("PARENT_UNIQUE_NAME"): m["UName"] for m in group_members}
    assert set(by_parent) == {year_2025, year_2026}
    g_2025 = by_parent[year_2025]
    g_2026 = by_parent[year_2026]
    assert g_2025 != g_2026

    # Full ordinary Month level + 2025 group only omits the 2026 group.
    with_2025 = parse_dataset(await execute(
        f"{decl}SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{[Hierarchies].[Calendar].[Month].Members, {g_2025}}} ON ROWS FROM [{CATALOG}]",
        session_id="",
    ))
    assert with_2025.fault is None, with_2025.fault
    unames_2025 = [u[0] for u in with_2025.unames("Axis1")]
    assert g_2025 in unames_2025 and g_2026 not in unames_2025
    assert len(unames_2025) == 5
    values_2025 = {u[0]: float(r[0]) for u, r in zip(with_2025.unames("Axis1"), with_2025.grid())}
    assert values_2025[g_2025] == 30.0

    # Selecting 2025 group alone returns only 30.
    only_2025 = parse_dataset(await execute(
        f"{decl}SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{{g_2025}}} ON ROWS FROM [{CATALOG}]",
        session_id="",
    ))
    assert only_2025.fault is None, only_2025.fault
    assert only_2025.unames("Axis1") == [(g_2025,)]
    assert [float(r[0]) for r in only_2025.grid()] == [30.0]

    # Selecting 2026 then 2025 explicitly preserves both distinct coordinates in authored order.
    both_rev = parse_dataset(await execute(
        f"{decl}SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{{g_2026}, {g_2025}}} ON ROWS FROM [{CATALOG}]",
        session_id="",
    ))
    assert both_rev.fault is None, both_rev.fault
    assert both_rev.unames("Axis1") == [(g_2026,), (g_2025,)]
    assert [float(r[0]) for r in both_rev.grid()] == [300.0, 30.0]

    # CrossJoin with another hierarchy preserves the selected ancestor coordinate.
    cj = parse_dataset(await execute(
        f"{decl}SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"CrossJoin({{[Dimensions].[region].Members}}, {{{g_2025}}}) ON ROWS FROM [{CATALOG}]",
        session_id="",
    ))
    assert cj.fault is None, cj.fault
    assert len(cj.axes["Axis1"]) == 1
    cj_members = cj.axes["Axis1"][0]
    cal_member = next(m for m in cj_members if m["Hierarchy"] == "[Hierarchies].[Calendar]")
    assert cal_member["UName"] == g_2025
    assert cal_member["LName"] == "[Hierarchies].[Calendar].[Month]"
    assert cal_member["PARENT_UNIQUE_NAME"] == year_2025
    assert [float(r[0]) for r in cj.grid()] == [30.0]
