"""Replica-shared password admission by verified client address.

Pending attempts own transaction-scoped advisory locks, which PostgreSQL
releases on commit, rollback or connection loss. Each slot occupied by a
failure stays unavailable until its deadline. Success only releases the
lock. The system DB owns both states. Addresses deliberately share quotas
across tenant and protocol boundaries.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from shared.db.models import LoginAddressFailure
from shared.refresh_lock_core import lock_id


async def reserve_slot(db: AsyncSession, address: str, ceiling: int) -> int | None:
    failure = LoginAddressFailure
    charged = select(failure.slot).where(
        failure.client_address == address,
        failure.expires_at > func.clock_timestamp(),
    )
    occupied = set((await db.scalars(charged)).all())
    for slot in range(ceiling):
        if slot in occupied:
            continue
        key = lock_id(f"login-address:{address}:{slot}")
        if await db.scalar(select(func.pg_try_advisory_xact_lock(key))):
            # A prior holder may have committed a charge while granting the
            # slot. Check again in a separate READ COMMITTED statement.
            if await db.scalar(charged.where(failure.slot == slot)) is None:
                return slot
    return None


async def charge_slot(db: AsyncSession, address: str, slot: int, seconds: int) -> None:
    failure = LoginAddressFailure
    expiry = func.clock_timestamp() + timedelta(seconds=seconds)
    charge = insert(failure).values(client_address=address, slot=slot, expires_at=expiry)
    await db.execute(charge.on_conflict_do_update(
        index_elements=[failure.client_address, failure.slot],
        set_={"expires_at": expiry},
    ))
    # Keep retention work bounded. Expired rows have no effect on admission,
    # and charging one failure reclaims up to a batch of expired slots.
    expired = select(failure.client_address, failure.slot).where(
        failure.expires_at <= func.statement_timestamp(),
    ).order_by(failure.expires_at).limit(64).with_for_update(skip_locked=True)
    await db.execute(delete(failure).where(
        tuple_(failure.client_address, failure.slot).in_(expired),
    ))
    await db.commit()
