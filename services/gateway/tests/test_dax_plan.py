"""The DAX translator's governed statements and refusals (Bug-10554).

Replaces the tests of the retired flattened DAX parser and of Bug-5886 /
Bug-5887 / Bug-10682 (TREATAS applied, never dropped; no base measure in
place of a missing period measure; a ROW never answers part of its pairs):
each is asserted on the statements the planner sends to the query router and
on the answer, with SQLite standing in for the source. Shapes against the
Analysis Services engine are in test_dax_reference_answers.py.
"""
from __future__ import annotations

import asyncio
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import permutations
from uuid import uuid4

import pytest
import sqlglot
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.dax.dax_ast import comment_free_dax
from src.dax.dax_plan import plan_dax, plan_dax_bindings

MEASURES = [
    {"id": "m-revenue", "name": "Revenue", "default_agg": "sum"},
    {"id": "m-orders", "name": "Orders", "default_agg": "count"},
    {"id": "m-revenue-ytd", "name": "Revenue_ytd", "default_agg": "sum",
     "variant_kind": "ytd", "variant_of_measure_id": "m-revenue", "date_dimension_column_id": "c4"},
    {"id": "m-revenue-py", "name": "Revenue_py", "default_agg": "sum",
     "variant_kind": "prior_year", "variant_of_measure_id": "m-revenue", "date_dimension_column_id": "c4"},
]
DIMENSIONS = [{"id": f"d{i}", "name": n, "data_type": "varchar", "source_column_id": f"c{i}"}
              for i, n in enumerate(["Country", "Region", "Status", "Year"])] + [
    {"id": "d4", "name": "Date", "data_type": "date", "source_column_id": "c4"}]
ROWS = [("DE", "EU", "Active", "2024", 10, 1), ("DE", "EU", "Closed", "2025", 20, 2),
        ("US", "NA", "Active", "2024", 30, 3), ("US", "NA", None, "2025", None, None)]


def _run(dax: str, measures=MEASURES, rows=ROWS, text_numbers=False, dimensions=DIMENSIONS, text_order=None,
         source_row_limit=None, hierarchies=None, rewrite=None, column_names=None):
    """Plan and answer *dax* over SQLite. ``text_numbers`` sends every number
    as the router does for NUMERIC columns: decimal text. ``text_order(db)``
    makes the router's verdict on the source's text order (Bug-13175).
    ``rewrite`` models query-router SQL rewrites before executing the statement."""
    db = sqlite3.connect(":memory:")
    db.execute('CREATE TABLE demo ("Country" TEXT, "Region" TEXT, "Status" TEXT, "Year" TEXT, '
               '"Revenue" REAL, "Orders" INTEGER, "Revenue_ytd" REAL, "Revenue_py" REAL)')
    db.executemany("INSERT INTO demo VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   [r + (r[4], r[4]) for r in rows])
    for old, new in (column_names or {}).items():
        db.execute(f'ALTER TABLE demo RENAME COLUMN "{old}" TO "{new}"')
    seen: list[str] = []

    def _router(value):
        if text_numbers and isinstance(value, (int, float)) and not isinstance(value, bool):
            return f"{value:.9f}"
        return value

    async def execute(sql):
        seen.append(sql)
        if rewrite is not None:
            sql = rewrite(sql)
        cursor = db.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
        names = [d[0] for d in cursor.description]
        if source_row_limit is None:
            result = cursor.fetchall()
        else:
            result = cursor.fetchmany(source_row_limit + 1)
            if len(result) > source_row_limit:
                raise ValueError(f"Source result exceeds {source_row_limit} rows")
        return [dict(zip(names, map(_router, row))) for row in result]

    plan = plan_dax(dax, table_name="Sales", measures_meta=measures, dimensions_meta=dimensions,
                    hierarchy_meta=hierarchies, model_slug="demo",
                    text_order=text_order and text_order(db))
    rows = asyncio.run(plan.answer(execute))
    return plan, rows, seen


def _proven(asked):
    """A router that has proven the source orders text as DAX does."""
    async def text_order(sql, fields):
        asked.append(fields)
        return True
    return lambda _db=None: text_order


def _typed_dimensions(**types):
    """DIMENSIONS with the named columns declared as *types*."""
    return [{**d, "data_type": types.get(d["name"], d["data_type"])} for d in DIMENSIONS]


def test_summarizecolumns_groups_and_aggregates():
    plan, rows, seen = _run('EVALUATE SUMMARIZECOLUMNS(Sales[Country], "Revenue", SUM(Sales[Revenue]))')
    assert seen == ['SELECT "Country", SUM("Revenue") AS "__b0" FROM "demo" GROUP BY "Country"']
    assert plan.columns() == [("Sales[Country]", "string"), ("[Revenue]", "double")]
    assert sorted((r["Sales[Country]"], r["[Revenue]"]) for r in rows) == [("DE", 30), ("US", 30)]


def test_saved_dax_plans_all_reads_and_omits_comments():
    authored = '''// Author's worksheet
DEFINE MEASURE Sales[Extra] = SUM(Sales[Orders])
EVALUATE SUMMARIZECOLUMNS(Sales[Country], "Measure", SUM(Sales[Revenue]))
EVALUATE ROW("Year", "// measured", "Amount", SUM(Sales[Revenue]), "Scoped", ISFILTERED(Sales[Status]))'''
    dax = comment_free_dax(authored)
    assert "worksheet" not in dax and '"// measured"' in dax
    probes = plan_dax_bindings(
        dax, table_name="Sales", measures_meta=MEASURES, dimensions_meta=DIMENSIONS,
        hierarchy_meta=[], model_slug="demo",
    )
    columns = [
        {column.name for column in sqlglot.parse_one(probe, read="postgres").find_all(sqlglot.exp.Column)}
        for probe in probes
    ]
    assert {"Country", "Revenue"} in columns
    assert {"Revenue"} in columns
    assert {"Orders"} in columns
    assert {"Status"} in columns


async def test_saved_dax_binding_returns_only_queries_allowed_for_the_recipient(monkeypatch):
    from src import router_client
    from src.dax import xmla_server

    model, project, version, persona = (str(uuid4()) for _ in range(4))
    hierarchies = [{
        "name": "Country",
        "levels": [{"name": "Year", "key_attribute_id": "c3", "key_attribute_source": "physical_column"}],
    }]
    monkeypatch.setattr(xmla_server, "_tenant_from_jwt", lambda _token: "tenant")

    async def models(*_args):
        return [{"id": model, "slug": "demo", "display_name": "Sales", "deployed_version_id": version}]

    async def metadata(*, persona_id, **_kwargs):
        assert persona_id == persona
        return MEASURES, DIMENSIONS, hierarchies

    async def surface(*_args, **_kwargs):
        return {"dimensions": {dimension["id"] for dimension in DIMENSIONS}}

    async def binds(_model, probes, _token, *, persona_id, **_kwargs):
        # Simulate the router's compiled persona surface for the recipient.
        fields = {
            column.name for probe in probes
            for column in sqlglot.parse_one(probe, read="postgres").find_all(sqlglot.exp.Column)
        }
        return persona_id == persona and fields <= {"Revenue", "Year", "StoreKey"}

    async def join_keys(_model, probes, _token, *, persona_id, deployed_version_id):
        fields = {
            column.name for probe in probes
            for column in sqlglot.parse_one(probe, read="postgres").find_all(sqlglot.exp.Column)
        }
        if (persona_id, deployed_version_id) == (persona, version) and "storekey" in fields:
            return [{"id": "store", "kind": "dimension", "name": "StoreKey", "data_type": "integer"}]
        return []

    monkeypatch.setattr(router_client, "list_models_for_project", models)
    monkeypatch.setattr(router_client, "bind_query_statements", binds)
    monkeypatch.setattr(xmla_server, "bound_join_key_fields", join_keys)
    monkeypatch.setattr(xmla_server, "list_all_models_for_tenant", models)
    monkeypatch.setattr(xmla_server, "_load_model_metadata_cached", metadata)
    monkeypatch.setattr(xmla_server, "get_model_field_surface", surface)
    app = FastAPI()
    app.include_router(xmla_server.router, prefix="/api/v1")
    visible = 'EVALUATE ROW("Revenue", [Revenue])'
    hierarchy = "EVALUATE VALUES('Country (Hierarchy)'[Year])"
    join_key = "EVALUATE VALUES(Sales[StoreKey])"
    withheld = 'EVALUATE ROW("Orders", [Orders])'
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://gateway") as client:
        response = await client.post("/api/v1/saved-dax/bind", headers={"Authorization": "Bearer recipient"}, json={
            "model_id": model, "project_id": project, "deployed_version_id": version, "persona_id": persona,
            "statements": ["// worksheet note\n" + visible, hierarchy, join_key, withheld],
        })

    assert response.status_code == 200
    opened, opened_hierarchy, opened_join_key, denied = response.json()
    assert opened.strip() == visible and opened_hierarchy == hierarchy and opened_join_key == join_key
    assert denied is None

    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.execute('CREATE TABLE demo ("Year" TEXT)')
        db.execute("INSERT INTO demo VALUES ('2026')")

        async def execute(sql, *, model_id, jwt_token, persona_id, **_kwargs):
            assert (model_id, jwt_token, persona_id) == (model, "recipient", persona)
            query = sqlglot.transpile(sql, read="postgres", write="sqlite")[0]
            return {"rows": [dict(row) for row in db.execute(query)]}

        result = await xmla_server._dax_answer(
            opened_hierarchy, execute_query_fn=execute, model_id=model, tenant_slug="tenant",
            jwt_token="recipient", persona_id=persona, include_hidden=False,
            measures_meta=MEASURES, dimensions_meta=DIMENSIONS, hierarchy_defs=hierarchies,
            model_slug="demo", session_id="session",
        )
    assert result.status_code == 200
    rows = ET.fromstring(result.body).findall(".//{urn:schemas-microsoft-com:xml-analysis:rowset}row")
    assert [[cell.text for cell in row] for row in rows] == [["2026"]], result.body.decode()


def test_summarizecolumns_filter_table_is_a_where():
    _plan, rows, seen = _run(
        'EVALUATE SUMMARIZECOLUMNS(Sales[Country], '
        'FILTER(VALUES(Sales[Status]), Sales[Status] = "Active"), "Revenue", [Revenue])'
    )
    assert "WHERE LOWER(\"Status\") = LOWER('Active')" in seen[0]  # case-insensitive (answer 12)
    assert sorted(r["[Revenue]"] for r in rows) == [10, 30]


def test_an_all_filter_table_adds_no_filter():
    _plan, _rows, seen = _run('EVALUATE SUMMARIZECOLUMNS(Sales[Country], ALL(Sales[Status]), "Revenue", [Revenue])')
    assert "WHERE" not in seen[0]


def test_allselected_is_refused():
    with pytest.raises(ValueError, match="Unsupported DAX filter"):
        _run('EVALUATE SUMMARIZECOLUMNS(Sales[Country], ALLSELECTED(Sales), "Revenue", [Revenue])')


def test_summarize_keeps_rows_with_blank_measures():
    _plan, rows, _seen = _run('EVALUATE SUMMARIZE(Sales, Sales[Status], "Revenue", [Revenue])')
    assert sorted((r["Sales[Status]"] or "", r["[Revenue]"]) for r in rows) == [
        ("", None), ("Active", 40), ("Closed", 20)]


def test_row_keeps_every_name_position_and_aggregation():
    plan, rows, seen = _run(
        'EVALUATE ROW("First", [Revenue], "Orders", [Orders], "Again", [Revenue], '
        '"Average", AVERAGE(Sales[Revenue]))'
    )
    assert [f for f, _t in plan.columns()] == ["[First]", "[Orders]", "[Again]", "[Average]"]
    assert rows == [{"[First]": 60, "[Orders]": 3, "[Again]": 60, "[Average]": 20}]
    assert len(seen) == 1


@pytest.mark.parametrize("arguments", ['"A", [Revenue], "B"', '"A", [Revenue], "a", [Orders]'])
def test_row_with_incomplete_or_repeated_names_is_refused(arguments):
    with pytest.raises(ValueError, match="pairs|used twice"):
        _run("EVALUATE ROW(" + arguments + ")")


@pytest.mark.parametrize("expression, expected", [
    ("IF(TRUE(), 42, SQRT(-1))", 42),
    ("IF(FALSE(), SQRT(-1), 42)", 42),
    ("IF(FALSE(), SQRT(-1))", None),
    ("IF(BLANK(), SQRT(-1), 42)", 42),
    ("IF(COUNTROWS(countries) = 2, 42, SQRT(-1))", 42),
    ('IF(TRUE(), 42, COUNTROWS(ROW("bad", SQRT(-1))))', 42),
    ('IF(FALSE(), COUNTROWS(ROW("bad", SQRT(-1))), 42)', 42),
    ('IF(FALSE(), COUNTROWS(ROW("bad", SQRT(-1))))', None),
    ('IF(BLANK(), COUNTROWS(ROW("bad", SQRT(-1))), 42)', 42),
    ('IF(COUNTROWS(countries) = 2, COUNTROWS(countries), COUNTROWS(ROW("bad", SQRT(-1))))', 2),
    ('1 + IF(TRUE(), COUNTROWS(countries), COUNTROWS(ROW("bad", SQRT(-1))))', 3),
    ('IF(IF(TRUE(), COUNTROWS(countries), COUNTROWS(ROW("bad", SQRT(-1)))) = 2, 42, 0)', 42),
    ('IF(TRUE(), 42, countries)', 42),
])
def test_table_value_if_computes_only_selected_branch(expression, expected):
    _plan, rows, _seen = _run(
        'DEFINE VAR countries = VALUES(Sales[Country]) '
        f'EVALUATE ROW("v", {expression})'
    )
    assert rows == [{"[v]": expected}]


@pytest.mark.parametrize("unused", ['SQRT(-1)', 'COUNTROWS(ROW("bad", SQRT(-1)))'])
def test_table_value_if_selects_per_answered_row(unused):
    _plan, rows, _seen = _run(
        'EVALUATE SELECTCOLUMNS(VALUES(Sales[Country]), "v", '
        f'IF(Sales[Country] = "DE", 42, IF(Sales[Country] = "US", 84, {unused})))'
    )
    assert sorted(row["[v]"] for row in rows) == [42, 84]


@pytest.mark.parametrize("expression", [
    'IF(TRUE(), SQRT(-1), 42)',
    'IF(TRUE(), COUNTROWS(ROW("bad", SQRT(-1))), 42)',
    'IF(FALSE(), 42, COUNTROWS(ROW("bad", SQRT(-1))))',
])
def test_table_value_if_keeps_selected_branch_errors(expression):
    with pytest.raises(ValueError, match="SQRT.*negative"):
        _run(f'EVALUATE ROW("v", {expression})')


def test_table_value_if_validates_unselected_table_names_before_execution():
    with pytest.raises(ValueError, match="Missing"):
        _run('EVALUATE ROW("v", IF(TRUE(), 42, COUNTROWS(VALUES(Sales[Missing]))))')


def test_table_value_if_reads_only_selected_governed_tables_once():
    _plan, rows, seen = _run(
        'DEFINE VAR countries = VALUES(Sales[Country]) VAR statuses = VALUES(Sales[Status]) '
        'EVALUATE ROW("v", IF(COUNTROWS(countries) = 2, COUNTROWS(countries), COUNTROWS(statuses)), '
        '"again", COUNTROWS(countries))'
    )
    assert rows == [{"[v]": 2, "[again]": 2}]
    assert len(seen) == 1


def test_topn_orders_and_limits_in_the_source():
    asked = []
    _plan, rows, seen = _run(
        'EVALUATE TOPN(1, SUMMARIZECOLUMNS(Sales[Country], Sales[Year], "Revenue", [Revenue]), '
        '[Revenue], DESC, Sales[Country], ASC, Sales[Year], ASC)', text_order=_proven(asked),
    )
    assert seen[0].endswith('ORDER BY SUM("Revenue") DESC NULLS LAST, "Country" ASC NULLS FIRST, '
                            '"Year" ASC NULLS FIRST LIMIT 1')
    assert [r["[Revenue]"] for r in rows] == [30]
    assert asked == [["Country", "Year"]]


def test_topn_on_a_number_key_is_cut_by_the_source_without_asking():
    _plan, rows, seen = _run('EVALUATE TOPN(1, SUMMARIZECOLUMNS(Sales[Year], "Revenue", [Revenue]), '
                             'Sales[Year], DESC)', dimensions=_typed_dimensions(Year="integer"))
    assert seen[0].endswith('ORDER BY "Year" DESC NULLS LAST LIMIT 1')
    assert [r["Sales[Year]"] for r in rows] == [2025]


def _measured_text_order(db):
    """The router's verdict over this SQLite source: its measured text probes
    judged by the shared rule (constitution 4.17)."""
    from types import SimpleNamespace

    from shared.connection_behaviour import (
        PROFILE_CONFIG_KEY, PROFILE_VERSION, TEXT, normalise, orders_text_ignoring_case, probes_for,
    )

    def sqlite_values(node):
        # SQLite has no column list on a VALUES alias: the same rows as a UNION.
        if not isinstance(node, sqlglot.exp.Values):
            return node
        alias = node.args["alias"]
        names = [column.name for column in alias.columns]
        selects = [sqlglot.exp.select(*(sqlglot.exp.alias_(value.copy(), name) for value, name in
                                        zip(row.expressions, names))) for row in node.expressions]
        union = selects[0]
        for select in selects[1:]:
            union = sqlglot.exp.union(union, select, distinct=False)
        return sqlglot.exp.Subquery(this=union, alias=sqlglot.exp.TableAlias(this=alias.this.copy()))

    results = {}
    for probe in probes_for("postgresql"):
        if probe.family == TEXT:
            tree = sqlglot.parse_one(probe.sql, read="postgres").transform(sqlite_values)
            cursor = db.execute(tree.sql(dialect="sqlite"))
            names = [d[0] for d in cursor.description]
            results[probe.key] = normalise([dict(zip(names, row)) for row in cursor.fetchall()])
    source = SimpleNamespace(config={PROFILE_CONFIG_KEY: {"version": PROFILE_VERSION, "results": results}})

    async def text_order(sql, fields):
        return orders_text_ignoring_case(source)
    return text_order


_APPLES = [("DE", "EU", "apple", "2024", 1, 1), ("US", "NA", "Apple", "2024", 2, 1),
           ("FR", "EU", "Zebra", "2024", 3, 1)]


@pytest.mark.parametrize("text_order", [None, _measured_text_order])
@pytest.mark.parametrize(("direction", "statuses"), [("ASC", ["Apple", "apple"]), ("DESC", ["Zebra"])])
def test_topn_on_text_is_cut_as_dax_orders_text_when_the_source_orders_otherwise(text_order, direction, statuses):
    """Bug-13175: SQLite compares text by character code with case. Cut by
    the source, TOPN(1) returned [Apple] ascending and [apple] descending; DAX
    ignores case, so apple and Apple tie and Zebra is last."""
    _plan, rows, seen = _run(f'EVALUATE TOPN(1, SUMMARIZECOLUMNS(Sales[Status], "Revenue", [Revenue]), '
                             f'Sales[Status], {direction})', rows=_APPLES, text_order=text_order)
    assert sorted(r["Sales[Status]"] for r in rows) == sorted(statuses)
    assert all("LIMIT" not in sql for sql in seen)


@pytest.mark.parametrize("dax", ["SUMMARIZECOLUMNS(Sales[Country])", "EVALUATE GENERATEALL(Sales, Products)",
                                 'EVALUATE CALCULATE([Revenue], Sales[Region] = "West")'])
def test_statements_this_server_does_not_answer_are_refused(dax):
    with pytest.raises(ValueError):
        _run(dax)


def test_calculate_overrides_a_column_filter():
    _plan, rows, seen = _run(
        'EVALUATE SUMMARIZECOLUMNS(Sales[Country], "EU", CALCULATE([Revenue], Sales[Region] = "EU"))'
    )
    assert any("WHERE LOWER(\"Region\") = LOWER('EU')" in s and 'GROUP BY "Country"' in s for s in seen)
    assert sorted((r["Sales[Country]"], r["[EU]"]) for r in rows) == [("DE", 30)]


def test_calculate_all_removes_the_grouping_column():
    _plan, rows, seen = _run(
        'EVALUATE SUMMARIZECOLUMNS(Sales[Country], "Share", DIVIDE([Revenue], CALCULATE([Revenue], ALL(Sales[Country]))))'
    )
    assert 'SELECT SUM("Revenue") AS "__b0" FROM "demo"' in seen
    assert sorted((r["Sales[Country]"], r["[Share]"]) for r in rows) == [("DE", 0.5), ("US", 0.5)]


def test_nested_calculate_and_variables():
    _plan, rows, _seen = _run(
        'EVALUATE ROW("x", VAR r = CALCULATE(CALCULATE([Revenue], Sales[Status] = "Active"), '
        'Sales[Country] = "US") RETURN r * 2)'
    )
    assert rows == [{"[x]": 60.0}]


def test_query_variables_define_tables_and_filters():
    _plan, rows, _seen = _run(
        'DEFINE VAR __F = TREATAS({"DE"}, Sales[Country]) '
        'VAR __T = SUMMARIZECOLUMNS(Sales[Year], __F, "Revenue", [Revenue]) EVALUATE __T'
    )
    assert sorted((r["Sales[Year]"], r["[Revenue]"]) for r in rows) == [("2024", 10), ("2025", 20)]


def test_distinct_and_values_list_existing_values():
    for function in ("DISTINCT", "VALUES"):
        _plan, rows, seen = _run(f"EVALUATE {function}(Sales[Region])")
        assert seen == ['SELECT "Region" FROM "demo" GROUP BY "Region"']
        assert sorted(r["Sales[Region]"] for r in rows) == ["EU", "NA"]


def test_selectcolumns_and_addcolumns():
    _plan, rows, _seen = _run(
        'EVALUATE SELECTCOLUMNS(VALUES(Sales[Region]), "Area", Sales[Region], "Revenue", [Revenue])'
    )
    assert sorted((r["[Area]"], r["[Revenue]"]) for r in rows) == [("EU", 30), ("NA", 30)]
    _plan, rows, _seen = _run('EVALUATE ADDCOLUMNS(VALUES(Sales[Country]), "Orders", [Orders])')
    assert sorted((r["Sales[Country]"], r["[Orders]"]) for r in rows) == [("DE", 2), ("US", 1)]


def test_treatas_is_applied_as_a_filter():
    """Bug-5886: TREATAS used to be dropped; it now filters."""
    _plan, rows, seen = _run('EVALUATE ROW("v", CALCULATE([Revenue], TREATAS({"2024", "2025"}, Sales[Year])))')
    assert "\"Year\" IN ('2024', '2025')" in seen[0]
    assert rows == [{"[v]": 60}]


@pytest.mark.parametrize("dax, measure", [
    ('EVALUATE ROW("YTD", TOTALYTD([Revenue], Sales[Date]))', "Revenue_ytd"),
    ('EVALUATE ROW("LY", CALCULATE([Revenue], SAMEPERIODLASTYEAR(Sales[Date])))', "Revenue_py"),
    ('EVALUATE ROW("LY", CALCULATE([Revenue], DATEADD(Sales[Date], -1, YEAR)))', "Revenue_py"),
])
def test_time_intelligence_reads_the_model_variant(dax, measure):
    _plan, _rows, seen = _run(dax)
    assert f'SUM("{measure}")' in seen[0] and 'SUM("Revenue")' not in seen[0]


@pytest.mark.parametrize("declaration", ["date_label", "timestamp_code", "time"])
def test_time_intelligence_refuses_non_calendar_fields(declaration):
    dimensions = [*DIMENSIONS[:-1], dict(DIMENSIONS[-1], data_type=declaration)]
    with pytest.raises(ValueError, match="needs a date column"):
        _run('EVALUATE ROW("YTD", TOTALYTD([Revenue], Sales[Date]))', dimensions=dimensions)


@pytest.mark.asyncio
@pytest.mark.parametrize("date_source", ["physical", "uda", "logical"])
@pytest.mark.parametrize("expression,kind", [
    ("TOTALYTD([Revenue], Sales[{date}])", "ytd"),
    ("CALCULATE([Revenue], SAMEPERIODLASTYEAR(Sales[{date}]))", "prior_year"),
    ("CALCULATE([Revenue], DATEADD(Sales[{date}], -1, YEAR))", "prior_year"),
])
async def test_period_variant_matches_its_transported_date_identity(monkeypatch, date_source, expression, kind):
    """Bug-12532: real metadata carriers distinguish two declared date fields."""
    import uuid
    from datetime import datetime, timezone

    import httpx
    from shared.schemas.domains.dimensions_measures import DimensionResponse, MeasureResponse
    from src import router_client

    model, base, date_a, date_b = (uuid.uuid4() for _ in range(4))
    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    dimensions = [DimensionResponse(
        id=uuid.uuid4(), model_id=model, name=name, display_name=None,
        source_column_id=identity if date_source == "physical" else None,
        user_defined_attribute_id=identity if date_source == "uda" else None,
        is_backed_attribute=True if date_source == "logical" else None,
        is_time_dim=True, time_grain="date", data_type="date", created_at=stamp, updated_at=stamp,
    ).model_dump(mode="json") for name, identity in (("OrderDate", date_a), ("SettlementDate", date_b))]
    measure = dict(model_id=model, display_name=None, source_column_id=uuid.uuid4(),
                   measure_type="standard", expression=None, data_type="numeric", default_agg="sum",
                   is_additive=True, created_at=stamp, updated_at=stamp)
    date_fields = {
        "physical": {"date_dimension_column_id": date_a},
        "uda": {"date_dimension_uda_id": date_a},
        "logical": {"period_date_dimension_ids": [dimensions[0]["id"]], "period_date_known": True},
    }
    measures = [MeasureResponse(id=base, name="Revenue", **measure).model_dump(mode="json"),
                MeasureResponse(id=uuid.uuid4(), name="Revenue_period", variant_kind=kind,
                                variant_of_measure_id=base, **date_fields[date_source],
                                **measure).model_dump(mode="json")]

    def metadata(request):
        assert request.headers["Authorization"] == "Bearer original-caller"
        assert request.url.params["deployed_only"] == "true"
        return httpx.Response(200, json=measures if request.url.path.endswith("/measures") else dimensions)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(router_client.httpx, "AsyncClient", lambda **kwargs:
                        real_client(transport=httpx.MockTransport(metadata), **kwargs))
    transported_measures = await router_client.get_model_measures(str(model), "tenant", "original-caller", "project")
    transported_dimensions = await router_client.get_model_dimensions(str(model), "tenant", "original-caller", "project")

    def plan(date):
        return plan_dax('EVALUATE ROW("v", ' + expression.format(date=date) + ')',
                        table_name="Sales", measures_meta=transported_measures,
                        dimensions_meta=transported_dimensions, hierarchy_meta=[], model_slug="demo")

    with pytest.raises(ValueError, match="variant.*requested date"):
        plan("SettlementDate")
    seen = []

    async def execute(sql):
        seen.append(sql)
        return [{"__b0": 7}]

    assert await plan("OrderDate").answer(execute) == [{"[v]": 7}]
    assert len(seen) == 1 and 'SUM("Revenue_period")' in seen[0]


@pytest.mark.parametrize("dax", [
    'EVALUATE ROW("QTD", TOTALQTD([Revenue], Sales[Date]))',
    'EVALUATE ROW("PQ", CALCULATE([Revenue], DATEADD(Sales[Date], -1, QUARTER)))',
])
def test_a_missing_time_variant_is_refused(dax):
    """Bug-5887: never the base measure in place of a period measure."""
    with pytest.raises(ValueError, match="time-variant"):
        _run(dax)


def test_unknown_measure_and_column_are_refused():
    with pytest.raises(ValueError, match="Unknown DAX measure"):
        _run('EVALUATE ROW("x", [Missing])')
    with pytest.raises(ValueError, match="Unknown DAX column"):
        _run('EVALUATE SUMMARIZECOLUMNS(Sales[Missing], "x", [Revenue])')


def test_a_syntax_error_is_refused_with_its_position():
    with pytest.raises(ValueError, match="syntax error at line 1"):
        _run("EVALUATE SUMMARIZECOLUMNS(Sales[Country]")


def test_a_truncated_value_filter_list_is_refused(monkeypatch):
    monkeypatch.setattr("src.dax.dax_plan._MAX_FILTER_VALUES", 1)
    returned = []
    connect = sqlite3.connect

    class Cursor:
        def __init__(self, cursor):
            self.cursor = cursor
            self.description = cursor.description

        def fetchall(self):
            rows = self.cursor.fetchall()
            returned.append(len(rows))
            return rows

    class Connection:
        def __init__(self, *args, **kwargs):
            self.connection = connect(*args, **kwargs)

        def execute(self, sql):
            return Cursor(self.connection.execute(sql))

        def executemany(self, sql, rows):
            return self.connection.executemany(sql, rows)

    monkeypatch.setattr(sqlite3, "connect", Connection)
    with pytest.raises(ValueError, match="at most 1"):
        _run('DEFINE VAR __V = FILTER(KEEPFILTERS(SUMMARIZECOLUMNS(Sales[Country], "R", [Revenue])), [R] > 0) '
             'EVALUATE SUMMARIZECOLUMNS(Sales[Country], __V, "R", [Revenue])',
             rows=ROWS + [("FR", "EU", "Active", "2024", 40, 1)])
    assert returned == [2], "only the source cap+1 lookahead may be materialized"


@pytest.mark.parametrize("dax", [
    'EVALUATE SUMMARIZECOLUMNS(ROLLUPADDISSUBTOTAL(Sales[Country], "C", Sales[Year], "Y"), "v", [Revenue])',
    'DEFINE VAR f=FILTER(SUMMARIZECOLUMNS(Sales[Country], "v", [Revenue]), [v]>0) '
    'EVALUATE SUMMARIZECOLUMNS(Sales[Country], f, "v", [Revenue])',
    'EVALUATE ROW("v",[Revenue]) EVALUATE SUMMARIZECOLUMNS(Sales[Country], "v",[Revenue])',
    'DEFINE VAR t=SUMMARIZECOLUMNS(ROLLUPADDISSUBTOTAL(Sales[Country], "C", Sales[Year], "Y"), "v", [Revenue]) '
    'EVALUATE ROW("n",COUNTROWS(t))',
])
def test_complete_dax_request_is_admitted_before_any_source_call(monkeypatch, dax):
    from src.dax.dax_plan import plan_dax_batch
    from src.dax.tabular_model import CONFIG

    monkeypatch.setitem(CONFIG["dax"], "max_governed_statements", 1)
    submitted = []

    async def execute(sql):
        submitted.append(sql)
        return []

    async def answer():
        queries = plan_dax_batch(dax, table_name="Sales", measures_meta=MEASURES,
                                 dimensions_meta=DIMENSIONS, hierarchy_meta=[], model_slug="demo")
        for query in queries:
            await query.answer(execute)

    with pytest.raises(ValueError, match="too many governed statements"):
        asyncio.run(answer())
    assert submitted == []


def test_admitted_dax_statements_bound_concurrency_and_keep_answers(monkeypatch):
    from src.dax.tabular_model import CONFIG

    monkeypatch.setitem(CONFIG["dax"], "max_governed_statements", 3)
    monkeypatch.setitem(CONFIG["dax"], "max_parallel_statements", 2)
    dax = 'EVALUATE SUMMARIZECOLUMNS(ROLLUPADDISSUBTOTAL(Sales[Country], "C", Sales[Year], "Y"), "v", [Revenue])'
    _, expected, _ = _run(dax)
    db = sqlite3.connect(":memory:")
    db.execute('CREATE TABLE demo ("Country" TEXT,"Year" TEXT,"Revenue" REAL)')
    db.executemany('INSERT INTO demo VALUES (?,?,?)', [(row[0], row[3], row[4]) for row in ROWS])
    active = peak = 0
    submitted = []

    async def execute(sql):
        nonlocal active, peak
        submitted.append(sql)
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            cursor = db.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
            columns = [item[0] for item in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]
        finally:
            active -= 1

    query = plan_dax(dax, table_name="Sales", measures_meta=MEASURES,
                     dimensions_meta=DIMENSIONS, hierarchy_meta=[], model_slug="demo")
    try:
        assert asyncio.run(query.answer(execute)) == expected
        assert len(submitted) == 3 and peak == 2 and active == 0
        # A shared table in a batch is still read once, at a one-statement cap.
        from src.dax.dax_plan import plan_dax_batch

        monkeypatch.setitem(CONFIG["dax"], "max_governed_statements", 1)
        submitted.clear()
        queries = plan_dax_batch(
            'DEFINE VAR t=VALUES(Sales[Country]) EVALUATE ROW("n",COUNTROWS(t)) EVALUATE ROW("n",COUNTROWS(t))',
            table_name="Sales", measures_meta=MEASURES, dimensions_meta=DIMENSIONS,
            hierarchy_meta=[], model_slug="demo",
        )

        async def batch():
            return [await query.answer(execute) for query in queries]

        assert asyncio.run(batch()) == [[{"[n]": 2}], [{"[n]": 2}]]
        assert len(submitted) == 1
    finally:
        db.close()


def test_string_literals_keep_their_type():
    """F-002-12: a quoted code stays quoted; a number stays bare."""
    _plan, _rows, seen = _run('EVALUATE CALCULATETABLE(VALUES(Sales[Country]), Sales[Status] = "00123")')
    assert "LOWER(\"Status\") = LOWER('00123')" in seen[0] and "= 00123" not in seen[0]
    assert '"Revenue"' not in seen[0]  # Bug-10965: no measure is read when none is named
    _plan, _rows, seen = _run("EVALUATE CALCULATETABLE(VALUES(Sales[Country]), Sales[Year] = 2024)",
                              dimensions=_typed_dimensions(Year="integer"))
    assert '"Year" = 2024' in seen[0]


def test_a_table_name_alone_is_not_an_answer():
    """Bug-10965: nothing is run over the model's measures on the user's behalf."""
    with pytest.raises(ValueError, match="EVALUATE needs a table expression"):
        _run('EVALUATE CALCULATETABLE(Sales, Sales[Status] = "00123")')


# Hierarchy levels name model dimensions (ported from the retired translator's
# test_mdx_execute_pivot cases): a level reference binds to the dimension of
# its key attribute, never to a column named like the level.
GEO_DIMS = [{"id": "dr", "name": "region_dim", "data_type": "varchar", "source_column_id": "col-region"},
            {"id": "dc", "name": "country_dim", "data_type": "varchar", "source_column_id": "col-country"}]
GEO = [{"name": "Geography", "levels": [
    {"ordinal": 0, "name": "Region", "key_attribute": {"id": "col-region", "source": "physical_column"}},
    {"ordinal": 1, "name": "Country", "key_attribute": {"id": "col-country", "source": "physical_column"}},
]}]
TWO_GEOS = [{"name": name, "levels": [{"ordinal": 0, "name": "Region",
                                       "key_attribute": {"id": col, "source": "physical_column"}}]}
            for name, col in (("GeoA", "col-region"), ("GeoB", "col-country"))]


def _statements(dax: str, hierarchies=GEO, text_order=None) -> list[str]:
    seen: list[str] = []

    async def execute(sql):
        seen.append(sql)
        return []

    plan = plan_dax(dax, table_name="Fact", measures_meta=[{"id": "a", "name": "Amount", "default_agg": "sum"}],
                    dimensions_meta=GEO_DIMS, hierarchy_meta=hierarchies, model_slug="model_table",
                    text_order=text_order)
    asyncio.run(plan.answer(execute))
    return seen


@pytest.mark.parametrize("reference", ["Geography[Region]", "geography[region]"])
def test_a_hierarchy_level_groups_by_its_dimension(reference):
    seen = _statements(f'EVALUATE SUMMARIZECOLUMNS({reference}, "Amount", SUM(Fact[Amount]))')
    assert seen == ['SELECT "region_dim", SUM("Amount") AS "__b0" FROM "model_table" GROUP BY "region_dim"']


def test_a_hierarchy_level_filter_binds_its_dimension():
    seen = _statements('EVALUATE SUMMARIZECOLUMNS(Geography[Region], '
                       'FILTER(Geography, Geography[Region] = "EMEA"), "Amount", SUM(Fact[Amount]))')
    assert "WHERE LOWER(\"region_dim\") = LOWER('EMEA')" in seen[0] and 'GROUP BY "region_dim"' in seen[0]


@pytest.mark.parametrize("modifier", [
    "ALL(Geography)", "REMOVEFILTERS(Geography)", "ALLSELECTED(Geography)",
    'FILTER(ALL(Geography), Geography[Region] = "EMEA")',
])
def test_a_hierarchy_cannot_remove_unrelated_table_filters(modifier):
    """Bug-12533: a hierarchy qualifier is not the model's whole table."""
    with pytest.raises(ValueError, match="hierarchy.*level columns"):
        _statements(f'EVALUATE ROW("Amount", CALCULATE(SUM(Fact[Amount]), {modifier}))')
    assert len(_statements('EVALUATE ROW("Amount", CALCULATE(SUM(Fact[Amount]), ALL(Fact)))')) == 1


def test_topn_over_a_hierarchy_level_orders_in_the_source():
    asked = []
    seen = _statements('EVALUATE TOPN(5, SUMMARIZECOLUMNS(Geography[Region], "Amount", SUM(Fact[Amount])), '
                       'Geography[Region], DESC)', text_order=_proven(asked)())
    assert 'ORDER BY "region_dim" DESC' in seen[0] and seen[0].endswith("LIMIT 5")
    assert asked == [["region_dim"]]


def test_a_level_named_in_two_hierarchies_needs_its_hierarchy():
    with pytest.raises(ValueError, match="Ambiguous DAX column reference"):
        _statements('EVALUATE SUMMARIZECOLUMNS([Region], "Amount", SUM(Fact[Amount]))', TWO_GEOS)
    seen = _statements('EVALUATE SUMMARIZECOLUMNS(GeoA[Region], "Amount", SUM(Fact[Amount]))', TWO_GEOS)
    assert '"region_dim"' in seen[0] and "country_dim" not in seen[0]


@pytest.mark.parametrize(("text", "sql"), [("O'Reilly", "'O''Reilly'"), ("a\b", "'a\b'")])
def test_string_literals_are_contained(text, sql):
    """Bug-6634: a quote is doubled and a backslash kept; the value stays one literal."""
    seen = _statements(f'EVALUATE SUMMARIZECOLUMNS(Geography[Region], '
                       f'FILTER(Geography, Geography[Region] = "{text}"), "Amount", SUM(Fact[Amount]))')
    assert f'WHERE LOWER("region_dim") = LOWER({sql})' in seen[0]


def test_bare_true_and_false_are_boolean_literals():
    """Analysis Services reads TRUE and FALSE without parentheses as literals."""
    plan, rows, _seen = _run('EVALUATE ROW("a", TRUE, "b", FALSE, "r", [Revenue])')
    assert [t for _f, t in plan.columns()] == ["boolean", "boolean", "double"]
    assert rows == [{"[a]": True, "[b]": False, "[r]": 60}]
    _plan, _rows, seen = _run('EVALUATE CALCULATETABLE(VALUES(Sales[Country]), Sales[Status] = FALSE)',
                              dimensions=_typed_dimensions(Status="boolean"))
    assert '"Status" = FALSE' in seen[0]


_A1_ROWS = [("DE", "EU", "Active", "2024", 5, 1), ("US", "NA", "Active", "2024", 40, 1),
            ("FR", "EU", "Active", "2024", 300, 1)]


def test_router_decimal_text_filters_sorts_and_ranks_as_numbers():
    """Review A-1: the router sends NUMERIC as decimal text ("300.000000000");
    comparing it as text kept, ranked and sorted the wrong rows."""
    _plan, rows, _ = _run('EVALUATE FILTER(SUMMARIZECOLUMNS(Sales[Country], "r", [Revenue]), [r] > 10)',
                          rows=_A1_ROWS, text_numbers=True)
    assert sorted(r["Sales[Country]"] for r in rows) == ["FR", "US"]
    _plan, rows, _ = _run('EVALUATE TOPN(1, SUMMARIZECOLUMNS(Sales[Country], "r", [Revenue]), [r])',
                          rows=_A1_ROWS, text_numbers=True)
    assert [(r["Sales[Country]"], r["[r]"]) for r in rows] == [("FR", 300)]
    _plan, rows, _ = _run('EVALUATE SUMMARIZECOLUMNS(Sales[Country], "r", [Revenue]) ORDER BY [r] DESC',
                          rows=_A1_ROWS, text_numbers=True)
    assert [r["Sales[Country]"] for r in rows] == ["FR", "US", "DE"]
    _plan, rows, _ = _run('EVALUATE ROW("n", [Orders])', rows=_A1_ROWS, text_numbers=True)
    assert rows == [{"[n]": 3}]


@pytest.mark.parametrize("native_type, keys", [
    ("NUMBER(38,0)", (9007199254740992, 9007199254740993)),
    ("BIGNUMERIC", (9007199254740992, 9007199254740993)),
    ("numeric(17,-2)", (900719925474099200, 900719925474099300)),
])
async def test_exact_numeric_members_keep_their_measures_and_filter_identity(native_type, keys):
    from contextlib import closing

    from src.dax.tabular_model import dax_rowset

    options = {
        "table_name": "Sales",
        "model_slug": "demo",
        "measures_meta": MEASURES,
        "dimensions_meta": [{"name": "Member", "data_type": native_type}],
        "hierarchy_meta": [],
    }
    members = list(zip(keys, (10, 25), strict=True))
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute('CREATE TABLE demo ("Member" INTEGER, "Revenue" INTEGER)')
        db.executemany("INSERT INTO demo VALUES (?, ?)", members)

        async def execute(sql):
            result = db.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
            names = [column[0] for column in result.description]
            return [dict(zip(names, map(str, row))) for row in result]

        grouped = plan_dax(
            'EVALUATE SUMMARIZECOLUMNS(Sales[Member], "r", [Revenue]) ORDER BY Sales[Member]',
            **options,
        )
        rows = await grouped.answer(execute)
        assert [(row["Sales[Member]"], row["[r]"]) for row in rows] == members
        assert str(keys[0]) in dax_rowset(grouped.columns(), rows[:1])
        if native_type == "BIGNUMERIC":
            with pytest.raises(ValueError, match="cannot be represented as a DAX Double"):
                dax_rowset(grouped.columns(), rows)
        else:
            wire = dax_rowset(grouped.columns(), rows)
            assert str(keys[1]) in wire
            round_trip = plan_dax(
                f'EVALUATE SUMMARIZECOLUMNS(TREATAS({{{keys[1]}}}, Sales[Member]), '
                '"filtered", [Revenue])', **options,
            )
            assert await round_trip.answer(execute) == [{"[filtered]": 25}]

        filtered = plan_dax(
            'EVALUATE SUMMARIZECOLUMNS('
            'FILTER(SUMMARIZECOLUMNS(Sales[Member], "r", [Revenue]), [r] > 20), '
            '"filtered", [Revenue])', **options,
        )
        assert await filtered.answer(execute) == [{"[filtered]": 25}]


@pytest.mark.parametrize("native_type, members, literal, direction, expected", [
    ("numeric(3,2)", ["0.09", "0.10", "0.11"], "0.1", "ASC", [1, 2]),
    ("numeric(38,30)", ["-0.123456789012345678901234567892",
                        "-0.123456789012345678901234567891",
                        "-0.123456789012345678901234567890"],
     "-0.123456789012345678901234567891", "DESC", [1, 0]),
    ("numeric(38,0)", ["9007199254740992", "9007199254740993", "9007199254740994"],
     "9007199254740993.0", "ASC", [1, 2]),
    ("double precision", [0.09, 0.1, 0.11], "0.1", "DESC", [1, 0]),
    ("bigint", [1000000000000000110, 1000000000000000128], "1000000000000000100.0", "ASC", [1]),
    ("numeric(38,0)", ["1000000000000000090", "1000000000000000110"], "1000000000000000100.0", "ASC", [1]),
])
async def test_start_at_includes_the_boundary_member(native_type, members, literal, direction, expected):
    table = 'SUMMARIZECOLUMNS(Sales[Member], "r", [Revenue])'
    order = f'ORDER BY Sales[Member] {direction}'
    options = dict(
        table_name="Sales", model_slug="demo", measures_meta=MEASURES,
        dimensions_meta=[{"name": "Member", "data_type": native_type}], hierarchy_meta=[],
    )

    async def execute(_sql):
        return [{"Member": member, "__b0": 10 + i} for i, member in enumerate(members)]

    predicate = ">=" if direction == "ASC" else "<="
    filtered = plan_dax(
        f'DEFINE VAR members = SELECTCOLUMNS({table}, "Sales[Member]", Sales[Member], "r", [r]) '
        f'EVALUATE FILTER(members, Sales[Member] {predicate} {literal}) {order}', **options,
    )
    paged = plan_dax(f'EVALUATE {table} {order} START AT {literal}', **options)
    expected_rows = [
        {"Sales[Member]": Decimal(members[i]) if isinstance(members[i], str) else members[i],
         "[r]": 10 + i}
        for i in expected
    ]
    assert await filtered.answer(execute) == expected_rows
    assert await paged.answer(execute) == expected_rows


async def test_start_at_checks_each_member_in_a_union_of_exact_and_double_columns():
    plan = plan_dax(
        'EVALUATE UNION(VALUES(Sales[Approximate]), VALUES(Sales[Exact])) '
        'ORDER BY Sales[Approximate] START AT 0.100000000000000006',
        table_name="Sales", model_slug="demo", measures_meta=MEASURES, hierarchy_meta=[],
        dimensions_meta=[{"name": "Approximate", "data_type": "double precision"},
                         {"name": "Exact", "data_type": "numeric(38,30)"}],
    )

    async def execute(sql):
        column = sqlglot.parse_one(sql, read="postgres").expressions[0].name
        return [{column: value} for value in {
            "Approximate": [0.1],
            "Exact": ["0.1000000000000000059", "0.11"],
        }[column]]

    assert await plan.answer(execute) == [
        {"Sales[Approximate]": 0.1}, {"Sales[Approximate]": Decimal("0.11")},
    ]


@pytest.mark.parametrize("reverse", [False, True])
async def test_union_rowset_promotes_numbers_by_position_in_either_order(reverse):
    """Bug-15996: the first operand supplies names and all operands supply types."""
    from src.dax.tabular_model import dax_rowset, xml_name

    operands = ['ROW("Whole", 2, "Count", 3)', 'ROW("Fraction", 1.25, "Missing", BLANK())']
    if reverse:
        operands.reverse()
    plan = plan_dax(
        f"EVALUATE UNION({', '.join(operands)}, ROW(\"Last\", BLANK(), \"Other\", 7), "
        'ROW("Empty", BLANK(), "EmptyCount", COALESCE(BLANK(), BLANK())))',
        table_name="Sales", model_slug="demo", measures_meta=[], dimensions_meta=[], hierarchy_meta=[],
    )

    async def execute(_sql):
        raise AssertionError("Constant operands need no model data.")

    first, second = ("[Fraction]", "[Missing]") if reverse else ("[Whole]", "[Count]")
    result = ET.fromstring(dax_rowset(plan.columns(), await plan.answer(execute)))
    elements = {el.attrib.get("name"): el.attrib.get("type")
                for el in result.findall(".//{http://www.w3.org/2001/XMLSchema}element")}
    assert elements[xml_name(first)] == "xs:double"
    assert elements[xml_name(second)] == "xs:long"
    rows = [
        (row.findtext(f"{{*}}{xml_name(first)}"), row.findtext(f"{{*}}{xml_name(second)}"))
        for row in result.findall(".//{*}row")
    ]
    assert rows == ([("1.25", None), ("2", "3")] if reverse else [("2", "3"), ("1.25", None)]) + [
        (None, "7"), (None, None),
    ]


@pytest.mark.parametrize(("query", "expected"), [
    ('ROW("Total", [Revenue])', "900719925474099.1234"),
    ('ROW("Total", -[Revenue])', "-900719925474099.1234"),
    ('ROW("Total", VAR Amount = [Revenue] RETURN -Amount)', "-900719925474099.1234"),
    ('GROUPBY(SUMMARIZECOLUMNS("Money", [Revenue]), "Total", SUMX(CURRENTGROUP(), -[Money]))',
     "-900719925474099.1234"),
    ('SELECTCOLUMNS(GROUPBY(SUMMARIZECOLUMNS("Money", [Revenue]), "Amount", '
     'SUMX(CURRENTGROUP(), [Money])), "Total", CEILING([Amount], [Amount]))', "900719925474099.1234"),
])
async def test_dax_money_measure_keeps_fixed_decimal_digits(query, expected):
    """Bug-15886, Bug-13687: the Tabular measure and DAX rowset agree on Currency."""
    from src.dax.tabular_model import dax_rowset, xml_name

    plan = plan_dax(
        f'EVALUATE {query}', table_name="Sales", model_slug="demo",
        measures_meta=[dict(MEASURES[0], source_column_data_type="money")],
        dimensions_meta=[], hierarchy_meta=[],
    )
    exact = "900719925474099.1234"

    async def execute(_sql):
        return [{"__b0": exact}]

    assert plan.columns() == [("[Total]", "currency")]
    result = ET.fromstring(dax_rowset(plan.columns(), await plan.answer(execute)))
    assert result.findtext(f".//{{*}}row/{{*}}{xml_name('[Total]')}") == expected


@pytest.mark.parametrize(("source_type", "returned", "function", "expected"), [
    ("money", "900719925474099.0001", "CEILING", "900719925474100"),
    ("money", "900719925474099.9999", "FLOOR", "900719925474099"),
    ("money", "-900719925474099.0001", "CEILING", "-900719925474099"),
    ("money", "-900719925474099.9999", "FLOOR", "-900719925474100"),
    ("bigint", "9007199254740993", "CEILING", "9007199254740993"),
    ("bigint", "9007199254740993", "FLOOR", "9007199254740993"),
    ("bigint", "-9007199254740993", "CEILING", "-9007199254740993"),
    ("bigint", "-9007199254740993", "FLOOR", "-9007199254740993"),
])
async def test_ceiling_and_floor_round_exact_values_to_a_whole_significance(
    source_type, returned, function, expected,
):
    """Bug-15886, Bug-17091: Currency and whole-number values are rounded without binary
    floating point and serialised as the whole number Analysis Services returns."""
    from src.dax.tabular_model import dax_rowset, xml_name

    plan = plan_dax(
        'EVALUATE SELECTCOLUMNS(GROUPBY(SUMMARIZECOLUMNS("Money", [Revenue]), "Amount", '
        f'SUMX(CURRENTGROUP(), [Money])), "Total", {function}([Amount], 1))',
        table_name="Sales", model_slug="demo",
        measures_meta=[dict(MEASURES[0], source_column_data_type=source_type)],
        dimensions_meta=[], hierarchy_meta=[],
    )

    async def execute(_sql):
        return [{"__b0": returned}]

    assert plan.columns() == [("[Total]", "int64")]
    result = ET.fromstring(dax_rowset(plan.columns(), await plan.answer(execute)))
    column = result.find(f".//{{http://www.w3.org/2001/XMLSchema}}element[@name='{xml_name('[Total]')}']")
    assert column.attrib["type"] == "xs:long"
    assert result.findtext(f".//{{*}}row/{{*}}{xml_name('[Total]')}") == expected


_MONEY_GROUP = 'GROUPBY(SUMMARIZECOLUMNS("Money", [Revenue]), "Amount", SUMX(CURRENTGROUP(), [Money]))'


@pytest.mark.parametrize("outer_sum", [False, True])
@pytest.mark.parametrize(("returned", "rounding", "expected"), [
    ("900719925474099.1234", "CEILING(1.25, [Amount])", "900719925474099.1234"),
    ("900719925474099.1234", "FLOOR(1000000000000000.25, [Amount])", "900719925474099.1234"),
    ("0.1000", "CEILING(0.25, [Amount])", "0.3000"),
    ("0.1000", "FLOOR(0.375, [Amount])", "0.3000"),
])
async def test_ceiling_and_floor_keep_a_currency_significance_exact(returned, rounding, expected, outer_sum):
    """Bug-15886, Bug-17095: a Double rounded to a Currency significance is an exact multiple
    of that significance, usable as Currency by a later aggregation."""
    from src.dax.tabular_model import dax_rowset, xml_name

    query = f'SELECTCOLUMNS({_MONEY_GROUP}, "{"Rounded" if outer_sum else "Total"}", {rounding})'
    if outer_sum:
        query = f'GROUPBY({query}, "Total", SUMX(CURRENTGROUP(), [Rounded]))'
    plan = plan_dax(
        f"EVALUATE {query}", table_name="Sales", model_slug="demo",
        measures_meta=[dict(MEASURES[0], source_column_data_type="money")],
        dimensions_meta=[], hierarchy_meta=[],
    )

    async def execute(_sql):
        return [{"__b0": returned}]

    assert plan.columns() == [("[Total]", "currency")]
    result = ET.fromstring(dax_rowset(plan.columns(), await plan.answer(execute)))
    column = result.find(f".//{{http://www.w3.org/2001/XMLSchema}}element[@name='{xml_name('[Total]')}']")
    assert column.attrib["type"] == "xs:decimal"
    assert result.findtext(f".//{{*}}row/{{*}}{xml_name('[Total]')}") == expected


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("literal", "declared", "first_value", "second_value"), [
    ("1.25", "double", "900719925474099.1", "1.25"),
    ("7", "decimal", "900719925474099.1234", "7.0000"),
    ("922337203685477", "decimal", "900719925474099.1234", "922337203685477.0000"),
    ("-922337203685477", "decimal", "900719925474099.1234", "-922337203685477.0000"),
])
async def test_union_promotes_calculated_currency_values(reverse, literal, declared, first_value, second_value):
    from src.dax.tabular_model import dax_rowset, xml_name

    operands = ['ROW("Money", [Revenue])', f'ROW("Other", {literal})']
    if reverse:
        operands.reverse()
    plan = plan_dax(
        f"EVALUATE UNION({', '.join(operands)})", table_name="Sales", model_slug="demo",
        measures_meta=[dict(MEASURES[0], source_column_data_type="money")],
        dimensions_meta=[], hierarchy_meta=[],
    )

    async def execute(_sql):
        return [{"__b0": "900719925474099.1234"}]

    field = xml_name("[Other]" if reverse else "[Money]")
    result = ET.fromstring(dax_rowset(plan.columns(), await plan.answer(execute)))
    column = result.find(f".//{{http://www.w3.org/2001/XMLSchema}}element[@name='{field}']")
    assert column.attrib["type"] == f"xs:{declared}"
    values = [row.findtext(f"{{*}}{field}") for row in result.findall(".//{*}row")]
    assert values == ([second_value, first_value] if reverse else [first_value, second_value])


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("literal", [
    "1000000000000000", "-1000000000000000", "922337203685478", "-922337203685478",
])
@pytest.mark.parametrize("wrapper", [
    "{union}",
    'SELECTCOLUMNS({union}, "Result", [Money] - [Money])',
    "FILTER({union}, [Money] - [Money] = 0)",
    'GROUPBY({union}, "Result", SUMX(CURRENTGROUP(), [Money] - [Money]))',
])
async def test_union_refuses_a_whole_number_outside_the_common_currency_column(reverse, literal, wrapper):
    """Bug-15996, Bug-15886, Bug-17092: a whole number that does not fit Currency is refused
    when the UNION is built, before a composed operation consumes it."""
    operands = ['ROW("Money", [Revenue])', f'ROW("Money", {literal})']
    if reverse:
        operands.reverse()
    plan = plan_dax(
        "EVALUATE " + wrapper.format(union=f"UNION({', '.join(operands)})"),
        table_name="Sales", model_slug="demo",
        measures_meta=[dict(MEASURES[0], source_column_data_type="money")],
        dimensions_meta=[], hierarchy_meta=[],
    )

    async def execute(_sql):
        return [{"__b0": "900719925474099.1234"}]

    with pytest.raises(ValueError, match="Currency"):
        await plan.answer(execute)


@pytest.mark.parametrize("approximate, exact, literal, condition", [
    (0.1, ["0.1", "0.10000000000000001"], "0.10000000000000001",
     "Sales[Approximate] = Threshold"),
    (-0.1, ["-0.1", "-0.10000000000000001"], "-0.10000000000000001",
     "Threshold = Sales[Approximate]"),
])
async def test_composed_filter_compares_exact_members_with_the_original_literal(
    approximate, exact, literal, condition,
):
    plan = plan_dax(
        f'DEFINE VAR Threshold = {literal} '
        f'EVALUATE FILTER(UNION(VALUES(Sales[Approximate]), VALUES(Sales[Exact])), {condition})',
        table_name="Sales", model_slug="demo", measures_meta=MEASURES, hierarchy_meta=[],
        dimensions_meta=[{"name": "Approximate", "data_type": "double precision"},
                         {"name": "Exact", "data_type": "numeric(38,30)"}],
    )

    async def execute(sql):
        column = sqlglot.parse_one(sql, read="postgres").expressions[0].name
        return [{column: value} for value in {"Approximate": [approximate], "Exact": exact}[column]]

    assert await plan.answer(execute) == [
        {"Sales[Approximate]": approximate}, {"Sales[Approximate]": Decimal(literal)},
    ]


async def test_composed_unary_arithmetic_uses_double_in_filters_and_xmla():
    from src.dax.tabular_model import dax_rowset

    plan = plan_dax(
        'DEFINE VAR members = VALUES(Sales[Exact]) '
        'EVALUATE SELECTCOLUMNS(FILTER(members, -Sales[Exact] = -0.1), "negated", -Sales[Exact])',
        table_name="Sales", model_slug="demo", measures_meta=MEASURES, hierarchy_meta=[],
        dimensions_meta=[{"name": "Exact", "data_type": "numeric(38,30)"}],
    )

    async def execute(_sql):
        return [{"Exact": "0.10000000000000001"}, {"Exact": "0.2"}]

    rows = await plan.answer(execute)
    assert rows == [{"[negated]": -0.1}]
    assert "-0.1" in dax_rowset(plan.columns(), rows)


@pytest.mark.parametrize("direction, expected", [
    ("ASC", [0.1, Decimal("0.1")]),
    ("DESC", [Decimal("0.100000000000000003")]),
])
async def test_composed_topn_uses_numeric_comparison_for_order_and_ties(direction, expected):
    plan = plan_dax(
        'EVALUATE TOPN(1, UNION(VALUES(Sales[Approximate]), VALUES(Sales[Exact])), '
        f'Sales[Approximate], {direction})',
        table_name="Sales", model_slug="demo", measures_meta=MEASURES, hierarchy_meta=[],
        dimensions_meta=[{"name": "Approximate", "data_type": "double precision"},
                         {"name": "Exact", "data_type": "numeric(38,30)"}],
    )

    async def execute(sql):
        column = sqlglot.parse_one(sql, read="postgres").expressions[0].name
        values = {"Approximate": [0.1], "Exact": ["0.1", "0.100000000000000003"]}
        return [{column: value} for value in values[column]]

    assert [row["Sales[Approximate]"] for row in await plan.answer(execute)] == expected


@pytest.mark.parametrize("order", tuple(permutations(("Whole", "Approximate", "Exact"))))
async def test_composed_topn_orders_mixed_numbers_independently_of_input(order):
    members = {
        "Whole": 1000000000000000128,
        "Approximate": 1.0000000000000001e18,
        "Exact": "1000000000000000110",
    }
    dimensions = [{"name": name, "data_type": data_type} for name, data_type in (
        ("Whole", "bigint"), ("Approximate", "double precision"), ("Exact", "numeric(38,10)"),
    )]
    table = ", ".join(f"VALUES(Sales[{name}])" for name in order)
    field = f"Sales[{order[0]}]"
    plan = plan_dax(
        f"EVALUATE TOPN(2, UNION({table}), {field}, ASC) ORDER BY {field}",
        table_name="Sales", model_slug="demo", measures_meta=[], dimensions_meta=dimensions, hierarchy_meta=[],
    )

    async def execute(sql):
        column = sqlglot.parse_one(sql, read="postgres").expressions[0].name
        return [{column: members[column]}]

    rows = await plan.answer(execute)
    assert rows == [
        {field: Decimal(members["Exact"])},
        {field: members["Whole"]},
        {field: members["Approximate"]},
    ]
    assert sum(isinstance(row[field], int) for row in rows[1:]) == 1
    assert sum(isinstance(row[field], float) for row in rows[1:]) == 1


@pytest.mark.parametrize("literal, condition", [
    ("0.10000000000000001", "MIN(Sales[Exact]) = threshold"),
    ("-0.10000000000000001", "threshold = MIN(Sales[Exact])"),
    ("0.10000000000000001", "SWITCH(MIN(Sales[Exact]), threshold, TRUE(), FALSE())"),
    ("-0.10000000000000001", "SWITCH(threshold, MIN(Sales[Exact]), TRUE(), FALSE())"),
])
async def test_grouped_filter_compares_the_exact_aggregate_with_a_decimal_literal(literal, condition):
    plan = plan_dax(
        f'EVALUATE FILTER(VALUES(Sales[Country]), VAR threshold = {literal} RETURN {condition})',
        table_name="Sales", model_slug="demo", measures_meta=MEASURES, hierarchy_meta=[],
        dimensions_meta=[{"name": "Country", "data_type": "text"},
                         {"name": "Exact", "data_type": "numeric(38,30)"}],
    )
    members = [("rounded", str(float(literal))), ("exact", literal)]

    async def execute(sql):
        tree = sqlglot.parse_one(sql, read="postgres")
        minimum = next((column.alias for column in tree.expressions if column.find(sqlglot.exp.Min)), None)
        return [
            {"Country": country, **({minimum: value} if minimum else {})}
            for country, value in members
        ]

    assert await plan.answer(execute) == [{"Sales[Country]": "exact"}]


@pytest.mark.parametrize("scalar, iterator, country", [("MIN", "MINX", "US"), ("MAX", "MAXX", "DE")])
def test_direct_column_iterator_extrema_keep_exact_filter_membership(scalar, iterator, country):
    rows = [
        ("DE", None, "0.1", None, 1, 1),
        ("DE", None, "0.10000000000000001", None, 1, 1),
        ("US", None, "0.10000000000000001", None, 1, 1),
        ("US", None, "0.100000000000000011", None, 1, 1),
    ]
    for expression in (f"{scalar}(Sales[Status])", f"{iterator}(Sales, Sales[Status])"):
        _, answer, _ = _run(
            f"EVALUATE FILTER(VALUES(Sales[Country]), {expression} = 0.10000000000000001)",
            rows=rows, dimensions=_typed_dimensions(Status="numeric(38,30)"),
        )
        assert answer == [{"Sales[Country]": country}]


@pytest.mark.parametrize("table, count", [
    ('ROW("v", 0.1 + 0.2)', 1),
    ('SELECTCOLUMNS(UNION(ROW("key", 0), ROW("key", 1)), "v", 0.1 + 0.2)', 2),
], ids=["governed", "composed"])
def test_scalar_arithmetic_uses_double_literals(table, count):
    plan, rows, _ = _run(f"EVALUATE {table}")
    assert plan.columns() == [("[v]", "double")]
    assert rows == [{"[v]": 0.30000000000000004}] * count


@pytest.mark.parametrize("condition, expected", [
    ("Sales[Status] = BLANK()", {None}),
    ("BLANK() <> Sales[Status]", {b"", b"\x00\xff"}),
    ("Sales[Status] == BLANK()", {None}),
])
def test_binary_blank_filters_select_the_same_members_in_sql_and_in_composed_tables(condition, expected):
    values = "VALUES(Sales[Status])"
    members = [(None, None, status, None, 1, 1) for status in (None, b"", b"\x00\xff")]
    for table in (values, f"TOPN(3, {values}, Sales[Status], ASC)"):
        _, answer, _ = _run(
            f"EVALUATE FILTER({table}, {condition})",
            rows=members, dimensions=_typed_dimensions(Status="bytea"),
        )
        assert len(answer) == len(expected)
        assert {row["Sales[Status]"] for row in answer} == expected


@pytest.mark.parametrize("filter_table, expected_members, total", [
    ('FILTER(SUMMARIZECOLUMNS(Sales[Status], "r", [Revenue]), [r] >= 10)', [b"", b"\x00\xff", None], 55),
    ('TOPN(1, VALUES(Sales[Status]), Sales[Status], DESC)', [b"\xff"], 5),
])
async def test_binary_filter_tables_preserve_member_identity_and_totals(filter_table, expected_members, total):
    from contextlib import closing

    options = {
        "table_name": "Sales", "model_slug": "demo", "measures_meta": MEASURES,
        "dimensions_meta": _typed_dimensions(Status="bytea"), "hierarchy_meta": [],
    }
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute('CREATE TABLE demo ("Status" BLOB, "Revenue" INTEGER)')
        db.executemany("INSERT INTO demo VALUES (?, ?)", [(b"", 10), (b"\x00\xff", 25), (b"\xff", 5), (None, 20)])
        # SQLite applies the emitted predicate to native BLOB values.
        db.create_function("decode", 2, lambda value, encoding: bytes.fromhex(value))

        async def execute(sql):
            cursor = db.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
            names = [column[0] for column in cursor.description]
            return [
                dict(zip(names, (value.hex() if isinstance(value, bytes) else value for value in row)))
                for row in cursor
            ]

        selected = plan_dax(
            f'EVALUATE SUMMARIZECOLUMNS(Sales[Status], {filter_table}, "r", [Revenue])', **options,
        )
        assert {row["Sales[Status]"] for row in await selected.answer(execute)} == set(expected_members)
        aggregate = plan_dax(f'EVALUATE SUMMARIZECOLUMNS({filter_table}, "r", [Revenue])', **options)
        assert await aggregate.answer(execute) == [{"[r]": total}]


_A2_ROWS = [("DE", "EU", "Active", "2024", 10, 1), ("US", "NA", "Closed", "2024", 20, 1),
            ("FR", "EU", None, "2024", 40, 1), ("IT", "EU", "", "2024", 5, 1)]


@pytest.mark.parametrize(("condition", "total"), [
    ('NOT(Sales[Status] IN {"Active"})', 65),   # Power BI's "untick one value" filter
    ('Sales[Status] <> "Active"', 65),
    ('Sales[Status] = ""', 45),                  # blank equals the empty text
    ('Sales[Status] == "Active"', 10),           # == is strict: blank is not "Active"
    ('NOT(Sales[Status] == "Active")', 65),
    # IN is strict: a blank matches only BLANK(), not "" (review A-17).
    ('Sales[Status] IN {""}', 5),
    ('NOT(Sales[Status] IN {""})', 70),
    ('Sales[Status] IN {BLANK()}', 40),
    # = BLANK() is DAX =: true for blank and "" (review A-2).
    ('Sales[Status] = BLANK()', 45),
    ('Sales[Status] <> BLANK()', 30),
    ('NOT(Sales[Status] = BLANK())', 30),
    ('Sales[Status] == BLANK()', 40),             # == is strict (review R3-A-18)
    ('NOT(Sales[Status] == BLANK())', 35),
    ('ISBLANK(Sales[Status])', 40),
])
def test_filters_follow_dax_blank_rules(condition, total):
    """Review A-2: SQL NULL logic dropped the blank row from DAX filters."""
    _plan, rows, _ = _run(f'EVALUATE ROW("r", CALCULATE([Revenue], {condition}))', rows=_A2_ROWS)
    assert rows == [{"[r]": total}]


@pytest.mark.parametrize(("dax", "types"), [
    ('EVALUATE ROW("r", CALCULATE([Revenue], Sales[Country] = 10))', "Text with values of type Integer"),
    ('EVALUATE ROW("r", CALCULATE([Revenue], 1.5 < Sales[Country]))', "Number with values of type Text"),
    ('EVALUATE ROW("r", CALCULATE([Revenue], Sales[Country] IN {"DE", 10}))', "Text with values of type Integer"),
    ('EVALUATE ROW("v", IF("1" > 0, 1, 0))', "Text with values of type Integer"),
    ('EVALUATE ROW("v", IF(TRUE() = 1, 1, 0))', "True/False with values of type Integer"),
])
def test_a_comparison_of_unlike_types_is_refused(dax, types):
    """Bug-13193: DAX compares numeric with numeric, Boolean with Boolean and
    Text with Text; other pairs are an error (DAX operator reference)."""
    with pytest.raises(ValueError, match=f"do not support comparing values of type {types}"):
        _run(dax)


@pytest.mark.parametrize(("declaration", "value", "test", "expected"), [
    ("date", "2024-03-01", "MAX(Sales[Year]) = 45352", 1),
    ("date", "2024-03-01", "MAX(Sales[Year]) > 45352", 0),
    ("date", "2024-03-01", "MAX(Sales[Year]) = DATE(2024, 3, 1)", 1),
    ("date", "2024-03-01", "MAX(Sales[Year]) < DATETIME(2024, 3, 1, 12, 0, 0)", 1),
    ("date", "2024-03-01", 'MAX(Sales[Year]) = "2024-03-01"', "Date with values of type Text"),
    ("time(7)", "12:00:00", "MAX(Sales[Year]) = 0.5", 1),
])
def test_a_declared_temporal_value_compares_as_a_date(declaration, value, test, expected):
    """Bug-13194: a Date column's values are dates in the gateway's
    expressions (by declaration, not by look): numeric beside a number or a
    DATE, refused beside a text."""
    dax = f'EVALUATE ROW("v", IF({test}, 1, 0))'
    rows = [("DE", "EU", "Active", value, 10, 1)]
    dimensions = _typed_dimensions(Year=declaration)
    if isinstance(expected, str):
        with pytest.raises(ValueError, match=f"comparing values of type {expected}"):
            _run(dax, rows=rows, dimensions=dimensions)
        return
    _plan, answer, _ = _run(dax, rows=rows, dimensions=dimensions)
    assert answer == [{"[v]": expected}]


@pytest.mark.parametrize(("expression", "value", "kind"), [
    ("MAX(Sales[Year]) + 1", "2024-03-02T00:00:00", "datetime"),
    ("0.5 + MAX(Sales[Year])", "2024-03-01T12:00:00", "datetime"),
    ("MAX(Sales[Year]) - 1", "2024-02-29T00:00:00", "datetime"),
    # Date/time minus date/time is a Date/time, day 60 (Power BI data types, Subtraction).
    ("MAX(Sales[Year]) - DATE(2024, 1, 1)", "1900-02-28T00:00:00", "datetime"),
])
def test_date_arithmetic_follows_dax_types(expression, value, kind):
    """Bug-13194: a date plus or minus a number, or minus a date, is a Date/time."""
    plan, answer, _ = _run(f'EVALUATE ROW("v", {expression})', rows=[("DE", "EU", "Active", "2024-03-01", 10, 1)],
                           dimensions=_typed_dimensions(Year="date"))
    assert plan.columns() == [("[v]", kind)]
    assert answer == [{"[v]": value}]


def test_date_functions_answer_over_a_variables_rows():
    """Bug-13194: DATE and DATETIME over a variable's table use the same functions."""
    plan, answer, _ = _run(
        'DEFINE VAR t = SUMMARIZECOLUMNS(Sales[Country], "r", [Revenue]) '
        'EVALUATE FILTER(ADDCOLUMNS(t, "d", DATE(2024, 3, 1) + 1, "s", DATETIME(2024, 3, 1, 6, 0, 0)), [r] > 0)')
    assert ("[d]", "datetime") in plan.columns() and ("[s]", "datetime") in plan.columns()
    assert {(row["[d]"], row["[s]"]) for row in answer} == {("2024-03-02T00:00:00", "2024-03-01T06:00:00")}


@pytest.mark.parametrize(("dax", "expected"), [
    ('EVALUATE ROW("r", CALCULATE([Revenue], Sales[Country] = "DE"))', 30),
    ('EVALUATE ROW("r", CALCULATE([Revenue], Sales[Country] <> BLANK()))', 60),
    ('EVALUATE ROW("v", IF([Revenue] = 60, 1, 0))', 1),
    ('EVALUATE ROW("v", IF(BLANK() = "", 1, 0))', 1),
])
def test_comparisons_of_like_types_and_blank_are_answered(dax, expected):
    _plan, rows, _ = _run(dax)
    assert list(rows[0].values()) == [expected]


def test_a_blank_equals_zero_and_false_beside_numbers_and_booleans():
    """Review A-2: ``col = BLANK()`` compares by the column's type."""
    from src.dax.dax_filters import Names
    names = Names([], [{"name": n, "data_type": t} for n, t in
                       (("n", "integer"), ("x", "numeric"), ("b", "boolean"), ("s", "varchar"), ("d", "date"))],
                  [])
    assert [names.blank_equal(c) for c in "nxbsd"] == ["0", "0", "FALSE", "''", None]


def test_treatas_matches_blank_only_to_blank():
    _plan, rows, _ = _run('EVALUATE ROW("r", CALCULATE([Revenue], TREATAS({""}, Sales[Status])))',
                          rows=_A2_ROWS)
    assert rows == [{"[r]": 5}]  # the "" row only, not the blank one



@pytest.mark.parametrize(("dax", "reason"), [
    # The whole previous period: no variant holds it (review A-8).
    ('EVALUATE ROW("PY", CALCULATE([Revenue], PREVIOUSYEAR(Sales[Date])))', "not answered"),
    ('EVALUATE ROW("PM", CALCULATE([Revenue], PREVIOUSMONTH(Sales[Date])))', "not answered"),
    # A filter argument would be dropped; the date argument must be a date column.
    ('EVALUATE ROW("Y", TOTALYTD([Revenue], Sales[Date], Sales[Status] = "Active"))', "date column only"),
    ('EVALUATE ROW("Y", TOTALYTD([Revenue], Sales[Status]))', "needs a date column"),
    ('EVALUATE ROW("O", CALCULATE([Revenue], DATEADD(Sales[Date], -2, YEAR)))', "one period back"),
])
def test_time_functions_without_an_exact_variant_are_refused(dax, reason):
    with pytest.raises(ValueError, match=reason):
        _run(dax)


@pytest.mark.parametrize("dax", [
    'EVALUATE SUMMARIZECOLUMNS(NoSuchTable[Country], "r", [Revenue])',
    'EVALUATE ROW("r", CALCULATE([Revenue], ALL(NoSuchTable)))',
    'EVALUATE ROW("r", NoSuchTable[Revenue])',  # G28R-01 / Bug-12320
    'EVALUATE ROW("r", SUM(NoSuchTable[Revenue]))',
    'DEFINE MEASURE NoSuchTable[X] = 1 EVALUATE ROW("r", [X])',
])
def test_a_table_other_than_the_models_is_refused(dax):
    """Review A-9: any table name used to be read as the model's table."""
    with pytest.raises(ValueError, match="Unknown DAX table 'NoSuchTable'"):
        _run(dax)


def test_a_too_deeply_nested_statement_is_refused_with_a_reason():
    """Review A-10: a RecursionError surfaced as an HTTP 500."""
    with pytest.raises(ValueError, match="nested too deeply"):
        _run('EVALUATE ROW("x", ' + "+".join(["1"] * 3000) + ")")


def test_filter_all_table_inside_calculate_replaces_the_row_filters():
    """Review A-4: FILTER(ALL('T'), cond) keeps no filter of the row."""
    _plan, rows, _ = _run('EVALUATE SUMMARIZECOLUMNS(Sales[Country], "a", '
                          'CALCULATE([Revenue], FILTER(ALL(Sales), Sales[Status] = "Active")))')
    assert sorted((r["Sales[Country]"], r["[a]"]) for r in rows) == [("DE", 40), ("US", 40)]


def test_topn_ascending_flag_true_returns_the_bottom_rows():
    """Review A-6: TRUE as TOPN's order flag means ascending."""
    _plan, rows, _ = _run('EVALUATE TOPN(1, SUMMARIZECOLUMNS(Sales[Country], "r", [Revenue]), [r], TRUE)',
                          rows=_A1_ROWS)
    assert [r["Sales[Country]"] for r in rows] == ["DE"]


@pytest.mark.parametrize("dax", [
    'EVALUATE CALCULATETABLE(SUMMARIZECOLUMNS(Sales[Country], "r", [Revenue]), REMOVEFILTERS(Sales[Status]))',
])
def test_compositions_the_planner_cannot_order_are_refused(dax):
    """Review A-5: such nestings were answered in the wrong order."""
    with pytest.raises(ValueError, match="not answered by this server"):
        _run(dax, rows=_A1_ROWS)


@pytest.mark.parametrize("dax, countries", [
    ('EVALUATE FILTER(TOPN(2, SUMMARIZECOLUMNS(Sales[Country], "r", [Revenue]), [r]), Sales[Country] <> "FR")',
     ["US"]),
    ('EVALUATE TOPN(1, TOPN(2, SUMMARIZECOLUMNS(Sales[Country], "r", [Revenue]), [r]), [r], ASC)', ["US"]),
    ('EVALUATE FILTER(SUMMARIZECOLUMNS(ROLLUPADDISSUBTOTAL(Sales[Country], "t"), "r", [Revenue]), '
     'Sales[Country] = "DE")', ["DE"]),
])
def test_an_operator_over_a_cut_or_subtotalled_table_applies_to_its_answer(dax, countries):
    """Review A-5, Bug-10554: FILTER or TOPN over a TOPN or subtotal answer
    applies to that answer's rows (dax_tables), in the order written."""
    _plan, rows, _ = _run(dax, rows=_A1_ROWS)
    assert [r["Sales[Country]"] for r in rows] == countries


def test_addcolumns_does_not_take_part_in_blank_row_removal():
    """Review A-5: SUMMARIZECOLUMNS removes its own all-blank rows; ADDCOLUMNS adds to the rest."""
    _plan, rows, _ = _run('EVALUATE ADDCOLUMNS(SUMMARIZECOLUMNS(Sales[Country], "a", '
                          'CALCULATE([Revenue], KEEPFILTERS(Sales[Country] = "DE"))), "one", 1)')
    assert [(r["Sales[Country]"], r["[a]"], r["[one]"]) for r in rows] == [("DE", 30, 1)]


def test_pushed_topn_keeps_a_row_whose_query_measure_is_not_blank():
    """Review A-7: TOPN pushed to the source tested the raw measure for blank."""
    _plan, rows, _ = _run('EVALUATE TOPN(10, SUMMARIZECOLUMNS(Sales[Status], "x", '
                          'IF(ISBLANK([Revenue]), 0, [Revenue])), Sales[Status], ASC)')
    assert sorted((r["Sales[Status]"] or "", r["[x]"]) for r in rows) == [("", 0), ("Active", 40), ("Closed", 20)]


_CASE_ROWS = [("DE", "EU", "Card", "2024", 10, 1), ("US", "NA", "CARD", "2024", 20, 1),
              ("FR", "EU", "Cash", "2024", 40, 1)]


@pytest.mark.parametrize(("condition", "total"), [
    ('Sales[Status] = "card"', 30),
    ('Sales[Status] == "card"', 30),
    ('Sales[Status] <> "card"', 40),
    ('Sales[Status] IN {"card"}', 30),
    ('NOT(Sales[Status] IN {"CARD"})', 40),
    ('Sales[Status] > "CARD"', 40),
    # Slicers and visual filters pick values from the column: exact (answer 13).
    ('TREATAS({"Card"}, Sales[Status])', 10),
    ('TREATAS({"card"}, Sales[Status])', None),
])
def test_text_comparisons_ignore_case_and_treatas_stays_exact(condition, total):
    """Owner answers 12 and 13: Analysis Services' case rule for comparisons a
    user writes; a source holding "Card" and "CARD" keeps them apart in
    Power BI's filters."""
    _plan, rows, seen = _run(f'EVALUATE ROW("r", CALCULATE([Revenue], {condition}))', rows=_CASE_ROWS)
    assert rows == [{"[r]": total}]
    assert ("LOWER(" in seen[0]) == (not condition.startswith("TREATAS"))


def test_a_measure_test_over_a_column_list_is_a_value_filter_table():
    """Power BI Desktop's card and table visuals (Bug-10554) filter a column's
    values by a test on measures, with the measures named by their table:

        CALCULATETABLE(ROW(...), KEEPFILTERS(FILTER(KEEPFILTERS(VALUES(col)),
                                                    OR(NOT(ISBLANK(T[m1])), ...))))

    The values whose measures pass are answered first and filter the outer
    statement, as for FILTER(SUMMARIZECOLUMNS(...), ...); the test was read as
    a column condition and refused ("Unknown DAX column reference").
    """
    plan, rows, seen = _run(
        'EVALUATE CALCULATETABLE(ROW("r", \'Sales\'[Revenue], "o", \'Sales\'[Orders]), '
        'KEEPFILTERS(FILTER(KEEPFILTERS(VALUES(\'Sales\'[Status])), '
        'OR(NOT(ISBLANK(\'Sales\'[Revenue])), NOT(ISBLANK(\'Sales\'[Orders]))))))'
    )
    assert [name for name, _ in plan.columns()] == ["[r]", "[o]"]
    assert [(r["[r]"], r["[o]"]) for r in rows] == [(60, 3)]
    assert len(seen) == 2 and '"Status"' in seen[1]


def test_a_batch_answers_each_evaluate_with_the_shared_define():
    """Power BI writes SUMMARIZECOLUMNS only when query batching is advertised
    (owner answer 15); a batch is one DEFINE and several EVALUATEs, each
    answered in order."""
    from src.dax.dax_plan import plan_dax_batch

    db = sqlite3.connect(":memory:")
    db.execute('CREATE TABLE demo ("Country" TEXT, "Status" TEXT, "Revenue" REAL)')
    db.executemany("INSERT INTO demo VALUES (?, ?, ?)", [("DE", "Active", 10), ("US", "Active", 30), ("US", "Closed", 5)])

    async def execute(sql):
        cursor = db.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0])
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

    plans = plan_dax_batch(
        "DEFINE VAR __core = SUMMARIZECOLUMNS(Sales[Country], \"r\", [Revenue]) "
        "EVALUATE __core ORDER BY Sales[Country] "
        "EVALUATE SUMMARIZECOLUMNS(Sales[Status], \"r\", [Revenue]) ORDER BY Sales[Status]",
        table_name="Sales", measures_meta=MEASURES[:1], dimensions_meta=DIMENSIONS,
        hierarchy_meta=[], model_slug="demo",
    )
    answers = [asyncio.run(p.answer(execute)) for p in plans]
    assert [[tuple(r.values()) for r in a] for a in answers] == [
        [("DE", 10), ("US", 35)], [("Active", 40), ("Closed", 5)]]


# Bug-12845: report measures (Power BI's DEFINE MEASURE). Their answers against
# the Analysis Services engine: test_bug10554_power_bi_visual_queries.py.

def _measure(expression, group="'Sales'[Country]"):
    return _run(f"DEFINE MEASURE 'Sales'[X] = {expression} "
                f"EVALUATE SUMMARIZECOLUMNS({group}, \"X\", [X]) ORDER BY {group}")


@pytest.mark.parametrize("expression, group, expected", [
    # DE: Active 10, Closed 20; US: Active 30, a blank Status with no revenue
    ("SUMX(VALUES('Sales'[Status]), [Revenue])", "'Sales'[Country]", [30.0, 30.0]),
    ("COUNTX('Sales', 'Sales'[Status])", "'Sales'[Country]", [2, 1]),
    ("IF(HASONEVALUE('Sales'[Status]), 1, 0)", "'Sales'[Country]", [0, 0]),
    ("SELECTEDVALUE('Sales'[Region], \"many\")", "'Sales'[Country]", ["EU", "NA"]),
    ("RANKX(ALL('Sales'[Year]), [Revenue])", "'Sales'[Year]", [1, 2]),
    ("RANKX(ALL('Sales'[Country]), [Revenue])", "'Sales'[Country]", [1, 1]),
    ("RANKX(ALL('Sales'[Year]), [Revenue], , ASC)", "'Sales'[Year]", [2, 1]),  # value left out (PBI-R1-F05)
    ("RANKX(VALUES('Sales'[Country]), [Revenue])", "'Sales'[Country]", [1, 1]),  # each row its own member
    # CALCULATE modifiers around and inside the functions (review PBI-R1-F01..F03)
    ("CALCULATE(SUMX(VALUES('Sales'[Country]), [Revenue]), ALLSELECTED('Sales'[Country]))",
     "'Sales'[Country]", [60.0, 60.0]),
    ("SUMX(VALUES('Sales'[Country]), CALCULATE([Revenue], ALL('Sales')))", "'Sales'[Country]", [60.0, 60.0]),
    ("SUMX(VALUES('Sales'[Country]), CALCULATE([Revenue], ALL('Sales'[Country])))", "'Sales'[Year]", [80.0, 40.0]),
    ("CALCULATE(IF(ISFILTERED('Sales'[Year]), 1, 0), ALL('Sales'), 'Sales'[Year] = \"2024\")",
     "'Sales'[Country]", [1, 1]),
    # an inner filter replaces the member though an outer CALCULATE removed it (PBI-R2-F02)
    ("CALCULATE(SUMX(VALUES('Sales'[Country]), CALCULATE([Revenue], ALL('Sales'[Country]))), "
     "ALL('Sales'[Country]))", "'Sales'[Country]", [120.0, 120.0]),
    ("CALCULATE(SUMX(VALUES('Sales'[Country]), CALCULATE([Revenue], 'Sales'[Country] = \"US\")), "
     "ALL('Sales'[Country]))", "'Sales'[Year]", [60.0]),  # US has no 2025 revenue: no row
    ("CALCULATE(SUMX(VALUES('Sales'[Country]), CALCULATE([Revenue], ALL('Sales'))), ALL('Sales'))",
     "'Sales'[Country]", [120.0, 120.0]),
])
def test_report_measure_functions(expression, group, expected):
    _plan, rows, _seen = _measure(expression, group=group)
    assert [r["[X]"] for r in rows] == expected


@pytest.mark.parametrize("outer_filter, expected", [
    (False, [{"Sales[Country]": "DE", "[Share]": 0.25, "[Rank]": 2, "[US Revenue]": 30},
             {"Sales[Country]": "US", "[Share]": 0.75, "[Rank]": 1, "[US Revenue]": 30}]),
    (True, [{"Sales[Country]": "DE", "[Share]": 0.25, "[Rank]": 2, "[US Revenue]": 30}]),
])
def test_allselected_uses_the_query_selection_before_filtering_the_answer(outer_filter, expected):
    table = ('SUMMARIZECOLUMNS(Sales[Country], f, "Share", [Share], "Rank", [Rank], '
             '"US Revenue", CALCULATE([Revenue], Sales[Country] = "US"))')
    if outer_filter:
        table = f'FILTER({table}, Sales[Country] IN {{"de"}})'
    _plan, rows, _seen = _run(
        "DEFINE MEASURE 'Sales'[Share] = DIVIDE([Revenue], CALCULATE([Revenue], ALLSELECTED())) "
        "MEASURE 'Sales'[Rank] = RANKX(ALLSELECTED(Sales[Country]), [Revenue]) "
        "VAR f = TREATAS({\"2024\"}, 'Sales'[Year]) "
        f"EVALUATE {table} ORDER BY Sales[Country]"
    )
    assert rows == expected


@pytest.mark.parametrize("measure", ["[Revenue]", "SUMX(VALUES(Sales[Country]), [Revenue])"],
                         ids=["model-measure", "row-local-iterator"])
def test_outer_filter_keeps_row_measures_within_the_source_limit_and_full_selection_total(measure):
    source_row_limit = 100_000
    rows = [(f"customer-{i}", "EU", "Active", "2024", 42 if i == 42 else 1, 1)
            for i in range(source_row_limit + 1)]
    _plan, answer, _seen = _run(
        f'EVALUATE FILTER(SUMMARIZECOLUMNS(Sales[Country], "Revenue", {measure}, '
        '"Share", DIVIDE([Revenue], CALCULATE([Revenue], ALLSELECTED()))), '
        'Sales[Country] = "customer-42")',
        rows=rows, source_row_limit=source_row_limit,
    )
    assert answer == [{"Sales[Country]": "customer-42", "[Revenue]": 42,
                       "[Share]": pytest.approx(42 / (source_row_limit + 42))}]


@pytest.mark.parametrize(("condition", "keeps_row"), [
    ('Sales[Country] = "customer-42" && [Share] > 0 && [Country] = "Selected"', True),
    ('AND([Share] > 0.001, Sales[Country] = "customer-42")', False),
], ids=["keeps-selected-group", "rejects-selected-group"])
def test_mixed_outer_filter_keeps_the_full_selection_total(condition, keeps_row):
    source_row_limit = 100_000
    rows = [(f"customer-{i}", "EU", "Active", "2024", 42 if i == 42 else 1, 1)
            for i in range(source_row_limit + 1)]
    _, answer, _ = _run(
        'EVALUATE FILTER(SUMMARIZECOLUMNS(Sales[Country], '
        '"Share", DIVIDE([Revenue], CALCULATE([Revenue], ALLSELECTED())), "Country", "Selected"), '
        f'{condition})',
        rows=rows, source_row_limit=source_row_limit,
    )
    expected = [{"Sales[Country]": "customer-42", "[Share]": pytest.approx(42 / (source_row_limit + 42)),
                 "[Country]": "Selected"}]
    assert answer == (expected if keeps_row else [])


@pytest.mark.parametrize(("measure", "expected"), [
    ("CALCULATE([Revenue], ALLSELECTED(Sales[Year]))", 50),
    ("RANKX(ALLSELECTED(Sales[Year]), [Revenue])", 2),
    ("RANKX(ALL(Sales[Year]), [Revenue])", 2),
], ids=["partial-selection", "rank-over-selected-periods", "rank-over-all-periods"])
def test_outer_filter_bounds_retained_groups_and_keeps_released_peers(measure, expected):
    source_row_limit = 100_000
    rows = [(f"customer-{i}", "EU", "Active", "2024", 42 if i == 42 else 1, 1)
            for i in range(source_row_limit + 1)]
    rows.append(("customer-42", "EU", "Active", "2025", 8, 1))
    _, answer, _ = _run(
        'EVALUATE FILTER(SUMMARIZECOLUMNS(Sales[Country], Sales[Year], '
        f'"Value", {measure}, "Share", DIVIDE([Revenue], CALCULATE([Revenue], ALLSELECTED()))), '
        'Sales[Country] = "customer-42" && Sales[Year] = "2025")',
        rows=rows, source_row_limit=source_row_limit,
    )
    assert answer == [{"Sales[Country]": "customer-42", "Sales[Year]": "2025", "[Value]": expected,
                       "[Share]": pytest.approx(8 / (source_row_limit + 50))}]


@pytest.mark.parametrize("customer_key", ["dimension", "hierarchy-level", "timestamp", "independent-time-hierarchy"])
def test_outer_filter_bounds_time_variant_by_customer_and_keeps_period_input(customer_key):
    source_row_limit = 100_000
    uses_timestamp = customer_key in {"timestamp", "independent-time-hierarchy"}

    def customer_value(i):
        if uses_timestamp:
            return (datetime(2024, 1, 1) + timedelta(seconds=i)).isoformat(sep=" ")
        return f"customer-{i}"

    rows = [(customer_value(i), "EU", "Active", "2024-01", 42 if i == 42 else 1, 1)
            for i in range(source_row_limit + 1)]
    selected_customer = customer_value(42)
    rows.append((selected_customer, "EU", "Active", "2024-02", 8, 1))
    # The hierarchy declares the period even though its source key is text.
    period_level = "Year" if customer_key == "hierarchy-level" else "OrderMonth"
    calendar = {"name": "Calendar", "dimension_kind": "time", "levels": [
        {"name": period_level, "ordinal": 0, "time_unit": "month",
         "key_attribute": {"id": "c3", "source": "physical_column"}},
    ]}
    dimensions = DIMENSIONS
    measures = [{**m, "date_dimension_column_id": "c4"} if m["name"] == "Revenue" else m for m in MEASURES]
    hierarchies = [calendar]
    customer = "Sales[Country]"
    customer_column, month_column = "Country", "Year"
    customer_literal = f'"{selected_customer}"'
    column_names = None
    if customer_key == "hierarchy-level":
        dimensions = [d for d in dimensions if d["name"] not in {"Country", "Year"}]
        hierarchies.append({"name": "Customer", "dimension_kind": "standard", "levels": [
            {"name": "Country", "ordinal": 0,
             "key_attribute": {"id": "c0", "source": "physical_column", "data_type": "varchar"}},
        ]})
        customer = "Customer[Country]"
    elif uses_timestamp:
        calendar["date_config"] = {"source_attribute_id": "c4"}
        customer_column, month_column = "CreatedAt", "OrderMonth"
        column_names = {"Country": customer_column, "Year": month_column}
        dimensions = [{**d, "name": column_names.get(d["name"], d["name"])}
                      for d in _typed_dimensions(Country="timestamp")]
        hierarchies.append({"name": "Customer", "dimension_kind": "standard", "levels": [
            {"name": "CreatedAt", "ordinal": 0,
             "key_attribute": {"id": "c0", "source": "physical_column", "data_type": "timestamp"}},
        ]})
        customer = "Customer[CreatedAt]"
        customer_literal = 'DATETIME(2024, 1, 1, 0, 0, 42)'
        measures = [{**m, "date_dimension_column_id": "c0"} if m["name"] == "Orders" else m for m in measures]
        if customer_key == "independent-time-hierarchy":
            calendar["date_config"] = {"source_attribute_id": "order_calendar_date"}
            calendar["period_measure_matches"] = {"m-revenue-ytd": True}
            hierarchies[-1].update(
                dimension_kind="time",
                date_config={"source_attribute_id": "c0"},
                period_measure_matches={"m-revenue-ytd": False},
            )

    def rewrite(sql):
        # SQLite stores the timestamp as ISO text.
        sql = sql.replace(" AS TIMESTAMP)", " AS TEXT)")
        # Stand in for the router's YTD rewrite over the rows its WHERE admits.
        return sql.replace(
            'SUM("Revenue_ytd")',
            f'SUM(SUM("Revenue")) OVER (PARTITION BY "{customer_column}", '
            f'SUBSTRING("{month_column}", 1, 4) ORDER BY "{month_column}" ROWS UNBOUNDED PRECEDING)',
        )

    _, answer, _ = _run(
        f'EVALUATE FILTER(SUMMARIZECOLUMNS({customer}, Calendar[{period_level}], '
        '"YTD", [Revenue_ytd], "Share", DIVIDE([Revenue], CALCULATE([Revenue], ALLSELECTED()))), '
        f'AND({customer} = {customer_literal}, Calendar[{period_level}] = "2024-02"))',
        measures=measures, rows=rows, source_row_limit=source_row_limit, dimensions=dimensions, hierarchies=hierarchies,
        rewrite=rewrite, column_names=column_names,
    )
    assert answer == [{f"Sales[{customer_column}]": selected_customer, f"Sales[{month_column}]": "2024-02",
                       "[YTD]": 50, "[Share]": pytest.approx(8 / (source_row_limit + 50))}]


@pytest.mark.parametrize("expression", [
    "SUMX('Sales', [Revenue])",
    "RANKX('Sales', [Revenue])",
    "SUMX(FILTER('Sales', 'Sales'[Year] = \"2024\"), [Revenue])",
    "DIVIDE([Revenue], , 0)",  # an argument left out anywhere but RANKX's value
])
def test_report_measure_forms_not_answered_are_refused(expression):
    with pytest.raises(ValueError):
        _measure(expression)


@pytest.mark.parametrize("expression, expected", [
    ("9007199254740993", 9007199254740993),
    ("-9007199254740993", -9007199254740993),
    ("9223372036854775807", 9223372036854775807),
    ("-9223372036854775808", -9223372036854775808),
    ("9007199254740993 + 1", 9007199254740994),
    ("9007199254740993 - 9007199254740992", 1),
    ("9007199254740993 == 9007199254740992", False),
    ("VAR n = 9007199254740993 RETURN n", 9007199254740993),
    ("VAR n = 9007199254740993 VAR m = n + 2 RETURN m", 9007199254740995),
    ("VAR n = 9007199254740993 RETURN IF(TRUE(), n, BLANK())", 9007199254740993),
    ("VAR n = 9007199254740993 RETURN (VAR n = n + 2 RETURN n)", 9007199254740995),
])
def test_whole_numbers_remain_exact_through_evaluation_and_xmla(expression, expected):
    """G28R-02: an Int64 must not pass through a lossy double."""
    from src.dax.tabular_model import dax_cell

    plan, rows, _seen = _run(f'EVALUATE ROW("v", {expression})')
    assert rows == [{"[v]": expected}]
    kind = "boolean" if isinstance(expected, bool) else "int64"
    assert plan.columns() == [("[v]", kind)]
    assert dax_cell(rows[0]["[v]"], kind) == ("false" if kind == "boolean" else str(expected))


@pytest.mark.parametrize("expression, kind, expected", [
    ('VAR n = 9007199254740993 RETURN n', 'int64', '9007199254740993'),
    ('VAR n = "text" RETURN n', 'string', 'text'),
    ('VAR n = TRUE() RETURN n', 'boolean', 'true'),
    ('VAR n = 1.5 RETURN n', 'double', '1.5'),
    ('VAR n = [Orders] RETURN n', 'int64', '3'),
    ('VAR n = COUNT(Sales[Country]) RETURN n', 'int64', '4'),
])
def test_local_measure_variables_keep_their_xmla_type_and_value(expression, kind, expected):
    from xml.etree import ElementTree as ET
    from src.dax.tabular_model import dax_rowset

    plan, rows, _ = _run(f'DEFINE MEASURE Sales[X] = {expression} EVALUATE ROW("v", [X])')
    assert plan.columns() == [("[v]", kind)]
    root = ET.fromstring(dax_rowset(plan.columns(), rows))
    row, = root.iter('{urn:schemas-microsoft-com:xml-analysis:rowset}row')
    cell, = row
    assert cell.text == expected


@pytest.mark.parametrize("expression", [
    "VAR n = [Orders] RETURN n",
    "VAR n = Sales[Orders] RETURN n",
    "VAR n = [Orders] VAR m = n + 2 RETURN m - 2",
    "VAR n = [Orders] RETURN IF(TRUE(), n, BLANK())",
])
def test_direct_local_model_measure_preserves_int64_on_the_wire(expression):
    from xml.etree import ElementTree as ET
    from src.dax.tabular_model import dax_rowset

    value = 9007199254740993
    plan = plan_dax(f'EVALUATE ROW("v", {expression})', table_name="Sales",
                    measures_meta=MEASURES, dimensions_meta=DIMENSIONS,
                    hierarchy_meta=[], model_slug="demo")

    async def execute(_sql):
        # Model counts arrive from the governed router as exact integer text.
        return [{"__b0": str(value)}]

    rows = asyncio.run(plan.answer(execute))
    assert plan.columns() == [("[v]", "int64")]
    root = ET.fromstring(dax_rowset(plan.columns(), rows))
    row, = root.iter('{urn:schemas-microsoft-com:xml-analysis:rowset}row')
    cell, = row
    assert cell.text == str(value)


@pytest.mark.parametrize("dax", [
    'EVALUATE ROW("v", Geography[Amount])',
    'EVALUATE ROW("v", SUM(Geography[Amount]))',
    'DEFINE MEASURE Geography[X] = 1 EVALUATE ROW("v", [X])',
])
def test_a_hierarchy_cannot_qualify_a_measure_or_its_definition(dax):
    with pytest.raises(ValueError, match="Unknown DAX table 'Geography'"):
        _statements(dax)


def test_actual_table_measure_and_hierarchy_column_references_can_be_combined():
    seen = _statements('DEFINE MEASURE Fact[X] = Fact[Amount] '
                       'EVALUATE SUMMARIZECOLUMNS(Geography[Region], "v", Fact[X])')
    assert len(seen) == 1
    assert 'SUM("Amount")' in seen[0] and 'GROUP BY "region_dim"' in seen[0]


@pytest.mark.parametrize("function", ["ALL", "VALUES", "DISTINCT", "ALLNOBLANKROW", "REMOVEFILTERS"])
@pytest.mark.parametrize("arguments", ["NoSuchTable[Status]", "Sales[Missing]", "NoSuchTable", "42",
                                        "Sales[Status], NoSuchTable[Status]"])
def test_invalid_filter_tables_are_refused_before_execution(function, arguments):
    with pytest.raises(ValueError):
        _run(f'EVALUATE SUMMARIZECOLUMNS(Sales[Country], {function}({arguments}), "v", [Revenue])')


@pytest.mark.parametrize("filter_table", [
    'ALL()', 'REMOVEFILTERS()', 'ALL(Sales)', 'VALUES(Sales)', 'DISTINCT(Sales)',
    'ALLNOBLANKROW(Sales)', 'REMOVEFILTERS(Sales)', 'ALL(Sales[Status], Sales[Year])',
    'REMOVEFILTERS(Sales[Status], Sales[Year])', 'VALUES(Sales[Status])', 'DISTINCT(Sales[Status])',
    'ALLNOBLANKROW(Sales[Status])', 'KEEPFILTERS(ALL(Sales[Status]))',
])
def test_valid_unconstrained_filter_tables_preserve_the_answer(filter_table):
    _, rows, _ = _run(f'EVALUATE SUMMARIZECOLUMNS(Sales[Country], {filter_table}, "v", [Revenue])')
    assert sorted((r["Sales[Country]"], r["[v]"]) for r in rows) == [("DE", 30), ("US", 30)]


@pytest.mark.parametrize("suffix", [
    'ORDER BY [v] START AT 9007199254740993',
    '',
])
def test_large_integer_sort_keys_do_not_become_ties(suffix):
    """G28R-02: adjacent whole numbers stay distinct in paging and TOPN."""
    table = ('SUMMARIZECOLUMNS(Sales[Country], "v", '
             'IF(SELECTEDVALUE(Sales[Country]) = "DE", 9007199254740992, 9007199254740993))')
    dax = f'EVALUATE {table} {suffix}' if suffix else f'EVALUATE TOPN(1, {table}, [v], DESC)'
    _plan, rows, _seen = _run(dax)
    assert rows == [{"Sales[Country]": "US", "[v]": 9007199254740993}]


@pytest.mark.parametrize(("count", "expected"), [("1", {"DE", "US"}), ("0", set()), ("-1", set())])
def test_topn_keeps_rows_tied_at_the_boundary(count, expected):
    """Bug-12211: DE and US tie on revenue, so TOPN(1) returns both."""
    _plan, rows, _seen = _run(
        f'EVALUATE TOPN({count}, SUMMARIZECOLUMNS(Sales[Country], "r", [Revenue]), [r])'
    )
    assert {row["Sales[Country]"] for row in rows} == expected
    assert len(rows) == len(expected)


def test_table_scalar_variables_keep_whole_number_precision():
    """G28R-02: the table-function scalar path shares the numeric contract."""
    plan, rows, _seen = _run(
        'DEFINE VAR n = COUNTROWS(VALUES(Sales[Country])) '
        'EVALUATE ROW("v", 9007199254740993 + n)'
    )
    assert plan.columns() == [("[v]", "int64")]
    assert rows == [{"[v]": 9007199254740995}]


def test_rankx_keeps_adjacent_large_whole_numbers_distinct():
    """G28R-02: RANKX must not collapse its numeric keys to doubles."""
    _plan, rows, _seen = _measure(
        'RANKX(ALL(Sales[Country]), '
        'IF(SELECTEDVALUE(Sales[Country]) = "DE", 9007199254740992, 9007199254740993))'
    )
    assert [r["[X]"] for r in rows] == [2, 1]


@pytest.mark.parametrize("data_type, expression, expected", [
    ("numeric(38,30)", "MIN(Sales[Status]), 0.10000000000000001, DESC", [1, 1]),
    ("double precision", "MIN(Sales[Status]), 0.10000000000000001, ASC", [1, 1]),
    ("numeric(38,30)", "0.1, MIN(Sales[Status]), DESC", [1, 1]),
])
def test_rankx_compares_decimal_literals_with_members_by_type(data_type, expression, expected):
    _, rows, _ = _run(
        f'EVALUATE SUMMARIZECOLUMNS(Sales[Country], "rank", RANKX(ALL(Sales[Country]), {expression})) '
        'ORDER BY Sales[Country]',
        rows=[("DE", None, "0.1", None, 1, 1), ("US", None, "0.10000000000000001", None, 1, 1)],
        dimensions=_typed_dimensions(Status=data_type),
    )
    assert rows == [{"Sales[Country]": country, "[rank]": rank} for country, rank in zip(("DE", "US"), expected)]


@pytest.mark.parametrize("ties, exact_rank", [("SKIP", 3), ("DENSE", 2)])
def test_rankx_compares_the_boundary_with_each_ranked_value_by_type(ties, exact_rank):
    expression = 'IF(SELECTEDVALUE(Sales[Country]) = "US", MIN(Sales[Status]), 0.1)'
    members = [("DE", "0.1"), ("FR", "0.1"), ("US", "0.10000000000000001")]
    _, rows, _ = _run(
        f'EVALUATE ROW("Mixed rank", RANKX(ALL(Sales[Country]), {expression}, 0.10000000000000001, ASC, {ties}), '
        f'"Exact rank", RANKX(ALL(Sales[Country]), MIN(Sales[Status]), 0.10000000000000001, ASC, {ties}))',
        rows=[(country, None, member, None, 1, 1) for country, member in members],
        dimensions=_typed_dimensions(Status="numeric(38,30)"),
    )
    assert rows == [{"[Mixed rank]": 1, "[Exact rank]": exact_rank}]


@pytest.mark.parametrize("order", tuple(permutations(("whole", "approximate", "exact"))))
def test_rankx_orders_mixed_numbers_independently_of_input(order):
    expression = (
        'SWITCH(SELECTEDVALUE(Sales[Country]), "whole", 1000000000000000128, '
        '"approximate", 1000000000000000100.0, MIN(Sales[Status]))'
    )

    def order_members(sql):
        query = sqlglot.parse_one(sql, read="postgres")
        if query.args.get("group") is None:
            return sql
        cases = " ".join(f"WHEN '{member}' THEN {index}" for index, member in enumerate(order))
        return query.order_by(f'CASE "Country" {cases} END').sql(dialect="postgres")

    _, rows, _ = _run(
        'EVALUATE ROW('
        '"Equal", 1000000000000000128 = 1000000000000000100.0, '
        '"Exact Below", MIN(Sales[Status]) < (1000000000000000100.0 + 0), '
        f'"Exact Rank", RANKX(ALL(Sales[Country]), {expression}, MIN(Sales[Status]), ASC, SKIP), '
        f'"Whole Rank", RANKX(ALL(Sales[Country]), {expression}, 1000000000000000128 + 0, ASC, SKIP), '
        f'"Double Rank", RANKX(ALL(Sales[Country]), {expression}, 1000000000000000100.0 + 0, ASC, DENSE), '
        f'"Skip After Tie", RANKX(ALL(Sales[Country]), {expression}, MIN(Sales[Status]), DESC, SKIP), '
        f'"Dense After Tie", RANKX(ALL(Sales[Country]), {expression}, MIN(Sales[Status]), DESC, DENSE))',
        rows=[(member, None, "1000000000000000110", None, 1, 1) for member in order],
        dimensions=_typed_dimensions(Status="numeric(38,10)"), rewrite=order_members,
    )
    assert rows == [{"[Equal]": True, "[Exact Below]": True, "[Exact Rank]": 1,
                     "[Whole Rank]": 2, "[Double Rank]": 2, "[Skip After Tie]": 3, "[Dense After Tie]": 2}]


@pytest.mark.parametrize("function, expected, kind", [
    ("COUNTX", 2, "int64"), ("MINX", "Active", "string"), ("MAXX", "Closed", "string"),
    ("SUMX", None, "double"),
])
def test_member_iterators_apply_their_value_type_rules(function, expected, kind):
    """G28R-03: text is countable/orderable and is ignored by SUMX."""
    plan, rows, _seen = _run(
        f'EVALUATE ROW("v", {function}(VALUES(Sales[Status]), SELECTEDVALUE(Sales[Status])))'
    )
    assert rows == [{"[v]": expected}]
    assert plan.columns() == [("[v]", kind)]


def test_groupby_and_member_iterators_share_type_and_blank_rules():
    """G28R-03: CURRENTGROUP is the other consumer of iterator aggregation."""
    _plan, rows, _seen = _run(
        'DEFINE VAR core = SUMMARIZECOLUMNS(Sales[Country], Sales[Status]) '
        'EVALUATE GROUPBY(core, "count", COUNTX(CURRENTGROUP(), Sales[Status]), '
        '"first", MINX(CURRENTGROUP(), Sales[Status]), '
        '"total", SUMX(CURRENTGROUP(), Sales[Status]))'
    )
    assert rows == [{"[count]": 3, "[first]": "Active", "[total]": None}]


@pytest.mark.parametrize("flag, expected", [
    ("ASC", [2, 1]), ("1", [2, 1]), ("1.0", [2, 1]), ("TRUE", [2, 1]), ("TRUE()", [2, 1]),
    ("DESC", [1, 2]), ("0", [1, 2]), ("0.0", [1, 2]), ("FALSE", [1, 2]), ("FALSE()", [1, 2]),
])
def test_rankx_respects_equivalent_explicit_directions(flag, expected):
    """G28R-04: the value of an option decides, not its raw spelling."""
    _plan, rows, _seen = _measure(f'RANKX(ALL(Sales[Year]), [Revenue], , {flag})', group='Sales[Year]')
    assert [r["[X]"] for r in rows] == expected


@pytest.mark.parametrize("options", [", OOPS", ", 2", ", DESC, OOPS"])
def test_rankx_refuses_unknown_options_before_dispatch(options):
    """G28R-04: unsupported intent cannot silently select default ranking."""
    with pytest.raises(ValueError, match="RANKX.*order|RANKX.*ties"):
        _measure(f'RANKX(ALL(Sales[Year]), [Revenue], {options})', group='Sales[Year]')
