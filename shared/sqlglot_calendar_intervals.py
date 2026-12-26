"""Calendar intervals applied to dates and timestamps as Redshift DATEADD steps.

A PostgreSQL interval holds three fields: months, days and microseconds.
Adding one to a date or timestamp applies the months first (clamping the day
to the end of the month), then the days, then the time. Redshift DATEADD
takes one whole count of one unit, so an interval with a calendar part
becomes a chain of integral steps in that order. An interval built from
other intervals (``d + (INTERVAL '1.5 months' + INTERVAL '2 days')``) is
summed field by field first, as PostgreSQL does, and applied once at the
temporal value; it is never itself the operand of a DATEADD.
"""
from __future__ import annotations

import re
from decimal import Decimal

from sqlglot import exp

_CALENDAR_UNITS = {"MONTH", "MONTHS", "MON", "MONS", "YEAR", "YEARS", "QUARTER", "QUARTERS"}
_USECS_PER_DAY = 86_400_000_000

# PostgreSQL interval input units: the field each fills and its scale.
_UNITS = {
    **dict.fromkeys(("Y", "YR", "YRS", "YEAR", "YEARS"), ("month", 12)),
    **dict.fromkeys(("QUARTER", "QUARTERS"), ("month", 3)),
    **dict.fromkeys(("MON", "MONS", "MONTH", "MONTHS"), ("month", 1)),
    **dict.fromkeys(("W", "WEEK", "WEEKS"), ("day", 7)),
    **dict.fromkeys(("D", "DAY", "DAYS"), ("day", 1)),
    **dict.fromkeys(("H", "HR", "HRS", "HOUR", "HOURS"), ("usec", 3_600_000_000)),
    **dict.fromkeys(("M", "MIN", "MINS", "MINUTE", "MINUTES"), ("usec", 60_000_000)),
    **dict.fromkeys(("S", "SEC", "SECS", "SECOND", "SECONDS"), ("usec", 1_000_000)),
    **dict.fromkeys(("MS", "MSEC", "MSECS", "MSECOND", "MSECONDS", "MILLISECOND", "MILLISECONDS"),
                    ("usec", 1_000)),
    **dict.fromkeys(("US", "USEC", "USECS", "USECOND", "USECONDS", "MICROSECOND", "MICROSECONDS"),
                    ("usec", 1)),
}
_TOKEN = re.compile(
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*([a-z]+)"
    r"|([+-]?)(\d+):(\d+)(?::(\d+(?:\.\d*)?))?"
    r"|(\S+)",
    re.IGNORECASE,
)


class _Fields:
    """An interval's months, days and microseconds; ``calendar`` when it names months or years."""

    def __init__(self, months=0, days=0, usecs=0, calendar=False):
        self.months, self.days, self.usecs, self.calendar = months, days, usecs, calendar

    def plus(self, other: "_Fields", sign: int = 1) -> "_Fields":
        return _Fields(self.months + sign * other.months, self.days + sign * other.days,
                       self.usecs + sign * other.usecs, self.calendar or other.calendar)

    def negated(self) -> "_Fields":
        return _Fields().plus(self, -1)


def _unavailable(message: str):
    from shared.sqlglot_postgres_functions import PostgresFunctionUnavailable

    return PostgresFunctionUnavailable(message)


def _amount(value: Decimal, field: str, scale: int) -> _Fields:
    """One ``<value> <unit>`` term, converted as PostgreSQL's interval input converts it."""
    if field == "month" and scale > 1:
        # A fractional year rounds to whole months.
        return _Fields(months=round(value * scale), calendar=True)
    if field == "usec":
        return _Fields(usecs=round(value * scale))
    whole = int(value)
    # A fractional month is 30 days and a fractional week 7; a fractional
    # day becomes microseconds of a 24-hour day.
    extra = (value - whole) * (30 if field == "month" else scale)
    usecs = round((extra - int(extra)) * _USECS_PER_DAY)
    if field == "month":
        return _Fields(months=whole, days=int(extra), usecs=usecs, calendar=True)
    return _Fields(days=whole * scale + int(extra), usecs=usecs)


def _names_calendar(text: str) -> bool:
    return any(word in _CALENDAR_UNITS for word in re.findall(r"[A-Z]+", text.upper()))


def _literal_fields(interval: exp.Interval) -> _Fields | None:
    """The fields of a literal interval; None for a form not read here."""
    value, unit = interval.this, interval.args.get("unit")
    text = interval.sql(dialect="postgres")
    if not isinstance(value, exp.Literal) or (unit is not None and not isinstance(unit, exp.Var)):
        if _names_calendar(text):
            raise _unavailable("Use a finite literal month or year count on Redshift.")
        return None
    source = f"{value.this} {unit.name}" if unit is not None else value.this
    total = _Fields()
    for match in _TOKEN.finditer(source):
        number, name, sign, hours, minutes, seconds, other = match.groups()
        if other is not None or (name is not None and name.upper() not in _UNITS):
            if _names_calendar(source):
                raise _unavailable("Use a calendar interval of whole terms such as '1.5 months 2 days' on Redshift.")
            return None
        if name is not None:
            total = total.plus(_amount(Decimal(number), *_UNITS[name.upper()]))
        else:
            usecs = (int(hours) * 3_600_000_000 + int(minutes) * 60_000_000
                     + round(Decimal(seconds or 0) * 1_000_000))
            total = total.plus(_Fields(usecs=-usecs if sign == "-" else usecs))
    return total


def _interval_valued(node: exp.Expression) -> bool:
    """Whether ``node`` is itself an interval, rather than a date or timestamp."""
    node = node.unnest()
    if isinstance(node, exp.Interval):
        return True
    if isinstance(node, exp.Neg):
        return _interval_valued(node.this)
    if isinstance(node, (exp.Add, exp.Sub)):
        return _interval_valued(node.this) and _interval_valued(node.expression)
    if isinstance(node, (exp.Mul, exp.Div)):
        return _interval_valued(node.this) or _interval_valued(node.expression)
    if isinstance(node, exp.Cast):
        return node.to.is_type("interval")
    return node.type is not None and node.type.is_type("interval")


def _interval_fields(node: exp.Expression) -> _Fields | None:
    """Field-wise sum of literal intervals, as PostgreSQL adds intervals."""
    node = node.unnest()
    if isinstance(node, exp.Interval):
        return _literal_fields(node)
    if isinstance(node, exp.Neg):
        inner = _interval_fields(node.this)
        return inner.negated() if inner is not None else None
    if isinstance(node, (exp.Add, exp.Sub)):
        left, right = _interval_fields(node.this), _interval_fields(node.expression)
        if left is None or right is None:
            return None
        return left.plus(right, -1 if isinstance(node, exp.Sub) else 1)
    return None


def calendar_interval_to_dateadd(node: exp.Add | exp.Sub) -> exp.Expression:
    """``temporal ± interval`` with a calendar part as integral DATEADD steps.

    Arithmetic between intervals is left for the temporal operation that
    applies it, so the steps always operate on the date or timestamp.
    """
    left, right = node.this, node.expression
    if _interval_valued(left) == _interval_valued(right):
        return node
    if isinstance(node, exp.Sub) and _interval_valued(left):
        return node
    interval, base = (left, right) if _interval_valued(left) else (right, left)
    fields = _interval_fields(interval)
    if fields is None:
        if any(_names_calendar(i.sql(dialect="postgres")) for i in interval.find_all(exp.Interval)):
            raise _unavailable("Combine calendar intervals only by adding or subtracting literal intervals on Redshift.")
        return node
    if not fields.calendar:
        return node
    if isinstance(node, exp.Sub):
        fields = fields.negated()
    # Keep each DATEADD count within its signed integer range, even for sub-day steps.
    seconds = abs(fields.usecs) // 1_000_000 * (-1 if fields.usecs < 0 else 1)
    steps = [("MONTH", fields.months), ("DAY", fields.days), ("SECOND", seconds),
             ("MICROSECOND", fields.usecs - seconds * 1_000_000)]
    result = base.copy()
    for unit, count in [step for step in steps if step[1]] or [("MONTH", 0)]:
        if not -(2**31) <= count < 2**31:
            raise _unavailable("The calendar interval exceeds Redshift's DATEADD range.")
        result = exp.TsOrDsAdd(this=result, unit=exp.Var(this=unit), expression=exp.Literal.number(count))
    return result
