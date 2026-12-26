"""Strict validation for shape registry documents (built-in or project-saved).

The matcher (`_entry_matches`, `_bind_renderer`) and the quality evaluator
assume well-typed input. A modeller-edited document must be proven to use
only the vocabulary those consumers implement before it is stored.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.planning.enums import AnalyticalShape
from src.planning.result_rules import RESULT_RULE_CHARTS, RESULT_RULE_KEYS

# Previously saved project copies retain their fixed validation contracts.
# These entries are never offered as built-in presentation candidates.
_RETIRED_CONTRACTS = json.loads(
    (Path(__file__).resolve().parents[2] / "config" / "retired_shape_contracts.json").read_text(encoding="utf-8")
)

DOCUMENT_VERSION = 1
MAX_DOCUMENT_BYTES = 256_000
MAX_TEXT_LENGTH = 1_000
MAX_ID_LENGTH = 80

MATCH_COUNT_KEYS = frozenset({
    "axes", "temporal", "categories", "values",
    "min_values", "max_values", "min_categories", "max_categories",
})
MATCH_KEYS = MATCH_COUNT_KEYS
CATALOGUE_FAMILY = "review_table_coverage"

CHARTS = frozenset({
    "kpi", "bar", "h_bar", "line", "multi_line", "multi_line_wide",
    "pie", "grouped_bar", "stacked_bar",
})
BINDING_KEYS = frozenset({"chart", "x", "y", "series", "segment", "value", "values", "cards", "lines"})
# Placeholders `_bind_renderer` resolves; "period" is the synthetic combined
# temporal key built by shape.py.
BINDING_PLACEHOLDERS = frozenset({
    "temporal", "category", "primary_category", "secondary_category",
    "bucket", "value", "values", "period",
})
# Chart -> binding keys that must be present (besides "chart").
CHART_REQUIRED_BINDINGS: dict[str, frozenset[str]] = {
    "kpi": frozenset(),
    "bar": frozenset({"x", "y"}),
    "h_bar": frozenset({"x", "y"}),
    "line": frozenset({"x", "y"}),
    "multi_line": frozenset({"x", "series", "y"}),
    "multi_line_wide": frozenset({"x", "lines"}),
    "pie": frozenset({"segment", "value"}),
    "grouped_bar": frozenset({"x", "y"}),
    "stacked_bar": frozenset({"x", "y"}),
}
# Shape -> charts the runtime can produce for it.
SHAPE_CHARTS: dict[str, frozenset[str]] = {
    "kpi": frozenset({"kpi"}),
    "kpi_set": frozenset({"kpi"}),
    "breakdown": frozenset({"bar", "h_bar"}),
    "ranking": frozenset({"h_bar", "bar", "grouped_bar"}),
    "time_series": frozenset({"line", "bar"}),
    "multi_series_time": frozenset({"multi_line"}),
    "multi_metric_time": frozenset({"multi_line_wide"}),
    "grouped_comparison": frozenset({"grouped_bar", "bar"}),
    "stacked_composition": frozenset({"pie", "bar", "h_bar", "stacked_bar"}),
    "matrix": frozenset({"stacked_bar"}),
    "detail_table": frozenset(),
    "distribution": frozenset({"bar"}),
    "unsupported": frozenset(),
}
# Quality checks with an implementation in src/planning/quality.py.
IMPLEMENTED_CHECKS = frozenset({
    "category_limit", "pie_suitable", "time_series", "multi_series",
    "matrix_size", "table_size", "additive_values",
})
# Names present in the built-in catalogue with no runtime consumer. Accepted
# only where the built-in entry already carries them.
DESCRIPTIVE_CHECKS = frozenset({"ranking", "bucket_order", "empty_result"})
# Chart -> checks that must be present so a modeller cannot make an unsuitable
# chart acceptable by deleting a check name.
CHART_MANDATORY_CHECKS: dict[str, frozenset[str]] = {
    "pie": frozenset({"pie_suitable"}),
    "line": frozenset({"time_series"}),
    "multi_line": frozenset({"time_series", "multi_series"}),
    "multi_line_wide": frozenset({"time_series"}),
    "bar": frozenset({"category_limit"}),
    "h_bar": frozenset({"category_limit"}),
}
SHAPE_MANDATORY_CHECKS: dict[str, frozenset[str]] = {
    "matrix": frozenset({"matrix_size"}),
    "detail_table": frozenset({"table_size"}),
}
FALLBACKS = frozenset({"table", "clarify", "refuse"})
NARRATION_CONTRACTS = frozenset({
    "kpi", "kpi_set", "breakdown", "grouped_comparison", "ranking", "composition",
    "time_series", "multi_metric_time", "multi_series_time", "matrix",
    "detail_table", "distribution", "ambiguous_shape", "chart_disabled",
    "compound_metric", "unsupported", "empty_result", "time_variant_measure",
    "unsupported_raw_records", "unsupported_renderer",
})
# Executable fields of guard entries that a project document may not change.
PROTECTED_GUARD_FIELDS = ("shape", "match", "renderer_binding", "fallback", "data_quality_checks")
# Fields with no runtime consumer: a project document may not change them on
# a built-in entry, and new entries may only use the fixed values below.
DESCRIPTIVE_FIELDS = ("required_constraints", "narration_fact_contract", "insight_fact_contract")

ENTRY_REQUIRED = frozenset({
    "id", "shape", "match", "required_constraints", "renderer_binding",
    "data_quality_checks", "fallback", "narration_fact_contract",
})
ENTRY_OPTIONAL = frozenset({
    "insight_fact_contract", "description", "planner_instructions", "narration_instructions",
    "result_rules",
})
QUESTION_PATTERN_TOOLS = frozenset({
    "query", "evaluate_kpi", "preview_named_set", "suggest_aggregate", "describe_model",
})
QUESTION_PATTERN_FIELDS = frozenset({
    "id", "description", "examples", "required_slots", "compatible_tools",
    "required_evidence", "recipe_kind", "planner_instructions",
    "narration_instructions",
})
#: A question pattern is planner guidance. Its recipe says which tool answers
#: it; only ``definition`` changes runtime handling (the definition is relayed
#: from the model service instead of written by the planner).
QUESTION_RECIPE_TOOLS = {
    "query": "query",
    "kpi": "evaluate_kpi",
    "definition": "describe_model",
    # Labels saved by project registries written with the earlier
    # question-shapes vocabulary. They are accepted as plain query guidance;
    # none of them gates or refuses a question.
    "direct_query": "query",
    "top_n": "query",
    "latest_entity": "query",
    "authored_measure": "query",
    "authored_change": "query",
    "exception_list": "query",
    "exact_key_detail": "query",
}


def _validate_question_patterns(raw: Any, problems: list[str]) -> None:
    if raw is None:
        # Optional: a registry saved before question patterns existed uses the
        # built-in set (see matcher.effective_question_patterns).
        return
    if not isinstance(raw, dict) or raw.get("version") != 1:
        problems.append("question_patterns must be a version 1 object")
        return
    entries = raw.get("entries")
    if not isinstance(entries, list):
        problems.append("question_patterns.entries must be a list")
        return
    if len(entries) > 64:
        problems.append("question_patterns supports at most 64 entries")
    ids: set[str] = set()
    for index, entry in enumerate(entries):
        where = f"question_patterns.entries[{index}]"
        if not isinstance(entry, dict):
            problems.append(f"{where}: must be an object")
            continue
        unknown = sorted(set(entry) - QUESTION_PATTERN_FIELDS)
        missing = sorted(
            QUESTION_PATTERN_FIELDS - {"planner_instructions", "narration_instructions"} - set(entry)
        )
        if unknown:
            problems.append(f"{where}: unknown keys {unknown}")
        if missing:
            problems.append(f"{where}: missing keys {missing}")
        pattern_id = entry.get("id")
        if (
            not isinstance(pattern_id, str) or not pattern_id.strip()
            or len(pattern_id) > MAX_ID_LENGTH or pattern_id in ids
        ):
            problems.append(f"{where}: id must be unique and non-empty")
        else:
            ids.add(pattern_id)
        for field in ("examples", "required_slots", "compatible_tools", "required_evidence"):
            value = entry.get(field)
            if not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value):
                problems.append(f"{where}: {field} must be a non-empty string list")
            elif field == "examples" and any(len(item) > MAX_TEXT_LENGTH for item in value):
                problems.append(f"{where}: examples must each be at most {MAX_TEXT_LENGTH} characters")
        tools = entry.get("compatible_tools")
        if isinstance(tools, list) and all(isinstance(tool, str) for tool in tools):
            if not set(tools) <= QUESTION_PATTERN_TOOLS:
                problems.append(f"{where}: compatible_tools contains an unsupported tool")
        recipe = entry.get("recipe_kind")
        if not isinstance(recipe, str) or recipe not in QUESTION_RECIPE_TOOLS:
            problems.append(f"{where}: unsupported recipe_kind")
        elif isinstance(tools, list) and tools != [QUESTION_RECIPE_TOOLS[recipe]]:
            problems.append(f"{where}: recipe_kind requires tool {QUESTION_RECIPE_TOOLS[recipe]}")
        for key in ("description", "planner_instructions", "narration_instructions"):
            value = entry.get(key)
            if value is not None and (not isinstance(value, str) or len(value) > MAX_TEXT_LENGTH):
                problems.append(f"{where}: {key} must be text of at most {MAX_TEXT_LENGTH} characters")


class RegistryValidationError(ValueError):
    """One message per problem, joined for the API detail."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("; ".join(problems))


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _text_or_none(entry: dict, key: str, problems: list[str], where: str) -> None:
    value = entry.get(key)
    if value is None:
        return
    if not isinstance(value, str):
        problems.append(f"{where}: {key} must be a string")
    elif len(value) > MAX_TEXT_LENGTH:
        problems.append(f"{where}: {key} exceeds {MAX_TEXT_LENGTH} characters")


def _validate_match(match: Any, family: str, where: str, problems: list[str]) -> None:
    if not isinstance(match, dict):
        problems.append(f"{where}: match must be an object")
        return
    unknown = sorted(set(match) - MATCH_KEYS)
    if unknown:
        problems.append(f"{where}: unknown match keys {unknown}")
    for key in MATCH_COUNT_KEYS & set(match):
        if not _is_count(match[key]):
            problems.append(f"{where}: match.{key} must be a non-negative integer")
    for low, high in (("min_values", "max_values"), ("min_categories", "max_categories")):
        if _is_count(match.get(low)) and _is_count(match.get(high)) and match[low] > match[high]:
            problems.append(f"{where}: match.{low} is greater than match.{high}")
    intent = match.get("intent")
    if intent is not None:
        problems.append(f"{where}: match.intent is not used; eligibility is by counts and family")
    if family == CATALOGUE_FAMILY:
        return
    if family == "guards" and not (MATCH_COUNT_KEYS & set(match)):
        problems.append(f"{where}: guard match must declare at least one count condition")


def _validate_binding(binding: Any, shape: str | None, family: str, where: str, problems: list[str]) -> str | None:
    if not isinstance(binding, dict):
        problems.append(f"{where}: renderer_binding must be an object")
        return None
    unknown = sorted(set(binding) - BINDING_KEYS)
    if unknown:
        problems.append(f"{where}: unknown renderer_binding keys {unknown}")
    for key, value in binding.items():
        if not isinstance(value, str) or not value:
            problems.append(f"{where}: renderer_binding.{key} must be a non-empty string")
        elif key != "chart" and value not in BINDING_PLACEHOLDERS:
            problems.append(
                f"{where}: renderer_binding.{key} must be one of {sorted(BINDING_PLACEHOLDERS)}, got {value!r}"
            )
    chart = binding.get("chart")
    if not isinstance(chart, str) or not chart:
        return None
    if chart not in CHARTS:
        problems.append(f"{where}: unsupported chart {chart!r}; supported: {sorted(CHARTS)}")
        return None
    allowed = SHAPE_CHARTS.get(shape or "", frozenset())
    if shape is not None and chart not in allowed:
        problems.append(f"{where}: chart {chart!r} is not producible for shape {shape!r}; allowed: {sorted(allowed) or 'table only'}")
    # Catalogue rows document intended charts without executable bindings.
    if family != CATALOGUE_FAMILY:
        missing = sorted(CHART_REQUIRED_BINDINGS.get(chart, frozenset()) - set(binding))
        if missing:
            problems.append(f"{where}: chart {chart!r} requires renderer_binding keys {missing}")
    return chart


def _validate_result_rules(rules: Any, where: str, problems: list[str]) -> None:
    if rules is None:
        return
    if not isinstance(rules, list):
        problems.append(f"{where}: result_rules must be a list")
        return
    seen: set[str] = set()
    for index, rule in enumerate(rules):
        at = f"{where}: result_rules[{index}]"
        if not isinstance(rule, dict) or set(rule) != RESULT_RULE_KEYS:
            problems.append(f"{at} must be an object with exactly {sorted(RESULT_RULE_KEYS)}")
            continue
        when, chart = rule["when"], rule["chart"]
        if not isinstance(chart, str):
            problems.append(f"{at}.chart must be a string")
        if not isinstance(when, str) or when not in RESULT_RULE_CHARTS:
            problems.append(f"{at}.when: unsupported condition {when!r}; supported: {sorted(RESULT_RULE_CHARTS)}")
            continue
        if when in seen:
            problems.append(f"{at}: condition {when!r} is listed more than once")
        seen.add(when)
        if isinstance(chart, str) and chart not in RESULT_RULE_CHARTS[when]:
            problems.append(
                f"{at}.chart: condition {when!r} can show {sorted(RESULT_RULE_CHARTS[when])}, got {chart!r}"
            )


def _validate_checks(
    checks: Any,
    chart: str | None,
    shape: str | None,
    builtin: dict | None,
    where: str,
    problems: list[str],
    *,
    shipped: bool,
) -> None:
    if not isinstance(checks, list) or not all(isinstance(c, str) for c in checks):
        problems.append(f"{where}: data_quality_checks must be a list of strings")
        return
    builtin_checks = set(builtin.get("data_quality_checks", [])) if builtin else set()
    for name in checks:
        if name in IMPLEMENTED_CHECKS:
            continue
        if name in DESCRIPTIVE_CHECKS and (name in builtin_checks or shipped):
            continue
        problems.append(f"{where}: data_quality_checks contains {name!r} which has no runtime implementation")
    required = set(CHART_MANDATORY_CHECKS.get(chart or "", frozenset())) | set(SHAPE_MANDATORY_CHECKS.get(shape or "", frozenset()))
    if shipped:
        required = set()
    elif builtin is not None:
        builtin_chart = (builtin.get("renderer_binding") or {}).get("chart")
        if chart == builtin_chart:
            # A modeller may not delete a check the shipped entry already uses
            # to keep a chart honest; checks the shipped entry never had are
            # not invented here (ranking_top is h_bar without category_limit).
            required &= builtin_checks
    missing = sorted(required - set(checks))
    if missing:
        problems.append(f"{where}: chart/shape requires data_quality_checks {missing}")


def validate_registry_document(raw: Any, builtin: dict[str, Any] | None) -> None:
    """Raise RegistryValidationError listing every problem found.

    ``builtin`` is the shipped document; it is used to protect guard entries
    and descriptive fields. Pass None when validating the shipped file itself.
    """
    problems: list[str] = []
    if not isinstance(raw, dict):
        raise RegistryValidationError(["shape registry must be a JSON object"])
    if len(json.dumps(raw)) > MAX_DOCUMENT_BYTES:
        problems.append(f"shape registry exceeds {MAX_DOCUMENT_BYTES} bytes")
    if raw.get("version") != DOCUMENT_VERSION:
        problems.append(f"shape registry version must be {DOCUMENT_VERSION}")
    _validate_question_patterns(raw.get("question_patterns"), problems)
    families = raw.get("families")
    if not isinstance(families, dict) or not families:
        raise RegistryValidationError(problems + ["shape registry must contain grouped families"])
    builtin_entries: dict[str, dict] = dict(_RETIRED_CONTRACTS) if builtin is not None else {}
    builtin_family: dict[str, str] = {}
    for fam, items in ((builtin or {}).get("families") or {}).items():
        for item in items:
            builtin_entries[item["id"]] = item
            builtin_family[item["id"]] = fam

    shipped = builtin is None
    seen: set[str] = set()
    for family, items in families.items():
        if not isinstance(items, list):
            problems.append(f"family {family!r} must be a list")
            continue
        for index, entry in enumerate(items):
            where = f"{family}[{index}]"
            if not isinstance(entry, dict):
                problems.append(f"{where}: entry must be an object")
                continue
            entry_id = entry.get("id")
            if not isinstance(entry_id, str) or not entry_id.strip() or len(entry_id) > MAX_ID_LENGTH:
                problems.append(f"{where}: id must be a non-empty string of at most {MAX_ID_LENGTH} characters")
                entry_id = None
            else:
                where = entry_id
                if entry_id in seen:
                    problems.append(f"{where}: duplicate id")
                seen.add(entry_id)
            missing = sorted(ENTRY_REQUIRED - set(entry))
            if missing:
                problems.append(f"{where}: missing keys {missing}")
            unknown = sorted(set(entry) - ENTRY_REQUIRED - ENTRY_OPTIONAL)
            if unknown:
                problems.append(f"{where}: unknown keys {unknown}")
            shape = entry.get("shape")
            if not isinstance(shape, str) or shape not in {s.value for s in AnalyticalShape}:
                problems.append(f"{where}: unsupported shape {shape!r}")
                shape = None
            _validate_match(entry.get("match"), family, where, problems)
            chart = _validate_binding(entry.get("renderer_binding"), shape, family, where, problems)
            builtin_entry = builtin_entries.get(entry_id) if entry_id else None
            _validate_checks(
                entry.get("data_quality_checks"),
                chart,
                shape,
                builtin_entry,
                where,
                problems,
                shipped=shipped,
            )
            _validate_result_rules(entry.get("result_rules"), where, problems)
            if entry.get("result_rules") and family in ("guards", CATALOGUE_FAMILY):
                problems.append(f"{where}: result_rules are not allowed in family {family!r}")
            fallback = entry.get("fallback")
            if not isinstance(fallback, str) or fallback not in FALLBACKS:
                problems.append(f"{where}: fallback must be one of {sorted(FALLBACKS)}")
            contract = entry.get("narration_fact_contract")
            if not isinstance(contract, str) or contract not in NARRATION_CONTRACTS:
                problems.append(f"{where}: unsupported narration_fact_contract {contract!r}")
            constraints = entry.get("required_constraints")
            if not isinstance(constraints, list) or not all(isinstance(item, str) for item in constraints):
                problems.append(f"{where}: required_constraints must be a list of strings")
            _text_or_none(entry, "insight_fact_contract", problems, where)
            for key in ("description", "planner_instructions", "narration_instructions"):
                _text_or_none(entry, key, problems, where)
            if builtin_entry is not None:
                # Descriptive fields and fallback have no editable consumer.
                # `shape` is pinned with them: it drives which narration facts
                # are derived, while narration_fact_contract names the contract
                # the narrator is told it received. Letting one change without
                # the other hands the narrator facts under the wrong label.
                for key in (*DESCRIPTIVE_FIELDS, "fallback", "shape"):
                    if entry.get(key) != builtin_entry.get(key):
                        problems.append(f"{where}: {key} is fixed by the platform and may not be changed")
                if builtin_family.get(entry_id) == "guards":
                    for key in PROTECTED_GUARD_FIELDS:
                        if entry.get(key) != builtin_entry.get(key):
                            problems.append(f"{where}: guard entry field {key} may not be changed")
                    if family != "guards":
                        problems.append(
                            f"{where}: shipped guard entry may not move out of family "
                            "'guards'"
                        )
                elif family == "guards":
                    problems.append(
                        f"{where}: project documents may not move entries into the "
                        "platform-owned guards family"
                    )
            elif entry_id and builtin is not None:
                # New entries: presentation failure always falls back to a table.
                if fallback != "table":
                    problems.append(f"{where}: new entries must use fallback 'table'")
                # Bug-10125: guards are platform-owned — projects may retain
                # shipped guard entries but may not add new ones or move entries
                # into the guards family.
                if family == "guards":
                    problems.append(
                        f"{where}: project documents may not add entries to the "
                        "platform-owned guards family"
                    )
    if builtin is not None:
        for guard_id, fam in builtin_family.items():
            if fam == "guards" and guard_id not in seen:
                problems.append(f"guard entry {guard_id!r} must be present")
    if problems:
        raise RegistryValidationError(problems)
