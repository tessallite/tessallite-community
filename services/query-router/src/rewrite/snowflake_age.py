"""PostgreSQL calendar AGE components and existing interval result encoding."""
from __future__ import annotations

from sqlglot import exp

from src.ir.logical_query import SemanticBindingError
from src.rewrite.redshift_rewrites import _age_total_months


def _number(value) -> exp.Literal:
    return exp.Literal.number(value)


def _case(condition, yes, no) -> exp.Case:
    return exp.Case(ifs=[exp.If(this=condition, true=yes)], default=no)


def _part(name, value) -> exp.Extract:
    return exp.Extract(this=exp.Var(this=name), expression=value.copy())


def _clock_micros(value) -> exp.TimestampDiff:
    # Civil time fields, even on a DST transition day, determine AGE's
    # borrow. Elapsed time since local midnight would count that day's offset.
    civil = exp.Cast(this=value.copy(), to=exp.DataType.build("TIMESTAMP_NTZ", dialect="snowflake"))
    return exp.TimestampDiff(this=civil.copy(), expression=exp.DateTrunc(
        unit=exp.Literal.string("DAY"), this=civil,
    ), unit=exp.Var(this="MICROSECOND"))


def _components(age: exp.Anonymous) -> tuple[exp.Expression, exp.Expression, exp.Expression]:
    if len(age.expressions) != 2:
        raise SemanticBindingError("Snowflake AGE requires two date or timestamp arguments.")
    a, b = [value.copy() for value in age.expressions]
    if not all(value.type is not None and value.type.is_type("date", "timestamp", "timestamptz", "datetime")
               for value in (a, b)):
        raise SemanticBindingError("Snowflake AGE requires proven date or timestamp operand types.")
    zoned = any(value.type.is_type("timestamptz") for value in (a, b))
    dtype = exp.DataType.build("TIMESTAMP_LTZ" if zoned else "TIMESTAMP_NTZ", dialect="snowflake")
    a, b = [exp.Cast(this=value, to=dtype.copy()) for value in (a, b)]
    positive = exp.GTE(this=a.copy(), expression=b.copy())
    hi, lo = _case(positive.copy(), a.copy(), b.copy()), _case(positive.copy(), b.copy(), a.copy())
    difference = exp.Sub(this=_clock_micros(hi), expression=_clock_micros(lo))
    borrow = _case(exp.LT(this=difference.copy(), expression=_number(0)), _number(1), _number(0))
    days = exp.Sub(this=exp.Sub(this=_part("DAY", hi), expression=_part("DAY", lo)), expression=borrow)
    days = _case(exp.LT(this=days.copy(), expression=_number(0)), exp.Add(
        this=days.copy(), expression=exp.Day(this=exp.LastDay(this=lo.copy())),
    ), days)
    sign = _case(positive, _number(1), _number(-1))
    micros = exp.Mod(this=exp.Paren(this=exp.Add(this=difference, expression=_number(86400000000))), expression=_number(86400000000))
    return (_age_total_months(a, b), exp.Mul(this=days, expression=sign.copy()),
            exp.Mul(this=micros, expression=sign))


def extract_age(node: exp.Extract) -> exp.Expression:
    age = node.expression
    if not isinstance(age, exp.Anonymous) or age.name.upper() != "AGE":
        return node
    months, days, micros = _components(age)
    part = node.this.name.upper()
    years = exp.Trunc(this=exp.Div(this=months.copy(), expression=_number(12), typed=False))
    remainder = exp.Mod(this=months.copy(), expression=_number(12))
    if part == "YEAR":
        return years
    if part == "MONTH":
        return remainder
    if part == "DAY":
        return days
    if part == "HOUR":
        return exp.Trunc(this=exp.Div(this=micros, expression=_number(3600000000), typed=False))
    if part == "MINUTE":
        return exp.Mod(this=exp.Trunc(this=exp.Div(this=micros, expression=_number(60000000), typed=False)), expression=_number(60))
    if part == "SECOND":
        return exp.Mul(this=exp.Mod(this=micros, expression=_number(60000000)), expression=_number("0.000001"))
    if part == "EPOCH":
        # PostgreSQL EXTRACT uses 365.25 days per interval year, unlike the
        # driver's final timedelta encoding (365 days per year).
        return exp.Add(this=exp.Add(this=exp.Mul(this=years, expression=_number(31557600)),
                                   expression=exp.Mul(this=remainder, expression=_number(2592000))),
                       expression=exp.Add(this=exp.Mul(this=days, expression=_number(86400)),
                                          expression=exp.Mul(this=micros, expression=_number("0.000001"))))
    raise SemanticBindingError(f"Snowflake cannot extract {part} from calendar AGE.")


def result_age(age: exp.Anonymous) -> exp.Expression:
    """Match PostgreSQL's existing driver interval-to-timedelta conversion.

    The API serializes that timedelta as an ISO duration. Keep this conversion
    at the final result only: it must never substitute for calendar arithmetic.
    """
    parent = age.parent
    while isinstance(parent, (exp.Alias, exp.Paren)):
        parent = parent.parent
    if not isinstance(parent, exp.Select) or parent.find_ancestor(exp.CTE, exp.Subquery) is not None:
        raise SemanticBindingError("Snowflake calendar AGE must be extracted inline or returned directly.")
    months, days, micros = _components(age)
    years = exp.Trunc(this=exp.Div(this=months.copy(), expression=_number(12), typed=False))
    days = exp.Add(this=days, expression=exp.Add(
        this=exp.Mul(this=years, expression=_number(365)),
        expression=exp.Mul(this=exp.Mod(this=months, expression=_number(12)), expression=_number(30)),
    ))
    days = exp.Cast(this=exp.Paren(this=days), to=exp.DataType.build("BIGINT"))
    seconds = exp.Mul(this=micros, expression=_number("0.000001"))
    # Construct typed intervals from their exact values. Snowflake aborts
    # internally when these computed numeric factors multiply interval units.
    def interval(value, unit):
        return exp.Cast(this=exp.Cast(this=value, to=exp.DataType.build("VARCHAR")),
                        to=exp.DataType(this=exp.Interval(unit=exp.Var(this=unit))))
    return exp.Add(this=interval(days, "DAY"), expression=interval(seconds, "SECOND"))
