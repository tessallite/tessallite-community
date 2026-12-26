"""Exact source numerics with bounded work for derived KPI arithmetic."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, Underflow, localcontext
import json
import math
import operator
from pathlib import Path
from typing import Callable

from shared.semantic.kpi_rowset import calculate_kpi_decimal


_POLICY = json.loads(Path(__file__).with_suffix(".json").read_text())


class KpiArithmeticError(ValueError):
    """The requested arithmetic exceeds the evaluator's computation budget."""


@dataclass
class ArithmeticBudget:
    source_precision: int = 0
    work: int = 0

    def reserve(self, precision: int) -> None:
        # Check before setting a Decimal context or allocating its result.
        work = precision * precision
        if precision > _POLICY["max_precision"] or self.work + work > _POLICY["max_work"]:
            raise KpiArithmeticError("KPI arithmetic budget exceeded")
        self.work += work


_budget: ContextVar[ArithmeticBudget | None] = ContextVar("kpi_arithmetic_budget", default=None)


@contextmanager
def arithmetic_budget():
    token = _budget.set(ArithmeticBudget())
    try:
        yield
    finally:
        _budget.reset(token)


def check_expression_budget(node_count: int, depth: int) -> None:
    if node_count > _POLICY["max_nodes"] or depth > _POLICY["max_depth"]:
        raise KpiArithmeticError("KPI arithmetic expression exceeds the evaluation budget")


def kpi_number(value, *, source: bool = True) -> Decimal | None:
    try:
        number = None if value is None else Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("KPI value is not numeric") from exc
    if number is not None and not number.is_finite():
        return None
    budget = _budget.get()
    if source and number is not None and number.is_finite() and budget is not None:
        # Only supplied values/literals establish source precision. Recurring
        # division results must never become fresh source precision.
        budget.source_precision = max(budget.source_precision, len(number.as_tuple().digits))
    return number


def calculate(operation: Callable, left, right) -> Decimal | None:
    left, right = kpi_number(left, source=False), kpi_number(right, source=False)
    if left is None or right is None:
        return None
    budget = _budget.get() or ArithmeticBudget(
        source_precision=max(len(v.as_tuple().digits) for v in (left, right)))
    if operation in (operator.add, operator.sub):
        precision = max(v.adjusted() + 1 for v in (left, right)) + max(-v.as_tuple().exponent for v in (left, right)) + 1
    elif operation is operator.mul:
        precision = sum(len(v.as_tuple().digits) for v in (left, right))
    else:
        precision = max(budget.source_precision + _POLICY["division_guard_digits"],
                        *(len(v.as_tuple().digits) for v in (left, right)))
        if operation is operator.truediv:
            precision = max(
                precision, left.adjusted() - right.adjusted() + 1,
                _terminating_division_precision(left, right),
            )
    # Limits belong to this fallback evaluator; numeric semantics have one
    # owner shared with governed SQL over KPI results.
    numeric_operation = {
        operator.add: "add", operator.sub: "sub", operator.mul: "mul",
        operator.truediv: "div",
    }.get(operation)
    return _compute(
        lambda: calculate_kpi_decimal(numeric_operation, left, right)
        if numeric_operation else operation(left, right),
        precision, budget,
    )


def _terminating_division_precision(left: Decimal, right: Decimal) -> int:
    # Decimal exponents only shift the decimal point. Reduce the coefficients
    # before checking whether the denominator contains only factors 2 and 5.
    digits = [value.as_tuple().digits for value in (left, right)]
    if max(map(len, digits)) > _POLICY["max_precision"] or not right:
        return 0  # calculate/_compute already reject oversized coefficients.
    numerator, denominator = [int("".join(map(str, part))) for part in digits]
    common = math.gcd(numerator, denominator)
    numerator, denominator = numerator // common, denominator // common
    twos = fives = 0
    while denominator % 2 == 0:
        denominator //= 2
        twos += 1
    while denominator % 5 == 0:
        denominator //= 5
        fives += 1
    if denominator != 1:
        return 0  # Recurring results retain the fixed source guard precision.
    scale = max(twos, fives)
    # An upper bound on the terminating result's coefficient digits. No powers
    # or result are allocated until _compute reserves this bounded precision.
    return len(str(numerator)) + math.ceil(
        (scale - twos) * math.log10(2) + (scale - fives) * math.log10(5)
    )


def round_number(value, places) -> Decimal | None:
    value, places = kpi_number(value, source=False), kpi_number(places, source=False)
    if value is None or places is None:
        return None
    if places.copy_abs() > _POLICY["max_precision"]:
        raise KpiArithmeticError("KPI rounding scale exceeds the evaluation budget")
    scale = int(places)
    # quantize/round need room for the requested scale, including a carry.
    precision = max(len(value.as_tuple().digits), value.adjusted() + 1 + scale) + 1
    return _compute(
        lambda: calculate_kpi_decimal("round", value, scale),
        precision, _budget.get() or ArithmeticBudget(),
    )


def _compute(operation: Callable, precision: int, budget: ArithmeticBudget) -> Decimal:
    precision = max(_POLICY["min_precision"], precision)
    budget.reserve(precision)
    with localcontext() as ctx:
        ctx.prec = precision
        ctx.Emax = _POLICY["max_exponent"]
        ctx.Emin = -_POLICY["max_exponent"]
        ctx.traps[Underflow] = True
        try:
            result = operation()
            # Shared NUMERIC operations use their own context. Retain this
            # evaluator's range limit without rounding their exact result.
            if result and not ctx.Emin <= result.adjusted() <= ctx.Emax:
                raise KpiArithmeticError("KPI arithmetic exceeds the supported numeric range")
            return result
        except ArithmeticError as exc:
            raise KpiArithmeticError("KPI arithmetic exceeds the supported numeric range") from exc
