"""Regression tests for Bug-9764 — hierarchy DrilldownLevel resolves to level 1.

``DrilldownLevel({[H].[H].[All]})`` on a genuine multi-level hierarchy must
return the All member plus the first data level (Year, Continent, …), not leaf
days. Option (d): rewrite to ``{[H].[H].[Level1].Members}`` at the XMLA seam
and register a single-level ``SubtotalHierarchy`` for the All row.
"""

import pytest

from src.dax.subtotal_engine import (
    SUBTOTAL_GRAIN_PREFIX,
    apply_hierarchy_drilldown_members,
    detect_drilldown_hierarchy_rollups,
    hierarchy_drilldown_rollup,
    rewrite_drilldown_level_hierarchy_all,
    strip_all_level_sets,
    _resolve_drilldown_member_hierarchy,
)
from src.dax.xmla_server import _mdx_to_sql

CALENDAR_HIER = {
    "name": "business_date Calendar",
    "levels": [
        {"ordinal": 0, "name": "(All)", "key_attribute": {"id": "c-all", "source": "physical_column"}},
        {"ordinal": 1, "name": "Year", "key_attribute": {"id": "c-year", "source": "physical_column"}},
        {"ordinal": 2, "name": "Month", "key_attribute": {"id": "c-month", "source": "physical_column"}},
        {"ordinal": 3, "name": "Day", "key_attribute": {"id": "c-day", "source": "physical_column"}},
    ],
}

CALENDAR_DIMS = [
    {"name": "business_date_calendar_year", "source_column_id": "c-year"},
    {"name": "business_date_calendar_month", "source_column_id": "c-month"},
    {"name": "business_date_calendar_day", "source_column_id": "c-day"},
]

CALENDAR_LEVEL_MAP = {
    "business_date calendar": {
        "year": "business_date_calendar_year",
        "month": "business_date_calendar_month",
        "day": "business_date_calendar_day",
    },
}

DRILL_CAL = (
    "DrilldownLevel({[business_date Calendar].[business_date Calendar].[All]})"
)
DRILL_CAL_WIRE = (
    "DrilldownLevel({[Hierarchies].[business_date Calendar].[All]})"
)
FLAT_DRILL = "DrilldownLevel({[account_type].[account_type].[All]})"


class TestBug9619DrilldownHierarchyDetection:
    def test_detects_single_level_subtotal_hierarchy(self):
        rollups = detect_drilldown_hierarchy_rollups(
            "",
            DRILL_CAL,
            [CALENDAR_HIER],
            CALENDAR_LEVEL_MAP,
            {"account_type"},
        )
        assert len(rollups) == 1
        assert rollups[0].hierarchy_name == "business_date Calendar"
        assert [lvl.name for lvl in rollups[0].levels] == ["Year"]
        assert rollups[0].levels[0].dim_name == "business_date_calendar_year"

    def test_flat_attribute_drilldown_stays_out(self):
        assert detect_drilldown_hierarchy_rollups(
            "", FLAT_DRILL, [CALENDAR_HIER], CALENDAR_LEVEL_MAP, {"account_type"},
        ) == []

    def test_detects_wire_hierarchy_unique_name(self):
        rollups = detect_drilldown_hierarchy_rollups(
            "",
            DRILL_CAL_WIRE,
            [CALENDAR_HIER],
            CALENDAR_LEVEL_MAP,
            {"account_type"},
        )
        assert len(rollups) == 1
        assert rollups[0].levels[0].dim_name == "business_date_calendar_year"

    def test_all_member_chains_keep_precedence_over_level_member_chains(self):
        hierarchy_meta = [
            {"name": name, "levels": [
                {"ordinal": 1, "name": "L1"},
                {"ordinal": 2, "name": "L2"},
            ]}
            for name in ("A", "B")
        ]
        level_map = {
            name.lower(): {"l1": f"{name.lower()}_l1", "l2": f"{name.lower()}_l2"}
            for name in ("A", "B")
        }
        axis = (
            "CrossJoin(DrilldownLevel({[A].[A].[L1].Members}), "
            "DrilldownLevel({[B].[B].[All]}))"
        )

        rollups = detect_drilldown_hierarchy_rollups(
            "", axis, hierarchy_meta, level_map, set(),
        )

        assert [rollup.mdx_dim_name for rollup in rollups] == ["B", "A"]


@pytest.mark.parametrize(("drill", "levels", "include_all"), [
    ("DrilldownLevel({H.[All]},,0)", ["Year"], True),
    ("DrilldownLevel({H.[All]},,0,INCLUDE_CALC_MEMBERS)", ["Year"], True),
    ("DrilldownLevel({H.[Year].Members},,0)", ["Year", "Month"], False),
    ("DrilldownLevel({H.[Year].Members},,,INCLUDE_CALC_MEMBERS)", ["Year", "Month"], False),
    ("DrilldownLevel({DrilldownLevel({H.[All]},,,INCLUDE_CALC_MEMBERS)},H.[Year],INCLUDE_CALC_MEMBERS)",
     ["Year", "Month"], True),
])
def test_position_zero_and_the_calculated_member_flag_change_nothing(drill, levels, include_all):
    # Bug-19595: compared with a real Analysis Services engine.
    axis = drill.replace("H.", "[Hierarchies].[business_date Calendar].")
    (rollup,) = detect_drilldown_hierarchy_rollups(
        "", axis, [CALENDAR_HIER], CALENDAR_LEVEL_MAP, set(),
    )
    assert [level.name for level in rollup.levels] == levels
    assert rollup.include_all is include_all


def test_hierarchy_drilldownmember_statement_keeps_detail_under_target_only():
    mdx = (
        "SELECT DrilldownMember({{{[business_date Calendar]."
        "[business_date Calendar].[Year].Members}}}, "
        "{[business_date Calendar].[business_date Calendar].[Year].&[2025]]X]}) "
        "ON ROWS FROM [modely]"
    )
    rewritten, drills = _resolve_drilldown_member_hierarchy(
        mdx, [CALENDAR_HIER], CALENDAR_LEVEL_MAP, {"account_type"},
    )

    assert "DrilldownMember" not in rewritten
    assert "[business_date Calendar].[business_date Calendar].[Month].Members" in rewritten
    drill = drills["business_date calendar"]
    rollup = hierarchy_drilldown_rollup(drill, axis=1)
    grain_key = SUBTOTAL_GRAIN_PREFIX + rollup.hierarchy_name
    rows = [
        {"row": "All", grain_key: -1},
        {"row": "2025]X", "business_date_calendar_year": "2025]X", grain_key: 1},
        {
            "row": "2025]X-Jan", "business_date_calendar_year": "2025]X",
            "business_date_calendar_month": "2025-01", grain_key: 2,
        },
        {
            "row": "2024-Jan", "business_date_calendar_year": "2024",
            "business_date_calendar_month": "2024-01", grain_key: 2,
        },
    ]

    assert [row["row"] for row in apply_hierarchy_drilldown_members(
        rows, rollup, drill,
    )] == ["All", "2025]X", "2025]X-Jan"]



def test_drilldown_typed_path_keeps_expanded_children_and_complements_collapse():
    from src.dax.member_uname import parse_member_uname, qualify_member_uname
    from src.dax.subtotal_engine import (
        HierarchyDrilldownMembers, SubtotalHierarchy, SubtotalLevel,
    )

    hier = "[Hierarchies].[calendar]"
    selected = qualify_member_uname(hier, "Year", [2025])
    _hier, _level, _grammar, key_path = parse_member_uname(selected)
    rollup = SubtotalHierarchy(
        hierarchy_name="calendar", mdx_dim_name="Calendar", mdx_hier_name="Calendar",
        levels=[SubtotalLevel("Year", 1, "Year"), SubtotalLevel("Month", 2, "Month")],
        include_all=False,
    )
    grain = SUBTOTAL_GRAIN_PREFIX + rollup.hierarchy_name
    rows = [
        {"kind": "year-total", "Year": 2025, grain: 1},
        {"kind": "month-2025", "Year": 2025, "Month": 4, grain: 2},
        {"kind": "month-2026", "Year": 2026, "Month": 4, grain: 2},
        {"kind": "month-text-2025", "Year": "2025", "Month": 4, grain: 2},
    ]

    def apply(complement):
        drill = HierarchyDrilldownMembers(
            dim_part="Calendar", hier_part="Calendar", hier_def={}, level_map={},
            depth=2, keep={1: (complement, [tuple(key_path)])},
        )
        return [row["kind"] for row in apply_hierarchy_drilldown_members(rows, rollup, drill)]

    assert apply(False) == ["year-total", "month-2025"]
    assert apply(True) == ["year-total", "month-2026", "month-text-2025"]


def test_legacy_numeric_drilldown_targets_typed_source_year():
    mdx = (
        "SELECT DrilldownMember({{{[business_date Calendar]."
        "[business_date Calendar].[Year].Members}}}, "
        "{[business_date Calendar].[business_date Calendar].[Year].&[2025]}) "
        "ON ROWS FROM [modely]"
    )
    rewritten, drills = _resolve_drilldown_member_hierarchy(
        mdx, [CALENDAR_HIER], CALENDAR_LEVEL_MAP, {"account_type"},
    )
    assert "DrilldownMember" not in rewritten
    drill = drills["business_date calendar"]
    rollup = hierarchy_drilldown_rollup(drill, axis=1)
    grain = SUBTOTAL_GRAIN_PREFIX + rollup.hierarchy_name
    rows = [
        {"business_date_calendar_year": 2025, grain: 1, "amount": 12},
        {"business_date_calendar_year": 2025, "business_date_calendar_month": 3,
         grain: 2, "amount": 12},
        {"business_date_calendar_year": 2026, "business_date_calendar_month": 3,
         grain: 2, "amount": 8},
    ]
    assert [row["amount"] for row in apply_hierarchy_drilldown_members(rows, rollup, drill)] == [12, 12]


def test_legacy_drilldown_resolves_numeric_key_within_its_parent_path():
    from src.dax.subtotal_engine import (
        HierarchyDrilldownMembers, SubtotalHierarchy, SubtotalLevel,
    )

    rollup = SubtotalHierarchy(
        "calendar", "Calendar", "Calendar", [
            SubtotalLevel("Year", 1, "Year"),
            SubtotalLevel("Month", 2, "Month"),
            SubtotalLevel("Day", 3, "Day"),
        ], include_all=False,
    )
    grain = SUBTOTAL_GRAIN_PREFIX + rollup.hierarchy_name
    rows = [
        {"kind": "target", "Year": 2025, "Month": 3, "Day": 1, grain: 3},
        {"kind": "other-parent", "Year": 2026, "Month": "3", "Day": 1, grain: 3},
    ]
    drill = HierarchyDrilldownMembers(
        "Calendar", "Calendar", {}, {}, 3,
        keep={2: (False, [("2025", "3")])}, typed_paths={2: [False]},
    )

    assert [row["kind"] for row in apply_hierarchy_drilldown_members(rows, rollup, drill)] == ["target"]

    rows.append({"kind": "same-parent-text", "Year": 2025, "Month": "3", "Day": 1, grain: 3})
    with pytest.raises(ValueError, match="ambiguous"):
        apply_hierarchy_drilldown_members(rows, rollup, drill)

    drill.typed_paths[2] = [True]
    drill.keep[2] = (False, [(2025, 3)])
    assert [row["kind"] for row in apply_hierarchy_drilldown_members(rows, rollup, drill)] == ["target"]


def test_legacy_month_key_resolves_complete_coordinate_and_refuses_repeated_leaf():
    """Bug-13354: a legacy Month key selects one full path or fails ambiguous."""
    from src.dax.subtotal_engine import (
        HierarchyDrilldownMembers, SubtotalHierarchy, SubtotalLevel,
    )

    rollup = SubtotalHierarchy(
        "calendar", "Calendar", "Calendar", [
            SubtotalLevel("Year", 1, "Year"),
            SubtotalLevel("Month", 2, "Month"),
            SubtotalLevel("Day", 3, "Day"),
        ], include_all=False,
    )
    grain = SUBTOTAL_GRAIN_PREFIX + rollup.hierarchy_name
    rows = [
        {"kind": "target", "Year": 2025, "Month": 4, "Day": 1, grain: 3},
        {"kind": "other", "Year": 2025, "Month": 5, "Day": 1, grain: 3},
    ]
    drill = HierarchyDrilldownMembers(
        "Calendar", "Calendar", {}, {}, 3,
        keep={2: (False, [("4",)])}, typed_paths={2: [False]},
    )
    assert [row["kind"] for row in apply_hierarchy_drilldown_members(rows, rollup, drill)] == ["target"]

    rows.append({"kind": "same-leaf-other-parent", "Year": 2026, "Month": 4, "Day": 1, grain: 3})
    with pytest.raises(ValueError, match="ambiguous across hierarchy coordinates"):
        apply_hierarchy_drilldown_members(rows, rollup, drill)


class TestBug9619DrilldownHierarchyRewrite:
    def test_rewrites_to_level_one_members(self):
        mdx = f"SELECT {{[Measures].[base_amount]}} ON COLUMNS, {DRILL_CAL} ON ROWS FROM [modely]"
        out = rewrite_drilldown_level_hierarchy_all(
            mdx, [CALENDAR_HIER], CALENDAR_LEVEL_MAP, {"account_type"},
        )
        assert DRILL_CAL not in out
        assert "{[business_date Calendar].[business_date Calendar].[Year].Members}" in out
        assert FLAT_DRILL not in mdx or FLAT_DRILL in out  # unchanged when not in input

    def test_rewrites_wire_hierarchy_unique_name(self):
        out = rewrite_drilldown_level_hierarchy_all(
            DRILL_CAL_WIRE, [CALENDAR_HIER], CALENDAR_LEVEL_MAP, {"account_type"},
        )
        assert DRILL_CAL_WIRE not in out
        assert "{[Hierarchies].[business_date Calendar].[Year].Members}" in out

    def test_rewrite_is_idempotent(self):
        once = rewrite_drilldown_level_hierarchy_all(
            DRILL_CAL, [CALENDAR_HIER], CALENDAR_LEVEL_MAP, {"account_type"},
        )
        twice = rewrite_drilldown_level_hierarchy_all(
            once, [CALENDAR_HIER], CALENDAR_LEVEL_MAP, {"account_type"},
        )
        assert once == twice

    def test_rewrites_owned_strtoset_body_but_leaves_quoted_data_alone(self):
        owned = (
            'SELECT {[Measures].[base_amount]} ON COLUMNS, '
            f'StrToSet("{DRILL_CAL}") ON ROWS FROM [modely]'
        )
        rewritten = rewrite_drilldown_level_hierarchy_all(
            owned, [CALENDAR_HIER], CALENDAR_LEVEL_MAP, {"account_type"},
        )
        assert 'StrToSet("{[business_date Calendar].[business_date Calendar].[Year].Members}")' in rewritten

        literal = f'SELECT "{DRILL_CAL}" ON ROWS FROM [modely]'
        assert rewrite_drilldown_level_hierarchy_all(
            literal, [CALENDAR_HIER], CALENDAR_LEVEL_MAP, {"account_type"},
        ) == literal

    def test_rewrite_escapes_metadata_level_names(self):
        hierarchy = {
            "name": "business_date Calendar",
            "levels": [{"ordinal": 1, "name": "Year]End"}],
        }
        level_map = {"business_date calendar": {"year]end": "business_date_year"}}
        out = rewrite_drilldown_level_hierarchy_all(
            DRILL_CAL, [hierarchy], level_map, {"account_type"},
        )
        assert "[Year]]End].Members" in out


class TestBug9619DrilldownHierarchySql:
    def test_mdx_to_sql_groups_by_year_not_day(self):
        mdx = f"""
        SELECT {{[Measures].[base_amount]}} ON COLUMNS,
               {DRILL_CAL} ON ROWS
        FROM [modely]
        """
        sql, protocol = _mdx_to_sql(
            mdx,
            [{"name": "base_amount", "default_agg": "sum"}],
            CALENDAR_DIMS,
            hierarchy_meta=[CALENDAR_HIER],
            model_slug="modely",
        )
        assert protocol == "jdbc"
        assert 'GROUP BY "business_date_calendar_year"' in sql
        assert "business_date_calendar_day" not in sql

    def test_mdx_to_sql_wire_hierarchy_drilldown_groups_by_year(self):
        mdx = f"""
        SELECT {{[Measures].[base_amount]}} ON COLUMNS,
               {DRILL_CAL_WIRE} ON ROWS
        FROM [modely]
        """
        sql, _ = _mdx_to_sql(
            mdx,
            [{"name": "base_amount", "default_agg": "sum"}],
            CALENDAR_DIMS,
            hierarchy_meta=[CALENDAR_HIER],
            model_slug="modely",
        )
        assert 'GROUP BY "business_date_calendar_year"' in sql
        assert "business_date_calendar_day" not in sql

    def test_geo_hierarchy_drilldown_uses_first_data_level(self):
        mdx = """
        SELECT {[Measures].[Amount]} ON COLUMNS,
               DrilldownLevel({[GeoHierarchy].[GeoHierarchy].[All]}) ON ROWS
        FROM [demo]
        """
        measures_meta = [{"name": "Amount", "default_agg": "sum"}]
        dimensions_meta = [
            {"name": "continent_dim", "source_column_id": "col-continent"},
            {"name": "country_dim", "source_column_id": "col-country"},
            {"name": "city_dim", "source_column_id": "col-city"},
        ]
        hierarchy_meta = [{
            "name": "GeoHierarchy",
            "levels": [
                {"ordinal": 0, "name": "Continent", "key_attribute": {"id": "col-continent", "source": "physical_column"}},
                {"ordinal": 1, "name": "Country", "key_attribute": {"id": "col-country", "source": "physical_column"}},
                {"ordinal": 2, "name": "City", "key_attribute": {"id": "col-city", "source": "physical_column"}},
            ],
        }]
        sql, _ = _mdx_to_sql(
            mdx, measures_meta, dimensions_meta, hierarchy_meta=hierarchy_meta,
        )
        assert 'GROUP BY "continent_dim"' in sql
        assert "city_dim" not in sql


ALL_MEMBERS_CAL = (
    "[business_date Calendar].[business_date Calendar].[(All)].Members"
)
ALL_MEMBERS_CAL_WIRE = (
    "[Hierarchies].[business_date Calendar].[(All)].Members"
)
ALL_MEMBERS_EXCEL = """
SELECT NON EMPTY Hierarchize(AddCalculatedMembers(
  {[business_date Calendar].[business_date Calendar].[(All)].Members}
)) ON COLUMNS FROM [modely] WHERE ([Measures].[base_amount])
"""


class TestAllLevelMembersIsTheAllMember:
    """MDX standard (owner decision 2026-10-01, Bug-9776): ``[H].[(All)].Members``
    is the single All member, so the hierarchy is not grouped at all. This
    replaces the earlier Bug-9764 reading (children of All, i.e. Year)."""

    def test_lone_all_level_set_adds_no_grouping(self):
        mdx = f"""
        SELECT {{[Measures].[base_amount]}} ON COLUMNS,
               {{{ALL_MEMBERS_CAL}}} ON ROWS
        FROM [modely]
        """
        sql, _ = _mdx_to_sql(
            mdx,
            [{"name": "base_amount", "default_agg": "sum"}],
            CALENDAR_DIMS,
            hierarchy_meta=[CALENDAR_HIER],
            model_slug="modely",
        )
        assert "GROUP BY" not in sql
        assert "business_date_calendar" not in sql

    def test_excel_wrapped_all_level_set_adds_no_grouping(self):
        sql, _ = _mdx_to_sql(
            ALL_MEMBERS_EXCEL,
            [{"name": "base_amount", "default_agg": "sum"}],
            CALENDAR_DIMS,
            hierarchy_meta=[CALENDAR_HIER],
            model_slug="modely",
        )
        assert "business_date_calendar" not in sql

    def test_member_request_for_all_level_asks_for_nothing(self):
        """Bug-10965: the All member alone, with no measure named, needs no
        query; no measure is chosen for the statement."""
        sql, _ = _mdx_to_sql(
            f"SELECT {{{ALL_MEMBERS_CAL}}} ON COLUMNS FROM [modely]",
            [
                {"name": "base_amount", "default_agg": "sum"},
                {"name": "base_amount_ytd", "default_agg": "sum"},
            ],
            CALENDAR_DIMS,
            hierarchy_meta=[CALENDAR_HIER],
            model_slug="modely",
        )
        assert sql == ""

    def test_query_with_no_axes_asks_for_nothing(self):
        for stmt in ("SELECT FROM [modely]", "SELECT FROM [modely] WHERE ([business_date_calendar_year].[business_date_calendar_year].&[2025])"):
            sql, _ = _mdx_to_sql(
                stmt,
                [
                    {"name": "base_amount", "default_agg": "sum"},
                    {"name": "base_amount_ytd", "default_agg": "sum"},
                ],
                CALENDAR_DIMS,
                hierarchy_meta=[CALENDAR_HIER],
                model_slug="modely",
            )
            assert sql == ""

    def test_cross_joined_all_level_sets_add_no_grouping(self):
        """Owner decision 2026-10-02 ("3.b"): cross-joined (All) sets follow
        the standard too. All x All is one tuple, the grand total."""
        cross = (
            "CrossJoin("
            f"{{{ALL_MEMBERS_CAL}}}, "
            "{[account_type].[account_type].[(All)].Members})"
        )
        assert strip_all_level_sets(cross) == "CrossJoin({}, {})"
        assert strip_all_level_sets(f"{{{ALL_MEMBERS_CAL_WIRE}}}") == "{}"

    def test_quoted_restricting_function_text_does_not_preserve_all_set(self):
        all_set = "{[d].[d].[(All)].Members}"
        axis = f'CrossJoin({all_set}, "Filter([d].[d].[(All)].Members)")'

        assert strip_all_level_sets(axis) == (
            'CrossJoin({}, "Filter([d].[d].[(All)].Members)")'
        )

    def test_actual_restricting_call_preserves_all_set(self):
        axis = "Filter({[d].[d].[(All)].Members}, [Measures].[m] > 0)"

        assert strip_all_level_sets(axis) == axis

    def test_malformed_all_captions_are_not_stripped(self):
        axis = (
            "CrossJoin({[d].[d].[((All))].Members}, "
            "{[e].[e].[All)].Members})"
        )

        assert strip_all_level_sets(axis) == axis
