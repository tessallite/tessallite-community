"""Excel's filter tree under an existing selection (Bug-10925).

When a report filter (or a row/column label filter) already has members
ticked, Excel reopens the list with one statement that asks where the ticked
members sit in the hierarchy::

    WITH MEMBER [Measures].cChildren AS
           'AddCalculatedMembers(<H>.currentmember.children).count'
         SET FilteredMembers AS '{<ticked member>, ...}'
    SELECT {[Measures].cChildren} ON ROWS,
           Hierarchize(Generate(FilteredMembers, Ascendants(<H>.currentmember)))
           DIMENSION PROPERTIES PARENT_UNIQUE_NAME, MEMBER_TYPE ON COLUMNS
    FROM [<cube>]

The answer is member metadata: every ticked member with its ancestors up to
the All member, parents before children, each once; the cell under a member is
the number of children it has. Excel draws the tree from it and then lists the
other members of each open node with the ordinary ``<member>.Children``
statements.

Nothing here reads the source or decides what a persona may see. The members
and their order come from statements this gateway already answers, run through
the same governed Execute path a client would use (``<member>.Children``, and
the same statement asked for the All member alone). This module only walks the
tree those answers describe and puts the pieces together.

Also here: ``<H>.CurrentMember.Children`` written directly on an axis. With
nothing iterating over the hierarchy, the current member is the hierarchy's
default member, which is its All member.
"""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .member_uname import (
    LegacyMemberIndex,
    level_name_from_uname,
    member_key_identity,
    member_key_prefix_matches,
    member_uname_typed_key_mask,
    parse_member_uname,
)
from .ts_mdx_parser import (
    MdxNode,
    parse_mdx,
    parse_mdx_expression,
    statement_axis_nodes,
)

# ``execute(statement)`` -> the SOAP body of the governed Execute response.
# Raises ValueError when the statement is refused.
StatementExecutor = Callable[[str], Awaitable[str]]

AXIS_RE = re.compile(r'(<Axis name="Axis[01]">)(.*?)(</Axis>)', re.DOTALL)
MEMBER_RE = re.compile(r"<Member\b[^>]*>.*?</Member>", re.DOTALL)
UNAME_RE = re.compile(r"<UName>(.*?)</UName>", re.DOTALL)
_LEVEL_NAME_RE = re.compile(r"<LName>(.*?)</LName>", re.DOTALL)
_CAPTION_RE = re.compile(r"<Caption>(.*?)</Caption>", re.DOTALL)
CELL_DATA_RE = re.compile(r"<CellData>.*?</CellData>|<CellData\s*/>", re.DOTALL)
FIRST_CELL_RE = re.compile(r'<Cell CellOrdinal="0">(.*?)</Cell>', re.DOTALL)
RETURN_RE = re.compile(r"<return>.*</return>", re.DOTALL)


def xml_unescape(text: str) -> str:
    return (
        text.replace("&lt;", "<").replace("&gt;", ">")
        .replace("&quot;", '"').replace("&apos;", "'").replace("&amp;", "&")
    )


def current_member_hierarchy(node: MdxNode, *tail: str) -> str | None:
    """Text of ``<H>`` when *node* is ``<H>.CurrentMember`` followed by *tail*."""
    segments = node.segments
    wanted = ("currentmember", *tail)
    head = len(segments) - len(wanted)
    if (
        node.kind != "ref" or head < 1
        or any(segment.kind != "name" for segment in segments[:head])
        or any(
            segment.kind != "ident" or segment.text.casefold() != name
            for segment, name in zip(segments[head:], wanted)
        )
    ):
        return None
    return node.text[: segments[head - 1].end - node.start]


def single_node(nodes) -> MdxNode | None:
    return nodes[0] if len(nodes) == 1 else None


def call_arguments(node: MdxNode | None, name: str) -> list[tuple[MdxNode, ...]] | None:
    if node is None or node.kind != "call" or node.name.casefold() != name:
        return None
    return node.args()


@dataclass(frozen=True)
class FilterTreeRequest:
    """One parsed filter-tree statement."""

    hierarchy: str                 # ``<H>`` as the client wrote it
    selected: tuple[str, ...]      # the ticked members, as written
    count_span: tuple[int, int]    # the children-count expression in the statement
    tree_axis_span: tuple[int, int]
    dimension_properties: tuple[str, ...]


def _children_count_hierarchy(expression: str) -> str | None:
    """``<H>`` of ``AddCalculatedMembers(<H>.CurrentMember.Children).Count``
    (with or without AddCalculatedMembers)."""
    parsed = parse_mdx_expression(expression)
    node = None if parsed.has_error else single_node(parsed.nodes)
    if node is None:
        return None
    if node.kind == "ref":
        return current_member_hierarchy(node, "children", "count")
    if node.kind != "access" or node.name.casefold() != "count" or len(node.items) != 1:
        return None
    args = call_arguments(node.items[0], "addcalculatedmembers")
    inner = single_node(args[0]) if args and len(args) == 1 else None
    return current_member_hierarchy(inner, "children") if inner is not None else None


def match_filter_tree_statement(statement: str) -> FilterTreeRequest | None:
    """Recognise Excel's filter-tree statement; None for anything else."""
    lowered = statement.casefold()
    if "ascendants" not in lowered or "currentmember" not in lowered:
        return None
    parsed = parse_mdx(statement)
    if (
        parsed.has_error or parsed.is_drillthrough or len(parsed.axes) != 2
        or len(parsed.with_members) != 1
    ):
        return None
    member = parsed.with_members[0]
    counted = _children_count_hierarchy(member.expression)
    if counted is None or member.expression_span[0] < 0:
        return None

    tree_axis = None
    for axis in parsed.axes:
        expression = parse_mdx_expression(axis.raw_expr)
        if expression.has_error:
            return None
        outer = call_arguments(single_node(expression.nodes), "hierarchize")
        generate = call_arguments(single_node(outer[0]), "generate") if outer and len(outer) == 1 else None
        if generate is None or len(generate) != 2:
            continue
        ascendants = call_arguments(single_node(generate[1]), "ascendants")
        current = single_node(ascendants[0]) if ascendants and len(ascendants) == 1 else None
        hierarchy = current_member_hierarchy(current) if current is not None else None
        source = single_node(generate[0])
        if hierarchy is None or source is None:
            return None
        tree_axis = (axis, hierarchy, source)
    if tree_axis is None:
        return None
    axis, hierarchy, source = tree_axis
    if hierarchy.casefold() != counted.casefold():
        return None

    # The iterated set: written in place, or a WITH SET of the statement.
    set_text = source.text
    if source.kind in ("name", "ref"):
        named = [s for s in parsed.with_sets if s.name.casefold() == source.text.casefold()]
        if len(named) != 1:
            return None
        set_text = named[0].expression
    set_node = single_node(parse_mdx_expression(set_text).nodes)
    if set_node is None or set_node.kind != "set":
        return None
    selected: list[str] = []
    for part in set_node.args():
        ref = single_node(part)
        if ref is None and not part:
            continue
        if (
            ref is None or ref.kind != "ref"
            or any(segment.kind not in ("name", "key") for segment in ref.segments)
        ):
            return None
        selected.append(ref.text)

    start = statement.find(axis.raw_expr, parsed.select_statement_span[0])
    if start < 0 or statement.count(axis.raw_expr) != 1:
        return None
    return FilterTreeRequest(
        hierarchy=hierarchy,
        selected=tuple(selected),
        count_span=member.expression_span,
        tree_axis_span=(start, start + len(axis.raw_expr)),
        dimension_properties=tuple(axis.dim_properties),
    )


async def answer_filter_tree(
    request: FilterTreeRequest,
    statement: str,
    from_clause: str,
    execute: StatementExecutor,
) -> str:
    """The ``<return>`` element answering a filter-tree statement.

    Raises ValueError (a client fault) when a statement it depends on is
    refused or the answer cannot be assembled.
    """
    selections: list[tuple[str, str | None, list[Any], str, tuple[bool, ...]]] = []
    for written in request.selected:
        hierarchy, level, grammar, path = parse_member_uname(written)
        if (hierarchy.casefold() != request.hierarchy.casefold()
                or grammar not in {"all", "key", "caption"}):
            raise ValueError(f"The filter member {written} could not be read.")
        if path:
            selections.append((written, level, path, grammar, member_uname_typed_key_mask(written)))

    # The same statement for the All member alone: the frame of the answer
    # (cube, axes, the measure position, the All member, the cell layout).
    all_level = f"{{{request.hierarchy}.[(All)].Members}}"
    replacements = sorted(
        [(*request.count_span, "0"), (*request.tree_axis_span, all_level)],
        reverse=True,
    )
    frame_statement = statement
    for start, end, text in replacements:
        frame_statement = frame_statement[:start] + text + frame_statement[end:]
    frame = await execute(frame_statement)

    tree_axis = next(
        (m for m in AXIS_RE.finditer(frame) if 'Hierarchy="[Measures]"' not in m.group(2)),
        None,
    )
    all_members = MEMBER_RE.findall(tree_axis.group(2)) if tree_axis else []
    first_cell = FIRST_CELL_RE.search(frame)
    returned = RETURN_RE.search(frame)
    if len(all_members) != 1 or first_cell is None or returned is None:
        raise ValueError("The filter tree could not be read for this hierarchy.")
    all_uname = xml_unescape(UNAME_RE.search(all_members[0]).group(1))

    properties = (
        "DIMENSION PROPERTIES " + ", ".join(request.dimension_properties)
        if request.dimension_properties else ""
    )

    async def children(uname: str) -> list[tuple[str, str]]:
        body = await execute(
            f"SELECT {{AddCalculatedMembers({uname}.Children)}} {properties} "
            f"ON 0 {from_clause}"
        )
        axis = next(iter(AXIS_RE.finditer(body)), None)
        return [
            (xml_unescape(UNAME_RE.search(fragment).group(1)), fragment)
            for fragment in (MEMBER_RE.findall(axis.group(2)) if axis else [])
        ]

    # Parents before children, each member once (Hierarchize).
    positions: list[tuple[str, int]] = []
    tree_hierarchy = parse_member_uname(all_uname)[0]
    pending = [(all_uname, all_members[0], [], selections)]
    while pending:
        uname, fragment, path, selected = pending.pop()
        below = await children(uname)
        positions.append((fragment, len(below)))
        if not selected:
            continue
        by_key = {}
        legacy = LegacyMemberIndex()
        child_paths = {}
        for child_uname, child_xml in below:
            hierarchy, level, grammar, keys = parse_member_uname(child_uname)
            if (hierarchy != tree_hierarchy or grammar not in {"key", "caption"}
                    or len(keys) != len(path) + 1 or not member_key_prefix_matches(keys, path)):
                continue
            if level is None and (level_match := _LEVEL_NAME_RE.search(child_xml)):
                level = level_name_from_uname(xml_unescape(level_match.group(1)), hierarchy)
            key = keys[-1]
            child = (child_uname, level.casefold() if level is not None else None)
            by_key.setdefault(member_key_identity(key), []).append(child)
            child_paths[child_uname] = keys
            caption = _CAPTION_RE.search(child_xml)
            # A child published in name form is a flat text member: that
            # name is its own, ahead of another child's equal caption.
            legacy.add(child, key, xml_unescape(caption.group(1)) if caption else None,
                       flat=grammar == "caption")

        selected_children: dict[str, list] = {}
        depth = len(path)
        for selection in selected:
            written, level, keys, grammar, typed_keys = selection
            key = keys[depth]
            if typed_keys and typed_keys[depth]:
                matches = by_key.get(member_key_identity(key), [])
            else:
                matches = legacy.name_matches(key) if grammar == "caption" else legacy.matches(key)
            terminal = len(keys) == depth + 1
            if terminal and level is not None:
                wanted_level = level.casefold()
                matches = [(name, child_level) for name, child_level in matches
                           if child_level == wanted_level]
            if len(matches) > 1:
                raise ValueError(
                    f"The filter member {written} is ambiguous. Use its typed unique name."
                )
            if not matches:
                raise ValueError(f"The filter member {written} could not be resolved.")
            next_selections = selected_children.setdefault(matches[0][0], [])
            if not terminal:
                next_selections.append(selection)
        pending.extend((name, child_xml, child_paths[name], selected_children[name])
                       for name, child_xml in reversed(below) if name in selected_children)

    tupled = "<Tuple>" in tree_axis.group(2)
    members_xml = "".join(
        f"<Tuple>{fragment}</Tuple>" if tupled else fragment
        for fragment, _count in positions
    )
    wrapper = tree_axis.group(2).replace(
        f"<Tuple>{all_members[0]}</Tuple>" if tupled else all_members[0],
        "\x00",
    )
    if wrapper.count("\x00") != 1:
        raise ValueError("The filter tree could not be read for this hierarchy.")
    cells = "".join(
        f'<Cell CellOrdinal="{ordinal}">'
        + re.sub(r">0<", f">{count}<", first_cell.group(1))
        + "</Cell>"
        for ordinal, (_fragment, count) in enumerate(positions)
    )
    answer = returned.group(0)
    offset = returned.start()
    start, end = tree_axis.start(2) - offset, tree_axis.end(2) - offset
    answer = answer[:start] + wrapper.replace("\x00", members_xml) + answer[end:]
    return CELL_DATA_RE.sub(lambda _m: f"<CellData>{cells}</CellData>", answer, count=1)


_PASS_THROUGH_CALLS = frozenset({"addcalculatedmembers", "hierarchize", "distinct"})


def default_current_member_children(statement: str) -> str:
    """Rewrite ``<H>.CurrentMember.Children`` on an axis to ``<H>.[All].Children``.

    Only where nothing gives the hierarchy a current member: not inside a
    function that iterates a set (Generate, Filter, ...), and not when the
    statement has a slicer or a calculated member (whose context this function
    does not judge). Anything else is returned unchanged.
    """
    if "currentmember" not in statement.casefold():
        return statement
    parsed = parse_mdx(statement)
    if parsed.has_error or parsed.where_text.strip() or parsed.with_members:
        return statement
    nodes = statement_axis_nodes(statement)
    if nodes is None:
        return statement
    from_start = parsed.from_clause_span[0]
    spans: list[tuple[int, int]] = []

    def visit(node: MdxNode) -> None:
        if node.kind == "ref":
            if current_member_hierarchy(node, "children") and node.end <= from_start:
                current = node.segments[-2]
                spans.append((current.start, current.end))
            return
        if node.kind == "call" and node.name.casefold() not in _PASS_THROUGH_CALLS:
            return
        for item in node.items:
            visit(item)

    for node in nodes:
        visit(node)
    for start, end in sorted(spans, reverse=True):
        statement = statement[:start] + "[All]" + statement[end:]
    return statement
