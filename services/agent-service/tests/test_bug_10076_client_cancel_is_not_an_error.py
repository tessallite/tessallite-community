"""Interrupted and failed turns retain spend without assigning blame."""
from __future__ import annotations

import asyncio
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.llm.adapter import ProviderHTTPError
from src.api import conversations as conv_api
from src.pipeline import _accumulate_usage


def _cfg(enabled=True):
    return types.SimpleNamespace(
        project_id=uuid.uuid4(), enabled=enabled, judge_mode="async",
        daily_token_budget=0, daily_cost_budget_usd=0,
        answer_llm_config_id=uuid.uuid4(),
    )


def _placeholder():
    return types.SimpleNamespace(
        id=uuid.uuid4(), status="streaming", answer_text=None, latency_ms=0,
        usage_input_tokens=None, usage_output_tokens=None,
    )


def _adapter(provider, input_tokens, output_tokens):
    return types.SimpleNamespace(
        config=types.SimpleNamespace(provider=provider),
        last_usage={"input_tokens": input_tokens, "output_tokens": output_tokens},
    )


def _planner_call_then(exc):
    """A pipeline whose primary provider failed over to Google, which served
    the planner call, then ended with ``exc``."""
    async def run(**kwargs):
        _accumulate_usage(_adapter("google", 1200, 80), kwargs["usage_totals"])
        raise exc
    return run


def _assert_spend_recorded(cost, cfg, placeholder):
    assert (placeholder.usage_input_tokens, placeholder.usage_output_tokens) == (1200, 80)
    cost.assert_awaited_once()
    kwargs = cost.await_args.kwargs
    assert kwargs["turn_id"] == placeholder.id
    assert kwargs["project_id"] == cfg.project_id
    assert kwargs["llm_config_id"] == cfg.answer_llm_config_id
    # Costed at the rate of the provider that served the call, not the
    # ledger's unknown-provider fallback.
    assert kwargs["provider"] == "google"
    assert (kwargs["input_tokens"], kwargs["output_tokens"]) == (1200, 80)


def _sessions(cfg, conversation, placeholder):
    """The runner's session, then the fresh session that settles the turn."""
    from shared.tests.scoped_records import scoped_scalar

    cfg_result = MagicMock()
    cfg_result.scalar_one_or_none.return_value = cfg
    runner_db = AsyncMock()
    runner_db.execute = AsyncMock(return_value=cfg_result)
    runner_db.get = AsyncMock(return_value=conversation)
    runner_db.scalar = AsyncMock(side_effect=scoped_scalar(runner_db))
    turn_result = MagicMock()
    turn_result.scalar_one_or_none.return_value = placeholder
    recovery_db = AsyncMock()
    recovery_db.get = AsyncMock(return_value=conversation)
    recovery_db.scalar = AsyncMock(side_effect=scoped_scalar(recovery_db))
    # The reserved turn is locked for the write first, then the configuration is read.
    recovery_db.execute = AsyncMock(side_effect=[turn_result, cfg_result])
    sessions = iter([runner_db, recovery_db])

    async def _tenant_db(_tenant_id):
        yield next(sessions)

    return _tenant_db, runner_db, recovery_db


def _publisher():
    publisher = MagicMock()
    publisher.emit = AsyncMock()
    publisher.close = AsyncMock()
    return publisher


def _conversation(cfg):
    return types.SimpleNamespace(
        project_id=cfg.project_id, caller_ref=None, persona_id=None, title=None,
    )


async def _run(cfg, placeholder, publisher, tenant_db, run_turn):
    with patch.object(conv_api, "get_tenant_db", tenant_db), \
         patch.object(conv_api, "run_turn", run_turn), \
         patch.object(conv_api, "record_turn_cost", AsyncMock()) as cost, \
         patch.object(conv_api, "reconcile_budget_reservation", AsyncMock()):
        try:
            await conv_api._run_turn_into_publisher(
                tenant_id="t", project_id=cfg.project_id,
                conversation_id=uuid.uuid4(), turn_index=3,
                user_message="trend of base amount", jwt_token="jwt",
                started=0.0, publisher=publisher, turn_id=placeholder.id,
                caller_owner=None,
            )
        finally:
            publisher.cost = cost
    return cost


@pytest.mark.asyncio
async def test_disconnect_persists_interruption_and_spend():
    cfg = _cfg()
    placeholder = _placeholder()
    tenant_db, runner_db, recovery_db = _sessions(cfg, _conversation(cfg), placeholder)
    publisher = _publisher()

    with pytest.raises(asyncio.CancelledError):
        await _run(cfg, placeholder, publisher, tenant_db,
                   AsyncMock(side_effect=_planner_call_then(asyncio.CancelledError())))

    assert placeholder.status == "interrupted"
    assert "interrupted" in placeholder.answer_text and "ask again" in placeholder.answer_text
    assert "internal error" not in placeholder.answer_text.lower()
    # The failed request transaction is rolled back before the fresh session
    # writes the reserved turn, so it holds no lock the recovery waits on.
    runner_db.rollback.assert_awaited()
    recovery_db.commit.assert_awaited_once()
    # Nobody is listening: no turn.error event is written to the stream.
    assert not any(c.args[0] == "turn.error" for c in publisher.emit.await_args_list)
    publisher.close.assert_awaited_once()
    _assert_spend_recorded(publisher.cost, cfg, placeholder)


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "reason"), [
    (RuntimeError("private: timed out"), "pipeline_error"),
    (ProviderHTTPError(504, "private: not found"), "llm_timeout"),
    (ProviderHTTPError(401, "private: timeout"), "pipeline_error"),
])
async def test_a_real_failure_is_still_persisted_as_error(failure, reason):
    cfg = _cfg()
    placeholder = _placeholder()
    tenant_db, runner_db, recovery_db = _sessions(cfg, _conversation(cfg), placeholder)
    publisher = _publisher()

    await _run(cfg, placeholder, publisher, tenant_db,
               AsyncMock(side_effect=_planner_call_then(failure)))

    assert placeholder.status == "error"
    runner_db.rollback.assert_awaited()
    recovery_db.commit.assert_awaited_once()
    errors = [c.kwargs for c in publisher.emit.await_args_list if c.args[0] == "turn.error"]
    assert [error["reason"] for error in errors] == [reason]
    assert "private" not in errors[0]["detail"]
    _assert_spend_recorded(publisher.cost, cfg, placeholder)


@pytest.mark.asyncio
async def test_a_turn_refused_after_reservation_is_settled_without_spend():
    cfg = _cfg(enabled=False)
    placeholder = _placeholder()
    tenant_db, _runner_db, recovery_db = _sessions(cfg, _conversation(cfg), placeholder)
    publisher = _publisher()
    run_turn = AsyncMock()

    cost = await _run(cfg, placeholder, publisher, tenant_db, run_turn)

    run_turn.assert_not_awaited()
    assert placeholder.status == "error"
    assert "switched off" in placeholder.answer_text
    recovery_db.commit.assert_awaited_once()
    cost.assert_not_awaited()
    assert placeholder.usage_input_tokens is None
    errors = [c for c in publisher.emit.await_args_list if c.args[0] == "turn.error"]
    assert [c.kwargs["reason"] for c in errors] == ["agent_disabled"]


@pytest.mark.asyncio
async def test_a_turn_already_final_is_not_overwritten_by_a_late_failure():
    cfg = _cfg()
    final = _placeholder()
    final.status, final.answer_text = "ok", "Revenue is 100."
    tenant_db, _runner_db, recovery_db = _sessions(cfg, _conversation(cfg), final)
    publisher = _publisher()

    cost = await _run(cfg, final, publisher, tenant_db,
                      AsyncMock(side_effect=_planner_call_then(RuntimeError("late"))))

    assert (final.status, final.answer_text) == ("ok", "Revenue is 100.")
    recovery_db.commit.assert_not_awaited()
    cost.assert_not_awaited()
