"""F-017-09: the KPI evaluate response tells the user WHICH engine produced the
value, so a Python fallback (the SQL compiler could not handle the expression)
is visible instead of a silent internal sentinel (charter C7).
"""
from __future__ import annotations

import uuid

import pytest

from shared.schemas.domains.governance_advanced import KPIEvaluateResponse
from src.api.kpis import _PYTHON_FALLBACK_REASON, _result_to_response
from src.kpi_evaluator import EvaluationResult

pytestmark = pytest.mark.unit


def test_response_defaults_to_sql_path():
    # The SQL success path builds KPIEvaluateResponse directly / via
    # _finalize_kpi_response, both of which default to the sql engine.
    resp = KPIEvaluateResponse(kpi_id=uuid.uuid4(), value=100.0)
    assert resp.evaluation_path == "sql"
    assert resp.fallback_reason is None


def test_python_fallback_converter_marks_python_path():
    result = EvaluationResult(kpi_id=uuid.uuid4(), value=42.0)
    resp = _result_to_response(result)
    assert resp.evaluation_path == "python"
    assert resp.fallback_reason == _PYTHON_FALLBACK_REASON
    # The value/visual fields still round-trip (no regression on the fallback).
    assert resp.value == 42.0


def test_converter_accepts_explicit_path_override():
    result = EvaluationResult(kpi_id=uuid.uuid4(), value=1.0)
    resp = _result_to_response(result, evaluation_path="refused", fallback_reason="guard")
    assert resp.evaluation_path == "refused"
    assert resp.fallback_reason == "guard"

@pytest.mark.asyncio
async def test_requested_kpi_context_reaches_every_leg_and_cannot_read_shared_history(monkeypatch):
    import json
    import httpx
    from fastapi import HTTPException
    from src.api import kpis
    scope = {"fact_group_id": str(uuid.uuid4()), "model_fact_groups": {"operand": str(uuid.uuid4())},
        "model_personas": {"operand": str(uuid.uuid4())}, "_field_surface": {"private": "not transport"}}
    model_id, persona_id = uuid.uuid4(), str(uuid.uuid4())
    requests = []
    def owner(request):
        requests.append((request, json.loads(request.content)))
        return httpx.Response(200, json={"rows": [{"value": 42.0}], "security_rules_applied": []})
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(owner), **kw))
    context = kpis._requested_kpi_scope(scope)
    await anext(context)
    try:
        for query in ["SELECT SUM(revenue) FROM sales", "SELECT SUM(target) FROM sales"]:
            answer = await kpis._execute_via_router(model_id, query, "current-bearer", persona_id=persona_id)
            assert answer["rows"][0]["value"] == 42.0
        assert not kpis._batch_outer_cache_allowed_for_request(None, None, True)
        for reader in [kpis.list_kpi_snapshots, kpis.get_trend_series, kpis.get_latest_kpi_snapshot]:
            with pytest.raises(HTTPException) as refused:
                await reader(project_id=uuid.uuid4(), model_id=model_id, kpi_id=uuid.uuid4(), current_user=None)
            assert refused.value.status_code == 409
    finally:
        await context.aclose()
    assert kpis._kpi_transport_scope() == {}
    assert kpis._batch_outer_cache_allowed_for_request(None, None, True)
    for request, body in requests:
        assert request.url.path.endswith("/execute")
        assert request.headers["authorization"] == "Bearer current-bearer"
        assert body["model_id"] == str(model_id) and body["persona_id"] == persona_id
        assert {key: body[key] for key in ["fact_group_id", "model_fact_groups", "model_personas"]} == {
            key: value for key, value in scope.items() if not key.startswith("_")}
        assert "_field_surface" not in body
    # Scope cleanup preserves ordinary scheduled/unscoped execution.
    await kpis._execute_via_router(model_id, "SELECT SUM(revenue) FROM sales", "current-bearer")
    assert "fact_group_id" not in requests[-1][1]

@pytest.mark.asyncio
@pytest.mark.parametrize("target_allowed", [True, False])
async def test_two_level_adhoc_reuses_compiler_and_probes_both_legs_with_group_only_scope(target_allowed):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock, patch
    import httpx
    from fastapi import HTTPException, Request
    from src.api import kpis
    from shared.db.models import Measure
    from shared.schemas.domains.governance_advanced import KPIAdhocRequest
    from .conftest import make_mock_db, async_gen_from, TEST_MODEL_ID, TEST_PROJECT_ID

    model = SimpleNamespace(id=TEST_MODEL_ID, slug="sales", fiscal_year_start_month=1,
                            deployed_version_id=uuid.uuid4(), deploy_epoch=1)
    measures = [Measure(id=uuid.uuid4(), model_id=model.id, name=name, default_agg="sum")
        for name in ("Revenue", "Goal")]
    time_id = uuid.uuid4()
    db = make_mock_db()
    db.get.return_value = SimpleNamespace(model_id=model.id, snapshot_json={
        "kpis": [],
        "dimensions": [{"id": str(time_id), "name": "order_date", "is_time_dim": True}],
    })
    measure_rows = MagicMock()
    measure_rows.scalars.return_value.all.return_value = measures
    deployment_row = MagicMock()
    deployment_row.one_or_none.return_value = (model.deployed_version_id, model.deploy_epoch)
    db.execute = AsyncMock(side_effect=[measure_rows, deployment_row])
    group, foreign, fp, fg = [str(uuid.uuid4()) for _ in range(4)]
    scope = {
        "fact_group_id": group, "model_personas": {foreign: fp}, "model_fact_groups": {foreign: fg},
        "_field_surface": {"deployed_version_id": str(model.deployed_version_id), "dimensions": [str(time_id)]},
    }
    requests = []
    def respond(request):
        body = json.loads(request.content)
        requests.append((request.url.path, body))
        assert body["fact_group_id"] == group
        assert body["model_personas"] == {foreign: fp}
        assert body["model_fact_groups"] == {foreign: fg}
        assert body.get("persona_id") is None
        if request.url.path.endswith("/explain"):
            if not target_allowed and "Goal" in body["raw_query"]:
                return httpx.Response(403, json={"detail": "Outside requested group"})
            return httpx.Response(200, json={})
        assert request.url.path.endswith("/execute")
        return httpx.Response(200, json={"rows": [{"value": 42.0}]})

    real_client = httpx.AsyncClient
    def router_client(*args, **kwargs):
        return real_client(*args, **kwargs, transport=httpx.MockTransport(respond))
    body = KPIAdhocRequest(expression='measure("Revenue")', target_expression='measure("Goal")',
        calc_agg_mode="aggregate_of_aggregate", inner_agg="sum", inner_grain="month", outer_agg="avg",
        time_dimension=str(time_id))
    contexts = []
    compile_owner = kpis.compile_expression
    def compile_current(expression, context):
        contexts.append(context)
        return compile_owner(expression, context)
    context = kpis._requested_kpi_scope(scope)
    await anext(context)
    try:
        with (
            patch("httpx.AsyncClient", router_client),
            patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
            patch("src.api.kpis.ensure_model_in_project", AsyncMock(return_value=model)),
            patch("src.api.kpis.resolve_effective_persona", AsyncMock(return_value=None)),
            patch("src.api.kpis.caller_has_role", AsyncMock(return_value=False)),
            patch("src.api.kpis.compile_expression", compile_current),
        ):
            call = kpis.evaluate_adhoc(TEST_PROJECT_ID, model.id, body,
                Request({"type": "http", "headers": []}), persona_id=None,
                current_user=SimpleNamespace(tenant_id="tenant", user_id="reader", raw_token="caller"))
            if target_allowed:
                answer = await call
                assert answer.value == 42.0
                assert answer.target == 42.0
                assert answer.evaluation_path == "sql"
            else:
                with pytest.raises(HTTPException) as refused:
                    await call
                assert refused.value.status_code == 403
                assert not any(path.endswith("/execute") for path, _ in requests)
    finally:
        await context.aclose()
    # The real compiler is exercised; guard its context rather than SQL spelling.
    assert contexts
    assert all((ctx.inner_agg, ctx.inner_grain, ctx.outer_agg) == ("sum", "month", "avg") for ctx in contexts)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["9007199254740993", "0.12345678901234567890123456789012345678", "9" * 310])
async def test_router_numeric_provenance_survives_every_scalar_reader(monkeypatch, raw):
    from decimal import Decimal
    from unittest.mock import AsyncMock
    import httpx
    from src.api import kpis
    from src.kpi_evaluator import EvaluationContext, MeasureValueProvider, evaluate_kpi
    from src.kpi_cache import KpiEvalCache

    def owner(request):
        import json
        query = json.loads(request.content)["raw_query"]
        alias = "m0" if " AS m0" in query else "value"
        return httpx.Response(200, content=('{"rows":[{"' + alias + '":' + raw + '}]}').encode())
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(owner), **kw))
    model_id = uuid.uuid4()
    expected = Decimal(raw)
    measure = await kpis._get_measure_value(model_id, "Revenue", "bearer", "sales")
    assert measure == expected
    batch = await kpis._batch_get_measure_values(model_id, ["Revenue"], "bearer", "sales", {})
    assert batch["Revenue"] == expected
    ctx = EvaluationContext(kpi_id=uuid.uuid4(), kpi_name="Exact")
    scalar = await kpis._evaluate_expression_via_sql('measure("Revenue")', model_id, "sales", "bearer", {}, ctx)
    assert scalar == expected
    # Decimal arithmetic must not inherit the process's 28-digit rounding.
    provider = MeasureValueProvider(get_measure_value=AsyncMock(return_value=expected))
    ctx = EvaluationContext(kpi_id=uuid.uuid4(), kpi_name="Exact", expression='measure("Revenue") * literal(1)')
    result = await evaluate_kpi(ctx, provider)
    response = kpis._result_to_response(result)
    assert response.model_dump(mode="json")["value_str"] == raw
    cache = KpiEvalCache()
    cache.put("tenant", model_id, ctx.kpi_id, response)
    assert cache.get("tenant", model_id, ctx.kpi_id).value_str == raw
    # A restricted result must clear the exact scalar along with its float twin.
    restricted = kpis._stamp_row_security_restriction(response, {kpis.ROW_SECURITY_DENY_ALL_RULE_ID})
    assert restricted.value is None and restricted.value_str is None
