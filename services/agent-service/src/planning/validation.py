"""Project/model plan scope and model-first repairs.

Discovery metadata grounds planning; the query router owns field binding.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID

from shared.semantic.grain_resolver import bound_ident

from src.planning.model_first import (
    prefer_model_dimensions,
    prefer_model_filters,
)
from src.planning.plan_edits import (
    rename_sort_dimension,
    replace_dimension_ref,
    replace_dimension_ref_with_many,
)
from src.planning.measure_metadata import MeasureRoleMetadata
from src.tools.expressions import (
    Arith,
    Case,
    Comparison,
    FieldRef,
    FuncCall,
    Literal as ExprLiteral,
)
from src.tools.spec import (
    EvaluateKpiToolCall,
    PreviewNamedSetToolCall,
    QueryToolCall,
    ToolCall,
)
from src.prompt.content import prompt_text
from src.prompt.field_grouping import field_grouping_lines

_FEEDBACK = json.loads(prompt_text("validation_feedback.json"))


@dataclass(frozen=True)
class PlanValidationIssue:
    path: str
    reason: str
    field_name: str | None = None
    model_id: str | None = None
    repairable: bool = False

    def as_trace(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "reason": self.reason,
            "field_name": self.field_name,
            "model_id": self.model_id,
            "repairable": self.repairable,
        }


@dataclass(frozen=True)
class ModelFieldIndex:
    model_id: str
    measures: frozenset[str]
    dimensions: frozenset[str]
    filterable_where: frozenset[str]
    sortable: frozenset[str]
    measure_metadata: dict[str, MeasureRoleMetadata] = field(default_factory=dict)

    def available_summary(self) -> str:
        return (
            f"model_id={self.model_id}\n"
            f"measures={', '.join(sorted(self.measures)) or '(none)'}\n"
            f"dimensions={', '.join(sorted(self.dimensions)) or '(none)'}\n"
            f"filterable_where={', '.join(sorted(self.filterable_where)) or '(none)'}\n"
            f"sortable={', '.join(sorted(self.sortable)) or '(none)'}"
        )


def build_model_field_indexes(bundle: Any) -> dict[str, ModelFieldIndex]:
    profiles = list(getattr(bundle, "model_profiles", []) or [])
    indexes: dict[str, ModelFieldIndex] = {}
    for profile in profiles:
        model_id = str(getattr(profile, "id"))
        measures = frozenset(getattr(profile, "measure_names", []) or [])
        dimensions = frozenset(getattr(profile, "dimension_names", []) or [])
        indexes[model_id] = ModelFieldIndex(
            model_id=model_id,
            measures=measures,
            dimensions=dimensions,
            filterable_where=frozenset(getattr(profile, "filterable_where_names", []) or []),
            sortable=frozenset(getattr(profile, "sortable_names", []) or []),
            measure_metadata=dict(getattr(profile, "measure_metadata", {}) or {}),
        )
    return indexes


def _model_index_for(
    model_id: str,
    indexes: dict[str, ModelFieldIndex],
    allowed_model_ids: set[UUID],
    path: str,
) -> tuple[ModelFieldIndex | None, list[PlanValidationIssue]]:
    issues: list[PlanValidationIssue] = []
    try:
        model_uuid = UUID(model_id)
    except (TypeError, ValueError):
        return None, [PlanValidationIssue(
            path=f"{path}.model_id",
            reason="invalid_model_id",
            model_id=model_id,
            repairable=True,
        )]
    if model_uuid not in allowed_model_ids:
        issues.append(PlanValidationIssue(
            path=f"{path}.model_id",
            reason="model_not_allow_listed",
            model_id=model_id,
            repairable=False,
        ))
    index = indexes.get(str(model_uuid))
    if index is None:
        issues.append(PlanValidationIssue(
            path=f"{path}.model_id",
            reason="model_profile_not_available",
            model_id=model_id,
            repairable=True,
        ))
    return index, issues


def _validate_query_like(
    *,
    call: QueryToolCall,
    indexes: dict[str, ModelFieldIndex],
    allowed_model_ids: set[UUID],
    path: str,
    result_labels: set[str] | None = None,
) -> list[PlanValidationIssue]:
    """Check model scope; field and output-alias binding belongs to the router."""
    _idx, issues = _model_index_for(call.model_id, indexes, allowed_model_ids, path)
    return issues


def validate_tool_call_against_bundle(
    call: ToolCall,
    bundle: Any,
    user_message: str | None = None,
) -> list[PlanValidationIssue]:
    """Validate project/model scope before calling the tool's owner.

    Bug-10393: a discovery list omits curation-hidden fields as well as
    unavailable ones. It cannot decide whether an explicit reference binds.
    The parser checks plan structure; the owner checks fields under the caller's
    persona, CLS and RLS. Do not reconstruct that decision from profile names.
    """
    if not isinstance(getattr(bundle, "model_profiles", None), list):
        return []
    indexes = build_model_field_indexes(bundle)
    allowed = set(getattr(bundle, "allow_list_model_ids", []) or [])
    if isinstance(call, QueryToolCall):
        return _validate_query_like(
            call=call, indexes=indexes, allowed_model_ids=allowed, path="query",
        )
    # Bug-7347 -- validate allow-list at the pre-execution gate for
    # EvaluateKpi and PreviewNamedSet.
    if isinstance(call, (EvaluateKpiToolCall, PreviewNamedSetToolCall)):
        tool_name = (
            "evaluate_kpi" if isinstance(call, EvaluateKpiToolCall)
            else "preview_named_set"
        )
        issues_kpi: list[PlanValidationIssue] = []
        _idx, idx_issues = _model_index_for(
            call.model_id, indexes, allowed, tool_name,
        )
        issues_kpi.extend(idx_issues)
        return issues_kpi
    return []


def validation_trace(issues: list[PlanValidationIssue]) -> dict[str, Any]:
    return {
        "status": "invalid" if issues else "valid",
        "issues": [issue.as_trace() for issue in issues],
    }


def validation_feedback_for_correction(
    issues: list[PlanValidationIssue],
    bundle: Any,
) -> str:
    issue_lines = [
        f"- {i.path}: {i.reason}"
        + (f" field={i.field_name!r}" if i.field_name else "")
        + (f" model_id={i.model_id}" if i.model_id else "")
        for i in issues
    ]
    indexes = build_model_field_indexes(bundle)
    allowed = {str(mid) for mid in bundle.allow_list_model_ids}
    index_lines = [idx.available_summary() for mid, idx in indexes.items() if mid in allowed]
    shape_guidance = ""
    if any(i.reason == "cyclical_temporal_part_not_stable_trend_key" for i in issues):
        shape_guidance = _FEEDBACK["shape"]
    return _FEEDBACK["validation"].format(
        issues="\n".join(issue_lines), fields="\n\n".join(index_lines), shape=shape_guidance,
    )


def router_refusal_feedback_for_correction(public_message: str, bundle: Any) -> str:
    """What the planner is told when the query router declined its plan.

    The reason is the router's own, unchanged: the router decides which
    fields combine and what a model can answer; nothing is judged here.
    """
    indexes = build_model_field_indexes(bundle)
    index_lines = [idx.available_summary() for idx in indexes.values()]
    # The same names and mappings the planner was given for its first plan.
    for profile in getattr(bundle, "model_profiles", None) or []:
        grouping_lines = field_grouping_lines(
            getattr(profile, "field_grouping", None), getattr(profile, "measure_names", None) or [],
        )
        if grouping_lines:
            index_lines.append("\n".join(grouping_lines))
    return _FEEDBACK["router"].format(reason=public_message, fields="\n\n".join(index_lines))


def drops_a_named_identifier(user_message: str, declined: dict, corrected: dict) -> bool:
    """Whether a corrected plan leaves out an identifier the user wrote.

    Only field-like identifiers (``customer_id``) count: a plain word such as
    "amount" may still be mapped to another field. Whether a field exists or
    is allowed is not judged here; that stays with the query router.
    """
    def words(plan: dict) -> set[str]:
        # What is queried, not the planner's notes about the question.
        body = {
            key: value for key, value in plan["query"].items()
            if key not in ("ambiguity", "currency_warnings", "period", "question_pattern")
        }
        return set(re.findall(r"\w+", json.dumps(body, ensure_ascii=False, default=str).casefold()))

    named = {word for word in re.findall(r"\w+", user_message.casefold()) if "_" in word.strip("_")}
    return bool((named & words(declined)) - words(corrected))


def invalid_plan_message(issues: list[PlanValidationIssue]) -> str:
    first = issues[0] if issues else None
    if first and first.field_name:
        return (
            f"The field '{first.field_name}' is not available in the selected "
            "model for this question. Please rephrase using the fields "
            "available to you."
        )
    return (
        "The selected model or fields are not available for this question. "
        "Please rephrase using the models and fields available to you."
    )


_replace_dimension_ref = replace_dimension_ref
_replace_dimension_ref_with_many = replace_dimension_ref_with_many
_rename_sort_dimension = rename_sort_dimension



_EXCLUSIVE_FILTER_OPS = frozenset({"neq", "notin", "not_in"})


def _iter_conditional_member_aggregates(node: object, raw: dict):
    """Yield member aggregates with their original raw expression subtrees."""
    if isinstance(node, FuncCall):
        if (
            node.fn in {"sum", "avg", "min", "max"}
            and len(node.args) == 1
            and isinstance(node.args[0], Case)
            and len(node.args[0].arms) == 1
            and isinstance(node.args[0].arms[0].then, FieldRef)
        ):
            arm = node.args[0].arms[0]
            pred = arm.when
            if isinstance(pred, Comparison) and pred.op in {"eq", "in"}:
                dim = pred.left.name if isinstance(pred.left, FieldRef) else None
                lit = None
                if pred.op == "eq" and isinstance(pred.right, ExprLiteral):
                    lit = pred.right.value
                elif (
                    pred.op == "in" and isinstance(pred.right, tuple) and pred.right
                    and all(isinstance(member, ExprLiteral) for member in pred.right)
                ):
                    lit = tuple(member.value for member in pred.right)
                if dim is not None and lit is not None:
                    yield lit, arm.then.name, node, raw
        for arg, arg_raw in zip(node.args, raw.get("args") or [], strict=True):
            yield from _iter_conditional_member_aggregates(arg, arg_raw)
    elif isinstance(node, Arith):
        yield from _iter_conditional_member_aggregates(node.left, raw["left"])
        yield from _iter_conditional_member_aggregates(node.right, raw["right"])
    elif isinstance(node, Case):
        for arm, arm_raw in zip(node.arms, raw["case"], strict=True):
            yield from _iter_conditional_member_aggregates(arm.then, arm_raw["then"])
        if node.else_ is not None:
            yield from _iter_conditional_member_aggregates(node.else_, raw["else"])


def ensure_member_amount_projections(call: QueryToolCall) -> bool:
    """Expose compared member baselines without changing their expressions.

    Preserve the aggregate, predicate, ELSE and window exactly, both for
    execution and saved-plan replay. Only a complete baseline projection
    covers that expression; a wrapper or another measure does not.
    """
    covered = {proj.node for proj in call.projection_refs or []}
    needed = {}
    for proj in call.projection_refs or []:
        for lit, measure, node, raw in _iter_conditional_member_aggregates(
            proj.node, proj.raw["expr"],
        ):
            if node not in covered:
                needed.setdefault(node, (lit, measure, raw, proj))
    if not needed:
        return False

    new_refs = list(call.projection_refs)
    taken = {p.alias for p in new_refs} | set(call.dimensions) | set(call.measures)
    for node, (lit, measure, raw, source) in needed.items():
        if isinstance(lit, tuple):
            alias_base = bound_ident("_".join(str(member).lower() for member in lit) + f"_{measure}")
        else:
            alias_base = f"{str(lit).lower()}_{measure}"
        alias = alias_base
        n = 2
        while alias in taken:
            candidate = f"{alias_base}_{n}"
            alias = bound_ident(candidate) if isinstance(lit, tuple) else candidate
            n += 1
        new_refs.insert(0, replace(
            source, alias=alias, node=node, raw={"expr": raw, "alias": alias},
        ))
        taken.add(alias)
    call.projection_refs = new_refs
    return True


def _ratio_to_total_measure(node: object) -> str | None:
    """Measure field inside ratio_to_total(sum(field)) of all groups, if any."""
    if isinstance(node, FuncCall):
        if node.fn == "ratio_to_total" and node.over is None and len(node.args) == 1:
            arg = node.args[0]
            if isinstance(arg, FuncCall) and arg.fn == "sum" and len(arg.args) == 1:
                inner = arg.args[0]
                if isinstance(inner, FieldRef):
                    return inner.name
        for arg in node.args:
            found = _ratio_to_total_measure(arg)
            if found:
                return found
    if isinstance(node, Arith):
        return _ratio_to_total_measure(node.left) or _ratio_to_total_measure(node.right)
    if isinstance(node, Case):
        for arm in node.arms:
            found = _ratio_to_total_measure(arm.then)
            if found:
                return found
        if node.else_ is not None:
            return _ratio_to_total_measure(node.else_)
    return None


def _total_sum_expr(measure: str) -> dict:
    return {"fn": "sum", "args": [{"field": measure}]}


def fix_windowed_total_over_groups(
    call: QueryToolCall, bundle: Any | None = None,
) -> bool:
    """Bug-10827: windowed totals beside GROUP BY need nested aggregates.

    Planners often emit ``sum(field) OVER ()`` for an overall total next to a
    regional breakdown. With GROUP BY that selects a bare measure inside the
    window and the router rejects it ("neither grouped nor aggregated"). The
    governed form is ``sum(sum(field)) OVER ()`` (same pattern as
    ratio_to_total's denominator). Rewrite matching projection nodes in place.
    MIN and MAX compose the same way; averages require explicit planner weights.
    A selected grouping field is already valid and must remain unchanged. Only
    declared, ungrouped measures may be nested; ambiguous plans reach the router
    unchanged for its refusal and the existing planner correction path.
    For an explicitly excluded grouped population, also expose the same
    ratio_to_total(sum(field)) denominator when the planner omitted it
    (Bug-10953). No question interpretation or result arithmetic is involved.
    """
    from src.tools.expressions import normalize_projection

    if not call.dimensions or not call.projection_refs:
        return False
    index = build_model_field_indexes(bundle).get(call.model_id)
    measure_fields = index.measures - index.dimensions if index is not None else set()
    grouped_fields = {ref.node for ref in call.dimension_refs or []}
    changed = False
    new_refs = []
    taken = {p.alias for p in call.projection_refs}
    for proj in call.projection_refs:
        node = proj.node
        if not (
            isinstance(node, FuncCall)
            and node.fn in {"sum", "min", "max"}
            and node.over is not None
            and len(node.args) == 1
            and isinstance(node.args[0], FieldRef)
            and node.args[0] not in grouped_fields
            and node.args[0].name in measure_fields
        ):
            new_refs.append(proj)
            continue
        # Change only the aggregate argument. Window expressions and their
        # raw representation already belong to the expression framework.
        raw_expr = proj.raw["expr"]
        inner_raw = {key: value for key, value in raw_expr.items() if key != "over"}
        new_refs.append(replace(
            proj,
            node=replace(node, args=(replace(node, over=None),)),
            raw={**proj.raw, "expr": {**raw_expr, "args": [inner_raw]}},
        ))
        changed = True
    # The excluded population is structural query intent, not customer wording.
    # Preserve it exactly; the governed window computes the remaining total.
    if (getattr(call, "outer", None) is None and any(
            isinstance(f, dict) and f.get("name") in call.dimensions
            and f.get("op") in _EXCLUSIVE_FILTER_OPS for f in call.where or [])):
        taken |= set(call.measures or []) | {r.alias for r in call.dimension_refs or []}
        for proj in call.projection_refs:
            measure = _ratio_to_total_measure(proj.node)
            if not measure:
                continue
            total = normalize_projection({"expr": {
                "fn": "sum", "args": [_total_sum_expr(measure)], "over": {},
            }, "alias": f"total_{measure}"}, taken=taken)
            if not any(p.node == total.node for p in new_refs):
                new_refs.append(total)
                changed = True
    if changed:
        call.projection_refs = new_refs
    return changed


def apply_pre_validation_repairs(
    call: ToolCall,
    bundle: Any | None = None,
) -> bool:
    """Replace planner field aliases with in-scope model dimensions.

    Identity comes from stored definitions through the shared canonicaliser.
    Follow-up grain and filter carry-over is the planner's job.
    """
    if not isinstance(call, QueryToolCall):
        return False
    # Population clauses and requested outputs belong to the planner. Repairs
    # preserve that intent while operating on the original typed expressions.
    repaired = fix_windowed_total_over_groups(call, bundle)
    repaired = ensure_member_amount_projections(call) or repaired
    if getattr(call, "outer", None) is not None or getattr(call, "result_filter", None):
        # QT-B derived levels reference the inner output columns by alias;
        # substituting an inner dimension would break those references.
        return prefer_model_filters(call, bundle) or repaired
    repaired = prefer_model_dimensions(call, bundle) or repaired
    repaired = prefer_model_filters(call, bundle) or repaired
    return repaired
