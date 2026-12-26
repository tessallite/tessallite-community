"""Canonical data-type families across all source connectors.

Source connectors spell their column types differently:

- PostgreSQL / Redshift: ``integer``, ``numeric``, ``timestamp without time zone``,
  ``character varying``, ``boolean``
- BigQuery: ``int64``, ``float64``, ``numeric``, ``string``, ``datetime``, ``bool``
- Snowflake: ``number``, ``float``, ``timestamp_ntz``, ``text``, ``boolean``
- SQL Server: ``int``, ``decimal``, ``datetime``, ``nvarchar``, ``bit``
- Spark / Hive: ``double``, ``bigint``, ``string``, ``timestamp``, ``boolean``

The auto-classify profiling heuristics must reason about a *family*
(``numeric`` / ``datetime`` / ``boolean`` / ``text``), not a connector-native
spelling, or measures and time dimensions are silently lost on every connector
but PostgreSQL (review finding F-014-02).

The profiling heuristic is connector-agnostic. Protocol consumers also need
exact scalar declarations, including the connector context where names collide.
"""

from __future__ import annotations

import json
import re
from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from sqlglot import exp
from sqlglot.errors import ParseError

from shared.schemas.connection_type import normalize_connection_type


_BIGQUERY_INTEGERS = frozenset({
    "int64", "int", "smallint", "integer", "bigint", "tinyint", "byteint",
})
_SNOWFLAKE_INTEGERS = _BIGQUERY_INTEGERS - {"int64"}


def is_money_type(data_type: str | None) -> bool:
    """Whether the native declaration identifies a money type."""
    return (data_type or "").strip().casefold() in {"money", "smallmoney"}


def source_table_connectors(snapshot: dict, connection_types: dict) -> dict[str, str | None]:
    """Connector by deployed table ID, using the project's connection types."""
    sources = {
        str(source["id"]): (
            connection_types.get(str(source.get("project_connection_id")))
            or source.get("source_type")
        )
        for source in snapshot.get("data_sources") or [] if source.get("id")
    }
    return {
        str(table["id"]): sources.get(str(table.get("source_id")))
        for table in snapshot.get("tables") or [] if table.get("id")
    }


@lru_cache(maxsize=512)
def resolve_source_scalar_type(data_type: str, connector: str | None) -> str:
    """Apply connector semantics to a persisted scalar declaration."""
    from shared.aggregate_type_mapping import numeric_column_shape

    connector = normalize_connection_type(connector.casefold() if connector else None)
    declaration = " ".join(data_type.casefold().split())
    if connector == "bigquery":
        if declaration in _BIGQUERY_INTEGERS:
            return "bigint"
        if declaration == "timestamp":
            return "timestamptz"
        if declaration == "bytes":
            return "bytea"
    elif connector == "snowflake" and declaration in _SNOWFLAKE_INTEGERS:
        return "numeric(38,0)"
    elif connector == "sqlserver" and declaration in {"timestamp", "rowversion"}:
        return "bytea"
    elif connector == "postgresql" and declaration == "bit":
        return "bit varying"
    if "(" in declaration:
        return data_type
    if not connector and declaration in {"bignumeric", "bigdecimal"}:
        connector = "bigquery"
    shape = numeric_column_shape(declaration, connector)
    if shape is None:
        return data_type
    if shape.native_range:
        # The 77th digit is partial. PostgreSQL metadata needs an integer
        # precision, so describe the smallest decimal that fits the full range.
        return f"numeric(77,{shape.scale})"
    if shape.precision is not None and shape.scale is not None:
        return f"numeric({shape.precision},{shape.scale})"
    if shape.width in (32, 64):
        return "real" if shape.width == 32 else "double precision"
    return data_type


@lru_cache(maxsize=1)
def _scalar_aliases() -> dict[str, str]:
    return json.loads((Path(__file__).parent / "schemas" / "scalar_type_aliases.json").read_text())


# SQLGlot's type parser accepts only unsigned parameters, but PostgreSQL
# decimal declarations may round to a negative scale.
_NEGATIVE_SCALE = re.compile(r"(?:numeric|decimal|dec)\s*\(\s*(\d+)\s*,\s*(-\d+)\s*\)")


def parse_scalar_type(data_type: str | None) -> exp.DataType | None:
    """Resolve a complete declaration for value formatting, without substring guesses."""
    declaration = " ".join(str(data_type or "text").casefold().split())
    base, separator, parameters = declaration.partition("(")
    alias = _scalar_aliases().get(base.strip())
    if alias:
        declaration = alias + (separator + parameters if separator else "")
    negative_scale = _NEGATIVE_SCALE.fullmatch(declaration)
    if negative_scale:
        precision, scale = negative_scale.groups()
        return exp.DataType(
            this=exp.DataType.Type.DECIMAL,
            expressions=[
                exp.DataTypeParam(this=exp.Literal.number(precision)),
                exp.DataTypeParam(this=exp.Literal.number(scale)),
            ],
        )
    try:
        parsed = exp.DataType.build(declaration)
    except (ParseError, ValueError):
        return None
    # PostgreSQL bit(n), including bit(1), is a bit string. SQL Server's
    # Boolean BIT has no length; discovery preserves the PostgreSQL length.
    if parsed.this == exp.DataType.Type.BIT and parsed.expressions:
        return exp.DataType.build("text")
    return parsed

# Canonical family names returned by ``type_family``.
NUMERIC = "numeric"
DATETIME = "datetime"
BOOLEAN = "boolean"
TEXT = "text"
OTHER = "other"


@lru_cache(maxsize=512)
def type_family(data_type: str | None) -> str:
    """Classify the complete outer declaration, never a nested element type."""
    if not data_type or not data_type.strip():
        return OTHER
    parsed = parse_scalar_type(data_type)
    if parsed is None:
        return OTHER
    kind = parsed.this
    if kind in (exp.DType.BOOLEAN, exp.DType.BIT):
        return BOOLEAN
    if kind in exp.DataType.NUMERIC_TYPES:
        return NUMERIC
    if kind in exp.DataType.TEMPORAL_TYPES:
        return DATETIME
    if kind in exp.DataType.TEXT_TYPES or kind in (exp.DType.UUID, exp.DType.BPCHAR):
        return TEXT
    return OTHER


def is_numeric(data_type: str | None) -> bool:
    return type_family(data_type) == NUMERIC


def is_datetime(data_type: str | None) -> bool:
    return type_family(data_type) == DATETIME


def is_boolean(data_type: str | None) -> bool:
    return type_family(data_type) == BOOLEAN


def is_text(data_type: str | None) -> bool:
    return type_family(data_type) == TEXT


@lru_cache(maxsize=512)
def temporal_kind(data_type: str | None) -> str | None:
    """Classify complete declarations, preserving BigQuery's DATETIME distinction."""
    from shared.connector_qualify import is_date_anchor_type

    declaration = " ".join((data_type or "").lower().split())
    match = re.fullmatch(r"(\w+)(?: *\( *\d+ *\))?( with(?:out)? time zone)?", declaration)
    if not match:
        return None
    token, zone = match.groups()
    if zone and token not in {"timestamp", "time"}:
        return None
    if token in {"time", "timetz"}:
        return "time"
    if token in {"date", "datetime"}:
        return token
    if is_date_anchor_type(_scalar_aliases().get(token, token)):
        return "timestamp"
    return None


def calendar_kind(data_type: str | None) -> str | None:
    """Clock times alone cannot anchor a calendar or a date truncation."""
    kind = temporal_kind(data_type)
    return None if kind == "time" else kind


@lru_cache(maxsize=512)
def scalar_family(data_type: str | None) -> str:
    """Use precise families for comparisons, where e.g. POINT is not an INT."""
    from shared.connector_qualify import is_text_type

    if not data_type or not data_type.strip():
        return OTHER
    kind = temporal_kind(data_type)
    if kind:
        return "time" if kind == "time" else DATETIME
    if is_text_type(data_type) and "[" not in data_type:
        return TEXT
    parsed = parse_scalar_type(data_type)
    if parsed is not None:
        if parsed.this in {exp.DType.BOOLEAN, exp.DType.BIT}:
            return BOOLEAN
        if parsed.this in exp.DataType.NUMERIC_TYPES:
            return NUMERIC
    return OTHER


class NamedQueryOutputType(StrEnum):
    STRING = "string"
    NUMBER = "number"
    BOOLEAN = "boolean"
    DATE = "date"
    TIMESTAMP = "timestamp"


def named_query_output_type(data_type: str | None) -> NamedQueryOutputType:
    """Best-effort manifest type. The refresh manifest owns physical types."""
    kind = temporal_kind(data_type)
    if kind == "date":
        return NamedQueryOutputType.DATE
    if kind:
        return NamedQueryOutputType.TIMESTAMP
    if str(data_type or "").split("(", 1)[0].strip().casefold() in {"currency", "percent"}:
        return NamedQueryOutputType.NUMBER
    family = scalar_family(data_type)
    if family == BOOLEAN:
        return NamedQueryOutputType.BOOLEAN
    if family == NUMERIC:
        return NamedQueryOutputType.NUMBER
    return NamedQueryOutputType.STRING
