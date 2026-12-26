"""Measure a model slice through the existing governed maintenance query path."""
from __future__ import annotations

from shared.auth.service_principal import (
    BUILD_SERVICE_ROLE, SCOPE_POCKET_REFRESH, create_service_access_token,
)
from shared.config.settings import get_settings
from shared.governed_router import execute_maintenance_query
from shared.pocket.predicate_sql import pocket_count_sql, render_pocket_sql


def _mint_service_token(tenant_id: str) -> str:
    return create_service_access_token(
        principal="pocket-refresh", tenant_id=tenant_id, role=BUILD_SERVICE_ROLE,
        ttl_minutes=5, scopes=[SCOPE_POCKET_REFRESH],
    )


async def count_pocket_rows(model_id, model_slug, predicates, *, tenant_id, fact_group_id=None):
    return await count_pocket_sql_rows(
        model_id, render_pocket_sql(model_slug, predicates),
        tenant_id=tenant_id, fact_group_id=fact_group_id,
    )


async def count_pocket_sql_rows(model_id, defining_sql, *, tenant_id, fact_group_id=None,
                                bearer_token: str | None = None):
    """Row count of a pocket's defining SQL under the identity that builds it
    (pocket refresh), so a caller's row security cannot shrink it (Bug-13307)."""
    if not tenant_id:
        raise ValueError("Pocket cardinality requires the owning tenant context")
    sql = pocket_count_sql(defining_sql, "__pocket_rows")
    rows, _columns = await execute_maintenance_query(model_id, sql, bearer_token or _mint_service_token(tenant_id),
        router_url=get_settings().QUERY_ROUTER_URL,
        **({"fact_group_id": fact_group_id} if fact_group_id is not None else {}))
    if len(rows) != 1 or isinstance(rows[0].get("__pocket_rows"), bool):
        raise ValueError("Pocket cardinality did not return one measured row count")
    value = rows[0].get("__pocket_rows")
    if value is None or int(value) != value or int(value) < 0:
        raise ValueError("Pocket cardinality returned an invalid row count")
    return int(value)
