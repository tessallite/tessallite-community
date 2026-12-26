"""
MDX calculated member evaluator.

Evaluates WITH MEMBER expressions using base measure values from query results.
Supports Excel's Show Values As patterns:
  - % of Grand Total, % of Parent
  - % of Row Total, % of Column Total (Bug-8206)
  - Difference From, % Difference From (absolute or relative
    PrevMember/NextMember/Lag/Lead reference member)
  - Running Total
  - Rank (Smallest/Largest)
  - Index (value vs the average of the displayed members)

% of Row / Column Total (Bug-8206) hold the FIXED axis dims constant and total
the base measure over the OTHER axis's members — % of Parent generalised to an
arbitrary fixed-dim subset. The row/col axis split is threaded in from the caller
so the evaluator knows which dims are pinned versus summed over; when the split
is unknown the cells are blanked (fail closed), never mis-computed.

For a NON-ADDITIVE base measure (avg / count_distinct) the % of Grand Total /
Parent / Row Total / Column Total denominator is the measure re-aggregated at the
wider grain (a router re-query), never the sum of the already-aggregated leaf
cells, which would be a sum-of-averages and mathematically wrong (F-002-04).
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from decimal import Context, Decimal, InvalidOperation, localcontext
from typing import Any

from shared.aggregate_quantiles import QUANTILE_STAT_TYPES
from shared.connector_qualify import quote_identifier, quote_literal
from shared.named_list_members import mdx_member_value as _normalize_member_value
from shared.schemas.measure_kinds import is_derived, is_time_variant
from shared.semantic.hierarchy_resolver import BLANK_MEMBER
from shared.typed_member_ref import PREFIX as TYPED_KEY_PREFIX
from shared.typed_member_ref import decode_member_key_token, encode_member_key_token
from src.dax.mdx_member_metadata import (
    apply_member_metadata,
    classify_member_metadata,
)
from src.dax.mdx_mathematical_sql import requires_mathematical_routing
from src.dax.member_uname import (
    CalculatedGroupKey,
    calc_group_declared_path,
    calc_group_reference_path,
    is_plain_member_reference,
    is_reserved_calc_group_reference,
    member_key_identity,
    member_key_paths_equal,
    member_uname_typed_key_mask,
    parse_member_uname,
    resolve_legacy_member_key_path,
)
from src.dax.ts_mdx_parser import (
    decode_mdx_string,
    embedded_expressions,
    expression_references,
    parse_mdx,
    parse_mdx_expression,
    parse_mdx_calc_expression,
    statement_expression_nodes,
    statement_references,
)

logger = logging.getLogger(__name__)

# F-002-01 (Bug-6065): marker key stamped on synthetic rows produced by an
# ``Aggregate({...})`` custom-group calc member. These rows are summaries, not
# detail peers, so every grain-sensitive Show-Values-As evaluator must exclude
# them from its denominator / peer / ranking set (otherwise the group's total
# is double-counted, e.g. a 100/1000 leaf shows 100/1300). The group row still
# receives its OWN percentage/index, computed against the clean peer set.
CALC_GROUP_ROW_KEY = "_calc_group_row"


def row_calc_group_key(row: Mapping[str, Any], dim_col: str) -> CalculatedGroupKey | None:
    """Return the reserved calculated-group identity stamped on *row* for *dim_col*."""
    groups = row.get(CALC_GROUP_ROW_KEY)
    if isinstance(groups, Mapping):
        key = groups.get(dim_col)
        if isinstance(key, CalculatedGroupKey):
            return key
    return None


def row_member_key(row: Mapping[str, Any], dim_col: str) -> Any:
    """Return a row's member identity value for *dim_col*.

    Synthetic custom-group cells return their reserved :class:`CalculatedGroupKey`;
    genuine source cells return their typed source value unchanged.
    """
    group_key = row_calc_group_key(row, dim_col)
    if group_key is not None:
        return group_key
    return row.get(dim_col)


class _RolledUp:
    """The coordinate of a field a total row covers whole; never a member, not even a blank one."""

    def __repr__(self) -> str:
        return "<all members>"


ROLLED_UP = _RolledUp()


def _group_partition(
    row: Mapping[str, Any], other_dims: list[str], rollups: list | None,
) -> tuple[tuple, list[str]]:
    """A custom group's partition for *row*, and the fields that pin it.

    A total row pins only the fields of its own grain: a field it covers whole
    is ``ROLLED_UP`` in the key and is no pin at all.
    """
    from src.dax.subtotal_engine import dimension_in_row_grain

    pinned = [d for d in other_dims if not rollups or dimension_in_row_grain(row, d, rollups)]
    return tuple(
        _aggregate_partition_token(row_member_key(row, d)) if d in pinned else ROLLED_UP
        for d in other_dims
    ), pinned


def _group_source_rows(
    rows: list[dict[str, Any]], target_dim: str, in_group: Callable[[dict], bool],
    rollups: list | None,
) -> list[dict[str, Any]]:
    """The rows a custom group is built from: its members, at every grain that shows them.

    A row that covers the group's own field whole belongs to no member. Without
    the statement's rollups the grain of a total row is unknown: detail only.
    """
    from src.dax.subtotal_engine import dimension_in_row_grain, select_detail_rows

    if rollups:
        rows = [row for row in rows if dimension_in_row_grain(row, target_dim, rollups)]
    else:
        rows = select_detail_rows(rows)
    return [row for row in rows if row_calc_group_key(row, target_dim) is None and in_group(row)]


def _row_grain(row: Mapping[str, Any]) -> dict[str, Any]:
    """The grain markers the subtotal engine stamped on *row*."""
    from src.dax.subtotal_engine import (
        SUBTOTAL_GRAIN_KEY, SUBTOTAL_GRAIN_PREFIX, SUBTOTAL_LEVEL_KEY,
    )

    return {
        key: value for key, value in row.items()
        if key in (SUBTOTAL_LEVEL_KEY, SUBTOTAL_GRAIN_KEY) or key.startswith(SUBTOTAL_GRAIN_PREFIX)
    }


# Key prefix of a running total's governed member sequence in
# ``relative_member_sequences`` (the other keys are hierarchy names).
RUNNING_TOTAL_SEQUENCE_PREFIX = "\x00running_total\x00"


def _aggregate_partition_token(value: Any) -> Any:
    """Hash/equality key for an Aggregate partition without display coercion."""
    if isinstance(value, str):
        return value
    return member_key_identity(value)


def _custom_group_agg_info(m_meta: dict[str, Any]) -> tuple[str, bool]:
    """Return the owner aggregate and whether a custom group needs its result.

    A standard MIN or MAX can combine extrema if the metadata permits it.
    Other measures need the owner unless their cells can be summed.
    """
    from src.dax.subtotal_engine import gateway_measure_agg, gateway_measure_is_additive

    agg = gateway_measure_agg(m_meta).lower()
    # Extrema combine by MIN or MAX, subject to all other additivity rules.
    shape = {**m_meta, "default_agg": "sum"} if agg in {"min", "max"} else m_meta
    return agg, not gateway_measure_is_additive(shape)


def _nonadditive_measure_names(
    measures_meta: list[dict[str, Any]] | None, calc_members: list[CalcMember],
) -> set[str]:
    from src.dax.subtotal_engine import gateway_measure_is_additive

    model_measures = {
        measure["name"].lower() for measure in measures_meta or []
        if measure.get("name") and not gateway_measure_is_additive(measure)
    }
    # Workbook measures have no model additivity contract. Even an arithmetic
    # reference may depend on a ratio several declarations upstream, so require
    # evaluation at the requested grain for the whole operand.
    return model_measures | {
        calc.name.lower() for calc in calc_members if _is_workbook_measure(calc)
    }


def _axis_order_key_fn(rows: list[dict], dim: str):
    """Return each member's first-appearance position in the routed axis rows.

    Relative navigation and running totals use the order returned by the model
    owner. Captions do not provide an alternate ordering contract.
    """
    ordinal: dict[tuple, int] = {}
    for r in rows:
        mv = member_key_identity(r.get(dim)) if dim else ()
        if mv not in ordinal:
            ordinal[mv] = len(ordinal)

    def _key(r: dict) -> tuple:
        mv = member_key_identity(r.get(dim)) if dim else ()
        return (ordinal.get(mv, len(ordinal)),)

    return _key


@dataclass
class CalcMember:
    """A parsed calculated member ready for evaluation."""
    name: str
    expression: str
    format_string: str = ""
    base_measure: str = ""
    calc_type: str = "custom"
    rank_ordinal: bool = False
    rank_set_order: bool = False
    index_dimension: str = ""
    index_hierarchy: str = ""
    index_level: str = ""
    ref_member_parts: list[str] = field(default_factory=list)
    # Bug-3619 (round-1 review F-P4b1-01 correction): ancestor-key constraints
    # for a composite-key reference member (``&[k0]&[k1]...&[kn]``). The key
    # path is ancestor-first, so ``kn`` is the named level's key and ``k0..kn-1``
    # belong to progressively shallower ANCESTOR levels.
    #
    # The member uname alone carries no ancestor LEVEL names, so the parser
    # cannot tag each ancestor key with its level here. Instead each entry is
    # ``(depth_above_named_level, key)`` where depth 1 is the immediate parent,
    # 2 its grandparent, and so on. ``_difference_ref_scope`` resolves each
    # ancestor key to the result column that sits ``depth`` positions above the
    # named-level column in ``dim_cols`` (the levels in their natural order),
    # so the ancestor filter scopes to the correct column rather than the
    # self-referential named level.
    ref_ancestor_filters: list[tuple[int, str]] = field(default_factory=list)
    # Bug-6067: a RELATIVE reference member (PrevMember / NextMember / Lag(n) /
    # Lead(n)) carries no fixed member key, so the absolute-reference resolver
    # (``_extract_difference_ref``) returns nothing and the column renders all
    # blank. A non-empty ``ref_offset_dim`` marks that a relative navigation was
    # detected; the difference is evaluated against the member ``ref_offset``
    # positions away (negative = backward) along the ordered members of
    # ``ref_offset_dim``, partitioned by the other dims. ``ref_offset`` may
    # legitimately be 0 (Lag(0)/Lead(0) = self -> zero difference), so routing
    # keys off ``ref_offset_dim``, never off ``ref_offset`` truthiness.
    ref_offset: int = 0
    ref_offset_dim: str = ""
    solve_order: int = 0
    dim_name: str = ""
    # The complete parser-owned WITH MEMBER path. Dimension custom-group
    # selection must match this identity, not only the final caption, because
    # two hierarchies can declare the same synthetic member name.
    member_path: tuple[tuple[str, str, bool], ...] = field(default_factory=tuple)
    aggregate_members: list[Any] = field(default_factory=list)
    aggregate_member_key_masks: list[tuple[bool, ...]] = field(default_factory=list)
    aggregate_member_references: list[str] = field(default_factory=list)
    # Bug-10846: each Aggregate member's key path, ancestor first. A member of a
    # lower hierarchy level carries its parents' keys (&[2025]&[1]).
    aggregate_member_keys: list[list[Any]] = field(default_factory=list)
    # Bug-10845: "difference from parent" reads the same parent total as
    # percent of parent and subtracts it instead of dividing by it.
    parent_difference: bool = False
    aggregate_numeric_expression: Any = None
    aggregate_outer_expression: Any = None
    aggregate_operand_name: str = ""
    contextual_outer_expression: Any = None
    contextual_operand_name: str = ""
    contextual_numerator_expression: Any = None
    # F-002-07 (adversarial R3 F1): for a pct_grand_total, the set of hierarchy /
    # dimension names the denominator pins to its (All) member. Excel emits a TRUE
    # grand total by pinning EVERY queried hierarchy to (All); a "% of Row Total" /
    # "% of Column Total" pins only a PROPER SUBSET (one axis), which is a
    # different quantity. The classifier cannot see the axis layout, so it records
    # the pinned names here and the evaluator (which knows dim_cols) rejects the
    # subset case as the unsupported axis-total shape instead of silently
    # computing a grand-total ratio. Empty means "no explicit hierarchy pin"
    # (e.g. the ``.AllMembers`` form), which stays a grand total.
    grand_total_all_dims: list[str] = field(default_factory=list)
    # Bug-8206: for a ``pct_row_total`` / ``pct_col_total`` member the set of
    # hierarchy / dimension names the denominator's axis set names explicitly
    # (the ``.CurrentMember ... .Members`` form). Empty for the ``Axis(0)`` /
    # ``Axis(1)`` form, where the axis is identified positionally instead
    # (``axis_total_axis``). The evaluator maps these names to the pivot's
    # row-axis / column-axis dim_cols to decide which dims are held fixed (the
    # "pinned" partition) versus summed over (the axis being totalled). This is a
    # generalised % of Parent: the denominator is the base measure summed over the
    # peers that share the partition-dim values, re-queried at grain when the base
    # measure is non-additive.
    axis_total_denom_dims: list[str] = field(default_factory=list)
    # Bug-8206: 0 = Axis(0)/columns referenced in the denominator (a ROW total,
    # summed across columns), 1 = Axis(1)/rows (a COLUMN total). -1 when the shape
    # named its axis by hierarchy (``axis_total_denom_dims``) rather than Axis(n).
    axis_total_axis: int = -1
    # Bug-10150: for a ``member_metadata`` member, which member's identity is
    # being asked for and which property of it. Both empty for every other type.
    meta_member_uname: str = ""
    meta_property: str = ""


def parse_calc_members(with_members: list, *, before_set_reduction: bool = False) -> list[CalcMember]:
    """Parse calculations; pre-reduction checks only owned context shortcuts."""
    result: list[CalcMember] = []
    for wm in with_members:
        expr = wm.expression
        # Count/Item cardinality probes belong to the set-position owner and
        # are reduced before ordinary calculation classification. Validate the
        # rank, running total, index and axis-total owners before those probes.
        if before_set_reduction and not any(
            node.kind == "call" and node.name.casefold()
            in {"rank", "running", "sum", "average", "avg", "axis"}
            for parsed in embedded_expressions(expr, include_single_quoted_bodies=False)
            for node in parsed.walk()
        ):
            continue
        fmt = wm.properties.get("FORMAT_STRING", "")
        so_raw = wm.properties.get("SOLVE_ORDER", "0")
        try:
            solve_order = int(so_raw)
        except (ValueError, TypeError):
            solve_order = 0

        name_segments = _calc_member_name_segments(wm.name)
        is_measure_member = (
            bool(name_segments)
            and name_segments[0].text.casefold() == "measures"
        )
        if not name_segments:
            is_measure_member = wm.name.startswith("[Measures]")
        is_dim_member = not is_measure_member
        if is_dim_member:
            dim_name, member_name = _extract_dim_member_name(wm.name)
            calc = CalcMember(
                name=member_name,
                expression=expr,
                format_string=fmt,
                solve_order=solve_order,
                dim_name=dim_name,
                member_path=tuple(
                    (segment.kind, segment.text.casefold(), segment.dotted)
                    for segment in name_segments
                ),
            )
            _classify_dim_expression(calc)
        else:
            name = _extract_member_name(wm.name)
            calc = CalcMember(
                name=name,
                expression=expr,
                format_string=fmt,
                solve_order=solve_order,
            )
            _classify_expression(calc)

        result.append(calc)

    return result


@dataclass(frozen=True)
class SelectedAggregateMember:
    """One directly selected Aggregate calculated-group occurrence on an axis."""

    calc: CalcMember
    has_full_level: bool
    ref: Any
    ancestor_keys: tuple[Any, ...] = ()
    ancestor_typed_mask: tuple[bool, ...] = ()
    explicit_ordinary_refs: tuple[Any, ...] = ()
    set_span: tuple[int, int] = (-1, -1)
    is_reserved: bool = False


def calc_matches_group_ref(calc: CalcMember, segments) -> bool:
    """Whether parsed reference *segments* target *calc*'s Aggregate declaration."""
    if not calc.member_path or not segments:
        return False
    norm = calc_group_reference_path(segments)
    if norm == calc.member_path:
        return True
    if not is_reserved_calc_group_reference(segments):
        return False
    declared = calc_group_declared_path(calc.member_path)
    return norm == declared or (
        len(declared) == 3
        and len(norm) == 4
        and norm[:2] == declared[:2]
        and norm[-1] == declared[-1]
    )


def _is_explicit_ordinary_member_ref(ref, hierarchy_prefix: tuple[tuple[str, str, bool], ...]) -> bool:
    """Whether *ref* is an explicit ordinary member reference of *hierarchy_prefix*."""
    segments = getattr(ref, "segments", ())
    if len(segments) < 3:
        return False
    if any(seg.kind not in {"name", "key"} for seg in segments):
        return False
    if is_reserved_calc_group_reference(segments):
        return False
    prefix = tuple((seg.kind, seg.text.casefold(), seg.dotted) for seg in segments[:2])
    if prefix != hierarchy_prefix:
        return False
    _hier, _level, grammar, keys = parse_member_uname(ref.text)
    if grammar in {"key", "caption"} and keys and not any(
        isinstance(key, CalculatedGroupKey) for key in keys
    ):
        return True
    return False


def selected_aggregate_axis_members(
    axis_expr: str,
    calc_members: list[CalcMember],
) -> list[SelectedAggregateMember]:
    """Return directly selected Aggregate occurrences, ancestor paths and mixed-set peers.

    Preserves every selected calculated-group occurrence (including multiple
    ancestor-qualified occurrences of one multi-level declaration) and records
    any explicitly selected ordinary members appearing in the same axis set so
    governed population construction and response filtering keep displayed
    members separate from calculation-only inputs.
    """
    if not axis_expr or not calc_members:
        return []
    agg_calcs = [
        calc for calc in calc_members
        if calc.calc_type == "aggregate_set"
        and calc.aggregate_members
        and calc.member_path
    ]
    if not agg_calcs:
        return []
    parsed = parse_mdx_expression(axis_expr)
    if parsed.has_error:
        raise ValueError(
            "The MDX axis could not be parsed to resolve a selected calculated "
            "member."
        )

    def direct_ref(node):
        while node.kind == "group":
            grouped = node.args()
            if len(grouped) != 1 or len(grouped[0]) != 1:
                return None
            node = grouped[0][0]
        return node if node.kind == "ref" else None

    def match_calc(node) -> CalcMember | None:
        return next(
            (calc for calc in agg_calcs if calc_matches_group_ref(calc, node.segments)),
            None,
        )

    references = [
        ref.node
        for ref in expression_references(
            axis_expr,
            include_single_quoted_bodies=False,
            require_valid_embedded=True,
        )
        if ref.node.kind == "ref"
    ]
    from src.dax.subtotal_engine import drilled_all_hierarchy

    sets: list[tuple[Any, list[Any], bool]] = []
    drilled_levels: dict[int, set[tuple]] = {}
    for node in parsed.walk():
        if node.kind != "set":
            continue
        refs: list[Any] = []
        has_non_ref = False
        for arg in node.args():
            if not arg:
                continue
            ref = direct_ref(arg[0]) if len(arg) == 1 else None
            if ref is not None:
                refs.append(ref)
                continue
            # Excel's own axis form: the All member and every member below it.
            drilled = drilled_all_hierarchy(arg[0]) if len(arg) == 1 else None
            if drilled is not None:
                drilled_levels.setdefault(node.start, set()).add(drilled)
            else:
                has_non_ref = True
        if refs:
            sets.append((node, refs, has_non_ref))

    # Every referenced Aggregate calculation must appear as a direct set member.
    for calc in agg_calcs:
        if not any(calc_matches_group_ref(calc, ref.segments) for ref in references):
            continue
        if not any(
            calc_matches_group_ref(calc, ref.segments)
            for _set_node, refs, _has_non_ref in sets
            for ref in refs
        ):
            raise ValueError(
                "A selected Aggregate calculated member must be a direct member "
                "of an axis set so its source members can be applied safely."
            )

    selected: list[SelectedAggregateMember] = []
    seen_ref_spans: set[tuple[int, int]] = set()
    for set_node, refs, has_non_ref in sets:
        matched_pairs = [
            (ref, calc)
            for ref in refs
            if (calc := match_calc(ref)) is not None
        ]
        if not matched_pairs:
            continue
        matched_spans = {(ref.start, ref.end) for ref, _ in matched_pairs}
        hierarchy_prefixes = {calc.member_path[:2] for _, calc in matched_pairs}
        if len(hierarchy_prefixes) != 1:
            raise ValueError(
                "An Aggregate calculated member cannot be combined with other "
                "explicit members in the same axis set; the selection cannot be "
                "represented without changing its member population."
            )
        hierarchy_prefix = next(iter(hierarchy_prefixes))

        def _is_full_level_ref(ref) -> bool:
            if not ref.segments or ref.segments[-1].kind != "ident":
                return False
            if ref.segments[-1].text.casefold() not in {"members", "allmembers"}:
                return False
            prefix = tuple(
                (segment.kind, segment.text.casefold(), segment.dotted)
                for segment in ref.segments[:-1]
            )
            return any(
                prefix == declared[:-1]
                or (len(declared) == 3 and len(prefix) == 3 and prefix[:2] == declared[:2])
                for declared in (
                    calc_group_declared_path(calc.member_path) for _, calc in matched_pairs
                )
            )

        drilled = drilled_levels.get(set_node.start, set())
        if drilled - {hierarchy_prefix}:
            has_non_ref = True
        has_full_level = hierarchy_prefix in drilled or any(_is_full_level_ref(ref) for ref in refs)
        explicit_ordinary: list[Any] = []
        if not has_full_level:
            if has_non_ref:
                raise ValueError(
                    "An Aggregate calculated member cannot be combined with other "
                    "explicit members in the same axis set; the selection cannot be "
                    "represented without changing its member population."
                )
            for ref in refs:
                if (ref.start, ref.end) in matched_spans:
                    continue
                if _is_explicit_ordinary_member_ref(ref, hierarchy_prefix):
                    explicit_ordinary.append(ref)
                    continue
                raise ValueError(
                    "An Aggregate calculated member cannot be combined with other "
                    "explicit members in the same axis set; the selection cannot be "
                    "represented without changing its member population."
                )

        set_span = (set_node.start, set_node.end)
        ordinary_tuple = tuple(explicit_ordinary)
        for ref, calc in matched_pairs:
            span = (ref.start, ref.end)
            if span in seen_ref_spans:
                continue
            seen_ref_spans.add(span)
            reserved = is_reserved_calc_group_reference(ref.segments)
            ancestor_keys: tuple[Any, ...] = ()
            ancestor_mask: tuple[bool, ...] = ()
            if reserved:
                _hier, _level, _grammar, parsed_keys = parse_member_uname(ref.text)
                if len(parsed_keys) > 1:
                    ancestor_keys = tuple(parsed_keys[:-1])
                    mask = member_uname_typed_key_mask(ref.text)
                    ancestor_mask = (
                        tuple(mask[:-1])
                        if len(mask) == len(parsed_keys)
                        else (False,) * len(ancestor_keys)
                    )
            selected.append(SelectedAggregateMember(
                calc=calc,
                has_full_level=has_full_level,
                ref=ref,
                ancestor_keys=ancestor_keys,
                ancestor_typed_mask=ancestor_mask,
                explicit_ordinary_refs=ordinary_tuple,
                set_span=set_span,
                is_reserved=reserved,
            ))
    return selected


def plain_aggregate_group_references(
    statement: str,
    calc_members: list[CalcMember],
) -> list[tuple[CalcMember, tuple[Any, ...], str, Any]]:
    """Return non-declared plain member references matching an Aggregate group.

    Excludes declaration LHS names, the group's own Aggregate(...) definition
    body, level/children expansions, explicit key references (.&[...]), and
    reserved calculated-group identities.
    """
    agg_calcs = [
        calc for calc in calc_members
        if calc.calc_type == "aggregate_set"
        and calc.aggregate_members
        and calc.member_path
    ]
    if not statement or not agg_calcs:
        return []
    parsed = parse_mdx(statement)
    if parsed.has_error:
        return []
    by_path = {calc.member_path: calc for calc in agg_calcs}
    excluded_spans: list[tuple[int, int]] = []
    for wm in parsed.with_members:
        if wm.name_span[0] >= 0:
            excluded_spans.append(wm.name_span)
        wm_segs = _calc_member_name_segments(wm.name)
        wm_path = tuple((seg.kind, seg.text.casefold(), seg.dotted) for seg in wm_segs)
        if wm_path in by_path and wm.span[0] >= 0:
            excluded_spans.append(wm.span)

    refs: dict[tuple[int, int], Any] = {}
    for reference in statement_references(statement):
        if not reference.declared and reference.node.kind == "ref":
            refs[(reference.node.start, reference.node.end)] = reference.node
    for expression in statement_expression_nodes(statement) or ():
        for node in expression.walk():
            if node.kind == "ref":
                refs.setdefault((node.start, node.end), node)

    matches: list[tuple[CalcMember, tuple[Any, ...], str, Any]] = []
    for (start, end), node in sorted(refs.items()):
        if any(s <= start and end <= e for s, e in excluded_spans):
            continue
        first_ident = next(
            (i for i, seg in enumerate(node.segments) if seg.kind == "ident"),
            len(node.segments),
        )
        if (
            first_ident < len(node.segments)
            and node.segments[first_ident].text.casefold() in {"members", "allmembers", "children"}
        ):
            continue
        address = tuple(node.segments[:first_ident])
        if not is_plain_member_reference(address):
            continue
        norm = calc_group_reference_path(address)
        calc = by_path.get(norm)
        if calc is None:
            continue
        ref_text = (
            node.text
            if first_ident == len(node.segments)
            else ".".join(
                f"[{seg.text.replace(']', ']]')}]" for seg in address
            )
        )
        matches.append((calc, address, ref_text, node))
    return matches


def ambiguous_plain_calc_group_error(ref_text: str, calc: CalcMember) -> ValueError:
    """Clear refusal when a plain reference matches both a visible flat member and a group."""
    hierarchy = ""
    parsed = parse_mdx_expression(ref_text)
    if not parsed.has_error and parsed.nodes and parsed.nodes[0].kind == "ref":
        segs = parsed.nodes[0].segments
        if len(segs) >= 2:
            hierarchy = (
                f"[{segs[0].text.replace(']', ']]')}]."
                f"[{segs[1].text.replace(']', ']]')}]"
            )
    key_hint = (
        f"'{hierarchy}.&[{calc.name.replace(']', ']]')}]'"
        if hierarchy else "an explicit key reference (.&[...])"
    )
    return ValueError(
        f"Ambiguous plain member reference '{ref_text}': both a visible flat member "
        f"and the calculated group '{calc.name}' share this name. Use an explicit key "
        f"reference (for example, {key_hint}) for the original member, the reserved "
        f"calculated-group unique name for the calculated group, or give the "
        f"calculated group a distinct name."
    )


def filter_aggregate_group_paths_by_ancestors(
    paths: list[tuple[tuple[str, Any], ...]],
    ancestor_keys: tuple[Any, ...],
    ancestor_typed_mask: tuple[bool, ...] = (),
) -> list[tuple[tuple[str, Any], ...]]:
    """Restrict multi-level Aggregate group paths to one selected ancestor coordinate."""
    if not ancestor_keys:
        return list(paths)
    if not paths:
        return []
    expected_depth = len(paths[0]) - 1
    if len(ancestor_keys) != expected_depth:
        raise ValueError(
            "A calculated group reference carries an ancestor path that does not "
            "match its hierarchy level."
        )
    mask = ancestor_typed_mask if len(ancestor_typed_mask) == expected_depth else (False,) * expected_depth
    if all(mask):
        target = ancestor_keys
    else:
        candidate_ancestors = [tuple(key for _, key in path[:-1]) for path in paths]
        target = resolve_legacy_member_key_path(
            ancestor_keys,
            row_paths=candidate_ancestors,
            typed_key_mask=mask,
        )
    return [
        path for path in paths
        if member_key_paths_equal([key for _, key in path[:-1]], target)
    ]


def _calc_member_identity(calc: CalcMember) -> tuple[tuple[str, str, bool], ...]:
    return calc.member_path or (
        ("name", (calc.dim_name or "Measures").casefold(), False),
        ("name", calc.name.casefold(), True),
    )


def calculation_measure_dependencies(
    declared: dict[str, str], requested: list[str],
) -> tuple[list[str], list[str]]:
    """Physical inputs and reachable workbook measures for one calculation context.

    Detail translation, auxiliary reads and operand evaluation share this closure.
    Declaration order is retained; the evaluator owns dependency/solve ordering.
    """
    from src.dax.mdx_statement import _mdx_measure_refs_any_form

    declared_lower = {name.casefold(): name for name in declared}
    used = [declared_lower[name.casefold()] for name in requested if name.casefold() in declared_lower]
    measures = [name for name in requested if name.casefold() not in declared_lower]
    have = {name.casefold() for name in measures}
    seen = {name.casefold() for name in used}
    frontier = list(used)
    while frontier:
        for ref in _mdx_measure_refs_any_form(declared[frontier.pop()]):
            low = ref.casefold()
            if low in declared_lower:
                if low not in seen:
                    seen.add(low)
                    frontier.append(declared_lower[low])
            elif low not in have:
                measures.append(ref)
                have.add(low)
    return measures, [name for name in declared if name.casefold() in seen]


def calculation_operand_dependencies(
    measure: str, calc_members: list[CalcMember],
) -> tuple[list[str], list[CalcMember]]:
    """Resolve an operand without ever treating a workbook measure as a model field."""
    measures = [calc for calc in calc_members if _is_workbook_measure(calc)]
    inputs, names = calculation_measure_dependencies(
        {calc.name: calc.expression for calc in measures}, [measure] if measure else [],
    )
    reachable = {name.casefold() for name in names}
    return inputs, [calc for calc in measures if calc.name.casefold() in reachable]


def _is_workbook_measure(calc: CalcMember) -> bool:
    return calc.calc_type != "aggregate_set" and calc.dim_name.casefold() in ("", "measures")


def evaluate_calculation_operand(
    measure: str, calc_members: list[CalcMember], rows: list[dict[str, Any]],
    dim_cols: list[str], measures_meta: list[dict[str, Any]] | None = None,
    **context: Any,
) -> list[dict[str, Any]]:
    """Evaluate reachable definitions at the auxiliary read's own grain."""
    inputs, dependencies = calculation_operand_dependencies(measure, calc_members)
    if not dependencies:
        return rows
    return evaluate_calc_members(
        dependencies, [dict(row) for row in rows], inputs, dim_cols, measures_meta,
        **context,
    )


@dataclass
class CalculationContext:
    """One request-local operand identity, grain and completed evaluation context.

    Population and coordinate are separate: reading a percentage at GB changes
    its numerator coordinate, not the set over which its denominator is read.
    The Execute context planner fills the same maps for display and operands.
    """
    member: str
    members: list[CalcMember]
    statement: str
    population_statement: str
    result: dict[str, Any]
    dim_cols: list[str]
    axis_layout_statement: str | None = None
    coordinates: dict[str, list[Any]] = field(default_factory=dict)
    force_reaggregation: bool = False
    rollups: list = field(default_factory=list)
    result_dimensions_meta: list[dict[str, Any]] | None = None
    axis_aliases: dict[str, str] = field(default_factory=dict)
    row_axis_dims: list[str] = field(default_factory=list)
    col_axis_dims: list[str] = field(default_factory=list)
    requery_results: dict[tuple, Any] = field(default_factory=dict)
    denom_requery_results: dict[tuple, Any] = field(default_factory=dict)
    relative_member_sequences: dict[str, tuple[str, list[Any]]] = field(default_factory=dict)
    relative_peer_rows: list[dict[str, Any]] | None = None
    level_peer_contexts: dict[str, tuple[list[str], list[dict[str, Any]]]] = field(default_factory=dict)

    def evaluator_context(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in (
            "requery_results", "denom_requery_results", "relative_member_sequences",
            "relative_peer_rows", "level_peer_contexts",
            "row_axis_dims", "col_axis_dims",
        )}


def _check_circular_references(calc_members: list[CalcMember]) -> list[CalcMember]:
    """Detect circular references and return members in dependency order.

    Raises ValueError if a cycle is found.
    """
    canon = {_calc_member_identity(c): c.name for c in calc_members}
    name_set = set(canon.keys())
    deps: dict[tuple, set[tuple]] = {}
    for c in calc_members:
        refs: set[tuple] = set()
        for reference in expression_references(
            c.expression, include_single_quoted_bodies=False,
        ):
            segments = reference.node.segments
            identity = tuple((s.kind, s.text.casefold(), s.dotted) for s in segments)
            if identity in name_set:
                refs.add(identity)
        deps[_calc_member_identity(c)] = refs

    # Topological sort with cycle detection
    UNVISITED, IN_STACK, DONE = 0, 1, 2
    state: dict[str, int] = {name: UNVISITED for name in name_set}
    order: list[str] = []

    def visit(name: str, path: list[str]) -> None:
        if state[name] == DONE:
            return
        if state[name] == IN_STACK:
            cycle_start = path.index(name)
            cycle = " -> ".join(canon[n] for n in path[cycle_start:] + [name])
            raise ValueError(
                f"Circular WITH MEMBER reference detected: {cycle}"
            )
        state[name] = IN_STACK
        path.append(name)
        # F-002-01 (Bug-6065): iterate dependencies in a stable (sorted) order
        # so the topological result is deterministic across processes — a Python
        # ``set`` iterates in hash order, which varies between runs.
        for dep in sorted(deps.get(name, set())):
            visit(dep, path)
        path.pop()
        state[name] = DONE
        order.append(name)

    # F-002-01 (Bug-6065): visit roots in a stable (sorted) order. Iterating the
    # unordered ``name_set`` made the evaluation order — and therefore
    # grain-sensitive numbers for members with equal solve_order — depend on set
    # iteration order and differ between gateway restarts.
    for name in sorted(name_set):
        if state[name] == UNVISITED:
            visit(name, [])

    by_name = {_calc_member_identity(c): c for c in calc_members}
    topo_ordered = [by_name[n] for n in order if n in by_name]

    # Stable-sort by solve_order within topological equivalence groups.
    # Two members are in the same equivalence group if neither depends on
    # the other (directly or transitively). We use the topological position
    # as a depth proxy — members with no dependencies come first.
    depth: dict[str, int] = {}
    for n in order:
        d = 0
        for dep in deps.get(n, set()):
            d = max(d, depth.get(dep, 0) + 1)
        depth[n] = d

    # F-002-01 (Bug-6065): tie-break equal (depth, solve_order) groups by name
    # so members with the same solve order evaluate in a fixed, reproducible
    # order rather than an arbitrary set-derived one.
    topo_ordered.sort(
        key=lambda c: (depth.get(_calc_member_identity(c), 0), c.solve_order, _calc_member_identity(c))
    )
    return topo_ordered


def evaluate_calc_members(
    calc_members: list[CalcMember],
    rows: list[dict[str, Any]],
    measure_cols: list[str],
    dim_cols: list[str],
    measures_meta: list[dict[str, Any]] | None = None,
    requery_results: dict[tuple, Any] | None = None,
    denom_requery_results: dict[tuple, Any] | None = None,
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    row_axis_dims: list[str] | None = None,
    col_axis_dims: list[str] | None = None,
    member_metadata_resolver: Callable[[str, str], Any] | None = None,
    axis_aliases: dict[str, str] | None = None,
    relative_member_sequences: dict[str, tuple[str, list[Any]]] | None = None,
    relative_peer_rows: list[dict[str, Any]] | None = None,
    level_peer_contexts: dict[str, tuple[list[str], list[dict[str, Any]]]] | None = None,
    rollups: list | None = None,
) -> list[dict[str, Any]]:
    """
    Evaluate calculated members and inject their values into result rows.

    Returns the augmented rows with calculated member columns added.
    Dimension-level aggregate members add synthetic rows to the result.

    ``relative_member_sequences`` carries each relative reference's resolved
    dimension and complete governed member sequence. Nonzero offsets require
    it; sparse cells never determine member positions.

    ``row_axis_dims`` / ``col_axis_dims`` (Bug-8206) are the dim_col subsets on
    the pivot's ROW axis and COLUMN axis. A ``% of Row Total`` holds the row-axis
    dims fixed and totals the base measure over the column-axis members; a
    ``% of Column Total`` holds the column-axis dims fixed. When the split is
    unknown (both None) an axis-total member cannot be evaluated correctly and its
    cells are blanked (fail closed) rather than mis-computed.

    ``denom_requery_results`` (F-002-04) carries re-aggregated denominators for
    Show-Values-As ratio members (% of Grand Total, % of Parent) whose base
    measure is NON-ADDITIVE (avg / count_distinct). Summing the already-averaged
    leaf cells is mathematically wrong for those measures, so the true
    grand/parent total is re-queried at the wider grain and injected here. Keyed
    by ``(calc.name, "__grand__")`` for a grand total and
    ``(calc.name, parent_key_tuple)`` for each parent total.
    Split-block literal reference operands use ``("__reference__", partition)``;
    each partition holds its named independent coordinates and the source's
    aggregate of the requested member, never a sum of mixed-level cells.
    """
    if not calc_members:
        return rows

    # Bug-8381 sibling (deep-review R1 finding 3): every ``_eval_*`` below writes
    # ``r[calc.name] = value`` on each row, and ``calc.name`` is chosen by the
    # CLIENT. If it matches a dimension column the router returned, that column
    # is destroyed on every row — and because
    # ``mdx_execute.build_real_execute_response`` derives its axis member list
    # from the rows AFTER this call, the pivot renders the calculated numbers in
    # place of the dimension's members. Same class as the constant-writer
    # collision Bug-8381 guards in ``xmla_server._handle_execute``; there is no
    # correct value to put in one column for both, so refuse rather than
    # overwrite. The caller turns this ValueError into a SOAP Client fault.
    # ``aggregate_set`` is exempt: it writes its name as a MEMBER VALUE into the
    # target dimension column of a synthetic row, never as a column key.
    #
    # The comparison is deliberately case-INSENSITIVE while the write itself is
    # case-sensitive, so a member named ``product`` beside a ``Product`` column is
    # refused even though it would only add a new key. That is intentional: SQL
    # identifiers fold case, the router may return either spelling for the same
    # source column, and a client that has to guess which casing is safe has no
    # good answer. Refusing the ambiguous pair matches the case-insensitive
    # constant-writer guard in ``xmla_server._handle_execute`` (Bug-8381).
    _existing_lower = {
        str(c).strip().lower(): str(c)
        for c in list(dim_cols or []) + list(measure_cols or [])
        if str(c).strip()
    }
    for _cm in calc_members:
        if _cm.calc_type == "governed_math":
            if any(_cm.name not in row for row in rows):
                raise ValueError("Unsupported MDX calculated expression: a mathematical calculated member requires its governed query result.")
            continue
        if _cm.calc_type == "aggregate_set":
            continue
        _clash = _existing_lower.get(str(_cm.name).strip().lower())
        if _clash is not None:
            raise ValueError(
                f"Calculated member '{_cm.name}' collides with the column "
                f"'{_clash}' this query already returns (a dimension or a real "
                "measure of the same name). The member's values would overwrite "
                "that column on every row. Rename the calculated member, or "
                "query them separately."
            )

    # MDX measure names ignore letter case; the rows carry each measure under
    # its model spelling, so a base measure written in another case reads
    # that spelling.
    canonical_measures: dict[str, str] = {}
    for column in measure_cols or ():
        name = str(column)
        if canonical_measures.setdefault(name.casefold(), name) != name:
            raise ValueError(f"Ambiguous measure name '{name}' in query results.")
    declared: set[str] = set()
    for member in calc_members:
        if not _is_workbook_measure(member):
            continue
        key = member.name.casefold()
        # A routed mathematical measure already owns its result column.
        if key in declared or canonical_measures.setdefault(key, member.name) != member.name:
            raise ValueError(f"Ambiguous calculated measure name '{member.name}'.")
        declared.add(key)
    calc_members = [
        replace(member, base_measure=canonical_measures.get(member.base_measure.casefold(), member.base_measure))
        if member.base_measure else member
        for member in calc_members
    ]

    calc_members = _check_circular_references(calc_members)

    # An ``aggregate_set`` custom group PRODUCES a row; every other calc type
    # CONSUMES rows. ``_check_circular_references`` orders by (depth,
    # solve_order, NAME) — a name tie-break — so whether the custom-group row
    # exists before another member is evaluated came down to alphabetical
    # order: a member named "Doubled" ran before the group "Grp" and its column
    # was never written on the group row, rendering a BLANK cell in Excel where a
    # real number belongs, while renaming the member to "ZDoubled" produced the
    # correct value. Row producers must run first; this is a stable partition, so
    # the topological and solve_order relationships inside each group are
    # untouched.
    calc_members = (
        [c for c in calc_members if c.calc_type == "aggregate_set"]
        + [c for c in calc_members if c.calc_type != "aggregate_set"]
    )

    # F-002-03 — grain partitioning.
    #
    # When subtotal/grand-total rows are present (tagged by the subtotal
    # engine), Show-Values-As measures must be evaluated over the DETAIL
    # (leaf) grain only. Evaluating "% of Grand Total" or Rank over the merged
    # set counts each amount up to three times (leaf + region subtotal + grand
    # total), so a 300/1000 leaf shows 10% instead of 30%. The detail rows
    # carry the leaf grain; subtotal and grand-total rows carry coarser grains
    # and must not pollute the denominator / peer set. A share of the grand
    # total or of the parent has a value of its own on those rows (Bug-19601);
    # the other types stay blank there.
    from src.dax.subtotal_engine import (
        SUBTOTAL_LEVEL_KEY,
        select_detail_rows,
        select_non_detail_rows,
    )

    has_subtotals = any(SUBTOTAL_LEVEL_KEY in r for r in rows)
    detail_rows = select_detail_rows(rows) if has_subtotals else rows
    non_detail_rows = select_non_detail_rows(rows) if has_subtotals else []

    # Show-Values-As types are grain-sensitive: their peer/denominator set is
    # the detail grain. Row-local types (arithmetic) and set-building
    # (aggregate_set) are unaffected by grain and run over every row.
    _GRAIN_SENSITIVE = {
        "pct_grand_total", "pct_parent", "index", "difference",
        "pct_difference", "running_total", "rank_asc", "rank_desc",
        "pct_row_total", "pct_col_total", "pct_axis_total",
    }

    nonadditive_measures = _nonadditive_measure_names(measures_meta, calc_members)

    _dim_cols_lower = {d.lower() for d in dim_cols}
    # F-002-07 (adversarial R3 F1/F2): map every pinned name (a DIMENSION or a
    # HIERARCHY name) to the set of result dim_cols it covers. A defined
    # hierarchy pins ALL of its level columns at once, so comparing a pinned
    # HIERARCHY name directly against LEVEL dim_cols would both false-negative
    # (miss a real row total) and false-positive (fault a true grand total on a
    # hierarchy pivot). ``hierarchy_level_dims`` (hierarchy/dim name -> its level
    # dim_col names) expands the pin into the correct namespace before comparison.
    _hld_lower: dict[str, set[str]] = {}
    for _hname, _lvls in (hierarchy_level_dims or {}).items():
        _cov = {lv.lower() for lv in _lvls if lv.lower() in _dim_cols_lower}
        if _cov:
            _hld_lower[_hname.lower()] = _cov

    def _pinned_dim_cols(pinned_names: list[str]) -> tuple[set[str], bool]:
        """Expand pinned dim/hierarchy names to the dim_cols they cover.

        Returns ``(covered, all_resolved)``. ``all_resolved`` is False when any
        pinned name maps to NO dim_col (neither a direct dim_col nor a known
        hierarchy) — in that case we cannot safely judge the subset, so the guard
        stays silent (never false-fault a query we don't fully understand).
        """
        covered: set[str] = set()
        all_resolved = True
        for nm in pinned_names:
            low = nm.lower()
            # R5 finding: UNION both resolutions rather than short-circuiting on a
            # direct dim_col match. A hierarchy named identically to one of its own
            # level columns (a common BI pattern, e.g. a "Product" hierarchy whose
            # leaf level is also "Product") would otherwise resolve only to that
            # one level and false-fault a legitimate multi-level grand total. A
            # pin resolves if it matches EITHER a dim_col OR a known hierarchy;
            # both contribute their coverage.
            matched = False
            if low in _dim_cols_lower:
                covered.add(low)
                matched = True
            if low in _hld_lower:
                covered |= _hld_lower[low]
                matched = True
            if not matched:
                all_resolved = False
        return covered, all_resolved

    def _raise_axis_total_unsupported(name: str) -> None:
        raise ValueError(
            f"Show Values As '% of Column/Row Total' (member '{name}') "
            "is not supported by this server. Use % of Grand Total or "
            "% of Parent Total, or compute the column/row total in the client."
        )

    for calc in calc_members:
        references = {
            key[1][1]: value for key, value in (denom_requery_results or {}).items()
            if key[0] == calc.name and isinstance(key[1], tuple)
            and len(key[1]) == 2 and key[1][0] == "__reference__"
        }
        # F-002-07 (adversarial R3 F1): a pct_grand_total whose denominator pins
        # only a PROPER SUBSET of the pivot's dimensions to the All member is
        # actually a "% of Row Total" / "% of Column Total" (Excel pins EVERY
        # hierarchy for a true grand total). Computing cell/sum(all-cells) for it
        # is a silent wrong number, so reject it with the same clear fault.
        # Fires ONLY when: the pin set is known, >1 dim is on the pivot, EVERY
        # pinned name resolved to a real dim_col/hierarchy (so we are sure this is
        # not just a name we failed to map), the pins cover some but NOT all
        # dim_cols. This is conservative by construction — an unresolved pin or a
        # full-coverage pin never faults a legitimate grand total.
        if calc.calc_type == "pct_grand_total" and calc.grand_total_all_dims and len(dim_cols) > 1:
            covered, all_resolved = _pinned_dim_cols(calc.grand_total_all_dims)
            if all_resolved and covered and (_dim_cols_lower - covered):
                _raise_axis_total_unsupported(calc.name)
        if calc.calc_type == "aggregate_set":
            rows = _eval_aggregate_set(
                calc, rows, measure_cols, dim_cols, measures_meta,
                requery_results, axis_aliases=axis_aliases,
                hierarchy_level_dims=hierarchy_level_dims,
                source_owned_measures={member.name for member in calc_members if member.calc_type == "governed_math"},
                rollups=rollups,
            )
            # Re-derive the detail partition: aggregate_set may add rows.
            if has_subtotals:
                detail_rows = select_detail_rows(rows)
                non_detail_rows = select_non_detail_rows(rows)
            continue

        target_rows = detail_rows if calc.calc_type in _GRAIN_SENSITIVE else rows

        # F-002-01 (Bug-6065): a custom-group (Aggregate set) synthetic row is a
        # summary, not a detail peer. For grain-sensitive measures the reference
        # aggregate (grand total, parent total, average, rank/running sequence,
        # difference reference) must be computed over the DETAIL peers only,
        # excluding group rows — otherwise the group total is double-counted.
        peer_rows = (
            [r for r in target_rows if not r.get(CALC_GROUP_ROW_KEY)]
            if calc.calc_type in _GRAIN_SENSITIVE else target_rows
        )
        group_rows = (
            [r for r in target_rows if r.get(CALC_GROUP_ROW_KEY)]
            if calc.calc_type in _GRAIN_SENSITIVE else []
        )

        if calc.calc_type in ("difference", "pct_difference") and references:
            unavailable = object()
            for row in target_rows:
                reference = next((value for partition, value in references.items()
                                  if all(member_key_identity(row_member_key(row, dimension)) == member
                                         for dimension, member in partition)), unavailable)
                if reference is unavailable:
                    row[calc.name] = None
                    continue
                try:
                    value = _safe_op(_to_decimal(row.get(calc.base_measure)), _to_decimal(reference), "-")
                    if calc.calc_type == "pct_difference":
                        value = _safe_op(value, _to_decimal(reference), "/")
                    row[calc.name] = _decimal_to_float(value)
                except (ValueError, TypeError):
                    row[calc.name] = None
        elif calc.calc_type == "pct_grand_total":
            # Ratio types assign per row against a global reference, so the
            # group row keeps its OWN percentage (group_total / grand_total)
            # while the reference excludes it.
            # F-002-04: for a non-additive base measure, use the re-aggregated
            # grand total (denom_requery_results) rather than sum-of-cells.
            _reagg_grand = None
            _nonadd = (calc.base_measure or "").lower() in nonadditive_measures
            _nonadd = _nonadd or any(key[0] == calc.name for key in (denom_requery_results or {}))
            if _nonadd:
                _reagg_grand = (denom_requery_results or {}).get(
                    (calc.name, "__grand__")
                )
            target_rows = rows
            _eval_pct_grand_total(
                calc, target_rows, peer_rows=peer_rows,
                reaggregated_total=_reagg_grand,
                require_reaggregated=_nonadd,
            )
            # A field that the All reference does not name keeps its member.
            for partition, total in references.items():
                _eval_pct_grand_total(
                    calc,
                    [row for row in target_rows
                     if all(member_key_identity(row_member_key(row, dimension)) == member
                            for dimension, member in partition)],
                    peer_rows=[], reaggregated_total=total, require_reaggregated=True,
                )
        elif calc.calc_type == "pct_parent":
            # F-002-04: non-additive parent totals come from per-parent re-query.
            # The planner keys each parent under its parent-dim value tuple (and
            # the no-dim / no-parent degenerate cases under ("__all__",)), which
            # is exactly what _eval_pct_parent derives — no key translation.
            _reagg_parents = None
            _nonadd = (calc.base_measure or "").lower() in nonadditive_measures
            _nonadd = _nonadd or any(key[0] == calc.name for key in (denom_requery_results or {}))
            if _nonadd:
                _reagg_parents = {
                    key[1]: val
                    for key, val in (denom_requery_results or {}).items()
                    if key[0] == calc.name
                }
            _eval_pct_parent(
                calc, target_rows, dim_cols, peer_rows=peer_rows,
                reaggregated_parents=_reagg_parents,
                require_reaggregated=_nonadd,
                hierarchy_level_dims=hierarchy_level_dims,
                axis_aliases=axis_aliases,
            )
            for row in non_detail_rows:
                row[calc.name] = None
            if rollups and calc.ref_member_parts:
                # The rows with a parent are answered below.
                _eval_without_parent(calc, non_detail_rows)
            for parent, group in subtotal_parent_groups(
                calc, rows, dim_cols, rollups, hierarchy_level_dims, axis_aliases,
            ):
                _eval_pct_parent(
                    calc, group, [*parent.parent_dims, parent.child], peer_rows=[],
                    reaggregated_parents={
                        key[1][-1]: value for key, value in (denom_requery_results or {}).items()
                        if key[0] == calc.name and key[1][:-1] == parent.key_prefix
                    },
                    require_reaggregated=True,
                    hierarchy_level_dims=hierarchy_level_dims,
                    axis_aliases=axis_aliases,
                )
            target_rows = rows
        elif calc.calc_type in ("pct_row_total", "pct_col_total", "pct_axis_total"):
            # Bug-8206: % of Row / Column Total. The denominator holds the FIXED
            # axis dims constant and totals the base measure over the other axis.
            # partition_dims = the fixed (pinned) axis dims; the denominator is the
            # sum of the base over the peers sharing those values — re-aggregated
            # at grain (denom_requery_results) when the base measure is
            # non-additive, exactly the % of Parent contract.
            _pinned = _resolve_axis_total_pinned_dims(
                calc, dim_cols, row_axis_dims, col_axis_dims,
            )
            _reagg_axis = None
            _nonadd = (calc.base_measure or "").lower() in nonadditive_measures
            _nonadd = _nonadd or any(key[0] == calc.name for key in (denom_requery_results or {}))
            if _nonadd:
                _reagg_axis = {
                    key[1]: val
                    for key, val in (denom_requery_results or {}).items()
                    if key[0] == calc.name
                }
            _eval_pct_axis_total(
                calc, target_rows, _pinned, peer_rows=peer_rows,
                reaggregated_totals=_reagg_axis,
                require_reaggregated=_nonadd,
            )
        elif calc.calc_type == "index":
            context = (level_peer_contexts or {}).get(calc.name)
            target_dims = context[0] if context else [
                dimension for dimension in dim_cols
                if dimension.casefold() in {
                    calc.index_dimension.casefold(), calc.index_hierarchy.casefold(),
                    calc.index_level.casefold(),
                    *(name.casefold() for name in (hierarchy_level_dims or {}).get(calc.index_hierarchy, [])),
                } or (axis_aliases or {}).get(dimension, "").casefold()
                in {calc.index_dimension.casefold(), calc.index_hierarchy.casefold()}
            ]
            # Existing direct single-axis callers already supply the complete
            # peer level. Execute supplies the declaration-resolved context.
            if not target_dims and len(dim_cols) == 1:
                target_dims = list(dim_cols)
            if not target_dims:
                raise ValueError("Index denominator hierarchy is absent from the governed peer context.")
            _eval_index(
                calc, target_rows, peer_rows=context[1] if context else peer_rows,
                partition_dims=[dimension for dimension in dim_cols if dimension not in target_dims],
            )
        elif calc.calc_type == "difference":
            if calc.ref_offset_dim:
                context = (level_peer_contexts or {}).get(calc.name)
                _eval_difference_relative(
                    calc, target_rows, dim_cols, peer_rows=context[1] if context else relative_peer_rows if relative_peer_rows is not None else peer_rows,
                    member_context=(relative_member_sequences or {}).get(calc.ref_offset_dim),
                    hierarchy_level_dims=hierarchy_level_dims, axis_aliases=axis_aliases,
                )
            else:
                _eval_difference(calc, target_rows, dim_cols, peer_rows=peer_rows,
                                 hierarchy_level_dims=hierarchy_level_dims, axis_aliases=axis_aliases)
        elif calc.calc_type == "pct_difference":
            if calc.ref_offset_dim:
                context = (level_peer_contexts or {}).get(calc.name)
                _eval_difference_relative(
                    calc, target_rows, dim_cols, peer_rows=context[1] if context else relative_peer_rows if relative_peer_rows is not None else peer_rows, pct=True,
                    member_context=(relative_member_sequences or {}).get(calc.ref_offset_dim),
                    hierarchy_level_dims=hierarchy_level_dims, axis_aliases=axis_aliases,
                )
            else:
                _eval_pct_difference(calc, target_rows, dim_cols, peer_rows=peer_rows,
                                     hierarchy_level_dims=hierarchy_level_dims, axis_aliases=axis_aliases)
        elif calc.calc_type in ("running_total", "rank_asc", "rank_desc"):
            # Display positions and the level's governed peer population are
            # separate. All and detail blocks never share a peer population.
            context = (level_peer_contexts or {}).get(calc.name)
            calculation_rows = [dict(row) for row in context[1]] if context else peer_rows
            if calc.calc_type == "running_total":
                _eval_running_total(
                    calc, calculation_rows, dim_cols, hierarchy_level_dims, axis_aliases,
                    member_context=None if context else (relative_member_sequences or {}).get(
                        RUNNING_TOTAL_SEQUENCE_PREFIX + calc.name,
                    ),
                    ordered_peers=context is not None,
                )
            else:
                _eval_rank(
                    calc, calculation_rows, dim_cols, ascending=calc.calc_type == "rank_asc",
                    hierarchy_level_dims=hierarchy_level_dims, axis_aliases=axis_aliases,
                )
            if context:
                _copy_calculated_peer_values(calc.name, calculation_rows, peer_rows, dim_cols)
            for row in group_rows:
                row[calc.name] = None
        elif calc.calc_type == "member_metadata":
            # Bug-10150: identity, not data. Constant across rows — the probe
            # returns one cell per member and never varies by grain.
            apply_member_metadata(
                calc.name, calc.meta_member_uname, calc.meta_property,
                rows, member_metadata_resolver,
            )
        elif calc.calc_type == "arithmetic":
            _eval_arithmetic(calc, rows)
        elif calc.calc_type == "governed_math":
            continue
        else:
            _eval_arithmetic(calc, rows)

        if calc.contextual_outer_expression is not None:
            compiled = _compile_expression_tree(calc.contextual_outer_expression)
            for row in target_rows:
                operand_row = dict(row)
                operand_row[calc.contextual_operand_name] = row.get(calc.name)
                row[calc.name] = compiled(operand_row)

        # Grain-sensitive calc columns are not defined on subtotal /
        # grand-total rows — leave them blank rather than carrying a value
        # computed over the wrong grain.
        if calc.calc_type in _GRAIN_SENSITIVE - {"pct_grand_total", "pct_parent"} and non_detail_rows:
            for r in non_detail_rows:
                r.setdefault(calc.name, None)
                r[calc.name] = None

    return rows


def _extract_member_name(full_name: str) -> str:
    """Extract a measure name from a parsed Measures member reference."""
    segments = _calc_member_name_segments(full_name)
    if (
        len(segments) >= 2
        and segments[0].text.casefold() == "measures"
        and segments[1].kind in {"name", "ident"}
    ):
        return segments[1].text
    return full_name


def _extract_dim_member_name(full_name: str) -> tuple[str, str]:
    """Extract the outer dimension and final member from parsed name segments."""
    segments = _calc_member_name_segments(full_name)
    if (
        len(segments) >= 2
        and segments[0].kind == "name"
        and all(segment.kind in {"name", "key"} for segment in segments)
    ):
        return segments[0].text, segments[-1].text
    return "", full_name


def _calc_member_name_segments(full_name: str):
    """Segments of a single parsed WITH MEMBER name, or an empty tuple."""
    parsed = parse_mdx_expression(full_name)
    if (
        parsed.has_error or len(parsed.nodes) != 1
        or parsed.nodes[0].kind != "ref"
    ):
        return ()
    return parsed.nodes[0].segments


# Aggregate-set member extraction reads parser references and segments.


def _aggregate_set_member_name(ref: str) -> tuple[bool, Any]:
    """Read a typed Aggregate-set key separately from parse success.

    ``None`` is a valid typed SQL-NULL member key; it must not double as the
    parser's failure signal.
    """
    _hier, _level, grammar, keys = parse_member_uname(ref)
    if grammar in ("key", "caption") and keys:
        if isinstance(keys[-1], CalculatedGroupKey):
            return False, None
        return True, keys[-1]
    if grammar == "all":
        # Preserve the literal All token accepted by the existing evaluator.
        return True, "All"
    parsed = parse_mdx_expression(ref)
    if (
        parsed.has_error or len(parsed.nodes) != 1
        or parsed.nodes[0].kind != "ref"
        or not parsed.nodes[0].segments
    ):
        return False, None
    return True, parsed.nodes[0].segments[-1].text


def _aggregate_set_member_refs(expression: str):
    parts = _aggregate_expression_parts(expression)
    return parts[0] if parts is not None else None


def _aggregate_expression_parts(expression: str):
    """Lower one complete Aggregate operand into the existing arithmetic AST."""
    root = parse_mdx_calc_expression(expression)
    calls = [node for node in root.walk() if node.kind == "call"
             and node.name.casefold() == "aggregate"] if root is not None else []
    if len(calls) != 1:
        return None
    call = calls[0]
    arguments = _exact_call_arguments(call, {"aggregate"})
    if arguments is None or len(arguments) not in {1, 2}:
        return None
    members = arguments[0]
    if members.kind != "set" or not members.items:
        return None
    if any(len(item) != 1 for item in members.args()):
        return None
    refs = [_unwrap_calc_group(item[0]) for item in members.args()]
    if any(member is None or member.kind != "ref" for member in refs):
        return None
    numeric = arguments[1] if len(arguments) == 2 else None
    if numeric is not None and not _is_supported_calc_value(numeric):
        return None
    operand_name = "__aggregate_value"
    authored_names = {name.casefold() for name in _measure_member_names(expression)}
    while operand_name.casefold() in authored_names:
        operand_name += "_"
    operand = parse_mdx_calc_expression(f"[Measures].[{operand_name}]")

    def lower(node):
        if node is call:
            return operand
        return replace(node, items=tuple(lower(item) for item in node.items))

    outer = lower(root)
    if not _is_supported_calc_value(outer):
        return None
    return refs, numeric, outer, operand_name


def _classify_dim_expression(calc: CalcMember) -> None:
    """Classify a dimension-level WITH MEMBER expression."""
    expr = calc.expression.strip()
    aggregate_parts = _aggregate_expression_parts(expr)
    if aggregate_parts is not None:
        aggregate_refs, numeric, outer, operand_name = aggregate_parts
        # Bug-8719: match each member REFERENCE whole, then read its member name
        # through the canonical member-path parser.
        #
        # The previous pattern collected bracket bodies and kept the deepest one,
        # which could not cross the ``&`` of a key-form member: given
        # ``[Product].[Product].&[Widget]`` it matched only ``[Product].[Product]``
        # and contributed "Product" — the HIERARCHY name — as a group member,
        # then picked up ``[Widget]`` on the next pass. A source member that
        # happens to be named like its own dimension was therefore absorbed into
        # every custom group built from key-form members.
        #
        # That shape is no longer rare: the canonical member producer emits the
        # key form for any reserved value (Bug-8970 / Bug-9789), so Excel sends
        # ``&[...]`` routinely.
        parsed: list[Any] = []
        typed_members: list[tuple[bool, ...]] = []
        key_paths: list[list[Any]] = []
        for ref in aggregate_refs:
            valid, name = _aggregate_set_member_name(ref.text)
            if not valid:
                raise ValueError("Unsupported MDX Aggregate member identity")
            parsed.append(name)
            _hier, _level, grammar, keys = parse_member_uname(ref.text)
            key_paths.append(list(keys) if grammar == "key" and keys else [name])
            typed_members.append(member_uname_typed_key_mask(ref.text) or (False,))
        calc.calc_type = "aggregate_set"
        calc.aggregate_members = parsed
        calc.aggregate_member_key_masks = typed_members
        calc.aggregate_member_keys = key_paths
        calc.aggregate_member_references = [ref.text for ref in aggregate_refs]
        calc.aggregate_numeric_expression = numeric
        calc.aggregate_outer_expression = outer
        calc.aggregate_operand_name = operand_name
        return
    if any(node.kind == "call" and node.name.casefold() == "aggregate"
           for parsed in embedded_expressions(expr, include_single_quoted_bodies=False)
           for node in parsed.walk()):
        raise ValueError(
            "Unsupported MDX dimension calculated expression: its complete "
            "Aggregate expression cannot be evaluated safely."
        )
    calc.calc_type = "custom"


async def resolve_composite_aggregate_members(calc: CalcMember, coordinates) -> None:
    """Bind mixed legacy and typed paths before using them to restrict a query."""
    pending = [
        (index, path, reference) for index, (path, mask, reference) in enumerate(zip(
            calc.aggregate_member_keys, calc.aggregate_member_key_masks,
            calc.aggregate_member_references, strict=True,
        )) if len(path) >= 2 and not all(mask)
    ]
    names = await coordinates([reference for _, _, reference in pending])
    for (index, path, _), name in zip(pending, names, strict=True):
        _, _, _, resolved = parse_member_uname(name)
        if len(resolved) != len(path):
            raise ValueError(f"The custom group '{calc.name}' requires complete hierarchy paths.")
        calc.aggregate_member_keys[index] = resolved
        calc.aggregate_member_key_masks[index] = (True,) * len(resolved)
        calc.aggregate_members[index] = resolved[-1]


def _classify_expression(calc: CalcMember, *, allow_wrappers: bool = True, allow_ratio: bool = True) -> None:
    """Classify a WITH MEMBER expression into a known pattern."""
    expr = calc.expression.strip()

    if requires_mathematical_routing(expr):
        calc.calc_type = "governed_math"
        return

    # Bug-10150: must run FIRST. A member-metadata expression carries a bracketed
    # member reference inside a string literal, so every later test -- starting
    # with _find_base_measure -- reads it as an operand and the member is
    # mis-typed as arithmetic over fact data. See mdx_member_metadata.
    meta = classify_member_metadata(expr)
    if meta is not None:
        calc.calc_type = "member_metadata"
        calc.meta_member_uname, calc.meta_property = meta
        return

    base = _find_base_measure(expr)
    if base:
        calc.base_measure = base

    if _is_index(expr, base):
        calc.calc_type = "index"
        root = _unwrap_calc_group(parse_mdx_calc_expression(expr))
        ratio = _unwrap_calc_group(root.items[0])
        average = _exact_call_arguments(ratio.items[1], {"average", "avg"})
        descendants = _exact_call_arguments(average[0], {"descendants"})
        calc.index_dimension = descendants[0].segments[0].text
        calc.index_hierarchy = descendants[0].segments[-2].text
        calc.index_level = descendants[1].segments[-1].text if len(descendants) == 2 else ""
        return

    if _is_pct_grand_total(expr, base):
        calc.calc_type = "pct_grand_total"
        calc.grand_total_all_dims = _extract_all_pinned_dims(expr)
        return

    if _is_pct_parent(expr, base):
        calc.calc_type = "pct_parent"
        calc.ref_member_parts, calc.ref_ancestor_filters = _extract_parent_ref(expr)
        return

    if _is_pct_parent(expr, base, "-"):
        calc.calc_type = "pct_parent"
        calc.parent_difference = True
        calc.ref_member_parts, calc.ref_ancestor_filters = _extract_parent_ref(expr)
        return

    rank_dir = _is_rank(expr, base)
    if rank_dir:
        calc.calc_type = rank_dir
        calc.rank_ordinal = len(_exact_call_arguments(
            parse_mdx_calc_expression(expr), {"rank"},
        )) == 2
        arguments = _exact_call_arguments(parse_mdx_calc_expression(expr), {"rank"})
        calc.rank_set_order = calc.rank_ordinal and _member_set_identity(arguments[1]) is not None
        return

    if _is_running_total(expr, base):
        calc.calc_type = "running_total"
        return

    if _is_pct_difference(expr, base):
        calc.calc_type = "pct_difference"
        offset, off_dim = _extract_relative_ref(expr)
        if off_dim:  # relative navigation detected (offset may legitimately be 0)
            calc.ref_offset, calc.ref_offset_dim = offset, off_dim
        else:
            calc.ref_member_parts, calc.ref_ancestor_filters = _extract_difference_ref(expr)
        return

    if _is_difference(expr, base):
        calc.calc_type = "difference"
        offset, off_dim = _extract_relative_ref(expr)
        if off_dim:  # relative navigation detected (offset may legitimately be 0)
            calc.ref_offset, calc.ref_offset_dim = offset, off_dim
        else:
            calc.ref_member_parts, calc.ref_ancestor_filters = _extract_difference_ref(expr)
        return

    # Bug-8206: % of Column Total / % of Row Total. Excel emits these as a ratio
    # of the base measure over an AXIS-scoped total (an ``Axis(0)`` / ``Axis(1)``
    # reference, or the axis dimension's ``.CurrentMember`` folded to its
    # ``.Members`` total). These are now supported: the evaluator partitions the
    # detail rows by the FIXED (non-totalled) axis dims and totals the base
    # measure over the totalled axis, re-querying the denominator at grain for a
    # non-additive base — the same fail-closed contract as % of Parent.
    axis_kind, denom_axis, denom_dims = _classify_axis_total(expr, base)
    if axis_kind:
        calc.calc_type = axis_kind  # "pct_row_total" or "pct_col_total"
        calc.axis_total_axis = denom_axis
        calc.axis_total_denom_dims = denom_dims
        return

    if allow_ratio and _classify_contextual_ratio(calc):
        return
    if allow_wrappers and _classify_contextual_wrapper(calc):
        return

    # Bug-10807: a near match must not become a simpler Show Values As
    # operation or a blank row-local formula. Contextual operands require one
    # of the complete recognized shapes above.
    if base and any(
        segment.kind == "name" and segment.text.casefold() in {"(all)", "all"}
        or segment.kind == "ident" and segment.text.casefold()
        in {"allmembers", "parent", "prevmember", "nextmember", "lag", "lead", "members"}
        for reference in expression_references(expr, include_single_quoted_bodies=False)
        for segment in reference.node.segments
    ) or (base and (_axis_call_numbers(expr) or _has_difference_reference(expr))) or any(
        node.kind == "call" and node.name.casefold() in {"rank", "head", "running", "descendants"}
        for parsed in embedded_expressions(expr, include_single_quoted_bodies=False)
        for node in parsed.walk()
    ):
        raise ValueError(
            "Unsupported MDX calculated expression: this formula refers to "
            "other members (All, Parent, previous or next member, a member "
            "set, Rank or a running total) in a form that is not supported. "
            "Supported forms: a measure divided by its (All) total, by its "
            "parent total or by its row or column total; a measure minus its "
            "parent total or minus a named, previous or next member; Rank and "
            "running total of the current member within its level; Index; and "
            "+ - * /, IIF, IsEmpty, Round, Abs and CoalesceEmpty around one of "
            "those. For year-to-date and other period totals use the model's "
            "period measures."
        )

    if _measure_member_names(expr):
        calc.calc_type = "arithmetic"
        return

    calc.calc_type = "custom"


def _classify_contextual_ratio(calc: CalcMember) -> bool:
    """Use the declared denominator's existing total owner for a scalar numerator."""
    root = _unwrap_calc_group(parse_mdx_calc_expression(calc.expression))
    if root is None or root.kind != "binary" or root.name != "/" or len(root.items) != 2:
        return False
    numerator, denominator = root.items
    if not _is_supported_calc_value(numerator):
        return False
    names = _measure_member_names(denominator.text)
    if len(names) != 1:
        return False
    denominator_name = names[0]
    quoted_name = denominator_name.replace("]", "]]")
    normalized = f"[Measures].[{quoted_name}] / {denominator.text}"
    inner = replace(calc, expression=normalized)
    try:
        _classify_expression(inner, allow_wrappers=False, allow_ratio=False)
    except ValueError:
        return False
    if inner.calc_type not in {"pct_grand_total", "pct_parent", "pct_row_total", "pct_col_total", "pct_axis_total"}:
        return False
    calc.calc_type = inner.calc_type
    calc.base_measure = inner.base_measure
    calc.ref_member_parts = inner.ref_member_parts
    calc.ref_ancestor_filters = inner.ref_ancestor_filters
    calc.grand_total_all_dims = inner.grand_total_all_dims
    calc.axis_total_axis = inner.axis_total_axis
    calc.axis_total_denom_dims = inner.axis_total_denom_dims
    calc.contextual_numerator_expression = numerator
    return True


def _contextual_numerator(calc: CalcMember, row: dict):
    if calc.contextual_numerator_expression is None:
        return row.get(calc.base_measure)
    return _compile_expression_tree(calc.contextual_numerator_expression)(row)


def _classify_contextual_wrapper(calc: CalcMember) -> bool:
    """Preserve scalar arithmetic around one complete existing contextual call."""
    root = parse_mdx_calc_expression(calc.expression)
    if root is None:
        return False
    candidates = []
    for node in root.walk():
        if node is root or node.kind not in {"call", "binary"}:
            continue
        if node.kind == "call" and node.name.casefold() not in {"rank", "running", "sum"}:
            continue
        inner = replace(calc, expression=node.text)
        try:
            _classify_expression(inner, allow_wrappers=False)
        except ValueError:
            continue
        if inner.calc_type not in {
            "rank_asc", "rank_desc", "running_total", "index", "pct_grand_total",
            "pct_parent", "pct_row_total", "pct_col_total", "pct_axis_total",
        }:
            continue
        operand_name = "__contextual_value"
        names = {name.casefold() for name in _measure_member_names(calc.expression)}
        while operand_name.casefold() in names:
            operand_name += "_"
        operand = parse_mdx_calc_expression(f"[Measures].[{operand_name}]")

        def lower(item):
            if item is node:
                return operand
            return replace(item, items=tuple(lower(child) for child in item.items))

        outer = lower(root)
        if _is_supported_calc_value(outer):
            candidates.append((inner, outer, operand_name))
    if len(candidates) != 1:
        return False
    inner, outer, operand_name = candidates[0]
    calc.calc_type = inner.calc_type
    calc.base_measure = inner.base_measure
    calc.rank_ordinal = inner.rank_ordinal
    calc.rank_set_order = inner.rank_set_order
    calc.index_dimension = inner.index_dimension
    calc.index_hierarchy = inner.index_hierarchy
    calc.index_level = inner.index_level
    calc.ref_member_parts = inner.ref_member_parts
    calc.ref_ancestor_filters = inner.ref_ancestor_filters
    calc.grand_total_all_dims = inner.grand_total_all_dims
    calc.axis_total_axis = inner.axis_total_axis
    calc.axis_total_denom_dims = inner.axis_total_denom_dims
    calc.contextual_numerator_expression = inner.contextual_numerator_expression
    calc.contextual_outer_expression = outer
    calc.contextual_operand_name = operand_name
    return True


def _axis_call_numbers(expression: str) -> list[int]:
    parsed = parse_mdx_expression(expression)
    if parsed.has_error:
        return []
    values: list[int] = []
    for root in parsed.nodes:
        for node in root.walk():
            if node.kind != "call" or node.name.casefold() != "axis":
                continue
            arguments = node.args()
            if (
                len(arguments) == 1 and len(arguments[0]) == 1
                and arguments[0][0].kind == "number"
                and arguments[0][0].text in {"0", "1"}
            ):
                values.append(int(arguments[0][0].text))
    return values


def _classify_axis_total(expr: str, base: str) -> tuple[str, int, list[str]]:
    """Classify a % of Column Total / % of Row Total Show-Values-As shape.

    Returns ``(calc_type, denom_axis, denom_dims)``:
    - ``calc_type`` is ``"pct_row_total"``, ``"pct_col_total"`` or ``""`` (not an
      axis total).
    - ``denom_axis`` is the MDX axis number the denominator totals over (0 =
      columns, 1 = rows) for the ``Axis(n)`` form, else -1.
    - ``denom_dims`` is the list of hierarchy / dimension names named in the
      denominator's ``.CurrentMember ... .Members`` axis set (empty for the
      ``Axis(n)`` form).

    Excel's canonical column/row-total forms:
    - ``Axis(0)`` totals over the COLUMN axis -> a ROW total (each row's cells
      summed across columns) -> ``pct_row_total``.
    - ``Axis(1)`` totals over the ROW axis -> a COLUMN total -> ``pct_col_total``.
    - The ``[Dim].[Hier].CurrentMember ... .Members`` form names the hierarchy
      being totalled; the evaluator maps it to row- or column-axis dim_cols.

    Conservative: only fires on the axis-total constructs Excel actually emits
    (requires a division and the base measure), so legitimate arithmetic members
    are never mislabelled. Grand total (``[(All)]``) and % of Parent (``.Parent``)
    are classified before this is reached.
    """
    if not base:
        return "", -1, []
    contexts = _exact_ratio_context(expr, base)
    if contexts is None or len(contexts) != 1:
        return "", -1, []
    parsed_context = parse_mdx_expression(contexts[0].text)
    if parsed_context.has_error or len(parsed_context.nodes) != 1:
        return "", -1, []
    context = parsed_context.nodes[0]
    axis_node = context
    if context.kind == "access":
        if (context.name.casefold() != "item" or len(context.items) != 2
                or context.items[1].kind != "number" or context.items[1].text != "0"):
            return "", -1, []
        axis_node = context.items[0]
    exact_axis = (
        axis_node.kind == "call" and axis_node.name.casefold() == "axis"
        and len(axis_node.items) == 1 and axis_node.items[0].kind == "number"
        and axis_node.items[0].text in {"0", "1"}
    )
    exact_hierarchy = (
        context.kind == "ref" and len(context.segments) >= 4
        and all(segment.kind == "name" for segment in context.segments[:-3])
        and all(segment.kind == "ident" for segment in context.segments[-3:])
        and [segment.text.casefold() for segment in context.segments[-3:]]
        == ["currentmember", "level", "members"]
    )
    if not exact_axis and not exact_hierarchy:
        return "", -1, []
    if exact_axis:
        axis = int(axis_node.items[0].text)
        return ("pct_row_total" if axis == 0 else "pct_col_total"), axis, []
    return "pct_axis_total", -1, _extract_axis_total_denom_dims(context.text)


def _extract_axis_total_denom_dims(denom: str) -> list[str]:
    """Read axis-total hierarchy names from parsed CurrentMember/Members refs."""
    names: list[str] = []
    for reference in expression_references(
        denom, include_single_quoted_bodies=False,
    ):
        segments = reference.node.segments
        for index, segment in enumerate(segments):
            prefix = segments[:index]
            if (
                segment.kind != "ident"
                or segment.text.casefold() not in {"currentmember", "members"}
                or not 1 <= len(prefix) <= 3
                or any(part.kind != "name" for part in prefix)
            ):
                continue
            dim = prefix[0].text
            if dim.casefold() == "measures":
                continue
            if dim not in names:
                names.append(dim)
            hier = prefix[1].text if len(prefix) >= 2 else ""
            if hier and hier.casefold() != "measures" and hier not in names:
                names.append(hier)
    return names


def _measure_member_names(expr: str) -> list[str]:
    return [
        reference.node.segments[1].text
        for reference in expression_references(
            expr, include_single_quoted_bodies=False,
        )
        if (
            len(reference.node.segments) >= 2
            and reference.node.segments[0].kind == "name"
            and reference.node.segments[0].text.casefold() == "measures"
            and reference.node.segments[1].kind == "name"
        )
    ]


def _find_base_measure(expr: str) -> str:
    """Find the first parsed measure name used by an expression."""
    measures = _measure_member_names(expr)
    return measures[0] if measures else ""


def _exact_measure_operand(node, base: str) -> bool:
    node = _unwrap_calc_group(node)
    return bool(
        node is not None and node.kind == "ref" and len(node.segments) == 2
        and all(segment.kind == "name" for segment in node.segments)
        and node.segments[0].text.casefold() == "measures"
        and node.segments[1].text.casefold() == base.casefold()
    )


def _exact_measure_context(node, base: str):
    """Read a tuple with one exact measure and only member-context operands."""
    node = _unwrap_calc_group(node)
    if node is None or node.kind != "group":
        return None
    args = node.args()
    if len(args) < 2 or any(len(arg) != 1 for arg in args):
        return None
    operands = [_unwrap_calc_group(arg[0]) for arg in args]
    measures = [operand for operand in operands if _exact_measure_operand(operand, base)]
    contexts = [operand for operand in operands if not _exact_measure_operand(operand, base)]
    if len(measures) != 1 or not contexts:
        return None
    if any(context is None or context.kind not in {"ref", "call", "access"} for context in contexts):
        return None
    if any(_measure_member_names(context.text) for context in contexts):
        return None
    return contexts


def _exact_ratio_context(expr: str, base: str, operator: str = "/"):
    root = _unwrap_calc_group(parse_mdx_calc_expression(expr))
    if (root is None or root.kind != "binary" or root.name != operator
            or len(root.items) != 2 or not _exact_measure_operand(root.items[0], base)):
        return None
    return _exact_measure_context(root.items[1], base)


def _is_all_context(node) -> bool:
    return bool(
        node.kind == "ref" and len(node.segments) >= 2
        and node.segments[0].text.casefold() != "measures"
        and all(segment.kind == "name" for segment in node.segments[:-1])
        and (
            node.segments[-1].kind == "name"
            and node.segments[-1].text.casefold() in {"(all)", "all"}
            or node.segments[-1].kind == "ident"
            and node.segments[-1].text.casefold() == "allmembers"
        )
    )


def _is_pct_grand_total(expr: str, base: str) -> bool:
    """Recognize the entire ratio, including its denominator measure."""
    if not base:
        return False
    contexts = _exact_ratio_context(expr, base)
    if contexts is not None:
        return all(_is_all_context(context) for context in contexts)
    root = _unwrap_calc_group(parse_mdx_calc_expression(expr))
    if (root is None or root.kind != "binary" or root.name != "/"
            or len(root.items) != 2 or not _exact_measure_operand(root.items[0], base)):
        return False
    denominator = _unwrap_calc_group(root.items[1])
    if denominator is None or denominator.kind != "call" or denominator.name.casefold() != "sum":
        return False
    args = denominator.args()
    return (len(args) == 2 and all(len(arg) == 1 for arg in args)
            and _is_all_context(args[0][0]) and _exact_measure_operand(args[1][0], base))


def _extract_all_pinned_dims(expr: str) -> list[str]:
    """Return the (dimension, hierarchy) names pinned to the All member in a
    grand-total denominator (F-002-07 adversarial R3 F1/F2).

    Excel pins each hierarchy as ``[Dim].[Hier].[(All)]`` or the member-form
    ``[Dim].[Hier].[All]`` (``[(All)]`` is the LEVEL name, ``[All]`` the ALL
    MEMBER unique name — clients echo BOTH, see Bug-5433 / mdschema ALL_MEMBER),
    and also the two-part ``[Dim].[(All)]`` / ``[Dim].[All]``. A true grand total
    pins EVERY queried hierarchy; a row/column total pins a proper subset. We
    return both the leading dimension name AND the (optional) hierarchy name of
    each pin so the evaluator can resolve either against the pivot's dim_cols or
    a hierarchy→level map. The ``.AllMembers`` form carries no explicit pin -> [].
    """
    names: list[str] = []
    for reference in expression_references(
        expr, include_single_quoted_bodies=False,
    ):
        segments = reference.node.segments
        if (
            len(segments) < 2
            or any(segment.kind != "name" for segment in segments)
            or segments[-1].text.casefold() not in {"(all)", "all"}
        ):
            continue
        dim = segments[0].text
        if dim.casefold() == "measures":
            continue
        names.append(dim)
        hier = segments[1].text if len(segments) >= 3 else ""
        if hier and hier.casefold() != "measures" and hier != dim:
            names.append(hier)
    return names


def _is_pct_parent(expr: str, base: str, operator: str = "/") -> bool:
    """Recognize one exact base-measure ratio over a parent context (or, with
    ``operator="-"``, the difference from that parent)."""
    contexts = _exact_ratio_context(expr, base, operator) if base else None
    if contexts is None or len(contexts) != 1:
        return False
    context = contexts[0]
    if context.kind != "ref":
        return False
    segments = context.segments
    return bool(
        len(segments) >= 3 and all(segment.kind == "name" for segment in segments[:2])
        and [segment.text.casefold() for segment in segments[2:]]
        in (["parent"], ["currentmember", "parent"])
        and all(segment.kind == "ident" for segment in segments[2:])
    )


def _extract_parent_ref(expr: str) -> tuple[list[str], list[tuple[int, str]]]:
    """Extract parent member reference from a % of Parent expression.

    Returns ``(parts, ancestor_filters)``. ``.Parent`` navigation carries no
    member key, so ``ancestor_filters`` is always empty here; the tuple shape
    matches :func:`_extract_difference_ref` (``(depth, key)`` entries) so the
    caller treats both uniformly.
    """
    parsed = parse_mdx_expression(expr)
    if parsed.has_error:
        return [], []
    references = [
        reference.node
        for reference in expression_references(
            expr, include_single_quoted_bodies=False,
        )
    ]
    # Keep the old preference for an explicit CurrentMember.Parent path even
    # when a shorter .Parent reference appears earlier in the expression.
    for current_member in (True, False):
        for node in references:
            segments = node.segments
            if (
                len(segments) < 4
                or segments[0].kind != "name"
                or segments[1].kind != "name"
            ):
                if current_member:
                    continue
                if (
                    len(segments) < 3
                    or segments[0].kind != "name"
                    or segments[1].kind != "name"
                ):
                    continue
            if current_member:
                matched = (
                    len(segments) >= 4
                    and segments[2].kind == "ident"
                    and segments[2].dotted
                    and segments[2].text.casefold() == "currentmember"
                    and segments[3].kind == "ident"
                    and segments[3].dotted
                    and segments[3].text.casefold() == "parent"
                )
            else:
                matched = (
                    segments[2].kind == "ident"
                    and segments[2].dotted
                    and segments[2].text.casefold() == "parent"
                )
            if matched:
                return [segments[0].text, segments[1].text], []
    return [], []


def resolve_hierarchy_result_dim(
    names: list[str | None],
    dim_cols: list[str],
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    axis_aliases: dict[str, str] | None = None,
) -> str | None:
    """The result column a ``[Dimension].[Hierarchy]`` reference stands for.

    ``names`` are tried in the order given. A name is a result column, the
    declared alias of one, or a defined hierarchy; a hierarchy stands for its
    deepest level column present in the result. Rank, running total,
    percent of parent and their denominator planner all resolve through this
    one function, so they partition the same way (Bug-10840, Bug-10841).
    """
    by_name = {column.casefold(): column for column in dim_cols}
    by_alias = {
        str(alias).strip().casefold(): column
        for column, alias in (axis_aliases or {}).items()
        if column in dim_cols and str(alias).strip()
    }
    levels_by_hierarchy = {
        str(hierarchy).casefold(): levels
        for hierarchy, levels in (hierarchy_level_dims or {}).items()
    }
    candidates = [str(name).casefold() for name in names if name]
    for lookup in (by_name, by_alias):
        for candidate in candidates:
            if candidate in lookup:
                return lookup[candidate]
    for candidate in candidates:
        for level in reversed(levels_by_hierarchy.get(candidate, [])):
            if str(level).casefold() in by_name:
                return by_name[str(level).casefold()]
    return None


def _resolve_child_dim(
    ref_parts: list[str],
    dim_cols: list[str],
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    axis_aliases: dict[str, str] | None = None,
) -> str:
    """Match ref_member_parts [dim_name, hierarchy_name] to a dim_col."""
    if not ref_parts or not dim_cols:
        return dim_cols[-1] if dim_cols else ""
    return resolve_hierarchy_result_dim(
        list(reversed(ref_parts)), dim_cols, hierarchy_level_dims, axis_aliases,
    ) or dim_cols[-1]


def parent_hierarchy_is_at_all(
    calc: CalcMember, dim_cols: list[str],
    hierarchy_level_dims: dict[str, list[str]] | None, axis_aliases: dict[str, str] | None,
) -> bool:
    """Whether no result column shows the hierarchy whose parent is asked for.

    Every row is then at the All member, which has no parent.
    """
    return calc.calc_type == "pct_parent" and bool(calc.ref_member_parts) and resolve_hierarchy_result_dim(
        list(reversed(calc.ref_member_parts)), dim_cols, hierarchy_level_dims, axis_aliases,
    ) is None


@dataclass(frozen=True)
class SubtotalParent:
    """Which member a subtotal row stands for and what its parent keeps fixed."""
    child: str
    parent_dims: tuple[str, ...]

    @property
    def key_prefix(self) -> tuple:
        return ("__subtotal__", self.child, self.parent_dims)


def subtotal_parent_groups(
    calc: CalcMember, rows: list[dict[str, Any]], dim_cols: list[str], rollups: list | None,
    hierarchy_level_dims: dict[str, list[str]] | None, axis_aliases: dict[str, str] | None,
) -> list[tuple[SubtotalParent, list[dict[str, Any]]]]:
    """Group the subtotal rows by the parent total they need (Bug-19601).

    A row at an upper level stands for a member of that level, so its parent is
    one level above it. A row where the hierarchy is at All has no parent.
    """
    from src.dax.subtotal_engine import dimension_in_row_grain, select_non_detail_rows

    groups: dict[SubtotalParent, list[dict[str, Any]]] = {}
    if not calc.ref_member_parts or not rollups:
        return []
    for row in select_non_detail_rows(rows):
        present = [dim for dim in dim_cols if dimension_in_row_grain(row, dim, rollups)]
        child = resolve_hierarchy_result_dim(
            list(reversed(calc.ref_member_parts)), present, hierarchy_level_dims, axis_aliases,
        )
        if child is not None:
            parent = SubtotalParent(child, tuple(dim for dim in present if dim != child))
            groups.setdefault(parent, []).append(row)
    return list(groups.items())


def _comparison_context(node, base: str):
    contexts = _exact_measure_context(node, base)
    if contexts is None or len(contexts) != 1:
        return None
    context = contexts[0]
    if not _has_difference_reference(context.text):
        return None
    parsed = parse_mdx_expression(context.text)
    if parsed.has_error or not parsed.nodes or parsed.nodes[0].kind != "ref":
        return None
    reference = parsed.nodes[0]
    names = [segment for segment in reference.segments if segment.kind != "ident"]
    navigation = [segment.text.casefold() for segment in reference.segments if segment.kind == "ident"]
    if not navigation:
        return context if len(parsed.nodes) == 1 and all(
            segment.kind in {"name", "key"} for segment in reference.segments
        ) else None
    if not names or any(segment.kind != "name" for segment in names):
        return None
    if navigation in (["currentmember", "prevmember"], ["currentmember", "nextmember"]):
        return context if len(parsed.nodes) == 1 else None
    if navigation in (["currentmember", "lag"], ["currentmember", "lead"]):
        if len(parsed.nodes) == 2 and parsed.nodes[1].kind == "group":
            arguments = parsed.nodes[1].items
            if len(arguments) == 1 and arguments[0].kind == "number":
                return context
    return None


def _context_identity(node):
    # Source spans and whitespace do not belong to member identity. Member
    # captions/keys keep their exact case, as the existing evaluator requires.
    parsed = parse_mdx_expression(node.text)
    def identity(item):
        return (item.kind, item.name.casefold(),
                tuple((segment.kind, segment.text.casefold() if segment.kind == "ident" or index < 2 else segment.text, segment.dotted) for index, segment in enumerate(item.segments)),
                item.text if item.kind in {"number", "string"} else "",
                tuple(identity(child) for child in item.items))
    return tuple(identity(item) for item in parsed.nodes)


def _is_difference(expr: str, base: str) -> bool:
    root = _unwrap_calc_group(parse_mdx_calc_expression(expr))
    return bool(base and root is not None and root.kind == "binary" and root.name == "-"
                and len(root.items) == 2 and _exact_measure_operand(root.items[0], base)
                and _comparison_context(root.items[1], base) is not None)


def _is_pct_difference(expr: str, base: str) -> bool:
    root = _unwrap_calc_group(parse_mdx_calc_expression(expr))
    if not base or root is None or root.kind != "binary" or root.name != "/" or len(root.items) != 2:
        return False
    numerator = _unwrap_calc_group(root.items[0])
    if numerator is None or numerator.kind != "binary" or numerator.name != "-" or len(numerator.items) != 2:
        return False
    current, previous = numerator.items
    comparison = _comparison_context(previous, base)
    denominator = _comparison_context(root.items[1], base)
    return bool(_exact_measure_operand(current, base) and comparison is not None
                and denominator is not None and _context_identity(comparison) == _context_identity(denominator))


def _unwrap_calc_group(node):
    """Strip only transparent one-expression parentheses from a calc node."""
    while node is not None and node.kind == "group" and len(node.items) == 1:
        node = node.items[0]
    return node


def _has_difference_reference(expression: str) -> bool:
    """Whether an operand names a real relative or explicit comparison member."""
    _, relative_dim = _extract_relative_ref(expression)
    if relative_dim:
        return True
    parts, _ancestors = _extract_difference_ref(expression)
    return bool(parts)


def _extract_difference_ref(expr: str) -> tuple[list[str], list[tuple[int, str]]]:
    """Extract the reference member from a Difference expression.

    Returns ``(parts, ancestor_filters)``:

    - ``parts`` is ``[dim_resolution_name, hierarchy, member_value]`` where
      ``member_value`` is the value matched against ``dim_resolution_name``'s
      result column. For a composite-key reference
      (``[geo].[geo].[City].&[Germany]&[Berlin]``) the named level is ``City``
      and the value is the deepest key ``Berlin`` — NOT the level caption.
    - ``ancestor_filters`` carries each ancestor key as
      ``(depth_above_named_level, key)``. The composite key path is
      ancestor-first, so for ``&[Germany]&[Berlin]`` the deepest key
      ``Berlin`` is the named level and ``Germany`` is its immediate parent,
      i.e. ``(1, "Germany")``. The uname carries no ancestor level NAMES, so
      the level is resolved positionally at scope time against the result
      columns (Bug-3619, round-1 review F-P4b1-01 — previously every ancestor
      was mis-tagged with the NAMED level, making the constraint
      self-referential and silently dropped).

    Falls back to the legacy caption form ``[Dim].[Hier].[Member]`` when no
    composite key path is present.
    """
    def _depth_tag(keys: list[str]) -> list[tuple[int, str]]:
        # keys are ancestor-first; the deepest key (keys[-1]) is the named
        # level. An ancestor at index i is (len(keys)-1-i) levels above the
        # named level.
        ancestor_keys = keys[:-1]
        n = len(keys)
        return [(n - 1 - i, k) for i, k in enumerate(ancestor_keys)]

    parsed = parse_mdx_expression(expr)
    if parsed.has_error:
        return [], []
    references = [
        reference.node
        for reference in expression_references(
            expr, include_single_quoted_bodies=False,
        )
    ]

    # Preserve the legacy category precedence: explicit level keys first,
    # hierarchy keys second, then caption references, with source order within
    # each category.
    for node in references:
        segments = node.segments
        if (
            len(segments) < 4
            or segments[0].kind != "name"
            or segments[1].kind != "name"
            or segments[2].kind != "name"
            or segments[0].text.casefold() == "measures"
        ):
            continue
        keys = []
        for segment in segments[3:]:
            if segment.kind != "key":
                break
            keys.append(segment.text)
        if keys:
            return [segments[2].text, segments[1].text, keys[-1]], _depth_tag(keys)

    for node in references:
        segments = node.segments
        if (
            len(segments) < 3
            or segments[0].kind != "name"
            or segments[1].kind != "name"
            or segments[2].kind != "key"
            or segments[0].text.casefold() == "measures"
        ):
            continue
        keys = []
        for segment in segments[2:]:
            if segment.kind != "key":
                break
            keys.append(segment.text)
        if keys:
            hierarchy = segments[1].text
            return [hierarchy, hierarchy, keys[-1]], _depth_tag(keys)

    for node in references:
        segments = node.segments
        if (
            len(segments) >= 3
            and all(segment.kind == "name" for segment in segments[:3])
            and segments[0].text.casefold() != "measures"
        ):
            return [segments[0].text, segments[1].text, segments[2].text], []
    return [], []


def _extract_relative_ref(expr: str) -> tuple[int, str]:
    """Detect a relative reference member (PrevMember/NextMember/Lag/Lead).

    Returns ``(offset, dim_name)`` where ``offset`` is signed — negative for
    backward navigation (PrevMember, Lag(n)) and positive for forward
    (NextMember, Lead(n)) — and ``dim_name`` is the dimension/hierarchy the
    navigation walks. A non-empty ``dim_name`` signals a relative reference was
    detected (the caller routes on that, since ``offset`` can legitimately be 0
    for Lag(0)/Lead(0)). Returns ``(0, "")`` when the reference is absolute so
    the caller falls back to the fixed-member resolver.
    """
    parsed_expressions = embedded_expressions(
        expr, include_single_quoted_bodies=False, rebase_spans=True,
    )
    if not parsed_expressions or any(
        parsed.has_error for parsed in parsed_expressions
    ):
        return 0, ""
    nodes = [node for parsed in parsed_expressions for node in parsed.walk()]
    refs = [node for node in nodes if node.kind == "ref"]
    for reference in refs:
        segments = reference.segments
        for index, navigation in enumerate(segments):
            if (
                navigation.kind != "ident"
                or not navigation.dotted
                or navigation.text.casefold() not in {
                    "prevmember", "nextmember", "lag", "lead",
                }
            ):
                continue
            current_member = (
                index > 0
                and segments[index - 1].kind == "ident"
                and segments[index - 1].dotted
                and segments[index - 1].text.casefold() == "currentmember"
            )
            before_navigation = index - 1 if current_member else index
            if before_navigation <= 0:
                continue
            right = segments[before_navigation - 1]
            if right.kind not in {"name", "key"}:
                continue

            left = None
            if (
                right.kind == "name"
                and right.dotted
                and before_navigation >= 2
                and segments[before_navigation - 2].kind == "name"
            ):
                left = segments[before_navigation - 2]

            if left is not None:
                dim, hier = left.text, right.text
                match_start = left.start
            else:
                dim, hier = right.text, None
                # Key segments include the ampersand in their parser span; the
                # legacy fixed-member guard begins at the bracket itself.
                match_start = right.start + (1 if right.kind == "key" else 0)

            # Bug-6774: navigation from a fixed member is unsupported. Preserve
            # the old refusal by checking the parser-owned candidate start.
            if (
                expr[:match_start].endswith(("].", "].&"))
                and not current_member
            ):
                raise ValueError(
                    "Navigation from a fixed member (for example "
                    "[Time].[Time].[2023].Lag(2)) is not supported in a calculated "
                    "member; use .CurrentMember.Lag(n) or name the target member."
                )

            if dim.casefold() == "measures" or (
                hier is not None and hier.casefold() == "measures"
            ):
                continue

            n = 1
            argument_group = next(
                (
                    node for node in nodes
                    if node.kind == "group"
                    and node.start >= reference.end
                    and not expr[reference.end:node.start].strip()
                ),
                None,
            )
            if (
                argument_group is not None
                and len(argument_group.items) == 1
                and argument_group.items[0].kind == "number"
                and argument_group.items[0].text.isascii()
                and argument_group.items[0].text.isdigit()
            ):
                n = int(argument_group.items[0].text)
            fn = navigation.text.casefold()
            offset = -n if fn in ("prevmember", "lag") else n
            # Prefer the hierarchy (deepest bracket) for dim-col resolution, matching
            # _extract_running_total_dim's candidate order.
            return offset, (hier or dim)
    return 0, ""


def _exact_call_arguments(node, names):
    node = _unwrap_calc_group(node)
    if node is None or node.kind != "call" or node.name.casefold() not in names:
        return None
    arguments = node.args()
    if any(len(argument) != 1 for argument in arguments):
        return None
    return [_unwrap_calc_group(argument[0]) for argument in arguments]


def _navigation_identity(node, suffix):
    """Match one complete hierarchy reference, keeping its declared path."""
    node = _unwrap_calc_group(node)
    if node is None or node.kind != "ref" or len(node.segments) <= len(suffix):
        return None
    prefix, navigation = node.segments[:-len(suffix)], node.segments[-len(suffix):]
    if (any(segment.kind != "name" for segment in prefix)
            or prefix[0].text.casefold() == "measures"
            or any(segment.kind != "ident" for segment in navigation)
            or tuple(segment.text.casefold() for segment in navigation) != suffix):
        return None
    return tuple(segment.text.casefold() for segment in prefix)


def _member_set_identity(node):
    return (_navigation_identity(node, ("members",))
            or _navigation_identity(node, ("currentmember", "level", "members")))


def _is_rank(expr: str, base: str) -> str:
    """Recognize a whole rank over the same member set and exact measure."""
    arguments = _exact_call_arguments(parse_mdx_calc_expression(expr), {"rank"})
    if arguments is None or len(arguments) not in {2, 3}:
        return ""
    current = _navigation_identity(arguments[0], ("currentmember",))
    if current is None:
        return ""
    if len(arguments) == 2 and _member_set_identity(arguments[1]) == current:
        return "rank_asc"
    if not base:
        return ""
    if len(arguments) == 3:
        if (_member_set_identity(arguments[1]) == current
                and _exact_measure_operand(arguments[2], base)):
            return "rank_desc"
        return ""
    ordered = _exact_call_arguments(arguments[1], {"order"})
    if (ordered is None or len(ordered) != 3
            or _member_set_identity(ordered[0]) != current
            or not _exact_measure_operand(ordered[1], base)
            or ordered[2].kind != "name"):
        return ""
    direction = ordered[2].text.casefold()
    if direction in {"asc", "basc"}:
        return "rank_asc"
    return "rank_desc" if direction in {"desc", "bdesc"} else ""


def _is_index(expr: str, base: str) -> bool:
    """Recognize the complete base / average-of-descendants * 100 form."""
    root = _unwrap_calc_group(parse_mdx_calc_expression(expr))
    if (not base or root is None or root.kind != "binary" or root.name != "*"
            or len(root.items) != 2 or root.items[1].kind != "number"
            or root.items[1].text != "100"):
        return False
    ratio = _unwrap_calc_group(root.items[0])
    if (ratio is None or ratio.kind != "binary" or ratio.name != "/"
            or len(ratio.items) != 2 or not _exact_measure_operand(ratio.items[0], base)):
        return False
    average = _exact_call_arguments(ratio.items[1], {"average", "avg"})
    if average is None or len(average) != 2 or not _exact_measure_operand(average[1], base):
        return False
    descendants = _exact_call_arguments(average[0], {"descendants"})
    if descendants is None or len(descendants) not in {1, 2} or not _is_all_context(descendants[0]):
        return False
    if len(descendants) == 1:
        return True
    level, all_member = descendants[1], descendants[0]
    return bool(level.kind == "ref" and len(level.segments) == len(all_member.segments)
                and all(segment.kind == "name" for segment in level.segments)
                and tuple(segment.text.casefold() for segment in level.segments[:-1])
                == tuple(segment.text.casefold() for segment in all_member.segments[:-1]))


def _is_running_total(expr: str, base: str) -> bool:
    """Recognize a whole cumulative prefix, never a fixed Head count."""
    root = _unwrap_calc_group(parse_mdx_calc_expression(expr))
    running = _exact_call_arguments(root, {"running"})
    if running is not None:
        return len(running) == 1 and _exact_measure_operand(running[0], base)
    total = _exact_call_arguments(root, {"sum"})
    if not base or total is None or len(total) != 2 or not _exact_measure_operand(total[1], base):
        return False
    head = _exact_call_arguments(total[0], {"head"})
    if head is None or len(head) != 2:
        return False
    members = _member_set_identity(head[0])
    position = _exact_call_arguments(head[1], {"rank"})
    return bool(members is not None and position is not None and len(position) == 2
                and _navigation_identity(position[0], ("currentmember",)) == members
                and _member_set_identity(position[1]) == members
                and _context_identity(head[0]) == _context_identity(position[1]))


def _sequence_hierarchy_names(expr: str):
    """Parser-owned hierarchy names used by Rank/running CurrentMember."""
    for reference in expression_references(
        expr, include_single_quoted_bodies=False,
    ):
        segments = reference.node.segments
        for index, segment in enumerate(segments):
            if (
                segment.kind != "ident"
                or not segment.dotted
                or segment.text.casefold() != "currentmember"
                or index == 0
                or segments[index - 1].kind != "name"
            ):
                continue
            right = segments[index - 1].text
            left = (
                segments[index - 2].text
                if (
                    index >= 2
                    and segments[index - 1].dotted
                    and segments[index - 2].kind == "name"
                )
                else None
            )
            yield [right, left]


def peer_hierarchy(calc: CalcMember) -> tuple[str, str] | None:
    """The ``(dimension, hierarchy)`` whose other members a calculation reads."""
    if calc.calc_type == "index":
        return calc.index_dimension, calc.index_hierarchy
    if calc.ref_offset_dim and calc.ref_offset:
        return calc.ref_offset_dim, calc.ref_offset_dim
    if calc.calc_type in ("running_total", "rank_asc", "rank_desc"):
        for hierarchy, dimension in _sequence_hierarchy_names(calc.expression):
            return dimension or hierarchy, hierarchy
    return None


def _sequence_hierarchy_dims(expr: str, hierarchy_level_dims: dict[str, list[str]] | None) -> list[str]:
    levels = {name.casefold(): dimensions for name, dimensions in (hierarchy_level_dims or {}).items()}
    for names in _sequence_hierarchy_names(expr):
        for name in names:
            if name and name.casefold() in levels:
                return list(levels[name.casefold()])
    return []


def _extract_running_total_dim(
    expr: str, dim_cols: list[str],
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    axis_aliases: dict[str, str] | None = None,
) -> str | None:
    """Resolve the current level through the shared hierarchy/result owner."""
    for names in _sequence_hierarchy_names(expr):
        resolved = resolve_hierarchy_result_dim(names, dim_cols, hierarchy_level_dims, axis_aliases)
        if resolved is not None:
            return resolved
    return None


def _eval_pct_grand_total(
    calc: CalcMember,
    rows: list[dict],
    peer_rows: list[dict] | None = None,
    reaggregated_total: Any = None,
    require_reaggregated: bool = False,
) -> None:
    """Evaluate % of Grand Total: cell / grand total for same measure.

    ``peer_rows`` (default ``rows``) is the DETAIL peer set the grand total is
    summed over; a custom-group synthetic row is excluded from it but still
    assigned its own ratio (F-002-01 / Bug-6065).

    ``reaggregated_total`` (F-002-04): when the base measure is NON-ADDITIVE
    (avg / count_distinct) the grand total cannot be the sum of the already
    aggregated leaf cells — SSAS re-aggregates the measure over the full grain.
    When a re-aggregated total is supplied it is used as the denominator instead
    of the sum-of-cells.

    ``require_reaggregated`` (adversarial R3 F2): True for a non-additive base.
    In that case the sum-of-cells is a WRONG denominator, so when no re-aggregated
    total is available (the re-query returned empty / NULL for this grain) the
    ratio is left undefined (None) — NEVER silently computed as sum-of-averages.
    """
    base = calc.base_measure
    denom_rows = peer_rows if peer_rows is not None else rows
    if reaggregated_total is not None:
        try:
            total = _to_decimal(reaggregated_total)
        except (ValueError, TypeError):
            total = None
    elif require_reaggregated:
        # Non-additive measure with no usable re-aggregated denominator: the only
        # mathematically valid denominator is unavailable, so emit blanks rather
        # than the wrong sum-of-averages (fail closed on the number, not open).
        for r in rows:
            r[calc.name] = None
        return
    else:
        total = Decimal(0)
        for r in denom_rows:
            val = r.get(base)
            if val is not None:
                try:
                    total = _safe_op(total, _to_decimal(val), "+")
                except (ValueError, TypeError):
                    pass

    for r in rows:
        val = _contextual_numerator(calc, r)
        if val is not None and total is not None and total != 0:
            try:
                r[calc.name] = _decimal_to_float(_safe_op(_to_decimal(val), total, "/"))
            except (ValueError, TypeError):
                r[calc.name] = None
        else:
            r[calc.name] = None


def _eval_without_parent(calc: CalcMember, rows: list[dict]) -> None:
    """Rows at the All member: its parent is NULL, so ``m - NULL`` is m and ``m / NULL`` is empty."""
    for row in rows:
        row[calc.name] = None
        if calc.parent_difference:
            try:
                row[calc.name] = _decimal_to_float(_to_decimal(_contextual_numerator(calc, row)))
            except (ValueError, TypeError):
                pass  # Not a number: the cell stays empty.


def _eval_pct_parent(
    calc: CalcMember,
    rows: list[dict],
    dim_cols: list[str],
    peer_rows: list[dict] | None = None,
    reaggregated_parents: dict[tuple, Any] | None = None,
    require_reaggregated: bool = False,
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    axis_aliases: dict[str, str] | None = None,
) -> None:
    """Evaluate % of Parent: cell / parent member's value.

    ``peer_rows`` (default ``rows``) is the DETAIL peer set the parent totals are
    summed over, excluding custom-group synthetic rows (F-002-01 / Bug-6065).

    ``reaggregated_parents`` (F-002-04): for a NON-ADDITIVE base measure the
    parent total is the measure re-aggregated over that parent's grain, NOT the
    sum of the child leaf cells (which are themselves averages / distinct counts).
    It is keyed by the same ``parent_key`` tuple this function derives. When a
    key is present its value is used as the parent denominator.

    ``require_reaggregated`` (adversarial R3 F2): True for a non-additive base.
    For any parent whose re-aggregated total is missing (the re-query returned
    empty / NULL for that parent grain) the ratio is left undefined (None) — the
    sum-of-cells fallback is a WRONG denominator and must never be used.
    """
    base = calc.base_measure
    denom_rows = peer_rows if peer_rows is not None else rows
    if parent_hierarchy_is_at_all(calc, dim_cols, hierarchy_level_dims, axis_aliases):
        _eval_without_parent(calc, rows)
        return
    if not dim_cols:
        # Grand-total degenerate case: use a re-aggregated grand total when the
        # planner supplied one under the grand-total key.
        _grand = None
        if reaggregated_parents:
            _grand = reaggregated_parents.get(("__all__",))
        _eval_pct_grand_total(
            calc, rows, peer_rows=peer_rows, reaggregated_total=_grand,
            require_reaggregated=require_reaggregated,
        )
        return

    child_dim = _resolve_child_dim(
        calc.ref_member_parts, dim_cols, hierarchy_level_dims, axis_aliases,
    )
    child_idx = dim_cols.index(child_dim) if child_dim in dim_cols else len(dim_cols) - 1
    parent_dims = [dc for i, dc in enumerate(dim_cols) if i != child_idx]

    parent_totals: dict[tuple, Decimal] = {}
    for r in denom_rows:
        parent_key = tuple(_aggregate_partition_token(row_member_key(r, dc)) for dc in parent_dims) if parent_dims else ("__all__",)
        val = r.get(base)
        if val is not None:
            try:
                parent_totals[parent_key] = _safe_op(parent_totals.get(parent_key, Decimal(0)), _to_decimal(val), "+")
            except (ValueError, TypeError):
                pass

    for r in rows:
        parent_key = tuple(_aggregate_partition_token(row_member_key(r, dc)) for dc in parent_dims) if parent_dims else ("__all__",)
        # F-002-04: a re-aggregated non-additive parent total overrides the
        # sum-of-cells for this parent key when the re-query supplied one.
        reagg = reaggregated_parents.get(parent_key) if reaggregated_parents else None
        if reagg is not None:
            try:
                total = _to_decimal(reagg)
            except (ValueError, TypeError):
                total = None
        elif require_reaggregated:
            # Non-additive and no re-aggregated parent total for this grain:
            # blank the cell rather than divide by the wrong sum-of-averages.
            total = None
        else:
            total = parent_totals.get(parent_key, Decimal(0))
        val = _contextual_numerator(calc, r)
        if calc.parent_difference:
            try:
                r[calc.name] = (
                    _decimal_to_float(_safe_op(_to_decimal(val), total, "-"))
                    if val is not None and total is not None else None
                )
            except (ValueError, TypeError):
                r[calc.name] = None
        elif val is not None and total is not None and total != 0:
            try:
                r[calc.name] = _decimal_to_float(_safe_op(_to_decimal(val), total, "/"))
            except (ValueError, TypeError):
                r[calc.name] = None
        else:
            r[calc.name] = None


def _resolve_axis_total_pinned_dims(
    calc: CalcMember,
    dim_cols: list[str],
    row_axis_dims: list[str] | None,
    col_axis_dims: list[str] | None,
) -> list[str] | None:
    """Resolve which dim_cols are HELD FIXED for a % of Row/Column Total (Bug-8206).

    A ``% of Row Total`` totals over the column axis, so the ROW-axis dims are
    fixed (the partition); a ``% of Column Total`` fixes the COLUMN-axis dims.

    Returns the ordered list of pinned dim_cols, or ``None`` when the axis split
    is unknown / the totalled axis is empty — the caller then blanks the cells
    (fail closed) rather than computing over the wrong grain.
    """
    row_dims = [d for d in (row_axis_dims or []) if d in dim_cols]
    col_dims = [d for d in (col_axis_dims or []) if d in dim_cols]
    if calc.calc_type == "pct_row_total":
        fixed, totalled = row_dims, col_dims
    elif calc.calc_type == "pct_col_total":
        fixed, totalled = col_dims, row_dims
    elif calc.calc_type == "pct_axis_total" and calc.axis_total_denom_dims:
        # Hierarchy-named form: the named dims identify the axis being totalled.
        # Resolve each named dim against the row/col split to find which axis it
        # is on; the OTHER axis is fixed. Fall back to fail-closed (None) if the
        # named dims can't be mapped.
        named_lower = {n.lower() for n in calc.axis_total_denom_dims}
        named_on_row = any(d.lower() in named_lower for d in row_dims)
        named_on_col = any(d.lower() in named_lower for d in col_dims)
        if named_on_row and not named_on_col:
            # Named dim is on the row axis -> totalling over rows -> COLUMN total.
            fixed, totalled = col_dims, row_dims
        elif named_on_col and not named_on_row:
            # Named dim is on the column axis -> totalling over columns -> ROW total.
            fixed, totalled = row_dims, col_dims
        else:
            # Ambiguous or unresolvable: fail closed.
            return None
    else:
        # Generic pct_axis_total with no denom_dims: fail closed.
        return None

    # The split must be known: at least one dim on the axis being totalled.
    # Without a totalled axis the "total" is a single cell (ratio == 1) which is
    # never what the user asked for — treat as unknown and fail closed.
    if not row_axis_dims and not col_axis_dims:
        return None
    if not totalled:
        return None
    return fixed


def _eval_pct_axis_total(
    calc: CalcMember,
    rows: list[dict],
    pinned_dims: list[str] | None,
    peer_rows: list[dict] | None = None,
    reaggregated_totals: dict[tuple, Any] | None = None,
    require_reaggregated: bool = False,
) -> None:
    """Evaluate % of Row Total / % of Column Total (Bug-8206).

    ``pinned_dims`` are the dim_cols held FIXED (the partition); the denominator
    for a cell is the base measure totalled over the peers that share the pinned
    values — i.e. summed across the OTHER (totalled) axis. This is the % of Parent
    contract generalised to an arbitrary fixed-dim subset.

    ``reaggregated_totals`` (F-002-04 parity): for a NON-ADDITIVE base measure the
    partition total is the measure re-aggregated at the pinned grain, keyed by the
    typed pinned value tuple, NOT the sum of the leaf cells.

    ``require_reaggregated`` True for a non-additive base: a partition whose
    re-aggregated total is missing is left undefined (None) — the sum-of-cells
    fallback is a WRONG denominator and is never used.

    When ``pinned_dims`` is None the axis split is unknown; every cell is blanked
    (fail closed) rather than computing a wrong ratio.
    """
    base = calc.base_measure
    if pinned_dims is None:
        for r in rows:
            r[calc.name] = None
        return

    denom_rows = peer_rows if peer_rows is not None else rows

    def _part_key(r: dict) -> tuple:
        if not pinned_dims:
            return ("__all__",)
        return tuple(_aggregate_partition_token(row_member_key(r, dc)) for dc in pinned_dims)

    part_totals: dict[tuple, Decimal] = {}
    for r in denom_rows:
        key = _part_key(r)
        val = r.get(base)
        if val is not None:
            try:
                part_totals[key] = _safe_op(part_totals.get(key, Decimal(0)), _to_decimal(val), "+")
            except (ValueError, TypeError):
                pass

    for r in rows:
        key = _part_key(r)
        reagg = reaggregated_totals.get(key) if reaggregated_totals else None
        if reagg is not None:
            try:
                total = _to_decimal(reagg)
            except (ValueError, TypeError):
                total = None
        elif require_reaggregated:
            total = None
        else:
            total = part_totals.get(key, Decimal(0))
        val = _contextual_numerator(calc, r)
        if val is not None and total is not None and total != 0:
            try:
                r[calc.name] = _decimal_to_float(_safe_op(_to_decimal(val), total, "/"))
            except (ValueError, TypeError):
                r[calc.name] = None
        else:
            r[calc.name] = None


def _eval_index(
    calc: CalcMember, rows: list[dict], peer_rows: list[dict] | None = None,
    partition_dims: list[str] | None = None,
) -> None:
    """Average the declared peer set at each unchanged cell coordinate.

    ``peer_rows`` (default ``rows``) is the DETAIL peer set the average is taken
    over, excluding custom-group synthetic rows (F-002-01 / Bug-6065).
    """
    base = calc.base_measure
    denom_rows = peer_rows if peer_rows is not None else rows
    from src.dax.subtotal_engine import select_detail_rows
    denom_rows = [row for row in select_detail_rows(denom_rows) if not row.get(CALC_GROUP_ROW_KEY)]
    totals: dict[tuple, tuple[Decimal, int]] = {}
    def key(row):
        return _difference_partition_key(row, partition_dims or [])
    for r in denom_rows:
        val = r.get(base)
        if val is not None:
            try:
                total, count = totals.get(key(r), (Decimal(0), 0))
                totals[key(r)] = (_safe_op(total, _to_decimal(val), "+"), count + 1)
            except (ValueError, TypeError):
                pass

    for r in rows:
        total, count = totals.get(key(r), (Decimal(0), 0))
        avg = _safe_op(total, count, "/") if count > 0 else Decimal(0)
        val = r.get(base)
        if val is not None and avg != 0:
            try:
                r[calc.name] = _decimal_to_float(_safe_op(_safe_op(_to_decimal(val), avg, "/"), 100, "*"))
            except (ValueError, TypeError):
                r[calc.name] = None
        else:
            r[calc.name] = None


def _difference_partition_key(row: dict, dimensions: list[str]) -> tuple:
    """Keep peer identity separate from member captions, including SQL NULL."""
    return tuple(member_key_identity(row_member_key(row, dimension)) for dimension in dimensions)


def _eval_difference(
    calc: CalcMember,
    rows: list[dict],
    dim_cols: list[str],
    peer_rows: list[dict] | None = None,
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    axis_aliases: dict[str, str] | None = None,
) -> None:
    """Evaluate Difference From: cell - reference cell.

    ``peer_rows`` (default ``rows``) is the DETAIL peer set the reference member
    value is resolved from, excluding custom-group synthetic rows (F-002-01 /
    Bug-6065).
    """
    base = calc.base_measure
    ref = calc.ref_member_parts
    ref_source_rows = peer_rows if peer_rows is not None else rows

    if not ref or len(ref) < 3:
        for r in rows:
            r[calc.name] = None
        return

    ref_dim, ref_member, scope_dims, ancestor_filters = _difference_ref_scope(
        calc, dim_cols, hierarchy_level_dims, axis_aliases,
    )

    def _peer_key(r: dict) -> tuple:
        return _difference_partition_key(r, [dc for dc in dim_cols if dc not in scope_dims])

    _matches_ref = _difference_reference_test(
        [*ancestor_filters, (ref_dim, ref_member)], ref_source_rows,
    )

    ref_val_map: dict[tuple, Decimal | None] = {}
    for r in ref_source_rows:
        if _matches_ref(r):
            val = r.get(base)
            try:
                ref_val_map[_peer_key(r)] = _to_decimal(val)
            except (ValueError, TypeError):
                pass

    for r in rows:
        key = _peer_key(r)
        ref_val = ref_val_map.get(key)
        val = r.get(base)
        if key in ref_val_map:
            try:
                value = _to_decimal(val)
                r[calc.name] = _decimal_to_float(_safe_op(value, ref_val, "-"))
            except (ValueError, TypeError):
                r[calc.name] = None
        else:
            r[calc.name] = None


def _difference_ref_scope(
    calc: CalcMember,
    dim_cols: list[str],
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    axis_aliases: dict[str, str] | None = None,
) -> tuple[str, str, set[str], list[tuple[str, str]]]:
    """Resolve the reference scope for a Difference / % Difference member.

    Returns ``(ref_dim, ref_member, scope_dims, ancestor_filters)`` where:
    - ``ref_dim`` is the result column the named-level value is matched against,
    - ``ref_member`` is that value (the deepest key for composite refs),
    - ``scope_dims`` are the columns to EXCLUDE from the peer key (named dim +
      any ancestor dims present in ``dim_cols``),
    - ``ancestor_filters`` are the (column, value) ancestor constraints that
      actually map to a result column (Bug-3619 ancestor scoping).

    F-P4b1-01: ancestor keys arrive as ``(depth_above_named_level, key)``.
    The result columns ``dim_cols`` are the hierarchy levels in their natural
    (coarse→fine) order, so the column ``depth`` positions before the
    named-level column is the ancestor's level. Resolving positionally avoids
    the previous self-referential mis-tag where every ancestor was assigned the
    named level and then dropped by the ``a_col != ref_dim`` guard.
    """
    ref = calc.ref_member_parts
    ref_dim = resolve_hierarchy_result_dim(
        ref[:2], dim_cols, hierarchy_level_dims, axis_aliases,
    ) or _resolve_ref_dim_col(ref[0], dim_cols)
    ref_member = ref[2]
    scope_dims = {ref_dim}
    ancestor_filters: list[tuple[str, str]] = []
    named_idx = dim_cols.index(ref_dim) if ref_dim in dim_cols else -1
    for depth, a_key in calc.ref_ancestor_filters:
        a_col = ""
        if named_idx >= 0 and depth >= 1:
            anc_idx = named_idx - depth
            if 0 <= anc_idx < len(dim_cols):
                a_col = dim_cols[anc_idx]
        if a_col and a_col != ref_dim and a_col not in scope_dims:
            ancestor_filters.append((a_col, a_key))
            scope_dims.add(a_col)
    return ref_dim, ref_member, scope_dims, ancestor_filters


def _difference_reference_test(
    keys: list[tuple[str, str]], rows: list[dict],
) -> Callable[[dict], bool]:
    """Match the reference's typed coordinate, with ancestors before the leaf.

    Resolve legacy keys over complete paths, so a spelling under another
    parent cannot make a fully qualified reference ambiguous.
    """
    typed = tuple(key.startswith(TYPED_KEY_PREFIX) for _, key in keys)
    path = tuple(decode_member_key_token(key) if is_typed else key
                 for (_, key), is_typed in zip(keys, typed))
    if not all(typed):
        path = resolve_legacy_member_key_path(
            path,
            typed_key_mask=typed,
            row_paths=[tuple(row_member_key(row, column) for column, _ in keys)
                       for row in rows if all(column in row for column, _ in keys)],
        )
    wanted = [(column, member_key_identity(value)) for (column, _), value in zip(keys, path)]
    return lambda row: all(
        column in row and member_key_identity(row_member_key(row, column)) == identity
        for column, identity in wanted
    )


def _resolve_ref_dim_col(name: str, dim_cols: list[str]) -> str:
    """Map a reference dimension/level name to its result column (CI match)."""
    if name in dim_cols:
        return name
    lower_map = {d.lower(): d for d in dim_cols}
    return lower_map.get((name or "").lower(), name)


def _eval_pct_difference(
    calc: CalcMember,
    rows: list[dict],
    dim_cols: list[str],
    peer_rows: list[dict] | None = None,
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    axis_aliases: dict[str, str] | None = None,
) -> None:
    """Evaluate % Difference From: (cell - ref) / ref.

    ``peer_rows`` (default ``rows``) is the DETAIL peer set the reference member
    is resolved from, excluding custom-group synthetic rows (F-002-01 /
    Bug-6065).
    """
    _eval_difference(calc, rows, dim_cols, peer_rows=peer_rows,
                     hierarchy_level_dims=hierarchy_level_dims, axis_aliases=axis_aliases)
    base_name = calc.name
    ref_parts = calc.ref_member_parts
    ref_source_rows = peer_rows if peer_rows is not None else rows
    if not ref_parts or len(ref_parts) < 3:
        return

    ref_dim, ref_member, scope_dims, ancestor_filters = _difference_ref_scope(
        calc, dim_cols, hierarchy_level_dims, axis_aliases,
    )

    def _peer_key(r: dict) -> tuple:
        return _difference_partition_key(r, [dc for dc in dim_cols if dc not in scope_dims])

    _matches_ref = _difference_reference_test(
        [*ancestor_filters, (ref_dim, ref_member)], ref_source_rows,
    )

    ref_val_map: dict[tuple, float] = {}
    for r in ref_source_rows:
        if _matches_ref(r):
            v = r.get(calc.base_measure)
            if v is not None:
                try:
                    ref_val_map[_peer_key(r)] = float(v)
                except (ValueError, TypeError):
                    pass

    for r in rows:
        diff = r.get(base_name)
        if diff is not None:
            ref_val = ref_val_map.get(_peer_key(r))
            if ref_val and ref_val != 0:
                r[base_name] = diff / ref_val
            else:
                r[base_name] = None


def _eval_difference_relative(
    calc: CalcMember,
    rows: list[dict],
    dim_cols: list[str],
    peer_rows: list[dict] | None = None,
    pct: bool = False,
    member_context: tuple[str, list[Any]] | None = None,
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    axis_aliases: dict[str, str] | None = None,
) -> None:
    """Evaluate a Difference From a RELATIVE member (PrevMember/NextMember/
    Lag/Lead).

    Bug-6067: the absolute-reference path resolves a FIXED member value and
    returned an all-blank column for relative navigations, which carry no
    member key. This instead compares each cell to the cell of the member
    ``calc.ref_offset`` positions away along the ordered members of the target
    dimension, partitioned by the other dims — standard MDX PrevMember/Lag
    semantics. ``pct`` yields ``(cell - ref) / ref`` instead of ``cell - ref``.
    The reference set is the DETAIL ``peer_rows`` (excludes synthetic group
    rows), matching the absolute path.
    """
    base = calc.base_measure
    offset = calc.ref_offset
    target_dim = _resolve_ref_dim_col(
        member_context[0] if member_context is not None else calc.ref_offset_dim,
        dim_cols,
    )
    ref_source_rows = peer_rows if peer_rows is not None else rows

    # offset 0 (Lag(0)/Lead(0)) is a valid self-reference -> zero difference,
    # so it is NOT a blanking condition; only an unresolvable target dim or
    # missing base measure blanks the column (R3 Codex finding).
    singleton_root = (member_context is not None and member_context[1] == [None]
                      and member_context[0] not in dim_cols)
    if not base or (target_dim not in dim_cols and not singleton_root):
        for r in rows:
            r[calc.name] = None
        return

    partition_dims = _sequence_partition_dims(
        calc, dim_cols, target_dim, hierarchy_level_dims, axis_aliases,
    )
    aliases = axis_aliases or {}
    identity_dims = list(dict.fromkeys(aliases.get(dim, dim) for dim in dim_cols if dim not in partition_dims))

    def coordinate(member):
        return {source: member[dim] for dim, source in {**{dim: dim for dim in identity_dims}, **aliases}.items()
                if dim in member and source in identity_dims}

    def member_key(member, *, row_coordinate=False):
        # A single-key sequence carries scalar values, including JSON objects.
        # Only cell rows and multi-key hierarchy paths are coordinates.
        if len(identity_dims) > 1:
            values = coordinate(member) if isinstance(member, dict) else {}
            if not set(identity_dims).issubset(values):
                raise ValueError("Relative navigation requires complete hierarchy member paths.")
            return tuple(member_key_identity(values[dimension]) for dimension in identity_dims)
        return member_key_identity(coordinate(member).get(aliases.get(target_dim, target_dim))
                                   if row_coordinate else member)

    # Keep local cell order for zero offsets. Nonzero offsets use the governed
    # sequence supplied separately from these possibly sparse cells.
    _sort_key = _axis_order_key_fn(ref_source_rows, target_dim)

    # Order the target members and map member -> value within each partition,
    # from the detail peer rows.
    groups: dict[tuple, list[dict]] = {}
    for r in ref_source_rows:
        key = _difference_partition_key(r, partition_dims)
        groups.setdefault(key, []).append(r)

    ordered_members: dict[tuple, list[Any]] = {}
    member_val: dict[tuple, dict[Any, Decimal | None]] = {}
    unusable_members: dict[tuple, set[Any]] = {}
    for key, group in groups.items():
        group_sorted = sorted(group, key=_sort_key)
        members: list[Any] = []
        vmap: dict[Any, Decimal | None] = {}
        unusable: set[Any] = set()
        for g in group_sorted:
            mv = member_key(g, row_coordinate=True)
            val = g.get(base)
            try:
                fval = _to_decimal(val)
            except (ValueError, TypeError):
                fval = None
                unusable.add(mv)
            if mv in vmap:
                # Bug-6775: detail rows finer than the axis give one member
                # several values in a partition. Picking the first row would
                # compare against an arbitrary row, not the member's total, so
                # a reference to such a member blanks instead (fail safe).
                if fval != vmap[mv]:
                    unusable.add(mv)
                continue  # keep first occurrence's position
            members.append(mv)
            vmap[mv] = fval
        unusable_members[key] = unusable
        ordered_members[key] = members
        member_val[key] = vmap

    # Bug-10783: member position comes from the complete governed enumeration,
    # while a missing cell in a partition stays missing. Equal populated sets
    # can both omit an interior member and cannot establish this context.
    context_positions = None
    if offset:
        if member_context is None:
            raise ValueError(
                "A relative calculated member cannot be evaluated with sparse "
                "or unverified member context because the complete hierarchy "
                "member sequence is unavailable."
            )
        sequence = list(dict.fromkeys(member_key(member) for member in member_context[1]))
        sequence_members = set(sequence)
        if any(
            member not in sequence_members
            for members in ordered_members.values() for member in members
        ):
            raise ValueError("The complete hierarchy member context does not match the returned cells.")
        ordered_members = {key: sequence for key in groups}
        context_positions = {member: index for index, member in enumerate(sequence)}

    for r in rows:
        key = _difference_partition_key(r, partition_dims)
        members = ordered_members.get(key, [])
        vmap = member_val.get(key, {})
        cur_member = member_key(r, row_coordinate=True)
        cur_val = r.get(base)
        try:
            idx = context_positions[cur_member] if context_positions is not None else members.index(cur_member)
        except (KeyError, ValueError):
            r[calc.name] = None
            continue
        ref_idx = idx + offset
        ref_member = members[ref_idx] if 0 <= ref_idx < len(members) else None
        if ref_member in unusable_members.get(key, set()):
            # Unknown or conflicting values are not genuine MDX empty cells.
            r[calc.name] = None
            continue
        ref_val = vmap.get(ref_member)
        try:
            # Bug-10896: a missing cell or nonexistent predecessor is empty;
            # the existing arithmetic owner applies the same rule as A - B.
            value = _to_decimal(cur_val)
            diff = _safe_op(value, ref_val, "-")
            r[calc.name] = _decimal_to_float(
                _safe_op(diff, ref_val, "/") if pct else diff
            )
        except (ValueError, TypeError):
            r[calc.name] = None


def _copy_calculated_peer_values(name, peers, displayed, dim_cols):
    """Project a level calculation to display positions by the full coordinate."""
    values = {_difference_partition_key(row, dim_cols): row.get(name)
              for row in peers}
    for row in displayed:
        row[name] = values.get(_difference_partition_key(row, dim_cols))


def _sequence_partition_dims(calc, dim_cols, target_dim, hierarchy_level_dims, axis_aliases):
    if target_dim:
        hierarchy_dims = set(_sequence_hierarchy_dims(calc.expression, hierarchy_level_dims))
        hierarchy_dims.add((axis_aliases or {}).get(target_dim, target_dim))
        return [dim for dim in dim_cols if (axis_aliases or {}).get(dim, dim) not in hierarchy_dims]
    # A hierarchy absent from the data grain is at its singleton All/default
    # coordinate. Independent dimensions still partition its level's peers.
    has_current_member = any(segment.text.casefold() == "currentmember"
                             for reference in expression_references(calc.expression)
                             for segment in reference.node.segments if segment.kind == "ident")
    return list(dim_cols) if has_current_member else []


def _eval_running_total(
    calc: CalcMember,
    rows: list[dict],
    dim_cols: list[str],
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    axis_aliases: dict[str, str] | None = None,
    member_context: tuple[str, list[Any]] | None = None,
    ordered_peers: bool = False,
) -> None:
    """Evaluate Running Total: cumulative sum partitioned by non-target dims.

    The target dimension is extracted from the MDX expression's hierarchy
    reference. Rows are sorted by the target dimension within each partition
    before accumulation so that order is deterministic regardless of DB
    result ordering.
    """
    base = calc.base_measure
    target_dim = _extract_running_total_dim(
        calc.expression, dim_cols, hierarchy_level_dims, axis_aliases,
    )
    partition_dims = _sequence_partition_dims(calc, dim_cols, target_dim, hierarchy_level_dims, axis_aliases)

    # Order the cumulative sequence by real axis order (semantic value, then
    # first-appearance ordinal), never caption alphabetical — an alphabetical
    # fallback accumulates arbitrary text members in the wrong order and yields
    # wrong running totals.
    _sort_key = _axis_order_key_fn(rows, target_dim)
    if ordered_peers:
        # The governed peer SQL orders complete ancestor paths. Preserve that
        # order within each independent partition, including repeated leaf keys
        # and partitions that omit some members.
        positions = {id(row): index for index, row in enumerate(rows)}

        def _sort_key(row):
            return (positions[id(row)],)

    if member_context is not None and target_dim:
        # Bug-10842: position comes from the complete governed member
        # sequence. First appearance across sparse groups is not an order: a
        # group that lacks a member would push it behind later ones.
        positions = {
            member: index for index, member in enumerate(dict.fromkeys(
                member_key_identity(member) for member in member_context[1]
            ))
        }
        # Bug-10888: a returned member the enumeration does not list (the
        # blank member of rows with no key) is added after the listed
        # members, in the order it is returned. It is one extra step of the
        # running total, not a reason to fail the whole pivot.
        for row in rows:
            positions.setdefault(
                member_key_identity(row.get(target_dim)), len(positions),
            )

        def _sort_key(row: dict) -> tuple:  # noqa: F811
            return (positions[member_key_identity(row.get(target_dim))],)

    if not partition_dims:
        sorted_rows = sorted(rows, key=_sort_key)
        running = None
        for r in sorted_rows:
            val = r.get(base)
            if val is not None:
                try:
                    running = _safe_op(running, _to_decimal(val), "+")
                except (ValueError, TypeError):
                    pass
            r[calc.name] = _decimal_to_float(running)
        return

    partitions: dict[tuple, list[dict]] = {}
    for r in rows:
        key = _difference_partition_key(r, partition_dims)
        partitions.setdefault(key, []).append(r)

    for group in partitions.values():
        group.sort(key=_sort_key)
        running = None
        for r in group:
            val = r.get(base)
            if val is not None:
                try:
                    running = _safe_op(running, _to_decimal(val), "+")
                except (ValueError, TypeError):
                    pass
            r[calc.name] = _decimal_to_float(running)


def _eval_rank(
    calc: CalcMember,
    rows: list[dict],
    dim_cols: list[str],
    ascending: bool = True,
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    axis_aliases: dict[str, str] | None = None,
) -> None:
    """Evaluate Rank: assign rank based on measure value, partitioned by non-target dims."""
    base = calc.base_measure
    target_dim = _extract_running_total_dim(
        calc.expression, dim_cols, hierarchy_level_dims, axis_aliases,
    )
    partition_dims = _sequence_partition_dims(calc, dim_cols, target_dim, hierarchy_level_dims, axis_aliases)

    if not partition_dims:
        if calc.rank_set_order:
            for position, row in enumerate(rows, start=1):
                row[calc.name] = position
        else:
            _rank_rows(calc.name, base, rows, ascending, ordinal=calc.rank_ordinal)
        return

    partitions: dict[tuple, list[dict]] = {}
    for r in rows:
        key = _difference_partition_key(r, partition_dims)
        partitions.setdefault(key, []).append(r)

    for group in partitions.values():
        if calc.rank_set_order:
            for position, row in enumerate(group, start=1):
                row[calc.name] = position
        else:
            _rank_rows(calc.name, base, group, ascending, ordinal=calc.rank_ordinal)


def _rank_rows(name: str, base: str, rows: list[dict], ascending: bool, *, ordinal: bool = False) -> None:
    vals: list[tuple[int, Decimal | None]] = []
    for i, r in enumerate(rows):
        v = r.get(base)
        try:
            # Three-argument Rank compares an empty numeric expression as zero;
            # two-argument Rank retains the ordered set's ordinal positions.
            value = _to_decimal(v) if v is not None else (None if ordinal else Decimal(0))
            vals.append((i, value))
        except (ValueError, TypeError):
            vals.append((i, None))

    sortable = vals if ordinal else [(i, v) for i, v in vals if v is not None]
    # The ordered set includes empty members. Empty sort values precede
    # nonempty values in ascending MDX Order; ties retain input member order.
    sortable.sort(key=lambda x: (x[1] is not None, x[1] or 0), reverse=not ascending)

    # F-002-14: Excel's RANK assigns equal values the SAME rank — competition
    # ranking (1, 2, 2, 4), where the next distinct value skips the tied
    # positions. The previous sequential numbering gave tied rows arbitrary
    # distinct ranks that depended on input order.
    rank_map: dict[int, int] = {}
    prev_val: Decimal | None = None
    rank = 0
    for position, (idx, v) in enumerate(sortable, start=1):
        if ordinal or prev_val is None or v != prev_val:
            rank = position
            prev_val = v
        rank_map[idx] = rank

    for i, r in enumerate(rows):
        r[name] = rank_map.get(i)


def _eval_aggregate_set(
    calc: CalcMember,
    rows: list[dict],
    measure_cols: list[str],
    dim_cols: list[str],
    measures_meta: list[dict[str, Any]] | None = None,
    requery_results: dict[tuple, Any] | None = None,
    axis_aliases: dict[str, str] | None = None,
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    source_owned_measures: set[str] | None = None,
    rollups: list | None = None,
) -> list[dict]:
    """Evaluate dimension-level Aggregate({member set}).

    Finds rows whose dimension value matches any member in the set,
    aggregates their measure values respecting each measure's default_agg,
    and appends a synthetic group row for every partition, also for the
    totals of the other fields that *rollups* describe.
    """
    if not calc.aggregate_members:
        return rows

    target_dim, in_group, _paths = _aggregate_group_selector(
        calc, dim_cols, axis_aliases, hierarchy_level_dims,
    )

    # A row is grouped at its own grain, so a total's rolled-up field is never
    # read as a blank member. The planner uses the same selection and keys.
    matching = _group_source_rows(rows, target_dim, in_group, rollups)
    if not matching:
        return rows

    measure_agg: dict[str, str] = {}
    owner_aggregate_measures: set[str] = {name.casefold() for name in source_owned_measures or ()}
    if measures_meta:
        for m in measures_meta:
            mname = m.get("name", "")
            if mname:
                agg, owner_required = _custom_group_agg_info(m)
                measure_agg[mname.lower()] = agg
                if owner_required:
                    owner_aggregate_measures.add(mname.lower())

    # F-002-09: a custom group spans only the target dimension. When OTHER
    # dimensions are present on the pivot, the group must be aggregated SEPARATELY
    # within each other-dimension tuple, emitting one synthetic group row per
    # partition — not one row that folds every partition's facts together and
    # mislabels them with matching[0]'s other-dimension values. Mirror the
    # partitioning already used by _eval_rank / _eval_running_total.
    other_dims = [dc for dc in dim_cols if dc != target_dim]

    partitions: dict[tuple, list[dict]] = {}
    for r in matching:
        key, _pinned = _group_partition(r, other_dims, rollups)
        partitions.setdefault((key, tuple(sorted(_row_grain(r).items()))), []).append(r)

    new_rows: list[dict] = []
    for (part_key, _grain), part_rows in partitions.items():
        # The group replaces one coordinate at the grain of its rows. Retain that
        # grain for axis serialization, and stamp the row with its reserved
        # per-dimension calculated-group identity so grain-sensitive evaluators
        # exclude it from detail peer sets and response builders keep it
        # separate from any same-named source member.
        synth: dict[str, Any] = _row_grain(part_rows[0])
        inherited_groups = part_rows[0].get(CALC_GROUP_ROW_KEY)
        group_map = dict(inherited_groups) if isinstance(inherited_groups, Mapping) else {}
        group_map[target_dim] = CalculatedGroupKey(calc.name)
        synth[CALC_GROUP_ROW_KEY] = group_map
        for dc in dim_cols:
            if dc == target_dim:
                synth[dc] = calc.name
            else:
                synth[dc] = part_rows[0].get(dc)

        for mc in measure_cols:
            agg = measure_agg.get(mc.lower(), "sum")
            if mc.lower() in owner_aggregate_measures:
                # Non-composable: resolved via a per-partition re-query keyed by
                # the same other-dimension tuple the planner used.
                # Do not borrow an unpartitioned result when a group belongs to
                # a different partition. Failed owner requests fault in Execute.
                synth[mc] = (requery_results or {}).get((calc.member_path or calc.name, mc, part_key))
            else:
                synth[mc] = _combine_custom_group_values(part_rows, mc, agg)
        if measure_cols and calc.aggregate_outer_expression is not None:
            outer = _compile_expression_tree(calc.aggregate_outer_expression, exact=True)
            numeric_node = calc.aggregate_numeric_expression
            if numeric_node is None:
                # All base owner values are complete before applying the
                # authored scalar expression to each measure's own value.
                context = dict(synth)
                for mc in measure_cols:
                    context[calc.aggregate_operand_name] = synth[mc]
                    synth[mc] = outer(context)
            else:
                # Bug-10839: a numeric argument names the measure the group
                # value is for. Only that measure's column takes it; every
                # other column keeps its own governed value.
                by_name = {mc.casefold(): mc for mc in measure_cols}
                referenced = list(dict.fromkeys(
                    name.casefold() for name in _measure_member_names(numeric_node.text)
                ))
                targets = [by_name[name] for name in referenced if name in by_name]
                if len(referenced) != 1 or len(targets) != 1:
                    raise ValueError(
                        f"The custom group '{calc.name}' aggregates an expression "
                        "that does not name exactly one measure shown in this "
                        "query, so there is no single column for its value. Use "
                        "one measure as the second argument of Aggregate."
                    )
                target = targets[0]
                bare_measure = _unwrap_calc_group(numeric_node)
                if bare_measure is not None and bare_measure.kind == "ref":
                    # The measure itself: its group value is the one already
                    # resolved above (the owner's value for an average, a
                    # distinct count or a balance; the total otherwise).
                    operand = synth[target]
                else:
                    if (
                        target.lower() in owner_aggregate_measures
                        or measure_agg.get(target.lower(), "sum") not in {"sum", "count"}
                    ):
                        raise ValueError(
                            f"The custom group '{calc.name}' aggregates an "
                            f"expression of '{target}', which is not a plain "
                            "total, so adding the expression up member by "
                            f"member would not be its value. Use '{target}' "
                            "itself as the second argument of Aggregate."
                        )
                    numeric = _compile_expression_tree(numeric_node, exact=True)
                    operand = _sum_custom_group_values(
                        value for row in part_rows if (value := numeric(row)) is not None
                    )
                context = dict(synth)
                context[calc.aggregate_operand_name] = operand
                synth[target] = outer(context)
        new_rows.append(synth)

    rows.extend(new_rows)
    return rows


def _combine_custom_group_values(rows: list[dict], measure: str, agg: str) -> Decimal | float | None:
    values = [value for row in rows if (value := _calc_decimal(row.get(measure))) is not None]
    if not values:
        return None
    if agg in {"min", "max"}:
        # Keep the existing unordered NaN comparisons for extrema.
        with localcontext() as context:
            context.traps[InvalidOperation] = False
            return (min if agg == "min" else max)(values)
    return _sum_custom_group_values(values)


def _sum_custom_group_values(values: Iterable[Decimal]) -> Decimal | None:
    total = None
    for value in values:
        total = _safe_op(total, value, "+")
    return total


def aggregate_group_paths(
    calc: CalcMember,
    hierarchy_level_dims: dict[str, list[str]] | None,
) -> tuple[str, list[tuple[tuple[str, Any], ...]]] | None:
    """Bug-10846: a custom group over members of a lower hierarchy level.

    Each member is written with its parents' keys, top level first
    (``[Time].[Calendar].[Month].&[2025]&[1]``). Returns the target level's
    dimension and, per member, its ``(level dimension, key)`` path, so the
    member is identified by its whole path: equal captions under different
    parents stay apart. ``None`` for a group of single-key members.
    """
    key_paths = calc.aggregate_member_keys
    if not key_paths or all(len(keys) <= 1 for keys in key_paths):
        return None
    names = [text for kind, text, _dotted in calc.member_path if kind == "name"]
    hierarchy = names[1] if len(names) >= 3 else (names[0] if names else "")
    levels = next(
        (list(level_dims) for name, level_dims in (hierarchy_level_dims or {}).items()
         if str(name).casefold() == hierarchy.casefold()),
        None,
    )
    depths = {len(keys) for keys in key_paths}
    if levels is None or len(depths) != 1 or next(iter(depths)) > len(levels):
        raise ValueError(
            f"The custom group '{calc.name}' groups members whose level in "
            f"hierarchy '{hierarchy}' cannot be resolved. Group members of one "
            "level of one hierarchy, written with their parents' keys."
        )
    dims = levels[:next(iter(depths))]
    return dims[-1], [tuple(zip(dims, keys)) for keys in key_paths]


def _aggregate_group_selector(
    calc: CalcMember,
    dim_cols: list[str],
    axis_aliases: dict[str, str] | None = None,
    hierarchy_level_dims: dict[str, list[str]] | None = None,
):
    """The group's target column and the test that a result row belongs to it.

    A member of a lower level matches only a row whose shown level columns all
    carry its path, so each parent keeps its own children (Bug-10846). Level
    columns that are not in the result were already applied in the query.
    """
    group_paths = aggregate_group_paths(calc, hierarchy_level_dims)
    if group_paths is None:
        target_dim = _resolve_aggregate_set_dimension(calc, dim_cols, axis_aliases=axis_aliases)
        typed = [mask[-1] for mask in calc.aggregate_member_key_masks] or [False] * len(calc.aggregate_members)

        def _matches_member(value: Any, member: Any, is_typed: bool) -> bool:
            if is_typed:
                return member_key_identity(value) == member_key_identity(member)
            return _normalize_member_value(value) == _normalize_member_value(member)

        return target_dim, (
            lambda row: row_calc_group_key(row, target_dim) is None and any(
                _matches_member(row.get(target_dim), member, is_typed)
                for member, is_typed in zip(calc.aggregate_members, typed)
            )
        ), None
    source_target, paths = group_paths

    def _column(dimension: str) -> str | None:
        if dimension in dim_cols:
            return dimension
        return next(
            (alias for alias, source in (axis_aliases or {}).items()
             if source == dimension and alias in dim_cols),
            None,
        )

    target_dim = _column(source_target)
    if target_dim is None:
        raise ValueError(
            f"The custom group '{calc.name}' is not on the rows or columns of this "
            f"query (its level '{source_target}' is not shown)."
        )
    typed_paths = calc.aggregate_member_key_masks or [(False,) * len(path) for path in paths]
    shown_paths = [
        [(column, key, typed) for (dimension, key), typed in zip(path, mask, strict=True)
         for column in [_column(dimension)] if column is not None]
        for path, mask in zip(paths, typed_paths, strict=True)
    ]

    def _in_group(row: dict) -> bool:
        return any(
            all(
                row_calc_group_key(row, column) is None and (
                    (member_key_identity(row.get(column)) == member_key_identity(key))
                    if is_typed else
                    (_normalize_member_value(row.get(column)) == _normalize_member_value(key))
                )
                for column, key, is_typed in path
            )
            for path in shown_paths
        )

    return target_dim, _in_group, paths


def _resolve_aggregate_set_dimension(
    calc: CalcMember,
    dim_cols: list[str],
    axis_aliases: dict[str, str] | None = None,
) -> str:
    """Resolve a custom group's declared dimension in returned model columns.

    ``dim_cols`` comes from the model metadata classifier. Member values are
    never used as a substitute for that declaration: the same value may appear
    in several dimensions.
    """
    declared_name = (calc.dim_name or "").strip()
    declared_key = declared_name.casefold()
    matches = [
        str(column) for column in dim_cols
        if declared_name and (
            str(column).strip().casefold() == declared_key
            or str((axis_aliases or {}).get(str(column), "")).strip().casefold()
            == declared_key
        )
    ]
    if len(matches) == 1:
        return matches[0]
    if not declared_name:
        reason = "has no declared target dimension"
    elif not matches:
        reason = f"declares unresolved target dimension {declared_name!r}"
    else:
        reason = f"has ambiguous target dimension {declared_name!r}"
    raise ValueError(
        f"Aggregate member set {calc.aggregate_members!r} {reason}; "
        "refusing to infer the target from returned values."
    )


@dataclass
class ReQuerySpec:
    """Specification for a re-query to resolve non-composable aggregations."""
    calc_name: str | tuple
    measure_name: str
    agg: str
    dim_col: str
    members: list[Any]
    model_slug: str
    extra_where: list[str] = field(default_factory=list)
    # F-002-09: when other dimensions are on the pivot, a custom group is
    # aggregated per other-dimension partition; the re-query for a non-composable
    # aggregation (avg/count_distinct) must be scoped to that partition. The key
    # is the tuple of other-dimension VALUES (matching _eval_aggregate_set's
    # partition key, in `partition_dims` order); the filters pin them in SQL.
    partition_key: tuple = field(default_factory=tuple)
    partition_dims: list[str] = field(default_factory=list)
    partition_values: list[Any] = field(default_factory=list)
    partition_raw_values: list[Any] = field(default_factory=list)
    # Bug-10727: NULL/empty and literal "(blank)" rows share one displayed
    # partition, but the governed query must preserve which source values formed
    # it. The existing denominator builder turns these kinds into safe pins.
    blank_sources: dict[str, frozenset[str]] = field(default_factory=dict)
    # Synthetic partitions retain their declared population, rather than
    # pinning the custom group's caption as a physical source value.
    partition_member_sets: dict[str, list[Any]] = field(default_factory=dict)
    # Bug-10846: the group's members are lower-level members, each identified
    # by its whole path of ``(level dimension, key)``. The re-query restricts
    # itself to these paths as alternatives; no caption list is added. The
    # axis filter writes the same condition only when the group is selected
    # without its full level, so the re-query cannot rely on it.
    member_paths_in_scope: bool = False
    member_paths: list[list[tuple[str, Any]]] = field(default_factory=list)
    # Declared data types of the result columns, so a pinned key of a numeric
    # field is written as a number, as in the main query (Bug-5558).
    dim_types: dict[str, str] = field(default_factory=dict)
    mathematical_members: list[CalcMember] = field(default_factory=list)
    mathematical_inputs: list[str] = field(default_factory=list)


def plan_aggregate_requeried(
    calc_members: list[CalcMember],
    measures_meta: list[dict[str, Any]] | None,
    model_slug: str,
    dim_cols: list[str],
    rows: list[dict[str, Any]],
    queried_measures: set[str] | None = None,
    axis_aliases: dict[str, str] | None = None,
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    mathematical_members: list[CalcMember] | None = None,
    mathematical_inputs: list[str] | None = None,
    rollups: list | None = None,
    subtotal_rows: list[dict[str, Any]] | None = None,
) -> list[ReQuerySpec]:
    """Identify aggregate_set calc members that need re-queries for non-composable aggregations.

    ``subtotal_rows`` are the rows above the detail grain; ``rollups`` tells
    which fields each of them covers whole.
    """
    if not measures_meta and not mathematical_members:
        return []

    from src.dax.subtotal_engine import select_detail_rows

    rows = select_detail_rows(rows)
    rows = [
        {**{dimension: row.get(dimension) for dimension in dim_cols}, **_row_grain(row)}
        for row in [*rows, *(subtotal_rows or [])]
    ]
    # Plan in evaluator order and use its existing dimension-group owner to
    # enumerate synthetic coordinates. No measure values enter this planning
    # pass; native owner re-queries calculate the whole group population.
    membership_by_row: dict[int, dict[str, list[Any]]] = {}
    blanks_by_row: dict[int, dict[str, set[str]]] = {}

    measure_agg: dict[str, str] = {}
    owner_aggregate_measures: set[str] = set()
    measure_names: set[str] = set()
    for m in measures_meta or []:
        mname = m.get("name", "")
        if mname:
            agg, owner_required = _custom_group_agg_info(m)
            measure_agg[mname.lower()] = agg
            if owner_required:
                owner_aggregate_measures.add(mname.lower())
            measure_names.add(mname)

    mathematical_names = [member.name for member in mathematical_members or []]
    for name in mathematical_names:
        measure_names.add(name)
        measure_agg[name.casefold()] = "expression"
        owner_aggregate_measures.add(name.casefold())
    specs: list[ReQuerySpec] = []
    for calc in _check_circular_references(calc_members):
        if calc.calc_type != "aggregate_set" or not calc.aggregate_members:
            continue

        target_dim, in_group, group_paths = _aggregate_group_selector(
            calc, dim_cols, axis_aliases, hierarchy_level_dims,
        )

        target_measures = measure_names
        if queried_measures is not None:
            target_measures = measure_names & queried_measures

        # F-002-09: one re-query per other-dimension partition so a
        # non-composable group value is scoped to its partition, not computed
        # once across all of them. Partition over the rows that actually match
        # the group's members (same key as _eval_aggregate_set).
        # A total of the other fields is its own partition, pinned by the
        # fields of its grain only; the evaluator uses the same keys.
        other_dims = [dc for dc in dim_cols if dc != target_dim]
        matching = _group_source_rows(rows, target_dim, in_group, rollups)
        seen_partitions: dict[tuple, list[str]] = {}
        seen_raw_partitions: dict[tuple, list[Any]] = {}
        partition_pins: dict[tuple, list[str]] = {}
        partition_blanks: dict[tuple, dict[str, set[str]]] = {}
        partition_member_sets: dict[tuple, dict[str, list[Any]]] = {}
        for r in matching:
            key, pinned = _group_partition(r, other_dims, rollups)
            partition_pins[key] = pinned
            inherited = {dimension: values for dimension, values in membership_by_row.get(id(r), {}).items()
                         if dimension in pinned}
            if key in partition_member_sets and partition_member_sets[key] != inherited:
                raise ValueError("Custom-group partition has ambiguous declared membership")
            partition_member_sets[key] = inherited
            if key not in seen_partitions:
                # SQL pins retain the existing display-safe form; the separate
                # typed key above distinguishes partitions for evaluator lookup.
                seen_partitions[key] = [_normalize_member_value(r.get(d)) for d in pinned]
                seen_raw_partitions[key] = [r.get(d) for d in pinned]
            sources = partition_blanks.setdefault(key, {})
            for dimension in pinned:
                if dimension in inherited:
                    continue
                value = r.get(dimension)
                if value is None:
                    sources.setdefault(dimension, set()).add("null_only")
                elif value == "":
                    sources.setdefault(dimension, set()).add("empty_only")
                elif str(value) == BLANK_MEMBER:
                    sources.setdefault(dimension, set()).add("literal")
            for dimension, sources in blanks_by_row.get(id(r), {}).items():
                if dimension in pinned:
                    partition_blanks[key].setdefault(dimension, set()).update(sources)
        for mname in target_measures:
            if mname in mathematical_names and mname != mathematical_names[0]:
                continue
            agg = measure_agg.get(mname.lower(), "sum")
            if mname.lower() in owner_aggregate_measures:
                for part_key, part_values in seen_partitions.items():
                    specs.append(ReQuerySpec(
                        calc_name=calc.member_path or calc.name,
                        measure_name=mname,
                        agg=agg,
                        dim_col=target_dim,
                        members=list(calc.aggregate_members),
                        model_slug=model_slug,

                        partition_key=part_key,
                        partition_dims=list(partition_pins[part_key]),
                        partition_values=part_values,
                        partition_raw_values=list(seen_raw_partitions[part_key]),
                        blank_sources={
                            d: frozenset(v)
                            for d, v in partition_blanks.get(part_key, {}).items()
                        },
                        partition_member_sets={d: list(values) for d, values in partition_member_sets[part_key].items()},
                        # Bug-10846: each member's whole path; with the
                        # parent pinned below, a parent holds only its own
                        # members.
                        member_paths_in_scope=group_paths is not None,
                        member_paths=(
                            [list(path) for path in group_paths]
                            if group_paths is not None else []
                        ),
                        mathematical_members=list(mathematical_members or []) if mname in mathematical_names else [],
                        mathematical_inputs=list(mathematical_inputs or []) if mname in mathematical_names else [],
                    ))

        original_count = len(rows)
        _eval_aggregate_set(
            calc, rows, [], dim_cols, axis_aliases=axis_aliases,
            hierarchy_level_dims=hierarchy_level_dims, rollups=rollups,
        )
        for row in rows[original_count:]:
            part_key, _pinned = _group_partition(row, other_dims, rollups)
            membership_by_row[id(row)] = {
                **partition_member_sets[part_key], target_dim: list(calc.aggregate_members),
            }
            blanks_by_row[id(row)] = partition_blanks[part_key]

    return specs


def build_requery_sql(spec: ReQuerySpec) -> str:
    """Build a canonical PostgreSQL custom-group requery for the governed router."""
    # Every spec represents a non-composable custom-group total. The governed
    # model owner applies the measure's authored aggregate at the requested
    # group grain; the gateway must not replace that with AVG or another local
    # approximation.
    extra_where = list(spec.extra_where)
    if spec.member_paths:
        from src.dax.mdx_literals import _correlated_filter_sql

        own_members = _correlated_filter_sql(
            {"any": [[[dim, encode_member_key_token(key)] for dim, key in path] for path in spec.member_paths]},
            lambda name: quote_identifier("postgresql", name),
            dict(spec.dim_types),
        )
        if own_members not in extra_where:
            extra_where.append(own_members)
    sql = build_denominator_requery_sql(DenomReQuerySpec(
        calc_name=spec.calc_name,
        measure_name=spec.measure_name,
        agg=spec.agg,
        model_slug=spec.model_slug,
        partition_key=spec.partition_key,
        partition_dims=list(spec.partition_dims),
        partition_values=list(spec.partition_values),
        partition_raw_values=list(spec.partition_raw_values),

        extra_where=extra_where,
        blank_sources=dict(spec.blank_sources),
        partition_member_sets=dict(spec.partition_member_sets),
        owner_aggregate=True,
        member_dim=None if spec.member_paths_in_scope else spec.dim_col,
        member_values=[] if spec.member_paths_in_scope else list(spec.members),
        dim_types=dict(spec.dim_types),
    ))
    if spec.mathematical_members:
        import sqlglot
        from sqlglot import exp
        from src.dax.mdx_mathematical_sql import append_mathematical_projections

        statement = sqlglot.parse_one(sql, read="postgres")
        statement.set("expressions", [exp.column(name, quoted=True) for name in spec.mathematical_inputs]
                      or [exp.alias_(exp.Literal.number(1), "mdx_context", quoted=True)])
        sql = append_mathematical_projections(statement.sql(dialect="postgres"), spec.mathematical_members,
                                             hidden_columns=() if spec.mathematical_inputs else ("mdx_context",))
    return sql


def requery_batches(specs: list[ReQuerySpec]) -> list[list[ReQuerySpec]]:
    """The re-queries that one grouped statement can answer, together.

    One group's value is asked for every member of the other fields. The
    specs of one measure at one grain differ in those members only.
    """
    batches: dict[Any, list[ReQuerySpec]] = {}
    for index, spec in enumerate(specs):
        distinct = len(set(spec.partition_dims)) == len(spec.partition_dims)
        key = (
            (spec.calc_name, spec.measure_name, tuple(spec.partition_dims), repr(spec.partition_member_sets))
            if distinct and not spec.mathematical_members else index
        )
        batches.setdefault(key, []).append(spec)
    return list(batches.values())


def build_grouped_requery_sql(spec: ReQuerySpec) -> tuple[str, list[str]]:
    """*spec*'s statement for all members of its other fields, and those fields."""
    import sqlglot
    from sqlglot import exp

    fields = [dim for dim in spec.partition_dims if dim not in spec.partition_member_sets]
    statement = sqlglot.parse_one(build_requery_sql(replace(
        spec, partition_dims=[], partition_values=[], partition_raw_values=[], blank_sources={},
    )), read="postgres")
    columns = [exp.column(field_name, quoted=True) for field_name in fields]
    statement.set("expressions", [*columns, *statement.expressions])
    statement.set("group", exp.Group(expressions=[column.copy() for column in columns]))
    return statement.sql(dialect="postgres"), fields


def grouped_requery_rows(
    specs: list[ReQuerySpec], fields: list[str], rows: list[dict[str, Any]],
) -> list[dict[str, Any] | None]:
    """For each spec, the one row of the grouped re-query with its members, else None."""
    by_members: dict[tuple, list[dict[str, Any]]] = {}
    for row in rows:
        by_members.setdefault(
            tuple(_aggregate_partition_token(row[name]) for name in fields), [],
        ).append(row)
    found = []
    for spec in specs:
        members = dict(zip(spec.partition_dims, spec.partition_raw_values))
        matches = by_members.get(tuple(_aggregate_partition_token(members[name]) for name in fields), [])
        found.append(matches[0] if len(matches) == 1 else None)
    return found


@dataclass
class DenomReQuerySpec:
    """Re-query for a Show-Values-As ratio denominator over a non-additive
    measure (F-002-04).

    A % of Grand Total / % of Parent denominator for an avg / count_distinct
    measure must be the measure re-aggregated at the wider grain, never the sum
    of the already-aggregated leaf cells. Each spec re-queries exactly one
    denominator; the result is injected back keyed by
    ``(calc_name, partition_key)`` where ``partition_key`` is ``"__grand__"``
    for a grand total or the parent-dimension value tuple for a parent total.
    """
    calc_name: str
    measure_name: str
    agg: str
    model_slug: str
    partition_key: Any  # "__grand__" or tuple(parent dim values)
    partition_dims: list[str] = field(default_factory=list)
    partition_values: list[Any] = field(default_factory=list)
    partition_raw_values: list[Any] = field(default_factory=list)
    extra_where: list[str] = field(default_factory=list)
    # Bug-7845: for a dim whose partition value is BLANK_MEMBER, which raw
    # source values the evaluator merged into that member. Absent -> NULL/empty
    # only (the historic contract). A source value literally equal to
    # "(blank)" is a DIFFERENT source value and must be pinned as such.
    blank_sources: dict[str, frozenset[str]] = field(default_factory=dict)
    # Custom-group owner requests carry an additional member-set predicate.
    owner_aggregate: bool = False
    member_dim: str | None = None
    member_values: list[Any] = field(default_factory=list)
    partition_member_sets: dict[str, list[Any]] = field(default_factory=dict)
    # Declared data types of the result columns (Bug-5558 typed literals).
    dim_types: dict[str, str] = field(default_factory=dict)
    # Literal, parent and All references replace these report coordinates.
    # Subcube and governed security restrictions still apply to the owner read.
    reference_dims: set[str] = field(default_factory=set)
    # The reference is the All member: the whole field, in the slicer and
    # subselect of the statement. What an axis lists or keeps does not narrow it.
    all_member: bool = False


def _note_blank_sources(
    acc: dict[str, set[str]], r: dict[str, Any], dims: list[str],
) -> None:
    """Record exact source kinds behind a partition's blank display value."""
    for dc in dims:
        v = r.get(dc)
        if v is None:
            acc.setdefault(dc, set()).add("null_only")
        elif v == "":
            acc.setdefault(dc, set()).add("empty_only")
        elif str(v) == BLANK_MEMBER:
            acc.setdefault(dc, set()).add("literal")


def _share_of_all_dims(
    calc: CalcMember, dim_cols: list[str],
    hierarchy_level_dims: dict[str, list[str]] | None,
    axis_aliases: dict[str, str] | None,
) -> set[str]:
    """The source fields a share of the All member totals over.

    A field on an axis that the denominator does not name keeps its member.
    ``AllMembers`` names no field, so it covers every field of the axes.
    """
    named = {name.casefold() for name in calc.grand_total_all_dims}
    shown = {column: (axis_aliases or {}).get(column, column) for column in dim_cols}
    dims = {source for column, source in shown.items()
            if not named or {column.casefold(), source.casefold()} & named}
    for hierarchy, levels in (hierarchy_level_dims or {}).items():
        if hierarchy.casefold() in named:
            dims.update(levels)
    return dims


def plan_denominator_requeried(
    calc_members: list[CalcMember],
    measures_meta: list[dict[str, Any]] | None,
    model_slug: str,
    dim_cols: list[str],
    rows: list[dict[str, Any]],
    row_axis_dims: list[str] | None = None,
    col_axis_dims: list[str] | None = None,
    hierarchy_level_dims: dict[str, list[str]] | None = None,
    axis_aliases: dict[str, str] | None = None,
    force_reaggregation: bool = False,
    reference_filters: dict[str, dict[str, list[str]]] | None = None,
    rollups: list | None = None,
    subtotal_rows: list[dict[str, Any]] | None = None,
) -> list[DenomReQuerySpec]:
    """Plan the total that each % of Grand Total / Parent / Row Total / Column
    Total divides by. A total of the All member or of a parent is always asked
    for: the shown rows may be a part of it. A row or column total of an additive
    measure is added up from them, unless ``force_reaggregation`` says that
    protocol blocks split the peer set.

    Index is intentionally excluded: its reference is the AVERAGE of the members
    actually displayed (``Avg({members}, measure)``), which is correctly the
    mean of the shown cells — re-aggregating from fact grain would compute a
    different quantity. Grand-total, parent-total and axis-total denominators, by
    contrast, ARE the measure's own total at a coarser grain and must be
    re-aggregated for a non-additive measure.

    ``row_axis_dims`` / ``col_axis_dims`` (Bug-8206) drive the axis-total
    partition: a % of Row Total pins the row-axis dims, a % of Column Total pins
    the column-axis dims (one re-query per distinct pinned tuple).

    ``subtotal_rows`` are the rows above the detail grain; only a share of the
    parent reads them, for the total of each upper-level row's own parent.
    """
    # Bug-8379 (root cause; the leg Bug-8323 left unfixed): ``rows`` is the
    # MERGED result set when the pivot also carries a subtotal hierarchy. A
    # subtotal / grand-total row has ``None`` in its finer dimension columns, so
    # partitioning over it emits partition keys of ``BLANK_MEMBER`` that
    # ``build_denominator_requery_sql`` pins as ``(dim IS NULL OR dim = '')``.
    # Those specs are never consumed — ``evaluate_calc_members`` reads a subtotal
    # row through ``subtotal_parent_groups``, planned below for a share of the
    # parent, and never through these keys — yet each one is a REQUIRED re-query (F-002-03): it burns a
    # source round-trip, and if it trips the byte ceiling / rate limit or errors,
    # ``_rq_failures`` faults the WHOLE pivot that would otherwise have rendered
    # correctly. Scope the partitioning to detail rows only, so the planner's
    # keys are exactly the keys the evaluator derives (lock-step, the same
    # contract ``plan_aggregate_requeried`` holds). No-op on a flat pivot.
    from src.dax.subtotal_engine import (
        SEMI_ADDITIVE_AGG,
        gateway_measure_agg,
        select_detail_rows,
    )

    rows = select_detail_rows(rows)

    calc_members = [calc for calc in calc_members if _is_workbook_measure(calc)]
    metadata_by_name: dict[str, dict[str, Any]] = {}
    for m in measures_meta or []:
        mname = m.get("name")
        if mname:
            key = mname.casefold()
            existing = metadata_by_name.setdefault(key, m)
            if existing["name"] != mname:
                raise ValueError(f"Ambiguous measure name '{mname}' in model metadata.")
    agg_by_measure = {
        name: gateway_measure_agg(metadata).lower()
        for name, metadata in metadata_by_name.items()
    }
    nonadditive_measures = _nonadditive_measure_names(measures_meta, calc_members)
    explicit_aggs = {"avg", "count_distinct", "min", "max"}
    supported_aggs = explicit_aggs | {"sum", "count", SEMI_ADDITIVE_AGG.lower(), *QUANTILE_STAT_TYPES}

    specs: list[DenomReQuerySpec] = []
    for calc in calc_members:
        pins = (reference_filters or {}).get(calc.name)
        share_of_all = calc.calc_type == "pct_grand_total"
        if share_of_all:
            pins = {}
        if pins is not None:
            if not measures_meta:
                continue
            # A member replaces its hierarchy coordinate, including descendants
            # of the referenced level. Keeping the current City beside a new
            # Country would query DE/London instead of the DE total.
            reference_dims = set(pins)
            if share_of_all:
                reference_dims.update(_share_of_all_dims(calc, dim_cols, hierarchy_level_dims, axis_aliases))
            elif not pins:
                reference_dim = resolve_hierarchy_result_dim(
                    calc.ref_member_parts[:2], dim_cols, hierarchy_level_dims, axis_aliases,
                )
                if reference_dim:
                    reference_dims.add((axis_aliases or {}).get(reference_dim, reference_dim))
            reference_hierarchy = calc.ref_member_parts[1].casefold() if len(calc.ref_member_parts) > 1 else ""
            for hierarchy, levels in (hierarchy_level_dims or {}).items():
                if hierarchy.casefold() == reference_hierarchy:
                    if not pins:
                        reference_dims.update(levels)
                    for index, dimension in enumerate(levels):
                        if dimension in pins:
                            reference_dims.update(levels[index:])
                            break
            partition_dims = [dimension for dimension in dim_cols
                              if (axis_aliases or {}).get(dimension, dimension) not in reference_dims]
            partitions = {}
            for row in rows:
                identity = _difference_partition_key(row, partition_dims)
                values, blank_sources = partitions.setdefault(
                    identity, ([row.get(dimension) for dimension in partition_dims], {}),
                )
                _note_blank_sources(blank_sources, row, partition_dims)
            for identity, (values, blank_sources) in partitions.items():
                canonical_base = (
                    metadata_by_name.get((calc.base_measure or "").casefold(), {}).get("name")
                    or calc.base_measure
                )
                specs.append(DenomReQuerySpec(
                    calc_name=calc.name, measure_name=canonical_base,
                    agg=agg_by_measure.get(canonical_base.casefold(), "sum"), model_slug=model_slug,
                    partition_key=(
                        "__grand__" if share_of_all and not partition_dims
                        else ("__reference__", tuple(zip(partition_dims, identity)))
                    ),
                    partition_dims=list(partition_dims),
                    partition_values=[_normalize_member_value(value) for value in values],
                    partition_raw_values=list(values),
                    partition_member_sets=pins, owner_aggregate=True,
                    blank_sources={dimension: frozenset(kinds) for dimension, kinds in blank_sources.items()},
                    reference_dims=reference_dims, all_member=not pins,
                ))
            continue
        if calc.calc_type not in (
            "pct_parent", "pct_row_total", "pct_col_total", "pct_axis_total",
        ):
            continue
        base_key = (calc.base_measure or "").casefold()
        base = metadata_by_name.get(base_key, {}).get("name") or calc.base_measure
        if base_key in nonadditive_measures and base_key not in metadata_by_name:
            _, dependencies = calculation_operand_dependencies(base, calc_members)
            if any(dep.calc_type not in {"arithmetic", "governed_math", "custom"} for dep in dependencies):
                # A scalar denominator cannot reconstruct an axis or peer
                # set for a contextual workbook expression.
                continue
        elif not measures_meta:
            continue
        agg = agg_by_measure.get(base_key, "sum")
        explicit_total = calc.calc_type == "pct_parent"
        if base_key not in nonadditive_measures and not force_reaggregation and not explicit_total:
            continue
        if agg not in supported_aggs:
            continue

        # Bug-8206: % of Row / Column Total — one re-query per pinned (fixed-axis)
        # tuple. The pinned dims are resolved the same way the evaluator does.
        if calc.calc_type in ("pct_row_total", "pct_col_total", "pct_axis_total"):
            pinned = _resolve_axis_total_pinned_dims(
                calc, dim_cols, row_axis_dims, col_axis_dims,
            )
            if pinned is None:
                # Unknown split -> evaluator fails closed; no re-query to plan.
                continue
            if not pinned:
                specs.append(DenomReQuerySpec(
                    calc_name=calc.name,
                    measure_name=base,
                    agg=agg,
                    model_slug=model_slug,
                    partition_key=("__all__",),

                ))
                continue
            seen_axis: dict[tuple, list[str]] = {}
            raw_axis: dict[tuple, list[Any]] = {}
            axis_blanks: dict[tuple, dict[str, set[str]]] = {}
            for r in rows:
                key = tuple(_aggregate_partition_token(r.get(dc)) for dc in pinned)
                if key not in seen_axis:
                    seen_axis[key] = [_normalize_member_value(r.get(dc)) for dc in pinned]
                    raw_axis[key] = [r.get(dc) for dc in pinned]
                _note_blank_sources(axis_blanks.setdefault(key, {}), r, pinned)
            for part_key, part_values in seen_axis.items():
                specs.append(DenomReQuerySpec(
                    calc_name=calc.name,
                    measure_name=base,
                    agg=agg,
                    model_slug=model_slug,
                    partition_key=part_key,
                    partition_dims=list(pinned),
                    partition_values=part_values,
                    partition_raw_values=raw_axis[part_key],

                    blank_sources={
                        d: frozenset(v) for d, v in axis_blanks[part_key].items()
                    },
                ))
            continue

        if parent_hierarchy_is_at_all(calc, dim_cols, hierarchy_level_dims, axis_aliases):
            continue

        # pct_parent with no dim columns degenerates to a grand total, but the
        # evaluator's no-dim branch reads it under ("__all__",) — R1 finding 3:
        # emit that exact key so the result is not discarded.
        if not dim_cols:
            specs.append(DenomReQuerySpec(
                calc_name=calc.name,
                measure_name=base,
                agg=agg,
                model_slug=model_slug,
                partition_key=("__all__",),

            ))
            continue

        # pct_parent: one re-query per distinct parent tuple (partition = all
        # dims except the resolved child/deepest dim — mirrors _eval_pct_parent).
        child_dim = _resolve_child_dim(
            calc.ref_member_parts, dim_cols, hierarchy_level_dims, axis_aliases,
        )
        child_idx = (
            dim_cols.index(child_dim) if child_dim in dim_cols else len(dim_cols) - 1
        )
        # A subtotal row needs the parent total of its own level (Bug-19601);
        # its key also names the level and the fields that stay fixed.
        groupings = [(None, [dc for i, dc in enumerate(dim_cols) if i != child_idx], rows)] + [
            (parent, list(parent.parent_dims), group) for parent, group in subtotal_parent_groups(
                calc, subtotal_rows or [], dim_cols, rollups, hierarchy_level_dims, axis_aliases,
            )
        ]
        for parent, parent_dims, grouped_rows in groupings:
            # Bug-12454: display values are not partition identity. Reuse Aggregate's
            # typed token in both planners and evaluators, retaining raw SQL pins.
            seen: dict[tuple, list[str]] = {} if parent_dims else {("__all__",): []}
            raw_parents: dict[tuple, list[Any]] = {} if parent_dims else {("__all__",): []}
            parent_blanks: dict[tuple, dict[str, set[str]]] = {} if parent_dims else {("__all__",): {}}
            for r in grouped_rows if parent_dims else ():
                key = tuple(_aggregate_partition_token(r.get(dc)) for dc in parent_dims)
                if key not in seen:
                    seen[key] = [_normalize_member_value(r.get(dc)) for dc in parent_dims]
                    raw_parents[key] = [r.get(dc) for dc in parent_dims]
                _note_blank_sources(parent_blanks.setdefault(key, {}), r, parent_dims)
            for part_key, part_values in seen.items():
                specs.append(DenomReQuerySpec(
                    calc_name=calc.name,
                    measure_name=base,
                    agg=agg,
                    model_slug=model_slug,
                    partition_key=(*parent.key_prefix, part_key) if parent else part_key,
                    partition_dims=list(parent_dims),
                    partition_values=part_values,
                    partition_raw_values=raw_parents[part_key],
                    blank_sources={
                        d: frozenset(v) for d, v in parent_blanks[part_key].items()
                    },
                ))

    by_name = {calc.name: calc for calc in calc_members}
    for spec in specs:
        calc = by_name[spec.calc_name]
        metadata = metadata_by_name.get(spec.measure_name.lower(), {})
        if (
            force_reaggregation
            or spec.agg not in explicit_aggs
            or is_derived(metadata)
            or is_time_variant(metadata)
        ):
            spec.owner_aggregate = True
        # An explicit parent/All coordinate replaces its hierarchy's display
        # selection, exactly as a literal member reference does. A selected
        # child is not the population of its parent total.
        replaced = set()
        if calc.calc_type == "pct_parent" and dim_cols:
            if spec.partition_key[0] == "__subtotal__":
                child = spec.partition_key[1]
            else:
                child = _resolve_child_dim(calc.ref_member_parts, dim_cols, hierarchy_level_dims, axis_aliases)
                child = child if child in dim_cols else dim_cols[-1]
            source = (axis_aliases or {}).get(child, child)
            replaced.add(source)
            for levels in (hierarchy_level_dims or {}).values():
                if source in levels:
                    replaced.update(levels[levels.index(source):])
        spec.reference_dims.update(replaced)
    return specs


def build_denominator_requery_sql(
    spec: DenomReQuerySpec, *, measure_names: list[str] | None = None,
) -> str:
    """Build a canonical PostgreSQL denominator requery; source rendering belongs to the router."""
    from src.dax.subtotal_engine import SEMI_ADDITIVE_AGG

    def _q(name: str) -> str:
        return quote_identifier("postgresql", name)

    def _lit(value: str) -> str:
        return quote_literal("postgresql", value)

    def _member_set_predicate(dim: str, values: list[Any]) -> str:
        from src.dax.mdx_literals import _where_literal

        qdim = _q(dim)
        col_type = spec.dim_types.get(dim)
        literals = [_where_literal(value, col_type) for value in values if value is not None]
        clauses: list[str] = []
        if literals:
            if len(literals) == 1:
                clauses.append(f"{qdim} = {literals[0]}")
            else:
                clauses.append(f"{qdim} IN ({', '.join(literals)})")
        if any(value is None for value in values):
            clauses.append(f"{qdim} IS NULL")
        if not clauses:
            return "1 = 0"
        return clauses[0] if len(clauses) == 1 else "(" + " OR ".join(clauses) + ")"

    is_semi_additive = spec.agg == SEMI_ADDITIVE_AGG.lower()
    is_owner_aggregate = is_semi_additive or spec.owner_aggregate
    if is_owner_aggregate:
        agg_expr = ", ".join(_q(name) for name in (measure_names if measure_names is not None else [spec.measure_name]))
        if not agg_expr:
            # A constant workbook operand still has one cell at this coordinate.
            agg_expr = "1"
    elif spec.agg == "count_distinct":
        agg_expr = f"COUNT(DISTINCT {_q(spec.measure_name)})"
    elif spec.agg == "min":
        agg_expr = f"MIN({_q(spec.measure_name)})"
    elif spec.agg == "max":
        agg_expr = f"MAX({_q(spec.measure_name)})"
    else:
        agg_expr = f"AVG({_q(spec.measure_name)})"

    where_parts: list[str] = []
    member_sets = dict(spec.partition_member_sets)
    if spec.member_dim and spec.member_values:
        member_sets[spec.member_dim] = spec.member_values
    for dim, values in member_sets.items():
        where_parts.append(_member_set_predicate(dim, values))
    for index, (dim, val) in enumerate(zip(spec.partition_dims, spec.partition_values)):
        if dim in member_sets:
            continue
        raw_value = (
            spec.partition_raw_values[index]
            if index < len(spec.partition_raw_values) else val
        )
        # A blank display value can stand for NULL, empty text or literal
        # "(blank)". The typed partition and its exact source kinds determine
        # the predicate; presentation alone never determines the source key.
        if val == BLANK_MEMBER:
            from src.dax.mdx_literals import _where_literal

            col_type = spec.dim_types.get(dim)
            empty_literal = _where_literal("", col_type) if col_type else _lit("")
            blank_literal = _where_literal(BLANK_MEMBER, col_type) if col_type else _lit(BLANK_MEMBER)
            sources = spec.blank_sources.get(dim) or frozenset({"null"})
            conds: list[str] = []
            if "null_only" in sources:
                conds.append(f"{_q(dim)} IS NULL")
            elif "null" in sources:
                conds.append(f"{_q(dim)} IS NULL OR {_q(dim)} = {empty_literal}")
            if "empty_only" in sources:
                conds.append(f"{_q(dim)} = {empty_literal}")
            if "literal" in sources:
                conds.append(f"{_q(dim)} = {blank_literal}")
            where_parts.append(f"({' OR '.join(conds)})")
        elif spec.dim_types.get(dim) or not isinstance(raw_value, str):
            # Preserve connector-native scalar identity through the re-query;
            # display-normalized values remain separate for blank grouping.
            from src.dax.mdx_literals import _where_literal

            where_parts.append(
                f"{_q(dim)} = {_where_literal(raw_value, spec.dim_types.get(dim))}"
            )
        else:
            where_parts.append(f"{_q(dim)} = {_lit(raw_value)}")
    if spec.extra_where:
        where_parts.extend(spec.extra_where)

    if is_owner_aggregate:
        sql = f"SELECT {agg_expr} FROM {_q(spec.model_slug)}"
    else:
        sql = f"SELECT {agg_expr} AS {_q(spec.measure_name)} FROM {_q(spec.model_slug)}"
    if where_parts:
        sql += f" WHERE {' AND '.join(where_parts)}"
    if is_owner_aggregate:
        # Match the subtotal owner's grand-total grain: a bare
        # semi-additive measure with an empty grouping must still produce one
        # owner-aggregated row, not one raw row per source record.
        sql += " GROUP BY ()"
    return sql


def _eval_arithmetic(calc: CalcMember, rows: list[dict]) -> None:
    """Evaluate an arithmetic WITH MEMBER expression.

    Supports: measure references, numeric literals, +, -, *, /,
    IIF(condition, true_val, false_val), and parenthesised sub-expressions.
    """
    expr = calc.expression.strip()
    try:
        compiled = _compile_expression(expr)
    except ValueError:
        if calc.calc_type == "arithmetic":
            # Bug-10844: a formula over measures that cannot be evaluated is an
            # error for the user, not a blank column.
            raise
        # Bug-12844: only Excel's own probe, ``AddCalculatedMembers(<set>).Count``,
        # carries no model value and is answered blank; any other formula
        # (UCase(...), .Properties("KEY"), .UniqueName, ...) is refused.
        if not _PROBE_CALC_EXPRESSION.match(expr):
            raise ValueError(
                f"Unsupported MDX calculated expression: {expr[:120]!r} in "
                f"{calc.name!r} cannot be evaluated."
            )
        logger.debug("Calc-member %r is not a value formula; left blank.", calc.name)
        compiled = lambda _row: None  # noqa: E731
    for r in rows:
        try:
            r[calc.name] = compiled(r)
        except Exception as exc:
            # Bug-6949: log on failure rather than silently blanking.
            logger.debug(
                "Calc-member %r evaluation error: %s", calc.name, exc,
            )
            r[calc.name] = None


def _compile_expression(expr: str):
    """Compile an MDX calc expression into a callable that takes a row dict."""
    return _compile_expression_tree(parse_mdx_calc_expression(expr))


def _compile_atom(token: str):
    """Compatibility entry point for the legacy single-atom compiler."""
    node = parse_mdx_calc_expression(token)
    if node is None:
        return lambda _row: None
    if node.kind not in {"ref", "number", "unary", "group"} and not (
        node.kind == "call" and node.name.casefold() == "iif"
    ):
        return _unsupported_calc_node(node)
    return _compile_expression_tree(node)


def _row_measure(row: dict[str, Any], name: str) -> Any:
    """The row's value for a measure named in any letter case.

    MDX names ignore case, while the rows carry each measure under its model
    spelling. A name that matches two row keys is refused, not guessed.
    """
    if name in row:
        return row[name]
    folded = name.casefold()
    matches = [key for key in row if isinstance(key, str) and key.casefold() == folded]
    if len(matches) > 1:
        raise ValueError(
            f"The measure name '{name}' matches more than one returned column "
            f"({', '.join(sorted(matches))})."
        )
    return row[matches[0]] if matches else None


def _compile_expression_tree(node, *, exact: bool = False):
    """Compile parser-owned calculated-body nodes using existing value rules."""
    if node is None:
        return lambda _row: None
    if node.kind == "binary":
        if node.name in {"+", "-", "*", "/"} and len(node.items) == 2:
            if any(item.kind == "string" for item in node.items):
                # Arithmetic on a text is not a value: refused, not blank.
                return _unsupported_calc_node(node)
            left = _compile_expression_tree(node.items[0], exact=exact)
            right = _compile_expression_tree(node.items[1], exact=exact)
            return lambda row, l=left, r=right, op=node.name: _safe_op(l(row), r(row), op)
        return _unsupported_calc_node(node)
    if node.kind == "unary" and len(node.items) == 1 and node.name in {"+", "-"}:
        inner = _compile_expression_tree(node.items[0], exact=exact)
        if node.name == "-":
            return lambda row: _signed_calc_value(inner(row), negate=True)
        return inner
    if node.kind == "group":
        if len(node.items) == 1:
            return _compile_expression_tree(node.items[0], exact=exact)
        return _unsupported_calc_node(node)
    if node.kind == "call" and node.name.casefold() == "iif":
        args = node.args()
        if len(args) == 3 and all(args):
            condition = _compile_condition(args[0], exact=exact)
            true_value = _compile_expression_sequence(args[1], exact=exact)
            false_value = _compile_expression_sequence(args[2], exact=exact)
            return lambda row, c=condition, t=true_value, f=false_value: (
                t(row) if c(row) else f(row)
            )
        return _unsupported_calc_node(node)
    if node.kind == "call" and node.name.casefold() in _SCALAR_CALC_FUNCTIONS:
        # Bug-10844: deterministic arithmetic on values the query returned.
        arguments = _scalar_function_arguments(node)
        if arguments is None:
            return _unsupported_calc_node(node)
        compiled = [_compile_expression_tree(argument, exact=exact) for argument in arguments]
        function = node.name.casefold()
        if function == "abs":
            return lambda row: _signed_calc_value(compiled[0](row), negate=False)
        if function == "coalesceempty":
            return lambda row, fs=compiled: next(
                (value for value in (f(row) for f in fs) if value is not None), None,
            )
        digits = int(float(arguments[1].text)) if len(arguments) == 2 else 0
        return lambda row: _round_calc_value(compiled[0](row), digits)
    if node.kind == "name" and node.text.casefold() == "null":
        return lambda _row: None
    if node.kind == "ref" and len(node.segments) >= 2:
        namespace, name = node.segments[:2]
        if (
            namespace.kind == "name"
            and namespace.text.casefold() == "measures"
            and name.kind == "name"
        ):
            read_number = _calc_decimal if exact else _to_float
            return lambda row: read_number(_row_measure(row, name.text))
        return _unsupported_calc_node(node)
    if node.kind == "access" and node.items:
        return _compile_expression_tree(node.items[0], exact=exact)
    if node.kind == "number":
        try:
            value = Decimal(node.text) if exact else float(node.text)
        except (InvalidOperation, ValueError):
            return _unsupported_calc_node(node)
        return lambda _row, v=value: v
    if node.kind == "string" and len(node.text) >= 2:
        # Bug-10975: a text result, the literal's decoded text. The cell
        # carries it as text.
        return lambda _row, v=decode_mdx_string(node.text): v
    return _unsupported_calc_node(node)


_SCALAR_CALC_FUNCTIONS = frozenset({"round", "abs", "coalesceempty"})
# The calculated member Excel sends to inspect a set, answered blank.
_PROBE_CALC_EXPRESSION = re.compile(r"(?is)^\s*AddCalculatedMembers\s*\(.*\)\s*\.\s*Count\s*$")


def _scalar_function_arguments(node):
    """The value arguments of Round / Abs / CoalesceEmpty, or None when the
    call does not have a supported form."""
    arguments = node.args()
    if any(len(argument) != 1 for argument in arguments):
        return None
    values = [argument[0] for argument in arguments]
    function = node.name.casefold()
    if function == "abs":
        return values if len(values) == 1 else None
    if function == "coalesceempty":
        return values if len(values) >= 2 else None
    if len(values) == 1:
        return values
    if len(values) == 2:
        precision = values[1]
        sign = ""
        if precision.kind == "unary" and precision.name in {"+", "-"} and len(precision.items) == 1:
            sign = precision.name
            precision = precision.items[0]
        if precision.kind == "number":
            try:
                digits = float(sign + precision.text)
                if digits == int(digits):
                    # Both scalar consumers retain their existing literal contract.
                    values[1] = replace(precision, text=str(int(digits)))
                    return values
            except (ValueError, OverflowError):
                return None
    return None


def _compile_expression_sequence(nodes, *, exact: bool = False):
    if len(nodes) == 1:
        return _compile_expression_tree(nodes[0], exact=exact)
    return lambda _row: None


def _is_supported_calc_value(node) -> bool:
    """Whether the existing arithmetic compiler can produce a real value."""
    if node.kind == "number":
        try:
            float(node.text)
        except ValueError:
            return False
        return True
    if node.kind == "ref" and len(node.segments) >= 2:
        namespace, name = node.segments[:2]
        return (
            namespace.kind == "name"
            and namespace.text.casefold() == "measures"
            and name.kind == "name"
        )
    if node.kind == "unary" and len(node.items) == 1 and node.name in {"+", "-"}:
        return _is_supported_calc_value(node.items[0])
    if node.kind == "binary" and node.name in {"+", "-", "*", "/"}:
        return len(node.items) == 2 and all(
            _is_supported_calc_value(item) for item in node.items
        )
    if node.kind == "group":
        return len(node.items) == 1 and _is_supported_calc_value(node.items[0])
    if node.kind == "access" and node.items:
        return _is_supported_calc_value(node.items[0])
    if node.kind == "call" and node.name.casefold() == "iif":
        args = node.args()
        if len(args) != 3 or any(len(arg) != 1 for arg in args):
            return False
        _compile_condition(args[0])
        return all(_is_supported_calc_value(arg[0]) for arg in args[1:])
    if node.kind == "call" and node.name.casefold() in _SCALAR_CALC_FUNCTIONS:
        arguments = _scalar_function_arguments(node)
        if arguments is None:
            return False
        value_arguments = arguments[:1] if node.name.casefold() == "round" else arguments
        return all(_is_supported_calc_value(argument) for argument in value_arguments)
    if node.kind == "name" and node.text.casefold() == "null":
        return True
    return False


def _compile_condition(nodes, *, exact: bool = False):
    if len(nodes) == 1 and nodes[0].kind == "group":
        return _compile_condition(nodes[0].items, exact=exact)
    if len(nodes) == 1 and nodes[0].kind == "binary":
        node = nodes[0]
        if node.name in {">=", "<=", "<>", ">", "<", "="} and len(node.items) == 2:
            if not all(_is_supported_calc_value(item) for item in node.items):
                raise ValueError(
                    "Unsupported MDX IIF comparison operand; the condition "
                    "cannot be evaluated safely."
                )
            left = _compile_expression_tree(node.items[0], exact=exact)
            right = _compile_expression_tree(node.items[1], exact=exact)
            return lambda row, l=left, r=right, op=node.name: _safe_compare(l(row), r(row), op)
    if len(nodes) == 1 and nodes[0].kind == "call" and nodes[0].name.casefold() == "isempty":
        arguments = nodes[0].args()
        if len(arguments) == 1 and len(arguments[0]) == 1:
            argument = arguments[0][0]
            if not _is_supported_calc_value(argument):
                raise ValueError(
                    "IIF IsEmpty() needs one supported value argument."
                )
            value = _compile_expression_tree(argument, exact=exact)
            return lambda row, f=value: f(row) is None
        raise ValueError("IIF IsEmpty() needs one supported value argument.")
    rendered = " ".join(node.text for node in nodes).strip() or "<empty>"
    raise ValueError(
        f"Unsupported MDX IIF condition '{rendered}'; use a comparison or "
        "IsEmpty() condition."
    )


def _safe_compare(left, right, operator: str) -> bool:
    if isinstance(left, str) or isinstance(right, str):
        # Microsoft's rule: beside text, an empty operand is the empty string.
        left_value = "" if left is None else str(left)
        right_value = "" if right is None else str(right)
    else:
        left_value = left or 0
        right_value = right or 0
        if any(isinstance(value, Decimal) and value.is_nan() for value in (left_value, right_value)):
            return operator == "<>"
    if operator == ">=":
        return left_value >= right_value
    if operator == "<=":
        return left_value <= right_value
    if operator == "<>":
        return left_value != right_value
    if operator == ">":
        return left_value > right_value
    if operator == "<":
        return left_value < right_value
    return left_value == right_value


def _unsupported_calc_node(node):
    """Bug-10844: a formula the gateway cannot evaluate is an error, never a
    blank column that looks like missing data."""
    raise ValueError(
        f"Unsupported MDX calculated expression: '{node.text[:120]}' cannot be "
        "evaluated. A calculated measure may combine measures and numbers with "
        "+ - * /, IIF, IsEmpty, Round, Abs and CoalesceEmpty. For year-to-date "
        "and other period totals use the model's period measures."
    )


def _to_decimal(val, *, allow_non_finite: bool = False) -> Decimal | None:
    """Bug-11539: the exact value of a numeric cell, ``None`` when empty.

    A source decimal arrives as text or ``Decimal``; converting it to
    ``float`` first loses the cents of a large amount before a difference or
    running total is taken. A float keeps its actual binary value. Raises
    ``ValueError`` when not a finite number (Decimal arithmetic would raise
    ``InvalidOperation`` on NaN or infinity instead of propagating it).
    """
    if val is None:
        return None
    if isinstance(val, Decimal):
        number = val
    elif isinstance(val, float):
        number = Decimal.from_float(val)
    elif isinstance(val, str) and not val.strip():
        raise ValueError("empty text is not a number")
    else:
        try:
            number = Decimal(str(val).strip())
        except InvalidOperation as exc:
            raise ValueError(f"not a number: {val!r}") from exc
    if number.is_snan() or (not allow_non_finite and not number.is_finite()):
        raise ValueError(f"not a finite number: {val!r}")
    return number


def _calc_decimal(value: Any) -> Decimal | None:
    return _to_decimal(int(value) if isinstance(value, bool) else value, allow_non_finite=True)


def _signed_calc_value(value, *, negate: bool):
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value.copy_negate() if negate else value.copy_abs()
    return -value if negate else abs(value)


def _round_calc_value(value, digits: int):
    if value is None:
        return None
    if isinstance(value, Decimal):
        if not value.is_finite():
            return value
        with localcontext(_EXACT_DECIMAL_CONTEXT) as context:
            context.prec = max(context.prec, value.adjusted() + digits + 2)
            return round(value, digits)
    return float(round(value, digits))


def _decimal_to_float(val):
    """The cell value of an exact result (cells are written as doubles)."""
    return float(val) if isinstance(val, Decimal) else val


def _to_float(val):
    """Convert a value to float, returning None for unconvertible values."""
    if val is None:
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


# Bug-11664: the default context keeps 28 significant digits, so a running
# total of 1e27, 0.01 and -1e27 lost the 0.01. Source numerics hold up to 38
# digits; this keeps every sum and product of two such values exact.
_EXACT_DECIMAL_CONTEXT = Context(prec=100)


def _safe_op(a, b, op: str):
    """Arithmetic of a client-written MDX formula, by Microsoft's MDX rules.

    Bug-10843 (owner decision 2026-10-06; rule in
    ``docs/architecture/architecture_cross-cutting-contracts.md``, "Empty and
    NULL values follow the language of the expression"): an empty operand
    counts as zero when the other operand is not empty; when both are empty
    the result is empty. Division by an empty or zero divisor is empty.
    Every generic arithmetic site (member formulas, IIF branches, aggregate
    and contextual outer expressions) compiles to this one function, and
    ``_safe_compare`` reads empty as zero the same way.
    """
    if a is None and b is None:
        return None
    if isinstance(a, str) or isinstance(b, str):
        # Text takes no part in arithmetic; the result is empty.
        return None
    if op == "/" and not b:
        return None
    # An integer zero combines with float and Decimal operands alike.
    a = 0 if a is None else a
    b = 0 if b is None else b
    with localcontext(_EXACT_DECIMAL_CONTEXT) as context:
        if isinstance(a, Decimal) or isinstance(b, Decimal):
            # Exact binary floats can span more digits than source numerics.
            # Keep aligned sums and products exact before the final division.
            a, b = Decimal(a), Decimal(b)
            operands = (a, b)
            if not all(value.is_finite() for value in operands):
                # Match Double propagation for indeterminate operations such as INF - INF.
                context.traps[InvalidOperation] = False
            elif op in ("+", "-"):
                context.prec = max(context.prec, max(v.adjusted() for v in operands)
                                   - min(v.as_tuple().exponent for v in operands) + 2)
            elif op == "*":
                context.prec = max(context.prec, sum(len(v.as_tuple().digits) for v in operands))
        if op == "+":
            return a + b
        elif op == "-":
            return a - b
        elif op == "*":
            return a * b
        elif op == "/":
            return a / b if b != 0 else None
    return None
