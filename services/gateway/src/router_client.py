"""
HTTP clients for query-router and model-service.

query-router  -- POST /api/v1/execute
model-service -- GET  /api/v1/projects/{pid}/models
                GET  /api/v1/projects/{pid}/models/{mid}
                GET  /api/v1/projects/{pid}/models/{mid}/measures
                GET  /api/v1/projects/{pid}/models/{mid}/dimensions
                GET  /api/v1/projects/{pid}/models/{mid}/hierarchies
                GET  /api/v1/projects/{pid}/models/{mid}/hierarchies/with-levels
                GET  /api/v1/projects/{pid}/models/{mid}/hierarchies/{hid}/preview
                POST /api/v1/auth/login   (username/password -> JWT)
"""
from __future__ import annotations

import asyncio
import contextvars
import copy
import functools
import hashlib
import json
import logging
import math
import os
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

import httpx
from limits.storage import MemoryStorage

from shared.webhooks.redact import scrub_url_from_text
from shared.config.bootstrap import (
    resolve_system_env_default_int,
    system_snapshot_get,
)
from shared.config.settings import get_settings
from shared.middleware.internal_bypass import (
    LOGIN_CLIENT_ADDRESS_HEADER,
    gateway_query_admission_headers,
    internal_request_headers,
)
from shared.metrics import RATE_LIMIT_REJECTIONS
from shared.middleware.rate_limit_storage_deadline import storage_operation_deadline
from shared.middleware.rate_limiter import (
    build_limiter,
    charge_tenant_query,
    rate_limit_retry_after_seconds,
)
from shared.auth.jwt import decode_access_token
from shared.catalog_naming import KPI_FIELD_PREFIX
from shared.auth.service_principal import (
    SCOPE_KPI_CATALOGUE_FRESHNESS, create_service_access_token,
)
from shared.semantic.graph_order import is_fact_table
from shared.semantic.named_set_deadline import NAMED_SET_DEADLINE_HEADER, deadline_timeout, lookup_deadline
from src.async_singleflight import run_singleflight
from src.request_timing import gateway_elapsed_headers
from shared.auth.pat import is_pat_scheme
from src.dax import credential_cache, member_cache

logger = logging.getLogger(__name__)
settings = get_settings()

# The fact group named by the catalogue of the current request, if any.
xmla_catalog_fact_group: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "xmla_catalog_fact_group", default=None,
)
# Optional XMLA URL context lives only for this request (including its child
# tasks). The router/model-service, not the gateway, validates group coverage.
xmla_query_scope: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(
    "xmla_query_scope", default={},
)
admitted_query_bearer: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "admitted_query_bearer", default=None,
)


def _router_query_headers(jwt_token: str) -> dict[str, str]:
    authorization = f"Bearer {jwt_token}"
    headers = {"Authorization": authorization}
    if jwt_token and jwt_token == admitted_query_bearer.get():
        headers.update(gateway_query_admission_headers(authorization))
    return headers


def query_scope_cache_identity() -> str:
    scope = xmla_query_scope.get()
    return json.dumps(scope, sort_keys=True, separators=(",", ":")) if scope else ""


def _query_scope_body(
    model_id: str | None = None, *, pin_deployment: bool = False,
) -> dict[str, Any]:
    scope = xmla_query_scope.get()
    if not scope:
        return {}
    home = scope.get("model_id")
    groups = scope.get("model_fact_groups") or {}
    group = scope.get("fact_group_id") if model_id is None or model_id == home else None
    group = group or groups.get(model_id or home)
    version = (scope.get("deployed_versions") or {}).get(model_id or home) if pin_deployment else None
    return {
        **({"fact_group_id": group} if group else {}),
        **({"model_fact_groups": dict(groups)} if groups else {}),
        **({"model_personas": dict(scope["model_personas"])} if scope.get("model_personas") else {}),
        **({"expected_deployed_version_id": version} if version else {}),
    }


def _query_scope_params(model_id: str | None = None) -> dict[str, Any]:
    body = _query_scope_body(model_id, pin_deployment=True)
    version = body.get("expected_deployed_version_id")
    return {
        **({"fact_group_id": body["fact_group_id"]} if body.get("fact_group_id") else {}),
        **({"model_fact_group": [f"{m}:{g}" for m, g in body["model_fact_groups"].items()]} if body.get("model_fact_groups") else {}),
        **({"model_persona": [f"{m}:{p}" for m, p in body["model_personas"].items()]} if body.get("model_personas") else {}),
        **({"expected_deployed_version_id": version} if version else {}),
    }

# The router remains the durable field authority. A BI client sends hundreds of
# catalogue requests while the user adds one filter, so an answer is reused for
# as long as nothing it depends on has changed. Each request first reads the
# model's live revision (deployment, security, persona policy and principal);
# that revision, the token hash, persona and version form the key. The metadata
# listing is reused under the same revision and for the same time. Callers
# without a live revision read the router directly.
_FIELD_SURFACE_CACHE_MAX = 2048
_field_surface_cache: dict[tuple[str, ...], tuple[float, dict[str, Any]]] = {}


async def _batch_binding(
    model_id: str, statements: list[str], jwt_token: str, *,
    persona_id: str | None, deployed_version_id: str | None,
    require_verdicts: bool, **options: bool,
) -> tuple[dict[str, Any], list[bool]]:
    body = {
        "model_id": str(model_id), "statements": statements,
        "persona_id": persona_id, "require_verdicts": require_verdicts,
        **_query_scope_body(model_id), **options,
    }
    scoped_version = _query_scope_params(model_id).get("expected_deployed_version_id")
    if deployed_version_id and scoped_version and str(deployed_version_id) != scoped_version:
        raise ValueError("Conflicting deployed version pins for binding")
    if deployed_version_id or scoped_version:
        body["expected_deployed_version_id"] = str(deployed_version_id or scoped_version)
    timeout = _t_long()
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(
            f"{settings.QUERY_ROUTER_URL}/api/v1/explain/batch", json=body,
            headers={
                "Authorization": f"Bearer {jwt_token}",
                NAMED_SET_DEADLINE_HEADER: str(lookup_deadline(timeout)),
            },
        )
        response.raise_for_status()
    payload = response.json()
    verdicts = payload.get("verdicts")
    if not isinstance(verdicts, list) or len(verdicts) != len(statements) or any(
        type(verdict) is not bool for verdict in verdicts
    ):
        raise ValueError("Invalid query-router binding verdict")
    return payload, verdicts


async def bind_query_statements(
    model_id: str, statements: list[str], jwt_token: str, *,
    persona_id: str | None = None, deployed_version_id: str | None = None,
    saved_item: bool = False,
) -> bool:
    """Ask the existing nonexecuting owner for explicit-read approval."""
    payload, verdicts = await _batch_binding(
        model_id, statements, jwt_token, persona_id=persona_id,
        deployed_version_id=deployed_version_id, require_verdicts=not saved_item,
        **({"saved_item": True} if saved_item else {}),
    )
    return (not saved_item or payload.get("saved_item") is True) and all(verdicts)


async def bound_join_key_fields(
    model_id: str, statements: list[str], jwt_token: str, *,
    persona_id: str | None = None, deployed_version_id: str,
) -> list[dict[str, Any]]:
    """Read logical field metadata only for successfully bound join-key projections."""
    payload, verdicts = await _batch_binding(
        model_id, statements, jwt_token, persona_id=persona_id,
        deployed_version_id=deployed_version_id, require_verdicts=True,
        include_join_key_fields=True,
    )
    fields = payload.get("join_key_fields")
    if not isinstance(fields, list) or len(fields) != len(statements):
        raise ValueError("Invalid query-router join-key metadata")
    result = []
    for approved, field in zip(verdicts, fields, strict=True):
        if field is None:
            continue
        if (not approved or not isinstance(field, dict)
                or field.get("kind") not in ("measure", "dimension")
                or not isinstance(field.get("name"), str)):
            raise ValueError("Invalid query-router join-key metadata")
        result.append(field)
    return result


async def source_orders_text_ignoring_case(
    model_id: str, statement: str, fields: list[str], jwt_token: str, *,
    persona_id: str | None = None,
) -> bool:
    """The router's verdict (Bug-13175): does the source of ``statement`` order
    and group its text ``fields`` as a DAX answer does, ignoring letter case?

    The router binds the statement without running it and reads the source
    connection's measured behaviour profile and column collations
    (constitution 4.17). A refusal of the request is not a proof: False.
    """
    body = {
        "model_id": str(model_id), "statement": statement, "fields": list(fields),
        "persona_id": persona_id, **_query_scope_body(model_id),
    }
    version = _query_scope_params(model_id).get("expected_deployed_version_id")
    if version:
        body["expected_deployed_version_id"] = version
    async with httpx.AsyncClient(timeout=_t_long()) as client:
        response = await client.post(
            f"{settings.QUERY_ROUTER_URL}/api/v1/explain/text-order", json=body,
            headers={"Authorization": f"Bearer {jwt_token}"},
        )
    if response.status_code >= 400:
        logger.info("Text order not proven for model %s: HTTP %s", model_id, response.status_code)
        return False
    return response.json().get("ignores_case") is True


async def get_model_field_surface(
    model_id: str,
    jwt_token: str,
    *,
    persona_id: str | None = None,
    deployed_version_id: str | None = None,
    freshness_key: str = "",
    include_measure_expressions: bool = False,
    include_jdbc_fields: bool = False,
) -> dict[str, Any]:
    """Read bound identities and hidden metadata with the deployed-version pin."""
    params: dict[str, str] = {}
    if persona_id:
        params["persona_id"] = persona_id
    scoped_params = _query_scope_params(model_id)
    scoped_version_id = scoped_params.get("expected_deployed_version_id")
    explicit_version_id = str(deployed_version_id) if deployed_version_id is not None else None
    if explicit_version_id and scoped_version_id and explicit_version_id != scoped_version_id:
        raise ValueError("Conflicting deployed version pins for field surface")
    expected_version_id = explicit_version_id or scoped_version_id
    params.update(scoped_params)
    if expected_version_id:
        # An explicit snapshot read must constrain the router request, not
        # merely label the gateway's cache entry.
        params["expected_deployed_version_id"] = expected_version_id
        params["include_glossary_descriptions"] = "true"
    if include_measure_expressions:
        params["include_measure_expressions"] = "true"
    if include_jdbc_fields:
        params["include_jdbc_fields"] = "true"
    key = None
    if (expected_version_id and freshness_key and not include_measure_expressions
            and not _metadata_cache_bypass.get()):
        key = (
            model_id, hashlib.sha256(jwt_token.encode()).hexdigest(),
            persona_id or "", str(expected_version_id),
            query_scope_cache_identity(), freshness_key, str(include_jdbc_fields),
        )
        cached = _field_surface_cache.get(key)
        if cached and cached[0] > time.monotonic():
            return copy.deepcopy(cached[1])
    url = f"{settings.QUERY_ROUTER_URL}/api/v1/models/{model_id}/field-surface"
    async with httpx.AsyncClient(timeout=_t_long()) as client:
        response = await client.get(
            url, headers={"Authorization": f"Bearer {jwt_token}"}, params=params,
        )
        response.raise_for_status()
    body = response.json()
    if expected_version_id and body.get("deployed_version_id") != expected_version_id:
        conflict = httpx.Response(
            409,
            json={"detail": "Deployed model changed; reload its field surface"},
            request=response.request,
        )
        raise httpx.HTTPStatusError(
            "Router returned a field surface for a different deployed version",
            request=response.request, response=conflict,
        )
    surface: dict[str, Any] = {
        kind: {str(value) for value in body[kind]}
        for kind in ("measures", "dimensions", "hierarchies", "hidden_measures", "hidden_dimensions")
    }
    surface["catalogue_hidden_measures"] = set(body.get("catalogue_hidden_measures") or ())
    if include_measure_expressions:
        surface["measure_expressions"] = body.get("measure_expressions") or {}
    if include_jdbc_fields:
        surface["jdbc_fields"] = body["jdbc_fields"]
    # Bug-11669: the bound field names, so SQL name resolution can tell an
    # input column from an output alias.
    surface["field_names"] = {
        str(value) for kind in ("measure_names", "dimension_names") for value in body.get(kind) or ()
    }
    if expected_version_id and body.get("glossary_descriptions"):
        surface["glossary_descriptions"] = body["glossary_descriptions"]
    if body.get("grouping") is not None:
        surface["grouping"] = copy.deepcopy(body["grouping"])
    if body.get("cacheable_with_model_revision") is False:
        surface["cacheable_with_model_revision"] = False
    if key is not None and body.get("cacheable_with_model_revision") is True:
        if len(_field_surface_cache) >= _FIELD_SURFACE_CACHE_MAX:
            oldest = min(_field_surface_cache, key=lambda item: _field_surface_cache[item][0])
            _field_surface_cache.pop(oldest, None)
        _field_surface_cache[key] = (time.monotonic() + _tenant_models_cache_ttl(), surface)
    return copy.deepcopy(surface)


def dimensions_from_field_surface(
    dimensions: list[dict[str, Any]], surface: dict[str, Any],
) -> list[dict[str, Any]]:
    """Protocol projection of ordinary and conformed router-admitted fields.

    Bindings and member domains stay in the query-router. In particular a
    gateway must not infer shared keys by unioning dimension/member metadata.

    A name is one field to SQL and MDX alike, so a conformed field that shares
    the name of a listed dimension is that dimension, visible if either is
    (Bug-19758).
    """
    result = [dimension for dimension in dimensions
              if str(dimension.get("id")) in surface["dimensions"]]
    identities = {str(dimension.get("id")) for dimension in result}
    by_name = {str(row.get("name") or "").casefold(): index for index, row in enumerate(result)}
    for field in (surface.get("grouping") or {}).get("conformed_dimensions") or []:
        own = by_name.get(str(field["name"]).casefold())
        if own is not None:
            result[own] = {**result[own], "is_hidden": False, "is_shared": True}
        elif str(field["id"]) not in identities:
            # Bug-11741: the declared time classification types its XMLA level.
            result.append({"id": field["id"], "name": field["name"],
                           "display_name": field["name"],
                           "data_type": field.get("data_type") or "text",
                           "time_grain": field.get("time_grain"),
                           "is_star_column": field.get("is_star_column", True),
                           "is_time_dim": field.get("is_time_dim") is True})
            identities.add(str(field["id"]))
    return result


# ---------------------------------------------------------------------------
# Bug-7745: per-query cumulative byte ceiling + per-tenant query rate limit
# ---------------------------------------------------------------------------

class QueryByteCeilingExceeded(Exception):
    """Raised when the query-router response payload exceeds the configured
    byte ceiling (GATEWAY_QUERY_BYTE_CEILING).  The gateway surfaces this as
    a typed error so the JDBC / XMLA client gets a clear rejection message
    rather than a truncated or corrupted result set."""

    def __init__(self, response_bytes: int, ceiling: int):
        self.response_bytes = response_bytes
        self.ceiling = ceiling
        super().__init__(
            f"Query response size ({response_bytes:,} bytes) exceeds the "
            f"configured byte ceiling ({ceiling:,} bytes). Narrow the query "
            f"(add filters, reduce columns, or add a LIMIT clause) to reduce "
            f"the result size."
        )


class GatewayQueryRateLimitExceeded(Exception):
    """A tenant exhausted a gateway query limit and must wait before retrying."""

    def __init__(self, retry_after_seconds: int):
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            f"Query rate limit exceeded. Try again in "
            f"{retry_after_seconds} seconds."
        )


# One limiter for both protocols. The shared engine expires counters after one
# minute and supports a shared store via RATE_LIMIT_STORAGE_URI.
_query_ingress_limiter = build_limiter()
_QUERY_INGRESS_ADMISSION_TIMEOUT_SECONDS = 1.0
_QUERY_INGRESS_STORAGE_TIMEOUT_SECONDS = 1.0
_QUERY_INGRESS_STORAGE_WORKERS = 4
_query_ingress_storage_slots = asyncio.Semaphore(_QUERY_INGRESS_STORAGE_WORKERS)
_query_ingress_storage_executor = ThreadPoolExecutor(
    max_workers=_QUERY_INGRESS_STORAGE_WORKERS, thread_name_prefix="query-ingress",
)


def _finish_query_ingress_storage_check(result: asyncio.Future) -> None:
    _query_ingress_storage_slots.release()
    if not result.cancelled():
        result.exception()


async def _shared_query_ingress_exhausted(tenant_id: str) -> bool:
    loop = asyncio.get_running_loop()
    storage_deadline: asyncio.Future[float] = loop.create_future()
    limiter = _query_ingress_limiter

    def charge() -> bool:
        deadline = time.monotonic() + _QUERY_INGRESS_STORAGE_TIMEOUT_SECONDS
        loop.call_soon_threadsafe(storage_deadline.set_result, deadline)
        with storage_operation_deadline(limiter.limiter.storage, deadline):
            return charge_tenant_query(limiter, tenant_id) is not None

    work = None
    try:
        async with asyncio.timeout(_QUERY_INGRESS_ADMISSION_TIMEOUT_SECONDS):
            await _query_ingress_storage_slots.acquire()
            try:
                work = _query_ingress_storage_executor.submit(charge)
            except Exception:
                _query_ingress_storage_slots.release()
                raise

            # Keep the slot until the synchronous call returns or queued work is cancelled.
            result = asyncio.wrap_future(work)
            result.add_done_callback(_finish_query_ingress_storage_check)
            deadline = await asyncio.shield(storage_deadline)
    except (TimeoutError, asyncio.CancelledError):
        if work is not None:
            work.cancel()
        raise

    async with asyncio.timeout(deadline - time.monotonic()):
        exhausted = await asyncio.shield(result)
        # A ready result can resume this task before the timeout callback runs.
        if time.monotonic() >= deadline:
            raise TimeoutError("Tenant query counter exceeded its storage deadline")
        return exhausted


async def check_gateway_query_ingress(tenant_id: str) -> None:
    """Charge one client query using the authenticated tenant identity."""
    try:
        limiter = _query_ingress_limiter
        if isinstance(limiter.limiter.storage, MemoryStorage):
            exhausted = charge_tenant_query(limiter, tenant_id) is not None
        else:
            exhausted = await _shared_query_ingress_exhausted(tenant_id)
    except Exception as exc:
        logger.exception("Tenant query ingress limiter check failed")
        raise GatewayQueryAdmissionUnavailable() from exc
    if exhausted:
        raise GatewayQueryRateLimitExceeded(rate_limit_retry_after_seconds())


_DEFAULT_BYTE_CEILING = 50 * 1024 * 1024   # 50 MiB
_DEFAULT_XMLA_TRANSPORT_RESPONSE_BYTE_LIMIT = 32 * 1024 * 1024
_DEFAULT_RATE_LIMIT_PER_MINUTE = 120


def _query_byte_ceiling() -> int:
    """Return the configured byte ceiling with three-tier resolution:
    an explicitly-stored hot-reloadable system value, then the
    ``GATEWAY_QUERY_BYTE_CEILING`` env/Settings field, then the registry
    default (50 MiB).

    Bug-8108 R2: the previous implementation read ``system_snapshot_get``,
    which folds the registry default in for an ABSENT stored value — so the
    advertised env override was unreachable whenever no system row existed
    (the common case). ``resolve_system_env_default_int`` consults the
    EXPLICIT stored value and rejects a negative env value.
    """
    return resolve_system_env_default_int(
        "gateway.query_byte_ceiling",
        settings.GATEWAY_QUERY_BYTE_CEILING,
        _DEFAULT_BYTE_CEILING,
    )


def _xmla_transport_response_byte_limit() -> int:
    """Return the downstream XMLA HTTP body limit from system or deployment config."""
    return resolve_system_env_default_int(
        "gateway.xmla_transport_response_byte_limit",
        settings.XMLA_TRANSPORT_RESPONSE_BYTE_LIMIT,
        _DEFAULT_XMLA_TRANSPORT_RESPONSE_BYTE_LIMIT,
    )


def _query_rate_limit_per_minute() -> int:
    """Return the configured per-tenant queries/minute with the same
    three-tier resolution as ``_query_byte_ceiling``: explicitly-stored
    system value, then ``GATEWAY_QUERY_RATE_LIMIT_PER_MINUTE`` env/Settings,
    then the registry default (120).

    Bug-8108 R2: shares the previously-dead env fallback fixed at the shared
    resolution level (``resolve_system_env_default_int``).
    """
    return resolve_system_env_default_int(
        "gateway.query_rate_limit_per_minute",
        settings.GATEWAY_QUERY_RATE_LIMIT_PER_MINUTE,
        _DEFAULT_RATE_LIMIT_PER_MINUTE,
    )


async def _post_query_response(
    client: httpx.AsyncClient, url: str, body: dict[str, Any], headers: dict[str, str],
) -> httpx.Response:
    """Read a query or drill-through response within the gateway's byte budget."""
    ceiling = _query_byte_ceiling()
    headers = {**headers, "Accept-Encoding": "identity"}
    async with client.stream("POST", url, json=body, headers=headers) as resp:
        # The router serves identity responses. Reject an unexpected encoding
        # before decoding, which could otherwise expand a chunk past the cap.
        encoding = resp.headers.get("Content-Encoding", "identity").strip().lower()
        if encoding != "identity":
            raise QueryRouterError("Query router returned an unsupported response encoding.", 502)
        content = bytearray()
        async for chunk in resp.aiter_bytes():
            total = len(content) + len(chunk)
            if ceiling > 0 and total > ceiling:
                logger.warning("Query response byte ceiling exceeded (%d > %d)", total, ceiling)
                raise QueryByteCeilingExceeded(total, ceiling)
            content.extend(chunk)
        return httpx.Response(resp.status_code, headers=resp.headers, content=bytes(content))


# -- Per-tenant token-bucket query rate limiter ----------------------------
# Semantics: burst up to ``capacity`` queries, sustained ``capacity`` per
# minute. Same pattern as the existing HEADLESS_RATE_LIMIT in
# ``query-router/src/api/rate_limit.py``.

class _GatewayTenantBucket:
    """Token bucket for per-tenant gateway query rate limiting."""
    __slots__ = ("tokens", "last_refill")

    def __init__(self, capacity: float):
        self.tokens = capacity
        self.last_refill = time.monotonic()


# Gateway-owned soft router-call shaping, keyed by authenticated tenant. The
# per-process map is bounded by GATEWAY_QUERY_RATE_MAX_TENANTS. After a minute
# idle a bucket is full and can be forgotten. Restart resets these buckets
# and each replica has its own allowance; tenant query admission is shared.
_gw_rate_buckets: OrderedDict[str, _GatewayTenantBucket] = OrderedDict()
_gw_rate_lock = asyncio.Lock()


async def check_gateway_query_rate(tenant_slug: str) -> None:
    """Consume one query-router call token for *tenant_slug*.

    Raises ``GatewayQueryRateLimitExceeded`` with a retry-after interval
    when the bucket is empty.  A capacity of 0 disables the limiter.

    This is a per-process in-memory bucket (same degradation model as the
    headless rate limiter: effective limit is N x configured under
    multi-replica scale-out). One admitted client query can issue multiple
    calls as the gateway computes its result.
    """
    capacity = _query_rate_limit_per_minute()
    if capacity <= 0:
        return

    refill_per_second = capacity / 60.0
    async with _gw_rate_lock:
        now = time.monotonic()
        bucket = _gw_rate_buckets.get(tenant_slug)
        if bucket is None:
            if len(_gw_rate_buckets) >= settings.GATEWAY_QUERY_RATE_MAX_TENANTS:
                oldest = next(iter(_gw_rate_buckets.values()))
                until_idle = 60.0 - (now - oldest.last_refill)
                if until_idle > 0:
                    RATE_LIMIT_REJECTIONS.inc()
                    raise GatewayQueryRateLimitExceeded(math.ceil(until_idle))
                _gw_rate_buckets.popitem(last=False)
            bucket = _GatewayTenantBucket(float(capacity))
            _gw_rate_buckets[tenant_slug] = bucket
        else:
            _gw_rate_buckets.move_to_end(tenant_slug)

        elapsed = max(0.0, now - bucket.last_refill)
        bucket.tokens = min(float(capacity), bucket.tokens + elapsed * refill_per_second)
        bucket.last_refill = now

        if bucket.tokens < 1:
            deficit = 1.0 - bucket.tokens
            retry_after = (
                max(1, math.ceil(deficit / refill_per_second))
                if refill_per_second > 0
                else 60
            )
            RATE_LIMIT_REJECTIONS.inc()
            raise GatewayQueryRateLimitExceeded(retry_after)
        bucket.tokens -= 1


# The structural marker that makes a relation a scorecard table. Consumers test
# for it with ``endswith`` (``jdbc/server._is_kpi_table_query``, the router's
# ``$KPIs`` interception), so any name we generate must preserve it as the LAST
# segment — see ``_suffix_preserving_counter`` (Bug-6773).
KPI_TABLE_SUFFIX = "$KPIs"


def _suffix_preserving_counter(name: str, counter: int) -> str:
    """Append a disambiguating counter WITHOUT breaking a structural suffix.

    Bug-6773: ``alpha__sales$KPIs`` must disambiguate to
    ``alpha__sales_2$KPIs``, never ``alpha__sales$KPIs_2`` — the latter no
    longer ends with ``$KPIs``, so every consumer that recognises a scorecard
    relation by that suffix stops recognising it, and the advertised relation
    becomes permanently unqueryable.
    """
    if name.lower().endswith(KPI_TABLE_SUFFIX.lower()):
        base = name[: -len(KPI_TABLE_SUFFIX)]
        marker = name[-len(KPI_TABLE_SUFFIX):]
        return f"{base}_{counter}{marker}"
    return f"{name}_{counter}"


# Schema of the ``<model>$KPIs`` scorecard virtual table. These columns MUST
# match the rows returned by the query-router's ``_handle_kpi_table_query``
# (one row per KPI read from ``kpi_latest``) so metadata discovery and data
# execution agree. Order is the advertised ordinal position.
#
# Bug-10310: the numeric KPI columns are advertised as ``numeric``, the type the
# model's own measures carry. Power BI's PostgreSQL connector will not fold a
# GROUP BY or ORDER BY on a floating-point column (``double precision``), and a
# DirectQuery table visual groups and sorts by every column it shows, so a
# ``float8`` ``value`` made every $KPIs table visual fail before any SQL was sent.
KPI_VIRTUAL_TABLE_COLUMNS: list[tuple[str, str]] = [
    ("kpi_name", "text"),
    ("value", "numeric"),
    ("target", "numeric"),
    ("status", "int4"),
    ("status_label", "text"),
    ("trend_pct", "numeric"),
    ("formatted_value", "text"),
    ("evaluated_at", "timestamp"),
]


def build_kpi_virtual_table_columns() -> list[dict]:
    """Build the column dicts for a ``$KPIs`` virtual table (long/scorecard)."""
    return [
        {
            "name": col_name,
            "display_name": col_name,
            "description": "",
            "display_folder": "",
            "data_type": col_type,
            "ordinal_position": ordinal_pos,
            "kind": "dimension" if col_type in ("text", "timestamp") else "measure",
            "is_hidden": False,
            "is_nullable": col_name != "kpi_name",
            "is_primary_key": col_name == "kpi_name",
        }
        for ordinal_pos, (col_name, col_type) in enumerate(
            KPI_VIRTUAL_TABLE_COLUMNS, start=1
        )
    ]


# Named Query output-type domain (``shared/schemas/domains/governance_advanced.py``)
# -> the JDBC catalogue data_type strings the gateway already emits elsewhere.
_NQ_OUTPUT_TYPE_TO_CATALOGUE: dict[str, str] = {
    "string": "text",
    "number": "numeric",
    "boolean": "bool",
    "date": "date",
    "timestamp": "timestamp",
}


def _named_query_numeric_type(column: dict, manifest_columns: list) -> str:
    """Use a proved physical type, or preserve decimal precision on uncertainty."""
    matches = [entry for entry in manifest_columns if isinstance(entry, dict)
               and entry.get("logical_name") == column.get("name")]
    if len(matches) != 1:
        return "numeric"
    physical = str(matches[0].get("output_type") or "").strip().lower()
    base = physical.split("(", 1)[0].strip()
    return {
        "tinyint": "int2", "smallint": "int2", "int2": "int2", "int16": "int2",
        "integer": "int4", "int": "int4", "int4": "int4", "int32": "int4",
        "bigint": "int8", "int8": "int8", "int64": "int8",
        "numeric": "numeric", "decimal": "numeric", "number": "numeric",
        "bignumeric": "numeric", "bigdecimal": "numeric",
        "float": "float8", "float4": "float8", "float8": "float8",
        "float64": "float8", "real": "float8", "double": "float8",
        "double precision": "float8",
    }.get(base, "numeric")


def build_named_query_relation_columns(nq: dict) -> list[dict]:
    """Build the column dicts for a ``@name`` Named Query relation.

    The router's Named Query catalogue supplies ``output_columns`` for the
    caller. Validated physical column types come from the current artifact
    row manifest. Older deployments can still supply a ``*`` placeholder.
    """
    artifact_types = nq.get("artifact_column_types") or {}
    manifest_columns = [
        {"logical_name": name, "output_type": output_type}
        for name, output_type in artifact_types.items()
    ] if isinstance(artifact_types, dict) else []
    cols: list[dict] = []
    for ordinal_pos, col in enumerate(nq.get("output_columns") or [], start=1):
        if not isinstance(col, dict) or not col.get("name"):
            continue
        col_name = str(col["name"])
        cols.append({
            "name": col_name,
            "display_name": col_name,
            "description": "",
            "display_folder": nq.get("display_folder") or "",
            "data_type": (
                _named_query_numeric_type(col, manifest_columns or [])
                if col.get("type") == "number"
                else _NQ_OUTPUT_TYPE_TO_CATALOGUE.get(
                    str(col.get("type") or "string"), "text",
                )
            ),
            "ordinal_position": ordinal_pos,
            "kind": "dimension" if col.get("type") != "number" else "measure",
            "is_hidden": False,
            "is_nullable": True,
            "is_primary_key": False,
        })
    return cols


def _t_default() -> float:
    return float(system_snapshot_get("gateway.router_client_timeout_default"))


def _t_medium() -> float:
    return float(system_snapshot_get("gateway.router_client_timeout_medium"))


def _t_long() -> float:
    return float(system_snapshot_get("gateway.router_client_timeout_long"))


def _t_xlong() -> float:
    return float(system_snapshot_get("gateway.router_client_timeout_xlong"))


def _t_idle() -> float:
    """Longest silence on a call the BI tool times itself; a safety net, not a time limit."""
    return float(system_snapshot_get("gateway.router_client_idle_limit"))


# ---------------------------------------------------------------------------
# Query Router client
# ---------------------------------------------------------------------------

# ``error_type`` the query-router gives a time-variant measure that has no
# period at the query's grain (query-router ``MeasureUndefinedAtGrainError``).
MEASURE_UNDEFINED_AT_GRAIN = "measure_undefined_at_grain"
# ``cause`` of that outcome when the report does hold a period of the measure's
# date and the hierarchy has no level of the comparison's unit at or above the
# level shown (query-router ``MeasureUndefinedAtGrainError.NO_COMPARISON_LEVEL``).
UNDEFINED_CAUSE_NO_COMPARISON_LEVEL = "no_comparison_level"


class QueryRouterError(Exception):
    """A governed query failed in the gateway or query router.
    `str(exc)` carries the server's
    `detail` message (e.g. "Parse failed: column …") so the JDBC / XMLA
    gateway can surface it verbatim to the client instead of a generic
    "Client error '400 Bad Request'" string from httpx."""

    def __init__(
        self,
        detail: str,
        status_code: int,
        sqlstate: str | None = None,
        *,
        error_type: str | None = None,
        measures: tuple[str, ...] = (),
        cause: str | None = None,
    ):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.sqlstate = sqlstate
        # The router's own classification of the outcome (``error_type`` of the
        # response body) and, for ``measure_undefined_at_grain``, the measures
        # it names. Callers decide on these, never on the message text.
        self.error_type = error_type
        self.measures = measures
        # Which situation ``measure_undefined_at_grain`` is (the router's
        # ``cause``); ``None`` for every other outcome.
        self.cause = cause

    @property
    def undefined_grain_measures(self) -> tuple[str, ...]:
        """Measures the router reports as having no value at this grain.

        Empty for every other outcome. The router raises this only after
        binding, the persona gate, column security and row security have
        passed, so it is never a refusal.
        """
        if self.status_code == 422 and self.error_type == MEASURE_UNDEFINED_AT_GRAIN:
            return self.measures
        return ()

    @property
    def undefined_above_comparison_level(self) -> bool:
        """True when the measures of :attr:`undefined_grain_measures` have no
        value because the report is above the level they compare by, or the
        hierarchy has no such level. The report does hold a period."""
        return bool(self.undefined_grain_measures) and (
            self.cause == UNDEFINED_CAUSE_NO_COMPARISON_LEVEL
        )


class GatewayQueryAdmissionUnavailable(QueryRouterError):
    """The gateway could not confirm admission within the query budget."""

    def __init__(self):
        super().__init__("Query admission is temporarily unavailable. Retry shortly.", 503)


async def execute_drill_through(
    measure_id: str,
    grouping_levels: list[dict[str, Any]],
    jwt_token: str,
    *,
    hierarchy_id: str | None = None,
    detail_rows: bool = False,
    limit: int | None = None,
    cursor: str | None = None,
    persona_id: str | None = None,
    session_vars: dict[str, str] | None = None,
    tenant_slug: str | None = None,
    grouping_alternatives: list[list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """POST /api/v1/measures/{measure_id}/drill-through to the query-router.

    ``hierarchy_id`` asks for the next level of that hierarchy under the cell.
    ``detail_rows`` asks for the rows behind the cell: the router steps no
    hierarchy down and decides the columns. The caller sends one or the other.

    Bug-7769: a drill-through returns detail ROWS, so it consumes the same
    per-tenant query-rate token and obeys the same response byte ceiling as
    ``execute_query`` (both fail closed). Member lists and hierarchy previews
    are metadata browsing and stay outside the query rate: Excel's Discover
    fetches every dimension at once, which would exhaust a per-minute query
    budget before any pivot query ran.
    """
    if tenant_slug:
        await check_gateway_query_rate(tenant_slug)
    url = f"{settings.QUERY_ROUTER_URL}/api/v1/measures/{measure_id}/drill-through"
    headers = {**_router_query_headers(jwt_token), **gateway_elapsed_headers()}
    body: dict[str, Any] = {"grouping_levels": grouping_levels}
    if grouping_alternatives:
        body["grouping_alternatives"] = grouping_alternatives
    if hierarchy_id:
        body["hierarchy_id"] = hierarchy_id
    if detail_rows:
        body["detail_rows"] = True
    if limit is not None:
        body["limit"] = limit
    if cursor:
        body["cursor"] = cursor
    if persona_id:
        body["persona_id"] = persona_id
    # Wave C #11 / B1: carry the XMLA <Parameters> → app.<name> session_vars so a
    # parameterised DRILLTHROUGH scopes its detail rows the same way the main
    # query path does (mirror execute_query). Absent params, unchanged.
    if session_vars:
        body["session_vars"] = session_vars
    body.update(_query_scope_body(pin_deployment=bool(session_vars)))
    if xmla_query_scope.get().get("persona_id"):
        body.setdefault("persona_id", xmla_query_scope.get()["persona_id"])
    async with httpx.AsyncClient(timeout=_t_long()) as client:
        resp = await _post_query_response(client, url, body, headers)
        if resp.status_code >= 400:
            detail = _extract_error_detail(resp)
            raise QueryRouterError(detail, resp.status_code)
        return resp.json()


def governed_error_detail(response: httpx.Response) -> str | None:
    """Read the governed service's structured public reason."""
    try:
        payload = response.json()
    except ValueError:
        return None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, dict):
        detail = detail.get("message") or detail.get("detail")
    return detail if isinstance(detail, str) and detail else None


def _extract_error_detail(resp: httpx.Response) -> str:
    return scrub_url_from_text(governed_error_detail(resp)) or f"Query router returned HTTP {resp.status_code}"


async def execute_query(
    model_id: str,
    sql: str,
    tenant_slug: str,
    jwt_token: str,
    protocol: str = "jdbc",
    include_hidden: bool = False,
    persona_id: str | None = None,
    dialect: str | None = "postgres",
    session_vars: dict[str, str] | None = None,
    client_kind: str | None = None,
    force_route: str | None = None,
    caption_dimensions: list[str] | None = None,
    grouping_sets: list[list[str]] | None = None,
    relation_aliases: dict[str, str] | None = None,
    jdbc_relation_scopes: dict[str, tuple[str, str | None, bool]] | None = None,
    fact_group_id: str | None = None,
) -> dict[str, Any]:
    """
    POST /api/v1/execute to the query-router.

    Returns the full JSON response body.
    Raises QueryRouterError on 4xx/5xx with the server's `detail` as the
    message.

    Bug-7745: enforces two fail-closed resource controls on the public
    gateway query path when forwarding to the query router:

    1. **Query rate limit** — checked BEFORE the request is forwarded.
       Raises ``GatewayQueryRateLimitExceeded`` when the per-tenant
       queries/minute ceiling is reached.
    2. **Byte ceiling** — checked on each chunk before it is retained. Raises
       ``QueryByteCeilingExceeded`` when the response payload exceeds the
       configured ceiling.

    Both controls are configurable via .env / system_settings and
    fail-closed (reject, never truncate or silently pass).

    ``include_hidden`` forwards the visibility cascade skip so persona
    catalogs that set ``includes_hidden_columns`` expose every column.
    ``persona_id`` forwards the resolved persona so the router's gate
    enforces that persona's allow list and default filters (Phase 8
    persona-as-catalog).
    """
    # Bug-7745 (1): per-tenant query rate limit — fail-closed BEFORE
    # forwarding to the query-router so excess queries never reach
    # the execution pipeline at all.
    await check_gateway_query_rate(tenant_slug)

    url = f"{settings.QUERY_ROUTER_URL}/api/v1/execute"
    # Bug-9127: the gateway's time so far rides along so the router can store
    # the end-to-end response time (QueryLog.response_ms).
    headers = {**_router_query_headers(jwt_token), **gateway_elapsed_headers()}
    body: dict[str, Any] = {
        "model_id": str(model_id),
        "raw_query": sql,
        "protocol": protocol,
        "include_hidden": bool(include_hidden),
    }
    if dialect:
        body["dialect"] = str(dialect)
    if persona_id:
        body["persona_id"] = str(persona_id)
    if session_vars:
        body["session_vars"] = session_vars
    if relation_aliases:
        body["relation_aliases"] = dict(relation_aliases)
    if jdbc_relation_scopes is not None:
        body["jdbc_relation_scopes"] = jdbc_relation_scopes
    if protocol == "jdbc" and jdbc_relation_scopes is not None:
        # The gateway has already charged the authenticated query against
        # the tenant limit. The marker authenticates its catalogue context.
        headers.update(internal_request_headers())
    if client_kind:
        body["client_kind"] = client_kind
    if force_route:
        body["force_route"] = str(force_route)
    # Bug-8285: request friendly member captions for these dimensions. The
    # query-router projects a companion ``<dim>__caption`` column that the XMLA
    # Execute axis reads to render display names instead of raw keys. Field name
    # MUST match ``ExecuteRequest.caption_dimensions`` on the router side.
    # An empty list still marks XMLA member results that need lossless keys.
    if caption_dimensions is not None:
        body["caption_dimensions"] = [str(d) for d in caption_dimensions]
    # Bug-9864: rollup-lattice grouping sets. Each entry is a list of semantic
    # dimension names that must be a subset of this query's GROUP BY grain; the
    # query-router renders one GROUP BY GROUPING SETS plus a
    # ``GROUPING(<col>) AS "_grouping__<dim>"`` marker per grain column, so one
    # source operation returns every rollup grain instead of one query each.
    # Requires force_route="source" (the router refuses otherwise: an aggregate
    # cannot roll COUNT_DISTINCT or AVG up exactly). Field name MUST match
    # ``ExecuteRequest.grouping_sets`` on the router side.
    if grouping_sets is not None:
        body["grouping_sets"] = [[str(d) for d in gs] for gs in grouping_sets]
    body.update(_query_scope_body(model_id, pin_deployment=bool(session_vars)))
    if fact_group_id is not None:
        body.setdefault("fact_group_id", fact_group_id)
    timeout = _t_xlong()
    headers[NAMED_SET_DEADLINE_HEADER] = str(lookup_deadline(timeout))
    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            resp = await _post_query_response(client, url, body, headers)
        except httpx.TimeoutException as exc:
            # Bug-11049: a blank transport timeout is not a SQL syntax error.
            # This says only that the gateway deadline expired, not that the
            # source acknowledged cancellation or finished its work.
            raise QueryRouterError(
                "Query-router request exceeded the gateway upstream timeout.", 504,
            ) from exc
        except httpx.RequestError as exc:
            raise QueryRouterError(
                "Query router is temporarily unavailable. Retry shortly.", 503,
            ) from exc
        if resp.status_code >= 400:
            detail: str
            sqlstate: str | None = None
            error_type: str | None = None
            measures: tuple[str, ...] = ()
            cause: str | None = None
            try:
                payload = resp.json()
                detail = payload.get("detail") if isinstance(payload, dict) else None
                if isinstance(detail, dict):
                    sqlstate_value = detail.get("sqlstate")
                    if isinstance(sqlstate_value, str):
                        sqlstate = sqlstate_value
                    error_type_value = detail.get("error_type")
                    if isinstance(error_type_value, str):
                        error_type = error_type_value
                    measures_value = detail.get("measures")
                    if isinstance(measures_value, list):
                        measures = tuple(
                            m for m in measures_value if isinstance(m, str) and m
                        )
                    cause_value = detail.get("cause")
                    if isinstance(cause_value, str):
                        cause = cause_value
                    detail = detail.get("message") or detail.get("detail")
                if not isinstance(detail, str) or not detail:
                    detail = f"Query router returned HTTP {resp.status_code}"
            except Exception:
                detail = f"Query router returned HTTP {resp.status_code}"
            raise QueryRouterError(
                detail, resp.status_code, sqlstate=sqlstate,
                error_type=error_type, measures=measures, cause=cause,
            )

        return resp.json()


# ---------------------------------------------------------------------------
# Model Service client (project-scoped URLs)
# ---------------------------------------------------------------------------

def _headers(jwt_token: str, tenant_slug: str) -> dict[str, str]:
    # tenant_slug kept in the signature for call-site compatibility but
    # no longer emitted — see CR-002 Finding 8 note above.
    # internal_request_headers: gateway -> model-service traffic is part of
    # the BI query pipeline and must not be throttled by the model-service
    # per-tenant rate limiter (F-021-01) — limits scope to user ingress.
    del tenant_slug
    return {
        "Authorization": f"Bearer {jwt_token}",
        **internal_request_headers(),
    }


async def list_projects(
    tenant_slug: str,
    jwt_token: str,
) -> list[dict[str, Any]]:
    """
    GET /api/v1/projects -- list all projects for the authenticated tenant.
    Returns list of project dicts with id, slug, display_name, etc.
    """
    url = f"{settings.MODEL_SERVICE_URL}/api/v1/projects"
    async with httpx.AsyncClient(timeout=_t_default()) as client:
        resp = await client.get(url, headers=_headers(jwt_token, tenant_slug))
        resp.raise_for_status()
        return resp.json()


async def list_models_for_project(
    project_id: str,
    tenant_slug: str,
    jwt_token: str,
) -> list[dict[str, Any]]:
    """
    GET /api/v1/projects/{project_id}/models
    Returns list of model dicts.
    """
    url = f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}/models"
    async with httpx.AsyncClient(timeout=_t_default()) as client:
        resp = await client.get(url, headers=_headers(jwt_token, tenant_slug))
        resp.raise_for_status()
        return resp.json()


# Short-TTL burst cache for the tenant catalog (Bug-5534 follow-up, Excel
# metadata slowness). Every XMLA request re-enumerated projects + per-project
# models (1 + N model-service GETs) even within one Excel discovery burst.
# Keyed by (tenant, security-principal fingerprint) so a persona/tenant switch
# never serves a stale scope; the TTL mirrors the metadata burst caches (30 s) — a
# request-burst de-duplicator, not a catalog store.
_TENANT_MODELS_CACHE_TTL_SECONDS = 30
_TENANT_MODELS_CACHE_MAX_ENTRIES = 256
# (stored_at, models, failed_project_slugs) — the failed projects travel WITH
# the entry so a strict reader can refuse a partial answer (Bug-9218).
_tenant_models_cache: dict[
    tuple[str, str], tuple[float, list[dict[str, Any]], tuple[str, ...]]
] = {}
_tenant_models_cache_lock = asyncio.Lock()
_tenant_models_inflight: dict[
    tuple[str, str], asyncio.Task[tuple[list[dict[str, Any]], tuple[str, ...]]]
] = {}
class TenantModelListing(list[dict[str, Any]]):
    """Models and failed projects from the same tenant listing operation."""

    def __init__(
        self, models: list[dict[str, Any]], failed_projects: tuple[str, ...],
    ) -> None:
        super().__init__(models)
        self.failed_projects = failed_projects


_metadata_cache_bypass: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "gateway_metadata_cache_bypass", default=False,
)


def _tenant_models_cache_ttl() -> float:
    """TTL from the same env lever as the other XMLA burst caches."""
    import os as _os

    raw = _os.getenv("XMLA_METADATA_CACHE_TTL", "")
    try:
        val = float(raw)
        # Bug-9061 / L1-R1-008: documented ``0`` is the explicit cache-disable
        # value used by CLS revalidation.  Keep invalid and negative values on
        # the safe default, but do not turn a deliberate zero back into 30s.
        return val if val >= 0 else float(_TENANT_MODELS_CACHE_TTL_SECONDS)
    except (TypeError, ValueError):
        return float(_TENANT_MODELS_CACHE_TTL_SECONDS)


# ---------------------------------------------------------------------------
# Bug-9061 — burst cache for the per-model metadata FAN-OUT
# ---------------------------------------------------------------------------
# ``fetch_model_metadata`` issues six model-service GETs PER MODEL (dimensions,
# measures, personas, snapshot, KPIs, deployed-version snapshot). Only the cheap
# model LIST above was ever cached, so every JDBC connection re-ran the whole
# O(models x 6) fan-out before it could answer its first query — ~8 s on the
# five-model demo tenant, which is what made validate_security.py time out on
# its own test model. It is the same uncached primitive Bug-9112 hit from the
# per-query seam (fixed there by classifying the SQL first, SOL-LAT-001); this
# caches the primitive itself.
#
# Bug-9061's filed diagnosis — "each JDBC connection is served by its own
# process, so in-process caches are cold on every connection" — is incorrect and
# is why the obvious cache was never written. ``PGWireServer._pid`` (jdbc/
# server.py) is a SYNTHETIC per-connection counter used as the PostgreSQL
# backend pid, not an OS process id; every connection is a task in ONE asyncio
# process, so a module-level cache is shared across connections.
#
# FAIL-CLOSED rules, per the discipline a sibling lane's result cache violated:
#   * a failure or a DEGRADED fetch is never stored (see the call site);
#   * the key carries an authorization-principal fingerprint, so a tenant,
#     principal, role, or group change cannot read another scope's entry;
#   * the TTL is short, non-extendable (a read never refreshes ``stored_at``)
#     and comes from the SAME documented lever as the shipped XMLA metadata
#     cache — no new knob, and the same bounded staleness posture;
#   * it is OPT-IN, so the Bug-7043 CLS revalidation path (whose whole purpose
#     is an immediate re-read at ttl=0) never reads it.
_METADATA_CACHE_MAX_ENTRIES = 256
_metadata_cache: dict[
    tuple[str, ...], tuple[float, tuple]
] = {}
_metadata_inflight: dict[tuple[str, ...], asyncio.Task[tuple]] = {}


def _metadata_cache_key(
    model_id: str | None,
    tenant_slug: str,
    jwt_token: str,
    project_slug: str | None,
    revision: tuple[str, ...] = (),
) -> tuple[str, ...]:
    scope_key = query_scope_cache_identity()
    return (
        tenant_slug,
        member_cache.principal_fingerprint(jwt_token),
        str(model_id or ""),
        str(project_slug or ""),
    ) + ((scope_key,) if scope_key else ()) + revision


def _metadata_cache_get(
    model_id: str | None,
    tenant_slug: str,
    jwt_token: str,
    project_slug: str | None,
    revision: tuple[str, ...] = (),
) -> tuple | None:
    import time as _time

    ttl = _tenant_models_cache_ttl()
    if ttl <= 0:
        return None
    entry = _metadata_cache.get(
        _metadata_cache_key(model_id, tenant_slug, jwt_token, project_slug, revision)
    )
    if entry is None:
        return None
    stored_at, value = entry
    if (_time.monotonic() - stored_at) >= ttl:
        return None
    return value


def _metadata_cache_put(
    model_id: str | None,
    tenant_slug: str,
    jwt_token: str,
    project_slug: str | None,
    value: tuple,
    revision: tuple[str, ...] = (),
) -> None:
    import time as _time

    ttl = _tenant_models_cache_ttl()
    if ttl <= 0:
        return
    now = _time.monotonic()
    for key in [k for k, (ts, _v) in _metadata_cache.items() if (now - ts) >= ttl]:
        _metadata_cache.pop(key, None)
    if len(_metadata_cache) >= _METADATA_CACHE_MAX_ENTRIES:
        oldest = min(_metadata_cache, key=lambda k: _metadata_cache[k][0])
        _metadata_cache.pop(oldest, None)
    _metadata_cache[
        _metadata_cache_key(model_id, tenant_slug, jwt_token, project_slug, revision)
    ] = (now, value)


# ---------------------------------------------------------------------------
# Bug-9887 — burst cache for the per-model PERSONA fan-out
# ---------------------------------------------------------------------------
# ``get_model_personas`` had no cache of its own. The XMLA catalogue builders
# call it once per model, in parallel, on EVERY DBSCHEMA_CATALOGS,
# MDSCHEMA_CATALOGS and MDSCHEMA_CUBES request — three of the ~11 calls in
# Excel's startup Discover sequence — so the same N GETs were re-issued three
# times per connect for identical data, and the cost grows linearly with the
# tenant's model count.
#
# This deliberately reuses the SHIPPED metadata-cache mechanism rather than
# introducing a second one: the same ``XMLA_METADATA_CACHE_TTL`` lever
# (``_tenant_models_cache_ttl``), the same short non-extendable TTL, the same
# principal-fingerprint scoping, and the same fail-closed rule that a FAILED
# fetch is never stored. ``for_audience=true`` filters the list by the caller's
# authorization claims, so those claims must stay in the key; a principal,
# role, or group change lands on a different key, and the TTL bounds everything
# else. ``0`` disables it, exactly as it disables the neighbouring caches.
_PERSONAS_CACHE_MAX_ENTRIES = 256
_personas_cache: dict[tuple[str, ...], tuple[float, list[dict[str, Any]]]] = {}
_personas_inflight: dict[
    tuple[str, ...], asyncio.Task[list[dict[str, Any]]]
] = {}


def _personas_cache_get(
    key: tuple[str, ...],
) -> list[dict[str, Any]] | None:
    import time as _time

    ttl = _tenant_models_cache_ttl()
    if ttl <= 0:
        return None
    entry = _personas_cache.get(key)
    if entry is None:
        return None
    stored_at, value = entry
    if (_time.monotonic() - stored_at) >= ttl:
        return None
    # Copied out so a caller mutating a persona dict (the XMLA row builders
    # attach display labels) cannot corrupt the shared entry.
    return [dict(p) for p in value]


def _personas_cache_put(
    key: tuple[str, ...],
    value: list[dict[str, Any]],
) -> None:
    import time as _time

    ttl = _tenant_models_cache_ttl()
    if ttl <= 0:
        return
    now = _time.monotonic()
    for expired in [k for k, (ts, _v) in _personas_cache.items() if (now - ts) >= ttl]:
        _personas_cache.pop(expired, None)
    if len(_personas_cache) >= _PERSONAS_CACHE_MAX_ENTRIES:
        oldest = min(_personas_cache, key=lambda k: _personas_cache[k][0])
        _personas_cache.pop(oldest, None)
    _personas_cache[key] = (now, [dict(p) for p in value])


def _reset_metadata_caches_for_tests() -> None:
    """Clear every module-level metadata cache and registry (test isolation)."""
    _metadata_cache.clear()
    _metadata_inflight.clear()
    _personas_cache.clear()
    _personas_inflight.clear()
    _tenant_models_cache.clear()
    _tenant_models_inflight.clear()
    _login_inflight.clear()


class ModelMetadataUnavailable(Exception):
    """Model metadata could not be determined — NOT "there are no models".

    Bug-9213 / Bug-9218: the catalogue builders used to answer an upstream
    FAILURE with an ABSENCE — an empty model list, an empty column set, a
    dropped project. Every consumer then reported the absence as fact: a JDBC
    client browsing a tenant saw a catalogue with no tables, and a client that
    named a model got ``FATAL Unknown model`` for a model that exists and is
    deployed (the query-router, which never goes through these calls, served the
    very same model). An empty catalogue returned on an error is a silent lie;
    this exception is the fail-closed alternative.
    """


class ModelAccessRefused(ModelMetadataUnavailable):
    """The query router refused this user (403); the message is its public reason."""


def listing_incomplete_for_project(
    failed_projects: tuple[str, ...], project_slug: str | None,
) -> bool:
    """True when this listing may lack a model of ``project_slug``.

    Bug-11641: a lookup scoped to one project cannot be answered by another
    project's models, so only that project's own failure leaves it unknown.
    An unscoped lookup (``None``) is incomplete whenever any project failed.
    """
    if not project_slug:
        return bool(failed_projects)
    return project_slug.lower() in {slug.lower() for slug in failed_projects}


async def list_all_models_for_tenant(
    tenant_slug: str,
    jwt_token: str,
    *,
    use_cache: bool = True,
) -> TenantModelListing:
    """
    List all models across all projects for the tenant.
    Returns a flat list of model dicts, each augmented with 'project_id'.
    Results are burst-cached for a short TTL (see _tenant_models_cache).

    The returned list carries its own failed-project status so callers can
    decide whether a partial result is usable without reading shared state.
    """
    import time as _time

    cache_key = (
        tenant_slug,
        member_cache.principal_fingerprint(jwt_token),
    )
    ttl = _tenant_models_cache_ttl()
    if not use_cache or _metadata_cache_bypass.get() or ttl <= 0:
        result, degraded = await _list_all_models_for_tenant_uncached(
            tenant_slug, jwt_token,
        )
        return TenantModelListing(result, degraded)

    now = _time.monotonic()
    async with _tenant_models_cache_lock:
        entry = _tenant_models_cache.get(cache_key)
        if entry is not None and (now - entry[0]) < ttl:
            _ts, cached, degraded = entry
            return TenantModelListing([dict(m) for m in cached], degraded)

    async def _load() -> tuple[list[dict[str, Any]], tuple[str, ...]]:
        result, degraded = await _list_all_models_for_tenant_uncached(
            tenant_slug, jwt_token,
        )
        # Partial/degraded listings remain useful for broad discovery, but they
        # must be retried rather than pinned as a completed metadata result.
        if not degraded:
            stored_at = _time.monotonic()
            async with _tenant_models_cache_lock:
                expired = [
                    k for k, ent in _tenant_models_cache.items()
                    if (stored_at - ent[0]) >= ttl
                ]
                for expired_key in expired:
                    _tenant_models_cache.pop(expired_key, None)
                if len(_tenant_models_cache) >= _TENANT_MODELS_CACHE_MAX_ENTRIES:
                    oldest = min(
                        _tenant_models_cache,
                        key=lambda k: _tenant_models_cache[k][0],
                    )
                    _tenant_models_cache.pop(oldest, None)
                _tenant_models_cache[cache_key] = (
                    stored_at, [dict(m) for m in result], degraded,
                )
        return result, degraded

    result, degraded = await run_singleflight(
        _tenant_models_inflight,
        cache_key,
        _load,
        max_entries=_TENANT_MODELS_CACHE_MAX_ENTRIES,
    )
    return TenantModelListing([dict(m) for m in result], degraded)


async def _list_all_models_for_tenant_uncached(
    tenant_slug: str,
    jwt_token: str,
) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    """Return ``(models, failed_project_slugs)``.

    The failed projects are carried alongside the list (and into the burst cache)
    so a caller that cannot tolerate a partial answer can tell "this tenant has
    these models" apart from "this is what we managed to fetch".
    """
    projects = await list_projects(tenant_slug, jwt_token)

    project_slug_map = {str(p["id"]): str(p.get("slug") or p.get("id")) for p in projects}
    _degraded: list[str] = []

    async def _fetch_project_models(pid: str) -> list[dict[str, Any]]:
        try:
            models = await list_models_for_project(pid, tenant_slug, jwt_token)
            out: list[dict[str, Any]] = []
            for m in models:
                if str(m.get("status", "")).lower() == "disabled":
                    continue
                if not m.get("deployed_version_id"):
                    continue
                m["project_id"] = pid
                m["project_slug"] = project_slug_map.get(pid, pid)
                out.append(m)
            return out
        except Exception as exc:
            # F-013-12: a per-project failure here drops that project's entire
            # catalog from BI-tool discovery. Degrading gracefully (returning
            # the projects that DID resolve) is the right call for BROAD
            # discovery — one flaky project must not blank every catalog — but
            # the drop must be loud, not a stray warning, because the
            # user-visible symptom is "my models vanished" with no other signal.
            #
            # Bug-9218: it is NOT the right call when the caller is resolving
            # ONE named model. A dropped project makes a model that exists look
            # like a model that does not, and the connection reports
            # "Unknown model" — while the query-router, which does not go
            # through this call, serves that model perfectly well. That is the
            # asymmetry Bug-9218 reports. The drop is COUNTED here and refused
            # by ``fetch_model_metadata`` when a specific model was requested.
            logger.error(
                "Catalog discovery: project %s failed to list models (%s); "
                "its models are HIDDEN from BI tools for this discovery call. "
                "Other projects are unaffected.",
                pid, exc,
            )
            _degraded.append(project_slug_map.get(pid, pid))
            return []

    results = await asyncio.gather(
        *[_fetch_project_models(p["id"]) for p in projects]
    )
    return [m for batch in results for m in batch], tuple(_degraded)


# Backward-compatible alias
async def list_models_for_tenant(
    tenant_slug: str,
    jwt_token: str,
) -> list[dict[str, Any]]:
    """Backward-compatible wrapper -- delegates to list_all_models_for_tenant."""
    return await list_all_models_for_tenant(tenant_slug, jwt_token)


async def get_model_measures(
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
    project_id: str = "",
    persona_id: str | None = None,
) -> list[dict[str, Any]]:
    """
    GET /api/v1/projects/{project_id}/models/{model_id}/measures
    Returns list of measure dicts.

    Bug-6628: ``persona_id`` forwards the resolved persona so the
    model-service applies persona dimension-scope filtering instead of
    calling ``resolve_effective_persona`` (which 403s for multi-persona
    users when no persona is specified).
    """
    if not project_id:
        project_id = await _resolve_project_id(model_id, tenant_slug, jwt_token)
    url = (
        f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}"
        f"/models/{model_id}/measures"
    )
    params: dict[str, str] = {"deployed_only": "true"}
    if persona_id:
        params["persona_id"] = str(persona_id)
    params.update(_query_scope_params(model_id))
    async with httpx.AsyncClient(timeout=_t_default()) as client:
        resp = await client.get(
            url, headers=_headers(jwt_token, tenant_slug),
            params=params or None,
        )
        resp.raise_for_status()
        return resp.json()


class ModelParameterAdmissionError(ValueError):
    """The model owner refused supplied parameter names."""


async def get_model_parameters(
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
    project_id: str = "",
    *,
    supplied_names: list[str] | None = None,
    expected_deployed_version_id: str | None = None,
) -> list[dict[str, Any]]:
    """GET the model's DECLARED parameters (``model_parameters``).

    The model owner admits optional supplied names. The gateway transports its
    verdict and adapts a refusal to SOAP; it never compares model definitions.
    """
    if not project_id:
        project_id = await _resolve_project_id(model_id, tenant_slug, jwt_token)
    url = (
        f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}"
        f"/models/{model_id}/parameters"
    )
    params = [("supplied_names", name) for name in supplied_names or ()]
    if expected_deployed_version_id is not None:
        params.append(("expected_deployed_version_id", expected_deployed_version_id))
    async with httpx.AsyncClient(timeout=_t_default()) as client:
        resp = await client.get(
            url, headers=_headers(jwt_token, tenant_slug),
            params=params or None,
        )
        if resp.status_code == 422:
            detail = resp.json().get("detail")
            if isinstance(detail, dict) and detail.get("error_type") == "undeclared_model_parameter":
                raise ModelParameterAdmissionError(str(detail["message"]))
        resp.raise_for_status()
        rows = resp.json()
    if not isinstance(rows, list):
        raise ValueError("Invalid model parameter admission response")
    return rows


async def get_model_named_sets(
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
    project_id: str = "",
    persona_id: str | None = None,
    reference_names: list[str] | None = None,
) -> list[dict[str, Any]]:
    if not project_id:
        project_id = await _resolve_project_id(model_id, tenant_slug, jwt_token)
    url = (
        f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}"
        f"/models/{model_id}/named-sets"
    )
    # Bug-6263: forward the resolved persona so the model-service applies the
    # same persona dimension-scope filter it uses for measures/dimensions/KPIs
    # (Bug-5963: list_named_sets ``persona_id`` query param -> _persona_scope).
    # Without it, named-set BI surfaces are persona-blind: a multi-persona
    # viewer trips ``resolve_effective_persona``'s "please select one" 403
    # (swallowed upstream -> silently EMPTY MDSCHEMA_SETS and no Execute-time
    # inlining), and a privileged caller browsing a persona-variant catalog
    # gets the UNFILTERED (over-broad) set list because the resolver treats a
    # missing persona_id as "unrestricted". Passing the persona resolved from
    # the catalog name makes both surfaces correctly persona-filtered.
    # Bug-8384 (F-013-08 part 4): pin BI-facing named sets to the DEPLOYED
    # snapshot. Both consumers of this function are BI surfaces — XMLA
    # MDSCHEMA_SETS discovery and Execute-time MDX inlining — and a named set's
    # expression IS query semantics: without this flag a modeller's unsaved
    # draft edit immediately changed what Excel/Power BI/Tableau computed,
    # before anyone clicked Deploy. Mirrors the KPI deployed-filter
    # (F-017-05, ``get_model_kpis``). The model service owns both this
    # publication boundary and the live certification filter.
    params: dict[str, str | list[str]] = {"deployed_only": "true"}
    if persona_id:
        params["persona_id"] = str(persona_id)
    if reference_names is not None:
        params["reference_name"] = reference_names
    params.update(_query_scope_params(model_id))
    timeout = _t_medium() if reference_names is not None else _t_default()
    deadline = lookup_deadline(timeout) if reference_names is not None else None
    headers = _headers(jwt_token, tenant_slug)
    if deadline is not None:
        headers[NAMED_SET_DEADLINE_HEADER] = str(deadline)
    async with deadline_timeout(deadline):
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url, headers=headers, params=params)
            resp.raise_for_status()
            rows = resp.json()
    if not isinstance(rows, list) or any(
        not isinstance(row, dict)
        or not isinstance(row.get("name"), str)
        or not row["name"].strip()
        or not isinstance(row.get("expression"), str)
        for row in rows
    ):
        raise ValueError("Invalid saved named-set catalogue response")
    return rows


async def get_model_kpis(
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
    project_id: str = "",
    persona_id: str | None = None,
) -> list[dict[str, Any]]:
    if not project_id:
        project_id = await _resolve_project_id(model_id, tenant_slug, jwt_token)
    url = (
        f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}"
        f"/models/{model_id}/kpis"
    )
    # F-017-05: BI catalogue surfaces (XMLA MDSCHEMA_KPIS, JDBC $KPIs, inline
    # KPI columns) must only expose deployed KPIs. Undeployed KPIs stay visible
    # to modellers in the builder (which omits this flag) but never reach BI
    # clients through the gateway.
    async with httpx.AsyncClient(timeout=_t_default()) as client:
        resp = await client.get(
            url,
            headers=_headers(jwt_token, tenant_slug),
            params={
                "deployed_only": "true",
                **_query_scope_params(model_id),
                **({"persona_id": persona_id} if persona_id else {}),
            },
        )
        resp.raise_for_status()
        return resp.json()


async def get_kpi_catalogue_freshness(
    model_id: str, project_id: str, tenant_slug: str, jwt_token: str,
    *, persona_id: str | None = None,
) -> dict[str, Any]:
    """Read the model-service's live deploy, publication and policy identity."""
    url = (
        f"{settings.MODEL_SERVICE_URL}/internal/kpi-catalogue/projects/{project_id}"
        f"/models/{model_id}/freshness"
    )
    caller = decode_access_token(jwt_token)
    service_token = create_service_access_token(
        principal="gateway-kpi-discover", tenant_id=caller["tenant_id"],
        role="kpi_evaluator", scopes=[SCOPE_KPI_CATALOGUE_FRESHNESS],
    )
    async with httpx.AsyncClient(timeout=_t_default()) as client:
        response = await client.get(
            url, headers={
                "Authorization": f"Bearer {service_token}",
                "X-Tessallite-Caller-Token": jwt_token,
                **internal_request_headers(),
            },
            params={"persona_id": persona_id} if persona_id else {},
        )
        response.raise_for_status()
        body = response.json()
    if (not isinstance(body, dict)
            or str(body.get("model_id", "")).casefold() != str(model_id).casefold()):
        raise ModelMetadataUnavailable("Invalid KPI catalogue freshness response")
    return body


async def evaluate_kpi_governed(
    kpi_id: str,
    model_id: str,
    project_id: str,
    tenant_slug: str,
    jwt_token: str,
    persona_id: str | None = None,
    session_vars: dict[str, str] | None = None,
) -> dict[str, Any]:
    """POST /kpis/{id}/evaluate — the SINGLE governed KPI evaluation authority.

    Bug-6608 (un-gated 2026-07-21): the XMLA live KPI paths (KPIValue / KPIGoal /
    KPIStatus / KPITrend) resolve through the SAME model-service ``/evaluate``
    pipeline the SPA scorecard and the Excel custom function use, so every surface
    returns one governed result. This replaces the gateway's own single-measure
    ``_measure_cell`` resolution, which could not resolve composite / ratio value
    expressions (G-002-01) and served the RAW value for status (the F-025-01
    divergence). ``status`` is the governed −1/0/1/None RAG verdict from
    ``kpi_threshold.evaluate_threshold``.

    Returns the ``KPIEvaluateResponse`` dict (``value``, ``target``/``goal``,
    ``status``, ``trend``, ...). The BI user's JWT + resolved persona are
    forwarded so the deployed-snapshot, persona-scope and RLS the pipeline applies
    are identical to the scorecard's.
    """
    if not project_id:
        project_id = await _resolve_project_id(model_id, tenant_slug, jwt_token)
    url = (
        f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}"
        f"/models/{model_id}/kpis/{kpi_id}/evaluate"
    )
    params: dict[str, str] = {}
    if persona_id:
        params["persona_id"] = str(persona_id)
    # Bug-9453: the Execute's model parameters scope every query of the
    # evaluation, as they scope the rest of the Execute.
    json_body = {"session_vars": dict(session_vars)} if session_vars else None
    params.update(_query_scope_params(model_id))
    async with httpx.AsyncClient(timeout=_t_long()) as client:
        resp = await client.post(
            url,
            headers=_headers(jwt_token, tenant_slug),
            params=params or None,
            json=json_body,
        )
        # Fable R1 finding 3: wrap HTTP errors in a clean ValueError (Client fault)
        # so the SOAP fault does not leak the internal model-service URL or UUIDs.
        # Routine outcomes (403 persona scope, 404 draft/undeployed, 409 snapshot
        # invalid) become descriptive client-visible errors.
        if resp.status_code >= 400:
            detail = _extract_error_detail(resp)
            raise ValueError(
                f"KPI evaluation failed ({resp.status_code}): {detail}"
            )
        return resp.json()


async def evaluate_kpi_batch(
    kpi_ids: list[str],
    model_id: str,
    project_id: str,
    tenant_slug: str,
    jwt_token: str,
    *,
    filters: list[dict[str, Any]] | None = None,
    persona_id: str | None = None,
    session_vars: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Evaluate governed KPIs through the batch route.

    This is intentionally a user-context request. ``_headers`` adds the
    internal-service marker used by the model-service scheduler and that marker
    authorises publication to the model-wide ``kpi_latest`` cache. A BI user's
    dimension-sliced result must never become the value served to another user,
    so this call forwards only the bearer JWT and is therefore ineligible for
    publication. The route still applies the caller's persona and row security.
    """
    if not kpi_ids:
        return {}
    if not project_id:
        project_id = await _resolve_project_id(model_id, tenant_slug, jwt_token)
    url = (
        f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}"
        f"/models/{model_id}/kpis/evaluate-batch"
    )
    body: dict[str, Any] = {"kpi_ids": [str(kpi_id) for kpi_id in kpi_ids]}
    if filters:
        from shared.typed_member_ref import encode_member_key_token

        # Encode every value so a literal text key that resembles a token
        # remains text when the model service decodes this marked request.
        wire_filters = []
        for filt in filters:
            wire_filter = dict(filt)
            if "value" in wire_filter:
                wire_filter["value"] = encode_member_key_token(wire_filter["value"])
            if "values" in wire_filter:
                wire_filter["values"] = [
                    encode_member_key_token(value) for value in wire_filter["values"]
                ]
            wire_filter["member_key_tokens"] = True
            wire_filters.append(wire_filter)
        body["filters"] = wire_filters
    if session_vars:
        # Bug-9453: the Execute's model parameters (see evaluate_kpi_governed).
        body["session_vars"] = dict(session_vars)
    if persona_id:
        params: dict[str, str] | None = {"persona_id": str(persona_id)}
    else:
        params = None
    params = {**(params or {}), **_query_scope_params(model_id)} or None
    # Do not call _headers here: this is a user render, not a scheduler write.
    headers = {"Authorization": f"Bearer {jwt_token}"}
    async with httpx.AsyncClient(timeout=_t_long()) as client:
        resp = await client.post(url, json=body, headers=headers, params=params)
        if resp.status_code >= 400:
            detail = _extract_error_detail(resp)
            raise ValueError(
                f"KPI batch evaluation failed ({resp.status_code}): {detail}"
            )
        payload = resp.json()
    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("KPI batch evaluation returned no results")
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("kpi_id") is None:
            continue
        result[str(row["kpi_id"])] = row
    return result








async def get_model_dimensions(
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
    project_id: str = "",
    persona_id: str | None = None,
) -> list[dict[str, Any]]:
    """
    GET /api/v1/projects/{project_id}/models/{model_id}/dimensions
    Returns list of dimension dicts.

    Bug-6628: ``persona_id`` forwards the resolved persona so the
    model-service applies persona dimension-scope filtering instead of
    calling ``resolve_effective_persona`` (which 403s for multi-persona
    users when no persona is specified).
    """
    if not project_id:
        project_id = await _resolve_project_id(model_id, tenant_slug, jwt_token)
    url = (
        f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}"
        f"/models/{model_id}/dimensions"
    )
    params: dict[str, str] = {"deployed_only": "true"}
    if persona_id:
        params["persona_id"] = str(persona_id)
    params.update(_query_scope_params(model_id))
    async with httpx.AsyncClient(timeout=_t_default()) as client:
        resp = await client.get(
            url, headers=_headers(jwt_token, tenant_slug),
            params=params or None,
        )
        resp.raise_for_status()
        return resp.json()


async def get_model_hierarchies(
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
    project_id: str = "",
    include_details: bool = True,
    persona_id: str | None = None,
) -> list[dict[str, Any]]:
    """
    GET /api/v1/projects/{project_id}/models/{model_id}/hierarchies, or with
    ``include_details=True`` GET .../hierarchies/with-levels: every visible
    hierarchy with its detail payload (levels, links) in one response.

    Bug-17555: the model service binds the caller's catalogue surface through
    the query router on every catalogue read, so one detail read per hierarchy
    cost one router round trip each (17 sequential reads on the demo model).
    The with-levels read binds once and builds each item with the same detail
    builder and surface as the per-hierarchy route.

    Completeness contract (Bug-6623 sub-item 2): the detailed list comes from a
    single response, so any failure raises and no partial, level-less set can
    reach the XMLA metadata cache (``xmla_server._load_model_metadata_cached``
    caches only a non-raising return).

    Bug-6628 / Bug-6800 / Bug-6801(a): ``persona_id`` is forwarded on the read
    that carries the levels, so the model service filters persona-excluded
    levels and the gateway's level list matches the model-service preview.
    """
    if not project_id:
        project_id = await _resolve_project_id(model_id, tenant_slug, jwt_token)
    base_url = (
        f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}"
        f"/models/{model_id}/hierarchies"
    )
    params: dict[str, str] = {"deployed_only": "true"}
    if persona_id:
        params["persona_id"] = str(persona_id)
    params.update(_query_scope_params(model_id))
    url = f"{base_url}/with-levels" if include_details else base_url
    async with httpx.AsyncClient(timeout=_t_medium()) as client:
        resp = await client.get(
            url, headers=_headers(jwt_token, tenant_slug), params=params,
        )
        resp.raise_for_status()
        return resp.json()


async def get_model_personas(
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
    project_id: str = "",
    *,
    client: httpx.AsyncClient | None = None,
    require_available: bool = False,
    security_epoch: int | None = None,
) -> list[dict[str, Any]]:
    """
    GET /api/v1/projects/{project_id}/models/{model_id}/personas?for_audience=true

    Model service returns the caller's persona choices and effective-default
    flags. The gateway uses their identities to enumerate catalogs as
    ``<model.slug>_<persona.slug>``. Viewer choices omit policy details,
    including the withheld-column IDs. Revalidation needs an authoritative
    answer, so callers can require a successful response even for old servers.
    """
    if not project_id:
        project_id = await _resolve_project_id(model_id, tenant_slug, jwt_token)
    if not project_id:
        return []
    cache_enabled = (
        type(security_epoch) is int
        and not require_available
        and _tenant_models_cache_ttl() > 0
        and not _metadata_cache_bypass.get()
    )
    cache_key = _metadata_cache_key(model_id, tenant_slug, jwt_token, project_id, (str(security_epoch),))
    if cache_enabled:
        # Bug-9887: burst cache. Excel's startup Discover re-issues this fan-out
        # on DBSCHEMA_CATALOGS, MDSCHEMA_CATALOGS and MDSCHEMA_CUBES, once per
        # model each time, for identical data.
        cached = _personas_cache_get(cache_key)
        if cached is not None:
            return cached

    async def _load() -> list[dict[str, Any]]:
        url = (
            f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}"
            f"/models/{model_id}/personas?for_audience=true"
        )
        async with AsyncExitStack() as stack:
            active_client = client or await stack.enter_async_context(
                httpx.AsyncClient(timeout=_t_default())
            )
            try:
                resp = await active_client.get(
                    url, headers=_headers(jwt_token, tenant_slug),
                    **({"timeout": _t_default()} if client is not None else {}),
                )
                if resp.status_code == 404 and not require_available:
                    # A complete "no personas" answer, so it is cacheable — the
                    # 404 is the endpoint's absence, not a failed fetch.
                    if cache_enabled:
                        _personas_cache_put(cache_key, [])
                    return []
                resp.raise_for_status()
                personas = resp.json()
                if isinstance(personas, list) and cache_enabled:
                    _personas_cache_put(cache_key, personas)
                return personas
            except Exception as exc:
                # Any failure is an incomplete metadata fan-out; let the caller
                # retain the base catalogue if appropriate but mark the result
                # non-cacheable rather than pinning a silently persona-blind
                # catalogue for the burst TTL (Bug-9061).
                logger.warning(
                    "Failed to list personas for model %s: %s", model_id, exc,
                )
                raise

    if not cache_enabled:
        return await _load()
    return await run_singleflight(
        _personas_inflight,
        cache_key,
        _load,
        max_entries=_PERSONAS_CACHE_MAX_ENTRIES,
    )


# Query router owns these governed views. Keys include tenant, exact token
# digest, model, personas and deployment version. The per-replica cache holds
# at most _FIELD_SURFACE_CACHE_MAX snapshots, expires with the tenant-model
# TTL and drops old snapshots on capacity pressure or restart. Fresh metadata
# bypasses the cache and the same-key in-flight work.
_fact_group_views_cache: dict[tuple[str, ...], tuple[float, dict[str, list[dict[str, str]]]]] = {}
# Same identity and entry cap as the cache. Tracks only active shared loads;
# completion removes each flight. Restart loses the waiters and their work.
_fact_group_views_inflight: dict[
    tuple[str, ...], asyncio.Task[dict[str, list[dict[str, str]]]]
] = {}


def fact_group_view_client() -> httpx.AsyncClient:
    """One HTTP client for a catalogue Discover's model-service/router fan-out."""
    return httpx.AsyncClient(timeout=_t_idle())


async def get_model_fact_group_views(
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
    personas: list[dict[str, Any]],
    deployed_version_id: str = "",
    *,
    client: httpx.AsyncClient | None = None,
    model_generation: tuple[str, ...] = (),
) -> dict[str, list[dict[str, str]]]:
    """The fact groups each caller of one model can use, for one catalogue per group.

    Keyed by persona slug ("" for the whole model). Which groups a caller can
    use and what each is called both come from the query router's answer for
    the deployed model (``GET .../fact-groups``, Bug-11288): exactly the groups
    the caller's field list lists, proved by the same governed checks without
    building that whole list. A change that is not deployed changes no
    catalogue. A model whose callers see fewer than two groups has no group
    catalogue.
    """
    key = (model_id, tenant_slug, hashlib.sha256(jwt_token.encode()).hexdigest(),
           ",".join(sorted(str(p.get("id")) for p in personas)), str(deployed_version_id or ""), *model_generation)
    ttl = _tenant_models_cache_ttl()
    cache_enabled = bool(model_generation) and ttl > 0 and not _metadata_cache_bypass.get()
    if cache_enabled:
        cached = _fact_group_views_cache.get(key)
        if cached and cached[0] > time.monotonic():
            return copy.deepcopy(cached[1])

    async def _load() -> dict[str, list[dict[str, str]]]:
        def usable(answer: httpx.Response) -> list[dict[str, str]] | None:
            if answer.status_code == 403:
                # The owner's own answer for this view (a user with several
                # personas has to choose one): it is not offered. Any other
                # failure is raised, so a missing answer is never read as "none".
                return None
            answer.raise_for_status()
            groups = [
                {"id": str(g["id"]), "slug": str(g["slug"]), "name": str(g["name"])}
                for g in answer.json().get("fact_groups") or [] if g.get("slug")
            ]
            return sorted(groups, key=lambda g: (g["name"], g["id"]))

        # No overall time limit of the gateway's own: the BI tool decides how
        # long it waits. An in-flight answer shared with another Discover may
        # finish after one caller disconnects; the HTTP idle limit still applies.
        async with AsyncExitStack() as stack:
            active_client = client or await stack.enter_async_context(
                fact_group_view_client()
            )
            async def fact_groups(persona: dict[str, Any] | None) -> httpx.Response:
                return await active_client.get(
                    f"{settings.QUERY_ROUTER_URL}/api/v1/models/{model_id}/fact-groups",
                    headers={"Authorization": f"Bearer {jwt_token}"},
                    params={"persona_id": str(persona["id"])} if persona else {},
                    **({"timeout": _t_idle()} if client is not None else {}),
                )

            views: dict[str, list[dict[str, str]]] = {}
            whole = usable(await fact_groups(None))
            if whole is None or len(whole) > 1:
                callers = [p for p in personas if p.get("slug")]
                # One answer per persona, asked together: the first catalogue
                # request after a restart waits for the slowest, not for their sum.
                # Each persona is asked on its own; a refusal of the view without a
                # persona does not hide the personas' catalogues.
                offered = {persona["slug"]: groups
                           for persona, answer in zip(callers, await asyncio.gather(*[fact_groups(p) for p in callers]))
                           if (groups := usable(answer)) is not None}
                # A model one fact group of which is all its callers see has no group catalogue.
                if len({g["id"] for groups in [whole or [], *offered.values()] for g in groups}) > 1:
                    views = {**({"": whole} if whole else {}), **offered}
        if cache_enabled:
            if len(_fact_group_views_cache) >= _FIELD_SURFACE_CACHE_MAX:
                _fact_group_views_cache.clear()
            _fact_group_views_cache[key] = (time.monotonic() + ttl, views)
        return views

    if not cache_enabled:
        return await _load()
    return copy.deepcopy(await run_singleflight(
        _fact_group_views_inflight,
        key,
        _load,
        max_entries=_FIELD_SURFACE_CACHE_MAX,
    ))


async def get_model_snapshot(
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
    project_id: str = "",
) -> dict[str, Any]:
    """Fetch exported model metadata used for table-grained JDBC relations."""
    if not project_id:
        project_id = await _resolve_project_id(model_id, tenant_slug, jwt_token)
    if not project_id:
        return {}
    url = (
        f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}"
        f"/models/{model_id}/snapshot-export"
    )
    async with httpx.AsyncClient(timeout=_t_medium()) as client:
        resp = await client.get(url, headers=_headers(jwt_token, tenant_slug))
        resp.raise_for_status()
        payload = resp.json()
        return ((payload.get("bundle") or {}).get("snapshot") or {})


async def get_model_version_snapshot(
    model_id: str,
    version_id: str,
    tenant_slug: str,
    jwt_token: str,
    project_id: str = "",
) -> dict[str, Any]:
    """Fetch authoring metadata for the privileged Looker adapter."""
    if not project_id:
        project_id = await _resolve_project_id(model_id, tenant_slug, jwt_token)
    if not project_id:
        return {}
    url = (
        f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}"
        f"/models/{model_id}/versions/{version_id}"
    )
    async with httpx.AsyncClient(timeout=_t_medium()) as client:
        resp = await client.get(
            url, headers=_headers(jwt_token, tenant_slug),
            params={"include_source_connection_types": "true"},
        )
        resp.raise_for_status()
        payload = resp.json()
        snapshot = payload.get("snapshot") if isinstance(payload, dict) else None
        if not isinstance(snapshot, dict):
            return {}
        return {**snapshot, "source_connection_types": payload.get("source_connection_types") or {}}


async def get_hierarchy_preview(
    model_id: str,
    hierarchy_id: str,
    tenant_slug: str,
    jwt_token: str,
    project_id: str = "",
    *,
    sample_size: int = 1000,
    expand_level: int | None = None,
    parent_key: Any = None,
    parent_key_present: bool = False,
    persona_id: str | None = None,
    include_key_path: bool = False,
    ancestor_keys: list[Any] | None = None,
    include_level_counts: bool = True,
    member_path: list[Any] | None = None,
) -> dict[str, Any]:
    """
    GET /api/v1/projects/{project_id}/models/{model_id}/hierarchies/{hierarchy_id}/preview

    Bug-9871: ``ancestor_keys`` (root first, the levels above ``parent_key``)
    bound a drill by the full ancestor path so repeated keys under different
    ancestors (month 9 of every year) are not returned together.

    Bug-5424: ``persona_id`` scopes the preview to the resolved persona so
    a restricted persona cannot see hierarchy members it should not —
    mirrors the Bug-5189 pattern for dimension members.

    Bug-3617 (Phase 0.5b): ``include_key_path`` asks the model-service to return
    each member's full ancestor key path when it can (a parent-less whole-level
    enumeration), so the XMLA layer can build the canonical composite member
    unique name without per-member drill queries.

    Bug-9895: ``include_level_counts=False`` suppresses the per-level distinct
    probes. Every one of them is now a routed query on the persona model query,
    and this path reads only ``members`` — never ``levels_summary`` — so the
    XMLA caller turns them off rather than paying for counts it discards.
    """
    if not project_id:
        project_id = await _resolve_project_id(model_id, tenant_slug, jwt_token)
    url = (
        f"{settings.MODEL_SERVICE_URL}/api/v1/projects/{project_id}/models/{model_id}"
        f"/hierarchies/{hierarchy_id}/preview"
    )
    params: dict[str, Any] = {"sample_size": sample_size, "deployed_only": "true"}
    if expand_level is not None:
        params["expand_level"] = expand_level
    if member_path is not None:
        from shared.typed_member_ref import encode_member_key_token

        params["member_path"] = [encode_member_key_token(key) for key in member_path]
    if parent_key is not None or parent_key_present:
        from shared.typed_member_ref import encode_member_key_token

        params["parent_key"] = encode_member_key_token(parent_key)
        params["typed_keys"] = True
        if ancestor_keys:
            params["ancestor_keys"] = [encode_member_key_token(key) for key in ancestor_keys]
    if persona_id is not None:
        params["persona_id"] = persona_id
    if include_key_path:
        params["include_key_path"] = True
    if not include_level_counts:
        params["include_level_counts"] = False
    params.update(_query_scope_params(model_id))
    async with httpx.AsyncClient(timeout=_t_long()) as client:
        resp = await client.get(url, headers=_headers(jwt_token, tenant_slug), params=params)
        resp.raise_for_status()
        return resp.json()


async def _resolve_project_id(
    model_id: str,
    tenant_slug: str,
    jwt_token: str,
) -> str:
    """
    Find which project a model belongs to by listing all tenant models.
    Returns the project_id string, or empty string if not found.
    """
    try:
        all_models = await list_all_models_for_tenant(tenant_slug, jwt_token)
        for m in all_models:
            if str(m.get("id")) == str(model_id):
                return str(m.get("project_id", ""))
    except Exception as exc:
        logger.warning("Failed to resolve project_id for model %s: %s", model_id, exc)
    return ""


async def get_dimension_members(
    model_id: str,
    dimension_name: str,
    tenant_slug: str,
    jwt_token: str,
    *,
    persona_id: str | None = None,
    limit: int | None = None,
    execution_context: bool = False,
    session_vars: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    POST /api/v1/discover/members to the query-router.
    Fetches the actual database values for a dimension to populate
    XMLA Discovery responses (MDSCHEMA_MEMBERS, levels, etc.)

    Returns a dict with 'members' list and 'levels' list.

    ``execution_context`` requests typed member values, completeness and the
    executed deployment identity through the existing Execute owner. Its
    ``session_vars`` must match the parent XMLA Execute. Members arrive in
    ascending key order; with ``limit``, ``complete`` means they are exactly
    the first ``limit`` members (Bug-11543).

    Bug-5189: ``persona_id`` scopes the query to the resolved persona so
    a restricted persona cannot enumerate dimension members it should
    not see.

    Bug-9865: ``limit`` bounds the SOURCE query to the number of members the
    caller will actually emit. Member discovery otherwise always asks for
    ``MEMBER_DISCOVERY_LIMIT`` (100,000) distinct values, so a whole-cube
    browse — which discards everything past the XMLA page cap — ran one
    unbounded ``SELECT DISTINCT ... ORDER BY`` per dimension and threw most of
    each result away. Pass it ONLY when the caller is genuinely emitting a
    bounded page; a specific-member lookup must stay uncapped or the member it
    is resolving can fall off the end. ``None`` preserves the previous
    behaviour.
    """
    url = f"{settings.QUERY_ROUTER_URL}/api/v1/discover/members"
    headers = _router_query_headers(jwt_token)
    body: dict[str, Any] = {
        "model_id": str(model_id),
        "dimension_name": dimension_name,
    }
    if persona_id:
        body["persona_id"] = persona_id
    if limit is not None and limit > 0:
        body["limit"] = int(limit)
    if execution_context:
        body["execution_context"] = True
        if session_vars:
            body["session_vars"] = dict(session_vars)
    body.update(_query_scope_body(model_id, pin_deployment=execution_context and bool(session_vars)))
    async with httpx.AsyncClient(timeout=_t_long()) as client:
        resp = await client.post(url, json=body, headers=headers)
        resp.raise_for_status()
        return resp.json()

class NamedQueryVisibilityUnavailable(RuntimeError):
    """The Named Query visibility verdict could not be read (C6DR-F1).

    Distinct from an EMPTY verdict, which is a real answer: a persona that
    narrows away every Named Query is a correct, cacheable result. Unobtainable
    is not cacheable -- see the Bug-9061 completeness rule in
    ``fetch_model_metadata``.
    """

    @property
    def status_code(self) -> int | None:
        cause = self.__cause__
        return cause.response.status_code if isinstance(cause, httpx.HTTPStatusError) else None

    @property
    def refusal(self) -> str | None:
        """The router's public reason when it refused the caller, e.g. no persona assigned."""
        return governed_error_detail(self.__cause__.response) if self.status_code == 403 else None


def _access_refusal(result: Any) -> str | None:
    """The public reason if *result* is a refusal of this user, not an outage."""
    if isinstance(result, NamedQueryVisibilityUnavailable):
        return result.refusal
    if isinstance(result, httpx.HTTPStatusError) and result.response.status_code == 403:
        try:
            detail = result.response.json()["detail"]
            if detail["error_code"] == "PERSONA_ASSIGNMENT_REQUIRED":
                return governed_error_detail(result.response)
        except (ValueError, KeyError, TypeError):
            pass
    return None


async def get_deployed_named_queries(
    model_id: str,
    jwt_token: str,
    persona_id: str | None,
    deployed_version_id: str | None = None,
    *,
    include_withdrawn: bool = False,
) -> list[dict[str, Any]]:
    """Deployed Named Queries that bind for this surface, with proved types.

    Bug-9186 / audit rows A14, A15. Rule 4 makes visibility follow from
    binding, and the query-router owns the bind, so the gateway asks it rather
    than deciding for itself from a name scan over the definition text. One
    call per surface, not one per Named Query; the router caches each verdict
    on (model, persona, definition).

    ``persona_id`` names a persona VARIANT catalogue. It is omitted for the
    base surface, and the router then resolves the CALLER'S OWN effective
    persona from the bearer — the same resolution ``/execute`` performs. That
    matters: a viewer connects to the base catalogue, so deciding "no persona
    id means no narrowing" here would have left every base-surface catalogue
    unfiltered, which is the hole this closes. A privileged caller genuinely
    has no persona and gets every Named Query back.

    JDBC requests withdrawn identities so its metadata revision can detect a
    withdrawal. Other consumers receive only the usable catalogue rows.

    Fail CLOSED on any failure -- but SAY SO. The caller still advertises no
    Named Query relation (the same direction as the rule this replaces, which
    hid every Named Query on any narrowed surface), and it must also be able to
    tell "the verdict says nothing binds" from "the verdict could not be read".
    C6DR-F1: those two were both an empty set, so a metadata build during a
    brief query-router outage produced an @NQ-less catalogue that the Bug-9061
    completeness gate then CACHED as a good result, hiding every Named Query
    relation for the whole TTL. Unobtainable raises; empty returns empty.
    """
    url = (
        f"{settings.QUERY_ROUTER_URL}/api/v1/models/{model_id}/named-objects"
    )
    headers = {"Authorization": f"Bearer {jwt_token}"}
    if include_withdrawn:
        headers.update(internal_request_headers())
    params = {"persona_id": str(persona_id)} if persona_id else None
    params = {**(params or {}), **_query_scope_params(model_id), "include_named_sets": "false"}
    if deployed_version_id:
        params["expected_deployed_version_id"] = deployed_version_id
    try:
        async with httpx.AsyncClient(timeout=_t_long()) as client:
            resp = await client.get(url, headers=headers, params=params)
            resp.raise_for_status()
            body = resp.json()
        queries = body.get("named_queries") if isinstance(body, dict) else None
        if not isinstance(queries, list) or any(not isinstance(query, dict) for query in queries):
            raise ValueError("Invalid Named Query catalogue response")
        withdrawn = body.get("withdrawn_named_queries")
        if include_withdrawn and (
            not isinstance(withdrawn, dict)
            or any(not name.strip() or not isinstance(query_id, str) for name, query_id in withdrawn.items())
        ):
            raise ValueError("Invalid withdrawn Named Query reservations")
    except Exception as exc:
        logger.error(
            "Bug-9186: the Named Query visibility catalogue could not be read "
            "for model %s persona %s; advertising no Named Query relations on "
            "that surface (fail closed): %s", model_id, persona_id, exc,
        )
        raise NamedQueryVisibilityUnavailable(str(exc)) from exc
    if deployed_version_id and body.get("deployed_version_id") != deployed_version_id:
        raise NamedQueryVisibilityUnavailable("Named Query catalogue deployment changed")
    if include_withdrawn:
        queries.extend(
            {"id": query_id, "name": name, "withdrawn": True}
            for name, query_id in withdrawn.items()
        )
        queries.sort(key=lambda nq: str(nq.get("name") or "").lower())
    return queries


def model_cache_generation(model: dict[str, Any]) -> tuple[str, ...]:
    """The model owner's live deployment and security cache identity."""
    deploy_epoch, security_epoch = model.get("deploy_epoch"), model.get("security_epoch")
    if type(deploy_epoch) is not int or type(security_epoch) is not int:
        return ()
    return str(deploy_epoch), str(security_epoch)


async def current_metadata_revision(
    model_id: str | None, project_id: str | None,
    tenant_slug: str, jwt_token: str, *, named_queries: bool = True,
) -> tuple[tuple[str, ...] | None, dict[str, Any] | None, list[dict[str, Any]] | None]:
    """Read the model's deployment, project policy and Named Query generations.

    A listing without Named Query relations is validated without reading them
    (``named_queries=False``): the router plans every definition to answer.
    """
    if not model_id or not project_id:
        return None, None, None
    try:
        models = await list_models_for_project(project_id, tenant_slug, jwt_token)
    except Exception:
        return None, None, None
    model = next((row for row in models if str(row.get("id")) == str(model_id)), None)
    if model is None:
        return None, None, None
    if str(model.get("status") or "").lower() == "disabled":
        return None, None, None
    version = str(model.get("deployed_version_id") or "")
    if not version:
        return None, None, None
    generation = model_cache_generation(model)
    if not generation:
        return None, model, None
    # A composite is bound over operand models in the same project. Include
    # generations from the live, authorized project listing already read above.
    peers = sorted(
        (str(row["id"]), str(row.get("deployed_version_id") or ""), *model_cache_generation(row))
        for row in models if row.get("id") and str(row["id"]) != str(model_id)
    )
    if any(len(peer) != 4 for peer in peers):
        return None, model, None
    revision = [str(model_id), version, *generation, json.dumps(peers)]
    if not named_queries:
        return tuple(revision), model, None
    try:
        details = await get_deployed_named_queries(
            model_id, jwt_token, None, version, include_withdrawn=True,
        )
    except NamedQueryVisibilityUnavailable:
        return None, model, None
    for detail in sorted(details, key=lambda row: str(row.get("id") or "")):
        revision.extend((
            str(detail.get("id") or ""),
            "withdrawn" if detail.get("withdrawn") else str(detail.get("artifact_generation") or ""),
        ))
    return tuple(revision), model, details


async def persona_visible_named_queries(
    model_id: str, jwt_token: str, persona_id: str | None,
) -> set[str]:
    """Names from the router's bound Named Query catalogue."""
    return {
        str(nq.get("name") or "").strip().lower()
        for nq in await get_deployed_named_queries(model_id, jwt_token, persona_id)
        if str(nq.get("name") or "").strip()
    }


# ---------------------------------------------------------------------------
# Metadata helpers -- build INFORMATION_SCHEMA inputs from model-service data
# ---------------------------------------------------------------------------

def _base_relation_persona(personas: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Consume the model service's default persona verdict without re-deriving it."""
    return next((persona for persona in personas if persona.get("applies_by_default")), None)


def _connection_personas(personas: list[dict], persona_id: str | None) -> list[dict]:
    """Bind a connection that names a persona to that persona alone.

    The named persona is the connection's default, so the base relation, its
    scorecard and the Named Queries all carry it.
    """
    if persona_id is None:
        return personas
    named = [
        {**persona, "applies_by_default": True}
        for persona in personas if str(persona.get("id")) == persona_id
    ]
    if not named:
        raise ModelMetadataUnavailable("The connection's persona is no longer available.")
    return named


def _catalogue_persona_variants(personas: list[dict]) -> list[tuple[str, bool, dict]]:
    base = _base_relation_persona(personas)
    variants: list[tuple[str, bool, dict]] = []
    if base is not None or not personas or any(
        persona.get("automatic_selection_allowed") is True for persona in personas
    ):
        variants.append(("", bool(base and base.get("includes_hidden_columns")), base or {}))
    variants.extend(
        (f"_{persona['slug']}", bool(persona.get("includes_hidden_columns")), persona)
        for persona in personas if persona.get("slug")
    )
    return variants


# ---------------------------------------------------------------------------
# Bug-10535 — lazy, per-relation JDBC catalogue
# ---------------------------------------------------------------------------
# A workspace JDBC connection (dbname = tenant) used to build every model's
# governed field surface (one router bind per model-persona relation) before
# it answered its first statement: 48-88 s on the demo workspace, so BI tools
# gave up. The relation LIST needs only the deployed model and persona list;
# the COLUMN list of one model-persona relation needs that relation's field
# surface. ``defer_field_surfaces=True`` returns the list with a
# ``DeferredRelationColumns`` per model-persona relation; the JDBC server
# builds a relation's columns only when a statement needs them.
#
# The per-model listing fetches run concurrently (bounded) with a per-model
# timeout. A slow or failing model makes the listing temporarily unavailable.
_METADATA_FETCH_CONCURRENCY = 8
_METADATA_FETCH_TIMEOUT_SECONDS = 30.0
# Bug-10548: model-service requests one relation listing keeps in flight.
_METADATA_REQUEST_CONCURRENCY = 2


def metadata_request_concurrency() -> int:
    try:
        return max(1, int(os.environ.get(
            "GATEWAY_JDBC_METADATA_REQUEST_CONCURRENCY", _METADATA_REQUEST_CONCURRENCY,
        )))
    except (TypeError, ValueError):
        return _METADATA_REQUEST_CONCURRENCY


def metadata_fetch_concurrency() -> int:
    try:
        return max(1, int(os.environ.get(
            "GATEWAY_JDBC_METADATA_CONCURRENCY", _METADATA_FETCH_CONCURRENCY,
        )))
    except (TypeError, ValueError):
        return _METADATA_FETCH_CONCURRENCY


def metadata_fetch_timeout() -> float:
    """Seconds one model's listing or one relation's columns may take."""
    try:
        value = float(os.environ.get(
            "GATEWAY_JDBC_METADATA_TIMEOUT_SECONDS", _METADATA_FETCH_TIMEOUT_SECONDS,
        ))
    except (TypeError, ValueError):
        return _METADATA_FETCH_TIMEOUT_SECONDS
    return value if value > 0 else _METADATA_FETCH_TIMEOUT_SECONDS


class FieldSurfaceUnavailable(Exception):
    """The router could not bind one model-persona relation's field surface."""

    @property
    def refusal(self) -> str | None:
        """The router's public reason if it refused this user."""
        return _access_refusal(self.__cause__)


class DeferredRelationColumns:
    """Builds one model-persona relation's governed columns on first use.

    Concurrent callers share one build; a failed build is retried by the next
    caller, a successful one is kept for the life of this object (the life of
    the cached listing or of the connection that holds it).
    """

    def __init__(self, relation: str, build) -> None:
        self.relation = relation
        self._build = build
        self._bypass_metadata_cache = _metadata_cache_bypass.get()
        self._task: asyncio.Task | None = None
        self._columns: list[dict] | None = None

    async def load(self) -> list[dict]:
        if self._columns is not None:
            return [dict(col) for col in self._columns]
        if self._task is None or (
            self._task.done()
            and (self._task.cancelled() or self._task.exception() is not None)
        ):
            # A deferred build can start after fetch_model_metadata has
            # exited its uncached refresh context.
            bypass_token = _metadata_cache_bypass.set(
                self._bypass_metadata_cache or _metadata_cache_bypass.get(),
            )
            try:
                self._task = asyncio.ensure_future(self._build())
            finally:
                _metadata_cache_bypass.reset(bypass_token)
            # A build that outlives its timed-out caller must not be reported
            # as an unretrieved exception; the next caller retries it.
            self._task.add_done_callback(
                lambda task: task.cancelled() or task.exception()
            )
        # Shield: a caller that times out does not cancel the shared build, so
        # a slow surface still completes and serves the next request.
        columns = await asyncio.shield(self._task)
        self._columns = columns
        return [dict(col) for col in columns]


async def _governed_variant_columns(
    *,
    model: dict,
    mid: str,
    jwt_token: str,
    table_name: str,
    persona: dict,
    include_hidden: bool,
    deployed_version_id,
    dimensions: list,
    measures: list,
    kpis: list,
    column_rows: dict,
    uda_rows: dict,
    field_surface: dict | None = None,
    adapter_table_connectors: dict[str, str | None] | None = None,
) -> list[dict]:
    """Columns of one model-persona relation: the fields its governed bind keeps."""

    _pid = str(persona["id"]) if persona and persona.get("id") else None
    use_bound_metadata = deployed_version_id is not None and field_surface is None
    try:
        field_surface = field_surface if field_surface is not None else await get_model_field_surface(
            mid, jwt_token, persona_id=_pid,
            deployed_version_id=deployed_version_id,
            **({"include_jdbc_fields": True} if use_bound_metadata else {}),
        )
        if use_bound_metadata:
            dimensions = field_surface["jdbc_fields"]["dimensions"]
            measures = field_surface["jdbc_fields"]["measures"]
    except Exception as exc:
        raise FieldSurfaceUnavailable(
            f"Governed field surface unavailable for {table_name}: {exc}"
        ) from exc
    descriptions = field_surface.get("glossary_descriptions", {})
    cols: list[dict] = []
    ordinal = 1
    for dim in dimensions_from_field_surface(dimensions, field_surface):
        is_hidden = (
            not dim.get("is_shared")
            and str(dim.get("id", "")) in field_surface.get("hidden_dimensions", set())
        )
        description = descriptions.get("dimensions", {}).get(str(dim.get("id"))) or dim.get("description") or ""
        source_column = column_rows.get(str(dim.get("source_column_id")), {})
        data_type = (dim.get("data_type") or source_column.get("data_type")
                     or uda_rows.get(str(dim.get("user_defined_attribute_id")), {}).get("output_data_type")
                     or "text")
        if adapter_table_connectors is not None:
            from shared.type_family import resolve_source_scalar_type

            data_type = resolve_source_scalar_type(
                data_type, adapter_table_connectors.get(str(source_column.get("model_table_id"))),
            )
        cols.append({
            "name": dim.get("name", ""),
            "is_star_column": dim.get("is_star_column", True),
            "display_name": dim.get("display_name") or dim.get("name", ""),
            "description": description,
            "display_folder": dim.get("display_folder") or "",
            "data_type": data_type,
            "ordinal_position": ordinal,
            "kind": "dimension",
            "is_hidden": is_hidden,
            "is_nullable": bool(dim.get("is_nullable",
                column_rows.get(str(dim.get("source_column_id")), {}).get("is_nullable", True))),
            "is_primary_key": bool(
                dim.get("is_primary_key",
                        column_rows.get(str(dim.get("source_column_id")), {}).get("is_primary_key"))
            ),
        })
        ordinal += 1
    for measure in measures:
        is_hidden = str(measure.get("id", "")) in field_surface.get("hidden_measures", set())
        if str(measure.get("id", "")) not in field_surface["measures"]:
            continue
        description = (
            descriptions.get("measures", {}).get(str(measure.get("id"))) or measure.get("description") or ""
        )
        cols.append({
            "name": measure.get("name", ""),
            "is_star_column": measure.get("is_star_column", True),
            "display_name": measure.get("display_name") or measure.get("name", ""),
            "description": description,
            "display_folder": measure.get("display_folder") or "",
            "data_type": measure.get("data_type") or _measure_sql_type(measure.get("default_agg")),
            "ordinal_position": ordinal,
            "kind": "measure",
            "is_hidden": is_hidden,
            "is_nullable": bool(measure.get("is_nullable",
                column_rows.get(str(measure.get("source_column_id")), {}).get("is_nullable", True))),
            "is_primary_key": False,
        })
        ordinal += 1

    # Inline KPI columns use the model service's governed catalogue for the
    # effective persona. A KPI is admitted when its evaluation statements
    # bind over that persona's model through the query router.
    if model.get("expose_kpis_inline") and kpis:
        for kpi in kpis:
            kpi_name = kpi.get("name", "")
            if not kpi_name:
                continue
            kpi_display = kpi.get("display_name") or kpi_name
            cols.append({
                "name": f"{KPI_FIELD_PREFIX}{kpi_name}",
                "display_name": f"{KPI_FIELD_PREFIX}{kpi_display}",
                "description": kpi.get("description") or "",
                "display_folder": kpi.get("display_folder") or "KPIs",
                "data_type": "float8",
                "ordinal_position": ordinal,
                "kind": "measure",
                "is_hidden": False,
                "is_nullable": True,
                "is_primary_key": False,
            })
            ordinal += 1
    return cols


async def _variant_columns_with_inline_kpis(load_kpis, **variant) -> list[dict]:
    """Columns of a relation whose model shows its KPIs as fields, read on first use."""
    return await _governed_variant_columns(kpis=await load_kpis(), **variant)


def _metadata_cache_scope(
    project_slug: str | None, defer_field_surfaces: bool, persona_id: str | None = None,
    defer_derived_relations: bool = False,
):
    """Cache-key scope: a deferred listing is a different value from a full one,
    and a connection that names a persona has its own listing."""
    if defer_derived_relations:
        project_slug = f"{project_slug or ''}\x00without-derived"
    if not defer_field_surfaces and persona_id is None:
        return project_slug
    scope = f"{project_slug or ''}\x00{'deferred' if defer_field_surfaces else 'full'}"
    return scope if persona_id is None else f"{scope}\x00{persona_id}"


async def fetch_model_metadata(
    model_id: str | None,
    tenant_slug: str,
    jwt_token: str,
    project_slug: str | None = None,
    *,
    project_id: str | None = None,
    use_cache: bool = False,
    defer_field_surfaces: bool = False,
    defer_derived_relations: bool = False,
    persona_id: str | None = None,
):
    """Fetch metadata, coalescing only the cache-enabled startup path.

    ``defer_field_surfaces`` (Bug-10535) returns a 13th element: the
    ``DeferredRelationColumns`` of every model-persona relation, whose column
    list is empty until the caller loads it.

    ``defer_derived_relations`` leaves the ``$KPIs`` and ``@`` Named Query
    relations out and reads neither list, because each list binds every KPI or
    definition of a model for one persona. Use it only for a statement that
    neither lists relations nor names one of them.

    ``persona_id`` is the persona the connection named at sign-in.
    """
    revision = fresh_model = named_query_details = None
    if use_cache and model_id and _tenant_models_cache_ttl() > 0:
        revision, fresh_model, named_query_details = await current_metadata_revision(
            model_id, project_id, tenant_slug, jwt_token,
            **({"named_queries": False} if defer_derived_relations else {}),
        )
    if revision is None:
        bypass_token = _metadata_cache_bypass.set(True)
        try:
            return await _fetch_model_metadata_uncached(
                model_id, tenant_slug, jwt_token, project_slug,
                use_cache=use_cache and model_id is not None,
                defer_field_surfaces=defer_field_surfaces,
                defer_derived_relations=defer_derived_relations,
                project_id=project_id, fresh_model=fresh_model,
                connection_persona_id=persona_id,
            )
        finally:
            _metadata_cache_bypass.reset(bypass_token)
    scope = _metadata_cache_scope(
        project_slug, defer_field_surfaces, persona_id, defer_derived_relations,
    )
    cache_key = _metadata_cache_key(model_id, tenant_slug, jwt_token, scope, revision)
    cached = _metadata_cache_get(model_id, tenant_slug, jwt_token, scope, revision)
    if cached is not None:
        return cached
    return await run_singleflight(
        _metadata_inflight,
        cache_key,
        lambda: _fetch_model_metadata_uncached(
            model_id,
            tenant_slug,
            jwt_token,
            project_slug,
            use_cache=True,
            defer_field_surfaces=defer_field_surfaces,
            defer_derived_relations=defer_derived_relations,
            revision=revision,
            project_id=project_id,
            fresh_model=fresh_model,
            named_query_details=named_query_details,
            connection_persona_id=persona_id,
        ),
        max_entries=_METADATA_CACHE_MAX_ENTRIES,
    )


async def _fetch_model_metadata_uncached(
    model_id: str | None,
    tenant_slug: str,
    jwt_token: str,
    project_slug: str | None = None,
    *,
    use_cache: bool = False,
    defer_field_surfaces: bool = False,
    defer_derived_relations: bool = False,
    revision: tuple[str, ...] | None = None,
    project_id: str | None = None,
    fresh_model: dict[str, Any] | None = None,
    named_query_details: list[dict[str, Any]] | None = None,
    connection_persona_id: str | None = None,
) -> tuple[
    list[str],
    dict[str, list[dict]],
    dict[str, str],
    dict[str, str],
    dict[str, dict],
    dict[str, str | None],
    dict[str, bool],
    dict[str, str],
    dict[str, list[dict[str, str]]],
    dict[str, int | float | None],
    set[str],
    dict[str, str],
]:
    """
    Fetch measures and dimensions and return:
      - model_names:          [table_name, ...]
      - table_columns:        {table_name: [col_dict, ...]}
      - table_model_id:       {relation_name: model_id}
      - table_descriptions:   {table_name: description}
      - table_trust_meta:     {table_name: {last_refreshed_at, source_system, owner}}
      - table_persona_id:     {table_name: persona_id | None}  (None = business base)
      - table_include_hidden: {table_name: bool}  persona.includes_hidden_columns
      - table_query_name:     {relation_name: canonical model slug or Named Query for execution}
      - table_foreign_keys:   {table_name: declared key-backed join metadata}
      - table_row_estimates:  {table_name: known semantic table row estimate}
      - looker_relations:      known generated adapter names for exposure or disabled detection
      - table_project_slug:   {table_name: project slug for schema grouping}

    Phase 8 persona-as-catalog: each model is exposed as a business
    base table ``<slug>`` plus one ``<slug>_<persona.slug>`` sibling
    per persona. Persona allow lists trim the column set; a persona
    with ``includes_hidden_columns`` keeps the hidden columns visible.

    If model_id is given, only that model is fetched (single table).
    If model_id is None, ALL enabled models for the tenant are fetched.

    Raises :class:`ModelMetadataUnavailable` when the metadata cannot be
    determined (Bug-9213/9218). It must NOT be reported as "this tenant has no
    tables" or "unknown model" — see that exception's docstring.

    ``use_cache`` serves a short-TTL burst cache of the whole fan-out
    (Bug-9061). It is OPT-IN because the CLS revalidation path
    (``_refresh_catalogue_if_stale``) exists precisely to defeat caching: its
    default TTL is 0 so a tightened persona restriction hides columns
    immediately, and serving that path from a 30 s cache would silently undo a
    security contract.
    """
    # The per-model loop below REBINDS ``project_slug`` (``project_slug =
    # m.get("project_slug", "public")``), so by the time the cache is written
    # the parameter no longer holds the caller's scope. Capture it now and key
    # both the read and the write on this — otherwise every entry is stored
    # under a scope nobody looks it up by, and the cache never hits.
    _scope_project_slug = _metadata_cache_scope(
        project_slug, defer_field_surfaces, connection_persona_id, defer_derived_relations,
    )
    if use_cache and revision is not None:
        cached = _metadata_cache_get(
            model_id, tenant_slug, jwt_token, _scope_project_slug, revision
        )
        if cached is not None:
            return cached
    # A scoped failure can carry the exact model in the diagnostic.
    strict = model_id is not None
    try:
        if fresh_model is not None:
            all_models = [dict(fresh_model)]
        elif use_cache and model_id and project_id:
            all_models = [dict(row) for row in await list_models_for_project(
                project_id, tenant_slug, jwt_token,
            ) if row.get("deployed_version_id") and str(
                row.get("status") or ""
            ).lower() != "disabled"]
        elif use_cache:
            all_models = await list_all_models_for_tenant(tenant_slug, jwt_token)
        else:
            # The wrapper's context-local bypass keeps this path uncached while
            # preserving the long-standing two-argument call contract used by
            # direct callers and test doubles.
            all_models = await list_all_models_for_tenant(tenant_slug, jwt_token)
    except ModelMetadataUnavailable:
        raise
    except Exception as exc:
        logger.error(
            "Failed to list models for tenant %s: %s — refusing to serve an "
            "empty catalogue (Bug-9213: an absence is not a failure)",
            tenant_slug, exc,
        )
        raise ModelMetadataUnavailable(
            f"Model metadata for tenant {tenant_slug!r} is unavailable: {exc}"
        ) from exc
    # A project-scoped list carries no failed_projects, so only a tenant
    # listing's own result can mark the lookup incomplete.
    failed_projects = getattr(all_models, "failed_projects", ())
    if listing_incomplete_for_project(
        failed_projects, project_slug,
    ):
        raise ModelMetadataUnavailable(
            f"Model listing for tenant {tenant_slug!r} is incomplete "
            f"({len(failed_projects)} project(s) "
            f"could not be listed)."
        )

    if project_id and use_cache and model_id:
        for model in all_models:
            model["project_id"] = project_id
            model["project_slug"] = project_slug or model.get("project_slug") or "public"

    # Bug-5878: an optional project scope (3-part JDBC dbname
    # <tenant>/<project>/<model>) narrows every match below.
    def _in_project(m: dict) -> bool:
        return (
            project_slug is None
            or str(m.get("project_slug", "")).lower() == project_slug.lower()
        )

    if model_id:
        target_models = [
            m for m in all_models
            if str(m.get("id")) == str(model_id) and _in_project(m)
        ]
        if not target_models:
            mid_lower = str(model_id).lower()
            target_models = [
                m for m in all_models
                if (
                    str(m.get("slug", "")).lower() == mid_lower
                    or str(m.get("name", "")).lower() == mid_lower
                )
                and _in_project(m)
            ]
    else:
        target_models = [m for m in all_models if _in_project(m)]
    named_query_scope = strict and len(target_models) == 1 and not defer_derived_relations

    # Keep collecting bounded per-model results, but publish only a complete
    # listing. A failed catalogue must also stay out of the burst cache.
    _degraded_models = 0
    _refused_reason = None
    _single_variant = True

    def adapter_authoring(model: dict) -> bool:
        # The generated adapters are a Technical view, not part of a named persona.
        return (
            connection_persona_id is None
            and settings.LOOKER_GATEWAY_ENABLED
            and model.get("looker_catalogue_allowed") is True
        )

    model_names: list[str] = []
    table_columns: dict[str, list[dict]] = {}
    table_model_id: dict[str, str] = {}
    table_descriptions: dict[str, str] = {}
    table_trust_meta: dict[str, dict] = {}
    table_persona_id: dict[str, str | None] = {}
    table_include_hidden: dict[str, bool] = {}
    table_query_name: dict[str, str] = {}
    table_foreign_keys: dict[str, list[dict[str, str]]] = {}
    table_row_estimates: dict[str, int | float | None] = {}
    looker_relations: set[str] = set()
    # Bug-6783: raw adapter names kept for detection only (no catalogue maps).
    looker_detection_only: set[str] = set()
    table_project_slug: dict[str, str] = {}
    deferred_columns: dict[str, DeferredRelationColumns] = {}
    # F-008-15: relation_name -> owner key ("<mid>:<persona_id|base>") so a
    # persona-variant name (e.g. `sales_eu`) that collides with another
    # model's base name (`sales_eu`) is detected. Without this the second
    # writer silently overwrote the first in table_model_id/table_persona_id,
    # so a JDBC client could be served the wrong model's catalogue (and the
    # XMLA path, which prefers the exact base match, disagreed). Colliding
    # relations are project-prefixed (same treatment as base-slug collisions).
    _relation_owner: dict[str, str] = {}

    def _register_relation(
        name: str, owner_key: str, project_slug: str,
    ) -> str:
        """Return a collision-free relation name, prefixing on a true
        cross-owner collision (fail closed: never silently overwrite).

        Bug-6773: the disambiguating counter goes BEFORE the ``$KPIs`` marker,
        never after it. ``$KPIs`` is a structural suffix, not decoration —
        ``_is_kpi_table_query`` (jdbc/server.py) and the router's scorecard
        interception both test ``endswith("$kpis")``. Appending the counter at
        the end produced ``alpha__sales$KPIs_2``, which stops being recognised
        as a scorecard relation: the interception misses, the binder cannot
        resolve it, and every query against that advertised relation 422s.
        Fail-closed, but permanently broken for that model.
        """
        prior = _relation_owner.get(name)
        if prior is None or prior == owner_key:
            _relation_owner[name] = owner_key
            return name
        prefixed = f"{project_slug}__{name}"
        # Guard against a second-order collision on the prefixed name.
        suffix = 2
        candidate = prefixed
        while _relation_owner.get(candidate) not in (None, owner_key):
            candidate = _suffix_preserving_counter(prefixed, suffix)
            suffix += 1
        logger.warning(
            "Relation name collision: %r already owned by %s; "
            "exposing this one as %r",
            name, prior, candidate,
        )
        _relation_owner[candidate] = owner_key
        return candidate

    # Pre-scan: detect slug collisions across projects.  When two
    # projects expose the same model slug (e.g. "sales"), prefix the
    # colliding names with the project slug to produce unique relation
    # names (e.g. "alpha__sales", "beta__sales").
    _slug_count: dict[str, int] = {}
    for _m in target_models:
        _s = _m.get("slug") or _m.get("display_name") or str(_m.get("id", ""))
        _slug_count[_s] = _slug_count.get(_s, 0) + 1
    _colliding_slugs = {s for s, c in _slug_count.items() if c > 1}

    # Run bounded per-model listing fetches concurrently, with deadlines.
    # Consume them in model order to preserve collision handling.
    _fetch_limit = asyncio.Semaphore(metadata_fetch_concurrency())
    _fetch_timeout = metadata_fetch_timeout()
    # Bug-10548: at most this many model-service requests of this listing are
    # in flight at once. 30 at once took 5-8 s on the demo stack, where the
    # same calls answer in under 1 s two at a time (model-service keeps a small
    # ready connection set and opens/closes one per extra request).
    _request_limit = asyncio.Semaphore(metadata_request_concurrency())

    async def _limited(request, *args, **kwargs):
        async with _request_limit:
            return await request(*args, **kwargs)

    async def _fetch_model_inputs(m: dict) -> tuple[list, dict, dict]:
        mid = str(m.get("id", ""))
        pid = str(m.get("project_id", ""))
        deployed_version_id = m.get("deployed_version_id")
        # Deployed columns load from the governed surface of each variant.
        gather_targets = []
        if not deployed_version_id:
            gather_targets += [
                functools.partial(get_model_dimensions, mid, tenant_slug, jwt_token, project_id=pid),
                functools.partial(get_model_measures, mid, tenant_slug, jwt_token, project_id=pid),
            ]
        gather_targets.append(
            functools.partial(
                get_model_personas, mid, tenant_slug, jwt_token, project_id=pid, require_available=True,
            )
        )
        if not deployed_version_id:
            gather_targets.append(
                functools.partial(get_model_snapshot, mid, tenant_slug, jwt_token, project_id=pid),
            )
        elif adapter_authoring(m):
            gather_targets.append(
                functools.partial(
                    get_model_version_snapshot, mid, str(deployed_version_id), tenant_slug, jwt_token,
                    project_id=pid,
                ),
            )
        async with _fetch_limit:
            try:
                results = await asyncio.wait_for(
                    asyncio.gather(
                        *(_limited(target) for target in gather_targets),
                        return_exceptions=True,
                    ),
                    timeout=_fetch_timeout,
                )
                if deployed_version_id:
                    results = [[], [], *results]
                    if not adapter_authoring(m):
                        results.append(None)
                named_queries = {}
                kpis_by_persona = {}
                if isinstance(results[2], list):
                    results[2] = _connection_personas(results[2], connection_persona_id)
                    persona_ids = dict.fromkeys(
                        str(persona["id"]) if persona.get("id") else None
                        for _, _, persona in _catalogue_persona_variants(results[2])
                    )
                    async with asyncio.timeout(_fetch_timeout):
                        kpis = await asyncio.gather(*(
                            _limited(
                                get_model_kpis, mid, tenant_slug, jwt_token, project_id=pid,
                                **({"persona_id": persona_id} if persona_id else {}),
                            )
                            for persona_id in (() if defer_derived_relations else persona_ids)
                        ), return_exceptions=True)
                        kpis_by_persona.update(zip(persona_ids, kpis))
                        if named_query_scope and deployed_version_id:
                            persona_ids = dict.fromkeys(
                                str(persona["id"]) if persona.get("id") else None
                                for suffix, _, persona in _catalogue_persona_variants(results[2])
                                if not suffix
                            )
                            if mid == model_id and None in persona_ids and named_query_details is not None:
                                named_queries[None] = named_query_details
                                del persona_ids[None]
                            details = await asyncio.gather(*(
                                _limited(
                                    get_deployed_named_queries, mid, jwt_token, persona_id,
                                    deployed_version_id, include_withdrawn=True,
                                )
                                for persona_id in persona_ids
                            ), return_exceptions=True)
                            named_queries.update(zip(persona_ids, details))
                return results, named_queries, kpis_by_persona
            except asyncio.TimeoutError:
                logger.warning("Model %s metadata did not answer within %gs", mid, _fetch_timeout)
                timeout = TimeoutError(
                    f"model metadata did not answer within {_fetch_timeout:g}s"
                )
                return [timeout] * 4, {}, {}

    model_inputs = await asyncio.gather(
        *(_fetch_model_inputs(model) for model in target_models), return_exceptions=True,
    )

    for m, model_input in zip(target_models, model_inputs):
        mid = str(m.get("id", ""))
        raw_slug = m.get("slug") or m.get("display_name") or mid
        project_slug = m.get("project_slug", "public")
        if raw_slug in _colliding_slugs:
            base_name = f"{project_slug}__{raw_slug}"
        else:
            base_name = raw_slug

        deployed_version_id = m.get("deployed_version_id")
        try:
            if isinstance(model_input, BaseException):
                raise model_input
            gathered, named_queries, kpis_by_persona = model_input
            dim_result, meas_result, persona_result, snapshot_result = gathered
            # The workspace listing reads no Named Queries, so there the KPI
            # list carries the refusal.
            refusals = [
                _access_refusal(result)
                for result in {**kpis_by_persona, **named_queries}.values()
            ]
            if refusals and all(refusals):
                if strict:
                    raise ModelAccessRefused(refusals[0])
                # The user has no access to this model: list the others (Bug-19528).
                _refused_reason = refusals[0]
                continue
            if isinstance(dim_result, BaseException) or isinstance(meas_result, BaseException):
                exc = dim_result if isinstance(dim_result, BaseException) else meas_result
                # Keep the model-specific failure when the caller requested
                # this model. A workspace read reports an incomplete listing.
                if strict:
                    raise ModelMetadataUnavailable(
                        f"Metadata for model {mid} could not be fetched: {exc}"
                    ) from exc
                logger.error(
                    "Failed to fetch metadata for model %s (%s).", mid, exc,
                )
                _degraded_models += 1
                continue
            metadata_complete = (
                isinstance(persona_result, list)
                and not isinstance(snapshot_result, BaseException)
                and all(isinstance(value, list) for value in kpis_by_persona.values())
            )
            dimensions = dim_result
            measures = meas_result
            personas: list = persona_result if not isinstance(persona_result, BaseException) else []
            snapshot: dict[str, Any] = (
                (snapshot_result or {}) if not isinstance(snapshot_result, BaseException) else {}
            )
            # Bug-10130: name the exception type — a timeout's str() is empty,
            # which left these warnings with no diagnosable reason.
            if isinstance(persona_result, BaseException):
                logger.warning(
                    "Failed to list personas for model %s: %s: %s",
                    mid, type(persona_result).__name__, persona_result,
                )
            if isinstance(snapshot_result, BaseException):
                logger.warning(
                    "Failed to fetch snapshot metadata for model %s: %s: %s",
                    mid, type(snapshot_result).__name__, snapshot_result,
                )
            if not metadata_complete:
                logger.warning("Incomplete catalogue inputs for model %s", mid)
                _degraded_models += 1
                continue
        except ModelMetadataUnavailable:
            # A named-model lookup must preserve the typed fail-closed signal
            # raised above. Catching it here would turn an upstream metadata
            # failure back into an empty result and the JDBC layer would lie
            # with ``Unknown model`` (Bug-9218).
            raise
        except Exception as exc:
            logger.warning("Failed to fetch metadata for model %s: %s", mid, exc)
            _degraded_models += 1
            continue

        semantic_tables = snapshot.get("tables") or []
        # Bug-9110: ONE fact test for the whole codebase. This site used to ask
        # ``.lower() in {"fact", "center"}`` — case-INsensitive, and carrying a
        # phantom "center" alias no producer in this repo has ever emitted. The
        # canonical predicate is deliberately case-SENSITIVE and "fact"-only,
        # matching the partial unique index that caps a model at one fact table,
        # so the looser test could count a ``"Fact"`` row as the fact table for
        # the gateway's row-count estimate while the router, the anchor rule and
        # the storage index all say it is not.
        fact_estimates = [
            table.get("row_count_estimate")
            for table in semantic_tables
            if is_fact_table(table)
            and table.get("row_count_estimate") is not None
        ]
        base_row_estimate = max(fact_estimates) if fact_estimates else None
        column_rows = {
            str(column.get("id")): column
            for column in snapshot.get("columns") or []
        }
        uda_rows = {
            str(uda.get("id")): uda
            for uda in snapshot.get("user_defined_attributes") or []
        }
        # Bug-9855: the base relation carries the columns the router will
        # actually serve this caller (see ``_base_relation_persona``).
        variants = _catalogue_persona_variants(personas)
        if strict and named_queries and all(
            isinstance(result, NamedQueryVisibilityUnavailable) and result.status_code in (409, 503)
            for result in named_queries.values()
        ):
            raise ModelMetadataUnavailable(f"Deployed metadata unavailable for model {mid}")
        # The revision knows only the effective persona before this fan-out.
        # Other variants may have independently refreshed Named Query types.
        # An explicit-only variant is also not proven by the base detail call.
        # This existing builder list is the only authority for cache eligibility.
        if len(variants) != 1 or variants[0][2].get("id"):
            _single_variant = False

        relation_count = len(model_names)
        variant_error = None
        for variant_suffix, include_hidden, persona in variants:
            table_name = f"{base_name}{variant_suffix}"
            persona_id = str(persona["id"]) if persona.get("id") else None
            if defer_derived_relations and m.get("expose_kpis_inline"):
                _build = functools.partial(
                    _variant_columns_with_inline_kpis,
                    functools.partial(
                        get_model_kpis, mid, tenant_slug, jwt_token,
                        project_id=str(m.get("project_id", "")),
                        **({"persona_id": persona_id} if persona_id else {}),
                    ),
                )
            else:
                _build = functools.partial(
                    _governed_variant_columns, kpis=kpis_by_persona.get(persona_id, []),
                )
            _build_columns = functools.partial(
                _build,
                model=m,
                mid=mid,
                jwt_token=jwt_token,
                table_name=table_name,
                persona=persona,
                include_hidden=include_hidden,
                deployed_version_id=deployed_version_id,
                dimensions=dimensions,
                measures=measures,
                column_rows=column_rows,
                uda_rows=uda_rows,
            )
            if defer_field_surfaces:
                # Bug-10535: listed now, columns bound on first use.
                cols = []
            else:
                try:
                    cols = await _build_columns()
                except FieldSurfaceUnavailable as exc:
                    logger.warning("%s", exc)
                    _degraded_models += 1
                    variant_error = exc
                    continue

            # F-008-15: resolve any cross-model collision (persona variant
            # name vs another model's base/variant) before registering.
            _owner_key = (
                f"{mid}:{persona['id']}"
                if persona and persona.get("id")
                else f"{mid}:base"
            )
            table_name = _register_relation(
                table_name, _owner_key, m.get("project_slug", "public"),
            )
            model_names.append(table_name)
            table_columns[table_name] = cols
            if defer_field_surfaces:
                deferred_columns[table_name] = DeferredRelationColumns(
                    table_name, _build_columns,
                )
            table_model_id[table_name] = mid
            if persona and persona.get("id"):
                table_persona_id[table_name] = str(persona["id"])
            else:
                table_persona_id[table_name] = None
            table_include_hidden[table_name] = bool(include_hidden)
            table_query_name[table_name] = str(raw_slug)
            table_row_estimates[table_name] = base_row_estimate
            table_project_slug[table_name] = m.get("project_slug", "public")
            description = m.get("description") or ""
            if variant_suffix and persona:
                persona_label = persona.get("description") or persona.get("name") or ""
                if persona_label:
                    description = f"{description} ({persona_label})".strip()
            table_descriptions[table_name] = description
            trust = m.get("trust_meta") or {}
            table_trust_meta[table_name] = {
                "last_refreshed_at": trust.get("last_refreshed_at"),
                "source_system": trust.get("source_system"),
                "owner": trust.get("owner") or "",
            }

        if strict and variant_error is not None and len(model_names) == relation_count:
            raise ModelMetadataUnavailable(str(variant_error)) from variant_error

        # KPI virtual table: register a $KPIs scorecard virtual table for the
        # model when KPIs exist. The query-router intercepts SELECTs against
        # this table (_handle_kpi_table_query) and returns one row per KPI read
        # from kpi_latest. The advertised columns must therefore match that
        # long/scorecard shape exactly — one fixed schema, not one column per
        # KPI — so metadata discovery and data execution agree.
        #
        # F-008-05: register a $KPIs relation for the BASE surface AND for each
        # persona variant (``<slug>_<persona>$KPIs``), threading that variant's
        # persona_id. Previously ONE model-level $KPIs (persona_id=None) served
        # every catalogue, so an administrator impersonating a persona through
        # its catalogue saw an unrestricted scorecard. With a persona-scoped
        # relation carrying the persona_id, the router consumes the model
        # service's filtered KPI list for that persona. Row security on the
        # artifact remains independently enforced in the router.
        if any(kpis_by_persona.values()):
            kpi_cols = build_kpi_virtual_table_columns()
            trust = m.get("trust_meta") or {}
            _kpi_trust = {
                "last_refreshed_at": trust.get("last_refreshed_at"),
                "source_system": trust.get("source_system"),
                "owner": trust.get("owner") or "",
            }

            def _register_kpi_relation(rel_base: str, persona_ref: dict) -> None:
                kpi_table_name = f"{rel_base}$KPIs"
                _pid = str(persona_ref["id"]) if persona_ref.get("id") else None
                # Bug-6057 / F-001-20: route the KPI virtual-table name through
                # the same F-008-15 collision guard as the base relations.
                _owner = f"{mid}:{_pid}" if _pid else f"{mid}:base"
                kpi_table_name = _register_relation(
                    kpi_table_name, _owner, m.get("project_slug", "public"),
                )
                model_names.append(kpi_table_name)
                table_columns[kpi_table_name] = kpi_cols
                table_model_id[kpi_table_name] = mid
                # F-008-05: carry the variant persona so admin impersonation of a
                # persona catalogue reaches the query-router KPI persona gate.
                table_persona_id[kpi_table_name] = _pid
                table_include_hidden[kpi_table_name] = False
                # The query_name MUST be the KPI table's own name, not the base
                # model slug. The query-router detects the "$KPIs" suffix to
                # route to the scorecard handler.
                table_query_name[kpi_table_name] = kpi_table_name
                table_row_estimates[kpi_table_name] = None
                table_project_slug[kpi_table_name] = m.get("project_slug", "public")
                _label = persona_ref.get("name") or persona_ref.get("slug")
                table_descriptions[kpi_table_name] = (
                    f"KPI scorecard virtual table ({_label})"
                    if _label else "KPI scorecard virtual table"
                )
                table_trust_meta[kpi_table_name] = _kpi_trust

            for suffix, _, persona in variants:
                persona_id = str(persona["id"]) if persona.get("id") else None
                if kpis_by_persona.get(persona_id):
                    _register_kpi_relation(f"{base_name}{suffix}", persona)

        # A Named Query relation has its deployed name in the model's own
        # namespace. Generated names could take over a withdrawn name after
        # publication, so the connection selects the model and the base surface
        # supplies the persona for discovery and execution.
        if named_query_scope and deployed_version_id:
            for _v_suffix, _v_hidden, _v_persona in variants:
                if _v_suffix:
                    continue
                _pid = str(_v_persona["id"]) if _v_persona.get("id") else None
                details = named_queries.get(_pid, [])
                if isinstance(details, Exception):
                    _degraded_models += 1
                    continue
                _label = _v_persona.get("name") or _v_persona.get("slug")
                for nq in details:
                    nq_name = str(nq.get("name") or "")
                    if not nq_name.strip() or nq.get("withdrawn"):
                        continue
                    rel = nq_name if nq_name.startswith("@") else f"@{nq_name}"
                    table_model_id[rel] = mid
                    table_persona_id[rel] = _pid
                    table_query_name[rel] = rel
                    model_names.append(rel)
                    table_columns[rel] = build_named_query_relation_columns(nq)
                    table_include_hidden[rel] = False
                    table_row_estimates[rel] = None
                    table_project_slug[rel] = m.get("project_slug", "public")
                    _desc = (
                        nq.get("description")
                        or f"Named Query {rel} (deployed definition)"
                    )
                    table_descriptions[rel] = (
                        f"{_desc} ({_label})" if _label else _desc
                    )
                    table_trust_meta[rel] = {
                        "last_refreshed_at": None,
                        "source_system": (m.get("trust_meta") or {}).get("source_system"),
                        "owner": (m.get("trust_meta") or {}).get("owner") or "",
                    }

        columns_by_table = {
            column_id: str(column.get("model_table_id"))
            for column_id, column in column_rows.items()
        }
        uda_by_table = {
            uda_id: str(uda.get("table_id"))
            for uda_id, uda in uda_rows.items()
        }
        _looker_surface_enabled = adapter_authoring(m)
        adapter_dimensions = (snapshot.get("dimensions") or []) if deployed_version_id else dimensions
        looker_dimensions = adapter_dimensions
        looker_measures = (snapshot.get("measures") or []) if deployed_version_id else measures
        if _looker_surface_enabled:
            # Explicitly hidden fields are hidden on every channel, also for
            # a caller without a persona (constitution 1.8, Bug-11730). The
            # adapter relations list the fields of the router's field list
            # for this persona-less caller. Declared, automatically curated
            # relationship keys are retained separately below (Bug-11776).
            # This governed request also validates the caller's session before
            # any adapter relation or statistics are added to the catalogue.
            try:
                looker_surface = await get_model_field_surface(
                    mid, jwt_token, deployed_version_id=deployed_version_id,
                )
            except Exception as exc:
                logger.warning(
                    "Governed field surface unavailable for the Looker relations of %s: %s",
                    mid, exc,
                )
                _degraded_models += 1
                _looker_surface_enabled = False
            else:
                looker_dimensions = [
                    dim for dim in looker_dimensions
                    if str(dim.get("id", "")) in looker_surface["dimensions"]
                ]
                looker_measures = [
                    measure for measure in looker_measures
                    if str(measure.get("id", "")) in looker_surface["measures"]
                ]
                # A join-hidden key remains queryable by the governed binder.
                # Keep its declared column/dimension identity in the adapter's
                # existing PK/FK metadata, with its hidden display flag intact.
                # Ordinary model field lists still use only the router surface.
                relationship_keys = {
                    str(join.get(endpoint))
                    for join in snapshot.get("joins") or []
                    for endpoint in ("left_column_id", "right_column_id")
                } | {cid for cid, column in column_rows.items()
                     if column.get("is_primary_key")}
                visible_ids = {str(dim.get("id")) for dim in looker_dimensions}
                looker_dimensions += [
                    dim for dim in adapter_dimensions
                    if str(dim.get("id")) not in visible_ids
                    and str(dim.get("source_column_id")) in relationship_keys
                    and column_rows.get(str(dim.get("source_column_id")), {}).get("hidden_reason") == "join"
                ]
                # Preserve the adapter's declared join-key metadata through
                # the same column formatter as other governed relations.
                adapter_key_ids = {str(dim.get("id")) for dim in looker_dimensions} - looker_surface["dimensions"]
                looker_surface = {
                    **looker_surface,
                    "dimensions": looker_surface["dimensions"] | adapter_key_ids,
                    "hidden_dimensions": looker_surface.get("hidden_dimensions", set()) | adapter_key_ids,
                }
        dimension_name_by_column = {
            str(dimension.get("source_column_id")): str(dimension.get("name", ""))
            for dimension in looker_dimensions
            if dimension.get("source_column_id") is not None and dimension.get("name")
        }

        def _in_table(item: dict, table_id: str) -> bool:
            source_id = item.get("source_column_id")
            uda_id = item.get("user_defined_attribute_id")
            return (
                (source_id is not None and columns_by_table.get(str(source_id)) == table_id)
                or (uda_id is not None and uda_by_table.get(str(uda_id)) == table_id)
            )

        # Adapter names use the shared qualified catalogue naming owner.
        from shared.catalog_naming import jdbc_adapter_relation_name
        from shared.type_family import source_table_connectors

        adapter_table_connectors = source_table_connectors(snapshot, snapshot.get("source_connection_types") or {})
        relation_by_table: dict[str, str] = {}
        for semantic_table in semantic_tables:
            table_id = str(semantic_table.get("id"))
            relation_name = jdbc_adapter_relation_name(str(base_name), str(semantic_table.get("alias") or ""))
            if not relation_name:
                continue
            if not _looker_surface_enabled:
                # Detection-only surface when the Looker gateway is off OR the
                # caller is not privileged (Bug-9898): no catalogue maps are
                # written for this relation, so no collision can occur — keep
                # the raw adapter name for exposure/disabled detection.
                looker_relations.add(relation_name)
                looker_detection_only.add(relation_name)
                continue
            # Bug-6057 / F-001-20: when the relation IS registered into the
            # catalogue maps, route it through the same F-008-15 collision guard
            # as the base relations so a cross-model name clash is
            # project-prefixed instead of silently overwriting the owner. The
            # guarded name is used consistently below — looker_relations set,
            # relation_by_table (which the FK wiring reads), and every map write.
            #
            # Bug-6772: the owner key is per-SURFACE (`table:<table_id>`), not the
            # model-wide `<mid>:base`. A single model exposes ONE semantic-table
            # relation per table, so two tables whose aliases NORMALISE to the
            # same relation name (e.g. `Order-Items` and `Order_Items` both ->
            # `order_items` via `_relation_identifier`) are DIFFERENT owners and
            # must not silently overwrite each other. With the model-wide key the
            # second call saw `prior == owner_key` and reused the name, so
            # `table_columns` / `table_model_id` were overwritten and the FK
            # wiring (`relation_by_table`) attached joins to the wrong table.
            # A per-table key makes the guard detect the collision and suffix the
            # second surface (fail closed); re-registering the SAME table (same
            # id) still no-ops. Cross-model collisions stay handled because a
            # different model's `mid` yields a different key regardless of table.
            relation_name = _register_relation(
                relation_name, f"{mid}:table:{table_id}",
                m.get("project_slug", "public"),
            )
            looker_relations.add(relation_name)
            relation_by_table[table_id] = relation_name
            scoped_dimensions = [dim for dim in looker_dimensions if _in_table(dim, table_id)]
            scoped_measures = [measure for measure in looker_measures if _in_table(measure, table_id)]
            try:
                cols = await _governed_variant_columns(
                    model=m, mid=mid,
                    jwt_token=jwt_token, table_name=relation_name, persona={},
                    include_hidden=True, deployed_version_id=deployed_version_id,
                    dimensions=scoped_dimensions, measures=scoped_measures,
                    kpis=[], column_rows=column_rows, uda_rows=uda_rows,
                    field_surface=looker_surface,
                    adapter_table_connectors=adapter_table_connectors,
                )
            except FieldSurfaceUnavailable as exc:
                logger.warning("%s", exc)
                _degraded_models += 1
                continue
            model_names.append(relation_name)
            table_columns[relation_name] = cols
            table_model_id[relation_name] = mid
            table_persona_id[relation_name] = None
            table_include_hidden[relation_name] = False
            table_query_name[relation_name] = str(raw_slug)
            table_row_estimates[relation_name] = semantic_table.get("row_count_estimate")
            table_descriptions[relation_name] = semantic_table.get("description") or ""
            table_trust_meta[relation_name] = table_trust_meta.get(str(raw_slug), {})
            table_foreign_keys[relation_name] = []
            table_project_slug[relation_name] = m.get("project_slug", "public")

        for join in snapshot.get("joins") or []:
            left_column = column_rows.get(str(join.get("left_column_id")), {})
            right_column = column_rows.get(str(join.get("right_column_id")), {})
            left_is_key = bool(left_column.get("is_primary_key"))
            right_is_key = bool(right_column.get("is_primary_key"))
            if left_is_key == right_is_key:
                continue
            if left_is_key:
                foreign_column, primary_column = right_column, left_column
            else:
                foreign_column, primary_column = left_column, right_column
            foreign_relation = relation_by_table.get(str(foreign_column.get("model_table_id")))
            primary_relation = relation_by_table.get(str(primary_column.get("model_table_id")))
            foreign_name = dimension_name_by_column.get(str(foreign_column.get("id")))
            primary_name = dimension_name_by_column.get(str(primary_column.get("id")))
            if not foreign_relation or not primary_relation or not foreign_name or not primary_name:
                continue
            table_foreign_keys[foreign_relation].append({
                "column_name": foreign_name,
                "foreign_table_name": primary_relation,
                "foreign_column_name": primary_name,
            })

    # Bug-6783: a detection-only adapter name that equals a real registered
    # relation (another model's slug may contain ``__``) is not an adapter
    # relation. Left in the set, the catalogue would filter the real relation
    # out and Looker detection would misclassify queries against it.
    looker_relations -= looker_detection_only & set(model_names)

    if _degraded_models:
        raise ModelMetadataUnavailable(
            f"Metadata for {_degraded_models} catalogue component(s) could not be loaded."
        )
    if _refused_reason and not model_names:
        raise ModelAccessRefused(_refused_reason)

    result = (
        model_names,
        table_columns,
        table_model_id,
        table_descriptions,
        table_trust_meta,
        table_persona_id,
        table_include_hidden,
        table_query_name,
        table_foreign_keys,
        table_row_estimates,
        looker_relations,
        table_project_slug,
    )
    if defer_field_surfaces:
        result = (*result, deferred_columns)
    if use_cache and revision is not None and _single_variant:
        _metadata_cache_put(
            model_id, tenant_slug, jwt_token, _scope_project_slug, result, revision
        )
    return result


class LoginProtocolError(ValueError):
    """The login call SUCCEEDED at the HTTP level but broke its contract.

    Bug-5534 review: a missing ``access_token`` cookie on a 2xx response is a
    backend protocol violation, not a rejected password. It was raised as a bare
    ValueError, and the XMLA auth path classified every ValueError as a
    credential failure — so a broken backend told the user their credentials
    were wrong, purged their cached token and re-prompted for a password that
    was never the problem.

    Subclasses ValueError so existing handlers keep working; the distinct type
    is what lets the auth boundary tell a protocol fault from a rejection.
    """


_LOGIN_INFLIGHT_MAX_ENTRIES = 256
# Model service owns credential decisions. The per-replica flight key uses a
# credential HMAC scoped to tenant and endpoint, plus the verified address.
# At most _LOGIN_INFLIGHT_MAX_ENTRIES are shared, with no retained response
# after completion. A restart drops all flights; shared password quotas stay
# with the model service. PAT exchanges always go to the authority.
_login_inflight: dict[tuple[str, str], asyncio.Task[httpx.Response]] = {}


def _extract_token_from_response(resp: httpx.Response) -> str:
    """Read the JWT from the httpOnly access_token cookie on the response."""
    token = resp.cookies.get("access_token")
    if token:
        return token
    raise LoginProtocolError(
        "model-service login response missing access_token cookie"
    )


def _login_retry_attempts() -> int:
    return int(system_snapshot_get("gateway.login_retry_attempts"))


def _login_relay_headers(client_ip: str) -> dict[str, str]:
    headers = internal_request_headers()
    if client_ip:
        headers[LOGIN_CLIENT_ADDRESS_HEADER] = client_ip
    return headers


async def _post_login_uncached(url: str, body: dict[str, str], client_ip: str) -> httpx.Response:
    """POST a login relay, retrying transient transport timeouts.

    Bug-5534 item B: the first login after idle can hit a Cloud Run cold
    start on model-service and exceed the client timeout. A ReadTimeout
    surfaced as a 401 challenge that MSOLAP/ADOMD clients do not recover
    from, so transport timeouts are retried (the warmed instance answers
    the retry). A real credential rejection (HTTPStatusError) is never
    retried and propagates on the first attempt.
    """
    attempts = 1 + _login_retry_attempts()
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            async with httpx.AsyncClient(timeout=_t_medium()) as client:
                resp = await client.post(
                    url, json=body, headers=_login_relay_headers(client_ip)
                )
                resp.raise_for_status()
                return resp
        except (httpx.ReadTimeout, httpx.ConnectTimeout) as exc:
            last_exc = exc
            logger.warning(
                "Login relay to %s timed out (%s), attempt %d/%d",
                url, type(exc).__name__, attempt, attempts,
            )
    assert last_exc is not None
    raise last_exc


async def _post_login(url: str, body: dict[str, str], client_ip: str) -> httpx.Response:
    """Coalesce one credential exchange without retaining its response."""
    username = str(body.get("email", "")).strip()
    password = str(body.get("password", ""))
    scope = str(body.get("tenant_id", ""))
    key = (credential_cache.login_key(username, password, url, scope), client_ip)
    canonical_body = dict(body)
    if "email" in canonical_body:
        canonical_body["email"] = username
    if is_pat_scheme(password):
        return await _post_login_uncached(url, canonical_body, client_ip)
    return await run_singleflight(
        _login_inflight,
        key,
        lambda: _post_login_uncached(url, canonical_body, client_ip),
        max_entries=_LOGIN_INFLIGHT_MAX_ENTRIES,
    )


async def login_for_token(tenant_slug: str, email: str, password: str, *, client_ip: str = "") -> str:
    """
    Exchange email + plain password for a JWT from model-service.

    Called by both the XMLA and JDBC auth paths when the client provides
    username/password credentials instead of a pre-obtained JWT.

    Raises:
        httpx.HTTPStatusError  -- if model-service returns 401 (bad creds) or 5xx.
        ValueError             -- if the response is missing the access_token cookie.
    """
    url = f"{settings.MODEL_SERVICE_URL}/api/v1/auth/login"
    email = email.strip()
    body = {"tenant_id": tenant_slug, "email": email, "password": password}
    resp = await _post_login(url, body, client_ip)
    return _extract_token_from_response(resp)


async def login_discover(
    email: str, password: str, *, preferred_tenant: str | None = None, client_ip: str = "",
) -> str:
    """
    Cross-tenant login: find which tenant the email belongs to.

    Calls model-service POST /auth/login/discover which searches all
    active tenants for the email/password combination.

    Returns:
        JWT access token string.
    Raises:
        httpx.HTTPStatusError on 401 (no matching user) or 5xx.
        ValueError if access_token cookie missing from response.
    """
    url = f"{settings.MODEL_SERVICE_URL}/api/v1/auth/login/discover"
    if preferred_tenant is not None:
        url = str(httpx.URL(url, params={"preferred_tenant": preferred_tenant}))
    email = email.strip()
    body = {"tenant_id": "_discover", "email": email, "password": password}
    resp = await _post_login(url, body, client_ip)
    return _extract_token_from_response(resp)


@dataclass(frozen=True)
class WindowsLoginResult:
    """One leg of a relayed XMLA Windows sign-in (Bug-10554).

    ``jwt`` set: signed in. ``challenge`` set: NTLM continues with that
    challenge and the opaque ``handshake``. Neither: refused.
    """

    jwt: str | None = None
    challenge: str | None = None
    handshake: str | None = None
    negotiate_token: str | None = None
    user: str = ""
    failed_password_attempt: bool = False


async def login_windows(
    *,
    token: str,
    handshake: str | None,
    tenant_hint: str,
    effective_user_name: str,
    client_ip: str,
    tenant_authority: str | None = None,
    tls_server_endpoint: str | None = None,
) -> WindowsLoginResult:
    """Relay a Negotiate/NTLM token to model-service for verification.

    The model service owns the check; this only carries the token and reads
    the answer. A 401 is an answer (continue or refused), not an error.

    Raises:
        httpx.HTTPStatusError -- 429 or 5xx from model-service.
        httpx.TransportError  -- model-service unreachable.
        LoginProtocolError    -- a 200 without the access_token cookie.
    """
    url = f"{settings.MODEL_SERVICE_URL}/api/v1/auth/login/windows"
    body = {
        "token": token,
        "handshake": handshake,
        "tenant_id": tenant_hint or None,
        "tenant_authority": tenant_authority,
        "effective_user_name": effective_user_name or None,
        "client_ip": client_ip or None,
        "tls_server_endpoint": tls_server_endpoint,
    }
    async with httpx.AsyncClient(timeout=_t_medium()) as client:
        resp = await client.post(url, json=body, headers=_login_relay_headers(client_ip))
    if resp.status_code == 401:
        try:
            data = resp.json()
        except ValueError:
            data = {}
        return WindowsLoginResult(
            challenge=data.get("challenge"),
            handshake=data.get("handshake"),
            user=str(data.get("user") or ""),
            failed_password_attempt=data.get("failed_password_attempt") is True,
        )
    resp.raise_for_status()
    return WindowsLoginResult(
        jwt=_extract_token_from_response(resp),
        negotiate_token=resp.headers.get("X-Tessallite-Negotiate"),
    )


def _measure_sql_type(default_agg: str | None) -> str:
    """Fallback for older metadata that has no declared measure type."""
    return "bigint" if default_agg in ("count", "count_distinct") else "numeric"
