"""CSDL (with BI annotations) document of a ``TabularModel`` (Bug-10554).

``DISCOVER_CSDL_METADATA`` answers with one row whose ``METADATA`` cell holds
this document as escaped text. Power BI reads the field list from it: one
entity per table, a property per column and measure, hierarchies and display
folders in the ``bi:EntityType`` annotation, and the DAX features it may use
in ``bi:ModelCapabilities``. Element layout follows the reference engine
(``work/issue-group-28-evidence/p2p3-reference/answers/csdl.pretty.xml``);
statistics are left out, since they would need a source query per Discover.
"""
from __future__ import annotations

import re

from src.dax.mdschema import _xe
from src.dax.tabular_model import CONFIG, TabularModel

_TYPES = CONFIG["types"]
_EDM_NS = "http://schemas.microsoft.com/ado/2008/09/edm"
_ANNOTATION_NS = "http://schemas.microsoft.com/ado/2009/02/edm/annotation"
_BI_NS = "http://schemas.microsoft.com/sqlbi/2010/10/edm/extensions"
_NOT_IDENTIFIER = re.compile(r"[^0-9A-Za-z_]")


class _Names:
    """CSDL identifiers, unique within one entity and never the entity's name."""

    def __init__(self, reserved: str) -> None:
        self._used = {reserved.lower()}

    def take(self, text: str) -> str:
        base = _NOT_IDENTIFIER.sub("_", text) or "_"
        if base[0].isdigit():
            base = f"_{base}"
        name, n = base, 1
        while name.lower() in self._used:
            n += 1
            name = f"{base}{n}"
        self._used.add(name.lower())
        return name


def _labels(name: str, caption: str, reference: str, hidden: bool, extra: str = "") -> str:
    """``Caption``/``Hidden``/``ReferenceName`` attributes the reference emits
    only when they differ from the identifier or are set."""
    attrs = ""
    if caption != name:
        attrs += f' Caption="{_xe(caption)}"'
    if hidden:
        attrs += ' Hidden="true"'
    if reference != name:
        attrs += f' ReferenceName="{_xe(reference)}"'
    return attrs + extra


def _documentation(description: str) -> str:
    return f"<Documentation><Summary>{_xe(description)}</Summary></Documentation>" if description else ""


def _edm_type(type_key: str, key: bool = False) -> str:
    edm = _TYPES[type_key]["csdl"]
    attrs = f'Type="{edm}"'
    if edm == "String":
        attrs += ' MaxLength="Max" Unicode="true" FixedLength="false"'
    if key:
        attrs += ' Nullable="false"'
    return attrs


def _capabilities() -> str:
    def _elements(values: dict[str, str]) -> str:
        return "".join(f"<bi:{k}>{_xe(v)}</bi:{k}>" for k, v in values.items())

    return (
        "<bi:ModelCapabilities>"
        + _elements(CONFIG["model_capabilities"])
        + "<bi:DAXFunctions>" + _elements(CONFIG["dax_functions"]) + "</bi:DAXFunctions>"
        + "</bi:ModelCapabilities>"
    )


def csdl_document(model: TabularModel) -> str:
    """The CSDL text Power BI reads the model's fields from."""
    namespace = CONFIG["csdl_namespace"]
    entity = _NOT_IDENTIFIER.sub("_", model.table_name) or "Model"
    names = _Names(entity)
    by_column: dict[int, str] = {}

    properties: list[str] = []
    key_name = ""
    for col in model.columns:
        ident = names.take(col.reference_name)
        by_column[col.id] = ident
        if col.row_number:
            key_name = ident
            properties.append(
                f'<Property Name="{ident}" Type="Int64" Nullable="false">'
                f'<bi:Property{_labels(ident, col.caption, col.name, True)}'
                ' Contents="RowNumber" Stability="RowNumber"/></Property>'
            )
            continue
        # Dimensions are attributes, never summed by the client (implicit
        # measures would be DAX the model does not define).
        aggregate = ' DefaultAggregateFunction="None"' if col.type in ("int64", "double") else ""
        properties.append(
            f'<Property Name="{ident}" {_edm_type(col.type)}>'
            f"{_documentation(col.description)}"
            f"<bi:Property{_labels(ident, col.caption, col.reference_name, col.hidden, aggregate)}/>"
            "</Property>"
        )

    folders: dict[str, list[str]] = {}
    for col in model.columns:
        if col.folder and not col.row_number:
            folders.setdefault(col.folder, []).append(f'<bi:PropertyRef Name="{by_column[col.id]}"/>')
    for m in model.measures:
        ident = names.take(m.name)
        fmt = f' FormatString="{_xe(m.format_string)}"' if m.format_string else ""
        properties.append(
            f'<Property Name="{ident}" {_edm_type(m.type)}>'
            f"{_documentation(m.description)}"
            f"<bi:Measure{_labels(ident, m.caption, m.name, m.hidden, fmt)}>"
            "<bi:ContainsDetailRows>false</bi:ContainsDetailRows></bi:Measure>"
            "</Property>"
        )
        if m.folder:
            folders.setdefault(m.folder, []).append(f'<bi:PropertyRef Name="{ident}"/>')

    annotations = ""
    for h in model.hierarchies:
        ident = names.take(h.name)
        annotations += f'<bi:Hierarchy Name="{ident}"{_labels(ident, h.caption, h.name, h.hidden)}>'
        if h.description:
            annotations += f"<bi:Documentation><bi:Summary>{_xe(h.description)}</bi:Summary></bi:Documentation>"
        level_names = _Names("")  # unique within the hierarchy only
        for lv in h.levels:
            level = level_names.take(lv.name)
            annotations += (
                f'<bi:Level Name="{level}"{_labels(level, lv.name, lv.name, False)}><bi:Source>'
                f'<bi:PropertyRef Name="{by_column[lv.column_id]}"/>'
                "</bi:Source></bi:Level>"
            )
        annotations += "</bi:Hierarchy>"
        if h.folder:
            folders.setdefault(h.folder, []).append(f'<bi:HierarchyRef Name="{ident}"/>')
    if folders:
        annotations += "<bi:DisplayFolders>" + "".join(
            f'<bi:DisplayFolder Name="{_xe(name)}">'
            + "".join(refs)
            + "</bi:DisplayFolder>"
            for name, refs in folders.items()
        ) + "</bi:DisplayFolders>"

    table_labels = _labels(entity, model.table_name, model.table_name, False)
    return (
        f'<Schema xmlns="{_EDM_NS}" xmlns:edm_annotation="{_ANNOTATION_NS}" '
        f'xmlns:bi="{_BI_NS}" bi:Version="2.0" Namespace="{namespace}">'
        f'<EntityContainer Name="{namespace}">'
        f'<EntitySet Name="{entity}" EntityType="{namespace}.{entity}">'
        f"<bi:EntitySet{table_labels}/></EntitySet>"
        f'<bi:EntityContainer Caption="{_xe(model.table_name)}" '
        f'Culture="{CONFIG["culture"]}">'
        '<bi:CompareOptions IgnoreCase="true"/>'
        f"{_capabilities()}</bi:EntityContainer>"
        "</EntityContainer>"
        f'<EntityType Name="{entity}"><Key><PropertyRef Name="{key_name}"/></Key>'
        + "".join(properties)
        + f"<bi:EntityType>{annotations}</bi:EntityType>"
        "</EntityType></Schema>"
    )
