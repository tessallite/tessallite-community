"""KPI member functions in an Execute statement (Bug-3657).

Excel's CUBEKPIMEMBER writes ``KPIValue("name")`` and its siblings; the
statement translator resolves each to the KPI's published value, goal,
status or trend.
"""
from __future__ import annotations

from typing import Any
from uuid import UUID

from shared.semantic.kpi_catalogue import KPINativeMetadata, native_kpi_metadata

from src.dax.member_uname import escape_mdx_bracket as _escape_mdx_bracket
from src.dax.ts_mdx_parser import (
    MdxNode, decode_mdx_string, encode_for_reference, expression_references, statement_expression_nodes,
    statement_references,
)

# Excel shows a KPI's goal and status as "<caption> Goal" and "<caption> Status".
# An ordinary measure with such a name gets an address bound to its ID.
LEGACY_MEASURE_PREFIX = "__tessallite_measure__"
KPI_SUPPORT_PREFIX = "__tessallite_kpi__"


def is_kpi_support_name(name: str) -> bool:
    return name.strip().casefold().startswith(KPI_SUPPORT_PREFIX)


def is_ordinary_measure_address(name: str) -> bool:
    return name.strip().casefold().startswith(LEGACY_MEASURE_PREFIX)


def is_reserved_measure_name(name: str) -> bool:
    return is_kpi_support_name(name) or is_ordinary_measure_address(name)


def is_legacy_kpi_name(name: str) -> bool:
    return name.strip().casefold().endswith((" goal", " status"))


def ordinary_measure_catalogue(
    measures: list[dict[str, Any]],
    namespace_measures: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Project bindable measures into the cube's executable XMLA namespace."""
    occupied = {m["name"].strip().casefold() for m in namespace_measures if m.get("name")}
    catalogue = []
    for measure in measures:
        name = measure.get("name") or ""
        if not name:
            continue
        if is_legacy_kpi_name(name) or is_reserved_measure_name(name):
            if not measure.get("id"):
                continue
            stem = f"{LEGACY_MEASURE_PREFIX}{measure['id']}"
            address = f"{stem}:{name}"
            suffix = 0
            while address.strip().casefold() in occupied:
                suffix += 1
                address = f"{stem}_{suffix}:{name}"
            measure = {**measure, "xmla_measure_address": address}
        catalogue.append(measure)
    return catalogue


def measure_address(measure: dict[str, Any]) -> str:
    return measure.get("xmla_measure_address") or measure.get("name", "")


def ordinary_measure_addresses(measures: list[dict[str, Any]]) -> dict[str, str]:
    return {m["name"]: m["xmla_measure_address"] for m in measures if m.get("xmla_measure_address")}


def rewrite_ordinary_measure_addresses(
    mdx: str, names: dict[str, str], *, to_wire: bool = False,
    stored_expression: bool = False,
) -> str:
    """Translate MDX measures between model names and their XMLA addresses."""
    edits = set()
    references = (
        expression_references(mdx, include_single_quoted_bodies=False)
        if stored_expression else statement_references(mdx)
    )
    for ref in references:
        segments = ref.node.segments
        if ref.declared or len(segments) < 2 or segments[0].text.casefold() != "measures":
            continue
        segment = segments[1]
        bare = segment.kind == "ident" and to_wire and not ref.applied
        if segment.kind != "name" and not bare:
            continue
        replacement = names.get(segment.text.lower())
        if (
            stored_expression and not replacement
            and (is_legacy_kpi_name(segment.text) or is_reserved_measure_name(segment.text))
        ):
            raise ValueError(f"The named set's source measure '{segment.text}' is unavailable.")
        if replacement:
            start = segment.start + 1
            if bare:
                edits.add((
                    segment.start, segment.end,
                    encode_for_reference(f"[{_escape_mdx_bracket(replacement)}]", ref),
                ))
            elif to_wire:
                prefix = replacement.partition(":")[0] + ":"
                edits.add((start, start, encode_for_reference(prefix, ref)))
            else:
                prefix_length = segment.text.index(":") + 1
                edits.add((start, start + prefix_length, ""))
    for start, end, replacement in sorted(edits, reverse=True):
        mdx = mdx[:start] + replacement + mdx[end:]
    return mdx


def measure_member_reference(name: str) -> str:
    return f"[Measures].[{_escape_mdx_bracket(name)}]"


def kpi_native(kpi: dict[str, Any]) -> KPINativeMetadata:
    metadata = kpi.get("native_metadata")
    return KPINativeMetadata.model_validate(metadata) if metadata is not None else native_kpi_metadata(kpi)


def kpi_has_measure_scope(kpi: dict[str, Any]) -> bool:
    return kpi_native(kpi).value_governed


class GovernedKPIEvaluationError(RuntimeError):
    """The evaluator returned a public refusal for a published KPI."""


def require_kpi_evaluation(result: dict[str, Any], kpi_name: str) -> None:
    """Turn model-service failure outcomes into an XMLA server fault.

    The fault carries the model service's refusal reason, as the router's KPI
    table does: a calendar refusal must reach the client with its message
    (constitution 1.30). The owner builds that reason from public diagnostics.
    """
    label = result.get("status_label") or ""
    if (
        result.get("evaluation_failed") is True
        or result.get("evaluation_path") == "refused" or result.get("composite_status") == "error"
        or (result.get("status") is None and (
            label in ("Target query failed", "No expression configured")
            or label.startswith((
                "Evaluation failed", "Composite evaluation failed", "Time-intelligence evaluation failed",
                "Source query failed:", "Model is not deployed",
            ))
        ))
    ):
        reason = result.get("evaluation_failure_reason") or label
        if reason:
            raise GovernedKPIEvaluationError(f"Governed evaluation failed for KPI '{kpi_name}': {reason}")
        raise GovernedKPIEvaluationError(
            f"Governed evaluation failed for KPI '{kpi_name}'. Check its definition and source.",
        )


# The four MDX KPI member functions Excel emits via CUBEKPIMEMBER.
KPI_MEMBER_FUNCTIONS = ("KPIValue", "KPIGoal", "KPIStatus", "KPITrend")
_KPI_FUNCTION_NAMES = {name.casefold(): name for name in KPI_MEMBER_FUNCTIONS}


def kpi_member_call(node: MdxNode | None) -> tuple[str, str] | None:
    """Read the property function and published KPI name from a parsed call."""
    if node is None or node.kind != "call":
        return None
    fn = _KPI_FUNCTION_NAMES.get(node.name.casefold())
    if fn is None:
        return None
    args = node.args()
    if len(args) != 1 or len(args[0]) != 1 or args[0][0].kind != "string":
        raise ValueError(f"{fn} needs one quoted KPI name.")
    return fn, decode_mdx_string(args[0][0].text)


def kpi_function_column(function: str, name: str) -> str:
    return f"{name} ({function[3:]})"


def find_kpi_member_functions(statement: str) -> list[tuple[str, str, str]]:
    """Find KPI member function calls in an MDX statement.

    Returns a list of ``(matched_text, function_name, published_kpi_name)`` tuples,
    one per call, preserving source order. Function names are normalised to the
    canonical casing in :data:`KPI_MEMBER_FUNCTIONS`. Empty when none are
    present, so the caller can skip KPI resolution entirely on the hot path.
    """
    return [
        (statement[start:end], function, name)
        for start, end, function, name in kpi_member_function_spans(statement)
    ]


def kpi_member_function_spans(statement: str) -> list[tuple[int, int, str, str]]:
    folded = statement.casefold()
    if not any(name in folded for name in _KPI_FUNCTION_NAMES):
        return []
    calls = {}
    for expression in statement_expression_nodes(statement) or ():
        for node in expression.walk():
            if call := kpi_member_call(node):
                calls[node.start] = (node.start, node.end, *call)
    return [calls[start] for start in sorted(calls)]


def resolve_kpi_member(kpis: list[dict[str, Any]], name: str) -> dict[str, Any]:
    """Resolve the exact KPI_NAME published for this cube and persona."""
    matches = [kpi for kpi in kpis if name and kpi.get("name") == name]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValueError(f"Published KPI name '{name}' is ambiguous in this model.")
    raise ValueError(f"KPI '{name}' is not a deployed KPI in this model.")


def kpi_goal_needs_support_measure(
    kpi: dict[str, Any], goal: str, measure_map: dict[str, dict[str, Any]],
) -> bool:
    native = kpi_native(kpi)
    if native.goal_governed:
        return True
    if not goal:
        return False
    if native.value_governed or not goal.startswith("[Measures]."):
        return True
    if native.goal_measure_id and native.goal_measure_name:
        target = measure_map.get(str(native.goal_measure_id), {})
        return native.goal_measure_name != target.get("name")
    return False


def _catalogue_measure(
    measure_map: dict[str, dict[str, Any]], measure_id: UUID | str | None, name: str | None,
) -> dict[str, Any] | None:
    if measure_id:
        return measure_map.get(str(measure_id))
    if name:
        return next((measure for measure in measure_map.values() if measure.get("name") == name), None)
    return None


def resolve_kpi_property_expr(
    kpi: dict[str, Any],
    prop: str,
    measures_meta: list[dict[str, Any]],
) -> str | None:
    """Resolve a logical KPI property to an executable MDX reference or scalar."""
    if prop == "KPIStatus":
        native = kpi_native(kpi)
        return str(native.status_value) if native.status_kind == "literal" else None
    measure_map = {
        str(measure.get("id") or measure["name"]): measure
        for measure in measures_meta if measure.get("name")
    }
    if prop == "KPIGoal":
        return resolve_kpi_goal_mdx(kpi, measure_map) or None
    if prop != "KPIValue":
        raise ValueError(f"Unknown KPI member property: {prop}")

    native = kpi_native(kpi)
    value = _catalogue_measure(measure_map, native.value_measure_id, native.value_measure_name)
    if not value or not value.get("name"):
        raise ValueError(f"KPI '{kpi.get('name', '')}' has no resolvable value measure.")
    return measure_member_reference(measure_address(value))


def kpi_property_data_type(kpi: dict[str, Any], prop: str) -> str:
    native = kpi_native(kpi)
    if prop == "value":
        return native.value_data_type
    if prop == "goal":
        return native.goal_data_type
    return "bigint"


def kpi_property_value(result: dict[str, Any], prop: str) -> Any:
    """Read the governed evaluation's property with its exact numeric payload."""
    if prop == "value":
        exact = result.get("value_str")
        return exact if exact is not None else result.get("value")
    if prop == "goal":
        target = result.get("target")
        return target if target is not None else result.get("goal")
    verdict = result.get(prop)
    return int(verdict) if verdict is not None else None


def resolve_kpi_goal_mdx(
    kpi: dict[str, Any],
    measure_map: dict[str, dict[str, Any]],
) -> str:
    """Resolve a logical measure target or a static value."""
    target_value = kpi.get("target_value")
    if kpi.get("target_type") == "static" and target_value is not None:
        return str(target_value)
    native = kpi_native(kpi)
    measure = _catalogue_measure(measure_map, native.goal_measure_id, native.goal_measure_name)
    return measure_member_reference(measure_address(measure)) if measure and measure.get("name") else ""
