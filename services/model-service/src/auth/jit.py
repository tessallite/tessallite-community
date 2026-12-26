"""JIT user adoption and IdP group-to-role mapping.

Shared by the credential-based login endpoint and redirect-based SSO
callbacks (SAML ACS, OIDC callback).
"""
from __future__ import annotations

import asyncio
import logging
import secrets
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from shared.audit.logger import audit
from shared.auth.backend import UserIdentity
from shared.auth.identity import canonical_user_identity, user_identity_matches
from shared.auth.jit_defaults import load_jit_default_roles
from shared.auth.roles import (
    JIT_DEFAULT_ROLE_KEY,
    JIT_DEFAULT_ROLES,
    MODEL_TECHNICAL_ROLE,
    PROJECT_MODEL_VIEWER_ROLE,
    PROJECT_ROLE_SET,
    PROJECT_VIEWER_ROLE,
    TENANT_ROLES_BY_GROUP_MAPPING,
    normalize_jit_default_role,
    project_role_level,
)
from shared.db.models import (
    IdpGroupRoleMapping,
    LocalUser,
    UserAccessBinding,
)
from src.auth import entra_directory, ldap_directory, okta_directory
from src.auth.local_backend import hash_password
from src.auth.sso_overlay import read_sso_overlay
from src.auth.tenant_admin_guard import other_active_tenant_admin_exists
from src.auth.token_version import bump_local_user_token_version
from shared.auth import authority_fence
from src.licensing_guard import enforce_create_cap

logger = logging.getLogger(__name__)

def is_external_identity(identity: UserIdentity) -> bool:
    # "pat" (Bug-7314) is NOT an external identity: a Personal Access Token is
    # validated against — and only ever resolves to — an EXISTING local_users
    # row (validate_pat), so it must follow the internal look-up-by-email path,
    # never JIT-adoption or IdP-group admission. Treating it as external would
    # both spuriously JIT-provision and, worse, run the external-admission gate
    # against a token whose owner already exists.
    return identity.source_backend not in ("", "local", "pat")


def authenticated_account_matches(identity: UserIdentity, user: LocalUser | None) -> bool:
    """Keep credentials bound to the account that was authenticated."""
    authenticated_id = (identity.raw_claims or {}).get("user_id")
    if identity.source_backend == "pat" or (identity.source_backend == "local" and authenticated_id):
        return user is not None and str(user.id) == authenticated_id
    return True


def _identity_links_to_account(identity: UserIdentity, existing: LocalUser) -> bool:
    """F-021-01: does this external identity legitimately map to ``existing``?

    An external IdP identity may only resolve to a local_users row that was
    itself created by (or already linked to) the SAME external provider. Email
    is a display/login label, NOT a cross-provider account-link key — treating
    it as one lets anyone who can authenticate an IdP identity with a victim's
    email silently inherit that victim's account and privileges.

    Link is allowed only when the stored ``auth_source`` equals the incoming
    ``source_backend``. An existing SAML or OIDC directory link also requires the same
    directory, application and object ID from the verified login. A
    ``local`` account, or an account provisioned by a DIFFERENT external
    provider, is never auto-linked; that requires an explicit, deliberate
    account-link operation which this product does not yet expose, so we fail
    closed.
    """
    stored = (getattr(existing, "auth_source", "") or "").strip().lower()
    incoming = (identity.source_backend or "").strip().lower()
    if not stored or stored != incoming:
        return False
    if stored == "ldap":
        linked_id = (getattr(existing, "sso_token_attributes", None) or {}).get("ldap_entry_id")
        return not linked_id or linked_id == identity.directory_id
    if stored in ("saml", "oidc"):
        attributes = getattr(existing, "sso_token_attributes", None)
        if isinstance(attributes, dict) and (link := attributes.get("entra_link") or attributes.get("okta_link")):
            return identity.directory_id == link
    return True


@dataclass(frozen=True)
class AdmissionRefusal:
    account_id: UUID | None
    reason: str
    email: str
    backend: str

    def __bool__(self) -> bool:
        return False

    def audit_fields(self) -> dict:
        return {
            "action": "auth.login_failure", "severity": "critical",
            "actor_id": self.account_id, "actor_email": self.email,
            "detail": {"backend": self.backend, "reason": self.reason},
        }


async def external_identity_admitted(
    db: AsyncSession, identity: UserIdentity,
) -> Literal[True] | AdmissionRefusal:
    """Return whether an external identity may be admitted to this tenant."""
    email = identity.email.strip().lower()
    existing = (
        await db.execute(
            select(LocalUser).where(
                func.lower(LocalUser.email) == email,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        if not existing.is_active:
            return AdmissionRefusal(existing.id, "account_inactive", email, identity.source_backend)
        # F-021-01: an active email match is only an admission ground when the
        # match belongs to the SAME provider. A ``local`` account or a
        # different external provider's account must not be adopted via email
        # alone — fall through to the group-mapping admission path instead of
        # returning True on the strength of a shared email.
        if _identity_links_to_account(identity, existing):
            return True
    groups = [group for group in (identity.groups or []) if group]
    refusal = AdmissionRefusal(getattr(existing, "id", None), "not_admitted", email, identity.source_backend)
    if not groups:
        return refusal
    mapped = (
        await db.execute(
            select(IdpGroupRoleMapping.id)
            .where(IdpGroupRoleMapping.idp_group_name.in_(groups))
            .limit(1)
        )
    ).first()
    return True if mapped is not None else refusal


async def require_external_identity_admitted(
    db: AsyncSession, identity: UserIdentity
) -> None:
    """Refuse an external identity the tenant does not admit, with a failure audit.

    Every sign-in route (password, discovery, SAML, OIDC) calls this before any
    account or grant change, so a refused identity, including a deactivated
    account, gets no session and leaves a durable ``auth.login_failure`` record.
    The response does not say which reason applied.
    """
    if not is_external_identity(identity):
        return
    decision = await external_identity_admitted(db, identity)
    if decision is True:
        return
    await _audit_refused_sign_in(db, decision)
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="External identity is not admitted to this tenant",
    )


async def _audit_refused_sign_in(db: AsyncSession, refusal: AdmissionRefusal) -> None:
    """Record a refused sign-in durably before the refusal is raised."""
    await audit(db, **refusal.audit_fields())
    await db.commit()


async def require_external_session_account(
    db: AsyncSession, identity: UserIdentity, account_id: UUID, current: LocalUser | None,
) -> None:
    """Check the adopted account under the issuance fence, before signing."""
    if current is not None and current.is_active and _identity_links_to_account(identity, current):
        return
    reason = "account_inactive" if current is not None and not current.is_active else "not_admitted"
    await _audit_refused_sign_in(db, AdmissionRefusal(
        account_id, reason, identity.email.strip().lower(), identity.source_backend,
    ))
    raise HTTPException(status_code=401, detail="Invalid credentials")


async def resolve_jit_default_role(db: AsyncSession) -> str:
    """The role of a new account no workspace group mapping matches.

    The tenant administrator's setting in the sign-in configuration decides.
    Without it, a default carried by imported projects applies when they
    agree, and ``viewer`` otherwise.
    """
    configured = (await read_sso_overlay(db)).get(JIT_DEFAULT_ROLE_KEY)
    if configured is not None:
        # Saved values are already account roles; the legacy project-setting
        # aliases would turn ``member`` into ``viewer``.
        return configured if configured in JIT_DEFAULT_ROLES else normalize_jit_default_role(configured)
    roles = await load_jit_default_roles(db)
    if len(roles) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Conflicting JIT default roles in the tenant's projects",
        )
    return next(iter(roles)) if roles else normalize_jit_default_role(None)


def _group_role_rank(role: str) -> tuple[int, int]:
    # Preserve the audience or read-only builder surface when a second group
    # grants the same RBAC tier. Technical is only valid at tenant scope.
    return project_role_level(role), {
        MODEL_TECHNICAL_ROLE: 0,
        PROJECT_MODEL_VIEWER_ROLE: 1,
    }.get(role, 2)


async def resolve_group_role(
    db: AsyncSession, groups: list[str], project_id: str | None = None,
) -> str | None:
    """Best role for the given IdP groups, scoped to ``project_id`` if given.

    With ``project_id`` set: considers project-scoped mappings for that project
    plus tenant-wide mappings. Without it: tenant-wide mappings only. Returns
    the highest-ranked matching role, or None.
    """
    return best_group_role(await matching_group_mappings(db, groups), project_id)


def best_group_role(
    mappings: list[IdpGroupRoleMapping], project_id: str | None = None,
) -> str | None:
    best_role: str | None = None
    for m in mappings:
        if m.project_id is None:
            if m.role not in TENANT_ROLES_BY_GROUP_MAPPING:
                continue
        elif project_id is None or str(m.project_id) != str(project_id) or m.role not in PROJECT_ROLE_SET:
            continue
        if best_role is None or _group_role_rank(m.role) < _group_role_rank(best_role):
            best_role = m.role
    return best_role


async def matching_group_mappings(
    db: AsyncSession, groups: list[str], *, project_only: bool = False,
) -> list[IdpGroupRoleMapping]:
    if not groups:
        return []
    query = select(IdpGroupRoleMapping).where(IdpGroupRoleMapping.idp_group_name.in_(groups))
    if project_only:
        query = query.where(IdpGroupRoleMapping.project_id.is_not(None))
    return list((await db.execute(query)).scalars().all())


def project_group_roles(mappings: list[IdpGroupRoleMapping]) -> dict[UUID, str]:
    roles: dict[UUID, str] = {}
    for mapping in mappings:
        project_id, role = mapping.project_id, mapping.role
        if project_id is not None and role in PROJECT_ROLE_SET:
            current = roles.get(project_id)
            if current is None or _group_role_rank(role) < _group_role_rank(current):
                roles[project_id] = role
    return roles


@dataclass
class _GroupBindingPlan:
    """Changes one sign-in makes to the user's group-derived project access."""

    create: list[tuple[UUID, str]] = field(default_factory=list)
    update: list[tuple[UserAccessBinding, str]] = field(default_factory=list)
    revoke: list[UserAccessBinding] = field(default_factory=list)
    supersede: dict[UUID, list[UserAccessBinding]] = field(default_factory=dict)

    @property
    def projects(self) -> frozenset[str]:
        changed = [project for project, _ in self.create]
        changed += [binding.project_id for binding, _ in self.update]
        changed += [binding.project_id for binding in self.revoke]
        changed.extend(self.supersede)
        return frozenset(str(project) for project in changed)


async def _plan_group_bindings(
    db: AsyncSession, user_identity: str, groups: list[str],
    groups_claim_present: bool = False,
) -> _GroupBindingPlan | None:
    """Plan the reconciliation of the user's ``sso_group`` project bindings.

    Each project a current group maps to gets the highest mapped role as a
    project-wide ``sso_group`` binding (``project_group_roles``). An
    ``sso_group`` binding whose project no current group maps to is revoked
    (de-provisioning). A manual project-wide grant is left as it is.
    A project-wide Modeller from the directory supersedes the user's Model
    viewer bindings in that project, as the access API's supersede rule does.

    F-021-04: only an ABSENT groups claim is indeterminate and plans nothing.
    A present claim, even an empty one, is authoritative and drives revocation.
    """
    if not groups and not groups_claim_present:
        return None
    from src.api.access import _superseded_model_viewer_bindings

    user_identity = canonical_user_identity(user_identity)
    best_per_project = project_group_roles(
        await matching_group_mappings(db, groups, project_only=True)
    )
    bindings = list((await db.execute(
        select(UserAccessBinding)
        .where(user_identity_matches(UserAccessBinding.user_identity, user_identity))
        .execution_options(populate_existing=True)
    )).scalars().all())
    plan = _GroupBindingPlan()
    for project_id, role in best_per_project.items():
        in_project = [binding for binding in bindings if binding.project_id == project_id]
        current = next((binding for binding in in_project if binding.model_id is None), None)
        if current is None:
            plan.create.append((project_id, role))
        elif current.source != "sso_group":
            continue
        elif current.role != role:
            plan.update.append((current, role))
        superseded = [
            binding for binding in _superseded_model_viewer_bindings(
                in_project, grant_role=role, grant_model_id=None,
            ) if binding is not current
        ]
        if superseded:
            plan.supersede[project_id] = superseded
    plan.revoke = [
        binding for binding in bindings
        if binding.source == "sso_group" and binding.project_id not in best_per_project
    ]
    return plan


async def _sync_group_bindings(
    db: AsyncSession, user_identity: str, groups: list[str],
    groups_claim_present: bool = False, *, locked_projects: frozenset[str] = frozenset(),
) -> None:
    """Apply the group-binding plan under the projects' authority locks.

    The directory decides: a grant it no longer gives is withdrawn, also from a
    project's only admin (owner, 22 Dec 2026). Tenant and platform admins manage
    access in every project, so they can always name another.

    The caller locked the projects its earlier, unlocked plan changes. A
    project that the plan re-read here changes outside that set was changed
    concurrently: the sign-in is refused for retry rather than writing it
    unlocked.
    """
    plan = await _plan_group_bindings(db, user_identity, groups, groups_claim_present)
    if plan is None:
        return
    if not plan.projects <= locked_projects:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Account authority changed or is busy. Retry the operation.",
        )
    user_identity = canonical_user_identity(user_identity)
    for project_id, role in plan.create:
        db.add(UserAccessBinding(
            user_identity=user_identity, role=role, project_id=project_id,
            model_id=None, source="sso_group",
        ))
    for binding, role in plan.update:
        binding.role = role
    for superseded in plan.supersede.values():
        for binding in superseded:
            await db.delete(binding)
            await audit(
                db, action="access.sso_group_superseded_model_viewer", severity="warn",
                actor_email=user_identity, target_type="access_binding",
                target_id=binding.id, target_name=user_identity,
                detail={"project_id": str(binding.project_id),
                        "model_id": str(binding.model_id) if binding.model_id else None,
                        "role": binding.role, "source": binding.source},
            )
    for binding in plan.revoke:
        await db.delete(binding)


async def _audit_sso_reconcile(
    db: AsyncSession,
    local_user: LocalUser,
    outcome: str,
    *,
    from_role: str,
    to_role: str,
) -> None:
    """Bug-6641: record an automatic SSO tenant-role reconciliation to the audit
    table (not just the app log), so an operator can see WHY a user's admin power
    changed at login time. ``outcome`` is one of ``elevate`` / ``revoke`` /
    ``revoke_refused_last_admin``. Best-effort: ``audit`` swallows its own
    failures, so a logging fault never blocks the login/reconcile."""
    severity = "warn" if outcome == "elevate" else "critical"
    await audit(
        db,
        action="user.sso_role_reconcile",
        severity=severity,
        actor_id=getattr(local_user, "id", None),
        actor_email=getattr(local_user, "email", None),
        target_type="user",
        target_id=getattr(local_user, "id", None),
        target_name=getattr(local_user, "email", None),
        detail={
            "outcome": outcome,
            "from_role": from_role,
            "to_role": to_role,
            "reason": "idp_group_membership_change",
        },
    )


def reconciled_role(mapped_tenant_role: str | None) -> str:
    """A withdrawn group grant cannot inherit a new-account default."""
    return mapped_tenant_role or PROJECT_VIEWER_ROLE


async def _reconcile_sso_tenant_role(
    db: AsyncSession,
    local_user: LocalUser,
    mapped_tenant_role: str | None,
    groups: list[str],
    groups_claim_present: bool = False,
) -> None:
    """Reconcile a returning user's tenant-wide ``LocalUser.role`` against the
    tenant-wide role their CURRENT IdP groups map to.

    Three cases:

    1. Current groups grant ``tenant_admin`` (an ``admin`` tenant-wide mapping):
       elevate the user if they are not already admin, stamping
       ``role_source="sso"`` so the grant is later revocable. An existing
       ``tenant_admin`` (manual OR sso) keeps its role and provenance; a
       ``system_admin`` is never touched.

    2. Bug-6597 demote-on-deprovision — current groups do NOT grant
       ``tenant_admin`` and the user is an SSO-elevated ``tenant_admin``
       (``role_source="sso"``): reconcile DOWN to a remaining mapping or viewer. A MANUALLY-promoted admin
       (``role_source="manual"``) is never auto-demoted. Guarded by the
       last-admin invariant: if no other active tenant_admin exists, the demotion
       is refused and the admin is kept, so IdP de-provisioning can never lock a
       tenant out of administration.

    3. Technical audience sync — a tenant-wide ``model_technical`` mapping
       grants the Technical audience to a non-admin user. An authoritative
       claim that removes an SSO-derived Technical grant reconciles the role
       and invalidates existing sessions.

    Fail-closed on group claims (F-021-04): an ABSENT groups claim
    (``groups_claim_present`` False) is indeterminate — an IdP may simply omit
    group claims — so it never drives a demotion, mirroring
    ``_sync_group_bindings``. A groups claim that is PRESENT but no longer maps
    to ``admin`` (including a present-empty set) is an authoritative
    de-provisioning signal and DOES drive the Bug-6597 demotion (still guarded
    by the last-admin invariant).
    """
    # Case 1: current groups grant tenant_admin.
    if mapped_tenant_role == "tenant_admin":
        if local_user.role not in ("tenant_admin", "system_admin"):
            prior_role = local_user.role
            local_user.role = "tenant_admin"
            local_user.role_source = "sso"
            await bump_local_user_token_version(db, local_user)
            # Bug-6641: automatic privilege *elevation* is governance-relevant.
            await _audit_sso_reconcile(
                db, local_user, "elevate",
                from_role=prior_role, to_role="tenant_admin",
            )
        return

    # Case 2: SSO-elevated admin whose admin group is now GONE — demote down.
    # F-021-04: an authoritative groups claim (non-empty, OR present-but-empty)
    # that no longer grants admin drives the demotion. An ABSENT claim
    # (indeterminate) never does — fail closed.
    if (
        (groups or groups_claim_present)
        and local_user.role == "tenant_admin"
        and getattr(local_user, "role_source", "manual") == "sso"
    ):
        # Last-admin guard: never leave the tenant with zero active admins.
        if not await other_active_tenant_admin_exists(db, local_user.id):
            logger.warning(
                "Bug-6597: refusing to demote SSO tenant_admin %s — it is the "
                "last active tenant administrator; a successor must be created "
                "first. Admin role retained.",
                local_user.email,
            )
            # Bug-6641: a refused revocation is a security event operators must
            # be able to see (the tenant is running on its last admin).
            await _audit_sso_reconcile(
                db, local_user, "revoke_refused_last_admin",
                from_role="tenant_admin", to_role="tenant_admin",
            )
            return
        base_role = reconciled_role(mapped_tenant_role)
        logger.info(
            "Bug-6597: reconciling SSO-elevated tenant_admin %s down to %s "
            "(IdP admin group removed).",
            local_user.email, base_role,
        )
        local_user.role = base_role
        await bump_local_user_token_version(db, local_user)
        # role_source stays "sso": the reconciled role is still SSO-derived.
        # Bug-6641: record the automatic privilege revocation with a trail.
        await _audit_sso_reconcile(
            db, local_user, "revoke",
            from_role="tenant_admin", to_role=base_role,
        )
        return

    if mapped_tenant_role == MODEL_TECHNICAL_ROLE:
        if local_user.role not in (MODEL_TECHNICAL_ROLE, "tenant_admin", "system_admin"):
            local_user.role = mapped_tenant_role
            local_user.role_source = "sso"
            await bump_local_user_token_version(db, local_user)
    elif (
        (groups or groups_claim_present)
        and local_user.role == MODEL_TECHNICAL_ROLE
        and local_user.role_source == "sso"
    ):
        base_role = reconciled_role(mapped_tenant_role)
        if base_role != local_user.role:
            local_user.role = base_role
            await bump_local_user_token_version(db, local_user)
            await _audit_sso_reconcile(
                db, local_user, "revoke",
                from_role=MODEL_TECHNICAL_ROLE, to_role=base_role,
            )


def _jit_sentinel_password() -> str:
    """Unusable random password for a JIT-created SSO/LDAP user.

    The user always authenticates via the IdP, never with this value. 48
    url-safe bytes render as 64 chars — deliberately under bcrypt's 72-byte
    hard limit (bcrypt >= 4.1 raises ValueError beyond it, which the login
    endpoint would swallow into an opaque 401 for every first-time SSO login).
    """
    return secrets.token_urlsafe(48)


def _violated_local_user_key(exc: IntegrityError) -> str | None:
    """Return ``"email"``/``"username"`` for a ``local_users`` unique conflict.

    PostgreSQL names the constraints ``local_users_<col>_key``; SQLite reports
    ``UNIQUE constraint failed: local_users.<col>``. Anything else -> None.
    """
    orig = getattr(exc, "orig", None)
    names = {
        getattr(orig, "constraint_name", None),
        getattr(getattr(orig, "__cause__", None), "constraint_name", None),
        getattr(getattr(orig, "diag", None), "constraint_name", None),
    }
    text_ = str(orig)
    for col in ("email", "username"):
        if f"local_users_{col}_key" in names or f"local_users_{col}_key" in text_:
            return col
        if f"local_users.{col}" in text_:
            return col
    return None


async def _bind_directory_account(
    db: AsyncSession, identity: UserIdentity, local_user: LocalUser, tenant_id: str, token_claims: dict | None,
) -> None:
    """Verify directory continuity before reconciling roles or project grants."""
    if is_external_identity(identity) and token_claims is not None:
        if identity.source_backend == "ldap":
            ldap_id = identity.directory_id
            local_user.sso_token_attributes = {"ldap_entry_id": ldap_id} if ldap_id else None
        elif identity.source_backend in ("saml", "oidc"):
            directory = (
                okta_directory if (identity.directory_id or "").startswith("okta:") else entra_directory
            )
            attributes = directory.login_attributes(
                tenant_id, identity, token_claims, local_user.sso_token_attributes,
            )
            previous = local_user.sso_token_attributes or {}
            if attributes and (previous.get("ldap_entry_id") or previous.get("ldap_provider")):
                raise HTTPException(status_code=403, detail="Account linking requires the same directory provider.")
            if not attributes:
                # No Entra or Okta link: use the tenant's LDAP entry, if any.
                attributes = await ldap_directory.login_attributes(
                    db, identity, token_claims, local_user.sso_token_attributes,
                )
            local_user.sso_token_attributes = attributes


async def _adopt_existing_user(
    db: AsyncSession,
    identity: UserIdentity,
    local_user: LocalUser,
    mapped_tenant_role: str | None,
    tenant_id: str,
    token_claims: dict | None,
) -> None:
    """Admit an identity onto an EXISTING account, or refuse it.

    Shared by the initial-lookup path and the Bug-9377 race recovery so both
    enforce the same account-link rule (Bug-10203).
    """
    if not local_user.is_active:
        await _audit_refused_sign_in(db, AdmissionRefusal(
            local_user.id, "account_inactive", identity.email.strip().lower(), identity.source_backend,
        ))
        raise HTTPException(status_code=401, detail="Invalid credentials")
    # F-021-01: fail closed on a cross-provider account collision. An
    # EXTERNAL identity (SAML/OIDC/LDAP/gcp_iam) whose email matches an
    # existing local_users row created by a DIFFERENT source (a ``local``
    # credential account, or another external provider) must NOT silently
    # adopt that row and inherit its tenant/project privileges. Only a
    # same-provider returning user is allowed through; anything else is
    # refused with an audited 403 and no session is issued. ``pat``/local
    # identities are not external (is_external_identity) and skip this gate.
    if is_external_identity(identity) and not _identity_links_to_account(
        identity, local_user
    ):
        await audit(
            db,
            action="auth.sso_account_link_refused",
            severity="critical",
            actor_email=local_user.email,
            target_type="user",
            target_id=getattr(local_user, "id", None),
            target_name=local_user.email,
            detail={
                "reason": "email_matches_account_with_different_auth_source",
                "incoming_provider": identity.source_backend,
                "existing_auth_source": getattr(
                    local_user, "auth_source", None
                ),
            },
        )
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "An account with this email already exists and is not linked "
                "to this identity provider. Account linking must be performed "
                "explicitly by an administrator."
            ),
        )
    await _bind_directory_account(db, identity, local_user, tenant_id, token_claims)
    # Returning user: reconcile the tenant-wide role against the CURRENT
    # IdP groups (elevate, sync, or Bug-6597 demote-on-deprovision).
    await _reconcile_sso_tenant_role(
        db, local_user, mapped_tenant_role,
        identity.groups,
        groups_claim_present=getattr(identity, "groups_claim_present", False),
    )


async def _insert_jit_user(db: AsyncSession, candidate: LocalUser) -> LocalUser:
    """Insert under the creation-cap lock or return a concurrent email winner."""
    while True:
        try:
            async with db.begin_nested():
                db.add(candidate)
                await db.flush()
            return candidate
        except IntegrityError as exc:
            violated = _violated_local_user_key(exc)
            if violated is None:
                raise
            existing = (await db.execute(
                select(LocalUser).where(func.lower(LocalUser.email) == candidate.email)
            )).scalar_one_or_none()
            if existing is not None:
                return existing
            if violated != "username":
                raise
            # A manual username can be someone else's email. Only the insert
            # decides availability, including for a competing fallback name.
            candidate.username = uuid4().hex


async def jit_adopt_user(
    db: AsyncSession,
    identity: UserIdentity,
    tenant_id: str,
    *,
    token_claims: dict | None = None,
) -> tuple[LocalUser, str]:
    """Ensure the identity has a local_users record. Returns (user, role).

    On every SSO login (new or returning user) the IdP group-role mappings are
    re-applied (F-021-03): project-scoped mappings materialise/refresh
    ``UserAccessBinding`` rows, and a tenant-wide ``admin`` mapping elevates the
    user to ``tenant_admin``. SSO email matching is case-insensitive
    (F-021-09) — IdPs vary case and a returning user must match their existing
    record rather than spawn a duplicate.
    """
    email = identity.email.strip().lower()
    groups_claim_present = getattr(identity, "groups_claim_present", False)
    # Lock order is projects before accounts, so the projects whose group
    # bindings this sign-in changes are planned before any lock. Only this
    # account and those projects are held exclusively: other sign-ins and a
    # running publication of an unchanged project are not blocked.
    planned = await _plan_group_bindings(db, email, identity.groups, groups_claim_present)
    locked_projects = planned.projects if planned is not None else frozenset()
    await authority_fence.acquire_authority_fence(
        db, tenant_id=tenant_id, project_ids=locked_projects, accounts=[email],
    )
    result = await db.execute(
        select(LocalUser).where(func.lower(LocalUser.email) == email).execution_options(populate_existing=True)
    )
    local_user = result.scalar_one_or_none()

    if not authenticated_account_matches(identity, local_user):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    tenant_group_role = await resolve_group_role(db, identity.groups)
    mapped_tenant_role = TENANT_ROLES_BY_GROUP_MAPPING.get(tenant_group_role)

    if local_user is None:
        # The route's admission check ran before the fence and may have admitted
        # an account that has since been deleted. A new account is a first
        # admission, so it needs a mapped group now.
        await require_external_identity_admitted(db, identity)
        # Bug-6435: enforce the licensed users cap before JIT-creating a user.
        # This reuses the same cap-enforcement path as the manual user-create
        # endpoint (auth.py), so Community edition caps cannot be bypassed by
        # routing user creation through SSO/LDAP JIT adoption.
        async def _count_users() -> int:
            r = await db.execute(
                select(func.count()).select_from(LocalUser).where(
                    LocalUser.is_active == True  # noqa: E712
                )
            )
            return int(r.scalar() or 0)

        # Bug-6567: pass db so the count-then-create is serialised with an
        # advisory lock, preventing two concurrent JIT creates at cap-1.
        await enforce_create_cap("user", _count_users, db=db)

        jit_role = mapped_tenant_role or await resolve_jit_default_role(db)
        candidate = LocalUser(
            username=email,
            email=email,
            hashed_password=await asyncio.to_thread(hash_password, _jit_sentinel_password()),
            is_active=True,
            role=jit_role,
            # An operator-selected default is independent of directory
            # membership. Only a mapped grant needs live group verification.
            role_source="sso" if mapped_tenant_role else "manual",
            auth_source=identity.source_backend,
            token_version=0,
            has_completed_onboarding=False,
        )
        local_user = await _insert_jit_user(db, candidate)
        if local_user is not candidate:
            logger.info(
                "Bug-9377: concurrent JIT create for %s lost the race; "
                "validating the existing account", email,
            )
            await _adopt_existing_user(
                db, identity, local_user, mapped_tenant_role, tenant_id, token_claims,
            )
        else:
            await _bind_directory_account(db, identity, local_user, tenant_id, token_claims)
            logger.info(
                "JIT adopted user %s via %s (tenant=%s, role=%s)",
                email, identity.source_backend, tenant_id, jit_role,
            )

            # Bug-6666: a new SSO user created with tenant_admin (via a
            # tenant-wide "admin" group mapping) must emit the same audit event
            # the returning-user reconciliation path records. Without this, an
            # admin-level SSO JIT provision leaves no audit trail — only a log
            # line — while a subsequent login (returning-user path) does record
            # it via _reconcile_sso_tenant_role.
            if jit_role == "tenant_admin":
                await _audit_sso_reconcile(
                    db, local_user, "grant",
                    from_role="(new_user)", to_role="tenant_admin",
                )
    else:
        await _adopt_existing_user(
            db, identity, local_user, mapped_tenant_role, tenant_id, token_claims,
        )

    # Materialise project bindings from project-scoped mappings (F-021-03).
    # F-021-04: pass the groups-claim presence so a present-empty claim revokes
    # stale sso_group bindings (de-provisioning) while an absent claim retains.
    await _sync_group_bindings(
        db, email, identity.groups, groups_claim_present, locked_projects=locked_projects,
    )

    await db.flush()
    await db.refresh(local_user)
    await db.commit()
    return local_user, local_user.role
