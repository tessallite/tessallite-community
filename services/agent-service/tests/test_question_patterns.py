"""Question patterns are planner guidance; definitions are relayed from the
model service (ported from question-shapes/recovery-ab-eval, reworked: no
availability gate, governed expressions stay allowed)."""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest

from src import pipeline
from src.pipeline import (
    _bind_registered_question_pattern,
    _drop_unregistered_question_pattern,
    _plan_dict,
    _run_describe_model_branch,
)
from src.planning.matcher import effective_question_patterns, load_default_registry_document
from src.tools.spec import parse_tool_call
from src.prompt.assembler import PromptBundle, SelectableModelInfo, _ModelProfile


def _query_call(pattern_id="composition_share", recipe="query"):
    return parse_tool_call(json.dumps({"query": {
        "model_id": str(uuid4()),
        "measures": ["net_sales"], "dimensions": ["channel_code"],
        "where": [], "having": [], "sort": [],
        "question_pattern": {"id": pattern_id, "recipe_kind": recipe,
                             "slots": {"part": "WEB", "measure": "net_sales"}},
    }}))


def _orientation_profile(name="Sales"):
    return _ModelProfile(
        id=uuid4(), slug=name.lower(), display_name=name,
        overview="Sales and approved returns across channels.",
        analytical_capabilities="Compare net revenue by country and month.",
        abbreviation_conflict_rules=None,
        example_questions=[{"q": "Show net revenue by country last month."}],
        measure_names=["net_revenue"], dimension_names=["country"],
        filterable_where_names=["country"], sortable_names=["net_revenue"],
        calendar_aliases=[], dimension_aliases=[],
        dimension_value_hints={},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("uppercase_model_id", [False, True])
@pytest.mark.parametrize("topic,question,expected", [
    ("identity", "Who are you?", "Tessallite's financial analyst"),
    ("usage", "How can I use you?", "Show net revenue by country last month."),
    ("model", "What does this model represent?", "Sales and approved returns across channels."),
    ("model", "What does this model, in short, act as for the business?",
     "Sales and approved returns across channels."),
    ("models", "What other models can I use?", "Finance: Financial statements."),
])
async def test_orientation_turn_returns_configured_facts_without_a_data_query(topic, question, expected, uppercase_model_id, deferred):
    """Bug-10674–10677: real parsing, dispatch, guards and SSE; scripted planner only."""
    from src.sse.events import EventPublisher

    current, other = _orientation_profile(), _orientation_profile("Finance")
    other.overview = "Financial statements."
    bundle = PromptBundle(
        system="system", user=question, narration_system="narration",
        allow_list_model_ids=[current.id], model_profiles=[current],
        selectable_model_profiles=[current] if deferred else [current, other],
        catalogue_model_ids=[current.id, other.id], model_catalogue_deferred=deferred,
        model_personas={str(current.id): "sales-persona", str(other.id): "finance-persona"},
    )
    cfg = SimpleNamespace(
        project_id=uuid4(), judge_mode="async", agent_role="financial analyst",
        safety_policy="", chart_type_selector="none", query_shapes=None,
        brand_guidelines="", disclosure_text="Governed assistant.",
    )
    adapter = MagicMock()
    model_id = str(current.id).upper() if uppercase_model_id else str(current.id)
    adapter.complete = AsyncMock(return_value=json.dumps({"describe_model": {
        "model_id": model_id, "topic": topic,
        "answer": "Planner-invented prose must not reach the user.",
    }}))
    adapter.last_usage = {"input_tokens": 1, "output_tokens": 1}
    db = AsyncMock()
    publisher = EventPublisher()
    with (
        patch.object(pipeline, "assemble_prompt", AsyncMock(return_value=bundle)),
        patch.object(pipeline, "resolve_agent_llm_failover_configs", AsyncMock(return_value=[
            SimpleNamespace(provider="mock", model_name="mock"),
        ])),
        patch.object(pipeline, "check_budget", AsyncMock(return_value=None)),
        patch.object(pipeline, "build_adapter", return_value=adapter),
        patch.object(pipeline, "RetryingAdapter", side_effect=lambda a: a),
        patch.object(pipeline, "execute_query", AsyncMock()) as execute,
        patch.object(pipeline, "load_selectable_models", AsyncMock(return_value=[
            SelectableModelInfo(id=p.id, display_name=p.display_name, overview=p.overview)
            for p in [current, other]
        ])) as catalogue,
        patch.object(pipeline.httpx, "AsyncClient") as http,
    ):
        outcome = await pipeline.run_turn(
            db=db, cfg=cfg,
            conversation=SimpleNamespace(id=uuid4(), persona_id=None, pinned_model_id=current.id),
            user_message=question, jwt_token="test-token", publisher=publisher,
        )

    assert outcome.status == "ok"
    assert expected in outcome.answer_text
    assert "Planner-invented" not in outcome.answer_text
    assert outcome.answer_text.endswith("Governed assistant.")
    assert outcome.plan == {"describe_model": {"model_id": model_id, "topic": topic}}
    assert outcome.rows_returned == 0 and outcome.routed_sql is None and outcome.route is None
    if topic == "model":
        assert current.analytical_capabilities in outcome.answer_text
    if topic == "models":
        assert "Sales (current model)" in outcome.answer_text
    if topic == "usage":
        assert "persona" in outcome.answer_text and "Endpoints" in outcome.answer_text
    execute.assert_not_awaited()
    if deferred and topic == "models":
        catalogue.assert_awaited_once_with(
            db, cfg.project_id, bundle.catalogue_model_ids, jwt_token="test-token",
            model_personas=bundle.model_personas, raise_on_transient=True,
        )
    else:
        catalogue.assert_not_awaited()
    http.assert_not_called()
    adapter.complete.assert_awaited_once()
    emitted = [e for e in publisher._queue._queue if e.name == "narration.delta"]
    assert len(emitted) == 1 and emitted[0].data["text"] == outcome.answer_text
    await publisher.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("restricted", [False, True])
async def test_model_orientation_discloses_missing_or_withheld_metadata(restricted):
    profile = _orientation_profile()
    profile.overview = profile.analytical_capabilities = None
    profile.surface_restricted = restricted
    bundle = PromptBundle("system", "user", "narration", [profile.id], model_profiles=[profile])
    call = parse_tool_call(json.dumps({"describe_model": {
        "model_id": str(profile.id), "topic": "model",
    }}))
    outcome = await _run_describe_model_branch(
        SimpleNamespace(project_id=uuid4(), brand_guidelines="", disclosure_text=""), call, "", None,
        prompt_messages=None, llm_raw_response=None, model_persona_id=None, bundle=bundle,
    )
    assert outcome.status == "ok"
    assert "Current model: Sales" in outcome.answer_text
    if restricted:
        assert "unavailable for your current access" in outcome.answer_text
        assert "not configured" not in outcome.answer_text
    else:
        assert "A model overview is not configured." in outcome.answer_text
        assert "Analytical capabilities are not configured." in outcome.answer_text


@pytest.mark.parametrize("topic", ["identity", "usage", "model", "models"])
def test_orientation_tool_accepts_topic_without_answer(topic):
    call = parse_tool_call(json.dumps({"describe_model": {"model_id": str(uuid4()), "topic": topic}}))
    assert call.topic == topic and call.answer == "" and call.question_pattern is None


@pytest.mark.parametrize("body", [
    {"topic": "sql"}, {"topic": []},
    {"topic": "model", "question_pattern": {"id": "definition_metadata", "recipe_kind": "definition"}},
])
def test_orientation_tool_rejects_invalid_or_conflicting_topic(body):
    from src.tools.spec import ToolCallParseError

    with pytest.raises(ToolCallParseError):
        parse_tool_call(json.dumps({"describe_model": {"model_id": str(uuid4()), "answer": "text", **body}}))


def test_registered_query_pattern_is_bound_to_the_configured_recipe():
    call = _query_call(recipe="definition")
    _bind_registered_question_pattern(SimpleNamespace(project_id=uuid4()), call)
    assert call.question_pattern["recipe_kind"] == "query"
    assert _plan_dict(call)["query"]["question_pattern"]["id"] == "composition_share"


def test_there_is_no_model_service_availability_gate_for_queries():
    """Rework: a pattern never makes a query unanswerable (owner decision on
    governed expressions); the query router alone decides."""
    assert not hasattr(pipeline, "_resolve_question_capability")


def test_no_builtin_pattern_steers_the_planner_to_a_refusal():
    for entry in effective_question_patterns(None):
        text = (entry.get("planner_instructions") or "").lower()
        assert "return unavailable" not in text, entry["id"]
        assert "so the model service can" not in text, entry["id"]
    by_id = {e["id"]: e for e in effective_question_patterns(None)}
    for pattern_id in ("period_comparison", "change_contribution", "funnel"):
        assert "governed projection" in by_id[pattern_id]["planner_instructions"], pattern_id
    assert "ratio_to_total" in by_id["composition_share"]["planner_instructions"]


def test_registry_saved_before_question_patterns_uses_the_builtin_set():
    doc = copy.deepcopy(load_default_registry_document())
    del doc["question_patterns"]
    patterns = effective_question_patterns(doc)
    assert {p["id"] for p in patterns} == {p["id"] for p in effective_question_patterns(None)}


def test_unregistered_question_pattern_is_removed_from_plan_trace():
    call = _query_call()
    call.question_pattern = {
        "id": "kpi_single_measure",
        "recipe_kind": "direct_query",
        "slots": {"measure": "net_sales"},
    }
    doc = copy.deepcopy(load_default_registry_document())
    doc["question_patterns"]["entries"] = []
    cfg = SimpleNamespace(project_id=uuid4(), query_shapes=doc)

    _drop_unregistered_question_pattern(cfg, call)

    assert call.question_pattern is None
    assert "question_pattern" not in _plan_dict(call)["query"]


def test_target_attainment_uses_configured_kpi_recipe_not_planner_recipe():
    call = parse_tool_call(json.dumps({"evaluate_kpi": {
        "model_id": str(uuid4()),
        "kpi_id": str(uuid4()),
        "question_pattern": {
            "id": "target_attainment",
            "recipe_kind": "direct_query",
            "slots": {"metric": "revenue_attainment"},
        },
    }}))
    cfg = SimpleNamespace(project_id=uuid4())

    _bind_registered_question_pattern(cfg, call)

    assert call.question_pattern["recipe_kind"] == "kpi"
    assert _plan_dict(call)["evaluate_kpi"]["question_pattern"]["recipe_kind"] == "kpi"


@pytest.mark.asyncio
async def test_definition_pattern_relays_owner_definition_not_planner_prose():
    model_id = str(uuid4())
    definition_id = str(uuid4())
    call = parse_tool_call(json.dumps({"describe_model": {
        "model_id": model_id,
        "answer": "Planner-invented definition.",
        "question_pattern": {
            "id": "definition_metadata",
            "recipe_kind": "direct_query",
            "slots": {"definition_id": "net_revenue", "model_scope": "sales"},
        },
    }}))
    seen, seen_urls = [], []
    transport = httpx.MockTransport(lambda request: (
        seen.append(json.loads(request.content)) or seen_urls.append(str(request.url))
        or httpx.Response(200, json={
            "decision": "execute",
            "definition_id": definition_id,
            "definition_kind": "measure",
            "definition_name": "net_revenue",
            "definition_text": "Revenue after approved returns and discounts.",
        })
    ))
    client_type = httpx.AsyncClient
    cfg = SimpleNamespace(
        project_id=uuid4(),
        brand_guidelines="banned:discounts",
        disclosure_text="Governed model definition.",
    )
    with (
        patch("src.pipeline.httpx.AsyncClient", side_effect=lambda **kwargs: client_type(transport=transport)),
        patch("src.pipeline.get_settings", return_value=SimpleNamespace(MODEL_SERVICE_URL="http://model")),
    ):
        outcome = await _run_describe_model_branch(
            cfg, call, "token", None,
            prompt_messages=None, llm_raw_response=None,
            model_persona_id="persona-1",
        )

    assert outcome.status == "ok"
    assert outcome.answer_text == (
        "net_revenue: Revenue after approved returns and .\n\n"
        "Governed model definition."
    )
    assert "Planner-invented" not in outcome.answer_text
    assert {action["action"] for action in outcome.guardrail_actions} == {
        "relay", "strip_banned_phrase", "append_disclosure",
    }
    assert outcome.semantic_query["definition_id"] == definition_id
    from src.api.conversations import _judge_plan
    from src.judge.judge import _build_judge_user_prompt
    prompt = _build_judge_user_prompt(
        None, "Define net revenue", None, "", _judge_plan(outcome), [], 0, outcome.answer_text,
    )
    assert "Revenue after approved returns and discounts." in prompt
    assert "Data returned (0 total" not in prompt
    assert "Planner-invented" not in prompt
    assert seen[0] == {"term": "net_revenue", "persona_id": "persona-1"}
    assert seen_urls[0].endswith(f"/models/{model_id}/definitions/resolve")


@pytest.mark.asyncio
async def test_general_catalogue_description_uses_output_guardrails():
    call = parse_tool_call(json.dumps({"describe_model": {
        "model_id": str(uuid4()),
        "answer": "The catalogue contains a forbidden phrase.",
    }}))
    cfg = SimpleNamespace(
        project_id=uuid4(),
        brand_guidelines="banned:forbidden phrase",
        disclosure_text="Catalogue summary.",
    )

    outcome = await _run_describe_model_branch(
        cfg, call, "token", None,
        prompt_messages=None, llm_raw_response=None,
        model_persona_id=None,
    )

    assert outcome.status == "ok"
    assert outcome.answer_text == "The catalogue contains a .\n\nCatalogue summary."
    assert {action["action"] for action in outcome.guardrail_actions} == {
        "strip_banned_phrase", "append_disclosure",
    }


@pytest.mark.asyncio
async def test_definition_pattern_relays_owner_unavailable():
    call = parse_tool_call(json.dumps({"describe_model": {
        "model_id": str(uuid4()),
        "question_pattern": {
            "id": "definition_metadata",
            "recipe_kind": "definition",
            "slots": {"definition_id": "hidden_margin", "model_scope": "sales"},
        },
    }}))
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={
        "decision": "unavailable",
        "reason": "The deployed model has no governed definition for that term.",
    }))
    client_type = httpx.AsyncClient
    with (
        patch("src.pipeline.httpx.AsyncClient", side_effect=lambda **kwargs: client_type(transport=transport)),
        patch("src.pipeline.get_settings", return_value=SimpleNamespace(MODEL_SERVICE_URL="http://model")),
    ):
        outcome = await _run_describe_model_branch(
            SimpleNamespace(project_id=uuid4()), call, "token", None,
            prompt_messages=None, llm_raw_response=None,
            model_persona_id="restricted-persona",
        )

    assert outcome.status == "refused"
    assert outcome.guardrail_actions[0]["reason"] == "owner_unavailable"


@pytest.mark.asyncio
async def test_unregistered_definition_pattern_cannot_become_empty_success():
    call = parse_tool_call(json.dumps({"describe_model": {
        "model_id": str(uuid4()),
        "question_pattern": {
            "id": "stale_definition_pattern",
            "recipe_kind": "definition",
            "slots": {"definition_id": "net_sales"},
        },
    }}))
    doc = copy.deepcopy(load_default_registry_document())
    doc["question_patterns"]["entries"] = []

    outcome = await _run_describe_model_branch(
        SimpleNamespace(project_id=uuid4(), query_shapes=doc),
        call,
        "token",
        None,
        prompt_messages=None,
        llm_raw_response=None,
        model_persona_id=None,
    )

    assert outcome.status == "error"
    assert outcome.answer_text
    assert outcome.guardrail_actions[0]["reason"] == "missing_model_description"


def _execution():
    from src.exec.query import QueryExecution

    return QueryExecution(
        sql="SELECT 1", columns=["channel_code", "share"],
        rows=[{"channel_code": "WEB", "share": 0.21}], rows_returned=1,
        route_type="source", routed_sql=None, aggregate_id=None, pocket_id=None,
        execution_ms=1,
    )


def test_narrator_receives_the_chosen_question_template():
    """Owner goal: templates teach the narrator how to answer the question type."""
    from src.narrate.narrate import _build_narrate_prompt

    template = {e["id"]: e for e in effective_question_patterns(None)}["composition_share"]
    _, with_template = _build_narrate_prompt(
        "system", "share of sales by channel", _execution(), question_template=template,
    )
    assert "Question template from the modeller" in with_template
    assert template["narration_instructions"] in with_template
    assert "only values present in the returned rows" in with_template

    _, without = _build_narrate_prompt("system", "share of sales by channel", _execution())
    assert "Question template from the modeller" not in without


def test_every_builtin_template_tells_the_narrator_how_to_answer():
    for entry in effective_question_patterns(None):
        assert (entry.get("narration_instructions") or "").strip(), entry["id"]


def test_ratio_to_total_renders_a_governed_part_to_whole_expression():
    from src.tools.expressions import ExpressionError, normalize_node, render

    node = normalize_node(
        {"fn": "ratio_to_total", "args": [{"fn": "sum", "args": [{"field": "net_sales"}]}]},
        clause="select",
    )
    sql = render(node)
    assert "OVER ()" in sql and "NULLIF(SUM(" in sql and '"net_sales"' in sql
    with pytest.raises(ExpressionError):
        normalize_node({"fn": "ratio_to_total", "args": [{"field": "net_sales"}]}, clause="select")
    with pytest.raises(ExpressionError):
        normalize_node(
            {"fn": "ratio_to_total", "args": [{"fn": "sum", "args": [{"field": "net_sales"}]}]},
            clause="where",
        )


QT_A_TEMPLATES = {
    "threshold_list", "ratio_metric", "distinct_count", "member_comparison",
    "grouped_period_change", "share_change", "seasonality",
    "first_last_occurrence", "data_coverage", "plan_vs_actual",
    "average_per_period",
}


@pytest.mark.parametrize("pattern_id", sorted(QT_A_TEMPLATES))
def test_added_templates_are_complete_governed_query_guidance(pattern_id):
    """QT-A: each added template tells the planner how to build the governed
    query and the narrator how to present it; none steers to a refusal."""
    by_id = {e["id"]: e for e in effective_question_patterns(None)}
    entry = by_id[pattern_id]
    assert entry["recipe_kind"] == "query"
    assert entry["compatible_tools"] == ["query"]
    assert len(entry["examples"]) == 2
    assert entry["required_slots"] and entry["required_evidence"]
    assert entry["description"].strip()
    assert entry["narration_instructions"].strip()
    planner = entry["planner_instructions"].lower()
    assert "refuse" not in planner and "unavailable" not in planner
    assert "calculate" not in entry["narration_instructions"].lower()


def test_added_templates_name_the_governed_expression_they_need():
    by_id = {e["id"]: e for e in effective_question_patterns(None)}
    assert '"op": "gt"' in by_id["threshold_list"]["planner_instructions"]
    assert "<count measure>" in by_id["ratio_metric"]["planner_instructions"]
    assert "nullif" in by_id["ratio_metric"]["planner_instructions"]
    assert "ratio_to_total" in by_id["share_change"]["planner_instructions"]
    assert '"case"' in by_id["grouped_period_change"]["planner_instructions"]
    assert "evaluate_kpi" in by_id["plan_vs_actual"]["planner_instructions"]
    assert '"max"' in by_id["data_coverage"]["planner_instructions"]


def test_added_templates_reach_the_planner_prompt():
    from src.prompt.assembler import _format_question_patterns

    text = _format_question_patterns(effective_question_patterns(None))
    for pattern_id in QT_A_TEMPLATES:
        assert f"- {pattern_id}: recipe_kind=query" in text, pattern_id


QT_C_TEMPLATES = {
    "running_total": "running_sum", "moving_average": "moving_avg",
    "rank_position": '"rank"', "pareto_concentration": "running_sum",
    "top_n_per_group": "result_filter", "outliers": '"stddev"',
    "tiles_distribution": '"ntile"', "average_of_period_totals": "outer",
    "cohort_by_first_date": "outer", "average_per_entity": "outer",
}


@pytest.mark.parametrize("pattern_id", sorted(QT_C_TEMPLATES))
def test_analytic_templates_use_the_governed_expression_vocabulary(pattern_id):
    """QT-C: each analytic template names the QT-B construct the query router
    computes, and is otherwise held to the same bar as the other templates."""
    entry = {e["id"]: e for e in effective_question_patterns(None)}[pattern_id]
    assert entry["recipe_kind"] == "query" and entry["compatible_tools"] == ["query"]
    assert len(entry["examples"]) == 2
    assert entry["required_slots"] and entry["required_evidence"]
    assert entry["narration_instructions"].strip()
    assert QT_C_TEMPLATES[pattern_id] in entry["planner_instructions"]
    assert "refuse" not in entry["planner_instructions"].lower()


def test_distinct_entity_and_period_averages_use_the_two_level_form():
    """Bug-10460: a ratio over COUNT(DISTINCT dimension) fails in the router,
    so per-entity and per-period averages aggregate the per-group totals."""
    by_id = {e["id"]: e for e in effective_question_patterns(None)}
    assert "outer" in by_id["average_per_period"]["planner_instructions"]
    assert "count_distinct" not in by_id["average_per_period"]["planner_instructions"]
    assert "average_per_entity" in by_id["ratio_metric"]["planner_instructions"]
    assert "count_distinct" not in by_id["ratio_metric"]["planner_instructions"]
    assert "rank_position" in by_id["ranking"]["planner_instructions"]


def test_every_builtin_template_reaches_the_planner_prompt():
    from src.prompt.assembler import _format_question_patterns

    patterns = effective_question_patterns(None)
    text = _format_question_patterns(patterns)
    for entry in patterns:
        assert f"- {entry['id']}: recipe_kind=" in text, entry["id"]


def test_absence_template_renders_an_anti_join_over_the_governed_query():
    """Bug-10459: 'entities with no activity in a period' is answered by the
    query router: per-entity conditional count of period rows kept where it is
    zero (HAVING), counted by an outer level over the persona model query. The
    agent never filters rows itself. Live known answer on modelx (April):
    91,744, equal to the router's NOT IN form."""
    from src.exec.query import build_sql

    entry = {e["id"]: e for e in effective_question_patterns(None)}["absence_list"]
    assert entry["recipe_kind"] == "query" and entry["compatible_tools"] == ["query"]
    for construct in ('"case"', '"op": "eq"', "outer"):
        assert construct in entry["planner_instructions"]

    in_april = {"left": {"field": "business_date_month"}, "op": "eq", "right": {"literal": 4}}
    period_rows = {"fn": "sum", "args": [
        {"case": [{"when": in_april, "then": {"literal": 1}}], "else": {"literal": 0}}]}
    call = parse_tool_call(json.dumps({"query": {
        "model_id": str(uuid4()), "dimensions": ["merchant_name"],
        "projections": [{"expr": period_rows, "alias": "period_rows"}],
        "where": [], "sort": [],
        "having": [{"left": period_rows, "op": "eq", "right": {"literal": 0}}],
        "outer": {"projections": [{"expr": {"fn": "count", "args": [{"field": "merchant_name"}]},
                                   "alias": "merchants_without_activity"}]},
        "question_pattern": {"id": "absence_list", "recipe_kind": "query",
                             "slots": {"entity": "merchant_name", "period": "April"}},
    }}))
    rows = 'SUM(CASE WHEN "business_date_month" = 4 THEN 1 ELSE 0 END)'
    assert build_sql("modelx", call, {}) == (
        'SELECT COUNT("merchant_name") AS "merchants_without_activity" FROM '
        f'(SELECT "merchant_name", {rows} AS "period_rows" FROM "modelx" '
        f'GROUP BY "merchant_name" HAVING {rows} = 0) AS "base" LIMIT 101'
    )
