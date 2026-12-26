"""The PivotTable filter that names the members left out.

With "Include new items in manual filter" Excel writes a filter as a level
without some members (Bug-19519)::

    Intersect(Except({[H].[Country].Members}, {[H].[Country].&[DE]}), [H].[Country].Members)

A lower level starts from its parents, which may leave out members as well::

    Intersect(Except({DrilldownLevel(Except({countries}, {DE}), [H].[Country])}, {Dubai}), cities)

Two filtered fields stand side by side, ``(<set>, <set>)``, and either of them
can be an ordinary list of members. All of them apply, so each is read alone.

The result is one condition per left-out member. The empty member is a member
like any other: it stays unless it is named.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from src.dax.member_uname import parse_member_uname
from src.dax.ts_mdx_parser import MdxNode, parse_mdx_expression

MemberCoordinates = list[tuple[str, Any]]


def _hierarchy(node: MdxNode) -> tuple[str, ...]:
    return tuple(segment.text.casefold() for segment in node.segments[:2])


def excluded_members(
    expression: str,
    level_dimension: Callable[[MdxNode], str | None],
    child_dimension: Callable[[tuple[str, ...], str], str | None],
    member_filters: Callable[[str], dict[str, list[Any]]],
) -> tuple[list[MemberCoordinates] | None, str]:
    """The field and key pairs of each member that *expression* leaves out.

    The second value is the rest of the text, which selects members in any
    other way; it is empty when nothing is left. The first is None when the
    text leaves no member out. ``level_dimension`` gives the field of a
    ``Members`` reference, ``child_dimension`` the field below one in a
    hierarchy, and ``member_filters`` the filter of one member.
    """
    if "except" not in expression.casefold():
        return None, expression
    parsed = parse_mdx_expression(expression)
    if parsed.has_error or len(parsed.nodes) != 1:
        return None, expression

    def only(node: MdxNode) -> MdxNode:
        while node.kind in {"group", "set"} and len(node.args()) == 1 and len(node.args()[0]) == 1:
            node = node.args()[0][0]
        return node

    def call_args(node: MdxNode, name: str) -> list[MdxNode] | None:
        if node.kind != "call" or node.name.casefold() != name:
            return None
        args = node.args()
        return [only(arg[0]) for arg in args] if len(args) == 2 and all(len(arg) == 1 for arg in args) else None

    def population(node: MdxNode) -> tuple[tuple[str, ...], str, list[MemberCoordinates]] | None:
        """The hierarchy and field of a set's lowest level, and what it leaves out."""
        node = only(node)
        if node.kind == "ref":
            field = level_dimension(node)
            return (_hierarchy(node), field, []) if field else None
        if (args := call_args(node, "drilldownlevel")) is not None:
            parents = population(args[0])
            level = level_dimension(args[1])
            if parents is None or level != parents[1]:
                return None
            child = child_dimension(parents[0], parents[1])
            return (parents[0], child, parents[2]) if child else None
        if (args := call_args(node, "except")) is None:
            return None
        rest = population(args[0])
        if rest is None:
            return None
        named = [arg for arg in args[1].args()] if args[1].kind == "set" else [(args[1],)]
        excluded = []
        for part in named:
            member = only(part[0]) if len(part) == 1 else None
            if member is None or member.kind != "ref":
                return None
            _hierarchy_name, _level, grammar, keys = parse_member_uname(member.text)
            filters = member_filters(member.text) if grammar in {"key", "caption"} else {}
            if (
                _hierarchy(member) != rest[0] or len(filters) != len(keys)
                or rest[1] not in filters or any(len(values) != 1 for values in filters.values())
            ):
                return None
            excluded.append([(field, values[0]) for field, values in filters.items()])
        return rest[0], rest[1], [*rest[2], *excluded]

    def left_out(node: MdxNode) -> list[MemberCoordinates] | None:
        args = call_args(node, "intersect")
        if args is None or args[1].kind != "ref":
            return None
        left, level = population(args[0]), population(args[1])
        if left is None or level is None or left[:2] != level[:2]:
            return None
        return left[2]

    root = only(parsed.nodes[0])
    parts = [only(arg[0]) for arg in root.args() if len(arg) == 1] if root.kind == "group" else [root]
    if root.kind == "group" and len(parts) != len(root.args()):
        return None, expression
    read = [(part, left_out(part)) for part in parts]
    if all(members is None for _part, members in read):
        return None, expression
    rest = ", ".join(part.text for part, members in read if members is None)
    return [member for _part, members in read for member in members or []], f"({rest})" if rest else ""
