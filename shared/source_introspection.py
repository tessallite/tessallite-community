"""Connector-agnostic source database introspection.

Schema discovery, column discovery, table profiling, and connection testing
are inherently connector-specific (PG uses information_schema, BQ uses
client APIs, Spark uses SHOW/DESCRIBE). This module centralises dispatch so
calling code never branches on connector type.

Supported connectors: ``postgresql``, ``bigquery``, ``hadoop_spark``, ``databricks``,
``redshift``, ``snowflake``, ``sqlserver``.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal, InvalidOperation
from functools import partial
import json
import logging
import re
from string import ascii_lowercase, ascii_uppercase
import threading
import time
from types import SimpleNamespace
from typing import Any

from asyncpg import PostgresError
import sqlglot
from sqlglot import exp

from shared.config.source_db import (
    resolve_source_db_endpoint,
    resolve_spark_thrift_defaults,
)
from shared.connector_qualify import (
    bigquery_dataset_parts,
    extract_dataset,
    identifier_node,
    qualify_table_name,
    quote_identifier,
    quote_literal,
    quote_table_ref,
    render_node,
    registered_relation,
    render_source_relation,
    transpile_preview_sql,
)
from shared.schemas.connection_type import normalize_connection_type
from shared.db.transaction_release import release_read_only_transaction
from shared.dry_run_write_fence import DryRunWriteRefused
from shared.error_sanitizer import AuthoredSourceError
from shared.source_pool import PoolScopeError, SourceTLS, session_tenant_id
from shared.source_executor import (
    QueryTimeoutError,
    _audit_context,
    _audit_log,
    _build_sqlserver_dsn,
    _guard_unconfigured,
    connection_credentials_missing,
    unconfigured_connection_message,
    _get_source_timeout,
    _open_snowflake,
    _stop_snowflake_statements,
    _source_cleanup_boundary,
    _bq_job_config,
    _bq_call_limits,
    describe_introspection_snowflake,
    execute_introspection_cursor,
    execute_introspection_sqlserver,
    fetch_introspection_bigquery as _bq_profile_rows,
    fetch_introspection_pg,
    introspection_audit_context,
    open_introspection_pg_snapshot,
    _run_ddl_bounded,
    _open_spark_with_credentials,
    open_introspection_bigquery as _open_bq_client,
    open_introspection_sqlserver as _sqlserver_introspect_runner,
    _spark_run_with_teardown,
    _StopAwareCursor,
)

from shared.source_introspection_databricks import (
    discover_columns_databricks,
    discover_tables_databricks,
    own_collations_databricks,
    pk_columns_databricks,
    profile_databricks,
    test_databricks,
)

logger = logging.getLogger(__name__)


async def session_qualified_table(source, connector: str, name: str, *, registered: bool) -> str:
    """Complete partial catalog names with the defaults of this checkout."""
    parts = name.split(".")
    if connector == "snowflake" and registered and len(parts) == 1:
        # SELECT searches the session path (possibly across databases).
        # DDL/DML instead uses the current schema.
        for database, schema in _snowflake_search_path(await source.fetch_scalar("SELECT CURRENT_SCHEMAS()")):
            view = _column_catalog_view(connector, database, "TABLES")
            if await source.fetch_scalar(
                f"SELECT 1 FROM {view} WHERE TABLE_SCHEMA = {quote_literal(connector, schema)} "
                f"AND TABLE_NAME = {quote_literal(connector, name)}"
            ):
                return f"{database}.{schema}.{name}"
        raise AuthoredSourceError("Snowflake did not resolve the table on the search path.")
    row = await source.fetch_one(
        "SELECT CURRENT_DATABASE(), CURRENT_SCHEMA()" if connector == "snowflake"
        else "SELECT current_catalog(), current_schema()"
    )
    if row:
        database, schema = row.values()
        if database and (len(parts) == 2 or schema):
            return f"{database}.{name}" if len(parts) == 2 else f"{database}.{schema}.{name}"
    raise AuthoredSourceError("The source did not identify the current catalog and schema.")


async def sqlserver_table_location(source, name: str, *, allow_missing: bool) -> str:
    """Resolve under the database user, retaining the slot across a drop/create."""
    parts = name.split(".")
    if not 1 <= len(parts) <= 3 or not all(parts):
        raise AuthoredSourceError("Invalid SQL Server relation.")
    # OBJECT_ID applies the user's default schema and dbo fallback. Object
    # IDs are database-local, so qualify both reverse lookups with the DB ID.
    database = "DB_ID(?)" if len(parts) == 3 else "DB_ID()"
    row = await source.fetch_one(
        "SELECT DB_NAME(d.db_id) AS database_name, SCHEMA_NAME() AS default_schema, "
        "OBJECT_SCHEMA_NAME(d.obj_id, d.db_id) AS schema_name, "
        "OBJECT_NAME(d.obj_id, d.db_id) AS table_name, d.obj_id "
        f"FROM (SELECT OBJECT_ID(?) AS obj_id, {database} AS db_id) AS d",
        render_node(registered_relation(name), "sqlserver"), *parts[:-2],
    )
    if row and row["database_name"]:
        schema, table = row["schema_name"], row["table_name"]
        if allow_missing and row["obj_id"] is None:
            schema = parts[-2] if len(parts) >= 2 else row["default_schema"]
            table = parts[-1]
        if schema and table:
            return f"{row['database_name']}.{schema}.{table}"
    raise AuthoredSourceError("SQL Server could not identify the database and relation.")


async def postgres_family_table_location(
    source, connector: str, name: str, *, allow_missing: bool = False,
) -> tuple[dict, str]:
    """Resolve the database and relation slot as seen by this source session.

    The slot survives a drop/create. PostgreSQL resolves search paths and
    identifier truncation in its catalogue. Redshift resolves quoted names
    according to the session's effective identifier setting.
    """
    if connector == "postgresql":
        row = await source.fetch_one("""
            WITH input AS (
                SELECT pg_catalog.parse_ident($1) AS parts, pg_catalog.to_regclass($1) AS relation
            )
            SELECT control.system_identifier::text AS system_id, db.oid::text AS database_id,
                   db.datname AS database_name,
                   COALESCE(ns.nspname, parts[cardinality(parts) - 1]::name,
                            pg_catalog.current_schema())::text AS schema_name,
                   COALESCE(rel.relname, parts[cardinality(parts)]::name)::text AS table_name
            FROM input
            CROSS JOIN pg_catalog.pg_control_system() AS control
            JOIN pg_catalog.pg_database AS db ON db.datname = pg_catalog.current_database()
            LEFT JOIN pg_catalog.pg_class AS rel ON rel.oid = input.relation
            LEFT JOIN pg_catalog.pg_namespace AS ns ON ns.oid = rel.relnamespace
        """, quote_table_ref(connector, name))
        if row and all(row.get(key) for key in ("system_id", "database_id", "database_name", "schema_name", "table_name")):
            return (
                {key: row[key] for key in ("system_id", "database_id")},
                f"{row['database_name']}.{row['schema_name']}.{row['table_name']}",
            )
    elif connector == "redshift":
        row = await source.fetch_one(
            "SELECT current_namespace AS namespace_id, current_database() AS database_name, "
            "current_schema() AS schema_name"
        )
        setting = await source.fetch_one("SHOW enable_case_sensitive_identifier")
        mode = str((setting or {}).get("enable_case_sensitive_identifier", "")).strip().lower()
        parts = name.split(".")
        if row and row.get("namespace_id") and mode in {"on", "off", "true", "false"} and len(parts) <= 3:
            # Redshift folds ASCII only. Session-supplied catalog names already
            # have their physical spelling, even in a case-insensitive session.
            if mode in {"off", "false"}:
                parts = [part.translate(str.maketrans(ascii_uppercase, ascii_lowercase)) for part in parts]
            if len(parts) == 1:
                match = await _redshift_search_path_table(source.fetch, name)
                if match:
                    parts = list(match)
                elif allow_missing:
                    parts.insert(0, row["schema_name"])
                else:
                    raise AuthoredSourceError("Redshift did not resolve the table on the search path.")
            if len(parts) == 2:
                parts.insert(0, row["database_name"])
            if all(parts):
                return {"namespace_id": row["namespace_id"].strip(), "database": parts[0]}, ".".join(parts)
    raise AuthoredSourceError("The source did not identify the database and relation.")

# F-014-05 / G-014-02: truncation is a structured flag, never a fake table row.
TRUNCATION_SCHEMA = "__tessallite__"
TRUNCATION_TABLE = "__truncated__"


def is_truncation_marker(row: Any) -> bool:
    """True for the reserved Tessallite truncation sentinel, never a real table.

    Bug-9290: a customer table named ``__truncated__`` in a normal schema
    (e.g. ``public``) is selectable. Match the reserved schema
    ``__tessallite__``, plus ``type==NOTICE`` which is not a real catalogue
    ``table_type`` (PG/BQ/Snowflake/Spark use BASE TABLE / VIEW / TABLE).
    """
    if not isinstance(row, dict):
        return False
    return row.get("schema") == TRUNCATION_SCHEMA or row.get("type") == "NOTICE"


def is_truncation_profile_ref(schema: str | None, table: str | None) -> bool:
    """Profile must refuse only the reserved namespace (Bug-9290 / F-CP07-R1-01).

    *table* is accepted so callers pass the pair; the name ``__truncated__``
    alone is not a sentinel.
    """
    del table
    return schema == TRUNCATION_SCHEMA


def normalize_discover_payload(raw: Any) -> dict[str, Any]:
    """Return ``{tables, truncated}`` and strip any leftover sentinel row."""
    if isinstance(raw, tuple) and len(raw) == 2:
        tables_raw, truncated_flag = raw
        original = list(tables_raw or [])
        truncated = bool(truncated_flag) or any(is_truncation_marker(t) for t in original)
        tables = [t for t in original if isinstance(t, dict) and not is_truncation_marker(t)]
        return {"tables": tables, "truncated": truncated}
    if isinstance(raw, dict) and "tables" in raw:
        original = list(raw.get("tables") or [])
        truncated = bool(raw.get("truncated")) or any(is_truncation_marker(t) for t in original)
        tables = [t for t in original if isinstance(t, dict) and not is_truncation_marker(t)]
        return {"tables": tables, "truncated": truncated}
    if isinstance(raw, list):
        truncated = any(is_truncation_marker(t) for t in raw)
        tables = [t for t in raw if isinstance(t, dict) and not is_truncation_marker(t)]
        return {"tables": tables, "truncated": truncated}
    return {"tables": [], "truncated": False}


def _redact_secrets_in_error(detail: str, creds: dict | None) -> str:
    """Strip known credential VALUES from a driver error (F-014-10).

    Keeps the rest of the message so Test Connection stays honest (C10). Live
    drivers were not shown to embed passwords on this tip; this fires only when
    the secret string actually appears (SQL Server DSN ``PWD=`` is the plausible
    case).
    """
    if not detail:
        return detail
    redacted = detail
    from shared.schemas.domains.tenants_projects import _is_sensitive_key

    def _walk(node: Any) -> list[str]:
        found: list[str] = []
        if isinstance(node, dict):
            for key, value in node.items():
                if _is_sensitive_key(str(key)) and isinstance(value, str) and len(value) >= 2:
                    found.append(value)
                found.extend(_walk(value))
        elif isinstance(node, list):
            for item in node:
                found.extend(_walk(item))
        return found

    for secret in _walk(creds or {}):
        if secret and secret in redacted:
            redacted = redacted.replace(secret, "***")
    import re
    redacted = re.sub(r"(?i)\b(PWD|PASSWORD)\s*=\s*[^;]+", r"\1=***", redacted)
    return redacted


def _decrypt(encrypted: bytes) -> dict:
    from shared.security.credential_crypto import decrypt_json
    return decrypt_json(encrypted)


def _resolve_connector(conn_obj: Any) -> str:
    return normalize_connection_type((conn_obj.connection_type or "").lower()) or "unknown"


def _introspect_scope(tenant_session: Any, project_id: Any) -> str:
    """Fail-closed tenant scope for pooled introspection connections (Bug-8039).

    The canonical tenant boundary is the tenant slug read from the tenant-bound
    session (``session.info['tenant_id']``) — NOT ``project_id``, which is a
    per-tenant-schema UUID that can collide across tenants. Introspection is
    always invoked under an authenticated, tenant-scoped session (the model- and
    query-router endpoints use ``get_tenant_db``), so the tenant is available
    even for a pre-save draft test-before-save. A missing tenant raises
    :class:`PoolScopeError` rather than sharing a pool across tenants.
    """
    from shared.source_pool import build_pool_scope, session_tenant_id
    return build_pool_scope(
        session_tenant_id(tenant_session),
        project_id=project_id,
        conn_id="introspect",
    )


async def _pg_introspection_connection_args(creds, config, tenant_session, project_id):
    host, port, database = await resolve_source_db_endpoint(
        creds, config, tenant_session=tenant_session, project_id=project_id,
    )
    return (
        _introspect_scope(tenant_session, project_id), host, port, database,
        creds.get("user") or creds.get("username", ""), creds.get("password", ""),
        SourceTLS.from_connection(config, creds),
    )


@contextmanager
def _introspection_client_lifetime(client: Any):
    """Close an owned source client without masking its operation failure."""
    operation_error: BaseException | None = None
    try:
        yield client
    except BaseException as exc:
        operation_error = exc
        raise
    finally:
        try:
            client.close()
        except BaseException as close_error:
            if operation_error is None:
                raise
            logger.warning(
                "Source client close failed while preserving %s (%s)",
                type(operation_error).__name__, type(close_error).__name__,
            )


def _spark_introspection_connect(creds: dict, defaults: dict):
    """Open introspection through the source executor's Spark auth contract."""
    resolved = {
        "port": defaults["port"],
        "database": defaults["database"],
        "auth_method": defaults["auth_mode"],
        **creds,
    }
    return _open_spark_with_credentials(resolved)


async def _bounded(run_fn):
    """Bound synchronous SDK catalogue requests that do not submit SQL."""
    return await asyncio.wait_for(
        asyncio.to_thread(run_fn), timeout=_get_source_timeout(),
    )


async def _run_spark_introspection(creds, defaults, work, label, *, stop=None):
    return await _spark_run_with_teardown(
        None, work, _get_source_timeout(), label, stop=stop,
        connect=lambda _unused: (
            _open_spark_with_credentials(creds) if defaults is None
            else _spark_introspection_connect(creds, defaults)
        ),
    )


async def _run_snowflake_introspection(creds, config, work, label, *, stop=None):
    timeout_s = _get_source_timeout()
    return await _spark_run_with_teardown(
        None, work, timeout_s, label, stop=stop,
        connect=lambda _unused: _open_snowflake(
            creds, config, login_timeout=timeout_s, network_timeout=timeout_s, paramstyle="qmark",
        ),
        stop_statements=_stop_snowflake_statements,
    )


@asynccontextmanager
async def _audited_introspection(
    conn_obj: Any, operation: str, *, tenant_slug: str | None = None,
):
    """Audit the public operation and carry attribution to each executor call."""
    context = _audit_context(conn_obj, "introspect", tenant_slug=tenant_slug)
    _audit_log(f"{operation}.start", "", context=context)
    started = time.monotonic()
    try:
        with introspection_audit_context(context):
            yield
    except BaseException as exc:
        _audit_log(
            f"{operation}.end", "",
            context={
                **context,
                "outcome": "error",
                "error": type(exc).__name__,
                "duration_ms": int((time.monotonic() - started) * 1000),
            },
        )
        raise
    _audit_log(
        f"{operation}.end", "",
        context={
            **context,
            "outcome": "ok",
            "duration_ms": int((time.monotonic() - started) * 1000),
        },
    )


# ---------------------------------------------------------------------------
# Connection testing
# ---------------------------------------------------------------------------

async def _test_pg(creds, config, *, connector, tenant_session=None, project_id=None):
    connection_args = await _pg_introspection_connection_args(creds, config, tenant_session, project_id)
    await fetch_introspection_pg(connection_args, "SELECT 1", connector=connector, fresh=True)


async def _test_bq(creds, config):
    def _run():
        client, _ = _open_bq_client(creds, config, use_key_project=True)
        with _introspection_client_lifetime(client):
            list(client.list_datasets(max_results=1, **_bq_call_limits(_get_source_timeout())))
    await _bounded(_run)


async def _test_spark(creds, config, *, tenant_session=None):
    def _run(conn):
        with _introspection_client_lifetime(conn.cursor()) as cursor:
            execute_introspection_cursor(cursor, "hadoop_spark", "SELECT 1")

    spark_defaults = await resolve_spark_thrift_defaults(tenant_session=tenant_session)
    await _run_spark_introspection(creds, spark_defaults, _run, "Spark connection test")


async def _test_snowflake(creds, config):
    timeout_s = _get_source_timeout()

    def _run(conn):
        with _introspection_client_lifetime(conn.cursor()) as cursor:
            execute_introspection_cursor(cursor, "snowflake", "SELECT 1", timeout=timeout_s)

    await _run_snowflake_introspection(creds, config, _run, "Snowflake connection test")


async def _test_sqlserver(creds, config):
    dsn = _build_sqlserver_dsn(creds, config)
    timeout_s = _get_source_timeout()
    async def _run():
        async with _sqlserver_introspect_runner(dsn, timeout_s, "SQL Server test") as (cursor, run):
            await execute_introspection_sqlserver(cursor, run, "SELECT 1")

    await asyncio.wait_for(_run(), timeout=timeout_s)


_TEST_DISPATCH = {
    "postgresql": _test_pg,
    "bigquery": _test_bq,
    "hadoop_spark": _test_spark,
    "databricks": test_databricks,
    "redshift": _test_pg,
    "snowflake": _test_snowflake,
    "sqlserver": _test_sqlserver,
}


async def test_connection(
    conn_obj: Any,
    *,
    tenant_session: Any = None,
) -> tuple[bool, str | None]:
    """Test connectivity using a ``ProjectConnection`` object.

    Returns ``(ok, error_detail)``. Error detail is ``None`` on success.
    """
    # Bug-10551: a connection without stored credentials is a clear
    # connection error, not the connector library's parsing failure.
    if connection_credentials_missing(conn_obj):
        return False, unconfigured_connection_message(conn_obj)
    connector = _resolve_connector(conn_obj)
    creds = _decrypt(conn_obj.encrypted_credentials)
    config = conn_obj.config or {}
    async with _audited_introspection(conn_obj, "introspect.test", tenant_slug=session_tenant_id(tenant_session)):
        return await test_connection_raw(
            connector, creds, config,
            tenant_session=tenant_session,
            project_id=getattr(conn_obj, "project_id", None),
        )


async def test_connection_raw(
    connector: str,
    creds: dict,
    config: dict,
    *,
    tenant_session: Any = None,
    project_id: Any = None,
) -> tuple[bool, str | None]:
    """Test connectivity using raw (already-decrypted) credentials.

    Returns ``(ok, error_detail)``. Error detail is ``None`` on success.
    """
    connector = normalize_connection_type(connector) or connector
    fn = _TEST_DISPATCH.get(connector)
    if fn is None:
        return False, f"Unsupported connection type: {connector}"

    # Bug-13236: no read-only metadata transaction waits on the source.
    await release_read_only_transaction(tenant_session)
    context = _audit_context(
        SimpleNamespace(connection_type=connector, project_id=project_id),
        "introspect", tenant_slug=session_tenant_id(tenant_session),
    )
    try:
        with introspection_audit_context(context, inherit=True):
            if connector in ("postgresql", "redshift"):
                await fn(creds, config, connector=connector, tenant_session=tenant_session, project_id=project_id)
            elif connector == "hadoop_spark":
                await fn(creds, config, tenant_session=tenant_session)
            else:
                await fn(creds, config)
    except (asyncio.TimeoutError, QueryTimeoutError):
        # F-014-08: a firewalled/black-holed host no longer hangs the worker —
        # the bounded introspection call raises TimeoutError; give the user a
        # clear message rather than the empty string a bare TimeoutError carries.
        return False, (
            f"Connection test timed out after {_get_source_timeout()}s — the "
            "host may be unreachable or blocked by a firewall."
        )
    except PoolScopeError:
        # Bug-8039: an internal fail-closed guard (no tenant scope) is not a
        # connectivity failure — do not surface its developer-facing text as the
        # user's "Test Connection" detail. This should not be reachable (callers
        # pass a tenant-bound session) but is caught defensively.
        logger.error("Connection test invoked without a tenant scope", exc_info=True)
        return False, (
            "Connection test could not run in this context. Please retry from the "
            "connection editor."
        )
    except Exception as exc:
        return False, _redact_secrets_in_error(str(exc), creds)

    return True, None


# ---------------------------------------------------------------------------
# Discover tables
# ---------------------------------------------------------------------------

async def _discover_tables_pg(creds, config, *, schema=None, table_filter=None,
                               tenant_session=None, project_id=None, connector="postgresql"):
    connection_args = await _pg_introspection_connection_args(creds, config, tenant_session, project_id)
    if connector == "redshift":
        catalogue = "svv_tables"
    else:
        catalogue = (
            "(SELECT table_schema, table_name, table_type FROM information_schema.tables "
            "UNION ALL SELECT n.nspname, c.relname, 'MATERIALIZED VIEW' "
            "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind = 'm' AND pg_catalog.has_schema_privilege(n.oid, 'USAGE') "
            "AND pg_catalog.has_any_column_privilege(c.oid, 'SELECT')) AS relations"
        )
    sql = (
        f"SELECT table_schema, table_name, table_type FROM {catalogue} "
        "WHERE table_schema NOT IN ('pg_catalog', 'information_schema') "
    )
    args = []
    if connector == "redshift":
        sql += "AND table_catalog = current_database() "
    for field, value in (("table_schema", schema), ("table_name", table_filter)):
        if value:
            args.append(value)
            sql += f"AND {field} = ${len(args)} "
    sql += "ORDER BY table_schema, table_name LIMIT 501"
    rows = await fetch_introspection_pg(connection_args, sql, *args, connector=connector)
    # Bug-7169: detect truncation and warn. The extra +1 row over the
    # display cap is fetched solely to detect the boundary.
    truncated = len(rows) > 500
    if truncated:
        logger.warning(
            "Bug-7169: PostgreSQL/Redshift table discovery returned "
            "500+ results (schema=%s); listing is truncated.",
            schema or "(all)",
        )
        rows = rows[:500]
    result = [
        {"schema": r["table_schema"], "table": r["table_name"], "type": r["table_type"]}
        for r in rows
    ]
    return result, truncated


async def _discover_tables_bq(creds, config, *, schema=None, table_filter=None, **_kw):
    def _run():
        # F-014-03: resolve project via config -> creds -> service-account.
        client, project = _open_bq_client(creds, config)
        with _introspection_client_lifetime(client):
            truncated = False
            if not schema:
                datasets = list(client.list_datasets(project=project, max_results=51, **_bq_call_limits(_get_source_timeout())))
                # Bug-7169: detect dataset-level truncation.
                if len(datasets) > 50:
                    logger.warning(
                        "Bug-7169: BigQuery dataset discovery returned 50+ "
                        "datasets (project=%s); listing is truncated.",
                        project,
                    )
                    datasets = datasets[:50]
                    truncated = True
            else:
                project, bq_dataset = bigquery_dataset_parts(project, schema)
                datasets = [client.dataset(bq_dataset, project=project)]
            tables = []
            for ds_ref in datasets:
                ds_id = ds_ref.dataset_id if hasattr(ds_ref, "dataset_id") else str(ds_ref)
                limits = _bq_call_limits(_get_source_timeout())
                if table_filter:
                    # One bounded lookup, even in a dataset with millions of tables.
                    from google.api_core.exceptions import NotFound
                    ref = client.dataset(ds_id, project=project).table(table_filter)
                    try:
                        ds_tables = [client.get_table(ref, **limits)]
                    except NotFound:
                        continue
                else:
                    ds_tables = list(client.list_tables(f"{project}.{ds_id}", max_results=201, **limits))
                if len(ds_tables) > 200:
                    logger.warning(
                        "Bug-7169: BigQuery table discovery in dataset %s "
                        "returned 200+ tables; listing is truncated.",
                        ds_id,
                    )
                    truncated = True
                    ds_tables = ds_tables[:200]
                for tbl in ds_tables:
                    tables.append({
                        "schema": schema or ds_id,
                        "table": tbl.table_id,
                        "type": tbl.table_type,
                    })
        return tables, truncated
    return await _bounded(_run)


async def _discover_tables_spark(creds, config, *, schema=None, table_filter=None,
                                  tenant_session=None, **_kw):
    spark_defaults = await resolve_spark_thrift_defaults(tenant_session=tenant_session)

    def _run(conn):
        with _introspection_client_lifetime(conn.cursor()) as cursor:
            db_name = schema or creds.get("database", spark_defaults["database"])
            execute_introspection_cursor(
                cursor, "hadoop_spark", f"SHOW TABLES IN {quote_identifier('hadoop_spark', db_name)}",
            )
            tables = []
            for row in cursor.fetchall():
                name = row[0] if len(row) == 1 else row[1]
                if table_filter and name != table_filter:
                    continue
                tables.append({
                    "schema": db_name,
                    "table": name,
                    "type": "BASE TABLE",
                })
            return tables, False
    return await _run_spark_introspection(creds, spark_defaults, _run, "Spark table discovery")


async def _discover_tables_snowflake(creds, config, *, schema=None, table_filter=None, **_kw):
    timeout_s = _get_source_timeout()

    def _run(conn):
        with _introspection_client_lifetime(conn.cursor()) as cursor:
            sql = (
                "SELECT table_schema, table_name, table_type FROM information_schema.tables "
                "WHERE table_schema NOT IN ('INFORMATION_SCHEMA') "
            )
            args = []
            if schema:
                sql += "AND table_schema = ? "
                args.append(schema)
            if table_filter:
                sql += "AND table_name = ? "
                args.append(table_filter)
            sql += "ORDER BY table_schema, table_name LIMIT 501"
            parameters = (tuple(args),) if args else ()
            execute_introspection_cursor(cursor, "snowflake", sql, *parameters, timeout=timeout_s)
            rows = cursor.fetchall()
            # Bug-7169: detect truncation (fetch 501, display 500).
            truncated = len(rows) > 500
            if truncated:
                logger.warning(
                    "Bug-7169: Snowflake table discovery returned 500+ "
                    "results (schema=%s); listing is truncated.",
                    schema or "(all)",
                )
                rows = rows[:500]
            tables = [
                {"schema": row[0], "table": row[1], "type": row[2]}
                for row in rows
            ]
            return tables, truncated
    return await _run_snowflake_introspection(creds, config, _run, "Snowflake table discovery")


async def _discover_tables_sqlserver(creds, config, *, schema=None, table_filter=None, **_kw):
    dsn = _build_sqlserver_dsn(creds, config)
    timeout_s = _get_source_timeout()

    async def _run():
        async with _sqlserver_introspect_runner(dsn, timeout_s, "SQL Server discover tables") as (cursor, run):
            sql = "SELECT TOP 501 TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE FROM INFORMATION_SCHEMA.TABLES "
            args = []
            if schema:
                sql += "WHERE TABLE_SCHEMA = ? "
                args.append(schema)
            else:
                sql += "WHERE TABLE_SCHEMA NOT IN ('sys', 'INFORMATION_SCHEMA') "
            if table_filter:
                sql += "AND TABLE_NAME = ? "
                args.append(table_filter)
            sql += "ORDER BY TABLE_SCHEMA, TABLE_NAME"
            parameters = (tuple(args),) if args else ()
            await execute_introspection_sqlserver(cursor, run, sql, *parameters)
            rows = await run(cursor.fetchall())
            truncated = len(rows) > 500
            if truncated:
                logger.warning(
                    "Bug-7169: SQL Server table discovery returned 500+ "
                    "results (schema=%s); listing is truncated.",
                    schema or "(all)",
                )
                rows = rows[:500]
            tables = [
                {"schema": row[0], "table": row[1], "type": row[2]}
                for row in rows
            ]
            return tables, truncated

    return await asyncio.wait_for(_run(), timeout=timeout_s)


_DISCOVER_TABLES_DISPATCH = {
    "postgresql": _discover_tables_pg,
    "bigquery": _discover_tables_bq,
    "hadoop_spark": _discover_tables_spark,
    "databricks": discover_tables_databricks,
    "redshift": partial(_discover_tables_pg, connector="redshift"),
    "snowflake": _discover_tables_snowflake,
    "sqlserver": _discover_tables_sqlserver,
}


async def discover_tables(
    conn_obj: Any,
    *,
    schema: str | None = None,
    table_filter: str | None = None,
    tenant_session: Any = None,
) -> dict[str, Any]:
    """Return tables from the source database.

    Response: ``{"tables": [{"schema", "table", "type"}], "truncated": bool}``.
    Truncation is a flag (F-014-05 / G-014-02), never a selectable sentinel row.
    """
    connector = _resolve_connector(conn_obj)
    fn = _DISCOVER_TABLES_DISPATCH.get(connector)
    if fn is None:
        raise AuthoredSourceError(f"Unsupported connector type: {connector!r}")

    _guard_unconfigured(conn_obj)  # Bug-10551
    creds = _decrypt(conn_obj.encrypted_credentials)
    config = conn_obj.config or {}
    # Bug-13236: no read-only metadata transaction waits on the source.
    await release_read_only_transaction(tenant_session)
    async with _audited_introspection(conn_obj, "introspect.discover_tables", tenant_slug=session_tenant_id(tenant_session)):
        raw = await fn(
            creds, config,
            schema=schema, table_filter=table_filter,
            tenant_session=tenant_session,
            project_id=getattr(conn_obj, "project_id", None),
        )
        return normalize_discover_payload(raw)


# ---------------------------------------------------------------------------
# Discover columns
# ---------------------------------------------------------------------------

def _catalogue_column_type(row, precision: int | None = None, scale: int | None = None) -> str:
    """Keep catalogue decimal bounds in discovered and profiled model columns.

    Both discovery and profiling feed persisted ModelColumn.data_type, which
    the deployed snapshot carries unchanged to numeric expression binding.
    Unbounded PostgreSQL numeric remains unbounded.
    """
    if isinstance(row, str):
        dtype = row
        postgres_bit = False
    else:
        dtype = row["data_type"]
        precision, scale = row["numeric_precision"], row["numeric_scale"]
        postgres_bit = True
    # Bare PostgreSQL bit denotes a bit string, unlike SQL Server's Boolean.
    if postgres_bit and dtype == "bit":
        return "bit varying"
    if dtype.lower() in {"numeric", "decimal", "number", "bignumeric", "bigdecimal"}:
        if precision is not None and scale is not None:
            return f"{dtype}({int(precision)},{int(scale)})"
    return dtype


def _bq_column_type(field) -> str:
    return _catalogue_column_type(
        field.field_type, getattr(field, "precision", None), getattr(field, "scale", None) or 0,
    )


async def _discover_columns_pg(creds, config, *, schema, table, catalog=None,
                                tenant_session=None, project_id=None, connector="postgresql"):
    connection_args = await _pg_introspection_connection_args(creds, config, tenant_session, project_id)
    return await _pg_columns(connection_args, schema, table, connector=connector, catalog=catalog)


def _redshift_identifier(parameter: str) -> str:
    # Governed SQL quotes these identifiers. Redshift still folds ASCII
    # letters when the session has case-sensitive identifiers disabled.
    return (
        "CASE WHEN pg_catalog.current_setting('enable_case_sensitive_identifier') IN ('on', 'true') "
        f"THEN {parameter}::varchar ELSE translate({parameter}::varchar, "
        "'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz') END"
    )


async def _redshift_search_path_table(fetch, table: str) -> tuple[str, str] | None:
    # Resolve against relations before consulting column privileges. Otherwise
    # an inaccessible table could be skipped in favour of a later homonym.
    rows = await fetch(
        "SELECT n.nspname AS schema_name, c.relname AS table_name, "
        "pg_catalog.array_to_string(pg_catalog.current_schemas(true), chr(31)) AS search_path "
        "FROM pg_catalog.pg_class AS c "
        "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
        f"WHERE c.relname = {_redshift_identifier('$1')}",
        table,
    )
    if not rows:
        return None
    # Redshift cannot cast the array; a control character keeps any name whole.
    path = rows[0]["search_path"].split("\x1f")
    names = {row["schema_name"]: row["table_name"] for row in rows}
    return next(((schema, names[schema]) for schema in path if schema in names), None)


async def _redshift_session_relation(creds, config, tenant_session, project_id, table: str):
    """Resolve a bare Redshift name to the schema its session search path reads."""
    connection_args = await _pg_introspection_connection_args(creds, config, tenant_session, project_id)
    fetch = partial(fetch_introspection_pg, connection_args, connector="redshift")
    return await _redshift_search_path_table(fetch, table)


async def _pg_family_bare_relation(connector, creds, config, tenant_session, project_id, table: str):
    """The ``(schema, table)`` governed queries read for a bare name, or ``None`` when there is none.

    A ``None`` schema means the connection configures no schema: the session's own search path applies.
    """
    if connector == "redshift":
        return await _redshift_session_relation(creds, config, tenant_session, project_id, table)
    path = config.get("schema") or config.get("dataset")
    if not path:
        return None, table
    args = await _pg_introspection_connection_args(creds, config, tenant_session, project_id)
    expression, parameter = _pg_schema_expression(None, table)
    rows = await fetch_introspection_pg(
        args, f"SELECT {expression} AS schema_name", parameter,
        connector=connector, search_path_schema=path,
    )
    return (rows[0]["schema_name"], table) if rows and rows[0]["schema_name"] else None


def _pg_schema_expression(schema: str | None, table: str) -> tuple[str, str]:
    if schema is not None:
        return "$1", schema
    # The first schema on the session search path need not contain the table.
    return (
        "(SELECT n.nspname FROM pg_catalog.pg_class AS c "
        "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE c.oid = pg_catalog.to_regclass(pg_catalog.quote_ident($1)))",
        table,
    )


def _pg_materialized_view_attributes(schema_expression: str) -> str:
    # Materialized views are absent from information_schema.columns.
    return (
        "FROM pg_catalog.pg_class AS c "
        "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
        "JOIN pg_catalog.pg_attribute AS a ON a.attrelid = c.oid "
        f"WHERE n.nspname = {schema_expression} AND c.relname = $2 "
        "AND c.relkind = 'm' AND a.attnum > 0 AND NOT a.attisdropped "
        "AND pg_catalog.has_schema_privilege(n.oid, 'USAGE') "
        "AND pg_catalog.has_column_privilege(c.oid, a.attnum, 'SELECT')"
    )


async def _pg_columns(connection_args, schema, table, *, connector, catalog=None):
    if connector == "redshift":
        # Let Redshift resolve every qualified part using the session's case
        # rules. The local information_schema also cannot read across databases.
        ref = render_source_relation("redshift", catalog, schema, table)
        rows = await fetch_introspection_pg(
            connection_args, f"SHOW COLUMNS FROM TABLE {ref}", connector=connector,
        )
        return _catalogue_columns(rows)

    schema_expression, schema_parameter = _pg_schema_expression(schema, table)
    parameters = [schema_parameter, table]
    catalog_filter = ""
    if catalog is not None:
        catalog_filter = " AND table_catalog = $3"
        parameters.append(catalog)
    view_catalog_filter = " AND pg_catalog.current_database() = $3" if catalog is not None else ""
    rows = await fetch_introspection_pg(
        connection_args,
        "SELECT column_name, CASE WHEN data_type = 'bit' "
        "THEN COALESCE('bit(' || character_maximum_length || ')', 'bit varying') "
        "ELSE data_type END AS data_type, is_nullable, numeric_precision, numeric_scale, ordinal_position "
        "FROM information_schema.columns "
        f"WHERE table_schema = {schema_expression} AND table_name = $2{catalog_filter} "
        "UNION ALL SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod), "
        "CASE WHEN a.attnotnull THEN 'NO' ELSE 'YES' END, NULL, NULL, a.attnum "
        f"{_pg_materialized_view_attributes(schema_expression)}{view_catalog_filter} "
        "ORDER BY ordinal_position",
        *parameters, connector=connector,
    )
    return _catalogue_columns(rows)


def _catalogue_columns(rows):
    return [
        {
            "column_name": r["column_name"],
            "data_type": _catalogue_column_type(r),
            "is_nullable": r["is_nullable"] == "YES",
        }
        for r in rows
    ]


async def _discover_columns_bq(creds, config, *, schema, table, catalog=None, **_kw):
    if schema is None:
        raise AuthoredSourceError("BigQuery physical table names require a dataset.")

    def _run():
        # F-014-03: resolve project via config -> creds -> service-account.
        client, project = _open_bq_client(creds, config)
        with _introspection_client_lifetime(client):
            table_ref = qualify_table_name("bigquery", table, schema=schema, project_id=catalog or project)
            bq_table = client.get_table(table_ref, **_bq_call_limits(_get_source_timeout()))
            columns = [
                {
                    "column_name": f.name,
                    "data_type": _bq_column_type(f),
                    "is_nullable": f.mode != "REQUIRED",
                }
                for f in bq_table.schema
            ]
        return columns
    return await _bounded(_run)


async def _discover_columns_spark(creds, config, *, schema, table, catalog=None,
                                   tenant_session=None, **_kw):
    spark_defaults = await _spark_column_discovery_defaults(schema, tenant_session)

    def read_columns(conn):
        return _spark_relation_columns(conn, catalog, schema, table)

    return await _run_spark_introspection(creds, spark_defaults, read_columns, "Spark column discovery")


def _spark_relation_columns(conn, catalog: str | None, schema: str | None, table: str) -> list[dict]:
    if catalog is None:
        return _spark_catalog_columns(conn, schema, table)
    # Thrift GetColumns reads the Hive metastore regardless of catalogName.
    # Ask Spark to resolve the exact relation through its SQL analyzer.
    ref = render_source_relation("hadoop_spark", catalog, schema, table)
    with _introspection_client_lifetime(conn.cursor()) as cursor:
        execute_introspection_cursor(cursor, "hadoop_spark", f"DESCRIBE TABLE {ref}")
        columns = []
        for name, data_type, _comment in cursor.fetchall():
            if not data_type:
                break  # Spark appends a separate partition-information section.
            # The description gives types but no proof of NOT NULL.
            columns.append({"column_name": name, "data_type": data_type, "is_nullable": True})
        return columns


async def _spark_column_discovery_defaults(schema, tenant_session):
    # Bare names use the same session defaults as governed Spark SQL.
    if schema is not None:
        return await resolve_spark_thrift_defaults(tenant_session=tenant_session)
    return None


def _spark_catalog_columns(conn, schema: str | None, table: str) -> list[dict]:
    """Read Spark's Thrift column metadata, including its numeric NULLABLE field.

    PyHive's cursor.description sets null_ok=True for every column. Spark's
    GetColumns operation supplies the catalog schema's actual nullability in
    position 10; its IS_NULLABLE text field is always YES in Spark 3.5.
    """
    from TCLIService.ttypes import TGetColumnsReq, TStatusCode
    from pyhive.exc import OperationalError

    if schema is None:
        with _introspection_client_lifetime(conn.cursor()) as cursor:
            execute_introspection_cursor(cursor, "hadoop_spark", "SELECT current_database()")
            row = cursor.fetchone()
            if not row or not row[0]:
                raise AuthoredSourceError("Spark did not return the session's default database.")
            schema = row[0]

    def literal_pattern(name: str) -> str:
        pattern = name.replace("\\", "\\\\").replace("_", "\\_").replace("%", "\\%")
        # Spark's converter strips one escape, then treats a leading _ or % as a wildcard.
        return "\\" + pattern if name[:1] in ("_", "%") else pattern

    response = conn.client.GetColumns(TGetColumnsReq(
        sessionHandle=conn.sessionHandle,
        schemaName=literal_pattern(schema), tableName=literal_pattern(table),
    ))
    if response.status.statusCode != TStatusCode.SUCCESS_STATUS:
        raise OperationalError(response)
    cursor = conn.cursor()
    # PyHive has no public GetColumns method. Bind the returned operation to
    # its normal cursor fetch/close lifecycle, just as execute() does.
    cursor._operationHandle = response.operationHandle
    cursor._state = cursor._STATE_RUNNING
    with _introspection_client_lifetime(cursor):
        columns = []
        for row in cursor.fetchall():
            if str(row[1]).casefold() != schema.casefold() or str(row[2]).casefold() != table.casefold():
                continue
            if row[10] not in (0, 1):
                raise AuthoredSourceError(f"Spark did not report nullability for {schema}.{table}.{row[3]}")
            columns.append({
                "column_name": row[3],
                "data_type": row[5].lower(),
                "is_nullable": row[10] == 1,
            })
        return columns


def _column_catalog_view(connector: str, catalog: str | None, view: str = "COLUMNS") -> str:
    view = f"INFORMATION_SCHEMA.{view}"
    if catalog is None:
        return view
    return f"{render_node(identifier_node(catalog, strip_existing=False), connector)}.{view}"


def _sqlserver_schema_expression(schema: str | None, table: str) -> tuple[str, str]:
    if schema is not None:
        return "?", schema
    # OBJECT_ID resolves both the user's default schema and the dbo fallback.
    return "OBJECT_SCHEMA_NAME(OBJECT_ID(?))", render_node(
        identifier_node(table, strip_existing=False), "sqlserver",
    )


async def _discover_columns_snowflake(creds, config, *, schema, table, catalog=None, **_kw):
    timeout_s = _get_source_timeout()

    def _run(conn):
        with _introspection_client_lifetime(conn.cursor()) as cursor:
            return _snowflake_relation_columns(cursor, catalog, schema, table, timeout_s)
    return await _run_snowflake_introspection(creds, config, _run, "Snowflake column discovery")


def _snowflake_relation_columns(cursor, catalog: str | None, schema: str | None, table: str,
                                timeout_s: float) -> list[dict]:
    if schema is None:
        # Query resolution searches the full session path, which can
        # include schemas outside the current database.
        from snowflake.connector.constants import FIELD_ID_TO_NAME

        relation = render_source_relation("snowflake", None, None, table)
        metadata = describe_introspection_snowflake(
            cursor, f"SELECT * FROM {relation}", timeout=timeout_s,
        )
        columns = []
        for column in metadata:
            field_type = FIELD_ID_TO_NAME[column.type_code]
            # Spell types as INFORMATION_SCHEMA.COLUMNS does, so a bare and a
            # qualified read of one table never differ as drift.
            data_type = {"FIXED": "NUMBER", "REAL": "FLOAT"}.get(field_type, field_type)
            columns.append({
                "column_name": column.name,
                "data_type": _catalogue_column_type(
                    data_type, column.precision, column.scale,
                ),
                "is_nullable": column.is_nullable,
            })
        return columns
    execute_introspection_cursor(
        cursor, "snowflake",
        "SELECT column_name, data_type, is_nullable, numeric_precision, numeric_scale "
        f"FROM {_column_catalog_view('snowflake', catalog)} "
        "WHERE table_schema = ? AND table_name = ? "
        "ORDER BY ordinal_position",
        (schema, table),
        timeout=timeout_s,
    )
    return [
        {
            "column_name": row[0],
            "data_type": _catalogue_column_type(row[1], row[3], row[4]),
            "is_nullable": row[2] == "YES",
        }
        for row in cursor.fetchall()
    ]


def _snowflake_search_path(reported: Any) -> list[tuple[str, str]]:
    """The databases and schemas ``CURRENT_SCHEMAS()`` lists, in search order.

    An entry whose search path names its database is reported with this
    account in front (ACCOUNT.DATABASE.SCHEMA). ``ValueError`` when an entry
    cannot be read.
    """
    path = []
    for entry in (json.loads(reported) if isinstance(reported, str) else reported) or []:
        try:
            namespace = sqlglot.parse_one(entry, into=exp.Table, read="snowflake")
        except sqlglot.errors.ParseError as exc:
            raise ValueError("unreadable search path entry") from exc
        if not namespace.db:
            raise ValueError("search path entry without a database")
        path.append((namespace.db, namespace.name))
    return path


def _snowflake_search_path_relation(cursor, table: str, timeout_s: float) -> tuple[str, str] | None:
    """The database and schema a session-relative SELECT of ``table`` reads.

    SELECT resolves a bare name through the session search path, which can
    reach beyond the current schema; SHOW and DESCRIBE use the current schema
    only. The first schema on the path whose catalogue lists the relation is
    the one governed queries read. ``None`` when the path or the relation
    cannot be established.
    """
    execute_introspection_cursor(cursor, "snowflake", "SELECT CURRENT_SCHEMAS()", timeout=timeout_s)
    row = cursor.fetchone()
    try:
        path = _snowflake_search_path(row[0] if row else None)
    except ValueError:
        return None
    for database, schema in path:
        execute_introspection_cursor(
            cursor, "snowflake",
            f"SELECT 1 FROM {_column_catalog_view('snowflake', database, 'TABLES')} "
            "WHERE table_schema = ? AND table_name = ? LIMIT 1",
            (schema, table),
            timeout=timeout_s,
        )
        if cursor.fetchall():
            return database, schema
    return None


async def _snowflake_session_relation(creds, config, table: str) -> tuple[str, str] | None:
    """Resolve a bare Snowflake name to its database and schema, or ``None`` when that is not established."""
    timeout_s = _get_source_timeout()

    def _run(conn):
        with _introspection_client_lifetime(conn.cursor()) as cursor:
            return _snowflake_search_path_relation(cursor, table, timeout_s)
    try:
        return await _run_snowflake_introspection(creds, config, _run, "Snowflake relation resolution")
    except Exception as exc:  # noqa: BLE001 — unresolved keeps key and collation metadata unknown
        logger.warning("Snowflake relation resolution failed for %s (%s); key and collation metadata stay unknown.", table, exc)
        return None


async def _discover_columns_sqlserver(creds, config, *, schema, table, catalog=None, **_kw):
    dsn = _build_sqlserver_dsn(creds, config)
    timeout_s = _get_source_timeout()

    async def _run():
        async with _sqlserver_introspect_runner(dsn, timeout_s, "SQL Server discover columns") as (cursor, run):
            return await _sqlserver_relation_columns(cursor, run, catalog, schema, table)

    return await asyncio.wait_for(_run(), timeout=timeout_s)


async def _sqlserver_relation_columns(cursor, run, catalog: str | None, schema: str | None,
                                      table: str) -> list[dict]:
    schema_expression, schema_parameter = _sqlserver_schema_expression(schema, table)
    await execute_introspection_sqlserver(
        cursor, run,
        "SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, NUMERIC_PRECISION, NUMERIC_SCALE "
        f"FROM {_column_catalog_view('sqlserver', catalog)} "
        f"WHERE TABLE_SCHEMA = {schema_expression} AND TABLE_NAME = ? "
        "ORDER BY ORDINAL_POSITION",
        (schema_parameter, table),
    )
    return [
        {
            "column_name": row[0],
            "data_type": _catalogue_column_type(row[1], row[3], row[4]),
            "is_nullable": row[2] == "YES",
        }
        for row in await run(cursor.fetchall())
    ]


_DISCOVER_COLUMNS_DISPATCH = {
    "postgresql": _discover_columns_pg,
    "bigquery": _discover_columns_bq,
    "hadoop_spark": _discover_columns_spark,
    "databricks": discover_columns_databricks,
    "redshift": partial(_discover_columns_pg, connector="redshift"),
    "snowflake": _discover_columns_snowflake,
    "sqlserver": _discover_columns_sqlserver,
}


# ---------------------------------------------------------------------------
# Primary-key discovery (Bug-8618)
# ---------------------------------------------------------------------------
#
# ``ModelColumn.is_primary_key`` existed for a long time with no producer: no
# connector's column discovery read the source catalogue's key metadata, so
# the flag was only ever true if a human ticked it by hand. Measured on the
# running acme-demo stack, 2 of 713 columns carried it, and the deployed
# ``modely`` snapshot carried none across all 212 of its columns even though
# every one of its dimension tables is keyed in the source DDL. Every
# consumer — the pocket row-population proof's non-duplication leg, the JDBC
# catalogue's index metadata, the LookML export's ``primary_key`` — was
# reasoning from a field that was almost always False. Contract invariant 5:
# "a model with no declared keys is a data gap to close via introspection, not
# a permanent unknown."
#
# Discovery is stamped in ONE place — the public ``discover_columns`` /
# ``profile_table`` wrappers below — rather than inside each of the ten
# per-connector readers, so a connector cannot be silently left out and the
# two entry points cannot disagree about the same table.
#
# Scope: PRIMARY KEY constraints only. A single-column UNIQUE constraint is
# equally good evidence of non-duplication, but ``is_primary_key`` is read by
# consumers that mean "primary key" literally (LookML ``primary_key: yes``,
# JDBC ``getPrimaryKeys``), so widening it here would make those lie. A
# separate unique-key field is tracked as its own issue.
#
# Failure is SOFT: a catalogue that cannot be read leaves the flag untouched
# rather than failing the discovery call. An undiscovered key costs a forgone
# acceleration; a failed discovery call costs the modeller their columns.

# Bug-10643: the same catalogue read answers "which columns does the source
# declare as FOREIGN KEY". Source profiling uses that declaration (instead of a
# ``_id``/``_key`` name suffix) to tell a key column from a measure. Only these
# two literal constraint types are ever interpolated.
_KEY_CONSTRAINT_TYPES = ("PRIMARY KEY", "FOREIGN KEY")


def _key_sql_information_schema(constraint_type: str, catalog: str | None) -> str:
    if constraint_type not in _KEY_CONSTRAINT_TYPES:
        raise ValueError(f"unsupported constraint type {constraint_type!r}")
    return (
        "SELECT kcu.column_name AS column_name "
        f"FROM {_column_catalog_view('sqlserver', catalog, 'TABLE_CONSTRAINTS')} tc "
        f"JOIN {_column_catalog_view('sqlserver', catalog, 'KEY_COLUMN_USAGE')} kcu "
        "  ON kcu.constraint_name = tc.constraint_name "
        " AND kcu.constraint_schema = tc.constraint_schema "
        " AND kcu.table_name = tc.table_name "
        f"WHERE tc.constraint_type = '{constraint_type}' "
    )


async def _pk_columns_pg(creds, config, *, schema, table,
                         tenant_session=None, project_id=None,
                         constraint_type: str = "PRIMARY KEY") -> set[str] | None:
    constraint_code = {"PRIMARY KEY": "p", "FOREIGN KEY": "f"}[constraint_type]
    connection_args = await _pg_introspection_connection_args(creds, config, tenant_session, project_id)
    schema_expression, schema_parameter = _pg_schema_expression(schema, table)
    # information_schema.table_constraints hides all keys from SELECT-only roles.
    # Require table-level visibility so a partially visible composite key
    # cannot be mistaken for a key on just its visible columns. A NULL column
    # proves an empty key set, while zero rows leave the verdict unknown.
    rows = await fetch_introspection_pg(
        connection_args,
        "SELECT a.attname AS column_name "
        "FROM pg_catalog.pg_class AS c "
        "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
        "LEFT JOIN pg_catalog.pg_constraint AS k ON k.conrelid = c.oid AND k.contype::text = $3 "
        "LEFT JOIN pg_catalog.pg_attribute AS a ON a.attrelid = c.oid AND a.attnum = ANY(k.conkey) "
        f"WHERE n.nspname = {schema_expression} AND c.relname = $2 AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
        "AND pg_catalog.has_schema_privilege(n.oid, 'USAGE') "
        "AND pg_catalog.has_table_privilege(c.oid, 'SELECT')",
        schema_parameter, table, constraint_code, connector="postgresql",
    )
    return {r["column_name"] for r in rows if r["column_name"] is not None} if rows else None


async def _pk_columns_redshift(creds, config, *, schema, table, catalog=None,
                               tenant_session=None, project_id=None,
                               constraint_type: str = "PRIMARY KEY") -> set[str]:
    kind, column = {
        "PRIMARY KEY": ("PRIMARY KEYS", "column_name"),
        "FOREIGN KEY": ("FOREIGN KEYS", "fk_column_name"),
    }[constraint_type]
    connection_args = await _pg_introspection_connection_args(creds, config, tenant_session, project_id)
    # This catalogue statement requires SELECT or ownership. A permission
    # failure propagates to the shared unknown-key path.
    ref = render_source_relation("redshift", catalog, schema, table)
    rows = await fetch_introspection_pg(
        connection_args, f"SHOW CONSTRAINTS {kind} FROM TABLE {ref}", connector="redshift",
    )
    return {row[column] for row in rows}


async def _pk_columns_bq(creds, config, *, schema, table, catalog=None,
                         constraint_type: str = "PRIMARY KEY", **_kw) -> set[str]:
    if constraint_type not in _KEY_CONSTRAINT_TYPES:
        raise ValueError(f"unsupported constraint type {constraint_type!r}")

    client, project = _open_bq_client(creds, config)
    with _introspection_client_lifetime(client):
        # BigQuery exposes PRIMARY KEY as an UNENFORCED constraint through
        # the dataset-scoped INFORMATION_SCHEMA views. Older datasets /
        # regions do not have them at all, which raises and is handled by
        # the soft-failure path in the caller.
        # The dataset path is built through the shared qualifier, not
        # interpolated raw: ``schema`` is a modeller-supplied dataset name
        # and this is the one place in the PK readers that has to embed an
        # identifier in SQL text (the table name is a bound parameter).
        from shared.connector_qualify import quote_table_ref
        constraints = quote_table_ref(
            "bigquery",
            qualify_table_name(
                "bigquery",
                "INFORMATION_SCHEMA.TABLE_CONSTRAINTS",
                schema=schema,
                project_id=catalog or project,
            ),
        )
        key_usage = quote_table_ref(
            "bigquery",
            qualify_table_name(
                "bigquery",
                "INFORMATION_SCHEMA.KEY_COLUMN_USAGE",
                schema=schema,
                project_id=catalog or project,
            ),
        )
        sql = (
            f"SELECT kcu.column_name AS column_name "
            f"FROM {constraints} tc "
            f"JOIN {key_usage} kcu "
            f"  ON tc.constraint_name = kcu.constraint_name "
            f" AND tc.table_name = kcu.table_name "
            f"WHERE tc.constraint_type = '{constraint_type}' "
            f"  AND tc.table_name = @tbl"
        )
        from google.cloud import bigquery  # type: ignore
        job_config = _bq_job_config(config or {}, purpose="introspect") or bigquery.QueryJobConfig()
        job_config.query_parameters = [
            bigquery.ScalarQueryParameter("tbl", "STRING", table),
        ]
        rows = await _bq_profile_rows(client, sql, job_config=job_config)
        return {r["column_name"] for r in rows}


async def _pk_columns_spark(creds, config, *, schema, table, **_kw) -> set[str] | None:
    # Hive/Spark Thrift exposes no portable primary-key catalogue: DESCRIBE
    # returns column names and types only, and constraint support varies by
    # metastore.
    #
    # This returns ``None`` — "cannot know" — NOT an empty set. An empty set is
    # a positive claim that the source declares no primary key, and
    # ``sync_columns`` acts on that claim by CLEARING any stored flag. On a
    # connector that simply cannot be asked, that would wipe a modeller's
    # hand-declared keys on every schema re-sync and quietly withdraw pocket
    # acceleration the population proof had already granted. ``None`` makes
    # ``_stamp_primary_keys`` omit the field, which is the same treatment a
    # failed catalogue read gets.
    return None


async def _pk_columns_snowflake(creds, config, *, schema, table, catalog=None,
                                constraint_type: str = "PRIMARY KEY", **_kw) -> set[str] | None:
    if constraint_type not in _KEY_CONSTRAINT_TYPES:
        raise ValueError(f"unsupported constraint type {constraint_type!r}")
    # SHOW IMPORTED KEYS lists the table's foreign-key columns as fk_column_name.
    show, col_field = (
        ("SHOW PRIMARY KEYS", "column_name")
        if constraint_type == "PRIMARY KEY"
        else ("SHOW IMPORTED KEYS", "fk_column_name")
    )

    timeout_s = _get_source_timeout()

    def _run(conn):
        with _introspection_client_lifetime(conn.cursor()) as cursor:
            # Snowflake's INFORMATION_SCHEMA.KEY_COLUMN_USAGE does not list
            # primary keys; SHOW PRIMARY KEYS is the supported read. The
            # identifiers are quoted through the shared qualifier rather than
            # interpolated raw.
            ref = render_source_relation("snowflake", catalog, schema, table)
            execute_introspection_cursor(cursor, "snowflake", f"{show} IN TABLE {ref}", timeout=timeout_s)
            description = [d[0].lower() for d in (cursor.description or [])]
            try:
                idx = description.index(col_field)
            except ValueError:
                return None
            return {row[idx] for row in cursor.fetchall() if row[idx]}
    return await _run_snowflake_introspection(creds, config, _run, "Snowflake key discovery")


async def _pk_columns_sqlserver(creds, config, *, schema, table, catalog=None,
                                constraint_type: str = "PRIMARY KEY", **_kw) -> set[str]:
    dsn = _build_sqlserver_dsn(creds, config)
    timeout_s = _get_source_timeout()
    schema_expression, schema_parameter = _sqlserver_schema_expression(schema, table)

    async def _run():
        async with _sqlserver_introspect_runner(dsn, timeout_s, "SQL Server key discovery") as (cursor, run):
            await execute_introspection_sqlserver(
                cursor, run,
                _key_sql_information_schema(constraint_type, catalog)
                + f"AND tc.table_schema = {schema_expression} AND tc.table_name = ?",
                (schema_parameter, table),
            )
            return {row[0] for row in await run(cursor.fetchall()) if row[0]}

    return await asyncio.wait_for(_run(), timeout=timeout_s)


_PK_COLUMNS_DISPATCH = {
    "postgresql": _pk_columns_pg,
    "bigquery": _pk_columns_bq,
    "hadoop_spark": _pk_columns_spark,
    "databricks": pk_columns_databricks,
    "redshift": _pk_columns_redshift,
    "snowflake": _pk_columns_snowflake,
    "sqlserver": _pk_columns_sqlserver,
}


async def _stamp_primary_keys(
    columns: list[dict],
    *,
    connector: str,
    creds: dict,
    config: dict,
    schema: str | None,
    table: str,
    catalog: str | None = None,
    tenant_session: Any = None,
    project_id: Any = None,
) -> list[dict]:
    """Set ``is_primary_key`` on each discovered column from the source.

    Every returned column carries the key EXPLICITLY (``False`` when the table
    has no primary key), so a consumer can distinguish "not a key" from "this
    payload does not describe keys" by the presence of the field. When the
    catalogue read fails the field is OMITTED entirely rather than written as
    ``False`` — a failed read must not be mistaken for a proven absence, and
    ``sync_columns`` treats an absent field as "leave the stored value alone".
    """
    fn = _PK_COLUMNS_DISPATCH.get(connector)
    # Snowflake SHOW resolves a bare name differently from SELECT.
    if fn is None or not columns or (connector == "snowflake" and schema is None):
        return columns
    try:
        pk_names = await fn(
            creds, config,
            schema=schema, table=table,
            tenant_session=tenant_session, project_id=project_id,
            **({"catalog": catalog} if catalog is not None and connector != "postgresql" else {}),
        )
    except Exception as exc:  # noqa: BLE001 — soft failure, see module note
        logger.warning(
            "Bug-8618: primary-key discovery failed for %s %s.%s (%s); "
            "is_primary_key is left at its stored value for these columns.",
            connector, schema, table, exc,
        )
        return columns
    if pk_names is None:
        # The connector has no key catalogue to ask (Hive/Spark). Indistinguishable
        # from a failed read as far as the consumer is concerned: say nothing.
        logger.debug(
            "Bug-8618: %s exposes no primary-key catalogue; is_primary_key is "
            "left at its stored value for %s.%s.", connector, schema, table,
        )
        return columns
    for col in columns:
        col["is_primary_key"] = col.get("column_name") in pk_names
    return columns


# Constitution 4.17: a column whose collation differs from its database's default
# is not described by the connection's measured behaviour profile. Discovery
# records that collation; a column on the database default carries None.
async def _own_collations_pg(creds, config, *, schema, table,
                             tenant_session=None, project_id=None) -> dict[str, str | None]:
    connection_args = await _pg_introspection_connection_args(creds, config, tenant_session, project_id)
    schema_expression, schema_parameter = _pg_schema_expression(schema, table)
    # PostgreSQL reports NULL for a column on the database default.
    rows = await fetch_introspection_pg(
        connection_args,
        "SELECT column_name, collation_name FROM information_schema.columns "
        f"WHERE table_schema = {schema_expression} AND table_name = $2 "
        "UNION ALL SELECT a.attname, "
        "(SELECT co.collname FROM pg_catalog.pg_collation AS co "
        "WHERE co.oid = a.attcollation AND co.oid <> 'pg_catalog.default'::pg_catalog.regcollation) "
        f"{_pg_materialized_view_attributes(schema_expression)}",
        schema_parameter, table, connector="postgresql",
    )
    return {r["column_name"]: (r["collation_name"] or "__database_default__") for r in rows}


async def _own_collations_redshift(creds, config, *, schema, table,
                                   tenant_session=None, project_id=None) -> dict[str, str]:
    connection_args = await _pg_introspection_connection_args(creds, config, tenant_session, project_id)
    rows = await fetch_introspection_pg(
        connection_args,
        "SELECT column_name, data_type, collation_name, db_collation() AS database_collation "
        f"FROM svv_columns WHERE table_schema = {_redshift_identifier('$1')} "
        f"AND table_name = {_redshift_identifier('$2')}",
        schema, table, connector="redshift",
    )
    collations = {}
    for row in rows:
        column, data_type = row["column_name"], str(row["data_type"] or "").lower()
        own, default = row["collation_name"], row["database_collation"]
        if not isinstance(default, str) or default.lower() not in {"case_sensitive", "case_insensitive"}:
            collations[column] = "__unknown__"
        elif not data_type.startswith(("character", "varchar", "char", "super")):
            collations[column] = "__database_default__"
        elif own is None:
            # SVV_COLUMNS leaves an inherited column unset; CREATE DATABASE's
            # COLLATE supplies its effective identity, measured by DB_COLLATION().
            collations[column] = "__database_default__"
        elif not isinstance(own, str) or own.lower() not in {"case_sensitive", "case_insensitive"}:
            collations[column] = "__unknown__"
        else:
            collations[column] = "__database_default__" if own.lower() == default.lower() else own.lower()
    return collations


# Hive file-format SerDes: rows are read from files and compared inside Spark.
_SPARK_NATIVE_HIVE_SERDES = frozenset({
    "org.apache.hadoop.hive.serde2.lazy.lazysimpleserde",
    "org.apache.hadoop.hive.ql.io.parquet.serde.parquethiveserde",
    "org.apache.hadoop.hive.ql.io.orc.orcserde",
    "org.apache.hadoop.hive.serde2.avro.avroserde",
})


async def _own_collations_spark(creds, config, *, schema, table, catalog=None,
                                tenant_session=None, **_kw) -> dict[str, str]:
    defaults = await _spark_column_discovery_defaults(schema, tenant_session)
    ref = render_source_relation("hadoop_spark", catalog, schema, table)

    label = "Spark collation discovery"
    stop = threading.Event()

    def _run(conn):
        cursor = _StopAwareCursor(conn.cursor(), stop, label)
        with _introspection_client_lifetime(cursor):
            execute_introspection_cursor(cursor, "hadoop_spark", "SHOW FUNCTIONS LIKE 'collation'")
            functions = cursor.fetchall()
            if not functions:
                # Without COLLATION(), only Spark-native stored tables can
                # establish where text comparisons execute. JDBC relations
                # can push predicates to a source with different collation.
                execute_introspection_cursor(
                    cursor, "hadoop_spark",
                    f"DESCRIBE TABLE EXTENDED {ref}"
                )
                rows = cursor.fetchall()
                columns: list[str] = []
                details: dict[str, str] = {}
                in_columns = True
                in_details = False
                for row in rows:
                    if not row or not isinstance(row[0], str):
                        continue
                    key = row[0].strip()
                    if key.startswith("#"):
                        in_columns = False
                        in_details = key.casefold() == "# detailed table information"
                        continue
                    if not key:
                        continue
                    if in_details:
                        if key.casefold() in {"type", "provider", "serde library", "table properties"} and len(row) > 1:
                            details[key.casefold()] = str(row[1]).strip().casefold()
                    elif in_columns:
                        columns.append(key)
                if details.get("type") not in {"managed", "external"}:
                    return {}
                provider = details.get("provider")
                if provider == "hive":
                    # Provider hive also covers storage-handler tables (for
                    # example Hive's JDBC handler); only Hive's own file
                    # SerDes keep comparisons inside Spark.
                    if "storage_handler" in details.get("table properties", ""):
                        return {}
                    if details.get("serde library") not in _SPARK_NATIVE_HIVE_SERDES:
                        return {}
                elif provider not in {"parquet", "delta", "orc", "json", "csv", "text", "avro"}:
                    return {}
                return {column: "__database_default__" for column in columns}
            if not any(str(row[0]).lower() == "collation" for row in functions):
                return {}
            execute_introspection_cursor(cursor, "hadoop_spark", "SELECT collation('')")
            default_row = cursor.fetchone()
            default = default_row[0] if default_row else None
            if not isinstance(default, str) or not default:
                return {}
            execute_introspection_cursor(
                cursor, "hadoop_spark",
                f"DESCRIBE TABLE EXTENDED {ref} AS JSON"
            )
            row = cursor.fetchone()
            metadata = json.loads(row[0]) if row and isinstance(row[0], str) else None
            if not isinstance(metadata, dict) or not isinstance(metadata.get("columns"), list):
                return {}
            collations = {}
            for column in metadata["columns"]:
                if not isinstance(column, dict) or not isinstance(column.get("name"), str):
                    continue
                data_type = column.get("type")
                if not isinstance(data_type, dict):
                    collations[column["name"]] = "__unknown__"
                elif data_type.get("name", "").lower() not in {"string", "varchar", "char"}:
                    collations[column["name"]] = "__database_default__"
                else:
                    identity = data_type.get("collation")
                    collations[column["name"]] = (
                        "__database_default__" if isinstance(identity, str) and identity.casefold().rsplit(".", 1)[-1] == default.casefold().rsplit(".", 1)[-1]
                        else identity if isinstance(identity, str) and identity else "__unknown__"
                    )
            return collations

    return await _run_spark_introspection(creds, defaults, _run, label, stop=stop)


async def _own_collations_bq(creds, config, *, schema, table, catalog=None, **_kw) -> dict[str, str]:
    def _run():
        client, project = _open_bq_client(creds, config)
        with _introspection_client_lifetime(client):
            table_ref = qualify_table_name("bigquery", table, schema=schema, project_id=catalog or project)
            bq_table = client.get_table(table_ref, **_bq_call_limits(_get_source_timeout()))
            # BigQuery's table schema resolves inherited dataset/table collation
            # onto each field. The API leaves an uncollated field unset.
            collations = {}
            for field in bq_table.schema:
                if field.mode == "REPEATED" or field.fields:
                    collations[field.name] = "__unknown__"
                else:
                    collations[field.name] = field.to_api_repr().get("collation") or "__database_default__"
            return collations

    return await _bounded(_run)


_SNOWFLAKE_COLLATION_SUFFIX = re.compile(r"\s+COLLATE\s+'((?:''|[^'])*)'\s*$", re.IGNORECASE)


async def _own_collations_snowflake(creds, config, *, schema, table, catalog=None, **_kw) -> dict[str, str]:
    timeout_s = _get_source_timeout()
    label = "Snowflake collation discovery"
    stop = threading.Event()
    ref = render_source_relation("snowflake", catalog, schema, table)

    def _run(conn):
        cursor = _StopAwareCursor(conn.cursor(), stop, label)
        with _introspection_client_lifetime(cursor):
            execute_introspection_cursor(cursor, "snowflake", f"DESCRIBE TABLE {ref}", timeout=timeout_s)
            collations = {}
            for row in cursor.fetchall():
                name, type_sql, kind = row[0], row[1], row[2]
                if not name or kind != "COLUMN" or not type_sql:
                    continue
                match = _SNOWFLAKE_COLLATION_SUFFIX.search(type_sql)
                if match:
                    collations[name] = match.group(1).replace("''", "'") or "__database_default__"
                elif re.search(r"\bCOLLATE\b", type_sql, re.IGNORECASE) or type_sql.startswith(("ARRAY", "OBJECT", "MAP")):
                    collations[name] = "__unknown__"
                else:
                    collations[name] = "__database_default__"
            return collations

    return await _run_snowflake_introspection(creds, config, _run, label, stop=stop)


async def _own_collations_sqlserver(creds, config, *, schema, table, catalog=None, **_kw) -> dict[str, str | None]:
    dsn = _build_sqlserver_dsn(creds, config)
    timeout_s = _get_source_timeout()
    view = _column_catalog_view("sqlserver", catalog)
    schema_expression, schema_parameter = _sqlserver_schema_expression(schema, table)

    async def _run():
        async with _sqlserver_introspect_runner(dsn, timeout_s, "SQL Server collation discovery") as (cursor, run):
            # SQL Server names the collation of every text column, default or
            # not, so the database default is compared in the same query.
            await execute_introspection_sqlserver(
                cursor, run,
                "SELECT COLUMN_NAME, CASE WHEN COLLATION_NAME = "
                "CONVERT(nvarchar(128), DATABASEPROPERTYEX(DB_NAME(), 'Collation')) "
                "THEN NULL ELSE COLLATION_NAME END "
                f"FROM {view} "
                f"WHERE TABLE_SCHEMA = {schema_expression} AND TABLE_NAME = ?",
                (schema_parameter, table),
            )
            return {row[0]: (row[1] or "__database_default__") for row in await run(cursor.fetchall())}

    return await asyncio.wait_for(_run(), timeout=timeout_s)


_OWN_COLLATION_DISPATCH = {
    "postgresql": _own_collations_pg,
    "redshift": _own_collations_redshift,
    "hadoop_spark": _own_collations_spark,
    "bigquery": _own_collations_bq,
    "snowflake": _own_collations_snowflake,
    "sqlserver": _own_collations_sqlserver,
    "databricks": own_collations_databricks,
}

_COLLATION_CATALOGUE_QUALIFIED = frozenset({"bigquery", "snowflake"})


async def _bare_name_collations(connector, fn, creds, config, *, schema, table, tenant_session, project_id):
    """Collations of the relation governed queries read for a name without a schema."""
    located: dict[str, Any] = {"schema": schema, "table": table}
    if connector in ("postgresql", "redshift"):
        relation = await _pg_family_bare_relation(connector, creds, config, tenant_session, project_id, table)
        if relation is None:
            return {}
        located["schema"], located["table"] = relation
    elif connector == "snowflake":
        relation = await _snowflake_session_relation(creds, config, table)
        if relation is None:
            return {}
        located["catalog"], located["schema"] = relation
    return await fn(creds, config, **located, tenant_session=tenant_session, project_id=project_id)


async def discover_column_collations(
    conn_obj: Any, *, schema: str | None, table: str, catalog: str | None = None,
    tenant_session: Any = None,
) -> dict[str, str | None]:
    """Read only column collations, without column/type or key discovery.

    ``None`` as schema resolves the table as governed queries resolve a bare
    name; an empty schema certifies nothing. The connector must be able to
    certify the specified catalog. Errors propagate to the caller.
    """
    connector = _resolve_connector(conn_obj)
    fn = _OWN_COLLATION_DISPATCH.get(connector)
    if fn is None or schema == "" or (catalog and (not schema or connector not in _COLLATION_CATALOGUE_QUALIFIED)):
        return {}
    if schema is None:
        fn = partial(_bare_name_collations, connector, fn)
    return await _discover_column_comparison(conn_obj, fn, schema, table, catalog, tenant_session)


async def _discover_column_comparison(conn_obj, fn, schema, table, catalog, tenant_session):
    _guard_unconfigured(conn_obj)
    creds = _decrypt(conn_obj.encrypted_credentials)
    # Bug-13236: no read-only metadata transaction waits on the source.
    await release_read_only_transaction(tenant_session)
    async with _audited_introspection(
        conn_obj, "introspect.discover_column_collations",
        tenant_slug=session_tenant_id(tenant_session),
    ):
        return await fn(
            creds, conn_obj.config or {}, schema=schema, table=table,
            tenant_session=tenant_session, project_id=getattr(conn_obj, "project_id", None),
            **({"catalog": catalog} if catalog else {}),
        )


async def discover_postgres_column_comparisons(
    conn_obj: Any, *, schema: str | None, table: str, tenant_session: Any,
):
    """Effective comparison for physical TEXT and VARCHAR source columns."""
    if _resolve_connector(conn_obj) != "postgresql":
        return {}
    return await _discover_column_comparison(
        conn_obj, _postgres_column_comparisons, schema, table, None, tenant_session,
    )


async def _postgres_column_comparisons(creds, config, *, schema, table, tenant_session, project_id):
    from shared.postgres_collation import COLUMN_COLLATION_CATALOGUE, COLLATION_DEFINITION, PostgresCollation

    args = await _pg_introspection_connection_args(creds, config, tenant_session, project_id)
    schema_expression, schema_parameter = _pg_schema_expression(schema, table)
    rows = await fetch_introspection_pg(
        args, f"""
        SELECT a.attname, {COLLATION_DEFINITION}
        {COLUMN_COLLATION_CATALOGUE}
        WHERE n.nspname = {schema_expression} AND c.relname = $2
          AND a.attnum > 0 AND NOT a.attisdropped
          AND a.atttypid IN ('pg_catalog.text'::pg_catalog.regtype, 'pg_catalog.varchar'::pg_catalog.regtype)
          AND pg_catalog.has_column_privilege(c.oid, a.attnum, 'SELECT')
        """, schema_parameter, table, connector="postgresql",
    )
    return {row["attname"]: definition for row in rows
            if (definition := PostgresCollation.from_catalogue(row)) is not None}


async def _stamp_collations(
    columns: list[dict],
    *,
    connector: str,
    creds: dict,
    config: dict,
    schema: str | None,
    table: str,
    catalog: str | None = None,
    tenant_session: Any = None,
    project_id: Any = None,
) -> list[dict]:
    """Set ``source_collation`` on each column: its own collation, or an explicit database-default marker.

    A missing catalogue, failed read, or missing column is explicitly unknown,
    replacing any stored proof so cross-connection text routes fail closed.
    """
    fn = _OWN_COLLATION_DISPATCH.get(connector)
    if not columns:
        return columns
    # Snowflake DESCRIBE resolves a bare name differently from SELECT.
    # Redshift's local collation view cannot attest a named database.
    if (fn is None or (connector == "snowflake" and schema is None)
            or (connector == "redshift" and catalog is not None)):
        for col in columns:
            col["source_collation"] = "__unknown__"
        return columns
    try:
        own = await fn(
            creds, config,
            schema=schema, table=table,
            tenant_session=tenant_session, project_id=project_id,
            **({"catalog": catalog} if catalog is not None and connector != "postgresql" else {}),
        )
    except Exception as exc:  # noqa: BLE001 — soft failure, see _stamp_primary_keys
        logger.warning(
            "Collation discovery failed for %s %s.%s (%s); marking unknown and failing closed.",
            connector, schema, table, exc,
        )
        for col in columns:
            col["source_collation"] = "__unknown__"
        return columns
    for col in columns:
        col["source_collation"] = own.get(col.get("column_name"), "__unknown__")
    return columns


async def _stamp_foreign_keys(
    columns: list[dict],
    *,
    connector: str,
    creds: dict,
    config: dict,
    schema: str | None,
    table: str,
    catalog: str | None = None,
    tenant_session: Any = None,
    project_id: Any = None,
) -> list[dict]:
    """Set ``is_foreign_key`` from the source's declared FOREIGN KEY constraints.

    Bug-10643: source profiling decides "key, not a measure" from this
    declaration instead of a column-name suffix. Same soft-failure contract as
    ``_stamp_primary_keys``: when the catalogue cannot be read (or the connector
    has none) the field is omitted, meaning "unknown", never ``False``.
    """
    fn = _PK_COLUMNS_DISPATCH.get(connector)
    # Snowflake SHOW resolves a bare name differently from SELECT.
    if fn is None or not columns or (connector == "snowflake" and schema is None):
        return columns
    try:
        fk_names = await fn(
            creds, config,
            schema=schema, table=table,
            tenant_session=tenant_session, project_id=project_id,
            constraint_type="FOREIGN KEY",
            **({"catalog": catalog} if catalog is not None and connector != "postgresql" else {}),
        )
    except Exception as exc:  # noqa: BLE001 — soft failure, see module note
        logger.warning(
            "Bug-10643: foreign-key discovery failed for %s %s.%s (%s); "
            "is_foreign_key is omitted for these columns.",
            connector, schema, table, exc,
        )
        return columns
    if fk_names is None:
        return columns
    for col in columns:
        col["is_foreign_key"] = col.get("column_name") in fk_names
    return columns


async def discover_registered_table_columns(
    conn_obj: Any, physical_name: str, *, tenant_session: Any, with_primary_keys: bool = False,
) -> list[dict]:
    """Read columns for the stored relation rendered by governed queries."""
    table = registered_relation(physical_name)
    return await discover_columns(
        conn_obj, catalog=table.catalog or None, schema=table.db or None, table=table.name,
        tenant_session=tenant_session, with_primary_keys=with_primary_keys,
    )


async def discover_columns(
    conn_obj: Any,
    *,
    schema: str | None,
    table: str,
    catalog: str | None = None,
    tenant_session: Any = None,
    with_primary_keys: bool = True,
) -> list[dict]:
    """Return columns for a single table.

    Each entry: ``{"column_name": str, "data_type": str, "is_nullable": bool,
    "is_primary_key": bool}``. ``is_primary_key`` is read from the source
    catalogue's PRIMARY KEY constraints (Bug-8618) and is OMITTED when that
    read fails, so "unknown" is distinguishable from "not a key".

    ``with_primary_keys=False`` skips that second catalogue read entirely
    (Bug-8795). The key probe is a SEPARATE round trip — on BigQuery a real,
    scanned-bytes-billed ``client.query()`` against
    ``INFORMATION_SCHEMA.TABLE_CONSTRAINTS`` — so a caller that only needs the
    column list should not pay for it, and should not inherit its failure
    surface either. Primary-key and collation discovery are enabled by default.
    A missing schema resolves in the source session; for Snowflake, keys and
    collations are read only when that relation's database and schema are
    established (``_snowflake_search_path_relation``). An explicit catalog is
    supported where the connector can identify the registered relation.
    """
    connector = _resolve_connector(conn_obj)
    fn = _DISCOVER_COLUMNS_DISPATCH.get(connector)
    if fn is None:
        raise AuthoredSourceError(f"Unsupported connector type: {connector!r}")
    _guard_unconfigured(conn_obj)  # Bug-10551
    creds = _decrypt(conn_obj.encrypted_credentials)
    config = conn_obj.config or {}
    project_id = getattr(conn_obj, "project_id", None)
    # Bug-13236: no read-only metadata transaction waits on the source.
    await release_read_only_transaction(tenant_session)
    async with _audited_introspection(conn_obj, "introspect.discover_columns", tenant_slug=session_tenant_id(tenant_session)):
        if connector in ("postgresql", "redshift") and schema is None:
            # Keys and collations must describe the same relation even on separate checkouts.
            relation = await _pg_family_bare_relation(connector, creds, config, tenant_session, project_id, table)
            if relation is None:
                return []
            schema, table = relation
        if connector == "snowflake" and schema is None and catalog is None and with_primary_keys:
            # Keys and collations are read by qualified name; read columns
            # from that same relation. Unresolved keeps them unknown.
            catalog, schema = await _snowflake_session_relation(creds, config, table) or (None, None)
        columns = await fn(
            creds, config,
            schema=schema,
            table=table,
            tenant_session=tenant_session,
            project_id=project_id,
            **({"catalog": catalog} if catalog is not None else {}),
        )
        if not with_primary_keys:
            return columns
        columns = await _stamp_primary_keys(
            columns, connector=connector, creds=creds, config=config,
            schema=schema, table=table, catalog=catalog,
            tenant_session=tenant_session, project_id=project_id,
        )
        return await _stamp_collations(
            columns, connector=connector, creds=creds, config=config,
            schema=schema, table=table, catalog=catalog,
            tenant_session=tenant_session, project_id=project_id,
        )


# ---------------------------------------------------------------------------
# Profile table (columns + row count + optional cardinality)
# ---------------------------------------------------------------------------

async def _profile_pg(creds, config, *, schema, table, catalog=None,
                       tenant_session=None, project_id=None, connector="postgresql"):
    connection_args = await _pg_introspection_connection_args(creds, config, tenant_session, project_id)
    columns = await _pg_columns(connection_args, schema, table, connector=connector, catalog=catalog)
    for column in columns:
        column["approx_distinct"] = None
    row_count = await _cardinality_pg(
        connection_args, schema, table, columns, connector=connector, catalog=catalog,
    )
    return columns, row_count


def _to_int_or_none(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    try:
        if isinstance(val, Decimal):
            return int(val)
        if isinstance(val, str):
            s = val.strip()
            try:
                return int(s)
            except ValueError:
                return int(Decimal(s))
        return int(val)
    except (ValueError, TypeError, OverflowError, InvalidOperation):
        try:
            return int(float(val))
        except (ValueError, TypeError, OverflowError):
            return None


def _to_int(val: Any) -> int:
    res = _to_int_or_none(val)
    return 0 if res is None else res


def _profile_max_distinct_columns() -> int:
    """Maximum columns profiled for cardinality per table (Bug-7157).

    Each ``COUNT(DISTINCT col)`` in the cardinality probe adds a hash
    aggregation to the single scan query. On a wide, high-row-count table
    (e.g. BigQuery fact tables) this controls the fan-out width.
    Override with ``PROFILE_MAX_DISTINCT_COLUMNS`` env var.
    A value <= 0 disables the cap (reverts to legacy 40-column behaviour).
    """
    import os
    try:
        return int(os.getenv("PROFILE_MAX_DISTINCT_COLUMNS", "20"))
    except (TypeError, ValueError):
        return 20


def _build_cardinality_sql(connector: str, schema: str | None, table: str,
                           columns: list[dict], *,
                           include_row_count: bool = False,
                           catalog: str | None = None) -> tuple[str, list[dict], bool]:
    """Build a cardinality probe ``SELECT`` for *connector*.

    PostgreSQL / Redshift / Snowflake / SQL Server keep exact
    ``COUNT(*)`` + ``COUNT(DISTINCT col)``. BigQuery uses
    ``APPROX_COUNT_DISTINCT`` and normally uses ``__TABLES__`` metadata for
    row count (F-014-09). When that metadata reports zero or is unavailable,
    include exact ``COUNT(*)`` in the existing BigQuery cardinality probe.
    Spark uses ``approx_count_distinct`` plus ``COUNT(*)``.

    Returns ``(sql, sampled_columns, count_star_leading)`` where
    ``count_star_leading`` is True when ``row[0]`` is the table row count.
    A missing schema leaves the name for the source session to resolve.
    """
    max_cols = _profile_max_distinct_columns()
    cap = max_cols if max_cols > 0 else 40
    sample = columns[:cap]
    qualified = render_source_relation(connector, catalog, schema, table)
    if connector == "bigquery":
        parts = [
            # The alias keeps a column named like its table from meaning the whole row.
            f"APPROX_COUNT_DISTINCT(t.{quote_identifier(connector, col['column_name'])}) AS _cd_{i}"
            for i, col in enumerate(sample)
        ]
        if include_row_count:
            parts.insert(0, "COUNT(*) AS _row_count")
        sql = f"SELECT {', '.join(parts) if parts else '1'} FROM {qualified} AS t"
        return sql, sample, include_row_count
    if connector in ("hadoop_spark", "databricks"):
        parts = ["COUNT(*) AS _row_count"]
        for i, col in enumerate(sample):
            qi = quote_identifier(connector, col["column_name"])
            parts.append(f"approx_count_distinct({qi}) AS _cd_{i}")
        sql = f'SELECT {", ".join(parts)} FROM {qualified}'
        return sql, sample, True
    parts = ["COUNT(*) AS _row_count"]
    for i, col in enumerate(sample):
        qi = quote_identifier("postgresql", col["column_name"])
        parts.append(f"COUNT(DISTINCT {qi}) AS _cd_{i}")
    pg_qualified = render_source_relation("postgresql", catalog, schema, table)
    # Bug-11432: SQLGlot writes COUNT as COUNT_BIG for SQL Server (T-SQL COUNT
    # is INT and overflows above 2,147,483,647); the test asserts the output.
    sql = transpile_preview_sql(
        connector, f'SELECT {", ".join(parts)} FROM {pg_qualified}',
    )
    return sql, sample, True


def _apply_cardinality_row(row, sampled: list[dict], *, count_star_leading: bool = True) -> int:
    """Populate ``approx_distinct`` on *sampled* from a cardinality result row.

    When *count_star_leading* is True, ``row[0]`` is ``COUNT(*)`` and distinct
    counts follow. When False (usual BigQuery APPROX probe), every column is a
    distinct count and the function returns 0 for row_count (caller uses
    ``__TABLES__`` / table metadata).
    """
    if row is None:
        return 0
    offset = 1 if count_star_leading else 0
    row_count = _to_int(row[0]) if count_star_leading else 0
    for i, col in enumerate(sampled):
        col["approx_distinct"] = _to_int(row[i + offset])
    return row_count


_CARDINALITY_UNSUPPORTED = "Source type does not support distinct counts."
_CARDINALITY_UNAVAILABLE = "Source could not compute a distinct count."
_PG_DISTINCT_ERRORS = {"42883", "0A000"}
# Inspect nested Spark types without treating struct field names or comments as types.
_SPARK_TYPE_TOKEN = re.compile(
    r"`(?:``|[^`])*`|'(?:\\.|''|[^'\\])*'|"
    r"(?P<map>\bmap\s*<)|(?P<variant>\bvariant\b(?!\s*:))",
    re.IGNORECASE,
)
_SPARK_UNSUPPORTED_DISTINCT_TYPES = {"map", "variant"}
# pyodbc includes the SQL Server native error number in its diagnostic text.
_SQLSERVER_DISTINCT_ERROR = re.compile(
    r"\((?:306|421|8116|8117|8163|42213)\)(?: \(SQL\w+\))?(?:;|$)"
)


def _cardinality_candidates(columns: list[dict], unsupported_types: set[str]) -> list[dict]:
    candidates = []
    spark_types = _SPARK_UNSUPPORTED_DISTINCT_TYPES & unsupported_types
    for column in columns:
        data_type = column["data_type"]
        base_type = re.split(r"[<(]", data_type, maxsplit=1)[0].strip().lower()
        if base_type in unsupported_types or (
            spark_types
            and any(match.lastgroup in spark_types for match in _SPARK_TYPE_TOKEN.finditer(data_type))
        ):
            column["cardinality_skip_reason"] = _CARDINALITY_UNSUPPORTED
        else:
            candidates.append(column)
    return candidates


def _apply_consistent_cardinality_row(row, sampled: list[dict], reference_count: int | None) -> int | None:
    count = _to_int_or_none(row[0]) if row is not None else None
    if count is None or (reference_count is not None and count != reference_count):
        # All ratios use the same API row count. A later read may see newly committed rows.
        for column in sampled:
            column["cardinality_skip_reason"] = _CARDINALITY_UNAVAILABLE
        return None
    return _apply_cardinality_row(row, sampled)


async def _split_cardinality_batch(probe, batch: list[dict]) -> int | None:
    """Retry both halves of a rejected batch and reuse a successful row count."""
    mid = len(batch) // 2
    left_count = await probe(batch[:mid])
    right_count = await probe(batch[mid:])
    return left_count if left_count is not None else right_count


def _cardinality_on_cursor(cursor, connector: str, schema: str | None, table: str,
                           candidates: list[dict], *, catalog: str | None = None,
                           **execute_options) -> int | None:
    """Isolate rejected aggregates on an owned synchronous profiling cursor."""

    def probe(batch, reference_count=None):
        sql, sampled, _ = _build_cardinality_sql(connector, schema, table, batch, catalog=catalog)
        try:
            execute_introspection_cursor(cursor, connector, sql, **execute_options)
            row = cursor.fetchone()
        except (TimeoutError, QueryTimeoutError, DryRunWriteRefused):
            raise
        except Exception as error:  # noqa: BLE001 — cardinality is best-effort
            if reference_count is None:
                logger.warning("%s cardinality probe failed for %s.%s (%s)",
                               connector, schema, table, type(error).__name__)
                if sampled:
                    reference_count = probe([])
            if reference_count is not None and len(sampled) > 1:
                mid = len(sampled) // 2
                probe(sampled[:mid], reference_count)
                probe(sampled[mid:], reference_count)
            else:
                for column in sampled:
                    column["cardinality_skip_reason"] = _CARDINALITY_UNAVAILABLE
            return reference_count
        return _apply_consistent_cardinality_row(row, sampled, reference_count)

    return probe(candidates)


async def _cardinality_pg(connection_args, schema: str | None, table: str, columns: list[dict], *,
                          connector: str, catalog: str | None = None) -> int | None:
    """Keep comparable counts when a source rejects a distinct-count batch.

    A server error in one column's ``COUNT(DISTINCT ...)`` (an unsupported
    type, or a value its view cannot compute) splits the batch only while the
    relation itself can still be counted, so every kept count shares one row
    total and only the columns whose own probe fails lose their cardinality.
    """
    unsupported_types = {"json", "xml", "point"}
    if connector == "redshift":
        unsupported_types.update({"geometry", "geography", "hllsketch"})
    candidates = _cardinality_candidates(columns, unsupported_types)
    sql, sampled, _ = _build_cardinality_sql("postgresql", schema, table, candidates, catalog=catalog)
    fetch_once = partial(fetch_introspection_pg, connection_args, connector=connector)
    reference_count: int | None = None

    def raise_if_final(error):
        # Interruptions, refused writes and invalid settings are never retried.
        if isinstance(error, (ValueError, TimeoutError, QueryTimeoutError, DryRunWriteRefused)):
            raise error
        if getattr(error, "sqlstate", None) == "57014":  # The source cancelled the statement.
            raise error

    async def read_batch(fetch, sql, sampled):
        nonlocal reference_count
        rows = await fetch(sql)
        count = _apply_consistent_cardinality_row(rows[0] if rows else None, sampled, reference_count)
        if count is not None:
            reference_count = count
        return count

    async def probe(fetch, batch):
        sql, sampled, _ = _build_cardinality_sql("postgresql", schema, table, batch, catalog=catalog)
        try:
            return await read_batch(fetch, sql, sampled)
        except Exception as exc:
            return await recover(fetch, sampled, exc)

    async def recover(fetch, batch, error):
        raise_if_final(error)
        if isinstance(error, PostgresError) and reference_count is not None and len(batch) > 1:
            return await _split_cardinality_batch(partial(probe, fetch), batch)
        unsupported = getattr(error, "sqlstate", None) in _PG_DISTINCT_ERRORS
        for column in batch:
            column["cardinality_skip_reason"] = (
                _CARDINALITY_UNSUPPORTED if unsupported else _CARDINALITY_UNAVAILABLE
            )
        return None

    async def retry(fetch, error):
        if sampled:
            # Count the relation first: recover splits only once that row total
            # exists, and every recovered column is checked against it.
            await probe(fetch, [])
            await recover(fetch, sampled, error)
        return reference_count

    try:
        return await read_batch(fetch_once, sql, sampled)
    except Exception as error:
        logger.warning("Cardinality probe failed for %s.%s (%s)", schema, table, type(error).__name__)
        raise_if_final(error)
        if connector == "postgresql" and len(sampled) > 1 and isinstance(error, PostgresError):
            # Savepoints are PostgreSQL-specific: every recovery read sees one
            # snapshot. Redshift keeps independent reads checked against the
            # first row total.
            async with open_introspection_pg_snapshot(connection_args, connector=connector) as fetch:
                return await retry(fetch, error)
        return await retry(fetch_once, error)


def _bq_tables_row_count_sql(project: str, schema: str) -> str:
    """Metadata SELECT against dataset ``__TABLES__`` (F-014-09). Table id is bound."""
    from shared.connector_qualify import quote_identifier as qi
    dataset = extract_dataset("bigquery", schema)
    q_project = qi("bigquery", project)
    q_dataset = qi("bigquery", dataset)
    return (
        f"SELECT row_count FROM {q_project}.{q_dataset}.`__TABLES__` "
        f"WHERE table_id = @table_id"
    )


async def _bq_tables_row_count(
    client, project: str, schema: str, table: str, *, config: dict | None = None,
) -> int | None:
    """Read ``row_count`` from dataset ``__TABLES__`` (metadata, not a scan)."""
    from google.cloud import bigquery
    sql = _bq_tables_row_count_sql(project, schema)
    job_config = bigquery.QueryJobConfig()
    job_config.query_parameters = [
        bigquery.ScalarQueryParameter("table_id", "STRING", table),
    ]
    rows = await _bq_profile_rows(client, sql, job_config=job_config)
    if not rows:
        return None
    return _to_int_or_none(rows[0][0])


async def _profile_bq(creds, config, *, schema, table, catalog=None, **_kw):
    if schema is None:
        raise AuthoredSourceError("BigQuery physical table names require a dataset.")
    client, project = _open_bq_client(creds, config)
    holder = {"client": client}

    def close_client():
        owned = holder.pop("client", None)
        if owned is not None:
            owned.close()

    timeout_s = _get_source_timeout()
    async with _source_cleanup_boundary(
        lambda: asyncio.to_thread(close_client), "BigQuery profiling client close",
    ):
        try:
            async with asyncio.timeout(timeout_s):
                return await _profile_bq_client(
                    client, project, config, schema, table, close_client, catalog=catalog,
                )
        except TimeoutError as exc:
            raise QueryTimeoutError(
                f"BigQuery profiling exceeded {timeout_s}s; see SOURCE_CANCEL for cancellation outcome."
            ) from exc


async def _profile_bq_client(client, project, config, schema, table, close_client, *, catalog=None):
    # A registered name's own project wins over the client's billing project.
    catalog, schema = bigquery_dataset_parts(catalog, schema)
    project = catalog or project
    table_ref = qualify_table_name("bigquery", table, schema=schema, project_id=project)
    bq_table = await _run_ddl_bounded(
        lambda: client.get_table(table_ref, timeout=_get_source_timeout(), retry=None),
        "BigQuery profiling metadata", cancel=close_client, timeout_s=_get_source_timeout(),
    )
    row_count = _to_int_or_none(bq_table.num_rows)
    try:
        meta_count = await _bq_tables_row_count(client, project, schema, table, config=config)
        if meta_count is not None:
            row_count = meta_count
    except (QueryTimeoutError, DryRunWriteRefused):
        raise
    except Exception as exc:  # noqa: BLE001 — metadata is best-effort
        logger.warning(
            "BigQuery __TABLES__ row_count failed for %s.%s: %s",
            schema, table, exc,
        )
    columns = []
    candidates = []
    for f in bq_table.schema:
        column = {
            "column_name": f.name,
            "data_type": _bq_column_type(f).lower(),
            "is_nullable": f.mode != "REQUIRED",
            "approx_distinct": None,
        }
        columns.append(column)
        # BigQuery reports ARRAY<T> as the element type with REPEATED mode,
        # and STRUCT may be reported under its API name, RECORD.
        if f.mode == "REPEATED" or column["data_type"] in {"array", "struct", "record", "interval"}:
            column["cardinality_skip_reason"] = _CARDINALITY_UNSUPPORTED
        else:
            candidates.append(column)
    # The existing APPROX_COUNT_DISTINCT job already scans the sampled columns.
    # If metadata cannot establish a nonzero count, count rows in that job too;
    # COUNT(*) adds no data scan to the existing cardinality probe.
    needs_exact_count = row_count is None or row_count == 0
    if not candidates and not needs_exact_count:
        return columns, row_count
    if needs_exact_count:
        row_count = None

    async def probe(batch, *, recovery=False):
        nonlocal row_count
        sql, sampled, leading = _build_cardinality_sql(
            "bigquery", schema, table, batch,
            include_row_count=recovery or needs_exact_count, catalog=catalog,
        )
        try:
            result = await _bq_profile_rows(
                client, sql, job_config=_bq_job_config(config, purpose="introspect"),
            )
        except (TimeoutError, QueryTimeoutError, DryRunWriteRefused):
            raise
        except Exception as exc:  # noqa: BLE001 — isolate rejected aggregates
            if not recovery and sampled:
                logger.warning("BigQuery cardinality probe failed for %s.%s (%s)",
                               schema, table, type(exc).__name__)
                # Establish a readable source and a common denominator before
                # retrying smaller batches. Do not fan out a source outage.
                if await probe([], recovery=True) is not None and len(sampled) > 1:
                    return await _split_cardinality_batch(retry, sampled)
            elif recovery and len(sampled) > 1:
                return await _split_cardinality_batch(retry, sampled)
            for column in sampled:
                column["cardinality_skip_reason"] = _CARDINALITY_UNAVAILABLE
            return None
        if not result:
            return None
        if recovery and sampled:
            return _apply_consistent_cardinality_row(result[0], sampled, row_count)
        count = _apply_cardinality_row(result[0], sampled, count_star_leading=leading)
        if leading:
            row_count = count
        return row_count

    retry = partial(probe, recovery=True)
    await probe(candidates)
    return columns, row_count


async def _profile_spark(creds, config, *, schema, table, catalog=None,
                          tenant_session=None, **_kw):
    spark_defaults = await _spark_column_discovery_defaults(schema, tenant_session)
    stop = threading.Event()
    label = "Spark profiling"

    def _run(conn):
        columns = [
            {**column, "approx_distinct": None}
            for column in _spark_relation_columns(conn, catalog, schema, table)
        ]
        candidates = _cardinality_candidates(columns, _SPARK_UNSUPPORTED_DISTINCT_TYPES)
        cursor = _StopAwareCursor(conn.cursor(), stop, label)
        with _introspection_client_lifetime(cursor):
            row_count = _cardinality_on_cursor(
                cursor, "hadoop_spark", schema, table, candidates, catalog=catalog,
            )
            if stop.is_set():
                raise QueryTimeoutError(f"{label} interrupted during metadata work.")
            return columns, row_count
    return await _run_spark_introspection(creds, spark_defaults, _run, label, stop=stop)


async def _profile_snowflake(creds, config, *, schema, table, catalog=None, **_kw):
    stop = threading.Event()
    label = "Snowflake profiling"
    timeout_s = _get_source_timeout()

    def _run(conn):
        cursor = _StopAwareCursor(conn.cursor(), stop, label)
        with _introspection_client_lifetime(cursor):
            columns = [
                {**column, "data_type": column["data_type"].lower(), "approx_distinct": None}
                for column in _snowflake_relation_columns(cursor, catalog, schema, table, timeout_s)
            ]
            row_count = _cardinality_on_cursor(
                cursor, "snowflake", schema, table, columns, catalog=catalog, timeout=timeout_s,
            )
            if stop.is_set():
                raise QueryTimeoutError(f"{label} interrupted during metadata work.")
            return columns, row_count
    return await _run_snowflake_introspection(creds, config, _run, label, stop=stop)


async def _profile_sqlserver(creds, config, *, schema, table, catalog=None, **_kw):
    dsn = _build_sqlserver_dsn(creds, config)
    timeout_s = _get_source_timeout()

    async def _run():
        async with _sqlserver_introspect_runner(dsn, timeout_s, "SQL Server profile") as (cursor, run):
            columns = [
                {**column, "data_type": column["data_type"].lower(), "approx_distinct": None}
                for column in await _sqlserver_relation_columns(cursor, run, catalog, schema, table)
            ]
            candidates = _cardinality_candidates(
                columns, {"text", "ntext", "image", "xml", "geometry", "geography", "vector"},
            )
            reference_count: int | None = None
            row_only_attempted = False

            async def probe(batch):
                nonlocal reference_count, row_only_attempted
                sql, sampled, _ = _build_cardinality_sql("sqlserver", schema, table, batch, catalog=catalog)
                if not sampled:
                    row_only_attempted = True
                try:
                    await execute_introspection_sqlserver(cursor, run, sql)
                    row = await run(cursor.fetchone())
                    count = _apply_consistent_cardinality_row(row, sampled, reference_count)
                    if count is not None:
                        reference_count = count
                    return count
                except (TimeoutError, QueryTimeoutError, DryRunWriteRefused):
                    raise
                except Exception as exc:  # noqa: BLE001 — cardinality is best-effort
                    diagnostic = exc.args[1] if len(exc.args) > 1 else None
                    unsupported = isinstance(diagnostic, str) and _SQLSERVER_DISTINCT_ERROR.search(diagnostic)
                    if len(sampled) > 1:
                        if not unsupported and reference_count is None and not row_only_attempted:
                            # Verify the table can still be read before isolating an unknown error.
                            await probe([])
                        if unsupported or reference_count is not None:
                            return await _split_cardinality_batch(probe, sampled)
                    if not unsupported:
                        logger.warning("SQL Server cardinality probe failed for %s.%s (%s)",
                                       schema, table, type(exc).__name__)
                    for column in sampled:
                        column["cardinality_skip_reason"] = (
                            _CARDINALITY_UNSUPPORTED if unsupported else _CARDINALITY_UNAVAILABLE
                        )
                    return None

            await probe(candidates)
            if reference_count is None and not row_only_attempted:
                await probe([])
            return columns, reference_count

    return await asyncio.wait_for(_run(), timeout=timeout_s)


_PROFILE_DISPATCH = {
    "postgresql": _profile_pg,
    "bigquery": _profile_bq,
    "hadoop_spark": _profile_spark,
    "databricks": profile_databricks,
    "redshift": partial(_profile_pg, connector="redshift"),
    "snowflake": _profile_snowflake,
    "sqlserver": _profile_sqlserver,
}


async def profile_table(
    conn_obj: Any,
    *,
    schema: str | None,
    table: str,
    catalog: str | None = None,
    tenant_session: Any = None,
) -> tuple[list[dict], int | None]:
    """Return column metadata and row count for a single table.

    Returns ``(columns, row_count)``. Each column entry includes
    ``approx_distinct`` (may be ``None`` if cardinality wasn't fetched),
    an optional ``cardinality_skip_reason`` explaining an omitted count, and
    ``is_primary_key`` from the source catalogue (Bug-8618) — the same
    stamping ``discover_columns`` applies, so the "add classified tables"
    flow and the "sync columns" button persist the same key metadata for the
    same table instead of only one of them carrying it. A missing schema
    resolves in the source session; an explicit catalog is supported where
    the connector can identify the registered relation, as for discovery.
    """
    connector = _resolve_connector(conn_obj)
    if is_truncation_profile_ref(schema, table):
        raise AuthoredSourceError(
            "Truncation markers are not real tables and cannot be profiled "
            "(F-014-05)."
        )
    fn = _PROFILE_DISPATCH.get(connector)
    if fn is None:
        raise AuthoredSourceError(f"Unsupported connector type: {connector!r}")

    _guard_unconfigured(conn_obj)  # Bug-10551
    creds = _decrypt(conn_obj.encrypted_credentials)
    config = conn_obj.config or {}
    project_id = getattr(conn_obj, "project_id", None)
    # Bug-13236: no read-only metadata transaction waits on the source.
    await release_read_only_transaction(tenant_session)
    async with _audited_introspection(conn_obj, "introspect.profile", tenant_slug=session_tenant_id(tenant_session)):
        if connector == "redshift" and schema is None:
            relation = await _redshift_session_relation(creds, config, tenant_session, project_id, table)
            if relation is None:
                raise AuthoredSourceError(f"Table {table!r} was not found on the source session's search path.")
            schema, table = relation
        if connector == "snowflake" and schema is None and catalog is None:
            catalog, schema = await _snowflake_session_relation(creds, config, table) or (None, None)
        columns, row_count = await fn(
            creds, config,
            schema=schema,
            table=table,
            catalog=catalog,
            tenant_session=tenant_session,
            project_id=project_id,
        )
        located = {"schema": schema, "table": table, "catalog": catalog}
        columns = await _stamp_primary_keys(
            columns, connector=connector, creds=creds, config=config, **located,
            tenant_session=tenant_session, project_id=project_id,
        )
        columns = await _stamp_foreign_keys(
            columns, connector=connector, creds=creds, config=config, **located,
            tenant_session=tenant_session, project_id=project_id,
        )
        columns = await _stamp_collations(
            columns, connector=connector, creds=creds, config=config, **located,
            tenant_session=tenant_session, project_id=project_id,
        )
        return columns, row_count


_FIRST_NORMAL_OBJECT_ID = 16384
_SAFE_PG_TYPE_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_.\s"(),]*(?:\[\])*$')

_PG_ROUTINE_REPEATABILITY_SQL = """
WITH active_schemas AS (
    SELECT s.nspname, s.ord, n.oid AS nspoid
    FROM pg_catalog.unnest(pg_catalog.current_schemas(true)) WITH ORDINALITY AS s(nspname, ord)
    JOIN pg_catalog.pg_namespace n ON n.nspname = s.nspname
),
resolved_types AS (
    SELECT raw_type,
           t.oid::text::bigint AS type_oid,
           t.typtype::text AS typtype
    FROM pg_catalog.unnest(CAST($2 AS TEXT[])) AS raw_type
    LEFT JOIN pg_catalog.pg_type t ON t.oid = pg_catalog.to_regtype(raw_type)
),
resolved_columns AS (
    SELECT c.relation, c.name, t.oid::text::bigint AS type_oid, t.typtype::text AS typtype
    FROM pg_catalog.json_to_recordset(CAST($3 AS json)) AS c(relation text, name text)
    LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = pg_catalog.to_regclass(c.relation)
        AND a.attname = c.name AND a.attnum > 0 AND NOT a.attisdropped
    LEFT JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
),
scalar_types AS (
    SELECT t.oid::text::bigint AS oid, t.typname, t.typcategory = 'S' AS is_string,
           i.oid < 16384 AND i.pronamespace = t.typnamespace AND i.provolatile = 'i' AS immutable_input,
           i.oid < 16384 AND i.pronamespace = t.typnamespace AND i.provolatile = 's' AS stable_input,
           i.oid < 16384 AND i.pronamespace = t.typnamespace AND i.proisstrict AS strict_input,
           o.oid < 16384 AND o.pronamespace = t.typnamespace AND o.provolatile = 'i' AS immutable_output
    FROM pg_catalog.pg_type t
    JOIN pg_catalog.pg_proc i ON i.oid = t.typinput
    JOIN pg_catalog.pg_proc o ON o.oid = t.typoutput
    WHERE t.oid < 16384 AND t.typtype = 'b' AND t.typelem = 0
      AND t.typnamespace = 'pg_catalog'::regnamespace
),
procs AS (
    SELECT
        p.oid::text::bigint AS oid,
        n.nspname,
        s.ord AS schema_ord,
        p.proname,
        p.prokind::text AS prokind,
        p.provolatile::text AS provolatile,
        p.pronargs,
        p.pronargdefaults,
        p.provariadic::text::bigint AS provariadic,
        p.proargtypes::text AS arg_oids_text,
        (
            p.pronamespace = 'pg_catalog'::regnamespace
            AND p.oid < 16384
            AND p.provolatile = 'i'
            AND (
                p.prokind <> 'a'
                OR (
                    a.aggfnoid IS NOT NULL
                    AND NOT EXISTS (
                        SELECT 1
                        FROM pg_catalog.unnest(ARRAY[
                            a.aggtransfn::oid,
                            a.aggfinalfn::oid,
                            a.aggcombinefn::oid,
                            a.aggserialfn::oid,
                            a.aggdeserialfn::oid,
                            a.aggmtransfn::oid,
                            a.aggminvtransfn::oid,
                            a.aggmfinalfn::oid
                        ]) AS helper_oid
                        LEFT JOIN pg_catalog.pg_proc hp ON hp.oid = helper_oid
                        WHERE helper_oid <> 0
                          AND (
                              hp.oid IS NULL
                              OR hp.pronamespace <> 'pg_catalog'::regnamespace
                              OR hp.oid >= 16384
                              OR hp.provolatile <> 'i'
                          )
                    )
                )
            )
        ) AS is_repeatable_builtin
    FROM pg_catalog.pg_proc p
    JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
    LEFT JOIN active_schemas s ON s.nspoid = p.pronamespace
    LEFT JOIN pg_catalog.pg_aggregate a ON a.aggfnoid = p.oid
    WHERE p.proname = ANY(CAST($1 AS TEXT[]))
      AND (s.nspoid IS NOT NULL OR n.nspname = 'pg_catalog')
)
SELECT
    (SELECT COALESCE(pg_catalog.json_agg(pg_catalog.json_build_object(
        'nspname', nspname, 'ord', ord
    ) ORDER BY ord), '[]'::json) FROM active_schemas) AS schemas_json,
    (SELECT COALESCE(pg_catalog.json_agg(pg_catalog.json_build_object(
        'raw_type', raw_type, 'type_oid', type_oid, 'typtype', typtype
    )), '[]'::json) FROM resolved_types) AS types_json,
    (SELECT COALESCE(pg_catalog.json_agg(pg_catalog.json_build_object(
        'relation', relation, 'name', name, 'type_oid', type_oid, 'typtype', typtype
    )), '[]'::json) FROM resolved_columns) AS columns_json,
    (SELECT COALESCE(pg_catalog.json_agg(pg_catalog.json_build_object(
        'source', c.castsource::text::bigint, 'target', c.casttarget::text::bigint,
        'implicit', c.castcontext = 'i', 'method', c.castmethod::text,
        'builtin', c.oid < 16384,
        'immutable_function', p.oid < 16384 AND p.pronamespace = 'pg_catalog'::regnamespace
            AND p.provolatile = 'i'
    )), '[]'::json)
    FROM pg_catalog.pg_cast c
    LEFT JOIN pg_catalog.pg_proc p ON p.oid = c.castfunc
    WHERE c.castsource::text::bigint IN (
        SELECT type_oid FROM resolved_types UNION SELECT type_oid FROM resolved_columns
    )) AS casts_json,
    (SELECT COALESCE(pg_catalog.json_agg(t), '[]'::json) FROM scalar_types t) AS scalar_types_json,
    (SELECT COALESCE(pg_catalog.json_agg(t.typname), '[]'::json)
    FROM pg_catalog.pg_type t
    WHERE t.typname = ANY(CAST($1 AS TEXT[]))
      AND (t.typnamespace = 'pg_catalog'::regnamespace OR
           t.typnamespace IN (SELECT nspoid FROM active_schemas))) AS type_names_json,
    (SELECT COALESCE(pg_catalog.json_agg(pg_catalog.json_build_object(
        'name', o.oprname, 'left_oid', o.oprleft::text::bigint, 'right_oid', o.oprright::text::bigint,
        'repeatable', o.oid < 16384 AND o.oprnamespace = 'pg_catalog'::regnamespace
            AND p.oid < 16384 AND p.pronamespace = 'pg_catalog'::regnamespace AND p.provolatile = 'i'
    )), '[]'::json)
    FROM pg_catalog.pg_operator o
    LEFT JOIN pg_catalog.pg_proc p ON p.oid = o.oprcode
    WHERE o.oprname = ANY(CAST($4 AS NAME[])) AND pg_catalog.pg_operator_is_visible(o.oid)
    ) AS operators_json,
    (SELECT COALESCE(pg_catalog.json_agg(pg_catalog.json_build_object(
        'oid', oid, 'nspname', nspname, 'schema_ord', schema_ord,
        'proname', proname, 'prokind', prokind, 'provolatile', provolatile,
        'pronargs', pronargs, 'pronargdefaults', pronargdefaults,
        'provariadic', provariadic, 'arg_oids_text', arg_oids_text,
        'is_repeatable_builtin', is_repeatable_builtin
    )), '[]'::json) FROM procs) AS procs_json
"""


def _safe_pg_type_name(raw: str | None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or not _SAFE_PG_TYPE_RE.fullmatch(cleaned):
        return None
    depth = 0
    for char in cleaned:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return None
    return cleaned if depth == 0 else None


def _decode_json_column(value: Any) -> list[Any]:
    if isinstance(value, str):
        parsed = json.loads(value)
    else:
        parsed = value
    return list(parsed) if isinstance(parsed, list) else []


def _pg_cast_is_repeatable(cast, type_info, scalar_types, conversions) -> bool:
    from shared.semantic.standard_sql_functions import SourceColumnArgument

    source = cast.source_type
    if not isinstance(source, SourceColumnArgument):
        source = _safe_pg_type_name(source)
    source_oid, _ = type_info.get(source, (None, None))
    target_key = cast.target_type
    if not isinstance(target_key, SourceColumnArgument):
        target_key = _safe_pg_type_name(target_key)
    target_oid, _ = type_info.get(target_key, (None, None))
    target = scalar_types.get(target_oid)
    if target is None:
        return False
    # An unspecified CHAR or BIT length can still request typmod coercion.
    # Prove any target length coercion that PostgreSQL could use.
    length_cast = conversions.get((target_oid, target_oid))
    if not cast.implicit and length_cast and not (length_cast["builtin"] and length_cast["immutable_function"]):
        return False
    return _pg_conversion_is_repeatable(
        source_oid, target_oid, cast.literal, scalar_types, conversions, implicit=cast.implicit,
    )


def _pg_conversion_is_repeatable(
    source_oid, target_oid, literal, scalar_types, conversions, *, implicit=False,
) -> bool:
    from shared.sqlglot_time_of_query import has_fixed_temporal_literal_input

    target = scalar_types.get(target_oid)
    if target is None:
        return False
    if source_oid == 705:  # UNKNOWN literals are passed straight to the type input function.
        return bool(
            target["immutable_input"]
            or (literal is None and target["strict_input"])
            or (
                literal is not None and target["stable_input"]
                and has_fixed_temporal_literal_input(target["typname"], literal)
            )
        )
    actual = scalar_types.get(source_oid)
    if actual is None:
        return False
    if source_oid == target_oid:
        return True
    conversion = conversions.get((source_oid, target_oid))
    if conversion is None:
        # An explicit cast to a string type can use I/O without a pg_cast row.
        return bool(
            not implicit and target["is_string"] and actual["immutable_output"] and target["immutable_input"]
        )
    if not conversion["builtin"] or (implicit and not conversion["implicit"]):
        return False
    if conversion["method"] == "i":
        return bool(actual["immutable_output"] and target["immutable_input"])
    return conversion["method"] == "b" or bool(conversion["immutable_function"])


def _pg_operator_is_repeatable(operator, candidates, type_info, scalar_types, conversions) -> bool:
    from shared.semantic.standard_sql_functions import SourceColumnArgument

    unknown, text, varchar = 705, 25, 1043
    actual = tuple(
        type_info.get(arg if isinstance(arg, SourceColumnArgument) else _safe_pg_type_name(arg), (None, None))[0]
        for arg in operator.arg_types
    )
    if any(oid != unknown and oid not in scalar_types for oid in actual):
        return False

    signatures = []
    for candidate in candidates:
        left, right = candidate["left_oid"], candidate["right_oid"]
        signature = (left, right) if left else (right,)
        if len(signature) == len(actual):
            signatures.append((signature, candidate["repeatable"]))

    def conversions_are_repeatable(signature):
        return all(
            _pg_conversion_is_repeatable(oid, target, literal, scalar_types, conversions, implicit=True)
            for oid, target, literal in zip(actual, signature, operator.literals)
        )

    # PostgreSQL first looks for an exact signature. With a single untyped
    # operand in a binary operator it uses the other operand's type for this lookup.
    exact = actual
    if len(actual) == 2 and actual.count(unknown) == 1:
        exact = (next(oid for oid in actual if oid != unknown),) * 2
    accepted = [exact]
    # PostgreSQL has no varchar operators: it compares varchar as text, its
    # preferred string type, unless a visible operator declares varchar itself.
    if varchar in exact and set(exact) <= {varchar, text} and not any(
        varchar in signature for signature, _ in signatures
    ):
        accepted.append((text,) * len(exact))
    for wanted in accepted:
        for signature, repeatable in signatures:
            if signature == wanted and unknown not in wanted:
                return bool(repeatable and conversions_are_repeatable(signature))

    # Without an exact match PostgreSQL keeps the signatures with the most exact
    # operand types; admit the result only when a single one is left.
    # Domains, arrays and polymorphic arguments may coerce outside pg_cast.
    possible = [
        (signature, repeatable) for signature, repeatable in signatures
        if all(
            oid == unknown or oid == target or target not in scalar_types
            or conversions.get((oid, target), {}).get("implicit")
            for oid, target in zip(actual, signature)
        )
    ]
    if not possible:
        return False

    def exact_operands(signature):
        return sum(oid == target for oid, target in zip(actual, signature))

    most_exact = max(exact_operands(signature) for signature, _ in possible)
    possible = [entry for entry in possible if exact_operands(entry[0]) == most_exact]
    if len(possible) != 1:
        return False
    signature, repeatable = possible[0]
    return bool(repeatable and conversions_are_repeatable(signature))


def _evaluate_pg_routine_repeatability(
    routines: Any,
    explicit_casts: Any,
    operators: Any,
    schemas: list[dict[str, Any]],
    types: list[dict[str, Any]],
    columns: list[dict[str, Any]],
    casts: list[dict[str, Any]],
    scalar_type_rows: list[dict[str, Any]],
    type_names: set[str],
    procs: list[dict[str, Any]],
    operator_rows: list[dict[str, Any]],
) -> bool:
    from shared.semantic.standard_sql_functions import SourceColumnArgument

    unknown_type = 705
    text_type = 25
    any_type = 2276  # PostgreSQL's "any" passes the resolved value without coercion.
    schema_ord = {
        row["nspname"]: int(row["ord"])
        for row in schemas
        if isinstance(row, dict) and row.get("nspname") is not None and row.get("ord") is not None
    }
    type_info = {
        row["raw_type"]: (row.get("type_oid"), row.get("typtype"))
        for row in types
        if isinstance(row, dict) and row.get("raw_type") is not None
    }
    type_info.update({
        SourceColumnArgument(row["relation"], row["name"]): (row["type_oid"], row["typtype"])
        for row in columns
    })
    conversions = {(row["source"], row["target"]): row for row in casts}
    scalar_types = {row["oid"]: row for row in scalar_type_rows}
    if not all(
        _pg_cast_is_repeatable(cast, type_info, scalar_types, conversions) for cast in explicit_casts
    ):
        return False
    operators_by_name: dict[str, list[dict[str, Any]]] = {}
    for row in operator_rows:
        operators_by_name.setdefault(row["name"], []).append(row)
    if not all(
        _pg_operator_is_repeatable(
            operator, operators_by_name.get(operator.name, ()), type_info, scalar_types, conversions,
        )
        for operator in operators
    ):
        return False
    implicit_casts = {
        pair: row["builtin"] and row["method"] == "b"
        for pair, row in conversions.items() if row["implicit"]
    }
    procs_by_name: dict[str, list[dict[str, Any]]] = {}
    for row in procs:
        if isinstance(row, dict) and row.get("proname") is not None:
            procs_by_name.setdefault(str(row["proname"]), []).append(row)

    pg_catalog_ord = schema_ord.get("pg_catalog")

    for routine in routines:
        if routine.schema is not None and routine.schema != "pg_catalog":
            return False
        if routine.schema is None and pg_catalog_ord is None:
            return False
        matching = procs_by_name.get(routine.name, [])
        if not matching:
            return False
        catalog_procs = [p for p in matching if p.get("nspname") == "pg_catalog"]
        if routine.schema == "pg_catalog":
            non_builtin_visible = [
                p for p in catalog_procs if int(p.get("oid") or 0) >= _FIRST_NORMAL_OBJECT_ID
            ]
        else:
            non_builtin_visible = [
                p for p in matching
                if p.get("schema_ord") is not None
                and (p.get("nspname") != "pg_catalog" or int(p.get("oid") or 0) >= _FIRST_NORMAL_OBJECT_ID)
            ]
            if any(int(p["schema_ord"]) < pg_catalog_ord for p in non_builtin_visible):
                return False

        # Proof rule 1: exact concrete non-domain built-in match in pg_catalog
        # when no routine of the same name precedes pg_catalog on search_path.
        wanted_oids = []
        for raw_arg in routine.arg_types:
            arg = raw_arg if isinstance(raw_arg, SourceColumnArgument) else _safe_pg_type_name(raw_arg)
            type_oid, typtype = type_info.get(arg, (None, None))
            if type_oid is None or typtype == "d":
                return False
            wanted_oids.append(type_oid)

        signatures = [
            (p, [int(tok) for tok in str(p.get("arg_oids_text") or "").split()])
            for p in catalog_procs if not routine.is_aggregate or p.get("prokind") == "a"
        ]
        if unknown_type not in wanted_oids:
            exact_matches = [
                p for p, signature in signatures
                if not p["provariadic"] and signature == wanted_oids
            ]
            if exact_matches:
                if all(bool(p.get("is_repeatable_builtin")) for p in exact_matches):
                    continue
                return False

        # Without an exact match, prove every candidate PostgreSQL could use.
        # Only built-in binary coercions, untyped strings sent to built-in
        # text input, and unchanged values passed to "any" are proven here.
        # A one-argument call named after a type can also mean an I/O cast.
        if non_builtin_visible or (len(wanted_oids) == 1 and routine.name in type_names):
            return False
        nargs = len(routine.arg_types)
        candidates = []
        for p, signature in signatures:
            if p["provariadic"] or p["pronargdefaults"]:
                if nargs >= len(signature) - p["pronargdefaults"] - bool(p["provariadic"]):
                    return False
                continue
            if len(signature) != nargs:
                continue
            args_proven = []
            for actual, expected in zip(wanted_oids, signature):
                if actual == unknown_type:
                    args_proven.append(expected == text_type)
                elif actual == expected or expected == any_type:
                    args_proven.append(True)
                elif (actual, expected) in implicit_casts:
                    args_proven.append(implicit_casts[actual, expected])
                elif actual in scalar_types and expected in scalar_types:
                    break  # No implicit conversion between these concrete scalar types.
                else:
                    args_proven.append(False)  # PostgreSQL-specific coercion, e.g. arrays.
            else:
                candidates.append(p["is_repeatable_builtin"] and all(args_proven))
        if not candidates or not all(candidates):
            return False

    return True


async def source_expressions_are_repeatable(
    conn_obj: Any,
    routines: Any,
    explicit_casts: Any,
    *,
    operators: Any = (),
    tenant_session: Any,
) -> bool:
    """Whether all routines, operators and casts resolve to repeatable PostgreSQL built-ins.

    Read-only catalogue introspection under the connection's effective
    ``search_path``. Fails closed (``False``) on non-PostgreSQL sources,
    missing credentials, non-builtin or shadowed routines, or lookup errors.
    """
    from shared.semantic.standard_sql_functions import SourceColumnArgument

    routine_list = tuple(routines or ())
    cast_list = tuple(explicit_casts)
    operator_list = tuple(operators)
    if not (routine_list or cast_list or operator_list):
        return True
    if conn_obj is None or tenant_session is None:
        return False
    if _resolve_connector(conn_obj) != "postgresql":
        return False
    if connection_credentials_missing(conn_obj):
        return False
    if any(r.schema is not None and r.schema != "pg_catalog" for r in routine_list):
        return False

    names = sorted({r.name for r in routine_list})
    cast_types = {raw for cast in cast_list for raw in (cast.source_type, cast.target_type)}
    argument_types = cast_types | {raw for call in (*routine_list, *operator_list) for raw in call.arg_types}
    if None in argument_types:
        return False
    type_names = sorted({safe for raw in argument_types if (safe := _safe_pg_type_name(raw)) is not None})
    columns = {raw for raw in argument_types if isinstance(raw, SourceColumnArgument)}
    try:
        creds = _decrypt(conn_obj.encrypted_credentials)
        config = conn_obj.config or {}
        project_id = getattr(conn_obj, "project_id", None)
        connection_args = await _pg_introspection_connection_args(
            creds, config, tenant_session, project_id,
        )
        await release_read_only_transaction(tenant_session)
        search_path_schema = config.get("schema") or config.get("dataset") or None
        async with _audited_introspection(
            conn_obj, "introspect.routine_repeatability",
            tenant_slug=session_tenant_id(tenant_session),
        ):
            rows = await fetch_introspection_pg(
                connection_args,
                _PG_ROUTINE_REPEATABILITY_SQL,
                names,
                type_names,
                json.dumps([
                    {"relation": ref.relation, "name": ref.name}
                    for ref in sorted(columns, key=lambda ref: (ref.relation, ref.name))
                ]),
                sorted({operator.name for operator in operator_list}),
                connector="postgresql",
                search_path_schema=search_path_schema,
            )
    except Exception:
        logger.debug(
            "Routine repeatability introspection failed; failing closed to live execution",
            exc_info=True,
        )
        return False
    if not rows:
        return False
    row = rows[0]
    return _evaluate_pg_routine_repeatability(
        routine_list,
        cast_list,
        operator_list,
        _decode_json_column(row["schemas_json"]),
        _decode_json_column(row["types_json"]),
        _decode_json_column(row["columns_json"]),
        _decode_json_column(row["casts_json"]),
        _decode_json_column(row["scalar_types_json"]),
        set(_decode_json_column(row["type_names_json"])),
        _decode_json_column(row["procs_json"]),
        _decode_json_column(row["operators_json"]),
    )
