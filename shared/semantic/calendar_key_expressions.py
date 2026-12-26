"""Canonical date-hierarchy key formulas for generated attributes."""
from functools import cache

from sqlglot import exp

from shared.semantic.calendar_dialects import fiscal_period_number
from shared.semantic.expression_functions import parse_scalar_expression
from shared.semantic.sql_nodes import fragment, render

_GREGORIAN = {
    "year": "EXTRACT(YEAR FROM ({date}))",
    "quarter": "EXTRACT(QUARTER FROM ({date}))",
    "month": "EXTRACT(MONTH FROM ({date}))",
    "week": "EXTRACT(WEEK FROM ({date}))",
    "half_year": "CASE WHEN EXTRACT(MONTH FROM ({date})) <= 6 THEN 1 ELSE 2 END",
    "day": "EXTRACT(DAY FROM ({date}))",
}
_FISCAL_QUARTER = "FLOOR(MOD(EXTRACT(MONTH FROM ({date})) - {start} + 12, 12) / 3) + 1"
_FISCAL = {
    "year": (
        "CASE WHEN EXTRACT(MONTH FROM ({date})) >= {start} THEN EXTRACT(YEAR FROM ({date})) "
        "ELSE EXTRACT(YEAR FROM ({date})) - 1 END"
    ),
    "quarter": _FISCAL_QUARTER,
    "half_year": f"CASE WHEN {_FISCAL_QUARTER} <= 2 THEN 1 ELSE 2 END",
}
_OVERRIDES = {
    ("iso_week", "year"): "EXTRACT(ISOYEAR FROM ({date}))",
    ("iso_week", "day"): "EXTRACT(ISODOW FROM ({date}))",
    ("thai_buddhist", "year"): "EXTRACT(YEAR FROM ({date})) + 543",
}
_DATE_PLACEHOLDER = "__calendar_key_date"


def calendar_component_sql(source: str, component: str, calendar: str, start: int) -> str:
    formula = _OVERRIDES.get((calendar, component), _GREGORIAN[component])
    if calendar == "fiscal" and component == "month":
        month = fragment(formula.format(date=source))
        return render(fiscal_period_number(month, start, as_function=True))
    if calendar == "fiscal" and start != 1:
        formula = _FISCAL.get(component, formula)
    return formula.format(date=source, start=start)


def cast_calendar_key(expression: str) -> str:
    return f"CAST({expression} AS INTEGER)"


def matches_calendar_key(saved: str, expression: str) -> bool:
    """Recognize a generated formula with or without its integer cast."""
    return saved in (expression, cast_calendar_key(expression))


@cache
def _uncast_calendar_keys() -> frozenset[exp.Expression]:
    calendars = [
        ("standard", 1), ("iso_week", 1), ("thai_buddhist", 1),
        *(("fiscal", month) for month in range(1, 13)),
    ]
    formulas = {
        calendar_component_sql(_DATE_PLACEHOLDER, component, calendar, start)
        for calendar, start in calendars for component in _GREGORIAN
    }
    return frozenset(parse_scalar_expression(formula) for formula in formulas)


def is_uncast_calendar_key(expression: str) -> bool:
    """Match a whole built-in formula with one consistent date operand."""
    try:
        tree = parse_scalar_expression(expression, nothing_else=True).unnest()
    except ValueError:
        return False
    extracts = [
        node for node in tree.walk(prune=lambda node: isinstance(node, exp.Extract))
        if isinstance(node, exp.Extract)
    ]
    if not extracts:
        return False
    date = extracts[0].expression.unnest()
    if any(extract.expression.unnest() != date for extract in extracts):
        return False
    for extract in extracts:
        extract.set("expression", exp.Paren(this=exp.column(_DATE_PLACEHOLDER)))
    return tree in _uncast_calendar_keys()
