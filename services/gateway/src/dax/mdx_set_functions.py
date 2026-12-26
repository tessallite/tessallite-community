"""Set functions over an evaluated set: Head/Tail/Subset/Item and Count (Bug-9883).

Excel's cube functions address a set by POSITION and by SIZE, never by its
definition. ``CUBESET`` validates the set with::

    WITH MEMBER [Measures].[XL_SD] AS 'COUNT(<set>)'
    SELECT {[Measures].[XL_SD]} ON 0 FROM [<cube>] CELL PROPERTIES VALUE

and ``CUBERANKEDMEMBER`` fetches the member at a rank with::

    SELECT {HEAD(<set>, 1)} ON 0 FROM [<cube>] CELL PROPERTIES CELL_ORDINAL

The SQL translator has no notion of position or cardinality: it ignored ``HEAD``
(every member came back, so the ranked member was wrong) and answered the
``COUNT`` member with NULL (so ``CUBESET`` showed ``#N/A``).

This module reduces those calls to plain MDX before translation. The inner set is
evaluated by the caller through the ordinary governed Execute path -- the same
statement a client would send as ``SELECT {<set>} ON 0 FROM ...`` -- and the
call is replaced with the explicit members it selects (``{m1, m2}``) or, for a
count, with the number of members. Membership and order therefore come from the
one set evaluator the gateway already has (named-set inlining, Top-N/Filter
translation, persona model, row security); nothing here computes a value from
data. It only counts and slices the member list that evaluation returned.

Fails closed: a call whose position/count argument is not an integer literal is
refused rather than left in the statement, where the translator would drop it
and silently return the whole set.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from itertools import product
from math import prod
from typing import Any

from .cube_model import mdx_hierarchy_head
from .ts_mdx_parser import (
    embedded_expressions,
    encode_for_reference,
    parse_mdx,
    parse_mdx_expression,
    statement_references,
    statement_expression_nodes,
)

# ``evaluate(set_expression, exclude_empty)`` -> the set's tuples in set order,
# each as MDX text (a member unique name, or ``(m1, m2)`` for a multi-member
# tuple). Raises ValueError when the set cannot be evaluated.
SetEvaluator = Callable[[str, bool], Awaitable[list[str]]]

_MAX_REDUCTIONS = 32

# A member unique name (``[A].[B].[C]``, ``[A].[B].&[k]``), ``]]``-escape aware.
def _set_position_nodes(statement: str):
    """Parsed expression nodes for a statement or an expression fragment."""
    try:
        statement_nodes = statement_expression_nodes(statement or "")
        if statement_nodes is not None:
            return statement_nodes
        expression = parse_mdx_expression(statement or "")
        if expression.has_error:
            return None
        return tuple(
            node
            for parsed in embedded_expressions(
                statement or "",
                include_single_quoted_bodies=False,
                require_valid_embedded=True,
                rebase_spans=True,
            )
            for node in parsed.nodes
        )
    except ValueError:
        return None


def _argument_text(statement: str, argument) -> str:
    if not argument:
        return ""
    return statement[argument[0].start:argument[-1].end].strip()


def _contains_strto_call(node) -> bool:
    return any(
        child.kind == "call" and child.name.casefold().startswith("strto")
        for child in node.walk()
    )


def _enumerated_tuples(set_expr: str) -> list[str] | None:
    """The tuples of a literally enumerated set ``{m1, (m2, m3), ...}``, in order.

    An enumerated set's order is the order it is written in, which a query result
    does not preserve, and its members need no evaluation to be counted or
    sliced. Whatever is selected from it still runs through the governed query.
    Returns None for anything that is not a plain enumeration.
    """
    text = set_expr.strip()
    expression = parse_mdx_expression(text)
    if (
        expression.has_error or len(expression.nodes) != 1
        or expression.nodes[0].kind != "set"
        or expression.nodes[0].start != 0
        or expression.nodes[0].end != len(text)
    ):
        return None
    set_node = expression.nodes[0]
    while len(set_node.items) == 1 and set_node.items[0].kind == "set":
        set_node = set_node.items[0]  # ``{{m1, m2}}`` is the same list
    if not set_node.items:
        return []

    def _plain_member(node) -> bool:
        return (
            node.kind == "ref" and len(node.segments) >= 2
            and node.segments[0].kind == "name"
            and node.segments[1].kind == "name"
            and all(segment.kind in {"name", "key"} for segment in node.segments)
        )

    out: list[str] = []
    for part in set_node.args():
        if len(part) != 1:
            return None
        node = part[0]
        if node.kind == "group":
            members = node.args()
            if not all(len(member) == 1 and _plain_member(member[0]) for member in members):
                return None
        elif not _plain_member(node):
            return None
        out.append(text[node.start:node.end].strip())
    return out


def written_points(set_expr: str) -> list[list[str]] | None:
    """The members of each tuple when an axis is written as a list of tuples.

    Excel asks for several CUBEVALUE cells this way: every tuple is one cell,
    so the list needs no product shape and keeps its order (Bug-19515, Bug-19518).
    """
    written = _enumerated_tuples(set_expr) if set_expr else None
    if not written or not all(item.startswith("(") for item in written):
        return None
    points = [
        [node.text for node in parse_mdx_expression(item).walk() if node.kind == "ref"]
        for item in written
    ]
    return points if len({len(point) for point in points}) == 1 else None


# These keep the order of their first set; ``Union`` keeps the order of all of them.
_ORDER_KEEPING_CALLS = frozenset({"addcalculatedmembers", "distinct", "filter", "nonempty"})


def _joined_operands(nodes, call: str, sign: str) -> list | None:
    """The operands of ``call(a, b)`` or ``a <sign> b``; None for anything else."""
    if len(nodes) == 1:
        node = nodes[0]
        # The third argument of ``Union(a, b, ALL)`` is not a set.
        return list(node.args()[:2]) if node.kind == "call" and node.name.casefold() == call else None
    if len(nodes) % 2 and all(node.kind == "op" and node.text == sign for node in nodes[1::2]):
        return [(node,) for node in nodes[::2]]
    return None


def crossed_sets(expr: str) -> tuple[list[str], bool]:
    """The sets that an axis crosses, in order, and whether Order() sorts their tuples.

    Functions that keep every tuple are read through. A drill by a named field
    is its first set: its plan drops the rows of closed members afterwards. A
    set that is not a cross product, such as a list of tuples, is one set.
    """
    ordered = False

    def split(nodes) -> list[str]:
        nonlocal ordered
        operands = None
        if len(nodes) == 1:
            node = nodes[0]
            name = node.name.casefold() if node.kind == "call" else node.kind
            args = node.args() if node.kind in {"call", "group", "set"} else []
            if name in {"crossjoin", "group"} or (name == "set" and len(args) == 1):
                operands = args
            elif args and (
                name in {"hierarchize", "distinct", "addcalculatedmembers", "order"}
                or (name == "drilldownmember" and len(args) > 2 and args[2])
            ):
                inner = split(args[0])
                if len(inner) > 1:
                    ordered |= name == "order"
                    return inner
        else:
            operands = _joined_operands(nodes, "crossjoin", "*")
        if operands and all(operands):
            return [text for operand in operands for text in split(operand)]
        return [expr[nodes[0].start:nodes[-1].end]] if nodes else []

    parsed = parse_mdx_expression(expr)
    return ([expr] if parsed.has_error else split(parsed.nodes)), ordered


def _level_caption_parts(node) -> tuple[str, str | None]:
    """``(hierarchy, caption)`` of ``[D].[H].[Level].[caption]``; empty for anything else."""
    if len(node.segments) != 4 or any(segment.kind != "name" for segment in node.segments):
        return "", None
    dimension, hierarchy, _level, caption = (segment.text for segment in node.segments)
    return ".".join("[" + name.replace("]", "]]") + "]" for name in (dimension, hierarchy)), caption


def written_member_caption(member: str) -> str | None:
    """The caption in ``[D].[H].[caption]`` or ``[D].[H].[Level].[caption]``; None for a key."""
    from .member_uname import parse_member_uname

    _hierarchy, _level, grammar, keys = parse_member_uname(member)
    if grammar == "caption":
        return keys[0]
    nodes = parse_mdx_expression(member).nodes
    return _level_caption_parts(nodes[0])[1] if grammar == "invalid" and len(nodes) == 1 else None


def _written_members(nodes) -> list[tuple[str, str]] | None:
    """``(hierarchy, member)`` of a set that is only a list of written members."""
    from .member_uname import parse_member_uname

    parts = _joined_operands(nodes, "union", "+")
    if parts is None:
        if len(nodes) != 1:
            return None
        node = nodes[0]
        if node.kind == "ref":
            hierarchy, _level, grammar, _keys = parse_member_uname(node.text)
            if grammar not in {"key", "caption"}:
                hierarchy = _level_caption_parts(node)[0]
            return [(hierarchy.casefold(), node.text)] if hierarchy else None
        if node.kind == "call" and node.name.casefold() in _ORDER_KEEPING_CALLS:
            parts = node.args()[:1]
        elif node.kind == "set" or node.kind == "group" and len(node.args()) == 1:
            parts = node.args()
        else:
            return None
    lists = [_written_members(part) for part in parts]
    return None if not lists or None in lists else [member for part in lists for member in part]


def written_member_sets(nodes) -> dict[str, list[str]]:
    """Per hierarchy, the members of a set expression in the order written.

    Reads the set itself and each factor of a CrossJoin. ``Hierarchize`` and
    ``Order`` give their set another order, so nothing below them is read.
    """
    found: dict[str, list[str]] = {}
    written = _written_members(nodes)
    if written is not None:
        if len({hierarchy for hierarchy, _member in written}) == 1:
            found[written[0][0]] = [member for _hierarchy, member in written]
        return found
    factors = _joined_operands(nodes, "crossjoin", "*")
    if factors is None and len(nodes) == 1:
        node, arguments = nodes[0], nodes[0].args() if nodes[0].kind in {"call", "group", "set"} else ()
        if node.kind == "group" or node.kind == "set" and len(arguments) == 1:
            factors = arguments
        elif node.kind == "call" and node.name.casefold() in _ORDER_KEEPING_CALLS:
            factors = arguments[:1]
    for factor in factors or ():
        for hierarchy, members in written_member_sets(factor).items():
            found.setdefault(hierarchy, members)
    return found


# The filter of a longer list of tuples is refused with a message.
_MAX_WRITTEN_TUPLES = 256


def _is_set(nodes) -> bool:
    """Whether *nodes* is written as a set; ``(a, b) + (a, c)`` adds two values."""
    node = nodes[0]
    if node.kind == "group":
        return len(node.args()) == 1 and _is_set(node.args()[0])
    return node.kind == "set" or node.kind == "call" and node.name.casefold() in {"crossjoin", "union"}


def _split(nodes, sign: str) -> list:
    parts = [[]]
    for node in nodes:
        if node.kind == "op" and node.text == sign:
            parts.append([])
        else:
            parts[-1].append(node)
    return [tuple(part) for part in parts]


def _written_tuples(nodes) -> list[tuple[str, ...]] | None:
    """The tuples of a set that joins and crosses written members only, in order."""
    if not nodes:
        return None
    for sign in "+*":
        if len(parts := _split(nodes, sign)) > 1:
            crossed = sign == "*"
            break
    else:
        if len(nodes) != 1:
            return None
        node = nodes[0]
        name = node.name.casefold() if node.kind == "call" else ""
        if node.kind == "ref":
            return [(node.text,)] if _written_members(nodes) else None
        if node.kind not in {"set", "group"} and name not in {"crossjoin", "union"}:
            return None
        parts, crossed = node.args()[:2 if name == "union" else None], node.kind == "group" or name == "crossjoin"
    lists = [_written_tuples(part) for part in parts]
    if None in lists:
        return None
    if not crossed:
        return [item for part in lists for item in part]
    if prod(map(len, lists)) > _MAX_WRITTEN_TUPLES:
        return None
    return [tuple(member for item in items for member in item) for items in product(*lists)]


def write_out_joined_sets(statement: str) -> str:
    """Write ``a + b``, ``{a, {b, c}}`` and a union of crossed lists as one list.

    Each part would otherwise become a filter of the whole axis, which loses
    members, their order, and which country a city of one name belongs to.
    """
    from .mdx_statement_sets import member_identity

    edits: list[tuple[int, int, str]] = []
    for nodes in _expressions(statement):
        added = len(sets := _split(nodes, "+")) > 1
        if not added and len(nodes) == 1:
            sets = nodes[0].args() if nodes[0].kind == "set" else _joined_operands(nodes, "union", "+") or ()
        if len(sets) < 2 or added and not all(part and _is_set(part) for part in sets):
            continue
        start, end = nodes[0].start, nodes[-1].end
        if any(start < done and begin < end for begin, done, _text in edits):
            continue  # part of a set that is written out already
        tuples = _written_tuples(nodes)
        if not tuples or len(tuples[0]) > 1 and len(tuples) > _MAX_WRITTEN_TUPLES:
            continue
        nested = nodes[0].kind == "set" and any(len(part) == 1 and part[0].kind == "set" for part in sets)
        if not (added or nested) and (len(tuples[0]) == 1 or _enumerated_tuples(statement[start:end])):
            continue  # read as written already
        if added or nodes[0].kind == "call" and len(nodes[0].args()) == 2:
            tuples = list({tuple(map(member_identity, item)): item for item in tuples}.values())
        edits.append((start, end, _as_set([item[0] if len(item) == 1 else f"({', '.join(item)})" for item in tuples])))
    for start, end, text in sorted(edits, reverse=True):
        statement = statement[:start] + text + statement[end:]
    return statement


def _expressions(statement: str):
    """Every whole expression of *statement*, an outer one before its parts."""
    runs: list[list] = []
    for node in statement_expression_nodes(statement) or ():
        if runs and "op" in {node.kind, runs[-1][-1].kind}:
            runs[-1].append(node)  # ``a + b`` is one expression
        else:
            runs.append([node])
    pending = [tuple(run) for run in reversed(runs)]
    while pending:
        nodes = pending.pop()
        yield nodes
        if len(nodes) > 1:
            pending += [(node,) for node in nodes if node.kind != "op"]
        elif nodes[0].kind in {"call", "set", "group"}:
            pending += [tuple(part) for part in nodes[0].args() if part]


def _refuse_cut_without_known_order(nodes, func: str) -> None:
    """Refuse a position in a set whose parts are written one after the other.

    The axis answer holds the members of such a set, not the order of its parts,
    so a position would select another member than the one asked for.
    """
    pending = [tuple(nodes)]
    while pending:
        part = pending.pop()
        if _written_members(part) is not None:
            continue
        sets = _joined_operands(part, "union", "+")
        node = part[0] if len(part) == 1 else None
        if sets is None and node is not None and node.kind == "set":
            sets = node.args()
        if sets is not None and len(sets) > 1:
            raise ValueError(
                f"{func} needs the order of a set that joins several sets, which is not "
                "supported. List the members in one set, or ask for the whole set."
            )
        if node is None:
            pending.extend((child,) for child in part)
        elif node.kind in {"group", "set"}:
            pending.extend(node.args())
        elif node.kind == "call" and node.name.casefold() in _ORDER_KEEPING_CALLS:
            pending.extend(node.args()[:1])
        elif node.kind == "call" and node.name.casefold() == "crossjoin":
            pending.extend(node.args())


def _members_count_operand_end(node) -> int | None:
    """End offset of the set in ``<level or hierarchy>.Members.Count`` (Bug-10937).

    Excel sizes a slicer with ``[D].[H].[L].members.count``. The grammar reads
    that as one member reference whose last two segments are bare identifiers,
    not as a ``.Count`` access on a set, so it is recognised here: the segments
    before ``.Count`` are the set whose members are counted. Returns None for
    any other reference.
    """
    segments = node.segments
    if node.kind != "ref" or len(segments) < 3:
        return None
    count, members = segments[-1], segments[-2]
    if not (
        count.kind == "ident" and count.dotted and count.text.casefold() == "count"
        and members.kind == "ident" and members.dotted
        and members.text.casefold() in {"members", "allmembers"}
        and all(segment.kind == "name" for segment in segments[:-2])
    ):
        return None
    return members.end


def has_set_position_functions(statement: str) -> bool:
    """Whether parsed statement expressions contain a set-position operation."""
    expressions = _set_position_nodes(statement or "")
    if expressions is None:
        return False
    return any(
        node.kind == "call" and node.name.casefold() in {
            "head", "tail", "subset", "count",
        }
        or node.kind == "access" and node.name.casefold() in {"item", "count"}
        or _members_count_operand_end(node) is not None
        for expression in expressions
        for node in expression.walk()
    )


def _int_arg(value: str, func: str) -> int:
    try:
        return int(value.strip())
    except ValueError:
        raise ValueError(
            f"MDX {func}() needs a whole-number literal for its position/count "
            f"argument; '{value.strip()}' cannot be evaluated here. The call is "
            "refused rather than ignored, so the whole set is never returned in "
            "its place."
        ) from None


def _as_set(tuples: list[str]) -> str:
    return "{" + ", ".join(tuples) + "}"


async def reduce_set_position_functions(
    statement: str,
    evaluate: SetEvaluator,
    *,
    calculation_members: list | None = None,
) -> str:
    """Replace Head/Tail/Subset/Item/Count over a set with their result.

    Innermost-first by construction: each set operand is evaluated through
    *evaluate*, whose own statement is reduced the same way before it runs.
    A literally enumerated operand is taken as written (see
    :func:`_enumerated_tuples`).
    """

    async def tuples_of(set_expr: str, exclude_empty: bool, position_of: str = "") -> list[str]:
        literal = None if exclude_empty else _enumerated_tuples(set_expr)
        if literal is not None:
            return literal
        if position_of:
            _refuse_cut_without_known_order(parse_mdx_expression(set_expr).nodes, position_of)
        return await evaluate(set_expr, exclude_empty)

    def metadata_owns_access(expressions, access) -> bool:
        """Leave a set-looking access alone only when metadata owns its body."""
        from .mdx_member_metadata import classify_member_metadata

        for expression in expressions:
            if expression.start <= access.start and access.end <= expression.end:
                if classify_member_metadata(expression.text) is not None:
                    return True
        return False

    text = statement
    # The calculation owner validated these whole expressions before reduction.
    # A running prefix owns its dynamic Head subtree. An axis percentage owns
    # its Axis().Item() coordinate because it depends on the original report.
    # Re-read parser spans after each static replacement, since earlier probe
    # reductions can shift a later WITH body's source offsets.
    owned_calculations = {
        calc.expression: calc.calc_type for calc in calculation_members or []
        if calc.calc_type in {"running_total", "pct_row_total", "pct_col_total"}
    }
    ignored_spans: set[tuple[int, int]] = set()
    reductions = 0
    while reductions <= _MAX_REDUCTIONS:
        expressions = _set_position_nodes(text)
        if expressions is None:
            return text
        owned_spans = [
            (*member.expression_span, owned_calculations[member.expression])
            for member in parse_mdx(text).with_members
            if member.expression in owned_calculations
        ] if owned_calculations else []
        unique: dict[tuple[int, int, str, str], Any] = {}
        for expression in expressions:
            for node in expression.walk():
                axis_item = (
                    node.kind == "access" and node.name.casefold() == "item"
                    and len(node.items) == 2 and node.items[0].kind == "call"
                    and node.items[0].name.casefold() == "axis"
                )
                if any(
                    start <= node.start and node.end <= end and (kind == "running_total" or axis_item)
                    for start, end, kind in owned_spans
                ):
                    continue
                if (
                    node.kind == "call"
                    and node.name.casefold() in {"head", "tail", "subset", "count"}
                ) or (
                    node.kind == "access"
                    and node.name.casefold() in {"item", "count"}
                ) or _members_count_operand_end(node) is not None:
                    key = (node.start, node.end, node.kind, node.name.casefold())
                    if (node.start, node.end) not in ignored_spans:
                        unique.setdefault(key, node)
        if not unique:
            return text

        match = min(
            unique.values(),
            key=lambda node: (
                node.start,
                0 if node.kind == "call" else 1,
                node.end,
            ),
        )

        if match.kind == "call":
            func = match.name.upper()
            args = [_argument_text(text, arg) for arg in match.args()]
            set_expr = args[0] if args else ""
            if not set_expr:
                raise ValueError(f"MDX {func}() needs a set argument.")
            if func == "COUNT":
                flag = args[1].strip().upper() if len(args) > 1 else ""
                if flag not in ("", "INCLUDEEMPTY", "EXCLUDEEMPTY"):
                    raise ValueError(
                        f"MDX COUNT() flag '{args[1].strip()}' is not supported."
                    )
                tuples = await tuples_of(set_expr, flag == "EXCLUDEEMPTY")
                replacement = str(len(tuples))
            else:
                tuples = await tuples_of(set_expr, False, match.name)
                if func in ("HEAD", "TAIL"):
                    n = _int_arg(args[1], func) if len(args) > 1 else 1
                    if n <= 0:
                        picked: list[str] = []
                    elif func == "HEAD":
                        picked = tuples[:n]
                    else:
                        picked = tuples[-n:]
                else:  # SUBSET(set, start[, count])
                    if len(args) < 2:
                        raise ValueError("MDX SUBSET() needs a start position.")
                    start = max(_int_arg(args[1], func), 0)
                    if len(args) > 2:
                        picked = tuples[start: start + max(_int_arg(args[2], func), 0)]
                    else:
                        picked = tuples[start:]
                replacement = _as_set(picked)
            text = text[:match.start] + replacement + text[match.end:]
            reductions += 1
            ignored_spans.clear()
            continue

        if match.kind == "ref":
            # ``<level>.Members.Count``: the members come from the governed set
            # evaluation; only their number is used.
            operand = text[match.start:_members_count_operand_end(match)]
            tuples = await tuples_of(operand, False)
            text = text[:match.start] + str(len(tuples)) + text[match.end:]
            reductions += 1
            ignored_spans.clear()
            continue

        # Method forms: ``<set>.Item(n)`` / ``<set>.Count``.
        receiver = match.items[0] if match.items else None
        while receiver is not None and receiver.kind == "group":
            if len(receiver.items) != 1:
                receiver = None
                break
            receiver = receiver.items[0]
        if receiver is None or receiver.kind not in ("set", "call"):
            if metadata_owns_access(expressions, match):
                ignored_spans.add((match.start, match.end))
                continue
            raise ValueError(
                f"MDX set .{match.name} access has an unsupported receiver; "
                "the operation cannot be safely reduced."
            )
        if _contains_strto_call(receiver):
            if metadata_owns_access(expressions, match):
                # The complete expression is an identity/property request handled
                # by the member metadata owner, not a set-valued operation.
                ignored_spans.add((match.start, match.end))
                continue
            raise ValueError(
                f"MDX set .{match.name} access uses a member conversion that "
                "is not an owned metadata expression."
            )

        operand = text[receiver.start:receiver.end].strip()
        by_position = match.name.casefold() == "item"
        tuples = await tuples_of(operand, False, "Item" if by_position else "")
        if by_position:
            item_args = match.items[1:]
            if len(item_args) != 1:
                raise ValueError("MDX set .Item() needs one whole-number position.")
            index_text = text[item_args[0].start:item_args[0].end].strip()
            idx = _int_arg(index_text, "Item")
            if idx < 0:
                raise ValueError("MDX set .Item() needs a non-negative position.")
            replacement = tuples[idx] if idx < len(tuples) else "{}"
        else:
            if len(match.items) != 1:
                raise ValueError("MDX set .Count does not accept arguments.")
            replacement = str(len(tuples))
        # Consume the full access, including transparent grouping parentheses.
        # For an ungrouped receiver, match.start equals receiver.start.
        text = text[:match.start] + replacement + text[match.end:]
        reductions += 1
        ignored_spans.clear()
    raise ValueError(
        "MDX statement nests too many set position functions to evaluate."
    )


# --------------------------------------------------------------------------
# Set-valued slicers (Bug-10537). ``CUBEVALUE(conn, <CUBESET>, measure)`` sends
#   WITH MEMBER [D].[H].[XL_SD0] AS 'AGGREGATE(<set>)' SELECT ... WHERE([D].[H].[XL_SD0])
# and a saved set in a slicer inlines to ``WHERE(TopCount(...))``. The member
# filter extractor understands explicit members only, so each set is replaced by
# the members it evaluates to; the query then aggregates the measure over exactly
# those members (an IN filter), so non-additive measures stay correct. Sets are
# evaluated in the cube context -- MDSCHEMA_SETS publishes saved sets as static.
# --------------------------------------------------------------------------

# Slicer functions with their own translation (KPI members, parameter binding).
SLICER_TRANSLATED_FUNCS = frozenset({
    "KPIVALUE", "KPIGOAL", "KPISTATUS", "KPITREND", "KPIWEIGHT",
    "STRTOSET", "STRTOMEMBER", "STRTOTUPLE",
})


def has_set_valued_slicer(statement: str) -> bool:
    """Cheap pre-check for :func:`reduce_set_slicers`."""
    parsed = parse_mdx(statement or "")
    if parsed.has_error or not parsed.where_text:
        return False
    for member in parsed.with_members:
        if not _slicer_references_member(parsed.where_text, member.name):
            continue
        expression = parse_mdx_expression(member.expression)
        if not expression.has_error and any(
            node.kind == "call" and node.name.casefold() == "aggregate"
            for root in expression.nodes for node in root.walk()
        ):
            return True
    where = parse_mdx_expression(parsed.where_text)
    if where.has_error:
        return False
    return any(
        node.kind == "call" and node.name.upper() not in SLICER_TRANSLATED_FUNCS
        for root in where.nodes for node in root.walk()
    )


def _slicer_references_member(where_text: str, member_name: str) -> bool:
    """An axis declaration is not a slicer merely because WHERE exists."""
    name = parse_mdx_expression(member_name)
    where = parse_mdx_expression(where_text)
    if name.has_error or where.has_error or len(name.nodes) != 1:
        return False
    identity = _member_identity(name.nodes[0])
    return identity is not None and any(
        _member_identity(node) == identity
        for root in where.nodes for node in root.walk()
        if node.kind == "ref"
    )


def _member_list(tuples: list[str], what: str) -> str:
    if not tuples:
        raise ValueError(
            f"{what} is empty for this user, so there is no value to show."
        )
    from .mdx_filter_limit import require_evaluated_filter_limit

    require_evaluated_filter_limit(tuples)
    if any(t.strip().startswith("(") for t in tuples):
        return _cross_product_slicer(tuples, what)
    return _as_set(tuples)


def _cross_product_slicer(tuples: list[str], what: str) -> str:
    """Bug-10568: reduce a multi-hierarchy tuple set to one member set per
    hierarchy, ``({a1, a2}, {b1, b2})``, which the slicer translates to one IN
    filter per hierarchy.

    That is exact only when the tuples are the FULL cross product of their
    per-hierarchy members: then "rows matching any tuple" equals "rows whose
    every hierarchy is in its member set", for additive and non-additive
    measures alike. Anything else (a partial product, mixed shapes, a
    hierarchy repeated inside a tuple) is refused, never approximated.
    """
    return "(" + ", ".join(_as_set(col) for col in _cross_product_columns(tuples, what)) + ")"


def _cross_product_columns(tuples: list[str], what: str) -> list[list[str]]:
    """Return the independent member lists of a proven complete tuple product."""
    refuse = ValueError(
        f"{what} spans more than one hierarchy in a shape that is not a full "
        "cross product of its members; a total over such a set is not "
        "supported yet."
    )
    rows: list[list[str]] = []
    for t in tuples:
        text = t.strip()
        expression = parse_mdx_expression(text)
        if (
            expression.has_error or len(expression.nodes) != 1
            or expression.nodes[0].kind != "group"
            or expression.nodes[0].start != 0
            or expression.nodes[0].end != len(text)
        ):
            raise refuse
        members = expression.nodes[0].args()
        if any(len(member) != 1 for member in members):
            raise refuse
        row = [text[member[0].start:member[0].end].strip() for member in members]
        if any(
            member[0].kind != "ref"
            or len(member[0].segments) < 2
            or member[0].segments[0].kind != "name"
            or member[0].segments[1].kind != "name"
            for member in members
        ):
            raise refuse
        rows.append(row)
    width = len(rows[0])
    if width < 2 or any(len(r) != width for r in rows):
        raise refuse
    hiers: list[tuple[str, str]] = []
    columns: list[list[str]] = []
    for pos in range(width):
        seen_h: set[tuple[str, str]] = set()
        col: list[str] = []
        for r in rows:
            reference = parse_mdx_expression(r[pos])
            if (
                reference.has_error or len(reference.nodes) != 1
                or reference.nodes[0].kind != "ref"
                or len(reference.nodes[0].segments) < 2
                or reference.nodes[0].segments[0].kind != "name"
                or reference.nodes[0].segments[1].kind != "name"
            ):
                raise refuse
            segments = reference.nodes[0].segments
            seen_h.add((segments[0].text.casefold(), segments[1].text.casefold()))
            if r[pos] not in col:
                col.append(r[pos])
        if len(seen_h) != 1:
            raise refuse
        hiers.append(seen_h.pop())
        columns.append(col)
    if len(set(hiers)) != width:
        raise refuse
    expected = 1
    for col in columns:
        expected *= len(col)
    if len({tuple(r) for r in rows}) != expected:
        raise refuse
    return columns


def _member_identity(node) -> tuple[tuple[str, str], ...] | None:
    if node.kind != "ref" or not node.segments:
        return None
    if any(segment.kind not in {"name", "key"} for segment in node.segments):
        return None
    return tuple((segment.kind, segment.text.casefold()) for segment in node.segments)


def _measure_identity(node) -> tuple[tuple[str, str], ...] | None:
    identity = _member_identity(node)
    if identity is None or len(identity) != 2 or identity[0] != ("name", "measures"):
        return None
    return identity


def _require_query_measure_expression(parsed, argument: list) -> None:
    """Bug-10585: ``AGGREGATE(<set>, <measure>)`` is the one-argument form when the
    measure is the only measure the query asks for: the member then totals that
    same measure over the set. Any other expression is refused, because the
    reduction to an IN filter aggregates the query's own measure."""
    expression = argument[0] if len(argument) == 1 else None
    wanted = _measure_identity(expression) if expression is not None else None
    if wanted is None:
        raise ValueError(
            "AGGREGATE(<set>, <expression>) is supported only when the expression "
            "is the measure the query asks for."
        )
    asked: set[tuple[tuple[str, str], ...]] = set()
    for text in [axis.raw_expr for axis in parsed.axes] + [parsed.where_text]:
        tree = parse_mdx_expression(text or "")
        if tree.has_error:
            raise ValueError("The MDX statement could not be parsed safely.")
        asked.update(
            identity for root in tree.nodes for node in root.walk()
            if (identity := _measure_identity(node)) is not None
        )
    if asked != {wanted}:
        raise ValueError(
            "AGGREGATE(<set>, <expression>) is supported only when the expression "
            "is the measure the query asks for."
        )


def _declaration_span(parsed, member) -> tuple[int, int]:
    """Source span that removes one WITH MEMBER (the whole WITH when it is the only one)."""
    if (
        len(parsed.with_members) == 1 and not parsed.with_sets
        and parsed.with_clause_span[0] >= 0
    ):
        span = parsed.with_clause_span
    else:
        span = member.span
    if span[0] < 0 or span[1] <= span[0]:
        raise ValueError("The calculated slicer member has no source span.")
    return span


def declared_members(statement: str) -> list[str]:
    """Names of the statement's WITH MEMBER declarations, as written."""
    parsed = parse_mdx(statement or "")
    return [] if parsed.has_error else [member.name for member in parsed.with_members]


def drop_member_declarations(statement: str, names: list[str]) -> str:
    """Remove the WITH MEMBER declarations written with these names.

    Used when a slicer was reduced on a copy of the statement: the members
    :func:`reduce_set_slicers` replaced there are dropped from the original too,
    so no declaration is left that nothing references.
    """
    text = statement
    for name in names:
        parsed = parse_mdx(text)
        if parsed.has_error:
            raise ValueError("The MDX slicer statement could not be parsed safely.")
        member = next((m for m in parsed.with_members if m.name == name), None)
        if member is not None:
            text = _apply_source_replacements(text, [(*_declaration_span(parsed, member), "")])
    return text


def _apply_source_replacements(
    text: str, replacements: list[tuple[int, int, str]],
) -> str:
    for start, end, replacement in sorted(replacements, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


async def reduce_set_slicers(statement: str, evaluate: SetEvaluator) -> str:
    """Replace set-valued slicers with the explicit members they evaluate to.

    Fails closed: a set that cannot be evaluated raises ValueError (a client
    fault); anything left unreduced is refused by the gateway's slicer check.
    """
    text = statement
    # 1. WITH MEMBER <non-measure> AS 'AGGREGATE(<set>)' referenced by the slicer.
    for _ in range(_MAX_REDUCTIONS):
        parsed = parse_mdx(text)
        if parsed.has_error:
            raise ValueError("The MDX slicer statement could not be parsed safely.")
        candidate = None
        for member in parsed.with_members:
            if not _slicer_references_member(parsed.where_text, member.name):
                continue
            name_expression = parse_mdx_expression(member.name)
            if (
                name_expression.has_error or len(name_expression.nodes) != 1
                or name_expression.nodes[0].kind != "ref"
            ):
                continue
            name_node = name_expression.nodes[0]
            identity = _member_identity(name_node)
            if not identity or name_node.segments[0].text.casefold() == "measures":
                continue
            body = parse_mdx_expression(member.expression)
            if (
                body.has_error or len(body.nodes) != 1
                or body.nodes[0].kind != "call"
                or body.nodes[0].name.casefold() != "aggregate"
            ):
                continue
            arguments = body.nodes[0].args()
            if len(arguments) == 2:
                _require_query_measure_expression(parsed, arguments[1])
            elif len(arguments) != 1:
                raise ValueError("AGGREGATE() takes a set and at most one measure.")
            if not arguments[0]:
                raise ValueError("AGGREGATE() needs a set argument.")
            set_expression = member.expression[
                arguments[0][0].start:arguments[0][-1].end
            ].strip()
            candidate = member, identity, set_expression
            break
        if candidate is None:
            break

        member, identity, set_expression = candidate
        members = _member_list(
            await evaluate(set_expression, False), "The set in this CUBEVALUE",
        )
        references = statement_references(text)
        replacements = [
            (reference.node.start, reference.node.end, encode_for_reference(members, reference))
            for reference in references
            if not reference.declared
            and reference.node.kind == "ref"
            and _member_identity(reference.node) == identity
            and reference.node.start >= 0
            and reference.node.end > reference.node.start
        ]
        replacements.append((*_declaration_span(parsed, member), ""))
        text = _apply_source_replacements(text, replacements)

    # 2. Set functions (a saved set's inlined definition, TopCount, Filter, ...)
    # written directly in the slicer.
    for _ in range(_MAX_REDUCTIONS):
        parsed = parse_mdx(text)
        if parsed.has_error:
            raise ValueError("The MDX slicer statement could not be parsed safely.")
        if not parsed.where_text or parsed.where_span[0] < 0:
            return text
        where = parse_mdx_expression(parsed.where_text)
        if where.has_error:
            raise ValueError("The MDX slicer expression could not be parsed safely.")
        call = next((
            node for root in where.nodes for node in root.walk()
            if node.kind == "call" and node.name.upper() not in SLICER_TRANSLATED_FUNCS
        ), None)
        if call is None:
            return text

        target = call
        for parent in where.enclosing(call.start, call.end):
            if parent.kind != "set":
                continue
            items = parent.args()
            if (
                len(items) == 1 and len(items[0]) == 1
                and items[0][0].start == call.start
                and items[0][0].end == call.end
            ):
                target = parent
                break
        members = _member_list(
            await evaluate(
                text[parsed.where_span[0] + call.start:parsed.where_span[0] + call.end],
                False,
            ),
            "The set in this slicer",
        )
        start = parsed.where_span[0] + target.start
        end = parsed.where_span[0] + target.end
        text = text[:start] + members + text[end:]
    raise ValueError("MDX slicer nests too many set functions to evaluate.")


def _axis_expression_nodes(statement: str, parsed):
    """Read axis expressions with original spans, excluding scalar WITH bodies."""
    start, stop = parsed.with_clause_span
    if start >= 0:
        statement = statement[:start] + " " * (stop - start) + statement[stop:]
    return statement_expression_nodes(statement) or ()


def _all_member_axis_sets(
    statement: str, *, every_list: bool = False,
) -> list[tuple[int, int, int, list, bool]]:
    """Axes written as a set of one hierarchy's members from different levels.

    ``{[D].[H].[All], [D].[H].[Country].&[AE]}`` (also what ``Head`` over a
    ``DrilldownLevel`` reduces to), ``{[D].[H].[All], [D].[H].[Country].Members}``
    and ``{[D].[H].[Country].&[GB], [D].[H].[City].&[DE]&[Berlin]}`` name members
    of several levels of one hierarchy. SSAS, Mondrian and icCube answer each
    listed member on its own: the All member is the grand total and every
    other member its own value, in the order written, or in hierarchy order
    under ``Hierarchize`` (Bug-11681). Returns ``(start, end, axis, items,
    hierarchize)`` per such axis set: the set's span in *statement*, its axis
    (0 or 1), its items as ``("member" | "level", text)`` and whether
    ``Hierarchize`` orders it. ``every_list`` also returns sets of one level.
    """
    from .mdx_statement_sets import member_identity
    from .member_uname import CalculatedGroupKey, is_all_member_token, parse_member_uname

    parsed = parse_mdx(statement or "")
    if parsed.has_error or parsed.is_drillthrough or not parsed.axes:
        return []
    from_start = parsed.from_clause_span[0]
    with_end = parsed.with_clause_span[1]
    # A calculated member of the statement is not a member of the rollup.
    calculated = {member_identity(member.name) for member in parsed.with_members}
    axis_numbers = {"0": 0, "COLUMNS": 0, "1": 1, "ROWS": 1}
    axis_texts = {
        axis.raw_expr.strip(): axis_numbers[axis.axis_name.upper()]
        for axis in parsed.axes if axis.axis_name.upper() in axis_numbers
    }

    def _items(text: str, set_node) -> list | None:
        items: list[tuple[str, str]] = []
        for part in set_node.args():
            if len(part) != 1 or part[0].kind != "ref":
                return None
            node = part[0]
            segments = node.segments
            written = text[node.start:node.end].strip()
            if (
                len(segments) in (3, 4)
                and all(segment.kind == "name" for segment in segments[:-1])
                and segments[-1].kind == "ident" and segments[-1].dotted
                and segments[-1].text.casefold() == "members"
                and (len(segments) == 3 or not is_all_member_token(segments[-2].text))
            ):
                items.append(("level", written))
                continue
            if (
                len(segments) < 3 or segments[0].kind != "name" or segments[1].kind != "name"
                or any(segment.kind not in ("name", "key") for segment in segments)
            ):
                return None
            items.append(("member", written))
        return items

    # This scan owns axis sets, not calculation bodies. Keep original spans
    # while excluding WITH definitions, whose scalar grammar also admits
    # mathematical operators that the set-expression parser does not accept.
    nodes = _axis_expression_nodes(statement, parsed)
    found: list[tuple[int, int, int, list, bool]] = []
    for node in nodes:
        if node.start < with_end or (from_start >= 0 and node.start >= from_start):
            continue
        text = statement[node.start:node.end]
        if text.strip() not in axis_texts:
            continue
        hierarchize = False
        set_node = node
        if node.kind == "call" and node.name.casefold() == "hierarchize":
            arguments = node.args()
            if len(arguments) != 1 or len(arguments[0]) != 1 or arguments[0][0].kind != "set":
                continue
            set_node, hierarchize = arguments[0][0], True
        if set_node.kind != "set":
            continue
        items = _items(statement, set_node)
        if not items or any(
            member_identity(t) in calculated
            or any(isinstance(k, CalculatedGroupKey) for k in parse_member_uname(t)[3])
            for _k, t in items
        ):
            continue
        names = [
            parse_member_uname(t if kind == "member" else t.rsplit(".", 1)[0] + ".&[_]")
            for kind, t in items
        ]
        hierarchies = {hierarchy.casefold() for hierarchy, *_ in names}
        grammars = [grammar for _hierarchy, _level, grammar, _keys in names]
        if (
            len(hierarchies) != 1 or "" in hierarchies or "[measures]" in hierarchies
            or any(grammar not in ("all", "key", "caption") for grammar in grammars)
        ):
            continue
        levels = {
            (level or "").casefold() for (_h, level, grammar, _k) in names
            if grammar == "key" and level
        }
        has_all = "all" in grammars
        others = [kind for kind, _t in items if kind == "level"] + [
            g for g in grammars if g in ("key", "caption")
        ]
        if not every_list and not (has_all and others) and not (
            # Several levels, whole or by member, without the All member (Bug-19609).
            len(levels) > 1
            and all(grammar == "key" for grammar in grammars)
            and all(level for (_h, level, _g, _k) in names)
        ):
            continue
        found.append((node.start, node.end, axis_texts[text.strip()], items, hierarchize))
    return found


# Calls that keep a member set as it is, order it or cut it: a total listed in
# one of them is still a position of the axis.
_POSITION_KEEPING_CALLS = frozenset({
    "addcalculatedmembers", "crossjoin", "distinct", "head", "hierarchize", "nonempty",
    "subset", "tail",
})


def plan_nested_level_sets(
    statement: str, hierarchy_levels: dict[str, tuple[str, tuple[str, ...]]],
    flat_levels: dict[str, frozenset[str]], *, refuse: bool,
) -> str:
    """Write a listed total beside its first level in the form that plans totals.

    ``{<All member>, <first level>.Members}`` inside another set is by
    definition ``DrilldownLevel({<All member>})``; a set that is the whole axis
    has its own answer (``_all_member_axis_sets``), which knows the All member
    by its name only. Inside another set, any other list of several levels has
    no answer: with *refuse* it is refused, because only one level was shown.
    """
    from .mdx_statement_sets import member_identity
    from .member_uname import parse_member_uname
    from .ts_mdx_parser import statement_axis_nodes

    parsed = parse_mdx(statement or "")
    if parsed.has_error or parsed.is_drillthrough:
        return statement
    calculated = {member_identity(member.name) for member in parsed.with_members}
    axis_texts = {axis.raw_expr.strip() for axis in parsed.axes}
    replacements: list[tuple[int, int, str]] = []

    def level_of(node: Any) -> tuple[str, int, str | None] | None:
        """The hierarchy, the depth (0 for the total) and the All member's name."""
        segments = node.segments
        if node.kind != "ref" or len(segments) < 3 or any(s.kind != "name" for s in segments[:2]):
            return None
        prefix = node.text[:segments[1].end - node.start]
        hierarchy, level, grammar, keys = parse_member_uname(node.text)
        expansion = segments[-1].kind == "ident" and segments[-1].text.casefold() == "members"
        if expansion:
            hierarchy, level, grammar, keys = parse_member_uname(node.text[:segments[-2].end - node.start])
        scoped = hierarchy_levels.get(prefix.casefold())
        if scoped is None:
            return None
        wire, levels = scoped
        if grammar == "all":
            return wire, 0, f"{prefix}.[All]"
        if expansion:
            names = [name.casefold() for name in levels]
            name = segments[2].text.casefold() if len(segments) == 4 else None
            if len(levels) == 1 and (name is None or name == names[0] or name in flat_levels.get(prefix.casefold(), ())):
                return wire, 1, None
            return (wire, names.index(name) + 1, None) if name in names else None
        if grammar not in {"key", "caption"} or member_identity(node.text) in calculated:
            return None
        # A listed member is not its whole level.
        return wire, -len(keys), None

    def visit(node: Any, whole_axis: bool) -> None:
        if node.kind == "set":
            parts = node.args()
            listed = [level_of(part[0]) if len(part) == 1 else None for part in parts]
            if len(listed) > 1 and all(listed) and len({item[0] for item in listed}) == 1:
                depths = [item[1] for item in listed]
                if whole_axis:
                    replacements.extend(
                        (part[0].start, part[0].end, item[2])
                        for part, item in zip(parts, listed, strict=True)
                        if item[2] and part[0].segments[-1].kind == "ident"
                    )
                elif depths == [0, 1]:
                    replacements.append((node.start, node.end, f"DrilldownLevel({{{listed[0][2]}}})"))
                elif refuse and len({abs(depth) for depth in depths}) > 1:
                    raise ValueError(
                        f"{node.text} lists members of several levels inside another set, "
                        "which is not supported. Put the list alone on the axis, or ask for "
                        "each level in a separate statement."
                    )
                return
        elif node.kind == "call":
            if node.name.casefold() not in _POSITION_KEEPING_CALLS:
                return
            whole_axis = whole_axis and node.name.casefold() == "hierarchize"
        elif node.kind != "group":
            return
        for part in node.args():
            for item in part:
                visit(item, whole_axis and node.kind == "call")

    from_start = parsed.from_clause_span[0]
    for node in statement_axis_nodes(statement) or ():
        if node.start < from_start:
            visit(node, statement[node.start:node.end].strip() in axis_texts)
    for start, end, text in sorted(replacements, reverse=True):
        statement = statement[:start] + text + statement[end:]
    return statement


# The arguments that are sets of members, for each function whose members the
# axis planner reads as a filter. A total is not a filter, so it would be lost.
_TOTAL_LOSING_CALLS = {
    "addcalculatedmembers": slice(0, 1), "ascendants": slice(0, 1), "distinct": slice(0, 1),
    "drilldownlevel": slice(0, 1), "drilldownmember": slice(0, 1), "drilluplevel": slice(0, 1),
    "drillupmember": slice(0, 1), "generate": slice(1, 2), "hierarchize": slice(0, 1),
    "iif": slice(1, 3), "nonempty": slice(0, 1), "strtomember": slice(0, 1),
    "strtoset": slice(0, 1), "toggledrillstate": slice(0, 1), "union": slice(0, 2),
}
# Functions that answer a total in their own set, but not one listed beside them.
_TOTAL_KEEPING_CALLS = frozenset({
    "bottompercent", "bottomsum", "head", "order", "subset", "tail", "toppercent", "topsum",
})
# Functions that choose members, which a total written beside them would follow.
_CHOOSING_CALLS = (_TOTAL_KEEPING_CALLS - {"order"}) | {"bottomcount", "filter", "topcount"}
# ``[(All)].Members`` is answered inside these, unlike the All member's name.
_ALL_LEVEL_KEEPING_CALLS = frozenset({
    "addcalculatedmembers", "distinct", "drilldownlevel", "generate", "hierarchize", "nonempty", "strtoset",
})


def refuse_lost_totals(statement: str, hierarchy_levels: dict[str, tuple[str, tuple[str, ...]]]) -> None:
    """Refuse a hierarchy's All member where the axis would lose its position.

    Inside a set function, or in a list with one, the total was dropped, named
    after another member, or replaced by the members. ``{<All member>, ...}`` of
    plain members and ``DrilldownLevel({<All member>})`` are answered, the last
    not beside chosen members, whose value its total would show.
    """
    from .mdx_statement_sets import member_identity
    from .member_uname import CalculatedGroupKey, escape_mdx_bracket, parse_member_uname
    from .ts_mdx_parser import decode_mdx_string, statement_axis_nodes

    parsed = parse_mdx(statement or "")
    if parsed.has_error or parsed.is_drillthrough:
        return
    calculated = {member_identity(member.name) for member in parsed.with_members}

    def owner_of(node: Any) -> tuple[str, tuple[str, ...]]:
        """The hierarchy a reference names, as written, and its levels."""
        owner = node.text[:node.segments[1].end - node.start] if len(node.segments) > 1 else node.text
        return owner, hierarchy_levels.get(owner.casefold(), (owner, ()))[1]

    def check_total(node: Any, place: str, function: str) -> None:
        segments = node.segments
        expanded = segments[-1].kind == "ident" and segments[-1].text.casefold() in {"members", "allmembers"}
        name = node.text[:segments[-2].end - node.start] if expanded and len(segments) > 2 else node.text
        if (
            len(segments) < 3 or parse_member_uname(name)[2] != "all"
            or member_identity(name) in calculated
            or expanded and function in _ALL_LEVEL_KEEPING_CALLS
        ):
            return
        owner, levels = owner_of(node)
        members = f"{owner}.[{escape_mdx_bracket(levels[0])}].Members" if levels else f"{owner}.Members"
        raise ValueError(
            f"{node.text.strip()} is a total and cannot be used {place}. List the total next to "
            f"the members in one plain set, without a function, for example {{{owner}.[All], {members}}}, "
            f"or use {members} for the members only."
        )

    def set_part(part: Any) -> str | None:
        """The part of a list that the axis reads as a filter, as the user knows it."""
        for node in part:
            name = node.name.casefold() if node.kind == "call" else ""
            if node.kind == "set":
                return "in a list with another set in braces"
            if node.kind == "ref" and node.segments[-1].text.casefold() == "children":
                return "in a list with .Children"
            if name != "drilldownlevel" and (name in _TOTAL_LOSING_CALLS or name in _TOTAL_KEEPING_CALLS):
                return f"in a list with {node.name}()"
        return None

    def is_chosen(ref: Any) -> bool:
        """A written member that filters the axis: no total, and no calculated member, which Excel lists here."""
        if len(ref.segments) < 3 or ref.segments[0].text.casefold() == "measures" or ref.segments[-1].kind == "ident":
            return False
        _hierarchy, _level, grammar, keys = parse_member_uname(ref.text)
        return grammar != "all" and member_identity(ref.text) not in calculated and not any(
            isinstance(key, CalculatedGroupKey) for key in keys
        )

    def beside_chosen(parts: Any) -> str | None:
        """Where a list holds written members or a chosen set beside its other parts."""
        for node in (node for part in parts for root in part for node in root.walk()) if len(parts) > 1 else ():
            if node.name.casefold() in _CHOOSING_CALLS if node.kind == "call" else node.kind == "ref" and is_chosen(node):
                return "inside DrilldownLevel() in a list with chosen members"
        return None

    def visit(nodes: Any, place: str | None, function: str, drilled: str | None = None) -> None:
        if any(node.kind == "op" and node.text.strip() == "+" for node in nodes):
            place = place or "in sets joined with +"
            drilled = drilled or beside_chosen([(node,) for node in nodes])
        for node in nodes:
            args = node.args()
            if node.kind == "ref":
                if place:
                    check_total(node, place, function)
            elif node.kind == "string":
                if place:
                    visit(parse_mdx_expression(decode_mdx_string(node.text)).nodes, place, function, drilled)
            elif node.kind == "access":
                visit(node.items[:1], place, function, drilled)
            elif node.kind in {"set", "group"}:
                beside, below = None, drilled
                if node.kind == "set" and len(args) > 1:
                    beside = next(filter(None, map(set_part, args)), None)
                    below = drilled or beside_chosen(args)
                for part in args:
                    visit(part, place or beside, function, below)
            elif node.kind == "call":
                name = node.name.casefold()
                read = _TOTAL_LOSING_CALLS.get(name)
                if name == "drilldownlevel" and args and _only_member(args[0]):
                    # Only a hierarchy of several levels has members to drill on here.
                    if drilled and not (drilled == "inside DrilldownMember()" and len(owner_of(_only_member(args[0]))[1]) > 1):
                        visit(args[0], drilled, "")
                    continue
                # Excel's expanded field of a pivot, which names the field it drills on.
                expands_field = name == "drilldownmember" and len(args) > 2 and bool(args[2])
                if (
                    name in _TOTAL_KEEPING_CALLS or expands_field
                    or name in {"crossjoin", "filter", "topcount", "bottomcount"}
                    or name == "hierarchize" and len(args) < 2
                ):
                    for part in args if name == "crossjoin" else args[:1]:
                        visit(part, place, function, drilled)
                elif read is not None:
                    inside = f"inside {node.name}()"
                    below = drilled or (
                        inside if name in {"drilldownmember", "drillupmember", "drilluplevel"}
                        else beside_chosen(args[read])
                    )
                    for part in args[read]:
                        visit(part, place or inside, function or name, below)

    runs: list[list] = []
    for node in statement_axis_nodes(statement) or ():
        if node.start >= parsed.from_clause_span[0]:
            continue
        if runs and "op" in {node.kind, runs[-1][-1].kind}:
            runs[-1].append(node)
        else:
            runs.append([node])
    for run in runs:
        visit(run, None, "")


def _only_member(nodes: Any) -> Any:
    """The one reference of a set, in any number of braces, or None."""
    while len(nodes) == 1 and nodes[0].kind == "set":
        nodes = nodes[0].items
    return nodes[0] if len(nodes) == 1 and nodes[0].kind == "ref" else None


def has_all_member_axis_sets(statement: str) -> bool:
    """Whether an axis lists members of several levels of one hierarchy."""
    return bool(_all_member_axis_sets(statement))


def both_axes_are_lists(statement: str) -> bool:
    """Whether the rows and the columns are each a list of members of one hierarchy."""
    return len({axis for _start, _end, axis, *_ in _all_member_axis_sets(statement, every_list=True)}) == 2


# Set functions whose every argument is a set of the axis. Of any other one only
# the first is: the rest name conditions, measures and counts.
_SET_JOINING_CALLS = frozenset({"addcalculatedmembers", "crossjoin", "nonemptycrossjoin", "union"})


def hierarchy_on_two_axes(statement: str) -> str | None:
    """The ``[a].[b]`` name of a hierarchy that stands on two axes, or None.

    A hierarchy named only in a condition, a measure tuple or the second set of
    ``NonEmpty`` does not stand on the axis.
    """
    def heads(nodes: Any) -> dict[str, str]:
        found: dict[str, str] = {}
        for node in nodes:
            names = [segment.text for segment in node.segments if segment.kind == "name"] if node.kind == "ref" else []
            if names and names[0].casefold() != "measures":
                head = mdx_hierarchy_head(names[0], names[1] if len(names) > 1 else names[0])
                found.setdefault(head.casefold(), head)
            elif node.kind in ("set", "group", "call"):
                joined = node.kind != "call" or node.name.casefold() in _SET_JOINING_CALLS
                for part in node.args() if joined else node.args()[:1]:
                    found.update(heads(part))
        return found

    seen: set[str] = set()
    for axis in parse_mdx(statement).axes:
        standing = heads(parse_mdx_expression(axis.raw_expr).nodes)
        repeated = next((head for key, head in standing.items() if key in seen), None)
        if repeated:
            return repeated
        seen.update(standing)
    return None


def all_member_population_statement(statement: str) -> str:
    """The source population of a mixed set containing All is All itself.

    Keep the original statement for peer/member calculations; this form is
    only for the existing aggregate/denominator population translator.
    """
    from .member_uname import parse_member_uname

    for start, end, _axis, items, _sort in sorted(_all_member_axis_sets(statement), reverse=True):
        all_members = [text for kind, text in items
                       if kind == "member" and parse_member_uname(text)[2] == "all"]
        if all_members:
            statement = statement[:start] + _as_set(all_members) + statement[end:]
    return statement


async def answer_all_member_axis_sets(
    statement: str, execute: Callable[..., Awaitable[str]], *, every_list: bool = False,
) -> str:
    """The Execute response for axes that list an All member with lower members.

    Ask the existing named-member Execute path for each selected level and
    its ancestor keys, and ask All at its own grain. Assemble the returned
    axis fragments and unchanged cell bodies in the written order. No whole
    hierarchy expansion, SQL decision or business-value calculation is needed.
    """
    from itertools import product
    from .mdx_execute import (
        _AXIS_INDEX, _AXIS_POSITION_RE, _axis_grid, _select_axis_positions,
        _prune_non_empty_axes, _repeat_measure_positions, non_empty_axes_for_response,
    )
    from .mdx_filter_tree import (
        CELL_DATA_RE, MEMBER_RE, RETURN_RE, UNAME_RE, xml_unescape,
    )
    from .member_uname import (
        member_filter_matches, member_key_identity, member_uname_typed_key_mask,
        parse_member_uname, resolve_legacy_member_key_path,
    )

    def _key_path_identity(keys: list[Any]) -> tuple:
        return tuple(member_key_identity(key) for key in keys)

    def _resolved_member_identity(member: str) -> tuple:
        # These are canonical returned names, not statement-set spellings.
        # Metadata names may normalize; source keys and their full path may not.
        hierarchy, level, grammar, keys = parse_member_uname(member)
        return (hierarchy.casefold(), (level or "").casefold(), grammar,
                tuple(key.casefold() if grammar == "measure" and isinstance(key, str)
                      else member_key_identity(key) for key in keys))

    def position_identity(fragment: str) -> tuple:
        return tuple(_resolved_member_identity(xml_unescape(UNAME_RE.search(m).group(1)))
                     for m in MEMBER_RE.findall(fragment))

    sets = _all_member_axis_sets(statement, every_list=every_list)
    parsed = parse_mdx(statement)
    non_empty = non_empty_axes_for_response(parsed, has_measure_values=True)
    span = parsed.from_where_span
    from_where = statement[span[0]:span[1]].strip()
    # Bug-11735: the members are read in the statement's own context, so a
    # slicer naming one of its calculated members still resolves.
    with_start, with_end = parsed.with_clause_span
    with_clause = statement[with_start:with_end].strip() + " " if with_start >= 0 else ""
    wanted: dict[int, tuple[list[tuple | None], bool]] = {}
    axis_groups: dict[int, list[list[str]]] = {}
    resolved_names: dict[tuple, str] = {}
    resolved_captions: dict[tuple, str | None] = {}
    parent_names: dict[tuple, str | None] = {}
    # The axis position of every member the governed member path returned, for
    # a member the cell query then has no row for.
    member_positions: dict[tuple, str] = {}
    sibling_ordinals: dict[tuple, dict[tuple, int]] = {}
    for start, end, axis, items, hierarchize in sorted(sets, reverse=True):
        sparse_hierarchize = hierarchize and not any(
            text.rsplit(".", 1)[-1].casefold() == "members"
            for _kind, text in items
        )
        # Resolve each written level through the existing governed member
        # path. These identities also pin short member names unambiguously.
        groups: dict[str, list[str]] = {}
        for kind, text in items:
            _hierarchy, level, grammar, _keys = parse_member_uname(text)
            if kind == "level":
                groups[f"#{len(groups)}"] = [text]
            elif grammar != "all":
                group = level.casefold() if level else _hierarchy.casefold()
                groups.setdefault(group, []).append(text)
        evaluated: dict[str, list[str]] = {}
        for group_items in groups.values():
            resolution_set = _as_set(group_items)
            # For a sparse Hierarchize group, keep the existing level-member
            # ordering authority but constrain its population with the exact
            # named-member set on the other axis. This returns canonical full
            # paths in source order without enumerating unrelated siblings.
            has_level_expansion = any(
                text.rsplit(".", 1)[-1].casefold() == "members"
                for text in group_items
            )
            if hierarchize and not has_level_expansion:
                hierarchy, level, _grammar, _keys = parse_member_uname(group_items[0])
                level_ref = hierarchy + (f".[{level.replace(']', ']]')}]" if level else "") + ".Members"
                query = (
                    f"{with_clause}SELECT Hierarchize({level_ref}) ON 0, "
                    f"{resolution_set} ON 1 {from_where}"
                )
            else:
                if hierarchize:
                    resolution_set = f"Hierarchize({resolution_set})"
                query = f"{with_clause}SELECT {resolution_set} ON 0 {from_where}"
            resolved_body = await execute(query)
            resolved_members = _axis0_member_details(
                resolved_body, MEMBER_RE, UNAME_RE, xml_unescape,
            )
            for fragment in _axis_grid(resolved_body, "")[1].get(0, []):
                member_positions.setdefault(position_identity(fragment)[0], fragment)
            unames = [name for name, _caption, _parent in resolved_members]
            for member, caption, parent in resolved_members:
                identity = _resolved_member_identity(member)
                resolved_captions[identity] = caption
                parent_names[identity] = parent
                if hierarchize and not sparse_hierarchize:
                    hierarchy, _level, _grammar, keys = parse_member_uname(member)
                    for depth, key in enumerate(keys):
                        siblings = sibling_ordinals.setdefault(
                            (hierarchy.casefold(), _key_path_identity(keys[:depth])), {},
                        )
                        siblings.setdefault(member_key_identity(key), len(siblings))
            for text in group_items:
                evaluated[text] = unames
        listed = [m for unames in evaluated.values() for m in unames]
        resolved_names.update((_resolved_member_identity(m), m) for m in listed)
        identities: list[tuple | None] = []
        for kind, text in items:
            if kind == "level":
                identities.extend(_resolved_member_identity(m) for m in evaluated[text])
                continue
            _hierarchy, level, grammar, keys = parse_member_uname(text)
            identity = _resolved_member_identity(text)
            if grammar == "all":
                identities.append(identity)
                resolved_names[identity] = text
                continue
            # A complete key path never falls back to another parent's leaf.
            # A single legacy key/caption may omit ancestors, but its hierarchy
            # and any declared level still have to match unambiguously.
            exact_matches: dict[tuple, str] = {}
            deepest_key_matches: dict[tuple, str] = {}
            fallback_matches: dict[tuple, str] = {}
            # Bug-19634: a full path of plain keys names the source value they
            # spell, as when the member is asked alone.
            full_path = resolve_legacy_member_key_path(
                keys,
                row_paths=[
                    tuple(path) for name in evaluated.get(text, [])
                    for _h, path_level, _g, path in (parse_member_uname(name),)
                    if len(path) == len(keys)
                    and (not level or (path_level or "").casefold() == level.casefold())
                ],
                typed_key_mask=member_uname_typed_key_mask(text),
            ) if grammar == "key" and len(keys) > 1 else None
            for candidate in evaluated.get(text, []):
                _h, candidate_level, _g, candidate_keys = parse_member_uname(candidate)
                caption = resolved_captions.get(_resolved_member_identity(candidate))
                exact_match = grammar == "key" and member_filter_matches(
                    text, candidate_hier_bracket=_h,
                    candidate_level_name=candidate_level,
                    candidate_key_path=candidate_keys,
                    candidate_caption=caption,
                    resolved_filter_key_path=full_path,
                )
                if exact_match:
                    exact_matches.setdefault(_resolved_member_identity(candidate), candidate)
                    continue
                if grammar != "key":
                    if member_filter_matches(
                        text, candidate_hier_bracket=_h,
                        candidate_level_name=candidate_level,
                        candidate_key_path=candidate_keys,
                        candidate_caption=caption,
                    ):
                        fallback_matches.setdefault(_resolved_member_identity(candidate), candidate)
                    continue
                # A one-segment key reference is also the legacy caption form
                # used by clients that send a level with a display caption in
                # its key slot. Re-enter the existing caption matcher rather
                # than defining another caption comparison here. Full paths
                # remain exact and never fall back.
                caption_input = (
                    f"{_hierarchy}.[{keys[0].replace(']', ']]')}]"
                    if grammar == "key" and len(keys) == 1 and isinstance(keys[0], str) else None
                )
                caption_match = bool(caption_input) and member_filter_matches(
                    caption_input, candidate_hier_bracket=_h,
                    candidate_level_name=candidate_level,
                    candidate_key_path=candidate_keys, candidate_caption=caption,
                )
                legacy_deepest_match = (
                    grammar == "key" and len(keys) == 1 and bool(candidate_keys)
                    and member_key_identity(candidate_keys[-1]) == member_key_identity(keys[0])
                )
                metadata_matches = (
                    _h.casefold() == _hierarchy.casefold()
                    and (not level or (candidate_level or "").casefold() == level.casefold())
                )
                if metadata_matches and keys and candidate_keys:
                    if legacy_deepest_match:
                        deepest_key_matches.setdefault(_resolved_member_identity(candidate), candidate)
                    elif caption_match:
                        fallback_matches.setdefault(_resolved_member_identity(candidate), candidate)
            # Canonical identity, then stable deepest key, then legacy caption.
            # Keep duplicate deepest keys together so different ancestors remain
            # genuinely ambiguous instead of selecting an arbitrary member.
            matches = exact_matches or deepest_key_matches or fallback_matches
            if len(matches) > 1:
                # Bug-11734: the catalog, cube and hierarchy do not fix which
                # member is meant; the statement must name it, never a guess.
                raise ValueError(
                    f"The member {text} is ambiguous: it names "
                    + ", ".join(matches.values())
                    + ". Write the member's full path."
                )
            if not matches:
                raise ValueError(f"The explicitly requested member {text} could not be resolved.")
            identities.append(next(iter(matches)))
        wanted[axis] = (identities, hierarchize)
        by_level: dict[tuple, list[str]] = {}
        for identity in dict.fromkeys(identities):
            if identity is None:
                continue
            name = resolved_names[identity]
            _h, level, grammar, keys = parse_member_uname(name)
            by_level.setdefault((grammar == "all", (level or "").casefold(), len(keys)), []).append(name)
        axis_groups[axis] = list(by_level.values()) or [[]]
        if sparse_hierarchize:
            # Close only the selected members over their returned ancestors.
            # Each probe and final ordering batch stays within one level and
            # parent, so it cannot recursively dispatch another mixed-level set.
            closure = {identity for identity in identities if identity is not None}
            frontier = list(closure)
            while frontier:
                next_frontier = []
                for identity in frontier:
                    parent = parent_names.get(identity)
                    if not parent:
                        continue
                    parent_identity = _resolved_member_identity(parent)
                    if parent_identity[2] == "all" or parent_identity in closure:
                        continue
                    closure.add(parent_identity)
                    resolved_names[parent_identity] = parent
                    next_frontier.append(parent_identity)
                parent_batches: dict[tuple, list[str]] = {}
                for identity in next_frontier:
                    name = resolved_names[identity]
                    hierarchy, level, grammar, keys = parse_member_uname(name)
                    batch_key = (hierarchy.casefold(), (level or "").casefold(), grammar, len(keys))
                    parent_batches.setdefault(batch_key, []).append(name)
                for names in parent_batches.values():
                    names = list(dict.fromkeys(names))
                    details = _axis0_member_details(
                        await execute(f"{with_clause}SELECT {_as_set(names)} ON 0 {from_where}"),
                        MEMBER_RE, UNAME_RE, xml_unescape,
                    )
                    received = set()
                    for member, caption, parent in details:
                        member_identity = _resolved_member_identity(member)
                        received.add(member_identity)
                        resolved_captions[member_identity] = caption
                        parent_names[member_identity] = parent
                    expected = {_resolved_member_identity(name) for name in names}
                    if not expected.issubset(received):
                        raise ValueError(
                            "The governed member lookup could not resolve every selected ancestor."
                        )
                frontier = next_frontier

            sibling_groups: dict[tuple, list[str]] = {}
            for identity in closure:
                name = resolved_names[identity]
                hierarchy, level, grammar, _keys = parse_member_uname(name)
                if grammar == "all":
                    continue
                # One governed query enumerates each hierarchy level in this
                # statement context; rank only that level's own members.
                group_key = (hierarchy.casefold(), (level or "").casefold())
                sibling_groups.setdefault(group_key, []).append(name)
            ordered_groups = sorted(
                sibling_groups.items(),
                key=lambda item: (
                    max((len(parse_member_uname(n)[3]) for n in item[1]), default=0),
                    item[0],
                ),
            )
            for _group_key, names in ordered_groups:
                names = list(dict.fromkeys(names))
                if len(names) == 1:
                    ordered_members = names
                else:
                    hierarchy, level, _grammar, _keys = parse_member_uname(names[0])
                    level_ref = hierarchy + (f".[{level.replace(']', ']]')}]" if level else "") + ".Members"
                    ordered_query = (
                        f"{with_clause}SELECT Hierarchize({level_ref}) ON 0, "
                        f"{_as_set(names)} ON 1 {from_where}"
                    )
                    ordered_members = _axis0_unames(
                        await execute(ordered_query), MEMBER_RE, UNAME_RE, xml_unescape,
                    )
                for ordinal, member in enumerate(ordered_members):
                    hierarchy, _level, _grammar, keys = parse_member_uname(member)
                    if not keys:
                        continue
                    siblings = sibling_ordinals.setdefault(
                        (hierarchy.casefold(), _key_path_identity(keys[:-1])), {},
                    )
                    siblings[member_key_identity(keys[-1])] = ordinal

    # Existing Execute owns all filtering, aggregation and security. Joining
    # its already-valued grids is only protocol work, like selecting positions.
    frame = None
    axis_bodies: dict[int, str] = {}
    positions: dict[int, dict[tuple, str]] = {}
    cells_by_coordinate: dict[tuple, str] = {}

    # A grain split changes only how cells are read. Resolve the other axis in
    # the original cube/slicer context once, through the existing Execute set
    # evaluator, before any block can replace the current hierarchy coordinate.
    # Carry those ordered identities into every block; reranking under a block's
    # country filter would change both the selection and the cross-cells.
    fixed_axes = []
    axis_numbers = {"0": 0, "COLUMNS": 0, "1": 1, "ROWS": 1}
    expression_nodes = _axis_expression_nodes(statement, parsed)
    for axis in parsed.axes:
        number = axis_numbers.get(axis.axis_name.upper())
        expression = axis.raw_expr.strip()
        if number is None or number in axis_groups or _enumerated_tuples(expression) is not None:
            continue
        if parse_member_uname(expression)[2] == "measure":
            continue
        nodes = [node for node in expression_nodes
                 if node.start >= with_end and node.end <= span[0]
                 and statement[node.start:node.end].strip() == expression]
        if len(nodes) != 1:
            raise ValueError("The opposite axis could not be resolved in its original context.")
        answer = await execute(f"{with_clause}SELECT {{{expression}}} ON 0 {from_where}")
        returned = RETURN_RE.search(answer)
        cells = CELL_DATA_RE.search(returned.group(0)) if returned else None
        if cells is None:
            raise ValueError("The opposite axis returned an incomplete Execute response.")
        _bodies, selected, _cells, _width, _height = _axis_grid(returned.group(0), cells.group(0))
        members = []
        selected_tuples = []
        for fragment in selected.get(0, []):
            names = [xml_unescape(UNAME_RE.search(member).group(1))
                     for member in MEMBER_RE.findall(fragment)]
            if not names:
                raise ValueError("The opposite axis returned a position without member identity.")
            selected_tuples.append(tuple(names))
            members.append(names[0] if len(names) == 1 else "(" + ", ".join(names) + ")")
        # Freeze membership once. Displayed measure occurrences are restored
        # by the existing final repeat owner, not duplicated in source tuples.
        frozen = _as_set(list(dict.fromkeys(members)))
        unique = list(dict.fromkeys(selected_tuples))
        if unique and len(unique[0]) > 1 and all(len(row) == len(unique[0]) for row in unique):
            factors = [list(dict.fromkeys(row[index] for row in unique)) for index in range(len(unique[0]))]
            hierarchies = [{parse_member_uname(name)[0] for name in factor} for factor in factors]
            size = 1
            for factor in factors:
                size *= len(factor)
            if (all(len(hierarchy) == 1 for hierarchy in hierarchies)
                    and len(set.union(*hierarchies)) == len(factors) and len(unique) == size):
                # Retain the equivalent CrossJoin form. Measures are one axis
                # hierarchy, while a flattened literal is read as a slicer tuple
                # selection by the existing SQL translator.
                frozen = _as_set(factors[0])
                for factor in factors[1:]:
                    frozen = f"CrossJoin({frozen}, {_as_set(factor)})"
        fixed_axes.append((nodes[0].start, nodes[0].end, frozen))

    population_statement = statement
    for start, end, replacement in sorted(fixed_axes, reverse=True):
        population_statement = population_statement[:start] + replacement + population_statement[end:]
    axes_to_query = list(axis_groups)
    for choices in product(*(axis_groups[axis] for axis in axes_to_query)):
        chosen = dict(zip(axes_to_query, choices))
        rewritten = statement
        replacements = fixed_axes + [(start, end, _as_set(chosen[axis]))
                                     for start, end, axis, _items, _hierarchize in sets]
        for start, end, replacement in sorted(replacements, reverse=True):
            rewritten = rewritten[:start] + replacement + rewritten[end:]
        body = await execute(rewritten, calculation_context=population_statement)
        returned = RETURN_RE.search(body)
        if returned is None:
            raise ValueError("The listed members could not be answered.")
        body = returned.group(0)
        cell_data = CELL_DATA_RE.search(body)
        if cell_data is None:
            raise ValueError("The listed members returned an incomplete Execute response without cell data.")
        bodies, block_positions, block_cells, width, _height = _axis_grid(body, cell_data.group(0))
        if frame is None:
            frame = body
        block_keys: dict[int, list[tuple]] = {}
        for axis, fragments in block_positions.items():
            axis_bodies.setdefault(axis, bodies[axis])
            target = positions.setdefault(axis, {})
            block_keys[axis] = []
            for fragment in fragments:
                identity = position_identity(fragment)
                target.setdefault(identity, fragment)
                block_keys[axis].append(identity)
        for axis, names in chosen.items():
            actual = {identity[0] for identity in block_keys.get(axis, [])}
            for name in names:
                identity = _resolved_member_identity(name)
                if identity in actual or axis in non_empty:
                    continue
                # Bug-19629: the member exists and has no data, so it stands on
                # the axis with empty cells. A calculation of the statement can
                # still have a value there, which no returned row carries.
                if parsed.with_members or identity not in member_positions:
                    raise ValueError(
                        f"The member {name} has no data, and its calculated values cannot be "
                        "shown in a set of several levels. Use NON EMPTY on that axis, or ask "
                        "for one level at a time."
                    )
                positions.setdefault(axis, {}).setdefault((identity,), member_positions[identity])
        if any(not keys for keys in block_keys.values()):
            # No position on an axis: the block holds no cell of the answer.
            block_cells = {}
        for ordinal, cell in block_cells.items():
            if not width:
                raise ValueError("The listed members returned a cell without an axis position.")
            row, col = divmod(ordinal, width)
            try:
                coordinate = (block_keys.get(0, [()])[col], block_keys.get(1, [()])[row])
            except IndexError:
                raise ValueError("The listed members returned a cell outside the axis positions.") from None
            previous = cells_by_coordinate.setdefault(coordinate, cell)
            if previous != cell:
                raise ValueError("Conflicting cells returned for the same requested coordinate.")

    if frame is None:
        raise ValueError("The listed members could not be answered.")
    # Keep the response's existing wrappers/properties; only positions change.
    for axis, original in axis_bodies.items():
        spans = [m.span() for m in _AXIS_POSITION_RE.finditer(original)]
        fragments = "".join(positions[axis].values())
        if spans:
            replacement = original[:spans[0][0]] + fragments + original[spans[-1][1]:]
        else:
            replacement = original.replace("<Tuples/>", f"<Tuples>{fragments}</Tuples>")
            replacement = replacement.replace("<Tuples></Tuples>", f"<Tuples>{fragments}</Tuples>")
        frame = frame.replace(f'<Axis name="Axis{axis}">{original}</Axis>',
                              f'<Axis name="Axis{axis}">{replacement}</Axis>', 1)
    columns = list(positions.get(0, {(): ""}))
    rows = list(positions.get(1, {(): ""}))
    cells = "".join(
        f'<Cell CellOrdinal="{ri * len(columns) + ci}">{cells_by_coordinate[(col, row)]}</Cell>'
        for ri, row in enumerate(rows) for ci, col in enumerate(columns)
        if (col, row) in cells_by_coordinate
    )
    frame = CELL_DATA_RE.sub(lambda _m: f"<CellData>{cells}</CellData>", frame, count=1)
    order: dict[int, list[int]] = {}
    for axis, (identities, hierarchize) in wanted.items():
        actual = {identity[0]: i for i, identity in enumerate(positions.get(axis, {}))}
        # Every member without data was placed above, or is left out by NON EMPTY.
        ordered = [identity for identity in identities if identity in actual]
        if hierarchize:
            def natural_path(identity):
                hierarchy, _level, _grammar, keys = parse_member_uname(resolved_names[identity])
                path = []
                for depth, key in enumerate(keys):
                    siblings = sibling_ordinals.setdefault(
                        (hierarchy.casefold(), _key_path_identity(keys[:depth])), {},
                    )
                    key_identity = member_key_identity(key)
                    if key_identity not in siblings:
                        if siblings:
                            raise ValueError("The governed sibling order is incomplete for the selected members.")
                        # A lone selected member has no sibling comparison; its
                        # relative order is therefore unambiguous.
                        siblings[key_identity] = 0
                    path.append(siblings[key_identity])
                return tuple(path)

            ordered.sort(key=natural_path)
        order[axis] = [actual[identity] for identity in ordered]
    if any(not kept for kept in order.values()):
        order.update((axis, []) for axis in non_empty)  # no member there, so no cell here
    axes_xml, cells = _select_axis_positions(
        frame, CELL_DATA_RE.search(frame).group(0),
        order.get(0, list(range(len(columns)))), order.get(1, list(range(len(rows)))),
    )
    # The finished protocol members say whether a measure was requested,
    # including one in the slicer. Member/ordinal probes have no measure member
    # and intentionally empty cells, just as in the ordinary response owner.
    has_measure_values = any(
        (name := UNAME_RE.search(member.group(0))) is not None
        and parse_member_uname(xml_unescape(name.group(1)))[2] == "measure"
        for member in MEMBER_RE.finditer(frame)
    )
    non_empty_axes = non_empty_axes_for_response(parsed, has_measure_values=has_measure_values)
    if non_empty_axes:
        axes_xml, cells = _prune_non_empty_axes(axes_xml, cells, non_empty_axes)
    axis_expressions = {_AXIS_INDEX.get(axis.axis_name.replace(" ", "").upper()): axis.raw_expr
                        for axis in parsed.axes}
    axes_xml, cells = _repeat_measure_positions(
        axes_xml, cells, axis_expressions.get(0, ""), axis_expressions.get(1, ""),
    )
    cell_data = CELL_DATA_RE.search(axes_xml)
    answer = axes_xml[:cell_data.start()] + cells + axes_xml[cell_data.end():]
    returned = RETURN_RE.search(answer)
    if returned is None:
        raise ValueError("The listed members could not be answered.")
    return returned.group(0)


def _axis0_member_details(body: str, member_re, uname_re, unescape) -> list[tuple[str, str | None, str | None]]:
    """Canonical names, captions and parent names on Axis0, in order."""
    import re
    from .mdx_execute import _AXIS_XML_RE

    axis = next((m.group(2) for m in _AXIS_XML_RE.finditer(body) if m.group(1) == "0"), "")
    caption_re = re.compile(r"<Caption>(.*?)</Caption>", re.DOTALL)
    parent_re = re.compile(r"<PARENT_UNIQUE_NAME(?:\s+[^>]*)?>(.*?)</PARENT_UNIQUE_NAME>", re.DOTALL)
    members = []
    for fragment in member_re.findall(axis):
        uname = uname_re.search(fragment)
        if uname is None:
            continue
        caption = caption_re.search(fragment)
        parent = parent_re.search(fragment)
        members.append((
            unescape(uname.group(1)),
            unescape(caption.group(1)) if caption else None,
            unescape(parent.group(1)) if parent and parent.group(1).strip() else None,
        ))
    return members


def _axis0_members(body: str, member_re, uname_re, unescape) -> list[tuple[str, str | None]]:
    return [(name, caption) for name, caption, _parent
            in _axis0_member_details(body, member_re, uname_re, unescape)]


def _axis0_unames(body: str, member_re, uname_re, unescape) -> list[str]:
    """The member unique names on Axis0 of an Execute response, in order."""
    return [name for name, _caption in _axis0_members(body, member_re, uname_re, unescape)]
