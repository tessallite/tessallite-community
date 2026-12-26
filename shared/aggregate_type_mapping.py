"""Cross-database column type mapping for aggregate materialization.

Uses sqlglot for dialect-aware type transpilation. When the source type
cannot be mapped, falls back to a safe default (TEXT for PostgreSQL,
STRING for BigQuery, STRING for Spark).
"""
from __future__ import annotations

import logging
import re
from decimal import Decimal
from typing import NamedTuple

import sqlglot

from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT

logger = logging.getLogger(__name__)

_SQLGLOT_DIALECT_MAP = CONNECTOR_TO_SQLGLOT_DIALECT

# Finest fractional-second precision supported by each source type. The same
# table supplies a storing connection's maximum when no source type is given.
_TEMPORAL_FRACTION_DIGITS: dict[str, dict[str, int]] = {
    "postgres": {"timestamp": 6, "timestamptz": 6, "time": 6, "timetz": 6},
    "redshift": {"timestamp": 6, "timestamptz": 6, "time": 6, "timetz": 6},
    "bigquery": {"timestamp": 6, "datetime": 6, "time": 6},
    "spark": {"timestamp": 6, "timestamp_ntz": 6},
    "snowflake": {
        "timestamp": 9, "timestamp_ntz": 9, "timestamp_ltz": 9,
        "timestamp_tz": 9, "timestampntz": 9, "timestampltz": 9,
        "timestamptz": 9, "time": 9,
    },
    "tsql": {
        "datetime2": 7, "datetimeoffset": 7, "time": 7,
        "datetime": 3, "smalldatetime": 0,
    },
}


def temporal_fractional_precision(dialect: str | None, data_type: str | None = None) -> int | None:
    """Declared fractional digits, or the source type's/target dialect's maximum."""
    types = _TEMPORAL_FRACTION_DIGITS.get(_SQLGLOT_DIALECT_MAP.get(dialect, dialect), {})
    if data_type is None:
        return max(types.values()) if types else None
    match = re.match(r"^\s*([a-z_][a-z_0-9]*)(?:\s*\(\s*(\d+)\s*\))?", data_type, re.I)
    if match is None or match[1].lower() not in types:
        return None
    return int(match[2]) if match[2] is not None else types[match[1].lower()]

_SAFE_FALLBACK: dict[str, str] = {
    "postgres": "TEXT",
    "bigquery": "STRING",
    "redshift": "VARCHAR(MAX)",
    "snowflake": "VARCHAR",
    "spark": "STRING",
    "tsql": "NVARCHAR(MAX)",
}

_AGG_RESULT_TYPE: dict[str, dict[str, str]] = {
    "postgres": {
        "sum": "NUMERIC",
        "avg": "DOUBLE PRECISION",
        "min": "NUMERIC",
        "max": "NUMERIC",
        "count": "BIGINT",
        "count_distinct": "BIGINT",
        "percentile": "DOUBLE PRECISION",
    },
    "bigquery": {
        # SUM/MIN/MAX never use these rows: aggregate_result_type resolves their
        # exact source-aware type first. "sum" is only the unknown-stat fallback.
        "sum": "FLOAT64",
        "avg": "FLOAT64",
        "min": "FLOAT64",
        "max": "FLOAT64",
        "count": "INT64",
        "count_distinct": "INT64",
        "percentile": "FLOAT64",
    },
    "redshift": {
        "sum": "NUMERIC",
        "avg": "DOUBLE PRECISION",
        "min": "NUMERIC",
        "max": "NUMERIC",
        "count": "BIGINT",
        "count_distinct": "BIGINT",
        "percentile": "DOUBLE PRECISION",
    },
    "snowflake": {
        "sum": "NUMBER",
        "avg": "FLOAT",
        "min": "NUMBER",
        "max": "NUMBER",
        "count": "NUMBER",
        "count_distinct": "NUMBER",
        "percentile": "FLOAT",
    },
    "spark": {
        "sum": "DOUBLE",
        "avg": "DOUBLE",
        "min": "DOUBLE",
        "max": "DOUBLE",
        "count": "BIGINT",
        "count_distinct": "BIGINT",
        "percentile": "DOUBLE",
    },
}

# Whole-number AVG arithmetic is separate from the type used to store an AVG
# column. It follows the governed source route: floating point where the
# database's own AVG of whole numbers is floating point; otherwise (None) exact
# decimal division, the PostgreSQL arithmetic the source route reproduces
# (constitution 1.12; Redshift's source rewrite widens integer AVG inputs).
_INTEGER_AVG_TYPE: dict[str, str | None] = {
    "bigquery": "FLOAT64",
    "spark": "DOUBLE",
}


def integer_avg_type(target_dialect: str) -> str | None:
    """The floating type of a whole-number AVG on ``target_dialect``, or None for exact division."""
    return _INTEGER_AVG_TYPE.get(_SQLGLOT_DIALECT_MAP.get(target_dialect, target_dialect))


#: Bug-12452: schema discovery records ``information_schema.columns.data_type``,
#: the type family without its length (``character`` for ``char(2)``). Written
#: back as a column type an unsized spelling means length 1 (``char``, T-SQL
#: ``varchar``) or 256 (Redshift ``varchar``) and truncates longer values, so an
#: unsized character family is read as unbounded text. A fixed-width family on
#: a PostgreSQL target is ``bpchar`` (unbounded, trailing blanks insignificant),
#: so an equality filter matches as on the ``char(n)`` source (review D-6).
_UNSIZED_VARYING = frozenset({"character varying", "varchar", "nvarchar", "national character varying"})
_UNSIZED_FIXED = frozenset({"character", "char", "nchar", "bpchar"})


def _unsized(source_type: str, target: str) -> str:
    family = " ".join(source_type.lower().split())
    if family in _UNSIZED_FIXED:
        return "bpchar" if target == "postgres" else "text"
    if family in _UNSIZED_VARYING:
        return "text"
    return source_type


def map_column_type(
    source_type: str,
    source_dialect: str,
    target_dialect: str,
) -> str:
    """Transpile a source column type to the target dialect using sqlglot.

    Falls back to the target dialect's safe default if transpilation fails.
    """
    src = _SQLGLOT_DIALECT_MAP.get(source_dialect, source_dialect)
    tgt = _SQLGLOT_DIALECT_MAP.get(target_dialect, target_dialect)
    source_type = _unsized(source_type, tgt)
    if src == "tsql" and tgt != "tsql":
        shape = _SQLSERVER_MONEY_SHAPES.get(source_type.strip().lower())
        if shape:
            source_type = f"DECIMAL({shape[0]}, {shape[1]})"

    # Bug-12512: SQL Server's VARCHAR(MAX) loses non-ASCII grain values when
    # the target collation/code page cannot represent them. PostgreSQL's
    # unbounded text families use the Unicode-safe target type.
    if tgt == "tsql" and source_type.strip().lower() == "text":
        return "NVARCHAR(MAX)"

    temporal_precision = temporal_fractional_precision(source_dialect, source_type)
    target_fractional_capacity = temporal_fractional_precision(target_dialect)
    if src == tgt and temporal_precision is not None and target_fractional_capacity and target_fractional_capacity > 6:
        # Copies use the source's coarser declaration or microseconds, never
        # the source database's wider default (Snowflake 9, SQL Server 7).
        data_type = sqlglot.exp.DataType.build(source_type, dialect=src)
        if data_type.this in {
            sqlglot.exp.DataType.Type.DATETIME,
            sqlglot.exp.DataType.Type.SMALLDATETIME,
        }:
            data_type.set("this", sqlglot.exp.DataType.Type.TIMESTAMPNTZ)
        data_type.set("expressions", [sqlglot.exp.DataTypeParam(
            this=sqlglot.exp.Literal.number(min(temporal_precision, 6)),
        )])
        return data_type.sql(dialect=tgt)

    if src == tgt:
        if tgt == "redshift":
            try:
                data_type = sqlglot.exp.DataType.build(source_type, dialect=src)
            except Exception:
                return source_type
            if (
                data_type.this in sqlglot.exp.DataType.REAL_TYPES
                and data_type.this != sqlglot.exp.DataType.Type.MONEY
                and not data_type.expressions
            ):
                kind = source_numeric_kind(source_type, source_dialect)
                if kind and kind[0] == "exact":
                    return _exact_decimal(tgt, kind[1])
        return source_type

    try:
        data_type = sqlglot.exp.DataType.build(source_type, dialect=src)
    except Exception as exc:
        logger.debug("Type mapping failed: %s (%s->%s): %s", source_type, src, tgt, exc)
        return _SAFE_FALLBACK.get(tgt, "TEXT")

    # Source dialects parse some temporal names into vendor-specific types.
    # Render explicit zone kinds so target types retain their zone meaning.
    temporal_kind = data_type.this
    if temporal_kind in {sqlglot.exp.DataType.Type.TIMESTAMPLTZ, sqlglot.exp.DataType.Type.TIMESTAMPTZ}:
        data_type.set("this", sqlglot.exp.DataType.Type.TIMESTAMPTZ)
    elif temporal_kind in {
        sqlglot.exp.DataType.Type.TIMESTAMPNTZ,
        sqlglot.exp.DataType.Type.DATETIME,
        sqlglot.exp.DataType.Type.DATETIME2,
        sqlglot.exp.DataType.Type.SMALLDATETIME,
        sqlglot.exp.DataType.Type.TIMESTAMP,
    }:
        # Explicit no-zone kind: a plain TIMESTAMP target can mean an instant
        # (Spark, Databricks, Snowflake under TIMESTAMP_TYPE_MAPPING). Snowflake
        # discovery (DESCRIBE TABLE) reports the resolved NTZ/LTZ/TZ variant.
        data_type.set("this", sqlglot.exp.DataType.Type.TIMESTAMPNTZ)

    if temporal_precision is not None:
        # A target whose native maximum is six needs no parameter; BigQuery
        # does not accept one, while PostgreSQL and Redshift already store six.
        data_type.set("expressions", [sqlglot.exp.DataTypeParam(
            this=sqlglot.exp.Literal.number(min(temporal_precision, 6)),
        )] if target_fractional_capacity and target_fractional_capacity > 6 else [])

    # BigQuery INTEGER is an INT64 even when discovery reports the alias
    # "INTEGER". SQLGlot parses that spelling as a generic INT, which would
    # narrow a PostgreSQL aggregate grain to 32 bits.
    if src == "bigquery" and data_type.this in sqlglot.exp.DataType.INTEGER_TYPES:
        data_type = sqlglot.exp.DataType.build("INT64", dialect=src)

    if (
        data_type.this in sqlglot.exp.DataType.REAL_TYPES
        and data_type.this != sqlglot.exp.DataType.Type.MONEY
        and not data_type.expressions
    ):
        kind = source_numeric_kind(source_type, source_dialect)
        if kind and kind[0] == "exact":
            return _exact_decimal(tgt, kind[1], numeric_column_shape(source_type, source_dialect))

    fitted = fit_exact_decimal(data_type, tgt)
    if data_type.this in sqlglot.exp.DataType.REAL_TYPES and data_type.expressions:
        source_params = [int(p.name) for p in data_type.expressions]
        fitted_params = [int(p.name) for p in fitted.expressions]
        source_scale = source_params[1] if len(source_params) > 1 else 0
        fitted_scale = fitted_params[1] if len(fitted_params) > 1 else 0
        if fitted_scale < source_scale:
            raise ValueError(
                f"Target {target_dialect!r} cannot preserve decimal grain type {source_type!r}"
            )
    # Render the DataType itself. CAST generation can erase decimal parameters
    # on BigQuery, merging distinct grain keys beyond its default scale9.
    try:
        return fitted.sql(dialect=tgt)
    except Exception as exc:
        logger.debug("Type rendering failed: %s (%s->%s): %s", source_type, src, tgt, exc)
        return _SAFE_FALLBACK.get(tgt, "TEXT")


# Bug-10329: sum/min/max keep the exactness of the source column. The fixed
# types above lost it on cross-database builds (Snowflake NUMBER / Redshift
# NUMERIC hold no fraction; BigQuery FLOAT64 / Spark DOUBLE are approximate).
_EXACT_STATS = frozenset({"sum", "min", "max"})
#: Scale of a bare DECIMAL/NUMERIC in each source dialect (PostgreSQL's is
#: unbounded; 9 is BigQuery's NUMERIC scale and the fallback).
_BARE_DECIMAL_SCALE = {"snowflake": 0, "redshift": 0, "spark": 0, "databricks": 0, "tsql": 0}


#: Value ranges of whole-number types by sqlglot type name; unlisted types stay unknown.
_INTEGER_RANGES = {
    "TINYINT": (-(2**7), 2**7 - 1),
    "UTINYINT": (0, 2**8 - 1),
    "SMALLINT": (-(2**15), 2**15 - 1),
    "USMALLINT": (0, 2**16 - 1),
    "INT": (-(2**31), 2**31 - 1),
    "UINT": (0, 2**32 - 1),
    "BIGINT": (-(2**63), 2**63 - 1),
    "UBIGINT": (0, 2**64 - 1),
}


class NumericColumnShape(NamedTuple):
    kind: str
    precision: int | None = None
    scale: int | None = None
    width: int | None = None
    native_range: bool = False
    int_range: tuple[int, int] | None = None


# Bare types whose native shape is fixed by the dialect. A bare
# Snowflake/SQL Server decimal does not prove its declared parameters, so
# those spellings are deliberately absent. BigQuery's native BIGNUMERIC has a
# partial 39th integral digit; BIGNUMERIC(p,s) obeys its declared integral limit.
_BARE_NUMERIC_SHAPES = {
    ("bigquery", "numeric"): NumericColumnShape("exact", 38, 9),
    ("bigquery", "decimal"): NumericColumnShape("exact", 38, 9),
    ("bigquery", "bignumeric"): NumericColumnShape("exact", scale=38, native_range=True),
    ("bigquery", "bigdecimal"): NumericColumnShape("exact", scale=38, native_range=True),
    ("bigquery", "float"): NumericColumnShape("float", width=64),
    ("bigquery", "float64"): NumericColumnShape("float", width=64),
    ("postgres", "real"): NumericColumnShape("float", width=32),
    ("postgres", "float4"): NumericColumnShape("float", width=32),
    ("postgres", "float"): NumericColumnShape("float", width=64),
    ("postgres", "float8"): NumericColumnShape("float", width=64),
    ("postgres", "double precision"): NumericColumnShape("float", width=64),
    ("redshift", "real"): NumericColumnShape("float", width=32),
    ("redshift", "float4"): NumericColumnShape("float", width=32),
    ("redshift", "float"): NumericColumnShape("float", width=64),
    ("redshift", "float8"): NumericColumnShape("float", width=64),
    ("redshift", "double precision"): NumericColumnShape("float", width=64),
    ("snowflake", "real"): NumericColumnShape("float", width=64),
    ("snowflake", "float"): NumericColumnShape("float", width=64),
    ("snowflake", "float4"): NumericColumnShape("float", width=64),
    ("snowflake", "float8"): NumericColumnShape("float", width=64),
    ("snowflake", "double"): NumericColumnShape("float", width=64),
    ("snowflake", "double precision"): NumericColumnShape("float", width=64),
    ("spark", "real"): NumericColumnShape("float", width=32),
    ("spark", "float"): NumericColumnShape("float", width=32),
    ("spark", "double"): NumericColumnShape("float", width=64),
    ("tsql", "real"): NumericColumnShape("float", width=32),
    ("tsql", "float"): NumericColumnShape("float", width=64),
    ("tsql", "double precision"): NumericColumnShape("float", width=64),
}


def bigquery_bigdecimal_value_fits(value: Decimal) -> bool:
    """BIGNUMERIC's signed 256-bit coefficient range at scale 38."""
    maximum = Decimal((0, tuple(map(int, str(2**255 - 1))), -38))
    minimum = Decimal((1, tuple(map(int, str(2**255))), -38))
    return minimum <= value <= maximum


_SINGLE_FLOAT_CAST_TYPE = {
    "postgres": "REAL", "redshift": "REAL", "spark": "FLOAT", "tsql": "FLOAT(24)",
}


def floating_cast_type(width: int, dialect: str) -> sqlglot.exp.DataType:
    """SQLGlot target for a floating literal at the stored column's width."""
    target = _SQLGLOT_DIALECT_MAP.get(dialect, dialect)
    spelling = _FLOAT_TYPE.get(target) if width == 64 else _SINGLE_FLOAT_CAST_TYPE.get(target) if width == 32 else None
    if spelling is None:
        raise ValueError(f"{target} cannot preserve a {width}-bit floating column")
    return sqlglot.exp.DataType.build(spelling, dialect=target)


def bigquery_exact_cast_type(precision: int, scale: int) -> sqlglot.exp.DataType:
    """Native expression type able to hold a declared BigQuery decimal column."""
    integral = precision - scale
    if 1 <= precision <= 38 and 0 <= scale <= 9 and integral <= 29:
        return sqlglot.exp.DataType.build("NUMERIC", dialect="bigquery")
    if 1 <= precision <= 76 and 0 <= scale <= 38 and integral <= 38:
        return sqlglot.exp.DataType.build("BIGNUMERIC", dialect="bigquery")
    raise ValueError("BigQuery cannot preserve the declared decimal column type")


def numeric_column_shape(data_type: str | None, dialect: str | None) -> NumericColumnShape | None:
    """Numeric family and declared column bounds; unknown bounds stay unknown."""
    kind = source_numeric_kind(data_type, dialect)
    if kind is None:
        return None
    src = _SQLGLOT_DIALECT_MAP.get(dialect or "", dialect or "postgres")
    bare = "(" not in (data_type or "")
    spelling = " ".join((data_type or "").strip().lower().split())
    try:
        built = sqlglot.exp.DataType.build(data_type, dialect=src)
    except Exception:
        return None
    if kind[0] == "integer":
        # Ranges, not bit widths: SQL Server TINYINT is unsigned (sqlglot
        # UTINYINT, 0..255) while Spark TINYINT is signed (-128..127).
        int_range = _INTEGER_RANGES["BIGINT"] if src == "bigquery" else _INTEGER_RANGES.get(built.this.name)
        return NumericColumnShape("integer", int_range=int_range)
    if kind[0] == "float":
        if built.expressions:
            if src == "tsql":
                try:
                    precision = int(built.expressions[0].name)
                    return NumericColumnShape("float", width=32 if 1 <= precision <= 24 else 64 if 25 <= precision <= 53 else None)
                except (TypeError, ValueError):
                    pass
            return NumericColumnShape("float")
        return _BARE_NUMERIC_SHAPES.get((src, spelling), NumericColumnShape("float"))
    if src == "tsql" and spelling in _SQLSERVER_MONEY_SHAPES:
        return NumericColumnShape("exact", *_SQLSERVER_MONEY_SHAPES[spelling])
    if bare and src in {"snowflake", "tsql"}:
        # These discovery paths report only the family; SQLGlot supplies its
        # own defaults during parsing, which are not the discovered column's.
        return NumericColumnShape("exact")
    params = built.expressions
    if len(params) == 2:
        try:
            return NumericColumnShape("exact", int(params[0].name), int(params[1].name))
        except (TypeError, ValueError):
            pass
    if len(params) == 1:
        try:
            return NumericColumnShape("exact", int(params[0].name), 0)
        except (TypeError, ValueError):
            pass
    if not params:
        default = _BARE_NUMERIC_SHAPES.get((src, spelling))
        if default:
            return default
    return NumericColumnShape("exact")
_FLOAT_TYPE = {
    "postgres": "DOUBLE PRECISION", "redshift": "DOUBLE PRECISION", "snowflake": "FLOAT",
    "bigquery": "FLOAT64", "spark": "DOUBLE", "tsql": "FLOAT(53)",
}
_INTEGER_TYPE = {"bigquery": "INT64"}
_UNKNOWN_SCALE = 9
_SQLSERVER_MONEY_SHAPES = {"money": (19, 4), "smallmoney": (10, 4)}


def source_numeric_kind(source_type: str | None, source_dialect: str | None) -> tuple[str, int] | None:
    """``("exact", scale)``, ``("integer", 0)``, ``("float", 0)`` or ``None`` (unknown)."""
    if not source_type:
        return None
    src = _SQLGLOT_DIALECT_MAP.get(source_dialect or "", source_dialect or "postgres")
    spelling = source_type.strip().lower()
    native_shape = _BARE_NUMERIC_SHAPES.get((src, spelling))
    if native_shape is not None and native_shape.kind == "exact" and native_shape.scale is not None:
        return ("exact", native_shape.scale)
    if src == "tsql" and spelling in _SQLSERVER_MONEY_SHAPES:
        return ("exact", _SQLSERVER_MONEY_SHAPES[spelling][1])
    try:
        built = sqlglot.exp.DataType.build(source_type, dialect=src)
    except Exception:
        return None
    data_type = sqlglot.exp.DataType
    if built.this in data_type.FLOAT_TYPES or built.this == data_type.Type.UDOUBLE:
        return ("float", 0)
    if built.this in data_type.INTEGER_TYPES:
        return ("integer", 0)
    if built.this in data_type.REAL_TYPES:  # DECIMAL / NUMERIC / BIGDECIMAL / MONEY
        params = [p for p in built.expressions if isinstance(p, sqlglot.exp.DataTypeParam)]
        if len(params) >= 2:
            try:
                return ("exact", int(params[1].name))
            except ValueError:
                return None
        if len(params) == 1:
            return ("exact", 0)
        return ("exact", _BARE_DECIMAL_SCALE.get(src, _UNKNOWN_SCALE))
    return None


# Physical type, maximum scale and whole digits. A missing whole-digit
# bound means the scale shares a fixed precision of 38.
_EXACT_DECIMAL_TIERS = {
    "bigquery": (("NUMERIC", 9, 29), ("BIGNUMERIC", 38, 38)),
    "redshift": (("DECIMAL", 37, None),),
    "snowflake": (("NUMBER", 37, None),),
    "tsql": (("DECIMAL", 38, None),),
    "spark": (("DECIMAL", 38, None),),
    "databricks": (("DECIMAL", 38, None),),
}
_DEFAULT_EXACT_DECIMAL = (("DECIMAL", 18, None),)


def _exact_decimal(
    target: str, scale: int, shape: NumericColumnShape | None = None, *, summed: bool = False,
) -> str:
    """Keep scale explicit through canonical DDL, including on whole-number sums."""
    if target == "postgres":
        # A group can contain up to a BIGINT count of rows. Allow that many
        # extra digits in SUM, without narrowing a native BigQuery result
        # (BIGNUMERIC has a partial 39th whole digit).
        precision = shape.precision if shape else None
        if shape and shape.native_range:
            precision = 39 + scale
        if summed and precision is not None:
            precision += len(str(_INTEGER_RANGES["BIGINT"][1]))
        precision = max(38, precision or 0, scale)
        # PostgreSQL allows at most 1000 explicitly declared digits.
        if precision > 1000:
            return "NUMERIC"
        return f"NUMERIC({precision}, {scale})"
    tiers = _EXACT_DECIMAL_TIERS.get(target, _DEFAULT_EXACT_DECIMAL)
    name, max_scale, whole = next((tier for tier in tiers if scale <= tier[1]), tiers[-1])
    kept = min(scale, max_scale)
    precision = 38 if whole is None else kept + whole
    return f"{name}({precision}, {kept})"


def fit_exact_decimal(data_type: sqlglot.exp.DataType, target_dialect: str) -> sqlglot.exp.DataType:
    """Refit canonical decimal bounds only when the physical type cannot hold them."""
    tgt = _SQLGLOT_DIALECT_MAP.get(target_dialect, target_dialect)
    cls = sqlglot.exp.DataType
    if data_type.this not in {cls.Type.DECIMAL, cls.Type.BIGDECIMAL}:
        return data_type
    if tgt == "postgres":
        if data_type.this == cls.Type.BIGDECIMAL:
            return cls(this=cls.Type.DECIMAL, expressions=[p.copy() for p in data_type.expressions])
        return data_type
    params = data_type.expressions
    if not params:
        # An unconstrained PostgreSQL SUM has no typmod. Keep explicit
        # staging columns aligned with map_column_type, leaving casts alone.
        if isinstance(data_type.parent, sqlglot.exp.ColumnDef):
            return cls.build(_exact_decimal(tgt, _UNKNOWN_SCALE), dialect=tgt)
        return data_type
    try:
        precision = int(params[0].name)
        scale = int(params[1].name) if len(params) > 1 else 0
    except ValueError:
        return data_type
    for name, max_scale, whole in _EXACT_DECIMAL_TIERS.get(tgt, _DEFAULT_EXACT_DECIMAL):
        max_precision = 38 if whole is None else scale + whole
        if (scale <= max_scale and precision <= max_precision
                and cls.build(name, dialect=tgt).this == data_type.this):
            return data_type
    return cls.build(_exact_decimal(tgt, scale), dialect=tgt)


def aggregate_result_type(
    stat_type: str,
    target_dialect: str,
    *,
    source_type: str | None = None,
    source_dialect: str | None = None,
) -> str:
    """Return the target type for an aggregated measure column.

    sum/min/max follow the source column (Bug-10329): an exact column stays an
    exact decimal with its own scale, an integer stays whole (sum widened), a
    floating-point column stays floating point; an unknown type is stored as an
    exact decimal with 9 places. Other stats keep the fixed map.
    """
    from shared.aggregate_quantiles import is_quantile_agg_token

    tgt = _SQLGLOT_DIALECT_MAP.get(target_dialect, target_dialect)
    types = _AGG_RESULT_TYPE.get(tgt, _AGG_RESULT_TYPE["postgres"])
    stat = (stat_type or "").lower()
    if is_quantile_agg_token(stat):
        # A pNN or median output is PERCENTILE_CONT, whose result is floating point.
        stat = "percentile"
    if stat == "calculated":
        return _FLOAT_TYPE.get(tgt, "DOUBLE PRECISION")
    if stat not in _EXACT_STATS:
        return types.get(stat, types.get("sum", "NUMERIC"))
    kind = source_numeric_kind(source_type, source_dialect)
    if kind is None:
        return _exact_decimal(tgt, _UNKNOWN_SCALE)
    family, scale = kind
    if family == "float":
        return _FLOAT_TYPE.get(tgt, "DOUBLE PRECISION")
    if family == "integer" and stat != "sum":
        return _INTEGER_TYPE.get(tgt, "BIGINT")
    shape = numeric_column_shape(source_type, source_dialect) if family == "exact" else None
    # BigQuery SUM over a native decimal returns that same bounded family.
    native_sum = source_dialect == "bigquery" and "(" not in (source_type or "")
    return _exact_decimal(tgt, scale, shape, summed=stat == "sum" and not native_sum)


def grain_column_type(
    target_dialect: str,
    source_type: str | None = None,
    source_dialect: str | None = None,
) -> str:
    """Return the target type for a grain (dimension) column.

    When *source_type* and *source_dialect* are provided the function
    transpiles the source type to the target dialect via ``map_column_type``
    so that numeric / date grain columns retain their native types on the
    aggregate table.  This prevents the type mismatch that Bug-6147 exposed:
    the query-router renders type-faithful filter literals (e.g. unquoted
    integers for an INTEGER source column) but the old code typed every
    cross-DB grain column as TEXT, causing ``operator does not exist: text >=
    integer`` failures at execution time.

    Falls back to the safe TEXT/STRING/VARCHAR default only when the source
    type is unknown or transpilation fails.
    """
    if source_type and source_dialect:
        return map_column_type(source_type, source_dialect, target_dialect)
    tgt = _SQLGLOT_DIALECT_MAP.get(target_dialect, target_dialect)
    return _SAFE_FALLBACK.get(tgt, "TEXT")
