"""PostgreSQL ``x op ANY|SOME|ALL (<literal array>)`` for sources without arrays.

Shared by the Redshift and Snowflake render-boundary rewrites. A literal array
becomes an AND / OR chain of comparisons, which has the same NULL behaviour.
The chain repeats the scalar and may skip later comparisons, so it is built
only when that cannot change a value or hide an error: the scalar must be
stable, and every element and every constant scalar is converted here,
exactly and in PostgreSQL's evaluation order, so no source conversion can
round differently or be skipped. The comparison itself must be one PostgreSQL resolves: a scalar of
another type family, or a text literal the element type cannot read, is
refused, as PostgreSQL rejects it. An empty typed array has PostgreSQL's
vacuous result once the operand and the casts are proven valid; that value
is placed in the target SQL by ``constant_keys.place_constant_keys``.
"""
from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext

from sqlglot import exp

from shared.semantic.mathematical_functions import stable_expression

_NUMERIC = ("smallint", "int", "bigint", "decimal", "float", "double", "real")
_TEXT = ("text", "varchar", "char")
_INTEGER_RANGES = {"smallint": 2**15, "int": 2**31, "bigint": 2**63}
_RANGE_ERRORS = {"smallint": "smallint out of range", "int": "integer out of range", "bigint": "bigint out of range"}
# Types whose conversions are proven here. REAL (single precision) and
# blank-padded CHAR need their own proof; parameterised types validate and
# apply modifiers.
_CONVERTED = ("smallint", "int", "bigint", "decimal", "double", "text", "varchar")
# Scalar forms the element evaluator computes without the source.
_CONSTANT = (exp.Literal, exp.Neg, exp.Cast, exp.Paren, exp.Null, exp.DataType, exp.DataTypeParam)
_RANK = {"smallint": 0, "int": 1, "bigint": 2, "decimal": 3, "double": 4}
_DOUBLE_MAX = Decimal("1.7976931348623157e308")
_DOUBLE_MIN_NORMAL = Decimal("2.2250738585072014e-308")
# Literal numbers are written out digit by digit; wider ones are refused.
_MAX_EXPONENT = 1000
# PostgreSQL's integer and numeric input syntax, ASCII digits only. Other
# spellings it accepts (hexadecimal, underscores, NaN, Infinity) are refused.
_INTEGER_INPUT = re.compile(r"[ \t\n\r\f\v]*[+-]?[0-9]+[ \t\n\r\f\v]*")
_NUMERIC_INPUT = re.compile(r"[ \t\n\r\f\v]*[+-]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][+-]?[0-9]+)?[ \t\n\r\f\v]*")


def _name(dtype: exp.DataType) -> str | None:
    return next((name for name in (*_CONVERTED, "float", "real", "char") if dtype.is_type(name)), None)


def _family(dtype: exp.DataType | None) -> str | None:
    if dtype is None:
        return None
    if dtype.is_type(*_NUMERIC):
        return "numeric"
    return "text" if dtype.is_type(*_TEXT) else None


def _valid_declaration(dtype: exp.DataType) -> bool:
    """A numeric or text type declaration PostgreSQL accepts."""
    if not dtype.expressions:
        return _family(dtype) is not None
    params = [p.this for p in dtype.expressions if isinstance(p, exp.DataTypeParam)]
    if len(params) != len(dtype.expressions) or not all(
            isinstance(p, exp.Literal) and not p.is_string and p.is_int for p in params):
        return False
    values = [int(p.this) for p in params]
    if dtype.is_type("decimal"):
        return 1 <= values[0] <= 1000 and (len(values) == 1 or (len(values) == 2 and 0 <= values[1] <= values[0]))
    return dtype.is_type("varchar", "char") and len(values) == 1 and 1 <= values[0] <= 10485760


class _Value:
    """An element after its conversions: a number, a text, a NULL, a column,
    an opaque value of another type (a DATE literal, TRUE) or a column of
    unknown type ("untyped"); the last two are kept as written."""

    def __init__(self, kind: str, dtype: str | None, value=None, datatype: exp.DataType | None = None):
        self.kind, self.dtype, self.value, self.datatype = kind, dtype, value, datatype


def _integer(number: Decimal, name: str) -> Decimal | None:
    """PostgreSQL numeric -> integer: half away from zero, then range."""
    bound = _INTEGER_RANGES[name]
    if not number.is_finite() or number.adjusted() > 19:
        return None
    with localcontext() as context:
        # Sized to the input (at most 20 integer digits after the check
        # above), so the active context can neither round nor raise here.
        context.prec = 24
        try:
            number = number.quantize(Decimal(1), rounding=ROUND_HALF_UP)
        except InvalidOperation:
            return None
    return number if -bound <= number < bound else None


def _convert(value: _Value, name: str, unproven) -> _Value:
    """One PostgreSQL cast of an element value to ``name``."""
    if value.kind == "null":
        return _Value("null", name)
    if value.kind == "untyped":
        unproven()
    if value.kind == "opaque" or name not in _CONVERTED:
        if value.dtype != name:
            unproven()
        return value
    if value.kind == "column":
        rank = _RANK.get(name)
        widening = (value.dtype in ("text", "varchar") and name in ("text", "varchar")) or (
            rank is not None and value.dtype in _RANK and _RANK[value.dtype] <= rank and value.dtype != "double")
        if not widening and value.dtype != name:
            unproven()
        return _Value("column", name, value.value)
    if value.kind in ("unknown", "text"):
        if name in ("text", "varchar"):
            return _Value("text", name, value.value)
        if value.kind == "text":
            unproven()  # text -> number casts need their own proof
        pattern = _INTEGER_INPUT if name in _INTEGER_RANGES else _NUMERIC_INPUT
        if not pattern.fullmatch(value.value):
            unproven()  # PostgreSQL raises "invalid input syntax"
        value = _Value("number", "decimal", _number(value.value.strip(" \t\n\r\f\v"), unproven))
    if value.kind != "number" or name in ("text", "varchar"):
        unproven()
    number = value.value
    if value.dtype == "double" and name != "double":
        unproven()  # a later cast of a binary64 value needs its own proof
    if name in _INTEGER_RANGES:
        number = _integer(number, name)
        if number is None:
            unproven()  # PostgreSQL raises "out of range"
    elif name == "double":
        magnitude = number.copy_abs()
        if magnitude > _DOUBLE_MAX or (magnitude and magnitude < _DOUBLE_MIN_NORMAL):
            unproven()
    return _Value("number", name, number)


def _evaluate(node: exp.Expression, unproven, evaluated) -> _Value:
    """An element's own value, its casts and signs applied inside out.

    ``evaluated()`` refuses an element that needs evaluation (``1/0``): the
    chain may skip its comparison and so hide PostgreSQL's error."""
    node = node.unnest()
    if isinstance(node, exp.Null):
        return _Value("null", None)
    if isinstance(node, exp.Literal) and node.is_string:
        return _Value("unknown", None, node.this)
    if isinstance(node, exp.Literal):
        return _literal(node.this, node.is_int, unproven)
    if isinstance(node, exp.Neg):
        operand, negative = node.this.unnest(), True
        while isinstance(operand, exp.Neg):
            operand, negative = operand.this.unnest(), not negative
        if isinstance(operand, exp.Literal) and not operand.is_string:
            # PostgreSQL's parser folds every sign into the constant
            # (-2147483648 is an INTEGER, - -2147483648 a BIGINT), so only
            # the signed value is typed.
            return _literal(("-" if negative else "") + operand.this, operand.is_int, unproven)
        value = _evaluate(node.this, unproven, evaluated)
        if value.kind == "null" and value.dtype in _RANK:
            return value
        if value.kind != "number":
            unproven()
        # Exact: unary minus on a Decimal would round to the active context.
        number = value.value.copy_negate()
        if value.dtype in _INTEGER_RANGES and not -_INTEGER_RANGES[value.dtype] <= number < _INTEGER_RANGES[value.dtype]:
            unproven()  # PostgreSQL raises "integer out of range"
        return _Value("number", value.dtype, number)
    if isinstance(node, exp.Cast):
        name = _name(node.to)
        if not node.to.expressions and name in _CONVERTED:
            return _convert(_evaluate(node.this, unproven, evaluated), name, unproven)
        if node.to.expressions and name in ("decimal", "varchar"):
            if not _valid_declaration(node.to):
                unproven()
            return _modified(_convert(_evaluate(node.this, unproven, evaluated), name, unproven), node.to, unproven)
        if not isinstance(node.this.unnest(), (exp.Literal, exp.Null)):
            evaluated()
        if _family(node.to) is not None and (node.to.expressions or name not in ("real", "float", "char")):
            unproven()  # a numeric or text modifier can raise an error the chain may skip
        # Another type (DATE, REAL): compared as written, never converted.
        return _Value("opaque", node.to.sql("postgres"), node, node.to)
    if isinstance(node, exp.Boolean):
        return _Value("opaque", "BOOLEAN", node, exp.DataType.build("boolean"))
    if isinstance(node, exp.Column):
        if _untyped(node):
            return _Value("untyped", None, node)
        name = _name(node.type)
        if name in _CONVERTED:
            return _Value("column", name, node)
        return _Value("opaque", node.type.sql("postgres"), node, node.type)
    evaluated()


def _literal(text: str, integer: bool, unproven) -> _Value:
    """A numeric constant typed as PostgreSQL types it: INTEGER, BIGINT, NUMERIC."""
    number = _number(text, unproven)
    dtype = "decimal"
    if integer:
        dtype = next((n for n in ("int", "bigint") if -_INTEGER_RANGES[n] <= number < _INTEGER_RANGES[n]), "decimal")
    return _Value("number", dtype, number)


def _modified(value: _Value, dtype: exp.DataType, unproven) -> _Value:
    """PostgreSQL's NUMERIC(p, s) or VARCHAR(n) modifier on a converted value:
    the scale rounds half away from zero and an overflowing precision is an
    error; an explicit VARCHAR(n) cast keeps the first n characters."""
    params = [int(p.this.this) for p in dtype.expressions]
    if value.kind == "null":
        return value
    if value.kind == "text":
        return _Value("text", value.dtype, value.value[:params[0]])
    if value.kind != "number":
        unproven()  # a column needs the source's own modifier rules
    precision, scale = params[0], params[1] if len(params) > 1 else 0
    with localcontext() as context:
        context.prec = _MAX_EXPONENT * 3
        number = value.value.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
    if number and number.adjusted() >= precision - scale:
        unproven()  # PostgreSQL raises "numeric field overflow"
    return _Value("number", "decimal", number)


def _number(text: str, unproven) -> Decimal:
    number = Decimal(text)
    if not number.is_finite() or abs(number.adjusted()) > _MAX_EXPONENT:
        unproven()
    return number


def _untyped(node: exp.Expression) -> bool:
    """No declared type reached the rewrite (no schema for this column)."""
    return node.type is None or node.type.is_type("unknown")


def _common_type(values: list[_Value], unproven) -> str | None:
    """PostgreSQL's ARRAY[...] element type: text for untyped literals only,
    None when only columns of unknown type could decide it."""
    names = {v.dtype for v in values if v.kind != "unknown" and v.dtype is not None}
    if not names:
        return None if any(v.kind == "untyped" for v in values) else "text"
    if names <= {"text", "varchar"}:
        return "varchar" if names == {"varchar"} else "text"
    if names <= set(_RANK):
        return max(names, key=_RANK.__getitem__)
    if len(names) == 1 and not any(v.kind == "unknown" for v in values):
        return names.pop()  # one other type, as written
    unproven()  # no common type proven here (PostgreSQL may reject it)


def _emit(value: _Value, element_type: exp.DataType) -> exp.Expression:
    floating = value.dtype == "double"
    if value.kind == "null":
        # An untyped NULL takes the text type from the comparison.
        return exp.Null() if _family(element_type) == "text" else exp.Cast(this=exp.Null(), to=element_type.copy())
    if value.kind == "text":
        return exp.Literal.string(value.value)
    if value.kind in ("opaque", "untyped"):
        return value.value.copy()
    if value.kind == "column":
        node = value.value.copy()
        return exp.Cast(this=node, to=element_type.copy()) if floating else node
    # format(..., "f") writes every digit and does not use the context.
    literal = exp.Literal.number(format(value.value, "f"))
    return exp.Cast(this=literal, to=element_type.copy()) if floating else literal


def _elements(items: list, array_types: list, refuse) -> tuple[list, exp.DataType | None]:
    """Element values after PostgreSQL's element casts, the array's common
    type and the array casts (innermost first); columns take only widening
    casts, which cannot fail or change the comparison. Without a cast or any
    known element type (columns without a schema) the elements and the
    element type (None) are left as written."""

    def unproven() -> None:
        refuse("array comparisons with unproven array element conversions",
               "Write the array elements in the element type without an array cast.")

    def evaluated() -> None:
        refuse("array comparisons with evaluated array elements", "Use literal or column array elements.")

    values = [_evaluate(item, unproven, evaluated) for item in items]
    common = _common_type(values, unproven)
    if common is None and not array_types:
        return [item.copy() for item in items], None
    values = [value if value.kind == "untyped" and not array_types else _convert(value, common or "text", unproven)
              for value in values]
    for dtype in reversed(array_types):
        name = _name(dtype) if not dtype.expressions else None
        if name not in _CONVERTED:
            unproven()
        values = [_convert(value, name, unproven) for value in values]
    if array_types:
        element_type = array_types[0]
    elif common in _CONVERTED:
        element_type = exp.DataType.build(common)
    else:
        element_type = next(v.datatype for v in values if v.datatype is not None)
    return [_emit(value, element_type) for value in values], element_type


def _scalar(scalar: exp.Expression, element_type: exp.DataType | None, fail, *,
            evaluated: bool, typed: bool = True) -> exp.Expression:
    """The scalar PostgreSQL compares with the elements, or ``fail()``.

    PostgreSQL resolves an untyped text literal to the element type and
    rejects a comparison across the numeric and text families. An empty
    array never evaluates the scalar, so only forms that cannot raise an
    error are admitted then (``evaluated`` False). Without an array cast
    (``typed`` False) a scalar of unknown type is compared as written."""
    from shared.redshift_numeric import numeric_type

    family = _family(element_type)
    name = _name(element_type) if element_type is not None else None
    value = scalar.unnest()
    if isinstance(value, exp.Null) or (family is None and evaluated):
        # Another element type (DATE, BOOLEAN) is compared as written.
        return scalar.copy()
    if isinstance(value, exp.Cast) and isinstance(value.this.unnest(), exp.Null):
        if _valid_declaration(value.to) and _family(value.to) == family:
            return scalar.copy()
        fail()
    if isinstance(value, exp.Literal) and value.is_string:
        if family == "text":
            return scalar.copy()
        if family != "numeric" or name not in _CONVERTED:
            fail()
        converted = _convert(_Value("unknown", None, value.this), name, fail)
        return _emit(converted, element_type)
    if all(isinstance(n, _CONSTANT) for n in value.walk()):
        # Literals, casts and signs: the element evaluator proves every
        # conversion as PostgreSQL makes it, and the value it proves is sent.
        constant = _evaluate(value, fail, fail)
        if constant.kind == "null":
            known = "numeric" if constant.dtype in _RANK else "text" if constant.dtype in _TEXT else None
        else:
            known = "numeric" if constant.kind == "number" else (
                "text" if constant.kind == "text" else _family(constant.datatype))
        if known != family:
            fail()
        if constant.kind == "text" or (constant.kind == "number" and constant.dtype != "double"):
            return _emit(constant, element_type)
        return scalar.copy()
    inner = value
    while isinstance(inner, exp.Neg):
        inner = inner.this.unnest()
    # A negation keeps its operand's family (``-x::numeric`` negates a cast).
    if isinstance(inner, exp.Column):
        known = _family(inner.type)
        if inner is not value and not evaluated and _name(inner.type) in _INTEGER_RANGES:
            fail()  # negating the integer minimum raises an error folding would skip
    elif evaluated:
        known = "numeric" if numeric_type(inner) is not None else _family(inner.type)
    else:
        fail()
    if known is None and evaluated and not typed and (_untyped(inner) or not isinstance(inner, exp.Column)):
        return scalar.copy()
    if known != family:
        fail()
    return scalar.copy()


def _value_type(node: exp.Expression) -> str | None:
    """The PostgreSQL type name of a scalar's value, when it is declared."""
    node = node.unnest()
    if isinstance(node, exp.Neg):
        return _value_type(node.this)
    if isinstance(node, exp.Cast):
        return _name(node.to)
    return None if _untyped(node) else _name(node.type)


def _within_range(value: exp.Expression, name: str) -> exp.Expression:
    """``value`` where it fits PostgreSQL's ``name`` range, else its error."""
    from shared.sqlglot_postgres_functions import row_dependent_error

    bound = _INTEGER_RANGES[name]
    error = row_dependent_error(value, exp.Literal.string(_RANGE_ERRORS[name]), name.upper())
    outside = exp.or_(exp.LT(this=value.copy(), expression=exp.Literal.number(-bound)),
                      exp.GTE(this=value.copy(), expression=exp.Literal.number(bound)))
    return exp.Case(ifs=[exp.If(this=outside, true=error)], default=value.copy())


def _range_kept(node: exp.Expression, refuse) -> str | None:
    """The integer type whose PostgreSQL range ``node`` must keep, if any."""
    operand = node.this if isinstance(node, (exp.Neg, exp.Cast)) else None
    if operand is None or isinstance(operand.unnest(), (exp.Literal, exp.Null)):
        return None  # literal operands are proven by the element evaluator
    source = _value_type(operand)
    if isinstance(node, exp.Neg):
        return source if source in _INTEGER_RANGES else None
    target = _name(node.to)
    if target not in _INTEGER_RANGES or (
            source in _INTEGER_RANGES and _INTEGER_RANGES[source] <= _INTEGER_RANGES[target]):
        return None
    if source not in (*_INTEGER_RANGES, "decimal"):
        # Floating point rounds half to even and text needs PostgreSQL's
        # integer input syntax; neither conversion is proven on the source.
        refuse("array comparisons with an unproven integer conversion of a scalar",
               "Cast an integer or exact decimal value to the integer type.")
    return target  # exact decimals round half away from zero on both


def _integer_ranges_kept(scalar: exp.Expression, refuse) -> exp.Expression:
    """The scalar with PostgreSQL's SMALLINT, INTEGER and BIGINT range errors
    on a source whose integer types are one wider type (Snowflake's are all
    NUMBER(38, 0)): every narrowing cast of a column value and negation of a
    typed integer in it raises where PostgreSQL raises, instead of comparing.
    A subquery is left to the source, as anywhere else in the query."""
    scalar = scalar.copy()
    # Decided on the declared types first, then wrapped innermost first.
    kept = [(node, name) for node in scalar.walk(prune=lambda n: isinstance(n, exp.Select))
            if not isinstance(node, exp.Select) and (name := _range_kept(node, refuse)) is not None]
    for node, name in reversed(kept):
        checked = _within_range(node, name)
        if node is scalar:
            return checked
        node.replace(checked)
    return scalar


def quantified_array_to_chain(node: exp.Expression, *, refuse, text_comparison=None,
                              integer_ranges: bool = False) -> exp.Expression:
    """``x op ALL|ANY|SOME (ARRAY[...])`` -> an AND / OR comparison chain.

    Redshift and Snowflake accept neither form ("op ANY/ALL (array) requires
    array"). ``refuse(what, instead)`` raises the caller's dialect error;
    ``text_comparison(comparison)`` gives the source's form of one text
    comparison with PostgreSQL's result, when the source's own differs;
    ``integer_ranges`` keeps PostgreSQL's integer range errors in the scalar
    for a source whose integer types share one wider range."""
    quantified = node.expression
    if isinstance(quantified, (exp.All, exp.Any)):
        word = "ALL" if isinstance(quantified, exp.All) else "ANY"
        inner = quantified.this
    elif isinstance(quantified, exp.Anonymous) and quantified.name.upper() in ("ALL", "ANY", "SOME"):
        word = quantified.name.upper()
        inner = quantified.expressions[0] if quantified.expressions else None
    else:
        return node
    # Outermost cast first: array_types[0] is the comparison's element type.
    array_types = []
    while isinstance(inner, exp.Paren) or (isinstance(inner, exp.Cast) and inner.to.is_type("array")):
        if isinstance(inner, exp.Cast):
            array_types.extend(inner.to.expressions)
        inner = inner.this
    text_form = bool(array_types) and isinstance(inner, exp.Literal) and inner.is_string
    if text_form and inner.this.strip() != "{}":
        # No exact reader of PostgreSQL's array text (quoting, escapes, NULL)
        # exists here; refuse instead of guessing its elements.
        refuse("array comparisons with a text-form array literal",
               "Write the elements as ARRAY[...] with an array cast.")
    if not isinstance(inner, exp.Array) and not text_form:
        return node
    items = [] if text_form else inner.expressions
    if not items:
        return _empty_result(node, word, array_types, refuse)
    # The chain evaluates the scalar once per element and may stop early.
    if not stable_expression(node.this):
        refuse("array comparisons with a volatile or unknown scalar function",
               "Compare a stable expression, or compute the value once in a subquery.")
    elements, element_type = _elements(items, array_types, refuse)

    def incomparable() -> None:
        refuse("array comparisons without a proven comparable scalar type",
               "Cast the scalar to the element type to preserve PostgreSQL type validation.")

    scalar = _scalar(node.this, element_type, incomparable, evaluated=True, typed=bool(array_types))
    if integer_ranges:
        scalar = _integer_ranges_kept(scalar, refuse)
    if element_type is not None and element_type.is_type("double") and not (
            isinstance(scalar, exp.Cast) and scalar.to.is_type("double")):
        scalar = exp.Cast(this=scalar, to=element_type.copy())
    comparisons = [type(node)(this=scalar.copy(), expression=element) for element in elements]
    if text_comparison is not None and _family(element_type) == "text":
        comparisons = [text_comparison(comparison) for comparison in comparisons]
    joined = comparisons[0]
    for comparison in comparisons[1:]:
        joined = (exp.And if word == "ALL" else exp.Or)(this=joined, expression=comparison)
    return exp.Paren(this=joined)


def _type_validation(refuse) -> None:
    refuse("empty-array comparisons with an evaluated scalar operand",
           "Use a source with native array comparisons to preserve scalar evaluation and type validation.")


def _empty_result(node: exp.Expression, word: str, array_types: list, refuse) -> exp.Expression:
    """PostgreSQL: ALL over an empty array is TRUE and ANY/SOME is FALSE, even
    for a NULL operand. Removing the comparison must not remove an error."""
    # Numeric/text array casts are defined by PostgreSQL, even for empty
    # arrays. Other chains need proof before their validation may be removed
    # (e.g. DATE[] -> INT[] is invalid). Parameterised types also validate
    # their modifiers (VARCHAR(0), NUMERIC(0,0)).
    if not array_types or not all(not t.expressions and t.is_type(*_NUMERIC, *_TEXT) for t in array_types):
        _type_validation(refuse)
    _scalar(node.this, array_types[0], lambda: _type_validation(refuse), evaluated=False)
    result = exp.Boolean(this=word == "ALL")
    operand = node.this.unnest()
    while isinstance(operand, exp.Neg):
        operand = operand.this.unnest()
    if isinstance(operand, exp.Column):
        # The comparison's own column keeps it a per-row value: it may be the
        # only column of a GROUP BY or window ORDER BY key, where a constant
        # is refused (CASE WHEN col IS NULL THEN v ELSE v END).
        return exp.Case(ifs=[exp.If(this=exp.Is(this=operand.copy(), expression=exp.Null()),
                                    true=result.copy())], default=result)
    return result
