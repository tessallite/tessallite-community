"""Decorrelate row-limited lateral relations at the SQLGlot render boundary."""
from __future__ import annotations

from sqlglot import exp
from sqlglot.helper import find_new_name
from sqlglot.optimizer.scope import traverse_scope

from src.ir.logical_query import SemanticBindingError


def _refuse() -> None:
    raise SemanticBindingError(
        "Snowflake lateral top-N requires equality correlation, a literal limit/offset, "
        "and a plain projection without grouping, DISTINCT or nested outer references."
    )


def rewrite_lateral_values(tree: exp.Expression) -> None:
    """Snowflake VALUES accepts constants, not correlated column expressions.

    One CASE projection over constant row ordinals keeps the same values,
    multiplicity and per-column type. Native correlated set operations are
    unsupported. Refuse unproven coercion or evaluation semantics.
    """
    def supported(value):
        if isinstance(value, (exp.Column, exp.Literal, exp.Null, exp.Boolean)):
            return True
        if isinstance(value, exp.Coalesce):
            return all(supported(part) for part in [value.this, *value.expressions])
        return isinstance(value, exp.Cast) and supported(value.this)

    for lateral in tree.find_all(exp.Lateral):
        values = lateral.this.unnest()
        if not isinstance(values, exp.Values):
            continue
        names = lateral.alias_column_names or values.alias_column_names
        rows = [row.expressions for row in values.expressions]
        if not names or not rows or any(len(row) != len(names) for row in rows):
            _refuse()
        for column in zip(*rows):
            dtype = column[0].type
            if (dtype is None or dtype.is_type("unknown", "null")
                    or any(value.type != dtype for value in column)
                    or not all(supported(value) for value in column)):
                raise SemanticBindingError(
                    "Snowflake lateral VALUES requires matching declared column types "
                    "and literal, column, COALESCE or CAST expressions."
                )
        taken = {identifier.name for identifier in tree.find_all(exp.Identifier)}
        source_name = find_new_name(taken, "__tessallite_values")
        ordinal = find_new_name(taken | {source_name}, "__tessallite_ordinal")
        source = exp.Values(
            expressions=[exp.Tuple(expressions=[exp.Literal.number(index)]) for index in range(len(rows))],
            alias=exp.TableAlias(this=exp.to_identifier(source_name, quoted=True),
                                columns=[exp.to_identifier(ordinal, quoted=True)]),
        )
        result = exp.select(*(exp.alias_(exp.Case(
            this=exp.column(ordinal, table=source_name, quoted=True),
            ifs=[exp.If(this=exp.Literal.number(index), true=row[position].copy())
                 for index, row in enumerate(rows)],
        ), name, quoted=True) for position, name in enumerate(names))).from_(source)
        lateral.set("this", exp.Subquery(this=result))
        lateral.args["alias"].set("columns", None)


def decorrelate_lateral_limits(tree: exp.Expression, *, stable_expression) -> None:
    """Rank each correlation-key population before the ordinary outer join.

    Each inner row keeps its multiplicity. NULL keys do not match an equality
    join, and LEFT JOIN still produces its unmatched outer row. Fresh join keys
    are excluded from the original star projection rather than exposed to users.
    """
    scopes = {id(scope.expression): scope for scope in traverse_scope(tree)}
    taken = {identifier.name for identifier in tree.find_all(exp.Identifier)}
    for lateral in list(tree.find_all(exp.Lateral)):
        join = lateral.parent
        inner = lateral.this.unnest()
        if not isinstance(join, exp.Join) or not isinstance(inner, exp.Select):
            continue
        limit = inner.args.get("limit")
        if limit is None:
            continue
        offset = inner.args.get("offset")
        n, start = limit.expression, offset.expression if offset is not None else exp.Literal.number(0)
        if not all(isinstance(value, exp.Literal) and value.is_int and int(value.this) >= 0 for value in (n, start)):
            _refuse()
        if (any(inner.args.get(arg) for arg in ("group", "having", "distinct", "qualify"))
                or limit.args.get("limit_options") is not None
                or any(projection.find(exp.AggFunc, exp.Window) is not None for projection in inner.selects)
                or any(projection.is_star for projection in inner.selects)
                or lateral.alias_column_names):
            _refuse()
        scope = scopes[id(inner)]
        local = set(scope.selected_sources)
        external = {id(column): column for column in scope.columns if column.table and column.table not in local}
        if not external:
            continue
        if not stable_expression(inner):
            raise SemanticBindingError(
                "Snowflake correlated lateral top-N requires stable expressions; "
                "volatile or unknown functions cannot be shared across outer rows."
            )
        where = inner.args.get("where")
        terms = list(where.this.flatten()) if where is not None and isinstance(where.this, exp.And) else (
            [where.this] if where is not None else []
        )
        keys, predicates, remaining, consumed = [], [], [], set()
        for term in terms:
            columns = [column for column in term.find_all(exp.Column) if id(column) in external]
            if not columns:
                remaining.append(term.copy())
                continue
            if not isinstance(term, exp.EQ) or not all(isinstance(value, exp.Column) for value in (term.this, term.expression)):
                _refuse()
            inside, outside = term.this, term.expression
            if id(inside) in external:
                inside, outside = outside, inside
            if inside.table not in local or id(outside) not in external:
                _refuse()
            name = find_new_name(taken, "__tessallite_lateral_key")
            taken.add(name)
            keys.append((inside.copy(), name))
            predicates.append(exp.EQ(this=exp.column(name, table=lateral.alias, quoted=True), expression=outside.copy()))
            consumed.add(id(outside))
        if consumed != set(external) or not keys:
            _refuse()

        inner.set("where", exp.Where(this=exp.and_(*remaining)) if remaining else None)
        rank = exp.Window(this=exp.RowNumber(), partition_by=[key.copy() for key, _ in keys], order=inner.args.get("order"))
        upper = exp.LTE(this=rank, expression=exp.Literal.number(int(start.this) + int(n.this)))
        condition = upper if int(start.this) == 0 else exp.and_(
            exp.GT(this=rank.copy(), expression=start.copy()), upper,
        )
        inner.set("qualify", exp.Qualify(this=condition))
        for argument in ("order", "limit", "offset"):
            inner.set(argument, None)
        for key, name in keys:
            inner.append("expressions", exp.alias_(key, name, quoted=True))
        outer = join.find_ancestor(exp.Select)
        for projection in outer.selects:
            star = projection if isinstance(projection, exp.Star) else (
                projection.this if isinstance(projection, exp.Column) and projection.table == lateral.alias else None
            )
            if isinstance(star, exp.Star):
                star.set("except_", [*(star.args.get("except_") or []),
                                     *(exp.column(name, quoted=True) for _, name in keys)])
        join.set("this", exp.Subquery(this=inner, alias=lateral.args.get("alias")))
        if join.kind.upper() == "CROSS":
            join.set("kind", None)
        join.set("on", exp.and_(join.args.get("on") or exp.true(), *predicates))
