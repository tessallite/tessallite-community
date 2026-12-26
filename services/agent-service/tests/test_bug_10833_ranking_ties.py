"""Bug-10833 / S6: ranking top-N keeps tied winners at the boundary.

Adopted S6 tie policy: highest / top-N-at-boundary returns all tied peers,
discloses the tie, and must not let stable display order imply a sole winner.
"""
from __future__ import annotations

import json
import os
import types
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
import sqlglot

from src.exec.query import (
    _ranking_sort_metric,
    _trim_overfetch,
    _trim_ranking_overfetch,
    build_sql,
    execute_query,
)
from src.narrate.narrate import _build_narrate_prompt
from src.planning.contracts import FieldRole, ShapeContract, ShapeLimits
from src.planning.enums import AnalyticalShape, AxisRole, ValueRole
from src.planning.matcher import load_shape_registry
from src.planning.result_finisher import prepare_result_finishing
from src.planning.shape import normalize_result_shape
from src.result_meta import derived_result_meta, execution_result_meta
from src.tools.spec import QueryToolCall, parse_tool_call


@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get("TESSALLITE_VERSIONING_DB_URL"), reason="no integration DB URL configured")
@pytest.mark.parametrize("direction", ["desc", "asc"])
@pytest.mark.parametrize("output", ["measure", "projection", "result_filter", "outer"])
@pytest.mark.asyncio
async def test_measured_rankings_put_null_groups_after_values_on_postgres(direction, output):
    """Bug-11199: NULL aggregate groups never displace measured boundary peers."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(os.environ["TESSALLITE_VERSIONING_DB_URL"])
    try:
        async with engine.connect() as conn:
            await conn.execute(text("CREATE TEMP TABLE ranking (entity TEXT, amount INTEGER)"))
            await conn.execute(text(
                "INSERT INTO ranking VALUES ('A',NULL),('B',NULL),('C',100),('D',90),('E',90),('F',80)"
            ))
            metric = "amount" if output == "measure" else "metric"
            body = {
                "model_id": "m1", "measures": ["amount"], "dimensions": ["entity"],
                "sort": [{"name": metric, "direction": direction}],
                "limit": 2, "limit_explicit": True,
            }
            if output in {"projection", "result_filter"}:
                body["measures"] = []
                body["projections"] = [{"expr": {"fn": "sum", "args": [{"field": "amount"}]}, "alias": metric}]
            if output == "result_filter":
                body["result_filter"] = [{"name": "entity", "op": "neq", "value": "absent"}]
            if output == "outer":
                body["outer"] = {"dimensions": ["entity"], "projections": [
                    {"expr": {"fn": "sum", "args": [{"field": "amount"}]}, "alias": metric},
                ]}
            call = parse_tool_call(json.dumps({"query": body}))
            rows = [dict(r) for r in (await conn.execute(text(build_sql("ranking", call)))).mappings()]
            values = [r[metric] for r in rows]
            assert values == ([100, 90, 90] if direction == "desc" else [80, 90, 90])
            kept, _more, tie, _expand = _trim_ranking_overfetch(
                rows, 2, sort_metric=metric, fetch_limit=3,
            )
            assert len(kept) == 3 and tie is True
            # Dimension ordering retains PostgreSQL's ordinary DESC null policy.
            dim_call = _call(measures=[], dimensions=["amount"], sort=[{"name": "amount", "direction": "desc"}], limit=1)
            assert (await conn.execute(text(build_sql("ranking", dim_call)))).scalar() is None
    finally:
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.skipif(not os.environ.get("TESSALLITE_VERSIONING_DB_URL"), reason="no integration DB URL configured")
@pytest.mark.parametrize("direction", ["desc", "asc"])
@pytest.mark.asyncio
async def test_outer_aggregate_execution_keeps_the_complete_boundary_tie_on_postgres(direction):
    """Bug-11212: exercise alias discovery, SQL execution and emitted facts."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from decimal import Decimal

    engine = create_async_engine(os.environ["TESSALLITE_VERSIONING_DB_URL"])
    model_id, persona_id = uuid4(), uuid4()
    call = parse_tool_call(json.dumps({"query": {
        "model_id": str(model_id), "measures": ["amount"], "dimensions": ["entity", "segment"],
        "outer": {"dimensions": ["entity"], "projections": [
            {"expr": {"fn": "sum", "args": [{"field": "amount"}]}, "alias": "total_revenue"},
        ]},
        "sort": [{"name": "total_revenue", "direction": direction}], "limit": 2, "limit_explicit": True,
    }}))
    db = types.SimpleNamespace(get=AsyncMock(return_value=types.SimpleNamespace(slug="outer_ranking")))
    fetches = []
    try:
        async with engine.connect() as conn:
            await conn.execute(text("CREATE TEMP TABLE outer_ranking (entity TEXT, segment TEXT, amount INTEGER)"))
            await conn.execute(text(
                "INSERT INTO outer_ranking VALUES ('A','one',60),('A','two',40),"
                "('B','one',40),('B','two',50),('C','one',90),('D','one',80),('E','one',NULL)"
            ))
            # Independent source aggregation: no agent wrapper or trim helper.
            oracle = [dict(row) for row in (await conn.execute(text(
                f'SELECT entity, SUM(amount) AS total_revenue FROM outer_ranking '
                f'GROUP BY entity ORDER BY total_revenue {direction} NULLS LAST'
            ))).mappings()]

            async def router(request):
                body = json.loads(request.content)
                assert request.headers["authorization"] == "Bearer caller"
                assert body["persona_id"] == str(persona_id)
                assert body["protocol"] == "jdbc" and body["include_hidden"] is False
                query = sqlglot.parse_one(body["raw_query"], read="postgres")
                fetches.append(int(query.args["limit"].expression.this))
                rows = [dict(row) for row in (await conn.execute(text(body["raw_query"]))).mappings()]
                return httpx.Response(200, json={
                    "rows": json.loads(json.dumps(rows, default=str)),
                    "columns": ["entity", "total_revenue"], "route_type": "source",
                })

            client_type = httpx.AsyncClient
            with patch("src.exec.query.load_deployed_snapshot", AsyncMock(return_value={
                "measures": [{"name": "amount", "default_agg": "sum"}],
            })), patch("src.exec.query.httpx.AsyncClient", side_effect=lambda **kwargs: client_type(
                transport=httpx.MockTransport(router), **kwargs,
            )):
                execution = await execute_query(
                    db, call, "caller", allowed_model_ids=[model_id],
                    model_personas={str(model_id): str(persona_id)},
                )
            assert [(row["entity"], Decimal(str(row["total_revenue"]))) for row in execution.rows] == [
                (row["entity"], row["total_revenue"]) for row in oracle[:3]
            ]
            assert [Decimal(str(row["total_revenue"])) for row in execution.rows] == (
                [100, 90, 90] if direction == "desc" else [80, 90, 90]
            )
            assert fetches[0] == 3 and fetches[-1] > 3
            assert execution.ranking_boundary["sort_metric"] == "total_revenue"
            assert Decimal(str(execution.ranking_boundary["boundary_value"])) == 90
            assert execution.ranking_boundary["boundary_tie_count"] == 2
            assert execution.ranking_boundary["tie_set_complete"] is True
            assert execution.truncated is False
            meta = execution_result_meta(execution, limit_explicit=True)
            assert meta["completeness"] == "complete" and execution.applied_limit == 2
    finally:
        await engine.dispose()


def _call(**kwargs) -> QueryToolCall:
    base = dict(
        model_id="m1",
        measures=["amount"],
        dimensions=["entity"],
        where=[],
        having=[],
        sort=[{"name": "amount", "direction": "desc"}],
        limit=1,
        limit_explicit=True,
    )
    base.update(kwargs)
    return QueryToolCall(**base)


def test_ranking_sort_metric_detects_measure_sort():
    assert _ranking_sort_metric(_call()) == "amount"
    chrono = _call(sort=[{"name": "entity", "direction": "asc"}], limit_explicit=False)
    assert _ranking_sort_metric(chrono) is None


def test_trim_overfetch_without_metric_still_hard_caps():
    rows = [{"entity": "A", "amount": "50"}, {"entity": "B", "amount": "50"}]
    kept, has_more = _trim_overfetch(rows, 1)
    assert [r["entity"] for r in kept] == ["A"]
    assert has_more is True


def test_bug_10833_top1_keeps_both_tied_winners():
    rows = [
        {"entity": "A", "amount": "50.00"},
        {"entity": "B", "amount": "50.00"},
        {"entity": "C", "amount": "30.00"},
    ]
    kept, has_more, tie, needs_expand = _trim_ranking_overfetch(
        rows, 1, sort_metric="amount", fetch_limit=3,
    )
    assert [r["entity"] for r in kept] == ["A", "B"]
    assert has_more is True  # C is a lower rank
    assert tie is True
    assert needs_expand is False


def test_bug_10833_top1_two_row_fetch_signals_expand_when_still_tied():
    # Ordinary cap+1 over-fetch for limit=1 returns exactly the two tied peers.
    rows = [
        {"entity": "A", "amount": "50.00"},
        {"entity": "B", "amount": "50.00"},
    ]
    kept, has_more, tie, needs_expand = _trim_ranking_overfetch(
        rows, 1, sort_metric="amount", fetch_limit=2,
    )
    assert [r["entity"] for r in kept] == ["A", "B"]
    assert tie is True
    assert has_more is False
    assert needs_expand is True  # may still be more ties beyond the fetch


def test_bug_10833_top2_keeps_three_way_boundary_tie():
    rows = [
        {"entity": "A", "amount": 50},
        {"entity": "B", "amount": 50},
        {"entity": "C", "amount": 50},
        {"entity": "D", "amount": 30},
    ]
    kept, has_more, tie, needs_expand = _trim_ranking_overfetch(
        rows, 2, sort_metric="amount", fetch_limit=4,
    )
    assert [r["entity"] for r in kept] == ["A", "B", "C"]
    assert has_more is True
    assert tie is True
    assert needs_expand is False


def test_bug_10833_no_tie_keeps_single_winner():
    rows = [
        {"entity": "A", "amount": "50.00"},
        {"entity": "C", "amount": "30.00"},
    ]
    kept, has_more, tie, needs_expand = _trim_ranking_overfetch(
        rows, 1, sort_metric="amount", fetch_limit=2,
    )
    assert [r["entity"] for r in kept] == ["A"]
    assert has_more is True
    assert tie is False
    assert needs_expand is False


def test_build_sql_honours_sql_row_limit_override():
    call = _call()
    sql = build_sql("s6_fc_demo", call, None, None, sql_row_limit=4)
    assert sql.endswith("LIMIT 4")
    sql_default = build_sql("s6_fc_demo", call, None, None)
    assert sql_default.endswith("LIMIT 2")  # cap 1 + sentinel


def _role(name, role, source="dimension", notes=None, is_additive=None):
    if is_additive is None and source == "measure":
        is_additive = True
    return FieldRole(
        name=name,
        role=role,
        confidence="metadata",
        source=source,
        notes=notes or [],
        is_additive=is_additive,
    )


def _contract(shape, binding, chart=None):
    return ShapeContract(
        shape=shape,
        required_axes=[],
        optional_axes=[],
        value_role=ValueRole.SINGLE_METRIC,
        chart_preference=chart,
        table_required=False,
        renderer_binding=binding,
        data_quality_checks=[],
        narration_fact_contract=shape.value,
    )


def test_bug_10833_ranking_facts_disclose_boundary_ties():
    plan = types.SimpleNamespace(
        sort=[{"name": "amount", "direction": "desc"}],
        limit=1,
        limit_explicit=True,
    )
    shaped = normalize_result_shape(
        ["entity", "amount"],
        [
            {"entity": "A", "amount": "50.00"},
            {"entity": "B", "amount": "50.00"},
        ],
        [
            _role("entity", AxisRole.CATEGORY),
            _role("amount", ValueRole.SINGLE_METRIC, source="measure"),
        ],
        _contract(AnalyticalShape.RANKING, {"y": "entity", "x": "amount"}, chart="h_bar"),
        ShapeLimits(),
        plan=plan,
        ranking_boundary={
            "boundary_value": "50.00", "boundary_tie_count": 2,
            "tie_at_boundary": True, "tie_set_complete": True,
            "tie_cap_reached": False,
        },
    )
    ranking = shaped.narration_facts.ranking
    assert ranking["row_count"] == 2
    assert ranking["tie_at_boundary"] is True
    assert ranking["tie_disclosed"] is True
    assert ranking["tied_winner_count"] == 2


async def _execute_ranking(rows, *, limit=3, direction="desc"):
    """Exercise execution over the governed router response and SQL LIMIT.

    Only the metadata/source seams are isolated: tie expansion, trimming,
    completeness and emitted boundary facts all use the production executor.
    """
    model_id, persona_id = uuid4(), uuid4()
    db = types.SimpleNamespace(get=AsyncMock(return_value=types.SimpleNamespace(slug="ranking")))
    call = _call(
        model_id=str(model_id), limit=limit,
        sort=[{"name": "amount", "direction": direction}],
    )
    fetches = []

    def router(request):
        body = json.loads(request.content)
        assert request.headers["authorization"] == "Bearer caller"
        assert body["persona_id"] == str(persona_id)
        assert body["protocol"] == "jdbc"
        assert body["include_hidden"] is False
        query = sqlglot.parse_one(body["raw_query"], read="postgres")
        fetch_limit = int(query.args["limit"].expression.this)
        fetches.append(fetch_limit)
        return httpx.Response(200, json={
            "rows": rows[:fetch_limit], "columns": ["entity", "amount"],
            "route_type": "source",
        })

    client_type = httpx.AsyncClient
    with patch("src.exec.query.load_deployed_snapshot", AsyncMock(return_value={
        "measures": [{"name": "amount", "default_agg": "sum"}],
    })), patch("src.exec.query.httpx.AsyncClient", side_effect=lambda **kwargs: client_type(
        transport=httpx.MockTransport(router), **kwargs,
    )):
        execution = await execute_query(
            db, call, "caller", allowed_model_ids=[model_id],
            model_personas={str(model_id): str(persona_id)},
        )
    return call, execution, fetches


def _finish_ranking(call, execution):
    return prepare_result_finishing(
        columns=execution.columns, rows=execution.rows,
        roles=[
            _role("entity", AxisRole.CATEGORY),
            _role("amount", ValueRole.SINGLE_METRIC, source="measure"),
        ],
        plan=call, truncated=execution.truncated,
        ranking_boundary=execution.ranking_boundary,
        registry=load_shape_registry(), limits=ShapeLimits(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("direction,values", [
    ("desc", [100, 90, 80, 80, 70]),
    ("asc", [10, 20, 30, 30, 40]),
])
async def test_ranking_boundary_facts_count_only_peers_at_the_requested_rank(direction, values):
    # Bug-11196: better-ranked rows are not boundary peers, even when the
    # kept result contains more rows than the requested top/bottom N.
    source_rows = [{"entity": chr(65 + i), "amount": value} for i, value in enumerate(values)]
    call, execution, fetches = await _execute_ranking(source_rows, direction=direction)
    assert execution.rows == source_rows[:4]
    assert execution.ranking_boundary["boundary_value"] == values[2]
    assert execution.ranking_boundary["boundary_tie_count"] == 2
    assert execution.ranking_boundary["tie_set_complete"] is True
    assert execution.ranking_boundary["tie_cap_reached"] is False
    assert execution.tie_at_boundary is True
    assert execution.truncated is False
    assert fetches[0] == 4 and len(fetches) == 2
    meta = execution_result_meta(execution, limit_explicit=True)
    assert meta["completeness"] == "complete"
    assert meta["total_rows"] == 4

    prep = _finish_ranking(call, execution)
    assert prep.fixtures_payload["row_count"] == 4
    assert prep.fixtures_payload["ranking"] == execution.ranking_boundary
    shaped = normalize_result_shape(
        execution.columns, execution.rows,
        [_role("entity", AxisRole.CATEGORY), _role("amount", ValueRole.SINGLE_METRIC, source="measure")],
        _contract(AnalyticalShape.RANKING, {"y": "entity", "x": "amount"}, chart="h_bar"),
        ShapeLimits(), plan=call, ranking_boundary=execution.ranking_boundary,
    )
    assert shaped.narration_facts.ranking["tied_winner_count"] == 2
    assert shaped.narration_facts.ranking["boundary_value"] == values[2]
    # Narration precedes shape normalization: the fixtures must carry the
    # exact execution facts even without a shape trace.
    _, prompt = _build_narrate_prompt("sys", "top 3", execution, fixtures=prep.fixtures_payload)
    assert '"boundary_tie_count": 2' in prompt
    assert "Better-ranked rows above it are not tied" in prompt


@pytest.mark.asyncio
async def test_tie_expansion_records_the_final_router_count_separately_from_retained_rows():
    """Bug-11200: the receipt describes 22 fetched rows, not 15 retained peers."""
    values = list(range(100, 91, -1)) + [90] * 6 + list(range(89, 82, -1))
    source_rows = [{"entity": str(i), "amount": value} for i, value in enumerate(values)]
    _, execution, fetches = await _execute_ranking(source_rows, limit=10)
    assert fetches == [11, 22]
    assert execution.rows == source_rows[:15]
    assert execution.rows_returned == 15
    assert execution.router_rows_returned == 22
    assert execution.truncated is False


@pytest.mark.asyncio
@pytest.mark.parametrize("source_count", [1000, 1100])
async def test_unresolved_ranking_tie_ceiling_is_partial_without_inventing_an_extra_row(source_count):
    # Bug-11197: exactly 1,000 rows and >1,000 peers are indistinguishable
    # without another fetch. Both need an honest unknown total, not 1,001.
    source_rows = [{"entity": f"A{i}", "amount": 80} for i in range(source_count)]
    call, execution, fetches = await _execute_ranking(source_rows, limit=10)
    assert execution.rows == source_rows[:1000]
    assert max(fetches) == 1000
    assert fetches[-1] == 1000
    assert execution.truncated is True
    assert execution.ranking_boundary["boundary_value"] == 80
    assert execution.ranking_boundary["boundary_tie_count"] is None
    assert execution.ranking_boundary["tie_set_complete"] is False
    assert execution.ranking_boundary["tie_cap_reached"] is True
    meta = execution_result_meta(execution, limit_explicit=True)
    assert meta["completeness"] == "partial"
    assert meta["overflow"] is True
    assert meta["reasons"] == ["ranking_tie_cap"]
    assert meta["total_rows"] is None
    assert meta["total_rows_lower_bound"] == 1000
    derived = derived_result_meta([execution], rows_returned=1000)
    assert derived["completeness"] == "partial"
    assert "ranking_tie_cap" in derived["reasons"]

    prep = _finish_ranking(call, execution)
    assert prep.fixtures_payload["ranking"] == execution.ranking_boundary
    assert prep.fixtures_payload["row_scope"] == "bounded_ranking_ties"
    _, prompt = _build_narrate_prompt("sys", "top 10", execution, fixtures=prep.fixtures_payload)
    assert "additional entities may share" in prompt
    assert "Do not claim that another row definitely exists" in prompt
    assert "more rows exist beyond it" not in prompt
    assert "the complete data extends further" not in prompt
    assert '"boundary_tie_count": null' in prompt
