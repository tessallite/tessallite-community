"""Which drill functions and sets the axis reads completely.

``DrilldownMember(<set>, <members>[, <field>])`` returns the first set and the
children of the named members, or their detail by the field. The rollup planner
(``subtotal_engine``) reads the forms that Excel sends; every other form lost
totals or rows, so it is refused here before a query runs. So is a
``DrilldownLevel`` of chosen members, and every function that closes members.
"""
from __future__ import annotations

from typing import Any

from .member_uname import parse_member_uname
from .ts_mdx_parser import decode_mdx_string, parse_mdx, parse_mdx_expression, statement_axis_nodes


def _is_total(ref: Any) -> bool:
    return parse_member_uname(ref.text)[2] == "all"


def _drill_targets(argument: Any) -> list | None:
    """The members in ``{<members>}`` or ``{-{<members>}}``, or None for any other set."""
    items = argument[0].items if len(argument) == 1 and argument[0].kind == "set" else ()
    if items and items[0].kind == "op":
        signs, items = items[::2], items[1::2]
        if len(signs) != len(items) or any(sign.text.strip() != "-" for sign in signs) or any(
            item.kind != "set" for item in items
        ):
            return None
    nodes = [node for item in items for node in item.walk()]
    if any(node.kind not in {"set", "group", "comma", "ref"} for node in nodes):
        return None
    refs = [node for node in nodes if node.kind == "ref"]
    # The total beside a member in one tuple chooses nothing.
    beside = {
        ref for group in nodes if group.kind == "group"
        for ref in group.items if ref.kind == "ref" and _is_total(ref)
        and any(other.kind == "ref" and not _is_total(other) for other in group.items)
    }
    refs = [ref for ref in refs if ref not in beside]
    if any(ref.segments[-1].kind == "ident" or parse_member_uname(ref.text)[2] not in {"key", "caption"} for ref in refs):
        return None
    return refs or None


def _whole_level(argument: Any) -> list | None:
    """``<level>.Members`` as the whole second set: Excel's form for "all are open"."""
    nodes = list(argument)
    while len(nodes) == 1 and nodes[0].kind == "set":
        nodes = list(nodes[0].items)
    if len(nodes) != 1 or nodes[0].kind != "ref" or len(nodes[0].segments) != 4:
        return None
    # A field's only level has the field's name; a level of a hierarchy does not.
    field, level, members = (segment.text.strip().casefold() for segment in nodes[0].segments[1:])
    if nodes[0].segments[3].kind != "ident" or members != "members" or level != field:
        return None
    return nodes


# Functions that the axis would read as their first set, unchanged.
_CLOSING_CALLS = frozenset({"drilluplevel", "drillupmember", "toggledrillstate"})
_CHOOSING_CALLS = frozenset({
    "bottomcount", "bottompercent", "bottomsum", "except", "filter", "head", "intersect", "subset", "tail",
    "topcount", "toppercent", "topsum",
})


def refuse_unread_drills(statement: str, hierarchy_levels: dict[str, tuple[str, tuple[str, ...]]]) -> None:
    """Refuse a drill whose sets the axis cannot read completely.

    ``DrilldownLevel`` over chosen members of a hierarchy would show them without
    the members below them. The second set of ``DrilldownMember`` must name the
    members to expand, or not to expand, or a whole level beside a field to
    expand, and they must be of a field of the first set. A field to expand must
    stand there as its total, and a total must not stand beside chosen members
    only: it would be the total of those.
    """
    parsed = parse_mdx(statement or "")
    if parsed.has_error or parsed.is_drillthrough or "drill" not in statement.casefold():
        return

    def hierarchy_of(ref: Any) -> str:
        owner = ref.text[:ref.segments[1].end - ref.start] if len(ref.segments) > 1 else ref.text
        return hierarchy_levels.get(owner.casefold(), (owner, ()))[0].casefold()

    def shown(nodes: Any) -> list:
        """The references of a set without the other arguments of the drills in it."""
        found: list = []
        for node in nodes:
            if node.kind == "ref":
                found.append(node)
            elif node.kind == "string":
                found.extend(shown(parse_mdx_expression(decode_mdx_string(node.text)).nodes))
            elif node.kind == "call" and node.name.casefold() in {"drilldownmember", "drilldownlevel"}:
                found.extend(shown(node.args()[0] if node.args() else ()))
            else:
                found.extend(shown(node.items))
        return found

    def check(call: Any) -> None:
        args = call.args()
        if len(args) < 2 or not args[0]:
            return
        targets = _drill_targets(args[1]) or (_whole_level(args[1]) if len(args) > 2 and args[2] else None)
        written = " ".join(node.text.strip() for node in args[1])
        if targets is None:
            raise ValueError(
                f"DrilldownMember() cannot expand {written}. Name the members to expand in its second set, "
                "as {<member>, <member>}, or the members not to expand, as {-{<member>, <member>}}."
            )
        base = [ref for ref in shown(args[0]) if len(ref.segments) > 2]
        named = args[2][0] if len(args) > 2 and len(args[2]) == 1 and args[2][0].kind == "ref" else None
        field = hierarchy_of(named) if named is not None else None
        owners = {hierarchy_of(ref) for ref in targets}
        if not owners <= {hierarchy_of(ref) for ref in base} or field in owners:
            raise ValueError(
                f"DrilldownMember() cannot expand {written}. The second set must name members of a field of "
                "the first set, other than the field to expand in the third argument."
            )
        if field is None:
            return
        if any(
            inner.kind == "call" and inner.name.casefold() == "drilldownmember" and len(inner.args()) > 2
            and len(inner.args()[2]) == 1 and hierarchy_of(inner.args()[2][0]) == field
            for root in args[0] for inner in root.walk()
        ):
            raise ValueError(
                f"DrilldownMember() expands by {named.text.strip()} twice in this set. Name all the members to expand "
                "in the second set of one DrilldownMember()."
            )
        inner_refs = [ref for ref in shown(args[0]) if hierarchy_of(ref) == field]
        if not inner_refs or not all(_is_total(ref) for ref in inner_refs if len(ref.segments) > 2):
            raise ValueError(
                f"DrilldownMember() cannot expand by {named.text.strip()}. The first set must hold this field "
                f"as its total, {named.text.strip()}.[All]."
            )
        for owner in owners:
            members = [ref for ref in base if hierarchy_of(ref) == owner]
            if any(map(_is_total, members)) and not all(map(_is_total, members)) and not any(
                ref.segments[-1].kind == "ident" for ref in members
            ):
                raise ValueError(
                    "The first set of DrilldownMember() lists a total beside chosen members, which is not "
                    "supported. List the total beside the members of the whole level, or leave it out."
                )

    def check_level(call: Any) -> None:
        """Refuse chosen members with members below them, which the axis would leave out."""
        first = call.args()[0] if call.args() else ()
        for ref in shown(first):
            owner = ref.text[:ref.segments[1].end - ref.start] if len(ref.segments) > 1 else ref.text
            levels = [level.casefold() for level in hierarchy_levels.get(owner.casefold(), (owner, ()))[1]]
            if len(levels) < 2 or _is_total(ref):
                continue
            whole = ref.segments[-1].kind == "ident" or len(ref.segments) < 3
            level = (ref.segments[2].text if whole and len(ref.segments) > 2 else parse_member_uname(ref.text)[1]) or ""
            chosen = not whole or any(
                node.kind == "call" and node.name.casefold() in _CHOOSING_CALLS and node.start <= ref.start < node.end
                for root in first for node in root.walk()
            )
            if chosen and level.casefold() != levels[-1]:
                member = "<member>" if whole else ref.text.strip()
                raise ValueError(
                    f"DrilldownLevel() cannot expand chosen members of {owner}. List each member and the members "
                    f"below it instead, as {{{member}, {member}.Children}}."
                )

    def visit(node: Any) -> None:
        if node.kind == "string":
            for inner in parse_mdx_expression(decode_mdx_string(node.text)).nodes:
                visit(inner)
            return
        name = node.name.casefold() if node.kind == "call" else ""
        if name in _CLOSING_CALLS:
            raise ValueError(
                f"{node.name}() is not supported. List the members to show, or name the members to expand, or not to "
                "expand, in the second set of DrilldownMember()."
            )
        if name == "drilldownmember":
            check(node)
        elif name == "drilldownlevel":
            check_level(node)
        for item in node.items:
            visit(item)

    for node in statement_axis_nodes(statement) or ():
        if node.start < parsed.from_clause_span[0]:
            visit(node)
