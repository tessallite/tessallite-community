"""The query router's reason for declining a plan goes back to the planner.

When the router declines a plan with its own reason (a field combination, a
period, a shape the model cannot answer), the planner gets that reason,
unchanged, for one corrected plan. A second refusal stands, and the user is
given the router's reason. An access refusal (403) is never planned around.

Test escape: a declined plan ended the turn with a general "try rephrasing"
text, so no test asked what the planner or the user was told. Guard: this
file. Tier: T2.
"""
from __future__ import annotations

import json
import types
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shared.db.models import AgentConversation
from src.exec.query import (
    QueryExecutionError,
    RouterPlanRefusalError,
    RouterRefusalError,
    RouterWaitTimeoutError,
    SourceCancelledError,
    SourceConfigurationError,
    SourceUnavailableError,
    execute_query,
)
from src.pipeline import _replan_after_router_refusal, run_turn
from src.planning.validation import router_refusal_feedback_for_correction
from src.sse.events import EventPublisher
from src.tools.spec import QueryToolCall, parse_tool_call

from src.planning.model_first import build_fingerprint_index
from tests.test_plan_validation import MODEL_ID, _bundle, _profile, _query
from .test_agent_query_attribution import _measure_row

_REASON = (
    "Model \"Model Z\" selected semantic program is unavailable: this version "
    "answers one composite measure per query; request the others separately"
)


def _declined(reason: str = _REASON) -> RouterPlanRefusalError:
    return RouterPlanRefusalError(
        f"Query rejected by router (HTTP 422): {reason}",
        public_message=reason, error_type="composed_query_unsupported",
    )


def _raw(**overrides) -> str:
    plan = {
        "model_id": str(MODEL_ID), "measures": ["revenue"], "dimensions": ["country"],
        "where": [], "having": [], "sort": [], "limit": 100,
    }
    plan.update(overrides)
    return json.dumps({"query": plan})


def _cfg():
    return types.SimpleNamespace(
        id=uuid.uuid4(), project_id=uuid.uuid4(), judge_mode="async",
        safety_policy="", max_query_complexity=0,
    )


# -- the executor: which refusals carry a reason for the planner ----------------

class _Client:
    response: dict = {}
    status = 422

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, headers=None):
        body, status = type(self).response, type(self).status
        return type("Response", (), {
            "status_code": status, "text": str(body), "json": lambda self: body,
        })()


async def _execute(response: dict, status: int = 422):
    client = type("Client", (_Client,), {"response": response, "status": status})
    db = AsyncMock()
    db.get = AsyncMock(return_value=types.SimpleNamespace(
        id=MODEL_ID, name="m", slug="m", project_id=uuid.uuid4(),
    ))
    result = MagicMock()
    result.all.return_value = [_measure_row()]
    db.execute = AsyncMock(return_value=result)
    with patch("src.exec.query.httpx.AsyncClient", client):
        return await execute_query(db, _query(), "jwt", allowed_model_ids={MODEL_ID})


@pytest.mark.asyncio
async def test_a_422_with_the_routers_reason_carries_it_for_the_planner():
    with pytest.raises(RouterPlanRefusalError) as caught:
        await _execute({"detail": {"message": _REASON, "error_type": "composed_query_unsupported"}})
    assert caught.value.public_message == _REASON
    assert caught.value.error_type == "composed_query_unsupported"
    # Every other caller still sees an ordinary rejected query.
    assert isinstance(caught.value, QueryExecutionError)
    assert str(caught.value).startswith("Query rejected by router (HTTP 422)")


@pytest.mark.asyncio
@pytest.mark.parametrize("response, status", [
    ({"detail": "plain text"}, 422),
    ({"detail": {"error_type": "x"}}, 422),
    ({"detail": {"message": _REASON}}, 400),
    ({"detail": {"message": _REASON}}, 500),
])
async def test_other_rejections_carry_no_reason_for_the_planner(response, status):
    with pytest.raises(QueryExecutionError) as caught:
        await _execute(response, status)
    assert not isinstance(caught.value, RouterPlanRefusalError)


@pytest.mark.asyncio
async def test_an_access_refusal_is_never_a_plan_refusal():
    with pytest.raises(RouterRefusalError) as caught:
        await _execute({"detail": {"message": "Object not available"}}, 403)
    assert not isinstance(caught.value, RouterPlanRefusalError)


# -- what the planner is told ----------------------------------------------------

def test_the_planner_is_given_the_routers_reason_unchanged():
    feedback = router_refusal_feedback_for_correction(_REASON, _bundle())
    assert _REASON in feedback
    assert "measures=revenue, revenue_ytd" in feedback


# -- the one corrected plan ------------------------------------------------------

async def _replan(
    corrected: str | None, call: QueryToolCall | None = None, cfg=None, question: str = "revenue by country",
):
    publisher = types.SimpleNamespace(publish=AsyncMock())
    correction = AsyncMock(return_value=corrected)
    with patch("src.pipeline._attempt_tool_call_correction", correction), \
         patch("src.pipeline._emit", AsyncMock()) as emit:
        result = await _replan_after_router_refusal(
            MagicMock(), call or _query(), _declined(), _bundle(), question,
            cfg or _cfg(), AsyncMock(), AgentConversation(id=uuid.uuid4()), {"input": 0, "output": 0}, publisher,
        )
    return result, correction, emit


@pytest.mark.asyncio
async def test_a_different_valid_plan_on_the_same_model_is_accepted():
    corrected = _raw(dimensions=["business_date"])
    result, correction, emit = await _replan(corrected)
    assert result is not None
    call, raw = result
    assert call.dimensions == ["business_date"] and raw == corrected
    assert _REASON in correction.await_args.args[2]
    # The planner can tell a field the user named from one it chose itself.
    assert 'Current question: "revenue by country"' in correction.await_args.args[2]
    assert emit.await_args.args[1] == "plan.repaired"


@pytest.mark.asyncio
@pytest.mark.parametrize("question, corrected, accepted", [
    # The user wrote this identifier: another field is not an answer to it.
    ("Show Gross_Margin_Index by country", {}, False),
    ("Show gross_margin_index by country", {"measures": ["revenue", "gross_margin_index"], "dimensions": []}, True),
    # A note about the name does not answer it either.
    ("Show gross_margin_index by country",
     {"question_pattern": {"id": "x", "slots": {"measure": "gross_margin_index"}}}, False),
    # The planner chose the name itself for the user's words.
    ("Show the margin index by country", {}, True),
])
async def test_a_field_the_user_named_is_not_replaced(question, corrected, accepted):
    """Bug-19576: figures of another measure were given for one that does not exist."""
    call = parse_tool_call(_raw(measures=["gross_margin_index"]))
    result, _correction, emit = await _replan(_raw(**corrected), call, question=question)
    assert (result is not None) is accepted
    if not accepted:
        assert emit.await_args.kwargs["validation"]["outcome"] == "named_field_replaced"


@pytest.mark.asyncio
@pytest.mark.parametrize("corrected, outcome, forbidden, expected_category", [
    (None, "no_correction", None, None),
    ("not json" * 10, "parse_error", "json", "LLM did not return JSON"),
    ('{"abcdefgh":{}}', "parse_error", "abcdefgh", "Unknown tool name"),
    (_raw(), "unchanged", None, None),
    (_raw(model_id=str(uuid.uuid4())), "not_a_query_on_the_same_model", None, None),
    (json.dumps({"refuse": {"reason": "x", "message": "y"}}), "not_a_query_on_the_same_model", None, None),
])
async def test_an_unusable_correction_leaves_the_refusal_standing(
    corrected, outcome, forbidden, expected_category, monkeypatch,
):
    from shared.config import bootstrap

    monkeypatch.setitem(bootstrap._SNAPSHOT, "agent.tool_diagnostic_chars", 4)
    result, _correction, emit = await _replan(corrected)
    assert result is None
    assert emit.await_args.args[1] == "plan.repair_failed"
    assert emit.await_args.kwargs["validation"]["outcome"] == outcome
    if outcome == "parse_error":
        detail = emit.await_args.kwargs["validation"]["detail"]
        assert expected_category in detail
        assert corrected[:4] in detail
        assert forbidden not in detail


@pytest.mark.asyncio
async def test_a_corrected_plan_that_fails_the_plan_checks_is_not_run():
    issue = types.SimpleNamespace(reason="any", repairable=False)
    with patch("src.pipeline.validate_tool_call_against_bundle", return_value=[issue]):
        result, _correction, emit = await _replan(_raw(dimensions=["business_date"]))
    assert result is None
    assert emit.await_args.kwargs["validation"]["outcome"] == "invalid"


@pytest.mark.asyncio
async def test_a_corrected_plan_over_the_complexity_limit_is_not_run():
    cfg = _cfg()
    cfg.max_query_complexity = 1
    result, _correction, emit = await _replan(_raw(dimensions=["business_date"]), cfg=cfg)
    assert result is None
    assert emit.await_args.kwargs["validation"]["outcome"] == "too_complex"


# -- a whole turn ----------------------------------------------------------------

async def _turn(execute_side_effect, corrected: str | None, *, publisher=None,
                visible=True, mode="async", initial=None, profile=None):
    cfg = _cfg()
    cfg.judge_mode = mode
    cfg.show_semantic_query = visible
    adapter = AsyncMock()
    adapter.complete = AsyncMock(return_value=initial or _raw())
    adapter.last_usage = {"input_tokens": 10, "output_tokens": 5}
    conversation = types.SimpleNamespace(id=uuid.uuid4(), persona_id=None, pinned_model_id=None)
    correction = AsyncMock(return_value=corrected)
    execute = AsyncMock(side_effect=execute_side_effect)
    with patch("src.pipeline.assemble_prompt", AsyncMock(return_value=_bundle(profile))), \
         patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[
             types.SimpleNamespace(provider="test", model_name="planner", timeout_seconds=30)
         ])), \
         patch("src.pipeline.build_adapter", return_value=adapter), \
         patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a), \
         patch("src.pipeline.check_budget", AsyncMock(return_value=None)), \
         patch("src.pipeline._attempt_tool_call_correction", correction), \
         patch("src.pipeline.execute_query", execute):
        outcome = await run_turn(
            db=AsyncMock(), cfg=cfg, conversation=conversation, publisher=publisher,
            user_message="revenue by country", jwt_token="token",
        )
    return outcome, execute, correction


@pytest.mark.asyncio
@pytest.mark.parametrize("visible", [False, True])
@pytest.mark.parametrize("mode, event", [
    ("async", "plan.raw"),
    ("off", "plan.pre_validation_repaired"),
    ("off", "plan.repaired"),
    ("async", "plan.repair_failed"),
])
async def test_stream_applies_query_visibility_to_validation_and_replanning(visible, mode, event):
    publisher = EventPublisher()
    initial = _raw(model_id=str(uuid.uuid4())) if event == "plan.raw" else _raw()
    profile = None
    if event == "plan.pre_validation_repaired":
        profile = _profile(dimensions=["country", "country_upper"], sortable=["country", "revenue"])
        profile.physical_columns = {"country": "country"}
        profile.dimension_fingerprints = build_fingerprint_index({"country_upper": 'UPPER("country")'})
        initial = _raw(dimensions=[
            {"expr": {"fn": "upper", "args": [{"field": "country"}]}, "alias": "land"},
        ])
    correction = _raw(dimensions=["business_date"]) if event == "plan.repaired" else None
    outcome, _, _ = await _turn(
        [_declined(), _declined()], correction, publisher=publisher,
        visible=visible, mode=mode, initial=initial, profile=profile,
    )
    await publisher.close()
    events = [item async for item in publisher.drain()]
    assert outcome.status == "refused" and outcome.plan
    assert any(item.name == "turn.started" for item in events)
    if visible:
        assert any(item.name == event and item.data["plan"] for item in events)
    else:
        assert not any(item.name.startswith("plan.") for item in events)
        assert all("plan" not in item.data and "validation" not in item.data for item in events)


@pytest.mark.asyncio
async def test_a_second_refusal_ends_the_turn_with_the_routers_reason():
    second = "The time field 'x' is built on a different date than the period figure."
    outcome, execute, correction = await _turn(
        [_declined(), _declined(second)], _raw(dimensions=["business_date"]),
    )
    assert outcome.status == "refused"
    assert outcome.answer_text == second
    assert execute.await_count == 2 and correction.await_count == 1
    assert outcome.plan["query"]["dimensions"] == ["business_date"]
    assert outcome.guardrail_actions[0]["reason"] == "owner_declined_plan"


@pytest.mark.asyncio
async def test_without_a_usable_correction_the_query_is_run_once():
    outcome, execute, _correction = await _turn([_declined()], _raw())
    assert outcome.status == "refused"
    assert outcome.answer_text == _REASON
    assert execute.await_count == 1


@pytest.mark.asyncio
async def test_an_access_refusal_is_not_given_to_the_planner():
    outcome, execute, correction = await _turn([RouterRefusalError("Object not available")], _raw())
    assert outcome.status == "refused" and outcome.answer_text == "Object not available"
    assert execute.await_count == 1 and correction.await_count == 0


@pytest.mark.asyncio
async def test_measures_not_available_by_dimensions_is_shown_as_it_is_with_no_second_plan():
    sentence = "The measures settled_amount are not available by the dimensions campaign in model Model Z."
    refusal = RouterPlanRefusalError(
        f"Query rejected by router (HTTP 422): {sentence}",
        public_message=sentence, error_type="measures_not_available_by_dimensions",
    )
    outcome, execute, correction = await _turn([refusal], _raw(dimensions=["business_date"]))
    assert outcome.status == "refused"
    assert outcome.answer_text == sentence
    assert execute.await_count == 1 and correction.await_count == 0


# -- a source the router cannot reach (Bug-10520, Bug-7355) ----------------------

_LEAK = 'relation "secret_schema.fct" does not exist; host=db.internal'


@pytest.mark.asyncio
@pytest.mark.parametrize("status, typed", [
    (502, True), (503, True), (504, True), (500, False), (422, False), (400, False),
])
async def test_only_the_routers_source_fault_statuses_mean_source_unavailable(status, typed):
    with pytest.raises(QueryExecutionError) as caught:
        await _execute({"detail": _LEAK}, status)
    assert isinstance(caught.value, SourceUnavailableError) is typed
    # A bare 502 does not prove permanence; only the router's known safe
    # object/function/permission messages earn configuration wording.
    assert isinstance(caught.value, SourceConfigurationError) is False
    assert isinstance(caught.value, SourceCancelledError) is (status == 504)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault_name", ["OBJECT_MISSING", "FUNCTION_MISSING", "PERMISSION_DENIED"])
async def test_known_permanent_source_faults_keep_configuration_classification(fault_name):
    from shared.error_sanitizer import CLIENT_MESSAGES, SourceFault
    fault = getattr(SourceFault, fault_name)
    with pytest.raises(SourceConfigurationError):
        await _execute({"detail": CLIENT_MESSAGES[fault]}, 502)


@pytest.mark.asyncio
async def test_unclassified_router_502_and_snapshot_unavailable_503_are_explained_conservatively():
    # Neither status proves source provenance or whether the condition is permanent.
    expected = (
        "The query service reported a problem and could not complete this request. "
        "The question may be fine. Please ask your administrator to investigate "
        "the query service."
    )
    for error in (
        SourceConfigurationError(f"Query rejected by router (HTTP 502): {_LEAK}"),
        SourceUnavailableError(f"Query rejected by router (HTTP 503): {_LEAK}"),
    ):
        outcome, execute, correction = await _turn(
            [error], _raw(dimensions=["business_date"]),
        )
        assert outcome.status == "error"
        assert outcome.answer_text == expected
        assert "not a temporary outage" not in outcome.answer_text
        assert "data source" not in outcome.answer_text.lower()
        assert "secret_schema" not in outcome.answer_text and "db.internal" not in outcome.answer_text
        assert outcome.guardrail_actions[0]["reason"] == "query_service_error"
        assert execute.await_count == 1 and correction.await_count == 0


@pytest.mark.asyncio
async def test_an_unavailable_source_ends_the_turn_without_a_rephrase_or_a_second_plan():
    outcome, execute, correction = await _turn(
        [SourceUnavailableError(f"Query rejected by router (HTTP 502): {_LEAK}")],
        _raw(dimensions=["business_date"]),
    )
    assert outcome.status == "error"
    assert "query service reported a problem" in outcome.answer_text.lower()
    assert "try rephrasing" not in outcome.answer_text.lower()
    assert "secret_schema" not in outcome.answer_text and "db.internal" not in outcome.answer_text
    assert outcome.guardrail_actions[0]["reason"] == "query_service_error"
    assert execute.await_count == 1 and correction.await_count == 0


@pytest.mark.asyncio
async def test_a_cancelled_source_query_is_typed_as_cancelled():
    # Bug-11468: the router's 504 (source cancelled or timed out).
    with pytest.raises(SourceCancelledError):
        await _execute({"detail": _LEAK}, 504)


@pytest.mark.asyncio
async def test_the_router_call_waits_the_configured_time_and_a_read_timeout_is_not_a_cancel():
    # Bug-11529: the wait is a setting above the router's own source timeout,
    # so the router's 504 can arrive. Bug-11729: running out of it means only
    # that the agent stopped waiting, not that the query was cancelled.
    import httpx
    from src.exec.query import settings

    seen = {}

    class _Slow(_Client):
        def __init__(self, *args, **kwargs):
            seen.update(kwargs)

        async def post(self, url, json=None, headers=None):
            raise httpx.ReadTimeout("timed out")

    db = AsyncMock()
    db.get = AsyncMock(return_value=types.SimpleNamespace(
        id=MODEL_ID, name="m", slug="m", project_id=uuid.uuid4(),
    ))
    result = MagicMock()
    result.all.return_value = [_measure_row()]
    db.execute = AsyncMock(return_value=result)
    with patch("src.exec.query.httpx.AsyncClient", _Slow), pytest.raises(RouterWaitTimeoutError) as caught:
        await execute_query(db, _query(), "jwt", allowed_model_ids={MODEL_ID})
    assert not isinstance(caught.value, SourceCancelledError)
    assert seen["timeout"] == settings.AGENT_QUERY_ROUTER_TIMEOUT_SECONDS
    from shared.config.registry import REGISTRY
    source_timeout = REGISTRY[("system", "query.statement_timeout_seconds")].default
    assert settings.AGENT_QUERY_ROUTER_TIMEOUT_SECONDS > source_timeout


@pytest.mark.asyncio
async def test_a_cancelled_query_ends_the_turn_with_a_timeout_message():
    outcome, execute, correction = await _turn(
        [SourceCancelledError(f"Query rejected by router (HTTP 504): {_LEAK}")],
        _raw(dimensions=["business_date"]),
    )
    assert outcome.status == "error"
    assert "took too long" in outcome.answer_text
    assert "not available" not in outcome.answer_text
    assert "rephras" not in outcome.answer_text.lower()
    assert "secret_schema" not in outcome.answer_text
    assert outcome.guardrail_actions[0]["reason"] == "source_cancelled"
    assert execute.await_count == 1 and correction.await_count == 0


@pytest.mark.asyncio
async def test_an_agent_wait_timeout_says_the_query_state_is_unknown():
    # Bug-11729: the agent stopped waiting; the query may still be running.
    outcome, execute, correction = await _turn(
        [RouterWaitTimeoutError("No query router answer in time: timed out")],
        _raw(dimensions=["business_date"]),
    )
    assert outcome.status == "error"
    assert "stopped waiting" in outcome.answer_text
    assert "cannot confirm whether the query was stopped" in outcome.answer_text
    assert "was stopped before it finished" not in outcome.answer_text
    assert "rephras" not in outcome.answer_text.lower()
    assert outcome.guardrail_actions[0]["reason"] == "router_wait_timeout"
    assert execute.await_count == 1 and correction.await_count == 0


# -- a value used before it is totalled (Bug-11400) --------------------------------

_UNGROUPED = ("This query selects a column that is neither grouped nor aggregated. "
              "Inside a subquery or CTE a measure is a per-row value; aggregate it explicitly")


@pytest.mark.asyncio
async def test_an_ungrouped_column_is_a_plan_refusal_the_planner_can_correct():
    from src.exec.query import UNGROUPED_COLUMN, UNGROUPED_COLUMN_MESSAGE

    with pytest.raises(RouterPlanRefusalError) as caught:
        await _execute({"detail": _UNGROUPED}, 422)
    assert caught.value.error_type == UNGROUPED_COLUMN
    assert caught.value.planner_reason == _UNGROUPED
    assert caught.value.public_message == UNGROUPED_COLUMN_MESSAGE
    assert "threshold" not in UNGROUPED_COLUMN_MESSAGE


@pytest.mark.asyncio
async def test_an_ungrouped_column_gets_one_corrected_plan_with_the_routers_wording():
    from src.exec.query import UNGROUPED_COLUMN, UNGROUPED_COLUMN_MESSAGE

    refusal = RouterPlanRefusalError(
        f"Query rejected by router (HTTP 422): {_UNGROUPED}",
        public_message=UNGROUPED_COLUMN_MESSAGE, error_type=UNGROUPED_COLUMN,
        planner_reason=_UNGROUPED,
    )
    outcome, execute, correction = await _turn([refusal, refusal], _raw(dimensions=["business_date"]))
    assert execute.await_count == 2 and correction.await_count == 1
    assert _UNGROUPED in correction.await_args.args[2]
    assert outcome.status == "refused" and outcome.answer_text == UNGROUPED_COLUMN_MESSAGE


@pytest.mark.asyncio
async def test_router_statement_timeout_is_an_error_without_replanning_or_cancellation_claim():
    # Bug-11893: this is the exact HTTP/body shape produced for QueryTimeoutError.
    with pytest.raises(QueryExecutionError) as caught:
        await _execute({"detail": "Source query exceeded 120s statement timeout. " + _LEAK}, 408)
    outcome, execute, correction = await _turn(
        [caught.value], _raw(dimensions=["business_date"]),
    )
    assert outcome.status == "error"
    assert "time limit" in outcome.answer_text
    assert "rephras" not in outcome.answer_text.lower()
    assert "was stopped before it finished" not in outcome.answer_text
    assert "cannot confirm whether the query was stopped" in outcome.answer_text
    assert "secret_schema" not in outcome.answer_text and "db.internal" not in outcome.answer_text
    assert outcome.guardrail_actions[0]["reason"] == "router_query_timeout"
    assert execute.await_count == 1 and correction.await_count == 0
    assert isinstance(caught.value, SourceUnavailableError)
    assert not isinstance(caught.value, (RouterWaitTimeoutError, SourceCancelledError, RouterPlanRefusalError))
