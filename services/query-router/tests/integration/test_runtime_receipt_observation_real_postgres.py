"""Real PostgreSQL proof for the query-router observation receipt boundary.

The runtime writer and permission checks live in the shared runtime test home.
This route-level proof belongs to query-router because it imports and invokes
the production observation boundary from the query-router service.
"""
from __future__ import annotations

import os
import socket
import types
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.db.models import KPILatest
from shared.db.runtime import read_execution_receipt, write_execution_receipt
from shared.security.predicate_compiler import CompiledPredicate

from src.api import routes
from src.ir.logical_query import BoundQuery, LogicalQuery, RouteDecision
from src.receipts import build_execution_receipt_draft
from test_binder_hidden_select import _bind_hidden_hierarchy, hidden_hierarchy_db  # noqa: F401  (fixture)

import shared.audit.logger as qr_logger
import shared.db.runtime as qr_runtime
import shared.metrics as qr_metrics
import src.api.routed_execution as qr_routed_execution
import src.logging.query_logger as qr_query_logger


_DB_URL = os.environ.get("TESSALLITE_RUNTIME_RECEIPT_TEST_DB_URL", "").strip()
_SOCKET_CONNECT = socket.socket.connect
_SOCKET_CONNECT_EX = socket.socket.connect_ex

pytestmark = pytest.mark.skipif(
    not _DB_URL,
    reason=(
        "set TESSALLITE_RUNTIME_RECEIPT_TEST_DB_URL to a disposable runtime "
        "PostgreSQL database migrated with MIGRATE_MODE=runtime"
    ),
)


async def _hierarchy_receipt_bound(db, sink, persona=None):
    from src.api.routes import _augment_execute_with_caption_columns

    level = db.snapshot["hierarchies"][0]["levels"][1]
    level["attributes"] = [{
        "attribute_id": db.snapshot["columns"][3]["id"],
        "attribute_source": "physical_column", "role": "display",
    }]
    if sink in {"filter", "where"}:
        # The existing hidden-level explicit-SELECT fallback does not advertise
        # hidden keys for predicates. Use the ordinary visible filter surface;
        # hidden explicit projection/caption cases remain separately exercised.
        db.snapshot["columns"][1]["is_hidden"] = False
    queries = {
        "projection": ('SELECT "ProductDomain.Root", "ProductDomain.Product", '
                       'SUM(sparse_amount) FROM hidden_hierarchy '
                       'GROUP BY "ProductDomain.Root", "ProductDomain.Product"'),
        "filter": ('SELECT SUM(sparse_amount) FROM hidden_hierarchy '
                   'WHERE "ProductDomain.Product" = \'P1\''),
        "where": ('SELECT SUM(sparse_amount) FROM hidden_hierarchy '
                  'WHERE LENGTH("ProductDomain.Product") > 0'),
        "caption": ('SELECT "ProductDomain.Product", SUM(sparse_amount) '
                    'FROM hidden_hierarchy GROUP BY "ProductDomain.Product"'),
    }
    bound = await _bind_hidden_hierarchy(db, queries[sink], persona)
    if sink == "caption":
        assert await _augment_execute_with_caption_columns(
            bound, db, ["ProductDomain.Product"],
        ) == ["ProductDomain.Product__caption"]
    return bound


def _hierarchy_receipt_draft(bound, persona=None):
    return build_execution_receipt_draft(
        bound=bound, decision=RouteDecision(route_type="source", rewritten_query="", reason=""),
        tenant_id="receipt-fixture", user_identity="reader@fixture.invalid",
        elapsed_ms=1, rows_returned=3, bytes_processed=0,
        columns=[d.name for d in bound.resolved_dimensions], persona=persona,
    )


@pytest.mark.real_snapshot_resolver
@pytest.mark.real_population_resolvers
@pytest.mark.parametrize("sink", ["projection", "filter", "where", "caption"])
async def test_bound_hierarchy_receipt_persists_real_postgres(
    hidden_hierarchy_db, sink, monkeypatch,
):
    """Bug-11006: the internal log record of a bound hierarchy query is stored
    as built. There is no read route for receipts (Bug-11321), so the stored
    row is read straight from the log table.

    Tier: T3. Metadata I/O is isolated; persistence and binding are not mocked.
    """
    db = hidden_hierarchy_db
    persona = db.persona("hierarchy")
    bound = await _hierarchy_receipt_bound(db, sink, persona)
    draft = _hierarchy_receipt_draft(bound, persona)
    expected = draft.validate()
    # The reused metadata-only fixture forbids sockets. This integration home
    # intentionally connects to its explicitly configured disposable PostgreSQL.
    with monkeypatch.context() as connected:
        connected.setattr(socket.socket, "connect", _SOCKET_CONNECT)
        connected.setattr(socket.socket, "connect_ex", _SOCKET_CONNECT_EX)
        engine = create_async_engine(_DB_URL, pool_pre_ping=True)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            written = await write_execution_receipt(draft=draft, session_factory=factory)
            stored = await read_execution_receipt(
                written.receipt_id, tenant_id=draft.tenant_id,
                project_id=draft.project_id, model_id=draft.model_id,
                session_factory=factory,
            )
            assert stored is not None
            assert stored.payload == expected
            assert stored.persona_id == persona.id
            assert stored.payload["binding"]["deployed_version_id"] == str(db.model.deployed_version_id)
        finally:
            await engine.dispose()


@pytest.mark.asyncio
async def test_query_router_observation_commits_real_receipt_before_success():
    """Drive the existing observation boundary with the real receipt writer.

    Source execution and the model-database telemetry seams are isolated so
    this proof can use the disposable runtime PostgreSQL role without running
    a second query engine.  The receipt write itself is production code and is
    read back through a fresh runtime session before the route result is
    accepted as observed.
    """
    engine = create_async_engine(_DB_URL, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = "runtime-route-test"
    project_id = uuid.uuid4()
    model_id = uuid.uuid4()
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
        display_name="Runtime receipt route model",
        project=types.SimpleNamespace(display_name="Runtime receipt route project"),
        deployed_version_id=uuid.uuid4(),
    )
    logical = LogicalQuery(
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
        query_fingerprint="runtime-route-receipt",
    )
    bound = BoundQuery(
        logical_query=logical,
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
        reason="runtime receipt route proof",
        log_miss=False,
    )
    source = types.SimpleNamespace(
        id=uuid.uuid4(),
        source_type="postgres",
        project_connection_id=uuid.uuid4(),
    )

    async def _write_with_real_runtime(*, draft):
        return await write_execution_receipt(
            draft=draft,
            session_factory=factory,
        )

    try:
        with (
            patch.object(qr_routed_execution, "execute_routed_query", new=AsyncMock(
                return_value=([{"revenue": 7}], 12, ["revenue"], source)
            )),
            patch('src.logging.query_logger.log_query', new=AsyncMock()),
            patch.object(qr_query_logger, "log_query_miss", new=AsyncMock()),
            patch.object(qr_logger, "audit", new=AsyncMock()),
            patch.object(qr_runtime, "write_execution_receipt", new=_write_with_real_runtime),
        ):
            rows, bytes_processed, columns, chosen_source, elapsed_ms, observed = (
                await routes.execute_with_observation(
                    bound=bound,
                    decision=decision,
                    db=types.SimpleNamespace(),
                    user_identity="runtime-route@example.invalid",
                    tenant_id=tenant_id,
                    client_kind="jdbc",
                )
            )

        assert rows == [{"revenue": 7}]
        assert bytes_processed == 12
        assert columns == ["revenue"]
        assert chosen_source is source
        assert elapsed_ms >= 0
        assert observed.receipt_id is not None
        assert observed.step_id is not None
        receipt = await read_execution_receipt(
            uuid.UUID(observed.receipt_id),
            tenant_id=tenant_id,
            project_id=project_id,
            model_id=model_id,
            session_factory=factory,
        )
        assert receipt is not None
        assert receipt.payload["observation"]["source"]["id"] == str(source.id)
        assert (
            receipt.payload["observation"]["step"]["step_id"]
            == observed.step_id
        )
        assert receipt.payload["observation"]["rows_returned"] == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_ordinary_empty_rls_answer_commits_receipt_before_success():
    """An ordinary governed measure answer may be empty, but is still durable.

    The source execution seam returns no rows for the active compiled policy;
    the production observation boundary, receipt writer, and fresh-session
    readback remain real.  This complements the real PostgreSQL RLS execution
    coverage in ``test_bug_9837_subtotal_rls_owner_db.py`` without introducing
    a KPI-specific receipt path.
    """
    engine = create_async_engine(_DB_URL, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant_id = "runtime-ordinary-rls-test"
    project_id = uuid.uuid4()
    model_id = uuid.uuid4()
    rule_id = str(uuid.uuid4())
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
        display_name="Runtime ordinary RLS model",
        project=types.SimpleNamespace(display_name="Runtime ordinary RLS project"),
        deployed_version_id=uuid.uuid4(),
    )
    logical = LogicalQuery(
        model_id=str(model_id),
        protocol="jdbc",
        raw_query="SELECT SUM(revenue) FROM sales",
        requested_measures=["revenue"],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="runtime-ordinary-empty-rls",
    )
    bound = BoundQuery(
        logical_query=logical,
        model=model,
        resolved_measures=[measure],
        resolved_dimensions=[],
        resolved_filters=[],
        resolved_dimensions_by_name={},
        resolved_filter_dimensions_by_name={},
    )
    compiled = CompiledPredicate(
        sql_expression='"region" = \'__no_visible_region__\'',
        active_rule_ids=(rule_id,),
        security_dimension_columns=("region",),
    )
    decision = RouteDecision(
        route_type="source",
        rewritten_query=(
            'SELECT SUM(revenue) FROM sales '
            'WHERE "region" = \'__no_visible_region__\''
        ),
        reason="ordinary RLS source execution",
        security_rules_applied=[{"rule_id": rule_id}],
        security_compiled=compiled,
        log_miss=False,
    )
    source = types.SimpleNamespace(
        id=uuid.uuid4(),
        source_type="postgres",
        project_connection_id=uuid.uuid4(),
    )

    async def _write_with_real_runtime(*, draft):
        return await write_execution_receipt(
            draft=draft,
            session_factory=factory,
        )

    async def _governed_empty_source(_bound, routed_decision, _db):
        assert routed_decision.security_compiled is compiled
        assert rule_id in routed_decision.security_compiled.active_rule_ids
        return [], 0, ["revenue"], source

    try:
        with (
            patch.object(qr_routed_execution, "execute_routed_query", new=_governed_empty_source),
            patch('src.logging.query_logger.log_query', new=AsyncMock()),
            patch.object(qr_query_logger, "log_query_miss", new=AsyncMock()),
            patch.object(qr_logger, "audit", new=AsyncMock()),
            patch.object(qr_runtime, "write_execution_receipt", new=_write_with_real_runtime),
        ):
            rows, bytes_processed, columns, chosen_source, _elapsed_ms, observed = (
                await routes.execute_with_observation(
                    bound=bound,
                    decision=decision,
                    db=types.SimpleNamespace(),
                    user_identity="runtime-ordinary-rls@example.invalid",
                    tenant_id=tenant_id,
                    client_kind="jdbc",
                )
            )

        assert rows == []
        assert bytes_processed == 0
        assert columns == ["revenue"]
        assert chosen_source is source
        assert observed.receipt_id is not None
        receipt = await read_execution_receipt(
            uuid.UUID(observed.receipt_id),
            tenant_id=tenant_id,
            project_id=project_id,
            model_id=model_id,
            session_factory=factory,
        )
        assert receipt is not None
        assert receipt.payload["route"]["type"] == "source"
        assert receipt.payload["security"]["rule_ids"] == [rule_id]
        assert receipt.payload["security"]["policy_hash"]
        assert receipt.payload["observation"]["rows_returned"] == 0
        assert receipt.payload["observation"]["step"]["status"] == "succeeded"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_kpi_handler_returns_success_with_real_empty_rls_receipt(monkeypatch):
    """The real KPI caller must return a receipt before acknowledging rows.

    KPI metadata is a virtual-table result, so the catalog/source leaves are
    test doubles; the production handler, observation writer, PostgreSQL
    receipt store, and fresh-session readback are real.  No principal means
    the ordinary no-RLS path, which must remain a valid successful answer.
    """
    import httpx
    from src.semantic.snapshot_resolver import SnapshotAuthority

    class _Result:
        def __init__(self, *, scalar=None, rows=()):
            self._scalar = scalar
            self._rows = list(rows)

        def scalar_one_or_none(self):
            return self._scalar

        def all(self):
            return list(self._rows)

    class _Db:
        def __init__(self, results):
            self._results = list(results)
            self._index = 0

        async def execute(self, *_args, **_kwargs):
            result = self._results[self._index]
            self._index += 1
            return result

    class _Counter:
        def labels(self, *_args, **_kwargs):
            return self

        def inc(self, *_args, **_kwargs):
            return None

        def observe(self, *_args, **_kwargs):
            return None

    engine = create_async_engine(_DB_URL, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    model_id = uuid.uuid4()
    project_id = uuid.uuid4()
    version_id = uuid.uuid4()
    kpi_id = uuid.uuid4()
    client_type = httpx.AsyncClient
    inventory = httpx.MockTransport(lambda request: httpx.Response(
        200, json=[{"id": str(kpi_id), "evaluation_valid_after": None}],
    ))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(transport=inventory, **kwargs))
    tenant_id = "runtime-kpi-test"
    model = types.SimpleNamespace(
        id=model_id,
        project_id=project_id,
        display_name="Runtime KPI model",
        project=types.SimpleNamespace(display_name="Runtime KPI project"),
        deployed_version_id=version_id,
        deploy_epoch=4,
        data_epoch=0,
    )
    evaluated_at = datetime.now(timezone.utc)
    kpi_latest = KPILatest(
        model_id=model_id,
        kpi_id=kpi_id,
        kpi_name="Revenue KPI",
        value=125.0,
        target=100.0,
        status=1,
        status_label="Good",
        trend_pct=0.25,
        # What the evaluator stored. The reply is formatted again from the
        # deployed definition (Bug-8369), which declares no format here.
        formatted_value="125",
        evaluated_at=evaluated_at,
        evaluated_for_version_id=version_id,
        evaluated_for_epoch=model.deploy_epoch,
        evaluated_for_data_epoch=model.data_epoch,
        evaluation_failed=False,
        eval_generation=1,
        eval_started_at=evaluated_at,
    )
    kpi_definition = types.SimpleNamespace(
        id=kpi_id,
        expression=None,
        target_expression=None,
        target_measure_id=None,
    )
    shape = types.SimpleNamespace(
        measures=[],
        kpi_rows=[
            {
                "id": str(kpi_id),
                "name": "Revenue KPI",
                "expression": None,
                "target_expression": None,
                "target_measure_id": None,
                "parent_kpi_id": None,
                "value_measure_id": None,
                "goal_measure_id": None,
            }
        ],
        uda_column_ref_rows=[],
        columns_by_id={},
    )
    logical = LogicalQuery(
        model_id=str(model_id),
        protocol="jdbc",
        raw_query='SELECT * FROM "Runtime$KPIs"',
        requested_measures=[],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="runtime-kpi-receipt",
        from_tables=["Runtime$KPIs"],
    )
    db = _Db(
        [
            _Result(scalar=model),
            _Result(rows=[(kpi_latest, kpi_definition)]),
        ]
    )

    async def _authority(_model, _db):
        return SnapshotAuthority.DEPLOYED, shape

    async def _write_with_real_runtime(*, draft, **_kwargs):
        return await write_execution_receipt(
            draft=draft,
            session_factory=factory,
        )

    try:
        with (
            patch('src.semantic.snapshot_resolver.resolve_snapshot_authority', new=_authority),
            patch.object(qr_runtime, "write_execution_receipt", new=_write_with_real_runtime),
            patch('src.logging.query_logger.log_query', new=AsyncMock()),
            patch.object(qr_logger, "audit", new=AsyncMock()),
            patch.object(qr_query_logger, "log_query_miss", new=AsyncMock()),
            patch.object(qr_metrics, "QUERY_ROUTED_COUNT", new=_Counter()),
            patch.object(qr_metrics, "MODEL_QUERY_COUNT", new=_Counter()),
            patch('shared.metrics.MODEL_QUERY_DURATION', new=_Counter()),
            patch.object(qr_metrics, "MODEL_BYTES_PROCESSED", new=_Counter()),
            patch.object(qr_metrics, "MODEL_ROWS_RETURNED", new=_Counter()),
        ):
            response = await routes._handle_kpi_table_query(
                db,
                str(model_id),
                logical,
                persona=None,
                principal=None,
                user_identity="runtime-kpi@example.invalid",
                tenant_id=tenant_id,
                client_kind="jdbc",
            )

        assert response.rows == [
            {
                "kpi_name": "Revenue KPI",
                "value": 125.0,
                "target": 100.0,
                "status": 1,
                "status_label": "Good",
                "trend_pct": 0.25,
                "formatted_value": "125.00",
                "evaluated_at": evaluated_at.isoformat(),
            }
        ]
        assert response.receipt_id is not None
        receipt = await read_execution_receipt(
            uuid.UUID(response.receipt_id),
            tenant_id=tenant_id,
            project_id=project_id,
            model_id=model_id,
            session_factory=factory,
        )
        assert receipt is not None
        assert receipt.payload["route"]["type"] == "kpi_metadata"
        assert receipt.payload["security"]["rule_ids"] == []
        assert receipt.payload["security"]["policy_hash"] is None
        assert receipt.payload["observation"]["step"]["status"] == "succeeded"
        assert receipt.payload["observation"]["source"] is None
    finally:
        await engine.dispose()
