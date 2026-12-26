"""Routed source-table existence probes.

The probe is deliberately shared by model-service calendar binding and the
scheduler schema-drift job.  It executes the canonical ``SELECT 1`` through
the query-router, so callers never open a source connection just to decide
whether a table exists.

Only an explicit query-router ``source_table_not_found`` response carries a
driver's missing-object report. Transport failures, router 5xx responses,
timeouts, permission errors, and malformed responses are unavailable outcomes.
"""
from __future__ import annotations

import re
from typing import Any

import httpx
from sqlglot import exp

from shared.auth.service_principal import (
    KPI_EVALUATOR_ROLE,
    SCOPE_SOURCE_TABLE_PROBE,
    create_service_access_token,
)
from shared.config.settings import get_settings
from shared.connector_qualify import registered_relation, render_node
from shared.error_sanitizer import bigquery_missing_relation
from shared.schemas.connection_type import normalize_connection_type

SOURCE_TABLE_NOT_FOUND_CODE = "source_table_not_found"


class SourceTableNotFoundError(LookupError):
    """The routed source probe received a missing-object report."""

    def __init__(self, qualified_name: str) -> None:
        self.qualified_name = qualified_name
        super().__init__(
            f"Source table {qualified_name!r} does not exist on the source database."
        )


class SourceProbeUnavailableError(RuntimeError):
    """The source-table probe could not establish an answer."""


def _attribute_value(value: Any) -> Any:
    """Read exception metadata whether a driver exposes it as a value or call."""
    if not callable(value):
        return value
    try:
        return value()
    except Exception:
        return None


def is_source_table_not_found_error(exc: BaseException) -> bool:
    """Return whether a driver reports a missing table or dependency.

    PostgreSQL exposes SQLSTATE ``42P01``. BigQuery must identify a table
    in its typed not-found report. Spark Thrift and Databricks also expose
    the ``TABLE_OR_VIEW_NOT_FOUND`` error class in their server error message.
    A missing dependency can carry the same SQLSTATE as the probed table. The
    calendar auto-create caller uses fail-if-exists creation without DROP after
    a not-found result, so a wrong not-found can only make creation fail.
    Other errors, including permissions and network failures, remain unavailable.
    """
    try:
        from pyhive.exc import OperationalError as SparkOperationalError
        from TCLIService.ttypes import TExecuteStatementResp, TStatus
    except ImportError:
        SparkOperationalError = ()
        TExecuteStatementResp = TStatus = ()
    try:
        from databricks.sql.exc import ServerOperationError
    except ImportError:
        ServerOperationError = ()
    try:
        from pyodbc import Error as OdbcError
    except ImportError:
        OdbcError = ()

    seen: set[int] = set()
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        # A source fallback runs while handling the original scan error.
        # Its implicit exception context can describe a different statement.
        current = current.__cause__

    def spark_status(error: BaseException) -> Any:
        # PyHive raises OperationalError(TExecuteStatementResp); its TStatus
        # carries both the SQLSTATE and the server error class.
        response = error.args[0] if error.args else None
        if isinstance(error, SparkOperationalError) and isinstance(response, TExecuteStatementResp):
            status = getattr(response, "status", None)
            if isinstance(status, TStatus):
                return status
        return None

    missing_state = False
    for error in chain:
        status = spark_status(error)
        # pyodbc carries the SQLSTATE in args[0], not a sqlstate attribute.
        # SQL Server reports an unresolved table as 42S02 / error 208.
        odbc_state = error.args[0] if isinstance(error, OdbcError) and error.args else None
        for source in (error, status):
            for code in (
                *(_attribute_value(getattr(source, attr, None))
                  for attr in ("sqlstate", "sqlState", "pgcode")),
                odbc_state if source is error else None,
            ):
                if not code:
                    continue
                code = str(code).upper()
                if code in {"42P01", "42S02"}:
                    missing_state = True
                elif code != "HY000" or status is None:
                    return False
    if missing_state:
        return True

    for error in chain:
        bigquery_missing = bigquery_missing_relation(error)
        if bigquery_missing is not None:
            return bigquery_missing

        status = spark_status(error)
        if status is not None and re.match(
            r"^(?:(?:org\.apache\.spark\.sql\.)?AnalysisException:\s*)?\[TABLE_OR_VIEW_NOT_FOUND\](?:\s|:|$)",
            str(getattr(status, "errorMessage", None) or ""),
        ):
            return True
        if isinstance(error, ServerOperationError) and re.match(
            r"^(?:\[TABLE_OR_VIEW_NOT_FOUND\](?:\s|:|$)|Command failed: TABLE_OR_VIEW_NOT_FOUND\s+-)",
            str(getattr(error, "message", None) or ""),
        ):
            return True

    return False


def _response_payload(response: httpx.Response) -> Any:
    try:
        return response.json()
    except Exception:
        return None


def _is_confirmed_missing_response(response: httpx.Response) -> bool:
    payload = _response_payload(response)
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return isinstance(detail, dict) and detail.get("code") == SOURCE_TABLE_NOT_FOUND_CODE


def _mint_probe_token(tenant_id: str) -> str:
    return create_service_access_token(
        principal="source-table-probe",
        tenant_id=tenant_id,
        role=KPI_EVALUATOR_ROLE,
        ttl_minutes=5,
        scopes=[SCOPE_SOURCE_TABLE_PROBE],
    )


def build_source_table_probe_sql(connector: str, qualified_name: str) -> str:
    """Render the one fixed existence query at the query-router boundary."""
    probe = exp.select(exp.alias_(exp.Literal.number(1), "chk"))
    probe = probe.from_(registered_relation(qualified_name)).limit(1)
    return render_node(probe, connector)


async def verify_source_table_exists(
    qualified_name: str,
    connection: Any,
    *,
    model_id: Any,
    source_id: Any,
    bearer: str | None = None,
    tenant_id: str | None = None,
) -> None:
    """Verify a source table through query-router's routed introspection path.

    A successful ``SELECT 1 ... LIMIT 1`` proves that the relation resolved,
    even when the table contains zero rows.  The response row count therefore
    is intentionally not used as an existence test.
    """
    connector = normalize_connection_type((connection.connection_type or "").lower())
    if not connector:
        raise SourceProbeUnavailableError("Source connector is not configured")

    if bearer is None:
        if not tenant_id:
            raise SourceProbeUnavailableError("Tenant context is required for the routed probe")
        try:
            bearer = _mint_probe_token(tenant_id)
        except Exception as exc:
            raise SourceProbeUnavailableError(
                f"Could not authenticate the routed probe: {type(exc).__name__}"
            ) from exc

    try:
        settings = get_settings()
    except Exception as exc:
        raise SourceProbeUnavailableError(
            f"Could not configure the routed probe: {type(exc).__name__}"
        ) from exc
    url = f"{settings.QUERY_ROUTER_URL}/api/v1/internal/source-table-exists"
    headers = {"Authorization": f"Bearer {bearer}"}
    body = {
        "model_id": str(model_id),
        "qualified_name": qualified_name,
        "source_id": str(source_id),
    }

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(url, json=body, headers=headers)
    except Exception as exc:
        raise SourceProbeUnavailableError(
            f"The query-router could not answer the source-table probe: {type(exc).__name__}"
        ) from exc

    if response.status_code == 404 and _is_confirmed_missing_response(response):
        raise SourceTableNotFoundError(qualified_name)

    if response.status_code >= 400:
        # The router's detail for a failed probe is its client-safe source text.
        payload = _response_payload(response)
        detail = payload.get("detail") if isinstance(payload, dict) else None
        reason = f": {detail}" if isinstance(detail, str) and detail else ""
        raise SourceProbeUnavailableError(
            f"The query-router returned HTTP {response.status_code} for the source-table probe{reason}"
        )

    # Parse the success body so a proxy returning a non-JSON success response
    # cannot be mistaken for a confirmed existence result.
    if _response_payload(response) != {"exists": True}:
        raise SourceProbeUnavailableError(
            "The query-router returned an invalid source-table probe response"
        )
