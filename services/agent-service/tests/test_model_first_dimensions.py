"""Model-first dimension rule: ready-made dimensions / hierarchy levels win
over derived groupings (grain shorthand, DATE_TRUNC).

Background: turn ``4b4015f1`` planned ``{"name": "business_date", "grain":
"month"}`` although the model exposes ``business_date_year`` /
``business_date_month``. A function grain forces the source route and is
never served by aggregates or pockets. The deterministic repair existed but
was gated on trend-intent detection, which the user's wording ("trens",
"in the last 12 months") did not trigger.
"""
from __future__ import annotations

import types
import uuid

from src.judge.judge import JUDGE_INSTRUCTIONS
from src.narrate.narrate import _SHAPE_FACT_RULES
from src.planning.model_first import build_fingerprint_index, expression_fingerprint
from src.planning.validation import (
    apply_pre_validation_repairs,
    validate_tool_call_against_bundle,
)
from src.prompt.assembler import (
    _TASK_PREAMBLE,
    _ModelProfile,
    _format_model_layer,
    _hierarchy_summaries,
    _narrow_profile,
)
from src.tools.expressions import normalize_dimensions
from src.tools.spec import QueryToolCall, make_tool_spec

MODEL_ID = uuid.uuid4()
MODELY_DIMENSIONS = [
    "business_date",
    "business_date_year",
    "business_date_quarter",
    "business_date_month",
    "business_date_day",
    "country_code",
    "city_name",
]


MODELY_DEFINITIONS = {  # stored UDA expressions of modely, verbatim
    "business_date_year": 'EXTRACT(YEAR FROM ("business_date"))',
    "business_date_quarter": 'EXTRACT(QUARTER FROM ("business_date"))',
    "business_date_month": 'EXTRACT(MONTH FROM ("business_date"))',
    "business_date_day": 'CAST(("business_date") AS DATE)',
}
MODELY_PHYSICAL = {"business_date": "business_date", "country_code": "country_code", "city_name": "city_name"}


def _profile():
    """Profile shaped like the live modely load: definitions, fingerprints and
    physical columns present, so every substitution goes through identity."""
    return types.SimpleNamespace(
        id=MODEL_ID,
        measure_names=["base_amount"],
        dimension_names=list(MODELY_DIMENSIONS),
        filterable_where_names=list(MODELY_DIMENSIONS),
        sortable_names=[*MODELY_DIMENSIONS, "base_amount"],
        measure_metadata={},
        dimensions={
            name: {"kind": "time", "is_time_dim": True}
            for name in MODELY_DIMENSIONS
            if name.startswith("business_date")
        },
        dimension_definitions=dict(MODELY_DEFINITIONS),
        dimension_fingerprints=build_fingerprint_index(MODELY_DEFINITIONS),
        physical_columns=dict(MODELY_PHYSICAL),
        kpis=[],
    )


def _bundle(profile, previous_plan=None):
    return types.SimpleNamespace(
        system="system",
        user="user",
        narration_system="narration",
        allow_list_model_ids=[profile.id],
        model_profiles=[profile],
        persona_scopes=None,
        prior_questions=[],
        previous_plan=previous_plan,
    )


def _turn_4b4015f1_call() -> QueryToolCall:
    """The persisted plan of the live turn, verbatim in structure."""
    return QueryToolCall(
        model_id=str(MODEL_ID),
        measures=["base_amount"],
        dimensions=["business_date_month"],
        dimension_refs=normalize_dimensions([{"name": "business_date", "grain": "month"}]),
        where=[
            {"op": "eq", "name": "country_code", "value": "GB"},
            {"op": "between", "name": "business_date", "value": ["2025-09-01", "2026-09-16"]},
        ],
        having=[],
        sort=[{"name": "business_date", "direction": "asc"}],
        limit=100,
    )


# ── deterministic backstop (planning/validation.py) ───────────────────────


def test_grain_shorthand_is_not_rewritten_by_reading_definitions():
    """A date truncation is not replaced with EXTRACT year and month.

    Period identity comes from declared attributes the planner selected,
    not from the calculated field's definition.
    """
    call = _turn_4b4015f1_call()
    profile = _profile()
    apply_pre_validation_repairs(call, _bundle(profile))

    assert any(not ref.is_bare for ref in call.dimension_refs)
    assert call.dimensions != ["business_date_year", "business_date_month"]
    assert call.where == _turn_4b4015f1_call().where


def test_year_grain_shorthand_uses_the_model_year_dimension():
    call = QueryToolCall(
        model_id=str(MODEL_ID),
        measures=["base_amount"],
        dimensions=["business_date_year", "city_name"],
        dimension_refs=normalize_dimensions(
            [{"name": "business_date", "grain": "year"}, "city_name"]
        ),
        where=[],
        having=[],
        sort=[{"name": "business_date_year", "direction": "asc"}],
        limit=100,
    )
    profile = _profile()

    apply_pre_validation_repairs(call, _bundle(profile))

    assert any(not ref.is_bare for ref in call.dimension_refs)
    assert call.dimensions != ["business_date_year", "city_name"] or any(
        not ref.is_bare for ref in call.dimension_refs
    )


def test_bare_model_month_dimension_is_never_degraded_to_a_function_grain():
    call = QueryToolCall(
        model_id=str(MODEL_ID),
        measures=["base_amount"],
        dimensions=["business_date_year", "business_date_month"],
        dimension_refs=normalize_dimensions(["business_date_year", "business_date_month"]),
        where=[],
        having=[],
        sort=[
            {"name": "business_date_year", "direction": "asc"},
            {"name": "business_date_month", "direction": "asc"},
        ],
        limit=100,
    )
    profile = _profile()

    repaired = apply_pre_validation_repairs(call, _bundle(profile))

    assert repaired is False
    assert call.dimensions == ["business_date_year", "business_date_month"]
    assert [ref.is_bare for ref in call.dimension_refs] == [True, True]


def test_grain_shorthand_stays_when_the_model_has_no_matching_dimension():
    profile = _profile()
    profile.dimension_names = ["business_date", "country_code"]
    profile.sortable_names = ["business_date", "country_code", "base_amount"]
    call = _turn_4b4015f1_call()

    apply_pre_validation_repairs(call, _bundle(profile))

    assert call.dimensions == ["business_date_month"]
    assert call.dimension_refs[0].is_bare is False


def test_no_name_based_guessing_a_conventionally_named_dimension_without_a_definition_is_not_used():
    """The builder must not infer identity from names: ``business_date_month``
    with no stored definition is NOT a twin of the grain shorthand."""
    profile = _profile()
    profile.dimension_definitions = {}
    profile.dimension_fingerprints = {}
    call = _turn_4b4015f1_call()

    apply_pre_validation_repairs(call, _bundle(profile))

    assert call.dimensions == ["business_date_month"]
    assert call.dimension_refs[0].is_bare is False
    assert call.sort == [{"name": "business_date", "direction": "asc"}]


def test_the_planned_sort_is_sent_as_written():
    call = QueryToolCall(
        model_id=str(MODEL_ID), measures=["base_amount"],
        dimensions=["business_date_year", "business_date_month"],
        where=[], having=[],
        sort=[{"name": "business_date", "direction": "asc"}],
        limit=100,
    )
    profile = _profile()
    profile.hierarchies = [{
        "kind": "time",
        "levels": [
            {"dimension": "business_date_year", "time_unit": "year"},
            {"dimension": "business_date_month", "time_unit": "month"},
            {"dimension": "business_date", "time_unit": "day"},
        ],
    }]
    apply_pre_validation_repairs(call, _bundle(profile))
    assert call.sort == [{"name": "business_date", "direction": "asc"}]


# ── planner prompt (prompt/assembler.py, tools/spec.py) ───────────────────


def _model_profile(**overrides) -> _ModelProfile:
    base = dict(
        id=MODEL_ID, slug="modely", display_name="Modely",
        overview=None, analytical_capabilities=None,
        abbreviation_conflict_rules=None, example_questions=[],
        measure_names=["base_amount"],
        dimension_names=list(MODELY_DIMENSIONS),
        filterable_where_names=list(MODELY_DIMENSIONS),
        sortable_names=[*MODELY_DIMENSIONS, "base_amount"],
        calendar_aliases=[], dimension_aliases=[],
        dimension_value_hints={},
        dimensions={
            name: {"kind": "time", "is_time_dim": True, "time_grain": name.rsplit("_", 1)[-1]}
            for name in MODELY_DIMENSIONS
            if name.startswith("business_date_")
        },
        hierarchies=[{
            "name": "business date quarter hierarchy",
            "kind": "time",
            "levels": [
                {"name": "Year", "dimension": "business_date_year", "time_unit": "year"},
                {"name": "Quarter", "dimension": "business_date_quarter", "time_unit": "quarter"},
                {"name": "Month", "dimension": "business_date_month", "time_unit": "month"},
                {"name": "Day", "dimension": "business_date_day", "time_unit": "day"},
            ],
        }],
    )
    base.update(overrides)
    return _ModelProfile(**base)


def test_hierarchy_summaries_resolve_levels_to_dimensions_and_drop_unresolvable_ones():
    year_uda, month_uda, orphan_col = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rows = [
        ("calendar", "time", 0, "Year", "year", "user_defined_attribute", year_uda),
        ("calendar", "time", 1, "Month", "month", "user_defined_attribute", month_uda),
        ("geo", None, 0, "country", None, "physical_column", orphan_col),
    ]
    by_attribute = {
        ("user_defined_attribute", str(year_uda)): "business_date_year",
        ("user_defined_attribute", str(month_uda)): "business_date_month",
    }

    summaries = _hierarchy_summaries(rows, by_attribute)

    assert summaries == [{
        "name": "calendar",
        "kind": "time",
        "levels": [
            {"name": "Year", "dimension": "business_date_year", "time_unit": "year"},
            {"name": "Month", "dimension": "business_date_month", "time_unit": "month"},
        ],
    }]


def test_model_layer_lists_hierarchy_levels_as_ready_made_dimensions():
    text = _format_model_layer([_model_profile()], primary_model_id=MODEL_ID)

    assert "Hierarchies (every level is a ready-made dimension" in text
    assert (
        "  - business date quarter hierarchy (time): business_date_year [year] > "
        "business_date_quarter [quarter] > business_date_month [month] > "
        "business_date_day [day]"
    ) in text
    assert "grain shorthand only when no listed dimension or hierarchy level" in text


def test_persona_narrowing_removes_out_of_scope_hierarchy_levels():
    narrowed = _narrow_profile(
        _model_profile(),
        measure_names={"base_amount"},
        dimension_names={"business_date_year", "business_date_month", "city_name"},
    )
    assert narrowed.hierarchies == [{
        "name": "business date quarter hierarchy",
        "kind": "time",
        "levels": [
            {"name": "Year", "dimension": "business_date_year", "time_unit": "year"},
            {"name": "Month", "dimension": "business_date_month", "time_unit": "month"},
        ],
    }]
    fully_narrowed = _narrow_profile(
        _model_profile(), measure_names={"base_amount"}, dimension_names={"city_name"},
    )
    assert fully_narrowed.hierarchies == []
    assert "Hierarchies" not in _format_model_layer([fully_narrowed])


def test_worked_examples_show_the_model_dimension_form_first_and_function_forms_as_fallback():
    """Regression for the live turns 5cfefec3 / 070f54ba: the LLM copied the
    worked examples (grain shorthand, EXTRACT filter) over the rule. The
    primary examples must now show the listed-dimension form; the function
    forms are explicitly labelled fallbacks."""
    preamble = " ".join(_TASK_PREAMBLE.split())
    g = preamble.index("Example G —")
    g2 = preamble.index("Example G2 —")
    i = preamble.index("Example I —")
    i2 = preamble.index("Example I2 —")
    assert '"dimensions": ["<date_dimension>_year", "<date_dimension>_month"]' in preamble[g:g2]
    assert '{"name": "<date_dimension>", "grain": "month"}' not in preamble[g:g2]
    assert "ONLY when AVAILABLE MODELS lists no month-grain dimension" in preamble[g2:i]
    assert '{"name": "<date_dimension>_month", "op": "eq", "value": 6}' in preamble[i:i2]
    assert '"fn": "extract"' not in preamble[i:i2]
    assert "never the first choice" in preamble[i2:]
    spec = " ".join(make_tool_spec().split())
    assert "Model first: if AVAILABLE MODELS lists a dimension that already computes" in spec


def test_task_preamble_and_tool_spec_state_the_model_first_rule():
    preamble = " ".join(_TASK_PREAMBLE.split())
    assert "MODEL-FIRST DIMENSION RULE" in preamble
    assert "Grain shorthand is a fallback for a grain the model does not list" in preamble
    assert "also include the year dimension of the same date or hierarchy BEFORE it" in preamble

    spec = " ".join(make_tool_spec().split())
    assert "Model first" in spec
    assert "ONLY when AVAILABLE MODELS lists no month/quarter/year dimension or hierarchy level" in spec


# ── judge and narrator alignment ──────────────────────────────────────────


def test_judge_accepts_model_period_dimensions_as_the_preferred_trend_form():
    flattened = " ".join(JUDGE_INSTRUCTIONS.split())
    assert "groups by the model's own period dimensions or hierarchy levels" in flattened
    assert "must not be marked down against a DATE_TRUNC grain shorthand" in flattened
    assert "Year and month/quarter/week columns are date/time dimensions" in flattened


def test_narrator_names_split_year_and_part_columns_as_one_period():
    rules = " ".join(_SHAPE_FACT_RULES.split())
    assert "separate year and month/quarter/week columns" in rules
    assert "never the part number alone" in rules


# ── definition-based (fingerprint) substitution — planning/model_first.py ──
#
# Dimension names deliberately do NOT follow the ``<date>_<part>`` convention
# so the name-based safety net cannot fire; only the shared-canonicaliser
# identity can explain a substitution. Definitions are modely's stored UDA
# expressions verbatim; the physical column behind ``business_date`` is given
# a different name to prove the semantic -> physical rendering.

FACT_DEFINITIONS = {
    "fiscal_yr": 'EXTRACT(YEAR FROM ("biz_dt"))',
    "fiscal_qtr": 'EXTRACT(QUARTER FROM ("biz_dt"))',
    "fiscal_mo": 'EXTRACT(MONTH FROM ("biz_dt"))',
    "biz_day": 'CAST(("biz_dt") AS DATE)',
    # Calendar-table attribute over a different column: must never match a
    # fact-date expression.
    "calendar_month": 'EXTRACT(MONTH FROM ("date_key"))',
}
PHYSICAL = {"business_date": "biz_dt", "city_name": "city_name", "country_code": "country_code"}


def _fingerprint_profile(definitions=None, physical=None, dimensions=None):
    definitions = FACT_DEFINITIONS if definitions is None else definitions
    physical = PHYSICAL if physical is None else physical
    names = dimensions or [*physical.keys(), *definitions.keys()]
    profile = _profile()
    profile.dimension_names = list(names)
    profile.filterable_where_names = list(names)
    profile.sortable_names = [*names, "base_amount"]
    profile.dimension_definitions = dict(definitions)
    profile.dimension_fingerprints = build_fingerprint_index(definitions)
    profile.physical_columns = dict(physical)
    return profile


def test_fingerprint_index_uses_the_shared_canonicaliser_and_drops_ambiguity():
    index = build_fingerprint_index({
        "a": 'EXTRACT(MONTH FROM ("biz_dt"))',
        "b": 'EXTRACT(MONTH FROM "biz_dt")',   # same identity as a -> ambiguous
        "c": "not ( valid sql",
        "d": 'LOWER("city_name")',
    })
    assert set(index.values()) == {"d"}
    assert index[expression_fingerprint('lower("city_name")')] == "d"


def test_grain_shorthand_is_not_replaced_by_definition_matched_year_and_part():
    call = QueryToolCall(
        model_id=str(MODEL_ID), measures=["base_amount"],
        dimensions=["business_date_month"],
        dimension_refs=normalize_dimensions([{"name": "business_date", "grain": "month"}]),
        where=[{"op": "eq", "name": "country_code", "value": "GB"}], having=[],
        sort=[{"name": "business_date_month", "direction": "asc"}], limit=100,
    )
    profile = _fingerprint_profile()

    apply_pre_validation_repairs(call, _bundle(profile))

    assert call.dimensions != ["fiscal_yr", "fiscal_mo"]
    assert any(not ref.is_bare for ref in call.dimension_refs)
    assert "fiscal_yr" not in {item.get("name") for item in call.sort}


def test_year_grain_shorthand_is_replaced_by_the_definition_matched_year_dimension():
    call = QueryToolCall(
        model_id=str(MODEL_ID), measures=["base_amount"],
        dimensions=["business_date_year", "city_name"],
        dimension_refs=normalize_dimensions(
            [{"name": "business_date", "grain": "year"}, "city_name"]
        ),
        where=[], having=[], sort=[{"name": "business_date_year", "direction": "desc"}],
        limit=100,
    )
    profile = _fingerprint_profile()

    apply_pre_validation_repairs(call, _bundle(profile))
    assert call.dimensions != ["fiscal_yr", "city_name"]
    assert any(not ref.is_bare for ref in call.dimension_refs)


def test_extract_expression_is_not_replaced_by_a_definition_match():
    call = QueryToolCall(
        model_id=str(MODEL_ID), measures=["base_amount"],
        dimensions=["quarter_of_year"],
        dimension_refs=normalize_dimensions([{
            "expr": {"fn": "extract", "args": [{"literal": "quarter"}, {"field": "business_date"}]},
            "alias": "quarter_of_year",
        }]),
        where=[], having=[], sort=[{"name": "quarter_of_year", "direction": "asc"}],
        limit=100,
    )
    profile = _fingerprint_profile()

    apply_pre_validation_repairs(call, _bundle(profile))
    assert call.dimensions != ["fiscal_qtr"]
    assert call.dimension_refs[0].is_bare is False


def test_expression_without_a_ready_made_twin_is_left_as_written():
    call = QueryToolCall(
        model_id=str(MODEL_ID), measures=["base_amount"],
        dimensions=["city_lower"],
        dimension_refs=normalize_dimensions([{
            "expr": {"fn": "lower", "args": [{"field": "city_name"}]},
            "alias": "city_lower",
        }]),
        where=[], having=[], sort=[], limit=100,
    )
    profile = _fingerprint_profile()

    assert apply_pre_validation_repairs(call, _bundle(profile)) is False
    assert call.dimensions == ["city_lower"]
    assert call.dimension_refs[0].is_bare is False


def test_calendar_attribute_over_another_column_never_matches_the_fact_date():
    definitions = {"calendar_month": FACT_DEFINITIONS["calendar_month"],
                   "calendar_year": 'EXTRACT(YEAR FROM ("date_key"))'}
    call = _turn_4b4015f1_call()
    profile = _fingerprint_profile(definitions=definitions)

    apply_pre_validation_repairs(call, _bundle(profile))

    assert call.dimensions == ["business_date_month"]
    assert call.dimension_refs[0].is_bare is False


def test_month_part_without_a_year_part_is_not_substituted():
    definitions = {"fiscal_mo": FACT_DEFINITIONS["fiscal_mo"]}
    call = _turn_4b4015f1_call()
    profile = _fingerprint_profile(definitions=definitions)

    apply_pre_validation_repairs(call, _bundle(profile))

    assert call.dimensions == ["business_date_month"]


def test_out_of_scope_twin_is_never_substituted_in():
    profile = _fingerprint_profile(
        dimensions=["business_date", "city_name", "country_code", "fiscal_mo"],
    )  # fiscal_yr defined but not in the persona's dimension list
    call = _turn_4b4015f1_call()

    apply_pre_validation_repairs(call, _bundle(profile))

    assert call.dimensions == ["business_date_month"]


def test_persona_narrowing_drops_definitions_fingerprints_and_columns():
    profile = _model_profile(
        dimension_names=list(PHYSICAL) + list(FACT_DEFINITIONS),
        dimension_definitions=dict(FACT_DEFINITIONS),
        dimension_fingerprints=build_fingerprint_index(FACT_DEFINITIONS),
        physical_columns=dict(PHYSICAL),
    )
    narrowed = _narrow_profile(
        profile, measure_names={"base_amount"},
        dimension_names={"business_date", "fiscal_mo"},
    )
    assert set(narrowed.dimension_definitions) == {"fiscal_mo"}
    assert set(narrowed.dimension_fingerprints.values()) == {"fiscal_mo"}
    assert set(narrowed.physical_columns) == {"business_date"}


def _structured_where(fn: str, unit: str, field: str, op: str, right):
    return {
        "left": {"fn": fn, "args": [{"literal": unit}, {"field": field}]},
        "op": op,
        "right": right,
    }


def test_extract_where_is_not_rewritten_onto_a_definition_matched_dimension():
    from src.tools.spec import parse_tool_call
    raw = {"query": {
        "model_id": str(MODEL_ID), "measures": ["base_amount"], "dimensions": ["city_name"],
        "where": [
            _structured_where("extract", "month", "business_date", "eq", {"literal": 6}),
            _structured_where("extract", "year", "business_date", "in",
                              [{"literal": 2025}, {"literal": 2026}]),
            {"name": "country_code", "op": "eq", "value": "GB"},
        ],
        "having": [], "sort": [],
    }}
    call = parse_tool_call(json_dumps(raw))
    assert len(call.where_refs) == 2
    profile = _fingerprint_profile()

    apply_pre_validation_repairs(call, _bundle(profile))

    assert len(call.where_refs) == 2
    assert {"name": "fiscal_mo", "op": "eq", "value": 6} not in call.where
    assert {"name": "fiscal_yr", "op": "in", "value": [2025, 2026]} not in call.where
    assert {"name": "country_code", "op": "eq", "value": "GB"} in call.where


def test_where_comparison_without_a_twin_or_with_a_column_right_side_stays_structured():
    from src.tools.spec import parse_tool_call
    raw = {"query": {
        "model_id": str(MODEL_ID), "measures": ["base_amount"], "dimensions": ["city_name"],
        "where": [
            {"left": {"fn": "lower", "args": [{"field": "city_name"}]}, "op": "eq",
             "right": {"literal": "cairo"}},
            _structured_where("extract", "month", "business_date", "eq",
                              {"fn": "extract", "args": [{"literal": "month"}, {"field": "business_date"}]}),
        ],
        "having": [], "sort": [],
    }}
    call = parse_tool_call(json_dumps(raw))
    profile = _fingerprint_profile()

    repaired = apply_pre_validation_repairs(call, _bundle(profile))

    assert repaired is False
    assert len(call.where_refs) == 2
    assert call.where == []


def test_extract_grouping_and_filter_are_not_rewritten_from_definitions():
    from src.tools.spec import parse_tool_call
    raw = {"query": {
        "model_id": str(MODEL_ID), "measures": ["base_amount"],
        "dimensions": [{"expr": {"fn": "extract", "args": [{"literal": "quarter"}, {"field": "business_date"}]},
                        "alias": "q"}],
        "where": [_structured_where("extract", "quarter", "business_date", "between",
                                    [{"literal": 1}, {"literal": 2}])],
        "having": [], "sort": [{"name": "q", "direction": "asc"}],
    }}
    call = parse_tool_call(json_dumps(raw))
    profile = _fingerprint_profile()

    apply_pre_validation_repairs(call, _bundle(profile))

    assert call.dimensions != ["fiscal_qtr"]
    assert call.where != [{"name": "fiscal_qtr", "op": "between", "value": [1, 2]}]
    assert any(not ref.is_bare for ref in call.dimension_refs)


def json_dumps(obj) -> str:
    import json
    return json.dumps(obj)


def test_model_layer_prints_each_derived_dimension_definition():
    profile = _model_profile(
        dimension_names=["business_date", "business_date_month"],
        dimension_definitions={"business_date_month": 'EXTRACT(MONTH FROM ("business_date"))'},
        physical_metadata_disclosed=True,
    )
    text = _format_model_layer([profile])
    assert "Dimension semantics (type, grain, definition):" in text
    assert "  - business_date_month (date, month grain) = EXTRACT(MONTH FROM (business_date))" in text
    assert "\n  - business_date\n" in text  # a physical dimension prints no definition


WRAPPED_MONTH = 'COALESCE(EXTRACT(MONTH FROM ("biz_dt")), 0)'


def test_a_wrapped_period_expression_is_not_matched_to_a_calculated_field():
    """Bug-10741: COALESCE(EXTRACT(...)) is still a period expression, so
    the calculated field with the same formula is not chosen for it."""
    from src.tools.spec import parse_tool_call
    wrapped = {"fn": "coalesce", "args": [
        {"fn": "extract", "args": [{"literal": "month"}, {"field": "business_date"}]},
        {"literal": 0},
    ]}
    raw = {"query": {
        "model_id": str(MODEL_ID), "measures": ["base_amount"],
        "dimensions": [{"expr": wrapped, "alias": "mo"}],
        "where": [{"left": wrapped, "op": "eq", "right": {"literal": 6}}],
        "having": [], "sort": [],
    }}
    call = parse_tool_call(json_dumps(raw))
    profile = _fingerprint_profile(definitions={**FACT_DEFINITIONS, "mo_or_zero": WRAPPED_MONTH})
    assert expression_fingerprint(WRAPPED_MONTH) in profile.dimension_fingerprints

    apply_pre_validation_repairs(call, _bundle(profile))

    assert "mo_or_zero" not in call.dimensions
    assert len(call.where_refs) == 1
    assert {"name": "mo_or_zero", "op": "eq", "value": 6} not in call.where


def test_narrowing_drops_a_date_pointer_outside_the_scope():
    """Bug-10744: a hierarchy kept for its in-scope levels does not carry
    the name of a date the persona cannot use."""
    profile = _model_profile(hierarchies=[{
        "name": "calendar", "kind": "time", "date_dimension": "business_date",
        "levels": [
            {"name": "Year", "dimension": "business_date_year", "time_unit": "year"},
            {"name": "Month", "dimension": "business_date_month", "time_unit": "month"},
        ],
    }])
    hidden = _narrow_profile(
        profile, measure_names={"base_amount"},
        dimension_names={"business_date_year", "business_date_month"},
    )
    assert "date_dimension" not in hidden.hierarchies[0]
    visible = _narrow_profile(
        profile, measure_names={"base_amount"},
        dimension_names={"business_date", "business_date_year", "business_date_month"},
    )
    assert visible.hierarchies[0]["date_dimension"] == "business_date"
