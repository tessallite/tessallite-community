"""Tests for MDX Calculated Fields (Block D)."""
import pytest
import os
import pytest_asyncio

from src.dax.ts_mdx_parser import parse_mdx
from src.dax.mdx_calc_members import CalcMember, parse_calc_members, evaluate_calc_members


@pytest_asyncio.fixture
async def mathematical_source():
    import asyncpg
    from shared.source_executor import SourceConnection

    dsn = os.environ.get("TESSALLITE_MATH_TEST_DSN")
    if not dsn:
        pytest.skip("TESSALLITE_MATH_TEST_DSN must name an isolated PostgreSQL fixture")
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute('CREATE TEMP TABLE math_model("Sales" numeric, "Cost" numeric, "Product" text, "Channel" text)')
        await connection.execute("INSERT INTO math_model VALUES (9, 1, 'A', 'Online'), (16, 2, 'B', 'Store')")
        yield SourceConnection(connection, "postgresql")
    finally:
        await connection.close()


@pytest_asyncio.fixture
async def native_execute(monkeypatch):
    """Full Execute, with its governed query seam backed by isolated PostgreSQL."""
    import asyncpg
    from sqlglot import exp, parse_one
    from shared.source_executor import SourceConnection
    from src.dax import xmla_server
    from modely_excel_support import FactRouter, execute, install_modely, parse_dataset

    dsn = os.environ.get("SYSTEM_DATABASE_URL")
    if not dsn:
        pytest.skip("SYSTEM_DATABASE_URL must name a disposable PostgreSQL fixture")
    connection = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await connection.execute('CREATE TEMP TABLE modely("Sales" numeric, country_code text, city_name text)')
        await connection.execute("INSERT INTO modely VALUES (9, 'AE', 'Dubai'), (16, 'DE', 'Berlin')")
        source = SourceConnection(connection, "postgresql")
        install_modely(monkeypatch, FactRouter([{"Sales": 9, "country_code": "AE", "city_name": "Dubai"}]),
                       measures=[{"id": "sales", "name": "Sales", "default_agg": "sum"}])

        async def resolve(*args, **kwargs):
            return "model-1", "project-1", {"id": "report-persona"}, None

        queries = []

        async def query(sql, **request):
            assert request["persona_id"] == "report-persona"
            assert request["jwt_token"]
            queries.append(sql)
            # The service owns the model SUM. This gateway fixture supplies
            # only that contract; the router suite proves real binding/rendering.
            tree = parse_one(sql, read="postgres")
            for select in tree.find_all(exp.Select):
                if select.args.get("group") is not None:
                    select.set("expressions", [
                        exp.alias_(exp.Sum(this=item.copy()), item.name, quoted=True)
                        if isinstance(item, exp.Column) and item.name == "Sales" else item
                        for item in select.expressions
                    ])
            rows = await source.fetch(tree.sql(dialect="postgres"))
            return {"columns": list(rows[0]) if rows else [], "rows": rows, "truncated": False,
                    "executed_deployed_version_id": "v1", "executed_deploy_epoch": 1}

        monkeypatch.setattr(xmla_server, "_resolve_model_id", resolve)
        monkeypatch.setattr(xmla_server, "execute_query", query)

        async def run(statement):
            return parse_dataset(await execute(statement)), queries

        yield run
    finally:
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("measure_axis", [0, 1])
async def test_mixed_level_modulo_execute_preserves_scalar_with_body(native_execute, measure_axis):
    geo = "[Hierarchies].[Geography Channel]"
    data, _queries = await native_execute(
        "WITH MEMBER [Measures].[R] AS '25 % 6' "
        f"SELECT {{[Measures].[R]}} ON {measure_axis}, "
        f"{{{geo}.[All], {geo}.[Country].&[AE]}} ON {1-measure_axis} FROM [modely]"
    )
    assert data.fault is None, data.fault
    assert data.unames(f"Axis{1-measure_axis}") == [(f"{geo}.[All]",), (f"{geo}.[Country].&[AE]",)]
    assert [float(data.cells[i]) for i in range(2)] == [1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("measure_axis", [0, 1])
@pytest.mark.parametrize("operand", ["Root", "Shifted"])
async def test_difference_execute_reads_governed_math_at_reference_grain(native_execute, measure_axis, operand):
    geo = "[Hierarchies].[Geography Channel]"
    data, queries = await native_execute(
        "WITH MEMBER [Measures].[Root] AS 'Sqr([Measures].[Sales])' "
        "MEMBER [Measures].[Shifted] AS '[Measures].[Root] + 1' "
        f"MEMBER [Measures].[Difference] AS '[Measures].[{operand}] - "
        f"([Measures].[{operand}], {geo}.[Country].&[DE])' "
        f"SELECT {{[Measures].[Difference]}} ON {measure_axis}, "
        f"{{{geo}.[Country].&[AE], {geo}.[Country].&[DE]}} ON {1-measure_axis} FROM [modely]"
    )
    assert data.fault is None, (data.fault, queries)
    assert [float(data.cells[i]) for i in range(2)] == [-1, 0]


@pytest.mark.parametrize("precision", ["-0", "+0"])
@pytest.mark.parametrize("sales,expected", [(2.5, 2.0), (3.5, 4.0), (None, None)])
def test_bug12157_native_round_signed_zero_precision(precision, sales, expected):
    from src.dax.mdx_calc_members import _compile_expression

    evaluate = _compile_expression(f"Round([Measures].[Sales], {precision})")
    assert evaluate({"Sales": sales}) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("expression,expected", [
    ("Round(Sqr([Measures].[Sales]) / 2, -0)", 2),
    ("Round(Sqr([Measures].[Sales]) / 2, +2)", 2.5),
    ("Sqr(Round([Measures].[Sales], -0))", 5),
])
async def test_bug12157_routed_round_signed_precision(mathematical_source, expression, expected):
    from src.dax.xmla_server import _mdx_to_sql

    mdx = ("WITH MEMBER [Measures].[Result] AS '" + expression + "' "
           "SELECT {[Measures].[Result]} ON 0 FROM [math_model]")
    members = parse_calc_members(parse_mdx(mdx).with_members)
    sql, protocol = _mdx_to_sql(
        mdx, [{"name": "Sales", "default_agg": "sum"}], [],
        model_slug="math_model", calc_members=members,
    )
    assert protocol == "jdbc"
    value = (await mathematical_source.fetch(sql))[0]["Result"]
    assert float(value) == pytest.approx(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("expression,sales,expected", [
    ("Round(Sqr([Measures].[Sales]), 0)", "6.25", 2),
    ("Round(Sqr([Measures].[Sales]), 0)", "12.25", 4),
    ("Round(-Sqr([Measures].[Sales]), 0)", "6.25", -2),
    ("Round(-Sqr([Measures].[Sales]), 0)", "12.25", -4),
    ("Round(Sqr([Measures].[Sales]), 1)", "1.5625", 1.2),
    ("Round(Sqr([Measures].[Sales]), 1)", "1.8225", 1.4),
    ("Round(Sqr([Measures].[Sales]), +2)", "2", 1.41),
    ("Round(Sqr([Measures].[Sales]))", "6.25", 2),
    ("Round(Sqr([Measures].[Sales]), 2)", None, None),
    ("Round(Sqr(1) * 0.12345, 4)", "1", 0.1234),
    ("Round(Sqr(1) * 0.12355, 4)", "1", 0.1236),
    ("Sqr(Round([Measures].[Sales], 0))", "2.5", 2 ** 0.5),
    ("CoalesceEmpty(Sqr([Measures].[Sales]), 7)", None, 7),
    ("CoalesceEmpty(Sqr([Measures].[Sales]), 7)", "0", 0),
    ("Sqr(CoalesceEmpty([Measures].[Sales], 9))", None, 3),
    ("CoalesceEmpty(NULL, Sqr([Measures].[Sales]), 7)", None, 7),
    ("IIF([Measures].[Sales] = 0, 7, Sqr([Measures].[Sales]))", None, 7),
    ("IIF([Measures].[Sales] >= 0, Sqr([Measures].[Sales]), 7)", "-4", 7),
    ("IIF(IsEmpty([Measures].[Sales]), 7, Sqr([Measures].[Sales]))", None, 7),
    ("IIF(IsEmpty([Measures].[Sales]), 7, Sqr([Measures].[Sales]))", "0", 0),
    ("IIF(Sqr([Measures].[Sales]) > 2, 7, 9)", "9", 7),
    ("Factorial(NULL)", "9", None),
    ("Factorial(NULL + 1)", "9", 1),
    ("Factorial(NULL % 6)", "9", 1),
])
async def test_bug12157_routed_math_preserves_native_composition(mathematical_source, expression, sales, expected):
    from src.dax.mdx_mathematical_sql import mathematical_member_sql

    operand = "NULL::numeric" if sales is None else f"{sales}::numeric"
    sql = mathematical_member_sql(expression, {"sales": operand})
    value = (await mathematical_source.fetch(f'SELECT {sql} AS "Result"'))[0]["Result"]
    assert value is None if expected is None else float(value) == pytest.approx(expected)


@pytest.mark.parametrize("expression", [
    "Sqr(Round([Measures].[Sales], 1.5))",
    "Sqr(Round([Measures].[Sales], +1.5))",
    "IIF([Measures].[Sales], Sqr([Measures].[Sales]), 0)",
    "CoalesceEmpty(Sqr([Measures].[Sales]))",
    "IIF(IsEmpty([Measures].[Sales], 0), Sqr([Measures].[Sales]), 0)",
])
def test_bug12157_routed_math_refuses_invalid_native_composition(expression):
    from src.dax.mdx_mathematical_sql import mathematical_member_sql

    with pytest.raises(ValueError):
        mathematical_member_sql(expression, {"sales": "9::numeric"})


@pytest.mark.asyncio
@pytest.mark.parametrize("operator,expected", [("+", 4), ("-", 4), ("*", 0), ("/", None)])
async def test_native_routed_math_preserves_one_empty_operand(mathematical_source, operator, expected):
    from src.dax.mdx_mathematical_sql import mathematical_member_sql

    expression = mathematical_member_sql(f"Power(2, 2) {operator} [Measures].[Sales]", {"sales": "NULL::numeric"})
    value = (await mathematical_source.fetch(f'SELECT {expression} AS "Result"'))[0]["Result"]
    assert value is None if expected is None else float(value) == pytest.approx(expected)


@pytest.mark.asyncio
async def test_native_routed_math_preserves_both_empty_operands(mathematical_source):
    from src.dax.mdx_mathematical_sql import mathematical_member_sql

    expression = mathematical_member_sql("Sqr([Measures].[Sales]) + [Measures].[Cost]", {"sales": "NULL::numeric", "cost": "NULL::numeric"})
    assert (await mathematical_source.fetch(f'SELECT {expression} AS "Result"'))[0]["Result"] is None


@pytest.mark.asyncio
async def test_native_math_grand_total_uses_its_own_grain(mathematical_source):
    from src.dax.xmla_server import _mdx_to_sql, _routed_mathematical_members, _sql_measure_set
    from src.dax.subtotal_engine import GrainQuery, GrainResult, SubtotalHierarchy, SubtotalLevel, build_subtotal_queries, merge_grain_results
    from src.dax.mdx_execute import build_real_execute_response

    mdx = "WITH MEMBER [Measures].[Result] AS 'Sqr([Measures].[Sales])' SELECT {[Measures].[Result]} ON 0, [Product].[Product].Members ON 1 FROM [math_model]"
    metadata = [{"name": "Sales", "default_agg": "sum"}]
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    routed = _routed_mathematical_members(mdx, calcs)
    hierarchy = SubtotalHierarchy("Product", "Product", "Product", [SubtotalLevel("Product", 0, "Product")])
    sql, protocol = _mdx_to_sql(mdx, metadata, [{"name": "Product"}], model_slug="math_model", calc_members=calcs)
    values = await mathematical_source.fetch(sql)
    detail = GrainResult(GrainQuery(sql, protocol, 0, "detail", ["Product"]), list(values[0]), values)
    queries = build_subtotal_queries(mdx_dims=["Product"], mdx_measures=_sql_measure_set(mdx, "[Measures].[Result]"), where_sql_clauses=[], model_slug="math_model", measures_meta=metadata, hierarchy=hierarchy, measure_canonical={"sales": "Sales"}, mathematical_members=routed)
    totals = []
    for query in queries:
        values = await mathematical_source.fetch(query.sql)
        totals.append(GrainResult(query, list(values[0]), values))
    columns, rows = merge_grain_results(detail, totals, hierarchy)
    evaluated = evaluate_calc_members(routed, rows, ["Sales", "Result"], ["Product"])
    grand = next(row for row in evaluated if row.get("_subtotal_grain") == -1)
    assert float(grand["Result"]) == 5
    build_real_execute_response(mdx=mdx, catalog="math_model", columns=columns, rows=rows, measures_meta=metadata, dimensions_meta=[{"name": "Product"}])


def test_unused_native_math_cannot_break_selected_response():
    from src.dax.xmla_server import _mdx_to_sql
    from src.dax.mdx_execute import build_real_execute_response

    mdx = "WITH MEMBER [Measures].[Unused] AS 'Sqr([Measures].[Cost])' SELECT {[Measures].[Sales]} ON 0 FROM [math_model]"
    metadata = [{"name": "Sales", "default_agg": "sum"}, {"name": "Cost", "default_agg": "sum"}]
    sql, _ = _mdx_to_sql(mdx, metadata, [], model_slug="math_model", calc_members=parse_calc_members(parse_mdx(mdx).with_members))
    assert "Cost" not in sql
    build_real_execute_response(mdx=mdx, catalog="math_model", columns=["Sales"], rows=[{"Sales": 25}], measures_meta=metadata, dimensions_meta=[])


@pytest.mark.asyncio
async def test_selected_native_math_uses_transitive_calculated_operand(mathematical_source):
    from src.dax.xmla_server import _mdx_to_sql

    mdx = "WITH MEMBER [Measures].[Base] AS '[Measures].[Sales] + 1' MEMBER [Measures].[Result] AS 'Sqr([Measures].[Base])' SELECT {[Measures].[Result]} ON 0 FROM [math_model]"
    sql, _ = _mdx_to_sql(mdx, [{"name": "Sales", "default_agg": "sum"}], [], model_slug="math_model", calc_members=parse_calc_members(parse_mdx(mdx).with_members))
    assert float((await mathematical_source.fetch(sql))[0]["Result"]) == pytest.approx(26 ** 0.5)


@pytest.mark.asyncio
async def test_native_random_dependency_is_the_same_returned_draw(mathematical_source):
    from src.dax.xmla_server import _mdx_to_sql
    from src.dax.mdx_execute import build_real_execute_response

    mdx = "WITH MEMBER [Measures].[Draw] AS 'Rnd()' MEMBER [Measures].[Squared] AS 'Power([Measures].[Draw], 2)' SELECT {[Measures].[Draw], [Measures].[Squared]} ON 0 FROM [math_model]"
    sql, _ = _mdx_to_sql(mdx, [], [], model_slug="math_model", calc_members=parse_calc_members(parse_mdx(mdx).with_members))
    rows = await mathematical_source.fetch(sql)
    assert set(rows[0]) == {"Draw", "Squared"}
    assert float(rows[0]["Squared"]) == pytest.approx(float(rows[0]["Draw"]) ** 2)
    build_real_execute_response(mdx=mdx, catalog="math_model", columns=list(rows[0]), rows=rows, measures_meta=[], dimensions_meta=[])


@pytest.mark.asyncio
async def test_native_math_multi_grains_and_undefined_retry(mathematical_source):
    from src.dax.xmla_server import _routed_mathematical_members
    from src.dax.subtotal_engine import SubtotalHierarchy, SubtotalLevel, build_multi_subtotal_queries, grain_query_without_measures

    mdx = "WITH MEMBER [Measures].[Result] AS 'Sqr([Measures].[Sales])' SELECT {[Measures].[Result]} ON 0 FROM [math_model]"
    routed = _routed_mathematical_members(mdx, parse_calc_members(parse_mdx(mdx).with_members))
    metadata = [{"name": "Sales", "default_agg": "sum"}]
    hierarchies = [SubtotalHierarchy(name, name, name, [SubtotalLevel(name, 0, name)]) for name in ("Product", "Channel")]
    queries = build_multi_subtotal_queries(mdx_dims=["Product", "Channel"], mdx_measures=["Sales"], where_sql_clauses=[], model_slug="math_model", measures_meta=metadata, hierarchies=hierarchies, measure_canonical={"sales": "Sales"}, mathematical_members=routed)
    assert len(queries) == 3
    values = [float(row["Result"]) for query in queries for row in await mathematical_source.fetch(query.sql)]
    assert sorted(values) == [3, 3, 4, 4, 5]
    retry = grain_query_without_measures(queries[-1], ["Sales"], mdx_measures=["Sales"], measures_meta=metadata, measure_canonical={"sales": "Sales"}, where_sql_clauses=[], model_slug="math_model", mathematical_members=routed)
    assert (await mathematical_source.fetch(retry.sql))[0]["Result"] is None


@pytest.mark.asyncio
async def test_restored_native_cells_are_calculated_by_the_governed_owner(mathematical_source):
    from unittest.mock import AsyncMock
    from src.dax import xmla_server

    mdx = "WITH MEMBER [Measures].[Result] AS 'Power(2,2) + [Measures].[Sales]' SELECT {[Measures].[Result]} ON 0, [Product].[Product].Members ON 1 FROM [math_model]"
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    metadata = [{"name": "Sales", "default_agg": "sum"}]
    sql, _ = xmla_server._mdx_to_sql(mdx, metadata, [{"name": "Product"}], model_slug="math_model", calc_members=calcs)
    rows = await mathematical_source.fetch(sql)
    async def member_domain(dimension, _key_dims, _filters):
        return {"rows": [{dimension: name} for name in ("A", "B", "C")]}

    async def execute(**request):
        assert request["persona_id"] == "report-persona"
        values = await mathematical_source.fetch(request["sql"])
        return {"columns": list(values[0]), "rows": values}

    owner = AsyncMock(side_effect=execute)
    restored = await xmla_server._restore_empty_axis_members(dax_statement=mdx, columns=list(rows[0]), rows=rows, dimensions_meta=[{"name": "Product"}], measures_meta=metadata, dim_names={"Product"}, hierarchy_level_dim_map={}, hierarchy_default_dim_map={}, model_id="math-model", tenant_slug="math-tenant", jwt_token="test-token", persona_id="report-persona", calc_members=calcs, model_slug="math_model", execute=owner, read_member_domain=member_domain)
    assert next(row for row in restored if row["Product"] == "C")["Result"] == 4
    assert owner.await_count == 1


@pytest.mark.asyncio
async def test_native_math_custom_group_consumes_its_source_value(mathematical_source):
    from src.dax.xmla_server import _mdx_to_sql, _routed_mathematical_members
    from src.dax.mdx_calc_members import plan_aggregate_requeried, build_requery_sql

    mdx = "WITH MEMBER [Measures].[Result] AS 'Sqr([Measures].[Sales])' MEMBER [Product].[Product].[Both] AS 'Aggregate({[Product].[Product].&[A], [Product].[Product].&[B]})' SELECT {[Measures].[Result]} ON 0, {[Product].[Product].Members, [Product].[Product].[Both]} ON 1 FROM [math_model]"
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    routed = _routed_mathematical_members(mdx, calcs)
    metadata = [{"name": "Sales", "default_agg": "sum"}]
    sql, _ = _mdx_to_sql(mdx, metadata, [{"name": "Product"}], model_slug="math_model", calc_members=calcs)
    rows = await mathematical_source.fetch(sql)
    specs = plan_aggregate_requeried(calcs, metadata, "math_model", ["Product"], rows, queried_measures={"Sales", "Result"}, mathematical_members=routed, mathematical_inputs=["Sales"])
    assert len(specs) == 1
    assert 'SQRT(' in build_requery_sql(specs[0])
    value = (await mathematical_source.fetch('SELECT SQRT(SUM("Sales")) AS "Result" FROM math_model'))[0]["Result"]
    results = {(specs[0].calc_name, "Result", specs[0].partition_key): value}
    evaluated = evaluate_calc_members(calcs, rows, ["Sales", "Result"], ["Product"], metadata, results)
    assert float(next(row for row in evaluated if row["Product"] == "Both")["Result"]) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize('reference', ['Sales', 'sales', 'sAlEs'])
async def test_custom_group_math_resolves_input_case_through_execute(monkeypatch, mathematical_source, reference):
    """Bug-12539: Execute must re-query the canonical operand for every spelling."""
    from defusedxml import ElementTree as ET
    from xml.sax.saxutils import escape
    from src.dax import xmla_server

    xmla_server._remember_model_slug('math-model', {'slug': 'math_model'})
    async def resolve(*args, **kwargs):
        return 'math-model', 'math-project', {'id': 'report-persona'}, None
    async def measures(*args, **kwargs):
        return [{'id': 'sales', 'name': 'Sales', 'default_agg': 'sum'}]
    async def dimensions(*args, **kwargs):
        return [{'id': 'product', 'name': 'Product'}]
    async def empty(*args, **kwargs):
        return []
    async def models(*args, **kwargs):
        return [{'id': 'math-model', 'slug': 'math_model'}]
    async def freshness(*args, **kwargs):
        return None
    async def members(*args, **kwargs):
        return {'members': [{'value': 'A'}, {'value': 'B'}], 'complete': True,
                'executed_deployed_version_id': 'v1', 'executed_deploy_epoch': 1}

    statements = []
    async def execute(sql, **request):
        assert request['persona_id'] == 'report-persona'
        statements.append(sql)
        # This gateway-only fixture supplies the declared SUM measure's model
        # contract at the owner seam. The router's actual completed-value bind
        # and source rewrite are exercised in its own native-request tests.
        import sqlglot
        from sqlglot import exp

        tree = sqlglot.parse_one(sql, read='postgres')
        for select in tree.find_all(exp.Select):
            if select.args.get('group') is not None:
                select.set('expressions', [exp.alias_(exp.Sum(this=item.copy()), item.name, quoted=True)
                                          if isinstance(item, exp.Column) and item.name == 'Sales' else item
                                          for item in select.expressions])
        rows = await mathematical_source.fetch(tree.sql(dialect='postgres'))
        return {'columns': list(rows[0]) if rows else [], 'rows': rows,
                'executed_deployed_version_id': 'v1', 'executed_deploy_epoch': 1,
                'truncated': False}
    for name, function in {
        '_resolve_model_id': resolve, 'get_model_measures': measures,
        'get_model_dimensions': dimensions, 'get_model_hierarchies': empty,
        'get_model_named_sets': empty, 'get_model_parameters': empty,
        'get_model_kpis': empty, 'list_all_models_for_tenant': models,
        '_cube_last_data_update': freshness, 'get_dimension_members': members,
        'execute_query': execute,
    }.items():
        monkeypatch.setattr(xmla_server, name, function)
    statement = (
        f"WITH MEMBER [Measures].[Result] AS 'Sqr([Measures].[{reference}])' "
        "MEMBER [Product].[Product].[Both] AS "
        "'Aggregate({[Product].[Product].&[A], [Product].[Product].&[B]})' "
        "SELECT {[Measures].[Result]} ON 0, "
        "{[Product].[Product].[Both]} ON 1 FROM [math_model]"
    )
    method = ET.fromstring(
        '<Execute xmlns="urn:schemas-microsoft-com:xml-analysis">'
        f'<Command><Statement>{escape(statement)}</Statement></Command>'
        '<Properties><PropertyList><Catalog>math_model</Catalog></PropertyList></Properties></Execute>'
    )
    response = await xmla_server._handle_execute(method, tenant_slug='demo', jwt_token='test-token')
    body = response.body.decode()
    assert 'Fault' not in body, body
    values = [float(node.text) for node in ET.fromstring(body).iter()
              if node.tag.endswith('Value') and node.text]
    assert values == [5.0]
    assert len(statements) >= 2


@pytest.mark.asyncio
@pytest.mark.parametrize("expression,expected", [
    ("Sqr([Measures].[Sales])", 5),
    ("Power([Measures].[Sales], 2)", 625),
    ("[Measures].[Sales] ^ 2", 625),
    ("2 ^ 3 ^ 2", 64),
    ("2 ^ (3 ^ 2)", 512),
    ("-2 ^ 2", -4),
    ("2 ^ -2", 0.25),
    ("Acosd(0)", 90),
    ("Cbrt(-64)", -4),
    ("Gamma(6)", 120),
    ("Log(1)", 0),
    ("Rnd()", None),
])
async def test_native_excel_mathematical_members_are_calculated_by_the_source(expression, expected):
    import asyncpg
    from shared.source_executor import SourceConnection
    from src.dax.xmla_server import _mdx_to_sql

    dsn = os.environ.get("TESSALLITE_MATH_TEST_DSN")
    if not dsn:
        pytest.skip("TESSALLITE_MATH_TEST_DSN must name an isolated PostgreSQL fixture")
    mdx = (
        "WITH MEMBER [Measures].[Result] AS '" + expression + "' "
        "SELECT {[Measures].[Result]} ON 0 FROM [math_model]"
    )
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    assert calcs[0].calc_type == "governed_math"
    sql, protocol = _mdx_to_sql(
        mdx, [{"name": "Sales", "default_agg": "sum"}], [],
        model_slug="math_model", calc_members=calcs,
    )
    assert protocol == "jdbc"
    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute('CREATE TEMP TABLE math_model("Sales" numeric)')
        await connection.execute("INSERT INTO math_model VALUES (25)")
        rows = await SourceConnection(connection, "postgresql").fetch(sql)
        returned = rows[0]["Result"]
        evaluated = evaluate_calc_members(calcs, rows, list(rows[0]), [])
        assert evaluated[0]["Result"] == returned
        if expected is None:
            assert 0 <= returned < 1
        else:
            assert float(returned) == pytest.approx(expected)
    finally:
        await connection.close()


def test_native_mathematical_member_requires_a_governed_result():
    calc = CalcMember(name="Result", expression="Sqr([Measures].[Sales])", calc_type="governed_math")
    with pytest.raises(ValueError, match="governed query result"):
        evaluate_calc_members([calc], [{"Sales": 25}], ["Sales"], [])


# ---------------------------------------------------------------------------
# D.1 — WITH MEMBER expression parsing
# ---------------------------------------------------------------------------

def test_simple_addition():
    mdx = '''WITH
MEMBER [Measures].[Total] AS
  [Measures].[Revenue] + [Measures].[Profit]
SELECT {[Measures].[Total]} ON COLUMNS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)
    assert len(calcs) == 1
    assert calcs[0].name == "Total"
    assert calcs[0].calc_type == "arithmetic"


def test_division_with_zero_denominator():
    mdx = '''WITH
MEMBER [Measures].[Margin] AS
  [Measures].[Profit] / [Measures].[Revenue]
SELECT {[Measures].[Margin]} ON COLUMNS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)

    rows = [
        {"Revenue": 1000, "Profit": 200},
        {"Revenue": 0, "Profit": 50},
    ]
    evaluate_calc_members(calcs, rows, ["Revenue", "Profit"], [])
    assert rows[0]["Margin"] == pytest.approx(0.2)
    assert rows[1]["Margin"] is None


def test_iif_conditional():
    mdx = '''WITH
MEMBER [Measures].[Adjusted] AS
  IIF([Measures].[Amount] > 0, [Measures].[Amount], 0)
SELECT {[Measures].[Adjusted]} ON COLUMNS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)
    assert calcs[0].calc_type == "arithmetic"

    rows = [
        {"Region": "A", "Amount": 100},
        {"Region": "B", "Amount": -50},
        {"Region": "C", "Amount": 0},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], ["Region"])
    assert rows[0]["Adjusted"] == pytest.approx(100.0)
    assert rows[1]["Adjusted"] == pytest.approx(0.0)
    assert rows[2]["Adjusted"] == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("amount", "expected"),
    [(100, 100.0), (0, 0.0), (None, 77.0)],
)
def test_bug10684_isempty_distinguishes_zero_from_null(amount, expected):
    mdx = (
        "WITH MEMBER [Measures].[Result] AS "
        "'IIF(IsEmpty([Measures].[Amount]), 77, [Measures].[Amount])' "
        "SELECT {[Measures].[Result]} ON 0 FROM [demo]"
    )
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)
    rows = [{"Amount": amount}]

    evaluate_calc_members(calcs, rows, ["Amount"], [])

    assert rows[0]["Result"] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("[Measures].[Sales] - [Measures].[Cost] / [Measures].[Units]", 90.0),
        ("([Measures].[Sales] - [Measures].[Cost]) / [Measures].[Units]", 40.0),
    ],
)
def test_bug10686_precedence_keeps_ordinary_calculations_arithmetic(
    expression, expected,
):
    mdx = (
        "WITH MEMBER [Measures].[Result] AS '" + expression + "' "
        "SELECT {[Measures].[Result]} ON 0 FROM [demo]"
    )
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)
    rows = [{"Sales": 100, "Cost": 20, "Units": 2}]

    assert calcs[0].calc_type == "arithmetic"
    evaluate_calc_members(calcs, rows, ["Sales", "Cost", "Units"], [])
    assert rows[0]["Result"] == pytest.approx(expected)


def test_bug10684_isempty_with_unsupported_operand_is_refused():
    calc = CalcMember(
        name="BadCondition",
        expression=(
            "IIF(IsEmpty(UnsupportedPredicate([Measures].[Amount])), 1, 0)"
        ),
        calc_type="arithmetic",
    )
    with pytest.raises(ValueError, match=r"IsEmpty\(\)"):
        evaluate_calc_members([calc], [{"Amount": 1}], ["Amount"], [])


# ---------------------------------------------------------------------------
# D.2 — Expression evaluation
# ---------------------------------------------------------------------------

def test_three_measure_expression():
    mdx = '''WITH
MEMBER [Measures].[Net] AS
  [Measures].[Revenue] - [Measures].[Cost] - [Measures].[Tax]
SELECT {[Measures].[Net]} ON COLUMNS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)

    rows = [
        {"Revenue": 1000, "Cost": 600, "Tax": 100},
        {"Revenue": 500, "Cost": 200, "Tax": 50},
    ]
    evaluate_calc_members(calcs, rows, ["Revenue", "Cost", "Tax"], [])
    assert rows[0]["Net"] == pytest.approx(300.0)
    assert rows[1]["Net"] == pytest.approx(250.0)


def test_arithmetic_preserves_multiplication_precedence():
    calcs = [CalcMember(
        name="Adjusted",
        expression="[Measures].[Revenue] + [Measures].[Profit] * 2",
        calc_type="arithmetic",
    )]
    rows = [{"Revenue": 100, "Profit": 20}]
    evaluate_calc_members(calcs, rows, ["Revenue", "Profit"], [])
    assert rows[0]["Adjusted"] == pytest.approx(140.0)


def test_numeric_literal_multiplication():
    mdx = '''WITH
MEMBER [Measures].[Projected] AS
  [Measures].[Amount] * 1.1
SELECT {[Measures].[Projected]} ON COLUMNS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)

    rows = [
        {"Amount": 100},
        {"Amount": 200},
    ]
    evaluate_calc_members(calcs, rows, ["Amount"], [])
    assert rows[0]["Projected"] == pytest.approx(110.0)
    assert rows[1]["Projected"] == pytest.approx(220.0)


def test_an_empty_operand_counts_as_zero_and_two_give_empty():
    """Bug-10843 (owner rule 2026-10-06, Microsoft MDX): was
    ``test_null_propagation``, which pinned blank for one empty operand."""
    mdx = '''WITH
MEMBER [Measures].[Sum] AS
  [Measures].[A] + [Measures].[B]
SELECT {[Measures].[Sum]} ON COLUMNS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)

    rows = [
        {"A": 100, "B": 200},
        {"A": None, "B": 200},
        {"A": 100, "B": None},
        {"A": None, "B": None},
    ]
    evaluate_calc_members(calcs, rows, ["A", "B"], [])
    assert rows[0]["Sum"] == pytest.approx(300.0)
    assert rows[1]["Sum"] == pytest.approx(200.0)
    assert rows[2]["Sum"] == pytest.approx(100.0)
    assert rows[3]["Sum"] is None


# ---------------------------------------------------------------------------
# D.3 — Response builder integration (via calc member injection)
# ---------------------------------------------------------------------------

def test_calculated_field_combined_with_show_values_as():
    from src.dax.mdx_calc_members import CalcMember
    calcs = [
        CalcMember(
            name="Margin",
            expression="[Measures].[Profit] / [Measures].[Revenue]",
            calc_type="arithmetic",
            base_measure="Profit",
        ),
        CalcMember(
            name="Pct",
            expression="[Measures].[Revenue] / ([Measures].[Revenue], [R].[(All)])",
            calc_type="pct_grand_total",
            base_measure="Revenue",
        ),
    ]
    rows = [
        {"Region": "A", "Revenue": 600, "Profit": 120},
        {"Region": "B", "Revenue": 400, "Profit": 100},
    ]
    evaluate_calc_members(calcs, rows, ["Revenue", "Profit"], ["Region"])
    assert rows[0]["Margin"] == pytest.approx(0.2)
    assert rows[1]["Margin"] == pytest.approx(0.25)
    assert rows[0]["Pct"] == pytest.approx(0.6)
    assert rows[1]["Pct"] == pytest.approx(0.4)


# ---------------------------------------------------------------------------
# D.4 — Edge cases
# ---------------------------------------------------------------------------

def test_format_string_on_calculated_field():
    mdx = '''WITH
MEMBER [Measures].[Margin Pct] AS
  [Measures].[Profit] / [Measures].[Revenue],
  FORMAT_STRING = "0.00%"
SELECT {[Measures].[Margin Pct]} ON COLUMNS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)
    assert calcs[0].format_string == "0.00%"


def test_subtraction_expression():
    mdx = '''WITH
MEMBER [Measures].[Diff] AS
  [Measures].[Budget] - [Measures].[Actual]
SELECT {[Measures].[Diff]} ON COLUMNS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)

    rows = [{"Budget": 500, "Actual": 300}]
    evaluate_calc_members(calcs, rows, ["Budget", "Actual"], [])
    assert rows[0]["Diff"] == pytest.approx(200.0)


# ---------------------------------------------------------------------------
# D.4b — Parenthesized operands
# ---------------------------------------------------------------------------

def test_parenthesized_operands_addition():
    """([Measures].[A]) + ([Measures].[B]) must not strip mismatched parens."""
    calcs = [CalcMember(
        name="Total",
        expression="([Measures].[Revenue]) + ([Measures].[Cost])",
        calc_type="arithmetic",
    )]
    rows = [{"Revenue": 600, "Cost": 400}]
    evaluate_calc_members(calcs, rows, ["Revenue", "Cost"], [])
    assert rows[0]["Total"] == pytest.approx(1000.0)


def test_parenthesized_sub_expression_division():
    """([Measures].[A] + [Measures].[B]) / [Measures].[C] must evaluate."""
    calcs = [CalcMember(
        name="Ratio",
        expression="([Measures].[Revenue] + [Measures].[Cost]) / [Measures].[Units]",
        calc_type="arithmetic",
    )]
    rows = [{"Revenue": 600, "Cost": 400, "Units": 100}]
    evaluate_calc_members(calcs, rows, ["Revenue", "Cost", "Units"], [])
    assert rows[0]["Ratio"] == pytest.approx(10.0)


def test_true_outer_parens_still_stripped():
    """Balanced outer parens wrapping a full expression are still stripped."""
    calcs = [CalcMember(
        name="Doubled",
        expression="([Measures].[Revenue] * 2)",
        calc_type="arithmetic",
    )]
    rows = [{"Revenue": 500}]
    evaluate_calc_members(calcs, rows, ["Revenue"], [])
    assert rows[0]["Doubled"] == pytest.approx(1000.0)


def test_unary_negative_multiply():
    """[Measures].[Amount] * -1 must negate the value."""
    calcs = [CalcMember(
        name="Negated",
        expression="[Measures].[Revenue] * -1",
        calc_type="arithmetic",
    )]
    rows = [{"Revenue": 500}]
    evaluate_calc_members(calcs, rows, ["Revenue"], [])
    assert rows[0]["Negated"] == pytest.approx(-500.0)


def test_unary_negative_divide():
    """[Measures].[Amount] / -2 must divide by negative."""
    calcs = [CalcMember(
        name="Half",
        expression="[Measures].[Revenue] / -2",
        calc_type="arithmetic",
    )]
    rows = [{"Revenue": 600}]
    evaluate_calc_members(calcs, rows, ["Revenue"], [])
    assert rows[0]["Half"] == pytest.approx(-300.0)


def test_unary_negative_add():
    """[Measures].[Amount] + -10 must subtract 10."""
    calcs = [CalcMember(
        name="Adjusted",
        expression="[Measures].[Revenue] + -10",
        calc_type="arithmetic",
    )]
    rows = [{"Revenue": 500}]
    evaluate_calc_members(calcs, rows, ["Revenue"], [])
    assert rows[0]["Adjusted"] == pytest.approx(490.0)


def test_bug6071_leading_unary_minus_on_measure():
    """Bug-6071: `-[Measures].[X]` (leading unary minus on a MEASURE reference)
    must negate the measure, not evaluate to blank. A pure numeric sign like
    `-5` was already handled; the measure-reference case fell through to the
    None fallback."""
    calcs = [CalcMember(
        name="Neg",
        expression="-[Measures].[Revenue]",
        calc_type="arithmetic",
    )]
    rows = [{"Revenue": 500}]
    evaluate_calc_members(calcs, rows, ["Revenue"], [])
    assert rows[0]["Neg"] == pytest.approx(-500.0)


def test_bug6071_leading_unary_minus_on_parenthesised_sum():
    """`-([Measures].[A] + [Measures].[B])` negates the whole sub-expression."""
    calcs = [CalcMember(
        name="NegSum",
        expression="-([Measures].[Revenue] + [Measures].[Cost])",
        calc_type="arithmetic",
    )]
    rows = [{"Revenue": 600, "Cost": 400}]
    evaluate_calc_members(calcs, rows, ["Revenue", "Cost"], [])
    assert rows[0]["NegSum"] == pytest.approx(-1000.0)


def test_bug6071_unary_minus_measure_null_propagates():
    """A negated NULL measure stays NULL (not 0), preserving NULL semantics."""
    calcs = [CalcMember(
        name="Neg",
        expression="-[Measures].[Revenue]",
        calc_type="arithmetic",
    )]
    rows = [{"Revenue": None}]
    evaluate_calc_members(calcs, rows, ["Revenue"], [])
    assert rows[0]["Neg"] is None


# ---------------------------------------------------------------------------
# D.5 — SOLVE_ORDER
# ---------------------------------------------------------------------------

def test_solve_order_parsed_from_properties():
    mdx = '''WITH
MEMBER [Measures].[Calc1] AS
  [Measures].[Revenue] * 2,
  SOLVE_ORDER = 10
MEMBER [Measures].[Calc2] AS
  [Measures].[Cost] * 3,
  SOLVE_ORDER = 5
SELECT {[Measures].[Calc1], [Measures].[Calc2]} ON COLUMNS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)
    by_name = {c.name: c for c in calcs}
    assert by_name["Calc1"].solve_order == 10
    assert by_name["Calc2"].solve_order == 5


def test_solve_order_default_is_zero():
    mdx = '''WITH
MEMBER [Measures].[NoOrder] AS
  [Measures].[Revenue] + 1
SELECT {[Measures].[NoOrder]} ON COLUMNS
FROM [demo]'''
    parsed = parse_mdx(mdx)
    calcs = parse_calc_members(parsed.with_members)
    assert calcs[0].solve_order == 0


def test_solve_order_determines_independent_member_evaluation_order():
    """Two independent calc members should evaluate in solve_order order."""
    from src.dax.mdx_calc_members import _check_circular_references

    calcs = [
        CalcMember(name="High", expression="[Measures].[Revenue] * 2",
                   calc_type="arithmetic", base_measure="Revenue", solve_order=100),
        CalcMember(name="Low", expression="[Measures].[Cost] + 1",
                   calc_type="arithmetic", base_measure="Cost", solve_order=1),
    ]
    ordered = _check_circular_references(calcs)
    names = [c.name for c in ordered]
    assert names.index("Low") < names.index("High")


def test_solve_order_does_not_override_dependency():
    """A member depending on another must evaluate after it, regardless of solve_order."""
    from src.dax.mdx_calc_members import _check_circular_references

    calcs = [
        CalcMember(name="Base", expression="[Measures].[Revenue] * 2",
                   calc_type="arithmetic", base_measure="Revenue", solve_order=999),
        CalcMember(name="Derived", expression="[Measures].[Base] + 1",
                   calc_type="arithmetic", base_measure="Base", solve_order=1),
    ]
    ordered = _check_circular_references(calcs)
    names = [c.name for c in ordered]
    assert names.index("Base") < names.index("Derived")

@pytest.mark.parametrize("expression", [
    "25 % 6", "25 % 6 * 2", "25 * 6 % 7", "25 % 6 + 2", "25 % (6 + 2)",
    "[Measures].[Sales] % 6", "25 % [Measures].[Sales]",
])
def test_native_modulo_reaches_governed_mathematical_sql(expression):
    from sqlglot import exp, parse_one
    from src.dax.mdx_mathematical_sql import mathematical_member_sql, requires_mathematical_routing
    from src.dax.ts_mdx_parser import parse_mdx_calc_expression
    from src.dax.xmla_server import _mdx_to_sql

    root = parse_mdx_calc_expression(expression)
    assert root is not None
    assert any(node.kind == "binary" and node.name == "%" for node in root.walk())
    assert requires_mathematical_routing(expression)
    assert parse_one(mathematical_member_sql(expression, {"sales": 'SUM("Sales")'}), read="postgres").find(exp.Mod)
    mdx = ("WITH MEMBER [Measures].[Remainder] AS '" + expression
           + "' SELECT {[Measures].[Remainder]} ON 0 FROM [math_model]")
    members = parse_calc_members(parse_mdx(mdx).with_members)
    sql, protocol = _mdx_to_sql(
        mdx, [{"name": "Sales", "default_agg": "sum"}], [],
        model_slug="math_model", calc_members=members,
    )
    assert protocol == "jdbc"
    tree = parse_one(sql, read="postgres")
    assert tree.find(exp.Mod) is not None
    assert any(table.name == "math_model" for table in tree.find_all(exp.Table))


@pytest.mark.parametrize("expression,operator,left_operator,right_operator", [
    ("25 % 6 * 2", "*", "%", None),
    ("25 * 6 % 7", "%", "*", None),
    ("25 % 6 + 2", "+", "%", None),
    ("25 + 6 % 2", "+", None, "%"),
])
def test_native_modulo_has_left_associative_multiplicative_precedence(
    expression, operator, left_operator, right_operator,
):
    from src.dax.ts_mdx_parser import parse_mdx_calc_expression

    root = parse_mdx_calc_expression(expression)
    assert root is not None and root.kind == "binary" and root.name == operator
    if left_operator:
        assert root.items[0].name == left_operator
    if right_operator:
        assert root.items[1].name == right_operator


@pytest.mark.asyncio
@pytest.mark.parametrize("expression,expected", [
    ("25 % 6", 1),
    ("25 % 6 * 2", 2),
    ("25 * 6 % 7", 3),
    ("25 % (6 + 2)", 1),
    ("25 % 0", None),
    ("NULL % 6", 0),
    ("25 % NULL", None),
    ("NULL % NULL", None),
])
async def test_native_modulo_source_value_and_xmla_cells(mathematical_source, expression, expected):
    import xml.etree.ElementTree as ET
    from src.dax.xmla_server import _mdx_to_sql
    from src.dax.mdx_execute import build_real_execute_response

    mdx = ("WITH MEMBER [Measures].[Remainder] AS '" + expression
           + "' SELECT {[Measures].[Remainder]} ON 0 FROM [math_model]")
    members = parse_calc_members(parse_mdx(mdx).with_members)
    sql, protocol = _mdx_to_sql(mdx, [], [], model_slug="math_model", calc_members=members)
    assert protocol == "jdbc"
    rows = await mathematical_source.fetch(sql)
    value = rows[0]["Remainder"]
    assert value is None if expected is None else float(value) == expected
    response = build_real_execute_response(
        mdx=mdx, catalog="math_model", columns=["Remainder"], rows=rows,
        measures_meta=[], dimensions_meta=[],
    )
    root = ET.fromstring(response)
    ns = "{urn:schemas-microsoft-com:xml-analysis:mddataset}"
    values = [cell.findtext(f"{ns}Value") for cell in root.findall(f".//{ns}CellData/{ns}Cell")]
    if expected is None:
        assert not any(value not in (None, "") for value in values)
    else:
        assert [float(value) for value in values] == [expected]
