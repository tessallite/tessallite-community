"""XMLA Windows sign-in: verify a relayed Negotiate/NTLM token (Bug-10554).

The XMLA gateway relays the token a Power BI Analysis Services client sends
in ``Authorization: Negotiate`` (or ``NTLM``); this service verifies it and
answers with the same session a password sign-in returns. The gateway never
reads a ticket or an NTLM response.

* Kerberos: the ticket is accepted with the gateway's service keytab, the
  Windows principal is looked up in the LDAP directory and signs in as that
  directory identity. ``EffectiveUserName`` is honoured only from the tenant's
  delegating accounts.
* NTLM (per-tenant opt-ins, off by default): NTLMv2 with the user's e-mail
  and a personal access token or the local account's password.

Answers: 200 with the session cookie (plus ``X-Tessallite-Negotiate`` when
Kerberos returns a mutual-authentication token); 401 with ``challenge`` and
``handshake`` to continue an NTLM exchange; 401 without them to refuse.
Authority: ``docs/architecture/architecture_xmla-windows-sign-in.md``.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from urllib.parse import urlsplit

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from shared.audit.logger import audit
from shared.auth.backend import UserIdentity
from shared.config.bootstrap import system_snapshot_get
from shared.config.resolver import get_setting
from shared.config.settings import get_settings
from shared.db.session import get_tenant_db
from shared.middleware.internal_bypass import (
    FAILED_PASSWORD_ATTEMPT_HEADER,
    INTERNAL_BYPASS_HEADER,
    is_internal_request_header,
)
from shared.security.credential_crypto import get_credential_fernet
from src.api.auth import DiscoveryRefusals, UnknownTenantHint, identity_admitted, issue_discovered_login, scan_tenants
from src.auth import ntlm
from src.licensing_guard import require_login_license
from src.auth.kerberos import KerberosRejected, accept_kerberos
from src.auth.ldap_backend import LdapAuthBackend
from src.auth import ntlm_password
from src.auth.pat import pat_identity, validate_pat_ntlm

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

# An NTLM exchange is two requests on one connection, milliseconds apart.
_HANDSHAKE_TTL_SECONDS = 60
# NetBIOS/DNS names the CHALLENGE message announces. Informational only: the
# client's own user and domain fields are what the NTLMv2 proof covers.
_NTLM_TARGET = "TESSALLITE"
_NTLM_DNS_DOMAIN = "tessallite"


class WindowsLoginRequest(BaseModel):
    token: str = Field(..., max_length=65536)
    handshake: str | None = Field(default=None, max_length=8192)
    tenant_id: str | None = Field(default=None, max_length=255)
    tenant_authority: str | None = Field(default=None, max_length=255)
    effective_user_name: str | None = Field(default=None, max_length=512)
    client_ip: str | None = Field(default=None, max_length=64)
    tls_server_endpoint: str | None = Field(default=None, max_length=128)


class _Refused(Exception):
    def __init__(self, reason: str, user: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.user = user


class _UsedHandshakes:
    """Completed NTLM handshakes, kept until they could no longer verify."""

    def __init__(self) -> None:
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def claim(self, handshake: str) -> bool:
        now = time.monotonic()
        with self._lock:
            while self._seen and next(iter(self._seen.values())) < now:
                self._seen.popitem(last=False)
            if handshake in self._seen:
                return False
            self._seen[handshake] = now + _HANDSHAKE_TTL_SECONDS
            return True


_used_handshakes = _UsedHandshakes()


def _refusal(exc: _Refused, *, failed_password_attempt: bool = False) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_401_UNAUTHORIZED,
        content={
            "detail": "Windows sign-in failed",
            "user": exc.user,
            "failed_password_attempt": failed_password_attempt,
        },
    )


@router.post("/login/windows", dependencies=[Depends(require_login_license)])
async def login_windows(body: WindowsLoginRequest, request: Request) -> Response:
    """Verify one leg of a relayed Windows sign-in. Gateway-only."""
    if not is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    if not system_snapshot_get("xmla.windows_auth.enabled"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Windows sign-in is disabled")
    if body.tenant_authority is not None and body.tenant_authority.strip().lower() in {"", "_discover"}:
        return _refusal(_Refused("invalid authoritative tenant"))
    try:
        raw = base64.b64decode(body.token, validate=True)
    except (binascii.Error, ValueError):
        return _refusal(_Refused("token is not base64"))
    kind = ntlm.message_type(raw)
    try:
        if kind == ntlm.NEGOTIATE:
            return _ntlm_challenge(raw)
        if kind == ntlm.AUTHENTICATE:
            if body.effective_user_name:
                raise _Refused("EffectiveUserName needs Kerberos sign-in")
            return await _ntlm_authenticate(raw, body, request)
        if kind is not None:
            raise _Refused("unexpected NTLM message")
        return await _kerberos(raw, body, request)
    except _Refused as exc:
        logger.warning("xmla windows sign-in refused: %s", exc.reason)
        return _refusal(
            exc, failed_password_attempt=getattr(request.state, "failed_password_attempt", False),
        )
    except ntlm.NtlmError as exc:
        logger.warning("xmla windows sign-in refused: %s", exc)
        return _refusal(_Refused(str(exc)))
    except HTTPException as exc:
        if getattr(request.state, "failed_password_attempt", False):
            exc.headers = {**(exc.headers or {}), FAILED_PASSWORD_ATTEMPT_HEADER: "true"}
        raise


def _ntlm_challenge(negotiate: bytes) -> JSONResponse:
    challenge, server_challenge = ntlm.build_challenge(
        negotiate, target=_NTLM_TARGET, dns_domain=_NTLM_DNS_DOMAIN,
    )
    state = json.dumps({
        "n": base64.b64encode(negotiate).decode(),
        "c": base64.b64encode(challenge).decode(),
        "s": server_challenge.hex(),
        "r": os.urandom(8).hex(),
    }).encode()
    return JSONResponse(
        status_code=status.HTTP_401_UNAUTHORIZED,
        content={
            "detail": "continue",
            "challenge": base64.b64encode(challenge).decode(),
            "handshake": get_credential_fernet().encrypt(state).decode(),
        },
    )


def _open_handshake(handshake: str | None) -> dict:
    if not handshake:
        raise _Refused("NTLM response without a handshake")
    try:
        state = json.loads(
            get_credential_fernet().decrypt(handshake.encode(), ttl=_HANDSHAKE_TTL_SECONDS)
        )
    except (InvalidToken, ValueError) as exc:
        raise _Refused("NTLM handshake expired or invalid") from exc
    if not _used_handshakes.claim(handshake):
        raise _Refused("NTLM handshake already used")
    return state


async def _scan_windows_tenants(
    body: WindowsLoginRequest, email: str, check, *, label: str,
    password_attempt: Request | None = None,
):
    """Apply the password discovery owner's tenant rules to a Windows login."""
    authoritative = body.tenant_authority is not None
    try:
        return await scan_tenants(
            email, body.tenant_authority if authoritative else body.tenant_id,
            check, label=label, unknown_hint_searches_all=not authoritative,
            password_attempt=password_attempt,
        )
    except UnknownTenantHint as exc:
        raise _Refused("unknown authoritative tenant", user=email) from exc


async def _ntlm_authenticate(raw: bytes, body: WindowsLoginRequest, request: Request) -> Response:
    state = _open_handshake(body.handshake)
    auth = ntlm.parse_authenticate(raw)
    email = auth.login_name.strip().lower()
    if not email:
        raise _Refused("NTLM sign-in without a user name")
    verify = _token_verifier(auth, state, body.tls_server_endpoint)

    async def check(slug: str, db):
        rejected = False

        def check_proof(nt_hash: bytes) -> bool:
            nonlocal rejected
            accepted = verify(nt_hash)
            rejected |= not accepted
            return accepted

        tokens = await get_setting("xmla.windows_auth.ntlm_token_fallback", tenant_session=db)
        passwords = await ntlm_password.enabled(db)
        if tokens:
            validated = await validate_pat_ntlm(db, email=email, verify=check_proof)
            if validated is not None:
                user, pat_id = validated
                return "match", pat_identity(user, pat_id=pat_id)
        if passwords:
            # A local account's password (owner ruling, Bug-12522).
            user = await ntlm_password.validate_password_ntlm(db, email=email, verify=check_proof)
            if user is not None:
                return "match", pat_identity(
                    user, source_backend="local", local_password_token_version=user.token_version,
                )
        return ("rejected" if rejected else "skip"), None

    matches = await _scan_windows_tenants(
        body, email, check, label="xmla ntlm sign-in", password_attempt=request,
    )
    if len(matches) != 1:
        raise _Refused("no single tenant token matched", user=email)
    slug, identity = matches[0]
    return await issue_discovered_login(
        request, slug=slug, identity=identity, lockout_email=None,
        client_ip=body.client_ip, audit_detail={"via": "xmla-windows-ntlm"},
    )


def _token_verifier(auth: ntlm.Authenticate, state: dict, endpoint: str | None):
    negotiate = base64.b64decode(state["n"])
    challenge = base64.b64decode(state["c"])
    server_challenge = bytes.fromhex(state["s"])
    try:
        tls_endpoint = base64.b64decode(endpoint, validate=True) if endpoint else None
    except (binascii.Error, ValueError) as exc:
        raise _Refused("invalid server TLS context") from exc
    public = urlsplit(get_settings().GATEWAY_XMLA_PUBLIC_URL)
    service_names = ()
    if public.hostname:
        service_names = (f"HTTP/{public.hostname}",)
        if public.port:
            service_names += (f"HTTP/{public.hostname}:{public.port}",)
    return lambda nt_hash: ntlm.verify(
        auth, nt=nt_hash, server_challenge=server_challenge,
        negotiate=negotiate, challenge=challenge,
        tls_server_endpoint=tls_endpoint, service_names=service_names,
    )


async def _kerberos(raw: bytes, body: WindowsLoginRequest, request: Request) -> Response:
    try:
        result = await accept_kerberos(raw)
    except KerberosRejected as exc:
        raise _Refused(f"Kerberos: {exc}") from exc
    principal = result.principal
    directory = LdapAuthBackend()
    delegated_by = None
    if body.effective_user_name:
        # The delegating account (a data gateway's service account) needs no
        # Tessallite identity of its own, only a place on the tenant's list;
        # the named user is matched by full UPN only (review C-1, C-2).
        identity = await directory.lookup_principal(body.effective_user_name.strip())
        if identity is None:
            raise _Refused("EffectiveUserName has no single directory entry with an e-mail", user=principal)
        delegated_by = principal
    else:
        identity = await directory.lookup_principal(principal, home_realm=result.service_realm)
        if identity is None:
            raise _Refused("principal has no single directory entry with an e-mail", user=principal)

    slug = await _single_admitting_tenant(identity, body)
    if delegated_by is not None:
        await _require_delegating_account(slug, delegated_by, identity, body.client_ip)

    response = await issue_discovered_login(
        request, slug=slug, identity=identity,
        lockout_email=identity.email.strip().lower(), client_ip=body.client_ip,
        audit_detail={
            "via": "xmla-windows-kerberos",
            "principal": principal,
            **({"delegated_by": delegated_by} if delegated_by else {}),
        },
    )
    if result.response_token:
        response.headers["X-Tessallite-Negotiate"] = base64.b64encode(result.response_token).decode()
    return response


async def _single_admitting_tenant(identity: UserIdentity, body: WindowsLoginRequest) -> str:
    refusals = DiscoveryRefusals()

    async def check(slug: str, db):
        if refusals.admit(slug, await identity_admitted(db, identity)):
            return "match", slug
        return "skip", None

    matches = await _scan_windows_tenants(
        body, identity.email, check, label="xmla kerberos sign-in",
    )
    if not matches:
        refusals.schedule(body.client_ip)
    if len(matches) != 1:
        raise _Refused(f"identity admitted by {len(matches)} tenants", user=identity.email)
    return matches[0][0]


async def _require_delegating_account(
    slug: str, principal: str, identity: UserIdentity, client_ip: str | None,
) -> None:
    async for db in get_tenant_db(slug):
        allowed = await get_setting("xmla.windows_auth.delegating_accounts", tenant_session=db) or []
        if principal.strip().lower() in {a.strip().lower() for a in allowed}:
            return
        # The account that tried is the actor; the user it named is the target.
        await audit(
            db, action="auth.login_failure", severity="critical",
            actor_email=principal, target_type="user", target_name=identity.email,
            ip_address=client_ip,
            detail={"reason": "effective_user_name_refused", "effective_user_name": identity.email},
        )
        await db.commit()
    raise _Refused("principal may not send EffectiveUserName", user=principal)
