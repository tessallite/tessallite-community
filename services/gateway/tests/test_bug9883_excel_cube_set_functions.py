"""Bug-9883 — Excel's CUBESET / CUBERANKEDMEMBER / CUBEVALUE over a named set.

The owner's Windows Excel session of 2026-09-29 (gateway log, DEBUG_XMLA_RAW)
showed ``=CUBESET("Tessallite","[Top 5 Countries by Revenue]",...)``,
``=CUBERANKEDMEMBER(..., G22, 1)`` and ``=CUBEVALUE(..., G23, "[Measures].[base_amount]")``
all as ``#N/A``. Excel sent:

1. ``SELECT NON EMPTY Hierarchize({<set>}) ... ON 0`` -- correct (5 members);
2. ``SELECT {HEAD(<set>,1)} ON 0`` -- HEAD was ignored AND the Top-N axis was
   refilled with every other member of the level (no NON EMPTY), so the ranked
   member came back as the whole level;
3. ``WITH MEMBER [Measures].[XL_SD] AS 'COUNT(<set>)' SELECT {XL_SD} ON 0`` --
   NULL instead of 5.

Driven through the real ``_handle_execute`` with only the model-service and
query-router boundaries faked; the fake router answers from the SQL it receives,
so a translation that drops the Top-N or the member filter shows up as wrong
members/values.

Test escape: named-set tests covered inlining and Discover only; no test drove
Excel's cube-function statements (position/count over a set, or a Top-N axis
without NON EMPTY) through Execute. Guard: this file. Tier: T2.
"""
from __future__ import annotations

import gzip
import re

import pytest
from defusedxml import ElementTree as ET

from modely_excel_support import flat_member_name
from src.dax import xmla_server
from src.dax.mdx_set_functions import (
    has_set_valued_slicer,
    has_set_position_functions,
    reduce_set_slicers,
    reduce_set_position_functions,
)

CUBE = "acme-demo__project1__modely"
SET = "[Top 5 Countries by Revenue]"
W = "[Dimensions].[counterparty_country_code]"

_MEASURES = [
    {"id": "m1", "name": "base_amount", "default_agg": "sum"},
    {"id": "m2", "name": "transaction_amount", "default_agg": "sum"},
]
_DIMENSIONS = [{"id": "d1", "name": "counterparty_country_code"}]

# Revenue by country, highest first (the live ranking: DE, IT, US, NL, AE).
_REVENUE = {
    "DE": 280.0, "IT": 270.0, "US": 260.0, "NL": 250.0, "AE": 240.0,
    "EG": 50.0, "ES": 40.0, "FR": 30.0, "GB": 20.0,
}
_BASE = {k: v / 10 for k, v in _REVENUE.items()}


def test_set_position_precheck_uses_parsed_call_and_access_nodes():
    assert has_set_position_functions(
        "SELECT {Head({[a].[a].Members}, 1).Item(0)} ON 0 FROM [m]"
    )
    assert has_set_position_functions(
        "SELECT {{[a].[a].Members}.Count} ON 0 FROM [m]"
    )
    assert has_set_position_functions(
        "WITH MEMBER [Measures].[C] AS 'COUNT({[a].[a].&[x]})' "
        "SELECT {[Measures].[C]} ON 0 FROM [m]"
    )
    assert not has_set_position_functions(
        'SELECT {"Head({[a].[a].Members}, 1)"} ON 0 FROM [m] '
        '/* COUNT({[a].[a].Members}) */'
    )

_NAMED_SETS = [{
    "name": "Top 5 Countries by Revenue",
    "expression": f"TopCount({W}.Members, 5, [Measures].[transaction_amount])",
    "list_type": "advanced_mdx",
}]

_MDX_NS = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"


# Every router result states whether it is complete and which deployment ran it.
_ROUTER_RESULT = {"truncated": False, "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7}


def _fake_router(sql: str) -> dict:
    """Answer the translated SQL the way the source would."""
    measures = [m for m in ("base_amount", "transaction_amount") if m in sql]
    has_dim = "counterparty_country_code" in sql.split(" FROM ", 1)[0]
    countries = list(_REVENUE)
    in_list = re.search(r"counterparty_country_code\"?\s+IN\s*\(([^)]*)\)", sql)
    if in_list:
        wanted = re.findall(r"'([^']*)'", in_list.group(1))
        countries = [c for c in countries if c in wanted]
    eq = re.search(r"counterparty_country_code\"?\s*=\s*'([^']*)'", sql)
    if eq:
        countries = [c for c in countries if c == eq.group(1)]
    limit = re.search(r"\bLIMIT\s+(\d+)", sql, re.IGNORECASE)
    if limit:
        countries = sorted(countries, key=lambda c: -_REVENUE[c])[: int(limit.group(1))]
    if not has_dim:
        row = {}
        for m in measures:
            src = _REVENUE if m == "transaction_amount" else _BASE
            row[m] = sum(src[c] for c in countries)
        return {"columns": list(row), "rows": [row], **_ROUTER_RESULT}
    rows = []
    for c in countries:
        row = {"counterparty_country_code": c}
        for m in measures:
            row[m] = (_REVENUE if m == "transaction_amount" else _BASE)[c]
        rows.append(row)
    return {"columns": ["counterparty_country_code", *measures], "rows": rows, **_ROUTER_RESULT}


async def _execute(statement, monkeypatch, *, accept_gzip=False):
    sqls: list[str] = []

    async def fake_resolve_model_id(catalog, tenant_slug, jwt_token):
        return "model-1", "project-1", None, None

    async def fake_resolve_model_slug(catalog, model_id, tenant_slug, jwt_token):
        return "modely"

    async def fake_measures(*a, **kw):
        return [dict(m) for m in _MEASURES]

    async def fake_dimensions(*a, **kw):
        return [dict(d) for d in _DIMENSIONS]

    async def fake_empty(*a, **kw):
        return []

    async def fake_named_sets(*a, **kw):
        return [dict(s) for s in _NAMED_SETS]

    async def fake_members(model_id, dim, *a, **kw):
        return {"members": [{"key_value": c} for c in _REVENUE]}

    async def fake_execute_query(sql, model_id, tenant_slug, jwt_token,
                                 protocol="dax", **_kw):
        sqls.append(sql)
        return _fake_router(sql)

    async def fake_trust(*a, **kw):
        return {"_info_last_refreshed": "2026-09-29T21:20:03"}

    monkeypatch.setattr(xmla_server, "_resolve_model_id", fake_resolve_model_id)
    monkeypatch.setattr(xmla_server, "_resolve_model_slug", fake_resolve_model_slug)
    monkeypatch.setattr(xmla_server, "get_model_measures", fake_measures)
    monkeypatch.setattr(xmla_server, "get_model_dimensions", fake_dimensions)
    monkeypatch.setattr(xmla_server, "get_model_hierarchies", fake_empty)
    monkeypatch.setattr(xmla_server, "get_model_named_sets", fake_named_sets)
    monkeypatch.setattr(xmla_server, "get_model_kpis", fake_empty)
    monkeypatch.setattr(xmla_server, "get_dimension_members", fake_members)
    monkeypatch.setattr(xmla_server, "execute_query", fake_execute_query)
    monkeypatch.setattr(xmla_server, "_fetch_trust_values", fake_trust)

    escaped = (
        statement.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )
    envelope = f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{escaped}</Statement></Command>
      <Properties><PropertyList><Catalog>{CUBE}</Catalog>
        <SspropInitAppName>Excel</SspropInitAppName></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""
    method_el = xmla_server._find_method(ET.fromstring(envelope))
    token = xmla_server._accept_encoding.set("gzip, deflate" if accept_gzip else "")
    try:
        resp = await xmla_server._handle_execute(
            method_el, tenant_slug="acme-demo", jwt_token="tok", session_id="",
        )
    finally:
        xmla_server._accept_encoding.reset(token)
    body = resp.body
    if accept_gzip:
        assert resp.headers.get("Content-Encoding") == "gzip", body
        body = gzip.decompress(body)
    return body.decode("utf-8"), sqls


def _axis0_unames(body: str) -> list[str]:
    root = ET.fromstring(body)
    for axis in root.iter(f"{_MDX_NS}Axis"):
        if axis.get("name") == "Axis0":
            return [u.text for u in axis.iter(f"{_MDX_NS}UName")]
    return []


def _cells(body: str) -> dict[int, str | None]:
    root = ET.fromstring(body)
    out: dict[int, str | None] = {}
    for cell in root.iter(f"{_MDX_NS}Cell"):
        value = cell.find(f"{_MDX_NS}Value")
        out[int(cell.get("CellOrdinal"))] = value.text if value is not None else None
    return out


_TOP5 = [flat_member_name(W, c) for c in ("DE", "IT", "US", "NL", "AE")]


# --------------------------------------------------------------------------
# The three logged statements
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cubeset_evaluation_returns_the_five_members(monkeypatch):
    body, _ = await _execute(
        f"SELECT NON EMPTY Hierarchize({{{SET}}} ) DIMENSION PROPERTIES "
        f"HIERARCHY_UNIQUE_NAME ON 0 FROM [{CUBE}] CELL PROPERTIES CELL_ORDINAL",
        monkeypatch,
    )
    assert "Fault" not in body, body
    assert _axis0_unames(body) == _TOP5


@pytest.mark.asyncio
async def test_top_n_set_without_non_empty_is_still_five_members(monkeypatch):
    """Before the fix the empty-member restoration re-added EG, ES, FR, GB."""
    body, _ = await _execute(
        f"SELECT {{{SET}}} ON 0 FROM [{CUBE}] CELL PROPERTIES CELL_ORDINAL",
        monkeypatch,
    )
    assert "Fault" not in body, body
    assert _axis0_unames(body) == _TOP5


@pytest.mark.asyncio
async def test_cuberankedmember_head_returns_exactly_the_first_member(monkeypatch):
    body, _ = await _execute(
        f"SELECT {{HEAD({SET},1)}} ON 0 FROM [{CUBE}] CELL PROPERTIES CELL_ORDINAL",
        monkeypatch, accept_gzip=True,
    )
    assert "Fault" not in body, body
    assert _axis0_unames(body) == [flat_member_name(W, "DE")]


@pytest.mark.asyncio
async def test_cubeset_count_probe_returns_five(monkeypatch):
    body, sqls = await _execute(
        f"WITH MEMBER [Measures].[XL_SD] AS 'COUNT({SET})' "
        f"SELECT {{[Measures].[XL_SD]}} ON 0 FROM [{CUBE}] CELL PROPERTIES VALUE",
        monkeypatch,
    )
    assert "Fault" not in body, body
    assert float(_cells(body)[0]) == 5
    # The count came from evaluating the set, through the governed path.
    assert len(sqls) == 1 and "LIMIT 5" in sqls[0].upper()


@pytest.mark.parametrize("statement", [
    f"SELECT {{({W}.[DE],[Measures].[base_amount])}} ON 0 FROM [{CUBE}] "
    "CELL PROPERTIES VALUE, FORMAT_STRING",
    f"SELECT FROM [{CUBE}] WHERE ({W}.[DE],[Measures].[base_amount]) "
    "CELL PROPERTIES VALUE",
])
@pytest.mark.asyncio
async def test_cubevalue_on_the_ranked_member(monkeypatch, statement):
    body, _ = await _execute(statement, monkeypatch)
    assert "Fault" not in body, body
    assert float(_cells(body)[0]) == _BASE["DE"]


# --------------------------------------------------------------------------
# Other positional shapes
# --------------------------------------------------------------------------

@pytest.mark.parametrize("expr, expected", [
    (f"HEAD({SET},3)", ["DE", "IT", "US"]),
    (f"TAIL({SET},2)", ["NL", "AE"]),
    (f"SUBSET({SET},2,1)", ["US"]),
    (f"SUBSET({SET},3)", ["NL", "AE"]),
    (f"{{{SET}}}.Item(1)", ["IT"]),
])
@pytest.mark.asyncio
async def test_positional_set_functions(monkeypatch, expr, expected):
    body, _ = await _execute(
        f"SELECT {{{expr}}} ON 0 FROM [{CUBE}] CELL PROPERTIES CELL_ORDINAL",
        monkeypatch,
    )
    assert "Fault" not in body, body
    assert _axis0_unames(body) == [flat_member_name(W, c) for c in expected]


@pytest.mark.asyncio
async def test_non_literal_head_count_is_refused_not_ignored(monkeypatch):
    body, _ = await _execute(
        f"SELECT {{HEAD({SET},[Measures].[base_amount])}} ON 0 FROM [{CUBE}]",
        monkeypatch,
    )
    assert "Fault" in body
    assert "HEAD()" in body


@pytest.mark.asyncio
async def test_enumerated_set_keeps_its_written_order(monkeypatch):
    """A query result does not preserve an enumeration's order; HEAD must."""
    body, _ = await _execute(
        f"SELECT {{HEAD({{{W}.[GB], {W}.[DE]}}, 1)}} ON 0 FROM [{CUBE}]",
        monkeypatch,
    )
    assert "Fault" not in body, body
    assert _axis0_unames(body) == [flat_member_name(W, "GB")]


@pytest.mark.asyncio
async def test_position_function_in_the_slicer_is_refused(monkeypatch):
    """Each evaluation carries the slicer; reducing inside it would not end."""
    body, _ = await _execute(
        f"SELECT {{HEAD({SET},1)}} ON 0 FROM [{CUBE}] WHERE (HEAD({SET},1))",
        monkeypatch,
    )
    assert "Fault" in body
    assert "slicer" in body


# --------------------------------------------------------------------------
# The reducer on its own
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_member_identity_probe_is_left_for_the_catalogue():
    """Excel's ``{strtomember("..")}.item(0).item(0)`` probe is not a data set."""
    calls: list[str] = []

    async def evaluate(expr, exclude_empty):
        calls.append(expr)
        return []

    probe = (
        "WITH MEMBER [Measures].[XL_SD2] AS "
        "'{strtomember(\"[Measures].[base_amount]\")}.item(0).item(0).level.UniqueName' "
        f"SELECT {{[Measures].[XL_SD2]}} ON 0 FROM [{CUBE}]"
    )
    assert await reduce_set_position_functions(probe, evaluate) == probe
    assert calls == []


@pytest.mark.asyncio
async def test_count_flags_and_suffix():
    seen: list[tuple[str, bool]] = []

    async def evaluate(expr, exclude_empty):
        seen.append((expr, exclude_empty))
        return ["[a].[a].[1]", "[a].[a].[2]"]

    out = await reduce_set_position_functions(
        "COUNT({x}, EXCLUDEEMPTY) + {y}.Count + DistinctCount({z}) + TopCount({w}, 1)",
        evaluate,
    )
    assert out == "2 + 2 + DistinctCount({z}) + TopCount({w}, 1)"
    assert seen == [("{x}", True), ("{y}", False)]


@pytest.mark.asyncio
async def test_parser_span_reducer_handles_set_access_and_refuses_dynamic_position():
    from src.dax.ts_mdx_parser import parse_mdx

    async def evaluate(expr, exclude_empty):
        raise AssertionError(f"literal sets should not need evaluation: {expr}")

    statement = (
        "SELECT {HEAD({[A].[A].&[x], [A].[A].&[y]}, 2).Item(1)} "
        "ON 0 FROM [m]"
    )
    assert await reduce_set_position_functions(statement, evaluate) == (
        "SELECT {[A].[A].&[y]} ON 0 FROM [m]"
    )

    count_statement = "SELECT {{[A].[A].&[x], [A].[A].&[y]}.Count} ON 0 FROM [m]"
    assert await reduce_set_position_functions(count_statement, evaluate) == (
        "SELECT {2} ON 0 FROM [m]"
    )

    grouped_item = (
        "SELECT {({[A].[A].&[x], [A].[A].&[y]}).Item(1)} ON 0 FROM [m]"
    )
    assert await reduce_set_position_functions(grouped_item, evaluate) == (
        "SELECT {[A].[A].&[y]} ON 0 FROM [m]"
    )

    grouped_count = (
        "WITH MEMBER [Measures].[C] AS "
        "'({[A].[A].&[x], [A].[A].&[y]}).Count' "
        "SELECT {[Measures].[C]} ON 0 FROM [m]"
    )
    reduced_count = await reduce_set_position_functions(grouped_count, evaluate)
    assert parse_mdx(reduced_count).with_members[0].expression == "2"

    with pytest.raises(ValueError, match="whole-number literal"):
        await reduce_set_position_functions(
            "SELECT {HEAD({[A].[A].&[x]}, [Measures].[n])} ON 0 FROM [m]",
            evaluate,
        )


@pytest.mark.asyncio
async def test_bracketed_names_are_not_calls():
    async def evaluate(expr, exclude_empty):
        raise AssertionError(f"evaluated {expr}")

    text = "SELECT {[Measures].[Count (all)], [Measures].[Head(1)]} ON 0 FROM [c]"
    assert await reduce_set_position_functions(text, evaluate) == text


# --------------------------------------------------------------------------
# Cellset shape of the CUBE-function statements (owner re-test 2026-09-30:
# CUBESET / CUBESETCOUNT / CUBERANKEDMEMBER worked, but
# =CUBEVALUE(conn, <ranked member>, "[Measures].[base_amount]") showed #VALUE!
# with no value query sent). SSAS returns a Cell for every ordinal of the axes
# when CELL_ORDINAL is requested, and types COUNT() as an integer.
# --------------------------------------------------------------------------

_XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
_XSI_TYPE = "{http://www.w3.org/2001/XMLSchema-instance}type"


def _cell_elements(body: str) -> list:
    return list(ET.fromstring(body).iter(f"{_MDX_NS}Cell"))


@pytest.mark.parametrize("expr, count", [
    (f"HEAD({SET},1)", 1),
    (f"HEAD({SET},3)", 3),
    (f"{W}.[DE]", 1),
])
@pytest.mark.asyncio
async def test_member_only_statement_returns_a_cell_per_ordinal(
    monkeypatch, expr, count,
):
    """Before the fix CellData was empty: CELL_ORDINAL was returned for no cell."""
    body, _ = await _execute(
        f"SELECT {{{expr}}} ON 0 FROM [{CUBE}] CELL PROPERTIES CELL_ORDINAL",
        monkeypatch,
    )
    assert "Fault" not in body, body
    cells = _cell_elements(body)
    assert [int(c.get("CellOrdinal")) for c in cells] == list(range(count))
    # Owner re-test 2026-09-30 (raw capture): with a nil Value per cell and
    # eight unrequested member properties, Excel still showed #VALUE! for
    # CUBEVALUE(conn, <ranked member>, measure) and sent no value query. Only
    # what was asked is returned: CellInfo and cells carry CELL_ORDINAL alone,
    # and members carry the standard fields (MEMBER_TYPE is the minimal mode's).
    root = ET.fromstring(body)
    cell_info = [c.tag.split("}")[1] for c in root.find(f".//{_MDX_NS}CellInfo")]
    assert cell_info == ["CellOrdinal"]
    for cell in cells:
        assert list(cell) == []
    for member in root.iter(f"{_MDX_NS}Member"):
        assert [c.tag.split("}")[1] for c in member] == [
            "UName", "Caption", "LName", "LNum", "DisplayInfo", "MEMBER_TYPE",
        ]


@pytest.mark.asyncio
async def test_member_only_statement_asking_for_value_keeps_empty_celldata(
    monkeypatch,
):
    """PivotTable member discovery (VALUE only) is unchanged: no cells."""
    body, _ = await _execute(
        f"SELECT {{{W}.[DE]}} ON 0 FROM [{CUBE}] CELL PROPERTIES VALUE",
        monkeypatch,
    )
    assert "Fault" not in body, body
    assert _cell_elements(body) == []


def test_empty_axis_has_no_cells():
    from src.dax.mdx_execute import _build_real_cell_data

    xml = _build_real_cell_data(
        [W], [], [], [], [], None, [], ["counterparty_country_code"],
        cell_properties=["VALUE", "CELL_ORDINAL"],
    )
    assert xml == "<CellData/>"


@pytest.mark.asyncio
async def test_count_probe_value_is_an_integer(monkeypatch):
    body, _ = await _execute(
        f"WITH MEMBER [Measures].[XL_SD] AS 'COUNT({SET})' "
        f"SELECT {{[Measures].[XL_SD]}} ON 0 FROM [{CUBE}] CELL PROPERTIES VALUE",
        monkeypatch,
    )
    assert "Fault" not in body, body
    value = _cell_elements(body)[0].find(f"{_MDX_NS}Value")
    assert value.get(_XSI_TYPE) == "xsd:int"
    assert value.text == "5"


@pytest.mark.asyncio
async def test_quoted_signed_integer_calc_stays_integer(monkeypatch):
    body, _ = await _execute(
        "WITH MEMBER [Measures].[XL_SD] AS '-5' "
        f"SELECT {{[Measures].[XL_SD]}} ON 0 FROM [{CUBE}] CELL PROPERTIES VALUE",
        monkeypatch,
    )
    assert "Fault" not in body, body
    value = _cell_elements(body)[0].find(f"{_MDX_NS}Value")
    assert value.get(_XSI_TYPE) == "xsd:int"
    assert value.text == "-5"


@pytest.mark.asyncio
async def test_non_integer_constant_stays_double(monkeypatch):
    body, _ = await _execute(
        "WITH MEMBER [Measures].[XL_SD] AS '2.5' "
        f"SELECT {{[Measures].[XL_SD]}} ON 0 FROM [{CUBE}] CELL PROPERTIES VALUE",
        monkeypatch,
    )
    assert "Fault" not in body, body
    value = _cell_elements(body)[0].find(f"{_MDX_NS}Value")
    assert value.get(_XSI_TYPE) == "xsd:double"
    assert float(value.text) == 2.5


# --------------------------------------------------------------------------
# Slicers Excel writes for CUBEVALUE (owner Excel session 2026-09-30).
# ``WHERE(`` with no space was not read as a slicer at all, and a set-valued
# slicer (a CUBESET via AGGREGATE, or an inlined saved set) produced no filter:
# both returned the unfiltered grand total as the answer.
# Test escape: every slicer test wrote ``WHERE (`` with a space, and no test sent
# a set-valued slicer. Guard: the tests below. Tier: T3 (wrong numbers).
# --------------------------------------------------------------------------


def _values(body: str) -> list[str]:
    return [
        cell.find(f"{_MDX_NS}Value").text for cell in _cell_elements(body)
    ]


def test_set_slicer_precheck_reads_mdx_calls_not_quoted_data():
    assert has_set_valued_slicer(
        "SELECT {[Measures].[m]} ON 0 FROM [c] "
        "WHERE(TopCount([D].[H].Members, 5, [Measures].[m]))"
    )
    assert not has_set_valued_slicer(
        'SELECT {"TopCount([D].[H].Members, 5)"} ON 0 FROM [c] '
        "WHERE([D].[H].[x])"
    )
    assert not has_set_valued_slicer(
        "SELECT {[Measures].[m]} ON 0 FROM [c] WHERE(KPIValue([K]))"
    )


@pytest.mark.asyncio
async def test_set_slicer_reducer_uses_parsed_call_and_set_spans():
    evaluated = []

    async def evaluate(expression, _exclude_empty):
        evaluated.append(expression)
        return ["[D].[H].&[a]"]

    statement = (
        "SELECT {[Measures].[m]} ON 0 FROM [c] "
        "WHERE ({TopCount([D].[H].Members, 1, [Measures].[m])})"
    )

    reduced = await reduce_set_slicers(statement, evaluate)

    assert evaluated == ["TopCount([D].[H].Members, 1, [Measures].[m])"]
    assert reduced == (
        "SELECT {[Measures].[m]} ON 0 FROM [c] WHERE ({[D].[H].&[a]})"
    )


@pytest.mark.asyncio
async def test_slicer_without_space_after_where_filters(monkeypatch):
    body, sqls = await _execute(
        f"SELECT {{([Measures].[base_amount])}} ON 0 FROM [{CUBE}] "
        f"WHERE({W}.[DE]) CELL PROPERTIES VALUE",
        monkeypatch,
    )
    assert "Fault" not in body, body
    assert any("'DE'" in s for s in sqls), sqls
    assert [float(v) for v in _values(body)] == [_BASE["DE"]]


_TOP5_BASE = sum(_BASE[c] for c in ("DE", "IT", "US", "NL", "AE"))


@pytest.mark.parametrize("statement", [
    # CUBEVALUE(conn, <CUBESET over the saved set>, measure) -- Excel's form.
    f"WITH MEMBER {W}.[XL_SD0] AS 'AGGREGATE({SET})' "
    f"SELECT {{([Measures].[base_amount])}} ON 0 FROM [{CUBE}] "
    f"WHERE({W}.[XL_SD0]) CELL PROPERTIES VALUE",
    f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [{CUBE}] WHERE ({{{SET}}})",
    f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [{CUBE}] "
    f"WHERE (TopCount({W}.Members, 5, [Measures].[transaction_amount]))",
    # Bug-10585: the two-argument form over the query's own measure.
    f"WITH MEMBER {W}.[XL_SD0] AS 'AGGREGATE({SET}, [Measures].[base_amount])' "
    f"SELECT {{([Measures].[base_amount])}} ON 0 FROM [{CUBE}] "
    f"WHERE({W}.[XL_SD0]) CELL PROPERTIES VALUE",
])
@pytest.mark.asyncio
async def test_set_valued_slicer_totals_the_set_members(monkeypatch, statement):
    """Owner decision 2026-09-30: CUBEVALUE over a CUBESET returns the set total.

    Before: the slicer produced no filter and the grand total (all nine
    countries) came back as the Top-5 value.
    """
    body, sqls = await _execute(statement, monkeypatch)
    assert "Fault" not in body, body
    assert [float(v) for v in _values(body)] == [_TOP5_BASE]
    value_sql = sqls[-1]
    assert "base_amount" in value_sql and " IN (" in value_sql, sqls


@pytest.mark.parametrize("statement", [
    # A calculated slicer member that is not AGGREGATE(<set>).
    f"WITH MEMBER {W}.[X] AS '{W}.[DE] + {W}.[IT]' "
    f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [{CUBE}] WHERE({W}.[X])",
    # Bug-10585: AGGREGATE over a measure the query does not ask for.
    f"WITH MEMBER {W}.[X] AS 'AGGREGATE({SET}, [Measures].[transaction_amount])' "
    f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [{CUBE}] WHERE({W}.[X])",
    # ... or with an expression that is not a measure.
    f"WITH MEMBER {W}.[X] AS 'AGGREGATE({SET}, [Measures].[base_amount] * 2)' "
    f"SELECT {{[Measures].[base_amount]}} ON 0 FROM [{CUBE}] WHERE({W}.[X])",
    # ... or while the query asks for more than one measure.
    f"WITH MEMBER {W}.[X] AS 'AGGREGATE({SET}, [Measures].[base_amount])' "
    f"SELECT {{[Measures].[base_amount], [Measures].[transaction_amount]}} ON 0 "
    f"FROM [{CUBE}] WHERE({W}.[X])",
])
@pytest.mark.asyncio
async def test_unreducible_slicer_is_refused_not_run_unfiltered(
    monkeypatch, statement,
):
    body, sqls = await _execute(statement, monkeypatch)
    assert "Fault" in body, body
    assert not any(
        "base_amount" in s and " IN " not in s and "=" not in s for s in sqls
    ), sqls


@pytest.mark.asyncio
async def test_set_placement_probe_returns_only_what_was_asked(monkeypatch):
    """Excel's drag of a saved set onto a PivotTable evaluates it alone."""
    body, _ = await _execute(
        f"SELECT NON EMPTY Hierarchize({{{SET}}} )  DIMENSION PROPERTIES "
        f"HIERARCHY_UNIQUE_NAME ON 0 FROM [{CUBE}] CELL PROPERTIES CELL_ORDINAL",
        monkeypatch,
    )
    assert "Fault" not in body, body
    root = ET.fromstring(body)
    members = list(root.iter(f"{_MDX_NS}Member"))
    assert [m.find(f"{_MDX_NS}Caption").text for m in members] == [
        "DE", "IT", "US", "NL", "AE",
    ]
    for member in members:
        assert [c.tag.split("}")[1] for c in member] == [
            "UName", "Caption", "LName", "LNum", "DisplayInfo", "MEMBER_TYPE",
            "HIERARCHY_UNIQUE_NAME",
        ]
    cell_info = [c.tag.split("}")[1] for c in root.find(f".//{_MDX_NS}CellInfo")]
    assert cell_info == ["CellOrdinal"]
    assert all(list(c) == [] for c in _cell_elements(body))
    slicer = [a for a in root.iter(f"{_MDX_NS}Axis") if a.get("name") == "SlicerAxis"]
    assert not list(slicer[0].iter(f"{_MDX_NS}Member"))


def test_saved_set_is_published_as_static():
    """MDSCHEMA_SETS.SET_EVALUATION_CONTEXT must be a defined value (1 = static)."""
    from src.dax.mdschema import _rows_sets

    rows = _rows_sets(CUBE, [dict(s) for s in _NAMED_SETS], _DIMENSIONS)
    assert [r["SET_EVALUATION_CONTEXT"] for r in rows] == ["1"]


def test_every_saved_set_is_published_as_global():
    """Bug-7258 (owner decision 2026-09-30): named sets are modeller-defined on
    the server, so MDSCHEMA_SETS.SCOPE is MDSET_SCOPE_GLOBAL (1) whatever the
    stored value; 2 would tell Excel it is a client session set."""
    from src.dax.mdschema import _rows_sets

    stored = [dict(s, scope=2) for s in _NAMED_SETS] + [dict(s, name="x", scope=1) for s in _NAMED_SETS]
    rows = _rows_sets(CUBE, stored, _DIMENSIONS)
    assert [r["SCOPE"] for r in rows] == ["1", "1"]


@pytest.mark.asyncio
async def test_calculation_owned_running_head_survives_static_probe_reduction():
    """Bug-10832: parsed ownership follows bodies when earlier replacements shift spans."""
    from src.dax.mdx_calc_members import parse_calc_members
    from src.dax.ts_mdx_parser import parse_mdx
    prefix="Sum(Head([Product].[Product].CurrentMember.Level.Members,Rank([Product].[Product].CurrentMember,[Product].[Product].CurrentMember.Level.Members)),[Measures].[Sales])"
    statement="WITH MEMBER [Measures].[Size] AS Count({[Product].[Product].&[A],[Product].[Product].&[B]}) MEMBER [Measures].[Running] AS "+prefix+" SELECT {[Measures].[Running]} ON 0,Head({[Product].[Product].&[A],[Product].[Product].&[B]},1) ON 1 FROM [demo]"
    calculations=parse_calc_members(parse_mdx(statement).with_members,before_set_reduction=True)
    async def evaluate(*args):
        pytest.fail("Literal static probes need no governed set enumeration")
    reduced=await reduce_set_position_functions(statement,evaluate,calculation_members=calculations)
    assert prefix in reduced
    assert " AS 2 " in reduced
    assert ",[Product].[Product].&[B]" not in reduced.split("SELECT",1)[1]
    with pytest.raises(ValueError):
        near=prefix.replace("Rank([Product].[Product].CurrentMember", "Rank([Other].[Other].CurrentMember")
        parse_calc_members(parse_mdx("WITH MEMBER [Measures].[Running] AS "+near+" SELECT {[Measures].[Running]} ON 0 FROM [demo]").with_members,before_set_reduction=True)


# --------------------------------------------------------------------------
# Bug-10937 -- Excel's slicer member count: ``<level>.members.count``
# --------------------------------------------------------------------------
#
# Before it draws a slicer (or a Timeline) Excel asks how many members the level
# has. The grammar reads ``<level>.members.count`` as one member reference, so
# the reducer did not see a count: the calculated member was left blank and the
# statement ran as a query over every measure of the model with no dimension,
# which fails as soon as the persona can see a period-aware measure.
#
# Test escape: the ``.Count`` suffix on a level's members was never driven
# through Execute; the real-Excel slicer case ran only as a persona with no
# period-aware measure, where the all-measures query happens to succeed.
# Guard: the tests below, plus the administrator slicer case in
# tests/excel-xmla. Tier: T2.

LEVEL = (
    "[counterparty_country_code].[counterparty_country_code]"
    ".[counterparty_country_code]"
)
COUNT_STATEMENT = (
    "with member [Measures].[__XLolapslicermembercount] as "
    f"{LEVEL}.members.count \r\n"
    "select { [Measures].[__XLolapslicermembercount] } on 0 \r\n"
    f"from [{CUBE}] \r\ncell properties value"
)


def test_level_members_count_is_a_set_position_function():
    assert has_set_position_functions(COUNT_STATEMENT)
    # A member that happens to be called Count, and a level called Members, are
    # names, not the count of a set.
    assert not has_set_position_functions(
        "SELECT {[d].[h].[members].[count]} ON 0 FROM [m]"
    )
    assert not has_set_position_functions("SELECT {[d].[h].[l].Members} ON 0 FROM [m]")


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["members.count", "Members.Count", "AllMembers.Count"])
async def test_reducer_counts_the_members_the_governed_evaluation_returns(suffix):
    seen: list[tuple[str, bool]] = []

    async def evaluate(expr, exclude_empty):
        seen.append((expr, exclude_empty))
        return ["[d].[h].[l].&[a]", "[d].[h].[l].&[b]", "[d].[h].[l].&[c]"]

    out = await reduce_set_position_functions(
        f"WITH MEMBER [Measures].[c] AS [d].[h].[l].{suffix} "
        "SELECT {[Measures].[c]} ON 0 FROM [m]",
        evaluate,
    )
    assert out == (
        "WITH MEMBER [Measures].[c] AS 3 SELECT {[Measures].[c]} ON 0 FROM [m]"
    )
    members = suffix.rsplit(".", 1)[0]
    assert seen == [(f"[d].[h].[l].{members}", False)]


@pytest.mark.asyncio
async def test_excel_slicer_member_count_returns_the_number_of_members(monkeypatch):
    body, sqls = await _execute(COUNT_STATEMENT, monkeypatch)
    assert "Fault" not in body, body
    value = _cell_elements(body)[0].find(f"{_MDX_NS}Value")
    assert value.get(_XSI_TYPE) == "xsd:int"
    assert value.text == str(len(_REVENUE))
    # One governed member query for the level; no measure is pulled.
    assert len(sqls) == 1
    assert "counterparty_country_code" in sqls[0]
    assert "base_amount" not in sqls[0] and "transaction_amount" not in sqls[0]
