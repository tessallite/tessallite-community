"""Project transfer preserves the configured provisioning role."""
from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from shared.auth.backend import UserIdentity
from shared.auth.roles import JIT_DEFAULT_ROLE_KEY
from shared.db.models import IdpGroupRoleMapping, LocalUser, Model, Project, ProjectSetting
from shared.model_snapshot.project_rehydrator import import_project, plan_project_import
from shared.model_snapshot.project_serialiser import export_project
from shared.semantic.model_alerts import list_open_alerts
from src.auth.jit import jit_adopt_user
from tests.integration.test_versioning_consistency_db import _DB_URL, _isolated_schema

from .lock_wait import wait_for_advisory_waiter

pytestmark = [pytest.mark.integration, pytest.mark.skipif(not _DB_URL, reason="requires PostgreSQL")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("bundled_role", "destination_role", "expected_role"), [
    ("modeler", "modeler", "member"),
    ("analyst", "viewer", "viewer"),
    ("viewer", "analyst", "viewer"),
])
async def test_new_identity_uses_default_role_after_project_round_trip(
    tenant_schema_pool, bundled_role, destination_role, expected_role,
):
    """Bug-16978 and Bug-16986. Preserve the stored label and provision its effective role."""
    project_id = uuid4()
    unset_project_id = uuid4()
    bundled_default = {"value": bundled_role}
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            db.add_all([
                Project(id=project_id, slug="original", display_name="Original"),
                Project(id=unset_project_id, slug="unset-default", display_name="Unset Default"),
            ])
            await db.flush()
            db.add_all([
                ProjectSetting(
                    project_id=project_id, key=JIT_DEFAULT_ROLE_KEY, value_json=bundled_default,
                ),
                ProjectSetting(
                    project_id=unset_project_id, key=JIT_DEFAULT_ROLE_KEY, value_json={"value": None},
                ),
            ])
            await db.commit()

        async with factory() as db:
            bundle = await export_project(
                project_id, db, tenant_slug="source", sections={"project_settings"},
            )
        async with factory() as db:
            original = await db.get(ProjectSetting, (project_id, JIT_DEFAULT_ROLE_KEY))
            original.value_json = {"value": destination_role}
            await db.commit()
        async with factory() as db:
            assert not (await plan_project_import(bundle, db, project_slug_override="copy"))["warnings"]
        async with factory() as db:
            db.info["tenant_id"] = "source"
            imported = await import_project(bundle, db, project_slug_override="copy")
            assert not imported["warnings"]
            await db.commit()

        async with factory() as db:
            copy_id = UUID(str(imported["project_id"]))
            copied_setting = await db.get(ProjectSetting, (copy_id, JIT_DEFAULT_ROLE_KEY))
            assert copied_setting is not None and copied_setting.value_json == bundled_default
            original = await db.get(ProjectSetting, (project_id, JIT_DEFAULT_ROLE_KEY))
            assert original.value_json == {"value": destination_role}

        async with factory() as db:
            db.add(IdpGroupRoleMapping(idp_group_name="staff", project_id=None, role="modeler"))
            await db.commit()
        user_ids = []
        for provider in ("ldap", "oidc", "saml"):
            async with factory() as db:
                identity = UserIdentity(email=f"new-{provider}@example.org", source_backend=provider, groups=["staff"])
                user, role = await jit_adopt_user(db, identity, "source")
                assert role == expected_role
                user_ids.append(user.id)
        async with factory() as db:
            for user_id in user_ids:
                assert (await db.get(LocalUser, user_id)).role == expected_role


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "previous_role", "bundled_role", "expect_conflict"), [
    ("create", None, "modeler", True),
    ("replace", "model_technical", "modeler", True),
    ("replace", "model_technical", "analyst", False),
])
async def test_project_import_reports_conflicts_with_remaining_defaults(
    tenant_schema_pool, mode, previous_role, bundled_role, expect_conflict,
):
    """Bug-16987. Preview and import report genuine conflicts with the remaining tenant defaults."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            anchor = Project(slug="existing", display_name="Existing")
            db.add(anchor)
            await db.flush()
            db.add(ProjectSetting(project_id=anchor.id, key=JIT_DEFAULT_ROLE_KEY, value_json={"value": "viewer"}))

            if mode == "replace":
                target = Project(slug="target", display_name="Target")
                db.add(target)
                await db.flush()
                db.add(ProjectSetting(
                    project_id=target.id, key=JIT_DEFAULT_ROLE_KEY, value_json={"value": previous_role},
                ))
            model = Model(project_id=anchor.id, slug="customers", display_name="Customers", seed=uuid4().hex)
            db.add(model)
            await db.commit()
            source_model_id = model.id

            bundle = await export_project(anchor.id, db, tenant_slug="source", sections={"project_settings"})
            bundle["project_settings"][0]["value"] = {"value": bundled_role}
            if mode == "create":
                bundle["models"] = []

        options = {"mode": mode, "project_slug_override": "target"}
        async with factory() as db:
            preview = await plan_project_import(bundle, db, **options)
            assert not await list_open_alerts(db, model_id=source_model_id)

        async with factory() as db:
            db.info["tenant_id"] = "source"
            result = await import_project(bundle, db, **options)
            await db.commit()

        assert preview["warnings"] == result["warnings"]
        model_id = (
            UUID(result["id_map"]["models"][str(source_model_id)]) if mode == "replace" else source_model_id
        )
        async with factory() as db:
            imported = await db.get(ProjectSetting, (UUID(result["project_id"]), JIT_DEFAULT_ROLE_KEY))
            assert imported.value_json == {"value": bundled_role}
            alerts = await list_open_alerts(db, model_id=model_id)
            identity = UserIdentity(email="new-ldap@example.org", source_backend="ldap", groups=["staff"])
            db.add(IdpGroupRoleMapping(idp_group_name="staff", project_id=None, role="modeler"))
            await db.commit()
            if expect_conflict:
                warning, = result["warnings"]
                assert warning.code == "project_import.jit_default_role_conflict"
                assert warning.params == {"imported_role": "member", "destination_roles": ["viewer"]}
                alert, = alerts
                assert (alert.category, alert.severity, alert.detail) == ("import", "warning", warning.detail)
                with pytest.raises(HTTPException) as conflict:
                    await jit_adopt_user(db, identity, "source")
                assert conflict.value.status_code == 409
            else:
                assert not result["warnings"] and not alerts
                _, role = await jit_adopt_user(db, identity, "source")
                assert role == "viewer"


@pytest.mark.asyncio
async def test_concurrent_default_import_warns_after_the_other_import_commits(tenant_schema_pool):
    """Bug-16987. An earlier clean preview does not hide a concurrent import's default."""
    async with _isolated_schema(pool=tenant_schema_pool) as (factory, _schema):
        async with factory() as db:
            source = Project(slug="original", display_name="Original")
            db.add(source)
            await db.commit()
            bundle = await export_project(source.id, db, tenant_slug="source", sections={"project_settings"})

        first_bundle = {**bundle, "project_settings": [
            {"key": JIT_DEFAULT_ROLE_KEY, "value": {"value": "viewer"}},
        ]}
        second_bundle = {**bundle, "project_settings": [
            {"key": JIT_DEFAULT_ROLE_KEY, "value": {"value": "modeler"}},
        ]}
        async with factory() as first, factory() as second:
            preview = await plan_project_import(second_bundle, second, project_slug_override="second")
            assert not preview["warnings"]
            await second.rollback()

            first_result = await import_project(first_bundle, first, project_slug_override="first")
            assert not first_result["warnings"]
            waiter_pid = await second.scalar(select(func.pg_backend_pid()))
            pending = asyncio.create_task(import_project(second_bundle, second, project_slug_override="second"))
            try:
                await wait_for_advisory_waiter(first, pending, waiter_pid)
                await first.commit()
                second_result = await pending
                await second.commit()
            finally:
                if not pending.done():
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

        warning, = second_result["warnings"]
        assert warning.params == {"imported_role": "member", "destination_roles": ["viewer"]}
