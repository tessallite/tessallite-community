"""MDX statement parsing and measure dependency interpretation."""
from __future__ import annotations

from src.dax.ts_mdx_parser import (
    MDXParserUnavailableError,
    ParsedMDX,
    expression_references,
    parse_mdx as parse_mdx_statement,
    parse_mdx_expression,
    strip_mdx_literals_and_comments,
)


def _mdx_strip_literals_and_comments(mdx: str, *, comments_only: bool = False) -> str:
    """Compatibility wrapper for parser-owned MDX lexical normalization."""
    return strip_mdx_literals_and_comments(mdx, comments_only=comments_only)


_MDX_PARSER_UNAVAILABLE = (
    "XMLA Execute requires the structured MDX parser, but its "
    "dependencies are not available. The statement was refused rather "
    "than interpreted by a fallback translator. Install tree_sitter and "
    "ensure the MDX grammar can be built."
)


_INFO_MEASURES = {
    "_info_last_refreshed": "last_refreshed_at",
    "_info_source_system": "source_system",
    "_info_owner": "owner",
    "_info_data_refreshed": "data_refreshed_at",
}


_INFO_DISPLAY_TO_INTERNAL: dict[str, str] = {
    "last refreshed": "_info_last_refreshed",
    "source system": "_info_source_system",
    "owner": "_info_owner",
    "data refreshed": "_info_data_refreshed",
}


def _mdx_measure_member_name(member_name: str) -> str:
    """Return the member name for a parser-recognized Measures unique name."""
    parsed = parse_mdx_expression(member_name or "")
    ref = next((node for node in parsed.nodes if node.kind == "ref"), None)
    if parsed.has_error or ref is None or len(ref.segments) < 2:
        return ""
    namespace, name = ref.segments[:2]
    if (
        namespace.kind not in {"name", "ident"}
        or namespace.text.casefold() != "measures"
        or name.kind not in {"name", "ident"}
    ):
        return ""
    return name.text


def _mdx_declared_calc_measures(mdx: str) -> dict[str, str]:
    """Map parsed ``WITH MEMBER [Measures].X`` names to their source bodies.

    Body slices keep the existing caller contract, including the ``AS`` token,
    member properties, and whitespace through the next parsed declaration.
    """
    parsed = parse_mdx_statement(mdx or "")
    if parsed.with_clause_has_error:
        return {}
    declarations = sorted(
        (*parsed.with_members, *parsed.incomplete_with_members),
        key=lambda member: member.span[0],
    )
    definitions = sorted(
        (span[0], span[1])
        for span in (
            *(member.span for member in declarations),
            *(named_set.span for named_set in parsed.with_sets),
        )
        if span[0] >= 0
    )
    statement_end = parsed.select_statement_span[0]
    if statement_end < 0:
        statement_end = parsed.with_clause_span[1]
    out: dict[str, str] = {}
    for member in declarations:
        if (
            member in parsed.incomplete_with_members
            and member.expression_span != (-1, -1)
        ):
            continue
        name = _mdx_measure_member_name(member.name)
        start, _ = member.span
        name_start, name_end = member.name_span
        if not name or name_end < 0:
            continue
        next_start = next(
            (candidate for candidate, _ in definitions if candidate > start),
            statement_end,
        )
        end = min(next_start, statement_end) if statement_end >= 0 else next_start
        out[name] = mdx[name_end:end]
    return out


_MDX_MEASURES_NAMESPACE_FUNCTIONS = frozenset({
    "addcalculatedmembers", "allmembers", "caption", "children", "count",
    "currentmember", "defaultmember", "dimension", "firstchild", "firstsibling",
    "hierarchy", "item", "lag", "lastchild", "lastsibling", "lead", "level",
    "levels", "members", "name", "nextmember", "ordinal", "parent",
    "prevmember", "properties", "siblings", "uniquename", "value",
})


def _mdx_measure_refs_any_form(text: str) -> list[str]:
    """Measure names referenced in *text*, in EITHER bracket spelling.

    Bug-8721 (L18): references come from the MDX parser, so a name inside a
    caption, a double-quoted literal or a comment is not a reference; the MDX
    inside a single-quoted calculated-member body is read.

    The statement parser accepts both declaration spellings; a bracket-only
    reader here was an asymmetry inside :func:`_sql_measure_set` and was a
    silent-blank defect (deep-review R3 finding
    1): a member DECLARED with brackets whose input is referenced BARE was
    correctly dropped from SQL resolution, and its input was then never added
    back — so the detail SQL projected no measure at all and the pivot rendered
    every cell blank with a 200 and no fault. Producer and consumer must
    recognise the same syntax.

    A BARE token is rejected when it is a known Measures-namespace function or
    property, or when it is immediately applied as a call (``name(``) — see
    ``_MDX_MEASURES_NAMESPACE_FUNCTIONS`` (R4 finding 1).

    This function's output drives a fail-closed SQL projection.
    """
    out: list[str] = []
    seen: set[str] = set()
    for ref in expression_references(text or ""):
        segs = ref.node.segments
        if (
            ref.node.kind != "ref" or len(segs) < 2
            or segs[0].kind != "name" or segs[0].text.lower() != "measures"
        ):
            continue
        if segs[1].kind == "ident":
            if segs[1].text.lower() in _MDX_MEASURES_NAMESPACE_FUNCTIONS or ref.applied:
                continue
        elif segs[1].kind != "name":
            continue
        name = segs[1].text.strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out


def _non_sql_measure_test(constant_measure_names: set[str] | None):
    """Test for a Measures member that is not a model measure the source is
    asked for: an Info/trust measure or a KPI goal/status constant."""
    const_lower = {c.lower() for c in (constant_measure_names or set())}

    def _is_non_sql(name: str) -> bool:
        low = name.lower()
        return (
            low in _INFO_MEASURES
            or low in _INFO_DISPLAY_TO_INTERNAL
            or low in const_lower
        )

    return _is_non_sql


def _sql_measure_set(
    statement: str,
    axis_and_where_text: str,
    *,
    constant_measure_names: set[str] | None = None,
    include_calculated: bool = False,
) -> list[str]:
    """THE measure set the SQL projection must resolve for *statement*.

    Bug-8751 review finding 1. Two places derive "which measures does this
    statement need from the source": ``_mdx_to_sql`` (the detail SQL) and the
    subtotal GRAIN queries. They must agree. One helper, two callers.

    The set is: measures referenced on the axes / in the slicer, MINUS the three
    kinds of member that are not SQL columns (Info/trust measures — Bug-6887;
    KPI goal/status constants — Bug-6888; and the statement's own WITH-declared
    calculated members — Bug-8751), PLUS the real measures those calculated
    members need as INPUTS.

    Input measures are collected only from calculated members actually placed on
    an axis or in the slicer, followed transitively through chained members. A
    member the client declared but never used contributes nothing — projecting
    its inputs would cost a needless source aggregate and could fault the pivot
    on an unrelated LNE-companion rule.

    A referenced input the persona cannot see is deliberately LEFT in the set so
    it fails loud under its OWN name (Bug-1067), rather than being silently
    dropped.

    ``include_calculated`` also returns the reachable calculated members, so
    peer-query admission uses this same dependency closure even for ordinal
    Rank, which has no SQL input measure.
    """
    _is_non_sql = _non_sql_measure_test(constant_measure_names)
    measures = [
        m for m in _mdx_measure_refs_any_form(axis_and_where_text)
        if not _is_non_sql(m)
    ]
    declared = _mdx_declared_calc_measures(statement)
    if not declared:
        return measures

    from src.dax.mdx_calc_members import calculation_measure_dependencies

    measures, reachable = calculation_measure_dependencies(declared, measures)
    measures = [name for name in measures if not _is_non_sql(name)]
    if include_calculated:
        measures.extend(reachable)
    return measures


def _apply_mathematical_routes(statement: str, calc_members: list) -> list:
    from src.dax.mdx_calc_members import _is_workbook_measure

    routed = {calc.name.casefold(): calc for calc in _routed_mathematical_members(statement, calc_members)}
    return [
        routed.get(calc.name.casefold(), calc) if _is_workbook_measure(calc) else calc
        for calc in calc_members
        if calc.calc_type != "governed_math" or calc.name.casefold() in routed
    ]


def _routed_mathematical_members(statement: str, calc_members: list):
    from dataclasses import replace

    parsed = _parse_mdx_without_comments(statement)
    text = " ".join(axis.raw_expr for axis in parsed.axes) + " " + parsed.where_text
    required = {name.casefold() for name in _sql_measure_set(statement, text, include_calculated=True)}
    from src.dax.mdx_calc_members import _is_workbook_measure

    by_name = {calc.name.casefold(): calc for calc in calc_members if _is_workbook_measure(calc)}
    routed = []
    visited = set()

    def visit(calc):
        key = calc.name.casefold()
        if key in visited:
            return
        visited.add(key)
        for name in _mdx_measure_refs_any_form(calc.expression):
            dependency = by_name.get(name.casefold())
            if dependency is not None:
                if dependency.calc_type not in {"arithmetic", "governed_math"}:
                    raise ValueError("A mathematical member requires scalar model or calculated-measure operands.")
                visit(dependency)
        routed.append(replace(calc, calc_type="governed_math"))

    for calc in calc_members:
        if calc.calc_type == "governed_math" and calc.name.casefold() in required:
            visit(calc)
    return routed


def _parse_mdx_without_comments(mdx: str) -> ParsedMDX:
    """Parse *mdx* with its comments blanked (same length).

    SSAS block comments nest (Bug-6612), which the grammar's comment token
    cannot express; the nesting-aware scanner blanks them first, as the Execute
    path does before admission.
    """
    try:
        return parse_mdx_statement(_mdx_strip_literals_and_comments(mdx, comments_only=True))
    except MDXParserUnavailableError as exc:
        raise ValueError(_MDX_PARSER_UNAVAILABLE) from exc


def _mdx_parsed_axis(mdx: str, axis_num: int):
    """The parsed ``AxisDef`` for axis 0 (COLUMNS) or 1 (ROWS), or None.

    A statement the parser cannot read (or DAX) has no readable axes.
    """
    parsed = _parse_mdx_without_comments(mdx)
    if parsed.has_error:
        return None
    alias = {"COLUMNS": 0, "0": 0, "ROWS": 1, "1": 1}
    for axis in parsed.axes:
        if alias.get(axis.axis_name.upper()) == axis_num:
            return axis
    return None
