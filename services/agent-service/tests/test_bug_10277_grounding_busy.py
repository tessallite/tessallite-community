"""Bug-10277: a busy query-router is not an empty allow-list.

The query-router can be busy during catalogue lookups. During a burst every
grounding lookup returned 429; the agent dropped each model as if the caller
had no access and answered "This project's agent has no allow-listed models",
a false configuration message.

Test escape: grounding tests covered success, permission denial and pool
exhaustion, but never a transient status, and never checked that the lookups
identify themselves as internal service traffic.
Guard: a 429/5xx/transport failure raises ExecutorSurfaceUnavailable when the
caller asks for it (prompt assembly does), and the turn is refused as
"service_busy"; a 403 still drops the model fail-closed; every lookup carries
the verified internal header so the router does not charge it to the tenant.
Tier: T2.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from shared.middleware.internal_bypass import (
    INTERNAL_BYPASS_HEADER,
    is_internal_request_header,
)
from src.exec.model_surface import ExecutorSurfaceUnavailable, load_executor_surfaces
from src.guardrails.refuse import REFUSAL_REASONS, render_refusal

pytestmark = pytest.mark.executor_surface_real

MODEL_A = uuid.UUID("11111111-1111-1111-1111-111111111111")
MODEL_B = uuid.UUID("22222222-2222-2222-2222-222222222222")


def _responder(status_by_model: dict[uuid.UUID, int], seen_headers: list[dict]):
    async def _fake_get(self, url, **kwargs):
        seen_headers.append(dict(kwargs.get("headers") or {}))
        model_id = uuid.UUID(str(url).rstrip("/").split("/")[-2])
        status = status_by_model.get(model_id, 200)
        request = httpx.Request("GET", str(url))
        if status != 200:
            return httpx.Response(status, json={"detail": "x"}, request=request)
        body = {"measures": ["m1"], "dimensions": ["d1"],
                "hierarchies": [], "measure_names": ["revenue"],
                "dimension_names": ["region"]}
        return httpx.Response(200, json=body, request=request)
    return _fake_get


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503, 408])
async def test_transient_status_raises_when_requested(status):
    seen: list[dict] = []
    with patch.object(httpx.AsyncClient, "get", _responder({MODEL_A: status}, seen)):
        with pytest.raises(ExecutorSurfaceUnavailable) as exc:
            await load_executor_surfaces(
                [MODEL_A, MODEL_B], "jwt", raise_on_transient=True,
            )
    assert exc.value.model_ids == [MODEL_A]


@pytest.mark.asyncio
async def test_transient_status_drops_model_for_default_callers():
    """The model picker keeps listing only models it could verify."""
    seen: list[dict] = []
    with patch.object(httpx.AsyncClient, "get", _responder({MODEL_A: 429}, seen)):
        surfaces = await load_executor_surfaces([MODEL_A, MODEL_B], "jwt")
    assert set(surfaces) == {MODEL_B}


@pytest.mark.asyncio
async def test_permission_denial_still_drops_fail_closed():
    seen: list[dict] = []
    with patch.object(httpx.AsyncClient, "get", _responder({MODEL_A: 403}, seen)):
        surfaces = await load_executor_surfaces(
            [MODEL_A, MODEL_B], "jwt", raise_on_transient=True,
        )
    assert set(surfaces) == {MODEL_B}


@pytest.mark.asyncio
async def test_transport_error_is_transient():
    async def _boom(self, url, **kwargs):
        raise httpx.ConnectError("router down", request=httpx.Request("GET", str(url)))

    with patch.object(httpx.AsyncClient, "get", _boom):
        with pytest.raises(ExecutorSurfaceUnavailable):
            await load_executor_surfaces([MODEL_A], "jwt", raise_on_transient=True)


@pytest.mark.asyncio
async def test_timeout_is_transient_and_logs_its_type(caplog):
    """Bug-10098: a timeout's str() is empty; the log must still say why."""
    async def _slow(self, url, **kwargs):
        raise httpx.ReadTimeout("", request=httpx.Request("GET", str(url)))

    with patch.object(httpx.AsyncClient, "get", _slow), caplog.at_level("WARNING"):
        with pytest.raises(ExecutorSurfaceUnavailable) as exc:
            await load_executor_surfaces([MODEL_A], "jwt", raise_on_transient=True)
    assert exc.value.model_ids == [MODEL_A]
    assert exc.value.causes == ["ReadTimeout: "]
    assert "temporarily unavailable (ReadTimeout: )" in caplog.text


@pytest.mark.asyncio
async def test_lookups_carry_the_verified_internal_header_and_caller_bearer():
    seen: list[dict] = []
    with patch.object(httpx.AsyncClient, "get", _responder({}, seen)):
        await load_executor_surfaces([MODEL_A], "caller-jwt")
    assert seen
    for headers in seen:
        assert headers["Authorization"] == "Bearer caller-jwt"
        assert is_internal_request_header(headers[INTERNAL_BYPASS_HEADER])


def test_service_busy_is_a_registered_refusal_that_is_not_the_allow_list_message():
    assert "service_busy" in REFUSAL_REASONS
    busy = render_refusal("service_busy").message
    assert "allow-listed" not in busy
    assert "again" in busy


@pytest.mark.asyncio
async def test_pipeline_refuses_busy_grounding_as_service_busy_not_no_allow_list():
    from src import pipeline

    conversation = SimpleNamespace(
        id=uuid.uuid4(), model_personas={}, pinned_model_id=None,
    )
    cfg = SimpleNamespace(project_id=uuid.uuid4(), judge_mode="off")
    with (
        patch("src.api.model_personas.require_model_persona_conversation"),
        patch.object(
            pipeline, "scan_input_message",
            return_value=SimpleNamespace(ok=True, reason=None, matched_topic=None),
        ),
        patch.object(
            pipeline,
            "assemble_prompt",
            new=AsyncMock(side_effect=ExecutorSurfaceUnavailable([MODEL_A], ["429"])),
        ),
    ):
        outcome = await _run_until_grounding(pipeline, cfg, conversation)
    assert outcome.status == "refused"
    assert outcome.plan == {"tool": "refuse", "reason": "service_busy"}
    assert "allow-listed" not in outcome.answer_text


async def _run_until_grounding(pipeline, cfg, conversation):
    """Drive run_turn with every pre-grounding gate stubbed to pass."""
    passthrough = patch.multiple(
        pipeline,
        check_budget=AsyncMock(return_value=None),
        effective_shape_registry=lambda *_a, **_k: {},
        project_shape_document=lambda *_a, **_k: {},
    )
    with passthrough:
        return await pipeline.run_turn(
            db=AsyncMock(), cfg=cfg, conversation=conversation,
            user_message="show revenue by region", jwt_token="jwt",
        )
