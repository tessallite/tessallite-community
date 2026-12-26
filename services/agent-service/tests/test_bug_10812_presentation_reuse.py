"""Presentation-only follow-ups ask the earlier question again (Bug-10812, Bug-11321).

The earlier turn's query plan runs through the governed query once more and is
shown the way the user asked. No execution receipt is looked up.
"""
from __future__ import annotations

import json
import types
import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.exec.query import QueryExecution
from src.exec.result_reuse import (
    MODEL_NOT_AVAILABLE,
    NO_PRIOR_RESULT,
    PresentationReuse,
    ReuseLimitation,
    bind_presentation_reuse,
    stamp_presentation_reuse,
)
from src.pipeline import TurnOutcome, run_turn
from src.planning.contracts import ShapeContract
from src.planning.enums import AnalyticalShape, ValueRole
from src.tools.spec import PresentResultToolCall, ToolCallParseError, parse_tool_call


def test_present_result_tool_parses_and_rejects_scope():
    call = parse_tool_call('{"present_result": {"presentation": "table"}}')
    assert isinstance(call, PresentResultToolCall)
    assert call.presentation == "table"
    with pytest.raises(ToolCallParseError, match="semantic follow-up"):
        parse_tool_call(
            '{"present_result": {"presentation": "table", "where": [{"name": "region", "op": "eq", "value": "LATAM"}]}}'
        )


def _prior_turn(model_id, **overrides):
    turn = types.SimpleNamespace(
        id=uuid.uuid4(), turn_index=0, status="ok",
        result_meta={"result_id": str(uuid.uuid4()), "completeness": "complete"},
        llm_plan={"query": {
            "model_id": str(model_id), "measures": ["budget_amount"],
            "dimensions": ["region"], "where": [], "having": [],
            "sort": [{"name": "budget_amount", "direction": "desc"}],
        }},
        semantic_query={"executed_sql": "SELECT 1"},
        route="source", routed_sql=None,
    )
    for key, value in overrides.items():
        setattr(turn, key, value)
    return turn


def _db_with_turns(turns):
    db = AsyncMock()
    rows = MagicMock()
    rows.scalars.return_value.all.return_value = turns
    db.execute.return_value = rows
    return db


@pytest.mark.asyncio
async def test_bind_returns_the_earlier_question_and_looks_up_no_receipt():
    model_id = uuid.uuid4()
    # The earlier turn carries no receipt identifier at all: it is not needed.
    out = await bind_presentation_reuse(
        _db_with_turns([_prior_turn(model_id)]), conversation_id=uuid.uuid4(),
        request=PresentResultToolCall(presentation="table"),
        allowed_model_ids={model_id},
    )
    assert isinstance(out, PresentationReuse)
    assert out.call.measures == ["budget_amount"] and out.call.dimensions == ["region"]
    assert out.trace()["analytical_execution"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("turns, allowed, reason", [
    ("none", True, NO_PRIOR_RESULT),
    ("one", False, MODEL_NOT_AVAILABLE),
])
async def test_bind_explains_why_the_earlier_question_cannot_be_asked_again(turns, allowed, reason):
    model_id = uuid.uuid4()
    out = await bind_presentation_reuse(
        _db_with_turns([] if turns == "none" else [_prior_turn(model_id)]),
        conversation_id=uuid.uuid4(),
        request=PresentResultToolCall(presentation="table"),
        allowed_model_ids={model_id} if allowed else set(),
    )
    assert isinstance(out, ReuseLimitation) and out.reason == reason


def test_stamp_records_the_rerun_and_keeps_the_new_result_identity():
    new_id = str(uuid.uuid4())
    reuse = PresentationReuse(
        request=PresentResultToolCall(presentation="table"), call=MagicMock(),
        source_turn_id=str(uuid.uuid4()), source_turn_index=0,
        source_plan={"query": {"model_id": "m", "measures": ["budget_amount"]}},
    )
    outcome = TurnOutcome(
        answer_text="table", status="ok", plan={"query": {"model_id": "m"}},
        semantic_query={"model_id": "m", "executed_sql": "SELECT 1"},
        routed_sql=None, route="source", rows_returned=1, guardrail_actions=[],
        result_meta={"result_id": new_id},
    )
    stamp_presentation_reuse(outcome, reuse)
    assert outcome.result_meta["result_id"] == new_id
    assert outcome.result_meta["presentation_reuse"]["analytical_execution"] is True
    assert outcome.plan["presentation_reuse"]["presentation"] == "table"
    assert "receipt_id" not in json.dumps([outcome.plan, outcome.result_meta, outcome.semantic_query])
    assert any(a["layer"] == "presentation_reuse" and a["action"] == "rerun" for a in outcome.guardrail_actions)


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_boundary", [False, True, "expanded"])
async def test_run_turn_present_result_runs_the_earlier_question_again(saved_boundary):
    model_id = uuid.uuid4()
    result_id = str(uuid.uuid4())
    receipt_id = str(uuid.uuid4())
    rows = [
        {"region": "EMEA", "budget_amount": 500},
        {"region": "NA", "budget_amount": 300},
        {"region": "LATAM", "budget_amount": 100},
    ]
    boundary = None
    if saved_boundary:
        rows.append({"region": "APAC", "budget_amount": 100})
        boundary = {
            "sort_metric": "budget_amount", "direction": "desc",
            "limit": 3, "limit_explicit": True,
            "boundary_value": 100, "boundary_tie_count": 2,
            "tie_at_boundary": True, "tie_set_complete": True,
            "tie_cap_reached": False,
        }
    if saved_boundary == "expanded":
        # Bug-11200: multiple lower-ranked rows were discarded by expansion.
        rows = [{"region": str(i), "budget_amount": 100 - i} for i in range(9)]
        rows += [{"region": str(i), "budget_amount": 90} for i in range(9, 15)]
        boundary.update(limit=10, boundary_value=90, boundary_tie_count=6)
    prior = types.SimpleNamespace(
        id=uuid.uuid4(), turn_index=0, status="ok",
        result_meta={
            "result_id": result_id, "completeness": "complete",
            "effective_row_limit": 100, "version": 1,
        },
        query_result_sample=rows, query_result_rows=len(rows),
        llm_plan={"query": {
            "model_id": str(model_id), "measures": ["budget_amount"],
            "dimensions": ["region"], "where": [], "having": [],
            "sort": [{"name": "budget_amount", "direction": "desc"}],
        }},
        semantic_query={
            "receipt_id": receipt_id,
            "result_columns": ["region", "budget_amount"],
            "executed_sql": "SELECT region, SUM(budget_amount) FROM budget GROUP BY 1",
            "bound_source_columns": [],
        },
        route="source", routed_sql=None,
    )
    if saved_boundary:
        # Bug-11196: re-presenting an already executed ranking must retain
        # executor facts through the finisher, narrator and durable trace.
        prior.llm_plan["query"].update(limit=3, limit_explicit=True)
        prior.semantic_query["shape"] = {"fixtures": {"ranking": boundary}}
    if saved_boundary == "expanded":
        prior.llm_plan["query"].update(limit=10)
        prior.semantic_query.update(retained_rows_returned=15, router_rows_returned=22)
    adapter = MagicMock()
    adapter.complete = AsyncMock(
        return_value=json.dumps({"present_result": {"presentation": "table"}})
    )
    adapter.last_usage = {"input_tokens": 1, "output_tokens": 1}
    cfg = types.SimpleNamespace(
        project_id=uuid.uuid4(), judge_mode="off", max_query_complexity=0,
        safety_policy="", chart_type_selector="auto", include_data_table=True, chart_renderer="html",
        agent_output_format="plain", show_thought_process=True,
    )
    conv = types.SimpleNamespace(
        id=uuid.uuid4(), persona_id=None, pinned_model_id=None, model_personas={},
    )
    bundle = types.SimpleNamespace(
        system="system", user="question", narration_system="narrator",
        allow_list_model_ids={model_id}, prior_questions=[], persona_scopes=None,
        model_profiles=[], model_personas={}, reference_dates={},
    )
    db = AsyncMock()
    access = {
        "status": "authorised", "http_status": 200,
        "receipt_model_id": str(model_id),
        "receipt_rows_returned": len(rows),
        "receipt_columns": ["region", "budget_amount"],
        "owner": "query-router receipts",
    }
    if saved_boundary == "expanded":
        access["receipt_rows_returned"] = 22

    async def _db_get(model, key):
        if model.__name__ == "Model":
            return types.SimpleNamespace(display_name="Budget", slug="budget")
        return None

    db.get = AsyncMock(side_effect=_db_get)

    turns_q = MagicMock()
    turns_q.scalars.return_value.all.return_value = [prior]
    known = MagicMock()
    known.all.return_value = []
    if saved_boundary:
        column_ids = [uuid.uuid4(), uuid.uuid4()]
        prior.semantic_query["bound_source_columns"] = [
            {"model_id": str(model_id), "column_id": str(column_id)}
            for column_id in column_ids
        ]
        known.all.return_value = [(model_id, column_id) for column_id in column_ids]
    db.execute = AsyncMock(side_effect=[turns_q, known, known])

    finishing = types.SimpleNamespace(
        dict_rows=rows, fixtures=None, fixtures_payload=None,
        presentation_plan=types.SimpleNamespace(
            fixed_presentation="table", fixed_reason="charts_off",
            fixed_shape_id="guard", dump=False, dump_cause=None,
            as_payload=lambda: [], offered=[],
        ),
        eligible_payload=[],
        fixed_presentation_payload={
            "presentation": "table", "reason": "charts_off", "shape_id": "guard",
        },
        dump=False, dump_cause=None,
    )
    contract = ShapeContract(
        shape=AnalyticalShape.DETAIL_TABLE,
        required_axes=[],
        optional_axes=[],
        value_role=ValueRole.RECORD_FIELDS,
        chart_preference=None,
        table_required=True,
        renderer_binding={},
        data_quality_checks=[],
        narration_fact_contract="table",
        shape_id="guard",
    )
    narration = (
        '{"action":"answer","shape_id":"guard","presentation":"table"}\n'
        "Here is that same result as a table."
    )
    if saved_boundary:
        finishing.fixtures_payload = {"row_count": len(rows), "ranking": boundary}
    prepare = MagicMock(return_value=finishing)
    narrate = AsyncMock(return_value=narration)
    patches = [
        patch("src.pipeline.scan_input_message", return_value=types.SimpleNamespace(ok=True)),
        patch("src.pipeline.assemble_prompt", AsyncMock(return_value=bundle)),
        patch(
            "src.pipeline.resolve_agent_llm_failover_configs",
            AsyncMock(return_value=[types.SimpleNamespace(provider="test", model_name="test", timeout_seconds=30)]),
        ),
        patch("src.pipeline.check_budget", AsyncMock(return_value=None)),
        patch("src.pipeline.build_adapter", return_value=adapter),
        patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a),
        patch("shared.semantic.ai_disclosure.tagged_column_ids", AsyncMock(return_value=set())),
        patch("src.pipeline.narrate_answer", narrate),
        patch("src.pipeline.narrate_answer_stream", AsyncMock()),
        patch(
            "src.pipeline.apply_output_guardrails",
            return_value=types.SimpleNamespace(text="Here is that same result as a table.", actions=[]),
        ),
        patch("src.pipeline.build_citations", AsyncMock(return_value=[])),
        patch("src.pipeline.model_reference", return_value=(None, None)),
        patch("src.pipeline.model_narration_system", return_value="narrator"),
        patch("src.pipeline.prepare_result_finishing", prepare),
        patch("src.pipeline._registry_from_bundle", return_value=[types.SimpleNamespace(id="guard")]),
        patch("src.pipeline.load_shape_registry", return_value=[]),
        patch("src.pipeline._field_roles_for_query_call", return_value=[]),
        patch("src.pipeline.contract_for_presentation", return_value=contract),
    ]
    execute = AsyncMock(return_value=QueryExecution(
        sql="SELECT region, SUM(budget_amount) FROM budget GROUP BY 1",
        columns=["region", "budget_amount"], rows=rows, governed_rows=rows,
        rows_returned=len(rows), route_type="source", routed_sql=None,
        aggregate_id=None, pocket_id=None, execution_ms=3,
        bound_source_columns=prior.semantic_query["bound_source_columns"],
        applied_limit=100, ranking_boundary=boundary,
        measure_formats={"budget_amount": "#,##0.00 €"},
    ))
    with ExitStack() as stack:
        for item in patches:
            stack.enter_context(item)
        stack.enter_context(patch("src.pipeline.execute_query", execute))
        outcome = await run_turn(
            db=db, cfg=cfg, conversation=conv,
            user_message="Show exactly that same result as a table without changing the analysis.",
            jwt_token="tok",
        )
    # The earlier question is asked again through the governed query.
    execute.assert_awaited_once()
    rerun = next(v for v in list(execute.await_args.args) + list(execute.await_args.kwargs.values())
                 if getattr(v, "measures", None) == ["budget_amount"])
    assert rerun.dimensions == ["region"]
    assert outcome.status == "ok"
    assert outcome.result_meta["result_id"] != result_id
    assert outcome.result_meta["presentation_reuse"]["analytical_execution"] is True
    assert outcome.plan["presentation_reuse"]["presentation"] == "table"
    assert "receipt_id" not in outcome.plan["presentation_reuse"]
    if saved_boundary:
        display = f"{rows[0]['budget_amount']:,.2f} €"
        assert f">{display}</td>" in outcome.rendered_output
        assert outcome.result_meta["table"]["table_display_rows"][0]["budget_amount"] == display
    else:
        narrate.assert_not_awaited()
        assert outcome.diagnostics["ai_disclosure"] == "result_values_withheld"



def test_previous_plan_hides_turn_markers_from_planner():
    from src.prompt.assembler import _normalise_previous_plan

    shown = _normalise_previous_plan({
        "query": {"model_id": "m", "measures": ["budget_amount"]},
        "presentation_reuse": {"source_result_id": "r"},
        "_async_review": True,
    })
    assert set(shown) == {"query"}
    assert shown["query"]["measures"] == ["budget_amount"]
