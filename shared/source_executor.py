"""Connector-agnostic source-database executor.

Every site that needs to run raw SQL against a tenant's source database
should use ``execute_source_sql`` instead of building a connector-specific
code path.  Connector dispatch happens once here; callers never branch on
connector type.

Supported connectors: ``postgresql``, ``bigquery``, ``hadoop_spark``,
``databricks``, ``redshift``, ``snowflake``, ``sqlserver``.

Databricks SQL Warehouses run Spark SQL; they share the Spark statement shapes
and threaded DB-API execution, opened through the Databricks SQL connector.

Redshift is PostgreSQL wire-compatible; queries and DDL use the same
asyncpg executor as PostgreSQL.

SQL Server uses ``aioodbc`` (async wrapper over pyodbc/ODBC) with bracket
identifier quoting (``[identifier]``).
"""
from __future__ import annotations

import asyncio
import threading
import hashlib
import inspect
import json
import logging
import math
import os
import re
import struct
import time
from base64 import b64encode
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from concurrent.futures import Future
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

from shared.config.source_db import resolve_source_db_endpoint
from shared.connection_time_zone import spark_result_timestamps_are_aware
from shared.connector_qualify import CONNECTOR_TO_SQLGLOT_DIALECT
from shared.db.tenant_admission import (
    admit_scheduled_tenant_work,
    admit_tenant_statement,
    current_scheduled_tenant_work,
)
from shared.db.transaction_release import release_read_only_transaction
from shared.dry_run_write_fence import (
    DryRunWriteRefused,
    in_dry_run_write_fence,
    refuse_under_dry_run,
)
from shared.error_sanitizer import (
    AuthoredSourceError,
    BigQueryJobReadError,
    BigQueryLocationMismatchError,
    BigQueryRelationMissingError,
    bigquery_not_found_resource,
)
from shared.schemas.connection_type import normalize_connection_type

from shared.sqlglot_compat import SingleStatementError, contains_write_expression, parse_single_statement

logger = logging.getLogger(__name__)

_SQLSERVER_ODBC = json.loads(
    (Path(__file__).with_name("config") / "sqlserver_odbc.json").read_text(encoding="utf-8")
)


def _source_sql_dialect(connector_or_connection: Any) -> str:
    """Return the SQL grammar for a connection or connector token."""
    if isinstance(connector_or_connection, str):
        raw = connector_or_connection
    else:
        raw = getattr(connector_or_connection, "connection_type", None)
    connector = normalize_connection_type((raw or "").lower())
    dialect = CONNECTOR_TO_SQLGLOT_DIALECT.get(connector)
    if dialect is None:
        raise ValueError(f"Unsupported connector type: {connector!r}")
    return dialect


def _parse_source_statement(connector_or_connection: Any, sql: str) -> exp.Expression:
    dialect = _source_sql_dialect(connector_or_connection)
    try:
        statement = parse_single_statement(sql, read=dialect)
    except (ParseError, TokenError) as exc:
        raise ValueError(f"Could not parse exactly one source SQL statement ({dialect})") from exc
    # T-SQL permits adjacent statements without a semicolon. The parser
    # can group them inside a block or fall back to an opaque command.
    if dialect == "tsql" and statement.find(exp.Block, exp.Command) is not None:
        raise SingleStatementError("Could not verify exactly one SQL Server statement")
    return statement


def _refuse_dry_run_source_sql(reason: str) -> None:
    """Raise the same fail-closed error as every other dry-run write boundary."""
    raise DryRunWriteRefused(
        "Refused to execute source SQL during a dry run: "
        f"{reason}. A dry run may issue exactly one structurally read-only "
        "query; it must not mutate source state."
    )


def _read_only_refusal(statement: exp.Expression) -> str | None:
    """Why a parsed statement is not a structurally read-only query, or None."""
    if not isinstance(statement, exp.Query):
        return "statement is not a recognised read-only query"
    # A SELECT can still carry SELECT ... INTO or a DML/DDL CTE.  Reject those
    # expression nodes as well as non-query roots; accepting only the root
    # class would otherwise make the check trivially bypassable.
    if contains_write_expression(statement):
        return "query contains a DML, DDL, procedural, or other write expression"
    return None


def assert_read_only_source_query(connector_or_connection: Any, sql: str) -> None:
    """Require exactly one structurally read-only query in the connector's dialect.

    The one read-only check for source SQL: the dry-run fence and every route
    that accepts a read-only statement use it. Raises ``ValueError`` when the
    statement does not parse in the connector's dialect, is not exactly one
    statement, or can write or lock.
    """
    refusal = _read_only_refusal(_parse_source_statement(connector_or_connection, sql))
    if refusal is not None:
        raise ValueError(f"Refused to execute non-read-only source SQL: {refusal}.")


def _assert_dry_run_read_query(
    connector_or_connection: Any,
    sql: str,
) -> None:
    """Require one source statement, with the read-only check in previews."""
    dry_run = in_dry_run_write_fence()
    try:
        statement = _parse_source_statement(connector_or_connection, sql)
    except Exception as exc:
        if dry_run:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            _refuse_dry_run_source_sql(reason)
        raise
    if dry_run and (refusal := _read_only_refusal(statement)) is not None:
        _refuse_dry_run_source_sql(refusal)


class UnconfiguredConnectionError(AuthoredSourceError):
    """Raised when a query targets a placeholder / unconfigured connection.

    Bug-5860: connections created during credentialless project import carry
    ``config={"unconfigured": True}``. Queries against them must fail closed
    rather than falling through to the system fallback host with empty
    credentials.
    """
    pass


def connection_is_placeholder(conn_obj: Any) -> bool:
    """True for an imported connection nobody has completed yet."""
    return bool((getattr(conn_obj, "config", None) or {}).get("unconfigured"))


def connection_credentials_missing(conn_obj: Any) -> bool:
    """True when a connection has no usable stored credentials.

    The one rule behind the "credentials required" state (Bug-10551): the
    connection is an import placeholder (``config.unconfigured``), or its
    encrypted credential blob is empty or decrypts to an empty object, or a
    BigQuery connection has no stored key after explicit removal.
    A blob that does not decrypt is NOT reported here; the normal path keeps
    reporting that as the key-rotation fault it is.
    """
    if connection_is_placeholder(conn_obj):
        return True
    blob = getattr(conn_obj, "encrypted_credentials", None)
    if not blob:
        return True
    try:
        creds = _decrypt(blob)
        if not creds:
            return True
        if normalize_connection_type((getattr(conn_obj, "connection_type", "") or "").lower()) == "bigquery":
            return not creds.get("service_account_json", creds.get("private_key"))
        return False
    except Exception:
        return False


def unconfigured_connection_message(conn_obj: Any, *, missing_host: bool = False) -> str:
    name = getattr(conn_obj, "display_name", None) or "unknown"
    if missing_host:
        return f"Connection '{name}' has no host. Enter it in Connections before using it."
    return (
        f"Connection '{name}' has no stored credentials. "
        "Enter them in Connections before using it."
    )


def _guard_unconfigured(conn_obj: Any) -> None:
    """Raise early if the connection has no usable stored credentials.

    Called at every public source-executor entry point so that queries
    against unconfigured connections are rejected deterministically, with a
    clear connection error, instead of reaching the connector library with
    empty credentials (Bug-5860; Bug-10551 added the empty-blob case: an
    imported BigQuery connection failed with google-auth's "Service account
    info was not in the expected format").
    """
    if connection_credentials_missing(conn_obj):
        raise UnconfiguredConnectionError(unconfigured_connection_message(conn_obj))


# F-030-22: source-access audit tracing defaults ON. This is the bypass-detection
# control the architecture relies on ("source access is traced via [SOURCE_AUDIT]");
# leaving it opt-in meant it produced nothing unless an operator set the env var,
# so the control was effectively absent by default. An explicit
# TESSALLITE_SOURCE_AUDIT="0" is now required to silence it.
_SOURCE_AUDIT = os.environ.get("TESSALLITE_SOURCE_AUDIT", "1") != "0"


# Purpose declared by every user-query entry point. Only jobs of this purpose
# carry a connection's query-cost cap; Tessallite's own builds and refreshes
# never do (owner ruling 2026-10-17, architecture_query-cost-caps.md).
USER_QUERY_PURPOSE = "user_query"


def _parse_bq_max_bytes(raw: Any, *, allow_unset: bool = False) -> int | None:
    """Parse a positive whole-byte cap; unset values are handled separately."""
    if raw is None:
        if allow_unset:
            return None
        raise ValueError("bq_max_bytes_billed must be a positive integer byte count")
    if isinstance(raw, bool):
        raise ValueError("bq_max_bytes_billed must be a positive integer byte count")
    if isinstance(raw, int):
        cap = raw
    elif isinstance(raw, str) and re.fullmatch(r"[0-9]+", raw.strip()):
        cap = int(raw.strip())
    else:
        raise ValueError("bq_max_bytes_billed must be a positive integer byte count")
    if cap <= 0:
        raise ValueError("bq_max_bytes_billed must be a positive integer byte count")
    return cap


def _resolve_bq_max_bytes(config: dict) -> int | None:
    """Resolve a connection cap; legacy blank values are also uncapped."""
    if "bq_max_bytes_billed" not in config:
        logger.debug("BigQuery user query running without a connection cost cap")
        return None
    raw = config["bq_max_bytes_billed"]
    if isinstance(raw, str) and not raw.strip():
        return None
    return _parse_bq_max_bytes(raw, allow_unset=True)


def normalize_connection_cost_cap(connection_type: str | None, config: dict | None) -> dict:
    """Normalize an admin-supplied cap without applying creation defaults."""
    config = dict(config or {})
    if normalize_connection_type((connection_type or "").lower()) == "bigquery":
        if "bq_max_bytes_billed" in config:
            parsed = _parse_bq_max_bytes(config["bq_max_bytes_billed"], allow_unset=True)
            config["bq_max_bytes_billed"] = parsed
    return config


# The largest whole number every JavaScript number holds exactly (2**53 - 1).
_BROWSER_EXACT_INTEGER_LIMIT = 9_007_199_254_740_991


def cost_cap_for_browser(config: dict | None) -> dict:
    """The config with a cap a browser cannot hold exactly as decimal text.

    A JSON number above 2**53 - 1 is rounded when a browser reads it, and an
    edit or a re-imported file would then save a different byte count.
    ``_parse_bq_max_bytes`` reads the text back exactly; smaller caps stay
    numbers."""
    config = dict(config or {})
    cap = config.get("bq_max_bytes_billed")
    if isinstance(cap, int) and not isinstance(cap, bool) and cap > _BROWSER_EXACT_INTEGER_LIMIT:
        config["bq_max_bytes_billed"] = str(cap)
    return config


def seed_new_connection_cost_cap(connection_type: str | None, config: dict | None) -> dict:
    """Config of a NEW connection: a BigQuery connection that states no cap takes
    ``DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED`` (0 = none).

    Called wherever a connection is created (the admin create route, project
    import, the demo seed). It only seeds the connection's own
    ``bq_max_bytes_billed``; the default is never read at run time
    (architecture_query-cost-caps.md)."""
    from shared.config.settings import get_settings

    config = normalize_connection_cost_cap(connection_type, config)
    default_cap = get_settings().DEFAULT_CONNECTION_BQ_MAX_BYTES_BILLED
    is_bigquery = normalize_connection_type((connection_type or "").lower()) == "bigquery"
    if is_bigquery:
        if default_cap and "bq_max_bytes_billed" not in config:
            config["bq_max_bytes_billed"] = _parse_bq_max_bytes(default_cap)
    return config


class QueryTimeoutError(Exception):
    """Raised when a source-database query exceeds the configured timeout."""
    pass


class WriteOutcomeUnknownError(Exception):
    """A commit was not acknowledged; reconcile the write before retrying."""


class SourceResultTooLargeError(Exception):
    """Raised when a routed user query returns more rows than the configured cap.

    F-014-02 (Bug-7984): the routed user-query path enforces ``result.max_rows``
    inside the shared execution gateway so the cap can never be bypassed by a
    caller that opens its own driver. The query-router adapter translates this
    into its own ``ResultTooLargeError`` so the HTTP layer's existing handling is
    unchanged.
    """


BIGQUERY_REQUEST_MAX_BYTES = 10_000_000


class BigQueryComparisonRequestTooLarge(SourceResultTooLargeError):
    """The SDK request exceeded the wire budget before submitting a job."""

    def __init__(self, excess_bytes: int):
        super().__init__("BigQuery comparison inputs exceed the request size limit.")
        self.excess_bytes = excess_bytes


# Bug-10603: rows are read from the driver in batches of this size, so a result
# is never held whole before the row and byte caps are checked. One batch is the
# most a cap can overshoot by, so it is kept small.
_FETCH_BATCH_ROWS = 1_000


def _value_bytes(value: Any, stop_above: int | None = None) -> int:
    """Approximate retained size of one result value (cheap, deterministic).

    An array or object value is counted with everything it holds. Counting
    stops once the total passes *stop_above*: the caller refuses the result
    at that point, so the rest of the value need not be walked.
    """
    total, pending = 0, [value]
    while pending:
        item = pending.pop()
        if item is None:
            total += 1
        elif isinstance(item, (str, bytes, bytearray, memoryview)):
            total += len(item) + 16
        else:
            total += 16
            if isinstance(item, dict):
                pending.extend(item.keys())
                pending.extend(item.values())
            elif isinstance(item, (list, tuple, set, frozenset)):
                pending.extend(item)
        if stop_above is not None and total > stop_above:
            break
    return total


class _ResultBudget:
    """Bug-10603: the row and byte caps applied WHILE a result is read.

    A routed query stops reading at ``max_rows + 1`` rows or once the retained
    size passes ``max_bytes``, and raises ``SourceResultTooLargeError``; the
    remaining rows are never fetched into the process. ``None`` disables a cap.
    """

    def __init__(self, max_rows: int | None, max_bytes: int | None) -> None:
        self.max_rows = max_rows
        self.max_bytes = max_bytes
        self.rows = 0
        self.bytes = 0

    def add(self, values: Any) -> None:
        self.rows += 1
        if self.max_rows is not None and self.rows > self.max_rows:
            raise SourceResultTooLargeError(
                f"Result exceeds {self.max_rows} rows. "
                "Add filters or raise the result.max_rows setting."
            )
        if self.max_bytes is not None:
            for value in values:
                self.bytes += _value_bytes(value, self.max_bytes - self.bytes)
                if self.bytes > self.max_bytes:
                    break
            if self.bytes > self.max_bytes:
                raise SourceResultTooLargeError(
                    f"Result exceeds {self.max_bytes} bytes in memory. "
                    "Add filters or raise the result.max_source_bytes setting."
                )


def _read_cursor_bounded(cursor: Any, budget: _ResultBudget) -> list[tuple]:
    """Read a DB-API cursor in batches under *budget* (blocking drivers)."""
    out: list[tuple] = []
    while True:
        batch = cursor.fetchmany(_FETCH_BATCH_ROWS)
        if not batch:
            return out
        for row in batch:
            budget.add(row)
            out.append(row)


def _open_snowflake(
    creds: dict,
    config: dict,
    *,
    login_timeout: int | None = None,
    network_timeout: int | None = None,
    keep_alive: bool = False,
    paramstyle: str | None = None,
):
    """Open a Snowflake connection from decrypted credentials and config.

    Bug-7159: *keep_alive* enables ``client_session_keep_alive`` so long-running
    batch operations (cross-database materialisation, streaming inserts) keep the
    Snowflake session alive past the default 4-hour idle timeout. Short query-path
    calls leave it off (default) to avoid unnecessary heartbeat traffic.
    """
    import snowflake.connector  # type: ignore[import-untyped]

    kwargs: dict[str, Any] = dict(
        **_snowflake_location(creds, config),
        user=creds.get("username", ""),
        password=creds.get("password", ""),
        warehouse=creds.get("warehouse", config.get("warehouse", "")),
        role=creds.get("role", config.get("role", "")),
    )
    if login_timeout is not None:
        kwargs["login_timeout"] = login_timeout
    if network_timeout is not None:
        kwargs["network_timeout"] = network_timeout
    if keep_alive:
        kwargs["client_session_keep_alive"] = True
    if paramstyle is not None:
        kwargs["paramstyle"] = paramstyle
    from shared.connection_time_zone import connect_params

    kwargs.update(connect_params("snowflake", config))  # constitution 4.18
    return snowflake.connector.connect(**kwargs)


def _stop_snowflake_statements(conn: Any) -> None:
    """Ask Snowflake to stop what this session is running.

    Closing a session does not stop its running statement: it goes on, and
    is paid for, until it ends (Bug-13790). A failure to ask never prevents
    the close that follows; the statement's own timeout still ends it.
    """
    try:
        conn.cursor().execute(f"SELECT SYSTEM$CANCEL_ALL_QUERIES({int(conn.session_id)})", timeout=10)
    except Exception as exc:  # noqa: BLE001 - the close must still happen
        logger.warning("[SOURCE_CANCEL] Snowflake statement stop failed (%s)", type(exc).__name__)


class _NativeHandle:
    """The one connection a worker owns, closed once by the worker or by its interrupter."""

    def __init__(self, stop_statements: Any = None) -> None:
        self._held: list[Any] = []
        self._stop_statements = stop_statements

    def hold(self, conn: Any) -> None:
        self._held.append(conn)

    def close(self) -> None:
        self._release(None)

    def interrupt(self) -> None:
        self._release(self._stop_statements)

    def _release(self, before: Any) -> None:
        try:
            conn = self._held.pop()
        except IndexError:
            return
        try:
            if before is not None:
                before(conn)
        finally:
            conn.close()


def _snowflake_location(creds: dict, config: dict) -> dict:
    return {
        "account": creds.get("account", ""),
        "database": creds.get("database", config.get("database", "")),
        "schema": creds.get("schema", config.get("schema", "")),
    }


async def _apply_session_time_zone(raw: Any, conn_obj: Any) -> None:
    """Constitution 4.18: run a pooled session in the connection's time zone.

    Pooled PostgreSQL/Redshift sessions are reset on release, so the zone is set
    on every checkout, like ``statement_timeout``.
    """
    from shared.connection_time_zone import session_statement

    statement = session_statement(getattr(conn_obj, "connection_type", None), getattr(conn_obj, "config", None))
    if statement:
        await raw.execute(statement)


def _escape_odbc_value(val: str) -> str:
    """Escape a value for ODBC connection string: wrap in braces if it
    contains semicolons, braces, or equals signs."""
    if any(c in val for c in (";", "=", "{", "}")):
        return "{" + val.replace("}", "}}") + "}"
    return val


def _bq_service_account_credentials(sa_info: dict):
    """Build BigQuery credentials from a tenant-uploaded service-account blob.

    The uploaded key file names its own sign-in addresses, and
    ``google.oauth2.service_account.Credentials`` posts the signed assertion
    to the ``token_uri`` it finds there. Every construction site goes through
    here, so a key file that names an address other than Google's is refused
    on every path.
    """
    from google.oauth2 import service_account
    from shared.security.service_account_key import (
        assert_service_account_endpoints_allowed,
    )

    assert_service_account_endpoints_allowed(sa_info)
    return service_account.Credentials.from_service_account_info(sa_info)


def _spark_connect_kwargs(creds: dict) -> dict:
    """Build the PyHive connect kwargs from decrypted Spark/Hive credentials.

    One builder for the query, bulk insert and raw connection paths. A
    connection with no host is a misconfiguration, never a default address.
    """
    host = creds.get("host")
    if not host:
        raise ValueError(
            "Spark/Hive connection is missing a host. Set the Thrift server "
            "host in the connection credentials."
        )
    kwargs: dict = {
        "host": host,
        "port": int(creds.get("port", 10000)),
        "database": creds.get("database", "default"),
    }
    if creds.get("auth_method", "NOSASL") == "LDAP":
        kwargs["auth"] = "LDAP"
        kwargs["username"] = creds.get("username", "")
        kwargs["password"] = creds.get("password", "")
    else:
        kwargs["auth"] = "NOSASL"
    return kwargs


def _spark_result_rows(description: list | tuple, records: Iterable[tuple], *, time_zone: str | None = None) -> tuple[list[dict], list[str]]:
    """Restore PyHive's DATE type and a timestamp's explicit UTC session zone."""
    columns = disambiguate_column_names([field[0] for field in description])
    dates = [index for index, field in enumerate(description)
             if len(field) > 1 and field[1] == "DATE_TYPE"]
    utc_timestamps = (
        [index for index, field in enumerate(description)
         if len(field) > 1 and field[1] == "TIMESTAMP_TYPE"]
        if spark_result_timestamps_are_aware(time_zone) else []
    )
    result = []
    for record in records:
        values = list(record)
        for index in dates:
            if isinstance(values[index], str):
                values[index] = date.fromisoformat(values[index])
        for index in utc_timestamps:
            if isinstance(values[index], datetime) and values[index].tzinfo is None:
                values[index] = values[index].replace(tzinfo=timezone.utc)
        result.append(dict(zip(columns, values)))
    return result, columns


_SEMI_STRUCTURED_RESULT_TYPES = frozenset({"ARRAY", "MAP", "OBJECT", "STRUCT", "VARIANT"})


def _spark_column_types(columns: list[str], description: list | tuple) -> dict[str, str]:
    """Result types that PyHive and the Databricks connector report by name."""
    types: dict[str, str] = {}
    for name, field in zip(columns, description):
        if len(field) < 2 or not isinstance(field[1], str):
            continue
        native_type = field[1].upper().removesuffix("_TYPE")
        if native_type in {"DECIMAL", "NUMERIC"} and len(field) >= 6:
            native_type = _result_type_with_decimal_shape(native_type, field[4], field[5])
        types[name] = native_type
    return types


def _sqlserver_column_types(columns: list[str], description: list | tuple) -> dict[str, str]:
    """Result types that ODBC reports as Python value types."""
    types: dict[str, str] = {}
    for name, field in zip(columns, description):
        value_type = field[1]
        if value_type is Decimal and field[4] is not None and field[5] is not None:
            types[name] = f"DECIMAL({field[4]},{field[5]})"
        elif value_type in (bytes, bytearray):
            types[name] = "VARBINARY"
        elif isinstance(value_type, type):
            types[name] = "VARCHAR" if value_type is str else value_type.__name__
    return types


def _databricks_connect_kwargs(creds: dict, config: dict) -> dict:
    """Build the Databricks SQL connector kwargs from decrypted credentials.

    A SQL Warehouse is addressed by workspace host and HTTP path and signed in
    with an access token (personal or service principal). The catalog and schema
    set the session defaults, so ``schema.table`` references resolve in them.
    """
    host = creds.get("server_hostname") or config.get("server_hostname")
    http_path = creds.get("http_path") or config.get("http_path")
    token = creds.get("access_token")
    if not host or not http_path or not token:
        raise ValueError(
            "Databricks connection needs a server hostname, an HTTP path and an "
            "access token. Set them in the connection credentials."
        )
    kwargs: dict = {"server_hostname": host, "http_path": http_path, "access_token": token}
    catalog = creds.get("catalog") or config.get("catalog")
    schema = creds.get("schema") or config.get("schema")
    if catalog:
        kwargs["catalog"] = catalog
    if schema:
        kwargs["schema"] = schema
    return kwargs


def _databricks_connect_with_credentials(creds: dict, config: dict) -> Any:
    from databricks import sql as databricks_sql  # type: ignore[import-untyped]
    return databricks_sql.connect(**_databricks_connect_kwargs(creds, config))


def _databricks_connect(conn_obj: Any) -> Any:
    creds = _decrypt(conn_obj.encrypted_credentials)
    return _databricks_connect_with_credentials(creds, conn_obj.config or {})


def _spark_sql_literal(value: Any, connector: str = "hadoop_spark") -> str:
    """Render one value as a Spark SQL literal for a VALUES list.

    Text goes through ``quote_literal``: Spark escapes a quote with a
    backslash and reads a doubled quote as two adjacent literals, dropping it.
    """
    from shared.connector_qualify import quote_literal

    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("A non-finite decimal cannot be loaded into Spark or Databricks.")
        return f"{value}BD"  # Spark/Hive exact-decimal literal, never Double.
    if isinstance(value, datetime):
        return f"TIMESTAMP {quote_literal(connector, value.isoformat(sep=' '))}"
    if isinstance(value, date):
        return f"DATE {quote_literal(connector, value.isoformat())}"
    return quote_literal(connector, value)


def _build_sqlserver_dsn(creds: dict, config: dict) -> str:
    """Build an ODBC connection string for SQL Server."""
    default_driver = _SQLSERVER_ODBC["driver_name"]
    driver = creds.get("driver") or config.get("driver") or default_driver
    if ";" in driver or "\x00" in driver:
        raise ValueError(f"Invalid ODBC driver name: {driver!r}")
    host, port, database = _sqlserver_location(creds, config)
    user = creds.get("username") or creds.get("user", "")
    password = creds.get("password", "")

    safe_driver = driver.replace("}", "}}")
    parts = [
        f"DRIVER={{{safe_driver}}}",
        f"SERVER={_escape_odbc_value(host)},{port}",
        f"DATABASE={_escape_odbc_value(database)}",
        f"UID={_escape_odbc_value(user)}",
        f"PWD={_escape_odbc_value(password)}",
    ]
    encrypt = config.get("encrypt")
    if encrypt is None and driver == default_driver:
        encrypt = _SQLSERVER_ODBC["encrypt"]
    if encrypt is not None:
        parts.append(f"Encrypt={'yes' if encrypt else 'no'}")
    trust_cert = config.get("trust_server_certificate")
    if trust_cert is not None:
        parts.append(f"TrustServerCertificate={'yes' if trust_cert else 'no'}")
    return ";".join(parts)


def _sqlserver_location(creds: dict, config: dict) -> tuple[str, int, str]:
    host = creds.get("host") or config.get("host")
    if not host:
        raise ValueError(
            "SQL Server connection is missing a host. Set the server address "
            "in the connection credentials."
        )
    return host, int(creds.get("port", 1433)), creds.get("database") or config.get("database", "")


# Token kinds that carry a value written into the statement. Every other token
# (keywords, identifiers, operators) describes the statement's shape.
_LITERAL_TOKEN_NAMES = frozenset({
    "STRING", "NUMBER", "BIT_STRING", "HEX_STRING", "BYTE_STRING",
    "NATIONAL_STRING", "RAW_STRING", "HEREDOC_STRING", "UNICODE_STRING",
})
_UNREADABLE_STATEMENT = "<statement withheld>"
# The audit line keeps a short prefix, so only the start of a long statement is
# tokenized. Tokens are read left to right: a cut inside a literal fails to
# tokenize (the whole statement is then read), and every token before the cut
# is the token the whole statement has.
_AUDIT_SQL_SCAN_CHARS = 2048


def _redact_sql_literals(sql: str, connector: str | None) -> str:
    """Return the start of *sql* with every literal value replaced by a placeholder.

    Bug-7174 / Bug-14248: the [SOURCE_AUDIT] log must never contain a customer
    value. The statement is read with the connector's own tokenizer, so quoting
    and escaping follow that source: a backslash ends a PostgreSQL string but
    escapes a quote on Snowflake and Redshift, and a double-quoted text is a
    value on BigQuery and Spark but a name on PostgreSQL. Comments are dropped.
    When the connector is unknown or the statement cannot be tokenized, nothing
    of it is logged.
    """
    if not sql:
        return sql
    dialect = CONNECTOR_TO_SQLGLOT_DIALECT.get(normalize_connection_type((connector or "").lower()))
    if dialect is None:
        return _UNREADABLE_STATEMENT
    from sqlglot import Dialect

    tokenizer = Dialect.get_or_raise(dialect)
    tokens = None
    if len(sql) > _AUDIT_SQL_SCAN_CHARS:
        try:
            tokens = tokenizer.tokenize(sql[:_AUDIT_SQL_SCAN_CHARS])
        except Exception:
            tokens = None
    if tokens is None:
        try:
            tokens = tokenizer.tokenize(sql)
        except Exception:
            return _UNREADABLE_STATEMENT
    parts, end = [], 0
    for token in tokens:
        # Between tokens there is only whitespace or a comment; a comment
        # becomes one space.
        gap = sql[end:token.start]
        parts.append(gap if not gap or gap.isspace() else " ")
        if token.token_type.name in _LITERAL_TOKEN_NAMES:
            parts.append("?" if token.token_type.name == "NUMBER" else "'?'")
        else:
            parts.append(sql[token.start:token.end + 1])
        end = token.end + 1
    return "".join(parts)


def _audit_context(
    conn_obj: Any,
    purpose: str,
    *,
    tenant_slug: str | None = None,
) -> dict[str, Any]:
    """Build the structured audit context for a source touch (F-014-04 / Bug-8038).

    Derives project, connection, and connector from *conn_obj*. ``purpose`` is
    the caller-declared reason (e.g. ``user_query``, ``aggregate_refresh``,
    ``introspect``, ``bulk_load``).

    **Tenant attribution** (Fable FINDING-1): ``ProjectConnection`` lives in a
    per-tenant schema and has no ``tenant_slug`` column, so ``conn_obj`` cannot
    supply it. Callers that know the tenant (the model-service request context,
    the query-router route handler) should pass it explicitly via *tenant_slug*.
    When omitted, the field degrades to ``None`` rather than failing.
    """
    project_id = getattr(conn_obj, "project_id", None)
    resolved_tenant = (
        tenant_slug
        or getattr(conn_obj, "tenant_slug", None)
        or getattr(conn_obj, "tenant_id", None)
        or None
    )
    return {
        "tenant": resolved_tenant,
        "project": str(project_id) if project_id is not None else None,
        "connection": (
            str(getattr(conn_obj, "id", None))
            if getattr(conn_obj, "id", None) is not None
            else None
        ),
        "connector": normalize_connection_type(
            (getattr(conn_obj, "connection_type", None) or "").lower()
        )
        or None,
        "purpose": purpose or None,
    }


def _format_context(context: dict[str, Any] | None) -> str:
    """Render a context dict into a stable ``key=value`` audit fragment."""
    if not context:
        return ""
    # Fixed key order so log parsers and grep patterns are stable.
    order = ("tenant", "project", "connection", "connector", "purpose", "outcome")
    parts = []
    for key in order:
        if key in context and context[key] is not None:
            parts.append(f"{key}={context[key]}")
    # Any extra keys (duration_ms, rows, bytes) appended after the fixed set.
    for key, val in context.items():
        if key not in order and val is not None:
            parts.append(f"{key}={val}")
    return " ".join(parts)


def _audit_log(
    operation: str,
    sql: str,
    *,
    context: dict[str, Any] | None = None,
    connector: str | None = None,
) -> None:
    """Emit a ``[SOURCE_AUDIT]`` record for a physical source touch.

    F-014-04 (Bug-8038): the record now carries a structured *context*
    (tenant, project, connection, connector, purpose, outcome) when the caller
    supplies one, so mixed-workload provenance can be reconstructed and a
    sanctioned background access can be distinguished from a user query. The
    positional ``(operation, sql)`` signature is preserved for the many
    existing call sites; those simply omit *context*.
    """
    if not _SOURCE_AUDIT:
        return
    caller = ""
    frame = inspect.currentframe()
    if frame and frame.f_back and frame.f_back.f_back:
        f = frame.f_back.f_back
        caller = f"{f.f_globals.get('__name__', '?')}:{f.f_lineno}"
    # Bug-7174: redact literals before logging to prevent customer data
    # (emails, account numbers, tokens, security predicates) from entering
    # application logs. Log the redacted fingerprint, not the raw SQL.
    redacted = _redact_sql_literals(sql, connector or (context or {}).get("connector"))
    sql_prefix = redacted[:120].replace("\n", " ")
    ctx = _format_context(context)
    if ctx:
        logger.info(
            "[SOURCE_AUDIT] %s %s caller=%s sql=%s",
            operation, ctx, caller, sql_prefix,
        )
    else:
        logger.info("[SOURCE_AUDIT] %s caller=%s sql=%s", operation, caller, sql_prefix)


_introspection_context: ContextVar[dict[str, Any] | None] = ContextVar(
    "source_introspection_context", default=None,
)


@contextmanager
def introspection_audit_context(context: dict[str, Any], *, inherit: bool = False):
    """Carry source attribution through native catalogue adapters and their workers."""
    token = _introspection_context.set((_introspection_context.get() if inherit else None) or context)
    try:
        yield
    finally:
        _introspection_context.reset(token)


@contextmanager
def _introspection_statement(connector: str, sql: str):
    context = _introspection_context.get() or {"connector": connector, "purpose": "introspect"}
    connector = context.get("connector") or connector
    _assert_dry_run_read_query(connector, sql)
    _audit_log("introspect.sql.start", sql, context=context, connector=connector)
    started = time.monotonic()
    try:
        yield
    except BaseException as exc:
        _audit_log(
            "introspect.sql.end", sql, connector=connector,
            context={**context, "outcome": "error", "error": type(exc).__name__,
                     "duration_ms": int((time.monotonic() - started) * 1000)},
        )
        raise
    else:
        _audit_log(
            "introspect.sql.end", sql, connector=connector,
            context={**context, "outcome": "ok", "duration_ms": int((time.monotonic() - started) * 1000)},
        )


async def fetch_introspection_pg(
    connection_args: tuple, sql: str, *parameters: Any, connector: str,
    search_path_schema: str | None = None, fresh: bool = False,
):
    """Read native catalogue SQL on one tenant-scoped PostgreSQL/Redshift checkout."""
    from shared.source_pool import acquire_source_connection

    with _introspection_statement(connector, sql):
        async with acquire_source_connection(
            *connection_args, expected_connector=connector, fresh=fresh,
        ) as connection:
            if search_path_schema:
                from shared.connector_qualify import quote_identifier as _qi
                quoted_schema = _qi("postgresql", search_path_schema)
                async with connection.transaction(readonly=True):
                    await connection.execute(f"SET LOCAL search_path TO {quoted_schema}, public")
                    return await connection.fetch(sql, *parameters)
            return await connection.fetch(sql, *parameters)


@asynccontextmanager
async def open_introspection_pg_snapshot(connection_args: tuple, *, connector: str):
    """Keep PostgreSQL recovery reads on one snapshot, with a savepoint per probe."""
    from shared.source_pool import acquire_source_connection

    async with acquire_source_connection(*connection_args, expected_connector=connector) as connection:
        async with connection.transaction(isolation="repeatable_read", readonly=True):
            async def fetch(sql: str):
                with _introspection_statement(connector, sql):
                    async with connection.transaction():
                        return await connection.fetch(sql)

            yield fetch


def execute_introspection_cursor(cursor: Any, connector: str, sql: str, *parameters: Any, **options: Any):
    """Execute native metadata SQL on an owned synchronous cursor."""
    with _introspection_statement(connector, sql):
        return cursor.execute(sql, *parameters, **options)


def describe_introspection_snowflake(cursor: Any, sql: str, *, timeout: float):
    """Compile a Snowflake metadata probe without running its SQL."""
    with _introspection_statement("snowflake", sql):
        return cursor.describe(sql, timeout=timeout)


async def execute_introspection_sqlserver(cursor: Any, run: Any, sql: str, *parameters: Any):
    """Execute native metadata SQL under the SQL Server cursor deadline."""
    with _introspection_statement("sqlserver", sql):
        return await run(cursor.execute(sql, *parameters))


@asynccontextmanager
async def open_introspection_sqlserver(dsn: str, timeout_s: float, label: str):
    """Own the SQL Server metadata cursor through any interrupted read."""
    conn = await _connect_sqlserver(dsn)
    cursor = None
    async with _source_cleanup_boundary(lambda: _close_sqlserver(conn, cursor), f"{label} close"):
        cursor = await _acquire_sqlserver_cursor(conn, timeout_s, f"{label} cursor")
        source = SourceConnection(cursor, "sqlserver")

        async def run(work):
            return await source._aioodbc_run(work, timeout_s, label)

        yield cursor, run


async def fetch_introspection_bigquery(client: Any, sql: str, *, job_config: Any = None):
    """Retain the BigQuery job until it completes or cancellation is handled."""
    label = "BigQuery introspection query"
    timeout_s = _get_source_timeout()
    with _introspection_statement("bigquery", sql):
        job = await _bq_submit_owned(
            lambda: client.query(sql, job_config=job_config, **_bq_call_limits(timeout_s)),
            label, timeout_s=timeout_s,
        )
        await _bq_wait_or_cancel(job, timeout_s, label=label)
        return await _run_ddl_bounded(
            lambda: list(job.result(**_bq_wait_limits(timeout_s))), label,
            cancel=lambda: _cancel_bq_job(job), timeout_s=timeout_s,
        )


def _bq_sa_info(creds: dict) -> dict:
    """Parse the uploaded key and enforce the canonical endpoint-safety rule."""
    from shared.security.service_account_key import (
        assert_service_account_endpoints_allowed, parse_service_account_info,
    )

    sa_info = parse_service_account_info(creds) or {}
    assert_service_account_endpoints_allowed(sa_info)
    return sa_info


def open_introspection_bigquery(creds: dict, config: dict, *, use_key_project: bool = False):
    """Open a native catalogue client. The caller owns its lifetime."""
    from google.cloud import bigquery
    from shared.config.bigquery import bigquery_location, bigquery_project

    sa_info = _bq_sa_info(creds)
    project = None if use_key_project else bigquery_project(creds, config, sa_info)
    options = {"location": bigquery_location(creds, config)}
    if not use_key_project:
        options["project"] = project
    client = bigquery.Client.from_service_account_info(sa_info, **options)
    return client, project


def _open_spark_with_credentials(creds: dict) -> Any:
    from shared.spark_session import StoppableSparkConnection

    return StoppableSparkConnection(**_spark_connect_kwargs(creds))


def _decrypt(encrypted: bytes) -> dict:
    from shared.security.credential_crypto import decrypt_json
    return decrypt_json(encrypted)


def _get_source_timeout() -> int:
    """Return the source statement timeout in seconds from config snapshot."""
    try:
        from shared.config.bootstrap import system_snapshot_get
        return int(system_snapshot_get("query.statement_timeout_seconds"))
    except Exception:
        return 120


# A large finite client-side timeout used to represent "no DDL bound" without
# falling back to the pool's short query ``command_timeout`` (Bug-8041). Kept
# under the Windows ``PY_TIMEOUT_MAX`` (~49.7 days) so ``asyncio.wait_for`` /
# ``Future.result`` never raise OverflowError; only reachable via the explicit
# non-production unbounded opt-in below.
_DDL_NO_TIMEOUT = 30 * 24 * 3600  # 30 days — effectively unbounded, platform-safe
# PostgreSQL ``statement_timeout`` is an int GUC in milliseconds; a value above
# this ceiling raises "invalid value for parameter". Clamp so an operator who
# sets a huge SOURCE_DDL_TIMEOUT_SECONDS never breaks every DDL.
_PG_MAX_STATEMENT_TIMEOUT_MS = 2147483647  # ~24.8 days

# ---------------------------------------------------------------------------
# Bug-8041 Finding 5: DDL timeout resolution is now in a NEUTRAL shared config
# module (``shared.config.ddl_timeout``) that both ``source_pool.py`` and
# ``source_executor.py`` import normally — no dynamic try/except import
# fallback, no divergent-fallback failure mode.
#
# Backward-compatible re-exports keep existing callers and monkeypatch-based
# tests working at the same attribute names.
# ---------------------------------------------------------------------------
from shared.config.ddl_timeout import (  # noqa: E402, F401 - compatibility exports
    DDL_TIMEOUT_DEFAULT_SECONDS as _DDL_TIMEOUT_DEFAULT_SECONDS,
    DDL_TIMEOUT_MAX_SECONDS as _DDL_TIMEOUT_MAX_SECONDS,
    get_ddl_timeout as _get_ddl_timeout,
    get_effective_ddl_timeout_seconds,
    reset_ddl_config_warning_state as _reset_ddl_config_warning_state,
)


def _ddl_pg_timeouts() -> tuple[int, float]:
    """Return ``(server_statement_timeout_ms, client_timeout_s)`` for a PostgreSQL
    DDL / materialisation statement (Bug-8041).

    Server ``statement_timeout`` is the authoritative, server-confirmed cancel
    (0 = unlimited), clamped to PG's int-ms ceiling; the client asyncpg timeout is
    a slightly-larger safety net so the pool's short query ``command_timeout`` can
    never fire first. When the DDL bound is disabled (<=0) both are unbounded."""
    t = _get_ddl_timeout()
    if t <= 0:
        return 0, _DDL_NO_TIMEOUT
    server_ms = min(int(t * 1000), _PG_MAX_STATEMENT_TIMEOUT_MS)
    return server_ms, float(t) + 5.0


def _ddl_client_timeout() -> float:
    """DDL/materialisation deadline as a positive float suitable for
    ``asyncio.wait_for`` / driver ``timeout=`` (disabled maps to ``_DDL_NO_TIMEOUT``)."""
    t = _get_ddl_timeout()
    return float(t) if t > 0 else _DDL_NO_TIMEOUT


_SOURCE_CANCEL_DRAIN_SECONDS = 10.0
_SQLSERVER_CONNECT_SECONDS = 30.0


def _sqlserver_datetimeoffset(value: bytes) -> datetime:
    """Decode the ODBC DATETIMEOFFSET structure without losing its UTC offset."""
    year, month, day, hour, minute, second, nanoseconds, offset_hour, offset_minute = struct.unpack(
        "<6hI2h", value,
    )
    return datetime(
        year, month, day, hour, minute, second, nanoseconds // 1000,
        timezone(timedelta(hours=offset_hour, minutes=offset_minute)),
    )


async def _finish_source_cleanup(
    work: Any, label: str, *, propagate_cancel: bool = False,
    operation_error: BaseException | None = None, wait_for_completion: bool = False,
) -> bool:
    """Own teardown despite repeated caller cancellation.

    Request-local only: no registry or independent job authority. A native API
    that cannot stop within the bound remains explicitly unconfirmed. Its tail
    retains ownership of late handles and consumes its eventual error.
    A scheduled commit must settle before its tenant admission can be released.
    """
    # Called from finally boundaries: their source failure/cancellation owns
    # the result even when closing also fails. A sole cleanup failure still
    # follows the caller's explicit propagation contract.
    task = asyncio.ensure_future(work)
    deadline = None if wait_for_completion else time.monotonic() + _SOURCE_CANCEL_DRAIN_SECONDS
    cancelled = False
    error = None
    while True:
        try:
            remaining = None if deadline is None else max(0, deadline - time.monotonic())
            await asyncio.wait_for(asyncio.shield(task), remaining)
            complete = True
            break
        except asyncio.CancelledError:
            cancelled = True
            if task.cancelled():
                complete = False
                break
        except Exception as exc:
            error = exc
            complete = False
            if not task.done():
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            break
    if not complete:
        logger.warning("[SOURCE_CANCEL] %s cleanup/worker_stop=unconfirmed", label)
    if cancelled and propagate_cancel and operation_error is None:
        raise asyncio.CancelledError
    if error is not None and propagate_cancel and operation_error is None:
        raise error
    return complete


@asynccontextmanager
async def _source_cleanup_boundary(work: Any, label: str, *, success_is_final: bool = False):
    """Preserve this operation's error, without inheriting an outer except."""
    operation_error = None
    try:
        yield
    except BaseException as exc:
        operation_error = exc
        raise
    finally:
        await _finish_source_cleanup(
            work(), label, propagate_cancel=not success_is_final, operation_error=operation_error,
        )


async def _commit_sqlserver(conn: Any) -> None:
    """Own connection-level commit without pretending cursor cancel rolls it back."""
    async with _admit_source_statement(publication=True):
        worker = asyncio.ensure_future(conn.commit())
        try:
            await asyncio.wait_for(asyncio.shield(worker), timeout=_ddl_client_timeout())
        except (Exception, asyncio.CancelledError) as exc:
            # A lost acknowledgement, timeout or caller interruption cannot prove
            # rollback, even if the worker finishes during the bounded drain.
            await _finish_source_cleanup(
                worker, "SQL Server commit",
                wait_for_completion=_source_statement_tenant.get() is not None
                or current_scheduled_tenant_work() is not None,
            )
            raise WriteOutcomeUnknownError(
                "SQL Server commit outcome is unknown. "
                "Reconcile the destination state before retrying the write."
            ) from exc


_source_statement_tenant: ContextVar[str | None] = ContextVar("source_statement_tenant", default=None)


@asynccontextmanager
async def _admit_source_statement(tenant_id: str | None = None, *, publication: bool = False):
    tenant_id = tenant_id or _source_statement_tenant.get()
    work = current_scheduled_tenant_work()
    if work is not None and (tenant_id is None or work.tenant_id == tenant_id):
        async with admit_scheduled_tenant_work():
            yield
        return
    if tenant_id is not None:
        # The live decision admits one statement. Release after admission so
        # suspension can proceed while the driver runs. Explicit publication
        # keeps the lock until the commit settles.
        async with admit_tenant_statement(tenant_id):
            if publication:
                yield
                return
    yield


def _worker_statement_admission(tenant_id: str | None = None):
    """Let a blocking driver take the same statement guard on its event loop."""
    if tenant_id is None and current_scheduled_tenant_work() is None and _source_statement_tenant.get() is None:
        return nullcontext
    loop = asyncio.get_running_loop()

    @contextmanager
    def admit():
        ready = threading.Event()
        statement_done = Future[None]()

        async def hold_admission() -> None:
            # The guard's context and authority lock belong to this task.
            # The native call stays on the driver thread that owns the handle.
            async with _admit_source_statement(tenant_id):
                ready.set()
                await asyncio.shield(asyncio.wrap_future(statement_done))

        owner = asyncio.run_coroutine_threadsafe(hold_admission(), loop)
        # Refusal must also wake the worker so it can propagate the error.
        owner.add_done_callback(lambda _: ready.set())
        ready.wait()
        if owner.done():
            owner.result()
        try:
            yield
        finally:
            statement_done.set_result(None)
            owner.result()

    return admit


async def _run_ddl_bounded(
    fn: Any, label: str, *, stop: threading.Event | None = None,
    cancel: Any = None, timeout_s: float | None = None,
) -> Any:
    """Bound a blocking materialisation, then stop and drain its native worker.

    Shielding retains the thread future; it never extends the operation's
    deadline. Only teardown is drained after interruption (Bug-11192).
    """
    ddl = _get_ddl_timeout()
    explicit_deadline = timeout_s is not None
    timeout_s = timeout_s if explicit_deadline else (ddl + 10 if ddl > 0 else None)
    worker = asyncio.create_task(asyncio.to_thread(fn))
    try:
        if timeout_s is None:
            return await asyncio.shield(worker)
        return await asyncio.wait_for(asyncio.shield(worker), timeout=timeout_s)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if stop is not None:
            stop.set()  # synchronous: no later statement/batch may start

        async def teardown() -> None:
            try:
                if cancel is not None:
                    await asyncio.to_thread(cancel)
            finally:
                # A close commonly causes the worker's native call to raise.
                # Retrieve it only after the worker's own finally has run.
                try:
                    await asyncio.shield(worker)
                except Exception:
                    pass

        stopped = await _finish_source_cleanup(teardown(), label)
        outcome = (
            f"remote_cancellation={'requested' if cancel is not None else 'unavailable'}; "
            f"remote_confirmation=unconfirmed; local_worker={'stopped' if stopped else 'unconfirmed'}"
        )
        logger.warning("[SOURCE_CANCEL] %s %s", label, outcome)
        if isinstance(exc, asyncio.CancelledError):
            exc.add_note(f"{label}: {outcome}")
            raise
        raise QueryTimeoutError(
            f"{label} exceeded {timeout_s:g}s client deadline"
            f"{'' if explicit_deadline else ' (SOURCE_DDL_TIMEOUT_SECONDS plus cancellation headroom)'}; "
            f"{outcome}."
        ) from exc


async def _connect_sqlserver(dsn: str) -> Any:
    """Bound acquisition without abandoning a handle published after timeout."""
    import aioodbc

    connecting = asyncio.ensure_future(aioodbc.connect(
        dsn=dsn, timeout=int(_SQLSERVER_CONNECT_SECONDS),
    ))
    try:
        conn = await asyncio.wait_for(
            asyncio.shield(connecting), timeout=_SQLSERVER_CONNECT_SECONDS,
        )
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        async def close_late_handle() -> None:
            conn = await asyncio.shield(connecting)
            await conn.close()

        closed = await _finish_source_cleanup(close_late_handle(), "SQL Server connect")
        outcome = f"late_handle_close={'complete' if closed else 'unconfirmed'}"
        if isinstance(exc, asyncio.CancelledError):
            exc.add_note(outcome)
            raise
        raise QueryTimeoutError(
            f"SQL Server connection timed out after {_SQLSERVER_CONNECT_SECONDS:g}s; {outcome}."
        ) from exc
    try:
        # ODBC reports DATETIMEOFFSET as SQL type -155, which pyodbc cannot
        # decode without an output converter. All SQL Server read paths use
        # this connection opener.
        await conn.add_output_converter(-155, _sqlserver_datetimeoffset)
    except BaseException:
        await _finish_source_cleanup(conn.close(), "SQL Server converter setup")
        raise
    return conn


async def _acquire_sqlserver_cursor(
    conn: Any, timeout_s: float = _SQLSERVER_CONNECT_SECONDS,
    label: str = "SQL Server cursor",
) -> Any:
    """Bound cursor acquisition without abandoning a cursor published after timeout."""
    acquiring = asyncio.ensure_future(conn.cursor())
    try:
        return await asyncio.wait_for(
            asyncio.shield(acquiring), timeout=max(timeout_s, 0),
        )
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        async def close_late_cursor() -> None:
            late_cursor = await asyncio.shield(acquiring)
            if late_cursor is not None:
                await late_cursor.close()

        closed = await _finish_source_cleanup(close_late_cursor(), label)
        outcome = f"late_cursor_close={'complete' if closed else 'unconfirmed'}"
        if isinstance(exc, asyncio.CancelledError):
            exc.add_note(outcome)
            raise
        raise QueryTimeoutError(
            f"{label} timed out after {timeout_s:g}s; {outcome}."
        ) from exc


async def _acquire_blocking_source_cursor(
    open_native: Any, label: str, *, closed_cursor_error: Any = None,
) -> tuple[Any, Any, Any]:
    """Bound sync connector setup while retaining late connection/cursor handles."""
    stop = threading.Event()
    lock = threading.Lock()
    holder: dict[str, Any] = {}
    connection_registered = threading.Event()

    def register_connection(connection: Any) -> None:
        with lock:
            if connection_registered.is_set():
                current = holder.get("connection")
                if current is not None and current is not connection:
                    raise RuntimeError(f"{label} published more than one native connection")
                return
            holder["connection"] = connection
            connection_registered.set()

    def close_handles() -> None:
        with lock:
            cursor = holder.pop("cursor", None)
            connection = holder.pop("connection", None)
        first_error = None
        for handle in (cursor, connection):
            if handle is None:
                continue
            try:
                handle.close()
            except Exception as exc:  # noqa: BLE001 — attempt both owned closes
                if handle is cursor and closed_cursor_error is not None and closed_cursor_error(exc):
                    continue
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    def establish() -> tuple[Any, Any]:
        try:
            connection = open_native(register_connection, stop)
            if connection is None:
                raise RuntimeError(f"{label} returned no native connection")
            register_connection(connection)
            if stop.is_set():
                raise QueryTimeoutError(f"{label} interrupted during connect.")

            cursor = connection.cursor()
            with lock:
                holder["cursor"] = cursor
            if stop.is_set():
                raise QueryTimeoutError(f"{label} interrupted during cursor setup.")
            return connection, cursor
        except BaseException:
            try:
                close_handles()
            except Exception as close_exc:  # noqa: BLE001 — preserve setup failure
                logger.warning(
                    "[SOURCE_CANCEL] %s acquisition handle close failed (%s)",
                    label, type(close_exc).__name__,
                )
            raise

    connection, cursor = await _run_ddl_bounded(
        establish,
        label,
        stop=stop,
        cancel=close_handles,
        timeout_s=_ddl_client_timeout(),
    )
    return connection, cursor, close_handles


def _spark_operation_already_closed(exc: Exception) -> bool:
    """PyHive close can find that Spark already retired the operation handle."""
    from pyhive.exc import OperationalError
    from TCLIService.ttypes import TCloseOperationResp, TStatusCode

    if not isinstance(exc, OperationalError) or len(exc.args) != 1:
        return False
    response = exc.args[0]
    return (
        isinstance(response, TCloseOperationResp)
        and response.status is not None
        and response.status.statusCode == TStatusCode.ERROR_STATUS
        and any("Invalid OperationHandle" in message for message in (response.status.infoMessages or ()))
    )


async def _close_sqlserver(conn: Any, cursor: Any = None) -> None:
    try:
        if cursor is not None:
            await cursor.close()
    finally:
        await conn.close()


def _effective_tenant_slug(tenant_slug: str | None, tenant_session: Any) -> str | None:
    """Resolve the canonical tenant slug for audit + pool scope (Bug-8039/8041).

    Prefers an explicit ``tenant_slug`` and otherwise reads it from the
    tenant-bound session (``session.info['tenant_id']``). Threaded from the public
    entrypoints so the ``[SOURCE_AUDIT]`` record can attribute a touch to a tenant
    even when the caller (e.g. the query-router dispatcher) passes only a session,
    since ``ProjectConnection`` has no tenant column of its own."""
    if tenant_slug:
        return tenant_slug
    from shared.source_pool import session_tenant_id
    return session_tenant_id(tenant_session)


def _source_write_tenant(tenant_slug: str | None, tenant_session: Any) -> str | None:
    bound_tenant = _effective_tenant_slug(None, tenant_session)
    if bound_tenant and tenant_slug and bound_tenant != tenant_slug:
        raise ValueError("Source tenant does not match the tenant session")
    tenant_id = bound_tenant or tenant_slug
    if work := current_scheduled_tenant_work():
        if tenant_id and tenant_id != work.tenant_id:
            raise ValueError("Source tenant does not match the scheduled tenant")
        return work.tenant_id
    return tenant_id


def _pool_scope(
    conn_obj: Any, *, tenant_slug: str | None = None, tenant_session: Any = None,
) -> str:
    """Fail-closed tenant/connection identity for the source pool key (Bug-8039).

    The pool must NEVER hand a physical connection across tenants. The canonical
    tenant boundary is the tenant slug — supplied explicitly (``tenant_slug``) or
    read from a tenant-bound session (``session.info['tenant_id']``). It is NOT
    the ``project_id``/connection ``id``: those are UUIDs in a per-tenant
    ``{slug}_meta`` schema and can legitimately collide across tenants (an
    imported/seeded project bundle preserves them). When no canonical tenant can
    be resolved, :func:`build_pool_scope` raises rather than sharing a pool.
    """
    from shared.source_pool import build_pool_scope, session_tenant_id
    tenant = tenant_slug or session_tenant_id(tenant_session)
    return build_pool_scope(
        tenant,
        project_id=getattr(conn_obj, "project_id", None),
        conn_id=getattr(conn_obj, "id", None),
    )


async def _resolve_source_db_endpoint_scoped(
    creds: dict[str, Any],
    config: dict[str, Any],
    *,
    tenant_session: Any = None,
    project_id: Any = None,
    connection: Any = None,
) -> tuple[str, int | str, str]:
    """Only the existing frozen internal target may use storage defaults."""
    from shared.artifact_target_binding import ArtifactTargetExecutionConnection

    if isinstance(connection, ArtifactTargetExecutionConnection):
        from shared.config.source_db import resolve_internal_storage_db_endpoint
        from shared.db.session import SystemSessionLocal

        async with SystemSessionLocal() as sys_db:
            endpoint = await resolve_internal_storage_db_endpoint(
                creds, config, tenant_session=tenant_session,
                system_session=sys_db, project_id=project_id,
            )
        # Bug-13236: the fallback settings read may have begun a transaction.
        await release_read_only_transaction(tenant_session)
        return endpoint
    return await resolve_source_db_endpoint(
        creds, config, tenant_session=tenant_session, project_id=project_id,
    )


async def apply_governed_search_path(conn: Any, conn_obj: Any) -> None:
    """Resolve unqualified table names as governed source queries resolve them.

    A PostgreSQL-family session looks in the connection's configured schema
    (e.g. "demo_data"), then in ``public``. Bug-5663: search_path takes schema
    identifiers, not string literals, so the schema is quoted through
    connector_qualify.
    """
    config = conn_obj.config or {}
    schema = config.get("schema") or config.get("dataset")
    if schema:
        from shared.connector_qualify import quote_identifier as _qi
        await conn.execute(f"SET search_path TO {_qi('postgresql', schema)}, public")


async def _execute_pg(
    conn_obj: Any,
    sql: str,
    *,
    tenant_session: Any = None,
    tenant_slug: str | None = None,
    column_types: dict[str, str] | None = None,
    budget: _ResultBudget | None = None,
    read_only: bool = False,
) -> tuple[list[dict], list[str]]:
    from shared.source_pool import SourceTLS, acquire_source_connection
    creds = _decrypt(conn_obj.encrypted_credentials)
    config = conn_obj.config or {}
    host, port, database = await _resolve_source_db_endpoint_scoped(
        creds, config,
        tenant_session=tenant_session,
        project_id=getattr(conn_obj, "project_id", None),
        connection=conn_obj,
    )
    user = creds.get("user") or creds.get("username", "")
    password = creds.get("password", "")
    timeout_s = _get_source_timeout()
    scope = _pool_scope(conn_obj, tenant_slug=tenant_slug, tenant_session=tenant_session)
    async with acquire_source_connection(
        scope, host, port, database, user, password,
        SourceTLS.from_connection(config, creds),
        expected_connector=await resolve_connector_type(conn_obj),
    ) as conn:
        await conn.execute(f"SET statement_timeout = {timeout_s * 1000}")
        await _apply_session_time_zone(conn, conn_obj)
        await apply_governed_search_path(conn, conn_obj)
        try:
            async with _admit_source_statement():
                records, columns = await _fetch_pg_records_with_columns(
                    conn, sql, read_only=read_only,
                    **({"max_rows": budget.max_rows, "max_bytes": budget.max_bytes} if budget else {}),
                    **({"column_types": column_types} if column_types is not None else {}),
                )
        except SourceResultTooLargeError:
            raise
        except Exception as exc:
            # Bug-11049: asyncpg's client deadline can have an empty message.
            # Normalize only query execution, not checkout or session setup.
            if isinstance(exc, asyncio.TimeoutError) or (
                "canceling statement due to statement timeout" in str(exc)
            ):
                raise QueryTimeoutError(
                    f"Source query exceeded {timeout_s}s statement timeout."
                ) from exc
            raise
        rows = [dict(r) for r in records]
        return rows, columns


# ---------------------------------------------------------------------------
# BigQuery remote-cancellation (F-014-07 / Bug-8041)
# ---------------------------------------------------------------------------

_BQ_POLL_INTERVAL_SECONDS = 0.5
# Cap for the exponential poll backoff so a long DDL deadline does not spam
# jobs.get calls (Bug-8041).
_BQ_POLL_MAX_INTERVAL_SECONDS = 10.0


def _bq_cancel_confirm_seconds() -> float:
    """Bounded wait to confirm a BigQuery job actually stopped after cancel."""
    try:
        return float(os.getenv("SOURCE_BQ_CANCEL_CONFIRM_SECONDS", "10"))
    except (TypeError, ValueError):
        return 10.0


def _bq_request_seconds() -> float:
    """Transport timeout of one BigQuery HTTP request (Bug-13236)."""
    try:
        return float(os.getenv("SOURCE_BQ_REQUEST_TIMEOUT_SECONDS", "60"))
    except (TypeError, ValueError):
        return 60.0


def _bq_call_limits(seconds: float) -> dict[str, Any]:
    """Keyword bounds for one BigQuery SDK call that may wait on the network.

    Bug-13236: the SDK defaults several calls (query submission, result and row
    reads, cancel, list and get) to no transport timeout, so a dead connection
    blocked the worker forever. Each request now times out, and the SDK's own
    retry of that timeout stops when ``seconds`` have passed.
    """
    from google.cloud.bigquery.retry import DEFAULT_RETRY

    bound = max(1.0, float(seconds))
    return {
        "timeout": min(bound, _bq_request_seconds()),
        "retry": DEFAULT_RETRY.with_timeout(bound),
    }


def _bq_wait_limits(seconds: float) -> dict[str, Any]:
    """Bounds for a ``job.result()`` that also waits for the job to finish.

    Its ``timeout`` is the whole wait, so it gets the full allowance rather
    than the per-request cap of ``_bq_call_limits`` (Bug-13236).
    """
    limits = _bq_call_limits(seconds)
    limits["timeout"] = max(1.0, float(seconds))
    return limits


def _consume_late_outcome(task: "asyncio.Future[Any]") -> None:
    task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)


async def _bq_bounded(worker: "asyncio.Future[Any]", seconds: float, label: str) -> Any:
    """Wait for a BigQuery worker thread; give control back at the deadline.

    Bug-13236: the bounded SDK calls end the worker themselves; this outer
    bound releases the caller (and its database session) even if a native
    call still does not return. A late outcome is consumed, never raised.
    """
    try:
        return await asyncio.wait_for(
            asyncio.shield(worker), max(0.0, seconds) + _SOURCE_CANCEL_DRAIN_SECONDS,
        )
    except asyncio.TimeoutError as exc:
        _consume_late_outcome(worker)
        raise QueryTimeoutError(
            f"{label} did not answer within {seconds:g}s; worker_stop=unconfirmed."
        ) from exc


def _cancel_bq_job(job: Any) -> bool:
    """Issue AND confirm remote cancellation of a BigQuery job (Bug-8041).

    ``job.cancel()`` only *requests* cancellation; the previous code ignored its
    outcome, so a timed-out query could keep running (and billing) remotely. This
    reloads the job until it reaches a terminal ``DONE`` state within a bounded
    window and returns whether cancellation was CONFIRMED. The outcome is logged
    so an unconfirmed cancel (a possible runaway remote statement) is visible.
    Runs synchronously — call it via ``asyncio.to_thread``.
    """
    job_id = getattr(job, "job_id", None)
    deadline = time.monotonic() + _bq_cancel_confirm_seconds()
    try:
        job.cancel(**_bq_call_limits(_bq_cancel_confirm_seconds()))
    except Exception:
        logger.warning(
            "[SOURCE_CANCEL] bigquery job=%s cancel request failed", job_id,
            exc_info=True,
        )
        return False
    while time.monotonic() < deadline:
        try:
            job.reload(**_bq_call_limits(deadline - time.monotonic()))
        except Exception:
            logger.warning(
                "[SOURCE_CANCEL] bigquery job=%s reload failed; cancellation_unconfirmed",
                job_id, exc_info=True,
            )
            return False
        if getattr(job, "state", None) == "DONE":
            logger.info(
                "[SOURCE_CANCEL] bigquery job=%s cancellation confirmed", job_id,
            )
            return True
        time.sleep(0.25)
    logger.warning(
        "[SOURCE_CANCEL] bigquery job=%s cancellation_unconfirmed "
        "(job may still be running remotely)", job_id,
    )
    return False


def _build_bq_client(conn_obj: Any, *, target_project: str | None = None) -> Any:
    """Construct a runtime client, optionally using captured target-project authority."""
    from google.cloud import bigquery
    from shared.config.bigquery import bigquery_location, bigquery_project
    from shared.security.service_account_key import parse_service_account_info

    creds = _decrypt(conn_obj.encrypted_credentials)
    sa_info = parse_service_account_info(creds)
    gc = _bq_service_account_credentials(sa_info)
    config = conn_obj.config or {}
    return bigquery.Client(
        credentials=gc,
        project=target_project or bigquery_project(creds, config, sa_info),
        location=bigquery_location(creds, config),
    )


def _bq_job_config(config: dict, *, purpose: str = "user_query") -> Any:
    """Only user work carries the connection's cap, regardless of SQL text."""
    if purpose != "user_query":
        return None
    max_bytes = _resolve_bq_max_bytes(config)
    if max_bytes is None:
        return None
    from google.cloud import bigquery
    return bigquery.QueryJobConfig(maximum_bytes_billed=max_bytes)


def _build_bq_client_and_job(
    conn_obj: Any, sql: str, *, timeout_s: float, purpose: str = "user_query",
    string_arrays: dict[str, list[str | None]] | None = None,
) -> tuple[Any, Any]:
    """Construct a BigQuery client and START the query job (non-blocking submit).

    ``client.query()`` submits the job and returns a handle immediately; the job
    then runs remotely. Keeping submission separate from result-waiting lets the
    async caller poll for completion and cancel + confirm on timeout instead of
    abandoning a worker thread while the remote job keeps running (Bug-8041).
    """
    config = conn_obj.config or {}
    # Bug-6528: resolve the maximum_bytes_billed cap BEFORE building the client
    # so an invalid connection cap never constructs (or leaks) a client.
    job_config = _bq_job_config(config, purpose=purpose)
    if string_arrays:
        from google.cloud import bigquery

        parameters = [
            bigquery.ArrayQueryParameter(name, "STRING", values)
            for name, values in string_arrays.items()
        ]
        if job_config is None:
            job_config = bigquery.QueryJobConfig()
        job_config.query_parameters = parameters
    client = _build_bq_client(conn_obj)
    try:
        if string_arrays:
            # Client.query uses jobs.insert with a UUID job ID. Build the same
            # resource with the SDK, including project, location and job config.
            sizing_job = bigquery.QueryJob(
                "0" * 36, sql, client,
                job_config=bigquery.QueryJobConfig.from_api_repr(job_config.to_api_repr()),
            )
            request = sizing_job.to_api_repr()
            if client.location:
                request["jobReference"]["location"] = client.location
            # The SDK uses the default, ASCII-escaped JSON encoding.
            size = sum(map(len, json.JSONEncoder().iterencode(request)))
            if size > BIGQUERY_REQUEST_MAX_BYTES:
                raise BigQueryComparisonRequestTooLarge(size - BIGQUERY_REQUEST_MAX_BYTES)
        # If job submission itself fails (bad SQL, auth, immediate API error) the
        # caller never receives the client and so cannot close it — close it here
        # so a submit-time failure does not leak the HTTP session.
        job = client.query(sql, job_config=job_config, **_bq_call_limits(timeout_s))
    except BaseException:
        client.close()
        raise
    return client, job


async def _bq_submit_owned(
    submit: Any, label: str, *, timeout_s: float, owns_client: bool = False,
    tenant_id: str | None = None,
) -> Any:
    """Retain a late job handle when the caller cancels during submission.

    Bug-13236: the wait is bounded by ``timeout_s``; a submission that has not
    returned by then is abandoned like a cancelled one (its late job is
    cancelled when it arrives) and the caller gets ``QueryTimeoutError``.
    """
    stop = threading.Event()
    handled = False
    admit = _worker_statement_admission(tenant_id)

    def cancel_result(result: Any) -> None:
        job = result[1] if owns_client else result
        try:
            _cancel_bq_job(job)
        finally:
            if owns_client:
                result[0].close()

    def run() -> Any:
        nonlocal handled
        with admit():
            if stop.is_set():
                raise QueryTimeoutError(f"{label} was interrupted before submission.")
            result = submit()
        if stop.is_set():
            handled = True
            cancel_result(result)  # pending submission owns its eventual handle
        return result

    worker = asyncio.create_task(asyncio.to_thread(run))
    try:
        return await _bq_bounded(worker, timeout_s, label)
    except QueryTimeoutError:
        stop.set()

        def cancel_late(task: "asyncio.Future[Any]") -> None:
            # A submission that returned just before ``stop`` was set is not
            # cancelled by ``run``; cancel its job off the event loop.
            if task.cancelled() or task.exception() is not None or handled:
                return
            threading.Thread(target=cancel_result, args=(task.result(),), daemon=True).start()

        worker.add_done_callback(cancel_late)
        raise
    except asyncio.CancelledError as exc:
        stop.set()

        async def cleanup() -> None:
            result = await asyncio.shield(worker)
            if not handled:
                await asyncio.to_thread(cancel_result, result)

        stopped = await _finish_source_cleanup(cleanup(), label)
        exc.add_note(f"{label}: local_submission={'stopped' if stopped else 'unconfirmed'}; see SOURCE_CANCEL remote confirmation")
        raise


async def _bq_wait_or_cancel(job: Any, timeout_s: float, *, label: str) -> None:
    """Poll a started BigQuery job until DONE; on timeout, cancel AND confirm.

    Bug-8041: replaces the previous ``job.result(timeout)`` inside a worker
    thread wrapped by an outer ``asyncio.wait_for`` — which abandoned the thread
    and left the remote job running. Here the deadline is enforced in async code
    that owns the job handle. Interruption requests cancellation and reports
    whether the provider's terminal state could be confirmed.
    """
    from google.api_core.exceptions import NotFound

    deadline = time.monotonic() + timeout_s
    # Bug-8041: exponentially back the poll interval off so a long DDL /
    # materialisation deadline does not issue thousands of jobs.get calls. Scale
    # the cap to the deadline so an INTERACTIVE query (120s) stays responsive
    # (~1s cap) while a long DDL (3600s) backs off to the 10s ceiling.
    max_interval = min(
        _BQ_POLL_MAX_INTERVAL_SECONDS,
        max(_BQ_POLL_INTERVAL_SECONDS, timeout_s / 120.0),
    )
    interval = _BQ_POLL_INTERVAL_SECONDS
    poll = None
    cancel_task = None

    async def poll_done() -> bool:
        # Bug-13236: each status request and its wait are bounded; a request
        # that does not answer counts as "not done", so the deadline still runs.
        nonlocal poll
        bound = max(deadline - time.monotonic(), _BQ_POLL_INTERVAL_SECONDS)
        poll = asyncio.create_task(
            asyncio.to_thread(lambda: job.done(**_bq_call_limits(bound)))
        )
        try:
            return bool(await _bq_bounded(poll, bound, f"{label} status"))
        except QueryTimeoutError:
            return False
        except NotFound as exc:
            raise BigQueryJobReadError(f"{label} status: {exc}") from exc

    try:
        while True:
            if await poll_done():
                return
            if time.monotonic() >= deadline:
                # Bug-8041 race fix: the job may have completed between the last
                # done()-check and crossing the deadline. Re-check the terminal state
                # BEFORE cancelling so a query that finished on time returns its
                # result (via job.result() in the caller) instead of being discarded
                # as a timeout. Only a job that is still running is cancelled.
                if await poll_done():
                    return
                cancel_task = asyncio.create_task(asyncio.to_thread(_cancel_bq_job, job))
                try:
                    confirmed = await _bq_bounded(
                        cancel_task, _bq_cancel_confirm_seconds(), f"{label} cancel",
                    )
                except QueryTimeoutError:
                    confirmed = False
                raise QueryTimeoutError(
                    f"{label} exceeded {timeout_s}s timeout; remote_cancellation="
                    f"{'confirmed' if confirmed else 'unconfirmed'}."
                )
            # Do not overshoot the deadline while backing off.
            remaining = deadline - time.monotonic()
            await asyncio.sleep(max(0.0, min(interval, remaining)))
            interval = min(interval * 2 if interval > 0 else 0, max_interval)
    except asyncio.CancelledError as exc:
        async def cleanup() -> None:
            if poll is not None:
                try:
                    await asyncio.shield(poll)
                except Exception:
                    pass
            if cancel_task is not None:
                await asyncio.shield(cancel_task)
            else:
                await asyncio.to_thread(_cancel_bq_job, job)

        stopped = await _finish_source_cleanup(cleanup(), label)
        exc.add_note(f"{label}: local_poll={'stopped' if stopped else 'unconfirmed'}; see SOURCE_CANCEL remote confirmation")
        raise


async def _bq_read(read: Any, timeout_s: float, label: str) -> Any:
    """Read a finished job's result with every SDK call and the wait bounded.

    Bug-13236: ``read`` receives the keyword bounds for its ``job.result()``
    call; the row pages it fetches inherit them. The read has its own
    ``timeout_s`` allowance, apart from the time the job took to finish.
    """
    worker = asyncio.ensure_future(asyncio.to_thread(read, _bq_call_limits(timeout_s)))
    return await _bq_bounded(worker, timeout_s, label)


async def _bq_settle_not_found(client: Any, exc: BaseException, timeout_s: float) -> None:
    """Raise what BigQuery's catalogue establishes about a relation a job did not find.

    A job reports "Not found: Table ... was not found in location ..." both for
    an absent relation and for one stored in another location. One metadata
    read of the named table or dataset, through the same client, decides:
    absent raises ``BigQueryRelationMissingError``; present in another location
    raises ``BigQueryLocationMismatchError``. Any other outcome (a permission or
    transport failure, the same location) returns, leaving the job error
    unconfirmed.
    """
    from google.api_core.exceptions import NotFound
    from google.cloud import bigquery

    resource = bigquery_not_found_resource(exc)
    if resource is None:
        return
    ref = bigquery.DatasetReference(resource.project, resource.dataset)
    lookup = client.get_dataset
    if resource.table is not None:
        ref, lookup = ref.table(resource.table), client.get_table
    try:
        found = await _bq_read(lambda limits: lookup(ref, **limits), timeout_s, "BigQuery relation lookup")
    except NotFound as absent:
        raise BigQueryRelationMissingError(f"{exc}; catalogue lookup: {absent}") from exc
    except Exception as unresolved:
        logger.info("BigQuery relation lookup did not settle a not-found job error: %s", unresolved)
        return
    found_location = getattr(found, "location", None)
    query_location = resource.location or client.location
    if (
        isinstance(found_location, str) and isinstance(query_location, str)
        and found_location.casefold() != query_location.casefold()
    ):
        raise BigQueryLocationMismatchError(
            f"{exc}; the relation is stored in location {found_location}"
        ) from exc


async def _bq_read_query_result(client: Any, job: Any, read: Any, timeout_s: float) -> Any:
    """Keep a final SQL job error distinct from a failed result or page read."""
    from google.api_core.exceptions import NotFound

    label = "BigQuery source result"
    try:
        return await _bq_read(read, timeout_s, label)
    except NotFound as exc:
        # QueryJob.result() can raise the SDK's translation of the job's final
        # errorResult or a 404 from fetching results. The SDK includes the
        # final ErrorProto as the primary error on the former.
        if exc.errors and exc.errors[0] == getattr(job, "error_result", None):
            await _bq_settle_not_found(client, exc, timeout_s)
            raise
        raise BigQueryJobReadError(f"{label}: {exc}") from exc


async def _execute_bq(
    conn_obj: Any, sql: str, *, purpose: str = "background_read",
    max_rows: int | None = None, max_bytes: int | None = None,
    column_types: dict[str, str] | None = None,
) -> tuple[list[dict], list[str]]:
    timeout_s = _get_source_timeout()
    client, job = await _bq_submit_owned(
        lambda: _build_bq_client_and_job(conn_obj, sql, purpose=purpose, timeout_s=timeout_s),
        "BigQuery source submission", owns_client=True, timeout_s=timeout_s,
    )

    def _materialize(limits: dict[str, Any]) -> tuple[list[dict], list[str]]:
        result = job.result(**limits)
        columns = [f.name for f in result.schema]
        if column_types is not None:
            column_types.update({
                field.name: _result_type_with_decimal_shape(field.field_type, field.precision, field.scale)
                for field in result.schema if field.mode != "REPEATED"
            })
        rows: list[dict] = []
        budget = _ResultBudget(max_rows, max_bytes)
        for row in result:
            budget.add(row.values())
            rows.append(dict(row))
        return rows, columns

    async with _source_cleanup_boundary(lambda: asyncio.to_thread(client.close), "BigQuery client close"):
        await _bq_wait_or_cancel(job, timeout_s, label="BigQuery source query")
        return await _bq_read_query_result(client, job, _materialize, timeout_s)


def _spark_connect(
    conn_obj: Any, *, on_connect: Any = None,
    stop: threading.Event | None = None,
) -> Any:
    """Open a PyHive Thrift connection. Separated so the timeout path can hold a
    reference to the live connection (and the tests can inject a fake)."""
    creds = _decrypt(conn_obj.encrypted_credentials)
    # Bug-6216 R4: this defaulted to "localhost" exactly as the SQL Server DSN
    # builder did, so a Spark connection with no host dialled the service's own
    # container on a tenant-chosen port.
    conn = _open_spark_with_credentials(creds)
    try:
        if on_connect is not None:
            on_connect(conn)
        from shared.connection_time_zone import session_statement

        if stop is not None and stop.is_set():
            raise QueryTimeoutError("Spark/Hive connection was interrupted during setup.")
        statement = session_statement("hadoop_spark", getattr(conn_obj, "config", None))
        if statement:  # constitution 4.18
            cursor = conn.cursor()
            try:
                if stop is not None and stop.is_set():
                    raise QueryTimeoutError("Spark/Hive connection was interrupted during setup.")
                cursor.execute(statement)
                if stop is not None and stop.is_set():
                    raise QueryTimeoutError("Spark/Hive connection was interrupted during setup.")
            finally:
                cursor.close()
    except BaseException:
        # Bug-12440: ownership reaches the caller only after setup succeeds.
        # When an acquisition owner published the handle, it alone closes it.
        if on_connect is None:
            try:
                conn.close()
            except Exception:
                pass
        raise
    return conn


class _StopAwareCursor:
    """Prevent a soft-failure fallback from issuing SQL after teardown starts."""

    def __init__(self, cursor: Any, stop: threading.Event, label: str) -> None:
        self._cursor = cursor
        self._stop = stop
        self._label = label

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._cursor, name)
        if not callable(value) or name == "close":
            return value

        def call(*args: Any, **kwargs: Any) -> Any:
            if self._stop.is_set():
                raise QueryTimeoutError(f"{self._label} interrupted before {name}.")
            return value(*args, **kwargs)

        return call


async def _spark_run_with_teardown(
    conn_obj: Any, work: Any, timeout_s: float | None, label: str,
    *, stop: threading.Event | None = None, connect: Any = None,
    stop_statements: Any = None,
) -> Any:
    """Run blocking ``work(conn)`` in a thread, stopped by this coroutine on
    timeout or cancellation (Bug-7160, Bug-8041, Bug-8400).

    The live connection is held in ``handle`` and closed from here, never left
    to a worker that is still busy. ``stop`` makes a worker still inside connect
    abort before issuing any statement.

    Closing a session does not by itself end a statement on the server. A Spark
    connection (``shared.spark_session``) has its worker cancel the running
    statement before the session closes; Snowflake passes ``stop_statements``;
    the Databricks driver owns its own close. The outcome is reported as
    *requested*, not confirmed.
    """
    stop = stop if stop is not None else threading.Event()
    handle = _NativeHandle(stop_statements)

    def _run() -> Any:
        conn = (connect or _spark_connect)(conn_obj)
        handle.hold(conn)
        operation_error: BaseException | None = None
        try:
            if stop.is_set():
                raise QueryTimeoutError(f"{label} interrupted during connect.")
            return work(conn)
        except BaseException as exc:
            operation_error = exc
            raise
        finally:
            try:
                handle.close()
            except BaseException:
                if operation_error is None:
                    raise
                logger.warning("%s close failed while preserving %s", label, type(operation_error).__name__)

    return await _run_ddl_bounded(
        _run, label, stop=stop, cancel=handle.interrupt, timeout_s=timeout_s,
    )


def _result_type_with_decimal_shape(native_type: str, precision: int | None, scale: int | None) -> str:
    """Keep declared decimal modifiers when the driver provides both."""
    if precision is not None and precision > 0 and scale is not None:
        return f"{native_type}({precision},{scale})"
    return native_type


async def _execute_spark(
    conn_obj: Any, sql: str, *, budget: _ResultBudget | None = None,
    statement_timeout_seconds: int | None = None,
    source_parameters: tuple[Any, ...] = (),
    connect: Any = None, label: str = "Spark/Hive source query",
    column_types: dict[str, str] | None = None,
    preserve_timestamp_identity: bool = False,
) -> tuple[list[dict], list[str]]:
    timeout_s = _get_source_timeout() if statement_timeout_seconds is None else statement_timeout_seconds
    stop = threading.Event()
    admit = _worker_statement_admission()

    def _work(conn: Any) -> tuple[list[dict], list[str]]:
        cursor = _StopAwareCursor(conn.cursor(), stop, label)
        statement = sql
        schema = None
        timestamps = []

        def execute(statement: str) -> None:
            with admit():
                cursor.execute(statement, *((source_parameters,) if source_parameters else ()))

        if preserve_timestamp_identity:
            from shared.spark_timestamp_result import (
                decode_timestamp_record, is_spark_session, timestamp_result_query, timestamp_schema_query,
            )

            query = parse_single_statement(sql, read="spark")
            with admit():
                if stop.is_set():
                    raise QueryTimeoutError(f"{label} was interrupted before execution.")
                if isinstance(query, exp.Query) and is_spark_session(conn):
                    cursor.execute(timestamp_schema_query(query))
                    schema = cursor.description or []
                    types = [field[1] for field in schema]
                    timestamps = [i for i, data_type in enumerate(types) if data_type == "TIMESTAMP_TYPE"]
                    if timestamps:
                        statement = timestamp_result_query(query, types)
        execute(statement)
        description = cursor.description or []
        if schema is not None:
            expected_types = ["STRING_TYPE" if kind == "TIMESTAMP_TYPE" else kind for kind in types]
            if [field[1] for field in description] != expected_types:
                raise ValueError("Spark timestamp transport did not match the result columns.")
            if timestamps:
                description = schema
        records = _read_cursor_bounded(cursor, budget or _ResultBudget(None, None))
        if normalize_connection_type(conn_obj.connection_type) == "hadoop_spark":
            from shared.connection_time_zone import time_zone_of
            rows, columns = _spark_result_rows(
                description,
                (decode_timestamp_record(row, timestamps) for row in records) if timestamps else records,
                time_zone=None if schema is not None else time_zone_of(conn_obj.config),
            )
        else:
            columns = disambiguate_column_names([desc[0] for desc in description])
            rows = [dict(zip(columns, row)) for row in records]
        if column_types is not None:
            column_types.update(_spark_column_types(columns, description))
        cursor.close()
        return rows, columns

    return await _spark_run_with_teardown(
        conn_obj, _work, timeout_s, label, stop=stop, connect=connect,
    )


async def _execute_databricks(
    conn_obj: Any, sql: str, *, column_types: dict[str, str] | None = None,
    budget: _ResultBudget | None = None,
    statement_timeout_seconds: int | None = None,
    source_parameters: tuple[Any, ...] = (),
) -> tuple[list[dict], list[str]]:
    # Closing the connection from the coroutine on timeout cancels the
    # source statement, as for Spark.
    return await _execute_spark(
        conn_obj, sql, column_types=column_types,
        budget=budget, statement_timeout_seconds=statement_timeout_seconds,
        source_parameters=source_parameters, connect=_databricks_connect, label="Databricks source query",
    )


def _snowflake_result_rows(
    description, records, *, column_types: dict[str, str] | None = None,
) -> tuple[list[dict], list[str]]:
    """Decode native ARRAY transport; JSON-looking text remains ordinary text."""
    from snowflake.connector.constants import FIELD_ID_TO_NAME

    columns = disambiguate_column_names([desc[0] for desc in description])
    if column_types is not None:
        for name, field in zip(columns, description):
            native_type = FIELD_ID_TO_NAME.get(field[1])
            if native_type == "FIXED":
                precision, scale = field[4:6]
                native_type = _result_type_with_decimal_shape("NUMBER", precision, scale)
            if native_type is not None:
                column_types[name] = native_type
    arrays = {index for index, desc in enumerate(description)
              if len(desc) > 1 and FIELD_ID_TO_NAME.get(desc[1]) == "ARRAY"}
    rows = [dict(zip(columns, (
        json.loads(value, parse_float=Decimal) if index in arrays and isinstance(value, str) else value
        for index, value in enumerate(record)
    ))) for record in records]
    return rows, columns


async def _execute_snowflake(
    conn_obj: Any, sql: str, *, column_types: dict[str, str] | None = None,
    budget: _ResultBudget | None = None,
    statement_timeout_seconds: int | None = None,
    source_parameters: tuple[Any, ...] = (),
) -> tuple[list[dict], list[str]]:
    # Bug-8041 (documented driver guarantee): the Snowflake connector's
    # ``cursor.execute(sql, timeout=timeout_s)`` starts a watcher that issues a
    # server-side ``SYSTEM$CANCEL_QUERY`` when the timeout elapses.
    # Bug-13790: a caller that stops waiting (a cancelled report, the client
    # deadline) stops the statement on the source and closes the session
    # through the same bounded worker as the Snowflake DDL path, so the query
    # does not run on to the timeout.
    timeout_s = _get_source_timeout() if statement_timeout_seconds is None else statement_timeout_seconds
    stop = threading.Event()
    handle = _NativeHandle(_stop_snowflake_statements)
    admit = _worker_statement_admission()

    def _run() -> tuple[list[dict], list[str]]:
        creds = _decrypt(conn_obj.encrypted_credentials)
        config = conn_obj.config or {}
        conn = _open_snowflake(
            creds, config, login_timeout=min(timeout_s, 30), network_timeout=timeout_s,
            **({"paramstyle": "qmark"} if source_parameters else {}),
        )
        handle.hold(conn)
        try:
            cursor = conn.cursor()
            with admit():
                if stop.is_set():
                    raise QueryTimeoutError("Snowflake source query was interrupted before execution.")
                if source_parameters:
                    cursor.execute(sql, source_parameters, timeout=timeout_s)
                else:
                    cursor.execute(sql, timeout=timeout_s)
            rows, columns = _snowflake_result_rows(
                cursor.description or [], _read_cursor_bounded(cursor, budget or _ResultBudget(None, None)),
                column_types=column_types,
            )
            cursor.close()
            return rows, columns
        finally:
            handle.close()

    return await _run_ddl_bounded(
        _run, "Snowflake source query", stop=stop, cancel=handle.interrupt, timeout_s=timeout_s + 10,
    )


async def _execute_sqlserver(
    conn_obj: Any, sql: str, *, column_types: dict[str, str] | None = None,
    budget: _ResultBudget | None = None,
    statement_timeout_seconds: int | None = None,
    source_parameters: tuple[Any, ...] = (),
) -> tuple[list[dict], list[str]]:
    timeout_s = _get_source_timeout() if statement_timeout_seconds is None else statement_timeout_seconds
    creds = _decrypt(conn_obj.encrypted_credentials)
    conn = await _connect_sqlserver(_build_sqlserver_dsn(creds, conn_obj.config or {}))
    cursor = None
    async with _source_cleanup_boundary(lambda: _close_sqlserver(conn, cursor), "SQL Server query close"):
        deadline = asyncio.get_running_loop().time() + timeout_s
        cursor = await _acquire_sqlserver_cursor(
            conn, deadline - asyncio.get_running_loop().time(), "SQL Server query cursor",
        )
        sc = SourceConnection(cursor, "sqlserver")

        async def within_deadline(work):
            return await sc._aioodbc_run(
                work, deadline - asyncio.get_running_loop().time(), "SQL Server source query",
            )

        async with _admit_source_statement():
            await within_deadline(cursor.execute(sql, *source_parameters))
        columns = disambiguate_column_names([desc[0] for desc in (cursor.description or [])])
        bounded = budget or _ResultBudget(None, None)
        if column_types is not None:
            column_types.update(_sqlserver_column_types(columns, cursor.description or []))
        rows = []
        while True:
            batch = await within_deadline(cursor.fetchmany(_FETCH_BATCH_ROWS))
            if not batch:
                break
            for row in batch:
                bounded.add(row)
                rows.append(dict(zip(columns, row)))
        return rows, columns


_DISPATCH = {
    "postgresql": _execute_pg,
    "bigquery": _execute_bq,
    "hadoop_spark": _execute_spark,
    "databricks": _execute_databricks,
    "redshift": _execute_pg,
    "snowflake": _execute_snowflake,
    "sqlserver": _execute_sqlserver,
}


async def execute_source_sql(
    conn_obj: Any,
    sql: str,
    *,
    tenant_session: Any = None,
    purpose: str = "background_read",
    tenant_slug: str | None = None,
    max_rows: int | None = None,
    max_bytes: int | None = None,
    read_only: bool = False,
    column_types: dict[str, str] | None = None,
) -> tuple[list[dict], list[str]]:
    """Execute *sql* against the source database behind *conn_obj*.

    Parameters
    ----------
    conn_obj:
        ``ProjectConnection`` ORM object (needs ``connection_type``,
        ``encrypted_credentials``, ``config``, ``project_id``).
    sql:
        A single statement in the connector's dialect. Callers are responsible for using
        ``shared.connector_qualify`` for table/column quoting.
    tenant_session:
        Async SQLAlchemy session for tenant scope and internal target defaults.
    purpose:
        Caller-declared reason for the touch (F-014-04). Threaded into the
        ``[SOURCE_AUDIT]`` record so a sanctioned background access can be
        distinguished from a user query.
    max_rows, max_bytes:
        The row cap and the in-memory byte cap. Every connector reads the
        result in batches and stops with ``SourceResultTooLargeError`` once a
        cap is passed, so a capped result is never held whole.
    read_only:
        Accept only one structurally read-only query
        (``assert_read_only_source_query``); PostgreSQL and Redshift also run
        it in a READ ONLY transaction, so the source refuses a write the
        statement's shape does not show.

    Returns
    -------
    tuple[list[dict], list[str]]
        ``(rows, column_names)`` where each row is a dict keyed by column name.
        Callers may also collect result type metadata in ``column_types`` from
        the same execution, including when a query returns no rows.

    Raises
    ------
    ValueError
        If the connector type is not supported, or ``read_only`` is set and
        the statement is not one read-only query.
    """
    _assert_dry_run_read_query(conn_obj, sql)
    if read_only:
        assert_read_only_source_query(conn_obj, sql)
    _guard_unconfigured(conn_obj)
    # F-014-04: structured start + completion (outcome) audit records so the
    # touch is attributable to a tenant/project/connection/purpose and the
    # result (ok / error) is recorded, not just the attempt.
    tenant_slug = _effective_tenant_slug(tenant_slug, tenant_session)
    # Bug-13236: no read-only metadata transaction waits on the source.
    await release_read_only_transaction(tenant_session)
    context = _audit_context(conn_obj, purpose, tenant_slug=tenant_slug)
    _audit_log("execute_source_sql.start", sql, context=context)
    connector = normalize_connection_type(
        (conn_obj.connection_type or "").lower()
    )
    executor = _DISPATCH.get(connector)  # type: ignore[arg-type]
    if executor is None:
        raise ValueError(f"Unsupported connector type: {connector!r}")

    started = time.monotonic()
    admission_scope = _source_statement_tenant.set(tenant_slug)
    type_options = {"column_types": column_types} if column_types is not None else {}
    capped = max_rows is not None or max_bytes is not None
    budget_options = {"budget": _ResultBudget(max_rows, max_bytes)} if capped else {}
    try:
        if connector in ("postgresql", "redshift"):
            rows, columns = await executor(
                conn_obj, sql, tenant_session=tenant_session, tenant_slug=tenant_slug,
                **budget_options, **({"read_only": True} if read_only else {}), **type_options,
            )
        elif connector == "bigquery":
            limit_options = {"max_rows": max_rows, "max_bytes": max_bytes} if capped else {}
            rows, columns = await executor(
                conn_obj, sql, purpose=purpose, **limit_options, **type_options,
            )
        else:
            rows, columns = await executor(conn_obj, sql, **budget_options, **type_options)
    except BaseException as exc:
        _audit_log(
            "execute_source_sql.end", sql,
            context={
                **context,
                "outcome": "error",
                "error": type(exc).__name__,
                "duration_ms": int((time.monotonic() - started) * 1000),
            },
        )
        raise
    finally:
        _source_statement_tenant.reset(admission_scope)
    _audit_log(
        "execute_source_sql.end", sql,
        context={
            **context,
            "outcome": "ok",
            "rows": len(rows),
            "duration_ms": int((time.monotonic() - started) * 1000),
        },
    )
    return rows, columns


async def resolve_connector_type(conn_obj: Any) -> str:
    """Return the canonical connector type for a ``ProjectConnection``."""
    return normalize_connection_type(
        (conn_obj.connection_type or "").lower()
    ) or "unknown"


async def _execute_bq_routed(
    conn_obj: Any, sql: str, *, max_rows: int | None = None,
    max_bytes: int | None = None,
    statement_timeout_seconds: int | None = None,
    purpose: str = USER_QUERY_PURPOSE,
    string_arrays: dict[str, list[str | None]] | None = None,
) -> tuple[list[dict], int, list[str]]:
    """BigQuery routed-query executor returning ``(rows, bytes, columns)``.

    Same connection/credential/cap machinery as ``_execute_bq`` but additionally
    surfaces ``total_bytes_processed`` so the routed user-query path can bill
    scanned bytes. Kept beside ``_execute_bq`` (which the background 2-tuple path
    uses) so the driver construction lives ONLY in this shared module.

    F-014-08: when *max_rows* is set, iteration stops after ``max_rows + 1``
    rows and raises ``SourceResultTooLargeError`` without exhausting the job.
    """
    timeout_s = _get_source_timeout() if statement_timeout_seconds is None else statement_timeout_seconds
    parameter_options = {"string_arrays": string_arrays} if string_arrays else {}
    client, job = await _bq_submit_owned(
        lambda: _build_bq_client_and_job(
            conn_obj, sql, purpose=purpose, timeout_s=timeout_s, **parameter_options,
        ),
        "BigQuery source submission", owns_client=True, timeout_s=timeout_s,
    )

    def _materialize(limits: dict[str, Any]) -> tuple[list[dict], int, list[str]]:
        result = job.result(**limits)
        columns = [f.name for f in result.schema]
        rows: list[dict] = []
        budget = _ResultBudget(max_rows, max_bytes)
        for row in result:
            budget.add(row.values())
            rows.append(dict(row))
        bytes_processed = job.total_bytes_processed or 0
        return rows, bytes_processed, columns

    async with _source_cleanup_boundary(lambda: asyncio.to_thread(client.close), "BigQuery client close"):
        # Bug-8041: async deadline that owns the job handle, so a timeout issues
        # a CONFIRMED remote cancellation instead of abandoning a worker thread.
        await _bq_wait_or_cancel(job, timeout_s, label="BigQuery source query")
        return await _bq_read_query_result(client, job, _materialize, timeout_s)


# The duplicate-column naming policy lives in ``shared.result_column_names``
# so a consumer that only names columns (the JDBC gateway) does not import
# this execution module. Re-exported here for the callers that execute.
from shared.result_column_names import (  # noqa: E402,F401
    _disambiguate_columns,
    disambiguate_column_names,
)


async def _fetch_pg_records_with_columns(
    conn: Any,
    sql: str,
    *,
    max_rows: int | None = None,
    max_bytes: int | None = None,
    statement_timeout_seconds: int | None = None,
    column_types: dict[str, str] | None = None,
    source_parameters: tuple[Any, ...] = (),
    read_only: bool = False,
) -> tuple[list[Any], list[str]]:
    """Execute one PostgreSQL query while preserving empty-result metadata.

    ``asyncpg.Connection.fetch`` exposes column names through the first returned
    ``Record``.  That makes a valid zero-row SELECT look like a result with no
    columns, which breaks the query-router/gateway result-shape contract.  A
    prepared statement supplies the server-authoritative attributes before any
    rows are fetched, so the same metadata is available for empty and non-empty
    results.

    The routed path uses the cursor branch when ``max_rows`` is configured; it
    deliberately keeps that bounded streaming behavior while obtaining the
    attributes from the same prepared statement.

    ``read_only`` opens the transaction READ ONLY, so the source itself
    refuses a statement that writes, such as a function with side effects.
    """
    timeout_options = (
        {"timeout": statement_timeout_seconds}
        if statement_timeout_seconds is not None else {}
    )
    async with conn.transaction(**({"readonly": True} if read_only else {})):
        statement = await conn.prepare(sql, **timeout_options)
        attributes = statement.get_attributes()
        columns = [str(attribute.name) for attribute in attributes]
        if column_types is not None:
            # asyncpg's prepared attributes expose type names without type modifiers.
            for name, attribute in zip(columns, attributes):
                native_type = attribute.type
                schema = getattr(native_type, "schema", None)
                column_types[name] = (
                    f"{schema}.{native_type.name}" if schema and schema != "pg_catalog" else native_type.name
                )
        if max_rows is None and max_bytes is None:
            records = await statement.fetch(*source_parameters, **timeout_options)
            return records, columns

        records: list[Any] = []
        budget = _ResultBudget(max_rows, max_bytes)
        async for record in statement.cursor(*source_parameters, prefetch=_FETCH_BATCH_ROWS, **timeout_options):
            budget.add(record.values())
            records.append(record)
    return records, columns


async def _execute_pg_routed(
    conn_obj: Any, sql: str, *, tenant_session: Any = None,
    max_rows: int | None = None, tenant_slug: str | None = None,
    max_bytes: int | None = None,
    statement_timeout_seconds: int | None = None,
    source_parameters: tuple[Any, ...] = (),
) -> tuple[list[dict], int, list[str]]:
    """PostgreSQL/Redshift routed-query executor returning ``(rows, 0, columns)``.

    Enforces the row cap and duplicate-column disambiguation the routed
    user-query path requires, using the shared pooled connection. bytes=0 (no PG
    equivalent metric).
    """
    from shared.source_pool import SourceTLS, acquire_source_connection
    creds = _decrypt(conn_obj.encrypted_credentials)
    config = conn_obj.config or {}
    host, port, database = await _resolve_source_db_endpoint_scoped(
        creds, config,
        tenant_session=tenant_session,
        project_id=getattr(conn_obj, "project_id", None),
        connection=conn_obj,
    )
    user = creds.get("user") or creds.get("username", "")
    password = creds.get("password", "")
    timeout_s = _get_source_timeout() if statement_timeout_seconds is None else statement_timeout_seconds
    scope = _pool_scope(conn_obj, tenant_slug=tenant_slug, tenant_session=tenant_session)
    async with acquire_source_connection(
        scope, host, port, database, user, password,
        SourceTLS.from_connection(config, creds),
        expected_connector=await resolve_connector_type(conn_obj),
    ) as conn:
        await conn.execute(f"SET statement_timeout = {timeout_s * 1000}")
        await _apply_session_time_zone(conn, conn_obj)
        await apply_governed_search_path(conn, conn_obj)
        try:
            async with _admit_source_statement():
                records, columns = await _fetch_pg_records_with_columns(
                    conn, sql, max_rows=max_rows, max_bytes=max_bytes,
                    **({"source_parameters": source_parameters} if source_parameters else {}),
                    **({"statement_timeout_seconds": statement_timeout_seconds}
                       if statement_timeout_seconds is not None else {}),
                )
        except SourceResultTooLargeError:
            raise
        except Exception as exc:
            # Bug-11049: prepare/fetch/cursor share the same query deadline.
            if isinstance(exc, asyncio.TimeoutError) or (
                "canceling statement due to statement timeout" in str(exc)
            ):
                raise QueryTimeoutError(
                    f"Source query exceeded {timeout_s}s statement timeout."
                ) from exc
            raise
        rows = [dict(r) for r in records]
        rows, columns = _disambiguate_columns(rows, columns, raw_records=records)
        return rows, 0, columns


async def execute_routed_query(
    conn_obj: Any,
    sql: str,
    *,
    tenant_session: Any = None,
    tenant_slug: str | None = None,
    max_rows: int | None = None,
    max_bytes: int | None = None,
    statement_timeout_seconds: int | None = None,
    purpose: str = USER_QUERY_PURPOSE,
    bigquery_string_arrays: dict[str, list[str | None]] | None = None,
    source_parameters: tuple[Any, ...] = (),
    member_timestamp_identity: bool = False,
) -> tuple[list[dict], int, list[str]]:
    """Execute a routed query through the single shared execution gateway.

    F-014-02 / Bug-7984: this is the ONE public entry point the query-router uses
    for physical user-query I/O, so every safety, cancellation, credential, cost
    and audit control added here covers the primary user-query path — not just
    background/control-plane callers. It preserves the query-router
    ``(rows, bytes_processed, columns)`` contract, enforces the ``result.max_rows``
    cap inside the gateway (raising ``SourceResultTooLargeError``), and threads a
    structured ``purpose=user_query`` audit context.

    Bug-10603: every connector reads the result in batches and applies the row
    cap and the ``max_bytes`` in-memory cap while reading, so an oversized
    result is refused before it is held whole in the process.

    Driver construction lives ONLY in this shared module; the query-router
    dispatcher no longer imports any private helper or connector driver.

    The governed dispatcher supplies the effective model statement timeout
    from the existing setting resolver. Other callers keep the system timeout.
    """
    _assert_dry_run_read_query(conn_obj, sql)
    _guard_unconfigured(conn_obj)
    if statement_timeout_seconds is not None and statement_timeout_seconds <= 0:
        raise ValueError("Source statement timeout must be positive")
    timeout_options = (
        {"statement_timeout_seconds": statement_timeout_seconds}
        if statement_timeout_seconds is not None else {}
    )
    # Bug-8039/8041: attribute the primary user-query audit record to the tenant
    # even when the caller (query-router dispatcher) passes only a session.
    tenant_slug = _effective_tenant_slug(tenant_slug, tenant_session)
    # Bug-13236: no read-only metadata transaction waits on the source.
    await release_read_only_transaction(tenant_session)
    context = _audit_context(conn_obj, purpose, tenant_slug=tenant_slug)
    _audit_log("execute_routed_query.start", sql, context=context)
    connector = normalize_connection_type((conn_obj.connection_type or "").lower())
    if bigquery_string_arrays and connector != "bigquery":
        raise ValueError("BigQuery parameters require a BigQuery source.")

    if source_parameters and connector not in {"postgresql", "sqlserver", "snowflake", "databricks"}:
        raise ValueError("Bound source parameters are unsupported for this connector.")
    parameter_options = {"source_parameters": source_parameters} if source_parameters else {}

    started = time.monotonic()
    admission_scope = _source_statement_tenant.set(tenant_slug)
    try:
        if connector in ("postgresql", "redshift"):
            rows, bytes_processed, columns = await _execute_pg_routed(
                conn_obj, sql, tenant_session=tenant_session, max_rows=max_rows,
                tenant_slug=tenant_slug, max_bytes=max_bytes,
                **timeout_options, **parameter_options,
            )
        elif connector == "bigquery":
            rows, bytes_processed, columns = await _execute_bq_routed(
                conn_obj, sql, max_rows=max_rows, max_bytes=max_bytes,
                purpose=purpose,
                **({"string_arrays": bigquery_string_arrays} if bigquery_string_arrays else {}),
                **timeout_options,
            )
        else:
            executor = _DISPATCH.get(connector)
            if executor is None:
                raise ValueError(f"Unsupported connector type: {connector!r}")
            rows, columns = await executor(
                conn_obj, sql, budget=_ResultBudget(max_rows, max_bytes),
                **timeout_options, **parameter_options,
                **({"preserve_timestamp_identity": True}
                   if connector == "hadoop_spark" and member_timestamp_identity else {}),
            )
            bytes_processed = 0
    except BaseException as exc:
        _audit_log(
            "execute_routed_query.end", sql,
            context={
                **context, "outcome": "error", "error": type(exc).__name__,
                "duration_ms": int((time.monotonic() - started) * 1000),
            },
        )
        raise
    finally:
        _source_statement_tenant.reset(admission_scope)
    _audit_log(
        "execute_routed_query.end", sql,
        context={
            **context, "outcome": "ok", "rows": len(rows),
            "bytes": bytes_processed,
            "duration_ms": int((time.monotonic() - started) * 1000),
        },
    )
    return rows, bytes_processed, columns


# ---------------------------------------------------------------------------
# DDL execution (CREATE TABLE, etc.)
# ---------------------------------------------------------------------------

async def _execute_ddl_pg(
    conn_obj: Any,
    statements: list[str],
    *,
    tenant_session: Any = None,
    tenant_slug: str | None = None,
) -> None:
    from shared.source_pool import SourceTLS, acquire_source_connection
    creds = _decrypt(conn_obj.encrypted_credentials)
    config = conn_obj.config or {}
    host, port, database = await _resolve_source_db_endpoint_scoped(
        creds, config,
        tenant_session=tenant_session,
        project_id=getattr(conn_obj, "project_id", None),
        connection=conn_obj,
    )
    user = creds.get("user") or creds.get("username", "")
    password = creds.get("password", "")
    scope = _pool_scope(conn_obj, tenant_slug=tenant_slug, tenant_session=tenant_session)
    # Bug-8041: DDL/CTAS runs far longer than an interactive query, so it must NOT
    # be capped by the pool's query-scoped ``command_timeout``. Override the
    # server-side ``statement_timeout`` (0 = no limit) — the authoritative,
    # server-confirmed cancellation for PG — and pass a matching per-statement
    # client timeout so the pool's 120s default cannot fire first.
    ddl_timeout = _get_ddl_timeout()
    server_ms, client_timeout = _ddl_pg_timeouts()
    # Bug-8416: each independently-committable statement owns one checkout.
    # Pool security retirement is bounded by checkout age, so retaining one
    # checkout across a valid sequence let retirement kill a later statement
    # even though every statement stayed inside its own DDL timeout. Releasing
    # here also makes the implicit-autocommit contract explicit: callers that
    # need an atomic sequence must use open_source_connection(transactional=True).
    connector = await resolve_connector_type(conn_obj)
    tls = SourceTLS.from_connection(config, creds)
    for stmt in statements:
        async with acquire_source_connection(
            scope, host, port, database, user, password, tls, expected_connector=connector,
        ) as conn:
            await conn.execute(f"SET statement_timeout = {server_ms}")
            await _apply_session_time_zone(conn, conn_obj)
            try:
                async with _admit_source_statement():
                    await conn.execute(stmt, timeout=client_timeout)
            except Exception as exc:
                if "canceling statement due to statement timeout" in str(exc):
                    raise QueryTimeoutError(
                        f"Source DDL exceeded {ddl_timeout}s timeout "
                        "(SOURCE_DDL_TIMEOUT_SECONDS)."
                    ) from exc
                raise


async def _execute_ddl_bq(
    conn_obj: Any, statements: list[str], *, purpose: str = "ddl",
) -> None:
    # Bug-8041: each DDL statement gets a (DDL-scoped, not query-scoped) deadline
    # that owns the job handle and issues + confirms remote cancellation on
    # timeout, instead of a bare blocking job.result() that could run forever.
    # A large CTAS must not be cancelled by the interactive query timeout, so the
    # bound comes from _get_ddl_timeout(); <=0 disables it (unbounded).
    # Bug-11683: a user query's DDL carries the connection's cap like any other
    # user job; Tessallite's own DDL never does. The purpose decides, not the SQL.
    ddl_timeout = _get_ddl_timeout()
    bound = ddl_timeout if ddl_timeout > 0 else _DDL_NO_TIMEOUT
    job_config = _bq_job_config(conn_obj.config or {}, purpose=purpose)
    client = _build_bq_client(conn_obj)  # local construction, no submitted job
    async with _source_cleanup_boundary(lambda: asyncio.to_thread(client.close), "BigQuery client close"):
        for stmt in statements:
            job = await _bq_submit_owned(
                lambda s=stmt: client.query(s, job_config=job_config, **_bq_call_limits(bound)),
                "BigQuery DDL submission", timeout_s=bound,
            )
            await _bq_wait_or_cancel(job, bound, label="BigQuery DDL")
            # surface statement errors
            await _bq_read(lambda limits: job.result(**limits), bound, "BigQuery DDL result")


async def _execute_ddl_spark(
    conn_obj: Any, statements: list[str], *, connect: Any = None, label: str = "Spark/Hive DDL",
) -> None:
    # Bug-8041: run under the shared Spark teardown so a DDL timeout stops the
    # statement and closes the session instead of abandoning the worker.
    # DDL uses the larger DDL deadline (not the interactive query timeout).
    ddl_timeout = _get_ddl_timeout()
    stop = threading.Event()
    admit = _worker_statement_admission()

    def _work(conn: Any) -> None:
        cursor = conn.cursor()
        for stmt in statements:
            with admit():
                if stop.is_set():
                    break
                cursor.execute(stmt)
        cursor.close()

    await _spark_run_with_teardown(
        conn_obj, _work, ddl_timeout if ddl_timeout > 0 else None, label, stop=stop, connect=connect,
    )


async def _execute_ddl_databricks(conn_obj: Any, statements: list[str]) -> None:
    await _execute_ddl_spark(conn_obj, statements, connect=_databricks_connect, label="Databricks DDL")


async def _execute_ddl_snowflake(conn_obj: Any, statements: list[str]) -> None:
    # Bug-8041: bound the DDL by the DDL deadline (0 => unbounded). Pass the
    # driver ``timeout`` so Snowflake issues a server-side SYSTEM$CANCEL_QUERY on
    # expiry, and wrap the worker with a +10s outer wait_for so a wedged thread
    # cannot be abandoned indefinitely (thread-pool exhaustion).
    _ddl = _get_ddl_timeout()
    stop = threading.Event()
    handle = _NativeHandle(_stop_snowflake_statements)
    admit = _worker_statement_admission()

    def _run() -> None:
        creds = _decrypt(conn_obj.encrypted_credentials)
        config = conn_obj.config or {}
        # Bug-7159: DDL can be multi-statement; keep_alive for session stability.
        conn = _open_snowflake(creds, config, keep_alive=True)
        handle.hold(conn)
        try:
            if stop.is_set():
                return
            cursor = conn.cursor()
            for stmt in statements:
                with admit():
                    if stop.is_set():
                        break
                    if _ddl > 0:
                        cursor.execute(stmt, timeout=_ddl)
                    else:
                        cursor.execute(stmt)
            cursor.close()
        finally:
            handle.close()

    await _run_ddl_bounded(_run, "Snowflake DDL", stop=stop, cancel=handle.interrupt)


async def _execute_ddl_sqlserver(conn_obj: Any, statements: list[str]) -> None:
    creds = _decrypt(conn_obj.encrypted_credentials)
    config = conn_obj.config or {}
    dsn = _build_sqlserver_dsn(creds, config)
    # Bug-8041: DDL uses the DDL deadline, not the interactive query timeout, so a
    # large SELECT ... INTO materialisation is not cancelled at the query cap.
    conn = await _connect_sqlserver(dsn)
    cursor = None
    async with _source_cleanup_boundary(
        lambda: _close_sqlserver(conn, cursor), "SQL Server close", success_is_final=True,
    ):
        cursor = await _acquire_sqlserver_cursor(conn, _ddl_client_timeout(), "SQL Server DDL cursor")
        sc = SourceConnection(cursor, "sqlserver")
        for stmt in statements:
            # The shared splitter removes separators; SQL Server requires a
            # trailing semicolon for MERGE, including calendar table fills.
            terminated = stmt if stmt.rstrip().endswith(";") else stmt + ";"
            async with _admit_source_statement():
                await sc._aioodbc_run(cursor.execute(terminated), _ddl_client_timeout(), "SQL Server DDL")
        await _commit_sqlserver(conn)


_DDL_DISPATCH = {
    "postgresql": _execute_ddl_pg,
    "bigquery": _execute_ddl_bq,
    "hadoop_spark": _execute_ddl_spark,
    "databricks": _execute_ddl_databricks,
    "redshift": _execute_ddl_pg,
    "snowflake": _execute_ddl_snowflake,
    "sqlserver": _execute_ddl_sqlserver,
}

# F-016-20: the single source of truth for which connector dialects can run
# DDL through this executor. Callers (e.g. calendar auto-create) gate on this
# set instead of maintaining a parallel hardcoded literal that drifts out of
# step with the wired executors.
DDL_CAPABLE_CONNECTORS = frozenset(_DDL_DISPATCH)

# The connectors whose ``SourceConnection.transaction()`` rolls a multi-statement
# script back as one unit (the pooled asyncpg connectors). Callers that need an
# atomic source write gate on this set rather than on connector names.
TRANSACTIONAL_CONNECTORS = frozenset({"postgresql", "redshift"})


def _split_sql_statements(ddl: str, *, connector: str = "postgresql") -> list[str]:
    """Split executable separators with the existing dialect tokenizer.

    Raw slices preserve comments and spelling. SQLGlot owns quotes, dollar
    bodies, comments and connector-specific syntax such as bracket identifiers
    versus array literals; a second lexical grammar would diverge from it.
    """
    import sqlglot
    from sqlglot.tokens import TokenType

    dialect = _source_sql_dialect(connector)
    statements: list[str] = []
    start = 0
    has_content = False
    for token in sqlglot.Dialect.get_or_raise(dialect).tokenize(ddl):
        if token.token_type == TokenType.SEMICOLON:
            if has_content:
                statements.append(ddl[start:token.start].strip())
            start = token.end + 1
            has_content = False
        else:
            has_content = True
    if has_content:
        statements.append(ddl[start:].strip())
    return statements


async def execute_source_ddl(
    conn_obj: Any,
    ddl: str | list[str],
    *,
    tenant_session: Any = None,
    purpose: str = "ddl",
    tenant_slug: str | None = None,
) -> None:
    """Execute DDL (CREATE TABLE, etc.) against the source database.

    *ddl* may be a single SQL string (which is split on statement
    boundaries using a quote-aware splitter) or a list of individual
    statements. Callers that already hold discrete statements should
    pass a list to avoid any splitting ambiguity.

    PostgreSQL uses implicit autocommit for DDL via asyncpg (each
    ``execute`` auto-commits outside a transaction block).

    *purpose* is threaded into the ``[SOURCE_AUDIT]`` record (F-014-04).

    Bug-9036: this is the single chokepoint every physical source write goes
    through, which makes it the backstop for the preview (dry-run) fence. A
    preview that reaches DDL has already escaped whatever gate should have
    stopped it upstream; refusing here bounds the damage to an exception instead
    of a CREATE/DROP against the customer's database. The fence is OFF for every
    ordinary caller, so this costs one ``ContextVar`` read.
    """
    refuse_under_dry_run("execute DDL against the source database")
    _guard_unconfigured(conn_obj)
    connector = normalize_connection_type(
        (conn_obj.connection_type or "").lower()
    )
    executor = _DDL_DISPATCH.get(connector)
    if executor is None:
        raise ValueError(f"Unsupported connector type: {connector!r}")

    # Validate the complete batch before any statements can be committed.
    if isinstance(ddl, list):
        statements = [s.strip() for s in ddl if s.strip()]
    else:
        statements = _split_sql_statements(ddl, connector=connector)
    if not statements:
        return
    for statement in statements:
        _parse_source_statement(connector, statement)

    ddl_fingerprint = ddl if isinstance(ddl, str) else "; ".join(ddl[:2])
    tenant_slug = _source_write_tenant(tenant_slug, tenant_session)
    # Bug-13236: no read-only metadata transaction waits on the source.
    await release_read_only_transaction(tenant_session)
    context = _audit_context(conn_obj, purpose, tenant_slug=tenant_slug)
    _audit_log("execute_source_ddl.start", ddl_fingerprint, context=context)

    started = time.monotonic()
    admission_scope = _source_statement_tenant.set(tenant_slug)
    try:
        if connector in ("postgresql", "redshift"):
            await executor(
                conn_obj, statements, tenant_session=tenant_session,
                tenant_slug=tenant_slug,
            )
        elif connector == "bigquery":
            await executor(conn_obj, statements, purpose=purpose)
        else:
            await executor(conn_obj, statements)
    except BaseException as exc:
        _audit_log(
            "execute_source_ddl.end", ddl_fingerprint,
            context={
                **context,
                "outcome": "error",
                "error": type(exc).__name__,
                "duration_ms": int((time.monotonic() - started) * 1000),
            },
        )
        raise
    finally:
        _source_statement_tenant.reset(admission_scope)
    _audit_log(
        "execute_source_ddl.end", ddl_fingerprint,
        context={
            **context,
            "outcome": "ok",
            "statements": len(statements),
            "duration_ms": int((time.monotonic() - started) * 1000),
        },
    )


async def execute_source_sql_scalar(
    conn_obj: Any,
    sql: str,
    *,
    tenant_session: Any = None,
    tenant_slug: str | None = None,
) -> Any:
    """Execute *sql* and return the first column of the first row, or None."""
    rows, _ = await execute_source_sql(
        conn_obj, sql, tenant_session=tenant_session, tenant_slug=tenant_slug,
    )
    if not rows:
        return None
    first = rows[0]
    return next(iter(first.values())) if first else None


async def table_storage_bytes(
    conn_obj: Any,
    schema: str,
    table: str,
    *,
    bq_project: str | None = None,
    tenant_session: Any = None,
    source_connection: Any = None,
) -> int | None:
    """Best-effort physical storage size (bytes) for a table on the target.

    F-012-21: this is the single per-dialect capability for table storage size.
    Callers must not branch on connector type or hand-build the size query — the
    per-dialect SQL lives here. Returns ``None`` when the connector does not
    expose a table-size metric or the query fails (size is informational, never
    fatal to a refresh). A supplied source_connection is reused so a refresh
    measures through its existing transaction without opening another client.

    Supported:
      - PostgreSQL / Redshift: ``pg_total_relation_size`` (Redshift exposes the
        Postgres-compatible catalog function).
      - Snowflake: ``information_schema.table_storage_metrics`` ACTIVE_BYTES.
      - BigQuery: ``__TABLES__.size_bytes`` metadata.
    Spark/Hive expose no portable byte metric → ``None``.
    """
    if source_connection is None:
        _guard_unconfigured(conn_obj)
    # A borrowed client already completed connection admission. Its captured
    # credentials and lifetime remain owned by the refresh that opened it.
    # Bug-5662: all three dialect branches previously interpolated
    # schema/table names into SQL without quoting or parameterization.
    # Fix: use connector_qualify for identifier quoting and proper
    # string-literal escaping for WHERE clause comparisons.
    from shared.connector_qualify import quote_identifier as _qi

    def _sql_string(val: str, *, escape_backslash: bool = False) -> str:
        """Escape a value for safe embedding in a SQL single-quoted literal.

        When *escape_backslash* is True (required for BigQuery, which
        interprets ``\\'`` as backslash-escaped quote in standard string
        literals), backslashes are doubled before single-quote doubling.
        """
        if escape_backslash:
            val = val.replace("\\", "\\\\")
        return val.replace("'", "''")

    connector = normalize_connection_type((conn_obj.connection_type or "").lower())
    try:
        if connector in ("postgresql", "redshift"):
            # regclass resolves a dotted schema.table text representation.
            # Build it from properly quoted identifiers, then escape the
            # whole thing for embedding inside the SQL string literal.
            # Bug-5861: Redshift interprets backslash as escape in string
            # literals (standard_conforming_strings is OFF by default), so
            # \' breaks out of the quoting. escape_backslash=True for
            # Redshift; harmless on PostgreSQL (standard_conforming_strings
            # ON by default treats \\ as two backslashes, not an escape).
            q_schema = _qi("postgresql", schema)
            q_table = _qi("postgresql", table)
            ref_text = _sql_string(
                f"{q_schema}.{q_table}",
                escape_backslash=(connector == "redshift"),
            )
            sql = f"SELECT pg_total_relation_size('{ref_text}'::regclass) AS b"

        elif connector == "snowflake":
            # Snowflake also interprets backslash escapes in string
            # literals (\' = literal quote) — same treatment as BigQuery.
            safe_schema = _sql_string(schema, escape_backslash=True)
            safe_table = _sql_string(table, escape_backslash=True)
            sql = (
                "SELECT SUM(active_bytes) AS b "
                "FROM information_schema.table_storage_metrics "
                f"WHERE table_schema = '{safe_schema}' AND table_name = '{safe_table}'"
            )

        elif connector == "bigquery":
            project = bq_project or (conn_obj.config or {}).get("project_id", "")
            if not project:
                return None
            q_project = _qi("bigquery", project)
            q_schema = _qi("bigquery", schema)
            # BigQuery interprets backslash as escape in string literals,
            # so \' would break out of the quoting — escape_backslash=True.
            safe_table = _sql_string(table, escape_backslash=True)
            sql = (
                f"SELECT size_bytes AS b FROM {q_project}.{q_schema}.`__TABLES__` "
                f"WHERE table_id = '{safe_table}'"
            )

        else:
            return None
        if source_connection is None:
            result = await execute_source_sql_scalar(
                conn_obj, sql, tenant_session=tenant_session,
            )
        else:
            row = await source_connection.fetch_one(sql)
            result = next(iter(row.values())) if row else None
        return int(result) if result is not None else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Persistent connection for batch operations (stats probes, multi-query)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Bulk insert for cross-database aggregate materialization
# ---------------------------------------------------------------------------

_PG_TEXT_TYPES = frozenset({"TEXT", "VARCHAR", "CHAR", "CHARACTER VARYING"})


def _is_pg_timestamp_without_timezone(pg_type: str | None) -> bool:
    """Return whether *pg_type* is a PostgreSQL naive timestamp type.

    Cross-database materialisation binds source rows through ``asyncpg`` after
    creating the target table from the rendered column definitions.  A source
    driver may return an aware ``datetime`` for an expression whose target
    definition is ``TIMESTAMP WITHOUT TIME ZONE``; asyncpg rejects that pair
    instead of silently dropping the offset.  Keep this classification narrow
    so DATE, TIME, and TIMESTAMPTZ values retain their existing binding rules.
    """
    if not pg_type:
        return False
    token = " ".join(pg_type.upper().replace("(", " (").split())
    if "WITH TIME ZONE" in token:
        return False
    return (
        token == "TIMESTAMP"
        or token.startswith("TIMESTAMP (")
        or token.startswith("TIMESTAMP WITHOUT TIME ZONE")
    )


def _coerce_for_pg(value: Any, pg_type: str | None) -> Any:
    if value is None:
        return None
    if pg_type and pg_type.upper() in _PG_TEXT_TYPES:
        return str(value)
    if isinstance(value, datetime) and _is_pg_timestamp_without_timezone(pg_type):
        # TIMESTAMP WITHOUT TIME ZONE represents a wall-clock value.  Source
        # rows carrying an offset must first be interpreted in UTC, then have
        # the tzinfo removed for asyncpg's naive-timestamp encoder.  This is
        # deliberately not ``replace(tzinfo=None)``: doing that would preserve
        # the source wall clock and shift the stored instant.
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


async def _bulk_insert_pg(
    conn_obj: Any,
    schema: str,
    table: str,
    columns: list[str],
    rows: list[dict],
    batch_size: int,
    *,
    tenant_session: Any = None,
    column_types: list[tuple[str, str]] | None = None,
    tenant_slug: str | None = None,
) -> int:
    from shared.source_pool import SourceTLS, acquire_source_connection
    creds = _decrypt(conn_obj.encrypted_credentials)
    config = conn_obj.config or {}
    host, port, database = await _resolve_source_db_endpoint_scoped(
        creds, config,
        tenant_session=tenant_session,
        project_id=getattr(conn_obj, "project_id", None),
        connection=conn_obj,
    )
    user = creds.get("user") or creds.get("username", "")
    password = creds.get("password", "")
    scope = _pool_scope(conn_obj, tenant_slug=tenant_slug, tenant_session=tenant_session)
    # Bug-8041: a bulk materialisation load can legitimately exceed the
    # interactive query timeout, so override the pool's query-scoped bound.
    ddl_timeout = _get_ddl_timeout()
    server_ms, client_timeout = _ddl_pg_timeouts()
    from shared.connector_qualify import quote_identifier, quote_table_ref
    total = 0
    placeholders = ", ".join(f"${i+1}" for i in range(len(columns)))
    # F-014-11: quote via connector_qualify (escapes embedded quotes) rather
    # than hand-rolled f'"{c}"'.
    col_names = ", ".join(quote_identifier("postgresql", c) for c in columns)
    qualified = quote_table_ref("postgresql", f"{schema}.{table}")
    insert_sql = f'INSERT INTO {qualified} ({col_names}) VALUES ({placeholders})'

    type_by_col: dict[str, str] = {}
    if column_types:
        type_by_col = {name: typ for name, typ in column_types}

    # Bug-8416: one checkout per executemany batch. A large logical load may
    # span many healthy batches; pool-age retirement must observe progress at
    # each release instead of terminating the checkout halfway through.
    connector = await resolve_connector_type(conn_obj)
    tls = SourceTLS.from_connection(config, creds)
    for offset in range(0, len(rows), batch_size):
        batch = rows[offset:offset + batch_size]
        if type_by_col:
            records = [
                tuple(_coerce_for_pg(row.get(c), type_by_col.get(c)) for c in columns)
                for row in batch
            ]
        else:
            records = [tuple(row.get(c) for c in columns) for row in batch]
        async with acquire_source_connection(
            scope, host, port, database, user, password, tls, expected_connector=connector,
        ) as conn:
            await conn.execute(f"SET statement_timeout = {server_ms}")
            await _apply_session_time_zone(conn, conn_obj)
            try:
                async with _admit_source_statement():
                    # Prepared without the connection's statement cache: a
                    # staging column widened by an earlier batch, or a staging
                    # table recreated with other types, must not bind this
                    # batch with the parameter types of an older prepare.
                    statement = await conn.prepare(insert_sql, timeout=client_timeout)
                    await statement.executemany(records, timeout=client_timeout)
            except Exception as exc:
                if isinstance(exc, asyncio.TimeoutError) or (
                    "canceling statement due to statement timeout" in str(exc)
                ):
                    raise QueryTimeoutError(
                        f"Bulk load exceeded {ddl_timeout}s timeout "
                        "(SOURCE_DDL_TIMEOUT_SECONDS)."
                    ) from exc
                raise
        total += len(batch)
    return total


# BigQuery's JSON insert endpoint rejects request bodies at 10 MiB. Keep a
# conservative margin for the request envelope added by the client library;
# these are protocol limits, not business-configurable batch settings.
_BQ_INSERT_REQUEST_LIMIT_BYTES = 10 * 1024 * 1024
_BQ_INSERT_SAFE_LIMIT_BYTES = _BQ_INSERT_REQUEST_LIMIT_BYTES - 1 * 1024 * 1024
_BQ_INT64_MIN = -(2**63)
_BQ_INT64_MAX = 2**63 - 1


def _bq_type_name(type_definition: str | None) -> str | None:
    if not type_definition:
        return None
    return type_definition.strip().upper().split("(", 1)[0].split("<", 1)[0].strip()


def _bq_decimal_text(value: Any, type_name: str, column: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, str)):
        raise ValueError(
            f"BigQuery column {column!r} ({type_name}) requires an exact Decimal, "
            f"integer, or decimal string; got {type(value).__name__}"
        )
    try:
        decimal_value = value if isinstance(value, Decimal) else Decimal(str(value))
    except Exception as exc:
        raise ValueError(
            f"BigQuery column {column!r} ({type_name}) has an invalid decimal value"
        ) from exc
    if not decimal_value.is_finite():
        raise ValueError(
            f"BigQuery column {column!r} ({type_name}) does not accept NaN or infinity"
        )

    # NUMERIC is precision 38/scale 9; BIGNUMERIC is precision 76/scale 38.
    # Checking the integer and fractional portions before network I/O gives a
    # stable product error instead of a connector-specific insert failure.
    if type_name == "NUMERIC":
        max_integer_digits, max_fractional_digits = 29, 9
    else:
        max_integer_digits, max_fractional_digits = 38, 38
    _, _, exponent = decimal_value.as_tuple()
    fractional_digits = max(-exponent, 0)
    integer_digits = max(decimal_value.copy_abs().adjusted() + 1, 0)
    if integer_digits > max_integer_digits or fractional_digits > max_fractional_digits:
        raise ValueError(
            f"BigQuery column {column!r} ({type_name}) value is outside the "
            f"supported precision/scale ({max_integer_digits} integer digits, "
            f"{max_fractional_digits} fractional digits)"
        )
    return format(decimal_value, "f")


def _bq_json_value(value: Any, target_type: str | None, column: str) -> Any:
    """Convert one source-driver value to a BigQuery JSON insert value.

    The target DDL is authoritative.  When it is unavailable (direct legacy
    callers), the fallback still converts common asyncpg-native values rather
    than handing non-JSON objects to ``insert_rows_json``.
    """
    if value is None:
        return None

    type_name = _bq_type_name(target_type)
    if type_name in {"NUMERIC", "DECIMAL"}:
        return _bq_decimal_text(value, "NUMERIC", column)
    if type_name == "BIGNUMERIC":
        return _bq_decimal_text(value, "BIGNUMERIC", column)
    if type_name in {"INT64", "INTEGER"}:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(
                f"BigQuery column {column!r} (INT64) requires an integer, "
                f"got {type(value).__name__}"
            )
        if not _BQ_INT64_MIN <= value <= _BQ_INT64_MAX:
            raise ValueError(f"BigQuery column {column!r} (INT64) is out of range")
        return value
    if type_name in {"FLOAT64", "FLOAT", "DOUBLE"}:
        if isinstance(value, bool):
            raise ValueError(f"BigQuery column {column!r} (FLOAT64) rejects boolean values")
        try:
            converted = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                f"BigQuery column {column!r} (FLOAT64) requires a numeric value"
            ) from exc
        if not math.isfinite(converted):
            raise ValueError(
                f"BigQuery column {column!r} (FLOAT64) does not accept NaN or infinity"
            )
        return converted
    if type_name in {"BOOL", "BOOLEAN"}:
        if not isinstance(value, bool):
            raise ValueError(
                f"BigQuery column {column!r} (BOOL) requires a boolean, "
                f"got {type(value).__name__}"
            )
        return value
    if type_name == "DATE":
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, str):
            return value
        raise ValueError(f"BigQuery column {column!r} (DATE) requires a date value")
    if type_name == "DATETIME":
        if isinstance(value, datetime):
            if value.tzinfo is not None:
                value = value.astimezone(timezone.utc).replace(tzinfo=None)
            return value.isoformat(sep=" ", timespec="microseconds")
        if isinstance(value, str):
            return value
        raise ValueError(
            f"BigQuery column {column!r} (DATETIME) requires a datetime value"
        )
    if type_name == "TIMESTAMP":
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc).isoformat(
                sep=" ", timespec="microseconds"
            ).replace("+00:00", "Z")
        if isinstance(value, str):
            return value
        raise ValueError(
            f"BigQuery column {column!r} (TIMESTAMP) requires a datetime value"
        )
    if type_name == "TIME":
        if isinstance(value, datetime_time):
            if value.tzinfo is not None:
                raise ValueError(
                    f"BigQuery column {column!r} (TIME) rejects timezone-aware values"
                )
            return value.isoformat(timespec="microseconds")
        if isinstance(value, str):
            return value
        raise ValueError(f"BigQuery column {column!r} (TIME) requires a time value")
    if type_name == "BYTES":
        if isinstance(value, (bytes, bytearray, memoryview)):
            return b64encode(bytes(value)).decode("ascii")
        if isinstance(value, str):
            return value
        raise ValueError(f"BigQuery column {column!r} (BYTES) requires bytes or base64 text")
    if type_name in {"STRING", "GEOGRAPHY"}:
        return str(value)
    if type_name in {"JSON", "RECORD", "STRUCT", "ARRAY"}:
        # Nested source values are uncommon for aggregate materialisation, but
        # recursively normalise them when the target explicitly permits them.
        if isinstance(value, dict):
            return {str(k): _bq_json_value(v, None, f"{column}.{k}") for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_bq_json_value(item, None, column) for item in value]

    if isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"BigQuery column {column!r} does not accept NaN or infinity")
        return value
    if isinstance(value, Decimal):
        return _bq_decimal_text(value, "NUMERIC", column)
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="microseconds")
    if isinstance(value, (date, datetime_time)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return b64encode(bytes(value)).decode("ascii")
    if isinstance(value, dict):
        return {str(k): _bq_json_value(v, None, f"{column}.{k}") for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_bq_json_value(item, None, column) for item in value]
    raise ValueError(
        f"BigQuery column {column!r} has unsupported non-JSON value "
        f"{type(value).__name__}"
    )


def _bq_json_row(
    row: dict[str, Any], columns: list[str], type_by_col: dict[str, str]
) -> tuple[dict[str, Any], int]:
    converted = {
        column: _bq_json_value(row.get(column), type_by_col.get(column), column)
        for column in columns
    }
    encoded = json.dumps(
        converted, ensure_ascii=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return converted, len(encoded)


_BQ_INSERT_REQUEST_PREFIX_BYTES = len(b'{"rows": [')
_BQ_INSERT_REQUEST_SUFFIX_BYTES = len(b"]}")
_BQ_INSERT_REQUEST_SEPARATOR_BYTES = len(b", ")
_BQ_INSERT_EMPTY_REQUEST_BYTES = (
    _BQ_INSERT_REQUEST_PREFIX_BYTES + _BQ_INSERT_REQUEST_SUFFIX_BYTES
)


def _bq_insert_id(load_id: str, table_ref: str, source_row_index: int) -> str:
    """Return a stable insertAll ID for one row in one logical load.

    The logical-load namespace prevents separate refreshes from being
    de-duplicated as the same BigQuery rows. The absolute source-row index
    keeps IDs stable when one load is split differently after a retry. A digest
    also keeps the ID within BigQuery's insert-ID size budget regardless of
    identifier lengths.
    """
    if source_row_index < 0:
        raise ValueError("BigQuery source row index cannot be negative")
    identity = f"{load_id}\x00{table_ref}\x00{source_row_index}".encode("utf-8")
    return hashlib.sha256(identity).hexdigest()


def _bq_insert_entry_bytes(json_row: dict[str, Any], insert_id: str) -> int:
    """Measure one entry using the JSON serializer used by the pinned client."""
    return len(
        json.dumps(
            {"json": json_row, "insertId": insert_id}, ensure_ascii=True
        ).encode("utf-8")
    )


def _bq_insert_request_bytes(total_entry_bytes: int, entry_count: int) -> int:
    """Measure the complete ``insertAll`` JSON request envelope.

    ``google.cloud._http.JSONConnection.api_request`` serializes the request
    dictionary with ``json.dumps``' default separators. Keep the prefix,
    suffix, and separator accounting explicit so the production splitter does
    not repeatedly serialize an ever-growing batch.
    """
    if entry_count < 0:
        raise ValueError("BigQuery insertAll entry count cannot be negative")
    if entry_count == 0:
        return _BQ_INSERT_EMPTY_REQUEST_BYTES
    return (
        _BQ_INSERT_REQUEST_PREFIX_BYTES
        + total_entry_bytes
        + _BQ_INSERT_REQUEST_SEPARATOR_BYTES * (entry_count - 1)
        + _BQ_INSERT_REQUEST_SUFFIX_BYTES
    )


async def _bulk_insert_bq(
    conn_obj: Any,
    schema: str,
    table: str,
    columns: list[str],
    rows: list[dict],
    batch_size: int,
    target_project: str | None = None,
    *,
    column_types: list[tuple[str, str]] | None = None,
    source_row_offset: int = 0,
    load_id: str | None = None,
) -> int:
    if isinstance(source_row_offset, bool) or not isinstance(source_row_offset, int):
        raise ValueError("BigQuery source row offset must be a non-negative integer")
    if source_row_offset < 0:
        raise ValueError("BigQuery source row offset must be a non-negative integer")
    if load_id is not None and (not isinstance(load_id, str) or not load_id):
        raise ValueError("BigQuery load ID must be a non-empty string")
    load_namespace = load_id or uuid4().hex
    stop = threading.Event()
    holder: dict = {}
    admit = _worker_statement_admission()

    def close_native() -> None:
        client = holder.pop("client", None)
        if client is not None:
            client.close()

    def _run() -> int:
        from google.cloud.bigquery.retry import DEFAULT_RETRY

        client = _build_bq_client(conn_obj, target_project=target_project)
        project_id = target_project or client.project
        holder["client"] = client
        try:
            if stop.is_set():
                return 0
            table_ref = (
                f"{project_id}.{schema}.{table}"
                if project_id
                else f"{schema}.{table}"
            )
            ddl_timeout = _get_ddl_timeout()
            deadline = time.monotonic() + ddl_timeout if ddl_timeout > 0 else None
            type_by_col = {name: typ for name, typ in (column_types or [])}
            total = 0
            batch_rows: list[dict[str, Any]] = []
            batch_row_ids: list[str] = []
            batch_entry_bytes = 0
            batch_start = 0

            def _send_batch(start: int) -> int:
                if stop.is_set() or not batch_rows:
                    return 0
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise QueryTimeoutError(
                            "BigQuery bulk load exceeded the single materialisation "
                            "deadline (SOURCE_DDL_TIMEOUT_SECONDS)."
                        )
                    request_kwargs: dict[str, Any] = {
                        "timeout": remaining,
                        "retry": DEFAULT_RETRY.with_timeout(remaining),
                    }
                else:
                    request_kwargs = {}
                with admit():
                    if stop.is_set():
                        return 0
                    errors = client.insert_rows_json(
                        table_ref,
                        batch_rows,
                        row_ids=batch_row_ids,
                        **request_kwargs,
                    )
                if errors:
                    # BigQuery reports indexes relative to this request. Map
                    # them back to the source batch before exposing an error so
                    # callers can identify the failing source row.
                    mapped_errors = []
                    for error in errors[:3]:
                        if isinstance(error, dict) and isinstance(error.get("index"), int):
                            error = dict(error)
                            error["index"] += source_row_offset + start
                        mapped_errors.append(error)
                    raise RuntimeError(f"BigQuery insert errors: {mapped_errors}")
                return len(batch_rows)

            for offset, row in enumerate(rows):
                if stop.is_set():
                    break
                json_row, _row_bytes = _bq_json_row(row, columns, type_by_col)
                insert_id = _bq_insert_id(
                    load_namespace, table_ref, source_row_offset + offset
                )
                entry_bytes = _bq_insert_entry_bytes(json_row, insert_id)
                candidate_entry_count = len(batch_rows) + 1
                candidate_entry_bytes = batch_entry_bytes + entry_bytes
                candidate_bytes = _bq_insert_request_bytes(
                    candidate_entry_bytes, candidate_entry_count
                )
                if batch_rows and (
                    len(batch_rows) >= batch_size
                    or candidate_bytes > _BQ_INSERT_SAFE_LIMIT_BYTES
                ):
                    total += _send_batch(batch_start)
                    batch_rows = []
                    batch_row_ids = []
                    batch_entry_bytes = 0
                    batch_start = offset
                    candidate_entry_count = 1
                    candidate_entry_bytes = entry_bytes
                    candidate_bytes = _bq_insert_request_bytes(
                        candidate_entry_bytes, candidate_entry_count
                    )
                if candidate_bytes > _BQ_INSERT_SAFE_LIMIT_BYTES:
                    raise ValueError(
                        f"BigQuery row {source_row_offset + offset} exceeds the safe "
                        "insertAll request limit "
                        f"({_BQ_INSERT_SAFE_LIMIT_BYTES} bytes)"
                    )
                batch_rows.append(json_row)
                batch_row_ids.append(insert_id)
                batch_entry_bytes = candidate_entry_bytes

            total += _send_batch(batch_start)
            return total
        finally:
            close_native()

    # Bug-9649 keeps the existing bounded streaming transfer. BigQuery makes
    # acknowledged rows immediately queryable, but may prohibit copy/rename for
    # days while its streaming buffer drains. The BigQuery swap therefore uses
    # a query replacement below rather than turning every application batch
    # into a quota-consuming load job.
    return await _run_ddl_bounded(_run, "BigQuery bulk load", stop=stop, cancel=close_native)


async def _bulk_insert_spark(
    conn_obj: Any,
    schema: str,
    table: str,
    columns: list[str],
    rows: list[dict],
    batch_size: int,
    *,
    connector: str = "hadoop_spark",
    connect: Any = None,
    label: str = "Spark/Hive bulk load",
) -> int:
    stop = threading.Event()
    admit = _worker_statement_admission()

    def _work(conn: Any) -> int:
        cursor = conn.cursor()
        from shared.connector_qualify import quote_identifier
        col_names = ", ".join(quote_identifier(connector, c) for c in columns)
        total = 0
        for offset in range(0, len(rows), batch_size):
            if stop.is_set():
                break
            batch = rows[offset:offset + batch_size]
            values_list = [
                "(" + ", ".join(_spark_sql_literal(row.get(c), connector) for c in columns) + ")"
                for row in batch
            ]
            from shared.connector_qualify import quote_table_ref
            qualified_table = quote_table_ref(connector, f"{schema}.{table}")
            insert_sql = (
                f"INSERT INTO {qualified_table} ({col_names}) VALUES "
                + ", ".join(values_list)
            )
            with admit():
                if stop.is_set():
                    break
                cursor.execute(insert_sql)
            total += len(batch)
        cursor.close()
        return total

    return await _spark_run_with_teardown(
        conn_obj, _work, _ddl_client_timeout(), label, stop=stop, connect=connect,
    )


async def _bulk_insert_databricks(
    conn_obj: Any, schema: str, table: str, columns: list[str], rows: list[dict], batch_size: int,
) -> int:
    return await _bulk_insert_spark(
        conn_obj, schema, table, columns, rows, batch_size,
        connector="databricks", connect=_databricks_connect, label="Databricks bulk load",
    )


async def _bulk_insert_snowflake(
    conn_obj: Any,
    schema: str,
    table: str,
    columns: list[str],
    rows: list[dict],
    batch_size: int,
) -> int:
    stop = threading.Event()
    handle = _NativeHandle(_stop_snowflake_statements)
    admit = _worker_statement_admission()

    def _run() -> int:
        creds = _decrypt(conn_obj.encrypted_credentials)
        config = conn_obj.config or {}
        # Bug-7159: bulk insert is a batch operation; keep_alive prevents
        # session expiry during long-running multi-batch inserts.
        conn = _open_snowflake(creds, config, keep_alive=True)
        handle.hold(conn)
        try:
            if stop.is_set():
                return 0
            from shared.connector_qualify import quote_identifier, quote_table_ref
            cursor = conn.cursor()
            # F-014-11: quote via connector_qualify (escapes embedded quotes).
            col_names = ", ".join(quote_identifier("snowflake", c) for c in columns)
            qualified = quote_table_ref("snowflake", f"{schema}.{table}")
            placeholders = ", ".join(["%s"] * len(columns))
            insert_sql = f'INSERT INTO {qualified} ({col_names}) VALUES ({placeholders})'
            total = 0
            for offset in range(0, len(rows), batch_size):
                if stop.is_set():
                    break
                batch = rows[offset:offset + batch_size]
                records = [tuple(row.get(c) for c in columns) for row in batch]
                with admit():
                    if stop.is_set():
                        break
                    cursor.executemany(insert_sql, records)
                total += len(batch)
            cursor.close()
            return total
        finally:
            handle.close()

    return await _run_ddl_bounded(_run, "Snowflake bulk load", stop=stop, cancel=handle.interrupt)


async def _bulk_insert_sqlserver(
    conn_obj: Any,
    schema: str,
    table: str,
    columns: list[str],
    rows: list[dict],
    batch_size: int,
) -> int:
    from shared.connector_qualify import quote_identifier, quote_table_ref

    creds = _decrypt(conn_obj.encrypted_credentials)
    config = conn_obj.config or {}
    dsn = _build_sqlserver_dsn(creds, config)
    conn = await _connect_sqlserver(dsn)
    cursor = None
    async with _source_cleanup_boundary(
        lambda: _close_sqlserver(conn, cursor), "SQL Server close", success_is_final=True,
    ):
        _bt = _ddl_client_timeout()  # Bug-8041: bound cursor and each batch by the DDL deadline
        cursor = await _acquire_sqlserver_cursor(conn, _bt, "SQL Server bulk cursor")
        sc = SourceConnection(cursor, "sqlserver")
        col_names = ", ".join(quote_identifier("sqlserver", c) for c in columns)
        qualified_table = quote_table_ref("sqlserver", f"{schema}.{table}")
        placeholders = ", ".join(["?"] * len(columns))
        insert_sql = f"INSERT INTO {qualified_table} ({col_names}) VALUES ({placeholders})"
        total = 0
        for i in range(0, len(rows), batch_size):
            batch = rows[i:i + batch_size]
            records = [tuple(row.get(c) for c in columns) for row in batch]
            async with _admit_source_statement():
                await sc._aioodbc_run(
                    cursor.executemany(insert_sql, records), _bt, "SQL Server bulk load",
                )
            total += len(batch)
        await _commit_sqlserver(conn)
        return total


_BULK_INSERT_DISPATCH = {
    "postgresql": _bulk_insert_pg,
    "bigquery": _bulk_insert_bq,
    "hadoop_spark": _bulk_insert_spark,
    "databricks": _bulk_insert_databricks,
    "redshift": _bulk_insert_pg,
    "snowflake": _bulk_insert_snowflake,
    "sqlserver": _bulk_insert_sqlserver,
}


_ENSURE_SCHEMA_SQLGLOT: dict[str, str] = {
    connector: dialect for connector, dialect in CONNECTOR_TO_SQLGLOT_DIALECT.items()
    if connector != "sqlserver"  # SQL Server uses its dynamic-schema statement below.
}


async def ensure_target_schema(
    conn_obj: Any,
    schema: str,
    *,
    tenant_session: Any = None,
) -> None:
    """Ensure the target schema/dataset exists, creating it if not.

    Connector-agnostic: writes canonical PostgreSQL DDL and transpiles
    to the target dialect via sqlglot. SQL Server requires dynamic SQL
    due to lack of IF NOT EXISTS support.
    """
    # Bug-9036: a preview must not create a schema on the customer's target.
    # Guarded here, not only at ``execute_source_ddl``, because this writer does
    # not route through it — a DDL-only backstop would be structurally blind to
    # exactly this shape.
    refuse_under_dry_run("create the target schema")
    if not schema:
        return

    import sqlglot

    connector = normalize_connection_type(
        (conn_obj.connection_type or "").lower()
    )

    if connector == "sqlserver":
        # F-01: SQL Server DDL exemption — bracket-quoted identifiers and
        # dynamic SQL are inherently connector-specific. sqlglot cannot
        # transpile IF NOT EXISTS ... EXEC(...) patterns.
        from shared.connector_qualify import quote_identifier, quote_literal

        quoted_name = quote_literal("sqlserver", schema)
        create = quote_literal("sqlserver", f"CREATE SCHEMA {quote_identifier('sqlserver', schema)}")
        sql = (
            f"IF NOT EXISTS (SELECT 1 FROM sys.schemas WHERE name = N{quoted_name}) "
            f"EXEC(N{create})"
        )
        ddl = f"EXEC sp_executesql N{quote_literal('sqlserver', sql)}"
    else:
        target = _ENSURE_SCHEMA_SQLGLOT.get(connector)
        if target is None:
            raise ValueError(f"ensure_target_schema: unsupported connector {connector!r}")
        # F-014-11: quote the schema identifier via connector_qualify (PostgreSQL
        # quoting, embedded-quote safe) before transpiling to the target dialect.
        from shared.connector_qualify import quote_identifier
        pg_ddl = f'CREATE SCHEMA IF NOT EXISTS {quote_identifier("postgresql", schema)}'
        ddl = sqlglot.transpile(pg_ddl, read="postgres", write=target)[0]

    await execute_source_ddl(conn_obj, ddl, tenant_session=tenant_session)


async def bulk_insert_batched(
    conn_obj: Any,
    schema: str,
    table: str,
    columns: list[str],
    rows: list[dict],
    batch_size: int = 20_000,
    *,
    tenant_session: Any = None,
    column_types: list[tuple[str, str]] | None = None,
    target_project: str | None = None,
    tenant_slug: str | None = None,
    source_row_offset: int = 0,
    load_id: str | None = None,
) -> int:
    """Insert rows into a target table in batches.

    Used by the cross-database aggregate materialization path.
    Returns total rows inserted.

    Bug-9036: a preview must not insert rows. This is the writer the
    cross-database build uses INSTEAD of a CTAS, so a DDL-only fence would let a
    cross-database materialisation through untouched.
    """
    refuse_under_dry_run("insert rows into a target table")
    if not rows:
        return 0

    _guard_unconfigured(conn_obj)
    tenant_slug = _source_write_tenant(tenant_slug, tenant_session)
    # Bug-13236: no read-only metadata transaction waits on the source.
    await release_read_only_transaction(tenant_session)
    _audit_log(
        "bulk_insert_batched", f"INSERT INTO {schema}.{table} ({len(rows)} rows)",
        context=_audit_context(conn_obj, "aggregate_materialise", tenant_slug=tenant_slug),
    )
    connector = normalize_connection_type(
        (conn_obj.connection_type or "").lower()
    )
    executor = _BULK_INSERT_DISPATCH.get(connector)
    if executor is None:
        raise ValueError(f"Unsupported connector type for bulk insert: {connector!r}")

    admission_scope = _source_statement_tenant.set(tenant_slug)
    try:
        if connector in ("postgresql", "redshift"):
            return await executor(
                conn_obj, schema, table, columns, rows, batch_size,
                tenant_session=tenant_session,
                column_types=column_types,
                tenant_slug=tenant_slug,
            )
        if connector == "bigquery":
            return await executor(
                conn_obj, schema, table, columns, rows, batch_size,
                target_project=target_project,
                column_types=column_types,
                source_row_offset=source_row_offset,
                load_id=load_id,
            )
        return await executor(conn_obj, schema, table, columns, rows, batch_size)
    finally:
        _source_statement_tenant.reset(admission_scope)


async def _staging_swap(
    sc, connector: str, schema: str, table: str,
    staging_table: str, backup_table: str,
    staging_ref: str, live_ref: str, backup_ref: str,
    quote_identifier_fn,
) -> None:
    """Connector-specific staging finalisation.

    Non-transactional rename failures are uncertain writes: stop immediately
    and leave live/staging/backup objects for explicit reconciliation.
    """
    from shared.semantic.materialization_plan import (
        MaterializationPlan,
        render_materialization_plan,
        render_materialization_statement,
    )

    def render(sql: str) -> str:
        return render_materialization_statement(sql, target_connector=connector)

    if connector == "bigquery":
        # Bug-9649: acknowledged REST streaming rows are immediately queryable,
        # but BigQuery can prohibit copy/rename for days while the streaming
        # buffer drains. A single query job atomically replaces the live table
        # from the validated staging snapshot. If it fails, BigQuery leaves the
        # old live table intact; no DROP or RENAME precedes the replacement.
        replacement = render_materialization_plan(
            MaterializationPlan(
                drop_sql=None,
                create_sql=f"CREATE TABLE {live_ref} AS SELECT * FROM {staging_ref}",
            ),
            target_connector=connector,
        )
        await sc.execute(replacement.statements[0])
        try:
            await sc.execute(render(f"DROP TABLE IF EXISTS {staging_ref}"))
        except BaseException as exc:
            raise WriteOutcomeUnknownError(
                "BigQuery staging swap committed, but staging cleanup is "
                "unconfirmed. Reconcile live and staging tables before retrying."
            ) from exc
    elif connector in ("hadoop_spark", "databricks", "snowflake"):
        # Spark/Hive/Databricks/Snowflake: ALTER TABLE ... RENAME TO requires fully qualified name.
        show_scope = (
            f"SHOW TABLES IN SCHEMA {quote_identifier_fn(connector, schema)}"
            if connector == "snowflake"
            else f"SHOW TABLES IN {quote_identifier_fn(connector, schema)}"
        )
        rows = await sc.fetch(show_scope)
        table_names: list[str] = []
        for row in rows:
            by_lower_name = {str(key).lower(): value for key, value in row.items()}
            name = next(
                (by_lower_name[key] for key in ("tablename", "table_name", "tab_name", "name")
                 if by_lower_name.get(key) is not None),
                None,
            )
            if not isinstance(name, str) or not name:
                raise RuntimeError(
                    f"{connector} table metadata did not identify every table name"
                )
            table_names.append(name)

        def table_present(expected: str) -> bool:
            matches = [name for name in table_names if name.casefold() == expected.casefold()]
            if len(matches) > 1:
                raise RuntimeError(
                    f"{connector} metadata returned ambiguous matches for {expected!r}"
                )
            if matches and matches[0] != expected:
                raise RuntimeError(
                    f"{connector} metadata returned case-ambiguous table "
                    f"{matches[0]!r} for {expected!r}"
                )
            return bool(matches)

        live_existed = table_present(table)
        staging_exists = table_present(staging_table)
        backup_exists = table_present(backup_table)
        if backup_exists:
            raise WriteOutcomeUnknownError(
                f"{connector} staging swap found an existing backup table; "
                "reconcile live, staging, and backup state before retrying."
            )
        if not staging_exists:
            raise RuntimeError(
                f"{connector} staging table {staging_table!r} is absent; "
                "the live table was not changed."
            )

        async def rename(sql: str, action: str) -> None:
            try:
                await sc.execute(sql)
            except BaseException as exc:
                raise WriteOutcomeUnknownError(
                    f"{connector} {action} outcome is unknown. Reconcile live, "
                    "staging, and backup tables before retrying the refresh."
                ) from exc

        if live_existed:
            await rename(
                render(f"ALTER TABLE {live_ref} RENAME TO {backup_ref}"),
                "live-to-backup rename",
            )
        await rename(
            render(f"ALTER TABLE {staging_ref} RENAME TO {live_ref}"),
            "staging-to-live rename",
        )
        if live_existed:
            try:
                await sc.execute(render(f"DROP TABLE IF EXISTS {backup_ref}"))
            except BaseException as exc:
                raise WriteOutcomeUnknownError(
                    f"{connector} backup cleanup outcome is unknown after the "
                    "new live table was promoted; reconcile before retrying."
                ) from exc
    elif connector in ("postgresql", "redshift"):
        # Bug-8040 hardening (opus5 F1): run the live/backup RENAME swap in ONE
        # transaction so PostgreSQL/Redshift roll it back atomically if the pooled
        # connection is force-terminated (or any statement fails) mid-swap — the
        # previous manual-rollback sequence left the live table renamed to backup
        # with no live table when the connection died between the two RENAMEs.
        drop_backup = render(f"DROP TABLE IF EXISTS {backup_ref}")
        await sc.execute(drop_backup)
        live_exists = await sc.fetch_one(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = $1 AND table_name = $2",
            schema, table,
        )
        async with sc.transaction():
            if live_exists:
                await sc.execute(render(
                    f"ALTER TABLE {live_ref} RENAME TO {quote_identifier_fn('postgresql', backup_table)}"
                ))
            await sc.execute(render(
                f"ALTER TABLE {staging_ref} RENAME TO {quote_identifier_fn('postgresql', table)}"
            ))
        # The transaction already committed. A later cleanup failure must not
        # tell lifecycle callers that the old live generation is still intact.
        if live_exists:
            try:
                await sc.execute(drop_backup)
            except BaseException as exc:
                raise WriteOutcomeUnknownError(
                    f"{connector} staging swap committed, but backup cleanup is "
                    "unconfirmed. Reconcile live, staging, and backup tables "
                    "before retrying the refresh."
                ) from exc
    elif connector == "sqlserver":
        # F-02: SQL Server staging swap exemption — sp_rename requires string
        # literal arguments, not bracket-quoted identifiers. This is inherently
        # connector-specific DDL that cannot be transpiled via sqlglot.
        def _sq(name: str) -> str:
            """Escape a name for use inside a sp_rename string literal."""
            return name.replace("'", "''")

        state_rows = await sc.fetch(
            "SELECT TABLE_NAME AS table_name FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA = ? AND TABLE_NAME IN (?, ?, ?)",
            schema, table, staging_table, backup_table,
        )
        state_names = []
        for row in state_rows:
            by_lower_name = {str(key).lower(): value for key, value in row.items()}
            name = by_lower_name.get("table_name")
            if not isinstance(name, str) or not name:
                raise RuntimeError("SQL Server table metadata did not identify every table name")
            state_names.append(name)

        def sqlserver_table_present(expected: str) -> bool:
            matches = [name for name in state_names if name.casefold() == expected.casefold()]
            if len(matches) > 1 or (matches and matches[0] != expected):
                raise RuntimeError(
                    f"SQL Server metadata returned ambiguous matches for {expected!r}"
                )
            return bool(matches)

        live_exists = sqlserver_table_present(table)
        staging_exists = sqlserver_table_present(staging_table)
        if sqlserver_table_present(backup_table):
            raise WriteOutcomeUnknownError(
                "SQL Server staging swap found an existing backup table; "
                "reconcile live, staging, and backup state before retrying."
            )
        if not staging_exists:
            raise RuntimeError(
                f"SQL Server staging table {staging_table!r} is absent; "
                "the live table was not changed."
            )

        async def rename_sqlserver(sql: str, action: str) -> None:
            try:
                await sc.execute(sql)
            except BaseException as exc:
                raise WriteOutcomeUnknownError(
                    f"SQL Server {action} outcome is unknown. Reconcile live, "
                    "staging, and backup tables before retrying the refresh."
                ) from exc

        if live_exists:
            await rename_sqlserver(
                f"EXEC sp_rename '{_sq(schema)}.{_sq(table)}', '{_sq(backup_table)}'",
                "live-to-backup rename",
            )
        await rename_sqlserver(
            f"EXEC sp_rename '{_sq(schema)}.{_sq(staging_table)}', '{_sq(table)}'",
            "staging-to-live rename",
        )
        if live_exists:
            try:
                await sc.execute(render(f"DROP TABLE IF EXISTS {backup_ref}"))
            except BaseException as exc:
                raise WriteOutcomeUnknownError(
                    "SQL Server backup cleanup outcome is unknown after the new "
                    "live table was promoted; reconcile before retrying."
                ) from exc
    else:
        raise ValueError(f"atomic_swap_table: unsupported connector {connector!r}")


async def refresh_table_atomic_swap(
    conn_obj: Any,
    schema: str,
    table: str,
    *,
    tenant_session: Any = None,
    tenant_slug: str | None = None,
    target_project: str | None = None,
) -> None:
    """Replace ``schema.table`` with its ``{table}__staging`` sibling after validation.

    Build-then-switch (Bug-3732 / Bug-8768 B8768-R1-01): the caller has already
    materialised the fresh rows into ``{table}__staging``. PostgreSQL/Redshift
    rename inside one transaction, while BigQuery uses one query replacement
    because streaming buffers prohibit rename. Non-transactional rename paths
    preserve unknown outcomes for reconciliation instead of guessing that a
    failed remote operation made no change. The staging table must already
    exist; this function does not create it and does not read the source.

    Bug-9036: a preview must not swap a live table.
    """
    refuse_under_dry_run("swap a materialised table into place")
    _guard_unconfigured(conn_obj)
    from shared.connector_qualify import quote_identifier

    connector = normalize_connection_type((conn_obj.connection_type or "").lower())
    staging_table = f"{table}__staging"
    backup_table = f"{table}__backup"

    def _build_ref(tbl: str) -> str:
        base = f"{quote_identifier('postgresql', schema)}.{quote_identifier('postgresql', tbl)}"
        if target_project and connector == "bigquery":
            return f"{quote_identifier('postgresql', target_project)}.{base}"
        return base

    tenant_slug = _effective_tenant_slug(tenant_slug, tenant_session)
    # Bug-13236: no read-only metadata transaction waits on the source.
    await release_read_only_transaction(tenant_session)
    _audit_log(
        "refresh_table_atomic_swap", f"swap staging->{schema}.{table}",
        context=_audit_context(conn_obj, "aggregate_materialise", tenant_slug=tenant_slug),
    )
    swap_completed = False
    try:
        async with open_source_connection(
            conn_obj, purpose="aggregate_materialise",
            tenant_session=tenant_session, tenant_slug=tenant_slug,
            transactional=True,
        ) as sc:
            await _staging_swap(
                sc, connector, schema, table,
                staging_table, backup_table,
                _build_ref(staging_table), _build_ref(table), _build_ref(backup_table),
                quote_identifier,
            )
            swap_completed = True
    except BaseException as exc:
        if swap_completed:
            # Bug-13072: release can fail after promotion was acknowledged.
            # Retain physical objects and refuse to restore an old build proof.
            raise WriteOutcomeUnknownError(
                "Table swap completed, but connection release failed. Reconcile "
                "live, staging, and backup tables before retrying the refresh."
            ) from exc
        raise


async def stream_to_staging_table(
    conn_obj: Any,
    schema: str,
    table: str,
    row_batches: AsyncIterator[list[dict]],
    batch_size: int = 20_000,
    *,
    col_defs: list[tuple[str, str]] | None = None,
    staging_statements: tuple[str, ...] | list[str] | None = None,
    infer_types_fn: Any = None,
    declared_types: dict[str, str] | None = None,
    tenant_slug: str | None = None,
    tenant_session: Any = None,
    target_project: str | None = None,
    load_id: str | None = None,
    validate_staging: Callable[[str], Awaitable[None]] | None = None,
) -> int:
    """Stream rows into a staging table and finalize it after validation.

    This keeps memory bounded (only one batch in memory at a time) and keeps
    the live table untouched during loading. A pre-swap failure cleans staging;
    a non-transactional rename with an unknown outcome leaves live/staging/
    backup state for explicit reconciliation instead of guessing or cleaning.
    Optional validation receives the staging table name before the swap.

    Lifecycle callers may supply ``staging_statements`` rendered by the shared
    materialisation-plan boundary. Those exact DROP/CREATE statements are
    executed instead of constructing local DDL here. If ``col_defs`` is None,
    types are inferred from the first batch using ``infer_types_fn``.
    The inferred PostgreSQL-canonical staging DDL is rendered after the batch
    arrives, or from the declared types if the source is empty.

    For BigQuery targets, pass ``target_project`` to use a project override
    different from the connection default.

    For BigQuery targets, ``load_id`` identifies one logical materialisation.
    All streamed source batches use that namespace, while a separate call
    without an explicit ID receives a new namespace.

    Returns total rows inserted.

    Bug-9036: a preview must not stream rows into a target.
    """
    refuse_under_dry_run("stream rows into a staging table")
    _guard_unconfigured(conn_obj)

    from shared.connector_qualify import quote_identifier
    from shared.semantic.materialization_plan import render_materialization_statement, supports
    from shared.staging_types import unproven_columns

    connector = normalize_connection_type(
        (conn_obj.connection_type or "").lower()
    )
    if load_id is not None and (not isinstance(load_id, str) or not load_id):
        raise ValueError("BigQuery load ID must be a non-empty string")
    load_namespace = load_id or uuid4().hex

    staging_table = f"{table}__staging"
    _inferring = col_defs is None and infer_types_fn is not None
    quoting_connector = "postgresql" if _inferring else connector

    def _build_ref(tbl: str) -> str:
        base = f"{quote_identifier(quoting_connector, schema)}.{quote_identifier(quoting_connector, tbl)}"
        if target_project and connector == "bigquery":
            return f"{quote_identifier(quoting_connector, target_project)}.{base}"
        return base

    staging_ref = _build_ref(staging_table)

    def _staging_statement(sql: str) -> str:
        if _inferring:
            return render_materialization_statement(sql, target_connector=connector)
        return sql

    tenant_slug = _effective_tenant_slug(tenant_slug, tenant_session)
    # Bug-13236: no read-only metadata transaction waits on the source.
    await release_read_only_transaction(tenant_session)
    _audit_log(
        "stream_to_staging_table", f"staging={schema}.{staging_table}",
        context=_audit_context(conn_obj, "aggregate_materialise", tenant_slug=tenant_slug),
    )

    async def _create_staging(defs: list[tuple[str, str]]) -> None:
        col_def_sql = ", ".join(
            f"{quote_identifier(quoting_connector, c)} {t}" for c, t in defs
        )
        drop = _staging_statement(f"DROP TABLE IF EXISTS {staging_ref}")
        create = _staging_statement(f"CREATE TABLE {staging_ref} ({col_def_sql})")
        async with open_source_connection(
            conn_obj, purpose="aggregate_materialise",
            tenant_session=tenant_session, tenant_slug=tenant_slug,
        ) as sc:
            await sc.execute(drop)
            await sc.execute(create)

    async def _widen_staging_columns(
        widened: list[tuple[int, str, str]],
    ) -> None:
        """Bug-7006: ALTER staging columns that a later batch widened.

        When types are value-inferred (``col_defs is None``), the staging table
        is created from the FIRST batch. A later batch can carry a wider value
        than the first batch implied (a Decimal after an int, a value beyond
        int64, a mixed number/text column). The inference is monotonic —
        ``infer_types_fn`` widens against the prior resolved types — so any
        change here is a widening, or the first real type of a column whose
        rows so far are all NULL. ALTER the physical column BEFORE the
        batch is inserted so it cannot truncate or overflow. Only reached
        on the inference path; ``col_defs`` (authoritative) callers never widen.
        """
        if not widened:
            return
        async with open_source_connection(
            conn_obj, purpose="aggregate_materialise",
            tenant_session=tenant_session, tenant_slug=tenant_slug,
        ) as sc:
            for _idx, cname, new_type in widened:
                q = quote_identifier(quoting_connector, cname)
                await sc.execute(_staging_statement(
                    f"ALTER TABLE {staging_ref} ALTER COLUMN {q} "
                    f"TYPE {new_type} USING {q}::{new_type}"
                ))

    total_rows = 0
    staging_created = False
    resolved_defs: list[tuple[str, str]] = col_defs or []
    # Bug-7006: value inference must widen monotonically across ALL batches, not
    # just the first. Only active when types are inferred (no authoritative
    # col_defs); the aggregate/scheduler callers pass col_defs and skip this.
    # Cross-batch re-widening additionally requires an inference fn that accepts
    # prior types (the pocket _infer_col_types 4-arg form); a 2-arg fn cannot
    # widen across batches, so it keeps its first-batch types. Detect arity once
    # here rather than catching TypeError per call (which could mask a real error
    # raised INSIDE the inference fn).
    _infer_supports_prior = False
    # Inferred columns typed TEXT only because no declared type or value has
    # been seen yet; a later value retypes them (all their rows are NULL).
    unproven: set[str] = set()
    if _inferring:
        try:
            import inspect as _inspect
            _sig = _inspect.signature(infer_types_fn)
            _infer_supports_prior = len(_sig.parameters) >= 4 or any(
                p.kind == _inspect.Parameter.VAR_POSITIONAL
                or p.kind == _inspect.Parameter.VAR_KEYWORD
                for p in _sig.parameters.values()
            )
        except (TypeError, ValueError):
            _infer_supports_prior = False

    try:
        if staging_statements is not None:
            if not col_defs:
                raise ValueError(
                    "rendered staging statements require authoritative column definitions"
                )
            staging_created = True
            await execute_source_ddl(
                conn_obj, list(staging_statements), tenant_session=tenant_session,
                tenant_slug=tenant_slug,
            )
        elif col_defs is not None:
            staging_created = True
            await _create_staging(col_defs)

        async for batch in row_batches:
            if not batch:
                continue

            if not staging_created:
                col_names = list(batch[0].keys())
                if infer_types_fn:
                    resolved_defs = (
                        infer_types_fn(batch, col_names, declared_types, None)
                        if _infer_supports_prior else infer_types_fn(batch, col_names)
                    )
                    if _infer_supports_prior:
                        unproven = unproven_columns(batch, col_names, declared_types)
                else:
                    resolved_defs = [(c, "TEXT") for c in col_names]
                staging_created = True
                await _create_staging(resolved_defs)
            elif _inferring and _infer_supports_prior:
                # Re-infer this batch, widening against the types already
                # resolved from earlier batches. Any column whose type widened
                # is ALTERed on the physical staging table before insert so the
                # wider value lands without truncation/overflow (Bug-7006). The
                # inference fn accepts prior types (arity checked above), so
                # widening is strictly monotonic — a real error inside it is NOT
                # swallowed (it propagates and aborts the load, cleaning staging).
                col_names = [c for c, _t in resolved_defs]
                new_defs = infer_types_fn(
                    batch, col_names, declared_types,
                    [(c, t) for c, t in resolved_defs if c not in unproven],
                )
                unproven &= unproven_columns(batch, col_names, declared_types)
                new_by_col = {c: t for c, t in new_defs}
                widened: list[tuple[int, str, str]] = []
                for _i, (cname, old_type) in enumerate(resolved_defs):
                    nt = new_by_col.get(cname, old_type)
                    if nt != old_type:
                        widened.append((_i, cname, nt))
                if widened:
                    if not supports(connector, "staging_type_widening"):
                        names = ", ".join(name for _, name, _ in widened)
                        raise ValueError(
                            f"{connector} staging cannot widen these columns after loading rows: {names}. "
                            "The copy needs compatible output types before loading."
                        )
                    await _widen_staging_columns(widened)
                    resolved_defs = [
                        (c, new_by_col.get(c, t)) for c, t in resolved_defs
                    ]

            col_names_for_insert = [c for c, _t in resolved_defs]
            inserted = await bulk_insert_batched(
                conn_obj, schema, staging_table, col_names_for_insert, batch,
                batch_size=batch_size, tenant_session=tenant_session,
                column_types=resolved_defs,
                target_project=target_project,
                tenant_slug=tenant_slug,
                source_row_offset=total_rows,
                load_id=load_id or load_namespace,
            )
            total_rows += inserted

        if not staging_created:
            if not declared_types:
                return 0
            # A successful empty source still replaces the previous generation.
            resolved_defs = (
                infer_types_fn([], list(declared_types), declared_types, None)
                if connector == "redshift" and _inferring and _infer_supports_prior
                else list(declared_types.items())
            )
            staging_created = True
            await _create_staging(resolved_defs)

        async with open_source_connection(
            conn_obj, purpose="aggregate_materialise",
            tenant_session=tenant_session, tenant_slug=tenant_slug,
        ) as sc:
            count_value = await sc.fetch_scalar(_staging_statement(
                f"SELECT COUNT(*) AS c FROM {staging_ref}"
            ))
            staged_count = int(count_value) if count_value is not None else 0
            if staged_count != total_rows:
                raise RuntimeError(
                    f"Staging validation failed: expected {total_rows} rows, "
                    f"got {staged_count} in {staging_ref}"
                )

        if validate_staging is not None:
            await validate_staging(staging_table)

        # One finalisation owner classifies both rename and post-promotion
        # release failures before this stream's cleanup decision (Bug-13072).
        await refresh_table_atomic_swap(
            conn_obj, schema, table,
            tenant_session=tenant_session, tenant_slug=tenant_slug,
            target_project=target_project,
        )
    except BaseException as exc:
        # A failed load stops reading: close the producer so its source
        # statement and transaction end now, not when it is garbage collected.
        close_batches = getattr(row_batches, "aclose", None)
        if close_batches is not None:
            try:
                await asyncio.shield(close_batches())
            except BaseException:
                logger.exception("Could not close the source rows of failed staging table %s", staging_ref)
        if staging_created and not isinstance(exc, WriteOutcomeUnknownError):
            async def _drop_staging() -> None:
                async with open_source_connection(
                    conn_obj, purpose="aggregate_materialise",
                    tenant_session=tenant_session, tenant_slug=tenant_slug,
                ) as sc:
                    await sc.execute(_staging_statement(f"DROP TABLE IF EXISTS {staging_ref}"))

            try:
                await asyncio.shield(_drop_staging())
            except BaseException:
                logger.exception("Could not drop cancelled or failed staging table %s", staging_ref)
        raise

    return total_rows


class SourceConnection:
    """Thin connector-agnostic wrapper over a raw source-DB connection.

    Returned by :func:`open_source_connection`. Callers use ``fetch``,
    ``fetch_one``, ``fetch_scalar``, and ``execute`` — never branch on
    connector type.
    """

    def __init__(
        self, impl: Any, connector: str, *,
        bq_job_config: Any = None,
        audit_ctx: dict[str, Any] | None = None,
        native_close: Any = None,
        source_time_zone: str | None = None,
        tenant_id: str | None = None,
    ):
        self._impl = impl
        self._connector = connector
        # Bug-6528: optional QueryJobConfig with maximum_bytes_billed for BQ.
        self._bq_job_config = bq_job_config
        # F-014-04 (FINDING-1): structured audit context threaded from
        # open_source_connection so per-operation logs carry tenant/project.
        self._audit_ctx = audit_ctx
        self._stop = threading.Event()
        self._native_close = native_close or getattr(impl, "close", None)
        self._source_time_zone = source_time_zone
        self._tenant_id = tenant_id
        self._batch_worker = None
        self._batch_stop = None
        self._batch_cancel = None

    def _close_native(self) -> None:
        self._stop.set()
        if self._batch_stop is not None:
            self._batch_stop.set()
        close, self._native_close = self._native_close, None
        if close is not None:
            close()

    def _interrupt_native(self) -> None:
        """Close while a statement may still be running on the source."""
        self._stop.set()
        if self._connector == "snowflake" and self._native_close is not None:
            _stop_snowflake_statements(getattr(self._impl, "connection", None))
        self._close_native()

    async def _close(self) -> None:
        """Close also owns a producer suspended while its consumer does work."""
        self._stop.set()
        if self._batch_stop is not None:
            self._batch_stop.set()
        try:
            if self._batch_cancel is not None:
                await self._batch_cancel()
        finally:
            try:
                await asyncio.to_thread(self._close_native)
            finally:
                if self._batch_worker is not None:
                    await asyncio.shield(self._batch_worker)

    @asynccontextmanager
    async def transaction(self, *, isolation: str | None = None):
        """Return an atomic transaction context for PostgreSQL/Redshift.

        Bug-8040 hardening: a pooled connection can be FORCE-terminated mid-batch
        when its pool ages out (revoked-credential bound). Multi-statement DDL that
        must be all-or-nothing (e.g. the staging live/backup RENAME swap) runs
        inside this transaction so PostgreSQL/Redshift roll it back on an aborted
        connection instead of leaving the aggregate with no live table.

        Bug-8741: callers that need one stable read snapshot may request
        ``isolation="repeatable_read"``. The option is passed to asyncpg's
        transaction primitive rather than emulated with connector-specific SQL.
        Only the pooled asyncpg connectors support transactions here.
        """
        if self._connector not in TRANSACTIONAL_CONNECTORS:
            raise ValueError(
                f"transaction() is only supported for pooled PostgreSQL/Redshift "
                f"connections, not {self._connector!r}"
            )
        options = {} if isolation is None else {"isolation": isolation}
        async with AsyncExitStack() as transaction:
            await transaction.enter_async_context(self._impl.transaction(**options))
            yield
            if self._tenant_id is not None or current_scheduled_tenant_work() is not None:
                async with _admit_source_statement(self._tenant_id, publication=True):
                    try:
                        await _finish_source_cleanup(
                            transaction.pop_all().aclose(), f"{self._connector} transaction commit",
                            propagate_cancel=True, wait_for_completion=True,
                        )
                    except asyncio.CancelledError as exc:
                        raise WriteOutcomeUnknownError(
                            f"{self._connector} transaction was interrupted during commit. "
                            "Reconcile the destination state before retrying the write."
                        ) from exc

    def _batch_timeout(self) -> float:
        """Deadline (seconds) for this batch connection's operations (Bug-8041).

        ``open_source_connection`` is the batch / materialisation entrypoint —
        its reads (``fetch``, ``fetch_batched``) and writes (``execute``: CTAS,
        ALTER, staging swap) are materialisation work that legitimately runs far
        longer than an interactive query, so they use the DDL bound, never the
        interactive query timeout. Always > 0 (disabled maps to ``_DDL_NO_TIMEOUT``)
        so it is safe to pass straight to ``asyncio.wait_for`` / asyncpg ``timeout=``.
        """
        return _ddl_client_timeout()

    def _worker_timeout(self) -> float:
        # Let Snowflake's existing driver-side statement timeout act before
        # the parent safety net. The teardown result is still not remote proof.
        timeout = self._batch_timeout()
        return timeout + 10 if self._connector == "snowflake" and _get_ddl_timeout() > 0 else timeout

    async def _aioodbc_run(self, work: Any, timeout_s: float, label: str) -> Any:
        if self._stop.is_set():
            work.close()
            raise QueryTimeoutError("SQL Server connection was interrupted.")
        worker = asyncio.ensure_future(work)
        try:
            return await asyncio.wait_for(asyncio.shield(worker), timeout=max(timeout_s, 0))
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            self._stop.set()
            # aioodbc exposes no public cancel. Its pyodbc cursor's cancel is
            # the side-channel call; scheduling cursor.close on aioodbc's
            # executor can queue behind the operation we need to interrupt.
            native = getattr(self._impl, "_impl", self._impl)
            cancel = getattr(native, "cancel", None)
            requested = False

            async def teardown() -> None:
                nonlocal requested
                try:
                    if callable(cancel):
                        await asyncio.to_thread(cancel)
                        requested = True
                finally:
                    try:
                        await asyncio.shield(worker)
                    except Exception:
                        pass

            stopped = await _finish_source_cleanup(teardown(), label)
            outcome = (
                f"remote_cancellation={'requested' if requested else 'unavailable'}; "
                f"remote_confirmation=unconfirmed; local_worker={'stopped' if stopped else 'unconfirmed'}"
            )
            logger.warning("[SOURCE_CANCEL] %s %s", label, outcome)
            if isinstance(exc, asyncio.CancelledError):
                exc.add_note(outcome)
                raise
            raise QueryTimeoutError(f"{label} exceeded {timeout_s:g}s timeout; {outcome}.") from exc

    async def fetch(
        self, sql: str, *args: Any, column_types: dict[str, str] | None = None,
    ) -> list[dict]:
        """Read every row. ``column_types`` receives the declared type of each
        output column; only PostgreSQL and Redshift report it here."""
        _assert_dry_run_read_query(self._connector, sql)
        # Bug-7175: audit each operation individually, not just the open.
        _audit_log(
            f"SourceConnection.fetch[{self._connector}]", sql,
            context=self._audit_ctx, connector=self._connector,
        )
        timeout_s = self._batch_timeout()
        if self._connector in ("postgresql", "redshift"):
            # Bug-8041: materialisation reads (e.g. staging validation counts) can
            # exceed the query timeout; the pool's server-side statement_timeout was
            # already raised to the DDL bound at open, and this client net matches.
            async with _admit_source_statement(self._tenant_id):
                if column_types is None:
                    records = await self._impl.fetch(sql, *args, timeout=timeout_s)
                else:
                    records, _ = await _fetch_pg_records_with_columns(
                        self._impl, sql, source_parameters=args, column_types=column_types,
                        statement_timeout_seconds=timeout_s,
                    )
            return [dict(r) for r in records]
        if self._connector == "bigquery":
            # Bug-8041: own the job handle so a timeout issues + confirms remote
            # cancellation instead of abandoning the worker thread (billing leak).
            job = await _bq_submit_owned(
                lambda: self._impl.query(
                    sql, job_config=self._bq_job_config, **_bq_call_limits(timeout_s),
                ),
                "BigQuery fetch submission", timeout_s=timeout_s, tenant_id=self._tenant_id,
            )
            started = time.monotonic()
            try:
                await _bq_wait_or_cancel(job, timeout_s, label="BigQuery fetch")
                rows = await _bq_read(
                    lambda limits: [dict(r) for r in job.result(**limits)],
                    timeout_s, "BigQuery fetch result",
                )
            except BaseException as exc:
                # Keep the cancellation/error path observable without exposing
                # raw SQL literals. The job ID is useful for operator-side
                # BigQuery inspection even when the job did not reach DONE.
                _audit_log(
                    "SourceConnection.fetch[bigquery].end",
                    sql, connector=self._connector,
                    context={
                        **(self._audit_ctx or {}),
                        "outcome": "error",
                        "job_id": getattr(job, "job_id", None),
                        "duration_ms": int((time.monotonic() - started) * 1000),
                        "error": type(exc).__name__,
                    },
                )
                raise

            # Bug-9416 evidence: source-statistics probes need the job identity
            # and BigQuery byte counters in the same redacted audit stream as
            # their SQL. ``total_bytes_billed`` can be absent for free metadata
            # reads, so retain both fields and omit missing values in the logger.
            _audit_log(
                "SourceConnection.fetch[bigquery].end",
                sql, connector=self._connector,
                context={
                    **(self._audit_ctx or {}),
                    "outcome": "ok",
                    "job_id": getattr(job, "job_id", None),
                    "bytes_processed": getattr(job, "total_bytes_processed", None),
                    "bytes_billed": getattr(job, "total_bytes_billed", None),
                    "rows": len(rows),
                    "duration_ms": int((time.monotonic() - started) * 1000),
                },
            )
            return rows
        if self._connector in ("hadoop_spark", "databricks", "snowflake"):
            async with _admit_source_statement(self._tenant_id):
                return await _run_ddl_bounded(
                    lambda: self._cursor_fetch(sql), f"{self._connector} fetch",
                    stop=self._stop, cancel=self._interrupt_native, timeout_s=self._worker_timeout(),
                )
        if self._connector == "sqlserver":
            async with _admit_source_statement(self._tenant_id):
                return await self._aioodbc_run(self._aioodbc_fetch(sql, *args), timeout_s, "SQL Server fetch")
        raise ValueError(f"Unsupported connector: {self._connector!r}")

    async def fetch_one(self, sql: str, *args: Any) -> dict | None:
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetch_scalar(self, sql: str, *args: Any) -> Any:
        row = await self.fetch_one(sql, *args)
        if row is None:
            return None
        return next(iter(row.values()))

    async def execute_ddl_script(self, ddl: str, *, before_write=None) -> None:
        """Execute a generated DDL script and its optional check in one source transaction."""
        # Bug-15236: refuse before the transaction opens, not only per statement, so a dry run
        # never starts a source transaction.
        refuse_under_dry_run("execute a DDL script")
        statements = _split_sql_statements(ddl, connector=self._connector)
        async with self.transaction():
            if before_write is not None:
                await before_write(self)
            for statement in statements:
                await self.execute(statement)

    async def execute(self, sql: str) -> None:
        # Bug-9036: ``SourceConnection.execute`` is the lowest public
        # connector-neutral write boundary.  The named helpers above guard
        # their own entry points, but callers can (and do) issue DDL/ALTER or
        # metadata writes through this facade directly.  Keep the fence at
        # this boundary as well so a new helper cannot silently bypass the
        # dry-run guarantee by opening a source connection and calling
        # ``execute`` itself.
        refuse_under_dry_run("execute a source write")
        _parse_source_statement(self._connector, sql)
        # Bug-7175: audit each operation individually.
        _audit_log(
            f"SourceConnection.execute[{self._connector}]", sql,
            context=self._audit_ctx, connector=self._connector,
        )
        # Bug-8041: execute carries DDL / staging writes (CREATE TABLE AS, ALTER,
        # staging swap) — materialisation work bounded by the DDL deadline on ALL
        # connectors, not the interactive query timeout.
        timeout_s = self._batch_timeout()
        if self._connector in ("postgresql", "redshift"):
            # Server-side statement_timeout was set to the DDL bound at open; this
            # client net matches. asyncpg cancels the statement server-side on
            # expiry; map the client timeout to a clear QueryTimeoutError.
            try:
                async with _admit_source_statement(self._tenant_id):
                    await self._impl.execute(sql, timeout=timeout_s)
            except Exception as exc:
                if isinstance(exc, asyncio.TimeoutError) or (
                    "canceling statement due to statement timeout" in str(exc)
                ):
                    raise QueryTimeoutError(
                        f"Source DDL exceeded {_get_ddl_timeout()}s timeout "
                        "(SOURCE_DDL_TIMEOUT_SECONDS)."
                    ) from exc
                raise
        elif self._connector == "bigquery":
            # Bug-8041: confirmed remote cancellation on timeout (see fetch()).
            job = await _bq_submit_owned(
                lambda: self._impl.query(
                    sql, job_config=self._bq_job_config, **_bq_call_limits(timeout_s),
                ),
                "BigQuery execute submission", timeout_s=timeout_s, tenant_id=self._tenant_id,
            )
            await _bq_wait_or_cancel(job, timeout_s, label="BigQuery execute")
            await _bq_read(lambda limits: job.result(**limits), timeout_s, "BigQuery execute result")
        elif self._connector in ("hadoop_spark", "databricks", "snowflake"):
            admit = _worker_statement_admission(self._tenant_id)

            def write():
                with admit():
                    self._cursor_exec(sql)

            await _run_ddl_bounded(
                write, f"{self._connector} execute",
                stop=self._stop, cancel=self._interrupt_native, timeout_s=self._worker_timeout(),
            )
        elif self._connector == "sqlserver":
            async with _admit_source_statement(self._tenant_id):
                await self._aioodbc_run(self._impl.execute(sql), timeout_s, "SQL Server execute")
        else:
            raise ValueError(f"Unsupported connector: {self._connector!r}")

    async def fetch_batched(
        self, sql: str, batch_size: int = 20_000, *,
        column_types: dict[str, str] | None = None,
    ) -> AsyncIterator[list[dict]]:
        """Yield row batches from a query without loading all rows into memory.

        Each yielded list contains up to ``batch_size`` rows. Callers can
        process or insert each batch before fetching the next, keeping memory
        bounded regardless of total result size.

        ``column_types`` receives every output column in result order, before
        the first batch. A column whose type the driver does not report
        authoritatively maps to ``""``, so an empty result still names its
        complete schema and which of its types are unknown.
        """
        _assert_dry_run_read_query(self._connector, sql)
        async with aclosing(self._fetch_batched(sql, batch_size, column_types=column_types)) as batches:
            # Wait for the first result under admission. Later pages belong to
            # that statement. Release before yielding to a target-side writer
            # so it can acquire its own authority lock.
            async with _admit_source_statement(self._tenant_id):
                first = await anext(batches, None)
            if first is not None:
                yield first
                async for batch in batches:
                    yield batch

    async def _fetch_batched(
        self, sql: str, batch_size: int, *, column_types: dict[str, str] | None,
    ) -> AsyncIterator[list[dict]]:
        # Bug-7175: audit the batched read start.
        _audit_log(
            f"SourceConnection.fetch_batched[{self._connector}]", sql,
            context=self._audit_ctx, connector=self._connector,
        )
        if self._connector in ("postgresql", "redshift"):
            # Bug-8041: a materialisation SELECT (e.g. a GROUP BY aggregate feeding
            # a cross-DB build) can block the first fetch for the whole aggregation,
            # far beyond the interactive query timeout — bound it by the DDL
            # deadline, not the pool's query-scoped command_timeout.
            batch_timeout = self._batch_timeout()
            async with self._impl.transaction():
                # A refresh can recreate the same table with different column
                # types. Bind this cursor to the current schema even when the
                # caller needs only rows, bypassing asyncpg's cached plan.
                statement = await self._impl.prepare(sql, timeout=batch_timeout)
                if column_types is not None:
                    column_types.update({a.name: a.type.name for a in statement.get_attributes()})
                cur = await statement.cursor()
                while True:
                    batch = await cur.fetch(batch_size, timeout=batch_timeout)
                    if not batch:
                        break
                    yield [dict(r) for r in batch]
        elif self._connector == "bigquery":
            # Bug-8041: expose the running job so an early stop (timeout or
            # consumer break) can issue + confirm remote cancellation instead of
            # leaving the BQ job running and billing.
            job_holder: dict = {"stop": self._stop}

            async def _cancel_batch_job() -> None:
                job = job_holder.get("job")
                if job is not None:
                    await asyncio.to_thread(_cancel_bq_job, job)

            async with aclosing(self._threaded_batch_iter(
                lambda s, b: self._bq_fetch_batched_gen(s, b, job_holder, column_types),
                sql, batch_size, on_early_stop=_cancel_batch_job,
            )) as batches:
                async for batch in batches:
                    yield batch
        elif self._connector in ("hadoop_spark", "databricks", "snowflake"):
            async with aclosing(self._threaded_batch_iter(
                lambda s, b: self._cursor_fetch_batched_gen(s, b, column_types),
                sql, batch_size,
            )) as batches:
                async for batch in batches:
                    yield batch
        elif self._connector == "sqlserver":
            # Bug-8041: bound the initial execute and each page by the DDL deadline
            # so a large materialisation read cannot hang unbounded.
            _bt = self._batch_timeout()
            await self._aioodbc_run(self._impl.execute(sql), _bt, "SQL Server batched execute")
            if self._impl.description is None:
                return
            cols = disambiguate_column_names([d[0] for d in self._impl.description])
            if column_types is not None:
                # ODBC also describes a type it cannot name (DATETIMEOFFSET, read
                # through an output converter) as str: its values type it.
                reported = _sqlserver_column_types(cols, self._impl.description)
                column_types.update({
                    name: "" if typ == "VARCHAR" else typ
                    for name, typ in ((name, reported.get(name, "VARCHAR")) for name in cols)
                })
            while True:
                rows = await self._aioodbc_run(self._impl.fetchmany(batch_size), _bt, "SQL Server batch read")
                if not rows:
                    break
                yield [dict(zip(cols, row)) for row in rows]
        else:
            raise ValueError(f"Unsupported connector: {self._connector!r}")

    async def _threaded_batch_iter(
        self, sync_gen_fn, sql: str, batch_size: int, *, on_early_stop=None,
    ) -> AsyncIterator[list[dict]]:
        """Bridge a synchronous batch generator to an async iterator via a queue.

        The sync generator runs in a thread and puts one batch at a time.
        The async side awaits each batch before the thread fetches the next,
        keeping at most one batch in memory at a time.

        ``on_early_stop`` (Bug-8041): an async callback invoked ONLY when the
        iteration stops before the producer signalled completion — a batch-read
        timeout or a consumer-side break/exception. Used to cancel + confirm a
        still-running remote job so it does not keep executing (and billing). It
        is NOT called on normal completion, so the happy path pays no cancel cost.
        """
        import threading

        # Bug-8041: batched materialisation reads use the DDL deadline (a large
        # aggregate's first batch can far exceed the interactive query timeout).
        timeout_s = self._batch_timeout()
        worker_timeout = self._worker_timeout()
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        sentinel = object()
        stop_event = threading.Event()

        def _put(item, put_timeout: float) -> None:
            # Bug-8041: the queue has maxsize=1, so this put blocks until the
            # CONSUMER takes the previous batch — and the consumer is a heavyweight
            # remote write (bulk load into the target). Bounding the handoff by a
            # fixed 60s cancelled a healthy large cross-DB build whose per-batch
            # write took longer; bound it by the materialisation deadline instead,
            # and CANCEL the abandoned future on expiry so it cannot resolve later.
            fut = asyncio.run_coroutine_threadsafe(queue.put(item), loop)
            try:
                deadline = time.monotonic() + put_timeout
                while not stop_event.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Source batch handoff exceeded its deadline")
                    try:
                        fut.result(timeout=min(0.1, remaining))
                        return
                    except TimeoutError:
                        continue
                fut.cancel()
            except Exception:
                fut.cancel()
                raise

        def _producer():
            try:
                iterator = iter(sync_gen_fn(sql, batch_size))
                try:
                    while not stop_event.is_set():
                        try:
                            batch = next(iterator)
                        except StopIteration:
                            break
                        if stop_event.is_set():
                            break
                        _put(batch, timeout_s)
                finally:
                    close = getattr(iterator, "close", None)
                    if close is not None:
                        close()
                if not stop_event.is_set():
                    _put(sentinel, timeout_s)
            except Exception as exc:
                if not stop_event.is_set():
                    try:
                        _put(exc, min(timeout_s, 10.0))
                    except Exception:
                        pass

        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(None, _producer)
        self._batch_worker = future
        self._batch_stop = stop_event
        self._batch_cancel = on_early_stop

        completed = False
        operation_error = None
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=worker_timeout)
                except asyncio.TimeoutError:
                    raise QueryTimeoutError(
                        f"Batched source read exceeded {worker_timeout:g}s client deadline; "
                        "remote_confirmation=unconfirmed."
                    )
                if item is sentinel:
                    completed = True
                    break
                if isinstance(item, Exception):
                    if isinstance(item, TimeoutError):
                        raise QueryTimeoutError(
                            f"Batched source handoff exceeded {timeout_s:g}s timeout; "
                            "remote_confirmation=unconfirmed."
                        ) from item
                    raise item
                yield item
        except BaseException as exc:
            operation_error = exc
            raise
        finally:
            stop_event.set()
            if not completed:
                self._stop.set()
            # Bug-8041: only cancel the remote job when we stopped EARLY (timeout
            # or consumer break/exception) — not on normal completion.
            async def cleanup() -> None:
                try:
                    if not completed:
                        if on_early_stop is not None:
                            await on_early_stop()
                        elif self._native_close is not None:
                            await asyncio.to_thread(self._interrupt_native)
                finally:
                    await asyncio.shield(future)

            await _finish_source_cleanup(
                cleanup(), f"{self._connector} batched read", propagate_cancel=True,
                operation_error=operation_error,
            )
            if self._batch_worker is future:
                self._batch_worker = self._batch_stop = self._batch_cancel = None

    def _bq_fetch_batched_gen(self, sql: str, batch_size: int, job_holder=None, column_types=None):
        timeout_s = self._batch_timeout()  # Bug-8041: DDL/materialisation bound
        job = self._impl.query(sql, job_config=self._bq_job_config, **_bq_call_limits(timeout_s))
        if job_holder is not None:
            # Publish the job handle so the async side can cancel it on an
            # early stop (Bug-8041).
            job_holder["job"] = job
            if job_holder["stop"].is_set():
                _cancel_bq_job(job)
                return
        result = job.result(page_size=batch_size, timeout=timeout_s)
        if column_types is not None:
            column_types.update({field.name: field.field_type for field in result.schema})
        batch: list[dict] = []
        for row in result:
            if self._stop.is_set():
                break
            batch.append(dict(row))
            if len(batch) >= batch_size:
                yield batch
                batch = []
        if batch:
            yield batch

    def _cursor_fetch_batched_gen(self, sql: str, batch_size: int, column_types=None):
        # Bug-8041: route through _cursor_exec so Snowflake gets the driver
        # timeout (server-side SYSTEM$CANCEL_QUERY); Spark gets no kwarg.
        self._cursor_exec(sql)
        if self._impl.description is None:
            return
        cols = disambiguate_column_names([d[0] for d in self._impl.description])
        if column_types is not None:
            # Filled before the first batch is handed over, so an empty result
            # still reports its output columns. Semi-structured columns have no
            # staging type: they stay unknown ("") and are typed by value.
            reported: dict[str, str] = {}
            if self._connector == "snowflake":
                _snowflake_result_rows(self._impl.description, [], column_types=reported)
            else:
                reported = _spark_column_types(cols, self._impl.description)
            column_types.update({
                name: "" if typ in _SEMI_STRUCTURED_RESULT_TYPES else typ
                for name, typ in ((name, reported.get(name, "")) for name in cols)
            })
        while not self._stop.is_set():
            rows = self._impl.fetchmany(batch_size)
            if not rows:
                break
            if self._connector == "snowflake":
                yield _snowflake_result_rows(self._impl.description, rows)[0]
            elif self._connector == "hadoop_spark":
                yield _spark_result_rows(self._impl.description, rows, time_zone=self._source_time_zone)[0]
            else:
                yield [dict(zip(cols, row)) for row in rows]

    def _cursor_exec(self, sql: str) -> None:
        # Bug-8041: for Snowflake, pass the driver ``timeout`` so the connector
        # issues a server-side ``SYSTEM$CANCEL_QUERY`` on expiry (same guarantee
        # as ``_execute_snowflake``). PyHive (Spark) has no such argument; its
        # running statement is cancelled when the connection is closed.
        if self._stop.is_set():
            raise QueryTimeoutError(f"{self._connector} connection was interrupted.")
        if self._connector == "snowflake":
            self._impl.execute(sql, timeout=int(self._batch_timeout()))
        else:
            self._impl.execute(sql)

    def _cursor_fetch(self, sql: str) -> list[dict]:
        self._cursor_exec(sql)
        if self._impl.description is None:
            return []
        if self._connector == "snowflake":
            return _snowflake_result_rows(self._impl.description, self._impl.fetchall())[0]
        if self._connector == "hadoop_spark":
            return _spark_result_rows(
                self._impl.description, self._impl.fetchall(), time_zone=self._source_time_zone,
            )[0]
        cols = disambiguate_column_names([d[0] for d in self._impl.description])
        return [dict(zip(cols, row)) for row in self._impl.fetchall()]

    async def _aioodbc_fetch(self, sql: str, *args: Any) -> list[dict]:
        if args:
            await self._impl.execute(sql, args)
        else:
            await self._impl.execute(sql)
        # Execute can finish normally after native cancellation was requested.
        # The shield owns that work, but must not start another driver operation.
        if self._stop.is_set():
            raise QueryTimeoutError("SQL Server connection was interrupted.")
        if self._impl.description is None:
            return []
        cols = disambiguate_column_names([d[0] for d in self._impl.description])
        return [dict(zip(cols, row)) for row in await self._impl.fetchall()]


class _PooledSourceConnection:
    """Operation-scoped PostgreSQL/Redshift batch facade (Bug-8416).

    The public ``open_source_connection`` context remains connector-neutral,
    but pooled connectors release after each ``fetch``/``execute`` operation.
    A streaming ``fetch_batched`` retains one checkout because its cursor is one
    SQL statement. Atomic multi-statement code must opt into the explicit
    ``transactional=True`` context instead of relying on incidental persistence.
    """

    def __init__(
        self,
        connector: str,
        acquire_args: tuple[Any, ...],
        *,
        audit_ctx: dict[str, Any] | None = None,
        conn_obj: Any = None,
        tenant_id: str | None = None,
    ) -> None:
        self._connector = connector
        self._acquire_args = acquire_args
        self._audit_ctx = audit_ctx
        self._conn_obj = conn_obj
        self._tenant_id = tenant_id

    @asynccontextmanager
    async def _operation(self):
        from shared.source_pool import acquire_source_connection

        async with acquire_source_connection(*self._acquire_args, expected_connector=self._connector) as raw:
            server_ms, _ = _ddl_pg_timeouts()
            await raw.execute(f"SET statement_timeout = {server_ms}")
            await _apply_session_time_zone(raw, self._conn_obj)
            yield SourceConnection(raw, self._connector, audit_ctx=self._audit_ctx, tenant_id=self._tenant_id)

    async def fetch(
        self, sql: str, *args: Any, column_types: dict[str, str] | None = None,
    ) -> list[dict]:
        # Refuse before checking out a pooled connector.  The underlying
        # ``SourceConnection`` also asserts this boundary, but this façade
        # performs ``SET statement_timeout`` during checkout; checking here
        # prevents a rejected dry-run read from touching the connector at all.
        _assert_dry_run_read_query(self._connector, sql)
        async with self._operation() as operation:
            options = {} if column_types is None else {"column_types": column_types}
            return await operation.fetch(sql, *args, **options)

    async def fetch_one(self, sql: str, *args: Any) -> dict | None:
        rows = await self.fetch(sql, *args)
        return rows[0] if rows else None

    async def fetch_scalar(self, sql: str, *args: Any) -> Any:
        row = await self.fetch_one(sql, *args)
        return next(iter(row.values())) if row else None

    async def execute(self, sql: str) -> None:
        # Keep the pooled façade fail-closed before checkout just like the
        # connector-bound ``SourceConnection.execute`` boundary.
        refuse_under_dry_run("execute a source write")
        _parse_source_statement(self._connector, sql)
        async with self._operation() as operation:
            await operation.execute(sql)

    async def fetch_batched(
        self, sql: str, batch_size: int = 20_000, *,
        column_types: dict[str, str] | None = None,
    ) -> AsyncIterator[list[dict]]:
        _assert_dry_run_read_query(self._connector, sql)
        async with self._operation() as operation:
            options = {} if column_types is None else {"column_types": column_types}
            async for batch in operation.fetch_batched(sql, batch_size=batch_size, **options):
                yield batch

    def transaction(self, *, isolation: str | None = None):
        raise RuntimeError(
            "transaction() requires open_source_connection(..., "
            "transactional=True); operation-scoped connections cannot retain "
            "a checkout across statements"
        )


@asynccontextmanager
async def open_source_connection(
    conn_obj: Any,
    *,
    purpose: str,
    tenant_session: Any = None,
    tenant_slug: str | None = None,
    transactional: bool = False,
    governed_search_path: bool = False,
):
    """Open a connector-neutral source-DB facade for batch operations.

    *purpose* is required (F-014-11) so every checkout is attributable.

    Usage::

        async with open_source_connection(conn_obj, purpose="aggregate_materialise") as sc:
            rows = await sc.fetch("SELECT COUNT(*) AS c FROM ...")
            await sc.execute("CREATE TABLE ...")

    Credential decryption, connection construction, and cleanup are handled
    internally. PostgreSQL/Redshift acquire and release per operation by
    default. ``transactional=True`` is reserved for a genuinely atomic
    multi-statement sequence and keeps one pooled checkout through the context.
    ``governed_search_path=True`` makes that checkout resolve unqualified names
    as governed source queries do (:func:`apply_governed_search_path`).
    Callers never branch on connector type.
    """
    if not str(purpose or "").strip():
        raise ValueError("open_source_connection requires a non-empty purpose=")
    _guard_unconfigured(conn_obj)
    tenant_slug = _source_write_tenant(tenant_slug, tenant_session)
    # Bug-13236: no read-only metadata transaction waits on the source.
    await release_read_only_transaction(tenant_session)
    _ctx = _audit_context(conn_obj, purpose, tenant_slug=tenant_slug)
    _audit_log(
        "open_source_connection",
        "(transaction checkout)" if transactional else "(operation scoped)",
        context=_ctx,
    )
    connector = normalize_connection_type(
        (conn_obj.connection_type or "").lower()
    )
    if connector in ("postgresql", "redshift"):
        from shared.source_pool import SourceTLS, acquire_source_connection
        creds = _decrypt(conn_obj.encrypted_credentials)
        config = conn_obj.config or {}
        host, port, database = await _resolve_source_db_endpoint_scoped(
            creds, config,
            tenant_session=tenant_session,
            project_id=getattr(conn_obj, "project_id", None),
            connection=conn_obj,
        )
        user = creds.get("user") or creds.get("username", "")
        password = creds.get("password", "")
        scope = _pool_scope(conn_obj, tenant_slug=tenant_slug, tenant_session=tenant_session)
        tls = SourceTLS.from_connection(config, creds)
        acquire_args = (scope, host, port, database, user, password, tls)
        if not transactional:
            yield _PooledSourceConnection(
                connector, acquire_args, audit_ctx=_ctx, conn_obj=conn_obj, tenant_id=tenant_slug,
            )
            return
        async with acquire_source_connection(*acquire_args, expected_connector=connector) as raw:
            # Bug-8041: this is the batch / materialisation entrypoint, so raise the
            # server-side statement_timeout to the DDL bound for the whole session
            # (0 = unlimited). This governs long staging reads (fetch_batched) and
            # writes (CREATE TABLE AS, ALTER) even against a role whose default
            # statement_timeout is short; the pooled connection is reset on release.
            _server_ms, _ = _ddl_pg_timeouts()
            await raw.execute(f"SET statement_timeout = {_server_ms}")
            await _apply_session_time_zone(raw, conn_obj)
            if governed_search_path:
                await apply_governed_search_path(raw, conn_obj)
            yield SourceConnection(raw, connector, audit_ctx=_ctx, tenant_id=tenant_slug)

    elif connector == "bigquery":
        bq_job_config = _bq_job_config(conn_obj.config or {}, purpose=purpose)
        client = _build_bq_client(conn_obj)
        sc = SourceConnection(client, "bigquery", bq_job_config=bq_job_config, audit_ctx=_ctx, tenant_id=tenant_slug)
        async with _source_cleanup_boundary(sc._close, "BigQuery close"):
            yield sc

    elif connector == "hadoop_spark":
        _, cursor, native_close = await _acquire_blocking_source_cursor(
            lambda publish, stop: _spark_connect(
                conn_obj, on_connect=publish, stop=stop,
            ),
            "Spark/Hive persistent connection acquisition",
            closed_cursor_error=_spark_operation_already_closed,
        )
        from shared.connection_time_zone import time_zone_of
        sc = SourceConnection(
            cursor, "hadoop_spark", audit_ctx=_ctx, native_close=native_close,
            source_time_zone=time_zone_of(conn_obj.config), tenant_id=tenant_slug,
        )
        async with _source_cleanup_boundary(sc._close, "Spark/Hive close"):
            yield sc

    elif connector == "databricks":
        _, cursor, native_close = await _acquire_blocking_source_cursor(
            lambda _publish, _stop: _databricks_connect(conn_obj),
            "Databricks persistent connection acquisition",
        )
        sc = SourceConnection(cursor, "databricks", audit_ctx=_ctx, native_close=native_close, tenant_id=tenant_slug)
        async with _source_cleanup_boundary(sc._close, "Databricks close"):
            yield sc

    elif connector == "snowflake":
        creds = _decrypt(conn_obj.encrypted_credentials)
        config = conn_obj.config or {}
        # Bug-7159: persistent connections are used for batch operations;
        # keep_alive prevents session expiry.
        _, cursor, native_close = await _acquire_blocking_source_cursor(
            lambda _publish, _stop: _open_snowflake(creds, config, keep_alive=True),
            "Snowflake persistent connection acquisition",
        )
        sc = SourceConnection(cursor, "snowflake", audit_ctx=_ctx, native_close=native_close, tenant_id=tenant_slug)
        async with _source_cleanup_boundary(sc._close, "Snowflake close"):
            yield sc

    elif connector == "sqlserver":
        creds = _decrypt(conn_obj.encrypted_credentials)
        config = conn_obj.config or {}
        raw_conn = await _connect_sqlserver(_build_sqlserver_dsn(creds, config))
        cursor = None
        async with _source_cleanup_boundary(lambda: _close_sqlserver(raw_conn, cursor), "SQL Server close"):
            # The facade's execute() is a completed write. Its persistent
            # connection must make that write visible to later connections,
            # including the next staging bulk-load batch.
            raw_conn.autocommit = True
            cursor = await _acquire_sqlserver_cursor(
                raw_conn, _SQLSERVER_CONNECT_SECONDS, "SQL Server cursor",
            )
            yield SourceConnection(cursor, "sqlserver", audit_ctx=_ctx, tenant_id=tenant_slug)

    else:
        raise ValueError(f"Unsupported connector type: {connector!r}")
