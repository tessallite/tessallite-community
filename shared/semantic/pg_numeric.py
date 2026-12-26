"""PostgreSQL NUMERIC arithmetic for in-memory SQL evaluators.

Both the KPI rowset and the JDBC tableless evaluator use these rules. SQLite
callbacks lose Python exception messages, so callers can capture failures in
``NUMERIC_FAILURE`` while a statement runs.
"""
from __future__ import annotations

from contextvars import ContextVar
from decimal import (
    ROUND_DOWN, ROUND_HALF_UP, Context, Decimal, DecimalException, Inexact,
    InvalidOperation,
)

# PostgreSQL NUMERIC holds up to 131072 digits before the point and 16383 after.
_PG_NUMERIC_WEIGHT_DIGITS = 131072
_PG_NUMERIC_SCALE_DIGITS = 16383
# Division keeps at least 16 significant digits and at most 1000 decimals, and
# ROUND keeps at most 2000, as in PostgreSQL.
_PG_DIV_MIN_SIG_DIGITS = 16
_PG_DIV_MAX_SCALE = 1000
_PG_ROUND_MAX_SCALE = 2000
PG_OVERFLOW = "value overflows numeric format"
PG_DIVISION_BY_ZERO = "division by zero"
# Exact arithmetic: any NUMERIC fits, and a result that would need rounding raises.
NUMERIC_CONTEXT = Context(
    prec=_PG_NUMERIC_WEIGHT_DIGITS + _PG_NUMERIC_SCALE_DIGITS,
    traps=[InvalidOperation, Inexact],
)
# Explicit rounding (ROUND, a NUMERIC(p,s) cast, division) at the same width.
NUMERIC_ROUND_CONTEXT = Context(
    prec=_PG_NUMERIC_WEIGHT_DIGITS + _PG_NUMERIC_SCALE_DIGITS,
    rounding=ROUND_HALF_UP, traps=[InvalidOperation],
)
NUMERIC_FAILURE: ContextVar[list[str] | None] = ContextVar(
    "tessallite_kpi_numeric_failure", default=None,
)


class NumericError(ArithmeticError):
    """A PostgreSQL numeric error raised while a statement runs."""


def numeric_error(message: str) -> NumericError:
    failures = NUMERIC_FAILURE.get()
    if failures is not None:
        failures.append(message)
    return NumericError(message)


def numeric_error_sqlstate(message: str) -> str:
    """Map evaluator numeric failures to PostgreSQL's stable SQLSTATEs."""
    lowered = message.lower()
    if "division by zero" in lowered:
        return "22012"
    if "out of range" in lowered or "overflow" in lowered:
        return "22003"
    if "invalid input syntax" in lowered:
        return "22P02"
    return "42601"


def numeric_to_decimal(raw: object) -> Decimal | None:
    """One SQLite or KPI row value as an exact ``Decimal``; a float keeps its repr."""
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        val = raw
    elif isinstance(raw, int):
        val = Decimal(int(raw))
    elif isinstance(raw, float):
        val = Decimal(repr(raw))
    else:
        val = Decimal(str(raw).strip())
    return val if val.is_finite() else None


def numeric_checked(
    val: Decimal | None, *, extra_integer_digits: int = 0, extra_scale_digits: int = 0,
) -> Decimal | None:
    """Check NUMERIC limits, with optional headroom for unstored comparison values."""
    if val is not None and (
        (val and val.adjusted() >= _PG_NUMERIC_WEIGHT_DIGITS + extra_integer_digits)
        or numeric_scale(val) > _PG_NUMERIC_SCALE_DIGITS + extra_scale_digits
    ):
        raise numeric_error(PG_OVERFLOW)
    return val


def numeric_text(value: Decimal) -> str:
    """PostgreSQL NUMERIC text, retaining the scale and discarding a zero sign."""
    if value.is_finite():
        numeric_checked(value)
    return format(value.copy_abs() if value.is_zero() else value, "f")


def numeric_scalar(op):
    def call(*args):
        vals = [numeric_to_decimal(a) for a in args]
        if any(v is None for v in vals):
            return None
        try:
            result = op(*vals)
        except DecimalException as exc:
            raise numeric_error(PG_OVERFLOW) from exc
        return None if result is None else numeric_text(result)
    return call


def numeric_scale(val: Decimal) -> int:
    return max(0, -val.as_tuple().exponent)


def numeric_nbase_lead(val: Decimal) -> tuple[int, int]:
    """Weight and leading digit of *val* in PostgreSQL's base-10000 storage."""
    if not val:
        return 0, 0
    weight = val.adjusted() // 4
    return weight, int(val.copy_abs().scaleb(-4 * weight, context=NUMERIC_CONTEXT))


def numeric_divide(left: Decimal, right: Decimal) -> Decimal | None:
    """Divide at PostgreSQL's ``select_div_scale`` and round half away from zero."""
    if right == 0:
        raise numeric_error(PG_DIVISION_BY_ZERO)
    left_weight, left_lead = numeric_nbase_lead(left)
    right_weight, right_lead = numeric_nbase_lead(right)
    quotient_weight = left_weight - right_weight - (1 if left_lead <= right_lead else 0)
    scale = max(
        _PG_DIV_MIN_SIG_DIGITS - quotient_weight * 4,
        numeric_scale(left), numeric_scale(right), 0,
    )
    scale = min(scale, _PG_DIV_MAX_SCALE)
    digits = max(left.adjusted() - right.adjusted(), 0) + scale + 8
    truncated = Context(prec=digits, rounding=ROUND_DOWN).divide(left, right)
    return truncated.quantize(Decimal(1).scaleb(-scale), context=NUMERIC_ROUND_CONTEXT)


def numeric_remainder(left: Decimal, right: Decimal) -> Decimal | None:
    if right == 0:
        raise numeric_error(PG_DIVISION_BY_ZERO)
    return NUMERIC_CONTEXT.remainder(left, right)


def numeric_nonzero_divisor(raw: object) -> object:
    """A divisor, or PostgreSQL's error where SQLite would return NULL."""
    if raw is not None and numeric_to_decimal(raw) == 0:
        raise numeric_error(PG_DIVISION_BY_ZERO)
    return raw


def numeric_round(val: Decimal, places: Decimal = Decimal(0)) -> Decimal:
    # PostgreSQL rounds NUMERIC halves away from zero.
    places = min(int(places), _PG_ROUND_MAX_SCALE)
    return val.quantize(Decimal(1).scaleb(-places), context=NUMERIC_ROUND_CONTEXT)


def numeric_typmod(val: Decimal, precision: Decimal, scale: Decimal) -> Decimal:
    """``CAST(val AS NUMERIC(precision, scale))`` as PostgreSQL applies it."""
    rounded = numeric_round(val, scale)
    int_digits = int(precision) - int(scale)
    if rounded and rounded.adjusted() >= int_digits:
        limit = f"10^{int_digits}" if int_digits else "1"
        raise numeric_error(
            f"numeric field overflow: a field with precision {int(precision)}, "
            f"scale {int(scale)} must round to an absolute value less than {limit}"
        )
    return rounded


NUMERIC_OPERATIONS = {
    "add": (2, NUMERIC_CONTEXT.add),
    "sub": (2, NUMERIC_CONTEXT.subtract),
    "mul": (2, NUMERIC_CONTEXT.multiply),
    "div": (2, numeric_divide),
    "mod": (2, numeric_remainder),
    "neg": (1, NUMERIC_CONTEXT.minus),
    "abs": (1, NUMERIC_CONTEXT.abs),
    "round": (-1, numeric_round),
    "cast": (1, lambda val: val),
    "typmod": (3, numeric_typmod),
}


def calculate_numeric(operation: str, *values: Decimal | int | float) -> Decimal:
    """Evaluate one NUMERIC operation outside SQLite's scalar callback."""
    operands = [Decimal(str(value)) for value in values]
    result = NUMERIC_OPERATIONS[operation][1](*operands)
    return numeric_checked(result)
