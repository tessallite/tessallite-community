"""PostgreSQL-canonical SQL built from SQLGlot nodes (Bug-5173).

Every builder that writes canonical SQL composes ``sqlglot.exp`` nodes and
renders them here, once. Dialect translation stays at the existing single
transpile boundary. ``fragment`` wraps SQL text another builder already
rendered (an opaque leaf), ``call`` keeps a function's written name, and
``render`` emits the tree with the spellings this platform's SQL has always
used, so moving a builder onto nodes does not change its output.
"""
from __future__ import annotations

from sqlglot import exp
from sqlglot.dialects.postgres import Postgres


class CanonicalPostgres(Postgres):
    """PostgreSQL with the platform's established canonical spellings.

    SQLGlot's default PostgreSQL generator normalises ``!=`` to ``<>``,
    prefix-renders ``NOT`` and spells typed literals as ``CAST``. The tree
    stays authoritative; this generator keeps only those spellings.
    """

    class Generator(Postgres.Generator):
        def neq_sql(self, expression: exp.NEQ) -> str:
            return self.binary(expression, expression.meta.get("spelling", "!="))

        def eq_sql(self, expression: exp.EQ) -> str:
            if expression.meta.get("compact"):
                return f"{self.sql(expression, 'this')}={self.sql(expression, 'expression')}"
            return super().eq_sql(expression)

        def not_sql(self, expression: exp.Not) -> str:
            inner = expression.this
            if isinstance(inner, exp.Paren):
                inner = inner.this
            if isinstance(inner, exp.Not) and isinstance(inner.this, (exp.In, exp.Is, exp.Between)):
                return self.sql(inner.this)
            if isinstance(inner, exp.Is):
                return f"{self.sql(inner, 'this')} IS NOT {self.sql(inner, 'expression')}"
            if isinstance(inner, exp.Escape) and isinstance(inner.this, exp.Like):
                like = inner.this.copy()
                like.set("negate", not bool(like.args.get("negate")))
                return self.sql(exp.Escape(this=like, expression=inner.expression.copy()))
            if isinstance(inner, exp.Like):
                like = inner.copy()
                like.set("negate", not bool(like.args.get("negate")))
                return self.sql(like)
            if isinstance(inner, exp.In):
                query = inner.args.get("query")
                unnest = inner.args.get("unnest")
                field = inner.args.get("field")
                if query:
                    right = self.sql(query)
                elif unnest:
                    right = self.in_unnest_op(unnest)
                elif field:
                    right = self.sql(field)
                else:
                    right = f"({self.expressions(inner, dynamic=True, new_line=True, skip_first=True, skip_last=True)})"
                global_token = " GLOBAL" if inner.args.get("is_global") else ""
                return f"{self.sql(inner, 'this')}{global_token} NOT IN {right}"
            return super().not_sql(expression)

        def cast_sql(self, expression: exp.Cast, safe_prefix: str | None = None) -> str:
            # A typed literal keeps its literal spelling: DATE '2024-01-02'.
            if expression.meta.get("typed_literal"):
                return f"{self.sql(expression, 'to')} {self.sql(expression, 'this')}"
            return super().cast_sql(expression, safe_prefix)

        def subquery_sql(self, expression: exp.Subquery, sep: str = " AS ") -> str:
            # A derived table written ``(...) alias`` keeps that spelling.
            return super().subquery_sql(expression, " " if expression.meta.get("bare_alias") else sep)

        def ordered_sql(self, expression: exp.Ordered) -> str:
            # A NULL order the caller stated is written even where it is the default.
            if expression.meta.get("explicit_nulls"):
                direction = " DESC" if expression.args.get("desc") else " ASC"
                nulls = " NULLS FIRST" if expression.args.get("nulls_first") else " NULLS LAST"
                return f"{self.sql(expression, 'this')}{direction}{nulls}"
            return super().ordered_sql(expression)

        def values_sql(self, expression: exp.Values, values_as_table: bool = True) -> str:
            # A derived VALUES table written as ``(VALUES (a),(b)) name(cols)``.
            if not expression.meta.get("bare_alias") or not expression.args.get("alias"):
                return super().values_sql(expression, values_as_table)
            rows = expression.meta.get("row_separator", ", ").join(self.sql(row) for row in expression.expressions)
            return f"(VALUES {rows}) {self.sql(expression, 'alias')}"


def render(node: exp.Expression) -> str:
    """The node as PostgreSQL-canonical SQL text."""
    return CanonicalPostgres().generate(node)


def fragment(sql: str | exp.Expression) -> exp.Expression:
    """An already-rendered canonical SQL fragment as an opaque leaf node."""
    return sql if isinstance(sql, exp.Expression) else exp.Var(this=sql)


def call(name: str, *args: exp.Expression) -> exp.Anonymous:
    """A function call that keeps its written name (``MOD``, ``DATE_DIFF``)."""
    return exp.Anonymous(this=name, expressions=list(args))


def number(value: int | float | str) -> exp.Literal:
    return exp.Literal.number(value)


def paren(node: exp.Expression) -> exp.Paren:
    return exp.Paren(this=node)


def not_equal(left: exp.Expression, right: exp.Expression, *, spelling: str = "!=") -> exp.NEQ:
    """``left != right``; ``spelling="<>"`` keeps a builder's established ``<>``."""
    node = exp.NEQ(this=left, expression=right)
    node.meta["spelling"] = spelling
    return node


def typed_literal(type_name: str, text: str) -> exp.Cast:
    """``DATE 'x'`` / ``TIMESTAMP 'x'`` as a node that keeps that spelling."""
    node = exp.Cast(this=exp.Literal.string(text), to=exp.DataType.build(type_name, dialect="postgres"))
    node.meta["typed_literal"] = True
    return node


def window(
    function: exp.Expression, partition: list[exp.Expression], order_key: exp.Expression,
    spec: exp.WindowSpec | None = None,
) -> exp.Window:
    """``function OVER ([PARTITION BY ...] ORDER BY key [frame])``."""
    return exp.Window(
        this=function, partition_by=partition or None,
        order=exp.Order(expressions=[exp.Ordered(this=order_key)]), spec=spec,
    )


def rows_frame(preceding: int | str, *, kind: str = "ROWS", end: int | str = "CURRENT ROW") -> exp.WindowSpec:
    """``ROWS BETWEEN <n> PRECEDING AND CURRENT ROW`` (or a RANGE / UNBOUNDED frame)."""
    start = "UNBOUNDED" if preceding == "UNBOUNDED" else number(preceding)
    if end == "CURRENT ROW":
        return exp.WindowSpec(kind=kind, start=start, start_side="PRECEDING", end="CURRENT ROW")
    return exp.WindowSpec(kind=kind, start=start, start_side="PRECEDING", end=number(end), end_side="PRECEDING")


def case_when_only(condition: exp.Expression, then: exp.Expression) -> exp.Case:
    """``CASE WHEN c THEN x END`` (no ELSE)."""
    return exp.Case(ifs=[exp.If(this=condition, true=then)])


def case_when(condition: exp.Expression, then: exp.Expression, otherwise: exp.Expression | None = None) -> exp.Case:
    """``CASE WHEN c THEN x ELSE <otherwise or NULL> END``."""
    return exp.Case(ifs=[exp.If(this=condition, true=then)], default=otherwise if otherwise is not None else exp.Null())


def ordered(expression: exp.Expression, direction: str, nulls_first: bool | None = None) -> exp.Ordered:
    """``<expression> ASC|DESC [NULLS FIRST|LAST]``; without ``nulls_first`` the direction's default."""
    desc = direction.upper() == "DESC"
    if nulls_first is None:
        return exp.Ordered(this=expression, desc=desc, nulls_first=desc)
    node = exp.Ordered(this=expression, desc=desc, nulls_first=nulls_first)
    node.meta["explicit_nulls"] = True
    return node


def bare_alias(node: exp.Subquery | exp.Values, *, row_separator: str | None = None) -> exp.Expression:
    """A derived table aliased without ``AS``: ``(...) name``; VALUES rows may keep a written separator."""
    node.meta["bare_alias"] = True
    if row_separator is not None:
        node.meta["row_separator"] = row_separator
    return node
