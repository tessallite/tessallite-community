"""
Auth routes: system admin login, tenant login, user CRUD.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from datetime import datetime, timedelta, timezone
from time import time
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response, status
from jose import JWTError
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError
from starlette.responses import JSONResponse

logger = logging.getLogger(__name__)

from shared.task_admission import TaskAdmission
from shared.audit.logger import audit, audit_required
from shared.audit.system import system_audit
from shared.auth.backend import UserIdentity
from shared.auth import authority_fence, browser_logout
from shared.auth.cookie import (
    clear_auth_cookies, login_response, mark_legacy_logout_pending, new_browser_csrf, omit_access_token_in_body,
)
from shared.auth.credential import select_credential
from shared.auth.lockout import (
    SYSTEM_SCOPE,
    AccountLocked,
    assert_not_locked,
    clear_login_failures,
    record_login_failure,
    record_login_success,
    serialize_discovery,
)
from shared.auth.identity import (
    canonical_email,
    canonical_user_identity,
    user_identity_matches,
)
from shared.auth.pat import is_pat_scheme
from shared.auth.middleware import bound_local_user_query
from shared.auth.password_limits import BCRYPT_MAX_PASSWORD_BYTES, exceeds_bcrypt_limit
from shared.auth.pat_session import PAT_ACCESS_REVISION_HEADER, PatAccess
from shared.auth.roles import TENANT_ADMIN_ROLE
from shared.config.bootstrap import system_snapshot_get
from shared.config.settings import get_settings
from shared.webhooks.dispatcher import emit_webhook_logged as emit_webhook
from shared.db.models import LocalUser, PersonalAccessToken, SystemTenant, UserAccessBinding
from shared.db.session import (
    TenantDisabledError, get_system_db, get_tenant_maintenance_db, get_tenant_db, login_account_db, require_active_tenant,
)
from shared.db.tenant_readiness import TenantReadinessError
from shared.metrics import RATE_LIMIT_REJECTIONS
from shared.middleware.rate_limiter import audit_client_address
from shared.middleware.internal_bypass import (
    FAILED_PASSWORD_ATTEMPT_HEADER,
    INTERNAL_BYPASS_HEADER,
    is_internal_request_header,
)
from src.licensing_guard import enforce_create_cap, require_login_license
from shared.schemas.pydantic_models import (
    LoginRequest,
    SystemLoginRequest,
    UserCreate,
    UserPasswordReset,
    UserResponse,
    UserUpdate,
)
from shared.schemas.domains.auth import AssignablePersona
from src.api._user_personas import assignable_personas, replace_user_personas
from src.auth.chain import get_auth_chain
from src.auth.claim_bounds import bound_login_claims
from src.auth.jit import (
    AdmissionRefusal,
    authenticated_account_matches,
    external_identity_admitted,
    is_external_identity,
    jit_adopt_user,
    require_external_identity_admitted,
    require_external_session_account,
)
from src.auth.tenant_admin_guard import (
    _UNSET as _UNSET_UPDATE,
    applying_change_orphans_tenant,
)
from src.auth.local_backend import (
    _LOGIN_DUMMY_HASH as _DISCOVER_DUMMY_HASH,
    RECOVERY_PASSWORD_PREFIX,
    authenticate_system_admin,
    create_access_token,
    decode_access_token,
    hash_password,
    recovery_deadline,
    verify_password,
)
from src.auth import ntlm_password
from src.auth.directory_account import DirectoryAccountDisabled, DirectoryBindingRequired
from src.auth.pat import (
    pat_admitted_for_issuance,
    pat_identity,
    require_directory_account,
    resolve_directory_access,
    resolve_pat_access,
)
from src.auth.token_version import bump_local_user_token_version
from src.auth.middleware import (
    CurrentUser,
    bump_system_admin_token_version_in_transaction,
    get_system_admin_token_version,
    is_canonical_human_system_admin,
    require_human_user,
    require_system_admin,
    require_tenant_admin,
)

router = APIRouter(prefix="/auth", tags=["auth"])
internal_router = APIRouter(prefix="/internal/auth")


def _validate_password_length(password: str) -> None:
    """Bug-7326: reject passwords that exceed bcrypt's 72-byte input limit.

    Raises HTTPException(400) so the user gets a clear validation error
    instead of the opaque 500 that bcrypt raises on overlong input. Called
    at every user-create and password-reset entry point.
    """
    if exceeds_bcrypt_limit(password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Password is too long. The maximum supported length is "
                f"{BCRYPT_MAX_PASSWORD_BYTES} bytes (UTF-8 encoded). Please choose a shorter password."
            ),
        )


# Discovery audit and timing padding share one per-replica bound. Only committed
# tenant audit rows survive restart. Keep both paths nonblocking even at capacity.
# BACKGROUND_TASK_MAX_ENTRIES includes reservations and running tasks.
_DISCOVER_AUDIT_TASKS: set[asyncio.Task] = set()
_task_admission = TaskAdmission(_DISCOVER_AUDIT_TASKS)


async def _audit_discover_login(
    *,
    tenant_slug: str,
    action: str,
    severity: str,
    actor_id,
    actor_email: str | None,
    ip_address: str | None,
    detail: dict,
) -> None:
    """Write a discovery-login audit event in its own DB session (Bug-6304).

    Runs fire-and-forget so the ``/login/discover`` response latency does NOT
    depend on whether the email resolved to a tenant. Awaiting a tenant-DB
    write + commit on the matched-but-wrong-password path — while the
    unknown-email path does not — would reintroduce the cross-tenant user
    enumeration timing oracle F-021-07 was built to close. Errors are swallowed;
    the audit is best-effort on this path.
    """
    try:
        async for db in get_tenant_db(tenant_slug):
            await audit(
                db, action=action, severity=severity,
                actor_id=actor_id, actor_email=actor_email,
                ip_address=ip_address, detail=detail,
            )
            await db.commit()
    except Exception:  # noqa: BLE001 — audit must never break or slow the auth response
        logger.warning(
            "login_discover audit write failed (tenant=%s action=%s)",
            tenant_slug, action, exc_info=True,
        )


def _schedule_discover_audit(**kwargs) -> None:
    """Schedule a discovery-login audit write without blocking the response."""
    _task_admission.try_start(
        _audit_discover_login(**kwargs),
        on_full="Discovery audit capacity reached",
    )


async def _noop_audit_task() -> None:
    """Bug-6813: a no-op coroutine that mirrors the cost of scheduling a real
    audit task. Scheduled on the unknown-email discovery-login path so the
    task-creation overhead is symmetric with the known-email failure path,
    eliminating the residual timing side-channel."""
    pass


def _schedule_noop_audit() -> None:
    """Bug-6813: schedule the no-op audit task (same bookkeeping as the real one)."""
    _task_admission.try_start(
        _noop_audit_task(),
        on_full="Discovery audit capacity reached",
    )


def _jwt_max_age_seconds() -> int:
    return int(system_snapshot_get("auth.jwt_expire_minutes")) * 60


def _is_system_admin(user: CurrentUser) -> bool:
    return is_canonical_human_system_admin(user)


def _profile_tenant_id(current_user: CurrentUser) -> str:
    if _is_system_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The system administrator has no tenant user profile.",
        )
    return current_user.tenant_id


def _resolve_target_tenant_id(current_user: CurrentUser, tenant_id: str | None) -> str:
    if _is_system_admin(current_user):
        if not tenant_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="tenant_id is required for system admin user management",
            )
        return tenant_id

    if tenant_id and tenant_id != current_user.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot manage users for another tenant",
        )
    return current_user.tenant_id


_DISCOVER_TENANT_CAP = 32


def _password_refusal(request: Request) -> HTTPException:
    # The public address quota observes the refusal even when no tenant
    # account could be checked. Only completed rejections affect that account.
    request.state.failed_password_attempt = True
    headers = None
    if is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER)):
        headers = {FAILED_PASSWORD_ATTEMPT_HEADER: "true"}
    return HTTPException(status_code=401, detail="Invalid credentials", headers=headers)


@asynccontextmanager
async def _account_login(scope: str, email: str):
    async with login_account_db() as db:
        await assert_not_locked(db, scope, email, serialize=True)
        yield db


@router.post("/system/login", dependencies=[Depends(require_login_license)])
async def system_login(body: SystemLoginRequest, request: Request) -> Response:
    """
    Authenticate as system admin using infrastructure-level credentials.
    Sets an httpOnly JWT cookie and returns role in the body.
    """
    client_ip = audit_client_address(request)
    async with _account_login(SYSTEM_SCOPE, body.email) as sys_db:
        if not authenticate_system_admin(body.email, body.password):
            request.state.failed_password_attempt = True
            await record_login_failure(sys_db, SYSTEM_SCOPE, body.email)
            # Bug-9323: emit a system_audit event on failed system-admin login
            # so operators can detect brute-force attempts. The event is written
            # before the 401 so it persists even though the response is an error.
            await system_audit(
                sys_db,
                action="auth.system_login_failure",
                severity="critical",
                actor_email=canonical_email(body.email),
                ip_address=client_ip,
            )
            await sys_db.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid system admin credentials",
            )
        await record_login_success(sys_db, SYSTEM_SCOPE, body.email)
        await system_audit(
            sys_db,
            action="auth.system_login_success",
            severity="warn",
            actor_email=canonical_email(body.email),
            ip_address=client_ip,
        )
        await sys_db.commit()
    token_version = await get_system_admin_token_version()
    csrf = new_browser_csrf() if omit_access_token_in_body(request) else None
    token = create_access_token(
        browser_session_id=browser_logout.session_id(csrf), cookie_auth=True,
        sub=canonical_email(body.email), tenant_id="__system__", role="system_admin",
        token_version=token_version,
        roles=["system_admin", "modeler"],
    )
    return await login_response(
        token=token, role="system_admin", tenant_id=None,
        max_age_seconds=_jwt_max_age_seconds(),
        request=request, csrf_token=csrf,
    )


@router.post("/login", dependencies=[Depends(require_login_license)])
async def login(body: LoginRequest, request: Request) -> Response:
    """
    Authenticate with email + password via the configured auth backend chain.
    tenant_id must be provided in the request body so we know which DB to query.
    Sets an httpOnly JWT cookie and returns role in the body.
    """
    if omit_access_token_in_body(request) and is_pat_scheme(body.password):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    client_ip = audit_client_address(request)
    try:
        # Resolve tenant readiness first, then hold the account lock before
        # checking out the verifier's tenant connection.
        async with asynccontextmanager(get_tenant_db)(body.tenant_id) as db:
            async with _account_login(body.tenant_id, body.email) as sys_db:
                await db.connection()
                outcome = await get_auth_chain().authenticate_outcome(
                    tenant_id=body.tenant_id, email=body.email, password=body.password,
                    tenant_session=db, continue_on_error=True,
                )
                identity = outcome.identity
                if outcome.status == "rejected":
                    await record_login_failure(sys_db, body.tenant_id, body.email)
                elif outcome.authenticated:
                    await record_login_success(sys_db, body.tenant_id, body.email)
                    await sys_db.commit()
            if identity is None:
                reason = "invalid_credentials"
                if outcome.backend_error:
                    reason = "directory_unavailable" if outcome.backend_name == "ldap" else "backend_unavailable"
                # A failed backend may have left this transaction unusable.
                await db.rollback()
                await audit(
                    db, action="auth.login_failure", severity="critical",
                    actor_email=body.email, ip_address=client_ip,
                    detail={"reason": reason},
                )
                await db.commit()
                raise _password_refusal(request)
        csrf = _tenant_login_csrf(request, identity)
        async with asynccontextmanager(get_tenant_db)(body.tenant_id) as db:
            claims = identity.raw_claims or {}
            if identity.source_backend == "pat":
                local_user = await _discovered_local_user(db, identity)
                if local_user is None:
                    raise HTTPException(status_code=401, detail="Invalid credentials")
            else:
                await require_external_identity_admitted(db, identity)
                if is_external_identity(identity):
                    claims = await bound_login_claims(db, identity)
                local_user, _ = await jit_adopt_user(db, identity, body.tenant_id, token_claims=claims)
            token, role, max_age_seconds = await _mint_tenant_session(
                db, tenant_id=body.tenant_id, user=local_user, identity=identity,
                claims=claims, csrf=csrf,
                excel=request.headers.get("x-tessallite-client") == "excel",
            )
            await audit(
                db, action="auth.login_success", severity="info",
                actor_id=getattr(local_user, "id", None),
                actor_email=local_user.email, ip_address=client_ip,
                detail={"backend": identity.source_backend, "role": role},
            )
            await db.commit()
        return await login_response(
            token=token, role=role, tenant_id=body.tenant_id,
            max_age_seconds=max_age_seconds,
            request=request, csrf_token=csrf,
        )
    except TenantReadinessError as exc:
        logger.warning(
            "login refused: workspace %r is unavailable (%s)",
            body.tenant_id, exc.detail.get("cause") if isinstance(exc.detail, dict) else "unavailable",
        )
        await asyncio.to_thread(verify_password, body.password, _DISCOVER_DUMMY_HASH)
        raise _password_refusal(request) from None
    except AccountLocked:
        await asyncio.to_thread(verify_password, body.password, _DISCOVER_DUMMY_HASH)
        RATE_LIMIT_REJECTIONS.inc()
        raise _password_refusal(request) from None
    except TenantDisabledError:
        logger.warning("login refused: workspace %r is disabled", body.tenant_id)
        await asyncio.to_thread(verify_password, body.password, _DISCOVER_DUMMY_HASH)
        raise _password_refusal(request) from None
    except HTTPException:
        raise
    except ValueError:
        # Unknown tenant slugs surface as ValueError from get_tenant_db; the
        # public answer is the same refusal as a wrong password. LOG the cause
        # for the operator — a ValueError raised deeper in the flow (e.g. JIT
        # adoption) is an operator-actionable defect, not a credential problem.
        logger.exception(
            "login failed with ValueError (tenant=%s, email=%s) — mapped to 401",
            body.tenant_id, body.email,
        )
        await asyncio.to_thread(verify_password, body.password, _DISCOVER_DUMMY_HASH)
        raise _password_refusal(request)


class UnknownTenantHint(Exception):
    """The sign-in named a tenant that does not exist or is inactive."""


async def scan_tenants(
    email, hint, check, *, label: str, unknown_hint_searches_all: bool = False,
    password_attempt: Request | None = None, checked_tenant: str | None = None,
    preferred_tenant: str | None = None,
):
    """The tenants that admit one sign-in, the one owner of the cross-tenant
    search (password discovery and XMLA Windows sign-in, review C-6).

    *check(slug, tenant_db)* answers ``("match", value)``, ``("rejected",
    None)`` (the credential check ran and refused), ``("skip", None)`` or
    ``("error", None)``; an exception counts as an error. Tenants are searched
    in slug order, capped at ``_DISCOVER_TENANT_CAP`` without a hint. A hint
    narrows the search; one naming no tenant raises ``UnknownTenantHint``
    unless *unknown_hint_searches_all*. When no tenant matched and one could
    not be read the answer is unknown: 503. A scan for a password sign-in
    records completed rejections when no single tenant admits the sign-in,
    including when another tenant could not be read.
    A legacy XMLA Basic catalogue tries its possible tenant first, then
    falls back to the remaining candidates if its credential is rejected.
    """
    email = canonical_email(email)
    async with asynccontextmanager(get_system_db)() as sys_db:
        result = await sys_db.execute(
            select(SystemTenant)
            .where(SystemTenant.is_active == True)  # noqa: E712
            .order_by(SystemTenant.slug)
        )
        tenants = result.scalars().all()

    tenant_hint = (hint or "").strip().lower()
    if tenant_hint == "_discover":
        # JDBC/BI discover clients send tenant_id=_discover as a sentinel, not a slug.
        tenant_hint = ""
    if tenant_hint:
        hinted = [t for t in tenants if t.slug.lower() == tenant_hint]
        if not hinted and not unknown_hint_searches_all:
            raise UnknownTenantHint(tenant_hint)
        if hinted:
            tenants = hinted
        else:
            tenant_hint = ""
    discovery_capped = len(tenants) > _DISCOVER_TENANT_CAP and not tenant_hint
    if discovery_capped:
        cap_error = HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"tenant_id is required when more than {_DISCOVER_TENANT_CAP} tenants exist",
        )
        tenants = [tenant for tenant in tenants if tenant.slug == preferred_tenant]
        if not tenants:
            raise cap_error
    elif preferred_tenant:
        tenants = sorted(tenants, key=lambda tenant: tenant.slug != preferred_tenant)

    matches: list[tuple[str, object]] = []
    evaluation_failed = False
    # A tenant that completed a credential check and REJECTED it, as opposed
    # to one that could not be read: only the first kind may advance failure
    # accounting (Bug-11227).
    rejected_tenants: list[str] = []
    locked: AccountLocked | None = None
    async with AsyncExitStack() as stack:
        sys_db = await stack.enter_async_context(login_account_db()) if password_attempt is not None else None
        if sys_db is not None and len(tenants) > 1:
            await serialize_discovery(sys_db, email)
        for tenant in tenants:
            if tenant.slug == checked_tenant:
                continue
            try:
                # Keep each checked account locked through the batch outcome.
                if sys_db is not None:
                    await assert_not_locked(sys_db, tenant.slug, email, serialize=True)
                async with asynccontextmanager(get_tenant_db)(tenant.slug) as db:
                    kind, value = await check(tenant.slug, db)
                    if kind == "rejected":
                        rejected_tenants.append(tenant.slug)
                    elif kind == "match":
                        matches.append((tenant.slug, value))
                        if tenant.slug == preferred_tenant:
                            break
                    elif kind == "error":
                        evaluation_failed = True
            except AccountLocked as exc:
                if tenant_hint or tenant.slug == preferred_tenant:
                    raise
                # A locked account in one tenant leaves other quotas available.
                locked = exc
            except TenantDisabledError:
                if tenant_hint:
                    raise UnknownTenantHint(tenant_hint) from None
                continue
            except TenantReadinessError as exc:
                if tenant_hint or tenant.slug == preferred_tenant:
                    raise
                evaluation_failed = True
                logger.warning("%s: tenant %r is not ready during auth lookup: %s", label, tenant.slug, exc)
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001 — tenants are independent
                evaluation_failed = True
                logger.warning(
                    "%s: tenant %r raised %s during auth lookup: %s",
                    label, tenant.slug, type(exc).__name__, exc,
                )
        if sys_db is not None:
            if len(matches) == 1:
                await record_login_success(sys_db, matches[0][0], email)
                await sys_db.commit()
            elif rejected_tenants:
                # Windows negotiation shares this scan and charges only a
                # completed password proof. Public login also charges refusals
                # that occurred before an account could be checked.
                password_attempt.state.failed_password_attempt = True
                for slug in rejected_tenants:
                    await record_login_failure(sys_db, slug, email, commit=False)
                await sys_db.commit()
    if evaluation_failed and not matches:
        logger.warning(
            "%s: user not found in any readable tenant and one or more tenants "
            "could not be evaluated; answering unavailable", label,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service unavailable",
        )
    if not matches and not rejected_tenants and locked is not None:
        raise locked
    if discovery_capped and not matches:
        raise cap_error
    return matches


@router.post("/login/discover", dependencies=[Depends(require_login_license)])
async def login_discover(
    body: LoginRequest, request: Request, checked_tenant: str | None = None,
    preferred_tenant: str | None = None,
) -> Response:
    """Authenticate in the named workspace or require one unambiguous match."""
    if omit_access_token_in_body(request) and is_pat_scheme(body.password):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    client_ip = audit_client_address(request)

    email = canonical_email(body.email)
    chain = get_auth_chain()
    # One answer per deployment-wide backend for the whole scan: a directory
    # sees this password once, however many tenants are searched.
    deployment_results: dict = {}

    refusals = DiscoveryRefusals()

    password_checked = False

    async def ensure_password_work() -> None:
        if not password_checked:
            await asyncio.to_thread(verify_password, body.password, _DISCOVER_DUMMY_HASH)

    async def check(slug: str, db) -> tuple[str, UserIdentity | None]:
        nonlocal password_checked
        outcome = await chain.authenticate_outcome(
            tenant_id=slug, email=email, password=body.password, tenant_session=db,
            continue_on_error=False, deployment_results=deployment_results,
        )
        password_checked |= outcome.password_checked
        if outcome.backend_error:
            logger.warning(
                "login_discover: tenant %r backend %r raised %s during auth lookup",
                slug, outcome.backend_name,
                type(outcome.error).__name__ if outcome.error else "error",
            )
            return "error", None
        if not outcome.authenticated or outcome.identity is None:
            return "rejected", None
        if not refusals.admit(slug, await identity_admitted(db, outcome.identity)):
            return "skip", None
        return "match", outcome.identity

    from_gateway = is_internal_request_header(request.headers.get(INTERNAL_BYPASS_HEADER))
    try:
        matches = await scan_tenants(
            body.email, body.tenant_id, check, label="login_discover",
            password_attempt=request,
            checked_tenant=checked_tenant if from_gateway else None,
            preferred_tenant=preferred_tenant if from_gateway else None,
        )
    except (UnknownTenantHint, AccountLocked) as exc:
        await ensure_password_work()
        if isinstance(exc, AccountLocked):
            # The public answer hides the lock; operators still see the rejection.
            RATE_LIMIT_REJECTIONS.inc()
        raise _password_refusal(request) from None
    except HTTPException as exc:
        if exc.status_code != status.HTTP_503_SERVICE_UNAVAILABLE:
            raise
        logger.warning("login_discover refused: workspace evaluation unavailable (%s)", exc.detail)
        await ensure_password_work()
        raise _password_refusal(request) from None

    if not matches:
        await ensure_password_work()
        refusals.schedule(client_ip)
        logger.warning(
            "login_discover: failed attempt for email=%r from ip=%s (no tenant match)",
            (body.email or "").strip().lower(), client_ip,
        )
        raise _password_refusal(request)

    if len(matches) != 1:
        # Bug-7319: when the request body carries a non-empty tenant_id
        # hint, use it to disambiguate instead of failing closed.  The
        # hint is trusted only for *selection* among already-authenticated
        # matches -- it cannot bypass authentication.
        tenant_hint = (body.tenant_id or "").strip().lower()
        hinted_match = None
        if tenant_hint:
            for slug, identity in matches:
                if slug.lower() == tenant_hint:
                    hinted_match = (slug, identity)
                    break
        if hinted_match is not None:
            logger.info(
                "login_discover: credential pair matched multiple tenants "
                "(%s); resolved via tenant_id hint %r",
                ", ".join(slug for slug, _ in matches),
                tenant_hint,
            )
            matches = [hinted_match]
        else:
            logger.warning(
                "login_discover: credential pair matched multiple admitted "
                "tenants; failing closed (%s)",
                ", ".join(slug for slug, _identity in matches),
            )
            raise _password_refusal(request)

    matched_slug, matched_identity = matches[0]

    await ensure_password_work()
    return await issue_discovered_login(
        request,
        slug=matched_slug,
        identity=matched_identity,
        lockout_email=None,
        client_ip=client_ip,
        audit_detail={"via": "discover"},
    )


def _tenant_login_csrf(request: Request, identity: UserIdentity) -> str | None:
    if not omit_access_token_in_body(request):
        return None
    if identity.source_backend == "pat":
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return new_browser_csrf()


class DiscoveryRefusals:
    """Keep authenticated inactive candidates only until tenant selection ends."""

    def __init__(self):
        self.inactive: dict[str, AdmissionRefusal] = {}

    def admit(self, slug: str, decision: bool | AdmissionRefusal) -> bool:
        if isinstance(decision, AdmissionRefusal) and decision.reason == "account_inactive":
            self.inactive[slug] = decision
        return bool(decision)

    def schedule(self, client_ip: str | None) -> None:
        if not self.inactive:
            _schedule_noop_audit()
        for slug, refusal in self.inactive.items():
            _schedule_discover_audit(tenant_slug=slug, ip_address=client_ip, **refusal.audit_fields())


async def identity_admitted(db, identity: UserIdentity) -> bool | AdmissionRefusal:
    """Whether *identity* may sign in to the tenant behind *db*.

    An external identity (LDAP, IdP) goes through the JIT admission rules; a
    local or token identity must match its active ``local_users`` row.
    """
    if is_external_identity(identity):
        return await external_identity_admitted(db, identity)
    return await _discovered_local_user(db, identity) is not None


async def _discovered_local_user(db, identity: UserIdentity) -> LocalUser | None:
    user = (
        await db.execute(
            select(LocalUser).where(
                func.lower(LocalUser.email) == identity.email.strip().lower(),
                LocalUser.is_active == True,  # noqa: E712
            )
        )
    ).scalar_one_or_none()
    return user if authenticated_account_matches(identity, user) else None


async def _mint_tenant_session(
    db: AsyncSession, *, tenant_id: str, user: LocalUser, identity: UserIdentity,
    claims: dict, csrf: str | None, excel: bool = False,
) -> tuple[str, str, int]:
    deadline = None
    if (
        is_external_identity(identity)
        or identity.pat_id is not None
        or identity.recovery_token_version is not None
        or identity.local_password_token_version is not None
    ):
        # Keep the verified account bound through the caller's success audit
        # and commit, including when discovery uses a new tenant session.
        account_id = user.id
        email = identity.email.strip().lower()
        system = await authority_fence.acquire_authority_fence(
            db, tenant_id=tenant_id, exclusive=False, accounts=[email],
        )
        await require_active_tenant(tenant_id, db=system)
        user = (await db.execute(
            bound_local_user_query(account_id, email).execution_options(populate_existing=True)
        )).scalar_one_or_none()
        if is_external_identity(identity):
            await require_external_session_account(db, identity, account_id, user)
        elif user is None or not user.is_active or not authenticated_account_matches(identity, user):
            raise HTTPException(status_code=401, detail="Invalid credentials")
    if identity.recovery_token_version is not None:
        expiry = recovery_deadline(user)
        if expiry is None or user.token_version != identity.recovery_token_version:
            raise HTTPException(status_code=401, detail="Invalid credentials")
        deadline = int(expiry.timestamp())
    # A password proof admits only the credential version it was checked
    # against; a password replaced since then refuses the pending sign-in.
    if identity.local_password_token_version is not None and (
        user.auth_source != "local" or user.token_version != identity.local_password_token_version
    ):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    max_age_seconds = _jwt_max_age_seconds()
    if deadline is not None:
        max_age_seconds = min(max_age_seconds, deadline - int(time()))
        if max_age_seconds <= 0:
            raise HTTPException(status_code=401, detail="Invalid credentials")
    pat_access = None
    if "role" in claims and not is_external_identity(identity):
        claims = {**claims, "role": user.role}
    if identity.source_backend == "pat":
        pat_access = await resolve_pat_access(db, user, tenant_id)
        if user.auth_source != "local":
            claims = pat_access.claims
    # A live directory read can outlast the presented PAT. Lock and recheck
    # its row immediately before signing the session.
    if not await pat_admitted_for_issuance(db, identity, user.id):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    # Recovery credentials retain their own deadline and cannot start a renewal chain.
    excel_deadline = None
    if excel and deadline is None:
        lifetime = get_settings().EXCEL_SESSION_HOURS * 3600
        excel_deadline = int(time()) + lifetime
        max_age_seconds = min(max_age_seconds, lifetime)
    role = pat_access.role if pat_access is not None else user.role
    token = create_access_token(
        browser_session_id=browser_logout.session_id(csrf),
        cookie_auth=not excel and identity.source_backend != "pat",
        excel_deadline=excel_deadline,
        excel_pat_id=identity.pat_id,
        sub=user.email,
        account_id=user.id,
        tenant_id=tenant_id,
        role=role,
        groups=pat_access.groups if pat_access is not None else identity.groups or [],
        claims=claims,
        token_version=getattr(user, "token_version", 0),
        session_deadline=deadline,
        roles=[role],
        pat_access_revision=pat_access.revision() if pat_access is not None else None,
        pat_account_role=user.role if pat_access is not None else None,
    )
    return token, role, max_age_seconds


async def issue_discovered_login(
    request: Request,
    *,
    slug: str,
    identity: UserIdentity,
    lockout_email: str | None,
    client_ip: str | None,
    audit_detail: dict,
) -> Response:
    """Mint the session for an identity already authenticated and matched to
    one tenant: claim bounding, admission and JIT adoption, the success
    audit and the cookie response.

    Password and NTLM discovery settle lockout while holding their original
    account locks. Kerberos applies the account check here.
    """
    csrf = _tenant_login_csrf(request, identity)
    token_claims: dict = {}

    async with asynccontextmanager(get_tenant_db)(slug) as db:
        if is_external_identity(identity):
            # Validate before JIT commits any account or grant changes.
            token_claims = await bound_login_claims(db, identity)
            await require_external_identity_admitted(db, identity)
            user, _ = await jit_adopt_user(db, identity, slug, token_claims=token_claims)
        else:
            user = await _discovered_local_user(db, identity)
            if user is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid credentials",
                )
            if identity.source_backend != "pat":
                token_claims = await bound_login_claims(db, identity)

    if lockout_email is not None:
        async with _account_login(slug, lockout_email) as sys_db:
            await record_login_success(sys_db, slug, lockout_email)
            await sys_db.commit()

    async with asynccontextmanager(get_tenant_db)(slug) as db:
        token, role, max_age_seconds = await _mint_tenant_session(
            db, tenant_id=slug, user=user, identity=identity, claims=token_claims, csrf=csrf,
        )
        await audit_required(
            db, action="auth.login_success", severity="info",
            actor_id=getattr(user, "id", None),
            actor_email=user.email, ip_address=client_ip,
            detail={"role": role, **audit_detail},
        )
        await db.commit()

    return await login_response(
        token=token, role=role, tenant_id=slug,
        max_age_seconds=max_age_seconds,
        request=request, csrf_token=csrf,
    )


async def _revoke_browser_session(sid: UUID, client_ip: str | None) -> None:
    tenant_id = await browser_logout.session_tenant(sid)
    if tenant_id is None:
        return
    if tenant_id != "__system__":
        try:
            await browser_logout.promote_tenant_session(sid, tenant_id, maintenance=True)
            async with aclosing(get_tenant_maintenance_db(tenant_id)) as sessions:
                db = await anext(sessions)
                ended = await browser_logout.end_session(db, sid, tenant=True)
                if ended is not None:
                    await audit_required(
                        db, action="auth.logout", severity="warn",
                        actor_email=ended.subject, ip_address=client_ip,
                    )
                    await db.commit()
        except (TenantReadinessError, ValueError, DBAPIError):
            # Missing tenants and unavailable tenant storage share this path.
            # Only a committed deletion makes revocation redundant.
            if not await browser_logout.retire_deleted_tenant_locator(sid, tenant_id):
                raise
        return
    async for db in get_system_db():
        ended = await browser_logout.end_session(db, sid, tenant=False)
        if ended is not None:
            await system_audit(
                db, action="auth.logout", severity="warn", actor_email=ended.subject,
                ip_address=client_ip,
            )
        await db.commit()


def _legacy_browser_logout_status() -> Response:
    deadline = system_snapshot_get("auth.legacy_browser_logout_deadline")
    headers = {"Cache-Control": "no-store"}
    if deadline:
        remaining = deadline - int(time())
        if remaining <= 0:
            response = Response(status_code=204, headers=headers)
            mark_legacy_logout_pending(response, pending=False)
            return response
        headers["Retry-After"] = str(remaining)
    return JSONResponse({"status": "pending"}, status_code=202, headers=headers)


@router.post("/logout/session")
async def logout_session(
    request: Request, revoke: bool = False, proof: str | None = Body(None, embed=True),
    legacy_status: bool = False,
) -> Response:
    """Revoke the browser sign-in selected by its original CSRF secret."""
    if legacy_status:
        return _legacy_browser_logout_status()
    proof = proof if revoke and proof else request.headers.get("x-csrf-token")
    if not proof:
        raise HTTPException(status_code=401, detail="Previous session could not be verified")
    if not revoke:
        # An already loaded SPA can finish its previous two-request flow.
        return JSONResponse({"proof": proof}, headers={"Cache-Control": "no-store"})

    sid = browser_logout.session_id(proof)
    if sid is not None:
        await _revoke_browser_session(sid, audit_client_address(request))
        response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    elif proof.startswith("b1."):
        raise HTTPException(status_code=401, detail="Previous session could not be verified")
    else:
        response = _legacy_browser_logout_status()
        if response.status_code == 202:
            # A pre-upgrade page may still be loaded. Leave its replacement a
            # status marker without retaining any old proof or credential.
            mark_legacy_logout_pending(response, pending=True)
    clear_auth_cookies(response, proof)
    return response


async def _revoke_logout_payload(payload: dict, client_ip: str | None = None) -> None:
    if "browser_session_id" in payload:
        await _revoke_browser_session(UUID(payload["browser_session_id"]), client_ip)
        return
    tenant_id = payload.get("tenant_id")
    sub = payload.get("sub")
    if payload.get("aud") == "embed":
        jti = payload.get("jti")
        if jti and tenant_id:
            from shared.auth.embed_revocation import revoke_embed_token

            if payload.get("exp") is None:
                raise HTTPException(status_code=401, detail="Embed session expiry is missing")
            await revoke_embed_token(
                jti=UUID(str(jti)), tenant_id=str(tenant_id), revoked_by=str(sub or "embed"),
                expires_at=datetime.fromtimestamp(payload["exp"], tz=timezone.utc),
            )
        return

    # A bearer/API token has no browser session to end. Signing out of one
    # client waits for that token to expire; it must not revoke the account's
    # other sessions (constitution 3.8). "Sign out everywhere" is explicit.
    return


@router.post("/logout")
async def logout(request: Request, confirm_session: bool = False) -> Response:
    """End the current browser session or revoke an embed token.

    A browser session ends its own row and refresh chain only; Excel, Power BI
    and other token sessions stay connected. A bearer/API token is left to
    expire (constitution 3.8). Use ``/auth/logout/all`` to end every session.

    Browser retries can require a verifiable credential so an anonymous
    cookie clear cannot acknowledge a potentially still-running logout.
    """
    credential = select_credential(request)
    payload = None
    if credential.token:
        try:
            decoded = decode_access_token(credential.token)
            if credential.admits_cookie_payload(decoded):
                payload = decoded
        except JWTError:
            pass
    if payload:
        await _revoke_logout_payload(payload, audit_client_address(request))
    elif confirm_session:
        raise HTTPException(status_code=401, detail="Previous session could not be verified")
    response = Response(
        content='{"status":"ok"}',
        media_type="application/json",
    )
    clear_auth_cookies(response, request.cookies.get(browser_logout.CSRF_COOKIE))
    return response


@router.post("/logout/all")
async def logout_all(
    request: Request,
    current_user: CurrentUser = Depends(require_human_user),
) -> Response:
    """End every session of the signed-in user (not their Personal Access Tokens)."""
    response = Response(content='{"status":"ok"}', media_type="application/json")
    client_ip = audit_client_address(request)
    if current_user.role == "system_admin" and current_user.tenant_id == "__system__":
        async with asynccontextmanager(get_system_db)() as sys_db:
            expected = int(current_user.token_version or 0)
            version, changed = await bump_system_admin_token_version_in_transaction(
                sys_db, expected_version=expected,
                expires_at=current_user.expires_at,
            )
            if not changed:
                await sys_db.rollback()
                if version == expected:
                    raise HTTPException(status_code=401, detail="Invalid or expired token")
                return response
            await system_audit(
                sys_db,
                action="auth.logout_all", required=True,
                severity="warn",
                actor_email=current_user.email,
                ip_address=client_ip,
            )
            await sys_db.commit()
    else:
        if current_user.account_id is None:
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        async with asynccontextmanager(get_tenant_db)(current_user.tenant_id) as db:
            system_db = await authority_fence.acquire_authority_fence(
                db, tenant_id=current_user.tenant_id, accounts=[current_user.email],
            )
            await require_active_tenant(current_user.tenant_id, db=system_db)
            result = await db.execute(
                bound_local_user_query(current_user.account_id, current_user.email)
                .execution_options(populate_existing=True)
            )
            local_user = result.scalar_one_or_none()
            if local_user is None or not local_user.is_active:
                raise HTTPException(status_code=401, detail="Invalid or expired token")
            if int(local_user.token_version or 0) != int(current_user.token_version or 0):
                await db.rollback()
                return response
            if current_user.expires_at is not None and await authority_fence.access_token_expired(
                system_db, current_user.expires_at,
            ):
                await db.rollback()
                raise HTTPException(status_code=401, detail="Invalid or expired token")
            await bump_local_user_token_version(db, local_user)
            await audit_required(
                db,
                action="auth.logout_all",
                severity="warn",
                actor_email=current_user.email,
                ip_address=client_ip,
            )
            await db.commit()
    clear_auth_cookies(response, request.cookies.get(browser_logout.CSRF_COOKIE))
    return response


@router.delete("/lockouts")
async def clear_login_lockouts(
    request: Request,
    email: str | None = Query(None),
    tenant_id: str | None = Query(None),
    current_user: CurrentUser = Depends(require_tenant_admin),
) -> dict:
    """Administrator release of a locked account or every lock in a workspace."""
    if is_canonical_human_system_admin(current_user):
        scope = (tenant_id or SYSTEM_SCOPE).strip().lower()
    else:
        if tenant_id and tenant_id != current_user.tenant_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot manage login lockouts for another tenant",
            )
        scope = current_user.tenant_id
    target_email = canonical_email(email) if email else None
    async for sys_db in get_system_db():
        cleared = await clear_login_failures(sys_db, scope, email, commit=False)
        await system_audit(
            sys_db,
            action="auth.lockout_cleared",
            severity="warn",
            actor_email=current_user.email,
            target_type="tenant",
            target_name=scope,
            ip_address=audit_client_address(request),
            detail={"email": target_email, "cleared": cleared},
        )
        await sys_db.commit()
        return {"status": "cleared", "scope": scope, "cleared": cleared}
    return {"status": "cleared", "scope": scope, "cleared": 0}


async def _persist_browser_renewal(
    db: AsyncSession, sid: UUID, old_exp: int, token: str, *, tenant_id: str | None = None,
) -> int:
    new_exp = decode_access_token(token)["exp"]
    if not await browser_logout.renew_session(db, sid, old_exp, new_exp, tenant=tenant_id is not None):
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    await db.commit()
    if tenant_id is not None:
        await browser_logout.record_tenant_locator(sid, tenant_id, browser_logout.token_deadline(new_exp))
    return max(0, new_exp - int(time()))


async def _renewal_account(db: AsyncSession, user: CurrentUser, role: str | None) -> LocalUser:
    system = await authority_fence.acquire_authority_fence(
        db, tenant_id=user.tenant_id, exclusive=False, accounts=[user.email],
    )
    await require_active_tenant(user.tenant_id, db=system)
    # Session validation loaded this account on the same request session,
    # before the fence: read what is stored now.
    account = (await db.execute(
        bound_local_user_query(user.account_id, user.email).execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if (
        account is None or not account.is_active or account.token_version != int(user.token_version or 0)
        or account.role != role
    ):
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return account


async def _renew_excel(user: CurrentUser) -> Response:
    """Only the signed original Excel grant can authorize a bearer renewal."""
    invalid = HTTPException(status_code=401, detail="Invalid or expired token")
    try:
        payload = decode_access_token(user.raw_token)
        deadline = payload["excel_deadline"]
        pat_id = UUID(payload["excel_pat_id"]) if payload["pat_session"] else None
    except (JWTError, KeyError, TypeError, ValueError, AttributeError):
        raise invalid
    if type(deadline) is not int or user.account_id is None or user.expires_at is None:
        raise invalid
    async with asynccontextmanager(get_tenant_db)(user.tenant_id) as db:
        account = await _renewal_account(db, user, payload.get("pat_account_role") if pat_id else user.role)
        access = user.pat_access
        if pat_id:
            identity = pat_identity(account, pat_id=pat_id)
            if access is None or not await pat_admitted_for_issuance(db, identity, account.id):
                raise invalid
        elif account.auth_source != "local":
            # A directory sign-in carries the groups and claims the directory
            # gave at sign-in; renew only while the directory still verifies them.
            try:
                current, verified = await resolve_directory_access(db, account, user.tenant_id, require_enabled=True)
            except (DirectoryAccountDisabled, DirectoryBindingRequired):
                raise invalid from None
            if (
                not verified or current.role != account.role
                or set(current.groups) != set(user.groups) or current.claims != user.claims
            ):
                raise invalid
        now = int(time())
        if now >= min(deadline, user.expires_at):
            raise invalid
        token = create_access_token(
            sub=account.email, account_id=account.id, tenant_id=user.tenant_id,
            role=user.role, roles=user.roles, groups=user.groups, claims=user.claims,
            token_version=account.token_version, excel_deadline=deadline, excel_pat_id=pat_id,
            pat_access_revision=access.revision() if access else None,
            pat_account_role=account.role if pat_id else None,
        )
        return JSONResponse({
            "access_token": token, "tenant_id": user.tenant_id, "role": user.role,
            "expires_in": min(_jwt_max_age_seconds(), deadline - now),
        })


@router.post("/refresh", dependencies=[Depends(require_login_license)])
async def refresh_session(
    request: Request,
    current_user: CurrentUser = Depends(require_human_user),
) -> Response:
    """Renew Excel bearer grants or the existing browser session."""
    credential = select_credential(request)
    if credential.source == "header" and request.headers.get("x-tessallite-client") == "excel":
        return await _renew_excel(current_user)
    invalid_session = HTTPException(status_code=401, detail="Invalid or expired token")
    expires_at = current_user.expires_at
    if expires_at is None or not current_user.browser_renewable:
        raise invalid_session

    csrf = credential.csrf if credential.source == "cookie" else None
    sid = browser_logout.session_id(csrf)
    if sid is None:
        raise invalid_session
    # Fence account version/role changes and renew only the existing browser row.
    version = int(current_user.token_version or 0)
    if current_user.role == "system_admin" and current_user.tenant_id == "__system__":
        async for db in get_system_db():
            await authority_fence.lock_system_authority(db, shared=True)
            if version != await get_system_admin_token_version(db=db):
                raise invalid_session
            token = create_access_token(
                browser_session_id=sid,
                session_deadline=expires_at,
                sub=current_user.email,
                tenant_id="__system__",
                role="system_admin",
                token_version=version,
                roles=["system_admin", "modeler"],
            )
            remaining = await _persist_browser_renewal(db, sid, expires_at, token)
            return await login_response(
                token=token, role="system_admin", tenant_id=None,
                max_age_seconds=remaining,
                request=request,
                csrf_token=csrf, renew=True,
            )
    if current_user.account_id is None:
        raise invalid_session
    await browser_logout.promote_tenant_session(sid, current_user.tenant_id)
    async for db in get_tenant_db(current_user.tenant_id):
        local_user = await _renewal_account(db, current_user, current_user.role)
        await require_directory_account(db, local_user, current_user.tenant_id)
        token = create_access_token(
            browser_session_id=sid,
            session_deadline=expires_at,
            sub=local_user.email,
            account_id=local_user.id,
            tenant_id=current_user.tenant_id,
            role=local_user.role,
            groups=current_user.groups or [],
            claims=current_user.claims or {},
            token_version=version,
            roles=[local_user.role] if local_user.role else [],
        )
        remaining = await _persist_browser_renewal(db, sid, expires_at, token, tenant_id=current_user.tenant_id)
        return await login_response(
            token=token, role=local_user.role, tenant_id=current_user.tenant_id,
            max_age_seconds=remaining,
            request=request,
            csrf_token=csrf, renew=True,
        )
    raise invalid_session


async def _audit_user_creation(
    db: AsyncSession, user: LocalUser, actor: CurrentUser, *, persona_ids: list[str] | None = None,
) -> None:
    await db.flush()
    await audit_required(
        db, action="user.create", severity="warn",
        actor_email=actor.email,
        target_type="user", target_id=user.id, target_name=user.email,
        detail={"role": user.role, **({"persona_ids": persona_ids} if persona_ids else {})},
    )


@router.post("/users/bootstrap", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def bootstrap_user(
    body: UserCreate,
    tenant_id: str,
    current_user: CurrentUser = Depends(require_system_admin),
) -> UserResponse:
    """
    Create the first user for a tenant. Requires system admin auth.

    Only works when no users exist yet in the tenant. The user is a tenant
    administrator, and the caller may omit the role.
    """
    if body.role not in (None, TENANT_ADMIN_ROLE):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="The first tenant user must be a tenant administrator (tenant_admin).",
        )
    if body.persona_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="A new tenant has no personas to give to its first user.",
        )

    async for db in get_tenant_db(tenant_id):
        email = canonical_email(body.email)
        count = await db.execute(select(LocalUser))
        if count.scalars().first() is not None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bootstrap denied — users already exist. Use POST /auth/users with tenant authentication.",
            )
        # Bug-7326: reject overlong passwords before they reach bcrypt.
        _validate_password_length(body.password)
        user = LocalUser(
            username=body.username,
            email=email,
            hashed_password=await asyncio.to_thread(hash_password, body.password),
            is_active=True,
            role=TENANT_ADMIN_ROLE,
            # Bug-6597: operator-created role is manual intent; never SSO-demoted.
            role_source="manual",
            auth_source="local",
            token_version=0,
            has_completed_onboarding=False,
        )
        db.add(user)
        await _audit_user_creation(db, user, current_user)
        await db.commit()
        await db.refresh(user)
        return UserResponse.model_validate(user)


@router.post("/users", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def create_user(
    body: UserCreate,
    current_user: CurrentUser = Depends(require_tenant_admin),
    tenant_id: str | None = None,
) -> UserResponse:
    target_tenant_id = _resolve_target_tenant_id(current_user, tenant_id)
    tenant_db = get_tenant_maintenance_db if _is_system_admin(current_user) else get_tenant_db
    async for db in tenant_db(target_tenant_id):
        email = canonical_email(body.email)
        async def _count_users() -> int:
            r = await db.execute(
                select(func.count()).select_from(LocalUser).where(
                    LocalUser.is_active == True  # noqa: E712
                )
            )
            return int(r.scalar() or 0)

        # Bug-6567: pass db so the count-then-create is serialised with an
        # advisory lock, preventing two concurrent creates at cap-1.
        await enforce_create_cap("user", _count_users, db=db)

        existing = await db.execute(
            select(LocalUser).where(
                (func.lower(LocalUser.email) == email) | (LocalUser.username == body.username)
            ).limit(1)
        )
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Email or username already registered",
            )
        # Bug-7326: reject overlong passwords before they reach bcrypt.
        _validate_password_length(body.password)
        user = LocalUser(
            username=body.username,
            email=email,
            hashed_password=await asyncio.to_thread(hash_password, body.password),
            is_active=True,
            role=body.role or "member",
            # Bug-6597: operator-created role is manual intent; never SSO-demoted.
            role_source="manual",
            auth_source="local",
            token_version=0,
            has_completed_onboarding=False,
        )
        db.add(user)
        personas = None
        if body.persona_ids:
            await db.flush()
            personas = await replace_user_personas(db, user.id, body.persona_ids)
        await _audit_user_creation(
            db, user, current_user, persona_ids=personas[1] if personas else None,
        )
        await db.commit()
        await emit_webhook(target_tenant_id, "user.created", {
            "user_id": str(user.id),
            "email": user.email,
            "role": user.role,
            "actor": current_user.email,
        })
        await db.refresh(user)
        return UserResponse.model_validate(user)


@router.get("/users/personas", response_model=list[AssignablePersona])
async def list_assignable_personas(
    current_user: CurrentUser = Depends(require_tenant_admin),
    tenant_id: str | None = None,
) -> list[AssignablePersona]:
    """The personas an administrator can give to users, and who holds each."""
    target_tenant_id = _resolve_target_tenant_id(current_user, tenant_id)
    tenant_db = get_tenant_maintenance_db if _is_system_admin(current_user) else get_tenant_db
    async for db in tenant_db(target_tenant_id):
        return await assignable_personas(db)


@router.get("/users/me", response_model=UserResponse)
async def get_me(
    response: Response,
    current_user: CurrentUser = Depends(require_human_user),
) -> UserResponse:
    async for db in get_tenant_db(_profile_tenant_id(current_user)):
        result = await db.execute(bound_local_user_query(current_user.account_id, current_user.email))
        user = result.scalar_one_or_none()
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")
        profile = UserResponse.model_validate(user)
        if current_user.pat_access is not None:
            response.headers[PAT_ACCESS_REVISION_HEADER] = current_user.pat_access.revision()
            response.headers["Cache-Control"] = "no-store"
            return profile.model_copy(update={"role": current_user.role})
        return profile


@internal_router.get("/pat-session", response_model=PatAccess, include_in_schema=False)
async def get_pat_session(
    response: Response, current_user: CurrentUser = Depends(require_human_user),
) -> PatAccess:
    if current_user.pat_access is None:
        raise HTTPException(status_code=403, detail="No PAT session")
    response.headers["Cache-Control"] = "no-store"
    return current_user.pat_access


@router.post("/users/me/complete-onboarding", response_model=UserResponse)
async def complete_onboarding(
    current_user: CurrentUser = Depends(require_human_user),
) -> UserResponse:
    async for db in get_tenant_db(_profile_tenant_id(current_user)):
        result = await db.execute(bound_local_user_query(current_user.account_id, current_user.email))
        user = result.scalar_one_or_none()
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")
        user.has_completed_onboarding = True
        await db.commit()
        await db.refresh(user)
        return UserResponse.model_validate(user)


@router.get("/users", response_model=list[UserResponse])
async def list_users(
    current_user: CurrentUser = Depends(require_tenant_admin),
    tenant_id: str | None = None,
) -> list[UserResponse]:
    target_tenant_id = _resolve_target_tenant_id(current_user, tenant_id)
    tenant_db = get_tenant_maintenance_db if _is_system_admin(current_user) else get_tenant_db
    async for db in tenant_db(target_tenant_id):
        result = await db.execute(select(LocalUser).order_by(LocalUser.email))
        users = result.scalars().all()
        return [UserResponse.model_validate(u) for u in users]


async def _lock_account(
    db: AsyncSession, tenant_id: str, user_id: str, *, also: tuple[str, ...] = (),
    with_bindings: bool = False,
) -> LocalUser:
    """Hold this account's authority exclusively, then re-read the account.

    The tenant authority is held shared, so administering one account neither
    waits for nor blocks a publication or other accounts. ``also`` names a new
    e-mail the change gives the account. ``with_bindings`` also holds the
    projects of the account's access bindings, which deletion removes and an
    e-mail change re-keys; the projects come before the account in the lock
    order, so they are read first and a binding added to another project
    meanwhile asks for a retry.
    """
    user = await db.get(LocalUser, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    email = canonical_email(user.email)

    async def binding_projects() -> set[str]:
        if not with_bindings:
            return set()
        rows = await db.execute(
            select(UserAccessBinding.project_id)
            .where(user_identity_matches(UserAccessBinding.user_identity, email))
            .distinct()
        )
        return {str(project) for project in rows.scalars() if project is not None}

    projects = await binding_projects()
    await authority_fence.acquire_authority_fence(
        db, tenant_id=tenant_id, project_ids=projects, accounts=[authority_fence.account_key(user), *also],
    )
    user = await db.get(LocalUser, user.id, populate_existing=True)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    if canonical_email(user.email) != email or not await binding_projects() <= projects:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Account authority changed or is busy. Retry the operation.",
        )
    return user


@router.patch("/users/{user_id}", response_model=UserResponse)
async def update_user(
    user_id: str,
    body: UserUpdate,
    current_user: CurrentUser = Depends(require_tenant_admin),
    tenant_id: str | None = None,
) -> UserResponse:
    target_tenant_id = _resolve_target_tenant_id(current_user, tenant_id)
    tenant_db = get_tenant_maintenance_db if _is_system_admin(current_user) else get_tenant_db
    async for db in tenant_db(target_tenant_id):
        requested = body.model_dump(exclude_unset=True)
        persona_ids = requested.pop("persona_ids", None)
        if "email" in requested:
            requested["email"] = canonical_email(requested["email"])
        user = await _lock_account(
            db, target_tenant_id, user_id,
            also=(requested["email"],) if "email" in requested else (),
            with_bindings="email" in requested,
        )
        # A field sent with its stored value is not a change: it neither pins
        # an SSO-derived role as manual nor ends the user's sessions.
        updates = {
            key: value for key, value in requested.items()
            if value != (canonical_email(user.email) if key == "email" else getattr(user, key))
        }
        personas = (
            await replace_user_personas(db, user.id, persona_ids)
            if persona_ids is not None else None
        )
        if not updates and personas is None:
            return UserResponse.model_validate(user)
        old_email = canonical_email(user.email)
        # F-022-01: snapshot the sensitive access-control fields before mutation
        # so the audit record is reconstructive (who changed a role/status from
        # what to what), not just a list of touched field names.
        _audit_before = {
            "role": user.role,
            "is_active": user.is_active,
            "email": old_email,
        }
        if "email" in updates:
            existing = await db.execute(
                select(LocalUser).where(func.lower(LocalUser.email) == updates["email"])
            )
            if existing.scalar_one_or_none():
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Email already registered",
                )
        if "username" in updates:
            existing = await db.execute(
                select(LocalUser).where(LocalUser.username == updates["username"])
            )
            if existing.scalar_one_or_none():
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Username already registered",
                )

        # Bug-6597 last-admin guard: block an update that would strip the LAST
        # active tenant_admin — either a role change away from tenant_admin or a
        # deactivation — unless another active tenant_admin remains. This keeps
        # tenant administration recoverable without the env-hardcoded system
        # admin. Only a change to an admin-affecting field can orphan the tenant;
        # the guard re-reads the target under a row lock so the decision is not
        # made from the unlocked ``db.get`` snapshot (Bug-6640).
        if "role" in updates or "is_active" in updates:
            orphans = await applying_change_orphans_tenant(
                db,
                user.id,
                new_role=updates.get("role", _UNSET_UPDATE),
                new_is_active=updates.get("is_active", _UNSET_UPDATE),
            )
            if orphans:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "Cannot remove the last tenant administrator. Promote "
                        "another user to tenant_admin first."
                    ),
                )

        if updates.get("is_active") is True and not bool(user.is_active):
            async def _count_active_users() -> int:
                r = await db.execute(
                    select(func.count()).select_from(LocalUser).where(
                        LocalUser.is_active == True  # noqa: E712
                    )
                )
                return int(r.scalar() or 0)

            await enforce_create_cap("user", _count_active_users, db=db)

        for key, value in updates.items():
            setattr(user, key, value)
        if "email" in updates:
            bindings = (
                await db.execute(
                    select(UserAccessBinding).where(
                        user_identity_matches(UserAccessBinding.user_identity, old_email)
                    )
                )
            ).scalars().all()
            for binding in bindings:
                binding.user_identity = canonical_user_identity(updates["email"])
        if updates.get("is_active") is False:
            await db.execute(
                update(PersonalAccessToken)
                .where(PersonalAccessToken.user_id == user.id, PersonalAccessToken.revoked_at.is_(None))
                .values(revoked_at=func.clock_timestamp(), ntlm_hash_encrypted=None)
            )
        # A role explicitly set by an operator is manual intent — mark it so the
        # SSO reconcile path can never auto-demote it (Bug-6597).
        if "role" in updates:
            user.role_source = "manual"
        if {"role", "is_active", "email"} & set(updates):
            await bump_local_user_token_version(db, user)
        # F-022-01/F-022-02: a role/status/email change is a protected access
        # mutation. Record reconstructive before/after and fail closed so the
        # change cannot commit if its evidence cannot be persisted.
        _audit_after = {
            "role": user.role,
            "is_active": user.is_active,
            "email": canonical_email(user.email),
        }
        changed_fields = list(updates)
        if personas is not None:
            changed_fields.append("persona_ids")
            _audit_before["persona_ids"], _audit_after["persona_ids"] = personas
        await audit_required(
            db, action="user.update", severity="warn",
            actor_email=current_user.email,
            target_type="user", target_id=user.id, target_name=user.email,
            detail={
                "fields": changed_fields,
                "before": _audit_before,
                "after": _audit_after,
            },
        )
        # Bug-6668: if the row was deleted between the guard read and flush,
        # SQLAlchemy raises StaleDataError. Surface as 404, not 500.
        try:
            await db.commit()
        except StaleDataError:
            raise HTTPException(status_code=404, detail="User not found")
        await db.refresh(user)
        await emit_webhook(target_tenant_id, "user.updated", {
            "user_id": str(user.id),
            "email": canonical_email(user.email),
            "fields": changed_fields,
            "before": _audit_before,
            "after": _audit_after,
            "actor": current_user.email,
        })
        return UserResponse.model_validate(user)


async def _replace_password(db: AsyncSession, user: LocalUser, password: str, *, external: bool) -> None:
    # Bug-7326: reject overlong passwords before they reach bcrypt.
    _validate_password_length(password)
    new_hash = await asyncio.to_thread(hash_password, password)
    if not external:
        user.hashed_password = new_hash
        user.ntlm_password_hash_encrypted = await ntlm_password.stored_hash(db, user, password)
    await bump_local_user_token_version(db, user)
    if external:
        user.recovery_password_hash = new_hash
        user.recovery_password_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)


class PasswordChange(UserPasswordReset):
    current_password: str


@router.post("/users/me/change-password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    body: PasswordChange, request: Request,
    current_user: CurrentUser = Depends(require_human_user),
) -> Response:
    tenant = _profile_tenant_id(current_user)
    if is_pat_scheme(body.password) or body.password.startswith(RECOVERY_PASSWORD_PREFIX):
        raise HTTPException(status_code=422, detail="Reserved credential prefix")
    async with asynccontextmanager(get_tenant_db)(tenant) as db:
        async with _account_login(tenant, current_user.email) as sys_db:
            system = await authority_fence.acquire_authority_fence(
                db, tenant_id=tenant, accounts=[current_user.email],
            )
            await require_active_tenant(tenant, db=system)
            user = (await db.execute(
                bound_local_user_query(current_user.account_id, current_user.email)
                .execution_options(populate_existing=True)
            )).scalar_one_or_none()
            if user is None or not user.is_active or user.token_version != (current_user.token_version or 0):
                raise HTTPException(status_code=401, detail="Invalid or expired token")
            if user.auth_source != "local":
                raise HTTPException(status_code=403, detail="Externally managed password")
            if not await asyncio.to_thread(verify_password, body.current_password, user.hashed_password):
                request.state.failed_password_attempt = True
                await record_login_failure(sys_db, tenant, user.email)
                raise HTTPException(status_code=400, detail="incorrect_current_password")
            if body.password == body.current_password:
                raise HTTPException(status_code=422, detail="Choose a different password")
            await _replace_password(db, user, body.password, external=False)
            await audit_required(
                db, action="user.password_change", severity="critical", actor_email=user.email,
                target_type="user", target_id=user.id, target_name=user.email,
            )
            await db.commit()
            response = Response(status_code=204)
            clear_auth_cookies(response, request.cookies.get(browser_logout.CSRF_COOKIE))
            return response


@router.post("/users/{user_id}/reset-password", response_model=UserResponse)
async def reset_user_password(
    user_id: str,
    body: UserPasswordReset,
    current_user: CurrentUser = Depends(require_tenant_admin),
    tenant_id: str | None = None,
) -> UserResponse:
    target_tenant_id = _resolve_target_tenant_id(current_user, tenant_id)
    tenant_db = get_tenant_maintenance_db if _is_system_admin(current_user) else get_tenant_db
    async for db in tenant_db(target_tenant_id):
        user = await _lock_account(db, target_tenant_id, user_id)
        external = getattr(user, "auth_source", "local") != "local"
        if external and not (_is_system_admin(current_user) and user.role == "tenant_admin" and user.is_active):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Password is managed by the external identity provider",
            )

        await _replace_password(db, user, body.password, external=external)
        # B3-F2 / F-022-02: password reset is a critical account-takeover vector.
        # Fail closed.
        await audit_required(
            db, action="user.password_reset", severity="critical",
            actor_email=current_user.email,
            target_type="user", target_id=user.id, target_name=user.email,
            detail={"local_recovery": external},
        )
        await db.commit()
        await db.refresh(user)
        return UserResponse.model_validate(user)


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: str,
    current_user: CurrentUser = Depends(require_tenant_admin),
    tenant_id: str | None = None,
) -> None:
    target_tenant_id = _resolve_target_tenant_id(current_user, tenant_id)
    tenant_db = get_tenant_maintenance_db if _is_system_admin(current_user) else get_tenant_db
    async for db in tenant_db(target_tenant_id):
        user = await _lock_account(db, target_tenant_id, user_id, with_bindings=True)
        # Bug-6597 last-admin guard: refuse to delete the last active
        # tenant_admin so the tenant can never be locked out of administration.
        # Modelled as removing the target from the active-admin set; the guard
        # re-reads the target under a row lock (Bug-6640).
        if await applying_change_orphans_tenant(db, user.id, new_is_active=False):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Cannot delete the last tenant administrator. Promote "
                    "another user to tenant_admin first."
                ),
            )
        user_email = user.email
        user_id_val = user.id
        # Access bindings are keyed by e-mail, not by account: left behind, a
        # later account with this e-mail would inherit them.
        removed = (await db.execute(
            delete(UserAccessBinding)
            .where(user_identity_matches(UserAccessBinding.user_identity, user_email))
            .returning(UserAccessBinding.project_id, UserAccessBinding.model_id,
                       UserAccessBinding.role, UserAccessBinding.source)
        )).all()
        await db.delete(user)
        # B3-F2 / F-022-02: deleting a user is a destructive critical mutation.
        # Fail closed.
        await audit_required(
            db, action="user.delete", severity="critical",
            actor_email=current_user.email,
            target_type="user", target_id=user_id_val, target_name=user_email,
            detail={"removed_bindings": [
                {"project_id": str(project_id) if project_id else None,
                 "model_id": str(model_id) if model_id else None,
                 "role": role, "source": source}
                for project_id, model_id, role, source in removed
            ]},
        )
        # Bug-6668: if the row vanished between the guard read and flush,
        # SQLAlchemy raises StaleDataError. Surface as 404, not 500.
        try:
            await db.commit()
        except StaleDataError:
            raise HTTPException(status_code=404, detail="User not found")
        await emit_webhook(target_tenant_id, "user.deleted", {
            "user_id": str(user_id_val),
            "email": user_email,
            "actor": current_user.email,
        })
