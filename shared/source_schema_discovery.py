"""List the schemas/datasets a source connection can see (Bug-10224).

Schema listing used to be derived from a capped table listing, so an empty
schema never appeared and a truncated table list silently dropped schemas.
This reads each connector's own schema catalogue instead. It runs through the
same policy check, audit and bounded-execution helpers as table discovery in
``shared.source_introspection``.

Response: ``{"schemas": [str, ...], "truncated": bool}``.
"""
from __future__ import annotations

import asyncio
from functools import partial
import logging
from typing import Any

from shared import source_introspection as _si
from shared.error_sanitizer import AuthoredSourceError
from shared.source_introspection_databricks import schemas_databricks as _schemas_databricks
from shared.source_executor import (
    execute_introspection_cursor, execute_introspection_sqlserver, fetch_introspection_pg,
)

logger = logging.getLogger(__name__)

# Display cap; one extra row is fetched to detect truncation (Bug-7169 idiom).
_SCHEMA_CAP = 500
_PG_SYSTEM_SCHEMAS = ("pg_catalog", "information_schema", "pg_toast")
# Bug-10234: SQL Server's built-in schemas by exact name. The fixed database
# roles each own a schema (db_owner, db_datareader, ...); a blanket ``db_%``
# pattern also hid customer schemas such as db_sales.
_SQLSERVER_SYSTEM_SCHEMAS = (
    "sys", "INFORMATION_SCHEMA", "guest",
    "db_owner", "db_accessadmin", "db_securityadmin", "db_ddladmin",
    "db_backupoperator", "db_datareader", "db_datawriter",
    "db_denydatareader", "db_denydatawriter",
)


def _sql_literal_list(names: tuple[str, ...]) -> str:
    """Fixed, code-owned identifiers rendered as a SQL string-literal list."""
    return ", ".join("'" + n.replace("'", "''") + "'" for n in names)


def _capped(names: list[str]) -> tuple[list[str], bool]:
    truncated = len(names) > _SCHEMA_CAP
    return names[:_SCHEMA_CAP], truncated


async def _schemas_pg(creds, config, *, tenant_session=None, project_id=None, connector="postgresql"):
    connection_args = await _si._pg_introspection_connection_args(creds, config, tenant_session, project_id)
    # A literal NOT IN list rather than a bound text[]: Redshift (which
    # shares this path) does not support array parameters.
    rows = await fetch_introspection_pg(
        connection_args,
        "SELECT schema_name FROM information_schema.schemata "
        f"WHERE schema_name NOT IN ({_sql_literal_list(_PG_SYSTEM_SCHEMAS)}) "
        "AND schema_name NOT LIKE 'pg\\_temp%' "
        "AND schema_name NOT LIKE 'pg\\_toast\\_temp%' "
        f"ORDER BY schema_name LIMIT {_SCHEMA_CAP + 1}",
        connector=connector,
    )
    return _capped([r["schema_name"] for r in rows])


async def _schemas_bq(creds, config, **_kw):
    def _run():
        client, project = _si._open_bq_client(creds, config)
        try:
            datasets = list(client.list_datasets(
                project=project, max_results=_SCHEMA_CAP + 1,
                **_si._bq_call_limits(_si._get_source_timeout()),
            ))
            return _capped([d.dataset_id for d in datasets])
        finally:
            client.close()
    return await _si._bounded(_run)


async def _schemas_spark(creds, config, *, tenant_session=None, **_kw):
    defaults = await _si.resolve_spark_thrift_defaults(tenant_session=tenant_session)

    def _run(conn):
        with _si._introspection_client_lifetime(conn.cursor()) as cursor:
            execute_introspection_cursor(cursor, "hadoop_spark", "SHOW DATABASES")
            return _capped(sorted(row[0] for row in cursor.fetchall()))

    return await _si._run_spark_introspection(creds, defaults, _run, "Spark schema discovery")


async def _schemas_snowflake(creds, config, **_kw):
    timeout_s = _si._get_source_timeout()

    def _run(conn):
        with _si._introspection_client_lifetime(conn.cursor()) as cursor:
            execute_introspection_cursor(
                cursor, "snowflake",
                "SELECT schema_name FROM information_schema.schemata "
                "WHERE schema_name NOT IN ('INFORMATION_SCHEMA') "
                f"ORDER BY schema_name LIMIT {_SCHEMA_CAP + 1}",
                timeout=timeout_s,
            )
            names = [row[0] for row in cursor.fetchall()]
            return _capped(names)

    return await _si._run_snowflake_introspection(creds, config, _run, "Snowflake schema discovery")


async def _schemas_sqlserver(creds, config, **_kw):
    dsn = _si._build_sqlserver_dsn(creds, config)
    timeout_s = _si._get_source_timeout()

    async def _run():
        async with _si._sqlserver_introspect_runner(
            dsn, timeout_s, "SQL Server discover schemas",
        ) as (cursor, run):
            await execute_introspection_sqlserver(
                cursor, run,
                f"SELECT TOP {_SCHEMA_CAP + 1} SCHEMA_NAME FROM INFORMATION_SCHEMA.SCHEMATA "
                f"WHERE SCHEMA_NAME NOT IN ({_sql_literal_list(_SQLSERVER_SYSTEM_SCHEMAS)}) "
                "ORDER BY SCHEMA_NAME"
            )
            names = [row[0] for row in await run(cursor.fetchall())]
            return _capped(names)
    return await asyncio.wait_for(_run(), timeout=timeout_s)


_DISCOVER_SCHEMAS_DISPATCH = {
    "postgresql": _schemas_pg,
    "redshift": partial(_schemas_pg, connector="redshift"),
    "bigquery": _schemas_bq,
    "hadoop_spark": _schemas_spark,
    "databricks": _schemas_databricks,
    "snowflake": _schemas_snowflake,
    "sqlserver": _schemas_sqlserver,
}


async def discover_schemas(conn_obj: Any, *, tenant_session: Any = None) -> dict[str, Any]:
    """Every schema/dataset the connection can see, including empty ones."""
    connector = _si._resolve_connector(conn_obj)
    fn = _DISCOVER_SCHEMAS_DISPATCH.get(connector)
    if fn is None:
        raise AuthoredSourceError(f"Unsupported connector type: {connector!r}")
    _si._guard_unconfigured(conn_obj)  # Bug-10551
    creds = _si._decrypt(conn_obj.encrypted_credentials)
    config = conn_obj.config or {}
    project_id = getattr(conn_obj, "project_id", None)
    # Bug-13236: no read-only metadata transaction waits on the source.
    await _si.release_read_only_transaction(tenant_session)
    async with _si._audited_introspection(
        conn_obj, "introspect.discover_schemas",
        tenant_slug=_si.session_tenant_id(tenant_session),
    ):
        names, truncated = await fn(
            creds, config, tenant_session=tenant_session, project_id=project_id,
        )
    if truncated:
        logger.warning(
            "Schema discovery for connection %s returned more than %d schemas; "
            "the list is truncated.", getattr(conn_obj, "id", "?"), _SCHEMA_CAP,
        )
    return {"schemas": list(names), "truncated": bool(truncated)}
