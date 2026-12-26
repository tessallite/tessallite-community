"""Typed service failures retain safe guidance across prompt and delivery paths.

Bug-12337 / Bug-12338 / Bug-15041: exercise real error producers and
persistence, then REST, fresh synchronous delivery, idempotent replay and
live/replayed SSE.
"""
from __future__ import annotations

import json
import time
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import BackgroundTasks

from shared.config.bootstrap import system_snapshot_get
from shared.config.query_wait import source_query_wait_seconds
from shared.error_sanitizer import SOURCE_QUERY_TIMED_OUT
from shared.llm.adapter import IncompleteResponse, LLMConfig, ProviderHTTPError
from src.api import conversations
from src.pipeline import (
    _run_describe_model_branch,
    _run_evaluate_kpi_branch,
    _run_preview_named_set_branch,
    persist_turn,
    run_turn,
)
from src.tools.spec import DescribeModelToolCall, EvaluateKpiToolCall, PreviewNamedSetToolCall
from .test_bug_8290_judge_pending_lifecycle import _cfg, _drain_events, _turn
from .test_plan_validation import _bundle
from src.sse.events import EventPublisher


_PRIVATE = "private_schema.fact /private/config provider-internal diagnostic"
_CASES = [
    ("llm_auth", "could not authenticate"),
    ("llm_sdk_auth", "could not authenticate"),
    ("llm_missing_key", "could not authenticate"),
    ("llm_model", "could not be found"),
    ("llm_rate", "rate-limited"),
    ("llm_timeout", "did not respond in time"),
    ("llm_incomplete", "reached its output limit"),
    ("llm_other", "currently unavailable"),
    ("catalogue", "model catalogue is temporarily unavailable"),
    ("catalogue_context", "model catalogue is temporarily unavailable"),
    ("definition_transport", "model service is temporarily unavailable"),
    ("definition_http", "model service could not check this definition"),
    ("definition_invalid_json", "model service could not check this definition"),
    ("definition_incomplete", "model service could not check this definition"),
    ("kpi_transport", "KPI evaluation service is temporarily unavailable"),
    ("kpi_wait", "stopped waiting for the query"),
    ("kpi_query_timeout", "exceeded its time limit"),
    ("kpi_http", "KPI could not be evaluated"),
    ("kpi_invalid_json", "KPI could not be evaluated"),
    ("kpi_failed_target", "KPI could not be evaluated"),
    ("kpi_degraded_composite", "KPI could not be evaluated"),
    ("named_set_transport", "named set preview service is temporarily unavailable"),
    ("named_set_wait", "stopped waiting for the query"),
    ("named_set_query_timeout", "exceeded its time limit"),
    ("named_set_http", "named set could not be previewed"),
    ("named_set_invalid_json", "named set could not be previewed"),
]


def _assert_longest_wait(timeout):
    """Bug-11757: the source, then the model service, then the assistant give up."""
    source_limit = system_snapshot_get("query.statement_timeout_seconds")
    assert source_limit < source_query_wait_seconds() < timeout


async def _failure_outcome(case, cfg, conv):
    if case == "llm_missing_key":
        # The real factory refuses an operator key the deployment no longer has.
        operator = LLMConfig(
            provider="openai", display_name="Operator", base_url=None, api_key=None,
            model_name="private-model", max_tokens=100, temperature=0, timeout_seconds=10,
            config={"use_operator": True},
        )
        with (
            patch("src.pipeline.assemble_prompt", AsyncMock(return_value=_bundle())),
            patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[operator])),
            patch("shared.llm.adapter._env_api_key", return_value=None),
            patch("src.pipeline.check_budget", AsyncMock(return_value=None)),
        ):
            return await run_turn(AsyncMock(), cfg, conv, "Retry revenue", "jwt")
    if case.startswith("llm_"):
        adapter = AsyncMock()
        sdk_auth = TimeoutError(_PRIVATE)
        sdk_auth.code = 401
        adapter.complete.side_effect = {
            "llm_sdk_auth": sdk_auth,
            "llm_auth": ProviderHTTPError(401, _PRIVATE),
            "llm_model": ProviderHTTPError(404, _PRIVATE),
            "llm_rate": ProviderHTTPError(429, _PRIVATE),
            "llm_timeout": httpx.ReadTimeout(_PRIVATE),
            "llm_incomplete": IncompleteResponse(),
            "llm_other": RuntimeError(f"generate reply: not found 429 {_PRIVATE}"),
        }[case]
        with (
            patch("src.pipeline.assemble_prompt", AsyncMock(return_value=_bundle())),
            patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[
                types.SimpleNamespace(provider="private-provider", model_name="private-model", timeout_seconds=30),
                types.SimpleNamespace(provider="private-backup", model_name="private-model", timeout_seconds=30),
            ])),
            patch("src.pipeline.build_adapter", return_value=adapter),
            patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a),
            patch("src.pipeline.check_budget", AsyncMock(return_value=None)),
        ):
            outcome = await run_turn(AsyncMock(), cfg, conv, "Retry revenue", "jwt")
            assert adapter.complete.await_count == (2 if case in {"llm_rate", "llm_timeout"} else 1)
            return outcome
    if case.startswith("catalogue"):
        from src.exec.model_surface import ExecutorSurfaceUnavailable

        bundle = _bundle()
        bundle.model_catalogue_deferred = True
        bundle.catalogue_model_ids = []
        with patch("src.pipeline.load_selectable_models", AsyncMock(side_effect=(
            ValueError(_PRIVATE) if case == "catalogue_context" else ExecutorSurfaceUnavailable([], [_PRIVATE])
        ))):
            return await _run_describe_model_branch(
                cfg, DescribeModelToolCall(model_id=str(uuid.uuid4()), answer="", topic="models"),
                "jwt", None, prompt_messages=None, llm_raw_response=None,
                model_persona_id=None, bundle=bundle, db=AsyncMock(),
            )
    client = AsyncMock()
    client.__aenter__.return_value = client
    if case.endswith("transport"):
        client.post.side_effect = httpx.ConnectError(_PRIVATE)
    elif case == "definition_incomplete":
        client.post.return_value = httpx.Response(200, json={
            "decision": "execute", "definition_name": _PRIVATE, "definition_kind": "measure",
        })
    elif case.endswith("_wait"):
        client.post.side_effect = httpx.ReadTimeout(_PRIVATE)
    elif case.endswith("_query_timeout"):
        # Bug-11757: the model service reports the source's time limit.
        reason = f"{SOURCE_QUERY_TIMED_OUT} {_PRIVATE}"
        client.post.return_value = httpx.Response(200, json=(
            {"evaluation_failed": True, "evaluation_failure_reason": reason}
            if case.startswith("kpi_") else {"items": [], "total_count": 0, "warnings": [reason]}
        ))
    elif case in {"kpi_failed_target", "kpi_degraded_composite"}:
        client.post.return_value = httpx.Response(200, json={
            "evaluation_failed": True,
            "evaluation_failure_reason": _PRIVATE,
            "formatted_value": "27.50",
            "status_label": "On Track",
            "composite_status": "degraded" if case.endswith("composite") else None,
        })
    else:
        client.post.return_value = httpx.Response(
            200 if case.endswith("invalid_json") else 503, text=_PRIVATE,
        )
    with patch("src.pipeline.httpx.AsyncClient", return_value=client) as http:
        if case.endswith("_wait"):
            http.side_effect = lambda timeout: _assert_longest_wait(timeout) or client
        if case.startswith("definition_"):
            # Bug-12423: real definition producer must persist a typed failure.
            return await _run_describe_model_branch(
                cfg, DescribeModelToolCall(
                    model_id=str(uuid.uuid4()), answer="",
                    question_pattern={
                        "id": "definition_metadata", "recipe_kind": "definition",
                        "slots": {"definition_id": "revenue", "model_scope": "sales"},
                    },
                ),
                "jwt", None, prompt_messages=None, llm_raw_response=None,
                model_persona_id=None,
            )
        if case.startswith("kpi_"):
            return await _run_evaluate_kpi_branch(
                cfg, EvaluateKpiToolCall(model_id=str(uuid.uuid4()), kpi_id=str(uuid.uuid4())), "jwt", None,
            )
        return await _run_preview_named_set_branch(
            cfg, PreviewNamedSetToolCall(model_id=str(uuid.uuid4()), named_set_id=str(uuid.uuid4())), "jwt", None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("case, expected", _CASES)
async def test_service_guidance_survives_every_delivery_path(case, expected):
    cfg = _cfg(judge_mode="off")
    cfg.brand_guidelines = cfg.disclosure_text = None
    cfg.daily_token_budget = cfg.daily_cost_budget_usd = 0
    cfg.safety_policy = ""
    from shared.tests.scoped_records import scoped_scalar

    conv = types.SimpleNamespace(
        id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None,
        pinned_model_id=None, caller_kind="tenant_user", caller_ref="u",
        deleted_at=None, model_personas={},
        requires_persona_reselection=False, title="Existing chat", last_active_at=None,
    )
    outcome = await _failure_outcome(case, cfg, conv)
    assert outcome.status == "error"
    assert expected in outcome.answer_text
    assert "private" not in outcome.answer_text
    assert outcome.guardrail_actions
    if case.startswith("kpi_"):
        assert outcome.rows_returned == 0
        assert outcome.result_sample is None
        assert "27.50" not in outcome.answer_text
        assert "On Track" not in outcome.answer_text

    turn = _turn("streaming")
    turn.conversation_id = conv.id
    db = AsyncMock()
    db.add = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = turn
    db.execute.return_value = result
    saved = await persist_turn(db, conv, 0, "Retry revenue", outcome, time.monotonic(), cfg)
    assert saved is turn and turn.status == "error"
    assert turn.guardrail_actions == outcome.guardrail_actions
    # The consumer must use metadata even if an old row contains diagnostics.
    turn.answer_text = _PRIVATE
    from src.prompt.assembler import _format_history

    history = _format_history([turn])
    assert expected in history and "private" not in history
    result.scalar_one_or_none.return_value = cfg
    result.scalars.return_value.all.return_value = [turn]

    async def get_row(model, _id, **_options):
        return turn if model.__name__ == "AgentTurn" else conv

    db.get.side_effect = get_row
    db.scalar = AsyncMock(side_effect=scoped_scalar(db))
    # Turn reads are selects scoped to the conversation (idempotent replay).
    turn_result = MagicMock()
    turn_result.scalar_one_or_none.return_value = turn
    turn_result.scalars.return_value.all.return_value = [turn]

    async def execute(stmt, *_args, **_kwargs):
        entity = stmt.column_descriptions[0].get("entity")
        return turn_result if getattr(entity, "__name__", "") == "AgentTurn" else result

    db.execute.side_effect = execute

    async def tenant_db(*_args, **_kwargs):
        yield db

    user = types.SimpleNamespace(
        tenant_id="t", user_id="u", role="member", is_embed=False, project_ids=None, raw_token="jwt",
    )
    reservation = types.SimpleNamespace(is_duplicate=False, existing_turn_id=turn.id, turn_index=0)
    live, replay = EventPublisher(), EventPublisher()
    with (
        patch.object(conversations, "get_tenant_db", tenant_db),
        patch.object(conversations, "_require_project_access_and_agent", AsyncMock(return_value=cfg)),
        patch.object(conversations, "_resolve_persona_name", AsyncMock(return_value=None)),
        patch.object(conversations, "_reserve_turn", AsyncMock(return_value=reservation)),
        patch.object(conversations, "run_turn", AsyncMock(return_value=outcome)) as run,
        patch.object(conversations, "persist_turn", AsyncMock(return_value=turn)),
        patch.object(conversations, "reconcile_budget_reservation", AsyncMock()),
        patch.object(conversations, "_emit_turn_webhook"),
    ):
        # REST reads and a fresh synchronous response run their real handlers.
        rows = await conversations.list_turns(cfg.project_id, conv.id, current_user=user)
        fresh = await conversations.send_message(
            cfg.project_id, conv.id, conversations.MessageSend(text="Retry revenue"),
            BackgroundTasks(), current_user=user, idempotency_key="same-key",
        )
        run.assert_awaited_once()
        run.reset_mock()
        reservation.is_duplicate = True
        duplicate = await conversations.send_message(
            cfg.project_id, conv.id, conversations.MessageSend(text="Retry revenue"),
            BackgroundTasks(), current_user=user, idempotency_key="same-key",
        )
        run.assert_not_awaited()
        await conversations._run_turn_into_publisher(
            tenant_id="t", project_id=cfg.project_id, conversation_id=conv.id,
            turn_index=0, user_message="Retry revenue", jwt_token="jwt",
            started=time.monotonic(), publisher=live,
            caller_owner=None,
        )
        await conversations._replay_turn_into_publisher(
            tenant_id="t", project_id=cfg.project_id, conversation_id=conv.id,
            turn_id=turn.id, publisher=replay,
            caller_owner=None,
        )
    live_events, replay_events = await _drain_events(live), await _drain_events(replay)
    assert [e["event"] for e in live_events] == ["turn.completed"]
    assert [e["event"] for e in replay_events] == ["turn.error"]
    assert (
        rows[0].answer_text == fresh.answer_text == duplicate.answer_text
        == live_events[0]["data"]["answer_text"]
        == replay_events[0]["data"]["detail"] == outcome.answer_text
    )
    assert "private" not in json.dumps(live_events + replay_events)
    assert turn.answer_text == _PRIVATE  # Rendering must not rewrite diagnostics.


@pytest.mark.asyncio
@pytest.mark.parametrize("actions, expected", [
    ([{"reason": "source_unavailable"}], "query service reported a problem"),
    ([], "internal error occurred"),
    ([{"reason": "unknown", "detail": _PRIVATE}], "internal error occurred"),
])
async def test_legacy_live_error_uses_same_safe_answer_as_replay(actions, expected):
    """Bug-12338: no producer changes can mask the live SSE bypass."""
    cfg = _cfg(judge_mode="off")
    conv = types.SimpleNamespace(id=uuid.uuid4(), project_id=cfg.project_id,
                                 persona_id=None, title="Existing chat", model_personas={})
    turn = _turn("error")
    turn.conversation_id = conv.id
    turn.answer_text, turn.guardrail_actions = _PRIVATE, actions
    outcome = types.SimpleNamespace(status="error", result_sample=None, result_row_count=0,
                                    result_meta=None, provider=None, calculation_steps=None)
    result = MagicMock()
    result.scalar_one_or_none.return_value = cfg
    from shared.tests.scoped_records import scoped_scalar

    db = AsyncMock()
    db.execute.return_value = result
    db.get.side_effect = lambda model, _id: turn if model.__name__ == "AgentTurn" else conv
    db.scalar = AsyncMock(side_effect=scoped_scalar(db))

    async def tenant_db(*_args):
        yield db

    live, replay = EventPublisher(), EventPublisher()
    with (
        patch.object(conversations, "get_tenant_db", tenant_db),
        patch.object(conversations, "run_turn", AsyncMock(return_value=outcome)),
        patch.object(conversations, "persist_turn", AsyncMock(return_value=turn)),
        patch.object(conversations, "reconcile_budget_reservation", AsyncMock()),
        patch.object(conversations, "_resolve_persona_name", AsyncMock(return_value=None)),
        patch.object(conversations, "_emit_turn_webhook"),
    ):
        await conversations._run_turn_into_publisher(
            "t", cfg.project_id, conv.id, 0, "Retry", "jwt", time.monotonic(), live,
            caller_owner=None,
        )
        await conversations._replay_turn_into_publisher("t", cfg.project_id, conv.id, turn.id, replay, caller_owner=None)
    live_events, replay_events = await _drain_events(live), await _drain_events(replay)
    assert [e["event"] for e in live_events] == ["turn.completed"]
    assert [e["event"] for e in replay_events] == ["turn.error"]
    answer = live_events[0]["data"]["answer_text"]
    assert expected in answer
    assert answer == replay_events[0]["data"]["detail"]
    assert "private" not in json.dumps(live_events + replay_events)
