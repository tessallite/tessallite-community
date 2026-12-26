"""Bug-378: aggregate/pocket route with missing target metadata must
raise ValueError, not silently fall through to source execution.

Bug-5325: aggregate/pocket TARGET and normal-query SOURCE execution paths must
fail closed when the resolved ProjectConnection belongs to a DIFFERENT project
than the model owning the query — a cross-project connection must never execute.
"""
from __future__ import annotations

import types
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from unittest.mock import AsyncMock

import pytest

from shared.connection_scope import CONNECTION_NOT_IN_PROJECT, CrossProjectConnectionError
from shared.tests.scoped_records import scoped_scalar
from shared.db.models import (
    AggregateDefinition,
    DataSource,
    DataTarget,
    PocketDefinition,
    ProjectConnection,
)
from src.ir.logical_query import RouteDecision, SourceRenderEvidence


pytestmark = pytest.mark.unit


@dataclass
class _FakeBound:
    logical_query: types.SimpleNamespace
    model: types.SimpleNamespace
    # The route reads the statement's measures to name its time comparisons.
    resolved_measures: list = field(default_factory=list)
    source_evidence: SourceRenderEvidence = field(default_factory=SourceRenderEvidence)


def _bound(project_id=None):
    return _FakeBound(
        logical_query=types.SimpleNamespace(
            model_id="model-1",
            raw_query="SELECT 1",
        ),
        model=types.SimpleNamespace(
            id="model-1", slug="test", project_id=project_id or uuid.uuid4()
        ),
    )


class _MappedDB:
    """Fake async DB that returns objects keyed by ORM class via ``get``."""

    def __init__(self, mapping):
        # mapping: {ORM class: object}
        self._mapping = mapping

    async def get(self, cls, key):
        return self._mapping.get(cls)

    async def scalar(self, stmt):
        return await scoped_scalar(self)(stmt)


@pytest.mark.parametrize("kind", ["aggregate", "pocket"])
async def test_materialised_serving_retains_internal_default_port_context(kind, monkeypatch):
    """Bug-11826: a target's omitted port has the same meaning at build and serve."""
    from shared import source_executor
    from shared.config import source_db
    from src.api import routed_execution, routes

    project_id = uuid.uuid4()
    conn = ProjectConnection(
        id=uuid.uuid4(), project_id=project_id, connection_type="postgresql",
        config={"host": "storage", "database": "artifacts"},
    )
    target = DataTarget(id=uuid.uuid4(), project_connection_id=conn.id)
    artifact_cls = AggregateDefinition if kind == "aggregate" else PocketDefinition
    artifact = artifact_cls(id=uuid.uuid4(), target_id=target.id)
    db = _MappedDB({artifact_cls: artifact, DataTarget: target, ProjectConnection: conn})
    monkeypatch.setattr(source_db, "get_setting", AsyncMock(return_value=5432))
    monkeypatch.setattr(routed_execution, f"assert_{kind}_route_admissible", AsyncMock())
    monkeypatch.setattr(routed_execution, f"observe_{kind}_generation", AsyncMock())
    if kind == "aggregate":
        from src.routing import aggregate_generation_guard

        monkeypatch.setattr(aggregate_generation_guard, "assert_generation_unchanged", lambda *args, **kwargs: None)
    else:
        monkeypatch.setattr(routed_execution, "assert_generation_unchanged", lambda *args, **kwargs: None)

    async def execute(sql, execution_conn, tenant_db, **kwargs):
        assert await source_executor._resolve_source_db_endpoint_scoped(
            {}, execution_conn.config, connection=execution_conn,
        ) == ("storage", 5432, "artifacts")
        return [{"amount": 100}], 0, ["amount"]

    monkeypatch.setattr('src.execution.dispatcher.execute_on_connection', execute)
    decision = RouteDecision(
        route_type=kind, rewritten_query="SELECT amount FROM stored", reason=kind,
        **{f"{kind}_id": str(artifact.id)},
    )
    rows, _, columns, chosen_target = await routes.execute_routed_query(
        _bound(project_id), decision, db,
    )
    assert rows == [{"amount": 100}] and columns == ["amount"]
    assert chosen_target is target


async def test_aggregate_route_missing_target_errors():
    """When aggregate metadata is missing, _execute must raise ValueError
    instead of falling through to source."""
    from src.api.routes import execute_routed_query as _execute

    decision = RouteDecision(
        route_type="aggregate",
        rewritten_query="SELECT sum(revenue) FROM agg_missing",
        reason="aggregate match",
        aggregate_id="agg-nonexistent",
    )

    db = AsyncMock()
    db.get = AsyncMock(return_value=None)

    with pytest.raises(ValueError, match="AggregateDefinition.*not found"):
        await _execute(_bound(), decision, db)


async def test_pocket_route_missing_target_errors():
    """When pocket metadata is missing, _execute must raise ValueError."""
    from src.api.routes import execute_routed_query as _execute

    decision = RouteDecision(
        route_type="pocket",
        rewritten_query="SELECT * FROM pocket_missing",
        reason="pocket match",
        pocket_id="pocket-nonexistent",
    )

    db = AsyncMock()
    db.get = AsyncMock(return_value=None)

    with pytest.raises(ValueError, match="PocketDefinition.*not found"):
        await _execute(_bound(), decision, db)


# ---------------------------------------------------------------------------
# Bug-5325 — cross-project connection must fail closed at every execution site.
# These tests do NOT stub the resolver under test (resolve_endpoint_connection);
# they feed a connection whose project_id differs from the model's project_id
# and assert execution is rejected BEFORE execute_on_connection runs.
# ---------------------------------------------------------------------------


async def test_aggregate_target_cross_project_connection_rejected(monkeypatch):
    """An aggregate target whose connection belongs to another project must be
    rejected before execute_on_connection — no cross-project execution."""
    from src.api import routes as routes_mod
    from src.api.routes import execute_routed_query as _execute

    model_project = uuid.uuid4()
    other_project = uuid.uuid4()
    target = DataTarget(
        model_id="model-1", project_connection_id=uuid.uuid4()
    )
    conn = ProjectConnection(project_id=other_project)
    agg = AggregateDefinition(target_id=uuid.uuid4())
    db = _MappedDB({
        AggregateDefinition: agg,
        DataTarget: target,
        ProjectConnection: conn,
    })

    exec_spy = AsyncMock(return_value=([], 0, []))
    monkeypatch.setattr('src.execution.dispatcher.execute_on_connection', exec_spy)

    decision = RouteDecision(
        route_type="aggregate",
        rewritten_query="SELECT 1",
        reason="agg",
        aggregate_id="agg-1",
    )
    with pytest.raises(CrossProjectConnectionError):
        await _execute(_bound(project_id=model_project), decision, db)
    exec_spy.assert_not_called()


async def test_pocket_target_cross_project_connection_rejected(monkeypatch):
    """A pocket target whose connection belongs to another project must be
    rejected before execute_on_connection."""
    from src.api import routes as routes_mod
    from src.api.routes import execute_routed_query as _execute

    model_project = uuid.uuid4()
    other_project = uuid.uuid4()
    target = DataTarget(model_id="model-1", project_connection_id=uuid.uuid4())
    conn = ProjectConnection(project_id=other_project)
    pocket = PocketDefinition(target_id=uuid.uuid4())
    db = _MappedDB({
        PocketDefinition: pocket,
        DataTarget: target,
        ProjectConnection: conn,
    })

    exec_spy = AsyncMock(return_value=([], 0, []))
    monkeypatch.setattr('src.execution.dispatcher.execute_on_connection', exec_spy)

    decision = RouteDecision(
        route_type="pocket",
        rewritten_query="SELECT 1",
        reason="pocket",
        pocket_id="pocket-1",
    )
    with pytest.raises(CrossProjectConnectionError):
        await _execute(_bound(project_id=model_project), decision, db)
    exec_spy.assert_not_called()


async def test_source_cross_project_connection_rejected(monkeypatch):
    """A normal source-route query whose source connection belongs to another
    project must be rejected before execute_on_connection."""
    import src.api.routed_execution as qr_routed_execution

    from src.api import routes as routes_mod
    from src.api.routes import execute_routed_query as _execute

    model_project = uuid.uuid4()
    other_project = uuid.uuid4()
    source = DataSource(id=uuid.uuid4(), model_id="model-1", project_connection_id=uuid.uuid4())
    conn = ProjectConnection(project_id=other_project)
    db = _MappedDB({ProjectConnection: conn})

    # Keep render-evidence admission, but bypass the resolver's DB lookup so
    # this test isolates the connection guard.
    async def _fake_resolve_source(model_id, _db, *, bound=None, security_column_owners=(), decision=None):
        assert await routes_mod._collect_touched_source_ids(bound, _db, decision=decision) == {source.id}
        return source

    monkeypatch.setattr(qr_routed_execution, "_resolve_query_source", _fake_resolve_source)
    exec_spy = AsyncMock(return_value=([], 0, []))
    monkeypatch.setattr('src.execution.dispatcher.execute_on_connection', exec_spy)

    decision = RouteDecision(
        route_type="source",
        rewritten_query="SELECT 1",
        reason="source",
        target_dialect="postgres",
    )
    bound = _bound(project_id=model_project)
    bound.source_evidence.rendered_source_tables = {
        uuid.uuid4(): types.SimpleNamespace(source_id=source.id)
    }
    bound.source_evidence.rendered_sql = decision.rewritten_query
    bound.source_evidence.rendered_dialect = decision.target_dialect
    bound.source_evidence.rendered_security_stage = "pre_injection"
    with pytest.raises(CrossProjectConnectionError):
        await _execute(bound, decision, db)
    exec_spy.assert_not_called()


async def test_source_same_project_connection_executes(monkeypatch):
    """Allow-path: a source connection in the SAME project executes normally."""
    import src.api.routed_execution as qr_routed_execution

    from src.api import routes as routes_mod
    from src.api.routes import execute_routed_query as _execute

    model_project = uuid.uuid4()
    source = DataSource(id=uuid.uuid4(), model_id="model-1", project_connection_id=uuid.uuid4())
    conn = ProjectConnection(project_id=model_project)
    db = _MappedDB({ProjectConnection: conn})

    async def _fake_resolve_source(model_id, _db, *, bound=None, security_column_owners=(), decision=None):
        assert await routes_mod._collect_touched_source_ids(bound, _db, decision=decision) == {source.id}
        return source

    monkeypatch.setattr(qr_routed_execution, "_resolve_query_source", _fake_resolve_source)
    exec_spy = AsyncMock(return_value=([{"x": 1}], 1, ["x"]))
    monkeypatch.setattr('src.execution.dispatcher.execute_on_connection', exec_spy)

    decision = RouteDecision(
        route_type="source",
        rewritten_query="SELECT 1",
        reason="source",
        target_dialect="postgres",
    )
    bound = _bound(project_id=model_project)
    bound.source_evidence.rendered_source_tables = {
        uuid.uuid4(): types.SimpleNamespace(source_id=source.id)
    }
    bound.source_evidence.rendered_sql = decision.rewritten_query
    bound.source_evidence.rendered_dialect = decision.target_dialect
    bound.source_evidence.rendered_security_stage = "pre_injection"
    rows, _bytes, cols, endpoint = await _execute(
        bound, decision, db
    )
    exec_spy.assert_called_once()
    assert rows == [{"x": 1}]
    assert cols == ["x"]
    assert endpoint is source


async def test_cross_project_connection_maps_to_422_at_handler(monkeypatch):
    """Bug-5325: when execute_routed_query raises CrossProjectConnectionError
    (the guard fired before any SQL ran), execute_with_observation must surface
    it as a clean 422 — NOT fall through to the generic 502 execution path."""
    import src.api.routed_execution as qr_routed_execution

    from fastapi import HTTPException
    from src.api import routes as routes_mod
    from src.api.routes import execute_with_observation

    # Neutralise the guardrails that run before execution so the test isolates
    # the error-mapping behaviour of the execution try/except.
    monkeypatch.setattr('src.api.query_failure_log._log_query_failure', AsyncMock(return_value=None))
    monkeypatch.setattr(
        qr_routed_execution,
        "execute_routed_query",
        AsyncMock(side_effect=CrossProjectConnectionError()),
    )

    decision = RouteDecision(
        route_type="source",
        rewritten_query="SELECT 1",
        reason="source",
    )

    with pytest.raises(HTTPException) as exc:
        await execute_with_observation(
            bound=_bound(),
            decision=decision,
            db=_MappedDB({}),
            user_identity="user@example.com",
            tenant_id="tenant-1",
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == CONNECTION_NOT_IN_PROJECT


_NO_SOURCE = {
    "error_code": "NO_SOURCE_RESOLVABLE",
    "detail": "No data source configured for model model-1.",
}


def _neutral_guardrails(monkeypatch, routes_mod, log_mock):
    monkeypatch.setattr('src.api.query_failure_log._log_query_failure', log_mock)


async def test_typed_source_resolution_refusal_keeps_its_status(monkeypatch):
    """A model with no usable source is a typed 400, not a retryable 502.

    Choosing the connection can refuse with ``NO_SOURCE_RESOLVABLE`` or
    ``CROSS_SOURCE_UNSUPPORTED``. The refusal reaches the caller with its own
    status and body, and the one failure row names it. Tier: T2.
    """
    import src.api.routed_execution as qr_routed_execution

    from fastapi import HTTPException
    from src.api import routes as routes_mod
    from src.api.routes import execute_with_observation

    log_mock = AsyncMock(return_value=None)
    _neutral_guardrails(monkeypatch, routes_mod, log_mock)
    monkeypatch.setattr(
        qr_routed_execution,
        "execute_routed_query",
        AsyncMock(side_effect=HTTPException(status_code=400, detail=_NO_SOURCE)),
    )

    with pytest.raises(HTTPException) as exc:
        await execute_with_observation(
            bound=_bound(),
            decision=RouteDecision(
                route_type="source", rewritten_query="SELECT 1", reason="source",
            ),
            db=_MappedDB({}),
            user_identity="user@example.com",
            tenant_id="tenant-1",
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == _NO_SOURCE
    # Review follow-up: whoever logs marks — the failure row written by
    # execute_with_observation carries the marker so no outer conditional
    # logger can write a second one.
    assert exc.value._tessallite_failure_logged is True
    assert log_mock.await_count == 1
    error_type, error_detail = log_mock.await_args.args[6:8]
    assert error_type == "no_source_resolvable"
    assert error_detail == _NO_SOURCE["detail"]


async def test_typed_refusal_on_the_source_fallback_keeps_its_status(monkeypatch):
    """The source fallback after a refreshed cache table keeps a typed 400 too."""
    import src.rewrite.query_rewriter as qr_query_rewriter
    import src.api.routed_execution as qr_routed_execution

    from fastapi import HTTPException
    from src.api import routes as routes_mod
    from src.api.routes import execute_with_observation
    from src.routing.artifact_generation_guard import ArtifactGenerationChangedError

    log_mock = AsyncMock(return_value=None)
    _neutral_guardrails(monkeypatch, routes_mod, log_mock)
    cross_source = {
        "error_code": "CROSS_SOURCE_UNSUPPORTED",
        "detail": "Cross-source queries are not supported.",
        "sources": ["a", "b"],
    }
    monkeypatch.setattr(
        qr_routed_execution,
        "execute_routed_query",
        AsyncMock(side_effect=[
            ArtifactGenerationChangedError("refreshed underneath the scan"),
            HTTPException(status_code=400, detail=cross_source),
        ]),
    )
    monkeypatch.setattr(
        qr_query_rewriter, "rewrite_for_source", AsyncMock(return_value="SELECT 1"),
    )

    @asynccontextmanager
    async def savepoint():
        yield

    db = _MappedDB({})
    db.begin_nested = savepoint
    db.execute = AsyncMock(return_value=types.SimpleNamespace(one_or_none=lambda: None))

    with pytest.raises(HTTPException) as exc:
        await execute_with_observation(
            bound=_bound(),
            decision=RouteDecision(
                route_type="aggregate",
                rewritten_query="SELECT 1 FROM agg",
                reason="aggregate",
                aggregate_id=uuid.uuid4(),
            ),
            db=db,
            user_identity="user@example.com",
            tenant_id="tenant-1",
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == cross_source
    assert exc.value._tessallite_failure_logged is True
    assert log_mock.await_count == 1
    assert log_mock.await_args.args[6] == "cross_source_unsupported"


async def test_redshift_average_rollup_overflow_recovers_from_governed_source(monkeypatch):
    """Bug-13408, Bug-13423: a wide stored SUM must not fail a source-safe AVG.

    Bug-17260, Bug-17230: the source decision records the overflow's declared code and
    keeps the matcher's facts, so the counted miss names its cause.
    """
    import src.rewrite.query_rewriter as qr_query_rewriter
    import src.api.query_success_log as qr_query_success_log
    import src.api.routed_execution as qr_routed_execution

    from shared.miss_reason_taxonomy import INELIGIBLE, classify_reason
    from src.api import routes
    from src.security import CompiledPredicate

    overflow = Exception("numeric value out of range")
    overflow.sqlstate = "22003"
    execution = AsyncMock(side_effect=[
        overflow,
        ([{"average": "1.00"}], 0, ["average"], types.SimpleNamespace()),
    ])
    monkeypatch.setattr(qr_routed_execution, "execute_routed_query", execution)
    monkeypatch.setattr(qr_query_rewriter, "rewrite_for_source", AsyncMock(return_value="SELECT AVG(amount) FROM orders"))
    recorded = AsyncMock()
    monkeypatch.setattr(qr_query_success_log, "record_query_success", recorded)
    monkeypatch.setattr('src.api.query_failure_log._log_query_failure', AsyncMock())
    db = AsyncMock()
    bound = _bound()
    bound.source_evidence.rendered_sql = "SELECT AVG(amount) FROM orders"
    bound.source_evidence.rendered_security_stage = "pre_injection"
    security = CompiledPredicate(
        sql_expression="\"region\" = 'EU'",
        active_rule_ids=("region-policy",),
        security_dimension_columns=("region",),
        applied_rules=({"id": "region-policy", "name": "test"},),
    )

    rows, _, _, _, _, decision = await routes.execute_with_observation(
        bound=bound,
        decision=RouteDecision(
            route_type="aggregate", rewritten_query="SELECT stored_avg FROM agg",
            reason="aggregate", aggregate_id="agg-1",
            target_dialect="redshift", source_dialect="redshift",
            security_compiled=security, required_grain=["region"], requires_exact_grain=False,
        ),
        db=db, user_identity="user@example.com", tenant_id="tenant-1",
    )
    assert rows == [{"average": "1.00"}]
    assert decision.route_type == "source"
    assert "overflow" in decision.reason
    assert "region" in decision.rewritten_query
    assert "WHERE" in decision.rewritten_query
    assert execution.await_count == 2
    db.begin_nested.assert_not_called()
    counted = recorded.await_args.kwargs
    assert counted["decision"] is decision and counted["log_miss"] is True
    assert decision.aggregate_skipped_reasons == ["target_arithmetic_overflow"]
    assert routes.counted_miss_reason(decision) == "aggregate_skip:target_arithmetic_overflow"
    assert classify_reason(routes.counted_miss_reason(decision)) == INELIGIBLE
    assert (decision.required_grain, decision.requires_exact_grain) == (["region"], False)
    assert decision.filter_columns_missing == []



@pytest.mark.parametrize("route", ["source", "aggregate_fallback"])
@pytest.mark.parametrize(
    ("connection_type", "connector"),
    [("postgresql", "postgresql"), ("jdbc", "hadoop_spark")],
)
async def test_execution_evidence_names_the_connector_the_source_ran_on(
    monkeypatch, route, connection_type, connector,
):
    """Bug-14599, Bug-19245: a source row whose stored type lags its connection.

    The receipt and the cacheable origin evidence report the connector of the
    connection the execution used, on the ordinary source route and on the
    source fallback, and the stored source row is left unchanged.
    """
    import shared.db.runtime as db_runtime
    import src.api.query_success_log as qr_query_success_log
    import src.api.routed_execution as qr_routed_execution
    import src.rewrite.query_rewriter as qr_query_rewriter
    from src.api import routes
    from src.api.cached_result_origin import _build_receipt_origin_evidence

    project_id = uuid.uuid4()
    source = DataSource(
        id=uuid.uuid4(), model_id=uuid.uuid4(), project_connection_id=uuid.uuid4(),
        source_type="bigquery",
    )
    conn = ProjectConnection(
        id=source.project_connection_id, project_id=project_id, connection_type=connection_type,
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=conn)
    db.scalar = scoped_scalar(db)
    monkeypatch.setattr(qr_routed_execution, "_resolve_query_source", AsyncMock(return_value=source))
    monkeypatch.setattr(
        "src.execution.dispatcher.execute_on_connection",
        AsyncMock(return_value=([{"x": 1}], 1, ["x"])),
    )
    real_execute = qr_routed_execution.execute_routed_query
    overflow = Exception("numeric value out of range")
    overflow.sqlstate = "22003"

    async def execute(bound, decision, db):
        if decision.route_type == "aggregate":
            raise overflow
        return await real_execute(bound, decision, db)

    monkeypatch.setattr(qr_routed_execution, "execute_routed_query", execute)
    monkeypatch.setattr(qr_query_rewriter, "rewrite_for_source", AsyncMock(return_value="SELECT x FROM t"))
    monkeypatch.setattr("src.api.query_failure_log._log_query_failure", AsyncMock())
    monkeypatch.setattr(qr_query_success_log, "_record_success_telemetry", AsyncMock())
    drafts = []

    async def write_receipt(*, draft):
        drafts.append(draft)

    monkeypatch.setattr(db_runtime, "write_execution_receipt", write_receipt)
    bound = _FakeBound(
        logical_query=types.SimpleNamespace(model_id="m", raw_query="SELECT x", protocol="rest"),
        model=types.SimpleNamespace(id=uuid.uuid4(), slug="test", project_id=project_id),
    )
    decision = (
        RouteDecision(route_type="source", rewritten_query="SELECT x FROM t", reason="source")
        if route == "source" else RouteDecision(
            route_type="aggregate", rewritten_query="SELECT x FROM agg", reason="aggregate",
            aggregate_id=str(uuid.uuid4()), target_dialect="redshift", source_dialect="redshift",
        )
    )

    _rows, _bytes, _columns, chosen, _elapsed, executed = await routes.execute_with_observation(
        bound=bound, decision=decision, db=db,
        user_identity="user@example.com", tenant_id="tenant-1",
    )

    assert chosen is source and executed.route_type == "source"
    observation = {
        "kind": connector, "project_connection_id": str(source.project_connection_id),
    }
    assert len(drafts) == 1
    assert drafts[0].payload["observation"]["source"] == {"id": str(source.id), **observation}
    origin = _build_receipt_origin_evidence(
        receipt_id=uuid.uuid4(), route_type=executed.route_type, aggregate_id=None,
        pocket_id=None, chosen_source=chosen, freshness=None, step_id=uuid.uuid4(),
        executed_source_kind=executed.executed_source_kind,
    )
    assert origin["source_observations"] == [{"source_id": str(source.id), **observation}]
    assert source.source_type == "bigquery"


async def test_source_checkout_exhaustion_keeps_its_own_outcome(monkeypatch):
    import src.api.routed_execution as qr_routed_execution

    from fastapi import HTTPException
    from shared.source_pool import SourcePoolExhaustedError
    from src.api import routes

    log = AsyncMock()
    _neutral_guardrails(monkeypatch, routes, log)
    monkeypatch.setattr(
        qr_routed_execution, "execute_routed_query",
        AsyncMock(side_effect=SourcePoolExhaustedError("checkout time expired")),
    )

    with pytest.raises(HTTPException) as refused:
        await routes.execute_with_observation(
            bound=_bound(),
            decision=RouteDecision(route_type="source", rewritten_query="SELECT 1", reason="source"),
            db=_MappedDB({}), user_identity="user@example.com", tenant_id="tenant-1",
        )

    assert refused.value.status_code == 503
    assert refused.value.detail["error_type"] == "source_pool_exhausted"
    assert refused.value.detail["sqlstate"] == "53300"
    assert log.await_args.args[6] == "source_pool_exhausted"
