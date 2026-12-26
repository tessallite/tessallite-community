"""Bug-10925 — the filter list Excel reopens over an existing selection.

With members already ticked in a report filter, Excel reopens the list with::

    WITH MEMBER [Measures].cChildren AS
           'AddCalculatedMembers(<H>.currentmember.children).count'
         SET FilteredMembers AS '{<ticked members>}'
    SELECT {[Measures].cChildren} ON ROWS,
           Hierarchize(Generate(FilteredMembers, Ascendants(<H>.currentmember)))
           DIMENSION PROPERTIES PARENT_UNIQUE_NAME, MEMBER_TYPE ON COLUMNS
    FROM [<cube>]

The gateway read the per-member children count as one fixed set, evaluated
``SELECT {AddCalculatedMembers(<H>.currentmember.children)} ON 0`` for it, and
refused that ("Axis member [...] could not be applied as a filter"). Excel
showed the refusal and no filter list, for hierarchies and plain fields alike.

Driven through the real ``_handle_execute`` with the query router replaced by
an in-memory fact table.

Test escape: the statement was only tested against the response builder with
canned rows, never through Execute, and the real-Excel harness sets filters
through the object model, which does not open the list. Guard: this file; the
harness replays the statement in scenario 35. Tier: T2.
"""
from __future__ import annotations

import pytest

from modely_excel_support import (
    flat_member_name,
    CATALOG, FactRouter, discover, execute, install_modely, parse_dataset,
)
from shared.typed_member_ref import JSON_NULL_MEMBER, serialize_jsonb_value
from src.dax import xmla_server
from src.dax.member_uname import canonical_member_uname, escape_member_key, parse_member_uname
from src.dax.mdx_filter_tree import (
    default_current_member_children,
    match_filter_tree_statement,
)

H = "[Time].[business date quarter hierarchy]"
HI = "[business date quarter hierarchy].[business date quarter hierarchy]"
CC = "[Dimensions].[country_code]"


def _day(year, quarter, month, day, country, amount=1.0):
    date = f"{year}-{month:02d}-{day:02d}"
    return {
        "business_date_year": year, "business_date_quarter": quarter,
        "business_date_month": month, "business_date_day": date,
        "business_date": date, "country_code": country, "base_amount": amount,
    }


_FACTS = [
    _day(2025, 4, 10, 5, "AE"), _day(2025, 4, 11, 3, "DE"),
    _day(2025, 4, 12, 1, "DE"), _day(2025, 4, 12, 2, "EG"),
    _day(2026, 1, 1, 1, "AE"), _day(2026, 1, 2, 1, "DE"),
    _day(2026, 2, 4, 1, "FR"),
]


def _tree_statement(hierarchy: str, ticked: str, cube: str = CATALOG) -> str:
    return (
        "WITH MEMBER [Measures].cChildren As "
        f"'AddCalculatedMembers({hierarchy}.currentmember.children).count' "
        f"Set FilteredMembers As '{{{ticked}}}' "
        "Select {[Measures].cChildren} on ROWS, "
        f"Hierarchize(Generate(FilteredMembers, Ascendants({hierarchy}.currentmember))) "
        f"DIMENSION PROPERTIES PARENT_UNIQUE_NAME, MEMBER_TYPE ON COLUMNS FROM [{cube}]"
    )


@pytest.fixture
def router(monkeypatch):
    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)

    async def members(model_id, dimension_name, *_a, **_k):
        values = sorted({str(row[dimension_name]) for row in _FACTS})
        return {"members": [{"key_value": value} for value in values]}

    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    return router


async def _tree(statement: str):
    data = parse_dataset(await execute(statement))
    assert data.fault is None, data.fault
    assert data.unames("Axis1") == [("[Measures].[cChildren]",)]
    members = data.axes["Axis0"]
    return [
        (m[0]["UName"], m[0].get("PARENT_UNIQUE_NAME", ""), data.cells[i])
        for i, m in enumerate(members)
    ]


# ---------------------------------------------------------------------------
# The tree under a selection
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("hierarchy", [H, HI])
async def test_whole_year_and_one_month_of_another(router, hierarchy):
    """The owner's selection: all of 2026 and December 2025."""
    tree = await _tree(_tree_statement(
        hierarchy,
        f"{hierarchy}.[Year].&[2026],{hierarchy}.[Month].&[2025]&[4]&[12]",
    ))

    # Every ticked member with its ancestors, parents first, each once; the
    # number is how many children the member has.
    assert tree == [
        (f"{H}.[All]", "", "2"),
        (canonical_member_uname(H, 'Year', [2025], is_multi_level=True), f"{H}.[All]", "1"),
        (canonical_member_uname(H, 'Quarter', [2025, 4], is_multi_level=True), canonical_member_uname(H, 'Year', [2025], is_multi_level=True), "3"),
        (canonical_member_uname(H, 'Month', [2025, 4, 12], is_multi_level=True), canonical_member_uname(H, 'Quarter', [2025, 4], is_multi_level=True), "2"),
        (canonical_member_uname(H, 'Year', [2026], is_multi_level=True), f"{H}.[All]", "2"),
    ]


@pytest.mark.asyncio
async def test_two_ticked_members_share_their_ancestors_once(router):
    quarter = escape_member_key(4)
    tree = await _tree(_tree_statement(
        H, f"{H}.[Month].&[2025]&[{quarter}]&[12],{H}.[Month].&[2025]&[4]&[10]",
    ))

    assert [uname for uname, _parent, _count in tree] == [
        f"{H}.[All]", canonical_member_uname(H, 'Year', [2025], is_multi_level=True), canonical_member_uname(H, 'Quarter', [2025, 4], is_multi_level=True),
        canonical_member_uname(H, 'Month', [2025, 4, 10], is_multi_level=True), canonical_member_uname(H, 'Month', [2025, 4, 12], is_multi_level=True),
    ]


@pytest.mark.asyncio
async def test_a_day_has_no_children(router):
    tree = await _tree(_tree_statement(
        H, f"{H}.[Day].&[2026]&[1]&[2]&[2026-02-01]",
    ))

    assert tree[-1] == (
        canonical_member_uname(H, 'Day', [2026, 1, 2, '2026-02-01'], is_multi_level=True), canonical_member_uname(H, 'Month', [2026, 1, 2], is_multi_level=True), "0",
    )
    assert [count for _u, _p, count in tree] == ["2", "2", "2", "1", "0"]


@pytest.mark.asyncio
@pytest.mark.parametrize("hierarchy, ticked, children", [
    (H, f"{H}.[All]", "2"),
    (HI, f"{HI}.[All]", "2"),
    (CC, f"{CC}.[All]", "4"),
    ("[country_code].[country_code]", "[country_code].[country_code].[All]", "4"),
])
async def test_nothing_ticked_is_the_all_member_alone(router, hierarchy, ticked, children):
    tree = await _tree(_tree_statement(hierarchy, ticked))

    assert [(parent, count) for _uname, parent, count in tree] == [("", children)]
    assert tree[0][0].endswith(".[All]")


@pytest.mark.asyncio
async def test_a_plain_field_with_ticked_members(monkeypatch):
    """Bug-13454."""
    facts = [*_FACTS, _day(2025, 4, 10, 5, "de")]
    install_modely(monkeypatch, FactRouter(facts))

    async def members(*_a, **_k):
        return {"members": [{"key_value": key} for key in sorted({r["country_code"] for r in facts})]}

    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    # One ticked member written by key and one by name, as Excel may send either.
    tree = await _tree(_tree_statement(CC, f"{CC}.&[DE],{CC}.[AE]"))

    assert tree == [
        (f"{CC}.[All]", "", "5"),
        (flat_member_name(CC, "AE"), f"{CC}.[All]", "0"),
        (flat_member_name(CC, "DE"), f"{CC}.[All]", "0"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reference, keys, expected, ambiguous",
    [
        ("&[2025]", [2025, "2025"], None, True),
        pytest.param("[2025]", [2025, "2025"], None, True, id="mixed-key-types"),
        ("[2025]", [2025], 2025, False),
        (f"[{escape_member_key(2025)}]", [2025, "2025"], 2025, False),
        pytest.param("[(blank)]", [None, "(blank)"], None, True, id="text-key-beside-sql-null"),
        pytest.param("[(blank)]", [JSON_NULL_MEMBER, "(blank)"], None, True,
                     id="text-key-beside-json-null"),
        pytest.param("[(blank)]", [None, JSON_NULL_MEMBER], None, True, id="two-blank-captions"),
        pytest.param("[(blank)]", [None], None, False, id="unique-blank-caption"),
        pytest.param("[None]", [None, "None"], "None", False, id="text-key-beside-null"),
        (f"[{escape_member_key('(blank)')}]", [None, "(blank)"], "(blank)", False),
        pytest.param(None, [2025, "2025"], "2025", False, id="published-typed-text-name"),
    ],
)
async def test_selection_resolves_only_a_unique_sibling(monkeypatch, reference, keys, expected, ambiguous):
    hierarchy = "[Dimensions].[year]"
    dimension = {"id": "year", "name": "year", "source_column_id": "year", "data_type": "JSONB"}

    async def query(**_kwargs):
        # A complete result from the executed deployment, as the router returns it.
        return {"columns": ["year"], "rows": [
            {"year": None if key is None else serialize_jsonb_value(key)} for key in keys
        ], "truncated": False, "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7}

    install_modely(monkeypatch, query, dimensions=[dimension])

    async def members(*_args, **_kwargs):
        return {"complete": True, "members": [{"value": key} for key in keys]}

    monkeypatch.setattr(xmla_server, "get_dimension_members", members)
    if reference is None:
        discovered = await discover(
            "MDSCHEMA_MEMBERS",
            f"<HIERARCHY_UNIQUE_NAME>{hierarchy}</HIERARCHY_UNIQUE_NAME>",
            "sid-excel",
        )
        data_members = [row["MEMBER_UNIQUE_NAME"] for row in discovered if row["MEMBER_TYPE"] == "1"]
        assert len(data_members) == 2
        name, = [name for name in data_members if parse_member_uname(name)[3] == [expected]]
        axis = parse_dataset(await execute(f"SELECT {hierarchy}.Members ON 0 FROM [{CATALOG}]"))
        assert axis.fault is None
        assert set(data_members).issubset({position[0] for position in axis.unames("Axis0")})
    else:
        name = f"{hierarchy}.{reference}"

    statement = _tree_statement(hierarchy, name)
    if ambiguous:
        data = parse_dataset(await execute(statement))
        assert data.fault and "ambiguous" in data.fault and "typed unique name" in data.fault
    else:
        assert await _tree(statement) == [
            (f"{hierarchy}.[All]", "", str(len(keys))),
            (canonical_member_uname(hierarchy, "year", [expected], is_multi_level=False),
             f"{hierarchy}.[All]", "0"),
        ]


@pytest.mark.asyncio
async def test_typed_leaf_cannot_disambiguate_an_untyped_ancestor(monkeypatch):
    hierarchy = "[Hierarchies].[Calendar]"
    dimensions = [
        {"name": "Year", "source_column_id": "year", "data_type": "JSONB"},
        {"name": "Month", "source_column_id": "month", "data_type": "INTEGER"},
    ]
    router = FactRouter([{"Year": "2025", "Month": 4}, {"Year": '"2025"', "Month": 5}])
    install_modely(monkeypatch, router, dimensions=dimensions)

    async def hierarchies(*_args, **_kwargs):
        return [{"name": "Calendar", "levels": [
            {"name": "Year", "ordinal": 0, "key_attribute_id": "year"},
            {"name": "Month", "ordinal": 1, "key_attribute_id": "month"},
        ]}]

    monkeypatch.setattr(xmla_server, "get_model_hierarchies", hierarchies)
    selection = f"{hierarchy}.[Month].&[2025]&[{escape_member_key(5)}]"
    result = parse_dataset(await execute(_tree_statement(hierarchy, selection)))
    assert result.fault and "ambiguous" in result.fault


@pytest.mark.asyncio
async def test_the_tree_reads_member_lists_only(router):
    await _tree(_tree_statement(H, f"{H}.[Year].&[2026]"))

    # No measure of the model is behind any number in the tree.
    member_queries = [sql for sql in router.sql if "GROUP BY" in sql]
    assert member_queries and all("SUM(" not in sql for sql in member_queries)


@pytest.mark.asyncio
async def test_a_truncated_sibling_list_cannot_resolve_a_selection(monkeypatch, router):
    async def query(**kwargs):
        result = await router(**kwargs)
        return {**result, "truncated": "GROUP BY" in kwargs["sql"]}

    monkeypatch.setattr(xmla_server, "execute_query", query)
    data = parse_dataset(await execute(_tree_statement(CC, f"{CC}.[DE]")))
    assert data.fault and "requires complete member results" in data.fault


@pytest.mark.asyncio
async def test_a_member_that_does_not_exist_is_refused(router):
    data = parse_dataset(await execute(_tree_statement(H, f"{H}.[Year].&[1999]")))
    assert data.fault and "could not be resolved" in data.fault


def test_other_statements_are_not_filter_trees():
    assert match_filter_tree_statement(
        f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [{CATALOG}]"
    ) is None
    # A count over another hierarchy than the one the tree walks.
    assert match_filter_tree_statement(_tree_statement(H, f"{H}.[All]").replace(
        f"AddCalculatedMembers({H}.currentmember", f"AddCalculatedMembers({CC}.currentmember",
    )) is None
    # A ticked "member" that is an expression.
    assert match_filter_tree_statement(
        _tree_statement(H, f"Head({H}.[Year].Members, 1)")
    ) is None


# ---------------------------------------------------------------------------
# <H>.CurrentMember.Children on an axis: the children of the All member
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("hierarchy, expected", [
    (HI, [canonical_member_uname(H, 'Year', [2025], is_multi_level=True), canonical_member_uname(H, 'Year', [2026], is_multi_level=True)]),
    (H, [canonical_member_uname(H, 'Year', [2025], is_multi_level=True), canonical_member_uname(H, 'Year', [2026], is_multi_level=True)]),
    (CC, [flat_member_name(CC, key) for key in ("AE", "DE", "EG", "FR")]),
])
async def test_current_member_children_without_context(router, hierarchy, expected):
    data = parse_dataset(await execute(
        f"SELECT {{AddCalculatedMembers({hierarchy}.currentmember.children)}} "
        f"ON 0 FROM [{CATALOG}]"
    ))

    assert data.fault is None, data.fault
    assert [u[0] for u in data.unames("Axis0")] == expected


def test_current_member_is_left_alone_where_something_sets_it():
    iterated = (
        f"SELECT {{Generate({{{H}.[Year].Members}}, {H}.CurrentMember.Children)}} "
        f"ON 0 FROM [{CATALOG}]"
    )
    sliced = (
        f"SELECT {{{H}.CurrentMember.Children}} ON 0 FROM [{CATALOG}] "
        f"WHERE ({H}.[Year].&[2025])"
    )
    assert default_current_member_children(iterated) == iterated
    assert default_current_member_children(sliced) == sliced
    assert default_current_member_children(
        f"SELECT {{{H}.CurrentMember.Children}} ON 0 FROM [{CATALOG}]"
    ) == f"SELECT {{{H}.[All].Children}} ON 0 FROM [{CATALOG}]"
