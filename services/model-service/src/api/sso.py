"""SSO endpoints: SAML 2.0 SP and OIDC authorization-code flow.

These are redirect-based authentication flows that operate outside the
credential-based auth chain.  The browser is redirected to the IdP, then
back to the ACS/callback endpoint, which validates the response, runs
JIT adoption, and redirects to the frontend with a JWT.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.routing import APIRoute
from fastapi.exceptions import RequestValidationError

from shared.audit.logger import audit, audit_required
from shared.auth.backend import IdentityRefused, UserIdentity
from shared.auth.cookie import _cookie_secure, new_browser_csrf, set_browser_login_cookies
from shared.auth.roles import JIT_DEFAULT_ROLE_KEY, JIT_DEFAULT_ROLES
from shared.db.session import get_tenant_db
from shared.middleware.rate_limiter import audit_client_address
from src.auth.middleware import CurrentUser, require_tenant_admin
from src.auth.sso_overlay import (
    current_overlay,
    load_tenant_overlay,
    overlay_context,
    tenant_sso_overlay,
)
from src.auth.claim_bounds import bound_login_claims
from src.auth.jit import jit_adopt_user, require_external_identity_admitted
from src.api.auth import _mint_tenant_session
from src.auth.saml_backend import (
    build_authn_request,
    get_sp_metadata,
    process_saml_response,
    resolve_saml_metadata,
)
from src.auth.oidc_backend import (
    build_authorization_url,
    exchange_code,
    get_oidc_config,
    tenant_oidc_client,
    tenant_oidc_secret,
)
from src.licensing_guard import require_login_license
from src.auth.saml_replay import record_assertion_or_reject
from src.auth.sso_state import (
    SSO_NONCE_COOKIE,
    consume_state,
    create_state,
    discard_state,
    set_state_request_id,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["sso"])

# F-021-05: SSO flow state is now persisted in tess_system.sso_states (durable,
# multi-replica-safe, TTL-bounded) via src.auth.sso_state — no per-process dict.

_NONCE_COOKIE_MAX_AGE = 600
_SIGNIN_LINK_HASH_KEY = "signin_link_hash"
_SIGNIN_COOKIE = "tsl_signin_link"
_SIGNIN_FLOW = "signin_link"


def _hash_signin_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


async def _verified_signin_overlay(
    tenant_id: str | None, digest: str | None,
) -> dict | None:
    """Return the tenant's SSO overlay only for a valid private sign-in link.

    An unknown workspace, a disabled or unavailable one and a wrong link key all
    give the same None answer; the detailed reason is recorded in operator logs
    by the session boundary or here.
    """
    if not tenant_id or not digest:
        return None
    try:
        overlay = await load_tenant_overlay(tenant_id)
    except Exception as exc:  # noqa: BLE001 - public refusal must not reveal the cause
        logger.info(
            "sign-in link refused for workspace %r (%s)",
            tenant_id, type(exc).__name__,
        )
        return None
    stored = overlay.get(_SIGNIN_LINK_HASH_KEY)
    if not isinstance(stored, str) or not hmac.compare_digest(stored, digest):
        return None
    return overlay


async def _signin_link_required_overlay(request: Request, tenant_id: str, name: str) -> dict:
    # A grant is single-use. Recheck the current digest so replacement or
    # revocation between discovery and the button click takes effect immediately.
    state, _, nonce = request.cookies.get(_SIGNIN_COOKIE, "").partition(".")
    grant = await consume_state(state, _SIGNIN_FLOW, nonce) if state and nonce else None
    overlay = None
    if grant and grant[0] == tenant_id:
        overlay = await _verified_signin_overlay(tenant_id, grant[2])
    if overlay is None:
        raise HTTPException(status_code=404, detail=f"{name} not configured")
    return overlay


def _set_nonce_cookie(response: RedirectResponse, nonce: str) -> None:
    """Bind the SSO flow to the initiating browser (login-CSRF defence)."""
    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(_SIGNIN_COOKIE, path="/api/v1/auth")
    response.set_cookie(
        key=SSO_NONCE_COOKIE,
        value=nonce,
        max_age=_NONCE_COOKIE_MAX_AGE,
        httponly=True,
        secure=_cookie_secure(),
        samesite="lax",
        path="/",
    )


def _clear_nonce_cookie(response: RedirectResponse) -> None:
    response.delete_cookie(key=SSO_NONCE_COOKIE, path="/")


def _configured_origins() -> list[str]:
    """Operator-configured origins this deployment is allowed to answer as.

    ``CORS_ORIGINS`` is the app origin the browser actually loads and the
    origin the reverse proxy forwards SSO requests under, so it is the correct
    allowlist. ``ALLOWED_EMBED_ORIGINS`` is deliberately NOT included: those
    are third-party ISV sites permitted to frame the app, and honouring one as
    our own callback origin would reopen exactly the hole this closes.
    """
    from shared.config.settings import get_settings
    raw = get_settings().CORS_ORIGINS or ""
    origins = []
    for candidate in raw.split(","):
        candidate = candidate.strip().rstrip("/")
        if candidate and candidate != "*":
            origins.append(candidate)
    return origins


class SsoConfigError(RuntimeError):
    """The process is configured for SSO but cannot publish a callback URL."""


def sso_startup_validate() -> None:
    """Bug-9225: refuse to start an SSO deployment that has no public origin.

    ``AUTH_BACKENDS`` naming ``saml`` or ``oidc`` puts redirect-based login in
    the chain, and redirect-based login has to publish an absolute callback
    address to the identity provider. That address comes from
    ``PUBLIC_BASE_URL`` and is never reconstructed from a request header (see
    :func:`_base_url`), so without it the first sign-in attempt — possibly weeks
    after the install — is the thing that discovers the deployment was never
    finished. The community ``.env.example`` shipped without the variable at
    all, which is how the defect was reported.

    An operator who has not configured SSO is unaffected: with the default
    ``AUTH_BACKENDS=local`` this returns immediately. SSO enabled per workspace
    from the app's Identity provider settings is not visible here — that path
    keeps the fail-closed refusal in :func:`_base_url`, which already names this
    same variable — so this is the earliest honest point, not the only one.

    Raises ``SsoConfigError`` naming the variable; returns ``None`` otherwise.
    """
    from shared.config.settings import get_settings
    from src.auth.chain import REDIRECT_BACKENDS

    settings = get_settings()
    names = {n.strip().lower() for n in (settings.AUTH_BACKENDS or "").split(",")}
    enabled = sorted(names & REDIRECT_BACKENDS)
    if not enabled:
        return None
    if (settings.PUBLIC_BASE_URL or "").strip():
        return None
    raise SsoConfigError(
        "AUTH_BACKENDS enables redirect-based SSO ("
        + ", ".join(enabled)
        + ") but PUBLIC_BASE_URL is empty. Redirect-based sign-in publishes this "
        "deployment's external origin to the identity provider as the SAML "
        "AssertionConsumerService URL and the OIDC redirect_uri, and it is never "
        "taken from a request header. Set PUBLIC_BASE_URL to the externally "
        "reachable origin of this deployment, without a trailing slash "
        "(for example https://tessallite.example.com), or remove saml/oidc from "
        "AUTH_BACKENDS."
    )


def _base_url(request: Request) -> str:
    """Return the absolute, externally-reachable origin of this deployment.

    Bug-6307: this value becomes the SAML AssertionConsumerService URL, the SP
    metadata entity/ACS URLs, the ``Destination`` the SAML response is checked
    against, and the OIDC ``redirect_uri``. It was previously reconstructed
    from ``X-Forwarded-Proto`` / ``X-Forwarded-Host`` (or, failing those, the
    request's own ``Host`` header) — all client-controlled. An attacker could
    therefore start a login carrying ``X-Forwarded-Host: evil.example`` and
    have the IdP post the signed assertion to their own endpoint, or replay a
    captured assertion past the Destination check by naming the host it was
    minted for.

    Resolution order, fail-closed:

    1. ``PUBLIC_BASE_URL`` when configured — headers are ignored entirely.
    2. Otherwise the origin derived from the request, accepted only if it is
       one of the operator-configured ``CORS_ORIGINS``.
    3. Otherwise refuse. SSO cannot publish a callback URL it cannot vouch
       for, and guessing one is what created the vulnerability.
    """
    from shared.config.settings import get_settings

    configured = (get_settings().PUBLIC_BASE_URL or "").strip().rstrip("/")
    if configured:
        return configured

    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    # A proxy may append to X-Forwarded-*; the first entry is the client-facing
    # value. Take it, then hold it to the allowlist.
    scheme = scheme.split(",")[0].strip().lower()
    host = request.headers.get("x-forwarded-host", request.url.netloc)
    host = host.split(",")[0].strip()
    derived = f"{scheme}://{host}".rstrip("/")

    allowed = _configured_origins()
    if derived.lower() in {origin.lower() for origin in allowed}:
        return derived

    logger.error(
        "SSO refused: request origin %r is not a configured origin. Set "
        "PUBLIC_BASE_URL to this deployment's external URL, or add it to "
        "CORS_ORIGINS. Configured origins: %s",
        derived, allowed or "<none>",
    )
    raise HTTPException(
        status_code=503,
        detail=(
            "SSO is not configured for this host. Set PUBLIC_BASE_URL to the "
            "deployment's external URL."
        ),
    )


# -----------------------------------------------------------------------
# Available backends discovery
# -----------------------------------------------------------------------

@router.get("/backends")
async def list_backends(
    response: Response,
    tenant_id: str | None = Query(None),
    signin_key: str | None = Header(None, alias="X-Tessallite-Signin-Key"),
) -> dict:
    """Return which auth backends are in the login chain.

    Workspace-specific providers are listed only when the caller presents that
    workspace's private sign-in link key. Every other lookup returns the same
    installation defaults, so the endpoint cannot confirm whether a workspace
    exists or is available.
    """
    response.headers["Cache-Control"] = "no-store"
    digest = _hash_signin_key(signin_key) if signin_key else None
    overlay = await _verified_signin_overlay(tenant_id, digest)
    if tenant_id and overlay is not None:
        state, nonce, _, _ = await create_state(tenant_id, _SIGNIN_FLOW, request_id=digest)
        response.set_cookie(
            _SIGNIN_COOKIE, f"{state}.{nonce}", max_age=_NONCE_COOKIE_MAX_AGE,
            path="/api/v1/auth", httponly=True, secure=_cookie_secure(), samesite="strict",
        )
        async with overlay_context(overlay):
            return _backends_payload(workspace_verified=True)
    return _backends_payload(workspace_verified=False)


def _backends_payload(*, workspace_verified: bool = False) -> dict:
    from shared.config.settings import get_settings
    from src.auth.chain import get_auth_chain

    settings = get_settings()
    chain_names = list(get_auth_chain().backend_names)
    auth_backends = [n.strip().lower() for n in settings.AUTH_BACKENDS.split(",") if n.strip()]
    names = list(dict.fromkeys(
        chain_names + [n for n in auth_backends if n in ("saml", "oidc")]
    ))
    return {
        "backends": names,
        "saml_enabled": _saml_configured(),
        "oidc_enabled": _oidc_configured(),
        "ldap_enabled": bool(settings.LDAP_ENABLED),
        "gcp_iam_enabled": bool(settings.GCP_IAM_AUDIENCE),
        "workspace_verified": workspace_verified,
    }


def _saml_configured() -> bool:
    return any(resolve_saml_metadata(current_overlay()))


def _oidc_configured() -> bool:
    return get_oidc_config() is not None


def _require_configured(configured: bool, name: str) -> None:
    if not configured:
        raise HTTPException(status_code=404, detail=f"{name} not configured")


async def _audit_sso_failure(
    tenant_id: str, client_ip: str | None, method: str, refused: IdentityRefused | None,
) -> None:
    detail = {"method": method}
    if refused is not None:
        detail["reason"] = "identity_refused"
    async for db in get_tenant_db(tenant_id):
        await audit(
            db, action="auth.sso_failure", severity="critical",
            ip_address=client_ip, detail=detail,
        )
        await db.commit()


# -----------------------------------------------------------------------
# SAML 2.0 SP
# -----------------------------------------------------------------------

def _sp_metadata_response(request: Request) -> Response:
    """The SP metadata of the SAML settings in effect for this request."""
    _require_configured(_saml_configured(), "SAML")
    xml = get_sp_metadata(_base_url(request))
    if xml is None:
        raise HTTPException(status_code=404, detail="SAML not configured")
    return Response(content=xml, media_type="application/xml")


@router.get("/saml/metadata")
async def saml_metadata(request: Request) -> Response:
    """Serve the deployment's SP metadata XML for the IdP to consume."""
    return _sp_metadata_response(request)


@router.get("/sso-config/saml-metadata")
async def tenant_saml_metadata(
    request: Request,
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> Response:
    """The SP metadata the administrator's workspace signs in with: its own
    service-provider entity ID and identity provider over the deployment's.
    Read under the caller's tenant only, so no workspace is named publicly."""
    async with tenant_sso_overlay(current_user.tenant_id):
        return _sp_metadata_response(request)


class _BrowserSignInRoute(APIRoute):
    """Handle navigation failures, including provider denials with no code."""

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def sign_in(request: Request) -> Response:
            if "text/html" not in request.headers.get("accept", "").lower():
                return await handle(request)
            try:
                return await handle(request)
            except (HTTPException, RequestValidationError):
                pass
            except Exception as exc:
                logger.error("SSO sign-in failed (%s)", type(exc).__name__)
            return RedirectResponse("/login?sso=failed", status_code=303)

        return sign_in


_sign_in = APIRouter(route_class=_BrowserSignInRoute, dependencies=[Depends(require_login_license)])


@_sign_in.get("/saml/login")
async def saml_login(
    request: Request,
    tenant_id: str = Query(...),
) -> RedirectResponse:
    """Initiate SAML AuthnRequest: redirect browser to IdP.

    F-021-03: the flow state is created first (to obtain the RelayState), the
    AuthnRequest is then built with that RelayState, and the request's own ID is
    stored back onto the state row. The ACS callback supplies that ID as the
    expected ``request_id``, binding the returned assertion to this exact login
    attempt (``InResponseTo`` validation).
    """
    overlay = await _signin_link_required_overlay(request, tenant_id, "SAML")
    # Bug-6307: resolve (and validate) the callback origin BEFORE creating the
    # flow state, so a rejected origin cannot leave an orphan state row behind
    # on every attempt — the same reason ``discard_state`` exists below.
    async with overlay_context(overlay):
        _require_configured(_saml_configured(), "SAML")
        base_url = _base_url(request)
        state, nonce, _oidc_nonce, _code_verifier = await create_state(tenant_id, "saml")
        built = build_authn_request(base_url, relay_state=state)
        if built is None:
            await discard_state(state)
            raise HTTPException(status_code=500, detail="SAML AuthnRequest generation failed")
        redirect_url, request_id = built
        await set_state_request_id(state, request_id)
        redirect = RedirectResponse(url=redirect_url, status_code=302)
        _set_nonce_cookie(redirect, nonce)
        return redirect


@_sign_in.post("/saml/acs")
async def saml_acs(
    request: Request,
    SAMLResponse: str = Form(...),
    RelayState: str = Form(None),
) -> RedirectResponse:
    """Assertion Consumer Service: process SAML response from IdP."""
    browser_nonce = request.cookies.get(SSO_NONCE_COOKIE)
    consumed = (
        await consume_state(RelayState, "saml", browser_nonce) if RelayState else None
    )
    if consumed is None:
        raise HTTPException(status_code=400, detail="Invalid or expired SSO state")
    tenant_id, _oidc_nonce, expected_request_id, _code_verifier = consumed

    client_ip = audit_client_address(request)

    refused: IdentityRefused | None = None
    async with tenant_sso_overlay(tenant_id):
        try:
            result = process_saml_response(
                _base_url(request), SAMLResponse, relay_state=RelayState,
                expected_request_id=expected_request_id,
            )
        except IdentityRefused as exc:
            result, refused = None, exc
    if result is None:
        await _audit_sso_failure(tenant_id, client_ip, "saml", refused)
        raise HTTPException(status_code=401, detail=str(refused or "SAML authentication failed"))

    identity = result.identity

    # F-021-03: replay ledger — record the assertion ID atomically and reject a
    # second use of the same (still-valid, signed) assertion. This closes the
    # capture-and-replay-with-a-fresh-state hole that single-use RelayState alone
    # does not cover.
    first_use = await record_assertion_or_reject(
        assertion_id=result.assertion_id,
        tenant_id=tenant_id,
        not_on_or_after=result.not_on_or_after,
    )
    if not first_use:
        async for db in get_tenant_db(tenant_id):
            await audit(
                db, action="auth.sso_failure", severity="critical",
                ip_address=client_ip,
                detail={"method": "saml", "reason": "assertion_replay"},
            )
            await db.commit()
        raise HTTPException(status_code=401, detail="SAML assertion replay detected")

    return await _finish_external_login(request, tenant_id, identity, client_ip)


async def _finish_external_login(
    request: Request, tenant_id: str, identity: UserIdentity, client_ip: str | None,
) -> RedirectResponse:
    csrf = new_browser_csrf()
    async for db in get_tenant_db(tenant_id):
        await require_external_identity_admitted(db, identity)
        claims = await bound_login_claims(db, identity)
        user, _ = await jit_adopt_user(db, identity, tenant_id, token_claims=claims)
        token, role, max_age = await _mint_tenant_session(
            db, tenant_id=tenant_id, user=user, identity=identity, claims=claims, csrf=csrf,
        )
        await audit(
            db, action="auth.login_success", severity="info",
            actor_id=user.id, actor_email=user.email, ip_address=client_ip,
            detail={"backend": identity.source_backend, "role": role},
        )
        await db.commit()

    cb_params = urlencode({"tenant_id": tenant_id})
    redirect = RedirectResponse(
        url=f"/sso/callback?{cb_params}",
        status_code=302,
    )
    await set_browser_login_cookies(redirect, request, token, max_age_seconds=max_age, csrf_token=csrf)
    _clear_nonce_cookie(redirect)
    return redirect


# -----------------------------------------------------------------------
# OIDC Authorization-Code Flow
# -----------------------------------------------------------------------

@_sign_in.get("/oidc/login")
async def oidc_login(
    request: Request,
    tenant_id: str = Query(...),
) -> RedirectResponse:
    """Initiate OIDC authorization-code flow: redirect browser to IdP."""
    overlay = await _signin_link_required_overlay(request, tenant_id, "OIDC")
    # Bug-6307: validate the callback origin before creating flow state (see
    # ``saml_login``) so a rejected origin does not accumulate orphan rows.
    async with overlay_context(overlay):
        _require_configured(_oidc_configured(), "OIDC")
        base_url = _base_url(request)
        state, nonce, oidc_nonce, code_verifier = await create_state(tenant_id, "oidc")
        redirect_url = await build_authorization_url(
            base_url, state=state, tenant_id=tenant_id, nonce=oidc_nonce,
            code_verifier=code_verifier,
        )
        if redirect_url is None:
            await discard_state(state)
            raise HTTPException(status_code=500, detail="OIDC authorization URL generation failed")
        redirect = RedirectResponse(url=redirect_url, status_code=302)
        _set_nonce_cookie(redirect, nonce)
        return redirect


@_sign_in.get("/oidc/callback")
async def oidc_callback(
    request: Request,
    code: str = Query(...),
    state: str = Query(...),
) -> RedirectResponse:
    """OIDC callback: exchange code for tokens and complete login."""
    browser_nonce = request.cookies.get(SSO_NONCE_COOKIE)
    consumed = await consume_state(state, "oidc", browser_nonce)
    if consumed is None:
        raise HTTPException(status_code=400, detail="Invalid or expired SSO state")
    tenant_id, expected_nonce, _request_id, code_verifier = consumed

    client_ip = audit_client_address(request)

    # Bug-8142: replay the PKCE verifier on the back-channel token exchange.
    refused: IdentityRefused | None = None
    async with tenant_sso_overlay(tenant_id):
        try:
            identity = await exchange_code(
                _base_url(request), code, expected_nonce=expected_nonce,
                code_verifier=code_verifier,
            )
        except IdentityRefused as exc:
            identity, refused = None, exc
    if identity is None:
        await _audit_sso_failure(tenant_id, client_ip, "oidc", refused)
        raise HTTPException(status_code=401, detail=str(refused or "OIDC authentication failed"))

    return await _finish_external_login(request, tenant_id, identity, client_ip)


SSO_CONFIG_KEY = "sso.config"


router.include_router(_sign_in)


def _effective_providers(raw: dict) -> dict:
    # Keep resolved values separate so a read/modify/write never persists
    # deployment credentials or pins an inherited provider to this tenant.
    client = get_oidc_config(raw)
    url, xml = resolve_saml_metadata(raw)
    saml = raw.get("saml") or {}
    tenant_client = tenant_oidc_client(raw.get("oidc") or {})[0]
    return {
        "oidc_enabled": client is not None,
        "oidc_inherited": bool(client and not tenant_client),
        "issuer": client["issuer"] if client else "",
        "client_id": client["client_id"] if client else "",
        "saml_enabled": bool(url or xml),
        "saml_inherited": bool((url or xml) and not saml.get(
            "idp_metadata_url" if url else "idp_metadata_xml"
        )),
        "idp_metadata_url": url,
    }


def _public_sso_config(raw: dict) -> dict:
    """Strip encrypted secrets from the admin GET payload."""
    oidc = dict(raw.get("oidc") or {})
    oidc.pop("client_secret", None)
    oidc.pop("client_secret_enc", None)
    oidc["client_secret_set"] = bool(tenant_oidc_secret(raw.get("oidc") or {}))
    return {
        "effective": _effective_providers(raw),
        "saml": dict(raw.get("saml") or {}),
        "oidc": oidc,
        JIT_DEFAULT_ROLE_KEY: raw.get(JIT_DEFAULT_ROLE_KEY),
        "signin_link_set": bool(raw.get(_SIGNIN_LINK_HASH_KEY)),
    }


@router.get("/sso-config")
async def get_sso_config(
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> dict:
    """Tenant-admin IdP settings. Secrets are never returned."""
    from sqlalchemy import select

    from shared.db.models import TenantSetting

    async for db in get_tenant_db(current_user.tenant_id):
        row = (
            await db.execute(
                select(TenantSetting).where(TenantSetting.key == SSO_CONFIG_KEY)
            )
        ).scalar_one_or_none()
        raw = dict(row.value_json) if row is not None else {}
        return _public_sso_config(raw)
    return _public_sso_config({})


@router.put("/sso-config")
async def put_sso_config(
    body: dict,
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> dict:
    """Persist tenant SSO overlay. OIDC client_secret is Fernet-encrypted at rest.

    Bug-9325: the form is a legitimate SUBSET editor — it submits only the
    fields it changed. Other overlay keys (``oidc.scopes``,
    ``saml.idp_metadata_xml``) may have been set through a direct API PUT and
    are consumed by the OIDC/SAML backends. So we PRESERVE by
    default: the existing overlay is read and the incoming body is shallow-merged
    per section, keeping any key the request omits. Read and write happen in ONE
    transaction with the existing row locked ``FOR UPDATE`` so two concurrent
    Saves serialise and cannot lose an update; a per-tenant advisory lock taken
    first extends that to the first-ever save, when no row exists to lock
    (Bug-9377).

    Bug-14385: top-level ``jit_default_role`` is the role of a new account no
    workspace group mapping matches; omitted keeps it, ``null`` clears it.
    """
    import base64

    from sqlalchemy import select, text
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from shared.db.models import TenantSetting
    from shared.security.credential_crypto import encrypt_str

    def section(name: str, fields: tuple[str, ...]) -> dict:
        value = body.get(name)
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise HTTPException(status_code=422, detail=f"{name} must be an object")
        if "disabled" in value and not isinstance(value["disabled"], bool):
            raise HTTPException(status_code=422, detail="disabled must be a boolean")
        for key in fields:
            if value.get(key) is not None and not isinstance(value[key], str):
                raise HTTPException(status_code=422, detail=f"{key} must be text")
        return dict(value)

    jit_default_present = JIT_DEFAULT_ROLE_KEY in body
    jit_default = body.get(JIT_DEFAULT_ROLE_KEY)
    if jit_default is not None and (
        not isinstance(jit_default, str) or jit_default not in JIT_DEFAULT_ROLES
    ):
        raise HTTPException(
            status_code=422,
            detail=f"{JIT_DEFAULT_ROLE_KEY} must be one of: {', '.join(sorted(JIT_DEFAULT_ROLES))}",
        )
    # A blank attribute, claim or entity ID falls back to the deployment's.
    incoming_saml = section("saml", (
        "idp_metadata_url", "idp_metadata_xml", "email_attribute",
        "display_name_attribute", "groups_attribute", "sp_entity_id",
    ))
    incoming_oidc = section("oidc", ("issuer", "client_id", "client_secret", "scopes", "groups_claim"))
    secret = incoming_oidc.pop("client_secret", None)
    # client_secret_enc is server-managed and never accepted from the client;
    # it is only ever produced here from a plaintext client_secret.
    incoming_oidc = {k: v for k, v in incoming_oidc.items() if k != "client_secret_enc"}

    async for db in get_tenant_db(current_user.tenant_id):
        # Bug-9377: FOR UPDATE locks nothing when no sso.config row exists yet,
        # so two simultaneous FIRST-EVER saves would both merge onto {} and the
        # second insert would overwrite the first. A transaction-scoped
        # advisory lock on (tenant, key) serialises every save, including the
        # first; it is released at commit or rollback.
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:k))").bindparams(
                k=f"tenant_setting:{current_user.tenant_id}:{SSO_CONFIG_KEY}"
            )
        )
        existing_row = (
            await db.execute(
                select(TenantSetting)
                .where(TenantSetting.key == SSO_CONFIG_KEY)
                .with_for_update()
            )
        ).scalar_one_or_none()
        existing = dict(existing_row.value_json) if existing_row is not None else {}
        existing_saml = dict(existing.get("saml") or {})
        existing_oidc = dict(existing.get("oidc") or {})

        # Preserve-by-default: keys the body omits survive unchanged; keys the
        # body carries override. Existing client_secret_enc survives here because
        # the incoming oidc never carries it.
        merged_saml = {**existing_saml, **incoming_saml}
        merged_oidc = {**existing_oidc, **incoming_oidc}

        # A cleared address is an explicit opt-out, unlike a missing overlay.
        # A later address (or inline SAML metadata) restores that provider.
        for incoming, merged, key in (
            (incoming_oidc, merged_oidc, "issuer"),
            (incoming_saml, merged_saml, "idp_metadata_url"),
        ):
            if "disabled" not in incoming:
                if incoming is incoming_saml and incoming.get("idp_metadata_xml"):
                    merged.pop("disabled", None)
                elif key in incoming:
                    if (incoming[key] or "").strip():
                        merged.pop("disabled", None)
                    else:
                        merged["disabled"] = True
        issuer, client_id = tenant_oidc_client(merged_oidc)
        if (issuer, client_id) != tenant_oidc_client(existing_oidc):
            merged_oidc.pop("client_secret_enc", None)
            merged_oidc.pop("client_secret", None)

        secret_set = isinstance(secret, str) and bool(secret.strip())
        if incoming_oidc or secret_set:
            if issuer and not client_id:
                raise HTTPException(status_code=422, detail="Tenant OIDC requires a client ID.")
            if issuer and not (secret_set or tenant_oidc_secret(merged_oidc)):
                raise HTTPException(status_code=422, detail="Tenant OIDC requires a client secret.")
        if secret_set:
            merged_oidc.pop("client_secret", None)
            merged_oidc["client_secret_enc"] = base64.b64encode(
                encrypt_str(secret.strip())
            ).decode("ascii")

        payload = {**existing, "saml": merged_saml, "oidc": merged_oidc}
        previous_jit_default = existing.get(JIT_DEFAULT_ROLE_KEY)
        merged_jit_default = jit_default if jit_default_present else previous_jit_default
        if merged_jit_default is not None:
            payload[JIT_DEFAULT_ROLE_KEY] = merged_jit_default
        else:
            payload.pop(JIT_DEFAULT_ROLE_KEY, None)
        stmt = (
            pg_insert(TenantSetting)
            .values(
                key=SSO_CONFIG_KEY,
                value_json=payload,
                updated_by=current_user.email,
            )
            .on_conflict_do_update(
                index_elements=[TenantSetting.key],
                set_={"value_json": payload, "updated_by": current_user.email},
            )
        )
        await db.execute(stmt)
        # Audit detail reflects the keys the REQUEST actually changed, not the
        # full preserved overlay, so it stays truthful about the mutation.
        changed_oidc_keys = sorted(
            set(incoming_oidc.keys()) | ({"client_secret_enc"} if secret_set else set())
        )
        await audit_required(
            db, action="sso.config_update", severity="warn",
            actor_email=current_user.email, target_type="sso",
            detail={
                "saml_keys": sorted(incoming_saml.keys()),
                "oidc_keys": changed_oidc_keys,
                **({JIT_DEFAULT_ROLE_KEY: {"before": previous_jit_default, "after": merged_jit_default}}
                   if merged_jit_default != previous_jit_default else {}),
            },
        )
        await db.commit()
        return _public_sso_config(payload)
    return _public_sso_config({"saml": incoming_saml, "oidc": incoming_oidc})



@router.post("/sso-config/signin-link")
async def issue_sso_signin_link(
    response: Response,
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> dict:
    """Create or replace the workspace's private sign-in link.

    Only the digest is stored; the plaintext link is returned once. Replacing
    it immediately invalidates the previous link.
    """
    from sqlalchemy import select, text
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from shared.db.models import TenantSetting

    token = "sso_" + secrets.token_urlsafe(32)
    digest = _hash_signin_key(token)
    async for db in get_tenant_db(current_user.tenant_id):
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:k))").bindparams(
                k=f"tenant_setting:{current_user.tenant_id}:{SSO_CONFIG_KEY}"
            )
        )
        existing_row = (
            await db.execute(
                select(TenantSetting)
                .where(TenantSetting.key == SSO_CONFIG_KEY)
                .with_for_update()
            )
        ).scalar_one_or_none()
        existing = dict(existing_row.value_json) if existing_row is not None else {}
        payload = {**existing, _SIGNIN_LINK_HASH_KEY: digest}
        stmt = (
            pg_insert(TenantSetting)
            .values(key=SSO_CONFIG_KEY, value_json=payload, updated_by=current_user.email)
            .on_conflict_do_update(
                index_elements=[TenantSetting.key],
                set_={"value_json": payload, "updated_by": current_user.email},
            )
        )
        await db.execute(stmt)
        await audit_required(
            db, action="sso.signin_link_issue", severity="warn",
            actor_email=current_user.email, target_type="sso",
        )
        await db.commit()
        response.headers["Cache-Control"] = "no-store"
        query = urlencode({"tenant": current_user.tenant_id})
        return {"token": token, "path": f"/login?{query}#key={token}"}
    raise HTTPException(status_code=500, detail="Tenant database session exhausted")


@router.delete("/sso-config/signin-link")
async def revoke_sso_signin_link(
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> dict:
    """Revoke the workspace's private sign-in link, if one exists."""
    from sqlalchemy import select, text
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from shared.db.models import TenantSetting

    async for db in get_tenant_db(current_user.tenant_id):
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:k))").bindparams(
                k=f"tenant_setting:{current_user.tenant_id}:{SSO_CONFIG_KEY}"
            )
        )
        existing_row = (
            await db.execute(
                select(TenantSetting)
                .where(TenantSetting.key == SSO_CONFIG_KEY)
                .with_for_update()
            )
        ).scalar_one_or_none()
        existing = dict(existing_row.value_json) if existing_row is not None else {}
        payload = {k: v for k, v in existing.items() if k != _SIGNIN_LINK_HASH_KEY}
        stmt = (
            pg_insert(TenantSetting)
            .values(key=SSO_CONFIG_KEY, value_json=payload, updated_by=current_user.email)
            .on_conflict_do_update(
                index_elements=[TenantSetting.key],
                set_={"value_json": payload, "updated_by": current_user.email},
            )
        )
        await db.execute(stmt)
        await audit_required(
            db, action="sso.signin_link_revoke", severity="warn",
            actor_email=current_user.email, target_type="sso",
        )
        await db.commit()
        return {"status": "revoked"}
    raise HTTPException(status_code=500, detail="Tenant database session exhausted")
