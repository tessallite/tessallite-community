"""Behavior tests for the resumed agent-service remediation batch.

Canonical registry IDs: Bug-6008 (Bug-6009, Bug-6010, Bug-6011 respectively) —
the batch was originally dispatched as Bug-5951/5952/5956/5957 but those
numbers were reassigned to unrelated GPT-external-review findings by
concurrent agents before this batch landed; see
docs/execution/execution_issue-registry.md.

Covers:
  - Bug-6008: conversation endpoints call the project/model authorization
    check before doing any work, and propagate a denial.
  - Bug-6009: the chat response and SSE turn.completed event carry
    persona_id/persona_name.
  - Bug-6010: send_message() converts an LLM-provider timeout into a 503
    instead of a bare 500.
  - Bug-6011: _prior_turns_for_judge() applies a sliding window (both the
    in-memory result and the SQL LIMIT) instead of loading full history.
  - Bug-5957: diagnostic traces stripped from user-facing error responses.
  - Bug-5956: calendar alias grounding scoped to the current model.
  - Bug-5951/5952 extensions: the agent-service webhook dispatcher signs
    each retry attempt with a fresh timestamp and omits the signature
    header entirely when no valid (non-placeholder) signing secret is
    configured.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch as _patch

import httpx
import pytest
from fastapi import BackgroundTasks, HTTPException

from shared.db.models import Persona
from shared.tests.scoped_records import scoped_scalar  # model persona (project personas are retired)
from src.api.conversations import (
    MessageSend,
    _prior_turns_for_judge,
    _require_project_access_and_agent,
    send_message,
)
from .conftest import make_agent_config, make_judge_history_db, make_mock_db, make_turn


# ---------------------------------------------------------------------------
# Bug-6008 -- project/model authorization check
# ---------------------------------------------------------------------------


class TestConversationAuthorization:

    @pytest.mark.asyncio
    async def test_require_project_access_and_agent_calls_shared_rbac_check(self):
        """The wrapper must call the RBAC gate before checking the agent is
        enabled, with the caller's project_id and a viewer floor.

        Bug-8589 HALF A moved the delegate from the shared terminal
        ``ensure_project_model_access`` to the service's chat tier
        ``require_project_chat_access`` (which refuses a service principal by
        type, then delegates to that same terminal). The assertion is unchanged
        in intent — delegate first, with this project and a viewer floor — only
        the name of the delegate moved."""
        db = AsyncMock()
        project_id = uuid.uuid4()
        current_user = types.SimpleNamespace(
            user_id="user@example.com", tenant_id="t1", role="member",
        )
        cfg_row = make_agent_config(project_id=project_id)

        with (
            _patch(
                "src.api.conversations.require_project_chat_access",
                AsyncMock(),
            ) as ensure_mock,
            _patch(
                "src.api.conversations._require_agent_enabled",
                AsyncMock(return_value=cfg_row),
            ),
        ):
            result = await _require_project_access_and_agent(db, project_id, current_user)

        ensure_mock.assert_called_once()
        _, kwargs = ensure_mock.call_args
        assert kwargs["project_id"] == project_id
        assert kwargs["min_role"] == "viewer"
        assert result is cfg_row

    @pytest.mark.asyncio
    async def test_denial_propagates_and_agent_enabled_never_runs(self):
        """A 403 from the shared RBAC check must reach the caller, and the
        agent-enabled lookup must not run for a denied user (no leaking of
        whether the project has agent enabled to an unauthorized caller)."""
        db = AsyncMock()
        project_id = uuid.uuid4()
        current_user = types.SimpleNamespace(
            user_id="stranger@example.com", tenant_id="t1", role="member",
        )

        with (
            _patch(
                "src.api.conversations.require_project_chat_access",
                AsyncMock(side_effect=HTTPException(status_code=403, detail="Access denied")),
            ),
            _patch(
                "src.api.conversations._require_agent_enabled",
                AsyncMock(),
            ) as agent_enabled_mock,
        ):
            with pytest.raises(HTTPException) as exc_info:
                await _require_project_access_and_agent(db, project_id, current_user)

        assert exc_info.value.status_code == 403
        agent_enabled_mock.assert_not_called()


# ---------------------------------------------------------------------------
# Bug-6009 -- persona context surfaced on the chat response
# ---------------------------------------------------------------------------


class TestPersonaContextOnResponse:

    @pytest.mark.asyncio
    async def test_send_message_response_carries_persona_id_and_name(self):
        from src.pipeline import TurnOutcome

        project_id = uuid.uuid4()
        conversation_id = uuid.uuid4()
        turn_id = uuid.uuid4()
        persona_id = uuid.uuid4()

        cfg_row = make_agent_config(project_id=project_id)
        cfg_row.judge_mode = "async"  # avoid exercising the sync judge path
        cfg_row.show_thought_process = True
        cfg_row.show_semantic_query = True
        cfg_row.show_physical_query = True
        conv_obj = types.SimpleNamespace(
            id=conversation_id, project_id=project_id,
            persona_id=persona_id, last_active_at=None,
            pinned_model_id=None, model_personas={},
        )
        persona_obj = types.SimpleNamespace(id=persona_id, name="Finance Analyst")
        turn_obj = types.SimpleNamespace(
            id=turn_id, conversation_id=conversation_id, turn_index=0,
            user_message="Show revenue", answer_text="Revenue is 100",
            status="ok", latency_ms=50, llm_plan=None, thought_summary=None,
            semantic_query=None, routed_sql=None, route=None, citations=None,
            user_feedback=None, judge_verdict=None, judge_reasoning=None,
            judge_metrics=None, guardrail_actions=None,
            usage_input_tokens=10, usage_output_tokens=5, rendered_output=None,
        )
        outcome = TurnOutcome(
            status="ok", plan={"query": {"model_id": "m1"}},
            answer_text="Revenue is 100", result_sample=[{"revenue": 100}],
            semantic_query=None, routed_sql=None, route="source", rows_returned=1,
            guardrail_actions=[], result_row_count=1, provider="openai",
        )

        mock_db = make_mock_db()
        mock_db.get = AsyncMock(return_value=conv_obj)
        # The persona is resolved through a SCOPED SELECT, not ``db.get``: the
        # project predicate has to be in the query, because a stored persona_id
        # pointing at another project would otherwise return that project's
        # persona NAME on this response. ``db.get`` cannot carry a predicate.
        _default_result = mock_db.execute.return_value
        _persona_result = MagicMock()
        _persona_result.scalars.return_value.one_or_none.return_value = persona_obj

        async def _execute(stmt, *args, **kwargs):
            descriptions = getattr(stmt, "column_descriptions", None) or []
            entity = descriptions[0].get("entity") if descriptions else None
            if entity is Persona:
                return _persona_result
            return _default_result

        mock_db.execute = AsyncMock(side_effect=_execute)
        mock_db.scalar = AsyncMock(side_effect=scoped_scalar(mock_db, default=0))
        mock_db.refresh = AsyncMock()

        async def _gen(*a, **kw):
            yield mock_db

        current_user = types.SimpleNamespace(
            tenant_id="test-tenant", user_id=uuid.uuid4(), raw_token="fake-jwt",
            role="member", is_embed=False,
        )
        conv_obj.caller_kind = "tenant_user"
        conv_obj.caller_ref = str(current_user.user_id)
        bundle = types.SimpleNamespace(system="## TASK\nTest")
        background_tasks = BackgroundTasks()

        with (
            _patch("src.api.conversations.get_tenant_db", _gen),
            _patch(
                "src.api.conversations._require_project_access_and_agent",
                AsyncMock(return_value=cfg_row),
            ),
            _patch("src.api.conversations.run_turn", AsyncMock(return_value=outcome)),
            _patch("src.api.conversations.persist_turn", AsyncMock(return_value=turn_obj)),
            _patch("src.api.conversations._prior_turns_for_judge", AsyncMock(return_value=[])),
            _patch("src.prompt.assembler.assemble_prompt", AsyncMock(return_value=bundle)),
            _patch("src.api.conversations.dispatch_event", AsyncMock()),
            _patch("src.api.conversations._emit_turn_webhook"),
            _patch("src.api.conversations._judge_turn_background"),
        ):
            resp = await send_message(
                project_id=project_id,
                conversation_id=conversation_id,
                body=MessageSend(text="Show revenue"),
                background_tasks=background_tasks,
                current_user=current_user,
                idempotency_key=None,
            )
            # Direct endpoint calls must run the response callback that releases recovery capacity.
            await background_tasks()

        assert resp.persona_id == persona_id
        assert resp.persona_name == "Finance Analyst"
        assert resp.judge_pending is True
        from src.api.conversations import _redact_trace
        cfg_row.judge_mode = "off"
        assert _redact_trace(turn_obj, cfg_row).judge_pending is True
        turn_obj.judge_verdict = "warn"
        assert _redact_trace(turn_obj, cfg_row).judge_pending is False


# ---------------------------------------------------------------------------
# Bug-6010 -- LLM provider timeout returns 503, not 500
# ---------------------------------------------------------------------------


class TestLLMTimeoutHandling:

    @pytest.mark.asyncio
    async def test_send_message_returns_503_on_llm_timeout(self):
        project_id = uuid.uuid4()
        conversation_id = uuid.uuid4()

        cfg_row = make_agent_config(project_id=project_id)
        conv_obj = types.SimpleNamespace(
            id=conversation_id, project_id=project_id, persona_id=None,
            last_active_at=None, model_personas={},
        )

        mock_db = make_mock_db()
        mock_db.get = AsyncMock(return_value=conv_obj)
        mock_db.scalar = AsyncMock(side_effect=scoped_scalar(mock_db, default=-1))
        mock_db.rollback = AsyncMock()

        async def _gen(*a, **kw):
            yield mock_db

        current_user = types.SimpleNamespace(
            tenant_id="test-tenant", user_id=uuid.uuid4(), raw_token="fake-jwt",
            role="member", is_embed=False,
        )
        conv_obj.caller_kind = "tenant_user"
        conv_obj.caller_ref = str(current_user.user_id)

        with (
            _patch("src.api.conversations.get_tenant_db", _gen),
            _patch(
                "src.api.conversations._require_project_access_and_agent",
                AsyncMock(return_value=cfg_row),
            ),
            _patch(
                "src.api.conversations.run_turn",
                AsyncMock(side_effect=httpx.ReadTimeout("connection stalled")),
            ),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await send_message(
                    project_id=project_id,
                    conversation_id=conversation_id,
                    body=MessageSend(text="Show revenue"),
                    background_tasks=MagicMock(),
                    current_user=current_user,
                )

        assert exc_info.value.status_code == 503

    @pytest.mark.asyncio
    async def test_send_message_returns_500_on_non_timeout_error(self):
        """A non-timeout pipeline failure must still be a 500, not 503 --
        the timeout branch must not swallow unrelated errors."""
        project_id = uuid.uuid4()
        conversation_id = uuid.uuid4()

        cfg_row = make_agent_config(project_id=project_id)
        conv_obj = types.SimpleNamespace(
            id=conversation_id, project_id=project_id, persona_id=None,
            last_active_at=None, model_personas={},
        )

        mock_db = make_mock_db()
        mock_db.get = AsyncMock(return_value=conv_obj)
        mock_db.scalar = AsyncMock(side_effect=scoped_scalar(mock_db, default=-1))
        mock_db.rollback = AsyncMock()

        async def _gen(*a, **kw):
            yield mock_db

        current_user = types.SimpleNamespace(
            tenant_id="test-tenant", user_id=uuid.uuid4(), raw_token="fake-jwt",
            role="member", is_embed=False,
        )
        conv_obj.caller_kind = "tenant_user"
        conv_obj.caller_ref = str(current_user.user_id)

        with (
            _patch("src.api.conversations.get_tenant_db", _gen),
            _patch(
                "src.api.conversations._require_project_access_and_agent",
                AsyncMock(return_value=cfg_row),
            ),
            _patch(
                "src.api.conversations.run_turn",
                AsyncMock(side_effect=ValueError("bad plan shape: timeout field not found")),
            ),
        ):
            with pytest.raises(HTTPException) as exc_info:
                await send_message(
                    project_id=project_id,
                    conversation_id=conversation_id,
                    body=MessageSend(text="Show revenue"),
                    background_tasks=MagicMock(),
                    current_user=current_user,
                )

        assert exc_info.value.status_code == 500


# ---------------------------------------------------------------------------
# Bug-6011 -- bounded conversation history sent to the judge
# ---------------------------------------------------------------------------


class TestJudgeHistoryWindow:

    @pytest.mark.asyncio
    async def test_prior_turns_for_judge_applies_sliding_window(self):
        conversation_id = uuid.uuid4()
        # 30 turns exist, but the window is 5 -- only the most recent 5
        # should be reflected in the returned history.
        all_turns = [
            make_turn(conversation_id=conversation_id, turn_index=i,
                      user_message=f"q{i}", answer_text=f"a{i}")
            for i in range(30)
        ]
        for turn in all_turns:
            turn.semantic_query = {"tool": "describe_model"}
        db = make_judge_history_db(conversation_id, all_turns[-6:])

        history = await _prior_turns_for_judge(db, conversation_id, max_turns=5)

        # 5 turns * 2 messages (user + assistant) each = 10 entries.
        assert len(history) == 10
        assert history[0]["content"] == "q25"
        assert history[-1]["content"] == "a29"

    @pytest.mark.asyncio
    async def test_prior_turns_for_judge_excludes_current_turn(self):
        conversation_id = uuid.uuid4()
        exclude_id = uuid.uuid4()
        turns = [
            make_turn(conversation_id=conversation_id, turn_index=0,
                      user_message="q0", answer_text="a0"),
            types.SimpleNamespace(
                id=exclude_id, conversation_id=conversation_id, turn_index=1,
                user_message="q1-in-progress", answer_text=None,
            ),
        ]
        turns[0].semantic_query = {"tool": "describe_model"}

        db = make_judge_history_db(conversation_id, turns)

        history = await _prior_turns_for_judge(
            db, conversation_id, exclude_turn_id=exclude_id, max_turns=20,
        )

        assert history == [{"role": "user", "content": "q0"}, {"role": "assistant", "content": "a0"}]

    @pytest.mark.asyncio
    async def test_prior_turns_for_judge_bounds_the_sql_query(self):
        """Fetch the newest window with room for one excluded turn."""
        conversation_id = uuid.uuid4()

        db = make_judge_history_db(conversation_id, [])

        await _prior_turns_for_judge(db, conversation_id, max_turns=5)

        db.execute.assert_called_once()
        executed_stmt = db.execute.call_args[0][0]
        compiled = str(executed_stmt.compile(compile_kwargs={"literal_binds": True}))
        assert "ORDER BY" in compiled and "DESC" in compiled
        assert compiled.split("LIMIT")[-1].strip() == "6"


# ---------------------------------------------------------------------------
# Bug-5957 -- diagnostic traces stripped from user-facing error responses
# ---------------------------------------------------------------------------


class TestDiagnosticTraceStripping:
    """Bug-5957 -- error responses and SSE events must NOT expose internal
    diagnostic information (provider names, model names, API keys, stack
    traces, HTTP status codes from internal services)."""

    def test_narration_failure_does_not_expose_route_or_exception(self):
        """Failed narration must not leak route_type, row count, or the
        raw exception string to the user."""
        import inspect
        from src.pipeline import _run_turn as run_turn
        source = inspect.getsource(run_turn)
        assert "could not narrate the result: {exc}" not in source

    def test_sse_error_does_not_expose_raw_exception(self):
        """SSE turn.error events must not send str(exc) or type(exc).__name__
        to end users."""
        import inspect
        from src.api.conversations import _run_turn_into_publisher
        source = inspect.getsource(_run_turn_into_publisher)
        assert "detail=str(exc)" not in source
        assert "detail=f\"{type(exc).__name__}" not in source

    def test_placeholder_error_does_not_expose_exception_class(self):
        """Error placeholder rows stored in the DB must not contain the
        Python exception class name."""
        import inspect
        from src.api.conversations import send_message
        source = inspect.getsource(send_message)
        assert "Pipeline error: {type(exc).__name__}" not in source

    def test_kpi_error_does_not_expose_http_status_or_response(self):
        """KPI evaluation failure must not expose the internal HTTP status
        code or the internal service response body."""
        import inspect
        from src.pipeline import _run_evaluate_kpi_branch
        source = inspect.getsource(_run_evaluate_kpi_branch)
        assert "HTTP {resp.status_code}" not in source
        assert "Could not evaluate the KPI: {exc}" not in source

    def test_named_set_error_does_not_expose_http_details(self):
        """Named set preview failure must not expose HTTP status or
        internal service response body."""
        import inspect
        from src.pipeline import _run_preview_named_set_branch
        source = inspect.getsource(_run_preview_named_set_branch)
        assert "HTTP {resp.status_code}" not in source
        assert "Could not preview the named set: {exc}" not in source

    def test_aggregate_error_does_not_expose_optimizer_response(self):
        """Aggregate suggestion failure may relay a public optimizer refusal,
        but must not expose raw exceptions or internal diagnostics."""
        import inspect
        from src.pipeline import _run_suggest_aggregate_branch
        source = inspect.getsource(_run_suggest_aggregate_branch)
        assert "Failed to create aggregate: {error_detail}" not in source
        assert "Error contacting optimizer: {exc}" not in source

    def test_redact_trace_strips_private_diagnostics(self):
        from src.api.conversations import _redact_trace

        cfg = make_agent_config()
        cfg.show_thought_process = cfg.show_semantic_query = cfg.show_physical_query = True
        turn = make_turn()
        turn.status = "refused"
        turn.latency_ms = 1
        turn.guardrail_actions = [{"action": "warn", "detail": "internal error"}]
        turn.llm_plan = {
            "tool": "refuse", "reason": "tool_call_parse_error", "raw": "raw response",
            "detail": "parse error", "traceback": "private trace", "stack_trace": "stack",
        }

        response = _redact_trace(turn, cfg)
        assert response.llm_plan == {"tool": "refuse", "reason": "tool_call_parse_error"}
        assert response.guardrail_actions == [{"action": "warn"}]
        assert turn.llm_plan["raw"] == "raw response"
        assert turn.guardrail_actions[0]["detail"] == "internal error"

    def test_judge_reasoning_does_not_expose_raw_exception(self):
        """Judge fallback reasoning must not contain raw exception strings
        from provider errors."""
        import inspect
        from src.judge.judge import run_judge
        source = inspect.getsource(run_judge)
        assert "Judge LLM not configured: {exc}" not in source
        assert "Judge LLM API key missing: {exc}" not in source
        assert "Judge LLM call failed: {exc}" not in source


# ---------------------------------------------------------------------------
# Bug-5956 -- calendar alias grounding scoped to current model
# ---------------------------------------------------------------------------


class TestCalendarAliasScopedToModel:
    """Lane 14.3 replaces live calendar joins with deployed snapshot context."""

    def test_calendar_aliases_filters_by_deployed_model_tables(self):
        """Draft-only calendars and unrelated sources stay out of the prompt."""
        from src.derived.context import _calendar_aliases

        snapshot = {
            "tables": [{"source_id": "source-a", "calendar_table_id": "linked"}],
            "calendar_tables": [
                {"id": "a", "data_source_id": "source-a", "table_name": "calendar_a"},
                {"id": "linked", "data_source_id": "other", "table_name": "linked_cal"},
                {"id": "draft", "data_source_id": "source-b", "table_name": "draft_cal"},
            ],
        }
        assert [r["table_name"] for r in _calendar_aliases(snapshot)] == [
            "calendar_a", "linked_cal",
        ]

    def test_calendar_aliases_empty_without_deployed_tables(self):
        """The prior live-row tests pinned context before the owner changed it."""
        from src.derived.context import _calendar_aliases

        assert _calendar_aliases({"tables": [], "calendar_tables": [
            {"id": "draft", "data_source_id": "source-a", "table_name": "draft_cal"},
        ]}) == []


# ---------------------------------------------------------------------------
# Bug-5951/Bug-5952 extensions -- agent-service webhook dispatcher signing
# ---------------------------------------------------------------------------


def _make_webhook_cfg():
    return types.SimpleNamespace(
        enabled=True,
        webhook_url="https://example.com/hook",
        webhook_signing_secret=b"encrypted-bytes",
    )


def _mock_tenant_db_factory(cfg, dlq_sink: list | None = None):
    """Return an async-generator factory mimicking get_tenant_db.

    When *dlq_sink* is given, ``db.add``/``db.flush``/``db.commit`` are wired so a DLQ row
    written via ``_persist_dlq`` lands in the sink list instead of erroring
    on an unconfigured MagicMock. ``db.get`` also resolves against the sink
    (by id) so ``dlq_id``-targeted updates in ``_persist_dlq``/
    ``_resolve_dlq_row`` find the row they just wrote, mirroring how a real
    session would re-fetch it.
    """
    async def _gen(tenant_id):
        db = MagicMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = cfg
        db.execute = AsyncMock(return_value=result)
        if dlq_sink is not None:
            db.add = lambda row: dlq_sink.append(row)
            db.flush = AsyncMock()
            db.commit = AsyncMock()

            async def _get(model, row_id, **_kwargs):
                for row in dlq_sink:
                    if getattr(row, "id", None) == row_id:
                        return row
                return None

            db.get = AsyncMock(side_effect=_get)
        yield db
    return _gen


class TestWebhookSignatureFreshPerAttempt:
    """Bug-5952 extension -- dispatch_event must recompute the timestamp
    and HMAC signature for every retry attempt, not reuse the pre-loop
    values across the whole backoff schedule."""

    @pytest.mark.asyncio
    async def test_each_retry_attempt_gets_fresh_signature(self):
        from src.webhooks import dispatcher

        cfg = _make_webhook_cfg()
        post_calls: list[tuple[str, bytes]] = []
        # A retry waits only on a recorded entry, so the stub accepts it.
        dlq_sink: list = []

        async def fake_post_once(tenant_id, url, body, sig_header, event_type):
            post_calls.append((sig_header, body))
            # Fail the first two attempts with a retryable 500.
            if len(post_calls) < 3:
                return False, 500, "HTTP 500"
            return True, 200, None

        clock = {"now": 1_000_000}

        def fake_time():
            clock["now"] += 100  # each call advances the clock
            return clock["now"]

        with (
            _patch.object(dispatcher, "get_tenant_db", _mock_tenant_db_factory(cfg, dlq_sink)),
            _patch.object(dispatcher, "_decrypt_secret", return_value="a-real-strong-secret"),
            _patch.object(dispatcher, "_post_once", side_effect=fake_post_once),
            _patch.object(dispatcher.asyncio, "sleep", AsyncMock()),
            _patch.object(dispatcher.time, "time", side_effect=fake_time),
        ):
            await dispatcher.dispatch_event(
                "acme", uuid.uuid4(), "turn.completed", {"k": "v"},
            )

        assert len(post_calls) == 3
        headers = [h for h, _ in post_calls]
        # Every attempt must carry a signature...
        assert all(h.startswith("t=") for h in headers)
        # ...and each attempt's timestamp (and hence digest) must be fresh.
        timestamps = [h.split(",")[0] for h in headers]
        digests = [h.split("v1=")[1] for h in headers]
        assert len(set(timestamps)) == 3, f"stale timestamps reused: {timestamps}"
        assert len(set(digests)) == 3, f"stale digests reused: {digests}"
        # Round-3 fix: the body's emitted_at must equal the signature `t`
        # on every attempt (mirrors shared rebuild_signed_body, F-022-11).
        import json as json_mod
        for sig, body in post_calls:
            sig_ts = int(sig.split(",")[0].removeprefix("t="))
            assert json_mod.loads(body)["emitted_at"] == sig_ts, (
                f"body emitted_at diverges from signature t on attempt: {sig}"
            )


class TestWebhookUnsignedRefusedNotSent:
    """Bug-8349 (supersedes the Bug-5951 fail-open assertions below) -- an
    agent webhook with no valid signing secret must NEVER be transmitted.

    These two tests used to assert the OLD fail-open contract: dispatch_event
    computed an empty signature header and POSTed the payload anyway, and a
    2xx response was recorded as a successful delivery with no DLQ row. That
    is precisely the defect the shared/webhooks/dispatcher.py fix (Bug-8056)
    already closed for the platform-wide dispatcher; this agent-service
    dispatcher had drifted and still shipped the old rule. Per the failing
    test triage policy (CLAUDE.md case 2 -- the test asserted stale/wrong
    behaviour), these are corrected to assert the fixed, fail-closed
    contract: no HTTP attempt at all, and a DLQ row recording the refusal."""

    @pytest.mark.asyncio
    async def test_none_secret_never_posts_and_is_dlqd(self):
        from src.webhooks import dispatcher

        cfg = _make_webhook_cfg()
        dlq_sink: list = []
        post_calls: list = []

        async def fake_post_once(tenant_id, url, body, sig_header, event_type):
            post_calls.append(sig_header)
            return True, 200, None

        with (
            _patch.object(
                dispatcher, "get_tenant_db", _mock_tenant_db_factory(cfg, dlq_sink),
            ),
            _patch.object(dispatcher, "_decrypt_secret", return_value=None),
            _patch.object(dispatcher, "_post_once", side_effect=fake_post_once),
        ):
            await dispatcher.dispatch_event(
                "acme", uuid.uuid4(), "turn.completed", {"k": "v"},
            )

        assert post_calls == [], (
            "an unsigned webhook must never be POSTed, even with a 'send "
            f"empty sig header' fallback available -- got calls {post_calls}"
        )
        assert len(dlq_sink) == 1, "the refusal must be recorded to the DLQ"
        assert "signing secret" in (dlq_sink[0].last_error or "").lower()

    @pytest.mark.asyncio
    async def test_placeholder_secret_never_posts_and_is_dlqd(self):
        from src.webhooks import dispatcher

        cfg = _make_webhook_cfg()
        dlq_sink: list = []
        post_calls: list = []

        async def fake_post_once(tenant_id, url, body, sig_header, event_type):
            post_calls.append(sig_header)
            return True, 200, None

        with (
            _patch.object(
                dispatcher, "get_tenant_db", _mock_tenant_db_factory(cfg, dlq_sink),
            ),
            _patch.object(dispatcher, "_decrypt_secret", return_value="changeme"),
            _patch.object(dispatcher, "_post_once", side_effect=fake_post_once),
        ):
            await dispatcher.dispatch_event(
                "acme", uuid.uuid4(), "turn.completed", {"k": "v"},
            )

        assert post_calls == [], (
            "a placeholder secret must never be used for signing, and the "
            f"payload must never be sent unsigned either -- got {post_calls}"
        )
        assert len(dlq_sink) == 1, "the refusal must be recorded to the DLQ"
        assert "signing secret" in (dlq_sink[0].last_error or "").lower()

    @pytest.mark.asyncio
    async def test_post_once_omits_signature_header_when_unsigned(self):
        """Bug-7334 class (Bug-8349 R2 gate residual): _post_once now uses
        client.stream() instead of client.post() so a hostile receiver's
        response body is read in a bounded way. The mock provides an async
        context manager for the streaming response, matching the pattern in
        shared/webhooks/dispatcher.py's own equivalent test."""
        from src.webhooks import dispatcher

        captured_headers: dict = {}
        mock_resp = MagicMock(status_code=200)

        class FakeStream:
            async def __aenter__(self):
                return mock_resp

            async def __aexit__(self, *a):
                pass

        def _fake_stream(method, url, *, content, headers):
            captured_headers.update(headers)
            return FakeStream()

        mock_client = MagicMock()
        mock_client.stream = _fake_stream

        with _patch.object(dispatcher, "_shared_client", mock_client):
            ok, status, err = await dispatcher._post_once(
                "acme", "https://example.com/hook", b"{}", "", "turn.completed",
            )

        assert ok is True
        assert "X-Tessallite-Signature" not in captured_headers, (
            "unsigned POST must omit the signature header entirely"
        )
        assert captured_headers["X-Tessallite-Event"] == "turn.completed"

    @pytest.mark.asyncio
    async def test_post_once_includes_signature_header_when_signed(self):
        """Bug-7334 class — see test_post_once_omits_signature_header_when_
        unsigned above for why this mocks client.stream()."""
        from src.webhooks import dispatcher

        captured_headers: dict = {}
        mock_resp = MagicMock(status_code=200)

        class FakeStream:
            async def __aenter__(self):
                return mock_resp

            async def __aexit__(self, *a):
                pass

        def _fake_stream(method, url, *, content, headers):
            captured_headers.update(headers)
            return FakeStream()

        mock_client = MagicMock()
        mock_client.stream = _fake_stream

        with _patch.object(dispatcher, "_shared_client", mock_client):
            await dispatcher._post_once(
                "acme", "https://example.com/hook", b"{}", "t=1,v1=abc", "turn.completed",
            )

        assert captured_headers["X-Tessallite-Signature"] == "t=1,v1=abc"

    def test_signature_is_verifiable_hmac(self):
        """The signer must produce a receiver-verifiable HMAC-SHA256
        over '<ts>.<body>'."""
        import hashlib
        import hmac as hmac_mod
        from shared.webhooks.dispatcher import compute_signature

        secret = "a-real-strong-secret"
        body = b'{"event_type":"turn.completed"}'
        header = compute_signature(secret, 1234567890, body)
        expected = hmac_mod.new(
            secret.encode(), b"1234567890." + body, hashlib.sha256,
        ).hexdigest()
        assert header == f"t=1234567890,v1={expected}"
