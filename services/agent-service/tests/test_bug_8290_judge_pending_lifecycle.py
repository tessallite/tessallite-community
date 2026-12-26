"""Bug-8290 [SEC] — judge_pending turn lifecycle: a sync-mode answer turn must
be WITHHELD on every user-reachable read path until the sync judge clears it.

Test escape (the named Bug-8290 escape): in validated-first ("sync") judge mode
the answer turn was persisted status="ok" with the original answer_text BEFORE
run_judge executed, so during the judge window two user-reachable read paths
served the UNVETTED answer — (1) GET .../turns (list_turns/_redact_trace withheld
only status=="judge_blocked") and (2) an Idempotency-Key retry replayed the
persisted "ok" row. No existing test exercised either read path during the judge
step, so the leak escaped coverage.

Guard: sync answer turns are now committed in the non-releasable ``judge_pending``
state; _redact_trace/list_turns withhold answer_text + every answer-derived
artefact for judge_pending exactly as for judge_blocked; the idempotency replay
(_reserve_turn classification + _replay_turn_into_publisher) never serves a
judge_pending row's unvetted answer; the sync judge flips judge_pending -> ok
(release) on pass/warn or -> judge_blocked on block/unknown; ANY failure leaves
the durable row judge_pending = withheld (durable fail-closed, also closing the
Bug-6587 total-DB-outage residual). Each test below fails if the fix is reverted.

Tier: T1 (producer/consumer security contract — fail-closed answer exposure).
"""
from __future__ import annotations

import json
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch
from shared.tests.scoped_records import scoped_scalar

import pytest

from src.guardrails.block import apply_judge_block
from src.judge.judge import JudgeOutcome
from src.sse.events import EventPublisher, _END_SENTINEL

from .conftest import make_mock_db

SECRET_ANSWER = "Secret revenue for Acme is 4.2M and the CFO is resigning."


def _cfg(visibility: str = "transparent", judge_mode: str = "sync"):
    return types.SimpleNamespace(
        project_id=uuid.uuid4(),
        enabled=True,
        show_thought_process=True,
        show_semantic_query=True,
        show_physical_query=True,
        judge_block_visibility=visibility,
        judge_mode=judge_mode,
        judge_llm_config_id=None,
        answer_llm_config_id=None,
    )


def _recovery_reads(db, turn, cfg):
    """A recovery session: the turn is locked for the write first, then the
    project's configuration is read."""
    turn_result = MagicMock()
    turn_result.scalar_one_or_none.return_value = turn
    cfg_result = MagicMock()
    cfg_result.scalar_one_or_none.return_value = cfg
    reads = iter([turn_result])
    db.execute = AsyncMock(side_effect=lambda *a, **k: next(reads, cfg_result))


def _locked_turn_keys(db):
    """The reservation keys used to lock the turn."""
    locked = db.execute.await_args_list[0].args[0]
    return set(locked.compile().params.values())


def _turn(status: str = "judge_pending"):
    """A committed sync answer turn in the given status. Defaults to the
    pre-verdict ``judge_pending`` state Bug-8290 introduces."""
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        turn_index=0,
        user_message="What is revenue?",
        answer_text=SECRET_ANSWER,
        status=status,
        latency_ms=100,
        llm_plan={"tool": "query"},
        thought_summary="thinking about the secret",
        semantic_query={"model_id": "m", "shape": {"shape": "kpi"}},
        routed_sql="SELECT 1",
        route="source",
        citations=[{"id": "c1"}],
        user_feedback=None,
        judge_verdict=None,
        judge_reasoning=None,
        judge_metrics=None,
        guardrail_actions=[],
        usage_input_tokens=10,
        usage_output_tokens=10,
        rendered_output="<table><tr><td>4.2M</td></tr></table>",
        chart_type="kpi",
        calculation_steps=[{"step": 1, "description": "sum"}],
        query_result_sample=[{"revenue": 4200000}],
    )


async def _drain_events(publisher: EventPublisher) -> list[dict]:
    events: list[dict] = []
    while True:
        item = await publisher._queue.get()
        if item is _END_SENTINEL:
            return events
        events.append({"event": item.name, "data": item.data})


# ---------------------------------------------------------------------------
# (a) Read path 1 — list_turns / _redact_trace withholds a judge_pending turn
# ---------------------------------------------------------------------------


class TestRedactTraceWithholdsJudgePending:
    def test_pending_turn_answer_and_artifacts_withheld(self):
        """The single serialisation gate for the REST turn list must withhold
        the unvetted answer AND every answer-derived artefact for a pre-verdict
        judge_pending turn — exactly as it does for judge_blocked."""
        from src.api.conversations import _redact_trace

        cfg = _cfg()
        resp = _redact_trace(_turn("judge_pending"), cfg)

        assert resp.status == "judge_pending"
        # The unvetted answer itself is withheld; users receive only the
        # generic held-for-review/retry message (Bug-9024).
        assert resp.answer_text == (
            "This answer is being held for review. Please try again shortly."
        )
        # Answer-derived artefacts are all withheld, same as judge_blocked.
        assert resp.rendered_output is None
        assert resp.chart_type is None
        assert resp.calculation_steps is None
        assert resp.query_result_sample is None
        assert resp.citations is None
        assert resp.semantic_query is None
        assert resp.thought_summary is None
        # The whole serialised payload leaks none of the secret.
        assert SECRET_ANSWER not in resp.model_dump_json()

    def test_ok_turn_still_visible(self):
        """No over-redaction: a released (ok) turn still serves its answer, so
        the withhold is scoped to the pending window only."""
        from src.api.conversations import _redact_trace

        resp = _redact_trace(_turn("ok"), _cfg())
        assert resp.status == "ok"
        assert resp.answer_text == SECRET_ANSWER
        assert resp.query_result_sample == [{"revenue": 4200000}]

    @pytest.mark.asyncio
    async def test_list_turns_endpoint_withholds_pending_row(self):
        """End-to-end through the real list_turns handler: a conversation whose
        turn is judge_pending returns a row with no answer content."""
        from src.api import conversations

        cfg = _cfg()
        conv = types.SimpleNamespace(
            id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None,
            caller_kind="tenant_user", caller_ref="u", deleted_at=None, model_personas={},
        )
        pending = _turn("judge_pending")
        pending.conversation_id = conv.id

        db = MagicMock()
        turns_result = MagicMock()
        turns_result.scalars.return_value.all.return_value = [pending]
        db.execute = AsyncMock(return_value=turns_result)
        db.get = AsyncMock(return_value=conv)
        db.scalar = AsyncMock(side_effect=scoped_scalar(db))

        async def _gen(*a, **kw):
            yield db

        user = types.SimpleNamespace(
            tenant_id="t", user_id="u", role="member", is_embed=False, project_ids=None,
            raw_token="jwt",
        )
        with (
            patch.object(conversations, "get_tenant_db", _gen),
            patch.object(conversations, "_require_project_access_and_agent",
                         AsyncMock(return_value=cfg)),
            patch.object(conversations, "_resolve_persona_name",
                         AsyncMock(return_value=None)),
        ):
            rows = await conversations.list_turns(
                cfg.project_id, conv.id, current_user=user,
            )

        assert len(rows) == 1
        assert rows[0].status == "judge_pending"
        assert rows[0].answer_text == (
            "This answer is being held for review. Please try again shortly."
        )
        assert SECRET_ANSWER not in json.dumps(
            [r.model_dump() for r in rows], default=str
        )


# ---------------------------------------------------------------------------
# (a) Read path 2 — Idempotency-Key replay withholds a judge_pending turn
# ---------------------------------------------------------------------------


class TestIdempotencyReplayWithholdsJudgePending:
    @pytest.mark.asyncio
    async def test_f5_replay_preserves_typed_error_and_retry_terminal_event(self):
        from src.api import conversations

        cfg = _cfg()
        conv = types.SimpleNamespace(id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None)
        safe_message = (
            "The query service reported a problem and could not complete this request. "
            "The question may be fine. Please ask your administrator to investigate "
            "the query service."
        )
        failed = _turn("error")
        failed.conversation_id = conv.id
        failed.answer_text = safe_message
        failed.guardrail_actions = [{
            "layer": "exec", "action": "refuse", "reason": "query_service_error",
            "detail": "raw exception secret_schema.fct db.internal",
        }]
        db = MagicMock()
        cfg_result = MagicMock()
        cfg_result.scalar_one_or_none.return_value = cfg
        db.execute = AsyncMock(return_value=cfg_result)

        async def _get(model, _id):
            return failed if model.__name__ == "AgentTurn" else conv
        db.get = AsyncMock(side_effect=_get)
        db.scalar = AsyncMock(side_effect=scoped_scalar(db))

        async def _gen(*a, **kw):
            yield db

        publisher = EventPublisher()
        with patch.object(conversations, "get_tenant_db", _gen):
            await conversations._replay_turn_into_publisher(
                tenant_id="t", project_id=cfg.project_id, conversation_id=conv.id,
                turn_id=failed.id, publisher=publisher,
                caller_owner=None,
            )

        events = await _drain_events(publisher)
        assert len(events) == 1 and events[0]["event"] == "turn.error"
        assert events[0]["data"]["detail"] == safe_message
        assert events[0]["data"]["turn_id"] == str(failed.id)
        serialized = json.dumps(events, default=str)
        assert "secret_schema" not in serialized and "db.internal" not in serialized

    @pytest.mark.parametrize(
        "reason", ["source_cancelled", "router_wait_timeout", "router_query_timeout"]
    )
    @pytest.mark.asyncio
    async def test_replay_preserves_typed_timeout_diagnosis_without_raw_details(self, reason):
        from src.api import conversations
        from src.pipeline import _SOURCE_FAULT_ANSWERS

        cfg = _cfg()
        conv = types.SimpleNamespace(id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None)
        message = next(message for message, fault_reason in _SOURCE_FAULT_ANSWERS.values() if fault_reason == reason)
        failed = _turn("error")
        failed.conversation_id = conv.id
        failed.answer_text = message
        failed.guardrail_actions = [{"reason": reason, "detail": "private stack trace"}]
        db = MagicMock()
        cfg_result = MagicMock()
        cfg_result.scalar_one_or_none.return_value = cfg
        db.execute = AsyncMock(return_value=cfg_result)

        async def _get(model, _id):
            return failed if model.__name__ == "AgentTurn" else conv
        db.get = AsyncMock(side_effect=_get)
        db.scalar = AsyncMock(side_effect=scoped_scalar(db))

        async def _gen(*a, **kw):
            yield db

        publisher = EventPublisher()
        replay_query = AsyncMock()
        with patch.object(conversations, "get_tenant_db", _gen), patch.object(
            conversations, "run_turn", replay_query
        ):
            await conversations._replay_turn_into_publisher(
                tenant_id="t", project_id=cfg.project_id, conversation_id=conv.id,
                turn_id=failed.id, publisher=publisher,
                caller_owner=None,
            )
        events = await _drain_events(publisher)
        assert len(events) == 1 and events[0]["event"] == "turn.error"
        assert events[0]["data"]["detail"] == message
        assert "private stack trace" not in json.dumps(events, default=str)
        replay_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_replay_keeps_untyped_error_generic(self):
        from src.api import conversations

        cfg = _cfg()
        conv = types.SimpleNamespace(id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None)
        failed = _turn("error")
        failed.conversation_id = conv.id
        failed.answer_text = "raw exception secret_schema.fct db.internal"
        failed.guardrail_actions = [{"reason": "unexpected", "detail": "raw"}]
        db = MagicMock()
        cfg_result = MagicMock()
        cfg_result.scalar_one_or_none.return_value = cfg
        db.execute = AsyncMock(return_value=cfg_result)

        async def _get(model, _id):
            return failed if model.__name__ == "AgentTurn" else conv
        db.get = AsyncMock(side_effect=_get)
        db.scalar = AsyncMock(side_effect=scoped_scalar(db))

        async def _gen(*a, **kw):
            yield db

        publisher = EventPublisher()
        with patch.object(conversations, "get_tenant_db", _gen):
            await conversations._replay_turn_into_publisher(
                tenant_id="t", project_id=cfg.project_id, conversation_id=conv.id,
                turn_id=failed.id, publisher=publisher,
                caller_owner=None,
            )
        events = await _drain_events(publisher)
        assert len(events) == 1 and events[0]["event"] == "turn.error"
        assert "secret_schema" not in json.dumps(events, default=str)

    @pytest.mark.asyncio
    async def test_stream_replay_of_pending_turn_withholds_answer(self):
        """A retried stream POST whose keyed turn is still judge_pending (the
        in-flight original's verdict has not resolved) must NOT replay the
        unvetted answer over SSE: the emitted turn.completed carries no answer
        text and signals judge_pending so the client keeps waiting."""
        from src.api import conversations

        cfg = _cfg()
        conv = types.SimpleNamespace(
            id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None,
        )
        pending = _turn("judge_pending")
        pending.conversation_id = conv.id

        db = MagicMock()
        cfg_result = MagicMock()
        cfg_result.scalar_one_or_none.return_value = cfg
        db.execute = AsyncMock(return_value=cfg_result)

        async def _get(model, _id):
            return pending if model.__name__ == "AgentTurn" else conv
        db.get = AsyncMock(side_effect=_get)
        db.scalar = AsyncMock(side_effect=scoped_scalar(db))

        async def _gen(*a, **kw):
            yield db

        publisher = EventPublisher()
        with (
            patch.object(conversations, "get_tenant_db", _gen),
            patch.object(conversations, "_resolve_persona_name",
                         AsyncMock(return_value=None)),
        ):
            await conversations._replay_turn_into_publisher(
                tenant_id="t",
                project_id=cfg.project_id,
                conversation_id=conv.id,
                turn_id=pending.id,
                publisher=publisher,
                caller_owner=None,
            )

        events = await _drain_events(publisher)
        stream_text = json.dumps(events, default=str)
        assert SECRET_ANSWER not in stream_text, "replay leaked the unvetted answer"

        completed = [e for e in events if e["event"] == "turn.completed"]
        assert len(completed) == 1
        data = completed[0]["data"]
        assert data["status"] == "judge_pending"
        assert data["answer_text"] == (
            "This answer is being held for review. Please try again shortly."
        )
        assert data["judge_pending"] is True
        assert data["citations"] is None
        assert data["result_sample"] is None

    @pytest.mark.asyncio
    async def test_reserve_turn_does_not_classify_pending_as_streaming_reuse(self):
        """A judge_pending row is committed (not an in-flight streaming
        placeholder), so _reserve_turn must NOT reuse it as a live streaming
        row to re-run into — that would let a retry race/overwrite the
        in-flight original. It is returned as a duplicate whose replay is
        withheld by the redaction gate (asserted above)."""
        from src.api.conversations import _reserve_turn

        pending = _turn("judge_pending")
        existing_result = MagicMock()
        existing_result.scalar_one_or_none.return_value = pending
        db = MagicMock()
        db.execute = AsyncMock(return_value=existing_result)

        reservation = await _reserve_turn(
            db, pending.conversation_id,
            user_message="q", idempotency_key="key-1",
        )
        # Not treated as a live streaming reservation to re-run into.
        assert reservation.existing_status == "judge_pending"
        assert reservation.is_duplicate is True


# ---------------------------------------------------------------------------
# (b) Judge pass/warn RELEASES the answer (judge_pending -> ok, now visible)
# ---------------------------------------------------------------------------


class TestJudgeReleasesPendingTurn:
    @pytest.mark.parametrize("verdict", ["pass", "warn"])
    def test_pass_warn_flips_pending_to_ok_and_reveals_answer(self, verdict):
        """apply_judge_block on a cleared verdict releases a judge_pending row
        to ok; _redact_trace then serves the real answer."""
        from src.api.conversations import _redact_trace

        cfg = _cfg()
        turn = _turn("judge_pending")
        apply_judge_block(cfg, turn, JudgeOutcome(verdict=verdict, reasoning="", metrics={}))

        assert turn.status == "ok", "cleared verdict must release the pending row"
        assert turn.answer_text == SECRET_ANSWER

        resp = _redact_trace(turn, cfg)
        assert resp.status == "ok"
        assert resp.answer_text == SECRET_ANSWER

    def test_release_does_not_disturb_non_pending_status(self):
        """The release path is scoped to judge_pending: an async ok turn or a
        refused/error turn is never flipped by a cleared verdict."""
        cfg = _cfg()
        for status in ("ok", "refused", "error"):
            turn = _turn(status)
            apply_judge_block(cfg, turn, JudgeOutcome(verdict="pass", reasoning="", metrics={}))
            assert turn.status == status


# ---------------------------------------------------------------------------
# (c) Judge block/unknown -> judge_blocked withheld
# ---------------------------------------------------------------------------


class TestJudgeBlocksPendingTurn:
    @pytest.mark.parametrize("judge_mode", ["sync", "async", "off"])
    @pytest.mark.parametrize("verdict", ["fail", "unknown"])
    def test_block_and_unknown_flip_pending_to_blocked_and_withhold(self, verdict, judge_mode):
        """A fail or unvetted unknown verdict flips the pending row to
        judge_blocked and withholds the original answer. The row was held
        under validated-first delivery, so a judge mode changed since then
        does not release it."""
        from src.api.conversations import _redact_trace

        cfg = _cfg(judge_mode=judge_mode)
        turn = _turn("judge_pending")
        apply_judge_block(cfg, turn, JudgeOutcome(verdict=verdict, reasoning="", metrics={}))

        assert turn.status == "judge_blocked"
        assert turn.answer_text != SECRET_ANSWER
        assert turn.llm_plan["original_answer_blocked"] == SECRET_ANSWER

        resp = _redact_trace(turn, cfg)
        assert resp.status == "judge_blocked"
        assert SECRET_ANSWER not in resp.model_dump_json()


# ---------------------------------------------------------------------------
# (d) A judge-step FAILURE leaves the durable row judge_pending + withheld
#     (durable fail-closed — closes the Bug-6587 total-DB-outage residual)
# ---------------------------------------------------------------------------


class TestDurableFailClosedLeavesPending:
    @pytest.mark.asyncio
    async def test_total_db_outage_leaves_durable_row_pending_and_withheld(self):
        """When the sync-judge orchestration fails AND the fresh recovery
        session is also unusable (total DB outage), _fail_closed_judge_block
        must not raise and blocks the IN-MEMORY turn for the immediate caller.

        The durable-row guarantee comes from the row having been committed as
        judge_pending BEFORE the judge ran: on a total outage NO commit lands
        that could flip it to ok, so a later reader fetches judge_pending and
        the redaction gate withholds it — the unvetted answer is never durably
        released (Bug-6587 residual, closed by Bug-8290)."""
        from src.api import conversations
        from src.api.conversations import _fail_closed_judge_block, _redact_trace

        cfg = _cfg()
        # The IN-MEMORY caller turn the pipeline holds (a distinct object from
        # the committed DB row; on total outage its mutation is never persisted).
        caller_turn = _turn("judge_pending")

        caller_db = MagicMock()
        caller_db.rollback = AsyncMock(side_effect=RuntimeError("poisoned session"))

        async def _broken_session(tenant_id):
            raise RuntimeError("DB down")
            yield  # pragma: no cover

        with patch.object(conversations, "get_tenant_db", _broken_session):
            result, _served_cfg = await _fail_closed_judge_block(
                caller_db, "t", cfg.project_id, caller_turn.id,
                turn=caller_turn, cfg=cfg, conversation_id=caller_turn.conversation_id, caller_owner=None,
            )

        # The immediate caller's in-memory turn is withheld (no exception
        # raised, no unvetted answer returned).
        assert result.status == "judge_blocked"
        assert SECRET_ANSWER not in (result.answer_text or "")

        # The DURABLE row was committed judge_pending before the judge ran and
        # was never re-committed (total outage), so any later reader fetches a
        # judge_pending row that the redaction gate withholds. This is the
        # durable fail-closed property: no release to ok happened.
        durable_read = _redact_trace(_turn("judge_pending"), cfg)
        assert durable_read.status == "judge_pending"
        assert durable_read.answer_text == (
            "This answer is being held for review. Please try again shortly."
        )
        assert SECRET_ANSWER not in durable_read.model_dump_json()

    @pytest.mark.asyncio
    async def test_a_review_that_fails_midway_still_records_its_spend(self):
        """Bug-13564 — when the sync review fails after the judge and the
        repair call have run, the block records their spend on the fresh
        session, so the budget ledger counts what was paid for."""
        from src.api import conversations

        cfg = _cfg()
        cfg.answer_llm_config_id = uuid.uuid4()
        turn = _turn("judge_pending")
        judge_outcome = JudgeOutcome(
            verdict="fail", reasoning="r", metrics={}, repairable=True,
            usage_input_tokens=300, usage_output_tokens=20, provider="openai",
        )
        costs: list = []

        async def repair_fails_after_its_model_call(**kwargs):
            kwargs["cost_records"].append(conversations._model_call_cost(
                cfg.answer_llm_config_id, "anthropic", 500, 40,
            ))
            raise RuntimeError("repair step failed")

        caller_db = AsyncMock()
        with patch.object(conversations, "_repair_narration_after_sync_judge_fail",
                          AsyncMock(side_effect=repair_fails_after_its_model_call)):
            with pytest.raises(RuntimeError):
                await conversations._apply_sync_judge_to_turn(
                    db=caller_db, cfg=cfg, project_id=cfg.project_id, turn=turn,
                    outcome=_stream_outcome(), judge_outcome=judge_outcome,
                    system_prompt="s", narration_system_prompt="n",
                    user_message="q", sample_rows=None, conversation_history=[],
                    system_sections=None, grounding_matches=None, date_anchor=None,
                    cost_records=costs,
                )
        caller_db.commit.assert_not_awaited()

        fresh = _turn("judge_pending")
        fresh.id, fresh.conversation_id = turn.id, turn.conversation_id
        fresh_db = MagicMock()
        fresh_db.scalar = AsyncMock(return_value=types.SimpleNamespace(id=turn.conversation_id))
        _recovery_reads(fresh_db, fresh, cfg)
        fresh_db.scalars = AsyncMock(return_value=[])  # no ledger key stored yet
        fresh_db.commit = AsyncMock()
        fresh_db.refresh = AsyncMock()

        async def _fresh_session(_tenant_id):
            yield fresh_db

        with patch.object(conversations, "get_tenant_db", _fresh_session), \
             patch.object(conversations, "record_turn_cost", AsyncMock()) as cost:
            blocked, _served_cfg = await conversations._fail_closed_judge_block(
                caller_db, "t", cfg.project_id, turn.id, costs, turn=turn, cfg=cfg,
                conversation_id=turn.conversation_id, caller_owner=None,
            )

        assert blocked.status == "judge_blocked"
        recorded = [
            (c.kwargs["db"], c.kwargs["turn_id"], c.kwargs["input_tokens"], c.kwargs["output_tokens"])
            for c in cost.await_args_list
        ]
        assert recorded == [(fresh_db, turn.id, 300, 20), (fresh_db, turn.id, 500, 40)]
        assert [c.kwargs["entry_id"] for c in cost.await_args_list] == [
            item.entry_id for item in costs
        ]
        assert (blocked.usage_input_tokens, blocked.usage_output_tokens) == (10 + 800, 10 + 60)
        fresh_db.commit.assert_awaited_once()


    @pytest.mark.parametrize("recovery_judge_mode", ["sync", "async", "off"])
    @pytest.mark.asyncio
    async def test_stream_recovery_never_sends_the_held_answer(self, recovery_judge_mode):
        """A held turn whose review fails is blocked and the stream carries
        only the redacted answer, even when the project's judge mode changed
        while the review was running."""
        from src.api import conversations

        cfg = _cfg("transparent", judge_mode="sync")
        conv = types.SimpleNamespace(
            id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None,
            caller_ref="u", title="t", last_active_at=None, model_personas={},
        )
        turn = _turn("ok")
        turn.conversation_id = conv.id
        durable = _turn("judge_pending")
        durable.id, durable.conversation_id = turn.id, conv.id

        request_db = AsyncMock()
        cfg_result = MagicMock()
        cfg_result.scalar_one_or_none.return_value = cfg
        request_db.execute = AsyncMock(return_value=cfg_result)
        request_db.get = AsyncMock(return_value=conv)
        request_db.scalar = AsyncMock(side_effect=scoped_scalar(request_db))
        recovery_db = AsyncMock()
        recovery_db.get = AsyncMock(return_value=conv)
        recovery_db.scalar = AsyncMock(side_effect=scoped_scalar(recovery_db))
        changed_cfg = _cfg("transparent", judge_mode=recovery_judge_mode)
        changed_cfg.project_id = cfg.project_id
        _recovery_reads(recovery_db, durable, changed_cfg)
        sessions = iter([request_db, recovery_db])

        async def _gen(*a, **kw):
            yield next(sessions)

        publisher = EventPublisher()
        with (
            patch.object(conversations, "get_tenant_db", _gen),
            patch.object(conversations, "run_turn", AsyncMock(return_value=_stream_outcome())),
            patch.object(conversations, "persist_turn", AsyncMock(return_value=turn)),
            patch("src.prompt.assembler.assemble_prompt",
                  AsyncMock(return_value=types.SimpleNamespace(
                      system="sys", system_sections=[], grounding_matches="",
                      date_anchor=None,
                  ))),
            patch.object(conversations, "_prior_turns_for_judge", AsyncMock(return_value=[])),
            patch.object(conversations, "run_judge",
                         AsyncMock(side_effect=RuntimeError("judge orchestration failed"))),
            patch.object(conversations, "dispatch_event", AsyncMock()),
        ):
            await conversations._run_turn_into_publisher(
                tenant_id="t", project_id=cfg.project_id, conversation_id=conv.id,
                turn_index=0, user_message="What is revenue?", jwt_token="jwt",
                started=0.0, publisher=publisher,
                caller_owner=None,
            )
        events = await _drain_events(publisher)

        assert durable.status == "judge_blocked"
        recovery_db.commit.assert_awaited_once()
        assert [e["event"] for e in events] == ["turn.completed", "turn.judged"]
        for event in events:
            assert event["data"]["status"] == "judge_blocked"
            assert event["data"]["answer_text"] == durable.answer_text
        assert SECRET_ANSWER not in json.dumps(events, default=str)


    @pytest.mark.parametrize("recovery_judge_mode", ["sync", "async"])
    @pytest.mark.asyncio
    async def test_rest_recovery_never_returns_the_held_answer(self, recovery_judge_mode):
        """The synchronous REST send settles a held turn whose review failed by
        its id on a fresh session and returns it blocked, even when the
        project's judge mode changed while the review was running."""
        from src.api import conversations
        from src.auth.middleware import CurrentUser

        cfg = _cfg("transparent", judge_mode="sync")
        cfg.daily_token_budget = cfg.daily_cost_budget_usd = 0
        conv = types.SimpleNamespace(
            id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None,
            pinned_model_id=None, caller_ref="u", last_active_at=None,
            model_personas={},
        )
        turn = _turn("ok")
        turn.conversation_id = conv.id
        durable = _turn("judge_pending")
        durable.id, durable.conversation_id = turn.id, conv.id

        request_db = AsyncMock()
        request_db.get = AsyncMock(return_value=conv)
        request_db.scalar = AsyncMock(side_effect=scoped_scalar(request_db))
        recovery_db = AsyncMock()
        recovery_db.get = AsyncMock(return_value=conv)
        recovery_db.scalar = AsyncMock(side_effect=scoped_scalar(recovery_db))
        changed_cfg = _cfg("transparent", judge_mode=recovery_judge_mode)
        changed_cfg.project_id = cfg.project_id
        _recovery_reads(recovery_db, durable, changed_cfg)
        sessions = iter([request_db, recovery_db])

        async def _gen(*a, **kw):
            yield next(sessions)

        reservation = conversations._TurnReservation(
            turn_index=0, existing_turn_id=turn.id,
            existing_status="streaming", is_duplicate=False,
        )
        user = CurrentUser(
            user_id="u", tenant_id="t", email="u@example.com", role="tenant_admin",
        )
        with (
            patch.object(conversations, "get_tenant_db", _gen),
            patch.object(conversations, "_require_project_access_and_agent",
                         AsyncMock(return_value=cfg)),
            patch.object(conversations, "_reserve_turn", AsyncMock(return_value=reservation)),
            patch.object(conversations, "run_turn", AsyncMock(return_value=_stream_outcome())),
            patch.object(conversations, "persist_turn", AsyncMock(return_value=turn)),
            patch("src.prompt.assembler.assemble_prompt",
                  AsyncMock(return_value=types.SimpleNamespace(
                      system="sys", system_sections=[], grounding_matches="",
                      date_anchor=None,
                  ))),
            patch.object(conversations, "_prior_turns_for_judge", AsyncMock(return_value=[])),
            patch.object(conversations, "run_judge",
                         AsyncMock(side_effect=RuntimeError("judge orchestration failed"))),
            patch.object(conversations, "reserve_budget", AsyncMock(return_value=None)),
            patch.object(conversations, "reconcile_budget_reservation", AsyncMock()),
            patch.object(conversations, "_resolve_persona_name", AsyncMock(return_value=None)),
            patch.object(conversations, "dispatch_event", AsyncMock()),
        ):
            response = await conversations.send_message(
                cfg.project_id, conv.id, conversations.MessageSend(text="What is revenue?"),
                MagicMock(), current_user=user, idempotency_key=None,
            )

        assert _locked_turn_keys(recovery_db) == {turn.id, conv.id}
        recovery_db.commit.assert_awaited_once()
        assert durable.status == response.status == "judge_blocked"
        assert SECRET_ANSWER not in response.model_dump_json()


# ---------------------------------------------------------------------------
# PRODUCER contract — the two commit-before-judge sites MUST commit the answer
# turn as ``judge_pending`` BEFORE run_judge executes. Without this the
# redaction/replay gates above guard a status no row ever enters (dead code):
# reverting only the two ``turn.status = "judge_pending"`` producer lines would
# leave every read-path test green while BOTH leaks reopen. These tests spy the
# real db.commit ordering on the actual production paths (send_message and
# _run_turn_into_publisher), so they FAIL on a producer revert.
# ---------------------------------------------------------------------------


def _stream_outcome():
    return types.SimpleNamespace(
        status="ok",
        plan={"tool": "query"},
        answer_text=SECRET_ANSWER,
        result_sample=[{"revenue": 4200000}],
        result_row_count=1,
        result_meta=None,
        provider="anthropic",
        calculation_steps=None,
    )


class TestProducerCommitsJudgePendingBeforeVerdict:
    @pytest.mark.parametrize("verdict", ["pass", "warn", "fail", "unknown"])
    @pytest.mark.asyncio
    async def test_stream_path_commits_judge_pending_before_run_judge(self, verdict):
        """_run_turn_into_publisher must commit the answer turn as judge_pending
        (durable, non-releasable) BEFORE run_judge runs, then flip it to ok
        (pass/warn) or judge_blocked (fail/unknown) on the post-verdict commit."""
        from src.api import conversations

        cfg = _cfg("transparent", judge_mode="sync")
        conv = types.SimpleNamespace(
            id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None,
            caller_ref="u", title="t", last_active_at=None, model_personas={},
        )
        turn = _turn("ok")  # persist_turn returns an ok turn; producer must flip it
        turn.conversation_id = conv.id
        outcome = _stream_outcome()
        judge_outcome = JudgeOutcome(verdict=verdict, reasoning="r", metrics={})

        events_log: list[str] = []

        db = AsyncMock()
        cfg_result = MagicMock()
        cfg_result.scalar_one_or_none.return_value = cfg
        turn_result = MagicMock()
        turn_result.scalar_one_or_none.return_value = turn
        db.execute = AsyncMock(side_effect=[cfg_result, turn_result])
        db.get = AsyncMock(return_value=conv)
        db.scalar = AsyncMock(side_effect=scoped_scalar(db))
        db.refresh = AsyncMock()

        async def _commit_spy():
            # Record the turn status AT each commit, in order.
            events_log.append(f"commit:{turn.status}")
        db.commit = AsyncMock(side_effect=_commit_spy)

        async def _run_judge_spy(**kwargs):
            events_log.append(f"run_judge:{turn.status}")
            return judge_outcome

        async def _gen(*a, **kw):
            yield db

        publisher = EventPublisher()
        with (
            patch.object(conversations, "get_tenant_db", _gen),
            patch.object(conversations, "run_turn", AsyncMock(return_value=outcome)),
            patch.object(conversations, "persist_turn", AsyncMock(return_value=turn)),
            patch("src.prompt.assembler.assemble_prompt",
                  AsyncMock(return_value=types.SimpleNamespace(
                      system="sys",
                      system_sections=[("## PROJECT CONTEXT", "sys")],
                      grounding_matches="", date_anchor=None,
                  ))),
            patch.object(conversations, "run_judge", AsyncMock(side_effect=_run_judge_spy)),
            patch.object(conversations, "_prior_turns_for_judge", AsyncMock(return_value=[])),
            patch.object(conversations, "record_turn_cost", AsyncMock()),
            patch.object(conversations, "dispatch_event", AsyncMock()),
        ):
            await conversations._run_turn_into_publisher(
                tenant_id="t",
                project_id=cfg.project_id,
                conversation_id=conv.id,
                turn_index=0,
                user_message="What is revenue?",
                jwt_token="jwt",
                started=0.0,
                publisher=publisher,
                caller_owner=None,
            )
        await _drain_events(publisher)

        # First commit MUST be judge_pending (the pre-judge durable commit).
        assert events_log[0] == "commit:judge_pending", (
            f"first commit not judge_pending: {events_log}"
        )
        # run_judge MUST run while the durable row is still judge_pending.
        assert "run_judge:judge_pending" in events_log, (
            f"run_judge did not run against a judge_pending row: {events_log}"
        )
        # Ordering: the pending commit precedes run_judge.
        assert events_log.index("commit:judge_pending") < events_log.index(
            "run_judge:judge_pending"
        )
        # Terminal status per verdict.
        expected = "ok" if verdict in ("pass", "warn") else "judge_blocked"
        assert turn.status == expected

    @pytest.mark.parametrize("verdict", ["pass", "fail"])
    @pytest.mark.asyncio
    async def test_sync_rest_path_commits_judge_pending_before_run_judge(self, verdict):
        """send_message (sync REST) must ALSO commit the answer turn as
        judge_pending before run_judge, then release/block on the verdict."""
        from src.api import conversations
        from src.auth.middleware import CurrentUser

        cfg = _cfg("transparent", judge_mode="sync")
        cfg.daily_token_budget = 0
        cfg.daily_cost_budget_usd = 0
        conv = types.SimpleNamespace(
            id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None,
            pinned_model_id=None, caller_ref="u", last_active_at=None,
            model_personas={},
        )
        turn = _turn("ok")
        turn.conversation_id = conv.id
        outcome = _stream_outcome()
        judge_outcome = JudgeOutcome(verdict=verdict, reasoning="r", metrics={})

        events_log: list[str] = []

        from .conftest import make_mock_db

        db = make_mock_db()
        db.execute.return_value.scalar_one_or_none.return_value = turn
        db.get = AsyncMock(return_value=conv)
        db.scalar = AsyncMock(side_effect=scoped_scalar(db))
        locked = MagicMock()
        locked.scalar_one_or_none.return_value = turn
        db.execute = AsyncMock(return_value=locked)
        db.refresh = AsyncMock()

        async def _commit_spy():
            events_log.append(f"commit:{turn.status}")
        db.commit = AsyncMock(side_effect=_commit_spy)

        async def _run_judge_spy(**kwargs):
            events_log.append(f"run_judge:{turn.status}")
            return judge_outcome

        async def _gen(*a, **kw):
            yield db

        reservation = conversations._TurnReservation(
            turn_index=0, existing_turn_id=turn.id,
            existing_status="streaming", is_duplicate=False,
        )
        user = CurrentUser(
            user_id="u", tenant_id="t", email="u@example.com", role="tenant_admin",
        )
        body = conversations.MessageSend(text="What is revenue?")
        bg = MagicMock()
        bg.add_task = MagicMock()

        with (
            patch.object(conversations, "get_tenant_db", _gen),
            patch.object(conversations, "_require_project_access_and_agent",
                         AsyncMock(return_value=cfg)),
            patch.object(conversations, "_reserve_turn",
                         AsyncMock(return_value=reservation)),
            patch.object(conversations, "run_turn", AsyncMock(return_value=outcome)),
            patch.object(conversations, "persist_turn", AsyncMock(return_value=turn)),
            patch("src.prompt.assembler.assemble_prompt",
                  AsyncMock(return_value=types.SimpleNamespace(
                      system="sys",
                      system_sections=[("## PROJECT CONTEXT", "sys")],
                      grounding_matches="", date_anchor=None,
                  ))),
            patch.object(conversations, "run_judge", AsyncMock(side_effect=_run_judge_spy)),
            patch.object(conversations, "_prior_turns_for_judge", AsyncMock(return_value=[])),
            patch.object(conversations, "_repair_narration_after_sync_judge_fail",
                         AsyncMock(return_value=None)),
            patch.object(conversations, "record_turn_cost", AsyncMock()),
            patch.object(conversations, "reserve_budget", AsyncMock(return_value=None)),
            patch.object(conversations, "reconcile_budget_reservation", AsyncMock()),
            patch.object(conversations, "_resolve_persona_name", AsyncMock(return_value=None)),
            patch.object(conversations, "dispatch_event", AsyncMock()),
        ):
            await conversations.send_message(
                cfg.project_id, conv.id, body, bg,
                current_user=user, idempotency_key=None,
            )

        assert events_log[0] == "commit:judge_pending", (
            f"first REST commit not judge_pending: {events_log}"
        )
        assert "run_judge:judge_pending" in events_log
        assert events_log.index("commit:judge_pending") < events_log.index(
            "run_judge:judge_pending"
        )
        expected = "ok" if verdict == "pass" else "judge_blocked"
        assert turn.status == expected


class TestPersistedErrorNormalizationAcrossReplayPaths:
    @pytest.mark.parametrize("config_failure", [
        "not-an-absolute-url", "http://optimizer.invalid:badport", "no_llm_config",
    ])
    @pytest.mark.asyncio
    async def test_typed_configuration_failure_survives_persistence_rest_sync_and_sse(self, config_failure):
        import time

        from fastapi import BackgroundTasks
        from src.api import conversations
        from src.guardrails.refuse import render_refusal
        from src.pipeline import _run_suggest_aggregate_branch, persist_turn, run_turn
        from src.tools.spec import SuggestAggregateToolCall

        cfg = _cfg(judge_mode="off")
        cfg.brand_guidelines = None
        cfg.disclosure_text = None
        conv = types.SimpleNamespace(
            id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None,
            caller_kind="tenant_user", caller_ref="u", deleted_at=None, model_personas={},
            requires_persona_reselection=False,
        )
        call = SuggestAggregateToolCall(model_id="m", measures=["revenue"], dimensions=["region"], description="Improve performance")
        if config_failure == "no_llm_config":
            # F2: exercise the real scoped resolver and producer, without an
            # LLM provider. Only prompt assembly and DB I/O are isolated.
            missing_config = MagicMock()
            missing_config.scalar_one_or_none.return_value = None
            missing_config.scalars.return_value.all.return_value = []
            resolver_db = MagicMock()
            resolver_db.execute = AsyncMock(return_value=missing_config)
            bundle = types.SimpleNamespace(system="sys", user="user", allow_list_model_ids=["m"])
            with patch("src.pipeline.assemble_prompt", AsyncMock(return_value=bundle)):
                outcome = await run_turn(
                    resolver_db, cfg, conv, "What is revenue?", "token",
                )
            assert outcome.plan["reason"] == "no_llm_config"
            assert outcome.answer_text == render_refusal("no_llm_config").message
        else:
            # F4: real httpx URL validation; exception text is never public.
            with patch("src.pipeline.get_settings", return_value=types.SimpleNamespace(OPTIMIZER_URL=config_failure)):
                outcome = await _run_suggest_aggregate_branch(
                    cfg, call, "token", None, {"input": 0, "output": 0},
                )
        assert outcome.status == "error"
        expected_reason = "no_llm_config" if config_failure == "no_llm_config" else "optimizer_configuration"
        assert any(a.get("reason") == expected_reason for a in outcome.guardrail_actions)
        assert "not configured" in outcome.answer_text

        failed = _turn("streaming")
        failed.conversation_id = conv.id
        db = MagicMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = failed
        db.execute = AsyncMock(return_value=result)
        # Exercise the real persistence mapping into the reserved turn row.
        saved = await persist_turn(
            db, conv, 0, "Suggest an aggregate", outcome, time.monotonic(), cfg,
        )
        assert saved is failed and saved.status == "error"

        async def _get(model, _id, **_options):
            return failed if model.__name__ == "AgentTurn" else conv

        db.get = AsyncMock(side_effect=_get)
        db.scalar = AsyncMock(side_effect=scoped_scalar(db))
        result.scalar_one_or_none.return_value = cfg
        result.scalars.return_value.all.return_value = [failed]

        async def _execute_after_persist(statement):
            if "agent_turns.id =" in str(statement):
                scoped = MagicMock()
                scoped.scalar_one_or_none.return_value = failed
                return scoped
            return result

        db.execute = AsyncMock(side_effect=_execute_after_persist)

        async def _gen(*_args, **_kwargs):
            yield db

        user = types.SimpleNamespace(
            tenant_id="t", user_id="u", role="member", is_embed=False, project_ids=None, raw_token="jwt",
        )
        reservation = types.SimpleNamespace(is_duplicate=True, existing_turn_id=failed.id)
        publisher = EventPublisher()
        with (
            patch.object(conversations, "get_tenant_db", _gen),
            patch.object(conversations, "_require_project_access_and_agent", AsyncMock(return_value=cfg)),
            patch.object(conversations, "_resolve_persona_name", AsyncMock(return_value=None)),
            patch.object(conversations, "_reserve_turn", AsyncMock(return_value=reservation)),
            patch.object(conversations, "run_turn", AsyncMock()) as run_again,
        ):
            rows = await conversations.list_turns(cfg.project_id, conv.id, current_user=user)
            replay = await conversations.send_message(
                cfg.project_id, conv.id, conversations.MessageSend(text="Suggest an aggregate"),
                BackgroundTasks(), current_user=user, idempotency_key="same-key",
            )
            await conversations._replay_turn_into_publisher(
                tenant_id="t", project_id=cfg.project_id, conversation_id=conv.id,
                turn_id=failed.id, publisher=publisher,
                caller_owner=None,
            )
        run_again.assert_not_awaited()
        events = await _drain_events(publisher)
        assert len(events) == 1 and events[0]["event"] == "turn.error"
        assert rows[0].answer_text == replay.answer_text == events[0]["data"]["detail"] == outcome.answer_text
        assert "not-an-absolute-url" not in json.dumps(events)
        assert "http://optimizer.invalid:badport" not in json.dumps(events)

    def test_f2_configuration_replay_uses_only_the_typed_message(self):
        from src.api import conversations
        from src.guardrails.refuse import render_refusal

        failed = _turn("error")
        failed.answer_text = "private_config_diagnostic provider URL and credentials"
        failed.guardrail_actions = [{"reason": "no_llm_config", "detail": "private_config_diagnostic"}]
        response = conversations._redact_trace(failed, _cfg())
        assert response.answer_text == render_refusal("no_llm_config").message
        assert "private_config_diagnostic" not in json.dumps(response.model_dump(), default=str)

    @pytest.mark.asyncio
    async def test_f5_typed_error_without_answer_text_retains_safe_diagnosis(self):
        from src.api import conversations

        cfg = _cfg()
        failed = _turn("error")
        failed.answer_text = None
        failed.guardrail_actions = [{"reason": "router_wait_timeout"}]
        db = MagicMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = cfg
        db.execute = AsyncMock(return_value=result)
        conv = types.SimpleNamespace(id=failed.conversation_id, project_id=cfg.project_id)
        db.get = AsyncMock(side_effect=lambda model, _: failed if model is conversations.AgentTurn else conv)
        db.scalar = AsyncMock(side_effect=scoped_scalar(db))

        async def _gen(*_args, **_kwargs):
            yield db

        publisher = EventPublisher()
        with patch.object(conversations, "get_tenant_db", _gen):
            await conversations._replay_turn_into_publisher(
                tenant_id="t", project_id=cfg.project_id, conversation_id=failed.conversation_id,
                turn_id=failed.id, publisher=publisher,
                caller_owner=None,
            )
        events = await _drain_events(publisher)
        assert len(events) == 1 and events[0]["event"] == "turn.error"
        assert "I stopped waiting" in events[0]["data"]["detail"]

    @pytest.mark.asyncio
    async def test_legacy_error_has_same_safe_answer_for_rest_sync_and_sse(self):
        from src.api import conversations

        cfg = _cfg(judge_mode="async")
        conv = types.SimpleNamespace(
            id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None,
        )
        failed = _turn("error")
        failed.conversation_id = conv.id
        failed.answer_text = (
            "The source is temporarily unavailable (HTTP 503): "
            "secret_schema.fct db.internal"
        )
        failed.guardrail_actions = [{
            "reason": "source_unavailable",
            "detail": "private server diagnostic secret_schema.fct",
        }]

        # Both the ordinary turns endpoint and synchronous idempotency replay
        # serialize through _redact_trace; assert the shared public boundary.
        rest_answer = conversations._redact_trace(failed, cfg).answer_text
        sync_replay_answer = conversations._redact_trace(failed, cfg).answer_text
        assert rest_answer == sync_replay_answer
        assert rest_answer == (
            "The query service reported a problem and could not complete this request. "
            "The question may be fine. Please ask your administrator to investigate "
            "the query service."
        )
        assert "secret_schema" not in rest_answer and "HTTP 503" not in rest_answer

        db = MagicMock()
        cfg_result = MagicMock()
        cfg_result.scalar_one_or_none.return_value = cfg
        db.execute = AsyncMock(return_value=cfg_result)

        async def _get(model, _id):
            return failed if model.__name__ == "AgentTurn" else conv

        db.get = AsyncMock(side_effect=_get)
        db.scalar = AsyncMock(side_effect=scoped_scalar(db))

        async def _gen(*_args, **_kwargs):
            yield db

        publisher = EventPublisher()
        with patch.object(conversations, "get_tenant_db", _gen):
            await conversations._replay_turn_into_publisher(
                tenant_id="t", project_id=cfg.project_id,
                conversation_id=conv.id, turn_id=failed.id,
                publisher=publisher,
                caller_owner=None,
            )
        events = await _drain_events(publisher)
        assert len(events) == 1 and events[0]["event"] == "turn.error"
        sse_answer = events[0]["data"]["detail"]
        assert sse_answer == rest_answer
        assert "secret_schema" not in json.dumps(events, default=str)

    def test_unknown_persisted_error_remains_generic(self):
        from src.api import conversations

        failed = _turn("error")
        failed.answer_text = "raw secret_schema.fct db.internal"
        failed.guardrail_actions = [{"reason": "unrecognized", "detail": "private"}]
        answer = conversations._redact_trace(failed, _cfg()).answer_text
        assert answer == "An internal error occurred while processing your question. Please try again."
        assert "secret_schema" not in answer and "db.internal" not in answer


class TestSyncTurnSettlesAfterAFailedSave:
    """Every exit between the reservation and the committed answer leaves the
    reserved turn final: the request session is rolled back, and a fresh
    session settles the turn found by its reservation id."""

    @pytest.mark.parametrize("failure", ["answer_commit", "refresh_after_pending_commit"])
    @pytest.mark.asyncio
    async def test_reserved_turn_reaches_a_final_state(self, failure):
        from fastapi import HTTPException
        from src.api import conversations
        from src.auth.middleware import CurrentUser
        from src.pipeline import _accumulate_usage

        cfg = _cfg("transparent", judge_mode="sync")
        cfg.daily_token_budget = 0
        cfg.daily_cost_budget_usd = 0
        cfg.answer_llm_config_id = uuid.uuid4()
        conv = types.SimpleNamespace(
            id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None,
            pinned_model_id=None, caller_ref="u", last_active_at=None,
            model_personas={},
        )
        turn = _turn("ok")
        turn.conversation_id = conv.id

        async def answered(**kwargs):
            _accumulate_usage(types.SimpleNamespace(
                config=types.SimpleNamespace(provider="openai"),
                last_usage={"input_tokens": 900, "output_tokens": 70},
            ), kwargs["usage_totals"])
            return _stream_outcome()

        request_db = AsyncMock()
        request_db.get = AsyncMock(return_value=conv)
        request_db.scalar = AsyncMock(side_effect=scoped_scalar(request_db))
        # The durable row as the database holds it: the reservation stores no
        # spend yet, and the pending row was committed with the answer's spend.
        if failure == "answer_commit":
            request_db.commit = AsyncMock(side_effect=RuntimeError("commit failed"))
            durable = _turn("streaming")
            durable.usage_input_tokens = durable.usage_output_tokens = 0
        else:
            request_db.refresh = AsyncMock(side_effect=RuntimeError("connection reset"))
            durable = _turn("judge_pending")
            durable.usage_input_tokens, durable.usage_output_tokens = 900, 70
        durable.id = turn.id
        durable.conversation_id = conv.id
        fresh_db = AsyncMock()
        fresh_db.get = AsyncMock(return_value=conv)
        fresh_db.scalar = AsyncMock(side_effect=scoped_scalar(fresh_db))
        _recovery_reads(fresh_db, durable, cfg)
        sessions = iter([request_db, fresh_db])

        async def _gen(*a, **kw):
            yield next(sessions)

        reservation = conversations._TurnReservation(
            turn_index=0, existing_turn_id=turn.id,
            existing_status="streaming", is_duplicate=False,
        )
        user = CurrentUser(
            user_id="u", tenant_id="t", email="u@example.com", role="tenant_admin",
        )
        run_judge = AsyncMock()
        with (
            patch.object(conversations, "get_tenant_db", _gen),
            patch.object(conversations, "_require_project_access_and_agent",
                         AsyncMock(return_value=cfg)),
            patch.object(conversations, "_reserve_turn",
                         AsyncMock(return_value=reservation)),
            patch.object(conversations, "run_turn", AsyncMock(side_effect=answered)),
            patch.object(conversations, "persist_turn", AsyncMock(return_value=turn)),
            patch.object(conversations, "run_judge", run_judge),
            patch.object(conversations, "record_turn_cost", AsyncMock()) as cost,
            patch.object(conversations, "reserve_budget", AsyncMock(return_value=None)),
            patch.object(conversations, "reconcile_budget_reservation", AsyncMock()),
            patch.object(conversations, "dispatch_event", AsyncMock()),
        ):
            with pytest.raises(HTTPException) as raised:
                await conversations.send_message(
                    cfg.project_id, conv.id,
                    conversations.MessageSend(text="What is revenue?"),
                    MagicMock(), current_user=user, idempotency_key=None,
                )

        assert raised.value.status_code == 500
        request_db.rollback.assert_awaited()
        assert _locked_turn_keys(fresh_db) == {turn.id, conv.id, reservation.turn_index}
        fresh_db.commit.assert_awaited_once()
        run_judge.assert_not_awaited()
        if failure == "answer_commit":
            assert durable.status == "error"
            assert SECRET_ANSWER not in durable.answer_text
            assert (durable.usage_input_tokens, durable.usage_output_tokens) == (900, 70)
            cost.assert_awaited_once()
            kwargs = cost.await_args.kwargs
            assert (kwargs["db"], kwargs["turn_id"], kwargs["provider"]) == (fresh_db, turn.id, "openai")
            assert kwargs["llm_config_id"] == cfg.answer_llm_config_id
            assert (kwargs["input_tokens"], kwargs["output_tokens"]) == (900, 70)
        else:
            # The answer's spend was committed with the pending row; settling
            # only blocks the unreviewed answer and records nothing again.
            assert durable.status == "judge_blocked"
            assert durable.judge_verdict == "unknown"
            assert (durable.usage_input_tokens, durable.usage_output_tokens) == (900, 70)
            cost.assert_not_awaited()
            served = conversations._redact_trace(durable, cfg)
            assert SECRET_ANSWER not in served.model_dump_json()
