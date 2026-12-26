"""Databricks SQL Warehouse introspection (Bug-10553).

Uses the Databricks SQL connector's metadata calls (``schemas``, ``tables``,
``columns``), which work for Unity Catalog and the legacy Hive metastore
alike. The catalog comes from the connection; without one the warehouse's
default catalog is used. Registered in the dispatch tables of
``shared.source_introspection`` and ``shared.source_schema_discovery``.
"""
from __future__ import annotations

import json
import logging
import threading

from shared.error_sanitizer import AuthoredSourceError
from shared.source_executor import (
    QueryTimeoutError, _databricks_connect_with_credentials, _StopAwareCursor,
    execute_introspection_cursor,
)

logger = logging.getLogger(__name__)

_TABLE_CAP = 500
_CONNECTOR = "databricks"


def _catalog(cursor, creds: dict, config: dict) -> str:
    catalog = creds.get("catalog") or (config or {}).get("catalog")
    if catalog:
        return catalog
    # None is a wildcard for connector metadata, not the session's default.
    execute_introspection_cursor(cursor, _CONNECTOR, "SELECT current_catalog()")
    row = cursor.fetchone()
    if not row or not row[0]:
        raise AuthoredSourceError("Databricks did not return the session's default catalog.")
    return str(row[0])


async def _metadata_operation(creds: dict, config: dict, work, label: str):
    """Run one owned Databricks metadata session through the executor timeout owner."""
    from shared.source_executor import _get_source_timeout, _spark_run_with_teardown

    stop = threading.Event()

    def _run(connection):
        cursor = connection.cursor()
        try:
            result = work(_StopAwareCursor(cursor, stop, label))
            # Profiling deliberately soft-fails cardinality errors. A teardown
            # during that probe must still escape instead of returning a partial
            # result or starting the fallback COUNT(*).
            if stop.is_set():
                raise QueryTimeoutError(f"{label} interrupted during metadata work.")
            return result
        finally:
            cursor.close()

    return await _spark_run_with_teardown(
        None,
        _run,
        _get_source_timeout(),
        f"Databricks introspection {label}",
        stop=stop,
        connect=lambda _unused: _databricks_connect_with_credentials(creds, config or {}),
    )


def _rows(cursor) -> list[dict]:
    return [row.asDict() for row in cursor.fetchall()]


async def test_databricks(creds, config):
    def _work(cursor):
        execute_introspection_cursor(cursor, _CONNECTOR, "SELECT 1")
        cursor.fetchall()

    await _metadata_operation(creds, config, _work, "test connection")


async def schemas_databricks(creds, config, **_kw):
    from shared.source_schema_discovery import _capped

    def _work(cursor):
        cursor.schemas(catalog_name=_catalog(cursor, creds, config))
        names = [r.get("TABLE_SCHEM") for r in _rows(cursor)]
        return _capped(sorted(n for n in names if n and n != "information_schema"))

    return await _metadata_operation(creds, config, _work, "schema discovery")


async def discover_tables_databricks(creds, config, *, schema=None, table_filter=None, **_kw):
    def _work(cursor):
        catalog = _catalog(cursor, creds, config)
        cursor.tables(catalog_name=catalog, schema_name=schema)
        rows = [
            r for r in _rows(cursor)
            if r.get("TABLE_SCHEM") != "information_schema"
            and (r.get("TABLE_CAT") or catalog).casefold() == catalog.casefold()
            and (not schema or (r.get("TABLE_SCHEM") or "").casefold() == schema.casefold())
            and (not table_filter or (r.get("TABLE_NAME") or "").casefold() == table_filter.casefold())
        ]
        truncated = len(rows) > _TABLE_CAP
        if truncated:
            logger.warning("Databricks table discovery returned more than %d tables "
                           "(schema=%s); listing is truncated.", _TABLE_CAP, schema or "(all)")
        tables = [
            {
                "schema": r.get("TABLE_SCHEM"),
                "table": r.get("TABLE_NAME"),
                "type": "VIEW" if (r.get("TABLE_TYPE") or "").upper() == "VIEW" else "BASE TABLE",
            }
            for r in rows[:_TABLE_CAP]
        ]
        return tables, truncated

    return await _metadata_operation(creds, config, _work, "table discovery")


def _column_type(row: dict) -> str:
    name = (row.get("TYPE_NAME") or "STRING").lower()
    if name in ("decimal", "numeric") and row.get("COLUMN_SIZE") is not None \
            and row.get("DECIMAL_DIGITS") is not None:
        precision, scale = int(row["COLUMN_SIZE"]), int(row["DECIMAL_DIGITS"])
        if precision <= 0 or not 0 <= scale <= precision:
            raise ValueError(f"Invalid Databricks decimal metadata: precision={precision}, scale={scale}.")
        return f"{name}({precision},{scale})"
    return name


def _read_columns(cursor, creds, config, schema, table, *, catalog=None) -> list[dict]:
    catalog_name = catalog or _catalog(cursor, creds, config)
    if schema is None:
        execute_introspection_cursor(cursor, _CONNECTOR, "SELECT current_schema()")
        row = cursor.fetchone()
        if not row or not row[0]:
            raise AuthoredSourceError("Databricks did not return the session's default schema.")
        schema = str(row[0])
    cursor.columns(catalog_name=catalog_name, schema_name=schema, table_name=table)
    rows = sorted(_rows(cursor), key=lambda r: r.get("ORDINAL_POSITION") or 0)
    # The metadata API accepts patterns even for names in the session catalog.
    target = (catalog_name.casefold(), schema.casefold(), table.casefold())
    return [
        {
            "column_name": r.get("COLUMN_NAME"),
            "data_type": _column_type(r),
            # JDBC metadata: 0 = no nulls, 1 = nullable, 2 = unknown.
            "is_nullable": r.get("NULLABLE") != 0,
        }
        for r in rows
        if r.get("COLUMN_NAME")
        and tuple(str(r.get(key) or "").casefold()
                  for key in ("TABLE_CAT", "TABLE_SCHEM", "TABLE_NAME")) == target
    ]


async def discover_columns_databricks(creds, config, *, schema, table, catalog=None, **_kw):
    return await _metadata_operation(
        creds, config,
        lambda cursor: _read_columns(cursor, creds, config, schema, table, catalog=catalog),
        "column discovery",
    )


async def own_collations_databricks(creds, config, *, schema, table, catalog=None, **_kw) -> dict[str, str]:
    """Compare effective column collations with this connection's session default.

    The text behaviour probes use literals on a new execution session. A table
    may inherit a different default from its schema, so its table default alone
    cannot certify that a column is covered by those probes.
    """
    from shared.connector_qualify import render_source_relation

    ref = render_source_relation(_CONNECTOR, catalog, schema, table)

    def _work(cursor):
        execute_introspection_cursor(cursor, _CONNECTOR, "SELECT collation('')")
        row = cursor.fetchone()
        default = row[0] if row else None
        if not isinstance(default, str) or not default:
            raise AuthoredSourceError("Databricks did not report the session collation.")

        execute_introspection_cursor(
            cursor, _CONNECTOR,
            f"DESCRIBE TABLE EXTENDED {ref} AS JSON",
        )
        row = cursor.fetchone()
        metadata = json.loads(row[0]) if row and isinstance(row[0], str) else None
        if not isinstance(metadata, dict) or not isinstance(metadata.get("columns"), list):
            raise AuthoredSourceError("Databricks did not return column collation metadata.")

        collations = {}
        for column in metadata["columns"]:
            if not isinstance(column, dict) or not isinstance(column.get("name"), str):
                continue
            column_type = column.get("type")
            if not isinstance(column_type, dict):
                collations[column["name"]] = "__unknown__"
                continue
            if column_type.get("name", "").lower() not in {"string", "varchar", "char"}:
                collations[column["name"]] = "__database_default__"
                continue
            identity = column_type.get("collation")
            if not isinstance(identity, str) or not identity:
                collations[column["name"]] = "__unknown__"
            # collation('') is qualified (SYSTEM.BUILTIN.UTF8_BINARY); column
            # metadata names the collation alone (UTF8_BINARY).
            elif identity.rsplit(".", 1)[-1].casefold() == default.rsplit(".", 1)[-1].casefold():
                collations[column["name"]] = "__database_default__"
            else:
                collations[column["name"]] = identity
        return collations

    return await _metadata_operation(creds, config, _work, "column collation discovery")


async def pk_columns_databricks(creds, config, *, schema, table, **_kw) -> set[str] | None:
    # Unity Catalog primary keys are informational and absent from the Hive
    # metastore, so the warehouse cannot be relied on to say "no key".
    # ``None`` means "cannot know": stored key flags are left as they are.
    return None


async def profile_databricks(creds, config, *, schema, table, catalog=None, **_kw):
    from shared.source_introspection import _cardinality_candidates, _cardinality_on_cursor

    def _work(cursor):
        columns = [
            {**c, "approx_distinct": None}
            for c in _read_columns(cursor, creds, config, schema, table, catalog=catalog)
        ]
        candidates = _cardinality_candidates(columns, {"map", "variant"})
        row_count = _cardinality_on_cursor(cursor, _CONNECTOR, schema, table, candidates, catalog=catalog)
        return columns, row_count

    return await _metadata_operation(creds, config, _work, "profile")
