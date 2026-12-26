"""XMLA DRILLTHROUGH handler.

Handles MDX ``DRILLTHROUGH`` statements arriving via the XMLA gateway (what
Excel sends when a number is double-clicked) and formats the query router's
``/drill-through`` answer as an XMLA Rowset response.

What the answer is follows from the cell's own tuple:

* exactly one hierarchy has a member in the tuple at a level with a level
  below it: that member's children at the next level, each with the measure's
  value (the query router's hierarchy step-down, the same one the web query
  panel uses), in front of them the cell's own coordinates;
* otherwise (no hierarchy member, a member at the lowest level, or several
  hierarchies that could be stepped down): the detail rows behind the cell.
  Their columns are the query router's rule (the measure's drill-through
  column set, else the model's default set, else every attribute of the model
  that can be listed beside a row of the measure's table, all within the
  caller's persona model) and the cell's own coordinates.

A hierarchy is never chosen by its name, by alphabetical order or by its
place in the model: ``_step_down_hierarchy`` is the one place that decides.

Response format: flat ``<row>`` XML (XMLA Rowset), not MDDataSet.
"""
from __future__ import annotations

import logging
import math
import re
from collections.abc import Awaitable, Callable, Iterator
from decimal import Decimal
from typing import Any, NamedTuple
from itertools import product

from fastapi.encoders import jsonable_encoder
from shared.typed_member_ref import (
    JSON_NULL_MEMBER, decode_member_key_token, encode_member_key_token, serialize_jsonb_value,
)
from shared.type_family import is_text
from src.dax.cube_model import build_cube_dimensions, hierarchy_unique_name_for
from src.dax.member_uname import escape_member_key, is_all_member_token, parse_member_uname
from src.dax.mdx_member_metadata import MemberPathResolver, WrittenMember, member_domain_from_clause
from src.dax.mdx_execute import _xml_double_lexical
from src.dax.xmla_types import sql_type_to_xsd
from src.dax.mdx_set_functions import _enumerated_tuples

from src.dax.mdx_validators import check_unsupported_mdx_constructs
from src.dax.ts_mdx_parser import (
    MdxSegment,
    ParsedMDX,
    decode_mdx_string,
    embedded_expressions,
    expression_references,
    parse_mdx,
    parse_mdx_expression,
    statement_axis_nodes,
)
from src.router_client import execute_drill_through

logger = logging.getLogger(__name__)

_ROWSET_NS = "urn:schemas-microsoft-com:xml-analysis:rowset"
_SQL_NS = "urn:schemas-microsoft-com:xml-sql"


class DrillthroughResult(NamedTuple):
    """Outcome of an XMLA DRILLTHROUGH.

    ``next_cursor`` is the opaque keyset continuation token minted by the
    query-router for the NEXT page, or ``None`` when the result is complete
    (Bug-8048). It is never interpreted here — the gateway only carries it.
    """

    xml_body: str
    warnings: list[str]
    next_cursor: str | None


class DrillThroughResolutionError(ValueError):
    """A non-``[Measures]`` DRILLTHROUGH member ref could not be resolved.

    Bug-3622: dropping an unresolvable WHERE-tuple member silently widened
    the result (the drill ran without that filter). The handler fails loud
    with this error instead, which the Execute path turns into a SOAP fault.
    """


async def handle_drillthrough(
    parsed: ParsedMDX,
    tenant_slug: str,
    jwt_token: str,
    measures_meta: list[dict[str, Any]],
    dimensions_meta: list[dict[str, Any]],
    hierarchy_defs: list[dict[str, Any]],
    persona_id: str | None = None,
    cursor: str | None = None,
    session_vars: dict[str, str] | None = None,
    *,
    execute_members: Callable[[str], Awaitable[str]] | None = None,
) -> DrillthroughResult:
    """Execute an XMLA DRILLTHROUGH and return a :class:`DrillthroughResult`.

    Carries the inner XML body (to be wrapped in ``<tns:ExecuteResponse>``),
    a list of warning messages (e.g. "Rows trimmed to N"), and the keyset
    continuation token for the next page.

    Bug-8048: ``cursor`` is an opaque token handed out by a prior DRILLTHROUGH
    page. When supplied, the query-router continues by keyset (seek) rather
    than by offset, so pages stay stable while the source is being written to.
    The gateway never mints, parses or validates the token — the query-router
    signs it and rejects a tampered or out-of-scope one.

    Wave C #11 / B1: ``session_vars`` carries the Execute's declared XMLA
    ``<Parameters>`` as ``app.<name>`` → value. The drill query is a
    result-bearing query of the SAME Execute, so it must be scoped by the same
    parameters as the MDX path (the query-router resolves them into
    parameterised row-security / default filters). Absent params it is ``None``
    and the drill behaves exactly as before.
    """
    measure_name = _extract_measure_name(parsed)
    if not measure_name:
        raise ValueError("DRILLTHROUGH: no measure found on the COLUMNS axis or in the WHERE slicer")

    measure_meta = _find_measure(measure_name, measures_meta)
    if not measure_meta:
        raise ValueError(f"DRILLTHROUGH: measure '{measure_name}' not found in model")
    measure_id = str(measure_meta["id"])

    parsed = await _resolve_drill_members(parsed, dimensions_meta, hierarchy_defs, execute_members)
    grouping_levels, grouping_alternatives = _extract_grouping_selection(
        parsed, dimensions_meta, hierarchy_defs,
    )
    # Step down the one hierarchy the cell can be stepped down in; otherwise
    # ask for the rows behind the cell, whose columns are the query router's
    # rule (Bug-11005).
    steppable = _hierarchies_with_a_level_below(parsed, dimensions_meta, hierarchy_defs)
    step_down = _step_down_hierarchy(steppable)
    warnings: list[str] = []
    notice = _several_hierarchies_notice(steppable, hierarchy_defs)
    if notice:
        warnings.append(notice)

    limit = parsed.maxrows

    result = await _fetch_drill_through(
        measure_id=measure_id,
        grouping_levels=grouping_levels,
        jwt_token=jwt_token,
        hierarchy_id=step_down,
        limit=limit,
        persona_id=persona_id,
        cursor=cursor,
        session_vars=session_vars,
        tenant_slug=tenant_slug,
        **({"grouping_alternatives": grouping_alternatives} if grouping_alternatives else {}),
    )

    columns = result.get("columns", [])
    column_types = result.get("column_types") or {}
    rows = result.get("rows", [])
    page = result.get("page") or {}
    has_more = page.get("has_more", False)
    next_cursor = page.get("next_cursor")
    hierarchy_path = result.get("hierarchy_path", [])

    columns, rows = _augment_hierarchy_columns(
        columns, rows, hierarchy_path,
    )

    # Wave C #4: honour DRILLTHROUGH RETURN as an ordered subset of the already
    # persona-authorised, server-curated result — POST-PROJECTION. The secured
    # drill has already run (persona / CLS / RLS applied by the query-router), so
    # RETURN can only ever NARROW and re-order the curated columns; it can never
    # widen access. Any requested column that is not present in the returned
    # curated set (unknown, or CLS-omitted for this persona) faults the WHOLE
    # request with one uniform error — never a partial/blank projection (#5).
    if getattr(parsed, "return_columns", None):
        columns, rows = _project_return_columns(
            parsed.return_columns, columns, rows,
            dimensions_meta, hierarchy_defs,
        )
    if has_more:
        warnings.append(f"Result truncated to {len(rows)} rows.")

    xml_body = build_drillthrough_rowset(columns, rows, column_types)
    return DrillthroughResult(xml_body, warnings, next_cursor)


def _project_return_columns(
    return_columns: list[list[str]],
    columns: list[str],
    rows: list[dict[str, Any]],
    dimensions_meta: list[dict[str, Any]],
    hierarchy_defs: list[dict[str, Any]],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Project the curated drill result down to the requested RETURN columns.

    Wave C #4: ``return_columns`` is the parsed DRILLTHROUGH RETURN list (each an
    ordered list of bracket segments, e.g. ``["Measures", "amount"]`` or
    ``["geo", "City"]``). Each is canonicalised and resolved against the CURATED
    ``columns`` the secured drill actually returned. The projection:

      * preserves the client's requested ORDER;
      * de-duplicates repeated requests (first position wins);
      * projects each row to exactly the resolved columns.

    Any requested column that does not resolve to a returned curated column —
    because it does not exist, or because CLS omitted it for this persona — faults
    the WHOLE request with one uniform error (:class:`DrillThroughResolutionError`,
    which the Execute path turns into a SOAP client fault). There is never a
    partial or blank projection.
    """
    dim_names = {d.get("name", ""): d for d in dimensions_meta}
    hier_level_to_dim = _build_hier_level_to_dim(hierarchy_defs, dim_names)
    curated_lower = {str(c).lower(): str(c) for c in columns}

    projected: list[str] = []
    seen: set[str] = set()
    for parts in return_columns:
        resolved = _canonicalise_return_column(
            parts, curated_lower, dim_names, hier_level_to_dim,
        )
        if resolved is None:
            ref_repr = ".".join(f"[{p}]" for p in parts) if parts else "[?]"
            raise DrillThroughResolutionError(
                f"DRILLTHROUGH RETURN column {ref_repr} is not available in the "
                "authorised drill-through result (unknown column, or restricted "
                "for your access). The whole request was refused rather than "
                "returning a partial result."
            )
        if resolved not in seen:
            seen.add(resolved)
            projected.append(resolved)

    new_rows = [{c: row.get(c) for c in projected} for row in rows]
    return projected, new_rows


def _canonicalise_return_column(
    parts: list[str],
    curated_lower: dict[str, str],
    dim_names: dict[str, Any],
    hier_level_to_dim: dict[str, dict[str, str]],
) -> str | None:
    """Resolve one RETURN member reference to a returned curated column name.

    Returns the curated column name (original casing) or ``None`` when the
    reference cannot be resolved against the curated set. Measure references
    (``[Measures].[X]``) resolve ONLY to a measure column named ``X`` — they never
    fall through to dimension resolution, so a measure name colliding with a
    dimension column cannot be mis-matched.
    """
    if not parts:
        return None
    if (parts[0] or "").lower() == "measures":
        return curated_lower.get((parts[-1] or "").lower())

    # Dimension / hierarchy-level reference → resolve to its dimension column.
    hier_name = parts[-2] if len(parts) >= 2 else parts[0]
    level_name = parts[-1]
    col = _resolve_dim_column(hier_name, level_name, dim_names, hier_level_to_dim)
    if col and col.lower() in curated_lower:
        return curated_lower[col.lower()]
    # The leaf segment may itself already be the curated (physical) column name.
    if (level_name or "").lower() in curated_lower:
        return curated_lower[(level_name or "").lower()]
    return None


def build_drillthrough_rowset(
    columns: list[str],
    rows: list[dict[str, Any]],
    column_types: dict[str, str] | None = None,
) -> str:
    """Build an XMLA Rowset XML body for DRILLTHROUGH results.

    Produces ``<return><root>`` with XSD schema and ``<row>`` elements.
    Types come from the drill projection's declared metadata, including when
    rows are empty. An absent or unknown declaration retains the text fallback.
    """
    types = {col: sql_type_to_xsd((column_types or {}).get(col)) for col in columns}
    col_elements = ""
    for col in columns:
        safe = _xml_safe_name(col)
        col_elements += (
            f'<xs:element minOccurs="0" name="{_xe(safe)}" '
            f'sql:field="{_xe(safe)}" type="xs:{types[col]}"/>'
        )

    schema = (
        f'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" '
        f'xmlns:sql="{_SQL_NS}" elementFormDefault="qualified" '
        f'targetNamespace="{_ROWSET_NS}">'
        f'<xs:element name="root"><xs:complexType>'
        f'<xs:sequence maxOccurs="unbounded" minOccurs="0">'
        f'<xs:element name="row" type="row"/>'
        f'</xs:sequence></xs:complexType></xs:element>'
        f'<xs:complexType name="row"><xs:sequence>'
        f'{col_elements}'
        f'</xs:sequence></xs:complexType>'
        f'</xs:schema>'
    )

    rows_xml = ""
    for row in rows:
        cells = ""
        for col in columns:
            safe = _xml_safe_name(col)
            val = row.get(col)
            if val is None:
                continue
            if types[col] == "decimal":
                number = Decimal(str(val))
                # Bug-11665: xs:decimal has no NaN or infinity; a client that
                # validates the schema would reject the whole rowset.
                if not number.is_finite():
                    raise ValueError(
                        f"Invalid decimal value {val!r} for drill-through column {col!r}"
                    )
                lexical = format(number, "f")
            elif types[col] == "double":
                lexical = str(val)
                try:
                    number = float(val)
                except (TypeError, ValueError):
                    number = 0.0
                lexical = _xml_double_lexical(number) if not math.isfinite(number) else lexical
            elif types[col] == "boolean":
                if isinstance(val, bool):
                    lexical = "true" if val else "false"
                else:
                    norm = str(val).strip().lower()
                    if norm in {"true", "t", "1", "yes"}:
                        lexical = "true"
                    elif norm in {"false", "f", "0", "no"}:
                        lexical = "false"
                    else:
                        raise ValueError(
                            f"Invalid boolean value {val!r} for drill-through column {col!r}"
                        )
            elif types[col] == "dateTime":
                lexical = str(val).replace(" ", "T", 1)
                # The declared temporal type already selected this carrier.
                # A date-only value needs midnight; retain timestamp precision.
                if len(lexical) == 10:
                    lexical += "T00:00:00"
            else:
                lexical = str(val)
            cells += f"<{safe}>{_xe(lexical)}</{safe}>"
        rows_xml += f"<row>{cells}</row>"

    return (
        f'<return><root xmlns="{_ROWSET_NS}"'
        f' xmlns:xsd="http://www.w3.org/2001/XMLSchema"'
        f' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"{schema}{rows_xml}</root></return>"
    )


# ---------------------------------------------------------------------------
# MDX extraction helpers
# ---------------------------------------------------------------------------

def _first_measure_name(text: str) -> str | None:
    """The first ``[Measures].[m]`` written in *text* (Bug-8721: via the parser)."""
    for ref in expression_references(text):
        segs = ref.node.segments
        if (
            ref.node.kind == "ref" and len(segs) >= 2
            and segs[0].kind == "name" and segs[0].text.lower() == "measures"
            and segs[1].kind == "name"
        ):
            return segs[1].text
    return None


def _extract_measure_name(parsed: ParsedMDX) -> str | None:
    """Extract the drilled measure: first from the COLUMNS axis, then from
    the WHERE slicer.

    Native Excel's single-measure PivotTable carries its one value member in
    the WHERE slicer (``... ON COLUMNS FROM [m] WHERE ([Measures].[x])``) and
    the DRILLTHROUGH it sends on a double-click keeps that shape. The
    COLUMNS-only search faulted every such drillthrough with "no measure
    found on COLUMNS axis" (owner's ALEX session, 2026-09-04 16:49).

    ``]]`` in the name reads as ``]`` (Bug-6717). Bug-8721 (L18): read from the
    parsed axis and slicer; a RETURN clause is not part of the slicer.
    """
    if any(
        member.expression_span != (-1, -1)
        for member in getattr(parsed, "incomplete_with_members", ())
    ):
        return None
    col_expr = parsed.axis_expr("COLUMNS")
    name = _first_measure_name(col_expr) if col_expr else None
    if name is None and parsed.where_text:
        name = _first_measure_name(parsed.where_text)
    return name


def _find_measure(
    name: str, measures_meta: list[dict[str, Any]],
) -> dict[str, Any] | None:
    lower = name.lower()
    for m in measures_meta:
        if (m.get("name", "")).lower() == lower:
            return m
    return None


def _extract_grouping_levels(
    parsed: ParsedMDX,
    dimensions_meta: list[dict[str, Any]],
    hierarchy_defs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build grouping_levels from WHERE clause and ROWS axis members.

    Each entry: ``{"column": dim_name, "value": member_value}``.

    B8 round-3 fix (Bug-1049): member references may carry path-qualified
    composite keys (``[geo].[geo].[City].&[Germany]&[Berlin]`` — the
    grammar the server itself emits on subtotal axes, which Excel echoes
    back on drill-through). The deepest key filters the named level and
    each ancestor key filters its own level dimension, exactly as the
    WHERE-clause parsers do. Previously the deepest key was lost (the
    ancestor key was applied to the named level) and the rows-axis regex
    took only the FIRST key.
    """
    if parsed.has_error:
        raise DrillThroughResolutionError(
            "DRILLTHROUGH statement could not be parsed, so its member filters "
            "cannot be proven. The drill was not run."
        )
    levels: list[dict[str, Any]] = []
    dim_names = {d.get("name", ""): d for d in dimensions_meta}
    hier_level_to_dim = _build_hier_level_to_dim(hierarchy_defs, dim_names)

    # Bug-1056 / Bug-8721 (L18): keyed slicer members are read from the parsed
    # slicer, whose names and keys carry the SSAS ``]]`` escape correctly
    # (``&[A]]B]`` is key ``A]B``).
    keyed_refs_found = False
    if parsed.where_text:
        check_unsupported_mdx_constructs(
            parsed.where_text, "DRILLTHROUGH slicer",
        )
    for names, keys in _keyed_member_runs(parsed.where_text):
        new_levels = _keyed_ref_to_groupings(
            names, keys, dim_names, hier_level_to_dim
        )
        if new_levels:
            keyed_refs_found = True
            levels.extend(new_levels)

    # sol review F-CR-02: this used to be all-or-nothing — one key-form match
    # suppressed the caption members entirely, so a MIXED slicer such as
    # ``([geo].[geo].[City].[Berlin], [Date].[business_date].[Year].&[2025])``
    # kept only the keyed filter and silently dropped Berlin. Caption-form
    # members are always processed; KEYED members were already applied above
    # (by level and key path), so they are skipped here to avoid a second
    # filter for the same level. Identical ``(column, value)`` pairs are
    # deduped below regardless.
    for wm in parsed.where_members:
        if any(segment.kind == "key" for segment in wm.segments):
            if not keyed_refs_found:
                levels.extend(_ref_to_groupings(wm.segments, dim_names, hier_level_to_dim))
            continue
        # Caption form, every segment as written (a bare identifier included).
        levels.extend(_member_parts_to_groupings(
            [segment.text for segment in wm.segments], dim_names, hier_level_to_dim,
        ))

    rows_expr = parsed.axis_expr("ROWS")
    if rows_expr:
        check_unsupported_mdx_constructs(rows_expr, "DRILLTHROUGH ROWS axis")
        for names, keys in _keyed_member_runs(rows_expr):
            levels.extend(
                _keyed_ref_to_groupings(names, keys, dim_names, hier_level_to_dim)
            )

    # Dedupe identical (column, value) pairs — the same member may appear
    # in both the WHERE tuple and the ROWS axis of the echoed statement.
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, Any]] = set()
    for entry in levels:
        key = (entry["column"], entry["value"])
        if key not in seen:
            seen.add(key)
            deduped.append(entry)
    return deduped


def _tuple_alternatives(tuple_text: str) -> list[str]:
    """Expand a tuple whose components include member sets into plain tuples.

    ``([Measures].[m], {[C].[C].&[FR], [C].[C].&[DE]})`` is the rows for France
    or Germany: one tuple per member of the set (Bug-10869). A set written as a
    ``StrToSet`` literal is read the same way. A tuple without a set component
    is returned unchanged.
    """
    expression = parse_mdx_expression(tuple_text)
    if expression.has_error or len(expression.nodes) != 1:
        return [tuple_text]
    node = expression.nodes[0]
    components = node.args() if node.kind == "group" else [(node,)]
    if any(len(component) != 1 for component in components):
        return [tuple_text]
    choices: list[list[str]] = []
    expanded = False
    for (component,) in components:
        text = component.text
        if component.kind == "call" and component.name.casefold() == "strtoset":
            arguments = component.args()
            if (
                arguments and len(arguments[0]) == 1 and arguments[0][0].kind == "string"
                and (len(arguments) == 1 or (
                    len(arguments) == 2 and len(arguments[1]) == 1
                    and arguments[1][0].text.casefold() == "constrained"
                ))
            ):
                text = decode_mdx_string(arguments[0][0].text)
        members = _enumerated_tuples(text) if text.lstrip().startswith("{") else None
        if members is None:
            choices.append([component.text])
            continue
        if not members:
            raise DrillThroughResolutionError("DRILLTHROUGH cannot drill an empty member selection.")
        expanded = True
        choices.append([member.strip().strip("()") if member.strip().startswith("(") else member for member in members])
    if not expanded:
        return [tuple_text]
    return ["(" + ", ".join(combination) + ")" for combination in product(*choices)]


def _is_date_range_filter(text, dimensions_meta, hierarchy_defs) -> bool:
    """True when every ``Filter()`` in a pivot filter is a Timeline date range
    the pivot's own filter owner reads (Bug-10924)."""
    if "filter" not in (text or "").lower():
        return False
    from shared.semantic.hierarchy_resolver import resolve_hierarchy_dimension_map
    from src.dax.mdx_slicer_filters import _only_date_range_filter_calls

    dim_names, level_map, default_map = resolve_hierarchy_dimension_map(
        dimensions_meta, hierarchy_defs,
    )
    return _only_date_range_filter_calls(text, dim_names, level_map, default_map)


def _range_filter_alternatives(text, dimensions_meta, hierarchy_defs):
    """The drill coordinates of a period-range pivot filter (Bug-10887).

    The range is read by the same owner as the pivot's own filters
    (``xmla_server._mdx_extract_where_filters``), so a Timeline range limits
    the detail rows exactly as it limits the pivot. A range within one level is
    one ``between`` coordinate (with its ancestor members); a range that
    crosses a parent period compares the level columns together, written as
    alternatives. Returns None when the text holds no range that owner reads.
    """
    from shared.semantic.hierarchy_resolver import resolve_hierarchy_dimension_map
    from src.dax.mdx_slicer_filters import (
        _RANGE_PREFIX, _RANGE_SEP, _CORRELATED_FILTER_KEY, _correlated_filter_entries,
        _mdx_extract_where_filters, _member_range_pairs,
    )

    # A range's endpoints need the same complete identity as any drill coordinate.
    dimensions = {dimension["name"]: dimension for dimension in dimensions_meta}
    hierarchy_levels = _build_hier_level_to_dim(hierarchy_defs, dimensions)
    for expression in embedded_expressions(text, include_single_quoted_bodies=False):
        for left, right in _member_range_pairs(expression.nodes):
            _ref_to_groupings(left.segments, dimensions, hierarchy_levels)
            _ref_to_groupings(right.segments, dimensions, hierarchy_levels)

    dim_names, level_map, default_map = resolve_hierarchy_dimension_map(
        dimensions_meta, hierarchy_defs,
    )
    data_types = {dimension["name"]: dimension.get("data_type") for dimension in dimensions_meta}
    try:
        filters = _mdx_extract_where_filters(
            text, dim_names,
            hierarchy_level_dim_map=level_map, hierarchy_default_dim_map=default_map,
        )
    except ValueError as exc:
        raise DrillThroughResolutionError(
            f"DRILLTHROUGH cannot apply this pivot filter to the detail rows: {exc} "
            "The drill was not run, so no rows outside the filter were returned."
        ) from exc
    correlated = _correlated_filter_entries(filters)
    has_range = any(
        str(value).startswith(_RANGE_PREFIX)
        for name, values in filters.items() if name != _CORRELATED_FILTER_KEY
        for value in values
    ) or any("range" in entry for entry in correlated)
    if not has_range:
        return None

    base: list[dict[str, Any]] = []
    groups = [[base]]
    for name, values in filters.items():
        if name == _CORRELATED_FILTER_KEY:
            continue
        members = []
        for value in values:
            if str(value).startswith(_RANGE_PREFIX):
                start, end = str(value)[len(_RANGE_PREFIX):].split(_RANGE_SEP, 1)
                base.append({
                    "column": name, "op": "between",
                    "value": [_parse_value(start, data_types.get(name)), _parse_value(end, data_types.get(name))],
                })
            else:
                members.append(_parse_value(value, data_types.get(name)))
        if len(members) == 1:
            base.append({"column": name, "value": members[0]})
        elif members:
            non_null = [member for member in members if member is not None]
            in_selection = {"column": name, "op": "in", "value": non_null}
            null_selection = {"column": name, "op": "is_null"}
            if len(non_null) == len(members):
                base.append(in_selection)
            elif non_null:
                groups.append([[in_selection], [null_selection]])
            else:
                base.append(null_selection)

    def _bound(dims, keys, strict, inclusive):
        """Alternatives for "the level columns together are at or past ``keys``"."""
        branches = []
        for index, (dim, key) in enumerate(zip(dims, keys)):
            last = index == len(dims) - 1
            branch = [
                {"column": d, "value": _parse_value(k, data_types.get(d))}
                for d, k in list(zip(dims, keys))[:index]
            ]
            branch.append({"column": dim, "op": inclusive if last else strict, "value": _parse_value(key, data_types.get(dim))})
            branches.append(branch)
        return branches

    for entry in correlated:
        if "range" in entry:
            spec = entry["range"]
            groups.append(_bound(spec["dims"], spec["start"], "gt", "gte"))
            groups.append(_bound(
                spec["dims"], spec["end"], "lt",
                "lt" if spec.get("end_exclusive") else "lte",
            ))
        else:
            groups.append([
                [{"column": dim, "value": _parse_value(key, data_types.get(dim))} for dim, key in member]
                for member in entry["any"]
            ])
    return [sum(combination, []) for combination in product(*groups)]


def _check_drill_member_selection(text, dimensions_meta, hierarchy_defs, *, pivot_filter):
    check_unsupported_mdx_constructs(
        text, "DRILLTHROUGH member selection",
        **({
            "allow_range": True,
            "allow_filter": _is_date_range_filter(text, dimensions_meta, hierarchy_defs),
        } if pivot_filter else {}),
    )


def _extract_grouping_selection(parsed, dimensions_meta, hierarchy_defs):
    """Preserve literal selected tuples using the existing member-resolution owners."""
    if parsed.has_error:
        return _extract_grouping_levels(parsed, dimensions_meta, hierarchy_defs), []
    dimensions = {dimension.get("name", ""): dimension for dimension in dimensions_meta}
    hierarchy_levels = _build_hier_level_to_dim(hierarchy_defs, dimensions)
    contexts = []
    selected_measures = set()

    def _context(text: str, *, pivot_filter: bool):
        """The alternatives one selection contributes, or None when it is not
        a literal selection (the singleton owner then reads the statement)."""
        _check_drill_member_selection(text, dimensions_meta, hierarchy_defs, pivot_filter=pivot_filter)
        expression = parse_mdx_expression(text)
        if not expression.has_error and len(expression.nodes) > 1:
            # A slicer tuple written without its parentheses.
            expression = parse_mdx_expression("(" + text + ")")
        if expression.has_error or len(expression.nodes) != 1:
            return None
        node = expression.nodes[0]
        while node.kind == "group" and len(node.args()) == 1 and len(node.args()[0]) == 1:
            node = node.args()[0][0]
        selection_text = node.text
        if node.kind == "call" and node.name.casefold() == "strtoset":
            arguments = node.args()
            if not arguments or len(arguments[0]) != 1 or arguments[0][0].kind != "string":
                return None
            if len(arguments) > 2 or (len(arguments) == 2 and
                    (len(arguments[1]) != 1 or arguments[1][0].text.casefold() != "constrained")):
                return None
            selection_text = decode_mdx_string(arguments[0][0].text)
        tuples = _enumerated_tuples(selection_text)
        if tuples is None:
            # A tuple may itself hold a member set: ([Measures].[m], {a, b}).
            expanded = _tuple_alternatives(selection_text)
            tuples = _enumerated_tuples("{" + ", ".join(expanded) + "}")
        if tuples is None:
            return None
        if not tuples:
            raise DrillThroughResolutionError("DRILLTHROUGH cannot drill an empty member selection.")
        alternatives = []
        for tuple_text in tuples:
            coordinates = []
            for reference in expression_references(tuple_text):
                segments = reference.node.segments
                if segments and segments[0].text.casefold() == "measures":
                    selected_measures.add(tuple(segment.text.casefold() for segment in segments))
                    continue
                coordinates.extend(_ref_to_groupings(segments, dimensions, hierarchy_levels))
            alternatives.append(coordinates)
        return alternatives

    needs_singleton_fallback = False
    for text in (parsed.where_text, parsed.axis_expr("ROWS"), parsed.axis_expr("COLUMNS")):
        if not text.strip():
            continue
        alternatives = _context(text, pivot_filter=False)
        if alternatives is None:
            # Existing singleton owner retains its precise malformed/refusal checks.
            needs_singleton_fallback = True
        else:
            contexts.append(alternatives)

    # Bug-10867: a report filter or slicer reaches the statement as a
    # subselect. Its members restrict the detail rows like the pivot cell they
    # belong to: one member is a coordinate, a set is alternatives, and nested
    # subselects all apply.
    pivot_filters = []
    subselect = parsed.subselect
    while subselect is not None:
        for text in [subselect.where_text, *(axis.raw_expr for axis in subselect.axes)]:
            if not (text or "").strip():
                continue
            alternatives = _context(text, pivot_filter=True)
            if alternatives is None:
                filter_expression = parse_mdx_expression(text)
                filter_segments = [
                    segment
                    for reference in expression_references(text, include_single_quoted_bodies=False)
                    for segment in reference.node.segments
                ]
                if (
                    not filter_expression.has_error
                    and all(node.kind != "colon" for node in filter_expression.walk())
                    and not any(segment.kind == "key" for segment in filter_segments)
                    and any(
                        segment.kind == "ident"
                        and segment.text.casefold() in {"members", "allmembers"}
                        for segment in filter_segments
                    )
                ):
                    # A whole level restricts nothing.
                    continue
                # Bug-10887: a period range (an Excel Timeline) limits the
                # detail rows as it limits the pivot.
                alternatives = _range_filter_alternatives(text, dimensions_meta, hierarchy_defs)
                if alternatives is not None:
                    pivot_filters.append(alternatives)
                    continue
                raise DrillThroughResolutionError(
                    "DRILLTHROUGH cannot apply this pivot filter to the detail "
                    "rows: a drill coordinate is a member, a list of members "
                    "or a range of members of one level, and this filter is a "
                    "calculated set or a range written another way. "
                    "Replace it by a selection of members, or clear the filter, "
                    "and drill again. The drill was not run, so no rows outside "
                    "the filter were returned."
                )
            pivot_filters.append(alternatives)
        subselect = subselect.subselect

    main_alternatives = not needs_singleton_fallback and any(len(context) > 1 for context in contexts)
    if not main_alternatives:
        levels = (
            _extract_grouping_levels(parsed, dimensions_meta, hierarchy_defs)
            if needs_singleton_fallback else []
        )
        # Keep the literal coordinates even when another expression needs the
        # singleton fallback, which only reads the slicer and keyed Rows members.
        for context in contexts:
            if len(context) == 1:
                levels.extend(context[0])
        levels = list({
            (coordinate["column"], coordinate["value"]): coordinate
            for coordinate in levels
        }.values())
        if not any(
            len(context) > 1 or any(coordinate.get("op") for coordinate in context[0])
            for context in pivot_filters
        ):
            seen = {(entry["column"], entry["value"]) for entry in levels}
            for alternatives in pivot_filters:
                for coordinate in alternatives[0]:
                    key = (coordinate["column"], coordinate["value"])
                    if key not in seen:
                        seen.add(key)
                        levels.append(coordinate)
            return levels, []
        contexts = [[levels]]
    if len(selected_measures) > 1:
        raise DrillThroughResolutionError("DRILLTHROUGH member alternatives require one selected measure.")
    # Independent axes and pivot filters intersect; each enumerated tuple
    # remains correlated.
    alternatives = []
    for combination in product(*contexts, *pivot_filters):
        merged = []
        for coordinate in sum(combination, []):
            if coordinate not in merged:
                merged.append(coordinate)
        alternatives.append(merged)
    return [], alternatives


def _build_hier_level_to_dim(
    hierarchy_defs: list[dict[str, Any]],
    dim_names: dict[str, Any],
) -> dict[str, dict[str, str]]:
    """Map (hierarchy_name_lower, level_name_lower) → dimension_name.

    Levels are inserted in ordinal order, so each inner dict's value
    order is ancestor-first — the composite key-path alignment in
    ``_keyed_ref_to_groupings`` relies on this. An unresolved level keeps its
    position with an empty column name.
    """
    result: dict[str, dict[str, str]] = {}
    by_id = {str(d["id"]): name for name, d in dim_names.items() if d.get("id")}
    for h in hierarchy_defs:
        hname = (h.get("name") or "").lower()
        levels = h.get("levels") or []
        levels = sorted(
            (lvl for lvl in levels if isinstance(lvl, dict)),
            key=lambda lvl: lvl.get("ordinal", 0),
        )
        level_map: dict[str, str] = {}
        for lvl in levels:
            if isinstance(lvl, dict):
                lname = (lvl.get("name") or "").lower()
                logical_keys = lvl.get("key_dimension_ids")
                if logical_keys is not None:
                    level_map[lname] = next((by_id[str(key)] for key in logical_keys if str(key) in by_id), "")
                    continue
                ka = lvl.get("key_attribute") or {}
                ka_source = ka.get("source") or lvl.get("key_attribute_source") or "physical_column"
                ka_id = ka.get("id") or lvl.get("key_attribute_id")
                level_map[lname] = ""
                for dname, dmeta in dim_names.items():
                    if ka_id and ka_source == "user_defined_attribute" and str(
                        dmeta.get("user_defined_attribute_id", "")
                    ) == str(ka_id):
                        level_map[lname] = dname
                        break
                    if ka_id and ka_source == "physical_column" and str(
                        dmeta.get("source_column_id", "")
                    ) == str(ka_id):
                        level_map[lname] = dname
                        break
        if level_map:
            result[hname] = level_map
    return result


def _resolve_dim_column(
    dim_or_hier: str,
    level_name: str,
    dim_names: dict[str, Any],
    hier_level_to_dim: dict[str, dict[str, str]],
) -> str | None:
    """Resolve an MDX [Dimension].[Level] reference to a dimension column name."""
    lname = level_name.lower()
    hname = dim_or_hier.lower()
    by_level = hier_level_to_dim.get(hname, {})
    if lname in by_level:
        return by_level[lname]
    if level_name in dim_names:
        return level_name
    lower_map = {k.lower(): k for k in dim_names}
    if lname in lower_map:
        return lower_map[lname]
    if hname in lower_map:
        return lower_map[hname]
    return None


async def _resolve_drill_members(parsed, dimensions_meta, hierarchy_defs, execute_members):
    """Verify full member coordinates before building drill predicates."""
    if parsed.has_error:
        return parsed

    dimensions = {dimension.get("name", ""): dimension for dimension in dimensions_meta}
    statement = parsed.raw_mdx
    level_map = _build_hier_level_to_dim(hierarchy_defs, dimensions)
    resolver = None
    wire_hierarchies = {}
    replacements = {}
    pending = []
    references = [(node, 0) for axis in statement_axis_nodes(statement) or ()
                  for node in axis.walk() if node.kind == "ref"]
    scope = parsed
    while scope is not None:
        for text in (scope.where_text, *(axis.raw_expr for axis in scope.axes)):
            if text.strip():
                _check_drill_member_selection(
                    text, dimensions_meta, hierarchy_defs, pivot_filter=scope is not parsed,
                )
        references.extend(
            (reference.node, scope.where_span[0])
            for reference in expression_references(
                scope.where_text, include_single_quoted_bodies=False, require_valid_embedded=True,
            )
        )
        scope = scope.subselect
    for node, offset in references:
        runs = list(_key_segment_runs(node.segments))
        typed_flat = False
        if not runs and len(node.segments) >= 2 and all(part.kind == "name" for part in node.segments):
            names = [part.text for part in node.segments[:-1]]
            caption = node.segments[-1]
            if not is_all_member_token(caption.text) or _has_level_segment(names, dimensions, level_map):
                runs.append((names, (caption,)))
                typed_flat = parse_member_uname(node.text)[2] == "key"
        for names, segments in runs:
            if names[0].casefold() == "measures":
                continue
            tokens = [segment.text for segment in segments]
            keys = [decode_member_key_token(token) for token in tokens]
            typed_keys = tuple(key != token for key, token in zip(keys, tokens))
            columns = _keyed_ref_columns(names, tokens, dimensions, level_map)
            if not columns:
                continue
            if execute_members is None:
                raise DrillThroughResolutionError("DRILLTHROUGH cannot verify the member.")
            if resolver is None:
                resolver = MemberPathResolver(member_domain_from_clause(parsed), execute_members)
                wire_hierarchies = {
                    (dimension["name"].casefold(), dimension.get("source") == "hierarchy"):
                    hierarchy_unique_name_for(dimension)
                    for dimension in build_cube_dimensions(dimensions_meta, hierarchy_defs)
                }
            located = _named_hierarchy_level(names, tokens, dimensions, level_map)
            if located is None:
                hierarchy_name, levels = columns[0], (None,)
            else:
                hierarchy_name, level_index = located
                levels = tuple(level_map[hierarchy_name])[:level_index + 1]
            hierarchy = wire_hierarchies.get((hierarchy_name.casefold(), located is not None))
            if hierarchy is None:
                raise DrillThroughResolutionError("DRILLTHROUGH cannot verify the hierarchy.")
            caption = tokens[0] if segments[0].kind == "name" and not typed_keys[0] else None
            pending.append((
                WrittenMember(hierarchy, tuple(levels), tuple(keys), typed_keys, caption),
                segments, typed_flat, offset,
            ))
    if pending:
        await resolver.prime(member for member, _, _, _ in pending)
        for member, segments, typed_flat, offset in pending:
            resolved = await resolver.resolve(member)
            for segment, value, typed in zip(segments, resolved, member.typed):
                if typed and not typed_flat:
                    continue
                if (
                    segment.kind == "key"
                    and escape_member_key(value, for_unique_name=True) == segment.text.replace("]", "]]")
                ):
                    continue
                # Normalize verified flat names to a keyed coordinate for the
                # drill reader. The token must be safe inside a StrTo* literal.
                token = encode_member_key_token(value, force_typed=True)
                replacements[offset + segment.start, offset + segment.end] = f"&[{token}]"
    for (start, end), replacement in sorted(replacements.items(), reverse=True):
        statement = statement[:start] + replacement + statement[end:]
    return parse_mdx(statement) if replacements else parsed


def _key_segment_runs(
    segments: tuple[MdxSegment, ...],
) -> Iterator[tuple[list[str], tuple[MdxSegment, ...]]]:
    start = 0
    while start < len(segments):
        segment = segments[start]
        if segment.kind != "key" or not segment.dotted:
            start += 1
            continue
        left = start
        while left > 0 and segments[left - 1].kind == "name" and segments[left - 1].text:
            left -= 1
        end = start + 1
        while end < len(segments) and segments[end].kind == "key" and not segments[end].dotted:
            end += 1
        if left < start:
            yield [part.text for part in segments[left:start]], segments[start:end]
        start = end


def _keyed_member_runs(text: str) -> list[tuple[list[str], list[str]]]:
    """``(names, keys)`` for every ``[n1].[n2]....&[k0]&[k1]`` run in *text*.

    ``names`` are the bracketed names directly before a key path and ``keys``
    the chained keys (``]]`` read as ``]``). Read from the MDX parser; a
    reference may hold more than one run.
    """
    runs: list[tuple[list[str], list[str]]] = []
    if not text:
        return runs
    references = expression_references(
        text,
        include_single_quoted_bodies=False,
        require_valid_embedded=True,
    )
    parsed = parse_mdx_expression(text)
    if parsed.has_error:
        raise DrillThroughResolutionError(
            "DRILLTHROUGH slicer could not be parsed, so its member filters "
            "cannot be proven. The drill was not run."
        )

    # StrToMember and StrToSet are consumed as grouping coordinates only when
    # their owned string is one complete keyed member. A set with alternatives
    # cannot be represented by the drill owner's AND-style coordinate list.
    # Refuse it here rather than silently changing the selected population.
    for call in parsed.walk():
        if call.kind != "call" or call.name.casefold() not in (
            "strtomember", "strtoset",
        ):
            continue
        call_name = call.name.casefold()
        args = call.args()
        constrained = (
            len(args) == 2
            and len(args[1]) == 1
            and args[1][0].kind == "name"
            and args[1][0].name.casefold() == "constrained"
        )
        if (
            (len(args) != 1 and not constrained)
            or len(args[0]) != 1
            or args[0][0].kind != "string"
        ):
            if call_name == "strtomember":
                raise DrillThroughResolutionError(
                    "DRILLTHROUGH StrToMember slicers must contain one keyed member. "
                    "The drill was not run."
                )
            raise DrillThroughResolutionError(
                "DRILLTHROUGH StrToSet member-set drill selection is not "
                "supported unless it is one keyed member. The drill was not run."
            )
        body = args[0][0]
        body_start, body_end = body.start + 1, body.end - 1
        body_refs = [
            reference.node for reference in references
            if reference.node.start >= body_start and reference.node.end <= body_end
        ]
        if call_name == "strtomember":
            body_is_complete_member = (
                len(body_refs) == 1
                and body_refs[0].kind == "ref"
                and not text[body_start:body_refs[0].start].strip()
                and not text[body_refs[0].end:body_end].strip()
            )
        else:
            body_expression = parse_mdx_expression(text[body_start:body_end])
            body_nodes = body_expression.nodes
            if len(body_nodes) == 1 and body_nodes[0].kind == "set":
                body_nodes = body_nodes[0].items
            body_is_complete_member = (
                not body_expression.has_error
                and len(body_nodes) == 1
                and body_nodes[0].kind == "ref"
                and len(body_refs) == 1
                and body_refs[0].kind == "ref"
            )
        member_ref = body_refs[0] if body_is_complete_member else None
        body_is_one_keyed_member = (
            member_ref is not None
            and bool(member_ref.segments)
            and all(segment.kind in ("name", "key") for segment in member_ref.segments)
            and any(segment.kind == "key" for segment in member_ref.segments)
        )
        if not body_is_one_keyed_member:
            if call_name == "strtomember":
                raise DrillThroughResolutionError(
                    "DRILLTHROUGH StrToMember slicers must contain one complete "
                    "keyed member unique name. The drill was not run."
                )
            raise DrillThroughResolutionError(
                "DRILLTHROUGH StrToSet member-set drill selection is not "
                "supported unless it is one complete keyed member. "
                "The drill was not run."
            )

    for reference in references:
        runs.extend((names, [segment.text for segment in segments])
                    for names, segments in _key_segment_runs(reference.node.segments))
    return runs


def _ref_to_groupings(
    segments: tuple[MdxSegment, ...],
    dimensions: dict[str, Any],
    hierarchy_levels: dict[str, dict[str, str]],
) -> list[dict[str, Any]]:
    names = [segment.text for segment in segments if segment.kind == "name"]
    keys = [segment.text for segment in segments if segment.kind == "key"]
    if keys:
        return _keyed_ref_to_groupings(names, keys, dimensions, hierarchy_levels)
    return _member_parts_to_groupings(names, dimensions, hierarchy_levels)


def _member_parts_to_groupings(
    names: list[str],
    dim_names: dict[str, Any],
    hier_level_to_dim: dict[str, dict[str, str]],
) -> list[dict[str, Any]]:
    """Convert a caption-form member's name segments to grouping_level dicts.

    ``names`` are the segment texts of a reference with no ``&[key]`` segment
    (keyed references go to ``_keyed_ref_to_groupings``); the last name is
    the member value. A name that begins with ``&`` is a name like any other.
    """
    if len(names) < 2:
        return []
    # Bug-3622: ``[Measures].[X]`` is a measure context, not a grouping filter.
    # It is intentionally not turned into a filter and must never trip the
    # fail-loud guard below.
    if (names[0] or "").lower() == "measures":
        return []
    # Bug-8047 (XMLA/Excel surface of the grand-total drill): a caption-form
    # reference to the (All) member — ``[Dim].[Hier].[(All)]``,
    # ``[Dim].[All]`` and their case variants — is the grand-total
    # coordinate. It names EVERY member of the hierarchy, so the correct
    # drill filter on that dimension is NO filter at all. Treated as an
    # ordinary caption member it produced ``WHERE dim = '(All)'`` (zero
    # rows) or, when no dimension answered to the segment name, a
    # DrillThroughResolutionError SOAP fault — either way the grand-total
    # cell was undrillable, which is the whole point of drilling a total.
    #
    # Scoped to the CAPTION branch on purpose. A key-form reference
    # ``&[All]`` addresses a real data member whose key happens to be the
    # string "All"; dropping ITS filter would silently widen the drill and
    # return rows the user never asked for — precisely the failure mode
    # Bug-3622's fail-loud rule exists to prevent.
    #
    # sol review F-CR-01: the token alone is NOT enough to classify. The
    # synthetic (All) member sits ABOVE every level, so its unique name
    # never carries a LEVEL segment (``[Dim].[Hier].[All]``,
    # ``[Dim].[All]``). A reference that DOES name a level uses its
    # trailing token as a data caption. For example,
    # ``[geo].[geo].[Region].[All]`` names a region literally called
    # "All" and must keep ``region = 'All'``.
    #
    # sol recheck (Bug-8047 REOPENED): classifying on "does the leading
    # path resolve to a dimension column" instead of "does it name a
    # LEVEL" reopened the original defect for every PLAIN dimension — the
    # dominant model shape. A plain Tessallite dimension is one column
    # exposed as its own attribute hierarchy (``cube_model`` ORIGIN_
    # ATTRIBUTE), so its dimension and hierarchy names always coincide and
    # the gateway advertises ``[dname].[dname]``. ``hierarchy_defs`` holds
    # USER-DEFINED hierarchies only, so ``[dname].[dname].[All]`` resolved
    # through the plain-dimension name fallback, the skip did not fire,
    # and the grand-total drill was back to ``WHERE dname = 'All'`` —
    # zero rows.
    #
    # The signal is therefore the presence of a genuine LEVEL segment
    # (:func:`_has_level_segment`), which is structural and independent of
    # whether the leading path happens to answer to a dimension name.
    if is_all_member_token(names[-1]) and not _has_level_segment(
        names[:-1], dim_names, hier_level_to_dim,
    ):
        return []
    # Caption form: the last name segment is the member value.
    return _keyed_ref_to_groupings(names[:-1], [names[-1]], dim_names, hier_level_to_dim)


def _keyed_ref_to_groupings(
    names: list[str],
    keys: list[str],
    dim_names: dict[str, Any],
    hier_level_to_dim: dict[str, dict[str, str]],
) -> list[dict[str, Any]]:
    """Map a member reference (name path + ancestor-first key path) to filters.

    The deepest key filters the named level's dimension; each ancestor key
    filters its own level dimension (same contract as the WHERE-clause
    parsers in ``xmla_server``, B8 round-3 Bug-1049).
    """
    if not names or not keys:
        return []

    # Bug-3622: a ``[Measures]`` reference is a measure context, not a grouping
    # filter — skip it without tripping the fail-loud guard below.
    if (names[0] or "").lower() == "measures":
        return []

    columns = _keyed_ref_columns(names, keys, dim_names, hier_level_to_dim)
    if not columns:
        # Bug-3622: fail loud instead of silently dropping the filter. A
        # member ref that names a non-existent level/dimension previously
        # widened the drill (it ran WITHOUT this filter, returning over-broad
        # rows). Surface a fault naming the unresolved reference.
        ref_repr = ".".join(f"[{n}]" for n in names)
        if keys:
            ref_repr += "." + "".join(f"&[{k}]" for k in keys)
        raise DrillThroughResolutionError(
            f"DRILLTHROUGH member reference {ref_repr} could not be resolved "
            "to a model dimension or complete hierarchy path. The drill was not run "
            "to avoid returning unfiltered rows."
        )

    # Keep the selected level first for consumers that use it as the drill grain.
    pairs = list(zip(columns, keys))
    return [
        {"column": column, "value": _parse_value(key, dim_names[column].get("data_type"))}
        for column, key in pairs[-1:] + pairs[:-1]
    ]


def _keyed_ref_columns(names, keys, dim_names, hier_level_to_dim) -> list[str]:
    columns = []
    located = _named_hierarchy_level(names, keys, dim_names, hier_level_to_dim)
    hierarchy = names[-2] if len(names) >= 2 else names[0]
    if located is not None:
        hierarchy_name, level_index = located
        # Keep gaps in the level map so a missing ancestor cannot shift a key.
        if len(keys) == level_index + 1:
            columns = list(hier_level_to_dim[hierarchy_name].values())[:level_index + 1]
    elif len(keys) == 1 and (len(names) < 3 or hierarchy.lower() not in hier_level_to_dim):
        columns = [_resolve_dim_column(hierarchy, names[-1], dim_names, hier_level_to_dim)]
    return columns if len(columns) == len(keys) and all(column in dim_names for column in columns) else []


def _has_level_segment(
    names: list[str],
    dim_names: dict[str, Any],
    hier_level_to_dim: dict[str, dict[str, str]],
) -> bool:
    """Does a caption member's LEADING name path carry an explicit level segment?

    *names* is the member reference minus its trailing caption token, so the
    question is whether a real hierarchy LEVEL was named before that token.
    This is the one signal that separates the synthetic grand-total member —
    which sits above every level and therefore never names one — from a data
    member whose caption happens to be ``All`` (sol review F-CR-01 / the
    Bug-8047 reopen).

    Segment COUNT is the primary rule, because it holds regardless of whether
    the model's level map could be built:

    - ``[Hier]`` (one segment, from ``[Hier].[Member]``) — no level.
    - ``[Dim].[Hier].[Level]`` (three or more) — the third segment is a level.
    - Two segments are the ambiguous middle: ``[Dim].[Hier]`` when the member
      is ``[Dim].[Hier].[Member]``, or ``[Hier].[Level]`` when it is
      ``[Hier].[Level].[Member]``. Decided in this order, each test only ever
      turning the answer toward "level":

      1. The hierarchy's level map claims the second segment — a declared
         level, so a level was named.
      2. The two segments are IDENTICAL (``[country_code].[country_code]``).
         Every hierarchy unique name the gateway emits is ``[X].[X]`` (see
         ``mdschema._rows_hierarchies`` / ``_rows_members``), for plain
         dimensions and multi-level user hierarchies alike, so identical
         segments are the hierarchy bracket and no level was named.
      3. Otherwise the second segment counts as a level when it answers to a
         dimension name (``[geo].[City]``). That form can only reach here from
         a client using the ``[Hier].[Level].[Member]`` shorthand, and the
         check keeps the answer stable even when ``_build_hier_level_to_dim``
         dropped the hierarchy for an unmatched key attribute.

    Erring toward "there IS a level" is the non-widening direction: it keeps a
    filter rather than dropping one.
    """
    if len(names) < 2:
        return False
    if len(names) >= 3:
        return True
    if _resolve_level_dim(names[0], names[1], hier_level_to_dim) is not None:
        return True
    first = (names[0] or "").strip().lower()
    second = (names[1] or "").strip().lower()
    if not second or second == first:
        return False
    return second in {k.lower() for k in dim_names}


def _resolve_level_dim(
    hier_name: str,
    level_name: str,
    hier_level_to_dim: dict[str, dict[str, str]],
) -> str | None:
    """Resolve a (hierarchy, level) pair strictly via the level map."""
    by_level = hier_level_to_dim.get((hier_name or "").lower(), {})
    return by_level.get((level_name or "").lower())


def _parse_value(raw: Any, data_type: str | None = None) -> Any:
    """Decode typed source keys into exact JSON carriers, then handle legacy keys.

    Bug-6662: the previous implementation blindly coerced every numeric-looking
    string, so zero-padded keys ('007' -> 7) and scientific-notation strings
    ('1e5' -> 100000.0) became different values, producing wrong/empty
    drill-through results. Now we coerce only when ``str(int(raw)) == raw``
    (or float equivalent), which guarantees no leading zeros are dropped and
    no scientific notation is reinterpreted.

    Numeric coercion is preserved for legitimately numeric keys (year=2025,
    month=4) because BigQuery does NOT implicitly coerce STRING to INT64
    in comparisons -- ``WHERE year = '2025'`` fails against an INT64 column.
    The lossless round-trip check preserves type fidelity for clean integers
    while protecting text-typed keys from corruption.
    """
    decoded = decode_member_key_token(raw) if isinstance(raw, str) else raw
    if (decoded is JSON_NULL_MEMBER or isinstance(decoded, (dict, list))
            or (str(data_type or "").casefold() == "jsonb" and decoded is not None)):
        return serialize_jsonb_value(decoded)
    if not isinstance(decoded, str) or decoded != raw:
        return jsonable_encoder(decoded, custom_encoder={Decimal: str})
    if is_text(data_type):
        return decoded
    try:
        i = int(raw)
        if str(i) == raw:
            return i
    except ValueError:
        pass
    try:
        f = float(raw)
        if str(f) == raw:
            return f
    except ValueError:
        pass
    return raw


# ---------------------------------------------------------------------------
# Column augmentation
# ---------------------------------------------------------------------------

def _augment_hierarchy_columns(
    columns: list[str],
    rows: list[dict[str, Any]],
    hierarchy_path: list[dict[str, Any]],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Add upper hierarchy level columns to the result.

    The hierarchy_path from drill-through response contains entries like:
    ``{"level_name": "Year", "dimension_name": "year", "value": 2025}``

    For each path entry whose dimension_name is NOT already in the result
    columns, prepend it and fill the value in every row.
    """
    if not hierarchy_path:
        return columns, rows

    extra_cols: list[tuple[str, Any]] = []
    col_set = set(columns)
    for entry in hierarchy_path:
        dim_name = entry.get("dimension_name", "")
        if dim_name and dim_name not in col_set:
            extra_cols.append((dim_name, entry.get("value")))

    if not extra_cols:
        return columns, rows

    new_columns = [c for c, _ in extra_cols] + columns
    new_rows = []
    for row in rows:
        new_row = dict(row)
        for col, val in extra_cols:
            new_row[col] = val
        new_rows.append(new_row)

    return new_columns, new_rows


# ---------------------------------------------------------------------------
# Step down or detail rows
# ---------------------------------------------------------------------------

def _step_down_hierarchy(steppable_hierarchy_ids: list[str]) -> str | None:
    """The hierarchy a DRILLTHROUGH steps down, or None for detail rows.

    The single decision point of the rule. ``steppable_hierarchy_ids`` are the
    hierarchies that have a member in the cell's tuple at a level with a level
    below it. Exactly one: step it down. None: there is nothing to step down.
    Two or more: the cell does not say which one the user means, and none is
    picked by name, alphabetical order or position, so the detail rows are
    returned.
    """
    if len(steppable_hierarchy_ids) == 1:
        return steppable_hierarchy_ids[0]
    return None


def _several_hierarchies_notice(
    steppable_hierarchy_ids: list[str], hierarchy_defs: list[dict[str, Any]],
) -> str | None:
    """What the user is told when ``_step_down_hierarchy`` returns detail rows
    because the cell is on two or more hierarchies that could be stepped down.

    Carried in the result's warnings (the XMLA ``Messages`` block of the
    rowset), the channel the "rows trimmed" notice already uses. None when the
    rule made no such choice.
    """
    if len(steppable_hierarchy_ids) < 2:
        return None
    names = {
        str(hierarchy.get("id")): str(hierarchy.get("name") or "")
        for hierarchy in hierarchy_defs
    }
    listed = ", ".join(sorted(names.get(i, "") for i in steppable_hierarchy_ids))
    return (
        f"This cell is on more than one hierarchy ({listed}), so its detail "
        "rows are shown. To see the next level of one hierarchy, use a cell "
        "that is on that hierarchy only."
    )


def _hierarchies_with_a_level_below(
    parsed: ParsedMDX,
    dimensions_meta: list[dict[str, Any]],
    hierarchy_defs: list[dict[str, Any]],
) -> list[str]:
    """Ids of the hierarchies the cell's tuple names a member of, at a level
    that has a level below it.

    Read from the statement's own tuple (its WHERE and axes), where each
    member names its hierarchy; a report filter or slicer (a subselect)
    restricts the rows but is not part of the cell. The (All) member sits
    above every level and is not a member of a level. A plain attribute is
    not a hierarchy. Levels are the ones published as dimensions, in the
    hierarchy's own order, the same levels the query router steps through.
    """
    if parsed.has_error:
        return []
    dimensions = {dimension.get("name", ""): dimension for dimension in dimensions_meta}
    level_dims = _build_hier_level_to_dim(hierarchy_defs, dimensions)
    ids_by_name = {
        (hierarchy.get("name") or "").lower(): str(hierarchy["id"])
        for hierarchy in hierarchy_defs
        if hierarchy.get("id")
    }
    steppable: list[str] = []
    for text in (parsed.where_text, parsed.axis_expr("ROWS"), parsed.axis_expr("COLUMNS")):
        if not (text or "").strip():
            continue
        for reference in expression_references(text):
            segments = reference.node.segments
            if segments and segments[0].text.casefold() == "measures":
                continue
            located = _named_hierarchy_level(
                [segment.text for segment in segments if segment.kind == "name"],
                [segment.text for segment in segments if segment.kind == "key"],
                dimensions, level_dims,
            )
            if located is None:
                continue
            hierarchy_name, level_index = located
            hierarchy_id = ids_by_name.get(hierarchy_name)
            if (
                hierarchy_id is not None
                and level_index < len(level_dims[hierarchy_name]) - 1
                and list(level_dims[hierarchy_name].values())[level_index + 1]
                and hierarchy_id not in steppable
            ):
                steppable.append(hierarchy_id)
    return steppable


def _named_hierarchy_level(
    names: list[str],
    keys: list[str],
    dim_names: dict[str, Any],
    hier_level_to_dim: dict[str, dict[str, str]],
) -> tuple[str, int] | None:
    """The hierarchy and the level position a member reference names, or None
    when it is not a member of a hierarchy level.

    Accepts an explicit level (``[Dim].[Hier].[Level].&[k]`` or its caption
    form), or a composite key path from the hierarchy's first level
    (``[Dim].[Hier].&[k0]&[k1]``).
    """
    if not keys:
        # Caption form: the last name is the member; (All) is above the levels.
        if len(names) < 2 or (
            is_all_member_token(names[-1])
            and not _has_level_segment(names[:-1], dim_names, hier_level_to_dim)
        ):
            return None
        keys, names = [names[-1]], names[:-1]
    if not names:
        return None
    level_name = (names[-1] or "").lower()
    if len(names) >= 2:
        hierarchy_name = names[-2].lower()
        if hierarchy_name not in hier_level_to_dim:
            hierarchy_name = names[0].lower()
        levels = hier_level_to_dim.get(hierarchy_name, {})
        if level_name in levels:
            return hierarchy_name, list(levels).index(level_name)
    if len(names) <= 2 and len(keys) > 1:
        levels = hier_level_to_dim.get(level_name)
        if levels and len(keys) <= len(levels):
            return level_name, len(keys) - 1
    return None


# ---------------------------------------------------------------------------
# Router client wrapper
# ---------------------------------------------------------------------------

async def _fetch_drill_through(
    *,
    measure_id: str,
    grouping_levels: list[dict[str, Any]],
    jwt_token: str,
    hierarchy_id: str | None,
    limit: int | None,
    persona_id: str | None,
    cursor: str | None = None,
    session_vars: dict[str, str] | None = None,
    tenant_slug: str | None = None,
    grouping_alternatives: list[list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """The next level of ``hierarchy_id`` under the cell, or, with no
    hierarchy to step down, the detail rows behind the cell."""
    return await execute_drill_through(
        measure_id=measure_id,
        grouping_levels=grouping_levels,
        jwt_token=jwt_token,
        **({"hierarchy_id": hierarchy_id} if hierarchy_id else {"detail_rows": True}),
        limit=limit,
        persona_id=persona_id,
        cursor=cursor,
        session_vars=session_vars,
        tenant_slug=tenant_slug,
        **({"grouping_alternatives": grouping_alternatives} if grouping_alternatives else {}),
    )


# ---------------------------------------------------------------------------
# XML helpers
# ---------------------------------------------------------------------------

def _xe(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _xml_safe_name(name: str) -> str:
    """Ensure a column name is safe for use as an XML element name."""
    safe = re.sub(r"[^A-Za-z0-9_.]", "_", name)
    if safe and safe[0].isdigit():
        safe = "_" + safe
    return safe or "_col"
