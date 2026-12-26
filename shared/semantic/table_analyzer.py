"""Heuristic auto-analysis for a ModelTable and its columns.

Given a table record (with eager-loaded columns), produces suggestions for:
- table_type  (fact vs dim_aggregate vs dim_detail)
- dimension columns worth flagging
- potential measure columns
- date/time columns that could anchor a calendar

Bug-10645 (owner rule 2026-10-01: "we do not use lexical or column name to
decide what it is"): every decision here reads declared metadata only: the
column's data type family, its declared primary key, the model's declared join
keys, and measured cardinality. Column names are never inspected.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from shared.semantic.graph_order import FACT_TABLE_TYPE
from shared.type_family import (
    DATETIME as _FAM_DATETIME,
    NUMERIC as _FAM_NUMERIC,
    TEXT as _FAM_TEXT,
    type_family,
)

if TYPE_CHECKING:
    from shared.db.models import ModelTable

# F-014-02: classify on canonical type *family* (``shared.type_family``) instead
# of a PostgreSQL-only literal-spelling set, so BigQuery (``int64``/``float64``),
# Snowflake (``number``), SQL Server (``decimal``), and Spark (``double``)
# numeric columns are recognised as measure candidates rather than ignored.

# A table is likely a fact if a good share of its columns are measure
# candidates rather than descriptive text columns.
_FACT_MEASURE_THRESHOLD = 0.25  # >= 25 % of columns are measure candidates

# Cardinality thresholds for dual-signal validation
_LOW_CARDINALITY_RATIO = 0.01    # < 1% distinct values -> likely dimension
_LOW_CARDINALITY_MAX = 100       # absolute cap for "low cardinality" classification

_FACT_DETAIL_REASON = (
    "high-cardinality detail field in a fact table: not proposed as a dimension "
    "(still available for deliberate selection or drill-through)"
)


@dataclass
class ColumnSuggestion:
    column_id: str
    column_name: str
    suggested_role: str  # "measure" | "dimension" | "date_key" | "ignore"
    reason: str


@dataclass
class MeasureWarning:
    """A warning that a column classified as a measure may actually be a dimension."""
    column_id: str
    column_name: str
    current_role: str
    suggested_role: str
    severity: str  # "high" | "medium" | "low"
    reason: str


@dataclass
class TableAnalysisResult:
    table_id: str
    suggested_table_type: str  # "fact" | "dim_aggregate" | "dim_detail"
    confidence: str             # "high" | "medium" | "low"
    reasoning: str
    column_suggestions: list[ColumnSuggestion] = field(default_factory=list)
    date_columns: list[str] = field(default_factory=list)
    potential_calendar_column: str | None = None


def _classify_column(
    name: str,
    dtype: str,
    cardinality: int | None,
    row_count: int | None,
    table_type: str,
    *,
    is_key: bool = False,
) -> tuple[str, str]:
    """Classify a single column, returning (role, reason).

    Uses the declared type family, whether the column is a declared key
    (primary key or a join key of a declared join) and cardinality. Only
    suggests 'measure' for columns in fact tables. ``name`` is never read
    (Bug-10645); it is kept for callers' signatures.
    """
    fam = type_family(dtype)
    is_numeric = fam == _FAM_NUMERIC

    if fam == _FAM_DATETIME:
        return "date_key", "date/time data type"

    if is_key:
        if is_fact_detail_field(table_type, cardinality, row_count):
            return "ignore", _FACT_DETAIL_REASON
        return "dimension", "declared primary key or join key"

    if is_numeric and table_type == FACT_TABLE_TYPE:
        if _has_low_cardinality(cardinality, row_count):
            return "dimension", "numeric column with low cardinality in fact table — likely a degenerate dimension"
        return "measure", "numeric column in fact table — defaulting to measure"

    if is_numeric:
        return "dimension", "numeric column in non-fact table"

    if fam == _FAM_TEXT:
        if is_fact_detail_field(table_type, cardinality, row_count):
            return "ignore", _FACT_DETAIL_REASON
        return "dimension", "text column"

    return "ignore", "no clear role detected"


def _has_low_cardinality(cardinality: int | None, row_count: int | None) -> bool:
    if cardinality is None or row_count is None or row_count == 0:
        return False
    ratio = cardinality / row_count
    return ratio < _LOW_CARDINALITY_RATIO and cardinality <= _LOW_CARDINALITY_MAX


def is_fact_detail_field(
    table_type: str,
    cardinality: int | None,
    row_count: int | None,
) -> bool:
    """True when a fact-table text/identifier column must not be proposed as a dimension.

    Bug-9981 (owner rule 2026-09-10): only low-cardinality fact attributes are
    proposed automatically as grouping dimensions. A fact detail field whose
    distinct-value ratio AND distinct count are both high (e.g. a merchant name
    or payment reference with one value per row, or a masked account number with
    9,828 values in 100,000 rows) stays available for deliberate selection but is
    not proposed. Unknown cardinality keeps the type suggestion. This is the
    single owner of the rule; model-service profiling calls it too.
    """
    if table_type != FACT_TABLE_TYPE:
        return False
    if cardinality is None or row_count is None or row_count <= 0:
        return False
    return (
        cardinality / row_count >= _LOW_CARDINALITY_RATIO
        and cardinality > _LOW_CARDINALITY_MAX
    )


def _validate_measure(
    name: str,
    dtype: str,
    cardinality: int | None,
    row_count: int | None,
    column_id: str,
    *,
    is_key: bool = False,
) -> MeasureWarning | None:
    """Check if a column currently tagged as a measure is likely a dimension.

    Returns a MeasureWarning if suspicious, None otherwise. Signals are the
    declared key (primary key or join key) and cardinality; never the column
    name (Bug-10645).
    """
    if type_family(dtype) != _FAM_NUMERIC:
        return None

    # Signal 1: the column is a declared key
    if is_key:
        return MeasureWarning(
            column_id=column_id,
            column_name=name,
            current_role="measure",
            suggested_role="dimension",
            severity="high",
            reason=f"Column '{name}' is a declared key (primary key or join key) "
                   "and is likely a dimension, not a measure. Aggregating it (SUM, AVG) would produce "
                   "meaningless results.",
        )

    # Signal 2: Low cardinality — few distinct values relative to row count
    if cardinality is not None and row_count and row_count > 0:
        ratio = cardinality / row_count
        if ratio < _LOW_CARDINALITY_RATIO and cardinality <= _LOW_CARDINALITY_MAX:
            return MeasureWarning(
                column_id=column_id,
                column_name=name,
                current_role="measure",
                suggested_role="dimension",
                severity="medium",
                reason=f"Column '{name}' has only {cardinality} distinct values out of "
                       f"{row_count:,} rows ({ratio:.2%} cardinality). This is typical of a "
                       "categorical dimension, not a continuous measure.",
            )

    return None


def _is_declared_key(col, key_column_ids: set[str] | frozenset[str]) -> bool:
    return getattr(col, "is_primary_key", False) is True or str(col.id) in key_column_ids


def analyze_table(
    table: "ModelTable",
    key_column_ids: set[str] | frozenset[str] = frozenset(),
) -> TableAnalysisResult:
    """``key_column_ids``: ids (str) of columns used as keys by declared joins."""
    columns = list(table.columns or [])

    row_count = getattr(table, "row_count_estimate", None)
    table_type = table.table_type or ""

    date_cols: list[str] = []
    measure_cols: list[str] = []
    dim_cols: list[str] = []
    col_suggestions: list[ColumnSuggestion] = []

    for col in columns:
        name = col.column_name
        dtype = (col.data_type or "").lower()
        cardinality = getattr(col, "cardinality_estimate", None)

        role, reason = _classify_column(
            name, dtype, cardinality, row_count, table_type,
            is_key=_is_declared_key(col, key_column_ids),
        )

        if role == "date_key":
            date_cols.append(name)
        elif role == "measure":
            measure_cols.append(name)
        elif role == "dimension":
            dim_cols.append(name)

        col_suggestions.append(ColumnSuggestion(
            column_id=str(col.id),
            column_name=name,
            suggested_role=role,
            reason=reason,
        ))

    # Decide table type
    n = len(columns) or 1
    measure_ratio = len(measure_cols) / n

    current_type = table_type

    if current_type == FACT_TABLE_TYPE:
        suggested_type = "fact"
        confidence = "high"
        reasoning = "Table is already classified as fact."
    elif measure_ratio >= _FACT_MEASURE_THRESHOLD and len(date_cols) >= 1:
        suggested_type = "fact"
        confidence = "high" if measure_ratio >= 0.4 else "medium"
        reasoning = (
            f"{len(measure_cols)} measure column(s) ({measure_ratio:.0%} of total) "
            f"and {len(date_cols)} date column(s) suggest a fact table."
        )
    elif len(dim_cols) > len(measure_cols) and len(measure_cols) == 0:
        suggested_type = "dim_detail"
        confidence = "medium"
        reasoning = (
            f"{len(dim_cols)} dimension-like column(s) and no numeric measures "
            "suggest a detail dimension."
        )
    elif len(columns) <= 10 and len(dim_cols) > 0:
        suggested_type = "dim_aggregate"
        confidence = "low"
        reasoning = "Small table with dimension-like columns; could be an aggregate dimension."
    else:
        suggested_type = current_type or "dim_detail"
        confidence = "low"
        reasoning = "Insufficient signal to determine table type; defaulting to dim_detail."

    # Calendar anchor: only when the table has exactly one date/time column;
    # with several, the modeller chooses (Bug-10645: never by name).
    calendar_col: str | None = date_cols[0] if len(date_cols) == 1 else None

    return TableAnalysisResult(
        table_id=str(table.id),
        suggested_table_type=suggested_type,
        confidence=confidence,
        reasoning=reasoning,
        column_suggestions=col_suggestions,
        date_columns=date_cols,
        potential_calendar_column=calendar_col,
    )


def validate_measures(
    table: "ModelTable",
    measure_column_ids: set[str],
    key_column_ids: set[str] | frozenset[str] = frozenset(),
) -> list[MeasureWarning]:
    """Validate existing measure classifications for a table.

    Takes a set of column IDs that are currently tagged as measures and
    returns warnings for any that look like they should be dimensions.

    Uses declared keys (primary key, ``key_column_ids`` from declared joins)
    and the cardinality ratio; never the column name.
    """
    row_count = getattr(table, "row_count_estimate", None)
    warnings: list[MeasureWarning] = []

    for col in (table.columns or []):
        if str(col.id) not in measure_column_ids:
            continue
        dtype = (col.data_type or "").lower()
        cardinality = getattr(col, "cardinality_estimate", None)
        w = _validate_measure(
            col.column_name, dtype, cardinality, row_count, str(col.id),
            is_key=_is_declared_key(col, key_column_ids),
        )
        if w is not None:
            warnings.append(w)

    return warnings
