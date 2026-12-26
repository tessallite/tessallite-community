"""Admission conditions shared across query endpoints."""
from __future__ import annotations

import sqlglot
from fastapi import HTTPException, Request, status

import shared.middleware.internal_bypass as middleware_internal_bypass
from shared.auth.middleware import CurrentServiceUser, CurrentUser, enforce_kpi_model_scope
from shared.auth.service_principal import SCOPE_KPI_QUERY_EXECUTE
from shared.middleware.internal_bypass import INTERNAL_BYPASS_HEADER
from src.ir.logical_query import LogicalQuery, raw_query_statements


def _require_kpi_query_context(
    current_user: CurrentUser, request: Request | None, client_kind: str | None, model_id: str,
) -> bool:
    """KPI execution and its nonexecuting bind share the same internal caller."""
    is_kpi_service = (
        isinstance(current_user, CurrentServiceUser)
        and SCOPE_KPI_QUERY_EXECUTE in current_user.service_scopes
    )
    if is_kpi_service and (
        client_kind != "kpi"
        or request is None
        or not middleware_internal_bypass.is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER))
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="KPI query execution requires internal service context",
        )
    enforce_kpi_model_scope(current_user, model_id)
    return is_kpi_service


def _reject_modelless_statement(logical_query: LogicalQuery) -> None:
    """Refuse a statement that never reads a model relation."""
    try:
        statements = raw_query_statements(logical_query)
    except (sqlglot.errors.SqlglotError, ValueError):
        statements = []
    if not any(s is not None for s in statements):
        statements = [sqlglot.exp.Select()]  # nothing readable: treated as model-less
    for statement in statements:
        if statement is None:
            continue
        if not any(True for _ in statement.find_all(sqlglot.exp.Table)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={
                    "message": (
                        "This query does not read any model. Name the model in "
                        "FROM, for example SELECT ... FROM <model>."
                    ),
                    "error_type": "no_model_relation",
                },
            )


def _sqlglot_dialect(dialect: str | None) -> str:
    """Map a wire dialect name onto the name sqlglot accepts.

    Bug-10802: the query panel sends ``postgresql``. ``sqlglot.parse_one``
    and ``Expression.sql`` reject that spelling with ValueError, which the
    execute path turns into HTTP 500. The SQL parser already aliases it.
    """
    from src.parsing.sql_parser import _normalize_dialect

    return _normalize_dialect(dialect)
