"""Bind published Named Lists before disclosing or expanding them."""
from __future__ import annotations

import time
from collections.abc import Callable, Collection
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar

import httpx
from fastapi import HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.db.models import Model
from shared.db.session import isolated_tenant_session
from shared.db.transaction_release import release_read_only_transaction
from shared.middleware.internal_bypass import internal_request_headers
from shared.saved_query import saved_query_over_model, saved_query_persona_relations
from shared.schemas.domains.governance_advanced import NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL
from shared.semantic.named_set_binding import NamedSetSurface, build_probe_for_named_set
from shared.semantic.named_set_deadline import (
    NAMED_SET_DEADLINE_HEADER, binding_deadline, deadline_timeout, lookup_deadline, received_deadline,
)
from src.api.query_failure_log import logger
from src.params.named_list_resolver import DYNAMIC_BUILDER_TYPES, refresh_probe_sql


_active_probes: ContextVar[frozenset[tuple[str, str]]] = ContextVar(
    "active_named_list_probes", default=frozenset(),
)
_lookup_deadline: ContextVar[float | None] = ContextVar("named_list_lookup_deadline", default=None)
# Proof outcomes live exactly as long as one lookup budget: a request, one
# batch statement, or one nested probe. A statement that consults the same
# list twice (parameter binding, then Named Query resolution) spends its
# budget on one proof; another statement or a narrower nested budget starts
# with no recorded outcomes.
_proof_outcomes: ContextVar[dict | None] = ContextVar("named_list_proof_outcomes", default=None)


@contextmanager
def named_list_lookup_budget(deadline: float | None):
    token = _lookup_deadline.set(deadline)
    outcomes = _proof_outcomes.set({})
    try:
        yield
    finally:
        _proof_outcomes.reset(outcomes)
        _lookup_deadline.reset(token)


def _proof_identity(model, persona, principal, query_scope, bearer: str) -> tuple:
    """Everything a list proof's verdict depends on, apart from the list key."""
    scope = tuple(
        repr(getattr(query_scope, field, None))
        for field in ("fact_group_id", "model_fact_groups", "model_personas", "session_vars")
    )
    return (
        str(getattr(model, "id", None)), str(getattr(model, "deployed_version_id", None)),
        getattr(model, "deploy_epoch", None), str(getattr(persona, "id", None)),
        repr(principal), scope, bearer,
    )


async def named_list_request_budget(request: Request):
    """Share the lookup budget across all parameter and Named Query probes."""
    upstream = received_deadline(request.headers.get(NAMED_SET_DEADLINE_HEADER))
    timeout = float(system_snapshot_get("gateway.router_client_timeout_medium"))
    with named_list_lookup_budget(lookup_deadline(timeout, upstream)):
        yield


def reserve_named_list_proofs(slots: int) -> Callable[[], float]:
    """Start equal proof windows within the current lookup budget."""
    start = time.time()
    timeout = float(system_snapshot_get("gateway.router_client_timeout_medium"))
    deadline = lookup_deadline(timeout, _lookup_deadline.get())
    seconds = max(0.0, deadline - start) / slots

    def start_proof() -> float:
        # Each slot reserves time for cleanup and the reply. Unused time
        # does not extend another slot.
        return binding_deadline(seconds, deadline)

    return start_proof


async def calculated_list_sql(nlist, model, db) -> str | None:
    sql = refresh_probe_sql(nlist)
    if not sql:
        return None
    slug = getattr(model, "slug", "") or ""
    return saved_query_over_model(
        sql, slug,
        persona_relation_names=await saved_query_persona_relations(getattr(model, "id", None), slug, db),
    )


async def bind_sql_lists(
    lists, *, model, shape, db, persona, principal, query_scope,
    require_verdicts: bool = False, bearer: str = "", deadline: float | None = None,
) -> set[str]:
    from src.api.named_object_routes import (
        _DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL,
        _bind_named_object_for_persona,
    )

    surface = NamedSetSurface.from_objects(shape.dimensions, shape.measures, shape.hierarchy_rows)
    visible: set[str] = set()
    for nlist in lists:
        name = nlist.name
        key = (str(model.id), name.lower())
        active = _active_probes.get()
        if key in active:
            continue
        if deadline is not None and time.time() >= deadline:
            break
        # Cancellation can invalidate a database transaction. Keep a timed
        # proof off the caller's session, including its recursive bind work.
        tenant_id = db.info.get("tenant_id") if isinstance(db, AsyncSession) else None
        isolate = deadline is not None and tenant_id
        session = isolated_tenant_session(tenant_id) if isolate else nullcontext(db)
        token = _active_probes.set(active | {key})
        verdict = None
        try:
            with named_list_lookup_budget(deadline):
                async with deadline_timeout(deadline), session as probe_db:
                    if isolate:
                        probe_model = await probe_db.get(Model, model.id)
                        if probe_model is None or (
                            probe_model.deployed_version_id, probe_model.deploy_epoch
                        ) != (model.deployed_version_id, model.deploy_epoch):
                            continue
                    if nlist.builder_type in DYNAMIC_BUILDER_TYPES:
                        sql = await calculated_list_sql(nlist, model, probe_db)
                    else:
                        sql = build_probe_for_named_set(nlist.definition or {}, surface, model.slug)
                    if sql and (deadline is None or time.time() < deadline):
                        verdict = await _bind_named_object_for_persona(
                            str(model.id), probe_db, persona, sql, principal, query_scope,
                            require_verdicts=require_verdicts, bearer=bearer,
                        )
        except Exception as exc:
            if not require_verdicts:
                logger.warning("Named List proof unavailable for model %s", model.id, exc_info=True)
                continue
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(
                status_code=503, detail=_DEPLOY_AUTHORITY_CATALOGUE_UNAVAILABLE_DETAIL,
            ) from exc
        finally:
            _active_probes.reset(token)
        if verdict is not None and (deadline is None or time.time() < deadline):
            visible.add(name)
    return visible


async def bind_referenced_named_lists(
    keys: Collection[str], *, deployed_lists, model, shape, db, persona, principal,
    query_scope, bearer: str,
) -> dict:
    """Resolve placeholder identities only through admitted definitions."""
    if not keys:
        return {}
    outcomes = _proof_outcomes.get()
    if outcomes is None:
        outcomes = {}
    identity = _proof_identity(model, persona, principal, query_scope, bearer)
    admitted = {}
    pending = []
    for key in sorted(keys):
        recorded = outcomes.get((identity, key))
        if recorded is None:
            pending.append(key)
        elif recorded and key in deployed_lists:
            admitted[key] = deployed_lists[key]
    if not pending:
        return admitted
    # Reserve against the submitted namespace before resolving any candidate.
    # Absent names are recorded like present ones, so what is still pending
    # never depends on which names exist.
    start_proof = reserve_named_list_proofs(len(pending))
    # Nested proofs may wait on Model Service. Release the reader's
    # transaction before dispatch, regardless of which names are present.
    await release_read_only_transaction(db)
    # The caller has already established the deployed authority. Dispatch
    # known candidates by kind, then admit only definitions their owner proves.
    for key in pending:
        entry = deployed_lists.get(key)
        if entry is None:
            outcomes[(identity, key)] = False
            continue
        deadline = start_proof()
        if time.time() >= deadline:
            break
        if entry.list_type == "sql_fixed":
            visible = await bind_sql_lists(
                [entry], model=model, shape=shape, db=db, persona=persona, principal=principal,
                query_scope=query_scope, bearer=bearer, deadline=deadline,
            )
        else:
            visible = await bind_mdx_sets(
                model=model, db=db, persona=persona, bearer=bearer, query_scope=query_scope,
                references=(key.removeprefix("@"),), deadline=deadline,
            )
        # A proof that ran out of time withholds the list for the rest of
        # this budget as well; a later attempt would only have less time.
        outcomes[(identity, key)] = entry.name in visible
        if entry.name in visible:
            admitted[key] = entry
    return admitted


async def bind_mdx_sets(
    *, model, db, persona, bearer: str, query_scope,
    references: Collection[str] = (),
    require_verdicts: bool = False,
    deadline: float | None = None,
) -> set[str]:
    """Use the MDX owner's deployed catalogue, including its recursive bind.

    Strict callers require an authoritative catalogue response. Other callers
    withhold names when the catalogue is unavailable.
    """
    params = [
        ("sql_catalogue", "true"),
        ("expected_deployed_version_id", str(model.deployed_version_id)),
    ]
    if persona is not None:
        params.append(("persona_id", str(persona.id)))
    if query_scope:
        if query_scope.fact_group_id:
            params.append(("fact_group_id", query_scope.fact_group_id))
        params.extend(("model_fact_group", f"{mid}:{gid}") for mid, gid in (query_scope.model_fact_groups or {}).items())
        params.extend(("model_persona", f"{mid}:{pid}") for mid, pid in (query_scope.model_personas or {}).items())
    params.extend(("reference_name", name) for name in references)
    url = f"{get_settings().MODEL_SERVICE_URL}/api/v1/projects/{model.project_id}/models/{model.id}/named-sets"
    try:
        if not bearer or not model.deployed_version_id:
            raise ValueError("Missing caller or deployment for Named Set binding")
        timeout = float(system_snapshot_get("gateway.router_client_timeout_medium"))
        headers = {"Authorization": f"Bearer {bearer}", **internal_request_headers()}
        if deadline is not None:
            headers[NAMED_SET_DEADLINE_HEADER] = str(deadline)
        async with deadline_timeout(deadline):
            await release_read_only_transaction(db)
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(url, params=params, headers=headers)
        if response.status_code == 409 and require_verdicts:
            raise HTTPException(status_code=409, detail=NAMED_SET_DEPLOYMENT_CONFLICT_DETAIL)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("name"), str)
            or not row["name"].strip() or row.get("persona_visible") is not True
            for row in payload
        ):
            raise ValueError("Invalid Named Set catalogue response")
        return {row["name"] for row in payload}
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        if not require_verdicts:
            return set()
        raise HTTPException(status_code=503, detail="Governed compatibility unavailable") from exc
