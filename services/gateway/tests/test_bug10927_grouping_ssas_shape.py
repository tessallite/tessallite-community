"""Bug-10927: Excel's private grouping view answers in the shape SSAS gives.

Excel builds a grouped PivotTable field from the session cube's metadata and
saves that description in the workbook. With the description Tessallite gave,
Excel saved the grouping level with an empty unique name and could not open
its own workbook again. The reference is the answer of the Analysis Services
engine (MSOLAP local cube) to the same CREATE SESSION CUBE, kept in
work/excel-grouping-evidence/ssas-local-cube-session-rowsets.txt:

- the grouped hierarchy is a user hierarchy; each level names its attribute
  hierarchy, and two hidden hierarchies back it (the source as
  "<source> Internal" and the grouping level);
- a group member is [H].[level].[GROUPMEMBER.[name].<parent>] and the
  members outside every group are one [H].[level].[OTHERMEMBER.<parent>]
  per parent; a source member keeps its own unique name.

Values, persona binding and the governed query path are unchanged; the
statements below are the ones real Excel sent (2026-10-15 capture).

Test escape: no test compared the grouping view's metadata with an SSAS
answer; the reopen failure needs a saved workbook. Guard: this file and
real-Excel scenario 91. Tier: T2.
"""
from __future__ import annotations

import pytest

from modely_excel_support import (
    CATALOG,
    FactRouter,
    discover,
    execute,
    flat_member_name,
    install_modely,
    modely_measures,
    parse_dataset,
)
from src.dax import session_store

SID = "sid-excel"
OWNER = ("acme-demo", "2cef7279-0641-4406-9676-8d93ccc8b7b3")
CUBE = "modely_XL_GROUPING0"
H = "[Dimensions].[country_code]"
ALL = f"{H}.[All]"
GROUP = f"{H}.[country_code1].[GROUPMEMBER.[country_codeXl_Grp_1]].[Dimensions]].[country_code]].[All]]]"
OTHER = f"{H}.[country_code1].[OTHERMEMBER.[Dimensions]].[country_code]].[All]]]"

# Excel's statement, as captured from real Excel (measures trimmed to one).
CREATE = (
    f"CREATE SESSION CUBE [{CUBE}] FROM [{CATALOG}] ( MEASURE [{CATALOG}].[base_amount],"
    f"DIMENSION [{CATALOG}].[Dimensions].[country_code] HIDDEN AS _XL_GROUPING21,"
    "DIMENSION [Dimensions].[country_code] NOT_RELATED_TO_FACTS FROM _XL_GROUPING21 "
    "( LEVEL [(All)],LEVEL [country_code1] GROUPING,LEVEL [country_code],"
    "GROUP [country_code1].[country_codeXl_Grp_1] "
    "( MEMBER [Dimensions].[country_code].[DE],MEMBER [Dimensions].[country_code].[FR] ) ) )"
)
# Excel's query of the grouping level right after Group.
LEVEL_QUERY = (
    "SELECT {[Measures].[base_amount]} DIMENSION PROPERTIES PARENT_UNIQUE_NAME,"
    "HIERARCHY_UNIQUE_NAME ON COLUMNS , NON EMPTY Hierarchize(AddCalculatedMembers("
    "{{[Dimensions].[country_code].[country_code1].Members}})) DIMENSION PROPERTIES "
    f"PARENT_UNIQUE_NAME,HIERARCHY_UNIQUE_NAME ON ROWS  FROM [{CUBE}] "
    "CELL PROPERTIES VALUE, FORMAT_STRING"
)
# Rows in no order, as a source may keep them.
_FACTS = [
    {"country_code": "GB", "base_amount": 7.0},
    {"country_code": "FR", "base_amount": 20.0},
    {"country_code": "DE", "base_amount": 10.0},
    {"country_code": "AE", "base_amount": 5.0},
    {"country_code": "DE", "base_amount": 30.0},
]


@pytest.fixture
async def grouping_session(monkeypatch, tmp_path):
    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(tmp_path / "sessions.json"))
    session_store._reset_for_tests()
    await session_store.put(SID, "token", principal=OWNER)
    yield
    session_store._reset_for_tests()


@pytest.fixture
async def router(monkeypatch, grouping_session):
    facts = FactRouter(_FACTS)
    install_modely(monkeypatch, facts)
    assert "Fault" not in await execute(CREATE, session_id=SID)
    return facts


def _cube(extra: str = "") -> str:
    return f"<CUBE_NAME>{CUBE}</CUBE_NAME>{extra}"


def _positions(body: str) -> list[tuple[dict[str, str], float | None]]:
    data = parse_dataset(body)
    assert data.fault is None, data.fault
    return [
        (position[0], None if row[0] is None else float(row[0]))
        for position, row in zip(data.axes["Axis1"], data.grid())
    ]


async def test_grouping_cube_binds_a_discovered_measure_address(monkeypatch, grouping_session):
    name = "Sales Goal"
    measures = [dict(measure, name=name) if measure["name"] == "base_amount" else measure
                for measure in modely_measures()]
    facts = FactRouter([{"country_code": row["country_code"], name: row["base_amount"]} for row in _FACTS])
    install_modely(monkeypatch, facts, measures=measures)
    rows = await discover("MDSCHEMA_MEASURES", "", SID)
    address = next(row["MEASURE_UNIQUE_NAME"] for row in rows if row["MEASURE_CAPTION"] == name)
    member = address.removeprefix("[Measures].")
    cube = "GroupedSales"
    create = CREATE.replace(CUBE, cube).replace("[base_amount]", f"{member} AS [Sales]")
    assert "Fault" not in await execute(create, session_id=SID)

    rows = await discover("MDSCHEMA_MEASURES", f"<CUBE_NAME>{cube}</CUBE_NAME>", SID)
    projected, = rows
    assert projected["MEASURE_UNIQUE_NAME"] == "[Measures].[Sales]"
    result = await execute(LEVEL_QUERY.replace(CUBE, cube).replace("[base_amount]", "[Sales]"), session_id=SID)
    assert sorted(value for _, value in _positions(result)) == [12, 60]


@pytest.mark.asyncio
async def test_grouped_hierarchy_is_a_user_hierarchy_backed_by_hidden_attribute_hierarchies(router):
    rows = await discover("MDSCHEMA_HIERARCHIES", _cube(), SID)
    names = [row["HIERARCHY_UNIQUE_NAME"] for row in rows]
    grouped = names.index(H)
    assert names[grouped + 1:grouped + 3] == [
        "[Dimensions].[country_code Internal]", "[Dimensions].[country_code1]",
    ]
    by_name = {row["HIERARCHY_UNIQUE_NAME"]: row for row in rows}
    assert (by_name[H]["HIERARCHY_ORIGIN"], by_name[H]["STRUCTURE"],
            by_name[H]["HIERARCHY_IS_VISIBLE"]) == ("1", "1", "true")
    internal = by_name["[Dimensions].[country_code Internal]"]
    assert (internal["HIERARCHY_ORIGIN"], internal["HIERARCHY_IS_VISIBLE"],
            internal["ALL_MEMBER"]) == ("6", "false", "[Dimensions].[country_code Internal].[All]")
    level = by_name["[Dimensions].[country_code1]"]
    assert (level["HIERARCHY_ORIGIN"], level["HIERARCHY_IS_VISIBLE"],
            level["DEFAULT_MEMBER"]) == ("2", "false", "[Dimensions].[country_code1].[All]")
    assert {row["DIMENSION_UNIQUE_NAME"] for row in (by_name[H], internal, level)} == {"[Dimensions]"}
    # Only the private view carries them: the connected cube is unchanged.
    base = await discover("MDSCHEMA_HIERARCHIES", f"<CUBE_NAME>{CATALOG}</CUBE_NAME>", SID)
    assert not [row for row in base if "Internal" in row["HIERARCHY_UNIQUE_NAME"]]


@pytest.mark.asyncio
async def test_grouped_levels_name_their_attribute_hierarchies(router):
    rows = await discover("MDSCHEMA_LEVELS", _cube(), SID)
    grouped = [(row["LEVEL_UNIQUE_NAME"], row.get("LEVEL_ATTRIBUTE_HIERARCHY_NAME", ""),
                row["LEVEL_ORIGIN"], row["LEVEL_UNIQUE_SETTINGS"])
               for row in rows if row["HIERARCHY_UNIQUE_NAME"] == H]
    assert grouped == [
        (f"{H}.[(All)]", "", "1", "0"),
        (f"{H}.[country_code1]", "country_code1", "1", "0"),
        (f"{H}.[country_code]", "country_code Internal", "1", "0"),
    ]
    hidden = [(row["HIERARCHY_UNIQUE_NAME"], row["LEVEL_NAME"], row["LEVEL_IS_VISIBLE"], row["LEVEL_ORIGIN"])
              for row in rows if row["HIERARCHY_UNIQUE_NAME"] in {
                  "[Dimensions].[country_code Internal]", "[Dimensions].[country_code1]"}]
    assert hidden == [
        ("[Dimensions].[country_code Internal]", "(All)", "false", "6"),
        ("[Dimensions].[country_code Internal]", "country_code Internal", "false", "6"),
        ("[Dimensions].[country_code1]", "(All)", "false", "2"),
        ("[Dimensions].[country_code1]", "country_code1", "false", "2"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("level_names, reserved", [
    (("Year", "Year"), None),
    (("Year", "year"), "year internal"),
    (("Year", "Year"), "Year Internal 2"),
    (("Y]ear", "Y]ear"), None),
])
async def test_calendar_groupings_reserve_all_hidden_identities(router, monkeypatch, level_names, reserved):
    """Bug-11610: two calendars' Year levels must never share a hidden identity."""
    from xml.sax.saxutils import escape
    from modely_excel_support import modely_hierarchies
    from src.dax import member_cache, xmla_server

    calendars = modely_hierarchies()[:2]
    parameters = [f"MEASURE [{CATALOG}].[base_amount]"]
    for index, (calendar, level_name) in enumerate(zip(calendars, level_names)):
        calendar["name"] = ("Order Calendar", "Ship Calendar")[index]
        calendar["levels"] = [{**calendar["levels"][0], "name": level_name}]
        name = calendar["name"]
        level = level_name.replace("]", "]]")
        parameters += [
            f"DIMENSION [{CATALOG}].[Time].[{name}] HIDDEN AS [_XL_{index}]",
            f"DIMENSION [Time].[{name}] NOT_RELATED_TO_FACTS FROM [_XL_{index}] "
            f"(LEVEL [(All)], LEVEL [Grouped Years] GROUPING, LEVEL [{level}])",
        ]
    if reserved:
        parameters.append(f"DIMENSION [{CATALOG}].[Time].[Order Calendar] AS [{reserved}]")

    async def hierarchy_metadata(*_args, **_kwargs):
        return calendars

    monkeypatch.setattr(xmla_server, "get_model_hierarchies", hierarchy_metadata)
    member_cache._reset_for_tests()
    statement = f"CREATE SESSION CUBE [{CUBE}] FROM [{CATALOG}] (" + ",".join(parameters) + ")"
    assert "Fault" not in await execute(statement, session_id=SID)
    hierarchies = await discover("MDSCHEMA_HIERARCHIES", _cube(), SID)
    levels = await discover("MDSCHEMA_LEVELS", _cube(), SID)
    hidden = [row for row in hierarchies if row["HIERARCHY_ORIGIN"] in {"6", "2"}
              and row["HIERARCHY_IS_VISIBLE"] == "false"]
    assert len(hidden) == 4
    assert len({r["HIERARCHY_UNIQUE_NAME"].casefold() for r in hierarchies}) == len(hierarchies)
    assert len({r["LEVEL_UNIQUE_NAME"].casefold() for r in levels}) == len(levels)

    targets = []
    for calendar in calendars:
        owner = f'[Time].[{calendar["name"]}]'
        data_levels = [r for r in levels if r["HIERARCHY_UNIQUE_NAME"] == owner and r["LEVEL_NUMBER"] != "0"]
        assert len(data_levels) == 2
        for row in data_levels:
            matches = [h for h in hidden if h["HIERARCHY_NAME"] == row["LEVEL_ATTRIBUTE_HIERARCHY_NAME"]]
            assert len(matches) == 1
            target = matches[0]
            targets.append(target["HIERARCHY_UNIQUE_NAME"])
            assert target["DIMENSION_UNIQUE_NAME"] == row["DIMENSION_UNIQUE_NAME"] == "[Time]"
            linked = [r for r in levels if r["HIERARCHY_UNIQUE_NAME"] == target["HIERARCHY_UNIQUE_NAME"]]
            assert len(linked) == 2
            data = next(r for r in linked if r["LEVEL_NUMBER"] == "1")
            assert data["LEVEL_NAME"] == data["LEVEL_ATTRIBUTE_HIERARCHY_NAME"] == target["HIERARCHY_NAME"]
            restricted = await discover("MDSCHEMA_LEVELS", _cube(
                f'<HIERARCHY_UNIQUE_NAME>{escape(target["HIERARCHY_UNIQUE_NAME"])}</HIERARCHY_UNIQUE_NAME>'), SID)
            assert restricted == linked
    assert len(set(targets)) == 4
    # Rebinding the stored declaration for another rowset cannot rename it.
    assert await discover("MDSCHEMA_HIERARCHIES", _cube(), SID) == hierarchies


@pytest.mark.asyncio
async def test_group_and_other_members_carry_the_ssas_names(router):
    top = await discover("MDSCHEMA_MEMBERS", _cube(
        f"<MEMBER_UNIQUE_NAME>{ALL}</MEMBER_UNIQUE_NAME><TREE_OP>1</TREE_OP>"), SID)
    assert {(row["MEMBER_UNIQUE_NAME"], row["PARENT_UNIQUE_NAME"], row["MEMBER_CAPTION"])
            for row in top} == {
        (GROUP, ALL, "country_codeXl_Grp_1"), (OTHER, ALL, "Other"),
    }
    # Excel's lookup of the new group by name (Bug-11359) answers the same name.
    found = await discover("MDSCHEMA_MEMBERS", _cube(
        f"<HIERARCHY_UNIQUE_NAME>{H}</HIERARCHY_UNIQUE_NAME>"
        "<MEMBER_NAME>country_codeXl_Grp_1</MEMBER_NAME><TREE_OP>8</TREE_OP>"), SID)
    assert [row["MEMBER_UNIQUE_NAME"] for row in found] == [GROUP]


@pytest.mark.asyncio
@pytest.mark.parametrize("parent, children", [
    (GROUP, {"DE", "FR"}),
    (OTHER, {"AE", "GB"}),
])
async def test_children_of_a_group_or_other_keep_their_own_names(router, parent, children):
    escaped = parent.replace("&", "&amp;")
    rows = await discover("MDSCHEMA_MEMBERS", _cube(
        f"<MEMBER_UNIQUE_NAME>{escaped}</MEMBER_UNIQUE_NAME><TREE_OP>1</TREE_OP>"), SID)
    assert {row["MEMBER_UNIQUE_NAME"] for row in rows} == {flat_member_name(H, name) for name in children}
    assert {row["PARENT_UNIQUE_NAME"] for row in rows} == {parent}


@pytest.mark.asyncio
async def test_excel_lookup_of_a_grouped_source_member_finds_its_group(router):
    # Excel's first request after CREATE, with the member name it sent.
    rows = await discover("MDSCHEMA_MEMBERS", _cube(
        f"<MEMBER_UNIQUE_NAME>{H}.[DE]</MEMBER_UNIQUE_NAME><TREE_OP>8</TREE_OP>"), SID)
    assert [(row["MEMBER_UNIQUE_NAME"], row["PARENT_UNIQUE_NAME"]) for row in rows] == [(flat_member_name(H, "DE"), GROUP)]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["country_code1", "COUNTRY_CODE1", "country_code"])
async def test_discovered_source_key_equal_to_a_level_echoes_as_the_same_leaf(router, monkeypatch, key):
    """Bug-11958: a discovered key cannot become the grouping level on echo."""
    from xml.sax.saxutils import escape

    facts = FactRouter([
        {"country_code": key, "base_amount": 7.0},
        {"country_code": "FR", "base_amount": 20.0},
    ])
    install_modely(monkeypatch, facts)
    cube = "CollidingKey"
    create = CREATE.replace(f"[{CUBE}]", f"[{cube}]").replace("[DE]", f"[{key}]")
    assert "Fault" not in await execute(create, session_id=SID)
    restrictions = f"<CUBE_NAME>{cube}</CUBE_NAME>"
    members = await discover("MDSCHEMA_MEMBERS", restrictions +
        f"<HIERARCHY_UNIQUE_NAME>{H}</HIERARCHY_UNIQUE_NAME>", SID)
    leaf, = [row for row in members if row["MEMBER_CAPTION"] == key]
    wire = leaf["MEMBER_UNIQUE_NAME"]

    async def place(member):
        return _positions(await execute(
            f"SELECT {{[Measures].[base_amount]}} ON 0, {{{member}}} "
            "DIMENSION PROPERTIES PARENT_UNIQUE_NAME ON 1 "
            f"FROM [{cube}]", session_id=SID))

    canonical = f"{H}.[country_code].&[country_codeXl_Grp_1]&[{key}]"
    expected = await place(canonical)
    echoed = await place(wire)
    assert [(member["LName"], member["Caption"], value) for member, value in echoed] == [
        (f"{H}.[country_code]", key, 7.0),
    ]
    assert echoed == expected
    assert echoed[0][0]["UName"] == wire
    assert echoed[0][0]["PARENT_UNIQUE_NAME"] == leaf["PARENT_UNIQUE_NAME"]
    found = await discover("MDSCHEMA_MEMBERS", restrictions +
        f"<MEMBER_UNIQUE_NAME>{escape(wire)}</MEMBER_UNIQUE_NAME><TREE_OP>8</TREE_OP>", SID)
    assert [(row["MEMBER_UNIQUE_NAME"], row["LEVEL_UNIQUE_NAME"], row["MEMBER_CAPTION"])
            for row in found] == [(wire, leaf["LEVEL_UNIQUE_NAME"], key)]
    # The very same spelling in an explicit level reference remains a level.
    levels = _positions(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, {H}.[country_code1].Members ON 1 "
        f"FROM [{cube}]", session_id=SID))
    assert any(member["Caption"] == "country_codeXl_Grp_1" and value == 27.0
               for member, value in levels)


@pytest.mark.asyncio
async def test_grouping_level_query_answers_ssas_names_and_the_same_values(router):
    positions = _positions(await execute(LEVEL_QUERY, session_id=SID))
    # As Analysis Services orders them: the groups, then the items outside them.
    assert [(member["UName"], member["PARENT_UNIQUE_NAME"], value)
            for member, value in positions] == [(GROUP, ALL, 60.0), (OTHER, ALL, 12.0)]


@pytest.mark.asyncio
async def test_source_level_query_names_each_member_under_its_group(router):
    positions = _positions(await execute(
        "SELECT {[Measures].[base_amount]} ON 0, "
        "{[Dimensions].[country_code].[country_code].Members} "
        "DIMENSION PROPERTIES PARENT_UNIQUE_NAME ON 1 "
        f"FROM [{CUBE}]", session_id=SID))
    # Members in source order inside each group.
    assert [(member["UName"], member["PARENT_UNIQUE_NAME"], value)
            for member, value in positions] == [
        (flat_member_name(H, "DE"), GROUP, 40.0), (flat_member_name(H, "FR"), GROUP, 20.0),
        (flat_member_name(H, "AE"), OTHER, 5.0), (flat_member_name(H, "GB"), OTHER, 7.0),
    ]


@pytest.mark.asyncio
async def test_a_field_beside_the_grouped_one_keeps_its_order(monkeypatch, grouping_session):
    """CREDIT has rows only outside the group, yet it comes before DEBIT."""
    install_modely(monkeypatch, FactRouter([
        {"account_type": "DEBIT", "country_code": "FR", "base_amount": 20.0},
        {"account_type": "DEBIT", "country_code": "DE", "base_amount": 40.0},
        {"account_type": "CREDIT", "country_code": "GB", "base_amount": 7.0},
        {"account_type": "DEBIT", "country_code": "AE", "base_amount": 5.0},
    ]))
    created = CREATE.replace(
        "DIMENSION [Dimensions].[country_code] NOT_RELATED",
        f"DIMENSION [{CATALOG}].[Dimensions].[account_type],DIMENSION [Dimensions].[country_code] NOT_RELATED")
    assert "Fault" not in await execute(created, session_id=SID)
    data = parse_dataset(await execute(
        "SELECT {[Measures].[base_amount]} ON 0, NON EMPTY CrossJoin("
        "Hierarchize({DrilldownLevel({[Dimensions].[account_type].[All]})}), "
        f"Hierarchize({{DrilldownLevel({{{ALL}}})}})) ON 1 FROM [{CUBE}]", session_id=SID))
    assert data.fault is None, data.fault
    def account(key):
        return flat_member_name("[Dimensions].[account_type]", key)

    assert [(names, float(row[0])) for names, row in zip(data.unames("Axis1"), data.grid())] == [
        (("[Dimensions].[account_type].[All]", ALL), 72.0),
        (("[Dimensions].[account_type].[All]", GROUP), 60.0),
        (("[Dimensions].[account_type].[All]", OTHER), 12.0),
        ((account("CREDIT"), ALL), 7.0), ((account("CREDIT"), OTHER), 7.0),
        ((account("DEBIT"), ALL), 65.0), ((account("DEBIT"), GROUP), 60.0), ((account("DEBIT"), OTHER), 5.0),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("member, expected_name, expected", [
    (GROUP, GROUP, 60.0),
    (OTHER, OTHER, 12.0),
    (f"{H}.[DE]", flat_member_name(H, "DE"), 40.0),
])
async def test_ssas_names_sent_back_by_excel_select_the_same_rows(router, member, expected_name, expected):
    sliced = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [{CUBE}] WHERE ({member})", session_id=SID))
    assert sliced.fault is None, sliced.fault
    assert [[float(value) for value in row] for row in sliced.grid()] == [[expected]]
    placed = _positions(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, {{{member}}} DIMENSION PROPERTIES "
        f"PARENT_UNIQUE_NAME ON 1 FROM [{CUBE}]", session_id=SID))
    assert [(item["UName"], value) for item, value in placed] == [(expected_name, expected)]


@pytest.mark.asyncio
async def test_expanding_a_group_lists_its_members_with_their_values(router):
    positions = _positions(await execute(
        "SELECT {[Measures].[base_amount]} ON 0, NON EMPTY Hierarchize("
        f"DrilldownMember({{{{DrilldownLevel({{{ALL}}})}}}}, {{{GROUP}}})) "
        f"DIMENSION PROPERTIES PARENT_UNIQUE_NAME ON 1 FROM [{CUBE}]", session_id=SID))
    by_name = {member["UName"]: (member.get("PARENT_UNIQUE_NAME"), value) for member, value in positions}
    assert by_name[GROUP] == (ALL, 60.0)
    assert by_name[flat_member_name(H, "DE")] == (GROUP, 40.0)
    assert by_name[flat_member_name(H, "FR")] == (GROUP, 20.0)
    assert by_name[OTHER] == (ALL, 12.0)
    assert flat_member_name(H, "AE") not in by_name


@pytest.mark.asyncio
async def test_connected_cube_names_are_unchanged_beside_the_view(router):
    positions = _positions(await execute(
        "SELECT {[Measures].[base_amount]} ON 0, "
        "{[Dimensions].[country_code].[country_code].Members} ON 1 "
        f"FROM [{CATALOG}]", session_id=SID))
    assert sorted(member["UName"] for member, _value in positions) == sorted(
        flat_member_name(H, name) for name in ("AE", "DE", "FR", "GB"))


_COUNTRY_CREATE = CREATE.replace(
    "DIMENSION [Dimensions].[country_code] NOT_RELATED_TO_FACTS",
    "DIMENSION [Country].[Country] NOT_RELATED_TO_FACTS",
).replace("country_codeXl_Grp_1", "Europe")


@pytest.mark.asyncio
@pytest.mark.parametrize("member", [flat_member_name(H, "DE"), flat_member_name(H, "AE"), GROUP, OTHER])
@pytest.mark.parametrize("property_expression", ["UniqueName", 'Properties("MEMBER_UNIQUE_NAME")'])
async def test_grouped_member_identity_probe_matches_discover(router, member, property_expression):
    """Bug-11937: Excel's XL_SD0 cell contains the advertised member identity."""
    from xml.sax.saxutils import escape

    advertised = await discover("MDSCHEMA_MEMBERS", _cube(
        f"<MEMBER_UNIQUE_NAME>{escape(member)}</MEMBER_UNIQUE_NAME><TREE_OP>8</TREE_OP>"), SID)
    discovered = [row["MEMBER_UNIQUE_NAME"] for row in advertised
                  if row["MEMBER_UNIQUE_NAME"] == member]
    assert discovered == [member]
    data = parse_dataset(await execute(
        "WITH MEMBER [Measures].[XL_SD0] AS "
        f"'StrToMember(\"{member}\").{property_expression}' "
        f"SELECT {{[Measures].[XL_SD0]}} ON 0 FROM [{CUBE}] CELL PROPERTIES VALUE",
        session_id=SID,
    ))
    assert data.fault is None, data.fault
    assert data.grid() == [[discovered[0]]]


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", ["[Country].[Country].[DE]", "[Country].[Country].[country_code].&[Europe]&[DE]"])
async def test_grouping_keeps_a_calculated_text_members_literal_value(router, literal):
    assert "Fault" not in await execute(_COUNTRY_CREATE, session_id=SID)
    data = parse_dataset(await execute(
        f'WITH MEMBER [Measures].[Label] AS \'"{literal}"\' '
        f'SELECT {{[Measures].[Label]}} ON 0 FROM [{CUBE}]', session_id=SID))
    assert data.fault is None, data.fault
    assert data.grid() == [[literal]]


def test_grouping_translates_only_member_references_and_owned_strings():
    from modely_excel_support import modely_dimensions, modely_hierarchies, modely_measures
    from src.dax import session_cubes, xmla_server
    from src.dax.cube_model import build_cube_dimensions
    from src.dax.session_cube_names import GroupingNames
    from src.dax.ts_mdx_parser import parse_session_cube_statement

    view = session_cubes.bind_definition(
        parse_session_cube_statement(_COUNTRY_CREATE), modely_measures(),
        build_cube_dimensions(modely_dimensions(), modely_hierarchies()),
    )
    names = GroupingNames(xmla_server._prepare_session_cube_query(
        view, modely_dimensions(), modely_hierarchies(), "modely"))
    member = "[Country].[Country].[DE]"
    canonical = "[Country].[Country].[country_code].&[Europe]&[DE]"
    prefix = (
        f'/* é {member} */ WITH MEMBER [Measures].[Label] AS \'"{member}"\' '
        f'SELECT {{[Measures].[Label]}} ON 0 FROM [{CUBE}] '
    )
    suffix = f" -- {member}\n/* {member} */"
    assert names.statement(prefix + f"WHERE ({member})" + suffix) == (
        prefix + f"WHERE ({canonical})" + suffix)
    # These strings explicitly denote MDX members, rather than display text.
    for quote in ('"', "'"):
        statement = f"SELECT {{StrToMember({quote}{member}{quote})}} ON 0 FROM [{CUBE}]"
        assert names.statement(statement) == statement.replace(member, canonical)
    calculation = (
        f"WITH MEMBER [Measures].[Selected] AS '{member}' "
        f"SELECT {{[Measures].[Selected]}} ON 0 FROM [{CUBE}]"
    )
    assert names.statement(calculation) == calculation.replace(member, canonical)


def test_a_same_named_dimension_does_not_drop_a_hierarchys_declared_name():
    """A result-column alias adds a dimension named like the grouped hierarchy;
    the merge kept only the shape, so Execute answered [Hierarchies].[...]."""
    from src.dax.cube_model import build_cube_dimensions, hierarchy_unique_name_for

    merged, = build_cube_dimensions([{"name": "country_code"}], [{
        "id": "h", "name": "country_code",
        "levels": [{"name": "country_code1"}, {"name": "country_code"}],
        "xmla_dimension_unique_name": "[Dimensions]",
        "xmla_hierarchy_unique_name": H,
    }])
    assert hierarchy_unique_name_for(merged) == H


_NESTED = (
    f"CREATE SESSION CUBE [Nested] FROM [{CATALOG}] ( MEASURE [{CATALOG}].[base_amount],"
    f"DIMENSION [{CATALOG}].[Dimensions].[country_code] HIDDEN AS _XL_GROUPING3,"
    "DIMENSION [Dimensions].[country_code] NOT_RELATED_TO_FACTS FROM _XL_GROUPING3 "
    "( LEVEL [(All)],LEVEL [country_code1] GROUPING,LEVEL [country_code2] GROUPING,LEVEL [country_code],"
    "GROUP [country_code1].[Europe]] & co] ( MEMBER [Dimensions].[country_code].[DE],"
    "MEMBER [Dimensions].[country_code].[FR],"
    "GROUP [country_code2].[Core.[west]]] ( MEMBER [Dimensions].[country_code].[DE] ) ) ) )"
)


@pytest.mark.asyncio
async def test_every_name_the_view_gives_finds_its_own_member_again(router):
    """Nested groups, an Other under a group and names holding ] . & [ all
    round-trip: Excel sends back exactly the names it was given."""
    assert "Fault" not in await execute(_NESTED, session_id=SID)
    members = await discover("MDSCHEMA_MEMBERS", (
        f"<CUBE_NAME>Nested</CUBE_NAME><HIERARCHY_UNIQUE_NAME>{H}</HIERARCHY_UNIQUE_NAME>"), SID)
    grouped = [row for row in members if row["HIERARCHY_UNIQUE_NAME"] == H]
    assert {row["MEMBER_CAPTION"] for row in grouped} >= {"Europe] & co", "Core.[west]", "Other", "DE", "FR", "AE"}
    assert not [row for row in grouped if "&[" in row["MEMBER_UNIQUE_NAME"] and "MEMBER." in row["MEMBER_UNIQUE_NAME"]]
    for row in grouped:
        name = row["MEMBER_UNIQUE_NAME"].replace("&", "&amp;")
        found = await discover("MDSCHEMA_MEMBERS", (
            f"<CUBE_NAME>Nested</CUBE_NAME><MEMBER_UNIQUE_NAME>{name}</MEMBER_UNIQUE_NAME>"
            "<TREE_OP>8</TREE_OP>"), SID)
        assert [(item["MEMBER_UNIQUE_NAME"], item.get("PARENT_UNIQUE_NAME")) for item in found] == [
            (row["MEMBER_UNIQUE_NAME"], row.get("PARENT_UNIQUE_NAME"))], row
    # FR sits under Other at the second grouping level, inside the first group.
    fr, = [row for row in grouped if row["MEMBER_CAPTION"] == "FR"]
    europe = f"{H}.[country_code1].[GROUPMEMBER.[Europe]]]] & co]].[Dimensions]].[country_code]].[All]]]"
    assert fr["PARENT_UNIQUE_NAME"] == f"{H}.[country_code2].[{('OTHERMEMBER.' + europe).replace(']', ']]')}]"
    placed = _positions(await execute(
        "SELECT {[Measures].[base_amount]} ON 0, "
        f"{{{fr['PARENT_UNIQUE_NAME']}}} DIMENSION PROPERTIES PARENT_UNIQUE_NAME ON 1 FROM [Nested]",
        session_id=SID))
    assert [(item["UName"], item["PARENT_UNIQUE_NAME"], value) for item, value in placed] == [
        (fr["PARENT_UNIQUE_NAME"], europe, 20.0)]


@pytest.mark.asyncio
async def test_the_view_is_its_own_cube_not_a_perspective_of_the_catalogue(router):
    """SSAS lists a session cube with its own caption and no base cube; a
    BASE_CUBE_NAME of the catalogue declares it a perspective of that cube."""
    named, = await discover("MDSCHEMA_CUBES", _cube(), SID)
    listed = [row for row in await discover("MDSCHEMA_CUBES", "", SID) if row["CUBE_NAME"] == CUBE]
    base, = await discover("MDSCHEMA_CUBES", f"<CUBE_NAME>{CATALOG}</CUBE_NAME>", SID)
    for row in (named, *listed):
        assert row["CUBE_CAPTION"] == CUBE
        assert row.get("BASE_CUBE_NAME", "") in ("", CUBE)
        # SSAS gives a session cube no GUID; sharing the catalogue's made Excel
        # treat the two cubes as one and keep the grouping level after Ungroup.
        assert row.get("CUBE_GUID", "") != base.get("CUBE_GUID")
    assert listed, "the session's private cube is listed beside the catalogue"


@pytest.mark.asyncio
async def test_the_grouped_hierarchy_shows_its_all_level(router):
    rows = await discover("MDSCHEMA_LEVELS", _cube(), SID)
    all_level, = [row for row in rows if row["LEVEL_UNIQUE_NAME"] == f"{H}.[(All)]"]
    assert all_level["LEVEL_IS_VISIBLE"] == "true"


@pytest.mark.asyncio
async def test_results_name_the_cube_they_were_read_from(router):
    """Excel ties a result to the cube its CubeInfo names. Naming the catalogue
    for a query FROM the private view made Excel keep the catalogue's metadata
    for the grouped field, and save the grouping level without its name."""
    import re

    def cube_name(body: str) -> str:
        return re.search(r"<CubeInfo><Cube><CubeName>(.*?)</CubeName>", body).group(1)

    assert cube_name(await execute(LEVEL_QUERY, session_id=SID)) == CUBE
    assert cube_name(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [{CATALOG}]", session_id=SID)) == CATALOG


@pytest.mark.asyncio
@pytest.mark.parametrize("quoted,literal", [
    ('Acme "UK"', 'Acme &quot;UK&quot;'),
    ("Acme 'UK'", 'Acme &apos;UK&apos;'),
    ('Acme "UK"', 'Acme &#34;UK&#34;'),
])
async def test_grouped_quoted_keys_keep_distinct_discover_execute_and_echo_identities(router, monkeypatch, quoted, literal):
    """Bug-11972: XML decoding must retain one distinction per source key."""
    from xml.sax.saxutils import escape
    from src.dax.member_uname import escape_member_key

    group = 'Group "UK" & entities'
    facts = FactRouter([
        {"country_code": quoted, "base_amount": 7.0},
        {"country_code": literal, "base_amount": 20.0},
    ])
    install_modely(monkeypatch, facts)
    cube = "QuotedKeys"
    create = (CREATE.replace(f"[{CUBE}]", f"[{cube}]")
              .replace("country_codeXl_Grp_1", group)
              .replace("[DE]", f"[{escape_member_key(quoted)}]")
              .replace("[FR]", f"[{escape_member_key(literal)}]"))
    assert "Fault" not in await execute(create, session_id=SID)
    restrictions = f"<CUBE_NAME>{cube}</CUBE_NAME><HIERARCHY_UNIQUE_NAME>{H}</HIERARCHY_UNIQUE_NAME>"
    members = await discover("MDSCHEMA_MEMBERS", restrictions, SID)
    leafs = {row["MEMBER_CAPTION"]: row for row in members if row["MEMBER_CAPTION"] in {quoted, literal}}
    assert set(leafs) == {quoted, literal}
    assert len({row["MEMBER_UNIQUE_NAME"] for row in leafs.values()}) == 2
    group_row, = [row for row in members if row["MEMBER_CAPTION"] == group]
    # _children() must decode the quoted group path before counting its children.
    positions = _positions(await execute(LEVEL_QUERY.replace(CUBE, cube), session_id=SID))
    group_member, = [member for member, _ in positions if member["Caption"] == group]
    assert group_member["UName"] == group_row["MEMBER_UNIQUE_NAME"]
    assert int(group_member["DisplayInfo"]) & 0xFFFF == 2

    identities = []
    for key, value in ((quoted, 7.0), (literal, 20.0)):
        row = leafs[key]
        wire = row["MEMBER_UNIQUE_NAME"]
        echoed = _positions(await execute(
            f"SELECT {{[Measures].[base_amount]}} ON 0, {{{wire}}} "
            f"DIMENSION PROPERTIES PARENT_UNIQUE_NAME ON 1 FROM [{cube}]", session_id=SID))
        member, result = echoed[0]
        assert len(echoed) == 1 and result == value
        assert member["Caption"] == key
        assert member["UName"] == wire
        assert member["PARENT_UNIQUE_NAME"] == row["PARENT_UNIQUE_NAME"] == group_row["MEMBER_UNIQUE_NAME"]
        identities.append(member["UName"])
        found = await discover("MDSCHEMA_MEMBERS", f"<CUBE_NAME>{cube}</CUBE_NAME>"
            f"<MEMBER_UNIQUE_NAME>{escape(wire)}</MEMBER_UNIQUE_NAME><TREE_OP>8</TREE_OP>", SID)
        assert [(item["MEMBER_UNIQUE_NAME"], item["MEMBER_CAPTION"]) for item in found] == [(wire, key)]
    assert len(set(identities)) == 2


@pytest.mark.asyncio
async def test_group_and_other_say_how_many_members_they_hold(router):
    """SSAS gives each grouping member its real number of children (DisplayInfo
    low word, CHILDREN_CARDINALITY) even when they are not in the answer. Zero
    told Excel the group was a leaf, so the grouping level never became a field."""
    data = parse_dataset(await execute(LEVEL_QUERY, session_id=SID))
    assert data.fault is None, data.fault
    counts = {member["UName"]: (int(member["DisplayInfo"]) & 0xFFFF, member.get("CHILDREN_CARDINALITY"))
              for position in data.axes["Axis1"] for member in position}
    assert counts == {GROUP: (2, "2"), OTHER: (2, "2")}


@pytest.mark.asyncio
async def test_the_view_schema_is_dated_when_the_view_was_created(router):
    """SSAS dates a session cube's schema at its CREATE. The catalogue's old
    date told Excel the grouped field's metadata had not changed since its
    cache was built, so Excel kept the catalogue's field."""
    import re
    from datetime import datetime, timedelta, timezone

    view, = await discover("MDSCHEMA_CUBES", _cube(), SID)
    base, = await discover("MDSCHEMA_CUBES", f"<CUBE_NAME>{CATALOG}</CUBE_NAME>", SID)
    stamped = datetime.fromisoformat(view["LAST_SCHEMA_UPDATE"]).replace(tzinfo=timezone.utc)
    assert abs(datetime.now(timezone.utc) - stamped) < timedelta(minutes=5)
    assert view["LAST_SCHEMA_UPDATE"] != base["LAST_SCHEMA_UPDATE"]
    body = await execute(LEVEL_QUERY, session_id=SID)
    assert re.search(r"<LastSchemaUpdate[^>]*>(.*?)</LastSchemaUpdate>", body).group(1) == view["LAST_SCHEMA_UPDATE"]


@pytest.mark.asyncio
async def test_once_the_view_is_used_the_base_cube_reads_newer_than_it(router):
    """Excel keeps the view's schema date for its PivotCache. At Ungroup it
    reloads the catalogue's fields only if the catalogue reads newer; with the
    catalogue's old date it kept the grouped field and queried the catalogue
    for a level it does not have (Bug-10927)."""
    from datetime import datetime, timedelta

    view, = await discover("MDSCHEMA_CUBES", _cube(), SID)
    before, = await discover("MDSCHEMA_CUBES", f"<CUBE_NAME>{CATALOG}</CUBE_NAME>", SID)
    assert "Fault" not in await execute(LEVEL_QUERY, session_id=SID)
    after, = await discover("MDSCHEMA_CUBES", f"<CUBE_NAME>{CATALOG}</CUBE_NAME>", SID)
    created = datetime.fromisoformat(view["LAST_SCHEMA_UPDATE"])
    assert datetime.fromisoformat(after["LAST_SCHEMA_UPDATE"]) == created + timedelta(seconds=1)
    assert before["LAST_SCHEMA_UPDATE"] != after["LAST_SCHEMA_UPDATE"]
    # Fixed, so Excel reloads once rather than on every request.
    assert "Fault" not in await execute(LEVEL_QUERY, session_id=SID)
    again, = await discover("MDSCHEMA_CUBES", f"<CUBE_NAME>{CATALOG}</CUBE_NAME>", SID)
    assert again["LAST_SCHEMA_UPDATE"] == after["LAST_SCHEMA_UPDATE"]


@pytest.mark.asyncio
async def test_a_new_view_reads_newer_than_the_base_date_before_it(router):
    """A second Group must read newer than the date the first view left on the
    catalogue, or Excel keeps the catalogue's fields for the new view."""
    assert "Fault" not in await execute(LEVEL_QUERY, session_id=SID)
    base, = await discover("MDSCHEMA_CUBES", f"<CUBE_NAME>{CATALOG}</CUBE_NAME>", SID)
    second = CREATE.replace(CUBE, "modely_XL_GROUPING1", 1)
    assert "Fault" not in await execute(second, session_id=SID)
    view, = await discover("MDSCHEMA_CUBES", "<CUBE_NAME>modely_XL_GROUPING1</CUBE_NAME>", SID)
    assert view["LAST_SCHEMA_UPDATE"] > base["LAST_SCHEMA_UPDATE"]


@pytest.mark.asyncio
async def test_another_session_keeps_the_catalogue_date(router):
    await session_store.put("sid-other", "token", principal=OWNER)
    plain, = await discover("MDSCHEMA_CUBES", f"<CUBE_NAME>{CATALOG}</CUBE_NAME>", "sid-other")
    assert "Fault" not in await execute(LEVEL_QUERY, session_id=SID)
    still, = await discover("MDSCHEMA_CUBES", f"<CUBE_NAME>{CATALOG}</CUBE_NAME>", "sid-other")
    assert still["LAST_SCHEMA_UPDATE"] == plain["LAST_SCHEMA_UPDATE"]


# --- DISCOVER_SCHEMA_ROWSETS honours SchemaName (Bug-10927, Group crash) ---
# Excel asks for one rowset by SchemaName and reads row 0 to find where the
# visibility restriction sits. An unfiltered reply put DBSCHEMA_TABLES first;
# Excel found no visibility restriction and wrote one at index -1 of its own
# restriction array, corrupting its heap during Group.

def _schema_rowset_rows(restrictions=None):
    import xml.etree.ElementTree as _ET

    from src.dax import mdschema as _md

    xml = _md.build_discover_response(
        request_type="DISCOVER_SCHEMA_ROWSETS", catalog_name="modely",
        model_id="", measures=[], dimensions=[], restrictions=restrictions,
    )
    root = _ET.fromstring(xml[xml.index("<root"):xml.rindex("</root>") + 7])
    out = []
    for row in root:
        if not row.tag.endswith("}row"):
            continue
        name = next(c.text for c in row if c.tag.endswith("SchemaName"))
        restr = [
            next(g.text for g in r if g.tag.endswith("Name"))
            for r in row if r.tag.endswith("Restrictions")
        ]
        out.append((name, restr))
    return out


@pytest.mark.parametrize("schema, visibility, index", [
    ("MDSCHEMA_HIERARCHIES", "HIERARCHY_VISIBILITY", 8),
    ("MDSCHEMA_MEASURES", "MEASURE_VISIBILITY", 7),
])
def test_schema_rowsets_restricted_by_name_returns_that_rowset_first(schema, visibility, index):
    rows = _schema_rowset_rows({"SchemaName": [schema]})
    assert [name for name, _ in rows] == [schema]
    assert rows[0][1].index(visibility) == index


def test_schema_rowsets_unrestricted_lists_every_rowset():
    names = [name for name, _ in _schema_rowset_rows()]
    # The SSAS roster plus the Tabular rowsets the gateway answers (Bug-5430, Bug-10554).
    assert len(names) == 26
    assert "MDSCHEMA_HIERARCHIES" in names and "DBSCHEMA_TABLES" in names


def test_schema_rowsets_unknown_name_returns_no_rows():
    assert _schema_rowset_rows({"SchemaName": ["NO_SUCH_ROWSET"]}) == []


# --- A flat attribute's members name the attribute's own level (Bug-10927) ---
# The member source reports the level of any model hierarchy built on the same
# column (``Country``). MDSCHEMA_LEVELS names the attribute's own level; the
# member rows must name the same level, or Excel cannot place a member it looks
# up during a second Group and drops the Group.

def _level_unames(request_type, **extra):
    import re

    from src.dax import mdschema as _md

    xml = _md.build_discover_response(
        request_type=request_type, catalog_name="modely", model_id="m",
        measures=[], dimensions=[{"name": "country_code"}], **extra,
    )
    return re.findall(r"<LEVEL_UNIQUE_NAME>([^<]*)</LEVEL_UNIQUE_NAME>", xml)


def test_flat_attribute_member_level_matches_levels_rowset():
    member_data = {"country_code": {
        "members": [{"name": "AE", "ordinal": 0, "level": "Country"}],
        "levels": ["Country"],
    }}
    levels = _level_unames("MDSCHEMA_LEVELS", member_data=member_data)
    members = _level_unames(
        "MDSCHEMA_MEMBERS", member_data=member_data,
        restrictions={
            "MEMBER_UNIQUE_NAME": ["[Dimensions].[country_code].[AE]"],
            "TREE_OP": ["8"],
        },
    )
    assert members, "the member lookup returned no row"
    assert set(members) <= set(levels)
    assert all(not name.endswith("[Country]") for name in levels + members)


async def test_grouping_a_lower_level_shows_the_expanded_parent_the_groups_and_their_members(
    monkeypatch, grouping_session,
):
    """Bug-19604: Excel expands the parent, then the whole new grouping level."""
    geo = "[Hierarchies].[Geography Channel]"
    install_modely(monkeypatch, FactRouter([
        {"country_code": country, "city_name": city, "channel_name": "Web", "base_amount": amount}
        for country, city, amount in (("DE", "Berlin", 1.0), ("GB", "Leeds", 10.0),
                                      ("GB", "London", 20.0), ("GB", "York", 40.0))
    ]))
    assert "Fault" not in await execute(
        f"CREATE SESSION CUBE [{CUBE}] FROM [{CATALOG}] ( MEASURE [{CATALOG}].[base_amount],"
        f"DIMENSION [{CATALOG}].{geo} HIDDEN AS _XL_GROUPING21,"
        f"DIMENSION {geo} NOT_RELATED_TO_FACTS FROM _XL_GROUPING21 "
        "( LEVEL [(All)],LEVEL [Country],LEVEL [Country1] GROUPING,LEVEL [City],LEVEL [Channel],"
        "GROUP [Country1].[CityXl_Grp_1] "
        f"( MEMBER {geo}.[City].&[GB]&[Leeds],MEMBER {geo}.[City].&[GB]&[York] ) ) )", session_id=SID)
    expanded = f"DrilldownMember({{{{{geo}.[Country].Members}}}},{{{geo}.[Country].&[GB]}})"
    body = await execute(
        f"SELECT {{[Measures].[base_amount]}} ON 0, NON EMPTY Hierarchize(AddCalculatedMembers("
        f"{{DrilldownLevel({{{expanded}}},{geo}.[Country1])}})) ON 1 FROM [{CUBE}]", session_id=SID)
    assert [(member["Caption"], value) for member, value in _positions(body)] == [
        ("DE", 1), ("GB", 70), ("CityXl_Grp_1", 50), ("Leeds", 10), ("York", 40),
        ("Other", 20), ("London", 20),
    ]


def test_a_saved_list_may_use_every_name_the_catalogue_offers():
    """Bug-13434: saving a list refuses unknown names, never one a client was given."""
    from shared.semantic.named_set_binding import NamedSetSurface
    from shared.semantic.named_set_references import named_set_reference_error
    from src.dax.cube_model import build_cube_dimensions
    from src.dax.mdschema import _rows_hierarchies, _rows_levels

    def hierarchy(key, name, levels, kind="standard"):
        return {"id": key, "name": name, "dimension_kind": kind, "levels": [
            {"id": f"{key}{n}", "name": level, "ordinal": n,
             "key_attribute_source": "physical_column", "key_attribute_id": f"{key}-c{n}"}
            for n, level in enumerate(levels)
        ]}

    dimensions = [
        {"id": "d1", "name": "country"}, {"id": "d2", "name": "odd ]name"}, {"id": "d3", "name": "Region Tree"},
        {"id": "d4", "name": "order_date", "is_time_dim": True, "time_grain": "day"},
    ]
    hierarchies = [
        hierarchy("h", "Region Tree", ("Region", "City")), hierarchy("s", "Single", ("Only",)),
        hierarchy("t", "Calendar", ("Year", "Month"), "time"),
    ]
    measures = [{"name": "Revenue"}]
    surface = NamedSetSurface.from_objects(dimensions, measures, hierarchies)
    cube = build_cube_dimensions(dimensions, hierarchies)
    levels = [row["LEVEL_UNIQUE_NAME"] for row in _rows_levels("m", cube, {}, measures=measures)
              if row["DIMENSION_UNIQUE_NAME"] != "[Measures]"]
    members = [row["DEFAULT_MEMBER"] for row in _rows_hierarchies("m", cube, measures) if row.get("DEFAULT_MEMBER")]
    names = [f"{name}.Members" for name in levels] + members + ["[Measures].[Revenue]"]
    assert {"[Dimensions].[country].[country].Members", "[Hierarchies].[Region Tree].[City].Members",
            "[Time].[Calendar].[Month].Members"} <= set(names)
    refused = {name: named_set_reference_error(f"{{{name}}}", surface) for name in names}
    assert not {name: error for name, error in refused.items() if error}

    unknown = "Filter(CrossJoin([Dimensions].[area].Members, [Hierarchies].[Region Tree].[Street].Members), [Measures].[Profit] > 1)"
    error = named_set_reference_error(unknown, surface)
    for name in ("[Dimensions].[area]", "[Measures].[Profit]", "[Hierarchies].[Region Tree].[Street]"):
        assert name in error
    assert "[country]" not in error
