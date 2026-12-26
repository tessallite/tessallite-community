"""Answer a statement that uses a finished value anywhere SQL allows a value.

A time comparison (last year's sales, year to date) has a value only for a
group of a grouped SELECT. The grouped SELECT writer completes it there. A
statement can use that value in a window function, a WITH query, a set
operation or a calculation. So each SELECT that reads a comparison from the
model is split in two:

* the inner SELECT is the flat, grouped model query: the group keys and every
  aggregate the statement asks for, under private names. It is bound and
  written like any other query of the caller, with the checks of its periods;
* the caller's own SELECT stays as it was written, over those finished values.

A closing balance (a semi-additive measure) named alone in a grouped SELECT is
such a finished value too, and is completed the same way. Inside an aggregate
function, or in a SELECT of rows, its name is the value of each row, which the
model relation serves.

A calculation inside the function (``SUM(m * 2)``, ``FILTER``, a percentile)
reads the rows of the comparison's periods. The inner SELECT names the measure
alone and carries the written aggregate to the writer (``written_statistic``).
"""
from __future__ import annotations

import dataclasses
from typing import Any, Callable

import sqlglot
from sqlglot import exp

from shared.schemas.measure_kinds import is_calculated, is_semi_additive, is_time_variant
from shared.semantic.calculated_columns import single_value_statistics
from shared.semantic.calculated_expression import guard_query_divisions
from src.ir.logical_query import BoundQuery, SemanticBindingError, UnsupportedSQL, raw_query_statement
from src.rewrite.calculated_in_statement import (
    _aggregates, _column_key, _completed_by_writer, _group_keys, _identifier, _in_row_clause,
    _output_name, _own_columns, _reads_output_alias,
)
from src.rewrite.dialects import CANONICAL, dialect_capability

_VALUE = "__cmp_"
_RELATION = "__completed_"
# Comparisons whose value is a change or an average of finished values.
VALUE_KINDS = frozenset({"yoy_growth", "yoy_growth_pct", "pct_change", "cagr", "moving_avg_n"})
_ROW_STATISTICS = {
    exp.Sum: "SUM", exp.Avg: "AVG", exp.Min: "MIN", exp.Max: "MAX", exp.Count: "COUNT",
}
_KEEPS_VALUE = frozenset({"SUM", "AVG", "MIN", "MAX"})
# Functions that skip empty input, so a condition can be written into it.
_SKIPS_NULL = (
    exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Count, exp.Stddev, exp.StddevSamp, exp.StddevPop,
    exp.Variance, exp.VariancePop, exp.Median, exp.GroupConcat, exp.LogicalOr, exp.LogicalAnd,
    exp.PercentileCont, exp.PercentileDisc, exp.Mode,
)
_EMPTY_STAYS_EMPTY = (
    exp.Column, exp.Identifier, exp.Literal, exp.Paren, exp.Add, exp.Sub, exp.Mul, exp.Div,
    exp.Mod, exp.Neg, exp.Cast, exp.DataType, exp.DataTypeParam, exp.Nullif, exp.Distinct,
    exp.Abs, exp.Round,
)


def _refused(name: str, reason: str, kind: str = "time comparison") -> UnsupportedSQL:
    return UnsupportedSQL(f"The {kind} {name!r} {reason}.")


def is_closing_balance(measure: Any) -> bool:
    """A semi-additive measure of a source column, not a comparison of one."""
    return (
        measure is not None and is_semi_additive(measure)
        and not is_time_variant(measure) and not is_calculated(measure)
    )


@dataclasses.dataclass(frozen=True)
class FieldKinds:
    """What a name of the caller's model is. ``resolve`` returns the dimension
    or the measure the caller's own surface gives the name."""

    resolve: Callable[[str], tuple[Any, Any]]

    def is_comparison(self, name: str) -> bool:
        measure = self.resolve(name)[1]
        return measure is not None and is_time_variant(measure)

    def is_balance(self, name: str) -> bool:
        return is_closing_balance(self.resolve(name)[1])

    def is_measure(self, name: str) -> bool:
        return self.resolve(name)[1] is not None

    def is_field(self, name: str) -> bool:
        return any(field is not None for field in self.resolve(name))

    def is_period(self, name: str) -> bool:
        from src.rewrite.calendar_support import _is_time_dimension

        dimension = self.resolve(name)[0]
        return dimension is not None and _is_time_dimension(dimension)


def _model_reads(select: exp.Select, model_ids: set[int]) -> list[exp.Column]:
    """The columns *select* reads from the model itself. A name a WITH query or
    a derived table publishes is not a read of the model."""
    sources = [
        source.this for source in [select.args.get("from_"), *(select.args.get("joins") or [])]
        if source is not None
    ]
    model = [source for source in sources if id(source) in model_ids]
    if not model:
        return []
    names = {_identifier(source.args["alias"].this if source.args.get("alias") else source.this)
             for source in model}
    return [
        column for column in _own_columns(select)
        if not _reads_output_alias(column, select)
        and (_identifier(column.args["table"]) in names if column.table else len(sources) == 1)
    ]


def _is_grouped_value(column: exp.Column, select: exp.Select) -> bool:
    """Whether *column* stands in a grouped SELECT outside every aggregate, key
    and row condition: there a measure's name is its value for the group."""
    aggregates = _aggregates(select)
    return (
        (bool(aggregates) or any(select.args.get(part) is not None for part in ("group", "having")))
        and not any(node is column for aggregate in aggregates for node in aggregate.walk())
        and column.find_ancestor(exp.Group) is None and not _in_row_clause(column, select)
        and _column_key(column) not in _group_keys(select)
    )


def balances_without_row_value(
    tree: exp.Expression, model_ids: set[int], names: set[str],
) -> set[str]:
    """Of the semi-additive measures *names* (lower case), those the statement
    reads from the model where the value of one row is not what the name means:
    alone in a grouped SELECT, or in a condition on the rows."""
    return {
        column.name.casefold()
        for select in tree.find_all(exp.Select) for column in _model_reads(select, model_ids)
        if column.name.casefold() in names
        and (_in_row_clause(column, select) or _is_grouped_value(column, select))
    }


def comparison_leaves(
    tree: exp.Expression, model_ids: set[int], fields: FieldKinds,
) -> list[exp.Select]:
    """The SELECTs that read a finished value from the model itself: a time
    comparison, or a closing balance named alone in a grouped SELECT."""
    return [
        select for select in tree.find_all(exp.Select)
        if any(
            fields.is_comparison(column.name)
            or (fields.is_balance(column.name) and _is_grouped_value(column, select))
            for column in _model_reads(select, model_ids)
        )
    ]


def needs_completed_leaves(
    tree: exp.Expression, model_ids: set[int], fields: FieldKinds, *, nested: bool,
) -> bool:
    """Whether the statement uses a finished value beyond what the grouped
    SELECT writer completes. A flat statement does only through a function that
    is not one plain statistic of the measure, or a calculation of the SELECT
    list on a closing balance or on several finished values."""
    leaves = comparison_leaves(tree, model_ids, fields)
    return bool(leaves) and (nested or any(
        _reads_rows_beyond_writer(aggregate, fields) or (
            not _completed_by_writer(aggregate)
            and any(fields.is_comparison(column.name) for column in aggregate.find_all(exp.Column))
        )
        for leaf in leaves for aggregate in _aggregates(leaf)
    ) or any(
        _calculates_with_values(item, leaf, fields) for leaf in leaves for item in leaf.expressions
    ))


def _reads_rows_beyond_writer(aggregate: exp.Expression, fields: FieldKinds) -> bool:
    """Whether *aggregate* reads the rows in a way only the model relation
    serves: under a condition, with a dimension, or over a closing balance."""
    columns = [column.name for column in aggregate.find_all(exp.Column)]
    return not _completed_by_writer(aggregate) and not any(map(fields.is_comparison, columns)) and (
        isinstance(aggregate, exp.Filter)
        or any(fields.is_balance(name) or not fields.is_measure(name) for name in columns)
    )


def _calculates_with_values(item: exp.Expression, select: exp.Select, fields: FieldKinds) -> bool:
    if isinstance(item.unalias(), exp.Column):
        return False
    bare = [
        column.name for column in item.find_all(exp.Column)
        if fields.is_measure(column.name) and _is_grouped_value(column, select)
    ]
    return any(map(fields.is_balance, bare)) or (
        len(set(bare)) > 1 and any(map(fields.is_comparison, bare))
    )


@dataclasses.dataclass
class _Leaf:
    """One SELECT split into its model query and the caller's own SELECT."""

    relation: str
    inner: exp.Select
    names: list[str]
    written: dict[str, exp.Expression]


class _Splitter:
    def __init__(
        self, select: exp.Select, number: int, fields: FieldKinds,
        same: Callable[[exp.Expression, exp.Expression], exp.Expression],
    ) -> None:
        self.select = select
        self.relation = f"{_RELATION}{number}"
        self.is_comparison = fields.is_comparison
        self.is_measure = fields.is_measure
        self.is_field = fields.is_field
        self.is_period = fields.is_period
        self.is_balance = fields.is_balance
        self.fields = fields
        self.same = same
        # Aggregates of the rows, read beside the finished values.
        self.rows: dict[str, exp.Expression] = {}
        self.items: dict[str, exp.Expression] = {}
        self.written: dict[str, exp.Expression] = {}
        self.names: dict[str, str] = {}
        self.keys: dict[str, exp.Expression] = {}

    def _refused(self, reason: str) -> UnsupportedSQL:
        kind = "time comparison" if self.is_comparison(self.label) else "closing balance"
        return _refused(self.label, reason, kind)

    def _value(self, node: exp.Expression) -> exp.Column:
        """The finished value of *node*: a private column of the inner SELECT."""
        text = node.sql(dialect="postgres")
        name = self.names.get(text)
        if name is None:
            name = self.names[text] = f"{_VALUE}{len(self.names)}"
            self.items[name] = self._inner_item(node, name)
        return exp.column(name, table=self.relation, quoted=True)

    def _inner_item(self, node: exp.Expression, name: str) -> exp.Expression:
        columns = list(node.find_all(exp.Column))
        compared = [column for column in columns if self.is_comparison(column.name)]
        if isinstance(node, exp.Column) or not compared or _completed_by_writer(node):
            return node.copy()
        measure = compared[0]
        for column in columns:
            if self.is_measure(column.name) and _column_key(column) != _column_key(measure):
                raise _refused(measure.name, (
                    f"cannot be combined with {column.name!r} inside one function: they are read "
                    "from the rows of different periods. Combine the finished aggregates instead, "
                    f"for example SUM({column.name}) - SUM({measure.name})"
                ))
            if self.is_period(column.name):
                raise _refused(measure.name, (
                    f"is read from the rows of another period, so {column.name!r} inside the same "
                    "function has no single meaning. Put the condition on the period around the "
                    "finished aggregate, or in WHERE"
                ))
        if any(node.find_all(exp.Select)):
            raise _refused(measure.name, "cannot share a function with a subquery")
        self.written[name] = node.copy()
        # Named in the inner SELECT, so the caller's model decides whether the
        # field may be read; its own count is not used.
        for column in columns:
            if not self.is_measure(column.name):
                self._value(exp.Count(this=column.copy()))
        return measure.copy()

    def _resolved_keys(self) -> exp.Group | None:
        group = self.select.args.get("group")
        if group is None:
            return None
        group = group.copy()
        items = self.select.expressions
        aliases = {
            _identifier(item.args["alias"]): item.this for item in items if isinstance(item, exp.Alias)
        }

        def resolved(key: exp.Expression) -> exp.Expression:
            if isinstance(key, exp.Literal) and not key.is_string:
                if not 0 < int(key.this) <= len(items):
                    raise SemanticBindingError(f"GROUP BY position {key.this} is not in select list")
                return items[int(key.this) - 1].unalias().copy()
            # PostgreSQL reads an input field before an output alias.
            if isinstance(key, exp.Column) and not key.table and not self.is_field(key.name):
                return aliases.get(_column_key(key), key).copy()
            return key

        group.set("expressions", [resolved(key) for key in group.expressions])
        keys = list(group.expressions)
        for part in ("rollup", "cube", "grouping_sets"):
            for node in group.args.get(part) or []:
                keys.extend(node.find_all(exp.Column))
        for key in keys:
            self.keys.setdefault(key.sql(dialect="postgres"), key)
        return group

    def _outer(self, node: exp.Expression) -> exp.Expression:
        """*node* over the finished values: keys and aggregates are replaced."""
        if node.sql(dialect="postgres") in self.keys:
            return self._value(node)
        if any(node is a for a in self.aggregates):
            if _reads_rows_beyond_writer(node, self.fields):
                return self._of_rows(node)
            return self._value(node)
        if isinstance(node, exp.Query):
            return self._nested(node)
        if isinstance(node, exp.Column):
            if _reads_output_alias(node, self.select):
                return node
            if isinstance(node.this, exp.Star):
                raise self._refused("needs its fields named: write the columns instead of *")
            return self._value(node)
        if isinstance(node, exp.Star):
            raise self._refused("needs its fields named: write the columns instead of *")
        if isinstance(node, exp.Anonymous) and any(
            self.is_measure(column.name) and not any(
                any(part is column for part in a.walk()) for a in self.aggregates)
            for column in node.find_all(exp.Column)
        ):
            raise self._refused((
                f"cannot be read by {node.name!r} directly. Aggregate the measure first, for "
                "example with SUM"
            ))
        for key, child in list(node.args.items()):
            if isinstance(child, exp.Expression):
                node.set(key, self._outer(child))
            elif isinstance(child, list):
                node.set(key, [
                    self._outer(part) if isinstance(part, exp.Expression) else part for part in child
                ])
        return node

    def _of_rows(self, node: exp.Expression) -> exp.Column:
        """The value of an aggregate the model relation answers."""
        text = node.sql(dialect="postgres")
        if text not in self.rows:
            self.rows[text] = exp.alias_(node.copy(), f"{_VALUE}r{len(self.rows)}", quoted=True)
        return exp.column(self.rows[text].alias, table=f"{self.relation}_rows", quoted=True)

    def _rows_join(
        self, source: exp.Expression, where: exp.Expression | None, group: exp.Group | None,
    ) -> exp.Join:
        """The same groups of the same rows, read by the model relation, matched
        to the finished values on every group key."""
        relation = f"{self.relation}_rows"
        keys = [(self._value(key), exp.alias_(key.copy(), f"{_VALUE}k{number}", quoted=True))
                for number, key in enumerate(self.keys.values())]
        read = exp.Select(
            expressions=[*(key for _value, key in keys), *self.rows.values()],
        ).from_(source.copy(), copy=False)
        if where is not None:
            read.set("where", where.copy())
        if group is not None:
            read.set("group", group.copy())
        subquery = exp.Subquery(
            this=read, alias=exp.TableAlias(this=exp.to_identifier(relation, quoted=True)),
        )
        if not keys:
            return exp.Join(this=subquery, kind="CROSS")
        return exp.Join(this=subquery, side="LEFT", on=exp.and_(*(
            self.same(value, exp.column(key.alias, table=relation, quoted=True)) for value, key in keys
        ), copy=False))

    def _nested(self, query: exp.Expression) -> exp.Expression:
        """A subquery stays as written; it may name a group key of this SELECT."""
        source = self.select.args["from_"].this
        alias = _identifier(source.args["alias"].this if source.args.get("alias") else source.this)
        own = {
            _identifier(t.args["alias"].this if t.args.get("alias") else t.this)
            for t in query.find_all(exp.Table)
        }
        for column in list(query.find_all(exp.Column)):
            if not column.table or _identifier(column.args["table"]) != alias or alias in own:
                continue
            if column.sql(dialect="postgres") not in self.keys:
                raise self._refused((
                    f"is grouped, so a subquery can read only a grouped field and not {column.name!r}"
                ))
            column.replace(self._value(column))
        return query

    def split(self) -> _Leaf:
        select = self.select
        source = select.args["from_"].this
        self.label = next(
            c.name for test in (self.is_comparison, self.is_balance)
            for c in _own_columns(select) if test(c.name)
        )
        if select.args.get("joins") or select.args.get("laterals") or select.args.get("with_"):
            raise self._refused((
                "is read from the model joined to another relation. Read it in its own subquery "
                "with GROUP BY and join the result"
            ))
        self.aggregates = _aggregates(select)
        if not self.aggregates and select.args.get("group") is None:
            raise self._refused((
                "has one value for each group and no value for a row of the model. Add GROUP BY "
                "with the fields of the report"
            ))
        group = self._resolved_keys()
        for item in list(select.expressions):
            name = "" if isinstance(item, exp.Alias) else _output_name(item)
            if name:
                item.replace(exp.alias_(item.copy(), name, quoted=True))
        self.aggregates = _aggregates(select)
        where = select.args.get("where")
        having = select.args.get("having")
        for part in ("expressions", "having", "order", "windows", "distinct"):
            value = select.args.get(part)
            if isinstance(value, list):
                select.set(part, [self._outer(item) for item in value])
            elif isinstance(value, exp.Expression):
                select.set(part, self._outer(value))
        if group is not None and any(group.args.get(p) for p in ("rollup", "cube", "grouping_sets")):
            raise self._refused(
                "cannot be read with ROLLUP, CUBE or GROUPING SETS. Write one SELECT for each "
                "level and combine them with UNION ALL"
            )
        rows = self._rows_join(source, where, group) if self.rows else None
        inner = exp.Select(expressions=[
            exp.alias_(item, name, quoted=True) for name, item in self.items.items()
        ]).from_(source.copy(), copy=False)
        if where is not None:
            inner.set("where", where.copy())
        if group is not None:
            inner.set("group", group)
        having = select.args.get("having")
        select.set("group", None)
        select.set("having", None)
        select.set("where", exp.Where(this=having.this.copy()) if having is not None else None)
        select.set("from_", exp.From(this=exp.Subquery(
            # Stands for the finished values until they are written.
            this=exp.Select(expressions=[
                exp.alias_(exp.Null(), name, quoted=True) for name in self.items
            ]),
            alias=exp.TableAlias(this=exp.to_identifier(self.relation, quoted=True)),
        )))
        if rows is not None:
            select.set("joins", [rows])
        return _Leaf(self.relation, inner, list(self.items), self.written)


async def substitute_completed_leaves(
    bound_query: BoundQuery, db: Any, *, target_dialect: str, security_column_owners=None,
    allow_fanout: bool = False, source_tables: dict[Any, Any] | None = None,
) -> str:
    """The caller's statement over the finished values of its comparisons."""
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.rewrite.dialects import render_tree_for_dialect
    from src.rewrite.fact_grain_sql import _null_safe_eq
    from src.rewrite.model_relation import (
        _model_reference_names, complete_model_read, parse_passthrough, substitute_model_relation,
    )
    from src.rewrite.model_scope import model_table_ids

    logical = bound_query.logical_query
    if not dialect_capability(logical.input_dialect, CANONICAL):
        raise SemanticBindingError("A nested time comparison or closing balance requires PostgreSQL syntax.")
    surface = bound_query.binding_surface
    measures = {m.name.casefold(): m for m in surface.resolved_measures}
    dimensions = {d.name.casefold(): d for d in surface.resolved_dimensions}

    def resolve(name: str) -> tuple[Any, Any]:
        dimension = dimensions.get(name.casefold())
        return dimension, None if dimension is not None else measures.get(name.casefold())

    fields = FieldKinds(resolve)
    tree = guard_query_divisions(parse_passthrough(
        logical.raw_query, "postgres", statement=raw_query_statement(logical),
    ))
    model_ids = model_table_ids(tree, _model_reference_names(bound_query))
    leaves = [
        _Splitter(
            select, number, fields, lambda left, right: _null_safe_eq(left, right, target_dialect),
        ).split()
        # A SELECT inside another one first: the outer one then carries it along.
        for number, select in enumerate(reversed(
            comparison_leaves(tree, model_ids, fields)))
    ]
    if not leaves:
        raise SemanticBindingError("The finished measure no longer matches its bound statement.")

    completed: dict[str, exp.Expression] = {}
    for leaf in leaves:
        inner_query = parse_sql_to_ir(
            leaf.inner.sql(dialect="postgres"), logical.model_id,
            protocol=logical.protocol, input_dialect="postgres",
        )
        if inner_query.has_complex_sql:
            raise UnsupportedSQL(
                "A SELECT that reads a time comparison or a closing balance from the model cannot hold a "
                "subquery in its WHERE or GROUP BY. Read the measure in its own subquery and filter "
                "the result."
            )
        inner_query.relation_aliases = logical.relation_aliases
        _bound, completed[leaf.relation] = await complete_model_read(
            bound_query, db, leaf.inner, inner_query, written_aggregates=leaf.written,
            security_column_owners=security_column_owners, allow_fanout=allow_fanout,
            source_tables=source_tables,
        )

    if model_table_ids(tree, _model_reference_names(bound_query)):
        # The rest of the statement reads the model's rows: the model relation
        # serves it, with the finished values standing aside as constants.
        text = tree.sql(dialect="postgres")
        served = await substitute_model_relation(
            dataclasses.replace(
                bound_query, logical_query=dataclasses.replace(
                    logical, raw_query=text, has_complex_sql=True,
                ),
                completed_model_derivation=False,
            ), db, target_dialect="postgres", source_tables=source_tables,
            security_column_owners=security_column_owners, force_relation=True,
        )
        if served is None:
            raise SemanticBindingError("Cannot serve the rest of this statement over its model relation.")
        tree = sqlglot.parse_one(served, read="postgres")
    for subquery in list(tree.find_all(exp.Subquery)):
        values = completed.pop(subquery.alias, None)
        if values is not None:
            subquery.set("this", values)
    if completed:
        raise SemanticBindingError("A finished measure was lost while the statement was written.")
    # A label per output is not proved through these levels.
    bound_query.source_evidence.output_measures = None
    bound_query.source_evidence.output_dimensions = None
    return render_tree_for_dialect(guard_query_divisions(tree), target_dialect, pg_canonical=True)


def _with_condition(aggregate: exp.Expression, name: str) -> exp.Expression:
    """*aggregate* with its FILTER written as a condition on its own input."""
    if not isinstance(aggregate, exp.Filter):
        return aggregate.copy()
    condition, aggregate = aggregate.expression.this, aggregate.this.copy()

    def when(value: exp.Expression) -> exp.Expression:
        return exp.Case(ifs=[exp.If(this=condition.copy(), true=value.copy())])

    function = aggregate.this if isinstance(aggregate, exp.WithinGroup) else aggregate
    if not isinstance(function, _SKIPS_NULL):
        raise _refused(name, f"cannot be used with FILTER in {function.sql_name()}")
    if isinstance(aggregate, exp.WithinGroup):
        for item in aggregate.expression.expressions:
            item.set("this", when(item.this))
        return aggregate
    argument = aggregate.this
    if isinstance(argument, exp.Order):
        argument = argument.this
    if isinstance(argument, exp.Distinct):
        argument.set("expressions", [when(part) for part in argument.expressions])
    elif isinstance(argument, exp.Star):
        aggregate.set("this", when(exp.Literal.number(1)))
    else:
        argument.replace(when(argument))
    return aggregate


def written_statistic(
    aggregate: exp.Expression, *, name: str, kind: str, reads_rows: bool,
    row_value: Callable[[], str], group_value: Callable[[str], str],
    statistic: Callable[[str, str], str], over_rows: Callable[[str], str],
    allowed: Callable[[str], Any], field: Callable[[str], str | None],
) -> str:
    """The SQL of *aggregate*, which calculates with the comparison *name*.

    ``reads_rows``: the comparison is a statistic of the rows of its periods.
    Otherwise it is one finished value per group. ``statistic`` completes a
    function of a row value over the periods, ``over_rows`` a whole aggregate,
    ``allowed`` refuses a function this kind of comparison cannot rebuild.
    """
    unconditional = aggregate.this if isinstance(aggregate, exp.Filter) else aggregate
    aggregate = _with_condition(aggregate, name)
    function = aggregate.this if isinstance(aggregate, exp.WithinGroup) else aggregate
    argument = function.this
    distinct = isinstance(argument, exp.Distinct)
    label = _ROW_STATISTICS.get(type(function), function.sql_name().upper())
    if distinct:
        if label != "COUNT" or len(argument.expressions) != 1:
            if label not in ("MIN", "MAX"):
                raise _refused(name, f"cannot be used in {label} with DISTINCT and a calculation")
        else:
            label = "COUNT_DISTINCT"
        argument = argument.expressions[0]

    def replaced(node: exp.Expression, value: str) -> exp.Expression:
        def one(part: exp.Expression) -> exp.Expression:
            if not isinstance(part, exp.Column):
                return part
            sql = value if part.name.casefold() == name.casefold() else field(part.name)
            if sql is None:
                raise _refused(name, f"cannot read {part.name!r} inside the same function")
            return exp.Paren(this=sqlglot.parse_one(sql, read="postgres"))
        return node.copy().transform(one)

    others = [c.name for c in aggregate.find_all(exp.Column) if c.name.casefold() != name.casefold()]
    calculated = not isinstance(
        unconditional.expression.expressions[0].this if isinstance(unconditional, exp.WithinGroup)
        else unconditional.this, exp.Column,
    )
    if not reads_rows or (kind in VALUE_KINDS and calculated):
        if others:
            raise _refused(name, (
                f"has one value for each group and cannot be combined inside one function with "
                f"{others[0]!r}"
            ))
        value = replaced(argument, group_value(label if label in _KEEPS_VALUE else "")).sql(dialect="postgres")
        if label in _KEEPS_VALUE:
            return value
        if not reads_rows and label.casefold() in single_value_statistics(value):
            return single_value_statistics(value)[label.casefold()]
        if not reads_rows and isinstance(function, (exp.PercentileCont, exp.PercentileDisc, exp.Median)):
            ordered = aggregate.expression.expressions[0].this if isinstance(aggregate, exp.WithinGroup) else argument
            return replaced(ordered, group_value("")).sql(dialect="postgres")
        raise _refused(name, f"has one value for each group; {label} of a calculation on it is not supported")

    row = row_value()
    if label in _KEEPS_VALUE or label in ("COUNT", "COUNT_DISTINCT"):
        value = statistic(label, replaced(argument, row).sql(dialect="postgres"))
        if all(isinstance(node, _EMPTY_STAYS_EMPTY) for node in argument.walk()):
            return value
        # A period without rows is one empty value, as after a LEFT JOIN: a
        # calculation such as COALESCE(m, 0) gives it a value of its own. The
        # finished comparison is that empty value, in the measure's own type.
        nothing = sqlglot.parse_one(group_value(""), read="postgres")
        empty = argument.copy().transform(
            lambda part: part if not isinstance(part, exp.Column)
            else exp.Paren(this=nothing.copy()) if part.name.casefold() == name.casefold() else exp.Null(),
        ).sql(dialect="postgres")
        if label not in _KEEPS_VALUE:
            empty = single_value_statistics(empty)["count"]
        rows = over_rows("COUNT(*)")
        return f"CASE WHEN COALESCE({rows}, 0) = 0 THEN {empty} ELSE {value} END"
    allowed(label)
    return over_rows(replaced(aggregate, row).sql(dialect="postgres"))
