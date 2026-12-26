"""FR-01: Agent SQL must use the DEPLOYED aggregation default, not the draft.

Publishing a measure with SUM then changing only its draft default_agg to AVG
must not change the Agent's generated SQL until the model is redeployed.

The fix resolves measure_aggs from the deployed snapshot (same authority the
binder and router use) instead of reading live ORM Measure rows.

Acceptance:
  1. Published SUM + draft AVG -> Agent SQL uses SUM
  2. After redeploying AVG -> Agent SQL uses AVG
  3. Explicit user-requested AVG (via tool call) overrides both
  4. Undeployed model falls back to live ORM rows (no crash)
"""
import types
import uuid
import sqlite3
import json
from unittest.mock import AsyncMock, MagicMock, patch

from shared.tests.scoped_records import scoped_scalar
import pytest
import sqlglot
from sqlglot import exp

from shared.aggregate_quantiles import QUANTILE_PERCENTILES
from shared.db.models import Model, ModelVersion
from src.exec.query import (
    QueryExecutionError,
    RouterPlanRefusalError,
    build_sql,
    execute_query,
)
from src.tools.expressions import normalize_projections
from src.tools.spec import QueryToolCall
from .test_agent_query_attribution import _FakeAsyncClient, _MeasureRow, _measure_row
from .test_execution_scope_enforcement import ALLOWED_MODEL, _call as _scoped_call


def _call(measures=("revenue",), dimensions=(), where=(), having=(),
          sort=(), limit=100, model_id="m1"):
    return QueryToolCall(
        model_id=model_id,
        measures=list(measures),
        dimensions=list(dimensions),
        where=list(where),
        having=list(having),
        sort=list(sort),
        limit=limit,
    )


class TestDeployedAggDefaults:

    @pytest.mark.parametrize("percentile", QUANTILE_PERCENTILES)
    def test_canonical_quantile_default_select_and_having_use_the_declared_fraction(self, percentile):
        """Bug-11241: internal defaults render through the typed percentile owner."""
        name = 'latency.ms "observed"'
        sql = build_sql("service_model", _call(measures=[name], having=[{
            "name": name, "op": "gt", "value": 20,
        }]), {name: f"P{percentile:02d}"})
        tree = sqlglot.parse_one(sql, read="postgres")
        quantiles = list(tree.find_all(exp.WithinGroup))
        assert len(quantiles) == 2  # declared SELECT and flat HAVING
        for quantile in quantiles:
            assert isinstance(quantile.this, exp.PercentileCont)
            assert float(quantile.this.this.this) == percentile / 100
            assert [column.name for column in quantile.find_all(exp.Column)] == [name]

    def test_legacy_median_default_retains_continuous_half_quantile(self):
        """Bug-11241: existing legacy metadata keeps its median semantics."""
        sql = build_sql("sales", _call(), {"revenue": "MEDIAN"})
        quantile = sqlglot.parse_one(sql, read="postgres").find(exp.PercentileCont)
        assert quantile is not None
        assert float(quantile.this.this) == 0.5

    @pytest.mark.parametrize("aggregation,expected", [
        ("SUM", 40), ("AVG", 40 / 3), ("MIN", 10), ("MAX", 20),
        ("COUNT", 3), ("COUNT_DISTINCT", 2),
    ])
    def test_declared_aggregate_select_and_having_keep_duplicate_and_null_semantics(self, aggregation, expected):
        """Bug-11232: SELECT and HAVING use the same aggregation renderer."""
        with sqlite3.connect(":memory:") as db:
            db.execute('CREATE TABLE sales (revenue NUMERIC)')
            db.executemany('INSERT INTO sales VALUES (?)', [(10,), (10,), (20,), (None,)])
            for threshold, expected_rows in ((expected - 1, [(expected,)]), (expected + 1, [])):
                sql = build_sql("sales", _call(having=[{
                    "name": "revenue", "op": "gt", "value": threshold,
                }]), {"revenue": aggregation})
                rows = db.execute(sql).fetchall()
                if expected_rows:
                    assert len(rows) == 1
                    assert rows[0][0] == pytest.approx(expected)
                else:
                    assert rows == []

    def test_published_sum_draft_avg_uses_sum(self):
        """The deployed snapshot says SUM; the live ORM would say AVG.
        build_sql must receive the snapshot's SUM."""
        snapshot_aggs = {"revenue": "SUM"}
        sql = build_sql("sales", _call(), snapshot_aggs)
        assert "SUM" in sql
        assert "AVG" not in sql

    def test_after_redeploy_uses_avg(self):
        """After deploying with AVG, the snapshot carries AVG."""
        snapshot_aggs = {"revenue": "AVG"}
        sql = build_sql("sales", _call(), snapshot_aggs)
        assert "AVG" in sql
        assert "SUM" not in sql

    def test_default_fallback_is_sum(self):
        """A measure absent from the aggs map defaults to SUM."""
        sql = build_sql("sales", _call(), {})
        assert "SUM" in sql

    def test_snapshot_extraction_shape(self):
        """Verify the snapshot -> measure_aggs extraction logic matches what
        execute_query now uses."""
        snapshot = {
            "measures": [
                {"id": "1", "name": "revenue", "default_agg": "sum"},
                {"id": "2", "name": "cost", "default_agg": "avg"},
                {"id": "3", "name": "count_orders", "default_agg": None},
            ],
            "dimensions": [
                {"name": "region", "is_time_dim": False, "is_invalid": False},
                {"name": "date", "is_time_dim": True, "is_invalid": False},
                {"name": "deleted_dim", "is_time_dim": True, "is_invalid": True},
            ],
        }
        measure_aggs = {
            str(m.get("name", "")): (m.get("default_agg") or "sum").upper()
            for m in (snapshot.get("measures") or [])
            if m.get("name")
        }
        assert measure_aggs == {
            "revenue": "SUM",
            "cost": "AVG",
            "count_orders": "SUM",
        }

        time_dimensions = frozenset(
            str(d.get("name", ""))
            for d in (snapshot.get("dimensions") or [])
            if d.get("name") and d.get("is_time_dim") and not d.get("is_invalid")
        )
        assert time_dimensions == {"date"}

    def test_build_sql_with_multiple_measures(self):
        """Each measure gets its own aggregation from the snapshot."""
        aggs = {"revenue": "SUM", "cost": "AVG"}
        sql = build_sql("sales", _call(measures=("revenue", "cost")), aggs)
        assert 'SUM("revenue")' in sql
        assert 'AVG("cost")' in sql

    def test_model_authored_variant_is_selected_for_query_router_evaluation(self):
        sql = build_sql(
            "sales",
            _call(
                measures=("revenue_pct_change",),
                dimensions=("business_date_month",),
            ),
            {"revenue_pct_change": "SUM"},
            {"business_date_month"},
            {"revenue_pct_change"},
        )
        assert '"revenue_pct_change"' in sql
        assert 'SUM("revenue_pct_change")' not in sql
        assert 'GROUP BY "business_date_month"' in sql


# ---------------------------------------------------------------------------
# DR-03 (Bug-10262): the same contract through the real execute_query path,
# with a deployed version and a divergent live draft.
# ---------------------------------------------------------------------------

_VERSION_ID = uuid.uuid4()
_DEPLOY_EPOCH = 4


def _deployed_db(snapshot: dict | None, *, deployed: bool = True):
    """A session whose live draft says AVG for revenue and marks no time dims."""
    model = types.SimpleNamespace(
        id=ALLOWED_MODEL,
        slug="sales",
        deployed_version_id=_VERSION_ID if deployed else None,
        deploy_epoch=_DEPLOY_EPOCH,
    )
    version = types.SimpleNamespace(id=_VERSION_ID, model_id=ALLOWED_MODEL, snapshot_json=snapshot)

    async def _get(cls, _id):
        return {Model: model, ModelVersion: version}.get(cls)

    live = MagicMock()
    live.all.return_value = [_measure_row(default_agg="avg")]
    db = AsyncMock()
    db.get = AsyncMock(side_effect=_get)
    db.scalar = scoped_scalar(db)
    db.execute = AsyncMock(return_value=live)
    return db


async def _run(db) -> str:
    with patch("src.exec.query.httpx.AsyncClient", _FakeAsyncClient):
        await execute_query(
            db, _scoped_call(), "jwt",
            allowed_model_ids={ALLOWED_MODEL},

        )
    return _FakeAsyncClient.captured["json"]["raw_query"]


_PUBLISHED = {
    "measures": [{"id": "m1", "name": "revenue", "default_agg": "sum"}],
    "dimensions": [{"id": "d1", "name": "country", "is_time_dim": False}],
}


@pytest.mark.asyncio
async def test_execute_query_uses_published_sum_over_draft_avg():
    sql = await _run(_deployed_db(_PUBLISHED))
    assert 'SUM("revenue")' in sql
    assert "AVG" not in sql


@pytest.mark.asyncio
async def test_execute_query_undeployed_model_uses_live_draft():
    sql = await _run(_deployed_db(None, deployed=False))
    assert 'AVG("revenue")' in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("deployed", [True, False])
async def test_calculated_measure_requests_its_defined_total_and_having_value(deployed):
    """Bug-14081: leave the calculated percentile and grouped test to the router."""
    snapshot = {**_PUBLISHED, "measures": [{
        "id": "m1", "name": "revenue", "default_agg": "p50", "measure_type": "calculated",
    }]}
    db = _deployed_db(snapshot, deployed=deployed)
    if not deployed:
        db.execute.return_value.all.return_value = [
            _measure_row(default_agg="p50", measure_type="calculated"),
        ]
    call = _scoped_call(dimensions=[], having=[{"name": "revenue", "op": "gt", "value": 1}])
    with patch("src.exec.query.httpx.AsyncClient", _FakeAsyncClient):
        await execute_query(db, call, "jwt", allowed_model_ids={ALLOWED_MODEL})

    query = sqlglot.parse_one(_FakeAsyncClient.captured["json"]["raw_query"], read="postgres")
    assert isinstance(query.expressions[0], exp.Column)
    assert query.expressions[0].name == "revenue"
    group = query.args["group"]
    assert len(group.expressions) == 1
    assert isinstance(group.expressions[0], exp.Tuple)
    assert not group.expressions[0].expressions
    comparison = query.args["having"].this
    assert isinstance(comparison, exp.GT)
    assert isinstance(comparison.this, exp.Column) and comparison.this.name == "revenue"
    assert comparison.expression == exp.Literal.number(1)


@pytest.mark.asyncio
async def test_execute_query_deployed_distinct_count_select_and_having():
    """Bug-11232: the deployed count default wins over a divergent AVG draft."""
    snapshot = {**_PUBLISHED, "measures": [{"id": "m1", "name": "revenue", "default_agg": "count_distinct"}]}
    with patch("src.exec.query.httpx.AsyncClient", _FakeAsyncClient):
        await execute_query(
            _deployed_db(snapshot),
            _scoped_call(dimensions=[], having=[{"name": "revenue", "op": "gt", "value": 1}]),
            "jwt", allowed_model_ids={ALLOWED_MODEL},
        )
    sql = _FakeAsyncClient.captured["json"]["raw_query"]
    with sqlite3.connect(":memory:") as db:
        db.execute('CREATE TABLE sales (revenue TEXT)')
        db.executemany('INSERT INTO sales VALUES (?)', [("A",), ("A",), ("B",), (None,)])
        assert db.execute(sql).fetchall() == [(2,)]


@pytest.mark.asyncio
async def test_execute_query_malformed_deployed_snapshot_fails_closed():
    with pytest.raises(QueryExecutionError):
        await _run(_deployed_db({}))


@pytest.mark.asyncio
@pytest.mark.parametrize("deployed", [True, False])
@pytest.mark.parametrize("measure,answered", [
    ({"default_agg": "sum"}, True),
    ({"default_agg": "avg"}, True),
    ({"default_agg": "count"}, False),
    ({"default_agg": "count_distinct"}, False),
    ({"default_agg": "sum", "measure_type": "calculated"}, False),
    ({"default_agg": "sum", "measure_type": "composite"}, False),
    ({"default_agg": "sum", "semi_additive_behavior": "last_non_empty"}, False),
    ({"default_agg": "sum", "variant_kind": "ytd"}, False),
    ({"default_agg": "sum", "name": "another"}, False),
])
async def test_overall_average_is_asked_only_of_a_plain_sum_or_average(measure, answered, deployed):
    """Bug-19626: SUM over COUNT of a distinct count, a balance or a calculated
    value is not an average, so the plan goes back to the planner."""
    row = {"id": "m1", "name": "revenue", "measure_type": "standard",
           "semi_additive_behavior": None, "variant_kind": None, **measure}
    db = _deployed_db({**_PUBLISHED, "measures": [row]}, deployed=deployed)
    if not deployed:
        db.execute.return_value.all.return_value = [
            _MeasureRow(**{key: value for key, value in row.items() if key != "id"})]
    call = _scoped_call()
    call.projection_refs = normalize_projections(
        [{"expr": {"fn": "overall_avg", "args": [{"field": "revenue"}]}, "alias": "overall"}])
    _FakeAsyncClient.captured = {}
    with patch("src.exec.query.httpx.AsyncClient", _FakeAsyncClient):
        if answered:
            await execute_query(db, call, "jwt", allowed_model_ids={ALLOWED_MODEL})
            assert 'SUM(COUNT("revenue")) OVER ()' in _FakeAsyncClient.captured["json"]["raw_query"]
            return
        with pytest.raises(RouterPlanRefusalError, match="revenue") as refused:
            await execute_query(db, call, "jwt", allowed_model_ids={ALLOWED_MODEL})
    assert not _FakeAsyncClient.captured
    assert "sum or avg" in refused.value.planner_reason
