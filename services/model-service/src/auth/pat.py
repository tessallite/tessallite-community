"""Personal Access Token (PAT) service (Bug-7314).

A PAT is a long-lived bearer secret that lets SSO (SAML/OIDC) users — who have
no password — authenticate to JDBC/XMLA BI clients (Excel XMLA Basic, Power BI
PostgreSQL :5433). The user mints a PAT in the web UI and pastes it as the
PASSWORD in the client.

Security model (all enforced here — this is the sanctioned validation path):

* At rest we store ONLY a bcrypt hash of the plaintext token, plus a short
  non-secret ``token_prefix`` used to narrow the candidate set. No part of the
  random secret is persisted. The plaintext is returned exactly once, at
  creation.
* The plaintext carries >= 256 bits of entropy (32 random bytes, base64url) and
  a fixed, bounded shape (``tesspat_<public_id>_<secret>``), always < 72 bytes so
  bcrypt never truncates it.
* Validation is constant-work: exactly ONE bcrypt verify runs for every
  PAT-shaped input — a real candidate when the prefix matches, or a fixed dummy
  hash when it does not — so "no such token" is not a faster path than "wrong
  secret". A malformed / oversized input is rejected by a cheap format check and
  never reaches bcrypt (so it can never raise and become a 503 upstream).
* Expiry and revocation are enforced on EVERY validation, and re-checked against
  fresh DB state AFTER the bcrypt so a revoke/expiry landing during the (slow)
  bcrypt window cannot be missed (TOCTOU).
* Tenant + role are resolved LIVE from the owning ``local_users`` row at
  validation time; they are never stamped onto the token.
* The plaintext token and the full hash are never logged.
"""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import string
from datetime import datetime, timezone
from typing import Callable
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.auth.backend import UserIdentity
from shared.auth.pat import PAT_SCHEME_PREFIX, is_pat_scheme
from shared.auth.pat_session import PatAccess
from shared.auth.roles import MODEL_TECHNICAL_ROLE, TENANT_ADMIN_ROLE, TENANT_ROLES_BY_GROUP_MAPPING
from shared.db.models import LocalUser, PersonalAccessToken
from shared.security.credential_crypto import decrypt_blob

from src.auth import entra_directory, ldap_directory, okta_directory
from src.auth.claim_bounds import bound_login_claims
from src.auth.directory_account import DirectoryAccountDisabled, DirectoryBindingRequired
from src.auth.jit import best_group_role, matching_group_mappings, project_group_roles, reconciled_role
from src.auth.ldap_backend import LdapAuthBackend
from src.auth.local_backend import hash_password, verify_password

logger = logging.getLogger(__name__)

# Fixed, recognizable scheme marker. Chosen so a PAT NEVER starts with "ey"
# (the gateway's JWT-direct sentinel) and is detectable by secret scanners.
# Public id: fixed-length hex, non-secret, embedded in the lookup prefix. 48
# bits makes a cross-token prefix collision negligible; the single-bcrypt
# guarantee in validate_pat (LIMIT 1) closes the timing oracle regardless, so
# this is defence-in-depth only. Kept short enough that the whole token stays
# well under bcrypt's 72-byte input limit.
_PUBLIC_ID_HEX_LEN = 12
# Random secret entropy: 32 bytes = 256 bits.
_SECRET_BYTES = 32
# Upper bound on an acceptable PAT length. The generated token is a fixed 60
# bytes; we allow a little slack but reject anything that could exceed bcrypt's
# 72-byte input limit (bcrypt >= 4.1 RAISES beyond it — which would otherwise
# surface as a 503 on the discovery-login path). Anything longer is not one of
# our tokens, so reject it cheaply before hashing.
_MAX_PAT_LEN = 72

# Exact public-id shape: ``_PUBLIC_ID_HEX_LEN`` lowercase hex chars (what
# ``generate_token`` emits). A prefix that does not conform is not one of our
# tokens; rejecting it in ``is_pat_form`` avoids a needless prefix DB lookup +
# dummy bcrypt for delimiter-complete garbage (external review R3 finding 1).
# Use fullmatch below: an anchored pattern with ``$`` would still admit a
# trailing newline (Python ``$`` matches before a final ``\n``), so a
# newline-tainted public id could slip past. ``fullmatch`` requires the WHOLE
# segment to be exactly 12 lowercase hex.
_PUBLIC_ID_RE = re.compile(r"[0-9a-f]{%d}" % _PUBLIC_ID_HEX_LEN)
# Secret alphabet: base64url (``secrets.token_urlsafe`` output). Non-empty and
# drawn only from [A-Za-z0-9_-]. A non-conforming secret is not one of our
# tokens either.
_SECRET_ALPHABET = frozenset(string.ascii_letters + string.digits + "-_")

# A precomputed valid bcrypt hash of a random string. Used to pay the bcrypt
# cost on a prefix-miss so "no such token" is not a timing oracle vs
# "wrong secret".
_DUMMY_HASH = hash_password("tessallite-pat-dummy-no-match")


def is_pat_form(secret: str) -> bool:
    """Return True if *secret* is a well-formed, bounded PAT.

    This is the VALIDATION predicate used inside ``validate_pat`` to reject a
    malformed/oversized ``tesspat_``-string before it reaches bcrypt. It is total
    and never raises (a lone-surrogate string cannot raise here). A ``True``
    result guarantees ``_public_id`` yields a non-empty prefix and the value is
    within bcrypt's input bound.
    """
    if not is_pat_scheme(secret):
        return False
    try:
        encoded_len = len(secret.encode("utf-8"))
    except (UnicodeEncodeError, UnicodeError):
        # e.g. a lone surrogate — not one of our tokens; reject cleanly.
        return False
    if encoded_len > _MAX_PAT_LEN:
        return False
    # The random secret is base64url and MAY itself contain "_", so split with a
    # bounded maxsplit=2: ["tesspat", "<public_id>", "<secret-which-may-have-_>"].
    parts = secret.split("_", 2)
    if len(parts) != 3:
        return False
    public_id, secret_part = parts[1], parts[2]
    # Public id must be exactly our fixed lowercase-hex shape, and the secret
    # must be a non-empty base64url string. Rejecting delimiter-complete garbage
    # here avoids a pointless prefix lookup + dummy bcrypt (R3 finding 1).
    if not _PUBLIC_ID_RE.fullmatch(public_id):
        return False
    if not secret_part or any(ch not in _SECRET_ALPHABET for ch in secret_part):
        return False
    return True


def _public_id(token: str) -> str:
    """Return the non-secret lookup prefix ``tesspat_<public_id>``.

    Assumes ``is_pat_form(token)`` already held; returns "" defensively if not.
    """
    parts = token.split("_", 2)
    if len(parts) < 3 or not parts[1]:
        return ""
    return f"{PAT_SCHEME_PREFIX}{parts[1]}"


def generate_token() -> tuple[str, str, str]:
    """Mint a new PAT.

    Returns ``(plaintext, token_prefix, token_hash)``.

    * ``plaintext`` — ``tesspat_<public_id>_<secret>``; returned to the caller
      exactly once and never persisted.
    * ``token_prefix`` — ``tesspat_<public_id>``; non-secret, stored + indexed.
    * ``token_hash`` — bcrypt hash of the full plaintext; stored.

    No part of the random secret is persisted or returned as metadata.
    """
    public_id = secrets.token_hex(_PUBLIC_ID_HEX_LEN // 2)
    secret = secrets.token_urlsafe(_SECRET_BYTES)
    plaintext = f"{PAT_SCHEME_PREFIX}{public_id}_{secret}"
    token_prefix = f"{PAT_SCHEME_PREFIX}{public_id}"
    token_hash = hash_password(plaintext)
    return plaintext, token_prefix, token_hash


async def _live_pat(db: AsyncSession, token_id: UUID, *, lock: bool = False):
    query = select(
        PersonalAccessToken.user_id,
        PersonalAccessToken.token_prefix,
        PersonalAccessToken.revoked_at,
        PersonalAccessToken.expires_at,
    ).where(PersonalAccessToken.id == token_id)
    if lock:
        # Revocation and deletion update this same row. Keep the row lock until
        # the issuance transaction ends and use the live columns after waiting.
        query = query.with_for_update(read=True)
    row = (await db.execute(query)).first()
    if row is None or row.revoked_at is not None or row.expires_at <= datetime.now(timezone.utc):
        return None
    return row


async def pat_admitted_for_issuance(db: AsyncSession, identity: UserIdentity, user_id: UUID) -> bool:
    if identity.source_backend != "pat":
        return True
    if identity.pat_id is None:
        return False
    row = await _live_pat(db, identity.pat_id, lock=True)
    return row is not None and row.user_id == user_id


async def validate_pat(
    db: AsyncSession, *, token: str, email: str | None = None
) -> tuple[LocalUser, UUID] | None:
    """Validate a PAT against the tenant DB and return its active owner and ID.

    Returns the ``LocalUser`` on success, or ``None`` on any failure (not
    PAT-shaped, unknown prefix, hash mismatch, expired, revoked, missing/inactive
    owner, or email mismatch). Never raises for a bad credential — callers treat
    ``None`` as an auth failure — and never mutates the session (it does NOT
    touch ``last_used_at``; the caller records usage only after the login
    succeeds).

    ``email``, when provided, must match the token owner's email
    (case-insensitive): BI clients send the user's email as the username, so
    binding the two prevents a valid PAT for user A from authenticating a session
    that claims to be user B.
    """
    if not is_pat_form(token):
        return None

    prefix = _public_id(token)
    # Select the id + hash of AT MOST ONE candidate for this prefix. The prefix
    # embeds a server-generated random public id, so at most one active token
    # normally matches; picking exactly one keeps the bcrypt work constant.
    result = await db.execute(
        select(PersonalAccessToken.id, PersonalAccessToken.token_hash)
        .where(PersonalAccessToken.token_prefix == prefix)
        .order_by(PersonalAccessToken.created_at)
        .limit(1)
    )
    row = result.first()

    # Exactly ONE bcrypt verify per call, whether or not a candidate exists:
    # verify against the candidate's hash, or a fixed dummy hash on a prefix
    # miss. bcrypt.checkpw is constant-time for a given hash, so prefix-miss and
    # wrong-secret are indistinguishable by timing (external review R2 finding 3).
    hash_to_check = row.token_hash if row is not None else _DUMMY_HASH
    verified = await asyncio.to_thread(verify_password, token, hash_to_check)
    if row is None or not verified:
        return None
    matched_id = row.id

    # TOCTOU close: re-read the matched row's LIVE columns AFTER the (slow) bcrypt
    # so a revocation/expiry that committed during the bcrypt window is honoured.
    # Select the raw columns (not the ORM entity) so SQLAlchemy's identity map
    # cannot return a stale already-loaded object (external review R2 finding 2).
    # ``now`` is sampled here, after the read, for the same reason.
    fresh = await _live_pat(db, matched_id)
    if fresh is None:
        return None

    user = (
        await db.execute(
            select(LocalUser).where(LocalUser.id == fresh.user_id)
        )
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        return None

    if email is not None:
        # The email is the client-supplied username, NOT a secret, so a plain
        # equality check is correct here — and constant-time comparison via
        # hmac.compare_digest would RAISE on a non-ASCII (internationalized)
        # email, breaking auth / turning it into a 503 (external review R3
        # finding 2). Compare canonicalised emails directly.
        if (user.email or "").strip().lower() != (email or "").strip().lower():
            return None

    return user, matched_id


async def validate_pat_ntlm(
    db: AsyncSession, *, email: str, verify: Callable[[bytes], bool]
) -> tuple[LocalUser, UUID] | None:
    """The active owner of a token whose stored NT hash *verify* accepts.

    NTLM sign-in with a personal access token (Bug-10554): the proof is over
    the token's NT hash, not its bcrypt hash, so the candidates are the user's
    tokens that carry one. The live-row rules are ``validate_pat``'s: the
    token is re-read after the proof, revoked or expired tokens and inactive
    or other owners are refused. Usage is recorded on success. A token whose
    hash cannot be decrypted is skipped, not fatal for the user's other
    tokens (review C-5, C-15).
    """
    email = (email or "").strip().lower()
    candidates = (
        await db.execute(
            select(PersonalAccessToken.id, PersonalAccessToken.ntlm_hash_encrypted)
            .join(LocalUser, PersonalAccessToken.user_id == LocalUser.id)
            .where(
                func.lower(LocalUser.email) == email,
                PersonalAccessToken.revoked_at.is_(None),
                PersonalAccessToken.ntlm_hash_encrypted.is_not(None),
            )
        )
    ).all()
    for token_id, encrypted in candidates:
        try:
            nt_hash = decrypt_blob(encrypted)
        except Exception:  # noqa: BLE001 — a token from an older key is skipped
            logger.warning("NTLM sign-in: token %s hash could not be decrypted", token_id)
            continue
        if not verify(nt_hash):
            continue
        fresh = await _live_pat(db, token_id)
        if fresh is None:
            return None
        user = (
            await db.execute(select(LocalUser).where(LocalUser.id == fresh.user_id))
        ).scalar_one_or_none()
        if user is None or not user.is_active or (user.email or "").strip().lower() != email:
            return None
        await touch_last_used(db, token_prefix=fresh.token_prefix, user_id=user.id)
        return user, token_id
    return None


def pat_identity(
    user: LocalUser,
    source_backend: str = "pat",
    *,
    pat_id: UUID | None = None,
    local_password_token_version: int | None = None,
) -> UserIdentity:
    """The sign-in identity of a personal access token's owner."""
    return UserIdentity(
        email=user.email,
        display_name=user.username or user.email,
        groups=[],
        source_backend=source_backend,
        raw_claims={"role": user.role, "user_id": str(user.id)},
        pat_id=pat_id,
        local_password_token_version=local_password_token_version,
    )


async def resolve_pat_access(
    db: AsyncSession, user: LocalUser, tenant_id: str, issued_groups: list[str] | None = None,
) -> PatAccess:
    """Resolve live directory access without changing account or binding rows.

    A linked account that its directory reports disabled or deleted has no
    valid token: every token sign-in and token-session request is refused."""
    try:
        access, _verified = await resolve_directory_access(db, user, tenant_id, issued_groups)
    except (DirectoryAccountDisabled, DirectoryBindingRequired):
        raise HTTPException(
            status_code=401, detail="Invalid or expired token", headers={"WWW-Authenticate": "Bearer"},
        ) from None
    return access


async def require_directory_account(db: AsyncSession, user: LocalUser, tenant_id: str) -> None:
    """Check admission without replacing browser claims with PAT grants."""
    try:
        await resolve_directory_identity(db, user, tenant_id, check_memberships=False)
    except (DirectoryAccountDisabled, DirectoryBindingRequired):
        raise HTTPException(
            status_code=401, detail="Invalid or expired token", headers={"WWW-Authenticate": "Bearer"},
        ) from None


async def resolve_directory_identity(
    db: AsyncSession, user: LocalUser, tenant_id: str, *, check_memberships: bool, require_enabled: bool = False,
) -> tuple[UserIdentity | None, str | None]:
    if require_enabled and user.auth_source != "ldap":
        # Only LDAP provides a linked password account.
        return None, None
    identity = None
    group_claim = None
    attributes = getattr(user, "sso_token_attributes", None) or {}
    ldap_id = attributes.get("ldap_entry_id")
    ldap_id = ldap_id if isinstance(ldap_id, str) and ldap_id else None
    if user.auth_source == "ldap" and not ldap_id:
        from src.auth.chain import ldap_backend_enabled

        if ldap_backend_enabled():
            raise DirectoryBindingRequired
        return None, None
    if user.auth_source == "ldap":
        identity = await LdapAuthBackend().lookup_linked_user(user.email, ldap_id, require_enabled=require_enabled)
    elif user.auth_source in ("oidc", "saml") and attributes.get("entra_link"):
        identity = await entra_directory.lookup_linked_user(
            db, tenant_id, user, check_memberships=check_memberships,
        )
        group_claim = entra_directory.GROUP_CLAIMS[user.auth_source]
    elif user.auth_source in ("oidc", "saml") and attributes.get("okta_link"):
        identity = await okta_directory.lookup_linked_user(
            db, tenant_id, user, check_memberships=check_memberships,
        )
        group_claim = attributes.get("okta_group_claim")
    elif user.auth_source in ("oidc", "saml") and ldap_id:
        if not attributes.get("ldap_provider"):
            raise DirectoryBindingRequired
        identity = await ldap_directory.lookup_linked_user(db, user)
        group_claim = attributes.get("ldap_group_claim")

    elif user.auth_source in ("oidc", "saml"):
        from src.auth.chain import ldap_backend_enabled

        if (attributes or ldap_backend_enabled()
                or await entra_directory.configured_for(db, tenant_id, user.auth_source)
                or await okta_directory.configured_for(db, tenant_id, user.auth_source)):
            raise DirectoryBindingRequired
    return identity, group_claim


async def resolve_directory_access(
    db: AsyncSession, user: LocalUser, tenant_id: str, issued_groups: list[str] | None = None,
    *, require_enabled: bool = False,
) -> tuple[PatAccess, bool]:
    """``resolve_pat_access`` and whether the directory verified the user's
    current groups. Unverified (no directory link, directory unavailable, entry
    no longer matching, over-limit response) grants no group access, like a
    verified empty membership; only a change that withdraws authority needs to
    tell the two apart. Password renewal (``require_enabled``) also requires
    current LDAP account status.

    Raises ``DirectoryAccountDisabled`` when the linked directory reports the
    account disabled or deleted."""
    identity, group_claim = await resolve_directory_identity(
        db, user, tenant_id, check_memberships=issued_groups != [], require_enabled=require_enabled,
    )
    groups = []
    claims = {}
    verified = identity is not None
    if identity is not None:
        try:
            claims = await bound_login_claims(db, identity)
            if issued_groups is None:
                groups = identity.groups
            else:
                issued = frozenset(issued_groups)
                groups = [group for group in identity.groups if group in issued]
            # A row rule can use the directory groups claim directly. Keep that
            # claim within the same session scope as the project groups and
            # preserve how the signed value is interpreted by row rules.
            if group_claim in claims:
                claim_value = claims[group_claim]
                if isinstance(claim_value, str):
                    if claim_value not in groups:
                        del claims[group_claim]
                else:
                    verified_groups = set(groups)
                    claims[group_claim] = [value for value in claim_value if value in verified_groups]
        except HTTPException as exc:
            if exc.status_code != 413:
                raise
            # An over-limit directory response grants no group access.
            verified = False

    role = user.role
    mappings = await matching_group_mappings(db, groups)
    tenant_roles = {
        TENANT_ROLES_BY_GROUP_MAPPING.get(mapping.role)
        for mapping in mappings if mapping.project_id is None
    }

    if user.role_source == "sso" and role in TENANT_ROLES_BY_GROUP_MAPPING.values() and role not in tenant_roles:
        # A token can lose a saved grant, but cannot acquire a higher one
        # than the account holds. A remaining verified mapping can narrow it.
        remaining = TENANT_ROLES_BY_GROUP_MAPPING.get(best_group_role(mappings))
        if role == TENANT_ADMIN_ROLE or (role == MODEL_TECHNICAL_ROLE and remaining != TENANT_ADMIN_ROLE):
            role = reconciled_role(remaining)
        else:
            role = reconciled_role(None)
    access = PatAccess(role=role, groups=groups, claims=claims, project_roles=project_group_roles(mappings))
    return access, verified


async def touch_last_used(db: AsyncSession, *, token_prefix: str, user_id) -> None:
    """Best-effort ``last_used_at`` update for the active PAT with *token_prefix*.

    Called by the auth backend AFTER validation succeeds, on the backend's own
    session, so a failed login never advances "last used" and a telemetry write
    failure can never reject a valid PAT. Swallows its own errors.
    """
    try:
        result = await db.execute(
            select(PersonalAccessToken).where(
                PersonalAccessToken.token_prefix == token_prefix,
                PersonalAccessToken.user_id == user_id,
                PersonalAccessToken.revoked_at.is_(None),
            )
        )
        pat = result.scalar_one_or_none()
        if pat is not None:
            pat.last_used_at = datetime.now(timezone.utc)
            await db.commit()
    except Exception:  # noqa: BLE001 — telemetry only, never fail/relect auth
        logger.warning("Failed to update PAT last_used_at", exc_info=True)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
