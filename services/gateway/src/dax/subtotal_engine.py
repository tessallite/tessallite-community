"""
Subtotal engine for multi-grain hierarchy expansion in XMLA Execute.

Detects when Excel requests hierarchy member expansion (.MEMBERS),
generates SQL queries at each hierarchy grain level, and merges
results with correct aggregation per measure type.

A semi-additive measure is sent to the query-router bare at every grain;
the router applies its period rule there (Bug-10617).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from shared.connector_qualify import quote_identifier
from shared.aggregate_quantiles import aggregate_sql
from shared.schemas.measure_kinds import default_aggregation, effective_is_additive
from shared.typed_member_ref import decode_member_source_value
from src.dax.member_uname import (
    escape_mdx_bracket,
    first_bracket_body,
    is_all_member_token,
    member_key_identity,
    member_key_paths_equal,
    member_uname_has_typed_key,
    member_uname_typed_key_mask,
    parse_member_uname,
    resolve_legacy_member_key_path,
)


# Bug-10617: aggregate tag for a semi-additive measure (closing / opening
# balance, min / max / average over time). The gateway sends such a measure
# BARE, so the query-router applies the measure's period rule over per-date
# totals at exactly the grain each query asks for (Bug-10610). Wrapping it in
# SUM made the router add balances across dates, and re-deriving subtotals and
# totals from those cells here disagreed with the router.
SEMI_ADDITIVE_AGG = "SEMI_ADDITIVE"


def gateway_measure_agg(m_meta: dict[str, Any]) -> str:
    """The aggregate the gateway renders *m_meta* with (upper case)."""
    if str(m_meta.get("semi_additive_behavior") or "").strip():
        return SEMI_ADDITIVE_AGG
    return default_aggregation(m_meta).upper()


def gateway_measure_is_additive(m_meta: dict[str, Any]) -> bool:
    """Use the model's additivity rule, with the MDX default of SUM."""
    return effective_is_additive(m_meta) is not False


SUBTOTAL_LEVEL_KEY = "_subtotal_level"
SUBTOTAL_GRAIN_KEY = "_subtotal_grain"

# Shared by detect_subtotal_hierarchies and detect_flat_attribute_rollups:
# matches [Dim].[Hier], optionally followed by an explicit [(All)] level
# qualifier, followed by .Members / .MEMBERS / .AllMembers -- but NOT when
# followed by any OTHER bracketed segment (a level-scoped or member-scoped
# request, which must not be read as a full-hierarchy/full-attribute
# expansion). See detect_subtotal_hierarchies's docstring (Bug-9766,
# Bug-6892) for why the (All) qualifier must be consumed here rather than
# excluded by the trailing negative lookahead.
# Bug-9777: ``DrilldownLevel({[Dim].[Hier].[All]})`` -- the shape Excel sends
# once it knows the hierarchy HAS an All member (i.e. once MDSCHEMA_HIERARCHIES
# advertises ALL_MEMBER, which it did not before Bug-9772). Per SSAS,
# DrilldownLevel returns the argument set PLUS the children of its lowest level,
# so an All-member argument means "the All row AND its children" -- an explicit,
# unambiguous request for the rollup row. Unlike the bare ``.Members`` shape this
# CANNOT be confused with ordinary field enumeration, because the client had to
# name the All member to write it.
# Bug-9857: Excel's "Expand Entire Field" sends a target level in a separate
# call argument. It drills only the members in the argument set that lie at
# that level.
# Excel also wraps some base sets in a second pair of braces.

# Bug-9777: set-RESTRICTING functions. A DrilldownLevel nested inside one of
# these no longer describes the whole member set, so a grand total computed over
# the unrestricted dimension would not be the total of the rows actually shown.
# Live proof: DrilldownMember(DrilldownLevel({[a].[a].[All]}), {[a].[a].[CREDIT]})
# rendered an All row carrying 36,179,774.10 -- CREDIT's value -- while the true
# grand total is 180,720,566.17. Detection is therefore SKIPPED for these shapes
# and falls back to the `.Members` rule, which yields no rollup: a MISSING All
# row is a display gap, a WRONG All row is a wrong number reported to the user.
# CrossJoin is deliberately absent -- it combines dimensions, it does not
# restrict members, and it is the shape a nested PivotTable actually sends.
_SET_RESTRICTING_FUNCTIONS = frozenset({
    "drilldownmember", "drillupmember", "drilluplevel", "filter",
    "topcount", "bottomcount", "toppercent", "bottompercent",
    "topsum", "bottomsum", "head", "tail", "subset", "except",
    "intersect",
})


def _has_set_restricting_call(axis_expr: str, *, besides: frozenset[str] = frozenset()) -> bool:
    """Whether parsed MDX calls restrict the axis member set.

    String contents count only when an MDX function owns them (for example,
    ``StrToSet``). Parse or embedded-body errors fail closed because the
    caller cannot prove that rollup rows match the displayed member set.
    """
    if not axis_expr:
        return False
    from src.dax.ts_mdx_parser import embedded_expressions, parse_mdx_expression

    parsed = parse_mdx_expression(axis_expr)
    if parsed.has_error:
        return True
    try:
        expressions = embedded_expressions(
            axis_expr,
            include_single_quoted_bodies=False,
            require_valid_embedded=True,
            rebase_spans=True,
        )
    except ValueError:
        return True
    return any(
        node.kind == "call" and node.name.casefold() in _SET_RESTRICTING_FUNCTIONS - besides
        for expression in expressions
        for root in expression.nodes
        for node in root.walk()
    )

_WIRE_HIERARCHY_OWNER_DIMS = frozenset({"hierarchies", "dimensions"})


def _hierarchy_drilldown_all_lookup_key(
    dim_part: str,
    hier_part: str,
    standalone_attribute_names: set[str],
) -> str | None:
    """Hierarchy key for ``DrilldownLevel({[…].[…].[All]})`` detection/rewrite.

    Accepts internal self-named hierarchies ``[H].[H]`` and wire names
    ``[Hierarchies].[H]`` / ``[Dimensions].[H]`` (Bug-9764 Excel Year drag).
    Flat attributes ``[a].[a]`` stay on ``detect_flat_attribute_rollups``.
    """
    dim_l = dim_part.strip().lower()
    hier_l = hier_part.strip().lower()
    names_lower = {n.lower() for n in standalone_attribute_names}
    if dim_l in names_lower:
        return hier_l if dim_l == hier_l else None
    if dim_l in _WIRE_HIERARCHY_OWNER_DIMS:
        return hier_l
    if dim_l == hier_l:
        return hier_l
    return None


def select_detail_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return only the DETAIL (leaf-grain) rows of a merged result set.

    Bug-8323 / Bug-8379 — one definition of the detail-grain invariant.

    When a pivot requests hierarchy subtotals, ``merge_grain_results`` returns a
    MERGED row list: leaf rows tagged ``SUBTOTAL_LEVEL_KEY == "detail"`` plus
    subtotal / grand-total rows tagged with their grain level. A subtotal row
    carries ``None`` in every dimension column finer than its own grain, so any
    consumer that derives a *grain-sensitive* artefact from it — a
    denominator/aggregate re-query partition key, a Top-N survivor predicate, a
    custom-group member match, a Show-Values-As peer set — reads that ``None``
    as a real "(blank)" member and produces a spurious or contaminated result.

    Every such consumer previously re-implemented the same one-line filter, and
    the copies drifted (``plan_denominator_requeried`` was left out of the
    Bug-8323 fix and stayed exposed as Bug-8379). This helper is the single
    home for the rule: a row with no ``SUBTOTAL_LEVEL_KEY`` at all is a detail
    row, so this is a no-op on a flat (non-subtotal) pivot.
    """
    return [r for r in rows if r.get(SUBTOTAL_LEVEL_KEY, "detail") == "detail"]


def select_non_detail_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Complement of :func:`select_detail_rows` — subtotal / grand-total rows."""
    return [r for r in rows if r.get(SUBTOTAL_LEVEL_KEY, "detail") != "detail"]


@dataclass
class SubtotalLevel:
    """One level of a subtotal hierarchy."""
    name: str
    ordinal: int
    dim_name: str
    time_unit: str | None = None


@dataclass
class SubtotalHierarchy:
    """A hierarchy on an MDX axis that requires subtotal generation."""
    hierarchy_name: str
    mdx_dim_name: str
    mdx_hier_name: str
    levels: list[SubtotalLevel]
    axis: int = 1
    is_flat_attribute_rollup: bool = False
    # Bug-9857: False when the client's set never contained the All member
    # (Excel's ``DrilldownLevel({[H].[H].[Year].Members}, [H].[H].[Year])``):
    # the rollup levels are served, the grand grain is not queried or emitted.
    include_all: bool = True
    # Bug-9891: True when the client placed one LEVEL's ``.Members`` of a
    # defined hierarchy (``[Geography].[Geography].[City].Members``) next to
    # rollups on the other axis. The level chain is registered so the
    # coverage invariant sees the hierarchy and the detail query carries the
    # ancestor columns; no grain above the named level is queried or
    # emitted -- the client asked for that level only.
    leaf_only: bool = False
    # Bug-10961: True when the level was named by listing members of it by
    # key (``{[H].[H].[City].&[Berlin]}``) rather than as ``.Members``.
    named_members: bool = False
    # Index in ``levels`` of the highest level the client's set holds. The
    # levels above it are registered for the members' parents only: an expand
    # of ``[City].Members`` returns no countries (Bug-19610).
    first_served: int = 0
    # Keys of a fixed list in the order written, which its rows follow. Empty
    # when the statement asks for hierarchy order.
    listed_keys: tuple[str, ...] = ()

    @property
    def mdx_unique_name(self) -> str:
        return f"[{escape_mdx_bracket(self.mdx_dim_name)}].[{escape_mdx_bracket(self.mdx_hier_name)}]"


def dimension_in_row_grain(
    row: dict[str, Any], dimension: str, hierarchies: list[SubtotalHierarchy],
) -> bool:
    """Whether a row carries this coordinate, including a real NULL member.

    A missing or rolled-up coordinate is not a blank child. Per-hierarchy
    ordinals take precedence over the combined ordinal on multi-hierarchy rows.
    """
    return dimension in row and row_grain_requires_dimension(row, dimension, hierarchies)


def row_grain_requires_dimension(
    row: dict[str, Any], dimension: str, hierarchies: list[SubtotalHierarchy],
) -> bool:
    """Determine required keys from grain markers independently of row contents."""
    for hierarchy in hierarchies:
        leaf = hierarchy.levels[-1].ordinal if hierarchy.levels else 0
        grain = row.get(SUBTOTAL_GRAIN_PREFIX + hierarchy.hierarchy_name,
                        row.get(SUBTOTAL_GRAIN_KEY, leaf))
        if any(level.dim_name == dimension and level.ordinal > grain for level in hierarchy.levels):
            return False
    return True


class RollupGrainBudgetExceeded(Exception):
    """The requested rollup lattice exceeds the configured query budget (F4)."""

    def __init__(self, planned: int, budget: int, hierarchies: int):
        super().__init__(
            f"{planned} rollup grain queries planned for {hierarchies} "
            f"hierarchies; budget is {budget}"
        )
        self.planned = planned
        self.budget = budget
        self.hierarchies = hierarchies


@dataclass
class GrainQuery:
    """A SQL query at a specific grain level."""
    sql: str
    protocol: str
    grain_ordinal: int
    level_name: str
    dim_cols: list[str]
    grain_per_hierarchy: dict[str, int] | None = None


@dataclass
class GrainResult:
    """Result from executing a grain-level query."""
    query: GrainQuery
    columns: list[str]
    rows: list[dict[str, Any]]
    caption_columns: dict[str, str] | None = None


def normalize_grain_caption_columns(
    detail: GrainResult, subtotals: list[GrainResult],
) -> dict[str, str]:
    """Give independently allocated grain captions one merged result schema.

    Detail bindings take precedence. Every real key/measure column is reserved
    before any companion is allocated, and each grain's own declaration drives
    simultaneous renaming so a caption never overwrites another grain's key.
    """
    results = [detail, *subtotals]
    taken = {
        column.casefold() for result in results for column in result.columns
        if column not in (result.caption_columns or {}).values()
    }
    captions: dict[str, str] = {}
    for result in results:
        renames: dict[str, str] = {}
        for dimension, source in (result.caption_columns or {}).items():
            if source not in result.columns:
                continue
            if dimension not in captions:
                allocated = source
                suffix = 1
                while allocated.casefold() in taken:
                    suffix += 1
                    allocated = f"{source}_{suffix}"
                taken.add(allocated.casefold())
                captions[dimension] = allocated
            if source != captions[dimension]:
                renames[source] = captions[dimension]
        if renames:
            result.columns = [renames.get(column, column) for column in result.columns]
            result.query = replace(
                result.query,
                dim_cols=[renames.get(column, column) for column in result.query.dim_cols],
            )
            result.rows = [
                {renames.get(column, column): value for column, value in row.items()}
                for row in result.rows
            ]
        result.caption_columns = {
            dimension: captions[dimension] for dimension in result.caption_columns or {}
            if dimension in captions
        }
    # A companion present only in another grain still has a declared role in
    # the merged schema; merge owners otherwise use the detail column list.
    detail.columns.extend(column for column in captions.values() if column not in detail.columns)
    return captions


# Set functions that keep the elements of their first argument.
_SELECTING_CALLS = frozenset({"filter", "topcount", "bottomcount"})
_ELEMENT_KEEPING_CALLS = _SELECTING_CALLS | {
    "hierarchize", "addcalculatedmembers", "distinct", "drilldownlevel",
}


def selected_total_reference(axis_expr: str):
    """An All member named with the members a filter or ranking selects, or None.

    An axis with ``Filter``, ``TopCount`` or ``BottomCount`` plans no totals,
    so an All member inside such a call, or listed beside a call over its own
    hierarchy (``{[A].[A].[All], Filter(<set of A>, ...)}``), would be lost.
    ``DrilldownLevel`` outside the call is never reported: a PivotTable sends
    it for each field, also beside a list whose text holds the call.
    """
    from src.dax.ts_mdx_parser import parse_mdx_expression

    parsed = parse_mdx_expression(axis_expr or "")
    if parsed.has_error or not any(
        node.kind == "call" and node.name.casefold() in _SELECTING_CALLS for node in parsed.walk()
    ):
        return None
    totals: list = []
    ranged: set[str] = set()

    def visit(node, selected: bool) -> None:
        name = node.name.casefold() if node.kind == "call" else ""
        if node.kind == "ref" and len(node.segments) > 2:
            hierarchy = node.segments[1].text.casefold()
            token = node.segments[2]
            if token.kind == "name" and is_all_member_token(token.text) and (
                len(node.segments) == 3 or node.segments[3].text.casefold() in ("members", "allmembers")
            ):
                totals.append((node, hierarchy, selected))
            elif selected:
                ranged.add(hierarchy)
        elif node.kind in ("set", "group") or name in ("crossjoin", "union"):
            for item in node.items:
                visit(item, selected)
        elif name in _ELEMENT_KEEPING_CALLS and (selected or name != "drilldownlevel"):
            for item in node.args()[0]:
                visit(item, selected or name in _SELECTING_CALLS)

    for node in parsed.nodes:
        visit(node, False)
    return next(
        (node for node, hierarchy, selected in totals if selected or hierarchy in ranged), None,
    )


def _mdx_name_source_body(text: str, segment) -> str:
    """Return a parsed bracket-name body with its original escaping intact."""
    token = text[segment.start:segment.end]
    if token.startswith("[") and token.endswith("]"):
        return token[1:-1].strip()
    return segment.text.strip()


def _subtotal_member_references(
    axis_expr: str,
    *,
    include_named_levels: bool = False,
):
    """Parsed member-set refs, optionally including named-level sets."""
    if not axis_expr:
        return ()
    from src.dax.ts_mdx_parser import expression_references, parse_mdx_expression

    parsed = parse_mdx_expression(axis_expr)
    if parsed.has_error:
        return ()
    try:
        parsed_references = expression_references(
            axis_expr,
            include_single_quoted_bodies=False,
            require_valid_embedded=True,
        )
    except ValueError:
        return ()
    references = []
    for result in parsed_references:
        reference = result.node
        segments = reference.segments
        if (
            reference.kind != "ref"
            or len(segments) not in (3, 4)
            or segments[0].kind != "name"
            or segments[1].kind != "name"
            or segments[-1].kind != "ident"
            or segments[-1].text.casefold() not in {"members", "allmembers"}
        ):
            continue
        if len(segments) == 4:
            if segments[2].kind != "name":
                continue
            if not is_all_member_token(segments[2].text) and not include_named_levels:
                continue
        references.append(reference)
    return tuple(references)


def _single_set_reference(argument, *, max_wrappers: int | None = 2):
    """The member reference inside a singleton set argument, if present."""
    if len(argument) != 1 or argument[0].kind != "set":
        return None
    node = argument[0]
    wrappers = 0
    while node.kind == "set":
        wrappers += 1
        if max_wrappers is not None and wrappers > max_wrappers:
            return None
        if len(node.items) != 1:
            return None
        node = node.items[0]
    return node if node.kind == "ref" else None


def _is_all_reference(reference) -> bool:
    if reference is None:
        return False
    segments = reference.segments
    return (
        len(segments) == 3
        and segments[2].kind == "name"
        and is_all_member_token(segments[2].text)
    )


def drilled_all_hierarchy(node) -> tuple[tuple[str, str, bool], ...] | None:
    """The hierarchy path of ``DrilldownLevel({[D].[H].[All]})``, else None."""
    if node.kind != "call" or node.name.casefold() != "drilldownlevel":
        return None
    arguments = node.args()
    reference = _single_set_reference(arguments[0]) if arguments else None
    if not _is_all_reference(reference):
        return None
    target, supported = _drilldown_options(arguments)
    if target is not None or not supported:
        return None
    return tuple(
        (segment.kind, segment.text.casefold(), segment.dotted)
        for segment in reference.segments[:2]
    )


def _drilldown_nodes(source: str):
    from src.dax.ts_mdx_parser import embedded_expressions, parse_mdx_expression, statement_axis_nodes

    statement_nodes = statement_axis_nodes(source)
    if statement_nodes is not None:
        return statement_nodes
    expression = parse_mdx_expression(source)
    if expression.has_error:
        return None
    return tuple(
        node
        for parsed_expression in embedded_expressions(
            source,
            include_single_quoted_bodies=False,
            require_valid_embedded=True,
            rebase_spans=True,
        )
        for node in parsed_expression.nodes
    )


def _target_level(argument):
    if len(argument) != 1 or argument[0].kind != "ref":
        return None
    segments = argument[0].segments
    if len(segments) != 3 or any(segment.kind != "name" for segment in segments):
        return None
    return segments


def _is_argument(argument, kind: str, text: str) -> bool:
    return len(argument) == 1 and argument[0].kind == kind and argument[0].text.casefold() == text


def _drilldown_options(arguments):
    """Return the parsed level and whether the optional arguments are supported.

    After the level come the position of the hierarchy to expand and the flag
    INCLUDE_CALC_MEMBERS. The callers read sets of one hierarchy, so position 0
    is the only one there is, and it changes nothing (Bug-19595).
    """
    remaining = arguments[1:]
    target = _target_level(remaining[0]) if remaining and remaining[0] else None
    if target is not None:
        remaining = remaining[1:]
    options = [arg for arg in remaining if arg]
    if options and target is None and _is_argument(options[0], "number", "0"):
        options = options[1:]
    return target, not options or (
        len(options) == 1 and _is_argument(options[0], "name", "include_calc_members")
    )


def _refuse_drilldown_positions(statement: str) -> None:
    """Refuse a hierarchy position that a set of one hierarchy does not have."""
    if "drilldownlevel" not in statement.casefold():
        return
    for root in _drilldown_nodes(statement) or ():
        for call in root.walk():
            if call.kind != "call" or call.name.casefold() != "drilldownlevel":
                continue
            args = call.args()
            if not args or _single_set_reference(args[0]) is None or _drilldown_options(args)[1]:
                continue
            if any(len(arg) and arg[-1].kind == "number" for arg in args[1:]):
                raise ValueError(
                    "DrilldownLevel on one hierarchy accepts only position 0, and no position beside a level."
                )


def _flat_drills(text: str, attributes):
    """Resolve All-based drills against the admitted self-named attribute."""
    if not text or "drilldownlevel" not in text.casefold():
        return
    for root in _drilldown_nodes(text) or ():
        for call in root.walk():
            if call.kind != "call" or call.name.casefold() != "drilldownlevel":
                continue
            args = call.args()
            ref = _single_set_reference(args[0]) if args else None
            if not _is_all_reference(ref) or any(s.kind != "name" for s in ref.segments[:2]):
                continue
            owner, key = (s.text.strip().lower() for s in ref.segments[:2])
            if owner != key or key not in attributes:
                continue
            target, supported = _drilldown_options(args)
            if not supported:
                if len(args) > 1 and args[1] and target is None:
                    raise ValueError("Invalid DrilldownLevel target level.")
                continue
            if target is not None:
                dimension, hierarchy, level = (part.text.strip().lower() for part in target)
                if (dimension, hierarchy) != (owner, key) or (
                    not is_all_member_token(level) and level != key
                ):
                    raise ValueError("DrilldownLevel target is unavailable on this hierarchy.")
            yield call, ref, target


def rewrite_flat_drilldown_targets(statement: str, attribute_names: set[str]) -> str:
    """Normalize explicit targets before grouping and axis serialization."""
    _refuse_drilldown_positions(statement)
    attributes = {name.lower() for name in attribute_names}
    replacements = []
    for call, ref, target in _flat_drills(statement, attributes):
        if target is None:
            continue
        if is_all_member_token(target[2].text.strip()):
            # Retain the expansion and any INCLUDE_CALC_MEMBERS option.
            args = call.args()
            start = args[0][0].end if len(args) == 2 else target[0].start
            end = target[-1].end
            replacement = ""
        else:
            # All is not a data-level member. Use the existing singleton set path.
            start, end = call.start, call.end
            hierarchy = statement[ref.start:ref.segments[1].end]
            replacement = f"{{{hierarchy}.[(All)].Members}}"
        replacements.append((start, end, replacement))
    for start, end, replacement in sorted(replacements, reverse=True):
        statement = statement[:start] + replacement + statement[end:]
    return statement


def detect_subtotal_hierarchies(
    col_expr: str,
    row_expr: str,
    hierarchy_meta: list[dict[str, Any]],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    *,
    restricted: bool = False,
) -> list[SubtotalHierarchy]:
    """Detect MDX axes requesting full hierarchy member expansion.

    Reads parsed axis references for [Dim].[Hier].MEMBERS patterns.
    Level-specific patterns like [Dim].[Hier].[Level].MEMBERS
    do NOT trigger subtotals.

    Bug-9766: Excel's real PivotTable subtotal request is
    ``[Dim].[Hier].[(All)].Members`` -- an EXPLICIT ``(All)`` level
    qualifier, not the bare two-part form. Semantically this means the
    same thing as ``[Dim].[Hier].Members`` (a full-hierarchy expansion
    from the All level down, per this gateway's own established handling
    of ``.[(All)].Members`` elsewhere) and must trigger subtotal
    detection the same way. Before this fix, the level-scoped exclusion
    below (Bug-6892: ``[Dim].[Hier].[Year].Members`` must NOT trigger
    subtotals) treated the literal ``(All)`` bracket exactly like a real
    level name and excluded it too, so ``subtotal_hierarchies`` came back
    empty for every real Excel PivotTable subtotal request, the flat
    detail-only SQL was used with no rollup query, and every subtotal /
    grand-total row rendered as a label with a blank value. The parser
    recognizes the explicit ``.[(All)]`` segment, so it does not masquerade
    as a level name while genuine levels remain excluded.

    Scoped deliberately to genuine multi-level HIERARCHIES only (entries
    resolvable via ``hierarchy_level_dim_map``) -- a plain flat attribute
    dimension (e.g. ``account_type``) does NOT trigger subtotal detection
    here, even in its self-qualified ``[name].[name].[(All)].Members``
    form. See ``detect_flat_attribute_rollups`` below for that case, kept
    as a DELIBERATELY SEPARATE detector and result list. An earlier
    version of this fix folded flat attributes into THIS function's
    results and was reverted before shipping: doing so made
    ``bool(subtotal_hierarchies)`` -- which also gates the
    semi-additive/LAST_NON_EMPTY hidden-time-grain repair, the "no time
    dimension available" fail-loud guard, and empty-axis-member
    restoration in ``xmla_server.py`` -- true for queries that have
    nothing to do with time at all. A flat, non-time attribute has no
    temporal ordering, so it must never implicitly signal "this axis
    provides the LNE time key": the reverted version silently computed a
    naive SUM instead of the required LNE value, and silently skipped a
    fault that should have fired. Keeping detection separate lets callers
    combine the two result lists for query generation/merging (both
    produce the same ``SubtotalHierarchy`` shape and share the same,
    already-tested grain machinery) while keeping ``subtotal_hierarchies``
    itself -- the thing every LNE-related gate reads -- strictly
    hierarchy-only.

    Each returned SubtotalHierarchy carries ``axis`` (0=columns, 1=rows)
    so callers can build subtotal tuples on the correct XMLA axis.

    An axis with a set-restricting call plans no rollups. ``restricted``
    returns the expansions on those axes instead, so the caller can refuse
    a set it cannot answer level by level.
    """
    results: list[SubtotalHierarchy] = []
    seen: set[str] = set()

    for axis_idx, axis_expr in ((0, col_expr), (1, row_expr)):
        if _has_set_restricting_call(axis_expr) is not restricted:
            continue
        for reference in _subtotal_member_references(axis_expr):
            segments = reference.segments
            dim_part = segments[0].text.strip()
            hier_part = segments[1].text.strip()
            dim_key = segments[0].text.strip().lower()
            hier_key = segments[1].text.strip().lower()

            for hkey in [hier_key, dim_key]:
                if hkey in seen:
                    continue
                level_map = hierarchy_level_dim_map.get(hkey)
                if not level_map:
                    continue

                # Bug-6892: the two-part form is ambiguous. [Dim].[Hier].Members
                # is a whole-hierarchy expansion (subtotals), but Excel emits a
                # LEVEL-scoped request as [Hier].[Level].Members — same shape.
                # When the FIRST part resolved to the hierarchy and the second
                # part names one of its levels, the client asked for that level
                # only; treating it as a full expansion grouped the SQL by every
                # grain (a Year pivot came back at day grain — wrong numbers).
                if (
                    hkey == dim_key
                    and hier_key != dim_key
                    and hier_key in level_map
                ):
                    continue

                # Bug-7596: symmetric guard for when hkey == hier_part and
                # dim_part is a level of that hierarchy.
                if (
                    hkey == hier_key
                    and dim_key != hier_key
                    and dim_key in level_map
                ):
                    continue

                hier_def = None
                for h in hierarchy_meta:
                    if (h.get("name") or "").strip().lower() == hkey:
                        hier_def = h
                        break
                if not hier_def:
                    continue

                raw_levels = sorted(
                    hier_def.get("levels") or [],
                    key=lambda lv: int(lv.get("ordinal", 0)),
                )
                levels: list[SubtotalLevel] = []
                for lvl in raw_levels:
                    lname = (lvl.get("name") or "").strip()
                    dim_name = level_map.get(lname.lower())
                    if dim_name:
                        levels.append(SubtotalLevel(
                            name=lname,
                            ordinal=int(lvl.get("ordinal", 0)),
                            dim_name=dim_name,
                            time_unit=lvl.get("time_unit"),
                        ))

                if levels:
                    seen.add(hkey)
                    results.append(SubtotalHierarchy(
                        hierarchy_name=hier_def.get("name", ""),
                        mdx_dim_name=dim_part,
                        mdx_hier_name=hier_part,
                        levels=levels,
                        axis=axis_idx,
                    ))
                    break

    return results


def detect_flat_attribute_rollups(
    col_expr: str,
    row_expr: str,
    standalone_attribute_names: set[str],
) -> list[SubtotalHierarchy]:
    """Detect MDX axes requesting a rollup over a FLAT (non-hierarchy)
    attribute dimension -- Bug-9766's remaining scope after
    ``detect_subtotal_hierarchies`` was fixed for genuine hierarchies.

    Excel's real request shape for a flat attribute (e.g. ``account_type``)
    dragged into Rows with subtotals on is the same self-qualified
    ``[name].[name].[(All)].Members`` / ``[name].[name].Members`` form a
    genuine hierarchy uses -- but ``account_type`` has no entry in
    ``hierarchy_level_dim_map`` (that map is built only from real
    multi-level ``HierarchyDefinition`` objects), so
    ``detect_subtotal_hierarchies`` correctly never matches it. This is a
    DELIBERATELY SEPARATE function, not a fallback branch bolted onto that
    one -- see its docstring for why: folding both cases into one result
    list made that list's truthiness silently gate LAST_NON_EMPTY safety
    logic that has nothing to do with a flat, non-time attribute.

    ``standalone_attribute_names`` MUST be derived the same way the
    Discover/catalogue surface classifies a dimension as a standalone
    attribute (``cube_model.build_cube_dimensions`` +
    ``cube_model.is_standalone_attribute``), not a raw dimension-name set.
    A raw set would also match a multi-level hierarchy's own level-backing
    column (e.g. ``business_date_calendar_year``) -- already excluded from
    the catalogue by Bug-6890's dedup because it duplicates a level the
    parent hierarchy already exposes -- and incorrectly offer it as an
    independently rollup-able attribute.

    Returns the SAME ``SubtotalHierarchy`` shape ``detect_subtotal_hierarchies``
    does (here always a single synthetic level named after the attribute
    itself: detail = the attribute's own column, All = the grand total) so
    the caller can feed both result lists through the existing, tested
    single-/multi-level grain-query and merge machinery
    (``build_subtotal_queries`` / ``build_multi_subtotal_queries`` /
    ``merge_grain_results`` / ``merge_multi_hierarchy_results``) for QUERY
    GENERATION and RESULT MERGING -- while keeping this list OUT of
    whatever variable a caller's LAST_NON_EMPTY gating reads. The caller is
    responsible for explicitly refusing (not silently executing) any query
    that combines a non-empty result here with a LAST_NON_EMPTY/semi-additive
    measure request, since this function only knows about requested axis
    grains, not the model's temporal metadata or which measures are
    involved.

    A LONE flat attribute on an axis (nothing else CrossJoin'd alongside
    it) does NOT trigger detection here, even though it uses the identical
    ``.Members`` / ``.[(All)].Members`` shape a genuine subtotal request
    does. Unlike a real hierarchy -- whose ``.Members`` unambiguously means
    "expand every level" because the modeller defined more than one level
    -- a flat attribute has only ONE level, and Excel sends this exact
    same shape whether or not the user wants a rollup: it is also just how
    Excel populates an ordinary single-field PivotTable axis, so a lone
    ``{[Product].[Product].Members}`` axis is an ordinary flat pivot, not a
    rollup request.
    The unambiguous signal -- confirmed against the real, DEBUG-log-
    captured Excel MDX for the reported bug -- is a CrossJoin of two or
    more dimensions on the SAME axis. (``[(All)].Members`` sets never reach
    this detector unrestricted: since Bug-9776 they are the All member alone
    and ``strip_all_level_sets`` removes them, also when cross-joined.)

    SECOND TRIGGER (Bug-9777): ``DrilldownLevel({[d].[d].[All]})``. This
    shape became reachable only after Bug-9772 started advertising
    ``ALL_MEMBER``; before that Excel did not believe an All member existed
    and never asked to drill one. It is exempt from the two-dimension rule
    because it is not ambiguous in the first place -- the client had to NAME
    the All member to write it, which a plain field enumeration never does.
    Per the SSAS definition of ``DrilldownLevel`` (the argument set PLUS the
    children of its lowest level) the All member is a requested part of the
    result, not an artefact. Detecting it is what puts the grand-total row
    back on a single drilled-down field. An explicit data-level target
    leaves the All-only input unchanged and requests no rollup.

    Both triggers feed the SAME coverage rule enforced in the body: whatever
    causes an axis to roll up, EVERY dimension on that axis must end up in
    the returned list. See the comment on ``min_dims_for_rollup``.
    """
    results: list[SubtotalHierarchy] = []
    seen: set[str] = set()
    attribute_names = {n.lower(): n for n in standalone_attribute_names}

    for axis_idx, axis_expr in ((0, col_expr), (1, row_expr)):
        # Bug-9777: an explicit DrilldownLevel on the All member is a rollup
        # request on its OWN, with no 2+-dimension requirement. The count rule
        # below exists only because a bare `.Members` is ambiguous with ordinary
        # field enumeration; naming the All member removes that ambiguity, so a
        # single drilled-down field must still get its All row and grand total.
        drilled_on_axis: set[str] = set()
        # A restricted axis gets no All row rather than a wrong one. Checked
        # per axis, since a restriction on ROWS says nothing about COLUMNS.
        if _has_set_restricting_call(axis_expr):
            continue
        for _, reference, target in _flat_drills(axis_expr, attribute_names):
            if target is not None and not is_all_member_token(target[2].text.strip()):
                continue
            segments = reference.segments
            dim_part = segments[0].text.strip()
            hier_part = segments[1].text.strip()
            key = segments[0].text.strip().lower()
            drilled_on_axis.add(key)
            if key in seen:
                continue
            seen.add(key)
            results.append(SubtotalHierarchy(
                hierarchy_name=attribute_names[key],
                mdx_dim_name=dim_part,
                mdx_hier_name=hier_part,
                levels=[SubtotalLevel(name=attribute_names[key], ordinal=0, dim_name=attribute_names[key])],
                axis=axis_idx,
                is_flat_attribute_rollup=True,
            ))

        axis_matches = _subtotal_member_references(axis_expr)
        distinct_dims_on_axis = {
            reference.segments[0].text.strip().lower()
            for reference in axis_matches
        }
        # COVERAGE INVARIANT (Bug-9777): the rollup set must name EVERY
        # dimension on the axis. The grain queries built from it GROUP BY only
        # the rollup dimensions, and the merge keys the result rows on them, so
        # a rollup set covering a SUBSET of the axis silently drops the
        # uncovered dimension's column from the merged result -- the axis then
        # renders with that hierarchy missing entirely. This is why the count
        # rule below is a rule about COVERAGE, not about "is 2 enough to be
        # sure": with `.Members` alone every axis dimension matches or none
        # does, so requiring 2+ was both the ambiguity guard AND, incidentally,
        # full coverage. A DrilldownLevel names ONE dimension explicitly, so it
        # resolves the ambiguity for the axis without providing coverage --
        # hence it lowers the threshold to 1 rather than bypassing the loop,
        # pulling the CrossJoin'd siblings in alongside it.
        min_dims_for_rollup = 1 if drilled_on_axis else 2
        if len(distinct_dims_on_axis) < min_dims_for_rollup:
            continue
        for reference in axis_matches:
            dim_part = reference.segments[0].text.strip()
            hier_part = reference.segments[1].text.strip()
            key = reference.segments[0].text.strip().lower()
            hier_key = reference.segments[1].text.strip().lower()
            # A standalone attribute's canonical hierarchy/level/member
            # unique name is always [name].[name] (cube_model.py's
            # dimension_unique_name_for docstring) -- a mismatched pair
            # cannot be this dimension in its self-qualified form.
            if key != hier_key or key in seen or key not in attribute_names:
                continue
            seen.add(key)
            results.append(SubtotalHierarchy(
                hierarchy_name=attribute_names[key],
                mdx_dim_name=dim_part,
                mdx_hier_name=hier_part,
                levels=[SubtotalLevel(name=attribute_names[key], ordinal=0, dim_name=attribute_names[key])],
                axis=axis_idx,
                is_flat_attribute_rollup=True,
            ))

    return results


def _hierarchy_def_for_key(
    hkey: str,
    hierarchy_meta: list[dict[str, Any]],
) -> dict[str, Any] | None:
    for h in hierarchy_meta:
        if (h.get("name") or "").strip().lower() == hkey:
            return h
    return None


def _resolve_hierarchy_drilldown_key(
    dim_part: str,
    hier_part: str,
    hierarchy_level_dim_map: dict[str, dict[str, str]],
) -> tuple[str, dict[str, str]] | None:
    for hkey in (hier_part.lower(), dim_part.lower()):
        level_map = hierarchy_level_dim_map.get(hkey)
        if level_map:
            return hkey, level_map
    return None


@dataclass
class _DrilldownResolution:
    """One hierarchy's resolved ``DrilldownLevel`` chain on an axis."""
    dim_part: str
    hier_part: str
    hier_def: dict[str, Any]
    level_map: dict[str, str]
    depth: int  # number of data levels to serve (1 = first data level)
    include_all: bool
    first_served: int = 0  # index of the highest data level in the set


def _data_level_names(hier_def: dict[str, Any], level_map: dict[str, str]) -> list[str]:
    """Ancestor-first data level names the level map can serve."""
    names: list[str] = []
    for lvl in sorted(hier_def.get("levels") or [], key=lambda lv: int(lv.get("ordinal", 0))):
        lname = (lvl.get("name") or "").strip()
        if not lname or lname.lower() in {"all", "(all)"}:
            continue
        if level_map.get(lname.lower()):
            names.append(lname)
    return names


def _resolve_drilldown_chain(
    text: str,
    hierarchy_meta: list[dict[str, Any]],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    standalone_attribute_names: set[str],
) -> tuple[str, dict[str, _DrilldownResolution]]:
    """Collapse every hierarchy ``DrilldownLevel`` in ``text`` (Bug-9764/9857).

    Two base forms, both optionally carrying a target level:

    - ``DrilldownLevel({[H].[H].[All]})`` -- All plus the first data level.
      A target data level leaves All alone because no input member is at it.
    - ``DrilldownLevel({[H].[H].[L1].Members} [, [H].[H].[L]])`` -- Excel's
      per-level expand: the members of ``L1`` and the level below the target
      (``L1`` when no target is given). The set never held All, so no All
      row is served.

    Each match is rewritten to the deepest level's ``.Members`` and the pass
    repeats, so a nested expand (``DrilldownLevel(DrilldownLevel(...))``,
    Month then Day) resolves from the inside out. Returns the rewritten text
    and, per hierarchy key, the depth and All-membership to register. A
    target level the hierarchy does not have leaves that match untouched.
    """
    resolved: dict[str, _DrilldownResolution] = {}
    if not text:
        return text, resolved

    def _lookup(dim_part: str, hier_part: str):
        hkey = _hierarchy_drilldown_all_lookup_key(
            dim_part, hier_part, standalone_attribute_names,
        )
        if not hkey:
            return None
        level_map = hierarchy_level_dim_map.get(hkey)
        hier_def = _hierarchy_def_for_key(hkey, hierarchy_meta) if level_map else None
        if not level_map or not hier_def:
            return None
        return hkey, hier_def, level_map

    original_text = text
    for _ in range(8):  # bounded: each pass strips one nesting level
        nodes = _drilldown_nodes(text)
        if nodes is None:
            return original_text, {}
        replacements: list[tuple[int, int, str]] = []
        calls = [
            node for root_node in nodes for node in root_node.walk()
            if node.kind == "call" and node.name.casefold() == "drilldownlevel"
        ]
        # Keep the legacy resolver's two-pass precedence: All-member bases
        # register before level-member bases, with source order within each.
        calls.sort(key=lambda call: not (
            call.args()
            and _is_all_reference(_single_set_reference(call.args()[0]))
        ))
        for call in calls:
            arguments = call.args()
            if not arguments:
                continue
            base_reference = _single_set_reference(arguments[0])
            if base_reference is None:
                continue
            segments = base_reference.segments
            if len(segments) < 2 or any(
                segment.kind != "name" for segment in segments[:2]
            ):
                continue

            base_is_all = _is_all_reference(base_reference)
            base_level = None
            if not base_is_all:
                if (
                    len(segments) != 4
                    or segments[2].kind != "name"
                    or segments[3].kind != "ident"
                    or segments[3].text.casefold() != "members"
                ):
                    continue
                base_level = segments[2]

            target_level, supported = _drilldown_options(arguments)
            if not supported:
                continue

            dim_key = segments[0].text.strip()
            hier_key = segments[1].text.strip()
            dim_part = _mdx_name_source_body(text, segments[0])
            hier_part = _mdx_name_source_body(text, segments[1])
            found = _lookup(dim_key, hier_key)
            if not found:
                continue
            hkey, hier_def, level_map = found
            names = _data_level_names(hier_def, level_map)
            lower = [name.lower() for name in names]
            if not names:
                continue
            if base_is_all:
                base_depth = 0
            else:
                base_name = base_level.text.strip().lower()
                if base_name not in lower:
                    continue
                base_depth = lower.index(base_name) + 1
            if target_level is not None:
                target = _lookup(*(segment.text.strip() for segment in target_level[:2]))
                if target is None or target[0] != hkey:
                    continue
                target_name = target_level[2].text.strip().lower()
                if is_all_member_token(target_name):
                    target_depth = 0
                elif target_name in lower:
                    target_depth = lower.index(target_name) + 1
                else:
                    continue
                depth = base_depth + int(target_depth == base_depth)
                if depth == 0:
                    replacements.append((
                        call.start, call.end, f"{{[{dim_part}].[{hier_part}].[(All)].Members}}",
                    ))
                    continue
            else:
                depth = base_depth + 1
            depth = min(depth, len(names))
            prior = resolved.get(hkey)
            resolved[hkey] = _DrilldownResolution(
                dim_part=dim_part, hier_part=hier_part,
                hier_def=hier_def, level_map=level_map,
                depth=max(depth, prior.depth if prior else 0),
                include_all=base_is_all or (prior.include_all if prior else False),
                first_served=min(max(base_depth - 1, 0), prior.first_served if prior else base_depth),
            )
            replacements.append((
                call.start, call.end,
                f"{{[{dim_part}].[{hier_part}].[{escape_mdx_bracket(names[depth - 1])}].Members}}",
            ))
        if not replacements:
            break
        replacements.sort()
        out: list[str] = []
        last = 0
        for start, end, repl in replacements:
            if start < last:
                continue  # overlapping match from the other pattern
            out.append(text[last:start])
            out.append(repl)
            last = end
        out.append(text[last:])
        text = "".join(out)
    return text, resolved


def _levels_for_resolution(r: _DrilldownResolution) -> list[SubtotalLevel]:
    names = _data_level_names(r.hier_def, r.level_map)[: r.depth]
    by_name = {
        (lvl.get("name") or "").strip().lower(): lvl
        for lvl in (r.hier_def.get("levels") or [])
    }
    return [
        SubtotalLevel(
            name=n,
            ordinal=int(by_name[n.lower()].get("ordinal", 0)),
            dim_name=r.level_map[n.lower()],
            time_unit=by_name[n.lower()].get("time_unit"),
        )
        for n in names
    ]


def detect_drilldown_hierarchy_rollups(
    col_expr: str,
    row_expr: str,
    hierarchy_meta: list[dict[str, Any]],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    standalone_attribute_names: set[str],
) -> list[SubtotalHierarchy]:
    """Bug-9764 / Bug-9857: ``DrilldownLevel`` chains on a genuine hierarchy.

    Registers one ``SubtotalHierarchy`` per hierarchy carrying the data
    levels the chain resolves to (see ``_resolve_drilldown_chain``), so the
    grain machinery emits the ancestor rollups — and the All row only when the
    client's set contained it. Flat attributes stay on
    ``detect_flat_attribute_rollups``.
    """
    results: list[SubtotalHierarchy] = []
    seen: set[str] = set()
    for axis_idx, axis_expr in ((0, col_expr), (1, row_expr)):
        if _has_set_restricting_call(axis_expr):
            continue
        _, resolved = _resolve_drilldown_chain(
            axis_expr, hierarchy_meta, hierarchy_level_dim_map,
            standalone_attribute_names,
        )
        for hkey, r in resolved.items():
            if hkey in seen:
                continue
            levels = _levels_for_resolution(r)
            if not levels:
                continue
            seen.add(hkey)
            results.append(SubtotalHierarchy(
                hierarchy_name=r.hier_def.get("name", ""),
                mdx_dim_name=r.dim_part.replace("]]", "]"),
                mdx_hier_name=r.hier_part.replace("]]", "]"),
                levels=levels,
                axis=axis_idx,
                include_all=r.include_all,
                first_served=r.first_served,
            ))
    return results


def drilldown_chains(
    axis_exprs: tuple[str, ...],
    hierarchy_meta: list[dict[str, Any]],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    standalone_attribute_names: set[str],
) -> dict[str, _DrilldownResolution]:
    """Each hierarchy's ``DrilldownLevel`` chain, also inside a
    ``DrilldownMember`` (Excel's expand with grand totals on): whether it
    starts from All, and the highest level it holds."""
    return {
        key: resolution
        for axis_expr in axis_exprs
        for key, resolution in _resolve_drilldown_chain(
            axis_expr, hierarchy_meta, hierarchy_level_dim_map, standalone_attribute_names,
        )[1].items()
    }


def rewrite_drilldown_level_hierarchy_all(
    statement: str,
    hierarchy_meta: list[dict[str, Any]],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    standalone_attribute_names: set[str],
) -> str:
    """Rewrite hierarchy ``DrilldownLevel`` chains to the deepest level's
    ``.Members`` (Bug-9764 / Bug-9857). Flat-attribute DrilldownLevel shapes
    are unchanged (Bug-9777 owns those). Idempotent."""
    text, _ = _resolve_drilldown_chain(
        statement, hierarchy_meta, hierarchy_level_dim_map,
        standalone_attribute_names,
    )
    return text


def rewrite_hierarchy_member_children(
    statement: str,
    hierarchy_meta: list[dict[str, Any]],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    standalone_attribute_names: set[str],
    *,
    parent_order: dict[tuple[str, ...], list[str]] | None = None,
) -> tuple[str, bool]:
    """Rewrite ``<member>.Children`` on a defined hierarchy to the MDX it means
    (Bug-10925). Returns the statement and whether anything was rewritten.

    Excel browses a hierarchy in a report filter one member at a time:
    ``[H].[H].[All].Children``, then ``[H].[H].[Year].&[2025].Children``, and
    so on down. The children of a member are the members of the NEXT level
    that sit under it:

    - ``[H].[H].[All].Children`` becomes ``[H].[H].[<first level>].Members``;
    - ``[H].[H].[<level>].&[k1]...&[kn].Children`` becomes
      ``[H].[H].[<next level>].Members`` evaluated inside a subselect on the
      parent member, so the source is asked only for that member's children.

    Both targets are shapes the statement path already serves. A member of
    the last level has no children and is left to the existing leaf handling;
    a member not written in level-and-key form, a flat attribute, and a
    hierarchy the axes also use in any other way (another member, another
    level, children at a different level) are left unchanged.
    """
    if not statement or "children" not in statement.lower():
        return statement, False
    from src.dax.ts_mdx_parser import parse_mdx, statement_axis_nodes

    nodes = statement_axis_nodes(statement)
    if nodes is None:
        return statement, False
    from_start, from_end = parse_mdx(statement).from_clause_span
    if from_start < 0 or from_end < from_start:
        return statement, False

    @dataclass
    class _Request:
        start: int
        end: int
        prefix: str
        child_level: str
        parent: str | None
        parent_dimensions: tuple[str, ...] = ()

    def _request(node, names: list[str], level_map: dict[str, str]) -> _Request | None:
        segments = node.segments
        if (
            len(segments) < 4 or segments[2].kind != "name"
            or segments[-1].kind != "ident"
            or segments[-1].text.casefold() != "children"
        ):
            return None
        lower = [name.lower() for name in names]
        keys = segments[3:-1]
        prefix = statement[segments[0].start:segments[1].end]
        if is_all_member_token(segments[2].text) and not keys:
            return _Request(node.start, node.end, prefix, names[0], None)
        level = segments[2].text.strip().lower()
        if level not in lower or not keys or any(s.kind != "key" for s in keys):
            return None
        depth = lower.index(level)
        if len(keys) != depth + 1 or depth + 1 >= len(names):
            return None
        return _Request(
            node.start, node.end, prefix, names[depth + 1],
            statement[segments[0].start:segments[-2].end],
            tuple(level_map[name.lower()] for name in names[:depth + 1]),
        )

    # Every outer-axis reference to a defined hierarchy, as a children request
    # or as ``None`` for any other use of that hierarchy.
    by_hierarchy: dict[str, list[_Request | None]] = {}
    all_nodes = [node for root in nodes for node in root.walk()]
    for node in all_nodes:
        segments = node.segments
        if (
            node.kind != "ref" or len(segments) < 2 or node.end > from_start
            or any(segment.kind != "name" for segment in segments[:2])
        ):
            continue
        hkey = _hierarchy_drilldown_all_lookup_key(
            segments[0].text.strip(), segments[1].text.strip(),
            standalone_attribute_names,
        )
        level_map = hierarchy_level_dim_map.get(hkey) if hkey else None
        hier_def = _hierarchy_def_for_key(hkey, hierarchy_meta) if level_map else None
        names = _data_level_names(hier_def, level_map) if hier_def else []
        if not names:
            continue
        by_hierarchy.setdefault(hkey, []).append(_request(node, names, level_map))

    replacements: list[tuple[int, int, str]] = []
    parent_sets: list[str] = []
    for requests in by_hierarchy.values():
        # The subselect on the parent scopes the whole hierarchy, so it is
        # only exact when every reference to the hierarchy asks for children
        # at one level.
        if any(request is None for request in requests):
            continue
        if len({request.child_level.lower() for request in requests}) != 1:
            continue
        first = requests[0]
        start, end = first.start, first.end
        if len(requests) > 1:
            # Collapse only a set made up of these children expressions.
            # In a tuple or separate CrossJoin inputs, dropping an operand
            # would change the requested expression.
            spans = [(request.start, request.end) for request in requests]
            owner = next((
                node for node in all_nodes if node.kind == "set"
                and all(len(arg) == 1 for arg in node.args())
                and [(arg[0].start, arg[0].end) for arg in node.args()] == spans
            ), None)
            if owner is None:
                continue
            start, end = owner.inner

        replacements.append((
            start, end,
            f"{first.prefix}.[{escape_mdx_bracket(first.child_level)}].Members",
        ))
        parents = list(dict.fromkeys(r.parent for r in requests if r.parent))
        if parents:
            parent_sets.append("{" + ",".join(parents) + "}")
            if len(parents) > 1 and parent_order is not None:
                parent_order[first.parent_dimensions] = parents
    if not replacements:
        return statement, False

    from_clause = statement[from_start:from_end]
    for parent_set in parent_sets:
        from_clause = f"FROM (SELECT ({parent_set}) ON COLUMNS {from_clause})"
    out = statement[:from_start] + from_clause + statement[from_end:]
    for start, end, text in sorted(replacements, reverse=True):
        out = out[:start] + text + out[end:]
    return out, True


def order_children_by_parent(
    rows: list[dict[str, Any]],
    parent_order: dict[tuple[str, ...], list[str]],
    dimension_types: dict[str, str],
) -> list[dict[str, Any]]:
    if not parent_order or not rows:
        return rows
    from src.dax.member_uname import member_key_path_identity

    ordered_paths = []
    for dimensions, members in parent_order.items():
        paths = [
            tuple(decode_member_source_value(row[dim], dimension_types.get(dim)) for dim in dimensions)
            for row in rows
        ]
        by_identity = {member_key_path_identity(path): path for path in paths}
        ranks = {}
        for position, member in enumerate(members):
            keys = parse_member_uname(member)[3]
            mask = member_uname_typed_key_mask(member)
            if not all(mask):
                keys = resolve_legacy_member_key_path(
                    keys, row_paths=list(by_identity.values()), typed_key_mask=mask,
                )
            ranks.setdefault(member_key_path_identity(keys), position)
        ordered_paths.append([ranks.get(member_key_path_identity(path), len(members)) for path in paths])
    return [
        row for _, row in sorted(zip(zip(*ordered_paths), rows), key=lambda pair: pair[0])
    ]


# Bug-9776 (owner decision 2026-10-01, MDX standard): ``[D].[H].[(All)].Members``
# is the members of the (All) level, which is the single All member. It is not
# the children of All (the earlier Bug-XMLA-001 / Bug-9764 reading, made while
# Excel was not told the hierarchy had an All member). Such a hierarchy is
# therefore not grouped at all: the SQL omits it, the result has no column for
# it, and the Execute response emits the synthetic All member whose cells read
# the ungrouped (grand-total) rows.
def lone_all_member_hierarchy(axis_expr: str) -> str | None:
    """``[D].[H]`` when the axis is the All member alone, else None (Bug-10660).

    ``{[D].[H].[All]}`` (or ``[(All)]``, with or without set braces) names the
    single All member, exactly like ``[D].[H].[(All)].Members`` (Bug-9776): it
    adds no GROUP BY dimension and the response emits the synthetic All
    member. Read from the MDX parser.
    """
    # The response builder's text axis reader can leave the separating comma
    # in front of the ROWS axis; it is not part of the set.
    text = (axis_expr or "").strip().strip(",").strip()
    if not text:
        return None
    from src.dax.ts_mdx_parser import parse_mdx_expression

    parsed = parse_mdx_expression(text)
    if parsed.has_error:
        return None
    nodes = parsed.nodes
    while len(nodes) == 1 and nodes[0].kind in ("set", "group"):
        nodes = nodes[0].items
    if len(nodes) != 1 or nodes[0].kind != "ref":
        return None
    segs = nodes[0].segments
    if len(segs) != 3 or any(seg.kind != "name" for seg in segs):
        return None
    if not is_all_member_token(segs[2].text):
        return None
    dim_part = _mdx_name_source_body(text, segs[0])
    hier_part = _mdx_name_source_body(text, segs[1])
    return f"[{dim_part}].[{hier_part}]"


def all_member_set_elements(axis_expr: str) -> list:
    """References to an All member written as a member of the axis set.

    ``{[D].[H].[All]}`` and ``CrossJoin({[D].[H].[All]}, <set>)`` name the
    single All member of ``[D].[H]``, as ``[D].[H].[(All)].Members`` does
    (Bug-9776): no GROUP BY dimension, and the All member in that position of
    every tuple. Only an All member reached through set braces and
    ``CrossJoin`` counts, including one slot of a written tuple
    ``([D].[H].[All], [Measures].[m])`` (Bug-11073); as the argument of any
    other function (``DrilldownLevel({[D].[H].[All]})``) it is that function's
    input, not the member asked for. Read from the MDX parser.
    """
    return [node for node, _parent in _all_member_elements(axis_expr)]


def _all_member_elements(axis_expr: str) -> list:
    """``all_member_set_elements`` with the node that contains each one."""
    text = axis_expr or ""
    if not text.strip():
        return []
    from src.dax.ts_mdx_parser import parse_mdx_expression

    parsed = parse_mdx_expression(text)
    if parsed.has_error:
        return []
    found: list = []

    def _visit(node, parent) -> None:
        if node.kind == "ref":
            segs = node.segments
            if (
                len(segs) == 3 and all(seg.kind == "name" for seg in segs)
                and is_all_member_token(segs[2].text)
            ):
                found.append((node, parent))
            return
        # Ordering a set that is one All member leaves that member.
        ordered_all = (
            node.kind == "call" and node.name.casefold() == "hierarchize" and node.items
            and lone_all_member_hierarchy(text[node.items[0].start:node.items[-1].end]) is not None
        )
        if ordered_all or node.kind in ("set", "group") or (
            node.kind == "call" and node.name.casefold() == "crossjoin"
        ):
            for item in node.items:
                _visit(item, node)

    for node in parsed.nodes:
        _visit(node, None)
    return found


def _all_member_span(node, parent) -> tuple[int, int]:
    """Text span to remove for an All member; inside a tuple, with its comma."""
    if parent is None or parent.kind != "group":
        return node.start, node.end
    items = parent.items
    index = next(k for k, item in enumerate(items) if item is node)
    if index + 1 < len(items) and items[index + 1].kind == "comma":
        return node.start, items[index + 1].end
    if index > 0 and items[index - 1].kind == "comma":
        return items[index - 1].start, node.end
    return node.start, node.end


def strip_all_level_sets(axis_expr: str) -> str:
    """Axis text without its ``[D].[H].[(All)].Members`` sets (Bug-9776).

    The returned text is for deciding which dimensions the SQL groups by and
    which rollups are requested; an All-level set contributes neither. This
    includes ``AddCalculatedMembers({[D].[H].[(All)].Members})``: the (All)
    level has no calculated members, so it is still the one All member.

    This includes a CrossJoin of several (All)-level sets (owner decision
    2026-10-02): All x All is one tuple, the grand total. A set-restricting
    function on the axis leaves it unchanged.
    """
    if not axis_expr or _has_set_restricting_call(axis_expr):
        return axis_expr
    if lone_all_member_hierarchy(axis_expr) is not None:
        return ""
    spans = [
        (reference.start, reference.end)
        for reference in _subtotal_member_references(axis_expr)
        if len(reference.segments) == 4
        and _mdx_name_source_body(
            axis_expr, reference.segments[2],
        ).strip().casefold() == "(all)"
    ]
    # Bug-10963: an All member written as a member of the set is the same
    # single member as the (All)-level set. Bug-11073: inside a written tuple
    # its comma goes too, so the tuple keeps no empty slot.
    spans += [_all_member_span(node, parent) for node, parent in _all_member_elements(axis_expr)]
    out: list[str] = []
    last = 0
    for start, end in sorted(spans):
        if start < last:
            last = max(last, end)
            continue
        out.append(axis_expr[last:start])
        last = end
    out.append(axis_expr[last:])
    return "".join(out)


@dataclass
class DrilldownMemberPlan:
    """A PivotTable expand/collapse request (Bug-9783).

    ``DrilldownMember(base, targets, [hier])`` returns the base set PLUS, for
    each base member that is also in ``targets``, that member's children in
    ``[hier]``. Excel sends it when one field of a nested PivotTable is expanded
    or collapsed.

    The result is a MIXED-GRAIN set -- a rollup row for every outer member, and
    detail rows only for the DRILLED ones -- which is exactly what the existing
    grain-query/merge machinery produces. ``inner`` is therefore an ordinary
    ``SubtotalHierarchy`` that the caller feeds into the normal rollup path; the
    only extra information is WHICH outer members keep their detail rows.
    """
    inner: SubtotalHierarchy
    outer: SubtotalHierarchy
    outer_dim: str
    members: list[Any]
    complement: bool
    typed_members: list[bool] = field(default_factory=list)
    # ``[X].[X].[X].Members`` as the second set: every member is drilled.
    every_member: bool = False
    # Where the call stands in its axis text.
    span: tuple[int, int] = (0, 0)

    @property
    def rollups(self) -> list[SubtotalHierarchy]:
        """Both dimensions, in axis order.

        COVERAGE INVARIANT (see detect_flat_attribute_rollups): a rollup set
        covering a SUBSET of the axis silently drops the uncovered dimension's
        column from the merged result, and the axis then renders with that
        hierarchy missing. Rolling up only the inner dimension produced exactly
        that -- an axis of 8 channel tuples against 33 cells. The OUTER
        dimension is genuinely a rollup here too: Excel's base set is
        ``{[outer].[All], [outer].[outer].Members}``. The grand-total row is
        served when the base set names that All member.
        """
        return [self.outer, self.inner]

    def is_drilled(self, outer_value: Any, members: list[Any] | None = None) -> bool:
        """Whether a data member keeps its detail rows."""
        if self.every_member:
            return True
        hit = member_key_identity(outer_value) in {
            member_key_identity(member) for member in (members if members is not None else self.members)
        }
        return (not hit) if self.complement else hit


# Candidate target member wire forms. The canonical parser owns interpretation;
# this expression only finds complete references inside the target set.
# Bug-9873: Excel's expand (+) on a member of a PLACED hierarchy sends the
# two-argument form on the same hierarchy:
#   DrilldownMember({{{[H].[H].[Country].Members}}}, {[H].[H].[Country].&[GB], ...})
# and, one level deeper, nests the previous result as the base. The children
# are the next level of the same hierarchy, so the shape is unambiguous.
@dataclass
class HierarchyDrilldownMembers:
    """Which members of a placed hierarchy are expanded, per level (Bug-9873).

    ``keep[i]`` governs the rows at data level ``i`` (0 = first data level):
    ``(complement, ancestor_paths)`` -- a row is kept when the tuple of its
    ancestor keys (levels ``0..i-1``) is in ``ancestor_paths``, inverted when
    ``complement`` (Excel's ``{-{X}}`` collapse form). A level without a rule
    keeps every row whose own ancestors are expanded.
    """
    dim_part: str
    hier_part: str
    hier_def: dict[str, Any]
    level_map: dict[str, str]
    depth: int  # number of data levels served
    keep: dict[int, tuple[bool, list[tuple[Any, ...]]]]
    typed_paths: dict[int, list[bool]] = field(default_factory=dict)
    first_served: int = 0  # index of the highest data level in the set


def _resolve_drilldown_member_hierarchy(
    text: str,
    hierarchy_meta: list[dict[str, Any]],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    standalone_attribute_names: set[str],
) -> tuple[str, dict[str, HierarchyDrilldownMembers]]:
    """Collapse same-hierarchy ``DrilldownMember`` calls, and a
    ``DrilldownLevel`` around them, to the deepest level's ``.Members``
    (inside out), recording which members are expanded.

    Flat-attribute forms (the three-argument cross-dimension plan, Bug-9783)
    are untouched: the base must be a LEVEL set of a defined hierarchy.
    """
    resolved: dict[str, HierarchyDrilldownMembers] = {}
    if not text:
        return text, resolved
    from src.dax.ts_mdx_parser import (
        embedded_expressions,
        expression_references,
        parse_mdx_expression,
        statement_axis_nodes,
    )

    def _source_nodes(source: str):
        statement_nodes = statement_axis_nodes(source)
        if statement_nodes is not None:
            return statement_nodes
        parsed = parse_mdx_expression(source)
        if parsed.has_error:
            return None
        try:
            expressions = embedded_expressions(
                source,
                include_single_quoted_bodies=False,
                require_valid_embedded=True,
                rebase_spans=True,
            )
        except ValueError:
            return None
        return tuple(node for expression in expressions for node in expression.nodes)

    def _argument_span(argument):
        if not argument:
            return None
        return min(node.start for node in argument), max(node.end for node in argument)

    for _ in range(8):
        changed = False
        nodes = _source_nodes(text)
        if nodes is None:
            return text, {}
        calls = sorted(
            (
                node
                for root in nodes
                for node in root.walk()
                if node.kind == "call" and node.name.casefold() in {"drilldownmember", "drilldownlevel"}
            ),
            key=lambda node: node.start,
        )
        for call in calls:
            args = call.args()
            whole_level = call.name.casefold() == "drilldownlevel"
            target_level, supported = _drilldown_options(args) if whole_level else (None, True)
            if not supported or not args:
                continue
            # A named hierarchy is the flat plan's form; the flag that adds
            # calculated members changes no stored member (Bug-19600).
            if not whole_level and (len(args) < 2 or any(
                option and not _is_argument(option, "name", "include_calc_members")
                for option in args[2:]
            )):
                continue
            bare = len(args[0]) == 1 and args[0][0].kind == "ref" and not whole_level
            base_reference = args[0][0] if bare else _single_set_reference(args[0], max_wrappers=None)
            if base_reference is None:
                continue  # nested or flat base: resolved on a later pass, or not ours
            segments = base_reference.segments
            if (
                len(segments) != 4
                or any(segment.kind != "name" for segment in segments[:3])
                or segments[3].kind != "ident"
                or segments[3].text.casefold() not in {"members", "allmembers"}
            ):
                continue
            dim_key = segments[0].text.strip()
            hier_key = segments[1].text.strip()
            base_level = segments[2].text.strip()
            dim_part = _mdx_name_source_body(text, segments[0])
            hier_part = _mdx_name_source_body(text, segments[1])
            hkey = _hierarchy_drilldown_all_lookup_key(
                dim_key, hier_key, standalone_attribute_names,
            )
            level_map = hierarchy_level_dim_map.get(hkey) if hkey else None
            hier_def = _hierarchy_def_for_key(hkey, hierarchy_meta) if level_map else None
            if not level_map or not hier_def:
                continue
            names = _data_level_names(hier_def, level_map)
            lower = [n.lower() for n in names]
            base_level = base_level.lower()
            if whole_level:
                # Excel expands every member of a level it placed below an
                # expanded member, as for a new group (Bug-19604). A chain
                # without an expanded member is _resolve_drilldown_chain's.
                prior = resolved.get(hkey)
                target_name = target_level[2].text.strip().lower() if target_level else base_level
                if prior is None or base_level not in lower or target_name not in lower or (
                    target_level and _hierarchy_drilldown_all_lookup_key(
                        target_level[0].text.strip(), target_level[1].text.strip(),
                        standalone_attribute_names,
                    ) != hkey
                ):
                    continue
                shown = lower.index(base_level)
                opened = lower.index(target_name) + 1
                if opened <= shown + 1 and opened < len(names):
                    prior.keep.pop(opened, None)
                    prior.typed_paths.pop(opened, None)
                    prior.depth = max(prior.depth, opened + 1)
                    shown = max(shown, opened)
                level_part = escape_mdx_bracket(names[shown])
                text = (text[:call.start] + f"{{[{dim_part}].[{hier_part}].[{level_part}].Members}}"
                        + text[call.end:])
                changed = True
                break
            if base_level not in lower:
                continue
            base_idx = lower.index(base_level)
            if base_idx == len(names) - 1:
                # The lowest level has no members below it.
                text = text[:call.start] + f"{{{base_reference.text}}}" + text[call.end:]
                changed = True
                break
            prior = resolved.get(hkey)
            target_span = _argument_span(args[1])
            if target_span is None:
                continue
            target_text = text[target_span[0]:target_span[1]]
            if parse_mdx_expression(target_text).has_error:
                continue
            try:
                target_references = expression_references(
                    target_text,
                    include_single_quoted_bodies=False,
                    require_valid_embedded=True,
                )
            except ValueError:
                continue
            target_argument = args[1]
            complement = (
                len(target_argument) == 1
                and target_argument[0].kind == "set"
                and bool(target_argument[0].items)
                and target_argument[0].items[0].kind == "op"
                and target_argument[0].items[0].text == "-"
            )
            paths: list[tuple[Any, ...]] = []
            typed_paths: list[bool] = []
            above = False
            for parsed_reference in target_references:
                target_node = parsed_reference.node
                if target_node.kind != "ref":
                    continue
                target_member = target_text[target_node.start:target_node.end]
                _, level_name, grammar, key_path = parse_member_uname(target_member)
                if grammar not in {"key", "caption"} or not key_path:
                    continue
                target_index = lower.index(level_name.lower()) if (level_name or "").lower() in lower else None
                if prior and (target_index is None or target_index < base_idx):
                    above = True
                if level_name and level_name.lower() != base_level:
                    continue
                path = tuple(key_path)
                if not any(member_key_paths_equal(path, existing) for existing in paths):
                    paths.append(path)
                    typed_paths.append(member_uname_has_typed_key(target_member))
            if above:
                continue  # it can name a member that the set shows above its lowest level
            # Members that the set does not hold expand nothing.
            depth = base_idx + 2
            keep = dict(prior.keep) if prior else {}
            keep[base_idx + 1] = (complement, paths)
            typed_keep = dict(prior.typed_paths) if prior else {}
            typed_keep[base_idx + 1] = typed_paths
            resolved[hkey] = HierarchyDrilldownMembers(
                dim_part=dim_part, hier_part=hier_part, hier_def=hier_def,
                level_map=level_map, depth=max(depth, prior.depth if prior else 0),
                keep=keep, typed_paths=typed_keep,
                first_served=min(base_idx, prior.first_served if prior else base_idx),
            )
            level_part = escape_mdx_bracket(names[base_idx + 1])
            replacement = f"{{[{dim_part}].[{hier_part}].[{level_part}].Members}}"
            text = text[:call.start] + replacement + text[call.end:]
            changed = True
            break
        if not changed:
            break
    return text, resolved


def refuse_unexpanded_hierarchy(
    axis_expr: str,
    hierarchy_meta: list[dict[str, Any]],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    standalone_attribute_names: set[str],
) -> None:
    """Refuse a drill on a hierarchy of several levels that was not resolved.

    The axis would return the first set without the members to expand. Expanding
    another field, named in the third argument, is the flat plan's form.
    """
    if "drilldownmember" not in axis_expr.casefold():
        return
    for call in (node for root in _drilldown_nodes(axis_expr) or () for node in root.walk()):
        if call.kind != "call" or call.name.casefold() != "drilldownmember":
            continue
        args = call.args()
        if len(args) < 2 or (len(args) > 2 and args[2] and args[2][0].kind == "ref"):
            continue
        for ref in (node for root in args[1] for node in root.walk() if node.kind == "ref" and len(node.segments) > 1):
            hkey = _hierarchy_drilldown_all_lookup_key(
                ref.segments[0].text.strip(), ref.segments[1].text.strip(), standalone_attribute_names,
            )
            levels = hierarchy_level_dim_map.get(hkey) if hkey else None
            hierarchy = _hierarchy_def_for_key(hkey, hierarchy_meta) if levels else None
            if hierarchy and len(_data_level_names(hierarchy, levels)) > 1:
                raise ValueError(
                    f"DrilldownMember() cannot expand members of the hierarchy {ref.segments[1].text} here. Its "
                    "first set must be a whole level, {<level>.Members}, or a drill on one, not a list of members. "
                    "Write each member to expand with its level, those of one level in one call, and use no other option."
                )


def hierarchy_drilldown_rollup(
    r: HierarchyDrilldownMembers, axis: int, *, chain: _DrilldownResolution | None = None,
) -> SubtotalHierarchy:
    """The rollup registration for an expanded hierarchy: its data levels from
    the highest the base set held down to the drilled depth, with the All grain
    only when the base set held All. *chain* is the ``DrilldownLevel`` chain
    inside the expanded set, already collapsed to its deepest level."""
    include_all = chain is not None and chain.include_all
    return SubtotalHierarchy(
        hierarchy_name=r.hier_def.get("name", ""),
        mdx_dim_name=r.dim_part.replace("]]", "]"),
        mdx_hier_name=r.hier_part.replace("]]", "]"),
        levels=_levels_for_resolution(_DrilldownResolution(
            dim_part=r.dim_part, hier_part=r.hier_part, hier_def=r.hier_def,
            level_map=r.level_map, depth=r.depth, include_all=include_all,
        )),
        axis=axis,
        include_all=include_all,
        first_served=min(r.first_served, chain.first_served) if chain is not None else r.first_served,
    )


def apply_hierarchy_drilldown_members(
    rows: list[dict[str, Any]],
    rollup: SubtotalHierarchy,
    drill: HierarchyDrilldownMembers,
) -> list[dict[str, Any]]:
    """Keep detail rows only under the expanded members (Bug-9873).

    Post-merge, like ``apply_drilldown_member_plan``: the member list never
    reaches the SQL. The rules of the levels above a row apply to it as well.
    """
    grain_key = SUBTOTAL_GRAIN_PREFIX + rollup.hierarchy_name
    ordinal_to_idx = {lvl.ordinal: i for i, lvl in enumerate(rollup.levels)}
    row_paths_by_idx = {
        index: [tuple(row.get(level.dim_name) for level in rollup.levels[:index])
                for row in rows
                if ordinal_to_idx.get(row.get(grain_key, row.get(SUBTOTAL_GRAIN_KEY))) == index]
        for index in drill.keep
    }
    resolved_paths = {}
    for index, (_complement, paths) in drill.keep.items():
        flags = drill.typed_paths.get(index, [])
        resolved_paths[index] = [
            path if (flags[position] if position < len(flags) else any(
                not isinstance(key, str) for key in path
            )) else resolve_legacy_member_key_path(
                path, row_paths=row_paths_by_idx[index],
                level_name=rollup.levels[index - 1].name,
                level_names=[level.name for level in rollup.levels[:index]],
            )
            for position, path in enumerate(paths)
        ]
    kept: list[dict[str, Any]] = []
    for row in rows:
        grain = row.get(grain_key, row.get(SUBTOTAL_GRAIN_KEY))
        idx = ordinal_to_idx.get(grain)
        # Drill target keys and result columns are source values.  Comparing
        # their display text loses typed identity (notably 2025 vs "2025").
        # A row below a member that is not expanded is not in the set either.
        path = tuple(row.get(lvl.dim_name) for lvl in rollup.levels[:idx or 0])
        if all(
            any(member_key_paths_equal(path[:level], target) for target in resolved_paths[level]) != complement
            for level, (complement, _paths) in drill.keep.items() if level <= len(path)
        ):
            kept.append(row)
    return kept


def detect_drilldown_member_plans(
    col_expr: str,
    row_expr: str,
    standalone_attribute_names: set[str],
) -> list[DrilldownMemberPlan]:
    """Recognise Excel's PivotTable expand/collapse requests (Bug-9783).

    Excel nests one call for each field that has fields below it, and each axis
    has its own, so there is one plan for each call (Bug-19703).

    Leaves out anything not confidently recognised -- an unparseable
    call, a hierarchy argument that is not a known standalone attribute, targets
    naming more than one outer dimension, or a target set with no members. The
    caller then behaves exactly as before, so a shape this does not understand
    degrades to the current no-op rather than to a wrong row set.

    SCOPE: flat attribute outer x flat attribute inner, which is what Excel
    sends for the reported case. Multi-level hierarchies are deliberately not
    matched here -- they are owned by ``detect_subtotal_hierarchies`` and must
    keep their existing behaviour.

    That boundary is also what makes the simple target parsing safe. A
    multi-level hierarchy echoes back a PATH-QUALIFIED key
    (``[Date].[Cal].[Month].&[2025]&[4]``) whose member is the DEEPEST key, and
    reading the first key there would name the year instead of the month. A
    single-level attribute has no such path, so the case cannot arise on this
    route. If the scope is ever widened to hierarchies, the target parsing must
    take the deepest key -- this note is the surviving record of that
    requirement, which previously lived only in tests around an unwired
    function (removed with it; see Bug-9783).
    """
    names_lower = {n.lower() for n in standalone_attribute_names}
    plans: list[DrilldownMemberPlan] = []
    from src.dax.ts_mdx_parser import (
        embedded_expressions,
        expression_references,
        parse_mdx_expression,
    )

    def _argument_span(argument):
        if not argument:
            return None
        return min(node.start for node in argument), max(node.end for node in argument)

    def _contains_span(span, node) -> bool:
        return span is not None and span[0] <= node.start and node.end <= span[1]

    for axis_idx, axis_expr in ((0, col_expr), (1, row_expr)):
        if not axis_expr:
            continue
        parsed = parse_mdx_expression(axis_expr)
        if parsed.has_error:
            continue
        try:
            expressions = embedded_expressions(
                axis_expr,
                include_single_quoted_bodies=False,
                require_valid_embedded=True,
                rebase_spans=True,
            )
            references = expression_references(
                axis_expr,
                include_single_quoted_bodies=False,
                require_valid_embedded=True,
            )
        except ValueError:
            continue
        calls = sorted(
            (
                node
                for expression in expressions
                for root in expression.nodes
                for node in root.walk()
                if node.kind == "call" and node.name.casefold() == "drilldownmember"
            ),
            key=lambda node: node.start,
        )
        planned: list[DrilldownMemberPlan] = []
        for call in calls:
            args = call.args()
            if len(args) < 3:
                # A 2-argument DrilldownMember does not name the hierarchy to drill,
                # so the inner dimension is ambiguous. Not guessed.
                continue

            base_span = _argument_span(args[0])
            target_span = _argument_span(args[1])
            hierarchy_argument = args[2]
            if base_span is None or target_span is None or len(hierarchy_argument) != 1:
                continue
            hierarchy_node = hierarchy_argument[0]
            if hierarchy_node.kind != "ref" or len(hierarchy_node.segments) != 2:
                continue
            hierarchy_segments = hierarchy_node.segments
            if any(segment.kind != "name" for segment in hierarchy_segments):
                continue
            inner_name = hierarchy_segments[0].text.strip()
            if inner_name.lower() != hierarchy_segments[1].text.strip().lower():
                continue
            if inner_name.lower() not in names_lower:
                continue

            # `{-{X}}` is set difference with an empty left side: "every base member
            # EXCEPT X". A plain `{X}` means "only X". Excel uses the first form to
            # collapse and the second to expand.
            target_argument = args[1]
            complement = (
                len(target_argument) == 1
                and target_argument[0].kind == "set"
                and bool(target_argument[0].items)
                and target_argument[0].items[0].kind == "op"
                and target_argument[0].items[0].text == "-"
            )

            outer_dims: set[str] = set()
            members: list[Any] = []
            typed_members: list[bool] = []
            every_members: set[str] = set()
            for parsed_reference in references:
                target_node = parsed_reference.node
                if target_node.kind != "ref" or not _contains_span(target_span, target_node):
                    continue
                target_member = axis_expr[target_node.start:target_node.end]
                hier_bracket, level_name, grammar, key_path = parse_member_uname(target_member)
                segments = target_node.segments
                if len(segments) == 4 and segments[3].kind == "ident" and segments[3].text.casefold() == "members":
                    if not is_all_member_token(level_name or ""):
                        every_members.add(segments[2].text.strip().lower())
                        outer_dims.add(segments[0].text.strip().lower())
                    continue
                if grammar not in {"key", "caption"} or not key_path:
                    continue
                outer_dim = first_bracket_body(hier_bracket)
                if outer_dim is None:
                    continue
                # A flat hierarchy can repeat its attribute name as an explicit
                # level. A different level name denotes a multi-level hierarchy
                # and stays on the subtotal hierarchy path.
                if level_name is not None and level_name.lower() != outer_dim.lower():
                    continue
                outer_dims.add(outer_dim.lower())
                members.append(key_path[-1])
                typed_members.append(member_uname_has_typed_key(target_member))

            if len(outer_dims) != 1 or bool(members) == bool(every_members):
                continue
            if every_members and (complement or every_members != outer_dims):
                continue
            outer_dim = outer_dims.pop()
            if outer_dim == inner_name.lower() or outer_dim not in names_lower:
                continue
            # The base set must actually carry both dimensions, or this is not the
            # nested-PivotTable shape and the grain plan below would not describe it.
            base_dims = {
                reference.node.segments[0].text.strip().lower()
                for reference in references
                if (
                    reference.node.kind == "ref"
                    and _contains_span(base_span, reference.node)
                    and reference.node.segments
                    and reference.node.segments[0].kind == "name"
                )
            }
            if outer_dim not in base_dims or inner_name.lower() not in base_dims:
                continue
            shows_total = any(
                _contains_span(base_span, reference.node)
                and reference.node.segments[0].text.strip().lower() == outer_dim
                and any(is_all_member_token(segment.text) for segment in reference.node.segments[2:3])
                for reference in references if reference.node.kind == "ref"
            )

            canonical_inner = next(
                (n for n in standalone_attribute_names if n.lower() == inner_name.lower()),
                inner_name,
            )
            canonical_outer = next(
                (n for n in standalone_attribute_names if n.lower() == outer_dim),
                outer_dim,
            )
            planned.append(DrilldownMemberPlan(
                outer=SubtotalHierarchy(
                    hierarchy_name=canonical_outer,
                    mdx_dim_name=canonical_outer,
                    mdx_hier_name=canonical_outer,
                    levels=[SubtotalLevel(
                        name=canonical_outer, ordinal=0, dim_name=canonical_outer)],
                    axis=axis_idx,
                    include_all=shows_total,
                ),
                inner=SubtotalHierarchy(
                    hierarchy_name=canonical_inner,
                    mdx_dim_name=canonical_inner,
                    mdx_hier_name=canonical_inner,
                    levels=[SubtotalLevel(
                        name=canonical_inner, ordinal=0, dim_name=canonical_inner)],
                    axis=axis_idx,
                ),
                outer_dim=canonical_outer,
                members=members,
                complement=complement,
                typed_members=typed_members,
                every_member=bool(every_members),
                span=(call.start, call.end),
            ))
        # One call that is not understood leaves the axis unread: a plan for
        # the others alone would answer part of the request.
        if len(planned) == len(calls):
            plans.extend(planned)
    return plans


def drilldown_member_rollups(plans: list[DrilldownMemberPlan]) -> list[SubtotalHierarchy]:
    """The fields of *plans*, each once, with its total when any call shows it."""
    found: dict[str, SubtotalHierarchy] = {}
    for rollup in (rollup for plan in plans for rollup in plan.rollups):
        known = found.setdefault(rollup.mdx_dim_name.lower(), rollup)
        known.include_all = known.include_all or rollup.include_all
    return list(found.values())


def refuse_unplanned_drills(axis_exprs: tuple[str, ...], plans: list[DrilldownMemberPlan]) -> None:
    """Refuse a ``DrilldownMember`` by a field that no plan answers.

    The axis would show the detail of every member, and none of their totals.
    """
    calls = [
        node for expression in axis_exprs if "drilldownmember" in expression.casefold()
        for root in _drilldown_nodes(expression) or () for node in root.walk()
        if node.kind == "call" and node.name.casefold() == "drilldownmember"
        and len(node.args()) > 2 and node.args()[2]
    ]
    if len(calls) > len(plans):
        # The axis holds the gateway's own spelling of the field here.
        field = calls[0].args()[2][0].segments[-1].text.strip()
        raise ValueError(
            f"DrilldownMember() cannot expand by {field} in this set. Expand the field for every member instead, as "
            f"CrossJoin(<the members>, {{DrilldownLevel({{<the field>.[All]}})}}), or ask for the members to expand in a "
            "statement of their own."
        )


def without_planned_drills(axis_expr: str, axis: int, plans: list[DrilldownMemberPlan]) -> str:
    """The axis text with each planned ``DrilldownMember`` as an empty set.

    A planned call has its own rollups. What stands beside it is then read by
    the ordinary detectors, which skip an axis with a call they do not know.
    A list restricted by any other call keeps the axis as it is: a total beside
    it would count members that are not shown.
    """
    if _has_set_restricting_call(axis_expr, besides=frozenset({"drilldownmember"})):
        return axis_expr
    last = 0
    parts: list[str] = []
    for start, end in sorted(plan.span for plan in plans if plan.inner.axis == axis):
        if start < last:
            continue  # inside a call that is taken out already
        parts += [axis_expr[last:start], "{}"]
        last = end
    return "".join(parts) + axis_expr[last:]


def apply_drilldown_member_plan(
    rows: list[dict[str, Any]],
    plan: DrilldownMemberPlan,
    *,
    outer_data_type: str | None = None,
    filtered: bool = False,
) -> list[dict[str, Any]]:
    """Drop detail rows for outer members that are NOT drilled.

    Applied AFTER the merge, deliberately, rather than as a WHERE on the detail
    grain query: the defect this feature grew out of was a member list wrongly
    reaching the SQL and inverting the result, so the member list stays out of
    the SQL entirely.

    Rollup rows (the inner hierarchy at its All grain, ordinal ``-1``) are kept
    for EVERY outer member -- that is what makes a collapsed member still show
    its own total, and what keeps every sibling's group header present.

    Excel keeps naming an item that a filter hides (Bug-19703), so a member
    without rows has no effect when the statement is *filtered* or the member
    is one to leave closed. Any other member that is not found is refused: its
    detail would be missing.
    """
    absence_is_harmless = filtered or plan.complement
    inner_grain = SUBTOTAL_GRAIN_PREFIX + plan.inner.hierarchy_name
    outer_grain = SUBTOTAL_GRAIN_PREFIX + plan.outer.hierarchy_name
    # Grain tags separate a data NULL from the synthetic All coordinate.
    # The merged rows still carry router transport values at this point.
    data_keys = {
        index: decode_member_source_value(row[plan.outer_dim], outer_data_type)
        for index, row in enumerate(rows)
        if row.get(outer_grain) != GRAIN_ALL and plan.outer_dim in row
    }
    domain = {member_key_identity(value): value for value in data_keys.values()}
    legacy_domains = [list(domain.values())]
    resolved_members = []
    for index, member in enumerate(plan.members):
        typed = (plan.typed_members[index] if index < len(plan.typed_members)
                 else not isinstance(member, str))
        if not typed:
            member = resolve_legacy_member_key_path(
                (member,), legacy_domains, require_match=not absence_is_harmless,
            )[0]
        elif not absence_is_harmless and member_key_identity(member) not in domain:
            raise ValueError("A typed drilldown member could not be resolved.")
        resolved_members.append(member)
    kept: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if row.get(inner_grain, row.get(SUBTOTAL_GRAIN_KEY)) == GRAIN_ALL:
            kept.append(row)
            continue
        if index in data_keys and plan.is_drilled(data_keys[index], resolved_members):
            kept.append(row)
    return kept


def detect_level_set_hierarchies(
    col_expr: str,
    row_expr: str,
    hierarchy_meta: list[dict[str, Any]],
    hierarchy_level_dim_map: dict[str, dict[str, str]],
    registered: set[str],
) -> list[SubtotalHierarchy]:
    """Leaf-only registrations for ``[H].[H].[Level].Members`` sets (Bug-9891).

    Excel places a hierarchy level that is expanded to one grain as that
    level's ``.Members`` (a Geography column axis expanded to City). No rollup
    detector recognises that shape, so when the OTHER axis carries rollups
    (three flat fields on rows, each ``DrilldownLevel`` on All) the coverage
    guard saw an uncovered ``city_name`` and dropped every rollup: all of the
    row subtotals and the grand total vanished, and Excel rendered the
    group header rows blank.

    Each hit becomes a ``SubtotalHierarchy`` whose levels run from the first
    data level down to the named level, ``include_all=False`` and
    ``leaf_only=True``: the grain builders serve exactly the named level, the
    detail query gains the ancestor columns for parent assignment, and the
    coverage invariant holds. Hierarchies in ``registered`` (already served by
    another detector) and undefined hierarchies are left alone.
    """
    results: list[SubtotalHierarchy] = []
    seen = {k.lower() for k in registered}
    for axis_idx, axis_expr in ((0, col_expr), (1, row_expr)):
        candidates = [
            (reference, False) for reference in _subtotal_member_references(
                axis_expr, include_named_levels=True,
            )
            if len(reference.segments) == 4
            and reference.segments[3].text.casefold() == "members"
        ]
        candidates.extend((named, True) for named in _key_member_level_references(axis_expr))
        for reference, named_members in candidates:
            segments = reference.segments
            if is_all_member_token(segments[2].text):
                continue
            dim_part = segments[0].text.strip()
            hier_part = segments[1].text.strip()
            level_name = segments[2].text.strip()
            resolved = _resolve_hierarchy_drilldown_key(
                segments[0].text.strip(), segments[1].text.strip(),
                hierarchy_level_dim_map,
            )
            if not resolved:
                continue
            hkey, level_map = resolved
            if hkey in seen or level_name.lower() not in level_map:
                continue
            hier_def = _hierarchy_def_for_key(hkey, hierarchy_meta)
            if not hier_def:
                continue
            names = [n.lower() for n in _data_level_names(hier_def, level_map)]
            if level_name.lower() not in names:
                continue
            levels = _levels_for_resolution(_DrilldownResolution(
                dim_part=dim_part, hier_part=hier_part, hier_def=hier_def,
                level_map=level_map, depth=names.index(level_name.lower()) + 1,
                include_all=False,
            ))
            if not levels:
                continue
            seen.add(hkey)
            results.append(SubtotalHierarchy(
                hierarchy_name=hier_def.get("name", ""),
                mdx_dim_name=dim_part,
                mdx_hier_name=hier_part,
                levels=levels,
                axis=axis_idx,
                include_all=False,
                leaf_only=True,
                named_members=named_members,
            ))
    return results


# Set functions whose result holds only members of their first operands: how many are sets.
_SET_OPERANDS = {
    "union": 2, "addcalculatedmembers": 1, "distinct": 1, "filter": 1,
    "hierarchize": 1, "nonempty": 1, "order": 1,
}


def _literal_axis_member_references(axis_expr: str, *, allow_member_sets: bool = False):
    """Literal identities, optionally beside or below regular set functions.

    With ``allow_member_sets`` the list can stand beside ``.Members`` sets and
    inside functions that keep, order or join the members of their sets.
    """
    from src.dax.ts_mdx_parser import parse_mdx_expression

    def literal(nodes) -> list | None:
        """The member references of a set; None when it holds anything else."""
        if len(nodes) != 1:
            if allow_member_sets and nodes and all(
                node.kind == "op" and node.text in {"*", "+"} for node in nodes[1::2]
            ):
                return joined((node,) for node in nodes[::2])
            return None
        node = nodes[0]
        if node.kind == "ref":
            segments = node.segments
            if all(segment.kind in {"name", "key"} for segment in segments):
                return [node] if len(segments) >= 2 else []
            is_member_set = (
                allow_member_sets and len(segments) >= 3
                and all(segment.kind == "name" for segment in segments[:-1])
                and segments[-1].kind == "ident" and segments[-1].text.casefold() == "members"
            )
            return [] if is_member_set else None
        call = node.name.casefold() if node.kind == "call" else ""
        if node.kind in {"set", "group"} or call == "crossjoin":
            return joined(node.args())
        if allow_member_sets and call in _SET_OPERANDS:
            return joined(node.args()[:_SET_OPERANDS[call]])
        return None

    def joined(parts) -> list | None:
        found = [literal(tuple(part)) for part in parts]
        return None if None in found else [reference for part in found for reference in part]

    parsed = parse_mdx_expression(axis_expr)
    return [] if parsed.has_error else literal(tuple(parsed.nodes)) or []


def _listed_member_references(axis_expr: str):
    """Members of each fixed list on the axis, also beside a drilled field.

    Each cross-joined part is judged on its own. A list that also names a
    total is left out, because it asks for more than its lowest members.
    The second value is False when ``Hierarchize`` sets the member order.
    """
    from src.dax.member_uname import parse_member_uname
    from src.dax.ts_mdx_parser import parse_mdx_expression

    def parts(nodes, written):
        if len(nodes) > 1 and all(node.kind == "op" and node.text == "*" for node in nodes[1::2]):
            for node in nodes[::2]:
                yield from parts((node,), written)
        elif len(nodes) == 1:
            node = nodes[0]
            call = node.name.casefold() if node.kind == "call" else ""
            wraps = node.kind in {"set", "group"} or call in {
                "hierarchize", "distinct", "addcalculatedmembers",
            }
            args = list(node.args()) if wraps or call == "crossjoin" else []
            if len(args) == 1 or call == "crossjoin":
                for arg in args:
                    yield from parts(tuple(arg), written and call != "hierarchize")
            else:
                yield node, written

    parsed = parse_mdx_expression(axis_expr)
    if parsed.has_error:
        return []
    listed = []
    for part, written in parts(tuple(parsed.nodes), True):
        references = _literal_axis_member_references(part.text)
        if all(parse_member_uname(ref.text)[2] in {"key", "caption"} for ref in references):
            listed.extend((ref, written) for ref in references)
    return listed


def _key_member_level_references(axis_expr: str):
    """Each hierarchy's single explicit level, retaining ancestor projection."""
    by_hierarchy = {}
    for reference in _literal_axis_member_references(axis_expr, allow_member_sets=True):
        identity = tuple(segment.text.casefold() for segment in reference.segments[:2])
        by_hierarchy.setdefault(identity, []).append(reference)
    levels = []
    for references in by_hierarchy.values():
        if all(len(ref.segments) >= 4
               and [segment.kind for segment in ref.segments[:3]] == ["name", "name", "name"]
               and all(segment.kind == "key" for segment in ref.segments[3:])
               for ref in references) and len({ref.segments[2].text.casefold() for ref in references}) == 1:
            levels.append(references[0])
    return levels


# Bug-9902: a standalone attribute's own member set, in every spelling Excel
# sends for it. Two-part ``[a].[a].Members`` is the ungrouped form; the
# three-part group is the attribute's SINGLE self-named level
# (``build_cube_dimensions`` gives a flat dimension one level named after
# itself) or the ``[(All)]`` level, which is what the wire name
# ``[Dimensions].[a].[a].Members`` becomes once ``_normalize_wire_mdx`` has
# swapped the group node for the internal ``[a].[a]`` prefix. A member
# reference (``[a].[a].[CREDIT].Members``) is excluded because CREDIT is not a
# level of the attribute; a key reference (``&[x]``) never matches at all.
def detect_flat_member_set_rollups(
    col_expr: str,
    row_expr: str,
    standalone_attribute_names: set[str],
    registered: set[str],
    include_restricted: bool = False,
) -> list[SubtotalHierarchy]:
    """Leaf-only registrations for a bare flat-attribute member set (Bug-9902).

    The Bug-9891 shape in its second spelling. Excel sends a standalone
    attribute placed with subtotals OFF (or simply fully listed) as its own
    ``.Members`` set, and ``detect_flat_attribute_rollups`` deliberately
    refuses to claim it: a lone flat ``.Members`` axis is also how Excel
    populates an ordinary single-field pivot, so treating it as a rollup
    request would fabricate an All row nobody asked for (see that function's
    docstring). It therefore claims such a set only when the SAME axis carries
    a ``DrilldownLevel`` or a second attribute -- which leaves the set
    unclaimed when the rollup lives on the OTHER axis, and leaves the
    ``[a].[a].[a].Members`` (grouped wire) spelling unclaimed on any axis.

    The Bug-9785 coverage guard then saw an uncovered dimension and dropped
    EVERY rollup in the query. Since Bug-9862 F6 that omission is no longer
    silent: the response validator raises a SOAP fault naming the grain the
    client asked for and did not get.

    Each unclaimed hit becomes a ``SubtotalHierarchy`` with the attribute's
    single level, ``include_all=False`` and ``leaf_only=True``: it COVERS the
    axis, contributes NO grain of its own (``grain_options_for_hierarchies``
    stops at the detail option), and the other field keeps its full lattice.

    Called ONLY when another detector already produced a rollup -- a flat
    member set alone must keep the plain path exactly as it is. ``registered``
    holds the dimension names already claimed, so a set that
    ``detect_flat_attribute_rollups`` legitimately rolls up (its own two-or-
    more-dimension / DrilldownLevel rule) keeps its full All grain and is not
    downgraded here.

    A set-restricting function on the axis is left
    alone for the same reason that function refuses it: the other axis's grand
    total would then be computed over rows the restricted axis does not show,
    and a missing subtotal is a display gap where a wrong one is a wrong number.
    ``include_restricted`` lists such a field too, for the caller that finds it
    sharing a column with another set (Bug-19651).
    """
    from src.dax.member_uname import parse_member_uname

    results: list[SubtotalHierarchy] = []
    attribute_names = {n.lower(): n for n in standalone_attribute_names}
    seen = {k.lower() for k in registered}
    for axis_idx, axis_expr in ((0, col_expr), (1, row_expr)):
        if not axis_expr or (not include_restricted and _has_set_restricting_call(axis_expr)):
            continue
        candidates = [(ref, False) for ref in _subtotal_member_references(axis_expr, include_named_levels=True)]
        listed = _listed_member_references(axis_expr)
        candidates.extend((ref, True) for ref, _written in listed)
        for reference, literal in candidates:
            segments = reference.segments
            if not literal and segments[-1].text.casefold() not in {"members", "allmembers"}:
                continue
            dim_part = segments[0].text.strip()
            hier_part = segments[1].text.strip()
            key = segments[0].text.strip().lower()
            hier_key = segments[1].text.strip().lower()
            if key != hier_key or key in seen or key not in attribute_names:
                continue
            level_part = (
                segments[2].text.strip().lower()
                if not literal and len(segments) == 4 else ""
            )
            if level_part and level_part not in {key, "all", "(all)"}:
                continue
            seen.add(key)
            results.append(SubtotalHierarchy(
                hierarchy_name=attribute_names[key],
                mdx_dim_name=dim_part,
                mdx_hier_name=hier_part,
                levels=[SubtotalLevel(name=attribute_names[key], ordinal=0, dim_name=attribute_names[key])],
                axis=axis_idx,
                is_flat_attribute_rollup=True,
                include_all=False,
                leaf_only=True,
                listed_keys=tuple(
                    str(parse_member_uname(ref.text)[3][-1]) for ref, written in listed
                    if written and ref.segments[0].text.strip().lower() == key
                ) if literal else (),
            ))
    return results


def rollups_in_written_order(
    rollups: list[SubtotalHierarchy], col_expr: str, row_expr: str,
) -> list[SubtotalHierarchy]:
    """*rollups* ordered, within each axis, as their hierarchies are written.

    The members of an axis tuple and the order of the tuples follow the order
    of the sets in the statement: ``CrossJoin(<field>, <hierarchy level>)`` is
    the field first, then the level. Detection returns hierarchies before
    flat fields whatever the statement says, so the combined list is put back
    into the written order here, once, for the grain queries, the merge and
    the response axes. A hierarchy that cannot be found on its axis keeps its
    place after the ones that can.
    """
    from src.dax.ts_mdx_parser import expression_references

    def _positions(axis_expr: str) -> dict[tuple[str, str], int]:
        found: dict[tuple[str, str], int] = {}
        if not axis_expr:
            return found
        try:
            references = expression_references(
                axis_expr,
                include_single_quoted_bodies=False,
                require_valid_embedded=True,
            )
        except ValueError:
            return found
        for result in references:
            node = result.node
            if (
                node.kind == "ref" and len(node.segments) >= 2
                and node.segments[0].kind == "name"
                and node.segments[1].kind == "name"
            ):
                key = (
                    node.segments[0].text.strip().casefold(),
                    node.segments[1].text.strip().casefold(),
                )
                found.setdefault(key, node.start)
        return found

    by_axis = {0: _positions(col_expr), 1: _positions(row_expr)}

    def _key(item: tuple[int, SubtotalHierarchy]) -> tuple[int, int, int]:
        index, rollup = item
        position = by_axis.get(rollup.axis, {}).get(
            (rollup.mdx_dim_name.casefold(), rollup.mdx_hier_name.casefold()),
        )
        return (rollup.axis, 0, position) if position is not None else (
            rollup.axis, 1, index,
        )

    return [rollup for _i, rollup in sorted(enumerate(rollups), key=_key)]


def uncovered_axis_dimensions(
    axis_dims: set[str] | list[str],
    rollups: list[SubtotalHierarchy],
) -> set[str]:
    """Axis dimensions that no rollup in *rollups* names.

    THE COVERAGE INVARIANT, in one place. Grain queries GROUP BY only the
    rollup dimensions and the merge keys its rows on them, so a rollup set
    covering a SUBSET of the axis silently drops the uncovered dimension's
    column. The axis is then emitted with that hierarchy missing from AxisInfo
    while its tuples still reference it -- and Excel does not degrade on that,
    it CRASHES.

    A non-empty result means the caller must NOT roll up. Failing safe drops
    the rollups, never the query: the plain path emits every hierarchy
    correctly and merely lacks the All/subtotal rows. A missing subtotal row is
    a display gap; a malformed axis takes the client down.

    This exists because the invariant was violated three times in three
    different ways -- a CrossJoin sibling (Bug-9777), the outer dimension of a
    drill plan (Bug-9783), and any time dimension or user hierarchy sharing an
    axis with a flat attribute (Bug-9785). The detectors recognise standalone
    ATTRIBUTES by design, so the third class can never be covered by them; that
    is why the check belongs here, after detection, rather than inside each
    detector.
    """
    rollup_dims = {lvl.dim_name for r in rollups for lvl in r.levels}
    return set(axis_dims) - rollup_dims


def build_subtotal_queries(
    *,
    mdx_dims: list[str],
    mdx_measures: list[str],
    where_sql_clauses: list[str],
    model_slug: str,
    measures_meta: list[dict[str, Any]],
    hierarchy: SubtotalHierarchy,
    measure_canonical: dict[str, str],
    mathematical_members: list | None = None,
) -> list[GrainQuery]:
    """Generate SQL queries at each intermediate and grand-total grain.

    Does NOT generate the detail query (the caller uses the existing one).
    A semi-additive measure is sent bare, so each grain's value is the
    router's own answer at that grain (Bug-10617).
    """
    measure_agg: dict[str, str] = {}
    for m_meta in measures_meta:
        mname = m_meta.get("name", "")
        if mname:
            measure_agg[mname] = gateway_measure_agg(m_meta)

    hier_dim_names = {lvl.dim_name for lvl in hierarchy.levels}
    non_hier_dims = [d for d in mdx_dims if d not in hier_dim_names]

    queries: list[GrainQuery] = []
    if hierarchy.leaf_only:
        return queries  # Bug-9891: the named level is the only grain served

    for level_idx in range(len(hierarchy.levels) - 2, hierarchy.first_served - 1, -1):
        level = hierarchy.levels[level_idx]
        grain_dims = non_hier_dims + [
            l.dim_name for l in hierarchy.levels[: level_idx + 1]
        ]
        sql = _build_grain_sql(
            grain_dims, mdx_measures, measure_agg, measure_canonical,
            where_sql_clauses, model_slug,
            mathematical_members=mathematical_members,
        )
        queries.append(GrainQuery(
            sql=sql, protocol="jdbc",
            grain_ordinal=level.ordinal,
            level_name=level.name, dim_cols=list(grain_dims),
        ))

    if not hierarchy.include_all:
        # Bug-9857: the client's set never held the All member; serving a
        # grand row it did not ask for would put an unrequested tuple on
        # the axis.
        return queries

    grand_sql = _build_grain_sql(
        non_hier_dims, mdx_measures, measure_agg, measure_canonical,
        where_sql_clauses, model_slug,
        mathematical_members=mathematical_members,
    )
    queries.append(GrainQuery(
        sql=grand_sql, protocol="jdbc",
        grain_ordinal=-1, level_name="Grand Total",
        dim_cols=list(non_hier_dims),
    ))

    return queries


def _build_grain_sql(
    grain_dims: list[str],
    mdx_measures: list[str],
    measure_agg: dict[str, str],
    measure_canonical: dict[str, str],
    where_sql_clauses: list[str],
    model_slug: str,
    *,
    mathematical_members: list | None = None,
    empty_measures=(),
) -> str:
    def _q(name: str) -> str:
        return quote_identifier("postgresql", name)

    select_parts: list[str] = [_q(d) for d in grain_dims]
    for meas in mdx_measures:
        canonical = measure_canonical.get(meas.lower())
        if not canonical:
            continue
        agg = measure_agg.get(canonical, "SUM")
        qc = _q(canonical)
        if agg == SEMI_ADDITIVE_AGG:
            select_parts.append(qc)
        else:
            select_parts.append(f"{aggregate_sql(agg, qc)} AS {qc}")

    mathematical_context_only = mathematical_members and not select_parts
    if mathematical_context_only:
        select_parts.append(f"1 AS {_q('mdx_context')}")
    if not select_parts:
        return ""
    from_table = _q(model_slug or "model_table")
    sql = f'SELECT {", ".join(select_parts)} FROM {from_table}'
    if where_sql_clauses:
        sql += f' WHERE {" AND ".join(where_sql_clauses)}'
    if grain_dims:
        group_cols = [_q(d) for d in grain_dims]
        sql += f' GROUP BY {", ".join(group_cols)}'
    elif (mathematical_members and not mdx_measures) or _sends_bare_measure(mdx_measures, measure_agg, measure_canonical):
        # Bug-10617/10625: the grand-total grain of a bare semi-additive
        # measure is an explicit empty grouping, so the router aggregates it
        # by its rule to one row (no GROUP BY is a row-level read).
        sql += " GROUP BY ()"
    if mathematical_members:
        from src.dax.mdx_mathematical_sql import append_mathematical_projections

        sql = append_mathematical_projections(sql, mathematical_members, empty_measures=empty_measures,
                                             hidden_columns=("mdx_context",) if mathematical_context_only else ())
    if grain_dims:
        # The members of a grain keep the source order on the axis.
        sql += f' ORDER BY {", ".join(_q(d) for d in grain_dims)}'
    return sql


def grain_query_without_measures(
    query: GrainQuery,
    excluded: list[str],
    *,
    mdx_measures: list[str],
    measures_meta: list[dict[str, Any]],
    measure_canonical: dict[str, str],
    where_sql_clauses: list[str],
    model_slug: str,
    mathematical_members: list | None = None,
) -> GrainQuery:
    """The same grain, asked without the *excluded* measures (Bug-10945).

    Used when the query-router reports that a measure has no value at this
    grain (a prior-period figure at a grand total): the other measures are
    still asked for at exactly the planned grain and filter. With no measure
    left the query lists the grain's members only; with no measure and no
    grouping column there is nothing to ask and ``sql`` is empty.
    """
    dropped = {name.casefold() for name in excluded}
    measure_agg = {
        m.get("name", ""): gateway_measure_agg(m)
        for m in measures_meta if m.get("name")
    }
    remaining = [
        m for m in mdx_measures
        if measure_canonical.get(m.lower(), m).casefold() not in dropped
    ]
    return replace(
        query,
        sql=_build_grain_sql(
            query.dim_cols, remaining, measure_agg, measure_canonical,
            where_sql_clauses, model_slug,
            mathematical_members=mathematical_members, empty_measures=excluded,
        ),
    )


def _sends_bare_measure(
    mdx_measures: list[str],
    measure_agg: dict[str, str],
    measure_canonical: dict[str, str],
) -> bool:
    """True when a requested measure is rendered bare (semi-additive)."""
    return any(
        measure_agg.get(measure_canonical.get(m.lower(), m)) == SEMI_ADDITIVE_AGG
        for m in mdx_measures
    )


def add_missing_totals(
    detail: GrainResult, subtotals: list[GrainResult], empty_cells: dict[str, Any],
) -> None:
    """Give every member of a detail with members without data its total rows.

    A member without data beside another field's total is in no total query, so
    its row is added with *empty_cells*. The rows then follow the detail, which
    holds every member in its place.
    """
    captions = detail.caption_columns or {}
    for result in subtotals:
        keys = [column for column in result.query.dim_cols if column not in captions.values()]
        if not keys:
            continue

        def path_of(row: dict[str, Any]) -> tuple:
            return tuple(member_key_identity(row.get(key)) for key in keys)

        shown: dict[tuple, dict[str, Any]] = {}
        for row in detail.rows:
            shown.setdefault(path_of(row), row)
        places = {path: place for place, path in enumerate(shown)}
        present = {path_of(row) for row in result.rows}
        copied = {*keys, *(captions[key] for key in keys if key in captions)}
        added = [
            {column: (row if column in copied else empty_cells).get(column) for column in result.columns}
            for path, row in shown.items() if path not in present
        ]
        if added:
            result.rows = sorted([*result.rows, *added], key=lambda row: places.get(path_of(row), len(places)))


def merge_grain_results(
    detail_result: GrainResult,
    subtotal_results: list[GrainResult],
    hierarchy: SubtotalHierarchy,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Merge detail and subtotal results into hierarchically ordered rows.

    Each row is tagged with SUBTOTAL_LEVEL_KEY and SUBTOTAL_GRAIN_KEY.
    """

    def _tag_rows(gr: GrainResult) -> list[dict[str, Any]]:
        tagged = []
        for row in gr.rows:
            r = dict(row)
            r[SUBTOTAL_LEVEL_KEY] = gr.query.level_name
            r[SUBTOTAL_GRAIN_KEY] = gr.query.grain_ordinal
            tagged.append(r)
        return tagged

    detail_tagged = []
    leaf = hierarchy.levels[-1] if hierarchy.levels else None
    for row in detail_result.rows:
        detail_tagged.append({
            **row,
            SUBTOTAL_LEVEL_KEY: "detail",
            SUBTOTAL_GRAIN_KEY: leaf.ordinal if leaf else 999,
        })

    all_rows = _place_subtotal_rows(detail_tagged, subtotal_results, _tag_rows, [hierarchy])

    hier_dims = [lvl.dim_name for lvl in hierarchy.levels]
    measure_cols: list[str] = []
    for c in detail_result.columns:
        if c not in set(hier_dims):
            measure_cols.append(c)

    non_hier_dims: list[str] = []
    for c in detail_result.query.dim_cols:
        if c not in set(hier_dims):
            non_hier_dims.append(c)

    columns = non_hier_dims + hier_dims + [
        c for c in measure_cols if c not in non_hier_dims
    ]

    return columns, all_rows


def _own_grain(hierarchy: SubtotalHierarchy, subtotals: list[GrainResult]) -> tuple[list[dict[str, Any]], int] | None:
    """The rows grouped by this hierarchy alone, at its lowest such level, and that depth."""
    dims = [level.dim_name for level in hierarchy.levels]
    return next((
        (result.rows, depth)
        for depth in range(len(dims), 0, -1)
        for result in subtotals
        if set(result.query.dim_cols) == set(dims[:depth])
    ), None)


def _member_ranks(
    detail_rows: list[dict[str, Any]],
    subtotals: list[GrainResult],
    hierarchy: SubtotalHierarchy,
    hierarchies: list[SubtotalHierarchy],
) -> dict[tuple, int]:
    """Position of each member path of one hierarchy in the source order.

    The detail is sorted by the fields before this one first, so a member that
    has no value under their first member appears late in it. The grain that
    groups by this hierarchy alone holds every member in the source order, and
    decides wherever the detail does not contradict it. A detail in another
    order (a ranking, an ordered set) keeps its own.
    """
    dims = [level.dim_name for level in hierarchy.levels]

    def ranks(rows: list[dict[str, Any]], depth: int, known: dict[tuple, int]) -> dict[tuple, int]:
        for row in rows:
            path: tuple = ()
            for dim in dims[:depth]:
                path += (member_key_identity(row.get(dim)),)
                known.setdefault(path, len(known))
        return known

    alone = _own_grain(hierarchy, subtotals)
    if alone is None:
        return ranks(detail_rows, len(dims), {})
    rows, depth = alone
    own = ranks(rows, depth, {})
    others = [level.dim_name for other in hierarchies if other is not hierarchy for level in other.levels]
    last: dict[tuple, int] = {}
    for row in detail_rows:
        rank = own.get(tuple(member_key_identity(row.get(dim)) for dim in dims[:depth]))
        beside = tuple(member_key_identity(row.get(dim)) for dim in others)
        if rank is None:
            continue
        if rank < last.get(beside, 0):
            return ranks(detail_rows, len(dims), {})
        last[beside] = rank
    return ranks(detail_rows, len(dims), own)


def _in_listed_order(
    detail_rows: list[dict[str, Any]], hierarchies: list[SubtotalHierarchy], ranks: dict[tuple, int],
    subtotals: list[GrainResult],
) -> list[dict[str, Any]]:
    """The detail with each fixed list in its written order, a ranked list by rank.

    *ranks* is updated for the listed members, so the total rows follow. Without
    a list and a grain of its own, a hierarchy's members keep the order that the
    detail gives them below the members before them (Bug-19665).
    """
    paths = [
        [(hierarchy.hierarchy_name, tuple(member_key_identity(row.get(level.dim_name)) for level in hierarchy.levels))
         for hierarchy in hierarchies]
        for row in detail_rows
    ]
    for index, hierarchy in enumerate(hierarchies):
        places = {key: place for place, key in reversed(list(enumerate(hierarchy.listed_keys)))}
        for row, path in zip(detail_rows, paths):
            if places:
                ranks[path[index]] = places.get(str(row.get(hierarchy.levels[-1].dim_name)), len(places))
    as_returned = {
        index for index, hierarchy in enumerate(hierarchies)
        if not hierarchy.listed_keys and _own_grain(hierarchy, subtotals) is None
    }
    first: dict[tuple, int] = {}
    for position, path in enumerate(paths):
        for index in as_returned:
            first.setdefault(tuple(path[:index + 1]), position)
    order = sorted(range(len(detail_rows)), key=lambda i: [
        first[tuple(paths[i][:index + 1])] if index in as_returned else ranks.get(path, len(ranks))
        for index, path in enumerate(paths[i])
    ])
    return [detail_rows[i] for i in order]


def _place_subtotal_rows(
    detail_rows: list[dict[str, Any]],
    subtotals: list[GrainResult],
    tag_rows,
    hierarchies: list[SubtotalHierarchy],
) -> list[dict[str, Any]]:
    """Insert groups at their first detail position, preserving source order.

    A group is keyed on its coordinates before its first rolled-up level, in
    the order the axis writes its hierarchies, so a rolled-up outer field keeps
    its rows together ahead of its members. Groups inserted at one position
    follow the same hierarchy order: a rolled-up coordinate precedes members,
    and members follow ``_member_ranks``. Keys are never compared as text. Each
    hierarchy is rolled up by its own grain: a field and a hierarchy may share a
    column, and one can stand at its total while the other shows the member.
    """
    first: dict[tuple, int] = {}
    for hierarchy in hierarchies:
        for path, rank in _member_ranks(detail_rows, subtotals, hierarchy, hierarchies).items():
            first[(hierarchy.hierarchy_name, path)] = rank
    if any(hierarchy.listed_keys for hierarchy in hierarchies):
        detail_rows = _in_listed_order(detail_rows, hierarchies, first, subtotals)
    unseen = len(detail_rows)
    prefix_positions: dict[tuple[str, ...], dict[tuple, int]] = {}

    def prefix_position(dims: tuple[str, ...], key: tuple) -> int:
        if dims not in prefix_positions:
            positions: dict[tuple, int] = {}
            for index, row in enumerate(detail_rows):
                if all(dim in row for dim in dims):
                    positions.setdefault(tuple(member_key_identity(row[dim]) for dim in dims), index)
            prefix_positions[dims] = positions
        return prefix_positions[dims].get(key, unseen)

    def prefix_dims(row: dict[str, Any]) -> tuple[str, ...]:
        dims: list[str] = []
        for hierarchy in hierarchies:
            for level in hierarchy.levels:
                if not row_grain_requires_dimension(row, level.dim_name, [hierarchy]):
                    return tuple(dims)
                dims.append(level.dim_name)
        return tuple(dims)

    def placement(row: dict[str, Any]) -> tuple[int, tuple]:
        """Return the insertion position and the order among groups there."""
        dims = prefix_dims(row)
        if any(dim not in row for dim in dims):
            return unseen, ()
        order: list[tuple[int, int]] = []
        for hierarchy in hierarchies:
            path: tuple | None = ()
            for level in hierarchy.levels:
                if path is None or not row_grain_requires_dimension(row, level.dim_name, [hierarchy]):
                    path = None  # this level and every level below it are rolled up
                    order.append((0, 0))
                    continue
                path += (member_key_identity(row.get(level.dim_name)),)
                order.append((1, first.get((hierarchy.hierarchy_name, path), unseen)))
        position = prefix_position(dims, tuple(member_key_identity(row[dim]) for dim in dims))
        return position, tuple(order)

    before: dict[int, list[tuple[tuple, dict[str, Any]]]] = {}
    for subtotal in sorted(subtotals, key=lambda result: len(result.query.dim_cols)):
        for row in tag_rows(subtotal):
            position, order = placement(row)
            before.setdefault(position, []).append((order, row))

    ordered = []
    for index in range(len(detail_rows) + 1):
        ordered.extend(row for _, row in sorted(before.get(index, ()), key=lambda item: item[0]))
        if index < len(detail_rows):
            ordered.append(detail_rows[index])
    return ordered


# ---------------------------------------------------------------------------
# Multi-hierarchy subtotal support (Bug-573)
# ---------------------------------------------------------------------------

SUBTOTAL_GRAIN_PREFIX = "_subtotal_grain_"


GRAIN_ALL = -1


def grain_options_for_hierarchies(
    hierarchies: list[SubtotalHierarchy],
) -> list[list[tuple[int, str, list[str]]]]:
    """The grain options each hierarchy contributes to the requested lattice.

    One list per hierarchy of ``(grain ordinal, level name, GROUP BY dims)``,
    finest first: the detail level, then each intermediate level the client
    asked for, then ``All`` when the requested set held the All member. The
    lattice the client asked for is the Cartesian product of these lists.

    Bug-9862 F6: this is the SINGLE producer of that lattice.
    ``build_multi_subtotal_queries`` plans from it and
    ``rollup_validator.expected_grain_lattice`` proves the response covered it,
    so the planner and its safety net can never disagree about what was asked
    for. A second hand-written copy is exactly how a validator ends up
    certifying the very omission it exists to catch.
    """
    options: list[list[tuple[int, str, list[str]]]] = []
    for h in hierarchies:
        opts: list[tuple[int, str, list[str]]] = []
        finest = h.levels[-1]
        opts.append((finest.ordinal, "detail", [l.dim_name for l in h.levels]))
        if h.leaf_only:  # Bug-9891: one level requested, one grain served
            options.append(opts)
            continue
        for level_idx in range(len(h.levels) - 2, h.first_served - 1, -1):
            level = h.levels[level_idx]
            opts.append((
                level.ordinal, level.name,
                [l.dim_name for l in h.levels[: level_idx + 1]],
            ))
        if h.include_all:  # Bug-9857: no All grain for a level-set expand
            opts.append((GRAIN_ALL, "All", []))
        options.append(opts)
    return options


def build_multi_subtotal_queries(
    *,
    mdx_dims: list[str],
    mdx_measures: list[str],
    where_sql_clauses: list[str],
    model_slug: str,
    measures_meta: list[dict[str, Any]],
    hierarchies: list[SubtotalHierarchy],
    measure_canonical: dict[str, str],
    max_grain_queries: int | None = None,
    mathematical_members: list | None = None,
) -> list[GrainQuery]:
    """Generate the subtotal grains for the requested axis.

    ``CrossJoin`` is a Cartesian product: for ``N`` flat fields on one axis the
    client asked for every combination of ``All``/detail per field, and a real
    engine returns them all - ``NON EMPTY`` is the only thing that removes a
    tuple, and only after the grain has actually been evaluated. Emitting fewer
    grains than requested silently deletes whole subtotal families
    (Bug-9845: 41 of 48 tuples for two flat fields, 76 of 126 for three).

    The all-detail combination is always skipped because the caller's
    original query covers it. (The nested-prefix pruning that the retired
    ``calculated-total`` profile needed, Bug-9244, was removed by Bug-9874.)
    """
    from itertools import product as _product
    from math import prod

    measure_agg: dict[str, str] = {}
    for m_meta in measures_meta:
        mname = m_meta.get("name", "")
        if mname:
            measure_agg[mname] = gateway_measure_agg(m_meta)

    all_hier_dims: set[str] = set()
    for h in hierarchies:
        for lvl in h.levels:
            all_hier_dims.add(lvl.dim_name)
    non_hier_dims = [d for d in mdx_dims if d not in all_hier_dims]

    grain_options = grain_options_for_hierarchies(hierarchies)

    detail_combo = tuple(opts[0] for opts in grain_options)

    # Deep-review F4 / B3: refuse past the budget with a typed error the
    # caller turns into a clear fault. Count before enumerating the lattice.
    planned_count = prod(len(opts) for opts in grain_options) - 1
    if max_grain_queries is not None and planned_count > max_grain_queries:
        raise RollupGrainBudgetExceeded(
            planned_count, max_grain_queries, len(hierarchies),
        )

    queries: list[GrainQuery] = []
    for combo in _product(*grain_options):
        if combo == detail_combo:
            continue

        grain_spec: dict[str, int] = {}
        grain_dims = list(non_hier_dims)
        level_parts: list[str] = []

        for i, (ordinal, level_name, hier_dims) in enumerate(combo):
            grain_spec[hierarchies[i].hierarchy_name] = ordinal
            grain_dims.extend(hier_dims)
            if level_name != "detail":
                level_parts.append(
                    f"{hierarchies[i].hierarchy_name}:{level_name}"
                )

        if all(c[1] == "All" for c in combo):
            label = "Grand Total"
        elif level_parts:
            label = " x ".join(level_parts)
        else:
            label = "subtotal"

        sql = _build_grain_sql(
            grain_dims, mdx_measures, measure_agg, measure_canonical,
            where_sql_clauses, model_slug,
            mathematical_members=mathematical_members,
        )
        queries.append(GrainQuery(
            sql=sql, protocol="jdbc",
            grain_ordinal=sum(c[0] for c in combo),
            level_name=label,
            dim_cols=grain_dims,
            grain_per_hierarchy=grain_spec,
        ))

    return queries


# ---------------------------------------------------------------------------
# Bug-9864: serve the whole lattice in ONE source operation
# ---------------------------------------------------------------------------

# Marker column the query-router projects per grain column. Producer
# (query-router ``api.routes.GROUPING_MARKER_PREFIX`` /
# ``rewrite.source_sql.GROUPING_MARKER_PREFIX``) and consumer (here) MUST derive
# the name identically -- a divergence would make every All row look like a
# member row whose value is NULL.
GROUPING_MARKER_PREFIX = "_grouping__"


def grouping_marker_name(dimension_name: str) -> str:
    """Marker column name the router projects for grain column *dimension_name*."""
    return f"{GROUPING_MARKER_PREFIX}{dimension_name}"


class LatticeUnavailable(Exception):
    """This rollup lattice cannot be served exactly as one grouping-sets query.

    Never a failure: the caller falls back to the bounded one-query-per-grain
    path, which returns exactly the same rows more slowly.
    """


@dataclass
class LatticeQuery:
    """One source operation covering every requested rollup grain.

    ``sql`` is an ordinary GROUP BY query at the UNION of every planned grain --
    the same shape, and the same layering over the persona model query, as the
    per-grain queries it replaces. ``grouping_sets`` rides alongside it on the
    execute request; the router renders the lattice and the markers on top of
    the bound query.

    ``grain_queries`` is the untouched output of ``build_multi_subtotal_queries``.
    Keeping it means ``merge_multi_hierarchy_results``, the LNE post-computation
    and ``rollup_validator`` receive exactly the objects the multi-query path
    produced, so nothing downstream can tell the two paths apart.
    """

    sql: str
    protocol: str
    dim_cols: list[str]
    grouping_sets: list[list[str]]
    grain_queries: list[GrainQuery]


def build_lattice_query(
    grain_queries: list[GrainQuery],
    *,
    mdx_measures: list[str],
    measures_meta: list[dict[str, Any]],
    measure_canonical: dict[str, str],
    where_sql_clauses: list[str],
    model_slug: str,
) -> LatticeQuery:
    """Fold planned per-grain queries into one grouping-sets request.

    Raises :class:`LatticeUnavailable` when the fold would not be exact, so the
    caller keeps the multi-query path rather than returning different rows.
    """
    if not grain_queries:
        raise LatticeUnavailable("no rollup grains planned")

    # Two grains that GROUP BY the same columns are indistinguishable in a
    # single result set: their rows carry identical grouping markers, so the
    # split below could not tell them apart and would drop one grain's rows.
    seen: set[frozenset[str]] = set()
    for q in grain_queries:
        key = frozenset(q.dim_cols)
        if key in seen:
            raise LatticeUnavailable(
                "two planned grains group by the same columns"
            )
        seen.add(key)
        if not q.sql:
            # A measureless grand grain is synthesised in Python by the caller;
            # it has no SQL to fold into the lattice.
            raise LatticeUnavailable("a planned grain has no SQL")

    union_dims: list[str] = []
    for q in grain_queries:
        for d in q.dim_cols:
            if d not in union_dims:
                union_dims.append(d)
    if not union_dims:
        # One flat field asks for exactly one rollup grain: the grand total,
        # grouped by nothing. That grain is planned and served as normal -- it
        # is simply nothing to FOLD. One grain is already one query, and with no
        # grain column there is no GROUPING() marker to split the result by, so
        # folding would turn a working single query into an unsplittable one.
        raise LatticeUnavailable(
            "only one rollup grain, grouped by no columns; nothing to fold"
        )

    measure_agg: dict[str, str] = {}
    for m_meta in measures_meta:
        mname = m_meta.get("name", "")
        if mname:
            measure_agg[mname] = gateway_measure_agg(m_meta)

    if _sends_bare_measure(mdx_measures, measure_agg, measure_canonical):
        raise LatticeUnavailable("semi-additive measures require the router's period rule at each grain")

    sql = _build_grain_sql(
        union_dims, mdx_measures, measure_agg, measure_canonical,
        where_sql_clauses, model_slug,
    )
    if not sql:
        raise LatticeUnavailable("the lattice query produced no SQL")

    return LatticeQuery(
        sql=sql,
        protocol=grain_queries[0].protocol,
        dim_cols=union_dims,
        grouping_sets=[list(q.dim_cols) for q in grain_queries],
        grain_queries=list(grain_queries),
    )


def detail_lattice_query(
    sql: str, protocol: str, grain_queries: list[GrainQuery], **lattice_options,
) -> LatticeQuery:
    """Use the ordinary detail statement if it also describes the rollup scope."""
    from sqlglot import exp, parse_one
    from sqlglot.errors import SqlglotError

    try:
        detail = parse_one(sql, read="postgres")
    except SqlglotError as exc:
        raise LatticeUnavailable("detail SQL could not be parsed") from exc
    group = detail.args.get("group")
    order = detail.args.get("order")
    if (
        not isinstance(detail, exp.Select) or protocol != "jdbc" or not group or not order
        or any(not isinstance(column, exp.Column) for column in group.expressions)
        or any(not isinstance(item.this, exp.Column) for item in order.expressions)
    ):
        raise LatticeUnavailable("detail needs an ordered, plain grouping grain")
    dimensions = [column.name for column in group.expressions]
    if not dimensions or any(item.this.name not in dimensions for item in order.expressions):
        raise LatticeUnavailable("detail order depends on a non-grouping column")
    detail_grain = GrainQuery(sql, protocol, 0, "detail", dimensions)
    lattice = build_lattice_query([detail_grain, *grain_queries], **lattice_options)
    expected = parse_one(lattice.sql, read="postgres")
    actual = detail.copy()
    for candidate in (actual, expected):
        candidate.set("order", None)
        candidate.set("expressions", sorted(candidate.expressions, key=lambda item: item.sql()))
        group = candidate.args.get("group")
        group.set("expressions", sorted(group.expressions, key=lambda item: item.sql()))
    if actual != expected:
        raise LatticeUnavailable("detail and subtotal projections or filters differ")
    # Use the actual ORDER BY on the combined query. The split preserves
    # that order within the detail grain, even when subtotal keys are NULL.
    return replace(lattice, sql=sql)


def _marker_is_aggregated(value: Any) -> bool:
    """True when a GROUPING() marker says the column was rolled up (All).

    The marker, never the column's own NULL-ness, decides the grain. A member
    whose value IS NULL is a real member and must stay one; reading NULL as All
    is how a "(blank)" row silently becomes the grand total.
    """
    if value is None:
        raise LatticeUnavailable("a grouping marker came back NULL")
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return value == 1
    text = str(value).strip().lower()
    if text in ("1", "true", "t"):
        return True
    if text in ("0", "false", "f"):
        return False
    raise LatticeUnavailable(f"unrecognised grouping marker value {value!r}")


def split_lattice_results(
    lattice: LatticeQuery,
    columns: list[str],
    rows: list[dict[str, Any]],
    caption_columns: dict[str, str] | None = None,
) -> list[GrainResult]:
    """Split one lattice result set back into per-grain results.

    Each row's grouping markers name the columns it was actually grouped by;
    that set identifies exactly one planned grain. The returned results are
    indistinguishable from the ones the per-grain queries produced, which is
    what lets the merge, the LNE overrides and the validator stay untouched.
    """
    markers = {d: grouping_marker_name(d) for d in lattice.dim_cols}
    missing = [m for m in markers.values() if m not in columns]
    if missing:
        raise LatticeUnavailable(
            f"grouping markers missing from the result: {missing}"
        )

    # The router groups each caption companion with its key, so it also
    # returns that companion's marker; the key's marker already decides.
    marker_names = set(markers.values()) | {
        grouping_marker_name(companion) for companion in (caption_columns or {}).values()
    }
    measure_cols = [
        c for c in columns
        if c not in marker_names and c not in set(lattice.dim_cols)
    ]

    by_key: dict[frozenset[str], GrainQuery] = {
        frozenset(q.dim_cols): q for q in lattice.grain_queries
    }
    buckets: dict[frozenset[str], list[dict[str, Any]]] = {
        k: [] for k in by_key
    }

    for row in rows:
        grouped = frozenset(
            d for d in lattice.dim_cols
            if not _marker_is_aggregated(row.get(markers[d]))
        )
        if grouped not in by_key:
            raise LatticeUnavailable(
                f"result row grouped by {sorted(grouped)}, which is not a "
                "planned grain"
            )
        q = by_key[grouped]
        if any(d not in row for d in q.dim_cols):
            raise LatticeUnavailable("a result row is missing a grouped dimension")
        out = {d: row[d] for d in q.dim_cols}
        for m in measure_cols:
            out[m] = row.get(m)
        buckets[grouped].append(out)

    return [
        GrainResult(
            query=q,
            columns=list(q.dim_cols) + measure_cols,
            rows=buckets[frozenset(q.dim_cols)],
            caption_columns=dict(caption_columns or {}),
        )
        for q in lattice.grain_queries
    ]


def merge_multi_hierarchy_results(
    detail_result: GrainResult,
    subtotal_results: list[GrainResult],
    hierarchies: list[SubtotalHierarchy],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Merge detail and subtotal results for multiple hierarchies."""

    def _tag_rows(gr: GrainResult) -> list[dict[str, Any]]:
        tagged = []
        for row in gr.rows:
            r = dict(row)
            r[SUBTOTAL_LEVEL_KEY] = gr.query.level_name
            r[SUBTOTAL_GRAIN_KEY] = gr.query.grain_ordinal
            if gr.query.grain_per_hierarchy:
                for hname, ordinal in gr.query.grain_per_hierarchy.items():
                    r[SUBTOTAL_GRAIN_PREFIX + hname] = ordinal
            tagged.append(r)
        return tagged

    detail_tagged = []
    detail_grain_spec: dict[str, int] = {}
    for h in hierarchies:
        detail_grain_spec[h.hierarchy_name] = h.levels[-1].ordinal

    for row in detail_result.rows:
        r = dict(row)
        r[SUBTOTAL_LEVEL_KEY] = "detail"
        r[SUBTOTAL_GRAIN_KEY] = sum(
            h.levels[-1].ordinal for h in hierarchies
        )
        for hname, ordinal in detail_grain_spec.items():
            r[SUBTOTAL_GRAIN_PREFIX + hname] = ordinal
        detail_tagged.append(r)

    all_rows = _place_subtotal_rows(detail_tagged, subtotal_results, _tag_rows, hierarchies)

    all_hier_dims: list[str] = []
    hier_dim_set: set[str] = set()
    for h in hierarchies:
        for lvl in h.levels:
            if lvl.dim_name not in hier_dim_set:
                all_hier_dims.append(lvl.dim_name)
                hier_dim_set.add(lvl.dim_name)

    non_hier_dims: list[str] = []
    for c in detail_result.query.dim_cols:
        if c not in hier_dim_set:
            non_hier_dims.append(c)

    measure_cols: list[str] = []
    seen = set(non_hier_dims) | hier_dim_set
    for c in detail_result.columns:
        if c not in seen:
            measure_cols.append(c)

    columns = non_hier_dims + all_hier_dims + measure_cols
    return columns, all_rows
