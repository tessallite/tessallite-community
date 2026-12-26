"""JDBC text representation of shared PostgreSQL NUMERIC operations."""
from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from shared.semantic.pg_numeric import (
    NUMERIC_OPERATIONS, numeric_scalar, numeric_text, numeric_typmod,
)


def numeric_value(value: object, precision: int | None = None, scale: int | None = None) -> str | None:
    if value is None:
        return None
    number = Decimal(str(value))
    if number.is_finite() and precision is not None:
        number = numeric_typmod(number, Decimal(int(precision)), Decimal(0 if scale is None else int(scale)))
    return numeric_text(number)


_OPERATIONS = {
    **{name: NUMERIC_OPERATIONS[name][1] for name in ("add", "sub", "mul", "div", "mod", "round")},
    "floor": lambda value: value.to_integral_value(ROUND_FLOOR),
    "ceil": lambda value: value.to_integral_value(ROUND_CEILING),
}
#: Each operation a table-free statement evaluates exactly, by SQLite function name.
EXACT_FUNCTIONS = {f"tessallite_numeric_{name}": numeric_scalar(op) for name, op in _OPERATIONS.items()}


def numeric_collation(left: str, right: str) -> int:
    """Order two exact NUMERIC texts by value; NaN equals itself and sorts last."""
    a, b = Decimal(left), Decimal(right)
    if a.is_nan() or b.is_nan():
        return a.is_nan() - b.is_nan()
    return (a > b) - (a < b)
