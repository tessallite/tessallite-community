"""Bug-9306: tenant.create / tenant.update write a system_audit_events row.

F-022-03: tenant.delete already emitted pre-commit system_audit; create and
update did not. These tests drive the handlers with a mocked system session
and assert the SystemAuditEvent is added on that session before commit.
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from shared.db.models import SystemAuditEvent, SystemTenant
from shared.schemas.pydantic_models import TenantCreate, TenantUpdate
from src.api import tenants as tmod
from src.auth.middleware import CurrentUser

pytestmark = pytest.mark.unit


def _admin():
    return CurrentUser(
        user_id="root", tenant_id="__system__", email="root@x", role="system_admin"
    )


def _request(host: str = "203.0.113.9"):
    return SimpleNamespace(client=SimpleNamespace(host=host), headers={})


def _session_recording_add():
    sys_db = AsyncMock()
    added: list = []

    def _add(obj):
        added.append(obj)

    sys_db.add = _add
    sys_db.flush = AsyncMock()
    sys_db.commit = AsyncMock()
    sys_db.rollback = AsyncMock()

    async def _refresh(obj):
        if getattr(obj, "created_at", None) is None:
            obj.created_at = datetime.now(timezone.utc)
        obj.updated_at = datetime.now(timezone.utc)
        if isinstance(obj, SystemTenant) and obj.is_builtin_demo is None:
            obj.is_builtin_demo = False  # the column's stored default
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()

    sys_db.refresh = _refresh
    sys_db._added = added
    return sys_db


@pytest.mark.asyncio
async def test_bug_9306_create_tenant_writes_system_audit_row(monkeypatch):
    """Also the guard for Bug-9426, which reported the same gap independently.

    Named here because a guard nobody can find from the issue is not a guard
    for that issue: Bug-9426 read as unguarded until this file was traced by
    hand. The audit call sits INSIDE create_tenant's try, so a create that
    rolls back on IntegrityError leaves no event — an audit row for a tenant
    that was never created would be worse than none.
    """
    @asynccontextmanager
    async def unlocked(*args, **kwargs):
        yield

    monkeypatch.setattr(tmod, "dedicated_advisory_lock", unlocked)
    monkeypatch.setattr(tmod, "enforce_create_cap", AsyncMock())
    monkeypatch.setattr(tmod, "encrypt_str", lambda _u: b"enc")
    monkeypatch.setattr(
        tmod, "normalize_tenant_db_url", lambda _url, slug: f"postgresql+asyncpg://x/{slug}"
    )
    monkeypatch.setattr(tmod, "create_tenant_schemas", AsyncMock(return_value=[]))

    sys_db = _session_recording_add()
    empty = MagicMock()
    empty.scalar_one_or_none.return_value = None
    sys_db.execute = AsyncMock(return_value=empty)

    out = await tmod.create_tenant(
        body=TenantCreate(slug="acme", display_name="Acme Corp"),
        request=_request(),
        sys_db=sys_db,
        _admin=_admin(),
    )

    events = [o for o in sys_db._added if isinstance(o, SystemAuditEvent)]
    tenants = [o for o in sys_db._added if isinstance(o, SystemTenant)]
    assert tenants and tenants[0].slug == "acme"
    assert len(events) == 1
    assert events[0].action == "tenant.create"
    assert events[0].tenant_slug == "acme"
    assert events[0].severity == "critical"
    sys_db.flush.assert_awaited()
    sys_db.commit.assert_awaited()
    assert out.slug == "acme"


@pytest.mark.asyncio
async def test_bug_9306_update_tenant_writes_system_audit_row(monkeypatch):
    """Also the guard for Bug-9426. The event records WHICH fields changed
    (``updates``), so an auditor can tell a display-name edit from a
    deactivation without diffing two snapshots."""
    existing = SystemTenant(
        slug="acme",
        display_name="Old Name",
        encrypted_db_url=b"enc",
        db_schema_prefix="acme",
        is_active=True,
    )
    existing.created_at = datetime.now(timezone.utc)

    sys_db = _session_recording_add()
    found = MagicMock()
    found.scalar_one_or_none.return_value = existing
    sys_db.execute = AsyncMock(return_value=found)

    out = await tmod.update_tenant(
        tenant_id="acme",
        body=TenantUpdate(display_name="New Name"),
        request=_request(),
        sys_db=sys_db,
        _admin=_admin(),
    )

    events = [o for o in sys_db._added if isinstance(o, SystemAuditEvent)]
    assert len(events) == 1
    assert events[0].action == "tenant.update"
    assert events[0].tenant_slug == "acme"
    assert events[0].severity == "critical"
    sys_db.flush.assert_awaited()
    sys_db.commit.assert_awaited()
    assert out.display_name == "New Name"


def _tenant_with_incomplete_deletion():
    tenant = SystemTenant(
        slug="acme",
        display_name="Acme",
        encrypted_db_url=b"enc",
        db_schema_prefix="acme",
        is_active=False,
        deletion_started_at=datetime.now(timezone.utc),
    )
    tenant.id = uuid.uuid4()
    tenant.created_at = datetime.now(timezone.utc)
    tenant.updated_at = datetime.now(timezone.utc)
    return tenant


def _sys_db_finding(tenant):
    sys_db = _session_recording_add()
    found = MagicMock()
    found.scalar_one_or_none.return_value = tenant
    sys_db.execute = AsyncMock(return_value=found)
    return sys_db


@pytest.mark.asyncio
async def test_bug10248_tenant_with_incomplete_deletion_cannot_be_re_enabled():
    """Bug-10248: a tenant whose deletion did not complete admits no work, so
    re-enabling it would show an active tenant that fails every request. The
    re-enable is refused with no change and no audit row; retry the deletion."""
    from fastapi import HTTPException

    tenant = _tenant_with_incomplete_deletion()
    sys_db = _sys_db_finding(tenant)
    with pytest.raises(HTTPException) as raised:
        await tmod.update_tenant(
            tenant_id="acme",
            body=TenantUpdate(is_active=True),
            request=_request(),
            sys_db=sys_db,
            _admin=_admin(),
        )
    assert raised.value.status_code == 409
    assert "Retry the deletion" in raised.value.detail
    assert tenant.is_active is False
    sys_db.commit.assert_not_awaited()
    assert not [o for o in sys_db._added if isinstance(o, SystemAuditEvent)]


@pytest.mark.asyncio
async def test_bug10248_incomplete_deletion_is_visible_and_rename_still_allowed():
    """The deletion marker is on the tenant response, and edits that do not
    re-enable the tenant (a rename that re-sends is_active=false) still apply."""
    tenant = _tenant_with_incomplete_deletion()
    sys_db = _sys_db_finding(tenant)
    out = await tmod.update_tenant(
        tenant_id="acme",
        body=TenantUpdate(display_name="Acme Ltd", is_active=False),
        request=_request(),
        sys_db=sys_db,
        _admin=_admin(),
    )
    assert out.display_name == "Acme Ltd"
    assert out.is_active is False
    assert out.deletion_started_at == tenant.deletion_started_at
