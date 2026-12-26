"""Numeric scale helpers for aggregate CTAS column rendering (Bug-5454).

The governed aggregate model-query compiler uses these helpers for both
creation and refresh. The optimizer re-exports them from
``optimizer/src/ddl/_numeric_scale.py``. Physical target DDL wrappers consume
the compiled SELECT without reconstructing its aggregate expressions.

Root cause: ``SUM(numeric(18,2))`` yields an *unconstrained* PostgreSQL
``numeric`` whose total carries no fixed scale, so a zero sum renders "0"
instead of "0.00". A same-engine CTAS (``build_pg_ctas``) inherits that
unconstrained value, so the materialised aggregate cache loses the source
measure's rendered scale.

Fix: when the source measure column is a constrained ``numeric(p,s)`` /
``decimal(p,s)`` and the aggregation is scale-preserving (sum / min / max),
wrap the aggregate in ``ROUND(<agg>, s)`` so the cached value carries the
source scale and renders "0.00".

Why ROUND, not ``CAST(... AS numeric(p,s))``: PostgreSQL returns SUM as
*unconstrained* numeric precisely because the sum of N rows can exceed any
single row's precision. Casting the sum back to ``numeric(p,s)`` would raise
``numeric field overflow`` (ERROR 22003) once the total exceeds ``p`` digits —
a real value-affecting regression. ``ROUND(SUM(x), s)`` fixes the *scale* (the
actual symptom: "0" vs "0.00") with no precision ceiling and therefore no
overflow. ``s`` never exceeds the source value's own scale, so ROUND never
truncates a real fractional digit — only representation changes, never value.

These helpers never invent a scale: an unconstrained ``numeric`` (no
parenthesised scale) or a non-numeric type returns ``None`` and the caller
leaves the aggregate untouched.

The canonical compiler produces PostgreSQL SQL; the materialization boundary
translates the result through sqlglot for the source/target connector.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from sqlglot import exp

from shared.semantic.sql_nodes import fragment, number, render
from shared.source_executor import open_source_connection

if TYPE_CHECKING:
    from shared.db.models import ModelTable
    from shared.semantic.grain_resolver import ResolvedMeasureCol

# Aggregations whose result type preserves the operand's numeric scale in
# PostgreSQL. AVG -> double precision and COUNT -> bigint are NOT scale-
# preserving and must never be cast to numeric(p,s).
SCALE_PRESERVING_AGGS: frozenset[str] = frozenset({"sum", "min", "max"})
_UNSIZED_DECIMAL_TYPES = frozenset({"numeric", "decimal", "number", "bignumeric", "bigdecimal"})

# Matches "numeric(18,2)" / "decimal(10, 4)" (case/space-insensitive). A bare
# "numeric" / "decimal" with no parentheses does NOT match — by design, so an
# unconstrained source type yields no cast.
_NUMERIC_PS_RE = re.compile(
    r"^\s*(?:numeric|decimal)\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)\s*$",
    re.IGNORECASE,
)


def parse_numeric_type(source_type: str | None) -> tuple[int, int] | None:
    """Parse a ``numeric(p,s)`` / ``decimal(p,s)`` type string.

    Returns ``(precision, scale)`` when the type is a *constrained* numeric,
    else ``None`` (bare numeric, non-numeric, or unparseable). A scale that
    exceeds the precision is rejected as malformed.
    """
    if not source_type:
        return None
    m = _NUMERIC_PS_RE.match(source_type)
    if not m:
        return None
    precision = int(m.group(1))
    scale = int(m.group(2))
    if precision <= 0 or scale < 0 or scale > precision:
        return None
    return precision, scale


def format_scale_round(expr: str, scale: int) -> str:
    """Wrap ``expr`` in a PG ``ROUND(<expr>, scale)``.

    ROUND fixes the *rendered scale* of the aggregate value (so a zero sum is
    "0.00", not "0") without imposing a precision ceiling — it cannot overflow
    the way ``CAST(... AS numeric(p,s))`` would on a large SUM. ``scale`` equals
    the source column's own scale, so no real fractional digit is ever dropped:
    only representation changes, never the value.
    """
    return render(exp.Round(this=fragment(expr), decimals=number(scale)))


def cast_for_agg(expr: str, agg: str, source_type: str | None) -> str:
    """Return ``expr`` scale-normalised when appropriate, else ``expr`` unchanged.

    Wraps in ``ROUND(expr, s)`` only when ``agg`` is scale-preserving
    (sum/min/max) AND ``source_type`` is a constrained ``numeric(p,s)``. In every
    other case the expression is returned unchanged — no scale is invented and no
    precision ceiling is imposed (so a large SUM cannot overflow).
    """
    if agg.lower() not in SCALE_PRESERVING_AGGS:
        return expr
    parsed = parse_numeric_type(source_type)
    if parsed is None:
        return expr
    _precision, scale = parsed
    return format_scale_round(expr, scale)


async def resolve_cross_database_measure_types(
    measure_columns: Sequence[ResolvedMeasureCol], tables: Sequence[ModelTable],
    source_connection: Any, *, tenant_session: Any,
) -> list[ResolvedMeasureCol]:
    """Recover declared scale for older snapshots that store just the decimal family."""
    from shared.source_introspection import discover_registered_table_columns

    physical_by_id = {table.id: table.physical_name for table in tables}
    declared_by_table: dict[str, dict[str, str]] = {}
    resolved = []
    for column in measure_columns:
        stat = (column.aggregation_function or column.stat_type).lower()
        if (
            stat in SCALE_PRESERVING_AGGS
            and column.source_column_name
            and (column.source_data_type or "").strip().lower() in _UNSIZED_DECIMAL_TYPES
            and (physical := physical_by_id.get(column.source_table_id))
        ):
            if physical not in declared_by_table:
                records = await discover_registered_table_columns(
                    source_connection, physical, tenant_session=tenant_session,
                )
                declared_by_table[physical] = {row["column_name"]: row["data_type"] for row in records}
            declared_type = declared_by_table[physical].get(column.source_column_name)
            if declared_type is None:
                raise ValueError(f"Cannot read the declared type of {physical}.{column.source_column_name}")
            column = replace(column, source_data_type=declared_type)
        resolved.append(column)
    return resolved


async def resolve_constrained_numeric_columns(
    source_connection: Any,
    *,
    source_columns_by_table: Mapping[
        tuple[str, str], Mapping[str, Sequence[object]]
    ],
    tenant_session: Any,
) -> dict[object, str]:
    """Return declared ``numeric(p,s)`` types for grouped source columns.

    The caller owns which model columns and measures are eligible. This shared
    lookup only reads source metadata through the source executor and maps each
    constrained column type back to the supplied measure IDs. Missing columns,
    nonnumeric columns, and unconstrained NUMERIC values stay absent. Failures
    propagate so each lifecycle owner can preserve its own best-effort warning.
    """
    result: dict[object, str] = {}
    async with open_source_connection(
        source_connection,
        purpose="source_numeric_types",
        tenant_session=tenant_session,
    ) as source:
        for (schema, table), columns_by_name in source_columns_by_table.items():
            rows = await source.fetch(
                "SELECT column_name, numeric_precision, numeric_scale "
                "FROM information_schema.columns "
                "WHERE table_schema = $1 AND table_name = $2 "
                "AND data_type IN ('numeric', 'decimal')",
                schema,
                table,
            )
            rows_by_name = {row["column_name"]: row for row in rows}
            for column_name, measure_ids in columns_by_name.items():
                row = rows_by_name.get(column_name)
                if row is None:
                    continue
                precision = row.get("numeric_precision")
                scale = row.get("numeric_scale")
                if precision is None or scale is None:
                    continue
                source_type = f"numeric({int(precision)},{int(scale)})"
                for measure_id in measure_ids:
                    result[measure_id] = source_type
    return result
