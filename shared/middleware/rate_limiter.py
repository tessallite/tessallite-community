"""
Per-tenant rate limiting for Tessallite services.

Uses slowapi's storage/strategy engine (a FastAPI-compatible wrapper around
the ``limits`` library) with a Tessallite-owned enforcement middleware.

Enforcement model (F-021-01):

* The gateway charges ``rate_limit.per_minute`` after authenticating a
  JDBC or XMLA data query. Both protocols use the same tenant bucket.
  Generic HTTP middleware can also use the bucket, with a verified JWT
  tenant or a client address as its key.
* Login routes get a stricter, dedicated per-client bucket
  (``rate_limit.login_per_minute``) to slow password brute-force.
* The client IP is the real caller, not the reverse proxy in front of the
  service: ``X-Forwarded-For`` is read only on a placement that declares how
  many reverse-proxy hops sit in front of it (``TRUSTED_PROXY_HOPS``; the
  model-service behind the shipped nginx declares 1, the gateway whose ports
  are published directly declares 0), optionally restricted to named proxy
  addresses (``TRUSTED_PROXY_IPS``). For XMLA, the gateway can independently
  verify the transport peer and supply that proxy's hop count.
* Exceeding either limit returns HTTP 429 with a JSON body and a
  ``Retry-After`` header (``rate_limit.retry_after_seconds``).
* All limit values are read from the system settings snapshot on every
  request. Web services refresh the snapshot during their lifespan. The
  gateway loads it at startup and applies changed limits after a restart.
* Internal service-to-service traffic (gateway -> model-service,
  scheduler sweeps, agent pipeline metadata reads) is exempt: callers
  attach the header from :func:`internal_request_headers`, whose value
  is an HMAC derived from the shared ``JWT_SECRET_KEY``. Rate limits
  scope to user-facing ingress only — throttling the internal pipeline
  would break query routing for BI clients.
* ``/health`` and ``/metrics`` probes are exempt (Docker healthchecks,
  Prometheus scrapes).

Usage in a FastAPI app:

    from shared.middleware.rate_limiter import build_limiter, attach_limiter

    limiter = build_limiter()
    attach_limiter(app, limiter)

Internal callers (httpx) add the bypass header:

    from shared.middleware.rate_limiter import internal_request_headers

    headers = {**auth_headers, **internal_request_headers()}
"""
from __future__ import annotations

import ipaddress
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from limits import RateLimitItem, parse as parse_limit  # type: ignore
from limits.storage import (
    MemcachedStorage,
    MongoDBStorage,
    RedisClusterStorage,
    RedisSentinelStorage,
    RedisStorage,
)
from limits.util import get_dependency
from slowapi import Limiter  # type: ignore
from slowapi.util import get_remote_address  # type: ignore
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from shared.auth.address_quota import charge_slot, reserve_slot
from shared.config.bootstrap import system_snapshot_get
from shared.config.registry import default_for_key
from shared.config.settings import get_settings
from shared.db.pre_migration import is_missing_table_error
from shared.db.session import login_address_db
from shared.metrics import RATE_LIMIT_REJECTIONS
from shared.middleware.internal_bypass import (  # noqa: F401 — re-exported
    INTERNAL_BYPASS_HEADER,
    LOGIN_ADDRESS_LIMIT_HEADER,
    LOGIN_CLIENT_ADDRESS_HEADER,
    internal_request_headers,
    is_internal_request_header,
)
from shared.middleware.rate_limit_storage_deadline import (
    MemcachedSocketModule,
    redis_deadline_connection,
)

logger = logging.getLogger(__name__)

EXEMPT_PATHS = frozenset({"/health", "/metrics", "/liveness", "/readiness"})
SSO_START_SUFFIXES = ("/auth/saml/login", "/auth/oidc/login")

LOGIN_PATH_SUFFIXES = (
    "/auth/login",
    "/auth/login/discover",
    "/auth/login/windows",
    "/auth/system/login",
    "/auth/users/me/change-password",
)

_STORAGE_SOCKET_TIMEOUT_SECONDS = 0.5

# Parsed form of one TRUSTED_PROXY_IPS string. ``None`` means the operator named
# no proxy address, so every peer of a placement that declares proxy hops is
# accepted as its proxy; an empty tuple (the literal ``none``) accepts no peer.
#
# Runtime-state declaration: durable authority is the ``TRUSTED_PROXY_IPS``
# setting (process environment); the key is that raw string, so a changed
# setting parses afresh and never reads a stale list; it is deployment-wide
# configuration, not tenant state, so there is nothing to isolate; it is bounded
# at ``_TRUSTED_PROXY_CACHE_MAX`` entries and cleared wholesale on overflow
# (a process sees one value, tests see a handful); it is per-process, rebuilt on
# restart, and identical on every replica because the input is identical.
_TRUSTED_PROXY_CACHE_MAX = 32
_trusted_proxy_cache: dict[str, tuple[ipaddress._BaseNetwork, ...] | None] = {}

_XFF_HEADER = "x-forwarded-for"


def _is_internal_request(request: Request) -> bool:
    return is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER))


def _parse_address(value: str) -> ipaddress._BaseAddress | None:
    """Return the IP in ``value``, or ``None`` when it is not an address.

    Accepts the bracketed IPv6 form a proxy may emit. Anything else — a
    hostname, an obfuscated identifier, ``unknown``, a port suffix, junk — is
    rejected, so an attacker-supplied header can never become a bucket key.
    """
    candidate = value.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if not candidate:
        return None
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def _trusted_proxy_hops() -> int:
    """How many reverse-proxy hops this placement declares in front of it.

    ``0`` (the default) means the peer IS the client and ``X-Forwarded-For`` is
    never believed. A value that is not a non-negative integer is treated as
    ``0``: a misconfiguration must never widen trust.
    """
    raw = getattr(get_settings(), "TRUSTED_PROXY_HOPS", 0)
    try:
        hops = int(raw)
    except (TypeError, ValueError):
        logger.warning(
            "TRUSTED_PROXY_HOPS value %r is not an integer — treating it as 0; "
            "X-Forwarded-For will not be trusted",
            raw,
        )
        return 0
    return hops if hops > 0 else 0


def _trusted_proxy_networks() -> tuple[ipaddress._BaseNetwork, ...] | None:
    """Proxy addresses the operator named in ``TRUSTED_PROXY_IPS``.

    Blank (the default) returns ``None``: no address restriction, the hop
    count alone decides. The literal ``none`` returns an empty tuple: no peer
    is a proxy. An unparsable entry is dropped with a warning rather than
    widening or emptying the list silently.
    """
    raw = (get_settings().TRUSTED_PROXY_IPS or "").strip()
    if raw in _trusted_proxy_cache:
        return _trusted_proxy_cache[raw]

    parsed: tuple[ipaddress._BaseNetwork, ...] | None
    if not raw:
        parsed = None
    elif raw.lower() == "none":
        parsed = ()
    else:
        networks: list[ipaddress._BaseNetwork] = []
        for entry in (part.strip() for part in raw.split(",") if part.strip()):
            try:
                networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                logger.warning(
                    "TRUSTED_PROXY_IPS entry %r is not an IP address or CIDR network "
                    "— ignoring it; X-Forwarded-For from that hop will not be trusted",
                    entry,
                )
        parsed = tuple(networks)
    if len(_trusted_proxy_cache) >= _TRUSTED_PROXY_CACHE_MAX:
        _trusted_proxy_cache.clear()
    _trusted_proxy_cache[raw] = parsed
    return parsed


def _peer_is_declared_proxy(address: ipaddress._BaseAddress | None) -> bool:
    """Is this peer one of the proxy hops the placement declares?

    A clientless request (no peer address) is never a proxy. With no named
    proxy addresses every real peer qualifies — the hop count is the trust
    decision; with a named list only those addresses qualify.
    """
    if address is None:
        return False
    networks = _trusted_proxy_networks()
    if networks is None:
        return True
    return any(address in network for network in networks)


def client_address(request: Request, *, verified_proxy_hops: int | None = None) -> str:
    """Return the address the rate-limit bucket should be keyed on.

    Bug-9164: ``get_remote_address`` returns the IMMEDIATE PEER. Behind the
    shipped nginx that peer is the proxy container, so every token-less request
    from every real client collapsed into ONE bucket keyed on the proxy address
    and a single client's login burst produced 429s for everybody.

    ``X-Forwarded-For`` carries the client address, but it is client-supplied:
    honoured unconditionally it lets a caller mint a fresh bucket per request
    and evade the limit entirely. Trust is therefore a HOP COUNT the placement
    declares (``TRUSTED_PROXY_HOPS``), not an address range: F-R4-01 showed
    that a range default (loopback plus RFC1918) named exactly the ranges the
    client population lives in, so office-LAN users behind nginx were skipped
    as "proxies" and collapsed onto one bucket, while a LAN peer of a directly
    published gateway port was itself "a proxy" and could choose its bucket.

    nginx sets ``X-Forwarded-For: $proxy_add_x_forwarded_for``, which APPENDS
    the address it saw to whatever the client sent — so a caller sending
    ``X-Forwarded-For: 1.2.3.4`` arrives as ``1.2.3.4, <real client>``. With
    ``N`` declared hops the ``N``-th entry from the RIGHT is the address the
    outermost trusted proxy observed; everything left of it is client-supplied
    and never read. Entries are never skipped by address range. When the
    placement declares no hops, the peer is not a declared proxy address, the
    chain is shorter than the hop count, or the chosen entry is not a valid
    address, the peer address is used — never an attacker-chosen string.
    """
    # The bucket key keeps the previous value for every untrusted peer, including
    # slowapi's synthetic "127.0.0.1" for a request that carries no client at
    # all. The TRUST decision is made on the real peer only: a clientless request
    # must not let its header pick the key.
    peer = get_remote_address(request)
    hops = _trusted_proxy_hops() if verified_proxy_hops is None else verified_proxy_hops
    if hops == 0:
        return peer
    peer_address = _parse_address(
        request.client.host if request.client and request.client.host else ""
    )
    if verified_proxy_hops is None and not _peer_is_declared_proxy(peer_address):
        return peer

    forwarded = request.headers.get(_XFF_HEADER)
    if not forwarded:
        return peer
    entries = [part for part in forwarded.split(",") if part.strip()]
    if len(entries) < hops:
        # Fewer hops reported than declared: a proxy in the chain did not add
        # itself, so the client cannot be identified from here.
        return peer
    candidate = _parse_address(entries[-hops])
    if candidate is None:
        # The trusted hop reported something that is not an address.
        return peer
    return str(candidate)


def audit_client_address(request: Request) -> str:
    """Client address for audit records, including gateway-relayed sign-ins.

    A browser request resolves the real client through the trusted proxy chain
    (``client_address``). A gateway-relayed login arrives from the gateway
    container and carries the verified client address in the internal bypass
    header; that header is trusted only with a valid internal-bypass marker.
    """
    if is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER)):
        forwarded = (request.headers.get(LOGIN_CLIENT_ADDRESS_HEADER) or "").strip()
        parsed = _parse_address(forwarded)
        if parsed is not None:
            return str(parsed)
    return client_address(request)


def _extract_tenant_key(request: Request) -> str:
    """
    Extract tenant_id from a *signature-verified* JWT for per-tenant
    rate limiting.

    The tenant claim is only trusted after the token signature checks out
    (F-H27R1-03). An unsigned/forged token cannot mint a fresh per-tenant
    bucket: unverifiable tokens fall back to the client IP, so a single
    client cannot rotate buckets by forging distinct ``tenant_id`` claims,
    and the in-memory keyspace cannot be inflated with attacker-chosen keys.

    Real authentication still happens separately in ``get_current_user``;
    this verification exists solely to make the limiter key trustworthy.
    Returns the client address (:func:`client_address`, which resolves the real
    client behind a trusted proxy) as fallback when no usable token is present.
    """
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        token = auth[len("Bearer "):]
        try:
            # Verify the signature before trusting the tenant claim. The
            # platform secret is available to the middleware, so keying on
            # a verified claim is cheap and closes the fake-tenant rotation.
            from shared.auth.jwt import decode_access_token

            payload = decode_access_token(token)
            tenant_id = payload.get("tenant_id")
            if tenant_id:
                return str(tenant_id)
        except Exception:
            # Bad signature / expired / malformed — do NOT trust the claim.
            pass  # fall through to IP-based key

    return client_address(request)


def build_limiter() -> Limiter:
    """Return a configured Limiter instance (storage + strategy engine).

    Storage backend (F-H27R1-02): the limiter uses an in-memory store by
    default (``memory://``), which is **per replica** — each uvicorn worker
    or service replica holds an independent set of buckets. Under multiple
    replicas (e.g. GCP Cloud Run scale-out) the effective ceiling is N× the
    configured ``rate_limit.per_minute``,
    and buckets reset on restart/scale events.

    To enforce a single shared ceiling across all replicas, an operator sets
    ``RATE_LIMIT_STORAGE_URI`` in the environment to a shared store that the
    underlying ``limits`` library already supports (e.g.
    ``redis://host:6379/0`` or ``memcached://host:11211``). Connection and I/O
    timeouts apply in the driver. Gateway admission also applies an absolute
    operation deadline across calls to the shared store.
    When unset, the default ``memory://`` preserves single-process semantics.
    """
    storage_uri = (get_settings().RATE_LIMIT_STORAGE_URI or "").strip()
    if not storage_uri:
        return Limiter(key_func=_extract_tenant_key)

    uri = urlsplit(storage_uri)
    scheme = uri.scheme
    deadline = _STORAGE_SOCKET_TIMEOUT_SECONDS
    options = {}
    if scheme in MemcachedStorage.STORAGE_SCHEME:
        # PooledClient has no retry loop. HashClient retries on later calls.
        options = {
            "connect_timeout": deadline,
            "timeout": deadline,
            "socket_module": MemcachedSocketModule(),
        }
    elif scheme in MongoDBStorage.STORAGE_SCHEME:
        milliseconds = int(deadline * 1000)
        options = {
            "connectTimeoutMS": milliseconds,
            "socketTimeoutMS": milliseconds,
            "serverSelectionTimeoutMS": milliseconds,
            "waitQueueTimeoutMS": milliseconds,
            "retryReads": False,
            "retryWrites": False,
        }
    elif scheme in (
        RedisStorage.STORAGE_SCHEME + RedisClusterStorage.STORAGE_SCHEME + RedisSentinelStorage.STORAGE_SCHEME
    ):
        options = {"socket_connect_timeout": deadline, "socket_timeout": deadline}
        driver = "valkey" if scheme.startswith("valkey") else "redis"
        connection, driver_version = get_dependency(f"{driver}.connection")
        if driver_version is None:
            # Let limits report its missing optional dependency using the configured URI.
            return Limiter(key_func=_extract_tenant_key, storage_uri=storage_uri, storage_options=options)
        retry, version = get_dependency(f"{driver}.retry")
        if version is None:
            options["retry_on_timeout"] = False
        else:
            backoff, _ = get_dependency(f"{driver}.backoff")
            options["retry"] = retry.Retry(backoff.NoBackoff(), 0)
        if scheme in RedisSentinelStorage.STORAGE_SCHEME:
            sentinel, _ = get_dependency(f"{driver}.sentinel")
            options["sentinel_kwargs"] = options.copy()
            options["connection_class"] = redis_deadline_connection(
                connection.Connection, sentinel.SentinelManagedConnection,
            )
        elif scheme in RedisClusterStorage.STORAGE_SCHEME:
            # Valkey and older redis-py releases also use a separate cluster retry count.
            if driver == "valkey" or version is None or version.major < 6:
                options["cluster_error_retry_attempts"] = 0
            # The URL constructor forwards connection_class to each node's pool.
            first_host = uri.netloc.partition("@")[2] or uri.netloc
            options["url"] = f"{driver}://{first_host.split(',', 1)[0].strip()}"
            options["connection_class"] = redis_deadline_connection(connection.Connection)
        else:
            base = connection.Connection
            if scheme.endswith("+unix"):
                base = connection.UnixDomainSocketConnection
            elif scheme in {"rediss", "valkeys"}:
                base = connection.SSLConnection
            options["connection_class"] = redis_deadline_connection(connection.Connection, base)
            if uri.query:
                # Redis and Valkey give URL query arguments precedence over kwargs.
                bounded_keys = {*options, "retry", "retry_on_timeout", "retry_on_error"}
                query = urlencode([
                    (key, value) for key, value in parse_qsl(uri.query, keep_blank_values=True)
                    if key not in bounded_keys
                ])
                # Keep the original prefix, including the empty authority of a Unix socket URI.
                storage_uri = f"{storage_uri.partition('?')[0]}?{query}"
    limiter = Limiter(key_func=_extract_tenant_key, storage_uri=storage_uri, storage_options=options)
    if scheme in RedisSentinelStorage.STORAGE_SCHEME:
        # Sentinel constructs its own discovery clients. Install the deadline
        # connection class before any of their pools are used.
        for client in limiter.limiter.storage.sentinel.sentinels:
            pool = client.connection_pool
            pool.connection_class = redis_deadline_connection(connection.Connection, pool.connection_class)
    return limiter


# Two system policies (query and login), keyed by their immutable text.
# Per replica, restart or LRU eviction reparses only. No tenant counters.
@lru_cache(maxsize=2)
def _parse_limit_cached(limit_str: str) -> RateLimitItem:
    return parse_limit(limit_str)


def charge_tenant_query(limiter: Limiter, tenant_key: str) -> RateLimitItem | None:
    """Charge one query and return the limit if the bucket is exhausted."""
    if not system_snapshot_get("rate_limit.enabled"):
        return None
    per_minute = int(system_snapshot_get("rate_limit.per_minute"))
    item = _parse_limit_cached(f"{per_minute}/minute")
    if not limiter.limiter.hit(item, tenant_key, "api"):
        RATE_LIMIT_REJECTIONS.inc()
        return item
    return None


def rate_limit_retry_after_seconds() -> int:
    return int(system_snapshot_get("rate_limit.retry_after_seconds"))


def login_rate_limit() -> RateLimitItem | None:
    """Resolve the shared per-client sign-in ceiling independently of query limits."""
    key = "rate_limit.login_per_minute"
    configured = system_snapshot_get(key)
    # Clearing a runtime setting restores its registry default.
    per_minute = int(default_for_key(key) if configured is None else configured)
    return _parse_limit_cached(f"{per_minute}/minute") if per_minute > 0 else None


@asynccontextmanager
async def reserve_client_login(client_ip: str, failed: Callable[[], bool], *, sso_start: bool = False):
    """Charge SSO starts on admission and password attempts only on rejection."""
    item = login_rate_limit()
    address = _parse_address(client_ip)
    if item is None or address is None:
        yield None
        return
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    key = str(address).split("%", 1)[0]

    if sso_start:
        # Canonical IPv6 is at most 39 characters. Keep the two protocols
        # together and separate from password failures within the 45-char key.
        key = f"sso:{key}"

    async with login_address_db() as db:
        try:
            slot = await reserve_slot(db, key, item.amount)
            if sso_start and slot is not None:
                await charge_slot(db, key, slot, item.get_expiry())
        except (SQLAlchemyError, OSError) as exc:
            await db.rollback()
            if not sso_start and isinstance(exc, ProgrammingError) and is_missing_table_error(exc):
                # A system that still needs migrations must be able to sign in.
                yield None
            else:
                logger.exception("Could not reserve sign-in capacity")
                yield JSONResponse(status_code=503, content={"detail": "Authentication service unavailable"})
            return
        if slot is None:
            RATE_LIMIT_REJECTIONS.inc()
            response = _rate_limit_response(f"{item.amount}/minute")
            response.headers[LOGIN_ADDRESS_LIMIT_HEADER] = "true"
            yield response
            return
        try:
            yield None
        finally:
            if not sso_start and failed():
                await charge_slot(db, key, slot, item.get_expiry())


def _rate_limit_response(limit_str: str) -> Response:
    """Structured JSON 429 with a Retry-After header."""
    retry_after = str(rate_limit_retry_after_seconds())
    return JSONResponse(
        status_code=429,
        content={
            "detail": "Rate limit exceeded",
            "limit": limit_str,
            "retry_after": retry_after,
        },
        headers={"Retry-After": retry_after},
    )


class TenantRateLimitMiddleware(BaseHTTPMiddleware):
    """Enforce config-driven per-tenant rate limits on user-facing ingress.

    Reads ``rate_limit.*`` from this process's system snapshot per request.
    Internal service calls (verified bypass header) bypass the generic tenant
    bucket. Health and metrics probes are exempt.

    Multi-replica behaviour (Bug-7410): buckets are per-process by default
    (``memory://``). Under N replicas the effective ceiling is N x the
    configured limit and buckets reset on restart/scale events. This is
    bounded and documented -- Tessallite scales UP (single replica, larger
    CPU/RAM) not OUT; a scale-out deployment that needs a shared ceiling
    sets ``RATE_LIMIT_STORAGE_URI`` (e.g. ``redis://<host>:6379``) to route
    all replicas through a single store, with no code or dependency change.

    ``login_only=True`` (model-service placement, architecture_rate-limit-
    placement.md) throttles ONLY the login paths — brute-force protection — and
    passes the operational/metadata API through untouched. The default (full)
    mode additionally throttles the per-tenant ``api`` bucket.
    """

    def __init__(self, app, *, login_only: bool = False) -> None:
        super().__init__(app)
        self.login_only = login_only

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        # RL-CG-R1-01: this try must only DECIDE whether to reject; it must NEVER
        # dispatch the downstream app from inside it. If call_next() ran here and
        # raised, the broad `except` below would swallow it and the final
        # call_next() would REPLAY the request — double-executing a non-idempotent
        # POST/PATCH/DELETE. So call_next() is invoked exactly once, OUTSIDE this
        # try, for every pass-through path (disabled, exempt, internal, login-only,
        # and under-limit). The limiter still fails OPEN on its own internal error.
        login_address = None
        sso_start = False
        try:
            limiter: Limiter | None = getattr(request.app.state, "limiter", None)
            if limiter is not None:
                path = request.url.path.rstrip("/") or "/"
                internal = _is_internal_request(request)
                if path not in EXEMPT_PATHS:
                    if request.method == "GET" and path.endswith(SSO_START_SUFFIXES):
                        sso_start = True
                        if get_settings().LOGIN_CLIENT_ADDRESS_VERIFIED:
                            login_address = client_address(request)
                    elif path.endswith(LOGIN_PATH_SUFFIXES):
                        if request.method == "POST":
                            if internal:
                                login_address = request.headers.get(LOGIN_CLIENT_ADDRESS_HEADER)
                            elif get_settings().LOGIN_CLIENT_ADDRESS_VERIFIED:
                                login_address = client_address(request)
                    elif not internal and not self.login_only:
                        key = _extract_tenant_key(request)
                        item = charge_tenant_query(limiter, key)
                        if item is not None:
                            limit_str = f"{item.amount}/minute"
                            logger.warning(
                                "rate limit %s exceeded: key=%s path=%s",
                                limit_str, key, path,
                            )
                            return _rate_limit_response(limit_str)
        except Exception:  # defensive: never let the limiter break requests
            logger.exception("Rate limiter check failed — request allowed through")

        if login_address:
            async with reserve_client_login(
                login_address, lambda: getattr(request.state, "failed_password_attempt", False),
                sso_start=sso_start,
            ) as refused:
                if refused is not None:
                    return refused
                return await call_next(request)
        return await call_next(request)


def attach_limiter(app: FastAPI, limiter: Limiter, *, login_only: bool = False) -> None:
    """
    Attach the Limiter and enforcement middleware to the app.

    Call this after creating the FastAPI app, before adding routers.
    The middleware reads both ceilings from this process's system snapshot.
    ``rate_limit.enabled`` controls tenant queries. Sign-in has its own
    ceiling, ``rate_limit.login_per_minute``. The gateway applies changes on
    restart.

    ``login_only=True`` restricts enforcement to the login paths (brute-force
    protection) and leaves the operational/metadata API un-throttled — the
    model-service placement per architecture_rate-limit-placement.md. The
    default (full) mode also throttles the per-tenant ``api`` bucket. The
    gateway uses the same bucket engine at its authenticated query handlers.
    """
    app.state.limiter = limiter
    app.add_middleware(TenantRateLimitMiddleware, login_only=login_only)
    logger.info(
        "Rate limiting middleware attached (mode=%s)",
        "login-only" if login_only else "full",
    )
