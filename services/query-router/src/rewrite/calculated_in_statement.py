"""Write calculated measures into a caller's statement as their formula.

A statement served over the model relation keeps the caller's own SQL, so every
function, clause and nested query works there as in PostgreSQL. The relation
holds one row per fact row. A calculated measure is a formula over measures of
the model, so its references are replaced by that formula:

* calculated per row: the formula is a value of each row, and the function
  written around it runs over the rows;
* calculated as written: the formula reads aggregated measures, so there is one
  value per group. A function around it reads a set of that one value
  (``single_value_statistics``).

The measures a formula reads are projected by the relation under private names,
so they can neither be read by the caller nor collide with a caller's name.
"""
from __future__ import annotations

import copy
from typing import Any, Sequence

import sqlglot
from sqlglot import exp

from shared.aggregate_quantiles import aggregate_sql
from shared.schemas.measure_kinds import (
    calculation_mode, default_aggregation, is_calculated, is_time_variant,
)
from shared.semantic.calculated_columns import (
    render_calculated_row_with_operand, render_calculated_with_operand, single_value_statistics,
)
from src.ir.logical_query import BoundQuery, SemanticBindingError, UnsupportedSQL, raw_query_statement
from src.rewrite.dialects import CANONICAL, dialect_capability

_OPERAND_PREFIX = "__calc_input_"
_WRAPPERS = (exp.Filter, exp.WithinGroup)
# Functions the grouped SELECT writer completes itself over the bare measure.
_COMPLETED_FUNCTIONS = (
    exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Stddev, exp.StddevSamp, exp.StddevPop,
    exp.Variance, exp.VariancePop,
)
# Functions that return the value itself over a set of one value.
_VALUE_FUNCTIONS = (
    exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Median, exp.AnyValue, exp.LogicalOr, exp.LogicalAnd,
    exp.GroupConcat, exp.PercentileCont, exp.PercentileDisc, exp.Mode,
)


def expandable(measure: Any) -> bool:
    """A calculation this module can write out; a time comparison is not one."""
    return measure is not None and is_calculated(measure) and not is_time_variant(measure)


def statement_needs_expansion(bound_query: BoundQuery) -> bool:
    """Whether a flat statement asks for more of a calculated measure than the
    grouped SELECT writer completes: that writer answers one plain function
    over the bare measure, and scalar SQL around it."""
    from src.rewrite.model_relation import _bound_field_rows

    query = bound_query.logical_query
    _dimensions, measures = _bound_field_rows(bound_query)
    names = {measure.name.casefold() for measure in measures if expandable(measure)}
    if (not names or query.has_complex_sql or getattr(query, "raw_query_is_sql", True) is False
            or not dialect_capability(getattr(query, "input_dialect", None), CANONICAL)):
        return False
    tree = raw_query_statement(query)
    return any(
        not _completed_by_writer(aggregate)
        for aggregate in _aggregates(tree)
        if any(column.name.casefold() in names for column in aggregate.find_all(exp.Column))
    )


def _completed_by_writer(aggregate: exp.Expression) -> bool:
    if not isinstance(aggregate, _COMPLETED_FUNCTIONS):
        return False
    argument = aggregate.this
    if isinstance(argument, exp.Distinct):
        if len(argument.expressions) != 1 or isinstance(aggregate, (exp.Sum, exp.Avg)):
            return False
        argument = argument.expressions[0]
    return isinstance(argument, exp.Column)


def _aggregates(root: exp.Expression) -> list[exp.Expression]:
    """The outermost aggregate calls of *root*'s own SELECT, each with its
    ``FILTER`` and ``WITHIN GROUP``. A window function is not an aggregate."""
    select = root if isinstance(root, exp.Select) else root.find_ancestor(exp.Select)
    found = []
    for node in root.find_all(exp.AggFunc, exp.WithinGroup):
        if node.find_ancestor(exp.Select) is not select:
            continue
        while isinstance(node.parent, _WRAPPERS) and node.parent.this is node:
            node = node.parent
        if isinstance(node.parent, (exp.Window, exp.IgnoreNulls, exp.RespectNulls)) and node.arg_key == "this":
            continue
        if not any(node is other for other in found):
            found.append(node)
    return found


def _identifier(node: exp.Expression) -> str:
    """The name PostgreSQL reads: exact when quoted, lower case otherwise."""
    return node.name if node.args.get("quoted") else node.name.lower()


def _column_key(column: exp.Column) -> str:
    return _identifier(column.this)


def _parse(sql: str) -> exp.Expression:
    return sqlglot.parse_one(sql, read="postgres")


class _Expansion:
    def __init__(self, inputs: dict[str, Any]) -> None:
        self.inputs = inputs
        self.operands: dict[str, Any] = {}
        self.defaults: list[Any] = []

    def formula(self, measure: Any, table: exp.Expression) -> exp.Expression:
        """The measure's formula over the relation: a row value, or a group value."""
        def operand(reference: Any, _name: str) -> exp.Expression:
            projected = copy.copy(reference)
            projected.name = f"{_OPERAND_PREFIX}{reference.name}"
            self.operands[projected.name] = projected
            if not per_row:
                self.defaults.append(reference)
            return exp.Column(this=exp.to_identifier(projected.name, quoted=True), table=table.copy())

        per_row = calculation_mode(measure) == "per_row_then_aggregate"
        renderer = render_calculated_row_with_operand if per_row else render_calculated_with_operand
        try:
            rendered = renderer(measure, ref_measures_by_name=self.inputs, operand=operand)
        except ValueError as exc:
            raise SemanticBindingError(str(exc)) from exc
        return exp.Paren(this=_parse(rendered))

    def group_value(self, measure: Any, value: exp.Expression) -> exp.Expression:
        """What the measure's name means for a group: its own aggregation."""
        if expandable(measure) and calculation_mode(measure) != "per_row_then_aggregate":
            return value
        self.defaults.append(measure)
        return _parse(aggregate_sql(default_aggregation(measure).upper(), value.sql(dialect="postgres")))


def _over_one_value(aggregate: exp.Expression, name: str) -> exp.Expression:
    """*aggregate* over the group's single value, already written in its argument."""
    condition = None
    if isinstance(aggregate, exp.Filter):
        condition, aggregate = aggregate.expression.this, aggregate.this
    function, argument = aggregate, aggregate.this
    if isinstance(aggregate, exp.WithinGroup):
        function, argument = aggregate.this, aggregate.expression.expressions[0].this
    if isinstance(argument, exp.Order):
        argument = argument.this
    if isinstance(argument, exp.Distinct) and len(argument.expressions) == 1:
        argument = argument.expressions[0]
    # The function must read the measure itself: a condition on the measure
    # alone would count or total fact rows, which are not its values.
    if argument is None or not argument.find(exp.AggFunc):
        raise _unsupported(name, "is used only in the condition of an aggregate over other rows")
    if condition is not None:
        argument = exp.Case(ifs=[exp.If(this=condition.copy(), true=argument.copy())])
    statistic = single_value_statistics(argument.sql(dialect="postgres")).get(
        function.sql_name().casefold() if isinstance(function, exp.AggFunc) else "",
    )
    if statistic is not None:
        return exp.Paren(this=_parse(statistic))
    if isinstance(function, _VALUE_FUNCTIONS) and not isinstance(function.this, exp.Array):
        return exp.Paren(this=argument.copy())
    if isinstance(function, exp.ArrayAgg) and condition is None:
        return exp.Array(expressions=[argument.copy()])
    raise _unsupported(name, "has one value for each group, and this function is not supported over it")


def _unsupported(name: str, reason: str) -> UnsupportedSQL:
    return UnsupportedSQL(f"The calculated measure {name!r} {reason}.")


def _model_table(select: exp.Select, column: exp.Column, model_ids: set[int]) -> exp.Expression | None:
    """The alias of the model occurrence *column* reads in its own SELECT."""
    start = select.args.get("from_")
    sources = [source.this for source in [start, *(select.args.get("joins") or [])] if source is not None]
    if column.table:
        wanted = _identifier(column.args["table"])
        sources = [
            source for source in sources
            if _identifier(source.args["alias"].this if source.args.get("alias") else source.this) == wanted
        ]
    model = [source for source in sources if id(source) in model_ids]
    if len(model) != 1 or (len(sources) > 1 and not column.table):
        return None
    alias = model[0].args.get("alias")
    return alias.this if alias else model[0].this


def _group_keys(select: exp.Select) -> set[str]:
    """The columns the SELECT groups by, including through an ordinal."""
    group = select.args.get("group")
    keys = set()
    for key in group.expressions if group is not None else ():
        if isinstance(key, exp.Literal) and not key.is_string and 0 < int(key.this) <= len(select.expressions):
            key = select.expressions[int(key.this) - 1].unalias()
        if isinstance(key, exp.Column):
            keys.add(_column_key(key))
    return keys


def _output_name(item: exp.Expression) -> str:
    """The column name PostgreSQL gives an unnamed SELECT item."""
    while isinstance(item, (exp.Cast, exp.Paren, *_WRAPPERS)):
        item = item.this
    if isinstance(item, exp.Column):
        return _column_key(item)
    if isinstance(item, exp.Case):
        return "case"
    if isinstance(item, exp.Func):
        return item.sql(dialect="postgres").partition("(")[0].lower()
    return ""


def expand_calculated_measures(
    tree: exp.Expression, model_ids: set[int], measures: Sequence[Any], inputs: dict[str, Any],
) -> tuple[list[Any], list[Any]]:
    """Replace every calculated measure of *tree* by its formula, in place.

    *measures* are the caller's bound measures; *inputs* the deployed measures
    the calculations refer to. Returns the measures the relation must project
    for the formulas, and those whose own aggregation a formula applies.
    """
    by_name = {measure.name: measure for measure in measures}
    expansion = _Expansion(inputs)
    for select in list(tree.find_all(exp.Select)):
        if any(_calculated_reads(select, select, by_name)):
            _expand_select(select, model_ids, by_name, expansion)
    return list(expansion.operands.values()), expansion.defaults


def require_bound_reads(
    tree: exp.Expression, model_ids: set[int], reads: set[str], fields: set[str], stars: set[int],
) -> None:
    """The formula inputs are not fields of the caller's model, so the caller's
    own SQL may read nothing of the relation but the fields bound for them.
    It is checked before any formula is written.

    *reads* are the names the statement reads from the model and *fields* the
    bound field names, both in lower case; *stars* are the projection stars
    that are written out as the caller's visible fields."""
    unknown = sorted(
        (reads - fields)
        | {name.name for name in tree.find_all(exp.Identifier)
           if name.name.casefold().startswith(_OPERAND_PREFIX)}
    )
    if unknown:
        raise SemanticBindingError(f"Unknown column(s): {', '.join(unknown)}.")
    aliases = {
        _identifier(node.args["alias"].this if node.args.get("alias") else node.this)
        for node in tree.find_all(exp.Table) if id(node) in model_ids
    }
    if any(
        isinstance(column.this, exp.Star) and id(column) not in stars
        and _identifier(column.args["table"]) in aliases
        for column in tree.find_all(exp.Column)
    ):
        raise UnsupportedSQL(
            "A statement that calculates with a calculated measure cannot read the whole "
            "row of the model. Name the fields it needs."
        )
    # NATURAL compares every column of the relation, the inputs included.
    # A derived table publishes only the columns its own SELECT names.
    if any(
        str(join.args.get("method") or "").upper() == "NATURAL"
        and any(id(source.this) in model_ids for source in [
            join.parent.args.get("from_"), *(join.parent.args.get("joins") or []),
        ] if source is not None)
        for join in tree.find_all(exp.Join)
    ):
        raise UnsupportedSQL(
            "A statement that calculates with a calculated measure cannot use NATURAL JOIN. "
            "Name the joined fields with ON or USING."
        )


def _reads_output_alias(column: exp.Column, select: exp.Select) -> bool:
    order = select.args.get("order")
    return (
        not column.table and order is not None
        and any(item.this.unnest() is column for item in order.expressions)
        and any(
            isinstance(item, exp.Alias) and _identifier(item.args["alias"]) == _column_key(column)
            for item in select.expressions
        )
    )


def _expand_select(
    select: exp.Select, model_ids: set[int], by_name: dict[str, Any], expansion: _Expansion,
) -> None:
    from src.rewrite.model_relation import refuse_measures_without_row_value

    for item in list(select.expressions):
        if isinstance(item, exp.Alias) or not (
            _column_key(item) in by_name if isinstance(item, exp.Column)
            else any(_calculated_reads(item, select, by_name))
        ):
            continue
        name = _output_name(item)
        if name:
            item.replace(exp.alias_(item.copy(), name, quoted=True))
    aggregates = _aggregates(select)
    grouped = bool(aggregates) or any(select.args.get(key) is not None for key in ("group", "having"))
    keys = _group_keys(select)
    reads = []
    for column in _own_columns(select):
        measure = by_name.get(_column_key(column))
        if measure is None or _reads_output_alias(column, select):
            continue
        owner = next((a for a in aggregates if any(node is column for node in a.walk())), None)
        in_rows = _in_row_clause(column, select)
        # A bare name in a grouped SELECT is the measure's value for the group.
        completes = (
            grouped and owner is None and not in_rows and _column_key(column) not in keys
            and column.find_ancestor(exp.Group) is None
        )
        if not expandable(measure):
            if completes:
                reads.append((column, measure, None, None, True))
            continue
        table = _model_table(select, column, model_ids)
        # Named alone in a SELECT of rows, a calculation is no single thing: a
        # flat SELECT of it alone returns its total.
        named_alone = not grouped and owner is None and column.find_ancestor(exp.Window) is None
        if table is None or in_rows or named_alone:
            refuse_measures_without_row_value([measure])
        if _is_group_value(measure):
            if not grouped or column.find_ancestor(exp.Group) is not None:
                refuse_measures_without_row_value([measure])
            if owner is not None:
                _require_group_values(owner, measure, keys, by_name)
        reads.append((column, measure, table, owner, completes))
    one_value: dict[int, tuple[exp.Expression, str]] = {}
    for column, measure, table, owner, completes in reads:
        value = column.copy() if table is None else expansion.formula(measure, table)
        if completes:
            value = expansion.group_value(measure, value)
        elif owner is not None and _is_group_value(measure):
            one_value[id(owner)] = (owner, measure.name)
        column.replace(value)
    for owner, name in one_value.values():
        owner.replace(_over_one_value(owner, name))


def _own_columns(select: exp.Select) -> list[exp.Column]:
    return [column for column in select.find_all(exp.Column) if column.find_ancestor(exp.Select) is select]


def _calculated_reads(node: exp.Expression, select: exp.Select, by_name: dict[str, Any]):
    return (
        expandable(by_name.get(_column_key(column))) and not _reads_output_alias(column, select)
        for column in node.find_all(exp.Column) if column.find_ancestor(exp.Select) is select
    )


def _is_group_value(measure: Any) -> bool:
    return expandable(measure) and calculation_mode(measure) != "per_row_then_aggregate"


def _require_group_values(
    owner: exp.Expression, measure: Any, keys: set[str], by_name: dict[str, Any],
) -> None:
    """One function reads one set of rows: the measure's values, one per group,
    so everything beside the measure must have one value per group too."""
    for column in owner.find_all(exp.Column):
        name = _column_key(column)
        if name not in keys and not _is_group_value(by_name.get(name)):
            raise _unsupported(
                measure.name,
                f"has one value for each group and cannot be combined inside one function with "
                f"{column.name!r}, which has one value for each row. Group by that field, or "
                "combine the finished aggregates",
            )


def _in_row_clause(column: exp.Column, select: exp.Select) -> bool:
    clauses = [select.args.get("where"), *(select.args.get("joins") or [])]
    node: exp.Expression | None = column
    while node is not None and node is not select:
        if any(node is clause for clause in clauses):
            return True
        node = node.parent
    return False
