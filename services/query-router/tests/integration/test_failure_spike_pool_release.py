"""Bug-12420: project-scoped failure spikes deliver with a one-slot request pool."""
import asyncio
import os
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from shared.config.bootstrap import system_snapshot_get
from shared.db.models import NotificationDelivery, NotificationRoute, Project
from src.api import routes

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@pytest.mark.skipif(not os.environ.get("TESSALLITE_VERSIONING_DB_URL"), reason="No live Postgres URL configured")
async def test_project_failure_spike_releases_lookup_and_delivers_with_one_slot_pool(tenant_schema_pool, monkeypatch):
    from shared.alerting import dispatcher
    from shared.db import session as session_module

    db_url = os.environ["TESSALLITE_VERSIONING_DB_URL"]
    tenant_id = f"spike-pool-{uuid.uuid4().hex}"
    project_id = uuid.uuid4()
    monkeypatch.setenv("REQUEST_DB_POOL_SIZE", "1")
    async with tenant_schema_pool.schema(db_url, tables=[
        "projects", "notification_routes", "notification_dispatch_dedup", "notification_deliveries",
    ]) as schema:
        engine = create_async_engine(
            db_url, pool_size=1, max_overflow=0, pool_timeout=0.3,
            connect_args={"server_settings": {"search_path": f'"{schema}",public'}},
        )
        factory = async_sessionmaker(engine, expire_on_commit=False, info={"tenant_id": tenant_id})
        # Use the same real one-slot pool for the dispatcher here: this proves
        # the producer releases the lookup even independently of Bug-12418.
        monkeypatch.setattr(session_module, "get_tenant_snapshot_session_factory", AsyncMock(return_value=factory))
        monkeypatch.setattr(session_module, "get_tenant_session_factory", AsyncMock(return_value=factory))
        observed = []
        real_dispatch = dispatcher.dispatch_alert

        async def observe_dispatch(db, **kwargs):
            observed.append((db.in_transaction(), engine.pool.checkedout()))
            return await real_dispatch(db, **kwargs)

        monkeypatch.setattr(dispatcher, "dispatch_alert", observe_dispatch)
        try:
            async with factory() as seed:
                seed.add(Project(id=project_id, slug="sales", display_name="Sales <EU>"))
                await seed.commit()
                seed.add_all([
                    NotificationRoute(project_id=scope, event_type="query_failure_spike",
                                      channel_type="in_app", channel_config={}, enabled=True)
                    for scope in (None, project_id)
                ])
                await seed.commit()
            for _ in range(int(system_snapshot_get("query.failure_spike_threshold"))):
                await routes._check_failure_spike(tenant_id, project_id=project_id)
            pending = list(routes._background_tasks)
            assert pending
            await asyncio.gather(*pending)
            assert observed == [(False, 0), (False, 0)]
            async with factory() as check:
                deliveries = (await check.execute(select(NotificationDelivery))).scalars().all()
            assert len(deliveries) == 2
            by_project = {row.project_id: row for row in deliveries}
            assert set(by_project) == {None, project_id}
            assert all(row.status == "sent" for row in deliveries)
            assert "project: Sales <EU>" in by_project[project_id].message
            assert str(project_id) not in by_project[project_id].message
            assert f"tenant: {tenant_id}" in by_project[None].message
        finally:
            routes._failure_timestamps.pop(tenant_id, None)
            routes._last_spike_alert.pop(tenant_id, None)
            await engine.dispose()
