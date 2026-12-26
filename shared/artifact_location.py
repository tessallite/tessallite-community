"""Stored materialization addresses, independent of artifact lifecycle state."""
from __future__ import annotations

from shared.connector_qualify import quote_identifier, quote_table_ref


def stored_target_schema(stored_schema: object, target_config: object) -> str:
    if stored_schema:
        return str(stored_schema)
    config = target_config if isinstance(target_config, dict) else {}
    return str(config.get("schema") or config.get("dataset") or "public")


def stored_target_location(
    stored_schema: object, physical_table_name: object, target_config: object,
) -> tuple[str, str]:
    table = str(physical_table_name or "").strip()
    schema = stored_target_schema(stored_schema, target_config)
    if "." in table and not stored_schema:
        left, right = table.split(".", 1)
        if left and right:
            return left, right
    return schema, table


def quoted_artifact_table(
    schema: str | None, table: str, connector: str = "postgresql",
) -> str:
    schema = (schema or "").strip()
    table = (table or "").strip()
    if "." in table and not schema:
        return quote_table_ref(connector, table)
    if schema:
        return quote_table_ref(connector, f"{schema}.{table}")
    return quote_identifier(connector, table)
