"""Ad-hoc KPI previews use the router's persona bind before live evaluation."""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from shared.db.models import Measure
from src.api.kpis import _kpi_expression_binds_for_persona
from src.kpi_evaluator import EvaluationContext

from .conftest import (
    TEST_MODEL_ID, TEST_PROJECT_ID, async_gen_from, client, make_mock_db,
    make_model,
)


@pytest.mark.asyncio
async def test_dry_run_binds_the_compiled_statement_under_the_persona():
    model = make_model()
    measure = Measure(id=uuid.uuid4(), model_id=model.id, name="salary", default_agg="sum")
    ctx = EvaluationContext(kpi_id=uuid.uuid4(), kpi_name="preview")
    with patch("src.api.kpis.probe_binds", new=AsyncMock(return_value=False)) as bind:
        allowed = await _kpi_expression_binds_for_persona(
            'measure("salary")', model=model, bearer="token", persona_id="persona-1",
            measure_map={"salary": measure}, ctx=ctx, leg_kwargs={}, where_clause=None,
        )
    assert allowed is False
    assert bind.await_count == 1
    assert bind.await_args.kwargs["persona_id"] == "persona-1"
    assert '"salary"' in bind.await_args.kwargs["sql"]


@pytest.mark.asyncio
async def test_preview_denied_bind_never_executes_value(client):  # noqa: F811
    db = make_mock_db()
    measure = Measure(id=uuid.uuid4(), model_id=TEST_MODEL_ID, name="salary", default_agg="sum")
    result = types.SimpleNamespace(scalars=lambda: types.SimpleNamespace(all=lambda: [measure]))
    db.execute = AsyncMock(return_value=result)
    persona = types.SimpleNamespace(id=uuid.uuid4(), included_measure_ids=[str(measure.id)])
    url = f"/api/v1/projects/{TEST_PROJECT_ID}/models/{TEST_MODEL_ID}/kpis/evaluate-adhoc"
    with (
        patch("src.api.kpis.get_tenant_db", async_gen_from(db)),
        patch("src.api.kpis.ensure_model_in_project", new=AsyncMock(return_value=make_model())),
        patch("src.api.kpis.resolve_effective_persona", new=AsyncMock(return_value=persona)),
        patch("src.api.kpis.caller_has_role", new=AsyncMock(return_value=False)),
        patch("src.api.kpis._kpi_expression_binds_for_persona", new=AsyncMock(return_value=False)) as bind,
        patch("src.api.kpis._evaluate_expression_via_sql", new=AsyncMock()) as evaluate,
    ):
        response = await client.post(url, json={"expression": 'measure("salary")'})
    assert response.status_code == 403
    assert "persona" in response.json()["detail"]
    bind.assert_awaited_once()
    evaluate.assert_not_awaited()
