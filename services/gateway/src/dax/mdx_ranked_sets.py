"""Sets ranked by a measure: TopPercent, TopSum, Order (Bug-12846).

Excel writes these for a Top 10 filter by percent or by sum and for "Sort by
value"::

    TopPercent(<set>, 25, [Measures].[m])     TopSum(<set>, 500, [Measures].[m])
    BottomPercent(...)  BottomSum(...)        Order(<set>, [Measures].[m], BDESC)

Each call is evaluated through the governed Execute path in the statement's
own context: one statement returns the set's members with the measure's value,
for this caller. The call is then written out as those members in the order
the function defines, and the statement continues as an enumerated set. Nothing
here reads the source or computes a value; members are only chosen and
ordered by the values the governed statement returned.

Semantics (Analysis Services): the set is sorted by the measure, descending for
Top and ascending for Bottom; members are taken until their cumulative total
reaches the percentage of the set's total (Percent) or the value (Sum),
including the member that reaches it. An empty value ranks as zero, as in
TopCount. Order with BASC/BDESC sorts the whole set; ASC/DESC (the default)
keeps members under their parents, which equals a plain sort only when every
member has the same parent, so any other set is refused.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from .ts_mdx_parser import MdxNode, parse_mdx, statement_axis_nodes

# ``values_of(context, set_expr, measure)`` -> ``[(member or tuple, value,
# parent)]`` in set order, evaluated in the FROM/WHERE of the statement
# *context*; value is None when empty, parent the member's parent unique name
# (None for a tuple or a top member).
RankRow = tuple[str, int | Decimal | float | None, str | None]
ValuesOf = Callable[[str, str, str], Awaitable[list[RankRow]]]

_SHARE = {"toppercent": (True, True), "bottompercent": (False, True),
          "topsum": (True, False), "bottomsum": (False, False)}
_RANKED = frozenset(_SHARE) | {"order"}
_ORDER_FLAGS = {"asc": (False, True), "desc": (True, True),
                "basc": (False, False), "bdesc": (True, False)}


def _ranked_calls(statement: str) -> list[MdxNode]:
    nodes = statement_axis_nodes(statement) or ()
    return [
        node for root in nodes for node in root.walk()
        if node.kind == "call" and node.name.casefold() in _RANKED
    ]


def has_ranked_sets(statement: str) -> bool:
    lowered = (statement or "").casefold()
    if not any(name + "(" in lowered.replace(" (", "(") for name in _RANKED):
        return False
    return bool(_ranked_calls(statement))


def _measure(argument: tuple[MdxNode, ...], name: str) -> str:
    node = argument[0] if len(argument) == 1 else None
    if (
        node is None or node.kind != "ref" or len(node.segments) != 2
        or node.segments[0].text.strip("[]").casefold() != "measures"
    ):
        raise ValueError(
            f"MDX {name}() is supported with one measure, [Measures].[m], as its "
            "value; a computed value cannot be ranked here."
        )
    return node.text.strip()


def _number(argument: tuple[MdxNode, ...], name: str) -> Decimal:
    text = "".join(n.text for n in argument).strip()
    try:
        result = Decimal(text)
        if result.is_finite():
            return result
    except InvalidOperation:
        pass
    raise ValueError(f"MDX {name}() needs a number, not {text!r}.")


def _context(statement: str, call: MdxNode) -> str:
    """The innermost SELECT holding *call*: a call in a subselect ranks in the
    subselect's own cube and slicer, never against a FROM that holds it."""
    context = statement
    level = parse_mdx(statement).subselect
    while level is not None:
        start, end = level.select_statement_span
        if start <= call.start < end:
            context = statement[start:end]
        level = level.subselect
    return context


def _as_set(members: list[str]) -> str:
    return "{" + ", ".join(members) + "}"


def _rank_key(value: int | Decimal | float | None, *, use_double: bool):
    if value is None:
        return 0.0 if use_double else Fraction(0)
    return float(value) if use_double else Fraction(value)


def _sort_rank_values(rows, *, descending: bool, use_double: bool):
    return sorted(rows, key=lambda row: _rank_key(row[1], use_double=use_double), reverse=descending)


def rank_rows(rows: list[RankRow], *, descending: bool) -> list[RankRow]:
    """*rows* in measure order; equal values keep the order of the set."""
    use_double = any(isinstance(value, float) for _member, value, _parent in rows)
    return _sort_rank_values(rows, descending=descending, use_double=use_double)


async def rank_count_by_cell(
    statement: str, set_expr: str, measure: str, values_of: ValuesOf, *,
    count: int, descending: bool,
) -> list[str]:
    """Take the first count members in measure order at the set's own grain."""
    rows = await values_of(statement, set_expr, measure)
    return [member for member, _value, _parent in rank_rows(rows, descending=descending)[:count]]


async def _share(call: MdxNode, statement: str, values_of: ValuesOf) -> str:
    name, args = call.name, call.args()
    if len(args) != 3 or not args[0]:
        raise ValueError(f"MDX {name}() needs a set, a number and a measure.")
    limit = _number(args[1], name)
    measure = _measure(args[2], name)
    rows = await values_of(
        _context(statement, call), statement[args[0][0].start:args[0][-1].end], measure,
    )
    return _as_set(_share_members(rows, name, limit))


def _share_members(rows: list[RankRow], name: str, limit: Decimal) -> list[str]:
    """The members of *rows* that TopPercent, TopSum, BottomPercent or BottomSum keeps."""
    descending, percent = _SHARE[name.casefold()]
    use_double = any(isinstance(value, float) for _member, value, _parent in rows)
    ranked = rank_rows(rows, descending=descending)
    zero = 0.0 if use_double else Fraction(0)
    threshold = float(limit) if use_double else Fraction(limit)
    total = sum((_rank_key(r[1], use_double=use_double) for r in rows), zero)
    target = total * threshold / 100 if percent else threshold
    chosen: list[str] = []
    running = zero
    for member, value, _parent in ranked:
        if chosen and running >= target:
            break
        chosen.append(member)
        running += _rank_key(value, use_double=use_double)
    return chosen


class ChildRanking:
    """A ranking of the children of a parent, read as one call:
    ``TopCount(Filter(<children>, Not IsEmpty(<m>)), n, <m>)`` or any of the
    count, percent and sum functions, with or without that Filter."""

    def __init__(self, name: str, limit: Decimal, measure: str, has_data: bool):
        self.name, self.limit, self.measure, self.has_data = name.casefold(), limit, measure, has_data

    def choose(self, rows: list[RankRow]) -> list[str] | None:
        """The members kept of one parent's complete *rows*, in set order.

        None when the cells do not settle it: a currency cell is rounded, so
        equal cells at the cut can hold different values in the source.
        """
        if self.has_data:
            rows = [row for row in rows if row[1] is not None]
        if self.name in _SHARE:
            return _share_members(rows, self.name, self.limit)
        count = int(self.limit)
        ranked = rank_rows(rows, descending=self.name == "topcount")
        if 0 < count < len(ranked):
            last, following = ranked[count - 1][1], ranked[count][1]
            if last == following and isinstance(last, Decimal):
                return None
        return [member for member, _value, _parent in ranked[:count]]


def child_ranking(call: MdxNode, children: tuple[int, int]) -> ChildRanking | None:
    """*call* as a ranking of the set at the span *children*, or None for any other form."""
    args = call.args() if call.kind == "call" else []
    if (
        len(args) != 3 or call.name.casefold() not in _SHARE.keys() | {"topcount", "bottomcount"}
        or len(args[0]) != 1
    ):
        return None
    try:
        measure, limit = _measure(args[2], call.name), _number(args[1], call.name)
    except ValueError:
        return None
    if call.name.casefold() not in _SHARE and (limit < 0 or limit != limit.to_integral_value()):
        return None
    ranked, has_data = args[0][0], False
    if ranked.kind == "call" and ranked.name.casefold() == "filter":
        parts = ranked.args()
        if len(parts) != 2 or len(parts[0]) != 1 or not _tests_for_data(parts[1], measure):
            return None
        ranked, has_data = parts[0][0], True
    return ChildRanking(call.name, limit, measure, has_data) if (ranked.start, ranked.end) == children else None


def _tests_for_data(condition: tuple[MdxNode, ...], measure: str) -> bool:
    """Whether *condition* is ``Not IsEmpty(<measure>)``."""
    if len(condition) != 2 or condition[0].text.casefold() != "not":
        return False
    test = condition[1]
    args = test.args() if test.kind == "call" and test.name.casefold() == "isempty" else []
    return len(args) == 1 and len(args[0]) == 1 and args[0][0].text.strip() == measure


async def _order(call: MdxNode, statement: str, values_of: ValuesOf) -> str:
    args = call.args()
    if len(args) not in (2, 3) or not args[0]:
        raise ValueError("MDX Order() needs a set, a measure and, optionally, ASC, DESC, BASC or BDESC.")
    flag = "asc"
    if len(args) == 3:
        flag = "".join(n.text for n in args[2]).strip().casefold()
        if flag not in _ORDER_FLAGS:
            raise ValueError(f"MDX Order() does not know the order {flag.upper()!r}.")
    descending, keeps_hierarchy = _ORDER_FLAGS[flag]
    measure = _measure(args[1], "Order")
    rows = await values_of(
        _context(statement, call), statement[args[0][0].start:args[0][-1].end], measure,
    )
    # A tuple (a crossjoin's row) has no one parent: ASC/DESC would keep each
    # hierarchy's order, which a flat sort does not (PBI-R1-F07).
    tuples = any(member.startswith("(") for member, _v, _p in rows)
    if keeps_hierarchy and (tuples or len({parent for _m, _v, parent in rows}) > 1):
        raise ValueError(
            "MDX Order() with ASC or DESC keeps members under their parents; it is "
            "supported for members of one parent. Use BASC or BDESC to sort the "
            "whole set."
        )
    ranked = rank_rows(rows, descending=descending)
    return _as_set([member for member, _v, _p in ranked])


async def reduce_ranked_sets(statement: str, values_of: ValuesOf) -> str:
    """Write each ranked set as its members, innermost call first.

    Raises ValueError (a client fault) when a call cannot be evaluated.
    """
    text = statement
    while True:
        calls = _ranked_calls(text)
        if not calls:
            return text
        # A call holding no other ranked call; its set is evaluated as written.
        call = next(
            outer for outer in calls
            if not any(inner is not outer and outer.start <= inner.start < outer.end
                       for inner in calls)
        )
        if call.name.casefold() == "order":
            replacement = await _order(call, text, values_of)
        else:
            replacement = await _share(call, text, values_of)
        text = text[:call.start] + replacement + text[call.end:]
