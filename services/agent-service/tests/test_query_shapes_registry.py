"""Query shape editor: registry document parsing and trace exposure."""
from __future__ import annotations

import copy

import pytest

from src.planning.contracts import FieldRole, ShapeLimits
from src.planning.enums import AnalyticalShape, AxisRole, ValueRole
from src.planning.shape_registry_schema import MAX_TEXT_LENGTH, RegistryValidationError
from src.planning.matcher import (
    GUARD_ENTRY_ID,
    effective_question_patterns,
    effective_shape_registry,
    load_default_registry_document,
    match_shape_contract,
    parse_shape_registry,
    project_shape_document,
    report_invalid_stored_registries,
)


def _role(name, role, source="dimension", is_additive=None):
    if is_additive is None and source == "measure":
        is_additive = True
    return FieldRole(
        name=name,
        role=role,
        confidence="metadata",
        source=source,
        is_additive=is_additive,
    )


def _breakdown_roles():
    return [
        _role("region", AxisRole.CATEGORY),
        _role("revenue", ValueRole.SINGLE_METRIC, source="measure"),
    ]


def test_builtin_document_parses_and_carries_planner_instructions():
    entries = parse_shape_registry(load_default_registry_document())
    by_id = {e.id: e for e in entries}
    assert by_id["single_category_breakdown"].planner_instructions
    assert by_id["ranking_top"].narration_instructions is None


def test_builtin_question_patterns_are_planner_metadata_only():
    patterns = effective_question_patterns(None)
    by_id = {entry["id"]: entry for entry in patterns}
    assert len(patterns) == 40  # Bug-10459 added absence_list
    assert by_id["composition_share"]["recipe_kind"] == "query"
    assert by_id["definition_metadata"]["recipe_kind"] == "definition"
    assert by_id["target_attainment"]["compatible_tools"] == ["evaluate_kpi"]
    assert "support_state" not in by_id["composition_share"]
    assert "unavailable_reason" not in by_id["composition_share"]


def test_project_registry_can_disable_question_patterns_for_ab_baseline():
    doc = copy.deepcopy(load_default_registry_document())
    doc["question_patterns"]["entries"] = []
    parse_shape_registry(doc, builtin=load_default_registry_document())
    assert effective_question_patterns(doc) == []


def test_question_patterns_reject_static_runtime_authority_fields():
    doc = copy.deepcopy(load_default_registry_document())
    doc["question_patterns"]["entries"][0]["support_state"] = "executable"
    with pytest.raises(ValueError, match="unknown keys"):
        parse_shape_registry(doc, builtin=load_default_registry_document())


def test_non_object_project_shape_document_uses_builtin_shapes():
    """Unchanged contract: a value the editor could never have saved falls back
    to the built-in registry (a saved dict that fails validation still refuses)."""
    class Cfg:
        project_id = "project-1"
        query_shapes = "not-json"

    assert project_shape_document(Cfg()) is None


def test_missing_guard_entry_is_rejected():
    doc = copy.deepcopy(load_default_registry_document())
    doc["families"]["guards"] = [
        e for e in doc["families"]["guards"] if e["id"] != GUARD_ENTRY_ID
    ]
    with pytest.raises(ValueError, match="must be present"):
        parse_shape_registry(doc, builtin=load_default_registry_document())


def test_duplicate_id_is_rejected():
    doc = copy.deepcopy(load_default_registry_document())
    doc["families"]["kpi"].append(copy.deepcopy(doc["families"]["kpi"][0]))
    with pytest.raises(ValueError, match="duplicate id"):
        parse_shape_registry(doc)


@pytest.mark.parametrize("field,value", [
    ("planner_instructions", 42),
    ("required_constraints", ["series_limit", 42]),
    ("insight_fact_contract", {"name": "kpi"}),
])
def test_invalid_shape_metadata_is_rejected(field, value):
    doc = copy.deepcopy(load_default_registry_document())
    doc["families"]["kpi"][0][field] = value
    with pytest.raises(RegistryValidationError, match=field):
        parse_shape_registry(doc)


@pytest.mark.parametrize("value", [[], {}, 42, None])
def test_invalid_enum_types_report_all_fields(value):
    doc = load_default_registry_document()
    entry = doc["families"]["category_breakdown"][0]
    entry.update(shape=value, fallback=value, narration_fact_contract=value)
    entry["renderer_binding"]["chart"] = value
    entry["result_rules"][0]["when"] = value
    entry["result_rules"][1]["chart"] = value
    with pytest.raises(RegistryValidationError) as exc:
        parse_shape_registry(doc)
    for field in (
        "unsupported shape", "fallback", "narration_fact_contract", "renderer_binding.chart",
        "result_rules[0].when", "result_rules[1].chart",
    ):
        assert any(field in problem for problem in exc.value.problems)


def test_every_question_example_has_a_text_limit():
    doc = copy.deepcopy(load_default_registry_document())
    examples = doc["question_patterns"]["entries"][0]["examples"]
    examples.append("x" * MAX_TEXT_LENGTH)
    parse_shape_registry(doc)
    examples[-1] += "x"
    with pytest.raises(ValueError, match="examples"):
        parse_shape_registry(doc)


def test_project_document_overrides_builtin_chart_and_exposes_shape_id():
    doc = copy.deepcopy(load_default_registry_document())
    for entry in doc["families"]["category_breakdown"]:
        if entry["id"] == "single_category_breakdown":
            entry["renderer_binding"]["chart"] = "h_bar"
            entry["narration_instructions"] = "Name the largest region first."
    registry = effective_shape_registry(doc)
    contract = match_shape_contract(
                field_roles=_breakdown_roles(),
        call=None,
        chart_type_selector="auto",
        limits=ShapeLimits(),
        registry=registry,
    )
    assert contract.shape == AnalyticalShape.BREAKDOWN
    assert contract.chart_preference == "h_bar"
    assert contract.shape_id == "single_category_breakdown"
    assert contract.narration_instructions == "Name the largest region first."
    assert contract.as_trace()["shape_id"] == "single_category_breakdown"


def test_every_prebuilt_runtime_shape_has_planner_instructions():
    entries = parse_shape_registry(load_default_registry_document())
    missing = [
        e.id for e in entries
        if e.family not in ("guards", "review_table_coverage") and not e.planner_instructions
    ]
    assert missing == []


def test_none_document_uses_builtin_file():
    contract = match_shape_contract(
                field_roles=_breakdown_roles(),
        call=None,
        chart_type_selector="auto",
        limits=ShapeLimits(),
        registry=effective_shape_registry(None),
    )
    assert contract.chart_preference == "bar"


def test_query_shapes_layer_lists_entries_with_planner_instructions():
    from src.prompt.assembler import _format_query_shapes_layer

    text = _format_query_shapes_layer(effective_shape_registry(None))
    assert "- ranking_top: applies when 1 category column, at least 1 measure" in text
    assert "Presented as" not in text
    assert "narrator selects" in text.lower() or "Do not choose charts" in text
    assert "kpi_single_measure" in text
    assert "ambiguous_role_shape" not in text


def test_query_shapes_layer_excludes_non_runtime_families_and_caps_size(monkeypatch):
    """A modeller can write planner instructions onto a catalogue or guard entry.
    The matcher can never select those, so instructing the planner for them would
    produce planning with no matching presentation."""
    from shared.config import bootstrap
    from src.prompt.assembler import _format_query_shapes_layer

    doc = copy.deepcopy(load_default_registry_document())
    doc["families"]["review_table_coverage"][0]["planner_instructions"] = (
        "Never show this catalogue instruction to the planner."
    )
    doc["families"]["guards"][0]["planner_instructions"] = (
        "Never show this guard instruction to the planner."
    )
    text = _format_query_shapes_layer(effective_shape_registry(doc))
    assert "Never show this catalogue instruction" not in text
    assert "Never show this guard instruction" not in text
    assert "ranking_top" in text

    padded = copy.deepcopy(load_default_registry_document())
    for entry in padded["families"]["category_breakdown"]:
        entry["planner_instructions"] = "x" * 1000
    cap = 1500
    monkeypatch.setitem(bootstrap._SNAPSHOT, "agent.query_shapes_chars", cap)
    capped = _format_query_shapes_layer(effective_shape_registry(padded))
    assert len(capped) < cap + 2000


def test_query_shapes_layer_wording_agrees_with_itself():
    """Instruction text a language model reads must not contradict itself."""
    from src.prompt.assembler import _format_query_shapes_layer

    text = _format_query_shapes_layer(effective_shape_registry(None))
    assert "at least 1 measures" not in text
    assert "at least 1 measure." in text
    assert "Presented as" not in text
    assert "chart selection rules" not in text.lower()


def test_shape_id_helper_reads_stored_trace():
    from src.api.conversations import _shape_id_from_semantic_query

    assert _shape_id_from_semantic_query({"shape": {"shape_id": "ranking_top"}}) == "ranking_top"
    assert _shape_id_from_semantic_query({"shape": {}}) is None
    assert _shape_id_from_semantic_query(None) is None


def test_narration_prompt_includes_shape_instructions():
    from types import SimpleNamespace
    import inspect

    from src.narrate.narrate import _build_narrate_prompt

    sig = inspect.signature(_build_narrate_prompt)
    execution = SimpleNamespace(
        columns=["region", "revenue"],
        rows=[{"region": "EU", "revenue": 10}],
        rows_returned=1,
        truncated=False,
    )
    kwargs = {
        "shape_trace": {
            "shape": "breakdown",
            "narration_instructions": "Name the largest region first.",
        }
    }
    for name, param in sig.parameters.items():
        if name in kwargs or param.default is not inspect.Parameter.empty:
            continue
        kwargs[name] = {
            "execution": execution,
            "user_message": "revenue by region",
            "project_system_prompt": "You narrate.",
        }.get(name, None)
    _system, user_prompt = _build_narrate_prompt(**kwargs)
    assert "Name the largest region first." in user_prompt


def test_family_order_is_required_and_complete():
    doc = copy.deepcopy(load_default_registry_document())
    del doc["family_order"]
    with pytest.raises(ValueError, match="family_order"):
        parse_shape_registry(doc)
    doc = copy.deepcopy(load_default_registry_document())
    doc["family_order"] = [f for f in doc["family_order"] if f != "guards"]
    with pytest.raises(ValueError, match="exactly once"):
        parse_shape_registry(doc)


def test_family_order_controls_precedence_not_key_order():
    doc = copy.deepcopy(load_default_registry_document())
    custom = copy.deepcopy(
        next(e for e in doc["families"]["category_breakdown"] if e["id"] == "single_category_breakdown")
    )
    custom["id"] = "project_breakdown"
    custom["renderer_binding"]["chart"] = "h_bar"
    # Key order says built-ins first; family_order says the project family first.
    doc["families"]["zz_project"] = [custom]
    doc["family_order"] = ["zz_project", *doc["family_order"]]
    contract = match_shape_contract(
                field_roles=_breakdown_roles(),
        call=None,
        chart_type_selector="auto",
        limits=ShapeLimits(),
        registry=parse_shape_registry(doc),
    )
    assert contract.shape_id == "project_breakdown"
    assert contract.chart_preference == "h_bar"


def test_string_count_in_match_is_rejected():
    doc = copy.deepcopy(load_default_registry_document())
    doc["families"]["kpi"][1]["match"]["min_values"] = "2"
    with pytest.raises(ValueError, match="min_values must be a non-negative integer"):
        parse_shape_registry(doc, builtin=load_default_registry_document())


def test_unknown_intent_chart_and_check_are_rejected():
    doc = copy.deepcopy(load_default_registry_document())
    e = doc["families"]["category_breakdown"][0]
    e["match"]["intent"] = "profitability"
    e["renderer_binding"]["chart"] = "heatmap"
    e["data_quality_checks"] = ["categry_limit"]
    with pytest.raises(ValueError) as exc:
        parse_shape_registry(doc, builtin=load_default_registry_document())
    text = str(exc.value)
    assert "match.intent is not used" in text and "unsupported chart" in text and "no runtime implementation" in text


def test_guard_entry_semantics_are_protected():
    doc = copy.deepcopy(load_default_registry_document())
    guard = next(e for e in doc["families"]["guards"] if e["id"] == "unsupported_no_values")
    guard["fallback"] = "table"
    with pytest.raises(ValueError, match="guard entry field fallback"):
        parse_shape_registry(doc, builtin=load_default_registry_document())


def test_pie_without_pie_suitable_is_rejected():
    doc = copy.deepcopy(load_default_registry_document())
    e = next(x for x in doc["families"]["ranking_composition"] if x["id"] == "composition_single_category")
    e["data_quality_checks"] = []
    with pytest.raises(ValueError, match="requires data_quality_checks"):
        parse_shape_registry(doc, builtin=load_default_registry_document())


def test_new_entry_must_fall_back_to_table():
    doc = copy.deepcopy(load_default_registry_document())
    new = copy.deepcopy(doc["families"]["category_breakdown"][0])
    new["id"] = "project_breakdown"
    new["fallback"] = "refuse"
    doc["families"]["category_breakdown"].append(new)
    with pytest.raises(ValueError, match="new entries must use fallback 'table'"):
        parse_shape_registry(doc, builtin=load_default_registry_document())


def test_composition_negative_value_blocks_chart_and_requires_table():
    from src.planning.matcher import contract_for_presentation, load_shape_registry
    from src.planning.shape import normalize_result_shape

    roles = [
        FieldRole(name="region", role=AxisRole.CATEGORY, confidence="result", source="computed"),
        FieldRole(name="revenue", role=ValueRole.SINGLE_METRIC, confidence="result", source="measure"),
    ]
    entry = next(item for item in load_shape_registry() if item.id == "composition_single_category")
    contract = contract_for_presentation(entry, roles, "pie", ShapeLimits())
    shaped = normalize_result_shape(
        ["region", "revenue"],
        [["EU", -1], ["US", 4]],
                roles,
        contract,
        ShapeLimits(),
        locked_presentation="pie",
    )
    assert shaped.chart_type is None
    assert "chart_blocked_by_quality" in shaped.notes


def test_compound_scalar_dictionary_uses_registry_breakdown():
    roles = [
        FieldRole(name="Label", role=AxisRole.CATEGORY, confidence="result", source="computed"),
        FieldRole(name="Value", role=ValueRole.SINGLE_METRIC, confidence="result", source="computed"),
    ]
    contract = match_shape_contract(
         field_roles=roles, call=None,
        chart_type_selector="none", limits=ShapeLimits(), registry=effective_shape_registry(None),
    )
    assert contract.shape_id == "single_category_breakdown"
    assert contract.chart_preference is None and contract.table_required is True
    assert "chart_disabled" in contract.notes


def test_added_family_cannot_shadow_a_platform_guard():
    """A modeller controls family_order, but `guards` are always evaluated
    first: a values-free result still gets the guard, even when a wildcard
    family is listed first."""
    doc = copy.deepcopy(load_default_registry_document())
    doc["families"]["house_style"] = [{
        "id": "house_catch_all",
        "shape": "breakdown",
        "match": {"min_values": 0},
        "required_constraints": [],
        "renderer_binding": {"chart": "bar", "x": "category", "y": "value"},
        "data_quality_checks": ["category_limit"],
        "fallback": "table",
        "narration_fact_contract": "breakdown",
    }]
    doc["family_order"] = ["house_style", *doc["family_order"]]

    registry = effective_shape_registry(doc)
    contract = match_shape_contract(
                field_roles=[_role("region", AxisRole.CATEGORY)],
        call=None,
        chart_type_selector="auto",
        limits=ShapeLimits(),
        registry=registry,
    )
    assert contract.shape_id == GUARD_ENTRY_ID
    assert contract.shape == AnalyticalShape.UNSUPPORTED


def test_builtin_entry_shape_is_pinned_to_its_narration_contract():
    """`shape` decides which facts the narrator is given; narration_fact_contract
    names the contract it is told it received. They may not diverge."""
    doc = copy.deepcopy(load_default_registry_document())
    for entry in doc["families"]["category_breakdown"]:
        if entry["id"] == "single_category_breakdown":
            entry["shape"] = "distribution"
    with pytest.raises(ValueError, match="shape is fixed by the platform"):
        parse_shape_registry(doc, builtin=load_default_registry_document())


def test_revalidation_sweep_reports_only_invalid_stored_documents():
    """A stored document that would refuse every question is listed; NULL and
    still-valid documents are not."""
    good = load_default_registry_document()
    bad = copy.deepcopy(good)
    for entry in bad["families"]["category_breakdown"]:
        if entry["id"] == "single_category_breakdown":
            entry["shape"] = "distribution"
    reported = report_invalid_stored_registries([
        ("proj-good", good),
        ("proj-none", None),
        ("proj-bad", bad),
    ])
    assert [project_id for project_id, _ in reported] == ["proj-bad"]
    assert any("shape is fixed by the platform" in problem for problem in reported[0][1])


def test_chart_disabled_does_not_force_a_data_table():
    """Charts off is not the same as a chart that was blocked: only a refused
    chart forces the fallback table over cfg.include_data_table."""
    from src.planning.matcher import contract_for_presentation
    from src.planning.shape import normalize_result_shape
    from src.pipeline import _fallback_table_required

    roles = _breakdown_roles()
    registry = effective_shape_registry(None)

    disabled = match_shape_contract(
        field_roles=roles, call=None,
        chart_type_selector="none", limits=ShapeLimits(), registry=registry,
    )
    shaped = normalize_result_shape(
        ["region", "revenue"], [["EU", 5], ["US", 4]], roles, disabled, ShapeLimits(),
    )
    assert shaped.chart_type is None
    assert "chart_disabled" in shaped.notes
    assert _fallback_table_required(shaped) is False

    composition = next(item for item in registry if item.id == "composition_single_category")
    blocked_contract = contract_for_presentation(composition, roles, "pie", ShapeLimits())
    blocked = normalize_result_shape(
        ["region", "revenue"], [["EU", -1], ["US", 4]], roles, blocked_contract, ShapeLimits(),
        locked_presentation="pie",
    )
    assert blocked.chart_type is None
    assert "chart_blocked_by_quality" in blocked.notes
    assert _fallback_table_required(blocked) is True


def test_ranking_answer_charts_the_category_not_the_measure():
    from src.charts.binding import project_for_chart
    from src.planning.matcher import contract_for_presentation, list_eligible_shapes
    from src.planning.shape import normalize_result_shape

    roles = _breakdown_roles()
    registry = effective_shape_registry(None)
    eligible = list_eligible_shapes(roles, registry)
    assert any(entry.id == "ranking_top" for entry in eligible)
    ranking = next(entry for entry in registry if entry.id == "ranking_top")
    contract = contract_for_presentation(ranking, roles, "h_bar", ShapeLimits())
    shaped = normalize_result_shape(
        ["region", "revenue"],
        [["EU", 500], ["US", 400], ["APAC", 300]], roles, contract, ShapeLimits(),
        locked_presentation="h_bar",
    )
    assert shaped.contract.shape_id == "ranking_top"
    assert shaped.chart_type == "h_bar"
    chart_columns, chart_rows, note = project_for_chart(
        shaped.chart_type, shaped.contract.renderer_binding,
        shaped.columns, shaped.rows,
    )
    assert note is None
    # The renderers read columns[0] as the axis label and the rest as values.
    assert chart_columns[0] == "region"
    assert chart_rows[0] == ["EU", 500]


@pytest.mark.parametrize(
    "part, years, projection, outer, deployment, expected_periods",
    [
        ("order_quarter", ["order_year"], False, False, "same", ["2025-Q4", "2026-Q1"]),
        ("order_quarter", ["order_year"], False, True, "same", ["2025-Q4", "2026-Q1"]),
        ("ship_month", ["ship_year"], False, False, "same", ["2025-04", "2026-01"]),
        ("ship_month", ["order_year"], False, False, "same", None),
        ("loose_month", ["order_year"], False, False, "same", None),
        ("order_quarter", ["order_year", "ship_year"], False, False, "same", None),
        ("order_quarter", ["order_year"], True, False, "same", None),
        ("order_quarter", ["order_year"], True, True, "same", None),
        ("ship_month", ["ship_year"], False, False, "new_version", None),
        ("ship_month", ["ship_year"], False, False, "new_epoch", None),
        ("ship_month", ["ship_year"], False, False, "missing", None),
    ],
)
@pytest.mark.asyncio
async def test_period_labels_require_one_proven_year_and_part(
    part, years, projection, outer, deployment, expected_periods,
):
    import json
    from uuid import uuid4
    from types import SimpleNamespace
    from unittest.mock import patch

    from src.exec.query import execute_query
    from src.pipeline import _field_roles_for_query_call
    from src.planning.shape import normalize_result_shape
    from src.tools.spec import parse_tool_call
    from .test_agent_query_attribution import _FakeAsyncClient, _FakeResponse
    from .test_execution_scope_enforcement import ALLOWED_MODEL
    from .test_fr01_deployed_agg_defaults import _DEPLOY_EPOCH, _PUBLISHED, _VERSION_ID, _deployed_db

    profile = SimpleNamespace(
        id=ALLOWED_MODEL,
        deployment_identity=(str(_VERSION_ID), _DEPLOY_EPOCH),
        dimensions={
            name: {"is_time_dim": True, "key_encoding": encoding}
            for name, encoding in {
                "order_year": "year_integer", "ship_year": "year_integer",
                "ship_month": "month_integer",
                "loose_month": "month_integer",
            }.items()
        },
        hierarchies=[
            {"kind": "time", "date_dimension": "order_date", "levels": [
                {"dimension": "order_year", "time_unit": "year"},
                {"dimension": "order_quarter", "time_unit": "quarter"},
            ]},
            {"kind": "time", "date_dimension": "ship_date", "levels": [
                {"dimension": "ship_year", "time_unit": "year"},
                {"dimension": "ship_month", "time_unit": "month"},
            ]},
        ],
    )
    profile.dimensions["order_quarter"] = {
        "is_time_dim": True, "time_grain": "quarter", "data_type": "integer",
    }
    query = {"model_id": str(ALLOWED_MODEL), "measures": ["v"], "dimensions": [*years]}
    if projection:
        query["projections"] = [{"expr": {
            "fn": "extract", "args": [{"literal": "quarter"}, {"field": "ship_date"}],
        }, "alias": part}]
    else:
        query["dimensions"].append(part)
    if outer:
        query["outer"] = {
            "dimensions": [*years, part],
            "projections": [{"expr": {"fn": "sum", "args": [{"field": "v"}]}, "alias": "v"}],
        }
    call = parse_tool_call(json.dumps({"query": query}))
    columns = [*years, part, "v"]
    rows = [
        [2026, *([2024] if len(years) == 2 else []), 1, 6],
        [2025, *([2023] if len(years) == 2 else []), 4, 5],
    ]
    response = {"columns": columns, "rows": [dict(zip(columns, row)) for row in rows]}
    if deployment != "missing":
        response["executed_deployed_version_id"] = str(uuid4() if deployment == "new_version" else _VERSION_ID)
        response["executed_deploy_epoch"] = _DEPLOY_EPOCH + int(deployment == "new_epoch")
    with (
        patch("src.exec.query.httpx.AsyncClient", _FakeAsyncClient),
        patch.object(_FakeResponse, "json", return_value=response),
    ):
        execution = await execute_query(
            _deployed_db(_PUBLISHED), call, "jwt", allowed_model_ids={ALLOWED_MODEL},
        )
    roles = _field_roles_for_query_call(
        call, SimpleNamespace(model_profiles=[profile]), result_columns=execution.columns,
        result_rows=execution.rows, deployment_identity=execution.deployment_identity,
    )
    limits = ShapeLimits()
    contract = match_shape_contract(
        field_roles=roles, call=None, chart_type_selector="auto", limits=limits,
        registry=effective_shape_registry(None),
    )
    shaped = normalize_result_shape(columns, rows, roles, contract, limits)
    if expected_periods:
        assert shaped.chart_type == "line"
        assert shaped.columns == ["period", "v"]
        assert shaped.rows == [[expected_periods[1], 6], [expected_periods[0], 5]]
    else:
        assert "period" not in shaped.columns
        assert not shaped.presentation_disclosures


def test_registry_saved_with_the_earlier_recipe_labels_still_loads():
    """Projects saved question patterns with the earlier recipe names
    (direct_query, authored_measure, ...); they stay valid guidance."""
    doc = copy.deepcopy(load_default_registry_document())
    for entry in doc["question_patterns"]["entries"]:
        if entry["recipe_kind"] == "query":
            entry["recipe_kind"] = "authored_measure"
    parse_shape_registry(doc, builtin=load_default_registry_document())
    assert effective_question_patterns(doc)[0]["recipe_kind"] == "authored_measure"


def test_saved_temporal_shape_preserves_project_guidance_and_constraints():
    doc = load_default_registry_document()
    temporal = doc["families"]["temporal"]
    saved = copy.deepcopy(next(entry for entry in temporal if entry["id"] == "multi_series_time"))
    saved.update(id="time_series_by_category", planner_instructions="Group sales by month and region.")
    temporal.append(saved)
    entries = effective_shape_registry(doc)
    restored = next(entry for entry in entries if entry.id == saved["id"])
    assert restored.planner_instructions == saved["planner_instructions"]
    saved["required_constraints"] = []
    with pytest.raises(RegistryValidationError, match="required_constraints"):
        effective_shape_registry(doc)


def test_saved_bucket_shape_keeps_its_validation_contract():
    doc = load_default_registry_document()
    bucket = {
        "id": "distribution_existing_bucket", "shape": "distribution",
        "match": {"categories": 1, "values": 1},
        "renderer_binding": {"chart": "bar", "x": "bucket", "y": "value"},
        "required_constraints": ["bucket_axis_exists"], "data_quality_checks": ["bucket_order"],
        "fallback": "table", "narration_fact_contract": "distribution",
        "description": "Our transaction ranges",
    }
    doc["families"]["matrix_detail_distribution"].append(bucket)
    entries = effective_shape_registry(doc)
    assert next(entry for entry in entries if entry.id == bucket["id"]).description == bucket["description"]
    bucket["required_constraints"] = []
    with pytest.raises(RegistryValidationError, match="required_constraints"):
        effective_shape_registry(doc)
