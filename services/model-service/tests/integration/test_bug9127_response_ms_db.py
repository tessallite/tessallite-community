"""Bug-9127: QueryLog.response_ms persists and Usage Analytics publishes it.

Real PostgreSQL:
- migration 0253 adds the nullable ``query_logs.response_ms`` column, is
  idempotent, keeps historical rows (NULL), and downgrades cleanly;
- ``analytics_summary`` publishes ``avg_response_ms`` from ``response_ms``
  with cache re-serves INCLUDED at their real wall time, while
  ``avg_route_execution_ms`` stays the separate route-execution average
  (live rows only, the 0 cache sentinel excluded).
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest

from shared.auth.middleware import CurrentUser
from tests.integration.test_versioning_consistency_db import (
    _DB_URL,
    _isolated_schema,
    _seed_model,
)

pytestmark = [pytest.mark.integration]

# A tenant administrator reads every user's activity, not only their own.
_USER = CurrentUser(user_id="admin@x.com", tenant_id="t", email="admin@x.com", role="tenant_admin")


@contextmanager
def _endpoint(factory):
    from src.api import analytics

    async def _tenant_db(_tenant_id):
        async with factory() as db:
            yield db

    with (
        patch.object(analytics, "get_tenant_db", _tenant_db),
        patch.object(analytics, "ensure_model_in_project", new=AsyncMock()),
    ):
        yield


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_avg_response_includes_cache_hits_and_stays_separate_from_execution(
    tenant_schema_pool,
):
    from shared.db.models import Model, QueryLog
    from src.api.analytics import analytics_summary

    def _row(model_id, route, execution_ms, response_ms, cache=None):
        return QueryLog(
            id=uuid.uuid4(), model_id=model_id, protocol="jdbc",
            raw_query="SELECT 1", query_fingerprint="fp", route_type=route,
            execution_ms=execution_ms, response_ms=response_ms,
            cache_status=cache, status="success",
        )

    async with _isolated_schema(
        pool=tenant_schema_pool, tables=("query_logs", "query_miss_logs", "route_logs", "models")
    ) as (factory, _schema):
        async with factory() as s:
            model_id = await _seed_model(s)
            project_id = (await s.get(Model, model_id)).project_id
            s.add_all([
                # A live source route: 100 ms in the router, 900 ms end to end
                # (the gateway's catalogue refresh ran first).
                _row(model_id, "source", 100, 900),
                # A cache hit: no route executed (0 sentinel), yet the user
                # still waited 600 ms.
                _row(model_id, "source", 0, 600, cache="cache_hit"),
                # A historical row with no measurement is not averaged in.
                _row(model_id, "aggregate", 20, None),
            ])
            await s.commit()

        with _endpoint(factory):
            summary = await analytics_summary(project_id, model_id, 7, _USER, None)

    assert summary.avg_response_ms == 750.0            # (900 + 600) / 2
    assert summary.avg_route_execution_ms == 60.0      # (100 + 20) / 2, live only
