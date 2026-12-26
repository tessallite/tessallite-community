"""TopPercent, TopSum, Order and UCase label filters (Bug-12846)."""
import asyncio

import pytest

from src.dax.mdx_ranked_sets import reduce_ranked_sets
from src.dax.ts_mdx_parser import parse_mdx_expression
from src.dax.xmla_server import _governed_set_values, _match_label_condition

GEO = "[Geo].[Country]"
ALL = "[Geo].[All]"
VALUES = {"A": 50.0, "B": 30.0, "C": None, "D": 20.0}  # total 100; C empty


def _reduce(statement, values=VALUES, parents=None):
    contexts = []

    async def values_of(context, set_expr, measure):
        contexts.append(context)
        return [(f"{GEO}.&[{k}]", v, (parents or {}).get(k, ALL)) for k, v in values.items()]

    return asyncio.run(reduce_ranked_sets(statement, values_of)), contexts


@pytest.mark.parametrize("call, kept", [
    ("TopPercent({s}, 40, [Measures].[Sales])", "A"),    # 50 reaches 40
    ("TopPercent({s}, 60, [Measures].[Sales])", "AB"),       # 50 + 30 reaches 60
    ("TopSum({s}, 81, [Measures].[Sales])", "ABD"),
    ("BottomSum({s}, 20, [Measures].[Sales])", "CD"),        # empty ranks as zero
    ("Order({s}, [Measures].[Sales], BDESC)", "ABDC"),
    ("Order({s}, [Measures].[Sales])", "CDBA"),              # ASC, one parent
])
def test_the_call_becomes_the_members_it_chooses(call, kept):
    statement = f"SELECT {call.format(s=GEO + '.Members')} ON 0 FROM [demo]"
    reduced, _ = _reduce(statement)
    assert reduced == "SELECT {" + ", ".join(f"{GEO}.&[{k}]" for k in kept) + "} ON 0 FROM [demo]"


def test_a_call_in_a_subselect_ranks_in_the_subselect():
    inner = f"SELECT TopPercent({GEO}.Members, 40, [Measures].[Sales]) ON 0 FROM [demo] WHERE ([Y].&[2025])"
    reduced, contexts = _reduce(f"SELECT {{[Measures].[Sales]}} ON 0 FROM ({inner})")
    assert contexts == [inner]
    assert f"{{{GEO}.&[A]}} ON 0 FROM [demo]" in reduced


@pytest.mark.parametrize("call, parents, message", [
    ("TopPercent({s}, 10, [Measures].[Sales] * 2)", None, "one measure"),
    ("Order({s}, [Measures].[Sales], ASC)", {"A": "[Geo].[Region].&[X]"}, "BASC or BDESC"),
])
def test_unsupported_shapes_are_refused(call, parents, message):
    with pytest.raises(ValueError, match=message):
        _reduce(f"SELECT {call.format(s=GEO + '.Members')} ON 0 FROM [demo]", parents=parents)


def test_order_asc_over_tuples_is_refused():
    # A crossjoin's rows have no one parent (PBI-R1-F07); BDESC sorts them flat.
    async def values_of(context, set_expr, measure):
        return [(f"({GEO}.&[A], [Y].&[1])", 5.0, None), (f"({GEO}.&[B], [Y].&[1])", 9.0, None)]

    statement = f"SELECT Order(CrossJoin({GEO}.Members, [Y].Members), [Measures].[Sales], DESC) ON 0 FROM [demo]"
    with pytest.raises(ValueError, match="BASC or BDESC"):
        asyncio.run(reduce_ranked_sets(statement, values_of))


def test_values_are_read_from_a_one_hierarchy_answer(monkeypatch):
    # One hierarchy answers as <Members><Member>, not <Tuples><Tuple>.
    import src.dax.xmla_server as xs

    member = '<Member Hierarchy="[Geo]"><UName>{0}</UName><PARENT_UNIQUE_NAME>{1}</PARENT_UNIQUE_NAME></Member>'
    body = ('<Axis name="Axis1"><Members>' + member.format(f"{GEO}.&amp;[A]", ALL)
            + member.format(f"{GEO}.&amp;[B]", ALL) + '</Members></Axis><CellData>'
            '<Cell CellOrdinal="0"><Value xsi:type="xsd:double">50</Value></Cell></CellData>')

    async def execute(statement, **_kw):
        return body

    monkeypatch.setattr(xs, "_governed_statement_executor", lambda *a, **k: execute)
    rows = asyncio.run(_governed_set_values(None, "t", "jwt")(
        "SELECT {} ON 0 FROM [demo]", f"{GEO}.Members", "[Measures].[Sales]"))
    assert rows == [(f"{GEO}.&[A]", 50.0, ALL), (f"{GEO}.&[B]", None, ALL)]


def test_bigint_xmla_cells_keep_distinct_rank_and_exact_share_boundary(monkeypatch):
    import src.dax.xmla_server as xs

    a, b = 9007199254740992, 9007199254740993
    body = (
        f'<Axis name="Axis1"><Members><Member><UName>{GEO}.&amp;[A]</UName></Member>'
        f'<Member><UName>{GEO}.&amp;[B]</UName></Member></Members></Axis>'
        f'<CellData><Cell CellOrdinal="0"><Value xsi:type="xsd:long">{a}</Value></Cell>'
        f'<Cell CellOrdinal="1"><Value xsi:type="xsd:long">{b}</Value></Cell></CellData>'
    )

    async def execute(statement, **kwargs):
        return body

    monkeypatch.setattr(xs, "_governed_statement_executor", lambda *args, **kwargs: execute)
    values_of = _governed_set_values(None, "t", "jwt")
    rows = asyncio.run(values_of("SELECT {} ON 0 FROM [demo]", GEO + ".Members", "[Measures].[Sales]"))
    assert [row[1] for row in rows] == [a, b]

    for call, selected in [
        ("Order({s}, [Measures].[Sales], BDESC)", "BA"),
        (f"TopSum({{s}}, {b}, [Measures].[Sales])", "B"),
        (f"BottomSum({{s}}, {a}, [Measures].[Sales])", "A"),
        ("TopPercent({s}, 50, [Measures].[Sales])", "B"),
        ("BottomPercent({s}, 49, [Measures].[Sales])", "A"),
    ]:
        statement = f"SELECT {call.format(s=GEO + '.Members')} ON 0 FROM [demo]"
        reduced = asyncio.run(reduce_ranked_sets(statement, values_of))
        assert reduced == "SELECT {" + ", ".join(f"{GEO}.&[{key}]" for key in selected) + "} ON 0 FROM [demo]"


def test_the_ranking_measure_replaces_the_slicer_measure(monkeypatch):
    # Excel's Top 10 "by" names another measure than the one the PivotTable shows.
    import src.dax.xmla_server as xs

    sent = []

    async def execute(statement, **_kw):
        sent.append(statement)
        return ""

    monkeypatch.setattr(xs, "_governed_statement_executor", lambda *a, **k: execute)
    asyncio.run(_governed_set_values(None, "t", "jwt")(
        "SELECT {} ON 0 FROM [demo] WHERE ([Measures].[Amount])", f"{GEO}.Members", "[Measures].[Ytd]"))
    assert sent == [f"SELECT {{{GEO}.Members}} DIMENSION PROPERTIES PARENT_UNIQUE_NAME ON 0 "
                    "FROM [demo] WHERE ([Measures].[Ytd])"]


@pytest.mark.parametrize("condition, operation", [
    ('UCase([Geo].[Country].CurrentMember.Name) = "US"', "equals"),
    ('Left(UCase([Geo].[Country].CurrentMember.Name), 2) = "UN"', "begins_with"),
    ('UCase([Geo].[Country].CurrentMember.Name) = "us"', None),  # never true in MDX
])
def test_ucase_label_filter(condition, operation):
    matched = _match_label_condition(parse_mdx_expression(condition).nodes)
    assert (matched[2] if matched else None) == operation


@pytest.mark.parametrize("condition, operation, value", [
    ('[Geo].[Country].CurrentMember.Name = "Say ""Hi"""', "equals", 'Say "Hi"'),
    ("[Geo].[Country].CurrentMember.Name = 'O''Brien'", "equals", "O'Brien"),
    ('Left([Geo].[Country].CurrentMember.Name, 3) = """A"""', "begins_with", '"A"'),
    ('InStr([Geo].[Country].CurrentMember.Name, "a""b") > 0', "contains", 'a"b'),
])
def test_label_filter_value_is_the_decoded_literal(condition, operation, value):
    """A doubled quote inside the literal is one quote of the label value.

    Covers Bug-14170: every label filter shape reads its literal through the
    one MDX string decoder, for either quote kind.
    """
    matched = _match_label_condition(parse_mdx_expression(condition).nodes)
    assert matched is not None and (matched[2], matched[3]) == (operation, value)
