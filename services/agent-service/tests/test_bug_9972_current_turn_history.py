"""Bug-9972 guards for reserved current-turn prompt history."""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.pipeline import judge_dispatch_mode, run_turn
from src.prompt.assembler import _conversation_history


def _history_db(turns):
    result = MagicMock()
    result.scalars.return_value.all.return_value = turns
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.mark.asyncio
async def test_Bug_9972_history_excludes_current_placeholder_and_keeps_prior_turn():
    conversation_id = uuid.uuid4()
    previous_id = uuid.uuid4()
    current_id = uuid.uuid4()
    previous = types.SimpleNamespace(
        id=previous_id,
        conversation_id=conversation_id,
        turn_index=0,
        user_message="Show revenue by account type",
        answer_text="The totals are ...",
    )
    current_placeholder = types.SimpleNamespace(
        id=current_id,
        conversation_id=conversation_id,
        turn_index=1,
        user_message="Which account type has processed the most money in 2026?",
        answer_text=None,
    )

    history = await _conversation_history(
        _history_db([previous, current_placeholder]),
        types.SimpleNamespace(id=conversation_id, ai_history_start_turn_index=0),
        exclude_turn_id=current_id,
    )

    assert [turn.id for turn in history] == [previous_id]
    assert history[0].user_message == "Show revenue by account type"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,status", [("clarify", "clarify"), ("refuse", "refused")])
@pytest.mark.parametrize("mode", ["sync", "async", "off"])
async def test_planner_reply_is_filtered_and_reviewed_without_replaying_current_turn(tool, status, mode):
    model_id = uuid.uuid4()
    turn_id = uuid.uuid4()
    bundle = types.SimpleNamespace(
        system="system",
        user="user",
        narration_system="narration",
        allow_list_model_ids=[model_id],
        model_profiles=[],
        persona_scopes=None,
        prior_questions=[],
        previous_plan=None,
    )
    assembler = AsyncMock(return_value=bundle)
    adapter = MagicMock()
    adapter.complete = AsyncMock(return_value=(
        '{"refuse":{"reason":"Hidden reason","message":"Hidden detail."}}'
        if tool == "refuse" else '{"clarify":{"question":"Hidden detail?"}}'
    ))
    publisher = AsyncMock()
    adapter.last_usage = {"input_tokens": 1, "output_tokens": 1}
    cfg = types.SimpleNamespace(
        project_id=uuid.uuid4(),
        judge_mode=mode, brand_guidelines="banned:Hidden", disclosure_text="Reviewed by project",
        safety_policy="",
        max_query_complexity=0,
        chart_type_selector="none",
        agent_output_format="plain",
    )
    conversation = types.SimpleNamespace(
        id=uuid.uuid4(), persona_id=None, pinned_model_id=None,
    )

    with patch("src.pipeline.assemble_prompt", assembler), \
         patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[
             types.SimpleNamespace(provider="test", model_name="planner", timeout_seconds=30)
         ])), \
         patch("src.pipeline.build_adapter", return_value=adapter), \
         patch("src.pipeline.RetryingAdapter", side_effect=lambda value: value), \
         patch("src.pipeline.check_budget", AsyncMock(return_value=None)):
        outcome = await run_turn(
            db=AsyncMock(),
            cfg=cfg,
            conversation=conversation,
            user_message="This test does not run a query.",
            jwt_token="token",
            turn_id=turn_id, publisher=publisher,
        )

    assert outcome.status == status
    assert "Hidden" not in outcome.answer_text + str(outcome.plan) + str(publisher.emit.await_args_list)
    assert "detail" in outcome.answer_text and outcome.answer_text.endswith("Reviewed by project")
    assert judge_dispatch_mode(cfg, outcome.status, outcome.diagnostics) == (None if mode == "off" else mode)
    assert assembler.await_args.kwargs["exclude_turn_id"] == turn_id
