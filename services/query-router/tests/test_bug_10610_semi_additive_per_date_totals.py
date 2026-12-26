"""Bug-10610: semi-additive measures total each date across members first.

A semi-additive measure (closing balance, opening balance, minimum, maximum,
average of periods) was rendered as one aggregate over the raw fact rows:
``(ARRAY_AGG(bal ORDER BY d DESC) FILTER (WHERE bal IS NOT NULL))[1]`` and
``MIN/MAX/AVG(bal)``. With two accounts on each month-end the closing balance
was one arbitrary account's row (120) instead of both accounts' total (190),
and MIN/MAX/AVG ran over account rows instead of the per-date totals.

The rewriter now emits a placeholder that ``layer_semi_additive`` turns into an
inner step over the same governed relation (per-date totals as windows
partitioned by the output groups) and an outer aggregate (the period rule).

Test escape: the existing tests asserted the SQL text of the old expression
and every fixture had one row per date, so the multi-member case was never
executed. Guard: this file compiles real queries through parse -> binder ->
source SQL and EXECUTES them (SQLite, which runs the canonical SQL unchanged)
on multi-account fixtures, comparing with an independent reference of the
documented rule; it also pins the statement shape and the dialect output.
Tier: T3 (wrong numbers).
"""
from __future__ import annotations

import sqlite3
import types
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
import sqlglot
from sqlglot import exp

from conftest import attach_fixture_deployed_shape, make_agg_col, make_aggregate
from result_fakes import ScalarResult

from shared.db.models import (
    DataSource,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
)
from src.drill.semantic_builder import DrillCuration, DrillableHierarchy, build_drill_sql
from src.ir.logical_query import SemanticBindingError, UnsupportedSQL
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.calendar_support import (
    SEMI_ADDITIVE_PLACEHOLDER,
    _semi_additive_agg,
    layer_semi_additive,
)
from src.rewrite.aggregate import AggregateRewriteUnsupported, rewrite_for_aggregate
from src.rewrite.dialects import _transpile_to_dialect
from src.rewrite.query_rewriter import _build_source_sql
from src.semantic.binder import bind_query_to_model
from label_ids import label_id

pytestmark = pytest.mark.unit

_COLUMNS = {
    label_id("c-date"): ("snap_date", "date"),
    label_id("c-month"): ("snap_month", "text"),
    label_id("c-account"): ("account", "text"),
    label_id("c-region"): ("region", "text"),
    label_id("c-bal"): ("bal", "numeric"),
}


def _dim(id_, name, column_id, time_grain=None):
    return types.SimpleNamespace(
        id=id_, model_id=label_id("m1"), name=name, display_name=name,
        source_column_id=column_id, user_defined_attribute_id=None,
        is_time_dim=time_grain is not None, time_grain=time_grain,
    )


def _measure(id_, name, behavior):
    return types.SimpleNamespace(
        id=id_, model_id=label_id("m1"), name=name, display_name=name,
        measure_type="standard", default_agg="sum", is_additive=behavior is None,
        source_column_id=label_id("c-bal"), user_defined_attribute_id=None,
        expression=None, calc_agg_mode=None, variant_kind=None,
        variant_of_measure_id=None, variant_n=None, is_invalid=False,
        invalid_reason=None, semi_additive_behavior=behavior,
        semi_additive_account_column_id=None, resolved_date_col_id=None,
        # Bug-10929: a semi-additive measure works from its own default date
        # dimension; the model-wide finest-time pick these fixtures used to
        # rely on is gone. snap_date is the date that pick resolved to.
        date_dimension_column_id=label_id("c-date") if behavior else None,
        date_dimension_uda_id=None, resolved_calendar_id=None,
        calendar_model_table_id=None,
    )


DIMENSIONS = [
    _dim(label_id("d-date"), "snap_date", label_id("c-date"), "day"),
    _dim(label_id("d-month"), "snap_month", label_id("c-month"), "month"),
    _dim(label_id("d-account"), "account", label_id("c-account")),
    _dim(label_id("d-region"), "region", label_id("c-region")),
]
RULES = {
    "closing": "last_non_empty",
    "opening": "first_non_empty",
    "low": "min",
    "high": "max",
    "avg_bal": "avg_of_children",
}
MEASURES = [
    _measure(label_id(f"m-{name}"), name, rule) for name, rule in RULES.items()
] + [_measure(label_id("m-flow"), "flow", None)]


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return ScalarResult(self._rows)

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _FakeDB:
    async def execute(self, stmt):
        entity = stmt.column_descriptions[0]["entity"]
        if entity is ModelTable:
            return _Result([types.SimpleNamespace(
                id=label_id("t-fact"), model_id=label_id("m1"), physical_name="main.bal_fact",
                alias="bal_fact", table_type="fact", source_id=label_id("s1"),
            )])
        if entity is ModelColumn:
            return _Result([
                types.SimpleNamespace(
                    id=cid, model_table_id=label_id("t-fact"), column_name=name,
                    data_type=dtype,
                )
                for cid, (name, dtype) in _COLUMNS.items()
            ])
        if entity is Measure:
            return _Result(MEASURES)
        if entity in (Join, UserDefinedAttribute, DataSource):
            return _Result([])
        raise AssertionError(f"Unexpected entity: {entity!r}")

    async def get(self, model_cls, pk):
        return None


class _PolicyDB(_FakeDB):
    def __init__(self, restricted_column=None):
        self.restricted_column = restricted_column

    async def execute(self, statement):
        from shared.db.models import PersonaTagRestriction

        entity = statement.column_descriptions[0].get("entity")
        if entity is PersonaTagRestriction:
            return _Result(["private-columns"] if self.restricted_column else [])
        if any(getattr(getattr(column, "table", None), "name", None) == "data_tag_columns" for column in statement.selected_columns):
            return _Result([self.restricted_column] if self.restricted_column else [])
        try:
            return await super().execute(statement)
        except AssertionError:
            return _Result([])


def _binder_patches():
    from src.semantic.snapshot_resolver import DeployedShape

    names = {name for name, _ in _COLUMNS.values()}
    shape = DeployedShape(
        measures=MEASURES,
        dimensions=DIMENSIONS,
        hidden_column_ids=set(),
        physical_columns_all=names,
        physical_columns_visible=names,
        hierarchy_rows=[],
        columns_by_id={
            cid: {"id": cid, "column_name": name, "data_type": dtype}
            for cid, (name, dtype) in _COLUMNS.items()
        },
    )
    model = types.SimpleNamespace(
        id=label_id("m1"), slug="bank", display_name="bank",
        deployed_version_id="v1", project=None,
    )
    stack = ExitStack()
    stack.enter_context(patch(
        "src.semantic.binder._load_model", new=AsyncMock(return_value=model),
    ))
    stack.enter_context(patch(
        "src.semantic.binder.resolve_deployed_shape",
        new=AsyncMock(return_value=shape),
    ))
    return stack


async def _bound(raw_sql: str):
    lq = parse_sql_to_ir(raw_sql, str(label_id("m1")), protocol="jdbc")
    with _binder_patches():
        return await bind_query_to_model(lq, AsyncMock(), include_hidden=False)


async def _source_sql(raw_sql: str, dialect: str = "postgres") -> str:
    bound = await _bound(raw_sql)
    db = _FakeDB()
    await attach_fixture_deployed_shape(bound, db)
    # The default date of each measure is read from the deployed snapshot.
    bound.deployed_shape.dimensions = DIMENSIONS
    bound.deployed_shape.measures = MEASURES
    return await _build_source_sql(bound, db, target_dialect=dialect)


@pytest.mark.parametrize("mandatory,with_rls", [(False, False), (True, False), (False, True)])
@pytest.mark.asyncio
async def test_bug12157_outer_math_uses_completed_balance_and_scoped_rows(mandatory, with_rls):
    from src.rewrite.source_sql import rewrite_for_source
    from src.security.persona_gate import merge_default_filters

    statement = (
        'SELECT completed.*, SQRT(completed.closing) AS "Result" '
        'FROM (SELECT closing FROM bank GROUP BY ()) AS completed'
    )
    bound = await _bound(statement)
    database = _FakeDB()
    await attach_fixture_deployed_shape(bound, database)
    bound.deployed_shape.dimensions = DIMENSIONS
    bound.deployed_shape.measures = MEASURES
    if mandatory:
        merge_default_filters(types.SimpleNamespace(default_filters={str(label_id("d-region")): "GB"}), bound)
    owners = (("region", "bal_fact"),) if with_rls else None
    sql = await rewrite_for_source(bound, database, target_dialect="postgres", security_column_owners=owners)
    if with_rls:
        from src.routing.router import _inject_security_where
        from src.security import CompiledPredicate

        sql = _inject_security_where(sql, CompiledPredicate(
            sql_expression="region = 'GB'", active_rule_ids=("scoped-balances",),
            security_dimension_columns=("region",), security_column_owners=owners,
        ))
    rows = [("2026-01-01", "a", "GB", 50), ("2026-01-01", "b", "US", 50),
            ("2026-01-02", "a", "GB", 70), ("2026-01-02", "b", "US", 120)]
    names, values = _execute(sql, rows, include_columns=True)
    expected = 70 if mandatory or with_rls else 190
    assert names == ["closing", "Result"]
    assert values == [(expected, pytest.approx(expected ** 0.5))]


@pytest.mark.asyncio
async def test_bug12157_completed_math_retains_persona_date_refusal():
    from src.rewrite.source_sql import rewrite_for_source

    bound = await _bound('SELECT completed.*, SQRT(completed.closing) AS "Result" FROM (SELECT closing FROM bank GROUP BY ()) AS completed')
    database = _FakeDB()
    await attach_fixture_deployed_shape(bound, database)
    bound.deployed_shape.dimensions = DIMENSIONS
    bound.deployed_shape.measures = MEASURES
    bound.persona_date_surface = frozenset()
    with pytest.raises(SemanticBindingError, match="date|Date"):
        await rewrite_for_source(bound, database, target_dialect="postgres")


@pytest.mark.parametrize("measure,restricted_column,allowed", [
    ("closing", None, True), ("closing", label_id("c-account"), True),
    ("closing", label_id("c-bal"), False), ("flow", None, False),
])
@pytest.mark.parametrize("constant_rows", [False, True])
@pytest.mark.asyncio
async def test_bug12157_completed_math_binds_only_the_restricted_persona_surface(measure, restricted_column, allowed, constant_rows):
    from fastapi import HTTPException
    from src.rewrite.source_sql import rewrite_for_source
    from src.security.persona_gate import bind_query_with_persona_surface, merge_default_filters

    persona = types.SimpleNamespace(
        id="balance-persona", model_id=label_id("m1"), name="Balances",
        included_measure_ids=[label_id("m-closing")], included_dimension_ids=[label_id("d-date"), label_id("d-region")],
        included_hierarchy_ids=[], default_filters={str(label_id("d-region")): "GB"},
    )
    # Bug-12540: literal row restoration cannot widen the admitted field surface.
    statement = f'SELECT completed.*, SQRT(completed.{measure}) AS "Result" FROM (SELECT {measure} FROM bank GROUP BY ()) AS completed'
    if constant_rows:
        statement += ' CROSS JOIN (VALUES (0), (1)) AS restored(k)'
    query = parse_sql_to_ir(statement, str(label_id("m1")))
    database = _PolicyDB(restricted_column)
    with _binder_patches():
        if not allowed:
            with pytest.raises(HTTPException) as error:
                await bind_query_with_persona_surface(query, database, persona=persona)
            assert error.value.status_code == 403
            return
        bound = await bind_query_with_persona_surface(query, database, persona=persona)
    assert bound.completed_model_derivation
    merge_default_filters(persona, bound)
    await attach_fixture_deployed_shape(bound, database)
    bound.deployed_shape.dimensions = DIMENSIONS
    bound.deployed_shape.measures = MEASURES
    sql = await rewrite_for_source(bound, database, target_dialect="postgres")
    rows = [("2026-01-02", "a", "GB", 70), ("2026-01-02", "b", "US", 120)]
    if constant_rows:
        values = (await _execute_isolated_postgres_math([sql]))[0]
        assert len(values) == 2
        assert all(row['closing'] == 70 and float(row['Result']) == pytest.approx(70 ** 0.5) for row in values)
    else:
        assert _execute(sql, rows) == [(70, pytest.approx(70 ** 0.5))]


@pytest.mark.asyncio
@pytest.mark.parametrize("include_rows", [False, True])
async def test_bug12157_field_free_completed_math_needs_no_visible_model_fields(include_rows):
    from src.rewrite.source_sql import rewrite_for_source
    from src.security.persona_gate import bind_query_with_persona_surface

    persona = types.SimpleNamespace(
        id="no-fields", model_id=label_id("m1"), name="No fields",
        no_measure_access=True, no_dimension_access=True,
        included_measure_ids=[], included_dimension_ids=[], included_hierarchy_ids=[],
        default_filters={},
    )
    query = parse_sql_to_ir(
        'SELECT context.*, PI() AS "Result" FROM (SELECT 1 AS context_value FROM bank GROUP BY ()) AS context',
        str(label_id("m1")),
    )
    database = _PolicyDB()
    with _binder_patches():
        bound = await bind_query_with_persona_surface(query, database, persona=persona)
    assert bound.completed_model_derivation
    assert bound.resolved_measures == []
    assert bound.resolved_dimensions == []
    await attach_fixture_deployed_shape(bound, database)
    bound.deployed_shape.dimensions = DIMENSIONS
    bound.deployed_shape.measures = MEASURES
    sql = await rewrite_for_source(bound, database, target_dialect="postgres")
    results = await _execute_isolated_postgres_math([sql], include_rows=include_rows)
    assert results == [[{"context_value": 1, "Result": pytest.approx(3.141592653589793)}]]


@pytest.fixture(scope="module")
def native_mathematical_requests():
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys

    gateway = Path(__file__).resolve().parents[2] / "gateway"
    environment = dict(os.environ, PYTHONPATH=str(gateway.parents[1]))
    program = """
import json
import importlib
importlib.import_module('pytest')
from src.dax.xmla_server import _mdx_to_sql, _routed_mathematical_members
from src.dax.ts_mdx_parser import parse_mdx
from src.dax.mdx_calc_members import parse_calc_members, plan_aggregate_requeried, build_requery_sql, CalcMember
from src.dax.mdx_mathematical_sql import restored_mathematical_sql
metadata = [{'name': 'closing', 'default_agg': 'sum', 'semi_additive_behavior': 'last_non_empty', 'measure_type': 'standard', 'is_additive': False}]
requests = {}
for key, expression, row_axis in [('total', 'Sqr([Measures].[closing])', ''), ('detail', 'Sqr([Measures].[closing])', ', [region].[region].Members ON 1'), ('composition', 'Round(Sqr([Measures].[closing]), 2)', '')]:
    mdx = f"WITH MEMBER [Measures].[Result] AS '{expression}' SELECT {{[Measures].[Result]}} ON 0{row_axis} FROM [bank]"
    calcs = parse_calc_members(parse_mdx(mdx).with_members)
    requests[key] = _mdx_to_sql(mdx, metadata, [{'name': 'region'}], model_slug='bank', calc_members=calcs)[0]
mdx = "WITH MEMBER [Measures].[Result] AS 'Sqr([Measures].[closing])' MEMBER [region].[region].[Both] AS 'Aggregate({[region].[region].&[GB], [region].[region].&[US]})' SELECT {[Measures].[Result]} ON 0, {[region].[region].Members, [region].[region].[Both]} ON 1 FROM [bank]"
calcs = parse_calc_members(parse_mdx(mdx).with_members)
routed = _routed_mathematical_members(mdx, calcs)
_mdx_to_sql(mdx, metadata, [{'name': 'region'}], model_slug='bank', calc_members=calcs)
specs = plan_aggregate_requeried(calcs, metadata, 'bank', ['region'], [{'region': 'GB', 'closing': 70, 'Result': 0}, {'region': 'US', 'closing': 120, 'Result': 0}], queried_measures={'closing', 'Result'}, mathematical_members=routed, mathematical_inputs=['closing'])
assert sum(bool(spec.mathematical_members) for spec in specs) == 1
requests['custom_group'] = [build_requery_sql(spec) for spec in specs]
mdx = "WITH MEMBER [Measures].[Draw] AS 'Rnd()' MEMBER [Measures].[Squared] AS 'Power([Measures].[Draw], 2)' SELECT {[Measures].[Draw], [Measures].[Squared]} ON 0 FROM [bank]"
requests['random'] = _mdx_to_sql(mdx, metadata, [], model_slug='bank', calc_members=parse_calc_members(parse_mdx(mdx).with_members))[0]
restored = [CalcMember(name='Result', expression='CoalesceEmpty(Sqr([Measures].[closing]), 7)', calc_type='governed_math')]
requests['restored'] = restored_mathematical_sql(restored, ['closing'], 'bank', 2)[0]
print(json.dumps(requests))
"""
    result = subprocess.run([sys.executable, "-c", program], cwd=gateway, env=environment,
                            capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


@pytest.mark.parametrize('mandatory,with_rls', [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize('restricted_column', [None, pytest.param(label_id('c-bal'), id='c-bal')])
@pytest.mark.parametrize('include_rows', [False, True])
@pytest.mark.asyncio
async def test_restored_math_retains_scoped_context_and_cardinality(native_mathematical_requests, mandatory, with_rls, restricted_column, include_rows):
    """Bug-12540: real gateway restoration binds a field-free persona context."""
    from src.rewrite.source_sql import rewrite_for_source
    from src.security.persona_gate import bind_query_with_persona_surface, merge_default_filters

    persona = types.SimpleNamespace(
        id='no-fields', model_id=label_id('m1'), name='No fields',
        no_measure_access=True, no_dimension_access=True,
        included_measure_ids=[], included_dimension_ids=[], included_hierarchy_ids=[],
        default_filters={str(label_id("d-region")): "GB"} if mandatory else {},
    )
    query = parse_sql_to_ir(native_mathematical_requests['restored'], str(label_id('m1')))
    database = _PolicyDB(restricted_column)
    with _binder_patches():
        bound = await bind_query_with_persona_surface(query, database, persona=persona)
    assert bound.completed_model_derivation
    assert bound.resolved_measures == bound.resolved_dimensions == []
    merge_default_filters(persona, bound)
    await attach_fixture_deployed_shape(bound, database)
    bound.deployed_shape.dimensions = DIMENSIONS
    bound.deployed_shape.measures = MEASURES
    owners = (('region', 'bal_fact'),) if with_rls else None
    source_tables = {}
    sql = await rewrite_for_source(bound, database, target_dialect='postgres', security_column_owners=owners,
                                   source_tables=source_tables)
    # The completed relation must retain integration's source identities as
    # well as the arithmetic branch's scoped values and restored row count.
    assert set(source_tables) == {label_id('t-fact')}
    assert source_tables[label_id('t-fact')].source_id == label_id('s1')
    if with_rls:
        from src.routing.router import _inject_security_where
        from src.security import CompiledPredicate

        sql = _inject_security_where(sql, CompiledPredicate(
            sql_expression="region = 'GB'", active_rule_ids=('scoped-balances',),
            security_dimension_columns=('region',), security_column_owners=owners,
        ))
    # A scalar count over the same rewritten inner context proves row policies
    # filter its source scan, even though the aggregate restores an empty context.
    tree = sqlglot.parse_one(sql, read='postgres')
    tables = list(tree.find_all(exp.Table))
    assert len(tables) == 1
    scan = tables[0].find_ancestor(exp.Select).copy()
    scan.set('expressions', [exp.alias_(exp.Count(this=exp.Star()), 'visible_rows')])
    scan.set('group', None)
    results, context = await _execute_isolated_postgres_math([sql, scan.sql(dialect='postgres')], include_rows=include_rows)
    expected_rows = (2 if mandatory or with_rls else 4) if include_rows else 0
    assert context == [{'visible_rows': expected_rows}]
    assert len(results) == 2
    assert {row['mdx_restored_row'] for row in results} == {0, 1}
    assert all(row['closing'] is None and row['Result'] == 7 for row in results)


@pytest.mark.parametrize("kind", ["total", "detail", "composition", "custom_group", "restored", "random"])
@pytest.mark.asyncio
async def test_bug12157_native_request_reaches_completed_source_values(native_mathematical_requests, kind):
    from src.rewrite.source_sql import rewrite_for_source

    statements = native_mathematical_requests[kind]
    if isinstance(statements, str):
        statements = [statements]
    queries = []
    for statement in statements:
        bound = await _bound(statement)
        database = _FakeDB()
        await attach_fixture_deployed_shape(bound, database)
        bound.deployed_shape.dimensions = DIMENSIONS
        bound.deployed_shape.measures = MEASURES
        queries.append(await rewrite_for_source(bound, database, target_dialect="postgres"))
    results = await _execute_isolated_postgres_math(queries)
    if kind == "custom_group":
        base = [rows for rows in results if rows and "Result" not in rows[0]]
        assert all(len(rows) == 1 and next(iter(rows[0].values())) == 190 for rows in base)
        results = [rows for rows in results if rows and "Result" in rows[0]]
    assert len(results) == 1
    rows = results[0]
    if kind == "random":
        assert len(rows) == 1
        assert 0 <= rows[0]["Draw"] < 1
        assert rows[0]["Squared"] == pytest.approx(rows[0]["Draw"] ** 2)
    elif kind == "detail":
        assert {row["region"]: float(row["Result"]) for row in rows} == {
            "GB": pytest.approx(70 ** 0.5), "US": pytest.approx(120 ** 0.5),
        }
    elif kind == "restored":
        assert len(rows) == 2
        assert all(row["closing"] is None and row["Result"] == 7 for row in rows)
    else:
        assert len(rows) == 1
        expected = 13.78 if kind == "composition" else 190 ** 0.5
        assert float(rows[0]["Result"]) == pytest.approx(expected)


@pytest.mark.asyncio
async def test_bug12157_completed_derivation_retains_query_division_rules():
    from src.rewrite.source_sql import rewrite_for_source

    bound = await _bound('SELECT completed.closing / 0 AS "Result" FROM (SELECT closing FROM bank GROUP BY ()) AS completed')
    database = _FakeDB()
    await attach_fixture_deployed_shape(bound, database)
    bound.deployed_shape.dimensions = DIMENSIONS
    bound.deployed_shape.measures = MEASURES
    sql = await rewrite_for_source(bound, database, target_dialect="postgres")
    assert await _execute_isolated_postgres_math([sql]) == [[{"Result": None}]]


async def _execute_isolated_postgres_math(queries, *, include_rows=True):
    import os
    from datetime import date
    import asyncpg
    from shared.source_executor import SourceConnection

    dsn = os.environ.get("TESSALLITE_MATH_TEST_DSN")
    if not dsn:
        pytest.skip("TESSALLITE_MATH_TEST_DSN must name an isolated PostgreSQL fixture")
    connection = await asyncpg.connect(dsn)
    transaction = connection.transaction()
    await transaction.start()
    try:
        await connection.execute("CREATE SCHEMA main")
        await connection.execute("CREATE TABLE main.bal_fact(snap_date date, snap_month text, account text, region text, bal numeric)")
        population = [
            (date(2026, 1, 1), "2026-01", "a", "GB", 50),
            (date(2026, 1, 1), "2026-01", "b", "US", 50),
            (date(2026, 1, 2), "2026-01", "a", "GB", 70),
            (date(2026, 1, 2), "2026-01", "b", "US", 120),
        ]
        if include_rows:
            await connection.executemany("INSERT INTO main.bal_fact VALUES ($1, $2, $3, $4, $5)", population)
        return [await SourceConnection(connection, "postgresql").fetch(sql) for sql in queries]
    finally:
        await transaction.rollback()
        await connection.close()


def _execute(sql: str, rows, *, include_columns: bool = False):
    """Run the canonical SQL on SQLite (``main`` is SQLite's own schema)."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE bal_fact "
            "(snap_date TEXT, snap_month TEXT, account TEXT, region TEXT, bal NUMERIC)"
        )
        conn.executemany(
            "INSERT INTO bal_fact VALUES (?, ?, ?, ?, ?)",
            [(d, d[:7], a, r, v) for d, a, r, v in rows],
        )
        cursor = conn.execute(sql)
        result = cursor.fetchall()
        if include_columns:
            return [description[0] for description in cursor.description], result
        return result
    finally:
        conn.close()


def _reference(rows, key) -> dict:
    """The documented rule, computed independently: total each date across
    the members inside the group, then apply the period rule to the dates."""
    out: dict = {}
    groups: dict = {}
    for d, a, r, v in rows:
        groups.setdefault(key(d, a, r), []).append((d, v))
    for group, items in groups.items():
        totals: dict[str, float] = {}
        for d, v in items:
            if d is None or v is None:
                continue
            totals[d] = totals.get(d, 0) + v
        dates = sorted(totals)
        out[group] = {
            "closing": totals[dates[-1]] if dates else None,
            "opening": totals[dates[0]] if dates else None,
            "low": min(totals.values()) if dates else None,
            "high": max(totals.values()) if dates else None,
            "avg_bal": sum(totals.values()) / len(dates) if dates else None,
        }
    return out


TWO_ACCOUNTS = [
    ("2025-01-31", "A", "EU", 100), ("2025-01-31", "B", "EU", 50),
    ("2025-02-28", "A", "EU", 120), ("2025-02-28", "B", "EU", 70),
]
ONE_ACCOUNT = [r for r in TWO_ACCOUNTS if r[1] == "A"]
NULL_GAP = TWO_ACCOUNTS + [
    ("2025-03-31", "A", "EU", None), ("2025-03-31", "B", "EU", None),
]
MIXED_NULLS = TWO_ACCOUNTS + [
    ("2025-03-31", "A", "EU", 130), ("2025-03-31", "B", "EU", None),
]
TWO_REGIONS = TWO_ACCOUNTS + [
    ("2025-01-15", "C", "US", 10), ("2025-02-10", "C", "US", 30),
    ("2025-02-10", "D", "US", 5), ("2025-02-20", "D", "US", None),
]

_SELECT = "closing, opening, low, high, avg_bal"


@pytest.mark.parametrize(
    "name,override,children,parent",
    [
        ("closing", "AS_DEFINED", [("A", 120), ("B", 70)], 190),
        ("opening", "AS_DEFINED", [("A", 100), ("B", 50)], 150),
        ("closing", "SUM", [("A", 220), ("B", 120)], 340),
    ],
)
async def test_hierarchy_drill_reconciles_with_pivot_balance(name, override, children, parent):
    model = types.SimpleNamespace(id=label_id("m1"), slug="bank", deployed_version_id="v1")
    measure = next(measure for measure in MEASURES if measure.name == name)
    hierarchy = DrillableHierarchy(
        label_id("h-geography"), "Geography", "Region", 0, "Account", 1,
        label_id("d-account"), "account", "Account",
    )
    prefix = "src.drill.semantic_builder."
    with (
        patch(prefix + "_drill_inputs", new=AsyncMock(return_value=(model, measure, None))),
        patch(prefix + "_load_curation", new=AsyncMock(return_value=DrillCuration(
            detail_dim_names=[], joined_dim_names=[], row_limit_override=None,
            fact_table=None, tiebreaker_dim_names=(), source_join_path=[],
        ))),
        patch(prefix + "_load_dimensions_by_name", new=AsyncMock(return_value={"region": DIMENSIONS[3]})),
        patch(prefix + "_find_drillable_hierarchies", new=AsyncMock(return_value=[hierarchy])),
    ):
        drill_sql, _, _, _, _, mode, *_ = await build_drill_sql(
            measure_id=measure.id, hierarchy_id=hierarchy.hierarchy_id,
            grouping_levels=[{"column": "region", "op": "eq", "value": "EU"}],
            override_agg=override, db=AsyncMock(),
        )

    assert mode == "hierarchy"
    drilled = _execute(await _source_sql(drill_sql), TWO_REGIONS)
    projection = f"SUM({name})" if override == "SUM" else name
    pivot_sql = await _source_sql(
        f"SELECT region, {projection} FROM bank WHERE region = 'EU' GROUP BY region"
    )
    assert drilled == children
    assert _execute(pivot_sql, TWO_REGIONS) == [("EU", parent)]
    assert sum(value for _, value in drilled) == parent


def _by_name(row, offset=0):
    return dict(zip(RULES, row[offset:offset + len(RULES)]))


@pytest.mark.asyncio
async def test_two_accounts_known_answer():
    """The live example from the issue: closing 190, opening 150, minimum
    150, maximum 190, average of periods 170 (was 120/100/50/120/85)."""
    sql = await _source_sql(f"SELECT region, {_SELECT} FROM bank GROUP BY region")
    rows = _execute(sql, TWO_ACCOUNTS)
    assert len(rows) == 1
    assert rows[0][0] == "EU"
    assert _by_name(rows[0], 1) == {
        "closing": 190, "opening": 150, "low": 150, "high": 190, "avg_bal": 170,
    }


@pytest.mark.asyncio
async def test_calculated_measure_projection_occurrences_keep_each_alias(monkeypatch):
    """Bug-10731: repeated calculated projections retain values and order.

    Test escape: the source measure path covered repeated native measures, but
    not repeated per-row calculated measures. Guard: both aliases receive the
    calculated result in their original positions. Tier: T3 (wrong result shape).
    """
    margin = _measure(label_id("m-margin"), "margin", None)
    margin.measure_type = "calculated"
    margin.default_agg = "sum"
    margin.expression = 'measure("flow") * 2'
    margin.calc_agg_mode = "per_row_then_aggregate"
    margin.source_column_id = None
    monkeypatch.setattr(
        __import__(__name__), "MEASURES", [*MEASURES, margin],
    )

    bound = await _bound(
        "SELECT region, margin AS first_margin, margin AS second_margin "
        "FROM bank GROUP BY region"
    )
    db = _FakeDB()
    await attach_fixture_deployed_shape(bound, db)
    bound.deployed_shape.measures = MEASURES
    bound.deployed_shape.dimensions = DIMENSIONS
    # Resolve calculated dependencies from the same pinned fixture snapshot as
    # the selected calculated measure; the expression/source renderer remains
    # real.
    with patch(
        "src.semantic.snapshot_resolver.resolve_deployed_shape",
        new=AsyncMock(return_value=bound.deployed_shape),
    ):
        sql = await _build_source_sql(bound, db, target_dialect="postgres")
    calc_rows = [
        ("2025-02-28", "A", "EU", 10),
        ("2025-02-28", "B", "EU", 20),
    ]
    columns, rows = _execute(sql, calc_rows, include_columns=True)

    assert columns == ["region", "first_margin", "second_margin"]
    assert rows == [("EU", 60, 60)]


@pytest.mark.asyncio
async def test_single_account_unchanged():
    sql = await _source_sql(f"SELECT region, {_SELECT} FROM bank GROUP BY region")
    rows = _execute(sql, ONE_ACCOUNT)
    assert _by_name(rows[0], 1) == {
        "closing": 120, "opening": 100, "low": 100, "high": 120, "avg_bal": 110,
    }


@pytest.mark.asyncio
async def test_null_gap_date_is_not_a_period():
    """A date on which every member is empty is skipped by every rule."""
    sql = await _source_sql(f"SELECT region, {_SELECT} FROM bank GROUP BY region")
    rows = _execute(sql, NULL_GAP)
    assert _by_name(rows[0], 1) == {
        "closing": 190, "opening": 150, "low": 150, "high": 190, "avg_bal": 170,
    }


@pytest.mark.asyncio
async def test_same_date_with_mixed_nulls_totals_the_values_present():
    sql = await _source_sql(f"SELECT region, {_SELECT} FROM bank GROUP BY region")
    rows = _execute(sql, MIXED_NULLS)
    got = _by_name(rows[0], 1)
    assert got["closing"] == 130
    assert got["opening"] == 150
    assert got["low"] == 130
    assert got["high"] == 190
    assert got["avg_bal"] == pytest.approx((150 + 190 + 130) / 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture", [TWO_ACCOUNTS, NULL_GAP, MIXED_NULLS, TWO_REGIONS])
@pytest.mark.parametrize(
    "grain, key",
    [
        ("region", lambda d, a, r: (r,)),
        ("account", lambda d, a, r: (a,)),
        ("snap_month", lambda d, a, r: (d[:7],)),
        ("region, snap_month", lambda d, a, r: (r, d[:7])),
        ("snap_date", lambda d, a, r: (d,)),
    ],
)
async def test_every_grain_matches_the_reference(fixture, grain, key):
    sql = await _source_sql(f"SELECT {grain}, {_SELECT} FROM bank GROUP BY {grain}")
    width = len(grain.split(","))
    expected = _reference(fixture, key)
    got = {tuple(row[:width]): _by_name(row, width) for row in _execute(sql, fixture)}
    assert got.keys() == expected.keys()
    for group, values in expected.items():
        for name, value in values.items():
            assert got[group][name] == pytest.approx(value), (grain, group, name, sql)


@pytest.mark.asyncio
async def test_filter_applies_before_the_per_date_totals():
    """The WHERE (persona filters, CLS/RLS predicates) stays inside the inner
    step, so a filtered-out member never enters a date total."""
    sql = await _source_sql(
        "SELECT region, closing FROM bank WHERE account = 'A' GROUP BY region"
    )
    tree = sqlglot.parse_one(sql, read="postgres")
    assert tree.args.get("where") is None
    inner = tree.args["from_"].this.this
    assert inner.args["where"] is not None
    assert _execute(sql, TWO_ACCOUNTS) == [("EU", 120)]


@pytest.mark.asyncio
async def test_additive_measure_beside_semi_additive_is_unchanged():
    sql = await _source_sql("SELECT region, closing, flow FROM bank GROUP BY region")
    assert _execute(sql, TWO_ACCOUNTS) == [("EU", 190, 340)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("projection", "expected", "aliases"),
    [
        (
            "closing AS first_value, closing AS second_value",
            ("EU", 190, 190),
            ["region", "first_value", "second_value"],
        ),
        (
            "flow AS first_value, flow AS second_value",
            ("EU", 340, 340),
            ["region", "first_value", "second_value"],
        ),
        (
            "closing AS first_value, SUM(closing) AS summed_value, "
            "closing AS second_value",
            ("EU", 190, 340, 190),
            ["region", "first_value", "summed_value", "second_value"],
        ),
        (
            "SUM(closing) AS summed_value, closing AS first_value, "
            "closing AS second_value",
            ("EU", 340, 190, 190),
            ["region", "summed_value", "first_value", "second_value"],
        ),
        (
            "closing AS first_value, closing AS second_value, "
            "SUM(closing) AS summed_value",
            ("EU", 190, 190, 340),
            ["region", "first_value", "second_value", "summed_value"],
        ),
    ],
    ids=["closing-bare", "flow-bare", "interleaved", "aggregate-first", "aggregate-last"],
)
async def test_repeated_bare_measure_projections_keep_owner_values_and_alias_order(
    projection, expected, aliases,
):
    """Bug-10703: every requested occurrence keeps its owner value and position."""
    rendered = await _source_sql(
        f"SELECT region, {projection} FROM bank GROUP BY region"
    )
    assert _execute(rendered, TWO_ACCOUNTS) == [expected]
    tree = sqlglot.parse_one(rendered, read="postgres")
    assert [item.alias_or_name for item in tree.expressions] == aliases


@pytest.mark.asyncio
async def test_explicit_aggregate_keeps_the_requested_function():
    """``SUM(closing)`` is an explicit request (the XMLA proxy form) and is
    not layered."""
    sql = await _source_sql("SELECT region, SUM(closing) FROM bank GROUP BY region")
    assert "tessallite_sa" not in sql
    assert _execute(sql, TWO_ACCOUNTS) == [("EU", 340)]


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture", [TWO_ACCOUNTS, NULL_GAP, MIXED_NULLS, TWO_REGIONS])
async def test_empty_grouping_returns_one_row_by_the_rule(fixture):
    """``GROUP BY ()`` (the Excel grand total) aggregates every bare measure
    to one row: semi-additive measures by their period rule over the per-date
    totals, additive ones by their default aggregate (Bug-10625)."""
    sql = await _source_sql(f"SELECT {_SELECT}, flow FROM bank GROUP BY ()")
    rows = _execute(sql, fixture)
    assert len(rows) == 1
    expected = _reference(fixture, lambda d, a, r: ())[()]
    got = _by_name(rows[0])
    for name, value in expected.items():
        assert got[name] == pytest.approx(value), (name, sql)
    assert rows[0][len(RULES)] == sum(v for *_, v in fixture if v is not None)


@pytest.mark.asyncio
async def test_empty_grouping_keeps_explicit_aggregates_and_filters():
    sql = await _source_sql("SELECT SUM(flow) FROM bank GROUP BY ()")
    assert _execute(sql, TWO_ACCOUNTS) == [(340,)]
    sql = await _source_sql(
        "SELECT closing FROM bank WHERE account = 'A' GROUP BY ()"
    )
    assert _execute(sql, TWO_ACCOUNTS) == [(120,)]


@pytest.mark.asyncio
async def test_without_group_by_a_bare_measure_stays_a_row_read():
    """Drill-through builds on the ungrouped shape: one value per fact row."""
    sql = await _source_sql("SELECT closing FROM bank")
    assert sorted(_execute(sql, TWO_ACCOUNTS)) == [(50,), (70,), (100,), (120,)]


@pytest.mark.asyncio
async def test_empty_grouping_refuses_an_ungrouped_dimension():
    with pytest.raises(Exception, match="GROUP BY"):
        await _source_sql("SELECT region, closing FROM bank GROUP BY ()")


def test_empty_grouping_never_shares_a_cache_key_with_the_row_read():
    detail = parse_sql_to_ir("SELECT closing FROM bank", str(label_id("m1")), protocol="jdbc")
    total = parse_sql_to_ir("SELECT closing FROM bank GROUP BY ()", str(label_id("m1")), protocol="jdbc")
    assert total.explicit_empty_grouping and not detail.explicit_empty_grouping
    assert total.query_fingerprint != detail.query_fingerprint


def test_grand_total_partitions_by_date_only():
    flat = (
        'SELECT ' + _semi_additive_agg("last_non_empty", '"f"."bal"', '"f"."d"')
        + ' AS "closing", ' + _semi_additive_agg("max", '"f"."bal"', '"f"."d"')
        + ' AS "high" FROM "main"."bal_fact" AS "f"'
    )
    sql = layer_semi_additive(flat)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE bal_fact (d TEXT, bal NUMERIC)")
    conn.executemany(
        "INSERT INTO bal_fact VALUES (?, ?)",
        [("2025-01-31", 100), ("2025-01-31", 50), ("2025-02-28", 120), ("2025-02-28", 70)],
    )
    assert conn.execute(sql).fetchall() == [(190, 190)]


def test_placeholder_shape_and_no_plain_aggregate_without_a_date():
    ph = _semi_additive_agg("last_non_empty", '"t"."balance"', '"t"."d"')
    assert ph == (
        f"{SEMI_ADDITIVE_PLACEHOLDER}('last_non_empty', \"t\".\"balance\", \"t\".\"d\")"
    )
    # Bug-10929: without the measure's default date no rule is rendered. The
    # plain MIN / MAX / AVG over the rows that min, max and avg_of_children
    # used to fall back to is a different number from the per-date rule.
    for rule in ("min", "max", "avg_of_children", "last_non_empty", "first_non_empty"):
        with pytest.raises(SemanticBindingError):
            _semi_additive_agg(rule, '"t"."balance"', None)


def test_statement_without_placeholder_is_unchanged():
    sql = 'SELECT SUM("f"."x") AS "x" FROM "s"."f" AS "f" GROUP BY "f"."y"'
    assert layer_semi_additive(sql) is sql


def test_grouping_sets_are_refused_with_the_typed_fallback():
    flat = (
        'SELECT "f"."r" AS "r", '
        + _semi_additive_agg("last_non_empty", '"f"."bal"', '"f"."d"')
        + ' AS "closing" FROM "s"."f" AS "f" GROUP BY GROUPING SETS (("f"."r"), ())'
    )
    with pytest.raises(UnsupportedSQL):
        layer_semi_additive(flat)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dialect", ["postgres", "bigquery", "snowflake", "redshift", "tsql"],
)
async def test_every_dialect_renders_the_layered_statement(dialect, monkeypatch):
    """The layering is dialect-neutral SQL (windows, CASE, plain aggregates)
    transpiled by sqlglot; no placeholder and no ARRAY_AGG reach any source."""
    monkeypatch.setitem(_COLUMNS, label_id("c-bal"), ("bal", "bigint"))
    out = await _source_sql(f"SELECT region, {_SELECT} FROM bank GROUP BY region", dialect)
    assert SEMI_ADDITIVE_PLACEHOLDER not in out.upper()
    assert "ARRAY_AGG" not in out.upper()
    assert "OVER (PARTITION BY" in out.upper()
    tree = sqlglot.parse_one(out, read=dialect)
    assert isinstance(tree.args["from_"].this, exp.Subquery)


def _region_aggregate():
    closing = next(m for m in MEASURES if m.name == "closing")
    return make_aggregate(["region"], [make_agg_col(closing, "sum")])


@pytest.mark.asyncio
async def test_aggregate_route_refuses_a_bare_semi_additive_measure():
    """The stored ``closing__sum`` is a plain SUM over the fact rows (340 in
    the two-account example), not the closing balance (190). The aggregate
    rewriter refuses, so the router serves the source route and both routes
    return the same number."""
    bound = await _bound("SELECT region, closing FROM bank GROUP BY region")
    with pytest.raises(AggregateRewriteUnsupported):
        rewrite_for_aggregate(bound, _region_aggregate())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "projection",
    [
        "closing AS defined_value, SUM(closing) AS summed_value",
        "SUM(closing) AS summed_value, closing AS defined_value",
    ],
)
async def test_aggregate_route_refuses_each_bare_semi_additive_occurrence(projection):
    """MAIN-04 / Bug-10626: the SUM occurrence cannot make the separate bare
    closing projection safe for a cached aggregate."""
    bound = await _bound(
        f"SELECT region, {projection} FROM bank GROUP BY region"
    )
    with pytest.raises(AggregateRewriteUnsupported, match="semi-additive"):
        rewrite_for_aggregate(bound, _region_aggregate())


@pytest.mark.asyncio
async def test_aggregate_route_serves_an_explicit_sum_like_the_source():
    """``SUM(closing)`` is a plain SUM on both routes (source: 340 above)."""
    bound = await _bound("SELECT region, SUM(closing) FROM bank GROUP BY region")
    sql = rewrite_for_aggregate(bound, _region_aggregate())
    assert "closing__sum" in sql


# ---------------------------------------------------------------------------
# A value filter (HAVING) on a semi-additive measure tests the value returned.
#
# Bug-10656: ``HAVING closing > v`` resolved the bare measure to its physical
# column (a fact row), and the XMLA gateway sent ``HAVING SUM(closing) > v``
# (the sum of every balance row), so a filter kept members whose shown closing
# balance failed it. A bare semi-additive measure in HAVING is now the same
# grouped value the SELECT returns (the period rule over per-date totals).
# The XMLA gateway sends the filter in exactly this form (``"m" op v``, or
# ``COALESCE("m", d) op v``) and Top/BottomCount as ``ORDER BY "m" ... LIMIT``.
#
# Every case compares three things: the filtered query's rows, the unfiltered
# query's rows (the router's own values) kept by the same predicate in Python,
# and the independent reference of the documented rule.
# ---------------------------------------------------------------------------

_OPS = {
    ">": lambda a, b: a > b and not _same(a, b),
    ">=": lambda a, b: a > b or _same(a, b),
    "<": lambda a, b: a < b and not _same(a, b),
    "<=": lambda a, b: a < b or _same(a, b),
    "=": lambda a, b: _same(a, b),
    "<>": lambda a, b: not _same(a, b),
}


def _same(a, b) -> bool:
    return abs(float(a) - float(b)) < 1e-9


_GRAINS = [
    ("region", lambda d, a, r: (r,)),
    ("snap_month", lambda d, a, r: (d[:7],)),
    ("region, snap_month", lambda d, a, r: (r, d[:7])),
    ("", lambda d, a, r: ()),
]


def _grouped(grain: str, select: str) -> str:
    if grain:
        return f"SELECT {grain}, {select} FROM bank GROUP BY {grain}"
    return f"SELECT {select} FROM bank GROUP BY ()"


def _thresholds(values: list) -> dict[str, float]:
    """A threshold that keeps nothing (for ``>``), one that keeps everything
    (for ``>``), and each group's own value (a boundary for every operator)."""
    present = [v for v in values if v is not None]
    out = {"above_all": max(present) + 1, "below_all": min(present) - 1}
    for i, v in enumerate(sorted(set(present))):
        out[f"value_{i}"] = v
    return out


def _literal(v) -> str:
    return repr(float(v)) if isinstance(v, float) else str(v)


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture", [TWO_REGIONS, MIXED_NULLS, NULL_GAP])
@pytest.mark.parametrize("grain, key", _GRAINS)
@pytest.mark.parametrize("rule", list(RULES))
@pytest.mark.parametrize("op", list(_OPS))
async def test_value_filter_tests_the_returned_semi_additive_value(
    fixture, grain, key, rule, op,
):
    width = len(grain.split(",")) if grain else 0
    unfiltered = _execute(await _source_sql(_grouped(grain, rule)), fixture)
    returned = {tuple(r[:width]): r[width] for r in unfiltered}
    reference = {g: v[rule] for g, v in _reference(fixture, key).items()}
    for group, value in reference.items():
        assert returned[group] == pytest.approx(value), (rule, grain, group)
    for label, t in _thresholds(list(returned.values())).items():
        sql = await _source_sql(f"{_grouped(grain, rule)} HAVING {rule} {op} {_literal(t)}")
        kept = {tuple(r[:width]): r[width] for r in _execute(sql, fixture)}
        assert kept == {
            g: v for g, v in returned.items()
            if v is not None and _OPS[op](v, t)
        }, (rule, grain, op, label, sql)
        assert set(kept) == {
            g for g, v in reference.items() if v is not None and _OPS[op](v, t)
        }, (rule, grain, op, label)
        if op == ">" and label == "above_all":
            assert kept == {}
        if op == ">" and label == "below_all":
            # Every member with a value passes; an empty value never does.
            assert kept == {g: v for g, v in returned.items() if v is not None}


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", list(RULES))
async def test_between_filter_keeps_the_members_inside_the_range(rule):
    """Excel's "between" value filter: ``m >= a AND m <= b``."""
    unfiltered = _execute(await _source_sql(_grouped("account", rule)), TWO_REGIONS)
    returned = {r[0]: r[1] for r in unfiltered}
    values = sorted(v for v in returned.values() if v is not None)
    low, high = values[1], values[-2]
    sql = await _source_sql(
        f"{_grouped('account', rule)} HAVING {rule} >= {_literal(low)} "
        f"AND {rule} <= {_literal(high)}"
    )
    kept = {r[0]: r[1] for r in _execute(sql, TWO_REGIONS)}
    assert kept == {
        a: v for a, v in returned.items()
        if v is not None and _OPS[">="](v, low) and _OPS["<="](v, high)
    }
    assert 0 < len(kept) < len(returned)


@pytest.mark.asyncio
async def test_value_filter_on_two_balance_rules_joined_by_or():
    sql = await _source_sql(
        "SELECT region, closing, low FROM bank GROUP BY region "
        "HAVING closing > 150 OR low < 15"
    )
    # EU closing 190 passes; US closing 35 fails but its low (10) passes.
    assert sorted(_execute(sql, TWO_REGIONS)) == [("EU", 190, 150), ("US", 35, 10)]
    sql = await _source_sql(
        "SELECT region, closing, low FROM bank GROUP BY region "
        "HAVING closing > 150 AND low < 15"
    )
    assert _execute(sql, TWO_REGIONS) == []


@pytest.mark.asyncio
async def test_value_filter_with_a_coalesce_default_keeps_empty_groups():
    """``CoalesceEmpty([Measures].[closing], 0) = 0`` keeps a group whose
    closing balance is empty: the default replaces the returned value."""
    rows = TWO_ACCOUNTS + [("2025-02-28", "E", "APAC", None)]
    sql = await _source_sql(
        "SELECT region, closing FROM bank GROUP BY region HAVING COALESCE(closing, 0) = 0"
    )
    assert _execute(sql, rows) == [("APAC", None)]
    sql = await _source_sql(
        "SELECT region, closing FROM bank GROUP BY region HAVING closing = 0"
    )
    assert _execute(sql, rows) == []


@pytest.mark.asyncio
async def test_value_filter_on_a_balance_beside_an_additive_measure():
    """The additive measure is unchanged: its own value filter stays a SUM
    and its value is the plain total of the kept groups."""
    sql = await _source_sql(
        "SELECT region, flow, closing FROM bank GROUP BY region HAVING closing > 100"
    )
    assert _execute(sql, TWO_REGIONS) == [("EU", 340, 190)]
    sql = await _source_sql(
        "SELECT region, flow FROM bank GROUP BY region HAVING SUM(flow) > 100"
    )
    assert "tessallite_sa" not in sql
    assert _execute(sql, TWO_REGIONS) == [("EU", 340)]


@pytest.mark.asyncio
async def test_explicit_sum_in_having_still_sums_the_balance_rows():
    """``SUM(closing)`` is an explicit request for the column's sum."""
    sql = await _source_sql(
        "SELECT region, closing FROM bank GROUP BY region HAVING SUM(closing) > 300"
    )
    assert _execute(sql, TWO_REGIONS) == [("EU", 190)]


@pytest.mark.asyncio
async def test_value_filter_through_an_alias_tests_the_returned_value():
    """The named-set preview projects the balance under an alias and filters
    on the measure: both name the same returned value."""
    sql = await _source_sql(
        "SELECT region, closing AS _agg_0 FROM bank GROUP BY region HAVING closing > 150"
    )
    assert _execute(sql, TWO_REGIONS) == [("EU", 190)]
    sql = await _source_sql(
        "SELECT region, closing AS c FROM bank GROUP BY region HAVING c < 150"
    )
    assert _execute(sql, TWO_REGIONS) == [("US", 35)]


@pytest.mark.asyncio
async def test_value_filter_keeps_row_security_inside_the_per_date_step():
    """A row filter (persona filter, RLS predicate) applies before the
    per-date totals, and the HAVING tests the value over the rows left."""
    sql = await _source_sql(
        "SELECT region, closing FROM bank WHERE account = 'A' GROUP BY region "
        "HAVING closing > 110"
    )
    tree = sqlglot.parse_one(sql, read="postgres")
    assert tree.args.get("where") is None
    assert tree.args["from_"].this.this.args["where"] is not None
    assert _execute(sql, TWO_ACCOUNTS) == [("EU", 120)]
    sql = await _source_sql(
        "SELECT region, closing FROM bank WHERE account = 'A' GROUP BY region "
        "HAVING closing > 150"
    )
    # Without the row filter EU's closing balance is 190 and would pass.
    assert _execute(sql, TWO_ACCOUNTS) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("rule", list(RULES))
@pytest.mark.parametrize("direction", ["DESC", "ASC"])
@pytest.mark.parametrize("count", [1, 2])
async def test_top_and_bottom_count_rank_by_the_returned_value(rule, direction, count):
    """TopCount / BottomCount reach the router as ``ORDER BY m DESC|ASC
    LIMIT n`` and rank by the returned value, like the filter."""
    reference = {
        g[0]: v[rule]
        for g, v in _reference(TWO_REGIONS, lambda d, a, r: (a,)).items()
    }
    sql = await _source_sql(
        f"SELECT account, {rule} FROM bank GROUP BY account "
        f"ORDER BY {rule} {direction} LIMIT {count}"
    )
    got = _execute(sql, TWO_REGIONS)
    ranked = sorted(reference.values(), reverse=(direction == "DESC"))[:count]
    assert [v for _, v in got] == pytest.approx(ranked)


@pytest.mark.asyncio
@pytest.mark.parametrize("builder_type", ["topN", "filter"])
async def test_list_member_projection_keeps_the_governed_balance_internal(builder_type):
    """The source owner keeps closing internal; a list returns only its member."""
    if builder_type == "topN":
        query = ('SELECT region '
                 'FROM bank GROUP BY region ORDER BY COALESCE(closing, 0) DESC LIMIT 1')
    else:
        query = ('SELECT region FROM bank GROUP BY region '
                 'HAVING closing > 150 LIMIT 1001')
    rows = [("2026-01-01", "a", "A", 1000), ("2026-02-01", "a", "A", 10),
            ("2026-01-01", "b", "B", 1), ("2026-02-01", "b", "B", 200)]
    from src.api.routes import ExecuteRequest, _named_list_member_overrides
    from src.params.named_list_resolver import _ResolvedList

    sql = await _source_sql(query)
    columns, result = _execute(sql, rows, include_columns=True)
    assert columns == ["region"]
    assert result == [("B",)]
    nlist = _ResolvedList(name="Best", data_type="string", members=[], list_type="sql_fixed",
                          builder_type=builder_type, refresh_context={"probe_sql": query})
    response = types.SimpleNamespace(columns=columns, rows=[dict(zip(columns, row)) for row in result])
    with patch("src.api.query_execution._handle_execute", AsyncMock(return_value=response)):
        members = await _named_list_member_overrides(
            ExecuteRequest(model_id=str(label_id("m1")), raw_query="SELECT region FROM bank WHERE region IN (@Best)"),
            AsyncMock(), named_lists={"@best": nlist}, persona=None, persona_id=None,
            principal=None, user_identity="reader", tenant_id="test",
        )
    assert members == {"@best": ["B"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("clause", ["HAVING closing > 150", "ORDER BY closing DESC LIMIT 1"])
async def test_unshown_balance_uses_the_same_per_date_value_as_a_shown_balance(clause):
    rows = [
        ("2026-01-01", "a", "A", 500),
        ("2026-01-02", "a", "A", 10),
        ("2026-01-01", "b", "B", 20),
        ("2026-01-02", "b", "B", 100),
        ("2026-01-02", "c", "B", 100),
    ]
    sql = await _source_sql(f"SELECT region FROM bank GROUP BY region {clause}")
    columns, actual = _execute(sql, rows, include_columns=True)
    assert columns == ["region"]
    assert actual == [("B",)]
    shown = await _source_sql(f"SELECT region, closing FROM bank GROUP BY region {clause}")
    assert _execute(shown, rows) == [("B", 200)]


@pytest.mark.asyncio
@pytest.mark.parametrize("projection, expected", [
    ("region AS closing", (["closing"], [("B",)])),
    ("region, SUM(flow) AS closing", (["region", "closing"], [("A", 510)])),
])
async def test_bug11978_sort_output_alias_does_not_plan_an_unread_measure(
    monkeypatch, projection, expected,
):
    """A standalone ORDER BY alias reads the output, not a same-named measure."""
    closing = next(measure for measure in MEASURES if measure.name == "closing")
    monkeypatch.setattr(closing, "date_dimension_column_id", None)
    sql = await _source_sql(
        f"SELECT {projection} FROM bank GROUP BY region ORDER BY closing DESC LIMIT 1"
    )
    rows = [("2026-01-01", "a", "A", 500), ("2026-01-02", "a", "A", 10),
            ("2026-01-01", "b", "B", 20), ("2026-01-02", "b", "B", 200)]
    assert _execute(sql, rows, include_columns=True) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [
    "bank.closing DESC", "COALESCE(closing, 0) DESC",
    "closing DESC, COALESCE(closing, 0) DESC",
])
async def test_bug11978_sort_input_still_plans_the_measure_beside_an_output_alias(
    monkeypatch, order,
):
    closing = next(measure for measure in MEASURES if measure.name == "closing")
    monkeypatch.setattr(closing, "date_dimension_column_id", None)
    with pytest.raises(SemanticBindingError, match="Default date dimension"):
        await _source_sql(
            f"SELECT region AS closing FROM bank GROUP BY region ORDER BY {order} LIMIT 1"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dialect", ["postgres", "bigquery", "snowflake", "redshift", "tsql"],
)
async def test_every_dialect_renders_the_value_filter(dialect):
    pg = await _source_sql(
        "SELECT region, closing FROM bank GROUP BY region HAVING closing > 150"
    )
    out = _transpile_to_dialect(pg, dialect)
    assert SEMI_ADDITIVE_PLACEHOLDER not in out.upper()
    having = sqlglot.parse_one(out, read=dialect).args["having"]
    assert having.find(exp.AggFunc) is not None


# Bug-10794, Bug-10796, Bug-10797: complete sort, count occurrence and AST-role contracts.
@pytest.mark.parametrize("direction,placement,ordered", [
    ("ASC","FIRST",["empty","low","high"]), ("ASC","LAST",["low","high","empty"]),
    ("DESC","FIRST",["empty","high","low"]), ("DESC","LAST",["high","low","empty"]),
])
@pytest.mark.parametrize("offset", [0,1])
@pytest.mark.asyncio
async def test_source_top_n_preserves_requested_null_placement(direction, placement, ordered, offset):
    rows = [("2026-01-01","a","empty",None),("2026-01-01","b","high",100),
            ("2026-01-01","c","low",20)]
    sql = await _source_sql("SELECT region, SUM(flow) AS total FROM bank GROUP BY region "
                            f"ORDER BY total {direction} NULLS {placement}, region ASC LIMIT 1 OFFSET {offset}")
    # Adapt only target syntax, preserving PostgreSQL's implicit null policy.
    sql = sqlglot.transpile(sql, read="postgres", write="sqlite")[0]
    names, actual = _execute(sql, rows, include_columns=True)
    assert names == ["region", "total"]
    assert actual == [(ordered[offset], {"empty":None,"high":100,"low":20}[ordered[offset]])]


@pytest.mark.asyncio
async def test_configured_balance_date_survives_calculated_time_level():
    """The balance's declared physical date wins over a UDA time level."""
    import copy
    bound = await _bound("SELECT region, closing AS balance, COUNT(*) AS n "
                         "FROM bank GROUP BY region")
    db = _FakeDB()
    await attach_fixture_deployed_shape(bound, db)
    closing = copy.copy(next(m for m in bound.resolved_measures if m.name == "closing"))
    closing.date_dimension_column_id = label_id("c-date")
    bound.resolved_measures = [closing if m.name == "closing" else m for m in bound.resolved_measures]
    derived = types.SimpleNamespace(name="derived_day", is_time_dim=True,
                                    time_grain="day", source_column_id=None)
    bound.deployed_shape.dimensions = [derived, *DIMENSIONS]
    bound.deployed_shape.measures = [closing if m.id == closing.id else m for m in MEASURES]
    sql = await _build_source_sql(bound, db, target_dialect="postgres")
    names, rows = _execute(sql, [("2026-01-01", "a", "GB", 10),
                                ("2026-01-02", "a", "GB", 70)], include_columns=True)
    assert names == ["region", "balance", "n"]
    assert rows == [("GB", 70, 2)]


@pytest.mark.parametrize("projection,names,expected", [
    ("region, COUNT(*) AS n1, COUNT(1) AS n2", ["region","n1","n2"], [("GB",3,3)]),
    ("COUNT(1) AS n1, region, COUNT(*) AS n2, SUM(flow) AS value", ["n1","region","n2","value"], [(3,"GB",3,80)]),
    ("COUNT(*) AS n1, COUNT(*) AS n2", ["n1","n2"], [(3,3)]),
    ("COUNT(*) AS n1, COUNT(NULL) AS empty, COUNT(1) AS n2", ["n1","empty","n2"], [(3,0,3)]),
])
@pytest.mark.asyncio
async def test_literal_count_occurrences_preserve_full_output_schema(projection, names, expected):
    rows = [("2026-01-01","a","GB",10),("2026-01-02","b","GB",30),("2026-01-02","c","GB",40)]
    grouping = " GROUP BY region" if "region" in names else ""
    sql = await _source_sql(f"SELECT {projection} FROM bank{grouping} ORDER BY n2 DESC LIMIT 1")
    actual_names, actual = _execute(sql, rows, include_columns=True)
    assert actual_names == names
    assert actual == expected


@pytest.mark.parametrize("count_argument", ["*", "1"])
@pytest.mark.asyncio
async def test_balance_rules_coexist_with_count_and_flow_aggregates(count_argument):
    rows = [("2026-01-01","a","GB",10),("2026-01-02","b","GB",30),("2026-01-02","c","GB",40)]
    sql = await _source_sql("SELECT region, closing AS end_balance, opening AS start_balance, "
                            f"COUNT({count_argument}) AS n, COUNT(1) AS n2, SUM(flow) AS total "
                            "FROM bank GROUP BY region ORDER BY n2")
    names, actual = _execute(sql, rows, include_columns=True)
    assert names == ["region","end_balance","start_balance","n","n2","total"]
    assert actual == [("GB",70,10,3,3,80)]


@pytest.mark.parametrize("projection", ["*", "f.*", "(SELECT COUNT(*) FROM bal_fact)"])
def test_balance_layering_refuses_actual_star_projection_and_nested_select(projection):
    closing = _semi_additive_agg("last_non_empty", '"f"."bal"', '"f"."snap_date"')
    with pytest.raises(SemanticBindingError, match="nested query|star projection"):
        layer_semi_additive(f'SELECT {projection}, {closing} AS closing FROM bal_fact AS f')


@pytest.mark.parametrize("predicate,allowed", [("TRUE", True), ("FALSE", False), ("NULL", False), ("1 = 0", False), ("1 = 1", True)])
@pytest.mark.parametrize("with_rls", [False, True])
@pytest.mark.asyncio
async def test_no_column_counts_preserve_user_population_with_security(predicate, allowed, with_rls):
    """Bug-10796 / external R3: user predicates cannot be replaced by RLS."""
    from src.routing.router import _inject_security_where
    from src.security import CompiledPredicate
    rows = [("2026-01-01", "a", "GB", 10), ("2026-01-02", "b", "GB", 30), ("2026-01-02", "c", "US", 40)]
    sql = await _source_sql(f"SELECT COUNT(*) AS n, COUNT(NULL) AS empty FROM bank WHERE {predicate}")
    if with_rls:
        sql = _inject_security_where(sql, CompiledPredicate(sql_expression="region = 'GB'", active_rule_ids=("count-population",), security_dimension_columns=("region",), security_column_owners=(("region", "bal_fact"),)))
    names, actual = _execute(sql, rows, include_columns=True)
    assert names == ["n", "empty"]
    assert actual == [((2 if with_rls else 3) if allowed else 0, 0)]


@pytest.mark.parametrize("having,has_row", [("COUNT(*) > 10", False), ("COUNT(*) > 1", True)])
@pytest.mark.parametrize("with_rls", [False, True])
@pytest.mark.asyncio
async def test_no_column_count_having_preserves_result_cardinality(having, has_row, with_rls):
    """Bug-10796 / external R3: HAVING survives secured population substitution."""
    from src.routing.router import _inject_security_where
    from src.security import CompiledPredicate
    rows = [("2026-01-01", "a", "GB", 10), ("2026-01-02", "b", "GB", 30), ("2026-01-02", "c", "US", 40)]
    sql = await _source_sql(f"SELECT COUNT(*) AS n, COUNT(NULL) AS empty FROM bank HAVING {having}")
    if with_rls:
        sql = _inject_security_where(sql, CompiledPredicate(sql_expression="region = 'GB'", active_rule_ids=("count-population",), security_dimension_columns=("region",), security_column_owners=(("region", "bal_fact"),)))
    expected = [((2 if with_rls else 3), 0)] if has_row else []
    names, actual = _execute(sql, rows, include_columns=True)
    assert names == ["n", "empty"]
    assert actual == expected


@pytest.mark.parametrize("formula", ["SUM(closing) * 1.0 / NULLIF(COUNT(*), 0)", "SUM(flow) * 1.0 / NULLIF(COUNT(*), 0)", "COALESCE(SUM(flow) * 1.0 / NULLIF(COUNT(*), 0), 0)", "CASE WHEN COUNT(*) > 0 THEN SUM(flow) * 1.0 / COUNT(*) ELSE 0 END"])
@pytest.mark.asyncio
async def test_ordinary_composable_ratio_retains_requested_columns_and_values(formula):
    """Bug-10804 / external R2: ordinary and explicit SUM balance formulas keep their values."""
    rows = [("2026-01-01", "a", "GB", 10), ("2026-01-02", "b", "GB", 30), ("2026-01-02", "c", "GB", 40)]
    sql = await _source_sql(f"SELECT region, {formula} AS per_row FROM bank GROUP BY region")
    names, actual = _execute(sql, rows, include_columns=True)
    assert names == ["region", "per_row"]
    assert actual[0][0] == "GB"
    assert actual[0][1] == pytest.approx(80 / 3)


@pytest.mark.parametrize("component", ["variant", "calculated"])
@pytest.mark.parametrize("route", ["aggregate", "pocket"])
@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.asyncio
async def test_accelerated_composable_semantic_measure_refuses_physical_lowering(component, route, standalone):
    """Bug-10804 / external R2: both acceleration owners refuse semantic substitution."""
    from copy import copy
    from src.rewrite.pocket import rewrite_for_pocket, PocketRewriteUnsupported
    from test_bug_10616_pocket_semi_additive import _POCKET
    bound = await _bound("SELECT region, SUM(flow) * 1.0 / NULLIF(COUNT(*), 0) AS ratio" + (", SUM(flow) AS own" if standalone else "") + " FROM bank GROUP BY region")
    bound.resolved_measures = [copy(measure) for measure in bound.resolved_measures]
    flow = next(measure for measure in bound.resolved_measures if measure.name == "flow")
    if component == "variant":
        flow.variant_kind = "ytd"
    else:
        flow.measure_type = "calculated"
        flow.expression = 'measure("other")'
    if route == "aggregate":
        with pytest.raises(AggregateRewriteUnsupported, match="composable expression"):
            rewrite_for_aggregate(bound, _region_aggregate())
    else:
        with pytest.raises(PocketRewriteUnsupported, match="composable expression"):
            rewrite_for_pocket(bound, _POCKET)


@pytest.mark.asyncio
@pytest.mark.parametrize('calculation', ['pg_sleep(1)', "set_config('application_name', 'changed', false)"])
@pytest.mark.parametrize('restricted', [True, False])
async def test_completed_model_side_effects_are_refused_for_every_caller(calculation, restricted):
    """F3 / Bug-12321 / Bug-13087: a source-specific function is refused at
    binding, before dispatch, for a restricted persona and for an unrestricted
    caller alike while 'Standard SQL functions only' is on; with it off, the
    statement binds over the persona's model like any other."""
    from src.ir.logical_query import SemanticBindingError
    from src.security.persona_gate import bind_query_with_persona_surface

    persona = types.SimpleNamespace(
        id='balance-persona', model_id=label_id('m1'), name='Balances',
        included_measure_ids=[label_id('m-closing')] if restricted else [],
        included_dimension_ids=[label_id('d-date'), label_id('d-region')] if restricted else [],
        included_hierarchy_ids=[], default_filters={str(label_id("d-region")): "GB"} if restricted else {},
    )
    query = parse_sql_to_ir(
        f'SELECT {calculation} AS "Result" FROM (SELECT closing FROM bank GROUP BY ()) AS completed', str(label_id('m1')),
    )
    dispatch = AsyncMock()
    with _binder_patches():
        with pytest.raises(SemanticBindingError, match="not standard SQL"):
            await dispatch(await bind_query_with_persona_surface(query, _PolicyDB(), persona=persona))
        dispatch.assert_not_awaited()
        from shared.config import bootstrap
        from shared.semantic.standard_sql_functions import SETTING_KEY

        real = bootstrap.system_snapshot_get
        with patch.object(bootstrap, "system_snapshot_get",
                          side_effect=lambda key: False if key == SETTING_KEY else real(key)):
            await bind_query_with_persona_surface(query, _PolicyDB(), persona=persona)


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    "WITH c AS (SELECT pg_sleep(1) AS z) SELECT * FROM "
    "(SELECT closing, (SELECT z FROM c) AS k FROM bank) q",
    "SELECT closing FROM (WITH c AS (SELECT pg_sleep(1) AS z) "
    "SELECT closing FROM bank) q",
    "SELECT * FROM (SELECT closing FROM bank QUALIFY pg_sleep(1) IS NULL) q",
    "SELECT * FROM (SELECT closing FROM bank, "
    "LATERAL (SELECT pg_sleep(1) AS z) l) q",
    "SELECT VERSION() FROM bank",
    "SELECT CURRENT_USER FROM bank",
    "SELECT SESSION_USER FROM bank",
    "SELECT CURRENT_DATABASE() FROM bank",
    "SELECT CURRENT_CATALOG FROM bank",
    "SELECT CURRENT_SCHEMA FROM bank",
])
async def test_standard_function_gate_reads_complete_statement(sql):
    """Bug-13316 and Bug-14105: the binder refuses source-specific functions."""
    from src.ir.logical_query import SemanticBindingError
    from shared.config import bootstrap
    from shared.semantic.standard_sql_functions import SETTING_KEY

    query = parse_sql_to_ir(sql, str(label_id('m1')))
    with _binder_patches(), patch.object(
        bootstrap, 'system_snapshot_get',
        side_effect=lambda key: key == SETTING_KEY,
    ):
        with pytest.raises(SemanticBindingError, match='not standard SQL'):
            await bind_query_to_model(query, _PolicyDB())
