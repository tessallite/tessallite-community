"""Bug-9310: a failed tenant create releases only the schemas it created.

The schemas are committed before the tenant row and its audit event. These
tests fail that later commit and assert what happens to the schemas.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from shared.schemas.pydantic_models import TenantCreate
from src.api import tenants as tmod
from src.auth.middleware import CurrentUser

pytestmark = pytest.mark.unit

_URL = "postgresql+asyncpg://x/acme"


def _admin():
    return CurrentUser(
        user_id="root", tenant_id="__system__", email="root@x", role="system_admin"
    )


def _sys_db(*, commit_error: Exception, winner_id=None):
    """Slug check finds nothing; the commit fails; the post-rollback lookup
    finds ``winner_id`` (a tenant a concurrent create committed)."""
    sys_db = AsyncMock()
    sys_db.add = MagicMock()
    before, after = MagicMock(), MagicMock()
    before.scalar_one_or_none.return_value = None
    after.scalar_one_or_none.return_value = winner_id
    sys_db.execute = AsyncMock(side_effect=[before, after])
    sys_db.commit = AsyncMock(side_effect=commit_error)
    return sys_db


@pytest.fixture
def provisioning(monkeypatch):
    # These unit tests isolate compensation. The overlapping-create integration
    # tests exercise the real dedicated database lock through create_tenant.
    @asynccontextmanager
    async def unlocked(*args, **kwargs):
        yield

    monkeypatch.setattr(tmod, "dedicated_advisory_lock", unlocked)
    monkeypatch.setattr(tmod, "enforce_create_cap", AsyncMock())
    monkeypatch.setattr(tmod, "encrypt_str", lambda _u: b"enc")
    monkeypatch.setattr(tmod, "normalize_tenant_db_url", lambda _url, _slug: _URL)
    monkeypatch.setattr(tmod, "system_audit", AsyncMock())
    created = AsyncMock(return_value=["acme_meta"])
    release = AsyncMock(return_value=[])
    monkeypatch.setattr(tmod, "create_tenant_schemas", created)
    monkeypatch.setattr(tmod, "release_tenant_schemas", release)
    return release


async def _create(sys_db):
    return await tmod.create_tenant(
        body=TenantCreate(slug="acme", display_name="Acme"),
        request=SimpleNamespace(client=None, headers={}),
        sys_db=sys_db,
        _admin=_admin(),
    )


@pytest.mark.asyncio
async def test_an_audit_failure_releases_the_schemas_this_attempt_created(provisioning):
    sys_db = _sys_db(commit_error=RuntimeError("audit flush failed"))

    with pytest.raises(RuntimeError, match="audit flush failed"):
        await _create(sys_db)

    sys_db.rollback.assert_awaited()
    provisioning.assert_awaited_once_with(_URL, ["acme_meta"])


@pytest.mark.asyncio
async def test_a_lost_slug_race_keeps_the_schemas_the_winning_tenant_uses(provisioning):
    sys_db = _sys_db(commit_error=IntegrityError("insert", {}, Exception("dup")), winner_id="t-1")

    with pytest.raises(HTTPException) as err:
        await _create(sys_db)

    assert err.value.status_code == 409
    provisioning.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_unreadable_system_db_leaves_the_schemas_and_keeps_the_error(provisioning):
    sys_db = _sys_db(commit_error=RuntimeError("connection lost"))
    no_tenant = MagicMock()
    no_tenant.scalar_one_or_none.return_value = None
    sys_db.execute = AsyncMock(side_effect=[no_tenant, RuntimeError("down")])

    with pytest.raises(RuntimeError, match="connection lost"):
        await _create(sys_db)

    provisioning.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_conflict_with_no_surviving_tenant_still_releases(provisioning):
    sys_db = _sys_db(commit_error=IntegrityError("insert", {}, Exception("dup")))

    with pytest.raises(HTTPException) as err:
        await _create(sys_db)

    assert err.value.status_code == 409
    provisioning.assert_awaited_once_with(_URL, ["acme_meta"])
