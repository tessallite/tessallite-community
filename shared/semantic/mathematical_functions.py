"""Shared mathematical SQL vocabulary, not an evaluator."""
from __future__ import annotations

import json
from pathlib import Path

from sqlglot import exp

from shared.sqlglot_math import register_mathematical_patches

register_mathematical_patches()

MATHEMATICAL_FUNCTIONS = tuple(
    json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
)
FUNCTIONS_BY_NAME = {entry["name"]: entry for entry in MATHEMATICAL_FUNCTIONS}
_AST_ALIASES = {"rand": "random", "pow": "power", "intdiv": "div"}

# The source must preserve PostgreSQL's function and argument semantics.
_POSTGRES_ONLY = frozenset({
    "acosd", "asind", "atand", "atan2d", "cosd", "cotd", "sind", "tand",
    "erf", "erfc", "factorial", "gamma", "gcd", "lcm", "random_normal", "div",
})
_HYPERBOLIC = frozenset({"acosh", "asinh", "atanh", "cosh", "sinh", "tanh"})
_UNSUPPORTED_BY_DIALECT = {
    "bigquery": frozenset({"degrees", "pi", "radians", "width_bucket"}),
    "redshift": _HYPERBOLIC,
    "spark": frozenset({"trunc"}),
    "tsql": _HYPERBOLIC | {"cbrt", "width_bucket"},
}


def has_postgres_math_translation(name: str, dialect: str, arity: int) -> bool:
    """Check source support independent of operand types and values."""
    if dialect in {"postgres", "postgresql"}:
        return True
    if name in _POSTGRES_ONLY or name in _UNSUPPORTED_BY_DIALECT.get(dialect, ()):
        return False
    if name == "random":
        return arity == 0  # Arguments can become seeds on a target.
    if name == "width_bucket":
        return arity == 4  # The threshold-array overload is PostgreSQL-only.
    return True


def mathematical_function_name(node: exp.Func) -> str:
    name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
    name = name.lower()
    return _AST_ALIASES.get(name, name)


def mathematical_function_names(*, include_volatile: bool = True) -> frozenset[str]:
    return frozenset(
        entry["name"] for entry in MATHEMATICAL_FUNCTIONS
        if include_volatile or not entry["volatile"]
    )


def validate_mathematical_arity(name: str, count: int) -> None:
    entry = FUNCTIONS_BY_NAME.get(name.lower())
    if entry is not None and count not in entry["arities"]:
        arities = ", ".join(str(arity) for arity in entry["arities"])
        raise ValueError(f"{name} requires {arities} argument(s), got {count}")


def has_volatile_mathematics(tree: exp.Expression) -> bool:
    return any(
        FUNCTIONS_BY_NAME.get(mathematical_function_name(node), {}).get("volatile", False)
        for node in tree.find_all(exp.Func)
    )


def validate_mathematical_tree(tree: exp.Expression) -> None:
    for node in tree.walk():
        if isinstance(node, exp.Func):
            validate_mathematical_arity(mathematical_function_name(node), len(list(node.iter_expressions())))
        elif isinstance(node, exp.IntDiv):
            validate_mathematical_arity("div", len(list(node.iter_expressions())))


# Functions produced by these rewrites themselves (DATEADD, REGEXP_SUBSTR, ...)
# are deterministic builtins; an anonymous function written by a user is not
# known to be.
DETERMINISTIC = "deterministic_rewrite"


def deterministic(node: exp.Anonymous) -> exp.Anonymous:
    node.meta[DETERMINISTIC] = True
    return node


def stable_expression(node: exp.Expression) -> bool:
    """True when evaluating ``node`` again cannot give another value."""
    return not has_volatile_mathematics(node) and not any(
        isinstance(n, exp.Uuid) or (isinstance(n, exp.Anonymous) and not n.meta.get(DETERMINISTIC))
        for n in node.walk()
    )
