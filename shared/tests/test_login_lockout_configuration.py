"""Validate the account quota configuration and its opt-out."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from shared.auth import lockout
from shared.config.settings import Settings


def test_bug10060_zero_is_accepted_so_the_lock_can_be_switched_off():
    """The previous ge=1 made the account lock impossible to disable."""
    assert Settings(TESSALLITE_LOGIN_LOCKOUT_MAX_FAILURES=0).TESSALLITE_LOGIN_LOCKOUT_MAX_FAILURES == 0


@pytest.mark.parametrize("value", [-1, "five", 1.5])
def test_bug10060_malformed_thresholds_are_still_rejected(value):
    """Disabling is deliberate (0); a negative or non-integer value is not."""
    with pytest.raises(ValidationError):
        Settings(TESSALLITE_LOGIN_LOCKOUT_MAX_FAILURES=value)


@pytest.mark.asyncio
async def test_bug10060_disabled_lockout_never_queries_the_database(monkeypatch):
    """Disabled must cost nothing: no row read, no row lock, no failure row."""
    monkeypatch.setattr(lockout, "_MAX_FAILURES", 0)
    db = AsyncMock()
    await lockout.assert_not_locked(db, "acme-demo", "viewer@example.com")
    await lockout.record_login_failure(db, "acme-demo", "viewer@example.com")
    db.execute.assert_not_called()
    db.commit.assert_not_awaited()


def test_bug9833_demo_threshold_accepts_one_thousand():
    settings = Settings(TESSALLITE_LOGIN_LOCKOUT_MAX_FAILURES=1000)
    assert settings.TESSALLITE_LOGIN_LOCKOUT_MAX_FAILURES == 1000


@pytest.mark.asyncio
async def test_bug9833_demo_threshold_releases_row_locked_under_default(monkeypatch):
    monkeypatch.setattr(lockout, "_MAX_FAILURES", 1000)
    row = SimpleNamespace(
        failed_count=5,
        locked_until=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    monkeypatch.setattr(lockout, "_get", AsyncMock(return_value=row))

    await lockout.assert_not_locked(AsyncMock(), "acme-demo", "viewer@example.com")


@pytest.mark.asyncio
async def test_bug9833_demo_threshold_blocks_at_one_thousand(monkeypatch):
    monkeypatch.setattr(lockout, "_MAX_FAILURES", 1000)
    row = SimpleNamespace(
        failed_count=1000,
        locked_until=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    monkeypatch.setattr(lockout, "_get", AsyncMock(return_value=row))

    with pytest.raises(HTTPException) as exc_info:
        await lockout.assert_not_locked(
            AsyncMock(), "acme-demo", "viewer@example.com"
        )

    assert exc_info.value.status_code == 429
