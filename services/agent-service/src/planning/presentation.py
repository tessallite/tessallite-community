"""Stage C presentation: eligibility, defaults, safeguards, narration dump."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from shared.result_members import ResultMembers

from src.planning.contracts import FieldRole, ShapeContract, ShapeLimits
from src.planning.control_record import NarratorControl, validate_answer_choice
from src.planning.enums import ValueRole
from src.planning.matcher import (
    GUARD_ENTRY_ID,
    ShapeRegistryEntry,
    contract_for_presentation,
    list_eligible_shapes,
)
from src.planning.quality import evaluate_shape_data_quality
from src.planning.result_rules import TABLE, select_result_rule
from src.planning.shape import members_of_columns, prepare_candidate_view

NONE = "none"
NARRATION_DUMP = "narration_dump"
EMPTY_RESULT = "empty_result"
NO_VALUES = "no_values"
CHARTS_OFF = "charts_off"
NO_ELIGIBLE_SHAPE = "no_eligible_shape"
FIXTURES_FAILED = "fixtures_failed"


@dataclass
class OfferedShape:
    shape_id: str
    family: str
    presentations: list[str]
    description: str | None = None
    narration_instructions: str | None = None
    result_rules: list[dict[str, str]] = field(default_factory=list)

    def as_payload(self) -> dict[str, Any]:
        return {
            "shape_id": self.shape_id,
            "family": self.family,
            "presentations": list(self.presentations),
            "description": self.description,
            "narration_instructions": self.narration_instructions,
            "result_rules": [dict(rule) for rule in self.result_rules],
        }


@dataclass
class PresentationPlan:
    offered: list[OfferedShape]
    fixed_presentation: str | None = None
    fixed_reason: str | None = None
    fixed_shape_id: str | None = None
    dump: bool = False
    dump_cause: str | None = None

    def as_payload(self) -> list[dict[str, Any]]:
        return [item.as_payload() for item in self.offered]


def plan_presentation(
    *,
    rows: list[dict[str, Any]],
    columns: list[str],
    roles: list[FieldRole],
    registry: list[ShapeRegistryEntry],
    limits: ShapeLimits,
    chart_setting: str | None,
    chart_members: ResultMembers | None = None,
    decimal_columns: list[str] | None = None,
) -> PresentationPlan:
    if not rows:
        return PresentationPlan(
            offered=[],
            fixed_presentation=NONE,
            fixed_reason=EMPTY_RESULT,
        )
    value_count = sum(
        1
        for role in roles
        if isinstance(role.role, ValueRole) and role.role != ValueRole.NONE
    )
    if value_count == 0:
        return PresentationPlan(
            offered=[],
            fixed_presentation=TABLE,
            fixed_reason=NO_VALUES,
            fixed_shape_id=GUARD_ENTRY_ID,
        )
    if chart_setting == "none":
        eligible = list_eligible_shapes(roles, registry)
        first = eligible[0] if eligible else None
        return PresentationPlan(
            offered=(
                _offer(eligible, rows, columns, roles, limits, "none", chart_members, decimal_columns)
                if eligible else []
            ),
            fixed_presentation=TABLE,
            fixed_reason=CHARTS_OFF,
            fixed_shape_id=first.id if first else None,
        )
    eligible = list_eligible_shapes(roles, registry)
    offered = _offer(eligible, rows, columns, roles, limits, chart_setting, chart_members, decimal_columns)
    if not offered:
        return PresentationPlan(offered=[], dump=True, dump_cause=NO_ELIGIBLE_SHAPE)
    return PresentationPlan(offered=offered)


def default_choice(plan: PresentationPlan) -> tuple[str | None, str]:
    """C9: first eligible shape; its matching result rule, else its chart, else table."""
    if plan.fixed_presentation is not None:
        return plan.fixed_shape_id, plan.fixed_presentation
    if not plan.offered:
        return None, TABLE
    first = plan.offered[0]
    if first.presentations:
        return first.shape_id, first.presentations[0]
    return first.shape_id, TABLE


def resolve_choice(
    control: NarratorControl | None,
    plan: PresentationPlan,
) -> tuple[str | None, str]:
    if plan.fixed_presentation is not None:
        return plan.fixed_shape_id, plan.fixed_presentation
    chosen = validate_answer_choice(control, plan.as_payload())
    if chosen is not None:
        return chosen
    return default_choice(plan)


def apply_safeguard(
    *,
    presentation: str,
    contract: ShapeContract,
    columns: list[str],
    rows: list[dict[str, Any]],
    limits: ShapeLimits,
) -> tuple[str, list[Any]]:
    if presentation in {TABLE, NONE}:
        return presentation, []
    findings = evaluate_shape_data_quality(
        contract=contract, columns=columns, rows=rows, limits=limits, roles=None,
    )
    if any(finding.severity == "block_chart" for finding in findings):
        return TABLE, findings
    return presentation, findings


def _offer(
    entries: list[ShapeRegistryEntry],
    rows: list[dict[str, Any]],
    columns: list[str],
    roles: list[FieldRole],
    limits: ShapeLimits,
    chart_setting: str | None,
    chart_members: ResultMembers | None,
    decimal_columns: list[str] | None = None,
) -> list[OfferedShape]:
    offered: list[OfferedShape] = []
    for entry in entries:
        if entry.id == GUARD_ENTRY_ID:
            continue
        presentations = _presentations_for_entry(
            entry, rows, columns, roles, limits, chart_setting, chart_members, decimal_columns,
        )
        if not presentations:
            continue
        offered.append(
            OfferedShape(
                shape_id=entry.id,
                family=entry.family,
                presentations=presentations,
                description=entry.description,
                narration_instructions=entry.narration_instructions,
                result_rules=[dict(rule) for rule in entry.result_rules],
            )
        )
    return offered


def _presentations_for_entry(
    entry: ShapeRegistryEntry,
    rows: list[dict[str, Any]],
    columns: list[str],
    roles: list[FieldRole],
    limits: ShapeLimits,
    chart_setting: str | None,
    chart_members: ResultMembers | None,
    decimal_columns: list[str] | None = None,
) -> list[str]:
    candidates: list[str] = []
    rule = select_result_rule([dict(rule) for rule in entry.result_rules], rows, roles)
    chart = entry.renderer_binding.get("chart")
    if rule and rule.get("chart"):
        candidates.append(rule["chart"])
    if chart and chart not in candidates:
        candidates.append(chart)
    if TABLE not in candidates:
        candidates.append(TABLE)
    if chart_setting and chart_setting not in {None, "auto", "llm", "none"}:
        candidates = [item for item in candidates if item in {chart_setting, TABLE}]
        if chart_setting not in candidates:
            candidates = [TABLE]
    allowed: list[str] = []
    for presentation in candidates:
        if presentation == TABLE:
            allowed.append(TABLE)
            continue
        contract = contract_for_presentation(entry, roles, presentation, limits)
        # Bug-10114 (F04): prepare the synthetic period view before quality
        # so year+part charts are not rejected for a missing period key that
        # shaping would otherwise construct.
        prepared_rows, prepared_columns, prepared_contract = prepare_candidate_view(
            rows, columns, roles, contract,
        )
        findings = evaluate_shape_data_quality(
            contract=prepared_contract,
            columns=prepared_columns,
            rows=prepared_rows,
            limits=limits,
            roles=roles,
            chart_members=members_of_columns(chart_members, prepared_columns),
            decimal_columns=decimal_columns,
        )
        if any(finding.severity == "block_chart" for finding in findings):
            continue
        allowed.append(presentation)
    return allowed
