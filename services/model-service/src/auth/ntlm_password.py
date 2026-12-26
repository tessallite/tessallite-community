"""NTLM sign-in with a local account's password (Bug-12522).

Owner ruling (question 14): with the tenant setting
``xmla.windows_auth.ntlm_password_sign_in`` on, a local account's password
also works for XMLA Windows (NTLM) sign-in, so DAX Studio, Tabular Editor and
Power BI Desktop outside the domain can use it. NTLM proves the password over
its NT hash, so the hash is kept, encrypted with the credential key, on the
user row. It is written when the password is known (a successful password
sign-in, account creation, a reset) and only for local accounts; turning the
setting off deletes every stored hash. Directory and SSO accounts keep
Kerberos or personal access tokens.
"""
from __future__ import annotations

import hmac
import logging
from typing import Callable

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.config.resolver import get_setting
from shared.db.models import LocalUser, TenantSetting
from shared.security.credential_crypto import decrypt_blob, encrypt_blob
from src.auth.ntlm import nt_hash

logger = logging.getLogger(__name__)

SETTING = "xmla.windows_auth.ntlm_password_sign_in"


async def enabled(db: AsyncSession) -> bool:
    return bool(await get_setting(SETTING, tenant_session=db))


async def lock_setting(db: AsyncSession) -> bool:
    """Serialize hash writes and setting changes until commit/rollback.

    Authority/key: this tenant schema's setting row, created off if absent.
    PostgreSQL owns the lock across replicas; transaction end (including
    disconnect) releases it. There is one row per tenant, no process state or
    TTL. Read the locked value directly so a replica's cache cannot retain
    hashes after disable. Lock before flushing any pending user-row changes
    to keep the same setting -> users lock order as deletion.
    """
    with db.no_autoflush:
        await db.execute(pg_insert(TenantSetting).values(
            key=SETTING, value_json=False,
        ).on_conflict_do_nothing(index_elements=["key"]))
        value = (await db.execute(
            select(TenantSetting.value_json).where(TenantSetting.key == SETTING).with_for_update()
        )).scalar_one()
    return bool(value)


async def stored_hash(db: AsyncSession, user: LocalUser, password: str) -> bytes | None:
    """The value to store for *user*'s new *password*: its encrypted NT hash
    when the tenant accepts NTLM password sign-in, else ``None``."""
    if getattr(user, "auth_source", "local") != "local" or not await lock_setting(db):
        return None
    return encrypt_blob(nt_hash(password))


async def remember(db: AsyncSession, user: LocalUser, password: str) -> None:
    """After a successful password sign-in, keep *user*'s NT hash current.

    Writes only when the stored hash is missing or belongs to another
    password. Best effort: a failure never rejects the sign-in.
    """
    try:
        if getattr(user, "auth_source", "local") != "local" or not await lock_setting(db):
            return
        wanted = nt_hash(password)
        current = user.ntlm_password_hash_encrypted
        if current is not None:
            try:
                if hmac.compare_digest(decrypt_blob(current), wanted):
                    return
            except Exception:  # noqa: BLE001 — a hash from an older key is replaced
                pass
        user.ntlm_password_hash_encrypted = encrypt_blob(wanted)
        await db.commit()
    except Exception:  # noqa: BLE001 — sign-in already succeeded
        logger.warning("NTLM password hash could not be stored for a local user", exc_info=True)
        await db.rollback()


async def forget_all(db: AsyncSession) -> None:
    """Delete every stored password NT hash (the setting was turned off)."""
    await db.execute(
        update(LocalUser)
        .where(LocalUser.ntlm_password_hash_encrypted.is_not(None))
        .values(ntlm_password_hash_encrypted=None)
    )


async def validate_password_ntlm(
    db: AsyncSession, *, email: str, verify: Callable[[bytes], bool]
) -> LocalUser | None:
    """The active local user with *email* whose stored password NT hash
    *verify* accepts, or ``None``."""
    email = (email or "").strip().lower()
    user = (
        await db.execute(
            select(LocalUser).where(
                func.lower(LocalUser.email) == email,
                LocalUser.ntlm_password_hash_encrypted.is_not(None),
            )
        )
    ).scalar_one_or_none()
    if user is None or not user.is_active or getattr(user, "auth_source", "local") != "local":
        return None
    try:
        hashed = decrypt_blob(user.ntlm_password_hash_encrypted)
    except Exception:  # noqa: BLE001 — a hash from an older key does not sign in
        logger.warning("NTLM sign-in: a password hash could not be decrypted")
        return None
    return user if verify(hashed) else None
