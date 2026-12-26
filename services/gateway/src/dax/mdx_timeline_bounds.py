"""The first and last date of a field, as Excel's Timeline asks for them (Bug-10924).

Before it draws a Timeline, Excel asks for the earliest and the latest date of
the field::

    WITH MEMBER [Measures].[__XLTimeValue] AS <H>.CurrentMember.MemberValue
         SET __XLNonEmptyMembers AS
           NonEmpty(<H>.Levels(1).Members, [Measures].[__XLTimeValue])
    SELECT {[Measures].[__XLTimeValue]} ON 0,
           Union(BottomCount({__XLNonEmptyMembers}, 1, [Measures].[__XLTimeValue]),
                 TopCount({__XLNonEmptyMembers}, 1, [Measures].[__XLTimeValue])) ON 1
    FROM [<cube>] CELL PROPERTIES VALUE

The measure is the member's own value, so this is a question about members:
which member of the field has the smallest date and which the largest, and
what those dates are. No measure of the model is involved.

Only those two members are read (Bug-10941). The field's member request is
asked for its smallest and largest value in place of the whole list --
:func:`member_bounds_sql`, run through the governed Execute path like any
client request -- and the two members are then requested by key. A timestamp
field can hold hundreds of thousands of members; listing them all to keep two
took Excel half a minute.
"""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlglot import exp, parse_one
from sqlglot.errors import ParseError, TokenError

from .mdx_filter_tree import (
    AXIS_RE, CELL_DATA_RE, MEMBER_RE, RETURN_RE, StatementExecutor, call_arguments, current_member_hierarchy, single_node,
)
from .member_uname import member_key_reference
from .ts_mdx_parser import parse_mdx, parse_mdx_calc_expression, parse_mdx_expression

_DATE_VALUE_RE = re.compile(
    r'<MEMBER_VALUE xsi:type="xsd:dateTime">(.*?)</MEMBER_VALUE>', re.DOTALL,
)


FIRST_MEMBER_COLUMN = "first_member"
LAST_MEMBER_COLUMN = "last_member"

# ``member_bounds(member_statement)`` -> the smallest and the largest member
# value of the one field the statement lists, (None, None) when it has none.
MemberBounds = Callable[[str], Awaitable[tuple[Any, Any]]]


@dataclass
class MemberBoundsAnswer:
    """Where an Execute run for its member bounds leaves them."""

    first: Any = None
    last: Any = None
    answered: bool = False


def _member_request(member_sql: str) -> tuple[exp.Select, exp.Column] | None:
    """The query and field of a one-field member request, else None.

    A member request is the SQL this gateway writes for a field's member list:
    ``SELECT <field> FROM <model> [WHERE ...] GROUP BY <field> [ORDER BY ...]``.
    Raises ParseError or TokenError when the text is not SQL.
    """
    query = parse_one(member_sql, read="postgres")
    field = query.expressions[0] if isinstance(query, exp.Select) and len(query.expressions) == 1 else None
    grouped = query.args.get("group") if field is not None else None
    if (
        not isinstance(field, exp.Column)
        or grouped is None
        or [g.sql() for g in grouped.expressions] != [field.sql()]
        or any(query.args.get(part) for part in ("having", "limit", "offset", "distinct", "joins", "with_"))
        or not isinstance(getattr(query.args.get("from_"), "this", None), exp.Table)
    ):
        return None
    return query, field


def _one_field_member_request(member_sql: str) -> tuple[exp.Select, exp.Column]:
    """:func:`_member_request`, refusing (ValueError) anything else."""
    try:
        request = _member_request(member_sql)
    except (ParseError, TokenError) as exc:
        raise ValueError("The member request could not be read.") from exc
    if request is None:
        raise ValueError(
            "The first and last member can be read for one field of the model only."
        )
    return request


def member_request_field(member_sql: str) -> str:
    """The field name a one-field member request lists (ValueError otherwise)."""
    return _one_field_member_request(member_sql)[1].name


def member_bounds_sql(member_sql: str) -> str:
    """The first and last value of a one-field member request, as one row.

    The same model, field and filters as *member_sql* are asked for ``MIN``
    and ``MAX`` of the field instead of every distinct value; the query router
    binds, secures and routes it like any other request. Anything that is not
    such a member request is refused (ValueError), never approximated.
    """
    query, field = _one_field_member_request(member_sql)
    query.set("expressions", [
        exp.alias_(exp.Min(this=field.copy()), FIRST_MEMBER_COLUMN, quoted=True),
        exp.alias_(exp.Max(this=field.copy()), LAST_MEMBER_COLUMN, quoted=True),
    ])
    query.set("group", None)
    query.set("order", None)
    return query.sql(dialect="postgres")


@dataclass(frozen=True)
class TimelineBoundsRequest:
    hierarchy: str                  # ``<H>`` as the client wrote it
    value_span: tuple[int, int]     # the member-value expression in the statement
    bounds_axis_span: tuple[int, int]


def _is_measure(nodes, name: str) -> bool:
    node = single_node(nodes)
    return node is not None and node.kind == "ref" and node.text.casefold() == name.casefold()


def match_timeline_bounds_statement(statement: str) -> TimelineBoundsRequest | None:
    """Recognise Excel's Timeline bounds statement; None for anything else."""
    lowered = statement.casefold()
    if "membervalue" not in lowered or "bottomcount" not in lowered:
        return None
    parsed = parse_mdx(statement)
    if (
        parsed.has_error or parsed.is_drillthrough or len(parsed.axes) != 2
        or len(parsed.with_members) != 1 or len(parsed.with_sets) != 1
        or parsed.where_text.strip()
    ):
        return None
    member, named_set = parsed.with_members[0], parsed.with_sets[0]
    value = parse_mdx_calc_expression(member.expression)
    hierarchy = (
        current_member_hierarchy(value, "membervalue") if value is not None else None
    )
    if hierarchy is None or member.expression_span[0] < 0:
        return None

    # SET s AS NonEmpty(<H>.Levels(1).Members, <measure>)
    non_empty = call_arguments(
        single_node(parse_mdx_expression(named_set.expression).nodes), "nonempty",
    )
    if (
        non_empty is None or len(non_empty) != 2
        or not _is_measure(non_empty[1], member.name)
        or "".join(n.text for n in non_empty[0]).replace(" ", "").casefold()
        != f"{hierarchy}.levels(1).members".replace(" ", "").casefold()
    ):
        return None

    # Union(BottomCount({s}, 1, <measure>), TopCount({s}, 1, <measure>))
    bounds_axis = None
    for axis in parsed.axes:
        union = call_arguments(
            single_node(parse_mdx_expression(axis.raw_expr).nodes), "union",
        )
        if union is None:
            continue
        if len(union) != 2:
            return None
        for part, function in zip(union, ("bottomcount", "topcount")):
            args = call_arguments(single_node(part), function)
            source = single_node(args[0]) if args and len(args) == 3 else None
            inner = single_node(source.items) if source and source.kind == "set" else None
            if (
                inner is None or inner.text.casefold() != named_set.name.casefold()
                or "".join(n.text for n in args[1]).strip() != "1"
                or not _is_measure(args[2], member.name)
            ):
                return None
        bounds_axis = axis
    if bounds_axis is None:
        return None
    start = statement.find(bounds_axis.raw_expr, parsed.select_statement_span[0])
    if start < 0 or statement.count(bounds_axis.raw_expr) != 1:
        return None
    return TimelineBoundsRequest(
        hierarchy=hierarchy,
        value_span=member.expression_span,
        bounds_axis_span=(start, start + len(bounds_axis.raw_expr)),
    )


async def answer_timeline_bounds(
    request: TimelineBoundsRequest,
    statement: str,
    from_clause: str,
    execute: StatementExecutor,
    member_bounds: MemberBounds,
) -> str:
    """The ``<return>`` element answering a Timeline bounds statement."""
    first_key, last_key = await member_bounds(
        f"SELECT {{{request.hierarchy}.[All].Children}} ON 0 {from_clause}"
    )
    if first_key is None or last_key is None:
        raise ValueError(
            f"{request.hierarchy} has no members with a date value, so it has "
            "no first and last date."
        )
    keys = [first_key] if first_key == last_key else [first_key, last_key]

    # The same statement over those members, with a placeholder value: the
    # frame of the answer (cube, axes, the two members).
    replacements = sorted(
        [
            (*request.value_span, "0"),
            (
                *request.bounds_axis_span,
                "{" + ", ".join(member_key_reference(request.hierarchy, [k]) for k in keys) + "}",
            ),
        ],
        reverse=True,
    )
    frame_statement = statement
    for start, end, text in replacements:
        frame_statement = frame_statement[:start] + text + frame_statement[end:]
    frame = await execute(frame_statement)
    returned = RETURN_RE.search(frame)
    members_axis = next(
        (m for m in AXIS_RE.finditer(frame) if 'Hierarchy="[Measures]"' not in m.group(2)),
        None,
    )
    # The two members as the frame placed them, each with its date; earliest
    # first. A member whose value is not a date is not a Timeline bound.
    dated = sorted(
        (value.group(1), fragment)
        for fragment in (MEMBER_RE.findall(members_axis.group(2)) if members_axis else [])
        if (value := _DATE_VALUE_RE.search(fragment))
    )
    if returned is None or not members_axis or len(dated) != len(keys):
        raise ValueError(
            f"{request.hierarchy} has no members with a date value, so it has "
            "no first and last date."
        )
    tupled = "<Tuple>" in members_axis.group(2)
    ordered = "".join(
        f"<Tuple>{fragment}</Tuple>" if tupled else fragment
        for _value, fragment in dated
    )
    first_at = members_axis.group(2).find("<Tuple>" if tupled else "<Member")
    last_at = members_axis.group(2).rfind("</Tuple>" if tupled else "</Member>") + len(
        "</Tuple>" if tupled else "</Member>"
    )
    axis_body = members_axis.group(2)[:first_at] + ordered + members_axis.group(2)[last_at:]
    answer = returned.group(0)
    start = members_axis.start(2) - returned.start()
    end = members_axis.end(2) - returned.start()
    answer = answer[:start] + axis_body + answer[end:]
    cells = "".join(
        f'<Cell CellOrdinal="{ordinal}">'
        f'<Value xsi:type="xsd:dateTime">{value}</Value></Cell>'
        for ordinal, (value, _fragment) in enumerate(dated)
    )
    return CELL_DATA_RE.sub(
        lambda _m: f"<CellData>{cells}</CellData>", answer, count=1,
    )
