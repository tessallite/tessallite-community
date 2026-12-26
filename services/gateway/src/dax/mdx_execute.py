"""
MDDataSet response builder for XMLA Execute requests.

Builds properly formatted MDDataSet XML that MSOLAP/Excel can parse.
"""
from __future__ import annotations

from src.dax.mdx_statement import _mdx_strip_literals_and_comments as _mdx_strip_literals_and_comments
from src.dax.mdx_statement_sets import member_identity
from src.dax.kpi_member_functions import _escape_mdx_bracket
from src.dax.kpi_member_functions import resolve_kpi_property_expr as resolve_kpi_property_expr
from src.dax.cube_model import (
    _normalize_cube_timestamp, internal_hierarchy_unique_name_for, schema_update_stamp, wire_hierarchy_map,
)

import logging
import math
from decimal import Decimal, InvalidOperation
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from itertools import chain, product
from typing import TYPE_CHECKING, Any

from shared.config.bootstrap import system_snapshot_get
from shared.typed_member_ref import JSON_NULL_MEMBER
from shared.schemas.measure_formats import format_token_to_mdx
from shared.semantic.kpi_formatter import KpiPresentation, format_spreadsheet_number
from shared.semantic.hierarchy_resolver import effective_member_caption
from src.dax.ts_mdx_parser import (
    MdxNode,
    decode_mdx_string,
    expression_references,
    parse_mdx,
    parse_mdx_expression,
    parse_mdx_calc_expression,
    with_member_diagnostic_hints,
)
from src.dax.mdx_member_metadata import build_member_metadata_resolver
from src.dax.mdx_calc_members import (
    _is_workbook_measure,
    _measure_member_names,
    aggregate_group_paths,
    BLANK_MEMBER,
    calc_matches_group_ref,
    calculation_operand_dependencies,
    evaluate_calc_members,
    parse_calc_members,
    row_calc_group_key,
    row_member_key,
    selected_aggregate_axis_members,
)
from src.dax.mdx_group_placement import group_axis_order
from src.dax.mdx_set_functions import written_member_caption, written_member_sets, written_points
from src.dax.member_uname import (
    CalculatedGroupKey,
    MEASURES_LEVEL_UNIQUE_NAME,
    canonical_member_uname,
    data_member_name,
    is_all_member_token,
    member_key_paths_equal,
    member_key_identity,
    member_uname_has_typed_key,
    member_uname_typed_key_mask,
    parse_member_uname,
    resolve_legacy_member_key_path,
    synthetic_all_member_metadata,
    synthetic_all_member_uname,
    unescape_member_key,
)

if TYPE_CHECKING:
    from src.dax.subtotal_engine import DrilldownMemberPlan

logger = logging.getLogger(__name__)

# Bug-6659: the companion result column that carries a dimension member's CAPTION
# alongside its key. The query-router (the owner, Bug-8285) projects it under this
# alias for a dimension that keys a hierarchy level with a declared display
# attribute (owner decision 2026-10-01, Bug-10627); a flat dimension never gets
# one. The Execute axis builder reads it to emit UName=key, Caption=caption.
# Producer and consumer MUST use this one helper so the alias matches end to end.
_MEMBER_CAPTION_SUFFIX = "__caption"


def normalize_declared_member_rows(columns: list[str], rows: list[dict[str, Any]],
                                  dimensions_meta: list[dict[str, Any]] | None,
                                  axis_aliases: dict[str, str] | None = None) -> list[dict[str, Any]]:
    # Restore raw transport keys once, before any identity or cell lookup.
    from shared.typed_member_ref import decode_member_source_value

    types = {str(item["name"]).casefold(): item.get("data_type")
             for item in (dimensions_meta or []) if item.get("name")}
    types.update({alias.casefold(): types[source.casefold()]
                  for alias, source in (axis_aliases or {}).items()
                  if source.casefold() in types})
    decode_columns = {name: types[name.casefold()] for name in columns
                      if name.casefold() in types}
    if not decode_columns:
        return rows
    return [{key: decode_member_source_value(value, decode_columns[key]) if key in decode_columns else value
             for key, value in row.items()} for row in rows]


def caption_companion_columns(
    columns: list[str],
    caption_columns: dict[str, str] | None = None,
) -> dict[str, str]:
    """Bug-10627/Bug-10652: ``{key column: caption companion column}`` in a router result.

    The router alone decides which dimensions carry a caption and says so in
    ``ExecuteResponse.caption_columns``; the gateway follows that declaration
    (``caption_columns``) and never infers a caption from a ``__caption`` name
    suffix (a measure may be named ``product__caption``). Only pairs whose
    caption column is present in ``columns`` are returned.
    """
    present = set(columns)
    return {
        key: col
        for key, col in (caption_columns or {}).items()
        if key and col in present
    }


def classify_result_columns(
    columns: list[str],
    rows: list[dict[str, Any]],
    measures_meta: list[dict[str, Any]] | None,
    dimensions_meta: list[dict[str, Any]] | None,
    caption_columns: dict[str, str] | None = None,
    axis_aliases: dict[str, str] | None = None,
    hierarchy_defs: list[dict[str, Any]] | None = None,
    calculated_measures: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Split router result columns into ``(dim_cols, measure_cols)``.

    Bug-7843: the single classifier for the Execute evaluator AND the
    denominator re-query planner. When they disagreed (a column outside the
    model's dimension names, e.g. a hierarchy-level alias, was a dimension to
    one and not the other), planned partition keys missed the evaluator's keys
    and "% of parent" cells rendered blank.

    Subtotal markers and display-caption companion columns are neither. Every
    other result column must be declared as a measure, dimension, or dimension
    alias; row values do not determine a column's semantic role.
    """
    from src.dax.subtotal_engine import SUBTOTAL_GRAIN_KEY, SUBTOTAL_LEVEL_KEY

    measure_names = {m.get("name", "") for m in (measures_meta or [])}
    measure_names.update(calculated_measures or [])
    dim_names: set[str] = set()
    skip = {SUBTOTAL_LEVEL_KEY, SUBTOTAL_GRAIN_KEY}
    for d in dimensions_meta or []:
        dim_names.add(d.get("name", ""))
    if hierarchy_defs:
        from shared.semantic.hierarchy_resolver import resolve_hierarchy_dimension_map

        declared, _, _ = resolve_hierarchy_dimension_map(
            list(dimensions_meta or []), hierarchy_defs,
        )
        dim_names.update(declared)
    declared_dim_names = {name.casefold() for name in dim_names if name}
    alias_dim_names = {
        alias.casefold()
        for alias, source in (axis_aliases or {}).items()
        if source.casefold() in declared_dim_names
    }
    skip.update(caption_companion_columns(columns, caption_columns).values())
    dim_cols: list[str] = []
    measure_cols: list[str] = []
    for col in columns:
        if col in skip:
            continue
        if col in measure_names:
            measure_cols.append(col)
        elif col in dim_names or col.casefold() in alias_dim_names:
            dim_cols.append(col)
        else:
            raise ValueError(
                f"Result column {col!r} has no declared result role"
            )
    return dim_cols, measure_cols


def _member_caption_col(dim_name: str) -> str:
    """Return the companion caption-column alias for a dimension (Bug-6659)."""
    return f"{dim_name}{_MEMBER_CAPTION_SUFFIX}"


def _unique_member_values(values):
    """Stable de-duplication using the canonical typed source-key identity."""
    seen = set()
    out = []
    for value in values:
        identity = member_key_identity(value)
        if identity not in seen:
            seen.add(identity)
            out.append(value)
    return out


def _normalize_member_captions(
    members: list[dict[str, Any]],
    measure_caption_map: dict[str, str],
    member_caption_lookup: dict[str, Any],
) -> None:
    """Rewrite Execute axis captions to the field-list friendly labels (F-002-05).

    - Measure members (``hierarchy == "[Measures]"``): caption <- display_name
      (Bug-6657). The UName (and parallel ``name``) keep the internal measure
      name; cell resolution MUST read that, not caption (F-002-01 / F-103-01).
    - Dimension members: caption <- the declared display value for the full
      canonical UName, including the hierarchy, level and ancestor keys.
      Missing captions leave the member's existing row-attached caption.
    """
    for m in members:
        hier = m.get("hierarchy", "")
        if hier == "[Measures]":
            # Map key is the internal name (UName / parallel ``name``). Caption
            # is rewritten for the axis label only (Bug-6657); cell lookup
            # must not use the rewritten caption (F-002-01 / F-103-01).
            internal = m.get("name") or m.get("caption")
            if internal and internal in measure_caption_map:
                m["caption"] = measure_caption_map[internal]
            continue
        if isinstance(m.get("key"), CalculatedGroupKey):
            continue
        # One resolver supports both the row's canonical identity (which
        # distinguishes a repeated key under different parents) and the
        # declared per-dimension key map used for ordinary single-level members.
        caption = member_caption_lookup.get(m.get("uname", ""))
        if caption is None:
            lname = str(m.get("lname") or "")
            level_match = re.search(r'\.\[((?:[^\]]|\]\])+)\]\s*$', lname)
            dimension = level_match.group(1).replace("]]", "]") if level_match else ""
            by_key = member_caption_lookup.get(dimension)
            key = m.get("key", m.get("caption"))
            if isinstance(by_key, dict) and key is not None:
                caption = by_key.get(member_key_identity(key))
        if caption is not None:
            m["caption"] = effective_member_caption(caption, m.get("key", m.get("caption")))


def _internal_measure_name(member: dict[str, Any]) -> str:
    """SQL-column / format_map key for a Measures axis member (F-002-01).

    After Bug-6657, ``caption`` is the field-list display_name and is an axis
    label only. Cell lookup stays on the internal name stored in UName
    (``[Measures].[base_amount]``) or the parallel ``name`` field. Never use
    caption as a result-column key — that is how live pivots emitted
    ``xsi:nil`` while JDBC/SPA returned numbers (F-103-01 / Bug-9232).
    """
    uname = str(member.get("uname") or "")
    names = _extract_measure_names(uname)
    if names:
        return names[0]
    explicit = member.get("name")
    if explicit:
        return str(explicit)
    return ""




def _escape_xml(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


# XMLA reports a cell whose value could not be produced as an ``Error``
# element in place of the value (MDDataSet ``Cell``). The code is the generic
# failure HRESULT (E_FAIL); the description carries the reason.
_CELL_ERROR_CODE = 2147500037


@dataclass(frozen=True)
class CellError:
    """A cell that has no value, with the reason the client is told (Bug-10966).

    Held as a row value in place of the number. The statement still succeeds;
    only this cell reports the reason.
    """

    description: str


def _cell_error_xml(ordinal: int, error: CellError) -> str:
    return (
        f'<Cell CellOrdinal="{ordinal}"><Value><Error>'
        f'<ErrorCode>{_CELL_ERROR_CODE}</ErrorCode>'
        f'<Description>{_escape_xml(error.description)}</Description>'
        f'</Error></Value></Cell>'
    )


def _claim_cell(emitted: dict[int, Any], ordinal: int, value: Any, measure: str) -> bool:
    """Record the value written at *ordinal*; ``False`` for an identical repeat.

    Two rows can reach one cell only through duplicate coordinates upstream.
    The same value is written once; two different values have no correct
    answer, so the statement is refused rather than showing either one.
    """
    if ordinal not in emitted:
        emitted[ordinal] = value
        return True
    previous = emitted[ordinal]
    numbers = [
        item for item in (previous, value)
        if isinstance(item, (int, float, Decimal)) and not isinstance(item, bool)
    ]
    if len(numbers) == 2:
        left, right = Decimal(str(previous)), Decimal(str(value))
        same = left == right or (left.is_nan() and right.is_nan())
    else:
        same = type(previous) is type(value) and previous == value
    if same:
        return False
    raise ValueError(
        f"Two different values were computed for one cell of the measure '{measure}'."
    )


def _single_cell_value(rows: list[dict[str, Any]], measure: str) -> Any:
    """The one non-empty value *rows* sharing a coordinate hold for *measure*."""
    emitted: dict[int, Any] = {}
    for row in rows:
        value = row.get(measure)
        if value is not None:
            _claim_cell(emitted, 0, value, measure)
    return emitted.get(0)


def _with_cell_errors(
    rows: list[dict[str, Any]],
    cell_errors: dict[str, str],
    calc_members: list[Any],
) -> list[dict[str, Any]]:
    """*rows* with a :class:`CellError` in every cell of the named measures.

    ``cell_errors`` maps a measure to the reason it has no value anywhere in
    this result. A calculated member that reads such a measure, directly or
    through another calculated member, has no value either and reports the
    same reason.
    """
    reasons = dict(cell_errors)
    lowered = {name.casefold(): reason for name, reason in reasons.items()}
    changed = True
    while changed:
        changed = False
        for calc in calc_members:
            if calc.name.casefold() in lowered:
                continue
            for operand in _measure_member_names(calc.expression):
                reason = lowered.get(operand.casefold())
                if reason is not None:
                    reasons[calc.name] = lowered[calc.name.casefold()] = reason
                    changed = True
                    break
    errors = {name: CellError(reason) for name, reason in reasons.items()}
    return [{**row, **errors} for row in rows]


def _cell_value_types(measures_meta: list[dict[str, Any]] | None) -> dict[str, str]:
    """Measure name -> OLE DB DATA_TYPE its cells carry (Bug-12135).

    The same rule ``MDSCHEMA_MEASURES`` advertises (``mdschema.measure_data_type``),
    so a cell's wire type always matches the measure's declared type.
    """
    from src.dax.xmla_types import measure_data_type

    return {
        str(m.get("name")): measure_data_type(m)
        for m in measures_meta or []
        if m.get("name")
    }


_INT64_MIN, _INT64_MAX = -(2 ** 63), 2 ** 63 - 1


class NumericCellTypeError(ValueError):
    """A returned number cannot be represented by its advertised XMLA type."""


def _numeric_value_xml(val: Any, data_type: str | None) -> tuple[str, Any]:
    """Emit the declared wire type and pass its value to the display formatter."""
    from src.dax.xmla_types import MEASURE_DATA_TYPE_BIGINT, MEASURE_DATA_TYPE_CURRENCY, currency_value

    if data_type == "130":
        return f'<Value xsi:type="xsd:string">{_escape_xml(str(val))}</Value>', val
    if data_type == MEASURE_DATA_TYPE_CURRENCY:
        try:
            exact = currency_value(val)
        except ValueError as exc:
            raise NumericCellTypeError(str(exc)) from exc
        return f'<Value xsi:type="xsd:decimal">{exact:f}</Value>', exact
    if data_type == MEASURE_DATA_TYPE_BIGINT:
        try:
            exact = val if isinstance(val, int) and not isinstance(val, bool) else Decimal(str(val))
        except (InvalidOperation, ValueError):
            exact = None
        if isinstance(exact, Decimal) and exact.is_finite() and exact == exact.to_integral_value():
            exact = int(exact)
        if isinstance(exact, int) and _INT64_MIN <= exact <= _INT64_MAX:
            return f'<Value xsi:type="xsd:long">{exact}</Value>', exact
        raise NumericCellTypeError("BigInt cell value must be a signed 64-bit whole number.")
    fval = float(val)
    return f'<Value xsi:type="xsd:double">{_xml_double_lexical(fval)}</Value>', fval


def _xml_double_lexical(value: Any) -> str:
    """Return the XML Schema lexical form of a double, including non-finite values."""
    number = float(value)
    if math.isnan(number):
        return "NaN"
    if math.isinf(number):
        return "INF" if number > 0 else "-INF"
    return str(value)


def _cell_format_map(
    measures_meta: list[dict[str, Any]] | None,
    calc_format_map: dict[str, str] | None,
) -> dict[str, str | KpiPresentation]:
    """Measure name -> presentation for a cell set's FormatString and FmtValue.

    Bug-5432: each measure's format TOKEN is translated to a FORMAT_STRING.
    Bug-7189 / Bug-6660: a money measure uses the model's currency (stamped on
    the measure metadata as ``display_currency``), and so does a client
    calculated member declared with the named ``Currency`` format.
    """
    currency: str | None = None
    format_map: dict[str, str | KpiPresentation] = {}
    for m in measures_meta or []:
        currency = currency or m.get("display_currency")
        fmt = m.get("kpi_presentation") or format_token_to_mdx(m.get("format"), m.get("display_currency"))
        if fmt:
            format_map[m.get("name", "")] = fmt
    for name, fmt in (calc_format_map or {}).items():
        if isinstance(fmt, str) and fmt.strip().lower() == "currency":
            fmt = format_token_to_mdx("currency", currency)
        format_map[name] = fmt
    return format_map


def _cell_presentation_xml(value: Any, presentation: str | KpiPresentation | None) -> str:
    if isinstance(presentation, KpiPresentation):
        display = presentation.render(value)
        pattern = presentation.spreadsheet_format(value)
    else:
        display = _format_cell_value(value, presentation)
        pattern = presentation
    xml = f"<FmtValue>{_escape_xml(display)}</FmtValue>" if display is not None else ""
    if pattern:
        xml += f"<FormatString>{_escape_xml(pattern)}</FormatString>"
    return xml


def _format_cell_value(value, fmt_str: str | None) -> str | None:
    """Bug-5432: render a cell's FORMATTED_VALUE (``FmtValue``) from its numeric
    value and the measure's SSAS/.NET ``FORMAT_STRING``.

    SSAS returns both the raw ``<Value>`` and the formatted ``<FmtValue>`` per cell;
    we previously emitted only the raw value (and FORMAT_STRING), forcing every
    client to format itself. This covers the common formats — the named
    Standard/Percent/Currency plus decimal / thousands / percent / currency
    patterns — and returns ``None`` for anything it can't format, so the caller
    omits FmtValue and the client falls back to FORMAT_STRING (no regression).
    """
    if not fmt_str:
        return None
    try:
        # Keep XMLA BigInt values exact; float rounds integers above 2**53.
        v = Decimal(str(value)) if isinstance(value, (int, Decimal)) and not isinstance(value, bool) else float(value)
    except (ValueError, TypeError, InvalidOperation):
        return None
    return format_spreadsheet_number(v, fmt_str)


# ---------------------------------------------------------------------------
# KPI member-function resolution (Bug-3657)
# ---------------------------------------------------------------------------





def _meta_modified() -> str:
    return str(system_snapshot_get("xmla.metadata_modified_at"))

# F-002-10: SSAS renders a fact whose dimension member is NULL/empty under a
# stable "(blank)" member rather than dropping the row. The axis-tuple builders
# and the single-hierarchy member list previously treated NULL/"" as "no
# member" and discarded the tuple, so those facts silently vanished and the
# pivot's column/grand totals no longer reconciled with the source. Normalising
# the value once — before any axis or cell building — keeps the axis member key,
# the cell-matching key, and the subtotal grain key aligned on the same string.
# R2 finding 2: BLANK_MEMBER is the single source of truth in mdx_calc_members
# (imported above) so the row rewrite here and the denominator re-query planner
# there can never diverge.

_MDDATASET_NS = "urn:schemas-microsoft-com:xml-analysis:mddataset"
_XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
_XSD_NS = "http://www.w3.org/2001/XMLSchema"

# MDDataSet XSD schema — required by MSOLAP to parse Execute responses.
_EXECUTE_XSD = (
    '<xs:schema elementFormDefault="qualified"'
    ' targetNamespace="urn:schemas-microsoft-com:xml-analysis:mddataset"'
    ' xmlns="urn:schemas-microsoft-com:xml-analysis:mddataset"'
    ' xmlns:xs="http://www.w3.org/2001/XMLSchema">'
    '<xs:complexType name="MemberType"><xs:sequence>'
    '<xs:any maxOccurs="unbounded" minOccurs="0" namespace="##targetNamespace" processContents="skip"/>'
    '</xs:sequence><xs:attribute name="Hierarchy" type="xs:string"/></xs:complexType>'
    '<xs:complexType name="PropType"><xs:sequence>'
    '<xs:element minOccurs="0" name="Default"/>'
    '</xs:sequence><xs:attribute name="name" type="xs:string" use="required"/>'
    '<xs:attribute name="type" type="xs:QName"/></xs:complexType>'
    '<xs:complexType name="TupleType"><xs:sequence>'
    '<xs:element maxOccurs="unbounded" name="Member" type="MemberType"/>'
    '</xs:sequence></xs:complexType>'
    '<xs:complexType name="MembersType"><xs:sequence>'
    '<xs:element maxOccurs="unbounded" minOccurs="0" name="Member" type="MemberType"/>'
    '</xs:sequence><xs:attribute name="Hierarchy" type="xs:string" use="required"/></xs:complexType>'
    '<xs:complexType name="TuplesType"><xs:sequence>'
    '<xs:element maxOccurs="unbounded" minOccurs="0" name="Tuple" type="TupleType"/>'
    '</xs:sequence></xs:complexType>'
    '<xs:group name="SetType"><xs:choice>'
    '<xs:element name="Members" type="MembersType"/>'
    '<xs:element name="Tuples" type="TuplesType"/>'
    '<xs:element name="CrossProduct" type="SetListType"/>'
    '<xs:element name="Union"><xs:complexType>'
    '<xs:group maxOccurs="unbounded" minOccurs="0" ref="SetType"/>'
    '</xs:complexType></xs:element>'
    '</xs:choice></xs:group>'
    '<xs:complexType name="SetListType">'
    '<xs:group maxOccurs="unbounded" minOccurs="0" ref="SetType"/>'
    '<xs:attribute name="Size" type="xs:unsignedInt"/></xs:complexType>'
    '<xs:complexType name="OlapInfo"><xs:sequence>'
    '<xs:element name="CubeInfo"><xs:complexType><xs:sequence>'
    '<xs:element maxOccurs="unbounded" name="Cube"><xs:complexType><xs:sequence>'
    '<xs:element name="CubeName" type="xs:string"/>'
    '<xs:element minOccurs="0" name="LastDataUpdate" type="xs:dateTime"/>'
    '<xs:element minOccurs="0" name="LastSchemaUpdate" type="xs:dateTime"/>'
    '</xs:sequence></xs:complexType></xs:element>'
    '</xs:sequence></xs:complexType></xs:element>'
    '<xs:element name="AxesInfo"><xs:complexType><xs:sequence>'
    '<xs:element maxOccurs="unbounded" name="AxisInfo"><xs:complexType><xs:sequence>'
    '<xs:element maxOccurs="unbounded" minOccurs="0" name="HierarchyInfo"><xs:complexType><xs:sequence>'
    '<xs:any maxOccurs="unbounded" minOccurs="0" namespace="##targetNamespace" processContents="skip"/>'
    '</xs:sequence><xs:attribute name="name" type="xs:string" use="required"/>'
    '</xs:complexType></xs:element>'
    '</xs:sequence><xs:attribute name="name" type="xs:string"/>'
    '</xs:complexType></xs:element>'
    '</xs:sequence></xs:complexType></xs:element>'
    '<xs:element name="CellInfo"><xs:complexType>'
    '<xs:choice maxOccurs="unbounded" minOccurs="0">'
    '<xs:any maxOccurs="unbounded" minOccurs="0" namespace="##targetNamespace" processContents="skip"/>'
    '</xs:choice></xs:complexType></xs:element>'
    '</xs:sequence></xs:complexType>'
    '<xs:complexType name="Axes"><xs:sequence>'
    '<xs:element maxOccurs="unbounded" name="Axis"><xs:complexType>'
    '<xs:group maxOccurs="unbounded" minOccurs="0" ref="SetType"/>'
    '<xs:attribute name="name" type="xs:string"/>'
    '</xs:complexType></xs:element>'
    '</xs:sequence></xs:complexType>'
    '<xs:complexType name="CellData"><xs:sequence>'
    '<xs:element maxOccurs="unbounded" minOccurs="0" name="Cell"><xs:complexType><xs:sequence>'
    '<xs:any maxOccurs="unbounded" minOccurs="0" namespace="##targetNamespace" processContents="skip"/>'
    '</xs:sequence><xs:attribute name="CellOrdinal" type="xs:unsignedInt" use="required"/>'
    '</xs:complexType></xs:element>'
    '</xs:sequence></xs:complexType>'
    '<xs:element name="root"><xs:complexType><xs:sequence>'
    '<xs:any minOccurs="0" namespace="http://www.w3.org/2001/XMLSchema" processContents="strict"/>'
    '<xs:element minOccurs="0" name="OlapInfo" type="OlapInfo"/>'
    '<xs:element minOccurs="0" name="Axes" type="Axes"/>'
    '<xs:element minOccurs="0" name="CellData" type="CellData"/>'
    '</xs:sequence></xs:complexType></xs:element>'
    '</xs:schema>'
)


def _axis_dim_split(
    mdx: str, dim_cols: list[str],
) -> tuple[list[str], list[str]]:
    """Split ``dim_cols`` into (row_axis_dims, col_axis_dims) by the axis each
    dimension appears on in the MDX (Bug-8206).

    A dim_col is on the COLUMN axis if its bracketed name ``[dc]`` occurs in the
    ON COLUMNS axis expression, on the ROW axis if it occurs in the ON ROWS
    expression. A dim absent from both (or ambiguous, appearing in neither) is
    left out of both lists — the axis-total evaluator then fails closed for it.
    Used only to scope % of Row/Column Total; other calc types ignore the split.
    """
    col_expr = _get_axis_expr(mdx, "COLUMNS")
    row_expr = _get_axis_expr(mdx, "ROWS")
    row_dims: list[str] = []
    col_dims: list[str] = []
    for dc in dim_cols:
        token = f"[{_escape_mdx_bracket(dc)}]"
        in_col = token in col_expr
        in_row = token in row_expr
        # Assign to exactly one axis; a name on both (unusual) is left unassigned
        # so it is neither summed nor pinned ambiguously.
        if in_col and not in_row:
            col_dims.append(dc)
        elif in_row and not in_col:
            row_dims.append(dc)
    return row_dims, col_dims


def _get_axis_expr(mdx: str, axis_name: str) -> str:
    """Extract an axis body from the statement's parsed axis definition.

    Wrapper calls that the response builder treats as transparent are unwrapped
    using their parser-owned inner spans.
    """
    # Lazy import breaks the xmla_server <-> mdx_execute dependency cycle.
    from src.dax.mdx_statement import _mdx_parsed_axis

    axis_num = 0 if axis_name.upper() in ("COLUMNS", "0") else 1
    axis = _mdx_parsed_axis(mdx, axis_num)
    if axis is None:
        return ""

    expr = axis.raw_expr.strip()
    wrappers = {"hierarchize", "union", "addcalculatedmembers"}
    while expr:
        parsed = parse_mdx_expression(expr)
        if parsed.has_error or len(parsed.nodes) != 1:
            break
        node = parsed.nodes[0]
        if node.kind != "call" or node.name.casefold() not in wrappers:
            break
        start, end = node.inner
        if start < 0 or end < start or end > len(expr):
            break
        expr = expr[start:end].strip()
    return expr


def _literal_axis_member_order(
    axis_expr: str,
    selected_aggregates: list[Any] | None = None,
) -> tuple[str, list[tuple[Any, bool]]] | None:
    """Return a parser-owned flat dimension member order for a literal set.

    Literal sets carry their member order in the statement, while source result
    rows may arrive in a different order. Selected calculated groups from the
    authoritative selection owner resolve both authored and reserved references
    to their ``CalculatedGroupKey``, while ordinary source references keep
    their source key identity.
    """
    from src.dax.mdx_set_functions import _enumerated_tuples

    members = _enumerated_tuples(axis_expr)
    if members is None or not members:
        return None

    selected_calcs = [sel.calc for sel in (selected_aggregates or ())]
    dimension: str | None = None
    hierarchy: str | None = None
    ordered_values: list[tuple[Any, bool]] = []
    try:
        for member_text in members:
            references = [
                item.node for item in expression_references(
                    member_text,
                    include_single_quoted_bodies=False,
                    require_valid_embedded=True,
                )
                if item.node.kind == "ref"
            ]
            if len(references) != 1:
                return None
            segments = references[0].segments
            if (
                len(segments) != 3
                or segments[0].kind != "name"
                or segments[1].kind != "name"
                or segments[2].kind not in {"name", "key"}
                or segments[0].text.strip().casefold() == "measures"
            ):
                return None
            current_dimension = segments[0].text.strip()
            current_hierarchy = segments[1].text.strip()
            if dimension is None:
                dimension = current_dimension
                hierarchy = current_hierarchy
            elif (
                current_dimension.casefold() != dimension.casefold()
                or current_hierarchy.casefold() != (hierarchy or "").casefold()
            ):
                return None
            matched_calc = next(
                (calc for calc in selected_calcs if calc_matches_group_ref(calc, segments)),
                None,
            )
            if matched_calc is not None:
                ordered_values.append((CalculatedGroupKey(matched_calc.name), True))
                continue
            _hierarchy, _level, grammar, keys = parse_member_uname(member_text)
            if grammar not in {"key", "caption"} or len(keys) != 1:
                return None
            mask = member_uname_typed_key_mask(member_text)
            ordered_values.append((keys[0], bool(mask and mask[0])))
    except ValueError:
        return None

    return (dimension, ordered_values) if dimension else None


def _axis_dimension_members(
    members_by_dimension: dict[str, list[Any]],
    axis_expr: str,
    axis_aliases: dict[str, str] | None,
    selected_aggregates: list[Any] | None = None,
) -> dict[str, list[Any]]:
    """Copy member lists with a declared flat literal set's order applied."""
    result = dict(members_by_dimension)
    literal_order = _literal_axis_member_order(
        axis_expr, selected_aggregates=selected_aggregates,
    )
    if literal_order is None:
        return result
    axis_dimension, requested = literal_order
    candidates = [
        column for column in members_by_dimension
        if column.casefold() == axis_dimension.casefold()
        or (axis_aliases or {}).get(column, column).strip().casefold()
        == axis_dimension.casefold()
    ]
    if len(candidates) != 1:
        return result
    available = {member_key_identity(value): value for value in members_by_dimension[candidates[0]]}
    ordinary_paths = [
        (value,) for value in available.values()
        if not isinstance(value, CalculatedGroupKey)
    ]
    seen: set[tuple[type, Any]] = set()
    ordered: list[Any] = []
    for value, is_typed in requested:
        identity = member_key_identity(value)
        if (
            identity not in available
            and not is_typed
            and not isinstance(value, CalculatedGroupKey)
            and ordinary_paths
        ):
            resolved = resolve_legacy_member_key_path(
                (value,), row_paths=ordinary_paths, typed_key_mask=(False,),
            )
            identity = member_key_identity(resolved[0])
        if identity in available and identity not in seen:
            seen.add(identity)
            ordered.append(available[identity])
    # Never silently drop an explicitly selected calculated group whose key is
    # present in the available axis members.
    selected_group_ids = {
        member_key_identity(CalculatedGroupKey(sel.calc.name))
        for sel in (selected_aggregates or ())
    }
    for identity, value in available.items():
        if identity in selected_group_ids and identity not in seen:
            seen.add(identity)
            ordered.append(value)
    if ordered or not available:
        result[candidates[0]] = ordered
    # Bug-10871: when no requested text matches a returned value (a key written
    # as 01 for a numeric 1, for example) the returned members keep their own
    # order; the axis is never emptied while the query returned members.
    return result


def _members_of_short_key(name: str, members: list[dict]) -> list[dict]:
    """The members that a key without its ancestors, such as ``[City].&[London]``, names."""
    _hierarchy, level, grammar, keys = parse_member_uname(name)
    if grammar != "key":
        return []
    endings = [
        (member, tuple(path[-len(keys):])) for member in members
        for _hier, member_level, _grammar, path in [parse_member_uname(member["uname"])]
        if len(path) > len(keys) and (level or "").casefold() == (member_level or "").casefold()
    ]
    try:
        wanted = resolve_legacy_member_key_path(
            tuple(keys), row_paths=[ending for _member, ending in endings],
            typed_key_mask=member_uname_typed_key_mask(name), require_match=True,
        )
    except ValueError:
        return []
    return [member for member, ending in endings if member_key_paths_equal(wanted, ending)]


def _written_member_ranks(axis_set: str, members: list[dict], selected_aggregates: list[Any]) -> dict[str, int]:
    """Rank of each axis member whose set is written as a list of members."""
    ranks: dict[str, int] = {}
    groups = {member_identity(sel.ref.text): CalculatedGroupKey(sel.calc.name) for sel in selected_aggregates}
    for hierarchy, written in written_member_sets(parse_mdx_expression(axis_set).nodes).items():
        candidates = [m for m in members if m["hierarchy"].casefold() == hierarchy]
        member_of = _written_member_lookup(candidates)
        for name in written:
            found = [member_of(name)]
            if found[0] not in candidates:
                if (group := groups.get(member_identity(name))) is not None:
                    # A group named without its ancestors stands once under each of them.
                    found = [m for m in candidates if group in parse_member_uname(m["uname"])[3][-1:]]
                else:
                    # A key wins over a caption of the same text, as in the member lookup.
                    caption = written_member_caption(name)
                    found = [m for m in candidates if caption is not None and m["caption"] == caption] or (
                        _members_of_short_key(name, candidates)
                    )
            rank = len(ranks)
            for member in found:
                ranks.setdefault(member["uname"], rank)
    return ranks


def _written_position_order(positions: list[str], ranks: dict[str, int]) -> list[int]:
    """The axis positions, by index, with every written set in its own order.

    The rows place members in source order. A set keeps the order it is written
    in, alone and as a factor of a CrossJoin. A member without a rank stands
    where the axis first places it below the members before it.
    """
    paths = [tuple(_xml_text(uname) for uname in _AXIS_UNAME_RE.findall(position)) for position in positions]
    first: dict[tuple[str, ...], int] = {}
    for index, path in enumerate(paths):
        for end in range(1, len(path) + 1):
            first.setdefault(path[:end], index)
    return sorted(range(len(paths)), key=lambda index: [
        ranks.get(uname, len(ranks) + first[paths[index][:end]]) for end, uname in enumerate(paths[index], 1)
    ])


def _order_hierarchy_level_paths(
    paths: list[list[Any]],
    axis_expr: str,
    hier: str,
    level_name: str,
) -> list[list[Any]]:
    """Order multi-level member paths to match an explicit literal axis set."""
    from src.dax.mdx_set_functions import _enumerated_tuples

    if not paths or not axis_expr:
        return paths
    members = _enumerated_tuples(axis_expr)
    if not members:
        return paths
    depth = len(paths[0])
    requested: list[tuple[tuple[Any, ...], tuple[bool, ...]]] = []
    for member_text in members:
        m_hier, m_level, grammar, keys = parse_member_uname(member_text)
        if (
            grammar != "key"
            or m_hier.casefold() != hier.casefold()
            or not m_level
            or m_level.casefold() != level_name.casefold()
            or len(keys) != depth
        ):
            return paths
        mask = member_uname_typed_key_mask(member_text)
        requested.append((tuple(keys), mask if len(mask) == depth else (False,) * depth))

    by_id = {
        tuple(member_key_identity(k) for k in path): path
        for path in paths
    }
    ordinary_paths = [
        tuple(path) for path in paths
        if not any(isinstance(k, CalculatedGroupKey) for k in path)
    ]
    seen: set[tuple[tuple[type, Any], ...]] = set()
    ordered: list[list[Any]] = []
    for req_keys, mask in requested:
        key_id = tuple(member_key_identity(k) for k in req_keys)
        if key_id not in by_id and not all(mask):
            if isinstance(req_keys[-1], CalculatedGroupKey):
                group_id = member_key_identity(req_keys[-1])
                group_ancs = [
                    tuple(path[:-1]) for path in paths
                    if member_key_identity(path[-1]) == group_id
                ]
                if group_ancs:
                    resolved_anc = resolve_legacy_member_key_path(
                        req_keys[:-1], row_paths=group_ancs, typed_key_mask=mask[:-1],
                    )
                    key_id = tuple(member_key_identity(k) for k in (*resolved_anc, req_keys[-1]))
            elif ordinary_paths:
                resolved = resolve_legacy_member_key_path(
                    req_keys, row_paths=ordinary_paths, typed_key_mask=mask,
                )
                key_id = tuple(member_key_identity(k) for k in resolved)
        if key_id in by_id and key_id not in seen:
            seen.add(key_id)
            ordered.append(by_id[key_id])
    if len(ordered) == len(by_id):
        return ordered
    return ordered + [path for key_id, path in by_id.items() if key_id not in seen] if ordered else paths


# Bug-6746: escape-aware bracket-body fragment for dimension/hierarchy/level
# names. MDX escapes a literal ``]`` inside a bracket body by doubling it
# (``]]``), so ``[^\]]+`` truncates any name that contains ``]``. ``_BB`` is a
# CAPTURING group that accepts ``]]`` runs; ``_BBN`` is its non-capturing form
# for use inside larger patterns where the body is not extracted. Re-emission
# sites keep the captured (still-escaped) body inside ``[...]`` so the rebuilt
# key stays consistent with emit-side keys; sites that compare a body against a
# RAW model name unescape with :func:`_unbracket` first.
_BB = r'((?:[^\]]|\]\])+)'
_BBN = r'(?:[^\]]|\]\])+'


def _unbracket(body: str) -> str:
    """Unescape an MDX bracket body: ``]]`` -> ``]`` (Bug-6746)."""
    return body.replace("]]", "]")



# (1) Comparison-operand measures — a condition inside a Filter() predicate.
# A measure is a predicate operand when a comparison operator sits on EITHER
# side of it: `[Measures].[m] > 5`, `5 < [Measures].[m]`, or both sides in a
# measure-vs-measure compare `[Measures].[a] > [Measures].[b]`. The operator is
# captured (group `op`) and re-emitted by the replacement so the *other* operand
# can also strip on the same pass; the leading-measure form uses a lookahead so
# the operator is never consumed there either.
#
# Bug-5495: a paren-wrapped or function-wrapped operand — `([Measures].[m]) > 5`
# or `CoalesceEmpty([Measures].[m], 0) > 5` — also places the measure in a
# predicate context, not on the axis. The regex now also matches:
#   - `( [Measures].[m] )` adjacent to a comparison operator (paren-wrapped),
#   - a measure reference that appears inside a function call (word + `(`)
#     followed by `)` and then a comparison operator.
# A genuine wrapped axis measure is always set-wrapped (`{[Measures].[m]}`)
# and never adjacent to a comparison operator, so it is never stripped.

# Paren-wrapped measure: `( [Measures].[m] )` — the outer parens plus the
# measure reference.  Must match when a comparison sits on either side.
# Also handles double-paren wrapping `(( [Measures].[m] ))` (Bug-5495).

# (2) Sort-key / rank measures — the scalar measure argument of an ordering or
# ranking function: `Order(set, [Measures].[m], BDESC)`,
# `TopCount(set, 10, [Measures].[m])`, `BottomCount(...)`, `TopPercent(...)`.
# Unlike CrossJoin (whose bare measure argument is a genuine axis member), the
# measure here is a numeric sort key. The argument span of these calls is found
# by balanced-paren scan (depth-independent), then any bare scalar measure
# argument that is NOT wrapped in a `{}` set is blanked.
_RANK_FUNCS = frozenset({
    "order", "topcount", "bottomcount", "toppercent",
    "bottompercent", "topsum", "bottomsum",
})
# Set-valued functions whose result is an axis SET, never a scalar sort key. A
# rank-call argument headed by one of these is the ranked SET (or a nested set),
# so its measures are axis members and must be preserved. Used to distinguish a
# scalar function-wrapped sort key (Bug-5495 — strip) from a set argument (keep).
_SET_FUNCS = frozenset({
    "crossjoin", "filter", "union", "intersect", "except", "descendants",
    "children", "members", "addcalculatedmembers", "topcount", "bottomcount",
    "toppercent", "bottompercent", "topsum", "bottomsum", "order", "hierarchize",
    "distinct", "generate", "extract", "subset", "head", "tail", "drilldownlevel",
    "drilldownmember", "drilluplevel", "drillupmember", "namedset", "set",
})
def _is_scalar_func_sort_key(node) -> bool:
    """True for a scalar call over measures, not a set-valued rank argument."""
    if node.kind != "call" or node.name.casefold() in _SET_FUNCS:
        return False
    descendants = tuple(node.walk())
    has_measure = any(
        child.kind == "ref"
        and child.segments
        and child.segments[0].kind == "name"
        and child.segments[0].text.casefold() == "measures"
        for child in descendants
    )
    has_set = any(child.kind == "set" for child in descendants)
    has_level_expansion = any(
        child.kind == "ref"
        and any(
            segment.kind == "ident" and segment.dotted
            and segment.text.casefold() == "members"
            for segment in child.segments
        )
        for child in descendants
    )
    return has_measure and not has_set and not has_level_expansion


# (3) Function-wrapped comparison operand (Bug-5495): a function call like
# `CoalesceEmpty([Measures].[m], 0)` or `IIF(cond, [Measures].[m], 0)` that is
# itself a comparison operand — `CoalesceEmpty([Measures].[m], 0) > 5`. The
# function name precedes an opening paren; we scan to the balanced close, then
# check whether a comparison operator follows. If so, any [Measures] ref inside
# the function call is a predicate operand and is blanked.


def _strip_predicate_measures(axis_expr: str) -> str:
    """Blank out measure references that are *operands* of a set-function
    predicate or ranking key rather than axis members (Bug-5492).

    `Filter([Dim].Members, [Measures].[m] > N)`, `Order(set, [Measures].[m], …)`
    and `TopCount(set, n, [Measures].[m])` use the measure as a *condition* or
    *sort key*, not as an axis member. Counting it as a row/column hierarchy
    pollutes the axis layout (the measure leaks onto ROWS, flips
    has_measures_axis, and the member tuples get dropped).

    A measure placed directly on an axis is wrapped in a set (`{[Measures].[m]}`)
    or stands alone — it is never adjacent to a comparison operator, and never a
    bare comma-delimited scalar argument of a ranking call — so removing only
    comparison operands and bare scalar rank-key arguments leaves genuine axis
    measures untouched.

    Bug-5495: also handles paren-wrapped and function-wrapped comparison operands
    like `([Measures].[m]) > 5` and `CoalesceEmpty([Measures].[m], 0) > 5`.
    """
    if not axis_expr:
        return axis_expr
    expression = parse_mdx_expression(axis_expr)
    if expression.has_error:
        return axis_expr

    spans: set[tuple[int, int]] = set()

    def _measure_references(node):
        return (
            child for child in node.walk()
            if child.kind == "ref"
            and child.segments
            and child.segments[0].kind == "name"
            and child.segments[0].text.casefold() == "measures"
        )

    def _collect(node) -> None:
        for reference in _measure_references(node):
            if reference.start >= 0 and reference.end <= len(axis_expr):
                spans.add((reference.start, reference.end))

    comparisons = {"<", ">", "<=", ">=", "=", "<>"}

    def _walk_level(items) -> None:
        for index, node in enumerate(items):
            if node.kind == "op" and node.text in comparisons:
                for operand_index in (index - 1, index + 1):
                    if 0 <= operand_index < len(items):
                        operand = items[operand_index]
                        if operand.kind in {"ref", "group", "call"}:
                            _collect(operand)

            if node.kind in {"call", "group", "set"}:
                if node.kind == "call" and node.name.casefold() in _RANK_FUNCS:
                    for args in node.args()[1:]:
                        if len(args) != 1:
                            continue
                        arg = args[0]
                        if (
                            arg.kind == "ref"
                            and any(_measure_references(arg))
                        ) or (
                            arg.kind == "call"
                            and _is_scalar_func_sort_key(arg)
                        ):
                            _collect(arg)
                _walk_level(node.items)

    _walk_level(expression.nodes)
    if not spans:
        return axis_expr
    chars = list(axis_expr)
    for start, end in spans:
        chars[start:end] = " " * (end - start)
    return "".join(chars)


def _axis_hierarchy_uname(axis_expr: str, reference) -> str | None:
    """Return the escaped producer-form hierarchy name for a parsed reference."""
    segments = reference.segments
    if not segments or segments[0].kind != "name":
        return None
    if segments[0].text.casefold() == "measures":
        return "[Measures]"
    if len(segments) < 2 or segments[1].kind != "name":
        return None
    dimension = _escape_mdx_bracket(segments[0].text.strip())
    hierarchy = _escape_mdx_bracket(segments[1].text.strip())
    return f"[{dimension}].[{hierarchy}]"


def _measure_reference_in_non_axis_argument(expression, reference) -> bool:
    """True when a Measures ref belongs to a Filter/NonEmpty/rank operand argument."""
    segments = reference.segments
    if not segments or segments[0].kind != "name" or segments[0].text.casefold() != "measures":
        return False
    for parent in expression.enclosing(reference.start, reference.end):
        if parent.kind != "call" or (
            parent.name.casefold() not in ("filter", "nonempty")
            and parent.name.casefold() not in _RANK_FUNCS
        ):
            continue
        for index, args in enumerate(parent.args()):
            if index == 0:
                continue
            if any(arg.start <= reference.start and reference.end <= arg.end for arg in args):
                return True
    return False


def _extract_hierarchies(axis_expr: str) -> list[str]:
    """
    Extract unique hierarchy names from an axis expression.

    Key distinction:
    - [Measures].[Amount] is a MEMBER reference → hierarchy = [Measures]
    - [Geography].[Geography] is a HIERARCHY name → hierarchy = [Geography].[Geography]
    - [Geography].[Geography].[Continent].Members is a LEVEL reference → hierarchy = [Geography].[Geography]

    This prevents treating each measure member or level name as a separate hierarchy,
    which would produce wrong cross-product tuples.

    Bug-5492: a measure used as a comparison operand inside a set-function
    predicate (e.g. `Filter([Dim].Members, [Measures].[m] > N)`) is a condition,
    not an axis member, so it is excluded from the hierarchy collection.
    """
    if not axis_expr:
        return []

    # Mask predicate/rank measure operands using the parser's argument structure,
    # then collect only parser-owned references. Quoted text and comments remain
    # data and cannot manufacture response axes.
    axis_expr = _strip_predicate_measures(axis_expr)
    expression = parse_mdx_expression(axis_expr)
    if expression.has_error:
        raise ValueError("The response axis expression could not be parsed.")
    references = [
        result.node for result in expression_references(
            axis_expr,
            include_single_quoted_bodies=False,
            require_valid_embedded=True,
        )
        if result.node.kind == "ref"
        and not _measure_reference_in_non_axis_argument(expression, result.node)
    ]

    hierarchies: list[str] = []
    seen: set[str] = set()

    # Flat and explicit-level operands share the parser's authored order.
    for reference in references:
        if len(reference.segments) < 2:
            continue
        hierarchy = _axis_hierarchy_uname(axis_expr, reference)
        # Keep the existing extraction output for a non-canonical spelling of
        # the Measures namespace. The legacy extractor collapsed only the exact
        # `[Measures]` spelling; other casings remained a full unique name.
        if (
            len(reference.segments) >= 2
            and reference.segments[0].kind == "name"
            and reference.segments[0].text.strip().casefold() == "measures"
            and reference.segments[0].text.strip() != "Measures"
            and reference.segments[1].kind == "name"
        ):
            dimension = _escape_mdx_bracket(reference.segments[0].text.strip())
            member = _escape_mdx_bracket(reference.segments[1].text.strip())
            hierarchy = f"[{dimension}].[{member}]"
        if hierarchy and hierarchy not in seen:
            seen.add(hierarchy)
            hierarchies.append(hierarchy)

    if any(
        len(reference.segments) == 1
        and reference.segments[0].kind == "name"
        and reference.segments[0].text.casefold() == "measures"
        for reference in references
    ) and "[Measures]" not in seen:
        hierarchies.append("[Measures]")

    return hierarchies


@dataclass(frozen=True)
class CrossJoinDomain:
    members: tuple[str, ...] = ()
    hierarchy_order: bool = False
    distinct: bool = False
    calculated_names: tuple[Any, ...] = ()
    standalone_literal: bool = False
    calculated_paths: tuple[tuple[Any, ...] | None, ...] = ()


def membership_preserving_set_operand(node: MdxNode) -> MdxNode | None:
    """Return the operand of a supported ordering or deduplication wrapper."""
    if node.kind != "call":
        return None
    name = node.name.casefold()
    if name not in {"hierarchize", "distinct"}:
        return None
    args = node.args()
    if not args or len(args[0]) != 1:
        return None
    if len(args) == 1 or (
        name == "hierarchize" and len(args) == 2 and len(args[1]) == 1
        and args[1][0].text.casefold() == "post"
    ):
        return args[0][0]
    return None


def crossjoin_axis_domains(
    axis_expr: str, ranked_members: dict[str, int] | None = None,
    *, calc_members=(), include_standalone_members: bool = False,
) -> dict[str, CrossJoinDomain]:
    """Read independent dimension factors of a CrossJoin or a literal ranked set.

    A rank map marks a report after independent ranking, even on the
    opposite axis where none of its members occur. Reports that calculate
    factless cells also need the domain of an opposite standalone member set.
    """
    expression = parse_mdx_expression(axis_expr)
    if expression.has_error or len(expression.nodes) != 1:
        return {}
    selected_groups = selected_aggregate_axis_members(axis_expr, calc_members)
    if any(sel.has_full_level for sel in selected_groups):
        return {}
    calculated_by_identity = {
        member_identity(sel.ref.text): (*sel.ancestor_keys, CalculatedGroupKey(sel.calc.name))
        for sel in selected_groups
    }

    domains: dict[str, CrossJoinDomain] = {}
    has_crossjoin = False
    has_measures = False
    has_rank = False

    def add_domain(hierarchy: str, domain: CrossJoinDomain) -> bool:
        if hierarchy in domains:
            return ranked_members is None
        domains[hierarchy] = domain
        return True

    def full_set(node, hierarchy_order: bool = False, distinct: bool = False) -> bool:
        nonlocal has_crossjoin, has_measures, has_rank
        if ranked_members is not None and node.kind in {"group", "set"} and len(node.items) == 1:
            item = node.items[0]
            if node.kind == "group" or item.kind != "ref":
                return full_set(item, hierarchy_order, distinct)
            if include_standalone_members and full_set(item, hierarchy_order, distinct):
                return True
        if node.kind == "call":
            args = node.args()
            name = node.name.casefold()
            if name == "crossjoin":
                has_crossjoin = True
                return len(args) == 2 and all(
                    len(arg) == 1 and full_set(arg[0], hierarchy_order, distinct) for arg in args
                )
            if ranked_members is not None and (operand := membership_preserving_set_operand(node)) is not None:
                # All members of each factor belong to one data level.
                # PRE and POST therefore have the same sibling ordering.
                return full_set(
                    operand, hierarchy_order or name == "hierarchize", distinct or name == "distinct",
                )
            return False
        if ranked_members is not None and node.kind == "set" and node.items:
            args = node.args()
            if not all(len(arg) == 1 and arg[0].kind == "ref" for arg in args):
                return False
            members = tuple(arg[0].text for arg in args)
            identities = [parse_member_uname(member) for member in members]
            hierarchies = {hierarchy for hierarchy, _, _, _ in identities}
            levels = {level.casefold() for _, level, _, _ in identities if level}
            if hierarchies == {"[Measures]"} and all(i[2] == "measure" for i in identities):
                has_measures = True
                return True
            if (len(hierarchies) != 1 or len(levels) > 1
                    or any(grammar not in {"key", "caption"} for _, _, grammar, _ in identities)):
                return False
            calc_paths = tuple(
                calculated_by_identity.get(member_identity(member))
                if grammar in {"caption", "key"} else None
                for member, (_, _, grammar, _) in zip(members, identities)
            )
            has_any_calc = any(path is not None for path in calc_paths)
            group_names = (
                tuple(path[0] for path in calc_paths if path is not None)
                if has_any_calc and all(path is not None and len(path) == 1 for path in calc_paths)
                else ()
            )
            has_rank |= all(member in ranked_members for member in members)
            return add_domain(
                hierarchies.pop(), CrossJoinDomain(
                    members, hierarchy_order, distinct, group_names,
                    standalone_literal=not (has_crossjoin or has_rank),
                    calculated_paths=calc_paths if has_any_calc else (),
                ),
            )
        if node.kind != "ref":
            return False
        segs = node.segments
        if (len(segs) not in (3, 4) or not all(s.kind == "name" for s in segs[:-1])
                or segs[0].text.casefold() == "measures"
                or len(segs) == 4 and is_all_member_token(segs[-2].text)
                or segs[-1].kind != "ident" or segs[-1].text.casefold() != "members"):
            return False
        hierarchy = _axis_hierarchy_uname(axis_expr, node)
        return bool(hierarchy and add_domain(hierarchy, CrossJoinDomain(hierarchy_order=hierarchy_order)))

    if not full_set(expression.nodes[0]):
        return {}
    if not (has_crossjoin or has_rank):
        if ranked_members is not None and include_standalone_members and not any(
            domain.calculated_names for domain in domains.values()
        ):
            return domains
        return {}
    # The opposite-axis product pairs one independently resolved level
    # (expanded or explicitly selected) with explicit measures.
    if ranked_members is not None and not has_rank and (
        not has_measures or len(domains) != 1
    ):
        return {}
    return domains


def plain_crossjoin_hierarchies(axis_expr: str) -> list[str]:
    return list(crossjoin_axis_domains(axis_expr))


def has_crossjoin_axis(*axis_exprs: str) -> bool:
    return any(
        node.kind == "call" and node.name.casefold() == "crossjoin"
        for axis_expr in axis_exprs
        for node in parse_mdx_expression(axis_expr).walk()
    )


def _extract_all_member_filters(axis_expr: str) -> dict[str, tuple[Any, ...]]:
    """
    Extract ALL level/member filters from an axis expression.
    Returns dict: {hierarchy_unique_name: (member_name, operation)}
    Handles patterns like:
      [Dim].[Hier].[Level].Members          → level query
      [Dim].[Hier].[Member].Children        → member-children query (caption form)
      [Dim].[Hier].&[key].Children          → member-children query (key form)
      [Dim].[Hier].[Level].&[k0]&[k1].Children → composite key, path-qualified

    Bug-5519 round-2 (Codex Finding 2): the key form `[Dim].[Hier].&[1999]`
    (and the path-qualified `[Dim].[Hier].[Level].&[k0]&[k1]`) is the member
    grammar Excel/Power BI commonly emit. Both caption and key forms must feed
    the leaf resolver; the returned ``member_name`` is the deepest key for key
    forms (the named member), the caption for caption forms. ``(All)`` parens
    are normalised away so case/paren spellings reach the resolver intact.
    """
    if not axis_expr:
        return {}
    expression = parse_mdx_expression(axis_expr)
    if expression.has_error:
        return {}
    try:
        references = [
            item.node
            for item in expression_references(
                axis_expr,
                include_single_quoted_bodies=False,
                require_valid_embedded=True,
            )
            if item.node.kind == "ref"
        ]
    except ValueError:
        return {}

    def _method_and_operation(segments) -> tuple[str, str] | None:
        method = segments[-1]
        if method.kind != "ident" or not method.dotted:
            return None
        operation = "children" if method.text.casefold() == "children" else "members"
        return method.text, operation

    result: dict[str, tuple[Any, str]] = {}

    # Caption members: [Dim].[Hier].[Member].Children (or .Members).
    for reference in references:
        segments = reference.segments
        if (
            len(segments) != 4
            or any(segment.kind != "name" for segment in segments[:3])
        ):
            continue
        method = _method_and_operation(segments)
        hierarchy = _axis_hierarchy_uname(axis_expr, reference)
        if method and hierarchy:
            _method_name, operation = method
            result[hierarchy] = (segments[2].text.strip(), operation)

    # Key members: [Dim].[Hier].&[key].Children or
    # [Dim].[Hier].[Level].&[parent]&[member].Children. A key identity wins
    # over a caption identity for the same hierarchy.
    for reference in references:
        segments = reference.segments
        if (
            len(segments) < 4
            or any(segment.kind != "name" for segment in segments[:2])
            or not _method_and_operation(segments)
        ):
            continue
        key_start = 2
        member_level = None
        if segments[key_start].kind == "name":
            member_level = segments[key_start].text.strip()
            key_start += 1
        key_segments = segments[key_start:-1]
        if not key_segments or any(segment.kind != "key" for segment in key_segments):
            continue
        hierarchy = _axis_hierarchy_uname(axis_expr, reference)
        if hierarchy:
            _method_name, operation = _method_and_operation(segments)
            value = unescape_member_key(key_segments[-1].text.strip())
            result[hierarchy] = ((value, operation, member_level)
                                 if member_level is not None else (value, operation))

    # Bug-10660: the All member alone on the axis is the All-level set.
    from src.dax.subtotal_engine import (
        all_member_set_elements,
        lone_all_member_hierarchy,
    )

    lone_all = lone_all_member_hierarchy(axis_expr)
    if lone_all is not None:
        for reference in references:
            segments = reference.segments
            if (
                len(segments) == 3
                and all(segment.kind == "name" for segment in segments)
                and segments[2].text.strip().strip("()").casefold() == "all"
            ):
                hierarchy = _axis_hierarchy_uname(axis_expr, reference)
                if hierarchy:
                    result[hierarchy] = ("All", "members")
                break
    # Bug-10963: so is an All member written as one set of a CrossJoin. A
    # hierarchy the axis also asks members of keeps that request.
    for reference in all_member_set_elements(axis_expr):
        hierarchy = _axis_hierarchy_uname(axis_expr, reference)
        if hierarchy:
            result.setdefault(hierarchy, ("All", "members"))

    return result


def _extract_currentmember_ascendants(axis_expr: str) -> dict[str, str]:
    """Extract Ascendants([Dim].[Hier].CurrentMember) references from an axis expression."""
    result: dict[str, str] = {}
    expression = parse_mdx_expression(axis_expr)
    if expression.has_error:
        return result
    for call in expression.walk():
        if call.kind != "call" or call.name.casefold() != "ascendants":
            continue
        args = call.args()
        if len(args) != 1 or len(args[0]) != 1 or args[0][0].kind != "ref":
            continue
        reference = args[0][0]
        segments = reference.segments
        if (
            len(segments) != 3
            or any(segment.kind != "name" for segment in segments[:2])
            or segments[2].kind != "ident"
            or not segments[2].dotted
            or segments[2].text.casefold() != "currentmember"
        ):
            continue
        hierarchy = _axis_hierarchy_uname(axis_expr, reference)
        if hierarchy:
            result[hierarchy] = segments[0].text.strip()
    return result


def _extract_all_drilldown_members(axis_expr: str) -> dict[str, str]:
    """
    Extract ALL DrilldownLevel members from an axis expression.
    Returns dict: {hierarchy_unique_name: member_name}
    Handles: DrilldownLevel({[Dim].[Hier].[Member]})
    """
    result: dict[str, str] = {}
    expression = parse_mdx_expression(axis_expr)
    if expression.has_error:
        return result
    for call in expression.walk():
        if call.kind != "call" or call.name.casefold() != "drilldownlevel":
            continue
        args = call.args()
        if len(args) != 1 or len(args[0]) != 1 or args[0][0].kind != "set":
            continue
        set_items = args[0][0].items
        if len(set_items) != 1 or set_items[0].kind != "ref":
            continue
        reference = set_items[0]
        segments = reference.segments
        if len(segments) != 3 or any(segment.kind != "name" for segment in segments):
            continue
        hierarchy = _axis_hierarchy_uname(axis_expr, reference)
        if hierarchy:
            result[hierarchy] = segments[2].text.strip()
    return result


def _parse_where_measure(mdx: str, where_text: str | None = None) -> str | None:
    """The measure named first in the WHERE slicer (``WHERE ([Measures].[m], ...)``).

    Bug-8721 (L18): read from the MDX parser. Only a measure written as the
    slicer's first element counts. ``]]`` in the name reads as ``]`` (Bug-6717).
    ``where_text`` is the already-parsed slicer when the caller has it.
    """
    if where_text is None:
        where_text = parse_mdx(mdx).where_text
    nodes = parse_mdx_expression(where_text).nodes if where_text else ()
    if not nodes or nodes[0].kind != "ref":
        return None
    segs = nodes[0].segments
    if (
        len(segs) >= 2 and segs[0].kind == "name" and segs[0].text.lower() == "measures"
        and segs[1].kind == "name"
    ):
        return segs[1].text.strip()
    return None


def _extract_measure_names(expr: str) -> list[str]:
    """Extract measure references from an axis expression.

    Supports both ``[Measures].[name]`` and ``[Measures].name``: every
    bracketed reference first, then every bare one, each in text order.
    ``]]`` in a name reads as ``]`` (Bug-6717), so the names are the raw
    technical names used for model-metadata lookup.

    Bug-8721 (L18): references come from the MDX parser.
    """
    bracketed: list[str] = []
    bare: list[str] = []
    for ref in expression_references(expr):
        segs = ref.node.segments
        if ref.node.kind != "ref" or len(segs) < 2:
            continue
        if segs[0].kind != "name" or segs[0].text != "Measures":
            continue
        if segs[1].kind == "name":
            bracketed.append(segs[1].text.strip())
        elif segs[1].kind == "ident":
            bare.append(segs[1].text)
    names: list[str] = []
    for name in bracketed + bare:
        if name not in names:
            names.append(name)
    return names


def _criterion_only_measures(
    axis_exprs: tuple[str, ...], where_text: str | None,
) -> set[str]:
    """Measures the statement names only as the criterion of a set function.

    ``TopCount(<set>, 2, [Measures].[m])`` and ``Filter(<set>, [Measures].[m]
    > 5)`` read ``m`` to choose members; they do not ask for its values. A
    measure that is also a member of an axis set, or named in the slicer, is
    asked for.
    """
    named: set[str] = set()
    shown: set[str] = set(_extract_measure_names(where_text or ""))
    for axis_expr in axis_exprs:
        if not axis_expr:
            continue
        named.update(_extract_measure_names(axis_expr))
        shown.update(_extract_measure_names(_strip_predicate_measures(axis_expr)))
    return named - shown


def _parse_where_dimension_members(
    mdx: str, where_text: str | None = None, *, preserve_identity: bool = False,
) -> dict[str, str]:
    """Extract dimension member selections from the WHERE slicer.

    Returns dim name -> member caption, preserving [All] selections. Each
    ``[Dim].[Hier].[Member]`` run of a slicer reference counts once per
    dimension (first wins); ``]]`` in names reads as ``]`` (Bug-6746, the dim
    is compared with raw model dimension names downstream).

    Bug-8721 (L18): read from the parsed slicer (the statement's own WHERE,
    tuple or bare member), so ``[(All)]`` and nested tuples are read whole.
    ``where_text`` is the already-parsed slicer when the caller has it.
    The renderer requests the complete reference so a typed key, level and
    ancestor path survive until canonical member serialization.
    """
    filters: dict[str, str] = {}
    if where_text is None:
        where_text = parse_mdx(mdx).where_text
    if not where_text:
        return filters
    for ref in parse_mdx_expression(where_text).walk():
        if ref.kind != "ref":
            continue
        segs = ref.segments
        run = segs[:3]
        if len(run) < 3 or not all(
            x.kind == "name" and x.text for x in run
        ) or not (run[1].dotted and run[2].dotted):
            continue
        # Bug-10663: the member is the reference's last name or key, so a
        # level-qualified member ``[D].[H].[Year].&[2025]`` reads 2025, not
        # the level name.
        member_segs = [x for x in segs[2:] if x.kind in ("name", "key") and x.text]
        dim = segs[0].text.strip()
        member = member_segs[-1].text.strip().strip("()")
        if dim != "Measures" and dim not in filters:
            filters[dim] = ref.text if preserve_identity else member
    return filters


def _normalize_member_name(name: str) -> str:
    """Normalize a member name by stripping surrounding parentheses.
    Excel sends both [All] and [(All)] for the All member.
    The demo data uses "All" (without parens) as the member name.
    """
    if name.startswith("(") and name.endswith(")"):
        return name[1:-1]
    return name


def _hierarchy_data_levels(
    hier: str,
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_defs: list[dict[str, Any]] | None,
) -> list[str]:
    """Ordered data-level names (below the (All) level) of a `[Dim].[Hier]`.

    Mirrors the level metadata the MDSCHEMA_LEVELS / TREE_OP path uses so leaf
    determination on the MDX `.Children` axis path agrees with the discovery
    path (Bug-5431). Resolution order:

      1. A defined multi-level hierarchy whose name matches `Hier` — its
         ordered level names.
      2. A flat dimension's auto-hierarchy (`[Dim].[Dim]`) — the single data
         level named after the dimension.

    Returns an empty list when the hierarchy is unknown (the caller then makes
    no leaf claim and preserves existing behaviour).
    """
    m = re.match(rf'\[{_BB}\]\.\[{_BB}\]', hier)
    if not m:
        return []
    # Bug-6746: compared against RAW model dim/hierarchy names below, so unescape
    # ``]]`` -> ``]`` here.
    dim_name = _unbracket(m.group(1).strip())
    hier_name = _unbracket(m.group(2).strip())

    # 1. Defined hierarchy (multi-level) — match by hierarchy name.
    for h in hierarchy_defs or []:
        if str(h.get("name", "")).strip() != hier_name:
            continue
        levels = h.get("levels") or []
        ordered = sorted(levels, key=lambda item: int(item.get("ordinal", 0)))
        names = [str(item.get("name", "")).strip() for item in ordered]
        names = [n for n in names if n]
        if names:
            return names

    # 2. Flat dimension auto-hierarchy ([Dim].[Dim]) — one data level.
    #
    # Bug-5519 round-2 (Codex Finding 1): only the auto-hierarchy whose name
    # equals the dimension name is the flat dim's single level. An UNKNOWN
    # hierarchy over a known flat dim (`[year].[not_year]`) must NOT be treated
    # as that single level — it is unresolved, so we return [] ("unknown") and
    # the caller preserves the prior whole-level behaviour.
    if hier_name != dim_name:
        return []
    for d in dimensions_meta or []:
        if str(d.get("name", "")).strip() != dim_name:
            continue
        levels = d.get("levels") or []
        if levels and isinstance(levels[0], dict):
            ordered = sorted(levels, key=lambda item: int(item.get("ordinal", 0)))
            names = [str(item.get("name", "")).strip() for item in ordered]
            names = [n for n in names if n]
            if names:
                return names
        if levels:
            names = [str(x).strip() for x in levels if str(x).strip()]
            if names:
                return names
        # Flat dimension with no explicit level metadata: its single data
        # level is the dimension itself.
        return [dim_name]

    return []


def _defined_data_levels(
    hier: str,
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_defs: list[dict[str, Any]] | None,
) -> list[str]:
    """Data levels of ``[Dim].[Hier]`` as the MODEL defines them (Bug-9856).

    The rollup builders used to derive "is this a multi-level hierarchy" and
    "is this level the leaf" from the levels a single REQUEST registered, so
    a Bug-9764 first-level drill named Year ``[H].[H].[2025]`` and marked it a
    leaf, while Discover and the expanded request named the same member
    ``[H].[H].[Year].&[2025]`` with children. Identity is a property of the
    model, so it is read from the definition here. Empty when unknown.
    """
    return [
        name for name in _hierarchy_data_levels(hier, dimensions_meta, hierarchy_defs)
        if name.strip().lower() not in {"all", "(all)"}
    ]


def _flat_axis_level_identity(
    hier: str,
    dname: str,
    filter_spec: tuple[str, str] | None,
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_defs: list[dict[str, Any]] | None,
    requested_rollups: list | None = None,
    axis_expression: str = "",
) -> tuple[str, str, bool, bool]:
    """``(level_name, level_number, is_multi_level, has_children)`` for the
    members a non-rollup axis loop emits on ``hier`` (Bug-9856).

    A one-level hierarchy uses its declared level. A standalone attribute
    keeps its self-named level. A multi-level hierarchy answering ``[H].[H].[Level].Members`` must name that level:
    Excel binds cells only to levels MDSCHEMA_LEVELS advertised, and the
    member identity must be the ancestor-qualified form Discover emits. The
    row set for this shape carries no ancestor columns, so the parent stays
    the All member; the rollup builders own the expanded shapes.
    """
    from .member_uname import parse_member_uname

    defined = _defined_data_levels(hier, dimensions_meta, hierarchy_defs)
    if len(defined) > 1:
        planned = next((rollup for rollup in (requested_rollups or [])
                        if getattr(rollup, "named_members", False) and rollup.leaf_only and rollup.levels
                        and rollup.mdx_unique_name == hier), None)
        if planned is not None:
            # A coverage fallback changes how rows render, not the level a
            # declared named-member selection belongs to.
            filter_spec = (planned.levels[-1].name, "members")
    if (len(defined) > 1 and filter_spec and filter_spec[1] == "members"
            and isinstance(filter_spec[0], str)):
        wanted = filter_spec[0].strip().lower()
        for idx, name in enumerate(defined):
            if name.lower() == wanted:
                return name, str(idx + 1), True, idx < len(defined) - 1
    if len(defined) > 1 and axis_expression:
        # Frozen axes contain explicit tuples rather than .Members. Read the
        # level from those identities before selecting their canonical grammar.
        levels = {parse_member_uname(ref.node.text)[1].casefold()
                  for ref in expression_references(axis_expression)
                  if parse_member_uname(ref.node.text)[1]
                  and _axis_hierarchy_uname(axis_expression, ref.node) == hier}
        if len(levels) == 1:
            for idx, name in enumerate(defined):
                if name.casefold() in levels:
                    return name, str(idx + 1), True, idx < len(defined) - 1
    return (defined[0] if len(defined) == 1 else dname), "1", False, False


def _hierarchy_level_key_paths(
    hier: str,
    level_name: str,
    rows: list[dict[str, Any]],
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_defs: list[dict[str, Any]] | None,
) -> list[list[Any]] | None:
    """Distinct ancestor-first key paths of ``level_name`` present in ``rows``
    (Bug-9870 follow-on).

    Excel's "expand all" on a placed hierarchy sends the bare
    ``[H].[H].[City].Members``; the SQL translator groups by the level AND
    its ancestors, so every row carries the path. Discover names such a
    member ``[H].[H].[City].&[GB]&[London]`` with parent
    ``[H].[H].[Country].&[GB]``; the axis must say the same or Excel cannot
    place the city under its country. Returns None when the ancestor columns
    are not in the rows (a first-level request, or a hierarchy the map does
    not resolve), and the caller keeps the single-key form.
    """
    from shared.semantic.hierarchy_resolver import resolve_hierarchy_dimension_map

    m = re.match(rf'\[{_BB}\]\.\[{_BB}\]', hier)
    if not m:
        return None
    hier_name = _unbracket(m.group(2).strip())
    _, level_dim_map, _ = resolve_hierarchy_dimension_map(
        list(dimensions_meta or []), list(hierarchy_defs or []),
    )
    by_level = level_dim_map.get(hier_name.lower()) or {}
    data_levels = _defined_data_levels(hier, dimensions_meta, hierarchy_defs)
    lower = [n.lower() for n in data_levels]
    if level_name.lower() not in lower:
        return None
    depth = lower.index(level_name.lower())
    if depth == 0:
        return None
    dims = [by_level.get(n) for n in lower[: depth + 1]]
    if any(d is None for d in dims) or not rows or any(d not in rows[0] for d in dims):
        return None
    seen: set[tuple[tuple[type, Any], ...]] = set()
    out: list[list[Any]] = []
    for row in rows:
        path = tuple(row_member_key(row, d) for d in dims)
        identity = tuple(member_key_identity(value) for value in path)
        if identity not in seen:
            seen.add(identity)
            out.append(list(path))
    return out


def calc_hierarchy_level_dims(
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_defs: list[dict[str, Any]] | None,
) -> dict[str, list[str]]:
    """Each defined hierarchy's result columns, ancestor-first.

    A level's result column is the dimension its key resolves to (the same
    owner the translator uses); a level with no resolved dimension keeps its
    own name. The calculated-member evaluator and the denominator planner
    both read this one map, so they agree on which columns a hierarchy covers.
    """
    from shared.semantic.hierarchy_resolver import resolve_hierarchy_dimension_map

    _, level_dim_map, _ = resolve_hierarchy_dimension_map(
        list(dimensions_meta or []), list(hierarchy_defs or []),
    )
    result: dict[str, list[str]] = {}
    for definition in hierarchy_defs or []:
        name = str(definition.get("name", "")).strip()
        if not name:
            continue
        by_level = level_dim_map.get(name.lower()) or {}
        levels = [
            str(by_level.get(level_name.lower()) or level_name)
            for level_name in (
                str(level.get("name", "")).strip()
                for level in sorted(
                    definition.get("levels") or [],
                    key=lambda level: level.get("ordinal") or 0,
                )
            )
            if level_name
        ]
        if levels:
            result[name] = levels
    return result


def _hierarchy_level_dims(
    hier: str,
    level_name: str,
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_defs: list[dict[str, Any]] | None,
) -> list[str]:
    """Dimension column per data level, ancestor-first, down to ``level_name``."""
    from shared.semantic.hierarchy_resolver import resolve_hierarchy_dimension_map

    m = re.match(rf'\[{_BB}\]\.\[{_BB}\]', hier)
    if not m:
        return []
    _, level_dim_map, _ = resolve_hierarchy_dimension_map(
        list(dimensions_meta or []), list(hierarchy_defs or []),
    )
    by_level = level_dim_map.get(_unbracket(m.group(2).strip()).lower()) or {}
    lower = [n.lower() for n in _defined_data_levels(hier, dimensions_meta, hierarchy_defs)]
    if level_name.lower() not in lower:
        return []
    return [str(by_level.get(n, "")) for n in lower[: lower.index(level_name.lower()) + 1]]


def _member_children_resolution(
    hier: str,
    member_name: Any,
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_defs: list[dict[str, Any]] | None,
    member_level: str | None = None,
) -> str:
    """Classify a `[Dim].[Hier].[Member].Children` request.

    Returns one of:
      "all"     — the member is the (All) member; its children are the members
                  of the first (top) data level.
      "leaf"    — the member sits at the deepest data level of its hierarchy;
                  it has no level below, so `.Children` is the EMPTY set.
      "unknown" — the hierarchy/level structure could not be resolved, or the
                  member sits at an intermediate level. Preserve the existing
                  default rendering rather than guess.

    Root cause of Bug-5519: a leaf member's `.Children` previously fell through
    to the whole-level enumeration. Leaf-ness is decided from the hierarchy's
    level structure (the same metadata MDSCHEMA_LEVELS / TREE_OP uses), not by
    guessing.
    """
    # Bug-5519 round-2 (Codex Finding 3): the (All) member spelling is
    # case-insensitive — Excel/Power BI emit `[All]`, `[(All)]`, and clients
    # may lower-case to `[all]` / `[(all)]`. Normalise parens then compare
    # case-insensitively so an All member is never misclassified as a leaf.
    from src.dax.member_uname import is_all_member_token
    if is_all_member_token(member_name):
        return "all"
    levels = _hierarchy_data_levels(hier, dimensions_meta, hierarchy_defs)
    if not levels:
        return "unknown"

    # A canonical key-form member carries its level separately from its typed
    # scalar key. Use that owner metadata instead of normalizing the scalar.
    if member_level is not None:
        return "leaf" if member_level.casefold() == levels[-1].casefold() else "unknown"

    # A flat dimension has exactly one data level; any concrete member sits at
    # that single (deepest) level, so its children are empty.
    if len(levels) == 1:
        return "leaf"
    if not isinstance(member_name, str):
        return "unknown"

    # Multi-level hierarchy: identify which level the named member belongs to.
    # The named member's caption alone does not pin its level here (the axis
    # path carries only the caption), so without per-member level data we make
    # no leaf claim for intermediate names and preserve existing behaviour.
    return "unknown"




# Bug-10154: the MDDataSet element name and declared type of each intrinsic
# cell property (MS-SSAS mddataset CellInfo). VALUE carries no type: it is a
# variant, typed per cell with xsi:type.
_CELL_PROPERTY_ELEMENTS: dict[str, tuple[str, str | None]] = {
    "VALUE": ("Value", None),
    "FORMATTED_VALUE": ("FmtValue", "xs:string"),
    "FORMAT_STRING": ("FormatString", "xs:string"),
    "LANGUAGE": ("Language", "xs:unsignedInt"),
    "BACK_COLOR": ("BackColor", "xs:unsignedInt"),
    "FORE_COLOR": ("ForeColor", "xs:unsignedInt"),
    "FONT_FLAGS": ("FontFlags", "xs:int"),
    "FONT_NAME": ("FontName", "xs:string"),
    "FONT_SIZE": ("FontSize", "xs:unsignedShort"),
    "CELL_ORDINAL": ("CellOrdinal", "xs:unsignedInt"),
    "UPDATEABLE": ("Updateable", "xs:unsignedInt"),
    "ACTION_TYPE": ("ActionType", "xs:unsignedInt"),
}
_DEFAULT_CELL_PROPERTIES = ("VALUE", "FORMATTED_VALUE", "CELL_ORDINAL")


def _is_integer_calc_expression(expression: str) -> bool:
    """Whether a calculated body is an optional-sign whole-number literal."""
    node = parse_mdx_calc_expression(expression or "")
    if node is None:
        return False
    if node.kind == "string":
        raw = node.text.strip()
        if len(raw) >= 2 and raw[0] in "'\"" and raw[-1] == raw[0]:
            node = parse_mdx_calc_expression(decode_mdx_string(raw).strip())
    if node is None:
        return False
    signs = 0
    if node.kind == "unary":
        if node.name not in {"+", "-"} or len(node.items) != 1:
            return False
        node = node.items[0]
        signs += 1
    if node.kind != "number":
        return False
    digits = node.text.strip()
    if digits[:1] in {"+", "-"}:
        digits = digits[1:]
        signs += 1
    return signs <= 1 and bool(digits) and digits.isascii() and digits.isdecimal()


def _normalized_cell_property_name(token: str) -> str:
    name = (token or "").strip().strip("[]").strip().upper()
    return "FORMAT_STRING" if name == "FORMAT" else name


def requested_cell_properties(mdx: str) -> list[str]:
    """Bug-10154: the cell properties a statement asks for, in request order.

    SSAS returns only the properties named by ``CELL PROPERTIES``; without the
    clause the set is VALUE, FORMATTED_VALUE, CELL_ORDINAL. Excel's CUBE
    functions ask for VALUE alone and rejected a cellset that declared seven.
    VALUE is always kept first (every cell carries it; Mondrian does the same).
    ``FORMAT`` is the documented alias of FORMAT_STRING; unknown names are
    ignored.
    """
    try:
        requested = parse_mdx(mdx or "").cell_properties
    except Exception:
        # Direct response-builder callers may run after a parser outage; the
        # Execute admission owner turns that outage into a SOAP client fault.
        requested = None
    if requested is None:
        return list(_DEFAULT_CELL_PROPERTIES)
    props = ["VALUE"]
    for token in requested:
        name = _normalized_cell_property_name(token)
        if name in _CELL_PROPERTY_ELEMENTS and name not in props:
            props.append(name)
    return props


def _asks_cell_ordinal_only(mdx: str) -> bool:
    """True for ``CELL PROPERTIES CELL_ORDINAL`` alone (Bug-9883)."""
    try:
        requested = parse_mdx(mdx or "").cell_properties
    except Exception:
        requested = None
    return requested is not None and [
        _normalized_cell_property_name(token) for token in requested
    ] == ["CELL_ORDINAL"]


def non_empty_axes_for_response(
    parsed, *, has_measure_values: bool,
    member_only_probe: bool = False, ordinal_probe: bool = False,
) -> set[int]:
    """Cell-based pruning applies only to responses carrying requested measures."""
    if parsed is None or not has_measure_values or member_only_probe or ordinal_probe:
        return set()
    return {_AXIS_INDEX.get(axis.axis_name.replace(" ", "").upper())
            for axis in parsed.axes if axis.non_empty} - {None}


def _build_cell_info(cell_properties: list[str]) -> str:
    xml = '<CellInfo>'
    for prop in cell_properties:
        element, xsd_type = _CELL_PROPERTY_ELEMENTS[prop]
        type_attr = f' type="{xsd_type}"' if xsd_type else ''
        xml += f'<{element} name="{prop}"{type_attr}/>'
    return xml + '</CellInfo>'


def _drop_unrequested_cell_properties(
    cell_data: str, cell_properties: list[str],
) -> str:
    """Remove per-cell FmtValue / FormatString the statement did not request.

    The cell builders emit Value plus, for formatted measures, FmtValue and
    FormatString. A cell must carry only properties declared in CellInfo, so
    the ones not requested are dropped here, in one place for every builder.
    Their text is XML-escaped, so it never contains ``<``.
    """
    for prop in ("FORMATTED_VALUE", "FORMAT_STRING"):
        if prop not in cell_properties:
            element = _CELL_PROPERTY_ELEMENTS[prop][0]
            cell_data = re.sub(rf'<{element}>[^<]*</{element}>', '', cell_data)
    if "VALUE" not in cell_properties:
        cell_data = re.sub(r'<Value\b[^>]*/>|<Value\b[^>]*>[^<]*</Value>', '', cell_data)
    return cell_data


def _build_olap_info(
    cube: str,
    col_hierarchies: list[str],
    row_hierarchies: list[str],
    slicer_dims: list[str],
    slicer_measure: str | None,
    dims: dict[str, Any],
    dim_props: list[str],
    minimal_excel_props: bool = False,
    last_data_update: str | None = None,
    last_deployed_at: str | None = None,
    cell_properties: list[str] | None = None,
    col_axis_tuples: list[list[dict[str, str]]] | None = None,
    row_axis_tuples: list[list[dict[str, str]]] | None = None,
) -> str:
    """Build the OlapInfo section of the MDDataSet response.
    Order matches the MDDataSet schema: CubeInfo → AxesInfo → CellInfo.

    ``cell_properties`` (Bug-10154): the properties CellInfo declares, from
    ``requested_cell_properties``; defaults to the no-clause SSAS set.

    ``last_data_update`` (F-002-10): the model's real data-refresh time
    (``trust_meta.last_refreshed_at``). Excel / Power BI read CubeInfo
    ``LastDataUpdate`` as the honest data-freshness signal, so it must reflect
    when the underlying data was actually refreshed — NOT the static system
    metadata-config clock, which made stale (aggregate-served) pivots advertise
    themselves as fresh. When no model refresh time is available it falls back to
    the metadata stamp. ``LastSchemaUpdate`` is the date MDSCHEMA_CUBES gives,
    from the model's latest deployment (Bug-19606).
    """
    xml = '<OlapInfo>'

    # CubeInfo
    _schema_ts = schema_update_stamp(last_deployed_at)
    _data_ts = _normalize_cube_timestamp(last_data_update) or _meta_modified()
    xml += (
        f'<CubeInfo><Cube>'
        f'<CubeName>{_xe(cube)}</CubeName>'
        f'<LastDataUpdate xmlns="http://schemas.microsoft.com/analysisservices/2003/engine">'
        f'{_xe(_data_ts)}</LastDataUpdate>'
        f'<LastSchemaUpdate xmlns="http://schemas.microsoft.com/analysisservices/2003/engine">'
        f'{_xe(_schema_ts)}</LastSchemaUpdate>'
        f'</Cube></CubeInfo>'
    )

    # AxesInfo
    xml += '<AxesInfo>'

    # An empty tuple list is different from None: it declares an explicitly
    # requested axis that currently has no positions.
    if col_hierarchies or col_axis_tuples is not None:
        xml += '<AxisInfo name="Axis0">'
        for hier in col_hierarchies:
            xml += _hierarchy_info(
                hier,
                [] if hier == "[Measures]" else dim_props,
                minimal_excel_props=minimal_excel_props,
            )
        xml += '</AxisInfo>'

    if row_hierarchies or row_axis_tuples is not None:
        xml += '<AxisInfo name="Axis1">'
        for hier in row_hierarchies:
            xml += _hierarchy_info(
                hier,
                [] if hier == "[Measures]" else dim_props,
                minimal_excel_props=minimal_excel_props,
            )
        xml += '</AxisInfo>'

    # Slicer axis info (non-queried dims + measures if not on an axis)
    xml += '<AxisInfo name="SlicerAxis">'
    if slicer_measure:
        xml += _hierarchy_info(
            "[Measures]",
            [],
            minimal_excel_props=minimal_excel_props,
        )
    for dname in slicer_dims:
        dim = dims[dname]
        hier = dim["hierarchy"]
        xml += _hierarchy_info(
            hier,
            [],
            minimal_excel_props=minimal_excel_props,
        )
    xml += '</AxisInfo>'

    xml += '</AxesInfo>'

    # CellInfo: only the requested cell properties (Bug-10154).
    xml += _build_cell_info(
        cell_properties or list(_DEFAULT_CELL_PROPERTIES)
    )

    xml += '</OlapInfo>'
    return xml


def _parse_dimension_properties(mdx: str) -> list[dict[str, str | None]]:
    """Extract property tags from parser-owned axis declarations.

    Keep the requested token in ``name_attr``. A four-part scoped
    property carries its hierarchy; other supported forms use their final name.
    """
    from src.dax.mdx_statement import _parse_mdx_without_comments

    parsed = _parse_mdx_without_comments(mdx)
    props: list[dict[str, str | None]] = []
    seen: set[tuple[str | None, str]] = set()
    if parsed.has_error:
        return props
    axes = []
    scope = parsed
    while scope is not None:
        axes.extend(scope.axes)
        scope = scope.subselect
    for axis in axes:
        for token in axis.dim_properties:
            property_expr = parse_mdx_expression(token)
            if property_expr.has_error or len(property_expr.nodes) != 1:
                continue
            property_node = property_expr.nodes[0]
            hierarchy: str | None = None
            if property_node.kind == "ref" and property_node.segments:
                segments = property_node.segments
                bare = segments[-1].text.strip()
                if len(segments) == 4 and all(
                    segment.kind == "name" for segment in segments
                ):
                    hierarchy = _axis_hierarchy_uname(token, property_node)
            elif property_node.kind == "name":
                bare = property_node.text.strip()
            else:
                continue
            key = (hierarchy, bare)
            if bare and key not in seen:
                seen.add(key)
                props.append({"tag": bare, "name_attr": token, "hierarchy": hierarchy})
    return props


# Type and default value for each known dimension property
_DIM_PROP_TYPES: dict[str, tuple[str, str]] = {
    "PARENT_UNIQUE_NAME": ("xs:string", ""),
    "HIERARCHY_UNIQUE_NAME": ("xs:string", ""),
    "MEMBER_TYPE": ("xs:int", "1"),
    "MEMBER_ORDINAL": ("xs:unsignedInt", "0"),
    "CHILDREN_CARDINALITY": ("xs:unsignedInt", "0"),
    "MEMBER_KEY": ("xs:string", ""),
    "MEMBER_VALUE": ("xs:string", ""),
    # UNIQUE_NAME is the member's unique name — same as UName element
    "UNIQUE_NAME": ("xs:string", ""),
    "MEMBER_UNIQUE_NAME": ("xs:string", ""),
    "MEMBER_NAME": ("xs:string", ""),
    "MEMBER_CAPTION": ("xs:string", ""),
    "LEVEL_UNIQUE_NAME": ("xs:string", ""),
    "LEVEL_NUMBER": ("xs:int", "0"),
    "DISPLAY_INFO": ("xs:unsignedInt", "0"),
}


def _hierarchy_info(
    hier: str,
    dim_props: list[dict[str, str | None]],
    minimal_excel_props: bool = False,
) -> str:
    """Build a HierarchyInfo element for AxesInfo.
    Declares all standard properties plus any DIMENSION PROPERTIES
    requested in the MDX."""
    h = _xe(hier)
    xml = f'<HierarchyInfo name="{h}">'
    xml += f'<UName name="{h}.[MEMBER_UNIQUE_NAME]" type="xs:string"/>'
    xml += f'<Caption name="{h}.[MEMBER_CAPTION]" type="xs:string"/>'
    xml += f'<LName name="{h}.[LEVEL_UNIQUE_NAME]" type="xs:string"/>'
    xml += f'<LNum name="{h}.[LEVEL_NUMBER]" type="xs:int"/>'
    xml += f'<DisplayInfo name="{h}.[DISPLAY_INFO]" type="xs:unsignedInt"/>'
    emitted: set[str] = {
        "MEMBER_UNIQUE_NAME",
        "MEMBER_CAPTION",
        "LEVEL_UNIQUE_NAME",
        "LEVEL_NUMBER",
        "DISPLAY_INFO",
    }

    if hier != "[Measures]":
        if minimal_excel_props:
            # Excel compatibility mode: keep the base member metadata minimal
            # and rely on DIMENSION PROPERTIES for additional attributes.
            xml += f'<MEMBER_TYPE name="{h}.[MEMBER_TYPE]" type="xs:int"/>'
            emitted.update({"MEMBER_TYPE"})
        else:
            xml += f'<PARENT_UNIQUE_NAME name="{h}.[PARENT_UNIQUE_NAME]" type="xs:string"/>'
            xml += f'<HIERARCHY_UNIQUE_NAME name="{h}.[HIERARCHY_UNIQUE_NAME]" type="xs:string"/>'
            xml += f'<MEMBER_TYPE name="{h}.[MEMBER_TYPE]" type="xs:int"/>'
            emitted.update(
                {
                    "PARENT_UNIQUE_NAME",
                    "HIERARCHY_UNIQUE_NAME",
                    "MEMBER_TYPE",
                }
            )
            xml += f'<MEMBER_ORDINAL name="{h}.[MEMBER_ORDINAL]" type="xs:unsignedInt"/>'
            xml += f'<CHILDREN_CARDINALITY name="{h}.[CHILDREN_CARDINALITY]" type="xs:unsignedInt"/>'
            xml += f'<MEMBER_KEY name="{h}.[MEMBER_KEY]" type="xs:string"/>'
            xml += f'<MEMBER_VALUE name="{h}.[MEMBER_VALUE]" type="xs:string"/>'
            xml += f'<MEMBER_NAME name="{h}.[MEMBER_NAME]" type="xs:string"/>'
            emitted.update(
                {
                    "MEMBER_ORDINAL",
                    "CHILDREN_CARDINALITY",
                    "MEMBER_KEY",
                    "MEMBER_VALUE",
                    "MEMBER_NAME",
                }
            )

    for prop_info in dim_props:
        prop_hier = prop_info.get("hierarchy")
        if prop_hier and prop_hier != hier:
            continue
        prop = prop_info["tag"]
        if prop in emitted:
            continue
        # The `name` attribute identifies the property in the AxisInfo
        # declaration. Pre-Bug-XMLA-001 we passed through the exact MDX
        # token (e.g. `[X].[X].[(All)].[MEMBER_KEY]`), which scoped the
        # property to the (All) level. When the response actually contains
        # leaf-level members rather than the (All) member, MSOLAP rejects
        # the schema mismatch. Always declare the property at the
        # hierarchy level — it then applies to whatever members the
        # response returns.
        name_attr = f"{hier}.[{prop}]"

        xsd_type = _DIM_PROP_TYPES.get(prop, ("xs:string", ""))[0]
        xml += f'<{prop} name="{_xe(name_attr)}" type="{xsd_type}"/>'
        emitted.add(prop)

    xml += '</HierarchyInfo>'
    return xml


def _build_cross_product_tuples(
    hierarchies: list[str],
    members: list[dict],
    ranked_members: dict[str, int] | None = None,
    *,
    domains: dict[str, CrossJoinDomain] | None = None,
    max_positions: int | None = None,
) -> list[list[dict]]:
    """
    For a CrossJoin axis, build the cartesian product of members across hierarchies.
    Returns a list of tuples, each tuple being a list of one member per hierarchy.
    """
    # Group members by hierarchy preserving order
    by_hier: dict[str, list[dict]] = {h: [] for h in hierarchies}
    for m in members:
        h = m["hierarchy"]
        if h in by_hier:
            by_hier[h].append(m)

    # Every requested hierarchy is a factor, including complete empty domains.
    groups = [by_hier[h] for h in hierarchies]
    if not groups:
        return []
    if domains:
        groups = [
            _crossjoin_literal_members(group, domains[hierarchy])
            if hierarchy in domains and domains[hierarchy].members else group
            for hierarchy, group in zip(hierarchies, groups)
        ]
    elif ranked_members:
        for group in groups:
            # Stable sorting leaves the other hierarchies in their own order.
            group.sort(key=lambda member: ranked_members.get(member["uname"], len(ranked_members)))
    if max_positions is not None and math.prod(map(len, groups)) > max_positions:
        raise ValueError("Plain CrossJoin exceeds the configured result row limit.")

    return [list(combo) for combo in product(*groups)]


def _written_member_lookup(members: list[dict]):
    """A function from a written member name to its member among *members*.

    A member of a known level that has no row is built from its written name.
    """
    by_hierarchy: dict[str, list[dict]] = {}
    for member in members:
        by_hierarchy.setdefault(member["hierarchy"].casefold(), []).append(member)

    def identity(uname: str) -> tuple:
        hierarchy, _level, grammar, keys = parse_member_uname(uname)
        kind = grammar if grammar in {"measure", "all", "invalid"} else "member"
        return hierarchy.casefold(), kind, tuple(map(member_key_identity, keys))

    known = {identity(member["uname"]): member for member in members}
    paths = {
        hierarchy: [tuple(parse_member_uname(member["uname"])[3]) for member in group]
        for hierarchy, group in by_hierarchy.items()
    }

    def key_at_level(key: Any, others: set[Any], typed: tuple[bool, ...]) -> Any:
        try:
            return resolve_legacy_member_key_path(
                (key,), row_paths=[(other,) for other in others], typed_key_mask=typed,
            )[0]
        except ValueError:
            return key

    def member_of(uname: str) -> dict | None:
        member = known.get(identity(uname))
        if member is not None:
            return member
        hierarchy, _level, grammar, keys = parse_member_uname(uname)
        sample = by_hierarchy.get(hierarchy.casefold(), [{}])[0]
        same_depth = [path for path in paths.get(hierarchy.casefold(), ()) if len(path) == len(keys)]
        if grammar not in {"key", "caption"} or not same_depth:
            return None
        typed = member_uname_typed_key_mask(uname)
        try:
            keys = resolve_legacy_member_key_path(
                tuple(keys), row_paths=same_depth, typed_key_mask=typed, require_match=True,
            )
        except ValueError:
            # No row holds this member. Each key still takes the type that the
            # same key has in the other members of its level.
            keys = [key_at_level(key, {path[depth] for path in same_depth}, typed[depth:depth + 1])
                    for depth, key in enumerate(keys)]
        level = parse_member_uname(sample["uname"])[1]
        name = canonical_member_uname(
            sample["hierarchy"], level or "", list(keys), is_multi_level=level is not None,
        )
        found = known.get(identity(name))
        if found is None:
            ancestors = list(sample.get("dim_values") or {})
            found = {
                **sample, "uname": name, "name": keys[-1], "key": keys[-1],
                "caption": effective_member_caption(None, keys[-1]), "member_ordinal": len(known),
            }
            if ancestors:
                parent_level = parse_member_uname(sample["parent"])[1]
                found["dim_values"] = dict(zip(ancestors, keys[:-1]))
                found["parent"] = _path_qualified_uname(sample["hierarchy"], parent_level, list(keys[:-1]))
        known[identity(uname)] = known[identity(name)] = found
        return found

    return member_of


def _written_axis_tuples(
    axis_expr: str, hierarchies: list[str], members: list[dict],
) -> list[list[dict]] | None:
    """The tuples of an axis written as a list of points, each at its place.

    A repeated tuple has two positions. A member without rows for the requested
    measures is not among ``members``; its tuple keeps its position, and the
    cell builder leaves the cell empty, because Excel takes the answer of each
    cell from the position it wrote.
    """
    points = written_points(axis_expr)
    if not points or {member["hierarchy"].casefold() for member in members} != {
        hierarchy.casefold() for hierarchy in hierarchies
    }:
        return None

    member_of = _written_member_lookup(members)
    tuples: list[list[dict]] = []
    for point in points:
        placed = {
            member["hierarchy"].casefold(): member
            for member in map(member_of, point) if member is not None
        }
        if len(placed) != len(hierarchies):
            # Never answer with another list than the one that was written.
            raise ValueError("A member of the requested list could not be placed. Select the member again.")
        tuples.append([placed[hierarchy.casefold()] for hierarchy in hierarchies])
    return tuples


def _crossjoin_literal_members(
    members: list[dict], domain: CrossJoinDomain, *, require_all: bool = False,
) -> list[dict]:
    """Order a governed domain by the authored set or by its hierarchy order."""
    if not members and not require_all:
        return []

    def identity(path):
        return tuple(map(member_key_identity, path))

    by_path = {}
    legacy_paths: dict[tuple[str, ...], list[tuple[Any, ...]]] = {}
    for member in members:
        _, _, _, path = parse_member_uname(member["uname"])
        by_path[identity(path)] = member
        if not any(isinstance(part, CalculatedGroupKey) for part in path):
            legacy_paths.setdefault(tuple(map(str, path)), []).append(tuple(path))

    ordered = []
    seen = set()
    unresolved = False
    for index, ref in enumerate(domain.members):
        calc_path = (
            domain.calculated_paths[index]
            if index < len(domain.calculated_paths)
            else (
                (domain.calculated_names[index],)
                if index < len(domain.calculated_names)
                else None
            )
        )
        if calc_path is not None:
            path = calc_path
            if len(path) > 1 and identity(path) not in by_path:
                group_id = member_key_identity(path[-1])
                group_ancestors = [
                    tuple(candidate[:-1])
                    for candidate in (
                        parse_member_uname(member["uname"])[3] for member in members
                    )
                    if len(candidate) == len(path)
                    and member_key_identity(candidate[-1]) == group_id
                ]
                mask = member_uname_typed_key_mask(ref)
                anc_mask = mask[:-1] if len(mask) == len(path) else (False,) * (len(path) - 1)
                if group_ancestors and not all(anc_mask):
                    resolved_anc = resolve_legacy_member_key_path(
                        path[:-1], row_paths=group_ancestors, typed_key_mask=anc_mask,
                    )
                    path = (*resolved_anc, path[-1])
        else:
            _, _, _, path = parse_member_uname(ref)
            if not member_uname_has_typed_key(ref):
                candidates = legacy_paths.get(tuple(map(str, path)))
                if candidates:
                    path = resolve_legacy_member_key_path(path, row_paths=candidates)
        key = identity(path)
        if key not in by_path:
            unresolved = True
        elif not domain.distinct or key not in seen:
            ordered.append(by_path[key])
            seen.add(key)
    if len(seen) != len(by_path) or (require_all and unresolved):
        raise ValueError("A ranked CrossJoin could not resolve its explicit members in the governed domain.")
    if domain.hierarchy_order:
        natural = {member["uname"]: index for index, member in enumerate(members)}
        ordered.sort(key=lambda member: natural[member["uname"]])
    return ordered


def _lone_all_members(
    hierarchies: list[str], members: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Hierarchies whose axis set is their All member alone, with that member.

    Bug-9776: an ``[H].[(All)].Members`` set is the single All member and the
    SQL does not group by it, so the result rows carry no value for it. Each
    tuple of a cross-joined axis then holds the All member in that position.
    """
    by_hier: dict[str, list[dict[str, Any]]] = {}
    for m in members:
        by_hier.setdefault(m.get("hierarchy", ""), []).append(m)
    return {
        h: by_hier[h][0]
        for h in hierarchies
        if len(by_hier.get(h, [])) == 1
        and by_hier[h][0].get("uname") == synthetic_all_member_uname(h)
    }


def _axis_member_data_column(member: dict[str, Any], hierarchy_column: str) -> str:
    """Resolve a member leaf level to its physical result-row column.

    A hierarchy can be named Calendar while its deepest selected level is
    Month. The query result carries the level columns, not necessarily a
    column named after the hierarchy. lname is the canonical level identity
    attached to axis members; flat hierarchies resolve to their own column.
    """
    key_column = member.get("key_column")
    if isinstance(key_column, str) and key_column:
        return key_column
    lname = str(member.get("lname") or "")
    match = re.search(r"\.\[((?:[^\]]|\]\])*)\]$", lname)
    return _unbracket(match.group(1)) if match else hierarchy_column


def _build_existing_axis_tuples(
    hierarchies: list[str],
    rows: list[dict[str, Any]],
    all_members: dict[str, dict[str, Any]] | None = None,
    axis_members: list[dict[str, Any]] | None = None,
    ranked_members: dict[str, int] | None = None,
) -> list[list[dict[str, str]]] | None:
    """Build only the tuples that actually exist in the result rows for a multi-hierarchy axis.

    Bug-XMLA-003 fix: every member carries a unique ``member_ordinal``
    within its hierarchy (0, 1, 2, ... in first-appearance order), a
    full ``name``/``key``/``parent`` triple, and a ``children_cardinality``
    of zero. Without these, a CrossJoin axis with repeated members
    (which is normal — e.g. ``AE`` appearing in three tuples because
    of three customer segments) causes Excel's MSOLAP client to crash
    with ``RPC failed`` because the response violates an internal
    uniqueness invariant it assumes for tuple member dictionaries.

    The cartesian tuple list itself is still built from the result
    rows so only the combinations Excel will actually render are
    included (``NonEmpty`` semantics).

    Bug-9246 / F-002-01 / XLC-01: an axis that includes ``[Measures]``
    cannot be reconstructed from result-row columns (``row.get("Measures")``
    is always None, so every row was marked invalid and this function
    returned ``[]``). Callers treat ``[]`` as a real empty tuple list and
    emit empty Axis0 plus ``xsi:nil`` cells. Return ``None`` instead so
    both callers fall back to the member cross-product. Dim-only axes
    keep NonEmpty row-derived tuples.

    ``all_members`` (``_lone_all_members``) holds the hierarchies whose set is
    the All member alone; every tuple takes that member in their position.
    """
    if any("[Measures]" in h for h in hierarchies):
        if ranked_members and axis_members and any(m["uname"] in ranked_members for m in axis_members):
            # Publish one Cartesian order for both the XML axis and cell lookup.
            return _build_cross_product_tuples(hierarchies, axis_members, ranked_members)
        return None
    all_members = all_members or {}

    # Assign each distinct value within each hierarchy a stable
    # first-appearance ordinal. Two tuples that share the same
    # country_code member emit the same ordinal for that slot.
    ordinal_by_member: dict[tuple[str, tuple[type, Any]], int] = {}
    ordinal_counter: dict[str, int] = {}

    tuples: list[list[dict[str, str]]] = []
    seen: set[tuple[Any, ...]] = set()
    for row in rows:
        members: list[dict[str, str]] = []
        key_parts: list[Any] = []
        valid = True
        for hier in hierarchies:
            if hier in all_members:
                members.append(dict(all_members[hier]))
                key_parts.append(all_members[hier]["uname"])
                continue
            dim_match = re.match(rf'\[{_BB}\]', hier)
            if not dim_match:
                valid = False
                break
            # Bug-6746: dname keys into the raw result row, so unescape.
            dname = _unbracket(dim_match.group(1).strip())
            if axis_members is not None:
                candidates = []
                for member in axis_members:
                    if member.get("hierarchy") != hier:
                        continue
                    leaf_column = _axis_member_data_column(member, dname)
                    if leaf_column not in row:
                        continue
                    value = row_member_key(row, leaf_column)
                    if not member_key_paths_equal([member.get("key", member.get("caption"))], [value]):
                        continue
                    if not all(
                        name in row and member_key_paths_equal([row_member_key(row, name)], [key])
                        for name, key in (member.get("dim_values") or {}).items()
                    ):
                        continue
                    candidates.append(member)
                if len(candidates) != 1:
                    raise ValueError("An existing axis coordinate requires one complete canonical member identity.")
                members.append(dict(candidates[0]))
                key_parts.append(candidates[0]["uname"])
                continue
            if dname not in row:
                valid = False
                break
            value = row_member_key(row, dname)
            identity = member_key_identity(value)
            key_parts.append(identity)

            ord_key = (hier, identity)
            if ord_key not in ordinal_by_member:
                ordinal_by_member[ord_key] = ordinal_counter.get(hier, 0)
                ordinal_counter[hier] = ordinal_counter.get(hier, 0) + 1
            member_ordinal = ordinal_by_member[ord_key]

            members.append({
                "hierarchy": hier,
                "uname": canonical_member_uname(
                    hier, dname, [value], is_multi_level=False,
                ),
                "name": BLANK_MEMBER if value is None or value is JSON_NULL_MEMBER or value == "" else str(value),
                "key": value,
                "caption": BLANK_MEMBER if value is None or value is JSON_NULL_MEMBER or value == "" else str(value),
                "lname": f"{hier}.[{dname}]",
                "lnum": "1",
                "parent": synthetic_all_member_uname(hier),
                "has_children": False,
                "member_type": 1,
                "member_ordinal": member_ordinal,
                "children_cardinality": 0,
            })
        key = tuple(key_parts)
        if valid and key not in seen:
            seen.add(key)
            tuples.append(members)
    if ranked_members and any(m["uname"] in ranked_members for m in axis_members or ()):
        tuples.sort(key=lambda position: tuple(
            ranked_members.get(m["uname"], int(m.get("member_ordinal") or 0))
            for m in position
        ))
    return tuples


def _excel_all_caption_hierarchies(
    client_app_name: str | None,
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_defs: list[dict[str, Any]] | None,
) -> frozenset[str]:
    """Bug-9861: wire hierarchies whose synthetic All member Discover captions
    ``All`` for Excel (``mdschema._excel_flat_all_member_caption``: Excel
    client + standalone attribute). Execute must emit the same caption for the
    same unique name; the default is ``All <dimension>``."""
    from src.dax.cube_model import (
        build_cube_dimensions,
        hierarchy_unique_name_for,
        is_excel_xmla_client,
        is_standalone_attribute,
    )

    if not is_excel_xmla_client(client_app_name=client_app_name):
        return frozenset()
    return frozenset(
        hierarchy_unique_name_for(d)
        for d in build_cube_dimensions(
            list(dimensions_meta or []), list(hierarchy_defs or []),
        )
        if is_standalone_attribute(d)
    )


def _apply_excel_all_captions(
    members: list[dict[str, Any]], hierarchies: frozenset[str],
) -> None:
    """Set caption ``All`` on synthetic All members of *hierarchies* (Bug-9861)."""
    if not hierarchies:
        return
    for m in members:
        hier = m.get("hierarchy")
        if hier in hierarchies and m.get("uname") == synthetic_all_member_uname(hier):
            m["caption"] = "All"


def _build_axes(
    col_hierarchies: list[str],
    col_members: list[dict],
    row_hierarchies: list[str],
    row_members: list[dict],
    slicer_dims: list[str],
    slicer_measure: str | None,
    dims: dict[str, Any],
    measures: dict[str, Any],
    dim_props: list[str] | None = None,
    axis_format: str | None = None,
    col_axis_tuples: list[list[dict[str, str]]] | None = None,
    row_axis_tuples: list[list[dict[str, str]]] | None = None,
    minimal_excel_props: bool = False,
    measure_caption_map: dict[str, str] | None = None,
    excel_all_caption_hiers: frozenset[str] = frozenset(),
) -> str:
    """Build the Axes section of the MDDataSet response."""
    dp = dim_props or []
    axis_fmt = (axis_format or "").strip().lower()
    # Keep single-hierarchy axes as Members by default. Only explicit
    # TupleFormat/CustomFormat requests should force tuple payloads.
    use_tuple_format = axis_fmt in ("tupleformat", "customformat") or minimal_excel_props
    xml = '<Axes>'

    # Axis0 (columns)
    if col_hierarchies:
        if len(col_hierarchies) > 1 or use_tuple_format:
            xml += '<Axis name="Axis0"><Tuples>'
            tuples = col_axis_tuples if col_axis_tuples is not None else (
                _build_cross_product_tuples(col_hierarchies, col_members)
                if len(col_hierarchies) > 1
                else [[m] for m in col_members]
            )
            for members in tuples:
                xml += _member_tuple(members, dp, minimal_excel_props=minimal_excel_props)
            xml += '</Tuples></Axis>'
        else:
            xml += f'<Axis name="Axis0"><Members Hierarchy="{_xe(col_hierarchies[0])}">'
            # Subtotal producers may supply canonical tuples instead of the
            # flat list. A single-hierarchy tuple has exactly one member in
            # ClusterFormat too; keep the same identity and cell position.
            members = [t[0] for t in col_axis_tuples] if col_axis_tuples is not None else col_members
            for m in members:
                xml += _member_xml(m, dp, minimal_excel_props=minimal_excel_props)
            xml += '</Members></Axis>'
    elif col_axis_tuples is not None:
        # Preserve an explicit empty axis even though it has no hierarchy.
        xml += '<Axis name="Axis0"><Tuples></Tuples></Axis>'

    # Axis1 (rows)
    if row_hierarchies:
        if len(row_hierarchies) > 1 or use_tuple_format:
            xml += '<Axis name="Axis1"><Tuples>'
            tuples = row_axis_tuples if row_axis_tuples is not None else (
                _build_cross_product_tuples(row_hierarchies, row_members)
                if len(row_hierarchies) > 1
                else [[m] for m in row_members]
            )
            for members in tuples:
                xml += _member_tuple(members, dp, minimal_excel_props=minimal_excel_props)
            xml += '</Tuples></Axis>'
        else:
            xml += f'<Axis name="Axis1"><Members Hierarchy="{_xe(row_hierarchies[0])}">'
            members = [t[0] for t in row_axis_tuples] if row_axis_tuples is not None else row_members
            for m in members:
                xml += _member_xml(m, dp, minimal_excel_props=minimal_excel_props)
            xml += '</Members></Axis>'
    elif row_axis_tuples is not None:
        xml += '<Axis name="Axis1"><Tuples></Tuples></Axis>'

    # SlicerAxis
    slicer_members = []
    if slicer_measure:
        slicer_members.append({
            "hierarchy": "[Measures]",
            "uname": f"[Measures].[{_escape_mdx_bracket(slicer_measure)}]",
            "name": slicer_measure,
            # Bug-9247: the slicer shows the same display caption as an axis.
            "caption": (measure_caption_map or {}).get(slicer_measure, slicer_measure),
            "lname": MEASURES_LEVEL_UNIQUE_NAME,
            "lnum": 0,
            "has_children": False,
            "parent": "",
            "member_type": 3,
        })
    for dname in slicer_dims:
        dim = dims[dname]
        hier = dim["hierarchy"]
        first_member = (
            dim["members"][0]
            if dim["members"]
            else {"name": "All", "level": "(All)", "member_type": 2}
        )
        if first_member.get("uname"):
            _apply_excel_all_captions([first_member], excel_all_caption_hiers)
            slicer_members.append(first_member)
            continue
        first_member_name = str(first_member["name"])
        is_all = str(first_member.get("member_type", "")) == "2"
        if is_all:
            slicer_members.append(
                synthetic_all_member_metadata(
                    hier,
                    dname,
                    children_cardinality=first_member.get("children_cardinality", 0),
                    caption="All" if hier in excel_all_caption_hiers else None,
                )
            )
        else:
            mlevel = first_member.get("level", dname)
            slicer_members.append({
                "hierarchy": hier,
                "uname": canonical_member_uname(
                    hier, str(mlevel), [first_member_name], is_multi_level=False,
                ),
                "caption": first_member.get("caption", first_member_name),
                "lname": f'{hier}.[{mlevel}]',
                "lnum": 0,
                "has_children": False,
                "parent": synthetic_all_member_uname(hier),
                "member_type": 1,
                "children_cardinality": first_member.get("children_cardinality", 0),
            })
        
    if slicer_members:
        xml += '<Axis name="SlicerAxis"><Tuples>'
        xml += _member_tuple(slicer_members, [], minimal_excel_props=minimal_excel_props)
        xml += '</Tuples></Axis>'
    else:
        xml += '<Axis name="SlicerAxis"></Axis>'

    xml += '</Axes>'
    return xml


def _member_tuple(
    members: list[dict],
    dp: list[dict[str, str | None]],
    minimal_excel_props: bool = False,
) -> str:
    """
    Build a Tuple element containing one or more Member elements.
    Emits all DIMENSION PROPERTIES declared in dim_props so MSOLAP's
    MoveToHierProperty can find every property it expects.

    CRITICAL: Every property declared in HierarchyInfo MUST appear on every
    Member element in the same axis — even if the value is empty. Omitting
    a declared property causes MSOLAP's MoveToHierProperty to crash.
    """
    xml = '<Tuple>'
    for member in members:
        xml += _member_xml(member, dp, minimal_excel_props=minimal_excel_props)
    xml += '</Tuple>'
    return xml


def _member_xml(
    member: dict,
    dp: list[dict[str, str | None]],
    minimal_excel_props: bool = False,
) -> str:
    """Build a single Member element."""
    hier = member["hierarchy"]
    is_measure = "[Measures]" in hier
    # Bug-9781: DISPLAY_INFO is a BIT FIELD, not a magic constant. Per the XMLA
    # spec: bits 0-15 carry the member's CHILDREN CARDINALITY, 0x10000 is
    # DRILLED_DOWN, 0x20000 is PARENT_SAME_AS_PREV. The previous value was the
    # literal `131076` for every member with children -- copied from OlaPy with
    # no Tessallite rationale, exactly like the ALL_MEMBER suppression that
    # turned out to be Bug-9772's root cause. Decoded, that constant asserted
    # three things at once, two of them false and one of them false-by-default:
    #
    #   0x20000  PARENT_SAME_AS_PREV, set UNCONDITIONALLY -- necessarily wrong
    #            for the first member of every group, which is precisely where a
    #            client decides a new group (and therefore a subtotal boundary)
    #            begins.
    #   0x00004  a hard-coded FOUR children, regardless of the real count.
    #   DRILLED_DOWN NEVER set -- so the client was told no member was expanded
    #            even in a response that carries that member's children.
    #
    # Now derived from the member itself. `children_cardinality` counts the
    # children actually present in THIS response (see the post-pass in the axis
    # builders), so a non-zero count is exactly the condition under which
    # DRILLED_DOWN is true. PARENT_SAME_AS_PREV is deliberately NOT set: it is
    # a positional hint about the PRECEDING tuple, and this function sees one
    # member with no cross-tuple context. Omitting an optional hint is truthful;
    # asserting it unconditionally is not.
    has_children = member.get("has_children", False)
    try:
        _cc = int(member.get("children_cardinality", 0) or 0)
    except (TypeError, ValueError):
        _cc = 0
    if _cc > 0:
        display_info = str(0x10000 | min(_cc, 0xFFFF))
    elif has_children:
        # Expandable, but this response carries no children for it, so the true
        # count is unknown here. Report 1 -- the boolean we DO know ("not a
        # leaf") in the field the client reads -- without claiming DRILLED_DOWN.
        display_info = "1"
    else:
        display_info = "0"

    member_ordinal = member.get("member_ordinal", 0)
    member_key = member.get("key", member["caption"])
    member_value = member.get("value", member_key)
    member_caption = member["caption"]
    if isinstance(member_key, CalculatedGroupKey):
        member_key = member_key.name
    if isinstance(member_value, CalculatedGroupKey):
        member_value = member_value.name
    if member_key is JSON_NULL_MEMBER or member_value is JSON_NULL_MEMBER:
        # JSON null has its own unique name; presentation properties stay blank,
        # matching Discover and keeping SQL NULL distinct through the member key.
        member_key = member_value = member_caption = BLANK_MEMBER
    if member.get("member_type", 1) == 1 and not is_measure:
        _, level, _, _ = parse_member_uname(member["uname"])
        member_name = data_member_name(
            member.get("key", member_caption), member_caption, is_multi_level=level is not None,
        )
    else:
        member_name = member.get("name", member_caption)

    xml = f'<Member Hierarchy="{_xe(hier)}">'
    xml += f'<UName>{_xe(member["uname"])}</UName>'
    xml += f'<Caption>{_xe(member_caption)}</Caption>'
    xml += f'<LName>{_xe(member["lname"])}</LName>'
    xml += f'<LNum>{member["lnum"]}</LNum>'
    xml += f'<DisplayInfo>{display_info}</DisplayInfo>'

    # Emit EVERY requested dimension property on EVERY member.
    # Omitting a property that HierarchyInfo declares crashes MSOLAP, and
    # emitting one that HierarchyInfo does NOT declare also crashes MSOLAP.
    # The base UName/Caption/LName/LNum/DisplayInfo elements above already
    # carry the MEMBER_UNIQUE_NAME / MEMBER_CAPTION / LEVEL_UNIQUE_NAME /
    # LEVEL_NUMBER / DISPLAY_INFO values, so those property names must be
    # in `emitted_props` regardless of which mode we're in — otherwise the
    # dim_props loop will re-emit them as ALL-CAPS elements that do not
    # appear in the AxisInfo declaration.
    emitted_props: set[str] = {
        "MEMBER_UNIQUE_NAME",
        "MEMBER_CAPTION",
        "LEVEL_UNIQUE_NAME",
        "LEVEL_NUMBER",
        "DISPLAY_INFO",
    }
    if is_measure:
        xml += '</Member>'
        return xml
    def parent_unique_name_xml() -> str:
        parent = member.get("parent")
        if parent is None:
            return '<PARENT_UNIQUE_NAME xsi:nil="true"/>'
        return f'<PARENT_UNIQUE_NAME>{_xe(parent)}</PARENT_UNIQUE_NAME>'

    if minimal_excel_props:
        xml += f'<MEMBER_TYPE>{member.get("member_type", 1)}</MEMBER_TYPE>'
        emitted_props.add("MEMBER_TYPE")
    else:
        xml += parent_unique_name_xml()
        xml += f'<HIERARCHY_UNIQUE_NAME>{_xe(hier)}</HIERARCHY_UNIQUE_NAME>'
        xml += f'<MEMBER_TYPE>{member.get("member_type", 1)}</MEMBER_TYPE>'
        emitted_props.update(
            {
                "PARENT_UNIQUE_NAME",
                "HIERARCHY_UNIQUE_NAME",
                "MEMBER_TYPE",
            }
        )
        xml += f'<MEMBER_ORDINAL>{member_ordinal}</MEMBER_ORDINAL>'
        xml += f'<CHILDREN_CARDINALITY>{member.get("children_cardinality", 0)}</CHILDREN_CARDINALITY>'
        xml += f'<MEMBER_KEY>{_xe(member_key)}</MEMBER_KEY>'
        xml += f'<MEMBER_VALUE>{_xe(member_value)}</MEMBER_VALUE>'
        xml += f'<MEMBER_NAME>{_xe(member_name)}</MEMBER_NAME>'
        emitted_props.update(
            {
                "MEMBER_ORDINAL",
                "CHILDREN_CARDINALITY",
                "MEMBER_KEY",
                "MEMBER_VALUE",
                "MEMBER_NAME",
            }
        )

    for prop_info in dp:
        prop_hier = prop_info.get("hierarchy")
        if prop_hier and prop_hier != hier:
            continue
        prop = prop_info["tag"]
        if prop in emitted_props:
            continue
        emitted_props.add(prop)
        if prop == "PARENT_UNIQUE_NAME":
            # HierarchyInfo requires the property on every member. Root members
            # therefore carry XML null rather than an empty member unique name.
            xml += parent_unique_name_xml()
        elif prop == "HIERARCHY_UNIQUE_NAME":
            xml += f'<HIERARCHY_UNIQUE_NAME>{_xe(hier)}</HIERARCHY_UNIQUE_NAME>'
        elif prop == "MEMBER_TYPE":
            xml += f'<MEMBER_TYPE>{member.get("member_type", 1)}</MEMBER_TYPE>'
        elif prop == "MEMBER_ORDINAL":
            xml += f'<MEMBER_ORDINAL>{member_ordinal}</MEMBER_ORDINAL>'
        elif prop == "CHILDREN_CARDINALITY":
            cc = member.get("children_cardinality", 0)
            xml += f'<CHILDREN_CARDINALITY>{cc}</CHILDREN_CARDINALITY>'
        elif prop == "MEMBER_KEY":
            xml += f'<MEMBER_KEY>{_xe(member_key)}</MEMBER_KEY>'
        elif prop == "MEMBER_VALUE":
            xml += f'<MEMBER_VALUE>{_xe(member_value)}</MEMBER_VALUE>'
        elif prop == "UNIQUE_NAME" or prop == "MEMBER_UNIQUE_NAME":
            xml += f'<{prop}>{_xe(member["uname"])}</{prop}>'
        elif prop == "MEMBER_NAME":
            xml += f'<MEMBER_NAME>{_xe(member_name)}</MEMBER_NAME>'
        elif prop == "MEMBER_CAPTION":
            xml += f'<MEMBER_CAPTION>{_xe(member_caption)}</MEMBER_CAPTION>'
        elif prop == "LEVEL_UNIQUE_NAME":
            xml += f'<LEVEL_UNIQUE_NAME>{_xe(member["lname"])}</LEVEL_UNIQUE_NAME>'
        elif prop == "LEVEL_NUMBER":
            xml += f'<LEVEL_NUMBER>{member["lnum"]}</LEVEL_NUMBER>'
        elif prop == "DISPLAY_INFO":
            xml += f'<DISPLAY_INFO>{display_info}</DISPLAY_INFO>'
        else:
            default = _DIM_PROP_TYPES.get(prop, ("xs:string", ""))[1]
            xml += f'<{prop}>{_xe(default)}</{prop}>'

    xml += '</Member>'
    return xml


def _drop_rollup_all_grain_rows(
    rows: list[dict[str, Any]],
    subtotal_hierarchy: Any | None,
    subtotal_hierarchies: list | None,
) -> list[dict[str, Any]]:
    """Drop rows whose subtotal grain is the All member (Bug-9789 experiment).

    Grain ``-1`` is the grand-total / nested-subtotal All slot. Removing those
    rows before axis and cell assembly keeps the two in lock-step and leaves
    only regular members on the rollup axis.
    """
    from src.dax.subtotal_engine import SUBTOTAL_GRAIN_KEY, SUBTOTAL_GRAIN_PREFIX

    hier_names: list[str] = []
    if subtotal_hierarchies:
        hier_names = [h.hierarchy_name for h in subtotal_hierarchies]
    elif subtotal_hierarchy is not None:
        hier_names = [subtotal_hierarchy.hierarchy_name]

    def _has_all_grain(row: dict[str, Any]) -> bool:
        if row.get(SUBTOTAL_GRAIN_KEY) == -1:
            return True
        return any(
            row.get(SUBTOTAL_GRAIN_PREFIX + name) == -1 for name in hier_names
        )

    return [row for row in rows if not _has_all_grain(row)]


def _row_member_caption(
    row: dict[str, Any], dimension: str, key: str,
    caption_columns: dict[str, str] | None,
) -> str:
    """A rollup member uses only its row's declared companion, else its key."""
    column = (caption_columns or {}).get(dimension)
    value = row.get(column) if column else None
    return effective_member_caption(value, key)


def _subtotal_level_at_grain(levels, grain, hierarchy_name):
    for position, level in enumerate(levels):
        if level.ordinal == grain:
            return position, level
    raise ValueError(f"Unknown subtotal level {grain} for {hierarchy_name}.")


def _build_subtotal_row_members(
    rows: list[dict[str, Any]],
    subtotal_hierarchy: Any,
    defined_levels: list[str] | None = None,
    caption_columns: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    """Build multi-level row axis members from subtotal-tagged rows.

    Each row maps to exactly one axis tuple. Grand total rows get
    (All) member, subtotal rows get their level member, detail rows
    get the leaf level member.

    B8 round-2 fix (deep-review Finding 2): this builder now uses stable
    per-member ordinals and ancestor-qualified names for multi-level
    hierarchies. Previously it emitted
    ``[Cal].[Cal].[Month].&[4]`` for month 4 of both 2025 and 2026 with
    raw-row-index ordinals — one member identity with two contradictory
    parents and ordinals, violating the MSOLAP uniqueness invariant
    (Bug-XMLA-003). Cell values were unaffected (no dedup in this path);
    only member identity changes.
    """
    from src.dax.subtotal_engine import SUBTOTAL_GRAIN_KEY

    hier_bracket = subtotal_hierarchy.mdx_unique_name
    members: list[dict[str, str]] = []

    levels = subtotal_hierarchy.levels
    leaf_ordinal = levels[-1].ordinal if levels else 0
    # Bug-9856: identity and leaf-ness follow the model definition when known,
    # not the subset of levels this request happened to register.
    is_multi_level = (
        len(defined_levels) > 1 if defined_levels else len(levels) > 1
    )
    defined_leaf = defined_levels[-1] if defined_levels else None

    ordinal_by_member: dict[tuple[str, Any], int] = {}
    ordinal_counter: dict[str, int] = {}

    def _stable_ordinal(level_uname: str, uname: str) -> int:
        key = (level_uname, uname)
        if key not in ordinal_by_member:
            ordinal_by_member[key] = ordinal_counter.get(level_uname, 0)
            ordinal_counter[level_uname] = ordinal_counter.get(level_uname, 0) + 1
        return ordinal_by_member[key]

    for row in rows:
        grain = row.get(SUBTOTAL_GRAIN_KEY, leaf_ordinal)

        if grain == -1:
            # Bug-5433: the (All) MEMBER unique name is [Hier].[All] (member name
            # "All"); [(All)] is the LEVEL name, kept on lname only. Aligns the
            # Execute axis with DISCOVER (MDSCHEMA_MEMBERS), which emits [All].
            all_uname = synthetic_all_member_uname(hier_bracket)
            all_level_uname = f"{hier_bracket}.[(All)]"
            members.append(
                synthetic_all_member_metadata(
                    hier_bracket,
                    subtotal_hierarchy.mdx_dim_name,
                    member_ordinal=_stable_ordinal(all_level_uname, all_uname),
                )
            )
            continue

        level_idx, level = _subtotal_level_at_grain(levels, grain, hier_bracket)
        lname = level.name
        is_leaf = lname == defined_leaf if defined_leaf is not None else grain == leaf_ordinal
        dim_name = level.dim_name
        raw_val = row_member_key(row, dim_name)
        val = "" if raw_val is None else str(raw_val)
        # Ancestor key path read straight off the row — every higher-level
        # dim value for this grain is present in the merged result.
        key_path = [row_member_key(row, l.dim_name) for l in levels[: level_idx + 1]]
        if level_idx > 0:
            parent_level = levels[level_idx - 1]
            parent_uname = _path_qualified_uname(
                hier_bracket, parent_level.name, key_path[:-1],
            )
        else:
            parent_uname = synthetic_all_member_uname(hier_bracket)  # Bug-5433
        uname = canonical_member_uname(
            hier_bracket,
            lname,
            key_path,
            is_multi_level=is_multi_level,
        )
        level_uname = f"{hier_bracket}.[{_escape_mdx_bracket(lname)}]"
        members.append({
            "hierarchy": hier_bracket,
            "uname": uname,
            "name": val,
            "key": raw_val,
            "key_column": dim_name,
            "caption": raw_val.name if isinstance(raw_val, CalculatedGroupKey) else _row_member_caption(row, dim_name, val, caption_columns),
            "lname": level_uname,
            "lnum": str(level_idx + 1),
            "parent": parent_uname,
            "has_children": not is_leaf,
            "member_type": 1,
            "member_ordinal": _stable_ordinal(level_uname, uname),
        })

    # Bug-9780: same contradictory pair as the multi-hierarchy builder --
    # `has_children: True` emitted alongside a CHILDREN_CARDINALITY that
    # defaults to 0 (the key is absent entirely here, which reaches the same
    # place via `member.get("children_cardinality", 0)`). Both builders are
    # fixed together deliberately: fixing only the one whose symptom was
    # reported would leave an identical defect in the sibling path that serves
    # the single-hierarchy case.
    children_by_parent: dict[str, set[str]] = {}
    for m in members:
        parent = m.get("parent")
        if parent:
            children_by_parent.setdefault(parent, set()).add(m["uname"])
    for m in members:
        child_count = len(children_by_parent.get(m["uname"], ()))
        m["children_cardinality"] = child_count
        if m.get("member_type") == 2:
            m["has_children"] = child_count > 0

    return members


def _path_qualified_uname(
    hier_bracket: str,
    level_name: str,
    key_path: list[str],
) -> str:
    """SSAS-style member unique name carrying the full ancestor key path.

    F-002-01 fix: unames like ``[Cal].[Cal].[Month].&[4]`` are ambiguous —
    month 4 of 2025 and month 4 of 2026 collide, which both confuses Excel
    member identity and causes false tuple deduplication (shifting every
    subsequent cell against the axis). The SSAS convention is
    ``[Cal].[Cal].[Month].&[2025]&[4]``.

    Parent members are always multi-level, but still go through the canonical
    producer so server emitters have one policy owner.
    """
    return canonical_member_uname(
        hier_bracket,
        level_name,
        key_path,
        is_multi_level=True,
    )


def _build_multi_hierarchy_row_tuples(
    rows: list[dict[str, Any]],
    subtotal_hierarchies: list,
    defined_levels_by_hierarchy: dict[str, list[str]] | None = None,
    caption_columns: dict[str, str] | None = None,
) -> list[list[dict[str, str]]]:
    """Build row axis tuples for multi-hierarchy subtotal responses.

    Each row maps to exactly one tuple. For each hierarchy, the
    per-hierarchy grain tag determines which level the member belongs to.

    Multi-level member unames are path-qualified (see
    ``_path_qualified_uname``) so members with equal captions under different
    ancestors stay distinct. Flat attributes use their discovery name form.
    ``member_ordinal`` is stable per distinct member within its level. XMLA
    defines the ordinal in that scope, so the hidden All level and each data
    level independently begin at zero. Repeated members across tuples retain
    one ordinal (Bug-XMLA-003 / Bug-9789).
    """
    from src.dax.subtotal_engine import SUBTOTAL_GRAIN_PREFIX

    ordinal_by_member: dict[tuple[str, str, str], int] = {}
    ordinal_counter: dict[tuple[str, str], int] = {}

    def _stable_ordinal(hier_bracket: str, level_uname: str, uname: str) -> int:
        key = (hier_bracket, level_uname, uname)
        counter_key = (hier_bracket, level_uname)
        if key not in ordinal_by_member:
            ordinal_by_member[key] = ordinal_counter.get(counter_key, 0)
            ordinal_counter[counter_key] = ordinal_counter.get(counter_key, 0) + 1
        return ordinal_by_member[key]

    tuples: list[list[dict[str, str]]] = []
    for row in rows:
        members: list[dict[str, str]] = []
        for h in subtotal_hierarchies:
            hier_bracket = h.mdx_unique_name
            grain = row.get(SUBTOTAL_GRAIN_PREFIX + h.hierarchy_name, -2)
            leaf_ordinal = h.levels[-1].ordinal if h.levels else 0
            # Bug-9856: see _build_subtotal_row_members -- identity follows
            # the model definition, not the request's registered levels.
            defined = (defined_levels_by_hierarchy or {}).get(hier_bracket) or []
            is_multi_level = len(defined) > 1 if defined else len(h.levels) > 1
            defined_leaf = defined[-1] if defined else None

            if grain == -1:
                # Bug-5433: (All) MEMBER uname is [Hier].[All]; [(All)] is the level.
                all_uname = synthetic_all_member_uname(hier_bracket)
                all_level_uname = f"{hier_bracket}.[(All)]"
                members.append(
                    synthetic_all_member_metadata(
                        hier_bracket,
                        h.mdx_dim_name,
                        member_ordinal=_stable_ordinal(
                            hier_bracket, all_level_uname, all_uname,
                        ),
                    )
                )
                continue

            level_idx, level = _subtotal_level_at_grain(h.levels, grain, hier_bracket)
            lname = level.name
            is_leaf = lname == defined_leaf if defined_leaf is not None else grain == leaf_ordinal
            dim_name = level.dim_name
            raw_val = row_member_key(row, dim_name)
            val = "" if raw_val is None else str(raw_val)
            # Ancestor key path: the row carries every higher-level dim
            # value for its grain, so the path is read straight off the row.
            key_path = [row_member_key(row, l.dim_name) for l in h.levels[: level_idx + 1]]
            if level_idx > 0:
                parent_level = h.levels[level_idx - 1]
                parent_uname = _path_qualified_uname(
                    hier_bracket, parent_level.name, key_path[:-1],
                )
            else:
                parent_uname = synthetic_all_member_uname(hier_bracket)  # Bug-5433
            uname = canonical_member_uname(
                hier_bracket,
                lname,
                key_path,
                is_multi_level=is_multi_level,
            )
            level_uname = f"{hier_bracket}.[{_escape_mdx_bracket(lname)}]"
            members.append({
                "hierarchy": hier_bracket,
                "uname": uname,
                "name": val,
                "key": raw_val,
                "key_column": dim_name,
                "caption": raw_val.name if isinstance(raw_val, CalculatedGroupKey) else _row_member_caption(row, dim_name, val, caption_columns),
                "lname": level_uname,
                "lnum": str(level_idx + 1),
                "parent": parent_uname,
                "has_children": not is_leaf,
                "member_type": 1,
                "member_ordinal": _stable_ordinal(
                    hier_bracket, level_uname, uname,
                ),
                "children_cardinality": 0,  # filled by the post-pass below
            })
        tuples.append(members)

    # Bug-9780: CHILDREN_CARDINALITY must report the real number of children.
    # Every member above was emitted with 0, including All members carrying
    # `has_children: True` -- an internally contradictory pair that tells a
    # client "this member has children" and "it has none" in the same response.
    # A client reading CHILDREN_CARDINALITY to decide whether a member is a
    # rollup header rather than a leaf is told it is a leaf, and the subtotal
    # rows it explicitly asked for (the `[CREDIT] x [All]` tuples of a nested
    # PivotTable) have nowhere to render. Every member already carries its
    # `parent`, so the honest count is derivable from what is actually in this
    # response -- no extra query, no guess. Counting DISTINCT child unames
    # matters because a member repeats once per tuple it appears in.
    children_by_parent: dict[tuple[str, str], set[str]] = {}
    for members in tuples:
        for m in members:
            parent = m.get("parent")
            if parent:
                children_by_parent.setdefault(
                    (m["hierarchy"], parent), set(),
                ).add(m["uname"])
    for members in tuples:
        for m in members:
            child_count = len(
                children_by_parent.get((m["hierarchy"], m["uname"]), ()),
            )
            m["children_cardinality"] = child_count
            if m.get("member_type") == 2:
                m["has_children"] = child_count > 0
    return tuples


def _deduplicate_axis_tuples(
    tuples: list[list[dict[str, str]]],
) -> list[list[dict[str, str]]]:
    """Return unique tuples preserving first-seen order."""
    seen: dict[tuple[str, ...], int] = {}
    unique: list[list[dict[str, str]]] = []
    for t in tuples:
        key = tuple(m.get("uname", "") for m in t)
        if key not in seen:
            seen[key] = len(unique)
            unique.append(t)
    return unique


def _validate_rollup_tuples(
    rows: list[dict[str, Any]],
    per_row_tuples: list[list[dict[str, str]]],
    hierarchy_names: list[str],
    grain_names: list[str],
    axis_tuples: list[list[dict[str, str]]],
) -> None:
    """Validate the rollup source-to-axis contract before XML serialisation.

    A rollup response must have one member per declared hierarchy for every
    source row. A synthetic All member is valid only for the row whose subtotal
    grain requested All; it must never be inserted as an extra axis tuple. The
    output axis may deduplicate repeated tuples, but it may not contain a tuple
    that was not produced for a source row. This is the save-safe structural
    invariant for Bug-9772: it checks the XMLA contract itself, not an OOXML
    fixture or an assumption about Excel's private cache format.
    """
    from src.dax.subtotal_engine import SUBTOTAL_GRAIN_KEY, SUBTOTAL_GRAIN_PREFIX

    if len(hierarchy_names) != len(grain_names):
        raise ValueError("rollup hierarchy/grain declaration count mismatch")
    if len(rows) != len(per_row_tuples):
        raise ValueError(
            "rollup axis/source row count mismatch: "
            f"{len(per_row_tuples)} tuples for {len(rows)} rows"
        )

    source_keys: set[tuple[str, ...]] = set()
    seen_members: dict[tuple[str, str], tuple[Any, ...]] = {}
    for row, members in zip(rows, per_row_tuples):
        if len(members) != len(hierarchy_names):
            raise ValueError(
                "rollup tuple arity does not match AxisInfo declarations: "
                f"{len(members)} != {len(hierarchy_names)}"
            )
        actual_hierarchies = [m.get("hierarchy", "") for m in members]
        if actual_hierarchies != hierarchy_names:
            raise ValueError(
                "rollup tuple hierarchy order does not match AxisInfo: "
                f"{actual_hierarchies!r} != {hierarchy_names!r}"
            )

        for index, (grain_name, member) in enumerate(
            zip(grain_names, members),
        ):
            # The one-hierarchy builder uses the global grain key; the
            # multi-hierarchy builder uses one prefixed key per hierarchy.
            per_hierarchy_key = SUBTOTAL_GRAIN_PREFIX + grain_name
            if per_hierarchy_key in row:
                # A multi-hierarchy grain ordinal is the sum of the per-
                # hierarchy ordinals. For example, detail (0) x All (-1)
                # also has a global value of -1, which must not make the
                # detail member in the other hierarchy look like All.
                requested_all = row.get(per_hierarchy_key) == -1
            else:
                requested_all = row.get(SUBTOTAL_GRAIN_KEY) == -1
            emitted_all = member.get("member_type") == 2
            if emitted_all != requested_all:
                raise ValueError(
                    "rollup emitted an unrequested synthetic All member at "
                    f"tuple member {index}: requested={requested_all}, "
                    f"emitted={emitted_all}"
                )
            identity = (member.get("hierarchy", ""), member.get("uname", ""))
            signature = (
                member.get("caption", ""),
                member.get("member_ordinal"),
                member.get("lname", ""),
                member.get("parent", ""),
                member.get("member_type"),
            )
            previous = seen_members.setdefault(identity, signature)
            if previous != signature:
                raise ValueError(
                    f"Conflicting member identity across rollup rows for {identity[1]!r} on {identity[0]!r}"
                )
        source_keys.add(tuple(m.get("uname", "") for m in members))

    output_keys = {
        tuple(m.get("uname", "") for m in members)
        for members in axis_tuples
    }
    if not output_keys.issubset(source_keys):
        raise ValueError(
            "rollup axis contains a tuple that was not produced by a source row"
        )


def _validate_axis_structure(
    axis_name: str,
    hierarchies: list[str],
    members: list[dict[str, str]],
    tuples: list[list[dict[str, str]]] | None,
) -> None:
    """Validate AxisInfo hierarchy order and member identity stability.

    Repeated members may occur in several tuples, but their XMLA identity
    fields must remain stable. In particular, a synthetic All member and a
    child are distinct members even when they share a display caption.
    """
    expected = list(hierarchies)
    if tuples is not None:
        for item in tuples:
            actual = [m.get("hierarchy", "") for m in item]
            if actual != expected:
                raise ValueError(
                    f"{axis_name} tuple arity/order does not match AxisInfo: "
                    f"{actual!r} != {expected!r}"
                )
    elif len(expected) == 1:
        for member in members:
            if member.get("hierarchy", "") != expected[0]:
                raise ValueError(
                    f"{axis_name} member hierarchy does not match AxisInfo: "
                    f"{member.get('hierarchy')!r} != {expected[0]!r}"
                )

    seen: dict[tuple[str, str], tuple[Any, ...]] = {}
    all_members: list[dict[str, str]] = (
        [m for item in tuples for m in item] if tuples is not None else members
    )
    for member in all_members:
        identity = (member.get("hierarchy", ""), member.get("uname", ""))
        signature = (
            member.get("caption", ""),
            member.get("member_ordinal"),
            member.get("lname", ""),
            member.get("parent", ""),
            member.get("member_type"),
        )
        previous = seen.setdefault(identity, signature)
        if previous != signature:
            raise ValueError(
                f"{axis_name} member identity changed across tuples: {identity!r}"
            )


# Bug-9862 F6: how strictly the rollup lattice/identity checks act. "strict"
# (default) turns an omission into a SOAP fault -- the loud failure Bug-9891
# lacked; "warn" logs and serves; "off" skips. Operational override only; the
# value is read per response so it can be changed without a code edit.
_ROLLUP_VALIDATION_ENV = "TESSALLITE_XMLA_ROLLUP_VALIDATION"


def _validate_requested_rollup_lattice(
    requested_rollups: list | None,
    rows: list[dict[str, Any]],
    col_hierarchies: list[str],
    col_members: list[dict[str, str]],
    col_axis_tuples: list[list[dict[str, str]]] | None,
    row_hierarchies: list[str],
    row_members: list[dict[str, str]],
    row_axis_tuples: list[list[dict[str, str]]] | None,
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_defs: list[dict[str, Any]] | None,
    *,
    all_grain_suppressed: bool = False,
    flat_drilldowns: list[DrilldownMemberPlan] | None = None,
) -> None:
    """Prove the finished axes cover the requested rollup lattice (Bug-9862 F6).

    Splits the detected rollups by the axis they were requested on, normalises
    each axis to a tuple list, and runs the lattice-coverage and member-identity
    checks. A request with no rollups returns before doing any work, so the
    plain path's cost is unchanged.
    """
    mode = (os.environ.get(_ROLLUP_VALIDATION_ENV) or "strict").strip().lower()
    if mode == "off" or not requested_rollups:
        return

    from src.dax.rollup_validator import (
        RollupValidationError,
        axis_tuples_from,
        catalogue_level_shape,
        validate_member_identity,
        validate_rollup_lattice,
    )

    def _data_levels_for(hier: str) -> list[str]:
        return _defined_data_levels(hier, dimensions_meta, hierarchy_defs)

    axes = (
        ("Axis0", 0, col_hierarchies, col_members, col_axis_tuples),
        ("Axis1", 1, row_hierarchies, row_members, row_axis_tuples),
    )
    started = time.perf_counter()
    try:
        for axis_name, axis_idx, hierarchies, members, tuples in axes:
            rollups = [
                r for r in requested_rollups
                if getattr(r, "axis", 1) == axis_idx
            ]
            if not rollups:
                continue
            axis_tuples = axis_tuples_from(tuples, members)
            validate_rollup_lattice(
                axis_name, rollups, rows, axis_tuples,
                all_grain_suppressed=all_grain_suppressed,
                flat_drilldowns=[plan for plan in flat_drilldowns or [] if plan.outer.axis == axis_idx],
            )
            validate_member_identity(
                axis_name,
                axis_tuples,
                catalogue_level_shape(rollups, _data_levels_for),
            )
    except RollupValidationError as exc:
        if mode == "warn":
            logger.warning("[XMLA-ROLLUP-VALIDATE] %s", exc)
            return
        raise
    logger.info(
        "[XMLA-ROLLUP-VALIDATE] rollups=%d rows=%d axis0=%d axis1=%d ok in %.2fms",
        len(requested_rollups),
        len(rows),
        len(col_axis_tuples if col_axis_tuples is not None else col_members),
        len(row_axis_tuples if row_axis_tuples is not None else row_members),
        (time.perf_counter() - started) * 1000.0,
    )


def _with_axis_measure_positions(tuples, hierarchies, measure_members):
    """Insert the existing measure members at their written tuple position."""
    if not measure_members:
        return tuples
    order = {hierarchy: {} for hierarchy in hierarchies}
    candidates = []
    for members in tuples:
        for measure in measure_members:
            by_hierarchy = {member["hierarchy"]: member for member in [*members, measure]}
            position = [by_hierarchy[h] for h in hierarchies]
            for member in position:
                seen = order[member["hierarchy"]]
                seen.setdefault(member["uname"], len(seen))
            candidates.append(position)
    return sorted(candidates, key=lambda position: tuple(order[m["hierarchy"]][m["uname"]] for m in position))


def _build_cross_axis_subtotal_cell_data(
    rows: list[dict[str, Any]],
    per_row_row_tuples: list[list[dict[str, str]]],
    per_row_col_tuples: list[list[dict[str, str]]],
    measure_cols: list[str],
    slicer_measure: str | None,
    measures_meta: list[dict[str, Any]] | None = None,
    calc_format_map: dict[str, str] | None = None,
    axis_positions: tuple[list, list] | None = None,
) -> str:
    """Build CellData for cross-axis subtotal responses.

    Each flat row contributes its displayed measures at the complete returned
    tuple coordinates. Measures can occur on either axis at any written position.
    Direct callers without axis positions retain the conventional columns layout.
    """

    def _tkey(members: list[dict]) -> tuple[str, ...]:
        return tuple(m.get("uname", "") for m in members)

    active_measures = [slicer_measure] if slicer_measure else measure_cols
    if axis_positions is None:
        row_positions = [(key, None) for key in dict.fromkeys(map(_tkey, per_row_row_tuples))]
        col_positions = [(key, measure) for key in dict.fromkeys(map(_tkey, per_row_col_tuples))
                         for measure in active_measures]
    else:
        def positions(tuples):
            return [(tuple(m.get("uname", "") for m in members if m.get("hierarchy") != "[Measures]"),
                     next((_internal_measure_name(m) for m in members if m.get("hierarchy") == "[Measures]"), None))
                    for members in tuples]
        row_positions, col_positions = map(positions, axis_positions)
    row_index = {key: index for index, key in enumerate(row_positions)}
    col_index = {key: index for index, key in enumerate(col_positions)}
    row_measured = any(measure is not None for _, measure in row_positions)
    col_measured = any(measure is not None for _, measure in col_positions)
    num_cols = len(col_positions)

    format_map = _cell_format_map(measures_meta, calc_format_map)
    value_types = _cell_value_types(measures_meta)

    xml_parts: list[str] = ["<CellData>"]
    # B8 round-2 (deep-review Finding 5): duplicate (row, col) tuple keys
    # would emit two cells at one ordinal; one cell is written per ordinal.
    emitted_ordinals: dict[int, Any] = {}
    for row, r_tuple, c_tuple in zip(rows, per_row_row_tuples, per_row_col_tuples):
        for mname in active_measures:
            r_pos = row_index[(_tkey(r_tuple), mname if row_measured else None)]
            c_pos = col_index[(_tkey(c_tuple), mname if col_measured else None)]
            ordinal = r_pos * num_cols + c_pos
            val = row.get(mname)
            if val is None or not _claim_cell(emitted_ordinals, ordinal, val, mname):
                continue
            if isinstance(val, CellError):
                xml_parts.append(_cell_error_xml(ordinal, val))
                continue
            try:
                value_xml, fval = _numeric_value_xml(val, value_types.get(mname))
                xml_parts.append(f'<Cell CellOrdinal="{ordinal}">{value_xml}')
                xml_parts.append(_cell_presentation_xml(fval, format_map.get(mname)))
                xml_parts.append("</Cell>")
            except NumericCellTypeError as exc:
                xml_parts.append(_cell_error_xml(ordinal, CellError(str(exc))))
            except (ValueError, TypeError):
                xml_parts.append(
                    f'<Cell CellOrdinal="{ordinal}">'
                    f'<Value xsi:type="xsd:string">{_escape_xml(str(val))}</Value>'
                    f'</Cell>'
                )

    xml_parts.append("</CellData>")
    return "".join(xml_parts)


def _build_flat_column_positions(
    col_hierarchies: list[str],
    col_members: list[dict],
    measure_cols: list[str],
    slicer_measure: str | None,
) -> tuple[
    list[list[dict[str, str]]] | None,
    list[str],
    list[tuple[tuple[str, ...], str]],
] | None:
    """Column-axis position map for mixed subtotal shapes.

    B8 round-2 fix (deep-review Finding 3): when subtotal hierarchies sit
    on the rows axis while the columns axis carries one or more flat
    (non-subtotal) dimensions — Excel's "two hierarchies in Rows + a flat
    attribute in Columns" layout — each cell's column position depends on
    which column-dim member its data row belongs to. The previous ordinal
    formula ignored the row's column-dim value, writing every measure cell
    of a row at the same column position (duplicate CellOrdinals), and
    ``_build_existing_axis_tuples`` rendered Axis0 empty because it treats
    ``[Measures]`` as a row column lookup.

    Returns ``(axis_tuples, flat_dim_names, position_entries)`` where
    ``position_entries[i] = (flat_dim_value_combo, measure_name)`` for
    column position ``i``. ``axis_tuples`` is None when the axis renders
    ``col_members`` directly (single flat hierarchy, Members format).
    Returns None when the columns axis has no flat dims or the shape is
    not representable — the caller keeps the previously validated
    behavior.
    """
    flat_hiers = [h for h in col_hierarchies if "[Measures]" not in h]
    if not flat_hiers:
        return None
    # A structural All coordinate has no grouped source key. Keep it on the
    # axis, but reuse the existing All owner to leave it out of cell matching.
    all_members = _lone_all_members(flat_hiers, col_members)

    has_measures_axis = any("[Measures]" in h for h in col_hierarchies)
    active_measures = (
        [slicer_measure] if slicer_measure else list(measure_cols)
    )
    if not has_measures_axis and len(active_measures) != 1:
        # No measure coordinate on the axis and more than one measure in
        # play — not representable; keep existing behavior.
        return None

    def _dim_of(hier: str) -> str:
        # Bug-6746: dim name keys into raw result rows downstream; unescape ]].
        m = re.match(rf'\[{_BB}\]', hier)
        return _unbracket(m.group(1).strip()) if m else ""

    if len(col_hierarchies) > 1:
        axis_tuples = _build_cross_product_tuples(col_hierarchies, col_members)
        if not axis_tuples:
            return None
        # Flat dim order as it actually appears in the emitted tuples.
        flat_dims = [
            _dim_of(mem.get("hierarchy", ""))
            for mem in axis_tuples[0]
            if "[Measures]" not in mem.get("hierarchy", "")
            and mem.get("hierarchy", "") not in all_members
        ]
        default_measure = active_measures[0] if active_measures else ""
        entries: list[tuple[tuple[Any, ...], str]] = []
        for t in axis_tuples:
            combo: list[str] = []
            mname = default_measure
            for mem in t:
                if "[Measures]" in mem.get("hierarchy", ""):
                    mname = _internal_measure_name(mem)
                elif mem.get("hierarchy", "") not in all_members:
                    combo.append(member_key_identity(mem.get("key", mem.get("caption", ""))))
            entries.append((tuple(combo), mname))
        return axis_tuples, flat_dims, entries

    # Single flat hierarchy: the axis renders col_members directly
    # (Members format), one position per member; the measure comes from
    # the slicer.
    if not col_members:
        return None
    flat_dims = [] if flat_hiers[0] in all_members else [_dim_of(flat_hiers[0])]
    default_measure = active_measures[0] if active_measures else ""
    entries = [
        (() if not flat_dims else (member_key_identity(mem.get("key", mem.get("caption", ""))),), default_measure)
        for mem in col_members
    ]
    return None, flat_dims, entries


def _build_mirror_subtotal_cell_data(
    rows: list[dict[str, Any]],
    per_row_col_members: list[dict[str, str]],
    row_flat_dims: list[str],
    measure_cols: list[str],
    slicer_measure: str | None,
    measures_on_cols: bool,
    measures_meta: list[dict[str, Any]] | None = None,
    calc_format_map: dict[str, str] | None = None,
) -> tuple[str, list[list[dict[str, str]]]]:
    """Build CellData for the MIRROR mixed shape (Bug-3618).

    The subtotal hierarchy sits on the COLUMNS axis while a flat
    (non-subtotal) dimension sits on the ROWS axis — the structural mirror
    of the Bug-1039 (subtotal-on-rows + flat-on-cols) layout. Each result
    ``row`` therefore maps to:

    - a COLUMN position from its deduplicated subtotal member
      (``per_row_col_members[i]``), optionally crossed with each measure
      when the measures hierarchy is also on the columns axis; and
    - a ROW position from its flat-row-dim member combo.

    The cell ordinal is ``row_pos * num_cols + col_pos`` — the standard
    MDDataSet convention with the columns axis fastest-varying. Returns the
    CellData XML and the deduplicated ``(col_member [, measure])`` Axis0
    tuples so the caller can render Axis0 consistently with the cells.
    """
    active_measures = (
        [slicer_measure] if slicer_measure else list(measure_cols)
    )

    format_map = _cell_format_map(measures_meta, calc_format_map)
    value_types = _cell_value_types(measures_meta)

    # Row positions: distinct flat-row-dim member combos, first-seen order.
    row_index: dict[tuple[Any, ...], int] = {}
    row_pos_per_row: list[int] = []
    for row in rows:
        rk = tuple(member_key_identity(row_member_key(row, d)) for d in row_flat_dims)
        if rk not in row_index:
            row_index[rk] = len(row_index)
        row_pos_per_row.append(row_index[rk])

    # Column positions: deduplicated subtotal members (by uname), each
    # crossed with the measures when measures live on the columns axis.
    col_uname_index: dict[str, int] = {}
    col_axis_tuples: list[list[dict[str, str]]] = []
    measure_members: list[dict[str, str]] = [
        {
            "hierarchy": "[Measures]",
            "uname": f"[Measures].[{_escape_mdx_bracket(m)}]",
            "name": m,
            "caption": m,
            "lname": MEASURES_LEVEL_UNIQUE_NAME,
            "lnum": "0",
            "parent": "",
            "has_children": False,
        }
        for m in active_measures
    ]
    for cm in per_row_col_members:
        u = cm.get("uname", "")
        if u in col_uname_index:
            continue
        # Store the base COLUMN POSITION (already accounting for the measure
        # cross-product), so the per-cell math only adds the measure offset.
        col_uname_index[u] = len(col_axis_tuples)
        if measures_on_cols and measure_members:
            for mm in measure_members:
                col_axis_tuples.append([cm, mm])
        else:
            col_axis_tuples.append([cm])

    if measures_on_cols and measure_members:
        num_cols = len(col_uname_index) * len(measure_members)
    else:
        num_cols = max(len(col_uname_index), 1)
    num_cols = num_cols or 1

    xml_parts: list[str] = ["<CellData>"]
    emitted_ordinals: dict[int, Any] = {}

    def _emit_cell(ordinal: int, val: Any, mname: str) -> None:
        # Duplicate mirror subtotal coordinates write one cell.
        if val is None or not _claim_cell(emitted_ordinals, ordinal, val, mname):
            return
        if isinstance(val, CellError):
            xml_parts.append(_cell_error_xml(ordinal, val))
            return
        try:
            value_xml, fval = _numeric_value_xml(val, value_types.get(mname))
            xml_parts.append(f'<Cell CellOrdinal="{ordinal}">{value_xml}')
            xml_parts.append(_cell_presentation_xml(fval, format_map.get(mname)))
            xml_parts.append("</Cell>")
        except NumericCellTypeError as exc:
            xml_parts.append(_cell_error_xml(ordinal, CellError(str(exc))))
        except (ValueError, TypeError):
            xml_parts.append(
                f'<Cell CellOrdinal="{ordinal}">'
                f'<Value xsi:type="xsd:string">{_escape_xml(str(val))}</Value>'
                f'</Cell>'
            )

    for row_idx, row in enumerate(rows):
        r_pos = row_pos_per_row[row_idx]
        base_col = col_uname_index.get(per_row_col_members[row_idx].get("uname", ""))
        if base_col is None:
            continue
        for m_idx, mname in enumerate(active_measures):
            if measures_on_cols and measure_members:
                # base_col is already the position of this member's first
                # measure column; the measure offset is added directly.
                c_pos = base_col + m_idx
            else:
                # Single slicer measure: one cell per (row, col) coordinate.
                if m_idx > 0:
                    break
                c_pos = base_col
            _emit_cell(r_pos * num_cols + c_pos, row.get(mname), mname)

    xml_parts.append("</CellData>")
    return "".join(xml_parts), col_axis_tuples


def _build_subtotal_cell_data(
    rows: list[dict[str, Any]],
    col_members: list[dict],
    measure_cols: list[str],
    slicer_measure: str | None,
    measures_meta: list[dict[str, Any]] | None = None,
    calc_format_map: dict[str, str] | None = None,
    per_row_tuples: list[list[dict[str, str]]] | None = None,
    col_positions: list[tuple[tuple[Any, ...], str]] | None = None,
    col_flat_dims: list[str] | None = None,
    row_members: list[dict] | None = None,
) -> str:
    """Build CellData for subtotal-enhanced responses.

    Each row maps to exactly one row axis position. Cell data is
    row-major: ordinal = row_idx * num_col_tuples + col_idx.

    F-002-01 fix: when the subtotal axis is rendered from deduplicated
    tuples (multi-hierarchy layouts), ``per_row_tuples`` carries the
    pre-deduplication tuple per row. The axis position of each row is then
    the first-seen index of its tuple key — identical to the ordering
    `_deduplicate_axis_tuples` emits — instead of the raw row index, so
    cells can never shift against the axis.

    B8 round-2 fix (deep-review Finding 3): ``col_positions`` /
    ``col_flat_dims`` carry the column-axis position map for mixed shapes
    (flat dims on the columns axis). Each row's cell lands at the column
    position whose flat-dim member combo matches the row's own values —
    ``ordinal = row_pos * num_cols + col_pos`` — instead of a formula
    that ignored the column-dim coordinate and emitted duplicate
    CellOrdinals.

    B8 round-2 fix (deep-review Finding 5): every branch guards against
    emitting two cells at the same ordinal. Genuine duplicates indicate
    an upstream bug (grain queries are GROUP BYs over distinct combos);
    they are skipped and logged loudly instead of producing structurally
    malformed XML.
    """
    row_position: list[int] | None = None
    if per_row_tuples is not None:
        pos_by_key: dict[tuple[str, ...], int] = {}
        row_position = []
        for t in per_row_tuples:
            key = tuple(m.get("uname", "") for m in t)
            if key not in pos_by_key:
                pos_by_key[key] = len(pos_by_key)
            row_position.append(pos_by_key[key])

    col_measure_names: list[str] = []
    for m in col_members:
        if "[Measures]" in m.get("hierarchy", ""):
            col_measure_names.append(_internal_measure_name(m))

    row_measure_names = [_internal_measure_name(m) for m in (row_members or [])
                         if "[Measures]" in m.get("hierarchy", "")]
    active_measures = (col_measure_names or row_measure_names
                       or ([slicer_measure] if slicer_measure else measure_cols))

    format_map = _cell_format_map(measures_meta, calc_format_map)
    value_types = _cell_value_types(measures_meta)

    has_measure_cols = any("[Measures]" in m.get("hierarchy", "") for m in col_members)

    xml_parts: list[str] = ["<CellData>"]
    emitted_ordinals: dict[int, Any] = {}

    def _emit_cell(ordinal: int, val: Any, mname: str) -> None:
        if val is None or not _claim_cell(emitted_ordinals, ordinal, val, mname):
            return
        if isinstance(val, CellError):
            xml_parts.append(_cell_error_xml(ordinal, val))
            return
        try:
            value_xml, fval = _numeric_value_xml(val, value_types.get(mname))
            xml_parts.append(f'<Cell CellOrdinal="{ordinal}">{value_xml}')
            xml_parts.append(_cell_presentation_xml(fval, format_map.get(mname)))
            xml_parts.append("</Cell>")
        except NumericCellTypeError as exc:
            xml_parts.append(_cell_error_xml(ordinal, CellError(str(exc))))
        except (ValueError, TypeError):
            xml_parts.append(
                f'<Cell CellOrdinal="{ordinal}">'
                f'<Value xsi:type="xsd:string">{_escape_xml(str(val))}</Value>'
                f'</Cell>'
            )

    if col_positions is not None:
        num_cols = max(len(col_positions), 1)
        flat_dims = col_flat_dims or []
        for row_idx, row in enumerate(rows):
            pos = row_position[row_idx] if row_position is not None else row_idx
            row_combo = tuple(member_key_identity(row_member_key(row, d)) for d in flat_dims)
            for col_idx, (combo_key, mname) in enumerate(col_positions):
                if combo_key != row_combo:
                    continue
                _emit_cell(pos * num_cols + col_idx, row.get(mname), mname)
    elif has_measure_cols:
        for row_idx, row in enumerate(rows):
            pos = row_position[row_idx] if row_position is not None else row_idx
            for cm_idx, cm in enumerate(col_members):
                mname = _internal_measure_name(cm)
                if "[Measures]" not in cm.get("hierarchy", ""):
                    continue
                _emit_cell(pos * len(col_members) + cm_idx, row.get(mname), mname)
    else:
        # Bug-3616: the subtotal hierarchies are on the COLUMNS axis (or a
        # single slicer measure applies), so each result ``row`` maps to a
        # COLUMN position (``pos``) and the measures occupy the ROWS axis.
        # The ROWS axis is the slow (most-significant) axis, so the MDDataSet
        # convention is ``measure_pos * |Axis0| + col_pos`` — measures are not
        # the fastest-varying coordinate. The old ``col_pos * num_measures +
        # m_idx`` interleaved the measures within each column, transposing
        # every cell whenever 2+ measures sat on the rows axis. For the common
        # single-measure case (Bug-586) both formulas collapse to ``pos``.
        num_axis0 = (
            (max(row_position) + 1) if row_position else len(rows)
        ) or 1
        for row_idx, row in enumerate(rows):
            pos = row_position[row_idx] if row_position is not None else row_idx
            for m_idx, mname in enumerate(active_measures):
                _emit_cell(m_idx * num_axis0 + pos, row.get(mname), mname)

    xml_parts.append("</CellData>")
    return "".join(xml_parts)








def _to_wire(name: str, hier_map: dict[str, str]) -> str:
    """Rewrite ONE unique name from internal to wire form (Bug-9771).

    Level and member unique names are the hierarchy bracket plus a suffix
    (``[account_type].[account_type].[All]``), so this is a prefix swap. An
    exact hierarchy match is handled first so a bare hierarchy reference maps
    too.
    """
    if not name or not hier_map:
        return name
    for internal, wire in hier_map.items():
        if name == internal:
            return wire
        if name.startswith(internal + "."):
            return wire + name[len(internal):]
    return name


def _wire_member(member: dict, hier_map: dict[str, str], model_names: dict[str, str]) -> dict:
    """Copy a member dict with every unique-name field mapped to wire form."""
    if not hier_map or not isinstance(member, dict):
        return member
    out = dict(member)
    hierarchy = member.get("hierarchy")
    model_name = model_names.get(hierarchy)
    if model_name and member.get("uname") == synthetic_all_member_uname(hierarchy):
        out["caption"] = f"All {model_name}"
    for key in ("hierarchy", "uname", "lname", "parent"):
        value = out.get(key)
        if isinstance(value, str) and value:
            out[key] = _to_wire(value, hier_map)
    return out


def build_real_execute_response(
    mdx: str,
    catalog: str,
    columns: list[str],
    rows: list[dict[str, Any]],
    measures_meta: list[dict[str, Any]] | None = None,
    dimensions_meta: list[dict[str, Any]] | None = None,
    axis_format: str | None = None,
    client_app_name: str | None = None,
    subtotal_hierarchy: Any | None = None,
    requery_results: dict[tuple, Any] | None = None,
    subtotal_hierarchies: list | None = None,
    hierarchy_defs: list[dict[str, Any]] | None = None,
    denom_requery_results: dict[tuple, Any] | None = None,
    last_data_update: str | None = None,
    last_deployed_at: str | None = None,
    requested_rollups: list | None = None,
    include_hidden_metadata: bool = False,
    member_only_probe: bool = False,
    caption_columns: dict[str, str] | None = None,
    axis_aliases: dict[str, str] | None = None,
    relative_member_sequences: dict[str, tuple[str, list[Any]]] | None = None,
    relative_peer_rows: list[dict[str, Any]] | None = None,
    level_peer_contexts: dict[str, tuple[list[str], list[dict[str, Any]]]] | None = None,
    calculation_axis_dimensions: tuple[list[str], list[str]] | None = None,
    calculation_level_dims: dict[str, list[str]] | None = None,
    axis_member_rows: dict[str, list[dict[str, Any]]] | None = None,
    axis_member_caption_columns: dict[str, dict[str, str]] | None = None,
    cell_errors: dict[str, str] | None = None,
    member_rows_normalized: bool = False,
    prune_non_empty: bool = True,
    calculated_members: list | None = None,
    member_name_to_wire: Callable[[str], str] | None = None,
    ranked_crossjoin_members: dict[str, int] | None = None,
    ranked_non_empty_positions: tuple[int, set[tuple[str, ...]]] | None = None,
    verified_members: dict[str, dict[str, str]] | None = None,
    flat_drilldowns: list[DrilldownMemberPlan] | None = None,
    evaluated_calculation_names: frozenset[str] = frozenset(),
) -> str:
    """
    Build an MDDataSet Execute response from real query-router results.

    ``cell_errors`` maps a measure to the reason it has no value anywhere in
    this result (Bug-10966). Its cells, and those of calculated members that
    read it, carry that reason as a cell error; the statement still succeeds.

    Names in ``evaluated_calculation_names`` already have governed values in
    the supplied rows. Their axis names and format definitions still apply.

    Takes the tabular result (columns + rows) from the query-router and wraps
    them in the MDDataSet XML format that MSOLAP/Excel expects.

    The query-router returns flat tabular data like:
      columns: ["Geography", "Product", "Amount"]
      rows: [{"Geography": "France", "Product": "Laptop", "Amount": 1234}, ...]

    This function classifies each column as a dimension or measure based on
    the model metadata, then builds the axis/cell structure Excel expects.

    When subtotal_hierarchy is provided, rows include tagged subtotal/grand-total
    entries that are rendered as multi-level axis members with proper parent-child
    relationships.

    ``requested_rollups`` are the rollups DETECTED on the parsed axis
    expressions, passed whether or not the pipeline went on to serve them
    (Bug-9862 F6). The finished axis is proved to cover the grain lattice they
    describe; without them a guard that drops every rollup produces a response
    no structural check can fault (Bug-9891).

    ``include_hidden_metadata`` is true only for an authorized technical
    catalogue. It keeps Excel's member-resolution probe aligned with the hidden
    measures that the same catalogue advertised through Discover.
    """
    cube = catalog
    if not member_rows_normalized:
        rows = normalize_declared_member_rows(columns, rows, dimensions_meta, axis_aliases)

    # Classify columns into dimensions and measures
    # Bug-6657: the field list (MDSCHEMA_MEASURES) advertises the friendly
    # MEASURE_CAPTION (display_name), but the Execute measure axis previously
    # captioned members with the INTERNAL measure name (the result column). Map
    # the internal name to display_name so the pivot header shows the SAME caption
    # the user picked from the field list.
    measure_caption_map: dict[str, str] = {}
    if measures_meta:
        for m in measures_meta:
            _mn = m.get("name", "")
            if _mn:
                measure_caption_map[_mn] = (m.get("display_name") or _mn)

    # Bug-6659: a hierarchy level with a declared display attribute carries its
    # member CAPTION, distinct from the key, in a companion column
    # (``<dim>__caption``) the router projects (Bug-10627: the router decides,
    # never a flat dimension). Map dim_col -> caption column so the Execute axis
    # can emit UName=key, Caption=caption instead of the raw key twice.
    dim_caption_col_map: dict[str, str] = {
        _dn: _cc
        for _dn, _cc in caption_companion_columns(columns, caption_columns).items()
        if _dn in columns
    }
    # The per-dimension key map and later canonical-UName entries share one
    # lookup consumed by _normalize_member_captions. Canonical entries win for
    # repeated keys under different ancestors.
    member_caption_lookup: dict[str, Any] = {}
    for _dn, _cc in dim_caption_col_map.items():
        _by_key: dict[tuple[type, Any], str] = {}
        for _row in rows:
            _key, _caption = _row.get(_dn), _row.get(_cc)
            if _key is not None and _caption is not None and str(_caption).strip():
                _by_key[member_key_identity(_key)] = str(_caption)
        if _by_key:
            member_caption_lookup[_dn] = _by_key

    # Classify result columns (skip subtotal marker + caption companion columns).
    # Import the marker names rather than re-spelling them: a literal copy is the
    # same drift mechanism that left Bug-8379 open for a release.
    # Bug-7843: one classifier shared with the re-query planner in xmla_server.
    from src.dax.mdx_statement import _routed_mathematical_members

    parsed = None
    try:
        parsed = parse_mdx(mdx)
    except Exception as exc:
        _declared_members, _ = with_member_diagnostic_hints(mdx)
        _declares_with_member = _declared_members > 0
        if _declares_with_member:
            raise ValueError(f"Calculated member parse failed: {exc}") from exc
    else:
        _declared_members = parsed.declared_member_count
        _declares_with_member = _declared_members > 0
        if (
            parsed.has_error
            and parsed.select_statement_span == (-1, -1)
            and with_member_diagnostic_hints(parsed.raw_mdx)[1]
        ):
            _declares_with_member = True
    routed_outputs = (_routed_mathematical_members(mdx, parse_calc_members(parsed.with_members))
                      if parsed is not None and parsed.with_members else [])
    dim_cols, measure_cols = classify_result_columns(
        columns, rows, measures_meta, dimensions_meta, caption_columns,
        axis_aliases=axis_aliases,
        hierarchy_defs=hierarchy_defs,
        calculated_measures=[calc.name for calc in routed_outputs],
    )
    if dim_caption_col_map and rows:
        from src.dax.subtotal_engine import (
            SUBTOTAL_GRAIN_KEY,
            SUBTOTAL_GRAIN_PREFIX,
            select_detail_rows,
        )

        detail_ids = {id(r) for r in select_detail_rows(rows)}
        seen_key_coords: dict[tuple[Any, ...], tuple[Any, ...]] = {}
        for r in rows:
            grain_tag = (
                id(r) in detail_ids,
                r.get(SUBTOTAL_GRAIN_KEY),
                tuple(
                    (k, r.get(k))
                    for k in sorted(r)
                    if k.startswith(SUBTOTAL_GRAIN_PREFIX)
                ),
            )
            key_coord = (
                grain_tag,
                tuple(
                    member_key_identity(r.get(dc))
                    for dc in dim_cols
                ),
            )
            cap_vals = tuple(effective_member_caption(r.get(cc), r.get(dimension))
                             for dimension, cc in dim_caption_col_map.items())
            prev_caps = seen_key_coords.setdefault(key_coord, cap_vals)
            if prev_caps != cap_vals:
                raise ValueError(
                    "Conflicting captions returned for the same member key coordinate; "
                    "refusing to drop duplicate-key rows."
                )

    from src.dax.subtotal_engine import dimension_in_row_grain

    caption_rollups = list(subtotal_hierarchies or ([subtotal_hierarchy] if subtotal_hierarchy else []))

    # Keep source scalar identity intact. The XMLA caption remains a presentation
    # value; canonical_member_uname type-tags NULL/empty/(blank) keys separately.

    # Parse WITH MEMBER definitions and evaluate calculated members.
    # Bug-6066: the parse step is best-effort — if tree-sitter cannot parse the
    # statement the axis layout is still recovered by the regex helpers below,
    # so a parse failure must stay non-fatal. But a calc-member EVALUATION
    # failure must SURFACE: previously it was swallowed with a bare ``pass``,
    # which dropped every WITH MEMBER column and returned a silently-incomplete
    # result. The caller converts a ValueError into a proper SOAP fault, so a
    # failed calc member now tells the BI client the query failed instead of
    # rendering blank columns.
    calc_members = []
    workbook_measures = []
    _hier_level_dims: dict[str, list[str]] = {}
    # The statement's slicer for the response (Bug-8721: read from this one
    # parse; none when the parse itself failed).
    _where_text = parsed.where_text if parsed is not None else ""

    # Bug-6066 (root fix): parse_mdx does NOT raise on a grammar-level parse
    # error — it returns a ParsedMDX carrying a "Tree-sitter parse error"
    # warning. The ``except`` branch above only fires when the parser itself is
    # unavailable (missing grammar DLL), so a REAL unparseable ``WITH ... MEMBER``
    # statement slipped straight through: the grammar could not extract the
    # member, ``with_members`` came back EMPTY, and the response was returned with
    # every calculated column silently dropped (the exact Fable finding —
    # ``warnings=[parse error]`` + ``with_members=[]``, never a raised exception).
    #
    # When the statement DECLARES at least one WITH ... MEMBER (``_declared_members
    # > 0``) and the parse errored, fault if the recovered members are
    # UNTRUSTWORTHY, rather than returning a silently-incomplete result. Three
    # signals mark untrustworthy recovery:
    #   (a) no members recovered at all (total drop);
    #   (b) a recovered member has an empty/whitespace expression — the grammar
    #       appended a WithMemberDef but lost its ``calc_expression`` sub-node
    #       (``ts_mdx_parser._walk_with_member_def`` always appends), which
    #       classifies as ``custom`` → ``_eval_arithmetic`` → a silently blank
    #       column; and
    #   (c) fewer usable members recovered than the client DECLARED (a MEMBER was
    #       dropped entirely, e.g. one valid + one garbled member).
    # Gating on ``_declared_members > 0`` means a query with ZERO member
    # declarations (e.g. WITH SET only) can never fault here, even when the
    # grammar over-flags ``has_error`` on an unrelated axis construct and a
    # caption happens to contain the word "Member" (Bug-6607).
    #
    # This is deliberately NOT "fault on any parse-error warning": the grammar's
    # error recovery frequently reports ``has_error`` for an UNRELATED axis
    # construct (e.g. Generate/Ascendants) while still correctly extracting every
    # calc member, and those results are valid. A plain query with a parse-error
    # warning also stays non-fatal (axis recovered by the regex helpers below).
    # Residual limitation: a member recovered with a NON-empty but semantically
    # truncated/garbage expression that happens to compile cannot be detected
    # here without re-validating each expression; the total-drop, empty-expr, and
    # dropped-member modes — the observed Bug-6066 failure modes — are covered.
    if parsed is not None and _declares_with_member:
        _parse_errored = any(
            "parse error" in (w or "").lower() for w in parsed.warnings
        )
        if _parse_errored:
            _usable = [m for m in parsed.with_members if (m.expression or "").strip()]
            if (
                not parsed.with_members
                or len(_usable) < len(parsed.with_members)
                or len(_usable) < _declared_members
            ):
                raise ValueError(
                    "Calculated member parse failed: the MDX WITH ... MEMBER "
                    "clause could not be fully parsed. Refusing to return a "
                    "result with calculated columns silently dropped."
                )

    # Calculated groups and selection change the cell rows. Captions remain
    # owned by the original source/member rows, keyed by full member identity.
    caption_source_rows = list(rows)
    if parsed is not None and parsed.with_members:
        try:
            calc_members = (calculated_members if calculated_members is not None
                            else parse_calc_members(parsed.with_members))
            from src.dax.mdx_statement import _apply_mathematical_routes

            calc_members = _apply_mathematical_routes(mdx, calc_members)
            # F-002-07 (adversarial R3 F1/F2): a map from each hierarchy / flat
            # dimension name to the result dim_col names it covers, so the
            # % of Grand Total vs % of Row/Column Total guard compares the pinned
            # (All) hierarchies against dim_cols in the correct namespace (a
            # defined hierarchy pins all its level columns at once).
            _hier_level_dims = calc_hierarchy_level_dims(dimensions_meta, hierarchy_defs)
            # Bug-8206: compute the row/col axis dim split so % of Row/Column
            # Total holds the correct axis fixed. Cheap regex over the axis
            # exprs; other calc types ignore the split.
            _row_axis_dims, _col_axis_dims = calculation_axis_dimensions or _axis_dim_split(mdx, dim_cols)
            rows = evaluate_calc_members(
                [calc for calc in calc_members if calc.name not in evaluated_calculation_names or not _is_workbook_measure(calc)],
                rows, measure_cols, dim_cols,
                measures_meta, requery_results,
                denom_requery_results=denom_requery_results,
                hierarchy_level_dims=(_hier_level_dims if calculation_level_dims is None else calculation_level_dims) or None,
                row_axis_dims=_row_axis_dims,
                col_axis_dims=_col_axis_dims,
                axis_aliases=axis_aliases,
                relative_member_sequences=relative_member_sequences,
                relative_peer_rows=relative_peer_rows,
                level_peer_contexts=level_peer_contexts,
                rollups=caption_rollups,
                member_metadata_resolver=build_member_metadata_resolver(
                    measures_meta, dimensions_meta, hierarchy_defs,
                    include_hidden_measures=include_hidden_metadata,
                    member_name_to_wire=member_name_to_wire,
                    verified_members=verified_members,
                ),
            )
        except ValueError:
            # Already a client-facing message (e.g. circular reference).
            raise
        except Exception as exc:
            # Any other parse/eval failure is surfaced as a client fault rather
            # than 500-ing or silently dropping the WITH MEMBER columns.
            raise ValueError(
                f"Calculated member evaluation failed: {exc}"
            ) from exc
        workbook_measures = [cm for cm in calc_members if _is_workbook_measure(cm)]
        for cm in workbook_measures:
            if cm.name not in measure_cols:
                measure_cols.append(cm.name)

    # A member's name, caption and address are text on the wire, also when the
    # key is a number: Excel's CUBEMEMBER shows #N/A for a numeric caption.
    identity_probe_types = [
        {"name": cm.name, "xmla_data_type": "string"}
        for cm in workbook_measures if cm.calc_type == "member_metadata"
    ]
    cell_measures_meta = [*(measures_meta or []), *identity_probe_types] if identity_probe_types else measures_meta

    # Parse MDX to determine axis layout
    col_expr = _get_axis_expr(mdx, "COLUMNS")
    row_expr = _get_axis_expr(mdx, "ROWS")
    from src.dax.mdx_slicer_filters import _empty_member_selection

    axis_definitions = {
        _AXIS_INDEX.get(axis.axis_name.replace(" ", "").upper()): axis
        for axis in (parsed.axes if parsed is not None else ())
    }
    # The sets with their Hierarchize or Union, which decide the member order.
    col_set, row_set = (
        axis_definitions[number].raw_expr if number in axis_definitions else "" for number in (0, 1)
    )
    ranked_axis_domains: dict[int, dict[str, CrossJoinDomain]] = {}
    if ranked_crossjoin_members is not None:
        for axis, definition in axis_definitions.items():
            domains = crossjoin_axis_domains(
                definition.raw_expr, ranked_crossjoin_members, calc_members=calc_members,
                include_standalone_members=True,
            )
            if domains and all(
                domain.calculated_names
                or any(path is not None for path in domain.calculated_paths)
                or hier in (axis_member_rows or {})
                for hier, domain in domains.items()
            ):
                ranked_axis_domains[axis] = domains

    # Bug-10974: a measure the statement names only to rank or filter a set is
    # not asked for in the cells.
    _criteria = _criterion_only_measures((col_expr, row_expr), _where_text)
    if _criteria:
        measure_cols = [m for m in measure_cols if m not in _criteria]

    # A list that selects nothing empties its whole axis, also beside another field.
    col_axis_explicitly_empty, row_axis_explicitly_empty = (
        _empty_member_selection(tuple(parse_mdx_expression(expression).nodes))
        for expression in (col_expr, row_expr)
    )
    col_hierarchies = _extract_hierarchies(col_expr)
    row_hierarchies = _extract_hierarchies(row_expr)
    has_explicit_axes = bool(parsed is not None and parsed.axes)

    # Preserve genuine no-axis MDX probes from Excel. Only synthesize a default
    # layout when the query did specify axes but the parser failed to detect them.
    if (
        not col_hierarchies and not row_hierarchies and has_explicit_axes
        and not (col_axis_explicitly_empty or row_axis_explicitly_empty)
    ):
        col_hierarchies = ["[Measures]"]
        row_hierarchies = [f"[{d}].[{d}]" for d in dim_cols]

    dim_props = _parse_dimension_properties(mdx)
    col_member_filters = _extract_all_member_filters(col_expr)
    row_member_filters = _extract_all_member_filters(row_expr)
    col_ascendants = _extract_currentmember_ascendants(col_expr)
    row_ascendants = _extract_currentmember_ascendants(row_expr)
    col_drilldowns = _extract_all_drilldown_members(col_expr)
    row_drilldowns = _extract_all_drilldown_members(row_expr)
    # Bug-XMLA-001 fix: the original `minimal_excel_props` flag bundled two
    # behaviours together — (1) emit `<Tuples>` axis format for Excel, and
    # (2) strip MEMBER_KEY/MEMBER_VALUE/MEMBER_NAME/PARENT_UNIQUE_NAME etc.
    # from each member. Behaviour (1) is correct (Excel wants Tuples), but
    # (2) was the bug — Excel's MSOLAP client actually requires those
    # properties and crashes with an RPC failure when they are missing.
    # We keep the Tuples format for Excel by passing axis_format="tupleformat"
    # but always emit the full property set.
    # Bug-9883: the exception is Excel's CUBERANKEDMEMBER position probe
    # (SELECT {HEAD(<set>,n)} ON 0 ... CELL PROPERTIES CELL_ORDINAL: no
    # measure, no DIMENSION PROPERTIES). Excel would not use the ranked member
    # in a CUBEVALUE while the reply carried a Value and eight member
    # properties it never asked for, so this reply returns only what was
    # asked: ordinal-only cells and the minimal member fields.
    # ``member_only_probe``: the client named no measure, only a saved set whose
    # inlined definition brought one in (TopCount's ranking measure) -- Excel's
    # set placement ``SELECT NON EMPTY Hierarchize({<set>}) DIMENSION PROPERTIES
    # HIERARCHY_UNIQUE_NAME ON 0 ... CELL PROPERTIES CELL_ORDINAL``. That reply,
    # too, carries only what was asked: no ranking measure in the slicer.
    _ordinal_probe = _asks_cell_ordinal_only(mdx) and (
        member_only_probe
        or (not dim_props and not measure_cols and not _parse_where_measure(mdx, _where_text))
    )
    minimal_excel_props = _ordinal_probe
    if "excel" in (client_app_name or "").strip().lower() and not (axis_format or "").strip():
        axis_format = "tupleformat"

    # Build unique dimension member lists from result data
    dim_members_map: dict[str, list[Any]] = {}
    for dc in dim_cols:
        seen: set[tuple[type, Any]] = set()
        ordered: list[Any] = []
        for r in rows:
            if dc not in r:
                continue
            val = row_member_key(r, dc)
            identity = member_key_identity(val)
            if identity not in seen:
                seen.add(identity)
                ordered.append(val)
        dim_members_map[dc] = ordered

    from src.dax.subtotal_engine import select_detail_rows, select_non_detail_rows

    def _aggregate_group_dim_col(calc, selected_ref=None) -> str | None:
        group_paths = aggregate_group_paths(calc, _hier_level_dims or None)
        candidates: list[str] = []
        if group_paths is not None:
            target = group_paths[0].strip().casefold()
            candidates = [
                column for column in dim_cols
                if column.strip().casefold() == target
                or (axis_aliases or {}).get(column, "").strip().casefold() == target
            ]
        axis_dimension = (
            selected_ref.segments[0].text.strip().casefold()
            if selected_ref is not None and selected_ref.segments else ""
        )
        declared_dimension = (calc.dim_name or "").strip().casefold()
        if not candidates and axis_dimension:
            candidates = [
                column for column in dim_cols
                if column.strip().casefold() == axis_dimension
            ]
        if not candidates and declared_dimension:
            candidates = [
                column for column in dim_cols
                if column.strip().casefold() == declared_dimension
            ]
        if not candidates:
            targets = {name for name in (axis_dimension, declared_dimension) if name}
            candidates = [
                column for column in dim_cols
                if (axis_aliases or {}).get(column, "").strip().casefold() in targets
            ]
        return candidates[0] if len(candidates) == 1 else None

    def _result_col_for_dim(dimension: str) -> str | None:
        if dimension in dim_cols:
            return dimension
        return next(
            (
                alias for alias, source in (axis_aliases or {}).items()
                if source.strip().casefold() == dimension.strip().casefold() and alias in dim_cols
            ),
            next(
                (col for col in dim_cols if col.strip().casefold() == dimension.strip().casefold()),
                None,
            ),
        )

    col_selected_aggregates = selected_aggregate_axis_members(col_expr, calc_members)
    row_selected_aggregates = selected_aggregate_axis_members(row_expr, calc_members)

    # Per-dimension aggregate selection plans:
    #   has_full_level -> retain all ordinary rows + matching selected group coords
    #   not has_full_level -> retain matching selected group coords + explicit ordinary coords
    selected_dim_plans: dict[str, dict[str, Any]] = {}
    affected_dim_cols: set[str] = set()
    for sel in [*col_selected_aggregates, *row_selected_aggregates]:
        if not sel.ref.segments:
            raise ValueError(
                "The selected Aggregate member has no declared axis dimension."
            )
        dim_col = _aggregate_group_dim_col(sel.calc, sel.ref)
        if dim_col is None:
            if sel.has_full_level:
                continue
            raise ValueError(
                "The selected Aggregate member does not resolve to one "
                "response-axis dimension."
            )
        group_paths = aggregate_group_paths(sel.calc, _hier_level_dims or None)
        if group_paths is not None and group_paths[1]:
            resolved_level_dims = tuple(
                col for d, _ in group_paths[1][0]
                if (col := _result_col_for_dim(d)) is not None
            )
            level_dims = resolved_level_dims if resolved_level_dims and resolved_level_dims[-1] == dim_col else (dim_col,)
        else:
            level_dims = (dim_col,)
        plan = selected_dim_plans.setdefault(dim_col, {
            "has_full_level": False,
            "level_dims": level_dims,
            "group_specs": [],
            "ordinary_specs": [],
            "seen_ordinary": set(),
        })
        if sel.has_full_level:
            plan["has_full_level"] = True
        if len(level_dims) > len(plan["level_dims"]):
            plan["level_dims"] = level_dims
        plan["group_specs"].append((
            CalculatedGroupKey(sel.calc.name),
            level_dims,
            sel.ancestor_keys,
            sel.ancestor_typed_mask,
        ))
        for ord_ref in sel.explicit_ordinary_refs:
            ord_span = (ord_ref.start, ord_ref.end, ord_ref.text)
            if ord_span in plan["seen_ordinary"]:
                continue
            plan["seen_ordinary"].add(ord_span)
            _h, _l, _g, ord_keys = parse_member_uname(ord_ref.text)
            if not ord_keys:
                continue
            ord_mask = member_uname_typed_key_mask(ord_ref.text)
            ord_mask = ord_mask if len(ord_mask) == len(ord_keys) else (False,) * len(ord_keys)
            plan["ordinary_specs"].append((tuple(ord_keys), ord_mask))
        affected_dim_cols.update(level_dims)

    for dim_col, plan in selected_dim_plans.items():
        level_dims = plan["level_dims"]
        resolved_group_matchers: list[tuple[tuple[type, Any], tuple[str, ...], tuple[Any, ...] | None]] = []
        for group_key, spec_dims, anc_keys, anc_mask in plan["group_specs"]:
            gk_id = member_key_identity(group_key)
            if not anc_keys:
                resolved_group_matchers.append((gk_id, (), None))
                continue
            anc_dims = spec_dims[:-1]
            if len(anc_dims) != len(anc_keys):
                raise ValueError(
                    "A calculated group reference carries an ancestor path that does not "
                    "match its hierarchy level."
                )
            mask = anc_mask if len(anc_mask) == len(anc_keys) else (False,) * len(anc_keys)
            if all(mask):
                resolved_anc = anc_keys
            else:
                loaded_group_ancs = [
                    tuple(row_member_key(r, d) for d in anc_dims)
                    for r in rows
                    if (rg := row_calc_group_key(r, dim_col)) is not None
                    and member_key_identity(rg) == gk_id
                    and all(d in r for d in anc_dims)
                ]
                resolved_anc = (
                    resolve_legacy_member_key_path(
                        anc_keys, row_paths=loaded_group_ancs, typed_key_mask=mask,
                    )
                    if loaded_group_ancs else anc_keys
                )
            resolved_group_matchers.append((gk_id, anc_dims, resolved_anc))

        def _matches_selected_group(row: dict[str, Any]) -> bool:
            group_key = row_calc_group_key(row, dim_col)
            if group_key is None:
                return False
            gk_id = member_key_identity(group_key)
            for wanted_id, anc_dims, expected_anc in resolved_group_matchers:
                if gk_id != wanted_id:
                    continue
                if expected_anc is None:
                    return True
                if all(d in row for d in anc_dims) and member_key_paths_equal(
                    [row_member_key(row, d) for d in anc_dims], expected_anc,
                ):
                    return True
            return False

        if plan["has_full_level"]:
            rows = [
                row for row in rows
                if dim_col not in row
                or row_calc_group_key(row, dim_col) is None
                or _matches_selected_group(row)
            ]
        else:
            resolved_ordinary_matchers: list[tuple[tuple[str, ...], tuple[Any, ...]]] = []
            for ord_keys, ord_mask in plan["ordinary_specs"]:
                if len(ord_keys) > len(level_dims):
                    raise ValueError(
                        "An explicit axis member path is deeper than its declared hierarchy level."
                    )
                ord_dims = level_dims[-len(ord_keys):]
                if all(ord_mask):
                    resolved_ord = ord_keys
                else:
                    loaded_ord_paths = [
                        tuple(row_member_key(r, d) for d in ord_dims)
                        for r in select_detail_rows(rows)
                        if row_calc_group_key(r, dim_col) is None
                        and all(d in r for d in ord_dims)
                    ]
                    resolved_ord = (
                        resolve_legacy_member_key_path(
                            ord_keys, row_paths=loaded_ord_paths, typed_key_mask=ord_mask,
                        )
                        if loaded_ord_paths else ord_keys
                    )
                resolved_ordinary_matchers.append((ord_dims, resolved_ord))

            def _matches_explicit_ordinary(row: dict[str, Any]) -> bool:
                if row_calc_group_key(row, dim_col) is not None:
                    return False
                for ord_dims, expected_ord in resolved_ordinary_matchers:
                    if all(d in row for d in ord_dims) and member_key_paths_equal(
                        [row_member_key(row, d) for d in ord_dims], expected_ord,
                    ):
                        return True
                return False

            # Retain rolled-up subtotal rows, selected calculated-group
            # coordinates, and any explicitly requested ordinary member
            # coordinates while dropping calculation-only source rows.
            rolled_up = {id(row) for row in select_non_detail_rows(rows)}
            rows = [
                row for row in rows
                if dim_col not in row
                or (
                    row.get(dim_col) is None
                    and row_calc_group_key(row, dim_col) is None
                    and id(row) in rolled_up
                )
                or _matches_selected_group(row)
                or _matches_explicit_ordinary(row)
            ]

    for dc in affected_dim_cols:
        surviving = {
            member_key_identity(row_member_key(row, dc))
            for row in rows
            if dc in row
        }
        dim_members_map[dc] = [
            value for value in dim_members_map.get(dc, [])
            if member_key_identity(value) in surviving
        ]

    # When an axis explicitly selects non-group source members on a field that
    # also declares an unselected Aggregate group (e.g. ``{[Region].[Region].&[A]}``
    # while ``WITH MEMBER [Region].[Region].[A]`` is declared), omit the
    # unselected synthetic group rows so the source selection never returns the
    # calculated group total.
    unselected_group_dims: set[str] = set()
    agg_group_calcs = [
        calc for calc in calc_members
        if calc.calc_type == "aggregate_set" and calc.aggregate_members and calc.member_path
    ]
    if agg_group_calcs:
        axis_refs = [
            ref.node
            for axis_expr in (col_expr, row_expr)
            if axis_expr
            for ref in expression_references(
                _strip_predicate_measures(axis_expr),
                include_single_quoted_bodies=False,
            )
            if ref.node.kind == "ref" and ref.node.segments
        ]
        for calc in agg_group_calcs:
            dim_col = _aggregate_group_dim_col(calc)
            if dim_col is None:
                continue
            declared_dimension = (calc.dim_name or "").strip().casefold()
            if dim_col in selected_dim_plans:
                continue
            hier_prefix = calc.member_path[:2]
            dim_refs = [
                ref for ref in axis_refs
                if (
                    len(ref.segments) >= 2
                    and tuple((s.kind, s.text.casefold(), s.dotted) for s in ref.segments[:2]) == hier_prefix
                )
                or ref.segments[0].text.strip().casefold() in {
                    dim_col.strip().casefold(), declared_dimension,
                }
            ]
            if not dim_refs:
                continue
            has_expansion = any(
                any(seg.kind == "ident" for seg in ref.segments) for ref in dim_refs
            )
            has_group_ref = any(
                calc_matches_group_ref(calc, ref.segments)
                for ref in dim_refs
            )
            if not has_expansion and not has_group_ref:
                unselected_group_dims.add(dim_col)
    for dim_col in unselected_group_dims:
        rows = [row for row in rows if row_calc_group_key(row, dim_col) is None]
        dim_members_map[dim_col] = [
            value for value in dim_members_map.get(dim_col, [])
            if not isinstance(value, CalculatedGroupKey)
        ]
    col_axis_dim_members = _axis_dimension_members(
        dim_members_map, col_set, axis_aliases,
        selected_aggregates=col_selected_aggregates,
    )
    row_axis_dim_members = _axis_dimension_members(
        dim_members_map, row_set, axis_aliases,
        selected_aggregates=row_selected_aggregates,
    )

    # Determine slicer measure (WHERE clause)
    all_axis_hiers = col_hierarchies + row_hierarchies
    # Caption identity is the same as axis identity. A leaf key can repeat
    # under different ancestors, and a level name can differ from its column.
    # Read the existing declared level-to-column mapping, then use the single
    # UName producer rather than a second key/ancestor matching rule.
    for hier in all_axis_hiers:
        if hier == "[Measures]":
            continue
        match = re.match(rf'\[{_BB}\]', hier)
        if not match:
            continue
        dimension = _unbracket(match.group(1).strip())
        levels = _defined_data_levels(hier, dimensions_meta, hierarchy_defs)
        specs = [(level, _hierarchy_level_dims(hier, level, dimensions_meta, hierarchy_defs))
                 for level in levels] if len(levels) > 1 else [(dimension, [dimension])]
        for level, key_dims in specs:
            if not key_dims or not all(key_dims):
                continue
            companion = (axis_member_caption_columns or {}).get(hier, caption_columns or {}).get(key_dims[-1])
            if not companion:
                continue
            for row in (axis_member_rows or {}).get(hier, caption_source_rows):
                if not all(dimension_in_row_grain(row, key, caption_rollups) for key in key_dims):
                    continue
                caption = effective_member_caption(row.get(companion), row.get(key_dims[-1]))
                uname = canonical_member_uname(
                    hier, level, [row[key] for key in key_dims],
                    is_multi_level=len(levels) > 1 and level in levels,
                )
                previous = member_caption_lookup.setdefault(uname, str(caption))
                if previous != str(caption):
                    raise ValueError("Conflicting captions returned for the same member identity.")
    has_measures_axis = any("[Measures]" in h for h in all_axis_hiers)
    if not has_measures_axis:
        slicer_measure = _parse_where_measure(mdx, _where_text) or (measure_cols[0] if measure_cols else None)
    else:
        slicer_measure = None
    if col_axis_explicitly_empty and row_axis_explicitly_empty:
        slicer_measure = None
    if _ordinal_probe:
        slicer_measure = None

    # Determine which dimensions are on axes vs slicer.
    #
    # Bug-1026: a result dimension column belongs on the SlicerAxis only when
    # it is genuinely pinned to a single member by the WHERE clause and is not
    # iterated on an axis. The previous substring test (`[dc] in axis_text`)
    # mis-classified every dim column whose name does not literally appear in
    # an axis hierarchy expression — hierarchy helper dims (business_date_year
    # / business_date_month for the business_date_h hierarchy) and plain level
    # dims referenced by caption — as slicer dims pinned to their first member,
    # falsely advertising a filter context Excel renders as a report filter
    # while the cells actually aggregate every member. Such columns are axis
    # dimensions (they carry the row/column members and frequently span many
    # values), never slicers. The slicer set is therefore exactly the WHERE-
    # pinned dims that are not themselves an axis dimension column.
    where_dim_members = _parse_where_dimension_members(
        mdx, _where_text, preserve_identity=True,
    )
    queried_dims: set[str] = set()
    for h in all_axis_hiers:
        for dc in dim_cols:
            if f"[{dc}]" in h:
                queried_dims.add(dc)
    # Axis dim columns are every dimension column carrying result members.
    axis_dim_cols = set(dim_cols)
    slicer_dims = [
        dname for dname in where_dim_members
        if dname not in axis_dim_cols and dname not in queried_dims
    ]

    def _other_level_owns(column: str, hierarchy: str) -> bool:
        """The rows have this column as a level of another hierarchy of the axes (Bug-19669)."""
        return any(
            column in _hierarchy_level_dims(other, levels[-1], dimensions_meta, hierarchy_defs)
            for other in all_axis_hiers if other != hierarchy
            if len(levels := _defined_data_levels(other, dimensions_meta, hierarchy_defs)) > 1
        )

    # Build column axis members
    col_members: list[dict[str, str]] = []
    for hier in col_hierarchies:
        if "[Measures]" in hier:
            # Extract specific measures from MDX
            specific = _extract_measure_names(col_expr)
            active_measures = specific if specific else measure_cols
            for mname in active_measures:
                col_members.append({
                    "hierarchy": "[Measures]",
                    "uname": f"[Measures].[{_escape_mdx_bracket(mname)}]",
                    "name": mname,
                    "caption": mname,
                    "lname": MEASURES_LEVEL_UNIQUE_NAME,
                    "lnum": "0",
                    "parent": "",
                    "has_children": False,
                })
        else:
            dim_match = re.match(rf'\[{_BB}\]', hier)
            if not dim_match:
                continue
            # Bug-6746: dname keys into raw member maps/rows; unescape ]].
            dname = _unbracket(dim_match.group(1).strip())
            drill_member = _normalize_member_name(col_drilldowns.get(hier, ""))
            # Bug-9856: level identity for a defined hierarchy's level request.
            _lv_name, _lv_num, _lv_multi, _lv_children = _flat_axis_level_identity(
                hier, dname, col_member_filters.get(hier),
                dimensions_meta, hierarchy_defs,
                requested_rollups, axis_expression=col_expr,
            )
            _lv_dims = _hierarchy_level_dims(hier, _lv_name, dimensions_meta, hierarchy_defs)
            _lv_rows = (axis_member_rows or {}).get(hier, rows)
            if hier in (axis_member_rows or {}):
                col_axis_dim_members[dname] = _unique_member_values(r[dname] for r in _lv_rows if dname in r)
            domain = ranked_axis_domains.get(0, {}).get(hier)
            if domain and domain.calculated_names and not _lv_multi:
                # These declarations supply axis members even when the
                # calculation owner has no cell row for a coordinate.
                col_axis_dim_members[dname] = list(dict.fromkeys(domain.calculated_names))
            if hier in col_ascendants:
                col_members.append(
                    synthetic_all_member_metadata(
                        hier, dname,
                        children_cardinality=len(col_axis_dim_members.get(dname, [])),
                    )
                )
                continue
            if drill_member == "All":
                for mval in col_axis_dim_members.get(dname, []):
                    col_members.append({
                        "hierarchy": hier,
                        "uname": canonical_member_uname(
                            hier, _lv_name, [mval], is_multi_level=_lv_multi,
                        ),
                        "key": mval,  # Bug-9245: cell lookup keys on the raw member value
                        "key_column": _lv_dims[-1] if _lv_dims and _lv_dims[-1] in columns else dname,
                        "caption": BLANK_MEMBER if mval is None or mval is JSON_NULL_MEMBER or mval == "" else str(mval),
                        "lname": f"{hier}.[{_lv_name}]",
                        "lnum": _lv_num,
                        "parent": synthetic_all_member_uname(hier),
                        "has_children": _lv_children,
                        "member_type": 1,
                    })
                continue
            filter_spec = col_member_filters.get(hier)
            if filter_spec and filter_spec[1] == "children":
                # Bug-5519: `[Dim].[Hier].[Member].Children` on a LEAF member
                # must resolve to the EMPTY set, not the whole level. Leaf-ness
                # is read from the hierarchy's level structure (same metadata as
                # MDSCHEMA_LEVELS / TREE_OP). `[All].Children` still yields the
                # top data level's members; an unknown/intermediate member keeps
                # the existing whole-level rendering.
                _children_kind = _member_children_resolution(
                    hier, filter_spec[0], dimensions_meta, hierarchy_defs,
                    filter_spec[2] if len(filter_spec) > 2 else None,
                )
                if _children_kind == "leaf":
                    # Leaf member has no level below it -> no axis members.
                    continue
                # "all"/"unknown" -> fall through to the whole-level rendering
                # below (children of (All) = the top data level members).
            if (filter_spec and filter_spec[1] == "members"
                    and isinstance(filter_spec[0], str)
                    and _normalize_member_name(filter_spec[0]) == "All"):
                # Bug-9776 (MDX standard, owner 2026-10-01): `[Hier].[(All)].Members`
                # is the single All member. The SQL does not group by such a
                # hierarchy (``strip_all_level_sets``), so the result has no
                # member values for it and the All member is emitted; its cells
                # read the ungrouped rows, also when (All) sets are
                # cross-joined (All x All). Member values are present only
                # when a set-restricting function kept the set in the SQL.
                member_values = [] if _other_level_owns(dname, hier) else col_axis_dim_members.get(dname, [])
                if not member_values:
                    _all = synthetic_all_member_metadata(hier, dname)
                    # The All member is expandable: its children (the data
                    # level) are not in this response, so DisplayInfo reports
                    # "has children" without a count (Bug-9776).
                    _all["has_children"] = True
                    col_members.append(_all)
                else:
                    for idx, mval in enumerate(member_values):
                        col_members.append({
                            "hierarchy": hier,
                            "uname": canonical_member_uname(
                                hier, _lv_name, [mval], is_multi_level=_lv_multi,
                            ),
                            "name": mval,
                            "key": mval,
                            "key_column": _lv_dims[-1] if _lv_dims and _lv_dims[-1] in columns else dname,
                            "caption": BLANK_MEMBER if mval is None or mval is JSON_NULL_MEMBER or mval == "" else str(mval),
                            "lname": f"{hier}.[{_lv_name}]",
                            "lnum": _lv_num,
                            "parent": synthetic_all_member_uname(hier),
                            "has_children": _lv_children,
                            "member_type": 1,
                            "member_ordinal": idx,
                            "children_cardinality": 0,
                        })
                continue
            _lv_paths = (
                _hierarchy_level_key_paths(
                    hier, _lv_name, _lv_rows, dimensions_meta, hierarchy_defs,
                )
                if _lv_multi else None
            )
            if _lv_paths is not None:
                _lv_paths = _order_hierarchy_level_paths(_lv_paths, col_set, hier, _lv_name)
                # Bug-9870 follow-on: a level below the first, named with its
                # full ancestor path and parented on the real ancestor.
                _parent_level = _defined_data_levels(
                    hier, dimensions_meta, hierarchy_defs,
                )[len(_lv_paths[0]) - 2] if _lv_paths else ""
                _lv_dims = _hierarchy_level_dims(hier, _lv_name, dimensions_meta, hierarchy_defs)
                for idx, _path in enumerate(_lv_paths):
                    _path_row = next(
                        r for r in _lv_rows
                        if member_key_paths_equal([row_member_key(r, d) for d in _lv_dims], _path)
                    )
                    _caption_col = (axis_member_caption_columns or {}).get(hier, caption_columns or {}).get(_lv_dims[-1])
                    col_members.append({
                        "dim_values": dict(zip(_lv_dims[:-1], _path[:-1])),
                        "key_column": _lv_dims[-1],
                        "hierarchy": hier,
                        "uname": canonical_member_uname(
                            hier, _lv_name, _path, is_multi_level=True,
                        ),
                        "key": _path[-1],  # Bug-9245: cell lookup keys on the raw member value
                        "caption": _path[-1].name if isinstance(_path[-1], CalculatedGroupKey) else (str(_path_row.get(_caption_col)) if _caption_col and _path_row.get(_caption_col) is not None else _path[-1]),
                        "lname": f"{hier}.[{_lv_name}]",
                        "lnum": _lv_num,
                        "parent": _path_qualified_uname(
                            hier, _parent_level, _path[:-1],
                        ),
                        "has_children": _lv_children,
                        "member_type": 1,
                        "member_ordinal": idx,
                    })
                continue
            for idx, mval in enumerate(col_axis_dim_members.get(dname, [])):
                all_member = synthetic_all_member_uname(hier)
                col_members.append({
                    "hierarchy": hier,
                    "uname": canonical_member_uname(
                        hier, _lv_name, [mval], is_multi_level=_lv_multi,
                    ),
                    "key": mval,  # Bug-9245: cell lookup keys on the raw member value
                    "key_column": _lv_dims[-1] if _lv_dims and _lv_dims[-1] in columns else dname,
                    "caption": BLANK_MEMBER if mval is None or mval is JSON_NULL_MEMBER or mval == "" else str(mval),
                    "lname": f"{hier}.[{_lv_name}]",
                    "lnum": _lv_num,
                    "parent": all_member,
                    "has_children": _lv_children,
                    "member_type": 1,
                    "member_ordinal": idx,
                })

    # Build row axis members
    row_members: list[dict[str, str]] = []
    for hier in row_hierarchies:
        if "[Measures]" in hier:
            specific = _extract_measure_names(row_expr)
            active_measures = specific if specific else measure_cols
            for mname in active_measures:
                row_members.append({
                    "hierarchy": "[Measures]",
                    "uname": f"[Measures].[{_escape_mdx_bracket(mname)}]",
                    "name": mname,
                    "caption": mname,
                    "lname": MEASURES_LEVEL_UNIQUE_NAME,
                    "lnum": "0",
                    "parent": "",
                    "has_children": False,
                })
        else:
            dim_match = re.match(rf'\[{_BB}\]', hier)
            if not dim_match:
                continue
            # Bug-6746: dname keys into raw member maps/rows; unescape ]].
            dname = _unbracket(dim_match.group(1).strip())
            drill_member = _normalize_member_name(row_drilldowns.get(hier, ""))
            # Bug-9856: level identity for a defined hierarchy's level request.
            _lv_name, _lv_num, _lv_multi, _lv_children = _flat_axis_level_identity(
                hier, dname, row_member_filters.get(hier),
                dimensions_meta, hierarchy_defs,
                requested_rollups, axis_expression=row_expr,
            )
            _lv_dims = _hierarchy_level_dims(hier, _lv_name, dimensions_meta, hierarchy_defs)
            _lv_rows = (axis_member_rows or {}).get(hier, rows)
            if hier in (axis_member_rows or {}):
                row_axis_dim_members[dname] = _unique_member_values(r[dname] for r in _lv_rows if dname in r)
            domain = ranked_axis_domains.get(1, {}).get(hier)
            if domain and domain.calculated_names and not _lv_multi:
                row_axis_dim_members[dname] = list(dict.fromkeys(domain.calculated_names))
            if hier in row_ascendants:
                row_members.append(
                    synthetic_all_member_metadata(
                        hier, dname,
                        children_cardinality=len(row_axis_dim_members.get(dname, [])),
                    )
                )
                continue
            if drill_member == "All":
                for mval in row_axis_dim_members.get(dname, []):
                    row_members.append({
                        "hierarchy": hier,
                        "uname": canonical_member_uname(
                            hier, _lv_name, [mval], is_multi_level=_lv_multi,
                        ),
                        "key": mval,  # Bug-9245: cell lookup keys on the raw member value
                        "key_column": _lv_dims[-1] if _lv_dims and _lv_dims[-1] in columns else dname,
                        "caption": BLANK_MEMBER if mval is None or mval is JSON_NULL_MEMBER or mval == "" else str(mval),
                        "lname": f"{hier}.[{_lv_name}]",
                        "lnum": _lv_num,
                        "parent": synthetic_all_member_uname(hier),
                        "has_children": _lv_children,
                        "member_type": 1,
                    })
                continue
            filter_spec = row_member_filters.get(hier)
            if filter_spec and filter_spec[1] == "children":
                # Bug-5519: see column-axis branch above. A LEAF member's
                # `.Children` is the EMPTY set; `[All].Children` is the top
                # data level. Leaf-ness comes from the hierarchy level metadata.
                _children_kind = _member_children_resolution(
                    hier, filter_spec[0], dimensions_meta, hierarchy_defs,
                    filter_spec[2] if len(filter_spec) > 2 else None,
                )
                if _children_kind == "leaf":
                    continue
            if (filter_spec and filter_spec[1] == "members"
                    and isinstance(filter_spec[0], str)
                    and _normalize_member_name(filter_spec[0]) == "All"):
                # Bug-9776: see the column-axis branch above.
                member_values = [] if _other_level_owns(dname, hier) else row_axis_dim_members.get(dname, [])
                if not member_values:
                    _all = synthetic_all_member_metadata(hier, dname)
                    # The All member is expandable: its children (the data
                    # level) are not in this response, so DisplayInfo reports
                    # "has children" without a count (Bug-9776).
                    _all["has_children"] = True
                    row_members.append(_all)
                else:
                    for idx, mval in enumerate(member_values):
                        row_members.append({
                            "hierarchy": hier,
                            "uname": canonical_member_uname(
                                hier, _lv_name, [mval], is_multi_level=_lv_multi,
                            ),
                            "name": mval,
                            "key": mval,
                            "key_column": _lv_dims[-1] if _lv_dims and _lv_dims[-1] in columns else dname,
                            "caption": BLANK_MEMBER if mval is None or mval is JSON_NULL_MEMBER or mval == "" else str(mval),
                            "lname": f"{hier}.[{_lv_name}]",
                            "lnum": _lv_num,
                            "parent": synthetic_all_member_uname(hier),
                            "has_children": _lv_children,
                            "member_type": 1,
                            "member_ordinal": idx,
                            "children_cardinality": 0,
                        })
                continue
            _lv_paths = (
                _hierarchy_level_key_paths(
                    hier, _lv_name, _lv_rows, dimensions_meta, hierarchy_defs,
                )
                if _lv_multi else None
            )
            if _lv_paths is not None:
                _lv_paths = _order_hierarchy_level_paths(_lv_paths, row_set, hier, _lv_name)
                # Bug-9870 follow-on: a level below the first, named with its
                # full ancestor path and parented on the real ancestor.
                _parent_level = _defined_data_levels(
                    hier, dimensions_meta, hierarchy_defs,
                )[len(_lv_paths[0]) - 2] if _lv_paths else ""
                _lv_dims = _hierarchy_level_dims(hier, _lv_name, dimensions_meta, hierarchy_defs)
                for idx, _path in enumerate(_lv_paths):
                    _path_row = next(
                        r for r in _lv_rows
                        if member_key_paths_equal([row_member_key(r, d) for d in _lv_dims], _path)
                    )
                    _caption_col = (axis_member_caption_columns or {}).get(hier, caption_columns or {}).get(_lv_dims[-1])
                    row_members.append({
                        "dim_values": dict(zip(_lv_dims[:-1], _path[:-1])),
                        "key_column": _lv_dims[-1],
                        "hierarchy": hier,
                        "uname": canonical_member_uname(
                            hier, _lv_name, _path, is_multi_level=True,
                        ),
                        "key": _path[-1],  # Bug-9245: cell lookup keys on the raw member value
                        "caption": _path[-1].name if isinstance(_path[-1], CalculatedGroupKey) else (str(_path_row.get(_caption_col)) if _caption_col and _path_row.get(_caption_col) is not None else _path[-1]),
                        "lname": f"{hier}.[{_lv_name}]",
                        "lnum": _lv_num,
                        "parent": _path_qualified_uname(
                            hier, _parent_level, _path[:-1],
                        ),
                        "has_children": _lv_children,
                        "member_type": 1,
                        "member_ordinal": idx,
                    })
                continue
            for idx, mval in enumerate(row_axis_dim_members.get(dname, [])):
                all_member = synthetic_all_member_uname(hier)
                row_members.append({
                    "hierarchy": hier,
                    "uname": canonical_member_uname(
                        hier, _lv_name, [mval], is_multi_level=_lv_multi,
                    ),
                    "key": mval,  # Bug-9245: cell lookup keys on the raw member value
                    "key_column": _lv_dims[-1] if _lv_dims and _lv_dims[-1] in columns else dname,
                    "caption": BLANK_MEMBER if mval is None or mval is JSON_NULL_MEMBER or mval == "" else str(mval),
                    "lname": f"{hier}.[{_lv_name}]",
                    "lnum": _lv_num,
                    "parent": all_member,
                    "has_children": _lv_children,
                    "member_type": 1,
                    "member_ordinal": idx,
                })

    # F-002-05: normalise captions so the Execute axis shows the SAME friendly
    # labels the field list advertised. Measure members: caption <- display_name
    # (Bug-6657). Dimension members: caption <- the projected display-column value
    # keyed by the canonical member identity; UName keeps the key so cell coordinate
    # matching is unaffected. Applied to the plain (non-subtotal) axis members;
    # the subtotal tuple builders below carry their own captions.
    _normalize_member_captions(
        col_members, measure_caption_map, member_caption_lookup,
    )
    _normalize_member_captions(
        row_members, measure_caption_map, member_caption_lookup,
    )

    # Calculations have consumed their input columns. Every cell assembler
    # now uses the same ordered measures the axis owner actually published.
    # Keeping hidden operands here made cross-axis subtotals emit extra cells.
    displayed_measures = list(dict.fromkeys(
        _internal_measure_name(member) for member in [*col_members, *row_members]
        if member.get("hierarchy") == "[Measures]"
    ))
    if displayed_measures:
        measure_cols = displayed_measures

    # A written list of members below the top level has no subtotals: its rows
    # are plain, and ``_written_axis_tuples`` places them.
    _rollups = subtotal_hierarchies or ([subtotal_hierarchy] if subtotal_hierarchy is not None else [])
    if _rollups and all(
        getattr(h, "leaf_only", False) and not getattr(h, "include_all", True)
        and written_points(col_expr if getattr(h, "axis", 1) == 0 else row_expr)
        for h in _rollups
    ):
        subtotal_hierarchy = subtotal_hierarchies = None

    _use_subtotal_cell_data = False
    _cross_axis_subtotals = False
    _per_row_row_tuples: list[list[dict[str, str]]] | None = None
    _per_row_col_tuples: list[list[dict[str, str]]] | None = None
    # F-002-01 fix: track which axes the subtotal branches actually populate
    # so the default-tuple fallback below covers every other shape. The old
    # guards encoded only the single-hierarchy and cross-axis shapes; with
    # two subtotal hierarchies both on ROWS (the standard Excel layout of
    # two hierarchies stacked in the Rows area) neither the subtotal branch
    # nor the fallback assigned col_axis_tuples -> UnboundLocalError.
    _subtotal_col_tuples_set = False
    _subtotal_row_tuples_set = False
    _subtotal_members_on_rows = False
    # Bug-3618 (MIRROR) state: subtotal hierarchy on COLUMNS + flat dim on ROWS.
    _mirror_subtotal = False
    _mirror_col_members: list[dict[str, str]] = []
    _mirror_row_flat_dims: list[str] = []
    _mirror_measures_on_cols = False
    _orig_col_has_measures = any("[Measures]" in h for h in col_hierarchies)
    _original_axis_hierarchies = (list(row_hierarchies), list(col_hierarchies))
    _axis_measure_members = ([m for m in row_members if m.get("hierarchy") == "[Measures]"],
                            [m for m in col_members if m.get("hierarchy") == "[Measures]"])
    # Bug-9788: hierarchy-level ALL_MEMBER metadata and Execute rollup tuples
    # are ONE paired wire contract. A client whose DISCOVER omitted ALL_MEMBER
    # (Excel) must not receive All members as axis data -- its pivot-cache
    # writer refuses Workbook.SaveAs when the axis carries members the
    # metadata never declared (the two-flat-attribute save failure, proven by
    # env A/B on ALEX 2026-09-02). suppress_rollup_all_member owns the pairing;
    # the env switch stays an explicit emergency override for other clients.
    # Bug-9772: ONE decision for how every aggregate coordinate is represented,
    # taken before any rollup row is touched. Excel gets the native All member
    # (the calculated-total profile was retired by Bug-9874).
    from src.dax.cube_model import rollup_wire_mode as _rwm, RollupWireMode

    _wire_mode = _rwm(client_app_name)
    if (
        rows
        and (subtotal_hierarchy is not None or subtotal_hierarchies)
    ):
        if _wire_mode is RollupWireMode.SUPPRESS:
            _before = len(rows)
            rows = _drop_rollup_all_grain_rows(
                rows, subtotal_hierarchy, subtotal_hierarchies,
            )
            logger.info(
                "[XMLA-9644] suppress_rollup_all dropped %s/%s "
                "All-grain rows from the rollup response",
                _before - len(rows),
                _before,
            )
    if subtotal_hierarchies and len(subtotal_hierarchies) > 1 and rows:
        row_sub_hiers = [h for h in subtotal_hierarchies if h.axis == 1]
        col_sub_hiers = [h for h in subtotal_hierarchies if h.axis == 0]

        all_hier_dim_cols: set[str] = set()
        for h in subtotal_hierarchies:
            for lvl in h.levels:
                all_hier_dim_cols.add(lvl.dim_name)
        dim_cols = [d for d in dim_cols if d not in all_hier_dim_cols]

        # Bug-9856: model-defined data levels per hierarchy for identity.
        _defined_levels_by_hier = {
            h.mdx_unique_name: _defined_data_levels(
                h.mdx_unique_name,
                dimensions_meta, hierarchy_defs,
            )
            for h in subtotal_hierarchies
        }
        if row_sub_hiers:
            _per_row_row_tuples = _build_multi_hierarchy_row_tuples(
                rows, row_sub_hiers,
                defined_levels_by_hierarchy=_defined_levels_by_hier,
                caption_columns=dim_caption_col_map,
            )
            row_axis_tuples = _deduplicate_axis_tuples(_per_row_row_tuples)
            row_hierarchies = [
                h.mdx_unique_name
                for h in row_sub_hiers
            ]
            _validate_rollup_tuples(
                rows,
                _per_row_row_tuples,
                row_hierarchies,
                [h.hierarchy_name for h in row_sub_hiers],
                row_axis_tuples,
            )
            row_members = []
            _subtotal_row_tuples_set = True
            _subtotal_members_on_rows = True
        if col_sub_hiers:
            _per_row_col_tuples = _build_multi_hierarchy_row_tuples(
                rows, col_sub_hiers,
                defined_levels_by_hierarchy=_defined_levels_by_hier,
                caption_columns=dim_caption_col_map,
            )
            col_axis_tuples = _deduplicate_axis_tuples(_per_row_col_tuples)
            col_hierarchies = [
                h.mdx_unique_name
                for h in col_sub_hiers
            ]
            _validate_rollup_tuples(
                rows,
                _per_row_col_tuples,
                col_hierarchies,
                [h.hierarchy_name for h in col_sub_hiers],
                col_axis_tuples,
            )
            col_members = []
            _subtotal_col_tuples_set = True
        _cross_axis_subtotals = bool(row_sub_hiers and col_sub_hiers)
        if _cross_axis_subtotals:
            row_hierarchies, col_hierarchies = _original_axis_hierarchies
            row_axis_tuples = _with_axis_measure_positions(row_axis_tuples, row_hierarchies, _axis_measure_members[0])
            col_axis_tuples = _with_axis_measure_positions(col_axis_tuples, col_hierarchies, _axis_measure_members[1])
        _use_subtotal_cell_data = True
    elif subtotal_hierarchy is not None and rows:
        hier_dim_cols = {lvl.dim_name for lvl in subtotal_hierarchy.levels}
        dim_cols = [d for d in dim_cols if d not in hier_dim_cols]

        _st_bracket = subtotal_hierarchy.mdx_unique_name
        if (
            getattr(subtotal_hierarchy, "leaf_only", False)
            and not getattr(subtotal_hierarchy, "include_all", True)
            and len(subtotal_hierarchy.levels) > 1
        ):
            _st_axis_expr = col_set if getattr(subtotal_hierarchy, "axis", 1) == 0 else row_set
            _st_level_dims = [lvl.dim_name for lvl in subtotal_hierarchy.levels]
            _st_level_name = subtotal_hierarchy.levels[-1].name
            if all(d in rows[0] for d in _st_level_dims):
                _raw_paths: list[list[Any]] = []
                _seen_raw: set[tuple[tuple[type, Any], ...]] = set()
                for _r in rows:
                    _p = [row_member_key(_r, d) for d in _st_level_dims]
                    _pid = tuple(member_key_identity(k) for k in _p)
                    if _pid not in _seen_raw:
                        _seen_raw.add(_pid)
                        _raw_paths.append(_p)
                _ordered_paths = _order_hierarchy_level_paths(
                    _raw_paths, _st_axis_expr, _st_bracket, _st_level_name,
                )
                if _ordered_paths != _raw_paths:
                    _order_idx = {
                        tuple(member_key_identity(k) for k in _p): _i
                        for _i, _p in enumerate(_ordered_paths)
                    }
                    rows = sorted(
                        rows,
                        key=lambda _r: _order_idx.get(
                            tuple(member_key_identity(row_member_key(_r, d)) for d in _st_level_dims),
                            len(_order_idx),
                        ),
                    )
        _st_members = _build_subtotal_row_members(
            rows, subtotal_hierarchy,
            defined_levels=_defined_data_levels(
                _st_bracket, dimensions_meta, hierarchy_defs,
            ),
            caption_columns=dim_caption_col_map,
        )
        _validate_rollup_tuples(
            rows,
            [[member] for member in _st_members],
            [_st_bracket],
            [subtotal_hierarchy.hierarchy_name],
            [[member] for member in _st_members],
        )
        if getattr(subtotal_hierarchy, "axis", 1) == 0:
            col_members = _st_members
            col_hierarchies = [_st_bracket]
            # Bug-3618 (MIRROR): a flat (non-subtotal) dimension on the ROWS
            # axis turns this into a cross-axis shape (subtotal members on
            # COLUMNS x flat dim on ROWS). The default single-hierarchy path
            # renders one column member per result row (un-deduplicated) and
            # ignores the row dim when placing cells. Capture the per-row
            # column members + the flat row dims so the mirror cell-data
            # builder can deduplicate Axis0 and align cells to
            # row_pos * |Axis0| + col_pos.
            if dim_cols:
                _mirror_subtotal = True
                _mirror_col_members = _st_members
                _mirror_row_flat_dims = list(dim_cols)
                _mirror_measures_on_cols = _orig_col_has_measures
        else:
            row_members = _st_members
            row_hierarchies = [_st_bracket]
            _subtotal_members_on_rows = True
        _use_subtotal_cell_data = True

    if not _subtotal_col_tuples_set:
        col_axis_tuples = [] if col_axis_explicitly_empty else None
    if not _subtotal_row_tuples_set:
        row_axis_tuples = [] if row_axis_explicitly_empty else None

    @cache
    def calculate_empty_cell(measure: str) -> Any:
        inputs, dependencies = calculation_operand_dependencies(measure, calc_members)
        if not dependencies:
            return None
        if cell_errors:
            # A governed operand error applies even when there is no fact row.
            error = _with_cell_errors([{}], cell_errors, dependencies)[0].get(measure)
            if error is not None:
                return error
        # Scalar formulas see empty inputs at this coordinate. A contextual
        # calculation needs its own governed operands at that coordinate.
        if any(calc.calc_type not in {"arithmetic", "custom"} for calc in dependencies):
            raise ValueError(
                "Cannot evaluate a calculated measure at coordinates without fact rows "
                "in a ranked CrossJoin."
            )
        return evaluate_calc_members(dependencies, [{}], inputs, dim_cols, measures_meta)[0].get(measure)

    # A generated coordinate can have a calculated value even when the query
    # kept every axis position. NON EMPTY is applied after cell placement.
    use_empty_cell_calculation = False
    if ranked_crossjoin_members is not None and calc_members:
        displayed_measures = {
            _internal_measure_name(member)
            for member in [*col_members, *row_members]
            if member["hierarchy"] == "[Measures]"
        } | {slicer_measure}
        use_empty_cell_calculation = (
            any(calc.name in displayed_measures for calc in workbook_measures)
            and has_crossjoin_axis(*(definition.raw_expr for definition in axis_definitions.values()))
        )
        if use_empty_cell_calculation and any(
            axis not in ranked_axis_domains and any(hier != "[Measures]" for hier in hiers)
            for axis, hiers in ((0, col_hierarchies), (1, row_hierarchies))
        ):
            raise ValueError("Calculated measures in a ranked CrossJoin require complete axis coordinates.")

    # Axes and cells share the Cartesian tuple list, including coordinates
    # without fact rows. Explicit emptiness tests prune it after cell placement.
    if parsed is not None and not _use_subtotal_cell_data:
        unscoped = not parsed.where_text and not parsed.contains_subselect
        for axis, hiers, members in ((0, col_hierarchies, col_members), (1, row_hierarchies, row_members)):
            definition = axis_definitions.get(axis)
            if definition is None or (axis == 0 and _subtotal_col_tuples_set) or (axis == 1 and _subtotal_row_tuples_set):
                continue
            plain = unscoped and plain_crossjoin_hierarchies(definition.raw_expr)
            ranked_domains = ranked_axis_domains.get(axis)
            if ranked_domains or plain and not definition.non_empty:
                tuples = _build_cross_product_tuples(
                    hiers, members, domains=ranked_domains,
                    max_positions=int(system_snapshot_get("result.max_rows")),
                )
                if axis == 0:
                    col_axis_tuples = tuples
                else:
                    row_axis_tuples = tuples

    def fallback_rank_order(axis: int) -> dict[str, int] | None:
        definition = axis_definitions.get(axis)
        if ranked_crossjoin_members and definition is not None and any(
            node.kind == "call" and node.name.casefold() == "hierarchize"
            and any(child.kind == "ref" and child.text in ranked_crossjoin_members for child in node.walk())
            for node in parse_mdx_expression(definition.raw_expr).walk()
        ):
            # A rollup or another set owner can still supply this axis.
            # Rank determines its selection but Hierarchize owns its order.
            return None
        return ranked_crossjoin_members

    if not _use_subtotal_cell_data:
        if col_axis_tuples is None:
            col_axis_tuples = _written_axis_tuples(col_expr, col_hierarchies, col_members)
        if row_axis_tuples is None:
            row_axis_tuples = _written_axis_tuples(row_expr, row_hierarchies, row_members)

    # F-002-01: axes not populated by subtotal/full-domain owners keep the
    # existing row-derived tuple treatment (including NON EMPTY).
    if not _subtotal_col_tuples_set and col_axis_tuples is None:
        col_axis_tuples = [] if col_axis_explicitly_empty else (
            _build_existing_axis_tuples(
                col_hierarchies, rows,
                _lone_all_members(col_hierarchies, col_members),
                col_members,
                ranked_members=fallback_rank_order(0),
            ) if len(col_hierarchies) > 1 else None
        )
    if not _subtotal_row_tuples_set and row_axis_tuples is None:
        row_axis_tuples = [] if row_axis_explicitly_empty else (
            _build_existing_axis_tuples(
                row_hierarchies, rows,
                _lone_all_members(row_hierarchies, row_members),
                row_members,
                ranked_members=fallback_rank_order(1),
            ) if len(row_hierarchies) > 1 else None
        )

    # B8 round-2 fix (deep-review Finding 3): mixed shape — subtotal members
    # on the rows axis while the columns axis carries flat (non-subtotal)
    # dims. The column position of each cell depends on the row's own
    # column-dim values, so the cells cannot be placed by the plain member
    # cross product that ``_build_existing_axis_tuples`` falls back to for an
    # axis carrying [Measures] (it returns None there since Bug-9246); this
    # branch builds the per-row column positions instead (Bug-9249).
    _col_positions: list[tuple[tuple[str, ...], str]] | None = None
    _col_flat_dims: list[str] | None = None
    if (
        _use_subtotal_cell_data
        and not _cross_axis_subtotals
        and _subtotal_members_on_rows
        and not _subtotal_col_tuples_set
    ):
        _flat = _build_flat_column_positions(
            col_hierarchies, col_members, measure_cols, slicer_measure,
        )
        if _flat is not None:
            _axis_tuples_override, _col_flat_dims, _col_positions = _flat
            if _axis_tuples_override is not None:
                col_axis_tuples = _axis_tuples_override

    if cell_errors:
        # After every calculation and placement step: only the cell builders
        # below read these values.
        rows = _with_cell_errors(rows, cell_errors, workbook_measures)

    # Bug-3618 (MIRROR): subtotal members on COLUMNS + a flat dim on ROWS.
    # Build the deduplicated Axis0 (subtotal member [x measure]) tuples and a
    # cell-data builder that places each row at row_pos * |Axis0| + col_pos.
    _mirror_cell_data: str | None = None
    if _mirror_subtotal and _mirror_col_members and _mirror_row_flat_dims:
        _mirror_cell_data, _mirror_col_tuples = _build_mirror_subtotal_cell_data(
            rows,
            _mirror_col_members,
            _mirror_row_flat_dims,
            measure_cols,
            slicer_measure,
            _mirror_measures_on_cols,
            measures_meta=cell_measures_meta,
            calc_format_map={
                _cm.name: _cm.format_string
                for _cm in workbook_measures if _cm.format_string
            } or None,
        )
        col_axis_tuples = _mirror_col_tuples
        col_members = []
        if _mirror_measures_on_cols and "[Measures]" not in col_hierarchies:
            col_hierarchies = col_hierarchies + ["[Measures]"]

    # Preserve an explicit empty set even if a later axis-layout owner supplied
    # subtotal or mirror members for the same axis. `None` continues to mean the
    # axis was omitted and keeps the established implicit singleton behaviour.
    if col_axis_explicitly_empty:
        col_hierarchies = []
        col_members = []
        col_axis_tuples = []
    if row_axis_explicitly_empty:
        row_hierarchies = []
        row_members = []
        row_axis_tuples = []

    # Build OlapInfo — need dims dict for slicer
    # Create a minimal dims dict for non-queried dimensions
    dims_for_slicer: dict[str, Any] = {}
    for dname in slicer_dims:
        members_list = dim_members_map.get(dname, [])
        where_member = where_dim_members.get(dname)
        hier, _, grammar, key_path = parse_member_uname(where_member)
        named_level = None
        if grammar == "invalid" and where_member:
            references = [node for node in parse_mdx_expression(where_member).walk()
                          if node.kind == "ref"]
            if references and len(references[0].segments) == 4 and all(
                segment.kind == "name" for segment in references[0].segments
            ):
                segments = references[0].segments
                hier = where_member[:segments[1].end]
                named_level = segments[2].text
                key_path = [segments[3].text]
                grammar = "caption"
        if grammar == "all":
            member = synthetic_all_member_metadata(
                hier, dname, children_cardinality=len(members_list),
            )
        else:
            level, number, multi_level, has_children = _flat_axis_level_identity(
                hier, dname, None, dimensions_meta, hierarchy_defs,
                axis_expression=where_member or "",
            )
            levels = _defined_data_levels(hier, dimensions_meta, hierarchy_defs)
            if named_level and named_level in levels:
                level = named_level
                number = str(levels.index(level) + 1)
                multi_level = len(levels) > 1
                has_children = levels.index(level) < len(levels) - 1
            parent = synthetic_all_member_uname(hier)
            complete_path = (not multi_level or level not in levels
                             or len(key_path) == levels.index(level) + 1)
            if complete_path and multi_level and level in levels and levels.index(level) > 0:
                parent = canonical_member_uname(
                    hier, levels[levels.index(level) - 1], key_path[:-1],
                    is_multi_level=True,
                )
            elif not complete_path:
                parent = None
            key = key_path[-1]
            member = {
                "hierarchy": hier,
                "uname": where_member if named_level or not complete_path else canonical_member_uname(
                    hier, level, key_path, is_multi_level=multi_level,
                ),
                "name": key,
                "key": key,
                "caption": effective_member_caption(None, key),
                "lname": f"{hier}.[{_escape_mdx_bracket(level)}]",
                "lnum": number,
                "member_type": 1,
                "parent": parent,
                "has_children": has_children,
            }
        dims_for_slicer[dname] = {
            "hierarchy": hier,
            "members": [member],
        }

    # Bug-9771: everything above resolved members/axes in the INTERNAL
    # [Name].[Name] grammar. Translate to the conformant WIRE grammar here —
    # the single boundary between resolution and serialisation — so the
    # response Excel receives declares each hierarchy under the dimension node
    # that actually owns it. Applied to the hierarchy lists, every member dict
    # (hierarchy/uname/lname/parent), the pre-built axis tuples, the slicer
    # dims, AND dim_props: _hierarchy_info matches a requested DIMENSION
    # PROPERTY against the axis hierarchy by string equality, so leaving
    # dim_props in the internal form would silently drop every requested
    # property from the grouped hierarchies' HierarchyInfo.
    _wire_map = wire_hierarchy_map(dimensions_meta, hierarchy_defs)
    if _wire_map:
        model_names = {
            internal_hierarchy_unique_name_for(h): h["model_hierarchy_name"]
            for h in hierarchy_defs or [] if "model_hierarchy_name" in h
        }
        _w_col_hierarchies = [_to_wire(h, _wire_map) for h in col_hierarchies]
        _w_row_hierarchies = [_to_wire(h, _wire_map) for h in row_hierarchies]
        _w_col_members = [_wire_member(m, _wire_map, model_names) for m in col_members]
        _w_row_members = [_wire_member(m, _wire_map, model_names) for m in row_members]
        _w_col_axis_tuples = (
            None if col_axis_tuples is None
            else [[_wire_member(m, _wire_map, model_names) for m in tup] for tup in col_axis_tuples]
        )
        _w_row_axis_tuples = (
            None if row_axis_tuples is None
            else [[_wire_member(m, _wire_map, model_names) for m in tup] for tup in row_axis_tuples]
        )
        _w_dims_for_slicer = {
            k: (
                {**v, "hierarchy": _to_wire(v["hierarchy"], _wire_map),
                 "members": [_wire_member(m, _wire_map, model_names) for m in v["members"]]}
                if isinstance(v, dict) and isinstance(v.get("hierarchy"), str)
                else v
            )
            for k, v in (dims_for_slicer or {}).items()
        }
        _w_dim_props = [
            (
                {**p, "hierarchy": _to_wire(p["hierarchy"], _wire_map)}
                if isinstance(p, dict) and isinstance(p.get("hierarchy"), str) and p.get("hierarchy")
                else p
            )
            for p in (dim_props or [])
        ]
    else:
        _w_col_hierarchies, _w_row_hierarchies = col_hierarchies, row_hierarchies
        _w_col_members, _w_row_members = col_members, row_members
        _w_col_axis_tuples, _w_row_axis_tuples = col_axis_tuples, row_axis_tuples
        _w_dims_for_slicer, _w_dim_props = dims_for_slicer, dim_props

    _validate_axis_structure(
        "Axis0", _w_col_hierarchies, _w_col_members, _w_col_axis_tuples,
    )
    _validate_axis_structure(
        "Axis1", _w_row_hierarchies, _w_row_members, _w_row_axis_tuples,
    )
    # Bug-9862 F6: prove the axis COVERS what was asked for, not merely that it
    # invented nothing. Run on the internal (pre-wire) structures: the wire map
    # renames hierarchies consistently across every member field, so identity
    # and coverage are unchanged by it, and the rollup hierarchy names are in
    # the internal form. Costs nothing when no rollup was requested.
    # An axis that a list empties holds no totals either.
    _emptied = (col_axis_explicitly_empty, row_axis_explicitly_empty)
    _validate_requested_rollup_lattice(
        [rollup for rollup in requested_rollups or () if not _emptied[rollup.axis]],
        rows,
        col_hierarchies, col_members, col_axis_tuples,
        row_hierarchies, row_members, row_axis_tuples,
        dimensions_meta, hierarchy_defs,
        all_grain_suppressed=_wire_mode is RollupWireMode.SUPPRESS,
        flat_drilldowns=flat_drilldowns,
    )

    _cell_props = (
        ["CELL_ORDINAL"] if _ordinal_probe else requested_cell_properties(mdx)
    )
    olap_info = _build_olap_info(
        cube, _w_col_hierarchies, _w_row_hierarchies,
        slicer_dims, slicer_measure, _w_dims_for_slicer, _w_dim_props,
        minimal_excel_props=minimal_excel_props,
        last_data_update=last_data_update,
        last_deployed_at=last_deployed_at,
        cell_properties=_cell_props,
        col_axis_tuples=_w_col_axis_tuples,
        row_axis_tuples=_w_row_axis_tuples,
    )

    # Bug-9861: the same All unique name carries the same caption as Discover.
    _excel_all_hiers = _excel_all_caption_hierarchies(
        client_app_name, dimensions_meta, hierarchy_defs,
    )
    if _excel_all_hiers:
        _apply_excel_all_captions(
            [
                *_w_col_members, *_w_row_members,
                *(m for t in (_w_col_axis_tuples or []) for m in t),
                *(m for t in (_w_row_axis_tuples or []) for m in t),
            ],
            _excel_all_hiers,
        )

    # Build Axes
    axes_xml = _build_axes(
        _w_col_hierarchies, _w_col_members,
        _w_row_hierarchies, _w_row_members,
        slicer_dims, slicer_measure,
        _w_dims_for_slicer, {},  # empty measures dict (not needed for slicer rendering)
        _w_dim_props,
        axis_format,
        _w_col_axis_tuples,
        _w_row_axis_tuples,
        minimal_excel_props=minimal_excel_props,
        measure_caption_map=measure_caption_map,
        excel_all_caption_hiers=_excel_all_hiers,
    )

    _calc_fmt: dict[str, str] = {}
    for _cm in workbook_measures:
        if _cm.format_string:
            _calc_fmt[_cm.name] = _cm.format_string
    # Bug-9883: a calculated member that is a whole-number literal -- Excel's
    # COUNT(<set>) probe after reduction -- is an MDX Integer; SSAS types it
    # xsd:int, not xsd:double.
    _integer_calcs = frozenset(
        _cm.name for _cm in workbook_measures
        if _is_integer_calc_expression(_cm.expression)
    )

    if col_axis_explicitly_empty or row_axis_explicitly_empty:
        cell_data = "<CellData/>"
    elif _mirror_cell_data is not None:
        cell_data = _mirror_cell_data
    elif _cross_axis_subtotals and _per_row_row_tuples and _per_row_col_tuples:
        cell_data = _build_cross_axis_subtotal_cell_data(
            rows, _per_row_row_tuples, _per_row_col_tuples,
            measure_cols, slicer_measure,
            measures_meta=cell_measures_meta,
            calc_format_map=_calc_fmt or None,
            axis_positions=(row_axis_tuples, col_axis_tuples),
        )
    elif _use_subtotal_cell_data:
        cell_data = _build_subtotal_cell_data(
            rows, col_members, measure_cols, slicer_measure,
            measures_meta=cell_measures_meta,
            calc_format_map=_calc_fmt or None,
            # F-002-01 fix: in multi-hierarchy single-axis layouts the axis
            # is rendered from deduplicated tuples — pass the per-row tuples
            # so cell ordinals follow the deduplicated axis positions.
            per_row_tuples=_per_row_row_tuples or _per_row_col_tuples,
            # B8 round-2 fix (Finding 3): mixed-shape column position map.
            col_positions=_col_positions,
            col_flat_dims=_col_flat_dims,
            row_members=row_members,
        )
    else:
        # Build CellData from actual query results
        # Map each cell to the correct row in the result data
        cell_data = _build_real_cell_data(
            col_hierarchies, col_members,
            row_hierarchies, row_members,
            measure_cols, slicer_measure,
            rows, dim_cols,
            col_axis_tuples,
            row_axis_tuples,
            measures_meta=cell_measures_meta,
            calc_format_map=_calc_fmt or None,
            cell_properties=_cell_props,
            integer_measures=_integer_calcs,
            axis_aliases=axis_aliases,
            calculate_empty_cell=calculate_empty_cell if use_empty_cell_calculation else None,
        )
    cell_data = _drop_unrequested_cell_properties(cell_data, _cell_props)

    if ranked_non_empty_positions is not None:
        # This predicate uses the requested presence measures independently of
        # the displayed cells. Reuse the position remapper before axis NON EMPTY.
        axis, selected = ranked_non_empty_positions
        _, positions, _, ncols, nrows = _axis_grid(axes_xml, cell_data)
        coordinates = [
            tuple(_xml_text(uname) for uname in _AXIS_UNAME_RE.findall(position))
            for position in positions.get(axis, [])
        ]
        kept = [index for index, coordinate in enumerate(coordinates) if coordinate in selected]
        if {coordinates[index] for index in kept} != selected:
            raise ValueError("NonEmpty over a ranked CrossJoin requires complete axis coordinates.")
        axes_xml, cell_data = _select_axis_positions(
            axes_xml, cell_data, kept if axis == 0 else list(range(ncols)),
            kept if axis == 1 else list(range(nrows)),
        )

    # The one place where a written set gets its order: positions and cells move together.
    written_ranks = [
        {_to_wire(uname, _wire_map): rank for uname, rank in _written_member_ranks(
            axis_set, [*chain.from_iterable(tuples or ()), *members], selected,
        ).items()}
        for axis_set, tuples, members, selected in (
            (col_set, col_axis_tuples, col_members, col_selected_aggregates),
            (row_set, row_axis_tuples, row_members, row_selected_aggregates),
        )
    ]
    if any(written_ranks):
        _, positions, _, ncols, nrows = _axis_grid(axes_xml, cell_data)
        axes_xml, cell_data = _select_axis_positions(axes_xml, cell_data, *(
            _written_position_order(positions[axis], ranks) if ranks and axis in positions else list(range(count))
            for axis, (ranks, count) in enumerate(zip(written_ranks, (ncols, nrows)))
        ))

    # A calculated group stands with its own field, whatever the fields around it.
    _, _positions, _, *_counts = _axis_grid(axes_xml, cell_data)
    _group_order = [
        group_axis_order([
            [_xml_text(uname) for uname in _AXIS_UNAME_RE.findall(position)] for position in _positions[axis]
        ]) if (
            axis in _positions and selected and not written_ranks[axis]
            and all(sel.has_full_level for sel in selected)
        ) else list(range(_counts[axis]))
        for axis, selected in enumerate((col_selected_aggregates, row_selected_aggregates))
    ]
    if _group_order != [list(range(count)) for count in _counts]:
        axes_xml, cell_data = _select_axis_positions(axes_xml, cell_data, *_group_order)

    # Bug-9250: NON EMPTY removes every axis position whose cells are all empty,
    # including members whose measure value is genuinely NULL. The fact-driven
    # query only drops members with no rows, so prune after cell placement.
    # Member-only and ordinal probes, and measureless member browses (no
    # measure column came back), carry no measure cells by design.
    _has_measure_values = bool(
        (set(measure_cols) & set(columns)) or any(cm.calc_type != "aggregate_set" for cm in calc_members)
    )
    if prune_non_empty:
        _ne_axes = non_empty_axes_for_response(
            parsed, has_measure_values=_has_measure_values,
            member_only_probe=member_only_probe, ordinal_probe=_ordinal_probe,
        )
        if _ne_axes:
            axes_xml, cell_data = _prune_non_empty_axes(axes_xml, cell_data, _ne_axes)
    # Bug-10926: one measure listed twice is two positions (after pruning, so
    # a repeat is kept or dropped together with the position it repeats).
    axes_xml, cell_data = _repeat_measure_positions(
        axes_xml, cell_data, col_expr, row_expr,
    )
    # Bug-10924: date levels carry date-typed member values.
    olap_info, axes_xml = _type_date_member_values(
        olap_info, axes_xml, date_level_keys(dimensions_meta, hierarchy_defs),
    )

    return (
        f'<return>'
        f'<root xmlns="{_MDDATASET_NS}"'
        f' xmlns:xsi="{_XSI_NS}"'
        f' xmlns:xsd="{_XSD_NS}">'
        f'{_EXECUTE_XSD}'
        f'{olap_info}'
        f'{axes_xml}'
        f'{cell_data}'
        f'</root>'
        f'</return>'
    )


_AXIS_INDEX = {"COLUMNS": 0, "0": 0, "AXIS(0)": 0, "ROWS": 1, "1": 1, "AXIS(1)": 1}
_AXIS_XML_RE = re.compile(r'<Axis name="Axis([01])">(.*?)</Axis>', re.S)
_AXIS_POSITION_RE = re.compile(r'<Tuple>.*?</Tuple>|<Member\b[^>]*>.*?</Member>', re.S)
_AXIS_UNAME_RE = re.compile(r"<UName>(.*?)</UName>", re.S)
_CELL_XML_RE = re.compile(r'<Cell CellOrdinal="(\d+)">(.*?)</Cell>', re.S)
_NON_NIL_VALUE_RE = re.compile(r'<Value(?![^>]*xsi:nil="true")[^>]*>')


def _axis_grid(
    axes_xml: str, cell_data: str,
) -> tuple[dict[int, str], dict[int, list[str]], dict[int, str], int, int]:
    """The finished axes and cells as (axis bodies, axis positions, cell bodies
    by ordinal, column count, row count). An axis absent from the response
    counts as one position."""
    positions: dict[int, list[str]] = {}
    bodies: dict[int, str] = {}
    for m in _AXIS_XML_RE.finditer(axes_xml):
        idx = int(m.group(1))
        bodies[idx] = m.group(2)
        positions[idx] = _AXIS_POSITION_RE.findall(m.group(2))
    ncols = len(positions[0]) if 0 in positions else 1
    nrows = len(positions[1]) if 1 in positions else 1
    cells = {int(m.group(1)): m.group(2) for m in _CELL_XML_RE.finditer(cell_data)}
    return bodies, positions, cells, ncols, nrows


def _select_axis_positions(
    axes_xml: str, cell_data: str, cols: list[int], rows: list[int],
) -> tuple[str, str]:
    """Rebuild the finished axes and cells so Axis0 holds the old positions
    ``cols`` and Axis1 the old positions ``rows``, in that order. A position
    left out is dropped; a position listed twice appears twice, each with its
    own cells. Cells are renumbered to the new grid."""
    bodies, positions, cells, ncols, _nrows = _axis_grid(axes_xml, cell_data)

    def _rewrite_axis(idx: int, order: list[int]) -> None:
        nonlocal axes_xml
        if idx not in positions or order == list(range(len(positions[idx]))):
            return
        body = bodies[idx]
        spans = [m.span() for m in _AXIS_POSITION_RE.finditer(body)]
        if not spans:
            return
        rebuilt = (
            body[:spans[0][0]]
            + "".join(body[a:b] for a, b in (spans[i] for i in order))
            + body[spans[-1][1]:]
        )
        axes_xml = axes_xml.replace(
            f'<Axis name="Axis{idx}">{body}</Axis>',
            f'<Axis name="Axis{idx}">{rebuilt}</Axis>', 1,
        )

    _rewrite_axis(0, cols)
    _rewrite_axis(1, rows)
    new_cells: list[str] = []
    new_ncols = len(cols)
    for ri, r in enumerate(rows):
        for ci, c in enumerate(cols):
            body = cells.get(r * ncols + c)
            if body is not None:
                new_cells.append(
                    f'<Cell CellOrdinal="{ri * new_ncols + ci}">{body}</Cell>'
                )
    return axes_xml, ("<CellData>" + "".join(new_cells) + "</CellData>"
                      if new_cells else "<CellData/>")


def _prune_non_empty_axes(
    axes_xml: str, cell_data: str, non_empty_axes: set[int],
) -> tuple[str, str]:
    """Bug-9250: drop the positions of each NON EMPTY axis whose cells are all
    empty (no cell, or a nil value), and renumber the remaining cells.

    Works on the finished XML so every cell-data builder is covered by one
    pass. An axis absent from the response counts as one position.
    """
    _bodies, positions, cells, ncols, nrows = _axis_grid(axes_xml, cell_data)
    if not ncols or not nrows:
        return axes_xml, cell_data
    filled = {o for o, body in cells.items() if _NON_NIL_VALUE_RE.search(body)}
    keep_cols = list(range(ncols))
    keep_rows = list(range(nrows))
    if 0 in non_empty_axes and 0 in positions:
        keep_cols = [c for c in keep_cols if any(r * ncols + c in filled for r in range(nrows))]
    if 1 in non_empty_axes and 1 in positions:
        keep_rows = [r for r in keep_rows if any(r * ncols + c in filled for c in range(ncols))]
    if len(keep_cols) == ncols and len(keep_rows) == nrows:
        return axes_xml, cell_data
    return _select_axis_positions(axes_xml, cell_data, keep_cols, keep_rows)


_BRACKET_NAME_RE = re.compile(r'\[((?:[^\]]|\]\])*)\]')
_MEMBER_XML_RE = re.compile(r'<Member Hierarchy="([^"]*)">(.*?)</Member>', re.S)
_LNAME_XML_RE = re.compile(r'<LName>(.*?)</LName>', re.S)
_MEMBER_VALUE_XML_RE = re.compile(r'<MEMBER_VALUE>(.*?)</MEMBER_VALUE>', re.S)
_HIERARCHY_INFO_XML_RE = re.compile(
    r'<HierarchyInfo name="([^"]*)">(.*?)</HierarchyInfo>', re.S,
)
_MEMBER_VALUE_INFO_RE = re.compile(r'<MEMBER_VALUE name="([^"]*)" type="[^"]*"/>')


def _xml_text(value: str) -> str:
    return (
        value.replace("&lt;", "<").replace("&gt;", ">")
        .replace("&quot;", '"').replace("&amp;", "&")
    )


def date_level_keys(
    dimensions_meta: list[dict[str, Any]] | None,
    hierarchy_defs: list[dict[str, Any]] | None,
) -> frozenset[tuple[str, str]]:
    """``(wire hierarchy name, level name)`` of every date level of the cube, lower
    case. Read from ``cube_model.date_level_names``, the same owner the
    schema rowsets type ``LEVEL_DBTYPE`` from."""
    from src.dax.cube_model import build_cube_dimensions, date_level_names, hierarchy_unique_name_for

    return frozenset(
        (hierarchy_unique_name_for(d).casefold(), level.casefold())
        for d in build_cube_dimensions(
            list(dimensions_meta or []), list(hierarchy_defs or []),
        )
        for level in date_level_names(d)
    )


def _member_value_as_datetime(value: str) -> str | None:
    """``value`` as an ``xsd:dateTime`` literal, or None when it is not an ISO
    date or timestamp."""
    text = value.strip()
    if len(text) < 10 or text[4:5] != "-" or text[7:8] != "-":
        return None
    try:
        from datetime import datetime

        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=None).strftime("%Y-%m-%dT%H:%M:%S")


def _type_date_member_values(
    olap_info: str, axes_xml: str, date_levels: frozenset[tuple[str, str]],
) -> tuple[str, str]:
    """Bug-10924: the member value of a date level is a date on the wire.

    Excel bases a Timeline on a date-typed member value. For each hierarchy
    that has a date level, ``MEMBER_VALUE`` is declared without one fixed type
    (its members differ: the All member's value is text, a Day member's is a
    date) and every member states its own: ``xsd:dateTime`` with an ISO value
    for a member of the date level, ``xsd:string`` for any other member. A
    value of a date level that is not an ISO date stays text. Hierarchies
    without a date level are untouched.

    Works on the finished XML so every axis builder is covered by one pass.
    """
    if not date_levels:
        return olap_info, axes_xml
    date_hierarchies = {hier for hier, _level in date_levels}

    def _names(unique_name: str) -> list[str]:
        return [
            _unbracket(body).strip().lower()
            for body in _BRACKET_NAME_RE.findall(_xml_text(unique_name))
        ]

    def _is_date_hierarchy(hierarchy_uname: str) -> bool:
        return _xml_text(hierarchy_uname).casefold() in date_hierarchies

    def _declare(match: re.Match) -> str:
        if not _is_date_hierarchy(match.group(1)):
            return match.group(0)
        body = _MEMBER_VALUE_INFO_RE.sub(
            lambda m: f'<MEMBER_VALUE name="{m.group(1)}"/>', match.group(2),
        )
        return f'<HierarchyInfo name="{match.group(1)}">{body}</HierarchyInfo>'

    def _member(match: re.Match) -> str:
        if not _is_date_hierarchy(match.group(1)):
            return match.group(0)
        body = match.group(2)
        hierarchy_uname = _xml_text(match.group(1)).casefold()
        level = _LNAME_XML_RE.search(body)
        level_names = _names(level.group(1)) if level else []
        is_date_level = bool(level_names) and (hierarchy_uname, level_names[-1]) in date_levels

        def _value(value_match: re.Match) -> str:
            as_date = (
                _member_value_as_datetime(_xml_text(value_match.group(1)))
                if is_date_level else None
            )
            if as_date is None:
                return (
                    f'<MEMBER_VALUE xsi:type="xsd:string">'
                    f'{value_match.group(1)}</MEMBER_VALUE>'
                )
            return f'<MEMBER_VALUE xsi:type="xsd:dateTime">{as_date}</MEMBER_VALUE>'

        return (
            f'<Member Hierarchy="{match.group(1)}">'
            f'{_MEMBER_VALUE_XML_RE.sub(_value, body)}</Member>'
        )

    return (
        _HIERARCHY_INFO_XML_RE.sub(_declare, olap_info),
        _MEMBER_XML_RE.sub(_member, axes_xml),
    )


# Set functions that remove repeated members from their result.
_DISTINCT_SET_FUNCS = frozenset({"distinct", "union", "intersect", "except"})
_MEASURE_MEMBER_RE = re.compile(
    r'<Member Hierarchy="\[Measures\]"[^>]*>\s*<UName>(.*?)</UName>', re.S,
)
_MEMBER_UNAME_RE = re.compile(r'<Member Hierarchy="([^"]*)"[^>]*>\s*<UName>(.*?)</UName>', re.S)


def _repeated_measure_sequence(axis_expr: str) -> list[str] | None:
    """The measures of an axis in the order written, repeats kept, when one
    measure is listed more than once in the axis's measure set; else ``None``.

    Bug-10926: ``{[Measures].[a],[Measures].[a]}`` is a set of two positions
    (Excel's Values area holding one measure twice, the second one for Show
    Values As). Only a plain set literal is read this way: every measure
    member of the axis must be a direct item of the same ``{...}``, and no
    enclosing function may remove repeats.
    """
    stripped = _strip_predicate_measures(axis_expr)
    expression = parse_mdx_expression(stripped)
    if expression.has_error:
        return None

    def _is_measure(node) -> bool:
        return (
            node.kind == "ref" and len(node.segments) == 2
            and node.segments[0].kind == "name"
            and node.segments[0].text.casefold() == "measures"
        )

    total = sum(1 for node in expression.walk() if _is_measure(node))
    holders = [
        node for node in expression.walk()
        if node.kind == "set" and any(_is_measure(item) for item in node.items)
    ]
    if len(holders) != 1:
        return None
    holder = holders[0]
    names = [item.segments[1].text.strip() for item in holder.items if _is_measure(item)]
    if len(names) != total or len(set(names)) == len(names):
        return None
    if any(
        parent.kind == "call" and parent.name.casefold() in _DISTINCT_SET_FUNCS
        for parent in expression.enclosing(holder.start, holder.end)
    ):
        return None
    return names


def _repeat_measure_positions(
    axes_xml: str, cell_data: str, col_expr: str, row_expr: str,
) -> tuple[str, str]:
    """Bug-10926: give every requested measure position its own axis tuple and
    cells when the statement lists one measure more than once.

    The measure is queried once; the repeat is made here, on the finished
    axes and cells, so every cell-data builder (plain, subtotal, mirror,
    cross-axis) is covered by one pass and a repeat can never differ from the
    position it repeats. Within a cross-joined axis the repeats keep the
    place the measure set has in the tuple: positions sharing the members
    written before the measure stay together, in the order written.
    """
    for axis_idx, axis_expr in ((0, col_expr), (1, row_expr)):
        sequence = _repeated_measure_sequence(axis_expr) if axis_expr else None
        if not sequence:
            continue
        _bodies, positions, _cells, ncols, nrows = _axis_grid(axes_xml, cell_data)
        axis_positions = positions.get(axis_idx)
        if not axis_positions:
            continue
        wanted: dict[str, list[int]] = {}
        for occurrence, name in enumerate(sequence):
            wanted.setdefault(
                _xe(f"[Measures].[{_escape_mdx_bracket(name)}]"), [],
            ).append(occurrence)
        prefix_rank: dict[tuple[str, ...], int] = {}
        ordered: list[tuple[int, int, int]] = []
        for index, position in enumerate(axis_positions):
            measure = _MEASURE_MEMBER_RE.search(position)
            if measure is None or measure.group(1) not in wanted:
                ordered = []
                break
            prefix = tuple(
                uname for _hierarchy, uname in _MEMBER_UNAME_RE.findall(
                    position[:measure.start()],
                )
            )
            rank = prefix_rank.setdefault(prefix, len(prefix_rank))
            ordered.extend(
                (rank, occurrence, index) for occurrence in wanted[measure.group(1)]
            )
        if not ordered:
            continue
        order = [index for _rank, _occurrence, index in sorted(ordered)]
        axes_xml, cell_data = _select_axis_positions(
            axes_xml, cell_data,
            order if axis_idx == 0 else list(range(ncols)),
            order if axis_idx == 1 else list(range(nrows)),
        )
    return axes_xml, cell_data


def _build_real_cell_data(
    col_hierarchies: list[str],
    col_members: list[dict],
    row_hierarchies: list[str],
    row_members: list[dict],
    measure_cols: list[str],
    slicer_measure: str | None,
    rows: list[dict[str, Any]],
    dim_cols: list[str],
    col_axis_tuples: list[list[dict[str, str]]] | None = None,
    row_axis_tuples: list[list[dict[str, str]]] | None = None,
    measures_meta: list[dict[str, Any]] | None = None,
    calc_format_map: dict[str, str] | None = None,
    cell_properties: list[str] | None = None,
    integer_measures: frozenset[str] = frozenset(),
    axis_aliases: dict[str, str] | None = None,
    calculate_empty_cell: Callable[[str], Any] | None = None,
) -> str:
    """
    Build CellData from real query-router results.

    Maps the MDDataSet cell ordinals to actual values from the tabular result.
    Cell ordinal = row_index * num_col_tuples + col_index.
    """
    # Build lookup index: (dim_val_tuple) -> row dict for fast lookups
    row_index: dict[tuple, list[dict]] = {}
    for r in rows:
        key = tuple(member_key_identity(row_member_key(r, dc)) for dc in dim_cols)
        row_index.setdefault(key, []).append(r)

    format_map = _cell_format_map(measures_meta, calc_format_map)
    value_types = _cell_value_types(measures_meta)

    # Build column tuples (cartesian product if multiple hierarchies on columns)
    col_tuples: list[dict[str, str]] = []
    if len(col_hierarchies) > 1:
        source_tuples = col_axis_tuples if col_axis_tuples is not None else _build_cross_product_tuples(col_hierarchies, col_members)
        for combo in source_tuples:
            entry: dict[str, str] = {}
            for cm in combo:
                if "[Measures]" in cm["hierarchy"]:
                    entry["__measure__"] = _internal_measure_name(cm)
                else:
                    dim_match = re.match(rf'\[{_BB}\]', cm["hierarchy"])
                    if dim_match:
                        # Bug-6746: dim key matched against raw result columns.
                        # FR-02: use the stable key (not caption) for row lookup —
                        # caption is rewritten by _normalize_member_captions and
                        # no longer matches the raw result-row value.
                        entry[_axis_member_data_column(cm, _unbracket(dim_match.group(1)))] = cm.get("key", cm["caption"])
                        # Bug-9870 follow-on: a path-qualified hierarchy member supplies
                        # its ancestor columns so the row key resolves.
                        entry.update(cm.get("dim_values") or {})
            col_tuples.append(entry)
    else:
        members = col_members if col_axis_tuples is None else [combo[0] for combo in col_axis_tuples]
        for cm in members:
            entry = {}
            if "[Measures]" in cm["hierarchy"]:
                entry["__measure__"] = _internal_measure_name(cm)
            else:
                dim_match = re.match(rf'\[{_BB}\]', cm["hierarchy"])
                if dim_match:
                    # Bug-6746: dim key matched against raw result columns.
                    entry[_axis_member_data_column(cm, _unbracket(dim_match.group(1)))] = cm.get("key", cm["caption"])
                    # Bug-9870 follow-on: a path-qualified hierarchy member supplies
                    # its ancestor columns so the row key resolves.
                    entry.update(cm.get("dim_values") or {})
            col_tuples.append(entry)

    # Build row tuples
    row_tuples: list[dict[str, str]] = []
    if len(row_hierarchies) > 1:
        source_tuples = row_axis_tuples if row_axis_tuples is not None else _build_cross_product_tuples(row_hierarchies, row_members)
        for combo in source_tuples:
            entry = {}
            for rm in combo:
                if "[Measures]" in rm["hierarchy"]:
                    entry["__measure__"] = _internal_measure_name(rm)
                else:
                    dim_match = re.match(rf'\[{_BB}\]', rm["hierarchy"])
                    if dim_match:
                        # Bug-6746: dim key matched against raw result columns.
                        entry[_axis_member_data_column(rm, _unbracket(dim_match.group(1)))] = rm.get("key", rm["caption"])
                        # Bug-9870 follow-on: a path-qualified hierarchy member supplies
                        # its ancestor columns so the row key resolves.
                        entry.update(rm.get("dim_values") or {})
            row_tuples.append(entry)
    else:
        members = row_members if row_axis_tuples is None else [combo[0] for combo in row_axis_tuples]
        for rm in members:
            entry = {}
            if "[Measures]" in rm["hierarchy"]:
                entry["__measure__"] = _internal_measure_name(rm)
            else:
                dim_match = re.match(rf'\[{_BB}\]', rm["hierarchy"])
                if dim_match:
                    # Bug-6746: dim key matched against raw result columns.
                    entry[_axis_member_data_column(rm, _unbracket(dim_match.group(1)))] = rm.get("key", rm["caption"])
                    # Bug-9870 follow-on: a path-qualified hierarchy member supplies
                    # its ancestor columns so the row key resolves.
                    entry.update(rm.get("dim_values") or {})
            row_tuples.append(entry)

    # Cells in the axes' cross product: an axis that is present but returned no
    # tuple has no cells; an absent axis counts as one position.
    cell_count = (
        (len(col_tuples) if (col_hierarchies or col_tuples) else 1)
        * (len(row_tuples) if (row_hierarchies or row_tuples) else 1)
    )
    if not cell_count and (col_axis_tuples == [] or row_axis_tuples == []):
        return '<CellData/>'
    if calculate_empty_cell is not None and cell_count > int(system_snapshot_get("result.max_rows")):
        raise ValueError("A ranked CrossJoin with calculated measures exceeds the configured result row limit.")
    if not row_tuples:
        row_tuples = [{}]
    if not col_tuples:
        col_tuples = [{}]

    # If the MDX has no measure on any axis and no slicer measure, this is a
    # member-discovery query — Excel asks for the dimension members only.
    # Emitting placeholder cells WITHOUT a Value element here used to crash
    # MSOLAP with "a null value was specified", so a VALUE-only request still
    # gets an empty CellData (every cell empty, which the spec allows).
    # Bug-9883: when the statement asks for CELL_ORDINAL (Excel's CUBESET /
    # CUBERANKEDMEMBER statements, e.g. SELECT {HEAD(<set>,1)} ON 0 ... CELL
    # PROPERTIES CELL_ORDINAL) the requested property was returned for no cell
    # at all; SSAS returns a Cell per ordinal. Each cell carries the explicit
    # xsi:nil Value MSOLAP accepts (no default-measure value is computed here).
    has_any_measure = (
        bool(slicer_measure)
        or any(("[Measures]" in m["hierarchy"]) for m in col_members)
        or any(("[Measures]" in m["hierarchy"]) for m in row_members)
    )
    if not has_any_measure:
        if cell_count and "CELL_ORDINAL" in (cell_properties or ()):
            _value = (
                '<Value xsi:nil="true"/>'
                if "VALUE" in (cell_properties or ()) else ''
            )
            return '<CellData>' + ''.join(
                f'<Cell CellOrdinal="{i}">{_value}</Cell>'
                for i in range(cell_count)
            ) + '</CellData>'
        return '<CellData/>'

    xml = '<CellData>'
    ordinal = 0
    for rt in row_tuples:
        for ct in col_tuples:
            # Determine which measure this cell is for
            measure_name = (
                ct.get("__measure__")
                or rt.get("__measure__")
                or slicer_measure
                or (measure_cols[0] if measure_cols else None)
            )

            # Build dimension filter key to look up the row
            key_parts: list[Any] = []
            combined = {**rt, **ct}
            for dc in dim_cols:
                # A hierarchy level can be exposed under a level alias while
                # the cell row index is keyed by its source dimension column.
                # Carry the same member coordinate across that declared alias.
                if dc in combined:
                    key_parts.append(combined[dc])
                    continue
                coordinate = next(
                    (source for name, source in (axis_aliases or {}).items()
                     if name.strip().casefold() == dc.strip().casefold()
                     and source in combined),
                    None,
                )
                if coordinate is None:
                    coordinate = next(
                        (name for name, source in (axis_aliases or {}).items()
                         if source.strip().casefold() == dc.strip().casefold()
                         and name in combined),
                        None,
                    )
                key_parts.append(combined.get(coordinate) if coordinate is not None else None)
            lookup_key = tuple(member_key_identity(part) for part in key_parts)

            val = None
            if measure_name:
                if lookup_key in row_index:
                    val = _single_cell_value(row_index[lookup_key], measure_name)
                elif calculate_empty_cell is not None:
                    val = calculate_empty_cell(measure_name)
            if val is None and measure_name == "cChildren":
                val = len(rows)

            if isinstance(val, CellError):
                xml += _cell_error_xml(ordinal, val)
            elif val is not None:
                try:
                    if measure_name == "cChildren":
                        int_val = int(val)
                        xml += (
                            f'<Cell CellOrdinal="{ordinal}">'
                            f'<Value xsi:type="xsd:int">{int_val}</Value>'
                            f'</Cell>'
                        )
                        ordinal += 1
                        continue
                    if measure_name in integer_measures and float(val).is_integer():
                        float_val = float(val)
                        _value_xml = f'<Value xsi:type="xsd:int">{int(float_val)}</Value>'
                    else:
                        _value_xml, float_val = _numeric_value_xml(
                            val, value_types.get(measure_name or ""),
                        )
                    xml += f'<Cell CellOrdinal="{ordinal}">{_value_xml}'
                    xml += _cell_presentation_xml(float_val, format_map.get(measure_name or ""))
                    xml += '</Cell>'
                except NumericCellTypeError as exc:
                    xml += _cell_error_xml(ordinal, CellError(str(exc)))
                except (ValueError, TypeError):
                    xml += (
                        f'<Cell CellOrdinal="{ordinal}">'
                        f'<Value xsi:type="xsd:string">{_xe(str(val))}</Value>'
                        f'</Cell>'
                    )
            else:
                # Preserve cell ordinals even when there is no measure/value.
                # Excel's member-picker Execute flow relies on the ordinals being
                # present, but the CellInfo schema declares Value as required, so
                # the empty cell needs an explicit xsi:nil Value element. Without
                # it MSOLAP rejects the response with "a null value was specified".
                xml += (
                    f'<Cell CellOrdinal="{ordinal}">'
                    f'<Value xsi:nil="true"/>'
                    f'</Cell>'
                )
            ordinal += 1

    xml += '</CellData>'
    return xml


def _xe(t: str) -> str:
    return (
        str(t)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
