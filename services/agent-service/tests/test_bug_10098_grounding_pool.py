"""Bug-10098 — agent grounding fan-out exhausts the query-router tenant pool.

When several models are allow-listed, prompt assembly asked query-router for
measures and dimensions for every model at once. Each hop occupies one tenant
DB session. The router pool is TENANT_DB_POOL_SIZE (default 2, overflow 0), so
five models (ten parallel calls) timed out. The agent then fail-closed and
told the user there were no allow-listed models.

A second, independent failure: an undeployed model stayed on the allow-list
and in the catalogue, so the planner could pick a model that cannot serve.

Test escape: no bound on grounding concurrency; undeployed models were still
loaded into profiles; router HTTP bodies were swallowed by raise_for_status.
Guard: peak in-flight metadata calls stay below the pool; undeployed models
are omitted from _load_model_profiles; 409 bodies appear in logs.
Tier: T2.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.exec.model_surface import (
    _grounding_concurrency,
    load_executor_surfaces,
)
from src.exec.query import QueryExecutionError, execute_query
from src.prompt import assembler as A

from .test_execution_scope_enforcement import ALLOWED_MODEL, _call
from .test_agent_query_attribution import _measure_row

pytestmark = pytest.mark.executor_surface_real

MODEL_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
MODEL_B = uuid.UUID("22222222-2222-2222-2222-222222222222")
PROJECT_ID = uuid.uuid4()


def test_grounding_concurrency_reserves_one_pool_slot():
    import src.exec.model_surface as ms

    with patch.object(ms.settings, "TENANT_DB_POOL_SIZE", 2):
        assert _grounding_concurrency() == 1
    with patch.object(ms.settings, "TENANT_DB_POOL_SIZE", 4):
        assert _grounding_concurrency() == 3


@pytest.mark.asyncio
async def test_grounding_fanout_stays_below_tenant_pool():
    """Lane 15.3 uses one bound lookup per model and reserves a pool slot."""
    import src.exec.model_surface as ms

    inflight = 0
    peak = 0
    model_ids = [uuid.uuid4() for _ in range(5)]

    async def _fake_get(self, url, **kwargs):
        nonlocal inflight, peak
        inflight += 1
        peak = max(peak, inflight)
        await asyncio.sleep(0.02)
        inflight -= 1
        body = {"measures": ["m1"], "dimensions": ["d1"],
                "hierarchies": [], "measure_names": ["revenue"],
                "dimension_names": ["region"]}
        return httpx.Response(
            200, json=body, request=httpx.Request("GET", str(url)),
        )

    with (
        patch.object(ms.settings, "TENANT_DB_POOL_SIZE", 2),
        patch.object(httpx.AsyncClient, "get", _fake_get),
    ):
        surfaces = await load_executor_surfaces(model_ids, "caller-jwt")

    assert peak <= 1, f"peak in-flight metadata calls was {peak}, pool is 2"
    assert set(surfaces) == set(model_ids)


@pytest.mark.asyncio
async def test_metadata_409_logs_router_body_and_drops_model(caplog):
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={"detail": "Model has no deployed version"},
        )

    transport = httpx.MockTransport(_handler)
    real_client = httpx.AsyncClient

    def _client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    with (
        patch("src.exec.model_surface.httpx.AsyncClient", _client),
        caplog.at_level(logging.WARNING, logger="src.exec.model_surface"),
    ):
        surfaces = await load_executor_surfaces([MODEL_A], "caller-jwt")

    assert surfaces == {}
    assert any(
        "Bug-10098" in rec.message
        and "409" in rec.message
        and "no deployed version" in rec.message
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_load_model_profiles_omits_undeployed_models(caplog):
    """Lane 14.3 removes the live field-list patch; deployed rows supply names."""
    deployed = MagicMock()
    deployed.id = MODEL_A
    deployed.slug = "sales"
    deployed.display_name = "Sales"
    deployed.glossary_max_distinct = 20
    deployed.deployed_version_id = uuid.uuid4()

    undeployed = MagicMock()
    undeployed.id = MODEL_B
    undeployed.slug = "modelx"
    undeployed.display_name = "ModelX"
    undeployed.glossary_max_distinct = 20
    undeployed.deployed_version_id = None

    models_result = MagicMock()
    models_result.scalars.return_value.all.return_value = [deployed, undeployed]
    ctx_result = MagicMock()
    ctx_result.scalars.return_value.all.return_value = []
    empty_result = MagicMock()
    empty_result.scalars.return_value.all.return_value = []
    empty_result.all.return_value = []

    db = AsyncMock()
    db.execute = AsyncMock(
        side_effect=[models_result, ctx_result] + [empty_result] * 40
    )
    db.get = AsyncMock(return_value=None)

    with (
        patch.object(A, "_deployed_semantics", AsyncMock(return_value=([], [], [], {}))),
        caplog.at_level(logging.WARNING, logger="src.prompt.assembler"),
    ):
        profiles = await A._load_model_profiles(
            db, PROJECT_ID, [MODEL_A, MODEL_B],
        )

    assert [p.id for p in profiles] == [MODEL_A]
    assert any(
        "Bug-10098" in rec.message
        and str(MODEL_B) in rec.message
        and "no deployed" in rec.message
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_execute_409_logs_router_body(caplog):
    import types

    db = AsyncMock()
    db.get = AsyncMock(
        return_value=types.SimpleNamespace(id=ALLOWED_MODEL, slug="test-model"),
    )
    meas_result = MagicMock()
    meas_result.all.return_value = [_measure_row()]
    db.execute = AsyncMock(return_value=meas_result)

    class _FakeResponse:
        status_code = 409
        text = '{"detail":"Model has no deployed version"}'

        def json(self):
            return {"detail": "Model has no deployed version"}

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            return _FakeResponse()

    with (
        patch("src.exec.query.httpx.AsyncClient", _FakeAsyncClient),
        caplog.at_level(logging.WARNING, logger="src.exec.query"),
        pytest.raises(QueryExecutionError) as exc,
    ):
        await execute_query(
            db, _call(), "jwt",
            allowed_model_ids={ALLOWED_MODEL},

        )

    assert "409" in str(exc.value)
    assert "no deployed version" in str(exc.value)
    assert any(
        "Bug-10098" in rec.message
        and "409" in rec.message
        and "no deployed version" in rec.message
        for rec in caplog.records
    )
