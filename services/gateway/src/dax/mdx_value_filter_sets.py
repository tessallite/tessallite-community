"""Excel's Top 10 filter on a field, and the sets it names inline (Bug-11508).

Excel applies a Top 10 filter (Top or Bottom N items) on a PivotTable field as
a subselect that ranks the children of each member of the level above::

    FROM (SELECT Generate(<parents> AS [XL_Filter_Set_0],
                   TopCount(Filter(Except(DrilldownLevel(
                       [XL_Filter_Set_0].Current AS [XL_Filter_HelperSet_0], , 0),
                     [XL_Filter_HelperSet_0]), Not IsEmpty(<m>)), N, <m>)) ON COLUMNS
          FROM <cube> WHERE <slicer>)

``Except(DrilldownLevel(<p> AS [H], , 0), [H])`` is the children of the
parent ``<p>``. For a field without parents the parent set is the All member,
so the result is the top N members of the field. For a field inside another
field (customer, then product) the parents are tuples, ``(<customer>, <product
All>)``, and the last argument of ``DrilldownLevel`` is the position of the
ranked field in them. Its members are then ranked with the parent's other
members in the slicer, and each answer is written back as a tuple.

:func:`resolve_value_filter_sets` evaluates ``<parents>``, then reads the
children of all parents with the ranking measure in one crossed set and
keeps the ranked ones of each parent. A parent that read does not settle (over
the result limit, or equal rounded values at the cut) is evaluated on its own:
the body with its children written as ``<p>.Children``. Each evaluation runs
through the governed Execute path in the subselect's own context (its cube and
slicer), so persona and row security are the ones every query gets. On a
grouping view that ranking is refused by the view itself. The union of the answers, in parent order and each member
once, replaces the ``Generate`` call. The subselect then lists members,
which the subselect filter path already applies.

Nothing here reads the source or computes a value. Members are chosen by the
values that statements the gateway answers return.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from decimal import Decimal
from itertools import product

from .mdx_ranked_sets import ChildRanking, RankRow, ValuesOf, child_ranking
from .mdx_set_functions import (
    SetEvaluator, _argument_text, _as_set, _enumerated_tuples, _expressions, _joined_operands, _written_members,
    declared_members,
)
from .member_uname import CalculatedGroupKey, parse_member_uname
from .mdx_statement_sets import _tuple_members, member_identity, normalize_set_name
from .ts_mdx_parser import MdxNode, ParsedMDX, parse_mdx, statement_axis_nodes, statement_expression_nodes

logger = logging.getLogger(__name__)

# ``evaluator_for(context_statement)`` -> a set evaluator that runs a set in
# the FROM/WHERE context of *context_statement*.
EvaluatorFactory = Callable[[str], SetEvaluator]


def aliased_set_argument(argument: tuple[MdxNode, ...]) -> tuple[tuple[MdxNode, ...], str] | None:
    """``(<set nodes>, alias)`` when *argument* is ``<set> AS [alias]``."""
    if len(argument) < 3:
        return None
    keyword, alias = argument[-2], argument[-1]
    if keyword.kind != "name" or keyword.text.upper() != "AS":
        return None
    if alias.kind != "ref" or len(alias.segments) != 1:
        return None
    return argument[:-2], alias.text


def has_value_filter_sets(statement: str) -> bool:
    """Whether a subselect axis names a set inline with ``Generate(<set> AS ...)``."""
    lowered = (statement or "").casefold()
    if "generate" not in lowered or " as " not in lowered:
        return False
    return bool(_generate_calls(statement))


def _generate_calls(statement: str) -> list[MdxNode]:
    nodes = statement_axis_nodes(statement)
    if not nodes:
        return []
    found: list[MdxNode] = []
    for root in nodes:
        for node in root.walk():
            if node.kind != "call" or node.name.casefold() != "generate":
                continue
            args = node.args()
            if args and aliased_set_argument(args[0]) is not None:
                found.append(node)
    return found


# Functions whose result does not follow the member an outer Generate is at.
_CONTEXT_FREE = {"crossjoin", "union", "except", "intersect", "distinct", "hierarchize",
                 "addcalculatedmembers", "head", "tail", "subset", "descendants", "generate"}
_CHOOSES_BY_POSITION = re.compile(r"(?:top|bottom)(?:count|sum|percent)|head|tail|subset|item")


def _plain_generate(statement: str, call: MdxNode) -> str | None:
    """What ``Generate(<first>, <second>)`` returns, or None to leave it alone.

    A second set that names no current member is the same for each member of
    the first one, so it is the result as soon as the first set has a member.
    """
    args = call.args()
    keep_duplicates = len(args) == 3 and _argument_text(statement, args[2]).casefold() == "all"
    if len(args) != 2 and not keep_duplicates or aliased_set_argument(args[0]) is not None:
        return None
    first, second = args[0], [node for root in args[1] for node in root.walk()]
    calls = {node.name.casefold() for node in second if node.kind == "call"}
    refs = [[part.text.casefold() for part in node.segments] for node in second if node.kind == "ref"]
    if any({"currentmember", "current"} & set(names) for names in refs):
        if any(_CHOOSES_BY_POSITION.fullmatch(name) for name in calls):
            raise ValueError(
                "Generate() with a function that chooses members by rank or position for each member of "
                "the first set is not supported. Ask for each member in its own statement."
            )
        return None
    if not refs:
        return None  # text, not a set
    listed = _enumerated_tuples(_argument_text(statement, first)) or []
    while len(first) == 1 and first[0].kind in {"set", "group"} and len(first[0].args()) == 1:
        first = first[0].args()[0]
    has_members = listed or len(first) == 1 and first[0].kind == "ref" and first[0].text.casefold().endswith(".members")
    if (
        not has_members or calls - _CONTEXT_FREE or any(names[0] == "measures" for names in refs)
        or keep_duplicates and len(listed) != 1
    ):
        raise ValueError(
            "Generate() is supported when its first set lists members and its second set lists members or "
            "follows the current member of the first. Write the second set without Generate()."
        )
    result = _argument_text(statement, args[1])
    return result if keep_duplicates else f"Distinct({result})"


def resolve_plain_generate(statement: str) -> str:
    """Write each ``Generate`` whose second set does not follow the first as that set."""
    while "generate" in statement.casefold():
        for call in (node for root in statement_expression_nodes(statement) or () for node in root.walk()):
            if call.kind == "call" and call.name.casefold() == "generate":
                result = _plain_generate(statement, call)
                if result is not None:
                    statement = statement[:call.start] + result + statement[call.end:]
                    break
        else:
            break
    return statement


def _children_span(body: MdxNode, parent_alias: str) -> tuple[int, int, int]:
    """Span of ``Except(DrilldownLevel([P].Current AS [H], , n), [H])`` in *body*,
    and ``n``, the position of the drilled member in the parent tuple.

    Exactly one such call must be the body's only use of the parent alias;
    any other use is refused, never guessed at.
    """
    parent = normalize_set_name(parent_alias)
    spans: list[tuple[int, int, int]] = []
    for node in body.walk():
        if node.kind != "call" or node.name.casefold() != "except":
            continue
        args = node.args()
        if len(args) != 2 or len(args[0]) != 1 or len(args[1]) != 1:
            continue
        drill, helper_ref = args[0][0], args[1][0]
        if drill.kind != "call" or drill.name.casefold() != "drilldownlevel":
            continue
        drill_args = drill.args()
        aliased = aliased_set_argument(drill_args[0]) if drill_args else None
        if (
            aliased is None or len(drill_args) != 3 or drill_args[1]
            or len(drill_args[2]) != 1 or not drill_args[2][0].text.strip().isdecimal()
        ):
            continue
        current, helper = aliased
        if (
            len(current) != 1 or current[0].kind != "ref"
            or len(current[0].segments) != 2
            or normalize_set_name(current[0].segments[0].text) != parent
            or current[0].segments[1].text.casefold() != "current"
            or helper_ref.kind != "ref"
            or normalize_set_name(helper_ref.text) != normalize_set_name(helper)
        ):
            continue
        spans.append((node.start, node.end, int(drill_args[2][0].text)))
    uses = [
        node for node in body.walk()
        if node.kind == "ref" and node.segments
        and normalize_set_name(node.segments[0].text) == parent
    ]
    if len(spans) != 1 or len(uses) != 1:
        raise ValueError(
            "This value filter names its set in a form this server does not "
            "read; only the children of each member of the set can be ranked."
        )
    return spans[0]


def _ranking_measure(call: MdxNode) -> str | None:
    """The first ``[Measures].[m]`` the filter names, as written."""
    for node in call.walk():
        if (
            node.kind == "ref" and len(node.segments) == 2
            and normalize_set_name(node.segments[0].text) == "measures"
        ):
            return node.text.strip()
    return None


def _context_statement(statement: str, call: MdxNode, *, subselect_only: bool = True) -> str:
    """The SELECT holding *call*; Generate requires a subselect.

    A context without a measure coordinate is given the filter's own ranking
    measure, retaining its dimension slicers: on a model that reads several
    sources, the measure says which one to read.
    """
    parsed = parse_mdx(statement)
    context = None if subselect_only else statement
    selected = None if subselect_only else parsed
    level = parsed.subselect
    while level is not None:
        start, end = level.select_statement_span
        if start <= call.start < end:
            context, selected = statement[start:end], level
        level = level.subselect
    if context is None:
        raise ValueError(
            "A set named inline with Generate(<set> AS ...) is supported only "
            "in a subselect, where Excel writes its value filters."
        )
    measure = _ranking_measure(call)
    has_measure = any(
        member.parts and normalize_set_name(member.parts[0]) == "measures"
        for member in selected.where_members
    )
    if selected.from_clause_span[1] <= call.start < selected.from_where_span[1]:
        # The members of a set in the slicer do not depend on that slicer.
        start, end = selected.select_statement_span[0], selected.from_clause_span[1]
        return context[:end - start] + (f" WHERE ({measure})" if measure else "")
    if not has_measure and measure is not None:
        context = _with_slicer(context, selected, measure)
    return context


def _with_slicer(context: str, selected: ParsedMDX, coordinates: str) -> str:
    """*context* with *coordinates* added to its WHERE; *selected* is its parse."""
    start = selected.select_statement_span[0]
    from_end = selected.from_clause_span[1] - start
    where_end = selected.from_where_span[1] - start
    where = selected.where_text.strip()
    slicer = f"{coordinates}, {where}" if where else coordinates
    return context[:from_end] + f" WHERE ({slicer})" + context[where_end:]


def _selects_by_measure(call: MdxNode) -> bool:
    """Whether *call* is a Filter, TopCount or BottomCount over a measure."""
    name, args = call.name.casefold(), call.args()
    position = {("filter", 2): 1, ("topcount", 3): 2, ("bottomcount", 3): 2}.get((name, len(args)))
    return position is not None and any(
        node.kind == "ref" and node.segments
        and normalize_set_name(node.segments[0].text) == "measures"
        for part in args[position] for node in part.walk()
    )


def _is_population(node: MdxNode) -> bool:
    """Whether *node* is all members of a level, the children of a member, or NonEmpty of those."""
    if node.kind == "ref":
        return node.segments[-1].text.casefold() in {"members", "children"}
    args = node.args() if node.kind == "call" and node.name.casefold() in {"nonempty", "distinct"} else ()
    return bool(args) and len(args[0]) == 1 and _is_population(args[0][0])


def _joined_calls(nodes: tuple[MdxNode, ...], calculated: set[tuple]) -> list[MdxNode]:
    """The parts of ``{a, b}``, ``Union(a, b)`` or ``a + b`` to read into members.

    These are the sets chosen by a measure and the whole levels: as a filter
    of the axis, a listed member would leave nothing else of the level. A
    *calculated* member or group is not in the data, so it filters nothing.

    Empty when another part is not a list of written members: a total beside a
    filtered set, for example, is refused by the translator.
    """
    parts = _joined_operands(nodes, "union", "+") or (
        nodes[0].args() if len(nodes) == 1 and nodes[0].kind == "set" else []
    )
    calls, listed = [], False
    for part in parts if len(parts) > 1 else ():
        while len(part) == 1 and part[0].kind in {"set", "group"} and len(part[0].args()) == 1:
            part = part[0].args()[0]
        if len(part) == 1 and part[0].kind == "call" and _selects_by_measure(part[0]):
            calls.append(part[0])
            listed = True
        elif len(part) == 1 and _is_population(part[0]):
            calls.append(part[0])
        elif _written_members(part) is None and not (part and part[0].kind == "set" and not part[0].items):
            return []
        else:
            listed = listed or any(
                member_identity(name) not in calculated
                and not any(isinstance(key, CalculatedGroupKey) for key in parse_member_uname(name)[3])
                for _hierarchy, name in _written_members(part) or ()
            )
    return calls if listed else []


def _nested_filter_calls(statement: str) -> list[MdxNode]:
    """The sets chosen by a measure that are only a part of their axis.

    A Filter inside a CrossJoin operand chooses members at its own grain. Of
    several joined parts, each one is chosen without regard to the others.
    """
    calculated = {member_identity(name) for name in declared_members(statement)}
    calls = [call for nodes in _expressions(statement) for call in _joined_calls(nodes, calculated)]
    for root in statement_axis_nodes(statement) or ():
        for node in root.walk():
            if node.kind == "call" and node.name.casefold() == "crossjoin":
                calls += [
                    call for call in node.walk()
                    if call.kind == "call" and call.name.casefold() == "filter" and _selects_by_measure(call)
                ]
    return list({(call.start, call.end): call for call in calls}.values())


def has_nested_value_filters(statement: str) -> bool:
    text = statement.casefold()
    return any(name in text for name in ("filter", "topcount", "bottomcount", "members", "children")) and bool(_nested_filter_calls(statement))


async def resolve_nested_value_filters(statement: str, evaluator_for: EvaluatorFactory) -> str:
    """Evaluate inner Filter sets at their own grain before crossing members.

    The existing Execute path owns the predicate and returned typed identity.
    Replacements remove a whole parsed call; inner calls and inner subselects
    are reduced first so outer selection sees its final governed population.
    """
    text = statement
    while calls := _nested_filter_calls(text):
        call = max(calls, key=lambda node: node.start)
        evaluate = evaluator_for(_context_statement(text, call, subselect_only=False))
        members = await evaluate(call.text, False)
        if call.name.casefold() == "nonempty":  # its measure is not a part of the set
            members = [
                _as_set([m for m in _tuple_members(member) if not m.casefold().startswith("[measures].")])[1:-1]
                for member in members
            ]
        replacement = _as_set(members)
        text = text[:call.start] + replacement + text[call.end:]
    return text


async def _parents(
    statement: str, base: tuple[MdxNode, ...], evaluate: SetEvaluator,
) -> list[str]:
    """The members, or tuples of members, of the parent set.

    Excel writes the parents of a field without levels above it as the
    enumerated set ``{<H>.[All]}`` (inside Hierarchize, which does not change
    which members it holds). An enumerated set is its members as written;
    any other set is evaluated.

    For a field inside other fields the parents are a CrossJoin of the outer
    fields' members and ``{<H>.[All]}``. The enumerated operands are placed as
    written into the evaluated combinations of the others. Only combinations
    that hold data are read: one without data has no child to rank.
    """
    operands = _crossed_operands(base[0]) if len(base) == 1 else []
    if len(operands) < 2:
        literal = _enumerated_tuples(operands[0].text) if operands and operands[0].kind == "set" else None
        return literal if literal is not None else await evaluate(
            statement[base[0].start:base[-1].end], False)
    written = [_enumerated_tuples(node.text) if node.kind == "set" else None for node in operands]
    read = [node.text for node, literal in zip(operands, written) if literal is None]
    if len(read) > 1:
        read_set = f"CrossJoin({', '.join(read)})"
    else:
        read_set = read[0] if read else ""
    out: list[str] = []
    for combination in await evaluate(read_set, True) if read else [""]:
        members = iter(_tuple_members(combination)) if combination else iter(())
        parts = [literal if literal is not None else [next(members)] for literal in written]
        out.extend(
            "(" + ", ".join(member for part in path for member in _tuple_members(part)) + ")"
            for path in product(*parts))
    return out


def _crossed_operands(node: MdxNode) -> list[MdxNode]:
    """The operands of nested CrossJoins in order, without Hierarchize around them."""
    if node.kind == "call" and node.name.casefold() in {"hierarchize", "crossjoin"}:
        args = node.args()
        crossed = node.name.casefold() == "crossjoin"
        if args and (crossed or len(args) == 1) and all(len(arg) == 1 for arg in args):
            return [operand for arg in args for operand in _crossed_operands(arg[0])]
    return [node]


class RankedParentBudget:
    """Bound inner-field ranking across all Generate calls in one Execute."""

    def __init__(self, limit: Callable[[], int]):
        self._limit = limit
        self.used = 0

    def reserve(self, count: int) -> None:
        limit = self._limit()
        if self.used + count > limit:
            raise ValueError(
                f"An inner-field value filter has a limit of {limit} parent members per query. "
                "Filter the outer field to fewer members."
            )
        self.used += count


async def _ranked_together(
    ranking: ChildRanking, context: str, parents: list[tuple[str, list[str]]], values_of: ValuesOf,
) -> list[list[str] | None]:
    """The ranked children of each ``(ranked field's member, other members)`` of
    *parents*, from one read of all their children with the measure.

    The read is the crossed set a report would show, so each cell is the one
    the caller sees for that parent and child. The set crosses the outer
    fields' members, so it can hold combinations that are not parents; their
    rows are left out. None for a parent this read does not settle.
    """
    field = parents[0][0]
    if not parents[0][1]:
        rows = await values_of(
            context, _as_set([f"{member}.Children" for member, _others in parents]), ranking.measure)
        children: dict[tuple, list[RankRow]] = {}
        for row in rows:
            if row[2] is None:
                return [None] * len(parents)
            children.setdefault(member_identity(row[2]), []).append(row)
        found = [children.get(member_identity(member)) for member, _others in parents]
        return [ranking.choose(rows) if rows else None for rows in found]
    if len({member_identity(member) for member, _others in parents}) != 1:
        return [None] * len(parents)
    # Equal values rank in the order of the set, and an empty child counts as
    # zero: both need the field's own members, which the crossed rows lack.
    domain = [row[0] for row in await values_of(context, f"{field}.Children", ranking.measure)]
    known = {member_identity(member) for member in domain}
    outer = [
        _as_set(list({member_identity(member): member for member in column}.values()))
        for column in zip(*(others for _member, others in parents))
    ]
    cells: dict[tuple, dict[tuple, int | Decimal | float | None]] = {}
    for position, value, _parent in await values_of(
        context, f"CrossJoin({', '.join([*outer, f'{field}.Children'])})", ranking.measure,
    ):
        *others, child = (member_identity(member) for member in _tuple_members(position))
        if child not in known:
            return [None] * len(parents)
        cells.setdefault(tuple(others), {})[child] = value
    out: list[list[str] | None] = []
    for _member, others in parents:
        found = cells.get(tuple(member_identity(member) for member in others))
        out.append(ranking.choose(
            [(member, found.get(member_identity(member)), None) for member in domain],
        ) if found else None)
    return out


async def _resolve_call(
    statement: str, call: MdxNode, evaluator_for: EvaluatorFactory, budget: RankedParentBudget,
    values_of: ValuesOf | None,
) -> str:
    args = call.args()
    if len(args) != 2 or not args[1] or len(args[1]) != 1:
        raise ValueError("MDX GENERATE() needs a set and one expression.")
    base, parent_alias = aliased_set_argument(args[0])
    if not base:
        raise ValueError("MDX GENERATE() needs a parent set.")
    body = args[1][0]
    start, end, position = _children_span(body, parent_alias)
    context = _context_statement(statement, call)
    evaluate = evaluator_for(context)
    members: list[str] = []
    seen: set[tuple] = set()
    parents = await _parents(statement, base, evaluate)
    budget.reserve(len(parents))
    paths = [_tuple_members(parent) for parent in parents]
    if any(position >= len(path) for path in paths):
        raise ValueError("MDX DRILLDOWNLEVEL() names a position outside its set's tuples.")
    split = [(path[position], path[:position] + path[position + 1:]) for path in paths]
    ranking = child_ranking(body, (start, end))
    together: list[list[str] | None] = [None] * len(paths)
    if ranking is not None and values_of is not None and len(paths) > 1:
        try:
            together = await _ranked_together(ranking, context, split, values_of)
        except ValueError as exc:
            # Over the result limit, or a set the crossed read cannot express.
            # Each parent on its own is smaller, and a real refusal repeats there.
            logger.info("Ranking each parent on its own: %s", exc)
    for path, (ranked, others), chosen in zip(paths, split, together):
        if chosen is None:
            evaluate = evaluator_for(
                _with_slicer(context, parse_mdx(context), ", ".join(others)) if others else context)
            chosen = await evaluate(
                statement[body.start:start] + f"{ranked}.Children" + statement[end:body.end], False)
        for member in chosen:
            if others:
                member = "(" + ", ".join([*path[:position], member, *path[position + 1:]]) + ")"
            identity = member_identity(member)
            if identity not in seen:
                seen.add(identity)
                members.append(member)
    return _as_set(members)


async def resolve_value_filter_sets(
    statement: str, evaluator_for: EvaluatorFactory, budget: RankedParentBudget,
    values_of: ValuesOf | None,
) -> str:
    """Write each ``Generate(<set> AS [alias], ...)`` subselect filter as its members.

    ``values_of`` reads the children of all parents at once; without it each
    parent is ranked on its own. Raises ValueError (a client fault) when a
    filter cannot be evaluated.
    """
    calls = _generate_calls(statement)
    if any(
        inner is not outer and outer.start <= inner.start < outer.end
        for outer in calls for inner in calls
    ):
        raise ValueError("A value filter inside another value filter's set is not supported.")
    text = statement
    # A nested subselect follows its enclosing axis in the source. Resolve
    # from the end so each outer ranking sees its already reduced inner
    # population; edits after a call leave that call's source spans intact.
    for call in sorted(calls, key=lambda node: node.start, reverse=True):
        replacement = await _resolve_call(text, call, evaluator_for, budget, values_of)
        text = text[:call.start] + replacement + text[call.end:]
    return text

