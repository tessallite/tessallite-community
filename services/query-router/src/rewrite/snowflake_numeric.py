"""Numeric value contracts at the canonical-to-Snowflake SQLGlot boundary."""
from __future__ import annotations

from sqlglot import exp

from src.ir.logical_query import SemanticBindingError


def _refuse(detail: str) -> None:
    raise SemanticBindingError(f"Snowflake cannot preserve {detail}.")


def validate_float_precision(tree: exp.Expression) -> None:
    """Snowflake FLOAT is binary64, regardless of its precision modifier."""
    for dtype in tree.find_all(exp.DataType):
        if dtype.is_type("real", "float"):
            _refuse("PostgreSQL single-precision REAL/FLOAT4 rounding")
        if dtype.is_type("double") and dtype.expressions:
            precision = dtype.expressions[0].this
            if (not isinstance(precision, exp.Literal) or not precision.is_int
                    or not 25 <= int(precision.this) <= 53):
                _refuse("PostgreSQL FLOAT precision outside the binary64 range 25..53")
            dtype.set("expressions", [])


def _family(value: exp.Expression) -> str | None:
    if isinstance(value.unnest(), exp.Null):
        return None
    return _type_family(value.type)


def _type_family(dtype: exp.DataType | None) -> str:
    if dtype is None or dtype.is_type("unknown"):
        _refuse("array comparisons without proven scalar and element types")
    if dtype.is_type("smallint", "int", "bigint", "decimal", "float", "double", "real"):
        return "numeric"
    if dtype.is_type("text", "varchar", "char"):
        return "text"
    if dtype.is_type("boolean", "date", "timestamp", "timestamptz", "time", "timetz"):
        return dtype.this.value
    _refuse("array comparisons for these declared element types")


def validate_array_coercion(scalar: exp.Expression, array: exp.Array,
                            element_type: exp.DataType | None = None) -> None:
    """Keep the array's common type validation before expanding ANY/ALL.

    ``element_type`` is the element type of an array cast around ``array``:
    the scalar is compared with that type, not with the elements' own."""
    from shared.sqlglot_compat import _intrinsic_exact_decimal_value, postgres_text_literal

    for expression in (scalar, *array.expressions):
        for cast in expression.find_all(exp.Cast):
            if not cast.to.is_type("smallint", "int", "bigint", "decimal", "float", "double", "real"):
                continue
            literal = postgres_text_literal(cast.this)
            if ((isinstance(literal, exp.Literal) and literal.is_string)
                    or cast.this.type is not None and cast.this.type.is_type("text", "varchar", "char")):
                # The existing exact-decimal owner proves this one conversion.
                # Other string casts can round here where PostgreSQL rejects.
                if _intrinsic_exact_decimal_value(cast) is None:
                    _refuse("array comparisons with unproven text-to-numeric conversions")
    if element_type is not None:
        families = {_type_family(element_type)}
    else:
        families = {_family(item) for item in array.expressions} - {None}
    # PostgreSQL resolves an all-unknown-NULL array to TEXT, not to the scalar.
    family = next(iter(families)) if len(families) == 1 else "text" if not families else None
    scalar_family = _family(scalar)
    if family is None or scalar_family is not None and scalar_family != family:
        _refuse("array comparisons with mixed scalar or element type families")


def fractional_random() -> exp.Expression:
    """One signed 64-bit draw becomes a binary64 fraction in [0, 1).

    Keep the bucket calculation exact until its 53 significant bits fit in a
    double. Converting the signed draw to double first can round up to 1.
    """
    shifted = exp.Paren(this=exp.Add(
        this=exp.Anonymous(this="RANDOM"), expression=exp.Literal.number(2 ** 63),
    ))
    bucket = exp.Floor(this=exp.Div(
        this=shifted, expression=exp.Literal.number(2 ** 11), typed=False,
    ))
    return exp.Div(
        this=exp.Cast(this=bucket, to=exp.DataType.build("DOUBLE")),
        expression=exp.Literal.number(2 ** 53), typed=False,
    )
