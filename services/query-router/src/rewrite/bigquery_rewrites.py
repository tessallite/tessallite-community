"""BigQuery forms of PostgreSQL statements SQLGlot renders but BigQuery refuses."""
from __future__ import annotations

from sqlglot import exp
from sqlglot.dialects.bigquery import BigQuery

from src.rewrite.dialects import null_order_key

_FRAME_POINTS = {None, "UNBOUNDED", "CURRENT ROW"}
_NATIVE_NULL_ORDER = BigQuery.Generator.WINDOW_FUNCS_WITH_NULL_ORDERING


def rewrite_for_bigquery(tree: exp.Expression) -> exp.Expression:
    """Return a copy of ``tree`` that BigQuery reads as PostgreSQL does."""
    tree = tree.copy()
    for window in tree.find_all(exp.Window):
        _order_empty_values(window)
    for select in tree.find_all(exp.Select):
        _aggregate_grouped_expressions(select)
    return tree


def _order_empty_values(window: exp.Window) -> None:
    """Place empty values with their own sort key (Bug-19625).

    BigQuery sorts them the other way round and takes no NULLS clause in a
    framed aggregate. A frame measured in values allows one sort key only,
    so that shape keeps its refusal."""
    function = window.this
    if isinstance(function, (exp.IgnoreNulls, exp.RespectNulls)):
        function = function.this
    order, spec = window.args.get("order"), window.args.get("spec")
    if order is None or isinstance(function, _NATIVE_NULL_ORDER):
        return
    if spec is not None and spec.text("kind").upper() == "RANGE" and any(
        isinstance(spec.args.get(point), exp.Expression) or spec.args.get(point) not in _FRAME_POINTS
        for point in ("start", "end")
    ):
        return
    keys = []
    for item in order.expressions:
        descending = bool(item.args.get("desc"))
        if bool(item.args.get("nulls_first")) == descending:
            keys.append(null_order_key(item.this, descending))
            item.set("nulls_first", not descending)
        keys.append(item)
    order.set("expressions", keys)


def _aggregate_grouped_expressions(select: exp.Select) -> None:
    """Read a grouped expression through ANY_VALUE (Bug-19624).

    BigQuery accepts it only as a whole output column or a whole sort key. It
    has one value in each group, so ANY_VALUE returns that value. A subtotal
    grouping (ROLLUP, CUBE, GROUPING SETS) empties it instead, and a grouping
    name can mean an input column, so neither is changed."""
    group = select.args.get("group")
    if group is None or any(group.args.get(kind) for kind in ("rollup", "cube", "grouping_sets", "totals")):
        return
    grouped = set()
    for key in group.expressions:
        key = key.unnest()
        if key.is_int and 0 < int(key.name) <= len(select.expressions):
            key = select.expressions[int(key.name) - 1].unalias().unnest()
        if key.find(exp.Column) and not isinstance(key, exp.Column):
            grouped.add(key)
    if not grouped:
        return
    clauses = [select.args[name] for name in ("having", "qualify", "order") if select.args.get(name)]
    for clause in (*select.expressions, *clauses):
        for node in list(clause.find_all(*{type(key) for key in grouped})):
            if node in grouped and not _accepted(node, select, grouped):
                node.replace(exp.AnyValue(this=node.copy()))


def _accepted(node: exp.Expression, select: exp.Select, grouped: set[exp.Expression]) -> bool:
    """True where BigQuery takes the grouped expression as it stands."""
    parent = node.parent
    while isinstance(parent, exp.Paren):
        parent = parent.parent
    if parent is select or isinstance(parent, exp.Alias):
        return True
    if isinstance(parent, exp.Ordered) and parent.parent is select.args.get("order"):
        return True
    while parent is not None and parent is not select:
        if isinstance(parent, exp.Query) or parent in grouped:
            return True
        if isinstance(parent, exp.AggFunc) and not _is_window_function(parent):
            return True
        parent = parent.parent
    return False


def _is_window_function(function: exp.AggFunc) -> bool:
    parent = function.parent
    if isinstance(parent, (exp.IgnoreNulls, exp.RespectNulls)):
        function, parent = parent, parent.parent
    return isinstance(parent, exp.Window) and parent.this is function
