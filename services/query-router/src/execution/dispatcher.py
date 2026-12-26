"""Centralised connector dispatch for query execution.

Bug-905: executor dispatch was previously duplicated inline in routes.py.

F-014-02 / Bug-7984: routed user-query physical I/O now flows through the SINGLE
public shared execution gateway, ``shared.source_executor.execute_routed_query``.
The query-router no longer opens its own connector driver, decrypts credentials,
or imports private ``shared.source_executor`` helpers. Any safety, cancellation,
credential, cost, or audit control added in the shared executor therefore covers
the primary user-query path — not just background/control-plane callers.

Return contract (unchanged): ``(rows, bytes_processed, columns)``
  - rows:            list of dicts keyed by column name
  - bytes_processed: integer bytes billed (meaningful only for BigQuery;
                     zero for all other connectors)
  - columns:         list of column name strings in result order

The ``result.max_rows`` cap and duplicate-column disambiguation (Bug-AGG-001)
that used to live in the per-connector query-router executors are now enforced
inside the shared gateway; the shared ``SourceResultTooLargeError`` is translated
here into the query-router ``ResultTooLargeError`` so the HTTP layer's existing
handling is unchanged.

F-027-11: the routed-SQL audit marker is applied centrally so EVERY dialect
executor emits it. A leading ``/* ... */`` block comment is standard SQL accepted
by PostgreSQL/Redshift, BigQuery, Snowflake, Spark SQL and SQL Server, so the
marker is dialect-neutral and never alters the parsed statement.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator
from uuid import UUID

from shared.config.bootstrap import system_snapshot_get
from shared.config.resolver import get_setting_model_explicit
from shared.schemas.connection_type import normalize_connection_type
from shared.source_executor import (
    SourceResultTooLargeError,
    USER_QUERY_PURPOSE,
    execute_routed_query,
)
from src.execution.member_comparison import active_member_input, member_execution_options
from src.ir.logical_query import ResultTooLargeError

_ROUTED_MARKER = "/* tessallite:routed */"

# Bug-10603: a caller may hold a source result to a tighter in-memory size than
# ``result.max_source_bytes`` (a composite operand to its share of the runtime
# workarea), so the read stops at that share instead of buffering the whole
# result before the workarea refuses it.
_SOURCE_BYTE_LIMIT: ContextVar[int | None] = ContextVar(
    "tessallite_source_byte_limit", default=None,
)
_SOURCE_PURPOSE: ContextVar[str] = ContextVar("tessallite_source_purpose", default=USER_QUERY_PURPOSE)
# None is an ordinary read. A probe inside the row cap still bypasses the cache.
_MEMBER_LOOKAHEAD: ContextVar[bool | None] = ContextVar("tessallite_member_lookahead", default=None)
_MEMBER_TIMESTAMP_IDENTITY: ContextVar[bool] = ContextVar("member_timestamp_identity", default=False)


@contextmanager
def source_execution_purpose(purpose: str) -> Iterator[None]:
    """Carry an authenticated internal job purpose through normal routing."""
    token = _SOURCE_PURPOSE.set(purpose)
    try:
        yield
    finally:
        _SOURCE_PURPOSE.reset(token)


@contextmanager
def source_byte_limit(limit_bytes: int | None) -> Iterator[None]:
    """Hold every source read in this context to at most *limit_bytes*."""
    token = _SOURCE_BYTE_LIMIT.set(limit_bytes)
    try:
        yield
    finally:
        _SOURCE_BYTE_LIMIT.reset(token)


@contextmanager
def member_lookahead(*, extra_row: bool = True) -> Iterator[None]:
    """Keep speculative reads uncached, allowing a spare row only when needed."""
    token = _MEMBER_LOOKAHEAD.set(extra_row)
    try:
        yield
    finally:
        _MEMBER_LOOKAHEAD.reset(token)


def member_lookahead_active() -> bool:
    return _MEMBER_LOOKAHEAD.get() is not None


@contextmanager
def member_timestamp_identity(enabled: bool) -> Iterator[None]:
    """Keep exact member timestamps through nested governed execute reads."""
    token = _MEMBER_TIMESTAMP_IDENTITY.set(enabled or _MEMBER_TIMESTAMP_IDENTITY.get())
    try:
        yield
    finally:
        _MEMBER_TIMESTAMP_IDENTITY.reset(token)


def member_timestamp_identity_active() -> bool:
    return _MEMBER_TIMESTAMP_IDENTITY.get() or member_lookahead_active()


_RESULT_MAX_ROWS_KEY = "result.max_rows"


def source_row_limit() -> int:
    return int(system_snapshot_get(_RESULT_MAX_ROWS_KEY))


async def model_result_max_rows(db: Any, model_id: UUID) -> int:
    """Resolve the model override, falling back to the system snapshot."""
    override = await get_setting_model_explicit(
        _RESULT_MAX_ROWS_KEY, tenant_session=db, model_id=model_id,
    )
    return int(override) if override is not None else source_row_limit()


async def routed_row_limit(db: Any, model_id: UUID | None) -> int:
    """The row cap applied while reading, allowing one probe row for discovery."""
    limit = await model_result_max_rows(db, model_id) if model_id is not None else source_row_limit()
    return limit + int(_MEMBER_LOOKAHEAD.get() is True)


_STATEMENT_TIMEOUT_KEY = "query.statement_timeout_seconds"


def effective_max_bytes() -> int:
    """The in-memory byte cap for one routed result (``result.max_source_bytes``,
    narrowed by ``source_byte_limit``)."""
    limit = int(system_snapshot_get("result.max_source_bytes"))
    narrower = _SOURCE_BYTE_LIMIT.get()
    return limit if narrower is None else min(limit, int(narrower))


async def statement_timeout_seconds(db: Any, model_id: UUID) -> int:
    """The query time limit for ``model_id``: the model's own value when one is
    stored on it, otherwise the system-wide value from the in-memory snapshot.
    No system-database session is opened on the query path."""
    override = await get_setting_model_explicit(
        _STATEMENT_TIMEOUT_KEY, tenant_session=db, model_id=model_id,
    )
    return int(
        override if override is not None
        else system_snapshot_get(_STATEMENT_TIMEOUT_KEY)
    )


def _tag_routed(sql: str) -> str:
    """Prefix ``sql`` with the routed-SQL audit marker (idempotent)."""
    if sql.lstrip().startswith(_ROUTED_MARKER):
        return sql
    return f"{_ROUTED_MARKER} {sql}"


async def execute_on_connection(
    sql: str,
    conn: Any,  # ProjectConnection ORM object
    db: Any,    # AsyncSession — required for PostgreSQL host resolution
    *,
    model_id: UUID | None = None,
) -> tuple[list[dict], int, list[str]]:
    """Dispatch SQL execution to the shared execution gateway.

    Parameters
    ----------
    sql:
        Fully-rewritten SQL ready to execute against the source database.
    conn:
        ``ProjectConnection`` ORM object carrying ``connection_type`` and
        encrypted credentials.
    db:
        Tenant session used by the existing setting resolver and by PostgreSQL
        for fallback host resolution.
    model_id:
        Governed model whose row cap and timeout can override system settings.

    Returns
    -------
    tuple[list[dict], int, list[str]]
        ``(rows, bytes_processed, column_names)``.
    """
    tagged = _tag_routed(sql)
    max_rows = await routed_row_limit(db, model_id)
    execution_options = {}
    if member_timestamp_identity_active() and (
        normalize_connection_type(conn.connection_type) == "hadoop_spark"
    ):
        execution_options["member_timestamp_identity"] = True
    if active_member_input() is not None:
        execution_options.update(member_execution_options(tagged, normalize_connection_type(conn.connection_type)))
    if _SOURCE_PURPOSE.get() != USER_QUERY_PURPOSE:
        execution_options["purpose"] = _SOURCE_PURPOSE.get()
    if model_id is not None:
        execution_options["statement_timeout_seconds"] = await statement_timeout_seconds(db, model_id)
    try:
        return await execute_routed_query(
            conn, tagged, tenant_session=db, max_rows=max_rows,
            max_bytes=effective_max_bytes(),
            **execution_options,
        )
    except SourceResultTooLargeError as exc:
        # Preserve the query-router HTTP contract: the routes layer catches
        # ResultTooLargeError specifically.
        raise ResultTooLargeError(str(exc)) from exc
