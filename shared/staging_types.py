"""Value and declared-type inference for streamed staging tables."""
from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import date, datetime, time
from decimal import Decimal


# Postgres/Redshift signed 8-byte integer range. A Python int is unbounded, so a
# value outside this range cannot be stored as BIGINT — it overflows on INSERT.
# Such a value must be typed NUMERIC (arbitrary precision) instead (Bug-7006:
# the whole point is that a wider value must never truncate/overflow the column).
_BIGINT_MIN = -(2 ** 63)
_BIGINT_MAX = 2 ** 63 - 1


def _infer_pg_type(value: object) -> str:
    if value is None:
        return "TEXT"
    if isinstance(value, bool):
        return "BOOLEAN"
    if isinstance(value, int):
        # A Python int beyond signed-64-bit range overflows Postgres BIGINT;
        # widen to NUMERIC so the real value is stored losslessly.
        if _BIGINT_MIN <= value <= _BIGINT_MAX:
            return "BIGINT"
        return "NUMERIC"
    if isinstance(value, float):
        return "DOUBLE PRECISION"
    if isinstance(value, Decimal):
        return "NUMERIC"
    if isinstance(value, datetime):
        return "TIMESTAMPTZ" if value.utcoffset() is not None else "TIMESTAMP"
    if isinstance(value, date):
        return "DATE"
    if isinstance(value, time):
        return "TIMETZ" if value.utcoffset() is not None else "TIME"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "BYTEA"
    return "TEXT"


# Bug-7006: widening lattice for value-inferred pocket staging column types.
#
# The old inference picked the type of the FIRST non-null value in the first
# 10 rows and never revisited it. A column whose later/wider rows exceed that
# first guess (e.g. row 1 = small int -> BIGINT, then a Decimal median or a
# value wider than int64 arrives) then materialised with a physical type that
# truncates or rejects the real data on a cross-DB pocket build.
#
# Instead every observed non-null value contributes; the column type is the
# LEAST-restrictive (widest) type that can hold every value seen so far. The
# order below is a partial lattice: a widen never NARROWS a type that already
# admits a real value. Numbers widen BOOLEAN < BIGINT < NUMERIC < DOUBLE
# PRECISION (NUMERIC before DOUBLE PRECISION keeps exact decimals exact; a mix
# of NUMERIC and float widens to DOUBLE PRECISION). DATE widens to TIMESTAMP
# for naive datetimes or TIMESTAMPTZ for aware datetimes. Any incompatible mix
# (number + text, date + number, etc.) widens to TEXT — the universal top — so
# no real value is ever rejected. TEXT is the absorbing top of the lattice.
_WIDEN_RANK: dict[str, int] = {
    "BOOLEAN": 0,
    "BIGINT": 1,
    "NUMERIC": 2,
    "DOUBLE PRECISION": 3,
    "DATE": 1,
    "TIMESTAMP": 2,
    "TIMESTAMPTZ": 3,
    "TEXT": 99,
}
_NUMERIC_FAMILY = frozenset({"BOOLEAN", "BIGINT", "NUMERIC", "DOUBLE PRECISION"})
_TEMPORAL_FAMILY = frozenset({"DATE", "TIMESTAMP", "TIMESTAMPTZ"})


def _canonical_staging_type(declared: str) -> str:
    """Put source-declared types into the same families as observed values.

    A type outside those families (text of any length, UUID, JSON, arrays,
    intervals) has values that infer as TEXT. It is TEXT before the first value
    arrives, so a column that starts with NULLs never needs a wider type later.
    """
    import sqlglot
    from shared.aggregate_type_mapping import source_numeric_kind

    numeric = source_numeric_kind(declared, "postgresql")
    if numeric:
        return {"integer": "BIGINT", "exact": "NUMERIC",
                "float": "DOUBLE PRECISION"}[numeric[0]]
    try:
        data_type = sqlglot.exp.DataType.build(declared, dialect="postgres")
    except sqlglot.errors.ParseError:
        return "TEXT"
    kind = data_type.this
    if kind == sqlglot.exp.DataType.Type.BOOLEAN:
        return "BOOLEAN"
    if kind == sqlglot.exp.DataType.Type.DATE:
        return "DATE"
    if kind == sqlglot.exp.DataType.Type.TIMESTAMP:
        return "TIMESTAMP"
    if kind == sqlglot.exp.DataType.Type.TIMESTAMPTZ:
        return "TIMESTAMPTZ"
    if kind == sqlglot.exp.DataType.Type.TIME:
        return "TIME"
    if kind == sqlglot.exp.DataType.Type.TIMETZ:
        return "TIMETZ"
    if kind in {sqlglot.exp.DataType.Type.BINARY, sqlglot.exp.DataType.Type.VARBINARY}:
        return "BYTEA"
    return "TEXT"


def _widen_pg_type(current: str | None, incoming: str) -> str:
    """Return the widest type that admits both ``current`` and ``incoming``.

    Never narrows a type that already holds a real value: the result always
    admits every value either input admitted. Cross-family mixes collapse to
    TEXT (the absorbing top), so no observed value is ever rejected.
    """
    if current is None:
        return incoming
    if current == incoming:
        return current
    if "TEXT" in (current, incoming):
        return "TEXT"
    # Within a single family, take the higher rank (wider) member.
    if current in _NUMERIC_FAMILY and incoming in _NUMERIC_FAMILY:
        return current if _WIDEN_RANK[current] >= _WIDEN_RANK[incoming] else incoming
    if current in _TEMPORAL_FAMILY and incoming in _TEMPORAL_FAMILY:
        return current if _WIDEN_RANK[current] >= _WIDEN_RANK[incoming] else incoming
    # Cross-family (e.g. number + date, number + text): only TEXT holds both.
    return "TEXT"


def _redshift_decimal_spec(type_name: str | None) -> tuple[int, int] | None:
    """Return an explicit Redshift decimal shape, rejecting unsupported widths."""
    if not type_name:
        return None
    import sqlglot

    data_type = sqlglot.exp.DataType.build(type_name, dialect="redshift")
    if data_type.this != sqlglot.exp.DataType.Type.DECIMAL:
        return None
    params = [int(param.name) for param in data_type.expressions]
    if not params:
        return None
    precision = params[0]
    scale = params[1] if len(params) > 1 else 0
    if precision < 1 or precision > 38 or scale < 0 or scale > precision:
        raise ValueError(f"Redshift cannot preserve staging decimal type {type_name!r}")
    return precision, scale


def _redshift_decimal_requirement(value: int | Decimal) -> tuple[int, int]:
    number = Decimal(value)
    if not number.is_finite():
        raise ValueError("Redshift staging cannot preserve a non-finite decimal")
    if not number:
        return 1, 0
    digits = list(number.as_tuple().digits)
    exponent = number.as_tuple().exponent
    while digits[-1] == 0 and exponent < 0:
        digits.pop()
        exponent += 1
    whole_digits = max(len(digits) + exponent, 0)
    scale = max(-exponent, 0)
    return whole_digits, scale


def _redshift_exact_type(
    inferred: str, declared: str | None, prior: str | None, values: list[object],
) -> str:
    """Keep Redshift's physical decimal shape exact or refuse the generation."""
    import sqlglot

    def is_decimal(name: str | None) -> bool:
        return bool(name and sqlglot.exp.DataType.build(name, dialect="redshift").this
                    == sqlglot.exp.DataType.Type.DECIMAL)

    if not (inferred == "NUMERIC" or is_decimal(declared) or is_decimal(prior)):
        return inferred
    spec = _redshift_decimal_spec(prior) or _redshift_decimal_spec(declared)
    if spec is None:
        raise ValueError("Redshift staging needs an explicit declared decimal shape")
    precision, scale = spec
    for value in values:
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
            raise ValueError("Redshift staging decimal column has an incompatible value")
        digits, places = _redshift_decimal_requirement(value)
        if places > scale or digits > precision - scale:
            raise ValueError("Redshift staging decimal value exceeds its exact physical type")
    return f"DECIMAL({precision}, {scale})"


def infer_col_types(
    rows: list[dict],
    col_names: list[str],
    declared_types: dict[str, str] | None = None,
    prior: list[tuple[str, str]] | None = None,
    *,
    target_connector: str = "postgresql",
) -> list[tuple[str, str]]:
    """Infer staging column types with a WIDENING lattice (Bug-7006).

    - Every non-null value in ``rows`` (not just the first 10) contributes; the
      resulting type is the widest that admits all observed values, so a later
      or wider value can only WIDEN the type, never leave it too narrow.
    - ``prior`` carries the types resolved from earlier batches so widening is
      monotonic across the whole stream, not just within one batch.
    - ``declared_types`` supplies the AUTHORITATIVE per-column type (from the
      model/router column definitions). A column that is all-null in the sampled
      rows defers to its declared type instead of collapsing to TEXT, so a
      genuinely numeric/date column with no sampled value still materialises with
      the correct physical type. Declared types also seed non-null columns;
      an observed value still widens above the declaration if the data is
      genuinely wider (fail-open against under-declared metadata).
    """
    declared_types = declared_types or {}
    prior_by_col: dict[str, str] = dict(prior or [])
    result: list[tuple[str, str]] = []
    for c in col_names:
        # Seed with any type already resolved from earlier batches. Widening is
        # monotonic from this seed, so a column with a prior type and no value in
        # this batch simply keeps its prior type (never narrows).
        pg_type: str | None = prior_by_col.get(c)
        if declared_types.get(c):
            pg_type = _widen_pg_type(pg_type, _canonical_staging_type(declared_types[c]))
        for row in rows:
            v = row.get(c)
            if v is None:
                continue
            pg_type = _widen_pg_type(pg_type, _infer_pg_type(v))
            if pg_type == "TEXT":
                break  # TEXT is the absorbing top — no wider type exists.
        if pg_type is None:
            # No value ever seen for this column in this or prior batches:
            # defer to the authoritative declared type, else a TEXT placeholder
            # (see ``unproven_columns``).
            pg_type = _canonical_staging_type(declared_types[c]) if declared_types.get(c) else "TEXT"
        if target_connector == "redshift":
            pg_type = _redshift_exact_type(
                pg_type, declared_types.get(c), prior_by_col.get(c),
                [row.get(c) for row in rows],
            )
        result.append((c, pg_type))
    return result


def unproven_columns(
    rows: list[dict], col_names: list[str], declared_types: dict[str, str] | None,
) -> set[str]:
    """Columns whose inferred TEXT is a placeholder rather than a type.

    A column with no declared type and only NULLs in ``rows`` gives no
    evidence of its type. The staging writer must not pass that TEXT on as a
    prior type, because TEXT absorbs every later widening: the first real
    value decides the column's type instead.
    """
    declared_types = declared_types or {}
    return {
        c for c in col_names
        if not declared_types.get(c) and all(row.get(c) is None for row in rows)
    }


async def batches_with_declared_types(
    batches: AsyncGenerator[list[dict], None],
    source_types: dict[str, str],
    declared_types: dict[str, str],
    *,
    source_dialect: str,
    target_connector: str,
    artifact: str,
) -> AsyncGenerator[list[dict], None]:
    """Yield source batches while mapping the driver's output types for the target.

    ``batches`` fills ``source_types`` with every output column when its driver
    reports batched metadata; a column whose type is unknown maps to ``""``.
    The known types become ``declared_types`` for the staging table. A
    populated stream types its remaining columns from their values. An empty
    stream is refused before staging completes unless every output column has
    a known type, because neither rows nor types would prove the replacement
    table's complete schema.
    """
    from shared.aggregate_type_mapping import map_column_type

    def copy_column_types() -> None:
        if not declared_types:
            declared_types.update({
                name: map_column_type(typ, source_dialect, target_connector)
                for name, typ in source_types.items() if typ
            })

    saw_rows = False
    async with aclosing(batches) as stream:
        async for batch in stream:
            copy_column_types()
            saw_rows = saw_rows or bool(batch)
            yield batch
    copy_column_types()
    if saw_rows:
        return
    if not source_types:
        raise ValueError(
            f"{artifact} source returned no rows and no authoritative output column types."
        )
    unknown = [name for name, typ in source_types.items() if not typ]
    if unknown:
        raise ValueError(
            f"{artifact} source returned no rows and no authoritative type for "
            f"output column(s) {', '.join(unknown)}."
        )
