"""FastAPI dependencies for JWT auth, shared across every Tessallite service.

Exposes:
    CurrentUser            — lightweight dataclass carrying claims off the JWT.
    get_current_user       — dependency: requires any valid JWT.
    require_system_admin   — dependency: requires role=system_admin on the JWT.
    require_tenant_admin   — dependency: requires system_admin OR tenant_admin.

Token extraction priority:
    1. ``Authorization: Bearer <token>`` header (inter-service, API tools)
    2. Selected httpOnly access cookie

``services/model-service/src/auth/middleware.py`` is a thin re-export for
backwards compatibility with existing model-service imports.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection
from uuid import UUID

import httpx
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import exc as sa_exc
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth import browser_logout
from shared.auth.credential import select_credential
from shared.auth.identity import embed_user_identity
from shared.auth.jwt import decode_access_token
from shared.auth.pat_session import PatAccess, resolve_pat_access_upstream
from shared.auth.roles import PRIVILEGED_SIGNED_ROLES
from shared.auth.service_principal import SERVICE_AUDIENCE, validate_service_payload
from shared.config.settings import get_settings
from shared.db.models import LocalUser
from shared.db.session import (
    TenantDisabledError, get_tenant_db, open_request_tenant_session, require_active_tenant,
)
from shared.db.tenant_readiness import TenantReadinessError

logger = logging.getLogger(__name__)


def extract_token_optional(request: Request) -> str | None:
    """Return the raw JWT from Authorization Bearer or cookie, or None.

    Bug-10208: selection is ``shared.auth.credential.select_credential``, the
    same rule the CSRF middleware uses. A Bearer header with no token yields
    None; it never falls back to the cookie.
    """
    return select_credential(request).token


def _extract_token(request: Request) -> str:
    """Return the raw JWT string from header or cookie, or raise 401."""
    token = extract_token_optional(request)
    if token:
        return token
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
        headers={"WWW-Authenticate": "Bearer"},
    )


class CurrentUser:
    """Lightweight view of the JWT payload used by every request handler."""

    is_embed: bool = False
    pat_access: PatAccess | None = None
    browser_renewable: bool = False

    def __init__(
        self,
        user_id: str,
        tenant_id: str,
        email: str,
        role: str | None = None,
        groups: list[str] | None = None,
        claims: dict | None = None,
        roles: list[str] | None = None,
        raw_token: str = "",
        token_version: int | None = None,
        expires_at: int | None = None,
        account_id: UUID | None = None,
    ):
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.email = email
        self.role = role
        # Bug-8017 / F-007-03: the multi-valued named-role subject for
        # row-level-security OR-of-grants. ``role`` stays the SINGLE RBAC tier
        # every authorization guard keys off; ``roles`` is ADDITIVE and used
        # ONLY by the row-security principal adapter so a caller entitled to
        # several named RLS roles sees the UNION of their row access. Populated
        # from the JWT ``roles`` claim; empty for legacy tokens (no claim), in
        # which case the principal adapter falls back to ``{role}`` — identical
        # to pre-fix behaviour.
        self.roles: list[str] = roles or []
        self.groups: list[str] = groups or []
        # Arbitrary IdP claims (SAML attributes / OIDC claims + scopes)
        # carried on the JWT for row-security attribute matching (F-007-02).
        self.claims: dict = claims or {}
        self.raw_token = raw_token
        self.token_version = token_version
        self.expires_at = expires_at
        self.account_id = account_id


# Sentinel role for an embed session that carries NO admin-authored RLS role.
# It is NOT a real IdP role: it exists so RBAC guards that must reject embed
# tokens can key off ``is_embed`` (they never inspect the role string), while the
# row-security principal adapter treats it as "no RLS role" — a bare embed token
# must yield an empty role set so a role-governed model fails closed (deny-all)
# rather than spuriously matching a rule that literally targets the word "embed".
EMBED_ROLE_SENTINEL = "embed"


class CurrentEmbedUser(CurrentUser):
    """Extended context for embed-token sessions.

    Bug-7995 / F-024-01: an embed token may now carry an admin-authored
    row-security subject (``rls_role`` / ``groups`` / ``claims``). These are
    surfaced under the SAME attribute names the row-security principal adapter
    reads (``role`` / ``groups`` / ``claims``) so an embedded principal is built
    identically to an interactive one. When no RLS role is present, ``role`` is
    the ``EMBED_ROLE_SENTINEL`` so existing embed-vs-human RBAC guards (which key
    off ``is_embed``) are unaffected and the principal adapter maps the sentinel
    to an empty role set (fail closed on role-governed models).
    """

    is_embed: bool = True

    def __init__(
        self,
        user_id: str,
        tenant_id: str,
        email: str,
        persona_id: str | None = None,
        project_persona_id: str | None = None,
        project_ids: list[str] | None = None,
        model_ids: list[str] | None = None,
        capabilities: list[str] | None = None,
        rls_role: str | None = None,
        groups: list[str] | None = None,
        claims: dict | None = None,
        token_id: str | None = None,
        expires_at: int | None = None,
        display_identity: str | None = None,
    ):
        super().__init__(
            user_id=user_id, tenant_id=tenant_id, email=email,
            role=rls_role or EMBED_ROLE_SENTINEL,
            groups=groups,
            claims=claims,
            expires_at=expires_at,
            # Bug-8017: an embed session carries at most one admin-authored RLS
            # role. Surface it as the single-element ``roles`` subject when a real
            # rls_role is present; a bare embed token (sentinel role, no RLS role)
            # carries NO named role so a role-governed model still fails closed.
            roles=[rls_role] if rls_role else [],
        )
        self.persona_id = persona_id
        self.display_identity = display_identity
        self.token_id = token_id
        # ``persona_id`` is the model-service/query-router Persona claim.
        # Agent-service ProjectPersona rows live in a separate namespace and
        # must never be inferred from or aliased to that claim.
        self.project_persona_id = project_persona_id
        self.project_ids = project_ids
        self.model_ids = model_ids
        # F-021-08: omit/None means deny-all, not the historical all-capabilities
        # default. An embed session must opt in to query/chat/explore explicitly.
        self.capabilities: list[str] = capabilities if capabilities is not None else []


class CurrentServiceUser(CurrentUser):
    """Typed internal service-principal context."""

    is_service: bool = True

    def __init__(
        self, *, principal: str, tenant_id: str, role: str, scopes: list[str],
        pocket_creator_context: bool = False, pocket_creator_id: str | None = None,
        kpi_model_id: UUID | None = None,
    ):
        super().__init__(
            user_id=f"service:{principal}",
            tenant_id=tenant_id,
            email=f"service:{principal}",
            role=role,
            # Bug-8017: a service principal carries exactly one role; surface it
            # as the single-element RLS ``roles`` subject for consistency with the
            # human path. Service tokens do not carry a multi-valued role grant.
            roles=[role] if role else [],
        )
        self.service_principal = principal
        self.service_scopes = scopes
        self.pocket_creator_context = pocket_creator_context
        self.pocket_creator_id = pocket_creator_id
        self.kpi_model_id = kpi_model_id


def _scope_id(value: object) -> str:
    """The standard spelling of an id in an embed claim.

    A UUID may be written in capitals or without hyphens; every scope check
    compares the standard spelling. A value that is no UUID matches no object.
    """
    try:
        return str(UUID(str(value)))
    except ValueError:
        return str(value).lower()


def _build_user_from_payload(payload: dict) -> CurrentUser:
    """Route JWT payload to the correct user class based on audience."""
    sub = payload.get("sub")
    tenant_id = payload.get("tenant_id")
    if not sub or not tenant_id:
        raise ValueError("missing sub or tenant_id")

    if payload.get("aud") == "embed":
        raw_caps = payload.get("capabilities")
        if raw_caps is not None and not isinstance(raw_caps, list):
            raise ValueError("capabilities must be a list")
        caps = raw_caps if isinstance(raw_caps, list) else []
        raw_projects = payload.get("project_ids")
        project_ids = [_scope_id(p) for p in raw_projects] if isinstance(raw_projects, list) else None
        raw_models = payload.get("model_ids")
        model_ids = [_scope_id(m) for m in raw_models] if isinstance(raw_models, list) else None
        raw_project_persona = payload.get("project_persona_id")
        if raw_project_persona is not None and not isinstance(raw_project_persona, str):
            raise ValueError("project_persona_id must be a string")
        # Bug-7995 / F-024-01: read the admin-authored row-security subject from
        # the signed embed token. Same claim names as an interactive token so the
        # principal adapter builds an embed principal identically. A missing/blank
        # role yields the sentinel (no RLS role -> fail closed on role-governed
        # models); groups/claims default empty.
        raw_role = payload.get("role")
        rls_role = str(raw_role) if isinstance(raw_role, str) and raw_role.strip() else None
        raw_groups = payload.get("groups")
        groups = [str(g) for g in raw_groups] if isinstance(raw_groups, list) else None
        raw_claims = payload.get("claims")
        claims = dict(raw_claims) if isinstance(raw_claims, dict) else None
        identity = embed_user_identity(tenant_id, sub)
        return CurrentEmbedUser(
            user_id=identity,
            tenant_id=tenant_id,
            email=identity,
            display_identity=sub,
            persona_id=payload.get("persona_id"),
            project_persona_id=raw_project_persona,
            token_id=str(payload["jti"]) if payload.get("jti") else None,
            expires_at=payload.get("exp"),
            project_ids=project_ids,
            model_ids=model_ids,
            capabilities=caps,
            rls_role=rls_role,
            groups=groups,
            claims=claims,
        )

    if payload.get("aud") == SERVICE_AUDIENCE:
        principal, service_tenant_id, service_role, scopes = validate_service_payload(payload)
        return CurrentServiceUser(
            principal=principal,
            tenant_id=service_tenant_id,
            role=service_role,
            scopes=scopes,
            pocket_creator_context="pocket_creator_id" in payload,
            pocket_creator_id=payload.get("pocket_creator_id"),
            kpi_model_id=UUID(payload["kpi_model_id"]) if "kpi_model_id" in payload else None,
        )

    # Human credentials must never resolve to the reserved embed namespace,
    # even if an identity provider accepts such a subject as an email/name.
    if str(sub).strip().lower().startswith("embed:"):
        raise ValueError("reserved embed identity")

    raw_groups = payload.get("groups")
    groups = raw_groups if isinstance(raw_groups, list) else []
    raw_claims = payload.get("claims")
    claims = raw_claims if isinstance(raw_claims, dict) else {}
    # Bug-8017 / F-007-03: the multi-valued named-role subject for row-security.
    # Only a well-formed list of role strings is honoured; a legacy token with no
    # ``roles`` claim yields [] so the principal adapter falls back to {role}
    # (identical to pre-fix single-role behaviour, never a crash or widening).
    raw_roles = payload.get("roles")
    roles = (
        [str(r) for r in raw_roles if isinstance(r, str) and r]
        if isinstance(raw_roles, list)
        else []
    )
    user = CurrentUser(
        user_id=sub,
        tenant_id=tenant_id,
        email=sub,
        role=payload.get("role"),
        groups=groups,
        claims=claims,
        roles=roles,
        token_version=payload.get("token_version"),
        expires_at=int(payload["exp"]) if payload.get("exp") is not None else None,
        account_id=UUID(payload["account_id"]) if isinstance(payload.get("account_id"), str) else None,
    )
    # Older tenant JWTs lacked a signed distinction between PAT and browser
    # sign-in. Keep their original expiry and require sign-in to renew.
    user.browser_renewable = payload.get("pat_session") is False or (
        tenant_id == "__system__" and "pat_session" not in payload
    )
    return user


async def get_current_user(request: Request) -> CurrentUser:
    """Require any valid JWT. Returns the decoded user context."""
    exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    credential = select_credential(request)
    token = _extract_token(request)
    try:
        payload = decode_access_token(token)
    except Exception:
        raise exc
    if not credential.admits_cookie_payload(payload):
        raise exc

    try:
        user = _build_user_from_payload(payload)
    except ValueError:
        raise exc

    if isinstance(user, CurrentEmbedUser):
        await _validate_embed_session(user, HTTPException(
            status_code=401, detail="Token has been revoked",
            headers={"WWW-Authenticate": "Bearer"},
        ))
    elif not isinstance(user, CurrentServiceUser):
        await _validate_regular_session(
            user, payload, exc, token=token,
            account_check=getattr(request.app.state, "require_directory_account", None) if "app" in request.scope else None,
            pat_resolver=getattr(request.app.state, "resolve_pat_access", None) if "app" in request.scope else None,
        )

    user.raw_token = token
    return user


async def _validate_embed_session(
    user: CurrentEmbedUser, auth_exc: HTTPException, *, unavailable_exc: HTTPException | None = None,
    system_db: AsyncSession | None = None,
) -> None:
    """Validate tenant admission and the signed embed revocation identifier."""
    from shared.auth.embed_revocation import is_embed_token_revoked

    try:
        await require_active_tenant(user.tenant_id, db=system_db)
        jti = user.token_id
        revoked = jti and (
            await is_embed_token_revoked(str(jti), user.tenant_id, db=system_db)
            if system_db is not None else await is_embed_token_revoked(str(jti), user.tenant_id)
        )
    except TenantDisabledError:
        raise auth_exc
    except Exception:
        logger.exception("Embed token admission could not be verified")
        raise unavailable_exc or HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Embed token revocation status could not be verified",
        )
    if revoked:
        raise auth_exc


# Bug-9744 item 2: how long to tell a caller to wait when the session could not
# be VERIFIED. The observed cause is tenant-pool contention (QueuePool limit of
# size 2, 30s checkout timeout) during a deploy side effect, which clears in
# seconds — unlike a cold service, this is contention rather than a cold start.
_SESSION_CHECK_RETRY_AFTER_SECONDS = 5


# SQLSTATE classes that mean "the server could not serve this right now":
# 08 connection exception, 53 insufficient resources, 57 operator intervention
# (including shutdown), 58 system error. Everything else — 42 syntax/access,
# 22 data, 23 integrity — is a permanent fault that must not look retryable.
_TRANSIENT_SQLSTATE_CLASSES = frozenset({"08", "53", "57", "58"})


def _is_backend_unavailable(exc: BaseException) -> bool:
    """True when the account-state lookup could not RUN, as opposed to running
    and rejecting the session.

    The live reproduction was ``sqlalchemy.exc.TimeoutError: QueuePool limit of
    size 2 overflow 0 reached`` — the tenant pool exhausted by a deploy's
    predictive cold-start side effect plus an in-process sweep, competing with
    live user traffic on the same two connections.
    """
    # Narrow on purpose. The first version named DBAPIError and OSError, which
    # are BASE classes: DBAPIError covers ProgrammingError, IntegrityError and
    # DataError, and OSError covers FileNotFoundError and PermissionError. A
    # malformed statement, a missing migration, a constraint violation or an
    # unreadable file would each have been answered "503, retry shortly",
    # inviting clients to retry a permanent defect forever and hiding the real
    # fault behind a transient-looking status.
    if isinstance(exc, sa_exc.TimeoutError):
        return True                      # pool checkout exhausted — the live case
    if isinstance(exc, (sa_exc.OperationalError, sa_exc.InterfaceError)):
        # These two families straddle the line: a dropped connection is
        # transient, a bad DSN is not. Trust the driver's own verdict —
        # ``connection_invalidated`` is set when SQLAlchemy discarded the
        # connection — then the SQLSTATE connection class (08) and the
        # resource/shutdown classes.
        if getattr(exc, "connection_invalidated", False):
            return True
        sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None) or \
            getattr(getattr(exc, "orig", None), "pgcode", None)
        if isinstance(sqlstate, str) and len(sqlstate) >= 2:
            return sqlstate[:2] in _TRANSIENT_SQLSTATE_CLASSES
        return False
    if isinstance(exc, asyncio.TimeoutError):
        return True
    # ConnectionError covers refused/reset/aborted. Bare OSError does NOT —
    # a missing file or a permission denial is permanent and must not be
    # advertised as retryable.
    return isinstance(exc, ConnectionError)


def _session_unverifiable() -> HTTPException:
    """Refuse, but say the true reason.

    The refusal is NOT relaxed: a session whose account state cannot be read is
    still denied, exactly as before. What changes is the story told about it. A
    401 "Invalid or expired token" sends the user to the login screen and the
    operator to the identity provider, when the real remedy is to retry — and
    it carries ``WWW-Authenticate``, which prompts for credentials that were
    never the problem. This says "could not verify, retry" instead, which is
    both true and actionable.

    The precedent is already in this file: the embed-revocation guard fails
    closed with a 403 naming the unverifiable check rather than pretending the
    token is bad. This applies the same honesty to the two lookups that did not
    have it.
    """
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Session could not be verified because a backend check was "
               "unavailable. This is not a credential problem — retry shortly.",
        headers={"Retry-After": str(_SESSION_CHECK_RETRY_AFTER_SECONDS)},
    )


async def _validate_regular_session(
    user: CurrentUser,
    payload: dict,
    auth_exc: HTTPException,
    *,
    db: AsyncSession | None = None,
    system_db: AsyncSession | None = None,
    token: str = "",
    account_check: Callable[[AsyncSession, LocalUser, str], Awaitable[None]] | None = None,
    pat_resolver: Callable[[AsyncSession, LocalUser, str, list[str]], Awaitable[PatAccess]] | None = None,
) -> None:
    """Re-read tenant-local account state for regular JWTs.

    Regular sessions must not outlive account deactivation, deletion, password
    reset, or tenant-wide role demotion. Embed tokens keep their existing jti
    revocation path; canonical human system-admin tokens use the system tenant
    and have no tenant-local LocalUser row.
    """
    if user.role == "system_admin" and user.tenant_id == "__system__":
        await _validate_browser_session(user, payload, auth_exc, system_db=system_db)
        await _validate_system_admin_token_version(payload, auth_exc, system_db=system_db)
        return
    if user.role == "system_admin" or user.tenant_id == "__system__":
        raise auth_exc
    if user.role is None:
        # No legitimate production token lacks a role claim. Reject rather
        # than silently skipping DB checks (review finding R1-F1).
        raise auth_exc

    bearer = token or user.raw_token

    async def validate(tenant_db: AsyncSession) -> bool:
        browser_session = await _validate_browser_session(
            user, payload, auth_exc, tenant_db=tenant_db, system_db=system_db,
        )
        local_user = await _validate_local_session(tenant_db, user, payload, auth_exc)
        # Workload bind probes revalidate a recorded account, without a bearer.
        if not (bearer or pat_resolver):
            return False
        if not _requires_pat_access(local_user, payload, browser_session):
            if getattr(local_user, "auth_source", None) in ("ldap", "saml", "oidc"):
                if account_check is not None:
                    await account_check(tenant_db, local_user, user.tenant_id)
                else:
                    await _upstream_session(bearer, auth_exc, browser=True)
            return False
        if pat_resolver is not None:
            user.pat_access = await pat_resolver(tenant_db, local_user, user.tenant_id, user.groups)
        return True

    try:
        if db is not None:
            await require_active_tenant(user.tenant_id, db=system_db)
            requires_pat_access = await validate(db)
        else:
            try:
                async with open_request_tenant_session(user.tenant_id, opener=get_tenant_db) as tenant_db:
                    requires_pat_access = await validate(tenant_db)
            except StopAsyncIteration:
                raise auth_exc from None
        if requires_pat_access and pat_resolver is None:
            user.pat_access = await _upstream_session(bearer, auth_exc)
    except TenantReadinessError:
        # The shared database boundary already produced a safe typed 503. Do
        # not turn an unavailable tenant into an invalid-token response.
        raise
    except HTTPException:
        raise
    except Exception as validation_exc:
        if _is_backend_unavailable(validation_exc):
            logger.warning(
                "Regular session validation could not reach tenant state "
                "(%s: %s) — refusing as unavailable, not as an invalid token "
                "(Bug-9744)",
                type(validation_exc).__name__, validation_exc,
            )
            raise _session_unverifiable() from validation_exc
        logger.warning("Regular session validation failed; rejecting token")
        raise auth_exc
    if user.pat_access is not None:
        user.role = user.pat_access.role
        user.roles = [user.pat_access.role]
        user.groups = user.pat_access.groups
        user.claims = user.pat_access.claims


def _requires_pat_access(local_user: LocalUser, payload: dict, browser_session: bool) -> bool:
    if "pat_session" in payload:
        return payload["pat_session"] is True
    if browser_session:
        return False
    # Without a verified browser session, unmarked directory credentials use
    # live PAT authority.
    source = getattr(local_user, "auth_source", None)
    return isinstance(source, str) and source != "local"


async def _upstream_session(token: str, auth_exc: HTTPException, *, browser: bool = False) -> PatAccess | None:
    try:
        if browser:
            # The profile endpoint runs the same account check in model-service.
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(
                    f"{get_settings().MODEL_SERVICE_URL}/api/v1/auth/users/me",
                    headers={"Authorization": f"Bearer {token}"},
                )
            response.raise_for_status()
            return None
        return await resolve_pat_access_upstream(token)
    except httpx.HTTPStatusError as exc:
        # Model-service refused the session itself (for example, the
        # directory disabled the account): an invalid token, not an outage.
        if exc.response.status_code == status.HTTP_401_UNAUTHORIZED:
            raise auth_exc from exc
        logger.warning("Session authority unavailable (%s)", type(exc).__name__)
        raise _session_unverifiable() from exc
    except Exception as exc:
        logger.warning("Session authority unavailable (%s)", type(exc).__name__)
        raise _session_unverifiable() from exc


async def _validate_browser_session(
    user: CurrentUser, payload: dict, auth_exc: HTTPException, *,
    tenant_db: AsyncSession | None = None, system_db: AsyncSession | None = None,
) -> bool:
    if "browser_session_id" not in payload:
        return False
    try:
        active = await browser_logout.session_is_active(
            UUID(payload["browser_session_id"]), user.tenant_id, user.email,
            tenant_db=tenant_db, system_db=system_db,
        )
    except Exception as exc:
        if _is_backend_unavailable(exc):
            raise _session_unverifiable() from exc
        logger.warning("Browser session validation failed; rejecting token")
        raise auth_exc from exc
    if not active:
        raise auth_exc
    return True


async def _validate_local_session(
    db: AsyncSession, user: CurrentUser, payload: dict, auth_exc: HTTPException,
) -> LocalUser:
    """Use the caller's tenant transaction when replay already holds one."""
    if user.account_id is None:
        raise auth_exc
    result = await db.execute(
        bound_local_user_query(user.account_id, user.user_id).execution_options(populate_existing=True)
    )
    local_user = result.scalar_one_or_none()
    if local_user is None or not bool(local_user.is_active):
        raise auth_exc
    account_role = payload.get("pat_account_role") if payload.get("pat_session") is True else user.role
    if local_user.role != account_role:
        raise auth_exc
    local_version = int(getattr(local_user, "token_version", 0) or 0)
    raw_token_version = payload.get("token_version")
    if raw_token_version is None:
        # Compatibility: pre-migration regular tokens did not carry a
        # version claim. Honour them only while the account is still at
        # the initial version; the first invalidation bumps the durable
        # version and retires all legacy tokens.
        if local_version != 0:
            raise auth_exc
    else:
        try:
            token_version = int(raw_token_version)
        except (TypeError, ValueError):
            raise auth_exc
        if token_version != local_version:
            raise auth_exc
    return local_user


def bound_local_user_query(account_id: UUID | None, email: str):
    """Resolve a human credential's account without trusting a recycled email."""
    return select(LocalUser).where(LocalUser.id == account_id, func.lower(LocalUser.email) == email.lower())


SYSTEM_ADMIN_TOKEN_VERSION_KEY = "system_admin.token_version"


class SystemAdminTokenVersionCorrupt(RuntimeError):
    """The persisted system-admin token version exists but is unreadable.

    Distinct from "absent", which is legitimately version 0. Treating corrupt
    as 0 would silently undo every revocation recorded since the first bump.
    """


def _require_non_negative_version(value: object) -> int:
    parsed = int(value)  # type: ignore[arg-type]
    if parsed < 0:
        raise ValueError(f"negative token version: {parsed}")
    return parsed


async def get_system_admin_token_version(*, db: AsyncSession | None = None) -> int:
    """Durable system-admin JWT version stored in tess_system.system_settings.

    Bug-9552: ``system_settings`` is migration 0016, so a fresh system (or
    one whose schema is behind it) cannot read it during bootstrap login.
    Missing-table errors fall back to the default version 0; any other
    error still raises.
    """
    from sqlalchemy.exc import ProgrammingError

    from shared.db.models import SystemSetting
    from shared.db.pre_migration import is_missing_table_error
    from shared.db.session import get_system_db

    provided_db = db

    async def read_version(db):
        try:
            result = await db.execute(
                select(SystemSetting.value_json).where(
                    SystemSetting.key == SYSTEM_ADMIN_TOKEN_VERSION_KEY
                )
            )
        except ProgrammingError as exc:
            if is_missing_table_error(exc) and db is not provided_db:
                await db.rollback()
                return 0  # pre-migration: no persisted version exists yet
            raise
        raw = result.scalar_one_or_none()
        if raw is None:
            return 0
        if isinstance(raw, int):
            return int(raw)
        # Bug-5534 review, adjacent security correction: a MALFORMED existing
        # value must NOT degrade to 0. A missing row or a pre-migration table is
        # legitimately version 0 above, but a corrupted stored value returning 0
        # is a silent revocation ROLLBACK — a token minted at version 0 would
        # then compare equal even though the persisted version had been bumped
        # to retire it. Unknown is not zero; fail closed.
        if isinstance(raw, dict) and "value" in raw:
            try:
                return _require_non_negative_version(raw["value"])
            except (TypeError, ValueError) as exc:
                raise SystemAdminTokenVersionCorrupt(
                    "system-admin token version is stored malformed"
                ) from exc
        try:
            return _require_non_negative_version(raw)
        except (TypeError, ValueError) as exc:
            raise SystemAdminTokenVersionCorrupt(
                "system-admin token version is stored malformed"
            ) from exc
    if db is not None:
        return await read_version(db)
    async for session in get_system_db():
        return await read_version(session)
    return 0


async def bump_system_admin_token_version(
    *, expected_version: int | None = None, expires_at: int | None = None,
) -> int:
    """Increment the system-admin version while the supplied credential is current."""
    from shared.db.session import get_system_db

    async for db in get_system_db():
        version, changed = await bump_system_admin_token_version_in_transaction(
            db, expected_version=expected_version, expires_at=expires_at,
        )
        if changed:
            await db.commit()
        else:
            await db.rollback()
        return version


async def bump_system_admin_token_version_in_transaction(
    db: AsyncSession, *, expected_version: int | None, expires_at: int | None,
) -> tuple[int, bool]:
    """Return the resulting version and whether this transaction revoked sessions."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from shared.db.models import SystemSetting

    from shared.auth.authority_fence import access_token_expired, lock_system_authority

    await lock_system_authority(db)
    current = await get_system_admin_token_version(db=db)
    if expected_version is not None and current != expected_version:
        return current, False
    if expires_at is not None and await access_token_expired(db, expires_at):
        return current, False
    new_version = current + 1
    stmt = (
        pg_insert(SystemSetting)
        .values(
            key=SYSTEM_ADMIN_TOKEN_VERSION_KEY,
            value_json=new_version,
            updated_by="logout",
        )
        .on_conflict_do_update(
            index_elements=[SystemSetting.key],
            set_={"value_json": new_version, "updated_by": "logout"},
        )
    )
    await db.execute(stmt)
    return new_version, True


async def _validate_system_admin_token_version(
    payload: dict,
    auth_exc: HTTPException,
    *, system_db: AsyncSession | None = None,
) -> None:
    try:
        local_version = (await get_system_admin_token_version(db=system_db) if system_db is not None
                         else await get_system_admin_token_version())
    except SystemAdminTokenVersionCorrupt as corrupt_exc:
        # Fail closed, and honestly. This is neither a bad token nor a transient
        # outage: the server's own revocation state is unreadable and retrying
        # will not change that. 401 would blame the caller's credentials and 503
        # would invite a retry loop, so neither tells the truth.
        logger.error(
            "System-admin token version is stored malformed — refusing every "
            "system-admin token until it is repaired (Bug-5534 review): %s",
            corrupt_exc,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Server-side authentication state is unreadable. This is "
                   "not a credential problem; it requires an administrator.",
        ) from corrupt_exc
    except Exception as lookup_exc:
        # Same defect, same file: this lookup masked an outage as a bad token
        # too. Found by enumerating the blanket handlers rather than fixing only
        # the one the live trace named.
        if _is_backend_unavailable(lookup_exc):
            logger.warning(
                "System-admin token_version lookup could not reach its store "
                "(%s: %s) — refusing as unavailable, not as an invalid token "
                "(Bug-9744)",
                type(lookup_exc).__name__, lookup_exc,
            )
            raise _session_unverifiable() from lookup_exc
        logger.warning("System-admin token_version lookup failed; rejecting token")
        raise auth_exc
    raw_token_version = payload.get("token_version")
    if raw_token_version is None:
        if local_version != 0:
            raise auth_exc
        return
    try:
        token_version = int(raw_token_version)
    except (TypeError, ValueError):
        raise auth_exc
    if token_version != local_version:
        raise auth_exc


async def require_system_admin(
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """Require a canonical human system-admin session."""
    exc_forbidden = HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="System admin access required",
    )
    if isinstance(current_user, (CurrentServiceUser, CurrentEmbedUser)):
        raise exc_forbidden
    if current_user.role != "system_admin" or current_user.tenant_id != "__system__":
        raise exc_forbidden
    return current_user


def is_canonical_human_system_admin(current_user: CurrentUser) -> bool:
    return (
        not isinstance(current_user, (CurrentServiceUser, CurrentEmbedUser))
        and current_user.role == "system_admin"
        and current_user.tenant_id == "__system__"
    )


def is_human_tenant_admin(current_user: CurrentUser) -> bool:
    return (
        not isinstance(current_user, (CurrentServiceUser, CurrentEmbedUser))
        and current_user.role == "tenant_admin"
    )


def is_human_tenant_admin_or_system_admin(current_user: CurrentUser) -> bool:
    return is_human_tenant_admin(current_user) or is_canonical_human_system_admin(
        current_user
    )


def has_privileged_platform_role(current_user: CurrentUser) -> bool:
    """Read platform authority from the validated session's grant."""
    if isinstance(current_user, CurrentServiceUser):
        # The service-token policy validates this tier against the named service.
        return current_user.role in PRIVILEGED_SIGNED_ROLES
    return isinstance(current_user, CurrentUser) and is_human_tenant_admin_or_system_admin(
        current_user
    )


async def require_tenant_admin(
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """Allow only human tenant admins or canonical human system admins."""
    if is_human_tenant_admin_or_system_admin(current_user):
        return current_user
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Tenant admin access required",
    )


def require_service_scope(scope: str):
    """Allow ONLY a typed internal service token carrying *scope*.

    Strictly narrower than :func:`require_service_scope_or_tenant_admin`: no
    human principal passes, not even a tenant or system admin. Used by internal
    service-to-service entry points that have no user-facing meaning — a human
    reaching one would be operating machinery the UI never exposes (Bug-8034
    durable advisor dispatch is the first such pair).

    ``get_current_user`` already rejects a missing or unverifiable token with
    401, so an unsigned caller never reaches this check.
    """

    async def _check(
        current_user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        if not isinstance(current_user, CurrentServiceUser):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Internal service token required",
            )
        if scope not in current_user.service_scopes:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Service token scope required",
            )
        return current_user

    return _check


def require_service_scope_or_tenant_admin(scope: str):
    """Allow a human tenant/system admin or a typed service token with scope."""

    async def _check(
        current_user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        if isinstance(current_user, CurrentServiceUser):
            if scope in current_user.service_scopes:
                return current_user
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Service token scope required",
            )
        if is_human_tenant_admin_or_system_admin(current_user):
            return current_user
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant admin access required",
        )

    return _check


def require_service_scope_or_system_admin(scope: str):
    """Allow a human system admin or a typed service token with scope."""

    async def _check(
        current_user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        if isinstance(current_user, CurrentServiceUser):
            if scope in current_user.service_scopes:
                return current_user
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Service token scope required",
            )
        if is_canonical_human_system_admin(current_user):
            return current_user
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="System admin access required",
        )

    return _check


def require_capability_or_service_scope(
    capability: str, scope: str, *, alternative_capability: str | None = None,
):
    """Allow normal capability checks or a typed service token with scope."""

    async def _check(
        current_user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        if isinstance(current_user, CurrentServiceUser):
            if scope in current_user.service_scopes:
                return current_user
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Service token scope required",
            )
        if isinstance(current_user, CurrentEmbedUser):
            if (capability not in current_user.capabilities
                    and alternative_capability not in current_user.capabilities):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Embed token does not grant '{capability}' capability",
                )
        return current_user

    _check.__wrapped_capability__ = capability
    return _check


def require_capability_or_service_scopes(
    capability: str, scopes: Collection[str],
):
    """Allow a capability check or a typed service token with any *scopes*.

    This is intentionally separate from
    :func:`require_capability_or_service_scope`: existing routes retain their
    one-scope contract, while a boundary that deliberately admits more than
    one typed internal caller can state that allowlist explicitly. The service
    principal must still carry one of the listed scopes; human and embed
    behaviour is identical to the singular dependency.
    """
    allowed_scopes = frozenset(scopes)
    if not allowed_scopes:
        raise ValueError("at least one service scope is required")

    async def _check(
        current_user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        if isinstance(current_user, CurrentServiceUser):
            if allowed_scopes.intersection(current_user.service_scopes):
                return current_user
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Service token scope required",
            )
        if isinstance(current_user, CurrentEmbedUser):
            if capability not in current_user.capabilities:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Embed token does not grant '{capability}' capability",
                )
        return current_user

    _check.__wrapped_capability__ = capability
    _check.__wrapped_service_scopes__ = allowed_scopes
    return _check


def require_service_scope_or_non_embed(scope: str):
    """Require the service scope for services. Embed sessions lack management authority."""

    async def _check(
        current_user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        if isinstance(current_user, CurrentServiceUser):
            if scope in current_user.service_scopes:
                return current_user
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Service token scope required",
            )
        if isinstance(current_user, CurrentEmbedUser):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Embed tokens cannot access management APIs",
            )
        return current_user

    return _check


def require_capability(capability: str):
    """FastAPI dependency factory that checks embed token capabilities.

    For non-embed users (regular login), all capabilities are allowed.
    For embed users, the capability must be in the token's capabilities list.
    """
    async def _check(
        current_user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        if isinstance(current_user, CurrentEmbedUser):
            if capability not in current_user.capabilities:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Embed token does not grant '{capability}' capability",
                )
        return current_user
    _check.__wrapped_capability__ = capability
    return _check


def enforce_embed_project_scope(current_user: CurrentUser, project_id: str | UUID) -> None:
    """Block embed users whose project_ids claim excludes this project."""
    if isinstance(current_user, CurrentEmbedUser):
        if current_user.project_ids is not None:
            if str(project_id).lower() not in [p.lower() for p in current_user.project_ids]:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Embed token does not grant access to this project",
                )



def enforce_model_scope(
    current_user: CurrentUser, model_id: str, *, project_id: str | None = None,
) -> None:
    """Enforce an embed token's model (and, when given, project) scope.

    F-021-02 / Bug-7992: a project-scoped embed token
    (``project_ids=[P1], model_ids=null``) must NOT be able to read another
    project's model metadata. Checking only ``model_ids`` is a no-op when that
    claim is null — so on the generic model-service viewer routes the token's
    ``project_ids`` went unenforced and the token could cross its project scope.

    ``project_id`` is a keyword argument that the model-service metadata routes
    now always supply (they carry it in the path), so the project half of the
    scope is enforced there too. The query-router callers omit it because they
    immediately funnel through ``ensure_project_model_access`` /
    ``load_authorized_model``, which already enforces the token's ``project_ids``
    against the model's resolved project — passing it here as well would be
    redundant, not a gap. Non-embed users are never restricted by this helper;
    their access is decided by RBAC bindings.
    """
    if not isinstance(current_user, CurrentEmbedUser):
        return
    if project_id is not None and current_user.project_ids is not None:
        if str(project_id).lower() not in current_user.project_ids:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Project not in embed token scope",
            )
    if current_user.model_ids is not None:
        if str(model_id).lower() not in current_user.model_ids:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Model not in embed token scope",
            )


def enforce_kpi_model_scope(current_user: CurrentUser, model_id: UUID | str) -> None:
    """Require the signed KPI grant to name the model at service ingress."""
    if (
        isinstance(current_user, CurrentServiceUser)
        and current_user.kpi_model_id is not None
        and str(current_user.kpi_model_id) != str(model_id).lower()
    ):
        raise HTTPException(status_code=403, detail="Model not in KPI service scope")


async def forbid_embed_user(
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """Refuse embed sessions because they carry no delegated management capability."""
    if isinstance(current_user, CurrentEmbedUser):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Embed tokens cannot access management APIs",
        )
    return current_user


async def require_human_user(
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """Require an interactive human session; reject non-human token types.

    Generic authenticated *read* routes that back human-facing UI surfaces
    (the project tree, the tenant badge, edition/licensing metadata) only
    required ``get_current_user``/``forbid_embed_user``. Both admit typed
    ``CurrentServiceUser`` principals, so a leaked or misused scoped service
    token (e.g. the KPI-evaluate or pocket-refresh token) could enumerate
    projects, tenant info, and licensing metadata it has no business scope for
    (AUTH-RR-05 / Bug-7776).

    Internal service principals are strictly scope-based (see
    ``shared/auth/service_principal.py``) and never legitimately call these
    human discovery endpoints — they use their own scoped routes. This
    dependency therefore fails closed for both service and embed tokens, and
    admits only regular human sessions (including tenant/system admins).
    """
    if isinstance(current_user, (CurrentServiceUser, CurrentEmbedUser)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This endpoint is available to interactive users only",
        )
    return current_user


async def forbid_service_user(
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """Reject typed service principals while still admitting embed sessions.

    For human-facing read routes that legitimately serve embed dashboards
    (e.g. the scoped project list) but must NOT be reachable by internal
    scoped service tokens (AUTH-RR-05 / Bug-7776). Embed tokens carry their
    own project/model scope enforcement in the handler; service principals
    have no business enumerating this human discovery surface.
    """
    if isinstance(current_user, CurrentServiceUser):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Service tokens cannot access this endpoint",
        )
    return current_user
