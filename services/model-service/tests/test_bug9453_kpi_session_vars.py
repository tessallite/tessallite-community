"""Bug-9453: KPI evaluation honours the caller's model parameters.

An XMLA Execute's <Parameters> become ``app.<name>`` session variables on
every query of the Execute. The governed KPI evaluation (KPI cells in Excel)
had no way to receive them, so a parameter-scoped KPI resolved with the
model's defaults. Both evaluate routes now accept ``session_vars``; every
query the evaluation sends to the query router carries them; and a value
scoped by them is never read from or written to the shared KPI caches, nor
published to ``kpi_latest``.

Test escape: no route accepted parameters, so nothing exercised them.
Guard: this module (plus the gateway forwarding test). Tier: T2.
"""
from __future__ import annotations

import uuid
import copy
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlglot
from sqlglot import exp
from sqlglot.tokens import TokenType

from shared.schemas.pydantic_models import KPIEvaluateResponse
from src.api import kpis as kpis_mod

from .conftest import TEST_MODEL_ID, async_gen_from, make_mock_db
from .test_kpi_evaluate import PREFIX, _ScalarResult, _kpi, _measure, _model

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("kpi_effective_role", "preview_author")]

_VARS = {"app.region": "EU"}


def _single_kpi_db(kpi):
    model = _model()
    db = make_mock_db()

    async def side_get(cls, obj_id):
        if obj_id == kpi.id:
            return kpi
        if obj_id == TEST_MODEL_ID:
            return model
        return None

    db.get = AsyncMock(side_effect=side_get)
    return db


async def _evaluate(client, *, json=None, business_definition=None):
    kpi = _kpi(expression='measure("Revenue")')
    kpi.business_definition = business_definition
    db = _single_kpi_db(kpi)
    seen: list = []
    queries: list[str] = []

    async def mock_execute(model_id, query, bearer, timeout_s=30.0, **kwargs):
        seen.append(kpis_mod._kpi_session_vars.get())
        queries.append(query)
        return {"rows": [{"value": 10.0}], "cells": [{"value": 10.0}]}

    cache = MagicMock()
    cache.get.return_value = None
    with patch("src.api.kpis.get_tenant_db", async_gen_from(db)), \
         patch("src.api.kpis._execute_via_router", side_effect=mock_execute), \
         patch("src.api.kpis.resolve_served_filter_metadata", new_callable=AsyncMock, return_value=({"dimension-id": "region"}, {"dimension-id": "varchar"})), \
         patch("src.api.kpis._kpi_outer_cache_allowed", new_callable=AsyncMock, return_value=True), \
         patch("src.api.kpis.get_kpi_cache", return_value=cache):
        resp = await client.post(
            f"{PREFIX}/{kpi.id}/evaluate?deployed_only=false", json=json,
        )
    return resp, seen, cache, queries


@pytest.mark.asyncio
async def test_single_evaluate_scopes_every_query_by_the_parameters(client):
    resp, seen, cache, _ = await _evaluate(client, json={"session_vars": _VARS})

    assert resp.status_code == 200
    assert seen and all(v == _VARS for v in seen)
    # A parameter-scoped value never touches the shared cache.
    cache.get.assert_not_called()
    cache.put.assert_not_called()
    # The request scope ends with the request.
    assert kpis_mod._kpi_session_vars.get() is None


@pytest.mark.asyncio
async def test_single_evaluate_without_parameters_is_unchanged(client):
    resp, seen, cache, _ = await _evaluate(client)

    assert resp.status_code == 200
    assert seen and all(v is None for v in seen)
    cache.get.assert_called()


def _parameterized_definition():
    return {
        "filters": [{"dimension_id": "dimension-id", "operator": "eq",
                     "mode": "parameter", "parameter_name": "@region",
                     "default_value": "EMEA"}],
        "_compiled": {
            "filter_predicates": ['"region" = \'EMEA\''],
            "where_clause": '"region" = \'EMEA\'',
            "time_window_predicates": [],
        },
    }


@pytest.mark.asyncio
async def test_saved_parameter_filter_reaches_the_router_as_a_reference(client):
    definition = _parameterized_definition()
    before = copy.deepcopy(definition)
    response, seen, cache, queries = await _evaluate(
        client, json={"session_vars": _VARS}, business_definition=definition,
    )
    assert response.status_code == 200, response.text
    assert seen and all(value == _VARS for value in seen)
    assert queries
    for query in queries:
        tokens = sqlglot.Dialect.get_or_raise("postgres").tokenize(query)
        assert any(token.token_type == TokenType.PARAMETER and token.text == "@"
                   for token in tokens), "The router must receive a model parameter reference"
        parsed = sqlglot.parse_one(query, read="postgres")
        filters = list(parsed.find_all(exp.EQ))
        assert any(isinstance(f.expression, exp.Parameter) and f.this.name == "region" for f in filters)
        assert "EMEA" not in [literal.this for literal in parsed.find_all(exp.Literal)]
    assert definition == before
    cache.get.assert_not_called()
    cache.put.assert_not_called()


@pytest.mark.asyncio
async def test_parameter_scope_uses_deployed_dimension_identity_without_changing_the_snapshot():
    definition = _parameterized_definition()
    definition["_compiled"]["time_window_predicates"] = ['"day" >= CURRENT_DATE']
    before = copy.deepcopy(definition)
    token = kpis_mod._kpi_session_vars.set(_VARS)
    try:
        with patch("src.api.kpis.resolve_served_filter_metadata", new_callable=AsyncMock,
                   return_value=({"dimension-id": "served_region"}, {"dimension-id": "varchar"})):
            scope = await kpis_mod._business_scope_for_evaluation(make_mock_db(), _model(), definition)
    finally:
        kpis_mod._kpi_session_vars.reset(token)
    parsed = sqlglot.parse_one("SELECT 1 WHERE " + scope["where_clause"], read="postgres")
    equality = next(parsed.find_all(exp.EQ))
    assert equality.this.name == "served_region"
    assert isinstance(equality.expression, exp.Parameter)
    assert list(parsed.find_all(exp.CurrentDate))
    assert scope["time_window_predicates"] == before["_compiled"]["time_window_predicates"]
    assert definition == before


@pytest.mark.asyncio
@pytest.mark.parametrize("variables", [None, {}, {"app.other_parameter": "US"}])
async def test_unsupplied_kpi_parameters_keep_the_authored_snapshot_default(variables):
    definition = _parameterized_definition()
    token = kpis_mod._kpi_session_vars.set(variables)
    try:
        with patch("src.api.kpis.resolve_served_filter_metadata", new_callable=AsyncMock) as metadata:
            scope = await kpis_mod._business_scope_for_evaluation(make_mock_db(), _model(), definition)
        assert scope == definition["_compiled"]
        metadata.assert_not_awaited()
    finally:
        kpis_mod._kpi_session_vars.reset(token)


@pytest.mark.asyncio
async def test_batch_evaluate_carries_parameters_and_skips_cache_and_publication(client):
    kpi = _kpi(expression='measure("Revenue")')
    model = _model()
    db = make_mock_db()

    async def side_get(cls, obj_id):
        return model if obj_id == TEST_MODEL_ID else None

    db.get = AsyncMock(side_effect=side_get)
    db.execute = AsyncMock(side_effect=[
        _ScalarResult([_measure()]),
        _ScalarResult([kpi]),
    ])
    seen: list = []

    async def single(*_a, **_k):
        seen.append(kpis_mod._kpi_session_vars.get())
        return KPIEvaluateResponse(kpi_id=kpi.id, value=1.0)

    cache = MagicMock()
    cache.get.return_value = None
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.resolve_effective_persona", new_callable=AsyncMock, return_value=None),
        patch("src.api.kpis._kpi_outer_cache_allowed", new_callable=AsyncMock, return_value=True),
        patch("src.api.kpis._batch_get_measure_values", new_callable=AsyncMock, return_value={}),
        patch("src.api.kpis._evaluate_single_kpi", side_effect=single),
        patch("src.api.kpis.get_kpi_cache", return_value=cache),
        patch("src.api.kpis._upsert_kpi_latest_batch", new_callable=AsyncMock) as publish,
    ):
        resp = await client.post(
            f"{PREFIX}/evaluate-batch?deployed_only=false",
            json={"kpi_ids": [str(kpi.id)], "session_vars": _VARS},
        )

    assert resp.status_code == 200
    assert seen == [_VARS]
    cache.get.assert_not_called()
    cache.put.assert_not_called()
    publish.assert_not_called()
    assert kpis_mod._kpi_session_vars.get() is None


def test_batch_cache_predicate_refuses_parameter_scoped_requests():
    assert kpis_mod._batch_outer_cache_allowed_for_request(None, None, True) is True
    assert kpis_mod._batch_outer_cache_allowed_for_request(
        None, None, True, _VARS,
    ) is False


@pytest.mark.asyncio
async def test_router_hop_sends_the_parameters():
    sent: dict = {}

    import httpx

    class _Client:
        def __init__(self, **_k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

        async def post(self, url, json=None, headers=None):
            sent.update(json)
            return httpx.Response(200, json={"rows": []})

    token = kpis_mod._kpi_session_vars.set(dict(_VARS))
    try:
        with patch("httpx.AsyncClient", _Client):
            await kpis_mod._execute_via_router(uuid.uuid4(), "SELECT 1", "jwt")
    finally:
        kpis_mod._kpi_session_vars.reset(token)

    assert sent["session_vars"] == _VARS
    sent.clear()
    with patch("httpx.AsyncClient", _Client):
        await kpis_mod._execute_via_router(uuid.uuid4(), "SELECT 1", "jwt")
    assert "session_vars" not in sent
