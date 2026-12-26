"""Bug-3617 (Phase 1): the full member-unique-name parser + dual-grammar matcher.

``parse_member_uname`` decomposes every MEMBER_UNIQUE_NAME grammar;
``member_filter_matches`` compares an inbound restriction against a candidate
member, accepting BOTH the canonical key form and the legacy caption form.
"""
from __future__ import annotations

import pytest

from src.dax.member_uname import member_filter_matches, parse_member_uname, escape_member_key, unescape_member_key, member_key_paths_equal, member_key_identity

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------
# parse_member_uname
# --------------------------------------------------------------------------


def test_parse_measure():
    assert parse_member_uname("[Measures].[fee_amount]") == (
        "[Measures]", None, "measure", ["fee_amount"],
    )


def test_parse_canonical_full_path():
    assert parse_member_uname("[D].[H].[Month].&[2025]&[4]") == (
        "[D].[H]", "Month", "key", ["2025", "4"],
    )


def test_parse_canonical_single_key():
    assert parse_member_uname("[D].[H].[Year].&[2025]") == (
        "[D].[H]", "Year", "key", ["2025"],
    )


def test_parse_caption_form():
    assert parse_member_uname("[D].[H].[4]") == (
        "[D].[H]", None, "caption", ["4"],
    )


def test_parse_all_member_both_forms():
    assert parse_member_uname("[D].[H].[All]") == ("[D].[H]", None, "all", [])
    assert parse_member_uname("[D].[H].[(All)]") == ("[D].[H]", None, "all", [])


def test_parse_escaped_key():
    # ``]]`` in a key is unescaped to a single ``]``.
    hier, level, grammar, path = parse_member_uname("[D].[H].[Lvl].&[a]]b]")
    assert grammar == "key"
    assert path == ["a]b"]


def test_bug_9806_preserves_key_spaces_and_escaped_closing_brackets():
    assert parse_member_uname(
        "[D].[H].[Lvl].&[  A]]B  ]"
    ) == ("[D].[H]", "Lvl", "key", ["  A]B  "])


def test_bug_9806_trims_only_outer_wire_whitespace():
    from src.dax.member_uname import parse_member_keys

    assert parse_member_keys("  &[  A  ]  ") == ["  A  "]
    assert parse_member_keys("  [  caption  ]  ") == ["  caption  "]


def test_bug_9806_matching_uses_preserved_key_content_exactly():
    member = "[D].[H].[Lvl].&[  A]]B  ]"
    assert member_filter_matches(
        member,
        candidate_hier_bracket="[D].[H]",
        candidate_level_name="Lvl",
        candidate_key_path=["  A]B  "],
    )
    assert not member_filter_matches(
        member,
        candidate_hier_bracket="[D].[H]",
        candidate_level_name="Lvl",
        candidate_key_path=["A]B"],
    )


def test_parse_invalid():
    assert parse_member_uname("garbage")[2] == "invalid"
    assert parse_member_uname("")[2] == "invalid"
    assert parse_member_uname(None)[2] == "invalid"


# --------------------------------------------------------------------------
# member_filter_matches — canonical input requires exact full-path equality
# --------------------------------------------------------------------------


def test_canonical_full_path_disambiguates_2025_vs_2026():
    # Inbound canonical month-4-of-2025 matches the 2025 candidate only.
    f = "[D].[H].[Month].&[2025]&[4]"
    assert member_filter_matches(
        f, candidate_hier_bracket="[D].[H]", candidate_level_name="Month",
        candidate_key_path=["2025", "4"],
    )
    assert not member_filter_matches(
        f, candidate_hier_bracket="[D].[H]", candidate_level_name="Month",
        candidate_key_path=["2026", "4"],
    )


def test_canonical_rejects_wrong_hierarchy():
    assert not member_filter_matches(
        "[D].[H].[Month].&[2025]&[4]",
        candidate_hier_bracket="[X].[Y]", candidate_level_name="Month",
        candidate_key_path=["2025", "4"],
    )


def test_canonical_rejects_level_mismatch():
    assert not member_filter_matches(
        "[D].[H].[Month].&[2025]&[4]",
        candidate_hier_bracket="[D].[H]", candidate_level_name="Day",
        candidate_key_path=["2025", "4"],
    )


# Metadata names are case-insensitive; source identity paths are not.
def test_canonical_casefolds_metadata_but_not_source_key_path():
    member = "[dimensions].[geography].[city].&[GB]&[London]"
    assert member_filter_matches(
        member, candidate_hier_bracket="[Dimensions].[Geography]",
        candidate_level_name="City", candidate_key_path=["GB", "London"],
    )
    assert not member_filter_matches(
        member, candidate_hier_bracket="[Dimensions].[Geography]",
        candidate_level_name="City", candidate_key_path=["GB", "london"],
    )
    assert not member_filter_matches(
        "[dimensions].[geography].[county].&[GB]&[London]",
        candidate_hier_bracket="[Dimensions].[Geography]",
        candidate_level_name="City", candidate_key_path=["GB", "London"],
    )


# --------------------------------------------------------------------------
# member_filter_matches — caption input is the legacy ambiguous fallback
# --------------------------------------------------------------------------


def test_caption_matches_any_same_caption_member():
    # Legacy caption form "[D].[H].[4]" matches BOTH month-4s (ambiguous, by design).
    f = "[D].[H].[4]"
    assert member_filter_matches(
        f, candidate_hier_bracket="[D].[H]", candidate_level_name="Month",
        candidate_key_path=["2025", "4"], candidate_caption="4",
    )
    assert member_filter_matches(
        f, candidate_hier_bracket="[D].[H]", candidate_level_name="Month",
        candidate_key_path=["2026", "4"], candidate_caption="4",
    )


def test_caption_matches_on_deepest_key_when_no_caption_supplied():
    assert member_filter_matches(
        "[D].[H].[4]", candidate_hier_bracket="[D].[H]",
        candidate_level_name="Month", candidate_key_path=["2025", "4"],
    )


def test_caption_matches_distinct_caption_vs_key():
    # caption "April" matches a candidate whose caption is April though key is 4.
    assert member_filter_matches(
        "[D].[H].[April]", candidate_hier_bracket="[D].[H]",
        candidate_level_name="Month", candidate_key_path=["2025", "4"],
        candidate_caption="April",
    )


def test_caption_no_match_when_neither_caption_nor_key():
    assert not member_filter_matches(
        "[D].[H].[99]", candidate_hier_bracket="[D].[H]",
        candidate_level_name="Month", candidate_key_path=["2025", "4"],
        candidate_caption="4",
    )


# --------------------------------------------------------------------------
# non-matching grammars
# --------------------------------------------------------------------------


def test_all_and_measure_and_empty_do_not_match_data_candidates():
    for f in ("[D].[H].[All]", "[Measures].[x]", "", None):
        assert not member_filter_matches(
            f, candidate_hier_bracket="[D].[H]", candidate_level_name="Month",
            candidate_key_path=["2025", "4"], candidate_caption="4",
        )


def test_typed_scalar_member_names_round_trip_without_blank_collisions():
    from src.dax.member_uname import canonical_member_uname

    values = [None, "", "(blank)"]
    names = [
        canonical_member_uname("[D].[H]", "H", [value], is_multi_level=False)
        for value in values
    ]
    assert len(set(names)) == len(values)
    assert [parse_member_uname(name)[3][0] for name in names] == values


def test_reserved_typed_key_prefix_is_escaped_reversibly():
    from src.dax.member_uname import canonical_member_uname

    source = "~TessalliteKey:v1:s:literal"
    name = canonical_member_uname("[D].[H]", "H", [source], is_multi_level=False)
    assert parse_member_uname(name)[3] == [source]


def test_typed_member_selection_reaches_independent_filter_values_and_null_predicate():
    from src.dax.member_uname import canonical_member_uname
    from src.dax.xmla_server import _build_where_sql_clauses, _mdx_extract_where_filters

    names = [
        canonical_member_uname("[Region].[Region]", "Region", [value], is_multi_level=False)
        for value in (None, "", "(blank)")
    ]
    filters = _mdx_extract_where_filters("WHERE {" + ", ".join(names) + "}", {"Region"})
    assert filters == {"Region": [None, "", "(blank)"]}
    clauses = _build_where_sql_clauses(filters, lambda value: f"\"{value}\"")
    quote = chr(39)
    assert clauses == [f"(\"Region\" IS NULL OR \"Region\" IN ({quote}{quote}, {quote}(blank){quote}))"]


@pytest.mark.parametrize(("value", "expected_grammar"), [
    (1, "key"), (0, "key"), (1.5, "key"), (True, "key"), (False, "key"),
    ("1", "key"), ("true", "key"), ("null", "key"), ("[1]", "key"), ("ordinary", "caption"),
])
def test_flat_member_names_round_trip_exactly(value, expected_grammar):
    from src.dax.member_uname import canonical_member_uname, is_all_member_token

    name = canonical_member_uname("[D].[H]", "H", [value], is_multi_level=False)
    hierarchy, level, grammar, decoded = parse_member_uname(name)
    assert (hierarchy, level, grammar) == ("[D].[H]", None, expected_grammar)
    assert len(decoded) == 1
    assert type(decoded[0]) is type(value)
    assert decoded[0] == value
    assert member_filter_matches(
        name, candidate_hier_bracket="[D].[H]", candidate_level_name="H",
        candidate_key_path=[value], candidate_caption=str(value),
    )
    assert not is_all_member_token(value)


@pytest.mark.parametrize("selected", [None, "", "(blank)"])
@pytest.mark.parametrize("candidate", [None, "", "(blank)"])
def test_evid_xmla_03_typed_blank_restrictions_match_only_their_key(selected, candidate):
    from src.dax.member_uname import canonical_member_uname

    name = canonical_member_uname("[D].[H]", "H", [selected], is_multi_level=False)
    assert member_filter_matches(
        name, candidate_hier_bracket="[D].[H]", candidate_level_name="H",
        candidate_key_path=[candidate], candidate_caption="(blank)",
    ) is (selected == candidate)


@pytest.mark.parametrize("tree_op", [1, 2, 4, 8, 16, 32])
def test_evid_numeric_legacy_and_typed_member_restrictions_match_all_tree_ops(tree_op):
    from src.dax.cube_model import hierarchy_unique_name_for
    from src.dax.member_uname import canonical_member_uname
    from src.dax.mdschema import _rows_members

    dimension = {
        "name": "Calendar", "source": "hierarchy",
        "levels": [
            {"name": "Year", "ordinal": 0, "data_type": "INTEGER"},
            {"name": "Month", "ordinal": 1, "data_type": "INTEGER"},
        ],
    }
    hierarchy = hierarchy_unique_name_for(dimension)
    old_reference = f"{hierarchy}.[Month].&[2025]&[4]"
    new_reference = canonical_member_uname(
        hierarchy, "Month", [2025, 4], is_multi_level=True,
    )
    data = {"Calendar": {"members_by_level": {
        "0": [{"name": 2025, "key": 2025, "value": 2025,
                "key_path": [2025], "value_path": [2025], "parent": ""}],
        "1": [
            {"name": 4, "key": 4, "value": 4, "caption": "April 2025",
             "key_path": [2025, 4], "value_path": [2025, 4], "parent": "2025"},
            {"name": 5, "key": 5, "value": 5, "key_path": [2025, 5],
             "value_path": [2025, 5], "parent": "2025"},
            {"name": 4, "key": 4, "value": 4, "key_path": [2026, 4],
             "value_path": [2026, 4], "parent": "2026"},
        ],
    }}}

    def rows(reference):
        return _rows_members(
            catalog="demo", measures=[], dimensions=[dimension],
            restrictions={
                "HIERARCHY_UNIQUE_NAME": [hierarchy],
                "MEMBER_UNIQUE_NAME": [reference], "TREE_OP": [str(tree_op)],
            }, member_data=data,
        )

    old_rows = rows(old_reference)
    new_rows = rows(new_reference)
    assert [row["MEMBER_UNIQUE_NAME"] for row in old_rows] == [
        row["MEMBER_UNIQUE_NAME"] for row in new_rows
    ]
    names = {row["MEMBER_NAME"] for row in old_rows}
    expected = {1: set(), 2: {"2025"}, 4: {"4", "5"},
                8: {"4"}, 16: set(), 32: {"2025", "All"}}
    assert names == expected[tree_op]


def test_legacy_numeric_reference_requires_one_visible_key():
    from src.dax.cube_model import hierarchy_unique_name_for
    from src.dax.member_uname import AmbiguousMemberKeyPath, canonical_member_uname
    from src.dax.mdschema import _rows_members

    dimension = {
        "name": "Year", "source": "hierarchy",
        "levels": [{"name": "Year", "ordinal": 0, "data_type": "INTEGER"}],
    }
    hierarchy = hierarchy_unique_name_for(dimension)
    data = {"Year": {"members_by_level": {"0": [
        {"name": 2025, "key": 2025, "value": 2025,
         "key_path": [2025], "value_path": [2025], "parent": ""},
        {"name": "2025", "key": "2025", "value": "2025",
         "key_path": ["2025"], "value_path": ["2025"], "parent": ""},
    ]}}}

    def members(reference):
        return _rows_members(
            catalog="demo", measures=[], dimensions=[dimension],
            restrictions={"HIERARCHY_UNIQUE_NAME": [hierarchy],
                          "MEMBER_UNIQUE_NAME": [reference]},
            member_data=data,
        )

    old = f"{hierarchy}.[Year].&[2025]"
    typed_numeric = canonical_member_uname(hierarchy, "Year", [2025], is_multi_level=True)
    with pytest.raises(AmbiguousMemberKeyPath):
        members(old)
    assert members(f"{hierarchy}.[Unknown].&[2025]") == []
    assert [row["MEMBER_KEY"] for row in members(typed_numeric)] == [2025]
    text_dimension = {
        **dimension, "levels": [{"name": "Year", "ordinal": 0, "data_type": "TEXT"}],
    }
    text_hierarchy = hierarchy_unique_name_for(text_dimension)
    text_only = {"Year": {"members_by_level": {"0": [data["Year"]["members_by_level"]["0"][1]]}}}
    text_rows = _rows_members(
        catalog="demo", measures=[], dimensions=[text_dimension],
        restrictions={"HIERARCHY_UNIQUE_NAME": [text_hierarchy],
                      "MEMBER_UNIQUE_NAME": [f"{text_hierarchy}.[Year].&[2025]"]},
        member_data=text_only,
    )
    assert [row["MEMBER_KEY"] for row in text_rows] == ["2025"]


def test_evid_xmla_03_mdschema_members_restriction_returns_only_null_key():
    from src.dax.cube_model import hierarchy_unique_name_for
    from src.dax.member_uname import canonical_member_uname
    from src.dax.mdschema import _rows_members

    dimension = {"name": "H"}
    hierarchy = hierarchy_unique_name_for(dimension)
    name = canonical_member_uname(hierarchy, "H", [None], is_multi_level=False)
    rows = _rows_members(
        catalog="m", measures=[],
        dimensions=[dimension],
        restrictions={"HIERARCHY_UNIQUE_NAME": [hierarchy], "MEMBER_UNIQUE_NAME": [name]},
        member_data={"H": {"members": [
            {"name": "(blank)", "key": "", "value": None, "caption": "(blank)"},
            {"name": "(blank)", "key": "", "value": "", "caption": "(blank)"},
            {"name": "(blank)", "key": "(blank)", "value": "(blank)", "caption": "(blank)"},
        ]}},
    )
    assert len(rows) == 1
    assert rows[0]["MEMBER_KEY"] is None
    assert rows[0]["MEMBER_UNIQUE_NAME"] == name


def test_structured_member_path_identity_is_typed():
    assert not member_key_paths_equal([{"flag": True}], [{"flag": 1}])
    assert not member_key_paths_equal([[True]], [[1]])
    assert not member_key_paths_equal([{"flag": 1}], [{"flag": "1"}])
    assert member_key_paths_equal([{"flag": True}], [{"flag": True}])


def test_structured_member_key_is_canonical_and_reversible():
    left = {"z": [True, None], "a": {"v": 1}}
    right = {"a": {"v": 1}, "z": [True, None]}
    assert escape_member_key(left) == escape_member_key(right)
    assert unescape_member_key(escape_member_key(left)) == left
    assert member_key_identity(left) == member_key_identity(right)
