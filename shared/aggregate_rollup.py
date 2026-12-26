"""How a stored aggregate statistic is rolled up to a coarser grain.

One rule for every reader of stored statistics: the query router, when it
answers a query from an aggregate at a coarser grain, and the optimizer, when
it builds a pruned aggregate from the aggregate it replaces (constitution 4.5:
a stored statistic is rolled up only when it is valid for the grain).

SUM, MIN and MAX roll up with the same function. A stored COUNT rolls up as
the sum of the counts, zero on empty input. Every other statistic (average,
percentile, dispersion, distinct count, a calculated value) is not rolled up
from its own stored column: an average is derived from stored sum and count
by the reader, and the rest are valid only at the exact grain they were
built at.
"""
from __future__ import annotations

from sqlglot import exp

from shared.semantic.sql_nodes import number

#: Stored statistics a coarser grain re-aggregates with the same function.
ROLLUP_FUNCTIONS = {"min": exp.Min, "max": exp.Max, "sum": exp.Sum}


def rolled_up_count(column: exp.Expression) -> exp.Coalesce:
    """``COALESCE(SUM(<count>), 0)``: stored counts summed, zero on empty input."""
    return exp.Coalesce(this=exp.Sum(this=column), expressions=[number(0)])


def bigint_count(column: exp.Expression, is_exact_grain: bool) -> exp.Cast:
    """``CAST(<count> AS BIGINT)``; rolled up as ``COALESCE(SUM(<count>), 0)``.

    Bug-13061: SUM(bigint) is numeric on PostgreSQL, but COUNT is bigint.
    """
    value = column if is_exact_grain else rolled_up_count(column)
    return exp.Cast(this=value, to=exp.DataType.build("BIGINT"))


def rollup_expression(stat_type: str | None, column: exp.Expression) -> exp.Expression | None:
    """The coarser-grain value of a stored statistic, or ``None`` when that
    statistic cannot be rolled up from its own stored column."""
    stat = (stat_type or "").lower()
    if stat in ROLLUP_FUNCTIONS:
        return ROLLUP_FUNCTIONS[stat](this=column)
    if stat == "count":
        return rolled_up_count(column)
    return None
