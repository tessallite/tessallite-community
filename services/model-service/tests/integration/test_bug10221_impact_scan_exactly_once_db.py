"""Bug-10221: impact scans count each query-log row exactly once.

Real PostgreSQL: two scans of the same model run concurrently over the same
log rows, then a third scan repeats. The unique business key plus the per-model
scan lock must leave one reference row per (table, query hash) with the true
count, and the repeat must add nothing.
"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select

from tests.integration.test_cascade_delete_model_lock_db import _seed_project
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [pytest.mark.integration]

_USER = MagicMock(tenant_id="t", email="modeler@x.com")
_SQL = 'SELECT "orders"."region" FROM "demo_data"."orders" AS "orders"'


@contextmanager
def _endpoint(factory):
    async def _tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    with patch("src.api.impact_scan.get_tenant_db", _tenant_db):
        yield


async def _seed(factory, n_logs: int, *, same_timestamp: bool = False):
    from shared.db.models import DataSource, Model, ModelTable, QueryLog

    async with factory() as s:
        project_id, connection_id = await _seed_project(s)
        model_id, source_id = uuid.uuid4(), uuid.uuid4()
        s.add(Model(id=model_id, project_id=project_id, slug=f"m-{model_id.hex[:8]}",
                    display_name="M", seed=uuid.uuid4().hex))
        await s.flush()
        s.add(DataSource(id=source_id, model_id=model_id,
                         project_connection_id=connection_id,
                         source_type="postgresql", display_name="S", config={}))
        await s.flush()
        s.add(ModelTable(id=uuid.uuid4(), model_id=model_id, source_id=source_id,
                         table_type="fact", physical_name="demo_data.orders",
                         alias="orders", display_name="Orders"))
        t0 = datetime(2026, 9, 1, tzinfo=timezone.utc)
        for i in range(n_logs):
            s.add(QueryLog(
                id=uuid.uuid4(), model_id=model_id, protocol="jdbc",
                raw_query="SELECT 1", rewritten_query=_SQL, query_fingerprint="f",
                route_type="source", status="success",
                created_at=t0 if same_timestamp else t0 + timedelta(minutes=i),
            ))
        await s.commit()
        return project_id, model_id


async def _references(factory, model_id):
    from shared.db.models import GatewayQueryReference

    async with factory() as s:
        return (await s.execute(
            select(GatewayQueryReference.queried_table, GatewayQueryReference.hit_count)
            .where(GatewayQueryReference.model_id == model_id)
        )).all()


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_concurrent_and_repeated_scans_count_each_log_once(tenant_schema_pool):
    from src.api.impact_scan import run_impact_scan

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, model_id = await _seed(factory, n_logs=3)
        with _endpoint(factory):
            await asyncio.gather(
                run_impact_scan(project_id, model_id, _USER),
                run_impact_scan(project_id, model_id, _USER),
            )
            assert await _references(factory, model_id) == [("demo_data.orders", 3)]
            await run_impact_scan(project_id, model_id, _USER)  # nothing new
        assert await _references(factory, model_id) == [("demo_data.orders", 3)]


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_bug10230_rows_tied_on_one_timestamp_across_a_page_are_all_counted(tenant_schema_pool):
    """Four logs share one created_at and the page holds three: the fourth
    must be read by the next scan (a timestamp-only cursor skipped it)."""
    from src.api import impact_scan

    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        project_id, model_id = await _seed(factory, n_logs=4, same_timestamp=True)
        with _endpoint(factory), patch.object(impact_scan, "_MAX_LOG_ROWS", 3):
            first = await impact_scan.run_impact_scan(project_id, model_id, _USER)
            assert first.logs_scanned == 3
            assert await _references(factory, model_id) == [("demo_data.orders", 3)]
            await impact_scan.run_impact_scan(project_id, model_id, _USER)
            assert await _references(factory, model_id) == [("demo_data.orders", 4)]
            await impact_scan.run_impact_scan(project_id, model_id, _USER)  # nothing new
        assert await _references(factory, model_id) == [("demo_data.orders", 4)]
