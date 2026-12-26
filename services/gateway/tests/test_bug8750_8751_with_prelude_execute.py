"""Bug-8750 + Bug-8751: a ``WITH`` prelude must not corrupt axis extraction, and
a Measures-namespace calculated member must not be resolved as a SQL column.

Both were found while proving Bug-8379 end-to-end, and together they made the
whole calculated-member ("Show Values As") family unreachable through XMLA
Execute:

Bug-8750 — ``_mdx_axis_expr(mdx, 0)`` fell back to
``(?:SELECT|,)\\s+(.*?)\\s+ON\\s+(?:COLUMNS|0)`` and ``re.search`` takes the
LEFTMOST anchor, so ANY comma inside the ``WITH MEMBER ... AS ...`` prelude
anchored the axis-0 capture mid-expression. The captured fragment then read as
axis content: an enumerated member in it became a keep-only ``WHERE`` filter on
the MAIN detail SQL (a pivot asking for every product silently returned one), a
ROWS-axis dimension was attributed to the COLUMNS axis (wrong % of Row/Column
Total split), and an unfilterable reference tripped the Bug-1060 fail-loud audit
and refused the Execute outright. ``_mdx_axis_has_non_empty`` carried the
identical fallback and the identical hole.

Bug-8751 — ``_mdx_to_sql`` excluded the Info/trust measures (Bug-6887) and the
KPI goal/status constants (Bug-6888) from SQL measure resolution but not the
statement's OWN ``WITH MEMBER [Measures].[X]`` declarations, so every such pivot
faulted with "Measure not available to this persona: X" before issuing any SQL.

Test escape: every calc-member test either called ``mdx_calc_members`` /
``build_real_execute_response`` directly, or drove ``_handle_execute`` with a
DIMENSION-namespace member — and mocked ``execute_query`` to return fixed rows
regardless of the SQL, so a spurious ``WHERE`` was invisible. Guard: this module
asserts the SQL TEXT and the rendered cell values. Tier: T2.
"""
from __future__ import annotations

import re

import pytest
from defusedxml import ElementTree as ET

from src.dax.xmla_server import (
    _mdx_axis_expr,
    _mdx_axis_has_non_empty,
    _mdx_declared_calc_measures,
    _mdx_extract_axis_member_filters,
    _mdx_to_sql,
)

_AGG_PRELUDE_STMT = (
    "WITH MEMBER [Product].[Product].[Grp] AS "
    "AGGREGATE({[Product].[Product].&[P1], [Product].[Product].&[P2]})\n"
    "SELECT {[Measures].[Amt]} ON COLUMNS, "
    "{[Product].[Product].Members} ON ROWS FROM [m]"
)

_PCT_PRELUDE_STMT = (
    "WITH MEMBER [Measures].[PctGT] AS "
    "'[Measures].[Amt] / ([Measures].[Amt], [Product].[Product].[All])' "
    "SELECT {[Measures].[Amt], [Measures].[PctGT]} ON COLUMNS, "
    "{[Product].[Product].Members} ON ROWS FROM [m]"
)

_MEASURES = [{"id": "m1", "name": "Amt", "default_agg": "avg"}]
_DIMENSIONS = [{"id": "d1", "name": "Product"}]


# ---------------------------------------------------------------------------
# Bug-8750 — axis extraction
# ---------------------------------------------------------------------------

def test_axis0_is_not_anchored_on_a_comma_inside_the_with_prelude():
    assert _mdx_axis_expr(_AGG_PRELUDE_STMT, 0) == "{[Measures].[Amt]}"
    assert _mdx_axis_expr(_AGG_PRELUDE_STMT, 1) == "{[Product].[Product].Members}"


def test_leaked_prelude_member_no_longer_becomes_a_keep_only_filter():
    """The silent wrong number: an enumerated member from the WITH clause was
    merged into ``where_filters`` (Bug-5548 path) and restricted the MAIN SQL."""
    col = _mdx_axis_expr(_AGG_PRELUDE_STMT, 0)
    row = _mdx_axis_expr(_AGG_PRELUDE_STMT, 1)
    assert _mdx_extract_axis_member_filters(
        col + " " + row, {"Product"},
        hierarchy_level_dim_map={}, hierarchy_default_dim_map={},
    ) == {}


def test_main_sql_for_a_custom_group_pivot_is_not_narrowed_to_one_member():
    """End of the same chain, at the SQL the router actually receives."""
    sql, _ = _mdx_to_sql(_AGG_PRELUDE_STMT, _MEASURES, _DIMENSIONS, model_slug="m")
    assert "WHERE" not in sql.upper(), (
        f"the WITH prelude leaked a keep-only filter into the detail SQL: {sql}"
    )
    assert 'GROUP BY "Product"' in sql, sql


@pytest.mark.parametrize("scope", ["where", "subselect"])
def test_relative_calc_refuses_target_hierarchy_slicers(scope):
    """Bug-10759: WHERE and nested subselects can omit a relative predecessor."""
    members = "{[Product].[Product].&[P1], [Product].[Product].&[P3]}"
    if scope == "where":
        source = f"FROM [m] WHERE ({members})"
        rows = "[Product].[Product].Members"
    else:
        source = f"FROM (SELECT {members} ON COLUMNS FROM [m])"
        rows = "[Product].[Product].Members"
    statement = (
        "WITH MEMBER [Measures].[Delta] AS [Measures].[Amt] - "
        "([Measures].[Amt], [Product].[Product].CurrentMember.PrevMember) "
        "SELECT {[Measures].[Amt], [Measures].[Delta]} ON COLUMNS, "
        f"{rows} ON ROWS {source}"
    )

    with pytest.raises(ValueError, match="explicitly filtered member subset"):
        _mdx_to_sql(statement, _MEASURES, _DIMENSIONS, model_slug="m")


@pytest.mark.parametrize("rows, fault", [
    (
        "Filter([Product].[Product].Members, [Measures].[Amt] > 50)",
        "measure Filter",
    ),
    (
        "Filter([Product].[Product].Members, "
        'Left([Product].[Product].CurrentMember.Name, 1) = "P")',
        "label Filter",
    ),
])
@pytest.mark.parametrize("navigation", ["PrevMember", "NextMember", "Lag(1)", "Lead(1)"])
def test_relative_calc_refuses_filter_pruned_predecessor(rows, fault, navigation):
    """Bug-10759/F04: Filter cannot redefine hierarchy neighbors."""
    statement = (
        "WITH MEMBER [Measures].[Delta] AS [Measures].[Amt] - "
        "([Measures].[Amt], [Product].[Product].CurrentMember."
        f"{navigation}) "
        "SELECT {[Measures].[Amt], [Measures].[Delta]} ON COLUMNS, "
        f"{rows} ON ROWS FROM [m]"
    )
    with pytest.raises(ValueError, match=fault):
        _mdx_to_sql(statement, _MEASURES, _DIMENSIONS, model_slug="m")


@pytest.mark.parametrize("navigation, rows, where, dimensions", [
    (
        "PrevMember",
        "[Product].[Product].Members",
        "",
        _DIMENSIONS,
    ),
    (
        "Lag(0)",
        "{[Product].[Product].&[P1], [Product].[Product].&[P3]}",
        "",
        _DIMENSIONS,
    ),
    (
        "PrevMember",
        "[Product].[Product].Members",
        " WHERE ([Region].[Region].&[EU])",
        [*_DIMENSIONS, {"id": "d2", "name": "Region"}],
    ),
    (
        "PrevMember",
        "Filter([Region].[Region].Members, "
        'Left([Region].[Region].CurrentMember.Name, 1) = "E")',
        "",
        [*_DIMENSIONS, {"id": "d2", "name": "Region"}],
    ),
    (
        "Lag(0)",
        "TopCount([Product].[Product].Members, 2, [Measures].[Amt])",
        "",
        _DIMENSIONS,
    ),
    (
        "Lag(0)",
        "BottomCount([Product].[Product].Members, 2, [Measures].[Amt])",
        "",
        _DIMENSIONS,
    ),
    (
        "Lag(0)",
        "Filter([Product].[Product].Members, [Measures].[Amt] > 50)",
        "",
        _DIMENSIONS,
    ),
    (
        "Lag(0)",
        "Filter([Product].[Product].Members, "
        'Left([Product].[Product].CurrentMember.Name, 1) = "P")',
        "",
        _DIMENSIONS,
    ),
])
def test_relative_calc_keeps_full_zero_offset_and_unrelated_context(
    navigation, rows, where, dimensions,
):
    """The guard applies only to a filtered nonzero navigation target."""
    statement = (
        "WITH MEMBER [Measures].[Delta] AS [Measures].[Amt] - "
        "([Measures].[Amt], [Product].[Product].CurrentMember."
        f"{navigation}) "
        "SELECT {[Measures].[Amt], [Measures].[Delta]} ON COLUMNS, "
        f"{rows} ON ROWS FROM [m]{where}"
    )

    sql, protocol = _mdx_to_sql(statement, _MEASURES, dimensions, model_slug="m")

    assert protocol == "jdbc"
    assert sql


def test_subselect_and_rows_first_axis_shapes_are_unchanged():
    """The fix slices at the statement's TOP-LEVEL SELECT, so a subselect's inner
    SELECT (inside ``FROM ( ... )``) and a ROWS-first axis order must be
    unaffected — these are the two shapes an over-eager slice would break."""
    subselect = (
        "SELECT {[Measures].[Amt]} ON COLUMNS, {[Product].[Product].Members} ON ROWS "
        "FROM (SELECT ({[Product].[Product].&[P1]}) ON COLUMNS FROM [m])"
    )
    assert _mdx_axis_expr(subselect, 0) == "{[Measures].[Amt]}"
    assert _mdx_axis_expr(subselect, 1) == "{[Product].[Product].Members}"

    rows_first = (
        "SELECT NON EMPTY {[Product].[Product].Members} ON ROWS, "
        "{[Measures].[Amt]} ON COLUMNS FROM [m]"
    )
    assert _mdx_axis_expr(rows_first, 0) == "{[Measures].[Amt]}"
    assert _mdx_axis_expr(rows_first, 1) == "{[Product].[Product].Members}"
    assert _mdx_axis_has_non_empty(rows_first, 1) is True
    assert _mdx_axis_has_non_empty(rows_first, 0) is False


def test_non_empty_detection_also_survives_a_with_prelude():
    """``_mdx_axis_has_non_empty`` shares the fallback and had the same hole; a
    wrong answer here silently prunes or restores zero-fact members."""
    stmt = (
        "WITH MEMBER [Measures].[PctGT] AS "
        "'[Measures].[Amt] / ([Measures].[Amt], [Product].[Product].[All])' "
        "SELECT NON EMPTY {[Measures].[Amt], [Measures].[PctGT]} ON COLUMNS, "
        "{[Product].[Product].Members} ON ROWS FROM [m]"
    )
    assert _mdx_axis_has_non_empty(stmt, 0) is True
    assert _mdx_axis_has_non_empty(stmt, 1) is False


# ---------------------------------------------------------------------------
# Bug-8751 — a declared calc member is not a SQL column
# ---------------------------------------------------------------------------

def test_declared_calc_measure_names_are_detected():
    assert set(_mdx_declared_calc_measures(_PCT_PRELUDE_STMT)) == {"PctGT"}
    # A dimension-namespace member is NOT a measure declaration.
    assert set(_mdx_declared_calc_measures(_AGG_PRELUDE_STMT)) == set()
    # Unbracketed form (legal MDX, seen in the wild).
    assert set(_mdx_declared_calc_measures(
        "WITH MEMBER [Measures].cChildren AS '1' "
        "SELECT {[Measures].cChildren} ON 0 FROM [m]"
    )) == {"cChildren"}
    # No prelude at all.
    assert set(_mdx_declared_calc_measures(
        "SELECT {[Measures].[Amt]} ON 0 FROM [m]"
    )) == set()


def test_calc_member_is_dropped_from_sql_and_its_base_measure_kept():
    sql, protocol = _mdx_to_sql(
        _PCT_PRELUDE_STMT, _MEASURES, _DIMENSIONS, model_slug="m",
    )
    assert protocol == "jdbc"
    assert "PctGT" not in sql, f"the calc member reached SQL resolution: {sql}"
    assert 'AVG("Amt") AS "Amt"' in sql, sql


def test_calc_member_alone_on_the_axis_still_projects_its_input_measure():
    """The client may put ONLY the calc member on COLUMNS. Its base measure is
    then referenced solely inside the WITH expression — without projecting it the
    evaluator has no input and every cell renders blank."""
    stmt = (
        "WITH MEMBER [Measures].[PctGT] AS "
        "'[Measures].[Amt] / ([Measures].[Amt], [Product].[Product].[All])' "
        "SELECT {[Measures].[PctGT]} ON COLUMNS, "
        "{[Product].[Product].Members} ON ROWS FROM [m]"
    )
    sql, _ = _mdx_to_sql(stmt, _MEASURES, _DIMENSIONS, model_slug="m")
    assert 'AVG("Amt") AS "Amt"' in sql, (
        f"the calc member's input measure was not projected: {sql}"
    )


def test_a_persona_excluded_input_measure_is_forwarded_under_its_own_name():
    """Dropping the calc member must not drop its input: an input measure the
    cube metadata does not carry is forwarded under its own name, so the model
    service refuses the query (Bug-11708, constitution 1.8 and 2.18)."""
    stmt = (
        "WITH MEMBER [Measures].[PctGT] AS "
        "'[Measures].[Secret] / ([Measures].[Secret], [Product].[Product].[All])' "
        "SELECT {[Measures].[PctGT]} ON COLUMNS, "
        "{[Product].[Product].Members} ON ROWS FROM [m]"
    )
    sql, protocol = _mdx_to_sql(stmt, _MEASURES, _DIMENSIONS, model_slug="m")
    assert protocol == "jdbc"
    assert '"Secret"' in sql.split(" FROM ")[0]
    assert "PctGT" not in sql


# ---------------------------------------------------------------------------
# Both, through the real Execute path, with known answers
# ---------------------------------------------------------------------------

def _envelope(statement: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Body>
    <Execute xmlns="urn:schemas-microsoft-com:xml-analysis">
      <Command><Statement>{statement}</Statement></Command>
      <Properties><PropertyList><Catalog>m</Catalog></PropertyList></Properties>
    </Execute>
  </soap:Body>
</soap:Envelope>"""


@pytest.mark.asyncio
@pytest.mark.parametrize("row_selection, selected", [
    (
        "{[Product].[Product].&[P1], [Product].[Product].&[P3]}",
        ["P1","P3"],
    ),
    (
        "TopCount([Product].[Product].Members, 2, [Measures].[Amt])",
        ["P3","P1"],
    ),
    (
        "BottomCount([Product].[Product].Members, 2, [Measures].[Amt])",
        ["P2","P1"],
    ),
    (
        "Filter([Product].[Product].Members, [Measures].[Amt] > 50)",
        ["P1","P3"],
    ),
    (
        "Filter([Product].[Product].Members, "
        'Left([Product].[Product].CurrentMember.Name, 2) = "P3")',
        ["P3"],
    ),
    (
        "Filter([Product].[Product].Members, "
        "[Product].[Product].CurrentMember.Name = 'P3')",
        ["P3"],
    ),
], ids=["member-subset", "topcount", "bottomcount", "measure-filter", "label-filter", "label-equality"])
@pytest.mark.parametrize("peer_case",["complete","capped","version_race"])
async def test_relative_calc_uses_governed_peers_for_narrowed_target(
    row_selection, selected, peer_case, monkeypatch,
):
    """Bug-10759: a selected subset can omit a PrevMember predecessor."""
    from xml.sax.saxutils import escape
    from src.dax import xmla_server

    owner_calls: list[str] = []

    async def fri(catalog, tenant_slug, jwt_token):
        return "model-1", "project-1", {"id":"persona-1"}, None

    async def fmm(model_id, tenant_slug, jwt_token, **kw):
        return [{"id": "m1", "name": "Amt", "default_agg": "sum"}]

    async def fmd(model_id, tenant_slug, jwt_token, **kw):
        return [{"id": "d1", "name": "Product"}]

    async def fnone(*a, **kw):
        return []

    async def models(*a,**kw):
        return [{"id":"model-1","slug":"m"}]

    async def freshness(*a,**kw):
        return None

    async def members(model_id,dimension,tenant_slug,jwt_token,**kwargs):
        assert model_id=="model-1" and dimension=="Product"
        assert jwt_token=="tok" and kwargs["persona_id"]=="persona-1"
        assert kwargs["execution_context"] is True
        return {"complete":True,"members":[{"value":member} for member in ["P1","P2","P3"]],
                "executed_deployed_version_id":"v1","executed_deploy_epoch":7}

    async def feq(sql, model_id, tenant_slug, jwt_token, protocol="dax", **_kw):
        assert jwt_token=="tok" and _kw["persona_id"]=="persona-1"
        owner_calls.append(sql)
        is_peer = len(owner_calls)>1
        values = {"P1":100,"P2":10,"P3":200}
        return {
            "columns": ["Product", "Amt"],
            "rows": [{"Product":member,"Amt":values[member]} for member in (["P1","P2","P3"] if is_peer else selected)],
            "executed_deployed_version_id":"v2" if is_peer and peer_case=="version_race" else "v1",
            "executed_deploy_epoch":7,"truncated":is_peer and peer_case=="capped",
        }

    for name, fn in {
        "_resolve_model_id": fri,
        "get_model_measures": fmm,
        "get_model_dimensions": fmd,
        "get_model_hierarchies": fnone,
        "get_model_named_sets": fnone,
        "execute_query": feq,
        "get_dimension_members":members,"list_all_models_for_tenant":models,
        "get_model_parameters":fnone,"_cube_last_data_update":freshness,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)

    statement = (
        "WITH MEMBER [Measures].[Delta] AS [Measures].[Amt] - "
        "([Measures].[Amt], [Product].[Product].CurrentMember.PrevMember) "
        "SELECT {[Measures].[Amt], [Measures].[Delta]} ON COLUMNS, "
        f"{row_selection} ON ROWS FROM [m]"
    )
    root = ET.fromstring(_envelope(escape(statement)))
    response = await xmla_server._handle_execute(
        xmla_server._find_method(root), tenant_slug="demo", jwt_token="tok",
        session_id="sid-bug-10759-gapped-members",
    )
    body = response.body.decode("utf-8") if isinstance(response.body, bytes) else str(response.body)

    assert len(owner_calls)==2
    assert "LIMIT" not in owner_calls[1].upper()
    assert "HAVING" not in owner_calls[1].upper()
    assert "WHERE" not in owner_calls[1].upper()
    if peer_case!="complete":
        assert "Fault" in body and "relative" in body.casefold(),body
        return
    assert "Fault" not in body,body
    cells = {}
    for cell in ET.fromstring(body).iter():
        if cell.tag.endswith("Cell"):
            value = next(node for node in cell if node.tag.endswith("Value")).text
            cells[int(cell.attrib["CellOrdinal"])] = float(value) if value is not None else None
    expected = {}
    for index,member in enumerate(selected):
        expected[index*2] = {"P1":100,"P2":10,"P3":200}[member]
        expected[index*2+1] = {"P1":100,"P2":-90,"P3":190}[member]
    assert cells==expected,body


def test_relative_peer_translation_retains_subcube_and_independent_population():
    import sqlglot
    statement = (
        "WITH MEMBER [Measures].[Delta] AS [Measures].[Amt] - "
        "([Measures].[Amt], [Product].[Product].CurrentMember.PrevMember) "
        "SELECT {[Measures].[Amt],[Measures].[Delta]} ON 0, "
        "TopCount([Product].[Product].Members,1,[Measures].[Amt]) ON 1 "
        "FROM (SELECT {[Product].[Product].&[P1],[Product].[Product].&[P3]} ON 0 FROM [m]) "
        "WHERE ([Region].[Region].&[EU])"
    )
    dimensions = [*_DIMENSIONS,{"id":"region","name":"Region"}]
    display,_ = _mdx_to_sql(statement,_MEASURES,dimensions,model_slug="m",relative_context_mode="display")
    peers,_ = _mdx_to_sql(statement,_MEASURES,dimensions,model_slug="m",relative_context_mode="peers")
    display_tree = sqlglot.parse_one(display,read="postgres")
    peer_tree = sqlglot.parse_one(peers,read="postgres")
    assert display_tree.args["limit"] is not None
    assert peer_tree.args.get("limit") is None
    assert {column.name for column in peer_tree.args["where"].find_all(sqlglot.exp.Column)}=={"Product","Region"}
    assert {literal.this for literal in peer_tree.args["where"].find_all(sqlglot.exp.Literal)}=={"P1","P3","EU"}


@pytest.mark.asyncio
@pytest.mark.parametrize("context_case", [
    "dense", "equal_sparse", "missing_value", "zero", "capped", "version_race",
    "epoch_race", "owner_error", "owner_unavailable", "owner_denied", "cell_cap", "null_identity",
])
async def test_relative_execute_reuses_complete_governed_member_context(monkeypatch, context_case):
    import json
    import httpx
    from xml.sax.saxutils import escape
    from src.dax import xmla_server
    from src import router_client

    async def resolve(*args):
        return "model-1", "project-1", {"id": "persona-1"}, None

    async def measures(*args, **kwargs):
        return [{"id": "m1", "name": "Amt", "default_agg": "sum"}]

    async def dimensions(*args, **kwargs):
        return [{"id": "d1", "name": "Product"}]

    async def empty(*args, **kwargs):
        return []

    async def parameters(*args, **kwargs):
        return [{"name": "cutoff"}]

    async def freshness(*args, **kwargs):
        return None

    async def models(*args, **kwargs):
        return [{"id": "model-1", "slug": "m"}]

    selected = ["P1", "P2", "P3"] if context_case in ("dense", "missing_value") else ["P1", "P3"]
    values = {"P1": 10, "P2": None if context_case == "missing_value" else 20, "P3": 30}
    if context_case == "null_identity":
        selected = [None, "None", "X"]
        values = {None: 10, "None": 20, "X": 40}
    calls = []

    async def execute(sql, model_id, tenant_slug, jwt_token, **kwargs):
        assert jwt_token == "fixture-token" and kwargs["persona_id"] == "persona-1"
        assert kwargs["session_vars"] == {"app.cutoff": "2026"}
        return {
            "columns": ["Product", "Amt"],
            "rows": [{"Product": member, "Amt": values[member]} for member in selected],
            "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7,
            "truncated": context_case == "cell_cap",
        }

    async def discover_response(request):
        calls.append(request)
        body = json.loads(request.content)
        assert request.headers["authorization"] == "Bearer fixture-token"
        assert body["persona_id"] == "persona-1"
        assert body["session_vars"] == {"app.cutoff": "2026"}
        assert body["execution_context"] is True
        assert body["dimension_name"] == "Product"
        if context_case == "owner_error":
            return httpx.Response(413, json={"detail": "Result memory limit"})
        if context_case == "owner_unavailable":
            return httpx.Response(503, json={"detail": "Internal source failure"})
        if context_case == "owner_denied":
            return httpx.Response(403, json={"detail": "Field outside persona"})
        return httpx.Response(200, json={
            "members": [{"value": member, "ordinal": index} for index, member in enumerate(
                [None, "None", "X"] if context_case == "null_identity" else ["P1", "P2", "P3"]
            )],
            "levels": ["Product"], "complete": context_case != "capped",
            "executed_deployed_version_id": "v2" if context_case == "version_race" else "v1",
            "executed_deploy_epoch": 8 if context_case == "epoch_race" else 7,
        })

    original_client = httpx.AsyncClient
    monkeypatch.setattr(router_client.httpx, "AsyncClient", lambda **kwargs: original_client(
        transport=httpx.MockTransport(discover_response), **kwargs,
    ))
    for name, function in {
        "_resolve_model_id": resolve, "get_model_measures": measures,
        "get_model_dimensions": dimensions, "get_model_hierarchies": empty,
        "get_model_named_sets": empty, "get_model_parameters": parameters,
        "execute_query": execute, "_cube_last_data_update": freshness,
        "list_all_models_for_tenant": models,
    }.items():
        monkeypatch.setattr(xmla_server, name, function)

    navigation = "Lag(0)" if context_case == "zero" else "PrevMember"
    statement = (
        "WITH MEMBER [Measures].[Delta] AS [Measures].[Amt] - "
        f"([Measures].[Amt], [Product].[Product].CurrentMember.{navigation}) "
        "SELECT {[Measures].[Delta]} ON COLUMNS, "
        "NON EMPTY [Product].[Product].Members ON ROWS FROM [m]"
    )
    envelope = _envelope(escape(statement)).replace(
        "</Execute>", "<Parameters><Parameter><Name>cutoff</Name>"
        "<Value>2026</Value></Parameter></Parameters></Execute>",
    )
    response = await xmla_server._handle_execute(
        xmla_server._find_method(ET.fromstring(envelope)), tenant_slug="fixture",
        jwt_token="fixture-token", session_id="fixture-relative-context",
    )
    body = response.body.decode()
    if context_case == "owner_unavailable":
        assert response.status_code == 200 and response.headers.get("retry-after") == "1"
        assert "temporarily unavailable" in body and "Internal source failure" not in body
        assert "Fault" in body and "<Value" not in body
    elif context_case == "owner_denied":
        assert response.status_code == 403 and "Fault" in body and "<Value" not in body
    elif context_case in ("capped", "version_race", "epoch_race", "owner_error", "cell_cap"):
        assert "Fault" in body and "relative" in body.casefold(), body
    else:
        assert "Fault" not in body, body
        returned = [float(value) for value in re.findall(r"<Value[^>]*>([^<]*)</Value>", body)]
        expected = {"dense": [10, 10, 10], "equal_sparse": [10, 30], "missing_value": [10, -10, 30], "zero": [0, 0],
                    "null_identity": [10, 10, 20]}
        assert returned == expected[context_case], body
    assert len(calls) == (0 if context_case in ("zero", "cell_cap") else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("statement, empty_axes", [
    (
        "SELECT {} ON COLUMNS, {[Measures].[Amt]} ON ROWS FROM [m]",
        {"Axis0"},
    ),
    (
        "SELECT {[Measures].[Amt]} ON COLUMNS, {} ON ROWS FROM [m]",
        {"Axis1"},
    ),
    ("SELECT {} ON COLUMNS, {} ON ROWS FROM [m]", {"Axis0", "Axis1"}),
    (
        "SELECT Head({[Product].[Product].&[P1]}, 0) ON COLUMNS, "
        "{[Measures].[Amt]} ON ROWS FROM [m]",
        {"Axis0"},
    ),
    (
        "SELECT {[Measures].[Amt]} ON COLUMNS, "
        "Head({[Product].[Product].&[P1]}, 0) ON ROWS FROM [m]",
        {"Axis1"},
    ),
])
async def test_execute_preserves_explicit_empty_axes(statement, empty_axes, monkeypatch):
    """Bug-10760: empty axes return no positions or cells through Execute."""
    import xml.etree.ElementTree as ET
    from xml.sax.saxutils import escape

    from src.dax import xmla_server

    async def fri(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fmm(model_id, tenant_slug, jwt_token, **kw):
        return [{"id": "m1", "name": "Amt", "default_agg": "sum"}]

    async def fmd(model_id, tenant_slug, jwt_token, **kw):
        return [{"id": "d1", "name": "Product"}]

    async def fnone(*a, **kw):
        return []

    async def feq(sql, model_id, tenant_slug, jwt_token, protocol="dax", **_kw):
        return {"columns": ["Amt"], "rows": [{"Amt": 42}]}

    for name, fn in {
        "_resolve_model_id": fri,
        "get_model_measures": fmm,
        "get_model_dimensions": fmd,
        "get_model_hierarchies": fnone,
        "get_model_named_sets": fnone,
        "execute_query": feq,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)

    root = ET.fromstring(_envelope(escape(statement)))
    response = await xmla_server._handle_execute(
        xmla_server._find_method(root), tenant_slug="demo", jwt_token="tok",
        session_id="sid-bug-10760-empty-axes",
    )
    body = response.body.decode("utf-8") if isinstance(response.body, bytes) else str(response.body)
    assert "Fault" not in body, body

    result = ET.fromstring(body)
    ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    axis_info = {
        axis.get("name")
        for axis in result.iter(ns + "AxisInfo")
    }
    axes = {
        axis.get("name"): axis
        for axis in result.iter(ns + "Axis")
        if axis.get("name") in {"Axis0", "Axis1"}
    }
    assert {"Axis0", "Axis1"} <= axis_info
    assert {"Axis0", "Axis1"} <= axes.keys()
    for axis_name in empty_axes:
        assert list(axes[axis_name].iter(ns + "Tuple")) == []
        assert list(axes[axis_name].iter(ns + "Member")) == []
    for axis_name in {"Axis0", "Axis1"} - empty_axes:
        assert (
            list(axes[axis_name].iter(ns + "Tuple"))
            or list(axes[axis_name].iter(ns + "Member"))
        ), f"the requested nonempty {axis_name} measure set was discarded"
    assert list(result.iter(ns + "Cell")) == []


@pytest.mark.asyncio
async def test_handle_execute_renders_a_measures_calc_member_with_known_values(
    monkeypatch,
):
    """Known answer, not just a 200: with AVG("Amt") = 10 and 30 per product and
    a re-aggregated grand total of 20, ``% of Grand Total`` must render 0.5 and
    1.5 — and the detail SQL must not be narrowed by the WITH prelude."""
    from src.dax import xmla_server

    captured: list[str] = []

    async def fri(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fmm(model_id, tenant_slug, jwt_token, **kw):
        return list(_MEASURES)

    async def fmd(model_id, tenant_slug, jwt_token, **kw):
        return list(_DIMENSIONS)

    async def fmh(*a, **kw):
        return []

    async def fns(*a, **kw):
        return []

    async def feq(sql, model_id, tenant_slug, jwt_token, protocol="dax", **_kw):
        captured.append(sql)
        if 'GROUP BY "Product"' in sql:
            return {
                "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7, "truncated": False,
                "columns": ["Product", "Amt"],
                    "rows": [{"Product": "P1", "Amt": 10},
                             {"Product": "P2", "Amt": 30}]}
        # The non-additive grand-total denominator re-query.
        return {
            "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7, "truncated": False,
            "columns": ["Amt"], "rows": [{"Amt": 20}]}

    for name, fn in {
        "_resolve_model_id": fri, "get_model_measures": fmm,
        "get_model_dimensions": fmd, "get_model_hierarchies": fmh,
        "get_model_named_sets": fns, "execute_query": feq,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)

    root = ET.fromstring(_envelope(_PCT_PRELUDE_STMT))
    resp = await xmla_server._handle_execute(
        xmla_server._find_method(root), tenant_slug="demo", jwt_token="tok",
        session_id="sid-8751",
    )
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)

    assert "Fault" not in body, body
    assert captured, "no SQL was issued — the calc member refused the pivot"
    detail = [s for s in captured if "GROUP BY" in s.upper()]
    assert detail and "WHERE" not in detail[0].upper(), (
        f"detail SQL was narrowed by the WITH prelude: {detail}"
    )
    # The total was asked for on its own, without a partition or filter.
    assert 'SELECT "Amt" FROM "m" GROUP BY ()' in captured
    # Known answers: 10/20 and 30/20.
    assert "<Value" in body
    assert "0.5" in body, body
    assert "1.5" in body, body


def test_statement_body_is_not_fooled_by_a_nested_block_comment():
    """Bug-6612 established that SSAS MDX block comments NEST and that a
    non-nesting scanner leaks the tail. The first cut of ``_mdx_statement_body``
    used a plain ``find("*/")``, so a nested comment made it slice at a SELECT
    INSIDE the comment — fail-OPEN, not fail-safe: the axis then read as comment
    text and the Bug-8751 calc-member exclusion never fired. The scanner is now
    nesting-aware (``_mdx_visible_positions``); this pins that."""
    stmt = (
        "WITH /* outer /* inner */ SELECT junk ON COLUMNS */ "
        "MEMBER [Measures].[X] AS [Measures].[Amt] "
        "SELECT {[Measures].[X]} ON COLUMNS FROM [m]"
    )
    assert _mdx_axis_expr(stmt, 0) == "{[Measures].[X]}"
    assert set(_mdx_declared_calc_measures(stmt)) == {"X"}


# ---------------------------------------------------------------------------
# Bug-8751 consumer alignment: the flat-LAST_NON_EMPTY grain repair must see the
# SAME measure set _mdx_to_sql resolved, not the axis-only subset.
# ---------------------------------------------------------------------------

_LNE_MEASURES = [{"id": "m1", "name": "Headcount", "default_agg": "sum",
                  "semi_additive_behavior": "last_non_empty"}]
_LNE_DIMENSIONS = [
    {"id": "d1", "name": "Product"},
    {"id": "d2", "name": "Month", "data_type": "date", "dimension_type": "time",
     "is_time": True, "time_grain": "month"},
]
# Last non-empty month is 2026-02 -> P1 = 4, P2 = 6.
_LNE_FACTS = [("P1", "2026-01", 10), ("P1", "2026-02", 4),
              ("P2", "2026-01", 30), ("P2", "2026-02", 6)]


async def _run_lne(stmt, monkeypatch):
    from src.dax import xmla_server
    captured: list[str] = []

    async def fri(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fmm(*a, **k):
        return list(_LNE_MEASURES)

    async def fmd(*a, **k):
        return list(_LNE_DIMENSIONS)

    async def fnone(*a, **k):
        return []

    # Every governed answer names the deployment that executed it, so the
    # member-domain read behind empty-member restoration can be proved complete.
    executed = {"executed_deployed_version_id": "v1", "executed_deploy_epoch": 7, "truncated": False}

    async def feq(sql, model_id, tenant_slug, jwt_token, protocol="dax", **_kw):
        captured.append(sql)
        up = sql.upper()
        if "GROUP BY" in up and "MONTH" in up:
            return {"columns": ["Product", "Month", "Headcount"],
                    "rows": [{"Product": p, "Month": m, "Headcount": v}
                             for p, m, v in _LNE_FACTS], **executed}
        if "GROUP BY" in up and "HEADCOUNT" not in up:
            return {"columns": ["Product"],
                    "rows": [{"Product": "P1"}, {"Product": "P2"}], **executed}
        if "GROUP BY" in up:
            return {"columns": ["Product", "Headcount"],
                    "rows": [{"Product": "P1", "Headcount": 4},
                             {"Product": "P2", "Headcount": 6}], **executed}
        return {"columns": ["Headcount"], "rows": [{"Headcount": 10}], **executed}

    for name, fn in {
        "_resolve_model_id": fri, "get_model_measures": fmm,
        "get_model_dimensions": fmd, "get_model_hierarchies": fnone,
        "get_model_named_sets": fnone, "execute_query": feq,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)

    root = ET.fromstring(_envelope(stmt))
    resp = await xmla_server._handle_execute(
        xmla_server._find_method(root), tenant_slug="demo", jwt_token="tok",
        session_id="sid-lne",
    )
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
    return captured, body


@pytest.mark.asyncio
async def test_lne_base_measure_referenced_only_in_the_prelude_still_collapses_grain(
    monkeypatch,
):
    """Bug-8751 taught _mdx_to_sql to project a prelude-only base measure. That
    measure can be LAST_NON_EMPTY, which makes _mdx_to_sql append a HIDDEN time
    grain to the GROUP BY. _handle_execute's flat-LNE repair derives its measure
    set from the AXIS only, so it does not know to collapse that grain back out —
    the pivot then carries a phantom time dimension, one row per period, and
    renders NO cells at all (HTTP 200, no fault, no warning).

    Excel shape: 'Show Values As' on an inventory/headcount measure. The client
    puts only the calculated member on COLUMNS.

    Known answer: last-non-empty Headcount is 4 (P1) and 6 (P2), so Doubled must
    be 8 and 12 — the same values the control below already produces.
    """
    stmt = (
        "WITH MEMBER [Measures].[Doubled] AS '[Measures].[Headcount] * 2' "
        "SELECT {[Measures].[Doubled]} ON COLUMNS, "
        "{[Product].[Product].Members} ON ROWS FROM [m]"
    )
    captured, body = await _run_lne(stmt, monkeypatch)
    assert "Fault" not in body, body
    values = re.findall(r"<Value[^>]*>([^<]*)</Value>", body)
    assert values, (
        "the pivot rendered NO cells: the hidden LAST_NON_EMPTY time grain was "
        f"never collapsed back out. SQL issued: {captured}"
    )
    assert values == ["8.0", "12.0"], (
        f"expected the calc evaluated at the requested (Product) grain; got {values}"
    )


@pytest.mark.asyncio
async def test_lne_control_base_measure_on_the_axis_is_already_correct(monkeypatch):
    """Control: the ONLY difference from the test above is that the base measure
    is also on the axis, which is what lets the flat-LNE repair see it. Identical
    SQL is issued in both cases, so any divergence is the consumer gap."""
    stmt = (
        "WITH MEMBER [Measures].[Doubled] AS '[Measures].[Headcount] * 2' "
        "SELECT {[Measures].[Headcount],[Measures].[Doubled]} ON COLUMNS, "
        "{[Product].[Product].Members} ON ROWS FROM [m]"
    )
    captured, body = await _run_lne(stmt, monkeypatch)
    assert "Fault" not in body, body
    assert re.findall(r"<Value[^>]*>([^<]*)</Value>", body) == \
        ["4.0", "8.0", "6.0", "12.0"], body


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("region_first", [False, True])
async def test_cross_group_avg_reaches_execute_with_native_whole_population(monkeypatch, reverse, region_first):
    """Bug-10819: qualified same-caption groups retain native AVG at their intersection."""
    import sqlite3
    import sqlglot
    from sqlglot import exp
    from xml.sax.saxutils import escape
    from src.dax import xmla_server

    calls = []
    facts = [("A", "X", 10), ("A", "X", 20), ("A", "Y", 30), ("B", "X", 100), ("B", "Y", 300), ("B", "Y", None), ("C", "Z", 9000)]
    xmla_server._remember_model_slug("model-1", {"slug": "m"})
    async def resolve(*a, **kw): return "model-1", "project-1", {"id": "persona-1"}, None
    async def measures(*a, **kw): return [{"id": "m1", "name": "Amt", "default_agg": "avg"}]
    async def dimensions(*a, **kw): return [{"id": "d1", "name": "Region"}, {"id": "d2", "name": "Product"}]
    async def empty(*a, **kw): return []
    async def models(*a, **kw): return [{"id": "model-1", "slug": "m"}]
    async def members(*a, **kw): return {"members": []}
    async def execute(sql, model_id, tenant_slug, jwt_token, protocol="dax", **kw):
        assert jwt_token == "tok" and kw["persona_id"] == "persona-1"
        if kw.get("grouping_sets"):
            raise xmla_server.QueryRouterError("SQLite does not support grouping sets.", 422)
        calls.append(sql)
        # Only the expensive governed execution owner is isolated: it applies
        # the authored AVG over facts to the gateway's actual emitted query.
        tree = sqlglot.parse_one(sql, read="postgres")
        for column in list(tree.args["expressions"]):
            if isinstance(column, exp.Column) and column.name == "Amt":
                column.replace(exp.alias_(exp.Avg(this=column.copy()), "Amt"))
        group = tree.args.get("group")
        if group is not None and all(isinstance(item, exp.Tuple) and not item.expressions for item in group.expressions):
            tree.set("group", None)
        with sqlite3.connect(":memory:") as conn:
            conn.execute("CREATE TABLE m(Region TEXT, Product TEXT, Amt REAL)")
            conn.executemany("INSERT INTO m VALUES(?,?,?)", facts)
            cursor = conn.execute(tree.sql(dialect="sqlite"))
            columns = [item[0] for item in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        return {"columns": columns, "rows": rows, "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7, "truncated": False}
    for name, fn in {"_resolve_model_id": resolve, "get_model_measures": measures, "get_model_dimensions": dimensions,
                     "get_model_hierarchies": empty, "get_model_named_sets": empty, "get_model_parameters": empty,
                     "get_model_kpis": empty, "list_all_models_for_tenant": models, "get_dimension_members": members,
                     "execute_query": execute}.items():
        monkeypatch.setattr(xmla_server, name, fn)
    definitions = [
        f"MEMBER [Region].[Region].[Chosen] AS Aggregate({{[Region].[Region].&[A], [Region].[Region].&[B]}}), SOLVE_ORDER={0 if region_first else 1}",
        f"MEMBER [Product].[Product].[Chosen] AS Aggregate({{[Product].[Product].&[X], [Product].[Product].&[Y]}}), SOLVE_ORDER={1 if region_first else 0}",
        "MEMBER [Measures].[Chosen] AS [Measures].[Amt] * 2",
    ]
    statement = "WITH " + " ".join(reversed(definitions) if reverse else definitions) + " SELECT {[Measures].[Amt], [Measures].[Chosen]} ON 0, CrossJoin({[Region].[Region].Members, [Region].[Region].[Chosen]}, {[Product].[Product].Members, [Product].[Product].[Chosen]}) ON 1 FROM [m]"
    root = ET.fromstring(_envelope(escape(statement)))
    response = await xmla_server._handle_execute(xmla_server._find_method(root), tenant_slug="demo", jwt_token="tok", session_id="")
    body = response.body.decode()
    assert "Fault" not in body, body
    xml = ET.fromstring(body)
    row_axis = next(node for node in xml.iter() if node.tag.endswith("Axis") and node.attrib.get("name") == "Axis1")
    captions = [[node.text for node in item.iter() if node.tag.endswith("Caption")] for item in row_axis.iter() if item.tag.endswith("Tuple")]
    cells = {int(node.attrib["CellOrdinal"]): float(next(child for child in node if child.tag.endswith("Value")).text)
             for node in xml.iter() if node.tag.endswith("Cell")}
    cross = captions.index(["Chosen", "Chosen"])
    assert cells[cross * 2] == 92
    assert cells[cross * 2 + 1] == 184
    owner_queries = [sql for sql in calls if "GROUP BY ()" in sql]
    assert owner_queries and all("= 'Chosen'" not in sql for sql in owner_queries)
    assert any('"Region" IN' in sql and '"Product" IN' in sql for sql in owner_queries)


_GRP_MEASURES = [{"id": "m1", "name": "AvgAmt", "default_agg": "avg"}]
_GRP_DIMENSIONS = [{"id": "d1", "name": "Product"}]


@pytest.mark.asyncio
async def test_custom_group_requery_sees_a_prelude_only_input_measure(monkeypatch):
    """Bug-8751 consumer alignment, 4th consumer (deep-review R2 finding 1).

    Bug-12099: its re-query retains the group's full parsed member identity.

    ``_rq_queried`` (the ``queried_measures`` argument to
    ``plan_aggregate_requeried``) is still derived from ``_mdx_extract_measures``
    over the AXIS text, while the SQL projection now comes from
    ``_sql_measure_set``. A pivot that combines an Excel custom group
    (``Aggregate`` member) with a calculated measure whose NON-ADDITIVE input is
    referenced only from the WITH prelude therefore projects ``AvgAmt`` but plans
    NO re-query for it -- ``_eval_aggregate_set`` writes ``None`` into the group
    row and the group cell renders ``xsi:nil`` in Excel: a blank where a real
    number belongs, HTTP 200, no fault, no warning.

    Known answer: AVG over the P1+P2 group re-queries to 20, so Doubled = 40.
    """
    from src.dax import xmla_server

    captured: list[str] = []

    async def fri(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fmm(*a, **k):
        return list(_GRP_MEASURES)

    async def fmd(*a, **k):
        return list(_GRP_DIMENSIONS)

    async def fnone(*a, **k):
        return []

    async def feq(sql, model_id, tenant_slug, jwt_token, protocol="dax", **_kw):
        captured.append(sql)
        if "GROUP BY ()" in sql.upper():
            # The governed owner re-aggregates P1+P2 at the custom-group grain.
            return {
                "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7, "truncated": False,
                "columns": ["AvgAmt"], "rows": [{"AvgAmt": 20}]}
        if "GROUP BY" in sql.upper():
            return {
                "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7, "truncated": False,
                "columns": ["Product", "AvgAmt"],
                    "rows": [{"Product": "P1", "AvgAmt": 10},
                             {"Product": "P2", "AvgAmt": 30},
                             {"Product": "P3", "AvgAmt": 50}]}
        return {
            "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7, "truncated": False,
            "columns": ["AvgAmt"], "rows": [{"AvgAmt": 20}]}

    async def fmembers(*a, **k):
        # Real shape of the member payload; the Bug-6658 "show items with no
        # data" restore path reads ``.get("members")``.
        return {"members": [], "levels": []}

    for name, fn in {
        "_resolve_model_id": fri, "get_model_measures": fmm,
        "get_model_dimensions": fmd, "get_model_hierarchies": fnone,
        "get_model_named_sets": fnone, "execute_query": feq,
        "get_dimension_members": fmembers,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)

    stmt = (
        "WITH MEMBER [Product].[Product].[Grp] AS "
        "AGGREGATE({[Product].[Product].[P1], [Product].[Product].[P2]}) "
        "MEMBER [Measures].[Doubled] AS '[Measures].[AvgAmt] * 2' "
        "SELECT {[Measures].[Doubled]} ON COLUMNS, "
        "{[Product].[Product].Members} ON ROWS FROM [m]"
    )
    root = ET.fromstring(_envelope(stmt))
    resp = await xmla_server._handle_execute(
        xmla_server._find_method(root), tenant_slug="demo", jwt_token="tok",
        session_id="sid-grp",
    )
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
    assert "Fault" not in body, body
    assert "Grp" in re.findall(r"<Caption>([^<]*)</Caption>", body), body

    assert any("GROUP BY ()" in s.upper() for s in captured), (
        "no custom-group owner re-query was planned for the prelude-only AVG input "
        f"measure; SQL issued: {captured}"
    )
    values = re.findall(r"<Value[^>]*>([^<]*)</Value>", body)
    assert values == ["20.0", "60.0", "100.0", "40.0"], (
        "the custom-group cell rendered blank instead of its re-aggregated "
        f"value; got {values}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row_set", "expected_values", "expected_fault"),
    [
        (
            "{[Dimensions].[account_type].[Bundle]}",
            ["99.125"],
            False,
        ),
        (
            "{[Dimensions].[account_type].Members, "
            "[Dimensions].[account_type].[Bundle]}",
            ["12.5", "19.5", "30.5", "99.125"],
            False,
        ),
        (
            "{[Dimensions].[account_type].[Bundle], "
            "[Dimensions].[account_type].&[CREDIT]}",
            ["99.125", "19.5"],
            False,
        ),
        (
            "{[Dimensions].[account_type].[Bundle], "
            "[Dimensions].[account_type].Children}",
            None,
            True,
        ),
    ],
)
async def test_selected_custom_group_uses_declared_members_for_owner_value(
    monkeypatch, row_set, expected_values, expected_fault,
):
    """Bug-10746: selecting a synthetic group must not filter on its label."""
    from xml.sax.saxutils import escape
    from sqlglot import exp, parse_one

    from src.dax import xmla_server

    measures = [{"id": "avg-id", "name": "avg_base_amount", "default_agg": "avg"}]
    dimensions = [{"id": "account-type-id", "name": "account_type"}]
    calls: list[dict] = []

    async def fri(catalog, tenant_slug, jwt_token):
        return "model-1", "project-1", {"id": "persona-business"}, None

    async def fmm(*_args, **_kwargs):
        return list(measures)

    async def fmd(*_args, **_kwargs):
        return list(dimensions)

    async def fnone(*_args, **_kwargs):
        return []

    async def feq(sql, model_id, tenant_slug, jwt_token, protocol="dax", **kwargs):
        calls.append({
            "sql": sql, "model_id": model_id, "tenant_slug": tenant_slug,
            "jwt_token": jwt_token, **kwargs,
        })
        upper = sql.upper()
        if "GROUP BY ()" in upper:
            # The query-router/model owner computes the measure at the custom
            # group's requested grain, using the authored AVG semantics. Its
            # answer deliberately differs from the arithmetic mean of the two
            # detail values below, so a local AVG cannot satisfy this guard.
            return {
                "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7, "truncated": False,
                "columns": ["avg_base_amount"],
                    "rows": [{"avg_base_amount": 99.125}]}
        if "GROUP BY" in upper:
            if "'BUNDLE'" in upper:
                # Match the deployed failure: Bundle is a synthetic label, not a
                # physical account_type value.
                return {
                    "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7, "truncated": False,
                    "columns": ["account_type", "avg_base_amount"], "rows": []}
            return {
                "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7, "truncated": False,
                "columns": ["account_type", "avg_base_amount"],
                "rows": [
                    {"account_type": "CURRENT", "avg_base_amount": 12.5},
                    {"account_type": "CREDIT", "avg_base_amount": 19.5},
                    {"account_type": "SAVINGS", "avg_base_amount": 30.5},
                ],
            }
        return {
            "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7, "truncated": False,
            "columns": ["avg_base_amount"], "rows": []}

    async def fmodels(*_args, **_kwargs):
        # The statement names the model; the catalogue is its published identity.
        return [{"id": "model-1", "slug": "acme-demo__project1__modely"}]

    monkeypatch.setattr(xmla_server, "_SLUG_BY_MODEL_ID", {})
    for name, fn in {
        "_resolve_model_id": fri,
        "list_all_models_for_tenant": fmodels,
        "get_model_measures": fmm,
        "get_model_dimensions": fmd,
        "get_model_hierarchies": fnone,
        "get_model_named_sets": fnone,
        "execute_query": feq,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)

    stmt = (
        "WITH MEMBER [Dimensions].[account_type].[Bundle] AS "
        "Aggregate({[Dimensions].[account_type].&[CURRENT], "
        "[Dimensions].[account_type].&[CREDIT]}) "
        "SELECT {[Measures].[avg_base_amount]} ON COLUMNS, "
        f"{row_set} ON ROWS "
        "FROM [acme-demo__project1__modely]"
    )
    root = ET.fromstring(_envelope(escape(stmt)))
    response = await xmla_server._handle_execute(
        xmla_server._find_method(root), tenant_slug="demo", jwt_token="tok",
        session_id="sid-custom-group-selection",
    )
    body = response.body.decode("utf-8") if isinstance(response.body, bytes) else str(response.body)

    if expected_fault:
        assert "Fault" in body, body
        assert "cannot be combined with other explicit members" in body, body
        assert calls == [], f"unsupported member set reached query owner: {calls}"
        return

    assert "Fault" not in body, body
    values = re.findall(r"<Value[^>]*>([^<]*)</Value>", body)
    assert values == expected_values, body
    assert "Bundle" in re.findall(r"<Caption>([^<]*)</Caption>", body), body
    owner_calls = [call for call in calls if "GROUP BY ()" in call["sql"].upper()]
    assert len(owner_calls) == 1, f"expected one owner group query, got {calls}"
    owner_call = owner_calls[0]
    assert owner_call["model_id"] == "model-1"
    assert owner_call["tenant_slug"] == "demo"
    assert owner_call["jwt_token"] == "tok"
    assert owner_call.get("persona_id") == "persona-business"
    owner_sql = parse_one(owner_call["sql"], read="postgres")
    owner_where = owner_sql.args["where"].this
    owner_literals = {
        literal.this
        for literal in owner_where.find_all(exp.Literal)
        if literal.is_string
    }
    assert {"CURRENT", "CREDIT"} <= owner_literals
    assert "Bundle" not in owner_literals


def test_selected_composite_key_aggregate_refuses_before_translation():
    """Bug-10746: axis expansion must not flatten composite source keys.

    Bug-10846: a group of lower-level members is answered when its keys can be
    placed on a declared hierarchy's levels; here no hierarchy declares them, so
    the group is still refused before any query is built."""
    statement = (
        "WITH MEMBER [Month].[Month].[Bundle] AS "
        "Aggregate({[Month].[Month].&[2025]&[12], "
        "[Month].[Month].&[2026]&[1]}) "
        "SELECT {[Measures].[Amt]} ON COLUMNS, "
        "{[Month].[Month].[Bundle]} ON ROWS FROM [m]"
    )
    with pytest.raises(ValueError, match="cannot be resolved"):
        _mdx_to_sql(
            statement,
            [{"id": "amt-id", "name": "Amt", "default_agg": "sum"}],
            [{"id": "month-id", "name": "Month"},
             {"id": "year-id", "name": "Year"}],
            model_slug="m",
        )


@pytest.mark.parametrize("label,stmt", [
    ("unterminated bracket",
     "WITH MEMBER [Measures].[X AS 1 SELECT {[Measures].[X]} ON 0 FROM [m]"),
    ("unterminated string",
     "WITH MEMBER [Measures].[X] AS 'abc SELECT {[Measures].[X]} ON 0 FROM [m]"),
    ("unterminated block comment",
     "WITH /* oops MEMBER [Measures].[X] AS 1 SELECT {[Measures].[X]} ON 0 FROM [m]"),
    ("unbalanced open paren",
     "WITH MEMBER [Measures].[X] AS ([Measures].[A] SELECT {[Measures].[X]} ON 0 FROM [m]"),
])
def test_statement_body_fails_safe_on_a_malformed_statement(label, stmt):
    """``_mdx_visible_positions`` is the single lexer behind four helpers.

    Every unterminated construct swallows the rest of the text, so no top-level
    ``SELECT`` is found. That MUST degrade to "return the statement unchanged"
    (pre-Bug-8750 behaviour), never to a slice at a wrong offset -- a wrong slice
    hands the axis extractors a fragment and silently changes the pivot's
    filters.
    """
    from src.dax.xmla_server import _mdx_statement_body
    assert _mdx_statement_body(stmt) == stmt, label


@pytest.mark.parametrize("label,stmt,expected", [
    ("SELECT inside a member caption",
     "WITH MEMBER [Measures].[SELECT ON COLUMNS] AS 1 "
     "SELECT {[Measures].[X]} ON 0 FROM [m]", "{[Measures].[X]}"),
    ("SELECT inside a double-quoted literal",
     'WITH MEMBER [Measures].[X] AS "a, SELECT b ON COLUMNS" '
     'SELECT {[Measures].[X]} ON 0 FROM [m]', "{[Measures].[X]}"),
    ("SELECT inside a // line comment",
     "WITH // SELECT junk ON COLUMNS\n MEMBER [Measures].[X] AS 1 "
     "SELECT {[Measures].[X]} ON 0 FROM [m]", "{[Measures].[X]}"),
    ("SELECT inside a -- line comment",
     "WITH -- SELECT junk ON COLUMNS\n MEMBER [Measures].[X] AS 1 "
     "SELECT {[Measures].[X]} ON 0 FROM [m]", "{[Measures].[X]}"),
    ("]]-escaped caption",
     "WITH MEMBER [Measures].[A]]B] AS [Measures].[Amt] "
     "SELECT {[Measures].[A]]B]} ON 0 FROM [m]", "{[Measures].[A]]B]}"),
    ("lowercase keywords",
     "with member [Measures].[X] as [Measures].[A] "
     "select {[Measures].[X]} on 0 from [m]", "{[Measures].[X]}"),
])
def test_statement_body_never_slices_at_a_non_syntax_select(label, stmt, expected):
    assert _mdx_axis_expr(stmt, 0) == expected, label


def test_declared_calc_measures_survive_a_prelude_comment_and_escape():
    assert set(_mdx_declared_calc_measures(
        "WITH -- MEMBER [Measures].[Fake] AS 1\n"
        " MEMBER [Measures].[A]]B] AS [Measures].[Amt] "
        "SELECT {[Measures].[A]]B]} ON 0 FROM [m]"
    )) == {"A]B"}


@pytest.mark.asyncio
async def test_consts_only_shortcircuit_ignores_a_declared_calc_member(monkeypatch):
    """Bug-8751 consumer alignment, 5th consumer (deep-review R2 finding 6).

    The Bug-8288 consts-only short-circuit answers a statement that references
    ONLY KPI goal/status constant members from a single synthetic cell, with no
    SQL at all. It decided "is any REAL measure referenced?" from the raw axis
    extraction, which counts a WITH-declared calc member as a real measure — so a
    statement whose only other member is calculated fell through to
    ``_mdx_to_sql``, whose empty measure set then expands to EVERY model measure
    (a needless full scan, and a spurious "LAST_NON_EMPTY requires a DATE/TIME
    grain" fault on a model carrying an LNE measure).
    """
    from src.dax import xmla_server

    captured: list[str] = []
    goal_kpi = {
        "id": "k-nr", "name": "Net Revenue", "display_name": "Net Revenue",
        "expression": 'measure("fee_amount")', "value_measure_id": None,
        "target_type": "static", "target_value": 188914000.0,
        "status_expression": "", "parent_kpi_id": None,
    }

    async def fri(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fmm(*a, **k):
        return [{"id": "m-fee", "name": "fee_amount", "default_agg": "sum",
                 "is_hidden": False}]

    async def fmd(*a, **k):
        return [{"id": "d1", "name": "Region"}]

    async def fnone(*a, **k):
        return []

    async def fkpis(*a, **k):
        return [dict(goal_kpi)]

    async def feq(sql, model_id, tenant_slug, jwt_token, protocol="dax", **_kw):
        captured.append(sql)
        return {"columns": [], "rows": []}

    for name, fn in {
        "_resolve_model_id": fri, "get_model_measures": fmm,
        "get_model_dimensions": fmd, "get_model_hierarchies": fnone,
        "get_model_named_sets": fnone, "get_model_kpis": fkpis,
        "execute_query": feq,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)

    stmt = (
        "WITH MEMBER [Measures].[Gap] AS "
        "'[Measures].[__tessallite_kpi__k-nr_goal] - 1' "
        "SELECT {[Measures].[__tessallite_kpi__k-nr_goal], [Measures].[Gap]} ON COLUMNS "
        "FROM [m]"
    )
    root = ET.fromstring(_envelope(stmt))
    resp = await xmla_server._handle_execute(
        xmla_server._find_method(root), tenant_slug="demo", jwt_token="tok",
        session_id="sid-consts",
    )
    body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
    assert "Fault" not in body, body
    assert captured == [], (
        "the consts-only short-circuit did not fire; the gateway issued SQL for a "
        f"statement that needs no facts: {captured}"
    )
    assert "188914000" in body, body


def test_unbracketed_input_measure_reference_is_still_projected():
    """R3 finding 1. ``_WITH_MEMBER_MEASURE_DECL_RE`` accepts BOTH the bracketed
    and the unbracketed ``[Measures].Name`` declaration form, but the reference
    extractor ``_sql_measure_set`` uses is bracket-only. So a member declared
    with brackets whose INPUT is referenced bare is recognised as a calc member
    (correctly dropped from SQL) and then its input is never added back: the
    detail SQL projects NO measure at all, and the pivot renders every product
    row with a blank cell -- HTTP 200, no fault. Before this lane the same
    statement failed LOUD ("Measure not available to this persona: Doubled"),
    so this is a silent-blank regression, not a pre-existing gap.
    """
    stmt = (
        "WITH MEMBER [Measures].[Doubled] AS [Measures].Amt * 2 "
        "SELECT {[Measures].[Doubled]} ON COLUMNS, "
        "{[Product].[Product].Members} ON ROWS FROM [m]"
    )
    from src.dax.xmla_server import _sql_measure_set
    assert _sql_measure_set(
        stmt, "{[Measures].[Doubled]} {[Product].[Product].Members} "
    ) == ["Amt"]

    sql, _ = _mdx_to_sql(
        stmt,
        [{"id": "m1", "name": "Amt", "default_agg": "sum"}],
        [{"id": "d1", "name": "Product"}],
        model_slug="m",
    )
    assert 'SUM("Amt") AS "Amt"' in sql, (
        "the calc member's input measure was not projected; the pivot will "
        f"render blank cells with a 200: {sql}"
    )


def test_unbracketed_measure_on_the_axis_is_still_projected():
    """Same asymmetry reached from the other side: the calc member itself is
    placed on the axis in the bare form, so ``used`` is empty and no input is
    followed. Widening only the prelude scan leaves this leg open."""
    stmt = (
        "WITH MEMBER [Measures].[Doubled] AS [Measures].[Amt] * 2 "
        "SELECT {[Measures].Doubled} ON COLUMNS, "
        "{[Product].[Product].Members} ON ROWS FROM [m]"
    )
    sql, _ = _mdx_to_sql(
        stmt,
        [{"id": "m1", "name": "Amt", "default_agg": "sum"}],
        [{"id": "d1", "name": "Product"}],
        model_slug="m",
    )
    assert 'SUM("Amt") AS "Amt"' in sql, sql


def test_large_statements_are_not_pinned_in_the_offset_cache():
    """R3 finding 4. ``_XMLA_MAX_REQUEST_BYTES`` defaults to 10 MB and the memo
    holds the only strong reference to each key for the process lifetime, so a
    count-bounded (maxsize=32) cache is byte-UNBOUNDED: ~320 MB worst case, and
    _handle_execute stores two keys per query (dax_statement and cleaned). Small
    statements must still be memoised; large ones must bypass."""
    from src.dax.xmla_server import (
        _mdx_statement_body, _mdx_statement_body_offset_cached,
    )

    small = "WITH MEMBER [Measures].[X] AS 1 SELECT {[Measures].[X]} ON 0 FROM [m]"
    _mdx_statement_body_offset_cached.cache_clear()
    _mdx_statement_body(small)
    _mdx_statement_body(small)
    assert _mdx_statement_body_offset_cached.cache_info().hits >= 1

    big = ("/* " + "x" * 2_000_000 + " */ "
           "WITH MEMBER [Measures].[X] AS 1 SELECT {[Measures].[X]} ON 0 FROM [m]")
    before = _mdx_statement_body_offset_cached.cache_info().currsize
    assert _mdx_statement_body(big).lstrip().upper().startswith("SELECT")
    assert _mdx_statement_body_offset_cached.cache_info().currsize == before, (
        "a multi-megabyte statement was pinned in the offset cache"
    )

    from src.dax.ts_mdx_parser import _MAX_CACHED_MDX_STATEMENT_BYTES

    utf8_big = (
        f"/* {'é' * (_MAX_CACHED_MDX_STATEMENT_BYTES // 2 + 64)} */ "
        "WITH MEMBER [Measures].[X] AS 1 SELECT {[Measures].[X]} ON 0 FROM [m]"
    )
    assert len(utf8_big) <= _MAX_CACHED_MDX_STATEMENT_BYTES
    assert len(utf8_big.encode("utf-8")) > _MAX_CACHED_MDX_STATEMENT_BYTES
    assert _mdx_statement_body(utf8_big).lstrip().upper().startswith("SELECT")
    assert _mdx_statement_body_offset_cached.cache_info().currsize == before


@pytest.mark.asyncio
async def test_repeated_large_xmla_execute_statements_bound_retained_parser_memory(
    monkeypatch,
):
    """Repeated distinct large XMLA Execute statements with named-set inlining keep parser memory bounded."""
    import gc
    import tracemalloc

    from src.dax import ts_mdx_parser, xmla_server

    async def fri(catalog, tenant_slug, jwt_token):
        xmla_server._remember_model_slug("model-1", {"slug": "m"})
        return "model-1", "project-1", None, None

    async def fmm(model_id, tenant_slug, jwt_token, **kw):
        return list(_MEASURES)

    async def fmd(model_id, tenant_slug, jwt_token, **kw):
        return list(_DIMENSIONS)

    async def fmh(*a, **kw):
        return []

    async def fns(*a, **kw):
        return [{
            "name": "Top Products",
            "expression": "{[Product].[Product].Members}",
            "certification_status": "certified",
        }]

    async def feq(sql, model_id, tenant_slug, jwt_token, protocol="dax", **_kw):
        assert "GROUP BY" in sql.upper()
        return {
            "executed_deployed_version_id": "v1",
            "executed_deploy_epoch": 7,
            "truncated": False,
            "columns": ["Product", "Amt"],
            "rows": [
                {"Product": "P1", "Amt": 10},
                {"Product": "P2", "Amt": 30},
            ],
        }

    async def flm(*a, **kw):
        return [{"id": "model-1", "slug": "m", "project_id": "project-1"}]

    for name, fn in {
        "_resolve_model_id": fri,
        "list_all_models_for_tenant": flm,
        "get_model_measures": fmm,
        "get_model_dimensions": fmd,
        "get_model_hierarchies": fmh,
        "get_model_named_sets": fns,
        "execute_query": feq,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)

    async def run_execute(statement: str) -> None:
        root = ET.fromstring(_envelope(statement))
        resp = await xmla_server._handle_execute(
            xmla_server._find_method(root),
            tenant_slug="demo",
            jwt_token="tok",
            session_id="",
        )
        body = resp.body.decode("utf-8")
        assert resp.status_code == 200
        assert "Fault" not in body, body
        values = [
            float(el.text)
            for el in ET.fromstring(body).iter()
            if el.tag.endswith("}Value") and el.text is not None
        ]
        assert values == [10.0, 30.0], body

    base_stmt = "SELECT {[Measures].[Amt]} ON COLUMNS, NON EMPTY [Top Products] ON ROWS FROM [m]"
    await run_execute(base_stmt)

    refs_size_before = ts_mdx_parser._cached_statement_references.cache_info().currsize
    offset_size_before = xmla_server._mdx_statement_body_offset_cached.cache_info().currsize

    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for idx in range(24):
            large_stmt = f"/* {idx} {'é' * 16_384} */ {base_stmt}"
            await run_execute(large_stmt)
        del large_stmt
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - before
        assert retained < 256 * 1024, f"XMLA Execute retained {retained:,} bytes across large requests"
    finally:
        tracemalloc.stop()

    assert ts_mdx_parser._cached_statement_references.cache_info().currsize == refs_size_before
    assert xmla_server._mdx_statement_body_offset_cached.cache_info().currsize == offset_size_before


_R4_MEAS = [{"id": "m1", "name": "Amt", "default_agg": "sum"}]
_R4_DIMS = [{"id": "d1", "name": "Product"}]
_R4_ROWS = "{[Product].[Product].Members} ON ROWS FROM [m]"


@pytest.mark.parametrize("label,stmt,expect_amt", [
    ("bare .MEMBERS on the axis",
     f"SELECT [Measures].MEMBERS ON COLUMNS, {_R4_ROWS}", False),
    ("AddCalculatedMembers([Measures].AllMembers)",
     f"SELECT AddCalculatedMembers([Measures].AllMembers) ON COLUMNS, {_R4_ROWS}", False),
    ("a Measures function inside a used calc member",
     "WITH MEMBER [Measures].[D] AS [Measures].[Amt] / [Measures].Count "
     f"SELECT {{[Measures].[D]}} ON COLUMNS, {_R4_ROWS}", True),
    ("CurrentMember inside a used calc member",
     "WITH MEMBER [Measures].[D] AS "
     "IIF([Measures].CurrentMember IS [Measures].[Amt], [Measures].[Amt], 0) "
     f"SELECT {{[Measures].[D]}} ON COLUMNS, {_R4_ROWS}", True),
])
def test_measures_namespace_functions_are_not_mistaken_for_measures(
    label, stmt, expect_amt,
):
    r"""R4 finding 1. ``_MEASURE_REF_ANY_FORM_RE``'s bare alternative
    ``[A-Za-z_]\w*`` has no positional anchor, so it matches ANY identifier
    after ``[Measures].`` -- including the MDX member/set functions and
    properties that legally appear there. The token lands in the SQL measure
    set, misses ``measure_canonical``, and ``_mdx_to_sql`` refuses the whole
    statement with a FALSE persona message naming a member that does not exist.

    The first two shapes returned HTTP 200 before this lane (verified by
    executing them at 490a0266), so they are a lane-introduced regression. The
    last two leave Bug-8751's headline shape still refused whenever a calc
    member's expression touches a Measures-namespace function -- now under a
    more confusing name than before.

    ``_WITH_MEMBER_MEASURE_DECL_RE`` is safe from this because it is anchored
    after the ``MEMBER`` keyword, where an identifier IS a name by grammar. The
    reference regex must earn that guarantee some other way.
    """
    try:
        sql, _ = _mdx_to_sql(stmt, _R4_MEAS, _R4_DIMS, model_slug="m")
    except ValueError as exc:
        raise AssertionError(
            f"{label}: an MDX function/property on the Measures namespace was "
            f"collected as a measure name, so a legal statement is refused with "
            f"a false persona fault -> {exc}"
        ) from None
    if expect_amt:
        assert 'SUM("Amt") AS "Amt"' in sql, (label, sql)


def test_a_bracketed_unknown_measure_still_fails_loud():
    """Anti-overcorrection guard for the R4 fix: only the BARE alternative may
    be narrowed. A real measure can legitimately be named ``Count``, and the
    explicit bracketed spelling must reach the model service (Bug-11708)
    rather than being silently dropped from the projection."""
    stmt = f"SELECT {{[Measures].[Count]}} ON COLUMNS, {_R4_ROWS}"
    sql, _ = _mdx_to_sql(stmt, _R4_MEAS, _R4_DIMS, model_slug="m")
    assert '"Count"' in sql.split(" FROM ")[0]


# ---------------------------------------------------------------------------
# Bug-8770 -- response-axis extractor (_get_axis_expr / _axis_dim_split) must
#             also normalise past the WITH prelude
# ---------------------------------------------------------------------------

from src.dax.mdx_execute import _get_axis_expr, _axis_dim_split


def test_response_axis_expr_is_not_anchored_on_a_select_inside_the_with_prelude():
    """Bug-8770. ``_get_axis_expr`` extracted axes from the raw statement, so a
    ``SELECT`` token inside a bracketed member caption or a string literal was
    treated as the statement's own SELECT, and the captured axis carried
    WITH-prelude text. This is the response-axis sibling of the SQL-side
    Bug-8750 fix.

    NOTE: the ROWS expression carries a leading comma (the separator between the
    two axis clauses in the SELECT body) -- this is a pre-existing behavior of
    ``_get_axis_expr``'s ``re.finditer`` capture and does not affect downstream
    consumers (``_axis_dim_split`` uses substring matching). We assert that the
    axis CONTENT is correct and contains no prelude pollution.
    """
    # Shape (a) from the registry: member NAME contains "SELECT"
    stmt_a = (
        "WITH MEMBER [Measures].[SELECT Product] AS [Measures].[Amount]*2 "
        "SELECT {[Measures].[Amount]} ON COLUMNS, "
        "{[Product].[Product].MEMBERS} ON ROWS FROM [Cube]"
    )
    col_a = _get_axis_expr(stmt_a, "COLUMNS")
    row_a = _get_axis_expr(stmt_a, "ROWS")
    assert col_a == "{[Measures].[Amount]}"
    assert "{[Product].[Product].MEMBERS}" in row_a
    # The prelude text must NOT leak into either axis.
    assert "SELECT Product" not in col_a
    assert "SELECT Product" not in row_a

    # Shape (b) from the registry: string literal contains "SELECT ... FROM ["
    stmt_b = (
        'WITH MEMBER [Measures].[X] AS "SELECT {[Measures].[Amount]} FROM [Cube]" '
        "SELECT {[Measures].[Amount]} ON COLUMNS, "
        "{[Product].[Product].MEMBERS} ON ROWS FROM [Cube]"
    )
    col_b = _get_axis_expr(stmt_b, "COLUMNS")
    row_b = _get_axis_expr(stmt_b, "ROWS")
    assert col_b == "{[Measures].[Amount]}"
    assert "{[Product].[Product].MEMBERS}" in row_b
    # Without the fix, the literal's SELECT anchors first and both axes are
    # empty or carry literal content.
    assert row_b != ""
    assert col_b != ""


def test_response_axis_dim_split_survives_a_with_prelude():
    """Bug-8770. ``_axis_dim_split`` feeds ``_get_axis_expr``, so the same
    WITH-prelude corruption reaches the ``row_axis_dims`` / ``col_axis_dims``
    split used by % of Row/Column Total. After the fix, dimensions must be
    attributed to the correct axis even when a prelude carries SELECT-like
    tokens."""
    stmt = (
        "WITH MEMBER [Measures].[PctGT] AS "
        "'[Measures].[Amt] / ([Measures].[Amt], [Product].[Product].[All])' "
        "SELECT {[Measures].[Amt], [Measures].[PctGT]} ON COLUMNS, "
        "{[Product].[Product].Members} ON ROWS FROM [m]"
    )
    row_dims, col_dims = _axis_dim_split(stmt, ["Product"])
    assert row_dims == ["Product"], f"Product should be on ROWS; got row={row_dims}"
    assert col_dims == [], f"no dimension on COLUMNS; got col={col_dims}"


def test_response_axis_dim_split_with_select_in_member_caption():
    """Bug-8770, reproducer (a): a member named ``SELECT Product`` must not
    pollute the dim split."""
    stmt = (
        "WITH MEMBER [Measures].[SELECT Product] AS [Measures].[Amt]*2 "
        "SELECT {[Measures].[Amt]} ON COLUMNS, "
        "{[Product].[Product].Members} ON ROWS FROM [m]"
    )
    row_dims, col_dims = _axis_dim_split(stmt, ["Product"])
    assert row_dims == ["Product"]
    assert col_dims == []


def test_response_axis_expr_comma_in_prelude_does_not_corrupt_axis0():
    """Bug-8770, same family as Bug-8750: a comma inside the WITH prelude
    (from an AGGREGATE member list) was the original trigger for Bug-8750 on
    the SQL side. Verify the response-axis extractor is also immune."""
    stmt = (
        "WITH MEMBER [Product].[Product].[Grp] AS "
        "AGGREGATE({[Product].[Product].&[P1], [Product].[Product].&[P2]})\n"
        "SELECT {[Measures].[Amt]} ON COLUMNS, "
        "{[Product].[Product].Members} ON ROWS FROM [m]"
    )
    col = _get_axis_expr(stmt, "COLUMNS")
    row = _get_axis_expr(stmt, "ROWS")
    assert col == "{[Measures].[Amt]}"
    assert "{[Product].[Product].Members}" in row
    # The prelude AGGREGATE member list must NOT leak into the axis.
    assert "AGGREGATE" not in col
    assert "AGGREGATE" not in row
    row_dims, col_dims = _axis_dim_split(stmt, ["Product"])
    assert row_dims == ["Product"]
    assert col_dims == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,pivot_shape", [("index", "flat"), ("index", "hierarchy"), ("index", "blank"), ("index", "subcube"), ("running", "flat"), ("rank", "flat")])
@pytest.mark.parametrize("context_case", ["complete", "capped", "version_race"])
async def test_context_calculations_reach_execute_with_declared_peer_values(monkeypatch,kind,context_case,pivot_shape):
    """Bug-10830/10832/10820: actual admission, context queries and cells agree."""
    import sqlite3
    from xml.sax.saxutils import escape
    from src.dax import xmla_server
    calls = []
    xmla_server._remember_model_slug("model-1", {"slug": "m"})
    async def resolve(*a,**kw): return "model-1", "project-1", {"id":"persona-1"}, None
    async def measures(*a,**kw): return [{"id":"m1","name":"Amt","default_agg":"sum"}]
    async def dimensions(*a,**kw): return [{"id":"d1","name":"Product","source_column_id":"product-key"},{"id":"d2","name":"Region"}]
    async def hierarchies(*a,**kw):
        return [{"id":"catalog","name":"Catalog","levels":[{"ordinal":0,"name":"Product","key_attribute":{"id":"product-key","source":"physical_column"}}]}] if pivot_shape=="hierarchy" and kind=="index" else []
    async def empty(*a,**kw): return []
    async def models(*a,**kw): return [{"id":"model-1","slug":"m"}]
    async def freshness(*a,**kw): return None
    # A running total orders its members by the governed member sequence.
    async def members(model_id, dimension, *a, **kw):
        assert dimension in {"Product", "Region"}
        # Member discovery is global to the model, including for a subcube.
        # Returning Product keys for Region fabricated empty INDEX cells.
        values = (["A", "B"] if dimension == "Product" else
                  ["East", None if pivot_shape == "blank" else "West"])
        return {"members": [{"value": value} for value in values], "complete": True,
                "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7}
    # The context read under test: the INDEX peer aggregate (no Product
    # predicate) or the dimension-only Level.Members domain. Only that read is
    # capped or answered by another deployment; member reads stay complete.
    context_at = []
    def is_context(sql):
        if kind=="index":
            return "SUM(" in sql and '"Product" =' not in sql and '"Product" IN' not in sql
        return "SUM(" not in sql and "LIMIT" in sql.upper()
    async def execute(sql,model_id,tenant_slug,jwt_token,protocol="dax",**kw):
        assert jwt_token=="tok" and kw["persona_id"]=="persona-1"
        calls.append(sql)
        is_peer=not context_at and is_context(sql)
        if is_peer:
            context_at.append(len(calls)-1)
        with sqlite3.connect(":memory:") as conn:
            conn.execute("CREATE TABLE m(Product TEXT,Region TEXT,Amt REAL)")
            conn.executemany("INSERT INTO m VALUES(?,?,?)",[("A","East",10),("B","East",30),("A",None if pivot_shape=="blank" else "West",100),("B",None if pivot_shape=="blank" else "West",300)])
            result=conn.execute(sql)
            columns=[item[0] for item in result.description]
            rows=[dict(zip(columns,row)) for row in result.fetchall()]
        return {"columns":columns,"rows":rows,"executed_deployed_version_id":"v2" if is_peer and context_case=="version_race" else "v1","executed_deploy_epoch":7,"truncated":is_peer and context_case=="capped"}
    for name,fn in {"_resolve_model_id":resolve,"get_model_measures":measures,"get_model_dimensions":dimensions,"get_model_hierarchies":hierarchies,"get_model_named_sets":empty,"get_model_parameters":empty,"get_model_kpis":empty,"list_all_models_for_tenant":models,"_cube_last_data_update":freshness,"get_dimension_members":members,"execute_query":execute}.items():
        monkeypatch.setattr(xmla_server,name,fn)
    if kind=="index":
        expression="[Measures].[Amt] / Avg(Descendants([Product].[Product].[All],[Product].[Product].[Product]),[Measures].[Amt]) * 100"
        axis="CrossJoin({[Product].[Product].&[A]},[Region].[Region].Members)"
        if pivot_shape=="hierarchy":
            expression="[Measures].[Amt] / Avg(Descendants([Catalog].[Catalog].[(All)],[Catalog].[Catalog].[Product]),[Measures].[Amt]) * 100"
            axis="CrossJoin({[Catalog].[Catalog].[Product].&[A]},[Region].[Region].Members)"
    elif kind=="running":
        expression="Sum(Head([Product].[Product].CurrentMember.Level.Members,Rank([Product].[Product].CurrentMember,[Product].[Product].CurrentMember.Level.Members)),[Measures].[Amt])"
        axis="[Product].[Product].Members"
    else:
        expression="Rank([Product].[Product].CurrentMember,[Product].[Product].Members)"
        axis="[Product].[Product].Members"
    cube="(SELECT {[Region].[Region].&[East]} ON 0 FROM [m])" if pivot_shape=="subcube" and kind=="index" else "[m]"
    statement=f"WITH MEMBER [Measures].[Result] AS {expression} SELECT {{[Measures].[Result]}} ON 0,{axis} ON 1 FROM {cube}"
    root=ET.fromstring(_envelope(escape(statement)))
    response=await xmla_server._handle_execute(xmla_server._find_method(root),tenant_slug="demo",jwt_token="tok",session_id="")
    body=response.body.decode()
    if context_case!="complete":
        assert "Fault" in body and ("Index" if kind=="index" else "peer set") in body,body
        # The incomplete or raced context read itself refuses the statement.
        assert context_at==[len(calls)-1],calls
        return
    assert "Fault" not in body,body
    cells={int(node.attrib["CellOrdinal"]):float(next(child for child in node if child.tag.endswith("Value")).text) for node in ET.fromstring(body).iter() if node.tag.endswith("Cell")}
    expected={"index":[50] if pivot_shape=="subcube" else [50,50],"running":[110,440],"rank":[1,2]}[kind]
    assert [cells[index] for index in sorted(cells)]==expected
    # Flat Rank/running totals read the dimension-only domain as well: a
    # complete fact aggregate does not establish Level.Members membership.
    assert context_at,calls
    peer=calls[context_at[0]]
    # The cells' fact query, plus the peer aggregate for INDEX; every other
    # read is a member domain (empty-member restoration, subcube members).
    facts=[index for index,sql in enumerate(calls) if "SUM(" in sql]
    assert len(facts)=={"index":2,"running":1,"rank":0}[kind],calls
    if kind!="index":
        assert 'SELECT "Product" FROM' in peer and 'SUM(' not in peer
    if kind=="index":
        main=calls[next(index for index in facts if index!=context_at[0])]
        assert "WHERE" in main.upper()
        if pivot_shape=="subcube":
            assert '"Region" = \'East\'' in peer and '"Product" IN' not in peer
        else:
            assert "WHERE" not in peer.upper()


@pytest.mark.asyncio
async def test_difference_from_previous_runs_at_the_displayed_level_of_a_date_hierarchy(monkeypatch):
    """Bug-10863: the pivot shows the years of a Year, Month hierarchy. The
    previous member is the previous year, taken from the year member sequence."""
    import sqlite3
    from xml.sax.saxutils import escape
    from src.dax import xmla_server

    asked_members = []
    xmla_server._remember_model_slug("model-1", {"slug": "m"})
    async def resolve(*a, **kw): return "model-1", "project-1", {"id": "persona-1"}, None
    async def measures(*a, **kw): return [{"id": "m1", "name": "Amt", "default_agg": "sum"}]
    async def dimensions(*a, **kw):
        return [
            {"id": "d1", "name": "Year", "source_column_id": "year-key"},
            {"id": "d2", "name": "Month", "source_column_id": "month-key"},
        ]
    async def hierarchies(*a, **kw):
        return [{"id": "cal", "name": "Calendar", "levels": [
            {"ordinal": 0, "name": "Year", "key_attribute": {"id": "year-key", "source": "physical_column"}},
            {"ordinal": 1, "name": "Month", "key_attribute": {"id": "month-key", "source": "physical_column"}},
        ]}]
    async def empty(*a, **kw): return []
    async def models(*a, **kw): return [{"id": "model-1", "slug": "m"}]
    async def freshness(*a, **kw): return None
    async def members(model_id, dimension, *a, **kw):
        asked_members.append(dimension)
        return {"members": [{"value": "2023"}, {"value": "2024"}], "complete": True,
                "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7}
    async def execute(sql, model_id, tenant_slug, jwt_token, protocol="dax", **kw):
        with sqlite3.connect(":memory:") as conn:
            conn.execute("CREATE TABLE m(Year TEXT, Month TEXT, Amt REAL)")
            conn.executemany("INSERT INTO m VALUES(?,?,?)", [
                ("2023", "1", 60), ("2023", "2", 40), ("2024", "1", 150),
            ])
            result = conn.execute(sql)
            columns = [item[0] for item in result.description]
            rows = [dict(zip(columns, row)) for row in result.fetchall()]
        return {"columns": columns, "rows": rows, "executed_deployed_version_id": "v1",
                "executed_deploy_epoch": 7, "truncated": False}
    for name, fn in {
        "_resolve_model_id": resolve, "get_model_measures": measures,
        "get_model_dimensions": dimensions, "get_model_hierarchies": hierarchies,
        "get_model_named_sets": empty, "get_model_parameters": empty,
        "get_model_kpis": empty, "list_all_models_for_tenant": models,
        "_cube_last_data_update": freshness, "get_dimension_members": members,
        "execute_query": execute,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)
    statement = (
        "WITH MEMBER [Measures].[Diff] AS [Measures].[Amt] - "
        "([Measures].[Amt], [Calendar].[Calendar].CurrentMember.PrevMember) "
        "SELECT {[Measures].[Diff]} ON 0, [Calendar].[Calendar].[Year].Members ON 1 FROM [m]"
    )
    root = ET.fromstring(_envelope(escape(statement)))
    response = await xmla_server._handle_execute(
        xmla_server._find_method(root), tenant_slug="demo", jwt_token="tok", session_id="",
    )
    body = response.body.decode()
    assert "Fault" not in body, body
    assert set(asked_members) == {"Year"}
    values = [
        float(next(child for child in node if child.tag.endswith("Value")).text)
        for node in ET.fromstring(body).iter()
        if node.tag.endswith("Cell") and any(child.tag.endswith("Value") and child.text for child in node)
    ]
    # Bug-10896: 2023's nonexistent predecessor is empty, so 100 - empty
    # is 100; 2024 remains 150 - (60 + 40). Actual Microsoft reference agrees.
    assert values == [100.0, 50.0]


@pytest.mark.asyncio
async def test_two_custom_groups_on_one_field_are_both_answered(monkeypatch):
    """Bug-10868: a field grouped into two custom groups shows both, each with
    the value of its own members."""
    import sqlite3
    from xml.sax.saxutils import escape
    from src.dax import xmla_server

    xmla_server._remember_model_slug("model-1", {"slug": "m"})
    async def resolve(*a, **kw): return "model-1", "project-1", {"id": "persona-1"}, None
    async def measures(*a, **kw): return [{"id": "m1", "name": "Amt", "default_agg": "sum"}]
    async def dimensions(*a, **kw): return [{"id": "d1", "name": "Country"}]
    async def empty(*a, **kw): return []
    async def models(*a, **kw): return [{"id": "model-1", "slug": "m"}]
    async def freshness(*a, **kw): return None
    statements = []
    async def execute(sql, model_id, tenant_slug, jwt_token, protocol="dax", **kw):
        statements.append(sql)
        with sqlite3.connect(":memory:") as conn:
            conn.execute("CREATE TABLE m(Country TEXT, Amt REAL)")
            conn.executemany("INSERT INTO m VALUES(?,?)", [
                ("FR", 10), ("DE", 30), ("US", 100), ("CA", 300), ("JP", 5000),
            ])
            result = conn.execute(sql)
            columns = [item[0] for item in result.description]
            rows = [dict(zip(columns, row)) for row in result.fetchall()]
        return {"columns": columns, "rows": rows, "executed_deployed_version_id": "v1",
                "executed_deploy_epoch": 7, "truncated": False}
    for name, fn in {
        "_resolve_model_id": resolve, "get_model_measures": measures,
        "get_model_dimensions": dimensions, "get_model_hierarchies": empty,
        "get_model_named_sets": empty, "get_model_parameters": empty,
        "get_model_kpis": empty, "list_all_models_for_tenant": models,
        "_cube_last_data_update": freshness, "execute_query": execute,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)
    statement = (
        "WITH MEMBER [Country].[Country].[EMEA] AS "
        "Aggregate({[Country].[Country].&[FR], [Country].[Country].&[DE]}) "
        "MEMBER [Country].[Country].[Americas] AS "
        "Aggregate({[Country].[Country].&[US], [Country].[Country].&[CA]}) "
        "SELECT {[Measures].[Amt]} ON 0, "
        "{[Country].[Country].[EMEA], [Country].[Country].[Americas]} ON 1 FROM [m]"
    )
    root = ET.fromstring(_envelope(escape(statement)))
    response = await xmla_server._handle_execute(
        xmla_server._find_method(root), tenant_slug="demo", jwt_token="tok", session_id="",
    )
    body = response.body.decode()
    assert "Fault" not in body, body
    captions = re.findall(r"<Caption>([^<]*)</Caption>", body)
    values = [float(value) for value in re.findall(r"<Value[^>]*>([^<]*)</Value>", body)]
    assert dict(zip([c for c in captions if c in ("EMEA", "Americas")], values)) == {
        "EMEA": 40.0, "Americas": 400.0,
    }
    # The query is restricted to the members of both groups (JP is excluded).
    assert "JP" not in statements[0]


@pytest.mark.asyncio
async def test_execute_always_gives_a_relative_member_its_context_mode(monkeypatch):
    """Bug-10870: the translator's refusals for a relative member with no
    context mode are defensive only. Execute translates such a statement in
    "display" mode and again in "peers" mode, never without a mode."""
    from xml.sax.saxutils import escape
    from src.dax import xmla_server

    modes = []
    real = xmla_server._statement_to_sql

    def recording(*args, **kwargs):
        modes.append(kwargs.get("relative_context_mode"))
        return real(*args, **kwargs)

    xmla_server._remember_model_slug("model-1", {"slug": "m"})
    async def resolve(*a, **kw): return "model-1", "project-1", {"id": "persona-1"}, None
    async def measures(*a, **kw): return [{"id": "m1", "name": "Amt", "default_agg": "sum"}]
    async def dimensions(*a, **kw): return [{"id": "d1", "name": "Product"}]
    async def empty(*a, **kw): return []
    async def models(*a, **kw): return [{"id": "model-1", "slug": "m"}]
    async def freshness(*a, **kw): return None
    async def members(*a, **kw):
        return {"members": [{"value": "P1"}, {"value": "P2"}], "complete": True,
                "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7}
    async def execute(sql, *a, **kw):
        return {"columns": ["Product", "Amt"],
                "rows": [{"Product": "P1", "Amt": 1.0}, {"Product": "P2", "Amt": 3.0}],
                "executed_deployed_version_id": "v1", "executed_deploy_epoch": 7,
                "truncated": False}
    for name, fn in {
        "_statement_to_sql": recording, "_resolve_model_id": resolve,
        "get_model_measures": measures, "get_model_dimensions": dimensions,
        "get_model_hierarchies": empty, "get_model_named_sets": empty,
        "get_model_parameters": empty, "get_model_kpis": empty,
        "list_all_models_for_tenant": models, "_cube_last_data_update": freshness,
        "get_dimension_members": members, "execute_query": execute,
    }.items():
        monkeypatch.setattr(xmla_server, name, fn)
    statement = (
        "WITH MEMBER [Measures].[Delta] AS [Measures].[Amt] - "
        "([Measures].[Amt], [Product].[Product].CurrentMember.PrevMember) "
        "SELECT {[Measures].[Delta]} ON 0, TopCount([Product].[Product].Members, 1, [Measures].[Amt]) ON 1 FROM [m]"
    )
    root = ET.fromstring(_envelope(escape(statement)))
    response = await xmla_server._handle_execute(
        xmla_server._find_method(root), tenant_slug="demo", jwt_token="tok", session_id="",
    )
    assert "Fault" not in response.body.decode(), response.body.decode()
    assert modes == ["display", "peers"]
