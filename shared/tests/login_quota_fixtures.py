"""Isolate address quota I/O for transport tests; SQL behavior lives in integration."""
from contextlib import asynccontextmanager

import pytest

from shared.middleware import rate_limiter


@pytest.fixture
def address_quota_transport(monkeypatch):
    occupied = {}
    charged = {}

    @asynccontextmanager
    async def db():
        transaction = []
        try:
            yield transaction
        finally:
            for address, slot in transaction:
                occupied[address].remove(slot)

    async def reserve(transaction, address, ceiling):
        pending = occupied.setdefault(address, set())
        failures = charged.setdefault(address, set())
        for slot in range(ceiling):
            if slot not in pending and slot not in failures:
                pending.add(slot)
                transaction.append((address, slot))
                return slot
        return None

    async def charge(_transaction, address, slot, _seconds):
        charged[address].add(slot)

    monkeypatch.setattr(rate_limiter, "login_address_db", db)
    monkeypatch.setattr(rate_limiter, "reserve_slot", reserve)
    monkeypatch.setattr(rate_limiter, "charge_slot", charge)
