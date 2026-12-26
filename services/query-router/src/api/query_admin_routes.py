"""Query rewrite diagnostics and cache eviction routes."""
from __future__ import annotations

import uuid as _owner_uuid
from typing import Optional

import sqlalchemy as _owner_sqlalchemy
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession

import shared.db.session as _owner_db_session
import src.api.query_cache as query_cache
import src.params.named_list_resolver as params_named_list_resolver
import src.rewrite.join_graph_cache as join_graph_cache
import src.routing.named_query_resolver as routing_named_query_resolver
from shared.auth.middleware import (
    CurrentUser,
    require_service_scope_or_tenant_admin,
    require_tenant_admin,
)
from shared.auth.service_principal import SCOPE_CACHE_EVICT
from shared.db.models import Model, QueryLog
from src.api.query_contracts import QueryRewriteRow, QueryRewritesResponse
from src.api.query_route import QueryRoute

router = APIRouter(route_class=QueryRoute)


@router.get("/diagnostics/query-rewrites", response_model=QueryRewritesResponse)
async def list_query_rewrites(
    current_user: CurrentUser = Depends(require_tenant_admin),
    model_id: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> QueryRewritesResponse:
    """Distinct (raw, rewritten) query pairs from this tenant's query_logs.

    Surfaces what the rewriter actually produced so silent-drop bugs
    (e.g. Bug-102 — column-vs-column WHERE dropped during rewrite)
    can be caught by inspection. Tenant-scoped: a tenant_admin sees
    only their own tenant's logs; system_admin sees the tenant they
    authenticated against.
    """
    async for db in _owner_db_session.get_tenant_db(current_user.tenant_id):
        return await _handle_query_rewrites(db, model_id=model_id, limit=limit)


@router.delete(
    "/cache/models/{model_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def evict_model_cache(
    model_id: str,
    current_user: CurrentUser = Depends(require_service_scope_or_tenant_admin(SCOPE_CACHE_EVICT)),
) -> None:
    """Evict all cached state for a model. Called by model-service after deploy."""
    try:
        model_uuid = _owner_uuid.UUID(model_id)
    except ValueError:
        return
    async for db in _owner_db_session.get_tenant_db(current_user.tenant_id):
        if await db.get(Model, model_uuid) is not None:
            await _evict_model_caches(str(model_uuid))
        return


async def _evict_model_caches(model_id: str) -> None:
    """Clear the process-local caches for an authorized model.

    F-006-05: in addition to the result cache, evict the in-process join-graph
    cache (tables/joins/columns, 60s TTL). A deploy can change the model's
    tables, joins, or physical column names; without this, queries could be
    rewritten against the previous model graph for up to the TTL window after a
    deploy — contradicting the immutable-deploy contract and risking join
    errors or stale physical names. The cache is per-replica (an in-process
    dict), so this clears the calling replica immediately. Cross-replica
    correctness does NOT depend on this call or on the TTL (Bug-8273): the cache
    is keyed by (model_id, deployed epoch), so every other replica self-heals on
    its FIRST post-deploy query — inserting the new deployment's key evicts that
    replica's superseded entries. The 60s TTL is only a memory bound, not the
    correctness mechanism, as documented on ``join_graph_cache``.
    """
    query_cache._cache.evict_model(model_id)
    join_graph_cache.invalidate_join_graph_cache(model_id)
    # F-003-14 / F-004-17: evict the versioned binder and routing caches too.
    # They are keyed by (model_id, deployed_version_id) so they self-invalidate
    # on the next query after a deploy, but evicting here drops the stale entry
    # on the calling replica immediately (matches the join-graph cache contract).
    from src.semantic.snapshot_resolver import invalidate as _invalidate_snapshot_cache
    from src.routing.aggregate_matcher import invalidate_canonical_dim_cache
    from src.routing.aggregate_population import (
        invalidate_aggregate_population_cache,
    )
    from src.routing.pocket_matcher import (
        invalidate_model_join_graph_cache,
        invalidate_model_table_cache,
    )
    _invalidate_snapshot_cache(model_id)
    invalidate_canonical_dim_cache(model_id)
    # Bug-7000: evict the pocket model-table identifier cache so a
    # deploy that changes tables/aliases is reflected immediately.
    invalidate_model_table_cache(model_id)
    # Bug-8580: same for the pocket row-population join graph. A DEPLOYED
    # model's cache key carries the deploy pointer and self-invalidates, but an
    # UNDEPLOYED model keys on (id, "", 0) — without this, changing a join from
    # ``left`` to ``inner`` would keep the pocket route open on the previous,
    # now-wrong population proof for up to the cache TTL.
    invalidate_model_join_graph_cache(model_id)
    # Bug-8664: and the AGGREGATE half of the same proof. Its object index maps
    # each grain dimension / measure to its owning relation, and for an
    # UNDEPLOYED model it reads LIVE rows under the same (id, "", 0) key — so
    # re-binding a measure's source column to another relation would otherwise
    # keep an under-estimated plan bound, and therefore an unearned population
    # proof, cached for the full TTL. Same exposure, same eviction.
    invalidate_aggregate_population_cache(model_id)
    # Bug-9393: the two SNAPSHOT-BACKED @-namespace caches. Both key on the
    # deploy pointer and self-heal on the next post-deploy query, so this is
    # residual-window hygiene rather than the correctness mechanism — the same
    # contract as the join-graph cache above. They were the only deploy-scoped
    # query-router caches missing from this list, which is exactly how a
    # cache goes unevicted: the list is hand-maintained and nothing enumerates
    # it. L2-F3: the enumeration this comment claimed did not exist until it was
    # written — it is
    # ``tests/test_snapshot_authority_serving.py::
    # test_evict_model_cache_calls_discovered_module_invalidators``, which scans
    # this service's ``src`` tree for every module-level ``invalidate*(model_id)``
    # and asserts each one is called from here. A new invalidator whose shape it
    # does not recognise fails the suite rather than being skipped. The separate
    # test_deploy_endpoint_evicts_only_models_in_the_callers_tenant drives
    # the actual endpoint for ResultCache.evict_model outside that name scan.
    params_named_list_resolver.invalidate_named_list_cache(model_id)
    routing_named_query_resolver.invalidate_named_query_cache(model_id)
    # Bug-9885: the per-model aggregate inventory. Unlike the caches above it
    # is not keyed on the deploy pointer — aggregates are LIVE state — so it
    # re-reads a cheap identity on every load and rehydrates on any change,
    # including a deploy or revert. Evicting here advances the plain
    # process-local invalidation epoch; each request session then misses its
    # own entry on the next load.
    from src.semantic.binder import invalidate_aggregate_inventory
    invalidate_aggregate_inventory(model_id)


async def _handle_query_rewrites(
    db: AsyncSession,
    *,
    model_id: Optional[str],
    limit: int,
) -> QueryRewritesResponse:
    stmt = (
        _owner_sqlalchemy.select(
            QueryLog.model_id,
            QueryLog.query_fingerprint,
            QueryLog.raw_query,
            QueryLog.rewritten_query,
            QueryLog.route_type,
            func.count(QueryLog.id).label("hit_count"),
            func.max(QueryLog.created_at).label("last_seen"),
            func.min(QueryLog.created_at).label("first_seen"),
        )
        .group_by(
            QueryLog.model_id,
            QueryLog.query_fingerprint,
            QueryLog.raw_query,
            QueryLog.rewritten_query,
            QueryLog.route_type,
        )
        .order_by(func.max(QueryLog.created_at).desc())
        .limit(limit)
    )
    if model_id:
        try:
            model_uuid = _owner_uuid.UUID(model_id)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"model_id must be a UUID; got {model_id!r}",
            )
        stmt = stmt.where(QueryLog.model_id == model_uuid)

    result = await db.execute(stmt)
    rows: list[QueryRewriteRow] = []
    for row in result.all():
        rows.append(
            QueryRewriteRow(
                model_id=str(row.model_id) if row.model_id else None,
                query_fingerprint=row.query_fingerprint,
                raw_query=row.raw_query,
                rewritten_query=row.rewritten_query,
                route_type=row.route_type,
                hit_count=int(row.hit_count),
                last_seen=row.last_seen.isoformat() if row.last_seen else "",
                first_seen=row.first_seen.isoformat() if row.first_seen else "",
            )
        )
    return QueryRewritesResponse(rows=rows)
