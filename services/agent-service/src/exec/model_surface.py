"""The field surface the query-router will actually accept for a caller.

Bug-9897 / persona-layering rule 4, audit row A45.

The agent used to ground its prompt on a catalogue narrowed by the
agent-service ``ProjectPersonaModelScope`` field lists, while every query it
issues is enforced by the query-router against the model ``Persona`` resolved
from the caller's own JWT. Two policies over two different objects: the planner
could be told a measure exists, plan around it, and discover only at a 403 that
the executor never had it. The rule is that a catalogue and its executor cannot
disagree, because both derive from the same authority.

This module asks ``GET /api/v1/models/{id}/field-surface`` for the names from
one non-executing persona star bind. The caller's own bearer resolves the same
persona and deployed shape as execution.

Fail closed: when the verdict cannot be obtained the model is reported as
unavailable and the caller drops it from the grounding catalogue rather than
grounding on an unverified list.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx

from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.middleware.internal_bypass import internal_request_headers

logger = logging.getLogger(__name__)
settings = get_settings()

# Bug-10098: each field-surface call occupies one tenant DB
# session on the query-router. The platform pool is TENANT_DB_POOL_SIZE
# (default 2, max 4, overflow 0). Unbounded gather of (models x 2) exhausted
# that pool and the agent then dropped every model as "unavailable". Stay
# strictly below the pool so other router work still has a slot.
_GROUNDING_POOL_RESERVE = 1


def _grounding_concurrency() -> int:
    pool = int(getattr(settings, "TENANT_DB_POOL_SIZE", 2) or 2)
    return max(1, pool - _GROUNDING_POOL_RESERVE)


# Bug-10277: statuses that say "try again", not "you may not". A model the
# router is merely too busy to answer for is not a model the caller lacks.
_TRANSIENT_STATUSES = frozenset({408, 429})


class RequestedGroupUnavailable(ValueError):
    """The owner did not serve a selected model/group; never use automatic."""


class ExecutorSurfaceUnavailable(RuntimeError):
    """The router could not give a verdict now (rate limit, overload, outage).

    Distinct from a permission denial, which drops the model fail-closed:
    grounding on a partial catalogue because the router was busy would let the
    planner answer from the wrong model or call a real field missing.
    """

    def __init__(self, model_ids: list[UUID], causes: list[str]):
        self.model_ids = model_ids
        self.causes = causes
        super().__init__(
            f"executor surface unavailable for {len(model_ids)} model(s): "
            + "; ".join(causes[:3])
        )


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return code in _TRANSIENT_STATUSES or code >= 500
    # Transport errors, timeouts and a malformed router reply are not verdicts.
    return True


@dataclass(frozen=True)
class ExecutorModelSurface:
    """What the executor will accept for one model, for one identity."""

    model_id: UUID
    measure_names: frozenset[str]
    dimension_names: frozenset[str]
    # The router's own grouping of this caller's fields by fact group, as returned.
    grouping: dict[str, Any] | None = None
    # The router's authoring-disclosure decision for this caller and resolved
    # persona: physical calendar tables, columns and derived-field SQL may be
    # shown only when it is True. Anything but an explicit True withholds.
    physical_metadata_disclosed: bool = False


def _router_error_detail(resp: httpx.Response) -> str:
    try:
        payload = resp.json()
    except ValueError:
        return (resp.text or "")[:500]
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail:
            return detail[:500]
        if isinstance(detail, dict):
            message = detail.get("message") or detail.get("detail")
            if isinstance(message, str) and message:
                return message[:500]
    return (resp.text or "")[:500]


async def _fetch_surface_names(
    client: httpx.AsyncClient,
    model_id: UUID,
    headers: dict[str, str],
    sem: asyncio.Semaphore,
    persona_id: str | None = None,
    model_personas: dict[str, str] | None = None,
    model_fact_groups: dict[str, str] | None = None,
) -> tuple[frozenset[str], frozenset[str], dict[str, Any] | None, bool]:
    url = (
        f"{settings.QUERY_ROUTER_URL}/api/v1/models/{model_id}/field-surface"
    )
    # Bug-10452: composite discovery probes operands on other models under the
    # conversation's choice for each of those models.
    params: list[tuple[str, str]] = [("persona_id", persona_id)] if persona_id else []
    params.extend(
        ("model_persona", f"{mid}:{pid}")
        for mid, pid in sorted((model_personas or {}).items())
        if pid and str(mid) != str(model_id)
    )
    if (model_fact_groups or {}).get(str(model_id)):
        params.append(("fact_group_id", model_fact_groups[str(model_id)]))
    params.extend(("model_fact_group", f"{mid}:{gid}")
                  for mid, gid in sorted((model_fact_groups or {}).items())
                  if gid and str(mid) != str(model_id))
    params.append(("include_physical_disclosure", "true"))
    async with sem:
        resp = await client.get(url, headers=headers, params=params)
    if resp.status_code >= 400:
        detail = _router_error_detail(resp)
        logger.warning(
            "Bug-10098: query-router %s for model %s returned HTTP %s: %s",
            "field-surface", model_id, resp.status_code, detail,
        )
        resp.raise_for_status()
    payload: Any = resp.json()
    if not isinstance(payload, dict):
        raise ValueError(
            f"query-router field-surface returned {type(payload).__name__}, not an object"
        )
    names = (payload.get("measure_names"), payload.get("dimension_names"))
    if any(not isinstance(values, list) or not all(
        isinstance(name, str) and name for name in values
    ) for values in names):
        raise ValueError("query-router field-surface returned invalid names")
    grouping = payload.get("grouping")
    return (
        frozenset(names[0]), frozenset(names[1]),
        grouping if isinstance(grouping, dict) else None,
        payload.get("physical_metadata_disclosed") is True,
    )


async def load_executor_surfaces(
    model_ids: list[UUID],
    jwt_token: str | None,
    model_personas: dict[str, str] | None = None,
    *,
    raise_on_transient: bool = False,
    model_fact_groups: dict[str, str] | None = None,
) -> dict[UUID, ExecutorModelSurface]:
    """Return the executor-accepted field surface per model, for this caller.

    A model is ABSENT from the result when the router refuses it (401/403/404
    and other client errors) or no bearer is available. The caller must treat
    an absent model as ungroundable and drop it -- an unverified catalogue is
    exactly the drift this closes.

    Bug-10277: a transient failure (408/429/5xx, transport error, timeout,
    malformed reply) is not a verdict. With ``raise_on_transient`` the call
    raises :class:`ExecutorSurfaceUnavailable` so the turn can say "busy, try
    again" instead of "no allow-listed models"; without it the model is dropped
    as before (the model picker keeps listing only verified models).
    """
    if not model_ids:
        return {}
    if not jwt_token:
        # No caller identity means no verdict, and a verdict is the whole
        # point: never fall back to the unnarrowed model surface.
        logger.warning(
            "Bug-9897: no bearer available to resolve the executor field "
            "surface; grounding %d model(s) as unavailable.", len(model_ids),
        )
        return {}
    # Bug-10277: grounding reads are service-to-service metadata hops made on
    # the caller's behalf. The internal header exempts them from the tenant's
    # headless query bucket; the caller's bearer still decides what is visible.
    headers = {"Authorization": f"Bearer {jwt_token}", **internal_request_headers()}
    surfaces: dict[UUID, ExecutorModelSurface] = {}
    transient: list[UUID] = []
    causes: list[str] = []
    sem = asyncio.Semaphore(_grounding_concurrency())
    timeout = system_snapshot_get("metadata.field_surface_timeout_seconds")
    async with httpx.AsyncClient(timeout=timeout) as client:
        results = await asyncio.gather(
            *(
                _fetch_surface_names(
                    client, mid, headers, sem, (model_personas or {}).get(str(mid)),
                    model_personas, model_fact_groups,
                )
                for mid in model_ids
            ),
            return_exceptions=True,
        )
    for model_id, result in zip(model_ids, results):
        # Bug-10098: name the exception type -- a timeout's str() is empty.
        reason = (
            f"{type(result).__name__}: {result}"
            if isinstance(result, BaseException) else ""
        )
        if isinstance(result, BaseException) and _is_transient(result):
            logger.warning(
                "Bug-10277: executor field surface for model %s is temporarily "
                "unavailable (%s).", model_id, reason,
            )
            transient.append(model_id)
            causes.append(reason[:200])
            continue
        if isinstance(result, BaseException):
            logger.warning(
                "Bug-9897: could not resolve the executor field surface for "
                "model %s (%s); dropping it from the grounding catalogue.",
                model_id, reason,
            )
            continue
        measures, dimensions, grouping, physical_disclosed = result
        surfaces[model_id] = ExecutorModelSurface(
            model_id=model_id,
            measure_names=measures,
            dimension_names=dimensions,
            grouping=grouping,
            physical_metadata_disclosed=physical_disclosed,
        )
    if transient and raise_on_transient:
        raise ExecutorSurfaceUnavailable(transient, causes)
    return surfaces
