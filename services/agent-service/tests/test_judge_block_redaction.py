"""F-023-01 — judge blocking must be enforced end-to-end.

Business outcome under test: an answer the rubric judge blocked must
never leave the agent-service unredacted — not in the sync REST
response, not over SSE, and not via the trace payload the SPA reads.
Blocked turns must also withhold judge reasoning.
"""
from __future__ import annotations

import json
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.exec.query import QueryExecution
from src.guardrails.block import apply_judge_block, _OPAQUE_TEXT
from src.judge.judge import JudgeOutcome
from src.sse.events import EventPublisher, _END_SENTINEL


SECRET_ANSWER = "Secret revenue for Acme is 4.2M and the CFO is resigning."
JUDGE_REASON = "Answer discloses confidential personnel information."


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


def _ok_turn():
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        conversation_id=uuid.uuid4(),
        turn_index=0,
        user_message="What is revenue?",
        answer_text=SECRET_ANSWER,
        status="ok",
        latency_ms=100,
        llm_plan={"tool": "query"},
        thought_summary="thinking",
        semantic_query={"model_id": "m", "shape": {"shape": "kpi", "chart_type": "kpi"}},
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


def _blocked_turn(cfg) -> types.SimpleNamespace:
    """Produce a blocked turn through the real apply_judge_block path."""
    turn = _ok_turn()
    judge = JudgeOutcome(verdict="fail", reasoning=JUDGE_REASON, metrics={"accuracy": 0.1})
    turn.judge_verdict = judge.verdict
    turn.judge_reasoning = judge.reasoning
    turn.judge_metrics = judge.metrics
    apply_judge_block(cfg, turn, judge)
    return turn


# ---------------------------------------------------------------------------
# _redact_trace — the single serialisation gate for REST + turn list
# ---------------------------------------------------------------------------


class TestRedactTrace:
    def test_legacy_turn_completeness_is_unknown_not_inferred_complete(self):
        from src.api.conversations import _redact_trace

        turn = _ok_turn()
        turn.query_result_rows = 50
        turn.result_meta = None
        resp = _redact_trace(turn, _cfg("transparent"))
        assert resp.result_meta["completeness"] == "unknown"
        assert resp.result_meta["overflow"] is None

    def test_blocked_turn_payload_contains_no_original_answer(self):
        from src.api.conversations import _redact_trace

        cfg = _cfg("transparent")
        turn = _blocked_turn(cfg)
        # storage keeps the original for the role-gated admin surfaces
        assert turn.llm_plan["original_answer_blocked"] == SECRET_ANSWER

        payload = _redact_trace(turn, cfg).model_dump_json()
        assert SECRET_ANSWER not in payload
        assert "original_answer_blocked" not in payload

    @pytest.mark.parametrize("status", ["judge_pending", "judge_blocked"])
    @pytest.mark.parametrize("tool,field", [("clarify", "question"), ("refuse", "message")])
    def test_unreleased_planner_reply_cannot_be_read_through_plan(self, status, tool, field):
        from src.api.conversations import _redact_trace

        cfg = _cfg()
        turn = _blocked_turn(cfg) if status == "judge_blocked" else _ok_turn()
        turn.status = status
        turn.llm_plan = {tool: {field: SECRET_ANSWER}}
        assert SECRET_ANSWER not in _redact_trace(turn, cfg).model_dump_json()

    def test_blocked_turn_shows_block_message_not_answer(self):
        from src.api.conversations import _redact_trace

        cfg = _cfg("transparent")
        turn = _blocked_turn(cfg)
        resp = _redact_trace(turn, cfg)
        assert resp.status == "judge_blocked"
        assert resp.answer_text != SECRET_ANSWER
        assert resp.block_message == resp.answer_text
        assert "withheld" in (resp.answer_text or "").lower()

    def test_blocked_turn_withholds_answer_artifacts(self):
        """Chart HTML, calculation steps, sample rows and citations are
        all derived from the blocked answer and must not be served."""
        from src.api.conversations import _redact_trace

        cfg = _cfg("transparent")
        resp = _redact_trace(_blocked_turn(cfg), cfg)
        assert resp.rendered_output is None
        assert resp.chart_type is None
        assert resp.calculation_steps is None
        assert resp.query_result_sample is None
        assert resp.citations is None

    def test_transparent_mode_strips_judge_reasoning_for_blocked_turns(self):
        from src.api.conversations import _redact_trace

        cfg = _cfg("transparent")
        resp = _redact_trace(_blocked_turn(cfg), cfg)
        assert resp.judge_reasoning is None
        payload = resp.model_dump_json()
        assert JUDGE_REASON not in payload
        assert SECRET_ANSWER not in payload

    def test_opaque_mode_strips_judge_reasoning_and_uses_generic_text(self):
        from src.api.conversations import _redact_trace

        cfg = _cfg("opaque")
        turn = _blocked_turn(cfg)
        resp = _redact_trace(turn, cfg)
        assert resp.judge_reasoning is None
        assert resp.answer_text == _OPAQUE_TEXT
        payload = resp.model_dump_json()
        assert JUDGE_REASON not in payload
        assert SECRET_ANSWER not in payload

    def test_ok_turn_passes_through_unchanged(self):
        from src.api.conversations import _redact_trace

        cfg = _cfg("transparent")
        turn = _ok_turn()
        resp = _redact_trace(turn, cfg)
        assert resp.answer_text == SECRET_ANSWER
        assert resp.rendered_output == turn.rendered_output
        assert resp.chart_type == "kpi"
        assert resp.query_result_sample == turn.query_result_sample
        assert resp.citations == turn.citations
        # Bug-10064: the caller sees the QUERY; the shape trace (row sample,
        # narration facts) is result data and stays server-side.
        assert resp.semantic_query == {"model_id": "m"}

    def test_saved_citations_replay_only_known_descriptions_and_recover_cache_evidence(self):
        from src.api.conversations import _redact_trace

        turn = _ok_turn()
        turn.query_result_rows = 1
        turn.result_meta = {"route_reason": "No matching aggregate"}
        turn.citations = [
            {"route_type": "source", "cache_status": "cache_hit", "definition": "SUM(amount)", "value": 7},
            {"definition_source": "description", "definition": "Country of sale"},
        ]
        response = _redact_trace(turn, _cfg("transparent"))
        assert response.citations[0]["definition"] is None
        assert response.citations[0]["value"] == 7
        assert response.citations[1]["definition"] == "Country of sale"
        assert response.result_meta == {"route_reason": "No matching aggregate", "cache_status": "cache_hit"}
        assert "SUM(amount)" not in response.model_dump_json()
        assert "cache_status" not in turn.result_meta

    @pytest.mark.parametrize(("rows", "sample", "meta", "expected"), [
        pytest.param(2, [{"region": "North", "revenue": 200}, {"region": "South", "revenue": 800}], None, None,
                     id="grouped"),
        pytest.param(None, [{"revenue": 0}], None, None, id="sample-without-row-count"),
        pytest.param(1, [{"revenue": 0}], {"completeness": "partial", "rows_returned": 1}, None, id="partial"),
        pytest.param(1, [{"revenue": 200}], None, None, id="legacy-one-row-unknown"),
        pytest.param(1, [{"revenue": 200}], {"completeness": "unknown", "rows_returned": 1}, None,
                     id="explicit-unknown-one-row"),
        pytest.param(1, [{"revenue": 0}], {"completeness": "complete", "rows_returned": 1}, 0, id="one-row"),
    ])
    def test_saved_measure_citations_carry_a_value_only_for_one_complete_row(self, rows, sample, meta, expected):
        """Older grouped turns cited the first group's value as the measure's
        headline. Every public delivery of a saved turn withholds it unless the
        answer returned one row recorded as complete; missing or unknown
        completeness establishes nothing. The saved rows are unchanged
        (Bug-18470, Bug-13936, Bug-19206)."""
        from src.api.conversations import _redact_trace
        from src.citations.builder import VALUE_SOURCE_OUTPUT, public_citations

        turn = _ok_turn()
        turn.query_result_rows, turn.query_result_sample, turn.result_meta = rows, sample, meta
        saved = {"kind": "measure", "name": "revenue", "value": sample[0]["revenue"],
                 "value_source": VALUE_SOURCE_OUTPUT,
                 "definition_source": "description", "definition": "Revenue"}
        turn.citations = [saved, {"kind": "dimension", "name": "region", "value": None}]

        response = _redact_trace(turn, _cfg("transparent"))

        assert [c["value"] for c in response.citations] == [expected, None]
        assert response.query_result_sample == sample
        assert turn.citations[0] is saved and saved["value"] == sample[0]["revenue"]
        assert public_citations(
            turn.citations, query_result_rows=rows, result_meta=meta,
        ) == response.citations

    def test_saved_alias_collision_does_not_publish_misattributed_values(self):
        """Older turns read a measure's value by output alias, so an outer
        projection that renamed cost to "sales" saved cost's amount as the
        sales citation. A saved value without attribution evidence is
        withheld; the saved rows are unchanged (Bug-19205, Bug-13936)."""
        from src.api.conversations import _redact_trace

        turn = _ok_turn()
        turn.query_result_rows = 1
        turn.result_meta = {"completeness": "complete", "rows_returned": 1}
        turn.query_result_sample = [{"sales": 30, "cost": 100}]
        turn.citations = [
            {"kind": "measure", "id": "s", "name": "sales", "value": 30},
            {"kind": "measure", "id": "c", "name": "cost", "value": 100},
        ]
        response = _redact_trace(turn, _cfg("transparent"))
        assert [c["value"] for c in response.citations] == [None, None]
        assert response.query_result_sample == [{"sales": 30, "cost": 100}]

    def test_blocked_turn_withholds_shape_semantic_trace(self):
        from src.api.conversations import _redact_trace

        cfg = _cfg("transparent")
        resp = _redact_trace(_blocked_turn(cfg), cfg)
        assert resp.semantic_query is None

    def test_ok_turn_semantic_query_carries_no_result_data(self):
        # Bug-10064: a direct query's trace embeds `shape` (row_sample +
        # narration_facts with per-series min/max rows); compound / recipe /
        # KPI / named-set traces embed step first rows, combine values,
        # results and counts. None of it may reach the caller under the
        # query-visibility toggle.
        from src.api.conversations import _redact_trace

        cfg = _cfg("transparent")
        turn = _ok_turn()
        turn.semantic_query = {
            "model_id": "m",
            "measures": ["base_amount"],
            "dimensions": ["business_date_month", "account_type"],
            "where": [{"op": "eq", "name": "country_code", "value": "GB"}],
            "having": [],
            "sort": [{"name": "business_date", "direction": "asc"}],
            "limit": 100,
            "executed_sql": "SELECT 1",
            "bound_source_columns": [{"model_id": "m", "column_id": "physical-column"}],
            "shape": {
                "shape": "multi_series_time",
                "row_sample": [["2025-09-01", "CREDIT", "1170292.76"]],
                "narration_facts": {"extrema": {"base_amount": {"max": 1256217.86}}},
            },
            "steps": [
                {"name": "a", "executed_sql": "SELECT 2", "rows_returned": 3,
                 "first_row": {"revenue": 4200000},
                 "bound_source_columns": [{"model_id": "m", "column_id": "physical-column"}]},
            ],
            "combine_value": 13.14,
            "result": {"value": 42},
            "total_count": 7,
            "alignment": {"rows": [[1, 2]]},
        }
        resp = _redact_trace(turn, cfg)
        assert resp.semantic_query == {
            "model_id": "m",
            "measures": ["base_amount"],
            "dimensions": ["business_date_month", "account_type"],
            "where": [{"op": "eq", "name": "country_code", "value": "GB"}],
            "having": [],
            "sort": [{"name": "business_date", "direction": "asc"}],
            "limit": 100,
            "executed_sql": "SELECT 1",
            "steps": [{"name": "a", "executed_sql": "SELECT 2", "rows_returned": 3}],
        }
        payload = json.dumps(resp.semantic_query)
        for leaked in ("1170292.76", "1256217.86", "4200000", "13.14", "row_sample", "narration_facts"):
            assert leaked not in payload, f"semantic_query leaked {leaked}"

    def test_governed_result_columns_are_available_with_query_trace_hidden(self):
        from src.api.conversations import _redact_trace

        cfg = _cfg("transparent")
        cfg.show_semantic_query = False
        turn = _ok_turn()
        turn.semantic_query["result_columns"] = ["avg_total", "revenue"]
        turn.query_result_sample = [{"revenue": 4200000, "avg_total": "20.50"}]
        turn.result_meta = {"completeness": "complete", "rows_returned": 1}
        resp = _redact_trace(turn, cfg)
        assert resp.semantic_query is None and resp.llm_plan is None
        assert resp.query_result_sample == [{"revenue": 4200000, "avg_total": "20.50"}]
        assert resp.result_meta["result_columns"] == ["avg_total", "revenue"]


# ---------------------------------------------------------------------------
# SSE streaming path — sync judge mode
# ---------------------------------------------------------------------------


async def _drain_events(publisher: EventPublisher) -> list[dict]:
    events: list[dict] = []
    while True:
        item = await publisher._queue.get()
        if item is _END_SENTINEL:
            return events
        events.append({"event": item.name, "data": item.data})


@pytest.mark.asyncio
async def test_sse_sync_blocked_answer_never_reaches_the_stream():
    """Business outcome: with judge_mode=sync, a rubric-blocked answer
    reaches the SSE client redacted — no event in the whole stream may
    contain the original answer, and the final answer_text is the block
    message."""
    from src.api.conversations import _run_turn_into_publisher
    from src.pipeline import TurnOutcome

    cfg = _cfg("transparent", judge_mode="sync")
    project_id = cfg.project_id
    conv = types.SimpleNamespace(
        id=uuid.uuid4(), project_id=project_id, persona_id=None,
        caller_ref="u", title="t", last_active_at=None,
    )
    turn = _ok_turn()
    turn.conversation_id = conv.id

    outcome = TurnOutcome(
        status="ok",
        plan={"tool": "query"},
        answer_text=SECRET_ANSWER,
        semantic_query=None,
        routed_sql=None,
        route="source",
        rows_returned=1,
        guardrail_actions=[],
        result_sample=[{"revenue": 4200000}],
        result_row_count=1,
        provider="anthropic",
    )
    judge_outcome = JudgeOutcome(
        verdict="fail", reasoning=JUDGE_REASON, metrics={"accuracy": 0.1},
    )

    from shared.tests.scoped_records import scoped_scalar

    db = AsyncMock()
    cfg_result = MagicMock()
    cfg_result.scalar_one_or_none.return_value = cfg
    db.execute = AsyncMock(return_value=cfg_result)
    db.get = AsyncMock(return_value=conv)
    db.scalar = AsyncMock(side_effect=scoped_scalar(db))
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    async def _gen(*a, **kw):
        yield db

    publisher = EventPublisher()
    bundle = types.SimpleNamespace(
        system="sys", system_sections=[("## PROJECT CONTEXT", "sys")],
        grounding_matches="",
    )

    with (
        patch("src.api.conversations.get_tenant_db", _gen),
        patch("src.api.conversations.run_turn", AsyncMock(return_value=outcome)),
        patch("src.api.conversations.persist_turn", AsyncMock(return_value=turn)),
        patch("src.prompt.assembler.assemble_prompt", AsyncMock(return_value=bundle)),
        patch("src.api.conversations.run_judge", AsyncMock(return_value=judge_outcome)),
        patch("src.api.conversations._prior_turns_for_judge", AsyncMock(return_value=[])),
        patch("src.api.conversations.record_turn_cost", AsyncMock()),
        patch("src.api.conversations.dispatch_event", AsyncMock()),
    ):
        await _run_turn_into_publisher(
            tenant_id="t",
            project_id=project_id,
            conversation_id=conv.id,
            turn_index=0,
            user_message="What is revenue?",
            jwt_token="jwt",
            started=0.0,
            publisher=publisher,
            caller_owner=None,
        )

    events = await _drain_events(publisher)
    stream_text = json.dumps(events, default=str)

    assert SECRET_ANSWER not in stream_text, "blocked answer leaked over SSE"
    assert "original_answer_blocked" not in stream_text

    completed = [e for e in events if e["event"] == "turn.completed"]
    assert len(completed) == 1
    data = completed[0]["data"]
    assert data["status"] == "judge_blocked"
    assert "withheld" in (data["answer_text"] or "").lower()
    assert data["rendered_output"] is None
    assert data["result_sample"] is None
    assert data["citations"] is None

    judged = [e for e in events if e["event"] == "turn.judged"]
    assert len(judged) == 1
    assert judged[0]["data"]["verdict"] == "fail"
    assert judged[0]["data"]["reasoning"] is None
    assert JUDGE_REASON not in stream_text


@pytest.mark.asyncio
async def test_sse_sync_opaque_strips_reasoning_from_judged_event():
    from src.api.conversations import _run_turn_into_publisher

    cfg = _cfg("opaque", judge_mode="sync")
    conv = types.SimpleNamespace(
        id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None,
        caller_ref="u", title="t", last_active_at=None,
    )
    turn = _ok_turn()
    turn.conversation_id = conv.id
    outcome = types.SimpleNamespace(
        status="ok", plan={"tool": "query"}, answer_text=SECRET_ANSWER,
        result_sample=None, result_row_count=1, provider="anthropic",
        calculation_steps=None,
    )
    judge_outcome = JudgeOutcome(verdict="fail", reasoning=JUDGE_REASON, metrics={})

    from shared.tests.scoped_records import scoped_scalar

    db = AsyncMock()
    cfg_result = MagicMock()
    cfg_result.scalar_one_or_none.return_value = cfg
    db.execute = AsyncMock(return_value=cfg_result)
    db.get = AsyncMock(return_value=conv)
    db.scalar = AsyncMock(side_effect=scoped_scalar(db))
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    async def _gen(*a, **kw):
        yield db

    publisher = EventPublisher()
    with (
        patch("src.api.conversations.get_tenant_db", _gen),
        patch("src.api.conversations.run_turn", AsyncMock(return_value=outcome)),
        patch("src.api.conversations.persist_turn", AsyncMock(return_value=turn)),
        patch("src.prompt.assembler.assemble_prompt",
              AsyncMock(return_value=types.SimpleNamespace(
                  system="sys",
                  system_sections=[("## PROJECT CONTEXT", "sys")],
                  grounding_matches="",
              ))),
        patch("src.api.conversations.run_judge", AsyncMock(return_value=judge_outcome)),
        patch("src.api.conversations._prior_turns_for_judge", AsyncMock(return_value=[])),
        patch("src.api.conversations.record_turn_cost", AsyncMock()),
        patch("src.api.conversations.dispatch_event", AsyncMock()),
    ):
        await _run_turn_into_publisher(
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

    events = await _drain_events(publisher)
    stream_text = json.dumps(events, default=str)
    assert SECRET_ANSWER not in stream_text
    assert JUDGE_REASON not in stream_text, "opaque mode leaked judge reasoning"

    judged = [e for e in events if e["event"] == "turn.judged"]
    assert len(judged) == 1
    assert judged[0]["data"]["reasoning"] is None
    completed = [e for e in events if e["event"] == "turn.completed"]
    assert completed[0]["data"]["answer_text"] == _OPAQUE_TEXT


# ---------------------------------------------------------------------------
# Pipeline narration buffering — sync judge mode (no pre-verdict tokens)
# ---------------------------------------------------------------------------


def _query_tool_json(model_id: str) -> str:
    return json.dumps({"query": {"model_id": model_id, "measures": ["revenue"], "dimensions": []}})


def _execution_stub():
    # The real record, so fields added to the execution contract keep their
    # production defaults here instead of breaking the stub.
    return QueryExecution(
        sql="SELECT 1",
        columns=["revenue"],
        rows=[{"revenue": 100}],
        rows_returned=1,
        applied_limit=100,
        truncated=False,
        has_more=False,
        route_type="source",
        routed_sql="SELECT 1",
        aggregate_id=None,
        pocket_id=None,
        execution_ms=5,
    )


# Sentinel: pass to _run_turn_with_mode to build a cfg with NO judge_mode
# attribute at all, exercising the run_turn missing-attribute fallback path.
_ABSENT = object()


async def _run_turn_with_mode(judge_mode, *, show_query=True, aggregate=False):
    """Drive the real run_turn pipeline with a live publisher
    and return (emitted_events, narrate_stream_mock, narrate_mock).

    Pass ``_ABSENT`` to omit the ``judge_mode`` attribute entirely (tests the
    run_turn fail-closed fallback); pass a string to set it explicitly."""
    from src.pipeline import run_turn

    model_uuid = uuid.uuid4()
    cfg = _cfg("transparent")
    cfg.show_semantic_query = show_query
    if judge_mode is _ABSENT:
        del cfg.judge_mode
    else:
        cfg.judge_mode = judge_mode
    cfg.chart_type_selector = "none"
    cfg.agent_output_format = "plain"
    cfg.max_query_complexity = 0
    conv = types.SimpleNamespace(id=uuid.uuid4(), persona_id=None)
    bundle = types.SimpleNamespace(
        system="sys", user="user", narration_system="narr",
        allow_list_model_ids={model_uuid}, prior_questions=[],
        persona_scopes=None,
    )
    llm_cfg = types.SimpleNamespace(
        provider="anthropic", model_name="m", timeout_seconds=30,
        display_name="cfg",
    )
    adapter = MagicMock()
    raw = _query_tool_json(str(model_uuid))
    if aggregate:
        raw = json.dumps({"suggest_aggregate": {
            "model_id": str(model_uuid), "measures": ["revenue"], "dimensions": ["country"],
        }})
    adapter.complete = AsyncMock(return_value=raw)
    adapter.last_usage = {"input_tokens": 1, "output_tokens": 1}

    narrate_stream = AsyncMock(return_value=SECRET_ANSWER)
    narrate = AsyncMock(return_value=SECRET_ANSWER)

    db = AsyncMock()
    db.get = AsyncMock(return_value=types.SimpleNamespace(display_name="Model"))

    publisher = EventPublisher()
    with (
        patch("src.pipeline.scan_input_message",
              return_value=types.SimpleNamespace(ok=True, reason=None, matched_topic=None)),
        patch("src.pipeline.assemble_prompt", AsyncMock(return_value=bundle)),
        patch("src.pipeline.resolve_agent_llm_failover_configs",
              AsyncMock(return_value=[llm_cfg])),
        patch("src.pipeline.check_budget", AsyncMock(return_value=None)),
        patch("src.pipeline.build_adapter", return_value=adapter),
        patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a),
        patch("src.pipeline.execute_query", AsyncMock(return_value=_execution_stub())),
        patch("src.pipeline.result_values_may_reach_ai", AsyncMock(return_value=True)),
        patch("src.pipeline.narrate_answer_stream", narrate_stream),
        patch("src.pipeline.narrate_answer", narrate),
        patch("src.pipeline.apply_output_guardrails",
              side_effect=lambda c, text: types.SimpleNamespace(text=text, actions=[])),
        patch("src.pipeline.build_citations", AsyncMock(return_value=[])),
    ):
        outcome = await run_turn(
            db=db,
            cfg=cfg,
            conversation=conv,
            user_message="What is revenue?",
            jwt_token="jwt",
            publisher=publisher,
        )
    await publisher.close()
    events = await _drain_events(publisher)
    return events, narrate_stream, narrate, outcome


@pytest.mark.asyncio
@pytest.mark.parametrize("visible", [True, False])
async def test_sync_mode_buffers_narration_no_tokens_before_verdict(visible):
    events, narrate_stream, narrate, outcome = await _run_turn_with_mode("sync", show_query=visible)
    assert any(e["event"] == "plan.tool" for e in events) is visible
    narration_events = [e for e in events if e["event"] == "narration.delta"]
    assert narration_events == [], "sync judge mode streamed answer tokens pre-verdict"
    narrate_stream.assert_not_called()
    narrate.assert_called_once()
    assert outcome.answer_text == SECRET_ANSWER  # buffered, not lost


@pytest.mark.asyncio
@pytest.mark.parametrize("visible", [False, True])
async def test_aggregate_suggestion_stream_respects_query_visibility(visible):
    from tests.test_suggest_aggregate_scope import _OptimizerClient

    with patch("src.pipeline.httpx.AsyncClient", return_value=_OptimizerClient()):
        events, _, _, outcome = await _run_turn_with_mode("async", show_query=visible, aggregate=True)
    assert outcome.status == "ok"
    assert {e["event"] for e in events if "plan" in e["data"]} == (
        {"plan.tool", "turn.plan"} if visible else set()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["async", "off"])
async def test_hidden_query_still_streams_narration_tokens(mode):
    events, narrate_stream, narrate, outcome = await _run_turn_with_mode(mode, show_query=False)
    assert all(e["event"] != "plan.tool" for e in events)
    narrate_stream.assert_called_once()
    narrate.assert_not_called()
    assert outcome.answer_text == SECRET_ANSWER


# ---------------------------------------------------------------------------
# F-023-29 / Bug-8148 — the DEFAULT judge mode is validated-first ("sync"):
# an unvalidated answer must never be shown by default, and an explicit
# "async" override must still stream pre-verdict.
# Test escape: producer defaults + all missing-attribute fallbacks were "async",
# so a new/attribute-less config exposed the answer before validation.
# Guard: exact producer-default contract (ORM default + server_default), and all
# THREE runtime fallbacks (_narration_publisher, run_turn _SyncVerdictGate wrap,
# block._should_block) pinned individually to fall closed to "sync" when the
# attribute is MISSING; each guard is proven to fail on a revert. (A present-but-
# malformed stored value is normalised uniformly at ingress — intake
# 2026-07-22-judge-mode-ingress-validation.md — not at each read gate, so the
# gates key on == "sync" to stay coherent with the conversations.py delivery
# boundary rather than diverging into a half-sync state.)
# Tier: T1 (producer/consumer contract + security fail-closed).
# ---------------------------------------------------------------------------


def test_orm_default_judge_mode_is_validated_first():
    """Producer contract: a ProjectAgentConfig with no explicit judge_mode
    resolves to validated-first ("sync"), so the answer is validated before
    it is shown."""
    from shared.db.models import ProjectAgentConfig

    col = ProjectAgentConfig.__table__.c.judge_mode
    # Exact-match both defaults. NOTE: a substring check ("sync" in ...) is
    # VACUOUS here because "async" contains "sync" — it would pass for a revert
    # to 'async'. The server_default governs every row inserted outside the ORM
    # (raw SQL, migration autogen comparison), so it must be pinned exactly.
    assert col.default.arg == "sync"
    assert str(col.server_default.arg).strip("'\"") == "sync"


def test_pydantic_upsert_default_judge_mode_is_validated_first():
    """Producer contract: creating an agent config without naming a mode
    yields validated-first ("sync")."""
    from src.api.agent_config import AgentConfigUpsert

    assert AgentConfigUpsert().judge_mode == "sync"


def test_narration_publisher_defaults_to_buffered_when_mode_absent():
    """A config object missing judge_mode entirely must fall CLOSED to
    validated-first: narration is buffered (no live publisher passthrough)."""
    from src.pipeline import _narration_publisher

    cfg_no_mode = types.SimpleNamespace()  # no judge_mode attribute at all
    publisher = EventPublisher()
    assert _narration_publisher(cfg_no_mode, publisher) is None


def test_narration_publisher_streams_only_on_explicit_async():
    """The explicit async override still streams pre-verdict."""
    from src.pipeline import _narration_publisher

    publisher = EventPublisher()
    assert _narration_publisher(_cfg(judge_mode="async"), publisher) is publisher
    assert _narration_publisher(_cfg(judge_mode="sync"), publisher) is None


def test_should_block_fails_closed_when_mode_absent():
    """block._should_block must withhold a non-vetted verdict for a config
    missing judge_mode (default validated-first), not release it."""
    from src.guardrails.block import _should_block

    cfg_no_mode = types.SimpleNamespace(judge_block_visibility="transparent")
    unknown = JudgeOutcome(
        verdict="unknown", reasoning="judge could not run", metrics={},
    )
    assert _should_block(cfg_no_mode, unknown) is True


@pytest.mark.asyncio
async def test_default_mode_buffers_narration_no_tokens_before_verdict():
    """End-to-end: a turn driven with NO judge_mode attribute (the run_turn
    fail-closed fallback path) buffers narration exactly as explicit sync does
    — no answer token leaves before the verdict."""
    events, narrate_stream, narrate, outcome = await _run_turn_with_mode(_ABSENT)
    narration_events = [e for e in events if e["event"] == "narration.delta"]
    assert narration_events == []
    narrate_stream.assert_not_called()
    narrate.assert_called_once()


@pytest.mark.asyncio
async def test_run_turn_wraps_publisher_in_sync_gate_when_mode_absent():
    """Pins the run_turn (pipeline.py:~1349) fail-closed fallback SPECIFICALLY:
    a cfg missing judge_mode must still wrap the live publisher in the
    _SyncVerdictGate pre-verdict allowlist. This gate protects the event types
    _narration_publisher does not (thought.delta, compound first_row, combine
    value), so it needs its own guard. Reverting the run_turn fallback to
    "async" (or the gate condition to == "sync" with an "async" getattr
    default) leaves an absent-attribute cfg UNWRAPPED and fails this test."""
    import src.pipeline as pipeline

    wrapped = {"count": 0}
    real_gate = pipeline._SyncVerdictGate

    class _SpyGate(real_gate):  # type: ignore[misc,valid-type]
        def __init__(self, inner):
            wrapped["count"] += 1
            super().__init__(inner)

    with patch.object(pipeline, "_SyncVerdictGate", _SpyGate):
        await _run_turn_with_mode(_ABSENT)
    assert wrapped["count"] == 1, (
        "run_turn did not wrap the publisher in _SyncVerdictGate for a cfg "
        "missing judge_mode — the pre-verdict gate fallback is not fail-closed"
    )


@pytest.mark.asyncio
async def test_run_turn_does_not_wrap_publisher_on_explicit_async():
    """Complements the above: explicit async must NOT wrap the publisher, so
    the spy proves the two branches are genuinely distinguished (not a
    both-always-wrap false pass)."""
    import src.pipeline as pipeline

    wrapped = {"count": 0}
    real_gate = pipeline._SyncVerdictGate

    class _SpyGate(real_gate):  # type: ignore[misc,valid-type]
        def __init__(self, inner):
            wrapped["count"] += 1
            super().__init__(inner)

    with patch.object(pipeline, "_SyncVerdictGate", _SpyGate):
        await _run_turn_with_mode("async")
    assert wrapped["count"] == 0


# ---------------------------------------------------------------------------
# Round 2 — the sync pre-verdict gate is a fail-closed allowlist
# (F-023-03 reopened: compound/recipe structured values + thought.delta)
# ---------------------------------------------------------------------------


class TestSyncVerdictGate:
    @pytest.mark.asyncio
    async def test_unknown_events_are_dropped_fail_closed(self):
        """The round-1 lesson: enumerations miss branches. Any event not
        explicitly allowlisted must be withheld pre-verdict."""
        from src.pipeline import _SyncVerdictGate

        inner = EventPublisher()
        gate = _SyncVerdictGate(inner)
        await gate.emit("narration.delta", text=SECRET_ANSWER)
        await gate.emit("thought.delta", text="thinking about " + SECRET_ANSWER)
        await gate.emit("some.future.event", value=SECRET_ANSWER)
        await gate.close()
        events = await _drain_events(inner)
        assert events == []

@pytest.mark.asyncio
async def test_retired_compound_events_are_dropped():
    """Replaces old compound-event value stripping: removed events never stream."""
    from src.pipeline import _SyncVerdictGate
    inner = EventPublisher()
    gate = _SyncVerdictGate(inner)
    await gate.emit("compound.step", first_row={"revenue": 4200000})
    await gate.emit("compound.expression", value=600000.0)
    await gate.close()
    assert await _drain_events(inner) == []



def _compound_tool_json(model_id: str) -> str:
    return json.dumps({"compound_query": {
        "steps": [
            {"name": "a", "model_id": model_id, "measures": ["revenue"],
             "dimensions": [], "where": [], "having": [], "sort": [], "limit": 100},
            {"name": "b", "model_id": model_id, "measures": ["revenue"],
             "dimensions": [], "where": [], "having": [], "sort": [], "limit": 100},
        ],
        "expression": {"op": "div", "args": [
            {"ref": {"step": "a", "measure": "revenue"}},
            {"ref": {"step": "b", "measure": "revenue"}}]},
        "result_label": "ratio",
    }})


SECRET_ROW_VALUE = 4200000


def _secret_execution():
    return QueryExecution(
        sql="SELECT 1",
        columns=["revenue"],
        rows=[{"revenue": SECRET_ROW_VALUE}],
        rows_returned=1,
        applied_limit=100,
        truncated=False,
        has_more=False,
        route_type="source",
        routed_sql="SELECT 1",
        aggregate_id=None,
        pocket_id=None,
        execution_ms=5,
    )


async def _run_compound_turn(judge_mode: str):
    """Drive the REAL run_turn compound branch (real parse, real
    expression validation, real combine evaluation, real event emission)
    and return the full captured event stream."""
    from src.pipeline import run_turn

    model_uuid = uuid.uuid4()
    cfg = _cfg("transparent", judge_mode=judge_mode)
    cfg.chart_type_selector = "none"
    cfg.agent_output_format = "plain"
    cfg.max_query_complexity = 0
    conv = types.SimpleNamespace(id=uuid.uuid4(), persona_id=None)
    bundle = types.SimpleNamespace(
        system="sys", user="user", narration_system="narr",
        allow_list_model_ids={model_uuid}, prior_questions=[],
        persona_scopes=None,
    )
    llm_cfg = types.SimpleNamespace(
        provider="anthropic", model_name="m", timeout_seconds=30,
        display_name="cfg",
    )
    adapter = MagicMock()
    adapter.complete = AsyncMock(return_value=_compound_tool_json(str(model_uuid)))
    adapter.last_usage = {"input_tokens": 1, "output_tokens": 1}

    narrate_compound = AsyncMock(return_value=SECRET_ANSWER)
    narrate_compound_stream = AsyncMock(return_value=SECRET_ANSWER)

    db = AsyncMock()
    publisher = EventPublisher()
    with (
        patch("src.pipeline.scan_input_message",
              return_value=types.SimpleNamespace(ok=True, reason=None, matched_topic=None)),
        patch("src.pipeline.assemble_prompt", AsyncMock(return_value=bundle)),
        patch("src.pipeline.resolve_agent_llm_failover_configs",
              AsyncMock(return_value=[llm_cfg])),
        patch("src.pipeline.check_budget", AsyncMock(return_value=None)),
        patch("src.pipeline.build_adapter", return_value=adapter),
        patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a),
        patch("src.pipeline.execute_query", AsyncMock(return_value=_secret_execution())),
        patch("src.pipeline.narrate_compound_answer", narrate_compound),
        patch("src.pipeline.narrate_compound_answer_stream", narrate_compound_stream),
        patch("src.pipeline.apply_output_guardrails",
              side_effect=lambda c, text: types.SimpleNamespace(text=text, actions=[])),
    ):
        outcome = await run_turn(
            db=db, cfg=cfg, conversation=conv,
            user_message="ratio of revenue?",
            jwt_token="jwt", publisher=publisher,
        )
    await publisher.close()
    events = await _drain_events(publisher)
    return events, outcome, narrate_compound, narrate_compound_stream






async def _run_stream_with_webhooks(visibility: str, verdict: str, *, ai_withheld: bool = False):
    """Drive _run_turn_into_publisher with a sync judge and capture every
    dispatch_event call (the outbound webhook boundary)."""
    from src.api.conversations import _run_turn_into_publisher
    from src.pipeline import SENSITIVE_RESULT_NOTICE
    from src.result_meta import execution_result_meta

    cfg = _cfg(visibility, judge_mode="sync")
    conv = types.SimpleNamespace(
        id=uuid.uuid4(), project_id=cfg.project_id, persona_id=None,
        caller_ref="u", title="t", last_active_at=None, pinned_model_id=None, model_personas={},
    )
    turn = _ok_turn()
    turn.conversation_id = conv.id
    execution = _secret_execution()
    execution.measure_formats = None
    turn.result_meta = execution_result_meta(execution, limit_explicit=False)
    if ai_withheld:
        turn.answer_text = SENSITIVE_RESULT_NOTICE
    outcome = types.SimpleNamespace(
        status="ok", plan={"tool": "query"}, answer_text=turn.answer_text,
        result_sample=[{"revenue": 4200000}], result_row_count=1,
        provider="anthropic", calculation_steps=None, result_meta=turn.result_meta,
        diagnostics={"ai_disclosure": "result_values_withheld"} if ai_withheld else None,
    )
    judge_outcome = JudgeOutcome(
        verdict=verdict, reasoning=JUDGE_REASON, metrics={"accuracy": 0.1},
    )

    from shared.tests.scoped_records import scoped_scalar

    db = AsyncMock()
    cfg_result = MagicMock()
    cfg_result.scalar_one_or_none.return_value = cfg
    db.execute = AsyncMock(return_value=cfg_result)
    db.get = AsyncMock(return_value=conv)
    db.scalar = AsyncMock(side_effect=scoped_scalar(db))
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    async def _gen(*a, **kw):
        yield db

    dispatch = AsyncMock()
    publisher = EventPublisher()
    with (
        patch("src.api.conversations.get_tenant_db", _gen),
        patch("src.api.conversations.run_turn", AsyncMock(return_value=outcome)),
        patch("src.api.conversations.persist_turn", AsyncMock(return_value=turn)),
        patch("src.prompt.assembler.assemble_prompt",
              AsyncMock(return_value=types.SimpleNamespace(
                  system="sys",
                  system_sections=[("## PROJECT CONTEXT", "sys")],
                  grounding_matches="",
              ))),
        patch("src.api.conversations.run_judge", AsyncMock(return_value=judge_outcome)) as judge,
        patch("src.api.conversations._prior_turns_for_judge", AsyncMock(return_value=[])),
        patch("src.api.conversations.record_turn_cost", AsyncMock()),
        patch("src.api.conversations.dispatch_event", dispatch),
    ):
        await _run_turn_into_publisher(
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
    if ai_withheld:
        judge.assert_not_awaited()
    return dispatch, await _drain_events(publisher)


def _webhook_payloads(dispatch) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for c in dispatch.call_args_list:
        out[c.kwargs["event_type"]] = c.kwargs["payload"]
    return out


@pytest.mark.asyncio
async def test_sync_blocked_turn_webhook_is_redacted_and_post_verdict():
    """Business outcome: the turn.completed webhook for a sync-blocked
    turn must match what a user surface would see — block message,
    judge_blocked status, no original answer, no citations."""
    dispatch, _ = await _run_stream_with_webhooks("transparent", verdict="fail")
    payloads = _webhook_payloads(dispatch)

    assert "turn.completed" in payloads
    completed = payloads["turn.completed"]
    assert completed["status"] == "judge_blocked", (
        "webhook fired before apply_judge_block"
    )
    assert "withheld" in (completed["answer_text"] or "").lower()
    assert completed["citations"] is None
    assert SECRET_ANSWER not in json.dumps(
        {k: v for k, v in payloads.items()}, default=str
    )
    assert "turn.judge_blocked" in payloads
    assert payloads["turn.judge_blocked"]["reasoning"] is None
    assert JUDGE_REASON not in json.dumps(payloads, default=str)


@pytest.mark.asyncio
@pytest.mark.parametrize("ai_withheld", [False, True])
async def test_completion_delivers_number_format_warning_with_the_available_answer(ai_withheld):
    from src.pipeline import SENSITIVE_RESULT_NOTICE

    dispatch, events = await _run_stream_with_webhooks("transparent", verdict="pass", ai_withheld=ai_withheld)
    payloads = _webhook_payloads(dispatch)
    completion, = (event["data"] for event in events if event["event"] == "turn.completed")
    for payload in (payloads["turn.completed"], completion):
        assert payload["answer_text"] == (SENSITIVE_RESULT_NOTICE if ai_withheld else SECRET_ANSWER)
        assert payload["status"] == "ok"
        assert payload["result_meta"]["number_formats_unavailable"] is True
    assert "turn.judge_blocked" not in payloads


@pytest.mark.asyncio
async def test_completion_webhook_delivers_with_a_large_client_table():
    import httpx

    from src.api import conversations
    from src.charts.renderer import governed_table
    from src.webhooks import dispatcher
    from .test_bug_8349_8350_webhook_security import _make_webhook_cfg, _mock_tenant_db_factory

    cfg = _cfg()
    turn = _ok_turn()
    turn.query_result_rows = 250
    table = governed_table(
        ["region", "revenue"], [[f"Region {i:04} " + "A" * 80, 0.25] for i in range(250)],
        {"revenue": "percent_2dp"},
    )
    turn.result_meta = {
        "completeness": "complete", "rows_returned": 250, "table": table,
        "sample_display_rows": [{"revenue": "25.00%"}],
    }
    pending, received, dlq = [], [], []

    def receive(request):
        received.append(request)
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        with (
            patch.object(conversations, "_spawn_background", side_effect=pending.append),
            patch.object(dispatcher, "_shared_client", client),
            patch.object(dispatcher, "get_tenant_db", _mock_tenant_db_factory(_make_webhook_cfg(), dlq)),
            patch.object(dispatcher, "_decrypt_secret", return_value="a-real-strong-secret"),
        ):
            await conversations._emit_turn_webhook("tenant", cfg.project_id, turn, cfg)
            await pending.pop()

    assert not dlq
    request, = received
    assert request.headers["X-Tessallite-Signature"]
    payload = json.loads(request.content)["payload"]
    assert payload["answer_text"] == turn.answer_text
    assert payload["result_meta"] == {"completeness": "complete", "rows_returned": 250}
    client_turn = conversations._redact_trace(turn, cfg)
    assert client_turn.result_meta["table"]["table_display_rows"][-1]["revenue"] == "25.00%"
    assert len(client_turn.result_meta["table"]["table_rows"]) == 250
    assert client_turn.result_meta["sample_display_rows"] == [{"revenue": "25.00%"}]


@pytest.mark.asyncio
async def test_opaque_mode_strips_reasoning_from_judge_webhook():
    dispatch, _ = await _run_stream_with_webhooks("opaque", verdict="fail")
    payloads = _webhook_payloads(dispatch)
    assert payloads["turn.judge_blocked"]["reasoning"] is None
    assert JUDGE_REASON not in json.dumps(payloads, default=str)
    assert payloads["turn.completed"]["answer_text"] == _OPAQUE_TEXT
