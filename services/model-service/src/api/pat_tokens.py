"""Personal Access Token (PAT) management API (Bug-7314).

Any authenticated non-embed user can mint, list, and revoke their OWN Personal
Access Tokens. A PAT lets SSO users (who have no password) authenticate BI
clients: the plaintext is shown ONCE at creation and used as the password in
Excel (XMLA Basic) / Power BI (PostgreSQL :5433).

Ownership is enforced end to end: every query is scoped to the caller's own
``local_users`` row in the caller's own tenant. A user can never see or revoke
another user's token, and the plaintext is never retrievable after creation.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select

from shared.audit.logger import audit_required
from shared.auth.middleware import bound_local_user_query
from shared.config.resolver import get_setting
from shared.db.models import LocalUser, PersonalAccessToken
from shared.db.session import get_tenant_db
from shared.security.credential_crypto import encrypt_blob
from shared.schemas.domains.auth import PAT_DEFAULT_EXPIRES_DAYS
from shared.schemas.pydantic_models import (
    PersonalAccessTokenCreate,
    PersonalAccessTokenCreateResponse,
    PersonalAccessTokenResponse,
)
from src.auth.middleware import CurrentUser, require_human_user
from src.auth.ntlm import nt_hash
from src.auth.pat import generate_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth/tokens", tags=["auth", "personal-access-tokens"])


async def _resolve_local_user(db, current_user: CurrentUser, *, for_update: bool = False) -> LocalUser:
    """Resolve the caller's local account in the current tenant."""
    query = bound_local_user_query(current_user.account_id, current_user.email)
    if for_update:
        query = query.with_for_update()
    user = (await db.execute(query)).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return user


@router.post(
    "",
    response_model=PersonalAccessTokenCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_token(
    body: PersonalAccessTokenCreate,
    current_user: CurrentUser = Depends(require_human_user),
) -> PersonalAccessTokenCreateResponse:
    """Mint a new PAT for the authenticated user. Returns the plaintext ONCE."""
    plaintext, token_prefix, token_hash = await asyncio.to_thread(generate_token)
    async for db in get_tenant_db(current_user.tenant_id):
        # Serialize minting with account disable, which updates this row and
        # revokes all its PATs in the same transaction.
        user = await _resolve_local_user(db, current_user, for_update=True)
        if not user.is_active or user.token_version != (current_user.token_version or 0):
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        issued_at = datetime.now(timezone.utc)
        expires_at = issued_at + timedelta(days=body.expires_in_days or PAT_DEFAULT_EXPIRES_DAYS)
        # Bug-10554: the NT hash is kept only where the tenant accepts NTLM
        # sign-in with access tokens, encrypted like any stored credential.
        ntlm_hash = None
        if await get_setting("xmla.windows_auth.ntlm_token_fallback", tenant_session=db):
            ntlm_hash = encrypt_blob(nt_hash(plaintext))
        pat = PersonalAccessToken(
            user_id=user.id,
            token_hash=token_hash,
            token_prefix=token_prefix,
            label=body.label or "",
            created_at=issued_at,
            expires_at=expires_at,
            ntlm_hash_encrypted=ntlm_hash,
        )
        db.add(pat)
        await db.flush()
        await audit_required(
            db, action="pat.create", severity="critical",
            actor_id=user.id, actor_email=user.email,
            target_type="personal_access_token", target_id=pat.id,
            detail={"expires_at": expires_at.isoformat()},
        )
        await db.commit()
        await db.refresh(pat)
        # Never log the plaintext or the hash. The prefix is non-secret.
        logger.info(
            "PAT minted (prefix=%s) for user %s in tenant %s",
            token_prefix, user.email, current_user.tenant_id,
        )
        return PersonalAccessTokenCreateResponse(
            token=plaintext,
            pat=PersonalAccessTokenResponse.model_validate(pat),
        )


@router.get("", response_model=list[PersonalAccessTokenResponse])
async def list_tokens(
    current_user: CurrentUser = Depends(require_human_user),
) -> list[PersonalAccessTokenResponse]:
    """List the authenticated user's PATs (metadata only; no plaintext/hash)."""
    async for db in get_tenant_db(current_user.tenant_id):
        user = await _resolve_local_user(db, current_user)
        result = await db.execute(
            select(PersonalAccessToken)
            .where(PersonalAccessToken.user_id == user.id)
            .order_by(PersonalAccessToken.created_at.desc())
        )
        rows = result.scalars().all()
        return [PersonalAccessTokenResponse.model_validate(r) for r in rows]


@router.delete("/{token_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_token(
    token_id: str,
    current_user: CurrentUser = Depends(require_human_user),
) -> None:
    """Revoke one of the authenticated user's PATs.

    Ownership is enforced by filtering on the caller's ``user_id`` — a token
    that exists but belongs to another user is reported as 404, never revoked.
    Revocation is a soft delete (sets ``revoked_at``): the row is retained for
    audit, and validation rejects any revoked token on every subsequent use.
    """
    try:
        token_uuid = uuid.UUID(token_id)
    except (ValueError, AttributeError, TypeError):
        # A malformed id can never match a real row; report as not-found rather
        # than letting the DB driver raise a 500 on an invalid UUID literal.
        raise HTTPException(status_code=404, detail="Token not found")

    async for db in get_tenant_db(current_user.tenant_id):
        user = await _resolve_local_user(db, current_user)
        result = await db.execute(
            select(PersonalAccessToken).where(
                PersonalAccessToken.id == token_uuid,
                PersonalAccessToken.user_id == user.id,
            ).with_for_update()
        )
        pat = result.scalar_one_or_none()
        if pat is None:
            raise HTTPException(status_code=404, detail="Token not found")
        if pat.revoked_at is None:
            pat.revoked_at = datetime.now(timezone.utc)
            # A revoked token keeps no NTLM-usable secret.
            pat.ntlm_hash_encrypted = None
            await audit_required(
                db, action="pat.revoke", severity="critical",
                actor_id=user.id, actor_email=user.email,
                target_type="personal_access_token", target_id=pat.id,
            )
            await db.commit()
            logger.info(
                "PAT revoked (prefix=%s) by user %s in tenant %s",
                pat.token_prefix, user.email, current_user.tenant_id,
            )
