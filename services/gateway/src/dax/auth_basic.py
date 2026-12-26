import asyncio
import base64
import binascii
import hmac
import logging
import os
import re
import socket
from defusedxml import DefusedXmlException, ElementTree as ET

import httpx
from starlette.requests import Request
from starlette.responses import Response
from starlette.middleware.base import BaseHTTPMiddleware

from shared.auth.credential import select_credential
from shared.config.settings import get_settings
from shared.metrics import RATE_LIMIT_REJECTIONS
from shared.middleware.internal_bypass import FAILED_PASSWORD_ATTEMPT_HEADER, LOGIN_ADDRESS_LIMIT_HEADER
from shared.middleware.rate_limiter import client_address
from src.auth.base import SessionValidationUnavailable, validate_session_upstream, verify_jwt_token
from src.dax import credential_cache, session_store, windows_auth
from src.dax.catalog_naming import CATALOG_PART_SEPARATOR
from src.jdbc.throttle import get_governor
from src.router_client import (
    LoginProtocolError,
    login_discover,
    login_for_token,
    login_windows,
)

logger = logging.getLogger(__name__)

_settings = get_settings()

# Bug-6943: redact SessionId values before DEBUG logging so session-resume
# credentials are not persisted to log sinks.
_SESSION_ID_RE = re.compile(
    rb'SessionId\s*=\s*(?:"[^"]*"|\'[^\']*\')',
    re.IGNORECASE,
)


# The largest XMLA request body the gateway accepts (bytes). Applied here,
# before the sign-in layer or the handler reads any of the body.
_XMLA_MAX_REQUEST_BYTES = int(
    os.environ.get("XMLA_MAX_REQUEST_BYTES", str(10 * 1024 * 1024))
)


async def _read_bounded_body(request: Request) -> bytes | None:
    """Read the request body, or return None once it passes the limit.

    A declared ``Content-Length`` over the limit is refused unread; a body
    without one is read only up to the limit. The body read here is the one
    every later ``request.body()`` returns, as Starlette's own ``body()``
    keeps it.
    """
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > _XMLA_MAX_REQUEST_BYTES:
        return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > _XMLA_MAX_REQUEST_BYTES:
            return None
        chunks.append(chunk)
    request._body = b"".join(chunks)
    return request._body


def _is_xmla_endpoint(path: str) -> bool:
    normalized = path.rstrip("/") or "/"
    return (
        normalized.startswith("/api/v1/xmla")
        or normalized.startswith("/xmla")
        or normalized in {"/msmdpump.dll", "/api/v1/msmdpump.dll"}
    )


# Bug-5534 item B: how long to tell a client to wait when the auth authority is
# unreachable. A cold Cloud Run model-service was observed taking ~26s to serve
# /auth/login, so this is a hint that invites a retry rather than a promise the
# next one succeeds — a shorter value just produces a second failed attempt, and
# a much longer one strands a client through a transient blip.
_BACKEND_UNAVAILABLE_RETRY_AFTER_SECONDS = 15


def _is_backend_unavailable(exc: BaseException) -> bool:
    """True when the auth authority could not ANSWER — not when it said no.

    Deliberately narrow. The first version of this fix treated every
    non-credential exception as unavailability, which swept in an upstream 429:
    a tenant lockout is a decision the authority made, not a failure to reach
    it, and answering 503 to it would tell the client to retry something that
    is being deliberately refused. Only a transport failure or a 5xx qualifies.
    """
    # httpx.TransportError is the family root (timeouts, connect, read, write,
    # protocol, proxy, pool). Naming selected subclasses meant every transport
    # failure nobody had listed fell through to the 401 branch.
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response is not None and exc.response.status_code >= 500
    return False


def _upstream_retry_after(exc: BaseException) -> int:
    """Honour an upstream ``Retry-After`` when it gives a sane number.

    A relayed lockout should carry the authority's own wait, not a number this
    layer invented. Falls back to the local hint when the header is absent or
    unparseable, and clamps so a hostile or broken value cannot strand a client.
    """
    response = getattr(exc, "response", None)
    raw = None
    if response is not None:
        try:
            raw = response.headers.get("Retry-After")
        except Exception:
            raw = None
    try:
        seconds = int(str(raw).strip())
    except (TypeError, ValueError):
        return _BACKEND_UNAVAILABLE_RETRY_AFTER_SECONDS
    return max(1, min(seconds, 300))


def _is_login_protocol_error(exc: BaseException) -> bool:
    """True when the login call succeeded at HTTP level but broke its contract."""
    return isinstance(exc, LoginProtocolError)


def _is_rate_limited(exc: BaseException) -> bool:
    """True when the upstream authority refused because of a rate limit/lockout.

    A decision the authority made, and a different one from "wrong password":
    the credentials may be perfectly good and simply being throttled.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response is not None and exc.response.status_code == 429
    return False


def _is_credential_failure(exc: BaseException) -> bool:
    """Return True ONLY for a genuine "wrong credentials" upstream rejection.

    Bug-5534 review: this used to end with ``return isinstance(exc, ValueError)``
    on the belief that ``login_discover`` raises a bare ValueError when every
    tenant rejects the credentials. Its own docstring says otherwise — an
    all-tenants rejection is an HTTP 401, so it arrives as ``HTTPStatusError``.
    The only ValueError the login path actually raises is a MISSING
    ``access_token`` COOKIE on a 2xx response, which is a backend protocol
    violation. Classifying that as a credential failure meant a broken backend
    purged the caller's cached token, logged "wrong credentials", and re-prompted
    for a password that was never wrong.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response is not None and exc.response.status_code == 401
    return False


def _throttle_key(client_ip: str, username: str) -> str:
    """Per-IP-and-identity key for the shared failed-login governor.

    Bug-8143: JDBC keys the governor on the raw TCP peer IP, but the XMLA
    surface sits behind the nginx reverse proxy, so ``get_remote_address``
    collapses every real client to the proxy's IP. Keying the throttle on IP
    alone there would (a) let one attacker lock out ALL Excel/Power BI logins on
    that route and (b) let any one successful login clear the shared window and
    reset an attacker's counter. Qualifying the key with the (case-normalised)
    username makes the control per-identity: repeated guesses against one
    account are throttled without affecting other users, and a success clears
    only that account's window. The ``xmla:`` prefix namespaces these buckets
    away from JDBC's raw-IP buckets in the shared governor. The identity is
    length-bounded so a client-supplied username cannot inflate per-key memory
    (bucket COUNT is bounded separately by the governor's tracked-key cap); a
    real email is far shorter than the limit, so legitimate keys are unaffected.
    """
    ident = username.strip().lower()[:128]
    return f"xmla:{client_ip}:{ident}"


def _tenant_login_slug(catalog: str) -> str:
    """Return the tenant part of a published or legacy catalogue.

    A published catalogue specifies its tenant. A bare catalogue is a
    preference for discovery because it can name either a tenant or a model.
    """
    if not catalog:
        return ""
    head, sep, _rest = catalog.partition(CATALOG_PART_SEPARATOR)
    if not sep:
        return catalog
    return head


# The tenant endpoint's path segment, as xmla_server's ``/xmla/{tenant_slug}``
# route accepts it (same character set as ``_TENANT_SLUG_RE`` there).
_PATH_TENANT_RE = re.compile(r"^/(?:api/v1/)?xmla/([a-z0-9_-]+)/?$")


def _path_tenant_slug(path: str) -> str:
    """The tenant named by a ``/xmla/{tenant}`` request path, or ``""``.

    Bug-11288: Excel and Power BI send their first Discover with an empty
    Catalog, so ``_tenant_login_slug`` has nothing to read and the request paid
    the cross-tenant discovery login — one bcrypt check per active tenant plus
    the dummy, about 3 s with 9 tenants — although the URL already names the
    tenant the handler will serve. The path is authoritative for authentication:
    a refused or unknown tenant must not fall through to another tenant.
    """
    match = _PATH_TENANT_RE.match(path)
    return match.group(1) if match else ""


def _qualified_catalog_tenant(catalog: str) -> str:
    """Tenant from a published tenant/project/model catalogue, if present."""
    if catalog.count(CATALOG_PART_SEPARATOR) < 2:
        return ""
    return _tenant_login_slug(catalog)


def _extract_catalog_from_soap(body: bytes) -> str:
    """Parse SOAP body and return the Catalog property value, or ''."""
    try:
        root = ET.fromstring(body)
        for el in root.iter():
            tag = el.tag.split("}")[-1] if "}" in el.tag else el.tag
            if tag == "Catalog":
                return (el.text or "").strip()
    except (ET.ParseError, DefusedXmlException):
        pass
    return ""


def _extract_effective_user_name(body: bytes) -> str:
    """Return the ``EffectiveUserName`` XMLA property, or ''.

    Bug-10554: the property asks the server to run the request as another
    user. Only a delegating account signed in with Windows authentication may
    send it; the model service checks that. Every other sign-in refuses it.
    """
    try:
        root = ET.fromstring(body)
    except (ET.ParseError, DefusedXmlException):
        return ""
    for el in root.iter():
        tag = el.tag.split("}")[-1] if "}" in el.tag else el.tag
        if tag == "EffectiveUserName":
            return (el.text or "").strip()
    return ""


def _extract_request_type(body: bytes) -> str:
    """Return the XMLA RequestType (or method local-name) for diagnostics."""
    try:
        root = ET.fromstring(body)
    except (ET.ParseError, DefusedXmlException):
        return ""
    method = ""
    for el in root.iter():
        tag = el.tag.split("}")[-1] if "}" in el.tag else el.tag
        if tag == "RequestType":
            return (el.text or "").strip()
        if tag in ("Discover", "Execute", "BeginSession", "EndSession") and not method:
            method = tag
    return method


def _existing_session_id(body: bytes) -> str:
    """Return the ID if the SOAP body carries an existing ``Session`` header.

    F-002-06: once Excel has authenticated and the gateway has issued a
    SessionId, MSOLAP may send follow-up requests carrying only the
    ``<Session SessionId="...">`` header and no Authorization header. The
    handler consults the persisted session store for these, so the middleware
    must let them through instead of forcing a 401 + re-login on every request.
    ``BeginSession`` is NOT a resumed session (no SessionId yet) and still
    requires credentials, so it is excluded.
    """
    try:
        root = ET.fromstring(body)
    except (ET.ParseError, DefusedXmlException):
        return ""
    for el in root.iter():
        tag = el.tag.split("}")[-1] if "}" in el.tag else el.tag
        if tag in {"Session", "EndSession"} and (el.get("SessionId") or "").strip():
            return el.get("SessionId").strip()
    return ""


async def _xmla_client_address(request: Request) -> str:
    """Trust forwarding only from an authenticated frontend or a private proxy peer."""
    relay_token = _settings.GATEWAY_XMLA_PROXY_TOKEN.get_secret_value()
    if relay_token:
        presented = request.headers.getlist("X-Tessallite-XMLA-Proxy-Token")
        if len(presented) == 1 and hmac.compare_digest(presented[0].encode(), relay_token.encode()):
            return client_address(request, verified_proxy_hops=_settings.GATEWAY_XMLA_PROXY_HOPS)

    proxy = _settings.GATEWAY_XMLA_PROXY_HOST
    if proxy and request.client and request.headers.get("x-forwarded-for"):
        try:
            addresses = await asyncio.get_running_loop().getaddrinfo(
                proxy, None, type=socket.SOCK_STREAM,
            )
        except OSError:
            logger.warning("Could not resolve the configured XMLA proxy")
        else:
            if any(address[4][0] == request.client.host for address in addresses):
                return client_address(request, verified_proxy_hops=_settings.GATEWAY_XMLA_PROXY_HOPS)
    return client_address(request, verified_proxy_hops=0)


class BasicAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # Only enforce on XMLA endpoints
        if not _is_xmla_endpoint(request.url.path):
            return await call_next(request)
        if await _read_bounded_body(request) is None:
            return self._request_too_large()

        auth_header = request.headers.get("authorization", "")

        # Edge forwards the SPA's HttpOnly cookie on the stateless server route.
        # CSRFMiddleware has checked the same credential selector.
        if not auth_header and request.method == "POST" and request.url.path == "/api/v1/xmla":
            credential = select_credential(request)
            if credential.source == "cookie":
                request.state.xmla_browser_credential = credential
                return await call_next(request)

        # F-002-07: Bearer-JWT path. API clients authenticate with a
        # pre-obtained JWT instead of Basic credentials. The downstream handler
        # already validates the token via ``verify_jwt_token``; the middleware
        # must hand it through rather than 401-ing every non-Basic header.
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
            if not token:
                return self._unauthorized()
            if _extract_effective_user_name(await request.body()):
                return self._effective_user_refused()
            request.state.jwt_token = token
            request.state.username = ""
            return await call_next(request)

        # Bug-10554: Windows sign-in (Power BI's Analysis Services engine).
        # Offered only when the deployment switches it on; otherwise the
        # header is treated like any other non-Basic header below.
        scheme, _sep, credentials = auth_header.partition(" ")
        if scheme.lower() in windows_auth.SCHEMES and windows_auth.enabled():
            return await self._windows_sign_in(request, call_next, scheme, credentials.strip())

        # F-002-06: session-resume path. A request with no Authorization header
        # but a live ``Session`` header is a follow-up to an established
        # session; let it reach the handler so the persisted session store can
        # supply the cached JWT. The handler 401s if the session is unknown,
        # expired or holds no valid sign-in, so this does not open an
        # unauthenticated hole.
        if not auth_header or not auth_header.startswith("Basic "):
            body = await request.body()
            session_id = _existing_session_id(body)
            if not auth_header and session_id:
                effective_user_name = _extract_effective_user_name(body)
                if effective_user_name:
                    recorded = await session_store.get_state(
                        session_id, windows_auth.DELEGATED_IDENTITY_STATE_KEY,
                    )
                    if recorded != effective_user_name:
                        return self._effective_user_refused()
                return await call_next(request)
            # MSOLAP/Excel sends the first request without auth and expects a
            # 401 carrying ``WWW-Authenticate: Basic`` before it will resend
            # with credentials (HTTP Basic challenge-response). Log the scheme
            # only (never header contents — NTLM/Negotiate blobs carry identity
            # material) so rejected non-Basic legs are diagnosable.
            scheme = auth_header.split(" ", 1)[0] if auth_header else "<none>"
            logger.debug(
                "xmla auth challenge: scheme=%s path=%s body_bytes=%d session_header=%s request=%r",
                scheme, request.url.path, len(body), bool(session_id),
                _extract_request_type(body),
            )
            # Bug-6943: redact SessionId values from the body before logging.
            # A SessionId is a session-resume credential (the session store
            # exchanges it for a cached JWT), so log access could enable
            # session hijacking.  Also cap the dump to the opt-in raw-payload
            # gate when the body contains query content.
            if body and len(body) <= 4096:
                redacted = _SESSION_ID_RE.sub(b'SessionId="[REDACTED]"', body)
                logger.debug("xmla challenge body: %s", redacted.decode("utf-8", "replace"))
            return self._unauthorized()

        try:
            encoded = auth_header[6:]
            decoded = base64.b64decode(encoded).decode("utf-8")
            username, password = decoded.split(":", 1)
            # Bug-9869: a user name padded with whitespace (" admin@...")
            # reached the model-service login, which matched the account, while
            # the credential cache and every later request keyed on the padded
            # value and answered 401. One normalisation here, before both. The
            # password is left exactly as typed.
            username = username.strip()
        except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
            logger.warning("Malformed Basic auth header: %s", exc)
            return self._unauthorized()

        # Read SOAP body to extract Catalog (tenant slug) if present
        body = await request.body()
        if _extract_effective_user_name(body):
            return self._effective_user_refused()
        catalog = _extract_catalog_from_soap(body)
        path_tenant = _path_tenant_slug(request.url.path)
        authoritative_tenant = path_tenant or _qualified_catalog_tenant(catalog)
        cache_scope = authoritative_tenant

        # F-002-06: credential cache. Excel fires dozens of requests per pivot
        # interaction with the same credentials; serve the cached JWT for the
        # burst instead of re-logging-in each time. If the cached session is
        # rejected, evict that token and make one fresh password exchange.
        #
        # Reuse one credential exchange across catalogues within a tenant.
        # The URL tenant, or a qualified catalogue's tenant at the server
        # endpoint, keeps another tenant's JWT out of this cache lookup.
        cached = credential_cache.get(username, password, scope=cache_scope)
        if cached:
            try:
                principal = verify_jwt_token(cached)
                if authoritative_tenant and principal.tenant_id != authoritative_tenant:
                    raise ValueError("Cached XMLA credential belongs to another workspace")
                await validate_session_upstream(cached)
            except SessionValidationUnavailable as exc:
                return self._backend_unavailable(retry_after=exc.retry_after_seconds)
            except ValueError:
                credential_cache.invalidate_token(cached)
            else:
                request.state.xmla_validated_token = cached
                request.state.jwt_token = cached
                request.state.username = username
                return await call_next(request)

        # Resolve the client at ingress for the shared model-service quota.
        client_ip = await _xmla_client_address(request)
        throttle_key = _throttle_key(client_ip, username)
        governor = get_governor()
        if governor.is_throttled(throttle_key):
            RATE_LIMIT_REJECTIONS.inc()
            logger.warning(
                "xmla login throttled: ip=%s user=%s (too many recent auth failures)",
                client_ip, username,
            )
            return self._too_many_requests()
        result = await self._exchange_basic(
            username, password, path_tenant, authoritative_tenant,
            catalog, cache_scope, governor, throttle_key, client_ip,
        )
        if isinstance(result, Response):
            return result
        request.state.jwt_token = result
        request.state.username = username
        return await call_next(request)

    async def _exchange_basic(
        self, username, password, path_tenant, authoritative_tenant,
        catalog, cache_scope, governor, throttle_key, client_ip,
    ) -> str | Response:
        tenant_slug = path_tenant or _tenant_login_slug(catalog)
        try:
            if authoritative_tenant:
                jwt_token = await login_for_token(tenant_slug, username, password, client_ip=client_ip)
            elif tenant_slug:
                jwt_token = await login_discover(username, password, preferred_tenant=tenant_slug, client_ip=client_ip)
            else:
                jwt_token = await login_discover(username, password, client_ip=client_ip)
        except Exception as exc:
            if _is_rate_limited(exc):
                return self._rate_limited_upstream(exc)
            if _is_login_protocol_error(exc):
                logger.error("XMLA sign-in returned a malformed response: %s", exc)
                return self._login_protocol_error()
            if _is_credential_failure(exc):
                credential_cache.invalidate(username, scope=cache_scope)
                if exc.response.headers.get(FAILED_PASSWORD_ATTEMPT_HEADER) == "true":
                    governor.record_auth_failure(throttle_key)
                return self._unauthorized()
            if _is_backend_unavailable(exc):
                logger.warning("XMLA sign-in authority unavailable (%s): %s", type(exc).__name__, exc)
                return self._backend_unavailable()
            logger.warning("XMLA sign-in raised %s: %s", type(exc).__name__, exc)
            return self._unauthorized()

        credential_cache.put(username, password, jwt_token, scope=cache_scope)
        # Bug-8143: a successful credential exchange clears THIS identity's
        # failure window so a legitimate user who mistyped once is not held
        # under the throttle after they authenticate correctly (matches JDBC
        # success). The identity-qualified key means one user's success cannot
        # clear an attacker's window for a different account behind the proxy.
        governor.record_auth_success(throttle_key)
        return jwt_token

    async def _windows_sign_in(self, request: Request, call_next, scheme: str, token: str):
        """Relay one Negotiate/NTLM leg to the model service and act on it.

        A Windows attempt that cannot succeed is answered with the Basic
        challenge alone, so a client that also holds a password (Excel)
        continues with Basic instead of retrying Windows sign-in.
        """
        if not token:
            return self._unauthorized(offer_windows=False)
        body = await request.body()
        client_ip = await _xmla_client_address(request)
        key = windows_auth.connection_key(request)
        path_tenant = _path_tenant_slug(request.url.path)
        catalog = _extract_catalog_from_soap(body)
        try:
            result = await login_windows(
                token=token,
                handshake=windows_auth.take_handshake(key),
                tenant_hint=_tenant_login_slug(catalog),
                tenant_authority=path_tenant or _qualified_catalog_tenant(catalog) or None,
                effective_user_name=_extract_effective_user_name(body),
                client_ip=client_ip,
                tls_server_endpoint=getattr(request.app.state, "tls_server_endpoint", None),
            )
        except Exception as exc:
            if _is_rate_limited(exc):
                if exc.response.headers.get(LOGIN_ADDRESS_LIMIT_HEADER) == "true":
                    return self._unauthorized(offer_windows=False)
                return self._rate_limited_upstream(exc)
            if _is_login_protocol_error(exc):
                logger.error("xmla windows sign-in: malformed response (%s)", exc)
                return self._login_protocol_error()
            if _is_backend_unavailable(exc):
                logger.warning(
                    "xmla windows sign-in could not reach the authority (%s: %s)",
                    type(exc).__name__, exc,
                )
                return self._backend_unavailable()
            logger.warning(
                "xmla windows sign-in raised %s: %s", type(exc).__name__, exc,
            )
            return self._unauthorized(offer_windows=False)
        if result.challenge and result.handshake:
            windows_auth.remember_handshake(key, result.handshake)
            response = Response(content="Unauthorized", status_code=401)
            response.headers["WWW-Authenticate"] = f"{scheme} {result.challenge}"
            response.headers["Connection"] = "keep-alive"
            return response
        if not result.jwt:
            logger.info("xmla windows sign-in refused (user=%r)", result.user)
            return self._unauthorized(offer_windows=False)
        request.state.jwt_token = result.jwt
        request.state.username = ""
        effective_user_name = _extract_effective_user_name(body)
        if effective_user_name:
            request.state.windows_delegated_identity = effective_user_name
        response = await call_next(request)
        if result.negotiate_token:
            response.headers["WWW-Authenticate"] = f"Negotiate {result.negotiate_token}"
        return response

    def _effective_user_refused(self) -> Response:
        return Response(
            content=(
                "EffectiveUserName is accepted only from a delegating account "
                "signed in with Windows authentication."
            ),
            status_code=403,
            headers={"Connection": "keep-alive"},
        )

    def _request_too_large(self) -> Response:
        return Response(
            status_code=413,
            content="Request body too large",
            media_type="text/plain",
            headers={"Connection": "close"},
        )

    def _too_many_requests(self) -> Response:
        # Bug-8143: hard back-off response when the per-IP failed-login throttle
        # has fired. A 429 (rather than another 401 challenge) tells the client
        # to stop retrying and does not re-arm MSOLAP's credential prompt loop.
        retry_after = max(1, int(_settings.GATEWAY_JDBC_AUTH_FAILURE_WINDOW_SECONDS))
        return Response(
            content="Too Many Requests",
            status_code=429,
            headers={
                "Retry-After": str(retry_after),
                "Connection": "keep-alive",
            },
        )

    def _backend_unavailable(
        self, *, retry_after: int = _BACKEND_UNAVAILABLE_RETRY_AFTER_SECONDS,
    ) -> Response:
        """The auth authority could not answer — NOT a credential rejection.

        Bug-5534 item B: when the model-service is cold (Cloud Run scaled to
        zero, observed at ~26s to serve /auth/login), ``login_discover`` raises
        a ReadTimeout. Both login branches caught it and returned 401, so an
        outage was reported to the client as "wrong credentials" — the exact
        masking ``_is_credential_failure`` documents must not happen.

        The user-visible cost was real: Power BI showed an authentication
        failure for a cold start, so the operator re-checked passwords instead
        of waiting. A 401 also carries ``WWW-Authenticate``, which invites
        MSOLAP to re-prompt for credentials that were never wrong; 503 asks the
        client to retry instead, which is what actually succeeds.
        """
        return Response(
            content="Authentication service unavailable",
            status_code=503,
            headers={
                # Deliberately NO WWW-Authenticate: nothing is wrong with the
                # caller's credentials and re-prompting for them is the wrong
                # remedy.
                "Retry-After": str(retry_after),
                "Connection": "keep-alive",
            },
        )

    def _rate_limited_upstream(self, exc: BaseException) -> Response:
        """The authority refused for rate limiting, so say THAT.

        Distinct from this gateway's own throttle (``_too_many_requests``),
        which counts failures per (ip, identity) here. This one relays a refusal
        the upstream authority made. Both are 429 — the difference is which
        component decided — so the body names the source.

        No ``WWW-Authenticate``: the credentials may be perfectly correct and
        merely throttled, and prompting for a new password during a lockout is
        how a user ends up changing a password that was never wrong.
        """
        retry_after = _upstream_retry_after(exc)
        if exc.response.headers.get(LOGIN_ADDRESS_LIMIT_HEADER) == "true":
            detail = "Too many sign-in attempts from this address. Try again later."
        else:
            detail = "Upstream authentication service is rate limiting this account."
        return Response(
            content=detail + " The credentials were not rejected.",
            status_code=429,
            headers={
                "Retry-After": str(retry_after),
                "Connection": "keep-alive",
            },
        )

    def _login_protocol_error(self) -> Response:
        """The authority answered successfully and broke its own contract."""
        return Response(
            content="Authentication service returned a malformed response.",
            status_code=502,
            headers={"Connection": "keep-alive"},
        )

    def _unauthorized(self, *, offer_windows: bool | None = None) -> Response:
        """401 challenge. Negotiate and NTLM are offered before Basic when
        XMLA Windows sign-in is on (Bug-10554); Excel still answers Basic."""
        response = Response(
            content="Unauthorized",
            status_code=401,
            headers={"Connection": "keep-alive"},
        )
        if offer_windows is None:
            offer_windows = windows_auth.enabled()
        if offer_windows:
            response.headers.append("WWW-Authenticate", "Negotiate")
            response.headers.append("WWW-Authenticate", "NTLM")
        response.headers.append("WWW-Authenticate", 'Basic realm="Analysis Services"')
        return response
