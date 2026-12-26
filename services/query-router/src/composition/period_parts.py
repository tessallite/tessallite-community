"""A time comparison answered from governed parts (Bug-11028).

The second kind of program answered from parts, next to complex SQL
(``complex_sql_split``): the report cells and each member list are answered as
governed queries of their own, staged in working tables, and the period
operations of ``rewrite.period_operations`` run over them in the working area.
The cells can then come from an aggregate; the member list is read from the
source, as today's statement reads it.

This module decides nothing from the aggregate inventory. It writes the cells
query from the user's statement and proves, statement against statement, that
each part is the part today's statement reads (``prove_cells``,
``prove_members``) and that the working area computes the source's result over
the staged values (``combine_is_exact``). Anything not proven is answered from
the source as one statement. Design:
``work/issue-tackling-plans/bug-11028-period-aggregate-composition-design.md``.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import sqlglot
from sqlglot import exp

from shared.db.runtime_workarea import WORKAREA_SCHEMA
from src.composition.complex_sql_split import SplitPart
from src.rewrite.period_composition import CELLS_RELATION, PeriodComposition

# Operations whose result depends on the database's decimal scale, rounding or
# floating-point behaviour. Sums, minimum, maximum, counts, previous and next
# members and the integer position arithmetic of the period maps are exact on
# every database; these are not, so a combine that holds one stays on the source.
_INEXACT = (
    exp.Div, exp.IntDiv, exp.Mul, exp.Pow, exp.Round, exp.Floor, exp.Ceil,
    exp.Sqrt, exp.Exp, exp.Ln, exp.Log,
)
# Aggregates and window functions the period operations use that select or
# total existing values, or number members by their order.
# A measure's own function, as a model query names it.
_FUNCTIONS = {
    "sum": lambda node: exp.Sum(this=node),
    "count": lambda node: exp.Count(this=node),
    "min": lambda node: exp.Min(this=node),
    "max": lambda node: exp.Max(this=node),
    "avg": lambda node: exp.Avg(this=node),
}
_EXACT_AGGREGATES = (exp.Sum, exp.Min, exp.Max, exp.Count, exp.DenseRank, exp.Lag, exp.Lead)


@dataclass(frozen=True)
class PeriodPartsPlan:
    """The parts of one time-comparison statement and their combine."""

    cells: SplitPart
    # Private cell column of today's statement -> staged column (``c<j>``).
    cell_columns: Mapping[str, str]
    members: tuple[tuple[SplitPart, str], ...]  # (part, placeholder relation)
    combine_sql: str


def _norm(node: exp.Expression | None) -> str | None:
    return None if node is None else node.sql(dialect="postgres")


def _conjuncts(node: exp.Expression | None) -> list[exp.Expression]:
    if node is None:
        return []
    while isinstance(node, exp.Paren):
        node = node.this
    if isinstance(node, exp.And):
        return _conjuncts(node.this) + _conjuncts(node.expression)
    return [node]


def _names(node: exp.Expression) -> set[str]:
    return {column.name.casefold() for column in node.find_all(exp.Column)}


def write_cells_statement(
    raw_query: str,
    *,
    dialect: str,
    bases: Mapping[str, str],
    aggregations: Mapping[str, str],
    lifted: frozenset[str],
    selected: frozenset[str],
    statement: exp.Expression | None = None,
) -> SplitPart | None:
    """The model query of the report cells, or ``None`` when it cannot be written.

    ``bases`` names, per time comparison (case-folded), its base measure;
    ``aggregations`` gives each measure's own function (case-folded name), so
    a measure named bare is asked with it, as a model query names it. The
    query groups by the report's fields and the period fields chosen only by a
    filter (``selected``), keeps the report's conditions without those on the
    lifted period fields, and selects every grouped field, every value of the
    report that holds no time comparison, and each comparison's base measure
    with the comparison's own function. A grouped field keeps its own name (an
    alias would make it a passthrough expression the matcher does not
    serve); every other output is named ``c<j>``.
    """
    try:
        tree = sqlglot.parse_one(raw_query, read=dialect) if statement is None else statement
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
        return None
    if not isinstance(tree, exp.Select) or any(
        tree.args.get(key) for key in ("with_", "having", "distinct", "joins", "laterals", "qualify")
    ):
        return None
    source = tree.args.get("from_")
    if source is None or not isinstance(source.this, exp.Table):
        return None
    if any(node is not tree for node in tree.find_all(exp.Select)) or tree.find(exp.Star, exp.Window):
        return None
    lifted_names = {name.casefold() for name in lifted}
    items = [item.this if isinstance(item, exp.Alias) else item for item in tree.expressions]

    group = tree.args.get("group")
    if group is not None and any(group.args.get(k) for k in ("grouping_sets", "cube", "rollup", "totals")):
        return None
    grouped: list[exp.Expression] = []
    for node in (group.expressions if group is not None else []):
        if isinstance(node, exp.Literal) and node.is_int:
            position = int(node.this) - 1
            if not 0 <= position < len(items):
                return None
            node = items[position]
        grouped.append(node.copy())
    for name in sorted(selected):
        grouped.append(exp.column(name, quoted=True))

    outputs: list[exp.Expression] = []
    seen: set[str] = set()

    def add(node: exp.Expression) -> None:
        text = _norm(node)
        if text not in seen:
            seen.add(text)
            outputs.append(node.copy())

    def holds_comparison(node: exp.Expression) -> bool:
        return any(column.name.casefold() in bases for column in node.find_all(exp.Column))

    def base_of(node: exp.Expression) -> exp.Expression:
        def swap(column: exp.Expression) -> exp.Expression:
            if isinstance(column, exp.Column) and column.name.casefold() in bases:
                return exp.column(bases[column.name.casefold()], quoted=True)
            return column
        return node.copy().transform(swap)

    def with_function(node: exp.Expression) -> exp.Expression | None:
        """A bare measure with its own function; ``None`` when it has none."""
        if not isinstance(node, exp.Column) or node.name.casefold() not in aggregations:
            return node
        function = _FUNCTIONS.get(aggregations[node.name.casefold()])
        return None if function is None else function(node.copy())

    def collect(node: exp.Expression) -> bool:
        if not holds_comparison(node):
            if node.find(exp.Column) is not None:
                if isinstance(node, exp.Column) and node.name.casefold() in aggregations:
                    node = with_function(node)
                    if node is None:
                        return False
                add(node)
            return True
        if isinstance(node, exp.Column):
            base = with_function(base_of(node))
            if base is None:
                return False
            add(base)
            return True
        if isinstance(node, exp.AggFunc) and isinstance(node.this, exp.Column):
            add(base_of(node))
            return True
        return all(collect(child) for child in node.iter_expressions())

    for node in grouped:
        if holds_comparison(node):
            return None
        add(node)
    if not all(collect(item) for item in items):
        return None
    kept = [
        term.copy() for term in _conjuncts(tree.args["where"].this if tree.args.get("where") else None)
        if not _names(term) & lifted_names
    ]
    if any(holds_comparison(term) for term in kept):
        return None
    names = [
        node.name if isinstance(node, exp.Column) else f"c{index}"
        for index, node in enumerate(outputs)
    ]
    if len({name.casefold() for name in names}) != len(names):
        return None
    statement = exp.select(*[
        node if isinstance(node, exp.Column) else exp.alias_(node, name, quoted=True)
        for node, name in zip(outputs, names)
    ]).from_(source.this.copy())
    if kept:
        statement = statement.where(exp.and_(*kept))
    if grouped:
        statement = statement.group_by(*grouped)
    return SplitPart(
        sql=statement.sql(dialect=dialect),
        output_names=tuple(names),
        aggregates=tuple(
            node.key.lower() if isinstance(node, exp.AggFunc) else None for node in outputs
        ),
    )


def _shape(select: exp.Select) -> tuple:
    group = select.args.get("group")
    return (
        _norm(select.args.get("from_")),
        tuple(_norm(join) for join in select.args.get("joins") or []),
        frozenset(_norm(term) for term in _conjuncts(
            select.args["where"].this if select.args.get("where") else None)),
        frozenset(_norm(node) for node in (group.expressions if group is not None else [])),
        _norm(select.args.get("having")),
        bool(select.args.get("distinct")),
        _norm(select.args.get("limit")),
        _norm(select.args.get("order")),
    )


def prove_cells(
    composition: PeriodComposition, cells: SplitPart, cells_source_sql: str,
) -> dict[str, str] | None:
    """Which staged column (``c<position>``) holds each of today's cells, or ``None``.

    ``cells_source_sql`` is the cells part rendered by the source builder. It is
    today's cells statement when both read the same tables, joins, conditions
    and grouping, and every cell of today's statement is one of its outputs.
    A cell that cannot be rebuilt from staged rows (a placeholder of a
    semi-additive base or a running distinct count, an unknown function, a
    distinct count) is not proven.
    """
    if composition.cells_sql is None or composition.outer_predicates:
        return None
    try:
        today = sqlglot.parse_one(composition.cells_sql, read="postgres")
        written = sqlglot.parse_one(cells_source_sql, read="postgres")
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
        return None
    if not isinstance(today, exp.Select) or not isinstance(written, exp.Select):
        return None
    if today.find(exp.Anonymous) is not None or any(
        isinstance(node.this, exp.Distinct) for node in today.find_all(exp.Count)
    ):
        return None
    if _shape(today) != _shape(written):
        return None
    positions = {name.casefold(): index for index, name in enumerate(cells.output_names)}
    outputs = {}
    for item in written.expressions:
        name = item.alias if isinstance(item, exp.Alias) else item.name if isinstance(item, exp.Column) else None
        if name is None or name.casefold() not in positions:
            return None
        value = item.this if isinstance(item, exp.Alias) else item
        outputs.setdefault(_norm(value), f"c{positions[name.casefold()]}")
    mapping = {}
    for name, text in composition.cells.items():
        column = outputs.get(_norm(sqlglot.parse_one(text, read="postgres")))
        if column is None:
            return None
        mapping[name] = column
    return mapping


def prove_members(today_rows_sql: str, member_source_sql: str, *, probe_limit: int | None = None) -> bool:
    """The member part renders exactly the member statement today's statement reads."""
    try:
        expected = sqlglot.parse_one(today_rows_sql, read="postgres")
        if probe_limit is not None:
            expected = expected.limit(probe_limit)
        return _norm(expected) == _norm(
            sqlglot.parse_one(member_source_sql, read="postgres"),
        )
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
        return False


def combine_is_exact(combine_sql: str, composition: PeriodComposition) -> bool:
    """The combine performs only operations exact on every database.

    It runs in the working area instead of the source (constitution 4.14). A
    division, multiplication, power, rounding, average or unknown function is
    not proven to give the source's result there.
    """
    try:
        tree = sqlglot.parse_one(combine_sql, read="postgres")
    except (sqlglot.errors.ParseError, sqlglot.errors.TokenError):
        return False
    # Only the router-generated calendar index works on bounded dates
    # and integral period keys. Keep the refusal for report arithmetic.
    indices = {sqlglot.parse_one(sql, read="postgres") for sql in composition.calendar_indices}
    for node in tree.walk(prune=lambda item: item in indices):
        if node in indices:
            continue
        if isinstance(node, (*_INEXACT, exp.Anonymous)):
            return False
        if isinstance(node, exp.AggFunc) and not isinstance(node, _EXACT_AGGREGATES):
            return False
    return True


def render_combine(
    plan: PeriodPartsPlan, relations: Sequence[str], row_bound: int,
    *, schema: str = WORKAREA_SCHEMA,
) -> str:
    """The combine over the staged working tables, bounded to ``row_bound`` rows.

    ``relations`` are the working tables of the cells and of each member list,
    in the plan's order, in ``schema`` (the working area). Every relation the
    result reads is one of them.
    """
    cells_relation, member_relations = relations[0], relations[1:]
    by_placeholder: dict[str, exp.Expression] = {
        CELLS_RELATION: exp.select(*[
            exp.alias_(exp.column(column, quoted=True), name, quoted=True)
            for name, column in plan.cell_columns.items()
        ]).from_(exp.table_(cells_relation, db=schema, quoted=True)),
    }
    for (part, placeholder), relation in zip(plan.members, member_relations, strict=True):
        by_placeholder[placeholder] = exp.select(*[
            exp.alias_(exp.column(f"c{index}", quoted=True), name, quoted=True)
            for index, name in enumerate(part.output_names)
        ]).from_(exp.table_(relation, db=schema, quoted=True))

    def substitute(node: exp.Expression) -> exp.Expression:
        if isinstance(node, exp.Table) and not node.args.get("db") and node.name in by_placeholder:
            return exp.Subquery(
                this=by_placeholder[node.name].copy(),
                alias=exp.TableAlias(this=exp.to_identifier(node.alias_or_name, quoted=True)),
            )
        return node

    statement = sqlglot.parse_one(plan.combine_sql, read="postgres").transform(substitute)
    staged = {cells_relation, *member_relations}
    if any(table.text("db") != schema or table.name not in staged
           for table in statement.find_all(exp.Table)):
        raise ValueError("the combine reads a relation that is not a working table")
    own = statement.args.get("limit")
    count = own.expression if own is not None else None
    if own is not None and not (isinstance(count, exp.Literal) and count.is_int):
        raise ValueError("the combine's own limit is not a plain count")
    bound = row_bound if count is None else min(int(count.this), row_bound)
    return statement.limit(bound, copy=False).sql(dialect="postgres")


__all__ = [
    "PeriodPartsPlan",
    "combine_is_exact",
    "prove_cells",
    "prove_members",
    "render_combine",
    "write_cells_statement",
]
