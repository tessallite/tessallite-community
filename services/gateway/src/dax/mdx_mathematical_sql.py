"""Translate mathematical MDX syntax into the existing governed SQL request."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import sqlglot
from sqlglot import exp

from shared.connector_qualify import quote_identifier
from shared.semantic.mathematical_functions import FUNCTIONS_BY_NAME, validate_mathematical_arity
from src.dax.ts_mdx_parser import parse_mdx_calc_expression

_ALIASES = json.loads(Path(__file__).with_name("mdx_math_aliases.json").read_text())


def _function_name(name: str) -> str:
    name = name.casefold()
    if name.startswith("vba!") or name.startswith("vba."):
        name = name[4:]
    return _ALIASES.get(name, name)


def requires_mathematical_routing(expression: str) -> bool:
    root = parse_mdx_calc_expression(expression)
    return root is not None and any(
        (node.kind == "call" and node.name.casefold() not in {"abs", "round"}
         and _function_name(node.name) in FUNCTIONS_BY_NAME)
        or (node.kind == "binary" and node.name in {"^", "%"})
        for node in root.walk()
    )


def mathematical_member_sql(expression: str, operands: dict[str, str]) -> str:
    root = parse_mdx_calc_expression(expression)
    if root is None:
        raise ValueError("The mathematical calculated member could not be parsed.")

    def condition(node) -> str:
        if node.kind == "group" and len(node.items) == 1:
            return condition(node.items[0])
        if node.kind == "binary" and node.name in {">=", "<=", "<>", ">", "<", "="} and len(node.items) == 2:
            left, right = (render(item) for item in node.items)
            return f"(COALESCE({left}, 0) {node.name} COALESCE({right}, 0))"
        if node.kind == "call" and _function_name(node.name) == "isempty":
            arguments = node.args()
            if len(arguments) == 1 and len(arguments[0]) == 1:
                return f"({render(arguments[0][0])} IS NULL)"
        raise ValueError("IIF needs a comparison or IsEmpty condition.")

    def render(node, *, numeric_empty: bool = False) -> str:
        if node.kind == "number":
            return exp.Literal.number(node.text).sql(dialect="postgres")
        if node.kind == "name" and node.text.casefold() == "null":
            # Operand subqueries need a type before Empty becomes zero. Keep
            # ordinary function NULL arguments untyped for native overloads.
            return "CAST(NULL AS integer)" if numeric_empty else "NULL"
        if node.kind == "ref" and len(node.segments) == 2:
            namespace, member = node.segments
            if namespace.text.casefold() == "measures" and member.text.casefold() in operands:
                return "(" + operands[member.text.casefold()] + ")"
            raise ValueError("The mathematical expression must reference a model measure.")
        if node.kind == "group" and len(node.items) == 1:
            return "(" + render(node.items[0], numeric_empty=numeric_empty) + ")"
        if node.kind == "set":
            return "ARRAY[" + ", ".join(render(item) for item in node.items if item.kind != "comma") + "]"
        if node.kind == "unary" and node.name in {"+", "-"} and len(node.items) == 1:
            return "(" + node.name + render(node.items[0], numeric_empty=numeric_empty) + ")"
        if node.kind == "binary" and node.name in {"+", "-", "*", "/", "%", "^"} and len(node.items) == 2:
            left, right = (render(item, numeric_empty=True) for item in node.items)
            operator = node.name
            denominator = "NULLIF(COALESCE(rhs, 0), 0)" if operator in {"/", "%"} else "COALESCE(rhs, 0)"
            numerator = "CAST(COALESCE(lhs, 0) AS numeric)" if operator == "/" else "COALESCE(lhs, 0)"
            return (
                "(SELECT CASE WHEN lhs IS NULL AND rhs IS NULL THEN NULL ELSE "
                + numerator + " " + operator + " " + denominator
                + " END FROM (SELECT " + left + " AS lhs, " + right
                + " AS rhs OFFSET 0) AS mdx_operands)"
            )
        if node.kind == "call":
            name = _function_name(node.name)
            if name == "iif":
                arguments = node.args()
                if len(arguments) != 3 or any(len(argument) != 1 for argument in arguments):
                    raise ValueError("IIF needs one condition and two value expressions.")
                test, when_true, when_false = (argument[0] for argument in arguments)
                return f"(CASE WHEN {condition(test)} THEN {render(when_true)} ELSE {render(when_false)} END)"
            if name in {"round", "coalesceempty"}:
                from src.dax.mdx_calc_members import _scalar_function_arguments

                values = _scalar_function_arguments(replace(node, name=name))
                if values is None:
                    raise ValueError("Invalid arguments for a native scalar function.")
                if name == "coalesceempty":
                    return "COALESCE(" + ", ".join(render(value) for value in values) + ")"
                digits = values[1].text if len(values) == 2 else "0"
                value = render(values[0])
                return (
                    "(SELECT CASE WHEN value IS NULL THEN NULL "
                    "WHEN MOD(ABS(value * scale), 1) = 0.5 THEN "
                    "(TRUNC(value * scale) + CASE WHEN MOD(ABS(TRUNC(value * scale)), 2) = 0 "
                    "THEN 0 ELSE SIGN(value) END) / scale "
                    f"ELSE ROUND(value, CAST({digits} AS integer)) END "
                    f"FROM (SELECT CAST({value} AS numeric) AS value, "
                    f"POWER(10::numeric, {digits}) AS scale OFFSET 0) AS mdx_round)"
                )
            if name not in FUNCTIONS_BY_NAME:
                raise ValueError("Unsupported function in a routed mathematical calculated member.")
            arguments = node.args()
            if len(arguments) == 1 and not arguments[0]:
                arguments = []
            if any(len(argument) != 1 for argument in arguments):
                raise ValueError("A mathematical argument must be one complete expression.")
            validate_mathematical_arity(name, len(arguments))
            if node.name.casefold() in {"rnd", "vba!rnd", "vba.rnd"} and arguments:
                raise ValueError("Rnd supports fresh random values without seed arguments.")
            return name.upper() + "(" + ", ".join(render(argument[0]) for argument in arguments) + ")"
        raise ValueError("Unsupported operand in a routed mathematical calculated member.")

    return render(root)


def append_mathematical_projections(
    sql: str, members, *, empty_measures=(), hidden_columns=(),
) -> str:
    if not sql or not members:
        return sql
    names = sqlglot.parse_one(sql, read="postgres").named_selects
    operands = {name.casefold(): f"mdx_values.{quote_identifier('postgresql', name)}" for name in names}
    operands.update({name.casefold(): "NULL::numeric" for name in empty_measures})
    for member in members:
        if member.name.casefold() in {name.casefold() for name in names}:
            raise ValueError("A mathematical calculated member must have its own output name.")
        expression = mathematical_member_sql(member.expression, operands)
        alias = quote_identifier("postgresql", member.name)
        sql = f"SELECT mdx_values.*, {expression} AS {alias} FROM ({sql}) AS mdx_values"
        operands[member.name.casefold()] = f"mdx_values.{alias}"
    if hidden_columns:
        outputs = [name for name in names if name not in hidden_columns] + [member.name for member in members]
        projections = ", ".join(quote_identifier("postgresql", name) for name in outputs)
        sql = f"SELECT {projections} FROM ({sql}) AS mdx_output"
    return sql


def restored_mathematical_sql(members, measures: list[str], model_slug: str, count: int) -> tuple[str, str]:
    from shared.connector_qualify import quote_identifier

    key = "mdx_restored_row"
    occupied = {name.casefold() for name in measures} | {member.name.casefold() for member in members}
    while key.casefold() in occupied:
        key = "_" + key
    key_sql = quote_identifier("postgresql", key)
    projections = [f"NULL::numeric AS {quote_identifier('postgresql', name)}" for name in measures]
    projections.append(key_sql)
    identifiers = ", ".join(f"({index})" for index in range(count))
    model = quote_identifier("postgresql", model_slug)
    # An aggregate retains exactly one context row when mandatory filters are
    # merged by the model owner, including when no source rows remain.
    sql = f"SELECT {', '.join(projections)} FROM (SELECT COUNT(*) FROM {model}) AS mdx_context CROSS JOIN (VALUES {identifiers}) AS restored({key_sql})"
    return append_mathematical_projections(sql, members), key
