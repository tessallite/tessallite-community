"""Bug-10936 — Excel's MDX Calculated Measure: CREATE SESSION MEMBER.

Excel defines a calculated measure once per session::

    CREATE SESSION MEMBER [modely].[Measures].[Net harness] AS
        [Measures].[base_amount] - [Measures].[chargeback_amount] ...

and then names it in ordinary queries. The gateway refused the CREATE ("could
not be parsed by the structured MDX parser"), so no calculated measure could be
made in Excel.

Driven through the real ``_handle_execute`` with the query router replaced by
an in-memory fact table; the calculated value is produced by the existing
WITH MEMBER evaluation.

Test escape: no test sent a session-scoped CREATE; calculated members were only
tested as WITH MEMBER declarations inside one statement. Guard: this file and
the real-Excel scenario 38 in tests/excel-xmla. Tier: T2.
"""
from __future__ import annotations

import pytest

from modely_excel_support import (
    CATALOG, ROWSET, FactRouter, discover, execute, install_modely, parse_dataset,
)
from src.dax import session_calc_members, session_cubes, session_store
from src.dax.cube_model import (
    build_cube_dimensions, dimension_unique_name_for, hierarchy_unique_name_for,
)
from src.dax.ts_mdx_parser import (
    parse_mdx, parse_session_cube_drop, parse_session_cube_statement,
    parse_session_member_statement,
)

SID = "sid-excel"
OWNER = ("acme-demo", "2cef7279-0641-4406-9676-8d93ccc8b7b3")
EXCEL_CREATE = (
    "CREATE SESSION MEMBER [modely].[Measures].[Net harness] AS "
    "[Measures].[base_amount] - [Measures].[chargeback_amount], "
    'FORMAT_STRING = "#,##0.00", VISIBLE = 1'
)
PIVOT = (
    "SELECT {[Measures].[base_amount],[Measures].[chargeback_amount],"
    "[Measures].[Net harness]} DIMENSION PROPERTIES PARENT_UNIQUE_NAME,"
    "HIERARCHY_UNIQUE_NAME ON COLUMNS , NON EMPTY Hierarchize("
    "{[country_code].[country_code].[country_code].Members}) "
    "DIMENSION PROPERTIES PARENT_UNIQUE_NAME,HIERARCHY_UNIQUE_NAME ON ROWS "
    f"FROM [{CATALOG}] CELL PROPERTIES VALUE, FORMAT_STRING"
)

# AE has no chargeback at all (an empty cell), DE has one, FR has neither.
_FACTS = [
    {"country_code": "AE", "base_amount": 9.0, "chargeback_amount": None},
    {"country_code": "DE", "base_amount": 10.0, "chargeback_amount": 4.0},
    {"country_code": "DE", "base_amount": 5.0, "chargeback_amount": None},
    {"country_code": "EG", "base_amount": None, "chargeback_amount": 2.5},
]


@pytest.fixture
async def session(monkeypatch, tmp_path):
    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(tmp_path / "sessions.json"))
    session_store._reset_for_tests()
    await session_store.put(SID, "token", principal=OWNER)
    router = FactRouter(_FACTS)
    install_modely(monkeypatch, router)
    yield router
    session_store._reset_for_tests()


def _rows(body: str) -> dict[str, list[float | None]]:
    data = parse_dataset(body)
    assert data.fault is None, data.fault
    return {
        caption[0]: [None if v is None else float(v) for v in row]
        for caption, row in zip(data.captions("Axis1"), data.grid())
    }


# ---------------------------------------------------------------------------
# The statements
# ---------------------------------------------------------------------------

def test_create_session_member_is_read_as_a_member_definition():
    parsed = parse_session_member_statement(EXCEL_CREATE)

    assert parsed is not None and parsed.created is not None
    assert parsed.created.name == "[modely].[Measures].[Net harness]"
    assert parsed.created.expression == (
        "[Measures].[base_amount] - [Measures].[chargeback_amount]"
    )
    assert parsed.created.properties == {"FORMAT_STRING": "#,##0.00", "VISIBLE": "1"}


@pytest.mark.parametrize("statement, name", [
    ("CREATE MEMBER CURRENTCUBE.[Measures].[x] AS '[Measures].[a] * 2'",
     "CURRENTCUBE.[Measures].[x]"),
    ("create session calculated member [Measures].[x] as 1", "[Measures].[x]"),
])
def test_other_spellings_of_create_member(statement, name):
    parsed = parse_session_member_statement(statement)
    assert parsed is not None and parsed.created.name == name


def test_drop_member_names_the_members():
    parsed = parse_session_member_statement(
        "DROP MEMBER [modely].[Measures].[Net harness], [Measures].[x]"
    )
    assert parsed.dropped == ("[modely].[Measures].[Net harness]", "[Measures].[x]")


@pytest.mark.parametrize("statement", [
    "CREATE SESSION MEMBER [modely].[Measures].[x]",          # no formula
    "CREATE SESSION MEMBER AS 1",                              # no name
    "CREATE SESSION CUBE [x] FROM [modely]",                   # not a member
    "DROP MEMBER",
    f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [{CATALOG}]",
])
def test_anything_else_is_not_a_session_member_statement(statement):
    assert parse_session_member_statement(statement) is None


# ---------------------------------------------------------------------------
# Through Execute
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_created_measure_is_usable_by_later_queries_of_the_session(session):
    created = await execute(EXCEL_CREATE, session_id=SID)
    assert "Fault" not in created and "xml-analysis:empty" in created
    assert session.sql == []  # defining a member runs nothing

    rows = _rows(await execute(PIVOT, session_id=SID))

    # base, chargeback, base - chargeback; an empty operand counts as zero.
    assert rows["AE"] == [9.0, None, 9.0]
    assert rows["DE"] == [15.0, 4.0, 11.0]
    assert rows["EG"] == [None, 2.5, -2.5]
    # The source is asked for the two operands only: the member is arithmetic
    # on returned values.
    assert all("Net harness" not in sql for sql in session.sql)


@pytest.mark.asyncio
async def test_both_operands_empty_gives_an_empty_cell(session, monkeypatch):
    install_modely(monkeypatch, FactRouter([
        {"country_code": "AE", "tax_amount": None, "commission_amount": None},
        {"country_code": "DE", "tax_amount": 1.5, "commission_amount": None},
    ]))
    await execute(
        "CREATE SESSION MEMBER [modely].[Measures].[Fees] AS "
        "[Measures].[tax_amount] + [Measures].[commission_amount]",
        session_id=SID,
    )

    body = await execute(
        "SELECT {[Measures].[Fees]} ON COLUMNS, "
        "{[country_code].[country_code].[country_code].Members} ON ROWS "
        f"FROM [{CATALOG}]",
        session_id=SID,
    )
    assert _rows(body) == {"AE": [None], "DE": [1.5]}


@pytest.mark.asyncio
async def test_the_measure_belongs_to_its_session_only(session):
    await execute(EXCEL_CREATE, session_id=SID)
    await session_store.put("sid-other", "token", principal=OWNER)

    data = parse_dataset(await execute(PIVOT, session_id="sid-other"))

    assert data.fault and "Net harness" in data.fault


@pytest.mark.asyncio
async def test_drop_member_removes_it(session):
    await execute(EXCEL_CREATE, session_id=SID)
    dropped = await execute(
        "DROP MEMBER [modely].[Measures].[Net harness]", session_id=SID,
    )
    assert "Fault" not in dropped

    data = parse_dataset(await execute(PIVOT, session_id=SID))
    assert data.fault and "Net harness" in data.fault
    assert await session_calc_members.session_members(SID, CATALOG) == []


@pytest.mark.asyncio
async def test_creating_the_same_name_again_replaces_the_formula(session):
    await execute(EXCEL_CREATE, session_id=SID)
    await execute(
        "CREATE SESSION MEMBER [modely].[Measures].[Net harness] AS "
        "[Measures].[base_amount] + [Measures].[chargeback_amount]",
        session_id=SID,
    )

    assert _rows(await execute(PIVOT, session_id=SID))["DE"] == [15.0, 4.0, 19.0]
    assert len(await session_calc_members.session_members(SID, CATALOG)) == 1


@pytest.mark.asyncio
async def test_a_session_member_may_use_another(session):
    await execute(EXCEL_CREATE, session_id=SID)
    await execute(
        "CREATE SESSION MEMBER [modely].[Measures].[Twice] AS "
        "'[Measures].[Net harness] * 2'",
        session_id=SID,
    )

    body = await execute(
        "SELECT {[Measures].[Twice]} ON COLUMNS, "
        "{[country_code].[country_code].[country_code].Members} ON ROWS "
        f"FROM [{CATALOG}]",
        session_id=SID,
    )
    assert _rows(body)["DE"] == [22.0]


@pytest.mark.asyncio
async def test_a_member_declared_in_the_statement_wins(session):
    await execute(EXCEL_CREATE, session_id=SID)

    body = await execute(
        "WITH MEMBER [Measures].[Net harness] AS [Measures].[base_amount] * 10 "
        "SELECT {[Measures].[Net harness]} ON COLUMNS, "
        "{[country_code].[country_code].[country_code].Members} ON ROWS "
        f"FROM [{CATALOG}]",
        session_id=SID,
    )
    assert _rows(body)["DE"] == [150.0]


@pytest.mark.asyncio
async def test_a_formula_the_gateway_cannot_evaluate_is_an_error_not_a_blank(session):
    """The calculated-member owner refuses it when a query uses it."""
    await execute(
        "CREATE SESSION MEMBER [modely].[Measures].[Bad] AS "
        "NoSuchFunction([Measures].[base_amount])",
        session_id=SID,
    )

    data = parse_dataset(await execute(
        "SELECT {[Measures].[Bad]} ON COLUMNS, "
        "{[country_code].[country_code].[country_code].Members} ON ROWS "
        f"FROM [{CATALOG}]",
        session_id=SID,
    ))
    assert data.fault


@pytest.mark.asyncio
async def test_create_without_a_session_is_refused(session):
    data = parse_dataset(await execute(EXCEL_CREATE, session_id=""))
    assert data.fault and "session" in data.fault


@pytest.mark.asyncio
async def test_definitions_survive_a_token_refresh_and_a_restart(session):
    await execute(EXCEL_CREATE, session_id=SID)
    await session_store.put(SID, "token-2", principal=OWNER)       # every request re-puts the token
    await session_store.flush_now()
    session_store._loaded = False                  # as after a gateway restart
    session_store._cache.clear()

    assert _rows(await execute(PIVOT, session_id=SID))["DE"] == [15.0, 4.0, 11.0]


def _member(name: str) -> str:
    return f"CREATE SESSION MEMBER [modely].[Measures].[{name}] AS [Measures].[base_amount] * 2"


@pytest.mark.asyncio
async def test_calculated_member_limit_counts_names_and_allows_replacement(session, monkeypatch):
    """Guards Bug-14160: a session holds a bounded number of calculated
    members, every catalog together. Replacing a member takes no further
    place and dropping one frees its place."""
    monkeypatch.setattr(session_calc_members, "system_snapshot_get", lambda key: 2)
    await execute(_member("A"), session_id=SID)
    await session_calc_members.apply_statement(
        SID, "other_catalog", _member("B"), parse_session_member_statement(_member("B")),
    )
    assert "Fault" not in await execute(_member("A"), session_id=SID)     # replaced in place

    refused = parse_dataset(await execute(_member("C"), session_id=SID))
    assert refused.fault and "limit of 2 calculated members" in refused.fault
    assert [m["name"] for m in await session_calc_members.session_members(SID, CATALOG)] == [
        "[Measures].[A]",
    ]
    with monkeypatch.context() as settings:
        settings.setattr(session_calc_members, "system_snapshot_get", lambda key: 1)
        replacement = _member("A").replace("* 2", "* 3")
        assert "Fault" not in await execute(replacement, session_id=SID)
        members = await session_calc_members.session_members(SID, CATALOG)
        assert len(members) == 1 and members[0]["expression"].endswith("* 3")
    await execute("DROP MEMBER [modely].[Measures].[A]", session_id=SID)
    assert "Fault" not in await execute(_member("C"), session_id=SID)


def test_only_referenced_members_are_declared():
    members = [
        {"name": "[Measures].[Net]", "definition": " AS [Measures].[a] - [Measures].[b]"},
        {"name": "[Measures].[Unused]", "definition": " AS 1"},
    ]
    untouched = "SELECT {[Measures].[a]} ON 0 FROM [m]"
    assert session_calc_members.declare_in_statement(untouched, members) == untouched

    declared = session_calc_members.declare_in_statement(
        'DRILLTHROUGH MAXROWS 10 SELECT {[Measures].[Net]} ON 0 FROM [m]', members,
    )
    parsed = parse_mdx(declared)
    assert not parsed.has_error and parsed.is_drillthrough
    assert [m.name for m in parsed.with_members] == ["[Measures].[Net]"]


# ---------------------------------------------------------------------------
# Discover: the measure is listed for its session
# ---------------------------------------------------------------------------

_discover = discover
_ROWSET = f"{{{ROWSET}}}"


# What Excel asks right after CREATE SESSION MEMBER (TREE_OP 8 = the member itself).
_SELF = (
    f"<CUBE_NAME>{CATALOG}</CUBE_NAME>"
    "<MEMBER_UNIQUE_NAME>[Measures].[Net harness]</MEMBER_UNIQUE_NAME>"
    "<TREE_OP>8</TREE_OP>"
)


@pytest.mark.asyncio
async def test_excel_finds_the_created_measure_as_a_member(session):
    assert await _discover("MDSCHEMA_MEMBERS", _SELF, SID) == []

    await execute(EXCEL_CREATE, session_id=SID)
    rows = await _discover("MDSCHEMA_MEMBERS", _SELF, SID)

    assert [(r["MEMBER_UNIQUE_NAME"], r["MEMBER_TYPE"], r["MEMBER_CAPTION"]) for r in rows] == [
        ("[Measures].[Net harness]", "4", "Net harness"),
    ]
    # Excel reads the formula here, and only here, to leave the measure out of
    # the grouping view it creates.
    assert rows[0]["EXPRESSION"] == "[Measures].[base_amount] - [Measures].[chargeback_amount]"
    # A model measure is still an ordinary measure member.
    base = await _discover(
        "MDSCHEMA_MEMBERS",
        "<MEMBER_UNIQUE_NAME>[Measures].[base_amount]</MEMBER_UNIQUE_NAME><TREE_OP>8</TREE_OP>",
        SID,
    )
    assert [(r["MEMBER_TYPE"], r.get("EXPRESSION")) for r in base] == [("3", None)]


@pytest.mark.asyncio
async def test_the_created_measure_is_listed_as_calculated_for_its_session_only(session):
    await execute(EXCEL_CREATE, session_id=SID)
    await session_store.put("sid-other", "token", principal=OWNER)

    mine = {r["MEASURE_NAME"]: r for r in await _discover("MDSCHEMA_MEASURES", "", SID)}
    theirs = {r["MEASURE_NAME"] for r in await _discover("MDSCHEMA_MEASURES", "", "sid-other")}

    assert mine["Net harness"]["MEASURE_AGGREGATOR"] == "127"
    assert mine["Net harness"]["EXPRESSION"] == (
        "[Measures].[base_amount] - [Measures].[chargeback_amount]"
    )
    assert mine["base_amount"]["EXPRESSION"] == ""
    assert "Net harness" not in theirs and "base_amount" in theirs


_FIELD = "[Dimensions].[country_code]"
_REPORT = f"Hierarchize(AddCalculatedMembers({{DrilldownLevel({{{_FIELD}.[All]}})}}))"


@pytest.mark.asyncio
@pytest.mark.parametrize("name, reserved", [
    ("Neighbours", f"{_FIELD}.[~TessalliteKey:v1:~g:Ik5laWdoYm91cnMi]"),
    # The same name as a member of the field: two separate items.
    ("AE", f"{_FIELD}.[~TessalliteKey:v1:~g:IkFFIg]"),
])
async def test_excel_creates_a_calculated_member_on_a_field_and_shows_it(session, name, reserved):
    """Excel's own sequence: create, evaluate, look up, then the report (Bug-19533)."""
    lookup = f"<MEMBER_UNIQUE_NAME>{reserved}</MEMBER_UNIQUE_NAME><TREE_OP>8</TREE_OP>"
    assert await _discover("MDSCHEMA_MEMBERS", lookup, SID) == []

    await execute(
        f"CREATE SESSION MEMBER [{CATALOG}].{_FIELD}.[All].[{name}] AS "
        f"Aggregate({{{_FIELD}.[AE],{_FIELD}.[DE]}})", session_id=SID,
    )
    check = parse_dataset(await execute(
        f"SELECT {{{_FIELD}.[All].[{name}]}} ON 0 FROM [{CATALOG}] CELL PROPERTIES CELL_ORDINAL",
        session_id=SID,
    ))
    assert check.unames("Axis0") == [(reserved,)]
    [row] = await _discover("MDSCHEMA_MEMBERS", lookup, SID)
    assert (row["MEMBER_UNIQUE_NAME"], row["MEMBER_TYPE"], row["MEMBER_CAPTION"],
            row["PARENT_UNIQUE_NAME"]) == (reserved, "4", name, f"{_FIELD}.[All]")

    report = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON COLUMNS, NON EMPTY {_REPORT} ON ROWS "
        f"FROM [{CATALOG}]", session_id=SID,
    ))
    assert report.fault is None, report.fault
    cells = {uname[0]: float(row[0]) for uname, row in zip(report.unames("Axis1"), report.grid())}
    assert cells == {
        f"{_FIELD}.[All]": 24.0, f"{_FIELD}.[AE]": 9.0, f"{_FIELD}.[DE]": 15.0, reserved: 24.0,
    }


_CROSSED_MEASURES = [("sum", "base_amount"), ("avg", "avg_transaction"), ("count_distinct", "customers")]
# (country, account type, amount, customer): the blank account type has facts of its own.
_CROSSED = [
    ("AE", "A", 1.0, "c1"), ("AE", "B", 2.0, "c2"), ("AE", None, 4.0, "c1"), ("DE", "A", 8.0, "c1"),
    ("DE", "B", 16.0, "c3"), ("DE", "B", 32.0, "c2"), ("EG", "A", 128.0, "c5"), ("FR", None, 512.0, "c6"),
]
_GROUPS = {"Neighbours": {"AE", "DE"}, "Pair": {"DE", "EG"}}


def _crossed_value(aggregation, country, account):
    facts = [
        (amount, customer) for c, a, amount, customer in _CROSSED
        if (country == "All" or c in _GROUPS.get(country, {country}))
        and (account == "All" or (a or "(blank)") == account)
    ]
    if not facts:
        return None
    amounts = [amount for amount, _customer in facts]
    return {"sum": sum(amounts), "avg": sum(amounts) / len(amounts),
            "count_distinct": len({customer for _amount, customer in facts})}[aggregation]


@pytest.mark.asyncio
@pytest.mark.parametrize("layout", ["group outside", "group inside", "crossed"])
async def test_calculated_members_have_every_total_of_a_second_field(session, monkeypatch, layout):
    """Each cell is the measure over the whole group, a total never the sum of cells (Bug-19535)."""
    router = FactRouter([
        {"country_code": country, "account_type": account, "base_amount": amount,
         "avg_transaction": amount, "customers": customer}
        for country, account, amount, customer in _CROSSED
    ])
    install_modely(
        monkeypatch, router, dimensions=[{"id": n, "name": n} for n in ("country_code", "account_type")],
        measures=[{"id": name, "name": name, "default_agg": agg} for agg, name in _CROSSED_MEASURES],
    )
    for name, members in _GROUPS.items():
        listed = ",".join(f"{_FIELD}.&[{member}]" for member in sorted(members))
        await execute(
            f"CREATE SESSION MEMBER [{CATALOG}].{_FIELD}.[All].[{name}] AS Aggregate({{{listed}}})", session_id=SID,
        )
    second = _REPORT.replace("country_code", "account_type")
    measures = "{" + ",".join(f"[Measures].[{name}]" for _agg, name in _CROSSED_MEASURES) + "}"
    columns, rows = {
        "group outside": (measures, f"CrossJoin({_REPORT}, {second})"),
        "group inside": (measures, f"CrossJoin({second}, {_REPORT})"),
        "crossed": (f"NON EMPTY CrossJoin({_REPORT}, {measures})", second),
    }[layout]
    data = parse_dataset(await execute(
        f"SELECT {columns} ON COLUMNS, NON EMPTY {rows} ON ROWS FROM [{CATALOG}]", session_id=SID,
    ))

    assert data.fault is None, data.fault
    # One statement answers a group for all members of the other field: two groups,
    # two measures that do not add up, two levels of total.
    assert sum(" IN (" in sql for sql in router.sql) == 2 * 2 * 2
    countries = ["All", "AE", "DE", "EG", "FR", "Neighbours", "Pair"]
    accounts = ["All", "A", "B", "(blank)"]
    names = {name for _agg, name in _CROSSED_MEASURES}
    cells, shown = {}, []
    for row, values in zip(data.captions("Axis1"), data.grid(), strict=True):
        for column, value in zip(data.captions("Axis0"), values, strict=True):
            place = (*row, *column)
            [measure] = [part for part in place if part in names]
            fields = ["All" if part.startswith("All ") else part for part in place if part != measure]
            country, account = fields if layout == "group outside" else fields[::-1]
            cells[country, account, measure] = None if value is None else float(value)
            shown.append((country, account))
    assert {key: value for key, value in cells.items() if value is not None} == {
        (country, account, name): pytest.approx(value)
        for country in countries for account in accounts for agg, name in _CROSSED_MEASURES
        if (value := _crossed_value(agg, country, account)) is not None
    }
    # The groups stand behind the members of their field, below each account type.
    for account in accounts:
        order = list(dict.fromkeys(country for country, below in shown if below == account))
        assert order == [country for country in countries if country in order]


@pytest.mark.asyncio
async def test_a_calculated_member_is_listed_before_a_measure_is_chosen(session):
    """A field placed first, without values, still shows its members (Bug-19535)."""
    await execute(
        f"CREATE SESSION MEMBER [{CATALOG}].{_FIELD}.[All].[Neighbours] AS "
        f"Aggregate({{{_FIELD}.[AE],{_FIELD}.[DE]}})", session_id=SID,
    )
    data = parse_dataset(await execute(
        f"SELECT NON EMPTY {_REPORT} ON COLUMNS FROM [{CATALOG}]", session_id=SID,
    ))
    assert data.fault is None, data.fault
    assert [name for name, in data.captions("Axis0")] == [
        "All country_code", "AE", "DE", "EG", "Neighbours",
    ]


# Bug-10927: the grouping view retains declarations, never a cached grant.
_H = "[Dimensions].[country_code]"


def _ssas_member(level: str, body: str) -> str:
    """A grouping-level member as SSAS names it (Bug-10927): the body, which
    holds the parent's own name, is one bracket with its ] doubled."""
    return f"{_H}.[{level}].[{body.replace(']', ']]')}]"


def _ssas_group(level: str, name: str, parent: str = f"{_H}.[All]") -> str:
    return _ssas_member(level, f"GROUPMEMBER.[{name.replace(']', ']]')}].{parent}")


def _ssas_other(level: str, parent: str = f"{_H}.[All]") -> str:
    return _ssas_member(level, f"OTHERMEMBER.{parent}")


_GROUP_CUBE = f'''CREATE SESSION CUBE [Grouped]] countries] FROM [{CATALOG}]
  (MEASURE [{CATALOG}].[base_amount] AS [Amount],
   DIMENSION [{CATALOG}].[Dimensions].[country_code] HIDDEN AS _XL_GROUPING77,
   DIMENSION [Dimensions].[country_code] NOT_RELATED_TO_FACTS FROM _XL_GROUPING77
     (LEVEL [(All)], LEVEL [Country1] GROUPING, LEVEL [country_code],
      GROUP [Country1].[Europe]] west]
        (MEMBER [Dimensions].[country_code].&[DE],
         MEMBER [Dimensions].[country_code].&[FR])))'''


def _bind_grouped_cube(statement=_GROUP_CUBE, *, dimensions=None, measures=None):
    from modely_excel_support import modely_dimensions, modely_measures

    parsed = parse_session_cube_statement(statement)
    assert parsed is not None
    return session_cubes.bind_definition(
        parsed, measures if measures is not None else modely_measures(),
        build_cube_dimensions(dimensions if dimensions is not None else modely_dimensions(), []),
    )


@pytest.mark.asyncio
async def test_created_group_cube_is_discovered_only_in_its_live_session(session):
    created = await execute(_GROUP_CUBE, session_id=SID)
    assert "Fault" not in created, created
    assert session.sql == []
    restrictions = "<CUBE_NAME>Grouped] countries</CUBE_NAME>"
    levels = await _discover("MDSCHEMA_LEVELS", restrictions, SID)
    assert [(r["LEVEL_NAME"], r["LEVEL_NUMBER"]) for r in levels
            if r["HIERARCHY_UNIQUE_NAME"] == "[Dimensions].[country_code]"] == [
                ("(All)", "0"), ("Country1", "1"), ("country_code", "2"),
            ]
    assert all(r["CATALOG_NAME"] == CATALOG for r in levels)
    assert all(r["CUBE_NAME"] == "Grouped] countries" for r in levels)
    assert await _discover("MDSCHEMA_LEVELS", restrictions, "sid-other") == []
    await session_store.delete(SID)
    assert await _discover("MDSCHEMA_LEVELS", restrictions, SID) == []


@pytest.mark.parametrize("statement, name", [
    ("DROP SESSION CUBE [modely_XL_GROUPING0]", "[modely_XL_GROUPING0]"),
    ("drop session cube [Grouped]] countries];", "[Grouped]] countries]"),
])
def test_drop_session_cube_names_the_cube(statement, name):
    assert parse_session_cube_drop(statement) == name


@pytest.mark.parametrize("statement", [
    "DROP MEMBER [Measures].[x]", "REFRESH CUBE [modely]", _GROUP_CUBE,
    "DROP SESSION CUBE", f"SELECT {{}} ON 0 FROM [{CATALOG}]",
])
def test_anything_else_is_not_a_session_cube_drop(statement):
    assert parse_session_cube_drop(statement) is None


@pytest.mark.asyncio
async def test_drop_session_cube_removes_the_view_so_excel_can_create_the_next(session):
    """Bug-11501: to add a second group Excel drops its view and creates a new
    one with both groups; a refused DROP made Excel abandon the Group."""
    restrictions = "<CUBE_NAME>Grouped] countries</CUBE_NAME>"
    assert "Fault" not in await execute(_GROUP_CUBE, session_id=SID)
    other = await execute("DROP SESSION CUBE [Grouped]] countries]", session_id="sid-other")
    assert "Fault" in other
    assert await _discover("MDSCHEMA_LEVELS", restrictions, SID)

    dropped = await execute("DROP SESSION CUBE [Grouped]] countries]", session_id=SID)
    assert "Fault" not in dropped, dropped
    assert session.sql == []
    assert await _discover("MDSCHEMA_LEVELS", restrictions, SID) == []

    assert "Fault" not in await execute(_GROUP_CUBE, session_id=SID)
    assert await _discover("MDSCHEMA_LEVELS", restrictions, SID)


@pytest.mark.asyncio
async def test_drop_of_a_view_the_session_does_not_have_is_an_error(session):
    body = await execute("DROP SESSION CUBE [modely_XL_GROUPING9]", session_id=SID)
    assert "Fault" in body and "modely_XL_GROUPING9" in body


@pytest.mark.asyncio
@pytest.mark.parametrize("catalogued", [True, False])
async def test_grouped_level_holds_ungrouped_members_in_one_other_member(session, monkeypatch, catalogued):
    """Owner decision 2026-10-15: every member outside the groups sits under one
    "Other" member of the grouping level, as Excel shows it; its value is the
    router's answer over those members' source rows."""
    router = FactRouter([
        {"country_code": "DE", "base_amount": 10.0},
        {"country_code": "DE", "base_amount": 30.0},
        {"country_code": "FR", "base_amount": 20.0},
        {"country_code": "AE", "base_amount": 5.0},
        {"country_code": "GB", "base_amount": 7.0},
    ])
    from modely_excel_support import modely_dimensions, modely_measures
    from src.dax import xmla_server
    import sqlglot

    dimensions, measures = modely_dimensions(), modely_measures()
    country = next(field for field in dimensions if field["name"] == "country_code")
    amount = next(field for field in measures if field["name"] == "base_amount")
    install_modely(
        monkeypatch, router,
        dimensions=[field for field in dimensions if catalogued or field is not country],
        measures=[field for field in measures if catalogued or field is not amount],
    )
    definition = _GROUP_CUBE
    allow_key = catalogued
    if not catalogued:
        date_key = {"kind": "dimension", "name": "OrderDate", "data_type": "date", "is_time_dim": True}
        definition = _GROUP_CUBE.replace(
            "(MEASURE", f"(DIMENSION [{CATALOG}].[Time].[OrderDate], MEASURE", 1,
        )

        async def resolve(*args, **kwargs):
            return "model-1", "project-1", None, "v1"

        async def discover_model(*args, **kwargs):
            return "model-1", "project-1", None, "v1", "", ""

        async def bind(model_id, statements, token, **scope):
            assert model_id == "model-1" and scope["deployed_version_id"] == "v1"
            assert [sqlglot.parse_one(sql, read="postgres").named_selects for sql in statements] == [
                ["base_amount"], ["country_code"], ["orderdate"],
            ]
            fields = [{**amount, "kind": "measure"}, date_key]
            return [*fields, {**country, "kind": "dimension"}] if allow_key else fields

        monkeypatch.setattr(xmla_server, "_resolve_model_id", resolve)
        monkeypatch.setattr(xmla_server, "_resolve_fresh_model", discover_model)
        monkeypatch.setattr(xmla_server, "bound_join_key_fields", bind)
        rejected = parse_dataset(await execute(definition, session_id=SID))
        assert rejected.fault and "source dimension" in rejected.fault
        assert router.sql == []
        allow_key = True

    assert "Fault" not in await execute(definition, session_id=SID)
    assert "Fault" not in await execute("REFRESH CUBE [Grouped]] countries]", session_id=SID)
    statement = (
        "SELECT {[Measures].[Amount]} ON 0, "
        "{[Dimensions].[country_code].[Country1].Members} ON 1 "
        "FROM [Grouped]] countries]"
    )
    body = await execute(statement, session_id=SID)
    assert _rows(body) == {"Europe] west": [60.0], "Other": [12.0]}, (body, router.sql)
    # Expanding "Other" shows the countries outside the group, by their own names.
    children = await _discover(
        "MDSCHEMA_MEMBERS",
        "<CUBE_NAME>Grouped] countries</CUBE_NAME>"
        "<MEMBER_UNIQUE_NAME>[Dimensions].[country_code].[Country1].&amp;[Other]</MEMBER_UNIQUE_NAME>"
        "<TREE_OP>1</TREE_OP>",
        SID,
    )
    assert sorted(row["MEMBER_CAPTION"] for row in children) == ["AE", "GB"]
    # Answered in the SSAS form; the key-path name it was asked with still works.
    assert {row["PARENT_UNIQUE_NAME"] for row in children} == {_ssas_other("Country1")}
    from sqlglot import exp
    assert all(column.name != "Country1" for sql in router.sql
               for column in sqlglot.parse_one(sql, read="postgres").find_all(exp.Column))
    assert all("Europe] west" not in sql for sql in router.sql)
    other = parse_dataset(await execute(
        "SELECT {[Measures].[Amount]} ON 0 FROM [Grouped]] countries]", session_id="sid-other",
    ))
    assert other.fault and "not available" in other.fault

    if not catalogued:
        allow_key = False
        issued = len(router.sql)
        rejected = parse_dataset(await execute(statement, session_id=SID))
        assert rejected.fault and "source dimension" in rejected.fault
        assert len(router.sql) == issued


@pytest.mark.asyncio
@pytest.mark.parametrize("aggregation, values, expected", [
    ("avg", [10.0, 30.0, 80.0], 40.0),
    ("count_distinct", [10.0, 30.0, 10.0], 2.0),
])
async def test_grouped_nonadditive_values_are_requeried_at_their_true_grain(session, monkeypatch, aggregation, values, expected):
    router = FactRouter([
        {"country_code": country, "base_amount": amount}
        for country, amount in zip(["DE", "DE", "FR", "AE"], [*values, 5.0])
    ])
    install_modely(monkeypatch, router, measures=[
        {"id": "amount", "name": "base_amount", "default_agg": aggregation},
    ], dimensions=[{"id": "country", "name": "country_code"}])
    assert "Fault" not in await execute(_GROUP_CUBE, session_id=SID)
    body = await execute(
        "SELECT {[Measures].[Amount]} ON 0, "
        "{[Dimensions].[country_code].[Country1].Members} ON 1 "
        "FROM [Grouped]] countries]", session_id=SID,
    )
    assert _rows(body)["Europe] west"] == [expected], (body, router.sql)
    assert any("country_code" in sql and ("AVG(" if aggregation == "avg" else "COUNT(DISTINCT") in sql.upper()
               for sql in router.sql)


@pytest.mark.asyncio
async def test_grouped_member_discovery_and_leaf_execute_share_parent_identity(session, monkeypatch):
    router = FactRouter([
        {"country_code": "DE", "base_amount": 10.0},
        {"country_code": "FR", "base_amount": 20.0},
        {"country_code": "AE", "base_amount": 5.0},
    ])
    install_modely(monkeypatch, router)
    assert "Fault" not in await execute(_GROUP_CUBE, session_id=SID)
    parent = "[Dimensions].[country_code].[Country1].&amp;[Europe]] west]"
    restrictions = (
        "<CUBE_NAME>Grouped] countries</CUBE_NAME>"
        f"<MEMBER_UNIQUE_NAME>{parent}</MEMBER_UNIQUE_NAME><TREE_OP>1</TREE_OP>"
    )
    children = await _discover("MDSCHEMA_MEMBERS", restrictions, SID)
    assert [row["MEMBER_CAPTION"] for row in children] == ["DE", "FR"]
    assert {row["PARENT_UNIQUE_NAME"] for row in children} == {_ssas_group("Country1", "Europe] west")}
    body = await execute(
        "SELECT {[Measures].[Amount]} ON 0, "
        "{[Dimensions].[country_code].[country_code].Members} ON 1 "
        "FROM [Grouped]] countries]", session_id=SID,
    )
    data = parse_dataset(body)
    assert data.fault is None, (body, router.sql)
    assert sorted(float(row[0]) for row in data.grid()) == [5.0, 10.0, 20.0]
    actual = {member["Caption"]: member for position in data.axes["Axis1"] for member in position}
    # Discover and Execute name the same parent (Bug-10927 SSAS form).
    assert {actual[name]["PARENT_UNIQUE_NAME"] for name in ["DE", "FR"]} == {
        _ssas_group("Country1", "Europe] west"),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("member_name", ["countryXl_Grp_1", "unknown group"])
async def test_private_member_name_self_lookup_is_exact(session, monkeypatch, member_name):
    router = FactRouter([
        {"country_code": "DE", "base_amount": 10.0},
        {"country_code": "FR", "base_amount": 20.0},
        {"country_code": "AE", "base_amount": 5.0},
    ])
    install_modely(monkeypatch, router)
    statement = _GROUP_CUBE.replace("Europe]] west", "countryXl_Grp_1")
    assert "Fault" not in await execute(statement, session_id=SID)
    rows = await _discover("MDSCHEMA_MEMBERS", (
        "<CUBE_NAME>Grouped] countries</CUBE_NAME>"
        "<HIERARCHY_UNIQUE_NAME>[Dimensions].[country_code]</HIERARCHY_UNIQUE_NAME>"
        f"<MEMBER_NAME>{member_name}</MEMBER_NAME><TREE_OP>8</TREE_OP>"
    ), SID)
    if member_name == "unknown group":
        assert rows == []
    else:
        assert len(rows) == 1
        assert rows[0]["MEMBER_NAME"] == member_name
        assert rows[0]["MEMBER_UNIQUE_NAME"] == _ssas_group("Country1", "countryXl_Grp_1")
        assert rows[0]["PARENT_UNIQUE_NAME"] == "[Dimensions].[country_code].[All]"


@pytest.mark.asyncio
@pytest.mark.parametrize("intervening_group", ["Retail", "North"])
async def test_nonadjacent_group_parent_survives_an_independent_group_level(
    session, monkeypatch, intervening_group,
):
    """Bug-11299: retain the declared parent level even with repeated captions."""
    statement = f'''CREATE SESSION CUBE [Nested groups] FROM [{CATALOG}]
      (MEASURE [{CATALOG}].[base_amount] AS [Amount],
       DIMENSION [{CATALOG}].[Dimensions].[country_code] HIDDEN AS _XL_GROUPING77,
       DIMENSION [Dimensions].[country_code] NOT_RELATED_TO_FACTS FROM _XL_GROUPING77
         (LEVEL [(All)], LEVEL [Country1] GROUPING, LEVEL [Channel1] GROUPING,
          LEVEL [Country3] GROUPING, LEVEL [country_code],
          GROUP [Country1].[North]
            (MEMBER [Dimensions].[country_code].&[DE],
             GROUP [Country3].[Major branches]
               (MEMBER [Dimensions].[country_code].&[FR])),
          GROUP [Channel1].[{intervening_group}]
            (MEMBER [Dimensions].[country_code].&[DE],
             MEMBER [Dimensions].[country_code].&[FR])))'''
    router = FactRouter([
        {"country_code": "DE", "base_amount": 10.0},
        {"country_code": "FR", "base_amount": 20.0},
        {"country_code": "FR", "base_amount": 40.0},
        {"country_code": "AE", "base_amount": 5.0},
    ])
    install_modely(monkeypatch, router)
    assert "Fault" not in await execute(statement, session_id=SID)
    children = await _discover(
        "MDSCHEMA_MEMBERS",
        "<CUBE_NAME>Nested groups</CUBE_NAME>"
        "<LEVEL_UNIQUE_NAME>[Dimensions].[country_code].[Country3]</LEVEL_UNIQUE_NAME>",
        SID,
    )
    major, = [member for member in children if member["MEMBER_CAPTION"] == "Major branches"]
    channel = _ssas_group("Channel1", intervening_group, _ssas_group("Country1", "North"))
    assert major["MEMBER_UNIQUE_NAME"] == _ssas_group("Country3", "Major branches", channel)
    assert major["PARENT_UNIQUE_NAME"] == channel
    body = await execute(
        "SELECT {[Measures].[Amount]} ON 0, "
        "{[Dimensions].[country_code].[Country3].Members} ON 1 FROM [Nested groups]",
        session_id=SID,
    )
    data = parse_dataset(body)
    assert data.fault is None, data.fault
    # DE sits outside "Major branches" under North; AE is outside every group.
    assert sorted((caption[0], float(row[0])) for caption, row in zip(data.captions("Axis1"), data.grid())) == [
        ("Major branches", 60.0), ("Other", 5.0), ("Other", 10.0),
    ], body


@pytest.mark.asyncio
async def test_group_slicer_is_one_population_and_named_set_reductions_keep_the_session(session, monkeypatch):
    router = FactRouter([
        {"country_code": "DE", "base_amount": 10.0},
        {"country_code": "FR", "base_amount": 20.0},
        {"country_code": "AE", "base_amount": 5.0},
    ])
    install_modely(monkeypatch, router)
    assert "Fault" not in await execute(_GROUP_CUBE, session_id=SID)
    scalar = parse_dataset(await execute(
        "SELECT {[Measures].[Amount]} ON 0 FROM [Grouped]] countries] "
        "WHERE ([Dimensions].[country_code].[Country1].&[Europe]] west])", session_id=SID,
    ))
    assert scalar.fault is None, (scalar.fault, router.sql)
    assert scalar.grid() == [["30.0"]]
    data = parse_dataset(await execute(
        "WITH SET [Selected] AS Head({[Dimensions].[country_code].[Country1].Members}, 1) "
        "SELECT {[Measures].[Amount]} ON 0, [Selected] ON 1 "
        "FROM [Grouped]] countries]", session_id=SID,
    ))
    assert data.fault is None, (data.fault, router.sql)
    assert len(data.axes["Axis1"]) == 1


def test_grouping_view_binds_source_aliases_and_keeps_declared_wire_identity():
    view = _bind_grouped_cube()
    assert view.name == "Grouped] countries"
    assert [(m["name"], m["session_source_name"]) for m in view.measures] == [("Amount", "base_amount")]
    hidden, grouped = view.dimensions
    assert hidden["is_hidden"] and hidden["name"] == "_XL_GROUPING77"
    assert not grouped["is_hidden"]
    assert dimension_unique_name_for(grouped) == "[Dimensions]"
    assert hierarchy_unique_name_for(grouped) == "[Dimensions].[country_code]"
    assert [level["name"] for level in grouped["levels"]] == ["Country1", "country_code"]
    assert grouped["session_definition"]["content"][-1]["name"] == "[Country1].[Europe]] west]"


@pytest.mark.parametrize("change, expected", [
    (lambda text: text.replace("FROM _XL_GROUPING77", "FROM Missing"), "one included source"),
    (lambda text: text.replace("GROUP [Country1]", "GROUP [Missing]"), "declared grouping level"),
    (lambda text: text.replace("MEMBER [Dimensions].[country_code]", "MEMBER [Dimensions].[other]"), "source hierarchy"),
    (lambda text: text.replace("AS [Amount]", "AS [Amount], MEASURE [" + CATALOG + "].[base_amount] AS [Amount]"), "declared twice"),
])
def test_grouping_cannot_change_its_source_or_lose_declared_identity(change, expected):
    with pytest.raises(ValueError, match=expected):
        _bind_grouped_cube(change(_GROUP_CUBE))


def test_grouping_view_rebinds_against_current_served_fields():
    view = _bind_grouped_cube()
    assert view.derived_dimensions
    with pytest.raises(ValueError, match="source measure .* unavailable"):
        _bind_grouped_cube(measures=[])
    with pytest.raises(ValueError, match="source dimension .* unavailable"):
        _bind_grouped_cube(dimensions=[])


def test_private_flat_group_levels_claim_no_unique_keys_or_names():
    """SSAS answers LEVEL_UNIQUE_SETTINGS 0 for every level of a grouped
    hierarchy (Bug-10927 reference, ssas-local-cube-session-rowsets.txt)."""
    from src.dax.mdschema import _rows_levels

    view = _bind_grouped_cube()
    levels = [r for r in _rows_levels(CATALOG, view.derived_dimensions, {})
              if r["LEVEL_NUMBER"] != "0"]
    assert [r["LEVEL_NAME"] for r in levels] == ["Country1", "country_code"]
    assert all(r["LEVEL_UNIQUE_SETTINGS"] == "0" for r in levels)


def test_independent_private_group_levels_do_not_claim_global_member_names():
    import copy
    from src.dax.mdschema import _rows_levels

    dimension = copy.deepcopy(_bind_grouped_cube().derived_dimensions[0])
    dimension["levels"].insert(1, {
        "name": "Independent", "ordinal": 1, "session_grouping": True,
    })
    levels = [r for r in _rows_levels(CATALOG, [dimension], {})
              if r["LEVEL_NUMBER"] != "0"]
    assert all(r["LEVEL_UNIQUE_SETTINGS"] == "0" for r in levels)


def test_session_cube_discovery_preserves_catalog_hierarchy_and_level_links():
    from src.dax.mdschema import build_discover_response

    view = _bind_grouped_cube()

    def rows(rowset):
        body = build_discover_response(
            rowset, CATALOG, "model-1", view.measures, view.dimensions,
            cube_name=view.name,
            restrictions={"CUBE_NAME": [view.name]},
        )
        return [
            {child.tag.replace(_ROWSET, ""): child.text or "" for child in row}
            for row in ET.fromstring(body).iter(f"{_ROWSET}row")
        ]

    from defusedxml import ElementTree as ET

    dimensions, hierarchies, levels, measures = [
        rows(rowset) for rowset in (
            "MDSCHEMA_DIMENSIONS", "MDSCHEMA_HIERARCHIES", "MDSCHEMA_LEVELS", "MDSCHEMA_MEASURES",
        )
    ]
    assert all(row["CATALOG_NAME"] == CATALOG and row["CUBE_NAME"] == view.name
               for row in dimensions + hierarchies + levels + measures)
    dimension_names = {row["DIMENSION_UNIQUE_NAME"] for row in dimensions}
    assert len(dimension_names) == len(dimensions)
    assert {row["DIMENSION_UNIQUE_NAME"] for row in hierarchies} <= dimension_names
    assert {row["HIERARCHY_UNIQUE_NAME"] for row in levels} <= {
        row["HIERARCHY_UNIQUE_NAME"] for row in hierarchies
    }
    assert [row["LEVEL_NAME"] for row in levels
            if row["HIERARCHY_UNIQUE_NAME"] == "[Dimensions].[country_code]"] == [
        "(All)", "Country1", "country_code",
    ]
    assert [row["MEASURE_NAME"] for row in measures] == ["Amount"]
    assert all("_XL_GROUPING77" not in str(row) for row in hierarchies + levels)


def test_aliasing_a_dimension_preserves_its_distinct_source_hierarchies():
    statement = f'''CREATE SESSION CUBE [View] FROM [{CATALOG}]
      (MEASURE [{CATALOG}].[base_amount],
       DIMENSION [{CATALOG}].[Dimensions] AS [Copied dimensions])'''
    view = _bind_grouped_cube(statement, dimensions=[
        {"id": "country", "name": "country_code"},
        {"id": "channel", "name": "channel_name"},
    ])
    assert [item["name"] for item in view.dimensions] == ["country_code", "channel_name"]
    assert [hierarchy_unique_name_for(item) for item in view.dimensions] == [
        "[Copied dimensions].[country_code]", "[Copied dimensions].[channel_name]",
    ]
    assert [item["session_source_name"] for item in view.dimensions] == ["country_code", "channel_name"]


def test_actual_excel_group_create_binds_every_declared_source():
    import json
    from pathlib import Path
    from modely_excel_support import modely_dimensions, modely_hierarchies, modely_measures
    from src.dax import xmla_server

    # Captured from native Excel/MSOLAP on RoshMagicBook, 2026-10-12, after
    # selecting AE and DE and invoking the observed Group Selection control.
    statement = (Path(__file__).parent / "fixtures/bug10927_excel_group_create.mdx").read_text()
    parsed = parse_session_cube_statement(statement)
    assert parsed is not None
    additional = json.loads(
        (Path(__file__).parent / "fixtures/bug10927_native_group_hierarchy.json").read_text()
    )["hierarchy"]
    view = session_cubes.bind_definition(
        parsed, modely_measures() + xmla_server._build_trust_info_measures(),
        build_cube_dimensions(modely_dimensions(), modely_hierarchies() + [additional]),
    )
    assert len(view.measures) == 14
    assert len(view.dimensions) == 87
    assert len(view.derived_dimensions) == 1
    grouped = view.derived_dimensions[0]
    assert hierarchy_unique_name_for(grouped) == "[Dimensions].[country_code]"
    assert [level["name"] for level in grouped["levels"]] == ["country_code1", "country_code"]
    assert [item["name"] for item in grouped["session_definition"]["content"][-1]["content"]] == [
        "[Dimensions].[country_code].[AE]", "[Dimensions].[country_code].[DE]",
    ]
@pytest.mark.asyncio
async def test_declared_group_selection_uses_the_distinct_count_owner(session, monkeypatch):
    import sqlglot
    from sqlglot import exp

    class DeclaredCountRouter(FactRouter):
        """Isolate the model-service/router dependency, not gateway grouping.

        The production model owner applies the authored count_distinct when a
        scalar re-query names the measure bare. Execute that declared operation
        over the actual fixture rows; preserve its generated source predicate.
        SQLite cannot itself bind a semantic measure or GROUP BY ().
        """

        def _run(self, sql):
            tree = sqlglot.parse_one(sql, read="postgres")
            group = tree.args.get("group")
            if (group and len(group.expressions) == 1
                    and isinstance(group.expressions[0], exp.Tuple)
                    and not group.expressions[0].expressions):
                projection = tree.expressions[0]
                column = projection.this if isinstance(projection, exp.Alias) else projection
                assert isinstance(column, exp.Column) and column.name == "customers"
                tree.set("expressions", [exp.alias_(
                    exp.Count(this=exp.Distinct(expressions=[column.copy()])),
                    "customers", quoted=True,
                )])
                tree.set("group", None)
                sql = tree.sql(dialect="sqlite")
            return super()._run(sql)

    router = DeclaredCountRouter([
        {"country_code": "DE", "customers": "A"},
        {"country_code": "DE", "customers": "B"},
        {"country_code": "FR", "customers": "A"},
        {"country_code": "FR", "customers": "C"},
    ])
    install_modely(monkeypatch, router, measures=[
        {"id": "customers", "name": "customers", "default_agg": "count_distinct"},
    ], dimensions=[{"id": "country", "name": "country_code"}])
    # This is the existing group owner used by the session view. A appears
    # in both countries: summing their distinct counts would incorrectly give4.
    statement = (
        "WITH MEMBER [Dimensions].[country_code].[Owned group] AS Aggregate({"
        + "[Dimensions].[country_code].&[DE],[Dimensions].[country_code].&[FR]"
        + "}) SELECT {[Measures].[customers]} ON COLUMNS, "
        "{[Dimensions].[country_code].[Owned group]} ON ROWS "
        f"FROM [{CATALOG}]"
    )
    data = parse_dataset(await execute(statement, session_id=SID))
    assert data.fault is None, (data.fault, router.sql)
    assert data.captions("Axis1") == [("Owned group",)]
    assert len(data.grid()) == 1 and len(data.grid()[0]) == 1
    assert float(data.grid()[0][0]) == 3
    assert any("GROUP BY ()" in sql.upper() for sql in router.sql)


@pytest.mark.asyncio
async def test_grouped_cubes_share_session_lifecycle_without_sharing_definitions(session):
    import asyncio

    definition = parse_session_cube_statement(_GROUP_CUBE)
    other_definition = parse_session_cube_statement(_GROUP_CUBE.replace("Grouped]] countries", "Other cube"))
    assert definition and other_definition
    await asyncio.gather(
        session_cubes.remember(SID, CATALOG, definition),
        session_cubes.remember(SID, CATALOG, other_definition),
    )
    await session_store.put("sid-other", "token", principal=OWNER)
    assert await session_cubes.lookup("sid-other", CATALOG, "Grouped] countries") is None
    assert len(await session_cubes.definitions(SID, CATALOG)) == 2
    # Database changes on a connection do not replace a same-named cube in
    # another catalog. This is object namespace, not a separate access policy.
    await session_cubes.remember(SID, "other-catalog", definition)
    assert len(await session_cubes.definitions(SID, CATALOG)) == 2
    assert len(await session_cubes.definitions(SID, "other-catalog")) == 1
    assert await session_cubes.lookup(SID, "unselected-catalog", "Grouped] countries") is None
    await session_store.put(SID, "token-2", principal=OWNER)
    await session_store.flush_now()
    session_store._loaded = False
    session_store._cache.clear()
    stored_catalog, stored_definition = await session_cubes.lookup(SID, CATALOG, "GROUPED] COUNTRIES")
    assert stored_catalog == CATALOG and stored_definition == definition
    # A caller mutating a returned definition cannot alter the stored view.
    stored_definition.parameters[0]["source"] = "[foreign].[amount]"
    assert (await session_cubes.lookup(SID, CATALOG, "Grouped] countries"))[1] == definition
    await session_store.delete(SID)
    assert await session_cubes.definitions(SID, CATALOG) == {}
    with pytest.raises(ValueError, match="live XMLA session"):
        await session_cubes.remember(SID, CATALOG, definition)


_COUNTRY_FACTS = [
    {"country_code": "DE", "base_amount": 10.0},
    {"country_code": "FR", "base_amount": 20.0},
    {"country_code": "AE", "base_amount": 5.0},
    {"country_code": "US", "base_amount": 7.0},
]


@pytest.mark.asyncio
async def test_top_filter_on_a_grouping_view_is_refused_not_ignored(session, monkeypatch):
    """Bug-11300: a ranking the view cannot apply must not return every row."""
    install_modely(monkeypatch, FactRouter(_COUNTRY_FACTS))
    assert "Fault" not in await execute(_GROUP_CUBE, session_id=SID)
    answer = parse_dataset(await execute(
        "SELECT {[Measures].[Amount]} ON 0, "
        "TopCount({[Dimensions].[country_code].[Country1].Members}, 1, [Measures].[Amount]) ON 1 "
        "FROM [Grouped]] countries]", session_id=SID,
    ))
    assert answer.fault and "top or bottom filter is not available on a grouping view" in answer.fault


_TWO_GROUP_CUBE = f'''CREATE SESSION CUBE [Two groups] FROM [{CATALOG}]
  (MEASURE [{CATALOG}].[base_amount] AS [Amount],
   DIMENSION [{CATALOG}].[Dimensions].[country_code] HIDDEN AS _XL_GROUPING77,
   DIMENSION [Dimensions].[country_code] NOT_RELATED_TO_FACTS FROM _XL_GROUPING77
     (LEVEL [(All)], LEVEL [Country1] GROUPING, LEVEL [country_code],
      GROUP [Country1].[Europe]
        (MEMBER [Dimensions].[country_code].&[DE],
         MEMBER [Dimensions].[country_code].&[FR])),
   DIMENSION [{CATALOG}].[Dimensions].[device_type_name] HIDDEN AS _XL_GROUPING78,
   DIMENSION [Dimensions].[device_type_name] NOT_RELATED_TO_FACTS FROM _XL_GROUPING78
     (LEVEL [(All)], LEVEL [Device1] GROUPING, LEVEL [device_type_name],
      GROUP [Device1].[Handheld]
        (MEMBER [Dimensions].[device_type_name].&[Phone],
         MEMBER [Dimensions].[device_type_name].&[Tablet])))'''
_TWO_GROUP_FACTS = [
    {"country_code": country, "device_type_name": device, "base_amount": 1.0}
    for country in ("DE", "FR", "AE") for device in ("Phone", "Tablet", "Desktop")
]
_TWO_GROUP_QUERY = (
    "SELECT {[Measures].[Amount]} ON 0, "
    "CrossJoin({[Dimensions].[country_code].[Country1].Members}, "
    "{[Dimensions].[device_type_name].[Device1].Members}) ON 1 FROM [Two groups]"
)


@pytest.mark.asyncio
async def test_two_groupings_whose_member_combinations_pass_the_limit_are_refused_before_any_result_query(
    session, monkeypatch,
):
    """Each grouping has three members, within a limit of five; together they
    make nine combinations. The request is refused before a result query."""
    router = FactRouter(_TWO_GROUP_FACTS)
    install_modely(monkeypatch, router)
    assert "Fault" not in await execute(_TWO_GROUP_CUBE, session_id=SID)
    answered = await execute(_TWO_GROUP_QUERY, session_id=SID)
    assert "Fault" not in answered, answered
    assert _rows(answered), answered
    monkeypatch.setenv("XMLA_MEMBER_PAGE_LIMIT", "5")
    before = len(router.sql)
    answer = parse_dataset(await execute(_TWO_GROUP_QUERY, session_id=SID))
    assert answer.fault and "combines too many members" in answer.fault
    # Only the two population reads ran; no predicate was sent.
    assert all("DISTINCT" in sql for sql in router.sql[before:]), router.sql[before:]


@pytest.mark.asyncio
async def test_member_excluded_by_a_filter_does_not_reappear(session, monkeypatch):
    """Bug-11301: the grouping-level filter is decided on member keys, here."""
    router = FactRouter(_COUNTRY_FACTS)
    install_modely(monkeypatch, router)
    assert "Fault" not in await execute(_GROUP_CUBE, session_id=SID)
    body = await execute(
        "SELECT {[Measures].[Amount]} ON 0, "
        "{[Dimensions].[country_code].[Country1].Members} ON 1 "
        "FROM (SELECT ({[Dimensions].[country_code].[Country1].&[Other]}) ON 0 "
        "FROM [Grouped]] countries])",
        session_id=SID,
    )
    assert _rows(body) == {"Other": [12.0]}, (body, router.sql)
    # No comparison between two constants is left for the source to evaluate.
    assert all("'Other'" not in sql and "'Europe] west'" not in sql for sql in router.sql), router.sql


@pytest.mark.asyncio
async def test_group_named_like_the_ungrouped_member_is_refused(session, monkeypatch):
    """Bug-11302: one name may not stand for a group and for the items outside it."""
    install_modely(monkeypatch, FactRouter(_COUNTRY_FACTS))
    statement = _GROUP_CUBE.replace("[Country1].[Europe]] west]", "[Country1].[other]")
    assert "Fault" not in await execute(statement, session_id=SID)
    answer = parse_dataset(await execute(
        "SELECT {[Measures].[Amount]} ON 0, "
        "{[Dimensions].[country_code].[Country1].Members} ON 1 "
        "FROM [Grouped]] countries]", session_id=SID,
    ))
    assert answer.fault and 'A group cannot be named "other"' in answer.fault


def test_a_boolean_member_key_compares_by_its_typed_value():
    """A boolean coordinate is decided against a boolean key, never against text.

    Covers Bug-14166: the text "True" is not the boolean TRUE, so that
    comparison is left for the source instead of being decided by spelling.
    """
    from sqlglot import exp
    from src.dax.session_cube_query import _decide_constants

    kept = _decide_constants(exp.EQ(this=exp.convert(True), expression=exp.true()))
    dropped = _decide_constants(exp.EQ(this=exp.convert(True), expression=exp.false()))
    assert (kept, dropped) == (exp.true(), exp.false())
    text = exp.EQ(this=exp.convert(True), expression=exp.Literal.string("True"))
    assert _decide_constants(text) is text


@pytest.mark.asyncio
@pytest.mark.parametrize("aggregation, expected", [("sum", 120.0), ("avg", 40.0), ("count_distinct", 2.0)])
async def test_many_ordinary_siblings_share_one_owner_query_beside_private_groups(
    session, monkeypatch, aggregation, expected,
):
    """Bug-11309: each group is a union; the 70 members outside them are one "Other" union."""
    facts = [
        {"country_code": country, "base_amount": amount}
        for country, amount in [("DE", 10.0), ("DE", 10.0), ("FR", 100.0),
                                ("GB", 7.0), ("IE", 7.0)]
    ] + [{"country_code": f"S{i:03}", "base_amount": float(i + 1)} for i in range(70)]
    router = FactRouter(facts)
    install_modely(monkeypatch, router, measures=[
        {"id": "amount", "name": "base_amount", "default_agg": aggregation},
    ], dimensions=[{"id": "country", "name": "country_code"}])
    statement = _GROUP_CUBE.replace(
        "MEMBER [Dimensions].[country_code].&[FR])))",
        "MEMBER [Dimensions].[country_code].&[FR]), "
        "GROUP [Country1].[Islands] (MEMBER [Dimensions].[country_code].&[GB], "
        "MEMBER [Dimensions].[country_code].&[IE])))",
    )
    assert "Fault" not in await execute(statement, session_id=SID)
    rows = _rows(await execute(
        "SELECT {[Measures].[Amount]} ON 0, "
        "{[Dimensions].[country_code].[Country1].Members} ON 1 "
        "FROM [Grouped]] countries]", session_id=SID,
    ))
    assert set(rows) == {"Europe] west", "Islands", "Other"}
    assert rows["Europe] west"] == [expected]
    assert rows["Islands"] == [14.0 if aggregation == "sum" else 7.0 if aggregation == "avg" else 1.0]
    assert rows["Other"] == [2485.0 if aggregation == "sum" else 35.5 if aggregation == "avg" else 70.0]
    # One population read, then one exact union query each for the two groups and "Other".
    assert len(router.sql) == 4, router.sql


@pytest.mark.asyncio
async def test_batched_siblings_preserve_correlated_tuple_filter(session, monkeypatch):
    """Only Europe/Handheld and Other/Other (AE/Desktop) are selected, never their cross product."""
    from src.dax.xmla_server import _prepare_session_cube_query

    router = FactRouter(_TWO_GROUP_FACTS)
    view = _bind_grouped_cube(_TWO_GROUP_CUBE)
    query = _prepare_session_cube_query(view, [], [], "modely")
    country = query.groupings["country_code"]["level_columns"][0]
    device = query.groupings["device_type_name"]["level_columns"][0]
    result = await query.execute(router, sql=(
        f'SELECT "{country}", "{device}", SUM("Amount") AS "total" FROM "modely" '
        f'WHERE ("{country}" = \'Europe\' AND "{device}" = \'Handheld\') '
        f'OR ("{country}" = \'Other\' AND "{device}" = \'Other\') '
        f'GROUP BY "{country}", "{device}"'
    ))
    assert {(row[country], row[device], row["total"]) for row in result["rows"]} == {
        ("Europe", "Handheld", 4.0), ("Other", "Other", 1.0),
    }


def test_view_cannot_replace_its_declared_source_catalogue():
    with pytest.raises(ValueError, match="name of its source catalogue"):
        _bind_grouped_cube(_GROUP_CUBE.replace("[Grouped]] countries]", f"[{CATALOG}]", 1))


@pytest.mark.asyncio
async def test_private_view_cap_counts_names_and_allows_replacement(session, monkeypatch):
    from src.dax import session_cubes
    from src.dax.ts_mdx_parser import parse_session_cube_statement

    monkeypatch.setattr(session_cubes, "system_snapshot_get", lambda key: 2, raising=False)
    definition = parse_session_cube_statement(_GROUP_CUBE)
    await session_cubes.remember(SID, CATALOG, definition)
    second = parse_session_cube_statement(_GROUP_CUBE.replace("Grouped]] countries", "Other view"))
    await session_cubes.remember(SID, CATALOG, second)
    await session_cubes.remember(SID, CATALOG, definition)
    third = parse_session_cube_statement(_GROUP_CUBE.replace("Grouped]] countries", "Third view"))
    with pytest.raises(ValueError, match="private view limit of 2"):
        await session_cubes.remember(SID, CATALOG, third)
    assert len(await session_cubes.definitions(SID, CATALOG)) == 2


@pytest.mark.asyncio
async def test_default_unlimited_private_views_can_exceed_a_configured_cap(session, monkeypatch):
    from src.dax import session_cubes
    from src.dax.ts_mdx_parser import parse_session_cube_statement
    from shared.config.bootstrap import system_snapshot_get

    assert system_snapshot_get("gateway.xmla_session_private_view_limit") == 0
    for index in range(5):
        definition = parse_session_cube_statement(_GROUP_CUBE.replace("Grouped]] countries", f"View {index}"))
        await session_cubes.remember(SID, CATALOG, definition)
    assert len(await session_cubes.definitions(SID, CATALOG)) == 5


@pytest.mark.asyncio
async def test_private_view_cap_is_atomic_for_concurrent_admission(session, monkeypatch):
    import asyncio
    from src.dax import session_cubes
    from src.dax.ts_mdx_parser import parse_session_cube_statement

    monkeypatch.setattr(session_cubes, "system_snapshot_get", lambda key: 1)
    definitions = [parse_session_cube_statement(_GROUP_CUBE.replace("Grouped]] countries", f"Concurrent {i}"))
                   for i in range(2)]
    results = await asyncio.gather(*(session_cubes.remember(SID, CATALOG, d) for d in definitions),
                                   return_exceptions=True)
    assert sum(isinstance(result, ValueError) for result in results) == 1
    assert len(await session_cubes.definitions(SID, CATALOG)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("shape, expected", [
    # Bug-11740: DISTINCT without GROUP BY lists the group keys of the
    # governed member population, one row per key.
    ('SELECT DISTINCT {level} FROM {model}', [{"Europe] west"}, {"Other"}]),
    ('SELECT {level} FROM {model} GROUP BY {level}', [{"Europe] west"}, {"Other"}]),
    # HAVING keeps governed execution: only the group the source answers
    # survives (here the source answers for the Europe members only).
    ('SELECT {level} FROM {model} GROUP BY {level} HAVING COUNT(*) > 100', [{"Europe] west"}]),
])
async def test_dimension_only_grouping_view_query_answers_from_member_keys(shape, expected):
    from src.dax import xmla_server
    from modely_excel_support import modely_dimensions

    query = xmla_server._prepare_session_cube_query(
        _bind_grouped_cube(), build_cube_dimensions(modely_dimensions(), []), [], CATALOG)
    level = next(iter(query.groupings.values()))["level_columns"][0]  # the private Country1 level
    sent = []

    async def governed(**kwargs):
        sent.append(kwargs["sql"])
        context = {"executed_deployed_version_id": "v1", "executed_deploy_epoch": 1}
        if kwargs["sql"].startswith("SELECT DISTINCT \"country_code\" FROM"):
            return {"columns": ["country_code"], **context,
                    "rows": [{"country_code": code} for code in ("DE", "FR", "AE", "US")]}
        assert "HAVING" in kwargs["sql"], kwargs["sql"]
        return {"columns": [], **context, "rows": [{}] if "'DE'" in kwargs["sql"] else []}

    sql = shape.format(level=f'"{level}"', model=f'"{CATALOG}"')
    result = await query.execute(governed, sql=sql, model_id="m", tenant_slug="t", jwt_token="token")
    assert [set(row.values()) for row in result["rows"]] == expected, (result, sent)
    assert all(set(row) == {level} for row in result["rows"])


@pytest.mark.asyncio
async def test_grouping_view_filters_exact_decimal_member_keys():
    """A grouping filter uses the full decimal value returned by the source."""
    from decimal import Decimal

    from modely_excel_support import modely_dimensions
    from src.dax import xmla_server

    dimensions = modely_dimensions()
    next(d for d in dimensions if d["name"] == "country_code")["data_type"] = "numeric(34,2)"
    query = xmla_server._prepare_session_cube_query(
        _bind_grouped_cube(dimensions=dimensions), dimensions, [], CATALOG,
    )
    _, leaf = next(iter(query.groupings.values()))["level_columns"]
    selected = "-12345678901234567890123456789"

    async def governed(**kwargs):
        assert kwargs["sql"].startswith('SELECT DISTINCT "country_code" FROM')
        return {
            "columns": ["country_code"],
            "rows": [{"country_code": key} for key in (f"{selected}.00", "5.00")],
            "executed_deployed_version_id": "v1",
            "executed_deploy_epoch": 1,
        }

    result = await query.execute(
        governed,
        sql=(f'SELECT "{leaf}" FROM "{CATALOG}" '
             f'WHERE "{leaf}" IN ({selected}) GROUP BY "{leaf}"'),
    )

    assert result["rows"] == [{leaf: Decimal(selected)}]


@pytest.mark.asyncio
async def test_evid_jsonb_member_data_groups_object_and_array_keys_stably(monkeypatch):
    from src.dax.session_cube_query import SessionCubeQuery

    query = object.__new__(SessionCubeQuery)
    query.groupings = {
        "Payload": {
            "dimension": {"name": "Payload", "levels": [{"name": "Payload"}]},
            "level_columns": ["payload"],
        },
    }

    async def population(_grouping, _execute, _kwargs):
        # JSONB equality ignores object-key insertion order; arrays remain
        # ordered and are distinct from their object/string representations.
        return [
            {"values": {"payload": {"a": 1, "b": [2]}}},
            {"values": {"payload": {"b": [2], "a": 1}}},
            {"values": {"payload": [1, 2]}},
        ]

    monkeypatch.setattr(SessionCubeQuery, "_population", lambda _self, *args: population(*args))
    rowset = await query.member_data(None, {}, {})
    members = rowset["[Dimensions].[Payload]"]["members_by_level"]["0"]
    assert len(members) == 2
    assert members[0]["key"] == {"a": 1, "b": [2]}
    assert members[0]["key_path"] == [{"a": 1, "b": [2]}]
    assert members[1]["key"] == [1, 2]
    assert members[1]["key_path"] == [[1, 2]]


@pytest.mark.asyncio
async def test_evid_jsonb_execute_aligns_distinct_object_and_array_cells(monkeypatch):
    import json
    from src.dax.session_cube_query import SessionCubeQuery

    query = object.__new__(SessionCubeQuery)
    query.groupings = {
        "Payload": {"level_columns": ["payload"],
                      "dimension": {"name": "Payload", "levels": [{"name": "Payload"}] }},
    }
    population = [
        {"values": {"payload": {"a": 1, "b": [2]}},
         "source_columns": {"payload": None}, "path": [("payload", {"a": 1, "b": [2]})]},
        {"values": {"payload": {"b": [2], "a": 1}},
         "source_columns": {"payload": None}, "path": [("payload", {"b": [2], "a": 1})]},
        {"values": {"payload": [1, 2]},
         "source_columns": {"payload": None}, "path": [("payload", [1, 2])]},
    ]
    monkeypatch.setattr(SessionCubeQuery, "_population", lambda *_args: _async_return(population))
    query.member_predicate = lambda selected: " OR ".join(
        f"payload = '{json.dumps(dict(path)["payload"], sort_keys=True, separators=(",", ":"))}'::jsonb"
        for path in selected
    )
    query.member_limit = 10
    query.query_budget = 10
    query.queries = 0
    query.source_context = {}
    query.source_metadata = {}
    query.source_selections = []
    query.populations = {}
    query.columns = {}
    query.measure_names = set()
    calls = []

    async def governed(**kwargs):
        sql = kwargs["sql"]
        calls.append(sql)
        if "'{\"a\":1,\"b\":[2]}'" in sql:
            return {"columns": ["Total"], "rows": [{"Total": 10}]}
        if "'[1,2]'" in sql:
            return {"columns": ["Total"], "rows": [{"Total": 20}]}
        raise AssertionError(f"Unexpected JSONB selection SQL: {sql}")

    result = await query.execute(
        governed, sql='SELECT "payload", SUM("amount") AS "Total" '
        'FROM "view" GROUP BY "payload"', grouping_sets=None,
    )
    assert len(calls) == 2  # equal JSON objects form one group; array remains separate
    assert {json.dumps(row["payload"], sort_keys=True, separators=(",", ":")): row["Total"]
            for row in result["rows"]} == {'{"a":1,"b":[2]}': 10, "[1,2]": 20}


def _async_return(value):
    async def result(*_args, **_kwargs):
        return value
    return result()


def test_evid_xmla_04_typed_group_membership_preserves_source_values_and_total():
    from src.dax.member_uname import canonical_member_uname
    from src.dax.session_cube_query import SessionCubeQuery
    from src.dax.xmla_server import _to_preview_member_row

    # Follow the actual producer payload through gateway member adaptation and
    # the canonical name saved by a client, then back through CREATE GROUP parse.
    discovered = _to_preview_member_row({
        "key_value": "4", "value": 4, "value_present": True,
        "key_path": ["2025", "4"], "value_path": [2025, 4],
        "caption": "April", "level_name": "Month",
    }, ordinal=0)
    member_name = canonical_member_uname(
        "[Calendar].[Calendar]", "Month", discovered["key_path"],
        is_multi_level=True,
    )
    query = object.__new__(SessionCubeQuery)
    query.other_caption = "Other"
    grouping = {
        "dimension": {
            "levels": [
                {"name": "Grouping", "session_grouping": True},
                {"name": "Year", "session_grouping": False},
                {"name": "Month", "session_grouping": False},
            ],
            "session_definition": {"content": [
                {"kind": "level", "name": "[Grouping]"},
                {"kind": "group", "name": "[Grouping].[Chosen]", "content": [
                    {"kind": "member", "name": member_name},
                ]},
            ]},
        },
    }
    rows = [
        {"Year": 2025, "Month": 4, "Amount": 125},
        {"Year": 2025, "Month": 5, "Amount": 25},
    ]
    allocated = {}
    for row in rows:
        levels = query.level_values(grouping, (row["Year"], row["Month"]))
        allocated[levels[0]] = allocated.get(levels[0], 0) + row["Amount"]

    assert member_name.endswith("&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:NA]")
    assert query.level_values(grouping, (2025, 4)) == ["Chosen", 2025, 4]
    assert allocated == {"Chosen": 125, "Other": 25}


def test_evid_xmla_04_grouped_name_adapter_keeps_typed_source_paths():
    from src.dax.member_uname import qualify_member_uname
    from src.dax.session_cube_names import _GroupedHierarchy

    class Query:
        populations = {"Calendar": [
            {"values": {"Year": 2025, "Month": 4}},
            {"values": {"Year": 2025, "Month": 5}},
            {"values": {"Year": "2025", "Month": 4}},
        ]}

        def level_values(self, _grouping, raw, *, partial=False):
            assert partial is True
            return ["Chosen", *raw]

    dimension = {
        "name": "Calendar",
        "levels": [
            {"name": "Grouping", "session_grouping": True},
            {"name": "Year", "session_grouping": False},
            {"name": "Month", "session_grouping": False},
        ],
    }
    grouping = {"dimension": dimension, "level_columns": ["Year", "Month"]}
    adapter = _GroupedHierarchy(Query(), grouping)

    # A flat/legacy client path is canonicalized through the adapter. Its
    # numeric keys must remain numeric in the full path sent back to Execute.
    source_name = f"{adapter.hierarchy}.&[~TessalliteKey:v1:~i:MjAyNQ]&[~TessalliteKey:v1:~i:NA]"
    assert adapter.canonical_source(source_name) == qualify_member_uname(
        adapter.hierarchy, "Month", ["Chosen", 2025, 4],
    )

    # Child counts compare typed prefixes too: the string "2025" is a
    # different parent from integer 2025 even when their display text matches.
    parent = qualify_member_uname(adapter.hierarchy, "Grouping", [2025])
    assert adapter.child_count(parent) == 2

@pytest.mark.asyncio
async def test_evid_xmla_02_private_cube_member_producer_preserves_typed_path(monkeypatch):
    from src.dax.session_cube_query import SessionCubeQuery
    from src.dax.xmla_server import _to_preview_member_row

    dimension = {
        "name": "Calendar", "source": "hierarchy",
        "levels": [{"name": "Year"}, {"name": "Month"}],
    }
    query = object.__new__(SessionCubeQuery)
    query.groupings = {
        "Calendar": {
            "dimension": dimension, "level_columns": ["Year", "Month"],
        },
    }

    async def population(_grouping, _execute, _kwargs):
        return [{"values": {"Year": 2025, "Month": 4}}]

    monkeypatch.setattr(SessionCubeQuery, "_population", lambda _self, *args: population(*args))
    hierarchy = "[Hierarchies].[Calendar]"
    private_members = await query.member_data(
        None, {}, {"HIERARCHY_UNIQUE_NAME": [hierarchy]}
    )
    produced = private_members[hierarchy]["members_by_level"]["1"][0]
    adapted = _to_preview_member_row(produced, ordinal=0)

    assert produced["key"] == 4
    assert produced["key_path"] == [2025, 4]
    assert adapted["key"] == 4
    assert adapted["key_path"] == [2025, 4]



def test_evid_g13_e3_002_legacy_numeric_group_keys_resolve_from_source_domain():
    from src.dax.session_cube_query import SessionCubeQuery

    query = object.__new__(SessionCubeQuery)
    query.other_caption = "Other"
    grouping = {
        "source_key_domains": [[2025, 2026]],
        "dimension": {
            "levels": [
                {"name": "Group", "session_grouping": True},
                {"name": "Year", "session_grouping": False},
            ],
            "session_definition": {"content": [
                {"kind": "level", "name": "[Group]"},
                {"kind": "group", "name": "[Group].[Chosen]", "content": [
                    {"kind": "member", "name": "[Calendar].[Calendar].[Year].&[2025]"},
                ]},
            ]},
        },
    }
    assert query.level_values(grouping, (2025,)) == ["Chosen", 2025]
    allocated = {}
    for year, amount in ((2025, 125), (2026, 25)):
        group, raw_year = query.level_values(grouping, (year,))
        allocated[group] = allocated.get(group, 0) + amount
    assert allocated == {"Chosen": 125, "Other": 25}

    grouping["source_key_domains"] = [[2025, "2025"]]
    with pytest.raises(ValueError, match="ambiguous"):
        query.level_values(grouping, (2025,))


def test_g13_rev009_legacy_numeric_ancestor_group_assignment_and_totals():
    from src.dax.session_cube_query import SessionCubeQuery
    query = object.__new__(SessionCubeQuery)
    query.other_caption = "Other"
    grouping = {"source_key_domains": [[2025, 2026], [4, 5]], "source_level_names": ["Year", "Month"],
        "dimension": {"levels": [{"name": "Group", "session_grouping": True}, {"name": "Year"}, {"name": "Month"}],
        "session_definition": {"content": [
            {"kind": "level", "name": "[Group]"}, {"kind": "level", "name": "[Year]"}, {"kind": "level", "name": "[Month]"},
            {"kind": "group", "name": "[Group].[Chosen]", "content": [{"kind": "member", "name": "[Calendar].[Calendar].&[2025]"}]},
        ]}}
    }
    totals = {}
    for year, month, amount in ((2025, 4, 100), (2025, 5, 50), (2026, 4, 20)):
        group, _, _ = query.level_values(grouping, (year, month))
        totals[group] = totals.get(group, 0) + amount
    assert totals == {"Chosen": 150, "Other": 20}


def test_g13_rev009_legacy_numeric_hierarchy_coordinate_ambiguity_refuses():
    from src.dax.session_cube_query import SessionCubeQuery
    query = object.__new__(SessionCubeQuery)
    query.other_caption = "Other"
    grouping = {"source_key_domains": [[4], [4]], "dimension": {
        "levels": [{"name": "Group", "session_grouping": True}, {"name": "Year"}, {"name": "Month"}],
        "session_definition": {"content": [
            {"kind": "level", "name": "[Group]"}, {"kind": "level", "name": "[Year]"}, {"kind": "level", "name": "[Month]"},
            {"kind": "group", "name": "[Group].[Chosen]", "content": [{"kind": "member", "name": "[Calendar].[Calendar].&[4]"}]},
        ]}}
    }
    with pytest.raises(ValueError, match="ambiguous across hierarchy coordinates"):
        query.level_values(grouping, (4, 4))


def test_legacy_month_group_uses_complete_source_path_and_refuses_repeated_leaf():
    """Bug-13354: session groups resolve legacy keys against complete paths."""
    from src.dax.session_cube_query import SessionCubeQuery

    query = object.__new__(SessionCubeQuery)
    query.other_caption = "Other"
    grouping = {"source_key_domains": [[2025], [4, 5]],
        "source_level_names": ["Year", "Month"],
        "source_row_paths": [(2025, 4), (2025, 5)],
        "dimension": {"levels": [{"name": "Group", "session_grouping": True}, {"name": "Year"}, {"name": "Month"}],
            "session_definition": {"content": [
                {"kind": "level", "name": "[Group]"}, {"kind": "level", "name": "[Year]"},
                {"kind": "level", "name": "[Month]"},
                {"kind": "group", "name": "[Group].[Chosen]", "content": [
                    {"kind": "member", "name": "[Calendar].[Calendar].[Month].&[4]"},
                ]},
            ]}}}
    assert query.level_values(grouping, (2025, 4)) == ["Chosen", 2025, 4]
    assert query.level_values(grouping, (2025, 5)) == ["Other", 2025, 5]

    grouping["source_row_paths"].append((2026, 4))
    grouping.pop("declared_groups", None)
    with pytest.raises(ValueError, match="ambiguous across hierarchy coordinates"):
        query.level_values(grouping, (2025, 4))


@pytest.mark.asyncio
async def test_same_named_flat_calculated_group_inline_session_and_set_execute(session, monkeypatch):
    """End-to-end Execute enforces ambiguous plain-name refusal and distinct identities."""
    from src.dax.member_uname import CalculatedGroupKey, canonical_member_uname

    router = FactRouter([
        {"country_code": "AE", "base_amount": 40.0},
        {"country_code": "DE", "base_amount": 60.0},
        {"country_code": "EG", "base_amount": 900.0},
    ])
    install_modely(
        monkeypatch,
        router,
        measures=[{"id": "m1", "name": "base_amount", "default_agg": "sum"}],
        dimensions=[{"id": "d1", "name": "country_code"}],
    )
    hier = "[Dimensions].[country_code]"
    reserved_ae = canonical_member_uname(
        hier, "country_code", [CalculatedGroupKey("AE")], is_multi_level=False,
    )
    inline_decl = (
        f"WITH MEMBER {hier}.[AE] AS Aggregate({{{hier}.&[AE], {hier}.&[DE]}}) "
    )

    # Full level + reserved group publishes distinct identities for genuine AE and group AE.
    full = parse_dataset(await execute(
        f"{inline_decl}SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{{hier}.Members, {reserved_ae}}} ON ROWS FROM [{CATALOG}]",
        session_id=SID,
    ))
    assert full.fault is None, full.fault
    full_rows = [
        (uname[0], caption[0], float(row[0]))
        for uname, caption, row in zip(full.unames("Axis1"), full.captions("Axis1"), full.grid())
    ]
    by_uname = {uname: (caption, val) for uname, caption, val in full_rows}
    published_genuine = f"{hier}.[AE]"
    published_group = reserved_ae
    assert by_uname[published_genuine] == ("AE", 40.0)
    assert by_uname[published_group] == ("AE", 100.0)

    # Replaying the plain published UName or a case variant while the inline group is
    # declared is refused as ambiguous rather than returning the group total.
    for plain_ref in (published_genuine, f"{hier}.[ae]"):
        faulted = parse_dataset(await execute(
            f"{inline_decl}SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
            f"{{{plain_ref}}} ON ROWS FROM [{CATALOG}]",
            session_id=SID,
        ))
        assert faulted.fault and "Ambiguous plain member reference" in faulted.fault

    # A group named like the member in another letter case, a plain reference
    # beside the full level, and one inside a CrossJoin are refused the same way.
    for statement in (
        f"WITH MEMBER {hier}.[ae] AS Aggregate({{{hier}.&[AE], {hier}.&[DE]}}) "
        f"SELECT {{[Measures].[base_amount]}} ON COLUMNS, {{{hier}.[ae]}} ON ROWS FROM [{CATALOG}]",
        f"{inline_decl}SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{{hier}.Members, {published_genuine}}} ON ROWS FROM [{CATALOG}]",
        f"{inline_decl}SELECT {{}} ON COLUMNS, "
        f"CrossJoin({{{published_genuine}}}, {{[Measures].[base_amount]}}) ON ROWS FROM [{CATALOG}]",
    ):
        faulted = parse_dataset(await execute(statement, session_id=SID))
        assert faulted.fault and "Ambiguous plain member reference" in faulted.fault

    # Colliding with a visible member outside the group's own inputs is also refused.
    outside_fault = parse_dataset(await execute(
        f"WITH MEMBER {hier}.[EG] AS Aggregate({{{hier}.&[AE], {hier}.&[DE]}}) "
        f"SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{{hier}.[EG]}} ON ROWS FROM [{CATALOG}]",
        session_id=SID,
    ))
    assert outside_fault.fault and "Ambiguous plain member reference" in outside_fault.fault

    # Explicit source key and WITH SET canonicalization preserve the genuine member (40).
    explicit_src = parse_dataset(await execute(
        f"{inline_decl}SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{{hier}.&[AE]}} ON ROWS FROM [{CATALOG}]",
        session_id=SID,
    ))
    assert explicit_src.fault is None, explicit_src.fault
    assert explicit_src.unames("Axis1") == [(published_genuine,)]
    assert [float(row[0]) for row in explicit_src.grid()] == [40.0]

    via_set = parse_dataset(await execute(
        f"{inline_decl}SET [OnlySrc] AS {{{hier}.&[AE]}} "
        f"SELECT {{[Measures].[base_amount]}} ON COLUMNS, [OnlySrc] ON ROWS FROM [{CATALOG}]",
        session_id=SID,
    ))
    assert via_set.fault is None, via_set.fault
    assert via_set.unames("Axis1") == [(published_genuine,)]
    assert [float(row[0]) for row in via_set.grid()] == [40.0]

    # Explicit mixed sets return both orders and omit calculation-only DE.
    mixed_fwd = parse_dataset(await execute(
        f"{inline_decl}SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{{hier}.&[AE], {published_group}}} ON ROWS FROM [{CATALOG}]",
        session_id=SID,
    ))
    assert mixed_fwd.fault is None, mixed_fwd.fault
    assert mixed_fwd.unames("Axis1") == [(published_genuine,), (published_group,)]
    assert [float(row[0]) for row in mixed_fwd.grid()] == [40.0, 100.0]

    mixed_rev = parse_dataset(await execute(
        f"{inline_decl}SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{{published_group}, {hier}.&[AE]}} ON ROWS FROM [{CATALOG}]",
        session_id=SID,
    ))
    assert mixed_rev.fault is None, mixed_rev.fault
    assert mixed_rev.unames("Axis1") == [(published_group,), (published_genuine,)]
    assert [float(row[0]) for row in mixed_rev.grid()] == [100.0, 40.0]

    mixed_outside = parse_dataset(await execute(
        f"{inline_decl}SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{{hier}.&[EG], {published_group}}} ON ROWS FROM [{CATALOG}]",
        session_id=SID,
    ))
    assert mixed_outside.fault is None, mixed_outside.fault
    assert mixed_outside.unames("Axis1") == [(f"{hier}.[EG]",), (published_group,)]
    assert [float(row[0]) for row in mixed_outside.grid()] == [900.0, 100.0]

    # Session declaration: never silently redirect a plain member reference.
    created = await execute(
        f"CREATE SESSION MEMBER [{CATALOG}].{hier}.[AE] AS "
        f"Aggregate({{{hier}.&[AE], {hier}.&[DE]}})",
        session_id=SID,
    )
    assert "Fault" not in created
    session_plain = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{{published_genuine}}} ON ROWS FROM [{CATALOG}]",
        session_id=SID,
    ))
    assert session_plain.fault and "Ambiguous plain member reference" in session_plain.fault

    session_key = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{{hier}.&[AE]}} ON ROWS FROM [{CATALOG}]",
        session_id=SID,
    ))
    assert session_key.fault is None, session_key.fault
    assert [float(row[0]) for row in session_key.grid()] == [40.0]

    session_group = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{{published_group}}} ON ROWS FROM [{CATALOG}]",
        session_id=SID,
    ))
    assert session_group.fault is None, session_group.fault
    assert session_group.unames("Axis1") == [(published_group,)]
    assert [float(row[0]) for row in session_group.grid()] == [100.0]

    # A distinct non-colliding session group name remains selectable by plain name.
    created_distinct = await execute(
        f"CREATE SESSION MEMBER [{CATALOG}].{hier}.[Bundle] AS "
        f"Aggregate({{{hier}.&[AE], {hier}.&[DE]}})",
        session_id=SID,
    )
    assert "Fault" not in created_distinct
    session_bundle = parse_dataset(await execute(
        f"SELECT {{[Measures].[base_amount]}} ON COLUMNS, "
        f"{{{hier}.[Bundle]}} ON ROWS FROM [{CATALOG}]",
        session_id=SID,
    ))
    assert session_bundle.fault is None, session_bundle.fault
    assert [float(row[0]) for row in session_bundle.grid()] == [100.0]


async def test_a_calculated_member_below_one_item_of_a_hierarchy_is_refused_with_the_other_way(
    monkeypatch, session,
):
    """Bug-19602: the refusal says what to do instead of asking for brackets."""
    install_modely(monkeypatch, FactRouter(_FACTS))
    geo = "[Hierarchies].[Geography Channel]"
    created = await execute(
        f"CREATE SESSION MEMBER [{CATALOG}].{geo}.[Country].&[GB].[Pair] AS "
        f"Aggregate({{{geo}.[City].&[GB]&[London],{geo}.[City].&[GB]&[Leeds]}})", session_id=SID)
    assert "Pair" in created and "Group Selection" in created and "Fault" in created
