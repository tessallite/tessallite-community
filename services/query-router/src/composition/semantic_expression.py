"""Compile a shared numeric semantic-program expression over staged operand columns."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any

from sqlglot import exp

from shared.recipes.numeric_expression import (
    NUMERIC_OPERATORS as SUPPORTED_NUMERIC_OPERATORS,
    NumericExpressionError,
    numeric_constant,
    numeric_expression_references,
    numeric_reference_fields,
    round_precision,
    validate_numeric_expression,
)
from shared.semantic.sql_nodes import call, fragment, number, paren, render


_COMPARISONS = {
    "eq": exp.EQ, "ne": exp.NEQ, "lt": exp.LT, "le": exp.LTE, "gt": exp.GT, "ge": exp.GTE,
}


def compile_numeric_expression(
    node: Any,
    *,
    resolve_reference: Callable[[str, str], str],
) -> str:
    """Compile a validated numeric tree into identifier-safe SQL text."""
    validate_numeric_expression(node)

    def compile_null_preserving_extrema(function: str, args: list[exp.Expression]) -> exp.Expression:
        """Evaluate extrema over one row so each child SQL is emitted once.

        PostgreSQL's LEAST/GREATEST ignore NULL arguments, while semantic
        programs require NULL propagation.  The one-row LATERAL VALUES wrapper
        materialises each child as a named value once, allowing the explicit
        NULL guard and extrema call to reuse those names without duplicating a
        nested calculation in the generated SQL.
        """
        columns = [f"c{index}" for index in range(len(args))]

        def value(column: str) -> exp.Column:
            return exp.column(column, table="v")

        null_guard = exp.or_(*(exp.Is(this=value(column), expression=exp.Null()) for column in columns))
        choice = exp.Case(
            ifs=[exp.If(this=null_guard, true=exp.Null())],
            default=call(function, *(value(column) for column in columns)),
        )
        row = exp.Lateral(
            this=paren(exp.Values(expressions=[exp.Tuple(expressions=args)])),
            alias=exp.TableAlias(
                this=exp.to_identifier("v"), columns=[exp.to_identifier(column) for column in columns],
            ),
        )
        return paren(exp.select(choice).from_(row))

    def compile_node(value: Mapping[str, Any]) -> exp.Expression:
        if "const" in value:
            # Give even an integer literal the exact numeric type of staged values.
            constant = numeric_constant(value["const"])
            literal = exp.Literal.string(str(constant)) if isinstance(constant, Decimal) else number(constant)
            return exp.cast(literal, "DECIMAL")
        if "ref" in value:
            operand_id, measure_id = numeric_reference_fields(value["ref"])
            expression = resolve_reference(operand_id, measure_id)
            if not isinstance(expression, str) or not expression.strip():
                raise NumericExpressionError("numeric reference resolved to no SQL expression")
            return paren(fragment(expression))

        operator = value["op"]
        children = value["args"]
        if operator == "round":
            precision = [number(round_precision(children[1]))] if len(children) == 2 else []
            return call("ROUND", compile_node(children[0]), *precision)
        args = [compile_node(child) for child in children]
        if operator in {"add", "sub", "mul"}:
            arithmetic = {"add": exp.Add, "sub": exp.Sub, "mul": exp.Mul}[operator]
            return paren(arithmetic(this=args[0], expression=args[1]))
        if operator == "div":
            # ``typed``: the operands' own division, with no cast added.
            return paren(exp.Div(
                this=args[0], expression=exp.Nullif(this=args[1], expression=number(0)), typed=True,
            ))
        if operator in {"min", "max"}:
            function = "LEAST" if operator == "min" else "GREATEST"
            return compile_null_preserving_extrema(function, args)
        if operator == "sum":
            expression = args[0]
            for arg in args[1:]:
                expression = exp.Add(this=expression, expression=arg)
            return paren(expression)
        if operator == "abs":
            return call("ABS", args[0])
        if operator == "neg":
            return paren(exp.Neg(this=args[0]))
        if operator in _COMPARISONS:
            return paren(_COMPARISONS[operator](this=args[0], expression=args[1]))
        if operator in {"and", "or"}:
            join = exp.and_ if operator == "and" else exp.or_
            return paren(join(*args))
        if operator == "not":
            return paren(exp.Not(this=args[0]))
        if operator == "if":
            return exp.Case(ifs=[exp.If(this=args[0], true=args[1])], default=args[2])
        raise NumericExpressionError(f"numeric combine operator {operator!r} has no SQL implementation")

    return render(compile_node(node))


__all__ = [
    "NumericExpressionError",
    "SUPPORTED_NUMERIC_OPERATORS",
    "compile_numeric_expression",
    "numeric_expression_references",
    "validate_numeric_expression",
]
