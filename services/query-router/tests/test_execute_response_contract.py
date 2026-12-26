"""Phase 5.2 contract regression — ExecuteResponse and ExplainResponse.

These tests lock the response envelope so the frontend badge (and
Phase 11 MCP) can rely on the fields being present on every response.
"""
from __future__ import annotations

from contextlib import contextmanager
import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from src.api.routes import (
    ExecuteRequest,
    ExecuteResponse,
    ExplainResponse,
    PipelineTrace,
    ResultFreshness,
    _cached_response_with_current_freshness,
    _composite_part_evidence,
    _handle_execute,
    _result_freshness,
)

import shared.db.runtime as qr_runtime
import shared.staleness_gate as qr_staleness_gate
import src.api.kpi_table_query as qr_kpi_table_query
import src.api.query_cache as qr_query_cache
import src.api.query_observation as qr_query_observation
import src.api.query_parameters as qr_query_parameters
import src.api.query_result_freshness as qr_query_result_freshness
import src.api.query_success_log as qr_query_success_log
import src.api.query_trace as qr_query_trace
import src.api.routed_execution as qr_routed_execution
import src.semantic.snapshot_resolver as qr_snapshot_resolver


@pytest.mark.asyncio
async def test_execute_answers_when_the_receipt_store_is_unavailable():
    """Answers retain their executed source if the receipt store is unavailable."""
    from shared.db.models import DataSource
    from shared.db.runtime import RuntimeDatabaseUnavailable
    from src.ir.logical_query import BoundQuery, LogicalQuery, RouteDecision

    model_id = uuid.uuid4()
    project_id = uuid.uuid4()
    measure = types.SimpleNamespace(
        id=uuid.uuid4(),
        name="revenue",
        default_agg="sum",
        measure_type="standard",
        fact_group_id=None,
        expression=None,
    )
    model = types.SimpleNamespace(
        id=model_id,
        project_id=project_id,
        display_name="receipt refusal model",
        project=types.SimpleNamespace(display_name="receipt refusal project"),
        deployed_version_id=uuid.uuid4(),
    )
    bound = BoundQuery(
        logical_query=LogicalQuery(
            model_id=str(model_id),
            protocol="jdbc",
            raw_query="SELECT revenue FROM sales",
            requested_measures=["revenue"],
            requested_dimensions=[],
            filters=[],
            grain=[],
            order_by=[],
            limit=None,
            offset=None,
            query_fingerprint="execute-receipt-refusal",
        ),
        model=model,
        resolved_measures=[measure],
        resolved_dimensions=[],
        resolved_filters=[],
        resolved_dimensions_by_name={},
        resolved_filter_dimensions_by_name={},
    )
    decision = RouteDecision(
        route_type="source",
        rewritten_query="SELECT revenue FROM sales",
        reason="ordinary receipt refusal proof",
        log_miss=False,
    )
    source = DataSource(
        id=uuid.uuid4(),
        source_type="postgres",
        project_connection_id=uuid.uuid4(),
        config={}, display_name="Sales source",
    )
    body = ExecuteRequest(
        model_id=str(model_id),
        raw_query="SELECT revenue FROM sales",
        protocol="jdbc",
    )
    db = AsyncMock()
    db.add = MagicMock()
    db.execute.return_value = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = None
    db.scalar.return_value = None

    async def unavailable(*, draft):
        raise RuntimeDatabaseUnavailable("test runtime store unavailable")

    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch.object(
            qr_snapshot_resolver,
            "ensure_deployed_query_execution_supported",
            new=AsyncMock(),
        ),
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=AsyncMock(return_value=bound)),
        patch('src.security.persona_gate.apply_persona_gate', new=AsyncMock(return_value=None)),
        patch('src.api.field_compatibility._evaluate_bound_field_compatibility', new=AsyncMock(return_value=None)),
        patch('src.routing.router.route_query', new=AsyncMock(return_value=decision)),
        patch.object(
            qr_routed_execution,
            "execute_routed_query",
            new=AsyncMock(return_value=([{"revenue": 7}], 12, ["revenue"], source)),
        ),
        patch.object(qr_runtime, "write_execution_receipt", new=unavailable),
    ):
        response = await _handle_execute(
            body,
            db=db,
            user_identity="ordinary@example.invalid",
            principal=None,
            tenant_id="receipt-refusal",
        )

    # Bug-11321: the receipt is an internal log; the answer does not depend on it.
    assert response.rows == [{"revenue": 7}]
    assert response.receipt_id is None
    assert response.model_dump()["executed_source_id"] == str(source.id)


def test_timestamp_caption_keeps_both_instants_in_the_execute_response():
    from shared.spark_timestamp_result import SparkInstant
    from src.api.discover_members import _execute_caption_columns

    keys = ("2026-11-01T01:30:00-04:00", "2026-11-01T01:30:00-05:00")
    columns = ["Occurred", "Occurred__caption"]
    rows = [
        {"Occurred": SparkInstant.fromisoformat(key), "Occurred__caption": amount}
        for key, amount in zip(keys, (11, 29), strict=True)
    ]
    captions = _execute_caption_columns(None, columns, rows, ["Occurred"])
    payload = ExecuteResponse(
        columns=columns, rows=rows, caption_columns=captions,
        route_type="source", aggregate_id=None, execution_ms=1,
        bytes_processed=0, rows_returned=len(rows),
    ).model_dump(mode="json")

    caption_column = payload["caption_columns"]["Occurred"]
    assert [
        (row["Occurred"], row[caption_column], row["Occurred__caption"])
        for row in payload["rows"]
    ] == [(keys[0], "2026-11-01 01:30:00", 11), (keys[1], "2026-11-01 01:30:00", 29)]


@pytest.mark.asyncio
async def test_execute_response_includes_route_and_lossless_binary_values():
    from decimal import Decimal

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from src.api.headless import HeadlessQueryResponse
    from src.api.plugin import PluginExecuteResponse

    resp = ExecuteResponse(
        rows=[
            {"x": Decimal("1.25"), "revision": b"\x00\xff", "total": 2**53 + 1},
            {"x": None, "revision": bytearray(b"\x80\x00"), "total": 1},
            {"x": Decimal("1.0E+5"), "revision": b"", "total": 1},
        ],
        columns=["x", "revision", "total"],
        # A typed measure stays a JSON number; only member keys become text.
        column_types={"total": "numeric"},
        column_roles={"total": "measure"},
        route_type="source",
        reason="force_route=source set on request",
        aggregate_id=None,
        pocket_id=None,
        execution_ms=1,
        bytes_processed=0,
        rows_returned=2,
        trace=PipelineTrace(),
    )
    app = FastAPI()

    @app.get("/execute", response_model=ExecuteResponse)
    async def execute():
        return resp

    @app.get("/plugin", response_model=PluginExecuteResponse)
    async def plugin():
        return PluginExecuteResponse(query={}, data=resp.rows, result_meta={}, delivery={})

    @app.get("/headless", response_model=HeadlessQueryResponse)
    async def headless():
        return HeadlessQueryResponse(
            columns=resp.columns, rows=resp.rows, page_row_count=2, total_rows=2, query_id="test",
            row_limit=2, has_more=False, complete=True,
        )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        reply = await client.get("/execute")
        plugin_reply = await client.get("/plugin")
        headless_reply = await client.get("/headless")
    assert reply.status_code == 200
    serialised = reply.json()
    assert serialised["rows"] == [
        {"x": "1.25", "revision": "00ff", "total": 2**53 + 1},
        {"x": None, "revision": "8000", "total": 1},
        {"x": "100000", "revision": "", "total": 1},
    ]
    assert serialised["route_type"] == "source"
    assert serialised["reason"] == "force_route=source set on request"
    assert plugin_reply.status_code == headless_reply.status_code == 200
    assert plugin_reply.json()["data"] == headless_reply.json()["rows"] == serialised["rows"]


def test_execute_response_defaults_reason_to_empty_string():
    """A legacy caller that never sets reason must still deserialise."""
    resp = ExecuteResponse(
        rows=[],
        columns=[],
        route_type="aggregate",
        aggregate_id="agg-1",
        execution_ms=0,
        bytes_processed=0,
        rows_returned=0,
    )
    assert resp.reason == ""
    assert resp.route_type == "aggregate"


def test_explain_response_still_carries_reason():
    resp = ExplainResponse(
        route_type="pocket",
        aggregate_id=None,
        pocket_id="pk-1",
        reason="Matched pocket pk-1",
        rewritten_query="SELECT 1",
        requested_measures=[],
        requested_dimensions=[],
        grain=[],
        query_fingerprint="fp",
    )
    assert resp.route_type == "pocket"
    assert resp.reason.startswith("Matched pocket")


@pytest.mark.parametrize("route_type", ["source", "aggregate", "pocket"])
def test_route_type_accepts_every_known_kind(route_type: str):
    resp = ExecuteResponse(
        rows=[],
        columns=[],
        route_type=route_type,
        aggregate_id=None,
        execution_ms=0,
        bytes_processed=0,
        rows_returned=0,
    )
    assert resp.route_type == route_type


class _Savepoint:
    """Stand-in for the ``AsyncSession.begin_nested()`` async context manager."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _freshness_db(row):
    """An async-session double that supports the SAVEPOINT the producer takes.

    ``_result_freshness`` reads the artifact inside ``db.begin_nested()`` so a
    DB-level fault cannot abort the caller's transaction. A bare ``AsyncMock``
    does not implement the async-context-manager protocol, so a double that
    omitted ``begin_nested`` would make every freshness assertion below pass
    for the WRONG reason: the producer would fail closed to ``None`` on a
    TypeError before it ever read the artifact.
    """
    db = AsyncMock()
    db.execute.return_value = types.SimpleNamespace(one_or_none=lambda: row)
    db.begin_nested = MagicMock(side_effect=lambda: _Savepoint())
    return db


@pytest.mark.asyncio
async def test_source_result_freshness_is_live_without_artifact_lookup():
    decision = RouteDecision(
        route_type="source", rewritten_query="SELECT 1", reason="No active aggregate covers the requested grain and measures"
    )
    db = AsyncMock()
    freshness = await _result_freshness(decision, db, model_id=uuid.uuid4())
    assert freshness is not None
    assert freshness.model_dump() == {
        "last_refreshed_at": None,
        "is_live": True,
        "is_stale": False,
    }
    original = ExecuteResponse(
        rows=[{"n": 1}], columns=["n"], rows_returned=1, execution_ms=1, bytes_processed=0,
        route_type=decision.route_type, reason=decision.reason, freshness=freshness,
        aggregate_id=None, pocket_id=None, trace=PipelineTrace(),
    )
    hit = await _cached_response_with_current_freshness(original, db, model_id=uuid.uuid4())
    assert hit.cache_status == "cache_hit" and original.cache_status is None
    assert (hit.route_type, hit.reason, hit.freshness) == ("source", decision.reason, freshness)
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_composed_answer_discloses_parts_served_from_the_result_cache():
    """A composed answer is live only when every part was read for this request.

    A part re-served from the result cache keeps its origin's freshness, and
    the composed answer says it used cached parts without claiming to be a
    cache hit itself. Covers Bug-18469, Bug-14935, Bug-15004 and Bug-13936.
    """
    live = ResultFreshness(is_live=True, is_stale=False)
    fresh = ExecuteResponse(
        rows=[{"n": 1}], columns=["n"], rows_returned=1, execution_ms=1, bytes_processed=0,
        route_type="source", reason="no aggregate", freshness=live, aggregate_id=None,
    )
    cached = await _cached_response_with_current_freshness(fresh, AsyncMock(), model_id=uuid.uuid4())

    all_fresh = _composite_part_evidence([fresh, fresh])
    assert all_fresh["freshness"] == live and all_fresh["cached_parts"] is False

    mixed = ExecuteResponse(
        rows=[], columns=[], rows_returned=0, execution_ms=0, bytes_processed=0,
        route_type="composite", aggregate_id=None, **_composite_part_evidence([cached, fresh]),
    )
    assert (mixed.freshness.is_live, mixed.freshness.is_stale) == (False, False)
    assert mixed.cached_parts is True and mixed.cache_status is None
    assert [part.cache_status for part in mixed.part_routes] == ["cache_hit", None]
    assert mixed.model_dump(mode="json")["cached_parts"] is True

    all_cached = _composite_part_evidence([cached, cached])
    assert all_cached["cached_parts"] is True and "cache_status" not in all_cached
    assert all_cached["freshness"].is_live is False
    assert _composite_part_evidence([mixed, fresh])["cached_parts"] is True

    refreshed = datetime(2026, 8, 3, 9, 30, tzinfo=timezone.utc)
    stale = fresh.model_copy(update={
        "route_type": "aggregate",
        "freshness": ResultFreshness(last_refreshed_at=refreshed, is_live=False, is_stale=True),
    })
    with_stale = _composite_part_evidence([cached, stale])
    assert with_stale["freshness"] == ResultFreshness(last_refreshed_at=refreshed, is_live=False, is_stale=True)
    assert [part.cache_status for part in with_stale["part_routes"]] == ["cache_hit", None]
    assert (cached.cache_status, cached.freshness) == ("cache_hit", live)


@pytest.mark.asyncio
async def test_aggregate_result_freshness_comes_from_scoped_served_artifact():
    refreshed = datetime(2026, 8, 3, 9, 30, tzinfo=timezone.utc)
    row = types.SimpleNamespace(
        last_refreshed_at=refreshed,
        status="fresh",
        is_stale=False,
        latest_refresh_status="failed",
        cron_expression="0 * * * *",
        is_enabled=True,
    )
    db = _freshness_db(row)
    decision = RouteDecision(
        route_type="aggregate",
        rewritten_query="SELECT 1",
        reason="aggregate",
        aggregate_id=str(uuid.uuid4()),
    )
    with (
        patch(
            # Bug-8528: _result_freshness resolves the grace window through
            # the SHARED shared.staleness_gate.resolve_overdue_grace_seconds,
            # so the config read to intercept lives in that resolver, not on
            # this module. Patching the removed local import would silently
            # stop controlling the threshold under test.
            "shared.config.bootstrap.system_snapshot_get", return_value=1
        ),
        patch.object(qr_staleness_gate, "artifact_overdue", return_value=False),
    ):
        freshness = await _result_freshness(
            decision, db, model_id=uuid.uuid4()
        )
    assert freshness is not None
    assert freshness.last_refreshed_at == refreshed
    assert freshness.is_live is False
    assert freshness.is_stale is False
    assert freshness.latest_refresh_failed is True


@pytest.mark.asyncio
async def test_pocket_result_freshness_reports_current_stale_verdict():
    refreshed = datetime(2026, 8, 3, 8, 0, tzinfo=timezone.utc)
    row = types.SimpleNamespace(
        last_refresh_at=refreshed,
        status="fresh",
        cron_expression="0 * * * *",
        is_enabled=True,
    )
    db = _freshness_db(row)
    decision = RouteDecision(
        route_type="pocket",
        rewritten_query="SELECT 1",
        reason="pocket",
        pocket_id=str(uuid.uuid4()),
    )
    with (
        patch(
            # Bug-8528: _result_freshness resolves the grace window through
            # the SHARED shared.staleness_gate.resolve_overdue_grace_seconds,
            # so the config read to intercept lives in that resolver, not on
            # this module. Patching the removed local import would silently
            # stop controlling the threshold under test.
            "shared.config.bootstrap.system_snapshot_get", return_value=0
        ),
        patch.object(qr_staleness_gate, "artifact_overdue", return_value=True),
    ):
        freshness = await _result_freshness(
            decision, db, model_id=uuid.uuid4()
        )
    assert freshness is not None
    assert freshness.last_refreshed_at == refreshed
    assert freshness.is_live is False
    assert freshness.is_stale is True


@pytest.mark.asyncio
async def test_accelerated_freshness_fails_closed_when_artifact_lookup_misses():
    db = _freshness_db(None)
    decision = RouteDecision(
        route_type="aggregate",
        rewritten_query="SELECT 1",
        reason="aggregate",
        aggregate_id=str(uuid.uuid4()),
    )
    assert await _result_freshness(
        decision, db, model_id=uuid.uuid4()
    ) is None


def _cached_accelerated_response(
    route_type: str, refreshed: datetime,
) -> ExecuteResponse:
    artifact_id = str(uuid.uuid4())
    receipt_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    return ExecuteResponse(
        rows=[{"account_id": 7, "value": 42}],
        columns=["account_id", "value"],
        route_type=route_type,
        reason=f"served by {route_type}",
        aggregate_id=artifact_id if route_type == "aggregate" else None,
        pocket_id=artifact_id if route_type == "pocket" else None,
        execution_ms=8,
        bytes_processed=128,
        rows_returned=1,
        freshness=ResultFreshness(
            last_refreshed_at=refreshed,
            is_live=False,
            is_stale=False,
        ),
        receipt_id=receipt_id,
        receipt_origin={
            "origin_receipt_id": receipt_id,
            "origin_step_references": [
                {
                    "step_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                    "receipt_id": receipt_id,
                    "kind": route_type,
                    "status": "succeeded",
                }
            ],
            "source_observations": [
                {
                    "source_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                    "kind": "postgresql",
                    "project_connection_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
                }
            ],
            "materialization_generation": {
                "status": "fresh",
                "active_refresh_run_id": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
                "physical_table_name": "artifact_rows",
                "target_schema": "analytics",
                "target_id": "ffffffff-ffff-4fff-8fff-ffffffffffff",
            },
        },
    )


@pytest.mark.asyncio
async def test_aggregate_cache_hit_preserves_timestamp_and_crosses_stale_deadline():
    original_refreshed = datetime(2026, 8, 3, 7, 0, tzinfo=timezone.utc)
    current_artifact_refresh = datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc)
    cached = _cached_accelerated_response("aggregate", original_refreshed)
    row = types.SimpleNamespace(
        last_refreshed_at=current_artifact_refresh,
        status="fresh",
        is_stale=False,
        cron_expression="0 * * * *",
        is_enabled=True,
    )
    db = _freshness_db(row)

    with (
        patch(
            # Bug-8528: _result_freshness resolves the grace window through
            # the SHARED shared.staleness_gate.resolve_overdue_grace_seconds,
            # so the config read to intercept lives in that resolver, not on
            # this module. Patching the removed local import would silently
            # stop controlling the threshold under test.
            "shared.config.bootstrap.system_snapshot_get", return_value=1
        ),
        patch.object(qr_staleness_gate, "artifact_overdue", side_effect=[False, True]) as overdue,
    ):
        before_deadline = await _cached_response_with_current_freshness(
            cached, db, model_id=uuid.uuid4(),
        )
        after_deadline = await _cached_response_with_current_freshness(
            cached, db, model_id=uuid.uuid4(),
        )

    assert before_deadline.freshness is not None
    assert before_deadline.freshness.is_stale is False
    assert after_deadline.freshness is not None
    assert after_deadline.freshness.is_stale is True
    assert before_deadline.freshness.last_refreshed_at == original_refreshed
    assert after_deadline.freshness.last_refreshed_at == original_refreshed
    assert all(call.args[1] == original_refreshed for call in overdue.call_args_list)
    assert before_deadline.rows == after_deadline.rows == cached.rows
    assert before_deadline.rows is not cached.rows
    assert cached.freshness is not None and cached.freshness.is_stale is False
    assert cached.freshness.last_refreshed_at == original_refreshed


@pytest.mark.asyncio
async def test_pocket_cache_hit_preserves_timestamp_and_crosses_stale_deadline():
    original_refreshed = datetime(2026, 8, 3, 7, 0, tzinfo=timezone.utc)
    cached = _cached_accelerated_response("pocket", original_refreshed)
    row = types.SimpleNamespace(
        last_refresh_at=datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc),
        status="fresh",
        cron_expression="0 * * * *",
        is_enabled=True,
    )
    db = _freshness_db(row)

    with (
        patch(
            # Bug-8528: _result_freshness resolves the grace window through
            # the SHARED shared.staleness_gate.resolve_overdue_grace_seconds,
            # so the config read to intercept lives in that resolver, not on
            # this module. Patching the removed local import would silently
            # stop controlling the threshold under test.
            "shared.config.bootstrap.system_snapshot_get", return_value=1
        ),
        patch.object(qr_staleness_gate, "artifact_overdue", side_effect=[False, True]) as overdue,
    ):
        before_deadline = await _cached_response_with_current_freshness(
            cached, db, model_id=uuid.uuid4(),
        )
        after_deadline = await _cached_response_with_current_freshness(
            cached, db, model_id=uuid.uuid4(),
        )

    assert before_deadline.freshness is not None
    assert before_deadline.freshness.is_stale is False
    assert after_deadline.freshness is not None
    assert after_deadline.freshness.is_stale is True
    assert before_deadline.freshness.last_refreshed_at == original_refreshed
    assert after_deadline.freshness.last_refreshed_at == original_refreshed
    assert all(call.args[1] == original_refreshed for call in overdue.call_args_list)
    assert before_deadline.rows == after_deadline.rows == cached.rows
    assert before_deadline.rows is not cached.rows
    assert cached.freshness is not None and cached.freshness.is_stale is False


@pytest.mark.asyncio
@pytest.mark.parametrize("route_type", ["aggregate", "pocket"])
async def test_bug_9227_cache_hit_refuses_when_the_artifact_lookup_fails(route_type):
    """Bug-9227: an UNPROVABLE artifact lookup refuses the cached entry.

    History of this assertion, because it has been inverted once already:
    Bug-8581 established that an ABSENT artifact row is proof of deletion and
    must refuse. It left the EXCEPTION path failing open — serving the cached
    rows with the freshness block omitted — trading correctness for latency on
    the argument that a transient blip should not stampede the source.

    That trade does not hold. This lookup is the ONLY gate between a retired,
    deleted, stale or invalidated artifact and a served result: the cache key
    carries the deploy pointer, and an artifact is not part of the model
    snapshot, so nothing in the key moves when one is retired. The fast path
    returns BEFORE ``route_query``, so no matcher gate runs on a hit. Failing
    the lookup open therefore re-opens precisely the window Bug-8581 closed,
    and "the next cache miss would catch it" is circular — a hit never becomes
    a miss while the entry keeps being served.

    ``None`` makes the caller treat the entry as a MISS and re-route for real.
    A re-route is never wrong, only slower.
    """
    refreshed = datetime(2026, 8, 3, 7, 0, tzinfo=timezone.utc)
    cached = _cached_accelerated_response(route_type, refreshed)
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=RuntimeError("connection reset"))
    db.begin_nested = MagicMock(side_effect=lambda: _Savepoint())

    served = await _cached_response_with_current_freshness(
        cached, db, model_id=uuid.uuid4(),
    )

    assert served is None, (
        "an unprovable artifact lookup must refuse the cached result "
        "(fail closed), not serve it with the freshness diagnostic dropped"
    )
    # The shared cached object is never mutated by a refusal.
    assert cached.freshness is not None
    assert cached.freshness.last_refreshed_at == refreshed
    assert cached.freshness.is_stale is False


@pytest.mark.asyncio
@pytest.mark.parametrize("route_type", ["aggregate", "pocket"])
async def test_bug_8581_cached_response_is_refused_when_its_artifact_is_gone(
    route_type,
):
    """The artifact this cached response NAMES no longer exists.

    Deleting a pocket (or an aggregate) changes nothing in the cache key — an
    artifact is not part of the model snapshot, so neither deployed_version_id
    nor deploy_epoch moves — and the cache fast path returns before route_query,
    so the matcher's built_for gate never runs. Observed live
    (LIVE-POCKET-RLS-001, 2026-08-04): a pocket was DELETEd, its physical table
    verified gone, and the same query kept returning route_type=pocket with the
    deleted pocket's id and a routed SQL naming the dropped table for 15+
    seconds. ``None`` tells the caller to treat the entry as a MISS.
    """
    refreshed = datetime(2026, 8, 3, 7, 0, tzinfo=timezone.utc)
    cached = _cached_accelerated_response(route_type, refreshed)
    db = _freshness_db(None)  # artifact row absent = deleted

    served = await _cached_response_with_current_freshness(
        cached, db, model_id=uuid.uuid4(),
    )

    assert served is None


@pytest.mark.asyncio
async def test_bug_8581_cached_response_is_refused_when_its_pocket_is_retired(
    route_type="pocket",
):
    """Retired is as unservable as deleted: the row survives but the matcher
    refuses it and the retirement sweep drops its physical table."""
    refreshed = datetime(2026, 8, 3, 7, 0, tzinfo=timezone.utc)
    cached = _cached_accelerated_response(route_type, refreshed)
    db = _freshness_db(
        types.SimpleNamespace(
            status="stale",
            retired_at=datetime(2026, 8, 4, tzinfo=timezone.utc),
            last_refresh_at=refreshed,
            cron_expression=None,
            is_enabled=False,
        )
    )

    served = await _cached_response_with_current_freshness(
        cached, db, model_id=uuid.uuid4(),
    )

    assert served is None


@pytest.mark.asyncio
async def test_bug_8581_cached_response_is_refused_when_its_aggregate_is_retired():
    refreshed = datetime(2026, 8, 3, 7, 0, tzinfo=timezone.utc)
    cached = _cached_accelerated_response("aggregate", refreshed)
    db = _freshness_db(
        types.SimpleNamespace(
            status="retired",
            last_refreshed_at=refreshed,
            is_stale=False,
            cron_expression=None,
            is_enabled=False,
        )
    )

    served = await _cached_response_with_current_freshness(
        cached, db, model_id=uuid.uuid4(),
    )

    assert served is None


@contextmanager
def _cache_fixture_render():
    """Supply the rendered source and detail SQL for the synthetic model."""
    sql = 'SELECT "amount" FROM "orders"'
    with (
        patch("src.rewrite.source_sql.rewrite_for_source", new=AsyncMock(return_value=sql)),
        patch("src.rewrite.raw_sql.rewrite_for_raw", new=AsyncMock(return_value=sql)),
    ):
        yield


def _cache_hit_logical_query(model_id: uuid.UUID):
    from src.ir.logical_query import LogicalQuery

    return LogicalQuery(
        model_id=str(model_id),
        protocol="jdbc",
        raw_query='SELECT "amount" FROM "modely"',
        requested_measures=[],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="cache-hit-freshness",
        select_star=False,
        from_tables=["modely"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route_type", ["aggregate", "pocket"])
@pytest.mark.parametrize("ack_receipt_id", ["aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", None])
async def test_handle_execute_cache_hit_revalidates_freshness_before_early_return(
    route_type, ack_receipt_id,
):
    """Bug-12551/Bug-12388: a missing acknowledgment never reuses an old receipt.

    R2 integration guard: deleting the cache-hit helper call must fail.

    The real ``_handle_execute`` early return receives a cached response, skips
    route/source execution, reads current scoped artifact policy, preserves the
    rows and serving timestamp, and returns a detached response.
    """
    model_id = uuid.uuid4()
    original_refreshed = datetime(2026, 8, 3, 7, 0, tzinfo=timezone.utc)
    cached = _cached_accelerated_response(route_type, original_refreshed)
    current_row = types.SimpleNamespace(
        last_refreshed_at=datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc),
        last_refresh_at=datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc),
        status="fresh" if route_type == "aggregate" else "fresh",
        is_stale=False,
        cron_expression="0 * * * *",
        is_enabled=True,
    )
    db = _freshness_db(current_row)
    logical = _cache_hit_logical_query(model_id)
    bound = types.SimpleNamespace(
        model=types.SimpleNamespace(
            id=model_id,
            deployed_version_id=uuid.uuid4(),
        ),
        logical_query=logical,
        resolved_measures=[],
        resolved_dimensions=[],
        resolved_filters=[],
        has_passthrough_expressions=False,
    )
    route_mock = AsyncMock(side_effect=AssertionError("router must be skipped"))
    execute_mock = AsyncMock(side_effect=AssertionError("source must be skipped"))
    cache_hit_log = AsyncMock(return_value=ack_receipt_id)

    with (
        _cache_fixture_render(),
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.api.query_parameters._parse', return_value=logical),
        patch.object(qr_kpi_table_query, "_detect_kpi_table", return_value=False),
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=AsyncMock(return_value=bound)),
        patch('src.security.persona_gate.apply_persona_gate', new=AsyncMock(return_value=None)),
        patch('src.api.field_compatibility._evaluate_bound_field_compatibility', new=AsyncMock(return_value=None)),
        patch.object(_routes._cache, "get", return_value=cached),
        patch.object(qr_query_success_log, "record_query_cache_hit", new=cache_hit_log),
        patch('src.routing.router.route_query', new=route_mock),
        patch.object(qr_query_observation, "execute_with_observation", new=execute_mock),
        patch(
            # Bug-8528: _result_freshness resolves the grace window through
            # the SHARED shared.staleness_gate.resolve_overdue_grace_seconds,
            # so the config read to intercept lives in that resolver, not on
            # this module. Patching the removed local import would silently
            # stop controlling the threshold under test.
            "shared.config.bootstrap.system_snapshot_get", return_value=1
        ),
        patch.object(qr_staleness_gate, "artifact_overdue", return_value=True) as overdue,
    ):
        served = await _handle_execute(
            ExecuteRequest(
                model_id=str(model_id),
                raw_query='SELECT "amount" FROM "modely"',
                protocol="jdbc",
            ),
            db,
            user_identity="analyst@example.com",
            tenant_id="acme-demo",
        )

    route_mock.assert_not_awaited()
    execute_mock.assert_not_awaited()
    # Bug-8581: two statements now, both indexed primary-key reads inside their
    # own SAVEPOINT — the servability check that proves the cached response's
    # artifact still exists, then the freshness read. Still no route and no
    # source execution, which is what this count exists to pin.
    assert db.execute.await_count == 2
    params = db.execute.await_args.args[0].compile().params
    assert model_id in params.values()
    assert uuid.UUID(cached.aggregate_id or cached.pocket_id) in params.values()
    assert served is not cached
    assert served.receipt_id == ack_receipt_id
    assert served.rows == cached.rows
    assert served.rows is not cached.rows
    assert served.freshness is not None and served.freshness.is_stale is True
    assert served.freshness.last_refreshed_at == original_refreshed
    assert cached.freshness is not None and cached.freshness.is_stale is False
    assert cached.freshness.last_refreshed_at == original_refreshed
    assert overdue.call_args.args[1] == original_refreshed
    # The shared cache object carries the originating receipt needed to prove
    # provenance; the caller receives a detached copy carrying this
    # acknowledgement's new ID.
    assert cache_hit_log.await_args.kwargs["cached"] is not served
    assert cache_hit_log.await_args.kwargs["cached"].receipt_id == (
        "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route_type", ["aggregate", "pocket"])
async def test_bug_9227_handle_execute_cache_hit_reroutes_when_lookup_fails(
    route_type,
):
    """Bug-9227, end to end: an unprovable artifact lookup on a cache HIT drops
    the entry and RE-ROUTES — it does not replay the cached rows.

    This is the whole-pipeline half of
    ``test_bug_9227_cache_hit_refuses_when_the_artifact_lookup_fails``. It
    matters separately because the refusal is only worth anything if the caller
    actually reaches the router afterwards: a ``None`` that ended the request,
    or one that left the entry in the cache to be replayed on the next hit,
    would satisfy the unit test and still ship the defect.

    Pre-fix this test fails on ``route_mock.assert_awaited()`` — the old code
    returned the cached response with the freshness block dropped, and the
    router was never reached.
    """
    model_id = uuid.uuid4()
    original_refreshed = datetime(2026, 8, 3, 7, 0, tzinfo=timezone.utc)
    cached = _cached_accelerated_response(route_type, original_refreshed)
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=RuntimeError("connection reset"))
    db.begin_nested = MagicMock(side_effect=lambda: _Savepoint())
    logical = _cache_hit_logical_query(model_id)
    bound = types.SimpleNamespace(
        model=types.SimpleNamespace(
            id=model_id, deployed_version_id=uuid.uuid4(),
        ),
        logical_query=logical,
        resolved_measures=[],
        resolved_dimensions=[],
        resolved_filters=[],
        has_passthrough_expressions=False,
    )
    # The re-route the refusal must produce. Anything that reaches these
    # proves the query was answered for real instead of replayed.
    _reroute_decision = RouteDecision(
        route_type="source",
        rewritten_query='SELECT "amount" FROM "modely"',
        reason="Re-routed after an unprovable cached artifact",
    )
    route_mock = AsyncMock(return_value=_reroute_decision)
    # (rows, bytes_processed, columns, chosen_source, elapsed_ms, decision)
    execute_mock = AsyncMock(
        return_value=(
            [{"amount": 41}], 0, ["amount"], None, 3, _reroute_decision,
        )
    )
    delete_mock = MagicMock()

    with (
        _cache_fixture_render(),
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.api.query_parameters._parse', return_value=logical),
        patch.object(qr_kpi_table_query, "_detect_kpi_table", return_value=False),
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=AsyncMock(return_value=bound)),
        patch('src.security.persona_gate.apply_persona_gate', new=AsyncMock(return_value=None)),
        patch('src.api.field_compatibility._evaluate_bound_field_compatibility', new=AsyncMock(return_value=None)),
        patch.object(_routes._cache, "get", return_value=cached),
        patch.object(_routes._cache, "delete", new=delete_mock),
        patch.object(_routes._cache, "set", new=MagicMock()),
        patch.object(qr_query_success_log, "record_query_cache_hit", new=AsyncMock()),
        patch('src.routing.router.route_query', new=route_mock),
        patch.object(qr_query_observation, "execute_with_observation", new=execute_mock),
        patch.object(
            qr_query_trace, "_build_trace",
            new=AsyncMock(return_value=_routes.PipelineTrace()),
        ),
        patch.object(qr_query_result_freshness, "_result_freshness", new=AsyncMock(return_value=None)),
    ):
        served = await _handle_execute(
            ExecuteRequest(
                model_id=str(model_id),
                raw_query='SELECT "amount" FROM "modely"',
                protocol="jdbc",
            ),
            db,
            user_identity="analyst@example.com",
            tenant_id="acme-demo",
        )

    route_mock.assert_awaited()
    delete_mock.assert_called()
    assert served is not cached
    # The stale cached rows must NOT be what came back.
    assert served.rows == [{"amount": 41}]
    assert served.route_type == "source"
    # The shared cached object was never mutated by the refusal.
    assert cached.freshness is not None
    assert cached.freshness.last_refreshed_at == original_refreshed
    assert cached.freshness.is_stale is False


# ---------------------------------------------------------------------------
# Bug-8449 / Bug-8427 — the execute path must publish the applied row-security
# rule ids, exactly as the explain path always has.
#
# Without this field a caller cannot tell a result set emptied by a row-security
# predicate from a genuinely empty one, and the KPI builder renders a governance
# denial as "N/A" / "Insufficient Data" (live-reproduced 2026-07-29 against
# acme-demo/modelx, where the tenant admin matches no role_predicate rule and the
# router rewrites to `... WHERE 0 = 1`).
# ---------------------------------------------------------------------------

from src.api.routes import (  # noqa: E402
    DENY_ALL_RULE_ID,
    RouteDecision,
    _security_rule_ids,
)


def test_execute_response_defaults_security_rules_to_empty_list():
    """A legacy caller that never sets the field must still deserialise, and an
    empty list must mean "no rule fired" — never "unknown"."""
    resp = ExecuteResponse(
        rows=[],
        columns=[],
        route_type="source",
        aggregate_id=None,
        execution_ms=0,
        bytes_processed=0,
        rows_returned=0,
    )
    assert resp.security_rules_applied == []
    assert "security_rules_applied" in resp.model_dump()
    assert resp.model_dump(mode="json")["narrowed_by_row_security"] is False


def test_execute_response_carries_the_deny_all_sentinel():
    resp = ExecuteResponse(
        rows=[{"value": None}],
        columns=["value"],
        route_type="source",
        reason="Row security active (1 rule(s): __deny_all__)",
        aggregate_id=None,
        execution_ms=1,
        bytes_processed=0,
        rows_returned=1,
        security_rules_applied=[DENY_ALL_RULE_ID],
    )
    assert resp.model_dump()["security_rules_applied"] == ["__deny_all__"]
    # Owner decision Phase 3 Q5 (Bug-14004): a deny-all narrowed the answer too.
    assert resp.model_dump(mode="json")["narrowed_by_row_security"] is True


def test_deny_all_rule_id_matches_the_compiler_sentinel():
    """The execute-contract constant and the compiler's sentinel must be the same
    string, or a consumer branching on one silently never fires."""
    from shared.security.predicate_compiler import _deny_all_predicate

    assert DENY_ALL_RULE_ID in _deny_all_predicate().active_rule_ids


def test_security_rule_ids_is_shared_by_execute_and_explain():
    """Both endpoints must publish the identical value for the same decision —
    a consumer must not have to know which endpoint it called."""
    decision = RouteDecision(
        route_type="source",
        rewritten_query="SELECT 1 WHERE 0 = 1",
        reason="Row security active",
        security_rules_applied=[
            {"rule_id": DENY_ALL_RULE_ID, "rule_name": "coverage deny-all",
             "predicate_sql": "0 = 1"},
        ],
    )
    ids = _security_rule_ids(decision)
    assert ids == [DENY_ALL_RULE_ID]

    execute = ExecuteResponse(
        rows=[], columns=[], route_type="source", aggregate_id=None,
        execution_ms=0, bytes_processed=0, rows_returned=0,
        security_rules_applied=ids,
    )
    explain = ExplainResponse(
        route_type="source", aggregate_id=None, reason="Row security active",
        rewritten_query="SELECT 1 WHERE 0 = 1", requested_measures=[],
        requested_dimensions=[], grain=[], query_fingerprint="fp",
        security_rules_applied=ids,
    )
    assert execute.security_rules_applied == explain.security_rules_applied


def test_security_rule_ids_never_leaks_predicate_sql_or_rule_names():
    """The field discloses THAT a policy applied, never WHAT it filters on."""
    decision = RouteDecision(
        route_type="source",
        rewritten_query="SELECT 1",
        reason="Row security active",
        security_rules_applied=[
            {"rule_id": "rule-1", "rule_name": "EMEA manager scope",
             "predicate_sql": "\"country_code\" IN ('DE', 'FR')"},
        ],
    )
    ids = _security_rule_ids(decision)
    assert ids == ["rule-1"]
    blob = " ".join(ids)
    assert "country_code" not in blob
    assert "EMEA" not in blob


def test_security_rule_ids_tolerates_a_missing_or_malformed_entry():
    decision = RouteDecision(
        route_type="source",
        rewritten_query="SELECT 1",
        reason="",
        security_rules_applied=[{"rule_name": "no id"}, "not-a-dict", {"rule_id": "ok"}],
    )
    assert _security_rule_ids(decision) == ["ok"]


def test_security_rule_ids_on_a_decision_with_no_rules():
    decision = RouteDecision(
        route_type="aggregate", rewritten_query="SELECT 1", reason="Matched aggregate",
    )
    assert _security_rule_ids(decision) == []


# ---------------------------------------------------------------------------
# Bug-8449 — HANDLER wiring guard (producer-fixed-consumer-unwired class).
#
# The model-shape tests above all stay green if someone deletes
# ``security_rules_applied=_security_rule_ids(decision)`` from the /execute
# response builder — verified by mutation while writing them. This drives the
# real ``_handle_execute`` so the field must actually be populated by the
# handler, not merely be declarable on the model.
# ---------------------------------------------------------------------------

from src.api import routes as _routes  # noqa: E402


def _deny_all_decision():
    return RouteDecision(
        route_type="source",
        rewritten_query='SELECT SUM("Revenue") AS "value" FROM "t" WHERE 0 = 1',
        reason=(
            "Row security active (1 rule(s): __deny_all__); no RLS-safe aggregate "
            "matched; source route with predicate injection"
        ),
        security_rules_applied=[
            {"rule_id": DENY_ALL_RULE_ID, "rule_name": "row-security coverage deny-all",
             "predicate_sql": "0 = 1"},
        ],
    )


async def _run_handle_execute(decision):
    """Drive _handle_execute with every heavy collaborator stubbed."""
    from src.ir.logical_query import LogicalQuery

    body = _routes.ExecuteRequest(
        model_id="model-1", raw_query='SELECT SUM("Revenue") FROM "t"', protocol="jdbc",
    )
    bound = types.SimpleNamespace(
        model=types.SimpleNamespace(id="model-1", deployed_version_id="v1", deploy_epoch=7),
        logical_query=LogicalQuery(
            model_id="model-1", protocol="jdbc", raw_query=body.raw_query,
            requested_measures=[], requested_dimensions=[], filters=[],
            grain=[], order_by=[], limit=None, offset=None,
            query_fingerprint="fp",
        ),
        resolved_measures=[],
        resolved_dimensions=[],
        resolved_filters=[],
    )
    # The response cache is module-level and survives between tests; a stale hit
    # would short-circuit the handler and make this guard assert nothing.
    _routes._cache.clear()

    async def _observed(**kwargs):
        return ([{"value": None}], 0, ["value"], None, 3, decision)

    with (
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=AsyncMock(return_value=bound)),
        patch('src.api.field_compatibility._evaluate_bound_field_compatibility', new=AsyncMock(return_value=None)),
        patch('src.rewrite.query_rewriter.resolve_target_dialect_for_bound', new=AsyncMock(return_value='postgres')),
        patch('src.security.compile_row_security', new=AsyncMock(return_value=None)),
        # Cache-reuse volatility is not under test here.
        patch.object(qr_query_cache, "has_volatile_semantics", new=AsyncMock(return_value=False)),
        patch('src.routing.router.route_query', new=AsyncMock(return_value=decision)),
        patch.object(qr_query_observation, "execute_with_observation", new=_observed),
        patch.object(
            qr_query_trace, "_build_trace", new=AsyncMock(return_value=PipelineTrace()),
        ),
    ):
        return await _routes._handle_execute(
            body,
            db=AsyncMock(),
            user_identity="admin@acme-demo.com",
            principal=None,
            tenant_id="acme-demo",
        )


@pytest.mark.asyncio
async def test_execute_response_carries_the_bound_deployment_identity():
    """A governed execution receipt identifies the definition that produced rows."""
    decision = RouteDecision(
        route_type="source", rewritten_query="SELECT 1", reason="No active aggregate covers the requested grain and measures",
        receipt_id="receipt-7",
    )
    response = await _run_handle_execute(decision)
    assert response.executed_deployed_version_id == "v1"
    assert response.executed_deploy_epoch == 7
    assert response.receipt_id == "receipt-7"


@pytest.mark.asyncio
async def test_handle_execute_publishes_the_deny_all_rule_id():
    """The Bug-8427 shape: rows came back but every value is NULL because the
    coverage predicate rewrote to ``WHERE 0 = 1``. A consumer must be able to
    see that structurally, not by parsing ``reason``."""
    resp = await _run_handle_execute(_deny_all_decision())
    assert resp.rows == [{"value": None}]
    assert resp.security_rules_applied == [DENY_ALL_RULE_ID], (
        "the /execute handler must publish the applied row-security rule ids"
    )
    assert resp.freshness is not None
    assert resp.freshness.is_live is True


@pytest.mark.asyncio
async def test_handle_execute_reports_no_rules_when_none_applied():
    """The negative half: an unrestricted query must report an EMPTY list, so a
    consumer can trust empty to mean "no policy fired"."""
    decision = RouteDecision(
        route_type="aggregate",
        rewritten_query="SELECT 1",
        reason="Matched aggregate agg-1",
        aggregate_id="agg-1",
    )
    resp = await _run_handle_execute(decision)
    assert resp.security_rules_applied == []


def test_security_rule_ids_tolerates_a_decision_without_the_attribute():
    """Several internal callers build a duck-typed decision object. A DIAGNOSTIC
    field must never be able to break the execution path it describes — this
    exact AttributeError took out 9 tests across three modules while Bug-8449
    was being written, so it gets its own guard rather than an incidental one."""
    class _DuckDecision:
        route_type = "source"
        rewritten_query = "SELECT 1"
        reason = ""
        aggregate_id = None
        pocket_id = None

    assert _security_rule_ids(_DuckDecision()) == []


def _kpi_logical_query():
    from src.ir.logical_query import LogicalQuery

    return LogicalQuery(
        model_id="11111111-1111-4111-8111-111111111111",
        protocol="jdbc",
        raw_query='SELECT * FROM "modelx$KPIs"',
        requested_measures=[],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="fp-kpis",
        select_star=True,
        from_tables=["$KPIs"],
    )


async def _run_kpi_table_query(compiled):
    lq = _kpi_logical_query()
    db = AsyncMock()
    # No live KPI values are available. The model lookup still returns a
    # synchronous SQLAlchemy result after the awaited execute call.
    db.execute.return_value = types.SimpleNamespace(
        scalar_one_or_none=lambda: types.SimpleNamespace(
            id=uuid.UUID(lq.model_id),
            deployed_version_id=uuid.uuid4(),
            deploy_epoch=1,
            project=types.SimpleNamespace(display_name="Project 1"),
        ),
    )
    compile_mock = (
        AsyncMock(side_effect=compiled)
        if isinstance(compiled, Exception)
        else AsyncMock(return_value=compiled)
    )
    with (
        patch('src.security.compile_row_security', new=compile_mock),
        patch.object(qr_query_success_log, "record_query_success", new=AsyncMock()),
    ):
        return await _routes._handle_kpi_table_query(
            db,
            "11111111-1111-4111-8111-111111111111",
            lq,
            principal=types.SimpleNamespace(user_identity="admin@acme-demo.com"),
            user_identity="admin@acme-demo.com",
            tenant_id="acme-demo",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("compilation_fails", [False, True], ids=["active-rule", "compile-error"])
async def test_kpi_table_withheld_artifact_does_not_report_an_applied_rule(compilation_fails):
    from shared.security.predicate_compiler import CompiledPredicate, RowSecurityCompileError

    compiled = RowSecurityCompileError("bad rule") if compilation_fails else CompiledPredicate(
        sql_expression='"country_code" IN (\'DE\')',
        active_rule_ids=("9e97a9b5-27b0-4b83-95b5-45b16bc21706",),
    )
    resp = await _run_kpi_table_query(compiled)
    assert resp.rows == []
    assert resp.kpi_artifact_skip_reason == "rls_live"
    assert resp.security_rules_applied == []


# ---------------------------------------------------------------------------
# R1 finding 1 — a FAILING artifact read must not poison the caller's
# transaction. Swallowing the exception in Python is not enough: a DB-level
# fault aborts the whole transaction, and on the cache-hit path this SELECT is
# the request's FIRST statement, so the abort would then take down
# record_query_cache_hit -> log_query (unguarded add/flush/commit) and turn a
# query already served from cache into a 500.
#
# Test escape: every existing freshness test drives a SUCCESSFUL or
# empty-result read, so none of them exercises what a faulting read does to
# the surrounding transaction. Guard: the two tests below. Tier: T1.
# ---------------------------------------------------------------------------


class _AbortingSession:
    """Models PostgreSQL's aborted-transaction rule closely enough to test it.

    A statement that raises marks the transaction aborted, and every later
    statement then fails with the driver's "current transaction is aborted"
    error — unless a SAVEPOINT taken before the failing statement is rolled
    back, which is exactly what ``db.begin_nested()`` does.
    """

    def __init__(self, *, fail_times: int = 1):
        self._fail_times = fail_times
        self.aborted = False
        self._savepoint_depth = 0
        self.executed = 0

    def begin_nested(self):
        session = self

        class _SavepointCtx:
            async def __aenter__(self_inner):
                session._savepoint_depth += 1
                return self_inner

            async def __aexit__(self_inner, exc_type, exc, tb):
                session._savepoint_depth -= 1
                if exc_type is not None:
                    # ROLLBACK TO SAVEPOINT clears the aborted state.
                    session.aborted = False
                return False

        return _SavepointCtx()

    async def execute(self, _stmt):
        if self.aborted:
            raise RuntimeError(
                "current transaction is aborted, commands ignored until "
                "end of transaction block"
            )
        self.executed += 1
        if self._fail_times > 0:
            self._fail_times -= 1
            self.aborted = True
            raise RuntimeError("canceling statement due to statement timeout")
        return types.SimpleNamespace(one_or_none=lambda: None)


@pytest.mark.asyncio
@pytest.mark.parametrize("route_type", ["aggregate", "pocket"])
async def test_failing_artifact_read_leaves_the_transaction_usable(route_type):
    """A faulting freshness read fails closed AND leaves the caller's
    transaction able to write. Without the SAVEPOINT the caller's next
    statement — the QueryLog write — raises and the request 500s."""
    db = _AbortingSession()
    decision = RouteDecision(
        route_type=route_type,
        rewritten_query="SELECT 1",
        reason=route_type,
        aggregate_id=str(uuid.uuid4()) if route_type == "aggregate" else None,
        pocket_id=str(uuid.uuid4()) if route_type == "pocket" else None,
    )

    assert await _result_freshness(decision, db, model_id=uuid.uuid4()) is None
    assert db.executed == 1, "the artifact read must actually have been attempted"
    assert db.aborted is False, (
        "the freshness read must not leave the caller's transaction aborted"
    )
    # The caller's very next statement (in production: the QueryLog write on
    # the cache-hit path) must still succeed.
    await db.execute("INSERT INTO query_logs ...")


@pytest.mark.asyncio
async def test_a_faulting_cache_revalidation_leaves_the_session_usable():
    """The end-to-end shape of the SAVEPOINT property.

    A fault during cache-hit revalidation must leave the caller's transaction
    able to write, or the request 500s on the very next statement (in
    production, the QueryLog write) instead of taking the re-route.

    The refusal itself is Bug-9227's contract and is asserted in
    ``test_bug_9227_cache_hit_refuses_when_the_artifact_lookup_fails``. This
    test owns the transaction half: the refusal is only usable if the session
    survives it. Before Bug-9227 this was asserted THROUGH the fail-open
    ("the cached rows still came back"), which is why removing the fail-open
    surfaced it here.
    """
    cached = _cached_accelerated_response(
        "aggregate", datetime(2026, 8, 3, 7, 0, tzinfo=timezone.utc),
    )
    db = _AbortingSession()

    served = await _cached_response_with_current_freshness(
        cached, db, model_id=uuid.uuid4(),
    )

    assert served is None, "an unprovable revalidation must refuse (Bug-9227)"
    assert db.executed == 1, "the artifact read must actually have been attempted"
    assert db.aborted is False, (
        "the faulting revalidation must not leave the caller's transaction "
        "aborted — the re-route that follows it needs a usable session"
    )
    await db.execute("INSERT INTO query_logs ...")


# ---------------------------------------------------------------------------
# Bug-8250 (finding 5) — the cache fast path must discriminate deploy_epoch
# ---------------------------------------------------------------------------
#
# The key builder's own contract is proven in
# tessallite/shared/tests/test_result_cache_key.py. What is proven HERE is the
# WIRING: that ``_handle_execute`` actually reads ``bound.model.deploy_epoch``
# and passes it. A correct builder that the production path never feeds is the
# exact "unit test passes, production path fails" shape this bug is a case of --
# ``Model.deploy_epoch``'s docstring claimed the router cache used it for months
# while the inline key never mentioned it.


async def _capture_cache_key(model_id, deployed_version_id, deploy_epoch):
    """Run the real ``_handle_execute`` and return the key it looked up."""
    logical = _cache_hit_logical_query(model_id)
    bound = types.SimpleNamespace(
        model=types.SimpleNamespace(
            id=model_id,
            deployed_version_id=deployed_version_id,
            deploy_epoch=deploy_epoch,
        ),
        logical_query=logical,
        resolved_measures=[],
        resolved_dimensions=[],
        resolved_filters=[],
        has_passthrough_expressions=False,
    )
    seen: list[tuple] = []

    def _capturing_get(key):
        seen.append(key)
        return None  # force a miss so the routing path below is exercised

    decision = types.SimpleNamespace(
        route_type="source", reason="no aggregate", aggregate_id=None,
        pocket_id=None, rewritten_query="SELECT 1", matched_aggregate=None,
        matched_pocket=None, skip_reasons=[], trace=None,
    )

    with (
        _cache_fixture_render(),
        patch.object(qr_query_parameters, "_bind_query_parameters", new=AsyncMock()),
        patch('src.api.query_parameters._parse', return_value=logical),
        patch.object(qr_kpi_table_query, "_detect_kpi_table", return_value=False),
        patch('src.security.persona_gate.bind_query_with_persona_surface', new=AsyncMock(return_value=bound)),
        patch('src.security.persona_gate.apply_persona_gate', new=AsyncMock(return_value=None)),
        patch('src.api.field_compatibility._evaluate_bound_field_compatibility', new=AsyncMock(return_value=None)),
        patch.object(_routes._cache, "get", side_effect=_capturing_get),
        patch('src.routing.router.route_query', new=AsyncMock(side_effect=RuntimeError('stop after the cache lookup'))),
    ):
        try:
            await _handle_execute(
                ExecuteRequest(
                    model_id=str(model_id),
                    raw_query='SELECT "amount" FROM "modely"',
                    protocol="jdbc",
                ),
                AsyncMock(),
                user_identity="analyst@example.com",
                tenant_id="acme-demo",
            )
        except Exception:
            # Routing is deliberately aborted; the cache lookup already happened.
            pass

    assert seen, "_handle_execute never consulted the result cache"
    return seen[0]


@pytest.mark.asyncio
async def test_cache_key_discriminates_a_same_version_epoch_bump():
    """A revert to the currently-deployed version must miss the cached result.

    ``deployed_version_id`` is unchanged by such a revert, so before this fix the
    pre-revert result still matched its key and was replayed -- with neither
    compatibility gate running, because the fast path returns before
    ``route_query``.
    """
    model_id = uuid.uuid4()
    version_id = uuid.uuid4()
    before = await _capture_cache_key(model_id, version_id, 3)
    after = await _capture_cache_key(model_id, version_id, 4)
    assert before != after, (
        "a deploy_epoch bump on the SAME version must change the cache key"
    )


@pytest.mark.asyncio
async def test_cache_key_is_stable_when_nothing_moves():
    """No false invalidation: an unchanged pointer keeps the same key."""
    model_id = uuid.uuid4()
    version_id = uuid.uuid4()
    first = await _capture_cache_key(model_id, version_id, 3)
    second = await _capture_cache_key(model_id, version_id, 3)
    assert first == second


@pytest.mark.asyncio
async def test_cached_source_rows_are_explicitly_a_reserve_after_the_source_changes():
    """F4 / Bug-12379: cached rows cannot be labelled a new source reading."""
    from shared.cache.result_cache import ResultCache

    source_value = 10
    cache = ResultCache(ttl_seconds=60, max_entries=2)
    original = ExecuteResponse(
        rows=[{"value": source_value}], columns=["value"], route_type="source",
        aggregate_id=None, execution_ms=1, bytes_processed=0, rows_returned=1,
        freshness=ResultFreshness(is_live=True, is_stale=False),
    )
    cache.set("query", original)
    source_value = 99
    served = await _cached_response_with_current_freshness(
        cache.get("query"), AsyncMock(), model_id=uuid.uuid4(),
    )
    assert served.rows == [{"value": 10}]
    assert served.rows[0]["value"] != source_value
    assert served.cache_status == "cache_hit"
    assert original.cache_status is None
    assert original.freshness.is_live is True


@pytest.mark.asyncio
async def test_cached_source_answer_preserves_safe_structural_explanation():
    from src.api._sql_disclosure import disclose_execute_response
    from src.api.query_result_freshness import _cached_response_with_current_freshness

    decision = RouteDecision(
        route_type="source", rewritten_query='SELECT "private_column" FROM "sales"',
        reason="north: invalid measure:revenue",
        aggregate_skipped_reasons=["invalid_semantic_objects"],
        security_rules_applied=[{"rule_id": "north"}],
    )
    stored = await _run_handle_execute(decision)
    model = types.SimpleNamespace(id="model-1", project_id="project")
    hit = await _cached_response_with_current_freshness(stored, AsyncMock(), model_id=model.id)
    with patch("src.api._sql_disclosure.may_disclose_physical_sql", return_value=False):
        for result in (stored, hit):
            public = await disclose_execute_response(
                result, AsyncMock(), None, model=model, force_route=None,
            )
            assert "invalid semantic object" in public.reason
            assert "Row security applied" in public.reason
            assert "north" not in public.reason and "revenue" not in public.reason
            assert public.routed_sql is None
            assert result.reason == decision.reason and result.routed_sql == decision.rewritten_query
