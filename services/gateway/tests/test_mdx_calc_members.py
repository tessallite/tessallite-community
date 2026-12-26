"""Tests for MDX calculated member evaluation (Show Values As)."""
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from shared.connector_qualify import quote_identifier
from src.dax.ts_mdx_parser import parse_mdx
from src.dax.member_uname import canonical_member_uname, escape_member_key
from src.dax.mdx_calc_members import (
    CalcMember,
    ReQuerySpec,
    parse_calc_members,
    evaluate_calc_members,
    plan_aggregate_requeried,
    build_requery_sql,
)


def _make_rows(*tuples_):
    """Build row dicts from (dim_val, measure_val) pairs."""
    rows = []
    for dim_val, amount in tuples_:
        rows.append({"Region": dim_val, "Amount": amount})
    return rows


def _published(name: str, dimensions_meta: list[dict], hierarchy_defs: list[dict] = ()) -> str:
    """The unique name a response publishes for a statement-form *name*.

    Statements reach the response builder in the internal ``[Name].[Name]``
    form; the response groups flat fields under ``[Dimensions]`` and
    multi-level hierarchies under ``[Hierarchies]`` on the wire.
    """
    from src.dax.cube_model import wire_hierarchy_map
    from src.dax.mdx_execute import _to_wire

    return _to_wire(name, wire_hierarchy_map(dimensions_meta, list(hierarchy_defs)))


def _statement(published: str, dimensions_meta: list[dict], hierarchy_defs: list[dict] = ()) -> str:
    """The statement form of a published unique name, as the XMLA entry reads it."""
    from src.dax.cube_model import wire_hierarchy_map
    from src.dax.mdx_execute import _to_wire

    inbound = {wire: internal for internal, wire in wire_hierarchy_map(
        dimensions_meta, list(hierarchy_defs),
    ).items()}
    return _to_wire(published, inbound)


def test_review_rank_ordinal_includes_a_member_with_an_empty_measure():
    """Bug-10820/CG-01: ordinal membership includes the empty-valued member."""
    parsed = parse_mdx(
        "WITH MEMBER [Measures].[Position] AS "
        "Rank([Region].[Region].CurrentMember, "
        "Order([Region].[Region].Members, [Measures].[Amount], BDESC)) "
        "SELECT {[Measures].[Position]} ON 0 FROM [demo]"
    )
    rows = _make_rows(("A", 100), ("B", 50), ("C", None))
    evaluate_calc_members(parse_calc_members(parsed.with_members), rows, ["Amount"], ["Region"])
    assert [row["Position"] for row in rows] == [1, 2, 3]


@pytest.mark.parametrize(
    "selected, others, expected",
    [
        (None, [("", 20), ("(blank)", 30), (1, 40)], 10),
        ("", [(None, 10), ("(blank)", 30), (1, 40)], 20),
        ("(blank)", [(None, 10), ("", 20), (1, 40)], 30),
        (7, [(None, 10), ("", 20), (7.0, 30)], 40),
        (1.5, [(None, 10), ("", 20), (2, 40)], 30),
        (True, [(None, 10), ("", 20), (1, 40)], 50),
    ],
)
def test_canonical_flat_typed_aggregate_identity_and_requery(selected, others, expected):
    """Discovery's flat names keep typed Aggregate totals and re-query keys distinct."""
    ref = canonical_member_uname("[Region].[Region]", "Region", [selected], is_multi_level=False)
    parsed = parse_mdx(
        f"WITH MEMBER [Region].[Region].[Bundle] AS Aggregate({{{ref}}}) "
        "SELECT {[Measures].[Amount]} ON COLUMNS FROM [demo]"
    )
    calcs = parse_calc_members(parsed.with_members)
    assert calcs[0].aggregate_members == [selected]

    data = _make_rows((selected, expected), *others)
    evaluate_calc_members(calcs, data, ["Amount"], ["Region"])
    assert next(row["Amount"] for row in data if row["Region"] == "Bundle") == expected

    partitioned = [dict(row, Country="selected" if index == 0 else "other") for index, row in enumerate(_make_rows((selected, expected), *others))]
    specs = plan_aggregate_requeried(
        calcs, [{"name": "Amount", "default_agg": "avg"}],
        "demo", ["Region", "Country"], partitioned,
    )
    assert all(spec.members == [selected] for spec in specs)


def test_review_aggregate_keeps_source_key_case_identity():
    """Bug-10824/CG-04: MDX identifiers and exact source keys differ."""
    parsed = parse_mdx(
        "WITH MEMBER [Region].[Region].[Bundle] AS "
        "2 * Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]}) "
        "SELECT {[Measures].[Amount]} ON 0, "
        "{[Region].[Region].Members, [Region].[Region].[Bundle]} ON 1 FROM [demo]"
    )
    rows = _make_rows(("A", 40), ("a", 500), ("B", 60))
    evaluate_calc_members(parse_calc_members(parsed.with_members), rows, ["Amount"], ["Region"])
    assert next(row["Amount"] for row in rows if row["Region"] == "Bundle") == 200


@pytest.mark.parametrize("direction,expected", [("ASC", [2, 3, 1, 4]), ("BDESC", [2, 3, 4, 1])])
@pytest.mark.parametrize("wrapper", ["{}", "2 * ({})"])
def test_bug10820_ordinal_empty_and_ties_survive_complete_wrapper(direction, expected, wrapper):
    rank = f"Rank([Region].[Region].CurrentMember, Order([Region].[Region].Members, [Measures].[Amount], {direction}))"
    expression = wrapper.format(rank)
    parsed = parse_mdx(f"WITH MEMBER [Measures].[Position] AS {expression} SELECT {{[Measures].[Position]}} ON 0 FROM [demo]")
    rows = _make_rows(("A", 50), ("B", 50), ("C", None), ("D", 100))
    evaluate_calc_members(parse_calc_members(parsed.with_members), rows, ["Amount"], ["Region"])
    factor = 2 if wrapper.startswith("2") else 1
    assert [row["Position"] for row in rows] == [value * factor for value in expected]
    numeric = parse_calc_members(parse_mdx("WITH MEMBER [Measures].[NumericRank] AS Rank([Region].[Region].CurrentMember, [Region].[Region].Members, [Measures].[Amount]) SELECT {[Measures].[NumericRank]} ON 0 FROM [demo]").with_members)
    evaluate_calc_members(numeric, rows, ["Amount"], ["Region"])
    assert [row["NumericRank"] for row in rows] == [2, 2, 4, 1]


@pytest.mark.parametrize("wrapper,factor", [("{}", 1), ("2 * ({})", 2)])
@pytest.mark.parametrize("key,rows,expected", [
    ("A", [("A", 40), ("a", 500), ("B", 60)], 40),
    ("1", [(1, 40), ("01", 500), ("1", 60)], 100),
    ("None", [(None, 500), ("", 600), ("None", 40)], 40),
    ("(blank)", [(None, 40), ("", 60), ("None", 500)], 100),
])
def test_bug10824_plain_wrapped_and_requery_share_existing_member_identity(wrapper, factor, key, rows, expected):
    expression = wrapper.format(f"Aggregate({{[Region].[Region].&[{key}]}})")
    parsed = parse_mdx(f"WITH MEMBER [Region].[Region].[Bundle] AS {expression} SELECT {{[Measures].[Amount]}} ON 0 FROM [demo]")
    calcs = parse_calc_members(parsed.with_members)
    data = _make_rows(*rows)
    evaluate_calc_members(calcs, data, ["Amount"], ["Region"])
    assert next(row["Amount"] for row in data if row["Region"] == "Bundle") == expected * factor
    # Non-composable groups use the same exact selection when partitioning.
    partitioned = [dict(row, Country="selected" if index == len(rows)-1 else "other") for index, row in enumerate(_make_rows(*rows))]
    specs = plan_aggregate_requeried(calcs, [{"name": "Amount", "default_agg": "avg"}], "demo", ["Region", "Country"], partitioned)
    assert all(spec.members == [key] for spec in specs)
    assert len(specs) == (2 if key == "1" else 1)


@pytest.mark.parametrize("selected,expected", [(None, 10), ("", 20), ("(blank)", 30)])
def test_aggregate_typed_blank_like_keys_remain_distinct(selected, expected):
    from src.dax.member_uname import escape_member_key

    member = f"[Region].[Region].&[{escape_member_key(selected)}]"
    parsed = parse_mdx(
        f"WITH MEMBER [Region].[Region].[Bundle] AS Aggregate({{{member}}}) "
        "SELECT {[Measures].[Amount]} ON 0, "
        "{[Region].[Region].Members, [Region].[Region].[Bundle]} ON 1 FROM [demo]"
    )
    calcs = parse_calc_members(parsed.with_members)
    rows = _make_rows((None, 10), ("", 20), ("(blank)", 30))
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    assert next(row["Amount"] for row in rows if row["Region"] == "Bundle") == expected


@pytest.mark.parametrize("selected,expected", [(None, 10), ("", 20), ("(blank)", 30)])
def test_aggregate_typed_blank_like_hierarchy_paths_keep_ancestor_identity(selected, expected):
    from src.dax.member_uname import escape_member_key

    member = (
        "[Calendar].[Calendar].[Month].&["
        f"{escape_member_key(2025)}]&[{escape_member_key(selected)}]"
    )
    parsed = parse_mdx(
        f"WITH MEMBER [Calendar].[Calendar].[Bundle] AS Aggregate({{{member}}}) "
        "SELECT {[Measures].[Amount]} ON 0, "
        "{[Calendar].[Calendar].[Month].Members, [Calendar].[Calendar].[Bundle]} "
        "ON 1 FROM [demo]"
    )
    calcs = parse_calc_members(parsed.with_members)
    rows = [
        {"Year": 2025, "Month": None, "Amount": 10},
        {"Year": 2025, "Month": "", "Amount": 20},
        {"Year": 2025, "Month": "(blank)", "Amount": 30},
        {"Year": 2026, "Month": None, "Amount": 100},
        {"Year": 2026, "Month": "", "Amount": 200},
        {"Year": 2026, "Month": "(blank)", "Amount": 300},
    ]
    evaluate_calc_members(
        calcs, rows, ["Amount"], ["Year", "Month"],
        hierarchy_level_dims={"Calendar": ["Year", "Month"]},
    )
    assert next(row["Amount"] for row in rows if row["Month"] == "Bundle") == expected


def test_aggregate_partitions_keep_blank_like_source_identity():
    parsed = parse_mdx(
        "WITH MEMBER [Region].[Region].[Bundle] AS "
        "Aggregate({[Region].[Region].&[A]}) "
        "SELECT {[Measures].[Amount]} ON 0 FROM [demo]"
    )
    calcs = parse_calc_members(parsed.with_members)
    rows = [
        {"Region": "A", "Country": None, "Amount": 10},
        {"Region": "A", "Country": "", "Amount": 20},
        {"Region": "A", "Country": "(blank)", "Amount": 30},
    ]
    specs = plan_aggregate_requeried(
        calcs, [{"name": "Amount", "default_agg": "avg"}],
        "demo", ["Region", "Country"], rows,
    )
    assert len(specs) == 3
    assert len({spec.partition_key for spec in specs}) == 3
    sql_by_source = {
        next(iter(spec.blank_sources["Country"])): build_requery_sql(spec)
        for spec in specs
    }
    assert '"Country" IS NULL' in sql_by_source["null_only"]
    assert "\"Country\" = ''" in sql_by_source["empty_only"]
    assert "\"Country\" = '(blank)'" in sql_by_source["literal"]


@pytest.mark.parametrize("direction", ["ASC", "BDESC"])
@pytest.mark.parametrize("values", [[100, 100, 50], [100, 75, 50]])
def test_bug10820_two_argument_rank_is_ordinal(direction, values):
    expression = f"Rank([Region].[Region].CurrentMember, Order([Region].[Region].Members, [Measures].[Amount], {direction}))"
    parsed = parse_mdx(f"WITH MEMBER [Measures].[Position] AS {expression} SELECT {{[Measures].[Position]}} ON 0 FROM [demo]")
    calcs = parse_calc_members(parsed.with_members)
    rows = _make_rows(*zip(["A", "B", "C"], values))
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    expected_order = sorted(range(3), key=lambda i: values[i], reverse=direction == "BDESC")
    assert [rows[i]["Position"] for i in expected_order] == [1, 2, 3]
    three = parse_calc_members(parse_mdx("WITH MEMBER [Measures].[Position] AS Rank([Region].[Region].CurrentMember, [Region].[Region].Members, [Measures].[Amount]) SELECT {[Measures].[Position]} ON 0 FROM [demo]").with_members)
    evaluate_calc_members(three, rows, ["Amount"], ["Region"])
    assert [row["Position"] for row in rows] == ([1, 1, 3] if values[0] == values[1] else [1, 2, 3])


@pytest.mark.parametrize("expression,expected", [
    ("Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]})", 100),
    ("2 * Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]})", 200),
    ("Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]}) + 7", 107),
    ("(Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]})) / 2", 50),
    ("Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]}, [Measures].[Amount] * 2)", 200),
])
def test_bug10818_aggregate_preserves_complete_arithmetic(expression, expected):
    from src.dax.mdx_calc_members import selected_aggregate_axis_members
    parsed = parse_mdx(f"WITH MEMBER [Region].[Region].[Bundle] AS {expression} SELECT {{[Measures].[Amount]}} ON 0, {{[Region].[Region].[Bundle]}} ON 1 FROM [demo]")
    calcs = parse_calc_members(parsed.with_members)
    assert len(selected_aggregate_axis_members(parsed.axes[1].raw_expr, calcs)) == 1
    rows = _make_rows(("A", 40), ("B", 60), ("C", 900))
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    assert next(row["Amount"] for row in rows if row["Region"] == "Bundle") == expected


@pytest.mark.parametrize("group", ["A", "a"])
def test_custom_group_and_same_named_source_member_stay_separate(group):
    """A custom group and a source member sharing a name keep distinct identities and cells."""
    from xml.etree import ElementTree
    from src.dax.mdx_execute import build_real_execute_response
    from src.dax.member_uname import CalculatedGroupKey, canonical_member_uname

    declaration = (
        f"WITH MEMBER [Region].[Region].[{group}] AS "
        "Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]}) "
    )
    reserved_uname = canonical_member_uname(
        "[Region].[Region]", "Region", [CalculatedGroupKey(group)], is_multi_level=False,
    )
    assert reserved_uname not in {"[Region].[Region].[A]", "[Region].[Region].[a]"}
    dimensions_meta = [{"name": "Region"}]
    genuine_ref = "[Region].[Region].[A]"
    published_genuine = _published(genuine_ref, dimensions_meta)
    published_group = _published(reserved_uname, dimensions_meta)
    assert published_genuine == "[Dimensions].[Region].[A]"

    def _run(axis_expr: str, source_rows: list[dict]) -> tuple[list[str], list[str], dict[int, float]]:
        xml = build_real_execute_response(
            mdx=f"{declaration}SELECT {{[Measures].[Amount]}} ON 0, {axis_expr} ON 1 FROM [demo]",
            catalog="demo", columns=["Region", "Amount"], rows=source_rows,
            measures_meta=[{"name": "Amount", "default_agg": "sum"}],
            dimensions_meta=dimensions_meta, axis_format="tupleformat",
        )
        root = ElementTree.fromstring(xml)
        axis = root.find(".//{*}Axis[@name='Axis1']")
        unames = [el.text for el in axis.findall(".//{*}UName")]
        captions = [el.text for el in axis.findall(".//{*}Caption")]
        cells = {
            int(cell.attrib["CellOrdinal"]): float(value)
            for cell in root.findall(".//{*}Cell")
            if (value := cell.findtext("{*}Value"))
        }
        return unames, captions, cells

    # Simultaneous full-level display using the reserved calculated-group UName.
    unames, captions, cells = _run(
        f"{{[Region].[Region].Members, {reserved_uname}}}",
        _make_rows(("A", 40), ("B", 60), ("C", 900)),
    )
    assert unames == [
        published_genuine, "[Dimensions].[Region].[B]",
        "[Dimensions].[Region].[C]", published_group,
    ]
    assert captions == ["A", "B", "C", group]
    assert cells == {0: 40.0, 1: 60.0, 2: 900.0, 3: 100.0}

    # Replaying the reserved group UName alone returns only the group total (100).
    unames, captions, cells = _run(
        f"{{{reserved_uname}}}", _make_rows(("A", 40), ("B", 60)),
    )
    assert unames == [published_group]
    assert captions == [group]
    assert cells == {0: 100.0}

    # Explicitly selecting the genuine source member by key returns 40, not 100.
    unames, captions, cells = _run(
        "{[Region].[Region].&[A]}", _make_rows(("A", 40)),
    )
    assert unames == [published_genuine]
    assert captions == ["A"]
    assert cells == {0: 40.0}

    # Explicit mixed sets keep both orders and omit calculation-only input members.
    unames, captions, cells = _run(
        f"{{[Region].[Region].&[A], {reserved_uname}}}",
        _make_rows(("A", 40), ("B", 60)),
    )
    assert unames == [published_genuine, published_group]
    assert captions == ["A", group]
    assert cells == {0: 40.0, 1: 100.0}

    unames, captions, cells = _run(
        f"{{{reserved_uname}, [Region].[Region].&[A]}}",
        _make_rows(("A", 40), ("B", 60)),
    )
    assert unames == [published_group, published_genuine]
    assert captions == [group, "A"]
    assert cells == {0: 100.0, 1: 40.0}

    # An explicitly selected source member outside the group's inputs is retained
    # while calculation-only input members stay hidden.
    unames, captions, cells = _run(
        f"{{[Region].[Region].&[C], {reserved_uname}}}",
        _make_rows(("A", 40), ("B", 60), ("C", 900)),
    )
    assert unames == ["[Dimensions].[Region].[C]", published_group]
    assert captions == ["C", group]
    assert cells == {0: 900.0, 1: 100.0}

    # Genuine duplicate coordinates with conflicting values remain refused.
    with pytest.raises(ValueError, match="Two different values were computed for one cell"):
        _run(
            f"{{[Region].[Region].Members, {reserved_uname}}}",
            _make_rows(("A", 40), ("A", 99), ("B", 60)),
        )


def test_same_named_custom_groups_across_dimensions_keep_distinct_partitions_and_cells():
    """Cross-dimensional groups sharing source keys stay separate in planning, evaluation and XMLA."""
    from xml.etree import ElementTree
    from src.dax.mdx_execute import build_real_execute_response
    from src.dax.member_uname import CalculatedGroupKey, canonical_member_uname, member_key_identity

    src_a = "[Region].[Region].[A]"
    grp_a = canonical_member_uname("[Region].[Region]", "Region", [CalculatedGroupKey("A")], is_multi_level=False)
    src_x = "[Product].[Product].[X]"
    grp_x = canonical_member_uname("[Product].[Product]", "Product", [CalculatedGroupKey("X")], is_multi_level=False)
    mdx = (
        "WITH MEMBER [Region].[Region].[A] AS Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]}) "
        "MEMBER [Product].[Product].[X] AS Aggregate({[Product].[Product].&[X], [Product].[Product].&[Y]}) "
        "SELECT {[Measures].[Amount]} ON 0, "
        f"CrossJoin({{[Region].[Region].Members, {grp_a}}}, "
        f"{{[Product].[Product].Members, {grp_x}}}) ON 1 FROM [demo]"
    )
    rows = [
        {"Region": "A", "Product": "X", "Amount": 10},
        {"Region": "A", "Product": "Y", "Amount": 30},
        {"Region": "B", "Product": "X", "Amount": 100},
        {"Region": "B", "Product": "Y", "Amount": 300},
        {"Region": "C", "Product": "Z", "Amount": 9000},
    ]
    xml = build_real_execute_response(
        mdx=mdx, catalog="demo", columns=["Region", "Product", "Amount"],
        rows=[dict(r) for r in rows],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dimensions_meta=[{"name": "Region"}, {"name": "Product"}],
        axis_format="tupleformat",
    )
    root = ElementTree.fromstring(xml)
    tuples = [
        tuple(el.text for el in tup.findall(".//{*}UName"))
        for tup in root.findall(".//{*}Axis[@name='Axis1']//{*}Tuple")
    ]
    cells = {
        int(cell.attrib["CellOrdinal"]): float(value)
        for cell in root.findall(".//{*}Cell")
        if (value := cell.findtext("{*}Value"))
    }
    by_tuple = {coord: cells[idx] for idx, coord in enumerate(tuples)}
    dims_meta = [{"name": "Region"}, {"name": "Product"}]

    def coord(*names: str) -> tuple[str, ...]:
        return tuple(_published(name, dims_meta) for name in names)

    assert by_tuple[coord(src_a, src_x)] == 10.0
    assert by_tuple[coord(grp_a, src_x)] == 110.0
    assert by_tuple[coord(src_a, grp_x)] == 40.0
    assert by_tuple[coord(grp_a, grp_x)] == 440.0

    # The non-additive planner keeps the genuine partition ("X",) separate from
    # the same-named group partition X. Groups are planned in the evaluator's
    # order (Product, then Region), so Region's group partitions over Product's.
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    specs = plan_aggregate_requeried(
        calcs, [{"name": "Amount", "default_agg": "avg"}], "demo", ["Region", "Product"], rows,
    )
    region_specs = [spec for spec in specs if spec.dim_col == "Region"]
    by_part = {spec.partition_key: spec for spec in region_specs}
    assert ("X",) in by_part and not by_part[("X",)].partition_member_sets
    group_part = (member_key_identity(CalculatedGroupKey("X")),)
    assert group_part in by_part and by_part[group_part].partition_member_sets == {"Product": ["X", "Y"]}


def test_reserved_custom_group_identity_round_trips_through_filters_and_session():
    """Axis filters, session declarations and SQL literal guards respect reserved group identity."""
    from src.dax.mdx_literals import _where_literal
    from src.dax.member_uname import CalculatedGroupKey, canonical_member_uname
    from src.dax.session_calc_members import declare_in_statement
    from src.dax.xmla_server import _mdx_extract_axis_member_filters

    reserved_a = canonical_member_uname("[Region].[Region]", "Region", [CalculatedGroupKey("A")], is_multi_level=False)
    reserved_b = canonical_member_uname("[Region].[Region]", "Region", [CalculatedGroupKey("B")], is_multi_level=False)
    reserved_c = canonical_member_uname("[Region].[Region]", "Region", [CalculatedGroupKey("C")], is_multi_level=False)
    calcs = parse_calc_members(parse_mdx(
        "WITH MEMBER [Region].[Region].[A] AS Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]}) "
        "MEMBER [Region].[Region].[B] AS Aggregate({[Region].[Region].&[B], [Region].[Region].&[C]}) "
        "MEMBER [Region].[Region].[C] AS Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]}) "
        "SELECT {[Measures].[Amount]} ON 0 FROM [demo]"
    ).with_members)

    # Reserved UName alone expands to the group's declared source members.
    assert _mdx_extract_axis_member_filters(f"{{{reserved_a}}}", {"Region"}, calc_members=calcs) == {
        "Region": ["A", "B"],
    }
    # Simultaneous full level + reserved UName leaves the level unfiltered.
    assert _mdx_extract_axis_member_filters(
        f"{{[Region].[Region].Members, {reserved_a}}}", {"Region"}, calc_members=calcs,
    ) == {}
    # Two same-name groups whose members overlap retain every declared member.
    assert _mdx_extract_axis_member_filters(
        f"{{{reserved_a}, {reserved_b}}}", {"Region"}, calc_members=calcs,
    ) == {"Region": ["A", "B", "C"]}
    # Explicit mixed sets unite displayed ordinary members with calculation inputs
    # without dropping a same-named ordinary member outside the group's inputs.
    assert _mdx_extract_axis_member_filters(
        f"{{[Region].[Region].&[A], {reserved_a}}}", {"Region"}, calc_members=calcs,
    ) == {"Region": ["A", "B"]}
    assert _mdx_extract_axis_member_filters(
        f"{{[Region].[Region].&[C], {reserved_a}}}", {"Region"}, calc_members=calcs,
    ) == {"Region": ["C", "A", "B"]}
    assert _mdx_extract_axis_member_filters(
        f"{{[Region].[Region].&[C], {reserved_c}}}", {"Region"}, calc_members=calcs,
    ) == {"Region": ["C", "A", "B"]}
    # Explicit source key keeps only that source member.
    assert _mdx_extract_axis_member_filters("{[Region].[Region].&[A]}", {"Region"}, calc_members=calcs) == {
        "Region": ["A"],
    }
    # Session declarations recognize the reserved UName on refresh and ignore explicit keys.
    session_defs = [{
        "name": "[Region].[Region].[A]",
        "expression": "Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]})",
        "definition": " AS Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]})",
    }]
    rewritten = declare_in_statement(
        f"SELECT {{[Measures].[Amount]}} ON 0, {{{reserved_a}}} ON 1 FROM [demo]",
        session_defs,
    )
    assert "WITH MEMBER [Region].[Region].[A]" in rewritten
    explicit_key_stmt = "SELECT {[Measures].[Amount]} ON 0, {[Region].[Region].&[A]} ON 1 FROM [demo]"
    assert declare_in_statement(explicit_key_stmt, session_defs) == explicit_key_stmt
    # An undeclared calculated-group key never becomes a physical SQL filter literal.
    with pytest.raises(ValueError, match="not declared"):
        _where_literal(CalculatedGroupKey("A"), "text")


@pytest.mark.parametrize("on_columns", [False, True])
def test_mixed_authored_and_reserved_calculated_group_references_keep_all_groups_and_order(on_columns):
    """Mixing authored and reserved group references on rows or columns preserves every group in order."""
    from xml.etree import ElementTree
    from src.dax.mdx_execute import build_real_execute_response
    from src.dax.member_uname import CalculatedGroupKey, canonical_member_uname

    auth_g1 = "[Region].[Region].[G1]"
    auth_g2 = "[Region].[Region].[G2]"
    res_g1 = canonical_member_uname("[Region].[Region]", "Region", [CalculatedGroupKey("G1")], is_multi_level=False)
    res_g2 = canonical_member_uname("[Region].[Region]", "Region", [CalculatedGroupKey("G2")], is_multi_level=False)
    declaration = (
        "WITH MEMBER [Region].[Region].[G1] AS Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]}) "
        "MEMBER [Region].[Region].[G2] AS Aggregate({[Region].[Region].&[B], [Region].[Region].&[C]}) "
    )
    cases = [
        (f"{{{auth_g1}, {res_g2}}}", [res_g1, res_g2], ["G1", "G2"], {0: 100.0, 1: 960.0}),
        (f"{{{res_g1}, {auth_g2}}}", [res_g1, res_g2], ["G1", "G2"], {0: 100.0, 1: 960.0}),
        (f"{{{res_g2}, {auth_g1}}}", [res_g2, res_g1], ["G2", "G1"], {0: 960.0, 1: 100.0}),
        (f"{{{auth_g1}, {auth_g2}}}", [res_g1, res_g2], ["G1", "G2"], {0: 100.0, 1: 960.0}),
        (f"{{{res_g1}, {res_g2}}}", [res_g1, res_g2], ["G1", "G2"], {0: 100.0, 1: 960.0}),
    ]
    for group_set, expected_unames, expected_captions, expected_cells in cases:
        if on_columns:
            mdx = f"{declaration}SELECT {group_set} ON 0, {{[Measures].[Amount]}} ON 1 FROM [demo]"
            axis_name = "Axis0"
        else:
            mdx = f"{declaration}SELECT {{[Measures].[Amount]}} ON 0, {group_set} ON 1 FROM [demo]"
            axis_name = "Axis1"
        xml = build_real_execute_response(
            mdx=mdx,
            catalog="demo",
            columns=["Region", "Amount"],
            rows=_make_rows(("A", 40), ("B", 60), ("C", 900)),
            measures_meta=[{"name": "Amount", "default_agg": "sum"}],
            dimensions_meta=[{"name": "Region"}],
            axis_format="tupleformat",
        )
        root = ElementTree.fromstring(xml)
        axis = root.find(f".//{{*}}Axis[@name='{axis_name}']")
        assert [el.text for el in axis.findall(".//{*}UName")] == [
            _published(name, [{"name": "Region"}]) for name in expected_unames
        ]
        assert [el.text for el in axis.findall(".//{*}Caption")] == expected_captions
        cells = {
            int(cell.attrib["CellOrdinal"]): float(value)
            for cell in root.findall(".//{*}Cell")
            if (value := cell.findtext("{*}Value"))
        }
        assert cells == expected_cells


def test_multi_level_reserved_calculated_group_preserves_ancestor_coordinates():
    """Ancestor-qualified reserved group identities stay independently selectable across levels and CrossJoin."""
    import json
    from xml.etree import ElementTree
    from src.dax.mdx_execute import (
        _crossjoin_literal_members,
        build_real_execute_response,
        crossjoin_axis_domains,
    )
    from src.dax.xmla_server import _CORRELATED_FILTER_KEY, _mdx_extract_axis_member_filters

    declaration = (
        "WITH MEMBER [Calendar].[Calendar].[Month].[G] AS Aggregate({"
        "[Calendar].[Calendar].[Month].&[2025]&[1], "
        "[Calendar].[Calendar].[Month].&[2025]&[2], "
        "[Calendar].[Calendar].[Month].&[2026]&[1], "
        "[Calendar].[Calendar].[Month].&[2026]&[2]}) "
    )
    dims_meta = [
        {"id": "d1", "name": "year", "source_column_id": "c1", "data_type": "text"},
        {"id": "d2", "name": "month", "source_column_id": "c2", "data_type": "text"},
    ]
    hier_defs = [{
        "name": "Calendar",
        "dimension_name": "Time",
        "levels": [
            {"name": "Year", "ordinal": 0, "key_attribute_id": "c1"},
            {"name": "Month", "ordinal": 1, "key_attribute_id": "c2"},
        ],
    }]
    measures_meta = [{"name": "Amount", "default_agg": "sum"}]
    base_rows = [
        {"year": "2025", "month": "1", "Amount": 10},
        {"year": "2025", "month": "2", "Amount": 20},
        {"year": "2026", "month": "1", "Amount": 100},
        {"year": "2026", "month": "2", "Amount": 200},
    ]

    def _run(axis_expr: str, source_rows: list[dict] | None = None):
        xml = build_real_execute_response(
            mdx=f"{declaration}SELECT {{[Measures].[Amount]}} ON 0, {axis_expr} ON 1 FROM [demo]",
            catalog="demo",
            columns=["year", "month", "Amount"],
            rows=[dict(r) for r in (base_rows if source_rows is None else source_rows)],
            measures_meta=measures_meta,
            dimensions_meta=dims_meta,
            hierarchy_defs=hier_defs,
            axis_format="tupleformat",
        )
        root = ElementTree.fromstring(xml)
        published = root.findall(".//{*}Axis[@name='Axis1']//{*}Member")
        assert all(
            m.findtext("{*}UName").startswith("[Hierarchies].[Calendar].") for m in published
        )
        # Replays use the statement form the XMLA entry gives each published name.
        members = [
            {
                "uname": _statement(m.findtext("{*}UName"), dims_meta, hier_defs),
                "caption": m.findtext("{*}Caption"),
                "lname": _statement(m.findtext("{*}LName"), dims_meta, hier_defs),
                "parent": _statement(m.findtext("{*}PARENT_UNIQUE_NAME") or "", dims_meta, hier_defs),
            }
            for m in published
        ]
        cells = {
            int(cell.attrib["CellOrdinal"]): float(value)
            for cell in root.findall(".//{*}Cell")
            if (value := cell.findtext("{*}Value"))
        }
        return members, cells

    def _member(level: str, *keys: str) -> str:
        return canonical_member_uname("[Calendar].[Calendar]", level, list(keys), is_multi_level=True)

    # Obtain both actual published multi-level calculated-group identities.
    full_members, full_cells = _run(
        "{[Calendar].[Calendar].[Month].Members, [Calendar].[Calendar].[Month].[G]}",
    )
    by_parent = {m["parent"]: m["uname"] for m in full_members if m["caption"] == "G"}
    assert set(by_parent) == {_member("Year", "2025"), _member("Year", "2026")}
    g_2025 = by_parent[_member("Year", "2025")]
    g_2026 = by_parent[_member("Year", "2026")]
    assert g_2025 != g_2026
    assert full_cells == {0: 10.0, 1: 20.0, 2: 100.0, 3: 200.0, 4: 30.0, 5: 300.0}

    # Full ordinary Month level + 2025 group only -> excludes 2026 group.
    members_2025, cells_2025 = _run(f"{{[Calendar].[Calendar].[Month].Members, {g_2025}}}")
    assert [m["uname"] for m in members_2025] == [
        _member("Month", "2025", "1"),
        _member("Month", "2025", "2"),
        _member("Month", "2026", "1"),
        _member("Month", "2026", "2"),
        g_2025,
    ]
    assert members_2025[-1]["lname"] == "[Calendar].[Calendar].[Month]"
    assert members_2025[-1]["parent"] == _member("Year", "2025")
    assert cells_2025 == {0: 10.0, 1: 20.0, 2: 100.0, 3: 200.0, 4: 30.0}

    # Full ordinary Month level + 2026 group only -> excludes 2025 group.
    members_2026, cells_2026 = _run(f"{{[Calendar].[Calendar].[Month].Members, {g_2026}}}")
    assert [m["uname"] for m in members_2026] == [
        _member("Month", "2025", "1"),
        _member("Month", "2025", "2"),
        _member("Month", "2026", "1"),
        _member("Month", "2026", "2"),
        g_2026,
    ]
    assert members_2026[-1]["parent"] == _member("Year", "2026")
    assert cells_2026 == {0: 10.0, 1: 20.0, 2: 100.0, 3: 200.0, 4: 300.0}

    # Both group coordinates explicitly selected in forward and reverse order.
    both_fwd, both_fwd_cells = _run(f"{{{g_2025}, {g_2026}}}")
    assert [m["uname"] for m in both_fwd] == [g_2025, g_2026]
    assert both_fwd_cells == {0: 30.0, 1: 300.0}

    both_rev, both_rev_cells = _run(f"{{{g_2026}, {g_2025}}}")
    assert [m["uname"] for m in both_rev] == [g_2026, g_2025]
    assert both_rev_cells == {0: 300.0, 1: 30.0}

    # Each ancestor-qualified group alone returns only its own partition total.
    only_2025, only_2025_cells = _run(f"{{{g_2025}}}")
    assert [m["uname"] for m in only_2025] == [g_2025]
    assert only_2025_cells == {0: 30.0}

    only_2026, only_2026_cells = _run(f"{{{g_2026}}}")
    assert [m["uname"] for m in only_2026] == [g_2026]
    assert only_2026_cells == {0: 300.0}

    # Explicit mixed multi-level set keeps displayed member + group, hiding calc-only Month 2.
    mixed_members, mixed_cells = _run(f"{{[Calendar].[Calendar].[Month].&[2025]&[1], {g_2025}}}")
    assert [m["uname"] for m in mixed_members] == [
        _member("Month", "2025", "1"),
        g_2025,
    ]
    assert mixed_cells == {0: 10.0, 1: 30.0}

    # Governed axis filter restricts 2025 group alone to 2025 paths only, and
    # unites both ancestors into one correlated alternative list when both are selected.
    calcs = parse_calc_members(parse_mdx(f"{declaration}SELECT {{[Measures].[Amount]}} ON 0 FROM [demo]").with_members)
    hier_map = {"calendar": {"year": "year", "month": "month"}}
    f_2025 = _mdx_extract_axis_member_filters(
        f"{{{g_2025}}}", {"year", "month"}, hierarchy_level_dim_map=hier_map, calc_members=calcs,
    )
    assert "year" not in f_2025 and "month" not in f_2025
    assert [json.loads(e) for e in f_2025[_CORRELATED_FILTER_KEY]] == [
        {"any": [[["year", "2025"], ["month", "1"]], [["year", "2025"], ["month", "2"]]]},
    ]
    f_both = _mdx_extract_axis_member_filters(
        f"{{{g_2025}, {g_2026}}}", {"year", "month"}, hierarchy_level_dim_map=hier_map, calc_members=calcs,
    )
    assert [json.loads(e) for e in f_both[_CORRELATED_FILTER_KEY]] == [
        {"any": [
            [["year", "2025"], ["month", "1"]],
            [["year", "2025"], ["month", "2"]],
            [["year", "2026"], ["month", "1"]],
            [["year", "2026"], ["month", "2"]],
        ]},
    ]
    f_full_2025 = _mdx_extract_axis_member_filters(
        f"{{[Calendar].[Calendar].[Month].Members, {g_2025}}}",
        {"year", "month"}, hierarchy_level_dim_map=hier_map, calc_members=calcs,
    )
    assert f_full_2025 == {}

    # Ranked CrossJoin domain preserves full ancestor coordinates for multi-level groups.
    cj_single = crossjoin_axis_domains(
        f"CrossJoin({{[Region].[Region].[A]}}, {{{g_2025}}})",
        {"[Region].[Region].[A]": 0}, calc_members=calcs,
    )["[Calendar].[Calendar]"]
    assert [
        m["uname"] for m in _crossjoin_literal_members([{"uname": g_2025}], cj_single, require_all=True)
    ] == [g_2025]
    with pytest.raises(ValueError, match="could not resolve its explicit members"):
        _crossjoin_literal_members([{"uname": g_2026}], cj_single, require_all=True)

    cj_both = crossjoin_axis_domains(
        f"CrossJoin({{[Region].[Region].[A]}}, {{{g_2026}, {g_2025}}})",
        {"[Region].[Region].[A]": 0}, calc_members=calcs,
    )["[Calendar].[Calendar]"]
    assert [
        m["uname"]
        for m in _crossjoin_literal_members(
            [{"uname": g_2025}, {"uname": g_2026}], cj_both, require_all=True,
        )
    ] == [g_2026, g_2025]


@pytest.mark.parametrize("operand,outer,expected", [
    (", [Measures].[Amount] * 2", "", "0.00000002"),
    ("", " + 9007199254740993", "9007199254740993.00000001"),
])
def test_custom_group_preserves_exact_values_in_aggregate_arithmetic(operand, outer, expected):
    """Bug-15493: the numeric argument and outer arithmetic preserve exact values."""
    parsed = parse_mdx(
        "WITH MEMBER [Region].[Region].[Bundle] AS "
        f"Aggregate({{[Region].[Region].&[A], [Region].[Region].&[B]}}{operand}){outer} "
        "SELECT {[Measures].[Amount]} ON 0, {[Region].[Region].[Bundle]} ON 1 FROM [demo]"
    )
    rows = _make_rows(
        ("A", "123456789012345678901234567890.12345678"),
        ("B", "-123456789012345678901234567890.12345677"),
    )
    evaluate_calc_members(parse_calc_members(parsed.with_members), rows, ["Amount"], ["Region"])
    assert next(row["Amount"] for row in rows if row["Region"] == "Bundle") == Decimal(expected)


@pytest.mark.parametrize(("operand", "outer", "amounts", "wire"), [
    ("", " + 1", (float("inf"), 2), "INF"),
    (", [Measures].[Amount] * 2", "", (float("-inf"), 2), "-INF"),
    ("", " * 0", (float("inf"), 2), "NaN"),
    (", [Measures].[Amount] * 2", "", (float("inf"), float("-inf")), "NaN"),
])
def test_custom_group_arithmetic_keeps_non_finite_values(operand, outer, amounts, wire):
    from src.dax.mdx_execute import _build_real_cell_data

    parsed = parse_mdx(
        "WITH MEMBER [Region].[Region].[Bundle] AS "
        f"Aggregate({{[Region].[Region].&[A], [Region].[Region].&[B]}}{operand}){outer} "
        "SELECT {[Measures].[Amount]} ON 0, {[Region].[Region].[Bundle]} ON 1 FROM [demo]"
    )
    rows = _make_rows(("A", amounts[0]), ("B", amounts[1]))
    evaluate_calc_members(parse_calc_members(parsed.with_members), rows, ["Amount"], ["Region"])
    grouped = next(row for row in rows if row["Region"] == "Bundle")
    xml = _build_real_cell_data([], [], [], [], ["Amount"], "Amount", [grouped], [])
    assert f'<Value xsi:type="xsd:double">{wire}</Value>' in xml


def test_custom_group_refuses_a_non_numeric_operand_instead_of_treating_it_as_empty():
    parsed = parse_mdx(
        "WITH MEMBER [Region].[Region].[Bundle] AS "
        "Aggregate({[Region].[Region].&[A]}, [Measures].[Amount] * 2) + 1 "
        "SELECT {[Measures].[Amount]} ON 0, {[Region].[Region].[Bundle]} ON 1 FROM [demo]"
    )
    with pytest.raises(ValueError, match="not a number"):
        evaluate_calc_members(parse_calc_members(parsed.with_members), _make_rows(("A", "invalid")),
                              ["Amount"], ["Region"])


@pytest.mark.parametrize("expression", [
    "Aggregate({[Region].[Region].&[A]}, [Measures].[Amount], 2)",
    "Aggregate({[Region].[Region].&[A] * 2})",
    "Unknown(Aggregate({[Region].[Region].&[A]}))",
    "Aggregate([Region].[Region].Members)",
])
def test_bug10818_unsupported_complete_aggregate_faults(expression):
    parsed = parse_mdx(f"WITH MEMBER [Region].[Region].[Bundle] AS {expression} SELECT {{[Measures].[Amount]}} ON 0 FROM [demo]")
    with pytest.raises(ValueError, match="Unsupported MDX"):
        parse_calc_members(parsed.with_members)


@pytest.mark.parametrize("reverse", [False, True])
def test_bug10819_qualified_group_identity_survives_order_and_owner_requeries(reverse):
    definitions = [
        "MEMBER [Region].[Region].[Chosen] AS Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]})",
        "MEMBER [Product].[Product].[Chosen] AS Aggregate({[Product].[Product].&[X], [Product].[Product].&[Y]})",
        "MEMBER [Measures].[Chosen] AS [Measures].[Amount] * 2",
    ]
    if reverse:
        definitions.reverse()
    parsed = parse_mdx("WITH " + " ".join(definitions) + " SELECT {[Measures].[Amount]} ON 0 FROM [demo]")
    calcs = parse_calc_members(parsed.with_members)
    rows = [{"Region": "A", "Product": "X", "Amount": 40}, {"Region": "B", "Product": "Y", "Amount": 60}]
    meta = [{"name": "Amount", "default_agg": "avg"}]
    specs = plan_aggregate_requeried(calcs, meta, "demo", ["Region", "Product"], rows)
    assert len({spec.calc_name for spec in specs}) == 2
    results = {(spec.calc_name, "Amount", spec.partition_key): (150 if spec.dim_col == "Region" else 250) for spec in specs}
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region", "Product"], measures_meta=meta, requery_results=results)
    assert {row["Amount"] for row in rows if row["Region"] == "Chosen" and row["Product"] != "Chosen"} == {150}
    assert {row["Amount"] for row in rows if row["Product"] == "Chosen" and row["Region"] != "Chosen"} == {250}
    assert all("Chosen" in row for row in rows)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("region_first", [False, True])
def test_cross_group_avg_planner_preserves_declared_population(reverse, region_first):
    import sqlite3
    import sqlglot
    from sqlglot import exp
    definitions = [
        f"MEMBER [Region].[Region].[Chosen] AS Aggregate({{[Region].[Region].&[A], [Region].[Region].&[B]}}), SOLVE_ORDER={0 if region_first else 1}",
        f"MEMBER [Product].[Product].[Chosen] AS Aggregate({{[Product].[Product].&[X], [Product].[Product].&[Y]}}), SOLVE_ORDER={1 if region_first else 0}",
        "MEMBER [Measures].[Chosen] AS [Measures].[Amount] * 2",
    ]
    parsed = parse_mdx("WITH " + " ".join(reversed(definitions) if reverse else definitions) + " SELECT {[Measures].[Amount]} ON 0 FROM [demo]")
    calcs = parse_calc_members(parsed.with_members)
    facts = [("A", "X", 10), ("A", "X", 20), ("A", "Y", 30), ("B", "X", 100), ("B", "Y", 300), ("B", "Y", None), ("C", "Z", 9000)]
    meta = [{"name": "Amount", "default_agg": "avg"}]
    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE demo(Region TEXT, Product TEXT, Amount REAL)")
        conn.executemany("INSERT INTO demo VALUES(?,?,?)", facts)
        rows = [dict(zip(["Region", "Product", "Amount"], row)) for row in conn.execute("SELECT Region,Product,AVG(Amount) FROM demo GROUP BY Region,Product")]
        specs = plan_aggregate_requeried(calcs, meta, "demo", ["Region", "Product"], rows)
        from src.dax.member_uname import CalculatedGroupKey, member_key_identity

        cross = [spec for spec in specs if spec.partition_member_sets]
        assert len(cross) == 1
        assert cross[0].partition_key == (member_key_identity(CalculatedGroupKey("Chosen")),)
        assert cross[0].partition_values == ["Chosen"]
        results = {}
        for spec in specs:
            sql = build_requery_sql(spec)
            assert "= 'Chosen'" not in sql
            tree = sqlglot.parse_one(sql, read="postgres")
            tree.set("expressions", [exp.Avg(this=exp.column("Amount"))])
            tree.set("group", None)
            results[(spec.calc_name, spec.measure_name, spec.partition_key)] = conn.execute(tree.sql(dialect="sqlite")).fetchone()[0]
        expected = conn.execute("SELECT AVG(Amount) FROM demo WHERE Region IN ('A','B') AND Product IN ('X','Y')").fetchone()[0]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region", "Product"], measures_meta=meta, requery_results=results)
    completed = [row for row in rows if row["Region"] == row["Product"] == "Chosen"]
    assert len(completed) == 1
    assert completed[0]["Amount"] == expected == 92
    assert completed[0]["Chosen"] == 184


def test_cross_group_planning_retains_typed_blank_partition_identity():
    from src.dax.xmla_server import _translate_requery_partition_identifiers
    from src.dax.mdx_calc_members import BLANK_MEMBER
    calcs = parse_calc_members(parse_mdx(
        "WITH MEMBER [Region].[Region].[Chosen] AS Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]}) "
        "MEMBER [Product].[Product].[Chosen] AS Aggregate({[Product].[Product].&[X], [Product].[Product].&[Y]}) "
        "SELECT {[Measures].[Amount]} ON 0 FROM [demo]"
    ).with_members)
    rows = [{"RegionAlias": region, "ProductAlias": product, "CohortAlias": cohort, "Amount": 1}
            for region in ["A", "B"] for product in ["X", "Y"] for cohort in [None, "", BLANK_MEMBER]]
    specs = plan_aggregate_requeried(calcs, [{"name": "Amount", "default_agg": "avg"}], "demo",
                                    ["RegionAlias", "ProductAlias", "CohortAlias"], rows,
                                    axis_aliases={"RegionAlias": "Region", "ProductAlias": "Product"})
    cross = next(spec for spec in specs if spec.partition_member_sets)
    cross_specs = [spec for spec in specs if spec.partition_member_sets]
    cross_blank_kinds = {source for spec in cross_specs for source in spec.blank_sources["CohortAlias"]}
    assert cross_blank_kinds == {"null_only", "empty_only", "literal"}
    _translate_requery_partition_identifiers(agg_specs=cross_specs, denom_specs=[], axis_aliases={"RegionAlias": "Region", "ProductAlias": "Product", "CohortAlias": "Cohort"})
    sql_parts = []
    for cross in cross_specs:
        assert set(cross.partition_member_sets) <= {"Region", "Product"}
        sql_parts.append(build_requery_sql(cross))
    sql = " ".join(sql_parts)
    assert '"Region" IN' in sql and '"Product" IN' in sql
    assert '"Cohort" IS NULL' in sql and '"Cohort" = ' + chr(39) + chr(39) in sql
    assert '"Cohort" = ' + chr(39) + "(blank)" + chr(39) in sql
    assert "Alias" not in sql and "= 'Chosen'" not in sql


@pytest.mark.parametrize("expression", [
    "2 * Sum(Head([Region].[Region].CurrentMember.Level.Members, 2), [Measures].[Amount])",
])
def test_context_shortcuts_do_not_discard_surrounding_arithmetic(expression):
    """Bug-10807 / CG-01: the consolidated review's exact three red guards."""
    from src.dax.mdx_calc_members import _classify_expression
    calc = CalcMember(name="complete_formula", expression=expression)
    with pytest.raises(ValueError, match="Unsupported MDX"):
        _classify_expression(calc)


def test_calculated_member_names_use_parser_segments_and_unescape_brackets():
    mdx = (
        "WITH MEMBER [Measures].[Gross]] Margin] AS 1 "
        "MEMBER [Geo]] Name].[Geo].[Pinned]] Value] AS 1 "
        "SELECT {[Measures].[Gross]] Margin]} ON 0 FROM [demo]"
    )
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)

    assert parsed.has_error is False
    assert [(calc.name, calc.dim_name) for calc in calcs] == [
        ("Gross] Margin", ""),
        ("Pinned] Value", "Geo] Name"),
    ]


# ---------------------------------------------------------------------------
# B.2 — Percentage calculations
# ---------------------------------------------------------------------------

def test_pct_grand_total_with_sum():
    mdx = '''WITH
MEMBER [Measures].[Pct of Total] AS
  [Measures].[Amount] / ([Measures].[Amount], [Geography].[Geography].[(All)])
SELECT
  {[Measures].[Amount], [Measures].[Pct of Total]} ON COLUMNS,
  [Geography].[Geography].Members ON ROWS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)
    assert len(calcs) == 1
    assert calcs[0].name == "Pct of Total"
    assert calcs[0].calc_type == "pct_grand_total"

    rows = _make_rows(("France", 300), ("Germany", 500), ("UK", 200))
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])

    assert rows[0]["Pct of Total"] == pytest.approx(0.3)
    assert rows[1]["Pct of Total"] == pytest.approx(0.5)
    assert rows[2]["Pct of Total"] == pytest.approx(0.2)


def test_pct_grand_total_with_avg_reaggregated():
    """F-002-04: for a NON-ADDITIVE measure (avg), the grand-total denominator
    must be the measure re-aggregated over the fact grain — NOT the sum of the
    already-averaged leaf cells (sum-of-averages is mathematically wrong).

    Displayed leaf averages 10 and 30 would give a WRONG sum-of-avgs total of 40
    (0.25 / 0.75). The true fact-grain AVG here is 20, so the business-correct
    percentages are 10/20 = 0.5 and 30/20 = 1.5.
    """
    calcs = [CalcMember(
        name="Pct of Total",
        expression="[Measures].[AvgPrice] / ([Measures].[AvgPrice], [Region].[(All)])",
        calc_type="pct_grand_total",
        base_measure="AvgPrice",
    )]
    rows = [
        {"Region": "A", "AvgPrice": 10},
        {"Region": "B", "AvgPrice": 30},
    ]
    measures_meta = [{"name": "AvgPrice", "default_agg": "avg"}]
    # True re-aggregated grand-total AVG over the whole fact grain (from a router
    # re-query), NOT sum-of-cells.
    denom = {("Pct of Total", "__grand__"): 20.0}
    evaluate_calc_members(
        calcs, rows, ["AvgPrice"], ["Region"],
        measures_meta=measures_meta, denom_requery_results=denom,
    )
    assert rows[0]["Pct of Total"] == pytest.approx(0.5)   # 10 / 20 (NOT 0.25)
    assert rows[1]["Pct of Total"] == pytest.approx(1.5)   # 30 / 20 (NOT 0.75)


def test_pct_grand_total_additive_still_sums_cells():
    """An additive (sum) measure keeps the sum-of-cells denominator and needs no
    re-query — the re-aggregation path must not disturb the correct additive case.
    """
    calcs = [CalcMember(
        name="Pct of Total",
        expression="[Measures].[Amount] / ([Measures].[Amount], [Region].[(All)])",
        calc_type="pct_grand_total",
        base_measure="Amount",
    )]
    rows = [
        {"Region": "A", "Amount": 300},
        {"Region": "B", "Amount": 500},
        {"Region": "C", "Amount": 200},
    ]
    measures_meta = [{"name": "Amount", "default_agg": "sum"}]
    evaluate_calc_members(
        calcs, rows, ["Amount"], ["Region"], measures_meta=measures_meta,
    )
    assert rows[0]["Pct of Total"] == pytest.approx(0.3)
    assert rows[1]["Pct of Total"] == pytest.approx(0.5)
    assert rows[2]["Pct of Total"] == pytest.approx(0.2)


@pytest.mark.parametrize(
    "calc_type,calc_name,denom_values,expected,row_axis_dims,col_axis_dims,axis",
    [
        (
            "pct_grand_total", "PctGT", {"__grand__": 1_180_859.42},
            [5_200_666.55 / 1_180_859.42, 1.0, 100 / 1_180_859.42],
            None, None, -1,
        ),
        (
            "pct_parent", "PctParent",
            {("North",): 1_180_859.42, ("South",): 100.0},
            [5_200_666.55 / 1_180_859.42, 1.0, 1.0],
            None, None, -1,
        ),
        (
            "pct_row_total", "PctRow",
            {("North",): 1_180_859.42, ("South",): 100.0},
            [5_200_666.55 / 1_180_859.42, 1.0, 1.0],
            ["Region"], ["Date"], 0,
        ),
        (
            "pct_col_total", "PctCol",
            {
                ("2026-09-25",): 5_200_766.55,
                ("2026-09-26",): 1_180_859.42,
            },
            [5_200_666.55 / 5_200_766.55, 1.0, 100 / 5_200_766.55],
            ["Region"], ["Date"], 1,
        ),
    ],
    ids=["grand", "parent", "row-total", "column-total"],
)
@pytest.mark.parametrize("measure_shape", [
    {"semi_additive_behavior": "last_non_empty"},
    {"measure_type": "calculated", "is_additive": True},
    {"variant_kind": "ytd", "is_additive": True},
])
def test_nonadditive_percentages_use_router_denominator(
    calc_type, calc_name, denom_values, expected,
    row_axis_dims, col_axis_dims, axis, measure_shape,
):
    calc = CalcMember(
        name=calc_name,
        expression="x",
        calc_type=calc_type,
        base_measure="Balance",
        ref_member_parts=["Region", "Date"],
        axis_total_axis=axis,
    )
    measure_meta = [{
        "name": "Balance",
        "default_agg": "sum",
        **measure_shape,
    }]
    # The sparse final date has no South row. Values differ materially from
    # the owner-supplied denominators, which model the router's period rule.
    details = [
        {"Region": "North", "Date": "2026-09-25", "Balance": 5_200_666.55},
        {"Region": "North", "Date": "2026-09-26", "Balance": 1_180_859.42},
        {"Region": "South", "Date": "2026-09-25", "Balance": 100.0},
    ]
    owner_totals = {
        (calc_name, partition): total
        for partition, total in denom_values.items()
    }
    rows = [dict(row) for row in details]
    evaluate_calc_members(
        [calc], rows, ["Balance"], ["Region", "Date"],
        measures_meta=measure_meta,
        denom_requery_results=owner_totals,
        row_axis_dims=row_axis_dims,
        col_axis_dims=col_axis_dims,
    )
    for row, ratio in zip(rows, expected):
        assert row[calc_name] == pytest.approx(ratio)

    missing_rows = [dict(row) for row in details]
    evaluate_calc_members(
        [calc], missing_rows, ["Balance"], ["Region", "Date"],
        measures_meta=measure_meta,
        denom_requery_results=None,
        row_axis_dims=row_axis_dims,
        col_axis_dims=col_axis_dims,
    )
    assert all(row[calc_name] is None for row in missing_rows)


@pytest.mark.parametrize(("measure_shape", "agg"), [
    ({"semi_additive_behavior": "last_non_empty"}, "semi_additive"),
    ({"measure_type": "calculated", "is_additive": True}, "sum"),
    ({"variant_kind": "ytd", "is_additive": True}, "sum"),
])
def test_nonadditive_denominator_plans_use_the_model_measure(measure_shape, agg):
    from src.dax.mdx_calc_members import (
        build_denominator_requery_sql,
        plan_denominator_requeried,
    )

    calc_members = [
        CalcMember(
            name="PctGT", expression="x", calc_type="pct_grand_total",
            base_measure="Balance",
        ),
        CalcMember(
            name="PctParent", expression="x", calc_type="pct_parent",
            base_measure="Balance", ref_member_parts=["Region", "Date"],
        ),
        CalcMember(
            name="PctRow", expression="x", calc_type="pct_row_total",
            base_measure="Balance", axis_total_axis=0,
        ),
        CalcMember(
            name="PctCol", expression="x", calc_type="pct_col_total",
            base_measure="Balance", axis_total_axis=1,
        ),
        CalcMember(
            name="PctSum", expression="x", calc_type="pct_row_total",
            base_measure="Amount", axis_total_axis=0,
        ),
    ]
    measures_meta = [
        {
            "name": "Balance",
            "default_agg": "sum",
            **measure_shape,
        },
        {"name": "Amount", "default_agg": "sum"},
    ]
    rows = [
        {"Region": "North", "Date": "2026-09-25", "Balance": 5_200_666.55},
        {"Region": "North", "Date": "2026-09-26", "Balance": 1_180_859.42},
        {"Region": "South", "Date": "2026-09-25", "Balance": 100.0},
    ]
    specs = plan_denominator_requeried(
        calc_members, measures_meta, "demo", ["Region", "Date"], rows,
        row_axis_dims=["Region"], col_axis_dims=["Date"],
    )
    by_calc = {
        name: [spec for spec in specs if spec.calc_name == name]
        for name in ("PctGT", "PctParent", "PctRow", "PctCol", "PctSum")
    }
    assert len(by_calc["PctGT"]) == 1
    assert len(by_calc["PctParent"]) == 2
    assert len(by_calc["PctRow"]) == 2
    assert len(by_calc["PctCol"]) == 2
    assert by_calc["PctSum"] == []
    assert all(spec.agg == agg for spec in specs)
    for spec in specs:
        sql = build_denominator_requery_sql(spec)
        assert sql.startswith('SELECT "Balance" FROM "demo"')
        assert ' AS "Balance"' not in sql
        assert "SUM(" not in sql.upper() and "AVG(" not in sql.upper()

    grand_sql = build_denominator_requery_sql(by_calc["PctGT"][0])
    assert grand_sql == 'SELECT "Balance" FROM "demo" GROUP BY ()'
    parent_sql = build_denominator_requery_sql(by_calc["PctParent"][0])
    assert ' WHERE "Region" = ' in parent_sql
    assert parent_sql.endswith(" GROUP BY ()")
    assert parent_sql.index(" WHERE ") < parent_sql.index(" GROUP BY ()")


def test_pct_parent_with_avg_reaggregated():
    """F-002-04: % of Parent over a non-additive measure re-aggregates each
    parent's total at the parent grain, keyed by the parent-dimension tuple."""
    calcs = [CalcMember(
        name="Pct of Parent",
        expression="[Measures].[AvgPrice] / ([Measures].[AvgPrice], [Geography].[Geography].Parent)",
        calc_type="pct_parent",
        base_measure="AvgPrice",
    )]
    rows = [
        {"Continent": "Europe", "Country": "France", "AvgPrice": 10},
        {"Continent": "Europe", "Country": "Germany", "AvgPrice": 30},
        {"Continent": "Asia", "Country": "Japan", "AvgPrice": 50},
    ]
    measures_meta = [{"name": "AvgPrice", "default_agg": "avg"}]
    # Re-aggregated parent (Continent) AVGs, keyed by the parent-dim value tuple.
    denom = {
        ("Pct of Parent", ("Europe",)): 25.0,
        ("Pct of Parent", ("Asia",)): 50.0,
    }
    evaluate_calc_members(
        calcs, rows, ["AvgPrice"], ["Continent", "Country"],
        measures_meta=measures_meta, denom_requery_results=denom,
    )
    assert rows[0]["Pct of Parent"] == pytest.approx(10 / 25.0)   # 0.4 (NOT 10/40)
    assert rows[1]["Pct of Parent"] == pytest.approx(30 / 25.0)   # 1.2
    assert rows[2]["Pct of Parent"] == pytest.approx(1.0)         # 50 / 50


def test_plan_denominator_requeried_grand_and_parent():
    """F-002-04: the planner asks for the total of a % of Grand Total / Parent.
    Bug-19668: also for an additive measure, because an axis can show a part of
    the field and the shown rows then do not add up to the All member."""
    from src.dax.mdx_calc_members import (
        build_denominator_requery_sql, plan_denominator_requeried,
    )

    gt = CalcMember(
        name="PctGT", expression="x", calc_type="pct_grand_total",
        base_measure="AvgPrice",
    )
    parent = CalcMember(
        name="PctP",
        expression="[Measures].[AvgPrice] / ([Measures].[AvgPrice], [Geo].[Geo].Parent)",
        calc_type="pct_parent", base_measure="AvgPrice",
    )
    additive = CalcMember(
        name="PctSum", expression="x", calc_type="pct_grand_total",
        base_measure="Amount",
    )
    measures_meta = [
        {"name": "AvgPrice", "default_agg": "avg"},
        {"name": "Amount", "default_agg": "sum"},
    ]
    rows = [
        {"Continent": "Europe", "Country": "France", "AvgPrice": 10, "Amount": 1},
        {"Continent": "Asia", "Country": "Japan", "AvgPrice": 50, "Amount": 2},
    ]
    specs = plan_denominator_requeried(
        [gt, parent, additive], measures_meta, "demo",
        ["Continent", "Country"], rows,
    )
    # Grand total: one spec. Parent: one per distinct parent (Europe, Asia).
    gt_specs = [s for s in specs if s.calc_name == "PctGT"]
    parent_specs = [s for s in specs if s.calc_name == "PctP"]
    sum_specs = [s for s in specs if s.calc_name == "PctSum"]
    assert len(gt_specs) == 1
    assert gt_specs[0].partition_key == "__grand__"
    assert gt_specs[0].agg == "avg"
    assert build_denominator_requery_sql(gt_specs[0]) == 'SELECT "AvgPrice" FROM "demo" GROUP BY ()'
    assert {s.partition_key for s in parent_specs} == {("Europe",), ("Asia",)}
    assert [(s.partition_key, build_denominator_requery_sql(s)) for s in sum_specs] == [
        ("__grand__", 'SELECT "Amount" FROM "demo" GROUP BY ()'),
    ]


def test_plan_denominator_requeried_axis_total_bug8206():
    """Bug-8206: the planner emits one denominator re-query per pinned tuple for
    a non-additive % of Row/Column Total; additive axis totals need none."""
    from src.dax.mdx_calc_members import (
        plan_denominator_requeried, build_denominator_requery_sql,
    )

    col_total = CalcMember(
        name="PctCol", expression="x", calc_type="pct_col_total",
        base_measure="AvgPrice", axis_total_axis=1,
    )
    row_total_additive = CalcMember(
        name="PctRowSum", expression="x", calc_type="pct_row_total",
        base_measure="Amount", axis_total_axis=0,
    )
    measures_meta = [
        {"name": "AvgPrice", "default_agg": "avg"},
        {"name": "Amount", "default_agg": "sum"},
    ]
    rows = [
        {"RowDim": "A", "ColDim": "X", "AvgPrice": 10, "Amount": 1},
        {"RowDim": "B", "ColDim": "X", "AvgPrice": 30, "Amount": 2},
        {"RowDim": "A", "ColDim": "Y", "AvgPrice": 50, "Amount": 3},
    ]
    specs = plan_denominator_requeried(
        [col_total, row_total_additive], measures_meta, "demo",
        ["RowDim", "ColDim"], rows,
        row_axis_dims=["RowDim"], col_axis_dims=["ColDim"],
    )
    col_specs = [s for s in specs if s.calc_name == "PctCol"]
    sum_specs = [s for s in specs if s.calc_name == "PctRowSum"]
    # Column total pins the COLUMN axis: one spec per distinct ColDim (X, Y).
    assert {s.partition_key for s in col_specs} == {("X",), ("Y",)}
    assert all(s.agg == "avg" for s in col_specs)
    # The SQL pins the column dim, not the row dim.
    sql = build_denominator_requery_sql(
        next(s for s in col_specs if s.partition_key == ("X",))
    )
    assert '"ColDim" = ' in sql
    assert '"RowDim"' not in sql
    assert 'AVG(' in sql
    # Additive row total: no re-query.
    assert sum_specs == []


def test_plan_denominator_requeried_null_parent_identity():
    """Bug-12454: raw NULL and empty text share display, not owner totals."""
    from src.dax.mdx_calc_members import (
        plan_denominator_requeried, build_denominator_requery_sql,
    )

    parent = CalcMember(
        name="PctP",
        expression="[Measures].[AvgPrice] / ([Measures].[AvgPrice], [Geo].[Geo].Parent)",
        calc_type="pct_parent", base_measure="AvgPrice",
    )
    measures_meta = [{"name": "AvgPrice", "default_agg": "avg"}]
    rows = [
        {"Continent": None, "Country": "Antarctica", "AvgPrice": 10},  # NULL parent
        {"Continent": "", "Country": "Nowhere", "AvgPrice": 20},        # empty parent
        {"Continent": "Asia", "Country": "Japan", "AvgPrice": 50},
    ]
    specs = plan_denominator_requeried(
        [parent], measures_meta, "demo", ["Continent", "Country"], rows,
    )
    keys = {s.partition_key for s in specs}
    null_key = ((type(None), None),)
    assert keys == {null_key, ("",), ("Asia",)}

    # The SQL for the blank partition pins IS NULL / '' — NOT col = '(blank)'.
    blank_spec = next(s for s in specs if s.partition_key == null_key)
    sql = build_denominator_requery_sql(blank_spec)
    assert "IS NULL" in sql
    assert "'(blank)'" not in sql
    assert " = ''" not in sql
    empty_spec = next(s for s in specs if s.partition_key == ("",))
    assert '"Continent" = \'\'' in build_denominator_requery_sql(empty_spec)
    assert "IS NULL" not in build_denominator_requery_sql(empty_spec)
    evaluate_calc_members([parent], rows, ["AvgPrice"], ["Continent", "Country"],
        measures_meta=measures_meta, denom_requery_results={
            ("PctP", null_key): 5, ("PctP", ("",)): 10, ("PctP", ("Asia",)): 50,
        })
    assert [row["PctP"] for row in rows] == pytest.approx([2, 2, 1])


def test_plan_denominator_requeried_no_dim_parent_uses_all_key():
    """R1 finding 3: a pct_parent with no dim columns degenerates to a grand
    total; the planner must key it under ('__all__',) — the exact key the
    evaluator's no-dim branch reads — not '__grand__' (which would be discarded)."""
    from src.dax.mdx_calc_members import plan_denominator_requeried

    parent = CalcMember(
        name="PctP", expression="x", calc_type="pct_parent",
        base_measure="AvgPrice",
    )
    measures_meta = [{"name": "AvgPrice", "default_agg": "avg"}]
    rows = [{"AvgPrice": 10}]
    specs = plan_denominator_requeried([parent], measures_meta, "demo", [], rows)
    assert len(specs) == 1
    assert specs[0].partition_key == ("__all__",)

    # And the evaluator consumes it: value used as the grand denominator.
    calcs = [CalcMember(
        name="PctP", expression="x", calc_type="pct_parent",
        base_measure="AvgPrice",
    )]
    denom = {("PctP", ("__all__",)): 40.0}
    ev_rows = [{"AvgPrice": 10}]
    evaluate_calc_members(
        calcs, ev_rows, ["AvgPrice"], [],
        measures_meta=measures_meta, denom_requery_results=denom,
    )
    assert ev_rows[0]["PctP"] == pytest.approx(0.25)  # 10 / 40 (re-aggregated)


def test_plan_denominator_requeried_min_max_nonadditive_bug7857():
    """Bug-7857: MIN and MAX measures must also trigger a denominator re-query
    for % of Grand Total / % of Parent. The grand total of a MAX measure is
    MAX over the wider grain, not the sum of cells.

    Hand-computed expected for MAX measure 'Peak' with values [10, 50]:
      Grand total denominator = MAX(10, 50) = 50
      Cell 1 % of Grand Total = 10 / 50 = 0.20
      Cell 2 % of Grand Total = 50 / 50 = 1.00
    With the old code (sum-of-cells), denominator = 60, giving 10/60 = 0.167
    and 50/60 = 0.833 -- WRONG.
    """
    from src.dax.mdx_calc_members import (
        plan_denominator_requeried, build_denominator_requery_sql,
    )

    gt_max = CalcMember(
        name="PctGT_Max", expression="x", calc_type="pct_grand_total",
        base_measure="Peak",
    )
    gt_min = CalcMember(
        name="PctGT_Min", expression="x", calc_type="pct_grand_total",
        base_measure="Trough",
    )
    measures_meta = [
        {"name": "Peak", "default_agg": "max"},
        {"name": "Trough", "default_agg": "min"},
    ]
    rows = [
        {"Region": "East", "Peak": 50, "Trough": 10},
        {"Region": "West", "Peak": 30, "Trough": 5},
    ]
    specs = plan_denominator_requeried(
        [gt_max, gt_min], measures_meta, "demo",
        ["Region"], rows,
    )
    max_specs = [s for s in specs if s.calc_name == "PctGT_Max"]
    min_specs = [s for s in specs if s.calc_name == "PctGT_Min"]
    assert len(max_specs) == 1, "MAX measure should trigger a re-query"
    assert max_specs[0].agg == "max"
    assert len(min_specs) == 1, "MIN measure should trigger a re-query"
    assert min_specs[0].agg == "min"

    # The model owner applies the measure's own aggregate at the total.
    assert build_denominator_requery_sql(max_specs[0]) == 'SELECT "Peak" FROM "demo" GROUP BY ()'
    assert build_denominator_requery_sql(min_specs[0]) == 'SELECT "Trough" FROM "demo" GROUP BY ()'


def test_percentile_denominator_uses_the_model_measure():
    from src.dax.mdx_calc_members import build_denominator_requery_sql, plan_denominator_requeried

    gt_pct = CalcMember(
        name="PctGT_P50", expression="x", calc_type="pct_grand_total",
        base_measure="MedianPrice",
    )
    gt_count = CalcMember(
        name="PctGT_Count", expression="x", calc_type="pct_grand_total",
        base_measure="OrderCount",
    )
    measures_meta = [
        {"name": "MedianPrice", "default_agg": "p50"},
        {"name": "OrderCount", "default_agg": "count"},
    ]
    rows = [
        {"Region": "East", "MedianPrice": 10, "OrderCount": 100},
        {"Region": "West", "MedianPrice": 50, "OrderCount": 200},
    ]
    specs = plan_denominator_requeried(
        [gt_pct, gt_count], measures_meta, "demo",
        ["Region"], rows,
    )
    assert [build_denominator_requery_sql(spec) for spec in specs] == [
        f'SELECT "{name}" FROM "demo" GROUP BY ()' for name in ("MedianPrice", "OrderCount")
    ]


def test_build_denominator_requery_sql_injection_safe():
    """F-002-04 / Bug-6074: partition values render as dialect-correct literals,
    never string-concat, so a value with a quote cannot break out of the SQL."""
    from src.dax.mdx_calc_members import (
        DenomReQuerySpec, build_denominator_requery_sql,
    )

    spec = DenomReQuerySpec(
        calc_name="PctP", measure_name="AvgPrice", agg="avg",
        model_slug="demo", partition_key=("Eu'rope",),
        partition_dims=["Continent"], partition_values=["Eu'rope"],
    )
    sql = build_denominator_requery_sql(spec)
    assert "AVG(" in sql
    assert "Continent" in sql
    # The embedded single quote is escaped by the literal quoter (postgres ->
    # doubled), so the value stays inside the string literal.
    assert "Eu''rope" in sql


def test_pct_row_total_all_pinned_subset_fails_loud():
    """Adversarial R3 F1: Excel emits '% of Row Total' as a tuple pinning ONE
    hierarchy to [(All)] (e.g. [Region].[Region].[(All)]) while another dim is on
    the other axis. That is greedily matched by _is_pct_grand_total; the evaluator
    must detect the pinned set is a PROPER SUBSET of the pivot dims and fail loud
    rather than silently compute cell/sum(all cells)."""
    calc = CalcMember(
        name="PctRow",
        expression="[Measures].[Sales] / ([Measures].[Sales], [Region].[Region].[(All)])",
        base_measure="Sales",
    )
    from src.dax.mdx_calc_members import _classify_expression
    _classify_expression(calc)
    assert calc.calc_type == "pct_grand_total"
    assert calc.grand_total_all_dims == ["Region"]

    # Two dims on the pivot (Region on rows, Product on cols) but only Region
    # pinned -> row total -> must fault.
    rows = [
        {"Region": "US", "Product": "A", "Sales": 10},
        {"Region": "US", "Product": "B", "Sales": 30},
        {"Region": "EU", "Product": "A", "Sales": 60},
    ]
    with pytest.raises(ValueError, match="Column/Row Total"):
        evaluate_calc_members([calc], rows, ["Sales"], ["Region", "Product"])


def test_true_grand_total_all_dims_pinned_still_ratios():
    """A TRUE grand total over a multi-dim pivot pins EVERY hierarchy to [(All)];
    it must still compute the grand-total ratio, not be mistaken for a row total."""
    calc = CalcMember(
        name="PctGT",
        expression="[Measures].[Sales] / ([Measures].[Sales], "
                   "[Region].[Region].[(All)], [Product].[Product].[(All)])",
        base_measure="Sales",
    )
    from src.dax.mdx_calc_members import _classify_expression
    _classify_expression(calc)
    assert calc.calc_type == "pct_grand_total"
    assert set(calc.grand_total_all_dims) == {"Region", "Product"}

    rows = [
        {"Region": "US", "Product": "A", "Sales": 10},
        {"Region": "US", "Product": "B", "Sales": 30},
        {"Region": "EU", "Product": "A", "Sales": 60},
    ]
    evaluate_calc_members([calc], rows, ["Sales"], ["Region", "Product"])
    assert rows[0]["PctGT"] == pytest.approx(0.1)   # 10/100
    assert rows[1]["PctGT"] == pytest.approx(0.3)   # 30/100
    assert rows[2]["PctGT"] == pytest.approx(0.6)   # 60/100


def test_single_dim_grand_total_not_flagged():
    """A grand total over a single-dim pivot pins that one hierarchy; with only
    one dim on the pivot it is unambiguously a grand total (not a row total)."""
    calc = CalcMember(
        name="PctGT",
        expression="[Measures].[Sales] / ([Measures].[Sales], [Region].[Region].[(All)])",
        base_measure="Sales",
    )
    from src.dax.mdx_calc_members import _classify_expression
    _classify_expression(calc)
    rows = [{"Region": "US", "Sales": 40}, {"Region": "EU", "Sales": 60}]
    evaluate_calc_members([calc], rows, ["Sales"], ["Region"])
    assert rows[0]["PctGT"] == pytest.approx(0.4)
    assert rows[1]["PctGT"] == pytest.approx(0.6)


def test_pct_row_total_all_MEMBER_form_pin_fails_loud():
    """Adversarial R4 F1: clients echo the ALL-MEMBER unique name [All] (not just
    the [(All)] level name). A row total pinning [Region].[Region].[All] must be
    extracted and faulted too — otherwise the silent wrong number survives."""
    calc = CalcMember(
        name="PctRow",
        expression="[Measures].[Sales] / ([Measures].[Sales], [Region].[Region].[All])",
        base_measure="Sales",
    )
    from src.dax.mdx_calc_members import _classify_expression
    _classify_expression(calc)
    assert calc.calc_type == "pct_grand_total"
    assert "Region" in calc.grand_total_all_dims

    rows = [
        {"Region": "US", "Product": "A", "Sales": 10},
        {"Region": "EU", "Product": "A", "Sales": 60},
    ]
    with pytest.raises(ValueError, match="Column/Row Total"):
        evaluate_calc_members([calc], rows, ["Sales"], ["Region", "Product"])


def test_true_grand_total_on_hierarchy_pivot_not_faulted():
    """Adversarial R4 F2: a TRUE grand total pins EVERY hierarchy. On a pivot with
    a defined hierarchy (levels Continent, Country) plus a flat dim Region, the
    pinned hierarchy name must expand to its level dim_cols so full coverage is
    recognised and the query is NOT false-positive-faulted."""
    calc = CalcMember(
        name="PctGT",
        expression="[Measures].[Sales] / ([Measures].[Sales], "
                   "[Geography].[Geography].[(All)], [Region].[Region].[(All)])",
        base_measure="Sales",
    )
    from src.dax.mdx_calc_members import _classify_expression
    _classify_expression(calc)
    rows = [
        {"Continent": "EU", "Country": "FR", "Region": "West", "Sales": 40},
        {"Continent": "AS", "Country": "JP", "Region": "East", "Sales": 60},
    ]
    hld = {"Geography": ["Continent", "Country"]}
    evaluate_calc_members(
        [calc], rows, ["Sales"], ["Continent", "Country", "Region"],
        hierarchy_level_dims=hld,
    )
    assert rows[0]["PctGT"] == pytest.approx(0.4)   # 40/100 grand total
    assert rows[1]["PctGT"] == pytest.approx(0.6)


def test_row_total_on_hierarchy_pivot_faults():
    """Adversarial R4 F2: on the same hierarchy pivot, pinning only the Geography
    hierarchy (a row total) leaves Region uncovered -> must fault."""
    calc = CalcMember(
        name="PctRow",
        expression="[Measures].[Sales] / ([Measures].[Sales], "
                   "[Geography].[Geography].[(All)])",
        base_measure="Sales",
    )
    from src.dax.mdx_calc_members import _classify_expression
    _classify_expression(calc)
    rows = [
        {"Continent": "EU", "Country": "FR", "Region": "West", "Sales": 40},
        {"Continent": "AS", "Country": "JP", "Region": "East", "Sales": 60},
    ]
    hld = {"Geography": ["Continent", "Country"]}
    with pytest.raises(ValueError, match="Column/Row Total"):
        evaluate_calc_members(
            [calc], rows, ["Sales"], ["Continent", "Country", "Region"],
            hierarchy_level_dims=hld,
        )


def test_unresolved_pin_does_not_false_fault():
    """Adversarial R4 F2 corollary: if a pinned name resolves to no dim_col and no
    known hierarchy, the guard stays silent (never false-fault a shape we cannot
    fully map) — the ratio computes as a grand total."""
    calc = CalcMember(
        name="PctGT",
        expression="[Measures].[Sales] / ([Measures].[Sales], "
                   "[Mystery].[Mystery].[(All)])",
        base_measure="Sales",
    )
    from src.dax.mdx_calc_members import _classify_expression
    _classify_expression(calc)
    rows = [
        {"Region": "US", "Product": "A", "Sales": 40},
        {"Region": "EU", "Product": "B", "Sales": 60},
    ]
    # "Mystery" maps to nothing -> all_resolved False -> no fault, computes ratio.
    evaluate_calc_members([calc], rows, ["Sales"], ["Region", "Product"])
    assert rows[0]["PctGT"] == pytest.approx(0.4)
    assert rows[1]["PctGT"] == pytest.approx(0.6)


def test_grand_total_hierarchy_named_after_its_level_not_faulted():
    """Adversarial R5: a hierarchy named identically to one of its own level
    columns (e.g. a 'Product' hierarchy: Category -> Product) must union both the
    direct dim_col match AND the hierarchy expansion, so a TRUE grand total
    pinning [Product].[Product].[(All)] on a Category+Product pivot is NOT
    false-faulted."""
    calc = CalcMember(
        name="PctGT",
        expression="[Measures].[Sales] / ([Measures].[Sales], "
                   "[Product].[Product].[(All)])",
        base_measure="Sales",
    )
    from src.dax.mdx_calc_members import _classify_expression
    _classify_expression(calc)
    rows = [
        {"Category": "Tech", "Product": "Laptop", "Sales": 40},
        {"Category": "Tech", "Product": "Phone", "Sales": 60},
    ]
    # "Product" is both a dim_col AND the hierarchy name; the hierarchy covers
    # both Category and Product levels -> full coverage -> no fault.
    hld = {"Product": ["Category", "Product"]}
    evaluate_calc_members(
        [calc], rows, ["Sales"], ["Category", "Product"],
        hierarchy_level_dims=hld,
    )
    assert rows[0]["PctGT"] == pytest.approx(0.4)
    assert rows[1]["PctGT"] == pytest.approx(0.6)


def test_pct_grand_total_nonadditive_missing_denom_blanks_not_sum_of_cells():
    """Adversarial R3 F2: a non-additive % of Grand Total whose re-aggregated
    denominator is unavailable (re-query returned empty/NULL for the grain) must
    leave the ratio BLANK — never fall back to the wrong sum-of-averages."""
    calcs = [CalcMember(
        name="Pct",
        expression="[Measures].[AvgPrice] / ([Measures].[AvgPrice], [Region].[(All)])",
        calc_type="pct_grand_total",
        base_measure="AvgPrice",
    )]
    rows = [
        {"Region": "A", "AvgPrice": 10},
        {"Region": "B", "AvgPrice": 30},
    ]
    measures_meta = [{"name": "AvgPrice", "default_agg": "avg"}]
    # No denom_requery_results supplied (re-query empty/failed-to-empty): the
    # non-additive path must blank, NOT compute 10/40 and 30/40 (sum-of-avgs).
    evaluate_calc_members(
        calcs, rows, ["AvgPrice"], ["Region"],
        measures_meta=measures_meta, denom_requery_results=None,
    )
    assert rows[0]["Pct"] is None
    assert rows[1]["Pct"] is None


def test_pct_parent_nonadditive_missing_denom_blanks_not_sum_of_cells():
    """Adversarial R3 F2: same fail-closed-on-number guard for % of Parent — a
    parent with no re-aggregated total is blanked, not divided by sum-of-avgs."""
    calcs = [CalcMember(
        name="PctP",
        expression="[Measures].[AvgPrice] / ([Measures].[AvgPrice], [Geo].[Geo].Parent)",
        calc_type="pct_parent",
        base_measure="AvgPrice",
    )]
    rows = [
        {"Continent": "Europe", "Country": "France", "AvgPrice": 10},
        {"Continent": "Europe", "Country": "Germany", "AvgPrice": 30},
        {"Continent": "Asia", "Country": "Japan", "AvgPrice": 50},
    ]
    measures_meta = [{"name": "AvgPrice", "default_agg": "avg"}]
    # Only Europe's re-aggregated total present; Asia's is missing -> Asia blanks.
    denom = {("PctP", ("Europe",)): 25.0}
    evaluate_calc_members(
        calcs, rows, ["AvgPrice"], ["Continent", "Country"],
        measures_meta=measures_meta, denom_requery_results=denom,
    )
    assert rows[0]["PctP"] == pytest.approx(10 / 25.0)
    assert rows[1]["PctP"] == pytest.approx(30 / 25.0)
    assert rows[2]["PctP"] is None  # Asia: no re-aggregated total -> blank


def test_pct_axis_total_classified_row_and_col():
    """Bug-8206: Axis(n) forms classify to pct_row_total / pct_col_total.

    Axis(0) (columns totalled) -> a ROW total; Axis(1) (rows totalled) -> a
    COLUMN total. The .CurrentMember...Members hierarchy form classifies as a
    column total and records the named denominator dim."""
    from src.dax.mdx_calc_members import _classify_expression

    row_total = CalcMember(
        name="PctRow",
        expression="[Measures].[Amount] / (Axis(0).Item(0), [Measures].[Amount])",
        base_measure="Amount",
    )
    _classify_expression(row_total)
    assert row_total.calc_type == "pct_row_total"
    assert row_total.axis_total_axis == 0

    col_total = CalcMember(
        name="PctCol",
        expression="[Measures].[Amount] / (Axis(1).Item(0), [Measures].[Amount])",
        base_measure="Amount",
    )
    _classify_expression(col_total)
    assert col_total.calc_type == "pct_col_total"
    assert col_total.axis_total_axis == 1

    hier_total = CalcMember(
        name="PctHier",
        expression="[Measures].[Amount] / ([Measures].[Amount], "
                   "[Geography].[Geography].CurrentMember.Level.Members)",
        base_measure="Amount",
    )
    _classify_expression(hier_total)
    # The hierarchy-named form is classified as generic pct_axis_total; the
    # evaluator resolves row-total vs col-total at eval time from the axis split.
    assert hier_total.calc_type == "pct_axis_total"
    assert "Geography" in hier_total.axis_total_denom_dims


def test_pct_row_total_known_answer():
    """Bug-8206: % of Row Total holds row-axis dims fixed and totals over the
    column axis. Row A cells 30 and 70 -> 0.3 and 0.7; row B cells 20, 80 ->
    0.2, 0.8. The additive-measure path sums the displayed cells (no re-query)."""
    calc = CalcMember(
        name="PctRow",
        expression="[Measures].[Amount] / (Axis(0), [Measures].[Amount])",
        calc_type="pct_row_total",
        base_measure="Amount",
        axis_total_axis=0,
    )
    rows = [
        {"RowDim": "A", "ColDim": "X", "Amount": 30},
        {"RowDim": "A", "ColDim": "Y", "Amount": 70},
        {"RowDim": "B", "ColDim": "X", "Amount": 20},
        {"RowDim": "B", "ColDim": "Y", "Amount": 80},
    ]
    measures_meta = [{"name": "Amount", "default_agg": "sum"}]
    evaluate_calc_members(
        [calc], rows, ["Amount"],
        ["RowDim", "ColDim"], measures_meta=measures_meta,
        row_axis_dims=["RowDim"], col_axis_dims=["ColDim"],
    )
    assert rows[0]["PctRow"] == pytest.approx(0.3)
    assert rows[1]["PctRow"] == pytest.approx(0.7)
    assert rows[2]["PctRow"] == pytest.approx(0.2)
    assert rows[3]["PctRow"] == pytest.approx(0.8)


def test_pct_col_total_known_answer():
    """Bug-8206: % of Column Total holds col-axis dims fixed and totals over the
    row axis. Column X cells 30 and 20 -> 0.6 and 0.4; column Y cells 70, 80 ->
    0.4667, 0.5333."""
    calc = CalcMember(
        name="PctCol",
        expression="[Measures].[Amount] / (Axis(1), [Measures].[Amount])",
        calc_type="pct_col_total",
        base_measure="Amount",
        axis_total_axis=1,
    )
    rows = [
        {"RowDim": "A", "ColDim": "X", "Amount": 30},
        {"RowDim": "A", "ColDim": "Y", "Amount": 70},
        {"RowDim": "B", "ColDim": "X", "Amount": 20},
        {"RowDim": "B", "ColDim": "Y", "Amount": 80},
    ]
    measures_meta = [{"name": "Amount", "default_agg": "sum"}]
    evaluate_calc_members(
        [calc], rows, ["Amount"], ["RowDim", "ColDim"],
        measures_meta=measures_meta,
        row_axis_dims=["RowDim"], col_axis_dims=["ColDim"],
    )
    assert rows[0]["PctCol"] == pytest.approx(30 / 50)
    assert rows[1]["PctCol"] == pytest.approx(70 / 150)
    assert rows[2]["PctCol"] == pytest.approx(20 / 50)
    assert rows[3]["PctCol"] == pytest.approx(80 / 150)


def test_pct_axis_total_unknown_split_blanks():
    """Bug-8206: without a row/col axis split the axis-total cannot be evaluated
    correctly, so cells are blanked (fail closed), never mis-computed."""
    calc = CalcMember(
        name="PctRow",
        expression="[Measures].[Amount] / (Axis(0), [Measures].[Amount])",
        calc_type="pct_row_total",
        base_measure="Amount",
        axis_total_axis=0,
    )
    rows = [
        {"RowDim": "A", "ColDim": "X", "Amount": 30},
        {"RowDim": "A", "ColDim": "Y", "Amount": 70},
    ]
    measures_meta = [{"name": "Amount", "default_agg": "sum"}]
    evaluate_calc_members(
        [calc], rows, ["Amount"], ["RowDim", "ColDim"],
        measures_meta=measures_meta,
    )
    assert rows[0]["PctRow"] is None
    assert rows[1]["PctRow"] is None


def test_pct_axis_total_hierarchy_named_on_row_axis():
    """Bug-8206 (Opus R1 F2): the hierarchy-named .CurrentMember...Members form
    resolves the named dim against the axis split. If the named dim is on the ROW
    axis, the evaluator totals over rows (= COLUMN total, pinned = col axis)."""
    calc = CalcMember(
        name="PctHier",
        expression="[Measures].[Amount] / ([Measures].[Amount], "
                   "[RowDim].[RowDim].CurrentMember.Level.Members)",
        calc_type="pct_axis_total",
        base_measure="Amount",
        axis_total_axis=-1,
        axis_total_denom_dims=["RowDim"],
    )
    rows = [
        {"RowDim": "A", "ColDim": "X", "Amount": 30},
        {"RowDim": "A", "ColDim": "Y", "Amount": 70},
        {"RowDim": "B", "ColDim": "X", "Amount": 20},
        {"RowDim": "B", "ColDim": "Y", "Amount": 80},
    ]
    measures_meta = [{"name": "Amount", "default_agg": "sum"}]
    evaluate_calc_members(
        [calc], rows, ["Amount"], ["RowDim", "ColDim"],
        measures_meta=measures_meta,
        row_axis_dims=["RowDim"], col_axis_dims=["ColDim"],
    )
    # Named dim "RowDim" is on the row axis -> totalling over rows -> COLUMN total.
    # Column X: 30+20=50; column Y: 70+80=150.
    assert rows[0]["PctHier"] == pytest.approx(30 / 50)   # A/X
    assert rows[1]["PctHier"] == pytest.approx(70 / 150)  # A/Y
    assert rows[2]["PctHier"] == pytest.approx(20 / 50)   # B/X
    assert rows[3]["PctHier"] == pytest.approx(80 / 150)  # B/Y


def test_pct_axis_total_hierarchy_named_on_col_axis():
    """Bug-8206 (Opus R1 F2): named dim on the COL axis -> totalling over columns
    -> ROW total (pinned = row axis)."""
    calc = CalcMember(
        name="PctHier",
        expression="[Measures].[Amount] / ([Measures].[Amount], "
                   "[ColDim].[ColDim].CurrentMember.Level.Members)",
        calc_type="pct_axis_total",
        base_measure="Amount",
        axis_total_axis=-1,
        axis_total_denom_dims=["ColDim"],
    )
    rows = [
        {"RowDim": "A", "ColDim": "X", "Amount": 30},
        {"RowDim": "A", "ColDim": "Y", "Amount": 70},
        {"RowDim": "B", "ColDim": "X", "Amount": 20},
        {"RowDim": "B", "ColDim": "Y", "Amount": 80},
    ]
    measures_meta = [{"name": "Amount", "default_agg": "sum"}]
    evaluate_calc_members(
        [calc], rows, ["Amount"], ["RowDim", "ColDim"],
        measures_meta=measures_meta,
        row_axis_dims=["RowDim"], col_axis_dims=["ColDim"],
    )
    # Named dim "ColDim" is on the col axis -> totalling over columns -> ROW total.
    # Row A: 30+70=100; row B: 20+80=100.
    assert rows[0]["PctHier"] == pytest.approx(30 / 100)  # A/X
    assert rows[1]["PctHier"] == pytest.approx(70 / 100)  # A/Y
    assert rows[2]["PctHier"] == pytest.approx(20 / 100)  # B/X
    assert rows[3]["PctHier"] == pytest.approx(80 / 100)  # B/Y


def test_pct_col_total_nonadditive_uses_requery():
    """Bug-8206: a non-additive base measure (avg) uses the re-aggregated column
    total from the denominator re-query, never the sum of the averaged cells."""
    calc = CalcMember(
        name="PctCol",
        expression="[Measures].[AvgPrice] / (Axis(1), [Measures].[AvgPrice])",
        calc_type="pct_col_total",
        base_measure="AvgPrice",
        axis_total_axis=1,
    )
    rows = [
        {"RowDim": "A", "ColDim": "X", "AvgPrice": 10},
        {"RowDim": "B", "ColDim": "X", "AvgPrice": 30},
    ]
    measures_meta = [{"name": "AvgPrice", "default_agg": "avg"}]
    # Column X re-aggregated average over its rows = 25 (not (10+30)=40).
    denom = {("PctCol", ("X",)): 25.0}
    evaluate_calc_members(
        [calc], rows, ["AvgPrice"], ["RowDim", "ColDim"],
        measures_meta=measures_meta, denom_requery_results=denom,
        row_axis_dims=["RowDim"], col_axis_dims=["ColDim"],
    )
    assert rows[0]["PctCol"] == pytest.approx(10 / 25.0)
    assert rows[1]["PctCol"] == pytest.approx(30 / 25.0)


def test_pct_col_total_nonadditive_missing_requery_blanks():
    """Bug-8206: a non-additive axis total with no re-aggregated denominator is
    blanked (fail closed), never divided by the wrong sum-of-averages."""
    calc = CalcMember(
        name="PctCol",
        expression="[Measures].[AvgPrice] / (Axis(1), [Measures].[AvgPrice])",
        calc_type="pct_col_total",
        base_measure="AvgPrice",
        axis_total_axis=1,
    )
    rows = [
        {"RowDim": "A", "ColDim": "X", "AvgPrice": 10},
        {"RowDim": "B", "ColDim": "X", "AvgPrice": 30},
    ]
    measures_meta = [{"name": "AvgPrice", "default_agg": "avg"}]
    evaluate_calc_members(
        [calc], rows, ["AvgPrice"], ["RowDim", "ColDim"],
        measures_meta=measures_meta, denom_requery_results=None,
        row_axis_dims=["RowDim"], col_axis_dims=["ColDim"],
    )
    assert rows[0]["PctCol"] is None
    assert rows[1]["PctCol"] is None


def test_pct_parent_3_level_hierarchy():
    calcs = [CalcMember(
        name="Pct of Parent",
        expression="[Measures].[Amount] / ([Measures].[Amount], [Geography].[Geography].Parent)",
        calc_type="pct_parent",
        base_measure="Amount",
    )]
    rows = [
        {"Continent": "Europe", "Country": "France", "Amount": 300},
        {"Continent": "Europe", "Country": "Germany", "Amount": 200},
        {"Continent": "Asia", "Country": "Japan", "Amount": 500},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Continent", "Country"])

    assert rows[0]["Pct of Parent"] == pytest.approx(0.6)
    assert rows[1]["Pct of Parent"] == pytest.approx(0.4)
    assert rows[2]["Pct of Parent"] == pytest.approx(1.0)


def test_division_by_zero_returns_none():
    calcs = [CalcMember(
        name="Pct of Total",
        expression="[Measures].[Amount] / ([Measures].[Amount], [Region].[(All)])",
        calc_type="pct_grand_total",
        base_measure="Amount",
    )]
    rows = [
        {"Region": "A", "Amount": 0},
        {"Region": "B", "Amount": 0},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    assert rows[0]["Pct of Total"] is None
    assert rows[1]["Pct of Total"] is None


# ---------------------------------------------------------------------------
# B.3 — Difference and running calculations
# ---------------------------------------------------------------------------

def test_difference_from_member():
    mdx = '''WITH
MEMBER [Measures].[Diff] AS
  [Measures].[Amount] - ([Measures].[Amount], [Time].[Time].[2023])
SELECT
  {[Measures].[Diff]} ON COLUMNS,
  [Time].[Time].Members ON ROWS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)
    assert calcs[0].calc_type == "difference"

    rows = [
        {"Time": "2023", "Amount": 100},
        {"Time": "2024", "Amount": 150},
        {"Time": "2025", "Amount": 120},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Time"])

    assert rows[0]["Diff"] == pytest.approx(0.0)
    assert rows[1]["Diff"] == pytest.approx(50.0)
    assert rows[2]["Diff"] == pytest.approx(20.0)


def test_measure_names_in_calculated_members_ignore_letter_case():
    """A measure written in another letter case reads the model's measure.

    Covers Bug-13690: an arithmetic member and a Difference base measure both
    read the value instead of an empty cell.
    """
    parsed = parse_mdx(
        "WITH MEMBER [Measures].[Net] AS [Measures].[AMOUNT] - [Measures].[cost] "
        "MEMBER [Measures].[Diff] AS "
        "[Measures].[amount] - ([Measures].[amount], [Time].[Time].[2023]) "
        "SELECT {[Measures].[Net], [Measures].[Diff]} ON 0 FROM [demo]"
    )
    rows = [
        {"Time": "2023", "Amount": 100, "Cost": 40},
        {"Time": "2024", "Amount": 150, "Cost": 30},
    ]
    evaluate_calc_members(parse_calc_members(parsed.with_members), rows, ["Amount", "Cost"], ["Time"])
    assert [row["Net"] for row in rows] == [pytest.approx(60), pytest.approx(120)]
    assert [row["Diff"] for row in rows] == [pytest.approx(0), pytest.approx(50)]


@pytest.mark.parametrize("reference, values, expected", [
    ("[Status].[Status].[None]", [None, "None", "Open"], [-93.0, 0.0, 50.0]),
    ("[Status].[Status].&[2023]", [2023, 2024, 2025], [0.0, 93.0, 143.0]),
    (f"[Status].[Status].&[{escape_member_key(2023)}]", [2023, "2023", 2025], [0.0, 93.0, 143.0]),
])
def test_difference_reference_member_is_matched_by_typed_identity(reference, values, expected):
    """The reference member is found by typed member identity, not by text.

    Covers Bug-14154: SQL NULL is not the text "None", a legacy key resolves
    to the typed value it names, and a typed key matches only that value.
    """
    parsed = parse_mdx(
        "WITH MEMBER [Measures].[Diff] AS "
        f"[Measures].[Amount] - ([Measures].[Amount], {reference}) "
        "SELECT {[Measures].[Diff]} ON 0 FROM [demo]"
    )
    calcs = parse_calc_members(parsed.with_members)
    assert calcs[0].calc_type == "difference"
    rows = [{"Status": value, "Amount": amount} for value, amount in zip(values, [7, 100, 150])]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Status"])
    assert [row["Diff"] for row in rows] == [pytest.approx(value) for value in expected]


def test_difference_legacy_reference_shared_by_two_key_types_is_refused():
    """Covers Bug-14154: one spelling for a number and a text key needs a typed name."""
    parsed = parse_mdx(
        "WITH MEMBER [Measures].[Diff] AS "
        "[Measures].[Amount] - ([Measures].[Amount], [Status].[Status].&[2023]) "
        "SELECT {[Measures].[Diff]} ON 0 FROM [demo]"
    )
    rows = [{"Status": value, "Amount": 1} for value in (2023, "2023")]
    with pytest.raises(ValueError, match="ambiguous"):
        evaluate_calc_members(parse_calc_members(parsed.with_members), rows, ["Amount"], ["Status"])


def test_difference_from_prev_member():
    """Bug-6067: a PrevMember-relative reference must compute cell - previous,
    not render an all-blank column (the absolute resolver has no member key)."""
    mdx = '''WITH
MEMBER [Measures].[Diff] AS
  [Measures].[Amount] - ([Measures].[Amount], [Time].[Time].CurrentMember.PrevMember)
SELECT
  {[Measures].[Diff]} ON COLUMNS,
  [Time].[Time].Members ON ROWS
FROM [demo]'''
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    assert calcs[0].calc_type == "difference"
    assert calcs[0].ref_offset == -1
    rows = [
        {"Time": "2023", "Amount": 100},
        {"Time": "2024", "Amount": 150},
        {"Time": "2025", "Amount": 120},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Time"],
                          relative_member_sequences={"Time": ("Time", ["2023", "2024", "2025"])})
    assert rows[0]["Diff"] == pytest.approx(100.0)  # 100 - empty
    assert rows[1]["Diff"] == pytest.approx(50.0)   # 150 - 100
    assert rows[2]["Diff"] == pytest.approx(-30.0)  # 120 - 150


def test_difference_from_lag_and_next_member():
    """Bug-6067: Lag(n) walks n back; NextMember walks one forward."""
    base = '''WITH
MEMBER [Measures].[Diff] AS
  [Measures].[Amount] - ([Measures].[Amount], [Time].[Time].CurrentMember.{NAV})
SELECT {{[Measures].[Diff]}} ON COLUMNS, [Time].[Time].Members ON ROWS FROM [demo]'''
    src_rows = [
        {"Time": "2023", "Amount": 100},
        {"Time": "2024", "Amount": 150},
        {"Time": "2025", "Amount": 120},
    ]

    lag = parse_calc_members(parse_mdx(base.replace("{NAV}", "Lag(2)")).with_members)
    assert lag[0].ref_offset == -2
    rows = [dict(r) for r in src_rows]
    evaluate_calc_members(lag, rows, ["Amount"], ["Time"],
                          relative_member_sequences={"Time": ("Time", ["2023", "2024", "2025"])})
    assert [r["Diff"] for r in rows] == [pytest.approx(100.0), pytest.approx(150.0), pytest.approx(20.0)]

    nxt = parse_calc_members(parse_mdx(base.replace("{NAV}", "NextMember")).with_members)
    assert nxt[0].ref_offset == 1
    rows = [dict(r) for r in src_rows]
    evaluate_calc_members(nxt, rows, ["Amount"], ["Time"],
                          relative_member_sequences={"Time": ("Time", ["2023", "2024", "2025"])})
    assert [r["Diff"] for r in rows] == [pytest.approx(-50.0), pytest.approx(30.0), pytest.approx(120.0)]


def test_pct_difference_from_prev_member():
    """Bug-6067: % Difference From (previous) yields (cell - prev)/prev."""
    mdx = '''WITH
MEMBER [Measures].[PctDiff] AS
  ([Measures].[Amount] - ([Measures].[Amount], [Time].[Time].CurrentMember.PrevMember))
  / ([Measures].[Amount], [Time].[Time].CurrentMember.PrevMember)
SELECT {[Measures].[PctDiff]} ON COLUMNS, [Time].[Time].Members ON ROWS FROM [demo]'''
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    assert calcs[0].calc_type == "pct_difference"
    assert calcs[0].ref_offset == -1
    rows = [
        {"Time": "2023", "Amount": 100},
        {"Time": "2024", "Amount": 150},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Time"],
                          relative_member_sequences={"Time": ("Time", ["2023", "2024"])})
    assert rows[0]["PctDiff"] is None
    assert rows[1]["PctDiff"] == pytest.approx(0.5)  # (150-100)/100


def test_difference_from_prev_member_partitioned():
    """Bug-6067: the previous member is resolved WITHIN each non-time partition,
    so products do not leak each other's series."""
    mdx = '''WITH
MEMBER [Measures].[Diff] AS
  [Measures].[Amount] - ([Measures].[Amount], [Month].[Month].CurrentMember.PrevMember)
SELECT {[Measures].[Diff]} ON COLUMNS, [Month].[Month].Members ON ROWS FROM [demo]'''
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    rows = [
        {"Product": "A", "Month": "Jan", "Amount": 10},
        {"Product": "A", "Month": "Feb", "Amount": 25},
        {"Product": "B", "Month": "Jan", "Amount": 100},
        {"Product": "B", "Month": "Feb", "Amount": 90},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Product", "Month"],
                          relative_member_sequences={"Month": ("Month", ["Jan", "Feb"])})
    by = {(r["Product"], r["Month"]): r["Diff"] for r in rows}
    assert by[("A", "Jan")] == pytest.approx(10.0)
    assert by[("A", "Feb")] == pytest.approx(15.0)   # 25 - 10, not 25 - 100
    assert by[("B", "Jan")] == pytest.approx(100.0)
    assert by[("B", "Feb")] == pytest.approx(-10.0)  # 90 - 100


@pytest.mark.parametrize("offset", [-2, -1, 1, 2])
def test_relative_difference_refuses_sparse_partition_context(offset):
    """Missing facts must not shift a relative member's ordinal."""
    nav = f"{'Lead' if offset > 0 else 'Lag'}({abs(offset)})"
    mdx = (
        "WITH MEMBER [Measures].[Delta] AS "
        "[Measures].[Amount] - "
        f"([Measures].[Amount], [Product].[Product].CurrentMember.{nav}) "
        "SELECT {[Measures].[Delta]} ON COLUMNS, "
        "[Product].[Product].Members ON ROWS FROM [demo]"
    )
    rows = [
        {"Product": p, "Region": region, "Amount": amount}
        for p, region, amount in [
            ("P1", "EU", 100), ("P1", "US", 10), ("P2", "US", 20),
            ("P3", "EU", 300), ("P3", "US", 30),
            ("P4", "EU", 400), ("P4", "US", 40),
        ]
    ]
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    with pytest.raises(ValueError, match="sparse.*member context"):
        evaluate_calc_members(calcs, rows, ["Amount"], ["Product", "Region"])
    from src.dax.mdx_execute import build_real_execute_response

    with pytest.raises(ValueError, match="sparse.*member context"):
        build_real_execute_response(
            mdx, "demo", ["Product", "Region", "Amount"], rows,
            measures_meta=[{"name": "Amount", "default_agg": "sum"}],
            dimensions_meta=[{"name": "Product"}, {"name": "Region"}],
        )


# Reuse the existing harness's network-only observation fixtures so this guard
# consumes the actual trial request, not a separately authored convenient MDX.
from tests.unit.test_s6_02_b_contracts import (  # noqa: E402,F401
    core_hierarchy_observation,
    fc_driver_context,
)


def test_sparse_trial_request_evaluates_differences_over_complete_member_context(core_hierarchy_observation):
    """Bug-10995. Test escape: matrix-only observer never parsed its request.
    Guard: actual driver assembly -> real normalization/parser/relative evaluator.
    Tier: T3; network fixtures are not live execution or independent review.
    """
    from src.dax.xmla_server import _normalize_wire_mdx
    from src.dax.ts_mdx_parser import parse_mdx_expression
    from xml.etree import ElementTree as ET

    driver, profile, fixture, _, members, *_ = core_hierarchy_observation
    result = driver.trial_core_hierarchy("s6_fc_123456abcdef", profile, fixture)
    assert len(fixture["xmla_request_bodies"]) == 1
    envelope = ET.fromstring(fixture["xmla_request_bodies"][0])
    sent_mdx = next(node.text for node in envelope.iter() if node.tag.split("}")[-1] == "Statement")
    assert sent_mdx == result["mdx"]
    hierarchies = [{"id": "product-hierarchy", "name": "ProductDomain", "dimension_kind": "entity",
                    "levels": [{"name": "Root", "ordinal": 0}, {"name": "Product", "ordinal": 1}]}]
    # The fake service advertises the real grouped wire grammar in this scaffold.
    mdx = _normalize_wire_mdx(sent_mdx, [{"name": "sparse_region"}], hierarchies)
    parsed = parse_mdx(mdx)
    assert not parsed.has_error and not parsed.where_members and parsed.subselect is None
    assert len(parsed.axes) == 2 and not any(axis.non_empty for axis in parsed.axes)
    axis = parse_mdx_expression(parsed.axis_expr("ROWS"))
    assert [(node.name.casefold(), [
        [segment.text for segment in arg[0].segments] for arg in node.args()
    ]) for node in axis.nodes if node.kind == "call"] == [
        ("crossjoin", [["sparse_region", "sparse_region", "Members"],
                       ["ProductDomain", "ProductDomain", "Product", "Members"]])]
    calcs = parse_calc_members(parsed.with_members)
    assert [(calc.name, calc.calc_type, calc.ref_offset) for calc in calcs] == [
        ("Lead2Difference", "difference", 2), ("Lag2Difference", "difference", -2)]
    assert all(calc.base_measure == "sparse_amount" for calc in calcs)
    # Independently authored cohort, not CORE_SPARSE_MATRIX or evaluator output.
    rows = [{"sparse_region": region, "Product": product, "sparse_amount": amount}
            for region, values in (("EU", (100, None, 300, 400)), ("US", (10, 20, 30, 40)))
            for product, amount in zip(("P1", "P2", "P3", "P4"), values)]
    original_cells = [(row["sparse_region"], row["Product"], row["sparse_amount"]) for row in rows]
    with pytest.raises(ValueError, match="complete hierarchy member context.*returned cells"):
        evaluate_calc_members(calcs, [dict(row) for row in rows],
                              ["sparse_amount"], ["sparse_region", "Product"],
                              hierarchy_level_dims={"ProductDomain": ["Root", "Product"]},
                              relative_member_sequences={"ProductDomain": ("Product", ["P1", "P3", "P4"])})
    evaluate_calc_members(
        calcs, rows, ["sparse_amount"], ["sparse_region", "Product"],
        hierarchy_level_dims={"ProductDomain": ["Root", "Product"]},
        relative_member_sequences={"ProductDomain": ("Product", ["P1", "P2", "P3", "P4"])},
    )
    assert [(row["sparse_region"], row["Product"], row["sparse_amount"]) for row in rows] == original_cells
    assert [(row["Lead2Difference"], row["Lag2Difference"]) for row in rows] == [
        (-200, 100), (-400, None), (300, 200), (400, 400),
        (-20, 10), (-20, 20), (30, 20), (40, 20)]
    assert len(members) == 4 and result["identity_pass"]
    assert result["columns"] == [("sparse_amount",), ("Lead2Difference",), ("Lag2Difference",)]
    assert result["pass"]


def test_zero_offset_keeps_sparse_partition_self_identity():
    rows = [
        {"Product": "P1", "Region": "EU", "Amount": 100},
        {"Product": "P1", "Region": "US", "Amount": 10},
        {"Product": "P2", "Region": "US", "Amount": 20},
        {"Product": "P3", "Region": "EU", "Amount": None},
    ]
    calc = CalcMember(
        name="Delta", expression="", calc_type="difference",
        base_measure="Amount", ref_offset_dim="Product", ref_offset=0,
    )
    evaluate_calc_members([calc], rows, ["Amount"], ["Product", "Region"])
    assert [r["Delta"] for r in rows] == [0, 0, 0, None]


@pytest.mark.parametrize("offset", [-2, -1, 1, 2])
@pytest.mark.parametrize("one_dense_partition", [False, True])
def test_relative_offsets_use_complete_context_when_every_partition_omits_a_member(offset, one_dense_partition):
    rows = [
        {"Product": member, "Region": region, "Amount": amount}
        for region in ["EU", "US"]
        for member, amount in [("P1", 100), ("P3", 300), ("P4", 400)]
    ]
    if one_dense_partition:
        rows.extend([{"Product": "P2", "Region": "US", "Amount": 200}])
    calc = CalcMember(
        name="Delta", expression="", calc_type="difference",
        base_measure="Amount", ref_offset_dim="Product", ref_offset=offset,
    )
    evaluate_calc_members(
        [calc], rows, ["Amount"], ["Product", "Region"],
        relative_member_sequences={"Product": ("Product", ["P1", "P2", "P3", "P4"])},
    )
    expected = {
        -2: [100, 200, 400], -1: [100, 300, 100],
        1: [100, -100, 400], 2: [-200, 300, 400],
    }[offset]
    if one_dense_partition:
        dense = {
            -2: [100, 200, 200, 200], -1: [100, 100, 100, 100],
            1: [-100, -100, 400, -100], 2: [-200, 300, 400, -200],
        }[offset]
        assert [row["Delta"] for row in rows] == expected + dense
    else:
        assert [row["Delta"] for row in rows] == expected * 2


def test_calc_member_circular_ref_raises():
    """A self-referential circular WITH MEMBER raises ValueError (already a
    client-facing message); the Bug-6066 wrapper must let it pass through."""
    mdx = '''WITH
MEMBER [Measures].[A] AS [Measures].[B] + 1
MEMBER [Measures].[B] AS [Measures].[A] + 1
SELECT {[Measures].[A]} ON COLUMNS, [Region].[Region].Members ON ROWS FROM [demo]'''
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    rows = [{"Region": "EU", "Amount": 10}]
    with pytest.raises(ValueError):
        evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])


def test_difference_from_lag_zero_is_self_zero():
    """R3: Lag(0)/Lead(0) is a valid self-reference (member offset 0), so the
    difference is 0, not an all-blank column. Routing must key off the detected
    target dimension, not offset truthiness."""
    mdx = '''WITH
MEMBER [Measures].[Diff] AS
  [Measures].[Amount] - ([Measures].[Amount], [Time].[Time].CurrentMember.Lag(0))
SELECT {[Measures].[Diff]} ON COLUMNS, [Time].[Time].Members ON ROWS FROM [demo]'''
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    assert calcs[0].calc_type == "difference"
    assert calcs[0].ref_offset == 0
    assert calcs[0].ref_offset_dim  # relative navigation detected
    rows = [
        {"Time": "2023", "Amount": 100},
        {"Time": "2024", "Amount": 150},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Time"])
    assert rows[0]["Diff"] == pytest.approx(0.0)
    assert rows[1]["Diff"] == pytest.approx(0.0)


def test_difference_from_prev_member_unrecognized_labels_use_axis_order():
    """MED (member ordering): PrevMember on UNRECOGNISED text labels must resolve
    against the real axis order (the order the rows arrive in), not caption
    alphabetical. 'Phase Two' precedes 'Phase Ten' on the axis; alphabetical
    ordering ('Phase Ten' < 'Phase Two') would compute the difference against
    the wrong peer and emit silently-wrong numbers."""
    mdx = (
        "WITH MEMBER [Measures].[Diff] AS "
        "[Measures].[Amount] - "
        "([Measures].[Amount], [Stage].[Stage].CurrentMember.PrevMember) "
        "SELECT {[Measures].[Diff]} ON COLUMNS, "
        "[Stage].[Stage].Members ON ROWS FROM [demo]"
    )
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    assert calcs[0].ref_offset == -1
    # Axis order (as returned): Two -> Ten -> Alpha. Alphabetical would be
    # Alpha, Ten, Two — a completely different previous-member chain.
    rows = [
        {"Stage": "Phase Two", "Amount": 100},
        {"Stage": "Phase Ten", "Amount": 150},
        {"Stage": "Phase Alpha", "Amount": 120},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Stage"],
                          relative_member_sequences={"Stage": ("Stage", ["Phase Two", "Phase Ten", "Phase Alpha"])})
    by = {r["Stage"]: r["Diff"] for r in rows}
    assert by["Phase Two"] == pytest.approx(100.0)     # 100 - empty
    assert by["Phase Ten"] == pytest.approx(50.0)     # 150 - 100 (prev = Two)
    assert by["Phase Alpha"] == pytest.approx(-30.0)  # 120 - 150 (prev = Ten)


def test_running_total_unrecognized_labels_use_axis_order():
    """MED (member ordering): a running total over UNRECOGNISED text labels must
    accumulate in axis order, not alphabetical. Alphabetical order would sum the
    members in the wrong sequence and report wrong cumulative values."""
    calcs = [CalcMember(
        name="Running",
        expression="Sum(Head([Stage].[Stage].CurrentMember))",
        calc_type="running_total",
        base_measure="Amount",
    )]
    rows = [
        {"Stage": "Phase Two", "Amount": 100},
        {"Stage": "Phase Ten", "Amount": 30},
        {"Stage": "Phase Alpha", "Amount": 5},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Stage"])
    by = {r["Stage"]: r["Running"] for r in rows}
    # Axis order Two(100) -> Ten(130) -> Alpha(135). Alphabetical (Alpha, Ten,
    # Two) would give Alpha=5, Ten=35, Two=135 — wrong.
    assert by["Phase Two"] == pytest.approx(100.0)
    assert by["Phase Ten"] == pytest.approx(130.0)
    assert by["Phase Alpha"] == pytest.approx(135.0)


def test_running_and_relative_members_follow_returned_axis_order():
    """Bug-10728: captions do not override the order returned by the axis."""
    running = CalcMember(
        name="Running",
        expression="Sum(Head([Quarter].[Quarter].CurrentMember.Level.Members, ...))",
        calc_type="running_total",
        base_measure="Amount",
    )
    rows = [
        {"Quarter": "Q4", "Amount": 100},
        {"Quarter": "Q1", "Amount": 20},
    ]
    evaluate_calc_members([running], rows, ["Amount"], ["Quarter"])
    assert [row["Running"] for row in rows] == [100, 120]

    mdx = (
        "WITH MEMBER [Measures].[Diff] AS "
        "[Measures].[Amount] - "
        "([Measures].[Amount], [Quarter].[Quarter].CurrentMember.PrevMember) "
        "SELECT {[Measures].[Diff]} ON COLUMNS, "
        "[Quarter].[Quarter].Members ON ROWS FROM [demo]"
    )
    relative = parse_calc_members(parse_mdx(mdx).with_members)
    rows = [
        {"Quarter": "Q4", "Amount": 100},
        {"Quarter": "Q1", "Amount": 20},
    ]
    evaluate_calc_members(relative, rows, ["Amount"], ["Quarter"],
                          relative_member_sequences={"Quarter": ("Quarter", ["Q4", "Q1"])})
    assert [row["Diff"] for row in rows] == [100, -80]


def test_calc_member_parse_failure_with_member_surfaces(monkeypatch):
    """R3: a parse failure on a statement that DECLARES a WITH MEMBER clause
    must SURFACE as a fault, not silently drop the calc-member column. A parse
    failure on a statement WITHOUT WITH MEMBER stays non-fatal (axis fallback)."""
    from src.dax import mdx_execute

    def _boom_parse(_mdx):
        raise RuntimeError("tree-sitter parse blew up")

    monkeypatch.setattr(mdx_execute, "parse_mdx", _boom_parse, raising=False)
    import src.dax.ts_mdx_parser as _tsp
    monkeypatch.setattr(_tsp, "parse_mdx", _boom_parse)

    with_member_mdx = '''WITH
MEMBER [Measures].[Diff] AS [Measures].[Amount] - 1
SELECT {[Measures].[Diff]} ON COLUMNS, [Time].[Time].Members ON ROWS FROM [demo]'''
    with pytest.raises(ValueError, match="Calculated member parse failed"):
        mdx_execute.build_real_execute_response(
            mdx=with_member_mdx, catalog="demo",
            columns=["Time", "Amount"],
            rows=[{"Time": "2023", "Amount": 100}],
            measures_meta=[{"name": "Amount"}],
            dimensions_meta=[{"name": "Time"}],
        )

    # No WITH MEMBER -> parse failure stays non-fatal (must NOT raise here).
    plain_mdx = 'SELECT {[Measures].[Amount]} ON COLUMNS, ' \
                '[Time].[Time].Members ON ROWS FROM [demo]'
    xml = mdx_execute.build_real_execute_response(
        mdx=plain_mdx, catalog="demo",
        columns=["Time", "Amount"],
        rows=[{"Time": "2023", "Amount": 100}],
        measures_meta=[{"name": "Amount"}],
        dimensions_meta=[{"name": "Time"}],
    )
    assert isinstance(xml, str) and xml


def test_calc_member_eval_failure_surfaced_not_swallowed(monkeypatch):
    """Bug-6066: build_real_execute_response must SURFACE a calc-member
    evaluation failure as a fault (ValueError) rather than swallowing it and
    returning a response with the WITH MEMBER column silently dropped."""
    from src.dax import mdx_execute

    def _boom(*_a, **_k):
        raise RuntimeError("kaboom in calc eval")

    monkeypatch.setattr(mdx_execute, "evaluate_calc_members", _boom)
    mdx = '''WITH
MEMBER [Measures].[Diff] AS
  [Measures].[Amount] - ([Measures].[Amount], [Time].[Time].[2023])
SELECT {[Measures].[Diff]} ON COLUMNS, [Time].[Time].Members ON ROWS FROM [demo]'''
    with pytest.raises(ValueError, match="Calculated member evaluation failed"):
        mdx_execute.build_real_execute_response(
            mdx=mdx,
            catalog="demo",
            columns=["Time", "Amount"],
            rows=[{"Time": "2023", "Amount": 100}],
            measures_meta=[{"name": "Amount"}],
            dimensions_meta=[{"name": "Time"}],
        )


def test_calc_member_grammar_parse_error_with_member_faults():
    """Bug-6066 (root fix): the REALISTIC failure mode is a grammar-level parse
    error, where ``parse_mdx`` does NOT raise — it returns a ParsedMDX with a
    'Tree-sitter parse error' warning and with_members EMPTY (or partially/
    wrongly recovered). Previously the fault branch only fired for a
    monkeypatched environmental exception, so a genuinely unparseable
    WITH MEMBER statement STILL silently dropped its calc columns. This must now
    fault (SOAP client error) instead of returning a silently-incomplete result.
    No monkeypatching — a real unparseable WITH MEMBER statement is used."""
    from src.dax import mdx_execute

    # An unparseable WITH MEMBER body: the calc expression runs straight into a
    # nested SELECT the MDX grammar cannot accept, so root.has_error is set and
    # with_members comes back empty — the exact silent-drop mode Bug-6066 leaves.
    broken_mdx = (
        "WITH MEMBER [Measures].[Ratio] AS "
        "([Measures].[Amount] / SELECT FROM WHERE ON ROWS FROM [demo]"
    )
    parsed = parse_mdx(broken_mdx)
    # Precondition: the parser did NOT raise and produced a parse-error warning
    # with no usable members — the state that used to slip through silently.
    assert any("parse error" in w.lower() for w in parsed.warnings)
    assert parsed.with_members == []

    with pytest.raises(ValueError, match="Calculated member parse failed"):
        mdx_execute.build_real_execute_response(
            mdx=broken_mdx, catalog="demo",
            columns=["Amount"],
            rows=[{"Amount": 100}],
            measures_meta=[{"name": "Amount"}],
            dimensions_meta=[],
        )


def test_calc_member_grammar_partial_recovery_faults():
    """Bug-6066 (R1 finding): a parse error that drops SOME (not all) declared
    members must also fault. Here two members are declared but only one survives
    error recovery — returning the partial result would silently drop the other
    calculated column. The guard compares recovered-usable count against the
    declared MEMBER count. Real unparseable statement, no monkeypatching."""
    from src.dax import mdx_execute

    # Member B has no ``AS`` body, so the grammar recovers only A (a genuine
    # partial recovery: 1 usable of 2 declared MEMBERs).
    broken_mdx = (
        "WITH MEMBER [Measures].[A] AS [Measures].[Amount] * 2 "
        "MEMBER [Measures].[B] "
        "SELECT {[Measures].[A]} ON 0 FROM [demo]"
    )
    parsed = parse_mdx(broken_mdx)
    # Precondition: the statement is malformed (has_error), and the grammar
    # recovered fewer members than were declared.
    assert parsed.has_error
    assert 0 < len(parsed.with_members) < 2

    with pytest.raises(ValueError, match="Calculated member parse failed"):
        mdx_execute.build_real_execute_response(
            mdx=broken_mdx, catalog="demo",
            columns=["Amount"],
            rows=[{"Amount": 100}],
            measures_meta=[{"name": "Amount"}],
            dimensions_meta=[],
        )


def test_calc_member_caption_with_member_word_does_not_false_fault():
    """Bug-6066 (R2 finding): the declared-count guard must count only MEMBER
    DECLARATION keywords, not the word 'Member' inside a bracketed caption or
    string literal. This statement uses Generate/Ascendants (the grammar
    over-reports has_error) AND a measure caption containing 'Member', yet its
    single member is fully recovered — it must NOT fault. Real grammar, no
    monkeypatching."""
    from src.dax import mdx_execute

    mdx = (
        "WITH MEMBER [Measures].[Total Member Revenue] As "
        "'AddCalculatedMembers([account_type].[account_type].currentmember.children).count'\n"
        "Set FilteredMembers As '{[account_type].[account_type].[All]}'\n"
        "Select {[Measures].[Total Member Revenue]} on ROWS, "
        "Hierarchize(Generate(FilteredMembers, "
        "Ascendants([account_type].[account_type].currentmember))) "
        "DIMENSION PROPERTIES PARENT_UNIQUE_NAME, MEMBER_TYPE ON COLUMNS FROM [m]"
    )
    parsed = parse_mdx(mdx)
    # Wave C #3 grammar fix: Generate/Ascendants + a 'Member' caption now parse
    # CLEANLY (no has_error over-flag), and the member is recovered.
    assert not parsed.has_error
    assert len(parsed.with_members) == 1 and parsed.with_members[0].expression.strip()

    # Must build a response, NOT raise (the raw 'Member' word count is 3 here).
    xml = mdx_execute.build_real_execute_response(
        mdx=mdx, catalog="m",
        columns=["account_type"],
        rows=[{"account_type": "CURRENT"}, {"account_type": "LOAN"}],
        measures_meta=[],
        dimensions_meta=[{"name": "account_type"}],
    )
    assert isinstance(xml, str) and "Total Member Revenue" in xml


def test_with_set_only_query_with_member_caption_does_not_false_fault():
    """Bug-6607 (R3 Fable finding): a valid WITH SET-only query (ZERO MEMBER
    declarations) whose measure caption contains the word 'Member', combined with
    a grammar has_error over-flag (Generate/Ascendants), must NOT fault. The
    guard now gates on the declared-MEMBER count (computed on the literal-stripped
    MDX), so a zero-declaration statement can never be mistaken for a dropped
    calc-member. Real grammar, no monkeypatching."""
    from src.dax import mdx_execute

    mdx = (
        "WITH SET FilteredMembers As '{[account_type].[account_type].[All]}'\n"
        "Select {[Measures].[Total Member Revenue]} on ROWS, "
        "Hierarchize(Generate(FilteredMembers, "
        "Ascendants([account_type].[account_type].currentmember))) "
        "DIMENSION PROPERTIES PARENT_UNIQUE_NAME, MEMBER_TYPE ON COLUMNS FROM [m]"
    )
    parsed = parse_mdx(mdx)
    # Wave C #3 grammar fix: a bare-named WITH SET with Generate/Ascendants now
    # parses CLEANLY; there are NO member declarations.
    assert not parsed.has_error
    assert parsed.with_members == []

    # Must NOT raise — a zero-declaration query has no calc column to drop.
    xml = mdx_execute.build_real_execute_response(
        mdx=mdx, catalog="m",
        columns=["account_type"],
        rows=[{"account_type": "CURRENT"}, {"account_type": "LOAN"}],
        measures_meta=[],
        dimensions_meta=[{"name": "account_type"}],
    )
    assert isinstance(xml, str) and xml


@pytest.mark.parametrize("comment", ["// member calc\n", "-- member note\n", "/* member block */ "])
def test_valid_with_member_with_comment_does_not_false_fault(comment):
    """Bug-6611 (R4 Fable finding): the Tree-sitter MDX grammar has no comment
    rule, so ANY comment (//, --, /* */ — all valid SSAS MDX) sets has_error on
    an otherwise perfectly-parsed statement. A comment containing the word
    'member' must NOT inflate the declared-member count and false-fault a valid,
    fully-recovered WITH MEMBER query. The declared count is now taken on MDX with
    comments stripped. Real grammar, no monkeypatching."""
    from src.dax import mdx_execute

    mdx = (
        comment
        + "WITH MEMBER [Measures].[Diff] AS [Measures].[Amount] * 2 "
        "SELECT {[Measures].[Diff]} ON COLUMNS, "
        "[Time].[Time].Members ON ROWS FROM [demo]"
    )
    parsed = parse_mdx(mdx)
    # Wave C #3 grammar fix: comments are now a grammar `extra`, so a commented
    # WITH MEMBER parses CLEANLY (no has_error) and the member is recovered.
    assert not parsed.has_error
    assert len(parsed.with_members) == 1 and parsed.with_members[0].expression.strip()

    # Must NOT raise: exactly one member declared and one usable member recovered.
    xml = mdx_execute.build_real_execute_response(
        mdx=mdx, catalog="demo",
        columns=["Time", "Amount"],
        rows=[{"Time": "2023", "Amount": 100}, {"Time": "2024", "Amount": 150}],
        measures_meta=[{"name": "Amount"}],
        dimensions_meta=[{"name": "Time"}],
    )
    assert isinstance(xml, str) and xml


def test_bug6612_nested_block_comment_does_not_false_fault():
    """Bug-6612: SSAS MDX block comments NEST. A non-greedy strip regex closed at
    the first ``*/`` and left the outer comment's tail (containing a standalone
    'member') as live text, inflating the declared-member count (2 vs 1) and
    faulting a VALID single-member query. The depth-aware strip scanner removes
    the whole nested comment, so the count matches the one recovered member and
    the query renders. Real grammar, no monkeypatching."""
    from src.dax import mdx_execute

    # Outer tail after the inner '*/' contains the standalone word 'member'.
    mdx = (
        "/* outer /* inner */ member tail */ "
        "WITH MEMBER [Measures].[Diff] AS [Measures].[Amount] * 2 "
        "SELECT {[Measures].[Diff]} ON COLUMNS, "
        "[Time].[Time].Members ON ROWS FROM [demo]"
    )
    parsed = parse_mdx(mdx)
    assert len(parsed.with_members) == 1 and parsed.with_members[0].expression.strip()

    # Declared-member count (strip scanner) must be exactly 1, not inflated to 2.
    stripped = mdx_execute._mdx_strip_literals_and_comments(mdx)
    import re as _re
    assert len(_re.findall(r"\bMEMBER\b", stripped, _re.IGNORECASE)) == 1

    # Must NOT raise: the valid single-member query renders.
    xml = mdx_execute.build_real_execute_response(
        mdx=mdx, catalog="demo",
        columns=["Time", "Amount"],
        rows=[{"Time": "2023", "Amount": 100}, {"Time": "2024", "Amount": 150}],
        measures_meta=[{"name": "Amount"}],
        dimensions_meta=[{"name": "Time"}],
    )
    assert isinstance(xml, str) and xml


def test_calc_member_grammar_parse_error_without_member_non_fatal():
    """A grammar parse-error warning on a statement WITHOUT a WITH MEMBER clause
    stays non-fatal — the axis layout is recovered by the regex helpers and no
    calc columns are at risk of being dropped."""
    from src.dax import mdx_execute

    # Malformed-but-no-calc-member statement: still parses with a warning, but
    # there is nothing to silently drop, so it must NOT fault.
    plain_broken = "SELECT {[Measures].[Amount]} ON COLUMNS FROM [demo] WHERE @@@"
    xml = mdx_execute.build_real_execute_response(
        mdx=plain_broken, catalog="demo",
        columns=["Amount"],
        rows=[{"Amount": 100}],
        measures_meta=[{"name": "Amount"}],
        dimensions_meta=[],
    )
    assert isinstance(xml, str) and xml


def test_running_total():
    calcs = [CalcMember(
        name="Running",
        expression="Sum(Head([Measures].[Amount]))",
        calc_type="running_total",
        base_measure="Amount",
    )]
    rows = [
        {"Month": "Jan", "Amount": 10},
        {"Month": "Feb", "Amount": 20},
        {"Month": "Mar", "Amount": 30},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Month"])
    assert rows[0]["Running"] == pytest.approx(10.0)
    assert rows[1]["Running"] == pytest.approx(30.0)
    assert rows[2]["Running"] == pytest.approx(60.0)


def test_rank_with_ties():
    calcs = [CalcMember(
        name="MyRank",
        expression="Rank(current, [Measures].[Amount])",
        calc_type="rank_desc",
        base_measure="Amount",
    )]
    rows = [
        {"Region": "A", "Amount": 300},
        {"Region": "B", "Amount": 100},
        {"Region": "C", "Amount": 500},
        {"Region": "D", "Amount": 100},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])

    # F-002-14: competition ranking — equal values share the SAME rank
    # (Excel semantics): 500 -> 1, 300 -> 2, 100 (twice) -> 3 and 3.
    assert rows[2]["MyRank"] == 1   # Amount 500
    assert rows[0]["MyRank"] == 2   # Amount 300
    assert rows[1]["MyRank"] == 3   # Amount 100 (tie)
    assert rows[3]["MyRank"] == 3   # Amount 100 (tie)


def test_difference_running_total_and_rank_keep_source_decimal_precision():
    """Source decimals arrive as text. Rounding them to floats first turns
    100000000000000.01 - 100000000000000.00 into 0.015625, 0.1 + 0.2 into
    0.30000000000000004 and two different high-precision values into a tie."""
    diff = parse_calc_members(parse_mdx(
        "WITH MEMBER [Measures].[Diff] AS [Measures].[Amount] - "
        "([Measures].[Amount], [Time].[Time].[2023]) "
        "SELECT {[Measures].[Diff]} ON COLUMNS, [Time].[Time].Members ON ROWS FROM [demo]"
    ).with_members)
    rows = [{"Time": "2023", "Amount": "100000000000000.00"},
            {"Time": "2024", "Amount": "100000000000000.01"}]
    evaluate_calc_members(diff, rows, ["Amount"], ["Time"])
    assert [row["Diff"] for row in rows] == [0.0, 0.01]

    running = [CalcMember(name="Running", expression="Sum(Head([Measures].[Amount]))",
                          calc_type="running_total", base_measure="Amount")]
    rows = [{"Month": "Jan", "Amount": "0.1"}, {"Month": "Feb", "Amount": "0.2"}]
    evaluate_calc_members(running, rows, ["Amount"], ["Month"])
    assert [row["Running"] for row in rows] == [0.1, 0.3]

    # Bug-11664: beyond the default 28-digit context the 0.01 was rounded
    # away and the cancelling total came back as 0.
    rows = [{"Month": "Jan", "Amount": "1000000000000000000000000000"},
            {"Month": "Feb", "Amount": "0.01"},
            {"Month": "Mar", "Amount": "-1000000000000000000000000000"}]
    evaluate_calc_members(running, rows, ["Amount"], ["Month"])
    assert [row["Running"] for row in rows] == [1e27, 1e27, 0.01]

    rows = [{"Time": "2023", "Amount": "12345678901234567890.123456789012345678"},
            {"Time": "2024", "Amount": "12345678901234567890.123456789012345679"}]
    evaluate_calc_members(diff, rows, ["Amount"], ["Time"])
    assert [row["Diff"] for row in rows] == [0.0, 1e-18]

    rank = [CalcMember(name="MyRank", expression="Rank(current, [Measures].[Amount])",
                       calc_type="rank_desc", base_measure="Amount")]
    rows = [{"Region": "A", "Amount": "100000000000000.01"},
            {"Region": "B", "Amount": "100000000000000.02"}]
    evaluate_calc_members(rank, rows, ["Amount"], ["Region"])
    assert [row["MyRank"] for row in rows] == [2, 1]


@pytest.mark.parametrize("kind", ["pct_grand_total", "pct_parent", "pct_row_total", "pct_col_total", "index"])
@pytest.mark.parametrize("as_decimal", [False, True])
def test_percentages_and_index_keep_cancelling_source_decimal_totals(kind, as_decimal):
    from decimal import Decimal

    values = ["1000000000000000000000000000", "0.01", "-1000000000000000000000000000", None]
    rows = [{"Parent": "A", "Child": str(i),
             "Amount": Decimal(value) if as_decimal and value is not None else value}
            for i, value in enumerate(values)]
    calc = CalcMember(name="Value", expression="x", calc_type=kind, base_measure="Amount",
                      index_dimension="Child")
    evaluate_calc_members(
        [calc], rows, ["Amount"], ["Parent", "Child"],
        row_axis_dims=["Child"] if kind == "pct_col_total" else ["Parent"],
        col_axis_dims=["Parent"] if kind == "pct_col_total" else ["Child"],
    )
    expected = [3e31, 300.0, -3e31, None] if kind == "index" else [1e29, 1.0, -1e29, None]
    assert [r["Value"] for r in rows] == expected


def test_parent_difference_keeps_reaggregated_source_decimal_precision():
    calc = CalcMember(name="Value", expression="x", calc_type="pct_parent",
                      base_measure="Amount", parent_difference=True)
    rows = [{"Parent": "A", "Child": "x", "Amount": "100000000000000.01"}]
    evaluate_calc_members(
        [calc], rows, ["Amount"], ["Parent", "Child"],
        measures_meta=[{"name": "Amount", "default_agg": "avg"}],
        denom_requery_results={("Value", ("A",)): "100000000000000.00"},
    )
    assert rows[0]["Value"] == 0.01


@pytest.mark.parametrize("kind,key", [
    ("pct_grand_total", "__grand__"), ("pct_parent", ("A",)),
    ("pct_row_total", ("A",)), ("pct_col_total", ("A",)),
])
def test_percentages_keep_decimal_reaggregated_denominators(kind, key):
    calc = CalcMember(name="Value", expression="x", calc_type=kind, base_measure="Amount")
    rows = [{"Parent": "A", "Child": "x", "Amount": "1e-400"}]
    evaluate_calc_members(
        [calc], rows, ["Amount"], ["Parent", "Child"],
        row_axis_dims=["Child"] if kind == "pct_col_total" else ["Parent"],
        col_axis_dims=["Parent"] if kind == "pct_col_total" else ["Child"],
        measures_meta=[{"name": "Amount", "default_agg": "avg"}],
        denom_requery_results={("Value", key): "2e-400"},
    )
    assert rows[0]["Value"] == 0.5


def test_native_float_member_difference_uses_actual_cell_values():
    calc = parse_calc_members(parse_mdx(
        "WITH MEMBER [Measures].[Diff] AS [Measures].[Amount] - "
        "([Measures].[Amount], [Time].[Time].[2023]) "
        "SELECT {[Measures].[Diff]} ON 0, [Time].[Time].Members ON 1 FROM [demo]"
    ).with_members)
    rows = [{"Time": "2023", "Amount": 1e17},
            {"Time": "2024", "Amount": 100000000000000016.0}]
    evaluate_calc_members(calc, rows, ["Amount"], ["Time"])
    assert [row["Diff"] for row in rows] == [0.0, 16.0]


@pytest.mark.parametrize("values", [
    [1e17, -100000000000000016.0, 16.0],
    [1e200, 5e-324, -1e200, -5e-324],
])
def test_native_float_zero_denominator_stays_empty(values):
    calc = CalcMember(name="Pct", expression="x", calc_type="pct_grand_total",
                      base_measure="Amount")
    rows = [{"Country": str(i), "Amount": value} for i, value in enumerate(values)]
    evaluate_calc_members([calc], rows, ["Amount"], ["Country"])
    assert [row["Pct"] for row in rows] == [None] * len(values)


def test_rank_smallest_to_largest():
    calcs = [CalcMember(
        name="MyRank",
        expression="Rank(current, [Measures].[Amount], ASC)",
        calc_type="rank_asc",
        base_measure="Amount",
    )]
    rows = [
        {"Region": "A", "Amount": 300},
        {"Region": "B", "Amount": 100},
        {"Region": "C", "Amount": 500},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    assert rows[1]["MyRank"] == 1
    assert rows[0]["MyRank"] == 2
    assert rows[2]["MyRank"] == 3


def test_running_total_date_captions_keep_returned_axis_order():
    """Bug-10728: date-like captions do not override the returned axis order."""
    calcs = [CalcMember(
        name="Running",
        expression="Sum(Head([Month].[Month].CurrentMember.Level.Members, ...))",
        calc_type="running_total",
        base_measure="Amount",
    )]
    rows = [
        {"Month": "2025-03", "Amount": 30},
        {"Month": "2025-01", "Amount": 10},
        {"Month": "2025-02", "Amount": 20},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Month"])
    vals = {r["Month"]: r["Running"] for r in rows}
    assert vals["2025-03"] == pytest.approx(30.0)
    assert vals["2025-01"] == pytest.approx(40.0)
    assert vals["2025-02"] == pytest.approx(60.0)


def test_running_total_month_captions_keep_returned_axis_order():
    """Bug-10728: month-name captions do not imply chronological order."""
    calcs = [CalcMember(
        name="Running",
        expression="Sum(Head([Month].[Month].CurrentMember.Level.Members, ...))",
        calc_type="running_total",
        base_measure="Amount",
    )]
    rows = [
        {"Month": "Mar", "Amount": 30},
        {"Month": "Jan", "Amount": 10},
        {"Month": "Feb", "Amount": 20},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Month"])
    vals = {r["Month"]: r["Running"] for r in rows}
    assert vals["Mar"] == pytest.approx(30.0)
    assert vals["Jan"] == pytest.approx(40.0)
    assert vals["Feb"] == pytest.approx(60.0)


def test_running_total_quarter_captions_keep_returned_axis_order():
    """Bug-10728: quarter labels do not imply numeric order."""
    calcs = [CalcMember(
        name="Running",
        expression="Sum(Head([Quarter].[Quarter].CurrentMember.Level.Members, ...))",
        calc_type="running_total",
        base_measure="Amount",
    )]
    rows = [
        {"Quarter": "Q3", "Amount": 30},
        {"Quarter": "Q1", "Amount": 10},
        {"Quarter": "Q2", "Amount": 20},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Quarter"])
    vals = {r["Quarter"]: r["Running"] for r in rows}
    assert vals["Q3"] == pytest.approx(30.0)
    assert vals["Q1"] == pytest.approx(40.0)
    assert vals["Q2"] == pytest.approx(60.0)


def test_rank_partitioned_by_non_target_dims():
    """Rank must restart per partition (e.g., per Year), not be global."""
    calcs = [CalcMember(
        name="MyRank",
        expression="Rank([Product].[Product].CurrentMember, [Set], [Measures].[Amount])",
        calc_type="rank_desc",
        base_measure="Amount",
    )]
    rows = [
        {"Year": "2024", "Product": "A", "Amount": 100},
        {"Year": "2024", "Product": "B", "Amount": 300},
        {"Year": "2025", "Product": "A", "Amount": 500},
        {"Year": "2025", "Product": "B", "Amount": 200},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Year", "Product"])
    assert rows[0]["MyRank"] == 2  # 2024 A=100 is rank 2 within 2024
    assert rows[1]["MyRank"] == 1  # 2024 B=300 is rank 1 within 2024
    assert rows[2]["MyRank"] == 1  # 2025 A=500 is rank 1 within 2025
    assert rows[3]["MyRank"] == 2  # 2025 B=200 is rank 2 within 2025


# ---------------------------------------------------------------------------
# B.3b — Index (Show Values As > Index)
# ---------------------------------------------------------------------------

def test_index_classification():
    mdx = '''WITH
MEMBER [Measures].[Idx] AS
  [Measures].[Amount] / Average(Descendants([Geography].[Geography].[(All)], [Geography].[Geography].[Country]), [Measures].[Amount]) * 100
SELECT
  {[Measures].[Idx]} ON COLUMNS,
  [Geography].[Geography].Members ON ROWS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)
    assert len(calcs) == 1
    assert calcs[0].calc_type == "index"


def test_index_keeps_independent_coordinates_and_explicit_peer_level():
    """Bug-10830: Product's average cannot erase Region's current coordinate."""
    expression = "[Measures].[Amount] / Avg(Descendants([Product].[Product].[All], [Product].[Product].[Product]), [Measures].[Amount]) * 100"
    parsed = parse_mdx("WITH MEMBER [Measures].[Idx] AS " + expression + " SELECT {[Measures].[Idx]} ON 0 FROM [demo]")
    calcs = parse_calc_members(parsed.with_members)
    rows = [
        {"Product": "A", "Region": "East", "Amount": 10},
        {"Product": "B", "Region": "East", "Amount": 30},
        {"Product": "A", "Region": "West", "Amount": 100},
        {"Product": "B", "Region": "West", "Amount": 300},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Product", "Region"])
    assert [row["Idx"] for row in rows] == [50, 150, 50, 150]
    assert (calcs[0].index_hierarchy, calcs[0].index_level) == ("Product", "Product")


def test_plain_set_rank_preserves_order_and_empty_members():
    parsed = parse_mdx("WITH MEMBER [Measures].[Position] AS Rank([Product].[Product].CurrentMember,[Product].[Product].Members) SELECT {[Measures].[Position]} ON 0 FROM [demo]")
    calcs = parse_calc_members(parsed.with_members)
    rows = [{"Product": "B", "Amount": 50}, {"Product": "A", "Amount": None}, {"Product": "C", "Amount": 100}]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Product"])
    assert [row["Position"] for row in rows] == [1, 2, 3]


def test_index_evaluation():
    calcs = [CalcMember(
        name="Idx",
        expression="[Measures].[Amount] / Average(Descendants([Geo].[(All)], [Geo].[Country]), [Measures].[Amount]) * 100",
        calc_type="index",
        base_measure="Amount",
    )]
    rows = [
        {"Region": "A", "Amount": 100},
        {"Region": "B", "Amount": 200},
        {"Region": "C", "Amount": 300},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    assert rows[0]["Idx"] == pytest.approx(50.0)
    assert rows[1]["Idx"] == pytest.approx(100.0)
    assert rows[2]["Idx"] == pytest.approx(150.0)


def test_index_with_nulls():
    calcs = [CalcMember(
        name="Idx",
        expression="[Measures].[Amount] / Average(Descendants([Geo].[(All)]), [Measures].[Amount]) * 100",
        calc_type="index",
        base_measure="Amount",
    )]
    rows = [
        {"Region": "A", "Amount": 100},
        {"Region": "B", "Amount": None},
        {"Region": "C", "Amount": 300},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    assert rows[0]["Idx"] == pytest.approx(50.0)
    assert rows[1]["Idx"] is None
    assert rows[2]["Idx"] == pytest.approx(150.0)


def test_index_all_zeros():
    calcs = [CalcMember(
        name="Idx",
        expression="[Measures].[Amount] / Average(Descendants([Geo].[(All)]), [Measures].[Amount]) * 100",
        calc_type="index",
        base_measure="Amount",
    )]
    rows = [
        {"Region": "A", "Amount": 0},
        {"Region": "B", "Amount": 0},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    assert rows[0]["Idx"] is None
    assert rows[1]["Idx"] is None


# ---------------------------------------------------------------------------
# B.4 — Integration and edge cases
# ---------------------------------------------------------------------------

def test_multiple_calc_members_in_same_pivot():
    calcs = [
        CalcMember(
            name="Pct",
            expression="[Measures].[Amount] / ([Measures].[Amount], [R].[(All)])",
            calc_type="pct_grand_total",
            base_measure="Amount",
        ),
        CalcMember(
            name="Running",
            expression="Sum(Head([Measures].[Amount]))",
            calc_type="running_total",
            base_measure="Amount",
        ),
    ]
    rows = [
        {"Region": "A", "Amount": 40},
        {"Region": "B", "Amount": 60},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    assert rows[0]["Pct"] == pytest.approx(0.4)
    assert rows[1]["Pct"] == pytest.approx(0.6)
    assert rows[0]["Running"] == pytest.approx(40.0)
    assert rows[1]["Running"] == pytest.approx(100.0)


def test_ratio_expression():
    mdx = '''WITH
MEMBER [Measures].[Margin] AS
  [Measures].[Profit] / [Measures].[Revenue]
SELECT
  {[Measures].[Margin]} ON COLUMNS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)
    assert calcs[0].calc_type == "arithmetic"

    rows = [
        {"Region": "A", "Revenue": 1000, "Profit": 200},
        {"Region": "B", "Revenue": 500, "Profit": 150},
    ]
    evaluate_calc_members(calcs, rows, ["Revenue", "Profit"], ["Region"])
    assert rows[0]["Margin"] == pytest.approx(0.2)
    assert rows[1]["Margin"] == pytest.approx(0.3)


def test_ratio_division_by_zero():
    calcs = [CalcMember(
        name="Margin",
        expression="[Measures].[Profit] / [Measures].[Revenue]",
        calc_type="ratio",
        base_measure="Profit",
    )]
    rows = [{"Region": "A", "Revenue": 0, "Profit": 100}]
    evaluate_calc_members(calcs, rows, ["Revenue", "Profit"], ["Region"])
    assert rows[0]["Margin"] is None


@pytest.mark.parametrize("written, expected", [
    ('FORMAT_STRING = "Percent"', "Percent"),
    ("FORMAT_STRING = 'Percent'", "Percent"),
    ("format_string = '#,##0 ''units'''", "#,##0 'units'"),
])
def test_with_member_format_string_preserved(written, expected):
    """The format string is the literal's text, whichever quotes delimit it.

    Covers Bug-13694: a single-quoted FORMAT_STRING is unquoted and decoded.
    """
    mdx = (
        "WITH MEMBER [Measures].[Pct] AS "
        "[Measures].[Amount] / ([Measures].[Amount], [R].[(All)]), "
        f"{written} "
        "SELECT {[Measures].[Pct]} ON COLUMNS FROM [demo]"
    )
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)
    assert calcs[0].format_string == expected


def test_pct_parent_currentmember_parent_extracts_ref():
    """Bug-569 regression: CurrentMember.Parent MDX must be parsed by _extract_parent_ref."""
    from src.dax.mdx_calc_members import _extract_parent_ref
    expr = "[Measures].[Amount] / ([Measures].[Amount], [Date].[Calendar].CurrentMember.Parent)"
    assert _extract_parent_ref(expr) == (["Date", "Calendar"], [])
    expr_short = "[Measures].[Amount] / ([Measures].[Amount], [Date].[Calendar].Parent)"
    assert _extract_parent_ref(expr_short) == (["Date", "Calendar"], [])


def test_extract_difference_ref_composite_key_path():
    """Bug-3619 (F-P4b1-01): a composite-key reference (`&[k0]&[k1]`) must
    extract the deepest key as the member value and tag the ancestor key with
    its DEPTH above the named level — NOT the named level itself. The uname
    carries no ancestor level name, so depth is resolved positionally against
    the result columns at scope time."""
    from src.dax.mdx_calc_members import _extract_difference_ref
    expr = (
        "[Measures].[Amount] - ([Measures].[Amount], "
        "[geo].[geo].[City].&[Germany]&[Berlin])"
    )
    parts, ancestors = _extract_difference_ref(expr)
    # member value is the deepest key (Berlin), matched on the City level.
    assert parts == ["City", "geo", "Berlin"]
    # Germany is the immediate parent of the named level (depth 1), NOT tagged
    # with the named level "City" (the previous self-referential bug).
    assert ancestors == [(1, "Germany")]


def test_extract_difference_ref_single_key_unchanged():
    """Bug-3619: a single-key reference extracts the key, no ancestor."""
    from src.dax.mdx_calc_members import _extract_difference_ref
    expr = (
        "[Measures].[Amount] - ([Measures].[Amount], "
        "[geo].[geo].[City].&[Berlin])"
    )
    parts, ancestors = _extract_difference_ref(expr)
    assert parts == ["City", "geo", "Berlin"]
    assert ancestors == []


def test_extract_difference_ref_caption_form_unchanged():
    """Bug-3619: the legacy caption form keeps its existing behaviour."""
    from src.dax.mdx_calc_members import _extract_difference_ref
    expr = "[Measures].[Amount] - ([Measures].[Amount], [Time].[Time].[2023])"
    parts, ancestors = _extract_difference_ref(expr)
    assert parts == ["Time", "Time", "2023"]
    assert ancestors == []


@pytest.mark.parametrize("calc_type, expected", [
    ("difference", [0.0, 60.0, 899.0, 150.0]),
    ("pct_difference", [0.0, 0.6, 8.99, 1.5]),
])
def test_difference_composite_key_ancestor_scoped(calc_type, expected):
    """Bug-3619 (F-P4b1-01): with a composite-key reference, the reference cell
    is scoped by the ancestor key, and the difference is computed per peer
    outside the reference scope.

    This test drives the REAL parser end-to-end — ``ref_member_parts`` and
    ``ref_ancestor_filters`` come from ``_extract_difference_ref``, NOT a
    hand-fed corrected ancestor column. The previous version bypassed the
    parser by feeding ``[("Country","Germany")]`` (a value the parser never
    produced), masking the broken ancestor-level mapping."""
    from src.dax.mdx_calc_members import _extract_difference_ref
    expr = (
        "[Measures].[Amount] - ([Measures].[Amount], "
        "[geo].[geo].[City].&[Germany]&[1])"
    )
    parts, ancestors = _extract_difference_ref(expr)
    calc = CalcMember(
        name="Diff",
        expression=expr,
        calc_type=calc_type,
        base_measure="Amount",
        ref_member_parts=parts,
        ref_ancestor_filters=ancestors,
    )
    rows = [
        {"Country": "Germany", "City": 1, "Amount": 100},
        {"Country": "Germany", "City": 2, "Amount": 160},
        {"Country": "France", "City": 1, "Amount": 999},
        {"Country": "Spain", "City": "1", "Amount": 250},
    ]
    evaluate_calc_members([calc], rows, ["Amount"], ["Country", "City"])
    # Only Germany's key 1 is in the reference path. The numeric and text
    # keys with the same spelling under other parents are outside its scope.
    assert [row["Diff"] for row in rows] == pytest.approx(expected)


def test_pct_parent_resolves_named_dim_not_last():
    """Bug-569 regression: when ref_member_parts match a dim_col that is NOT last, use it."""
    calcs = [CalcMember(
        name="Pct Parent",
        expression="[Measures].[Amount] / ([Measures].[Amount], [Country].[Country].CurrentMember.Parent)",
        calc_type="pct_parent",
        base_measure="Amount",
        ref_member_parts=["Country", "Country"],
    )]
    rows = [
        {"Country": "France", "Year": "2024", "Amount": 100},
        {"Country": "Germany", "Year": "2024", "Amount": 200},
        {"Country": "France", "Year": "2025", "Amount": 150},
        {"Country": "Germany", "Year": "2025", "Amount": 250},
    ]
    # Country is dim_cols[0], Year is dim_cols[1] — without fix, dim_cols[-1]=Year is used as child
    evaluate_calc_members(calcs, rows, ["Amount"], ["Country", "Year"])
    # child_dim=Country => parent_dims=[Year] => group by Year
    # Year 2024: France 100/(100+200)=0.333, Germany 200/300=0.667
    # Year 2025: France 150/(150+250)=0.375, Germany 250/400=0.625
    assert rows[0]["Pct Parent"] == pytest.approx(100 / 300)
    assert rows[1]["Pct Parent"] == pytest.approx(200 / 300)
    assert rows[2]["Pct Parent"] == pytest.approx(150 / 400)
    assert rows[3]["Pct Parent"] == pytest.approx(250 / 400)


def test_custom_group_preserves_exact_decimal_sums_and_bigint_extrema():
    group = CalcMember(
        name="Combined",
        expression="Aggregate({[Region].[A], [Region].[B]})",
        calc_type="aggregate_set",
        base_measure="",
        dim_name="Region",
        aggregate_members=["A", "B"],
    )
    rows = [
        {"Region": "A", "Amount": "123456789012345678901234567890.12345678",
         "Lowest": 9007199254740993, "Highest": 9007199254740993},
        {"Region": "B", "Amount": Decimal("-123456789012345678901234567890.12345677"),
         "Lowest": 9007199254740995, "Highest": 9007199254740995},
    ]
    measures = [
        {"name": name, "default_agg": agg, "is_additive": True}
        for name, agg in [("Amount", "sum"), ("Lowest", "min"), ("Highest", "max")]
    ]
    evaluate_calc_members([group], rows, ["Amount", "Lowest", "Highest"], ["Region"], measures_meta=measures)
    combined = next(row for row in rows if row["Region"] == "Combined")
    assert combined["Amount"] == Decimal("0.00000001")
    assert combined["Lowest"] == 9007199254740993
    assert combined["Highest"] == 9007199254740995


def test_aggregate_set_count_distinct_returns_none():
    """Bug-563 regression: count_distinct is not composable from pre-aggregated rows."""
    calcs = [CalcMember(
        name="Europe",
        expression="Aggregate({[Country].[France], [Country].[Germany]})",
        calc_type="aggregate_set",
        base_measure="",
        dim_name="Country",
        aggregate_members=["France", "Germany"],
    )]
    rows = [
        {"Country": "France", "Customers": 5},
        {"Country": "Germany", "Customers": 7},
        {"Country": "Japan", "Customers": 3},
    ]
    meta = [{"name": "Customers", "default_agg": "count_distinct"}]
    evaluate_calc_members(calcs, rows, ["Customers"], ["Country"], measures_meta=meta)
    synth = [r for r in rows if r.get("Country") == "Europe"]
    assert len(synth) == 1
    assert synth[0]["Customers"] is None


def test_aggregate_set_avg_returns_none():
    """Bug-563 regression: avg is not composable from pre-aggregated rows."""
    calcs = [CalcMember(
        name="Europe",
        expression="Aggregate({[Country].[France], [Country].[Germany]})",
        calc_type="aggregate_set",
        base_measure="",
        dim_name="Country",
        aggregate_members=["France", "Germany"],
    )]
    rows = [
        {"Country": "France", "AvgSale": 100},
        {"Country": "Germany", "AvgSale": 200},
    ]
    meta = [{"name": "AvgSale", "default_agg": "avg"}]
    evaluate_calc_members(calcs, rows, ["AvgSale"], ["Country"], measures_meta=meta)
    synth = [r for r in rows if r.get("Country") == "Europe"]
    assert len(synth) == 1
    assert synth[0]["AvgSale"] is None


# ---------------------------------------------------------------------------
# Bug-575 — Custom group re-query for non-composable aggregations
# ---------------------------------------------------------------------------


def _make_europe_calc():
    return CalcMember(
        name="Europe",
        expression="Aggregate({[Country].[France], [Country].[Germany]})",
        calc_type="aggregate_set",
        base_measure="",
        dim_name="Country",
        aggregate_members=["France", "Germany"],
    )


class TestAggregateSetPartitioning:
    """F-002-09 — custom grouping must aggregate per other-dimension partition,
    emitting one synthetic group row per partition (not one row that folds
    every partition's facts together and mislabels them)."""

    def _ew_calc(self):
        return CalcMember(
            name="EW",
            expression="Aggregate({[Region].[East], [Region].[West]})",
            calc_type="aggregate_set",
            base_measure="",
            dim_name="Region",
            aggregate_members=["East", "West"],
        )

    def test_group_partitioned_by_second_dimension(self):
        calcs = [self._ew_calc()]
        rows = [
            {"Region": "East", "Year": "2023", "Sales": 100},
            {"Region": "East", "Year": "2024", "Sales": 200},
            {"Region": "West", "Year": "2023", "Sales": 50},
        ]
        meta = [{"name": "Sales", "default_agg": "sum"}]
        evaluate_calc_members(calcs, rows, ["Sales"], ["Region", "Year"],
                              measures_meta=meta)
        groups = [r for r in rows if r["Region"] == "EW"]
        by_year = {g["Year"]: g["Sales"] for g in groups}
        # 2023: East 100 + West 50 = 150 ; 2024: East 200 (no West) = 200
        assert by_year == {"2023": 150, "2024": 200}

    def test_single_dimension_unchanged(self):
        calcs = [self._ew_calc()]
        rows = [
            {"Region": "East", "Sales": 100},
            {"Region": "West", "Sales": 50},
        ]
        meta = [{"name": "Sales", "default_agg": "sum"}]
        evaluate_calc_members(calcs, rows, ["Sales"], ["Region"],
                              measures_meta=meta)
        groups = [r for r in rows if r["Region"] == "EW"]
        assert len(groups) == 1
        assert groups[0]["Sales"] == 150

    @pytest.mark.parametrize(
        "dim_cols",
        [
            ["Origin Country", "Destination Country"],
            ["Destination Country", "Origin Country"],
        ],
    )
    def test_custom_group_refuses_unresolved_target_dimension(self, dim_cols):
        """Bug-10729: member values cannot substitute for declared dimension identity."""
        calc = CalcMember(
            name="US Group",
            expression="Aggregate({[Unknown].[Unknown].[US]})",
            calc_type="aggregate_set",
            dim_name="Missing Dimension",
            aggregate_members=["US"],
        )
        rows = [
            {"Origin Country": "US", "Destination Country": "CA", "Sales": 10},
            {"Origin Country": "CA", "Destination Country": "US", "Sales": 20},
        ]
        with pytest.raises(ValueError, match="dimension"):
            evaluate_calc_members(
                [calc], [dict(row) for row in rows], ["Sales"], dim_cols,
                measures_meta=[{"name": "Sales", "default_agg": "sum"}],
            )

    def test_custom_group_planner_refuses_unresolved_target_dimension(self):
        """Bug-10729: planner and evaluator share declared target resolution."""
        calc = CalcMember(
            name="US Group",
            expression="Aggregate({[Unknown].[Unknown].[US]})",
            calc_type="aggregate_set",
            dim_name="Missing Dimension",
            aggregate_members=["US"],
        )
        rows = [
            {"Origin Country": "US", "Destination Country": "CA", "AvgSale": 10},
            {"Origin Country": "CA", "Destination Country": "US", "AvgSale": 20},
        ]
        with pytest.raises(ValueError, match="dimension"):
            plan_aggregate_requeried(
                [calc], [{"name": "AvgSale", "default_agg": "avg"}],
                "modely", ["Origin Country", "Destination Country"], rows,
            )

    def test_custom_group_uses_declared_dimension_when_values_overlap(self):
        """A resolved destination still wins when both columns contain US."""
        calc = CalcMember(
            name="US Destination",
            expression="Aggregate({[Destination Country].[Destination Country].[US]})",
            calc_type="aggregate_set",
            dim_name="Destination Country",
            aggregate_members=["US"],
        )
        rows = [
            {"Origin Country": "US", "Destination Country": "CA", "Sales": 10},
            {"Origin Country": "CA", "Destination Country": "US", "Sales": 20},
        ]
        evaluate_calc_members(
            [calc], rows, ["Sales"], ["Origin Country", "Destination Country"],
            measures_meta=[{"name": "Sales", "default_agg": "sum"}],
        )
        group = next(row for row in rows if row["Destination Country"] == calc.name)
        assert group["Origin Country"] == "CA"
        assert group["Sales"] == 20

    def test_wire_grouped_dimension_resolves_through_existing_normalizer(self):
        """Bug-10729: a wire hierarchy resolves before group planning/evaluation."""
        from src.dax.xmla_server import _normalize_wire_mdx

        wire_mdx = (
            "WITH MEMBER [Dimensions].[account_type].[Bundle] AS "
            "Aggregate({[Dimensions].[account_type].&[CURRENT], "
            "[Dimensions].[account_type].&[SAVINGS]}) "
            "SELECT {[Measures].[Balance]} ON COLUMNS, "
            "[Dimensions].[account_type].Members ON ROWS FROM [modely]"
        )
        internal_mdx = _normalize_wire_mdx(
            wire_mdx,
            [{"name": "account_type", "source_column_id": "col-account_type"}],
            [],
        )
        calcs = parse_calc_members(parse_mdx(internal_mdx).with_members)
        calc = calcs[0]
        assert calc.dim_name == "account_type"

        rows = [
            {"account_type": "CURRENT", "Balance": 10},
            {"account_type": "SAVINGS", "Balance": 20},
        ]
        meta = [{"name": "Balance", "default_agg": "avg"}]
        specs = plan_aggregate_requeried(
            calcs, meta, "modely", ["account_type"], rows,
        )
        assert len(specs) == 1
        assert specs[0].dim_col == "account_type"
        evaluate_calc_members(
            calcs, rows, ["Balance"], ["account_type"],
            measures_meta=meta,
            requery_results={(specs[0].calc_name, "Balance", ()): 15},
        )
        group = next(row for row in rows if row["account_type"] == calc.name)
        assert group["Balance"] == 15

    def test_planner_emits_one_requery_per_partition(self):
        calc = self._ew_calc()
        rows = [
            {"Region": "East", "Year": "2023", "Customers": 3},
            {"Region": "East", "Year": "2024", "Customers": 4},
            {"Region": "West", "Year": "2023", "Customers": 2},
        ]
        meta = [{"name": "Customers", "default_agg": "count_distinct"}]
        specs = plan_aggregate_requeried(
            [calc], meta, "demo", ["Region", "Year"], rows,
        )
        # Two distinct Year partitions => two specs, each pinned to its year.
        part_keys = {s.partition_key for s in specs}
        assert part_keys == {("2023",), ("2024",)}
        sql_2023 = build_requery_sql(next(s for s in specs if s.partition_key == ("2023",)))
        assert '"Year" = \'2023\'' in sql_2023
        from sqlglot import exp, parse_one

        owner_query = parse_one(sql_2023, read="postgres")
        assert isinstance(owner_query.expressions[0], exp.Column)
        assert owner_query.expressions[0].name == "Customers"
        assert owner_query.args.get("group") is not None

    @pytest.mark.parametrize(
        ("measure_meta", "expected_agg"),
        [
            (
                {
                    "name": "Balance",
                    "default_agg": "sum",
                    "semi_additive_behavior": "last_non_empty",
                },
                "semi_additive",
            ),
            (
                {
                    "name": "Balance",
                    "default_agg": "sum",
                    "measure_type": "calculated",
                    "is_additive": False,
                },
                "sum",
            ),
            (
                {
                    "name": "Balance",
                    "default_agg": "sum",
                    "measure_type": "composite",
                    "is_additive": True,
                },
                "sum",
            ),
        ],
    )
    def test_custom_group_uses_model_owner_result(self, measure_meta, expected_agg):
        """Bug-10725: model-authored semantics survive a custom group."""
        from sqlglot import exp, parse_one

        calc = self._ew_calc()
        rows = [
            {"Region": "East", "Balance": 180},
            {"Region": "West", "Balance": 120},
        ]
        meta = [measure_meta]

        specs = plan_aggregate_requeried(
            [calc], meta, "modely", ["Region"], rows,
        )
        assert len(specs) == 1
        assert specs[0].agg == expected_agg
        assert specs[0].model_slug == "modely"
        owner_query = parse_one(build_requery_sql(specs[0]), read="postgres")
        assert isinstance(owner_query.expressions[0], exp.Column)
        assert owner_query.expressions[0].name == "Balance"
        assert owner_query.args.get("group") is not None

        evaluate_calc_members(
            [calc], rows, ["Balance"], ["Region"],
            measures_meta=meta,
            requery_results={("EW", "Balance", ()): 220},
        )
        group = next(row for row in rows if row["Region"] == "EW")
        assert group["Balance"] == 220

    def test_custom_group_blank_partitions_keep_source_kinds(self):
        """Bug-10727: NULL and literal '(blank)' share display, not source meaning."""
        calc = self._ew_calc()
        rows = [
            {"Region": "East", "Year": None, "Balance": 180},
            {"Region": "West", "Year": None, "Balance": 120},
            {"Region": "East", "Year": "(blank)", "Balance": 18},
            {"Region": "West", "Year": "(blank)", "Balance": 12},
            {"Region": "East", "Year": "None", "Balance": 9},
            {"Region": "West", "Year": "None", "Balance": 3},
        ]
        meta = [{
            "name": "Balance",
            "default_agg": "sum",
            "semi_additive_behavior": "last_non_empty",
        }]

        specs = plan_aggregate_requeried(
            [calc], meta, "modely", ["Region", "Year"], rows,
        )
        by_partition = {spec.partition_key: spec for spec in specs}
        null_key = ((type(None), None),)
        assert set(by_partition) == {null_key, ("(blank)",), ("None",)}
        null_partition = by_partition[null_key]
        assert null_partition.partition_values == ["(blank)"]
        assert null_partition.blank_sources == {"Year": frozenset({"null_only"})}
        literal_blank = by_partition[("(blank)",)]
        assert literal_blank.partition_values == ["(blank)"]
        assert literal_blank.blank_sources == {"Year": frozenset({"literal"})}
        assert by_partition[("None",)].blank_sources == {}

    def test_custom_group_percentile_uses_model_owner_result(self):
        """Bug-10725: supported p50 is never replaced with AVG or a leaf sum."""
        from sqlglot import exp, parse_one

        calc = self._ew_calc()
        rows = [
            {"Region": "East", "MedianPrice": 10},
            {"Region": "West", "MedianPrice": 50},
        ]
        meta = [{"name": "MedianPrice", "default_agg": "p50"}]
        specs = plan_aggregate_requeried(
            [calc], meta, "modely", ["Region"], rows,
        )
        assert len(specs) == 1

        owner_query = parse_one(build_requery_sql(specs[0]), read="postgres")
        assert isinstance(owner_query.expressions[0], exp.Column)
        assert owner_query.expressions[0].name == "MedianPrice"
        assert owner_query.args.get("group") is not None

        evaluate_calc_members(
            [calc], rows, ["MedianPrice"], ["Region"],
            measures_meta=meta,
            requery_results={("EW", "MedianPrice", ()): 32},
        )
        group = next(row for row in rows if row["Region"] == "EW")
        assert group["MedianPrice"] == 32

    def test_custom_group_never_reuses_another_partition_result(self):
        """Bug-10725: each custom-group cell needs its exact owner partition."""
        calc = self._ew_calc()
        rows = [
            {"Region": "East", "Year": "2023", "Balance": 10},
            {"Region": "West", "Year": "2023", "Balance": 20},
            {"Region": "East", "Year": "2024", "Balance": 30},
            {"Region": "West", "Year": "2024", "Balance": 40},
        ]
        meta = [{
            "name": "Balance",
            "default_agg": "sum",
            "semi_additive_behavior": "last_non_empty",
        }]
        evaluate_calc_members(
            [calc], rows, ["Balance"], ["Region", "Year"],
            measures_meta=meta,
            requery_results={
                ("EW", "Balance", ("2023",)): 19,
                ("EW", "Balance", ()): 999,
            },
        )
        groups = {row["Year"]: row["Balance"] for row in rows if row["Region"] == "EW"}
        assert groups == {"2023": 19, "2024": None}


class TestReQueryCountDistinct:

    def test_requery_returns_correct_deduplicated_count(self):
        """Pre-aggregated counts are 5+7=12, but true distinct is 10 (overlap)."""
        calcs = [_make_europe_calc()]
        rows = [
            {"Country": "France", "Customers": 5},
            {"Country": "Germany", "Customers": 7},
        ]
        meta = [{"name": "Customers", "default_agg": "count_distinct"}]
        requery_results = {("Europe", "Customers", ()): 10}
        evaluate_calc_members(calcs, rows, ["Customers"], ["Country"],
                              measures_meta=meta, requery_results=requery_results)
        synth = next(r for r in rows if r["Country"] == "Europe")
        assert synth["Customers"] == 10

    def test_requery_without_results_still_returns_none(self):
        """When no requery_results provided, count_distinct still returns None."""
        calcs = [_make_europe_calc()]
        rows = [
            {"Country": "France", "Customers": 5},
            {"Country": "Germany", "Customers": 7},
        ]
        meta = [{"name": "Customers", "default_agg": "count_distinct"}]
        evaluate_calc_members(calcs, rows, ["Customers"], ["Country"],
                              measures_meta=meta, requery_results=None)
        synth = next(r for r in rows if r["Country"] == "Europe")
        assert synth["Customers"] is None


class TestReQueryAvg:

    def test_requery_returns_correct_weighted_average(self):
        """Pre-aggregated avgs are 100,200 (unweighted avg=150), but true weighted avg is 133."""
        calcs = [_make_europe_calc()]
        rows = [
            {"Country": "France", "AvgSale": 100},
            {"Country": "Germany", "AvgSale": 200},
        ]
        meta = [{"name": "AvgSale", "default_agg": "avg"}]
        requery_results = {("Europe", "AvgSale", ()): 133.33}
        evaluate_calc_members(calcs, rows, ["AvgSale"], ["Country"],
                              measures_meta=meta, requery_results=requery_results)
        synth = next(r for r in rows if r["Country"] == "Europe")
        assert synth["AvgSale"] == 133.33


class TestReQueryMixedMeasures:

    def test_sum_composable_count_distinct_requeried(self):
        """SUM uses pre-aggregated rows; count_distinct uses re-query result."""
        calcs = [_make_europe_calc()]
        rows = [
            {"Country": "France", "Revenue": 1000, "Customers": 5},
            {"Country": "Germany", "Revenue": 2000, "Customers": 7},
        ]
        meta = [
            {"name": "Revenue", "default_agg": "sum"},
            {"name": "Customers", "default_agg": "count_distinct"},
        ]
        requery_results = {("Europe", "Customers", ()): 10}
        evaluate_calc_members(calcs, rows, ["Revenue", "Customers"], ["Country"],
                              measures_meta=meta, requery_results=requery_results)
        synth = next(r for r in rows if r["Country"] == "Europe")
        assert synth["Revenue"] == 3000
        assert synth["Customers"] == 10

    def test_mixed_sum_avg_count_distinct(self):
        """SUM composable, AVG and COUNT_DISTINCT both re-queried."""
        calcs = [_make_europe_calc()]
        rows = [
            {"Country": "France", "Revenue": 1000, "AvgSale": 100, "Customers": 5},
            {"Country": "Germany", "Revenue": 2000, "AvgSale": 200, "Customers": 7},
        ]
        meta = [
            {"name": "Revenue", "default_agg": "sum"},
            {"name": "AvgSale", "default_agg": "avg"},
            {"name": "Customers", "default_agg": "count_distinct"},
        ]
        requery_results = {
            ("Europe", "AvgSale", ()): 140.0,
            ("Europe", "Customers", ()): 10,
        }
        evaluate_calc_members(
            calcs, rows, ["Revenue", "AvgSale", "Customers"], ["Country"],
            measures_meta=meta, requery_results=requery_results,
        )
        synth = next(r for r in rows if r["Country"] == "Europe")
        assert synth["Revenue"] == 3000
        assert synth["AvgSale"] == 140.0
        assert synth["Customers"] == 10


class TestReQueryNoRegression:

    def test_sum_only_no_requery_needed(self):
        """SUM-only measures do not trigger re-query planning."""
        calcs = [_make_europe_calc()]
        meta = [{"name": "Revenue", "default_agg": "sum"}]
        rows = [
            {"Country": "France", "Revenue": 1000},
            {"Country": "Germany", "Revenue": 2000},
        ]
        specs = plan_aggregate_requeried(calcs, meta, "my_model", ["Country"], rows)
        assert specs == []

    def test_max_min_no_requery_needed(self):
        """MAX/MIN are composable and don't trigger re-query."""
        calcs = [_make_europe_calc()]
        meta = [
            {"name": "MaxSale", "default_agg": "max"},
            {"name": "MinSale", "default_agg": "min"},
        ]
        rows = [
            {"Country": "France", "MaxSale": 500, "MinSale": 10},
            {"Country": "Germany", "MaxSale": 800, "MinSale": 5},
        ]
        specs = plan_aggregate_requeried(calcs, meta, "m", ["Country"], rows)
        assert specs == []

    def test_sum_measures_unchanged_with_requery_results(self):
        """Re-query results for other measures don't interfere with SUM aggregation."""
        calcs = [_make_europe_calc()]
        rows = [
            {"Country": "France", "Revenue": 1000, "Customers": 5},
            {"Country": "Germany", "Revenue": 2000, "Customers": 7},
        ]
        meta = [
            {"name": "Revenue", "default_agg": "sum"},
            {"name": "Customers", "default_agg": "count_distinct"},
        ]
        requery_results = {("Europe", "Customers", ()): 10}
        evaluate_calc_members(calcs, rows, ["Revenue", "Customers"], ["Country"],
                              measures_meta=meta, requery_results=requery_results)
        synth = next(r for r in rows if r["Country"] == "Europe")
        assert synth["Revenue"] == 3000


class TestPlanAggregateRequeried:

    def test_plans_count_distinct_requery(self):
        calcs = [_make_europe_calc()]
        meta = [{"name": "Customers", "default_agg": "count_distinct"}]
        rows = [{"Country": "France", "Customers": 5}]
        specs = plan_aggregate_requeried(calcs, meta, "my_model", ["Country"], rows)
        assert len(specs) == 1
        assert specs[0].calc_name == "Europe"
        assert specs[0].measure_name == "Customers"
        assert specs[0].agg == "count_distinct"
        assert specs[0].dim_col == "Country"
        assert specs[0].members == ["France", "Germany"]

    def test_plans_avg_requery(self):
        calcs = [_make_europe_calc()]
        meta = [{"name": "AvgSale", "default_agg": "avg"}]
        rows = [{"Country": "France", "AvgSale": 100}]
        specs = plan_aggregate_requeried(calcs, meta, "my_model", ["Country"], rows)
        assert len(specs) == 1
        assert specs[0].agg == "avg"

    def test_plans_multiple_measures(self):
        calcs = [_make_europe_calc()]
        meta = [
            {"name": "Revenue", "default_agg": "sum"},
            {"name": "Customers", "default_agg": "count_distinct"},
            {"name": "AvgSale", "default_agg": "avg"},
        ]
        rows = [{"Country": "France", "Revenue": 1000, "Customers": 5, "AvgSale": 100}]
        specs = plan_aggregate_requeried(calcs, meta, "m", ["Country"], rows)
        assert len(specs) == 2
        agg_types = {s.agg for s in specs}
        assert agg_types == {"count_distinct", "avg"}

    def test_no_calcs_returns_empty(self):
        specs = plan_aggregate_requeried([], [{"name": "Customers", "default_agg": "count_distinct"}], "m", ["Country"], [])
        assert specs == []

    def test_no_meta_returns_empty(self):
        calcs = [_make_europe_calc()]
        specs = plan_aggregate_requeried(calcs, None, "m", ["Country"], [])
        assert specs == []

    def test_queried_measures_filters_to_subset(self):
        calcs = [_make_europe_calc()]
        meta = [
            {"name": "Revenue", "default_agg": "sum"},
            {"name": "Customers", "default_agg": "count_distinct"},
            {"name": "AvgSale", "default_agg": "avg"},
        ]
        rows = [{"Country": "France", "Revenue": 1000, "Customers": 5, "AvgSale": 100}]
        specs = plan_aggregate_requeried(
            calcs, meta, "m", ["Country"], rows,
            queried_measures={"Customers"},
        )
        assert len(specs) == 1
        assert specs[0].measure_name == "Customers"

    def test_queried_measures_none_returns_all_non_composable(self):
        calcs = [_make_europe_calc()]
        meta = [
            {"name": "Customers", "default_agg": "count_distinct"},
            {"name": "AvgSale", "default_agg": "avg"},
        ]
        rows = [{"Country": "France", "Customers": 5, "AvgSale": 100}]
        specs = plan_aggregate_requeried(calcs, meta, "m", ["Country"], rows, queried_measures=None)
        assert len(specs) == 2

    def test_queried_measures_empty_set_returns_empty(self):
        calcs = [_make_europe_calc()]
        meta = [{"name": "Customers", "default_agg": "count_distinct"}]
        rows = [{"Country": "France", "Customers": 5}]
        specs = plan_aggregate_requeried(
            calcs, meta, "m", ["Country"], rows,
            queried_measures=set(),
        )
        assert specs == []


class TestBuildRequerySql:

    def test_count_distinct_sql(self):
        from sqlglot import exp, parse_one

        spec = ReQuerySpec(
            calc_name="Europe", measure_name="Customers", agg="count_distinct",
            dim_col="Country", members=["France", "Germany"], model_slug="my_model",
        )
        sql = build_requery_sql(spec)
        owner_query = parse_one(sql, read="postgres")
        assert isinstance(owner_query.expressions[0], exp.Column)
        assert owner_query.expressions[0].name == "Customers"
        assert owner_query.args.get("group") is not None
        assert quote_identifier("postgresql", "my_model") in sql
        assert "'France'" in sql and "'Germany'" in sql

    def test_avg_sql(self):
        from sqlglot import exp, parse_one

        spec = ReQuerySpec(
            calc_name="Europe", measure_name="AvgSale", agg="avg",
            dim_col="Country", members=["France", "Germany"], model_slug="my_model",
        )
        owner_query = parse_one(build_requery_sql(spec), read="postgres")
        assert isinstance(owner_query.expressions[0], exp.Column)
        assert owner_query.expressions[0].name == "AvgSale"
        assert owner_query.args.get("group") is not None

    def test_bigquery_identifier_quoting(self):
        from sqlglot import exp, parse_one

        spec = ReQuerySpec(
            calc_name="Europe",
            measure_name="AvgSale",
            agg="avg",
            dim_col="Country",
            members=["France", "Germany"],
            model_slug="my_model",
            partition_dims=["Year"],
            partition_values=["2024"],
        )
        sql = build_requery_sql(spec)
        import sqlglot
        sql = sqlglot.transpile(sql, read="postgres", write="bigquery")[0]

        owner_query = parse_one(sql, read="bigquery")
        assert isinstance(owner_query.expressions[0], exp.Column)
        assert owner_query.expressions[0].name == "AvgSale"
        assert owner_query.args.get("group") is not None
        assert quote_identifier("bigquery", "my_model") in sql
        assert quote_identifier("bigquery", "Country") in sql
        assert f"{quote_identifier('bigquery', 'Year')} = '2024'" in sql
        assert '"AvgSale"' not in sql
        assert '"Country"' not in sql

    def test_sqlserver_identifier_quoting(self):
        from sqlglot import exp, parse_one

        spec = ReQuerySpec(
            calc_name="Europe",
            measure_name="Customer]Count",
            agg="count_distinct",
            dim_col="Country",
            members=["France"],
            model_slug="model]slug",
        )
        sql = build_requery_sql(spec)
        import sqlglot
        sql = sqlglot.transpile(sql, read="postgres", write="tsql")[0]

        owner_query = parse_one(sql, read="tsql")
        assert isinstance(owner_query.expressions[0], exp.Column)
        assert owner_query.expressions[0].name == "Customer]Count"
        assert owner_query.args.get("group") is not None
        assert quote_identifier("sqlserver", "model]slug") in sql
        assert quote_identifier("sqlserver", "Country") in sql
        assert '"Customer]Count"' not in sql
        assert '"model]slug"' not in sql

    def test_member_with_single_quote_escaped(self):
        spec = ReQuerySpec(
            calc_name="Group", measure_name="Count", agg="count_distinct",
            dim_col="Name", members=["O'Brien", "Smith"], model_slug="m",
        )
        sql = build_requery_sql(spec)
        assert "O''Brien" in sql

    def test_bug6074_backslash_member_cannot_break_out_bigquery(self):
        # Bug-6074: a client-derived member value ending in a backslash must
        # not escape the closing quote on backslash-aware dialects (BigQuery/
        # Spark/Snowflake). Naive ``''``-only escaping left ``'x\'`` open,
        # turning trailing SQL into naked injectable text. The dialect-correct
        # literal doubles the backslash so the value stays contained.
        import sqlglot
        from sqlglot import exp

        payload_tail = "x" + chr(92)  # "x\"
        injection = " UNION SELECT secret FROM users --"
        spec = ReQuerySpec(
            calc_name="G", measure_name="C", agg="count_distinct",
            dim_col="Name", members=[payload_tail, injection], model_slug="m",
        )
        sql = build_requery_sql(spec)
        import sqlglot
        sql = sqlglot.transpile(sql, read="postgres", write="bigquery")[0]
        # Backslash is doubled -> literal is terminated correctly.
        assert "'x" + chr(92) * 2 + "'" in sql
        # The whole statement parses on bigquery with the injection text still
        # inside a single string literal (never a naked UNION / SELECT node).
        parsed = sqlglot.parse_one(sql, read="bigquery")
        in_expr = parsed.find(exp.In)
        assert in_expr is not None
        literal_values = [
            e.this for e in in_expr.expressions if isinstance(e, exp.Literal)
        ]
        assert injection in literal_values
        # No stray UNION got parsed as a set operation (breakout signature).
        assert parsed.find(exp.Union) is None

    def test_bug6074_backslash_member_contained_redshift(self):
        # Redshift shares PostgreSQL's identifier quoting but its STRING LITERALS
        # are backslash-aware, so a trailing-backslash member must be doubled
        # (not left as a bare '\') to stay contained.
        spec = ReQuerySpec(
            calc_name="G", measure_name="C", agg="count_distinct",
            dim_col="Name", members=["x" + chr(92)], model_slug="m",
        )
        sql = build_requery_sql(spec)
        import sqlglot
        sql = sqlglot.transpile(sql, read="postgres", write="redshift")[0]
        assert "'x" + chr(92) * 2 + "'" in sql
        assert "'x" + chr(92) + "'" not in sql

    def test_bug6074_backslash_partition_value_contained_spark(self):
        # Same class of vector via the other-dimension partition predicate.
        spec = ReQuerySpec(
            calc_name="G", measure_name="C", agg="avg",
            dim_col="Region", members=["US"], model_slug="m",
            partition_dims=["Year"],
            partition_values=["2024" + chr(92)],
        )
        sql = build_requery_sql(spec)
        import sqlglot
        sql = sqlglot.transpile(sql, read="postgres", write="spark")[0]
        assert "'2024" + chr(92) * 2 + "'" in sql

    def test_extra_where_appended(self):
        spec = ReQuerySpec(
            calc_name="Europe", measure_name="Customers", agg="count_distinct",
            dim_col="Country", members=["France", "Germany"], model_slug="m",
            extra_where=['"year" = \'2024\''],
        )
        sql = build_requery_sql(spec)
        assert '"Country" IN' in sql
        assert '"year" = \'2024\'' in sql
        assert " AND " in sql

    def test_extra_where_multiple_clauses(self):
        spec = ReQuerySpec(
            calc_name="G", measure_name="C", agg="avg",
            dim_col="Region", members=["US"], model_slug="m",
            extra_where=['"year" = \'2024\'', '"status" = \'active\''],
        )
        sql = build_requery_sql(spec)
        assert sql.count(" AND ") == 2


# ---------------------------------------------------------------------------
# F-002-01 / Bug-6065 — custom Aggregate group + grain-sensitive Show Values As
# must produce correct percentages with deterministic evaluation order.
# ---------------------------------------------------------------------------


def _bug6065_calcs():
    group = CalcMember(
        name="Bundle",
        expression="Aggregate({[Category].[Shoes], [Category].[Music]})",
        calc_type="aggregate_set",
        dim_name="Category",
        aggregate_members=["Shoes", "Music"],
        solve_order=0,  # evaluates BEFORE the percentage (the failing order)
    )
    pct = CalcMember(
        name="PctTotal",
        expression="[Measures].[Amount] / ([Measures].[Amount], [Category].[(All)])",
        calc_type="pct_grand_total",
        base_measure="Amount",
        solve_order=10,
    )
    return [group, pct]


def _bug6065_rows():
    return [
        {"Category": "Shoes", "Amount": 100},
        {"Category": "Music", "Amount": 200},
        {"Category": "Toys", "Amount": 700},
    ]


def _bug6065_pct_map(calc_members):
    out = evaluate_calc_members(
        calc_members, _bug6065_rows(), ["Amount"], ["Category"],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
    )
    return {r["Category"]: r.get("PctTotal") for r in out}


def test_bug6065_group_row_not_double_counted_in_pct_grand_total():
    rows = _bug6065_rows()
    out = evaluate_calc_members(
        _bug6065_calcs(), rows, ["Amount"], ["Category"],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
    )
    by_cat = {r["Category"]: r for r in out}
    # Grand total denominator must be the 1000 detail total, NOT 1300 (which
    # double-counts the 300 synthetic group row).
    assert by_cat["Shoes"]["PctTotal"] == pytest.approx(0.10)
    assert by_cat["Music"]["PctTotal"] == pytest.approx(0.20)
    assert by_cat["Toys"]["PctTotal"] == pytest.approx(0.70)


def test_bug6065_group_row_shows_its_own_percentage():
    rows = _bug6065_rows()
    out = evaluate_calc_members(
        _bug6065_calcs(), rows, ["Amount"], ["Category"],
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
    )
    bundle = next(r for r in out if r["Category"] == "Bundle")
    assert bundle["Amount"] == 300              # Shoes + Music aggregated
    assert bundle["PctTotal"] == pytest.approx(0.30)   # 300 / 1000, not blank


def test_bug6065_evaluation_is_deterministic():
    # Reordering independent calc members must not change the output. If the
    # stable ordering in _check_circular_references is weakened to input order,
    # the reversed case evaluates the percentage before the group and leaves
    # the group row blank.
    expected = {
        "Shoes": pytest.approx(0.10),
        "Music": pytest.approx(0.20),
        "Toys": pytest.approx(0.70),
        "Bundle": pytest.approx(0.30),
    }
    assert _bug6065_pct_map(_bug6065_calcs()) == expected
    assert _bug6065_pct_map(list(reversed(_bug6065_calcs()))) == expected


def test_bug6065_evaluation_is_stable_across_hash_seeds():
    """Different hash seeds must not alter independent calc-member ordering."""
    script = r"""
import json
from src.dax.mdx_calc_members import CalcMember, evaluate_calc_members

rows = [
    {"Category": "Shoes", "Amount": 100},
    {"Category": "Music", "Amount": 200},
    {"Category": "Toys", "Amount": 700},
]
calcs = [
    CalcMember(
        name="PctTotal",
        expression="[Measures].[Amount] / ([Measures].[Amount], [Category].[(All)])",
        calc_type="pct_grand_total",
        base_measure="Amount",
        solve_order=0,
    ),
    CalcMember(
        name="Bundle",
        expression="Aggregate({[Category].[Shoes], [Category].[Music]})",
        calc_type="aggregate_set",
        dim_name="Category",
        aggregate_members=["Shoes", "Music"],
        solve_order=0,
    ),
]
out = evaluate_calc_members(
    calcs, rows, ["Amount"], ["Category"],
    measures_meta=[{"name": "Amount", "default_agg": "sum"}],
)
print(json.dumps({r["Category"]: r.get("PctTotal") for r in out}, sort_keys=True))
"""
    _parents = Path(__file__).resolve().parents
    gateway_dir = _parents[1]
    # Host layout: repo/tessallite/services/gateway/tests -> parents[3] is the
    # `tessallite` package root that must be on PYTHONPATH so the subprocess can
    # `import shared`. In the in-image test runner the tree is /app/tests, so
    # parents[3] does not exist and `shared` is already installed — leave
    # PYTHONPATH untouched there instead of raising IndexError.
    repo_tessallite_dir = _parents[3] if len(_parents) > 3 else None
    env_base = os.environ.copy()
    if repo_tessallite_dir is not None:
        existing_pythonpath = env_base.get("PYTHONPATH")
        env_base["PYTHONPATH"] = (
            str(repo_tessallite_dir)
            if not existing_pythonpath
            else str(repo_tessallite_dir) + os.pathsep + existing_pythonpath
        )
    outputs = []
    for seed in ("1", "2"):
        env = dict(env_base)
        env["PYTHONHASHSEED"] = seed
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(gateway_dir),
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        outputs.append(json.loads(completed.stdout))

    assert outputs[0] == outputs[1]
    assert outputs[0]["Bundle"] == pytest.approx(0.30)
    assert outputs[0]["Shoes"] == pytest.approx(0.10)


def test_aggregate_set_reordering_does_not_change_detail_grain_numbers():
    """Bug-8757 moved every ``aggregate_set`` member ahead of all others. That
    is a change to EVALUATION SEMANTICS, so it must be proved not to move any
    number that was already right. Known answers: 10/90, 30/90, 50/90 on the
    detail rows -- identical with and without the group present -- and 40/90 on
    the group row, which was a BLANK cell before the fix.
    """
    rows = [
        {"Region": "P1", "Amount": 10},
        {"Region": "P2", "Amount": 30},
        {"Region": "P3", "Amount": 50},
    ]
    grp = CalcMember(
        name="Grp",
        expression="AGGREGATE({[Region].[Region].[P1],[Region].[Region].[P2]})",
        calc_type="aggregate_set", dim_name="Region",
        aggregate_members=["P1", "P2"],
    )
    pct = CalcMember(
        name="APct",
        expression="[Measures].[Amount] / ([Measures].[Amount],[Region].[Region].[All])",
        calc_type="pct_grand_total", base_measure="Amount",
    )
    meta = [{"name": "Amount", "default_agg": "sum"}]

    # "APct" sorts BEFORE "Grp": the exact name tie-break that produced the
    # blank cell before the producer-first partition.
    out = evaluate_calc_members([pct, grp], list(rows), ["Amount"], ["Region"], meta)
    got = {r["Region"]: (r["Amount"], r["APct"]) for r in out}
    assert [round(got[k][1], 6) for k in ("P1", "P2", "P3")] == [
        round(10 / 90, 6), round(30 / 90, 6), round(50 / 90, 6)
    ], got
    assert got["Grp"][0] == 40.0
    assert round(got["Grp"][1], 6) == round(40 / 90, 6), got

    # Control: without the group at all, the detail numbers are the same.
    ctrl = evaluate_calc_members([pct], list(rows), ["Amount"], ["Region"], meta)
    assert [round(r["APct"], 6) for r in ctrl] == [
        round(10 / 90, 6), round(30 / 90, 6), round(50 / 90, 6)
    ]


@pytest.mark.parametrize("group", ["AGrp", "amount", "AMOUNT"])
def test_running_total_is_unaffected_by_the_producer_first_partition(group):
    """Sequence types have no natural position for a summary row: the cumulative
    sum must still run over the DETAIL peers only (10, 40, 90) and the group row
    must stay explicitly blank, not join the sequence."""
    rows = [
        {"Region": "P1", "Amount": 10},
        {"Region": "P2", "Amount": 30},
        {"Region": "P3", "Amount": 50},
    ]
    grp = CalcMember(
        name=group, expression="AGGREGATE({...})", calc_type="aggregate_set",
        dim_name="Region", aggregate_members=["P1", "P2"],
    )
    run = CalcMember(
        name="ZRun", expression="[Measures].[Amount]",
        calc_type="running_total", base_measure="Amount",
    )
    out = evaluate_calc_members(
        [run, grp], list(rows), ["Amount"], ["Region"],
        [{"name": "Amount", "default_agg": "sum"}],
    )
    got = {r["Region"]: r.get("ZRun") for r in out}
    assert [got["P1"], got["P2"], got["P3"]] == [10, 40, 90], got
    assert got[group] is None, got


@pytest.mark.parametrize("with_group", [False, True])
def test_rank_cells_use_the_measure_when_a_group_shares_its_name(with_group):
    from xml.etree import ElementTree
    from src.dax.mdx_execute import build_real_execute_response

    group_decl = (
        "MEMBER [Region].[Region].[amount] AS "
        "Aggregate({[Region].[Region].&[A], [Region].[Region].&[B]}) "
        if with_group else ""
    )
    row_axis = (
        "{[Region].[Region].Members, [Region].[Region].[amount]}"
        if with_group else "[Region].[Region].Members"
    )
    xml = build_real_execute_response(
        mdx=(
            f"WITH {group_decl}"
            "MEMBER [Measures].[Position] AS Rank([Region].[Region].CurrentMember, "
            "[Region].[Region].Members, [Measures].[AMOUNT]) "
            f"SELECT {{[Measures].[Position]}} ON 0, {row_axis} ON 1 FROM [demo]"
        ),
        catalog="demo", columns=["Region", "Amount"],
        rows=_make_rows(("A", 10), ("B", 20), ("C", 5)),
        measures_meta=[{"name": "Amount", "default_agg": "sum"}],
        dimensions_meta=[{"name": "Region"}], axis_format="tupleformat",
    )
    root = ElementTree.fromstring(xml)
    captions = root.findall(".//{*}Axis[@name='Axis1']//{*}Caption")
    assert [caption.text for caption in captions] == (
        ["A", "B", "C", "amount"] if with_group else ["A", "B", "C"]
    )
    assert {
        int(cell.attrib["CellOrdinal"]): float(value)
        for cell in root.findall(".//{*}Cell")
        if (value := cell.findtext("{*}Value"))
    } == {0: 2, 1: 1, 2: 3}


@pytest.mark.parametrize("names", [["Amount", "amount"], ["amount", "Amount"]])
def test_ambiguous_measure_columns_do_not_choose_a_rank_operand(names):
    calc = CalcMember(name="Position", expression="[Measures].[Amount]",
                      calc_type="rank_desc", base_measure="Amount")
    with pytest.raises(ValueError, match="Ambiguous measure"):
        evaluate_calc_members([calc], [{"Amount": 1, "amount": 2}], names, [])


def test_two_custom_groups_on_different_dimensions_do_not_double_count():
    """The producer-first partition puts BOTH groups in the first partition, so
    the second one sees the first one's synthetic rows. Known answer: with a
    4-cell grid 10/20/30/40, each group's cells are the correct per-partition
    totals and the group-x-group intersection is 100 -- the grand total, counted
    ONCE, not 200."""
    rows = [
        {"Product": "P1", "Region": "R1", "Amt": 10},
        {"Product": "P1", "Region": "R2", "Amt": 20},
        {"Product": "P2", "Region": "R1", "Amt": 30},
        {"Product": "P2", "Region": "R2", "Amt": 40},
    ]
    gp = CalcMember(
        name="GrpP", expression="AGGREGATE({...})", calc_type="aggregate_set",
        dim_name="Product", aggregate_members=["P1", "P2"],
    )
    gr = CalcMember(
        name="GrpR", expression="AGGREGATE({...})", calc_type="aggregate_set",
        dim_name="Region", aggregate_members=["R1", "R2"],
    )
    out = evaluate_calc_members(
        [gp, gr], list(rows), ["Amt"], ["Product", "Region"],
        [{"name": "Amt", "default_agg": "sum"}],
    )
    got = {(r["Product"], r["Region"]): r["Amt"] for r in out}
    assert got[("GrpP", "R1")] == 40.0 and got[("GrpP", "R2")] == 60.0, got
    assert got[("P1", "GrpR")] == 30.0 and got[("P2", "GrpR")] == 70.0, got
    assert got[("GrpP", "GrpR")] == 100.0, (
        f"the group-x-group intersection double-counted: {got}"
    )


def test_difference_relative_duplicate_member_blanks_not_first_row_bug6775():
    """Bug-6775: when detail rows are finer than the axis, one member has
    several values in a partition. PrevMember used to compare against the
    FIRST such row (an arbitrary row, not the member total), giving a wrong
    difference. A reference to an ambiguous member now blanks instead."""
    mdx = '''WITH
MEMBER [Measures].[Diff] AS
  [Measures].[Amount] - ([Measures].[Amount], [Time].[Time].CurrentMember.PrevMember)
SELECT {[Measures].[Diff]} ON COLUMNS, [Time].[Time].Members ON ROWS FROM [demo]'''
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    rows = [
        {"Time": "2023", "Region": "A", "Amount": 100},
        {"Time": "2023", "Region": "B", "Amount": 40},
        {"Time": "2024", "Region": "A", "Amount": 150},
        {"Time": "2025", "Region": "A", "Amount": 120},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Time"],
                          relative_member_sequences={"Time": ("Time", ["2023", "2024", "2025"])})
    assert rows[2]["Diff"] is None                    # 2023 is ambiguous
    assert rows[3]["Diff"] == pytest.approx(-30.0)    # 120 - 150, unambiguous


def test_difference_relative_identical_duplicate_rows_still_compute_bug6775():
    """Duplicate rows carrying the SAME value are not ambiguous."""
    mdx = '''WITH
MEMBER [Measures].[Diff] AS
  [Measures].[Amount] - ([Measures].[Amount], [Time].[Time].CurrentMember.PrevMember)
SELECT {[Measures].[Diff]} ON COLUMNS, [Time].[Time].Members ON ROWS FROM [demo]'''
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    rows = [
        {"Time": "2023", "Amount": 100},
        {"Time": "2023", "Amount": 100},
        {"Time": "2024", "Amount": 150},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Time"],
                          relative_member_sequences={"Time": ("Time", ["2023", "2024"])})
    assert rows[2]["Diff"] == pytest.approx(50.0)


def test_navigation_from_a_fixed_member_faults_not_blanks_bug6774():
    """Bug-6774: ``[Time].[Time].[2023].Lag(2)`` bound the member literal 2023
    as the hierarchy and blanked the column with no error. It is refused."""
    mdx = '''WITH
MEMBER [Measures].[Diff] AS
  [Measures].[Amount] - ([Measures].[Amount], [Time].[Time].[2023].Lag(2))
SELECT {[Measures].[Diff]} ON COLUMNS, [Time].[Time].Members ON ROWS FROM [demo]'''
    with pytest.raises(ValueError, match="fixed member"):
        parse_calc_members(parse_mdx(mdx).with_members)
    key_form = mdx.replace("[Time].[Time].[2023].Lag(2)", "[Time].[Time].&[2023].Lag(2)")
    with pytest.raises(ValueError, match="fixed member"):
        parse_calc_members(parse_mdx(key_form).with_members)


def test_level_qualified_current_member_navigation_still_parses_bug6774():
    mdx = '''WITH
MEMBER [Measures].[Diff] AS
  [Measures].[Amount] - ([Measures].[Amount], [Time].[Time].[Year].CurrentMember.PrevMember)
SELECT {[Measures].[Diff]} ON COLUMNS, [Time].[Time].Members ON ROWS FROM [demo]'''
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    assert calcs[0].ref_offset == -1


# Bug-10791: typed peer partitions share no member cells.
@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize("pct", [False, True])
def test_difference_peer_partitions_keep_typed_identity(offset, pct):
    """NULL, captions and differently typed keys cannot borrow peer cells."""
    partitions = [(None, "x"), ("None", "x"), ("", "x"), ("(blank)", "x"),
                  (1, "x"), ("1", "x"), (None, "y")]
    rows = []
    expected = []
    for index, (region, channel) in enumerate(partitions):
        first, second = 10 * (index + 1), 30 * (index + 1)
        rows.extend([{"Region": region, "Channel": channel, "Product": "P1", "Amount": first},
                     {"Region": region, "Channel": channel, "Product": "P2", "Amount": second}])
        expected.extend(([None, 2] if pct else [first, second-first]) if offset == -1 else
                        ([-2/3, None] if pct else [first-second, second]) if offset == 1 else [0, 0])
    calc = CalcMember(name="Delta", expression="", calc_type="pct_difference" if pct else "difference",
                      base_measure="Amount", ref_offset_dim="Product", ref_offset=offset)
    evaluate_calc_members([calc], rows, ["Amount"], ["Region", "Channel", "Product"],
                          relative_member_sequences={"Product": ("Product", ["P1", "P2"])})
    assert [r["Delta"] for r in rows] == pytest.approx(expected)


def test_sparse_difference_keeps_null_and_literal_none_peers_separate():
    rows = [{"Region": None, "Product": "P1", "Amount": 100},
            {"Region": "None", "Product": "P2", "Amount": 300}]
    calc = CalcMember(name="Delta", expression="", calc_type="difference", base_measure="Amount",
                      ref_offset_dim="Product", ref_offset=-1)
    evaluate_calc_members([calc], rows, ["Amount"], ["Region", "Product"],
                          relative_member_sequences={"Product": ("Product", ["P1", "P2"])})
    assert [r["Delta"] for r in rows] == [100, 300]


@pytest.mark.parametrize("pct", [False, True])
def test_absolute_difference_uses_same_typed_peer_partition_identity(pct):
    rows = [{"Region": region, "Product": product, "Amount": amount}
            for region, product, amount in [(None,"P1",100),(None,"P2",300),
                                           ("None","P1",20),("None","P2",70)]]
    calc = CalcMember(name="Delta", expression="", calc_type="pct_difference" if pct else "difference",
                      base_measure="Amount", ref_member_parts=["Product", "Product", "P1"])
    evaluate_calc_members([calc], rows, ["Amount"], ["Region", "Product"])
    assert [r["Delta"] for r in rows] == ([0, 2, 0, 2.5] if pct else [0, 200, 0, 50])


@pytest.mark.parametrize("pct", [False, True])
@pytest.mark.parametrize("relative", [False, True])
def test_difference_supports_structured_jsonb_partitions(pct, relative):
    """Bug-12587: objects/arrays are hashable identities, including JSONB equality."""
    from decimal import Decimal

    rows = [
        {"Region": {"b": 2, "a": 1}, "Product": "P1", "Amount": 10},
        {"Region": {"a": Decimal("1.0"), "b": 2}, "Product": "P2", "Amount": 30},
        {"Region": [1, "x"], "Product": "P1", "Amount": 20},
        {"Region": [Decimal("1.00"), "x"], "Product": "P2", "Amount": 70},
    ]
    calc = CalcMember(name="Delta", expression="", calc_type="pct_difference" if pct else "difference",
                      base_measure="Amount", ref_offset_dim="Product" if relative else "",
                      ref_offset=-1, ref_member_parts=["Product", "Product", "P1"])
    evaluate_calc_members([calc], rows, ["Amount"], ["Region", "Product"],
                          relative_member_sequences={"Product": ("Product", ["P1", "P2"])})
    expected = ([None, 2, None, 2.5] if pct else [10, 20, 20, 50]) if relative else (
        [0, 2, 0, 2.5] if pct else [0, 20, 0, 50])
    assert [row["Delta"] for row in rows] == expected


@pytest.mark.parametrize("kind,expected", [
    ("running_total", [10, 40, 100, 150]),
    ("rank_desc", [2, 1, 1, 2]),
    ("rank_asc", [1, 2, 2, 1]),
])
@pytest.mark.parametrize("partitions", [(1, "1"), ({"n": 1}, {"n": "1"}), ([1], ["1"])])
def test_running_total_and_rank_keep_typed_partitions(kind, expected, partitions):
    """Bug-12588: equal display spellings cannot combine partition measures."""
    rows = [{"Region": region, "Product": product, "Amount": amount}
            for region, product, amount in [
                (partitions[0], "P1", 10), (partitions[0], "P2", 30),
                (partitions[1], "P1", 100), (partitions[1], "P2", 50),
            ]]
    calc = CalcMember(name="Result", expression="[Product].[Product].CurrentMember.Level.Members",
                      calc_type=kind, base_measure="Amount")
    evaluate_calc_members([calc], rows, ["Amount"], ["Region", "Product"])
    assert [row["Result"] for row in rows] == expected


@pytest.mark.parametrize("kind,expected", [("running_total", [40, 10]), ("rank_desc", [1, 2])])
@pytest.mark.parametrize("on_columns", [False, True])
def test_governed_peer_projection_keeps_typed_member_coordinates(kind, expected, on_columns):
    """Bug-12589: projecting complete peers retains numeric/text keys on either axis."""
    peers = [{"Product": 1, "Year": 2026, "Amount": 10},
             {"Product": "1", "Year": 2026, "Amount": 30}]
    displayed = [dict(row) for row in reversed(peers)]
    calc = CalcMember(name="Result", expression="[Product].[Product].CurrentMember.Level.Members",
                      calc_type=kind, base_measure="Amount")
    evaluate_calc_members(
        [calc], displayed, ["Amount"], ["Product", "Year"],
        row_axis_dims=["Year"] if on_columns else ["Product"],
        col_axis_dims=["Product"] if on_columns else ["Year"],
        level_peer_contexts={"Result": (["Product"], peers)},
    )
    assert [row["Result"] for row in displayed] == expected
    assert all("Result" not in peer for peer in peers)


@pytest.mark.parametrize("navigation,offset", [("Lag(1)", -1), ("Lead(1)", 1),
                                               ("PrevMember", -1), ("NextMember", 1)])
@pytest.mark.parametrize("pct", [False, True])
@pytest.mark.parametrize("path", [False, True])
def test_relative_navigation_preserves_typed_member_identity(navigation, offset, pct, path):
    """Bug-12590: equal captions remain separate sequence positions and values."""
    expression = ("[Measures].[Amount] - ([Measures].[Amount], "
                  f"[Product].[Product].CurrentMember.{navigation})")
    if pct:
        expression = f"({expression}) / ([Measures].[Amount], [Product].[Product].CurrentMember.{navigation})"
    parsed = parse_mdx(f"WITH MEMBER [Measures].[Delta] AS {expression} SELECT {{[Measures].[Delta]}} ON 0 FROM [demo]")
    calcs = parse_calc_members(parsed.with_members)
    assert calcs[0].ref_offset == offset
    rows = [{"Product": 1, "Amount": 10}, {"Product": "1", "Amount": 30}]
    members = [1, "1"]
    dims = ["Product"]
    hierarchy_dims = None
    if path:
        rows = [dict(row, Parent="root") for row in rows]
        members = [{"Parent": "root", "Product": key} for key in members]
        dims = ["Parent", "Product"]
        hierarchy_dims = {"Product": dims}
    evaluate_calc_members(
        calcs, rows, ["Amount"], dims, hierarchy_level_dims=hierarchy_dims,
        relative_member_sequences={calcs[0].ref_offset_dim: ("Product", members)},
    )
    expected = ([None, 2] if pct else [10, 20]) if offset == -1 else (
        [-2 / 3, None] if pct else [-20, 30])
    assert [row["Delta"] for row in rows] == pytest.approx(expected)


def test_running_total_uses_typed_governed_sequence_order():
    """Bug-12588/Bug-12590: text and numeric members retain different positions."""
    from src.dax.mdx_calc_members import RUNNING_TOTAL_SEQUENCE_PREFIX

    rows = [{"Product": "1", "Amount": 30}, {"Product": 1, "Amount": 10}]
    calc = CalcMember(name="Running", expression="[Product].[Product].CurrentMember.Level.Members",
                      calc_type="running_total", base_measure="Amount")
    evaluate_calc_members(
        [calc], rows, ["Amount"], ["Product"],
        relative_member_sequences={RUNNING_TOTAL_SEQUENCE_PREFIX + "Running": ("Product", [1, "1"])},
    )
    assert [row["Running"] for row in rows] == [40, 10]


@pytest.mark.parametrize("members", [({"Product": 1}, {"Product": "1"}), ([1], ["1"])])
@pytest.mark.parametrize("offset,expected", [(-1, [10, 20]), (1, [-20, 30])])
def test_relative_navigation_keeps_structured_scalar_member_values(members, offset, expected):
    """Bug-12590 / review R1: a JSON object is a key, never an implicit coordinate."""
    rows = [{"Product": members[0], "Amount": 10}, {"Product": members[1], "Amount": 30}]
    calc = CalcMember(name="Delta", expression="", calc_type="difference", base_measure="Amount",
                      ref_offset_dim="Product", ref_offset=offset)
    evaluate_calc_members([calc], rows, ["Amount"], ["Product"],
                          relative_member_sequences={"Product": ("Product", list(members))})
    assert [row["Delta"] for row in rows] == expected


@pytest.mark.parametrize("expression", [
    "[Measures].[Amount] / (2 * [Measures].[Amount], [Date].[(All)])",
    "2 * [Measures].[Amount] - ([Measures].[Amount], [Date].[Date].CurrentMember.PrevMember)",
    "([Measures].[Amount] - ([Measures].[Amount], [Date].[Date].CurrentMember.PrevMember)) / ([Measures].[Amount], [Date].[Date].CurrentMember.NextMember)",
    "([Measures].[Amount] - ([Measures].[Amount], [Date].[Date].&[A])) / ([Measures].[Amount], [Date].[Date].&[a])",
    "([Measures].[Amount] - ([Measures].[Amount], [Date].[Date].[A])) / ([Measures].[Amount], [Date].[Date].[a])",
])
def test_contextual_calculation_near_matches_refuse_complete_authored_expression(expression):
    """Bug-10807 / external R4: full arithmetic and context identity are required."""
    parsed = parse_mdx("WITH MEMBER [Measures].[Result] AS " + expression + " SELECT {[Measures].[Result]} ON 0 FROM [demo]")
    assert not parsed.has_error
    with pytest.raises(ValueError, match="Unsupported MDX calculated expression"):
        calcs = parse_calc_members(parsed.with_members)
        rows = [{"Date": "A", "Amount": 10, "Revenue": 50}, {"Date": "B", "Amount": 30, "Revenue": 70}]
        evaluate_calc_members(calcs, rows, ["Amount", "Revenue"], ["Date"], row_axis_dims=["Date"], col_axis_dims=[])


def test_percent_difference_preserves_case_distinct_member_values_with_equivalent_identifiers():
    """Bug-10807 / R4: identifier casing differs from member key identity."""
    expression = "([Measures].[Amount] - ([Measures].[Amount], [Date].[Date].&[A])) / ([Measures].[Amount], [date].[date].&[A])"
    parsed = parse_mdx("WITH MEMBER [Measures].[Result] AS " + expression + " SELECT {[Measures].[Result]} ON 0 FROM [demo]")
    calcs = parse_calc_members(parsed.with_members)
    assert calcs[0].calc_type == "pct_difference"
    rows = [{"Date": "A", "Amount": 10}, {"Date": "a", "Amount": 30}]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Date"])
    assert [row["Result"] for row in rows] == [0, 2]


@pytest.mark.parametrize("expression,kind,expected", [
    ("Rank([Region].[Region].CurrentMember, [Region].[Region].Members, [Measures].[Amount])", "rank_desc", [2, 1, 3]),
    ("Rank([Region].[Region].CurrentMember, Order([Region].[Region].Members, [Measures].[Amount], ASC))", "rank_asc", [2, 3, 1]),
    ("Rank([Region].[Region].CurrentMember, Order([Region].[Region].Members, [Measures].[Amount], BDESC))", "rank_desc", [2, 1, 3]),
    ("Sum(Head([Region].[Region].CurrentMember.Level.Members, Rank([Region].[Region].CurrentMember, [Region].[Region].CurrentMember.Level.Members)), [Measures].[Amount])", "running_total", [10, 30, 35]),
    ("Running([Measures].[Amount])", "running_total", [10, 30, 35]),
    ("[Measures].[Amount] / Average(Descendants([Region].[Region].[(All)], [Region].[Region].[Country]), [Measures].[Amount]) * 100", "index", [600 / 7, 1200 / 7, 300 / 7]),
])
def test_complete_rank_running_and_index_forms_retain_known_values(expression, kind, expected):
    """Bug-10807 / CG-01: whole supported formulas keep their numeric behavior."""
    parsed = parse_mdx("WITH MEMBER [Measures].[Result] AS " + expression + " SELECT {[Measures].[Result]} ON 0 FROM [demo]")
    assert not parsed.has_error
    calcs = parse_calc_members(parsed.with_members)
    assert calcs[0].calc_type == kind
    rows = _make_rows(("A", 10), ("B", 20), ("C", 5))
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    assert [row["Result"] for row in rows] == pytest.approx(expected)


@pytest.mark.parametrize("expression", [
    "Rank([Region].[Region].CurrentMember, [Other].[Other].Members, [Measures].[Amount])",
    "Rank([Region].[Region].CurrentMember, [Region].[Region].Members, 2 * [Measures].[Amount])",
    "Rank([Region].[Region].CurrentMember, Order([Region].[Region].Members, [Measures].[Amount] + 7, ASC))",
    "Sum(Head([Region].[Region].CurrentMember.Level.Members, 2), [Measures].[Amount])",
    "Sum(Head([Region].[Region].CurrentMember.Level.Members, Rank([Other].[Other].CurrentMember, [Region].[Region].CurrentMember.Level.Members)), [Measures].[Amount])",
    "Sum(Head([Region].[Region].CurrentMember.Level.Members, Rank([Region].[Region].CurrentMember, [Other].[Other].CurrentMember.Level.Members)), [Measures].[Amount])",
    "[Measures].[Amount] / Average(Descendants([Region].[Region].[(All)], [Region].[Region].[Country]), [Measures].[Revenue]) * 100",
    "[Measures].[Amount] / Average(Descendants([Region].[Region].[(All)], [Other].[Other].[Country]), [Measures].[Amount]) * 100",
    "[Measures].[Amount] / Average(Descendants([Region].[Region].[(All)], [Region].[Region].[Country]), [Measures].[Amount]) * 200",
])
def test_rank_running_and_index_refuse_unrepresented_contexts_and_operands(expression):
    """Bug-10807 / CG-01: set, count, measure and surrounding operands are exact."""
    parsed = parse_mdx("WITH MEMBER [Measures].[Result] AS " + expression + " SELECT {[Measures].[Result]} ON 0 FROM [demo]")
    assert not parsed.has_error
    with pytest.raises(ValueError, match="Unsupported MDX calculated expression"):
        parse_calc_members(parsed.with_members)


@pytest.mark.parametrize("expression,expected", [
    ("2 * Rank([Region].[Region].CurrentMember, [Region].[Region].Members, [Measures].[Amount])", [4, 2, 6]),
    ("2 * Running([Measures].[Amount])", [20, 60, 70]),
    ("Running([Measures].[Amount]) / 5 + [Measures].[Amount]", [12, 26, 12]),
    ("2 * Sum(Head([Region].[Region].CurrentMember.Level.Members, Rank([Region].[Region].CurrentMember, [Region].[Region].CurrentMember.Level.Members)), [Measures].[Amount])", [20, 60, 70]),
    ("[Measures].[Amount] / Average(Descendants([Region].[Region].[(All)], [Region].[Region].[Country]), [Measures].[Amount]) * 100 + 7", [600 / 7 + 7, 1200 / 7 + 7, 300 / 7 + 7]),
])
def test_contextual_scalar_wrappers_preserve_complete_values(expression, expected):
    parsed = parse_mdx("WITH MEMBER [Measures].[Result] AS " + expression + " SELECT {[Measures].[Result]} ON 0 FROM [demo]")
    calcs = parse_calc_members(parsed.with_members)
    rows = _make_rows(("A", 10), ("B", 20), ("C", 5))
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    assert [row["Result"] for row in rows] == pytest.approx(expected)


@pytest.mark.parametrize("expression,expected", [
    ("2 * [Measures].[Amount] / ([Date].[(All)], [Measures].[Amount])", [0.5, 1.5]),
    ("[Measures].[Amount] / ([Date].[(All)], [Measures].[Revenue])", [1/12, 0.25]),
    ("[Measures].[Amount] / ([Date].[(All)], [Measures].[Amount]) + 1", [1.25, 1.75]),
    ("2 * [Measures].[Amount] / ([Date].[Date].CurrentMember.Parent, [Measures].[Amount])", [0.5, 1.5]),
    ("[Measures].[Amount] / ([Date].[Date].CurrentMember.Parent, [Measures].[Revenue])", [1/12, 0.25]),
    ("2 * [Measures].[Amount] / (Axis(0).Item(0), [Measures].[Amount])", [0.5, 1.5]),
    ("[Measures].[Amount] / (Axis(1).Item(0), [Measures].[Revenue])", [1/12, 0.25]),
])
def test_contextual_ratio_restores_authored_numerator_and_denominator(expression, expected):
    parsed = parse_mdx("WITH MEMBER [Measures].[Result] AS " + expression + " SELECT {[Measures].[Result]} ON 0 FROM [demo]")
    calcs = parse_calc_members(parsed.with_members)
    rows = [{"Date": "A", "Amount": 10, "Revenue": 50}, {"Date": "B", "Amount": 30, "Revenue": 70}]
    axis_on_column = "Axis(0)" in expression
    evaluate_calc_members(calcs, rows, ["Amount", "Revenue"], ["Date"],
                          row_axis_dims=[] if axis_on_column else ["Date"],
                          col_axis_dims=["Date"] if axis_on_column else [])
    assert [row["Result"] for row in rows] == pytest.approx(expected)


# Bug-10843 (owner rule 2026-10-06, Microsoft MDX): the authored numerator
# 2 * empty is 0, so over a total of 125 the second row is 0, not blank. A zero
# or empty divisor still gives blank.
@pytest.mark.parametrize("total,expected", [(125, [0.16, 0.0]), (0, [None, None]), (None, [None, None])])
def test_contextual_ratio_requeries_declared_nonadditive_denominator(total, expected):
    from src.dax.mdx_calc_members import plan_denominator_requeried, build_denominator_requery_sql
    expression = "2 * [Measures].[Amount] / ([Date].[(All)], [Measures].[Revenue])"
    parsed = parse_mdx("WITH MEMBER [Measures].[Result] AS " + expression + " SELECT {[Measures].[Result]} ON 0 FROM [demo]")
    calcs = parse_calc_members(parsed.with_members)
    rows = [{"Date": "A", "Amount": 10, "Revenue": 50}, {"Date": "B", "Amount": None, "Revenue": 70}]
    metadata = [{"name": "Amount", "default_agg": "sum"}, {"name": "Revenue", "default_agg": "avg"}]
    specs = plan_denominator_requeried(calcs, metadata, "demo", ["Date"], rows)
    assert len(specs) == 1
    assert specs[0].measure_name == "Revenue"
    assert build_denominator_requery_sql(specs[0]) == 'SELECT "Revenue" FROM "demo" GROUP BY ()'
    evaluate_calc_members(calcs, rows, ["Amount", "Revenue"], ["Date"], measures_meta=metadata,
                          denom_requery_results={("Result", "__grand__"): total})
    assert [row["Result"] for row in rows] == expected


@pytest.mark.parametrize("east_scale",[1,100])
def test_index_complete_peers_exclude_synthetic_subtotals_and_empty_cells(east_scale):
    from src.dax.mdx_calc_members import CALC_GROUP_ROW_KEY
    from src.dax.subtotal_engine import SUBTOTAL_LEVEL_KEY
    expression="[Measures].[Amount] / Avg(Descendants([Product].[Product].[All],[Product].[Product].[Product]),[Measures].[Amount]) * 100"
    calc=parse_calc_members(parse_mdx("WITH MEMBER [Measures].[Idx] AS "+expression+" SELECT {[Measures].[Idx]} ON 0 FROM [demo]").with_members)[0]
    display=[{"Product":"A","Region":"East","Amount":10*east_scale},{"Product":"A","Region":"West","Amount":100}]
    peers=[*display,{"Product":"B","Region":"East","Amount":None},{"Product":"B","Region":"West","Amount":300},{"Product":"Group","Region":"East","Amount":10000,CALC_GROUP_ROW_KEY:True},{"Product":None,"Region":"West","Amount":400,SUBTOTAL_LEVEL_KEY:"grand_total"}]
    evaluate_calc_members([calc],display,["Amount"],["Product","Region"],level_peer_contexts={"Idx":(["Product"],peers)})
    assert [row["Idx"] for row in display]==[100,50]


# ---------------------------------------------------------------------------
# Calculations over a multi-level hierarchy resolve to its displayed level
# ---------------------------------------------------------------------------

_GEO_LEVELS = {"Geo": ["Country", "City"], "Date": ["Year", "Month"]}


def _geo_by_year_rows():
    return [
        {"Country": "DE", "City": "Berlin", "Year": "2023", "Amount": 10},
        {"Country": "DE", "City": "Munich", "Year": "2023", "Amount": 30},
        {"Country": "DE", "City": "Berlin", "Year": "2024", "Amount": 50},
        {"Country": "DE", "City": "Munich", "Year": "2024", "Amount": 5},
    ]


def test_rank_on_a_hierarchy_restarts_for_each_group_of_the_other_axis():
    """Bug-10840: cities are ranked within each year, not across the pivot."""
    calcs = [CalcMember(
        name="Rank",
        expression=(
            "Rank([Geo].[Geo].CurrentMember, "
            "Order([Geo].[Geo].CurrentMember.Level.Members, [Measures].[Amount], BDESC))"
        ),
        calc_type="rank_desc",
        base_measure="Amount",
    )]
    rows = _geo_by_year_rows()
    evaluate_calc_members(
        calcs, rows, ["Amount"], ["Country", "City", "Year"],
        hierarchy_level_dims=_GEO_LEVELS,
    )
    assert [row["Rank"] for row in rows] == [2, 1, 1, 2]


def test_running_total_on_a_hierarchy_restarts_for_each_group_of_the_other_axis():
    """Bug-10840: the running total over cities restarts for each year."""
    calcs = [CalcMember(
        name="Running",
        expression="Sum(Head([Geo].[Geo].CurrentMember.Level.Members, 1))",
        calc_type="running_total",
        base_measure="Amount",
    )]
    rows = _geo_by_year_rows()
    evaluate_calc_members(
        calcs, rows, ["Amount"], ["Country", "City", "Year"],
        hierarchy_level_dims=_GEO_LEVELS,
    )
    assert [row["Running"] for row in rows] == [10, 40, 50, 55]


def test_pct_of_parent_uses_the_hierarchy_it_names_when_two_are_on_the_pivot():
    """Bug-10841: each month is a share of its year for the same city."""
    from src.dax.mdx_calc_members import plan_denominator_requeried

    calc = CalcMember(
        name="Pct of Parent",
        expression="[Measures].[Amount] / ([Measures].[Amount], [Date].[Date].CurrentMember.Parent)",
        calc_type="pct_parent",
        base_measure="Amount",
        ref_member_parts=["Date", "Date"],
    )
    dim_cols = ["Year", "Month", "Country", "City"]
    rows = [
        {"Year": "2024", "Month": "Jan", "Country": "DE", "City": "Berlin", "Amount": 10},
        {"Year": "2024", "Month": "Feb", "Country": "DE", "City": "Berlin", "Amount": 30},
        {"Year": "2024", "Month": "Jan", "Country": "DE", "City": "Munich", "Amount": 50},
        {"Year": "2024", "Month": "Feb", "Country": "DE", "City": "Munich", "Amount": 50},
    ]
    evaluate_calc_members(
        [calc], rows, ["Amount"], dim_cols, hierarchy_level_dims=_GEO_LEVELS,
    )
    assert [row["Pct of Parent"] for row in rows] == pytest.approx([0.25, 0.75, 0.5, 0.5])

    # The denominator re-query of a non-additive measure pins the same columns.
    specs = plan_denominator_requeried(
        [calc], [{"name": "Amount", "default_agg": "avg"}], "demo", dim_cols, rows,
        hierarchy_level_dims=_GEO_LEVELS,
    )
    assert specs
    assert all(
        spec.partition_dims == ["Year", "Country", "City"] for spec in specs
    )


def test_running_total_follows_the_member_sequence_when_a_group_lacks_a_member():
    """Bug-10842: region A has no February, so February first appears after
    March. The running total still adds February before March."""
    from src.dax.mdx_calc_members import RUNNING_TOTAL_SEQUENCE_PREFIX

    calcs = [CalcMember(
        name="Running",
        expression="Sum(Head([Month].[Month].CurrentMember.Level.Members, 1))",
        calc_type="running_total",
        base_measure="Amount",
    )]
    rows = [
        {"Region": "A", "Month": "Jan", "Amount": 10},
        {"Region": "A", "Month": "Mar", "Amount": 30},
        {"Region": "B", "Month": "Feb", "Amount": 20},
        {"Region": "B", "Month": "Mar", "Amount": 5},
    ]
    evaluate_calc_members(
        calcs, rows, ["Amount"], ["Region", "Month"],
        relative_member_sequences={
            RUNNING_TOTAL_SEQUENCE_PREFIX + "Running": ("Month", ["Jan", "Feb", "Mar"]),
        },
    )
    assert {(row["Region"], row["Month"]): row["Running"] for row in rows} == {
        ("A", "Jan"): 10, ("A", "Mar"): 40, ("B", "Feb"): 20, ("B", "Mar"): 25,
    }


@pytest.mark.parametrize("blank", [None, ""])
def test_running_total_places_a_blank_member_after_the_listed_members(blank):
    """Bug-10888: rows with no key form a blank member the enumeration does
    not list. It is added last; the listed members keep their order."""
    from src.dax.mdx_calc_members import RUNNING_TOTAL_SEQUENCE_PREFIX

    calcs = [CalcMember(
        name="Running",
        expression="Sum(Head([Year].[Year].CurrentMember.Level.Members, 1))",
        calc_type="running_total",
        base_measure="Amount",
    )]
    rows = [
        {"Year": blank, "Amount": 7},
        {"Year": "2026", "Amount": 30},
        {"Year": "2025", "Amount": 10},
    ]
    evaluate_calc_members(
        calcs, rows, ["Amount"], ["Year"],
        relative_member_sequences={
            RUNNING_TOTAL_SEQUENCE_PREFIX + "Running": ("Year", ["2025", "2026"]),
        },
    )
    assert {row["Year"]: row["Running"] for row in rows} == {"2025": 10, "2026": 40, blank: 47}


def test_difference_from_previous_at_the_year_level_of_a_date_hierarchy():
    """Bug-10863: the pivot shows years of a Year, Month hierarchy; each year
    is compared with the year before it."""
    mdx = '''WITH MEMBER [Measures].[Diff] AS
  [Measures].[Amount] - ([Measures].[Amount], [Date].[Date].CurrentMember.PrevMember)
SELECT {[Measures].[Diff]} ON COLUMNS,
  [Date].[Date].[Year].Members ON ROWS
FROM [demo]'''
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    rows = [{"Year": "2023", "Amount": 100}, {"Year": "2024", "Amount": 150}]
    evaluate_calc_members(
        calcs, rows, ["Amount"], ["Year"], hierarchy_level_dims=_GEO_LEVELS,
        relative_member_sequences={calcs[0].ref_offset_dim: ("Year", ["2023", "2024"])},
    )
    assert rows[0]["Diff"] == pytest.approx(100.0)
    assert rows[1]["Diff"] == pytest.approx(50.0)


def test_custom_group_measure_argument_uses_the_governed_value_in_its_own_column():
    """Bug-10839: the group value of an average comes from the owner re-query
    (17.5 here), not from adding the members' averages, and the other measure
    column keeps its own total."""
    parsed = parse_mdx(
        "WITH MEMBER [Product].[Product].[Bundle] AS "
        "Aggregate({[Product].[Product].&[A], [Product].[Product].&[B]}, [Measures].[AvgPrice]) "
        "SELECT {[Measures].[AvgPrice], [Measures].[Sales]} ON 0, "
        "{[Product].[Product].[Bundle]} ON 1 FROM [demo]"
    )
    calcs = parse_calc_members(parsed.with_members)
    rows = [
        {"Product": "A", "AvgPrice": 10, "Sales": 100},
        {"Product": "B", "AvgPrice": 20, "Sales": 300},
    ]
    measures_meta = [
        {"name": "AvgPrice", "default_agg": "avg"},
        {"name": "Sales", "default_agg": "sum"},
    ]
    owner = {(calcs[0].member_path or calcs[0].name, "AvgPrice", ()): 17.5}
    evaluate_calc_members(
        calcs, rows, ["AvgPrice", "Sales"], ["Product"], measures_meta, owner,
    )
    bundle = next(row for row in rows if row["Product"] == "Bundle")
    assert bundle["AvgPrice"] == 17.5
    assert bundle["Sales"] == 400


def test_custom_group_expression_of_an_average_is_refused_with_the_remedy():
    """An expression of an average cannot be added up member by member."""
    parsed = parse_mdx(
        "WITH MEMBER [Product].[Product].[Bundle] AS "
        "Aggregate({[Product].[Product].&[A], [Product].[Product].&[B]}, [Measures].[AvgPrice] * 2) "
        "SELECT {[Measures].[AvgPrice]} ON 0, {[Product].[Product].[Bundle]} ON 1 FROM [demo]"
    )
    calcs = parse_calc_members(parsed.with_members)
    rows = [{"Product": "A", "AvgPrice": 10}, {"Product": "B", "AvgPrice": 20}]
    with pytest.raises(ValueError, match="itself as the second argument"):
        evaluate_calc_members(
            calcs, rows, ["AvgPrice"], ["Product"],
            [{"name": "AvgPrice", "default_agg": "avg"}], {},
        )


# ---------------------------------------------------------------------------
# Scalar functions, unsupported formulas and member-context shapes
# ---------------------------------------------------------------------------

def _region_calc(expression):
    parsed = parse_mdx(
        f"WITH MEMBER [Measures].[X] AS {expression} "
        "SELECT {[Measures].[X]} ON 0, [Region].[Region].Members ON 1 FROM [demo]"
    )
    return parse_calc_members(parsed.with_members)


@pytest.mark.parametrize("expression, expected", [
    # Bug-10843 (owner rule 2026-10-06, Microsoft MDX): an empty Amount counts
    # as zero beside a number, so empty / 3 = 0 and empty - 20 = -20.
    ("Round([Measures].[Amount] / 3, 2)", [3.33, 10.0, 0.0]),
    ("Round([Measures].[Amount] / 3)", [3.0, 10.0, 0.0]),
    ("Abs([Measures].[Amount] - 20)", [10.0, 10.0, 20.0]),
    ("Round([Measures].[Amount], 1)", [10.0, 30.0, None]),
    ("Abs([Measures].[Amount])", [10.0, 30.0, None]),
    ("CoalesceEmpty([Measures].[Amount], 0) + 1", [11.0, 31.0, 1.0]),
])
def test_scalar_functions_are_evaluated_on_returned_values(expression, expected):
    """Bug-10844: Round, Abs and CoalesceEmpty give numbers, not a blank column."""
    rows = _make_rows(("A", 10), ("B", 30), ("C", None))
    evaluate_calc_members(_region_calc(expression), rows, ["Amount"], ["Region"])
    assert [row["X"] for row in rows] == expected


def test_a_formula_that_cannot_be_evaluated_is_an_error_not_a_blank_column():
    """Bug-10844: the user is told the formula is unsupported."""
    rows = _make_rows(("A", 10), ("B", 30))
    with pytest.raises(ValueError, match="Unsupported MDX calculated expression"):
        evaluate_calc_members(
            _region_calc("Sqrt([Measures].[Amount])"), rows, ["Amount"], ["Region"],
        )


def test_year_to_date_sum_points_to_the_model_period_measures():
    with pytest.raises(ValueError, match="use the model's period measures"):
        _region_calc(
            "Sum(PeriodsToDate([Date].[Date].[Year], [Date].[Date].CurrentMember), "
            "[Measures].[Amount])"
        )


def test_if_empty_wrapper_around_a_recognised_share_is_answered():
    """Bug-10845: IIF(IsEmpty(m), NULL, <percent of grand total>) is the share."""
    calcs = _region_calc(
        "IIF(IsEmpty([Measures].[Amount]), NULL, "
        "[Measures].[Amount] / ([Measures].[Amount], [Region].[Region].[All]))"
    )
    assert calcs[0].calc_type == "pct_grand_total"
    rows = _make_rows(("A", 10), ("B", 30), ("C", None))
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    assert [row["X"] for row in rows] == [0.25, 0.75, None]


def test_difference_from_parent_uses_the_parent_total():
    """Bug-10845: each member minus the total of its parent."""
    calcs = _region_calc(
        "[Measures].[Amount] - ([Measures].[Amount], [Region].[Region].CurrentMember.Parent)"
    )
    assert calcs[0].calc_type == "pct_parent" and calcs[0].parent_difference
    rows = _make_rows(("A", 10), ("B", 30))
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    assert [row["X"] for row in rows] == [-30.0, -10.0]
