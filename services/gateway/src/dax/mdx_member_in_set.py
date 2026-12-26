"""Is the current member in a set? (Bug-10937)

Excel greys a slicer tile that has no data. It learns which tiles those are
from one calculated measure in the statement that lists the tiles::

    MEMBER [Measures].[__XLRelated] AS
      Intersect(<hierarchy>.CurrentMember, <set>).Count

which is 1 for a member of ``<hierarchy>`` that is in ``<set>`` and 0 for one
that is not. The measure reads no data: its value follows from the member on
the row and the members of the set, which ``mdx_statement_sets`` has already
written out. Any statement with a measure of this form is answered here.

For a slicer on a hierarchy with several levels Excel also asks where each
tile sits in the hierarchy::

    MEMBER [Measures].[__XLPath] AS
      Generate(Ascendants(<hierarchy>.CurrentMember),
               <hierarchy>.CurrentMember.Unique_Name, "<separator>")

the unique names of the member and of each of its ancestors up to the All
member, joined by the separator. The ancestors are read from the parent each
member reports through the governed Execute path.

The statement is run through the governed Execute path with these measures
replaced by a placeholder, so the axes, the members and every other cell are
the answer every client gets; only these measures' cells are written here.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .mdx_filter_tree import (
    AXIS_RE, CELL_DATA_RE, MEMBER_RE, RETURN_RE, UNAME_RE, StatementExecutor,
    xml_unescape,
)
from .mdx_set_functions import _enumerated_tuples
from .mdx_statement_sets import MemberCanonicalizer, member_identity
from .member_uname import FlatMemberLevels, parse_member_uname
from .ts_mdx_parser import MdxNode, decode_mdx_string, parse_mdx, parse_mdx_calc_expression

_CELL_RE = re.compile(r'(?s)<Cell CellOrdinal="(\d+)">.*?</Cell>')


_PARENT_RE = re.compile(r"<PARENT_UNIQUE_NAME>(.*?)</PARENT_UNIQUE_NAME>", re.DOTALL)
_MAX_DEPTH = 32


@dataclass(frozen=True)
class MemberInSet:
    """A measure whose value follows from the member on the row."""

    measure: str                 # the calculated measure, as declared
    hierarchy: str               # ``<H>`` as the client wrote it
    members: tuple[str, ...]     # in-set test: written set members
    expression_span: tuple[int, int]
    separator: str | None = None  # ancestor path: the text between unique names


def _current_member_hierarchy(node: MdxNode) -> str | None:
    if node.kind != "ref" or len(node.segments) < 2:
        return None
    last = node.segments[-1]
    if last.kind != "ident" or last.text.casefold() != "currentmember":
        return None
    if any(segment.kind != "name" for segment in node.segments[:-1]):
        return None
    return node.text[:node.segments[-2].end - node.start].strip()


def _ancestor_path(tree: MdxNode) -> tuple[str, str] | None:
    """``(hierarchy, separator)`` of ``Generate(Ascendants(<H>.CurrentMember),
    <H>.CurrentMember.Unique_Name, "<separator>")``; None for anything else."""
    if tree.kind != "call" or tree.name.casefold() != "generate":
        return None
    args = tree.args()
    if len(args) != 3 or any(len(a) != 1 for a in args):
        return None
    ascendants, name, separator = args[0][0], args[1][0], args[2][0]
    if (
        ascendants.kind != "call" or ascendants.name.casefold() != "ascendants"
        or len(ascendants.args()) != 1 or len(ascendants.args()[0]) != 1
        or separator.kind != "string" or len(separator.text.strip()) < 2
        or name.kind != "ref" or len(name.segments) < 3
        or name.segments[-1].kind != "ident"
        or name.segments[-1].text.casefold() not in ("unique_name", "uniquename")
    ):
        return None
    hierarchy = _current_member_hierarchy(ascendants.args()[0][0])
    named = name.text[:name.segments[-2].end - name.start].strip()
    if hierarchy is None or named.casefold() != f"{hierarchy}.currentmember".casefold():
        return None
    quoted = separator.text.strip()
    return hierarchy, decode_mdx_string(quoted)


def match_member_in_set(statement: str) -> list[MemberInSet]:
    """The calculated measures that test the current member against a set."""
    if "currentmember" not in (statement or "").casefold():
        return []
    parsed = parse_mdx(statement)
    if parsed.has_error or parsed.is_drillthrough:
        return []
    found: list[MemberInSet] = []
    for member in parsed.with_members:
        if parse_member_uname(member.name.strip())[2] != "measure":
            continue
        tree = parse_mdx_calc_expression(member.expression)
        if tree is None or member.expression_span[0] < 0:
            continue
        path = _ancestor_path(tree)
        if path is not None:
            found.append(MemberInSet(
                measure=member.name.strip(), hierarchy=path[0], members=(),
                expression_span=member.expression_span, separator=path[1],
            ))
            continue
        if tree.kind == "access" and tree.name.casefold() == "count" and len(tree.items) == 1:
            call = tree.items[0]
        elif tree.kind == "call" and tree.name.casefold() == "count" and len(tree.args()) == 1:
            argument = tree.args()[0]
            call = argument[0] if len(argument) == 1 else None
        else:
            continue
        if call is None or call.kind != "call" or call.name.casefold() != "intersect":
            continue
        args = call.args()
        if len(args) != 2 or any(len(a) != 1 for a in args):
            continue
        for current, other in ((args[0][0], args[1][0]), (args[1][0], args[0][0])):
            hierarchy = _current_member_hierarchy(current)
            members = _enumerated_tuples(other.text) if other.kind == "set" else None
            if hierarchy is not None and members is not None:
                found.append(MemberInSet(
                    measure=member.name.strip(),
                    hierarchy=hierarchy,
                    members=tuple(members),
                    expression_span=member.expression_span,
                ))
                break
    return found


async def answer_member_in_set(
    tests: list[MemberInSet], statement: str, execute: StatementExecutor,
    *, flat_levels: FlatMemberLevels | None = None,
    member_paths: MemberCanonicalizer,
) -> str:
    """The Execute response with each member-in-set measure filled in.

    The statement is run with the test replaced by a placeholder, so the
    axes, the members and every other cell are the governed answer; the test
    measure's cell is then 1 where the row's member of ``<H>`` is in the set
    and 0 where it is not.
    """
    member_ids = {
        test.measure: {
            member_identity(name, flat_levels)
            for name in await member_paths.coordinates(test.members)
        }
        for test in tests if test.separator is None
    }
    frame_statement = statement
    for test in sorted(tests, key=lambda t: t.expression_span, reverse=True):
        start, end = test.expression_span
        frame_statement = frame_statement[:start] + "0" + frame_statement[end:]
    frame = await execute(frame_statement)

    axes = {match.group(1): match.group(2) for match in AXIS_RE.finditer(frame)}
    columns_axis = axes.get('<Axis name="Axis0">')
    rows_axis = axes.get('<Axis name="Axis1">')
    if columns_axis is None:
        raise ValueError("The member test could not be answered: the result has no axis.")
    columns = [
        xml_unescape(UNAME_RE.search(m).group(1)) for m in MEMBER_RE.findall(columns_axis)
    ]
    rows = [
        xml_unescape(UNAME_RE.search(m).group(1))
        for m in MEMBER_RE.findall(rows_axis or "")
    ]
    by_measure = {member_identity(t.measure): t for t in tests}
    tested = {
        index: by_measure[member_identity(uname)]
        for index, uname in enumerate(columns)
        if parse_member_uname(uname)[2] == "measure" and member_identity(uname) in by_measure
    }
    if len(tested) != len(tests) or len(columns) != len(set(columns)):
        raise ValueError(
            "A measure that tests the current member against a set is "
            "supported on the columns axis, with the tested hierarchy on rows."
        )
    for test in tests:
        hierarchy = member_paths.hierarchy_name(parse_member_uname(test.hierarchy + ".[All]")[0])
        if any(member_paths.hierarchy_name(parse_member_uname(row)[0]) != hierarchy for row in rows):
            raise ValueError(
                f"A measure that tests the current member of {test.hierarchy} "
                "against a set is supported with that hierarchy alone on rows."
            )
    cell_data = CELL_DATA_RE.search(frame)
    if not rows or cell_data is None:
        return _return_element(frame)
    parents: dict[str, str | None] = {}
    if any(test.separator is not None for test in tests):
        parents = await _parents_of(rows, statement, execute)
    if member_ids:
        row_ids = [
            member_identity(name, flat_levels)
            for name in await member_paths.coordinates(rows, verified=True)
        ]

    # Every other cell is kept as the governed answer gave it; the tested
    # measure's cells are written for every row.
    width = len(columns)
    cells = {
        int(match.group(1)): match.group(0)
        for match in _CELL_RE.finditer(cell_data.group(0))
        if int(match.group(1)) % width not in tested
    }
    for row, uname in enumerate(rows):
        for column, test in tested.items():
            if test.separator is None:
                value = 1 if row_ids[row] in member_ids[test.measure] else 0
                typed = f'<Value xsi:type="xsd:int">{value}</Value>'
            else:
                chain, current = [], uname
                while current is not None and len(chain) < _MAX_DEPTH:
                    chain.append(current)
                    current = parents.get(current)
                typed = (
                    '<Value xsi:type="xsd:string">'
                    f'{_xml_escape(test.separator.join(chain))}</Value>'
                )
            cells[row * width + column] = (
                f'<Cell CellOrdinal="{row * width + column}">{typed}</Cell>'
            )
    body = "<CellData>" + "".join(cells[o] for o in sorted(cells)) + "</CellData>"
    return _return_element(frame[:cell_data.start()] + body + frame[cell_data.end():])


def _xml_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def _parents_of(
    members: list[str], statement: str, execute: StatementExecutor,
) -> dict[str, str | None]:
    """The parent of each member and of each ancestor, up to the All member.

    Read level by level from the parent a member reports when it is asked for
    with ``DIMENSION PROPERTIES PARENT_UNIQUE_NAME``; nothing is derived from
    the member's name.
    """
    parsed = parse_mdx(statement)
    start, end = parsed.from_where_span
    if start < 0 or end < start:
        raise ValueError("The statement has no FROM clause to read ancestors against.")
    from_clause = statement[start:end].strip()
    parents: dict[str, str | None] = {}
    pending = list(dict.fromkeys(members))
    for _ in range(_MAX_DEPTH):
        if not pending:
            return parents
        listing = await execute(
            "SELECT {" + ", ".join(pending) + "} "
            f"DIMENSION PROPERTIES PARENT_UNIQUE_NAME ON 0 {from_clause}"
        )
        axis = next(iter(AXIS_RE.finditer(listing)), None)
        for fragment in MEMBER_RE.findall(axis.group(2)) if axis else []:
            parent = _PARENT_RE.search(fragment)
            parents[xml_unescape(UNAME_RE.search(fragment).group(1))] = (
                xml_unescape(parent.group(1)) if parent else None
            )
        for member in pending:
            parents.setdefault(member, None)
        pending = list(dict.fromkeys(
            parent for parent in parents.values()
            if parent is not None and parent not in parents
        ))
    raise ValueError("The hierarchy is too deep to read a member's ancestors.")


def _return_element(body: str) -> str:
    returned = RETURN_RE.search(body)
    if returned is None:
        raise ValueError("The member test could not be answered.")
    return returned.group(0)
