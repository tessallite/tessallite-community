"""Bug-10150 — Excel's member-resolution probe must resolve, not return NULL.

Every Excel cube function sends a second Execute that asks the server to confirm
the member exists. Before this guard the gateway answered all three cells NULL,
Excel read that as "member does not exist", and the number it had just received
was replaced by ``#N/A``.

The negative half matters as much as the positive half: the new classifier runs
BEFORE every existing one, so a Show-Values-As or arithmetic member it wrongly
claimed would stop returning its number and start returning an identity string.
"""
from __future__ import annotations

import pytest

from src.dax.mdx_calc_members import evaluate_calc_members, parse_calc_members
from src.dax.mdx_member_metadata import (
    build_member_metadata_resolver,
    classify_member_metadata,
)
from src.dax.member_uname import escape_member_key


class _WithMember:
    """Minimal stand-in for the parser's WithMemberDef."""

    def __init__(self, name: str, expression: str):
        self.name = name
        self.expression = expression
        self.properties: dict[str, str] = {}


MEASURES = [
    {"name": "base_amount", "display_name": "Base Amount"},
    {"name": "txn_count", "default_agg": "count"},
    {"name": "internal_only", "display_name": "Internal", "is_hidden": True},
]
DIMENSIONS = [{"name": "account_type"}]


@pytest.fixture()
def resolver():
    # Lane 15.2 replaces the member resolver's hidden predicate: its input is
    # now the router-bound catalogue, so the business fixture excludes the
    # technical-only measure before resolution.
    return build_member_metadata_resolver(
        MEASURES[:2], DIMENSIONS, [],
        verified_members={"[account_type].[account_type].&[Retail]": {
            "uname": "[Dimensions].[account_type].[Retail]",
            "caption": "Retail",
            "level_uname": "[Dimensions].[account_type].[account_type]",
        }},
    )


# --------------------------------------------------------------------------
# The exact statement Excel sent this gateway (captured from infra-gateway-1).
# --------------------------------------------------------------------------

EXCEL_PROBE = [
    ("[Measures].[XL_SD0]",
     'strtomember("[Measures].[base_amount]").UniqueName'),
    ("[Measures].[XL_SD1]",
     'strtomember("[Measures].[base_amount]").properties("caption")'),
    ("[Measures].[XL_SD2]",
     '{strtomember("[Measures].[base_amount]")}.item(0).item(0).level.UniqueName'),
]


def test_excel_probe_resolves_every_cell(resolver):
    """All three probe cells carry a value. A single NULL renders #N/A."""
    members = parse_calc_members([_WithMember(n, e) for n, e in EXCEL_PROBE])
    assert [m.calc_type for m in members] == ["member_metadata"] * 3

    rows = evaluate_calc_members(
        members, [{"base_amount": 180720566.17}], ["base_amount"], [],
        measures_meta=MEASURES,
        member_metadata_resolver=resolver,
    )

    assert rows[0]["XL_SD0"] == "[Measures].[base_amount]"
    assert rows[0]["XL_SD1"] == "Base Amount"
    # Bug-10154: the Measures LEVEL, as SSAS answers it -- not the hierarchy.
    assert rows[0]["XL_SD2"] == "[Measures].[MeasuresLevel]"


@pytest.mark.parametrize("expression", [
    '[Measures].[base_amount].Properties(CAPTION)',
    'StrToMember("[Measures].[base_amount]").Properties(CAPTION)',
])
def test_bug10687_direct_and_wrapped_properties_resolve_visible_caption(
    resolver, expression,
):
    members = parse_calc_members([
        _WithMember("[Measures].[ReviewCaption]", expression),
    ])
    assert members[0].calc_type == "member_metadata"

    rows = evaluate_calc_members(
        members, [{"base_amount": 1.0}], ["base_amount"], [],
        measures_meta=MEASURES,
        member_metadata_resolver=resolver,
    )

    assert rows[0]["ReviewCaption"] == "Base Amount"


def test_probe_answers_even_when_the_statement_returned_no_rows(resolver):
    """A metadata-only probe need not touch the fact table."""
    members = parse_calc_members([_WithMember(n, e) for n, e in EXCEL_PROBE])
    rows = evaluate_calc_members(
        members, [], [], [],
        measures_meta=MEASURES,
        member_metadata_resolver=resolver,
    )
    assert len(rows) == 1
    assert rows[0]["XL_SD0"] == "[Measures].[base_amount]"


def test_level_unique_name_matches_what_mdschema_publishes(resolver):
    """Excel compares the answer against the catalogue it already cached.

    ``mdschema`` publishes the Measures level as LEVEL_UNIQUE_NAME
    ``[Measures].[MeasuresLevel]`` (the SSAS name, Bug-10154) and LEVEL_NAME
    ``MeasuresLevel``; answering anything else would make Excel reject a member
    that does exist.
    """
    from src.dax.mdschema import _rows_levels

    published = next(
        r["LEVEL_UNIQUE_NAME"] for r in _rows_levels("c", [], {})
        if r["HIERARCHY_UNIQUE_NAME"] == "[Measures]"
    )
    assert resolver("[Measures].[base_amount]", "level_uname") == published
    assert published == "[Measures].[MeasuresLevel]"
    assert resolver("[Measures].[base_amount]", "level_name") == "MeasuresLevel"
    assert resolver("[Measures].[base_amount]", "hierarchy_uname") == "[Measures]"


# --------------------------------------------------------------------------
# Fail closed — never confirm a member the catalogue denies.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("uname", [
    "[Measures].[no_such_measure]",
    "[Measures].[internal_only]",       # hidden: absent from MDSCHEMA_MEASURES
    "[no_such_dim].[no_such_dim].&[x]",
    "not a member reference",
])
def test_unknown_or_hidden_members_stay_unresolved(resolver, uname):
    for prop in ("uname", "name", "caption", "level_uname"):
        assert resolver(uname, prop) is None, f"{uname} leaked a {prop}"


def test_technical_catalogue_resolves_its_advertised_hidden_measure():
    """R7-02: technical Discover and Execute expose the same measure surface."""
    resolve = build_member_metadata_resolver(
        MEASURES,
        DIMENSIONS,
        [],
        include_hidden_measures=True,
    )

    assert resolve("[Measures].[internal_only]", "uname") == (
        "[Measures].[internal_only]"
    )
    assert resolve("[Measures].[internal_only]", "caption") == "Internal"
    assert resolve("[Measures].[not_authorized]", "uname") is None


def test_unresolvable_member_yields_null_not_a_fault(resolver):
    """A member the persona cannot see must produce #N/A, never a 500."""
    members = parse_calc_members([
        _WithMember("[Measures].[XL_SD0]",
                    'strtomember("[Measures].[internal_only]").UniqueName'),
    ])
    rows = evaluate_calc_members(
        members, [{"base_amount": 1.0}], ["base_amount"], [],
        measures_meta=MEASURES,
        member_metadata_resolver=resolver,
    )
    assert rows[0]["XL_SD0"] is None


def test_a_raising_resolver_does_not_fault_the_statement():
    def boom(_uname, _prop):
        raise RuntimeError("catalogue unavailable")

    members = parse_calc_members([_WithMember(n, e) for n, e in EXCEL_PROBE])
    rows = evaluate_calc_members(
        members, [{"base_amount": 1.0}], ["base_amount"], [],
        measures_meta=MEASURES,
        member_metadata_resolver=boom,
    )
    assert rows[0]["XL_SD0"] is None


def test_no_resolver_supplied_is_null_not_a_crash():
    members = parse_calc_members([_WithMember(n, e) for n, e in EXCEL_PROBE])
    rows = evaluate_calc_members(
        members, [{"base_amount": 1.0}], ["base_amount"], [],
        measures_meta=MEASURES,
    )
    assert rows[0]["XL_SD0"] is None


# --------------------------------------------------------------------------
# Identity forms.
# --------------------------------------------------------------------------

def test_dimension_member_identity_is_returned_in_wire_form(resolver):
    """Unique names ARRIVE internal and must be ANSWERED in the wire form.

    ``xmla_server._statement_wire_to_internal`` rewrites the whole statement,
    string literals included, so the probe reaches us naming
    ``[account_type].[account_type]``. Excel only recognises the grouped wire
    name ``[Dimensions].[account_type]`` that MDSCHEMA advertised.
    """
    internal = "[account_type].[account_type].&[Retail]"
    assert resolver(internal, "uname") == "[Dimensions].[account_type].[Retail]"
    assert resolver(internal, "hierarchy_uname") == "[Dimensions].[account_type]"
    assert resolver(internal, "caption") == "Retail"
    # A flat attribute has exactly one data level, so the level is unambiguous.
    assert resolver(internal, "level_uname") == (
        "[Dimensions].[account_type].[account_type]"
    )


def test_multi_level_hierarchy_addressed_by_key_alone_stays_ambiguous():
    """Two levels and no level name: refuse rather than guess the wrong one."""
    resolve = build_member_metadata_resolver(
        MEASURES,
        [{"name": "geo", "levels": [{"name": "country", "ordinal": 0},
                                    {"name": "city", "ordinal": 1}]}],
        [],
    )
    assert resolve("[geo].[geo].&[FR]", "level_uname") is None
    assert resolve("[geo].[geo].&[FR]", "uname") is None


def test_all_member_resolves_to_the_published_all_level():
    resolve = build_member_metadata_resolver(MEASURES, DIMENSIONS, [])
    assert resolve("[account_type].[account_type].[All]", "level_uname") == (
        "[Dimensions].[account_type].[(All)]"
    )
    assert resolve("[account_type].[account_type].[All]", "name") == "All"


def test_member_probe_uses_the_returned_caption_for_a_typed_key():
    token = escape_member_key(42)
    uname = f"[account_type].[account_type].&[{token}]"
    resolve = build_member_metadata_resolver(
        MEASURES, DIMENSIONS, [],
        verified_members={uname: {
            "uname": f"[Dimensions].[account_type].[{token}]",
            "level_uname": "[Dimensions].[account_type].[account_type]",
            "caption": "Forty Two",
            "name": "42",
        }},
    )
    assert resolve(uname, "name") == "42"
    assert resolve(uname, "caption") == "Forty Two"


@pytest.mark.parametrize("expr,expected", [
    ('strtomember("[Measures].[x]").UniqueName', ("[Measures].[x]", "uname")),
    ('StrToMember("[Measures].[x]", CONSTRAINED).UniqueName',
     ("[Measures].[x]", "uname")),
    ('{strtomember("[Measures].[x]")}.item(0).item(0).level.UniqueName',
     ("[Measures].[x]", "level_uname")),
    ('[Measures].[x].UniqueName', ("[Measures].[x]", "uname")),
    ('strtomember("[Measures].[x]").properties("MEMBER_CAPTION")',
     ("[Measures].[x]", "caption")),
    ('[Measures].[x].Properties(CAPTION)',
     ("[Measures].[x]", "caption")),
    ('StrToMember("[Measures].[x]").Properties(CAPTION)',
     ("[Measures].[x]", "caption")),
    ('[Measures].[Sales]]Q].Properties("CAPTION")',
     ("[Measures].[Sales]]Q]", "caption")),
    ('StrToMember("[Measures].[Sales]]Q]").Properties("CAPTION")',
     ("[Measures].[Sales]]Q]", "caption")),
])
def test_probe_shapes_are_recognised(expr, expected):
    assert classify_member_metadata(expr) == expected


# --------------------------------------------------------------------------
# The negative half: expressions that must keep their existing behaviour.
# --------------------------------------------------------------------------

@pytest.mark.parametrize("expr", [
    # Show Values As, every supported shape.
    '[Measures].[amount] / ([Measures].[amount], [Geo].[Geo].[All])',
    '([Measures].[amount], [Time].[Time].CurrentMember.PrevMember)',
    '[Measures].[amount] - ([Measures].[amount], [Time].[Time].PrevMember)',
    'Rank([Geo].[Geo].CurrentMember, Order([Geo].[Geo].Members, [Measures].[a], BDESC))',
    '[Measures].[amount] / ([Measures].[amount], Axis(0))',
    '([Measures].[amount], [Geo].[Geo].CurrentMember.Parent)',
    # Aggregation, time intelligence, custom groups, KPIs, arithmetic.
    'Sum(YTD([Date].[Calendar].CurrentMember), [Measures].[amount])',
    'Aggregate({[Geo].[Geo].&[FR], [Geo].[Geo].&[DE]})',
    'IIF([Measures].[b] = 0, NULL, [Measures].[a] / [Measures].[b])',
    '[Measures].[a] * 1.2',
    'KPIValue("Margin")',
    # Navigation ending in .Members — a SET, not a scalar identity read.
    '[Geo].[Geo].CurrentMember.Level.Members',
    'Sum(Head([Geo].[Geo].CurrentMember.Level.Members, 5), [Measures].[amount])',
])
def test_existing_expressions_are_not_claimed(expr):
    assert classify_member_metadata(expr) is None


def test_an_arithmetic_member_still_computes_its_number(resolver):
    """End-to-end proof the new branch did not divert a real calculation."""
    members = parse_calc_members([
        _WithMember("[Measures].[Doubled]", "[Measures].[base_amount] * 2"),
    ])
    assert members[0].calc_type == "arithmetic"
    rows = evaluate_calc_members(
        members, [{"base_amount": 21.0}], ["base_amount"], [],
        measures_meta=MEASURES,
        member_metadata_resolver=resolver,
    )
    assert rows[0]["Doubled"] == 42.0


def test_unpublished_property_is_refused_rather_than_guessed():
    """We answer only properties this server actually publishes."""
    assert classify_member_metadata(
        'strtomember("[Measures].[x]").properties("CUSTOM_ROLLUP")'
    ) is None
