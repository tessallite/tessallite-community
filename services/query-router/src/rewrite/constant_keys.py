"""Constant keys in the target SQL: window, GROUP BY and ORDER BY lists.

A rewrite can fold a comparison to its constant value (an empty-array
comparison is TRUE or FALSE for every row). The value is proven where it is
folded; this module places it where the target accepts it.
"""
from __future__ import annotations

from sqlglot import exp

from shared.sqlglot_compat import group_constant_keys_once


def _constant(node: exp.Expression) -> bool:
    """A key that is the same for every row and cannot raise an error."""
    return all(isinstance(n, (exp.Boolean, exp.Null, exp.Paren, exp.Not, exp.And, exp.Or)) for n in node.walk())


def _own_columns(select: exp.Select):
    """Columns of ``select``'s own rows; a query ORDER BY name may be an output alias."""
    return (c for c in select.find_all(exp.Column)
            if c.find_ancestor(exp.Select) is select and not _in_query_order(c, select))


def _in_query_order(node: exp.Expression, select: exp.Select) -> bool:
    order = select.args.get("order")
    while node is not None and node is not select:
        if node is order:
            return True
        node = node.parent
    return False


def _input_column(select: exp.Select) -> exp.Column | None:
    """A column of the rows ``select`` reads: every GROUP BY key may use it."""
    return next(_own_columns(select), None)


def _output_column(select: exp.Select) -> exp.Expression | None:
    """A value of the rows ``select`` returns: every window may use it. In a
    grouped query that is a grouped expression (``e.i``, ``MOD(e.i, 2)``)
    that reads a column; a positional key (``GROUP BY 1``) is not one."""
    group = select.args.get("group")
    if group is not None:
        return next((key for key in group.expressions
                     if key.find(exp.Column) is not None and key.find(exp.Select) is None), None)
    if any(agg.find_ancestor(exp.Select) is select and not isinstance(agg.parent, exp.Window)
           for agg in select.find_all(exp.AggFunc)):
        return None  # one aggregated row: its columns exist only inside aggregates
    return next(_own_columns(select), None)


# Results over a partition whose rows are all peers, typed as PostgreSQL types them.
_ALL_PEERS = {exp.Rank: ("1", "BIGINT"), exp.DenseRank: ("1", "BIGINT"),
              exp.PercentRank: ("0", "DOUBLE"), exp.CumeDist: ("1", "DOUBLE")}


def _all_peers_window(window: exp.Window) -> exp.Expression | None:
    """The window without its ORDER BY, whose keys are all constant: every
    row of a partition is a peer either way. None when the order can still
    matter (an explicit frame, or a function that numbers or reads rows)."""
    function = window.this
    peers = _ALL_PEERS.get(type(function))
    if peers is not None:
        return exp.cast(exp.Literal.number(peers[0]), peers[1])
    aggregate = function.this if isinstance(function, exp.Filter) else function
    if isinstance(aggregate, exp.AggFunc) and window.args.get("spec") is None:
        # The default frame ends at the last peer: the whole partition.
        unordered = window.copy()
        unordered.set("order", None)
        return unordered
    return None


def place_constant_keys(tree: exp.Expression, refuse) -> exp.Expression:
    """Keep folded constant keys out of window, GROUP BY and ORDER BY lists.

    Redshift refuses a constant PARTITION BY or window ORDER BY expression,
    and PostgreSQL-derived parsers refuse a constant GROUP BY or ORDER BY
    item. A constant key never separates or orders rows, so beside other keys,
    anywhere in PARTITION BY and in a query ORDER BY it is removed. A window
    ORDER BY with no other key makes every row a peer: a ranking becomes its
    all-peers value and an aggregate over the default frame loses the ORDER
    BY. Otherwise it keeps the value but makes it depend on a value of the
    same rows, so every row stays a peer. A GROUP BY with no other key and no
    column of the same rows becomes ``HAVING COUNT(*) > 0``: one group for
    any rows, none for no rows. No column is ever taken from the schema."""
    for window in list(tree.find_all(exp.Window)):
        partition = [key for key in window.args.get("partition_by") or [] if not _constant(key)]
        window.set("partition_by", partition or None)
        order = window.args.get("order")
        select = window.find_ancestor(exp.Select)
        if order is not None:
            if all(_constant(key.this) for key in order.expressions):
                replacement = _all_peers_window(window)
                if replacement is not None:
                    window.replace(replacement)
                    continue
            _keep_one_key(order, _output_column(select) if select is not None else None, refuse)
    for query in list(tree.find_all(exp.Select, exp.SetOperation)):
        order = query.args.get("order")
        if order is not None:
            kept = [key for key in order.expressions if not _constant(key.this)]
            if kept:
                order.set("expressions", kept)
            else:
                order.pop()
        group = query.args.get("group")
        if group is not None:
            _refuse_constant_grouping_sets(query, group, refuse)
            if group.expressions:
                column = _input_column(query)
                if column is None and _only_keys(group) and all(_constant(key) for key in group.expressions):
                    group_constant_keys_once(query)
                else:
                    _keep_one_key(group, column, refuse)
    return tree


def _only_keys(group: exp.Group) -> bool:
    """A plain GROUP BY list, without ROLLUP, CUBE or GROUPING SETS."""
    return not any(group.args.get(arg) for arg in ("rollup", "cube", "grouping_sets"))


def _refuse_constant_grouping_sets(query: exp.Expression, group: exp.Group, refuse) -> None:
    """ROLLUP, CUBE, GROUPING SETS and GROUPING() name their keys: a constant
    there can be neither removed nor rewritten without changing which groups
    and grouping flags the query returns."""
    sets = [*(group.args.get("rollup") or []), *(group.args.get("cube") or []),
            *(group.args.get("grouping_sets") or [])]
    keys = [key for item in sets for entry in item.expressions
            for key in (entry.expressions if isinstance(entry, exp.Tuple) else [entry])]
    flags = [arg for grouping in query.find_all(exp.Grouping)
             if grouping.find_ancestor(exp.Select) is query for arg in grouping.expressions]
    if any(_constant(key) for key in (*keys, *flags)):
        refuse("a constant key in ROLLUP, CUBE, GROUPING SETS or GROUPING()",
               "Group by a column, or remove the constant key.")


def _keep_one_key(clause: exp.Expression, column: exp.Column | None, refuse) -> None:
    ordered = isinstance(clause, exp.Order)
    keys = clause.expressions
    kept = [key for key in keys if not _constant(key.this if ordered else key)]
    if kept:
        clause.set("expressions", kept)
        return
    if column is None:
        refuse("a constant window or grouping key without a column of the same rows",
               "Order or group by a column, or remove the constant key.")
    first = keys[0]
    constant = first.this if ordered else first
    # CASE WHEN <column> IS NULL THEN <constant> ELSE <constant> END
    dependent = exp.Case(ifs=[exp.If(this=exp.Is(this=column.copy(), expression=exp.Null()),
                                     true=constant.copy())], default=constant.copy())
    if ordered:
        first.set("this", dependent)
    else:
        first = dependent
    clause.set("expressions", [first])
