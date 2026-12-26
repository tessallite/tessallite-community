"""FR-02: XMLA cell lookup must use member keys, not display captions.

After _normalize_member_captions rewrites a member's caption to the
display-column value, _build_real_cell_data and _build_flat_column_positions
use those captions to match against raw result rows. Raw rows carry the
original key values, so a caption that differs from its key produces empty
cells or cross-assigned values.

The fix changes all lookup sites to use member["key"] (which is never
rewritten) instead of member["caption"].

Acceptance cases:
  1. key != caption -- correct values returned (not empty)
  2. exchanged captions -- values stay attached to correct keys
  3. same caption on different keys -- values remain distinct
  4. control: caption == key -- no regression
"""
import re
from src.dax.member_uname import member_key_identity
from src.dax.mdx_execute import (
    _build_real_cell_data,
    _build_flat_column_positions,
    _build_existing_axis_tuples,
    _build_subtotal_cell_data,
    _normalize_member_captions,
)


def _make_dim_member(hier, key, caption=None, lname=None):
    caption = caption if caption is not None else key
    lname = lname or f"{hier}.[{hier.strip('[]')}]"
    return {
        "hierarchy": hier,
        "uname": f"{hier}.[{key}]",
        "name": key,
        "key": key,
        "caption": caption,
        "lname": lname,
        "lnum": "1",
        "parent": "",
        "has_children": False,
        "member_type": 1,
    }


def _make_measure_member(name):
    return {
        "hierarchy": "[Measures]",
        "uname": f"[Measures].[{name}]",
        "name": name,
        "key": name,
        "caption": name,
        "lname": "[Measures]",
        "lnum": "0",
        "parent": "",
        "has_children": False,
    }


def _extract_cell_values(xml):
    """Extract (ordinal, value) pairs from CellData XML."""
    cells = []
    for m in re.finditer(
        r'<Cell CellOrdinal="(\d+)">'
        r'<Value[^>]*>([^<]*)</Value>',
        xml,
    ):
        ordinal = int(m.group(1))
        raw = m.group(2)
        try:
            val = float(raw)
        except ValueError:
            val = raw
        cells.append((ordinal, val))
    return cells


class TestBuildRealCellDataUsesKey:
    """_build_real_cell_data must look up result rows by key, not caption."""

    def test_key_differs_from_caption_returns_correct_values(self):
        """When caption is rewritten, cell values must still resolve."""
        rows = [
            {"channel": "1", "revenue": 100},
            {"channel": "2", "revenue": 200},
        ]
        col_members = [_make_measure_member("revenue")]
        row_members = [
            _make_dim_member("[channel]", key="1", caption="Online"),
            _make_dim_member("[channel]", key="2", caption="Retail"),
        ]

        xml = _build_real_cell_data(
            col_hierarchies=["[Measures]"],
            col_members=col_members,
            row_hierarchies=["[channel].[channel]"],
            row_members=row_members,
            measure_cols=["revenue"],
            slicer_measure=None,
            rows=rows,
            dim_cols=["channel"],
        )

        cells = _extract_cell_values(xml)
        values = [v for _, v in sorted(cells)]
        assert values == [100.0, 200.0], (
            f"Expected [100, 200] but got {values} -- cell lookup used caption "
            f"instead of key"
        )

    def test_exchanged_captions_do_not_swap_values(self):
        """Key=1/caption=2 and key=2/caption=1 must not cross-assign."""
        rows = [
            {"channel": "1", "revenue": 100},
            {"channel": "2", "revenue": 200},
        ]
        col_members = [_make_measure_member("revenue")]
        row_members = [
            _make_dim_member("[channel]", key="1", caption="2"),
            _make_dim_member("[channel]", key="2", caption="1"),
        ]

        xml = _build_real_cell_data(
            col_hierarchies=["[Measures]"],
            col_members=col_members,
            row_hierarchies=["[channel].[channel]"],
            row_members=row_members,
            measure_cols=["revenue"],
            slicer_measure=None,
            rows=rows,
            dim_cols=["channel"],
        )

        cells = _extract_cell_values(xml)
        values = [v for _, v in sorted(cells)]
        assert values == [100.0, 200.0], (
            f"Expected [100, 200] but got {values} -- values were swapped by "
            f"caption cross-assignment"
        )

    def test_same_caption_different_keys_remain_distinct(self):
        """Two members with different keys but the same caption must
        resolve their own values, not collapse."""
        rows = [
            {"channel": "ONLINE", "revenue": 100},
            {"channel": "RETAIL", "revenue": 200},
        ]
        col_members = [_make_measure_member("revenue")]
        row_members = [
            _make_dim_member("[channel]", key="ONLINE", caption="Sales Channel"),
            _make_dim_member("[channel]", key="RETAIL", caption="Sales Channel"),
        ]

        xml = _build_real_cell_data(
            col_hierarchies=["[Measures]"],
            col_members=col_members,
            row_hierarchies=["[channel].[channel]"],
            row_members=row_members,
            measure_cols=["revenue"],
            slicer_measure=None,
            rows=rows,
            dim_cols=["channel"],
        )

        cells = _extract_cell_values(xml)
        values = [v for _, v in sorted(cells)]
        assert values == [100.0, 200.0]

    def test_caption_equals_key_no_regression(self):
        """Standard case: caption == key. Must continue working."""
        rows = [
            {"channel": "Online", "revenue": 100},
            {"channel": "Retail", "revenue": 200},
        ]
        col_members = [_make_measure_member("revenue")]
        row_members = [
            _make_dim_member("[channel]", key="Online"),
            _make_dim_member("[channel]", key="Retail"),
        ]

        xml = _build_real_cell_data(
            col_hierarchies=["[Measures]"],
            col_members=col_members,
            row_hierarchies=["[channel].[channel]"],
            row_members=row_members,
            measure_cols=["revenue"],
            slicer_measure=None,
            rows=rows,
            dim_cols=["channel"],
        )

        cells = _extract_cell_values(xml)
        values = [v for _, v in sorted(cells)]
        assert values == [100.0, 200.0]

    def test_column_axis_key_differs_from_caption(self):
        """Dimension on columns axis with key != caption."""
        rows = [
            {"channel": "1", "revenue": 100},
            {"channel": "2", "revenue": 200},
        ]
        col_members = [
            _make_dim_member("[channel]", key="1", caption="Online"),
            _make_dim_member("[channel]", key="2", caption="Retail"),
        ]
        row_members = [_make_measure_member("revenue")]

        xml = _build_real_cell_data(
            col_hierarchies=["[channel].[channel]"],
            col_members=col_members,
            row_hierarchies=["[Measures]"],
            row_members=row_members,
            measure_cols=["revenue"],
            slicer_measure=None,
            rows=rows,
            dim_cols=["channel"],
        )

        cells = _extract_cell_values(xml)
        values = [v for _, v in sorted(cells)]
        assert values == [100.0, 200.0]


class TestBuildFlatColumnPositionsUsesKey:
    """_build_flat_column_positions must use key for position entries."""

    def test_single_flat_hierarchy_uses_key(self):
        col_members = [
            _make_dim_member("[channel]", key="1", caption="Online"),
            _make_dim_member("[channel]", key="2", caption="Retail"),
        ]
        result = _build_flat_column_positions(
            col_hierarchies=["[channel].[channel]"],
            col_members=col_members,
            measure_cols=["revenue"],
            slicer_measure="revenue",
        )
        assert result is not None
        _, flat_dims, entries = result
        combos = [combo for combo, _ in entries]
        assert combos == [(member_key_identity("1"),), (member_key_identity("2"),)], (
            f"Expected key-based combos [('1',), ('2',)] but got {combos}"
        )

    def test_all_coordinate_does_not_require_a_source_key(self):
        """Bug-11822: All is a structural column coordinate, not a source key."""
        member = _make_dim_member("[Date].[Date]", key="All")
        _, dims, positions = _build_flat_column_positions(
            ["[Date].[Date]"], [member], ["revenue"], "revenue",
        )
        assert dims == []
        assert positions == [((), "revenue")]
        cells = _build_subtotal_cell_data(
            rows=[{"revenue": 100}], col_members=[member], measure_cols=["revenue"],
            slicer_measure="revenue", col_positions=positions, col_flat_dims=dims,
        )
        assert _extract_cell_values(cells) == [(0, 100.0)]

    def test_all_coordinate_crossjoined_with_real_keys_keeps_values(self):
        members = [_make_dim_member("[Date].[Date]", key="All"),
                   _make_dim_member("[channel].[channel]", key="1", caption="Online"),
                   _make_dim_member("[channel].[channel]", key="2", caption="Retail"),
                   _make_measure_member("revenue")]
        tuples, dims, positions = _build_flat_column_positions(
            ["[Date].[Date]", "[channel].[channel]", "[Measures]"], members, ["revenue"], None,
        )
        assert dims == ["channel"]
        assert positions == [((member_key_identity("1"),), "revenue"), ((member_key_identity("2"),), "revenue")]
        assert all(t[0]["uname"] == "[Date].[Date].[All]" for t in tuples)

    def test_all_like_data_key_still_matches_its_source_key(self):
        from src.dax.member_uname import canonical_member_uname

        member = _make_dim_member("[channel].[channel]", key="All")
        member["uname"] = canonical_member_uname("[channel].[channel]", "channel", ["All"], is_multi_level=False)
        _, dims, positions = _build_flat_column_positions(
            ["[channel].[channel]"], [member], ["revenue"], "revenue",
        )
        assert dims == ["channel"]
        assert positions == [((member_key_identity("All"),), "revenue")]


class TestSubtotalCellDataWithFlatPositions:
    """_build_subtotal_cell_data with col_positions must match by key."""

    def test_flat_positions_match_by_key_not_caption(self):
        rows = [
            {"channel": "1", "revenue": 100},
            {"channel": "2", "revenue": 200},
        ]
        col_positions = [
            ((member_key_identity("1"),), "revenue"),
            ((member_key_identity("2"),), "revenue"),
        ]

        xml = _build_subtotal_cell_data(
            rows=rows,
            col_members=[_make_measure_member("revenue")],
            measure_cols=["revenue"],
            slicer_measure=None,
            col_positions=col_positions,
            col_flat_dims=["channel"],
        )

        cells = _extract_cell_values(xml)
        values = [v for _, v in sorted(cells)]
        assert values == [100.0, 200.0]


def test_null_empty_and_literal_blank_members_keep_independent_cells():
    from src.dax.member_uname import canonical_member_uname

    values = [None, "", "(blank)"]
    rows = [
        {"region": value, "revenue": total}
        for value, total in zip(values, [10, 20, 30])
    ]
    members = [
        {
            "hierarchy": "[region].[region]",
            "uname": canonical_member_uname("[region].[region]", "region", [value], is_multi_level=False),
            "name": "(blank)" if value is None or value == "" else value,
            "key": value,
            "caption": "(blank)" if value is None or value == "" else value,
            "lname": "[region].[region]",
            "lnum": "1",
            "parent": "",
            "member_type": 1,
        }
        for value in values
    ]
    xml = _build_real_cell_data(
        col_hierarchies=["[Measures]"],
        col_members=[_make_measure_member("revenue")],
        row_hierarchies=["[region].[region]"],
        row_members=members,
        measure_cols=["revenue"], slicer_measure=None, rows=rows,
        dim_cols=["region"],
    )
    assert _extract_cell_values(xml) == [(0, 10.0), (1, 20.0), (2, 30.0)]
    assert len({member["uname"] for member in members}) == 3


def test_multihierarchy_axis_keeps_null_empty_and_blank_member_coordinates_distinct():
    from src.dax.member_uname import canonical_member_uname

    hier = "[D].[D]"
    vals = [None, "", "(blank)"]
    members = [
        {
            "hierarchy": hier,
            "uname": canonical_member_uname(hier, "D", [value], is_multi_level=False),
            "key": value,
            "caption": "(blank)" if value in (None, "") else value,
        }
        for value in vals
    ]
    rows = [{"D": value, "E": "x"} for value in vals]
    result = _build_existing_axis_tuples(
        [hier, "[E].[E]"],
        rows,
        axis_members=members + [
            {"hierarchy": "[E].[E]", "uname": "[E].[E].[x]", "key": "x", "caption": "x"}
        ],
    )
    assert result is not None
    assert len(result) == 3
    assert [row[0]["key"] for row in result] == vals
    assert len({row[0]["uname"] for row in result}) == 3


def test_evid_xmla_02_real_hierarchy_paths_preserve_typed_coordinates_and_cell_values():
    from src.dax.member_uname import canonical_member_uname
    from src.dax.mdx_execute import _hierarchy_level_key_paths

    hierarchy = "[Calendar].[Calendar]"
    dimensions = [
        {"name": "Year", "source_column_id": "year-key"},
        {"name": "Month", "source_column_id": "month-key"},
    ]
    definitions = [{
        "name": "Calendar",
        "levels": [
            {"name": "Year", "ordinal": 0, "key_attribute_source": "physical_column", "key_attribute_id": "year-key"},
            {"name": "Month", "ordinal": 1, "key_attribute_source": "physical_column", "key_attribute_id": "month-key"},
        ],
    }]
    rows = [
        {"Year": 2025, "Month": 4, "Revenue": 125},
        {"Year": 2026, "Month": 4, "Revenue": 225},
        {"Year": 2025, "Month": None, "Revenue": 15},
        {"Year": 2025, "Month": "", "Revenue": 25},
    ]
    paths = _hierarchy_level_key_paths(hierarchy, "Month", rows, dimensions, definitions)
    assert paths == [[2025, 4], [2026, 4], [2025, None], [2025, ""]]

    members = [{
        "hierarchy": hierarchy,
        "uname": canonical_member_uname(hierarchy, "Month", path, is_multi_level=True),
        "name": "" if path[-1] is None else str(path[-1]),
        "key": path[-1],
        "caption": "" if path[-1] is None else str(path[-1]),
        "dim_values": {"Year": path[0]},
        "lname": f"{hierarchy}.[Month]",
        "lnum": "2",
        "parent": "",
        "member_type": 1,
    } for path in paths]
    measure = _make_measure_member("Revenue")
    for row_hierarchies, row_members, col_hierarchies, col_members in (
        ([hierarchy], members, ["[Measures]"], [measure]),
        (["[Measures]"], [measure], [hierarchy], members),
    ):
        xml = _build_real_cell_data(
            col_hierarchies=col_hierarchies, col_members=col_members,
            row_hierarchies=row_hierarchies, row_members=row_members,
            measure_cols=["Revenue"], slicer_measure=None, rows=rows,
            dim_cols=["Year", "Month"],
        )
        values = [value for _, value in _extract_cell_values(xml)]
        assert values == [125.0, 225.0, 15.0, 25.0]


def test_evid_xmla_01_execute_cell_index_keeps_numeric_and_boolean_keys_distinct():
    from src.dax.mdx_execute import _build_real_cell_data
    from src.dax.member_uname import canonical_member_uname

    hierarchy = "[Account].[Account]"
    keys = [1, 0, 1.5, True, False]
    rows = [
        {"Account": key, "Revenue": float(index + 10)}
        for index, key in enumerate(keys)
    ]
    members = [
        {
            "hierarchy": hierarchy,
            "uname": canonical_member_uname(hierarchy, "Account", [key], is_multi_level=False),
            "name": str(key),
            "key": key,
            "caption": str(key),
            "lname": f"{hierarchy}.[Account]",
            "lnum": "1",
            "parent": "",
            "member_type": 1,
        }
        for key in keys
    ]
    measure = _make_measure_member("Revenue")

    for row_hierarchies, row_members, col_hierarchies, col_members in (
        ([hierarchy], members, ["[Measures]"], [measure]),
        (["[Measures]"], [measure], [hierarchy], members),
    ):
        xml = _build_real_cell_data(
            col_hierarchies=col_hierarchies, col_members=col_members,
            row_hierarchies=row_hierarchies, row_members=row_members,
            measure_cols=["Revenue"], slicer_measure=None, rows=rows,
            dim_cols=["Account"],
        )
        assert [value for _, value in _extract_cell_values(xml)] == [10.0, 11.0, 12.0, 13.0, 14.0]
