"""Account provisioning, administration and group bindings on real PostgreSQL.

The sign-in (``jit_adopt_user``), user-administration and sign-in settings
functions run for real against an isolated tenant schema; the authority fence
uses the test system database. Each case uses its own tenant identity so its
authority locks are independent of other tests.
"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException, Request
from sqlalchemy import select

from shared.auth.backend import UserIdentity
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema, _seed_model

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _DB_URL, reason="no versioning DB URL configured"),
]

_TABLES = (
    "local_users", "user_access_bindings", "idp_group_role_mappings", "audit_events",
    "personal_access_tokens", "tenant_settings", "project_settings", "model_settings", "row_security_rules",
)


def _admin(tenant):
    from src.auth.middleware import CurrentUser

    return CurrentUser(user_id="owner@x.com", email="owner@x.com", tenant_id=tenant, role="tenant_admin")


@contextmanager
def _routes(factory, tenant):
    async def tenant_db(_tenant):
        assert _tenant == tenant
        async with factory() as db:
            db.info["tenant_id"] = tenant
            yield db

    with (
        patch("src.api.auth.get_tenant_db", tenant_db),
        patch("src.api.auth.get_tenant_maintenance_db", tenant_db),
        patch("src.api.sso.get_tenant_db", tenant_db),
        patch("src.api.access.get_tenant_db", tenant_db),
        patch("src.api.projects.get_tenant_db", tenant_db),
        patch("src.api.auth.emit_webhook", AsyncMock()),
        patch("src.api.access.emit_webhook", AsyncMock()),
    ):
        yield


def _saml(email, groups):
    return UserIdentity(email=email, source_backend="saml", groups=groups, groups_claim_present=True)


async def _sign_in(factory, tenant, identity):
    from src.auth.jit import jit_adopt_user

    async with factory() as db:
        user, role = await jit_adopt_user(db, identity, tenant)
        return user, role


async def _bindings(factory, email):
    from shared.db.models import UserAccessBinding

    async with factory() as db:
        return list((await db.execute(
            select(UserAccessBinding).where(UserAccessBinding.user_identity == email)
        )).scalars().all())


async def _audits(factory, action):
    from shared.db.models import AuditEvent

    async with factory() as db:
        return list((await db.execute(
            select(AuditEvent).where(AuditEvent.action == action)
        )).scalars().all())


async def _seed_project(factory, *mappings):
    from shared.db.models import IdpGroupRoleMapping, Model

    async with factory() as db:
        model_id = await _seed_model(db)
        project_id = (await db.get(Model, model_id)).project_id
        for group, scoped, role in mappings:
            db.add(IdpGroupRoleMapping(
                idp_group_name=group, project_id=project_id if scoped else None, role=role,
            ))
        await db.commit()
        return project_id, model_id


@pytest.mark.asyncio
async def test_deleting_a_user_removes_its_bindings_so_a_new_account_inherits_nothing(tenant_schema_pool):
    """Bug-13798: access bindings are keyed by e-mail and go with the account."""
    from shared.db.models import LocalUser, UserAccessBinding
    from src.api.auth import delete_user

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        project_id, model_id = await _seed_project(factory, ("staff", False, "viewer"))
        async with factory() as db:
            leaver = LocalUser(username="leaver", email="leaver@x.com", hashed_password="x",
                               role="member", auth_source="saml")
            db.add_all([leaver,
                        UserAccessBinding(user_identity="leaver@x.com", role="admin", project_id=project_id),
                        UserAccessBinding(user_identity="leaver@x.com", role="viewer",
                                          project_id=project_id, model_id=model_id)])
            await db.commit()
        with _routes(factory, tenant):
            await delete_user(str(leaver.id), _admin(tenant))

        assert await _bindings(factory, "leaver@x.com") == []
        [event] = await _audits(factory, "user.delete")
        assert sorted(b["role"] for b in event.detail["removed_bindings"]) == ["admin", "viewer"]

        user, _role = await _sign_in(factory, tenant, _saml("leaver@x.com", ["staff"]))
        assert user.id != leaver.id
        assert await _bindings(factory, "leaver@x.com") == []


@pytest.mark.asyncio
async def test_two_directory_users_sharing_an_email_local_part_are_both_provisioned(tenant_schema_pool):
    """Bug-13796: the provisioned username is the unique e-mail, not its local part."""
    tenant = f"t-{uuid.uuid4().hex[:8]}"
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        await _seed_project(factory, ("staff", False, "viewer"))
        first, _ = await _sign_in(factory, tenant, _saml("anna@company.com", ["staff"]))
        second, _ = await _sign_in(factory, tenant, _saml("anna@subsidiary.com", ["staff"]))
        assert first.id != second.id
        assert {first.username, second.username} == {"anna@company.com", "anna@subsidiary.com"}


@pytest.mark.asyncio
async def test_directory_email_already_used_as_a_local_username(tenant_schema_pool):
    from shared.db.models import LocalUser

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        await _seed_project(factory, ("staff", False, "viewer"))
        identity = _saml("anna@company.com", ["staff"])
        async with factory() as db:
            original = LocalUser(username=identity.email, email="other@company.com",
                                 hashed_password="x", role="member", auth_source="local")
            db.add(original)
            await db.commit()

        created, _ = await _sign_in(factory, tenant, identity)
        assert created.id != original.id
        assert (created.email, created.auth_source) == (identity.email, "saml")
        assert created.username and created.username != original.username
        returning, _ = await _sign_in(factory, tenant, identity)
        assert (returning.id, returning.username) == (created.id, created.username)
        async with factory() as db:
            saved = await db.get(LocalUser, original.id)
            assert (saved.username, saved.email, saved.auth_source, saved.role) == (
                identity.email, "other@company.com", "local", "member",
            )


@pytest.mark.asyncio
async def test_group_sync_withdraws_the_only_project_admin_the_directory_no_longer_names(tenant_schema_pool):
    """Bug-14257, owner 22 Dec 2026: the directory decides, also for a project's only admin."""
    from shared.db.models import LocalUser, UserAccessBinding

    def login(*groups):
        return UserIdentity(email="g@x.com", groups=list(groups), source_backend="ldap", groups_claim_present=True,
                            directory_id="entryUUID:linked-account")

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        project_id, model_id = await _seed_project(
            factory, ("staff", False, "viewer"), ("authors", True, "modeler"), ("admins", True, "admin"),
        )
        async with factory() as db:
            db.add_all([
                UserAccessBinding(user_identity="g@x.com", role="model_viewer",
                                  project_id=project_id, model_id=model_id, source="manual"),
                LocalUser(username="g@x.com", email="g@x.com", hashed_password="x",
                          role="viewer", role_source="sso", auth_source="ldap",
                          sso_token_attributes={"ldap_entry_id": "entryUUID:linked-account"}),
                UserAccessBinding(user_identity="g@x.com", role="admin", project_id=project_id, source="sso_group"),
            ])
            await db.commit()

        # The only admin leaves the admin group: the grant goes, the manual one stays.
        await _sign_in(factory, tenant, login("staff"))
        [kept] = await _bindings(factory, "g@x.com")
        assert (kept.role, kept.source, kept.model_id) == ("model_viewer", "manual", model_id)

        await _sign_in(factory, tenant, login("staff", "admins"))
        assert ("admin", "sso_group") in {(b.role, b.source) for b in await _bindings(factory, "g@x.com")}

        # A lower group lowers the only admin, and Modeller supersedes the model viewer grant.
        await _sign_in(factory, tenant, login("staff", "authors"))
        [updated] = await _bindings(factory, "g@x.com")
        assert (updated.role, updated.source, updated.model_id) == ("modeler", "sso_group", None)
        [event] = await _audits(factory, "access.sso_group_superseded_model_viewer")
        assert event.detail["model_id"] == str(model_id)
        await _sign_in(factory, tenant, login("staff"))
        assert await _bindings(factory, "g@x.com") == []


@pytest.mark.asyncio
async def test_group_modeller_supersedes_model_viewer_grants_in_its_project(tenant_schema_pool):
    """Bug-14257: a directory Modeller is not left read-only on one model."""
    from shared.db.models import LocalUser, UserAccessBinding

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        project_id, model_id = await _seed_project(factory, ("authors", True, "modeler"))
        async with factory() as db:
            db.add_all([
                LocalUser(username="m@x.com", email="m@x.com", hashed_password="x",
                          role="viewer", role_source="sso", auth_source="saml"),
                UserAccessBinding(user_identity="m@x.com", role="model_viewer",
                                  project_id=project_id, model_id=model_id),
            ])
            await db.commit()

        await _sign_in(factory, tenant, _saml("m@x.com", ["authors"]))
        [binding] = await _bindings(factory, "m@x.com")
        assert (binding.role, binding.model_id, binding.source) == ("modeler", None, "sso_group")
        [superseded] = await _audits(factory, "access.sso_group_superseded_model_viewer")
        assert superseded.detail["model_id"] == str(model_id)


@pytest.mark.asyncio
async def test_deactivated_directory_user_is_refused_with_a_failure_audit(tenant_schema_pool):
    """Bug-14256: refused before any session or grant change, and recorded."""
    from shared.db.models import LocalUser
    from src.auth.jit import require_external_identity_admitted

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        await _seed_project(factory, ("staff", False, "viewer"))
        async with factory() as db:
            db.add(LocalUser(username="gone@x.com", email="gone@x.com", hashed_password="x",
                             role="viewer", auth_source="saml", is_active=False))
            await db.commit()
        async with factory() as db:
            with pytest.raises(HTTPException) as refused:
                await require_external_identity_admitted(db, _saml("gone@x.com", ["staff"]))
        assert refused.value.status_code == 403
        [failure] = await _audits(factory, "auth.login_failure")
        assert (failure.actor_email, failure.detail["reason"]) == ("gone@x.com", "account_inactive")
        assert await _audits(factory, "auth.login_success") == []


@pytest.mark.asyncio
async def test_default_role_for_new_accounts_is_set_in_the_sign_in_settings(tenant_schema_pool):
    """Bug-14385: a tenant administrator configures the provisioning default."""
    from src.api.sso import get_sso_config, put_sso_config
    from src.auth.pat import resolve_pat_access

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        await _seed_project(factory, ("readers", True, "viewer"), ("tech", False, "model_technical"))
        with _routes(factory, tenant):
            await put_sso_config({"jit_default_role": "member"}, _admin(tenant))
            for invalid in ("tenant_admin", ["viewer"], {"role": "viewer"}):
                with pytest.raises(HTTPException) as refused:
                    await put_sso_config({"jit_default_role": invalid}, _admin(tenant))
                assert refused.value.status_code == 422
            await put_sso_config({"saml": {"idp_metadata_url": "https://idp.example/metadata"}}, _admin(tenant))
            assert (await get_sso_config(_admin(tenant)))["jit_default_role"] == "member"
        _user, role = await _sign_in(factory, tenant, _saml("new@x.com", ["readers"]))
        assert role == "member"

        with _routes(factory, tenant):
            await put_sso_config({"jit_default_role": None}, _admin(tenant))
        _user, role = await _sign_in(factory, tenant, _saml("later@x.com", ["readers"]))
        assert role == "viewer"

        with _routes(factory, tenant):
            await put_sso_config({"jit_default_role": "model_technical"}, _admin(tenant))
        _, role = await _sign_in(factory, tenant, _saml("later@x.com", ["readers"]))
        assert role == "viewer"
        mapped, role = await _sign_in(factory, tenant, _saml("mapped@x.com", ["tech"]))
        assert role == "model_technical"
        async with factory() as db:
            assert (await resolve_pat_access(db, mapped, tenant)).role == "viewer"
        _, role = await _sign_in(factory, tenant, _saml("mapped@x.com", ["readers"]))
        assert role == "viewer"

        new = _saml("technical@x.com", ["readers"])
        _, role = await _sign_in(factory, tenant, new)
        assert role == "model_technical"
        with _routes(factory, tenant):
            await put_sso_config({"jit_default_role": "viewer"}, _admin(tenant))
        user, role = await _sign_in(factory, tenant, new)
        assert role == "model_technical"
        async with factory() as db:
            assert (await resolve_pat_access(db, user, tenant)).role == role


@pytest.mark.asyncio
async def test_withdrawn_technical_mapping_keeps_verified_read_only_audience(tenant_schema_pool):
    from src.auth.jit import jit_adopt_user
    from src.auth.ldap_backend import LdapAuthBackend
    from src.auth.pat import resolve_pat_access

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    identity = UserIdentity(email="reader@x.com", source_backend="ldap", groups=["tech", "readers"],
                            directory_id="entryUUID:reader")
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        await _seed_project(factory, ("tech", False, "model_technical"), ("readers", False, "model_viewer"))
        async with factory() as db:
            user, role = await jit_adopt_user(db, identity, tenant, token_claims={})
            assert role == "model_technical"
            identity.groups.remove("tech")
            with patch.object(LdapAuthBackend, "lookup_linked_user", AsyncMock(return_value=identity)):
                access = await resolve_pat_access(db, user, tenant)
            _, browser_role = await jit_adopt_user(db, identity, tenant, token_claims={})
            assert access.role == browser_role == "model_viewer"


@pytest.mark.asyncio
async def test_saving_unchanged_fields_keeps_the_directory_role_and_sessions(tenant_schema_pool):
    """Bug-13807: a field sent with its stored value is not a change."""
    from shared.db.models import LocalUser
    from shared.schemas.domains.auth import UserUpdate
    from src.api.auth import update_user

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        async with factory() as db:
            user = LocalUser(username="tech", email="tech@x.com", hashed_password="x", role="model_technical",
                             role_source="sso", auth_source="saml", token_version=2)
            db.add(user)
            await db.commit()
        with _routes(factory, tenant):
            await update_user(str(user.id), UserUpdate(
                username="tech.renamed", email="Tech@x.com", role="model_technical", is_active=True,
            ), _admin(tenant))
            async with factory() as db:
                saved = await db.get(LocalUser, user.id)
                assert (saved.username, saved.role_source, saved.token_version) == ("tech.renamed", "sso", 2)

            await update_user(str(user.id), UserUpdate(role="member"), _admin(tenant))
            async with factory() as db:
                saved = await db.get(LocalUser, user.id)
                assert (saved.role, saved.role_source, saved.token_version) == ("member", "manual", 3)


@pytest.mark.asyncio
async def test_account_changes_do_not_wait_for_a_running_publication(tenant_schema_pool):
    """Bug-13793: sign-in, sign-out and user administration of other accounts
    proceed while a publication holds its tenant, project and account locks."""
    from shared.auth import authority_fence
    from shared.db.models import LocalUser
    from shared.schemas.domains.auth import UserUpdate
    from src.api.auth import delete_user, logout_all, update_user
    from src.auth.middleware import CurrentUser

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _schema):
        project_id, _model = await _seed_project(factory, ("staff", False, "viewer"))
        async with factory() as db:
            accounts = {email: LocalUser(username=email, email=email, hashed_password="x", role="member")
                        for email in ("recorded@x.com", "editor@x.com", "leaver@x.com", "out@x.com")}
            db.add_all(accounts.values())
            await db.commit()

        publication = factory()
        try:
            await authority_fence.acquire_authority_fence(
                publication, tenant_id=tenant, exclusive=False,
                project_id=project_id, accounts=["recorded@x.com"],
            )
            request = Request({"type": "http", "headers": [], "client": ("127.0.0.1", 40000)})
            # The tenant has no row in the test system database.
            with _routes(factory, tenant), patch("src.api.auth.require_active_tenant", AsyncMock()):
                async with asyncio.timeout(10):
                    await _sign_in(factory, tenant, _saml("newcomer@x.com", ["staff"]))
                    await update_user(str(accounts["editor@x.com"].id), UserUpdate(is_active=False), _admin(tenant))
                    await delete_user(str(accounts["leaver@x.com"].id), _admin(tenant))
                    await logout_all(request, CurrentUser(
                        user_id="out@x.com", email="out@x.com", tenant_id=tenant, role="member",
                        account_id=accounts["out@x.com"].id, token_version=0,
                    ))
        finally:
            await publication.close()

        async with factory() as db:
            assert not (await db.get(LocalUser, accounts["editor@x.com"].id)).is_active
            assert await db.get(LocalUser, accounts["leaver@x.com"].id) is None
            assert (await db.get(LocalUser, accounts["out@x.com"].id)).token_version == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("rename", [False, True])
async def test_pending_grant_cannot_follow_a_reused_address(tenant_schema_pool, rename):
    from shared.auth import authority_fence
    from shared.db.models import LocalUser
    from shared.schemas.domains.auth import UserUpdate
    from shared.schemas.domains.governance_advanced import UserAccessBindingCreate
    from src.api import access, auth
    from src.auth.middleware import CurrentUser
    from src.auth.rbac import caller_has_role

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    email = "leaver@x.com"
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _):
        project, _ = await _seed_project(factory, ("staff", False, "viewer"))
        async with factory.begin() as db:
            user = LocalUser(username="leaver", email=email, hashed_password="x")
            db.add(user)

        async def change():
            if rename:
                return await auth.update_user(str(user.id), UserUpdate(email="new@x.com"), _admin(tenant))
            return await auth.delete_user(str(user.id), _admin(tenant))

        flushed, planned = asyncio.Event(), asyncio.Event()
        audit, acquire = access.audit_required, authority_fence.acquire_authority_fence

        async def after_flush(*args, **kwargs):
            flushed.set()
            await planned.wait()
            await audit(*args, **kwargs)

        async def after_plan(*args, **kwargs):
            if "project_ids" in kwargs:
                planned.set()
            return await acquire(*args, **kwargs)

        async def compete():
            await flushed.wait()
            with pytest.raises(HTTPException) as retry:
                await change()
            assert retry.value.status_code == 409

        with _routes(factory, tenant):
            with patch.object(access, "audit_required", after_flush), patch.object(
                authority_fence, "acquire_authority_fence", after_plan
            ):
                async with asyncio.timeout(15):
                    await asyncio.gather(access.grant_access(
                        project, UserAccessBindingCreate(user_identity=email, role="viewer"), _admin(tenant)
                    ), compete())
            action = "user.update" if rename else "user.delete"
            assert not await _audits(factory, action)
            await change()

        [grant] = await _audits(factory, "access.grant")
        assert grant.detail["user_identity"] == email
        [event] = await _audits(factory, action)
        if rename:
            [binding] = await _bindings(factory, "new@x.com")
            assert binding.project_id == project
        else:
            assert [b["project_id"] for b in event.detail["removed_bindings"]] == [str(project)]
        replacement, role = await _sign_in(factory, tenant, _saml(email, ["staff"]))
        assert replacement.id != user.id
        assert not await _bindings(factory, email)
        caller = CurrentUser(user_id=email, email=email, tenant_id=tenant, role=role, account_id=replacement.id)
        async with factory() as db:
            assert not await caller_has_role(db, caller, project, "viewer")


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", [True, False])
async def test_blank_legacy_account_is_manageable(tenant_schema_pool, repair):
    from shared.db.models import LocalUser, UserAccessBinding
    from shared.schemas.domains.auth import UserPasswordReset, UserUpdate
    from src.api.auth import delete_user, reset_user_password, update_user

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _):
        project, _ = await _seed_project(factory)
        async with factory.begin() as db:
            user = LocalUser(username="legacy", email="", hashed_password="x")
            db.add_all([user, UserAccessBinding(user_identity="", role="viewer", project_id=project)])
        with _routes(factory, tenant):
            if repair:
                reset = await reset_user_password(
                    str(user.id), UserPasswordReset(password="NewPassword123"), _admin(tenant)
                )
                assert reset.token_version == 1
                saved = await update_user(str(user.id), UserUpdate(email="fixed@x.com"), _admin(tenant))
                assert (saved.id, saved.email) == (user.id, "fixed@x.com")
                [binding] = await _bindings(factory, saved.email)
                assert binding.project_id == project
                [event] = await _audits(factory, "user.update")
                assert event.detail["after"]["email"] == saved.email
            else:
                await delete_user(str(user.id), _admin(tenant))
                async with factory() as db:
                    assert await db.get(LocalUser, user.id) is None
                [event] = await _audits(factory, "user.delete")
                assert event.detail["removed_bindings"][0]["project_id"] == str(project)
        assert not await _bindings(factory, "")


@pytest.mark.asyncio
async def test_admin_bindings_refuse_a_replaced_recipient(tenant_schema_pool):
    from shared.auth import authority_fence
    from shared.db.models import LocalUser, Project
    from shared.schemas.pydantic_models import ProjectCreate
    from src.api import access, auth, projects
    from src.auth.middleware import CurrentUser

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    email = "admin@x.com"
    async with _isolated_schema(pool=tenant_schema_pool, tables=_TABLES) as (factory, _):
        project, _ = await _seed_project(factory)
        async with factory.begin() as db:
            previous = LocalUser(username="previous", email=email, hashed_password="x")
            db.add(previous)

        acquire = authority_fence.acquire_authority_fence

        async def replace_before_lock(*args, **kwargs):
            if kwargs.get("project_id") == project:
                await auth.delete_user(str(previous.id), _admin(tenant))
                async with factory.begin() as db:
                    db.add(LocalUser(username="replacement", email=email, hashed_password="x"))
            return await acquire(*args, **kwargs)

        with _routes(factory, tenant), patch.object(
            authority_fence, "acquire_authority_fence", replace_before_lock
        ):
            with pytest.raises(HTTPException) as refused:
                await access.repair_project_admin_binding(
                    project, access.ProjectAdminRepairRequest(user_identity=email), _admin(tenant)
                )
        assert refused.value.status_code == 409
        assert not await _bindings(factory, email)
        assert not await _audits(factory, "access.repair_admin_binding")

        # The creator's session identifies the intended account even if the
        # replacement has already committed before project creation starts.
        stale = CurrentUser(user_id=email, email=email, tenant_id=tenant,
                            role="tenant_admin", account_id=previous.id)
        with _routes(factory, tenant), pytest.raises(HTTPException) as stale_creator:
            await projects.create_project(ProjectCreate(slug="stale"), stale)
        assert stale_creator.value.status_code == 409
        async with factory() as db:
            assert await db.scalar(select(Project.id).where(Project.slug == "stale")) is None
        assert not await _bindings(factory, email)


@pytest.mark.asyncio
async def test_personas_given_to_users_apply_beside_the_roles(tenant_schema_pool):
    """Bug-19447: two members hold different personas; one user holds several."""
    from shared.db.models import LocalUser, Persona, PersonaUser
    from shared.schemas.domains.auth import UserCreate, UserUpdate
    from shared.security.persona_resolver import resolve_effective_persona
    from src.api.auth import create_user, delete_user, list_assignable_personas, update_user
    from src.auth.middleware import CurrentUser

    tenant = f"t-{uuid.uuid4().hex[:8]}"
    tables = (*_TABLES, "personas", "persona_tag_restrictions", "persona_users")
    async with _isolated_schema(pool=tenant_schema_pool, tables=tables) as (factory, _schema):
        _project_id, model_id = await _seed_project(factory)
        async with factory() as db:
            ids = {}
            for slug, audience in (("north", ["regional"]), ("south", ["regional"]), ("staff", ["member"])):
                persona = Persona(
                    model_id=model_id, name=slug.title(), slug=slug, audience_roles=audience,
                    included_measure_ids=[str(uuid.uuid4())],
                )
                db.add(persona)
                await db.flush()
                ids[slug] = persona.id
            await db.commit()

        async def chosen(account, requested=None):
            """The persona slug the account's query gets, or the refusal."""
            caller = CurrentUser(
                user_id=account.email, email=account.email, tenant_id=tenant,
                role=account.role, account_id=account.id,
            )
            async with factory() as db:
                try:
                    persona = await resolve_effective_persona(
                        db, current_user=caller, model_id=model_id,
                        requested_persona_id=ids.get(requested),
                    )
                except HTTPException as exc:
                    return exc.detail
                return persona.slug

        def new(name, *slugs):
            return UserCreate(username=name, email=f"{name}@x.com", password="Passw0rd!long1",
                              persona_ids=[ids[s] for s in slugs])

        with _routes(factory, tenant), patch("src.api.auth.enforce_create_cap", AsyncMock()):
            anna = await create_user(new("anna", "north", "south"), _admin(tenant))
            ben = await create_user(new("ben"), _admin(tenant))

            assert await chosen(ben) == "staff"
            assert await chosen(ben, "north") == "You are not assigned to this persona"
            assert await chosen(anna) == "You have multiple personas assigned — please select one"
            assert [await chosen(anna, slug) for slug in ("north", "south", "staff")] == ["north", "south", "staff"]

            # The new set replaces the old one and applies to a session already open.
            changed = await update_user(
                str(anna.id), UserUpdate(persona_ids=[ids["south"]]), _admin(tenant))
            assert changed.token_version == anna.token_version
            assert await chosen(anna, "north") == "You are not assigned to this persona"
            assert await chosen(anna, "south") == "south"
            assert {p.name: p.user_ids for p in await list_assignable_personas(_admin(tenant))} == {
                "North": [], "South": [anna.id], "Staff": [],
            }
            [event] = await _audits(factory, "user.update")
            assert event.detail["fields"] == ["persona_ids"]
            assert event.detail["before"]["persona_ids"] == sorted([str(ids["north"]), str(ids["south"])])
            assert event.detail["after"]["persona_ids"] == [str(ids["south"])]

            with pytest.raises(HTTPException) as missing:
                await update_user(str(ben.id), UserUpdate(persona_ids=[uuid.uuid4()]), _admin(tenant))
            assert missing.value.status_code == 409

            await delete_user(str(anna.id), _admin(tenant))
        async with factory() as db:
            assert (await db.execute(select(PersonaUser))).scalars().all() == []
            assert await db.get(LocalUser, ben.id) is not None
