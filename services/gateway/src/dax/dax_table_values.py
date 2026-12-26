"""Values computed by table functions over answered tables (Bug-10554).

``Scalar`` is a value of a ``dax_tables`` plan: a constant, a variable, a
column of the current row, ``COUNTROWS`` of a table, a one-cell table used as a
value, or arithmetic, comparisons and the functions Power BI writes around
them, with DAX's blank rules (``dax_measures.binary``) and the engine's types
(reference answers ``work/issue-group-28-evidence/p6-reference/``). A measure
over a variable's rows (a context transition) is refused.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from .dax_ast import Node, decimal_literal
from .dax_measure_functions import date_value
from .dax_measures import (
    _truth, binary, binary_type, common_result_type, divide, negate,
    numeric_promotion_needed, promote_numeric,
)
from .dax_shapes import Output
from .xmla_types import currency_value

if TYPE_CHECKING:
    from .dax_tables import Table

Row = dict[str, Any]
Execute = Callable[[str], Awaitable[list[Row]]]
_NUMBERS = ("int64", "double", "currency")


@dataclass(eq=False)
class Scalar:
    """A value that answers its tables on demand and reads the current row."""

    compute: Callable[[Execute, Row | None], Awaitable[Any]]
    type: str
    blank: bool = False  # BLANK(): takes the type of what it is combined with
    exact_literal: Decimal | None = None


class ValuePlanner:
    """Values of a request; mixed into ``dax_tables.TablePlanner``, which
    provides ``names``, ``query``, ``table`` and ``variable``."""

    def find(self, columns: list[Output] | None, node: Node) -> Output | None:
        """The table column *node* names: ``[name]`` by its answer name, a
        model column by its lineage."""
        if columns is None or node.kind != "column":
            return None
        if node.table is None:
            return next((o for o in columns if o.field.casefold() == f"[{node.name}]".casefold()), None)
        column = self.names.column(node)
        return next((o for o in columns if o.lineage == f"col:{column}"), None)

    def value(self, out: Output) -> Scalar:
        async def compute(_execute, row):
            return None if row is None else row.get(out.field)
        return Scalar(compute, out.type, blank=out.blank)

    def scalar(self, node: Node, columns: list[Output] | None) -> Scalar:
        kind = node.kind
        if kind == "number":
            value = derived(lambda: node.value, "int64" if isinstance(node.value, int) else "double")
            if value.type == "double":
                value.exact_literal = decimal_literal(node)
            return value
        if kind == "string":
            return derived(lambda: node.value, "string")
        if kind == "ident":
            if node.name.upper() in self.query.vars:
                found = self.variable(node.name)
                return found if isinstance(found, Scalar) else _cell(found)
            raise ValueError(f"Unknown DAX name '{node.name}'.")
        if kind == "column":
            found = self.find(columns, node)
            if found is not None:
                return self.value(found)
            if self.names.measure(node.name) is not None or node.name.upper() in self.query.measures:
                raise ValueError(
                    f"DAX measure [{node.name}] over the rows of a variable's table is not "
                    "answered by this server."
                )
            raise ValueError(f"DAX column '{node.text}' is not in the table.")
        if kind == "unary":
            inner = self.scalar(node.items[0], columns)
            if node.name == "NOT":
                return derived(lambda x: not _truth(x), "boolean", inner)
            if node.name == "-":
                value = derived(lambda number: negate(number, inner.type), inner.type, inner)
                if inner.exact_literal is not None:
                    value.exact_literal = inner.exact_literal.copy_negate()
                return value
            return inner
        if kind == "binary":
            if node.name == "IN":
                raise ValueError("DAX IN over the rows of a variable's table is not answered by this server.")
            left, right = (self.scalar(i, columns) for i in node.items)
            result_kind = _binary_type(node.name, left, right)
            return derived(
                lambda a, b: binary(node.name, a, b, result_kind=result_kind, left_literal=left.exact_literal,
                                    right_literal=right.exact_literal),
                result_kind, left, right,
            )
        if kind == "call":
            return self._call(node, columns)
        raise ValueError(f"Unsupported DAX expression '{node.text[:80]}'.")

    def _call(self, node: Node, columns) -> Scalar:
        name, args = node.name, node.items

        def arg(i):
            return self.scalar(args[i], columns)

        if name in ("BLANK", "TRUE", "FALSE") and not args:
            if name == "BLANK":
                value = derived(lambda: None, "double")
                value.blank = True
                return value
            return derived(lambda: name == "TRUE", "boolean")
        if (name, len(args)) in (("DATE", 3), ("DATETIME", 6)):
            return derived(lambda *parts: date_value(list(parts)), "datetime", *[arg(i) for i in range(len(args))])
        if name == "COUNTROWS" and len(args) == 1:
            table = self.table(args[0])
            # COUNTROWS of an empty table is blank (reference engine).
            async def compute(execute, _row):
                return len(await table.rows(execute)) or None
            return Scalar(compute, "int64")
        if name == "CALCULATE" and len(args) == 1 and columns is None:
            return arg(0)  # no filter context to change outside a row
        if name == "IF" and len(args) in (2, 3):
            parts = [arg(i) for i in range(len(args))]
            result_kind = _if_type(parts)

            async def compute(execute, row):
                index = 1 if _truth(await parts[0].compute(execute, row)) else 2
                if index == len(parts):
                    return None
                branch = parts[index]
                value = await branch.compute(execute, row)
                if numeric_promotion_needed(branch.type, result_kind):
                    return promote_numeric(value, result_kind)
                return value

            return Scalar(compute, result_kind, blank=all(part.blank for part in parts[1:]))
        if name == "DIVIDE" and len(args) in (2, 3):
            parts = [arg(i) for i in range(len(args))]
            if len(parts) == 3 and numeric_promotion_needed(parts[2].type, "double"):
                parts[2] = derived(lambda value: promote_numeric(value, "double"), "double", parts[2])
            return derived(divide, "double", *parts)
        if name in ("AND", "OR") and len(args) == 2:
            op = "&&" if name == "AND" else "||"
            return derived(lambda a, b: binary(op, a, b), "boolean", arg(0), arg(1))
        if name == "NOT" and len(args) == 1:
            return derived(lambda x: not _truth(x), "boolean", arg(0))
        if name == "ISBLANK" and len(args) == 1:
            return derived(lambda x: x is None, "boolean", arg(0))
        if name in ("CEILING", "FLOOR") and len(args) == 2:
            step = math.ceil if name == "CEILING" else math.floor
            significance = arg(1)
            return derived(lambda x, s: _round(step, x, s, significance.type), significance.type, arg(0), significance)
        if name == "SQRT" and len(args) == 1:
            return derived(_sqrt, "double", arg(0))
        raise ValueError(f"Unsupported DAX function {name}() over the rows of a variable's table.")


def derived(fn, kind: str, *parts: Scalar) -> Scalar:
    async def compute(execute, row):
        return fn(*[await p.compute(execute, row) for p in parts])
    return Scalar(compute, kind)


def _cell(table: "Table") -> Scalar:
    """A one-column table used as a value: its one row's value, blank when it
    has no row (DAX's table-to-value conversion)."""
    if len(table.columns) != 1:
        raise ValueError("A DAX table with several columns cannot be used as a single value.")
    out = table.columns[0]

    async def compute(execute, _row):
        rows = await table.rows(execute)
        if len(rows) > 1:
            raise ValueError("A DAX table with several rows was used as a single value.")
        return rows[0].get(out.field) if rows else None
    return Scalar(compute, out.type, blank=out.blank)


def _if_type(parts: list[Scalar]) -> str:
    then = parts[1]
    other = parts[2] if len(parts) == 3 else None
    if other is None or other.blank or other.type == then.type:
        return then.type
    if then.blank:
        return other.type
    if then.type in _NUMBERS and other.type in _NUMBERS:
        return common_result_type([then.type, other.type])
    return then.type


def _binary_type(op: str, left: Scalar, right: Scalar) -> str:
    return binary_type(op, *("blank" if s.blank else s.type for s in (left, right)))


def _round(step, value, significance, result_kind):
    """CEILING/FLOOR to a multiple of *significance*; blank stays blank.

    The whole number of steps is worked out exactly (``Fraction`` of a Double
    is exact); binary floating point is used only for a Double result with a
    Double operand. The steps are applied to the significance in its declared
    type: an Int64 stays a whole number and a Currency significance is
    multiplied as a decimal and checked as a Currency value."""
    if value is None:
        return None
    if not significance:
        return 0
    if result_kind == "double" and (isinstance(value, float) or isinstance(significance, float)):
        s = float(significance)
        return step(float(value) / s) * s
    ticks = step(Fraction(value) / Fraction(significance))
    if result_kind == "currency":
        with localcontext() as context:
            context.prec = max(context.prec, 19 + len(str(abs(ticks))))
            result = Decimal(significance) * ticks
        return currency_value(result)
    if result_kind == "int64":
        return int(Fraction(significance) * ticks)
    return float(Fraction(significance) * ticks)


def _sqrt(value):
    if value is None:
        return None
    if float(value) < 0:
        raise ValueError("DAX SQRT() of a negative number has no value.")
    return math.sqrt(float(value))
