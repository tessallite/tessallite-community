"""MDX slicer and Timeline filter interpretation shared by pivot and drill-through."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from itertools import product
from math import prod
from typing import Any
from shared.typed_member_ref import encode_member_key_token
from src.dax.cube_model import STANDALONE_GROUP_NAME, model_field_name_from_reference
from src.dax.member_uname import (
    CalculatedGroupKey, member_key_identity, member_key_paths_equal,
    parse_member_keys, parse_member_uname,
)
from src.dax.mdx_excluded_members import excluded_members
from src.dax.mdx_set_functions import _cross_product_columns, _cross_product_slicer
from src.dax.ts_mdx_parser import (
    MdxNode, decode_mdx_string, embedded_expressions, expression_references, parse_mdx,
    parse_mdx_expression, statement_expression_nodes,
)


_RANGE_PREFIX = "\x00BETWEEN\x00"


_RANGE_SEP = "\x00"


_CORRELATED_FILTER_KEY = "\x00CORRELATED\x00"

# Bound the size of the predicate generated from a compact set expression.
_MAX_CORRELATED_TUPLES = 256


def _correlated_filter_entries(
    filters: dict[str, list[str]] | None,
) -> list[dict[str, Any]]:
    """The correlated selections carried in a member filter mapping."""
    return [
        json.loads(value)
        for value in (filters or {}).get(_CORRELATED_FILTER_KEY, [])
    ]


def _ungroup(part: tuple[MdxNode, ...]) -> MdxNode | None:
    member = part[0] if len(part) == 1 else None
    while member is not None and member.kind == "group":
        grouped = member.args()
        if len(grouped) != 1 or len(grouped[0]) != 1:
            break
        member = grouped[0][0]
    return member


def _population_wrapper_operand(node: MdxNode) -> MdxNode | None:
    if node.kind != "call":
        return None
    name = node.name.casefold()
    if name not in {"hierarchize", "distinct"}:
        return None
    args = node.args()
    if len(args) == 1 or (
        name == "hierarchize" and len(args) == 2 and len(args[1]) == 1
        and args[1][0].kind == "name" and args[1][0].text.casefold() == "post"
    ):
        # Order and duplicate tuples do not change the filtered population.
        return _ungroup(args[0])
    return None


def split_slicer_by_hierarchy(
    where_expr: str, hierarchies: Iterable[tuple[str, str]],
) -> tuple[str, str, list[MdxNode]]:
    """The slicer sets of the named hierarchies, all other sets, and the unsplit members.

    A calculation that names a member of a hierarchy (a ``(dimension, hierarchy)``
    pair) replaces the slicer's selection of that hierarchy only. Two hierarchies can filter one column, so
    the column cannot tell whose selection it is. A set that ties the hierarchy
    to another one cannot be split: it stays with the hierarchy, and the members
    of the other hierarchies in it are returned for the caller to judge.
    """
    named = [(dimension.casefold(), hierarchy.casefold()) for dimension, hierarchy in hierarchies]

    def selects_hierarchy(node: MdxNode) -> bool:
        names = [segment.text.casefold() for segment in node.segments if segment.kind in {"name", "key"}]
        if len(names) < 3:
            return any(names[:1] == [hierarchy] for _dimension, hierarchy in named)
        # A field can be written without the name of its dimension folder.
        return any(
            names[1] == hierarchy and (names[0] == dimension or hierarchy in (names[0], dimension))
            for dimension, hierarchy in named
        )

    own: list[str] = []
    others: list[str] = []
    unsplit: list[MdxNode] = []

    def visit(part: Sequence[MdxNode]) -> None:
        node = _ungroup(tuple(part))
        if node is not None and (
            node.kind == "group" or node.kind == "call" and node.name.casefold() == "crossjoin"
        ):
            for arg in node.args():
                visit(arg)
            return
        operators = {item.text for item in part if item.kind == "op"}
        if operators == {"*"}:
            split(part, lambda item: item.kind == "op")
            return
        members = [
            found for item in part for found in item.walk()
            if found.kind == "ref" and found.segments[0].text.casefold() != "measures"
        ]
        text = where_expr[part[0].start:part[-1].end]
        if not any(selects_hierarchy(member) for member in members):
            others.append(text)
            return
        own.append(text)
        unsplit.extend(member for member in members if not selects_hierarchy(member))

    def split(nodes: Sequence[MdxNode], separates: Callable[[MdxNode], bool]) -> None:
        part: list[MdxNode] = []
        for node in nodes:
            if not separates(node):
                part.append(node)
            elif part:
                visit(part)
                part = []
        if part:
            visit(part)

    split(parse_mdx_expression(where_expr).nodes, lambda node: node.kind == "comma")
    return ", ".join(own), ", ".join(others), unsplit


def _union_operands(node: MdxNode) -> list[tuple[MdxNode, ...]] | None:
    if node.kind != "call" or node.name.casefold() != "union":
        return None
    args = node.args()
    if len(args) == 3 and len(args[2]) == 1 and args[2][0].text.casefold() == "all":
        args = args[:2]
    if len(args) != 2 or not all(args):
        raise ValueError("MDX UNION() needs two sets and optionally ALL.")
    return args


def _empty_member_selection(nodes: tuple[MdxNode, ...]) -> bool:
    """Whether a written set holds no member; the one rule for axes and filters.

    A product with an empty part is empty, a union only when every part is.
    """
    if len(nodes) != 1:
        operators = {node.text for node in nodes[1::2] if node.kind == "op"}
        if len(nodes) % 2 and len(operators) == 1 and all(node.kind == "op" for node in nodes[1::2]):
            decide = {"*": any, "+": all}.get(operators.pop())
            return bool(decide) and decide(_empty_member_selection((node,)) for node in nodes[::2])
        return False
    node = nodes[0]
    if node.kind == "set":
        return not node.items or all(_empty_member_selection(arg) for arg in node.args())
    if node.kind == "group":
        return any(_empty_member_selection(arg) for arg in node.args())
    if node.kind == "call":
        name = node.name.casefold()
        args = node.args()
        if name == "crossjoin" and len(args) >= 2 and all(args):
            return any(_empty_member_selection(arg) for arg in args)
        union = _union_operands(node)
        if union is not None:
            return all(_empty_member_selection(arg) for arg in union)
        operand = _population_wrapper_operand(node)
        if operand is not None:
            return _empty_member_selection((operand,))
    return False


# Functions that name other members than the one they are written on.
_MEMBER_NAVIGATION = frozenset({
    "children", "firstchild", "firstsibling", "item", "lag", "lastchild", "lastsibling",
    "lead", "nextmember", "parent", "prevmember", "siblings",
})


def restricts_by_children(node: MdxNode) -> bool:
    """Whether the reference is ``<member>.Children`` and nothing more."""
    functions = [segment for segment in node.segments if segment.kind == "ident"]
    return (
        node.kind == "ref" and len(functions) == 1 and functions[0] is node.segments[-1]
        and functions[0].text.casefold() == "children"
    )


def apply_children_restrictions(
    statement: str,
    hierarchy_levels: dict[str, tuple[str, tuple[str, ...]]],
    session_calculations: Sequence[str] = (),
) -> str:
    """Write ``<member>.Children`` in a slicer or subselect as the rows it selects.

    The children of a member hold exactly the member's own rows, so the member
    is the filter; a member of the last level has no children and becomes the
    empty set. Only a member already resolved to its own level is rewritten, and
    only where the set is taken whole. In the slicer, a calculation over the
    same hierarchy would see one current member instead of a set. All other
    forms stay as written and ``assert_no_unapplied_navigation`` refuses them.
    """
    parsed = parse_mdx(statement)
    nodes = statement_expression_nodes(statement)
    if parsed.has_error or not nodes:
        return statement
    subselect_spans = []
    where_spans = [parsed.where_span]
    subselect = parsed.subselect
    while subselect is not None:
        subselect_spans.append((subselect.select_statement_span[0], subselect.from_clause_span[0]))
        where_spans.append(subselect.where_span)
        subselect = subselect.subselect

    def wire_name(node: MdxNode) -> str | None:
        if len(node.segments) < 2:
            return None
        name = ".".join(_bracket_text(segment) for segment in node.segments[:2])
        scoped = hierarchy_levels.get(name.casefold())
        return scoped[0] if scoped else None

    calculated = {
        wire_name(reference.node)
        for text in (*(member.expression for member in parsed.with_members), *session_calculations)
        for reference in expression_references(text)
    }
    replacements: list[tuple[int, int, str]] = []

    def member_rows(node: MdxNode) -> str | None:
        member = node.text[:node.segments[-2].end - node.start]
        hierarchy, level, grammar, keys = parse_member_uname(member)
        _, levels = hierarchy_levels.get(hierarchy.casefold(), (None, ()))
        if not 0 < len(keys) <= len(levels) or any(isinstance(key, CalculatedGroupKey) for key in keys):
            return None
        if len(levels) == 1:
            # A plain field's member is written by its caption.
            named = grammar == "key" or grammar == "caption" and keys[0].casefold() != levels[0].casefold()
        else:
            named = grammar == "key" and (level or "").casefold() == levels[len(keys) - 1].casefold()
        if not named:
            return None
        return "{}" if len(keys) == len(levels) else "{" + member + "}"

    def visit(siblings: Sequence[MdxNode], in_where: bool) -> None:
        for index, node in enumerate(siblings):
            if any(
                other.kind == "op" and other.text not in {"*", "+"}
                for other in siblings[max(index - 1, 0):index + 2]
            ):
                continue
            if restricts_by_children(node):
                if in_where and wire_name(node) in calculated:
                    continue
                if (rows := member_rows(node)) is not None:
                    replacements.append((node.start, node.end, rows))
            elif node.kind in {"set", "group"} or (node.kind == "call" and (
                node.name.casefold() in {"crossjoin", "union"}
                or _population_wrapper_operand(node) is not None
            )):
                for part in node.args():
                    visit(part, in_where)

    for spans, in_where in ((subselect_spans, False), (where_spans, True)):
        for start, end in spans:
            visit([node for node in nodes if start <= node.start < end], in_where)
    for start, end, text in sorted(replacements, reverse=True):
        statement = statement[:start] + text + statement[end:]
    return statement


def assert_no_axis_navigation(axis_text: str) -> None:
    """Refuse ``<member>.FirstChild``, ``.Parent`` and the like on an axis.

    Nothing resolves them there; the member before the function was shown in
    their place. ``.Children`` has its own rewrite.
    """
    for node in parse_mdx_expression(axis_text).walk():
        if (
            node.kind == "ref" and len(node.segments) > 3
            and node.segments[-1].kind == "ident"
            and node.segments[-1].text.casefold() in _MEMBER_NAVIGATION - {"children", "item"}
            and all(segment.kind != "ident" for segment in node.segments[:-1])
        ):
            raise ValueError(
                f"{node.text} on an axis is not supported. Write the member itself."
            )


def assert_no_unapplied_navigation(
    expression: str, whole_hierarchies: set[str] | frozenset[str] = frozenset(),
) -> None:
    """Refuse a restriction by related members that no filter was made for.

    Reading only the member before the function, or nothing at all, would
    answer with the numbers of other members. The children of the All member,
    or of a hierarchy as a whole, leave nothing out of a subselect.
    """
    for node in parse_mdx_expression(expression).walk():
        if node.kind != "ref" or not any(
            segment.kind == "ident" and segment.text.casefold() in _MEMBER_NAVIGATION
            for segment in node.segments
        ):
            continue
        if whole_hierarchies and restricts_by_children(node):
            address = node.segments[:-1]
            if parse_member_uname(node.text[:address[-1].end - node.start])[2] == "all" or (
                len(address) <= 2 and address[-1].text.casefold() in whole_hierarchies
            ):
                continue
        raise ValueError(
            f"The members selected by {node.text} in this filter could not be determined. "
            "The query was refused rather than run without the filter. "
            "Select the members explicitly."
        )


class _MdxFilterCall:
    """One syntactic ``Filter(...)`` call located in an axis expression.

    ``cond_span`` / ``cond_text`` / ``cond_nodes`` describe the SECOND top-level
    argument onward (the condition); ``set_text`` / ``set_nodes`` the FIRST — the
    set being iterated. The condition fields are ``None`` when the call has no
    top-level comma or the axis expression does not parse — a shape no
    translator can consume, which the caller's consumption audit therefore
    rejects (fail closed).

    Finding XMLA-LF-B2 (challenger round 2): the set argument is not decoration.
    The condition's dimension must be the dimension of the set being iterated.
    """

    __slots__ = ("call_span", "cond_span", "cond_text", "set_text", "set_nodes", "cond_nodes")

    def __init__(
        self,
        call_span: tuple[int, int],
        cond_span: tuple[int, int] | None,
        cond_text: str | None,
        set_text: str | None = None,
        set_nodes: tuple[MdxNode, ...] = (),
        cond_nodes: tuple[MdxNode, ...] | None = None,
    ) -> None:
        self.call_span = call_span
        self.cond_span = cond_span
        self.cond_text = cond_text
        self.set_text = set_text
        self.set_nodes = set_nodes
        self.cond_nodes = cond_nodes


def _iter_mdx_filter_calls(axis_text: str) -> list[_MdxFilterCall]:
    """Locate EVERY ``Filter(...)`` call in *axis_text* and split its arguments.

    Bug-8926: consumption is tracked per CALL SPAN, which requires knowing where
    each call starts and ends. Every call is reported, including one nested
    inside another call's set argument (each has its own condition argument, so
    nested calls each translate independently). This is the ONE call list: the
    value-filter extractor, the label-filter translator and the consumption
    audit all read it, so their views cannot drift.

    Bug-8721 (L18): the calls and their arguments come from the MDX parser, so
    a field called ``[Sales Filter (net)]``, a literal containing ``Filter(``
    or a comment is never a call and cannot mis-bound the condition (Bug-8957).
    When the axis expression does not parse, every ``Filter`` occurrence is
    reported with no condition, so the audit refuses it (fail closed).
    """
    expr = parse_mdx_expression(axis_text)
    calls: list[_MdxFilterCall] = []
    if expr.has_error:
        for node in expr.walk():
            if node.kind in ("call", "name") and node.name.lower() == "filter":
                calls.append(_MdxFilterCall((node.start, len(axis_text)), None, None))
        return calls
    for node in expr.walk():
        if node.kind != "call" or node.name.lower() != "filter":
            continue
        comma = next((i for i, item in enumerate(node.items) if item.kind == "comma"), None)
        if comma is None:
            calls.append(_MdxFilterCall((node.start, node.end), None, None))
            continue
        comma_node = node.items[comma]
        cond_span = (comma_node.end, node.inner[1])
        calls.append(_MdxFilterCall(
            (node.start, node.end),
            cond_span,
            axis_text[cond_span[0]:cond_span[1]],
            axis_text[node.inner[0]:comma_node.start],
            set_nodes=node.items[:comma],
            cond_nodes=node.items[comma + 1:],
        ))
    return calls


_MEMBER_VALUE_PROPERTY_NAMES = frozenset({"membervalue", "member_value"})


_TIMELINE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?$")


def _match_member_value_date_range(
    cond_nodes: Sequence[MdxNode],
) -> tuple[str, str, str, str, bool] | None:
    """Recognise the date range an Excel Timeline writes as a ``Filter()``
    condition (Bug-10924)::

        ([D].[H].CurrentMember.MemberValue >= CDate("2007-01-01")
         AND [D].[H].CurrentMember.MemberValue < CDate("2008-01-01"))

    Returns ``(dimension, hierarchy, start, end, end_exclusive)``. Exactly this
    shape is read: both bounds, on one hierarchy's current member value, each
    against a ``CDate`` of an ISO date literal, the lower bound ``>=`` and the
    upper ``<`` or ``<=``. Anything else is not a date range and returns
    ``None``, so the caller's audit refuses the statement.
    """
    nodes = list(cond_nodes)
    while len(nodes) == 1 and nodes[0].kind == "group":
        nodes = list(nodes[0].items)
    if len(nodes) != 7 or nodes[3].kind != "name" or nodes[3].text.upper() != "AND":
        return None

    def _comparison(ref: MdxNode, op: MdxNode, value: MdxNode):
        segments = ref.segments
        if (
            ref.kind != "ref" or len(segments) != 4
            or segments[0].kind != "name" or segments[1].kind != "name"
            or segments[2].kind != "ident"
            or segments[2].text.casefold() != "currentmember"
            or segments[3].kind != "ident"
            or segments[3].text.casefold() not in _MEMBER_VALUE_PROPERTY_NAMES
            or op.kind != "op"
            or value.kind != "call" or value.name.casefold() != "cdate"
            or len(value.items) != 1 or value.items[0].kind != "string"
        ):
            return None
        literal = value.items[0].text.strip()
        if len(literal) >= 2 and literal[0] == literal[-1] and literal[0] in "\"'":
            literal = decode_mdx_string(literal)
        if not _TIMELINE_DATE_RE.match(literal):
            return None
        return segments[0].text.strip(), segments[1].text.strip(), op.text, literal

    lower = _comparison(nodes[0], nodes[1], nodes[2])
    upper = _comparison(nodes[4], nodes[5], nodes[6])
    if lower is None or upper is None:
        return None
    if lower[:2] != upper[:2] or lower[2] != ">=" or upper[2] not in ("<", "<="):
        return None
    return lower[0], lower[1], lower[3], upper[3], upper[2] == "<"


def _member_value_date_range_entries(
    expression: str,
    dim_names: set[str],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
) -> list[dict[str, Any]]:
    """Correlated range entries for every Timeline date range in *expression*.

    The set being filtered must be the members of the same field the
    condition tests (the rule the label-filter translator applies): Excel
    writes ``Filter([D].[H].Levels(1).AllMembers, <range on [D].[H]>)``.
    """
    entries: list[dict[str, Any]] = []
    for call in _iter_mdx_filter_calls(expression):
        if not call.cond_nodes:
            continue
        matched = _match_member_value_date_range(call.cond_nodes)
        if matched is None:
            continue
        dim_part, hier_part, start, end, end_exclusive = matched
        if hier_part.lower() in hierarchy_level_dim_map:
            # A multi-level hierarchy's current member can sit on any level;
            # the range is read only on a single date field, which is what a
            # Timeline is based on.
            continue
        field_name = _resolve_label_filter_dim(
            dim_part, hier_part, dim_names,
            hierarchy_level_dim_map, hierarchy_default_dim_map,
        )
        if not field_name or field_name not in dim_names:
            continue
        if _resolve_filter_set_dimension(
            call.set_nodes, dim_names,
            hierarchy_level_dim_map, hierarchy_default_dim_map,
        ) != field_name:
            continue
        entries.append({"range": {
            "dims": [field_name], "start": [start], "end": [end],
            "end_exclusive": end_exclusive, "ordered": True,
        }})
    return entries


def _only_date_range_filter_calls(
    expression: str,
    dim_names: set[str],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
) -> bool:
    """True when *expression* calls ``Filter()`` and every such call is a
    Timeline date range that ``_mdx_extract_where_filters`` turns into a
    filter. Only then may a slicer-side ``Filter()`` pass the
    unsupported-function gate: it has been read, not ignored."""
    calls = _iter_mdx_filter_calls(expression)
    return bool(calls) and len(calls) == len(_member_value_date_range_entries(
        expression, dim_names, hierarchy_level_dim_map, hierarchy_default_dim_map,
    ))


def _resolve_filter_set_dimension(
    set_nodes: Sequence[MdxNode],
    dim_names: set[str],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
) -> str | None:
    """Resolve the ONE dimension a ``Filter()`` set argument iterates.

    Finding XMLA-LF-B2 (challenger round 2). Returns ``None`` — which the caller
    treats as "refuse" — when the set argument is empty, when any member
    reference in it does not resolve to a known dimension, or when it spans MORE
    than one dimension (a CrossJoin set, say: the condition cannot be proven to
    test the iterated member).

    Every reference in the argument must resolve, not merely one of them. A set
    that is partly unresolvable is exactly the case where "the condition matches
    the bit I could read" would license a filter on a dimension the query never
    iterates.

    Each member reference contributes its leading bracketed names — dimension,
    hierarchy, and level-or-caption; a key (``&[US-East]``) or a property
    (``.Members``) ends them. Literals are never references. Measures are
    skipped: they are never the iterated dimension and appear in a nested
    condition when the set argument is itself a ``Filter()`` call.
    """
    refs = [n for top in set_nodes for n in top.walk() if n.kind == "ref"]
    if not set_nodes:
        return None
    resolved_dims: set[str] = set()
    for ref in refs:
        names: list[str] = []
        for seg in ref.segments:
            if seg.kind != "name" or len(names) == 3:
                break
            names.append(seg.text)
        if not names:
            continue
        dim_part = names[0].strip()
        if dim_part.lower() == "measures":
            continue
        hier_part = names[1].strip() if len(names) > 1 and names[1].strip() else None
        level_part = names[2].strip() if len(names) > 2 and names[2].strip() else None
        # `[Dim].[Hier].[X]` is ambiguous between a LEVEL and a caption MEMBER.
        # Try the most specific reading first and fall back, so an enumerated
        # member does not look like an unresolvable level.
        candidate: str | None = None
        for hier, level in ((hier_part, level_part), (hier_part, None), (None, None)):
            got = _resolve_hierarchy_dimension_name(
                dim_name=dim_part,
                hierarchy_name=hier,
                level_name=level,
                dim_names=dim_names,
                hierarchy_level_dim_map=hierarchy_level_dim_map,
                hierarchy_default_dim_map=hierarchy_default_dim_map,
            )
            if got and got in dim_names:
                candidate = got
                break
        if candidate is None:
            return None
        resolved_dims.add(candidate)
    if len(resolved_dims) != 1:
        return None
    return next(iter(resolved_dims))


def _resolve_label_filter_dim(
    dim_part: str,
    hier_part: str | None,
    dim_names: set[str],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
) -> str | None:
    """Resolve an MDX dimension reference from a label filter to a SQL column name."""
    resolved = _resolve_hierarchy_dimension_name(
        dim_name=dim_part.strip(),
        hierarchy_name=hier_part.strip() if hier_part else None,
        level_name=None,
        dim_names=dim_names,
        hierarchy_level_dim_map=hierarchy_level_dim_map,
        hierarchy_default_dim_map=hierarchy_default_dim_map,
    )
    return resolved if resolved else None


def _resolve_hierarchy_dimension_name(
    *,
    dim_name: str,
    hierarchy_name: str | None,
    level_name: str | None,
    dim_names: set[str],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
) -> str | None:
    # MDX identifiers are case-insensitive: [measures] is the Measures dimension.
    if (dim_name or "").strip().casefold() == "measures":
        return None

    hkey = (hierarchy_name or dim_name).strip().lower()
    level_key = (level_name or "").strip().lower()

    # A flat field explicitly addressed through its XMLA group can share its
    # name with a user hierarchy. Let the router bind that field directly.
    if (
        hierarchy_name
        and dim_name.casefold() == STANDALONE_GROUP_NAME.casefold()
        and dim_name.casefold() not in hierarchy_level_dim_map
        and hkey in hierarchy_default_dim_map
    ):
        return hierarchy_name

    by_level = hierarchy_level_dim_map.get(hkey)
    if by_level and level_key:
        resolved = by_level.get(level_key)
        if resolved:
            return resolved

    # Bug-5514: two-bracket level reference [Hierarchy].[Level].Members.
    # MDSCHEMA emits levels as [Dim].[Dim].[Level], but Excel/Power BI abbreviate
    # to [Dim].[Level] when the dimension and hierarchy share a name. In that form
    # the parser hands us dim_name=<hierarchy> and hierarchy_name=<level> with no
    # explicit level_name. If dim_name is itself a known multi-level hierarchy and
    # the second segment names one of its levels, resolve to THAT level's grain
    # dimension instead of falling through to the hierarchy's leaf default below.
    if not level_key and hierarchy_name:
        dim_as_hier = hierarchy_level_dim_map.get((dim_name or "").strip().lower())
        if dim_as_hier:
            level_as_second = dim_as_hier.get((hierarchy_name or "").strip().lower())
            if level_as_second:
                return level_as_second

    if hkey in hierarchy_default_dim_map:
        return hierarchy_default_dim_map[hkey]

    if hierarchy_name:
        # Preserve the referenced field when only the router can bind it.
        return model_field_name_from_reference((dim_name, hierarchy_name))
    return dim_name


def subselect_axis_population(
    expression: str,
    dim_names: set[str],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
    *,
    covered_members: set[str] | None = None,
) -> tuple[str, set[str]]:
    """Reduce covered union branches while retaining the levels a query must bind."""
    parsed = parse_mdx_expression(expression)
    if parsed.has_error or len(parsed.nodes) != 1:
        return expression, set()

    def union_arguments(node: MdxNode) -> list[tuple[MdxNode, ...]] | None:
        return node.args() if node.kind == "set" else _union_operands(node)

    def union_branches(node: MdxNode) -> Iterator[MdxNode]:
        if _empty_member_selection((node,)):
            return
        wrapped = _population_wrapper_operand(node)
        if wrapped is not None:
            yield from union_branches(wrapped)
        elif (args := union_arguments(node)) is not None:
            for arg in args:
                member = _ungroup(arg)
                if member is None:
                    yield node
                    return
                yield from union_branches(member)
        else:
            yield node

    def is_level_expansion(node: MdxNode) -> bool:
        return (
            node.kind == "ref" and bool(node.segments)
            and node.segments[-1].kind == "ident" and node.segments[-1].dotted
            and node.segments[-1].text.casefold() in {"members", "allmembers", "children"}
        )

    def level_expansion(node: MdxNode) -> tuple[str, str] | None:
        segments = node.segments
        if (
            not is_level_expansion(node) or len(segments) not in (3, 4)
            or any(segment.kind != "name" for segment in segments[:-1])
            or segments[-1].text.casefold() == "children"
        ):
            return None
        dimension, hierarchy = (segment.text for segment in segments[:2])
        level = segments[2].text if len(segments) == 4 else None
        levels = hierarchy_level_dim_map.get(hierarchy.casefold(), {})
        # A hierarchy-wide expansion has no single grain in a multilevel hierarchy.
        if (level is None and len(levels) > 1) or (level and levels and level.casefold() not in levels):
            return None
        target = _resolve_hierarchy_dimension_name(
            dim_name=dimension, hierarchy_name=hierarchy, level_name=level,
            dim_names=dim_names, hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        )
        if target not in dim_names:
            return None
        return node.text[:segments[1].end - node.start].casefold(), target

    full_levels: set[str] = set()

    def reduce(node: MdxNode, *, exact_context: bool = True) -> str:
        if _empty_member_selection((node,)):
            return "{}"
        union = union_arguments(node)
        if union is not None:
            branches = list(union_branches(node))
            if not branches:
                return "{}"
            if len(branches) > 1 and any(is_level_expansion(branch) for branch in branches):
                expansions = [(branch, level_expansion(branch)) for branch in branches]
                complete = next(((branch, identity) for branch, identity in expansions if identity), None)
                if complete is None or not exact_context:
                    raise ValueError("The subselect union's complete member population cannot be determined.")
                full, identity = complete
                hierarchy, target = identity
                levels_to_bind = {target}
                for branch, expansion in expansions:
                    if expansion == identity:
                        continue
                    member_hierarchy, level, kind, _ = parse_member_uname(branch.text)
                    if (
                        branch.kind != "ref" or kind not in {"key", "caption"}
                        or member_hierarchy.casefold() != hierarchy
                    ):
                        break
                    dimension, name = (segment.text for segment in branch.segments[:2])
                    levels = hierarchy_level_dim_map.get(name.casefold(), {})
                    if level and levels and level.casefold() not in levels:
                        break
                    if _resolve_hierarchy_dimension_name(
                        dim_name=dimension, hierarchy_name=name, level_name=level,
                        dim_names=dim_names, hierarchy_level_dim_map=hierarchy_level_dim_map,
                        hierarchy_default_dim_map=hierarchy_default_dim_map,
                    ) != target:
                        break
                    levels_to_bind.update(_mdx_extract_where_filters(
                        branch.text, dim_names, hierarchy_level_dim_map=hierarchy_level_dim_map,
                        hierarchy_default_dim_map=hierarchy_default_dim_map,
                    ))
                else:
                    full_levels.update(levels_to_bind)
                    if covered_members is not None:
                        covered_members.update(branch.text for branch, expansion in expansions if not expansion)
                    return full.text
                raise ValueError("A subselect union mixes a complete level with a different or unresolved member set.")
        text = node.text
        exact_children = exact_context and (
            union is not None or node.kind == "group" or _population_wrapper_operand(node) is not None
            or node.kind == "call" and node.name.casefold() == "crossjoin"
        )
        for child in reversed(node.items):
            start, end = child.start - node.start, child.end - node.start
            text = text[:start] + reduce(child, exact_context=exact_children) + text[end:]
        return text

    root = parsed.nodes[0]
    normalized = expression[:root.start] + reduce(root) + expression[root.end:]
    return normalized, full_levels


def _correlated_member_selections(
    expression_text: str,
    dim_names: set[str],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
    context: str,
    *,
    all_member_selects_scope: bool,
    allow_correlated_tuples: bool,
) -> list[tuple[list[list[tuple[str, Any]]], set[tuple[int, int]]]]:
    """Find member sets that one list per level column cannot represent.

    A literal subselect tuple set can use exact alternatives when it
    cannot use independent filters. A set of composite member paths
    flattens to one list per level only when
    the paths are the complete product of their keys at the same levels (the
    existing complete-cross-product proof). Any other set (members under
    different parents, or members of different levels) is returned as its
    per-member coordinates so the caller sends an OR of per-member conditions
    (Bug-10865), together with the source spans of the member references it
    owns so they are not also flattened.

    Returns ``[(alternatives, spans)]``; each alternative is the ordered
    ``(level dimension, key)`` pairs of one selected member.
    """
    expressions = embedded_expressions(
        expression_text or "",
        include_single_quoted_bodies=False,
        require_valid_embedded=True,
        rebase_spans=True,
    )
    expression_nodes: list[MdxNode] = []
    for expression in expressions:
        if expression.has_error:
            raise ValueError(
                f"The {context} could not be parsed into member paths; refusing "
                "to run it without the requested restriction."
            )
        expression_nodes.extend(expression.nodes)

    def _member_path(ref: MdxNode) -> tuple[list[str], list[Any]] | None:
        for name_count, tail in ((3, "keys_or_caption"), (2, "key_path")):
            path = next(
                (
                    (names, parse_member_keys(keys_text))
                    for start, names, keys_text, end in _segment_windows(
                        ref.segments,
                        need_names=name_count,
                        tail=tail,
                        guard=lambda _segs, _end: True,
                        include_start=True,
                    )
                    if start == 0 and end == len(ref.segments)
                ),
                None,
            )
            if path is not None:
                return path
        if len(ref.segments) == 3:
            _, _, grammar, keys = parse_member_uname(ref.text)
            if grammar in {"caption", "key"} and keys:
                return [segment.text for segment in ref.segments[:2]], keys
        return None

    def _is_alternative_set(node: MdxNode) -> bool:
        return node.kind == "set" or (node.kind == "call" and node.name.casefold() == "union")

    def _literal_selection(
        items: list[MdxNode | None],
        enclosing_operation: MdxNode | None,
    ) -> tuple[list[list[tuple[str, Any]]], set[tuple[int, int]]]:
        """Prove and retain the population of a union of literal coordinates."""
        refusal = f"The {context} cannot be represented as literal member tuples"
        if enclosing_operation is not None:
            raise ValueError(f"{refusal}: unsupported enclosing operation {enclosing_operation.name}.")
        # The limit is for products. A list written out is as long as its text.
        limit = max(_MAX_CORRELATED_TUPLES, len(items))

        spans: set[tuple[int, int]] = set()

        def _combine(groups: list[list[tuple[MdxNode, ...]]]) -> list[tuple[MdxNode, ...]]:
            if prod(map(len, groups)) > limit:
                raise ValueError(f"{refusal}: too many tuples.")
            return [tuple(member for part in row for member in part) for row in product(*groups)]

        def _rows(item: MdxNode | None) -> list[tuple[MdxNode, ...]]:
            if item is None:
                raise ValueError(f"{refusal}: expected a literal member or set.")
            if item.kind == "ref":
                # A reference inside an empty product is consumed by that
                # product. It cannot become a separate AND filter on the union.
                spans.add((item.start, item.end))
                return [(item,)]
            wrapped = _population_wrapper_operand(item)
            if wrapped is not None:
                return _rows(wrapped)
            args = _union_operands(item) or item.args()
            if _is_alternative_set(item):
                if not item.items:
                    return []
                return _alternatives([_ungroup(arg) for arg in args])
            if item.kind == "group" or (
                item.kind == "call" and item.name.casefold() == "crossjoin"
                and len(args) == 2
            ):
                return _combine([_rows(_ungroup(arg)) for arg in args])
            raise ValueError(f"{refusal}: unsupported expression {item.text}.")

        def _alternatives(members: list[MdxNode | None]) -> list[tuple[MdxNode, ...]]:
            rows: list[tuple[MdxNode, ...]] = []
            for member in members:
                rows.extend(_rows(member))
                if len(rows) > limit:
                    raise ValueError(f"{refusal}: too many tuples.")
            return rows

        alternatives: list[list[tuple[str, Any]]] = []
        coordinates: dict[str, tuple[str, list[tuple[str, Any]]]] = {}
        expected_hierarchies: tuple[str, ...] | None = None
        for row in _alternatives(items):
            hierarchies: list[str] = []
            dims: set[str] = set()
            alternative: list[tuple[str, Any]] = []
            for ref in row:
                if ref.text not in coordinates:
                    hierarchy, _, grammar, keys = parse_member_uname(ref.text)
                    if grammar == "all" and all_member_selects_scope:
                        coordinate = []
                    elif grammar in {"caption", "key"}:
                        filters = _mdx_extract_where_filters(
                            ref.text, dim_names,
                            hierarchy_level_dim_map=hierarchy_level_dim_map,
                            hierarchy_default_dim_map=hierarchy_default_dim_map,
                        )
                        if not keys or len(filters) != len(keys) or any(
                            len(values) != 1 for values in filters.values()
                        ):
                            raise ValueError(f"{refusal}: unresolved member {ref.text}.")
                        coordinate = [(dim, values[0]) for dim, values in filters.items()]
                    else:
                        raise ValueError(f"{refusal}: expected a member key in {ref.text}.")
                    coordinates[ref.text] = hierarchy.casefold(), coordinate
                hierarchy, coordinate = coordinates[ref.text]
                coordinate_dims = {dim for dim, _ in coordinate}
                if hierarchy in hierarchies or dims.intersection(coordinate_dims):
                    raise ValueError(f"{refusal}: a tuple repeats a hierarchy or level.")
                hierarchies.append(hierarchy)
                dims.update(coordinate_dims)
                alternative.extend(coordinate)
            if expected_hierarchies is None:
                expected_hierarchies = tuple(hierarchies)
            elif expected_hierarchies != tuple(hierarchies):
                raise ValueError(f"{refusal}: tuple alternatives use different hierarchies.")
            alternatives.append(alternative)
        return alternatives, spans

    def _validate_tuple_set(items: list[MdxNode | None]) -> bool:
        if not any(item is not None and item.kind == "group" for item in items):
            return False
        columns = _cross_product_columns(
            [item.text if item is not None else "" for item in items], context,
        )
        # A product of member names is only a product of independent column
        # filters when each position contributes the same fields on every row,
        # and each field belongs to at most one position. Inspect the individual
        # members with the same filter grammar used for the combined selection.
        seen_dims: set[str] = set()
        for column in columns:
            grains: set[tuple[str, ...]] = set()
            for member in column:
                filters = _mdx_extract_where_filters(
                    member, dim_names,
                    hierarchy_level_dim_map=hierarchy_level_dim_map,
                    hierarchy_default_dim_map=hierarchy_default_dim_map,
                )
                if not filters and parse_member_uname(member)[2] not in {"all", "measure"}:
                    raise ValueError(f"The {context} tuple member {member} could not be applied as a filter.")
                grains.add(tuple(filters))
            if len(grains) == 1:
                grain = grains.pop()
                if not seen_dims.intersection(grain) and (len(grain) <= 1 or len(column) == 1):
                    seen_dims.update(grain)
                    continue
            raise ValueError(
                f"The {context} tuple set cannot be represented by independent "
                "hierarchy filters."
            )
        return True

    def _explicit_level(names: list[str], key_count: int) -> tuple[str, str | None]:
        hierarchy = names[1].strip().lower()
        if len(names) == 3:
            return hierarchy, names[2].strip().lower()
        dimension = names[0].strip().lower()
        if key_count == 1 and hierarchy in hierarchy_level_dim_map.get(dimension, {}):
            return dimension, hierarchy
        return hierarchy, None

    def _selection(
        items: list[MdxNode | None],
        enclosing_operation: MdxNode | None,
    ) -> tuple[list[list[tuple[str, Any]]], set[tuple[int, int]]] | None:
        branches = [item for item in items if item is not None]
        has_function_branch = any(item.kind in {"call", "access"} for item in branches)
        descendants = [node for item in branches for node in item.walk()]
        calls = {node.name.casefold() for node in descendants if node.kind == "call"}
        if has_function_branch and any(
            node.kind == "group" and node.has_top_level_comma() for node in descendants
        ):
            return _literal_selection(items, enclosing_operation)
        if len(items) > 1:
            if "crossjoin" in calls or (all_member_selects_scope and any(
                node.kind == "ref" and parse_member_uname(node.text)[2] == "all"
                for node in (descendants if has_function_branch else branches)
            )):
                return _literal_selection(items, enclosing_operation)
            if calls.intersection({"strtoset", "strtotuple"}):
                raise ValueError(
                    f"The {context} contains nested set or tuple conversions that cannot be combined safely."
                )
        try:
            independent_tuple_set = _validate_tuple_set(items)
        except ValueError:
            if not allow_correlated_tuples:
                raise
            return _literal_selection(items, enclosing_operation)
        if independent_tuple_set or len(items) < 2:
            return None
        # Inspect references across function branches before any can be
        # flattened independently. Only the literal proof may accept them.
        member_refs = [
            item if item is not None and item.kind == "ref" else None
            for item in (descendants if has_function_branch else items)
        ]
        paths: list[tuple[list[str], list[Any]]] = []
        levels_by_hierarchy: dict[str, set[str | None]] = {}
        has_composite = False
        for ref in member_refs:
            path = _member_path(ref) if ref is not None else None
            if path is None or not path[1]:
                paths.append(([], []))
                continue
            paths.append(path)
            has_composite = has_composite or len(path[1]) > 1
            hierarchy, level = _explicit_level(path[0], len(path[1]))
            if hierarchy in hierarchy_level_dim_map:
                dimension = (
                    hierarchy_level_dim_map[hierarchy].get(level)
                    if level is not None else hierarchy_default_dim_map.get(hierarchy)
                )
                levels_by_hierarchy.setdefault(hierarchy, set()).add(dimension)
        if not has_composite and not any(len(levels) > 1 for levels in levels_by_hierarchy.values()):
            return None
        if has_function_branch:
            return _literal_selection(items, enclosing_operation)
        if any(not names or not keys for names, keys in paths):
            raise ValueError(
                f"The {context} mixes hierarchy levels or composite paths with members "
                "that cannot be represented as the same hierarchy product."
            )

        alternatives: list[list[tuple[str, Any]]] = []
        synthetic_tuples: list[str] = []
        same_levels = True
        coordinate_dims: list[str] | None = None
        for names, keys in paths:
            hierarchy, level = _explicit_level(names, len(keys))
            levels = hierarchy_level_dim_map.get(hierarchy)
            if not levels:
                raise ValueError(
                    f"The {context} composite path has no declared hierarchy "
                    "levels, so its ancestors cannot be proven."
                )
            ordered_dims = list(levels.values())
            if level is not None or len(keys) == 1:
                target = levels.get(level) if level is not None else hierarchy_default_dim_map.get(hierarchy)
                if target is None or target not in ordered_dims:
                    raise ValueError(
                        f"The {context} composite path names an unresolved "
                        "hierarchy level."
                    )
                end_index = ordered_dims.index(target) + 1
                start_index = end_index - len(keys)
            else:
                start_index = 0
                end_index = len(keys)
            if (
                start_index < 0
                or end_index > len(ordered_dims)
                or end_index - start_index != len(keys)
            ):
                raise ValueError(
                    f"The {context} composite path is deeper than its "
                    "declared hierarchy levels."
                )
            path_dims = ordered_dims[start_index:end_index]
            if not all(dim in dim_names for dim in path_dims):
                raise ValueError(
                    f"The {context} composite path does not resolve to "
                    "declared dimensions."
                )
            if coordinate_dims is None:
                coordinate_dims = path_dims
            elif path_dims != coordinate_dims:
                same_levels = False
            alternative = list(zip(path_dims, keys))
            if alternative not in alternatives:
                alternatives.append(alternative)
            synthetic_tuples.append("(" + ", ".join(
                f"[__path_{index}].[__path_{index}].&[{encode_member_key_token(key).replace(']', ']]')}]"
                for index, key in enumerate(keys)
            ) + ")")

        if same_levels:
            try:
                _cross_product_slicer(synthetic_tuples, context)
            except ValueError:
                pass
            else:
                # A complete product: one list per level is exact.
                return None
        return alternatives, {
            (ref.start, ref.end) for ref in member_refs if ref is not None
        }

    selections: list[tuple[list[list[tuple[str, Any]]], set[tuple[int, int]]]] = []
    owned: set[int] = set()

    def _union_members(node: MdxNode) -> Iterator[MdxNode | None]:
        # Singleton and nested braces do not break the union of alternatives.
        owned.add(id(node))
        if node.items:
            for arg in _union_operands(node) or node.args():
                member = _ungroup(arg)
                if member is not None and _is_alternative_set(member):
                    yield from _union_members(member)
                else:
                    yield member

    def _selection_nodes(
        node: MdxNode, enclosing_operation: MdxNode | None = None,
    ) -> Iterator[tuple[MdxNode, MdxNode | None]]:
        if _is_alternative_set(node):
            yield node, enclosing_operation
        elif (
            node.kind in {"call", "access"}
            and node.name.casefold() != "crossjoin"
            and _population_wrapper_operand(node) is None
        ):
            enclosing_operation = node
        for child in node.items:
            yield from _selection_nodes(child, enclosing_operation)

    for root in expression_nodes:
        for node, enclosing_operation in _selection_nodes(root):
            if id(node) in owned:
                continue
            selection = _selection(list(_union_members(node)), enclosing_operation)
            if selection is not None:
                owned.update(id(child) for child in node.walk())
                selections.append(selection)
    return selections


def _excluded_member_selection(
    expression: str,
    dim_names: set[str],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    hierarchy_default_dim_map: dict[str, str],
) -> tuple[list[list[tuple[str, Any]]] | None, str]:
    """The members that a filter written as a level without some members leaves
    out, and the rest of the text."""
    maps = {
        "hierarchy_level_dim_map": hierarchy_level_dim_map,
        "hierarchy_default_dim_map": hierarchy_default_dim_map,
    }

    def level_dimension(node: MdxNode) -> str | None:
        segments = list(node.segments)
        if segments and segments[-1].kind == "ident" and segments[-1].text.casefold() == "members":
            segments.pop()
        if len(segments) != 3 or any(segment.kind != "name" for segment in segments):
            return None
        dimension, hierarchy, level = (segment.text for segment in segments)
        target = _resolve_hierarchy_dimension_name(
            dim_name=dimension, hierarchy_name=hierarchy, level_name=level, dim_names=dim_names, **maps,
        )
        return target if target in dim_names else None

    def child_dimension(hierarchy: tuple[str, ...], dimension: str) -> str | None:
        levels = list(hierarchy_level_dim_map.get(hierarchy[-1], {}).values())
        below = levels[levels.index(dimension) + 1:] if dimension in levels else []
        return below[0] if below else None

    return excluded_members(
        expression, level_dimension, child_dimension,
        lambda member: _mdx_extract_where_filters(member, dim_names, **maps),
    )


def _mdx_extract_where_filters(
    where_expr: str,
    dim_names: set[str],
    *,
    hierarchy_level_dim_map: dict[str, dict[str, str]] | None = None,
    hierarchy_default_dim_map: dict[str, str] | None = None,
    exclude_level_expansions: bool = False,
    empty_set_is_filter: bool = True,
    all_member_selects_scope: bool = True,
    allow_correlated_tuples: bool = False,
) -> dict[str, list[str]]:
    """
    Extract dimension member filters from WHERE clause.

    Supports single-member and multi-select patterns:
    - ``[Dim].[Hier].[Member]``
    - ``{[Dim].[Hier].[M1], [Dim].[Hier].[M2]}`` (OR semantics)

    Bug-5548: ``exclude_level_expansions`` reuses this same member grammar to
    pull an *enumerated member set* off a ROWS/COLUMNS axis (e.g.
    ``{[cat].[cat].&[Shoes], [cat].[cat].&[Music]}``) and turn it into a
    dimension filter, while NOT mistaking a full-level/children expansion
    (``[cat].[cat].[Level].Members``, ``.Children``, ``.AllMembers``) for a
    specific member. A bare ``.Members`` therefore still produces no filter and
    keeps returning the whole level. Off by default so WHERE-slicer extraction
    is byte-for-byte unchanged.

    B8 round-2 fix (deep-review Finding 4): member key references are
    parsed with the same grammar that ``mdx_execute`` uses to emit them
    (``src.dax.member_uname``). A path-qualified uname such as
    ``[Cal].[Cal].[Month].&[2025]&[4]`` filters the named level on its
    own key (month = 4) AND each ancestor level on its key (year = 2025).
    Previously only the FIRST ``&[key]`` was captured, so the year value
    was applied as a month filter.

    Returns mapping ``dim_name -> [member_caption, ...]``.
    """
    filters: dict[str, list[str]] = {}
    if not where_expr:
        return filters

    excluded, rest = _excluded_member_selection(
        where_expr, dim_names, hierarchy_level_dim_map or {}, hierarchy_default_dim_map or {},
    )
    if excluded is not None:
        filters = _mdx_extract_where_filters(
            rest, dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
            exclude_level_expansions=exclude_level_expansions,
            empty_set_is_filter=empty_set_is_filter,
            all_member_selects_scope=all_member_selects_scope,
            allow_correlated_tuples=allow_correlated_tuples,
        )
        entry = {"not_any": [
            [[dim, encode_member_key_token(key)] for dim, key in member] for member in excluded
        ]}
        filters.setdefault(_CORRELATED_FILTER_KEY, []).append(json.dumps(entry, ensure_ascii=False))
        return filters
    selection = parse_mdx_expression(where_expr)
    if empty_set_is_filter and not selection.has_error and (
        _empty_member_selection(tuple(selection.nodes))
        if any(node.kind == "op" and node.text in {"+", "-"} for node in selection.nodes)
        else any(_empty_member_selection((node,)) for node in selection.nodes)
    ):
        # An empty selection is a restriction, not the absence of one. Reuse
        # the existing false correlated predicate (Bug-11831).
        filters[_CORRELATED_FILTER_KEY] = [json.dumps({"any": []})]
    hierarchy_level_dim_map = hierarchy_level_dim_map or {}
    hierarchy_default_dim_map = hierarchy_default_dim_map or {}
    # Bug-10865: selections that one list per level cannot represent are kept
    # as per-member conditions; their member references are not flattened.
    correlated_spans: set[tuple[int, int]] = set()
    for alternatives, spans in _correlated_member_selections(
        where_expr, dim_names, hierarchy_level_dim_map, hierarchy_default_dim_map,
        "MDX member selection", all_member_selects_scope=all_member_selects_scope,
        allow_correlated_tuples=allow_correlated_tuples,
    ):
        if any(
            isinstance(key, CalculatedGroupKey)
            for alternative in alternatives
            for _, key in alternative
        ):
            continue
        correlated_spans.update(spans)
        wire_alternatives = [
            [[dim, encode_member_key_token(key)] for dim, key in alternative]
            for alternative in alternatives
        ]
        entry = json.dumps({"any": wire_alternatives}, ensure_ascii=False)
        filters.setdefault(_CORRELATED_FILTER_KEY, [])
        if entry not in filters[_CORRELATED_FILTER_KEY]:
            filters[_CORRELATED_FILTER_KEY].append(entry)
    # Bug-10924: the date range of an Excel Timeline.
    for range_entry in _member_value_date_range_entries(
        where_expr, dim_names, hierarchy_level_dim_map, hierarchy_default_dim_map,
    ):
        entry = json.dumps(range_entry)
        filters.setdefault(_CORRELATED_FILTER_KEY, [])
        if entry not in filters[_CORRELATED_FILTER_KEY]:
            filters[_CORRELATED_FILTER_KEY].append(entry)
    # Bug-5548: when reading an axis member set, a reference that is immediately
    # followed by a level/children expansion keyword is NOT an enumerated member
    # (it expands the whole level) and must not become a filter. The guard is
    # empty for the WHERE path so its behaviour is unchanged.
    _expansion_guard = (
        # MDX method names are case-insensitive (Codex review): match
        # Members/Children/AllMembers in any case so a lowercase `.members`
        # is not mis-read as an enumerated member and turned into a bogus filter.
        r'(?!\s*\.\s*(?i:Members|AllMembers|Children))'
        if exclude_level_expansions else ''
    )

    def _resolve_target(dim: str, hierarchy: str | None, level: str | None) -> str | None:
        resolved = _resolve_hierarchy_dimension_name(
            dim_name=dim,
            hierarchy_name=hierarchy,
            level_name=level,
            dim_names=dim_names,
            hierarchy_level_dim_map=hierarchy_level_dim_map,
            hierarchy_default_dim_map=hierarchy_default_dim_map,
        )
        if not resolved or resolved == "Measures":
            return None
        return resolved if resolved in dim_names else None

    identities: dict[str, set[tuple[type, Any]]] = {}

    def _add(target: str, member: Any) -> None:
        members = filters.setdefault(target, [])
        if target not in identities:
            identities[target] = {member_key_identity(m) for m in members}
        known = identities[target]
        identity = member_key_identity(member)
        if identity not in known:
            known.add(identity)
            members.append(member)

    def _level_dims_ordered(dim: str, hierarchy: str | None) -> list[str] | None:
        """Ordered (ancestor-first) level dims for the referenced hierarchy."""
        for hk in [(hierarchy or "").lower(), (dim or "").lower()]:
            if not hk:
                continue
            by_level = hierarchy_level_dim_map.get(hk)
            if by_level:
                # resolve_hierarchy_dimension_map inserts levels sorted by
                # ordinal, so dict order is ancestor-first.
                return list(by_level.values())
        return None

    def _add_ancestors(
        dim: str,
        hierarchy: str | None,
        target: str,
        keys: list[str],
        range_targets: set[str],
    ) -> None:
        """Apply the ancestor keys of a composite path to their level dims."""
        if len(keys) < 2:
            return
        dims_ordered = _level_dims_ordered(dim, hierarchy)
        if not dims_ordered or target not in dims_ordered:
            raise ValueError(
                f"Composite member path {keys} on '{target}' cannot be aligned "
                "to declared hierarchy levels; refusing the selection."
            )
        level_idx = dims_ordered.index(target)
        n_ancestors = len(keys) - 1
        if n_ancestors > level_idx:
            raise ValueError(
                f"Composite member path {keys} is deeper than the declared "
                f"levels above '{target}'; refusing the selection."
            )
        ancestor_dims = dims_ordered[level_idx - n_ancestors:level_idx]
        for a_dim, a_key in zip(ancestor_dims, keys[:-1]):
            if a_dim in dim_names and a_dim not in range_targets:
                _add(a_dim, a_key)

    # Bug-8721 (L18): the member references come from the MDX parser. Each
    # reference is read with the four member shapes below, in this order, and
    # a shape may match any run of the reference's segments (as the text
    # patterns these replace did): a range, then [D].[H].[L].<key path or
    # caption>, then [D].[H].<key path>, then [D].[H].[Member].
    # Only parser-owned StrTo contexts make a string body an MDX expression.
    # Ordinary quoted data must not create filters from text that resembles a
    # member unique name.
    refs = [
        r.node for r in expression_references(
            where_expr, include_single_quoted_bodies=False,
        )
        if r.node.kind == "ref"
        and (r.node.start, r.node.end) not in correlated_spans
    ]

    def _guard_ok(segs, end: int) -> bool:
        if not exclude_level_expansions or end >= len(segs):
            return True
        nxt = segs[end]
        return not (
            nxt.kind == "ident" and nxt.dotted
            and nxt.text.lower() in ("members", "allmembers", "children")
        )

    # Range expressions (Timeline slicers), single or path-qualified keys:
    # [Dim].[Hier].[Level].&[Start]:[Dim].[Hier].[Level].&[End]
    # [Dim].[Hier].[Level].&[2025]&[4]:[Dim].[Hier].[Level].&[2025]&[6]
    range_seen: set[str] = set()
    range_pairs = [
        pair for expr in embedded_expressions(
            where_expr, include_single_quoted_bodies=False,
        )
        for pair in _member_range_pairs(expr.nodes)
    ]
    for left, right in range_pairs:
        lm = _range_left_window(left.segments)
        rm = _keys_or_caption_window(right.segments, 0, need_names=3, greedy=True)
        if lm is None or rm is None:
            continue
        (l_names, l_keys_text, _), (_, r_keys_text, _) = lm, rm
        start_keys = parse_member_keys(l_keys_text)
        end_keys = parse_member_keys(r_keys_text)
        if not start_keys or not end_keys:
            continue
        start_key = start_keys[-1]
        end_key = end_keys[-1]
        target = _resolve_target(l_names[0].strip(), l_names[1].strip(), l_names[2].strip())
        if target is None and (len(start_keys) > 1 or len(end_keys) > 1):
            raise ValueError(
                "A composite member range uses an unresolved hierarchy level; "
                "refusing the range."
            )
        if target and not member_key_paths_equal(start_keys[:-1], end_keys[:-1]):
            # Bug-10866: the range crosses a parent period (November 2023 to
            # February 2024). It is a range over the level columns together.
            dims_ordered = _level_dims_ordered(
                l_names[0].strip(), l_names[1].strip(),
            )
            depth = len(start_keys)
            level_idx = (
                dims_ordered.index(target)
                if dims_ordered and target in dims_ordered else -1
            )
            if len(end_keys) != depth or level_idx + 1 < depth:
                raise ValueError(
                    f"Range endpoints {start_keys} : {end_keys} do not name "
                    "the same declared hierarchy levels, so the range between "
                    "them cannot be resolved. Use two members of one level."
                )
            range_dims = dims_ordered[level_idx + 1 - depth:level_idx + 1]
            if not all(name in dim_names for name in range_dims):
                raise ValueError(
                    f"Range endpoints {start_keys} : {end_keys} use hierarchy "
                    "levels that are not fields of this model."
                )
            entry = json.dumps({"range": {
                "dims": range_dims,
                "start": [encode_member_key_token(key) for key in start_keys],
                "end": [encode_member_key_token(key) for key in end_keys],
            }})
            filters.setdefault(_CORRELATED_FILTER_KEY, [])
            if entry not in filters[_CORRELATED_FILTER_KEY]:
                filters[_CORRELATED_FILTER_KEY].append(entry)
            range_seen.add(target)
        elif target:
            filters.setdefault(target, [])
            sentinel = (
                f"{_RANGE_PREFIX}{encode_member_key_token(start_key)}"
                f"{_RANGE_SEP}{encode_member_key_token(end_key)}"
            )
            if sentinel not in filters[target]:
                filters[target].append(sentinel)
            range_seen.add(target)
            _add_ancestors(
                l_names[0].strip(), l_names[1].strip(),
                target, start_keys, range_seen,
            )

    # [Dim].[Hierarchy].[Level].&[Member] / .&[k0]&[k1]... / .[Member]
    for ref in refs:
        for names, keys_text, _end in _segment_windows(
            ref.segments, need_names=3, tail="keys_or_caption", guard=_guard_ok,
        ):
            keys = parse_member_keys(keys_text)
            if not keys:
                continue
            member = keys[-1]
            target = _resolve_target(names[0].strip(), names[1].strip(), names[2].strip())
            if len(keys) > 1 and target is None:
                raise ValueError(
                    f"Composite member path {keys} uses an unresolved "
                    "hierarchy level; refusing the selection."
                )
            if target and target not in range_seen:
                _add(target, member)
                if not isinstance(member, CalculatedGroupKey):
                    _add_ancestors(
                        names[0].strip(), names[1].strip(), target, keys, range_seen,
                    )

    # [Dim].[Hierarchy].&[Member] / .&[k0]&[k1]...
    # (an escape-aware key path — a key containing the SSAS ``]]`` escape is
    # read whole, Bug-1052.)
    for ref in refs:
        for names, keys_text, _end in _segment_windows(
            ref.segments, need_names=2, tail="key_path", guard=_guard_ok,
        ):
            keys = parse_member_keys(keys_text)
            if not keys:
                continue
            member = keys[-1]
            dim_part = names[0].strip()
            hier_part = names[1].strip()
            if len(keys) > 1:
                # No explicit level: the path runs from the root level, so the
                # named member sits at level index len(keys) - 1.
                dims_ordered = _level_dims_ordered(dim_part, hier_part)
                if not dims_ordered or len(keys) > len(dims_ordered):
                    raise ValueError(
                        f"Composite member path {keys} cannot be aligned to "
                        "the declared hierarchy levels; refusing the selection."
                    )
                if dims_ordered:
                    target = dims_ordered[len(keys) - 1]
                    if target in dim_names and target not in range_seen:
                        _add(target, member)
                        if not isinstance(member, CalculatedGroupKey):
                            for a_dim, a_key in zip(dims_ordered[: len(keys) - 1], keys[:-1]):
                                if a_dim in dim_names and a_dim not in range_seen:
                                    _add(a_dim, a_key)
                    continue
            target = _resolve_target(dim_part, hier_part, None)
            if target and target not in range_seen:
                _add(target, member)

    # [Dim].[Hierarchy].[Member]
    for ref in refs:
        for names, _keys_text, _end in _segment_windows(
            ref.segments, need_names=3, tail="member_end", guard=_guard_ok,
        ):
            uname = ".".join("[" + n.replace("]", "]]") + "]" for n in names)
            _hier, _level, grammar, key_path = parse_member_uname(uname)
            if grammar in {"invalid", "all", "measure"} or not key_path:
                continue
            member = key_path[-1]
            target = _resolve_target(names[0].strip(), names[1].strip(), None)
            if target:
                _add(target, member)

    return filters


def _plain_name(seg) -> bool:
    """A non-empty ``[name]`` segment (``]]`` in it already reads as ``]``)."""
    return seg.kind == "name" and bool(seg.text)


def _bracket_text(seg) -> str:
    body = seg.text.replace("]", "]]")
    return ("&" if seg.kind == "key" else "") + f"[{body}]"


def _keys_or_caption_window(segs, i: int, *, need_names: int, greedy: bool):
    """``need_names`` plain names from ``segs[i]``, then a key or caption and any
    directly chained keys (``&[a]&[b]``). Returns ``(names, tail_text, end)``."""
    j = i + need_names
    if j >= len(segs):
        return None
    if not all(_plain_name(segs[k]) for k in range(i, j)):
        return None
    if not all(segs[k].dotted for k in range(i + 1, j)):
        return None
    head = segs[j]
    if not head.dotted or head.kind not in ("key", "name") or not head.text:
        return None
    end = j + 1
    while greedy and end < len(segs) and segs[end].kind == "key" and not segs[end].dotted:
        end += 1
    tail = "".join(_bracket_text(segs[k]) for k in range(j, end))
    return [segs[k].text for k in range(i, j)], tail, end


def _segment_windows(
    segs,
    *,
    need_names: int,
    tail: str,
    guard,
    greedy: bool = True,
    include_start: bool = False,
):
    """Every non-overlapping run of *segs* (left to right) that has a member shape.

    ``tail`` is ``keys_or_caption`` (``.<key path or caption>``), ``key_path``
    (``.&[k]...``) or ``member_end`` (nothing more after the names except a
    directly chained ``&[k]``). ``guard(segs, end)`` may veto a run; a key path
    then gives back trailing keys before the run is abandoned.
    """
    out = []
    i = 0
    while i < len(segs):
        found = None
        if tail == "member_end":
            j = i + need_names
            if (
                j <= len(segs)
                and all(_plain_name(segs[k]) for k in range(i, j))
                and all(segs[k].dotted for k in range(i + 1, j))
                and not (j < len(segs) and segs[j].dotted and segs[j].kind in ("name", "key"))
                and guard(segs, j)
            ):
                found = ([segs[k].text for k in range(i, j)], "", j)
        else:
            win = _keys_or_caption_window(
                segs, i, need_names=need_names, greedy=greedy,
            )
            if win is not None and tail == "key_path" and segs[i + need_names].kind != "key":
                win = None
            if win is not None:
                names, _text, end = win
                first_tail = i + need_names
                while end > first_tail:
                    if guard(segs, end):
                        text = "".join(_bracket_text(segs[k]) for k in range(first_tail, end))
                        found = (names, text, end)
                        break
                    if end - 1 > first_tail and segs[end - 1].kind == "key" and not segs[end - 1].dotted:
                        end -= 1
                        continue
                    break
        if found is not None:
            out.append((i, *found) if include_start else found)
            i = found[2]
        else:
            i += 1
    return out


def _range_left_window(segs):
    """The ``[D].[H].[L].<key path or caption>`` run that ENDS a range's left side."""
    for i in range(len(segs)):
        win = _keys_or_caption_window(segs, i, need_names=3, greedy=True)
        if win is not None and win[2] == len(segs):
            return win
    return None


def _member_range_pairs(nodes):
    """``(left, right)`` reference pairs written ``left : right``, at any depth."""
    pairs = []
    for i, node in enumerate(nodes):
        if (
            node.kind == "colon" and 0 < i < len(nodes) - 1
            and nodes[i - 1].kind == "ref" and nodes[i + 1].kind == "ref"
        ):
            pairs.append((nodes[i - 1], nodes[i + 1]))
        if node.items:
            pairs.extend(_member_range_pairs(node.items))
    return pairs
