"""Tabular description of one governed model for Power BI (Bug-10554).

Power BI's Analysis Services connector reads a model as tables of typed
columns with measures and hierarchies inside them. A Tessallite model is one
governed surface whose joins the query router resolves, so it is described as
ONE table named after the model (owner ruling, answer 10 in
``docs/questions/questions_group-28-integrations.md``): every dimension is a
column, measures and hierarchies sit in that table, and there are no
relationships.

The caller passes the persona-filtered metadata the Discover and DMV handlers
already bind (rule 4); this module only shapes it. One ``TabularModel`` feeds
the CSDL document (``tabular_csdl``), the ``$SYSTEM.TMSCHEMA_*`` rowsets and
the DAX answer, so object ids, names and types agree across all three.
Column lists and types follow the Analysis Services engine shipped with Power
BI Desktop (``tabular_model_config.json``).
"""
from __future__ import annotations

import base64
import json
import math
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlglot import exp

from shared.schemas.measure_formats import format_token_to_mdx
from shared.semantic.hierarchy_resolver import resolve_hierarchy_dimension_map
from shared.type_family import parse_scalar_type
from src.dax.mdschema import _build_rowset_xml, _effective_hidden, _meta_modified
from src.dax.xmla_types import (
    MEASURE_DATA_TYPE_CURRENCY, ExactIntegerMember, currency_value, measure_data_type, scalar_type_to_xsd,
)

CONFIG: dict[str, Any] = json.loads(
    (Path(__file__).parent / "tabular_model_config.json").read_text(encoding="utf-8")
)
_TYPES: dict[str, dict[str, Any]] = CONFIG["types"]
_XSD_TO_TABULAR: dict[str, str] = CONFIG["xsd_to_tabular"]

# TOM enumerations (MS-SSAS-T): ColumnType, AggregateFunction, ObjectState,
# PartitionSourceType and ModeType.
_COLUMN_TYPE_DATA = "1"
_COLUMN_TYPE_ROW_NUMBER = "3"
_SUMMARIZE_NONE = "2"
_STATE_READY = "1"
_PARTITION_SOURCE_QUERY = "1"
_MODE_DIRECT_QUERY = "1"
_DATA_VIEW_DEFAULT = "3"

_WIDE_INTEGERS = frozenset({
    exp.DType.UBIGINT, exp.DType.INT128, exp.DType.UINT128,
    exp.DType.INT256, exp.DType.UINT256,
})


@lru_cache(maxsize=512)
def tabular_type(data_type: str | None) -> str:
    """Tabular type key of a source data type, using the XMLA scalar rule."""
    parsed = parse_scalar_type(data_type)
    if parsed is None:
        return "string"
    if parsed.this in {exp.DType.BINARY, exp.DType.VARBINARY}:
        return "binary"
    # Tabular has one whole-number type. Execute checks its signed range
    # before returning cells, including for wider source declarations.
    if parsed.this in _WIDE_INTEGERS:
        return "int64"
    xsd = scalar_type_to_xsd(parsed.this)
    if xsd == "decimal" and parsed.expressions:
        # A precision-only decimal defaults to scale zero. Negative scales
        # also describe whole numbers, rounded to tens, hundreds and so on.
        if len(parsed.expressions) == 1:
            return "int64"
        # Read the value of the parameter so unary negation keeps its sign.
        scale = parsed.expressions[1].this
        if scale.is_int and scale.to_py() <= 0:
            return "int64"
    return _XSD_TO_TABULAR.get(xsd, "string")


def _exact_numeric_member(data_type: str | None) -> bool:
    parsed = parse_scalar_type(data_type)
    return parsed is not None and (
        parsed.this in _WIDE_INTEGERS or scalar_type_to_xsd(parsed.this) == "decimal"
    )


def tabular_measure_type(measure: dict[str, Any], aggregation: str | None = None) -> str:
    return {"130": "string", "20": "int64", MEASURE_DATA_TYPE_CURRENCY: "currency"}.get(
        measure_data_type(measure, aggregation=aggregation), "double",
    )


@dataclass
class TabularColumn:
    id: int
    name: str
    caption: str
    type: str
    description: str = ""
    folder: str = ""
    hidden: bool = False
    row_number: bool = False
    exact_numeric_member: bool = False
    alias: str | None = None

    @property
    def reference_name(self) -> str:
        return self.alias or self.name


@dataclass
class TabularMeasure:
    id: int
    name: str
    caption: str
    type: str
    description: str = ""
    folder: str = ""
    hidden: bool = False
    format_string: str = ""
    expression: str = ""


@dataclass
class TabularLevel:
    id: int
    ordinal: int
    name: str
    column_id: int


@dataclass
class TabularHierarchy:
    id: int
    name: str
    caption: str
    source_name: str
    description: str = ""
    folder: str = ""
    hidden: bool = False
    levels: list[TabularLevel] = field(default_factory=list)


@dataclass
class TabularModel:
    table_name: str
    columns: list[TabularColumn]
    measures: list[TabularMeasure]
    hierarchies: list[TabularHierarchy]

    MODEL_ID = 1
    TABLE_ID = 2
    PARTITION_ID = 3

    def column(self, name: str) -> TabularColumn | None:
        for col in self.columns:
            if col.name == name and not col.row_number:
                return col
        return None

    def measure(self, name: str) -> TabularMeasure | None:
        for m in self.measures:
            if m.name == name:
                return m
        return None


def build_tabular_model(
    table_name: str,
    measures: list[dict[str, Any]],
    dimensions: list[dict[str, Any]],
    hierarchy_defs: list[dict[str, Any]] | None = None,
) -> TabularModel:
    """Shape persona-filtered metadata as one table (ids are stable ordinals)."""
    next_id = iter(range(10, 1_000_000))
    columns = [TabularColumn(
        id=next(next_id), name=CONFIG["row_number_column"],
        caption=CONFIG["row_number_column"], type="int64", hidden=True,
        row_number=True,
    )]
    by_name: dict[str, TabularColumn] = {}
    for d in dimensions:
        name = str(d.get("name") or "").strip()
        if not name:
            continue
        by_name[name] = TabularColumn(
            id=next(next_id), name=name,
            caption=str(d.get("display_name") or name),
            type=tabular_type(d.get("data_type")),
            description=str(d.get("effective_description") or d.get("description") or ""),
            folder=str(d.get("display_folder") or ""),
            hidden=_effective_hidden(d),
            exact_numeric_member=_exact_numeric_member(d.get("data_type")),
        )
        columns.append(by_name[name])

    hierarchies: list[TabularHierarchy] = []
    _names, level_dims, _defaults = resolve_hierarchy_dimension_map(
        dimensions, hierarchy_defs or [],
    )
    for h in hierarchy_defs or []:
        hname = str(h.get("name") or "").strip()
        if not hname:
            continue
        hierarchy = TabularHierarchy(
            id=next(next_id), name=hname,
            caption=str(h.get("display_name") or hname),
            source_name=hname,
            description=str(h.get("description") or ""),
            folder=str(h.get("display_folder") or ""),
            hidden=bool(h.get("is_hidden")),
        )
        levels = sorted(h.get("levels") or [], key=lambda lv: int(lv.get("ordinal", 0) or 0))
        for ordinal, lvl in enumerate(levels):
            lname = str(lvl.get("name") or "").strip()
            column_name = level_dims.get(hname.lower(), {}).get(lname.lower())
            if not lname or not column_name:
                continue
            column = by_name.get(column_name)
            if column is None:
                # A level keyed by no dimension of its own (a virtual level) is
                # a column the hierarchy shows; the field list shows it there.
                column = TabularColumn(
                    id=next(next_id), name=column_name, caption=lname,
                    type=tabular_type(lvl.get("data_type")), hidden=True,
                    exact_numeric_member=_exact_numeric_member(lvl.get("data_type")),
                )
                columns.append(column)
                by_name[column_name] = column
            hierarchy.levels.append(TabularLevel(
                id=next(next_id), ordinal=ordinal, name=lname, column_id=column.id,
            ))
        if hierarchy.levels:
            hierarchies.append(hierarchy)

    tab_measures: list[TabularMeasure] = []
    for m in measures:
        name = str(m.get("name") or "").strip()
        if not name:
            continue
        tab_measures.append(TabularMeasure(
            id=next(next_id), name=name,
            caption=str(m.get("display_name") or name),
            type=tabular_measure_type(m),
            description=str(m.get("effective_description") or m.get("description") or ""),
            folder=str(m.get("display_folder") or ""),
            hidden=bool(m.get("is_hidden")),
            format_string=format_token_to_mdx(m.get("format"), m.get("display_currency")) or "",
            expression=str(m.get("expression") or ""),
        ))

    # Reserve existing names before allocating aliases for Tabular fields
    # that share a name across model namespaces.
    column_names = {column.name.casefold() for column in columns}
    measure_names = {measure.name.casefold() for measure in tab_measures}
    reserved = column_names | measure_names | {h.name.casefold() for h in hierarchies}
    reserved.add(table_name.casefold())

    def reserve_alias(name: str, kind: str) -> str:
        alias = f"{name} ({kind})"
        number = 1
        while alias.casefold() in reserved:
            number += 1
            alias = f"{name} ({kind} {number})"
        reserved.add(alias.casefold())
        return alias

    for column in columns:
        if not column.row_number and column.name.casefold() in measure_names:
            column.alias = reserve_alias(column.name, "Column")
            column.caption += column.alias[len(column.name):]
    for hierarchy in hierarchies:
        if hierarchy.name.casefold() not in column_names:
            continue
        hierarchy.name = reserve_alias(hierarchy.source_name, "Hierarchy")
        hierarchy.caption += hierarchy.name[len(hierarchy.source_name):]
    return TabularModel(table_name, columns, tab_measures, hierarchies)


# ---------------------------------------------------------------------------
# $SYSTEM.TMSCHEMA_* rowsets
# ---------------------------------------------------------------------------

def _bool(value: bool) -> str:
    return "true" if value else "false"


def tmschema_rowset(
    model: TabularModel, table: str,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """``(col_defs, rows)`` of one TMSCHEMA DMV, in the reference column layout.

    A TMSCHEMA table this model has no objects for (relationships, roles,
    perspectives, or one the reference did not list) is an empty rowset.
    """
    tbl = (table or "").upper()
    col_defs = CONFIG["tmschema_columns"].get(tbl) or [{"name": "ID", "type": "unsignedLong"}]
    builder = _TMSCHEMA_ROWS.get(tbl)
    return col_defs, builder(model, _meta_modified()) if builder else []


def _model_rows(model: TabularModel, now: str) -> list[dict[str, str]]:
    return [{
        "ID": str(model.MODEL_ID), "Name": CONFIG["model_name"],
        "Culture": CONFIG["culture"], "DefaultMode": _MODE_DIRECT_QUERY,
        "DefaultDataView": "0", "Version": "1", "ModifiedTime": now,
        "StructureModifiedTime": now, "DefaultPowerBIDataSourceVersion": "0",
        "ForceUniqueNames": "false",
        # Dimensions are attributes: Power BI must not invent SUM(column)
        # measures the model does not define.
        "DiscourageImplicitMeasures": "true",
        "DataSourceVariablesOverrideBehavior": "0",
        "DataSourceDefaultMaxConnections": "10",
    }]


def _table_rows(model: TabularModel, now: str) -> list[dict[str, str]]:
    return [{
        "ID": str(model.TABLE_ID), "ModelID": str(model.MODEL_ID),
        "Name": model.table_name, "IsHidden": "false", "ModifiedTime": now,
        "StructureModifiedTime": now, "SystemFlags": "0",
        "ShowAsVariationsOnly": "false", "IsPrivate": "false",
        "AlternateSourcePrecedence": "0", "ExcludeFromModelRefresh": "false",
    }]


def _column_rows(model: TabularModel, now: str) -> list[dict[str, str]]:
    rows = []
    for col in model.columns:
        tom = str(_TYPES[col.type]["tom"])
        row = {
            "ID": str(col.id), "TableID": str(model.TABLE_ID),
            "ExplicitName": col.reference_name, "ExplicitDataType": tom,
            "InferredDataType": tom, "Description": col.description,
            "IsHidden": _bool(col.hidden), "State": _STATE_READY,
            "IsUnique": _bool(col.row_number), "IsKey": _bool(col.row_number),
            "IsNullable": _bool(not col.row_number), "Alignment": "1",
            "TableDetailPosition": "-1", "IsDefaultLabel": "false",
            "IsDefaultImage": "false", "SummarizeBy": _SUMMARIZE_NONE,
            "Type": _COLUMN_TYPE_ROW_NUMBER if col.row_number else _COLUMN_TYPE_DATA,
            "IsAvailableInMDX": "true", "ModifiedTime": now,
            "StructureModifiedTime": now, "SystemFlags": "0",
            "KeepUniqueRows": "false", "DisplayOrdinal": "0",
            "DisplayFolder": col.folder, "EncodingHint": "0",
        }
        if not col.row_number:
            row["InferredName"] = col.reference_name
            row["SourceColumn"] = col.name
        rows.append(row)
    return rows


def _measure_rows(model: TabularModel, now: str) -> list[dict[str, str]]:
    return [{
        "ID": str(m.id), "TableID": str(model.TABLE_ID), "Name": m.name,
        "Description": m.description, "DataType": str(_TYPES[m.type]["tom"]),
        "Expression": m.expression, "FormatString": m.format_string,
        "IsHidden": _bool(m.hidden), "State": _STATE_READY, "ModifiedTime": now,
        "StructureModifiedTime": now, "IsSimpleMeasure": "false",
        "DisplayFolder": m.folder,
    } for m in model.measures]


def _hierarchy_rows(model: TabularModel, now: str) -> list[dict[str, str]]:
    return [{
        "ID": str(h.id), "TableID": str(model.TABLE_ID), "Name": h.name,
        "Description": h.description, "IsHidden": _bool(h.hidden),
        "State": _STATE_READY, "ModifiedTime": now, "StructureModifiedTime": now,
        "RefreshedTime": now, "DisplayFolder": h.folder, "HideMembers": "0",
    } for h in model.hierarchies]


def _level_rows(model: TabularModel, now: str) -> list[dict[str, str]]:
    return [{
        "ID": str(lv.id), "HierarchyID": str(h.id), "Ordinal": str(lv.ordinal),
        "Name": lv.name, "ColumnID": str(lv.column_id), "ModifiedTime": now,
    } for h in model.hierarchies for lv in h.levels]


def _partition_rows(model: TabularModel, now: str) -> list[dict[str, str]]:
    return [{
        "ID": str(model.PARTITION_ID), "TableID": str(model.TABLE_ID),
        "Name": model.table_name, "State": _STATE_READY,
        "Type": _PARTITION_SOURCE_QUERY, "Mode": _MODE_DIRECT_QUERY,
        "DataView": _DATA_VIEW_DEFAULT, "ModifiedTime": now, "RefreshedTime": now,
        "SystemFlags": "0", "RetainDataTillForceCalculate": "false",
        "RangeGranularity": "-1",
    }]


_TMSCHEMA_ROWS = {
    "TMSCHEMA_MODEL": _model_rows,
    "TMSCHEMA_TABLES": _table_rows,
    "TMSCHEMA_COLUMNS": _column_rows,
    "TMSCHEMA_MEASURES": _measure_rows,
    "TMSCHEMA_HIERARCHIES": _hierarchy_rows,
    "TMSCHEMA_LEVELS": _level_rows,
    "TMSCHEMA_PARTITIONS": _partition_rows,
}


# ---------------------------------------------------------------------------
# DAX answers
# ---------------------------------------------------------------------------

_XML_NAME_ESCAPE = re.compile(r"[xX][0-9a-fA-F]{4}(?:_|[0-9a-fA-F]{4}_)")
_XML_NAME_LETTERS = "".join(CONFIG["xml_name_letters"])
_XML_NAME_START = re.compile(f"[_{_XML_NAME_LETTERS}]")
_XML_NAME_CHAR = re.compile(f"[-._{_XML_NAME_LETTERS}{''.join(CONFIG['xml_name_continuation'])}]")


def xml_name(text: str) -> str:
    """XML element name of a rowset field, encoded as Analysis Services does.

    Use the character classes and escapes of XmlConvert.EncodeLocalName.
    An underscore that introduces a literal escape is escaped as well.
    """
    out: list[str] = []
    for i, ch in enumerate(text):
        allowed = _XML_NAME_START if i == 0 else _XML_NAME_CHAR
        if ord(ch) > 0xFFFF:
            out.append(f"_x{ord(ch):08X}_")
        elif not allowed.fullmatch(ch) or (ch == "_" and _XML_NAME_ESCAPE.match(text, i + 1)):
            out.append(f"_x{ord(ch):04X}_")
        else:
            out.append(ch)
    return "".join(out) or "_x0020_"


def binary_bytes(value: Any) -> bytes:
    """Read binary values from the router's hexadecimal JSON representation."""
    if isinstance(value, str):
        try:
            return bytes.fromhex(value)
        except ValueError:
            pass
    elif isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    raise ValueError("A DAX Binary cell requires hex-encoded bytes.")


def dax_cell(value: Any, type_key: str) -> str | None:
    """Wire text of one DAX answer cell; ``None`` for a blank (cell omitted)."""
    if value is None:
        return None
    if type_key == "currency":
        return format(currency_value(value), "f")
    if type_key == "binary":
        return base64.b64encode(binary_bytes(value)).decode("ascii")
    if type_key == "boolean":
        return "true" if value in (True, "true", "True", 1, "1", "t") else "false"
    if type_key == "datetime":
        from src.dax.cube_model import _normalize_cube_timestamp
        from src.dax.dax_measures import DaxDate

        clock = DaxDate.clock_datetime(str(value))
        if clock is not None:
            return clock.isoformat()
        text = _normalize_cube_timestamp(value, preserve_fraction=True)
        if not text:
            return None
        return text if "T" in text else f"{text}T00:00:00"
    if type_key in ("int64", "double") and isinstance(value, str) and not value.strip():
        return None
    if type_key == "int64":
        try:
            integer = Decimal(int(value) if isinstance(value, bool) else str(value))
        except InvalidOperation:
            raise ValueError("A DAX Int64 cell must contain a whole number.") from None
        if not integer.is_finite() or integer != integer.to_integral_value() \
                or not -(2 ** 63) <= integer < 2 ** 63:
            raise ValueError("A DAX Int64 cell must be a whole number within the signed 64-bit range.")
        return str(int(integer))
    if type_key == "double" and not isinstance(value, bool):
        # The router returns numbers as numbers or decimal text
        # ("249771252.030000000"); the declared type decides the spelling.
        try:
            number = float(value)
        except (TypeError, ValueError):
            return str(value)
        if isinstance(value, (Decimal, ExactIntegerMember)):
            # Exact member values must round-trip through the Double rowset.
            exact = Decimal(value)
            whole = exact == exact.to_integral_value()
            if not math.isfinite(number) or (
                (Decimal.from_float(number) if whole else Decimal(str(number))) != exact
            ):
                raise ValueError("This exact numeric member cannot be represented as a DAX Double.")
            if whole:
                return str(int(number))
        if not math.isfinite(number):
            # xsd:double spellings, as Analysis Services writes them.
            return "NaN" if math.isnan(number) else ("INF" if number > 0 else "-INF")
        if number.is_integer() and abs(number) < 1e15:
            return str(int(number))
        return repr(number)
    return str(value)


def dax_rowset(columns: list[tuple[str, str]], rows: list[dict[str, Any]]) -> str:
    """A DAX ``EVALUATE`` answer as Analysis Services returns it: a rowset of
    ``(sql:field, tabular type)`` columns (``Table[Column]`` for a model
    column, ``[Label]`` for a named expression), blank cells omitted."""
    encoded = [(xml_name(field), field, type_key) for field, type_key in columns]
    col_defs = [
        {"name": name, "field": field, "type": _TYPES[type_key]["xsd"]}
        for name, field, type_key in encoded
    ]
    body_rows = [
        {name: dax_cell(row.get(field), type_key) for name, field, type_key in encoded}
        for row in rows
    ]
    return _build_rowset_xml(col_defs, body_rows)

