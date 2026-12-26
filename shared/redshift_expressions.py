"""Redshift expression builders shared by serving, preview and materialisation."""
from __future__ import annotations

from sqlglot import exp

from shared.semantic.binding_errors import SemanticBindingError
from shared.semantic.mathematical_functions import stable_expression


def _refuse(what: str, instead: str) -> None:
    raise SemanticBindingError(
        f"Redshift does not support {what}. {instead}"
    )


def _evaluate_once(operand: exp.Expression, what: str) -> None:
    """A lowering that repeats ``operand`` gives it one value only if every
    evaluation gives the same value; PostgreSQL evaluates it once."""
    if not stable_expression(operand):
        _refuse(f"{what} with a volatile or unknown function in its arguments",
                "Compute the value once in a subquery, then use the subquery column.")


def _operand(node: exp.Expression, read: str = "postgres") -> exp.Expression:
    """A fresh copy of an operand, read back from its PostgreSQL text.

    Each use gets its own tree. Reading the text back (in ``read``, the dialect
    the lowering is written for) keeps the operand exactly as these lowerings
    have always placed it, without the type annotations of the original tree.
    A lowered calendar interval (``DATEADD``) has no PostgreSQL text that keeps
    the time of day, so an operand holding one is copied instead.
    """
    from sqlglot import parse_one

    if node.find(exp.TsOrDsAdd) is not None:
        copy = node.copy()
        for part in copy.walk():
            part.type = None
        return copy

    return parse_one(node.sql("postgres"), read=read)


def _paren(node: exp.Expression, read: str = "postgres") -> exp.Paren:
    return exp.Paren(this=_operand(node, read))


def _number(value: int) -> exp.Literal:
    return exp.Literal.number(value)


def _cast(value: exp.Expression, type_name: str) -> exp.Cast:
    return exp.Cast(this=value, to=exp.DataType.build(type_name))


def _any_of(*conditions: exp.Expression) -> exp.Expression:
    """``a OR b OR c`` grouped from the left, as the parser groups it."""
    result = conditions[0]
    for condition in conditions[1:]:
        result = exp.Or(this=result, expression=condition)
    return result


def extract_part(unit: str, value: exp.Expression) -> exp.Extract:
    return exp.Extract(this=exp.var(unit), expression=value)


def fractional_extract(node: exp.Extract) -> exp.Expression:
    """Reassemble PostgreSQL seconds from Redshift's supported EXTRACT parts.

    EXTRACT works on timestamps, times (with or without zones), and intervals.
    Each EXTRACT component excludes the other two parts on Redshift. Signed
    remainders also handle operands whose extraction includes higher parts.
    Every Redshift renderer applies this before typing or bucketing the result.
    """
    # PostgreSQL compares date-part tokens up to TOKMAXLEN (10 characters).
    part = node.this.name.upper()[:10]
    divisors = {
        **dict.fromkeys(("SECOND", "SECONDS", "S", "SEC", "SECS"), 1000000),
        **dict.fromkeys(("MILLISECON", "MS", "MSEC", "MSECOND", "MSECONDS", "MSECS"), 1000),
        **dict.fromkeys(("MICROSECON", "US", "USEC", "USECOND", "USECONDS", "USECS"), 1),
    }
    if part not in divisors:
        return node
    from shared.redshift_numeric import decimal_type

    operand = node.expression
    _evaluate_once(operand, f"EXTRACT({part} FROM ...)")
    # Redshift cannot evaluate a TIME cast over table rows. For a timestamp
    # shifted by an interval, its time parts are identical before that cast.
    if (
        isinstance(operand, exp.Cast)
        and operand.to.is_type("time")
        and (isinstance(operand.this, exp.TsOrDsAdd)
             or (isinstance(operand.this, (exp.Add, exp.Sub)) and isinstance(operand.this.expression, exp.Interval)))
    ):
        operand = operand.this

    def whole(unit: str, digits: int) -> exp.Expression:
        # CAST(TRUNC(EXTRACT(<unit> FROM x)) AS DECIMAL(<digits>,0))
        return exp.Cast(this=exp.Trunc(this=extract_part(unit, _operand(operand))),
                        to=decimal_type(digits, 0))

    # seconds * 1000000 + (milliseconds % 1000) * 1000 + microseconds % 1000
    micros = exp.Add(
        this=exp.Add(
            this=exp.Mul(this=whole("SECOND", 2), expression=_number(1000000)),
            expression=exp.Mul(
                this=exp.Paren(this=exp.Mod(this=whole("MILLISECOND", 5), expression=_number(1000))),
                expression=_number(1000),
            ),
        ),
        expression=exp.Mod(this=whole("MICROSECOND", 8), expression=_number(1000)),
    )
    result = exp.Cast(this=micros, to=decimal_type(8, 0))
    divisor = divisors[part]
    if divisor != 1:
        result = exp.Div(this=result, expression=exp.Cast(
            this=exp.Literal.number(divisor), to=decimal_type(len(str(divisor)), 0)))
    return result


def lower_fractional_extracts(tree: exp.Expression) -> exp.Expression:
    """Apply :func:`fractional_extract` to every EXTRACT of ``tree``.

    Children first: a replaced parent re-reads its operand's lowered text.
    """
    for node in reversed(list(tree.walk())):
        if isinstance(node, exp.Extract):
            replacement = fractional_extract(node)
            if replacement is not node:
                if node is tree:
                    tree = replacement
                else:
                    node.replace(replacement)
    return tree


def width_bucket(node: exp.WidthBucket) -> exp.Expression:
    """PostgreSQL ``WIDTH_BUCKET(x, lo, hi, n)``; leader-node only on Redshift.

    Below the range is 0, at or above it is n + 1; a descending range
    (lo > hi) counts down, as in PostgreSQL."""
    x = node.this
    lo = node.args.get("min_value")
    hi = node.args.get("max_value")
    n = node.args.get("num_buckets")
    if lo is None or hi is None or n is None:
        _refuse("this form of WIDTH_BUCKET", "Pass a value, a low and a high bound, and a bucket count.")
    # The lowering compares and subtracts each argument several times.
    for operand in (x, lo, hi, n):
        _evaluate_once(operand, "WIDTH_BUCKET")

    from shared.redshift_numeric import _shape, decimal_type, numeric_type

    def text(value: exp.Expression) -> exp.Cast:
        return _cast(_paren(value), "VARCHAR")

    def exact(value: exp.Expression) -> exp.Paren:
        # An integer difference overflows near its type's limits (2147483647
        # - -2147483647). The DECIMAL of the integer's own digits is how
        # Redshift already types it in DECIMAL arithmetic, without overflow.
        dtype = numeric_type(value)
        shape = _shape(dtype) if dtype is not None and not dtype.is_type("decimal") else None
        if shape is not None:
            digits, _ = shape
            return exp.Paren(this=exp.Cast(this=_operand(value), to=decimal_type(digits, 0)))
        return _paren(value)

    def spelled(value: exp.Expression, *words: str) -> exp.In:
        # LOWER(CAST((v) AS VARCHAR)) IN (<words>)
        return exp.In(this=exp.Lower(this=text(value)), expressions=[exp.Literal.string(s) for s in words])

    def not_finite(value: exp.Expression) -> exp.In:
        return spelled(value, "infinity", "-infinity", "inf", "-inf", "nan")

    def minus(left: exp.Expression, right: exp.Expression) -> exp.Paren:
        return exp.Paren(this=exp.Sub(this=exact(left), expression=exact(right)))

    def bucket(start: exp.Expression, end: exp.Expression, below, at_or_beyond) -> exp.Case:
        # CASE WHEN (x) <below> (start) THEN 0 WHEN (x) <at_or_beyond> (end) THEN (n) + 1
        # ELSE CAST(FLOOR(<distance from start> * CAST((n) AS DECIMAL(10,0))
        #      / <range width>) AS INT) + 1 END; the differences keep the written order
        ascending = below is exp.LT
        offset = minus(x, start) if ascending else minus(start, x)
        width = minus(end, start) if ascending else minus(start, end)
        scaled = exp.Div(
            this=exp.Mul(this=offset, expression=exp.Cast(this=_paren(n), to=decimal_type(10, 0))),
            expression=width, typed=True, safe=False,
        )
        return exp.Case(
            ifs=[exp.If(this=below(this=_paren(x), expression=_paren(start)), true=_number(0)),
                 exp.If(this=at_or_beyond(this=_paren(x), expression=_paren(end)),
                        true=exp.Add(this=_paren(n), expression=_number(1)))],
            default=exp.Add(this=_cast(exp.Floor(this=scaled), "INT"), expression=_number(1)),
        )

    message = exp.Literal.string("width bucket invalid arguments: ")
    for value in (x, lo, hi, n):
        message = exp.DPipe(this=message, expression=text(value), safe=True)
    invalid = _any_of(
        exp.LTE(this=_paren(n), expression=_number(0)),
        exp.NEQ(this=_paren(n), expression=exp.Floor(this=_operand(n))),
        exp.GT(this=_paren(n), expression=_number(2147483647)),
        exp.EQ(this=_paren(lo), expression=_paren(hi)),
        # An infinite operand has a bucket; a NaN operand is an error.
        spelled(x, "nan"),
        not_finite(lo),
        not_finite(hi),
    )
    return exp.Case(
        ifs=[
            exp.If(this=_any_of(*(exp.Is(this=_paren(v), expression=exp.Null()) for v in (x, lo, hi, n))),
                   true=exp.Null()),
            exp.If(this=invalid, true=_cast(message, "INT")),
            exp.If(this=exp.LT(this=_paren(lo), expression=_paren(hi)), true=bucket(lo, hi, exp.LT, exp.GTE)),
        ],
        default=bucket(lo, hi, exp.GT, exp.LTE),
    )
