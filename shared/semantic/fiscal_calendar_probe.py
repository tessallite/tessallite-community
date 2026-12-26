"""Build the source probe for declared fiscal calendar level keys."""
from __future__ import annotations

from shared.aggregate_type_mapping import source_numeric_kind
from shared.connector_qualify import (
    is_date_anchor_type, is_integer_type, quote_identifier, quote_table_ref, transpile_preview_sql,
)
from shared.schemas.connection_type import normalize_connection_type
from shared.semantic.calendar_dialects import fiscal_calendar_level_keys
from shared.semantic.sql_nodes import fragment, render


def build_fiscal_calendar_mapping_probe(
    *, connection_type: str, table_name: str, date_column: str,
    mappings: dict[str, str | None], day_column_type: str | None, fiscal_start: int,
) -> str | None:
    """Return a query that reports only the first mismatching mapping slot."""
    table = quote_table_ref("postgresql", table_name)
    date_key = quote_identifier("postgresql", date_column)
    connector = normalize_connection_type(connection_type)
    checks = []
    for slot, key in fiscal_calendar_level_keys(fragment(date_key), fiscal_start).items():
        if column_name := mappings.get(slot):
            column = quote_identifier("postgresql", column_name)
            actual, expected = column, render(key)
            if slot == "day_column":
                if is_date_anchor_type(day_column_type):
                    actual, expected = f"CAST({column} AS DATE)", f"CAST({date_key} AS DATE)"
                elif not (
                    is_integer_type(day_column_type)
                    or source_numeric_kind(day_column_type, connector) == ("exact", 0)
                ):
                    raise ValueError(
                        f"The mapped fiscal Day column '{column_name}' must contain integer day-of-month "
                        "keys or dates."
                    )
            checks.append(f"WHEN {column} IS NULL OR {actual} <> ({expected}) THEN '{slot}'")
    if not checks:
        return None
    return transpile_preview_sql(
        connector,
        "SELECT mismatch FROM ("
        f"SELECT CASE WHEN {date_key} IS NULL THEN 'date_column' {' '.join(checks)} END AS mismatch "
        f"FROM {table}) AS fiscal_keys WHERE mismatch IS NOT NULL LIMIT 1",
    )
