"""Bug-9911 — an explicit aggregate next to a bare measure in one grouped
JDBC query.

Live symptom (JDBC, model ``modely``)::

    SELECT account_type, SUM(transaction_amount), avg_base_amount
    FROM modely GROUP BY account_type

failed with 42601 ``column "avg_base_amount" must appear in the GROUP BY
clause``, although each half works alone (Bug-9740 serves a bare measure in a
grouped query at its default aggregation). The parser's strict GROUP BY gate
ran before binding and could not know the bare name was a measure.

The gate now defers to the binder when the query has a GROUP BY. The binder
serves a bare ungrouped MEASURE at its default aggregation and still refuses a
bare ungrouped NON-measure with the same message. Without a GROUP BY the mix is
still refused by the parser.

Run from tessallite/services/query-router/:
    pytest tests/test_bug_9911_mixed_aggregate_bare_measure.py -v
"""
from __future__ import annotations

import sqlite3
import types
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
import sqlglot

from conftest import attach_fixture_deployed_shape
from result_fakes import ScalarResult

from shared.db.models import (
    DataSource,
    Join,
    Measure,
    ModelColumn,
    ModelTable,
    UserDefinedAttribute,
)
from src.ir.logical_query import SemanticBindingError
from src.parsing.sql_parser import GroupByError, parse_sql_to_ir
from src.rewrite.query_rewriter import _build_source_sql
from src.semantic.binder import UngroupedColumnError, bind_query_to_model
from label_ids import label_id

COL_REGION = label_id("c-region")
COL_COUNTRY = label_id("c-country")
COL_AMOUNT = label_id("c-amount")
COL_MARGIN = label_id("c-margin")


def _model():
    return types.SimpleNamespace(
        id=label_id("m1"), slug="sales", display_name="sales",
        deployed_version_id="v1", project=None,
    )


def _dim(name, col):
    return types.SimpleNamespace(
        id=label_id(f"d-{name}"), model_id=label_id("m1"), name=name, display_name=name,
        source_column_id=col, user_defined_attribute_id=None,
    )


def _meas(name, col, default_agg):
    return types.SimpleNamespace(
        id=label_id(f"m-{name}"), model_id=label_id("m1"), name=name, display_name=name,
        measure_type="standard", default_agg=default_agg, is_additive=True,
        source_column_id=col, user_defined_attribute_id=None,
        expression=None, calc_agg_mode=None, variant_kind=None,
        variant_of_measure_id=None, variant_n=None, is_invalid=False,
        invalid_reason=None, semi_additive_behavior=None,
    )


REGION = _dim("region", COL_REGION)
COUNTRY = _dim("country", COL_COUNTRY)
AMOUNT = _meas("amount", COL_AMOUNT, "sum")
MARGIN = _meas("margin", COL_MARGIN, "avg")


def _binder_patches():
    from src.semantic.snapshot_resolver import DeployedShape

    cols = {
        COL_REGION: "region", COL_COUNTRY: "country",
        COL_AMOUNT: "amount", COL_MARGIN: "margin",
    }
    shape = DeployedShape(
        measures=[AMOUNT, MARGIN],
        dimensions=[REGION, COUNTRY],
        hidden_column_ids=set(),
        physical_columns_all=set(cols.values()),
        physical_columns_visible=set(cols.values()),
        hierarchy_rows=[],
        columns_by_id={
            cid: {"id": cid, "column_name": name,
                  "data_type": "numeric" if name in ("amount", "margin") else "text"}
            for cid, name in cols.items()
        },
    )
    stack = ExitStack()
    stack.enter_context(patch(
        "src.semantic.binder._load_model", new=AsyncMock(return_value=_model()),
    ))
    stack.enter_context(patch(
        "src.semantic.binder.resolve_deployed_shape",
        new=AsyncMock(return_value=shape),
    ))
    return stack


async def _bind(raw_sql: str):
    lq = parse_sql_to_ir(raw_sql, str(label_id("m1")), protocol="jdbc")
    with _binder_patches():
        return await bind_query_to_model(lq, AsyncMock(), include_hidden=False)


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return ScalarResult(self._rows)

    def all(self):
        return list(self._rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class FakeDB:
    async def execute(self, stmt):
        entity = stmt.column_descriptions[0]["entity"]
        if entity is ModelTable:
            return _Result([types.SimpleNamespace(
                id=label_id("t-fact"), model_id=label_id("m1"), physical_name="sales_fact",
                alias="sales_fact", table_type="fact", source_id=label_id("s1"),
            )])
        if entity is ModelColumn:
            return _Result([
                types.SimpleNamespace(id=c, model_table_id=label_id("t-fact"), column_name=n)
                for c, n in (
                    (COL_REGION, "region"), (COL_COUNTRY, "country"),
                    (COL_AMOUNT, "amount"), (COL_MARGIN, "margin"),
                )
            ])
        if entity is Measure:
            return _Result([AMOUNT, MARGIN])
        if entity in (Join, UserDefinedAttribute, DataSource):
            return _Result([])
        raise AssertionError(f"Unexpected entity: {entity!r}")

    async def get(self, model_cls, pk):
        return None


async def _source_sql(raw_sql: str) -> str:
    bound = await _bind(raw_sql)
    db = FakeDB()
    await attach_fixture_deployed_shape(bound, db)
    return await _build_source_sql(bound, db, target_dialect="postgres")


MIXED = "SELECT region, SUM(amount), margin FROM sales GROUP BY region"


# ---------------------------------------------------------------------------
# Parser: the gate defers only for a grouped query
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("protocol", ["jdbc", "xmla"])
def test_parser_defers_the_gate_for_a_grouped_query(protocol):
    q = parse_sql_to_ir(MIXED, str(label_id("m1")), protocol=protocol)
    assert q.group_by_gate_deferred is True
    assert q.ungrouped_bare_columns == ["margin"]
    # No "Columns not in GROUP BY" warning: the binder decides.
    assert not any("GROUP BY" in w for w in (q.syntax_warnings or []))


def test_parser_still_refuses_the_mix_without_group_by():
    with pytest.raises(GroupByError, match='column "margin" must appear'):
        parse_sql_to_ir("SELECT SUM(amount), margin FROM sales", str(label_id("m1")), protocol="jdbc")


# ---------------------------------------------------------------------------
# Binder: measure served at default aggregation; non-measure refused
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bare_measure_next_to_explicit_aggregate_binds_as_measure():
    bound = await _bind(MIXED)
    assert {m.name for m in bound.resolved_measures} >= {"amount", "margin"}
    assert "margin" not in {d.name for d in bound.resolved_dimensions}
    assert {d.name for d in bound.resolved_dimensions} == {"region"}


@pytest.mark.asyncio
async def test_bare_non_measure_next_to_aggregate_is_still_refused():
    with pytest.raises(GroupByError) as exc:
        await _bind("SELECT region, country, SUM(amount) FROM sales GROUP BY region")
    assert str(exc.value) == (
        'column "country" must appear in the GROUP BY clause or be used in an '
        'aggregate function'
    )
    # Refused at bind time, before routing: every bind handler maps it.
    assert isinstance(exc.value, SemanticBindingError)
    assert isinstance(exc.value, UngroupedColumnError)


@pytest.mark.asyncio
async def test_bind_time_refusal_keeps_the_typed_group_by_error_body():
    """REST callers keep the pre-bind contract: HTTP 400 with
    ``error_type: group_by_error`` (the web app maps that type to its own
    message)."""
    from src.api.routes import _client_parse_error_detail

    with pytest.raises(UngroupedColumnError) as exc:
        await _bind("SELECT region, country, SUM(amount) FROM sales GROUP BY region")
    assert _client_parse_error_detail(exc.value) == {
        "message": str(exc.value), "error_type": "group_by_error",
    }


@pytest.mark.asyncio
async def test_refusal_names_only_the_non_measures():
    with pytest.raises(UngroupedColumnError) as exc:
        await _bind(
            "SELECT region, country, margin, SUM(amount) FROM sales GROUP BY region"
        )
    assert str(exc.value).startswith('column "country" must appear')
    assert "margin" not in str(exc.value)


@pytest.mark.asyncio
async def test_refusal_pluralises_for_several_non_measures():
    with pytest.raises(UngroupedColumnError) as exc:
        await _bind("SELECT region, country, SUM(amount) FROM sales GROUP BY margin")
    assert str(exc.value).startswith('columns "region", "country" must appear')


@pytest.mark.asyncio
async def test_alias_input_column_ambiguity_is_still_refused():
    """PostgreSQL binds ``GROUP BY region`` to the INPUT column, so the
    aliased ``country`` stays ungrouped (moved from the parser suite)."""
    with pytest.raises(UngroupedColumnError) as exc:
        await _bind(
            "SELECT country AS region, region, SUM(amount) FROM sales GROUP BY region"
        )
    assert '"country"' in str(exc.value)


@pytest.mark.asyncio
async def test_unknown_bare_column_is_refused():
    with pytest.raises(SemanticBindingError):
        await _bind("SELECT region, nope, SUM(amount) FROM sales GROUP BY region")


# ---------------------------------------------------------------------------
# Rewrite + execute: the mixed query equals the two separate queries
# ---------------------------------------------------------------------------

_ROWS = [
    ("EU", "FR", 10.0, 0.5),
    ("EU", "DE", 30.0, 0.1),
    ("US", "US", 7.5, 0.3),
    ("US", "US", 2.5, 0.9),
    ("APAC", "JP", 100.0, 0.25),
]


def _execute(pg_sql):
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE sales_fact (region TEXT, country TEXT, amount REAL, margin REAL)"
    )
    conn.executemany("INSERT INTO sales_fact VALUES (?, ?, ?, ?)", _ROWS)
    sql = sqlglot.transpile(pg_sql, read="postgres", write="sqlite")[0]
    cur = conn.execute(sql)
    names = [d[0] for d in cur.description]
    return {r[0]: dict(zip(names, r)) for r in cur.fetchall()}


@pytest.mark.asyncio
async def test_mixed_query_returns_the_values_of_the_two_separate_queries():
    mixed = _execute(await _source_sql(MIXED))
    agg_only = _execute(await _source_sql(
        "SELECT region, SUM(amount) FROM sales GROUP BY region"
    ))
    bare_only = _execute(await _source_sql(
        "SELECT region, margin FROM sales GROUP BY region"
    ))

    assert set(mixed) == set(agg_only) == set(bare_only) == {"EU", "US", "APAC"}
    sum_col = [c for c in mixed["EU"] if c not in ("region", "margin")][0]
    agg_col = [c for c in agg_only["EU"] if c != "region"][0]
    for region in mixed:
        assert mixed[region][sum_col] == agg_only[region][agg_col]
        assert mixed[region]["margin"] == pytest.approx(bare_only[region]["margin"])
    # Known answers: SUM(amount) and the measure's default AVG(margin).
    assert mixed["EU"][sum_col] == 40.0
    assert mixed["EU"]["margin"] == pytest.approx(0.3)
    assert mixed["US"]["margin"] == pytest.approx(0.6)


@pytest.mark.asyncio
async def test_bigquery_quoted_aggregate_beside_bare_measure_returns_grouped_values():
    raw = (
        "SELECT `region`, `amount` AS bare_amount, "
        "SUM(`amount`) AS summed_amount FROM sales GROUP BY `region`"
    )
    query = parse_sql_to_ir(raw, str(label_id("m1")), protocol="jdbc", input_dialect="bigquery")
    with _binder_patches():
        bound = await bind_query_to_model(query, AsyncMock(), include_hidden=False)
    db = FakeDB()
    await attach_fixture_deployed_shape(bound, db)
    sql = await _build_source_sql(bound, db, target_dialect="bigquery")

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE sales_fact (region TEXT, country TEXT, amount REAL, margin REAL)")
        conn.executemany("INSERT INTO sales_fact VALUES (?, ?, ?, ?)", _ROWS)
        sqlite_sql = sqlglot.transpile(sql, read="bigquery", write="sqlite")[0]
        rows = conn.execute(sqlite_sql).fetchall()
    finally:
        conn.close()
    assert sorted(rows) == [("APAC", 100.0, 100.0), ("EU", 40.0, 40.0), ("US", 10.0, 10.0)]


@pytest.mark.asyncio
async def test_bind_route_rewrite_serves_the_mixed_query():
    """Through the router: the mixed query routes and rewrites to one grouped
    SELECT with the explicit SUM and the measure's default AVG."""
    import src.routing.router as router_mod

    bound = await _bind(MIXED)
    db = FakeDB()
    await attach_fixture_deployed_shape(bound, db)
    with patch(
        "src.routing.aggregate_matcher.load_active_aggregates",
        new=AsyncMock(return_value=[]),
    ):
        decision = await router_mod.route_query(bound, db)
    assert decision.route_type == "source", decision.reason
    sql = decision.rewritten_query
    assert 'SUM("sales_fact"."amount")' in sql, sql
    assert 'AVG("sales_fact"."margin") AS "margin"' in sql, sql
    rows = _execute(sql)
    assert rows["APAC"]["margin"] == pytest.approx(0.25)


@pytest.mark.parametrize("default", ["avg", "min", "max"])
@pytest.mark.parametrize("first_stat", ["sum", "count", "min", "max"])
@pytest.mark.parametrize("exact", [True, False])
@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.asyncio
async def test_default_statistic_is_independent_of_aggregate_inventory(
    monkeypatch, default, first_stat, exact, explicit,
):
    from src.rewrite.aggregate import rewrite_for_aggregate
    monkeypatch.setattr(MARGIN, "default_agg", default)
    expression = f"{default.upper()}(margin) AS margin" if explicit else "margin"
    raw = f"SELECT region, {expression} FROM sales GROUP BY region"
    bound = await _bind(raw)
    stats = [first_stat] + [stat for stat in ("sum", "count", "min", "max") if stat != first_stat]
    aggregate = types.SimpleNamespace(
        physical_table_name="aggregate_values", target_schema=None,
        grain=["region"] if exact else ["region", "country"],
        grain_physical_cols=["region"] if exact else ["region", "country"],
        columns=[types.SimpleNamespace(
            measure=MARGIN, stat_type=stat, physical_col_name=f"margin__{stat}",
        ) for stat in stats],
    )
    sql = rewrite_for_aggregate(bound, aggregate, "postgres")
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE aggregate_values (region TEXT, country TEXT, margin__sum REAL, margin__count INT, margin__min REAL, margin__max REAL)")
        db.execute("CREATE TABLE source_values (region TEXT, country TEXT, margin REAL)")
        db.executemany("INSERT INTO source_values VALUES (?, ?, ?)", [(r, c, m) for r, c, _, m in _ROWS])
        groups = "region" if exact else "region, country"
        country = "NULL" if exact else "country"
        db.execute(
            f"INSERT INTO aggregate_values SELECT region, {country}, SUM(margin), "
            f"COUNT(margin), MIN(margin), MAX(margin) FROM source_values GROUP BY {groups}"
        )
        got = dict(db.execute(sqlglot.transpile(sql, read="postgres", write="sqlite")[0]).fetchall())
        expected = dict(db.execute(f"SELECT region, {default}(margin) FROM source_values GROUP BY region").fetchall())
    assert got == pytest.approx(expected)


@pytest.mark.asyncio
async def test_missing_default_statistic_declines_instead_of_using_another_stat(monkeypatch):
    from src.rewrite.aggregate import AggregateRewriteUnsupported, rewrite_for_aggregate
    monkeypatch.setattr(MARGIN, "default_agg", "min")
    bound = await _bind("SELECT region, margin FROM sales GROUP BY region")
    aggregate = types.SimpleNamespace(
        physical_table_name="aggregate_values", target_schema=None,
        grain=["region"], grain_physical_cols=["region"],
        columns=[types.SimpleNamespace(measure=MARGIN, stat_type="sum", physical_col_name="margin__sum")],
    )
    with pytest.raises(AggregateRewriteUnsupported, match="statistic"):
        rewrite_for_aggregate(bound, aggregate, "postgres")
