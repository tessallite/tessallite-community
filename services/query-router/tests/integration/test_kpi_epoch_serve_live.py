"""Bug-7982 completion round (test gap): exercise the REAL ``$KPIs`` serve
handler against a real Postgres row, not a hand-copied predicate.

``test_versioning_consistency_db.py`` (model-service) and
``test_kpi_table_query.py`` (query-router) both cover the residual-2
``evaluated_for_epoch == Model.deploy_epoch`` serve gate, but neither goes
through the ACTUAL production code path end to end against a real database:

- The model-service test hand-copies the predicate into a local ``_serve``
  helper — a future refactor of the real predicate in ``routes.py`` could
  silently drift from what that test asserts and it would never notice.
- The query-router unit tests (``TestKpiTableQueryGateAndObserve`` etc.) call
  the real ``_handle_kpi_table_query`` handler, but with ``db.execute`` fully
  mocked (``_StatefulDB``) — the WHERE clause text is never actually executed
  against a database, so a typo or logic error in the predicate itself would
  not be caught.

This test calls the REAL ``_handle_kpi_table_query`` handler with a REAL
``AsyncSession`` against an isolated Postgres schema, so the exact SQL
predicate that ships in ``routes.py`` is what runs.

Requires ``TESSALLITE_VERSIONING_DB_URL`` (or the importer-harness URL) to
point at a reachable Postgres — skipped otherwise, same convention as the
model-service versioning-consistency live-DB suite.

Run:
    cd tessallite/services/query-router
    TESSALLITE_VERSIONING_DB_URL=postgresql+asyncpg://user:pw@localhost:5432/db \
      pytest tests/integration/test_kpi_epoch_serve_live.py -v
"""
from __future__ import annotations

import json
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
from typing import AsyncIterator
from unittest.mock import patch

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.ir.logical_query import LogicalQuery

# Bug-9901: this suite exercises the REAL production snapshot resolver (the
# module docstring's whole point -- "the exact SQL predicate that ships in
# routes.py is what runs"). The package's own conftest.py autouse fixture
# patches ``resolve_deployed_shape`` to always return an empty shape as a
# convenience default for every OTHER test here; opting out with
# ``real_snapshot_resolver`` is the documented escape hatch (see
# conftest.py's own comment on that marker) and is required for
# ``_seed_model_kpi_and_latest``'s real ``ModelVersion``/``kpis`` snapshot to
# actually reach ``_handle_kpi_table_query``'s row-authorisation check.

pytestmark = [pytest.mark.integration, pytest.mark.real_snapshot_resolver]

_DB_URL = os.environ.get("TESSALLITE_VERSIONING_DB_URL") or os.environ.get(
    "TESSALLITE_IMPORTER_REHYDRATION_DB_URL"
)
_RUNTIME_DB_URL = os.environ.get("TESSALLITE_RUNTIME_RECEIPT_TEST_DB_URL") or _DB_URL


def _mk_engine(schema: str):
    engine = create_async_engine(_DB_URL, future=True)

    @event.listens_for(engine.sync_engine, "connect")
    def _set_search_path(dbapi_connection, _record):  # noqa: ANN001
        cur = dbapi_connection.cursor()
        cur.execute(f'SET search_path TO "{schema}"')
        cur.close()

    return engine


@asynccontextmanager
async def _isolated_schema(pool) -> AsyncIterator[tuple[async_sessionmaker, str]]:
    """Isolated Postgres schema seeded with the tenant metadata tables.

    The opt-in pool owns its schema and resets all rows and sequences between
    borrowers; connections and commits remain independent and real.
    """

    async with pool.schema(_DB_URL) as schema:
        engine = _mk_engine(schema)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            yield factory, schema
        finally:
            await engine.dispose()


@asynccontextmanager
async def _runtime_receipt_store() -> AsyncIterator[None]:
    """Provide the real receipt writer with an isolated runtime store.

    The KPI handler calls ``record_query_success`` and therefore must exercise
    the production receipt writer.  CI supplies a disposable metadata database
    rather than a separately migrated runtime database, so this fixture creates
    the existing receipt table only when it is absent and patches the
    normal runtime factory to the fixture's real async session factory.  It does
    not replace the writer or its validation/commit path.
    """
    if not _RUNTIME_DB_URL:  # pragma: no cover - guarded by the test skip marker
        yield
        return

    from shared.db.runtime import ExecutionReceipt, RuntimeBase

    engine = create_async_engine(_RUNTIME_DB_URL, future=True)
    created_schema = False
    created_table = False
    try:
        async with engine.begin() as conn:
            schema = await conn.execute(
                text("SELECT to_regnamespace('receipts')")
            )
            if schema.scalar_one_or_none() is None:
                await conn.execute(text("CREATE SCHEMA receipts"))
                created_schema = True
            relation = await conn.execute(
                text("SELECT to_regclass('receipts.execution_receipts')")
            )
            if relation.scalar_one_or_none() is None:
                # Bug-11136: this fixture owns receipts, not workarea tables.
                await conn.run_sync(
                    RuntimeBase.metadata.create_all,
                    tables=[ExecutionReceipt.__table__],
                )
                created_table = True

        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def _fixture_factory():
            return factory

        with patch("shared.db.runtime.get_runtime_session_factory", _fixture_factory):
            yield
    finally:
        if created_table or created_schema:
            async with engine.begin() as conn:
                if created_table:
                    await conn.execute(
                        text("DROP TABLE IF EXISTS receipts.execution_receipts")
                    )
                if created_schema:
                    await conn.execute(text("DROP SCHEMA IF EXISTS receipts"))
        await engine.dispose()


def _make_logical_query(model_id: str) -> LogicalQuery:
    return LogicalQuery(
        model_id=model_id,
        protocol="jdbc",
        raw_query='SELECT * FROM "modelx$KPIs"',
        requested_measures=[],
        requested_dimensions=[],
        filters=[],
        grain=[],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="kpi_epoch_live_fp",
        from_tables=["modelx$KPIs"],
    )


def _patch_observation(monkeypatch):
    """Stub the leaf writers/metrics so record_query_success runs without
    needing the full QueryLog/audit/Prometheus wiring — mirrors
    ``test_kpi_table_query.py``'s ``_patch_observation``. The DB READ predicate
    under test (the actual point of this file) still runs for real."""
    import shared.audit.logger as qr_logger
    import shared.metrics as metrics
    import src.logging.query_logger as qr_query_logger

    async def fake_log_query(**kwargs):
        return None

    async def fake_log_query_miss(*a, **kw):
        return None

    async def fake_audit(*a, **kw):
        return None

    monkeypatch.setattr('src.logging.query_logger.log_query', fake_log_query)
    monkeypatch.setattr(qr_query_logger, "log_query_miss", fake_log_query_miss)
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


async def _seed_model_kpi_and_latest(
    s: AsyncSession, *, deploy_epoch: int, latest_epoch: int, has_version_stamp: bool = True,
    kpi_definition: dict | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Seed a deployed Model + a REAL deployed-snapshot ModelVersion + a
    deployed KPI + one KPILatest row.

    Returns (model_id, kpi_id).

    Bug-9901: the handler under test authorises every served row against the
    DEPLOYED snapshot's ``kpis`` section (Bug-9490) -- ``_deployed_kpis_by_id``
    is built from ``resolve_snapshot_authority(model, db)``, which reads a
    real ``ModelVersion.snapshot_json`` row via
    ``shared.model_snapshot`` / ``src.semantic.snapshot_resolver``. The
    original fixture pointed ``Model.deployed_version_id`` at a
    ``ModelVersion`` row that was NEVER CREATED, and the test suite's own
    ``conftest.py`` autouse fixture patches ``resolve_deployed_shape`` to
    always return an EMPTY shape (its documented convenience default for
    every OTHER test in this package -- see conftest.py's
    ``real_snapshot_resolver`` marker doc). This test never opted out, so
    every served row was withheld regardless of the epoch predicate being
    tested: ``_deployed_kpis_by_id`` stayed empty and
    ``_handle_kpi_table_query`` withheld the KPI unconditionally, which is
    exactly the "always empty, epoch predicate never actually exercised"
    failure this integration test exists to catch. Seed a real
    ``ModelVersion`` with a snapshot that carries the KPI (this test module
    now marks ``real_snapshot_resolver`` to use the real resolver).

    Also acquires the Bug-7982 per-model definition lock before writing the
    snapshot-owned ``model_versions``/``kpis``/``kpi_latest`` rows, mirroring
    every production writer -- the unlocked raw inserts previously tripped
    ``shared/db/model_write_lock_guard.py``'s own correctness guard.
    """
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import KPI, KPILatest, Model, ModelVersion, Project

    project_id = uuid.uuid4()
    model_id = uuid.uuid4()
    kpi_id = uuid.uuid4()
    deployed_v = uuid.uuid4()

    s.add(Project(id=project_id, slug=f"p-{project_id.hex[:8]}", display_name="P"))
    s.add(
        Model(
            id=model_id,
            project_id=project_id,
            slug=f"m-{model_id.hex[:8]}",
            display_name="ModelX",
            seed=uuid.uuid4().hex,
            deployed_version_id=deployed_v,
            deploy_epoch=deploy_epoch,
        )
    )
    await s.flush()

    # Bug-7982: every writer of a snapshot-owned table holds the per-model
    # definition lock for the duration of the write, same as the real deploy
    # pipeline (model-service) does.
    await acquire_model_definition_lock(s, model_id)

    s.add(
        ModelVersion(
            id=deployed_v,
            model_id=model_id,
            version_number=1,
            # Minimal but genuine deployed shape: a non-empty ``hierarchies``
            # family satisfies ``_snapshot_has_shape`` (measures/dimensions/
            # columns/hierarchies), and the ``kpis`` entry is what
            # ``_build_shape`` turns into ``kpi_rows`` -- the row
            # ``_handle_kpi_table_query`` looks up by id to authorise the
            # served KPI (Bug-9490). No persona is bound in this test, so no
            # measure-lineage fields are needed for the row to be allowed.
            snapshot_json={
                "hierarchies": [{"id": "h-dummy"}],
                "kpis": [{"id": str(kpi_id), "name": "Revenue", **(kpi_definition or {})}],
            },
            created_by="test",
        )
    )
    s.add(KPI(id=kpi_id, model_id=model_id, name="Revenue", is_deployed=True))
    await s.flush()
    s.add(
        KPILatest(
            id=uuid.uuid4(), model_id=model_id, kpi_id=kpi_id,
            kpi_name="Revenue", value=100.0, evaluation_failed=False,
            evaluated_for_version_id=deployed_v if has_version_stamp else None,
            evaluated_for_epoch=latest_epoch,
            evaluated_for_data_epoch=0, eval_started_at=datetime.now(timezone.utc),
        )
    )
    await s.commit()
    return model_id, kpi_id


def _provide_fresh_kpi_value(monkeypatch, kpi_id):
    def owner(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": str(kpi_id), "evaluation_valid_after": None}])
        return httpx.Response(200, json={"results": [{
            "kpi_id": str(kpi_id), "withheld": False, "evaluation_failed": False, "value": 125,
        }]})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: client_type(transport=httpx.MockTransport(owner), **kwargs),
    )


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("has_version_stamp", [True, False])
async def test_real_handler_requires_current_binding(monkeypatch, tenant_schema_pool, has_version_stamp):
    from src.api.routes import _handle_kpi_table_query

    _patch_observation(monkeypatch)

    async with _isolated_schema(tenant_schema_pool) as (factory, _schema):
        async with _runtime_receipt_store():
            async with factory() as s:
                model_id, kpi_id = await _seed_model_kpi_and_latest(
                    s, deploy_epoch=5, latest_epoch=5, has_version_stamp=has_version_stamp,
                )
                _provide_fresh_kpi_value(monkeypatch, kpi_id)

            async with factory() as s:
                resp = await _handle_kpi_table_query(
                    s, str(model_id), _make_logical_query(str(model_id)),
                    persona=None, principal=None,
                    user_identity="u@t.com", tenant_id="acme",
                )

        assert [(row["kpi_name"], row["value"]) for row in resp.rows] == [
            ("Revenue", 100 if has_version_stamp else 125),
        ]


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("change", ["publish", "revert", "refresh", "age", "dependency_republish", "dependency_unpublish"])
async def test_kpi_table_evaluates_when_a_published_value_is_missing_or_stale(
    change, monkeypatch, tenant_schema_pool,
):
    from decimal import Decimal

    from sqlalchemy import select
    from src.api.routes import _handle_kpi_table_query
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import KPI, KPILatest, Model
    from shared.model_refresh_epoch import bump_data_epoch

    _patch_observation(monkeypatch)

    async with _isolated_schema(tenant_schema_pool) as (factory, _schema):
        async with _runtime_receipt_store():
            async with factory() as s:
                model_id, kpi_id = await _seed_model_kpi_and_latest(s, deploy_epoch=5, latest_epoch=5)
                model = await s.get(Model, model_id)
                latest = await s.scalar(select(KPILatest).where(KPILatest.kpi_id == kpi_id))
                if change == "publish":
                    await acquire_model_definition_lock(s, model_id)
                    kpi = await s.get(KPI, kpi_id)
                    kpi.deployed_at = datetime.now(timezone.utc)
                    await s.delete(latest)
                elif change == "revert":
                    model.deploy_epoch += 1
                elif change == "refresh":
                    await bump_data_epoch(s, model_id)
                elif change == "age":
                    latest.eval_started_at -= timedelta(hours=1)
                valid_after = latest.eval_started_at + timedelta(seconds=1) if change == "dependency_republish" else None
                await s.commit()

            async_client = httpx.AsyncClient

            def owner(request: httpx.Request) -> httpx.Response:
                assert request.headers["authorization"] == "Bearer caller"
                if request.method == "GET":
                    inventory = [] if change == "dependency_unpublish" else [{
                        "id": str(kpi_id), "evaluation_valid_after": valid_after.isoformat() if valid_after else None,
                    }]
                    return httpx.Response(200, json=inventory)
                assert change != "dependency_unpublish"
                assert request.url.params["deployed_only"] == "true"
                return httpx.Response(200, json={"results": [{
                    "kpi_id": str(kpi_id), "withheld": False, "value": 9007199254740992,
                    "value_str": "9007199254740993", "formatted_value": "9007199254740993",
                    "evaluation_failed": False,
                }]})

            monkeypatch.setattr(
                httpx, "AsyncClient", lambda **kw: async_client(transport=httpx.MockTransport(owner), **kw),
            )
            async with factory() as s:
                result = await _handle_kpi_table_query(
                    s, str(model_id), _make_logical_query(str(model_id)),
                    persona=None, principal=None,
                    user_identity="u@t.com", tenant_id="acme", bearer="caller",
                )

        expected = [] if change == "dependency_unpublish" else [
            ("Revenue", Decimal("9007199254740993")),
        ]
        assert [(row["kpi_name"], Decimal(row["value"])) for row in result.rows] == expected


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize(("change", "outcome"), [
    ("publish", "failed"), ("age", "failed"), ("publish", "null"), ("publish", "unknown"),
    ("failed cache", "failed"), ("unknown cache", "failed"), ("failed cache", "null"),
])
async def test_kpi_table_aggregate_distinguishes_live_failure_from_null(
    change, outcome, monkeypatch, tenant_schema_pool,
):
    from fastapi import HTTPException
    from sqlalchemy import select
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import KPI, KPILatest
    from src.api.routes import _handle_kpi_table_query

    _patch_observation(monkeypatch)

    async with _isolated_schema(tenant_schema_pool) as (factory, _schema), _runtime_receipt_store():
        async with factory() as db:
            model_id, kpi_id = await _seed_model_kpi_and_latest(
                db, deploy_epoch=5, latest_epoch=5,
            )
            latest = await db.scalar(select(KPILatest).where(KPILatest.kpi_id == kpi_id))
            if change == "publish":
                await acquire_model_definition_lock(db, model_id)
                kpi = await db.get(KPI, kpi_id)
                kpi.deployed_at = datetime.now(timezone.utc)
                await db.delete(latest)
            elif change == "age":
                latest.eval_started_at -= timedelta(hours=1)
            elif change == "failed cache":
                latest.evaluation_failed = True
                latest.value = None
            else:
                latest.evaluation_failed = None
            await db.commit()

        def owner(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json=[{"id": str(kpi_id), "evaluation_valid_after": None}])
            assert json.loads(request.content)["kpi_ids"] == [str(kpi_id)]
            result = {
                "kpi_id": str(kpi_id), "withheld": False, "value": None,
                "status_label": "Target query failed" if outcome == "failed" else "No Data",
            }
            if outcome != "unknown":
                result["evaluation_failed"] = outcome == "failed"
            if change in ("age", "failed cache", "unknown cache") and outcome == "failed":
                result.update(value=25, status=1, status_label="On Track", evaluation_failure_reason="Target query failed")
            return httpx.Response(200, json={"results": [result]})

        client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(owner), **kw),
        )
        logical = _make_logical_query(str(model_id))
        logical.raw_query = 'SELECT count(*) AS kpis, sum(value) AS total FROM "modelx$KPIs"'

        async with factory() as db:
            async def query():
                return await _handle_kpi_table_query(
                    db, str(model_id), logical,
                    user_identity="u@t.com", tenant_id="acme", bearer="caller",
                )

            if outcome != "null":
                with pytest.raises(HTTPException) as exc:
                    await query()
                assert exc.value.status_code == 503
                assert exc.value.detail["sqlstate"] == "58000"
                expected = "Governed KPI evaluation unavailable"
                if outcome == "failed":
                    expected += ": Target query failed"
                assert exc.value.detail["message"] == expected
            else:
                assert (await query()).rows == [{"kpis": 1, "total": None}]


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_kpi_table_only_surfaces_failures_required_by_the_statement(
    monkeypatch, tenant_schema_pool,
):
    from fastapi import HTTPException

    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import KPI, Model, ModelVersion
    from src.api.routes import _handle_kpi_table_query

    _patch_observation(monkeypatch)
    async with _isolated_schema(tenant_schema_pool) as (factory, _schema), _runtime_receipt_store():
        async with factory() as db:
            model_id, revenue_id = await _seed_model_kpi_and_latest(
                db, deploy_epoch=5, latest_epoch=5,
            )
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            version = await db.get(ModelVersion, model.deployed_version_id)
            failed_id, cost_id = uuid.uuid4(), uuid.uuid4()
            db.add_all([
                KPI(id=failed_id, model_id=model_id, name="Draft Name", is_deployed=True),
                KPI(id=cost_id, model_id=model_id, name="Cost", is_deployed=True),
            ])
            version.snapshot_json = {
                **version.snapshot_json,
                "kpis": [
                    *version.snapshot_json["kpis"],
                    {"id": str(failed_id), "name": "Fiscal KPI"},
                    {"id": str(cost_id), "name": "Cost"},
                ],
            }
            await db.commit()

        reason = "Fiscal-week comparisons require a fiscal-week calendar"

        def owner(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json=[
                    {"id": str(kpi_id), "evaluation_valid_after": None}
                    for kpi_id in (revenue_id, failed_id, cost_id)
                ])
            return httpx.Response(200, json={"results": [
                {"kpi_id": str(failed_id), "withheld": False, "evaluation_failed": True,
                 "evaluation_failure_reason": reason, "value": 25},
                {"kpi_id": str(cost_id), "withheld": False, "evaluation_failed": False,
                 "value": 50},
            ]})

        client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(owner), **kw),
        )

        async def query(sql: str):
            logical = _make_logical_query(str(model_id))
            logical.raw_query = sql
            async with factory() as db:
                return await _handle_kpi_table_query(
                    db, str(model_id), logical,
                    user_identity="u@t.com", tenant_id="acme", bearer="caller",
                )

        result = await query("""
            SELECT kpi.value FROM "modelx$KPIs" AS kpi WHERE kpi.kpi_name = 'Revenue'
        """)
        assert result.rows == [{"value": 100}]

        for pattern, expected in (("Revenue", [{"value": 100}]), ("revenue", [])):
            result = await query(f"""
                SELECT value FROM "modelx$KPIs" WHERE kpi_name LIKE '{pattern}'
            """)
            assert result.rows == expected

        result = await query("""
            SELECT count(*) AS kpis, sum(value) AS total
            FROM (SELECT kpi_name AS name, value FROM "modelx$KPIs") AS kpi
            WHERE kpi.name IN ('Revenue', 'Cost') AND kpi.value > 0
        """)
        assert result.rows == [{"kpis": 2, "total": 150}]

        for expression in ("TRIM(kpi_name)", "CAST(REPLACE(kpi_name, 'x', 'y') AS TEXT)"):
            result = await query(f"""
                SELECT value FROM "modelx$KPIs" WHERE {expression} = COALESCE(NULL, 'Revenue')
            """)
            assert result.rows == [{"value": 100}]

            result = await query(f"""
                SELECT value FROM (
                    SELECT * FROM (SELECT {expression} AS name, value FROM "modelx$KPIs") AS projected
                ) AS kpi WHERE kpi.name = 'Revenue'
            """)
            assert result.rows == [{"value": 100}]

        result = await query("""
            SELECT left_kpi.value + right_kpi.value AS total
            FROM "modelx$KPIs" AS left_kpi
            JOIN (SELECT kpi_name AS right_name, value FROM "modelx$KPIs") AS right_kpi
                ON TRIM(left_kpi.kpi_name) = 'Revenue'
            WHERE right_name = 'Cost'
        """)
        assert result.rows == [{"total": 150}]

        result = await query("""
            SELECT left_kpi.kpi_name AS name, right_kpi.value AS cost
            FROM "modelx$KPIs" AS left_kpi
            LEFT JOIN "modelx$KPIs" AS right_kpi
                ON right_kpi.kpi_name = 'Cost' AND left_kpi.kpi_name = 'Revenue'
            WHERE left_kpi.kpi_name IN ('Revenue', 'Cost')
            ORDER BY name
        """)
        assert result.rows == [{"name": "Cost", "cost": None}, {"name": "Revenue", "cost": 50}]

        result = await query("""
            SELECT a.value AS revenue, b.value AS cost
            FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON TRUE
            WHERE a.kpi_name = 'Revenue' AND b.kpi_name = 'Cost'
        """)
        assert result.rows == [{"revenue": 100, "cost": 50}]

        result = await query("""
            SELECT a.value AS revenue, b.value AS cost
            FROM "modelx$KPIs" AS a
            LEFT JOIN (SELECT COALESCE(kpi_name, 'Cost') AS name, value FROM "modelx$KPIs") AS b ON TRUE
            WHERE a.kpi_name = 'Revenue' AND b.name = 'Cost'
        """)
        assert result.rows == [{"revenue": 100, "cost": 50}]

        result = await query("""
            SELECT a.value AS revenue, b.value AS cost
            FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON TRUE
            WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Cost') = 'Cost'
              AND b.value IS NOT NULL
        """)
        assert result.rows == [{"revenue": 100, "cost": 50}]

        for comparison in (
            "b.kpi_name = a.kpi_name",
            "b.evaluated_at = a.evaluated_at",
            "LOWER(b.kpi_name) = LOWER(a.kpi_name)",
            "LENGTH(b.kpi_name) + 1 = LENGTH(a.kpi_name) + 1",
            "(b.kpi_name || '!') = (a.kpi_name || '!')",
            "ROUND(LENGTH(b.kpi_name), 0) = ROUND(LENGTH(a.kpi_name), 0)",
            "NULLIF(b.kpi_name, 'Unused') = NULLIF(a.kpi_name, 'Unused')",
            "b.kpi_name LIKE a.kpi_name",
            "COALESCE(b.kpi_name LIKE a.kpi_name, FALSE)",
            "COALESCE(b.kpi_name LIKE a.kpi_name, FALSE) = TRUE",
            "COALESCE(b.kpi_name LIKE a.kpi_name, FALSE) <> FALSE",
            "COALESCE(b.kpi_name LIKE a.kpi_name, FALSE) IS NOT DISTINCT FROM TRUE",
            "COALESCE(b.kpi_name LIKE a.kpi_name, FALSE) IS DISTINCT FROM FALSE",
            "COALESCE(b.kpi_name LIKE a.kpi_name, FALSE) > FALSE",
            "COALESCE(b.kpi_name LIKE a.kpi_name, 'false') > FALSE",
            "COALESCE(b.kpi_name LIKE a.kpi_name, NULLIF('false', TRUE)) > FALSE",
            "COALESCE(b.kpi_name LIKE a.kpi_name, NULLIF(a.kpi_name LIKE 'Rev%', TRUE)) > FALSE",
            "COALESCE(b.kpi_name LIKE a.kpi_name, NULLIF(a.kpi_name LIKE 'Rev%' ESCAPE '!', TRUE)) > FALSE",
            "COALESCE(b.kpi_name LIKE a.kpi_name, FALSE) >= TRUE",
            "FALSE < COALESCE(b.kpi_name LIKE a.kpi_name, FALSE)",
            "TRUE <= COALESCE(b.kpi_name LIKE a.kpi_name, FALSE)",
            "COALESCE(b.kpi_name LIKE a.kpi_name, FALSE) = 'true'",
            "(TRUE, COALESCE(b.kpi_name LIKE a.kpi_name, FALSE)) > (TRUE, FALSE)",
            "COALESCE(b.kpi_name LIKE a.kpi_name, FALSE) BETWEEN TRUE AND TRUE",
            "NOT COALESCE(NOT (b.kpi_name LIKE a.kpi_name), TRUE)",
            "CASE WHEN b.kpi_name LIKE a.kpi_name THEN TRUE ELSE FALSE END",
            "(b.kpi_name IS NOT DISTINCT FROM 'Revenue' OR b.kpi_name LIKE a.kpi_name)",
            "b.kpi_name ILIKE LOWER(a.kpi_name) ESCAPE '!'",
            "(b.kpi_name LIKE a.kpi_name) IS TRUE",
            "(b.kpi_name LIKE a.kpi_name) IS NOT NULL",
            "NOT (b.kpi_name LIKE a.kpi_name || '!')",
            "b.kpi_name BETWEEN a.kpi_name AND 'Z'",
            "b.kpi_name NOT BETWEEN a.kpi_name AND 'A'",
            "b.kpi_name IN (a.kpi_name, 'Cost')",
            "(b.kpi_name, b.value) IN ((a.kpi_name, 100), ('Cost', 50))",
        ):
            result = await query(f"""
                SELECT a.value AS revenue, b.value AS matched_revenue
                FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON TRUE
                WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Revenue') = 'Revenue'
                  AND {comparison}
            """)
            assert result.rows == [{"revenue": 100, "matched_revenue": 100}]

        for join_type, join_filter in (
            ("", "ON b.kpi_name = a.kpi_name WHERE a.kpi_name = 'Revenue'"),
            *(
                (join_type, "ON TRUE WHERE a.kpi_name = 'Revenue' AND b.kpi_name = a.kpi_name")
                for join_type in ("", "LEFT", "RIGHT", "FULL")
            ),
            ("LEFT", "ON b.kpi_name = a.kpi_name WHERE a.kpi_name = 'Revenue' AND b.kpi_name IS NOT NULL"),
            (
                "LEFT", "ON b.kpi_name = a.kpi_name WHERE a.kpi_name = 'Revenue' "
                "AND COALESCE(b.kpi_name LIKE a.kpi_name, COALESCE(b.kpi_name ILIKE a.kpi_name, 'false')) > FALSE",
            ),
            (
                "LEFT",
                (
                    "ON b.kpi_name = a.kpi_name WHERE a.kpi_name = 'Revenue' "
                    "AND COALESCE(b.kpi_name LIKE a.kpi_name, NULLIF('false', TRUE)) > FALSE"
                ),
            ),
            (
                "LEFT",
                (
                    "ON b.kpi_name = a.kpi_name WHERE a.kpi_name = 'Revenue' "
                    "AND COALESCE(b.kpi_name LIKE a.kpi_name, NULLIF(a.kpi_name LIKE 'Rev%', TRUE)) > FALSE"
                ),
            ),
            (
                "LEFT",
                (
                    "ON b.kpi_name = a.kpi_name WHERE a.kpi_name = 'Revenue' "
                    "AND COALESCE(b.kpi_name LIKE a.kpi_name, "
                    "NULLIF(a.kpi_name LIKE 'Rev%' ESCAPE '!', TRUE)) > FALSE"
                ),
            ),
            ("RIGHT", "ON b.kpi_name = a.kpi_name WHERE b.kpi_name = 'Revenue' AND a.kpi_name IS NOT NULL"),
            ("FULL", "ON b.kpi_name = a.kpi_name WHERE a.kpi_name = 'Revenue' AND b.kpi_name IS NOT NULL"),
        ):
            result = await query(f"""
                SELECT a.value AS revenue, b.value AS matched_revenue
                FROM "modelx$KPIs" AS a {join_type} JOIN "modelx$KPIs" AS b {join_filter}
            """)
            assert result.rows == [{"revenue": 100, "matched_revenue": 100}]

        result = await query("""
            SELECT a.value AS cost, b.value AS matched_revenue
            FROM (SELECT * FROM "modelx$KPIs" WHERE kpi_name = 'Cost') AS a
            LEFT JOIN (SELECT * FROM "modelx$KPIs" WHERE kpi_name = 'Revenue') AS b
                ON b.kpi_name = a.kpi_name
            WHERE a.kpi_name IS NOT NULL AND (b.kpi_name IS NULL OR b.kpi_name LIKE a.kpi_name)
        """)
        assert result.rows == [{"cost": 50, "matched_revenue": None}]

        result = await query("""
            SELECT a.value + b.value + c.value AS total
            FROM "modelx$KPIs" AS a
            JOIN "modelx$KPIs" AS b ON b.kpi_name = a.kpi_name
            RIGHT JOIN "modelx$KPIs" AS c ON c.kpi_name = b.kpi_name
            WHERE c.kpi_name = 'Revenue' AND COALESCE(a.kpi_name, b.kpi_name) IS NOT NULL
        """)
        assert result.rows == [{"total": 300}]

        result = await query("""
            SELECT a.value + b.value + c.value AS total
            FROM "modelx$KPIs" AS a
            LEFT JOIN "modelx$KPIs" AS b ON b.kpi_name = a.kpi_name
            JOIN "modelx$KPIs" AS c ON c.kpi_name = b.kpi_name
            WHERE a.kpi_name = 'Revenue'
        """)
        assert result.rows == [{"total": 300}]

        result = await query("""
            SELECT a.value + b.value + c.value AS total
            FROM "modelx$KPIs" AS a
            JOIN (
                SELECT * FROM (SELECT kpi_name AS name, value FROM "modelx$KPIs") AS renamed
            ) AS b ON b.name = a.kpi_name
            JOIN "modelx$KPIs" AS c ON c.kpi_name = b.name
            WHERE c.kpi_name = 'Cost'
        """)
        assert result.rows == [{"total": 150}]

        for sql in (
            """SELECT value FROM "modelx$KPIs" WHERE kpi_name LIKE 'Fiscal%'""",
            """SELECT a.value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON b.target = a.value
               WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Revenue') = 'Revenue'
                 AND (LOWER(b.kpi_name) = LOWER(a.kpi_name) OR a.kpi_name = 'Revenue')""",
            """SELECT a.value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON b.target = a.value
               WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Revenue') = 'Revenue'
                 AND COALESCE(LOWER(b.kpi_name), 'revenue') = LOWER(a.kpi_name)
                 AND COALESCE(LENGTH(b.kpi_name), 7) + 1 = LENGTH(a.kpi_name) + 1""",
            """SELECT a.value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON b.target = a.value
               WHERE COALESCE(b.kpi_name, 'Revenue') = 'Revenue'
                 AND NULLIF(a.kpi_name, b.kpi_name) = a.kpi_name
                 AND a.kpi_name = 'Revenue'""",
            """SELECT a.value, b.value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON b.target = a.value
               WHERE a.kpi_name = 'Revenue' AND (b.kpi_name = a.kpi_name OR b.kpi_name IS NULL)""",
            """SELECT a.value, b.value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON b.target = a.value
               WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Revenue') = 'Revenue'
                 AND (b.kpi_name LIKE a.kpi_name) IS NOT FALSE""",
            """SELECT a.value, b.value AS matched_value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON b.target = a.value
               WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Revenue') = 'Revenue'
                 AND COALESCE(b.kpi_name LIKE a.kpi_name, TRUE) = TRUE""",
            """SELECT a.value, b.value AS matched_value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON b.target = a.value
               WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Revenue') = 'Revenue'
                 AND COALESCE(b.kpi_name LIKE a.kpi_name, 'true') > FALSE""",
            """SELECT a.value, b.value AS matched_value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON b.target = a.value
               WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Revenue') = 'Revenue'
                 AND COALESCE(b.kpi_name LIKE a.kpi_name, NULLIF('false', FALSE)) IS NULL""",
            """SELECT a.value, b.value AS matched_value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON b.target = a.value
               WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Revenue') = 'Revenue'
                 AND COALESCE(b.kpi_name LIKE a.kpi_name, NULLIF('true', b.kpi_name LIKE a.kpi_name)) > FALSE""",
            """SELECT a.value, b.value AS matched_value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON b.target = a.value
               WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Revenue') = 'Revenue'
                 AND ((b.kpi_name LIKE a.kpi_name) = TRUE) IS NULL""",
            """SELECT a.value, b.value AS matched_value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON b.target = a.value
               WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Revenue') = 'Revenue'
                 AND COALESCE(b.kpi_name LIKE a.kpi_name, a.value > 0) IS NOT DISTINCT FROM TRUE""",
            """SELECT a.value, b.value AS matched_value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON b.target = a.value
               WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Revenue') = 'Revenue'
                 AND COALESCE(b.kpi_name LIKE a.kpi_name, a.value > 0) > 'false'""",
            """SELECT a.value, b.value AS matched_value
               FROM "modelx$KPIs" AS a
               CROSS JOIN (SELECT COUNT(*) AS marker FROM "modelx$KPIs" WHERE kpi_name = 'Revenue') AS counted
               LEFT JOIN (SELECT kpi_name, value FROM "modelx$KPIs" WHERE kpi_name = 'Revenue') AS b
                 ON b.kpi_name = a.kpi_name
               WHERE marker > 0""",
            """SELECT a.value, b.value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b ON b.target = a.value
               WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Revenue') = 'Revenue'
                 AND a.kpi_name NOT BETWEEN b.kpi_name AND 'A'""",
            """SELECT a.value, b.value
               FROM (SELECT * FROM "modelx$KPIs" WHERE kpi_name = 'Revenue') AS a
               FULL JOIN "modelx$KPIs" AS b ON b.kpi_name = a.kpi_name
               WHERE b.kpi_name IS NOT NULL""",
            """SELECT a.value, b.value FROM "modelx$KPIs" AS a
               JOIN (SELECT REPLACE(kpi_name, 'Fiscal KPI', 'Revenue') AS name, value
                     FROM "modelx$KPIs") AS b ON b.name = a.kpi_name
               WHERE a.kpi_name = 'Revenue'""",
            """SELECT a.value, b.value FROM "modelx$KPIs" AS a
               JOIN (
                   SELECT * FROM (
                       SELECT status_label AS name, kpi_name AS status_label, value FROM "modelx$KPIs"
                   ) AS renamed
               ) AS b ON b.name = a.kpi_name
               WHERE a.kpi_name = 'Revenue'""",
            """SELECT a.value, b.value FROM "modelx$KPIs" AS a JOIN "modelx$KPIs" AS b
                 ON b.kpi_name = a.kpi_name OR b.kpi_name = 'Fiscal KPI'
               WHERE a.kpi_name = 'Revenue'""",
            """SELECT a.value, b.value FROM "modelx$KPIs" AS a JOIN "modelx$KPIs" AS b ON TRUE
               WHERE a.kpi_name = 'Revenue' AND (b.kpi_name = a.kpi_name OR b.kpi_name = 'Fiscal KPI')""",
            """SELECT a.value FROM "modelx$KPIs" AS a
               LEFT JOIN (SELECT kpi_name FROM "modelx$KPIs" WHERE kpi_name = 'Revenue') AS b
                 ON b.kpi_name = a.kpi_name""",
            """SELECT count(*) FROM (
                   SELECT status_label AS label, status_label AS label, kpi_name AS "label:1"
                   FROM "modelx$KPIs"
               ) AS kpi WHERE kpi."label:1" IS NULL""",
            """SELECT sum(left_kpi.value + right_kpi.value)
               FROM "modelx$KPIs" AS left_kpi CROSS JOIN "modelx$KPIs" AS right_kpi
               WHERE left_kpi.kpi_name = 'Revenue'""",
            """SELECT sum(left_kpi.value)
               FROM "modelx$KPIs" AS left_kpi LEFT JOIN "modelx$KPIs" AS right_kpi
                   ON right_kpi.target = left_kpi.value
               WHERE left_kpi.kpi_name = 'Revenue' AND right_kpi.kpi_name IS NULL""",
            """SELECT a.value
               FROM "modelx$KPIs" AS a LEFT JOIN "modelx$KPIs" AS b
                   ON b.target = a.value
               WHERE a.kpi_name = 'Revenue' AND COALESCE(b.kpi_name, 'Cost') = 'Cost'""",
            """SELECT left_kpi.value
               FROM "modelx$KPIs" AS left_kpi LEFT JOIN "modelx$KPIs" AS right_kpi
                   ON right_kpi.kpi_name = 'Cost' AND left_kpi.kpi_name = 'Revenue'""",
            """SELECT value FROM (SELECT 'false' AS name, value FROM "modelx$KPIs") AS kpi
               WHERE kpi.name <> FALSE""",
            """SELECT value FROM (SELECT TRIM(status_label) AS name, value FROM "modelx$KPIs") AS kpi
               WHERE kpi.name = 'Revenue'""",
            """SELECT total FROM (SELECT TRIM(kpi_name) AS name, TOTAL(1) AS total FROM "modelx$KPIs") AS kpi
               WHERE kpi.name = 'Revenue'""",
            """SELECT value FROM (SELECT CAST(RANDOM() AS TEXT) AS name, value FROM "modelx$KPIs") AS kpi
               WHERE kpi.name = 'Revenue'""",
            """SELECT count(*) FROM "modelx$KPIs"
               WHERE TRIM(kpi_name) = 'Revenue' AND LAST_INSERT_ROWID() = 3""",
            """SELECT value FROM "modelx$KPIs" WHERE kpi_name = COALESCE(NULL, 'Fiscal KPI')""",
            """SELECT sum(value) FROM "modelx$KPIs" WHERE kpi_name IN ('Revenue', 'Fiscal KPI')""",
            """SELECT sum(value) FROM "modelx$KPIs" WHERE value > 0 OR kpi_name = 'Revenue'""",
            """SELECT count(*) FROM "modelx$KPIs" """,
            """SELECT value FROM (SELECT kpi_name, value FROM "modelx$KPIs"
               ORDER BY value DESC LIMIT 1) AS kpi WHERE kpi.kpi_name = 'Revenue'""",
            """SELECT (SELECT count(*) FROM "modelx$KPIs" AS counted WHERE kpi.kpi_name = 'Revenue')
               FROM "modelx$KPIs" AS kpi WHERE kpi.kpi_name = 'Revenue'""",
        ):
            with pytest.raises(HTTPException) as exc:
                await query(sql)
            assert exc.value.status_code == 503
            assert exc.value.detail["sqlstate"] == "58000"
            assert exc.value.detail["message"] == f"Governed KPI evaluation unavailable: {reason}"


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("refresh", [
    "missing", "stale", "different_generation", "retained_generation", "untagged", "same_generation",
    "inactive_target",
])
async def test_kpi_table_keeps_related_scores_and_inputs_from_one_evaluation(
    refresh, monkeypatch, tenant_schema_pool,
):
    from sqlalchemy import select

    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import KPI, KPILatest, Model, ModelVersion
    from src.api.routes import _handle_kpi_table_query

    _patch_observation(monkeypatch)
    async with _isolated_schema(tenant_schema_pool) as (factory, _schema), _runtime_receipt_store():
        async with factory() as db:
            model_id, revenue_id = await _seed_model_kpi_and_latest(
                db, deploy_epoch=5, latest_epoch=5,
            )
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            version = await db.get(ModelVersion, model.deployed_version_id)
            score_id, budget_id, manual_id = (uuid.uuid4() for _ in range(3))
            published_at = datetime.now(timezone.utc) - timedelta(seconds=2)
            db.add_all([
                KPI(id=score_id, model_id=model_id, name="Score", kpi_type="composite",
                    is_deployed=True, deployed_at=published_at if refresh == "missing" else None),
                KPI(id=budget_id, model_id=model_id, name="Budget", is_deployed=True),
                KPI(id=manual_id, model_id=model_id, name="Manual", is_deployed=True),
            ])
            await db.flush()
            revenue = await db.get(KPI, revenue_id)
            revenue.parent_kpi_id = score_id
            revenue.target_type = "static" if refresh == "inactive_target" else "expression"
            revenue.target_expression = 'kpi("Budget")'
            version.snapshot_json = {**version.snapshot_json, "kpis": [
                {"id": str(score_id), "name": "Score", "kpi_type": "composite"},
                {"id": str(revenue_id), "name": "Revenue", "parent_kpi_id": str(score_id),
                 "target_type": revenue.target_type, "target_expression": revenue.target_expression},
                {"id": str(budget_id), "name": "Budget"},
                {"id": str(manual_id), "name": "Manual"},
            ]}
            latest = await db.scalar(select(KPILatest).where(KPILatest.kpi_id == revenue_id))
            latest.eval_started_at = published_at
            if refresh in {"different_generation", "retained_generation"}:
                latest.eval_started_at += timedelta(seconds=1)
            latest.eval_generation = 2 if refresh == "different_generation" else 1
            if refresh == "stale":
                latest.eval_started_at -= timedelta(hours=1)
            for kpi_id, name, value in ((score_id, "Score", 50), (budget_id, "Budget", 200),
                                        (manual_id, "Manual", 7)):
                if name != "Score" or refresh != "missing":
                    db.add(KPILatest(
                        model_id=model_id, kpi_id=kpi_id, kpi_name=name, value=value, evaluation_failed=False,
                        evaluated_for_version_id=version.id, evaluated_for_epoch=5,
                        evaluated_for_data_epoch=0, eval_started_at=published_at,
                        eval_generation=(
                            {"untagged": None, "inactive_target": 2}.get(refresh, 1)
                            if name == "Budget" else 1
                        ),
                    ))
            await db.commit()

        live_values = {str(score_id): 80, str(revenue_id): 240, str(budget_id): 300}
        inventory = [{"id": key, "evaluation_valid_after": (
            published_at.isoformat() if refresh == "missing" and key == str(score_id) else None
        )} for key in [*live_values, str(manual_id)]]

        batch_calls = 0

        def owner(request: httpx.Request) -> httpx.Response:
            nonlocal batch_calls
            if request.method == "GET":
                return httpx.Response(200, json=inventory)
            batch_calls += 1
            return httpx.Response(200, json={"results": [
                {"kpi_id": key, "withheld": False, "evaluation_failed": False,
                 "value": live_values[key]}
                for key in json.loads(request.content)["kpi_ids"]
            ]})

        client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(owner), **kw),
        )
        async with factory() as db:
            result = await _handle_kpi_table_query(
                db, str(model_id), _make_logical_query(str(model_id)),
                user_identity="u@t.com", tenant_id="acme", bearer="caller",
            )
        cache_hit = refresh in {"same_generation", "inactive_target"}
        assert batch_calls == (0 if cache_hit else 1)
        score, revenue_value, budget = (50, 100, 200) if cache_hit else (80, 240, 300)
        assert {row["kpi_name"]: row["value"] for row in result.rows} == {
            "Score": score, "Revenue": revenue_value, "Budget": budget, "Manual": 7,
        }


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_mixed_kpi_query_retries_when_a_cached_parents_child_is_unpublished(
    monkeypatch, tenant_schema_pool,
):
    from shared.db.model_lock import acquire_model_definition_lock
    from shared.db.models import KPI, Model, ModelVersion
    from src.api.routes import _handle_kpi_table_query

    _patch_observation(monkeypatch)

    async with _isolated_schema(tenant_schema_pool) as (factory, _schema), _runtime_receipt_store():
        async with factory() as db:
            model_id, parent_id = await _seed_model_kpi_and_latest(
                db, deploy_epoch=5, latest_epoch=5,
            )
            await acquire_model_definition_lock(db, model_id)
            model = await db.get(Model, model_id)
            version = await db.get(ModelVersion, model.deployed_version_id)
            child_id, independent_id = uuid.uuid4(), uuid.uuid4()
            db.add_all([
                KPI(id=child_id, model_id=model_id, name="Child",
                    parent_kpi_id=parent_id, is_deployed=True),
                KPI(id=independent_id, model_id=model_id, name="Independent", is_deployed=True),
            ])
            version.snapshot_json = {**version.snapshot_json, "kpis": [
                {"id": str(parent_id), "name": "Revenue", "kpi_type": "composite"},
                {"id": str(child_id), "name": "Child", "parent_kpi_id": str(parent_id)},
                {"id": str(independent_id), "name": "Independent"},
            ]}
            await db.commit()

        async def owner(request: httpx.Request) -> httpx.Response:
            async with factory() as db:
                child = await db.get(KPI, child_id)
                if request.method == "GET":
                    ids = [parent_id, child_id, independent_id] if child.is_deployed else [independent_id]
                    return httpx.Response(200, json=[
                        {"id": str(kpi_id), "evaluation_valid_after": None} for kpi_id in ids
                    ])

                requested = json.loads(request.content)["kpi_ids"]
                if child.is_deployed:
                    await acquire_model_definition_lock(db, model_id)
                    child.is_deployed = False
                    await db.commit()
                return httpx.Response(200, json={"results": [
                    {"kpi_id": kpi_id, "withheld": True}
                    if kpi_id == str(child_id)
                    else {"kpi_id": kpi_id, "withheld": False, "value": 17, "evaluation_failed": False,
                          "evaluated_at": (
                              "2026-05-01T00:00:00+00:00" if str(child_id) in requested
                              else "2026-05-01T00:00:01+00:00"
                          )}
                    for kpi_id in requested
                ]})

        async_client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: async_client(transport=httpx.MockTransport(owner), **kw),
        )
        async with factory() as db:
            result = await _handle_kpi_table_query(
                db, str(model_id), _make_logical_query(str(model_id)),
                user_identity="u@t.com", tenant_id="acme", bearer="caller",
            )
        assert [(row["kpi_name"], row["value"], row["evaluated_at"]) for row in result.rows] == [
            ("Independent", 17, "2026-05-01T00:00:01+00:00"),
        ]
