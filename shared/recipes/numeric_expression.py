"""Executable grammar for numeric semantic-program expressions."""
from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import Any

from shared.recipes.schema import COMBINE_OP_ARITY
from shared.semantic.pg_numeric import NumericError, numeric_checked


NUMERIC_OPERATORS = frozenset(
    {"add", "sub", "mul", "div", "min", "max", "sum", "abs", "neg", "round", "if"}
)
COMPARISON_OPERATORS = frozenset({"eq", "ne", "lt", "le", "gt", "ge"})
BOOLEAN_OPERATORS = frozenset({"and", "or", "not"})
_DECIMAL_LITERAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


class NumericExpressionError(ValueError):
    """The expression is not an executable numeric semantic expression."""


def numeric_constant(value: Any) -> int | float | Decimal:
    """Read legacy JSON numbers and exact decimal literals from composite editors."""
    if type(value) is int or type(value) is float and isfinite(value):
        return value
    if isinstance(value, str) and _DECIMAL_LITERAL.fullmatch(value):
        try:
            decimal = Decimal(value)
            # A zero with an arbitrarily large exponent has the same numeric value.
            numeric_checked(decimal)
            return decimal or Decimal(0)
        except (InvalidOperation, NumericError) as exc:
            raise NumericExpressionError("numeric combine constant exceeds the supported decimal range") from exc
    raise NumericExpressionError("numeric combine constants must be finite numbers or decimal literals")


def round_precision(node: Any) -> int:
    if isinstance(node, Mapping) and set(node) == {"const"} and type(node["const"]) in (int, str):
        value = numeric_constant(node["const"])
        if -(2**31) <= value < 2**31 and int(value) == value:
            return int(value)
    raise NumericExpressionError("numeric combine round precision must be an integer constant")


def numeric_reference_fields(ref: Any) -> tuple[str, str]:
    if not isinstance(ref, Mapping) or set(ref) != {"operand_id", "measure_id"}:
        raise NumericExpressionError(
            "numeric references must contain operand_id and measure_id only"
        )
    operand_id, measure_id = ref["operand_id"], ref["measure_id"]
    if (
        not isinstance(operand_id, str)
        or not operand_id.strip()
        or not isinstance(measure_id, str)
        or not measure_id.strip()
    ):
        raise NumericExpressionError(
            "numeric references require non-empty operand and measure IDs"
        )
    return operand_id, measure_id


def validate_numeric_expression(node: Any) -> str:
    """Validate a numeric result and return its root kind."""
    return _validate(node, predicate=False)


def _validate(node: Any, *, predicate: bool) -> str:
    if not isinstance(node, Mapping):
        raise NumericExpressionError("numeric combine expression must be an object")
    keys = set(node)
    if keys == {"ref"} and not predicate:
        numeric_reference_fields(node["ref"])
        return "ref"
    if keys == {"const"} and not predicate:
        numeric_constant(node["const"])
        return "const"
    if keys != {"op", "args"}:
        if predicate:
            raise NumericExpressionError("numeric combine conditions require a comparison or boolean operator")
        raise NumericExpressionError(
            "numeric combine nodes must contain exactly const, ref, or op and args"
        )
    operator, args = node["op"], node["args"]
    operators = COMPARISON_OPERATORS | BOOLEAN_OPERATORS if predicate else NUMERIC_OPERATORS
    if not isinstance(operator, str) or operator not in operators:
        expected = "condition" if predicate else "numeric result"
        raise NumericExpressionError(
            f"numeric combine operator {operator!r} is unsupported for a {expected}"
        )
    if not isinstance(args, list):
        raise NumericExpressionError("numeric combine operator args must be a list")
    minimum, maximum = COMBINE_OP_ARITY[operator]
    if len(args) < minimum or (maximum is not None and len(args) > maximum):
        raise NumericExpressionError(
            f"numeric combine operator {operator!r} has invalid arity {len(args)}"
        )
    for index, child in enumerate(args):
        if operator == "round" and index == 1:
            round_precision(child)
        else:
            _validate(child, predicate=operator in BOOLEAN_OPERATORS or (operator == "if" and index == 0))
    return operator


def numeric_expression_references(node: Any) -> tuple[tuple[str, str], ...]:
    """Return validated reference identities in deterministic tree order."""
    validate_numeric_expression(node)
    references: list[tuple[str, str]] = []

    def walk(value: Mapping[str, Any]) -> None:
        if "ref" in value:
            references.append(numeric_reference_fields(value["ref"]))
        for child in value.get("args", ()):
            walk(child)

    walk(node)
    return tuple(references)
