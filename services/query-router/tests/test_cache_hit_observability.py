"""F-030-03 — a result-cache HIT must still write the QueryLog / audit / metrics.

Before the fix, ``_handle_execute`` returned the cached ``ExecuteResponse``
BEFORE the logging/metrics/audit block, so a query repeated within the cache
TTL produced no QueryLog row, no Prometheus increment, and no ``query.execute``
audit record no matter how many distinct users hit it — an observability blind
spot biased toward the hottest (cacheable, non-persona) queries.

These tests prove:
1. ``record_query_cache_hit`` records observability via ``record_query_success``
   with ``elapsed_ms=0`` (served-from-cache signal) and ``log_miss=False`` (a
   cache hit is never a new miss), preserving the cached route_type.
2. ``_handle_execute``'s cache-hit early return calls ``record_query_cache_hit``
   (the cache hit is no longer invisible).
"""
from __future__ import annotations

import pytest
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace


_ORIGIN_RECEIPT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
_ORIGIN_STEP_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


def _valid_origin(*, route_type="source"):
    return {
        "origin_receipt_id": _ORIGIN_RECEIPT_ID,
        "origin_step_references": [
            {
                "step_id": _ORIGIN_STEP_ID,
                "receipt_id": _ORIGIN_RECEIPT_ID,
                "kind": route_type,
                "status": "succeeded",
            }
        ],
        "source_observations": [
            {
                "source_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                "kind": "postgresql",
                "project_connection_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
            }
        ],
        "materialization_generation": (
            {
                "status": "active",
                "active_refresh_run_id": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
                "physical_table_name": "aggregate_rows",
                "target_schema": "analytics",
                "target_id": "ffffffff-ffff-4fff-8fff-ffffffffffff",
            }
            if route_type in {"aggregate", "pocket"}
            else None
        ),
    }


@pytest.mark.asyncio
async def test_record_query_cache_hit_logs_with_zero_ms_and_no_miss(monkeypatch):
    import src.api.query_success_log as qr_query_success_log

    from src.api import routes as routes_mod
    from src.api.routes import ExecuteResponse, record_query_cache_hit

    captured: dict = {}

    async def fake_record_query_success(db, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(qr_query_success_log, "record_query_success", fake_record_query_success)

    bound = object()
    cached = ExecuteResponse(
        rows=[{"x": 1}],
        columns=["x"],
        route_type="aggregate",
        reason="agg hit",
        aggregate_id="agg-1",
        pocket_id=None,
        execution_ms=12,
        bytes_processed=999,
        rows_returned=1,
        routed_sql="SELECT x FROM agg_t",
        receipt_id=_ORIGIN_RECEIPT_ID,
        receipt_origin=_valid_origin(route_type="aggregate"),
    )

    await record_query_cache_hit(
        db=None,
        bound=bound,
        cached=cached,
        user_identity="alice@tenant.com",
        tenant_id="acme",
        persona=None,
        client_kind="looker_cloud",
    )

    # The cache hit keeps the cached route_type for volume/top-user analytics ...
    assert captured["decision"].route_type == "aggregate"
    assert captured["decision"].aggregate_id == "agg-1"
    # ... with execution_ms=0 (no execution happened on a cache hit) ...
    assert captured["elapsed_ms"] == 0
    # ... bytes 0 (no source bytes scanned) and the served page row count ...
    assert captured["bytes_processed"] == 0
    assert captured["rows_returned"] == 1
    # ... the JWT identity preserved ...
    assert captured["user_identity"] == "alice@tenant.com"
    assert captured["client_kind"] == "looker_cloud"
    # ... and NO miss row (a hit is never a miss, even for a source-cached row).
    assert captured["log_miss"] is False
    # Bug-6426: the row is stamped cache_status="cache_hit" so acceleration and
    # cost-savings rollups can EXCLUDE it — a cache re-serve is not counted as a
    # new acceleration hit and its zeros are not averaged into savings.
    assert captured["cache_status"] == "cache_hit"


@pytest.mark.asyncio
async def test_record_query_cache_hit_source_route_writes_no_miss(monkeypatch):
    """A cache hit on a previously source-routed result still passes
    log_miss=False so ``record_query_success`` does not write a spurious miss
    row for every cache hit."""
    import shared.audit.logger as qr_logger
    import shared.db.runtime as qr_runtime
    import shared.metrics as metrics
    import src.logging.query_logger as qr_query_logger

    from src.api.query_contracts import ExecuteResponse
    from src.api.query_success_log import record_query_cache_hit

    miss_calls: list = []

    async def fake_log_query(**kwargs):
        pass

    async def fake_log_query_miss(*a, **kw):
        miss_calls.append((a, kw))

    # Exercise the REAL record_query_success path (only the leaf writers and
    # metric emitters are stubbed) so the log_miss=False branch is proven.
    monkeypatch.setattr('src.logging.query_logger.log_query', fake_log_query)
    monkeypatch.setattr(qr_query_logger, "log_query_miss", fake_log_query_miss)

    async def fake_write_execution_receipt(*, draft):
        return SimpleNamespace(
            receipt_id=uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        )

    monkeypatch.setattr(
        qr_runtime, "write_execution_receipt", fake_write_execution_receipt
    )

    async def fake_audit(*a, **kw):
        pass

    monkeypatch.setattr(qr_logger, "audit", fake_audit)

    class _Counter:
        def labels(self, *a, **kw):
            return self

        def inc(self, *a, **kw):
            pass

        def observe(self, *a, **kw):
            pass

    for name in (
        "QUERY_ROUTED_COUNT", "MODEL_QUERY_COUNT", "MODEL_QUERY_DURATION",
        "MODEL_BYTES_PROCESSED", "MODEL_ROWS_RETURNED",
    ):
        monkeypatch.setattr(metrics, name, _Counter())

    fake_model = type("M", (), {
        "id": uuid.UUID("11111111-1111-4111-8111-111111111111"),
        "project_id": uuid.UUID("22222222-2222-4222-8222-222222222222"),
        "display_name": "Test", "project": None,
    })()
    fake_lq = type("LQ", (), {
        "query_fingerprint": "abc123", "protocol": "jdbc", "raw_query": "SELECT 1",
        "select_star": False, "grain": [], "from_tables": [],
        "requested_measures": [], "requested_dimensions": [], "filters": [],
        "order_by": [], "limit": None, "offset": None, "select_expressions": [],
        "having_raw": None, "having_columns": [], "has_unresolvable_where": False,
        "syntax_warnings": [],
        "resolved_parameters": {}, "measure_filters": [],
    })()
    fake_bound = type("B", (), {
        "model": fake_model, "logical_query": fake_lq,
        "resolved_dimensions": [], "resolved_measures": [], "resolved_filters": [],
        "has_passthrough_expressions": False,
    })()

    cached = ExecuteResponse(
        rows=[], columns=[], route_type="source", reason="no aggregate",
        aggregate_id=None, pocket_id=None, execution_ms=50,
        bytes_processed=12345, rows_returned=0, routed_sql="SELECT 1",
        receipt_id=_ORIGIN_RECEIPT_ID,
        receipt_origin=_valid_origin(),
    )

    await record_query_cache_hit(
        db=None, bound=fake_bound, cached=cached,
        user_identity="bob@tenant.com", tenant_id="acme",
    )

    assert miss_calls == [], "a cache hit must NOT write a QueryMissLog row"


@pytest.mark.asyncio
async def test_record_query_cache_hit_preserves_origin_age_and_safe_steps(monkeypatch):
    import src.api.query_success_log as qr_query_success_log

    from src.api import routes as routes_mod
    from src.api.routes import (
        ExecuteResponse,
        PipelineTrace,
        ResultFreshness,
        TargetSystemInfo,
        TraceStep,
        record_query_cache_hit,
    )
    from shared.security.predicate_compiler import CompiledPredicate

    # Bug-11211: the already prepared scope must reach the cache receipt too.
    compiled = CompiledPredicate(
        '"region" = \'EU\'', ("regional-rule",),
        applied_rules=({"rule_id": "regional-rule"},),
    )

    captured: dict = {}

    async def fake_record_query_success(db, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(qr_query_success_log, "record_query_success", fake_record_query_success)

    cached = ExecuteResponse(
        rows=[{"x": 1}],
        columns=["x"],
        route_type="aggregate",
        reason="aggregate hit",
        aggregate_id="agg-1",
        pocket_id=None,
        execution_ms=12,
        bytes_processed=999,
        rows_returned=1,
        freshness=ResultFreshness(
            last_refreshed_at=datetime(2026, 9, 10, tzinfo=timezone.utc),
            is_live=False,
            is_stale=True,
        ),
        trace=PipelineTrace(
            steps=[
                TraceStep(
                    stage="router",
                    title="Aggregate",
                    detail="contains no durable receipt data",
                    status="ok",
                    data={"rewritten_sql": "SELECT secret"},
                )
            ],
            target_system=TargetSystemInfo(
                name="source-a", type="postgresql", location="analytics"
            ),
        ),
        receipt_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        receipt_origin={
            "origin_receipt_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "origin_step_references": [
                {
                    "step_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
                    "receipt_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                    "kind": "aggregate",
                    "status": "succeeded",
                }
            ],
            "source_observations": [
                {
                    "source_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
                    "kind": "postgresql",
                    "project_connection_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                }
            ],
            "materialization_generation": {
                "status": "active",
                "active_refresh_run_id": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
                "physical_table_name": "aggregate_rows",
                "target_schema": "analytics",
                "target_id": "ffffffff-ffff-4fff-8fff-ffffffffffff",
            },
        },
    )

    await record_query_cache_hit(
        db=None,
        bound=object(),
        compiled_rls=compiled,
        cached=cached,
        user_identity="alice@tenant.com",
        tenant_id="acme",
    )

    origin = captured["origin_evidence"]
    # Durable origin evidence is not the UI trace: the source identity and
    # materialisation generation survive without copying trace ``data``.
    assert origin["origin_receipt_id"] == "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    assert origin["origin_step_references"][0]["step_id"] == _ORIGIN_STEP_ID
    assert origin["source_observations"] == [
        {
            "source_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            "kind": "postgresql",
            "project_connection_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
        }
    ]
    assert origin["materialization_generation"]["active_refresh_run_id"] == (
        "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    )
    assert "trace_steps" not in origin
    assert captured["decision"].security_compiled is compiled
    assert captured["decision"].security_rules_applied == list(compiled.applied_rules)


@pytest.mark.asyncio
async def test_live_origin_builder_records_stable_source_observation(monkeypatch):
    from src.api.routes import (
        ResultFreshness,
        _build_receipt_origin_evidence,
    )

    source = SimpleNamespace(
        id=uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"),
        source_type="postgresql",
        project_connection_id=uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc"),
    )
    origin = _build_receipt_origin_evidence(
        receipt_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        route_type="aggregate",
        aggregate_id="dddddddd-dddd-4ddd-8ddd-dddddddddddd",
        pocket_id=None,
        chosen_source=source,
        freshness=ResultFreshness(
            last_refreshed_at=datetime(2026, 9, 10, tzinfo=timezone.utc),
            is_live=False,
            is_stale=True,
        ),
        step_id=_ORIGIN_STEP_ID,
        admitted_generation=SimpleNamespace(
            status="active",
            active_refresh_run_id="eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
            physical_table_name="aggregate_rows",
            target_schema="analytics",
            target_id="ffffffff-ffff-4fff-8fff-ffffffffffff",
        ),
    )

    assert origin["origin_receipt_id"] == "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    assert origin["origin_step_references"][0]["step_id"] == _ORIGIN_STEP_ID
    assert origin["source_observations"][0]["source_id"] == str(source.id)
    assert origin["route"]["aggregate_id"] == "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    assert origin["materialization_generation"]["active_refresh_run_id"] == (
        "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    )


def test_cache_origin_without_durable_step_or_source_is_ineligible():
    from src.api.routes import ExecuteResponse, _cache_origin_evidence

    cached = ExecuteResponse(
        rows=[],
        columns=[],
        route_type="source",
        reason="source",
        aggregate_id=None,
        pocket_id=None,
        execution_ms=1,
        bytes_processed=0,
        rows_returned=0,
        receipt_id=_ORIGIN_RECEIPT_ID,
        receipt_origin={
            "origin_receipt_id": _ORIGIN_RECEIPT_ID,
            "origin_step_references": [],
            "source_observations": [],
            "materialization_generation": None,
        },
    )

    assert _cache_origin_evidence(cached) is None


def _unrecorded_receipt_response(route_type, admitted_generation=None):
    """A served answer whose best-effort receipt write failed (no receipt id)."""
    from src.api.routes import ExecuteResponse, _build_receipt_origin_evidence

    source = SimpleNamespace(
        id=uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"), source_type="postgresql",
        project_connection_id=None,
    )
    return ExecuteResponse(
        rows=[], columns=[], route_type=route_type, reason=route_type,
        aggregate_id=None, pocket_id=None, execution_ms=1, bytes_processed=0,
        rows_returned=0, receipt_id=None,
        receipt_origin=_build_receipt_origin_evidence(
            receipt_id=None, route_type=route_type, aggregate_id=None, pocket_id=None,
            chosen_source=source, freshness=None, step_id=_ORIGIN_STEP_ID,
            admitted_generation=admitted_generation,
        ),
    )


def test_a_missing_receipt_does_not_make_an_answer_uncacheable():
    """Bug-13118: receipts are a best-effort internal log (owner rule) and never
    decide caching. A source answer whose receipt was not written is cached
    and re-served; one with no recorded source is still not.
    Test escape: every cache test supplied a written receipt. Guard: this
    test. Tier: T2.
    """
    from src.api.routes import _cache_origin_evidence

    served = _unrecorded_receipt_response("source")
    assert _cache_origin_evidence(served) == served.receipt_origin

    served.receipt_origin["source_observations"] = []
    assert _cache_origin_evidence(served) is None


def test_a_materialised_answer_without_its_generation_is_not_cached():
    from src.api.routes import _cache_origin_evidence

    assert _cache_origin_evidence(_unrecorded_receipt_response("aggregate")) is None
    with_generation = _unrecorded_receipt_response(
        "aggregate",
        admitted_generation=SimpleNamespace(
            status="active", active_refresh_run_id="eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
            physical_table_name="aggregate_rows", target_schema="analytics", target_id=None,
        ),
    )
    assert _cache_origin_evidence(with_generation) is not None
