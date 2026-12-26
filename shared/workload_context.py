"""Identity and execution evidence for recorded workload contexts."""
from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator, Collection
from contextlib import aclosing
from uuid import UUID

from sqlalchemy import ColumnElement, Row, String, cast, column, func, literal, select
from sqlalchemy.dialects.postgresql import ARRAY, UUID as PGUUID
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import QueryLog, RouteLog
from shared.fingerprint_saving import executed_route_filters


def workload_context_key(run) -> str:
    """All recorded inputs read by the router's workload load/rebind and bind-fact check.

    The model and fingerprint are fixed by the enclosing shape. Current policy,
    persona defaults and deployed version are common to this planning request.
    """
    detail = run.binding_facts if isinstance(run.binding_facts, dict) else None
    bind = None
    if detail is not None:
        bind = {field: detail.get(field) for field in (
            "input_dialect", "relation_aliases", "resolved_dimensions",
            "resolved_measures", "caller", "principal",
        )}
        bind["fact_group_id"] = {
            "present": "fact_group_id" in detail,
            "value": detail.get("fact_group_id"),
        }
    context = json.dumps({
        "raw_query": run.raw_query,
        "protocol": run.protocol,
        "user_identity": run.user_identity,
        "fact_group_id": run.fact_group_id,
        "bind": bind,
    }, sort_keys=True, separators=(",", ":"), default=str)

    digest = hashlib.sha256(context.encode()).hexdigest()
    return f"{run.query_fingerprint}:{run.persona_id or ''}:{digest}"


def workload_context_scope(key: str) -> tuple[str, UUID | None]:
    """Read the searchable scope of a context key persisted in a lifecycle event."""
    fingerprint, persona, digest = key.rsplit(":", 2)
    if not fingerprint or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("Invalid workload context key")
    return fingerprint, UUID(persona) if persona else None


def workload_runs(model_id: UUID):
    return select(
        QueryLog.id.label("query_log_id"), QueryLog.query_fingerprint,
        QueryLog.created_at, QueryLog.route_type,
        QueryLog.aggregate_id, QueryLog.execution_ms, QueryLog.required_grain,
        QueryLog.requires_exact_grain, QueryLog.fact_group_id, QueryLog.persona_id,
        QueryLog.security_rules_applied, QueryLog.raw_query, QueryLog.protocol,
        QueryLog.user_identity,
        RouteLog.detail.label("binding_facts"),
        func.count().over(partition_by=QueryLog.id).label("bind_rows"),
    ).outerjoin(RouteLog, (RouteLog.query_log_id == QueryLog.id) & (RouteLog.route_stage == "bind")).where(
        QueryLog.model_id == model_id,
        QueryLog.status == "success",
        QueryLog.execution_ms.is_not(None),
        *executed_route_filters(include_split_parts=True),
    )


async def context_runs(
    db: AsyncSession, model_id: UUID, keys: Collection[str], *filters: ColumnElement[bool],
    extra_columns: tuple[ColumnElement, ...] = (),
) -> AsyncIterator[tuple[str, Row]]:
    """Stream route evidence, newest first, for the exact recorded contexts.

    Filter by indexed query identity in PostgreSQL before comparing bind
    evidence. Ambiguous evidence is exposed so it cannot prove retirement.
    """
    if not keys:
        return
    async with aclosing(workload_scope_runs(
        db, model_id, {workload_context_scope(key) for key in keys}, *filters,
        extra_columns=extra_columns,
    )) as rows:
        async for row in rows:
            key = workload_context_key(row)
            if key in keys:
                yield key, row


async def workload_scope_runs(
    db: AsyncSession, model_id: UUID, scopes: Collection[tuple[str, UUID | None]],
    *filters: ColumnElement[bool],
    extra_columns: tuple[ColumnElement, ...] = (),
) -> AsyncIterator[Row]:
    """Stream executed runs for exactly the recorded fingerprint and persona scopes.

    The scopes travel as two parallel arrays joined as one relation, so the
    statement has the same two parameters for any number of scopes and keeps
    one newest-first order. A NULL persona pairs only with a NULL persona.
    """
    unique = sorted(set(scopes), key=lambda scope: (scope[0], str(scope[1] or "")))
    if not unique:
        return
    fingerprints = ARRAY(String())
    personas = ARRAY(PGUUID(as_uuid=True))
    scope = func.unnest(
        cast(literal([fingerprint for fingerprint, _ in unique], fingerprints), fingerprints),
        cast(literal([persona for _, persona in unique], personas), personas),
    ).table_valued(
        column("query_fingerprint", String()), column("persona_id", PGUUID(as_uuid=True)),
    ).render_derived(name="workload_scope")
    statement = workload_runs(model_id).add_columns(*extra_columns).join(
        scope,
        (QueryLog.query_fingerprint == scope.c.query_fingerprint)
        & QueryLog.persona_id.is_not_distinct_from(scope.c.persona_id),
    ).where(*filters).order_by(
        QueryLog.created_at.desc(), QueryLog.id.desc(),
    )
    result = await db.stream(statement.execution_options(yield_per=256))
    try:
        async for row in result:
            yield row
    finally:
        await result.close()
