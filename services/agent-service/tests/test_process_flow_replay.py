"""Mode R replay of the process-flow catalogue against run_turn."""
from __future__ import annotations

import json
import types
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.eval.catalogue import load_catalogue, read_scripted_text, scripted_path
from src.eval.comparison import scenario_plan_matches
from src.exec.query import QueryExecution
from src.pipeline import run_turn
from src.sse.events import EventPublisher


def _fill(text: str, model_id: str) -> str:
    return text.replace("{model_id}", model_id)


def _execution(payload: dict[str, Any]) -> QueryExecution:
    columns = list(payload.get("columns") or [])
    rows = list(payload.get("rows") or [])
    return QueryExecution(
        sql="SELECT 1",
        columns=columns,
        rows=rows,
        rows_returned=len(rows),
        route_type="source",
        routed_sql="SELECT 1",
        aggregate_id=None,
        pocket_id=None,
        execution_ms=5,
        truncated=bool(payload.get("truncated")),
    )


def _cfg(**overrides: Any) -> types.SimpleNamespace:
    values = dict(
        project_id=uuid.uuid4(),
        enabled=True,
        show_thought_process=False,
        judge_mode="sync",
        judge_llm_config_id=None,
        answer_llm_config_id=None,
        chart_type_selector="auto",
        agent_output_format="plain",
        max_query_complexity=overrides.pop("max_query_complexity", 0),
        include_data_table=True,
        query_shapes=None,
        safety_policy=None,
        banned_phrases=None,
    )
    values.update(overrides)
    return types.SimpleNamespace(**values)


class _Timeout(Exception):
    pass


def _planner_replies(scripted: dict[str, Any], model_id: str) -> list[str]:
    relative = (scripted or {}).get("planner")
    if not relative:
        return []
    text = _fill(read_scripted_text(relative) or "", model_id)
    if "---NEXT---" in text:
        return [part.strip() for part in text.split("---NEXT---") if part.strip()]
    return [text.strip()]


@pytest.mark.asyncio
async def test_replay_catalogue_current_behaviour():
    expected_fail: list[str] = []
    failures: list[str] = []
    for scenario in load_catalogue():
        if scenario.get("home") in {"frontend", "unit"}:
            continue
        # Stage D (judge/persistence/delivery) is owned by
        # test_process_flow_stage_d_replay.py — run_turn Mode R cannot prove it.
        expect = scenario.get("expect") or {}
        scripted = scenario.get("scripted") or {}
        if expect.get("judge") is not None or scripted.get("judge") or scripted.get("judge_mode") == "off":
            continue
        sid = scenario["id"]
        try:
            outcome, adapter_complete = await _replay(scenario)
        except Exception as exc:  # noqa: BLE001 — catalogue row must not abort the suite
            if scenario.get("expected_fail"):
                expected_fail.append(sid)
                continue
            failures.append(f"{sid}: raised {exc}")
            continue
        expect = scenario.get("expect") or {}
        ok, detail = _check_expect(scenario, outcome, adapter_complete)
        if scenario.get("expected_fail"):
            if ok:
                failures.append(f"{sid}: marked expected_fail but current code already matches")
            else:
                expected_fail.append(sid)
            continue
        if not ok:
            failures.append(f"{sid}: {detail}")
    assert failures == [], "\n".join(failures)
    listed = [
        row["id"]
        for row in load_catalogue()
        if row.get("expected_fail")
        and (row.get("expect") or {}).get("judge") is None
        and not (row.get("scripted") or {}).get("judge")
    ]
    assert set(expected_fail) == set(listed), (
        f"replay expected_fail {expected_fail} != catalogue listed {listed}"
    )


async def _replay(scenario: dict[str, Any]):
    model_id = uuid.uuid4()
    scripted = scenario.get("scripted") or {}
    cfg = _cfg(
        max_query_complexity=scripted.get("max_query_complexity", 0),
        safety_policy=scripted.get("safety_policy"),
        judge_mode=scripted.get("judge_mode", "sync"),
        query_shapes={"not": "a registry"} if scripted.get("invalid_registry") else None,
    )
    conv = types.SimpleNamespace(
        id=uuid.uuid4(),
        persona_id=None,
        pinned_model_id=uuid.uuid4() if scripted.get("pinned_foreign_model") else None,
    )
    allow = set() if scripted.get("empty_allow_list") else {model_id}
    bundle = types.SimpleNamespace(
        system="sys",
        user="user",
        narration_system="narr",
        allow_list_model_ids=allow,
        prior_questions=[],
        persona_scopes=None,
        previous_plan=None,
        shape_registry=None,
    )
    llm_cfg = types.SimpleNamespace(
        provider="anthropic",
        model_name="m",
        timeout_seconds=30,
        display_name="cfg",
    )
    replies = _planner_replies(scripted, str(model_id))
    adapter = MagicMock()
    if scripted.get("planner_timeout"):
        adapter.complete = AsyncMock(side_effect=_Timeout("timeout from provider"))
    elif replies:
        adapter.complete = AsyncMock(side_effect=replies)
    else:
        adapter.complete = AsyncMock(return_value=json.dumps({
            "query": {"model_id": str(model_id), "measures": ["revenue"], "dimensions": []},
        }))
    adapter.last_usage = {"input_tokens": 1, "output_tokens": 1}

    narrator_text = read_scripted_text(scripted.get("narrator")) or "ok"
    rows_path = scripted.get("rows")
    execution = _execution(json.loads(Path(scripted_path(rows_path)).read_text(encoding="utf-8"))) if rows_path else _execution({"columns": ["revenue"], "rows": [{"revenue": 1}]})

    validation_issues = [types.SimpleNamespace(
        repairable=False,
        as_trace=lambda: {"code": "unknown_measure"},
        field="made_up_measure",
        message="unknown measure",
    )] if scripted.get("invalid_plan") else []

    if scripted.get("no_llm"):
        llm_resolve = AsyncMock(side_effect=ValueError("No LLM configuration"))
    else:
        llm_resolve = AsyncMock(return_value=[llm_cfg])

    budget = scripted.get("budget_reason")
    publisher = EventPublisher()
    db = AsyncMock()
    db.get = AsyncMock(return_value=types.SimpleNamespace(display_name="Model"))
    async def _correct(*_args, **_kwargs):
        if "unparseable_then_ok" in str(scripted.get("planner") or ""):
            return replies[-1] if replies else None
        return None

    with ExitStack() as stack:
        stack.enter_context(patch("src.pipeline._attempt_tool_call_correction", AsyncMock(side_effect=_correct)))
        stack.enter_context(patch("src.pipeline.assemble_prompt", AsyncMock(return_value=bundle)))
        stack.enter_context(patch("src.pipeline.resolve_agent_llm_failover_configs", llm_resolve))
        stack.enter_context(patch("src.pipeline.check_budget", AsyncMock(return_value=budget)))
        stack.enter_context(patch("src.pipeline.build_adapter", return_value=adapter))
        stack.enter_context(patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a))
        stack.enter_context(patch("src.pipeline.execute_query", AsyncMock(return_value=execution)))
        stack.enter_context(patch("src.pipeline.result_values_may_reach_ai", AsyncMock(return_value=True)))
        stack.enter_context(patch("src.pipeline.narrate_answer_stream", AsyncMock(return_value=narrator_text)))
        stack.enter_context(patch("src.pipeline.narrate_answer", AsyncMock(return_value=narrator_text)))
        stack.enter_context(patch(
            "src.pipeline.apply_output_guardrails",
            side_effect=lambda c, text: types.SimpleNamespace(text=text, actions=[]),
        ))
        stack.enter_context(patch("src.pipeline.build_citations", AsyncMock(return_value=[])))
        if scripted.get("force_no_fixtures"):
            stack.enter_context(patch(
                "src.planning.result_finisher.build_result_fixtures",
                side_effect=RuntimeError("forced fixtures failure"),
            ))
        stack.enter_context(patch("src.pipeline.validate_tool_call_against_bundle", return_value=validation_issues))
        stack.enter_context(patch("src.pipeline.invalid_plan_message", return_value="Those fields could not be used."))
        stack.enter_context(patch("src.pipeline.validation_trace", return_value={"status": "invalid", "issues": []}))
        stack.enter_context(patch(
            "src.pipeline.check_query_complexity",
            side_effect=lambda cfg, call: "complexity" if getattr(cfg, "max_query_complexity", 0) else None,
        ))
        outcome = await run_turn(
            db=db,
            cfg=cfg,
            conversation=conv,
            user_message=scenario["question"],
            jwt_token="jwt",
            publisher=publisher,
        )
    await publisher.close()
    return outcome, adapter.complete


def _check_expect(scenario: dict[str, Any], outcome: Any, adapter_complete: Any) -> tuple[bool, str]:
    expect = scenario.get("expect") or {}
    wanted_exit = expect.get("exit")
    if wanted_exit == "ok" and outcome.status != "ok":
        return False, f"status {outcome.status} answer={outcome.answer_text!r}"
    if wanted_exit == "refused" and outcome.status != "refused":
        return False, f"status {outcome.status}"
    if wanted_exit == "clarify" and outcome.status != "clarify":
        return False, f"status {outcome.status}"
    if wanted_exit == "error" and outcome.status != "error":
        return False, f"status {outcome.status}"
    if wanted_exit == "judge_blocked" and outcome.status != "judge_blocked":
        return False, f"status {outcome.status} (judge is API-layer; pipeline status {outcome.status})"
    reason = expect.get("reason")
    if reason:
        plan = outcome.plan or {}
        actions = outcome.guardrail_actions or []
        hay = json.dumps({"plan": plan, "actions": actions})
        if reason not in hay and reason not in (outcome.answer_text or ""):
            return False, f"missing reason {reason} in {hay}"
    if expect.get("model_calls") == 0 and adapter_complete.call_count:
        return False, f"expected zero model calls, got {adapter_complete.call_count}"
    if expect.get("not_reason"):
        hay = json.dumps(outcome.plan or {}) + json.dumps(outcome.guardrail_actions or [])
        if expect["not_reason"] in hay:
            return False, f"false refusal {expect['not_reason']}"
    # Bug-10118 (F08): compare expect.plan against the nested query payload.
    plan_expect = expect.get("plan")
    if isinstance(plan_expect, dict) and not scenario_plan_matches(plan_expect, outcome.plan):
        return False, f"plan mismatch, expected {plan_expect!r}"
    fixtures_expect = expect.get("fixtures") or {}
    shape = ((outcome.semantic_query or {}) if isinstance(outcome.semantic_query, dict) else {}).get("shape") or {}
    fixtures_payload = shape.get("fixtures") if isinstance(shape, dict) else None
    if "row_count" in fixtures_expect:
        # Prefer actual fixtures payload over result counts alone.
        actual = None
        if isinstance(fixtures_payload, dict):
            actual = fixtures_payload.get("row_count")
        if actual is None:
            actual = getattr(outcome, "result_row_count", None)
        if actual is None:
            actual = outcome.rows_returned
        if actual != fixtures_expect["row_count"]:
            return False, f"fixture row_count {actual} != {fixtures_expect['row_count']}"
    if expect.get("judge") == "skipped":
        marker = getattr(outcome, "judge_verdict", "missing")
        diagnostics = getattr(outcome, "diagnostics", None) or {}
        if marker is not None or diagnostics.get("judge") != "skipped (disabled)":
            return False, "judge off short-circuit is not implemented"
    elif expect.get("judge") in {"pass", "fail", "warn", "unknown"}:
        # Bug-10118: run_turn Mode R does not execute Stage D. Always fail this
        # assertion so catalogue rows stay expected_fail until API replay exists.
        return False, (
            f"expect.judge={expect['judge']!r} requires API-level Stage D replay"
        )
    if expect.get("repairable"):
        return False, "structured repairable judge field is not implemented"
    if expect.get("guardrail_layer"):
        layers = [a.get("layer") for a in (outcome.guardrail_actions or []) if isinstance(a, dict)]
        if expect["guardrail_layer"] not in layers:
            return False, f"guardrail layer {expect['guardrail_layer']} not in {layers}"
    if expect.get("stream_repair"):
        return False, "streaming narration repair is not implemented"
    if expect.get("presentation") == "none":
        if shape.get("presentation_reason") != "empty_result":
            return False, "empty_result presentation is not recorded"
    if expect.get("presentation") == "kpi":
        if '{"action"' in (outcome.answer_text or ""):
            return False, "control record leaked into the answer"
        # Require the resolved presentation when the pipeline recorded it.
        chart = outcome.chart_type
        recorded = shape.get("chart_type") if isinstance(shape, dict) else None
        if chart not in {None, "kpi"} and recorded not in {None, "kpi"}:
            return False, f"presentation wanted kpi, got chart_type={chart!r}"
    if expect.get("presentation_fallback") == "narration_dump":
        if shape.get("presentation_fallback") != "narration_dump":
            return False, "narration dump is not implemented"
    allowed = expect.get("presentation_any_of")
    if allowed:
        chart = outcome.chart_type
        if chart not in allowed and (chart or "table") not in allowed:
            return False, f"presentation {chart!r} not in {allowed}"
    if expect.get("presentation") == "none" and outcome.chart_type:
        return False, f"wanted no visual, got {outcome.chart_type}"
    for token in expect.get("answer_must_contain_from_rows") or []:
        # Bug-10118: require values from the named result columns in the answer
        # text itself — never treat result_sample membership as success.
        sample = outcome.result_sample or []
        values: list[str] = []
        if isinstance(sample, list):
            for row in sample:
                if isinstance(row, dict) and token in row and row[token] is not None:
                    values.append(str(row[token]))
        answer = outcome.answer_text or ""
        if values:
            if not any(value in answer for value in values):
                return False, f"answer missing value for {token} from rows {values!r}"
        elif token not in answer:
            return False, f"answer missing {token}"
    return True, ""
