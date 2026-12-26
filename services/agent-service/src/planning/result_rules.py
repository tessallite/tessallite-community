"""Result rules: presentation overrides decided from the executed result.

Shape selection runs on planned field counts, before the query executes.
A result rule runs afterwards, inside the shape already selected,
and only replaces the presentation. It never changes which shape was chosen
or which narration facts are derived.

DESIGN RULE - DETERMINISTIC ONLY. DO NOT ADD TEXT OR SEMANTIC PROCESSING HERE.

The LLM handles meaning; this processor only acts on facts. Code in this file
may read: the plan's structured fields, field roles that come from model
metadata, the registry entry, and the executed result (row count, numeric
values). It must never interpret language: no regular expressions or keyword
lists over the user's question, no inferring meaning from column, measure or
dimension names, no synonyms ("best" vs "most" vs "highest"), no guessing what
the user "probably meant". If a decision needs understanding of the question,
it belongs in the planner prompt or the shape's planner/narration instructions,
and reaches this code only as a structured field.

Name- and wording-based heuristics were deliberately removed from the
deterministic path (commits 78613ad5a and 0f524b5ae). Do not reintroduce them.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from src.planning.contracts import FieldRole
from src.planning.enums import AxisRole, ValueRole

TABLE = "table"
SINGLE_ROW = "single_row"
PERCENT_OF_WHOLE = "percent_of_whole"

# Condition -> presentations a rule may select for it.
RESULT_RULE_CHARTS: dict[str, frozenset[str]] = {
    SINGLE_ROW: frozenset({"kpi", TABLE}),
    PERCENT_OF_WHOLE: frozenset({"pie", TABLE}),
}
RESULT_RULE_KEYS = frozenset({"when", "chart"})

_CATEGORY_ROLES = {AxisRole.CATEGORY, AxisRole.SERIES, AxisRole.ORDINAL}
# A whole is 100 (percent) or 1 (fraction); same tolerance as the composition
# share detection in shape.py.
_WHOLES = (
    (Decimal("99.9"), Decimal("100.1")),
    (Decimal("0.999"), Decimal("1.001")),
)


def _names(roles: list[FieldRole], wanted: set[AxisRole]) -> list[str]:
    return [role.name for role in roles if role.role in wanted]


def _value_names(roles: list[FieldRole]) -> list[str]:
    return [
        role.name
        for role in roles
        if isinstance(role.role, ValueRole) and role.role != ValueRole.NONE
    ]


def to_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return Decimal(str(value).replace(",", ""))
    except (InvalidOperation, ValueError):
        return None


def _is_additive_measure(role: FieldRole) -> bool:
    """Totals/shares require positive additive evidence (Bug-10113 / F03).

    False or unknown withhold derived statistics. Semi-additive / calculated /
    time-variant notes still fail closed even if a legacy flag says True.
    """
    if not isinstance(role.role, ValueRole) or role.role == ValueRole.NONE:
        return False
    if any("non_additive" in note for note in role.notes):
        return False
    return role.is_additive is True


def _is_percent_of_whole(rows: list[dict[str, Any]], roles: list[FieldRole]) -> bool:
    categories = _names(roles, _CATEGORY_ROLES)
    values = _value_names(roles)
    if len(categories) != 1 or len(values) != 1 or _names(roles, {AxisRole.TEMPORAL}):
        return False
    value_role = next((role for role in roles if role.name == values[0]), None)
    if value_role is None or not _is_additive_measure(value_role):
        return False
    if len(rows) < 2:
        return False
    numbers = [to_decimal(row.get(values[0])) for row in rows]
    if any(number is None or number < 0 for number in numbers):
        return False
    total = sum(numbers, Decimal("0"))
    return any(low <= total <= high for low, high in _WHOLES)


def select_result_rule(
    rules: list[dict[str, str]],
    rows: list[dict[str, Any]],
    roles: list[FieldRole],
) -> dict[str, str] | None:
    """First rule whose condition holds for the executed result, else None."""
    for rule in rules:
        when = rule.get("when")
        if when == SINGLE_ROW and len(rows) == 1:
            return rule
        if when == PERCENT_OF_WHOLE and _is_percent_of_whole(rows, roles):
            return rule
    return None


def binding_for_rule(chart: str, roles: list[FieldRole], columns: list[str]) -> dict[str, str]:
    """Renderer binding for a rule-selected presentation."""
    if chart == "pie":
        return {
            "segment": _names(roles, _CATEGORY_ROLES)[0],
            "value": _value_names(roles)[0],
        }
    if chart == "kpi":
        # "period" is the synthetic year+part key shape.py builds; the helper
        # columns it replaces are no longer in the result.
        candidates = ["period", *_names(roles, _CATEGORY_ROLES | {AxisRole.TEMPORAL})]
        labels = [name for name in candidates if name in columns]
        return {"labels": ",".join(labels)} if labels else {}
    return {}
