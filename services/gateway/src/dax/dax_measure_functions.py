"""Report-measure functions answered from governed values (Bug-12845).

Power BI sends a measure written in the report as ``DEFINE MEASURE``. These
functions are compiled like the rest of ``dax_measures``: into governed base
values and a function that combines them per answer row. Nothing here reads
the source; the values come from the governed statements ``dax_plan`` runs.

- ``SWITCH``: arithmetic over compiled values.
- ``ISINSCOPE`` / ``ISFILTERED``: the row's own context (its grouping and the
  query's filters), no statement.
- ``HASONEVALUE`` / ``SELECTEDVALUE``: governed ``COUNT(DISTINCT col)``, blank
  count and ``MIN(col)`` in the row's context; DAX counts a blank as a value.
- ``SUMX``/``AVERAGEX``/``MINX``/``MAXX``/``COUNTX`` over ``VALUES(col)`` or
  ``DISTINCT(col)``: the expression per member of the column (the row's
  grain plus the column), combined per row; blanks are skipped.
- The same over the model's table with an expression of its columns: one
  governed aggregate of the row expression in SQL.
- ``RANKX`` over ``ALL``/``ALLSELECTED``/``VALUES`` of a column: the
  expression per member with the column's filter replaced by the member; the
  rank of the row's value (a blank ranks as zero, ties skip unless DENSE).

Specification: ``docs/architecture/architecture_dax-translation.md``.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from operator import gt, lt

from .dax_ast import Node
from .dax_filters import qi
from .dax_measures import (
    Base, Compiled, Context, DaxDate, _exact_literal, _number,
    aggregate_values, binary, deref, numeric_order_key,
)

# Bases a row answers from its own context, with no governed statement.
ROW_CONTEXT = frozenset({"INSCOPE", "ISFILTERED"})

_SQL_AGGREGATE = {"SUMX": "SUM", "AVERAGEX": "AVG", "MINX": "MIN", "MAXX": "MAX", "COUNTX": "COUNT"}


def date_value(parts: list) -> DaxDate | None:
    """DATE(year, month, day) or DATETIME(..., hour, minute, second)."""
    if any(p is None for p in parts):
        return None
    try:
        moment = datetime(*(int(_number(p)) for p in parts))
    except ValueError:
        raise ValueError("A DAX DATE or DATETIME argument is out of range.") from None
    return DaxDate(moment.isoformat())


def compile_call(c, node: Node, ctx: Context, scope, bases: set, model) -> Compiled | None:
    """The compiled function for *node*, or None when it is not one of these."""
    name, args = node.name, node.items

    def arg(i, context=ctx):
        return c._compile(args[i], context, scope, bases, model)

    if (name, len(args)) in (("DATE", 3), ("DATETIME", 6)):
        parts = [arg(i) for i in range(len(args))]
        return lambda get: date_value([p(get) for p in parts])
    if name == "SWITCH" and len(args) >= 3:
        parts = [arg(i) for i in range(len(args))]
        result_kind = c._result_type(node, ctx, scope)
        for i in range(2, len(args), 2):
            parts[i] = c._promote_branch(parts[i], args[i], ctx, scope, result_kind)
        if len(args) % 2 == 0:
            parts[-1] = c._promote_branch(parts[-1], args[-1], ctx, scope, result_kind)
        return _switch(parts)
    if name in ("ISINSCOPE", "ISFILTERED") and len(args) == 1:
        base = Base(c.names.column(args[0]), "INSCOPE" if name == "ISINSCOPE" else "ISFILTERED", ctx)
        bases.add(base)
        return lambda get: get(base)
    if name in ("HASONEVALUE", "SELECTEDVALUE") and len(args) in (1, 2):
        if name == "HASONEVALUE" and len(args) != 1:
            return None
        column = c.names.column(args[0])
        if len(args) == 1:
            return _selected(column, ctx, bases, name, None)
        alternate = arg(1)
        result_kind = c._result_type(node, ctx, scope)
        alternate = c._promote_branch(alternate, args[1], ctx, scope, result_kind)
        return _selected(column, ctx, bases, name, alternate)
    if name in _SQL_AGGREGATE and len(args) == 2:
        table = deref(args[0], c.variables)
        if _is_model_table(c, table):
            return _rows_aggregate(c, name, args[1], ctx, bases)
        column = _values_column(c, table)
        members = _members(column, replace(ctx, grouped=ctx.grouped + (column,)), bases)
        inner = arg(1, replace(ctx, grouped=ctx.grouped + (column,)))
        result_kind = c._result_type(node, ctx, scope)

        def iterate(get, members=members, inner=inner, column=column, name=name):
            values = [inner(get.at(column, v)) for v in get.members(members)]
            return aggregate_values(name, values, result_kind)
        return iterate
    if name == "RANKX" and 2 <= len(args) <= 5:
        return _rankx(c, args, ctx, scope, bases, model)
    return None


def _switch(parts: list[Compiled]) -> Compiled:
    value, rest = parts[0], parts[1:]
    value_literal = _exact_literal(value)
    pairs = [(rest[i], _exact_literal(rest[i]), rest[i + 1]) for i in range(0, len(rest) - 1, 2)]
    other = rest[-1] if len(rest) % 2 else (lambda get: None)

    def switch(get):
        current = value(get)
        for test, test_literal, result in pairs:
            if binary("=", current, test(get), left_literal=value_literal, right_literal=test_literal):
                return result(get)
        return other(get)
    return switch


def _selected(column: str, ctx: Context, bases: set, name: str, alternate: Compiled | None) -> Compiled:
    distinct, blanks, first = (Base(column, agg, ctx) for agg in ("COUNT_DISTINCT", "NULLS", "MIN"))
    bases.update((distinct, blanks, first))

    def one(get) -> bool:
        return (get(distinct) or 0) + (1 if (get(blanks) or 0) > 0 else 0) == 1
    if name == "HASONEVALUE":
        return one
    other = alternate or (lambda get: None)
    return lambda get: (None if (get(blanks) or 0) else get(first)) if one(get) else other(get)


def _members(column: str, ctx: Context, bases: set) -> Base:
    base = Base(column, "MEMBERS", ctx)
    bases.add(base)
    return base


def _is_model_table(c, node: Node) -> bool:
    if node.kind not in ("table", "ident"):
        return False
    c.names.table(node.name)  # refuses another table
    return True


def _values_column(c, table: Node) -> str:
    if table.kind == "call" and table.name in ("VALUES", "DISTINCT") and len(table.items) == 1 \
            and table.items[0].kind == "column":
        return c.names.column(table.items[0])
    raise ValueError(
        f"An iterator is answered over VALUES or DISTINCT of one column, or over the "
        f"model's table with an expression of its columns; '{table.text[:60]}' is not."
    )


def _rows_aggregate(c, name: str, expr: Node, ctx: Context, bases: set) -> Compiled:
    if name in ("MINX", "MAXX") and expr.kind == "column":
        return c._column_base(_SQL_AGGREGATE[name], _row_column(c, expr), ctx, bases)
    sql = _row_sql(c, expr)
    base = Base(sql, _SQL_AGGREGATE[name], ctx, expression=sql)
    bases.add(base)
    if name == "COUNTX":  # no counted row is a blank, as in DAX
        return lambda get: get(base) or None
    return lambda get: get(base)


def _row_column(c, node: Node) -> str:
    if c.names.measure(node.name) is not None and node.table is None:
        raise ValueError(
            "A measure inside an iterator over the model's rows is not answered by "
            "this server; iterate over VALUES of a column instead."
        )
    return c.names.column(node)


def _row_sql(c, node: Node) -> str:
    """A row expression of the model's columns as SQL, with DAX's blank rules:
    a blank operand of ``+``/``-`` counts as zero unless both are blank."""
    if node.kind == "column":
        return qi(_row_column(c, node))
    if node.kind == "number":
        return str(node.value)
    if node.kind == "group" and len(node.items) == 1:
        return f"({_row_sql(c, node.items[0])})"
    if node.kind == "unary" and node.name == "-":
        return f"(-{_row_sql(c, node.items[0])})"
    if node.kind == "binary" and node.name in ("+", "-", "*"):
        a, b = (_row_sql(c, i) for i in node.items)
        if node.name == "*":
            return f"({a} * {b})"
        return (f"(CASE WHEN {a} IS NULL AND {b} IS NULL THEN NULL "
                f"ELSE COALESCE({a}, 0) {node.name} COALESCE({b}, 0) END)")
    if node.kind == "call" and node.name == "DIVIDE" and len(node.items) == 2:
        a, b = (_row_sql(c, i) for i in node.items)
        return f"({a} * 1.0 / NULLIF({b}, 0))"
    raise ValueError(f"The row expression '{node.text[:60]}' of an iterator is not answered by this server.")


def _rankx(c, args, ctx: Context, scope, bases: set, model) -> Compiled:
    table = deref(args[0], c.variables)
    if not (table.kind == "call" and table.name in ("ALL", "ALLSELECTED", "VALUES", "DISTINCT")
            and len(table.items) == 1 and table.items[0].kind == "column"):
        raise ValueError("DAX RANKX() is answered over ALL, ALLSELECTED or VALUES of one column.")
    column = c.names.column(table.items[0])
    if table.name == "ALL":
        listed = Context(remove_all=True, grouped=(column,))
    elif table.name == "ALLSELECTED":
        listed = Context(unselect_all=True, grouped=(column,))
    else:
        listed = replace(ctx, grouped=ctx.grouped + (column,))
    each = replace(ctx, removed=ctx.removed | {column}, grouped=ctx.grouped + (column,))
    members = _members(column, listed, bases)
    expression = c._compile(args[1], each, scope, bases, model)
    # The value is the expression in the row's context unless one is given.
    given = args[2] if len(args) > 2 and args[2].kind != "empty" else args[1]
    value = c._compile(given, ctx, scope, bases, model)
    expression_literal, value_literal = _exact_literal(expression), _exact_literal(value)
    # Reuse the table planners' order owner; TRUE() and 1.0 mean ascending too.
    from .dax_shapes import is_order_flag, order_descending

    if len(args) > 3 and (not is_order_flag(args[3]) or (
            args[3].kind == "number" and args[3].value not in (0, 1))):
        raise ValueError("DAX RANKX() order must be ASC, DESC, 0, 1, TRUE or FALSE.")
    if len(args) > 4 and args[4].text.strip().upper() not in ("SKIP", "DENSE"):
        raise ValueError("DAX RANKX() ties must be SKIP or DENSE.")
    ascending = len(args) > 3 and not order_descending(args[3])
    dense = len(args) > 4 and args[4].text.strip().upper() == "DENSE"
    is_ahead = lt if ascending else gt

    def rank(get):
        current = value(get)
        exact_expression = expression_literal is not None and isinstance(current, Decimal)
        # Reuse the ordered values for every row sharing the member listing
        # and context outside the ranked column.
        listed = get.members(members)
        memo_key = ("rank", id(rank), id(listed), exact_expression,
                    tuple(sorted((c, v) for c, v in get.values.items() if c != column)))
        ranked = get.memo.get(memo_key)
        if ranked is None:
            others = [expression(get.at(column, m)) for m in listed]
            if value_literal is None:
                ranked = sorted(numeric_order_key(other, expression_literal, exact=exact_expression)
                                for other in others)
            else:
                # The literal is constant, but its comparison value depends on
                # each member. Find the members ahead before counting ties.
                ranked = []
                exact_boundary = numeric_order_key(value_literal)
                rounded_boundary = numeric_order_key(current)
                for other in others:
                    key = numeric_order_key(other, expression_literal, exact=exact_expression)
                    boundary = exact_boundary if isinstance(other, Decimal) else rounded_boundary
                    if is_ahead(key, boundary):
                        ranked.append(key)
            if dense:
                ranked = list(dict.fromkeys(ranked))
            get.memo[memo_key] = ranked
        if value_literal is not None:
            return 1 + len(ranked)
        boundary = numeric_order_key(current)
        ahead = (bisect_left(ranked, boundary) if ascending
                 else len(ranked) - bisect_right(ranked, boundary))
        return 1 + ahead
    return rank
