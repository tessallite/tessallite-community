"""MDX construct validators — reject patterns we cannot translate to SQL."""
from __future__ import annotations

from collections.abc import Sequence

from shared.semantic.mdx_named_set_references import named_set_reference_name
from src.dax.mdx_statement_sets import normalize_set_name
from src.dax.mdx_value_filter_sets import aliased_set_argument
from src.dax.ts_mdx_parser import (
    MdxNode,
    MdxReference,
    embedded_expressions,
    parse_mdx,
    statement_axis_nodes,
    statement_expression_nodes,
)

_MEMBER_STRING_FUNCTIONS = frozenset({"strtomember", "strtotuple", "strtovalue"})

_UNSUPPORTED_MDX_FUNCTIONS = frozenset(
    {"except", "intersect", "order", "filter", "topcount", "bottomcount", "descendants"}
)

# Bug-12844: the functions an axis, slicer or subselect translator consumes. The
# translators read hierarchies and members from inside any call, so a function
# they do not know would be dropped and its set answered without it (every city
# for Exists, three years for LastPeriods(2, ...)). Any other name is refused.
# Calls on the deny-list above keep their own conditions and messages.
_TRANSLATED_MDX_FUNCTIONS = frozenset({
    # set algebra and wrappers
    "crossjoin", "union", "except", "intersect", "hierarchize",
    "addcalculatedmembers", "distinct", "nonempty", "subset", "head", "tail",
    "item", "count", "iif", "generate", "ascendants",
    # Excel filters, Top 10 and drill
    "filter", "topcount", "bottomcount", "left", "right", "instr", "ucase",
    "cdate", "isempty",
    "coalesceempty", "drilldownlevel", "drilldownmember",
    # member navigation and properties written with arguments
    "lag", "lead", "properties", "levels",
    # logical operators written before a bracket parse as calls
    "and", "or", "not", "xor",
    # slicer functions with their own translation
    "aggregate", "strtoset", "strtomember", "strtotuple",
    "kpivalue", "kpigoal", "kpistatus", "kpitrend", "kpiweight",
})


def _is_range_left_end(node: MdxNode) -> bool:
    """``[Dim].[Hier](.[Level]).<key path or caption>`` ending a reference.

    B8 round-3 (Bug-1051): a composite key path ``&[k0]&[k1]`` is a key path
    like a single key, so every key shape is covered.
    """
    if node.kind != "ref":
        return False
    kinds = [s.kind for s in node.segments]
    keys = 0
    while keys < len(kinds) and kinds[len(kinds) - 1 - keys] == "key":
        keys += 1
    head = kinds[: len(kinds) - keys]
    if keys:
        return len(head) >= 2 and head[-2:] == ["name", "name"]
    return len(head) >= 3 and head[-3:] == ["name", "name", "name"]


def _is_range_right_end(node: MdxNode) -> bool:
    """A reference starting ``[Dim].[Hier].`` then a level, key or caption."""
    if node.kind != "ref" or len(node.segments) < 3:
        return False
    kinds = [s.kind for s in node.segments]
    return kinds[:2] == ["name", "name"] and kinds[2] in ("name", "key")


def _has_member_range(nodes) -> bool:
    for i, node in enumerate(nodes):
        if (
            node.kind == "colon" and 0 < i < len(nodes) - 1
            and _is_range_left_end(nodes[i - 1]) and _is_range_right_end(nodes[i + 1])
        ):
            return True
        if node.items and _has_member_range(node.items):
            return True
    return False


def _called_function_names(parsed, bare: bool | None = None) -> list[str]:
    """Names of every function called in *parsed*, in text order.

    A call written as a member method (``[x].Filter(...)``, not MDX) counts as a
    call of that name, so it is refused rather than ignored. When the text does
    not parse, a bare occurrence of a name counts too (fail closed); ``bare``
    False reads only the calls.
    """
    names: list[str] = []
    bare = parsed.has_error if bare is None else bare

    def _visit(level) -> None:
        for i, node in enumerate(level):
            if node.kind == "call" or (bare and node.kind == "name"):
                names.append(node.name)
            elif (
                node.kind == "ref" and node.segments and node.segments[-1].kind == "ident"
                and i + 1 < len(level) and level[i + 1].kind == "group"
            ):
                names.append(node.segments[-1].text)
            if node.items:
                _visit(node.items)

    _visit(parsed.nodes)
    return names


def _leaves_members_out_with_minus(nodes: Sequence[MdxNode], *, in_set: bool = True) -> bool:
    """Whether a minus sign between or before sets takes members away.

    ``-{...}`` as the second set of ``DrilldownMember`` is the one place where
    it is read (Excel closes an item with it). A minus between numbers is not
    a set operation.
    """
    def is_set(node: MdxNode | None) -> bool:
        while node is not None and node.kind == "group" and len(node.items) == 1:
            node = node.items[0]
        return node is not None and (node.kind == "set" or (
            node.kind == "ref" and node.segments[-1].kind == "ident"
            and node.segments[-1].text.casefold() in {"members", "allmembers", "children"}
        ))

    for index, node in enumerate(nodes):
        if node.kind == "op" and node.text == "-":
            before = nodes[index - 1] if index else None
            after = nodes[index + 1] if index + 1 < len(nodes) else None
            leading = before is None or before.kind == "comma"
            if is_set(before) or is_set(after) or (
                in_set and leading and after is not None and after.kind == "ref"
                and after.segments[0].text.casefold() != "measures"
            ):
                return True
            continue
        items = node.items
        if node.kind == "call" and node.name.casefold() == "drilldownmember":
            items = [item for position, arg in enumerate(node.args()) if position != 1 for item in arg]
        if _leaves_members_out_with_minus(items, in_set=node.kind in {"set", "group"}):
            return True
    return False


def check_unsupported_mdx_constructs(
    expr: str,
    label: str,
    *,
    allow_range: bool = False,
    allow_topn: bool = False,
    allow_filter: bool = False,
    allow_minus: bool = False,
) -> None:
    """Raise ValueError if *expr* contains MDX set functions we cannot translate.

    *allow_minus* is for a caller that checks the outer expression itself later.
    """
    if not expr:
        return
    # Bug-8721 (L18): calls and ranges are read from the MDX parser, so a
    # function name inside a [bracketed name], a "literal" or a comment (a field
    # called [Sales Filter (net)], Bug-8957) is never a call. When the text does
    # not parse, a bare occurrence of a listed name also counts (fail closed).
    expressions = embedded_expressions(
        expr,
        include_single_quoted_bodies=False,
        require_valid_embedded=True,
    )
    for expression_index, parsed in enumerate(expressions):
        # A caller's allow_* flag applies only to the outer expression it has
        # already extracted for translation. Operations hidden inside an owned
        # StrTo* string have not been consumed and must remain fail-closed.
        is_outer = expression_index == 0
        # Every call must be one the translators read, also in text that does
        # not parse (a bare name there is not a call; PBI-R1-F08).
        for func_name in _called_function_names(parsed, bare=False):
            fn_lower = func_name.lower()
            if fn_lower not in _TRANSLATED_MDX_FUNCTIONS and fn_lower not in _UNSUPPORTED_MDX_FUNCTIONS:
                raise ValueError(
                    f"Unsupported MDX function '{func_name}()' in {label}. "
                    f"Tessallite does not translate this function, so it is "
                    f"refused rather than answered without it."
                )
        for func_name in _called_function_names(parsed):
            fn_lower = func_name.lower()
            if fn_lower not in _UNSUPPORTED_MDX_FUNCTIONS:
                continue
            if is_outer and fn_lower == "filter" and allow_filter:
                continue
            if is_outer and fn_lower in ("topcount", "bottomcount") and allow_topn:
                # The caller verified the single supported Top-N shape was
                # extracted and will be translated to ORDER BY ... LIMIT; only
                # an allowed, consumed Top-N reaches here (F-002-05).
                continue
            if fn_lower == "order":
                # F-002-17: Order() commonly arrives from an Excel "Sort by value"
                # action. It is rejected (rather than silently dropped) because
                # ignoring the sort would change the row order — and, combined
                # with a Top-N/MAXROWS limit, the actual rows returned. Give an
                # actionable message so the user knows the DATA is fine and only
                # the server-side sort is unsupported, instead of a bare "cannot
                # translate" fault.
                raise ValueError(
                    f"MDX Order() in {label} is not supported for server-side "
                    f"sorting. The underlying values are correct; sort the result "
                    f"in your BI client instead. (Server-side Order() is rejected "
                    f"rather than ignored so the row order — and any Top-N limit — "
                    f"is never silently changed.)"
                )
            raise ValueError(
                f"Unsupported MDX function '{func_name}()' in {label}. "
                f"This function's semantics cannot be translated to SQL; "
                f"the query would return incorrect results."
            )
        if not (is_outer and allow_minus) and _leaves_members_out_with_minus(parsed.nodes):
            raise ValueError(
                f"Members are left out with a minus sign in {label}. Tessallite "
                f"does not read this form; list the members to show instead."
            )
        if (not (is_outer and allow_range)) and _has_member_range(parsed.nodes):
            raise ValueError(
                f"Unsupported MDX member range operator ':' in {label}. "
                f"Range expressions cannot be translated to SQL; "
                f"the query would return incorrect results."
            )


def _bare_set_name(node: MdxNode, *, set_element: bool) -> str | None:
    """The name *node* is when it stands alone where a set is expected.

    ``[Name]`` (one bracketed segment) can only name a set or a dimension.
    An unbracketed word counts only as an axis or as an element of ``{...}``;
    as a function argument it may be a flag (``ALL``, ``DESC``).
    """
    if node.kind == "ref" and named_set_reference_name(MdxReference(node)) is not None:
        return node.segments[0].text
    if set_element and node.kind == "name":
        return node.text
    return None


def unknown_axis_set_names(statement: str, known_names: set[str]) -> list[str]:
    """Names written on an axis as a set that are not in *known_names*.

    Called after the saved sets of the model and the sets the statement
    declares have been written out as their members, so a name still standing
    alone on an axis is neither. *known_names* (case-folded) holds what a
    single name may otherwise be: a dimension or hierarchy of the model.
    """
    unknown: list[str] = []

    def _check(node: MdxNode, *, set_element: bool) -> None:
        name = _bare_set_name(node, set_element=set_element)
        if name is not None:
            if name.casefold() not in known_names and name not in unknown:
                unknown.append(name)
            return
        for item in node.items:
            _check(item, set_element=node.kind == "set")

    for axis_node in statement_axis_nodes(statement) or ():
        _check(axis_node, set_element=True)
    return unknown


def named_set_reference_candidates(statement: str) -> set[str]:
    """Standalone expression names that a deployed saved set could supply."""
    nodes = [node for root in statement_expression_nodes(statement) or () for node in root.walk()]
    # A member, tuple or value string addresses a member, never a set: a bare
    # caption such as StrToMember("Fee Income Goal") is not a saved-set name.
    member_strings = [
        (arg[0].start, arg[0].end) for node in nodes
        if node.kind == "call" and node.name.casefold() in _MEMBER_STRING_FUNCTIONS
        for arg in node.args()[:1] if len(arg) == 1 and arg[0].kind == "string"
    ]
    candidates = {
        name for node in nodes
        if not any(start <= node.start and node.end <= end for start, end in member_strings)
        and (name := named_set_reference_name(MdxReference(node)))
    }
    if not candidates:
        return set()

    # Excel can also declare transient sets in WITH and in inline Top N filters.
    local_names: set[str] = set()
    parsed = parse_mdx(statement)
    while parsed is not None:
        local_names.update(normalize_set_name(entry.name) for entry in (*parsed.with_sets, *parsed.with_members))
        parsed = parsed.subselect
    for node in nodes:
        if node.kind == "call" and node.name.casefold() in {"generate", "drilldownlevel"}:
            alias = aliased_set_argument(node.args()[0])
            if alias is not None:
                local_names.add(normalize_set_name(alias[1]))
    return {name for name in candidates if name.casefold() not in local_names}
