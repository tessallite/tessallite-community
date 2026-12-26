"""Query shape editor: config validation and shape endpoints."""
from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from src.api.agent_config import AgentConfigPatch, AgentConfigUpsert, _validate_query_shapes
from src.api.query_shapes import ShapeValidationRequest, _parse_review
from src.auth.middleware import CurrentUser, get_current_user
from src.main import app
from src.planning.matcher import load_default_registry_document

from .conftest import TEST_PROJECT_ID, TEST_TENANT, async_gen_from, make_mock_db


def test_schemas_accept_query_shapes_document():
    doc = load_default_registry_document()
    assert AgentConfigUpsert(query_shapes=doc).query_shapes == doc
    assert AgentConfigPatch(query_shapes=None).query_shapes is None


def test_validate_query_shapes_rejects_broken_document():
    doc = copy.deepcopy(load_default_registry_document())
    doc["families"]["guards"] = [e for e in doc["families"]["guards"] if e["id"] != "unsupported_no_values"]
    with pytest.raises(HTTPException) as exc:
        _validate_query_shapes(doc)
    assert exc.value.status_code == 422
    assert "unsupported_no_values" in str(exc.value.detail)


def test_validate_query_shapes_accepts_none_and_builtin():
    _validate_query_shapes(None)
    _validate_query_shapes(load_default_registry_document())


def test_parse_review_marks_error_findings_not_ok():
    out = _parse_review('{"ok": true, "findings": [{"entry_id": "x", "severity": "error", "message": "bad"}]}')
    assert out.ok is False
    assert out.findings[0].entry_id == "x"
    assert out.review_status == "completed"


def test_parse_review_handles_non_json():
    out = _parse_review("not json")
    assert out.ok is False
    assert out.findings == []
    assert out.review_status == "unavailable"


def _user():
    return CurrentUser(
        user_id="modeller@test.com",
        tenant_id=TEST_TENANT,
        email="modeller@test.com",
        role="tenant_admin",
    )


@pytest.mark.asyncio
async def test_get_default_shapes_returns_families():
    app.dependency_overrides[get_current_user] = _user
    try:
        with patch("src.api.query_shapes._require_project_viewer", AsyncMock()):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                resp = await client.get(
                    f"/api/v1/projects/{TEST_PROJECT_ID}/agent/shapes/defaults",
                )
        assert resp.status_code == 200, resp.text
        assert "families" in resp.json()
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def _agent_cfg(**overrides):
    values = dict(
        project_id=TEST_PROJECT_ID,
        daily_token_budget=0,
        daily_cost_budget_usd=0.0,
        answer_llm_config_id=None,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_validate_shapes_runs_llm_review():
    app.dependency_overrides[get_current_user] = _user
    db = make_mock_db()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=_agent_cfg())))
    adapter = AsyncMock()
    adapter.complete = AsyncMock(return_value='{"ok": true, "findings": []}')
    adapter.last_usage = {"input_tokens": 10, "output_tokens": 4}
    try:
        with (
            patch("src.api.query_shapes._require_project_modeller", AsyncMock()),
            patch("src.api.query_shapes.get_tenant_db", async_gen_from(db)),
            patch("src.api.query_shapes.resolve_agent_llm_config", AsyncMock(return_value=SimpleNamespace(provider="openai"))),
            patch("src.api.query_shapes.build_adapter", return_value=adapter),
            patch("src.api.query_shapes.record_turn_cost", AsyncMock()) as record_cost,
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                url = f"/api/v1/projects/{TEST_PROJECT_ID}/agent/shapes/validate"
                invalid = load_default_registry_document()
                invalid["families"]["category_breakdown"][0]["renderer_binding"]["chart"] = []
                rejected = await client.post(url, json={"registry": invalid})
                assert rejected.status_code == 200, rejected.text
                errors = rejected.json()
                assert errors["ok"] is False
                assert errors["review_status"] == "skipped"
                assert any("renderer_binding.chart" in error for error in errors["structural_errors"])
                adapter.complete.assert_not_awaited()
                resp = await client.post(
                    url,
                    json={"registry": load_default_registry_document()},
                )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        assert body["review_status"] == "completed"
        record_cost.assert_awaited_once()
        adapter.complete.assert_awaited_once()
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_validate_shapes_skips_llm_when_budget_refused():
    app.dependency_overrides[get_current_user] = _user
    db = make_mock_db()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=_agent_cfg())))
    adapter = AsyncMock()
    adapter.complete = AsyncMock(return_value='{"ok": true, "findings": []}')
    try:
        with (
            patch("src.api.query_shapes._require_project_modeller", AsyncMock()),
            patch("src.api.query_shapes.get_tenant_db", async_gen_from(db)),
            patch("src.api.query_shapes.check_budget", AsyncMock(return_value="daily_token_budget_exceeded")),
            patch("src.api.query_shapes.build_adapter", return_value=adapter),
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                resp = await client.post(
                    f"/api/v1/projects/{TEST_PROJECT_ID}/agent/shapes/validate",
                    json={"registry": load_default_registry_document()},
                )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["review_status"] == "unavailable"
        adapter.complete.assert_not_called()
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_validate_shapes_charges_a_billed_call_that_failed():
    from shared.llm.adapter import LLMAdapter, LLMConfig

    class _BilledEmptyAnswer(LLMAdapter):
        async def complete(self, system, user, on_thinking=None, response_json=False,
                           cache_system_prefix=False):
            self._begin_call()
            self._record_usage({"input_tokens": 300, "output_tokens": 64})
            raise ValueError("LLM returned empty content (finish_reason='length').")

        async def stream_complete(self, *args, **kwargs):  # pragma: no cover - unused
            yield ""

    adapter = _BilledEmptyAnswer(LLMConfig(
        provider="openai", display_name="openai", base_url=None, api_key="k",
        model_name="gpt-4o", max_tokens=64, temperature=0.0, timeout_seconds=30,
    ))
    app.dependency_overrides[get_current_user] = _user
    db = make_mock_db()
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=_agent_cfg())))
    try:
        with (
            patch("src.api.query_shapes._require_project_modeller", AsyncMock()),
            patch("src.api.query_shapes.get_tenant_db", async_gen_from(db)),
            patch("src.api.query_shapes.check_budget", AsyncMock(return_value=None)),
            patch("src.api.query_shapes.resolve_agent_llm_config", AsyncMock(return_value=SimpleNamespace(provider="openai"))),
            patch("src.api.query_shapes.build_adapter", return_value=adapter),
            patch("src.api.query_shapes.record_turn_cost", AsyncMock()) as record_cost,
        ):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                resp = await client.post(
                    f"/api/v1/projects/{TEST_PROJECT_ID}/agent/shapes/validate",
                    json={"registry": load_default_registry_document()},
                )
        assert resp.status_code == 200, resp.text
        assert resp.json()["review_status"] == "unavailable"
        charge = record_cost.await_args.kwargs
        assert (charge["input_tokens"], charge["output_tokens"]) == (300, 64)
        assert charge["cost_usd"] == pytest.approx(300 * 0.0025 / 1000 + 64 * 0.01 / 1000)
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_validate_request_rejects_oversized_registry(monkeypatch):
    monkeypatch.setattr("src.api.query_shapes.MAX_DOCUMENT_BYTES", 16)
    with pytest.raises(ValidationError, match="exceeds"):
        ShapeValidationRequest(registry={"families": {"x": [{"id": "too-large"}]}})


def test_shape_id_follows_semantic_query_visibility_and_pending_status():
    from types import SimpleNamespace
    from uuid import uuid4

    from src.api.conversations import _redact_trace

    def _turn(status="ok"):
        return SimpleNamespace(
            id=uuid4(),
            conversation_id=uuid4(),
            turn_index=0,
            user_message="revenue by region",
            answer_text="ok",
            status=status,
            latency_ms=1,
            llm_plan={"tool": "query"},
            thought_summary=None,
            semantic_query={"shape": {"shape_id": "ranking_top"}},
            routed_sql=None,
            route="source",
            citations=None,
            user_feedback=None,
            judge_verdict=None,
            judge_reasoning=None,
            judge_metrics=None,
            guardrail_actions=[],
            usage_input_tokens=0,
            usage_output_tokens=0,
            rendered_output=None,
            chart_type=None,
            calculation_steps=None,
            query_result_sample=None,
        )

    hidden = SimpleNamespace(show_thought_process=True, show_semantic_query=False, show_physical_query=True)
    assert _redact_trace(_turn(), hidden).shape_id is None

    pending_cfg = SimpleNamespace(show_thought_process=True, show_semantic_query=True, show_physical_query=True)
    assert _redact_trace(_turn("judge_pending"), pending_cfg).shape_id is None

    visible = SimpleNamespace(show_thought_process=True, show_semantic_query=True, show_physical_query=True)
    assert _redact_trace(_turn("ok"), visible).shape_id == "ranking_top"
