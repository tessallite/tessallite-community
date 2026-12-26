"""Parsing a modeller-written scalar expression and checking its functions.

One mechanism for every place a modeller writes a SQL expression: it is parsed
as PostgreSQL by sqlglot, and each function it calls must be on the list of
the place it was written for. The lists differ on purpose (a user-defined
attribute may not depend on the time of the query; a KPI date expression may),
the mechanism does not.
"""
from __future__ import annotations

from collections.abc import Collection, Mapping

import sqlglot
from sqlglot import exp

from shared.semantic.mathematical_functions import mathematical_function_name, validate_mathematical_tree
from shared.sqlglot_compat import (
    has_only_one_projection, parse_single_statement, refuse_authored_byte_literals,
)


def func_name(node: exp.Func) -> str:
    """Catalogue name, or an empty name for Boolean operator nodes."""
    if isinstance(node, (exp.And, exp.Or, exp.Array)):
        return ""
    if isinstance(node, exp.Pad):
        direction = node.args.get("is_left")
        if direction is True:
            return "LPAD"
        if direction is False:
            return "RPAD"
    if isinstance(node, exp.Anonymous):
        return mathematical_function_name(node).upper()
    if isinstance(node, exp.SplitPart):
        return "SPLIT_PART"
    try:
        return mathematical_function_name(node).upper()
    except Exception:
        return (getattr(node, "key", "") or "").upper()


def parse_scalar_expression(expression: str, *, nothing_else: bool = False) -> exp.Expression:
    """The expression's tree. ``ValueError`` when the text does not parse.

    With ``nothing_else`` the text must be exactly one expression: a second
    one after a comma, or a clause after it, is refused instead of ignored.
    """
    try:
        sql = f"SELECT {expression} AS __expr"
        wrapper = (
            parse_single_statement(sql, read="postgres") if nothing_else else
            sqlglot.parse_one(sql, read="postgres", error_level=sqlglot.ErrorLevel.RAISE)
        )
    except Exception as exc:
        if isinstance(exc, (sqlglot.errors.ParseError, sqlglot.errors.TokenError)):
            refuse_authored_byte_literals(unparsed_sql=expression)
        raise ValueError(f"Expression parse error: {exc}") from exc
    refuse_authored_byte_literals(wrapper)
    if not isinstance(wrapper, exp.Select) or not wrapper.expressions:
        raise ValueError("Expression parse error: empty expression")
    if nothing_else and not has_only_one_projection(wrapper):
        raise ValueError("Expression parse error: exactly one expression is expected")
    first = wrapper.expressions[0]
    validate_mathematical_tree(first)
    return first.this if isinstance(first, exp.Alias) else first


def unsupported_functions(
    expr_ast: exp.Expression,
    allowed: Collection[str],
    aliases: Mapping[str, str],
) -> list[str]:
    """Names of the functions the expression calls that are not in *allowed*."""
    found = {
        name for name in (func_name(node) for node in expr_ast.find_all(exp.Func))
        if name and aliases.get(name, name) not in allowed
    }
    return sorted(found)
