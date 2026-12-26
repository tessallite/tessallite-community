"""Bug-10220: the last-project-admin invariant covers role reductions, not
only DELETE, and demotion and revocation serialise on the same project lock.
Group-mapping changes keep the same invariant under the same lock.

Real PostgreSQL; the grant/revoke endpoint functions run for real with
``get_tenant_db`` pointed at the isolated schema.
"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from tests.integration.test_versioning_consistency_db import (
    _DB_URL,
    _isolated_schema,
    _seed_model,
)

pytestmark = [pytest.mark.integration]

_TABLES = (
    "user_access_bindings",
    "audit_events",
    "personas", "tenant_settings", "project_settings", "model_settings", "local_users",
)

_ADMIN = MagicMock(tenant_id="t", email="owner@x.com", user_id="owner@x.com")


@contextmanager
def _endpoint(factory):
    async def _tenant_db(_tenant_id):
        async with factory() as db:
            db.info["tenant_id"] = _ADMIN.tenant_id
            yield db

    with (
        patch("src.api.access.get_tenant_db", _tenant_db),
        patch("src.api.access.emit_webhook", AsyncMock()),
    ):
        yield


async def _seed_admins(factory, *emails):
    from shared.db.models import LocalUser, Model, UserAccessBinding

    async with factory() as s:
        model_id = await _seed_model(s)
        project_id = (await s.get(Model, model_id)).project_id
        ids = []
        for email in emails:
            b = UserAccessBinding(
                id=uuid.uuid4(), user_identity=email, role="admin",
                project_id=project_id, model_id=None, source="manual",
            )
            s.add_all([b, LocalUser(username=email, email=email, hashed_password="unusable")])
            ids.append(b.id)
        await s.commit()
        return project_id, ids


async def _admin_count(factory, project_id):
    from shared.db.models import UserAccessBinding

    async with factory() as s:
        return len((await s.execute(
            select(UserAccessBinding.id).where(
                UserAccessBinding.project_id == project_id,
                UserAccessBinding.model_id.is_(None),
                UserAccessBinding.role == "admin",
            )
        )).all())


def _demote(email):
    from shared.schemas.domains.governance_advanced import UserAccessBindingCreate

    return UserAccessBindingCreate(user_identity=email, role="modeler")


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_sole_admin_cannot_be_demoted_by_grant(tenant_schema_pool):
    from src.api.access import grant_access

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        project_id, _ids = await _seed_admins(factory, "a@x.com")
        with _endpoint(factory):
            with pytest.raises(HTTPException) as exc_info:
                await grant_access(project_id, _demote("a@x.com"), _ADMIN)
        assert exc_info.value.status_code == 409
        assert await _admin_count(factory, project_id) == 1


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_direct_replacement_admin_must_be_active(tenant_schema_pool, monkeypatch):
    from shared.auth.backend import UserIdentity
    from src.auth.directory_account import DirectoryAccountDisabled
    from src.auth.ldap_backend import LdapAuthBackend
    from shared.db.models import LocalUser
    from src.api.access import grant_access

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        project_id, _ids = await _seed_admins(factory, "a@x.com", "b@x.com")
        with _endpoint(factory):
            async with factory() as db:
                replacement = await db.scalar(select(LocalUser).where(LocalUser.email == "b@x.com"))
                replacement.is_active = False
                await db.commit()
                with pytest.raises(HTTPException, match="sole project admin") as exc_info:
                    await grant_access(project_id, _demote("a@x.com"), _ADMIN)
                assert exc_info.value.status_code == 409
                assert await _admin_count(factory, project_id) == 2
                replacement.is_active = True
                replacement.auth_source = "ldap"
                replacement.sso_token_attributes = {"ldap_entry_id": "entryUUID:6162"}
                await db.commit()
            lookup = AsyncMock(side_effect=DirectoryAccountDisabled)
            monkeypatch.setattr(LdapAuthBackend, "lookup_linked_user", lookup)
            with pytest.raises(HTTPException, match="sole project admin"):
                await grant_access(project_id, _demote("a@x.com"), _ADMIN)
            lookup.side_effect = None
            lookup.return_value = UserIdentity(email="b@x.com", groups=[])
            await grant_access(project_id, _demote("a@x.com"), _ADMIN)
        assert await _admin_count(factory, project_id) == 1


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize("operation", ["revoke", "demote"])
async def test_admin_removal_requires_a_verified_replacement(tenant_schema_pool, monkeypatch, operation):
    from shared.auth.backend import UserIdentity
    from shared.db.models import IdpGroupRoleMapping, LocalUser, UserAccessBinding
    from src.api.access import grant_access, revoke_access
    from src.auth.directory_account import DirectoryAccountDisabled
    from src.auth.ldap_backend import LdapAuthBackend

    group = "project-admins"
    lookup = AsyncMock()
    monkeypatch.setattr(LdapAuthBackend, "lookup_linked_user", lookup)
    tables = (*_TABLES, "idp_group_role_mappings", "row_security_rules")
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _schema):
        project_id, (a_id, b_id) = await _seed_admins(factory, "a@x.com", "b@x.com")
        async with factory() as db:
            user = await db.scalar(select(LocalUser).where(LocalUser.email == "b@x.com"))
            user.auth_source = "ldap"
            user.sso_token_attributes = {"ldap_entry_id": "entryUUID:linked-account"}
            (await db.get(UserAccessBinding, b_id)).source = "sso_group"
            db.add(IdpGroupRoleMapping(idp_group_name=group, project_id=project_id, role="admin"))
            await db.commit()

        async def remove_admin(binding_id, email):
            if operation == "revoke":
                await revoke_access(project_id, binding_id, _ADMIN)
            else:
                await grant_access(project_id, _demote(email), _ADMIN)

        with _endpoint(factory):
            for identity in (UserIdentity(email="b@x.com", groups=[]), None):
                lookup.return_value = identity
                with pytest.raises(HTTPException, match="sole project admin") as exc_info:
                    await remove_admin(a_id, "a@x.com")
                assert exc_info.value.status_code == 409
                assert await _admin_count(factory, project_id) == 2

            # The persisted role can lag a mapping change. PAT authorization
            # uses the current mapped role for this same project binding.
            async with factory() as db:
                (await db.get(UserAccessBinding, b_id)).role = "viewer"
                await db.commit()
            # An account its directory reports disabled is no replacement admin.
            lookup.side_effect = DirectoryAccountDisabled
            with pytest.raises(HTTPException, match="sole project admin") as exc_info:
                await remove_admin(a_id, "a@x.com")
            assert exc_info.value.status_code == 409
            lookup.side_effect = None
            lookup.return_value = UserIdentity(email="b@x.com", groups=[group])
            await remove_admin(a_id, "a@x.com")

        async with factory() as db:
            reduced = await db.get(UserAccessBinding, a_id)
            if operation == "revoke":
                assert reduced is None
            else:
                assert reduced.role == "modeler"

        with _endpoint(factory):
            for identity in (UserIdentity(email="b@x.com", groups=[group]), None):
                lookup.return_value = identity
                with pytest.raises(HTTPException, match="sole project admin") as exc_info:
                    await remove_admin(b_id, "b@x.com")
                assert exc_info.value.status_code == 409
        async with factory() as db:
            binding = await db.get(UserAccessBinding, b_id)
            assert binding.role == "viewer"
            assert binding.source == "sso_group"


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_racing_revoke_and_demotion_cannot_leave_zero_admins(tenant_schema_pool):
    from src.api.access import grant_access, revoke_access

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        project_id, (a_id, _b_id) = await _seed_admins(factory, "a@x.com", "b@x.com")
        with _endpoint(factory):
            results = await asyncio.gather(
                revoke_access(project_id, a_id, _ADMIN),
                grant_access(project_id, _demote("b@x.com"), _ADMIN),
                return_exceptions=True,
            )
        refused = [r for r in results if isinstance(r, HTTPException)]
        assert len(refused) == 1 and refused[0].status_code == 409
        assert await _admin_count(factory, project_id) == 1


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_bug10227_revoke_reads_the_role_under_the_project_lock(tenant_schema_pool):
    """B starts as a viewer. While a revoke of B is waiting for the project
    lock, B is promoted and A demoted (B becomes the sole admin). The revoke
    must see B's CURRENT role and refuse, not delete the last admin."""
    from shared.db.models import UserAccessBinding
    from src.api import access
    from src.api.access import revoke_access

    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        project_id, (a_id,) = await _seed_admins(factory, "a@x.com")
        async with factory() as s:
            b = UserAccessBinding(
                id=uuid.uuid4(), user_identity="b@x.com", role="viewer",
                project_id=project_id, model_id=None, source="manual",
            )
            s.add(b)
            await s.commit()
            b_id = b.id

        holder = factory()  # a concurrent admin change holds the project lock
        holder.info["tenant_id"] = _ADMIN.tenant_id
        await access._lock_project_grants(holder, project_id=project_id)
        with _endpoint(factory):
            revoke = asyncio.create_task(revoke_access(project_id, b_id, _ADMIN))
            await asyncio.sleep(0.3)
            assert not revoke.done(), "revoke must wait for the project lock"
            (await holder.get(UserAccessBinding, b_id)).role = "admin"   # promote B
            (await holder.get(UserAccessBinding, a_id)).role = "modeler"  # demote A
            await holder.commit()
            await holder.close()
            with pytest.raises(HTTPException) as exc_info:
                await revoke
        assert exc_info.value.status_code == 409
        assert await _admin_count(factory, project_id) == 1


@contextmanager
def _mapping_endpoints(factory, monkeypatch, groups):
    """Mapping and access endpoints on the isolated schema. ``b@x.com`` signs
    in over LDAP and its directory groups are ``groups``."""
    from shared.auth.backend import UserIdentity
    from src.auth.ldap_backend import LdapAuthBackend

    async def _tenant_db(_tenant_id):
        async with factory() as db:
            db.info["tenant_id"] = _ADMIN.tenant_id
            yield db

    monkeypatch.setattr(
        LdapAuthBackend, "lookup_linked_user",
        AsyncMock(return_value=UserIdentity(email="b@x.com", groups=groups)),
    )
    with _endpoint(factory), patch("src.api.group_mappings.get_tenant_db", _tenant_db):
        yield


async def _seed_group_admin(factory, project_id, binding_id, *, linked=True):
    """Turn ``b@x.com``'s binding into a group binding behind an admin mapping.
    ``linked``: the account is linked to the directory, so its live role is known."""
    from shared.db.models import IdpGroupRoleMapping, LocalUser, UserAccessBinding

    async with factory() as db:
        if linked:
            user = await db.scalar(select(LocalUser).where(LocalUser.email == "b@x.com"))
            user.auth_source = "ldap"
            user.sso_token_attributes = {"ldap_entry_id": "entryUUID:linked-account"}
        (await db.get(UserAccessBinding, binding_id)).source = "sso_group"
        mapping = IdpGroupRoleMapping(idp_group_name="project-admins", project_id=project_id, role="admin")
        db.add(mapping)
        await db.commit()
        return mapping.id


async def _mapping_role(factory, mapping_id):
    from shared.db.models import IdpGroupRoleMapping

    async with factory() as db:
        mapping = await db.get(IdpGroupRoleMapping, mapping_id)
        return None if mapping is None else mapping.role


async def _change_mapping(operation, mapping_id):
    from src.api.group_mappings import GroupMappingUpdate, delete_group_mapping, update_group_mapping

    if operation == "delete":
        await delete_group_mapping(mapping_id, _ADMIN)
    else:
        await update_group_mapping(mapping_id, GroupMappingUpdate(role="viewer"), _ADMIN)


_MAPPING_TABLES = (*_TABLES, "idp_group_role_mappings", "row_security_rules")


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
@pytest.mark.parametrize(("operation", "linked", "directory_up"), [
    ("demote", True, True), ("delete", True, True), ("delete", False, True),
    ("demote", True, False), ("delete", True, False),
])
async def test_group_mapping_change_cannot_remove_the_last_working_admin(
    tenant_schema_pool, monkeypatch, operation, linked, directory_up,
):
    """A project admin mapping that carries the project's only working admin
    cannot be demoted or deleted, whether that admin's role is known from the
    directory or only from the last sign-in, or the directory cannot confirm
    the groups of a member stored below admin; with another admin it can
    (Bug-15716, Bug-17078)."""
    from shared.db.models import LocalUser, UserAccessBinding
    from src.auth.ldap_backend import LdapAuthBackend
    from src.auth.pat import resolve_pat_access

    async with _isolated_schema(pool=tenant_schema_pool, tables=_MAPPING_TABLES) as (factory, _schema):
        project_id, (a_id, b_id) = await _seed_admins(factory, "a@x.com", "b@x.com")
        mapping_id = await _seed_group_admin(factory, project_id, b_id, linked=linked)
        async with factory() as db:
            await db.delete(await db.get(UserAccessBinding, a_id))
            if not directory_up:
                # Stored at an earlier sign-in, before the mapping became admin.
                (await db.get(UserAccessBinding, b_id)).role = "viewer"
            await db.commit()

        with _mapping_endpoints(factory, monkeypatch, ["project-admins"]):
            directory = LdapAuthBackend.lookup_linked_user
            if not directory_up:
                monkeypatch.setattr(LdapAuthBackend, "lookup_linked_user", AsyncMock(return_value=None))
            with pytest.raises(HTTPException, match="no administrator") as exc_info:
                await _change_mapping(operation, mapping_id)
            assert exc_info.value.status_code == 409
            assert await _mapping_role(factory, mapping_id) == "admin"

            if not directory_up:
                monkeypatch.setattr(LdapAuthBackend, "lookup_linked_user", directory)
                async with factory() as db:
                    user = await db.scalar(select(LocalUser).where(LocalUser.email == "b@x.com"))
                    access = await resolve_pat_access(db, user, _ADMIN.tenant_id)
                assert access.project_roles.get(project_id) == "admin"
                monkeypatch.setattr(LdapAuthBackend, "lookup_linked_user", AsyncMock(return_value=None))

            async with factory() as db:
                db.add(UserAccessBinding(
                    user_identity="a@x.com", role="admin", project_id=project_id, source="manual",
                ))
                await db.commit()
            await _change_mapping(operation, mapping_id)
        assert await _mapping_role(factory, mapping_id) == (None if operation == "delete" else "viewer")


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_admin_mapping_without_a_working_admin_can_be_removed(tenant_schema_pool, monkeypatch):
    """A mapping that gives no one admin today (no member of its group holds
    admin) can be deleted even though the project has no working admin."""
    from shared.db.models import UserAccessBinding

    async with _isolated_schema(pool=tenant_schema_pool, tables=_MAPPING_TABLES) as (factory, _schema):
        project_id, (a_id, b_id) = await _seed_admins(factory, "a@x.com", "b@x.com")
        mapping_id = await _seed_group_admin(factory, project_id, b_id)
        async with factory() as db:
            await db.delete(await db.get(UserAccessBinding, a_id))
            (await db.get(UserAccessBinding, b_id)).role = "viewer"
            await db.commit()
        with _mapping_endpoints(factory, monkeypatch, []):
            await _change_mapping("delete", mapping_id)
        assert await _mapping_role(factory, mapping_id) is None


@pytest.mark.asyncio
@pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured")
async def test_mapping_demotion_waits_for_a_concurrent_admin_revoke(tenant_schema_pool, monkeypatch):
    """While an access change holds the project lock and revokes the direct
    admin, a demotion of the group admin mapping waits, then sees the revoke
    and is refused (Bug-15716)."""
    from shared.db.models import UserAccessBinding
    from src.api import access

    async with _isolated_schema(pool=tenant_schema_pool, tables=_MAPPING_TABLES) as (factory, _schema):
        project_id, (a_id, b_id) = await _seed_admins(factory, "a@x.com", "b@x.com")
        mapping_id = await _seed_group_admin(factory, project_id, b_id)
        holder = factory()
        holder.info["tenant_id"] = _ADMIN.tenant_id
        await access._lock_project_grants(holder, project_id=project_id)
        with _mapping_endpoints(factory, monkeypatch, ["project-admins"]):
            change = asyncio.create_task(_change_mapping("demote", mapping_id))
            await asyncio.sleep(0.3)
            assert not change.done(), "a mapping change must wait for the project lock"
            await holder.delete(await holder.get(UserAccessBinding, a_id))
            await holder.commit()
            await holder.close()
            with pytest.raises(HTTPException, match="no administrator") as exc_info:
                await change
        assert exc_info.value.status_code == 409
        assert await _mapping_role(factory, mapping_id) == "admin"
