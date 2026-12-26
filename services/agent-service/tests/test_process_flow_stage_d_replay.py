"""Mode R Stage D: API-layer judge/replay against the process-flow catalogue.

run_turn Mode R does not execute Stage D. This driver stubs run_turn with a
deterministic TurnOutcome, then exercises the real conversations Stage D path
(_run_turn_into_publisher → judge dispatch → repair/block → SSE completion).

Provider calls are mocked at the adapter / run_judge boundary. Persistence,
judge dispatch, repair, blocking, and stream withholding stay real.
"""
from __future__ import annotations

import json
import types
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.eval.catalogue import load_catalogue, read_scripted_text, scripted_path
from src.judge.judge import JudgeOutcome
from src.pipeline import TurnOutcome
from src.sse.events import EventPublisher, _END_SENTINEL


def _stage_d_scenarios() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for scenario in load_catalogue():
        expect = scenario.get("expect") or {}
        scripted = scenario.get("scripted") or {}
        if scenario.get("home") == "unit" and not scripted.get("judge"):
            continue
        if expect.get("judge") is None and not scripted.get("judge"):
            continue
        rows.append(scenario)
    return rows


def _judge_from_script(relative: str | None) -> JudgeOutcome:
    path = scripted_path(relative)
    if path is None:
        raise AssertionError("Stage D scenario requires scripted.judge")
    raw = json.loads(path.read_text(encoding="utf-8"))
    return JudgeOutcome(
        verdict=raw.get("verdict") or "unknown",
        reasoning=raw.get("reasoning") or "",
        metrics=raw.get("metrics") or {},
        repairable=bool(raw.get("repairable", False)),
        security_failure=bool(raw.get("security_failure", False)),
        usage_input_tokens=1,
        usage_output_tokens=1,
        provider="mock",
    )


def _outcome_from_scenario(scenario: dict[str, Any]) -> TurnOutcome:
    scripted = scenario.get("scripted") or {}
    rows_path = scripted.get("rows")
    rows: list[dict[str, Any]] = [{"revenue": 1}]
    if rows_path:
        payload = json.loads(Path(scripted_path(rows_path)).read_text(encoding="utf-8"))
        rows = list(payload.get("rows") or rows)
    answer = read_scripted_text(scripted.get("narrator")) or "answer"
    status = "ok"
    if (scenario.get("expect") or {}).get("pipeline_exit") in {"refused", "clarify", "error"}:
        status = scenario["expect"]["pipeline_exit"]
    return TurnOutcome(
        answer_text=answer,
        status=status,
        plan={"query": {"model_id": str(uuid.uuid4()), "measures": ["revenue"], "dimensions": []}},
        semantic_query={"shape": {"shape": "kpi", "chart_type": "kpi", "fixtures": {"row_count": len(rows)}}},
        routed_sql="SELECT 1",
        route="source",
        rows_returned=len(rows),
        guardrail_actions=[],
        result_sample=rows,
        result_row_count=len(rows),
        provider="mock",
        chart_type="kpi",
    )


def _cfg(judge_mode: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        project_id=uuid.uuid4(),
        enabled=True,
        show_thought_process=True,
        show_semantic_query=True,
        show_physical_query=True,
        judge_block_visibility="transparent",
        judge_mode=judge_mode,
        judge_llm_config_id=None,
        answer_llm_config_id=uuid.uuid4(),
        session_history_depth=5,
        daily_token_budget=0,
        daily_cost_budget_usd=0,
    )


def _turn_row(conv_id: uuid.UUID, outcome: TurnOutcome) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        conversation_id=conv_id,
        turn_index=0,
        user_message="q",
        answer_text=outcome.answer_text,
        status="ok",
        latency_ms=10,
        llm_plan=outcome.plan,
        thought_summary=None,
        semantic_query=outcome.semantic_query,
        routed_sql=outcome.routed_sql,
        route=outcome.route,
        citations=None,
        user_feedback=None,
        judge_verdict=None,
        judge_reasoning=None,
        judge_metrics=None,
        guardrail_actions=[],
        usage_input_tokens=1,
        usage_output_tokens=1,
        rendered_output=None,
        chart_type=outcome.chart_type,
        calculation_steps=None,
        query_result_sample=outcome.result_sample,
    )


async def _drain(publisher: EventPublisher) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while True:
        item = await publisher._queue.get()
        if item is _END_SENTINEL:
            return events
        events.append({"event": item.name, "data": item.data})


def _check_stage_d(
    scenario: dict[str, Any],
    *,
    turn: Any,
    events: list[dict[str, Any]],
    run_judge_calls: int,
    repair_calls: int,
) -> tuple[bool, str]:
    expect = scenario.get("expect") or {}
    scripted = scenario.get("scripted") or {}
    wanted_judge = expect.get("judge")
    final_status = expect.get("final_status")
    pipeline_exit = expect.get("pipeline_exit") or expect.get("exit")

    completed = [e for e in events if e["event"] == "turn.completed"]
    judged = [e for e in events if e["event"] == "turn.judged"]

    if pipeline_exit == "ok" and turn.status not in {"ok", "judge_blocked", "judge_pending"}:
        # After Stage D the durable status should be ok or judge_blocked.
        if final_status is None:
            return False, f"unexpected turn.status={turn.status!r}"

    if final_status is not None and turn.status != final_status:
        return False, f"final_status {turn.status!r} != {final_status!r}"

    if wanted_judge == "skipped" or scripted.get("judge_mode") == "off":
        if judged:
            return False, "judge off must not emit turn.judged"
        if turn.status != "ok":
            return False, f"judge off final status {turn.status!r}"
        if turn.judge_verdict is not None:
            return False, f"judge off must leave judge_verdict unset, got {turn.judge_verdict!r}"
        # Prefer event evidence over call counting: background tasks from a
        # prior async row must not fail this contract when they race.
        return True, ""

    if scripted.get("judge_mode") == "async":
        completed_pending = [
            e for e in completed
            if (e.get("data") or {}).get("judge_pending") is True
        ]
        if run_judge_calls < 1:
            return False, "async Stage D expected background run_judge"
        if wanted_judge and turn.judge_verdict not in {wanted_judge, None}:
            # Background may have written the verdict onto the turn row.
            if turn.judge_verdict != wanted_judge:
                return False, f"async judge_verdict {turn.judge_verdict!r} != {wanted_judge!r}"
        if not completed:
            return False, "async path must emit turn.completed before/with background judge"
        if not completed_pending and turn.judge_verdict is None:
            # Accept either pending marker or already-applied background verdict.
            return False, "async path missing judge_pending marker"
        return True, ""

    if wanted_judge in {"pass", "warn", "fail", "unknown"}:
        if run_judge_calls < 1:
            return False, "expected at least one run_judge call"
        if turn.judge_verdict != wanted_judge and (
            not judged or judged[-1]["data"].get("verdict") != wanted_judge
        ):
            if turn.judge_verdict != wanted_judge:
                return False, f"judge_verdict {turn.judge_verdict!r} != {wanted_judge!r}"

    if final_status == "judge_blocked" or wanted_judge == "fail":
        if scripted.get("judge_mode", "sync") == "sync" and not expect.get("repair_attempted"):
            if turn.status != "judge_blocked" and final_status != "ok":
                # Non-repairable fail should block.
                if not expect.get("repairable") and turn.status != "judge_blocked":
                    return False, f"sync fail expected judge_blocked, got {turn.status!r}"

    if expect.get("repair_attempted"):
        if repair_calls < 1:
            return False, "expected narration repair attempt"
        if final_status == "ok" and turn.status != "ok":
            return False, f"repair acceptance expected ok, got {turn.status!r}"

    if scripted.get("judge_mode", "sync") == "sync" and wanted_judge == "fail" and not expect.get("repair_attempted"):
        # Streaming path must not leave the original answer in completed payload.
        for event in completed:
            answer = (event.get("data") or {}).get("answer_text") or ""
            original = (_outcome_from_scenario(scenario).answer_text or "")
            if original and original in answer and turn.status == "judge_blocked":
                return False, "blocked answer leaked in turn.completed"

    return True, ""


@pytest.mark.asyncio
async def test_stage_d_catalogue_api_replay():
    from src.api import conversations

    scenarios = _stage_d_scenarios()
    assert scenarios, "catalogue must declare at least one Stage D API scenario"
    failures: list[str] = []

    for scenario in scenarios:
        sid = scenario["id"]
        scripted = scenario.get("scripted") or {}
        judge_mode = scripted.get("judge_mode", "sync")
        outcome = _outcome_from_scenario(scenario)
        cfg = _cfg(judge_mode)
        conv = types.SimpleNamespace(
            id=uuid.uuid4(),
            project_id=cfg.project_id,
            persona_id=None,
            caller_ref="u",
            title="t",
            last_active_at=None,
            pinned_model_id=None,
        )
        turn = _turn_row(conv.id, outcome)
        publisher = EventPublisher()
        bundle = types.SimpleNamespace(
            system="planner-system",
            narration_system="narrator-system",
            system_sections=[("## PROJECT CONTEXT", "planner-system")],
            grounding_matches="",
            date_anchor="## DATE ANCHOR\nCURRENT_DATE = 2026-09-18",
        )

        first_judge = None
        if scripted.get("judge"):
            first_judge = _judge_from_script(scripted["judge"])
        second_judge = None
        if scripted.get("judge_after_repair"):
            second_judge = _judge_from_script(scripted["judge_after_repair"])

        judge_calls = {"n": 0}
        adapter_complete_calls = {"n": 0}

        async def _run_judge(**kwargs):
            judge_calls["n"] += 1
            if judge_calls["n"] == 1 and first_judge is not None:
                return first_judge
            if second_judge is not None:
                return second_judge
            if first_judge is not None:
                return first_judge
            return JudgeOutcome(verdict="pass", reasoning="ok", metrics={})

        async def _db_get(*args, **_kwargs):
            key = args[1] if len(args) > 1 else None
            if key == turn.id:
                return turn
            return conv

        from shared.tests.scoped_records import scoped_scalar

        db = AsyncMock()
        cfg_result = MagicMock()
        cfg_result.scalar_one_or_none.return_value = cfg
        db.execute = AsyncMock(return_value=cfg_result)
        db.get = AsyncMock(side_effect=_db_get)
        db.scalar = AsyncMock(side_effect=scoped_scalar(db))
        db.commit = AsyncMock()
        db.refresh = AsyncMock()

        async def _gen(*_a, **_k):
            yield db

        adapter = MagicMock()
        repaired = "Repaired answer with correct numbers."

        async def _complete(*_a, **_k):
            adapter_complete_calls["n"] += 1
            return repaired

        adapter.complete = AsyncMock(side_effect=_complete)
        adapter.last_usage = {"input_tokens": 2, "output_tokens": 2}
        llm_config = types.SimpleNamespace(provider="mock")
        spawned: list[Any] = []

        def _capture_spawn(coro):
            # Run Stage D background judges inline so async scenarios are
            # deterministic and cannot leak into the next catalogue row.
            import asyncio

            task = asyncio.get_event_loop().create_task(coro)
            spawned.append(task)
            return task

        with (
            patch("src.api.conversations.get_tenant_db", _gen),
            patch("src.api.conversations.run_turn", AsyncMock(return_value=outcome)),
            patch("src.api.conversations.persist_turn", AsyncMock(return_value=turn)),
            patch("src.prompt.assembler.assemble_prompt", AsyncMock(return_value=bundle)),
            patch("src.api.conversations.run_judge", side_effect=_run_judge),
            patch("src.api.conversations._prior_turns_for_judge", AsyncMock(return_value=[])),
            patch("src.api.conversations.record_turn_cost", AsyncMock()),
            patch("src.api.conversations.dispatch_event", AsyncMock()),
            patch("src.api.conversations.reserve_budget", AsyncMock(return_value=None)),
            patch("src.api.conversations.reconcile_budget_reservation", AsyncMock()),
            patch("src.api.conversations._resolve_persona_name", AsyncMock(return_value=None)),
            patch("src.api.conversations.resolve_agent_llm_config", AsyncMock(return_value=llm_config)),
            patch("src.api.conversations.build_adapter", return_value=adapter),
            patch("src.api.conversations._spawn_background", side_effect=_capture_spawn),
            patch(
                "src.api.conversations.apply_output_guardrails",
                side_effect=lambda _c, text: types.SimpleNamespace(text=text, actions=[]),
            ),
        ):
            try:
                await conversations._run_turn_into_publisher(
                    tenant_id="t",
                    project_id=cfg.project_id,
                    conversation_id=conv.id,
                    turn_index=0,
                    user_message=scenario.get("question") or "q",
                    jwt_token="jwt",
                    started=0.0,
                    publisher=publisher,
                    caller_owner=None,
                )
                if spawned:
                    import asyncio
                    await asyncio.gather(*spawned, return_exceptions=True)
                # Drain any other fire-and-forget tasks from the module set.
                pending = list(getattr(conversations, "_background_tasks", set()) or set())
                if pending:
                    import asyncio
                    await asyncio.gather(*pending, return_exceptions=True)
            except Exception as exc:  # noqa: BLE001
                if scenario.get("expected_fail"):
                    continue
                failures.append(f"{sid}: raised {exc}")
                continue

        events = await _drain(publisher)
        ok, detail = _check_stage_d(
            scenario,
            turn=turn,
            events=events,
            run_judge_calls=judge_calls["n"],
            repair_calls=adapter_complete_calls["n"],
        )
        if scenario.get("expected_fail"):
            if ok:
                failures.append(f"{sid}: marked expected_fail but Stage D already matches")
            continue
        if not ok:
            failures.append(f"{sid}: {detail}")

    assert failures == [], "\n".join(failures)


@pytest.mark.asyncio
async def test_stage_d_bug_9738_blocks_without_expected_fail():
    """Regression: catalogue D4 average bug must exercise Stage D, not expected_fail."""
    scenario = next(row for row in load_catalogue() if row["id"] == "S-BUG-9738-AVERAGE")
    assert not scenario.get("expected_fail")
    assert (scenario.get("expect") or {}).get("judge") == "fail"
