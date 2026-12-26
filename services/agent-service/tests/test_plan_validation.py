from __future__ import annotations

import json
import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from src.pipeline import (
    run_turn,
    _persisted_result_row_count,
)
from src.exec.query import QueryExecutionError
from src.planning.measure_metadata import MeasureRoleMetadata
from src.planning.validation import (
    apply_pre_validation_repairs,
    build_model_field_indexes,
    invalid_plan_message,
    validate_tool_call_against_bundle,
    validation_feedback_for_correction,
)
from src.tools.spec import QueryToolCall
from src.tools.expressions import normalize_dimensions


MODEL_ID = uuid.uuid4()


def _profile(
    *,
    model_id: uuid.UUID = MODEL_ID,
    measures: list[str] | None = None,
    dimensions: list[str] | None = None,
    filterable_where: list[str] | None = None,
    sortable: list[str] | None = None,
    measure_metadata: dict[str, MeasureRoleMetadata] | None = None,
    kpis: list[types.SimpleNamespace] | None = None,
):
    return types.SimpleNamespace(
        id=model_id,
        measure_names=measures or ["revenue", "revenue_ytd"],
        dimension_names=dimensions or ["country", "business_date"],
        filterable_where_names=filterable_where or ["country", "business_date"],
        sortable_names=sortable or ["country", "business_date", "revenue", "revenue_ytd"],
        measure_metadata=measure_metadata or {
            "revenue": MeasureRoleMetadata(name="revenue"),
            "revenue_ytd": MeasureRoleMetadata(
                name="revenue_ytd",
                variant_kind="ytd",
                variant_of_measure="revenue",
                resolved_calendar_id="cal-1",
                resolved_date_col_id="date-col-1",
            ),
        },
        kpis=kpis or [],
    )


def _bundle(profile=None, allow_ids=None, previous_plan=None):
    profile = profile or _profile()
    return types.SimpleNamespace(
        system="system",
        user="user",
        narration_system="narration",
        allow_list_model_ids=allow_ids or [profile.id],
        model_profiles=[profile],
        persona_scopes=None,
        prior_questions=[],
        previous_plan=previous_plan,
    )


def _query(**overrides):
    data = {
        "model_id": str(MODEL_ID),
        "measures": ["revenue"],
        "dimensions": ["country"],
        "where": [],
        "having": [],
        "sort": [],
        "limit": 100,
    }
    data.update(overrides)
    return QueryToolCall(**data)
















def test_known_zero_result_count_is_preserved_for_persistence():
    outcome = types.SimpleNamespace(result_row_count=0, rows_returned=12)
    assert _persisted_result_row_count(outcome) == 0


def test_missing_result_count_falls_back_to_rows_returned():
    outcome = types.SimpleNamespace(result_row_count=None, rows_returned=0)
    assert _persisted_result_row_count(outcome) == 0








def test_valid_grained_dimension_survives_validation():
    call = QueryToolCall(
        model_id=str(MODEL_ID),
        measures=["revenue"],
        dimensions=["business_date_month"],
        dimension_refs=None,
        where=[],
        having=[],
        sort=[{"name": "business_date_month", "direction": "asc"}],
        limit=100,
    )
    call.dimension_refs = normalize_dimensions([{"name": "business_date", "grain": "month"}])

    assert validate_tool_call_against_bundle(call, _bundle()) == []


def test_structured_where_field_availability_is_left_to_the_binder():
    # Bug-10393: the discovery list cannot distinguish an unknown field from
    # an explicitly requested curation-hidden field. Wrapped references reach
    # the same owner as bare ones; the binder rejects missing/denied fields.
    from src.tools.spec import parse_tool_call
    import json as _json
    call = parse_tool_call(_json.dumps({"query": {
        "model_id": str(MODEL_ID), "measures": ["revenue"], "dimensions": ["country"],
        "where": [{"left": {"fn": "lower", "args": [{"field": "ghost"}]},
                   "op": "eq", "right": {"literal": "x"}}],
        "having": [], "sort": [],
    }}))
    assert validate_tool_call_against_bundle(call, _bundle()) == []


def test_structured_projection_with_valid_fields_passes_validation():
    from src.tools.spec import parse_tool_call
    import json as _json
    call = parse_tool_call(_json.dumps({"query": {
        "model_id": str(MODEL_ID), "measures": [], "dimensions": ["country"],
        "projections": [{"expr": {"fn": "round",
                         "args": [{"field": "revenue"}, {"literal": 2}]}, "alias": "r"}],
        "where": [], "having": [], "sort": [],
    }}))
    assert validate_tool_call_against_bundle(call, _bundle()) == []


def test_structured_having_field_availability_is_left_to_the_binder():
    from src.tools.spec import parse_tool_call
    import json as _json
    call = parse_tool_call(_json.dumps({"query": {
        "model_id": str(MODEL_ID), "measures": ["revenue"], "dimensions": ["country"],
        "having": [{"left": {"fn": "sum", "args": [{"field": "phantom"}]},
                    "op": "gt", "right": {"literal": 1}}],
        "where": [], "sort": [],
    }}))
    assert validate_tool_call_against_bundle(call, _bundle()) == []




def test_unknown_generated_month_alias_is_left_for_the_owner_not_guessed():
    """The builder never turns an unlisted name into a grain shorthand by
    guessing which date it meant. The query owner decides whether the literal
    name exists, is allowed and has the requested role (Bug-10393)."""
    call = QueryToolCall(
        model_id=str(MODEL_ID),
        measures=["revenue"],
        dimensions=["business_date_month"],
        dimension_refs=None,
        where=[],
        having=[],
        sort=[{"name": "business_date_month", "direction": "asc"}],
        limit=100,
    )

    repaired = apply_pre_validation_repairs(
        call,
                _bundle(),
    )

    assert repaired is False
    assert call.dimensions == ["business_date_month"]
    assert call.dimension_refs[0].is_bare is True
    assert validate_tool_call_against_bundle(call, _bundle()) == []


def test_follow_up_grain_is_left_to_the_planner():
    """Python does not inject previous dimensions or filters.

    Follow-up carry-over is the planner's job. Processor repairs remain
    model-first aliases, filters, and unselected-sort redirects only.
    """
    profile = _profile(
        measures=["base_amount"],
        dimensions=["account_type", "business_date_year"],
        filterable_where=["business_date"],
        sortable=["account_type", "business_date_year", "base_amount"],
        measure_metadata={"base_amount": MeasureRoleMetadata(name="base_amount")},
    )
    previous_plan = {
        "query": {
            "model_id": str(MODEL_ID),
            "measures": ["base_amount"],
            "dimensions": ["account_type"],
            "where": [{
                "name": "business_date",
                "op": "between",
                "value": ["2026-01-01", "2026-09-10"],
            }],
            "having": [],
            "sort": [],
        }
    }
    call = QueryToolCall(
        model_id=str(MODEL_ID),
        measures=["base_amount"],
        dimensions=["business_date_year"],
        where=[],
        having=[],
        sort=[],
    )
    bundle = _bundle(profile, previous_plan=previous_plan)
    repaired = apply_pre_validation_repairs(call, bundle)
    assert repaired is False
    assert call.dimensions == ["business_date_year"]
    assert call.where == []
    assert validate_tool_call_against_bundle(call, bundle) == []


def _with_date_part_definitions(profile):
    """The pre-validation repairs identify dimensions by their stored
    definitions (shared canonicaliser), never by name: give the profile what
    the live model load provides."""
    from src.planning.model_first import build_fingerprint_index

    profile.dimension_definitions = {
        "business_date_year": 'EXTRACT(YEAR FROM ("business_date"))',
        "business_date_month": 'EXTRACT(MONTH FROM ("business_date"))',
    }
    profile.dimension_fingerprints = build_fingerprint_index(profile.dimension_definitions)
    profile.physical_columns = {"business_date": "business_date", "country": "country"}
    return profile


def test_grained_month_ref_is_left_for_the_planner():
    """Period windows D3: a truncation is not rewritten into year and month
    parts by reading their formulas; periods come from declared hierarchy
    attributes the planner selects."""
    profile = _with_date_part_definitions(_profile(
        dimensions=["business_date", "business_date_year", "business_date_month"],
        filterable_where=["business_date"],
        sortable=["business_date", "business_date_year", "business_date_month", "revenue"],
    ))
    refs = normalize_dimensions([{"name": "business_date", "grain": "month"}])
    call = QueryToolCall(
        model_id=str(MODEL_ID),
        measures=["revenue"],
        dimensions=["business_date_month"],
        dimension_refs=refs,
        where=[],
        having=[],
        sort=[{"name": "business_date_month", "direction": "asc"}],
        limit=100,
    )

    apply_pre_validation_repairs(call, _bundle(profile))

    assert call.dimension_refs == refs


def test_unlisted_dimension_is_delegated_to_the_query_owner():
    call = _query(dimensions=["business_month"])

    assert validate_tool_call_against_bundle(call, _bundle()) == []
    assert call.dimensions == ["business_month"]


def test_persona_filtered_profile_does_not_make_a_second_field_decision():
    profile = _profile(dimensions=["country"], filterable_where=["country"], sortable=["country", "revenue"])
    call = _query(dimensions=["employee_name"])

    assert validate_tool_call_against_bundle(call, _bundle(profile)) == []
    assert profile.dimension_names == ["country"]


def test_query_owner_validates_where_and_having_field_roles():
    call = _query(
        where=[{"name": "revenue", "op": "gt", "value": 100}],
        having=[{"name": "country", "op": "eq", "value": "DE"}],
    )

    assert validate_tool_call_against_bundle(call, _bundle()) == []
    assert call.where == [{"name": "revenue", "op": "gt", "value": 100}]
    assert call.having == [{"name": "country", "op": "eq", "value": "DE"}]




def test_time_variant_metadata_is_carried_in_model_index():
    indexes = build_model_field_indexes(_bundle())

    metadata = indexes[str(MODEL_ID)].measure_metadata["revenue_ytd"]

    assert metadata.variant_kind == "ytd"
    assert metadata.needs_calendar is True
    assert metadata.resolved_calendar_id == "cal-1"


def test_model_scope_feedback_lists_only_discovered_runtime_fields():
    call = _query(model_id=str(uuid.uuid4()))
    bundle = _bundle()
    issues = validate_tool_call_against_bundle(call, bundle)

    bundle.model_profiles.append(_profile(model_id=uuid.uuid4(), measures=["restricted"]))
    feedback = validation_feedback_for_correction(issues, bundle)

    assert "restricted" not in feedback
    assert call.model_id in feedback
    assert "measures=revenue, revenue_ytd" in feedback
    assert "dimensions=business_date, country" in feedback




@pytest.mark.parametrize(
    ("message", "measure", "default_agg"),
    [
        ("What is the average base amount?", "avg_base_amount", "avg"),
        ("What is the total base amount?", "base_amount", "sum"),
        ("Show base amount", "avg_base_amount", "avg"),
    ],
)
def test_aggregation_guard_preserves_matching_and_neutral_requests(
    message, measure, default_agg,
):
    profile = _profile(
        measures=[measure],
        measure_metadata={
            measure: MeasureRoleMetadata(name=measure, default_agg=default_agg),
        },
    )
    call = _query(measures=[measure], dimensions=[])

    assert validate_tool_call_against_bundle(call, _bundle(profile), message) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mistyped", ["invalid-id", str(uuid.UUID(int=0))])
async def test_model_mismatch_runs_only_the_corrected_query(mistyped):
    from tests.test_calculation_fallback import _answered, _turn

    query = {"model_id": mistyped, "measures": ["revenue"], "dimensions": ["country"]}
    corrected = {"query": {**query, "model_id": str(MODEL_ID)}}
    _, execute, correction, _ = await _turn(
        {"query": query}, [_answered()], corrected=json.dumps(corrected), message="Revenue by country",
    )
    correction.assert_awaited_once()
    execute.assert_awaited_once()
    assert execute.await_args.args[1].model_id == str(MODEL_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_kind", ["same_invalid", "switch_tool", "unknown_tool"])
async def test_run_turn_refuses_out_of_scope_model_before_execute_query(retry_kind, monkeypatch):
    from shared.config import bootstrap

    monkeypatch.setitem(bootstrap._SNAPSHOT, "agent.tool_diagnostic_chars", 4)
    raw_plan = json.dumps({
        "query": {
            "model_id": str(uuid.uuid4()),
            "measures": ["revenue"],
            "dimensions": ["business_month"],
            "where": [],
            "having": [],
            "sort": [],
            "limit": 100,
        }
    })
    retry = {
        "same_invalid": raw_plan,
        "switch_tool": json.dumps({"clarify": {"question": "Which model?"}}),
        "unknown_tool": '{"abcdefgh":{}}',
    }[retry_kind]
    adapter = AsyncMock()
    adapter.complete = AsyncMock(return_value=raw_plan)
    adapter.last_usage = {"input_tokens": 10, "output_tokens": 5}
    cfg = types.SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        judge_mode="async",
        safety_policy="",
    )
    conversation = types.SimpleNamespace(
        id=uuid.uuid4(),
        persona_id=None,
        pinned_model_id=None,
    )
    emitted: list[tuple[str, dict]] = []

    class _Publisher:
        async def emit(self, name: str, **data):
            emitted.append((name, data))

    with patch("src.pipeline.assemble_prompt", AsyncMock(return_value=_bundle())), \
         patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[
             types.SimpleNamespace(provider="test", model_name="planner", timeout_seconds=30)
         ])), \
         patch("src.pipeline.build_adapter", return_value=adapter), \
         patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a), \
         patch("src.pipeline.check_budget", AsyncMock(return_value=None)), \
         patch("src.pipeline._attempt_tool_call_correction", AsyncMock(return_value=retry)) as correction, \
         patch("src.pipeline.execute_query", AsyncMock()) as execute_query:
        outcome = await run_turn(
            db=AsyncMock(),
            cfg=cfg,
            conversation=conversation,
            user_message="show trend by business month",
            jwt_token="token",
            publisher=_Publisher(),
        )

    assert outcome.status == "refused"
    assert outcome.plan["validation"]["issues"][0]["reason"] == "model_not_allow_listed"
    correction.assert_awaited_once()
    execute_query.assert_not_awaited()
    if retry_kind == "unknown_tool":
        repair_event = next(data for name, data in emitted if name == "plan.repair_failed")
        repair_error = repair_event["validation"]["repair_parse_error"]
        assert "Unknown tool name" in repair_error
        assert '{"ab' in repair_error
        assert "abcdefgh" not in repair_error


@pytest.mark.asyncio
async def test_run_turn_refuses_retired_compound_plan_before_execute_query():
    """Bug-10363: replaces compound execution tests; stale plans refuse before a query runs."""
    adapter = AsyncMock()
    adapter.complete = AsyncMock(return_value=json.dumps({"compound_query": {"steps": []}}))
    adapter.last_usage = {"input_tokens": 10, "output_tokens": 5}
    cfg = types.SimpleNamespace(
        id=uuid.uuid4(), project_id=uuid.uuid4(), judge_mode="async", safety_policy="",
    )
    conversation = types.SimpleNamespace(
        id=uuid.uuid4(), persona_id=None, pinned_model_id=None,
    )
    with patch("src.pipeline.assemble_prompt", AsyncMock(return_value=_bundle())), \
         patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[
             types.SimpleNamespace(provider="test", model_name="planner", timeout_seconds=30)
         ])), \
         patch("src.pipeline.build_adapter", return_value=adapter), \
         patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a), \
         patch("src.pipeline.check_budget", AsyncMock(return_value=None)), \
         patch("src.pipeline.execute_query", AsyncMock()) as execute_query:
        outcome = await run_turn(
            db=AsyncMock(), cfg=cfg, conversation=conversation,
            user_message="Calculate a ratio across two queries", jwt_token="token",
        )
    assert outcome.status == "refused"
    assert outcome.plan == {"refuse": {
        "reason": "cross_query_calculation_unsupported",
        "message": "I cannot calculate across queries. Ask for each figure separately, or use a modeller-defined composite measure.",
    }}
    execute_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_turn_does_not_refuse_a_trend_plan_for_missing_date_axis():
    """Wording checks are gone: a valid model plan executes even if the
    question said 'trend' and the plan has no date dimension."""
    from src.exec.query import QueryExecutionError

    raw_plan = json.dumps({
        "query": {
            "model_id": str(MODEL_ID),
            "measures": ["revenue"],
            "dimensions": ["country"],
            "where": [],
            "having": [],
            "sort": [],
            "limit": 100,
        }
    })
    adapter = AsyncMock()
    adapter.complete = AsyncMock(return_value=raw_plan)
    adapter.last_usage = {"input_tokens": 10, "output_tokens": 5}
    cfg = types.SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        judge_mode="async",
        safety_policy="",
        max_query_complexity=0,
        query_shapes=None,
    )
    conversation = types.SimpleNamespace(
        id=uuid.uuid4(),
        persona_id=None,
        pinned_model_id=None,
    )

    with patch("src.pipeline.assemble_prompt", AsyncMock(return_value=_bundle())), \
         patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[
             types.SimpleNamespace(provider="test", model_name="planner", timeout_seconds=30)
         ])), \
         patch("src.pipeline.build_adapter", return_value=adapter), \
         patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a), \
         patch("src.pipeline.check_budget", AsyncMock(return_value=None)), \
         patch("src.pipeline.execute_query", AsyncMock(side_effect=QueryExecutionError("boom"))) as execute_query:
        outcome = await run_turn(
            db=AsyncMock(),
            cfg=cfg,
            conversation=conversation,
            user_message="show the revenue trend",
            jwt_token="token",
        )

    execute_query.assert_awaited()
    assert "shape_validation" not in (outcome.plan or {})




@pytest.mark.asyncio
async def test_run_turn_refuses_shape_invalid_trend_before_execute_query():
    raw_plan = json.dumps({
        "query": {
            "model_id": str(MODEL_ID),
            "measures": ["revenue"],
            "dimensions": ["country"],
            "where": [],
            "having": [],
            "sort": [],
            "limit": 100,
        }
    })
    adapter = AsyncMock()
    adapter.complete = AsyncMock(return_value=raw_plan)
    adapter.last_usage = {"input_tokens": 10, "output_tokens": 5}
    cfg = types.SimpleNamespace(
        id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        judge_mode="async",
        safety_policy="",
        max_query_complexity=0,
        query_shapes=None,
    )
    conversation = types.SimpleNamespace(
        id=uuid.uuid4(),
        persona_id=None,
        pinned_model_id=None,
    )

    with patch("src.pipeline.assemble_prompt", AsyncMock(return_value=_bundle())), \
         patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[
             types.SimpleNamespace(provider="test", model_name="planner", timeout_seconds=30)
         ])), \
         patch("src.pipeline.build_adapter", return_value=adapter), \
         patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a), \
         patch("src.pipeline.check_budget", AsyncMock(return_value=None)), \
         patch("src.pipeline.execute_query", AsyncMock(side_effect=QueryExecutionError("boom"))) as execute_query:
        outcome = await run_turn(
            db=AsyncMock(),
            cfg=cfg,
            conversation=conversation,
            user_message="show the revenue trend",
            jwt_token="token",
        )

    execute_query.assert_awaited()
    assert "shape_validation" not in (outcome.plan or {})
    assert outcome.guardrail_actions[0]["reason"] != "shape_validation_failed"


# Bug-10394: optimizer owns deployed-shape validation for chat suggestions.
class TestSuggestAggregateValidation:
    def test_field_names_are_not_checked_against_agent_metadata(self):
        """Draft metadata may differ from deployment; the optimizer validates suggestions."""
        from src.tools.spec import SuggestAggregateToolCall
        bundle = _bundle(profile=_profile(measures=["revenue"], dimensions=["country"]))
        call = SuggestAggregateToolCall(
            model_id=str(MODEL_ID), measures=["invented_measure"],
            dimensions=["invented_dim"], description="test",
        )
        assert validate_tool_call_against_bundle(call, bundle) == []


# ── Bug-5284: compound turn-level complexity ─────────────────────────



def test_follow_up_does_not_inject_previous_time_axis():
    previous_plan = {"query": {
        "sort": [{"name": "business_date", "direction": "asc"}], "limit": 100,
        "where": [{"op": "eq", "name": "country_code", "value": "GB"},
                  {"op": "between", "name": "business_date", "value": ["2025-09-01", "2026-09-16"]}],
        "having": [], "measures": ["revenue"], "model_id": str(MODEL_ID),
        "dimensions": ["business_date_month"],
        "dimension_exprs": [{"name": "business_date", "grain": "month"}],
    }}
    profile = _profile(dimensions=["country", "business_date", "city_name"])
    profile.dimensions = {
        "city_name": {"kind": None, "is_time_dim": False},
        "business_date": {"kind": "time", "is_time_dim": True},
    }
    call = QueryToolCall(
        model_id=str(MODEL_ID),
        measures=["revenue"],
        dimensions=["city_name"],
        dimension_refs=None,
        where=[{"op": "eq", "name": "country_code", "value": "GB"}],
        having=[],
        sort=[{"name": "revenue", "direction": "desc"}],
        limit=100,
    )
    repaired = apply_pre_validation_repairs(call, _bundle(profile, previous_plan=previous_plan))
    assert repaired is False
    assert call.dimensions == ["city_name"]
    assert call.sort == [{"name": "revenue", "direction": "desc"}]


def test_Bug_10064_no_carry_over_when_the_follow_up_already_has_a_time_axis():

    previous_plan = {"query": {
        "measures": ["revenue"], "model_id": str(MODEL_ID),
        "dimensions": ["business_date_month"],
        "dimension_exprs": [{"name": "business_date", "grain": "month"}],
        "where": [], "having": [], "sort": [], "limit": 100,
    }}
    profile = _profile(dimensions=["country", "business_date", "city_name"])
    profile.dimensions = {"business_date": {"kind": "time", "is_time_dim": True}}
    call = QueryToolCall(
        model_id=str(MODEL_ID), measures=["revenue"],
        dimensions=["business_date_year", "city_name"],
        dimension_refs=normalize_dimensions([{"name": "business_date", "grain": "year"}, "city_name"]),
        where=[], having=[], sort=[], limit=100,
    )
    apply_pre_validation_repairs(call, _bundle(profile, previous_plan=previous_plan))
    assert call.dimensions == ["business_date_year", "city_name"]


# ── Bug-10254 (round-4 R4-01): the planner owns interpretation ───────────
# Owner decision 2026-09-17 (docs/questions/questions_agent-intent-from-planner.md):
# Python does no text processing and no intent handling. The planner's
# structured plan reaches execution as planned; the question text never
# rewrites its limit or refuses it.

async def _run_with_plan(plan: dict, user_message: str):
    adapter = AsyncMock()
    adapter.complete = AsyncMock(return_value=json.dumps({"query": plan}))
    adapter.last_usage = {"input_tokens": 10, "output_tokens": 5}
    cfg = types.SimpleNamespace(
        id=uuid.uuid4(), project_id=uuid.uuid4(), judge_mode="off",
        safety_policy="", max_query_complexity=0, query_shapes=None,
    )
    conversation = types.SimpleNamespace(
        id=uuid.uuid4(), persona_id=None, pinned_model_id=None,
    )
    with patch("src.pipeline.assemble_prompt", AsyncMock(return_value=_bundle())), \
         patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[
             types.SimpleNamespace(provider="test", model_name="planner", timeout_seconds=30)
         ])), \
         patch("src.pipeline.build_adapter", return_value=adapter), \
         patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a), \
         patch("src.pipeline.check_budget", AsyncMock(return_value=None)), \
         patch("src.pipeline._attempt_tool_call_correction", AsyncMock(return_value=None)), \
         patch("src.pipeline.execute_query", AsyncMock(side_effect=QueryExecutionError("stop"))) as execute_query:
        outcome = await run_turn(
            db=AsyncMock(), cfg=cfg, conversation=conversation,
            user_message=user_message, jwt_token="token",
        )
    return outcome, execute_query


def _executed_call(execute_query):
    execute_query.assert_awaited()
    args, kwargs = execute_query.await_args
    return kwargs.get("call") or next(
        a for a in args if isinstance(a, QueryToolCall)
    )


@pytest.mark.parametrize("requested_fields", [
    {"measures": ["explicit_amount"]},
    {"dimensions": ["explicit_category"]},
    {"where": [{"name": "explicit_category", "op": "eq", "value": "A"}]},
    {"having": [{"name": "explicit_amount", "op": "gt", "value": 10}]},
    {"dimensions": [{"expr": {"fn": "lower", "args": [
        {"field": "explicit_category"}]}, "alias": "category"}]},
    {"projections": [{"expr": {"fn": "sum", "args": [
        {"field": "explicit_amount"}]}, "alias": "amount"}]},
    {"where": [{"left": {"fn": "lower", "args": [
        {"field": "explicit_category"}]}, "op": "eq", "right": {"literal": "a"}}]},
    {"sort": [{"name": "explicit_amount", "direction": "desc"}]},
])
def test_bug10393_discovery_absence_does_not_decide_query_field_availability(requested_fields):
    """Discovery cannot distinguish curation-hidden, denied and missing fields.

    The query owner must bind every explicit reference under the caller's
    persona. This guard covers bare and wrapped references without adding
    any omitted names to the model profile or interpreting question text.
    """
    from src.tools.spec import parse_tool_call

    plan = {"model_id": str(MODEL_ID), "measures": ["revenue"],
            "dimensions": ["country"], "where": [], "having": [], "sort": []}
    plan.update(requested_fields)
    call = parse_tool_call(json.dumps({"query": plan}))

    assert validate_tool_call_against_bundle(call, _bundle()) == []


@pytest.mark.asyncio
async def test_bug10393_explicit_field_reaches_the_query_owner_unchanged():
    """A user's literal identifier absent from discovery is not substituted.

    An arbitrary query-owner error stops this test after the execution
    boundary; neither a correction LLM nor a local field refusal may prevent
    the owner from receiving the requested breakdown and population.
    """
    _outcome, execute_query = await _run_with_plan(
        {"model_id": str(MODEL_ID), "measures": ["revenue"],
         "dimensions": ["explicit_category"],
         "where": [{"name": "explicit_category", "op": "eq", "value": "A"}],
         "having": [], "sort": []},
        "Show revenue by explicit_category for A",
    )
    call = _executed_call(execute_query)
    assert call.dimensions == ["explicit_category"]
    assert call.where == [{"name": "explicit_category", "op": "eq", "value": "A"}]
    args, kwargs = execute_query.await_args
    assert kwargs.get("jwt_token", args[2] if len(args) > 2 else None) == "token"


@pytest.mark.asyncio
async def test_bug10254_a_grouped_count_is_executed_not_refused_as_raw_records():
    """A03: "Show the count of records by country" is a grouped aggregate. It
    used to match the raw-record wording and be refused before execution."""
    outcome, execute_query = await _run_with_plan(
        {"model_id": str(MODEL_ID), "measures": ["revenue"], "dimensions": ["country"],
         "where": [], "having": [], "sort": []},
        "Show the count of records by country",
    )
    execute_query.assert_awaited()
    assert "raw_records_not_supported_by_aggregate_tools" not in (outcome.answer_text or "")


@pytest.mark.asyncio
async def test_bug10254_a_time_window_never_becomes_a_row_limit():
    """A01: "the last 12 months" is a date window, not a result-row limit. The
    planner's plan (system cap, not user-requested) executes unchanged."""
    _outcome, execute_query = await _run_with_plan(
        {"model_id": str(MODEL_ID), "measures": ["revenue"], "dimensions": ["country"],
         "where": [], "having": [], "sort": [], "limit": 100},
        "Show revenue by country for the last 12 months",
    )
    call = _executed_call(execute_query)
    assert call.limit == 100
    assert call.limit_explicit is False


@pytest.mark.asyncio
@pytest.mark.parametrize("requested_dimensions", [[], ["explicit_category"]])
async def test_run_turn_relays_router_public_persona_refusal(requested_dimensions):
    """Bug-10393: after retiring the name gate, relay the router's public 403 text."""
    from src.exec.query import RouterRefusalError

    raw_plan = json.dumps({"query": {
        "model_id": str(MODEL_ID), "measures": ["revenue"],
        "dimensions": requested_dimensions, "where": [], "having": [], "sort": [], "limit": 100,
    }})
    adapter = AsyncMock()
    adapter.complete = AsyncMock(return_value=raw_plan)
    adapter.last_usage = {"input_tokens": 10, "output_tokens": 5}
    cfg = types.SimpleNamespace(
        id=uuid.uuid4(), project_id=uuid.uuid4(), judge_mode="async",
        safety_policy="", max_query_complexity=0, query_shapes=None,
    )
    conversation = types.SimpleNamespace(
        id=uuid.uuid4(), persona_id=None, pinned_model_id=None,
    )
    with patch("src.pipeline.assemble_prompt", AsyncMock(return_value=_bundle())), \
         patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[
             types.SimpleNamespace(provider="test", model_name="planner", timeout_seconds=30)
         ])), \
         patch("src.pipeline.build_adapter", return_value=adapter), \
         patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a), \
         patch("src.pipeline.check_budget", AsyncMock(return_value=None)), \
         patch("src.pipeline.execute_query", AsyncMock(
             side_effect=RouterRefusalError("Object not available to this persona")
         )) as execute_query:
        outcome = await run_turn(
            db=AsyncMock(), cfg=cfg, conversation=conversation,
            user_message="show revenue", jwt_token="token",
        )
    execute_query.assert_awaited_once()
    assert outcome.status == "refused"
    assert outcome.answer_text == "Object not available to this persona"
    assert outcome.guardrail_actions[0]["reason"] == "owner_refused"


@pytest.mark.asyncio
async def test_run_turn_corrects_lossy_specialized_metadata_before_owner_call():
    """A recovered specialized plan with swallowed scope must not reach its owner."""
    model_id = str(MODEL_ID)
    damaged = json.dumps({"evaluate_kpi": {
        "model_id": model_id,
        "kpi_id": "22222222-2222-2222-2222-222222222222",
        "chart_type": {"type": "table"},
        "where": [{"name": "year", "op": "eq", "value": 2025}],
        "limit": 2,
    }}, separators=(",", ":"))
    damaged = damaged.replace('},"where"', ',"where"', 1)
    adapter = AsyncMock()
    adapter.complete = AsyncMock(return_value=damaged)
    adapter.last_usage = {"input_tokens": 10, "output_tokens": 5}
    cfg = types.SimpleNamespace(
        id=uuid.uuid4(), project_id=uuid.uuid4(), judge_mode="async", safety_policy="",
    )
    conversation = types.SimpleNamespace(
        id=uuid.uuid4(), persona_id=None, pinned_model_id=None,
    )
    owner = AsyncMock()
    correct = AsyncMock(return_value=None)
    with patch("src.pipeline.assemble_prompt", AsyncMock(return_value=_bundle())), \
         patch("src.pipeline.resolve_agent_llm_failover_configs", AsyncMock(return_value=[
             types.SimpleNamespace(provider="test", model_name="planner", timeout_seconds=30)
         ])), \
         patch("src.pipeline.build_adapter", return_value=adapter), \
         patch("src.pipeline.RetryingAdapter", side_effect=lambda a: a), \
         patch("src.pipeline.check_budget", AsyncMock(return_value=None)), \
         patch("src.pipeline._attempt_tool_call_correction", correct), \
         patch("src.pipeline._run_evaluate_kpi_branch", owner):
        outcome = await run_turn(
            db=AsyncMock(), cfg=cfg, conversation=conversation,
            user_message="evaluate KPI for 2025", jwt_token="token",
        )
    assert outcome.status == "refused"
    correct.assert_awaited_once()
    owner.assert_not_awaited()
