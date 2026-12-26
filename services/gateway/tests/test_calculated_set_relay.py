"""A calculated set is relayed to the query router with the report's filters.

Owner decision, 2026-10-14: a calculated named set (top N, filtered, free-hand
SQL) is a saved query. The gateway sends it to the router with the report's
own filters added, under the caller's persona, and places the members the
router returns. A hand-written set keeps its formula.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from modely_excel_support import flat_member_name
from src.dax import xmla_server

_DIMS = [{"name": "region"}, {"name": "customer"}]
_TOP = {
    "name": "Top Customers",
    "expression": "TopCount([customer].[customer].Members, 2, [Measures].[revenue])",
    "bind_dimension": "customer",
    "builder_definition": {
        "type": "topN",
        "saved_query": (
            'SELECT "customer", SUM("revenue") AS _rank_val FROM "modely" '
            'GROUP BY "customer" ORDER BY _rank_val DESC LIMIT 2'
        ),
    },
}
_HAND = {
    "name": "Hand Set",
    "expression": "{[customer].[customer].&[Z]}",
    "bind_dimension": "customer",
    "builder_definition": None,
}


async def _relay(mdx, sets, rows, model_slug="modely", **result_metadata):
    router = AsyncMock(return_value={"rows": rows, **result_metadata})
    report = xmla_server._normalize_wire_mdx(mdx, _DIMS, [])
    names, levels, defaults = xmla_server._build_hierarchy_dimension_map(_DIMS, [])
    filters, _ = xmla_server._mdx_report_filter_scope(report, names, levels, defaults)
    with patch.object(xmla_server, "execute_query", new=router):
        out = await xmla_server._calculated_sets_from_router(
            mdx, sets, model_id="m", model_slug=model_slug, tenant_slug="t", jwt_token="j",
            persona_id="p", include_hidden=False,
            resolve_dimensions=AsyncMock(return_value=_DIMS),
            model_filters=xmla_server._build_where_sql_clauses(
                filters, lambda name: xmla_server._qi("postgresql", name)),
            execute=xmla_server.execute_query,
        )
    return out, router


@pytest.mark.asyncio
async def test_the_set_runs_its_saved_query_inside_the_report_filters():
    mdx = (
        "SELECT {[Measures].[revenue]} ON 0, {[Top Customers]} ON 1 "
        "FROM [modely] WHERE ([region].[region].&[North])"
    )
    out, router = await _relay(mdx, [_TOP], [{"customer": "Acme"}, {"customer": "Bolt"}])
    sql = router.await_args.kwargs["sql"]
    assert "WHERE" in sql.upper() and "'North'" in sql
    assert sql.upper().index("WHERE") < sql.upper().index("GROUP BY")
    assert router.await_args.kwargs["persona_id"] == "p"
    assert out[0]["expression"] == (
        "{[customer].[customer].&[Acme], [customer].[customer].&[Bolt]}"
    )


@pytest.mark.asyncio
async def test_a_hand_written_set_keeps_its_formula():
    mdx = "SELECT {[Hand Set]} ON 1 FROM [modely]"
    out, router = await _relay(mdx, [_HAND], [])
    router.assert_not_awaited()
    assert out == [_HAND]


@pytest.mark.asyncio
async def test_no_rows_place_an_empty_set():
    mdx = "SELECT {[Top Customers]} ON 1 FROM [modely]"
    out, _router = await _relay(mdx, [_TOP], [])
    assert out[0]["expression"] == "{}"


@pytest.mark.asyncio
@pytest.mark.parametrize("dimension,key", [
    ("customer]code", "A"), ("customer", "A]B"), ("customer]code", "A]B"),
])
async def test_relay_members_keep_literal_brackets_in_dimension_names_and_keys(dimension, key):
    from src.dax.member_uname import parse_member_uname
    from src.dax.ts_mdx_parser import parse_mdx_expression

    saved = {
        **_TOP, "bind_dimension": dimension,
        "builder_definition": {"type": "sql_query", "saved_query": f'SELECT "{dimension}" FROM "modely"'},
    }
    out, router = await _relay(
        "SELECT [Top Customers] ON 0 FROM [modely]", [saved], [{dimension: key}],
    )
    expression = parse_mdx_expression(out[0]["expression"])
    assert not expression.has_error
    member, = expression.nodes[0].items
    assert [segment.text for segment in member.segments] == [dimension, dimension, key]
    assert parse_member_uname(member.text)[2:] == ("key", [key])
    assert router.await_args.kwargs["persona_id"] == "p"


@pytest.mark.asyncio
async def test_a_router_refusal_of_the_saved_query_is_an_xmla_fault(monkeypatch):
    """A refusal by the router answers the Execute with its message as a SOAP
    fault; it must not escape the handler as an HTTP 500 (real Excel,
    2026-10-14)."""
    from defusedxml import ElementTree as ET
    from src.router_client import QueryRouterError

    async def refused(*_args, **_kwargs):
        raise QueryRouterError("the saved query cannot be answered", 400)

    async def model_id(*_args, **_kwargs):
        return "model-1", "project-1", None, None

    async def value(result):
        return result

    stubs = {
        "_resolve_model_id": model_id,
        "_resolve_model_slug": lambda *_a, **_k: value("modely"),
        "get_model_measures": lambda *_a, **_k: value(
            [{"id": "m1", "name": "revenue", "default_agg": "sum"}]),
        "get_model_dimensions": lambda *_a, **_k: value(
            [{"id": "d1", "name": "region"}, {"id": "d2", "name": "customer"}]),
        "get_model_hierarchies": lambda *_a, **_k: value([]),
        "get_model_named_sets": lambda *_a, **_k: value([_TOP]),
        "execute_query": refused,
    }
    for name, fn in stubs.items():
        monkeypatch.setattr(xmla_server, name, fn)
    xml = (
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>'
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
        "SELECT {[Measures].[revenue]} ON 0, {[Top Customers]} ON 1 FROM [modely]"
        "</Statement></Command><Properties><PropertyList><Catalog>modely</Catalog>"
        "</PropertyList></Properties></Execute></soap:Body></soap:Envelope>"
    )
    method = xmla_server._find_method(ET.fromstring(xml))
    response = await xmla_server._handle_execute(
        method, tenant_slug="t", jwt_token="j", session_id="s",
    )
    body = response.body.decode("utf-8")
    assert "Fault" in body
    assert "the saved query cannot be answered" in body


@pytest.mark.asyncio
@pytest.mark.parametrize("axis", [
    "{Hierarchize(Distinct({[Top Customers]}))}",
    "Hierarchize({[Top Customers]})",
    "Hierarchize([Top Customers])",
    "Hierarchize(Distinct([Top Customers]))",
    "hIeRaRcHiZe ( dIsTiNcT ( [Top Customers] ) )",
])
async def test_a_ranked_set_keeps_its_rank_order_inside_excels_hierarchize(axis, monkeypatch):
    """Bug-11799: the final member axis keeps rank order in every Excel form."""
    from defusedxml import ElementTree as ET

    async def query(model_id, sql, *args, **kwargs):
        # The saved query ranks Zed first. The subsequent member read returns
        # source order instead; the wire axis must follow the saved ranking.
        rows = [{"customer": "Zed"}, {"customer": "Acme"}]
        if "_rank_val" not in sql:
            rows.reverse()
        return {"columns": ["customer"], "rows": rows}

    for name, result in {
        "_resolve_model_id": ("m", "p", None, None),
        "_resolve_model_slug": "modely",
        "get_model_measures": [{"id": "m1", "name": "revenue", "default_agg": "sum"}],
        "get_model_dimensions": [{"id": "d1", "name": "customer"}],
        "get_model_hierarchies": [],
        "get_model_named_sets": [_TOP],
        "get_model_kpis": [],
        "list_all_models_for_tenant": [],
        "_fetch_trust_values": {},
    }.items():
        monkeypatch.setattr(xmla_server, name, AsyncMock(return_value=result))
    router = AsyncMock(side_effect=query)
    monkeypatch.setattr(xmla_server, "execute_query", router)
    statement = f"SELECT NON EMPTY {axis} ON 0 FROM [modely] CELL PROPERTIES CELL_ORDINAL"
    method = ET.fromstring(
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
        f'{statement}</Statement></Command><Properties><PropertyList>'
        '<Catalog>modely</Catalog><SspropInitAppName>Excel</SspropInitAppName>'
        '</PropertyList></Properties></Execute>'
    )
    response = await xmla_server._handle_execute(
        method, tenant_slug="t", jwt_token="j", session_id="",
    )
    assert response.status_code == 200
    root = ET.fromstring(response.body)
    assert not any(el.tag.endswith("Fault") for el in root.iter()), response.body
    ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    members = root.findall(f".//{ns}Axis[@name='Axis0']//{ns}UName")
    assert [member.text for member in members] == [
        flat_member_name("[Dimensions].[customer]", value) for value in ("Zed", "Acme")
    ]
    assert router.await_count == 2


@pytest.mark.parametrize("axis", [
    "Hierarchize({[Hand Set]})", "Hierarchize(Distinct({[Hand Set]}))",
    "Hierarchize([Hand Set])", "Hierarchize(Distinct([Hand Set]))",
])
def test_an_unranked_set_keeps_excels_hierarchize(axis):
    mdx = f"SELECT {{{axis}}} ON 0 FROM [modely]"
    assert xmla_server._keep_ranked_set_order(mdx, [_HAND]) == mdx


@pytest.mark.parametrize("name", ["Top Customers", "Top [Customers]", r"Top \Customers"])
@pytest.mark.parametrize("braces", [False, True])
def test_ranked_wrapper_adjustment_preserves_literal_text_and_comments(name, braces):
    """Bug-11801: only real references change; names remain literal text."""
    reference = "[" + name.replace("]", "]]") + "]"
    set_expr = "{" + reference + "}" if braces else reference
    literal = f'"Hierarchize({set_expr})"'
    comment = f"/* Hierarchize(Distinct({set_expr})) */"
    mdx = (
        f"WITH MEMBER [Measures].[Label] AS '{literal}' {comment} "
        f"SELECT Hierarchize(Distinct({set_expr})) ON 0 FROM [modely]"
    )
    assert not xmla_server.parse_mdx_statement(mdx).has_error
    adjusted = xmla_server._keep_ranked_set_order(mdx, [{"name": name, "keeps_order": True}])
    parsed = xmla_server.parse_mdx_statement(adjusted)
    assert not parsed.has_error
    assert parsed.with_members[0].expression == literal
    assert comment in adjusted
    assert parsed.axis_expr("0") == "{" + reference + "}"


@pytest.mark.asyncio
async def test_a_cloned_or_renamed_model_runs_the_set_under_its_current_name():
    """Bug-11585: a set saved on modely, run on modely_copy, queries modely_copy."""
    mdx = "SELECT {[Top Customers]} ON 1 FROM [modely_copy]"
    out, router = await _relay(mdx, [_TOP], [{"customer": "Acme"}], model_slug="modely_copy")
    sql = router.await_args.kwargs["sql"]
    import sqlglot
    from sqlglot import exp

    relations = list(sqlglot.parse_one(sql, read="postgres").find_all(exp.Table))
    assert [(table.name, table.alias) for table in relations] == [("modely_copy", "modely")]
    assert sql.upper().index("ORDER BY") > sql.upper().index("GROUP BY")  # ranking unchanged
    assert out[0]["expression"] == "{[customer].[customer].&[Acme]}"


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [
    "FROM [modely] WHERE [North Regions]",
    "FROM (SELECT [North Regions] ON 0 FROM [modely])",
    "FROM (SELECT [North Regions] ON 0 FROM [modely]) WHERE [North Regions]",
])
@pytest.mark.parametrize("calculated_filter", [False, True])
async def test_named_report_selections_apply_before_saved_ranking(
    selection, calculated_filter, monkeypatch,
):
    """Bug-11824: B wins globally, but A wins inside the North selection."""
    import sqlite3

    source = sqlite3.connect(":memory:")
    source.executescript(
        "CREATE TABLE modely(customer TEXT, region TEXT, revenue INTEGER);"
        "INSERT INTO modely VALUES ('A','North',100),('B','North',1),('B','South',1000);"
    )
    north = {
        "name": "North Regions", "bind_dimension": "region",
        "expression": "{[region].[region].&[North]}",
        "builder_definition": {
            "type": "sql_query",
            "saved_query": 'SELECT DISTINCT "region" FROM "modely" WHERE "region" = \'North\'',
        } if calculated_filter else None,
    }
    top = {**_TOP, "builder_definition": {
        **_TOP["builder_definition"],
        "saved_query": _TOP["builder_definition"]["saved_query"].replace("LIMIT 2", "LIMIT 1"),
    }}
    statement = f"SELECT {{[Measures].[revenue]}} ON 0, [Top Customers] ON 1 {selection}"
    try:
        root, calls = await _report_from_source(monkeypatch, source, [top, north], statement)
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        assert [el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}Caption")] == ["A"]
        assert [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == [100]
        rank_sql = next(sql for sql, _ in calls if "_rank_val" in sql)
        assert "'North'" in rank_sql
        assert all(kwargs["persona_id"] == "p" for _, kwargs in calls)
    finally:
        source.close()


@pytest.mark.asyncio
async def test_empty_display_measure_axis_keeps_ranked_members(monkeypatch):
    """Bug-11831: an empty display axis is distinct from an empty report filter."""
    import sqlite3

    source = sqlite3.connect(":memory:")
    source.executescript(
        "CREATE TABLE modely(customer TEXT, region TEXT, revenue INTEGER);"
        "INSERT INTO modely VALUES ('A','North',100),('B','South',1000);"
    )
    try:
        root, _ = await _report_from_source(
            monkeypatch, source, [_TOP],
            "SELECT {} ON 0, [Top Customers] ON 1 FROM [modely]",
        )
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        assert [el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}Caption")] == ["B", "A"]
        assert not root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")
    finally:
        source.close()


async def _report_from_source(
    monkeypatch, source, sets, statement, data_type="text", *, expected_fault=None,
    dimensions_meta=None, measures_meta=None, session_id="", session_cube=None, parameters="",
):
    from defusedxml import ElementTree as ET
    from xml.sax.saxutils import escape

    model_measures = measures_meta if measures_meta is not None else [
        {"id": "m1", "name": "revenue", "default_agg": "sum"}]
    for name, result in {
        "_resolve_model_id": ("m", "project", {"id": "p"}, None),
        "_resolve_model_slug": "modely",
        "get_model_measures": model_measures,
        "get_model_dimensions": dimensions_meta if dimensions_meta is not None else [
            {"id": "d1", "name": "customer", "data_type": data_type}, {"id": "d2", "name": "region"}],
        "get_model_hierarchies": [], "get_model_named_sets": sets,
        "get_model_kpis": [], "list_all_models_for_tenant": [], "_fetch_trust_values": {},
    }.items():
        monkeypatch.setattr(xmla_server, name, AsyncMock(return_value=result))
    calls = []

    async def query(model_id, sql, *args, **kwargs):
        import sqlglot
        from sqlglot import exp

        calls.append((sql, kwargs))
        # The remote router resolves compound measure sorts to their grouped
        # expressions (Bug-11251). SQLite instead reads an arbitrary source
        # row for COALESCE(amount, 0), so expand selected aliases at this test's
        # router seam before executing the facts oracle. Keep the relayed SQL
        # above unchanged for the report-filter assertions.
        tree = sqlglot.parse_one(sql, read="postgres")
        measure_aggs = {
            str(item["name"]).casefold(): str(item.get("default_agg") or "sum").casefold()
            for item in (measures_meta or [{"name": "revenue", "default_agg": "sum"}])
            if item.get("name")
        }
        aggregate_nodes = {
            "sum": exp.Sum, "avg": exp.Avg, "min": exp.Min,
            "max": exp.Max, "count": exp.Count,
        }
        for select in tree.find_all(exp.Select):
            # Mirror grouped bare-measure binding in the source oracle, including
            # case-insensitive names and COUNT(DISTINCT ...) for count_distinct.
            if select.args.get("group") is not None:
                grouped = []
                for item in select.expressions:
                    agg_name = measure_aggs.get(item.name.casefold()) if isinstance(item, exp.Column) else None
                    if isinstance(item, exp.Column) and not item.table and agg_name == "count_distinct":
                        agg = exp.Count(this=exp.Distinct(expressions=[item.copy()]))
                        grouped.append(exp.alias_(agg, item.name, quoted=False))
                    elif isinstance(item, exp.Column) and not item.table and agg_name in aggregate_nodes:
                        agg = aggregate_nodes[agg_name](this=item.copy())
                        grouped.append(exp.alias_(agg, item.name, quoted=False))
                    else:
                        grouped.append(item)
                select.set("expressions", grouped)
            order = select.args.get("order")
            aliases = {item.alias: item.this for item in select.expressions if isinstance(item, exp.Alias)}
            if order:
                for column in list(order.find_all(exp.Column)):
                    if (not column.table and column.name in aliases
                            and column.find_ancestor(exp.AggFunc) is None):
                        column.replace(aliases[column.name].copy())
            # Saved Top N SQL now names a governed measure, whose declared
            # aggregation the real router completes. The SQLite facts oracle
            # must not rank an arbitrary raw row for that model reference.
            if select.args.get("group"):
                sum_measures = {
                    measure["name"].casefold() for measure in model_measures
                    if measure.get("default_agg") == "sum"
                }
                having = select.args.get("having")
                for expression in [*select.expressions, *(c for c in (order, having) if c is not None)]:
                    for column in list(expression.find_all(exp.Column)):
                        if (
                            column.name.casefold() in sum_measures
                            and column.find_ancestor(exp.Select) is select
                            and column.find_ancestor(exp.AggFunc) is None
                        ):
                            column.replace(exp.Sum(this=column.copy()))
        cursor = source.execute(tree.sql(dialect="sqlite"))
        columns = [column[0] for column in cursor.description]
        return {
            "columns": columns, "rows": [dict(zip(columns, row)) for row in cursor],
            "executed_deployed_version_id": "v1", "executed_deploy_epoch": 1, "truncated": False,
        }

    monkeypatch.setattr(xmla_server, "execute_query", query)

    async def execute(statement):
        method = ET.fromstring(
            '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis"><Command><Statement>'
            f'{escape(statement)}</Statement></Command><Properties><PropertyList>'
            f'<Catalog>modely</Catalog></PropertyList></Properties>{parameters}</Execute>'
        )
        return await xmla_server._handle_execute(method, "t", "j", session_id)

    if session_cube:
        created = await execute(session_cube)
        assert b"Fault" not in created.body, created.body.decode()
    response = await execute(statement)
    root = ET.fromstring(response.body)
    if expected_fault:
        assert any(el.tag.endswith("Fault") for el in root.iter()), response.body.decode()
        assert expected_fault in response.body.decode()
    else:
        assert not any(el.tag.endswith("Fault") for el in root.iter()), response.body.decode()
    return root, calls


@pytest.mark.asyncio
async def test_saved_ranking_and_cells_share_explicit_other_dimension_axis_selection(monkeypatch):
    """The report population includes explicit axis selections as well as slicers."""
    import sqlite3
    from contextlib import closing

    top = {**_TOP, "builder_definition": {**_TOP["builder_definition"],
        "saved_query": _TOP["builder_definition"]["saved_query"].replace("LIMIT 2", "LIMIT 1")}}
    with closing(sqlite3.connect(":memory:")) as source:
        source.execute("CREATE TABLE modely(customer TEXT,region TEXT,revenue INTEGER)")
        source.executemany("INSERT INTO modely VALUES (?,?,?)",
                           [("A", "North", 100), ("B", "North", 1), ("B", "South", 1000)])
        root, calls = await _report_from_source(monkeypatch, source, [top],
            "SELECT CrossJoin({[Measures].[revenue]}, {[region].[region].&[North]}) ON 0, "
            "[Top Customers] ON 1 FROM [modely]")
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        assert [el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}Caption")] == ["A"]
        assert [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == [100]
        assert "'North'" in calls[0][0]


@pytest.mark.integration
@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("kind,query", [
    pytest.param("topN", 'SELECT customer FROM sales GROUP BY customer ORDER BY COALESCE(value,0) DESC LIMIT 1', id="current_generated"),
    ("topN", 'SELECT customer,SUM(value) AS ranked FROM sales GROUP BY customer ORDER BY COALESCE(SUM(value),0) DESC LIMIT 1'),
    ("sql_query", 'SELECT * FROM (SELECT customer FROM sales GROUP BY customer ORDER BY SUM(value) DESC LIMIT 1) AS q LIMIT 3'),
])
@pytest.mark.parametrize("context", ["axis", "where", "subselect", "named", "empty_named", "native", "private"])
async def test_saved_report_context_reaches_membership_and_cells_through_the_real_router(report_model, kind, query, context):
    """Family rows 11–13/16: every emitted SQL traverses the real owner.

    The original explicit-aggregate shape remains a compatibility control;
    the generated bare-measure shape must give the same report answer.
    """
    from defusedxml import ElementTree as ET
    from shared.tests.named_set_boundary import xmla_query

    facts = ([("A", "South", 900), ("B", "North", 650), ("C", "North", 600)] if context == "native" else
             [("A", "North", 100), ("B", "North", 1), ("B", "South", 1000)])
    async with report_model(aggregation="sum", facts=facts) as (config, execute):
        saved = {"name": "Top Customers", "list_type": "dynamic_top_n", "bind_dimension": "customer",
                 "expression": "{}", "builder_definition": {"type": kind, "saved_query": query}}
        sets = [saved]
        selection = "[region].[region].&[North]"
        prefix = "SELECT {[Measures].[value]} ON 0, [Top Customers] ON 1 "
        if context == "axis":
            statement = "SELECT CrossJoin({[Measures].[value]}, {" + selection + "}) ON 0, [Top Customers] ON 1 FROM [sales]"
        elif context == "subselect":
            statement = prefix + "FROM (SELECT {" + selection + "} ON 0 FROM [sales])"
        elif context in {"named", "empty_named"}:
            sets.append({"name": "North Regions", "list_type": "fixed", "bind_dimension": "region",
                         "expression": "{}" if context == "empty_named" else "{" + selection + "}"})
            statement = prefix + "FROM [sales] WHERE [North Regions]"
        elif context == "native":
            statement = prefix + (
                "FROM (SELECT Generate(Hierarchize({[Dimensions].[region].[All]}) AS [XL_Filter_Set_0], "
                "TopCount(Filter(Except(DrilldownLevel([XL_Filter_Set_0].Current AS "
                "[XL_Filter_HelperSet_0], , 0), [XL_Filter_HelperSet_0]), "
                "Not IsEmpty([Measures].[value])), 1, [Measures].[value])) ON 0 "
                "FROM [sales] WHERE ([Measures].[value]))")
        elif context == "private":
            config["session_cube"] = ("CREATE SESSION CUBE [Private] FROM [sales] "
                "(MEASURE [sales].[value], DIMENSION [sales].[Dimensions].[customer], "
                "DIMENSION [sales].[Dimensions].[region] (MEMBER [Dimensions].[region].&[North]))")
            statement = prefix + "FROM [Private]"
        else:
            statement = prefix + "FROM [sales] WHERE (" + selection + ")"
        body = await xmla_query({**config, "sets": sets, "statement": statement}, execute)
        root = ET.fromstring(body)
        assert not any(el.tag.endswith("Fault") for el in root.iter()), body
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        assert [el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}Caption")] == (
            [] if context == "empty_named" else ["B"] if context == "native" else ["A"])
        assert [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == (
            [] if context == "empty_named" else [650] if context == "native" else [100])


@pytest.mark.asyncio
@pytest.mark.parametrize("restricted", [True, False])
@pytest.mark.parametrize("report_slice", [False, True])
async def test_saved_membership_ranks_the_private_cubes_source_population(
    monkeypatch, tmp_path, restricted, report_slice, sql_defined_saved_queries,
):
    """Bug-11903: membership and cells must see the same private source slice."""
    import sqlite3
    from contextlib import closing
    from src.dax import session_store

    # Relay the actual producer's model SQL; the router double completes
    # declared measure aggregation before SQLite reads the source facts.
    saved_sql = sql_defined_saved_queries["top_n"]
    definition = {
        "type": "topN", "entity": "customer", "measure": "revenue",
        "count": 1, "direction": "top", "saved_query": saved_sql,
    }
    top = {
        **_TOP, "list_type": "dynamic_top_n", "builder_definition": definition,
        "expression": "TopCount([customer].[customer].Members, 1, [Measures].[revenue])",
    }
    selection = "(MEMBER [Dimensions].[region].&[North])" if restricted else ""
    create = (
        "CREATE SESSION CUBE [Private] FROM [modely] "
        "(MEASURE [modely].[revenue], DIMENSION [modely].[Dimensions].[customer], "
        f"DIMENSION [modely].[Dimensions].[region] {selection})"
    )
    monkeypatch.setenv("XMLA_SESSION_CACHE_PATH", str(tmp_path / "sessions.json"))
    monkeypatch.setattr(xmla_server, "get_model_parameters", AsyncMock(return_value=[{"name": "Scope"}]))
    session_store._reset_for_tests()
    try:
        await session_store.put("private-top", "j", principal=("acme-demo", "2cef7279-0641-4406-9676-8d93ccc8b7b3"))
        with closing(sqlite3.connect(":memory:")) as source:
            source.executescript(
                "CREATE TABLE modely(customer TEXT, region TEXT, revenue INTEGER);"
                "INSERT INTO modely VALUES ('A','North',100),('B','North',1),('B','South',1000);"
            )
            root, calls = await _report_from_source(
                monkeypatch, source, [top],
                "SELECT {[Measures].[revenue]} ON 0, [Top Customers] ON 1 FROM [Private]"
                + (" WHERE ([region].[region].&[North])" if report_slice else ""),
                session_id="private-top", session_cube=create,
                parameters="<Parameters><Parameter><Name>Scope</Name><Value>North</Value>"
                           "</Parameter></Parameters>",
            )
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        assert [el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}Caption")] == [
            "A" if restricted or report_slice else "B",
        ]
        assert [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == [
            100 if restricted or report_slice else 1001,
        ]
        assert all(kwargs["persona_id"] == "p" for _, kwargs in calls)
        assert all(kwargs["session_vars"] == {"app.scope": "North"} for _, kwargs in calls)
    finally:
        session_store._reset_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("nested_customer_filter", [False, True])
async def test_native_value_filters_define_the_population_before_saved_ranking(
    monkeypatch, nested_customer_filter,
):
    """Bug-11873: the top country is UK; its top customer is B, not global A."""
    import sqlite3
    from contextlib import closing

    def native_filter(dimension, count, cube):
        return (
            f"(SELECT Generate(Hierarchize({{[Dimensions].[{dimension}].[All]}}) "
            "AS [XL_Filter_Set_0], TopCount(Filter(Except(DrilldownLevel("
            "[XL_Filter_Set_0].Current AS [XL_Filter_HelperSet_0], , 0), "
            "[XL_Filter_HelperSet_0]), Not IsEmpty([Measures].[amount])), "
            f"{count}, [Measures].[amount])) ON COLUMNS FROM {cube} "
            "WHERE ([Measures].[amount]))"
        )

    cube = native_filter("country", 1, "[modely]")
    if nested_customer_filter:
        cube = native_filter("customer", 2, cube)
    top = {
        **_TOP,
        "expression": "TopCount([customer].[customer].Members, 1, [Measures].[amount])",
        "builder_definition": {
            "type": "topN",
            "saved_query": (
                'SELECT "customer", SUM("amount") AS _rank_val FROM "modely" '
                'GROUP BY "customer" ORDER BY _rank_val DESC LIMIT 1'
            ),
        },
    }
    with closing(sqlite3.connect(":memory:")) as source:
        source.executescript(
            "CREATE TABLE modely(customer TEXT, country TEXT, amount INTEGER);"
            "INSERT INTO modely VALUES ('A','US',900),('B','UK',650),('C','UK',600);"
        )
        root, calls = await _report_from_source(
            monkeypatch, source, [top],
            f"SELECT {{[Measures].[amount]}} ON 0, [Top Customers] ON 1 FROM {cube}",
            dimensions_meta=[{"id": "d1", "name": "customer"}, {"id": "d2", "name": "country"}],
            measures_meta=[{"id": "m1", "name": "amount", "default_agg": "sum"}],
        )
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        assert [el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}Caption")] == ["B"]
        assert [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == [650]
        saved_ranks = [sql for sql, _ in calls if "_rank_val" in sql]
        assert saved_ranks and all("'UK'" in sql for sql in saved_ranks)
        assert all(kwargs["persona_id"] == "p" for _, kwargs in calls)


_SQL_DEFINED_QUERIES = {
    "distinct": 'SELECT DISTINCT "customer" FROM "modely"',
    "ranked": (
        'SELECT "customer" FROM "modely" GROUP BY "customer" '
        'ORDER BY SUM("amount") DESC LIMIT 1'
    ),
    "renamed_derived": (
        'SELECT q.customer FROM (SELECT old.customer, SUM(old.amount) AS total '
        'FROM old GROUP BY old.customer ORDER BY total DESC LIMIT 1) AS q'
    ),
    "cte": (
        'WITH ranked AS (SELECT "customer" FROM "modely" GROUP BY "customer" '
        'ORDER BY SUM("amount") DESC LIMIT 1) SELECT customer FROM ranked'
    ),
    "aliased": 'SELECT m.customer FROM modely AS m ORDER BY m.amount DESC LIMIT 1',
    "qualified": (
        'SELECT main.modely.customer FROM main.modely '
        'GROUP BY main.modely.customer ORDER BY SUM(main.modely.amount) DESC LIMIT 1'
    ),
    "joined": (
        'SELECT l.customer FROM modely AS l JOIN modely AS r ON l.customer = r.customer '
        'GROUP BY l.customer ORDER BY SUM(l.amount) DESC LIMIT 1'
    ),
}


@pytest.fixture(scope="module")
def sql_defined_saved_queries():
    """Use the owning service's actual builder in its own module namespace."""
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-c", """
import asyncio, json, sys, pytest
from uuid import uuid4
from unittest.mock import AsyncMock, patch
from src.api.named_sets import _build_refresh_sql
from src.api import named_sets

async def build():
    queries = {name: await _build_refresh_sql(
        {"type": "sql_query", "query": query}, uuid4(), "modely", None, member_cap=2,
    ) for name, query in json.load(sys.stdin).items()}
    with patch.object(named_sets, "_resolve_dim_name", AsyncMock(return_value="customer")), \
         patch.object(named_sets, "_resolve_measures", AsyncMock(return_value={'revenue': '"revenue"'})):
        queries["top_n"] = await _build_refresh_sql(
            {"type": "topN", "entity": "customer", "measure": "revenue", "count": 1,
             "direction": "top"}, uuid4(), "modely", None, member_cap=2,
        )
    return queries

print(json.dumps(asyncio.run(build())))
"""],
        cwd=Path(__file__).resolve().parents[2] / "model-service",
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[3])},
        input=json.dumps(_SQL_DEFINED_QUERIES), text=True, capture_output=True, check=True,
    )
    return json.loads(result.stdout)


@pytest.mark.asyncio
@pytest.mark.parametrize("query_name", _SQL_DEFINED_QUERIES)
async def test_sql_defined_membership_filters_the_model_before_projection_and_ranking(
    monkeypatch, sql_defined_saved_queries, query_name,
):
    """Bug-11874: a country slicer precedes authored SQL, including its LIMIT."""
    import sqlite3
    from contextlib import closing
    import sqlglot
    from sqlglot import exp

    saved = {**_TOP, "builder_definition": {
        "type": "sql_query", "saved_query": sql_defined_saved_queries[query_name],
    }}
    with closing(sqlite3.connect(":memory:")) as source:
        source.executescript(
            "CREATE TABLE modely(customer TEXT, country TEXT, amount INTEGER);"
            "INSERT INTO modely VALUES ('A','US',900),('B','UK',650),('C','UK',600);"
        )
        root, calls = await _report_from_source(
            monkeypatch, source, [saved],
            "SELECT {[Measures].[amount]} ON 0, [Top Customers] ON 1 "
            "FROM [modely] WHERE ([country].[country].&[UK])",
            dimensions_meta=[{"id": "d1", "name": "customer"}, {"id": "d2", "name": "country"}],
            measures_meta=[{"id": "m1", "name": "amount", "default_agg": "sum"}],
        )
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        assert [el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}Caption")] == (
            ["B", "C"] if query_name == "distinct" else ["B"]
        )
        assert [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == (
            [650, 600] if query_name == "distinct" else [650]
        )
        saved_query = next(sql for sql, query_options in calls if "protocol" not in query_options)
        tree = sqlglot.parse_one(saved_query, read="postgres")
        assert int(tree.args["limit"].expression.this) == 3  # builder's cap + 1
        if query_name != "distinct":
            assert sorted(int(node.expression.this) for node in tree.find_all(exp.Limit)) == [1, 3]
        assert all(kwargs["persona_id"] == "p" for _, kwargs in calls)


@pytest.mark.asyncio
async def test_sql_defined_membership_keeps_the_builders_overflow_cap(
    monkeypatch, sql_defined_saved_queries,
):
    """Bug-11874: relation filtering must retain the saved overflow probe."""
    import sqlite3
    from contextlib import closing

    saved = {**_TOP, "builder_definition": {
        "type": "sql_query", "saved_query": sql_defined_saved_queries["distinct"],
    }}
    with closing(sqlite3.connect(":memory:")) as source:
        source.executescript(
            "CREATE TABLE modely(customer TEXT, country TEXT, amount INTEGER);"
            "INSERT INTO modely VALUES ('A','US',900),('B','UK',650),('C','UK',600),('D','UK',10);"
        )
        await _report_from_source(
            monkeypatch, source, [saved],
            "SELECT {[Measures].[amount]} ON 0, [Top Customers] ON 1 "
            "FROM [modely] WHERE ([country].[country].&[UK])",
            dimensions_meta=[{"id": "d1", "name": "customer"}, {"id": "d2", "name": "country"}],
            measures_meta=[{"id": "m1", "name": "amount", "default_agg": "sum"}],
            expected_fault="member cap (2)",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("member_count", [2, 4])
@pytest.mark.parametrize("configured_cap", [2, 5])
@pytest.mark.parametrize("placement", ["axis", "slicer"])
async def test_filtered_membership_is_complete_or_faults_before_a_partial_report(
    monkeypatch, member_count, configured_cap, placement,
):
    """Bug-11839: four qualifying members must never become a three-member set.

    Raising the current cap cannot make an older saved overflow limit complete.
    """
    import sqlite3
    from contextlib import closing

    monkeypatch.setattr(xmla_server._get_settings(), "NAMED_LIST_MEMBER_CAP", configured_cap)
    monkeypatch.setattr(xmla_server._get_settings(), "NAMED_LIST_MEMBER_CAP_CEILING", 5000)
    filtered = {
        "name": "Qualifying Customers", "bind_dimension": "customer",
        "expression": "Filter([customer].[customer].Members, [Measures].[revenue] > 0)",
        "builder_definition": {
            "type": "filter",
            "saved_query": (
                'SELECT "customer" FROM "modely" GROUP BY "customer" '
                'HAVING SUM("revenue") > 0 LIMIT 3'
            ),
        },
    }
    statement = "SELECT {[Measures].[revenue]} ON 0 " + (
        ", [Qualifying Customers] ON 1 FROM [modely]" if placement == "axis"
        else "FROM [modely] WHERE [Qualifying Customers]"
    )
    with closing(sqlite3.connect(":memory:")) as source:
        source.execute("CREATE TABLE modely(customer TEXT, revenue INTEGER)")
        source.executemany(
            "INSERT INTO modely VALUES (?, ?)",
            [(f"Customer {i}", 10) for i in range(member_count)],
        )
        root, _calls = await _report_from_source(
            monkeypatch, source, [filtered], statement,
            expected_fault="member cap (2)" if member_count > 2 else None,
        )
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        values = [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")]
        assert values == ([] if member_count > 2 else [10, 10] if placement == "axis" else [20])


@pytest.mark.asyncio
async def test_truncated_saved_membership_is_never_expanded():
    from src.router_client import QueryRouterError

    with pytest.raises(QueryRouterError, match="incomplete"):
        await _relay(
            "SELECT [Top Customers] ON 0 FROM [modely]", [_TOP],
            [{"customer": "Acme"}], truncated=True,
        )


@pytest.mark.asyncio
async def test_top_n_limit_selects_winners_without_an_overflow_sentinel(monkeypatch):
    monkeypatch.setattr(xmla_server._get_settings(), "NAMED_LIST_MEMBER_CAP", 2)
    out, _router = await _relay(
        "SELECT [Top Customers] ON 0 FROM [modely]", [_TOP],
        [{"customer": "Zed"}, {"customer": "Acme"}],
    )
    assert out[0]["expression"] == "{[customer].[customer].&[Zed], [customer].[customer].&[Acme]}"
    assert out[0]["keeps_order"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("data_type,other_member,blank", [
    ("text", "None", None), ("text", "None", ""), ("integer", 1, None),
])
@pytest.mark.parametrize("limit", [1, 2])
async def test_saved_query_null_winner_keeps_its_blank_member_and_value(
    data_type, other_member, blank, limit, monkeypatch,
):
    """The winning typed key and its value survive the saved-query/detail relay."""
    import sqlite3
    from src.dax.member_uname import canonical_member_uname

    source = sqlite3.connect(":memory:")
    source.execute(f"CREATE TABLE modely(customer {data_type}, revenue INTEGER)")
    source.executemany("INSERT INTO modely VALUES (?, ?)", [(blank, 100), (other_member, 10)])
    top = {**_TOP, "builder_definition": {
        **_TOP["builder_definition"],
        "saved_query": _TOP["builder_definition"]["saved_query"].replace("LIMIT 2", f"LIMIT {limit}"),
    }}
    try:
        root, calls = await _report_from_source(
            monkeypatch, source, [top],
            "SELECT {[Measures].[revenue]} ON 0, [Top Customers] ON 1 FROM [modely]",
            data_type,
        )
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        assert [el.text for el in root.findall(f".//{ns}Axis[@name='Axis1']//{ns}UName")] == [
            canonical_member_uname("[Dimensions].[customer]", "customer", [key], is_multi_level=False)
            for key in ([blank, other_member] if limit == 2 else [blank])
        ]
        assert [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")] == (
            [100, 10] if limit == 2 else [100]
        )
        assert all(kwargs["persona_id"] == "p" for _, kwargs in calls)
    finally:
        source.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [
    "empty_where", "empty_subselect", "empty_wrapped_subselect", "empty_tuple", "empty_union",
    "aggregate", "statement_set",
])
async def test_ranking_keeps_named_report_selections_that_are_empty_or_aggregated(
    selection, monkeypatch,
):
    """Bug-11831 / Bug-11824: empty and CUBEVALUE filters must precede ranking."""
    import sqlite3

    source = sqlite3.connect(":memory:")
    source.executescript(
        "CREATE TABLE modely(customer TEXT, region TEXT, revenue INTEGER);"
        "INSERT INTO modely VALUES ('A','North',100),('B','North',1),('B','South',1000);"
    )
    empty = selection.startswith("empty")
    north = {"name": "North Regions", "bind_dimension": "region",
             "expression": "{}" if empty else "{[region].[region].&[North]}"}
    top = {**_TOP, "builder_definition": {
        **_TOP["builder_definition"],
        "saved_query": _TOP["builder_definition"]["saved_query"].replace("LIMIT 2", "LIMIT 1"),
    }}
    axis = "SELECT {[Measures].[revenue]} ON 0, [Top Customers] ON 1 "
    statement = {
        "empty_where": axis + "FROM [modely] WHERE [North Regions]",
        "empty_subselect": axis + "FROM (SELECT [North Regions] ON 0 FROM [modely])",
        "empty_wrapped_subselect": axis + "FROM (SELECT {[North Regions]} ON 0 FROM [modely])",
        "empty_tuple": axis + "FROM [modely] WHERE ([North Regions], [customer].[customer].&[A])",
        "empty_union": axis + "FROM [modely] WHERE ({[North Regions], [region].[region].&[North]})",
        "aggregate": "WITH MEMBER [region].[region].[Selected] AS 'AGGREGATE([North Regions])' "
                     + axis + "FROM [modely] WHERE ([region].[region].[Selected])",
        "statement_set": "WITH SET [Selected] AS '[North Regions]' "
                         + axis + "FROM [modely] WHERE ([Selected])",
    }[selection]
    try:
        root, _ = await _report_from_source(monkeypatch, source, [top, north], statement)
        ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
        values = [float(el.text) for el in root.findall(f".//{ns}CellData/{ns}Cell/{ns}Value")]
        assert values == ([] if empty and selection != "empty_union" else [100])
    finally:
        source.close()
