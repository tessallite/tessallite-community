"""Wave C #3 — MDX grammar has_error contract.

The Execute admission gate (``_parse_mdx_for_execute``) fails closed on
``root.has_error``, so the grammar's has_error signal must be RELIABLE: VALID
SSAS MDX must parse clean (has_error False) and genuinely malformed MDX must
error. This pins the committed grammar/parser.c/.so against a regeneration that
re-introduces a false positive or drops a malformed-rejection.
"""
from __future__ import annotations

import pytest

from src.dax.ts_mdx_parser import parse_mdx


def test_session_cube_preserves_declared_aliases_groups_and_member_identity():
    """Excel grouping associates a derived hierarchy with an explicit hidden
    source. Losing that association or a member key changes the population.
    """
    from src.dax.ts_mdx_parser import parse_session_cube_statement

    statement = """CREATE SESSION CUBE [Finance group] FROM [Finance]
      (MEASURE [Finance].[amount],
       DIMENSION [Finance].[Geography].[Country] HIDDEN AS _XL_GROUPING77,
       DIMENSION [Geography].[Country] NOT_RELATED_TO_FACTS FROM _XL_GROUPING77
       (LEVEL [(All)], LEVEL [Country1] GROUPING NO_PROPERTIES,
        LEVEL [Country] (PROPERTY [Caption]),
        GROUP [Country1].[Europe]] west]
          (MEMBER [Geography].[Country].&[UK],
           GROUP [Country1].[Cities]
             (MEMBER [Geography].[Country].&[FR]&[Paris]] centre])),
        DEFAULT_MEMBER AS [Geography].[Country].[(All)]))"""
    parsed = parse_session_cube_statement(statement)
    assert parsed is not None
    assert parsed.name == "[Finance group]" and parsed.sources == ("[Finance]",)
    measure, hidden, derived = parsed.parameters
    assert measure["source"] == "[Finance].[amount]"
    assert hidden["hidden"] and hidden["alias"] == "_XL_GROUPING77"
    assert derived["not_related"] and derived["from"] == hidden["alias"]
    all_level, grouped_level, leaf_level, group, default = derived["content"]
    assert all_level["name"] == "[(All)]"
    assert grouped_level["grouping"] and grouped_level["no_properties"]
    assert leaf_level["properties"] == ["[Caption]"]
    assert group["name"] == "[Country1].[Europe]] west]"
    assert [item["kind"] for item in group["content"]] == ["member", "group"]
    assert group["content"][1]["content"][0]["name"] == "[Geography].[Country].&[FR]&[Paris]] centre]"
    assert default["expression"] == "[Geography].[Country].[(All)]"
    assert not parse_mdx(statement).has_error


@pytest.mark.parametrize("statement", [
    "CREATE SESSION CUBE [x] FROM [base]",
    "CREATE SESSION CUBE [x] FROM [base] (DIMENSION [base].[country] (GROUP [G] (MEMBER)))",
    "CREATE SESSION CUBE [x] FROM [base] (MEASURE [base].[amount],)",
    "CREATE SESSION CUBE [x] FROM [base] (MEASURE [base].[amount]) SELECT FROM [base]",
])
def test_incomplete_session_cube_has_no_recovered_definition(statement):
    from src.dax.ts_mdx_parser import parse_session_cube_statement

    assert parse_session_cube_statement(statement) is None
    assert parse_mdx(statement).has_error


VALID = [
    "SELECT {[Measures].[amount]} ON COLUMNS FROM [modely]",
    "// note\nSELECT {[Measures].[amount]} ON COLUMNS FROM [demo]",
    "-- note\nSELECT {[Measures].[amount]} ON COLUMNS FROM [demo]",
    "/* block */ SELECT {[Measures].[amount]} ON COLUMNS FROM [demo]",
    "/* 外 /* MEMBER [Ignored] */ inner */ SELECT {[Measures].[amount]} ON 0 FROM [demo]",
    'SELECT Filter([Geo].[Geo].Members, Left([Geo].[Geo].CurrentMember.Name, 2) = "US") '
    "ON ROWS, {[Measures].[Amount]} ON COLUMNS FROM [m]",
    "SELECT {[Measures].[base_amount]} ON COLUMNS, {[region_dim].[region_dim].Members} "
    "ON ROWS FROM (SELECT ({[city_dim].[city_dim].&[Berlin]}) ON COLUMNS FROM [m])",
    "WITH SET FS As '{[a].[a].[All]}'\nSelect {[Measures].[R]} on ROWS, "
    "Hierarchize(Generate(FS, Ascendants([a].[a].currentmember))) "
    "DIMENSION PROPERTIES PARENT_UNIQUE_NAME, MEMBER_TYPE ON COLUMNS FROM [m]",
    "WITH MEMBER [Product].[Product].[G] AS AGGREGATE({[Product].[Product].[A], "
    "[Product].[Product].[B]}) SELECT {[Measures].[Sales]} ON COLUMNS FROM [m]",
    "WITH MEMBER [Measures].[D] AS '[Measures].[H] * 2' "
    "SELECT {[Measures].[D]} ON COLUMNS FROM [m]",
    "SELECT {Head({[a].[a].Members}, 1).Item(0)} ON 0 FROM [m]",
    "SELECT {{[a].[a].Members}.Count} ON 0 FROM [m]",
    'SELECT {StrToMember("[a].[a].&[x]").Name} ON 0 FROM [m]',
    "SELECT {Measures.[Amount]} ON 0 FROM [m]",
    "DRILLTHROUGH SELECT {[Measures].[amount]} ON COLUMNS FROM [m] "
    "WHERE ([Date].[Year].&[2025]) RETURN [Region].[City]",
    "SELECT {[Measures].[amount]} ON COLUMNS FROM [m] CELL PROPERTIES VALUE, FORMATTED_VALUE",
    # Bug-8383: a single-member slicer may omit the tuple parentheses.
    "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE [Region].[Region].[EMEA]",
    # WC3-B1: valid WHERE slicers — a KPI/STRTOSET/STRTOMEMBER function, an inline
    # @param, a nested-paren tuple, and an arithmetic slicer must all parse clean.
    'SELECT FROM [modely] WHERE (KPIValue("Net Revenue"))',
    "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE (STRTOSET(@Region, CONSTRAINED))",
    "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE (STRTOMEMBER(@Year))",
    "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE "
    "(([geo].[geo].&[US]), ([time].[time].&[2024]))",
    "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE ([Measures].[amount] * 2)",
    "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE ([geo].[geo].&[US])",
]

MALFORMED = [
    "SELECT {[Measures].[amount]} ON COLUMNS FROM",   # no cube
    "SELECT {[Measures].[amount]} ON COLUMNS",         # no FROM
    "DROP TABLE users; SELECT 1",                       # not MDX
    "SELECT {[Measures].[x]} ON 0 FROM [c] WHERE ((((",  # unbalanced
    "SELECT {[Measures].[amount]} ON",                 # dangling ON
    # WC3-B1 guardrail: a permissive WHERE must NOT under-reject a malformed slicer.
    "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE (",        # unclosed
    "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE ()",       # empty tuple
    "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE ([geo].[geo].&[US]",  # unbalanced
    "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE",          # no tuple
]


@pytest.mark.parametrize("mdx", VALID)
def test_valid_mdx_parses_clean(mdx):
    assert parse_mdx(mdx).has_error is False, mdx


@pytest.mark.parametrize("mdx", MALFORMED)
def test_malformed_mdx_has_error(mdx):
    assert parse_mdx(mdx).has_error is True, mdx


def test_calc_member_quote_delimiters_are_stripped():
    # SSAS wraps calc bodies in single quotes; the walker must strip them so the
    # evaluator sees the raw expression, not a quoted string.
    p = parse_mdx(
        "WITH MEMBER [Measures].[D] AS '[Measures].[H] * 2' "
        "SELECT {[Measures].[D]} ON COLUMNS FROM [m]"
    )
    assert p.with_members[0].expression == "[Measures].[H] * 2"


def test_multi_atom_calc_body_beginning_and_ending_with_quote_not_mangled():
    # WC3-U1: a multi-atom calc body that merely BEGINS and ENDS with a quote
    # ('pre' + [M].[X] + 'post') must be returned VERBATIM, not have its outer
    # quotes stripped (which would corrupt the expression).
    p = parse_mdx(
        "WITH MEMBER [Measures].[C] AS 'pre' + [Measures].[X] + 'post' "
        "SELECT {[Measures].[C]} ON COLUMNS FROM [m]"
    )
    assert p.with_members[0].expression == "'pre' + [Measures].[X] + 'post'"


@pytest.mark.parametrize("expression", [
    '({[D].[H].&[1],[D].[H].&[2]}).Count',
    'StrToMember("[Measures].[x]").UniqueName',
    '{StrToMember("[Measures].[x]")}.Item(0).Item(0).Level.UniqueName',
    'StrToMember("[Measures].[x]").Properties("caption")',
])
def test_bug8721_remaining_member_access_forms(expression):
    from src.dax.ts_mdx_parser import parse_mdx_expression

    assert not parse_mdx_expression(expression).has_error


def test_nested_paren_where_members_extracted():
    # WC3-B1: a nested-paren WHERE tuple parses clean AND every member reaches
    # where_members (so the drillthrough Bug-3622 fail-loud filter audit sees it).
    p = parse_mdx(
        "SELECT {[Measures].[amount]} ON 0 FROM [m] WHERE "
        "(([geo].[geo].&[US]), ([time].[time].&[2024]))"
    )
    assert p.has_error is False
    cols = {
        tuple((segment.kind, segment.text) for segment in wm.segments)
        for wm in p.where_members
    }
    assert (("name", "geo"), ("name", "geo"), ("key", "US")) in cols
    assert (("name", "time"), ("name", "time"), ("key", "2024")) in cols


def test_escaped_bracket_in_a_name_parses_and_is_unescaped():
    # ``]]`` is MDX's escape for a literal ``]`` inside a bracketed name. A
    # measure or member whose name contains ``]`` must be admitted, and its
    # parts must carry the real name (``A]B``), not the escaped text.
    p = parse_mdx(
        "SELECT {[Measures].[Net]] Sales]} ON 0 FROM [m] "
        "WHERE ([region].[region].&[A]]B])"
    )
    assert p.has_error is False
    assert [
        [(segment.kind, segment.text) for segment in wm.segments]
        for wm in p.where_members
    ] == [[("name", "region"), ("name", "region"), ("key", "A]B")]]


def test_slicer_name_beginning_with_ampersand_stays_a_name():
    """A caption ``[&Co]`` is a name segment, distinct from the key ``&[Co]``.

    Covers Bug-14171: slicer members carry typed segments, so a member whose
    name begins with ``&`` is never read as a key.
    """
    p = parse_mdx(
        "SELECT {[Measures].[amount]} ON 0 FROM [m] "
        "WHERE ({[region].[region].[&Co], [region].[region].&[Co]})"
    )
    assert p.has_error is False
    assert [
        [(segment.kind, segment.text) for segment in wm.segments]
        for wm in p.where_members
    ] == [
        [("name", "region"), ("name", "region"), ("name", "&Co")],
        [("name", "region"), ("name", "region"), ("key", "Co")],
    ]


def test_postfix_access_and_bare_measure_namespace_keep_parser_spans():
    from src.dax.ts_mdx_parser import parse_mdx_expression

    item_expr = "Head({[a].[a].Members}, 1).Item(0)"
    parsed_item = parse_mdx_expression(item_expr)
    assert parsed_item.has_error is False
    item = next(node for node in parsed_item.walk() if node.kind == "access")
    assert item.name.casefold() == "item"
    assert item_expr[item.start:item.end] == item_expr
    assert item.items[0].kind == "call"
    assert item.items[1].text == "0"

    name_expr = 'StrToMember("[a].[a].&[x]").Name'
    parsed_name = parse_mdx_expression(name_expr)
    assert parsed_name.has_error is False
    name = next(node for node in parsed_name.walk() if node.kind == "access")
    assert name.name.casefold() == "name"
    assert name_expr[name.start:name.end] == name_expr

    measure = parse_mdx_expression("Measures.[Amount]").nodes[0]
    assert measure.kind == "ref"
    assert [(s.kind, s.text) for s in measure.segments] == [
        ("ident", "Measures"), ("name", "Amount"),
    ]


def test_bug10688_unicode_before_later_with_declarations_keeps_character_spans(
    monkeypatch,
):
    from src.dax import ts_mdx_parser as parser_module

    original_offsets = parser_module._CharOffsets
    mapped_lengths: list[int] = []

    class CountingOffsets(original_offsets):
        def __init__(self, wrapped: str, prefix_chars: int) -> None:
            mapped_lengths.append(len(wrapped))
            super().__init__(wrapped, prefix_chars)

    monkeypatch.setattr(parser_module, "_CharOffsets", CountingOffsets)
    mdx = (
        "WITH MEMBER [Measures].[Café] AS '[Measures].[Sales] + 1' "
        "MEMBER [Measures].[Later] AS '[Measures].[Café] * 2' "
        "SET [LaterSet] AS {[Measures].[Café]} "
        "SELECT {[Measures].[Later]} ON 0 FROM [Sales]"
    )
    parsed = parser_module.parse_mdx(mdx)

    assert parsed.has_error is False
    assert len(parsed.with_members) == 2
    assert mapped_lengths == [len(mdx)]
    later = parsed.with_members[1]
    start, end = later.name_span
    assert mdx[start:end] == "[Measures].[Later]"
    start, end = later.expression_span
    assert mdx[start:end] == "'[Measures].[Café] * 2'"
    set_def = parsed.with_sets[0]
    start, end = set_def.span
    assert mdx[start:end] == "SET [LaterSet] AS {[Measures].[Café]}"


def test_statement_references_caches_small_statements_and_bypasses_oversized():
    """Small statements reuse the reference cache; oversized statements parse without pinning."""
    from src.dax import ts_mdx_parser as parser_module

    small = (
        'SELECT {[Measures].[Amount]} ON 0, '
        '{StrToSet("[Region].[Region].Members")} ON 1 FROM [m]'
    )
    parser_module._cached_statement_references.cache_clear()
    first = parser_module.statement_references(small)
    second = parser_module.statement_references(small)
    assert first == second
    assert parser_module._cached_statement_references.cache_info().hits == 1

    # The StrTo flag is part of the cache key: each variant has its own entry
    # and is served from it on the next call.
    without_strto = parser_module.statement_references(small, include_strto_bodies=False)
    assert parser_module._cached_statement_references.cache_info().currsize == 2
    assert parser_module.statement_references(small, include_strto_bodies=False) == without_strto
    assert parser_module._cached_statement_references.cache_info().hits == 2

    limit = parser_module._MAX_CACHED_MDX_STATEMENT_BYTES
    large_ascii = f"/* {'a' * (limit + 256)} */ {small}"
    large_utf8 = f"/* {'é' * (limit // 2 + 64)} */ {small}"
    assert len(large_utf8) <= limit
    assert len(large_utf8.encode("utf-8")) > limit

    currsize_before = parser_module._cached_statement_references.cache_info().currsize
    for oversized in (large_ascii, large_utf8):
        for include_strto, expected in ((True, first), (False, without_strto)):
            refs = parser_module.statement_references(
                oversized, include_strto_bodies=include_strto,
            )
            assert [ref.node.text for ref in refs] == [ref.node.text for ref in expected]
            assert parser_module._cached_statement_references.cache_info().currsize == currsize_before


def test_distinct_large_statements_do_not_accumulate_parser_memory():
    """Repeated distinct oversized statements keep retained parser memory bounded."""
    import gc
    import tracemalloc

    from src.dax import ts_mdx_parser as parser_module

    parser_module.statement_references("SELECT {[Measures].[Amount]} ON 0 FROM [m]")
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for idx in range(24):
            stmt = (
                f"/* {idx} {'é' * 24_000} */ "
                "SELECT {[Measures].[Amount]} ON 0, "
                "{[Region].[Region].Members} ON 1 FROM [m]"
            )
            refs = parser_module.statement_references(stmt)
            assert [ref.node.text for ref in refs] == [
                "[Measures].[Amount]",
                "[Region].[Region].Members",
            ]
            refs_no_strto = parser_module.statement_references(stmt, include_strto_bodies=False)
            assert [ref.node.text for ref in refs_no_strto] == [
                "[Measures].[Amount]",
                "[Region].[Region].Members",
            ]
        del stmt, refs, refs_no_strto
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - before
        assert retained < 256 * 1024, f"Statement parser retained {retained:,} bytes across reads"
    finally:
        tracemalloc.stop()


def test_statement_references_read_strto_strings_on_axes_slicer_and_bodies():
    """StrToSet and StrToMember strings are read wherever the statement has them.

    Covers Bug-13695: the statement reader reads every expression through the
    expression reader, so a double-quoted StrTo* string on an axis, in the
    slicer and in a calculated body yields its references at their places in
    the statement.
    """
    from src.dax.ts_mdx_parser import statement_references

    mdx = (
        'WITH MEMBER [Measures].[x] AS StrToMember("[Measures].[Cost]") '
        'SELECT {StrToSet("{[Region].[Region].&[A]}")} ON 0 FROM [m] '
        'WHERE (StrToMember("[Time].[Time].&[2024]"))'
    )
    embedded = {"[Measures].[Cost]", "[Region].[Region].&[A]", "[Time].[Time].&[2024]"}
    found = {mdx[ref.node.start:ref.node.end] for ref in statement_references(mdx)}
    assert embedded <= found
    without = {
        mdx[ref.node.start:ref.node.end]
        for ref in statement_references(mdx, include_strto_bodies=False)
    }
    assert not embedded & without


def test_text_spliced_into_a_quoted_reference_is_escaped_for_its_quotes():
    """A replacement written into a StrTo* string doubles that string's quote.

    Covers Bug-14170: references inside strings carry their enclosing quotes,
    and every rewrite escapes its replacement for them.
    """
    from src.dax.ts_mdx_parser import encode_for_reference, statement_references

    mdx = 'SELECT {StrToMember("[Region].[Region].[Say ""Hi""]")} ON 0 FROM [m]'
    (ref,) = [r for r in statement_references(mdx) if "Say" in mdx[r.node.start:r.node.end]]
    assert ref.quotes == ('"',)
    spliced = (
        mdx[:ref.node.start]
        + encode_for_reference('[Region].[Region].[Say "Bye"]', ref)
        + mdx[ref.node.end:]
    )
    assert spliced == 'SELECT {StrToMember("[Region].[Region].[Say ""Bye""]")} ON 0 FROM [m]'
    assert not parse_mdx(spliced).has_error
