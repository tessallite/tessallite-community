"""Row order of DAX answers: ORDER BY, TOPN ties and START AT (Bug-10554).

Shared by the shape planner (``dax_plan``) and the table functions
(``dax_tables``). Blank sorts first ascending; text compares without letter
case, as in Analysis Services (``shared.connection_behaviour.caseless_text_key``,
the order a source must be measured to share before a TOPN is cut there).
"""
from __future__ import annotations

import functools
from decimal import Decimal
from typing import Any

from shared.connection_behaviour import caseless_text_key

from .dax_measures import numeric_order_key
from .dax_shapes import Output

Row = dict[str, Any]


def _sort_value(value):
    if value is None:
        return (0, 0)
    if isinstance(value, bool):
        return (1, int(value))
    if isinstance(value, (int, float, Decimal)):
        return (1, value)
    if isinstance(value, bytes):
        return (3, value)
    try:
        return (1, float(value)) if not isinstance(value, str) else (2, caseless_text_key(value))
    except (TypeError, ValueError):
        return (2, caseless_text_key(str(value)))


def _comparator(keys: list[tuple[Output, bool]], *, boundary: bool = False):
    def compare(a: Row, b: Row) -> int:
        for out, descending in keys:
            x, y = _sort_value(a.get(out.field)), _sort_value(b.get(out.field))
            if x[0] == y[0] == 1:
                left, right = x[1], y[1]
                if boundary and isinstance(right, Decimal):
                    # A decimal-spelled START AT literal is a Double with exact text for Decimal members.
                    right_key = numeric_order_key(float(right), literal=right, exact=isinstance(left, Decimal))
                else:
                    right_key = numeric_order_key(right)
                x, y = (1, numeric_order_key(left)), (1, right_key)
            if x != y:
                return (-1 if x < y else 1) * (-1 if descending else 1)
        return 0
    return compare


def sorted_rows(rows: list[Row], keys) -> list[Row]:
    return sorted(rows, key=functools.cmp_to_key(_comparator(keys)))


def top_rows(rows: list[Row], keys, count: int) -> list[Row]:
    """The first *count* rows by *keys* and every row tied with the last."""
    ordered = sorted_rows(rows, keys)
    if len(ordered) <= count:
        return ordered
    if count == 0:
        return []
    compare = _comparator(keys)
    end = count
    while end < len(ordered) and compare(ordered[end], ordered[count - 1]) == 0:
        end += 1
    return ordered[:end]


def start_at(rows: list[Row], keys, start: list[Any]) -> list[Row]:
    """Keep rows at or after the START AT values in the requested order."""
    used = keys[:len(start)]
    target = {out.field: value for (out, _d), value in zip(used, start)}
    compare = _comparator(used, boundary=True)
    return [row for row in rows if compare(row, target) >= 0]
