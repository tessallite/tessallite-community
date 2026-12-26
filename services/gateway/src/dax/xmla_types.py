"""Shared XMLA scalar and measure wire types for metadata and cells."""
from __future__ import annotations

from decimal import Context, Decimal, InvalidOperation

from sqlglot import exp
from shared.semantic.measure_numeric_type import effective_measure_aggregation, measure_numeric_type
from shared.type_family import is_money_type, parse_scalar_type


def sql_type_to_xsd(data_type: str | None) -> str:
    """The XSD scalar for a declared SQL type; unknown declarations stay text."""
    parsed = parse_scalar_type(data_type)
    return scalar_type_to_xsd(parsed.this) if parsed is not None else "string"


def scalar_type_to_xsd(kind: exp.DType) -> str:
    """The XSD wire type of a parsed scalar declaration."""
    types = exp.DataType
    if kind == types.Type.BIT:
        return "boolean"
    if kind in types.INTEGER_TYPES:
        return "integer"
    if kind in types.FLOAT_TYPES:
        return "double"
    if kind in types.REAL_TYPES:
        return "decimal"
    if kind == types.Type.BOOLEAN:
        return "boolean"
    if kind in {
        # MSOLAP rowsets carry a SQL DATE as dateTime at midnight.
        types.Type.DATE,
        types.Type.DATETIME, types.Type.DATETIME64, types.Type.SMALLDATETIME,
        types.Type.TIMESTAMP, types.Type.TIMESTAMPTZ, types.Type.TIMESTAMPNTZ,
        types.Type.TIMESTAMPLTZ,
    }:
        return "dateTime"
    if kind in {types.Type.TIME, types.Type.TIMETZ}:
        return "time"
    return "string"


MEASURE_DATA_TYPE_BIGINT = "20"  # DBTYPE_I8
MEASURE_DATA_TYPE_CURRENCY = "6"  # DBTYPE_CY


class ExactIntegerMember(int):
    """A whole-number dimension key that must survive numeric promotion."""


def exact_member_priority(value: object) -> int:
    """Prefer exact carriers when equal values are reduced to one result."""
    if isinstance(value, ExactIntegerMember):
        return 2
    return int(isinstance(value, Decimal))


_MEASURE_WIRE_TYPE_TO_OLE_DB: dict[str, str] = {
    "string": "130",  # DBTYPE_WSTR
    "number": "5",    # DBTYPE_R8
    "bigint": MEASURE_DATA_TYPE_BIGINT,
    "currency": MEASURE_DATA_TYPE_CURRENCY,
}


_MEASURE_DATA_TYPE_DEFAULT = "5"


def measure_data_type(measure: dict, *, aggregation: str | None = None) -> str:
    """OLE DB DATA_TYPE code this measure's Execute cells actually carry."""
    declared = str(measure.get("xmla_data_type") or "").strip().lower()
    if declared and aggregation is None:
        return _MEASURE_WIRE_TYPE_TO_OLE_DB.get(declared, _MEASURE_DATA_TYPE_DEFAULT)
    agg = effective_measure_aggregation(measure, aggregation)
    input_type = measure.get("source_column_data_type") or measure.get("data_type")
    if agg in {"min", "max"} and input_type and sql_type_to_xsd(input_type) == "string":
        return _MEASURE_WIRE_TYPE_TO_OLE_DB["string"]
    return _MEASURE_WIRE_TYPE_TO_OLE_DB[measure_numeric_type(measure, aggregation=aggregation)]


def measure_rowset_type(measure: dict) -> dict[str, str]:
    """The common type, precision and scale of a measure in Discover rowsets."""
    code = measure_data_type(measure)
    fields = {"DATA_TYPE": code}
    if code == _MEASURE_DATA_TYPE_DEFAULT:
        fields.update(NUMERIC_PRECISION="16", NUMERIC_SCALE="-1")
    elif code == MEASURE_DATA_TYPE_CURRENCY:
        fields.update(NUMERIC_PRECISION="19", NUMERIC_SCALE="4")
    return fields


def dimension_data_type(declaration: str | None) -> str:
    """OLE DB type of a dimension column's declared scalar value."""
    if is_money_type(declaration):
        return MEASURE_DATA_TYPE_CURRENCY
    parsed = parse_scalar_type(declaration)
    if parsed is None:
        return "130"  # DBTYPE_WSTR
    kind = parsed.this
    types = exp.DType
    if kind == types.DATE:
        return "7"  # DBTYPE_DATE
    if kind in {types.BINARY, types.VARBINARY}:
        return "128"  # DBTYPE_BYTES
    if kind in {types.SMALLINT, types.INT}:
        return "2" if kind == types.SMALLINT else "3"
    return {
        "integer": MEASURE_DATA_TYPE_BIGINT,
        "decimal": "131",  # DBTYPE_NUMERIC
        "double": "5",
        "boolean": "11",
        "dateTime": "135",
        "time": "134",
    }.get(scalar_type_to_xsd(kind), "130")


def currency_value(value: object, *, rounding: str | None = None) -> Decimal:
    """Validate OLE DB Currency, optionally rounding a calculated result."""
    try:
        exact = Decimal(str(value))
        scaled = exact.quantize(Decimal("0.0001"), rounding=rounding, context=Context(prec=19))
        if (rounding is not None or scaled == exact) and (
            Decimal("-922337203685477.5808") <= scaled <= Decimal("922337203685477.5807")
        ):
            return scaled
    except (InvalidOperation, ValueError):
        pass
    raise ValueError("Currency cell value must fit a signed 64-bit number with four decimal places.")
