"""
Expert Directive Compliant MDSCHEMA rowset builder.
"""
from __future__ import annotations

from src.dax.kpi_member_functions import (
    KPI_SUPPORT_PREFIX,
    is_kpi_support_name,
    kpi_goal_needs_support_measure,
    kpi_native,
    kpi_property_data_type,
    kpi_has_measure_scope,
    measure_address,
    measure_member_reference,
    ordinary_measure_addresses,
    ordinary_measure_catalogue,
    resolve_kpi_goal_mdx,
    resolve_kpi_property_expr,
    rewrite_ordinary_measure_addresses,
)
from src.dax.xmla_types import MEASURE_DATA_TYPE_BIGINT as MEASURE_DATA_TYPE_BIGINT
from src.dax.xmla_types import dimension_data_type, measure_data_type as measure_data_type, measure_rowset_type

import logging
import re

from typing import Any, Callable

from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.schemas.measure_formats import format_token_to_mdx
from shared.semantic.kpi_formatter import KpiPresentation
from shared.typed_member_ref import JSON_NULL_MEMBER, decode_member_source_value
from shared.semantic.hierarchy_resolver import effective_member_caption
# Import branding constants from constants for Expert Directive 2.6
from src.dax.constants import PROVIDER_VERSION, SERVER_NAME
# Bug-6603: single source of the cube SHAPE (dimension -> hierarchy origin) and the
# field-list grouping key (standalone dims -> one [Dimensions] group node).
from src.dax.cube_model import (
    DBTYPE_DATE,
    DBTYPE_WSTR,
    ORIGIN_ATTRIBUTE,
    schema_update_stamp,
    ORIGIN_KEY_ATTRIBUTE,
    advertise_member_properties,
    advertised_hierarchy_origin,
    hierarchy_origin_for,
    date_level_names,
    default_time_group_member,
    is_date_key_attribute,
    field_list_grouping_enabled,
    HIERARCHY_GROUP_NAME,
    HIERARCHY_GROUP_UNIQUE_NAME,
    TIME_GROUP_NAME,
    TIME_GROUP_UNIQUE_NAME,
    STANDALONE_GROUP_NAME,
    STANDALONE_GROUP_UNIQUE_NAME,
    dimension_unique_name_for,
    hierarchy_unique_name_for,
    is_excel_xmla_client,
    is_grouped_hierarchy,
    is_time_group_member,
    is_standalone_attribute,
    rename_hierarchy_heads,
    wire_hierarchy_map_from_cube_dims,
)
from src.dax.ts_mdx_parser import expression_references
from src.dax.member_uname import (
    CalculatedGroupKey,
    LegacyMemberIndex,
    MEASURES_LEVEL_UNIQUE_NAME,
    UnresolvedMemberKeyPath,
    ancestor_key_path_from_parent_chain,
    build_parent_index,
    canonical_member_uname,
    data_member_name,
    escape_mdx_bracket as _escape_mdx_bracket,
    first_bracket_body,
    member_filter_matches,
    member_key_identity,
    member_key_paths_equal,
    member_uname_typed_key_mask,
    member_key_prefix_matches,
    parse_member_uname,
    synthetic_all_member_metadata,
    synthetic_all_member_uname,
    unescape_member_key,
)
# Bug-9178: Named Query ``@name`` relations are advertised in the XMLA table
# rowsets (DBSCHEMA_TABLES / DBSCHEMA_COLUMNS) with the SAME column builder the
# JDBC catalogue registration uses, so the two channels advertise identical
# output columns from the router's catalogue for the caller.
from src.router_client import build_named_query_relation_columns
from src.trust_metadata import build_trust_footer, model_trust
from src.dax.catalog_naming import (
    CATALOG_NAME_MAX_LENGTH,
    build_catalog_name,
    catalog_views,
)
from src.dax.xmla_config import MDSCHEMA_CONFIG

logger = logging.getLogger(__name__)


def _meta_created() -> str:
    return str(system_snapshot_get("xmla.metadata_created_at"))


def _meta_modified() -> str:
    return str(system_snapshot_get("xmla.metadata_modified_at"))


def _datasource_url_fallback() -> str:
    override = system_snapshot_get("xmla.datasource_url_fallback")
    if override:
        return str(override)
    return get_settings().GATEWAY_XMLA_PUBLIC_URL.rstrip("/") + "/api/v1/xmla/"

_cfg: dict = MDSCHEMA_CONFIG


_ROWSETS = _cfg["rowsets"]
_SCHEMA_GUIDS: dict[str, str] = _cfg.get("schema_guids", {})
_XML_METADATA_SERVER: dict[str, str] = _cfg["xml_metadata_server"]

_ROWSET_NS = "urn:schemas-microsoft-com:xml-analysis:rowset"
_SQL_NS    = "urn:schemas-microsoft-com:xml-sql"

# Bug-9786: MDSCHEMA_PROPERTIES.PROPERTY_ORIGIN, per the MDPROP_ORIGIN
# enumeration:
#
#   1  MD_PROPERTY_ORIGIN_USER_DEFINED      a property the MODELLER defined
#   2  MD_PROPERTY_ORIGIN_SYSTEM_ENABLED    an INTRINSIC property every provider has
#   4  MD_PROPERTY_ORIGIN_SYSTEM_INTERNAL   provider-internal, not for clients
#
# Every property this module advertises -- MEMBER_KEY, MEMBER_CAPTION,
# PARENT_UNIQUE_NAME, DISPLAY_INFO, VALUE, FORMAT_STRING and the rest -- is
# INTRINSIC. They were all emitted as USER_DEFINED, which tells a client the cube
# carries 13 custom member properties on EVERY level (2,419 rows across this
# model's 186 levels).
#
# Excel believed it and tried to write them into the PivotTable cache as custom
# member properties whose names collide with its own intrinsic ones. The saved
# workbook came back "Damage to the file was so extensive that repairs were not
# possible", and reopened as plain values with no PivotTable. Saving a
# measure-only sheet worked, because with no dimension on the axis Excel never
# asks for member properties -- which is exactly the difference the user
# observed, and the request Excel made immediately before each failed save.
_PROPERTY_ORIGIN_INTRINSIC = "2"


def _private_cube_row(row: dict[str, Any], name: str, schema_date: str | None) -> None:
    """A private grouping cube is its own cube, as SSAS lists a session cube:
    its own caption, no base cube, its schema dated at its CREATE. A
    BASE_CUBE_NAME of the catalogue declares a perspective, and the catalogue's
    old date says nothing changed; either way Excel keeps the catalogue's
    metadata for the grouped field (Bug-10927)."""
    row.update(CUBE_NAME=name, CUBE_CAPTION=name)
    row.pop("BASE_CUBE_NAME", None)
    # The catalogue's GUID would make the view the same cube to a client's
    # metadata cache; SSAS gives a session cube none.
    row.pop("CUBE_GUID", None)
    if schema_date:
        row["LAST_SCHEMA_UPDATE"] = schema_date


def build_discover_response(
    request_type: str,
    catalog_name: str,
    model_id: str,
    measures: list[dict[str, Any]],
    dimensions: list[dict[str, Any]],
    endpoint_url: str = "",
    properties: dict[str, str] | None = None,
    restrictions: dict[str, list[str]] | None = None,
    tenant_models: list[dict[str, Any]] | None = None,
    member_data: dict[str, dict] | None = None,
    trust_meta: dict[str, Any] | None = None,
    hierarchy_defs: list[dict[str, Any]] | None = None,  # kept for caller compat
    named_sets: list[dict[str, Any]] | None = None,
    kpis: list[dict[str, Any]] | None = None,
    named_queries: list[dict[str, Any]] | None = None,
    cube_name: str | None = None,
    session_cube_names: tuple[str, ...] = (),
    session_rows: Callable[[str, list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
    private_schema_dates: dict[str, str] | None = None,
    base_schema_date: str | None = None,
    csdl_metadata: str | None = None,
    kpi_support: dict[tuple[str, str], str] | None = None,
) -> str:
    rtype = request_type.upper()

    if rtype == "DISCOVER_SCHEMA_ROWSETS":
        return _build_schema_rowsets_xml(restrictions)
    if rtype == "DISCOVER_XML_METADATA":
        # Bug-10554: Power BI's live connection reads the server description
        # before the model. The caller refuses every other form of the request.
        return _build_rowset_xml(_ROWSETS[rtype]["columns"], [{"METADATA": _server_reference()}])
    if rtype == "DISCOVER_CSDL_METADATA":
        # Bug-10554: the caller builds the document from the tabular model of
        # the connected catalog, so the catalog restriction is already applied.
        rows = [{"METADATA": csdl_metadata}] if csdl_metadata else []
        return _build_rowset_xml(_ROWSETS[rtype]["columns"], rows)

    rows = _get_rows(
        rtype, catalog_name, model_id, measures, dimensions, endpoint_url,
        properties or {}, restrictions or {}, tenant_models, member_data or {},
        trust_meta or {}, named_sets or [], kpis or [], named_queries or [],
        kpi_support,
    )
    # A private grouping cube lives in its source catalog. Keep those two
    # identities separate before applying the caller's CUBE_NAME restriction.
    if cube_name:
        for row in rows:
            if "CUBE_NAME" in row:
                row["CUBE_NAME"] = cube_name
        if rtype == "MDSCHEMA_CUBES":
            for row in rows:
                _private_cube_row(row, cube_name, (private_schema_dates or {}).get(cube_name))
    elif rtype == "MDSCHEMA_CUBES" and base_schema_date:
        # The session has used a private view: the base cube reads newer than
        # it, so the client reloads the base fields at Ungroup (Bug-10927).
        for row in rows:
            row["LAST_SCHEMA_UPDATE"] = max(row["LAST_SCHEMA_UPDATE"], base_schema_date)
    if session_rows is not None:
        # A private grouping view answers in the shape SSAS gives (Bug-10927).
        rows = session_rows(rtype, rows)
    if rtype == "MDSCHEMA_CUBES" and session_cube_names:
        for name in session_cube_names:
            private_rows = _rows_cubes(catalog_name, [], trust_meta or {})
            for row in private_rows:
                _private_cube_row(row, name, (private_schema_dates or {}).get(name))
            rows.extend(private_rows)
    rows = _apply_restrictions(rtype, rows, restrictions or {})

    col_defs = _ROWSETS[rtype]["columns"] if rtype in _ROWSETS else [{"name": k, "type": "string"} for k in (rows[0].keys() if rows else [])]
    return _build_rowset_xml(col_defs, rows)


# Bug-9775: rowsets whose builder ALREADY consumes `restrictions` itself, with
# semantics the generic filter must not second-guess (MDSCHEMA_MEMBERS resolves
# TREE_OP relative to a member; the others are shaped by their own rules).
_SELF_RESTRICTING_ROWSETS = frozenset({
    "MDSCHEMA_CATALOGS",  # alias-aware in _get_rows (Bug-9853)
    "DBSCHEMA_CATALOGS",
    "MDSCHEMA_MEMBERS",
    "MDSCHEMA_PROPERTIES",
    "DISCOVER_PROPERTIES",
    "DISCOVER_SCHEMA_ROWSETS",
})

# Restriction columns that are BITMASKS, not string values. Bit 1 = the
# "normal" case (visible / user-defined), bit 2 = the complement. Comparing
# these with string equality would wrongly drop every row.
_VISIBILITY_RESTRICTIONS = {
    "HIERARCHY_VISIBILITY": "HIERARCHY_IS_VISIBLE",
    "LEVEL_VISIBILITY": "LEVEL_IS_VISIBLE",
    "DIMENSION_VISIBILITY": "DIMENSION_IS_VISIBLE",
    "MEASURE_VISIBILITY": "MEASURE_IS_VISIBLE",
}
# Bit-mask restrictions: a row matches when it shares a bit with the mask. A
# flat date field carries two origin bits (attribute and key attribute).
_BITMASK_RESTRICTIONS = frozenset({"HIERARCHY_ORIGIN", "LEVEL_ORIGIN"})


def _apply_restrictions(
    rtype: str,
    rows: list[dict[str, str]],
    restrictions: dict[str, list[str]],
) -> list[dict[str, str]]:
    """Filter a built rowset by the client's DISCOVER restrictions (Bug-9775).

    The rowset builders were written to emit the whole catalogue and never
    consulted restrictions, so a request for ONE hierarchy returned all 86 rows
    — including rows for other dimensions and for [Measures]. The gateway
    ADVERTISES restriction support in DISCOVER_SCHEMA_ROWSETS, so returning
    unrelated rows breaks the provider contract Excel relies on when it
    assembles the field list.

    Deliberately CONSERVATIVE: a restriction is only applied when the column it
    names actually exists on the emitted rows. An unrecognised restriction is
    IGNORED rather than matched against nothing — narrowing only where the
    semantics are understood means this can never blank out a rowset and make
    the client worse off than the unfiltered behaviour it replaces.
    """
    if not rows or not restrictions or rtype in _SELF_RESTRICTING_ROWSETS:
        return rows

    available = set(rows[0].keys())
    out = rows
    for key, values in restrictions.items():
        wanted = [v for v in (values or []) if v not in (None, "")]
        if not wanted:
            continue
        column = _VISIBILITY_RESTRICTIONS.get(key, key)
        if column not in available:
            continue  # not a column of this rowset — ignore, never match-nothing

        if key in _VISIBILITY_RESTRICTIONS:
            try:
                mask = int(wanted[0])
            except (TypeError, ValueError):
                continue
            want_visible = bool(mask & 1)
            want_hidden = bool(mask & 2)
            if want_visible and want_hidden:
                continue  # both accepted: no narrowing
            out = [
                r for r in out
                if (str(r.get(column, "")).lower() == "true") == want_visible
            ]
        elif key in _BITMASK_RESTRICTIONS:
            try:
                mask = int(wanted[0])
            except (TypeError, ValueError):
                continue
            def _origin_ok(r: dict[str, str]) -> bool:
                try:
                    return bool(int(r.get(column, "0") or 0) & mask)
                except (TypeError, ValueError):
                    return True
            out = [r for r in out if _origin_ok(r)]
        else:
            allowed = set(wanted)
            out = [r for r in out if str(r.get(column, "")) in allowed]
    return out

# XSD built-in types must be referenced with the ``xs:`` prefix. The inline rowset
# schema is nested under a ``<root xmlns="...rowset">`` element, so an UNPREFIXED
# ``type="string"`` resolves (via the inherited default namespace) to the rowset
# target namespace — where ``string`` is undefined — making the schema invalid.
# Lenient clients (curl, our XMLA probes) ignore it, but Excel's MSOLAP validates
# the schema strictly and rejects the rowset ("cannot retrieve list of databases").
# Custom types declared IN the target namespace (uuid, row, xmlDocument) must stay
# unprefixed so they resolve to the rowset namespace.
_XSD_BUILTIN_TYPES = frozenset({
    "string", "int", "integer", "long", "short", "decimal", "double", "float",
    "boolean", "dateTime", "date", "time", "base64Binary",
    "unsignedInt", "unsignedShort", "unsignedLong", "unsignedByte", "byte",
})
_ROWSET_CUSTOM_TYPES = frozenset({"uuid", "row", "xmlDocument"})




def _qualify_xsd_type(xsd_type: str) -> str:
    """Return the schema type reference, prefixing XSD built-ins with ``xs:``.

    Custom rowset-namespace types (uuid/row/xmlDocument) are returned unchanged.
    An unrecognised type (neither a known built-in nor a custom type) is returned
    as-is but LOGGED — a typo'd or newly-added config type emitted bare would
    silently re-introduce the invalid-schema condition (Bug-5518).
    """
    if xsd_type in _XSD_BUILTIN_TYPES:
        return f"xs:{xsd_type}"
    if xsd_type not in _ROWSET_CUSTOM_TYPES:
        logger.warning(
            "mdschema: unrecognised XSD type %r emitted unprefixed; if it is an "
            "XSD built-in, add it to _XSD_BUILTIN_TYPES (Bug-5518)", xsd_type,
        )
    return xsd_type


def _build_rowset_xml(col_defs: list[dict], rows: list[dict[str, Any]]) -> str:
    """
    Render a MSOLAP-compatible rowset string with proper XSD types.
    Column definitions from mdschema_config.json specify name, type, required,
    and maxOccurs for each rowset field.
    """
    col_elements = ""
    for cdef in col_defs:
        name = cdef["name"]
        xsd_type = cdef.get("type", "string")
        required = cdef.get("required", False)
        max_occurs = cdef.get("maxOccurs", "")
        attrs = ""
        if max_occurs:
            attrs += f' maxOccurs="{max_occurs}"'
        if not required:
            attrs += ' minOccurs="0"'
        # ``field`` is the column's display name when it is not itself a valid
        # element name (a DAX answer's ``Table[Column]``, Bug-10554).
        field = _xe(cdef.get("field", name))
        col_elements += f'<xs:element{attrs} name="{name}" sql:field="{field}" type="{_qualify_xsd_type(xsd_type)}"/>'

    schema = (
        f'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:sql="{_SQL_NS}" xmlns="{_ROWSET_NS}" elementFormDefault="qualified" '
        f'targetNamespace="{_ROWSET_NS}">'
        f'<xs:element name="root"><xs:complexType>'
        f'<xs:sequence maxOccurs="unbounded" minOccurs="0">'
        f'<xs:element name="row" type="row"/>'
        f'</xs:sequence></xs:complexType></xs:element>'
        f'<xs:simpleType name="uuid"><xs:restriction base="xs:string">'
        f'<xs:pattern value="[0-9a-zA-Z]{{8}}-[0-9a-zA-Z]{{4}}-[0-9a-zA-Z]{{4}}-[0-9a-zA-Z]{{4}}-[0-9a-zA-Z]{{12}}"/>'
        f'</xs:restriction></xs:simpleType>'
        f'<xs:complexType name="xmlDocument"><xs:sequence><xs:any/></xs:sequence></xs:complexType>'
        f'<xs:complexType name="row"><xs:sequence>{col_elements}</xs:sequence></xs:complexType>'
        f'</xs:schema>'
    )

    # Only emit columns that are either present in the row data or REQUIRED.
    # Optional columns (minOccurs="0") can safely be absent from XML — MSOLAP
    # handles missing optional elements correctly. The original null-column crash
    # was caused by required columns being missing, not optional ones.
    # Emitting ALL columns (including optional uuid/boolean) with bad defaults
    # breaks MDSCHEMA_CUBES and other rowsets.
    _TYPE_DEFAULTS = {
        "string": "", "uuid": "00000000-0000-0000-0000-000000000000",
        "int": "0", "unsignedInt": "0", "unsignedShort": "0",
        "unsignedLong": "0", "short": "0", "boolean": "false",
        "dateTime": _meta_created(), "double": "0", "float": "0",
        "decimal": "0",
    }
    required_cols: set[str] = set()
    col_type_map: dict[str, str] = {}
    for cdef in col_defs:
        col_type_map[cdef["name"]] = cdef.get("type", "string")
        if cdef.get("required", False):
            required_cols.add(cdef["name"])

    col_names = [cdef["name"] for cdef in col_defs]
    row_fragments = []
    for row_dict in rows:
        cells = []
        for col in col_names:
            value = row_dict.get(col)
            # Text and binary have valid empty values. MSOLAP refuses to
            # parse empty numeric cells such as NUMERIC_PRECISION.
            if col_type_map.get(col) == "xmlDocument" and value:
                # An XML document cell is the document itself, as Analysis
                # Services sends it; the value is XML this module built.
                cells.append(f"<{col}>{value}</{col}>")
            elif isinstance(value, (list, tuple)):
                # A maxOccurs="unbounded" column: one element per value.
                cells.extend(f"<{col}>{_xe(str(item))}</{col}>" for item in value)
            elif value is not None and (
                value != "" or col_type_map.get(col, "string") in {"string", "base64Binary"}
            ):
                cells.append(f"<{col}>{_xe(str(value))}</{col}>")
            elif col in required_cols:
                # Required column missing from data — emit type-appropriate default
                default = _TYPE_DEFAULTS.get(col_type_map.get(col, "string"), "")
                cells.append(f"<{col}>{_xe(default)}</{col}>")
            # else: optional column not in data — skip it (safe for MSOLAP)
        row_fragments.append(f"<row>{''.join(cells)}</row>")
    rows_xml = "".join(row_fragments)

    return (
        f'<return><root xmlns="{_ROWSET_NS}"'
        f' xmlns:xsd="http://www.w3.org/2001/XMLSchema"'
        f' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"{schema}{rows_xml}</root></return>"
    )

def _server_reference() -> str:
    """The server object of DISCOVER_XML_METADATA with ObjectExpansion ReferenceOnly."""
    server = _XML_METADATA_SERVER
    level = _xe(server["compatibility_level"])
    return (
        '<Server xmlns="http://schemas.microsoft.com/analysisservices/2003/engine">'
        f"<Name>{_xe(SERVER_NAME)}</Name><ID>{_xe(SERVER_NAME)}</ID>"
        f"<CreatedTimestamp>{_xe(_meta_created())}</CreatedTimestamp>"
        f"<LastSchemaUpdate>{_xe(_meta_modified())}</LastSchemaUpdate>"
        f"<Version>{_xe(PROVIDER_VERSION)}</Version><Edition>{_xe(server['edition'])}</Edition>"
        '<ddl300:ServerMode xmlns:ddl300="http://schemas.microsoft.com/analysisservices/2011/engine/300">'
        f"{_xe(server['server_mode'])}</ddl300:ServerMode>"
        '<ddl400:ServerLocation xmlns:ddl400="http://schemas.microsoft.com/analysisservices/2012/engine/400">'
        f"{_xe(server['server_location'])}</ddl400:ServerLocation>"
        '<ddl400:DefaultCompatibilityLevel xmlns:ddl400="http://schemas.microsoft.com/analysisservices/2012/engine/400">'
        f"{level}</ddl400:DefaultCompatibilityLevel>"
        '<ddl600:SupportedCompatibilityLevels xmlns:ddl600="http://schemas.microsoft.com/analysisservices/2013/engine/600">'
        f"{level}</ddl600:SupportedCompatibilityLevels>"
        "</Server>"
    )


def _build_schema_rowsets_xml(restrictions: dict[str, list[str]] | None = None) -> str:
    """
    Build DISCOVER_SCHEMA_ROWSETS with one row per advertised schema.

    Compare Excel discovery behaviour with Microsoft Analysis Services
    reference captures (Bug-10554). OlaPy reproduced the Excel crash and
    cannot serve as a baseline. Historical source for the decision ledger:
    3252273e3d5db6b5441b780886237cb05a3715ce:tessallite/scripts/bug-details.md:448.

    The SchemaName restriction is honoured: a client that asks for one rowset
    gets that rowset's row only. Excel reads row 0 of such a request to find
    where a visibility restriction sits; an unfiltered reply put
    DBSCHEMA_TABLES there, Excel found no visibility restriction, and wrote
    one at index -1 of its restriction array, corrupting its own heap during
    Group (Bug-10927).
    """
    # Each restriction type is an unqualified name, such as "string".
    _RESTRICTIONS: dict[str, list[tuple[str, str]]] = {
        "DBSCHEMA_TABLES": [
            ("TABLE_CATALOG", "string"), ("TABLE_SCHEMA", "string"),
            ("TABLE_NAME", "string"), ("TABLE_TYPE", "string"),
            ("TABLE_OLAP_TYPE", "string"),
        ],
        "DISCOVER_DATASOURCES": [
            ("DataSourceName", "string"), ("URL", "string"),
            ("ProviderName", "string"), ("ProviderType", "string"),
            ("AuthenticationMode", "string"),
        ],
        "DISCOVER_INSTANCES": [("INSTANCE_NAME", "string")],
        "DISCOVER_KEYWORDS": [("Keyword", "string")],
        "DBSCHEMA_CATALOGS": [("CATALOG_NAME", "string")],
        "DISCOVER_LITERALS": [("LiteralName", "string")],
        "DISCOVER_PROPERTIES": [("PropertyName", "string")],
        "DISCOVER_SCHEMA_ROWSETS": [("SchemaName", "string")],
        "DMSCHEMA_MINING_MODELS": [
            ("MODEL_CATALOG", "string"), ("MODEL_SCHEMA", "string"),
            ("MODEL_NAME", "string"), ("MODEL_TYPE", "string"),
            ("SERVICE_NAME", "string"), ("SERVICE_TYPE_ID", "unsignedInt"),
            ("MINING_STRUCTURE", "string"),
        ],
        "MDSCHEMA_ACTIONS": [
            ("CATALOG_NAME", "string"), ("SCHEMA_NAME", "string"),
            ("CUBE_NAME", "string"), ("ACTION_NAME", "string"),
            ("ACTION_TYPE", "int"), ("COORDINATE", "string"),
            ("COORDINATE_TYPE", "int"), ("INVOCATION", "int"),
            ("CUBE_SOURCE", "unsignedShort"),
        ],
        "MDSCHEMA_CUBES": [
            ("CATALOG_NAME", "string"), ("SCHEMA_NAME", "string"),
            ("CUBE_NAME", "string"), ("CUBE_SOURCE", "unsignedShort"),
            ("BASE_CUBE_NAME", "string"),
        ],
        "MDSCHEMA_DIMENSIONS": [
            ("CATALOG_NAME", "string"), ("SCHEMA_NAME", "string"),
            ("CUBE_NAME", "string"), ("DIMENSION_NAME", "string"),
            ("DIMENSION_UNIQUE_NAME", "string"), ("CUBE_SOURCE", "unsignedShort"),
            ("DIMENSION_VISIBILITY", "unsignedShort"),
        ],
        "MDSCHEMA_FUNCTIONS": [
            ("LIBRARY_NAME", "string"), ("INTERFACE_NAME", "string"),
            ("FUNCTION_NAME", "string"), ("ORIGIN", "int"),
        ],
        "MDSCHEMA_HIERARCHIES": [
            ("CATALOG_NAME", "string"), ("SCHEMA_NAME", "string"),
            ("CUBE_NAME", "string"), ("DIMENSION_UNIQUE_NAME", "string"),
            ("HIERARCHY_NAME", "string"), ("HIERARCHY_UNIQUE_NAME", "string"),
            ("HIERARCHY_ORIGIN", "unsignedShort"), ("CUBE_SOURCE", "unsignedShort"),
            ("HIERARCHY_VISIBILITY", "unsignedShort"),
        ],
        "MDSCHEMA_INPUT_DATASOURCES": [
            ("CATALOG_NAME", "string"), ("SCHEMA_NAME", "string"),
            ("DATASOURCE_NAME", "string"), ("DATASOURCE_TYPE", "string"),
        ],
        "MDSCHEMA_KPIS": [
            ("CATALOG_NAME", "string"), ("SCHEMA_NAME", "string"),
            ("CUBE_NAME", "string"), ("KPI_NAME", "string"),
            ("CUBE_SOURCE", "unsignedShort"),
        ],
        "MDSCHEMA_LEVELS": [
            ("CATALOG_NAME", "string"), ("SCHEMA_NAME", "string"),
            ("CUBE_NAME", "string"), ("DIMENSION_UNIQUE_NAME", "string"),
            ("HIERARCHY_UNIQUE_NAME", "string"), ("LEVEL_NAME", "string"),
            ("LEVEL_UNIQUE_NAME", "string"), ("LEVEL_ORIGIN", "unsignedShort"),
            ("CUBE_SOURCE", "unsignedShort"), ("LEVEL_VISIBILITY", "unsignedShort"),
        ],
        "MDSCHEMA_MEASUREGROUPS": [
            ("CATALOG_NAME", "string"), ("SCHEMA_NAME", "string"),
            ("CUBE_NAME", "string"), ("MEASUREGROUP_NAME", "string"),
        ],
        "MDSCHEMA_MEASUREGROUP_DIMENSIONS": [
            ("CATALOG_NAME", "string"), ("SCHEMA_NAME", "string"),
            ("CUBE_NAME", "string"), ("MEASUREGROUP_NAME", "string"),
            ("DIMENSION_UNIQUE_NAME", "string"), ("DIMENSION_VISIBILITY", "unsignedShort"),
        ],
        "MDSCHEMA_MEASURES": [
            ("CATALOG_NAME", "string"), ("SCHEMA_NAME", "string"),
            ("CUBE_NAME", "string"), ("MEASURE_NAME", "string"),
            ("MEASURE_UNIQUE_NAME", "string"), ("MEASUREGROUP_NAME", "string"),
            ("CUBE_SOURCE", "unsignedShort"), ("MEASURE_VISIBILITY", "unsignedShort"),
        ],
        "MDSCHEMA_MEMBERS": [
            ("CATALOG_NAME", "string"), ("SCHEMA_NAME", "string"),
            ("CUBE_NAME", "string"), ("DIMENSION_UNIQUE_NAME", "string"),
            ("HIERARCHY_UNIQUE_NAME", "string"), ("LEVEL_UNIQUE_NAME", "string"),
            ("LEVEL_NUMBER", "unsignedInt"), ("MEMBER_NAME", "string"),
            ("MEMBER_UNIQUE_NAME", "string"), ("MEMBER_CAPTION", "string"),
            ("MEMBER_TYPE", "int"), ("TREE_OP", "int"),
            ("CUBE_SOURCE", "unsignedShort"),
        ],
        "MDSCHEMA_PROPERTIES": [
            ("CATALOG_NAME", "string"), ("SCHEMA_NAME", "string"),
            ("CUBE_NAME", "string"), ("DIMENSION_UNIQUE_NAME", "string"),
            ("HIERARCHY_UNIQUE_NAME", "string"), ("LEVEL_UNIQUE_NAME", "string"),
            ("MEMBER_UNIQUE_NAME", "string"), ("PROPERTY_NAME", "string"),
            ("PROPERTY_TYPE", "string"), ("PROPERTY_CONTENT_TYPE", "string"),
            ("PROPERTY_ORIGIN", "unsignedShort"), ("CUBE_SOURCE", "unsignedShort"),
            ("PROPERTY_VISIBILITY", "unsignedShort"),
        ],
        "MDSCHEMA_SETS": [
            ("CATALOG_NAME", "string"), ("SCHEMA_NAME", "string"),
            ("CUBE_NAME", "string"), ("SET_NAME", "string"),
            ("SCOPE", "int"),
        ],
        # Bug-5430: Power BI / Tabular discovery rowsets advertised so a
        # discovering client knows the gateway dispatches them. Names, order
        # and types are the Analysis Services engine's (Bug-10554): Power
        # BI's client finds a rowset by its GUID and restriction list.
        "DISCOVER_CSDL_METADATA": [
            ("CATALOG_NAME", "string"), ("PERSPECTIVE_NAME", "string"),
            ("VERSION", "string"), ("IGNORE_TRANSLATIONS", "boolean"),
            ("PRINT_ALL_TRANSLATIONS", "boolean"),
        ],
        "DISCOVER_CALC_DEPENDENCY": [
            ("DATABASE_NAME", "string"), ("OBJECT_TYPE", "string"),
            ("QUERY", "string"), ("KIND", "string"), ("OBJECT_CATEGORY", "string"),
        ],
        "DISCOVER_XML_METADATA": [
            (name, "string") for name in (
                "DatabaseID", "DimensionID", "CubeID", "MeasureGroupID", "PartitionID",
                "PerspectiveID", "DimensionPermissionID", "RoleID", "DatabasePermissionID",
                "MiningModelID", "MiningModelPermissionID", "DataSourceID", "MiningStructureID",
                "AggregationDesignID", "TraceID", "MiningStructurePermissionID",
                "CubePermissionID", "AssemblyID", "MdxScriptID", "DataSourceViewID",
                "DataSourcePermissionID", "CalculatedColumns", "ObjectExpansion",
                "DBWorkloadGroupID", "ResourcePoolID",
            )
        ] + [("ModifiedAfter", "dateTime")],
    }

    # Preserve discovery order, starting with DBSCHEMA_TABLES.
    # The Tabular rowsets (Bug-5430, Bug-10554) are appended after the SSAS roster.
    _OLAPY_ORDER = [
        "DBSCHEMA_TABLES", "DISCOVER_DATASOURCES", "DISCOVER_INSTANCES",
        "DISCOVER_KEYWORDS", "DBSCHEMA_CATALOGS", "DISCOVER_LITERALS",
        "DISCOVER_PROPERTIES", "DISCOVER_SCHEMA_ROWSETS",
        "DMSCHEMA_MINING_MODELS", "MDSCHEMA_ACTIONS", "MDSCHEMA_CUBES",
        "MDSCHEMA_DIMENSIONS", "MDSCHEMA_FUNCTIONS", "MDSCHEMA_HIERARCHIES",
        "MDSCHEMA_INPUT_DATASOURCES", "MDSCHEMA_KPIS", "MDSCHEMA_LEVELS",
        "MDSCHEMA_MEASUREGROUPS", "MDSCHEMA_MEASUREGROUP_DIMENSIONS",
        "MDSCHEMA_MEASURES", "MDSCHEMA_MEMBERS", "MDSCHEMA_PROPERTIES",
        "MDSCHEMA_SETS",
        "DISCOVER_CSDL_METADATA", "DISCOVER_CALC_DEPENDENCY", "DISCOVER_XML_METADATA",
    ]

    wanted = {
        str(v) for v in (restrictions or {}).get("SchemaName") or []
        if v not in (None, "")
    }

    rows_xml = ""
    for name in _OLAPY_ORDER:
        if wanted and name not in wanted:
            continue
        guid = _SCHEMA_GUIDS.get(name, "")
        restrictions = _RESTRICTIONS.get(name, [])
        mask = (1 << len(restrictions)) - 1 if restrictions else 0

        # Each restriction in its own <Restrictions> element.
        restriction_xml = ""
        for rname, rtype in restrictions:
            restriction_xml += (
                f"<Restrictions>"
                f"<Name>{_xe(rname)}</Name><Type>{_xe(rtype)}</Type>"
                f"</Restrictions>"
            )

        # SchemaGuid uses the bare UUID text or an empty value.
        guid_xml = guid if guid else ""
        rows_xml += (
            f"<row>"
            f"<SchemaName>{_xe(name)}</SchemaName>"
            f"<SchemaGuid>{guid_xml}</SchemaGuid>"
            f"{restriction_xml}"
            f"<RestrictionsMask>{mask}</RestrictionsMask>"
            f"</row>"
        )

    # The root sequence repeats rows. Each row can carry multiple restrictions.
    schema = (
        f'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:sql="{_SQL_NS}" xmlns="{_ROWSET_NS}" elementFormDefault="qualified" '
        f'targetNamespace="{_ROWSET_NS}">'
        f'<xs:element name="root"><xs:complexType>'
        f'<xs:sequence maxOccurs="unbounded" minOccurs="0">'
        f'<xs:element name="row" type="row"/>'
        f'</xs:sequence></xs:complexType></xs:element>'
        f'<xs:simpleType name="uuid"><xs:restriction base="xs:string">'
        f'<xs:pattern value="[0-9a-zA-Z]{{8}}-[0-9a-zA-Z]{{4}}-[0-9a-zA-Z]{{4}}-[0-9a-zA-Z]{{4}}-[0-9a-zA-Z]{{12}}"/>'
        f'</xs:restriction></xs:simpleType>'
        f'<xs:complexType name="xmlDocument"><xs:sequence><xs:any/></xs:sequence></xs:complexType>'
        f'<xs:complexType name="row"><xs:sequence>'
        f'<xs:element minOccurs="0" name="SchemaName" sql:field="SchemaName" type="xs:string"/>'
        f'<xs:element minOccurs="0" name="SchemaGuid" sql:field="SchemaGuid" type="uuid"/>'
        f'<xs:element maxOccurs="unbounded" minOccurs="0" name="Restrictions" sql:field="Restrictions">'
        f'<xs:complexType><xs:sequence>'
        f'<xs:element minOccurs="0" name="Name" sql:field="Name" type="xs:string"/>'
        f'<xs:element minOccurs="0" name="Type" sql:field="Type" type="xs:string"/>'
        f'</xs:sequence></xs:complexType></xs:element>'
        f'<xs:element minOccurs="0" name="Description" sql:field="Description" type="xs:string"/>'
        f'<xs:element minOccurs="0" name="RestrictionsMask" sql:field="RestrictionsMask" type="xs:unsignedLong"/>'
        f'</xs:sequence></xs:complexType>'
        f'</xs:schema>'
    )

    return (
        f'<return><root xmlns="{_ROWSET_NS}"'
        f' xmlns:xsd="http://www.w3.org/2001/XMLSchema"'
        f' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"{schema}{rows_xml}</root></return>"
    )


def _with_footer(description: str, footer: str) -> str:
    if not footer:
        return description or ""
    if not description:
        return footer
    return f"{description}\n{footer}"


def _get_rows(
    rtype, catalog, model_id, measures, dimensions, url, properties, restrictions,
    tenant_models, member_data, trust_meta, named_sets, kpis, named_queries,
    kpi_support=None,
):
    if rtype == "DISCOVER_DATASOURCES": return _rows_datasources(url)
    if rtype == "DISCOVER_PROPERTIES": return _rows_properties(restrictions, catalog)
    if rtype == "DISCOVER_LITERALS": return _rows_literals()
    if rtype in ("MDSCHEMA_CATALOGS", "DBSCHEMA_CATALOGS"):
        # Bug-9853 / deep-review B5: a CATALOG_NAME restriction may carry the
        # legacy bare or persona spelling a saved workbook echoes back; the
        # row builder is alias-aware (Bug-9825) but the generic restriction
        # compares against the emitted canonical name and dropped the row.
        # Apply the restriction here, once, and keep the rowset out of the
        # generic filter (it is self-restricting).
        _wanted = (restrictions or {}).get("CATALOG_NAME") or []
        _filter = str(_wanted[0]) if len(_wanted) == 1 and _wanted[0] else catalog
        return _rows_catalogs(_filter, tenant_models)
    if rtype == "MDSCHEMA_CUBES": return _rows_cubes(catalog, tenant_models, trust_meta)
    if rtype == "MDSCHEMA_DIMENSIONS": return _rows_dimensions(catalog, dimensions, member_data, trust_meta, measures=measures)
    if rtype == "MDSCHEMA_MEASURES": return _rows_measures(catalog, measures, trust_meta)
    if rtype == "DBSCHEMA_TABLES": return _rows_tables(catalog, measures, dimensions, trust_meta, named_queries)
    if rtype == "DBSCHEMA_COLUMNS": return _rows_columns(catalog, measures, dimensions, trust_meta, named_queries)
    if rtype == "MDSCHEMA_HIERARCHIES": return _rows_hierarchies(catalog, dimensions, measures, member_data, properties, trust_meta)
    if rtype == "MDSCHEMA_LEVELS": return _rows_levels(catalog, dimensions, member_data, trust_meta, properties, measures=measures)
    if rtype == "MDSCHEMA_MEASUREGROUPS": return _rows_measuregroups(catalog, measures)
    if rtype == "MDSCHEMA_MEASUREGROUP_DIMENSIONS": return _rows_measuregroup_dimensions(catalog, dimensions, measures)
    if rtype == "MDSCHEMA_MEMBERS": return _rows_members(catalog, measures, dimensions, restrictions, member_data, properties=properties)
    if rtype == "MDSCHEMA_PROPERTIES": return _rows_md_properties(catalog, dimensions, measures, restrictions, properties=properties)
    if rtype == "MDSCHEMA_SETS": return _rows_sets(catalog, named_sets, dimensions, measures)
    if rtype == "MDSCHEMA_KPIS":
        return _rows_kpis(
            catalog, kpis, measures, properties=properties,
            kpi_support=kpi_support,
        )
    # Bug-5430: Power BI / Tabular discovery rowsets. DISCOVER_CSDL_METADATA
    # is answered by the XMLA server from the tabular model (Bug-10554).
    if rtype == "DISCOVER_CALC_DEPENDENCY": return _rows_calc_dependency(catalog)
    return []

def _row(name: str, value: Any, access: str = "Read", ptype: str = "string") -> dict[str, str]:
    # MSOLAP maps columns by name — wrong case = invisible to Excel.
    return {
        "PropertyName": name,
        "PropertyDescription": name,
        "PropertyType": ptype,
        "PropertyAccessType": access,
        "IsRequired": "false",
        "Value": str(value),
    }

def _rows_properties(restrictions: dict[str, list[str]], catalog: str = "") -> list[dict[str, str]]:
    # The Catalog property must echo the active catalog name.
    # Without it, Excel concludes the catalog doesn't exist.
    rows = [
        _row("ServerName", SERVER_NAME),
        _row("ProviderVersion", PROVIDER_VERSION),
        # Bug-10943: DBPROP_DBMSVER, the server version MSOLAP reads from this
        # unrestricted list at connect. Excel carries a PivotTable's subselect
        # (a Timeline range, a multi-item filter) into Show Details only for a
        # server that, like SSAS 2016 and later, applies it to DRILLTHROUGH.
        _row("DBMSVersion", PROVIDER_VERSION),
        # MDPROPVAL_MSQ_DRILLTHROUGH (0x20): the drill owner consumes the
        # statement's subselects, including the native Timeline date range.
        _row("MdpropMdxSubqueries", "47", ptype="int"),
        _row("MdpropMdxDrillFunctions", "3", ptype="int"),
        _row("MdpropMdxNamedSets", "15", ptype="int"),
        # Bug-11412: the value the SSAS reference cube advertises. Excel's Group
        # sends CREATE SESSION CUBE and is disabled when the server reports 0.
        _row("MdpropMdxDdlExtensions", "31", ptype="int"),
        # Catalog MUST be ReadWrite with the current catalog echoed as Value.
        _row("Catalog", catalog, access="ReadWrite"),
        _row("Content", "SchemaData", access="ReadWrite"),
        _row("Format", "Tabular", access="ReadWrite"),
        _row("AxisFormat", "TupleFormat", access="ReadWrite"),
        _row("DataSourceInfo", "-", access="ReadWrite"),
    ]
    restricted_only = {
        "DbpropMsmdSubqueries": _row("DbpropMsmdSubqueries", "2", access="ReadWrite", ptype="int"),
        "DbpropMsmdOptimizeResponse": _row("DbpropMsmdOptimizeResponse", "0", access="ReadWrite", ptype="int"),
        "DbpropMsmdActivityID": _row("DbpropMsmdActivityID", "", access="ReadWrite"),
        "DbpropMsmdCurrentActivityID": _row("DbpropMsmdCurrentActivityID", "", access="ReadWrite"),
        "ApplicationContext": _row("ApplicationContext", "", access="ReadWrite"),
    }

    # Excel sends mixed-case tags in Restrictions (<PROPERTY_NAME> or <PropertyName>).
    name_filter = restrictions.get("PROPERTY_NAME") or restrictions.get("PropertyName")

    if name_filter:
        requested = set(name_filter)
        # 1. Keep templated rows that were requested
        filtered_rows = [row for row in rows if row["PropertyName"] in requested]

        # 2. Add known restricted-probe properties or stub rows for any remaining names
        existing_names = {r["PropertyName"] for r in filtered_rows}
        for missing in requested - existing_names:
            filtered_rows.append(restricted_only.get(missing) or _row(missing, ""))

        return filtered_rows

    return rows


def _rows_datasources(url):
    """
    Return the DISCOVER_DATASOURCES row with one ProviderType per protocol.
    """
    datasource_url = url or _datasource_url_fallback()
    return [{
        "DataSourceName": SERVER_NAME,
        "DataSourceDescription": "Tessallite Semantic Aggregation Layer",
        "URL": datasource_url,
        "DataSourceInfo": "-",
        "ProviderName": SERVER_NAME,
        # Multidimensional (MDX) and tabular (DAX) answers, as Analysis
        # Services lists them (Bug-10554); one element per type.
        "ProviderType": ["MDP", "TDP"],
        "AuthenticationMode": "Authenticated",
    }]

def _rows_literals() -> list[dict[str, str]]:
    """Return DISCOVER_LITERALS values and identifier limits."""
    def _lit(name, value="", invalid="", invalid_start="", max_len="-1", enum_val="0"):
        row = {"LiteralName": name, "LiteralMaxLength": max_len, "LiteralNameEnumValue": enum_val}
        if value: row["LiteralValue"] = value
        if invalid: row["LiteralInvalidChars"] = invalid
        if invalid_start: row["LiteralInvalidStartingChars"] = invalid_start
        return row
    return [
        # Bug-9825: 24 was copied from OlaPy and was never true here — a
        # ``<slug>_<persona-slug>`` catalog passes it easily, and the qualified
        # identity always does. Advertising a limit shorter than the names
        # actually emitted invites a strict client to truncate one.
        _lit("DBLITERAL_CATALOG_NAME", invalid=".", invalid_start="0123456789",
             max_len=str(CATALOG_NAME_MAX_LENGTH), enum_val="2"),
        _lit("DBLITERAL_CATALOG_SEPARATOR", value=".", max_len="0", enum_val="3"),
        _lit("DBLITERAL_COLUMN_ALIAS", invalid="'\"[]", invalid_start="0123456789", enum_val="5"),
        _lit("DBLITERAL_COLUMN_NAME", invalid=".", invalid_start="0123456789", enum_val="6"),
        _lit("DBLITERAL_CORRELATION_NAME", invalid="'\"[]", invalid_start="0123456789", enum_val="7"),
        _lit("DBLITERAL_CUBE_NAME", invalid=".", invalid_start="0123456789", enum_val="21"),
        _lit("DBLITERAL_DIMENSION_NAME", invalid=".", invalid_start="0123456789", enum_val="22"),
        _lit("DBLITERAL_LEVEL_NAME", invalid=".", invalid_start="0123456789", enum_val="24"),
        _lit("DBLITERAL_MEMBER_NAME", invalid=".", invalid_start="0123456789", enum_val="25"),
        _lit("DBLITERAL_PROCEDURE_NAME", invalid=".", invalid_start="0123456789", enum_val="14"),
        _lit("DBLITERAL_PROPERTY_NAME", invalid=".", invalid_start="0123456789", enum_val="26"),
        _lit("DBLITERAL_QUOTE_PREFIX", value="[", enum_val="15"),
        _lit("DBLITERAL_QUOTE_SUFFIX", value="]", enum_val="28"),
        _lit("DBLITERAL_TABLE_NAME", invalid=".", invalid_start="0123456789", enum_val="17"),
        _lit("DBLITERAL_TEXT_COMMAND", enum_val="18"),
        _lit("DBLITERAL_USER_NAME", max_len="0", enum_val="19"),
    ]

def _rows_catalogs(catalog, tenant_models):
    """MDSCHEMA_CATALOGS — Phase 8 persona-as-catalog emits the base
    business catalog ``<slug>`` plus one ``<slug>_<persona.slug>``
    sibling per persona attached to the model. Callers must attach a
    ``personas`` list to each model dict (empty list is fine) before
    calling this function.

    Every row must carry the full column set declared in the
    MDSCHEMA_CATALOGS rowset config (CATALOG_NAME, DESCRIPTION, ROLES,
    DATE_MODIFIED, COMPATIBILITY_LEVEL, TYPE) — missing keys trip
    strict clients that inspect the schema before rendering.
    """
    def _row(cname: str, description: str) -> dict:
        return {
            "CATALOG_NAME": cname,
            "DESCRIPTION": description,
            "ROLES": "",
            "DATE_MODIFIED": _meta_created(),
            "COMPATIBILITY_LEVEL": "1600",
            "TYPE": "1",
        }

    if tenant_models is not None:
        rows = []
        for m in tenant_models:
            base = m.get("slug") or m.get("display_name") or str(m.get("id", ""))
            display = m.get("display_name", "")
            for persona, group, label_suffix in catalog_views(
                    m.get("personas") or [], m.get("fact_group_views") or {}):
                persona_slug = persona["slug"] if persona else ""
                group_slug = group["slug"] if group else ""
                # Bug-9825: the published name is the combination that actually
                # is unique — tenant, project, model, persona. Built through the
                # shared helper so this row and the resolver cannot disagree
                # about what a catalog is called.
                cname = build_catalog_name(
                    m.get("tenant_slug") or "", m.get("project_slug") or "",
                    base, persona_slug, group_slug,
                )
                # A Catalog restriction may arrive as either spelling: the
                # qualified name, or the bare slug a workbook saved before this
                # change still carries.
                legacy = f"{base}_{persona_slug}" if persona_slug else base
                if catalog and catalog not in ((cname,) if group else (cname, legacy)):
                    continue
                rows.append(_row(cname, f"{display}{label_suffix}".strip()))
        if rows:
            return rows
        # A tenant listing is available and nothing matched: the name is
        # not a catalog of this tenant, so advertise nothing (deep-review B5
        # -- echoing it back invented a catalog that does not exist).
        return []
    if catalog:
        # No listing available (metadata outage): echo the connection's own
        # catalog so an established session keeps its identity.
        return [_row(catalog, "")]
    return []

def _rows_cubes(catalog, tenant_models=None, trust_meta=None):
    """MDSCHEMA_CUBES — one cube per catalog. Phase 8 persona-as-catalog
    exposes each model as the business base plus one cube per persona
    (``<slug>_<persona.slug>``). When the client requests the full cube
    list without a catalog restriction, every model × persona pair is
    emitted. Callers must attach a ``personas`` list to each model dict
    (empty list is fine).

    ``trust_meta`` (Bug-10154) is the requested catalog's trust record.
    LAST_DATA_UPDATE must be the SAME instant the Execute response stamps on
    ``CubeInfo/LastDataUpdate``. F-002-10 moved the Execute side to the model's
    real refresh time but left this rowset on the static config stamp, so the
    gateway told Excel two different things about one fact. Excel re-reads this
    rowset after every cube-function value and keys its cube-function cache on
    it; a value stamped newer than the cube on record is discarded (``#N/A``).
    Both sides now share one producer: ``last_refreshed_at`` through
    ``mdx_execute._normalize_cube_timestamp``, falling back to the config stamp.
    """
    def _data_update(trust: dict | None) -> str:
        from src.dax.cube_model import _normalize_cube_timestamp

        return (
            _normalize_cube_timestamp((trust or {}).get("last_refreshed_at"))
            or _meta_modified()
        )

    def _cube_row(
        cat_name: str, description: str = "", trust: dict | None = None,
    ) -> dict:
        return {
            "CATALOG_NAME": cat_name,
            "SCHEMA_NAME": "",
            "CUBE_NAME": cat_name,
            "CUBE_TYPE": "CUBE",
            "CUBE_GUID": "00000000-0000-0000-0000-000000000000",
            "CREATED_ON": _meta_created(),
            "LAST_SCHEMA_UPDATE": schema_update_stamp((trust or {}).get("last_deployed_at")),
            "SCHEMA_UPDATED_BY": "",
            "LAST_DATA_UPDATE": _data_update(trust),
            "DATA_UPDATED_BY": "",
            "DESCRIPTION": description,
            "IS_DRILLTHROUGH_ENABLED": "true",
            "IS_LINKABLE": "false",
            "IS_WRITE_ENABLED": "false",
            "IS_SQL_ENABLED": "false",
            "CUBE_CAPTION": cat_name,
            "BASE_CUBE_NAME": cat_name,
            "CUBE_SOURCE": "1",
        }

    if not catalog:
        if not tenant_models:
            return []
        rows: list[dict] = []
        for m in tenant_models:
            base = m.get("slug") or m.get("display_name") or str(m.get("id", ""))
            display = m.get("display_name", "")
            for persona, group, label in catalog_views(
                    m.get("personas") or [], m.get("fact_group_views") or {}):
                # Bug-9825: CUBE_NAME is the catalog name (see ``_cube_row``), so
                # this MUST build it the same way ``_rows_catalogs`` does, or a
                # cube is advertised that belongs to no catalog. Carrying the
                # persona in that shared name is also what gives the cube list a
                # visible viewpoint to pick.
                rows.append(_cube_row(
                    build_catalog_name(
                        m.get("tenant_slug") or "", m.get("project_slug") or "",
                        base, persona["slug"] if persona else "", group["slug"] if group else "",
                    ),
                    f"{display}{label}".strip(),
                    model_trust(m),
                ))
        return rows
    return [_cube_row(catalog, "", trust_meta)]

def _effective_hidden(obj: dict) -> bool:
    """Compute whether a dimension should be hidden from
    the end-user XMLA catalog.

    The gateway composes three signals into one decision:

    - ``is_hidden``: raw modeler toggle. Always wins when True.
    - ``is_invalid``: the Phase-1 structural validity flag. Invalid
      objects are hidden from the catalog so Excel can't pick them,
      but the query router still handles cached pivots via the
      source fallback + alert path.
    - ``redundant_partner``: the Phase-3 Rule C3 cascade. If a
      dimension is a join-partner of a fact-side column,
      it is redundant to include in the catalog — hide it so the
      modeler (and Excel) sees only the canonical fact-side entry.

    Callers that need to distinguish these cases (e.g. the Model
    Health tab) should read the raw fields directly; the gateway
    only needs the composed answer.
    """
    if obj.get("is_hidden"):
        return True
    if obj.get("is_invalid"):
        return True
    if obj.get("redundant_partner"):
        return True
    return False


def _rows_dimensions(catalog, dims, member_data, trust_meta=None, *, measures=None):
    """MDSCHEMA_DIMENSIONS — the field-list group nodes + Measures.

    Bug-6603 (field-list grouping): all STANDALONE attribute dimensions collapse
    into ONE ``[Dimensions]`` group node (mirroring the excel-plugin's single
    "Dimensions" section); each user/calendar hierarchy keeps its OWN node (its own
    group, which preserves its per-dimension time typing); KPIs are their own group
    natively via MDSCHEMA_KPIS. Grouping sets the DIMENSION_UNIQUE_NAME column and the
    rest of the unique-name tree nests under it (Bug-9771) —
    the individual attribute hierarchies still appear under the group (emitted by
    ``_rows_hierarchies``, which since Bug-9771 prefixes them with the group node —
    ``[Dimensions].[Attr]``, NOT the old ``[Attr].[Attr]``), so a standalone
    dimension is NOT flattened.

    Phase 1: friendly ``display_name`` -> DIMENSION_CAPTION, business description ->
    DESCRIPTION, cascaded hidden dims dropped, visible dims marked visible.
    Phase 5: descriptions carry the trust footer.
    """
    rows = []
    footer = build_trust_footer(trust_meta)
    visible_dims = [d for d in dims if not _effective_hidden(d)]
    # Bug-9788: when grouping is OFF every dimension gets its own node, so the
    # group-node branches below must see EMPTY partitions. Without this the
    # rowset still advertises [Dimensions]/[Hierarchies] while
    # dimension_unique_name_for has already stopped using them -- every
    # hierarchy would then reference a DIMENSION_UNIQUE_NAME absent from this
    # rowset, which is a worse cube than either mode. The flag must move both
    # sides together or not at all.
    _grouped = field_list_grouping_enabled()
    declared_dims = [d for d in visible_dims if d.get("xmla_dimension_unique_name")]
    visible_dims = [d for d in visible_dims if not d.get("xmla_dimension_unique_name")]
    standalone_dims = [
        d for d in visible_dims if _grouped and is_standalone_attribute(d)
    ]
    hierarchy_dims = [
        d for d in visible_dims if not (_grouped and is_standalone_attribute(d))
    ]
    ordinal = 0

    # One group node for every standalone attribute dimension.
    if standalone_dims:
        rows.append({
            "CATALOG_NAME": catalog,
            "SCHEMA_NAME": "",
            "CUBE_NAME": catalog,
            "DIMENSION_NAME": STANDALONE_GROUP_NAME,
            "DIMENSION_UNIQUE_NAME": STANDALONE_GROUP_UNIQUE_NAME,
            "DIMENSION_GUID": "00000000-0000-0000-0000-000000000000",
            "DIMENSION_CAPTION": STANDALONE_GROUP_NAME,
            "DIMENSION_ORDINAL": str(ordinal),
            # Attributes are not a single time dimension -> 3 (other). Time typing
            # lives on the calendar hierarchy nodes, which keep their own dimension.
            "DIMENSION_TYPE": "3",
            # Bug-11479: a folder node has no key attribute of its own; it
            # reports the largest of its hierarchies, never their number.
            "DIMENSION_CARDINALITY": _group_cardinality(standalone_dims, member_data),
            "DEFAULT_HIERARCHY": hierarchy_unique_name_for(standalone_dims[0]),
            "DESCRIPTION": _with_footer("", footer),
            "IS_VIRTUAL": "false",
            "IS_READWRITE": "false",
            "DIMENSION_UNIQUE_SETTINGS": "1",
            "DIMENSION_MASTER_NAME": STANDALONE_GROUP_NAME,
            "DIMENSION_IS_VISIBLE": "true",
        })
        ordinal += 1

    # Bug-9878: every time-typed field (flat date attributes and calendar
    # hierarchies) collapses into ONE time-typed [Time] node -- the SSAS date
    # dimension shape, which keeps Excel's Timeline filter and removes the
    # stray top-level date nodes. Bug-9788: same both-sides rule as above.
    time_dims = [
        d for d in hierarchy_dims if _grouped and is_time_group_member(d)
    ]
    if time_dims:
        rows.append({
            "CATALOG_NAME": catalog,
            "SCHEMA_NAME": "",
            "CUBE_NAME": catalog,
            "DIMENSION_NAME": TIME_GROUP_NAME,
            "DIMENSION_UNIQUE_NAME": TIME_GROUP_UNIQUE_NAME,
            "DIMENSION_GUID": "00000000-0000-0000-0000-000000000000",
            "DIMENSION_CAPTION": TIME_GROUP_NAME,
            "DIMENSION_ORDINAL": str(ordinal),
            "DIMENSION_TYPE": "1",
            "DIMENSION_CARDINALITY": _group_cardinality(time_dims, member_data),
            "DEFAULT_HIERARCHY": hierarchy_unique_name_for(
                default_time_group_member(time_dims)
            ),
            "DESCRIPTION": _with_footer("", footer),
            "IS_VIRTUAL": "false",
            "IS_READWRITE": "false",
            "DIMENSION_UNIQUE_SETTINGS": "1",
            "DIMENSION_MASTER_NAME": TIME_GROUP_NAME,
            "DIMENSION_IS_VISIBLE": "true",
        })
        ordinal += 1

    # Bug-6891: the remaining multi-level user hierarchies collapse into ONE
    # [Hierarchies] group node. Bug-9788: same both-sides rule as above.
    grouped_hiers = [
        d for d in hierarchy_dims if _grouped and is_grouped_hierarchy(d)
    ]
    own_node_dims = [
        d for d in hierarchy_dims
        if not (_grouped and (is_grouped_hierarchy(d) or is_time_group_member(d)))
    ]

    if grouped_hiers:
        rows.append({
            "CATALOG_NAME": catalog,
            "SCHEMA_NAME": "",
            "CUBE_NAME": catalog,
            "DIMENSION_NAME": HIERARCHY_GROUP_NAME,
            "DIMENSION_UNIQUE_NAME": HIERARCHY_GROUP_UNIQUE_NAME,
            "DIMENSION_GUID": "00000000-0000-0000-0000-000000000000",
            "DIMENSION_CAPTION": HIERARCHY_GROUP_NAME,
            "DIMENSION_ORDINAL": str(ordinal),
            # Mixed content (time and non-time hierarchies) -> 3 (other); level
            # time typing lives in MDSCHEMA_LEVELS.
            "DIMENSION_TYPE": "3",
            "DIMENSION_CARDINALITY": _group_cardinality(grouped_hiers, member_data),
            "DEFAULT_HIERARCHY": hierarchy_unique_name_for(grouped_hiers[0]),
            "DESCRIPTION": _with_footer("", footer),
            "IS_VIRTUAL": "false",
            "IS_READWRITE": "false",
            "DIMENSION_UNIQUE_SETTINGS": "1",
            "DIMENSION_MASTER_NAME": HIERARCHY_GROUP_NAME,
            "DIMENSION_IS_VISIBLE": "true",
        })
        ordinal += 1

    # Remaining dims (only when grouping is off) keep their own dimension node.
    for d in own_node_dims + declared_dims:
        dname = d.get("name", "")
        caption = d.get("display_name") or dname
        description = _with_footer(
            d.get("effective_description") or d.get("description") or "",
            footer,
        )
        card = str(_hierarchy_cardinality(d, member_data))
        dim_type = "1" if d.get("is_time_dim", False) else "3"
        if d.get("xmla_dimension_unique_name"):
            dname = first_bracket_body(d["xmla_dimension_unique_name"]) or dname
            caption = dname
            existing = next(
                (row for row in rows
                 if row["DIMENSION_UNIQUE_NAME"] == dimension_unique_name_for(d)),
                None,
            )
            if existing is not None:
                continue
        rows.append({
            "CATALOG_NAME": catalog,
            "SCHEMA_NAME": "",
            "CUBE_NAME": catalog,
            "DIMENSION_NAME": dname,
            "DIMENSION_UNIQUE_NAME": dimension_unique_name_for(d),
            "DIMENSION_GUID": "00000000-0000-0000-0000-000000000000",
            "DIMENSION_CAPTION": caption,
            "DIMENSION_ORDINAL": str(ordinal),
            "DIMENSION_TYPE": dim_type,
            "DIMENSION_CARDINALITY": card,
            "DEFAULT_HIERARCHY": hierarchy_unique_name_for(d),
            "DESCRIPTION": description,
            "IS_VIRTUAL": "false",
            "IS_READWRITE": "false",
            "DIMENSION_UNIQUE_SETTINGS": "1",
            "DIMENSION_MASTER_NAME": dname,
            "DIMENSION_IS_VISIBLE": "true",
        })
        ordinal += 1

    # Advertise [Measures] as a dimension alongside the model dimensions.
    rows.append({
        "CATALOG_NAME": catalog,
        "SCHEMA_NAME": "",
        "CUBE_NAME": catalog,
        "DIMENSION_NAME": "Measures",
        "DIMENSION_UNIQUE_NAME": "[Measures]",
        "DIMENSION_GUID": "00000000-0000-0000-0000-000000000000",
        "DIMENSION_CAPTION": "Measures",
        "DIMENSION_ORDINAL": str(ordinal),
        "DIMENSION_TYPE": "2",
        "DIMENSION_CARDINALITY": _measure_cardinality(measures),
        "DEFAULT_HIERARCHY": "[Measures]",
        "DESCRIPTION": "",
        "IS_VIRTUAL": "false",
        "IS_READWRITE": "false",
        "DIMENSION_UNIQUE_SETTINGS": "1",
        "DIMENSION_MASTER_NAME": "Measures",
        "DIMENSION_IS_VISIBLE": "true",
    })
    return rows

_AGG_TO_XMLA = {
    "sum": "1",
    "count": "2",
    "min": "3",
    "max": "4",
    "avg": "5",
    "average": "5",
    "var": "6",
    "std": "7",
    "count_distinct": "127",
    "distinctcount": "127",
    # A calculated member of [Measures] (MDMEASURE_AGGR_CALCULATED).
    "calculated": "127",
}

def _catalogue_measures(measures):
    # The router sets is_hidden for the caller, including Technical catalogues.
    return (measure for measure in measures or () if not measure.get("is_hidden"))


def _rows_measures(catalog, measures, trust_meta=None):
    """MDSCHEMA_MEASURES — one row per non-hidden measure.

    Phase 1 of the semantic-layer plan: emits friendly captions, business
    descriptions and display folders so Excel pivot field lists render
    measures inside expandable groups with helpful tooltips.
    Phase 5: each description is suffixed with the trust footer.
    """
    rows = []
    footer = build_trust_footer(trust_meta)
    for m in _catalogue_measures(measures):
        mname = m.get("name", "")
        caption = m.get("display_name") or mname
        description = _with_footer(
            m.get("effective_description") or m.get("description") or "",
            footer,
        )
        folder = m.get("display_folder") or ""
        agg_code = _AGG_TO_XMLA.get((m.get("default_agg") or "sum").lower(), "1")
        # Bug-6889: the measure group carries the cube (model) name, matching
        # SSAS convention. A literal "default" surfaced as a meaningless
        # folder over every measure in Excel's field list.
        group_name = catalog
        presentation = m.get("kpi_presentation")
        rows.append({
            "CATALOG_NAME": catalog,
            "SCHEMA_NAME": "",
            "CUBE_NAME": catalog,
            "MEASURE_NAME": mname,
            "MEASURE_UNIQUE_NAME": measure_member_reference(measure_address(m)),
            "MEASURE_CAPTION": caption,
            "MEASURE_GUID": "00000000-0000-0000-0000-000000000000",
            "MEASURE_AGGREGATOR": agg_code,
            # Bug-9847: from the measure's own declared wire type, not a
            # hardcoded double. The Info measures return string cells.
            **measure_rowset_type(m),
            "MEASURE_UNITS": "",
            "DESCRIPTION": description,
            # Bug-10936: the formula of a session calculated measure.
            "EXPRESSION": m.get("calculated_expression") or "",
            # Bug-6888: KPI goal support measures exist for member resolution
            # only — invisible so they stay out of the visible field list.
            "MEASURE_IS_VISIBLE": (
                "false" if m.get("xmla_support_measure") else "true"
            ),
            "LEVELS_LIST": "",
            "MEASURE_NAME_SQL_COLUMN_NAME": mname,
            "MEASURE_UNQUALIFIED_CAPTION": caption,
            "MEASUREGROUP_NAME": group_name,
            "MEASURE_DISPLAY_FOLDER": folder,
            # Bug-5432: report the measure's SSAS/.NET FORMAT_STRING (translated
            # from the Tessallite format token) so Excel/Power BI format cells.
            # Bug-7189: a money measure uses the model's currency.
            "DEFAULT_FORMAT_STRING": presentation.spreadsheet_format() if presentation else (
                format_token_to_mdx(m.get("format"), m.get("display_currency")) or ""
            ),
        })
    return rows

def _rows_tables(catalog, measures, dimensions, trust_meta=None, named_queries=None):
    """
    DBSCHEMA_TABLES — Excel sends this after selecting a database to list
    available tables. In SSAS, each cube appears as a table. We return the
    cube plus individual dimension tables and the Measures table.

    Phase 1 of the semantic-layer plan: hidden dimensions are skipped, and
    each row carries a DESCRIPTION populated from the dimension's business
    description.
    Phase 5: descriptions are suffixed with the trust footer.

    Bug-9178: each deployed Named Query is advertised as a first-class
    ``@name`` table (the same relation shape the JDBC catalogue registers),
    so Excel / Power BI table enumeration can see and reference it. The
    ``named_queries`` list is already persona-gated by the caller
    (``_handle_discover`` suppresses Named Queries on any surface where the
    persona narrows dimensions — Bug-9178 persona remediation), so this row
    builder advertises exactly what the caller passes; persona allow-lists /
    RLS / CLS on the Named Query's DATA are enforced by the query-router at
    query time, unchanged.
    """
    name = catalog
    now = _meta_modified()
    footer = build_trust_footer(trust_meta)
    rows = [{
        "TABLE_CATALOG": name, "TABLE_NAME": name,
        "TABLE_TYPE": "TABLE",
        "DATE_CREATED": now, "DATE_MODIFIED": now,
        "DESCRIPTION": _with_footer("", footer),
    }]
    for d in dimensions:
        if _effective_hidden(d):
            continue
        dname = d.get("name", "")
        rows.append({
            "TABLE_CATALOG": name, "TABLE_NAME": dname,
            "TABLE_TYPE": "TABLE",
            "DATE_CREATED": now, "DATE_MODIFIED": now,
            "DESCRIPTION": _with_footer(
                d.get("effective_description") or d.get("description") or "",
                footer,
            ),
        })
    for nq in named_queries or []:
        if not isinstance(nq, dict):
            continue
        nq_name = str(nq.get("name") or "").strip()
        if not nq_name:
            continue
        rows.append({
            "TABLE_CATALOG": name, "TABLE_NAME": f"@{nq_name}",
            "TABLE_TYPE": "TABLE",
            "DATE_CREATED": now, "DATE_MODIFIED": now,
            "DESCRIPTION": _with_footer(
                nq.get("description")
                or f"Named Query @{nq_name} (deployed definition)",
                footer,
            ),
        })
    return rows


# Bug-9847: OLE DB type codes for a MEASURE cell. Every measure used to
# advertise 5 (DBTYPE_R8) unconditionally, including the synthetic Info
# measures whose Execute cells are ``<Value xsi:type="xsd:string">``. A client
# that allocates its cache column from the advertised type -- Excel does -- was
# told to expect a number and handed text.
#
# The key is ``xmla_data_type``, the WIRE type of the measure's cells, NOT the
# measure's ``data_type`` (that is the SOURCE COLUMN's type: a count over a
# text column is a text column and a numeric cell, so reading it here would
# advertise the wrong type for a real measure). MIN/MAX of text retain text;
# numeric aggregations retain their own result-type rules below.

# Bug-12135 / constitution 8.5: Analysis Services gives a measure the type of
# its source column. An aggregation that keeps whole numbers over a whole-number
# column is BigInt (exact 64-bit); COUNT is always a whole number. A
# type-preserving money aggregation is Currency. Ordinary decimals are Double.




# Bug-9178: map the gateway catalogue data_type strings emitted by
# ``build_named_query_relation_columns`` to OLE DB DATA_TYPE codes for the
# DBSCHEMA_COLUMNS rowset. Codes match the sibling rows: measures -> 5
# (DBTYPE_R8), dimensions -> 130 (DBTYPE_WSTR).
_NQ_CATALOGUE_TO_OLE_DB_TYPE: dict[str, str] = {
    "float8": "5",     # DBTYPE_R8
    "int2": "2",       # DBTYPE_I2
    "int4": "3",       # DBTYPE_I4
    "int8": "20",      # DBTYPE_I8
    "numeric": "5",    # JDBC exact decimal; XMLA measures are Double.
    "bool": "11",      # DBTYPE_BOOL
    "date": "7",       # DBTYPE_DATE
    "timestamp": "135",  # DBTYPE_DBTIMESTAMP
}


def _rows_columns(catalog, measures, dimensions, trust_meta=None, named_queries=None):
    """DBSCHEMA_COLUMNS — columns within tables.

    Phase 1 of the semantic-layer plan: hidden measures and dimensions are
    skipped, and each column carries a DESCRIPTION populated from the
    semantic object's business description.
    Phase 5: descriptions are suffixed with the trust footer.

    Bug-9178: Named Query ``@name`` tables advertise the router's
    ``output_columns`` (via ``build_named_query_relation_columns``, the same
    builder the JDBC catalogue uses) so the two channels agree on column
    names, ordinals and nullability.
    """
    name = catalog
    rows = []
    ordinal = 1
    footer = build_trust_footer(trust_meta)
    for m in _catalogue_measures(measures):
        mname = m.get("name", "")
        # Bug-9847: the same declared wire type MDSCHEMA_MEASURES advertises --
        # the two rowsets describe one measure and must not disagree.
        rows.append({
            "TABLE_CATALOG": name, "TABLE_NAME": name,
            "COLUMN_NAME": mname, "ORDINAL_POSITION": str(ordinal),
            "IS_NULLABLE": "true", **measure_rowset_type(m),
            "DESCRIPTION": _with_footer(
                m.get("effective_description") or m.get("description") or "",
                footer,
            ),
        })
        ordinal += 1
    for d in dimensions:
        if _effective_hidden(d):
            continue
        dname = d.get("name", "")
        rows.append({
            "TABLE_CATALOG": name, "TABLE_NAME": dname,
            "COLUMN_NAME": dname, "ORDINAL_POSITION": "1",
            "IS_NULLABLE": "true", "DATA_TYPE": dimension_data_type(d.get("data_type")),
            "DESCRIPTION": d.get("effective_description") or d.get("description") or "",
        })
    for nq in named_queries or []:
        if not isinstance(nq, dict):
            continue
        nq_name = str(nq.get("name") or "").strip()
        if not nq_name:
            continue
        rel = f"@{nq_name}"
        for col in build_named_query_relation_columns(nq):
            col_name = str(col.get("name") or "").strip()
            if not col_name:
                continue
            data_type = _NQ_CATALOGUE_TO_OLE_DB_TYPE.get(
                str(col.get("data_type") or "text"), "130",
            )
            row: dict[str, str] = {
                "TABLE_CATALOG": name, "TABLE_NAME": rel,
                "COLUMN_NAME": col_name,
                "ORDINAL_POSITION": str(col.get("ordinal_position", 1)),
                "IS_NULLABLE": "true" if col.get("is_nullable") else "false",
                "DATA_TYPE": data_type,
                "DESCRIPTION": _with_footer(
                    str(col.get("description") or ""), footer,
                ),
            }
            if data_type == "5":
                # Mirror the measure rows' numeric precision/scale.
                row["NUMERIC_PRECISION"] = "19"
                row["NUMERIC_SCALE"] = "4"
            rows.append(row)
    return rows


def _member_data_levels(dimension: dict, dim_data: dict | None) -> list:
    """Levels named by fetched member data, for real hierarchies only.

    A flat attribute's hierarchy has one level named after the attribute, as
    MDSCHEMA_LEVELS and the Execute path say; MDSCHEMA_MEMBERS must agree, or
    Excel cannot place a member it looks up and drops a second Group
    (Bug-10927). The member source names that level after the attribute too
    (Bug-11502); this path does not depend on it."""
    if dimension.get("source") != "hierarchy":
        return []
    return (dim_data or {}).get("levels") or []


def _dimension_level_names(dimension: dict, dim_data: dict | None = None) -> list[str]:
    levels = dimension.get("levels") or _member_data_levels(dimension, dim_data)
    if levels:
        if isinstance(levels[0], dict):
            ordered = sorted(levels, key=lambda item: int(item.get("ordinal", 0)))
            names = [str(item.get("name", "")).strip() for item in ordered if str(item.get("name", "")).strip()]
            if names:
                return names
        else:
            names = [str(item).strip() for item in levels if str(item).strip()]
            if names:
                return names
    return [dimension.get("name", "")]


# Bug-11479: the size of a hierarchy when no member list is cached. MS-SSAS
# cardinality columns are estimates; a known count replaces this one.
_UNKNOWN_CARDINALITY_ESTIMATE = 6


def _hierarchy_cardinality(d: dict, member_data: dict) -> int:
    """Root-level member count of *d* when a browse is cached, else the estimate."""
    roots = _dimension_members_by_level(_dimension_member_data(d, member_data)).get(0)
    return len(roots) if roots else _UNKNOWN_CARDINALITY_ESTIMATE


def _group_cardinality(dims: list[dict], member_data: dict) -> str:
    return str(max(_hierarchy_cardinality(d, member_data) for d in dims))


def _measure_cardinality(measures) -> str:
    """Bug-11479: [Measures] holds one member per measure MDSCHEMA_MEASURES lists."""
    return str(sum(1 for _ in _catalogue_measures(measures)))


def _dimension_member_data(dimension: dict, member_data: dict) -> dict:
    return member_data.get(
        hierarchy_unique_name_for(dimension), member_data.get(dimension.get("name", ""), {})
    )


def _dimension_members_by_level(dim_data: dict | None) -> dict[int, list[dict]]:
    if not dim_data:
        return {}
    by_level_raw = dim_data.get("members_by_level")
    if isinstance(by_level_raw, dict):
        out: dict[int, list[dict]] = {}
        for key, members in by_level_raw.items():
            try:
                idx = int(key)
            except Exception:
                continue
            out[idx] = list(members or [])
        return out
    flat = list(dim_data.get("members") or [])
    if flat:
        return {0: flat}
    return {}


def _resolve_member_key_path(
    mem: dict,
    mname: str,
    parent_name: str,
    level_idx: int,
    members_by_level: dict[int, list[dict]],
    member_filter: str | None,
    parent_index: dict[int, dict[str, str]] | None = None,
    member_index: dict[int, dict[str, list[dict]]] | None = None,
) -> list[Any]:
    """Ancestor-first key path for a DISCOVER member (Bug-3617 Phase 2).

    Resolution priority:
      1. The explicit ``key_path`` the preview supplied (parent-less whole-level
         enumeration of a single-table hierarchy — Phase 0.5b).
      2. An inbound canonical ``member_filter`` carrying the full self or parent
         path. Excel echoes the parent's typed path when expanding children.
      3. The chain walked up ``members_by_level`` via parent links, restoring
         typed values at loaded levels while retaining legacy name-only paths.
      4. Single-key fallback (root level, flat dimension, or a caption-only client).
    """
    explicit = mem.get("value_path") if mem.get("value_path") is not None else mem.get("key_path")
    if explicit:
        values = list(explicit)
        types = mem.get("value_path_types") or []
        # Sibling discovery combines the echoed typed ancestor prefix with the
        # preview leaf. Its scalar type still applies when no path types exist.
        if len(types) < len(values) and mem.get("value_type"):
            types = [*types, *([None] * (len(values) - len(types) - 1)), mem["value_type"]]
        return [decode_member_source_value(value, types[index] if index < len(types) else None)
                for index, value in enumerate(values)]
    mem_key = None
    member_ref = mem.get("member_ref")
    if isinstance(member_ref, str):
        _ref_hier, _ref_level, _ref_grammar, _ref_path = parse_member_uname(member_ref)
        if _ref_grammar == "key" and _ref_path:
            mem_key = _ref_path[-1]
    if mem_key is None and (mem.get("value_present") or ("value" in mem and "key_value" not in mem)):
        mem_key = decode_member_source_value(mem.get("value"), mem.get("value_type"))
    elif mem_key is None:
        mem_key = mem.get("key_value", mem.get("key", mname))
    if ("key" in mem or mem.get("value_present")
            or ("value" in mem and "key_value" not in mem)) and (level_idx == 0 or not parent_name):
        return [mem_key]
    if member_filter:
        _h, _l, grammar, path = parse_member_uname(member_filter)
        # A bounded preview may omit the ancestor rows. Only then can the
        # request supply them; loaded ancestry must not be replaced by it.
        if grammar == "key" and not members_by_level.get(level_idx - 1):
            if len(path) == level_idx + 1 and member_key_paths_equal([mem_key], [path[-1]]):
                return path
            if len(path) == level_idx:
                return path + [mem_key]
    walked = ancestor_key_path_from_parent_chain(
        mname, level_idx, parent_name, members_by_level,
        parent_index=parent_index,
    )
    # The chain walker follows legacy display names. Restore the actual scalar
    # at every loaded level instead of publishing those strings as source keys.
    start_level = level_idx + 1 - len(walked)
    member_index = {} if member_index is None else member_index
    for index, name in enumerate(walked[:-1]):
        level = start_level + index
        if level not in member_index:
            lookup: dict[str, list[dict]] = {}
            for item in members_by_level.get(level, []):
                lookup.setdefault(str(item.get("name", "")), []).append(item)
            member_index[level] = lookup
        candidates = member_index[level].get(str(name), [])
        if len(candidates) > 1:
            raise ValueError(
                "Ambiguous hierarchy ancestry: preview must provide a typed value_path "
                "or the request must identify the full parent coordinate"
            )
        ancestor = candidates[0] if candidates else None
        if ancestor is not None and (
            ancestor.get("value_present") or ("value" in ancestor and "key_value" not in ancestor)
        ):
            walked[index] = _resolve_member_key_path(ancestor, name, "", 0, {}, None)[-1]
    if mem.get("value_present") or ("value" in mem and "key_value" not in mem):
        walked[-1] = mem_key
    if len(walked) >= level_idx + 1:
        return walked
    if member_filter:
        _h, _l, fgrammar, fpath = parse_member_uname(member_filter)
        if fgrammar == "key" and fpath:
            # filter is this member (self) -> its full path; else it is the parent
            # being expanded -> prefix the parent path onto this member's key(s).
            if member_key_paths_equal([mem_key], [fpath[-1]]):
                return fpath
            return fpath + (walked or [mem_key])
    return walked or [mem_key]


class FlatMemberLookup:
    """Positions of a flat field's members by every name that can denote them.

    Excel validates a list of members with one request each. Built once and
    cached beside the member list, it spares each request a scan of the whole
    field (Bug-19527). It only narrows: the members it returns go through the
    same resolution as the complete list, so names stay ambiguous or unknown
    exactly as before.
    """

    def __init__(self, members: list[dict]) -> None:
        self._names: LegacyMemberIndex[int] = LegacyMemberIndex()
        self._identities: dict[tuple[type, Any], list[int]] = {}
        for position, member in enumerate(members):
            name = str(member.get("name", ""))
            key = _resolve_member_key_path(
                member, name, str(member.get("parent") or ""), 0, {}, None,
            )[-1]
            self._names.add(position, key, effective_member_caption(member.get("caption"), name))
            self._identities.setdefault(member_key_identity(key), []).append(position)

    def candidates(self, key: Any) -> list[int]:
        positions = set(self._identities.get(member_key_identity(key), ()))
        if isinstance(key, str):
            positions.update(self._names.candidates(key))
        return sorted(positions)


def _members_for_one_name(
    dim_data: dict, members_by_level: dict[int, list[dict]], member_filter: str | None, tree_op: int,
) -> dict[int, list[dict]]:
    """Only the members a request for one member of a flat field can mean."""
    lookup = dim_data.get("member_lookup")
    if lookup is None or tree_op not in (0, 8):
        return members_by_level
    _, _, grammar, path = parse_member_uname(member_filter)
    if grammar not in ("key", "caption") or len(path) != 1:
        return members_by_level
    members = members_by_level.get(0, [])
    return {0: [members[position] for position in lookup.candidates(path[0])]}


def resolve_discover_member_caption(
    caption: str, members: list[dict], *, flat: bool,
) -> tuple[list[Any], dict]:
    """Resolve a flat or root caption against the complete governed sibling rows."""
    index = LegacyMemberIndex()
    domain = {}
    for member in members:
        name = str(member.get("name", ""))
        path = _resolve_member_key_path(member, name, "", 0, {}, None)
        key = path[-1]
        identity = member_key_identity(key)
        index.add(identity, key, effective_member_caption(member.get("caption"), name), flat=flat)
        domain[identity] = (path, member)
    return domain[index.resolve_caption(caption, prefer_text_key=flat)]


def _resolve_discover_filter_path(
    member_filter: str | None,
    *,
    level_names: list[str],
    members_by_level: dict[int, list[dict]],
    parent_index: dict[int, dict[str, str]],
    member_index: dict[int, dict[str, list[dict]]],
) -> list[Any]:
    """Resolve captions and legacy key segments before applying tree operations."""
    _, level, grammar, path = parse_member_uname(member_filter)
    if grammar == "caption":
        try:
            resolved, _ = resolve_discover_member_caption(
                path[0], members_by_level.get(0, []), flat=len(level_names) == 1,
            )
            return resolved
        except UnresolvedMemberKeyPath:
            return []
    if grammar != "key":
        return list(path)
    mask = member_uname_typed_key_mask(member_filter)
    target = len(path) - 1
    if level is not None:
        target = next(
            (index for index, name in enumerate(level_names) if name.casefold() == level.casefold()),
            -1,
        )
    first = target + 1 - len(path)
    if first < 0:
        return []
    for offset, typed in enumerate(mask):
        if typed:
            continue
        position = first + offset
        prefix = path[:offset]
        candidates = {}
        for level_index, members in members_by_level.items():
            if level_index < position:
                continue
            for member in members:
                candidate = _resolve_member_key_path(
                    member, str(member.get("name", "")), str(member.get("parent") or ""),
                    level_index, members_by_level, None, parent_index, member_index,
                )
                if len(candidate) > position and member_key_paths_equal(candidate[first:position], prefix):
                    key = candidate[position]
                    candidates[member_key_identity(key)] = key
        legacy = LegacyMemberIndex()
        for identity, key in candidates.items():
            legacy.add(identity, key, None)
        try:
            path[offset] = candidates[legacy.resolve_key(path[offset])]
        except UnresolvedMemberKeyPath:
            return []
    return list(path)


def _member_name_from_unique(member_unique_name: str | None) -> str | None:
    """Deepest member key of a MEMBER_UNIQUE_NAME, via the single grammar parser.

    Bug-3617 (Phase 1): routed through ``parse_member_uname`` so a canonical
    name (``[Dim].[Hier].[Level].&[2025]&[4]``) yields the member key ``4`` — the
    old flat regex returned the LEVEL name (``Level``) for that shape. Caption
    form is unchanged (``[Dim].[Hier].[4]`` -> ``4``). Returns None for the
    (All)/Measures/invalid forms (each handled on its own path).
    """
    _hier, _level, grammar, key_path = parse_member_uname(member_unique_name)
    if grammar in ("invalid", "all", "measure") or not key_path:
        return None
    return key_path[-1]


def _rows_hierarchies(catalog, dimensions, measures=None, member_data=None, properties=None, trust_meta=None):
    """MDSCHEMA_HIERARCHIES — one hierarchy per dimension + Measures.
    The Measures hierarchy has no DEFAULT_MEMBER (Bug-10965). Phase 5 appends the trust
    footer to every DESCRIPTION."""
    if member_data is None:
        member_data = {}
    if properties is None:
        properties = {}
    name = catalog
    rows = []
    footer = build_trust_footer(trust_meta)
    # Bug-9789: live Excel A/B proved that omitting ALL_MEMBER does not repair
    # Save and prevents Excel from binding the source-computed grand tuple.
    # Keep it aligned with DEFAULT_MEMBER, member discovery, and Execute.
    from src.dax.cube_model import advertise_all_member

    include_all_member = advertise_all_member(properties=properties)
    visible_dimensions = [d for d in dimensions if not _effective_hidden(d)]
    for i, d in enumerate(visible_dimensions):
        dname = d.get("name", "")
        caption = d.get("display_name") or dname
        description = _with_footer(
            d.get("effective_description") or d.get("description") or "",
            footer,
        )
        folder = d.get("display_folder") or ""
        dim_data = _dimension_member_data(d, member_data)
        hier = hierarchy_unique_name_for(d)
        dim_uname = dimension_unique_name_for(d)
        members_by_level = _dimension_members_by_level(dim_data)
        card = str(_hierarchy_cardinality(d, member_data))
        # All member — points to the (All) level member.
        # LEVEL_UNIQUE_NAME uses [(All)], MEMBER_UNIQUE_NAME uses [All] (SSAS convention).
        all_member = synthetic_all_member_uname(hier)
        dim_type = "1" if d.get("is_time_dim", False) else "3"
        row = {
            "CATALOG_NAME": name, "CUBE_NAME": name,
            # Bug-6603: group column — standalone attrs share [Dimensions].
            # Bug-9771: HIERARCHY_UNIQUE_NAME below is PREFIXED by this value
            # ([Dimensions].[dname] when grouped), not the old [dname].[dname];
            # Execute/member discovery consume the same prefixed names.
            "DIMENSION_UNIQUE_NAME": dim_uname,
            "HIERARCHY_NAME": first_bracket_body(hier[len(dim_uname) + 1:]) or dname,
            "HIERARCHY_UNIQUE_NAME": hier,
            "HIERARCHY_CAPTION": caption,
            "DIMENSION_TYPE": dim_type,
            "HIERARCHY_CARDINALITY": card,
            "DEFAULT_MEMBER": all_member,
            "DESCRIPTION": description,
            "STRUCTURE": "0",
            "IS_VIRTUAL": "false",
            "IS_READWRITE": "false",
            "DIMENSION_UNIQUE_SETTINGS": "1",
            "DIMENSION_IS_VISIBLE": "true",
            # Bug-9773: a DISTINCT ordinal per hierarchy. This was hardcoded to
            # "1" for every hierarchy in the cube (86 of them on the demo model)
            # while the enclosing loop already produced an unused index. SSAS
            # numbers hierarchies across the cube and clients may index, sort or
            # de-duplicate on this, so 86 aliases of the same position is a
            # conformance defect regardless of whether a given client trips on
            # it. Emitted in the same order as the rows themselves.
            "HIERARCHY_ORDINAL": str(i + 1),
            "DIMENSION_IS_SHARED": "true",
            "HIERARCHY_IS_VISIBLE": "true",
            # Bug-6603: origin 1 (user-defined) only for multi-level model
            # hierarchies; flat single-column dimensions are attribute
            # hierarchies (origin 2) so Excel renders them as attribute fields,
            # not spurious one-level "user hierarchies" (Fable symptom 1).
            # Bug-10924: a flat date field is additionally the key attribute
            # a Timeline is based on.
            "HIERARCHY_ORIGIN": advertised_hierarchy_origin(d),
            "INSTANCE_SELECTION": "0",
            "HIERARCHY_DISPLAY_FOLDER": folder,
        }
        if include_all_member:
            row["ALL_MEMBER"] = all_member
        rows.append(row)
    # Measures hierarchy. No DEFAULT_MEMBER is advertised (Bug-10965): this
    # cube has no default measure. A statement that names no measure is
    # answered without one, so there is no member a client could be told it
    # stands for.
    meas_row = {
        "CATALOG_NAME": name, "CUBE_NAME": name,
        "DIMENSION_UNIQUE_NAME": "[Measures]",
        "HIERARCHY_NAME": "Measures",
        "HIERARCHY_UNIQUE_NAME": "[Measures]",
        "HIERARCHY_CAPTION": "Measures",
        "DIMENSION_TYPE": "2",
        "HIERARCHY_CARDINALITY": _measure_cardinality(measures),
        "DEFAULT_MEMBER": "",
        "STRUCTURE": "0",
        "IS_VIRTUAL": "false",
        "IS_READWRITE": "false",
        "DIMENSION_UNIQUE_SETTINGS": "1",
        "DIMENSION_IS_VISIBLE": "true",
        # Bug-9773: continue the cube-wide sequence past the last dimension
        # hierarchy rather than aliasing position 1.
        "HIERARCHY_ORDINAL": str(len(visible_dimensions) + 1),
        "DIMENSION_IS_SHARED": "true",
        "HIERARCHY_IS_VISIBLE": "true",
        "HIERARCHY_ORIGIN": "1",
        "INSTANCE_SELECTION": "0",
    }
    rows.append(meas_row)
    return rows


# Bug-6603 / Bug-10653: map a calendar level's declared ``time_unit`` (the
# model-service ``HierarchyLevel.time_unit``) to the XMLA MDLEVEL_TYPE. The
# level NAME is never used: a level without a declared unit is a regular level
# (0), and model health warns the modeller to declare it.
# The MDLEVEL_TYPE_TIME_* constants (OLE DB for OLAP; ADOMD LevelTypeEnum):
# years 0x14, half years 0x24, quarters 0x44, months 0x84, weeks 0x104,
# days 0x204. (0x404 = 1028 is MINUTES; Bug-10924 had it on the Day level.)
_TIME_UNIT_LEVEL_TYPES = {
    "year": "20",
    "half": "36", "half_year": "36", "semester": "36",
    "quarter": "68",
    "month": "132",
    "week": "260",
    "day": "516",
}


def _level_time_type(level_name: str, time_unit: Any = None) -> str:
    """MDLEVEL_TYPE for a time level from its declared ``time_unit`` only.

    ``hour``/``none``/missing/unknown are 0 (regular). ``level_name`` is kept
    for callers and is not read (Bug-10653)."""
    if time_unit:
        mapped = _TIME_UNIT_LEVEL_TYPES.get(str(time_unit).strip().lower())
        if mapped:
            return mapped
    return "0"


def _dimension_levels_detailed(dimension: dict, dim_data: dict | None = None) -> list[dict]:
    """Ordered ``[{name, time_unit}]`` for a dimension's data levels (Bug-6603).

    Mirrors :func:`_dimension_level_names` but preserves each level's
    ``time_unit`` so time hierarchies emit the correct MDLEVEL_TYPE. Falls
    back to a single self-named level (flat attribute dimension)."""
    levels = dimension.get("levels") or _member_data_levels(dimension, dim_data)
    detailed: list[dict] = []
    if levels:
        if isinstance(levels[0], dict):
            ordered = sorted(levels, key=lambda item: int(item.get("ordinal", 0)))
            for item in ordered:
                name = str(item.get("name", "")).strip()
                if name:
                    detailed.append({"name": name, "time_unit": item.get("time_unit")})
        else:
            for item in levels:
                name = str(item).strip()
                if name:
                    detailed.append({"name": name, "time_unit": None})
    if detailed:
        return detailed
    return [{"name": dimension.get("name", ""), "time_unit": None}]


def _excel_flat_level_captions(
    dimension: dict,
    properties: dict | None,
) -> tuple[str | None, str]:
    """Distinct All vs data captions for Excel standalone flats (Bug-9772).

    Excel binds the All level as the row field when ``ALL_MEMBER`` is omitted.
    The All unique name stays ``[hier].[(All)]`` so Save keeps working. Giving
    that level the display name, and keeping the data-level caption different,
    is the non-colliding label strategy left open in
    ``work/evidence/save-open-repair-2026-08-29/README.md``. Captioning both
    levels with the same display name repaired the workbook on Open
    (``a0e029179``, reverted ``fad3f0c7f``).
    """
    dname = str(dimension.get("name") or "")
    display = str(dimension.get("display_name") or dname)
    if not (
        is_excel_xmla_client(properties=properties)
        and is_standalone_attribute(dimension)
    ):
        return None, display
    all_caption = display
    data_caption = dname if dname and dname != all_caption else f"{display} values"
    if data_caption == all_caption:
        data_caption = f"{dname or display} values"
    return all_caption, data_caption


def _excel_flat_all_member_caption(
    dimension: dict,
    properties: dict | None,
) -> str | None:
    """Excel-flat All member caption override, or None to keep the default.

    Excel caches ``MEMBER_CAPTION`` on the All unique name and repeats it as
    the nested blank row under every parent (Book5: ``All channel_name``
    under each account type). The unique name stays ``[hier].[All]``. ``All``
    is the SSAS default and reads as the All of the parent group. A
    per-parent caption such as ``All WEB`` cannot be cached on one unique
    name without advertising All, which refuses Save.
    """
    if not (
        is_excel_xmla_client(properties=properties)
        and is_standalone_attribute(dimension)
    ):
        return None
    return "All"


def _rows_levels(catalog, dimensions, member_data, trust_meta=None, properties=None, *, measures=None):
    """MDSCHEMA_LEVELS — levels per hierarchy + MeasuresLevel.
    Every hierarchy must have an (All) level at LEVEL_NUMBER=0 (LEVEL_TYPE=1)
    followed by the data level at LEVEL_NUMBER=1.  Without the (All) level
    MSOLAP rejects the cube schema and loops on MDSCHEMA_CUBES.

    Phase 1 of the semantic-layer plan: hidden dimensions are skipped, and
    each level carries the dimension's friendly caption and description.
    Phase 5: descriptions are suffixed with the trust footer.
    """
    name = catalog
    rows = []
    footer = build_trust_footer(trust_meta)
    for d in dimensions:
        if _effective_hidden(d):
            continue
        dname = d.get("name", "")
        all_caption, data_caption_default = _excel_flat_level_captions(d, properties)
        description = _with_footer(
            d.get("effective_description") or d.get("description") or "",
            footer,
        )
        dim_data = _dimension_member_data(d, member_data)
        members_by_level = _dimension_members_by_level(dim_data)
        # Bug-6603: carry each level's time_unit so calendar levels type
        # correctly even when the level names are not the canonical words.
        level_details = _dimension_levels_detailed(d, dim_data)
        # MS-SSAS key/name uniqueness are separate bits. Ordinary flat names
        # are keys only when the cube-shape owner declares that guarantee.
        # A private grouping view's levels claim neither, as SSAS answers
        # (session_cube_names, Bug-10927).
        unique_keys = (
            hierarchy_origin_for(d) == ORIGIN_ATTRIBUTE
            and len(level_details) == 1
        )
        unique_names = (
            unique_keys and is_standalone_attribute(d)
            and bool(d.get("member_names_are_keys"))
        )
        unique_settings = str(int(bool(unique_keys)) | (2 if unique_names else 0))
        hier = hierarchy_unique_name_for(d)
        # Bug-6603: group column (standalone attrs -> [Dimensions]). Bug-9771:
        # hierarchy and level unique names below NEST under this value; they are
        # not independent of grouping.
        dim_uname = dimension_unique_name_for(d)

        # (All) level is always level 0 — MSOLAP requires it to match
        # DEFAULT_MEMBER (and ALL_MEMBER when advertised) in MDSCHEMA_HIERARCHIES.
        # Keep the All-level caption distinct from the business data level.
        # Excel uses the hierarchy caption for the mounted field when the
        # hierarchy's ALL_MEMBER metadata is present.
        rows.append({
            "CATALOG_NAME": name, "CUBE_NAME": name,
            "DIMENSION_UNIQUE_NAME": dim_uname,
            "HIERARCHY_UNIQUE_NAME": hier,
            "LEVEL_NAME": "(All)",
            "LEVEL_UNIQUE_NAME": f"{hier}.[(All)]",
            "LEVEL_CAPTION": all_caption or "(All)",
            "LEVEL_NUMBER": "0",
            "LEVEL_CARDINALITY": "1",
            "LEVEL_TYPE": "1",  # MDLEVEL_TYPE_ALL
            "CUSTOM_ROLLUP_SETTINGS": "0",
            "LEVEL_UNIQUE_SETTINGS": "3",  # one synthetic key and name
            "LEVEL_IS_VISIBLE": "false",
            "LEVEL_DBTYPE": "130",
            "LEVEL_KEY_CARDINALITY": "1",
            "LEVEL_ORIGIN": "2",
            "DESCRIPTION": description,
        })

        # Regular hierarchy levels.
        is_time = d.get("is_time_dim", False)
        date_levels = date_level_names(d)
        level_origin = (
            ORIGIN_KEY_ATTRIBUTE if is_date_key_attribute(d) else ORIGIN_ATTRIBUTE
        )
        for idx, level in enumerate(level_details):
            level_name = level["name"]
            card = str(len(members_by_level.get(idx, [])))
            level_caption = data_caption_default if level_name == dname else level_name
            if all_caption and level_caption == all_caption:
                level_caption = dname if dname != all_caption else f"{level_name} values"
            level_type = "0"
            if is_time:
                level_type = _level_time_type(level_name, level.get("time_unit"))
            is_date_level = level_name in date_levels
            if is_date_level and level_type == "0":
                # A flat date field declares no level unit; its one level is days.
                level_type = _TIME_UNIT_LEVEL_TYPES["day"]
            rows.append({
                "CATALOG_NAME": name, "CUBE_NAME": name,
                "DIMENSION_UNIQUE_NAME": dim_uname,
                "HIERARCHY_UNIQUE_NAME": hier,
                "LEVEL_NAME": level_name,
                "LEVEL_UNIQUE_NAME": f"{hier}.[{_escape_mdx_bracket(level_name)}]",
                "LEVEL_CAPTION": level_caption,
                "LEVEL_NUMBER": str(idx + 1),
                "LEVEL_CARDINALITY": card,
                "LEVEL_TYPE": level_type,
                "CUSTOM_ROLLUP_SETTINGS": "0",
                "LEVEL_UNIQUE_SETTINGS": unique_settings,
                "LEVEL_IS_VISIBLE": "true",
                # Bug-10924: a date level is typed as a date, the same type its
                # member values carry on the Execute axis.
                "LEVEL_DBTYPE": DBTYPE_DATE if is_date_level else DBTYPE_WSTR,
                "LEVEL_KEY_CARDINALITY": "1",
                "LEVEL_ORIGIN": level_origin,
                "DESCRIPTION": description,
            })
    # Measures level
    rows.append({
        "CATALOG_NAME": name, "CUBE_NAME": name,
        "DIMENSION_UNIQUE_NAME": "[Measures]",
        "HIERARCHY_UNIQUE_NAME": "[Measures]",
        "LEVEL_NAME": "MeasuresLevel",
        "LEVEL_UNIQUE_NAME": MEASURES_LEVEL_UNIQUE_NAME,
        "LEVEL_CAPTION": "MeasuresLevel",
        "LEVEL_NUMBER": "0",
        "LEVEL_CARDINALITY": _measure_cardinality(measures),
        "LEVEL_TYPE": "0",
        "CUSTOM_ROLLUP_SETTINGS": "0",
        "LEVEL_UNIQUE_SETTINGS": "0",
        "LEVEL_IS_VISIBLE": "true",
        "LEVEL_DBTYPE": "130",
        "LEVEL_KEY_CARDINALITY": "1",
        "LEVEL_ORIGIN": "2",
    })
    return rows


def _calculated_group_rows(
    catalog: str, dimension: dict, level_name: str, *,
    level_filter: str | None, member_filter: str | None, tree_op: int,
) -> list[dict]:
    """Member rows of the calculated members the session created on a hierarchy.

    Excel reads the member it just created back by the unique name Execute gave
    it, and accepts only a row that names it as a formula. A calculated member
    is a leaf below All, so only its own name and All's children select it.
    """
    hier = hierarchy_unique_name_for(dimension)
    all_uname = synthetic_all_member_uname(hier)
    level_uname = f"{hier}.[{_escape_mdx_bracket(level_name)}]"
    if level_filter and level_filter != level_uname:
        return []
    rows = []
    for name in dimension.get("calculated_groups") or ():
        uname = canonical_member_uname(
            hier, level_name, [CalculatedGroupKey(name)], is_multi_level=False,
        )
        if member_filter == uname:
            selected = not tree_op or bool(tree_op & 8)
        elif member_filter:
            selected = member_filter == all_uname and bool(tree_op & (1 | 16))
        else:
            selected = True
        if not selected:
            continue
        rows.append({
            "CATALOG_NAME": catalog,
            "CUBE_NAME": catalog,
            "DIMENSION_UNIQUE_NAME": dimension_unique_name_for(dimension),
            "HIERARCHY_UNIQUE_NAME": hier,
            "LEVEL_UNIQUE_NAME": level_uname,
            "LEVEL_NUMBER": "1",
            "MEMBER_ORDINAL": "0",
            "MEMBER_NAME": name,
            "MEMBER_UNIQUE_NAME": uname,
            "MEMBER_TYPE": "4",  # MDMEMBER_TYPE_FORMULA
            "MEMBER_CAPTION": name,
            "CHILDREN_CARDINALITY": "0",
            "PARENT_LEVEL": "0",
            "PARENT_UNIQUE_NAME": all_uname,
            "PARENT_COUNT": "1",
            "MEMBER_KEY": name,
            "IS_PLACEHOLDERMEMBER": "false",
            "IS_DATAMEMBER": "false",
        })
    return rows


def _rows_members(
    catalog: str,
    measures: list[dict],
    dimensions: list[dict],
    restrictions: dict[str, list[str]],
    member_data: dict[str, dict] | None = None,
    properties: dict | None = None,
) -> list[dict]:
    """
    MDSCHEMA_MEMBERS — return members for dimensions/measures.
    Excel queries this for filter dropdowns and member validation.
    Uses member_data for real dimension members from the database.
    """
    if member_data is None:
        member_data = {}
    name = catalog
    # Normalize restriction keys to uppercase for case-insensitive matching
    _norm_restrictions: dict[str, list[str]] = {}
    for k, v in restrictions.items():
        _norm_restrictions[k.upper()] = v

    hier_filter = (_norm_restrictions.get("HIERARCHY_UNIQUE_NAME") or [None])[0]
    dim_filter = (_norm_restrictions.get("DIMENSION_UNIQUE_NAME") or [None])[0]
    level_filter = (_norm_restrictions.get("LEVEL_UNIQUE_NAME") or [None])[0]
    member_filter = (_norm_restrictions.get("MEMBER_UNIQUE_NAME") or [None])[0]
    tree_op = (_norm_restrictions.get("TREE_OP") or [None])[0]
    tree_op_int = int(tree_op) if tree_op else 0
    cross_level_tree_op = bool(member_filter and tree_op_int & (1 | 2 | 4 | 16 | 32))
    member_names = {value for value in _norm_restrictions.get("MEMBER_NAME", [])
                    if value not in (None, "")}
    if member_names:
        # Resolve names against the emitted member contract, then apply the
        # existing traversal to each selected origin. Its relatives have other
        # names and must not be filtered by the origin's name afterwards.
        origin_restrictions = {key: value for key, value in _norm_restrictions.items()
                               if key not in {"MEMBER_NAME", "TREE_OP"}}
        origin_lookup = origin_restrictions
        if cross_level_tree_op:
            origin_lookup = {key: value for key, value in origin_restrictions.items()
                             if key != "LEVEL_UNIQUE_NAME"}
        origins = [row for row in _rows_members(
            catalog, measures, dimensions, origin_lookup, member_data, properties,
        ) if row.get("MEMBER_NAME") in member_names]
        if not tree_op_int:
            return origins
        # A targeted hierarchy fetch may contain only the requested relatives.
        # For multi-level canonical identities MEMBER_NAME is the deepest key,
        # so the supplied identity validates the origin without fetching again.
        if not origins and member_filter:
            origin_hier, origin_level, _grammar, origin_path = parse_member_uname(member_filter)
            for dimension in dimensions:
                levels = _dimension_level_names(dimension, _dimension_member_data(dimension, member_data))
                if (origin_hier == hierarchy_unique_name_for(dimension)
                        and len(levels) > 1 and origin_level in levels
                        and origin_path and origin_path[-1] in member_names):
                    origins = [{"MEMBER_UNIQUE_NAME": member_filter}]
                    break
        relatives: list[dict] = []
        seen: set[tuple] = set()
        for origin in origins:
            traversal = {**origin_restrictions,
                         "MEMBER_UNIQUE_NAME": [origin["MEMBER_UNIQUE_NAME"]],
                         "TREE_OP": [str(tree_op_int)]}
            for row in _rows_members(catalog, measures, dimensions, traversal, member_data, properties):
                identity = (row.get("HIERARCHY_UNIQUE_NAME"), row.get("MEMBER_UNIQUE_NAME"))
                if identity not in seen:
                    seen.add(identity)
                    relatives.append(row)
        return relatives
    rows: list[dict] = []

    # If asking for children/descendants of a non-measure member, do NOT include measures
    skip_measures = False
    if member_filter and not member_filter.startswith("[Measures]"):
        skip_measures = True
    if hier_filter and hier_filter != "[Measures]":
        skip_measures = True
    if dim_filter and dim_filter != "[Measures]":
        skip_measures = True

    # Measure members — MEMBER_TYPE=3 (MDMEMBER_TYPE_MEASURE per SSAS spec)
    if not skip_measures:
        # Bug-10154: a workbook cached before the level was renamed may still
        # send the legacy ``[Measures]`` form; both name the one Measures level.
        if not level_filter or level_filter in (
            MEASURES_LEVEL_UNIQUE_NAME, "[Measures]",
        ):
            for m in _catalogue_measures(measures):
                mname = m.get("name", "")
                uname = measure_member_reference(measure_address(m))
                if member_filter and member_filter != uname:
                    # Measures don't have a parent-child tree — exact match only
                    continue
                rows.append({
                    "CATALOG_NAME": name,
                    "CUBE_NAME": name,
                    "DIMENSION_UNIQUE_NAME": "[Measures]",
                    "HIERARCHY_UNIQUE_NAME": "[Measures]",
                    "LEVEL_UNIQUE_NAME": MEASURES_LEVEL_UNIQUE_NAME,
                    "LEVEL_NUMBER": "0",
                    "MEMBER_ORDINAL": "0",
                    "MEMBER_NAME": mname,
                    "MEMBER_UNIQUE_NAME": uname,
                    # 3 = measure; 4 = formula (a calculated measure created
                    # in the session, Bug-10936).
                    "MEMBER_TYPE": (
                        "4" if m.get("calculated_expression") is not None else "3"
                    ),
                    "MEMBER_CAPTION": (
                        m.get("display_name") or mname if m.get("xmla_support_measure") else mname
                    ),
                    "CHILDREN_CARDINALITY": "0",
                    "PARENT_LEVEL": "0",
                    "PARENT_COUNT": "0",
                    # Excel leaves a measure with a formula out of the grouping
                    # view it creates; the formula here is the only sign it reads.
                    **({"EXPRESSION": m["calculated_expression"]}
                       if m.get("calculated_expression") else {}),
                    "MEMBER_KEY": mname,
                    "IS_PLACEHOLDERMEMBER": "false",
                    "IS_DATAMEMBER": "false",
                })

    # A requested measure is a leaf of [Measures]; source dimension members
    # cannot satisfy its unique name. Preserve the same measure rows without
    # building every unrelated dimension's member index.
    if member_filter and member_filter.startswith("[Measures]."):
        return rows

    # Dimension members from member_data (real database values)
    for d in dimensions:
        # Bug-6603: hidden dims are absent from MDSCHEMA_DIMENSIONS, so they must not
        # emit member rows keyed to a DIMENSION_UNIQUE_NAME (incl. the [Dimensions]
        # group) that the DIMENSIONS rowset never advertised.
        if _effective_hidden(d):
            continue
        dname = d.get("name", "")
        # Bug-6603: DIMENSION_UNIQUE_NAME is the group column (standalone attrs ->
        # [Dimensions]). Bug-9771: the hierarchy uname is PREFIXED by it
        # ([Dimensions].[dname] when grouped), not [dname].[dname]. A client that
        # restricts members by the group DIMENSION_UNIQUE_NAME keeps every standalone
        # dimension in scope; per-hierarchy narrowing still comes from hier_filter.
        dim_uname = dimension_unique_name_for(d)
        hier = hierarchy_unique_name_for(d)

        # Apply DIMENSION_UNIQUE_NAME restriction
        if dim_filter and dim_filter != dim_uname:
            continue
        # Apply HIERARCHY_UNIQUE_NAME restriction
        if hier_filter and hier_filter != hier:
            continue

        dim_data = _dimension_member_data(d, member_data)
        level_names = _dimension_level_names(d, dim_data)
        group_rows = _calculated_group_rows(
            name, d, level_names[0], level_filter=level_filter,
            member_filter=member_filter, tree_op=tree_op_int,
        )
        members_by_level = _members_for_one_name(
            dim_data, _dimension_members_by_level(dim_data), member_filter, tree_op_int,
        )
        # Bug-9865: an unrestricted browse emits EVERY member of this
        # hierarchy, and both the ancestor walk and the child count used to
        # rescan a whole level per member -- quadratic in the member count
        # (measured: 24k members took 4.6s of pure CPU in this builder alone,
        # and the demo model's admin surface is 31.6k). Both indexes are built
        # ONCE per dimension here and read as dict lookups below.
        parent_index = build_parent_index(members_by_level)
        member_index: dict[int, dict[str, list[dict]]] = {}
        child_counts_by_level: dict[int, dict[tuple[tuple[type, Any], ...], int]] = {}
        for _lvl, _members in members_by_level.items():
            _counts: dict[tuple[tuple[type, Any], ...], int] = {}
            for _mem in _members:
                _name = str(_mem.get("name", ""))
                _parent = str(_mem.get("parent") or "")
                _path = _resolve_member_key_path(
                    _mem, _name, _parent, _lvl, members_by_level,
                    member_filter, parent_index, member_index,
                )
                _parent_identity = tuple(member_key_identity(value) for value in _path[:-1])
                _counts[_parent_identity] = _counts.get(_parent_identity, 0) + 1
            child_counts_by_level[_lvl] = _counts
        root_members = members_by_level.get(0, [])
        all_level_uname = f"{hier}.[(All)]"
        all_member = synthetic_all_member_metadata(
            hier, dname, children_cardinality=len(root_members),
            caption=_excel_flat_all_member_caption(d, properties),
        )
        all_member_uname = str(all_member["uname"])
        # Discover and Execute share the typed flat or ancestor-qualified name.
        is_multi_level = len(level_names) > 1
        # Bug-5431: full ancestor key path of the filter member (canonical input),
        # used for TREE_OP parent(2)/siblings(4)/ancestors(32) matching.
        filter_hierarchy, _, filter_grammar, _ = parse_member_uname(member_filter)
        if filter_hierarchy and filter_hierarchy.casefold() != hier.casefold():
            continue
        resolved_filt_path = dim_data.get("resolved_filter_key_path")
        if resolved_filt_path is None:
            resolved_filt_path = _resolve_discover_filter_path(
                member_filter, level_names=level_names, members_by_level=members_by_level,
                parent_index=parent_index, member_index=member_index,
            )
        if filter_grammar in {"key", "caption"} and not resolved_filt_path:
            rows.extend(group_rows)
            continue
        filt_path = resolved_filt_path

        # Emit the (All) member unless restrictions explicitly exclude it.
        emit_all = not level_filter or level_filter in (all_level_uname, all_member_uname)
        if member_filter:
            if member_filter == all_member_uname:
                # Excel uses TREE_OP to request self/children/descendants from [All].
                # Respect it here instead of always returning both the All member and
                # every child. Returning the wrong set confuses filter/unselect flows.
                if tree_op_int:
                    emit_all = bool(tree_op_int & 8)
            else:
                # All is the parent of the top data level.
                emit_all = (
                    emit_all and d.get("source") == "hierarchy" and bool(filt_path)
                    and bool(tree_op_int & 32 or (tree_op_int & 2 and len(filt_path) == 1))
                )

        if emit_all:
            rows.append({
                "CATALOG_NAME": name,
                "CUBE_NAME": name,
                "DIMENSION_UNIQUE_NAME": dim_uname,
                "HIERARCHY_UNIQUE_NAME": hier,
                "LEVEL_UNIQUE_NAME": str(all_member["lname"]),
                "LEVEL_NUMBER": str(all_member["lnum"]),
                "MEMBER_ORDINAL": str(all_member["member_ordinal"]),
                "MEMBER_NAME": str(all_member["name"]),
                "MEMBER_UNIQUE_NAME": all_member_uname,
                "MEMBER_TYPE": str(all_member["member_type"]),
                "MEMBER_CAPTION": str(all_member["caption"]),
                "CHILDREN_CARDINALITY": str(all_member["children_cardinality"]),
                "PARENT_LEVEL": "0",
                "PARENT_COUNT": "0",
                "MEMBER_KEY": str(all_member["key"]),
                # Root members have no parent.  Leaving this optional rowset
                # cell absent is XMLA NULL; the previous empty string was a
                # second, invalid member identity that Excel could persist.
                "PARENT_UNIQUE_NAME": all_member["parent"],
                "IS_PLACEHOLDERMEMBER": "false",
                "IS_DATAMEMBER": "false",
            })

        for level_idx, level_name in enumerate(level_names):
            members = members_by_level.get(level_idx, [])
            if not members:
                continue
            level_uname = f"{hier}.[{_escape_mdx_bracket(level_name)}]"
            # Bug-5431: parent(2)/siblings(4)/ancestors(32) also span levels other
            # than level_filter, so don't filter them out by level here.
            if (
                level_filter
                and not cross_level_tree_op
                and level_filter != level_uname
            ):
                continue

            for mem in members:
                mname = str(mem.get("name", ""))
                parent_name = str(mem.get("parent") or "")
                # Bug-3617 (Phase 1/2): resolve the member's ancestor-first key
                # path ONCE, then use it for BOTH the dual-grammar matcher and the
                # canonical emit so DISCOVER and the matcher agree on identity.
                mem_caption = effective_member_caption(mem.get("caption"), mname)
                mem_key_path = _resolve_member_key_path(
                    mem, mname, parent_name, level_idx, members_by_level, member_filter,
                    parent_index, member_index,
                )
                mem_uname = canonical_member_uname(
                    hier,
                    level_name,
                    mem_key_path,
                    is_multi_level=is_multi_level,
                )
                matches_self = member_filter_matches(
                    member_filter,
                    candidate_hier_bracket=hier,
                    candidate_level_name=level_name,
                    candidate_key_path=mem_key_path,
                    resolved_filter_key_path=resolved_filt_path,
                )

                if member_filter:
                    if tree_op_int:
                        want_self = bool(tree_op_int & 8)
                        want_children = bool(tree_op_int & 1)
                        want_descendants = bool(tree_op_int & 16)
                        want_parent = bool(tree_op_int & 2)
                        want_siblings = bool(tree_op_int & 4)
                        want_ancestors = bool(tree_op_int & 32)
                        include = False
                        if member_filter == all_member_uname:
                            if want_children and level_idx == 0:
                                include = True
                            elif want_descendants and level_idx >= 0:
                                include = True
                        else:
                            if want_self and matches_self:
                                include = True
                            if (want_children or want_descendants) and filt_path:
                                is_descendant = (
                                    len(mem_key_path) > len(filt_path)
                                    and member_key_prefix_matches(mem_key_path, filt_path)
                                )
                                is_child = (
                                    len(mem_key_path) == len(filt_path) + 1
                                    and member_key_paths_equal(mem_key_path[:-1], filt_path)
                                )
                                include = include or (
                                    (want_children and is_child)
                                    or (want_descendants and is_descendant)
                                )
                            # Bug-5431: parent / ancestors / siblings via the
                            # canonical filter key path (filt_path). Each compares
                            # this candidate's key path to the filter member's.
                            if want_parent and filt_path and member_key_paths_equal(mem_key_path, filt_path[:-1]):
                                include = True
                            if (
                                want_ancestors and filt_path
                                and 0 < len(mem_key_path) < len(filt_path)
                                and member_key_prefix_matches(filt_path, mem_key_path)
                            ):
                                include = True
                            if (
                                want_siblings and filt_path
                                and len(mem_key_path) == len(filt_path)
                                and member_key_paths_equal(mem_key_path[:-1], filt_path[:-1])
                            ):
                                include = True
                        if not include:
                            continue
                    elif not matches_self:
                        continue

                # Bug-9865: precomputed per-level child counts (see above);
                # this was a full scan of the next level for every member.
                child_count = child_counts_by_level.get(level_idx + 1, {}).get(
                    tuple(member_key_identity(value) for value in mem_key_path), 0,
                )

                # Bug-3617 (Phase 2): canonical SSAS member identity. MEMBER_UNIQUE_NAME
                # is the ancestor-qualified key path (built above) — byte-identical to
                # the SUBTOTAL Execute axis, so a client joining DISCOVER to Execute
                # sees ONE identity per member and month-4-of-2025 no longer collides
                # with month-4-of-2026. PARENT_UNIQUE_NAME is the same grammar (the
                # path minus the member's own key, at the parent level); MEMBER_CAPTION
                # is the display caption (may differ from the key); MEMBER_KEY is the
                # member's own deepest key. The dual-grammar matcher (Phase 1) still
                # accepts the legacy caption form a saved workbook may echo back.
                if is_multi_level:
                    parent_idx = len(mem_key_path) - 2
                    if 0 <= parent_idx < len(level_names):
                        parent_uname = canonical_member_uname(
                            hier,
                            level_names[parent_idx],
                            mem_key_path[:-1],
                            is_multi_level=True,
                        )
                    else:
                        parent_uname = all_member_uname
                else:
                    # Flat dimension: caption-form parent (original behaviour).
                    if level_idx == 0 or not parent_name:
                        parent_uname = all_member_uname
                    else:
                        parent_uname = canonical_member_uname(
                            hier,
                            level_name,
                            [parent_name],
                            is_multi_level=False,
                        )
                rows.append({
                    "CATALOG_NAME": name,
                    "CUBE_NAME": name,
                    "DIMENSION_UNIQUE_NAME": dim_uname,
                    "HIERARCHY_UNIQUE_NAME": hier,
                    "LEVEL_UNIQUE_NAME": level_uname,
                    "LEVEL_NUMBER": str(level_idx + 1),
                    "MEMBER_ORDINAL": str(mem.get("ordinal", 0)),
                    "MEMBER_NAME": data_member_name(
                        mem_key_path[-1], mem_caption, is_multi_level=is_multi_level,
                    ),
                    "MEMBER_UNIQUE_NAME": mem_uname,
                    "MEMBER_TYPE": "1",  # MDMEMBER_TYPE_REGULAR
                    "MEMBER_CAPTION": mem_caption,
                    "CHILDREN_CARDINALITY": str(mem.get("children_cardinality", child_count)),
                    "PARENT_LEVEL": "0" if level_idx == 0 else str(level_idx),
                    "PARENT_UNIQUE_NAME": parent_uname,
                    "PARENT_COUNT": "1" if parent_uname else "0",
                    "MEMBER_KEY": (
                        None if mem_key_path and mem_key_path[-1] is JSON_NULL_MEMBER
                        else mem_key_path[-1] if mem_key_path else mname
                    ),
                    "IS_PLACEHOLDERMEMBER": "false",
                    "IS_DATAMEMBER": "false",
                })
        rows.extend(group_rows)

    return rows


def _level_for_member(
    member_name: str,
    members: list[dict],
    levels: list[str],
    hier: str,
) -> str:
    """Return the level name for a given member from member data."""
    for mem in members:
        if mem["name"] == member_name:
            return mem.get("level", levels[0] if levels else "")
    return levels[0] if levels else ""


def _rows_measuregroups(catalog: str, measures: list[dict]) -> list[dict]:
    """MDSCHEMA_MEASUREGROUPS — all measures belong to one group named after
    the cube (model), matching SSAS convention (Bug-6889: a literal "default"
    group surfaced as a meaningless folder over every measure in Excel)."""
    return [
        {
            "CATALOG_NAME": catalog,
            "CUBE_NAME": catalog,
            "MEASUREGROUP_NAME": catalog,
            "DESCRIPTION": "-",
            "IS_WRITE_ENABLED": "true",
            "MEASUREGROUP_CAPTION": catalog,
        }
    ]


def _rows_measuregroup_dimensions(
    catalog: str,
    dimensions: list[dict],
    measures: list[dict],
) -> list[dict]:
    """MDSCHEMA_MEASUREGROUP_DIMENSIONS — one row per dimension NODE in the
    cube-named measure group (Bug-6889).

    Bug-6603: standalone attribute dims collapse into the single ``[Dimensions]``
    group node, so this rowset emits ONE row for that group (not one per collapsed
    attribute) plus one row per hierarchy node. Hidden dims are excluded so no row
    dangles a DIMENSION_UNIQUE_NAME that MDSCHEMA_DIMENSIONS never emitted.
    """
    rows: list[dict] = []
    seen_unames: set[str] = set()
    for d in dimensions:
        if _effective_hidden(d):
            continue
        dname = d.get("name", "")
        dim_uname = dimension_unique_name_for(d)
        if dim_uname in seen_unames:
            continue
        seen_unames.add(dim_uname)

        for gn in [catalog]:  # Bug-6889: group is named after the cube
            rows.append({
                "CATALOG_NAME": catalog,
                "CUBE_NAME": catalog,
                "MEASUREGROUP_NAME": gn,
                "MEASUREGROUP_CARDINALITY": "ONE",
                # Bug-6603: group column (standalone attrs -> [Dimensions]).
                "DIMENSION_UNIQUE_NAME": dim_uname,
                "DIMENSION_CARDINALITY": "MANY",
                "DIMENSION_IS_VISIBLE": "true",
                "DIMENSION_IS_FACT_DIMENSION": "false",
                "DIMENSION_GRANULARITY": hierarchy_unique_name_for(d),
            })
    return rows


def _xe(t):
    value = str(t)
    if "&" not in value and "<" not in value and ">" not in value and '"' not in value:
        return value
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

_PROPERTY_TYPE_INTERNAL = "4"  # MDPROP_SYSTEM: an internal (intrinsic) property


def _is_member_value_type_request(
    prop_type_filter: str | None, prop_name_filter: set[str],
) -> bool:
    """A request for the internal MEMBER_VALUE property alone (Bug-10924)."""
    try:
        mask = int(prop_type_filter or "")
    except ValueError:
        return False
    return bool(mask & int(_PROPERTY_TYPE_INTERNAL)) and prop_name_filter == {"MEMBER_VALUE"}


def _rows_md_properties(
    catalog: str,
    dimensions: list[dict],
    measures: list[dict],
    restrictions: dict[str, list[str]],
    properties: dict | None = None,
) -> list[dict]:
    """
    MDSCHEMA_PROPERTIES — cell and member properties.
    PROPERTY_TYPE values:
      1 = MDPROP_MEMBER (intrinsic member properties like KEY, ID)
      2 = MDPROP_CELL (cell properties like VALUE, FORMAT_STRING)
    Excel queries both types — we must return the correct type for each query.

    Bug-9772: member-property rows are a profile decision. Excel on the
    ``native-all`` profile receives none (``advertise_member_properties``);
    that single change is what makes the native All member persist in
    ``.xlsx``. Cell properties are unaffected.
    """
    name = catalog
    emit_member_properties = advertise_member_properties(
        client_app_name=(properties or {}).get("SspropInitAppName"),
        properties=properties,
    )

    prop_type_filter = (restrictions.get("PROPERTY_TYPE") or [None])[0]
    hier_filter = (restrictions.get("HIERARCHY_UNIQUE_NAME") or [None])[0]
    prop_name_filter_vals = restrictions.get("PROPERTY_NAME") or restrictions.get("PropertyName") or []
    prop_name_filter = {v.strip().upper() for v in prop_name_filter_vals if v and v.strip()}

    member_props = [
        ("MEMBER_KEY", 130),
        ("MEMBER_VALUE", 130),
        ("MEMBER_NAME", 130),
        ("MEMBER_UNIQUE_NAME", 130),
        ("MEMBER_CAPTION", 130),
        ("LEVEL_UNIQUE_NAME", 130),
        ("LEVEL_NUMBER", 3),
        ("PARENT_UNIQUE_NAME", 130),
        ("HIERARCHY_UNIQUE_NAME", 130),
        ("MEMBER_TYPE", 3),
        ("MEMBER_ORDINAL", 19),
        ("CHILDREN_CARDINALITY", 19),
        ("DISPLAY_INFO", 19),
    ]
    cell_props = [
        ("VALUE", 130), ("FORMAT_STRING", 130), ("LANGUAGE", 19),
        ("BACK_COLOR", 19), ("FORE_COLOR", 19), ("FONT_FLAGS", 3),
        ("FONT_SIZE", 5), ("FONT_NAME", 130), ("FORMATTED_VALUE", 130),
        ("ACTION_TYPE", 3), ("CELL_ORDINAL", 19), ("UPDATEABLE", 11),
        ("STYLE", 130), ("className", 130),
    ]

    def _matches_name_filter(prop_name: str) -> bool:
        if not prop_name_filter:
            return True
        return prop_name.upper() in prop_name_filter

    def _member_property_rows() -> list[dict]:
        rows: list[dict] = []
        target_dimensions = []
        for d in dimensions:
            if _effective_hidden(d):
                continue
            dname = d.get("name", "")
            hier = hierarchy_unique_name_for(d)
            if hier_filter and hier_filter != hier:
                continue
            # Bug-6603: carry the group DIMENSION_UNIQUE_NAME (standalone attrs ->
            # [Dimensions]). Bug-9771: the hierarchy uname is prefixed by it
            # ([Dimensions].[dname] when grouped), not [dname].[dname].
            target_dimensions.append((
                dimension_unique_name_for(d), hier, _dimension_level_names(d),
                date_level_names(d),
            ))

        if hier_filter and not target_dimensions:
            # Bug-6746: escape-aware bracket body so a hier_filter naming a
            # ]-containing dimension parses whole.
            dim_match = re.match(
                r"\[((?:[^\]]|\]\])+)\]\.\[(?:[^\]]|\]\])+\]", hier_filter,
            )
            if dim_match:
                # Raw name for the hidden-name comparison; keep the escaped body
                # for re-emission.
                dname_raw = unescape_member_key(dim_match.group(1))
                dname_escaped = dim_match.group(1)
                # A filter naming a HIDDEN dim must not resurrect it here: it is
                # absent from MDSCHEMA_DIMENSIONS, so emitting property rows for it
                # would dangle an unadvertised DIMENSION_UNIQUE_NAME (Bug-6603).
                hidden_names = {
                    d.get("name", "") for d in dimensions if _effective_hidden(d)
                }
                if dname_raw not in hidden_names:
                    # Unknown dimension (not in our list) — fall back to the
                    # hierarchy's own dimension bracket; grouping is unresolvable here.
                    target_dimensions.append(
                        (f"[{dname_escaped}]", hier_filter, [dname_raw], frozenset())
                    )

        for dim_uname, hier, level_names, date_levels in target_dimensions:
            level_unames = [(f"{hier}.[(All)]", False)]
            level_unames.extend(
                (f"{hier}.[{_escape_mdx_bracket(level_name)}]", level_name in date_levels)
                for level_name in level_names
            )
            for level_uname, is_date_level in level_unames:
                for prop_name, data_type in member_props:
                    if not _matches_name_filter(prop_name):
                        continue
                    if is_date_level and prop_name == "MEMBER_VALUE":
                        # Bug-10924: the member value of a date level is a date.
                        data_type = DBTYPE_DATE
                    rows.append({
                        "CATALOG_NAME": name,
                        "CUBE_NAME": name,
                        "DIMENSION_UNIQUE_NAME": dim_uname,
                        "HIERARCHY_UNIQUE_NAME": hier,
                        "LEVEL_UNIQUE_NAME": level_uname,
                        "MEMBER_UNIQUE_NAME": "",
                        "PROPERTY_TYPE": "1",
                        "PROPERTY_NAME": prop_name,
                        "PROPERTY_CAPTION": prop_name,
                        "DATA_TYPE": str(data_type),
                        "DESCRIPTION": "",
                        "PROPERTY_CONTENT_TYPE": "0",
                        "PROPERTY_ORIGIN": _PROPERTY_ORIGIN_INTRINSIC,
                        "PROPERTY_IS_VISIBLE": "true",
                    })
        return rows

    def _cell_property_rows() -> list[dict]:
        rows: list[dict] = []
        for prop_name, data_type in cell_props:
            if not _matches_name_filter(prop_name):
                continue
            rows.append({
                "CATALOG_NAME": name,
                "CUBE_NAME": name,
                "DIMENSION_UNIQUE_NAME": "",
                "HIERARCHY_UNIQUE_NAME": "",
                "LEVEL_UNIQUE_NAME": "",
                "MEMBER_UNIQUE_NAME": "",
                "PROPERTY_TYPE": "2",
                "PROPERTY_NAME": prop_name,
                "PROPERTY_CAPTION": prop_name,
                "DATA_TYPE": str(data_type),
                "DESCRIPTION": "",
                "PROPERTY_CONTENT_TYPE": "0",
                "PROPERTY_ORIGIN": _PROPERTY_ORIGIN_INTRINSIC,
                "PROPERTY_IS_VISIBLE": "true",
            })
        return rows

    if not emit_member_properties:
        # Bug-10924: Excel reads the member value type of every hierarchy with
        # one targeted request -- PROPERTY_NAME=MEMBER_VALUE and a
        # PROPERTY_TYPE mask that includes internal properties (4) -- and
        # stores it in the pivot cache as ``memberValueDatatype``. It offers a
        # Timeline only where that type is a date. This is not the
        # PROPERTY_TYPE=1 enumeration Excel turns into custom member property
        # fields (Bug-9772), which stays empty.
        if _is_member_value_type_request(prop_type_filter, prop_name_filter):
            return [
                {**row, "PROPERTY_TYPE": _PROPERTY_TYPE_INTERNAL}
                for row in _member_property_rows()
            ]
        member_rows: list[dict] = []
    else:
        member_rows = _member_property_rows()
    if prop_type_filter == "1":
        return member_rows
    if prop_type_filter == "2":
        return _cell_property_rows()
    return member_rows + _cell_property_rows()

def build_execute_response(catalog_name: str, columns: list[dict[str, Any]], rows: list[list[Any]]) -> str:
    col_defs = []
    for i, c in enumerate(columns):
        cname = c.get("name", f"Col{i}") if isinstance(c, dict) else str(c)
        col_defs.append({"name": cname, "type": "string", "required": False})

    dict_rows = []
    for r in rows:
        row_dict = {}
        for i, cdef in enumerate(col_defs):
            val = r[i] if i < len(r) else ""
            row_dict[cdef["name"]] = str(val) if val is not None else ""
        dict_rows.append(row_dict)

    return _build_rowset_xml(col_defs, dict_rows)


def _set_expression_to_wire(
    expression: str,
    dimensions: list[dict[str, Any]] | None,
) -> str:
    """Rewrite a stored named-set expression into the WIRE name grammar (Bug-9774).

    Uses the same identity map and the same parser-read rename as the inbound
    translation, so a set never advertises a hierarchy identity the
    hierarchies rowset does not list, whatever the letter case of the stored
    expression. A naming failure is raised, never answered with internal names.
    """
    if not expression or not dimensions:
        return expression
    hier_map = wire_hierarchy_map_from_cube_dims(dimensions)
    if not hier_map:
        return expression
    return rename_hierarchy_heads(
        expression,
        expression_references(expression),
        {internal.casefold(): wire for internal, wire in hier_map.items()},
    )


def _rows_sets(
    catalog: str,
    named_sets: list[dict[str, Any]],
    dimensions: list[dict[str, Any]] | None = None,
    measures: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    measure_addresses = {
        name.lower(): address for name, address in ordinary_measure_addresses(measures or []).items()
    }
    rows = []
    for ns in named_sets:
        # Bug-7925: sql_fixed named lists carry no MDX expression and
        # _inline_named_sets unconditionally skips them at execution time
        # (xmla_server.py:5215-5231).  Advertising them in MDSCHEMA_SETS
        # causes Excel to show a set that produces empty axes when used.
        # Filter them here at the discovery boundary so only MDX-executable
        # sets appear in the XMLA catalogue; sql_fixed lists remain
        # available through JDBC / REST / SQL authoring surfaces.
        if ns.get("list_type") == "sql_fixed":
            continue

        # Bug-9877: never advertise a set that does not bind for the effective
        # persona. Discovery does not ask model-service for the hidden sets, so
        # this is a belt-and-braces guard on the one verdict both surfaces use
        # -- the Discover catalogue and the Execute path must list exactly the
        # same sets.
        if ns.get("persona_visible") is False:
            continue

        # F-018-13: deprecated sets are already filtered out at the gateway
        # client (router_client.get_model_named_sets). Surface the governance
        # state for the rest so BI users can tell a certified set from a draft:
        # certified/shared sets carry a "[Certified]" marker in the description.
        # Bug-6264 (authority: model-service named_sets.py:238-241): "shared" is
        # a certified-EQUIVALENT, admin-only status that must render the marker;
        # the gateway consumer MUST match the authority or the XMLA catalogue
        # desyncs from the model-service governance state.
        description = ns.get("description", "") or ""
        status = ns.get("certification_status")
        if status in ("certified", "shared"):
            marker = "[Certified] "
            description = (marker + description).strip()
        description = _with_footer(
            description, build_trust_footer(ns.get("trust_meta")),
        )
        try:
            expression = rewrite_ordinary_measure_addresses(
                ns.get("expression") or "", measure_addresses, to_wire=True, stored_expression=True,
            )
        except ValueError:
            continue
        wire_expression = _set_expression_to_wire(expression, dimensions)
        resolved_hierarchies = ns.get("resolved_mdx_hierarchies")
        wire_hierarchies = (
            ",".join(_set_expression_to_wire(h, dimensions) for h in resolved_hierarchies)
            if resolved_hierarchies is not None
            else _set_dimensions_from_expression(wire_expression)
        )
        rows.append({
            "CATALOG_NAME": catalog,
            "SCHEMA_NAME": "",
            "CUBE_NAME": catalog,
            "SET_NAME": ns.get("name", ""),
            "SET_CAPTION": ns.get("display_name") or ns.get("name", ""),
            "DESCRIPTION": description,
            "SET_DISPLAY_FOLDER": ns.get("display_folder", ""),
            # Bug-7258 (owner decision 2026-09-30): every named set is defined
            # by a modeller on the server, so it is Global by definition.
            # MDSET_SCOPE_GLOBAL = 1 (2 is a client session set). The stored
            # scope value is ignored.
            "SCOPE": "1",
            # Bug-9774: a named set is STORED in the internal [Name].[Name]
            # grammar, but every other rowset now advertises the conformant
            # wire form. Advertising the stored form here would hand Excel a
            # hierarchy identity that appears nowhere in MDSCHEMA_HIERARCHIES.
            # Translate on the way out; the stored expression is untouched, and
            # Execute still accepts either grammar.
            "EXPRESSION": wire_expression,
            # Bug-9883: the hierarchies the set spans, as WIRE unique names.
            # Excel refuses to place a set whose DIMENSIONS column is empty
            # (COM 0x800A03EC on Orientation); SSAS lists every hierarchy the
            # set's members belong to, comma-separated.
            "DIMENSIONS": wire_hierarchies,
            # Bug-9883: 1 = MDSET_RESOLUTION_STATIC, as SSAS publishes a saved
            # set (2 = dynamic). "0" is not a defined value; Excel would not
            # use a CUBERANKEDMEMBER of a saved set in CUBEVALUE while a
            # typed-in set worked.
            "SET_EVALUATION_CONTEXT": "1",
        })
    return rows


def _set_dimensions_from_expression(wire_expression: str) -> str:
    """Comma-separated wire hierarchy names of the set's resulting members."""
    from shared.semantic.mdx_set_hierarchies import result_hierarchies

    return ",".join(result_hierarchies(wire_expression))


# ---------------------------------------------------------------------------
# KPI band annotation (Bug-6608)
# ---------------------------------------------------------------------------


def _build_kpi_band_annotation(kpi: dict[str, Any]) -> str:
    """Human-readable band context published on MDSCHEMA_KPIS (informational).

    Bug-6608 (un-gated 2026-07-21): the KPI status is now the governed −1/0/1 RAG
    verdict served by the single model-service authority, and Excel renders the
    traffic-light graphic over it natively — no "colour it yourself" instruction is
    needed. This annotation is now purely informational metadata: it summarises the
    KPI's direction, evaluation type, and bands so a client that surfaces
    ANNOTATIONS / KPI_DESCRIPTION can show what the verdict is based on. Returns ""
    when the KPI defines no usable band context or carries an authored status
    expression (whose verdict is self-describing).

    Whether a BI client surfaces MDSCHEMA_KPIS ANNOTATIONS / KPI_DESCRIPTION is
    client-dependent — this is a best-effort metadata channel, not a guaranteed
    on-screen hint.
    """
    if kpi_native(kpi).status_kind != "governed":
        return ""

    pmeta = kpi.get("presentation_meta") or {}
    bands = pmeta.get("bands")
    band_dicts = (
        [b for b in bands if isinstance(b, dict)] if isinstance(bands, list) else []
    )
    direction = str(kpi.get("direction") or "").strip()
    if not band_dicts and not direction:
        return ""

    parts: list[str] = []
    if direction:
        parts.append(f"direction: {direction.replace('_', ' ')}")
    evaluation_type = str(pmeta.get("evaluation_type") or "").strip()
    if evaluation_type:
        parts.append(f"evaluation: {evaluation_type.replace('_', ' ')}")

    band_summaries: list[str] = []
    for b in band_dicts:
        lo = b.get("min")
        hi = b.get("max")
        label = str(b.get("label") or b.get("color") or "").strip()
        if lo is None and hi is None:
            rng = "any"
        elif lo is None:
            rng = f"< {hi}"
        elif hi is None:
            rng = f">= {lo}"
        else:
            rng = f"{lo} to {hi}"
        band_summaries.append(f"{rng}: {label}" if label else rng)

    text = "KPI status is the governed traffic-light verdict."
    if parts:
        text += " Based on — " + "; ".join(parts) + "."
    if band_summaries:
        text += " Bands: " + "; ".join(band_summaries) + "."
    return text




def kpi_goal_static_value(kpi: dict[str, Any], measure_map: dict[str, dict[str, Any]]) -> str:
    """The scalar goal value for a static-target KPI (as emitted string)."""
    goal = resolve_kpi_goal_mdx(kpi, measure_map)
    return "" if goal.startswith("[Measures].") else goal


def kpi_status_needs_support_measure(
    kpi: dict[str, Any], goal: str,
) -> bool:
    """Advertise a governed status for an executable KPI with a verdict basis.

    A saved custom status keeps its member address. A goal or configured bands
    supplies the basis for a governed verdict.
    """
    native = kpi_native(kpi)
    return native.status_kind != "governed" or bool(goal or native.has_bands or native.goal_governed)


def kpi_support_catalogue(
    kpis: list[dict[str, Any]],
    measures: list[dict[str, Any]],
    namespace_measures: list[dict[str, Any]],
) -> dict[tuple[str, str], str]:
    """Map each governed KPI ID and property to its synthetic MDX measure.

    A KPI's label, persona and current measure namespace cannot change its
    support member identity. A namespace conflict makes the member
    unavailable. Use the raw measure metadata here, including hidden names.
    """
    occupied = {
        measure["name"].strip().casefold()
        for measure in namespace_measures if measure.get("name")
        and is_kpi_support_name(measure["name"])
    }
    measure_map = {str(m.get("id", "")): m for m in measures}
    catalogue = {}
    for kpi in kpis:
        if not kpi.get("id"):
            continue
        kpi_id = str(kpi["id"])
        properties = ["trend"]  # History is determined at Execute time.
        if kpi_has_measure_scope(kpi):
            properties.append("value")
        goal = resolve_kpi_goal_mdx(kpi, measure_map)
        if kpi_goal_needs_support_measure(kpi, goal, measure_map):
            properties.append("goal")
        if kpi_status_needs_support_measure(kpi, goal):
            properties.append("status")
        for prop in properties:
            name = f"{KPI_SUPPORT_PREFIX}{kpi_id}_{prop}"
            if name.casefold() not in occupied:
                catalogue[kpi_id, prop] = name
    return catalogue


def kpi_support_measures(
    kpis: list[dict[str, Any]], members: dict[str, tuple[str, str]],
    measures: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    definitions = {str(kpi["id"]): kpi for kpi in kpis if kpi.get("id")}
    currency = next((m["display_currency"] for m in measures if m.get("display_currency")), None)
    result = []
    for name, (kpi_id, prop) in members.items():
        kpi = definitions[kpi_id]
        caption = kpi.get("display_name") or kpi["name"]
        measure = {
            "name": name,
            "display_name": f"{caption} {prop.title()}",
            "default_agg": "max",
            "xmla_data_type": kpi_property_data_type(kpi, prop),
            "is_hidden": False,
            "xmla_support_measure": True,
        }
        if prop in {"value", "goal"}:
            measure["kpi_presentation"] = KpiPresentation(
                token=kpi.get("format_token"), custom=kpi.get("format_custom"),
                unit=kpi.get("unit_label"), currency=currency,
            )
        result.append(measure)
    return result


def _rows_kpis(
    catalog: str,
    kpis: list[dict[str, Any]],
    measures: list[dict[str, Any]],
    *,
    properties: dict | None = None,
    kpi_support: dict[tuple[str, str], str] | None = None,
) -> list[dict[str, str]]:
    """MDSCHEMA_KPIS — one row per KPI.

    Publish measure references and supported scalar properties from the logical
    catalogue. Governed properties use stable support member addresses.
    Composite KPIs populate KPI_PARENT_KPI_NAME for child KPIs.

    Bug-9830: only deployed-snapshot KPIs with a fully resolved, executable
    value member are advertised. The same eligibility helper is used by the
    XMLA Execute support-member path, so ``KPI_VALUE`` cannot point at a member
    that Execute will reject.
    """
    from src.dax.cube_model import advertise_kpis_in_discover
    from src.dax.kpi_persona_filter import filter_kpis_for_native_xmla

    if not advertise_kpis_in_discover(properties=properties):
        return []
    if kpi_support is None:
        namespace_measures = measures
        measures = ordinary_measure_catalogue(measures, namespace_measures)
        kpis = filter_kpis_for_native_xmla(kpis, measures)
        kpi_support = kpi_support_catalogue(kpis, measures, namespace_measures)
    measure_map = {str(m.get("id", "")): m for m in measures}
    kpi_name_map = {str(k.get("id", "")): k.get("name", "") for k in kpis}
    rows = []
    for kpi in kpis:
        kpi_id = str(kpi.get("id") or "")

        def support_ref(prop: str) -> str:
            name = kpi_support.get((kpi_id, prop))
            return f"[Measures].[{_escape_mdx_bracket(name)}]" if name else ""

        kpi_value = (
            support_ref("value") if kpi_has_measure_scope(kpi)
            else resolve_kpi_property_expr(kpi, "KPIValue", measures)
        )
        if not kpi_value:
            continue
        kpi_goal = resolve_kpi_goal_mdx(kpi, measure_map)
        if kpi_goal_needs_support_measure(kpi, kpi_goal, measure_map):
            kpi_goal = support_ref("goal")

        # Composite parent reference
        parent_id = kpi.get("parent_kpi_id")
        parent_name = kpi_name_map.get(str(parent_id), "") if parent_id else ""

        # Presentation type for status/trend graphics. Map each Tessallite
        # presentation type to the closest standard Excel KPI status graphic so
        # the metadata BI clients read agrees with what the UI renders
        # (Bug-5343: previously every non-gauge/bullet type defaulted to
        # "Traffic Light", advertising a graphic the UI did not draw).
        ptype = kpi.get("presentation_type") or ""
        status_graphic_map = {
            "traffic_light": "Traffic Light",
            "gauge": "Gauge",
            "reverse_gauge": "Gauge",
            "speedometer": "Gauge",
            "progress_ring": "Cylinder",
            "thermometer": "Thermometer",
            "bullet_chart": "Gauge",
            "rag_bar": "Shapes",
        }

        kpi_status = support_ref("status")
        kpi_trend = support_ref("trend")
        band_annotation = _build_kpi_band_annotation(kpi)
        status_graphic = status_graphic_map.get(ptype, "Traffic Light") if kpi_status else ""

        kpi_description = kpi.get("description", "") or ""
        if band_annotation:
            kpi_description = (
                f"{kpi_description}\n{band_annotation}" if kpi_description
                else band_annotation
            )

        rows.append({
            "CATALOG_NAME": catalog,
            "SCHEMA_NAME": "",
            "CUBE_NAME": catalog,
            "MEASUREGROUP_NAME": catalog,  # Bug-6889: group named after the cube
            "KPI_NAME": kpi.get("name", ""),
            "KPI_CAPTION": kpi.get("display_name") or kpi.get("name", ""),
            "KPI_DESCRIPTION": kpi_description,
            "KPI_DISPLAY_FOLDER": kpi.get("display_folder", ""),
            "KPI_VALUE": kpi_value,
            "KPI_GOAL": kpi_goal,
            "KPI_STATUS": kpi_status,
            "KPI_TREND": kpi_trend,
            "KPI_STATUS_GRAPHIC": status_graphic,
            "KPI_TREND_GRAPHIC": "Standard Arrow" if kpi_trend else "",
            "KPI_WEIGHT": str(kpi.get("weight", "")) if kpi.get("weight") is not None else "",
            "KPI_CURRENT_TIME_MEMBER": "",
            "KPI_PARENT_KPI_NAME": parent_name,
            "ANNOTATIONS": band_annotation,
            "UNARY_OPERATOR": "",
            "ASSOCIATE_MEASURE_GROUP_NAME": catalog,
        })

    return rows


# ---------------------------------------------------------------------------
# Bug-5430: Power BI / Tabular (Analysis Services Tabular) discovery rowsets
# ---------------------------------------------------------------------------

def _rows_calc_dependency(catalog: str) -> list[dict[str, str]]:
    """DISCOVER_CALC_DEPENDENCY — calculation dependency graph for a Tabular
    model. Tessallite measures/dimensions are not Tabular calculation objects
    with a DAX dependency graph, so this rowset is legitimately EMPTY (the same
    way a Tabular model with no calculated columns/measures returns no rows).
    Returning the conformant empty rowset lets the discovery succeed rather than
    faulting on an unrecognised request type.
    """
    return []
