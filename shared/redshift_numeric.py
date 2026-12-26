"""Redshift numeric expression types for AVG widening and bucket arithmetic.

SQLGlot's generic annotations do not describe Redshift DECIMAL arithmetic or
numeric functions. Resolve those nodes from their operands before trusting a
leaf annotation. Unsupported expressions have no proven type and fail closed.
"""
from __future__ import annotations

from decimal import Decimal

from sqlglot import exp

from shared.semantic.binding_errors import SemanticBindingError


class AverageInputNotRepresentable(SemanticBindingError):
    """Redshift cannot represent an AVG operand without changing its result."""


# Digits an AVG operand keeps free for the sum of its rows: a billion rows at
# the largest value of the input's type.
_SUM_DIGITS = 9
# Decimals an average keeps beyond its input's own, when they fit, even where
# they leave the sum fewer free digits.
_AVERAGE_DECIMALS = 4


def _widened_scale(
    precision: int, scale: int, *, integral_digits: int | None = None,
    previously_widened: bool = False,
) -> int | None:
    """Scale of the governed Redshift AVG operand, or None if it cannot fit.

    Redshift adds the operands in the operand's own type, so the 38 digits hold
    the input's whole digits, the growth of the sum, and the fraction.
    """
    integral = integral_digits if integral_digits is not None else precision - scale
    largest = min(37, 38 - integral)
    if largest < scale or (largest == scale and not previously_widened):
        return None
    if previously_widened:
        return scale
    return max(38 - integral - _SUM_DIGITS, min(scale + _AVERAGE_DECIMALS, largest))


def _shape(dtype: exp.DataType) -> tuple[int, int] | None:
    """Declared Redshift integer or DECIMAL precision and scale."""
    precision = {"SMALLINT": 5, "INT": 10, "BIGINT": 19}.get(dtype.this.value)
    if precision is not None:
        return precision, 0
    if dtype.is_type("decimal") and len(dtype.expressions) in (1, 2):
        # DECIMAL(p) declares scale 0; a DECIMAL without precision stays unknown.
        try:
            params = [int(param.this.this) for param in dtype.expressions]
        except (AttributeError, TypeError, ValueError):
            return None
        precision = params[0]
        scale = params[1] if len(params) == 2 else 0
        if 1 <= precision <= 38 and 0 <= scale <= precision:
            return precision, scale
    return None


def decimal_type(precision: int, scale: int) -> exp.DataType:
    """``DECIMAL(precision,scale)`` as a node, the tree the type text parses to."""
    return exp.DataType(
        this=exp.DataType.Type.DECIMAL, nested=False,
        expressions=[exp.DataTypeParam(this=exp.Literal.number(n)) for n in (precision, scale)],
    )


def _decimal(precision: int, scale: int) -> exp.DataType | None:
    if 1 <= precision <= 38 and 0 <= scale <= precision:
        return decimal_type(precision, scale)
    return None


def _floating(dtype: exp.DataType) -> bool:
    return dtype.is_type("float", "double", "real")


def _combine(types: list[exp.DataType | None]) -> exp.DataType | None:
    if not types or any(t is None for t in types):
        return None
    if any(_floating(t) for t in types):
        return exp.DataType.build("DOUBLE")
    shapes = [_shape(t) for t in types]
    if any(s is None for s in shapes):
        return None
    if all(not t.is_type("decimal") for t in types):
        return max(types, key=lambda t: _shape(t)[0]).copy()
    scale = max(s for _, s in shapes)
    integral = max(p - s for p, s in shapes)
    # An unrestricted full-width decimal branch must not borrow another
    # branch's AVG proof to bypass the no-fractional-headroom guard.
    reusable_range = all("redshift_avg_integral_digits" in t.meta or p < 38
                         for t, (p, _) in zip(types, shapes))
    if not reusable_range or not any("redshift_avg_integral_digits" in t.meta for t in types):
        return _decimal(integral + scale, scale)
    # An average's free digits hold no value: its input's range counts.
    bound = max(t.meta.get("redshift_avg_integral_digits", p - s)
                for t, (p, s) in zip(types, shapes))
    result = _decimal(min(38, integral + scale), scale) if bound + scale <= 38 else None
    if result is not None:
        result.meta["redshift_avg_integral_digits"] = bound
    return result


def numeric_type(value: exp.Expression) -> exp.DataType | None:
    """Return a proven Redshift numeric type, including full expression range."""
    if isinstance(value, (exp.Paren, exp.Neg, exp.Window)):
        return numeric_type(value.this)
    if isinstance(value, exp.Cast):
        dtype = value.to
        return dtype if _floating(dtype) or _shape(dtype) is not None else None
    if isinstance(value, exp.Column):
        dtype = value.type
        return dtype if dtype is not None and (_floating(dtype) or _shape(dtype) is not None) else None
    if isinstance(value, exp.Literal) and not value.is_string:
        # SQLGlot labels even BIGINT-sized literals INT (Bug-12712).
        number = Decimal(value.this)
        if value.is_int:
            n = int(value.this)
            if -(2**31) <= n < 2**31:
                return exp.DataType.build("INT")
            if -(2**63) <= n < 2**63:
                return exp.DataType.build("BIGINT")
        scale = max(0, -number.as_tuple().exponent)
        return _decimal(max(1, scale, number.adjusted() + 1 + scale), scale)
    if isinstance(value, exp.Length):
        return exp.DataType.build("INT")
    if isinstance(value, exp.Extract):
        # Redshift EXTRACT returns INTEGER except for TIMESTAMPTZ, whose
        # result is DOUBLE PRECISION. Do not trust PostgreSQL's NUMERIC type.
        source_type = value.expression.type
        if source_type is not None:
            if source_type.is_type("timestamptz"):
                return exp.DataType.build("DOUBLE")
            if source_type.is_type("timestamp", "time", "timetz", "interval"):
                return exp.DataType.build("INT")
        return None
    if isinstance(value, exp.Count):
        return exp.DataType.build("BIGINT")
    from shared.aggregate_stats import stat_type_for_sqlglot_key

    if isinstance(value, exp.AggFunc) and stat_type_for_sqlglot_key(value.key):
        return exp.DataType.build("DOUBLE PRECISION")
    if isinstance(value, (exp.Avg, exp.Sum, exp.Min, exp.Max)):
        operand = value.this.expressions[0] if isinstance(value.this, exp.Distinct) else value.this
        if isinstance(value, exp.Avg):
            return _avg_input_type(operand)
        dtype = numeric_type(operand)
        if dtype is None or isinstance(value, (exp.Min, exp.Max)):
            return dtype
        if _floating(dtype):
            return exp.DataType.build("DOUBLE")
        # SUM has no input-sized value bound: integer sums return BIGINT;
        # decimal sums return DECIMAL(38,s), including grouped/window sums.
        shape = _shape(dtype)
        return _decimal(38, shape[1]) if dtype.is_type("decimal") else exp.DataType.build("BIGINT")
    if isinstance(value, (exp.Round, exp.Trunc, exp.Abs, exp.Floor, exp.Ceil)):
        # These Redshift functions retain the argument's numeric type. ROUND
        # is incorrectly annotated DOUBLE by SQLGlot (Bug-12711).
        dtype = numeric_type(value.this)
        if dtype is not None and isinstance(value, (exp.Round, exp.Floor, exp.Ceil)):
            # Rounding can carry into another integral digit. A projected
            # AVG's tighter range does not prove a bound for that new value.
            dtype = dtype.copy()
            dtype.meta.pop("redshift_avg_integral_digits", None)
        return dtype
    if isinstance(value, exp.Sign):
        dtype = numeric_type(value.this)
        return _decimal(1, 0) if dtype is not None and dtype.is_type("decimal") else dtype
    if isinstance(value, exp.Nullif):
        return numeric_type(value.this)
    if isinstance(value, (exp.Greatest, exp.Least)):
        return _combine([numeric_type(b) for b in [value.this, *value.expressions]
                         if not isinstance(b, exp.Null)])
    if isinstance(value, exp.Func) and value.sql_name() in {
        "SQRT", "CBRT", "EXP", "LN", "LOG", "LOG10", "POWER", "ACOS", "ASIN",
        "ATAN", "ATAN2", "COS", "COT", "DEGREES", "RADIANS", "SIN", "TAN", "PI", "RAND",
    }:
        # These functions return DOUBLE PRECISION, independent of the numeric
        # input type. Do not reject previously supported floating averages.
        return exp.DataType.build("DOUBLE")
    if isinstance(value, exp.Case):
        branches = [i.args["true"] for i in value.args.get("ifs", [])]
        if value.args.get("default") is not None:
            branches.append(value.args["default"])
        return _combine([numeric_type(b) for b in branches if not isinstance(b, exp.Null)])
    if isinstance(value, exp.Coalesce):
        return _combine([numeric_type(b) for b in [value.this, *value.expressions]
                         if not isinstance(b, exp.Null)])
    if isinstance(value, (exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod)):
        left, right = numeric_type(value.this), numeric_type(value.expression)
        if left is None or right is None:
            return None
        if _floating(left) or _floating(right):
            return exp.DataType.build("DOUBLE")
        p1, s1 = _shape(left)
        p2, s2 = _shape(right)
        if not left.is_type("decimal") and not right.is_type("decimal"):
            return left if p1 >= p2 else right
        # https://docs.aws.amazon.com/redshift/latest/dg/r_numeric_computations201.html
        if isinstance(value, (exp.Add, exp.Sub)):
            scale = max(s1, s2)
            precision = max(p1 - s1, p2 - s2) + 1 + scale
        elif isinstance(value, exp.Mul):
            precision, scale = p1 + p2 + 1, s1 + s2
        elif isinstance(value, exp.Mod):
            scale = max(s1, s2)
            precision = min(p1 - s1, p2 - s2) + scale
        else:
            scale = max(4, s1 + p2 - s2 + 1)
            precision = p1 - s1 + s2 + scale
        # Do not invent a reduced scale for an expression whose exact range
        # exceeds Redshift's precision. A caller must cast it explicitly.
        return _decimal(precision, scale)
    return None


def _avg_input_type(value: exp.Expression) -> exp.DataType:
    dtype = numeric_type(value)
    if dtype is not None and _floating(dtype):
        return dtype
    shape = _shape(dtype) if dtype is not None else None
    if shape is None:
        raise AverageInputNotRepresentable(
            "Redshift does not support AVG without a known bounded numeric input type. "
            "Cast the input to BIGINT, DECIMAL(p,s), or DOUBLE PRECISION explicitly."
        )
    precision, scale = shape
    # An AVG's storage precision is 38, but its value remains bounded by its
    # input range. Carry that bound on the DataType through SQLGlot's scope
    # projections so AVG(derived_avg) can reuse the already widened scale.
    integral = dtype.meta.get("redshift_avg_integral_digits", precision - scale)
    widened_scale = _widened_scale(
        precision, scale, integral_digits=integral,
        previously_widened="redshift_avg_integral_digits" in dtype.meta,
    )
    if widened_scale is None:
        raise AverageInputNotRepresentable(
            "Redshift does not support AVG requiring more than 38 decimal digits. "
            "Use a source that supports the required exact numeric precision."
        )
    result = _decimal(38, widened_scale)
    result.meta["redshift_avg_integral_digits"] = integral
    return result


def annotate_numeric_types(tree: exp.Expression, schema=None) -> exp.Expression:
    """Propagate actual numeric types through subquery/CTE projections too.

    Correcting only the AVG's direct operand leaves a derived column carrying
    SQLGlot's original DOUBLE/operand-precision annotation (Bug-12711/12712).
    Use SQLGlot's annotation extension point before it resolves scope outputs.
    """
    from sqlglot.dialects import Dialect
    from sqlglot.optimizer.annotate_types import annotate_types
    from sqlglot.schema import ensure_schema

    restore = []
    if schema is not None and tree.find(exp.Avg) is not None:
        schema = ensure_schema(schema, dialect="postgres")
        restore = _bind_average_inputs(tree, schema)

    metadata = dict(Dialect.get_or_raise("postgres").EXPRESSION_METADATA)

    def annotate(annotator, node):
        if isinstance(node, exp.Literal) and node.is_string:
            dtype = exp.DataType.build("VARCHAR")
        else:
            dtype = numeric_type(node)
        annotator._set_type(node, dtype)

    for kind in (exp.Literal, exp.Round, exp.Trunc, exp.Abs, exp.Floor, exp.Ceil,
                 exp.Sign, exp.Nullif, exp.Greatest, exp.Least, exp.Case, exp.Coalesce,
                 exp.Paren, exp.Neg, exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Mod,
                 exp.Length, exp.Extract, exp.Count,
                 exp.Avg, exp.Sum, exp.Min, exp.Max, exp.Stddev, exp.StddevSamp,
                 exp.StddevPop, exp.Variance, exp.VariancePop):
        metadata[kind] = {"annotator": annotate}
    try:
        return annotate_types(tree, schema=schema, dialect="postgres", expression_metadata=metadata)
    finally:
        for node, name, value in reversed(restore):
            node.set(name, value)


def _bind_average_inputs(tree: exp.Expression, schema) -> list[tuple]:
    """Bind AVG inputs to the one relation their query reads.

    The relation is a physical table of ``schema`` or an inner query, which
    offers only the columns it projects. SQLGlot types a column by its
    qualifier and does not see through ``*``, so an inner query's own columns
    are qualified and its ``*`` is listed while the types are resolved.
    Returns those changes as ``(node, argument, original value)``; the caller
    undoes them, so the statement keeps its text.
    """
    from sqlglot.optimizer.scope import traverse_scope

    restore: list[tuple] = []
    for scope in traverse_scope(tree):  # inner queries first
        if len(scope.selected_sources) != 1:
            continue
        reference, source = next(iter(scope.selected_sources.values()))
        while isinstance(reference, exp.Query) and not reference.args.get("alias"):
            reference = reference.parent  # an inner query's name is on its parentheses
        names = _offered_columns(reference, source, schema)
        if not names:
            continue
        alias = reference.args.get("alias")
        qualifier = alias.this if alias is not None else reference.this
        if not isinstance(qualifier, exp.Identifier):
            continue
        derived = not scope.is_root and isinstance(scope.expression, exp.Select)
        projected = {id(column) for item in scope.expression.expressions
                     for column in item.find_all(exp.Column)} if derived else set()
        for column in scope.columns:
            if column.table or column.name not in names:
                continue
            if column.find_ancestor(exp.Avg):
                column.set("table", qualifier.copy())
            elif id(column) in projected:
                restore.append((column, "table", column.args.get("table")))
                column.set("table", qualifier.copy())
        if derived and any(_plain_star(item) for item in scope.expression.expressions):
            projection = scope.expression.expressions
            restore.append((scope.expression, "expressions", projection))
            scope.expression.set("expressions", [
                column for item in projection for column in (
                    [exp.Column(this=exp.to_identifier(name, quoted=True), table=qualifier.copy())
                     for name in names] if _plain_star(item) else [item]
                )
            ])
    return restore


def _plain_star(item: exp.Expression) -> bool:
    """``*`` or ``relation.*`` without a list of exceptions or replacements."""
    star = item.this if isinstance(item, exp.Column) else item
    return isinstance(star, exp.Star) and not any(star.args.values())


def _offered_columns(reference: exp.Expression, source, schema) -> list[str]:
    """Columns one relation offers by a proven, unambiguous name."""
    from sqlglot.errors import SchemaError

    alias = reference.args.get("alias")
    if alias is not None and alias.args.get("columns"):
        return []  # the alias renames the relation's columns
    if isinstance(source, exp.Table):
        try:
            return list(schema.column_names(source, dialect="postgres"))
        except SchemaError:
            return []
    query = source.expression
    parent = query.parent
    if not isinstance(query, exp.Select) or (
        isinstance(parent, exp.CTE) and parent.args["alias"].args.get("columns")
    ):
        return []
    names = query.named_selects
    return [name for name in names if name and name != "*" and names.count(name) == 1]


def widen_avg(node: exp.Avg) -> exp.Expression:
    def widen(value: exp.Expression) -> exp.Expression:
        dtype = _avg_input_type(value)
        if _floating(dtype):
            return value.copy()
        return exp.Cast(this=value.copy(), to=dtype)

    result = node.copy()
    if isinstance(node.this, exp.Distinct):
        result.this.set("expressions", [widen(e) for e in node.this.expressions])
    elif node.this is not None:
        result.set("this", widen(node.this))
    return result
