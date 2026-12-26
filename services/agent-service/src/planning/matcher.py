"""Config-backed analytical shape matcher."""
from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from src.planning.contracts import SUPPORTING_VALUE, FieldRole, ShapeContract, ShapeLimits
from src.planning.enums import AnalyticalShape, AxisRole, ValueRole
from src.planning.shape_registry_schema import (
    CATALOGUE_FAMILY,
    RegistryValidationError,
    validate_registry_document,
)


logger = logging.getLogger(__name__)

_DEFAULT_REGISTRY_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "shape_registry.json"
)


@dataclass(frozen=True)
class ShapeRegistryEntry:
    id: str
    family: str
    shape: AnalyticalShape
    match: dict[str, Any]
    required_constraints: list[str]
    renderer_binding: dict[str, str]
    data_quality_checks: list[str]
    fallback: Literal["table", "clarify", "refuse"]
    narration_fact_contract: str
    insight_fact_contract: str | None = None
    description: str | None = None
    planner_instructions: str | None = None
    narration_instructions: str | None = None
    result_rules: tuple[dict[str, str], ...] = ()


GUARD_ENTRY_ID = "unsupported_no_values"

_OPTIONAL_TEXT_FIELDS = ("description", "planner_instructions", "narration_instructions")


def parse_shape_registry(raw: Any, *, builtin: dict | None = None) -> list[ShapeRegistryEntry]:
    """Parse a registry document (built-in file or a project's saved copy).

    Raises ValueError with a message safe to show to a modeller.
    """
    validate_registry_document(raw, builtin)
    if not isinstance(raw, dict):
        raise ValueError("shape registry must be a JSON object")
    families = raw.get("families")
    if not isinstance(families, dict) or not families:
        raise ValueError("shape registry must contain grouped families")

    order = raw.get("family_order")
    if not isinstance(order, list) or not order or not all(isinstance(f, str) for f in order):
        raise ValueError("shape registry must declare family_order as a list of family names")
    if sorted(order) != sorted(families):
        raise ValueError(
            "family_order must list every family exactly once; "
            f"expected {sorted(families)}, got {sorted(order)}"
        )

    # F1 lets a modeller reorder presentation families. It must not let them
    # disable the platform's "we cannot represent this" behaviour: a family
    # placed ahead of `guards` with a permissive match rule would swallow
    # values-free, raw-record, and scatter results. Guards are therefore
    # always evaluated first, whatever position family_order gives them.
    # `_select_entry` is unchanged; this is the list it walks.
    if "guards" in order:
        order = ["guards", *[family for family in order if family != "guards"]]

    entries: list[ShapeRegistryEntry] = []
    seen_ids: set[str] = set()
    for family in order:
        items = families[family]
        if not isinstance(family, str) or not family:
            raise ValueError("shape registry family names must be non-empty strings")
        if not isinstance(items, list) or not items:
            raise ValueError(f"shape registry family {family!r} must contain entries")
        for item in items:
            entry = _parse_registry_entry(family, item)
            if entry.id in seen_ids:
                raise ValueError(f"duplicate shape id {entry.id!r}")
            seen_ids.add(entry.id)
            entries.append(entry)
    if GUARD_ENTRY_ID not in seen_ids:
        raise ValueError(
            f"shape registry must keep the guard entry {GUARD_ENTRY_ID!r}"
        )
    return entries


def load_shape_registry(path: str | Path | None = None) -> list[ShapeRegistryEntry]:
    registry_path = Path(path) if path is not None else _DEFAULT_REGISTRY_PATH
    raw = json.loads(registry_path.read_text(encoding="utf-8"))
    return parse_shape_registry(raw, builtin=None)


def load_default_registry_document() -> dict[str, Any]:
    """Return the built-in registry file as a plain dict (for the editor)."""
    return json.loads(_DEFAULT_REGISTRY_PATH.read_text(encoding="utf-8"))


def project_shape_document(cfg: Any) -> dict[str, Any] | None:
    """Read a project's ``query_shapes`` JSONB column as a registry document.

    The column holds either a JSON object or NULL. Anything else was never a
    document the editor could have saved, so it falls back to the built-in
    registry with a warning. A dict that fails validation still refuses the
    turn — that fail-closed contract is deliberate and stays intact.
    """
    raw = getattr(cfg, "query_shapes", None)
    if raw is None or isinstance(raw, dict):
        return raw
    logger.warning(
        "Project %s query_shapes is %s, not a JSON object; using built-in shapes",
        getattr(cfg, "project_id", None),
        type(raw).__name__,
    )
    return None


def effective_shape_registry(raw: dict[str, Any] | None) -> list[ShapeRegistryEntry]:
    """Project registry when saved, otherwise the built-in file."""
    if raw is None:
        return load_shape_registry()
    return parse_shape_registry(raw, builtin=load_default_registry_document())


def effective_question_patterns(raw: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Project question-pattern guidance when saved, otherwise the built-in set.

    A project registry saved before question patterns existed has no
    ``question_patterns`` section; it keeps working with the built-in patterns.
    """
    builtin = load_default_registry_document()
    if raw is not None:
        parse_shape_registry(raw, builtin=builtin)
    document = raw if raw is not None and "question_patterns" in raw else builtin
    return copy.deepcopy(document["question_patterns"]["entries"])


def stored_registry_problems(document: Any) -> list[str]:
    """Problems that make a stored project document unusable on this platform.

    NULL means "use the built-in file" and is never a problem. A dict is
    validated against the current shipped registry; any failure is returned
    as modeller-safe messages.
    """
    if document is None:
        return []
    try:
        parse_shape_registry(document, builtin=load_default_registry_document())
    except RegistryValidationError as exc:
        return list(exc.problems)
    except ValueError as exc:
        return [str(exc)]
    return []


def report_invalid_stored_registries(
    rows: list[tuple[Any, Any]],
) -> list[tuple[Any, list[str]]]:
    """Return ``(project_id, problems)`` for each stored document that fails.

    Used as the deploy-time / operator sweep: pass every
    ``(project_id, query_shapes)`` row for a tenant. NULL documents are
    skipped. The fail-closed turn refusal is unchanged; this only reports.
    """
    invalid: list[tuple[Any, list[str]]] = []
    for project_id, document in rows:
        problems = stored_registry_problems(document)
        if problems:
            invalid.append((project_id, problems))
    return invalid


def match_shape_contract(
    *,
    field_roles: list[FieldRole],
    call: Any,
    chart_type_selector: str | None,
    limits: ShapeLimits,
    registry: list[ShapeRegistryEntry] | None = None,
    shape_id: str | None = None,
) -> ShapeContract:
    entries = registry if registry is not None else load_shape_registry()
    counts = _role_counts(field_roles)
    if shape_id is not None:
        selected = next((entry for entry in entries if entry.id == shape_id), None)
        if selected is None:
            raise ValueError(f"unknown shape id {shape_id!r}")
    else:
        selected = _select_entry(entries, counts)
    binding = _bind_renderer(selected, field_roles)
    chart_preference = binding.pop("chart", None)
    table_required = (
        not chart_preference
        or (selected.fallback == "table" and selected.shape == AnalyticalShape.UNSUPPORTED)
    )
    notes = [f"registry_entry={selected.id}", f"registry_family={selected.family}"]

    requested_chart = (
        chart_type_selector
        if chart_type_selector not in {None, "auto", "llm"}
        else None
    )
    if requested_chart == "none":
        chart_preference = None
        table_required = True
        notes.append("chart_disabled")
    elif (
        requested_chart
        and chart_preference
        and not _chart_request_compatible(requested_chart, chart_preference)
    ):
        chart_preference = None
        table_required = True
        notes.append(f"chart_request_rejected={requested_chart}")

    return ShapeContract(
        shape=selected.shape,
        required_axes=_required_axes(selected.shape, counts),
        optional_axes=[],
        value_role=_value_role(field_roles),
        chart_preference=chart_preference,
        table_required=table_required,
        renderer_binding=binding,
        data_quality_checks=list(selected.data_quality_checks),
        narration_fact_contract=selected.narration_fact_contract,
        insight_fact_contract=selected.insight_fact_contract,
        max_chart_rows=limits.max_chart_rows,
        max_categories=limits.max_bar_categories,
        max_series=limits.max_line_series,
        notes=notes,
        shape_id=selected.id,
        narration_instructions=selected.narration_instructions,
        # An explicit chart request (or charts switched off) is the user's
        # decision; a result rule must not override it.
        result_rules=[] if requested_chart else [dict(rule) for rule in selected.result_rules],
    )


def contract_for_presentation(
    entry: ShapeRegistryEntry,
    field_roles: list[FieldRole],
    presentation: str,
    limits: ShapeLimits,
) -> ShapeContract:
    """Contract for a chosen presentation of an already-eligible entry."""
    from src.planning.result_rules import TABLE, binding_for_rule

    counts = _role_counts(field_roles)
    binding = _bind_renderer(entry, field_roles)
    binding.pop("chart", None)
    checks = list(entry.data_quality_checks)
    columns = [role.name for role in field_roles]
    table_required = presentation in {TABLE, "none", None}
    chart = None if table_required else presentation
    if chart == "pie":
        binding = binding_for_rule("pie", field_roles, columns)
        if "pie_suitable" not in checks:
            checks.append("pie_suitable")
    elif chart == "kpi":
        binding = {**binding, **binding_for_rule("kpi", field_roles, columns)}
    notes = [f"registry_entry={entry.id}", f"registry_family={entry.family}"]
    return ShapeContract(
        shape=entry.shape,
        required_axes=_required_axes(entry.shape, counts),
        optional_axes=[],
        value_role=_value_role(field_roles),
        chart_preference=chart,
        table_required=table_required,
        renderer_binding=binding,
        data_quality_checks=checks,
        narration_fact_contract=entry.narration_fact_contract,
        insight_fact_contract=entry.insight_fact_contract,
        max_chart_rows=limits.max_chart_rows,
        max_categories=limits.max_bar_categories,
        max_series=limits.max_line_series,
        notes=notes,
        shape_id=entry.id,
        narration_instructions=entry.narration_instructions,
        result_rules=[dict(rule) for rule in entry.result_rules],
    )


def _parse_registry_entry(family: str, raw: Any) -> ShapeRegistryEntry:
    if not isinstance(raw, dict):
        raise ValueError(f"shape registry entry in {family!r} must be an object")
    required = {
        "id",
        "shape",
        "match",
        "required_constraints",
        "renderer_binding",
        "data_quality_checks",
        "fallback",
        "narration_fact_contract",
    }
    missing = sorted(required - set(raw))
    if missing:
        raise ValueError(f"shape registry entry missing keys: {', '.join(missing)}")
    try:
        shape = AnalyticalShape(raw["shape"])
    except ValueError as exc:
        raise ValueError(f"invalid registry shape {raw.get('shape')!r}") from exc
    fallback = raw["fallback"]
    if fallback not in {"table", "clarify", "refuse"}:
        raise ValueError(f"invalid fallback {fallback!r}")
    for key in ("match", "renderer_binding"):
        if not isinstance(raw[key], dict):
            raise ValueError(f"shape registry {raw.get('id')} {key} must be an object")
    for key in ("required_constraints", "data_quality_checks"):
        if not isinstance(raw[key], list) or not all(isinstance(v, str) for v in raw[key]):
            raise ValueError(f"shape registry {raw.get('id')} {key} must be list[str]")
    if not isinstance(raw["narration_fact_contract"], str) or not raw["narration_fact_contract"]:
        raise ValueError(f"shape registry {raw.get('id')} requires narration_fact_contract")
    optional_text: dict[str, str | None] = {}
    for key in _OPTIONAL_TEXT_FIELDS:
        value = raw.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"shape registry {raw.get('id')} {key} must be a string")
        optional_text[key] = value.strip() if isinstance(value, str) and value.strip() else None
    return ShapeRegistryEntry(
        id=str(raw["id"]),
        family=family,
        shape=shape,
        match=dict(raw["match"]),
        required_constraints=list(raw["required_constraints"]),
        renderer_binding={str(k): str(v) for k, v in raw["renderer_binding"].items()},
        data_quality_checks=list(raw["data_quality_checks"]),
        fallback=fallback,
        narration_fact_contract=raw["narration_fact_contract"],
        insight_fact_contract=raw.get("insight_fact_contract"),
        description=optional_text["description"],
        planner_instructions=optional_text["planner_instructions"],
        narration_instructions=optional_text["narration_instructions"],
        result_rules=tuple(dict(rule) for rule in raw.get("result_rules") or ()),
    )


def _chart_request_compatible(requested_chart: str, contract_chart: str) -> bool:
    if requested_chart == contract_chart:
        return True
    compatible: dict[str, set[str]] = {
        "line": {"line", "multi_line", "multi_line_wide"},
        "bar": {"bar", "h_bar", "grouped_bar", "stacked_bar"},
        "h_bar": {"h_bar"},
        "grouped_bar": {"grouped_bar"},
        "stacked_bar": {"stacked_bar"},
        "kpi": {"kpi"},
        "pie": {"pie"},
    }
    return contract_chart in compatible.get(requested_chart, {requested_chart})


def _role_counts(field_roles: list[FieldRole]) -> dict[str, int]:
    counts = {
        "axes": 0,
        "temporal": 0,
        "categories": 0,
        "values": 0,
    }
    for role in field_roles:
        if isinstance(role.role, AxisRole):
            counts["axes"] += 1
            if role.role == AxisRole.TEMPORAL:
                counts["temporal"] += 1
            elif role.role in {AxisRole.CATEGORY, AxisRole.SERIES, AxisRole.ORDINAL}:
                counts["categories"] += 1
        elif _counts_as_value(role):
            counts["values"] += 1
    return counts


def _counts_as_value(role: FieldRole) -> bool:
    return (
        isinstance(role.role, ValueRole)
        and role.role != ValueRole.NONE
        and SUPPORTING_VALUE not in role.notes
    )


def list_eligible_shapes(
    field_roles: list[FieldRole],
    registry: list[ShapeRegistryEntry] | None = None,
) -> list[ShapeRegistryEntry]:
    """Runtime shapes whose count conditions match, in family order."""
    entries = registry if registry is not None else load_shape_registry()
    counts = _role_counts(field_roles)
    return _matching_entries(entries, counts, include_guards=False)


def _matching_entries(
    entries: list[ShapeRegistryEntry],
    counts: dict[str, int],
    *,
    include_guards: bool = False,
) -> list[ShapeRegistryEntry]:
    # Catalogue rows are coverage-only. Guards are platform-owned: included
    # only for the legacy `_select_entry` fallback path (forced first in
    # family_order). Narrator candidates never see them (Bug-10125).
    skip = {CATALOGUE_FAMILY} if include_guards else {CATALOGUE_FAMILY, "guards"}
    return [
        entry
        for entry in entries
        if entry.family not in skip and _entry_matches(entry, counts)
    ]


def _select_entry(
    entries: list[ShapeRegistryEntry],
    counts: dict[str, int],
) -> ShapeRegistryEntry:
    matches = _matching_entries(entries, counts, include_guards=True)
    if matches:
        return matches[0]
    fallback = next((entry for entry in entries if entry.id == GUARD_ENTRY_ID), None)
    if fallback is None:
        raise ValueError("shape registry has no unsupported fallback entry")
    return fallback


def _entry_matches(
    entry: ShapeRegistryEntry,
    counts: dict[str, int],
) -> bool:
    match = entry.match
    # Empty match is not a wildcard "match everything" and not a sentinel for
    # "never select". Planner-only / detail guidance entries must use an
    # explicit non-runtime family or a concrete count rule (Bug-10120).
    if not match:
        return False
    for key in ("axes", "temporal", "categories", "values"):
        if key in match and counts[key] != match[key]:
            return False
        if key != "axes" and key not in match and not _has_range_constraint(match, key):
            if counts[key] != 0 and not _unspecified_counts_are_wildcards(match):
                return False
    if "min_values" in match and counts["values"] < match["min_values"]:
        return False
    if "max_values" in match and counts["values"] > match["max_values"]:
        return False
    if "min_categories" in match and counts["categories"] < match["min_categories"]:
        return False
    if "max_categories" in match and counts["categories"] > match["max_categories"]:
        return False
    return True


def _has_range_constraint(match: dict[str, Any], key: str) -> bool:
    singular = key[:-1] if key.endswith("s") else key
    return f"min_{key}" in match or f"max_{key}" in match or f"min_{singular}" in match or f"max_{singular}" in match


def _unspecified_counts_are_wildcards(match: dict[str, Any]) -> bool:
    return set(match).issubset({"min_values", "max_values"})


def _bind_renderer(entry: ShapeRegistryEntry, roles: list[FieldRole]) -> dict[str, str]:
    binding = dict(entry.renderer_binding)
    if not binding:
        return binding
    temporal = _first_role_name(roles, AxisRole.TEMPORAL)
    category_names = [
        role.name
        for role in roles
        if role.role in {AxisRole.CATEGORY, AxisRole.SERIES, AxisRole.ORDINAL}
    ]
    category = category_names[0] if category_names else None
    values = [role.name for role in roles if _counts_as_value(role)]
    replacements = {
        "temporal": temporal,
        "category": category,
        "primary_category": category_names[0] if category_names else None,
        "secondary_category": category_names[1] if len(category_names) > 1 else None,
        "bucket": category,
        "value": values[0] if values else None,
        "values": ",".join(values) if values else None,
    }
    out: dict[str, str] = {}
    for key, value in binding.items():
        replacement = replacements.get(value, value)
        if replacement:
            out[key] = replacement
    return out


def _first_role_name(roles: list[FieldRole], role: AxisRole) -> str | None:
    for item in roles:
        if item.role == role:
            return item.name
    return None


def _required_axes(shape: AnalyticalShape, counts: dict[str, int]) -> list[AxisRole]:
    axes: list[AxisRole] = []
    if counts["temporal"]:
        axes.append(AxisRole.TEMPORAL)
    if shape == AnalyticalShape.MULTI_SERIES_TIME:
        axes.append(AxisRole.SERIES)
    elif counts["categories"]:
        axes.extend([AxisRole.CATEGORY] * counts["categories"])
    return axes


def _value_role(roles: list[FieldRole]) -> ValueRole:
    values = [role.role for role in roles if _counts_as_value(role)]
    if not values:
        return ValueRole.NONE
    if ValueRole.COMPOUND_METRIC in values:
        return ValueRole.COMPOUND_METRIC
    if ValueRole.TIME_VARIANT_MEASURE in values:
        return ValueRole.TIME_VARIANT_MEASURE
    if len(values) > 1:
        return ValueRole.MULTIPLE_METRICS
    return ValueRole.SINGLE_METRIC
