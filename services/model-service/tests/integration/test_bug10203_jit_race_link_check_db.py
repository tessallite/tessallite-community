"""Bug-10203 (FMS-02): a lost first-login race still passes the account-link check.

Real PostgreSQL. The interleaving is made deterministic: the competing login's
account is committed from a second session at the point the loser holds the
creation-cap lock, i.e. after its "no account" lookup and before its INSERT.
The loser's INSERT then hits a real email or username constraint.

Run with ``TESSALLITE_VERSIONING_DB_URL`` set (see test_versioning_consistency_db).
"""
from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from shared.auth.backend import UserIdentity
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

pytestmark = [pytest.mark.integration]

_TABLES = (
    "local_users",
    "audit_events",
    "idp_group_role_mappings", "user_access_bindings",
    "tenant_settings", "project_settings", "model_settings",
)

EMAIL = "race.user@x.com"


def _identity(source: str, email: str = EMAIL) -> UserIdentity:
    return UserIdentity(email=email, source_backend=source, groups=["staff"])


async def _map_group(factory):
    from shared.db.models import IdpGroupRoleMapping

    async with factory() as s:
        s.add(IdpGroupRoleMapping(idp_group_name="staff", project_id=None, role="modeler"))
        await s.commit()


def _winner(auth_source: str, role: str):
    from shared.db.models import LocalUser

    return LocalUser(
        id=uuid.uuid4(), username="race.user", email=EMAIL,
        hashed_password="x", is_active=True, role=role,
        role_source="manual", auth_source=auth_source, token_version=3,
    )


def _commit_winner_first(factory, winner):
    """Stand in for enforce_create_cap: the rival commits while we wait."""

    async def _cap(_resource, _count_fn, db=None):
        async with factory() as rival:
            rival.add(winner)
            await rival.commit()

    return patch("src.auth.jit.enforce_create_cap", _cap)


async def _users(factory):
    from shared.db.models import LocalUser

    async with factory() as s:
        return (await s.execute(
            select(LocalUser).where(func.lower(LocalUser.email) == EMAIL)
        )).scalars().all()


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_same_provider_race_recovers_onto_one_account(tenant_schema_pool):
    from src.auth.jit import jit_adopt_user

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        await _map_group(factory)
        winner = _winner("saml", "viewer")
        with _commit_winner_first(factory, winner):
            async with factory() as db:
                user, role = await jit_adopt_user(db, _identity("saml"), "acme")

        rows = await _users(factory)
        assert [r.id for r in rows] == [winner.id]
        assert user.id == winner.id and role == "viewer"


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_cross_provider_race_is_refused_without_privilege_change(tenant_schema_pool):
    from shared.db.models import AuditEvent
    from src.auth.jit import jit_adopt_user

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        await _map_group(factory)
        winner = _winner("local", "tenant_admin")
        with _commit_winner_first(factory, winner):
            async with factory() as db:
                with pytest.raises(HTTPException) as exc_info:
                    await jit_adopt_user(db, _identity("saml"), "acme")
        assert exc_info.value.status_code == 403

        rows = await _users(factory)
        assert len(rows) == 1
        assert rows[0].auth_source == "local"
        assert rows[0].role == "tenant_admin"
        assert rows[0].token_version == 3, "refusal must not touch the winner"
        async with factory() as s:
            actions = (await s.execute(select(AuditEvent.action))).scalars().all()
        assert "auth.sso_account_link_refused" in actions


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_concurrent_username_claim_does_not_link_another_email(tenant_schema_pool):
    from src.auth.jit import jit_adopt_user

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        await _map_group(factory)
        winner = _winner("saml", "viewer")
        winner.username, winner.email = EMAIL, "race.user@other.com"
        with _commit_winner_first(factory, winner):
            async with factory() as db:
                user, _ = await jit_adopt_user(db, _identity("saml"), "acme")

        assert user.id != winner.id and user.username != EMAIL
        assert [row.id for row in await _users(factory)] == [user.id]


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_unrelated_integrity_failure_is_not_treated_as_email_race(tenant_schema_pool):
    from src.auth.jit import jit_adopt_user

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        await _map_group(factory)
        with patch("src.auth.jit.hash_password", return_value=None):
            async with factory() as db:
                with pytest.raises(IntegrityError, match="hashed_password"):
                    await jit_adopt_user(db, _identity("saml"), "acme")

        assert await _users(factory) == []


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_account_deleted_after_admission_is_not_recreated_without_a_mapped_group(tenant_schema_pool):
    """Bug-19410: the new account is a first admission; the deleted one no longer counts."""
    from shared.db.models import AuditEvent, UserAccessBinding
    from src.auth.jit import jit_adopt_user, require_external_identity_admitted

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        account = _winner("saml", "viewer")
        async with factory() as s:
            s.add(account)
            await s.commit()
        async with factory() as db:
            await require_external_identity_admitted(db, _identity("saml"))
            async with factory() as administrator:
                await administrator.delete(await administrator.get(type(account), account.id))
                await administrator.commit()
            with pytest.raises(HTTPException) as refused:
                await jit_adopt_user(db, _identity("saml"), "acme")
        assert refused.value.status_code == 403
        assert await _users(factory) == []
        async with factory() as s:
            assert (await s.scalars(select(AuditEvent.action))).all() == ["auth.login_failure"]
            assert (await s.scalars(select(UserAccessBinding))).all() == []

        await _map_group(factory)
        async with factory() as db:
            user, role = await jit_adopt_user(db, _identity("saml"), "acme")
        assert [row.id for row in await _users(factory)] == [user.id] and role == "viewer"
